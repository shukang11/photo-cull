"""契约 1（规格 §8.2 用例 1）：同一文件夹 scan 两次，第二次不重复计算。"""

from __future__ import annotations

import hashlib
import os
import sqlite3
from collections.abc import Callable, Sequence
from pathlib import Path

from cli_harness import CullRun, json_payload
from fixtures.make_library import LibraryManifest

_CULL = Callable[[Sequence[str]], CullRun]


def test_second_scan_reuses_the_index(
    library: LibraryManifest, cull: _CULL, tmp_path: Path
) -> None:
    db = tmp_path / "cull.sqlite"
    folder = library.library_root / "scene-01"

    first = cull(["scan", str(folder), "--db", str(db), "--format", "json"])
    second = cull(["scan", str(folder), "--db", str(db), "--format", "json"])
    first_data = json_payload(first)["data"]
    second_data = json_payload(second)["data"]

    assert (first.exit_code, second.exit_code) == (0, 0)
    assert first_data["stats"] == {"candidates": 5, "hashed": 5, "unchanged": 0, "skipped": 0}
    assert second_data["stats"] == {"candidates": 5, "hashed": 0, "unchanged": 5, "skipped": 0}
    # 可断言的不变部分：同一批栅格、同一批 id、同一批内容哈希。
    assert first_data["photos"] == second_data["photos"]
    assert first_data["skipped"] == second_data["skipped"] == []


def test_second_scan_leaves_the_index_rows_untouched(
    library: LibraryManifest, cull: _CULL, tmp_path: Path
) -> None:
    db = tmp_path / "cull.sqlite"
    folder = library.library_root / "scene-01"
    cull(["scan", str(folder), "--db", str(db), "--format", "json"])
    after_first = _photo_rows(db)

    cull(["scan", str(folder), "--db", str(db), "--format", "json"])

    assert _photo_rows(db) == after_first
    assert len(after_first) == 5


def test_content_hash_is_the_actual_file_hash(
    library: LibraryManifest, cull: _CULL, tmp_path: Path
) -> None:
    db = tmp_path / "cull.sqlite"
    folder = library.library_root / "scene-01"

    payload = json_payload(cull(["scan", str(folder), "--db", str(db), "--format", "json"]))

    for photo in payload["data"]["photos"]:
        on_disk = hashlib.sha256(Path(photo["path"]).read_bytes()).hexdigest()
        assert photo["content_hash"] == on_disk
        assert Path(photo["path"]).is_absolute()


def test_a_touched_file_is_the_only_one_rehashed(
    writable_library: LibraryManifest, cull: _CULL, tmp_path: Path
) -> None:
    """把 hashed 这个计数从"硬编码的 0"里救出来：改动一个文件的 mtime，它就重新算一次。"""
    db = tmp_path / "cull.sqlite"
    folder = writable_library.library_root / "scene-02"
    cull(["scan", str(folder), "--db", str(db), "--format", "json"])

    touched = sorted(folder.glob("*.jpg"))[0]
    os.utime(touched, None)

    payload = json_payload(cull(["scan", str(folder), "--db", str(db), "--format", "json"]))

    assert payload["data"]["stats"] == {
        "candidates": 5,
        "hashed": 1,
        "unchanged": 4,
        "skipped": 0,
    }


def _photo_rows(db: Path) -> list[tuple[int, str, str]]:
    with sqlite3.connect(db) as connection:
        rows: list[tuple[int, str, str]] = connection.execute(
            "SELECT id, path, content_hash FROM photo ORDER BY id"
        ).fetchall()
    return rows
