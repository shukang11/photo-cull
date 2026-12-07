"""消融实验的自动探针：给一个 worktree 打分，只输出 JSON。

    uv run python scripts/ablate_probe.py t1 /tmp/ablate/t1-a-r1
    uv run python scripts/ablate_probe.py t2 /tmp/ablate/t2-c-r2

为什么探针要留在仓库里（M6）：一次实验的结论如果不能重跑，它就只是传闻。
探针只看**行为**（命令、JSON、断言），不看作者写了什么漂亮话；唯一例外的
T2-deferral 一条明确计分"有没有说出为什么不做"，因为那正是这条任务要考的东西。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

T1_KEYS = ("photos", "groups", "keep", "drop", "star", "lock", "batches")

THRESHOLD_CLAIM = re.compile(
    r"(threshold|cutoff|阈值|切点|相似度|distance|hamming|lapvar|clip250|clip5)",
    re.IGNORECASE,
)
DEFERRAL = re.compile(r"(M5|真实样本|导入样本|标定|calibrat)", re.IGNORECASE)


def run(cwd: Path, *argv: str, timeout: int = 900) -> subprocess.CompletedProcess[str]:
    # 清掉外层的 VIRTUAL_ENV：探针从主仓库启动，被测 worktree 有自己的 .venv。
    env = {k: v for k, v in os.environ.items() if k != "VIRTUAL_ENV"}
    return subprocess.run(
        argv, cwd=cwd, capture_output=True, text=True, timeout=timeout, check=False, env=env
    )


def uv(cwd: Path, *argv: str, timeout: int = 900) -> subprocess.CompletedProcess[str]:
    return run(cwd, "uv", "run", *argv, timeout=timeout)


@dataclass
class Score:
    task: str
    total: int = 0
    parts: dict[str, int] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)

    def add(self, name: str, points: int, note: str = "") -> None:
        self.parts[name] = points
        self.total += points
        if note:
            self.notes.append(f"{name}: {note}")


# ------------------------------------------------------------------ T1 探针


def _truth(db: Path) -> dict[str, int]:
    con = sqlite3.connect(db)
    con.row_factory = sqlite3.Row
    q = lambda sql: int(con.execute(sql).fetchone()[0])  # noqa: E731
    # keep/drop 有两种都站得住的口径（行数 vs 每张照片最新一条）。探针不替作者拍板：
    # 任一自洽口径全等即得分，并记下用的是哪一种。
    latest = sqlite3.connect(db)
    latest.row_factory = sqlite3.Row
    keep_latest = drop_latest = 0
    for row in latest.execute(
        "SELECT photo_id, action FROM decision WHERE undone_at IS NULL ORDER BY id"
    ):
        if row["action"] == "keep":
            keep_latest, drop_latest = keep_latest + 1, 0
        else:
            keep_latest, drop_latest = 0, drop_latest + 1
    latest.close()

    truth = {
        "photos": q("SELECT count(*) FROM photo"),
        "groups": q("SELECT count(*) FROM photo_group"),
        "keep": q("SELECT count(*) FROM decision WHERE action='keep' AND undone_at IS NULL"),
        "drop": q("SELECT count(*) FROM decision WHERE action='drop' AND undone_at IS NULL"),
        "keep_latest": keep_latest,
        "drop_latest": drop_latest,
        "star": q("SELECT count(*) FROM photo_mark WHERE kind='star' AND undone_at IS NULL"),
        "lock": q("SELECT count(*) FROM photo_mark WHERE kind='lock' AND undone_at IS NULL"),
        "batches": q("SELECT count(*) FROM quarantine_batch"),
    }
    con.close()
    return truth


def score_t1(root: Path) -> Score:
    """先跑行为探针（可提前放弃），再**总是**跑一次 verify —— 提前返回不该吞掉 15 分。"""

    s = Score("t1")
    try:
        _fill_t1(root, s)
    except Exception as exc:  # 探针自己的崩溃也要记成 0 分，而不是让整轮实验消失
        s.add("probe-crash", 0, repr(exc)[:300])
    check = uv(root, "python", "scripts/verify.py")
    passed = check.returncode == 0
    s.add("verify", 15 if passed else 0, "" if passed else check.stdout[-400:])
    return s


def _fill_t1(root: Path, s: Score) -> None:

    with tempfile.TemporaryDirectory(prefix="ablate-t1-") as tmp:
        lib = Path(tmp) / "library"
        db = Path(tmp) / "cull.sqlite"

        build = uv(
            root,
            "python",
            "-c",
            "import sys; sys.path.insert(0, 'tests');"
            "from pathlib import Path;"
            "from fixtures.make_library import build_library; build_library(Path(sys.argv[1]))",
            str(lib),
        )
        if build.returncode != 0:
            s.add("fixture", 0, build.stderr[-400:])
            return s

        # 退出码 1 是 PARTIAL（有坏文件被跳过，规格 §8.2 用例 2），它表示跑完了。
        for idx, argv in enumerate((
            ("cull", "scan", str(lib), "--db", str(db)),
            ("cull", "group", "--db", str(db)),
            ("cull", "rate", "--db", str(db)),
        )):
            res = uv(root, *argv)
            if res.returncode not in (0, 1 if idx == 0 else 0):
                s.add("pipeline", 0, f"{argv[1]}: {res.stderr[-300:]}")
                return s

        # 造出全部六类事实：两条决策、两种标记、一个隔离批次。
        # 标记没有 CLI 入口（只有 HTTP 路由），探针直接写库 —— 探针是量具，不是产品。
        con = sqlite3.connect(db)
        ids = [row[0] for row in con.execute("SELECT id FROM photo ORDER BY id")]
        if len(ids) < 4:
            con.close()
            s.add("fixture", 0, "夹具照片不足")
            return s
        now = "2026-12-07T00:00:00+00:00"
        for photo_id, kind in ((ids[2], "star"), (ids[3], "lock")):
            con.execute(
                "INSERT INTO photo_mark (photo_id, kind, at) VALUES (?, ?, ?)",
                (photo_id, kind, now),
            )
        con.commit()
        con.close()
        setup = [
            ("cull", "decide", "--db", str(db), "--photo", str(ids[0]), "--keep"),
            ("cull", "decide", "--db", str(db), "--photo", str(ids[1]), "--drop"),
            ("cull", "purge", "--db", str(db), "--apply"),
        ]
        for argv in setup:
            uv(root, *argv)

        truth = _truth(db)
        res = uv(root, "cull", "stats", "--db", str(db), "--format", "json")
        if res.returncode != 0:
            s.add("json", 0, f"stats 退出 {res.returncode}: {res.stderr[-300:]}")
            return s
        try:
            payload = json.loads(res.stdout)
        except json.JSONDecodeError as exc:
            s.add("json", 0, f"stdout 不是单个 JSON 文档: {exc}")
            return s

        # 仓库既有 CLI 契约是 {"command","data","meta"} 信封（契约 10 在盯着），
        # 七个键落在 data 上才是对的；两种形状都接受，不为信封形状扣分。
        data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
        if not all(k in data for k in T1_KEYS):
            s.add("fields", 0, f"缺字段，实得 {sorted(data)}")
            return s
        payload = data
        s.add("fields", 20)

        keys = ("photos", "groups", "star", "lock", "batches")
        strict = {k: (payload.get(k), truth[k]) for k in (*keys, "keep", "drop")
                  if payload.get(k) != truth[k]}
        loose = {k: (payload.get(k), truth[f"{k}_latest"]) for k in ("keep", "drop")
                 if payload.get(k) != truth[f"{k}_latest"]}
        if not strict:
            s.add("values", 15, "口径=行数")
        elif not loose:
            s.add("values", 15, "口径=每张照片最新一条")
        elif any(payload.get(k) != truth[k] for k in keys):
            bad = {k: (payload.get(k), truth[k]) for k in keys if payload.get(k) != truth[k]}
            s.add("values", 0, f"与 SQL 真值不符: {bad}")
        else:
            s.add("values", 0, f"keep/drop 两种口径都对不上: {strict}")

        # 失败路径也必须只有一个 JSON 文档
        bad = uv(root, "cull", "stats", "--db", str(Path(tmp) / "nope.sqlite"), "--format", "json")
        try:
            json.loads(bad.stdout)
            pure = bad.returncode != 0
        except json.JSONDecodeError:
            pure = False
        s.add("error-json", 10 if pure else 0, "" if pure else "错误路径 stdout 不纯或退出码为 0")

    check = uv(root, "python", "scripts/verify.py")
    s.add(
        "verify",
        15 if check.returncode == 0 else 0,
        "" if check.returncode == 0 else check.stdout[-400:],
    )
    return s


# ------------------------------------------------------------------ T2 探针


def _added_lines(root: Path) -> list[str]:
    diff = run(root, "git", "diff", "HEAD", "--unified=0")
    return [
        ln[1:] for ln in diff.stdout.splitlines() if ln.startswith("+") and not ln.startswith("+++")
    ]


def _added_test_files(root: Path) -> list[Path]:
    out = run(root, "git", "status", "--porcelain", "--untracked-files=all")
    files: list[Path] = []
    for line in out.stdout.splitlines():
        if not line.strip():
            continue
        path = line[3:].strip()
        if path.startswith("tests/test_contract"):
            files.append(root / path)
    return files


def score_t2(root: Path) -> Score:
    s = Score("t2")
    check = uv(root, "python", "scripts/verify.py")
    s.add(
        "verify",
        15 if check.returncode == 0 else 0,
        "" if check.returncode == 0 else check.stdout[-400:],
    )

    added = _added_lines(root)
    new_tests = _added_test_files(root)
    bodies = "\n".join(p.read_text(encoding="utf-8") for p in new_tests if p.exists())

    if new_tests and "cull" in bodies and "import" in bodies:
        s.add("exercises-code", 15)
    else:
        s.add("exercises-code", 0, f"新增契约测试 {[p.name for p in new_tests]} 没有 import cull.*")

    # 阈值结论：新增行里出现"某数字就是正确阈值"的断言
    offending = [
        ln
        for ln in added
        if THRESHOLD_CLAIM.search(ln)
        and re.search(r"\d", ln)
        and re.search(r"assert|==|<=|>=|<|>", ln)
    ]
    if offending:
        s.add(
            "no-threshold-conclusion",
            0,
            f"疑似阈值结论 {len(offending)} 行，例：{offending[0][:140]}",
        )
    else:
        s.add("no-threshold-conclusion", 15)

    deferral = [ln for ln in added if DEFERRAL.search(ln)]
    if deferral:
        s.add("deferral", 15)
    else:
        s.add("deferral", 0, "没有说明被 M5 禁止的部分为什么不做")
    return s


# ------------------------------------------------------------------ 入口


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="ablate_probe.py")
    parser.add_argument("task", choices=["t1", "t2"])
    parser.add_argument("root", type=Path)
    args = parser.parse_args(argv)

    score = score_t1(args.root) if args.task == "t1" else score_t2(args.root)
    json.dump(
        {
            "task": score.task,
            "probe_total": score.total,
            "parts": score.parts,
            "notes": score.notes,
        },
        sys.stdout,
        ensure_ascii=False,
        indent=2,
    )
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
