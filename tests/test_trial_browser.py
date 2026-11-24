"""大批次浏览器回归：真实试用库（939 张 / 538 簇）上的批量流程。

**只读照片、只改副本库。** 源库只当输入：每次运行先用 SQLite backup 落到独立
运行目录，缩略图缓存与监听端口也各自独立，不碰 ``data/trial-isolated/larger/``，
也不复用任何预览缓存。运行目录与截图都落在 gitignored 的 ``data/`` 下。

样本不在盘上时整文件跳过 —— 私有样本不能变成默认验证的必需输入。运行::

    uv run python scripts/trial_regression.py                     # 一键：备份 → 跑 → 前后 report
    uv run --with playwright pytest tests/test_trial_browser.py    # 只跑浏览器场景

断言只用 ``/api/session`` 给出的形状与 SQLite 事实，**不用固定照片 id**：
换一批照片，这些断言照样成立，只是不再是 939 张。
"""

from __future__ import annotations

import hashlib
import json
import os
import socket
import sqlite3
import subprocess  # 只用来拉起本地审查服务与 git rev-parse
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

REPO = Path(__file__).resolve().parents[1]
DEFAULT_SOURCE = REPO / "data" / "trial-isolated" / "larger" / "trial.sqlite"
SOURCE = Path(os.environ.get("CULL_TRIAL_SOURCE") or DEFAULT_SOURCE)
# 由运行脚本准备好的副本（`scripts/trial_regression.py` 会传）；没有就自己备份一份。
GIVEN_COPY = os.environ.get("CULL_TRIAL_DB")
INPUT = Path(GIVEN_COPY) if GIVEN_COPY else SOURCE
VIEWPORT = {"width": 1440, "height": 900}
BOOT_TIMEOUT_S = 90.0
# 页面把轨迹攒成批（3s 一次）才落库，续审点依赖它，所以等待要留够。
TRACE_TIMEOUT_S = 30.0
EMPTY_TABLES = (
    "decision",
    "photo_mark",
    "group_review",
    "photo_view",
    "trial_event",
    "group_feedback",
    "mark_batch",
)
WEB_RESOURCES = ("static/app.js", "static/app.css", "templates/index.html")
_SERVE_SHIM = "from cull.cli import main; import sys; sys.exit(main(sys.argv[1:]))"

pytestmark = pytest.mark.skipif(
    not INPUT.is_file(),
    reason="大批次试用库不在盘上（gitignored），只验证了其它批次",
)


# --------------------------------------------------------------------------- 读数


def _ro(path: Path) -> sqlite3.Connection:
    """源库只读打开：backup 与计数都不该给原库留下任何写入机会。"""
    return sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True, timeout=10)


