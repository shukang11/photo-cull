"""增量重扫与磁盘缺失感知：移走/恢复照片时保持历史标记不丢、活跃视图不留裂图。"""

from __future__ import annotations

import os
import sqlite3
from collections.abc import Callable, Sequence
from pathlib import Path

import pytest

from cli_harness import CullRun, json_payload
from cull import decisions, group, group_review, marks, scores, signals, store
from fixtures.make_library import LibraryManifest

_CULL = Callable[[Sequence[str]], CullRun]


def test_rescan_marks_disappeared_files_missing_without_deleting_history(
    writable_library: LibraryManifest, cull: _CULL, tmp_path: Path
) -> None:
    db = tmp_path / "cull.sqlite"
    folder = writable_library.library_root / "scene-01"
    cull(["scan", str(folder), "--db", str(db), "--format", "json"])
    group.rebuild(db)

    photos = sorted(folder.glob("*.jpg"))
    assert len(photos) == 5
    removed = photos[-1]
    state_before = store.session_state(db)
    removed_path = str(removed.resolve())
    removed_id = next(p.id for p in state_before.groups[0].photos if p.path == removed_path)
    decisions.record(db, removed_id, decisions.DROP)
    marks.record(db, removed_id, "star")
    group_review.record_view(db, removed_id)

    removed.unlink()

    rescan = cull(["scan", str(folder), "--db", str(db), "--format", "json"])
    payload = json_payload(rescan)
    assert rescan.exit_code == 0
    assert payload["data"]["stats"] == {
        "candidates": 4,
        "hashed": 0,
        "unchanged": 4,
        "skipped": 0,
    }
    assert payload["data"]["missing"] == [str(removed.resolve())]

    # P2：photo 行与所有历史记录必须完整保留，不得物理删行
    with sqlite3.connect(db) as connection:
        row = connection.execute(
            "SELECT missing_at FROM photo WHERE id = ?", (removed_id,)
        ).fetchone()
        assert row is not None and row[0] is not None
        assert connection.execute(
            "SELECT action FROM decision WHERE photo_id = ? AND undone_at IS NULL",
            (removed_id,),
        ).fetchone() == ("drop",)
        assert connection.execute(
            "SELECT kind FROM photo_mark WHERE photo_id = ? AND undone_at IS NULL",
            (removed_id,),
        ).fetchone() == ("star",)
        assert connection.execute(
            "SELECT 1 FROM photo_view WHERE photo_id = ?", (removed_id,)
        ).fetchone() == (1,)

    # 未重切簇时，session_state 也不得展示已离盘的裂图或将其列入待删清单
    after_scan = store.session_state(db)
    assert after_scan.total == 4
    assert after_scan.decided == 0
    assert after_scan.dropped == ()
    assert [p.id for p in after_scan.groups[0].photos] == [
        p.id for p in state_before.groups[0].photos if p.id != removed_id
    ]
    assert after_scan.scan is not None
    assert after_scan.scan.missing == 1

    # 重切簇与评分只针对在盘活跃照片，不因已离盘照片报 unreadable
    rebuilt = group.rebuild(db)
    assert (rebuilt.clusters, rebuilt.photos) == (1, 4)
    rate_report = scores.run(db, cutoffs=signals.Cutoffs())
    assert (rate_report.photos, rate_report.unreadable) == (4, 0)


def test_restoring_a_missing_file_clears_missing_at_and_restores_history(
    writable_library: LibraryManifest, cull: _CULL, tmp_path: Path
) -> None:
    db = tmp_path / "cull.sqlite"
    folder = writable_library.library_root / "scene-01"
    cull(["scan", str(folder), "--db", str(db), "--format", "json"])
    group.rebuild(db)

    target = sorted(folder.glob("*.jpg"))[0]
    backup = tmp_path / "backup.jpg"
    raw = target.read_bytes()
    stat_before = target.stat()
    photo_id = store.session_state(db).groups[0].photos[0].id
    decisions.record(db, photo_id, decisions.DROP)

    backup.write_bytes(raw)
    target.unlink()
    cull(["scan", str(folder), "--db", str(db), "--format", "json"])
    assert store.session_state(db).total == 4

    # 放回原位且还原 mtime，重扫应复用哈希并恢复活跃状态
    target.write_bytes(backup.read_bytes())
    os.utime(target, ns=(stat_before.st_atime_ns, stat_before.st_mtime_ns))

    rescan = json_payload(cull(["scan", str(folder), "--db", str(db), "--format", "json"]))
    assert rescan["data"]["missing"] == []
    assert rescan["data"]["stats"]["unchanged"] == 5

    group.rebuild(db)
    restored = store.session_state(db)
    assert restored.total == 5
    assert restored.decided == 1
    assert [d.photo_id for d in restored.dropped] == [photo_id]
    assert restored.scan is not None and restored.scan.missing == 0


