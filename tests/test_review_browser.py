"""Browser regression for grid navigation; run with ``uv run --with playwright pytest``."""

import hashlib
import json
import os
import subprocess
from collections.abc import Iterator
from itertools import pairwise
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from cull import group, index, scores, signals
from cull.review import create_app
from fixtures.make_library import LibraryManifest


def _launch_browser(playwright: Any) -> Any:
    """优先 CULL_PLAYWRIGHT_CHANNEL，其次本机 msedge，最后回退 ms-playwright 默认 chromium。"""
    configured = os.environ.get("CULL_PLAYWRIGHT_CHANNEL", "").strip()
    attempts: list[dict[str, Any]] = []
    if configured:
        attempts.append({"channel": configured})
    else:
        attempts.append({"channel": "msedge"})
    attempts.append({})
    errors: list[str] = []
    for kwargs in attempts:
        try:
            return playwright.chromium.launch(**kwargs)
        except Exception as exc:
            label = str(kwargs.get("channel", "default"))
            errors.append(f"{label}: {exc}")
    raise RuntimeError("无法启动 Playwright 浏览器：" + " | ".join(errors))


def _browser(
    library: LibraryManifest, tmp_path: Path, *, calibrate: bool, rate: bool = False,
) -> Iterator[Any]:
    """起一个页；``calibrate`` 决定是否露出量具（分组反馈 / 信号表态）。"""
    playwright = pytest.importorskip("playwright.sync_api")
    db = tmp_path / "trial.sqlite"
    index.scan_folder(library.library_root, db)
    group.rebuild(db)
    if rate:
        # 切点故意推到极端，保证每张都触发「糊」——这条用例要的是"有主张但不呈现"，
        # 不是标定（默认切点是展示默认值，非标定）。
        scores.run(db, cutoffs=signals.Cutoffs(sharpness=1000.0))
    with (
        TestClient(create_app(db, tmp_path / "thumbs", calibrate=calibrate)) as client,
        playwright.sync_playwright() as p,
    ):
        browser = _launch_browser(p)
        evidence = os.environ.get("CULL_FEEDBACK_EVIDENCE")
        context = browser.new_context(
            viewport={"width": 820, "height": 420}, record_video_dir=evidence,
        )
        page = context.new_page()

        def serve(route: Any) -> None:
            request = route.request
            response = client.request(request.method, request.url, content=request.post_data_buffer,
                                      headers=request.headers)
            route.fulfill(status=response.status_code, headers=dict(response.headers),
                          body=response.content)

        page.route("**/*", serve)
        page.goto("http://localhost/")
        page.locator("#wb-img-b").wait_for()
        page.locator("#view-grid").click()
        page.locator(".photo.focused").wait_for()
        yield page
        context.close()
        if evidence and page.video:
            video = Path(page.video.path())
            video.replace(Path(evidence) / "feedback.webm")
        browser.close()


@pytest.fixture
def grid(library: LibraryManifest, tmp_path: Path) -> Iterator[Any]:
    """日常页面：只做看照片、标要不要。"""
    yield from _browser(library, tmp_path, calibrate=False)


@pytest.fixture
def rated_grid(library: LibraryManifest, tmp_path: Path) -> Iterator[Any]:
    """日常页面，但库里已经算过瑕疵信号（用来证明信号不露在页面上）。"""
    yield from _browser(library, tmp_path, calibrate=False, rate=True)


@pytest.fixture
def calibrated_grid(library: LibraryManifest, tmp_path: Path) -> Iterator[Any]:
    """标定模式：量具（分组反馈 / 诊断 / 表态）才出现。"""
    yield from _browser(library, tmp_path, calibrate=True)


def test_grid_cross_group_backwards_reveals_the_target_image(grid: Any) -> None:
    expect = pytest.importorskip("playwright.sync_api").expect
    groups = grid.locator(".cluster").all()
    prior, current = next(
        (prior, current) for prior, current in pairwise(groups)
        if prior.locator(".photo").count() >= 4
    )
    target = prior.locator(".photo").last
    target_id = target.get_attribute("data-photo")
    current.locator(".photo-open").first.click()
    expect(grid.locator("#workbench")).to_be_visible()
    grid.keyboard.press("ArrowLeft")
    expect(grid.locator("#wb-img-b")).to_have_attribute("data-photo", target_id)
    grid.keyboard.press("Escape")
    assert "focused" in target.get_attribute("class").split()
    bounds = target.locator("img").evaluate("""img => {
      const r = img.getBoundingClientRect();
      const top = Math.max(
        document.querySelector('#grid-view .view-head').getBoundingClientRect().bottom,
        img.closest('.day').querySelector('h2').getBoundingClientRect().bottom);
      return {imageTop: r.top, imageBottom: r.bottom, top, bottom: innerHeight};
    }""")
    assert bounds["imageTop"] >= bounds["top"] - 1, bounds
    assert bounds["imageBottom"] <= bounds["bottom"] + 1, bounds


@pytest.mark.parametrize("checked", [True, False])
def test_grid_checkbox_reanchors_navigation(grid: Any, checked: bool) -> None:
    expect = pytest.importorskip("playwright.sync_api").expect
    groups = grid.locator(".cluster").all()
    later = next(g for g in groups[2:] if g.locator(".photo").count() >= 2)
    first, second = later.locator(".photo").all()[:2]
    box = first.locator("input")
    if not checked:
        box.check()
        groups[0].locator(".photo").first.dispatch_event("click")
    box.set_checked(checked)
    assert "focused" in first.get_attribute("class").split()
    grid.evaluate("state.compareLayoutPref = 1")
    grid.locator("#view-review").click()
    expect(grid.locator("#wb-img-b")).to_have_attribute(
        "data-photo", first.get_attribute("data-photo")
    )
    grid.keyboard.press("ArrowRight")
    expect(grid.locator("#wb-img-b")).to_have_attribute(
        "data-photo", second.get_attribute("data-photo")
    )
    grid.keyboard.press("Escape")
    assert "focused" in second.get_attribute("class").split()


def test_review_completes_after_all_large_images_and_resumes_a_partial_group(grid: Any) -> None:
    expect = pytest.importorskip("playwright.sync_api").expect
    session = "fetch('/api/session').then(r => r.json())"
    payload = grid.evaluate(session)
    group = next(g for g in payload["groups"][1:] if g["size"] >= 4)
    ids = [p["id"] for p in group["photos"]]
    assert not set(ids).intersection(payload["review"]["viewed"])
    expect(grid.locator("#wb-next")).to_have_count(0)

    grid.evaluate("state.compareLayoutPref = 1")
    with grid.expect_response(lambda r: r.url.endswith(f"/{ids[0]}/viewed") and r.ok):
        grid.locator(f'.photo[data-photo="{ids[0]}"] .photo-open').click()
    stage = grid.locator("#wb-img-b")
    expect(grid.locator("#wb-counts")).to_have_text(f"本组 {len(ids)} 张 · 留 {len(ids)} / 不要 0")
    expect(stage).to_have_attribute("data-photo", str(ids[0]))

    # Out-of-order viewing leaves an earlier gap. A later load failure does not fill it.
    later = grid.locator("#wb-strip .strip-group.is-current-group .strip-item").nth(2)
    with grid.expect_response(lambda r: r.url.endswith(f"/{ids[2]}/viewed") and r.ok):
        later.click()
    bad_url = f"**/thumbs/{ids[1]}?size=1600"
    grid.route(bad_url, lambda route: route.abort())
    with grid.expect_event("requestfailed"):
        grid.locator("#wb-strip .strip-group.is-current-group .strip-item").nth(1).click()
    grid.unroute(bad_url)
    partial = grid.evaluate(session)["review"]
    assert set(ids).intersection(partial["viewed"]) == {ids[0], ids[2]}
    assert str(group["id"]) not in partial["statuses"]

    grid.locator("#nav-trash").click()
    grid.locator("#wrapup-continue").click()
    expect(stage).to_have_attribute("data-photo", str(ids[1]))
    for position, photo_id in enumerate(ids[3:], start=3):
        with grid.expect_response(
            lambda r, target=photo_id: r.url.endswith(f"/{target}/viewed") and r.ok
        ):
            grid.locator(
                "#wb-strip .strip-group.is-current-group .strip-item"
            ).nth(position).click()
    expect(grid.locator("#wb-counts")).not_to_contain_text("本组已看")
    expect(stage).to_have_attribute("data-photo", str(ids[-1]))

    # 标不要后自动前进到下一张，回退确认处于已标不要态且计数更新
    grid.locator("#wb-strip .strip-group.is-current-group .strip-item").first.click()
    expect(stage).to_have_attribute("data-photo", str(ids[0]))
    with grid.expect_response(lambda r: r.url.endswith("/api/decisions") and r.ok):
        grid.locator("#wb-drop").click()
    expect(stage).to_have_attribute("data-photo", str(ids[1]))
    expect(grid.locator("#wb-counts")).to_have_text(
        f"本组 {len(ids)} 张 · 留 {len(ids) - 1} / 不要 1"
    )
    grid.keyboard.press("ArrowLeft")
    expect(stage).to_have_attribute("data-photo", str(ids[0]))
    expect(grid.locator("#wb-drop-label")).to_have_text("恢复保留")

    payload = grid.evaluate(session)
    assert payload["review"]["statuses"][str(group["id"])] == "done"
    assert len(payload["dropped"]) == 1
    grid.reload()
    assert grid.evaluate(session)["review"]["statuses"][str(group["id"])] == "done"
    grid.locator("#nav-trash").click()
    grid.locator("#wrapup-continue").click()
    expect(stage).not_to_have_attribute("data-photo", str(ids[-1]))
    assert stage.get_attribute("data-photo") not in {str(photo_id) for photo_id in ids}