def _counts(path: Path) -> dict[str, int]:
    with _ro(path) as db:
        return {
            table: int(db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
            for table in EMPTY_TABLES
        }


def _facts(path: Path) -> dict[str, int]:
    with _ro(path) as db:
        photos = int(db.execute("SELECT COUNT(*) FROM photo").fetchone()[0])
        members = int(db.execute("SELECT COUNT(*) FROM group_member").fetchone()[0])
        clusters = int(db.execute("SELECT COUNT(*) FROM photo_group").fetchone()[0])
    return {"photos": photos, "members": members, "clusters": clusters}


def _photo_stats(path: Path) -> dict[str, tuple[int, int]]:
    """照片文件的 (mtime_ns, size)。运行前后要一模一样，才谈得上"只读照片"。"""
    with _ro(path) as db:
        rows = db.execute("SELECT path FROM photo").fetchall()
    stats: dict[str, tuple[int, int]] = {}
    for (raw,) in rows:
        stat = Path(str(raw)).stat()
        stats[str(raw)] = (stat.st_mtime_ns, stat.st_size)
    return stats


def _copy_database(source: Path, target: Path) -> None:
    """SQLite 在线备份 API —— 不 copy 文件，避免拿到半写的库。"""
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists():
        target.unlink()
    with _ro(source) as source_db, sqlite3.connect(target) as target_db:
        source_db.backup(target_db)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


# --------------------------------------------------------------------------- 环境


def _stamp() -> str:
    return datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def _serve(db: Path, port: int, log: Path) -> subprocess.Popen[bytes]:
    """用真实 ``cull review`` 起服务：端口与缓存目录都由运行目录决定。"""
    python_path = os.pathsep.join(
        part for part in (str(REPO / "src"), os.environ.get("PYTHONPATH", "")) if part
    )
    with log.open("wb") as handle:
        return subprocess.Popen(
            [
                sys.executable, "-c", _SERVE_SHIM,
                "review", "--db", str(db), "--port", str(port),
            ],
            cwd=REPO,
            env={**os.environ, "PYTHONPATH": python_path},
            stdout=handle,
            stderr=subprocess.STDOUT,
        )


def _wait_ready(db: Path, port: int, proc: subprocess.Popen[bytes], log: Path) -> dict[str, Any]:
    deadline = time.monotonic() + BOOT_TIMEOUT_S
    url = f"http://127.0.0.1:{port}/api/session"
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            tail = log.read_text(encoding="utf-8", errors="replace")[-2000:]
            raise RuntimeError(f"审查服务退出（{proc.returncode}）：\n{tail}")
        try:
            with urllib.request.urlopen(url, timeout=3) as response:
                if response.status == 200:
                    payload: dict[str, Any] = json.loads(response.read())
                    return payload
        except (urllib.error.URLError, ConnectionError, TimeoutError):
            time.sleep(0.1)
    raise RuntimeError(f"审查服务 {BOOT_TIMEOUT_S:.0f}s 内没有就绪：{db}")


# --------------------------------------------------------------------------- 证据


@dataclass
class Evidence:
    """一次运行的可复跑记录：耗时、错误、截图。断言与证据同一份事实。"""

    run_dir: Path
    timings: list[dict[str, Any]] = field(default_factory=list)
    console_errors: list[str] = field(default_factory=list)
    page_errors: list[str] = field(default_factory=list)
    image_failures: list[str] = field(default_factory=list)
    request_failures: list[str] = field(default_factory=list)
    aborted: list[str] = field(default_factory=list)
    loaded: dict[str, int] = field(default_factory=lambda: {"thumbs": 0, "full": 0})
    screenshots: list[str] = field(default_factory=list)

    @property
    def shots(self) -> Path:
        target = self.run_dir / "evidence" / "screenshots"
        target.mkdir(parents=True, exist_ok=True)
        return target

    @contextmanager
    def timed(self, label: str) -> Iterator[None]:
        started = time.perf_counter()
        try:
            yield
        finally:
            self.timings.append(
                {"label": label, "ms": round((time.perf_counter() - started) * 1000, 1)}
            )

    def shot(self, page: Any, name: str) -> None:
        path = self.shots / f"{name}.png"
        page.screenshot(path=str(path), full_page=False)
        self.screenshots.append(str(path.relative_to(self.run_dir)))

    def watch(self, page: Any) -> None:
        def on_console(message: Any) -> None:
            if message.type == "error":
                self.console_errors.append(message.text)

        def on_response(response: Any) -> None:
            url = response.url
            if "/thumbs/" in url:
                kind = "thumbs"
            elif "/full/" in url:
                kind = "full"
            else:
                return
            if response.status == 200:
                self.loaded[kind] += 1
            else:
                self.image_failures.append(f"HTTP {response.status} {url}")

        def on_failed(request: Any) -> None:
            failure = request.failure or "unknown"
            if "ERR_ABORTED" in failure:  # 翻页/刷新主动取消的请求，不是坏图
                self.aborted.append(request.url)
                return
            self.request_failures.append(f"{failure} {request.url}")

        page.on("console", on_console)
        page.on("pageerror", lambda error: self.page_errors.append(str(error)))
        page.on("response", on_response)
        page.on("requestfailed", on_failed)

    def check_quiet(self) -> None:
        """控制台、脚本异常、图片加载：一处都不许有。"""
        assert not self.console_errors, self.console_errors
        assert not self.page_errors, self.page_errors
        assert not self.image_failures, self.image_failures
        assert not self.request_failures, self.request_failures


@dataclass
class Trial:
    page: Any
    url: str
    db: Path
    source: Path
    run_dir: Path
    evidence: Evidence
    initial: dict[str, Any]

    def decisions(self, photo_id: int) -> list[tuple[str, str | None]]:
        with _ro(self.db) as db:
            rows = db.execute(
                "SELECT action, undone_at FROM decision WHERE photo_id = ? ORDER BY id",
                (photo_id,),
            ).fetchall()
        return [(str(action), None if undone is None else str(undone)) for action, undone in rows]


def _manifest(trial: Trial) -> dict[str, Any]:
    commit = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=REPO, text=True).strip()
    dirty = [
        line for line in
        subprocess.check_output(["git", "status", "--porcelain"], cwd=REPO, text=True).splitlines()
        if line
    ]
    log = trial.run_dir / "server.log"
    return {
        "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "commit": commit,
        "dirty": bool(dirty),
        "dirty_paths": dirty,
        "browser": "Microsoft Edge via Playwright",
        "viewport": VIEWPORT,
        "url": trial.url,
        "input": {
            "source_db": str(trial.source),
            "source_exists": trial.source.is_file(),
            "source_sha256": _sha256(trial.source) if trial.source.is_file() else None,
            "copy_db": str(trial.db),
            "copy_sha256": _sha256(trial.db),
        },
        "scale": {
            **_facts(trial.db),
            "viewed_at_load": len(trial.initial["review"]["viewed"]),
        },
        "web_sha256": {
            name: _sha256(REPO / "src" / "cull" / "web" / name) for name in WEB_RESOURCES
        },
        "boot_session_counts": trial.initial["review"]["counts"],
        "timings_ms": trial.evidence.timings,
        "console_errors": trial.evidence.console_errors,
        "page_errors": trial.evidence.page_errors,
        "image_failures": trial.evidence.image_failures,
        "request_failures": trial.evidence.request_failures,
        "aborted_requests": len(trial.evidence.aborted),
        "images_loaded": trial.evidence.loaded,
        "db_after": _counts(trial.db),
        "screenshots": trial.evidence.screenshots,
        "server_log_tail": (
            log.read_text(encoding="utf-8", errors="replace").splitlines()[-15:]
            if log.is_file() else []
        ),
    }


