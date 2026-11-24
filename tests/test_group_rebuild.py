"""切簇落库（模块契约第四节 group.py）：整表重建，不碰 decision，每张恰好一簇。"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from cull import decisions, group, index
from fixtures.make_library import LibraryManifest


def _scanned(db: Path, folder: Path) -> None:
    index.scan_folder(folder, db)


def _group_rows(db: Path) -> list[tuple[str, int]]:
    with sqlite3.connect(db) as connection:
        rows: list[tuple[str, int]] = connection.execute(
            "SELECT g.reason, COUNT(m.photo_id) FROM photo_group g"
            " JOIN group_member m ON m.group_id = g.id"
            " GROUP BY g.id ORDER BY g.id"
        ).fetchall()
    return rows


def _member_ids(db: Path) -> list[int]:
    with sqlite3.connect(db) as connection:
        rows: list[int] = [
            row[0]
            for row in connection.execute("SELECT photo_id FROM group_member ORDER BY photo_id")
        ]
    return rows


def test_rebuild_writes_one_cluster_per_burst(
    library: LibraryManifest, tmp_path: Path
) -> None:
    db = tmp_path / "cull.sqlite"
    _scanned(db, library.library_root / "scene-01")

    report = group.rebuild(db)

    assert (report.clusters, report.photos, report.no_time) == (1, 5, 0)
    assert _group_rows(db) == [("time-window", 5)]


def test_every_photo_lands_in_exactly_one_group(
    library: LibraryManifest, tmp_path: Path
) -> None:
    db = tmp_path / "cull.sqlite"
    _scanned(db, library.library_root)

    report = group.rebuild(db)
    members = _member_ids(db)

    assert len(members) == len(set(members)) == report.photos
    assert report.photos == 23, "整库 25 个候选里 2 个坏文件被跳过"
    assert report.no_time == 1, "no-exif/plain.jpg 无时间，各自成簇"


def test_untimed_photo_is_a_cluster_with_reason_no_time(
    library: LibraryManifest, tmp_path: Path
) -> None:
    db = tmp_path / "cull.sqlite"
    _scanned(db, library.library_root / "no-exif")

    group.rebuild(db)

    assert _group_rows(db) == [("no-time", 1)]


def test_rebuild_is_idempotent(library: LibraryManifest, tmp_path: Path) -> None:
    db = tmp_path / "cull.sqlite"
    _scanned(db, library.library_root / "scene-01")

    first = group.rebuild(db)
    second = group.rebuild(db)

    assert first == second
    assert _group_rows(db) == [("time-window", 5)]


def test_rebuild_keeps_decisions_intact(library: LibraryManifest, tmp_path: Path) -> None:
    db = tmp_path / "cull.sqlite"
    _scanned(db, library.library_root / "scene-01")
    with sqlite3.connect(db) as connection:
        photo_id = connection.execute("SELECT id FROM photo ORDER BY id LIMIT 1").fetchone()[0]
    decisions.record(db, photo_id, decisions.DROP)

    group.rebuild(db)

    with sqlite3.connect(db) as connection:
        rows = connection.execute("SELECT photo_id, action, undone_at FROM decision").fetchall()
    assert rows == [(photo_id, "drop", None)]


def test_window_parameter_changes_the_clusters(library: LibraryManifest, tmp_path: Path) -> None:
    """scene-01 的 5 帧间隔 0.3s：默认窗口 1 簇，窗口 0 就该拆成 5 簇。"""
    db = tmp_path / "cull.sqlite"
    _scanned(db, library.library_root / "scene-01")

    split = group.rebuild(db, window_s=0)

    assert (split.clusters, split.photos) == (5, 5)