def test_group_feedback_visible_persistent_and_reversible(calibrated_grid: Any) -> None:
    expect = pytest.importorskip("playwright.sync_api").expect
    grid = calibrated_grid
    evidence = os.environ.get("CULL_FEEDBACK_EVIDENCE")
    output = Path(evidence) if evidence else None
    errors: list[str] = []
    grid.on("pageerror", lambda error: errors.append(str(error)))
    grid.on(
        "console", lambda message: errors.append(message.text) if message.type == "error" else None,
    )

    def capture(name: str) -> None:
        if output:
            grid.screenshot(path=output / name)
            grid.wait_for_timeout(1200)  # Readable pauses for the optional evidence video.
    grid.set_viewport_size({"width": 820, "height": 420})
    session = "fetch('/api/session').then(r => r.json())"
    group = next(g for g in grid.evaluate(session)["groups"] if g["size"] > 1)
    cluster = grid.locator(f'.cluster[data-cluster="{group["id"]}"]')
    photo = cluster.locator(".photo-open").first
    target = grid.get_by_role("button", name="合错了")
    photo.click()
    grid.locator("#wb-info-toggle").click()
    expect(target).to_have_attribute("aria-pressed", "false")
    capture("01-before.png")
    target.click()
    expect(target).to_have_attribute("aria-pressed", "true")
    grid.locator("#view-grid").click()
    expect(cluster.locator(".cluster-feedback")).to_have_text("合错了")
    cluster.locator(".cluster-head").scroll_into_view_if_needed()
    capture("02-grid-flag.png")
    grid.reload()
    grid.locator("#view-grid").click()
    expect(cluster.locator(".cluster-feedback")).to_have_text("合错了")
    photo.click()
    grid.locator("#wb-info-toggle").click()
    expect(target).to_have_attribute("aria-pressed", "true")
    capture("03-after-refresh.png")
    target.click()
    expect(target).to_have_attribute("aria-pressed", "false")
    expect(cluster.locator(".cluster-feedback")).to_have_count(0)
    assert grid.evaluate(session)["dropped"] == []
    assert not errors, errors
    capture("04-undone.png")
    if output:
        root = Path(__file__).resolve().parents[1]
        resources = ("static/app.js", "static/app.css", "templates/index.html")
        commit = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True)
        manifest = {
            "commit": commit.strip(),
            "dirty": bool(subprocess.check_output(["git", "status", "--porcelain"], cwd=root)),
            "sha256": {
                name: hashlib.sha256((root / "src/cull/web" / name).read_bytes()).hexdigest()
                for name in resources
            },
            "browser": "Microsoft Edge via Playwright",
            "input": "synthetic test fixture",
            "console_errors": errors,
        }
        (output / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")


def test_review_preview_arrow_keys_follow_photo_order(grid: Any) -> None:
    expect = pytest.importorskip("playwright.sync_api").expect
    grid.goto("http://localhost/#/review")
    grid.reload()
    stage = grid.locator("#wb-img-b")
    expect(stage).to_be_visible()
    grid.locator("#wb-filter-all").click()
    payload = grid.evaluate("fetch('/api/session').then(r => r.json())")
    groups = payload["groups"]
    photos = [photo["id"] for group in groups for photo in group["photos"]]
    grid.locator(f'#wb-strip .strip-item[data-photo="{photos[0]}"]').click()
    expect(stage).to_have_attribute("data-photo", str(photos[0]))

    # 左右箭头：逐张翻片（含跨组）
    grid.keyboard.press("ArrowRight")
    expect(stage).to_have_attribute("data-photo", str(photos[1]))
    grid.keyboard.press("ArrowLeft")
    expect(stage).to_have_attribute("data-photo", str(photos[0]))

    # 上下箭头：整组跳转
    grid.keyboard.press("ArrowDown")
    expect(stage).to_have_attribute("data-photo", str(groups[1]["photos"][0]["id"]))
    grid.keyboard.press("ArrowUp")
    expect(stage).to_have_attribute("data-photo", str(groups[0]["photos"][0]["id"]))

    # 回车：切换 100% 原图缩放
    grid.keyboard.press("Enter")
    expect(grid.locator("#wb-100")).to_have_attribute("aria-pressed", "true")
    grid.keyboard.press("Escape")
    expect(grid.locator("#wb-fit")).to_have_attribute("aria-pressed", "true")

    grid.locator("#view-grid").click()
    grid.keyboard.press("ArrowDown")
    expect(grid.locator(".photo.focused")).to_have_attribute("data-photo", str(photos[0]))


def test_review_preview_preserves_strip_and_protects_wrapup(grid: Any) -> None:
    expect = pytest.importorskip("playwright.sync_api").expect
    grid.goto("http://localhost/#/review")
    grid.evaluate("state.compareLayoutPref = 1")
    strip = grid.locator("#wb-strip")
    expect(strip.locator(".is-current")).to_be_visible()
    grid.locator("#wb-skip").click()
    grid.locator("#wb-skip").click()
    second = strip.locator(".strip-group.is-current-group .strip-item").nth(1)
    second.click()
    expect(second).to_be_focused()
    expect(second).to_have_attribute("aria-current", "true")
    stage = grid.locator("#wb-img-b")
    photo = stage.get_attribute("data-photo")
    status = grid.locator("#wb-photo-state")
    expect(status).to_have_text("默认保留")
    grid.locator("#nav-trash").click()
    grid.keyboard.press("ArrowRight")
    grid.keyboard.press("x")
    grid.keyboard.press("Escape")
    expect(stage).to_have_attribute("data-photo", photo)
    # 未绑定按键（j/l）不能触发任何页面动作（x 已为默认不要，k 已分配给 M3 本屏晋级）
    for letter in ("j", "l"):
        grid.keyboard.press(letter)
    expect(stage).to_have_attribute("data-photo", photo)
    payload = grid.evaluate("fetch('/api/session').then(r => r.json())")
    assert payload["dropped"] == []
    # 默认快捷键：x 标不要（自动前进下一张），回退再按 x 恢复保留（留在当前张），a 保护，s 星标
    with grid.expect_response(lambda r: r.url.endswith("/api/decisions") and r.ok):
        grid.keyboard.press("x")
    expect(stage).not_to_have_attribute("data-photo", photo)
    grid.keyboard.press("ArrowLeft")
    expect(stage).to_have_attribute("data-photo", photo)
    expect(status).to_have_text("已标不要")
    grid.keyboard.press("x")
    expect(stage).to_have_attribute("data-photo", photo)
    expect(status).to_have_text("默认保留")
    grid.keyboard.press("a")
    expect(stage).to_have_attribute("data-photo", photo)
    expect(status).to_have_text("已保护")
    grid.keyboard.press("s")
    expect(stage).to_have_attribute("data-photo", photo)
    expect(grid.locator("#wb-star")).to_have_attribute("aria-pressed", "true")
    grid.keyboard.press("a")
    expect(status).to_have_text("默认保留")


def test_customizable_shortcuts_rebind_and_persist(grid: Any) -> None:
    expect = pytest.importorskip("playwright.sync_api").expect
    grid.locator("#nav-library").click()
    drop_btn = grid.locator('#shortcut-list .shortcut-key[data-shortcut="drop"]')
    expect(drop_btn).to_have_text("X")
    drop_btn.click()
    expect(drop_btn).to_have_text("请按按键…")
    grid.keyboard.press("q")
    expect(drop_btn).to_have_text("Q")

    grid.locator("#view-review").click()
    stage = grid.locator("#wb-img-b")
    target_photo = stage.get_attribute("data-photo")
    grid.keyboard.press("x")
    expect(stage).to_have_attribute("data-photo", target_photo)
    expect(grid.locator("#wb-photo-state")).to_have_text("默认保留")
    with grid.expect_response(lambda r: r.url.endswith("/api/decisions") and r.ok):
        grid.keyboard.press("q")
    expect(stage).not_to_have_attribute("data-photo", target_photo)
    grid.keyboard.press("ArrowLeft")
    expect(stage).to_have_attribute("data-photo", target_photo)
    expect(grid.locator("#wb-photo-state")).to_have_text("已标不要")

    grid.reload()
    grid.locator("#nav-library").click()
    expect(drop_btn).to_have_text("Q")
    grid.locator("#shortcut-reset").click()
    expect(drop_btn).to_have_text("X")


def test_wrapup_keeps_keyboard_focus_and_restores_the_trigger(grid: Any) -> None:
    expect = pytest.importorskip("playwright.sync_api").expect
    trigger = grid.locator("#nav-trash")
    trigger.click()
    trash_view = grid.locator("#trash-view")
    expect(trash_view).to_be_visible()
    expect(trigger).to_have_attribute("aria-pressed", "true")
    grid.keyboard.press("Escape")
    expect(trash_view).to_be_hidden()
    expect(grid.locator("#workbench")).to_be_visible()


@pytest.mark.parametrize("width,height", [(1440, 900), (390, 844), (320, 568)])
def test_review_layout_keeps_the_canvas_and_actions_visible(
    grid: Any, width: int, height: int,
) -> None:
    expect = pytest.importorskip("playwright.sync_api").expect
    grid.set_viewport_size({"width": width, "height": height})
    grid.locator("#view-review").click()
    image = grid.locator("#wb-img-b")
    expect(image).to_be_visible()
    grid.wait_for_function("document.querySelector('#wb-img-b').naturalWidth > 0")
    assert grid.evaluate("document.documentElement.scrollWidth === innerWidth")
    assert grid.evaluate("window.scrollY === 0")
    assert image.evaluate("""img => {
        const r = img.getBoundingClientRect(), f = img.parentElement.getBoundingClientRect();
        return f.height >= innerHeight * 0.45 && r.top >= f.top && r.bottom <= f.bottom
          && r.left >= f.left && r.right <= f.right
          && Math.abs(r.width / r.height - img.naturalWidth / img.naturalHeight) < 0.02;
    }""")
    for action in ("#wb-next-photo", "#wb-drop", "#wb-lock", "#wb-skip"):
        expect(grid.locator(action)).to_be_in_viewport(ratio=1)
    grid.locator("#view-grid").click()
    assert grid.evaluate("document.documentElement.scrollWidth === innerWidth")
    expect(grid.get_by_role("navigation", name="按日期跳转")).to_be_visible()
    tile = grid.locator(".photo.focused").get_by_role("button", name="查看照片", exact=False)
    tile.focus()
    grid.keyboard.press("Enter")
    expect(image).to_be_visible()


def test_review_mark_buttons_keep_photo_and_respect_lock(grid: Any) -> None:
    expect = pytest.importorskip("playwright.sync_api").expect
    grid.locator("#view-review").click()
    image = grid.locator("#wb-img-b")
    photo = image.get_attribute("data-photo")
    grid.locator("#wb-info-toggle").click()
    star = grid.get_by_role("button", name="星标", exact=True)
    star.click()
    expect(star).to_have_attribute("aria-pressed", "true")
    grid.locator("#wb-info-toggle").click()
    lock = grid.get_by_role("button", name="保护", exact=True)
    lock.click()
    expect(lock).to_have_attribute("aria-pressed", "true")
    expect(grid.locator("#wb-drop")).to_be_disabled()
    expect(image).to_have_attribute("data-photo", photo)
    lock.click()
    expect(grid.locator("#wb-drop")).to_be_enabled()


def test_grid_batch_feedback_does_not_cover_date_navigation(grid: Any) -> None:
    expect = pytest.importorskip("playwright.sync_api").expect
    grid.set_viewport_size({"width": 1440, "height": 900})
    grid.get_by_role("button", name="整组不要").first.click()
    feedback = grid.locator("#batch-bar")
    expect(feedback).to_be_visible()
    grid.locator(".day-link").nth(1).click()
    assert grid.locator("#grid-view .view-head").evaluate("""head => {
      const heading = document.querySelectorAll('.day > h2')[1];
      const top = heading.getBoundingClientRect().top;
      return Math.abs(top - head.getBoundingClientRect().bottom) < 2;
    }""")


def test_hidden_grid_defers_thumbnail_downloads(grid: Any) -> None:
    """网格隐藏时一张缩略图都不下载。

    Chromium 会把 display:none 里的 loading=lazy 图一次性全部请求出去；939 张的批次
    实测 828 条排队，把连接池占满，审片大图排在队尾迟迟不显示（于是也不算已看）。
    所以缩略图要等到网格真的可见再补 src。
    """
    grid.goto("http://localhost/")  # 首屏就是审片，网格虽已渲染但隐藏
    assert grid.locator("#grid-view").is_hidden()
    assert grid.evaluate(
        "document.querySelectorAll('#grid-view .photo img[src]').length"
    ) == 0
    assert grid.evaluate(
        "document.querySelectorAll('#grid-view .photo img[data-thumb]').length"
    ) > 0
    grid.locator("#view-grid").click()
    grid.wait_for_function("document.querySelectorAll('#grid-view .photo img[src]').length > 0")
    assert grid.locator("#grid-view").is_visible()


def test_switching_from_review_to_grid_highlights_no_far_day(grid: Any) -> None:
    """切到网格后侧栏不能停在看不见的日期上。

    网格隐藏时每个 ``.day`` 的 ``offsetTop`` 都是 0，照此点亮就会停在最后一天
    （真实批次实测停在「无时间」）。
    """
    grid.goto("http://localhost/")
    grid.locator("#view-grid").click()
    grid.locator(".photo.focused").wait_for()
    state = grid.evaluate("""() => {
      const links = [...document.querySelectorAll('.day-link')];
      const days = [...document.querySelectorAll('.day')];
      const top = Math.max(
        document.querySelector('.toast-stack').getBoundingClientRect().bottom,
        document.querySelector('#grid-view .view-head').getBoundingClientRect().bottom,
      );
      let expected = days.findIndex((day) => {
        const r = day.getBoundingClientRect();
        return r.top <= top && r.bottom > top;
      });
      if (expected < 0) {
        expected = days.findIndex((day) => day.getBoundingClientRect().bottom > top);
      }
      return {
        expected,
        active: links.flatMap((link, index) => link.classList.contains('active') ? [index] : []),
        days: days.length,
      };
    }""")
    assert state["active"] in ([], [state["expected"]]), state


def test_default_page_keeps_only_the_culling_loop(rated_grid: Any) -> None:
    """日常页面只留「看照片 → 标要不要 → 确认」。

    分组反馈、诊断开关、一致率、信号数值都是标定用的量具（`cull review --calibrate`），
    不呈现给用户（作者 2026-11-20）。这里断言的是"不呈现"：后端仍能记分组反馈。
    """
    expect = pytest.importorskip("playwright.sync_api").expect
    grid = rated_grid
    payload = grid.evaluate("fetch('/api/session').then(r => r.json())")
    assert payload["signals"]["counts"]["flagged"] > 0, "夹具要有已触发信号，否则测不到东西"
    group = next(g for g in payload["groups"] if g["size"] > 1)

    wrote = grid.evaluate(
        """id => fetch(`/api/groups/${id}/feedback`, {
          method: 'POST', headers: {'Content-Type': 'application/json'},
          body: JSON.stringify({kind: 'mismerge'})}).then(response => response.ok)""",
        group["id"],
    )
    assert wrote is True, "后端接口仍是能力，只是页面不再显示"
    grid.reload()  # 刷新后回到审片，网格渲染好但是隐藏
    grid.locator(".cluster").first.wait_for(state="attached")

    assert grid.evaluate("document.querySelectorAll('.cluster-feedback').length") == 0
    assert grid.get_by_role("button", name="合错了").count() == 0
    assert grid.get_by_role("button", name="漏合了").count() == 0
    assert grid.evaluate("document.querySelector('#calibrate-card').hidden") is True
    assert grid.evaluate("document.querySelector('#agreement').hidden") is True
    assert grid.evaluate("document.querySelector('#agreement-note').hidden") is True

    grid.locator("#view-review").click()
    grid.locator("#wb-info-toggle").click()
    expect(grid.locator("#wb-info-panel")).to_be_visible()
    expect(grid.locator("#wb-info-body")).to_contain_text("×")
    assert grid.evaluate("document.querySelector('#wb-signals').hidden") is True
    assert grid.locator("#wb-signals .signal").count() == 0
    assert grid.evaluate("document.querySelector('#wb-feedback').hidden") is True


def test_calibrate_mode_exposes_the_measuring_tools(calibrated_grid: Any) -> None:
    """只有显式标定时，量具才出现——日常页面不该看到它们。"""
    expect = pytest.importorskip("playwright.sync_api").expect
    grid = calibrated_grid
    assert grid.evaluate("document.body.dataset.calibrate") == "1"
    grid.locator("#nav-library").click()
    assert grid.evaluate("document.querySelector('#calibrate-card').hidden") is False
    assert grid.evaluate("document.querySelector('#diagnostic').closest('label').hidden") is False
    grid.locator("#view-grid").click()
    payload = grid.evaluate("fetch('/api/session').then(r => r.json())")
    group = next(g for g in payload["groups"] if g["size"] > 1)
    grid.locator(f'.cluster[data-cluster="{group["id"]}"] .photo-open').first.click()
    grid.locator("#wb-info-toggle").click()
    expect(grid.get_by_role("button", name="合错了")).to_have_count(1)
    expect(grid.get_by_role("button", name="漏合了")).to_have_count(1)


def test_review_queue_and_strip_show_adjacent_groups_and_navigate(grid: Any) -> None:
    """看片左侧组列表默认收起以释放画布，点击开关后展开并可点选跳转。"""
    expect = pytest.importorskip("playwright.sync_api").expect
    grid.set_viewport_size({"width": 1280, "height": 800})
    grid.locator("#view-review").click()
    grid.locator("#wb-filter-all").click()
    expect(grid.locator("#wb-queue")).to_be_hidden()
    expect(grid.locator("#wb-queue-toggle")).to_have_attribute("aria-expanded", "false")
    grid.locator("#wb-queue-toggle").click()
    expect(grid.locator("#wb-queue")).to_be_visible()
    expect(grid.locator("#wb-queue-toggle")).to_have_attribute("aria-expanded", "true")
    payload = grid.evaluate("fetch('/api/session').then(r => r.json())")
    groups = payload["groups"]
    assert len(groups) >= 3
    grid.locator("#wb-queue-list .queue-item").first.click()
    expect(grid.locator("#wb-queue-list .queue-item")).to_have_count(len(groups))
    expect(grid.locator("#wb-strip .strip-group")).to_have_count(min(len(groups), 7))
    second = groups[1]
    grid.locator(f'#wb-queue-list .queue-item[data-cluster="{second["id"]}"]').click()
    expect(grid.locator("#wb-img-b")).to_have_attribute(
        "data-photo", str(second["photos"][0]["id"])
    )
    expect(grid.locator("#wb-strip .strip-group.is-current-group")).to_have_attribute(
        "data-cluster", str(second["id"])
    )


def test_review_inbox_filters_done_groups_and_shows_empty_state_with_all_switch(grid: Any) -> None:
    """看片默认「全部」稳定时间轴且自动定位第 1 组未看；切到「待看」才排除已看组，全看完留空态。"""
    expect = pytest.importorskip("playwright.sync_api").expect
    grid.set_viewport_size({"width": 1280, "height": 800})
    payload = grid.evaluate("fetch('/api/session').then(r => r.json())")
    groups = payload["groups"]
    statuses = payload["review"]["statuses"]
    unviewed = [g for g in groups if statuses.get(str(g["id"])) != "done"]
    assert len(unviewed) >= 3
    first_id = unviewed[0]["id"]
    second_id = unviewed[1]["id"]

    # 1. 在总览将第 1 个未看组「标为已看」，刷新进入看片默认「全部」时间轴并自动定位到第 1 组未看
    first_cluster = grid.locator(f'.cluster[data-cluster="{first_id}"]')
    with grid.expect_response(lambda r: r.url.endswith(f"/groups/{first_id}/review") and r.ok):
        first_cluster.get_by_role("button", name="标为已看").click()
    expect(first_cluster.get_by_role("button", name="已看 ✓")).to_be_visible()

    grid.goto("http://localhost/#/review")
    grid.reload()
    grid.locator("#workbench").wait_for()
    expect(grid.locator("#wb-filter-all")).to_have_attribute("aria-pressed", "true")
    expect(grid.locator("#wb-queue-list .queue-item")).to_have_count(len(groups))
    expect(grid.locator("#wb-img-b")).to_have_attribute(
        "data-photo", str(unviewed[1]["photos"][0]["id"])
    )
    # 稳定时间轴下按 ArrowLeft 可随时退回前面已看组
    grid.keyboard.press("ArrowLeft")
    expect(grid.locator("#wb-img-b")).to_have_attribute(
        "data-photo", str(unviewed[0]["photos"][0]["id"])
    )
    grid.keyboard.press("ArrowDown")
    expect(grid.locator("#wb-img-b")).to_have_attribute(
        "data-photo", str(unviewed[1]["photos"][0]["id"])
    )

    # 主动切到「待看」筛选时排除已看组，切回「全部」可再看到全部组
    grid.locator("#wb-filter-unreviewed").click()
    expect(grid.locator("#wb-filter-unreviewed")).to_have_attribute("aria-pressed", "true")
    expect(grid.locator("#wb-queue-list .queue-item")).to_have_count(len(unviewed) - 1)
    expect(grid.locator(f'#wb-queue-list .queue-item[data-cluster="{first_id}"]')).to_have_count(0)
    expect(grid.locator(f'#wb-strip .strip-group[data-cluster="{first_id}"]')).to_have_count(0)

    grid.locator("#wb-filter-all").click()
    expect(grid.locator("#wb-filter-all")).to_have_attribute("aria-pressed", "true")
    expect(grid.locator("#wb-queue-list .queue-item")).to_have_count(len(groups))
    expect(grid.locator(f'#wb-queue-list .queue-item[data-cluster="{first_id}"]')).to_have_count(1)
    expect(grid.locator(f'#wb-strip .strip-group[data-cluster="{first_id}"]')).to_have_count(1)

    # 2. 切回总览，「整组不要」应联动把第 2 组标为已看，撤销后恢复待看
    grid.locator("#view-grid").click()
    second_cluster = grid.locator(f'.cluster[data-cluster="{second_id}"]')
    with grid.expect_response(lambda r: r.url.endswith("/api/decisions/batch") and r.ok):
        second_cluster.get_by_role("button", name="整组不要").click()
    expect(second_cluster.get_by_role("button", name="已看 ✓")).to_be_visible()
    grid.locator("#only-unviewed").check()
    expect(grid.locator(f'.cluster[data-cluster="{second_id}"]')).to_have_count(0)
    grid.locator("#only-unviewed").uncheck()
    with grid.expect_response(lambda r: "/api/decisions/batch/" in r.url and r.ok):
        grid.locator("#batch-undo").click()
    expect(second_cluster.get_by_role("button", name="标为已看")).to_be_visible()

    # 3. 用「当天标为已看」快速清空全部待看组后，切「待看」停留在空态并提供「查看全部照片」
    while (remaining_days := grid.locator(".day-mark-done").count()) > 0:
        grid.locator(".day-mark-done").first.click()
        expect(grid.locator(".day-mark-done")).to_have_count(remaining_days - 1)
    expect(grid.locator(".day-mark-done")).to_have_count(0)

    grid.locator("#view-review").click()
    grid.locator("#wb-filter-unreviewed").click()
    expect(grid.locator("#workbench")).to_be_visible()
    expect(grid.locator("#wb-empty")).to_be_visible()
    expect(grid.locator("#wb-show-all")).to_be_visible()
    grid.locator("#wb-show-all").click()
    expect(grid.locator("#wb-empty")).to_be_hidden()
    expect(grid.locator("#wb-img-b")).to_be_visible()


def test_review_stable_timeline_auto_advance_and_boundary_hud(grid: Any) -> None:
    """稳定时间轴回退、待看模式会话保活、标不要自动前进以及方向键边界 HUD。"""
    expect = pytest.importorskip("playwright.sync_api").expect
    payload = grid.evaluate("fetch('/api/session').then(r => r.json())")
    groups = payload["groups"]
    statuses = payload["review"]["statuses"]
    unviewed = [g for g in groups if statuses.get(str(g["id"])) != "done"]
    assert len(groups) >= 3
    assert len(unviewed) >= 2
    first_photo = str(groups[0]["photos"][0]["id"])
    first_unviewed_photo = str(unviewed[0]["photos"][0]["id"])
    second_unviewed_photo = str(unviewed[1]["photos"][0]["id"])

    grid.goto("http://localhost/#/review")
    grid.reload()
    stage = grid.locator("#wb-img-b")
    expect(stage).to_be_visible()
    expect(grid.locator("#wb-filter-all")).to_have_attribute("aria-pressed", "true")

    # 默认进入「全部」稳定时间轴，且初始焦点自动定位到第 1 组未看
    expect(stage).to_have_attribute("data-photo", first_unviewed_photo)

    # 随时按 ArrowUp 可回退到前面已看组，到达首张/首组时给轻 HUD 提示
    grid.keyboard.press("ArrowUp")
    expect(stage).to_have_attribute("data-photo", first_photo)
    grid.keyboard.press("ArrowLeft")
    expect(grid.locator("#wb-hud-text")).to_have_text("已是第一张")
    grid.keyboard.press("ArrowUp")
    expect(grid.locator("#wb-hud-text")).to_have_text("已是第一组")

    # 切到「待看」筛选：看完当前组后往后翻组，按 ArrowUp 仍能退回本次会话刚看过的组
    grid.locator("#wb-filter-unreviewed").click()
    grid.wait_for_function("document.querySelector('#wb-img-b').naturalWidth > 0")
    cur_in_unreviewed = stage.get_attribute("data-photo")
    grid.keyboard.press("ArrowDown")
    expect(stage).not_to_have_attribute("data-photo", cur_in_unreviewed)
    grid.keyboard.press("ArrowUp")
    expect(stage).to_have_attribute("data-photo", cur_in_unreviewed)

    # 切回全部，单图模式下按 X 标不要自动前进下一张，回退确认处于 drop 状态，再按 X 恢复保留不跳转
    grid.locator("#wb-filter-all").click()
    if grid.locator("#wb-compare-grid").is_visible():
        grid.keyboard.press("d")
    current_photo = stage.get_attribute("data-photo")
    with grid.expect_response(lambda r: r.url.endswith("/api/decisions") and r.ok):
        grid.keyboard.press("x")
    expect(stage).not_to_have_attribute("data-photo", current_photo)
    grid.keyboard.press("ArrowLeft")
    expect(stage).to_have_attribute("data-photo", current_photo)
    expect(grid.locator("#wb-photo-state")).to_have_text("已标不要")
    grid.keyboard.press("x")
    expect(stage).to_have_attribute("data-photo", current_photo)
    expect(grid.locator("#wb-photo-state")).to_have_text("默认保留")
    expect(grid.locator("#wb-counts")).not_to_contain_text("本组已看")
    assert second_unviewed_photo != first_unviewed_photo


def test_trash_view_quarantines_after_confirm_and_restores_batch(
    writable_library: LibraryManifest, tmp_path: Path
) -> None:
    """待删清单：点击移出先预览弹窗确认再搬盘，并可从历史批次一键放回。"""
    playwright = pytest.importorskip("playwright.sync_api")
    expect = playwright.expect
    db = tmp_path / "trial.sqlite"
    index.scan_folder(writable_library.library_root, db)
    group.rebuild(db)
    with (
        TestClient(create_app(db, tmp_path / "thumbs", calibrate=False)) as client,
        playwright.sync_playwright() as p,
    ):
        browser = _launch_browser(p)
        context = browser.new_context(viewport={"width": 1280, "height": 800})
        page = context.new_page()

        def serve(route: Any) -> None:
            request = route.request
            response = client.request(
                request.method,
                request.url,
                content=request.post_data_buffer,
                headers=request.headers,
            )
            route.fulfill(
                status=response.status_code,
                headers=dict(response.headers),
                body=response.content,
            )

        page.route("**/*", serve)
        page.goto("http://localhost/")
        page.locator("#wb-img-b").wait_for()

        payload = page.evaluate("fetch('/api/session').then(r => r.json())")
        target_photo = payload["groups"][0]["photos"][0]
        target_path = Path(str(target_photo["path"]))
        assert target_path.exists()

        with page.expect_response(lambda r: r.url.endswith("/api/decisions") and r.ok):
            page.locator("#wb-drop").click()
        page.locator("#nav-trash").click()
        expect(page.locator("#wrapup-count")).to_have_text("1")
        expect(page.locator("#wrapup-purge")).to_be_enabled()

        # 点按钮仅弹出预览，原片尚未移走
        with page.expect_response(lambda r: r.url.endswith("/api/quarantine/preview") and r.ok):
            page.locator("#wrapup-purge").click()
        expect(page.locator("#purge-modal")).to_be_visible()
        expect(page.locator("#purge-modal-summary")).to_contain_text("1 张")
        assert target_path.exists()

        # 二次确认后才移入隔离目录，待删清单清零、批次历史出现
        with page.expect_response(lambda r: r.url.endswith("/api/quarantine/purge") and r.ok):
            page.locator("#purge-modal-confirm").click()
        expect(page.locator("#purge-modal")).to_be_hidden()
        expect(page.locator("#wrapup-count")).to_have_text("0")
        assert not target_path.exists()
        expect(page.locator("#quarantine-history")).to_be_visible()
        expect(page.locator("#quarantine-batches .quarantine-batch")).to_have_count(1)

        # 点击「全部放回」原路恢复
        with page.expect_response(lambda r: r.url.endswith("/api/quarantine/restore") and r.ok):
            page.locator("#quarantine-batches .quarantine-batch").get_by_role(
                "button", name="全部放回"
            ).click()
        assert target_path.exists()
        expect(page.locator("#quarantine-batches .quarantine-batch")).to_contain_text("已全部放回")

        context.close()
        browser.close()


def test_theme_toggle_switches_and_persists_across_reload(grid: Any) -> None:
    """默认暗黑主题，点击切换日光模式后持久化，刷新保持日光，再切回暗黑。"""
    expect = pytest.importorskip("playwright.sync_api").expect
    toggle = grid.locator("#theme-toggle")
    expect(toggle).to_be_visible()
    assert grid.evaluate("document.documentElement.dataset.theme") == "dark"
    expect(grid.locator("#theme-toggle-label")).to_have_text("日光")

    toggle.click()
    assert grid.evaluate("document.documentElement.dataset.theme") == "light"
    assert grid.evaluate("localStorage.getItem('cull:theme')") == "light"
    expect(grid.locator("#theme-toggle-label")).to_have_text("暗黑")

    grid.reload()
    grid.locator("#theme-toggle").wait_for()
    assert grid.evaluate("document.documentElement.dataset.theme") == "light"
    expect(grid.locator("#theme-toggle-label")).to_have_text("暗黑")

    toggle.click()
    assert grid.evaluate("document.documentElement.dataset.theme") == "dark"
    assert grid.evaluate("localStorage.getItem('cull:theme')") == "dark"
    expect(grid.locator("#theme-toggle-label")).to_have_text("日光")


def test_launch_screen_opens_folder_switches_theme_and_toggles_shortcut_modal(
    writable_library: LibraryManifest, tmp_path: Path
) -> None:
    """无图库启动显示引导页，支持切主题、输入路径开扫进入暗房、? 快捷键浮层与切库返回。"""
    playwright = pytest.importorskip("playwright.sync_api")
    expect = playwright.expect
    folder = writable_library.library_root / "scene-01"
    recent_file = tmp_path / "recent.json"

    with (
        TestClient(create_app(None, None, recent_file=recent_file)) as client,
        playwright.sync_playwright() as p,
    ):
        browser = _launch_browser(p)
        context = browser.new_context(viewport={"width": 1440, "height": 900})
        page = context.new_page()

        def serve(route: Any) -> None:
            request = route.request
            response = client.request(
                request.method,
                request.url,
                content=request.post_data_buffer,
                headers=request.headers,
            )
            route.fulfill(
                status=response.status_code,
                headers=dict(response.headers),
                body=response.content,
            )

        page.route("**/*", serve)
        page.goto("http://localhost/")

        expect(page.locator("#launch-view")).to_be_visible()
        expect(page.locator("#app-rail")).to_be_hidden()
        expect(page.locator("#workbench")).to_be_hidden()
        assert page.evaluate("document.body.dataset.launchTransition") == "iris-relay"

        # 启动页右上角切换暗黑 / 日光模式
        page.locator("#launch-theme-toggle").click()
        assert page.evaluate("document.documentElement.dataset.theme") == "light"
        page.locator("#launch-theme-toggle").click()
        assert page.evaluate("document.documentElement.dataset.theme") == "dark"

        # 错误路径温和行内提示
        page.locator("#launch-folder-input").fill(str(tmp_path / "not-found"))
        page.locator("#launch-open-btn").click()
        expect(page.locator("#launch-error")).to_be_visible()
        expect(page.locator("#launch-error")).to_contain_text("找不到这个文件夹")

        # 输入真实合成样张目录并进入暗房
        page.locator("#launch-folder-input").fill(str(folder))
        with page.expect_response(lambda r: r.url.endswith("/api/workspace/open") and r.ok):
            page.locator("#launch-open-btn").click()

        expect(page.locator("#launch-view")).to_be_hidden()
        expect(page.locator("#app-rail")).to_be_visible()
        expect(page.locator("#workbench")).to_be_visible()
        expect(page.locator("#iris-portal")).to_be_hidden()

        # 暗房按 ? 唤出快捷键轻浮层，Esc 关闭
        page.keyboard.press("?")
        expect(page.locator("#shortcut-modal")).to_be_visible()
        page.keyboard.press("Escape")
        expect(page.locator("#shortcut-modal")).to_be_hidden()

        # 点击左侧光圈 Logo 切回引导页，可见返回按钮与最近打开记录
        page.locator("#rail-brand-btn").click()
        expect(page.locator("#launch-view")).to_be_visible()
        expect(page.locator("#launch-back")).to_be_visible()
        expect(page.locator("#launch-recent")).to_be_visible()
        expect(page.locator("#launch-recent-list .launch-recent-item")).to_have_count(1)

        # 切换到保留的方案 1（matrix）后点击最近打开，验证两套过场均可正常进入暗房
        assert page.evaluate("window.__cullSetLaunchTransition('matrix')") == "matrix"
        assert page.evaluate("document.body.dataset.launchTransition") == "matrix"
        with page.expect_response(lambda r: r.url.endswith("/api/workspace/open") and r.ok):
            page.locator("#launch-recent-list .launch-recent-item").first.click()
        expect(page.locator("#launch-view")).to_be_hidden()
        expect(page.locator("#workbench")).to_be_visible()
        expect(page.locator("#iris-portal")).to_be_hidden()

        # 恢复默认接力方案，再验证返回按钮
        page.locator("#rail-brand-btn").click()
        assert page.evaluate("window.__cullSetLaunchTransition('iris-relay')") == "iris-relay"
        page.locator("#launch-back").click()
        expect(page.locator("#launch-view")).to_be_hidden()
        expect(page.locator("#workbench")).to_be_visible()

        context.close()
        browser.close()


def test_review_group_dots_and_cross_group_anchor(grid: Any) -> None:
    """多张组展示可点击微圆点与托盘微标签，跨组移动轻现组锚点提示，单张组自动隐藏圆点。"""
    expect = pytest.importorskip("playwright.sync_api").expect
    grid.set_viewport_size({"width": 1280, "height": 800})
    grid.locator("#view-review").click()
    grid.locator("#wb-filter-all").click()
    payload = grid.evaluate("fetch('/api/session').then(r => r.json())")
    groups = payload["groups"]
    multi_idx, multi = next((i, g) for i, g in enumerate(groups) if g["size"] >= 3)
    single = next((g for g in groups if g["size"] == 1), None)

    # 通过组列表跳到多张组，切到单图视图验证组内微圆点数量、点击跳转与不要/保护圆点语义
    grid.locator("#wb-queue-toggle").click()
    grid.locator(f'#wb-queue-list .queue-item[data-cluster="{multi["id"]}"]').click()
    grid.locator("#wb-queue-toggle").click()
    if grid.locator("#wb-compare-grid").is_visible():
        grid.keyboard.press("d")

    dots = grid.locator("#wb-group-dots")
    expect(dots).to_be_visible()
    expect(dots.locator(".wb-group-dot")).to_have_count(multi["size"])
    expect(dots.locator(".wb-group-dot").first).to_have_class(
        "wb-group-dot is-current"
    )

    # 点击第 3 个圆点跳到组内第 3 张
    dots.locator(".wb-group-dot").nth(2).click()
    expect(grid.locator("#wb-img-b")).to_have_attribute(
        "data-photo", str(multi["photos"][2]["id"])
    )
    expect(dots.locator(".wb-group-dot").nth(2)).to_have_attribute("aria-current", "true")

    # 底部胶片带当前分组托盘展示微标签
    current_tray = grid.locator("#wb-strip .strip-group.is-current-group")
    expect(current_tray.locator(".strip-group-head")).to_be_visible()
    expect(current_tray.locator(".strip-group-label")).to_contain_text(f"{multi['size']}张")

    # 跨组移动触发顶部轻锚点胶囊
    if multi_idx + 1 < len(groups):
        grid.keyboard.press("ArrowDown")
        expected_pos = multi_idx + 2
        expected_size = groups[multi_idx + 1]["size"]
    else:
        grid.keyboard.press("ArrowUp")
        expected_pos = multi_idx
        expected_size = groups[multi_idx - 1]["size"]
    anchor = grid.locator("#wb-group-anchor")
    expect(anchor).to_contain_text(f"第 {expected_pos} / {len(groups)} 组")
    expect(anchor).to_contain_text(f"{expected_size} 张")

    # 单张组时隐藏组内圆点
    if single is not None:
        grid.locator("#wb-queue-toggle").click()
        grid.locator(f'#wb-queue-list .queue-item[data-cluster="{single["id"]}"]').click()
        expect(dots).to_be_hidden()



def test_library_clustering_settings_rebuilds_groups_in_ui(grid: Any) -> None:
    """图库页可查看模型状态、调整分组模式与参数并实时重分组。"""
    expect = pytest.importorskip("playwright.sync_api").expect
    grid.locator("#nav-library").click()
    expect(grid.locator("#clustering-card")).to_be_visible()
    expect(grid.locator("#cfg-group-mode")).to_have_value("auto")

    grid.locator("#cfg-group-mode").select_option("time")
    grid.locator("#cfg-window-s").fill("0")
    with grid.expect_response(lambda r: r.url.endswith("/api/group/rebuild") and r.ok):
        grid.locator("#btn-rebuild-group").click()

    expect(grid.locator("#clustering-status")).to_be_visible()
    expect(grid.locator("#clustering-status")).to_contain_text("分组完成")
    expect(grid.locator("#window-note")).to_contain_text("仅按拍摄时间")


def test_workbench_live_photo_badge_fallback_and_zoom(tmp_path: Path) -> None:
    """暗房打开 Live Photo：显示 LIVE 徽标，解码失败回落静态图并提示，Enter 看 100% 原图。"""
    playwright = pytest.importorskip("playwright.sync_api")
    expect = playwright.expect
    from PIL import Image

    photos = tmp_path / "live-album"
    photos.mkdir()
    Image.new("RGB", (64, 64), (40, 120, 200)).save(photos / "IMG_1001.jpg", "JPEG")
    (photos / "IMG_1001.MOV").write_bytes(b"not-a-real-hevc-stream")
    db = tmp_path / "live.sqlite"
    index.scan_folder(photos, db)
    group.rebuild(db)

    with (
        TestClient(create_app(db, tmp_path / "thumbs", calibrate=False)) as client,
        playwright.sync_playwright() as p,
    ):
        browser = _launch_browser(p)
        context = browser.new_context(viewport={"width": 820, "height": 420})
        page = context.new_page()

        def serve(route: Any) -> None:
            req = route.request
            resp = client.request(
                req.method, req.url, content=req.post_data_buffer, headers=req.headers,
            )
            route.fulfill(
                status=resp.status_code, headers=dict(resp.headers), body=resp.content,
            )

        page.route("**/*", serve)
        page.goto("http://localhost/")
        page.locator("#wb-live-badge").wait_for()
        expect(page.locator("#wb-live-badge")).to_be_visible()
        # 假字节流触发浏览器解码 error，应回落静态图并显示提示
        expect(page.locator("#wb-live-fallback")).to_be_visible()
        expect(page.locator("#wb-img-b")).to_be_visible()
        # Enter 切 100% 缩放：隐藏 LIVE 徽标与降级提示，切原图 /full/
        page.keyboard.press("Enter")
        expect(page.locator("#wb-live-badge")).to_be_hidden()
        expect(page.locator("#wb-img-b")).to_have_attribute("src", "/full/1")
        context.close()
        browser.close()


def test_video_overview_facet_album_filter_grid_preview_and_darkroom(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """独立视频：总览入口、相册筛选、网格预览开关、暗房播放与兼容回退。"""
    playwright = pytest.importorskip("playwright.sync_api")
    expect = playwright.expect
    from PIL import Image

    from cull import video

    # 本用例写入假 .mp4 字节流以验证占位符与兼容回退，禁用真实 ffmpeg（P0）
    monkeypatch.setattr(video.FfmpegVideoBackend, "is_available", lambda self: False)

    photos = tmp_path / "mixed-album"
    photos.mkdir()
    Image.new("RGB", (64, 64), (30, 100, 180)).save(photos / "IMG_0001.jpg", "JPEG")
    (photos / "CLIP_0002.mp4").write_bytes(b"not-a-real-mp4-stream")
    db = tmp_path / "mixed.sqlite"
    index.scan_folder(photos, db)
    group.rebuild(db)

    compat_requests: list[str] = []

    with (
        TestClient(create_app(db, tmp_path / "thumbs", calibrate=False)) as client,
        playwright.sync_playwright() as p,
    ):
        browser = _launch_browser(p)
        context = browser.new_context(viewport={"width": 1024, "height": 640})
        page = context.new_page()

        def serve(route: Any) -> None:
            req = route.request
            if "compat=1" in req.url:
                compat_requests.append(req.url)
            resp = client.request(
                req.method, req.url, content=req.post_data_buffer, headers=req.headers,
            )
            route.fulfill(
                status=resp.status_code, headers=dict(resp.headers), body=resp.content,
            )

        page.route("**/*", serve)
        page.goto("http://localhost/#/overview")
        page.locator("#ov-facets-card").wait_for()

        # 总览页视频 facet 点击直达 #/album?media=video
        video_facet = page.locator("#ov-facets-grid .ov-facet-card", has_text="视频")
        expect(video_facet).to_be_visible()
        video_facet.click()
        expect(page.locator("#grid-view")).to_be_visible()
        assert "media=video" in page.url
        expect(page.locator("#album-active-filters")).to_contain_text("仅看视频")
        expect(page.locator("#timeline .photo.is-video")).to_have_count(1)
        expect(page.locator("#timeline .photo")).to_have_count(1)
        expect(page.locator("#timeline .photo.is-video .photo-video-badge")).to_be_visible()

        # 网格预览模式开关持久化到 localStorage
        preview_select = page.locator("#grid-video-preview-mode")
        expect(preview_select).to_have_value("viewport")
        preview_select.select_option("hover")
        assert page.evaluate("localStorage.getItem('cull:grid-video-preview')") == "hover"
        page.reload()
        page.locator("#grid-view").wait_for()
        expect(page.locator("#grid-video-preview-mode")).to_have_value("hover")
        page.locator("#grid-video-preview-mode").select_option("viewport")
        assert page.evaluate("localStorage.getItem('cull:grid-video-preview')") == "viewport"

        # 点击视频进入暗房
        page.locator("#timeline .photo.is-video .photo-open").click()
        expect(page.locator("#wb-video")).to_be_visible()
        expect(page.locator("#wb-video-controls")).to_be_visible()
        expect(page.locator("#wb-video-badge")).to_contain_text("VIDEO")
        expect(page.locator("#wb-100")).to_be_disabled()

        # 海报帧 404 时底部胶片带缩略图自动切为视频占位符
        strip_video = page.locator("#wb-strip .strip-item.is-video")
        expect(strip_video).to_be_visible()
        expect(strip_video.locator("img")).to_be_hidden()
        expect(strip_video.locator(".strip-video-placeholder")).to_be_visible()

        # 假流解码失败应自动尝试 ?compat=1 并展示优雅降级提示
        expect(page.locator("#wb-video-fallback")).to_be_visible()
        assert any("/video/" in u and "compat=1" in u for u in compat_requests)

        # M 键切换静音并持久化
        mute_btn = page.locator("#wb-video-mute")
        expect(mute_btn).to_have_attribute("aria-pressed", "true")
        page.keyboard.press("m")
        expect(mute_btn).to_have_attribute("aria-pressed", "false")
        assert page.evaluate("localStorage.getItem('cull:media-muted')") == "0"
        page.keyboard.press("m")
        expect(mute_btn).to_have_attribute("aria-pressed", "true")

        # Space 播放/暂停不离开当前视频，←/→ 仍可切到另一条媒体
        current_id = page.locator("#wb-video").get_attribute("data-photo")
        page.keyboard.press(" ")
        expect(page.locator("#wb-video")).to_have_attribute("data-photo", current_id)
        page.keyboard.press("ArrowLeft")
        if page.locator("#wb-img-b").is_hidden():
            page.keyboard.press("ArrowRight")
        expect(page.locator("#wb-img-b")).to_be_visible()

        context.close()
        browser.close()


def test_live_photo_sound_hover_hold_and_compat_fallback(tmp_path: Path) -> None:
    """Live Photo：M 静音开关持久化、悬停与按住预览松开恢复静态帧、失败自动尝试 ?compat=1。"""
    playwright = pytest.importorskip("playwright.sync_api")
    expect = playwright.expect
    from PIL import Image

    photos = tmp_path / "live-enhanced"
    photos.mkdir()
    Image.new("RGB", (64, 64), (80, 140, 210)).save(photos / "IMG_3001.jpg", "JPEG")
    (photos / "IMG_3001.MOV").write_bytes(b"fake-hevc-live-bytes")
    db = tmp_path / "live-enhanced.sqlite"
    index.scan_folder(photos, db)
    group.rebuild(db)

    compat_requests: list[str] = []

    with (
        TestClient(create_app(db, tmp_path / "thumbs", calibrate=False)) as client,
        playwright.sync_playwright() as p,
    ):
        browser = _launch_browser(p)
        context = browser.new_context(viewport={"width": 900, "height": 540})
        page = context.new_page()

        def serve(route: Any) -> None:
            req = route.request
            if "/live/" in req.url and "compat=1" in req.url:
                compat_requests.append(req.url)
            resp = client.request(
                req.method, req.url, content=req.post_data_buffer, headers=req.headers,
            )
            route.fulfill(
                status=resp.status_code, headers=dict(resp.headers), body=resp.content,
            )

        page.route("**/*", serve)
        page.goto("http://localhost/")
        page.locator("#wb-live-badge").wait_for()
        expect(page.locator("#wb-live-mute")).to_be_visible()
        expect(page.locator("#wb-live-mute")).to_have_attribute("aria-pressed", "true")

        # 失败后自动请求 /live/1?compat=1 并回落静态图
        expect(page.locator("#wb-live-fallback")).to_be_visible()
        assert any("/live/1" in u and "compat=1" in u for u in compat_requests)

        # M 键切换 Live Photo 声音偏好并持久化
        page.keyboard.press("m")
        expect(page.locator("#wb-live-mute")).to_have_attribute("aria-pressed", "false")
        assert page.evaluate("localStorage.getItem('cull:media-muted')") == "0"
        page.locator("#wb-live-mute").click()
        expect(page.locator("#wb-live-mute")).to_have_attribute("aria-pressed", "true")
        assert page.evaluate("localStorage.getItem('cull:media-muted')") == "1"

        # 模拟可播放状态，验证按住与桌面悬停触发动态视频、松开/移出恢复静态帧
        page.evaluate("""() => {
          const v = document.getElementById('wb-live-video');
          v.dataset.failed = '';
          v.play = () => Promise.resolve();
          v.pause = () => {};
        }""")
        frame = page.locator("#wb-frame")
        frame.dispatch_event("pointerdown", {"button": 0, "pointerType": "mouse"})
        expect(page.locator("#wb-live-video")).to_be_visible()
        frame.dispatch_event("pointerup", {"button": 0, "pointerType": "mouse"})
        expect(page.locator("#wb-live-video")).to_be_hidden()
        expect(page.locator("#wb-img-b")).to_be_visible()

        frame.dispatch_event("pointerenter", {"pointerType": "mouse"})
        page.wait_for_timeout(320)
        expect(page.locator("#wb-live-video")).to_be_visible()
        frame.dispatch_event("pointerleave", {"pointerType": "mouse"})
        expect(page.locator("#wb-live-video")).to_be_hidden()
        expect(page.locator("#wb-img-b")).to_be_visible()

        context.close()
        browser.close()


def test_library_video_support_card_and_setup_fallback(grid: Any) -> None:
    """图库页展示视频支持状态卡，未启用时点击一键启用失败可回落展示 uv sync --extra video。"""
    expect = pytest.importorskip("playwright.sync_api").expect

    session_data = grid.evaluate("fetch('/api/session').then(r => r.json())")
    session_data["video_available"] = False

    def mock_session(route: Any) -> None:
        route.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps(session_data),
        )

    def mock_setup(route: Any) -> None:
        route.fulfill(
            status=503,
            content_type="application/json",
            body=json.dumps({
                "ok": False,
                "video_available": False,
                "detail": "模拟离线环境无法安装",
                "error": "模拟离线环境无法安装",
                "command": "uv sync --extra video",
            }),
        )

    grid.route("**/api/session", mock_session)
    grid.route("**/api/video/setup", mock_setup)
    grid.reload()
    grid.locator("#nav-library").wait_for()
    grid.locator("#nav-library").click()
    expect(grid.locator("#video-support-card")).to_be_visible()
    expect(grid.locator("#btn-setup-video")).to_be_visible()
    grid.locator("#btn-setup-video").click()
    expect(grid.locator("#video-setup-fallback")).to_be_visible()
    expect(grid.locator("#video-setup-cmd")).to_contain_text("uv sync --extra video")
    expect(grid.locator("#video-setup-status")).to_contain_text("模拟离线环境无法安装")
    grid.unroute("**/api/video/setup")
    grid.unroute("**/api/session")


def test_library_cache_info_card_and_reveal_cache(grid: Any) -> None:
    """图库页展示本地缓存占用与目录路径，支持打开缓存目录及失败回落复制路径。"""
    expect = pytest.importorskip("playwright.sync_api").expect

    grid.locator("#nav-library").click()
    card = grid.locator("#cache-info-card")
    expect(card).to_be_visible()
    expect(card).to_contain_text("均为只读预览缓存，可随时手动清理，不会影响原片。")
    expect(grid.locator("#cache-total-bytes")).not_to_have_text("—")
    expect(grid.locator("#cache-thumbs-bytes")).not_to_have_text("—")
    expect(grid.locator("#cache-video-bytes")).not_to_have_text("—")
    expect(grid.locator("#cache-db-bytes")).not_to_have_text("—")
    cache_dir = grid.locator("#cache-dir-path").inner_text().strip()
    assert cache_dir and cache_dir != "—"

    # 成功打开缓存目录
    grid.route(
        "**/api/workspace/reveal-cache",
        lambda route: route.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps({"ok": True, "cache_dir": cache_dir}),
        ),
    )
    grid.locator("#btn-reveal-cache").click()
    expect(grid.locator("#cache-reveal-status")).to_contain_text("已")
    grid.unroute("**/api/workspace/reveal-cache")

    # 失败时给出提示并露出复制路径回落按钮
    grid.route(
        "**/api/workspace/reveal-cache",
        lambda route: route.fulfill(
            status=503,
            content_type="application/json",
            body=json.dumps({
                "ok": False,
                "cache_dir": cache_dir,
                "detail": "headless-no-gui",
            }),
        ),
    )
    grid.locator("#btn-reveal-cache").click()
    expect(grid.locator("#cache-reveal-status")).to_contain_text("headless-no-gui")
    expect(grid.locator("#btn-copy-cache-dir")).to_be_visible()
    grid.unroute("**/api/workspace/reveal-cache")


