"""统计"面向智能体的文本到底被打开过几次"—— 用真实会话记录，不靠感觉。

    uv run python scripts/agent_text_usage.py                 # 默认扫本机本项目会话
    uv run python scripts/agent_text_usage.py --sessions DIR  # 指定别的会话目录
    uv run python scripts/agent_text_usage.py --docs-only     # 只列文档，不列代码

结论的读法（很重要，别读成"没打开的文档就该删"）：

- `AGENTS.md` 的"打开次数"永远偏低，因为它是**注入**的 —— 它每次会话都进系统提示词，
  根本不需要被 read。所以它单独报 `injected_bytes`。
- notes / skills 是**按需**的：打开次数为 0 说明这 14 次会话里没有任何一次任务需要它，
  不等于它没价值；但如果一个类别长期 0 次，它收的租就是仓库体积与误导风险，不是 token。

这条命令是 M6 的落点：一次审计结论必须能被下一个人重跑出来。
"""

from __future__ import annotations

import argparse
import collections
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SESSIONS_ROOT = Path.home() / ".pi" / "agent" / "sessions"

_READISH = {"read", "cat", "head", "tail", "view"}
_SHELL_PATH = re.compile(r"([\w./@\-]+\.(?:md|py|json|toml|ya?ml|ts|js|html|css))")


def _iter_sessions(directory: Path) -> list[Path]:
    return sorted(directory.glob("*.jsonl"))


def _paths_in_bash(command: str) -> list[str]:
    return _SHELL_PATH.findall(command)


def scan(sessions: list[Path]) -> tuple[collections.Counter[str], list[dict[str, object]]]:
    """返回（每个路径被 read 的次数，每份会话的元信息）。"""

    opened: collections.Counter[str] = collections.Counter()
    meta: list[dict[str, object]] = []

    for path in sessions:
        seen: set[str] = set()
        injected = 0
        skills_listed = 0
        calls = 0
        for line in path.open(encoding="utf-8", errors="replace"):
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if rec.get("type") != "message":
                continue
            msg = rec["message"]
            if msg.get("role") == "system" and isinstance(msg.get("sections"), dict):
                secs = msg["sections"]
                injected = len(str(secs.get("project_context") or "").encode())
                skills_listed = str(secs.get("skills") or "").count("<name>")
                continue
            for block in msg.get("content") or []:
                if not isinstance(block, dict) or block.get("type") != "toolCall":
                    continue
                calls += 1
                name = block.get("name") or ""
                args = block.get("arguments") or {}
                found: list[str] = []
                target = args.get("path") or args.get("file_path") or ""
                if name in _READISH and target:
                    found.append(str(target))
                if name == "bash":
                    found.extend(_paths_in_bash(str(args.get("command") or "")))
                for raw in found:
                    seen.add(_normalize(raw))
        for rel in seen:
            opened[rel] += 1
        meta.append(
            {
                "session": path.name,
                "injected_bytes": injected,
                "skills_listed": skills_listed,
                "tool_calls": calls,
                "distinct_paths": len(seen),
            }
        )
    return opened, meta


def _normalize(raw: str) -> str:
    p = raw.strip().strip("\"'`")
    for prefix in (str(ROOT) + "/", "./"):
        if p.startswith(prefix):
            p = p[len(prefix) :]
    return p


def _corpus(include_code: bool) -> list[Path]:
    patterns = ["AGENTS.md", "README*.md", ".agents/notes/**/*.md", ".agents/skills/**/*.md"]
    if include_code:
        patterns += ["src/**/*.py", "tests/**/*.py", "scripts/**/*.py", "pyproject.toml"]
    files: list[Path] = []
    for pat in patterns:
        files.extend(sorted(ROOT.glob(pat)))
    return files


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="agent_text_usage.py")
    parser.add_argument("--sessions", help="会话记录目录（默认按当前仓库目录名推断）")
    parser.add_argument("--docs-only", action="store_true", help="只统计文档，不统计代码")
    parser.add_argument("--top", type=int, default=0, help="只打印前 N 条（0 = 全部）")
    args = parser.parse_args(argv)

    if args.sessions:
        directory = Path(args.sessions)
    else:
        slug = f"--{ROOT.as_posix().lstrip('/').replace('/', '-')}--"
        directory = SESSIONS_ROOT / slug

    sessions = _iter_sessions(directory)
    if not sessions:
        print(f"[ERROR] 没有找到会话记录：{directory}", file=sys.stderr)
        return 2

    opened, meta = scan(sessions)
    files = _corpus(not args.docs_only)

    rows = [(str(p.relative_to(ROOT)), p.stat().st_size, opened.get(str(p.relative_to(ROOT)), 0))
            for p in files]
    rows.sort(key=lambda r: (-r[2], -r[1]))
    if args.top:
        rows = rows[: args.top]

    print(f"sessions: {len(sessions)}   distinct paths of corpus: {len(rows)}\n")
    print(f"{'opens':>5} {'bytes':>7}  path")
    for rel, size, count in rows:
        print(f"{count:5d} {size:7d}  {rel}")

    never = [r for r in rows if r[2] == 0]
    print(f"\n从未被打开：{len(never)} / {len(rows)}")
    print(f"它们合计 {sum(r[1] for r in never)} 字节")

    print("\n每份会话：")
    print(f"{'injected_B':>10} {'skills':>6} {'calls':>6} {'paths':>6}  session")
    for m in meta:
        print(
            f"{m['injected_bytes']:10d} {m['skills_listed']:6d} {m['tool_calls']:6d}"
            f" {m['distinct_paths']:6d}  {m['session'][:60]}"
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