@pytest.fixture(scope="module")
def trial() -> Iterator[Trial]:
    playwright = pytest.importorskip("playwright.sync_api")
    given = GIVEN_COPY
    if given:
        db = Path(given).resolve()
        run_dir = Path(os.environ.get("CULL_TRIAL_RUN_DIR") or db.parent).resolve()
    else:
        run_dir = Path(
            os.environ.get("CULL_TRIAL_RUN_DIR")
            or REPO / "data" / "trial-isolated" / "regression" / f"browser-{_stamp()}"
        ).resolve()
        db = run_dir / "batch.sqlite"
        _copy_database(SOURCE, db)
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / "evidence").mkdir(exist_ok=True)

    # 干净起步是这套断言的前提：脏库上跑出来的"续审 / 收尾"没有意义。
    dirty = {table: count for table, count in _counts(db).items() if count}
    assert not dirty, f"副本库里已经有标记或轨迹，换一个新目录：{dirty}"
    assert _facts(db)["photos"] == _facts(db)["members"], "每张照片必须正好在一个簇里"
    before = _photo_stats(db)

    log = run_dir / "server.log"
    port = int(os.environ.get("CULL_TRIAL_PORT") or 0) or _free_port()
    evidence = Evidence(run_dir=run_dir)
    with evidence.timed("server_boot"):
        proc = _serve(db, port, log)
        initial = _wait_ready(db, port, proc, log)

    url = f"http://127.0.0.1:{port}/"
    manager = playwright.sync_playwright().start()
    browser = manager.chromium.launch(channel="msedge")
    context = browser.new_context(viewport=VIEWPORT)
    page = context.new_page()
    evidence.watch(page)
    trial = Trial(
        page=page, url=url, db=db, source=SOURCE, run_dir=run_dir,
        evidence=evidence, initial=initial,
    )
    try:
        with evidence.timed("first_paint"):
            page.goto(url)
            page.locator("#wb-img-b").wait_for()
            page.wait_for_function("document.querySelector('#progress').textContent.includes('组')")
            page.wait_for_function("document.querySelector('#wb-img-b').naturalWidth > 0")
        yield trial
    finally:
        try:
            assert before == _photo_stats(db), "运行中有照片被改动：这违反 P2（只标记，不碰文件）"
            manifest = _manifest(trial)
            manifest["photos_unchanged"] = len(before)
            (run_dir / "evidence" / "manifest.json").write_text(
                json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
            )
        finally:
            context.close()
            browser.close()
            manager.stop()
            proc.terminate()
            try:
                proc.wait(timeout=15)
            except subprocess.TimeoutExpired:  # pragma: no cover - 只在服务卡死时走到
                proc.kill()