def test_m3_compare_auto_2up_4up_d_toggle_and_live_refill(grid: Any) -> None:
    """M3 快速对比：多张组自动进 4 格、D 键切换 1/2/4 格、1-4 选槽、淘汰就地补位与胶片带换槽。"""
    expect = pytest.importorskip("playwright.sync_api").expect
    grid.set_viewport_size({"width": 1280, "height": 800})
    payload = grid.evaluate("fetch('/api/session').then(r => r.json())")
    burst = next(g for g in payload["groups"] if g["size"] >= 5)
    ids = [str(p["id"]) for p in burst["photos"]]

    grid.locator(f'.photo[data-photo="{ids[0]}"] .photo-open').click()
    compare = grid.locator("#wb-compare-grid")
    expect(compare).to_be_visible()
    expect(compare).to_have_attribute("data-count", "4")
    expect(compare.locator(".compare-slot")).to_have_count(4)
    expect(compare.locator(".compare-slot").nth(0)).to_have_class("compare-slot is-focused")

    # D 键循环切换 4 -> 1 -> 2 -> 4
    grid.keyboard.press("d")
    expect(compare).to_be_hidden()
    expect(grid.locator("#wb-img-b")).to_be_visible()
    grid.keyboard.press("d")
    expect(compare).to_be_visible()
    expect(compare).to_have_attribute("data-count", "2")
    expect(compare.locator(".compare-slot")).to_have_count(2)
    grid.keyboard.press("d")
    expect(compare).to_have_attribute("data-count", "4")

    # 按 2 聚焦第 2 槽，按 x 淘汰后自动就地补入组内第 5 张
    grid.keyboard.press("2")
    expect(compare.locator(".compare-slot").nth(1)).to_have_class("compare-slot is-focused")
    with grid.expect_response(lambda r: r.url.endswith("/api/decisions") and r.ok):
        grid.keyboard.press("x")
    expect(compare.locator(".compare-slot")).to_have_count(4)
    expect(compare.locator(".compare-slot").nth(1)).to_have_attribute("data-photo", ids[4])

    # 点击底部胶片带中未在对比池里的照片，将其换入当前聚焦槽位
    grid.locator(f'#wb-strip .strip-item[data-photo="{ids[1]}"]').click()
    expect(compare.locator(".compare-slot").nth(1)).to_have_attribute("data-photo", ids[1])

    # 空间稳定：同组内继续淘汰到仅剩 2 张保留图，仍维持 2x2 is-quad 网格不跳变 1x2
    grid.keyboard.press("1")
    with grid.expect_response(lambda r: r.url.endswith("/api/decisions") and r.ok):
        grid.keyboard.press("x")
    grid.keyboard.press("3")
    with grid.expect_response(lambda r: r.url.endswith("/api/decisions") and r.ok):
        grid.keyboard.press("x")
    expect(compare).to_have_class("wb-compare-grid is-quad")
    expect(compare.locator(".compare-slot")).to_have_count(4)
    expect(compare.locator(".compare-slot.is-empty")).to_have_count(1)


