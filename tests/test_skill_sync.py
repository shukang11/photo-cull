"""skill_sync.py 的行为契约：源库定位顺序、镜像语义、锁的可移植性。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from skill_sync import (
    LOCK_FORMAT,
    LOCK_NAME,
    SOURCE_ENV,
    discover_skills,
    lock_path,
    main,
    read_lock,
    resolve_source,
    sync,
    verify,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def write_file(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


@pytest.fixture(autouse=True)
def _no_source_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """默认清掉环境变量，免得开发机上的 CULL_SKILLS_SOURCE 混进判定。"""

    monkeypatch.delenv(SOURCE_ENV, raising=False)


@pytest.fixture
def source(tmp_path: Path) -> Path:
    """一个最小的源库：两个技能、一层引用、一层带 agent 元数据、外加噪声。"""

    root = tmp_path / "skills" / "skills"
    write_file(root / "engineering" / "alpha" / "SKILL.md", "alpha\n")
    write_file(root / "engineering" / "alpha" / "references" / "doc.md", "doc\n")
    write_file(root / "engineering" / "alpha" / "agents" / "openai.yaml", "name: alpha\n")
    write_file(root / "judgment" / "principle-beta" / "SKILL.md", "beta\n")
    write_file(root / "engineering" / "alpha" / "node_modules" / "junk.js", "junk\n")
    write_file(root / "engineering" / "alpha" / ".DS_Store", "junk\n")
    return root


@pytest.fixture
def project(tmp_path: Path) -> Path:
    """一个空仓库根，只有 .agents/skills 目录。"""

    root = tmp_path / "proj"
    (root / ".agents" / "skills").mkdir(parents=True)
    return root


def test_discover_skills_only_counts_directories_holding_skill_md(project: Path) -> None:
    write_file(project / ".agents" / "skills" / "engineering" / "alpha" / "SKILL.md", "x\n")
    nested = project / ".agents" / "skills" / "engineering" / "alpha" / "references" / "a.md"
    write_file(nested, "x\n")
    write_file(project / ".agents" / "skills" / "loose.md", "x\n")

    assert discover_skills(project / ".agents" / "skills") == ["engineering/alpha"]


def test_resolve_source_prefers_argument_over_env_and_lock(
    project: Path, source: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(SOURCE_ENV, str(project / "nowhere"))
    lock = {"source": {"path": "../also-nowhere"}}

    ref = resolve_source(project, str(source), lock)

    assert ref is not None
    assert ref.path == source.resolve()
    assert ref.origin == "--source 参数"


def test_resolve_source_falls_back_to_env_then_lock(project: Path, source: Path) -> None:
    lock = {"source": {"path": "../skills/skills"}}

    by_env = resolve_source(project, None, lock, env={SOURCE_ENV: str(source)})
    by_lock = resolve_source(project, None, lock, env={})

    assert by_env is not None
    assert by_env.path == source.resolve()
    assert by_env.origin == f"环境变量 {SOURCE_ENV}"
    assert by_lock is not None
    assert by_lock.path == (project / "../skills/skills").resolve()
    assert by_lock.origin == "锁文件里的相对路径"


def test_resolve_source_returns_none_when_every_candidate_is_missing(project: Path) -> None:
    assert resolve_source(project, None, {"source": {"path": "../gone"}}, env={}) is None


def test_sync_mirrors_every_skill_and_skips_noise(project: Path, source: Path) -> None:
    report = sync(project, str(source))

    assert discover_skills(project / ".agents" / "skills") == [
        "engineering/alpha",
        "judgment/principle-beta",
    ]
    assert not (project / ".agents" / "skills" / "engineering" / "alpha" / "node_modules").exists()
    assert not (project / ".agents" / "skills" / "engineering" / "alpha" / ".DS_Store").exists()
    assert report.lock_files == 4
    assert verify(project).ok


def test_sync_prunes_files_and_skills_that_vanished_upstream(project: Path, source: Path) -> None:
    write_file(project / ".agents" / "skills" / "productivity" / "gamma" / "SKILL.md", "old\n")
    write_file(project / ".agents" / "skills" / "engineering" / "alpha" / "gone.md", "old\n")

    report = sync(project, str(source))

    assert report.dropped_skills == ["productivity/gamma"]
    assert report.removed == ["engineering/alpha/gone.md"]
    assert not (project / ".agents" / "skills" / "productivity").exists()
    assert not (project / ".agents" / "skills" / "engineering" / "alpha" / "gone.md").exists()
    assert verify(project).ok


def test_sync_writes_a_portable_lock(project: Path, source: Path) -> None:
    sync(project, str(source))
    lock = json.loads(lock_path(project).read_text(encoding="utf-8"))

    assert lock["format"] == LOCK_FORMAT
    assert lock["source"]["path"] == "../skills/skills"
    assert not Path(lock["source"]["path"]).is_absolute()
    assert "\\" not in lock["source"]["path"]
    assert lock["source"]["env"] == SOURCE_ENV
    assert lock["skills"] == ["engineering/alpha", "judgment/principle-beta"]
    assert "node_modules" not in " ".join(lock["files"])


def test_sync_refuses_to_clear_the_tree_when_source_has_no_skills(
    project: Path, tmp_path: Path
) -> None:
    empty = tmp_path / "empty"
    empty.mkdir()

    with pytest.raises(RuntimeError, match="没有找到任何"):
        sync(project, str(empty))


def test_sync_without_any_source_is_an_error(project: Path) -> None:
    with pytest.raises(RuntimeError, match="源库未找到"):
        sync(project, None)


def test_verify_is_clean_right_after_sync(project: Path, source: Path) -> None:
    sync(project, str(source))

    report = verify(project)

    assert report.ok
    assert (report.drift, report.missing, report.extra) == ([], [], [])
    assert (report.upstream_changed, report.upstream_removed) == ([], [])


def test_verify_reports_drift_missing_and_extra(project: Path, source: Path) -> None:
    sync(project, str(source))
    base = project / ".agents" / "skills"
    write_file(base / "engineering" / "alpha" / "SKILL.md", "tampered\n")
    (base / "judgment" / "principle-beta" / "SKILL.md").unlink()
    write_file(base / "engineering" / "alpha" / "stray.md", "extra\n")

    report = verify(project)

    assert report.drift == ["engineering/alpha/SKILL.md"]
    assert report.missing == ["judgment/principle-beta/SKILL.md"]
    assert report.extra == ["engineering/alpha/stray.md"]
    assert not report.ok


def test_verify_flags_upstream_drift_without_failing(project: Path, source: Path) -> None:
    sync(project, str(source))
    write_file(source / "engineering" / "alpha" / "SKILL.md", "alpha v2\n")
    (source / "judgment" / "principle-beta" / "SKILL.md").unlink()

    report = verify(project)

    assert report.upstream_changed == ["engineering/alpha/SKILL.md"]
    assert report.upstream_removed == ["judgment/principle-beta/SKILL.md"]
    assert report.ok


def test_verify_degrades_when_source_is_unreachable(project: Path, source: Path) -> None:
    sync(project, str(source))
    lock = json.loads(lock_path(project).read_text(encoding="utf-8"))
    lock["source"]["path"] = "../moved-away"
    lock_path(project).write_text(json.dumps(lock), encoding="utf-8")

    report = verify(project, env={})

    assert report.source is None
    assert report.ok


def test_main_sync_then_verify_then_tamper(
    project: Path, source: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["--root", str(project), "--sync", "--source", str(source)]) == 0
    assert "锁已重建" in capsys.readouterr().out

    assert main(["--root", str(project), "--verify"]) == 0
    assert "[OK]" in capsys.readouterr().out

    write_file(project / ".agents" / "skills" / "engineering" / "alpha" / "SKILL.md", "drift\n")
    assert main(["--root", str(project), "--verify"]) == 1
    assert "改动（与锁不符）" in capsys.readouterr().out


def test_main_errors_with_exit_code_two(project: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["--root", str(project), "--sync"]) == 2
    assert "源库未找到" in capsys.readouterr().err


def test_committed_lock_is_portable_and_matches_disk() -> None:
    """真仓库的守卫：锁必须不写死机器路径，且与盘上内容一致。"""

    lock = read_lock(REPO_ROOT)
    recorded = lock["source"]

    assert not Path(recorded["path"]).is_absolute(), "锁里必须是相对仓库根的路径"
    assert "\\" not in recorded["path"]
    assert recorded["env"] == SOURCE_ENV
    assert not (REPO_ROOT / ".agents" / "skills" / LOCK_NAME).read_bytes().startswith(
        b"\xef\xbb\xbf"
    ), "锁必须是无 BOM 的 UTF-8"
    assert verify(REPO_ROOT).ok


def test_sync_refuses_a_mass_delete_while_the_source_is_mid_restructure(
    project: Path, source: Path
) -> None:
    """源库重构中途 `--sync` 会削掉镜像的一半 —— 2026-12-07 实测过这个形状。

    源库 `skills/` 从 59 个降到 22 个，其中 `mode/`（AGENTS.md 声明的入口）与 `judgment/`
    整个消失。一条镜像同步就能把这个仓库的入口点删掉，而 AGENTS.md 恰恰教人"漂移时用 --sync"。
    """

    for index in range(20):
        legacy = project / ".agents" / "skills" / "engineering" / f"legacy-{index}" / "SKILL.md"
        write_file(legacy, "x\n")

    with pytest.raises(RuntimeError, match="会删掉 20/20 个技能"):
        sync(project, str(source))

    assert len(discover_skills(project / ".agents" / "skills")) == 20, "拒绝之后不许动任何东西"


def test_sync_force_allows_a_mass_delete(project: Path, source: Path) -> None:
    """确认过就直接放行：保护是问一句，不是拦住。"""

    for index in range(20):
        legacy = project / ".agents" / "skills" / "engineering" / f"legacy-{index}" / "SKILL.md"
        write_file(legacy, "x\n")

    report = sync(project, str(source), force=True)

    assert len(report.dropped_skills) == 20
    assert discover_skills(project / ".agents" / "skills") == [
        "engineering/alpha",
        "judgment/principle-beta",
    ]
    assert verify(project).ok


def test_a_small_delete_still_needs_no_force(project: Path, source: Path) -> None:
    """上游真的删了一个技能是日常情形，不该被这道门拦住。"""

    sync(project, str(source))
    write_file(project / ".agents" / "skills" / "productivity" / "gamma" / "SKILL.md", "old\n")

    report = sync(project, str(source))

    assert report.dropped_skills == ["productivity/gamma"]
