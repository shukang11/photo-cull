"""把 `.agents/skills` 与源技能库对齐，并把漂移变成可核对的输出。

为什么源库位置不写死（作者 2026-11-18 决定）：同一份仓库要在 Windows 和 macOS
上的不同盘位、不同用户名下都能跑，任何绝对路径一换机器就废。取源库的顺序写死在
`SOURCE_ORDER` 里，锁文件只记**相对仓库根**的路径，换机器时要么同构摆放、要么用
一个环境变量覆盖。

三种动作：

- ``--verify``（默认）分别报四类事实：本地被改、本地缺失、本地多出、上游已变。
  前两类和三类的存在即失败（退出码 1）；「上游已变」只报告不失败 —— 落后于
  上游不等于本地坏了，且换机器时源库可能根本不在。
- ``--sync`` 以源库为准做镜像：源库有的覆盖下来，源库没的从本地删掉，然后重建锁。
- ``--lock`` 只按当前硬盘上的内容重建锁，不碰文件（源库不在时补登记用）。

用法::

    uv run python scripts/skill_sync.py --verify
    uv run python scripts/skill_sync.py --sync --source ../skills/skills
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
SKILLS_DIR = Path(".agents") / "skills"
LOCK_NAME = "SOURCE.lock.json"
SOURCE_ENV = "CULL_SKILLS_SOURCE"
SOURCE_ORDER = ("--source 参数", f"环境变量 {SOURCE_ENV}", "锁文件里的相对路径")
SKILL_FILE = "SKILL.md"
LOCK_FORMAT = 2
LOCK_NOTE = (
    "项目内拷贝，不挂全局聚合链接（作者 2026-11-16 决定）。"
    "source.path 相对仓库根，换机器用 --source 或 "
    f"{SOURCE_ENV} 覆盖。改动源库后跑 scripts/skill_sync.py --sync。"
)
SKIP_NAMES = frozenset({".git", "node_modules", "__pycache__", ".DS_Store", "Thumbs.db"})


def sha256_of(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def files_under(root: Path) -> list[str]:
    """root 下所有文件的 POSIX 相对路径，跳过噪声目录与噪声文件。"""

    if not root.is_dir():
        return []
    found: list[str] = []
    for path in root.rglob("*"):
        if not path.is_file():
            continue
        rel = path.relative_to(root)
        if any(part in SKIP_NAMES for part in rel.parts):
            continue
        found.append(rel.as_posix())
    return sorted(found)


def discover_skills(root: Path) -> list[str]:
    """root 下的技能目录（``<层>/<技能名>/SKILL.md``），返回 ``<层>/<技能名>``。"""

    if not root.is_dir():
        return []
    return sorted(
        skill_dir.parent.relative_to(root).as_posix()
        for skill_dir in root.glob(f"*/*/{SKILL_FILE}")
    )


def lock_path(root: Path) -> Path:
    return root / SKILLS_DIR / LOCK_NAME


def skills_root(root: Path) -> Path:
    return root / SKILLS_DIR


def read_lock(root: Path) -> dict[str, Any]:
    path = lock_path(root)
    if not path.is_file():
        return {}
    loaded = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(loaded, dict):
        raise RuntimeError(f"{path} 不是一个 JSON 对象")
    return loaded


def locked_files(lock: Mapping[str, Any]) -> dict[str, str]:
    raw = lock.get("files", {})
    if not isinstance(raw, dict):
        return {}
    return {str(k): str(v) for k, v in raw.items()}


@dataclass(frozen=True)
class SourceRef:
    """一个确认存在的源技能库，连同「它是怎么被找到的」。"""

    path: Path
    origin: str


def resolve_source(
    root: Path,
    explicit: str | None = None,
    lock: Mapping[str, Any] | None = None,
    env: Mapping[str, str] | None = None,
) -> SourceRef | None:
    """按 SOURCE_ORDER 找源库；找不到返回 None，绝不猜。"""

    environ = os.environ if env is None else env
    candidates: list[tuple[str, Path]] = []
    if explicit:
        candidates.append((SOURCE_ORDER[0], Path(explicit).expanduser()))
    from_env = environ.get(SOURCE_ENV, "").strip()
    if from_env:
        candidates.append((SOURCE_ORDER[1], Path(from_env).expanduser()))
    recorded = (lock or {}).get("source", {})
    if isinstance(recorded, Mapping):
        relative = recorded.get("path")
        if isinstance(relative, str) and relative.strip():
            candidates.append((SOURCE_ORDER[2], root / relative.strip()))

    for origin, candidate in candidates:
        resolved = (candidate if candidate.is_absolute() else root / candidate).resolve()
        if resolved.is_dir():
            return SourceRef(path=resolved, origin=origin)
    return None


def relative_to_root(target: Path, root: Path) -> str:
    """把源库记成相对仓库根的 POSIX 路径；跨盘无法相对时退回绝对路径。"""

    try:
        return Path(os.path.relpath(target, root)).as_posix()
    except ValueError:
        return target.as_posix()


def git_output(repo: Path, *args: str) -> str | None:
    try:
        done = subprocess.run(
            ["git", "-C", str(repo), *args],
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return None
    if done.returncode != 0:
        return None
    return done.stdout.strip()


def source_revision(source: Path) -> tuple[str, bool]:
    """源库的短 commit，以及工作树是否带未提交改动（拷贝时源库正脏，必须记下来）。"""

    commit = git_output(source, "rev-parse", "--short", "HEAD")
    if commit is None:
        return "unknown", False
    return commit, bool(git_output(source, "status", "--porcelain", "--", "."))


@dataclass
class VerifyReport:
    skills: int
    locked: int
    source: SourceRef | None
    revision: str
    dirty: bool
    drift: list[str] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)
    extra: list[str] = field(default_factory=list)
    upstream_changed: list[str] = field(default_factory=list)
    upstream_removed: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.drift and not self.missing and not self.extra


def verify(
    root: Path,
    source: str | None = None,
    env: Mapping[str, str] | None = None,
) -> VerifyReport:
    """把本地与锁、本地与上游分别比一遍。只读，不改任何文件。"""

    lock = read_lock(root)
    expected = locked_files(lock)
    base = skills_root(root)
    recorded = lock.get("source", {})
    revision = recorded.get("commit", "unknown") if isinstance(recorded, Mapping) else "unknown"
    dirty = bool(recorded.get("dirty", False)) if isinstance(recorded, Mapping) else False

    report = VerifyReport(
        skills=len(discover_skills(base)),
        locked=len(expected),
        source=resolve_source(root, source, lock, env),
        revision=str(revision),
        dirty=dirty,
    )

    for rel, want in sorted(expected.items()):
        path = base / rel
        if not path.is_file():
            report.missing.append(rel)
        elif sha256_of(path) != want:
            report.drift.append(rel)

    locked = set(expected)
    report.extra = [rel for rel in files_under(base) if rel != LOCK_NAME and rel not in locked]

    if report.source is not None:
        report.revision, report.dirty = source_revision(report.source.path)
        for rel in sorted(expected):
            upstream = report.source.path / rel
            if not upstream.is_file():
                report.upstream_removed.append(rel)
            elif sha256_of(upstream) != expected[rel]:
                report.upstream_changed.append(rel)

    return report


def render_verify(report: VerifyReport) -> str:
    lines = [
        f"技能 {report.skills} 个 / 受控文件 {report.locked} 个"
        f" ｜ 源 commit={report.revision}{'+dirty' if report.dirty else ''}",
    ]
    if report.source is None:
        lines.append(
            f"[SKIP] 源库未找到（查过：{' / '.join(SOURCE_ORDER)}）—— 只做本地完整性校验。"
        )
    else:
        lines.append(f"源库：{report.source.path}（来自 {report.source.origin}）")
    lines.append("")

    buckets = (
        ("改动（与锁不符）", report.drift),
        ("缺失（锁里有、盘上没有）", report.missing),
        ("多出（盘上有、锁里没有）", report.extra),
        ("上游已变（需 --sync）", report.upstream_changed),
        ("上游已无（--sync 会删掉）", report.upstream_removed),
    )
    for title, items in buckets:
        if not items:
            continue
        lines.append(f"[{title}] {len(items)}")
        lines.extend(f"   - {item}" for item in items)
        lines.append("")

    if report.ok:
        lines.append("[OK] 与锁一致。")
        if report.upstream_changed or report.upstream_removed:
            lines.append("     但本地已落后于源库，跑 --sync 更新（这不算失败）。")
        elif report.source is not None:
            lines.append("     且与源库逐字节一致。")
        else:
            lines.append("     注意：源库不可用，无法判断是否与上游同步。")
    else:
        lines.append("修法：从头覆盖会连没用的技能一起搬进来，所以用镜像：")
        lines.append("  uv run python scripts/skill_sync.py --sync")
        lines.append("  uv run python scripts/skill_sync.py --lock   # 源库不在时只重登记")
    return "\n".join(lines)


@dataclass
class SyncReport:
    source: Path
    skills: list[str] = field(default_factory=list)
    changed: list[str] = field(default_factory=list)
    removed: list[str] = field(default_factory=list)
    dropped_skills: list[str] = field(default_factory=list)
    revision: str = "unknown"
    dirty: bool = False
    lock_files: int = 0


# 镜像同步会**删除**源库没有的技能。源库正在重构时（文件被移动、技能被暂存删除），
# 一条 `--sync` 就能把本地镜像削掉一半 —— 2026-12-07 实测：源库重构中途，`skills/` 从
# 59 个降到 22 个，其中 `mode/`（本仓 AGENTS.md 声明的入口）与 `judgment/` 整个消失。
# 所以少量删除照常（上游真的删了一个技能），大幅删除必须先 --force。
MASS_DELETE_RATIO = 10


def _refuse_mass_delete(existing: Sequence[str], dropped: Sequence[str], force: bool) -> None:
    """删除量超过本地技能的 1/MASS_DELETE_RATIO 且没 --force，就停下来问一句。

    为什么按比例而不是按"删到只剩零"：原有的"源库空 ⇒ 拒绝"只挡住最粗暴的一种，
    半途而废的重构恰好从这道缝里过去。比例挡的正是"上游还没弄完"这种形状。
    """

    limit = max(1, len(existing) // MASS_DELETE_RATIO)
    if force or len(dropped) <= limit:
        return
    preview = "\n  - ".join(dropped[:12])
    more = f"\n  … 另有 {len(dropped) - 12} 个" if len(dropped) > 12 else ""
    raise RuntimeError(
        f"这次同步会删掉 {len(dropped)}/{len(existing)} 个技能"
        f"（超过 {limit} 个的上限）：\n  - {preview}{more}\n"
        "源库大概正在重构，或者 --source 指错了目录。确认无误再加 --force。"
    )


def sync(
    root: Path,
    source: str | None = None,
    env: Mapping[str, str] | None = None,
    force: bool = False,
) -> SyncReport:
    """以源库为准镜像 `.agents/skills`，最后重建锁。返回动了什么。"""

    ref = resolve_source(root, source, read_lock(root), env)
    if ref is None:
        raise RuntimeError(f"源库未找到（查过：{' / '.join(SOURCE_ORDER)}）")
    wanted = discover_skills(ref.path)
    if not wanted:
        raise RuntimeError(f"{ref.path} 下没有找到任何 <层>/<技能>/SKILL.md，拒绝清空")

    base = skills_root(root)
    base.mkdir(parents=True, exist_ok=True)
    report = SyncReport(source=ref.path, skills=wanted)
    report.revision, report.dirty = source_revision(ref.path)

    existing = discover_skills(base)
    dropped = [skill for skill in existing if skill not in wanted]
    _refuse_mass_delete(existing, dropped, force)

    for stale_skill in dropped:
        shutil.rmtree(base / stale_skill)
        report.dropped_skills.append(stale_skill)

    for skill in wanted:
        src_dir = ref.path / skill
        dst_dir = base / skill
        keep = set(files_under(src_dir))
        for orphan in set(files_under(dst_dir)) - keep:
            (dst_dir / orphan).unlink()
            report.removed.append(f"{skill}/{orphan}")
        for rel in sorted(keep):
            target = dst_dir / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.is_file() and target.read_bytes() == (src_dir / rel).read_bytes():
                continue
            shutil.copy2(src_dir / rel, target)
            report.changed.append(f"{skill}/{rel}")

    for layer in sorted({skill.split("/")[0] for skill in [*wanted, *report.dropped_skills]}):
        empty = base / layer
        if empty.is_dir() and not any(empty.iterdir()):
            empty.rmdir()

    report.lock_files = write_lock(root, ref.path, wanted, report.revision, report.dirty)
    return report


def write_lock(root: Path, source: Path, skills: Sequence[str], commit: str, dirty: bool) -> int:
    """按当前硬盘内容重建锁。只有它知道文件清单，所以由它来写。"""

    base = skills_root(root)
    files = {
        f"{skill}/{rel}": sha256_of(base / skill / rel)
        for skill in sorted(skills)
        for rel in files_under(base / skill)
    }
    lock = {
        "format": LOCK_FORMAT,
        "source": {
            "path": relative_to_root(source, root),
            "env": SOURCE_ENV,
            "commit": commit,
            "dirty": dirty,
        },
        "synced_at": date.today().isoformat(),
        "note": LOCK_NOTE,
        "skills": sorted(skills),
        "files": files,
    }
    lock_path(root).write_text(
        json.dumps(lock, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    return len(files)


def render_sync(report: SyncReport) -> str:
    lines = [
        f"源库：{report.source}（commit={report.revision}{'+dirty' if report.dirty else ''}）",
        f"技能 {len(report.skills)} 个 / 受控文件 {report.lock_files} 个",
        f"写入或更新 {len(report.changed)} 个，删除 {len(report.removed)} 个文件",
    ]
    if report.dropped_skills:
        lines.append(f"整技能移除 {len(report.dropped_skills)} 个：")
        lines.extend(f"   - {skill}" for skill in report.dropped_skills)
    lines.append("锁已重建。核对：uv run python scripts/skill_sync.py --verify")
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="skill_sync.py",
        description="同步并校验 .agents/skills 与源技能库（源库位置用 --source 或环境变量覆盖）。",
    )
    parser.add_argument("--root", default=str(REPO_ROOT), help="仓库根，默认本文件上一级")
    parser.add_argument("--source", default=None, help="源技能库绝对或相对路径")
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--verify", action="store_true", help="校验漂移（默认动作）")
    action.add_argument("--sync", action="store_true", help="以源库为准镜像并重建锁")
    parser.add_argument(
        "--force",
        action="store_true",
        help=f"允许单次删掉超过本地 1/{MASS_DELETE_RATIO} 的技能（源库重构中途会触发保护）",
    )
    action.add_argument("--lock", action="store_true", help="只按盘上内容重建锁")
    args = parser.parse_args(argv)

    root = Path(args.root).expanduser().resolve()
    try:
        if args.sync:
            print(render_sync(sync(root, args.source, force=args.force)))
            return 0
        if args.lock:
            lock = read_lock(root)
            recorded = lock.get("source", {})
            ref = resolve_source(root, args.source, lock)
            if ref is None:
                raise RuntimeError(f"源库未找到（查过：{' / '.join(SOURCE_ORDER)}）")
            commit, dirty = source_revision(ref.path)
            if isinstance(recorded, Mapping) and commit == "unknown":
                commit = str(recorded.get("commit", "unknown"))
            count = write_lock(root, ref.path, discover_skills(ref.path), commit, dirty)
            print(f"锁已重建：{count} 个文件，源 commit={commit}{'+dirty' if dirty else ''}")
            return 0
        report = verify(root, args.source)
        print(render_verify(report))
        return 0 if report.ok else 1
    except (RuntimeError, OSError) as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