def test_m3_compare_k_pick_and_drop_rest_with_z_undo_toast(grid: Any) -> None:
    """M3 本屏晋级：K 仅淘汰本屏其余并补入未看图，最后一批才推进下一组，Z 键撤回。"""
    expect = pytest.importorskip("playwright.sync_api").expect
    grid.set_viewport_size({"width": 1280, "height": 800})
    payload = grid.evaluate("fetch('/api/session').then(r => r.json())")
    burst_idx, burst = next(
        (i, g) for i, g in enumerate(payload["groups"])
        if g["size"] >= 5 and i + 1 < len(payload["groups"])
    )
    ids = [str(p["id"]) for p in burst["photos"]]
    next_group = payload["groups"][burst_idx + 1]

    grid.locator(f'.photo[data-photo="{ids[0]}"] .photo-open').click()
    compare = grid.locator("#wb-compare-grid")
    expect(compare).to_be_visible()

    # 星标槽位 2，保护槽位 3
    grid.keyboard.press("2")
    with grid.expect_response(lambda r: "/marks" in r.url and r.ok):
        grid.keyboard.press("s")
    expect(
        compare.locator(".compare-slot").nth(1).locator(".compare-slot-pill.is-star")
    ).to_be_visible()
    grid.keyboard.press("3")
    with grid.expect_response(lambda r: "/marks" in r.url and r.ok):
        grid.keyboard.press("a")
    expect(
        compare.locator(".compare-slot").nth(2).locator(".compare-slot-pill.is-lock")
    ).to_be_visible()

    # 第 1 次按 E（5 张组：本屏 4 张 + 1 张未看）：仅淘汰本屏未选的 2 张，补进剩余 1 张
    with grid.expect_response(lambda r: r.url.endswith("/api/decisions/batch") and r.ok):
        grid.keyboard.press("e")
    expect(grid.locator("#pick-undo-bar")).to_be_visible()
    expect(grid.locator("#pick-undo-text")).to_contain_text("已淘汰 2 张 · 补进本组剩余 1 张")
    expect(compare).to_have_class("wb-compare-grid is-quad")
    expect(compare.locator(f'.compare-slot[data-photo="{ids[4]}"]')).to_be_visible()
    expect(compare.locator(".compare-slot.is-empty")).to_have_count(1)

    after_k1 = grid.evaluate("fetch('/api/session').then(r => r.json())")
    burst_after_k1 = next(g for g in after_k1["groups"] if g["id"] == burst["id"])
    kept_after_k1 = {str(p["id"]) for p in burst_after_k1["photos"] if p["decision"] != "drop"}
    assert kept_after_k1 == {ids[1], ids[2], ids[4]}

    # 第 2 次按 Space（左手本屏晋级，组内已无未看图）：淘汰第 5 张，标记已看并推进到下一组
    with grid.expect_response(lambda r: r.url.endswith("/api/decisions/batch") and r.ok):
        grid.keyboard.press(" ")
    expect(grid.locator("#pick-undo-bar")).to_be_visible()
    expect(grid.locator("#pick-undo-text")).to_contain_text("已淘汰 1 张 · 已切下一组")
    expect(grid.locator("#wb-img-b")).to_have_attribute(
        "data-photo", str(next_group["photos"][0]["id"])
    )

    after_k2 = grid.evaluate("fetch('/api/session').then(r => r.json())")
    burst_after_k2 = next(g for g in after_k2["groups"] if g["id"] == burst["id"])
    kept_after_k2 = {str(p["id"]) for p in burst_after_k2["photos"] if p["decision"] != "drop"}
    assert kept_after_k2 == {ids[1], ids[2]}

    # 按 Z 撤回：恢复第 5 张并跳回该组
    with grid.expect_response(
        lambda r: "/api/decisions/batch/" in r.url and r.request.method == "DELETE" and r.ok
    ):
        grid.keyboard.press("z")
    expect(grid.locator("#pick-undo-bar")).to_be_hidden()
    after_z = grid.evaluate("fetch('/api/session').then(r => r.json())")
    burst_restored = next(g for g in after_z["groups"] if g["id"] == burst["id"])
    kept_after_z = {str(p["id"]) for p in burst_restored["photos"] if p["decision"] != "drop"}
    assert kept_after_z == {ids[1], ids[2], ids[4]}


def test_m3_compare_shift_c_drop_screen_and_c_empties_group_auto_advance(grid: Any) -> None:
    """M3：Shift+X 本屏全不要（补位/推进+Z 撤回），以及 X 淘汰最后 1 张自动推进+Z 撤回。"""
    expect = pytest.importorskip("playwright.sync_api").expect
    grid.set_viewport_size({"width": 1280, "height": 800})
    payload = grid.evaluate("fetch('/api/session').then(r => r.json())")
    burst_idx, burst = next(
        (i, g) for i, g in enumerate(payload["groups"])
        if g["size"] >= 5 and i + 1 < len(payload["groups"])
    )
    ids = [str(p["id"]) for p in burst["photos"]]
    next_group = payload["groups"][burst_idx + 1]

    grid.locator(f'.photo[data-photo="{ids[0]}"] .photo-open').click()
    compare = grid.locator("#wb-compare-grid")
    expect(compare).to_be_visible()

    # Shift+X：淘汰本屏 4 张，自动补进组内剩余 1 张（ids[4]），停留在当前组
    with grid.expect_response(lambda r: r.url.endswith("/api/decisions/batch") and r.ok):
        grid.keyboard.press("Shift+X")
    expect(grid.locator("#pick-undo-bar")).to_be_visible()
    expect(grid.locator("#pick-undo-text")).to_contain_text("已淘汰本屏 4 张 · 补进本组剩余 1 张")
    expect(compare.locator(f'.compare-slot[data-photo="{ids[4]}"]')).to_be_visible()

    # 按 Z 撤回 Shift+X，恢复全部 4 张
    with grid.expect_response(
        lambda r: "/api/decisions/batch/" in r.url and r.request.method == "DELETE" and r.ok
    ):
        grid.keyboard.press("z")
    expect(compare.locator(".compare-slot.is-empty")).to_have_count(0)

    # 再次 Shift+X 留最后 1 张，然后按 X 淘汰最后 1 张 -> 自动推进下一组，Z 撤回
    with grid.expect_response(lambda r: r.url.endswith("/api/decisions/batch") and r.ok):
        grid.keyboard.press("Shift+X")
    expect(compare.locator(".compare-slot.is-empty")).to_have_count(3)
    last_id = compare.locator(".compare-slot:not(.is-empty)").first.get_attribute("data-photo")
    assert last_id is not None

    with grid.expect_response(lambda r: r.url.endswith("/api/decisions") and r.ok):
        grid.keyboard.press("x")
    expect(grid.locator("#pick-undo-bar")).to_be_visible()
    expect(grid.locator("#pick-undo-text")).to_contain_text("已淘汰本组最后 1 张")
    expect(grid.locator("#wb-img-b")).to_have_attribute(
        "data-photo", str(next_group["photos"][0]["id"])
    )

    with grid.expect_response(
        lambda r: f"/api/decisions/{last_id}" in r.url and r.request.method == "DELETE" and r.ok
    ):
        grid.keyboard.press("z")
    expect(grid.locator("#pick-undo-bar")).to_be_hidden()
    expect(grid.locator("#wb-img-b")).to_have_attribute("data-photo", last_id)


