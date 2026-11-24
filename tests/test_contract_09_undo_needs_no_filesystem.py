"""契约 9（规格 §8.2 用例 9）：`decide --undo` 生效，且不需要文件系统配合。"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Sequence
from pathlib import Path

from cli_harness import CullRun, json_payload
from fixtures.make_library import LibraryManifest

_CULL = Callable[[Sequence[str]], CullRun]


def test_undo_still_works_after_the_photo_is_gone(
    writable_library: LibraryManifest, cull: _CULL, tmp_path: Path
) -> None:
    """最强的形式：照片文件从盘上消失，撤销照样成立 —— 决策活在库里，不活在文件上。"""
    db = tmp_path / "cull.sqlite"
    photo = writable_library.by_group("scene-01")[0]
    folder = writable_library.library_root / "scene-01"
    decision_id = _decide(cull, folder, db, photo.path, "--drop")

    photo.path.unlink()

    run = cull(["decide", "--db", str(db), "--undo", str(decision_id), "--format", "json"])
    payload = json_payload(run)

    assert run.exit_code == 0
    assert payload["data"]["decision"]["id"] == decision_id
    assert payload["data"]["decision"]["undone_at"] is not None


def test_undo_is_recorded_in_the_database(
    writable_library: LibraryManifest, cull: _CULL, tmp_path: Path
) -> None:
    db = tmp_path / "cull.sqlite"
    folder = writable_library.library_root / "scene-02"
    decision_id = _decide(cull, folder, db, None, "--keep")
    assert _decision_row(db, decision_id)[4] is None, "撤销之前必须还是有效的"

    cull(["decide", "--db", str(db), "--undo", str(decision_id), "--format", "json"])

    assert _decision_row(db, decision_id)[4] is not None
    assert len(_decision_rows(db)) == 1, "撤销不是新增一条决策，而是给原决策打戳"


def test_undoing_twice_is_an_error_not_a_silent_success(
    writable_library: LibraryManifest, cull: _CULL, tmp_path: Path
) -> None:
    db = tmp_path / "cull.sqlite"
    folder = writable_library.library_root / "scene-03"
    decision_id = _decide(cull, folder, db, None, "--drop")
    cull(["decide", "--db", str(db), "--undo", str(decision_id), "--format", "json"])

    run = cull(["decide", "--db", str(db), "--undo", str(decision_id), "--format", "json"])

    assert run.exit_code == 3
    assert json_payload(run)["error"]["kind"] == "state"


def test_undoing_an_unknown_decision_is_an_error(cull: _CULL, tmp_path: Path) -> None:
    run = cull(
        ["decide", "--db", str(tmp_path / "cull.sqlite"), "--undo", "42", "--format", "json"]
    )

    assert run.exit_code == 3
    assert json_payload(run)["error"]["kind"] == "state"


def _decide(
    cull: _CULL,
    folder: Path,
    db: Path,
    photo_path: Path | None,
    flag: str,
) -> int:
    scan = json_payload(cull(["scan", str(folder), "--db", str(db), "--format", "json"]))
    photos = scan["data"]["photos"]
    photo_id = _id_of(photos, photo_path) if photo_path else photos[0]["id"]
    run = cull(["decide", "--db", str(db), "--photo", str(photo_id), flag, "--format", "json"])
    decision_id: int = json_payload(run)["data"]["decision"]["id"]
    return decision_id


def _id_of(photos: list[dict[str, object]], photo_path: Path) -> int:
    target = photo_path.resolve()
    for photo in photos:
        if Path(str(photo["path"])) == target:
            return int(str(photo["id"]))
    msg = f"没有找到 {target}"
    raise AssertionError(msg)


def _decision_row(db: Path, decision_id: int) -> tuple[int, int, str, str, str | None]:
    with sqlite3.connect(db) as connection:
        row: tuple[int, int, str, str, str | None] = connection.execute(
            "SELECT id, photo_id, action, at, undone_at FROM decision WHERE id = ?",
            (decision_id,),
        ).fetchone()
    return row


def _decision_rows(db: Path) -> list[tuple[int, int, str, str, str | None]]:
    with sqlite3.connect(db) as connection:
        rows: list[tuple[int, int, str, str, str | None]] = connection.execute(
            "SELECT id, photo_id, action, at, undone_at FROM decision ORDER BY id"
        ).fetchall()
    return rows
