"""增量重扫与磁盘缺失感知：移走/恢复照片时保持历史标记不丢、活跃视图不留裂图。"""

from __future__ import annotations

import os
import sqlite3
from collections.abc import Callable, Sequence
from pathlib import Path

import pytest

from cli_harness import CullRun, json_payload
from cull import decisions, group, group_review, index, marks, scores, signals, store, video
from fixtures.make_library import LibraryManifest
from test_video import FakeVideoBackend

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


def _video_meta(*, fps: float | None, hdr: str | None, audio: bool | None) -> video.VideoMeta:
    return video.VideoMeta(
        width=1920,
        height=1080,
        duration_ms=12_500,
        codec="hevc",
        device="Apple|iPhone 15 Pro|",
        taken=None,
        fps=fps,
        hdr_format=hdr,  # type: ignore[arg-type]
        has_audio=audio,
    )


def test_old_library_video_tech_backfill_only_fills_nulls_and_is_idempotent(
    tmp_path: Path,
) -> None:
    folder = tmp_path / "videos"
    folder.mkdir()
    clip = folder / "clip.mov"
    clip.write_bytes(b"video-bytes")

    db = tmp_path / "cull.sqlite"
    legacy_backend = FakeVideoBackend(
        meta_by_name={"clip.mov": _video_meta(fps=None, hdr=None, audio=None)}
    )
    first = index.scan_folder(folder, db, video_backend=legacy_backend)
    assert first.exit_code == 0
    video_id = first.photos[0].id

    # 构造老库状态：已有 fps 非空（不能被覆盖），hdr/audio 缺失
    with sqlite3.connect(db) as conn:
        conn.execute(
            "UPDATE photo SET fps = 24.0, hdr_format = NULL, has_audio = NULL,"
            " indexed_at = 'legacy-indexed-at', content_hash = 'legacy-hash'"
            " WHERE id = ?",
            (video_id,),
        )
        conn.execute(
            "INSERT INTO score (photo_id, signal, value, algo, computed_at)"
            " VALUES (?, 'sharpness', 123.5, 'legacy-algo', 'legacy-time')",
            (video_id,),
        )
        conn.execute(
            "INSERT INTO photo_hash (photo_id, phash, algo, computed_at)"
            " VALUES (?, ?, 'phash', 'legacy-time')",
            (video_id, b"legacy-phash"),
        )
        conn.execute(
            "INSERT INTO embedding (photo_id, kind, dim, vec, computed_at)"
            " VALUES (?, 'siglip2-b16-224/1', 2, ?, 'legacy-time')",
            (video_id, b"legacy-embedding"),
        )
        conn.execute(
            "INSERT INTO video_frame_embedding (photo_id, offset_ms, kind, dim, vec, computed_at)"
            " VALUES (?, 0, 'siglip2-b16-224/1', 2, ?, 'legacy-time')",
            (video_id, b"legacy-frame-vector"),
        )
    thumb_cache = tmp_path / "thumbs" / "legacy.jpg"
    thumb_cache.parent.mkdir(parents=True)
    thumb_cache.write_bytes(b"legacy-thumbnail")
    thumb_before = (thumb_cache.stat().st_mtime_ns, thumb_cache.read_bytes())

    backend = FakeVideoBackend(
        meta_by_name={"clip.mov": _video_meta(fps=29.97, hdr="hlg", audio=True)}
    )
    second = index.scan_folder(folder, db, video_backend=backend)
    assert second.exit_code == 0
    assert second.stats.hashed == 0
    assert second.stats.unchanged == 1
    assert backend.probe_calls == ["clip.mov"]

    with sqlite3.connect(db) as conn:
        row = conn.execute(
            "SELECT fps, hdr_format, has_audio, indexed_at, content_hash, duration_ms"
            " FROM photo WHERE id = ?",
            (video_id,),
        ).fetchone()
        assert row == (24.0, "hlg", 1, "legacy-indexed-at", "legacy-hash", 12_500), (
            "只补 NULL 列：已有 fps 必须保留，其它既有列不得被改写"
        )
        assert conn.execute(
            "SELECT value, algo, computed_at FROM score WHERE photo_id = ?",
            (video_id,),
        ).fetchone() == (123.5, "legacy-algo", "legacy-time")
        assert conn.execute(
            "SELECT phash, algo, computed_at FROM photo_hash WHERE photo_id = ?",
            (video_id,),
        ).fetchone() == (b"legacy-phash", "phash", "legacy-time")
        assert conn.execute(
            "SELECT vec FROM embedding WHERE photo_id = ?", (video_id,)
        ).fetchone() == (b"legacy-embedding",)
        assert conn.execute(
            "SELECT vec FROM video_frame_embedding WHERE photo_id = ?", (video_id,)
        ).fetchone() == (b"legacy-frame-vector",)
    assert (thumb_cache.stat().st_mtime_ns, thumb_cache.read_bytes()) == thumb_before

    # 字段已齐全后再次扫描：不调用 probe，保持幂等
    backend.probe_calls.clear()
    third = index.scan_folder(folder, db, video_backend=backend)
    assert third.exit_code == 0
    assert third.stats.unchanged == 1
    assert backend.probe_calls == []
    with sqlite3.connect(db) as conn:
        assert conn.execute(
            "SELECT fps, hdr_format, has_audio FROM photo WHERE id = ?", (video_id,)
        ).fetchone() == (24.0, "hlg", 1)


def test_video_tech_backfill_probe_failure_is_silent_and_keeps_nulls(tmp_path: Path) -> None:
    folder = tmp_path / "videos"
    folder.mkdir()
    (folder / "broken.mov").write_bytes(b"video-bytes")
    db = tmp_path / "cull.sqlite"

    unavailable = FakeVideoBackend(available=False)
    first = index.scan_folder(folder, db, video_backend=unavailable)
    assert first.exit_code == 0
    video_id = first.photos[0].id
    with sqlite3.connect(db) as conn:
        conn.execute(
            "UPDATE photo SET duration_ms = 12_500 WHERE id = ?", (video_id,)
        )

    corrupt = FakeVideoBackend(corrupt_names={"broken.mov"})
    second = index.scan_folder(folder, db, video_backend=corrupt)
    assert second.exit_code == 0
    assert second.skipped == ()
    assert corrupt.probe_calls == ["broken.mov"]
    with sqlite3.connect(db) as conn:
        assert conn.execute(
            "SELECT fps, hdr_format, has_audio FROM photo WHERE id = ?", (video_id,)
        ).fetchone() == (None, None, None)
        assert conn.execute("SELECT COUNT(*) FROM scan_skip").fetchone() == (0,)
