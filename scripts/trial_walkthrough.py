"""录一段真实批次的使用视频（供人回看，**不是**验收证据）。

它按固定脚本在当前构建上走一遍页面：审片 → 信息/信号 → 翻片 → 星标/锁定（互斥）→
标不要 → 网格与日期导航 → 收尾清单里撤销 → 续审 → 诊断一致率。录成 mp4（WebM 也留着），
并在同一目录写步骤清单与前后 ``cull report``。

这不是测试，也不是人工挑片：脚本的停留时长是给人看的节奏，不能折算成人的决策速度；
视频里也没有任何"选得好不好"的判断——那必须由人来做。

用法::

    uv run python scripts/trial_walkthrough.py
    uv run python scripts/trial_walkthrough.py --source data/trial-isolated/larger/trial.sqlite

只读照片、只改副本库；视频、截图与副本都落在 gitignored 的 ``data/`` 下。
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from trial_regression import DEFAULT_SOURCE, REPO, cull_report, read_facts

WALKTHROUGH_ROOT = REPO / "data" / "trial-isolated" / "walkthrough"
VIEWPORT = {"width": 1440, "height": 900}
BOOT_TIMEOUT_S = 90.0
_SERVE_SHIM = "from cull.cli import main; import sys; sys.exit(main(sys.argv[1:]))"

# 录屏里的一行说明条：只是录制叠加，不属于页面本身。
_CAPTION_JS = """text => {
  let node = document.getElementById('walkthrough-caption');
  if (!node) {
    node = document.createElement('div');
    node.id = 'walkthrough-caption';
    node.style.cssText = [
      'position:fixed', 'left:16px', 'bottom:16px', 'z-index:9999', 'max-width:62%',
      'padding:10px 14px', 'border-radius:10px', 'background:rgba(10,12,18,.86)',
      'color:#f4f6fb', 'font:500 15px/1.5 system-ui,-apple-system,sans-serif',
      'box-shadow:0 6px 24px rgba(0,0,0,.45)', 'pointer-events:none',
    ].join(';');
    document.body.append(node);
  }
  node.textContent = text;
}"""


def say(line: str) -> None:
    print(line, flush=True)


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def serve(db: Path, port: int, log: Path) -> subprocess.Popen[bytes]:
    python_path = os.pathsep.join(
        part for part in (str(REPO / "src"), os.environ.get("PYTHONPATH", "")) if part
    )
    with log.open("wb") as handle:
        return subprocess.Popen(
            [sys.executable, "-c", _SERVE_SHIM, "review", "--db", str(db), "--port", str(port)],
            cwd=REPO,
            env={**os.environ, "PYTHONPATH": python_path},
            stdout=handle,
            stderr=subprocess.STDOUT,
        )


def wait_ready(port: int, proc: subprocess.Popen[bytes], log: Path) -> dict[str, Any]:
    deadline = time.monotonic() + BOOT_TIMEOUT_S
    url = f"http://127.0.0.1:{port}/api/session"
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            tail = log.read_text(encoding="utf-8", errors="replace")[-1500:]
            raise RuntimeError(f"审查服务退出（{proc.returncode}）：\n{tail}")
        try:
            with urllib.request.urlopen(url, timeout=3) as response:
                if response.status == 200:
                    payload: dict[str, Any] = json.loads(response.read())
                    return payload
        except (urllib.error.URLError, ConnectionError, TimeoutError):
            time.sleep(0.1)
    raise RuntimeError("审查服务没有就绪")


class Recorder:
    """一步步走，顺手记下耗时；每步都往画面上贴一行说明。"""

    def __init__(self, page: Any, root: Path) -> None:
        self.page = page
        self.root = root
        self.steps: list[dict[str, Any]] = []
        self.started = time.perf_counter()
        (root / "evidence" / "screenshots").mkdir(parents=True, exist_ok=True)

    def step(self, caption: str, *, hold_ms: int = 1200, shot: str | None = None) -> None:
        begun = time.perf_counter()
        self.page.evaluate(_CAPTION_JS, caption)
        self.page.wait_for_timeout(hold_ms)
        if shot:
            path = self.root / "evidence" / "screenshots" / f"{shot}.png"
            self.page.screenshot(path=str(path))
        self.steps.append(
            {
                "caption": caption,
                "at_s": round(begun - self.started, 2),
                "hold_ms": hold_ms,
                "screenshot": None if shot is None else f"evidence/screenshots/{shot}.png",
            }
        )

    def settle(self, ms: int) -> None:
        self.page.wait_for_timeout(ms)


def walk(page: Any, recorder: Recorder) -> None:
    """一次真实页面的走查。断言只保证录像里确实是这些状态，不给挑片质量下结论。"""
    from playwright.sync_api import expect

    session = page.evaluate("fetch('/api/session').then(r => r.json())")
    groups = session["groups"]
    photo_count = sum(len(group["photos"]) for group in groups)
    days = len({(group["started_at"] or "no-time")[:10] for group in groups})
    burst = next(group for group in groups[1:] if len(group["photos"]) >= 3)

    recorder.step(
        f"① 打开就是审片：{photo_count} 张 / {len(groups)} 簇 / {days} 个日期块（含无时间）"
        "（时间窗 10s 是展示默认值，非标定）",
        hold_ms=2600, shot="01-open-review",
    )

    page.locator("#wb-info-toggle").click()
    expect(page.locator("#wb-info-panel")).to_be_visible()
    recorder.step(
        "② 信息面板只有拍摄事实：时间、时区、尺寸、路径（诊断与信号留在标定模式）",
        hold_ms=2600, shot="02-info",
    )
    page.locator("#wb-info-toggle").click()

    page.locator("#view-grid").click()
    page.locator(".cluster").first.wait_for()
    recorder.step(
        f"③ 网格：{len(groups)} 簇按 {days} 个日期块铺开，一簇就是同一时刻的一串",
        hold_ms=2400, shot="03-grid",
    )
    tile = page.locator(f'.cluster[data-cluster="{burst["id"]}"] .photo-open').first
    tile.scroll_into_view_if_needed()
    tile.click()
    expect(page.locator("#wb-img-b")).to_be_visible()
    recorder.step(
        f"④ 进一簇连拍（这组 {len(burst['photos'])} 张）：胶片带放同组照片，"
        "方向键逐张看",
        hold_ms=2000, shot="04-burst-opened",
    )
    for _ in range(2):
        page.keyboard.press("ArrowRight")
        page.wait_for_function("document.querySelector('#wb-img-b').naturalWidth > 0")
        recorder.settle(1300)
    expect(page.locator("#wb-counts")).to_contain_text("本组已看 3/")
    recorder.step("   逐张看才计数：看过的才算看过，打开页面不等于看完", hold_ms=1800,
                  shot="05-counts")

    page.locator("#wb-info-toggle").click()
    page.locator("#wb-star").click()
    page.locator("#wb-info-toggle").click()
    recorder.settle(900)
    page.locator("#wb-lock").click()
    expect(page.locator("#wb-lock")).to_have_attribute("aria-pressed", "true")
    expect(page.locator("#wb-drop")).to_be_disabled()
    recorder.step(
        "⑤ 保护 = 锁死不删；受保护的照片不能直接标不要",
        hold_ms=2600, shot="06-star-and-lock",
    )

    page.locator("#wb-lock").click()
    expect(page.locator("#wb-drop")).to_be_enabled()
    page.wait_for_timeout(600)
    page.locator("#wb-drop").click()
    expect(page.locator("#wb-photo-state")).to_have_text("已标不要")
    recorder.step("⑥ 标不要：只写一条标记，磁盘上的文件一个字节都不动", hold_ms=2400,
                  shot="07-dropped")

    page.locator("#view-grid").click()
    page.locator(".cluster").first.wait_for()
    page.locator(".day-link").nth(6).click()
    recorder.settle(1500)
    recorder.step("⑦ 按日期跳转：同一天的照片连着看，跨天不混在一起", hold_ms=2200,
                  shot="08-date-jump")

    page.locator("#view-review").click()
    expect(page.locator("#wb-img-b")).to_be_visible()
    recorder.step("⑧ 切回看片保留同一张照片（总览与看片共享焦点）", hold_ms=2000)

    page.locator("#nav-trash").click()
    expect(page.locator("#wrapup-count")).to_have_text("1")
    recorder.step(
        "⑨ 待删清单：已标不要只有这 1 张；原片未移动或删除，放回保留只是撤销标记",
        hold_ms=2800, shot="09-wrapup-list",
    )
    page.locator("#wrapup-list .wrapup-card button").click()
    expect(page.locator("#wrapup-count")).to_have_text("0")
    recorder.step("   在清单里撤销这一张：计数归零，行还在库里（可回访）", hold_ms=2200,
                  shot="10-wrapup-undo")
    page.locator("#wrapup-continue").click()
    page.wait_for_timeout(1600)
    recorder.step(
        "⑩ 继续看未看的照片：落到这一组第一张没看过的，已看组不会被再翻一遍",
        hold_ms=2600, shot="11-resume-first-unviewed",
    )

    recorder.step(
        "⑪ 结束：页面只做这三件事——看照片、标要不要、确认。"
        "原片未移动或删除，试用库留着可回访",
        hold_ms=2800, shot="12-end",
    )


def convert(webm: Path, root: Path) -> dict[str, Any]:
    """WebM → H.264 mp4（能直接双击播放）；顺便量一下时长。"""
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None:
        return {"mp4": None, "reason": "ffmpeg 不在 PATH"}
    mp4 = root / "usage.mp4"
    run = subprocess.run(
        [ffmpeg, "-y", "-loglevel", "error", "-i", str(webm), "-c:v", "libx264",
         "-crf", "24", "-preset", "veryfast", "-pix_fmt", "yuv420p",
         "-movflags", "+faststart", str(mp4)],
        capture_output=True, text=True, check=False,
    )
    if run.returncode != 0:
        return {"mp4": None, "reason": run.stderr[-800:]}
    duration = subprocess.run(
        [ffmpeg.replace("ffmpeg", "ffprobe"), "-v", "error", "-show_entries",
         "format=duration", "-of", "default=noprint_wrappers=1:nokey=1", str(mp4)],
        capture_output=True, text=True, check=False,
    ).stdout.strip()
    return {"mp4": str(mp4.relative_to(REPO)), "duration_s": float(duration or 0)}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="trial_walkthrough.py", description="录一段真实批次的使用视频（演示，不是验收）。",
    )
    parser.add_argument("--source", type=Path, default=DEFAULT_SOURCE, help="源试用库（只读）")
    parser.add_argument("--port", type=int, default=0, help="端口（默认随机空闲端口）")
    args = parser.parse_args(argv)

    source = args.source.resolve()
    if not source.is_file():
        say(f"没有这个库：{source}")
        return 2
    facts = read_facts(source)
    dirty = {table: count for table, count in facts["dirty"].items() if count}
    if dirty:
        say(f"源库不是干净起点（{dirty}）：换一个新的副本库再录。")
        return 2
    assert facts["photos"] == facts["members"], "每张照片必须正好在一个簇里"

    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    root = WALKTHROUGH_ROOT / f"{stamp}-{source.parent.name}"
    (root / "evidence").mkdir(parents=True, exist_ok=False)
    db = root / "batch.sqlite"
    with (
        sqlite3.connect(f"{source.as_uri()}?mode=ro", uri=True, timeout=10) as source_db,
        sqlite3.connect(db) as target_db,
    ):
        source_db.backup(target_db)
    say(f"输入 {source}：{facts['photos']} 张 / {facts['clusters']} 簇"
        f"（窗口 {facts['window_s']}s，扫描于 {facts['scanned_at']}）")
    say(f"副本 {db.relative_to(REPO)}（SQLite 备份；缩略图缓存与端口都独立）")

    before = cull_report(db, root / "evidence" / "report-before.json")
    port = args.port or free_port()
    log = root / "server.log"
    proc = serve(db, port, log)
    started = time.perf_counter()
    wait_ready(port, proc, log)
    say(f"页面 http://127.0.0.1:{port}/（启动 {time.perf_counter() - started:.2f}s）")

    from playwright.sync_api import sync_playwright

    manager = sync_playwright().start()
    browser = manager.chromium.launch(channel="msedge")
    context = browser.new_context(
        viewport=VIEWPORT,
        record_video_dir=root / "video",
        record_video_size=VIEWPORT,
    )
    page = context.new_page()
    recorder = Recorder(page, root)
    code = 0
    try:
        page.goto(f"http://127.0.0.1:{port}/")
        page.locator("#wb-img-b").wait_for()
        page.wait_for_function("document.querySelector('#progress').textContent.includes('簇')")
        page.wait_for_function("document.querySelector('#wb-img-b').naturalWidth > 0")
        walk(page, recorder)
    except Exception as error:  # 录屏失败要留下原因，而不是静默退出
        code = 1
        say(f"走查中断：{type(error).__name__}: {error}")
        recorder.steps.append({"caption": "中断", "error": f"{type(error).__name__}: {error}"})
    finally:
        video = page.video
        page.close()
        context.close()
        # 视频路径必须在 manager.stop() 之前取到：停掉驱动之后事件循环就关了。
        recorded = Path(video.path()) if video is not None else None
        browser.close()
        manager.stop()
        proc.terminate()
        try:
            proc.wait(timeout=15)
        except subprocess.TimeoutExpired:  # pragma: no cover
            proc.kill()

    media: dict[str, Any] = {"webm": None}
    if recorded is not None and recorded.is_file():
        raw = root / "usage.webm"
        recorded.replace(raw)
        shutil.rmtree(raw.parent, ignore_errors=True)  # 录制的临时目录，搬完就空
        media = {"webm": str(raw.relative_to(REPO)), **convert(raw, root)}

    after = cull_report(db, root / "evidence" / "report-after.json")
    summary = {
        "recorded_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "source": facts,
        "copy": str(db.relative_to(REPO)),
        "url": f"http://127.0.0.1:{port}/",
        "viewport": VIEWPORT,
        "browser": "Microsoft Edge via Playwright",
        "media": media,
        "steps": recorder.steps,
        "report_before": before["data"],
        "report_after": after["data"],
        "note": "脚本化演示；不含人工挑片判断，也不构成 30 分钟验收证据。",
    }
    (root / "summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    lines = [
        f"# 使用走查 {stamp}",
        "",
        f"- 输入：{facts['photos']} 张 / {facts['clusters']} 簇"
        f"（窗口 {facts['window_s']}s 是展示默认值，非标定）",
        f"- 副本库：`{db.relative_to(REPO)}`；页面 `{summary['url']}`",
        f"- 视频：`{media.get('mp4') or media.get('webm')}`"
        + (f"（{media.get('duration_s', 0):.1f}s）" if media.get("mp4") else ""),
        "",
        "| 时间 | 这一步 |",
        "|---|---|",
    ]
    for step in recorder.steps:
        lines.append(f"| {step.get('at_s', '—')}s | {step.get('caption', '')} |")
    with sqlite3.connect(f"{db.as_uri()}?mode=ro", uri=True, timeout=10) as connection:
        active = connection.execute(
            "SELECT COUNT(*) FROM decision WHERE action = 'drop' AND undone_at IS NULL"
        ).fetchone()[0]
        undo_rows = connection.execute(
            "SELECT COUNT(*) FROM decision WHERE undone_at IS NOT NULL"
        ).fetchone()[0]
        views = connection.execute("SELECT COUNT(*) FROM photo_view").fetchone()[0]
        events = connection.execute("SELECT COUNT(*) FROM trial_event").fetchone()[0]
    lines += [
        "",
        "跑完的副本库里：",
        f"- 生效的已标不要：{active} 张；撤销过的决策行：{undo_rows} 条（打戳，不删行）",
        f"- 逐张已看：{views} 张；试用轨迹：{events} 条（`cull report` 的输入）",
        "",
        "视频是脚本化演示，不是人工挑片，也不能折算成「30 分钟选完」的证据。",
    ]
    (root / "walkthrough.md").write_text("\n".join(lines) + "\n", encoding="utf-8")

    say(f"视频 {media.get('mp4') or media.get('webm')}"
        + (f"（{media.get('duration_s', 0):.1f}s）" if media.get("mp4") else ""))
    say(f"运行后报告：{after['data']['review']['counts']}，"
        f"已看 {len(after['data']['review']['viewed'])} 张，"
        f"轨迹 {len(after['data']['trace']['sessions'])} 条")
    say(f"证据目录：{root}")
    return 0 if code == 0 and media.get("mp4") else code


if __name__ == "__main__":
    sys.exit(main())
