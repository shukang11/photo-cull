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
        browser = p.chromium.launch(channel="msedge")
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
    expect(grid.locator("#wb-img-b")).to_be_visible()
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
    grid.keyboard.press("c")
    grid.keyboard.press("Escape")
    expect(stage).to_have_attribute("data-photo", photo)
    # Vimium 高频冲突键（x/j/k/l）不能触发任何页面动作
    for letter in ("x", "j", "k", "l"):
        grid.keyboard.press(letter)
    expect(stage).to_have_attribute("data-photo", photo)
    payload = grid.evaluate("fetch('/api/session').then(r => r.json())")
    assert payload["dropped"] == []
    # 默认快捷键：c 标不要（自动前进下一张），回退再按 c 恢复保留（留在当前张），a 保护，s 星标
    with grid.expect_response(lambda r: r.url.endswith("/api/decisions") and r.ok):
        grid.keyboard.press("c")
    expect(stage).not_to_have_attribute("data-photo", photo)
    grid.keyboard.press("ArrowLeft")
    expect(stage).to_have_attribute("data-photo", photo)
    expect(status).to_have_text("已标不要")
    grid.keyboard.press("c")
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
    expect(drop_btn).to_have_text("C")
    drop_btn.click()
    expect(drop_btn).to_have_text("请按按键…")
    grid.keyboard.press("q")
    expect(drop_btn).to_have_text("Q")

    grid.locator("#view-review").click()
    stage = grid.locator("#wb-img-b")
    target_photo = stage.get_attribute("data-photo")
    grid.keyboard.press("c")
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
    expect(drop_btn).to_have_text("C")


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
    grid.locator("#wb-img-b").wait_for()
    expect(grid.locator("#wb-filter-all")).to_have_attribute("aria-pressed", "true")
    expect(grid.locator("#wb-queue-list .queue-item")).to_have_count(len(groups))
    expect(grid.locator("#wb-img-b")).to_have_attribute(
        "data-photo", str(unviewed[1]["photos"][0]["id"])
    )
    # 稳定时间轴下按 ArrowUp / ArrowLeft 可随时退回前面已看组
    grid.keyboard.press("ArrowUp")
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

    # 切回全部，按 C 标不要自动前进下一张，回退确认处于 drop 状态，再按 C 恢复保留不跳转
    grid.locator("#wb-filter-all").click()
    current_photo = stage.get_attribute("data-photo")
    with grid.expect_response(lambda r: r.url.endswith("/api/decisions") and r.ok):
        grid.keyboard.press("c")
    expect(stage).not_to_have_attribute("data-photo", current_photo)
    grid.keyboard.press("ArrowLeft")
    expect(stage).to_have_attribute("data-photo", current_photo)
    expect(grid.locator("#wb-photo-state")).to_have_text("已标不要")
    grid.keyboard.press("c")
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
        browser = p.chromium.launch(channel="msedge")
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
        browser = p.chromium.launch(channel="msedge")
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
        expect(page.locator("#wb-img-b")).to_be_visible()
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

    # 通过组列表跳到多张组，验证组内微圆点数量、点击跳转与不要/保护圆点语义
    grid.locator("#wb-queue-toggle").click()
    grid.locator(f'#wb-queue-list .queue-item[data-cluster="{multi["id"]}"]').click()
    grid.locator("#wb-queue-toggle").click()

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
        browser = p.chromium.launch(channel="msedge")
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


def test_video_overview_facet_album_filter_grid_preview_and_darkroom(tmp_path: Path) -> None:
    """独立视频：总览入口、相册筛选、网格预览开关、暗房播放与兼容回退。"""
    playwright = pytest.importorskip("playwright.sync_api")
    expect = playwright.expect
    from PIL import Image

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
        browser = p.chromium.launch(channel="msedge")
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
        browser = p.chromium.launch(channel="msedge")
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
