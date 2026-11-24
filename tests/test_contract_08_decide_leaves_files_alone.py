"""契约 8（规格 §8.2 用例 8）：`decide` 后文件系统完全不变 —— mtime / size / path。

这是 P2「永不真删」的可观测形式：决策只落标记，不落动作。
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Sequence
from pathlib import Path

from cli_harness import CullRun, json_payload
from fixtures.make_library import LibraryManifest

_CULL = Callable[[Sequence[str]], CullRun]


def test_decide_leaves_every_file_exactly_in_place(
    library: LibraryManifest, cull: _CULL, tmp_path: Path
) -> None:
    db = tmp_path / "cull.sqlite"
    folder = library.library_root / "scene-01"
    photo_id = _first_photo_id(cull, folder, db)
    before = _snapshot(folder)

    for flag in ("--keep", "--drop"):
        run = cull(["decide", "--db", str(db), "--photo", str(photo_id), flag, "--format", "json"])
        decision = json_payload(run)["data"]["decision"]

        assert run.exit_code == 0
        assert decision["action"] == flag.removeprefix("--")
        assert _snapshot(folder) == before, f"{flag} 改动了文件系统"


def test_decide_writes_a_marker_row_and_nothing_else(
    library: LibraryManifest, cull: _CULL, tmp_path: Path
) -> None:
    db = tmp_path / "cull.sqlite"
    folder = library.library_root / "scene-02"
    photo_id = _first_photo_id(cull, folder, db)
    photos_before = _photo_rows(db)

    payload = json_payload(
        cull(["decide", "--db", str(db), "--photo", str(photo_id), "--drop", "--format", "json"])
    )

    assert payload["data"]["decision"]["photo_id"] == photo_id
    assert payload["data"]["decision"]["undone_at"] is None
    assert len(_decision_rows(db)) == 1
    assert _photo_rows(db) == photos_before


def test_deciding_on_an_unknown_photo_is_an_error(cull: _CULL, tmp_path: Path) -> None:
    db = tmp_path / "cull.sqlite"

    run = cull(["decide", "--db", str(db), "--photo", "999", "--drop", "--format", "json"])

    assert run.exit_code == 3
    assert json_payload(run)["error"]["kind"] == "state"


def test_keep_and_drop_together_is_a_usage_error(
    library: LibraryManifest, cull: _CULL, tmp_path: Path
) -> None:
    db = tmp_path / "cull.sqlite"
    folder = library.library_root / "scene-03"
    photo_id = _first_photo_id(cull, folder, db)

    run = cull(
        [
            "decide",
            "--db",
            str(db),
            "--photo",
            str(photo_id),
            "--keep",
            "--drop",
            "--format",
            "json",
        ]
    )

    assert run.exit_code == 2
    assert json_payload(run)["error"]["kind"] == "usage"


def _first_photo_id(cull: _CULL, folder: Path, db: Path) -> int:
    payload = json_payload(cull(["scan", str(folder), "--db", str(db), "--format", "json"]))
    photo_id: int = payload["data"]["photos"][0]["id"]
    return photo_id


def _snapshot(folder: Path) -> dict[str, tuple[int, int]]:
    return {
        path.relative_to(folder).as_posix(): (path.stat().st_size, path.stat().st_mtime_ns)
        for path in sorted(folder.rglob("*"))
        if path.is_file()
    }


def _photo_rows(db: Path) -> list[tuple[int, str, str]]:
    with sqlite3.connect(db) as connection:
        rows: list[tuple[int, str, str]] = connection.execute(
            "SELECT id, path, content_hash FROM photo ORDER BY id"
        ).fetchall()
    return rows


def _decision_rows(db: Path) -> list[tuple[int, int, str]]:
    with sqlite3.connect(db) as connection:
        rows: list[tuple[int, int, str]] = connection.execute(
            "SELECT id, photo_id, action FROM decision ORDER BY id"
        ).fetchall()
    return rows