def test_m3_compare_sync_100_zoom_pan_and_shift_offset(tmp_path: Path) -> None:
    """M3 快速对比：滚轮无模式放大与 Enter 2.5x、transform 同步平移、Shift 微调、Esc/滚轮还原。"""
    playwright = pytest.importorskip("playwright.sync_api")
    expect = playwright.expect
    import piexif
    from PIL import Image, ImageDraw

    folder = tmp_path / "zoom-burst"
    folder.mkdir()
    for i in range(4):
        img = Image.new("RGB", (800, 600), (20 + i * 30, 60, 120))
        draw = ImageDraw.Draw(img)
        draw.rectangle([60, 60, 740, 540], outline=(240, 240, 240), width=10)
        exif = piexif.dump({
            "0th": {piexif.ImageIFD.Model: b"TestCam"},
            "Exif": {piexif.ExifIFD.DateTimeOriginal: f"2026:06:01 12:00:0{i}".encode()},
        })
        img.save(folder / f"ZOOM_{i + 1:04d}.jpg", "JPEG", exif=exif)
    db = tmp_path / "zoom.sqlite"
    index.scan_folder(folder, db)
    group.rebuild(db)

    with (
        TestClient(create_app(db, tmp_path / "thumbs", calibrate=False)) as client,
        playwright.sync_playwright() as p,
    ):
        browser = _launch_browser(p)
        context = browser.new_context(viewport={"width": 1000, "height": 700})
        page = context.new_page()

        def serve(route: Any) -> None:
            req = route.request
            resp = client.request(
                req.method, req.url, content=req.post_data_buffer, headers=req.headers,
            )
            route.fulfill(
                status=resp.status_code, headers=dict(resp.headers), body=resp.content,
            )

        page.route("**/*", serve)
        page.goto("http://localhost/#/review")
        compare = page.locator("#wb-compare-grid")
        expect(compare).to_be_visible()
        expect(compare.locator(".compare-slot")).to_have_count(4)
        pill = page.locator("#wb-zoom-pill")
        expect(pill).to_be_hidden()

        # 1. 无模式滚轮放大：在槽位 1 上向上滚轮，所有照片槽同步放大、原地升级 /full/ 并出现缩放胶囊
        slot0 = compare.locator(".compare-slot-media").nth(0)
        box0 = slot0.bounding_box()
        assert box0 is not None
        page.mouse.move(box0["x"] + box0["width"] * 0.65, box0["y"] + box0["height"] * 0.4)
        page.mouse.wheel(0, -180)
        page.mouse.wheel(0, -180)
        expect(compare.locator(".compare-slot-media.is-zoomed")).to_have_count(4)
        expect(pill).to_be_visible()
        expect(pill).to_contain_text("×")
        expect(pill).to_contain_text("拖动同步平移")
        wheel_state = page.evaluate("""() => {
          const imgs = [...document.querySelectorAll('.compare-slot-img')];
          return imgs.map(i => ({
            scale: parseFloat(i.dataset.scale || '1'),
            tx: parseFloat(i.dataset.tx || '0'),
            ty: parseFloat(i.dataset.ty || '0'),
            src: i.getAttribute('src') || '',
          }));
        }""")
        assert wheel_state[0]["scale"] > 1.5
        assert all("/full/" in s["src"] for s in wheel_state)
        assert abs(wheel_state[0]["scale"] - wheel_state[1]["scale"]) < 0.01

        # 2. 直接拖拽槽位 1，验证所有槽位 CSS transform 同步平移
        page.mouse.move(box0["x"] + box0["width"] / 2, box0["y"] + box0["height"] / 2)
        page.mouse.down()
        page.mouse.move(
            box0["x"] + box0["width"] / 2 - 90,
            box0["y"] + box0["height"] / 2 - 50,
            steps=5,
        )
        page.mouse.up()
        after_sync = page.evaluate("""() => {
          const imgs = [...document.querySelectorAll('.compare-slot-img')];
          return imgs.map(i => [parseFloat(i.dataset.tx || '0'), parseFloat(i.dataset.ty || '0')]);
        }""")
        assert after_sync[0][0] < wheel_state[0]["tx"]
        assert abs(after_sync[0][0] - after_sync[1][0]) <= 2.0

        # 3. Shift+拖拽槽位 2 微调独立偏移，槽位 1 保持不变
        slot1 = compare.locator(".compare-slot-media").nth(1)
        box1 = slot1.bounding_box()
        assert box1 is not None
        page.keyboard.down("Shift")
        page.mouse.move(box1["x"] + box1["width"] / 2, box1["y"] + box1["height"] / 2)
        page.mouse.down()
        page.mouse.move(box1["x"] + box1["width"] / 2 + 60, box1["y"] + box1["height"] / 2, steps=4)
        page.mouse.up()
        page.keyboard.up("Shift")
        after_shift = page.evaluate("""() => {
          const imgs = [...document.querySelectorAll('.compare-slot-img')];
          return imgs.map(i => [parseFloat(i.dataset.tx || '0'), parseFloat(i.dataset.ty || '0')]);
        }""")
        assert abs(after_shift[0][0] - after_sync[0][0]) <= 2.0
        assert after_shift[1][0] != after_sync[1][0]

        # 4. Esc 还原到 1.0x，缩放胶囊自动隐藏；Enter 切 2.5x，再向下滚轮缩回 1.0x
        page.keyboard.press("Escape")
        expect(compare.locator(".compare-slot-media.is-zoomed")).to_have_count(0)
        expect(pill).to_be_hidden()

        page.keyboard.press("Enter")
        expect(compare.locator(".compare-slot-media.is-zoomed")).to_have_count(4)
        expect(pill).to_contain_text("2.5×")
        for _ in range(6):
            page.mouse.wheel(0, 180)
        expect(compare.locator(".compare-slot-media.is-zoomed")).to_have_count(0)
        expect(pill).to_be_hidden()

        context.close()
        browser.close()