def test_scanning_a_subfolder_does_not_mark_sibling_folders_missing(
    library: LibraryManifest, cull: _CULL, tmp_path: Path
) -> None:
    db = tmp_path / "cull.sqlite"
    cull(["scan", str(library.library_root), "--db", str(db), "--format", "json"])
    with sqlite3.connect(db) as connection:
        total_before = connection.execute(
            "SELECT COUNT(*) FROM photo WHERE missing_at IS NULL"
        ).fetchone()[0]

    sub = json_payload(
        cull(["scan", str(library.library_root / "scene-01"), "--db", str(db), "--format", "json"])
    )

    assert sub["data"]["missing"] == []
    with sqlite3.connect(db) as connection:
        total_after = connection.execute(
            "SELECT COUNT(*) FROM photo WHERE missing_at IS NULL"
        ).fetchone()[0]
    assert total_after == total_before


@pytest.mark.skipif(os.name == "nt", reason="POSIX chmod 000")
def test_unreadable_subdirectory_does_not_mark_its_photos_missing(
    writable_library: LibraryManifest, cull: _CULL, tmp_path: Path
) -> None:
    if os.geteuid() == 0:
        pytest.skip("root 可读 chmod 000 目录")
    db = tmp_path / "cull.sqlite"
    root = writable_library.library_root
    locked = root / "scene-01"
    cull(["scan", str(root), "--db", str(db), "--format", "json"])

    locked.chmod(0o000)
    try:
        rescan = cull(["scan", str(root), "--db", str(db), "--format", "json"])
        payload = json_payload(rescan)
        assert rescan.exit_code == 1
        assert payload["data"]["missing"] == []
    finally:
        locked.chmod(0o755)


def test_removing_part_of_a_reviewed_group_keeps_it_done_while_adding_photo_makes_it_stale(
    writable_library: LibraryManifest, cull: _CULL, tmp_path: Path
) -> None:
    db = tmp_path / "cull.sqlite"
    folder = writable_library.library_root / "scene-01"
    cull(["scan", str(folder), "--db", str(db), "--format", "json"])
    group.rebuild(db)
    group_review.mark(db, 1, "done")

    photos = sorted(folder.glob("*.jpg"))
    # 即使删掉最早那张（原本的 anchor），剩余成员仍在同一簇且无新图，仍保持 done
    anchor_file = photos[0]
    backup = tmp_path / "anchor.jpg"
    stat_before = anchor_file.stat()
    backup.write_bytes(anchor_file.read_bytes())
    anchor_file.unlink()

    cull(["scan", str(folder), "--db", str(db), "--format", "json"])
    group.rebuild(db)
    after_remove = store.session_state(db).review
    assert after_remove is not None
    assert after_remove.statuses == {1: "done"}
    assert after_remove.stale == ()

    # 把那张图放回原处并重扫重切：成员集合重新出现“新增”，旧 done 失效需要复核
    anchor_file.write_bytes(backup.read_bytes())
    os.utime(anchor_file, ns=(stat_before.st_atime_ns, stat_before.st_mtime_ns))
    # 模拟真实追加：换一张新图文件名（原 anchor 已记在快照里，我们追加一张第 6 张图）
    extra = folder / "frame-extra.jpg"
    extra.write_bytes(backup.read_bytes())
    cull(["scan", str(folder), "--db", str(db), "--format", "json"])
    group.rebuild(db)
    after_add = store.session_state(db).review
    assert after_add is not None
    assert after_add.statuses == {}
    assert after_add.stale == (1,)


def test_scan_ignores_cull_trash_directory(
    writable_library: LibraryManifest, cull: _CULL, tmp_path: Path
) -> None:
    db = tmp_path / "cull.sqlite"
    root = writable_library.library_root
    trash = root / "_cull_trash" / "batch-1"
    trash.mkdir(parents=True)
    sample = next((root / "scene-01").glob("*.jpg"))
    (trash / "ignored.jpg").write_bytes(sample.read_bytes())
    (trash / "ignored.mov").write_bytes(b"not-counted")

    result = json_payload(cull(["scan", str(root), "--db", str(db), "--format", "json"]))

    assert result["data"]["stats"]["candidates"] == 25
    assert result["data"]["stats"]["hashed"] == 23
    assert result["data"]["excluded"] == {"videos": 0, "png": 0, "raw": 0, "sidecars": 0}
    assert result["data"]["missing"] == []