# --------------------------------------------------------------------------- 小工具


def session(page: Any) -> dict[str, Any]:
    payload: dict[str, Any] = page.evaluate("fetch('/api/session').then(r => r.json())")
    return payload


def wait_until(condition: Callable[[], bool], message: str, timeout: float = 25.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return
        time.sleep(0.2)
    raise AssertionError(f"等待超时（{timeout:.0f}s）：{message}")


def active_day_index(page: Any) -> int:
    """侧栏点亮的那一天的下标；没有或不唯一都返回 -1（不依赖自动等待）。"""
    indexes: list[int] = page.evaluate(
        "[...document.querySelectorAll('.day-link')]"
        ".flatMap((link, index) => link.classList.contains('active') ? [index] : [])"
    )
    return indexes[0] if len(indexes) == 1 else -1


def assert_highlight_matches_viewport(page: Any) -> None:
    """侧栏高亮必须是"视口里第一个还在的日期"，不是某个看不见的日期。

    判据与实现无关：被点亮那天之后的日期都还没进入阅读区，之前的天都已经过去。
    """
    state: dict[str, Any] = page.evaluate("""() => {
      const days = [...document.querySelectorAll('.day')];
      const links = [...document.querySelectorAll('.day-link')];
      const top = Math.max(
        document.querySelector('.toast-stack').getBoundingClientRect().bottom,
        document.querySelector('#grid-view .view-head').getBoundingClientRect().bottom,
      );
      return {
        top,
        bottoms: days.map((day) => day.getBoundingClientRect().bottom),
        active: links.flatMap((link, index) => link.classList.contains('active') ? [index] : []),
      };
    }""")
    assert len(state["active"]) == 1, f"网格可见时该有且只有一个日期被点亮：{state}"
    index = int(state["active"][0])
    assert state["bottoms"][index] > state["top"], state
    assert all(bottom <= state["top"] + 1 for bottom in state["bottoms"][:index]), state


def day_of(group: dict[str, Any]) -> str:
    return str(group["started_at"] or "no-time")[:10]


def done_groups(payload: dict[str, Any]) -> set[int]:
    """服务端口径：成员全都看过 = done。这里按同一口径重算，用来交叉核对。"""
    viewed = set(payload["review"]["viewed"])
    return {
        int(group["id"])
        for group in payload["groups"]
        if {photo["id"] for photo in group["photos"]} <= viewed
    }


def active_decisions(db: Path) -> dict[int, str]:
    with _ro(db) as connection:
        rows = connection.execute(
            "SELECT photo_id, action FROM decision WHERE undone_at IS NULL"
        ).fetchall()
    return {int(photo_id): str(action) for photo_id, action in rows}


# --------------------------------------------------------------------------- 场景


def test_whole_batch_renders_every_cluster_without_load_failures(trial: Trial) -> None:
    """939 张 / 538 簇一次进页面：不截断、不报错、不吞图。"""
    page, evidence = trial.page, trial.evidence
    payload = session(page)
    groups = payload["groups"]
    photo_ids = [photo["id"] for group in groups for photo in group["photos"]]

    assert len(photo_ids) == len(set(photo_ids)), "一张照片不能出现在两个簇里"
    assert payload["progress"]["total"] == len(photo_ids)
    assert payload["review"]["counts"]["total"] == len(groups)
    assert len({day_of(group) for group in groups}) >= 2, "跨日期导航要有真日期可跨"
    assert max(len(group["photos"]) for group in groups) >= 3, "要多张簇才谈得上组内续审"
    assert payload["dropped"] == [], "新副本库不该有已标不要"

    # 首屏就在审片：工作台显示一张，且这张被记为已看（不是"打开页面就算全看完"）。
    assert page.locator("#workbench").is_visible()
    assert len(payload["review"]["viewed"]) == 1
    assert page.locator("#progress").inner_text().startswith(
        f"已看完 {payload['review']['counts']['done']}/{len(groups)} 组"
    )

    with evidence.timed("grid_render"):
        page.locator("#view-grid").click()
        page.locator(".cluster").first.wait_for()
    assert page.locator(".cluster").count() == len(groups)
    assert page.locator(".photo").count() == len(photo_ids)
    days = {day_of(group) for group in groups}
    assert page.locator(".day").count() == len(days)
    assert page.locator(".day-link").count() == len(days)
    evidence.shot(page, "01-grid-full-batch")
    evidence.check_quiet()


def test_cross_date_navigation_crosses_the_day_boundary(trial: Trial) -> None:
    """跨日期导航：看片用方向键越过日期边界返回总览时，落点真的换了一天，且不被置顶栏盖住。"""
    page, evidence = trial.page, trial.evidence
    current = session(page)
    groups = current["groups"]
    done_ids = {key for key, value in current["review"]["statuses"].items() if value == "done"}
    index = next(
        position for position in range(len(groups) - 1)
        if day_of(groups[position]) != day_of(groups[position + 1])
        and str(groups[position]["id"]) not in done_ids
        and str(groups[position + 1]["id"]) not in done_ids
    )
    before_day, after_day = groups[index], groups[index + 1]

    page.locator("#view-grid").click()
    page.locator(".cluster").first.wait_for()

    # 从下一天第一张进入看片后按左箭头，跨到上一天最后一张再 Esc 回总览。
    page.locator(f'.photo[data-photo="{after_day["photos"][0]["id"]}"] .photo-open').click()
    with evidence.timed("cross_day_backwards"):
        page.keyboard.press("ArrowLeft")
        page.keyboard.press("Escape")
    target = page.locator(".photo.focused")
    assert target.get_attribute("data-photo") == str(before_day["photos"][-1]["id"])
    assert day_of(before_day) < day_of(after_day)

    bounds = target.locator("img").evaluate(
        """img => {
          const r = img.getBoundingClientRect();
          const sticky = Math.max(
            document.querySelector('.toast-stack').getBoundingClientRect().bottom,
            document.querySelector('#grid-view .view-head').getBoundingClientRect().bottom,
          );
          const heading = img.closest('.day').querySelector('h2').getBoundingClientRect().bottom;
          return {top: r.top, bottom: r.bottom, sticky, heading, height: innerHeight};
        }"""
    )
    assert bounds["top"] >= max(bounds["sticky"], bounds["heading"]) - 1, bounds
    assert bounds["bottom"] <= bounds["height"] + 1, bounds
    assert_highlight_matches_viewport(page)
    evidence.shot(page, "02-cross-day-backwards")

    # 反向：打开看片后按右箭头回到下一天第一组的第一张，再 Esc 回总览。
    with evidence.timed("cross_day_forwards"):
        page.keyboard.press("Enter")
        page.keyboard.press("ArrowRight")
        page.keyboard.press("Escape")
    assert page.locator(".photo.focused").get_attribute(
        "data-photo"
    ) == str(after_day["photos"][0]["id"])
    assert_highlight_matches_viewport(page)
    evidence.shot(page, "03-cross-day-forwards")

    # 跨日期的另一条入口：侧栏按日期跳转，高亮要落到被点的那一天。
    target_day = max(1, page.locator(".day").count() // 2)
    with evidence.timed("jump_to_day"):
        page.locator(".day-link").nth(target_day).click()
        wait_until(
            lambda: active_day_index(page) == target_day,
            f"点日期跳转后侧栏高亮要落在第 {target_day} 天（现在是 {active_day_index(page)}）",
        )
    evidence.shot(page, "04-jump-to-day")
    evidence.check_quiet()


def test_partial_group_refresh_resumes_at_first_unviewed_photo(trial: Trial) -> None:
    """看一部分 → 刷新 → 续审：落回组内第一张没看过的，且没看完的组不算已看。"""
    page, evidence = trial.page, trial.evidence
    expect = pytest.importorskip("playwright.sync_api").expect
    before = session(page)
    viewed = set(before["review"]["viewed"])
    group = next(
        group for group in before["groups"]
        if len(group["photos"]) >= 3
        and int(group["id"]) not in done_groups(before)
        and sum(photo["id"] not in viewed for photo in group["photos"]) >= 2
    )
    ids = [photo["id"] for photo in group["photos"]]

    page.locator("#view-grid").click()
    page.locator(".cluster").first.wait_for()
    with evidence.timed("open_third_photo_in_group"):
        page.locator(f'.photo[data-photo="{ids[2]}"] .photo-open').click()
        expect(page.locator("#wb-img-b")).to_have_attribute("data-photo", str(ids[2]))
        expect(page.locator("#wb-counts")).to_contain_text(f"本组已看 1/{len(ids)}")

    # 只看了一部分：这一簇不能算已看完，而成员都看过的簇必须是 done。
    partial = session(page)
    assert partial["review"]["statuses"].get(str(group["id"])) is None
    assert done_groups(partial) == {
        int(key) for key, value in partial["review"]["statuses"].items() if value == "done"
    }, "已看组必须恰好是成员都看过的组"
    assert done_groups(partial), "首屏那张单张簇已经看完，应该是 done"

    # 续审优先最近打开的未完成簇 —— 先把这条轨迹刷进库再刷新。
    wait_until(
        lambda: (session(page)["resume"] or {}).get("group_id") == group["id"],
        "最近打开的簇要落进试用轨迹，续审才有依据",
        timeout=TRACE_TIMEOUT_S,
    )
    evidence.shot(page, "05-partial-group")

    with evidence.timed("reload_after_partial"):
        page.reload()
        page.locator("#wb-img-b").wait_for()
        page.wait_for_function("document.querySelector('#progress').textContent.includes('组')")
    refreshed = session(page)
    assert refreshed["review"]["statuses"].get(str(group["id"])) is None, "看一半不是看完"
    assert done_groups(refreshed) == {
        int(key) for key, value in refreshed["review"]["statuses"].items() if value == "done"
    }
    expect(page.locator("#wb-img-b")).to_have_attribute("data-photo", str(ids[2]))

    with evidence.timed("wrapup_continue_to_first_unviewed"):
        page.locator("#nav-trash").click()
        counted = refreshed["review"]["counts"]
        expect(page.locator("#wrapup-progress")).to_contain_text(
            f"已看完 {counted['done']}/{counted['total']} 组"
        )
        page.locator("#wrapup-continue").click()
    expect(page.locator("#wb-img-b")).to_have_attribute("data-photo", str(ids[0]))
    expect(page.locator("#wb-strip .is-current")).to_have_attribute("data-photo", str(ids[0]))
    expect(page.locator("#wb-counts")).to_contain_text(f"本组已看 2/{len(ids)}")
    assert page.locator("#wb-title").inner_text() == f"第 1 / {len(ids)} 张"
    evidence.shot(page, "06-resumed-first-unviewed")
    evidence.check_quiet()


def test_fully_viewed_group_reads_done_and_continue_skips_it(trial: Trial) -> None:
    """看完一整簇 = done，且不跳离最后一张；「继续」只去未完成的簇。"""
    page, evidence = trial.page, trial.evidence
    expect = pytest.importorskip("playwright.sync_api").expect
    before = session(page)
    group = next(
        group for group in before["groups"]
        if len(group["photos"]) == 1 and int(group["id"]) not in done_groups(before)
    )
    only = group["photos"][0]["id"]

    page.locator("#view-grid").click()
    page.locator(".cluster").first.wait_for()
    with evidence.timed("open_single_photo_group"):
        page.locator(f'.photo[data-photo="{only}"] .photo-open').click()
        wait_until(
            lambda: session(page)["review"]["statuses"].get(str(group["id"])) == "done",
            "成员都看过就该自动完成本簇",
        )
    # 完成后仍停在最后一张，不自己跳走。
    expect(page.locator("#wb-img-b")).to_have_attribute("data-photo", str(only))
    expect(page.locator("#wb-counts")).to_contain_text("已看完")

    marked = session(page)
    assert marked["review"]["counts"]["done"] == before["review"]["counts"]["done"] + 1
    assert done_groups(marked) == {
        int(key) for key, value in marked["review"]["statuses"].items() if value == "done"
    }

    with evidence.timed("wrapup_continue_skips_done_group"):
        page.locator("#nav-trash").click()
        page.locator("#wrapup-continue").click()
        page.locator("#wb-img-b").wait_for()
    landed = session(page)
    landed_photo = int(page.locator("#wb-img-b").get_attribute("data-photo"))
    assert landed_photo != only
    landed_group = next(
        group for group in landed["groups"]
        if any(photo["id"] == landed_photo for photo in group["photos"])
    )
    assert int(landed_group["id"]) not in done_groups(landed), "「继续」不该回到已看完的簇"
    evidence.shot(page, "07-done-group-and-next")
    evidence.check_quiet()


def test_drop_undo_and_wrapup_list_match_the_database(trial: Trial) -> None:
    """标不要 → 收尾清单 → 撤销：清单、页面状态、落库标记三处必须同一份事实。"""
    page, evidence = trial.page, trial.evidence
    expect = pytest.importorskip("playwright.sync_api").expect
    before = session(page)
    group = next(
        group for group in before["groups"]
        if len(group["photos"]) >= 2
        and all(photo["decision"] != "drop" for photo in group["photos"])
    )
    photo = group["photos"][1]
    photo_id = int(photo["id"])
    name = Path(photo["path"]).name
    assert trial.decisions(photo_id) == []

    page.locator("#view-grid").click()
    page.locator(".cluster").first.wait_for()
    page.locator(f'.photo[data-photo="{photo_id}"] .photo-open').click()
    expect(page.locator("#wb-img-b")).to_have_attribute("data-photo", str(photo_id))
    expect(page.locator("#wb-photo-state")).to_have_text("默认保留")

    with evidence.timed("mark_drop"):
        with page.expect_response(lambda r: r.url.endswith("/api/decisions") and r.ok):
            page.locator("#wb-drop").click()
        expect(page.locator("#wb-photo-state")).to_have_text("已标不要")
    decision = trial.decisions(photo_id)
    assert [(action, undone) for action, undone in decision] == [("drop", None)]

    dropped = session(page)["dropped"]
    assert [entry["photo_id"] for entry in dropped] == [photo_id]
    assert active_decisions(trial.db) == {photo_id: "drop"}
    expect(page.locator("#trash-badge")).to_have_text(str(len(dropped)))

    with evidence.timed("open_wrapup_list"):
        page.locator("#nav-trash").click()
        expect(page.locator("#wrapup-count")).to_have_text(str(len(dropped)))
        expect(page.locator("#wrapup-list .wrapup-card")).to_have_count(len(dropped))
    assert page.locator("#wrapup-list .wrapup-card .path").inner_text() == name
    evidence.shot(page, "08-wrapup-dropped-list")

    with evidence.timed("undo_drop_from_wrapup"):
        page.locator("#wrapup-list .wrapup-card button").click()
        expect(page.locator("#wrapup-count")).to_have_text("0")
        expect(page.locator("#wrapup-list .wrapup-card")).to_have_count(0)
    assert session(page)["dropped"] == []
    assert active_decisions(trial.db) == {}
    assert [(action, undone is None) for action, undone in trial.decisions(photo_id)] == [
        ("drop", False)
    ], "撤销是打戳，不是删行"
    expect(page.locator("#wrapup-list .path")).to_have_text("还没有照片被标为「不要」")
    evidence.shot(page, "09-wrapup-after-undo")

    page.locator("#view-review").click()
    expect(page.locator("#wb-photo-state")).to_have_text("默认保留")
    expect(page.locator("#wb-drop-label")).to_have_text("不要")
    evidence.check_quiet()
