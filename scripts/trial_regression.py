"""大批次试用回归：SQLite 备份 → 浏览器端到端场景 → 前后 ``cull report``。

一条命令跑完一整轮，每一步都留下可复跑的证据（M6）：

1. **核对输入**：源库必须干净（没有标记、复核、轨迹），并记录照片/簇数；
2. **备份到新目录**：``data/trial-isolated/regression/<时间戳>-<批次>/batch.sqlite``，
   由 SQLite 在线备份 API 生成，不覆盖任何已有目录；
3. **运行前报告**：``cull report --format json`` 落到 ``evidence/report-before.json``；
4. **浏览器回归**：``uv run --with playwright pytest tests/test_trial_browser.py``，
   独立端口 + 独立缩略图缓存 + 独立副本库；
5. **运行后报告**：同一条命令落到 ``evidence/report-after.json``；
6. **核对源库**：跑完再读一次源库，标记/轨迹计数必须仍是 0，且照片文件 stat 未变。

用法::

    uv run python scripts/trial_regression.py
    uv run python scripts/trial_regression.py --source data/trial-isolated/pilot/trial.sqlite

源库只读打开；照片只读；不推送、不移动、不删除任何文件。
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parents[1]
DEFAULT_SOURCE = REPO / "data" / "trial-isolated" / "larger" / "trial.sqlite"
REGISTER = REPO / "data" / "trial-isolated" / "regression"
DIRTY_TABLES = (
    "decision",
    "photo_mark",
    "group_review",
    "photo_view",
    "trial_event",
    "group_feedback",
    "mark_batch",
)
UV = "uv"


def say(line: str) -> None:
    print(line, flush=True)


def read_facts(path: Path) -> dict[str, Any]:
    """只读地数一遍：张数、簇数、以及任何会改变判断的历史状态。"""
    with sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True, timeout=10) as db:
        facts: dict[str, Any] = {
            "db": str(path),
            "photos": int(db.execute("SELECT COUNT(*) FROM photo").fetchone()[0]),
            "members": int(db.execute("SELECT COUNT(*) FROM group_member").fetchone()[0]),
            "clusters": int(db.execute("SELECT COUNT(*) FROM photo_group").fetchone()[0]),
        }
        run = db.execute(
            "SELECT folder, photos, scanned_at FROM scan_run ORDER BY id DESC"
        ).fetchone()
        group = db.execute(
            "SELECT window_s, grouped_at FROM group_run ORDER BY id DESC"
        ).fetchone()
        facts["scan_folder"] = None if run is None else str(run[0])
        facts["scan_photos"] = None if run is None else int(run[1])
        facts["scanned_at"] = None if run is None else str(run[2])
        facts["window_s"] = None if group is None else int(group[0])
        facts["grouped_at"] = None if group is None else str(group[1])
        facts["dirty"] = {
            table: int(db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
            for table in DIRTY_TABLES
        }
    return facts


def photo_stats(path: Path) -> dict[str, tuple[int, int]]:
    with sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True, timeout=10) as db:
        rows = db.execute("SELECT path FROM photo").fetchall()
    stats: dict[str, tuple[int, int]] = {}
    for (raw,) in rows:
        stat = Path(str(raw)).stat()
        stats[str(raw)] = (stat.st_mtime_ns, stat.st_size)
    return stats


def copy_database(source: Path, target: Path) -> None:
    """SQLite 在线备份；目标目录必须是新的（``exist_ok=False`` 由调用方保证）。"""
    with (
        sqlite3.connect(f"{source.as_uri()}?mode=ro", uri=True, timeout=10) as source_db,
        sqlite3.connect(target) as target_db,
    ):
        source_db.backup(target_db)


def cull_report(db: Path, target: Path) -> dict[str, Any]:
    """跑**文档里那条命令**并把 stdout 原样存下来：stdout 只有一个 JSON 文档。"""
    started = time.perf_counter()
    run = subprocess.run(
        [UV, "run", "cull", "report", "--db", str(db), "--format", "json"],
        cwd=REPO,
        capture_output=True,
        text=True,
        check=False,
    )
    elapsed_ms = round((time.perf_counter() - started) * 1000, 1)
    target.write_text(run.stdout, encoding="utf-8")
    if run.returncode != 0:
        raise RuntimeError(f"cull report 失败（exit={run.returncode}）：{run.stderr[-2000:]}")
    payload: dict[str, Any] = json.loads(run.stdout)
    return {"elapsed_ms": elapsed_ms, "data": payload["data"]}


def run_browser(db: Path, run_dir: Path, port: int) -> dict[str, Any]:
    log = run_dir / "evidence" / "pytest.log"
    env = {
        **os.environ,
        "CULL_TRIAL_DB": str(db),
        "CULL_TRIAL_RUN_DIR": str(run_dir),
    }
    if port:
        env["CULL_TRIAL_PORT"] = str(port)
    started = time.perf_counter()
    with log.open("w", encoding="utf-8") as handle:
        handle.write("$ uv run --with playwright pytest tests/test_trial_browser.py -q\n")
        handle.flush()
        code = subprocess.run(
            [UV, "run", "--with", "playwright", "pytest", "tests/test_trial_browser.py", "-q"],
            cwd=REPO,
            env=env,
            stdout=handle,
            stderr=subprocess.STDOUT,
            check=False,
        ).returncode
    return {
        "exit_code": code,
        "elapsed_s": round(time.perf_counter() - started, 1),
        "log": str(log.relative_to(REPO)),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="trial_regression.py",
        description="大批次试用回归：备份库 → 浏览器端到端场景 → 前后 cull report。",
    )
    parser.add_argument("--source", type=Path, default=DEFAULT_SOURCE, help="源试用库（只读）")
    parser.add_argument("--port", type=int, default=0, help="审查服务端口（默认随机空闲端口）")
    parser.add_argument("--label", default=None, help="运行目录后缀，默认取库所在目录名")
    args = parser.parse_args(argv)

    source = args.source.resolve()
    if not source.is_file():
        say(f"没有这个库：{source}")
        say("样本不在盘上时只验证了其它部分；不要用合成批次冒充真实批次证据。")
        return 2

    facts = read_facts(source)
    if facts["photos"] != facts["members"]:
        say(f"源库不自洽：{facts['photos']} 张照片 / {facts['members']} 条簇成员")
        return 2
    dirty = {table: count for table, count in facts["dirty"].items() if count}
    if dirty:
        say(f"源库不是干净起点（{dirty}）：换一个新的试用库，别在脏库上跑回归。")
        return 2

    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    label = args.label or source.parent.name
    run_dir = REGISTER / f"{stamp}-{label}"
    (run_dir / "evidence").mkdir(parents=True, exist_ok=False)
    db = run_dir / "batch.sqlite"
    copy_database(source, db)

    copy_facts = read_facts(db)
    if (copy_facts["photos"], copy_facts["clusters"]) != (facts["photos"], facts["clusters"]):
        say(f"备份与源库不一致：{copy_facts} vs {facts}")
        return 3

    say(f"输入 {source}：{facts['photos']} 张 / {facts['clusters']} 簇"
        f"（窗口 {facts['window_s']}s，扫描于 {facts['scanned_at']}）")
    say(f"副本 {db.relative_to(REPO)}（SQLite 备份，源库只读）")

    photos_before = photo_stats(source)
    before = cull_report(db, run_dir / "evidence" / "report-before.json")
    say(f"运行前报告：{before['data']['review']['counts']}，簇 {before['data']['clusters']}，"
        f"轨迹 {len(before['data']['trace']['sessions'])} 条（{before['elapsed_ms']}ms）")

    browser = run_browser(db, run_dir, args.port)
    say(f"浏览器回归：exit={browser['exit_code']}，{browser['elapsed_s']}s，日志 {browser['log']}")

    after = cull_report(db, run_dir / "evidence" / "report-after.json")
    counts = after["data"]["review"]["counts"]
    say(f"运行后报告：已过 {counts['done']}/{counts['total']} 簇，"
        f"已看 {len(after['data']['review']['viewed'])} 张，"
        f"轨迹 {len(after['data']['trace']['sessions'])} 条")

    source_after = read_facts(source)
    photos_after = photo_stats(source)
    source_untouched = source_after["dirty"] == facts["dirty"]
    photos_untouched = photos_before == photos_after

    manifest_path = run_dir / "evidence" / "manifest.json"
    manifest = (
        json.loads(manifest_path.read_text(encoding="utf-8"))
        if manifest_path.is_file() else {}
    )
    summary = {
        "run_dir": str(run_dir.relative_to(REPO)),
        "source": facts,
        "browser": browser,
        "report_before": before["data"],
        "report_after": after["data"],
        "browser_manifest": manifest,
        "source_untouched": source_untouched,
        "photos_untouched": photos_untouched,
        "photos_watched": len(photos_before),
    }
    (run_dir / "summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )

    say(f"源库未被改动：{source_untouched}（标记/轨迹仍为 {source_after['dirty']}），"
        f"{len(photos_before)} 个照片文件 stat 未变：{photos_untouched}")
    say(f"证据目录：{run_dir}")
    ok = browser["exit_code"] == 0 and source_untouched and photos_untouched
    say("trial regression OK" if ok else "trial regression FAILED")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