def test_m3_compare_sharpness_sort_toggle_and_persistence(tmp_path: Path) -> None:
    """M3 快速对比：清晰度优先排序开关持久化到 localStorage，最清晰照片排到 1 号槽。"""
    playwright = pytest.importorskip("playwright.sync_api")
    expect = playwright.expect
    import piexif
    from PIL import Image

    def _exif(sec: int) -> bytes:
        return piexif.dump({
            "0th": {piexif.ImageIFD.Model: b"TestCam"},
            "Exif": {piexif.ExifIFD.DateTimeOriginal: f"2026:06:02 12:00:0{sec}".encode()},
        })

    folder = tmp_path / "sharpness-burst"
    folder.mkdir()
    # 2 张纯色模糊图 + 1 张高对比棋盘格清晰图
    Image.new("RGB", (256, 256), (90, 90, 90)).save(folder / "A_blur_1.jpg", "JPEG", exif=_exif(1))
    Image.new("RGB", (256, 256), (110, 110, 110)).save(
        folder / "B_blur_2.jpg", "JPEG", exif=_exif(2),
    )
    sharp = Image.new("RGB", (256, 256), (0, 0, 0))
    px = sharp.load()
    assert px is not None
    for y in range(256):
        for x in range(256):
            if ((x // 4) + (y // 4)) % 2 == 0:
                px[x, y] = (255, 255, 255)
    sharp.save(folder / "C_sharp_3.jpg", "JPEG", exif=_exif(3))

    db = tmp_path / "sharpness.sqlite"
    index.scan_folder(folder, db)
    group.rebuild(db)
    scores.run(db)

    with (
        TestClient(create_app(db, tmp_path / "thumbs", calibrate=False)) as client,
        playwright.sync_playwright() as p,
    ):
        browser = _launch_browser(p)
        context = browser.new_context(viewport={"width": 1100, "height": 700})
        page = context.new_page()

        def serve(route: Any) -> None:
            req = route.request
            resp = client.request(
                req.method, req.url, content=req.post_data_buffer, headers=req.headers,
            )
            route.fulfill(
                status=resp.status_code, headers=dict(resp.headers), body=resp.content,
            )

        page.route("**/*", serve)
        page.goto("http://localhost/#/review")
        compare = page.locator("#wb-compare-grid")
        expect(compare).to_be_visible()
        sort_btn = page.locator("#wb-compare-sort")
        expect(sort_btn).to_be_visible()
        expect(sort_btn).to_have_attribute("aria-pressed", "false")
        expect(compare.locator(".compare-slot-sharpness").first).to_be_visible()

        # 切到清晰度优先，最清晰的 C_sharp_3.jpg 应排到 1 号槽
        sort_btn.click()
        expect(sort_btn).to_have_attribute("aria-pressed", "true")
        assert page.evaluate("localStorage.getItem('cull:compare-sort')") == "sharpness"
        expect(compare.locator(".compare-slot").nth(0).locator(".compare-slot-name")).to_have_text(
            "C_sharp_3.jpg"
        )

        # 点击排序按钮后立刻按 Enter 应进入 100% 缩放，而非再次切回排序按钮
        page.keyboard.press("Enter")
        expect(sort_btn).to_have_attribute("aria-pressed", "true")
        expect(page.locator("#wb-100")).to_have_attribute("aria-pressed", "true")
        expect(compare.locator(".compare-slot-media.is-zoomed")).to_have_count(3)
        page.keyboard.press("Escape")
        expect(compare.locator(".compare-slot-media.is-zoomed")).to_have_count(0)

        # 刷新后保持清晰度优先
        page.reload()
        expect(page.locator("#wb-compare-sort")).to_have_attribute("aria-pressed", "true")
        expect(
            page.locator("#wb-compare-grid .compare-slot").nth(0).locator(".compare-slot-name")
        ).to_have_text("C_sharp_3.jpg")
        context.close()
        browser.close()


@pytest.mark.parametrize("width", [768, 1024])
def test_responsive_all_five_views_narrow_and_split_screen(grid: Any, width: int) -> None:
    """分屏/窄屏（768px / 1024px）下 5 大视图均无横向溢出，暗房顶栏不竖排折行且不重叠。"""
    expect = pytest.importorskip("playwright.sync_api").expect
    grid.set_viewport_size({"width": width, "height": 900})
    payload = grid.evaluate("fetch('/api/session').then(r => r.json())")
    burst = next(g for g in payload["groups"] if g["size"] >= 4)

    # 1. 暗房 2x2 对比视图
    grid.locator(f'.photo[data-photo="{burst["photos"][0]["id"]}"] .photo-open').click()
    expect(grid.locator("#wb-compare-grid")).to_be_visible()
    review_metrics = grid.evaluate("""() => {
      const head = document.querySelector('#workbench .wb-head');
      const title = document.getElementById('wb-title');
      const sub = document.getElementById('wb-position');
      const foot = document.querySelector('#workbench .wb-foot');
      const dock = document.querySelector('#workbench .floating-dock');
      const controls = [...head.querySelectorAll('button')].filter(b => {
        const r = b.getBoundingClientRect();
        return r.width > 0 && r.height > 0;
      });
      let overlap = false;
      for (let i = 0; i < controls.length; i++) {
        const a = controls[i].getBoundingClientRect();
        for (let j = i + 1; j < controls.length; j++) {
          const b = controls[j].getBoundingClientRect();
          if (a.left < b.right - 1 && a.right > b.left + 1 &&
              a.top < b.bottom - 1 && a.bottom > b.top + 1) {
            overlap = true;
          }
        }
      }
      return {
        overflowX: document.documentElement.scrollWidth > window.innerWidth,
        headHeight: head.getBoundingClientRect().height,
        titleHeight: title.getBoundingClientRect().height,
        subHeight: sub.getBoundingClientRect().height,
        dockRight: dock.getBoundingClientRect().right,
        footRight: foot.getBoundingClientRect().right,
        overlap,
      };
    }""")
    assert not review_metrics["overflowX"], review_metrics
    assert review_metrics["headHeight"] <= 88, review_metrics
    assert review_metrics["titleHeight"] <= 28, review_metrics
    assert review_metrics["subHeight"] <= 28, review_metrics
    assert not review_metrics["overlap"], review_metrics
    assert review_metrics["dockRight"] <= width + 1, review_metrics

    # 2-5. 总览、相册、待删清单、图库设置均无横向溢出
    for nav_id, view_id in [
        ("#view-overview", "#overview-view"),
        ("#view-grid", "#grid-view"),
        ("#nav-trash", "#trash-view"),
        ("#nav-library", "#library-view"),
    ]:
        grid.locator(nav_id).click()
        expect(grid.locator(view_id)).to_be_visible()
        overflow = grid.evaluate("document.documentElement.scrollWidth > window.innerWidth")
        assert not overflow, f"{view_id} overflowed horizontally at {width}px"


def test_m3_compare_2d_spatial_arrow_navigation(grid: Any) -> None:
    """2x2 对比模式下 2D 空间方向键：0->1->3->1->0、上下行不误跨组、左右边缘跨组。"""
    expect = pytest.importorskip("playwright.sync_api").expect
    grid.set_viewport_size({"width": 1280, "height": 800})
    payload = grid.evaluate("fetch('/api/session').then(r => r.json())")
    burst_idx, burst = next(
        (i, g) for i, g in enumerate(payload["groups"])
        if g["size"] >= 4 and 0 < i < len(payload["groups"]) - 1
    )
    prev_group = payload["groups"][burst_idx - 1]
    next_group = payload["groups"][burst_idx + 1]
    ids = [str(p["id"]) for p in burst["photos"]]

    grid.locator(f'.photo[data-photo="{ids[0]}"] .photo-open').click()
    compare = grid.locator("#wb-compare-grid")
    expect(compare).to_be_visible()
    expect(compare.locator(".compare-slot").nth(0)).to_have_class("compare-slot is-focused")

    # 顶行按 ArrowUp 保持不动（不误跨上一组）
    grid.keyboard.press("ArrowUp")
    expect(compare.locator(".compare-slot").nth(0)).to_have_class("compare-slot is-focused")
    expect(grid.locator("#wb-img-b")).to_have_attribute("data-photo", ids[0])

    # ArrowRight: 0 -> 1
    grid.keyboard.press("ArrowRight")
    expect(compare.locator(".compare-slot").nth(1)).to_have_class("compare-slot is-focused")

    # ArrowDown: 1 -> 3（不误跨下一组）
    grid.keyboard.press("ArrowDown")
    expect(compare.locator(".compare-slot").nth(3)).to_have_class("compare-slot is-focused")
    expect(grid.locator("#wb-img-b")).to_have_attribute("data-photo", ids[3])

    # 底行再按 ArrowDown 保持不动
    grid.keyboard.press("ArrowDown")
    expect(compare.locator(".compare-slot").nth(3)).to_have_class("compare-slot is-focused")

    # ArrowUp: 3 -> 1；ArrowLeft: 1 -> 0
    grid.keyboard.press("ArrowUp")
    expect(compare.locator(".compare-slot").nth(1)).to_have_class("compare-slot is-focused")
    grid.keyboard.press("ArrowLeft")
    expect(compare.locator(".compare-slot").nth(0)).to_have_class("compare-slot is-focused")

    # 左列按 ArrowLeft 跨到上一组
    grid.keyboard.press("ArrowLeft")
    expect(grid.locator("#wb-img-b")).to_have_attribute(
        "data-photo", str(prev_group["photos"][-1]["id"])
    )

    # 回到本组右列槽位 1，按 ArrowRight 跨到下一组
    grid.locator(f'#wb-strip .strip-item[data-photo="{ids[1]}"]').click()
    expect(compare.locator(".compare-slot").nth(1)).to_have_class("compare-slot is-focused")
    grid.keyboard.press("ArrowRight")
    expect(grid.locator("#wb-img-b")).to_have_attribute(
        "data-photo", str(next_group["photos"][0]["id"])
    )


def test_m3_compare_tech_priority_lexicographic_sort_and_strip_sync(tmp_path: Path) -> None:
    """技术优先词典序（无瑕疵优先、同级按 sharpness 降序），同步对比格、胶片条与单图步进。"""
    playwright = pytest.importorskip("playwright.sync_api")
    expect = playwright.expect
    import piexif
    from PIL import Image

    def _exif(sec: int) -> bytes:
        return piexif.dump({
            "0th": {piexif.ImageIFD.Model: b"TestCam"},
            "Exif": {piexif.ExifIFD.DateTimeOriginal: f"2026:06:03 12:00:0{sec}".encode()},
        })

    def _checker(c1: tuple[int, int, int], c2: tuple[int, int, int], step: int) -> Image.Image:
        img = Image.new("RGB", (256, 256), c1)
        px = img.load()
        assert px is not None
        for y in range(256):
            for x in range(256):
                if ((x // step) + (y // step)) % 2 == 0:
                    px[x, y] = c2
        return img

    folder = tmp_path / "tech-sort-burst"
    folder.mkdir()
    # A: 极高清晰度但触发高光/暗部裁切瑕疵（0/255 棋盘格）
    _checker((0, 0, 0), (255, 255, 255), 4).save(
        folder / "A_flagged_sharp.jpg", "JPEG", exif=_exif(1),
    )
    # B: 无瑕疵、中等清晰度（80/160 粗棋盘格）
    _checker((80, 80, 80), (160, 160, 160), 8).save(
        folder / "B_clean_mid.jpg", "JPEG", exif=_exif(2),
    )
    # C: 纯色模糊图（触发 sharpness 瑕疵且清晰度最低）
    Image.new("RGB", (256, 256), (120, 120, 120)).save(
        folder / "C_flagged_blur.jpg", "JPEG", exif=_exif(3),
    )
    # D: 无瑕疵、较高清晰度（50/200 细棋盘格）
    _checker((50, 50, 50), (200, 200, 200), 4).save(
        folder / "D_clean_high.jpg", "JPEG", exif=_exif(4),
    )

    db = tmp_path / "tech-sort.sqlite"
    index.scan_folder(folder, db)
    group.rebuild(db)
    scores.run(db)

    with (
        TestClient(create_app(db, tmp_path / "thumbs", calibrate=False)) as client,
        playwright.sync_playwright() as p,
    ):
        browser = _launch_browser(p)
        context = browser.new_context(viewport={"width": 1200, "height": 760})
        page = context.new_page()

        def serve(route: Any) -> None:
            req = route.request
            resp = client.request(
                req.method, req.url, content=req.post_data_buffer, headers=req.headers,
            )
            route.fulfill(
                status=resp.status_code, headers=dict(resp.headers), body=resp.content,
            )

        page.route("**/*", serve)
        page.goto("http://localhost/#/review")

        # 确认后端信号前提：B/D 无瑕疵且 D 更清晰；A/C 有瑕疵且 A 更清晰
        session = page.evaluate("fetch('/api/session').then(r => r.json())")
        photos_by_name = {Path(item["path"]).name: item for item in session["groups"][0]["photos"]}
        assert photos_by_name["B_clean_mid.jpg"]["signals"] == []
        assert photos_by_name["D_clean_high.jpg"]["signals"] == []
        assert len(photos_by_name["A_flagged_sharp.jpg"]["signals"]) > 0
        assert len(photos_by_name["C_flagged_blur.jpg"]["signals"]) > 0
        assert (
            photos_by_name["D_clean_high.jpg"]["sharpness"]
            > photos_by_name["B_clean_mid.jpg"]["sharpness"]
        )
        assert (
            photos_by_name["A_flagged_sharp.jpg"]["sharpness"]
            > photos_by_name["B_clean_mid.jpg"]["sharpness"]
        )

        compare = page.locator("#wb-compare-grid")
        sort_btn = page.locator("#wb-compare-sort")
        sort_label = page.locator("#wb-compare-sort-label")
        strip_items = page.locator("#wb-strip .strip-group.is-current-group .strip-item")

        time_order = [
            "A_flagged_sharp.jpg",
            "B_clean_mid.jpg",
            "C_flagged_blur.jpg",
            "D_clean_high.jpg",
        ]
        tech_order = [
            "D_clean_high.jpg",
            "B_clean_mid.jpg",
            "A_flagged_sharp.jpg",
            "C_flagged_blur.jpg",
        ]

        # 默认时间序：按钮未激活、对比格与胶片条均为拍摄时间顺序
        expect(compare).to_be_visible()
        expect(sort_btn).to_have_attribute("aria-pressed", "false")
        expect(sort_label).to_have_text("时间序")
        expect(compare.locator(".compare-slot-name")).to_have_text(time_order)
        strip_labels_js = "els => els.map(e => e.getAttribute('aria-label'))"
        assert strip_items.evaluate_all(strip_labels_js) == time_order

        # 切到技术优先：无瑕疵优先于有瑕疵、同级按 sharpness 降序，对比格与胶片条即时同步
        sort_btn.click()
        expect(sort_btn).to_have_attribute("aria-pressed", "true")
        expect(sort_label).to_have_text("技术优先")
        assert page.evaluate("localStorage.getItem('cull:compare-sort')") == "sharpness"
        expect(compare.locator(".compare-slot-name")).to_have_text(tech_order)
        assert strip_items.evaluate_all(strip_labels_js) == tech_order

        # 切到单图视图，按 → / ← 组内步进严格遵循技术优先排序
        page.keyboard.press("d")
        expect(page.locator("#wb-slot")).to_be_visible()
        expect(page.locator("#wb-cap-b")).to_have_text("D_clean_high.jpg")
        expect(page.locator("#wb-title")).to_have_text("第 1 / 4 张")

        page.keyboard.press("ArrowRight")
        expect(page.locator("#wb-cap-b")).to_have_text("B_clean_mid.jpg")
        expect(page.locator("#wb-title")).to_have_text("第 2 / 4 张")

        page.keyboard.press("ArrowRight")
        expect(page.locator("#wb-cap-b")).to_have_text("A_flagged_sharp.jpg")
        expect(page.locator("#wb-title")).to_have_text("第 3 / 4 张")

        page.keyboard.press("ArrowRight")
        expect(page.locator("#wb-cap-b")).to_have_text("C_flagged_blur.jpg")
        expect(page.locator("#wb-title")).to_have_text("第 4 / 4 张")

        page.keyboard.press("ArrowLeft")
        expect(page.locator("#wb-cap-b")).to_have_text("A_flagged_sharp.jpg")
        expect(page.locator("#wb-title")).to_have_text("第 3 / 4 张")

        # 切回时间序：按钮态复位，胶片条同步恢复时间序
        sort_btn.click()
        expect(sort_btn).to_have_attribute("aria-pressed", "false")
        expect(sort_label).to_have_text("时间序")
        assert strip_items.evaluate_all(strip_labels_js) == time_order

        context.close()
        browser.close()


def test_v03_album_search_video_seek_and_darkroom_place_edit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """v0.3 相册顶栏搜索（拆解徽标、无权重提示、视频 @mm:ss 跳转暗房）与暗房场地行内编辑持久化。"""
    import json

    playwright = pytest.importorskip("playwright.sync_api")
    expect = playwright.expect
    from PIL import Image

    from cull import video

    # 假 .mp4 字节流用于验证搜索角标与暗房跳转，禁用真实 ffmpeg（P0）
    monkeypatch.setattr(video.FfmpegVideoBackend, "is_available", lambda self: False)

    photos = tmp_path / "v03-album"
    photos.mkdir()
    Image.new("RGB", (64, 64), (40, 120, 190)).save(photos / "IMG_0001.jpg", "JPEG")
    (photos / "CLIP_0002.mp4").write_bytes(b"not-a-real-mp4-stream")
    db = tmp_path / "v03.sqlite"
    index.scan_folder(photos, db)
    group.rebuild(db)

    with (
        TestClient(create_app(db, tmp_path / "thumbs", calibrate=False)) as client,
        playwright.sync_playwright() as p,
    ):
        session_data = client.get("/api/session").json()
        all_photos = [ph for g in session_data["groups"] for ph in g["photos"]]
        still_id = next(ph["id"] for ph in all_photos if ph["media_kind"] == "photo")
        video_id = next(ph["id"] for ph in all_photos if ph["media_kind"] == "video")

        browser = _launch_browser(p)
        context = browser.new_context(viewport={"width": 1200, "height": 760})
        page = context.new_page()

        search_payload = {
            "query": "三亚 吃早饭",
            "parsed": {
                "place_filter": "三亚",
                "media_filter": None,
                "semantic_query": "吃早饭",
            },
            "encoder_available": False,
            "indexed_photos": 0,
            "indexed_video_frames": 0,
            "known_places": ["三亚"],
            "items": [
                {
                    "photo_id": video_id,
                    "media_kind": "video",
                    "score": 0.42,
                    "best_offset_ms": 99000,
                    "place": {"place_name": "三亚", "source": "folder"},
                },
                {
                    "photo_id": still_id,
                    "media_kind": "photo",
                    "score": 0.31,
                    "best_offset_ms": None,
                    "place": {"place_name": "三亚", "source": "folder"},
                },
            ],
        }

        def serve(route: Any) -> None:
            req = route.request
            if "/api/search?" in req.url or req.url.endswith("/api/search"):
                route.fulfill(
                    status=200,
                    headers={"content-type": "application/json"},
                    body=json.dumps(search_payload).encode("utf-8"),
                )
                return
            resp = client.request(
                req.method, req.url, content=req.post_data_buffer, headers=req.headers,
            )
            route.fulfill(
                status=resp.status_code, headers=dict(resp.headers), body=resp.content,
            )

        page.route("**/*", serve)
        page.goto("http://localhost/#/album")
        page.locator("#grid-view").wait_for()

        # 1. 相册顶栏搜索框提交、拆解徽标、温和无权重提示、结果顺序与 @01:39 角标
        search_input = page.locator("#album-search-input")
        expect(search_input).to_be_visible()
        search_input.fill("三亚 吃早饭")
        search_input.press("Enter")

        expect(page.locator("#album-search-badges")).to_contain_text("地点: 三亚")
        expect(page.locator("#album-search-badges")).to_contain_text("画面: 吃早饭")
        expect(page.locator("#album-search-note")).to_be_visible()

        cards = page.locator("#timeline .photo")
        expect(cards).to_have_count(2)
        expect(cards.nth(0)).to_have_attribute("data-photo", str(video_id))
        expect(cards.nth(1)).to_have_attribute("data-photo", str(still_id))
        expect(cards.nth(0).locator(".photo-seek-badge")).to_have_text("@01:39")

        # 2. 点击命中视频进入暗房，记录目标定位毫秒并在 loadedmetadata 后 seek
        cards.nth(0).locator(".photo-open").click()
        wb_video = page.locator("#wb-video")
        expect(wb_video).to_be_visible()
        expect(wb_video).to_have_attribute("data-pending-seek-ms", "99000")
        page.evaluate(
            "document.getElementById('wb-video').dispatchEvent(new Event('loadedmetadata'))"
        )
        expect(wb_video).to_have_attribute("data-seeked-ms", "99000")

        # 3. 暗房右侧信息栏行内编辑场地并持久化到真实后端
        page.locator("#wb-info-toggle").click()
        expect(page.locator("#wb-info-panel")).to_be_visible()
        expect(page.locator("#wb-place-edit-btn")).to_have_text("添加场地")
        page.locator("#wb-place-edit-btn").click()

        place_input = page.locator("#wb-place-input")
        expect(place_input).to_be_visible()
        # 输入含字母/中文不应误触暗房快捷键（如 x/a/i）
        place_input.fill("三亚亚龙湾xai")
        place_input.fill("三亚亚龙湾")
        place_input.press("Enter")

        expect(page.locator("#wb-place-name")).to_have_text("三亚亚龙湾")
        expect(page.locator("#wb-place-source")).to_have_text("手工")
        expect(page.locator("#wb-info-panel")).to_be_visible()

        # 刷新后切回该视频，仍从 SQLite /api/session 持久化展示
        page.reload()
        page.locator(f'#wb-strip .strip-item[data-photo="{video_id}"]').click()
        page.locator("#wb-info-toggle").click()
        expect(page.locator("#wb-place-name")).to_have_text("三亚亚龙湾")
        expect(page.locator("#wb-place-source")).to_have_text("手工")

        # 返回相册并清空搜索框恢复普通时间线
        page.locator("#view-grid").click()
        expect(page.locator("#album-search-input")).to_be_visible()
        page.locator("#album-search-input").fill("三亚 吃早饭")
        page.locator("#album-search-input").press("Enter")
        expect(page.locator("#album-search-clear")).to_be_visible()
        page.locator("#album-search-clear").click()
        expect(page.locator("#album-search-badges")).to_be_hidden()
        expect(page.locator("#album-search-note")).to_be_hidden()

        context.close()
        browser.close()


# ------------------------------------------------------- v0.5.1 Web 语义检索浏览器闭环


def _search_album_app(tmp_path: Path) -> tuple[Any, int]:
    """带一张真实 JPEG 的最小相册 app；关后台自动索引，由测试用路由 mock 检索 API。"""
    from PIL import Image

    from cull import store

    photos = tmp_path / "search-album"
    photos.mkdir()
    Image.new("RGB", (64, 64), (40, 120, 190)).save(photos / "IMG_0501.jpg", "JPEG")
    db = tmp_path / "search.sqlite"
    index.scan_folder(photos, db)
    group.rebuild(db)
    with store.connect(db) as conn:
        row = conn.execute("SELECT id FROM photo ORDER BY id LIMIT 1").fetchone()
    assert row is not None
    app = create_app(db, tmp_path / "search-thumbs", calibrate=False, auto_index_search=False)
    return app, int(row[0])


def _proxy_route(client: Any, route: Any) -> None:
    req = route.request
    resp = client.request(
        req.method, req.url, content=req.post_data_buffer, headers=req.headers,
    )
    route.fulfill(status=resp.status_code, headers=dict(resp.headers), body=resp.content)


def _search_status_payload(state: str, *, tier: str = "auto", effective: str = "high",
                           backend: str = "mlx") -> dict[str, Any]:
    return {
        "state": state,
        "stage": "done" if state == "done" else "idle",
        "places_done": 1,
        "places_total": 3,
        "photos_indexed": 2,
        "photos_total": 10,
        "videos_indexed": 0,
        "videos_total": 2,
        "video_frames_indexed": 0,
        "encoder_available": True,
        "vlm_available": False,
        "persons_indexed": 0,
        "persons_clusters": 0,
        "objects_indexed": 0,
        "face_detector_available": False,
        "object_detector_available": False,
        "captions_indexed": 0,
        "captions_total": 0,
        "vlm_model_kind": None,
        "error": None,
        "profile": {
            "configured_tier": tier,
            "effective_tier": effective,
            "backend": backend,
            "hardware_summary": "Apple Silicon · 32GB · MLX",
            "decode_workers": 6,
            "video_extract_workers": 6,
        },
    }


def test_album_search_index_empty_card_starts_index_and_requeries(tmp_path: Path) -> None:
    """空索引时展示引导卡片，点击开始索引后 POST 并等 done 自动重查渲染结果。"""
    playwright = pytest.importorskip("playwright.sync_api")
    expect = playwright.expect
    app, photo_id = _search_album_app(tmp_path)
    search_calls: list[str] = []
    index_posts: list[str] = []
    state = {"index": "idle"}

    empty_payload = {
        "query": "海边",
        "parsed": {"place_filter": None, "media_filter": None,
                   "semantic_query": "海边", "person_filter": None},
        "encoder_available": True,
        "reason": "尚未建立画面语义索引",
        "reason_code": "index_empty",
        "total": 0,
        "filtered_low_score_count": 0,
        "include_weak": False,
        "indexed_photos": 0,
        "indexed_videos": 0,
        "indexed_video_frames": 0,
        "known_places": [],
        "known_persons": [],
        "items": [],
    }
    result_payload = {
        **empty_payload,
        "reason": None,
        "reason_code": None,
        "total": 1,
        "indexed_photos": 1,
        "items": [
            {
                "photo_id": photo_id,
                "media_kind": "photo",
                "score": 0.42,
                "best_offset_ms": None,
                "place": None,
                "caption_summary": None,
                "caption_tags": [],
                "match_sources": ["vector"],
                "matched_objects": [],
                "persons": [],
            }
        ],
    }

    with TestClient(app) as client, playwright.sync_playwright() as p:
        browser = _launch_browser(p)
        context = browser.new_context(viewport={"width": 1200, "height": 760})
        page = context.new_page()

        def serve(route: Any) -> None:
            req = route.request
            url = req.url
            if "/api/search?" in url or url.endswith("/api/search"):
                search_calls.append(url)
                payload = empty_payload if len(search_calls) == 1 else result_payload
                route.fulfill(
                    status=200,
                    headers={"content-type": "application/json"},
                    body=json.dumps(payload).encode("utf-8"),
                )
                return
            if url.endswith("/api/search/index") and req.method == "POST":
                index_posts.append(url)
                state["index"] = "running"
                route.fulfill(
                    status=200,
                    headers={"content-type": "application/json"},
                    body=json.dumps(_search_status_payload("running")).encode("utf-8"),
                )
                return
            if url.endswith("/api/search/status"):
                if state["index"] == "running":
                    state["index"] = "done"
                route.fulfill(
                    status=200,
                    headers={"content-type": "application/json"},
                    body=json.dumps(_search_status_payload(state["index"])).encode("utf-8"),
                )
                return
            _proxy_route(client, route)

        page.route("**/*", serve)
        page.goto("http://localhost/#/album")
        expect(page.locator("#grid-view")).to_be_visible()
        page.locator("#album-search-input").fill("海边")
        page.locator("#album-search-input").press("Enter")

        expect(page.locator("#search-index-empty-card")).to_be_visible()
        expect(page.locator("#search-index-start-btn")).to_be_visible()
        page.locator("#search-index-start-btn").click()

        expect(page.locator("#timeline .photo")).to_have_count(1)
        expect(page.locator("#timeline .photo").first).to_have_attribute(
            "data-photo", str(photo_id)
        )
        expect(page.locator(".search-results-section")).to_contain_text("搜索结果")
        assert index_posts, "点击开始索引应发出 POST /api/search/index"
        assert len(search_calls) == 2, "状态 done 后应自动重发一次 /api/search"
        context.close()
        browser.close()


def test_album_search_weak_results_button_refetches_with_include_weak(
    tmp_path: Path,
) -> None:
    """低分过滤后展示「显示更多弱相关结果」，点击带 include_weak=1 重查并渲染结果。"""
    playwright = pytest.importorskip("playwright.sync_api")
    expect = playwright.expect
    app, photo_id = _search_album_app(tmp_path)
    search_calls: list[str] = []

    base_payload = {
        "query": "夜景",
        "parsed": {"place_filter": None, "media_filter": None,
                   "semantic_query": "夜景", "person_filter": None},
        "encoder_available": True,
        "indexed_photos": 10,
        "indexed_videos": 0,
        "indexed_video_frames": 0,
        "known_places": [],
        "known_persons": [],
        "items": [],
        "total": 0,
        "reason": "低分结果已过滤，可显示更多弱相关结果",
        "reason_code": "low_score_filtered",
        "filtered_low_score_count": 3,
        "include_weak": False,
    }
    weak_payload = {
        **base_payload,
        "reason": None,
        "reason_code": None,
        "total": 1,
        "filtered_low_score_count": 0,
        "include_weak": True,
        "items": [
            {
                "photo_id": photo_id,
                "media_kind": "photo",
                "score": 0.03,
                "best_offset_ms": None,
                "place": None,
                "caption_summary": None,
                "caption_tags": [],
                "match_sources": ["vector"],
                "matched_objects": [],
                "persons": [],
            }
        ],
    }

    with TestClient(app) as client, playwright.sync_playwright() as p:
        browser = _launch_browser(p)
        context = browser.new_context(viewport={"width": 1200, "height": 760})
        page = context.new_page()

        def serve(route: Any) -> None:
            req = route.request
            url = req.url
            if "/api/search?" in url or url.endswith("/api/search"):
                search_calls.append(url)
                payload = weak_payload if "include_weak=1" in url else base_payload
                route.fulfill(
                    status=200,
                    headers={"content-type": "application/json"},
                    body=json.dumps(payload).encode("utf-8"),
                )
                return
            if url.endswith("/api/search/status"):
                route.fulfill(
                    status=200,
                    headers={"content-type": "application/json"},
                    body=json.dumps(_search_status_payload("done")).encode("utf-8"),
                )
                return
            _proxy_route(client, route)

        page.route("**/*", serve)
        page.goto("http://localhost/#/album")
        expect(page.locator("#grid-view")).to_be_visible()
        page.locator("#album-search-input").fill("夜景")
        page.locator("#album-search-input").press("Enter")

        button = page.locator(".search-weak-btn")
        expect(button).to_be_visible()
        expect(button).to_contain_text("显示更多弱相关结果（3）")
        button.click()

        expect(page.locator("#timeline .photo")).to_have_count(1)
        expect(page.locator("#timeline .photo").first).to_have_attribute(
            "data-photo", str(photo_id)
        )
        assert len(search_calls) == 2
        assert "include_weak=1" in search_calls[-1]
        expect(page.locator(".search-weak-btn")).to_have_count(0)
        context.close()
        browser.close()


def test_album_search_status_bar_progress_pause_resume_and_profile_switch(
    tmp_path: Path,
) -> None:
    """状态条展示进度/暂停/继续，暂停发 POST；档位切换发 POST 并更新标签。"""
    playwright = pytest.importorskip("playwright.sync_api")
    expect = playwright.expect
    app, _photo_id = _search_album_app(tmp_path)
    requests: dict[str, list[Any]] = {"pause": [], "start": [], "profile": [], "status": []}
    status = {"state": "running", "tier": "auto", "effective": "high", "backend": "mlx",
              "complete_on_next_status": False}

    def payload() -> dict[str, Any]:
        return _search_status_payload(
            status["state"],
            tier=status["tier"],
            effective=status["effective"],
            backend=status["backend"],
        )

    with TestClient(app) as client, playwright.sync_playwright() as p:
        browser = _launch_browser(p)
        context = browser.new_context(viewport={"width": 1200, "height": 760})
        page = context.new_page()

        def serve(route: Any) -> None:
            req = route.request
            url = req.url
            if url.endswith("/api/search/status"):
                requests["status"].append(url)
                if status["complete_on_next_status"]:
                    status["complete_on_next_status"] = False
                    status["state"] = "done"
                route.fulfill(
                    status=200,
                    headers={"content-type": "application/json"},
                    body=json.dumps(payload()).encode("utf-8"),
                )
                return
            if url.endswith("/api/search/index/pause") and req.method == "POST":
                requests["pause"].append(url)
                status["state"] = "paused"
                route.fulfill(
                    status=200,
                    headers={"content-type": "application/json"},
                    body=json.dumps(payload()).encode("utf-8"),
                )
                return
            if url.endswith("/api/search/index") and req.method == "POST":
                requests["start"].append(url)
                status["state"] = "running"
                status["complete_on_next_status"] = True
                route.fulfill(
                    status=200,
                    headers={"content-type": "application/json"},
                    body=json.dumps(payload()).encode("utf-8"),
                )
                return
            if url.endswith("/api/search/profile") and req.method == "POST":
                body = json.loads(req.post_data or "{}")
                requests["profile"].append(body)
                tier = str(body.get("vision_tier") or body.get("tier") or "auto")
                status["tier"] = tier
                if tier == "light":
                    status["effective"] = "light"
                    status["backend"] = "onnx"
                elif tier == "high":
                    status["effective"] = "high"
                    status["backend"] = "mlx"
                else:
                    status["effective"] = "high"
                    status["backend"] = "mlx"
                route.fulfill(
                    status=200,
                    headers={"content-type": "application/json"},
                    body=json.dumps({"profile": payload()["profile"], "config": {}}).encode(
                        "utf-8"
                    ),
                )
                return
            _proxy_route(client, route)

        page.route("**/*", serve)
        page.goto("http://localhost/#/album")
        expect(page.locator("#grid-view")).to_be_visible()

        expect(page.locator("#search-index-status")).to_be_visible()
        expect(page.locator("#search-index-summary")).to_contain_text("地点 1/3")
        expect(page.locator("#search-index-summary")).to_contain_text("照片 2/10")
        expect(page.locator("#search-index-summary")).to_contain_text("视频 0/2")
        expect(page.locator("#search-index-toggle")).to_have_text("暂停")
        expect(page.locator("#search-profile-label")).to_have_text("MLX · high")
        expect(page.locator("#search-profile-select")).to_be_disabled()

        page.locator("#search-index-toggle").click()
        expect(page.locator("#search-index-summary")).to_contain_text("索引已暂停")
        expect(page.locator("#search-index-toggle")).to_have_text("继续")
        assert requests["pause"], "暂停应发出 POST /api/search/index/pause"
        expect(page.locator("#search-profile-select")).to_be_enabled()

        page.locator("#search-index-toggle").click()
        expect(page.locator("#search-index-summary")).to_contain_text(
            "索引已就绪", timeout=5000
        )
        expect(page.locator("#search-index-toggle")).to_have_text("开始索引")
        assert requests["start"], "继续应发出 POST /api/search/index"

        page.locator("#search-profile-select").select_option("light")
        expect(page.locator("#search-profile-label")).to_have_text("ONNX · light")
        expect(page.locator("#search-profile-select")).to_have_value("light")
        assert requests["profile"] == [{"vision_tier": "light"}]
        context.close()
        browser.close()


def test_album_search_renders_caption_objects_and_persons_badges(tmp_path: Path) -> None:
    """搜索结果卡片展示 caption 摘要/tags、物体标签、人物标签与来源 chips。"""
    playwright = pytest.importorskip("playwright.sync_api")
    expect = playwright.expect
    app, photo_id = _search_album_app(tmp_path)

    payload = {
        "query": "妈妈 猫 星巴克",
        "parsed": {"place_filter": None, "media_filter": None,
                   "semantic_query": "猫 星巴克", "person_filter": "妈妈"},
        "encoder_available": True,
        "reason": None,
        "reason_code": None,
        "total": 1,
        "filtered_low_score_count": 0,
        "include_weak": False,
        "indexed_photos": 10,
        "indexed_videos": 0,
        "indexed_video_frames": 0,
        "known_places": [],
        "known_persons": ["妈妈"],
        "items": [
            {
                "photo_id": photo_id,
                "media_kind": "photo",
                "score": 0.82,
                "best_offset_ms": None,
                "place": None,
                "caption_summary": "街角咖啡店招牌",
                "caption_tags": ["咖啡", "星巴克"],
                "match_sources": ["vector", "fts", "object", "person"],
                "matched_objects": ["猫", "长颈鹿"],
                "persons": ["妈妈"],
            }
        ],
    }

    with TestClient(app) as client, playwright.sync_playwright() as p:
        browser = _launch_browser(p)
        context = browser.new_context(viewport={"width": 1200, "height": 760})
        page = context.new_page()

        def serve(route: Any) -> None:
            req = route.request
            url = req.url
            if "/api/search?" in url or url.endswith("/api/search"):
                route.fulfill(
                    status=200,
                    headers={"content-type": "application/json"},
                    body=json.dumps(payload).encode("utf-8"),
                )
                return
            if url.endswith("/api/search/status"):
                route.fulfill(
                    status=200,
                    headers={"content-type": "application/json"},
                    body=json.dumps(_search_status_payload("done")).encode("utf-8"),
                )
                return
            _proxy_route(client, route)

        page.route("**/*", serve)
        page.goto("http://localhost/#/album")
        expect(page.locator("#grid-view")).to_be_visible()
        page.locator("#album-search-input").fill("妈妈 猫 星巴克")
        page.locator("#album-search-input").press("Enter")

        card = page.locator("#timeline .photo").first
        expect(card).to_be_visible()
        meta = card.locator(".photo-search-meta")
        expect(meta).to_be_visible()
        expect(meta).to_contain_text("街角咖啡店招牌")
        expect(meta).to_contain_text("#咖啡")
        expect(meta).to_contain_text("#星巴克")
        expect(meta.locator(".photo-search-source")).to_have_count(4)
        source_texts = meta.locator(".photo-search-source").all_text_contents()
        assert source_texts == ["语义", "文字", "物体", "人物"]
        expect(meta.locator(".photo-search-object")).to_have_count(2)
        expect(meta).to_contain_text("物体: 猫")
        expect(meta).to_contain_text("物体: 长颈鹿")
        expect(meta.locator(".photo-search-person")).to_have_count(1)
        expect(meta).to_contain_text("人物: 妈妈")
        context.close()
        browser.close()


# ------------------------------------------------------- v0.4 独立视频裁剪与统一落地


def _trim_library(
    library: LibraryManifest,
    tmp_path: Path,
    name: str,
    *,
    include_live: bool = False,
    extra_static: bool = False,
) -> tuple[Any, Path, Path]:
    """带独立视频的临时图库；注入离线 FakeVideoBackend，零真实 ffmpeg（P0）。"""
    from test_video import FakeVideoBackend

    folder = tmp_path / name
    folder.mkdir()
    frame = library.by_group("scene-01")[0].path.read_bytes()
    (folder / "IMG_1001.JPG").write_bytes(frame)
    if extra_static:
        (folder / "IMG_1002.JPG").write_bytes(frame)
    if include_live:
        (folder / "IMG_2001.JPG").write_bytes(frame)
        (folder / "IMG_2001.MOV").write_bytes(b"live-companion-mov")
    video_path = folder / "clip.MOV"
    video_path.write_bytes(b"v" * 5000)
    backend = FakeVideoBackend(available=True)
    db = tmp_path / f"{name}.sqlite"
    index.scan_folder(folder, db, video_backend=backend)
    group.rebuild(db, window_s=10)
    app = create_app(db, tmp_path / f"{name}-thumbs", video_backend=backend, calibrate=False)
    return app, folder, video_path


def test_video_trim_darkroom_shortcuts_lock_input_loop_and_reload(
    library: LibraryManifest, tmp_path: Path
) -> None:
    """暗房独立视频裁剪条、I/O 打标（含已锁视频）、输入框豁免、区间循环与刷新恢复。"""
    playwright = pytest.importorskip("playwright.sync_api")
    expect = playwright.expect
    app, _, video_path = _trim_library(
        library, tmp_path, "trim-darkroom", include_live=True
    )
    trim_calls: list[tuple[str, str, Any]] = []
    filmstrip_requests: list[str] = []

    with TestClient(app) as client, playwright.sync_playwright() as p:
        session = client.get("/api/session").json()
        items = [ph for g in session["groups"] for ph in g["photos"]]
        by_name = {Path(str(ph["path"])).name: ph for ph in items}
        static_id = int(by_name["IMG_1001.JPG"]["id"])
        live_id = int(by_name["IMG_2001.JPG"]["id"])
        video_id = int(by_name["clip.MOV"]["id"])
        assert by_name["IMG_2001.JPG"]["has_live"] is True
        assert video_path.stat().st_size == 5000

        browser = _launch_browser(p)
        context = browser.new_context(viewport={"width": 1100, "height": 700})
        page = context.new_page()

        def serve(route: Any) -> None:
            req = route.request
            if "/filmstrip" in req.url:
                filmstrip_requests.append(req.url)
            if "/trim" in req.url:
                payload = None
                if req.post_data:
                    payload = json.loads(req.post_data)
                trim_calls.append((req.method, req.url, payload))
            resp = client.request(
                req.method, req.url, content=req.post_data_buffer, headers=req.headers,
            )
            route.fulfill(
                status=resp.status_code, headers=dict(resp.headers), body=resp.content,
            )

        page.route("**/*", serve)
        page.goto("http://localhost/#/album")
        page.locator("#grid-view").wait_for()
        page.evaluate("state.compareLayoutPref = 1")

        # 静态照片：不显示裁剪条；按 I 仍切换详情抽屉
        expect(page.locator(f'#timeline .photo[data-photo="{static_id}"]')).to_be_visible()
        page.locator(f'#timeline .photo[data-photo="{static_id}"] .photo-open').click()
        expect(page.locator("#wb-img-b")).to_be_visible()
        expect(page.locator("#wb-trim-bar")).to_be_hidden()
        page.keyboard.press("i")
        expect(page.locator("#wb-info-panel")).to_be_visible()
        page.keyboard.press("i")
        expect(page.locator("#wb-info-panel")).to_be_hidden()

        # Live Photo：不显示裁剪条
        page.locator("#view-grid").click()
        expect(page.locator(f'#timeline .photo[data-photo="{live_id}"]')).to_be_visible()
        page.locator(f'#timeline .photo[data-photo="{live_id}"] .photo-open').click()
        expect(page.locator("#wb-img-b")).to_be_visible()
        expect(page.locator("#wb-trim-bar")).to_be_hidden()

        # 独立视频：显示裁剪条与关键帧提示，且允许对已锁定视频裁剪
        page.locator("#view-grid").click()
        expect(page.locator(f'#timeline .photo[data-photo="{video_id}"]')).to_be_visible()
        page.locator(f'#timeline .photo[data-photo="{video_id}"] .photo-open').click()
        wb_video = page.locator("#wb-video")
        expect(wb_video).to_be_visible()
        assert wb_video.get_attribute("controls") is None
        expect(page.locator("#wb-trim-bar")).to_be_visible()
        expect(page.locator("#wb-trim-meta")).to_be_hidden()
        expect(page.locator("#wb-filmstrip-img")).to_be_visible()
        assert any(f"/thumbs/{video_id}/filmstrip" in url for url in filmstrip_requests)
        assert page.evaluate(
            "document.getElementById('wb-filmstrip-img').naturalWidth"
        ) > 0
        assert page.evaluate(
            "document.getElementById('wb-filmstrip-track').classList.contains('is-loading-filmstrip')"
        ) is False
        assert page.evaluate(
            "document.getElementById('wb-filmstrip-track').style.getPropertyValue('--filmstrip-poster')"
        ) == ""
        with page.expect_response(lambda r: r.url.endswith("/api/marks") and r.ok):
            page.locator("#wb-lock").click()
        expect(page.locator("#wb-photo-state")).to_have_text("已保护")
        expect(page.locator("#wb-trim-bar")).to_be_visible()

        # 输入框聚焦时按 I / O 不得发出裁剪请求
        page.locator("#wb-info-toggle").click()
        expect(page.locator("#wb-info-panel")).to_be_visible()
        page.locator("#wb-place-edit-btn").click()
        place_input = page.locator("#wb-place-input")
        expect(place_input).to_be_visible()
        place_input.press("i")
        place_input.press("o")
        page.wait_for_timeout(150)
        assert trim_calls == []
        place_input.press("Escape")
        page.locator("#wb-info-toggle").click()
        expect(page.locator("#wb-info-panel")).to_be_hidden()
        page.evaluate("document.activeElement && document.activeElement.blur()")

        # 用可控 currentTime / paused 模拟播放位置
        page.evaluate("""() => {
          const v = document.getElementById('wb-video');
          window.__trimTime = 2.4;
          window.__videoPaused = true;
          Object.defineProperty(v, 'currentTime', {
            configurable: true,
            get() { return window.__trimTime; },
            set(value) { window.__trimTime = Number(value) || 0; },
          });
          Object.defineProperty(v, 'paused', {
            configurable: true,
            get() { return window.__videoPaused; },
          });
        }""")

        with page.expect_response(
            lambda r: r.url.endswith(f"/api/photos/{video_id}/trim")
            and r.request.method == "PUT" and r.ok
        ) as put_in:
            page.keyboard.press("i")
        put_in_body = put_in.value.json()
        assert put_in_body["start_ms"] == 2400
        assert put_in_body["end_ms"] == 12500
        assert trim_calls[-1] == (
            "PUT", f"http://localhost/api/photos/{video_id}/trim",
            {"start_ms": 2400, "end_ms": 12500},
        )
        expect(page.locator("#wb-trim-meta")).to_be_visible()
        expect(page.locator("#wb-trim-hint")).to_contain_text(
            "无损流拷贝起点将吸附最近关键帧（约 0.5–2 秒误差）"
        )
        expect(page.locator("#wb-trim-window")).to_be_visible()
        expect(page.locator("#wb-trim-mask-left")).to_be_visible()
        expect(page.locator("#wb-trim-range-label")).to_contain_text("0:02.4")

        page.evaluate("window.__trimTime = 8.0")
        with page.expect_response(
            lambda r: r.url.endswith(f"/api/photos/{video_id}/trim")
            and r.request.method == "PUT" and r.ok
        ) as put_out:
            page.keyboard.press("o")
        put_out_body = put_out.value.json()
        assert put_out_body["start_ms"] == 2400
        assert put_out_body["end_ms"] == 8000
        assert trim_calls[-1] == (
            "PUT", f"http://localhost/api/photos/{video_id}/trim",
            {"start_ms": 2400, "end_ms": 8000},
        )
        expect(page.locator("#wb-trim-range-label")).to_contain_text("0:02.4")
        expect(page.locator("#wb-trim-range-label")).to_contain_text("0:08.0")
        expect(page.locator("#wb-trim-saved")).to_contain_text("预计释放")
        expect(page.locator("#wb-trim-mask-right")).to_be_visible()

        # 暂停状态下停在区间外不强制拉回；正常播放越过 end_ms 自动回跳 start_ms
        page.evaluate("window.__videoPaused = true; window.__trimTime = 8.2")
        page.evaluate(
            "document.getElementById('wb-video').dispatchEvent(new Event('timeupdate'))"
        )
        assert abs(float(page.evaluate("window.__trimTime")) - 8.2) < 0.001
        page.evaluate("window.__videoPaused = false; window.__trimTime = 8.2")
        page.evaluate(
            "document.getElementById('wb-video').dispatchEvent(new Event('timeupdate'))"
        )
        assert abs(float(page.evaluate("window.__trimTime")) - 2.4) < 0.001
        page.evaluate("window.__videoPaused = true")

        # 刷新后从 /api/session 恢复裁剪标记与界面
        page.reload()
        page.locator("#workbench").wait_for()
        page.locator("#view-grid").click()
        expect(page.locator("#grid-view")).to_be_visible()
        page.evaluate("state.compareLayoutPref = 1")
        expect(page.locator(f'#timeline .photo[data-photo="{video_id}"]')).to_be_visible()
        page.locator(f'#timeline .photo[data-photo="{video_id}"] .photo-open').click()
        expect(page.locator("#wb-video")).to_be_visible()
        expect(page.locator("#wb-trim-bar")).to_be_visible()
        expect(page.locator("#wb-trim-meta")).to_be_visible()
        expect(page.locator("#wb-trim-range-label")).to_contain_text("0:02.4")
        expect(page.locator("#wb-trim-range-label")).to_contain_text("0:08.0")
        session_after = page.evaluate("fetch('/api/session').then(r => r.json())")
        video_after = next(
            ph for g in session_after["groups"] for ph in g["photos"]
            if ph["id"] == video_id
        )
        assert video_after["trim"] == {"start_ms": 2400, "end_ms": 8000}
        assert "lock" in video_after["marks"]

        # 清除裁剪调用 DELETE 并恢复未设置状态
        with page.expect_response(
            lambda r: r.url.endswith(f"/api/photos/{video_id}/trim")
            and r.request.method == "DELETE" and r.ok
        ):
            page.locator("#wb-trim-clear").click()
        expect(page.locator("#wb-trim-meta")).to_be_hidden()
        expect(page.locator("#wb-trim-window")).to_be_hidden()
        session_cleared = page.evaluate("fetch('/api/session').then(r => r.json())")
        cleared = next(
            ph for g in session_cleared["groups"] for ph in g["photos"]
            if ph["id"] == video_id
        )
        assert cleared["trim"] is None

        context.close()
        browser.close()


def test_video_trim_overview_shows_pending_trims_and_badge(
    library: LibraryManifest, tmp_path: Path
) -> None:
    """总览页展示待裁剪视频数量与估算裁剪释放空间，并在无待删时露出待删/裁剪入口。"""
    playwright = pytest.importorskip("playwright.sync_api")
    expect = playwright.expect
    app, _, _ = _trim_library(library, tmp_path, "trim-overview")

    with TestClient(app) as client, playwright.sync_playwright() as p:
        session = client.get("/api/session").json()
        items = [ph for g in session["groups"] for ph in g["photos"]]
        video_id = next(ph["id"] for ph in items if ph["media_kind"] == "video")
        put = client.put(
            f"/api/photos/{video_id}/trim", json={"start_ms": 2000, "end_ms": 8000}
        )
        assert put.status_code == 200
        estimated = int(put.json()["estimated_saved_bytes"])
        assert estimated > 0

        browser = _launch_browser(p)
        context = browser.new_context(viewport={"width": 1280, "height": 800})
        page = context.new_page()

        def serve(route: Any) -> None:
            req = route.request
            resp = client.request(
                req.method, req.url, content=req.post_data_buffer, headers=req.headers,
            )
            route.fulfill(
                status=resp.status_code, headers=dict(resp.headers), body=resp.content,
            )

        page.route("**/*", serve)
        page.goto("http://localhost/#/overview")
        page.locator("#ov-body").wait_for()

        expect(page.locator("#ov-releasable-sub")).to_contain_text("待裁剪视频 1 条")
        formatted = page.evaluate("(bytes) => formatBytes(bytes)", estimated)
        expect(page.locator("#ov-releasable-sub")).to_contain_text(formatted)
        expect(page.locator("#ov-releasable-bytes")).to_have_text(formatted)
        slim_width = page.evaluate("document.getElementById('ov-slim-trim').style.width")
        assert slim_width and not slim_width.startswith("0%")
        expect(page.locator("#ov-open-trash")).to_be_visible()
        expect(page.locator("#ov-go-trash")).to_be_visible()
        expect(page.locator("#trash-badge")).to_have_text("1")

        context.close()
        browser.close()


def test_video_trim_trash_and_purge_modal_unified_apply(
    library: LibraryManifest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """待删页与确认弹窗统一列出待淘汰与待裁剪视频，一次 purge 统一落地并刷新视图。"""
    playwright = pytest.importorskip("playwright.sync_api")
    expect = playwright.expect
    from cull import video
    from test_video import FakeVideoBackend

    # 注入离线 FakeVideoBackend 并记录 trim_copy，确保零真实 ffmpeg 子进程（P0）
    def _no_ffmpeg(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("浏览器 E2E 不得调用真实 ffmpeg")

    monkeypatch.setattr(video.FfmpegVideoBackend, "trim_copy", _no_ffmpeg)
    app, folder, video_path = _trim_library(
        library, tmp_path, "trim-unified", extra_static=True
    )
    trim_calls: list[tuple[str, int, int]] = []
    real_trim_copy = FakeVideoBackend.trim_copy

    def _recording_trim_copy(
        self: FakeVideoBackend, source: Path, dest: Path, *, start_ms: int, end_ms: int
    ) -> video.TrimCopyResult:
        trim_calls.append((source.name, start_ms, end_ms))
        return real_trim_copy(self, source, dest, start_ms=start_ms, end_ms=end_ms)

    monkeypatch.setattr(FakeVideoBackend, "trim_copy", _recording_trim_copy)

    with TestClient(app) as client, playwright.sync_playwright() as p:
        session = client.get("/api/session").json()
        items = [ph for g in session["groups"] for ph in g["photos"]]
        by_name = {Path(str(ph["path"])).name: ph for ph in items}
        drop_id = int(by_name["IMG_1001.JPG"]["id"])
        video_id = int(by_name["clip.MOV"]["id"])
        drop_path = Path(str(by_name["IMG_1001.JPG"]["path"]))
        assert client.post(
            "/api/decisions", json={"photo_id": drop_id, "action": "drop"}
        ).status_code == 200
        put = client.put(
            f"/api/photos/{video_id}/trim", json={"start_ms": 2000, "end_ms": 8000}
        )
        assert put.status_code == 200
        estimated = int(put.json()["estimated_saved_bytes"])

        browser = _launch_browser(p)
        context = browser.new_context(viewport={"width": 1280, "height": 800})
        page = context.new_page()

        def serve(route: Any) -> None:
            req = route.request
            resp = client.request(
                req.method, req.url, content=req.post_data_buffer, headers=req.headers,
            )
            route.fulfill(
                status=resp.status_code, headers=dict(resp.headers), body=resp.content,
            )

        page.route("**/*", serve)
        page.goto("http://localhost/#/trash")
        page.locator("#trash-view").wait_for()

        expect(page.locator("#wrapup-count")).to_have_text("1")
        expect(page.locator("#wrapup-trim-section")).to_be_visible()
        expect(page.locator("#wrapup-trim-list .wrapup-trim-item")).to_have_count(1)
        trim_item = page.locator("#wrapup-trim-list .wrapup-trim-item").first
        expect(trim_item).to_contain_text("clip.MOV")
        expect(trim_item).to_contain_text("0:02.0")
        expect(trim_item).to_contain_text("0:08.0")
        expect(page.locator("#wrapup-trim-summary")).to_contain_text("预计释放")
        expect(trim_item).to_contain_text(
            page.evaluate("(bytes) => formatBytes(bytes)", estimated)
        )
        expect(page.locator("#wrapup-purge")).to_be_enabled()
        expect(page.locator("#wrapup-purge")).to_contain_text("裁剪")

        with page.expect_response(
            lambda r: r.url.endswith("/api/quarantine/preview") and r.ok
        ):
            page.locator("#wrapup-purge").click()
        expect(page.locator("#purge-modal")).to_be_visible()
        expect(page.locator("#purge-modal-summary")).to_contain_text("1 张")
        expect(page.locator("#purge-modal-summary")).to_contain_text("1 条待裁剪视频")
        expect(page.locator("#purge-modal-list .purge-modal-item")).to_have_count(2)
        modal_list = page.locator("#purge-modal-list")
        expect(modal_list).to_contain_text("IMG_1001.JPG")
        expect(modal_list).to_contain_text("clip.MOV")
        expect(modal_list).to_contain_text("待淘汰")
        expect(modal_list).to_contain_text("待裁剪视频")
        expect(page.locator("#purge-modal-trim-note")).to_be_visible()
        expect(page.locator("#purge-modal-trim-note")).to_contain_text("关键帧")
        expect(page.locator("#purge-modal-trim-note")).to_contain_text("_cull_trash")
        expect(page.locator("#purge-modal-trim-note")).to_contain_text("*_trim")
        expect(page.locator("#purge-modal-confirm")).to_be_enabled()

        with page.expect_response(
            lambda r: r.url.endswith("/api/quarantine/purge") and r.ok
        ) as purge_resp:
            page.locator("#purge-modal-confirm").click()
        purge = purge_resp.value.json()["purge"]
        assert len(purge["trim_applied"]) == 1
        assert purge["trim_skipped"] == []
        assert trim_calls == [("clip.MOV", 2000, 8000)]
        expect(page.locator("#purge-modal")).to_be_hidden()
        expect(page.locator("#wrapup-count")).to_have_text("0")
        expect(page.locator("#wrapup-trim-section")).to_be_hidden()
        expect(page.locator("#status")).to_contain_text("完成 1 条无损视频裁剪")
        expect(page.locator("#quarantine-batches .quarantine-batch")).to_have_count(1)
        assert not drop_path.exists()
        assert not video_path.exists()
        assert (folder / "clip_trim.MOV").is_file()

        context.close()
        browser.close()


def test_video_filmstrip_free_scrub_and_handle_drag_trim(
    library: LibraryManifest, tmp_path: Path
) -> None:
    """胶片时间轴：自由拖动播放头不改裁剪；拖动 </> 手柄松手保存；拖回全长自动清除。"""
    playwright = pytest.importorskip("playwright.sync_api")
    expect = playwright.expect
    app, _, _ = _trim_library(library, tmp_path, "trim-filmstrip")
    trim_calls: list[tuple[str, str, Any]] = []
    filmstrip_requests: list[str] = []

    with TestClient(app) as client, playwright.sync_playwright() as p:
        session = client.get("/api/session").json()
        items = [ph for g in session["groups"] for ph in g["photos"]]
        video_id = next(ph["id"] for ph in items if ph["media_kind"] == "video")

        browser = _launch_browser(p)
        context = browser.new_context(viewport={"width": 1100, "height": 700})
        page = context.new_page()

        def serve(route: Any) -> None:
            req = route.request
            if "/filmstrip" in req.url:
                filmstrip_requests.append(req.url)
            if "/trim" in req.url:
                payload = json.loads(req.post_data) if req.post_data else None
                trim_calls.append((req.method, req.url, payload))
            resp = client.request(
                req.method, req.url, content=req.post_data_buffer, headers=req.headers,
            )
            route.fulfill(
                status=resp.status_code, headers=dict(resp.headers), body=resp.content,
            )

        page.route("**/*", serve)
        page.goto("http://localhost/#/album")
        page.locator("#grid-view").wait_for()
        page.evaluate("state.compareLayoutPref = 1")
        expect(page.locator(f'#timeline .photo[data-photo="{video_id}"]')).to_be_visible()
        page.locator(f'#timeline .photo[data-photo="{video_id}"] .photo-open').click()

        wb_video = page.locator("#wb-video")
        expect(wb_video).to_be_visible()
        assert wb_video.get_attribute("controls") is None
        expect(page.locator("#wb-trim-bar")).to_be_visible()
        expect(page.locator("#wb-trim-meta")).to_be_hidden()
        expect(page.locator("#wb-filmstrip-img")).to_be_visible()
        assert any(f"/thumbs/{video_id}/filmstrip" in url for url in filmstrip_requests)
        assert page.evaluate(
            "document.getElementById('wb-filmstrip-img').naturalWidth"
        ) > 0
        assert page.evaluate(
            "document.getElementById('wb-filmstrip-track').classList.contains('is-loading-filmstrip')"
        ) is False
        assert page.evaluate(
            "document.getElementById('wb-filmstrip-track').style.getPropertyValue('--filmstrip-poster')"
        ) == ""

        page.evaluate("""() => {
          const v = document.getElementById('wb-video');
          window.__trimTime = 0;
          window.__videoPaused = true;
          Object.defineProperty(v, 'currentTime', {
            configurable: true,
            get() { return window.__trimTime; },
            set(value) { window.__trimTime = Number(value) || 0; },
          });
          Object.defineProperty(v, 'paused', {
            configurable: true,
            get() { return window.__videoPaused; },
          });
        }""")

        track = page.locator("#wb-filmstrip-track")
        box = track.bounding_box()
        assert box is not None
        mid_y = box["y"] + box["height"] / 2

        # 1) 自由点击轨道中部与拖动播放头：只改 currentTime，不发 /trim
        page.mouse.click(box["x"] + box["width"] * 0.5, mid_y)
        assert abs(float(page.evaluate("window.__trimTime")) - 6.25) < 0.25
        assert trim_calls == []
        assert page.evaluate("state.scrubberDragging") is False

        playhead = page.locator("#wb-scrubber-playhead")
        pbox = playhead.bounding_box()
        assert pbox is not None
        page.mouse.move(pbox["x"] + pbox["width"] / 2, mid_y)
        page.mouse.down()
        page.mouse.move(box["x"] + box["width"] * 0.2, mid_y, steps=4)
        page.mouse.up()
        assert abs(float(page.evaluate("window.__trimTime")) - 2.5) < 0.25
        assert trim_calls == []
        expect(page.locator("#wb-trim-meta")).to_be_hidden()

        # 2) 拖动左侧 < 手柄松手自动 PUT，显现裁剪信息与压暗遮罩
        start_handle = page.locator("#wb-trim-handle-start")
        sbox = start_handle.bounding_box()
        assert sbox is not None
        page.mouse.move(sbox["x"] + sbox["width"] / 2, mid_y)
        page.mouse.down()
        page.mouse.move(box["x"] + box["width"] * 0.25, mid_y, steps=5)
        expect(page.locator("#wb-trim-meta")).to_be_visible()
        assert page.evaluate("state.trimHandleDragging") is True
        with page.expect_response(
            lambda r: r.url.endswith(f"/api/photos/{video_id}/trim")
            and r.request.method == "PUT" and r.ok
        ) as start_resp:
            page.mouse.up()
        start_body = start_resp.value.json()
        assert 2700 <= start_body["start_ms"] <= 3600
        assert start_body["end_ms"] == 12500
        assert trim_calls[-1][0] == "PUT"
        assert trim_calls[-1][2] == {
            "start_ms": start_body["start_ms"], "end_ms": start_body["end_ms"],
        }
        assert page.evaluate("state.trimHandleDragging") is False
        expect(page.locator("#wb-trim-window")).to_be_visible()
        expect(page.locator("#wb-trim-mask-left")).to_be_visible()
        expect(page.locator("#wb-trim-range-label")).to_contain_text("0:12.5")

        # 3) 拖动右侧 > 手柄到 75%，实时预览并松手 PUT
        end_handle = page.locator("#wb-trim-handle-end")
        ebox = end_handle.bounding_box()
        assert ebox is not None
        page.mouse.move(ebox["x"] + ebox["width"] / 2, mid_y)
        page.mouse.down()
        page.mouse.move(box["x"] + box["width"] * 0.75, mid_y, steps=5)
        with page.expect_response(
            lambda r: r.url.endswith(f"/api/photos/{video_id}/trim")
            and r.request.method == "PUT" and r.ok
        ) as end_resp:
            page.mouse.up()
        end_body = end_resp.value.json()
        assert end_body["start_ms"] == start_body["start_ms"]
        assert 8700 <= end_body["end_ms"] <= 10000
        expect(page.locator("#wb-trim-meta")).to_be_visible()
        expect(page.locator("#wb-trim-mask-left")).to_be_visible()
        expect(page.locator("#wb-trim-mask-right")).to_be_visible()
        expect(page.locator("#wb-trim-window")).to_be_visible()
        expect(page.locator("#wb-trim-hint")).to_contain_text(
            "无损流拷贝起点将吸附最近关键帧（约 0.5–2 秒误差）"
        )
        expect(page.locator("#wb-trim-saved")).to_contain_text("预计释放")

        # 4) 已设裁剪时，暂停拖动播放头到左右压暗区自由查看且不弹回、不触发 PUT
        before_scrub_calls = len(trim_calls)
        page.mouse.click(box["x"] + box["width"] * 0.9, mid_y)
        assert abs(float(page.evaluate("window.__trimTime")) - 11.25) < 0.3
        page.mouse.click(box["x"] + box["width"] * 0.05, mid_y)
        assert abs(float(page.evaluate("window.__trimTime")) - 0.625) < 0.3
        time_before = float(page.evaluate("window.__trimTime"))
        page.evaluate(
            "document.getElementById('wb-video').dispatchEvent(new Event('timeupdate'))"
        )
        assert abs(float(page.evaluate("window.__trimTime")) - time_before) < 0.001
        assert len(trim_calls) == before_scrub_calls

        # 5) 正常播放越过 end_ms 自动回跳 start_ms
        page.evaluate("""() => {
          window.__videoPaused = false;
          window.__trimTime = 9.8;
          document.getElementById('wb-video').dispatchEvent(new Event('timeupdate'));
        }""")
        assert abs(
            float(page.evaluate("window.__trimTime")) - end_body["start_ms"] / 1000
        ) < 0.001
        page.evaluate("window.__videoPaused = true")

        # 6) 拖回全长：原已有裁剪则自动 DELETE 清除
        sbox = start_handle.bounding_box()
        assert sbox is not None
        page.mouse.move(sbox["x"] + sbox["width"] / 2, mid_y)
        page.mouse.down()
        page.mouse.move(box["x"], mid_y, steps=5)
        with page.expect_response(
            lambda r: r.url.endswith(f"/api/photos/{video_id}/trim")
            and r.request.method == "PUT" and r.ok
        ):
            page.mouse.up()
        ebox = end_handle.bounding_box()
        assert ebox is not None
        page.mouse.move(ebox["x"] + ebox["width"] / 2, mid_y)
        page.mouse.down()
        page.mouse.move(box["x"] + box["width"], mid_y, steps=5)
        with page.expect_response(
            lambda r: r.url.endswith(f"/api/photos/{video_id}/trim")
            and r.request.method == "DELETE" and r.ok
        ):
            page.mouse.up()
        expect(page.locator("#wb-trim-meta")).to_be_hidden()
        expect(page.locator("#wb-trim-window")).to_be_hidden()
        assert trim_calls[-1][0] == "DELETE"

        context.close()
        browser.close()


def test_darkroom_adjacent_independent_videos_prefetch_next_filmstrip(
    tmp_path: Path,
) -> None:
    """暗房进入/切换独立视频后，空闲时自动去重预取相邻视频胶片条且无脚本错误。"""
    playwright = pytest.importorskip("playwright.sync_api")
    expect = playwright.expect
    from test_video import FakeVideoBackend

    folder = tmp_path / "filmstrip-prefetch"
    folder.mkdir()
    for name in ("clip1.MOV", "clip2.MOV", "clip3.MOV"):
        (folder / name).write_bytes(b"v" * 4096)
    backend = FakeVideoBackend(available=True)
    db = tmp_path / "filmstrip-prefetch.sqlite"
    index.scan_folder(folder, db, video_backend=backend)
    group.rebuild(db, window_s=10)
    app = create_app(db, tmp_path / "filmstrip-prefetch-thumbs", video_backend=backend,
                     calibrate=False)
    filmstrip_requests: list[str] = []
    errors: list[str] = []

    with TestClient(app) as client, playwright.sync_playwright() as p:
        session = client.get("/api/session").json()
        video_ids = [
            int(ph["id"])
            for group_entry in session["groups"]
            for ph in group_entry["photos"]
            if ph["media_kind"] == "video"
        ]
        assert len(video_ids) == 3

        browser = _launch_browser(p)
        context = browser.new_context(viewport={"width": 1100, "height": 700})
        page = context.new_page()

        def serve(route: Any) -> None:
            req = route.request
            if "/filmstrip" in req.url:
                filmstrip_requests.append(req.url)
            resp = client.request(
                req.method, req.url, content=req.post_data_buffer, headers=req.headers,
            )
            route.fulfill(
                status=resp.status_code, headers=dict(resp.headers), body=resp.content,
            )

        page.on("pageerror", lambda error: errors.append(str(error)))
        page.on(
            "console",
            lambda message: errors.append(message.text) if message.type == "error" else None,
        )
        page.route("**/*", serve)
        page.goto("http://localhost/#/review")
        page.wait_for_function("state.session !== null")
        page.locator("#workbench").wait_for()
        page.evaluate("""() => {
          state.compareLayoutPref = 1;
          const first = reviewGroups()[0];
          state.focus = { groupId: first.id, index: 0 };
          renderWorkbench();
        }""")
        expect(page.locator("#wb-video")).to_be_visible()
        current_id = int(page.locator("#wb-video").get_attribute("data-photo"))
        assert current_id == video_ids[0]
        next_id = video_ids[1]

        for _ in range(60):
            if any(f"/thumbs/{next_id}/filmstrip" in url for url in filmstrip_requests):
                break
            page.wait_for_timeout(50)
        assert any(f"/thumbs/{next_id}/filmstrip" in url for url in filmstrip_requests), (
            filmstrip_requests
        )
        page.wait_for_timeout(120)
        assert sum(
            1 for url in filmstrip_requests if f"/thumbs/{next_id}/filmstrip" in url
        ) == 1
        assert page.evaluate("filmstripInflight.size") <= 2
        assert errors == [], errors

        context.close()
        browser.close()
