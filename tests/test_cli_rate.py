"""``cull rate`` 的接线：复用规格 §7.1 早已预留的动词，不新造命令。

CLI 面只做三件事：把切点 flag 交给 ``scores``、把报告打到 stdout、把
``unreadable`` 翻成退出码 ``PARTIAL``。没有任何"最优切点"结论在这里出现（M5）。
"""

from __future__ import annotations

import shutil
from collections.abc import Callable, Sequence
from pathlib import Path

from cli_harness import CullRun, json_payload
from fixtures.make_library import LibraryManifest

_CULL = Callable[[Sequence[str]], CullRun]
SCENE = "scene-01"


def _scanned(library: LibraryManifest, cull: _CULL, tmp_path: Path) -> Path:
    db = tmp_path / "cull.sqlite"
    cull(["scan", str(library.library_root / SCENE), "--db", str(db)])
    return db


def test_rate_reports_counts_and_distributions(
    library: LibraryManifest, cull: _CULL, tmp_path: Path
) -> None:
    db = _scanned(library, cull, tmp_path)

    run = cull(["rate", "--db", str(db), "--format", "json"])
    payload = json_payload(run)

    assert run.exit_code == 0
    assert payload["command"] == "rate"
    data = payload["data"]
    assert set(data) == {
        "scored_at",
        "algo",
        "cutoffs",
        "photos",
        "computed",
        "reused",
        "unreadable",
        "distribution",
    }
    assert (data["photos"], data["computed"], data["reused"], data["unreadable"]) == (5, 5, 0, 0)
    assert set(data["distribution"]) == {"sharpness", "highlight_clip", "shadow_clip"}
    assert set(data["distribution"]["sharpness"]) == {"min", "p10", "median", "p90", "max"}
    assert "progress" in run.stderr or "rate:" in run.stderr, "进度只走 stderr"


def test_a_second_rate_reuses_every_photo(
    library: LibraryManifest, cull: _CULL, tmp_path: Path
) -> None:
    db = _scanned(library, cull, tmp_path)

    payload = json_payload(cull(["rate", "--db", str(db), "--format", "json"]))
    payload = json_payload(cull(["rate", "--db", str(db), "--format", "json"]))

    assert (payload["data"]["computed"], payload["data"]["reused"]) == (0, 5)


def test_the_three_cutoff_flags_are_wired_and_disclosed(
    library: LibraryManifest, cull: _CULL, tmp_path: Path
) -> None:
    db = _scanned(library, cull, tmp_path)

    payload = json_payload(
        cull(
            [
                "rate",
                "--db",
                str(db),
                "--blur-cutoff",
                "3.5",
                "--over-clip",
                "4.0",
                "--under-clip",
                "6.0",
                "--format",
                "json",
            ]
        )
    )

    assert payload["data"]["cutoffs"] == {
        "sharpness": 3.5,
        "highlight_clip": 4.0,
        "shadow_clip": 6.0,
    }


def test_text_mode_says_the_cutoffs_are_display_defaults(
    library: LibraryManifest, cull: _CULL, tmp_path: Path
) -> None:
    db = _scanned(library, cull, tmp_path)

    run = cull(["rate", "--db", str(db)])

    assert run.exit_code == 0
    assert run.stdout.startswith("rate:")
    assert "展示默认值" in run.stdout
    assert "40.0" in run.stdout and "2.0" in run.stdout and "5.0" in run.stdout


def test_an_unreadable_photo_makes_rate_partial(
    library: LibraryManifest, cull: _CULL, tmp_path: Path
) -> None:
    # 共享图库不能被删文件：先复制一份，扫进库，再把盘上的文件删掉。
    photos = tmp_path / "photos"
    shutil.copytree(library.library_root / SCENE, photos)
    db = tmp_path / "partial.sqlite"
    cull(["scan", str(photos), "--db", str(db)])
    (photos / "IMG_0001.jpg").unlink()

    run = cull(["rate", "--db", str(db), "--format", "json"])

    assert run.exit_code == 1, "读不出 = PARTIAL，与 scan 的 skipped 同一语义"
    assert json_payload(run)["data"]["unreadable"] == 1


def test_json_stdout_stays_a_single_document(
    library: LibraryManifest, cull: _CULL, tmp_path: Path
) -> None:
    db = _scanned(library, cull, tmp_path)

    run = cull(["rate", "--db", str(db), "--format", "json"])

    assert run.exit_code == 0
    assert run.stdout.count("\n") == 1, "stdout 恰好一个 JSON 文档 + 一个换行"
    assert run.stderr != ""
