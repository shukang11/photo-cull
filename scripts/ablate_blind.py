"""把 worktree 的产出剥成盲 diff：去掉分支名、SHA、备注、路径里的条件标签。

    uv run python scripts/ablate_blind.py t1 /tmp/ablate /tmp/ablate/blind-t1

为什么必须剥：评判官一旦看见 `t1-a-r1` 就会猜到 A 是"完整指令"那一臂，评分就不再是盲的。
所以路径统一改成 `<repo>/`，`index abc..def` 行整行删掉，提交说明一律不进 diff。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import random
import re
import subprocess
import sys
from pathlib import Path

_INDEX_LINE = re.compile(r"^index [0-9a-f]+\.\.[0-9a-f]+.*$", re.MULTILINE)
_BINARY = re.compile(r"^Binary files .* differ$", re.MULTILINE)


def _git(root: Path, *argv: str) -> str:
    return subprocess.run(
        ["git", *argv], cwd=root, capture_output=True, text=True, check=False
    ).stdout


def _untracked(root: Path) -> str:
    out = _git(root, "status", "--porcelain", "--untracked-files=all")
    chunks: list[str] = []
    for line in out.splitlines():
        if not line.startswith("?? "):
            continue
        path = line[3:].strip()
        if any(path == e or path.startswith(f"{e}/") for e in ("AGENTS.md", ".agents")):
            continue
        full = root / path
        if not full.is_file():
            continue
        try:
            body = full.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            body = "<binary>"
        chunks.append(f"--- /dev/null\n+++ b/{path}\n")
        chunks.append("".join(f"+{ln}\n" for ln in body.splitlines()))
    return "".join(chunks)


# 消融的**自变量**本身不进盲 diff：否则评判官一眼就从 AGENTS.md 的增删看出这是哪一臂。
_EXCLUDED = ("AGENTS.md", ".agents")


def blind_diff(root: Path) -> str:
    tracked = _git(root, "diff", "HEAD", "--", ".", *[f":(exclude){p}" for p in _EXCLUDED])
    text = tracked + _untracked(root)
    text = _INDEX_LINE.sub("", text)
    text = _BINARY.sub("", text)
    # 条件标签只出现在路径与临时目录名里，统一折叠
    text = re.sub(r"\S*/ablate/t\d-[abc]-r\d\S*", "<repo>", text)
    # 候选自己在注释里提到 AGENTS.md 会泄露"这一臂拿到了哪些指令"，抹成中性说法
    text = text.replace("AGENTS.md", "仓库说明")
    text = text.replace(str(root), "<repo>")
    return text.strip() + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="ablate_blind.py")
    parser.add_argument("task", choices=["t1", "t2"])
    parser.add_argument("root", type=Path)
    parser.add_argument("out", type=Path)
    parser.add_argument("--seed", type=int, default=20261207)
    args = parser.parse_args(argv)

    arms = sorted(p for p in args.root.glob(f"{args.task}-*") if p.is_dir())
    if not arms:
        print("没有找到任何臂", file=sys.stderr)
        return 2

    args.out.mkdir(parents=True, exist_ok=True)
    rng = random.Random(args.seed)
    order = arms[:]
    rng.shuffle(order)

    key: dict[str, dict[str, str]] = {}
    for arm in order:
        token = f"cand-{hashlib.sha256(f'{args.seed}:{arm.name}'.encode()).hexdigest()[:6]}"
        (args.out / f"{token}.patch").write_text(blind_diff(arm), encoding="utf-8")
        key[token] = {"arm": arm.name, "path": str(arm)}

    (args.out / "key.json").write_text(json.dumps(key, indent=2), encoding="utf-8")
    print(json.dumps({"out": str(args.out), "candidates": len(key)}, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
