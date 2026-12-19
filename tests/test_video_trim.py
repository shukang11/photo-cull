"""v0.4 独立视频无损掐头去尾契约：零真实 ffmpeg 的编排/存储/恢复测试。"""

from __future__ import annotations

import io
import json
import sqlite3
import threading
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

import pytest
from PIL import Image

from cull import decisions, group, index, marks, quarantine, store, video
from cull.cluster import TakenAt


class FakeTrimVideoBackend:
    """离线假视频后端：可统计 trim_copy 调用并模拟失败/不可用/落盘前冲突。"""

    def __init__(
        self,
        *,
        available: bool = True,
        duration_ms: int = 12_000,
        fail_names: set[str] | None = None,
        fps: float | None = 30.0,
        hdr_format: str | None = "hlg",
        has_audio: bool | None = True,
    ) -> None:
        self.available = available
        self.duration_ms = duration_ms
        self.fps = fps
        self.hdr_format = hdr_format
        self.has_audio = has_audio
        self.fail_names = fail_names or set()
        self.trim_calls: list[tuple[str, int, int]] = []
        self.filmstrip_calls: list[tuple[str, int | None, int, int]] = []
        self.actual_start_ms: int | None = None
        self.actual_end_ms: int | None = None
        self.output_duration_ms: int | None = None
        self.on_trim: Callable[[Path], None] | None = None

    def is_available(self) -> bool:
        return self.available

    def probe(self, path: Path) -> video.VideoMeta:
        return video.VideoMeta(
            width=1920,
            height=1080,
            duration_ms=self.duration_ms,
            codec="hevc",
            device="Apple|iPhone 15 Pro|",
            taken=TakenAt(
                local=datetime(2026, 3, 3, 9, 15, 0),
                offset="+08:00",
                subsec="250000",
                subsec_known=True,
            ),
            fps=self.fps,
            hdr_format=self.hdr_format,  # type: ignore[arg-type]
            has_audio=self.has_audio,
        )

    def extract_poster(self, path: Path, size: int) -> bytes:
        return b"\xff\xd8\xff\xd9"

    def extract_filmstrip(
        self,
        path: Path,
        *,
        duration_ms: int | None,
        frames: int = 12,
        height: int = 72,
    ) -> bytes:
        if not self.available:
            raise video.VideoUnavailableError("unavailable")
        self.filmstrip_calls.append((path.name, duration_ms, frames, height))
        buf = io.BytesIO()
        Image.new("RGB", (max(1, frames) * height, height), (40, 80, 120)).save(
            buf, format="JPEG", quality=85
        )
        return buf.getvalue()

    def extract_keyframes(
        self,
        path: Path,
        *,
        duration_ms: int | None,
        max_frames: int = video.DEFAULT_MAX_KEYFRAMES,
    ) -> list[tuple[int, Image.Image]]:
        return []

    def transcode_h264(
        self,
        source: Path,
        dest: Path,
        *,
        duration_ms: int | None = None,
        on_progress: Callable[[int, int], None] | None = None,
        cancel_event: threading.Event | None = None,
    ) -> None:
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(b"fake-mp4")

    def trim_copy(
        self, source: Path, dest: Path, *, start_ms: int, end_ms: int
    ) -> video.TrimCopyResult:
        self.trim_calls.append((source.name, start_ms, end_ms))
        if not self.available:
            raise video.VideoUnavailableError("unavailable")
        if source.name in self.fail_names:
            raise video.UnreadableVideoError("trim-failed", "fake trim boom")
        if self.on_trim is not None:
            self.on_trim(source)
        dest.parent.mkdir(parents=True, exist_ok=True)
        payload = f"trimmed:{source.name}:{start_ms}:{end_ms}".encode()
        dest.write_bytes(payload)
        actual_start = start_ms if self.actual_start_ms is None else self.actual_start_ms
        actual_end = end_ms if self.actual_end_ms is None else self.actual_end_ms
        out_duration = (
            end_ms - start_ms if self.output_duration_ms is None else self.output_duration_ms
        )
        return video.TrimCopyResult(
            output_path=dest,
            duration_ms=out_duration,
            size_bytes=len(payload),
            width=1920,
            height=1080,
            codec="hevc",
            actual_start_ms=actual_start,
            actual_end_ms=actual_end,
            device="Apple|iPhone 15 Pro|",
            taken=None,
            fps=self.fps,
            hdr_format=self.hdr_format,  # type: ignore[arg-type]
            has_audio=self.has_audio,
        )


def _setup_videos(
    tmp_path: Path,
    backend: FakeTrimVideoBackend,
    *,
    names: tuple[str, ...] = ("IMG_2000.MOV",),
    add_companion: bool = True,
) -> tuple[Path, Path, dict[str, int]]:
    folder = tmp_path / "library"
    folder.mkdir(parents=True, exist_ok=True)
    for name in names:
        (folder / name).write_bytes(f"original-video-{name}".encode())
    if add_companion:
        (folder / "IMG_2000.AAE").write_bytes(b"<?xml version='1.0'?>")
    db = tmp_path / "cull.sqlite"
    report = index.scan_folder(folder, db, video_backend=backend)
    assert report.exit_code == 0
    with sqlite3.connect(db) as conn:
        rows = conn.execute(
            "SELECT id, path FROM photo WHERE media_kind = 'video' ORDER BY id"
        ).fetchall()
    ids = {Path(str(path)).name: int(pid) for pid, path in rows}
    return folder, db, ids


def test_trim_normal_manifest_and_restore_no_conflict(tmp_path: Path) -> None:
    backend = FakeTrimVideoBackend()
    folder, db, ids = _setup_videos(tmp_path, backend)
    source_id = ids["IMG_2000.MOV"]
    source_path = folder.resolve() / "IMG_2000.MOV"
    companion_path = folder.resolve() / "IMG_2000.AAE"
    original_size = source_path.stat().st_size
    group.rebuild(db)

    trim = store.upsert_video_trim(db, source_id, start_ms=2_000, end_ms=8_000)
    assert trim.estimated_saved_bytes == store.estimate_trim_saved_bytes(
        original_size, 12_000, 2_000, 8_000
    )

    preview = quarantine.preview_purge(db)
    assert len(preview.trim_candidates) == 1
    candidate = preview.trim_candidates[0]
    assert Path(candidate.derived_path).name == "IMG_2000_trim.MOV"
    assert candidate.estimated_saved_bytes == trim.estimated_saved_bytes
    assert not Path(candidate.derived_path).exists()
    assert preview.estimated_trim_saved_bytes == trim.estimated_saved_bytes
    assert preview.as_payload()["trim_candidates"]
    assert preview.as_payload()["estimated_trim_saved_bytes"] == trim.estimated_saved_bytes

    report = quarantine.apply_purge(db, video_backend=backend)
    assert report.exit_code == quarantine.OK
    assert report.moved == 1
    assert len(report.trim_applied) == 1
    applied = report.trim_applied[0]
    assert applied.photo_id == source_id
    derived = Path(applied.derived_path)
    assert derived.name == "IMG_2000_trim.MOV"
    assert derived.exists()
    assert not source_path.exists()
    assert not companion_path.exists()
    assert Path(applied.quarantine_path).exists()
    assert Path(applied.companions[0].target_path).exists()
    assert report.as_payload()["trim_applied"]

    with store.connect(db) as conn:
        q_row = conn.execute(
            "SELECT decision_id, action, derived_photo_id, original_path, quarantine_path"
            " FROM quarantine_item WHERE photo_id = ? AND restored_at IS NULL",
            (source_id,),
        ).fetchone()
        assert q_row is not None
        assert q_row[0] is None
        assert q_row[1] == "trim"
        assert int(q_row[2]) == applied.derived_photo_id
        source_row = conn.execute(
            "SELECT missing_at FROM photo WHERE id = ?", (source_id,)
        ).fetchone()
        assert source_row is not None and source_row[0] is not None
        assert conn.execute(
            "SELECT 1 FROM video_trim WHERE photo_id = ?", (source_id,)
        ).fetchone() is None
        new_row = conn.execute(
            "SELECT path, media_kind, duration_ms, metadata_extracted, missing_at"
            " FROM photo WHERE id = ?",
            (applied.derived_photo_id,),
        ).fetchone()
        assert new_row == (str(derived), "video", 6_000, 1, None)

    state = store.session_state(db)
    visible_ids = {
        photo.id for session_group in state.groups for photo in session_group.photos
    }
    assert applied.derived_photo_id in visible_ids
    assert source_id not in visible_ids
    derived_group = next(
        session_group
        for session_group in state.groups
        if applied.derived_photo_id in {photo.id for photo in session_group.photos}
    )

    manifest_path = Path(report.manifests[0])
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    entry = next(item for item in manifest["items"] if item["action"] == "trim")
    assert entry["photo_id"] == source_id
    assert entry["derived_path"] == str(derived)
    assert entry["derived_photo_id"] == applied.derived_photo_id

    restored = quarantine.restore(db, photo_id=source_id)
    assert restored.restored == 1
    assert restored.exit_code == quarantine.OK
    assert source_path.exists()
    assert companion_path.exists()
    assert derived.exists(), "restore 不能动 _trim 成片"
    with store.connect(db) as conn:
        old_missing = conn.execute(
            "SELECT missing_at FROM photo WHERE id = ?", (source_id,)
        ).fetchone()
        assert old_missing == (None,)
        assert conn.execute(
            "SELECT 1 FROM photo WHERE id = ? AND missing_at IS NULL",
            (applied.derived_photo_id,),
        ).fetchone() is not None
    restored_state = store.session_state(db)
    restored_group = next(
        session_group
        for session_group in restored_state.groups
        if source_id in {photo.id for photo in session_group.photos}
    )
    restored_group_ids = {photo.id for photo in restored_group.photos}
    assert applied.derived_photo_id in restored_group_ids
    assert restored_group.summary.id == derived_group.summary.id


def test_trim_inherits_metadata_and_shifts_embeddings(tmp_path: Path) -> None:
    backend = FakeTrimVideoBackend()
    _folder, db, ids = _setup_videos(tmp_path, backend)
    source_id = ids["IMG_2000.MOV"]

    marks.record(db, source_id, "star")
    marks.record(db, source_id, "lock")
    decisions.record(db, source_id, decisions.KEEP)
    with store.connect(db) as conn:
        source = conn.execute(
            "SELECT taken_local, taken_offset, taken_at_utc, subsec, subsec_known, device_key"
            " FROM photo WHERE id = ?",
            (source_id,),
        ).fetchone()
        assert source is not None
        conn.execute(
            "INSERT INTO photo_place (photo_id, lat, lon, place_name, source, updated_at)"
            " VALUES (?, 18.25, 109.51, '三亚', 'manual', '2026-12-01T00:00:00+00:00')",
            (source_id,),
        )
        for offset_ms in (0, 2_000, 5_000, 9_000):
            conn.execute(
                "INSERT INTO video_frame_embedding"
                " VALUES (?, ?, 'siglip2-b16-224/1', 2, ?, 'then')",
                (source_id, offset_ms, offset_ms.to_bytes(4, "big")),
            )
    store.upsert_video_trim(db, source_id, start_ms=2_000, end_ms=8_000)
    backend.actual_start_ms = 1_500
    backend.actual_end_ms = 8_500

    preview = quarantine.preview_purge(db)
    assert len(preview.trim_candidates) == 1
    assert preview.trim_candidates[0].locked is True
    assert preview.trim_candidates[0].starred is True

    report = quarantine.apply_purge(db, video_backend=backend)
    assert report.exit_code == quarantine.OK
    applied = report.trim_applied[0]
    assert applied.reused_frames == 2
    new_id = applied.derived_photo_id

    with store.connect(db) as conn:
        new_row = conn.execute(
            "SELECT taken_local, taken_offset, taken_at_utc, subsec, subsec_known, device_key,"
            " media_kind, metadata_extracted, missing_at, duration_ms, video_codec,"
            " fps, hdr_format, has_audio"
            " FROM photo WHERE id = ?",
            (new_id,),
        ).fetchone()
        assert new_row is not None
        assert new_row[:6] == tuple(source)
        assert new_row[6] == "video"
        assert new_row[7] == 1
        assert new_row[8] is None
        assert new_row[9] == 6_000
        assert new_row[10] == "hevc"
        assert new_row[11] == 30.0
        assert new_row[12] == "hlg"
        assert new_row[13] == 1

        place = conn.execute(
            "SELECT lat, lon, place_name, source, updated_at"
            " FROM photo_place WHERE photo_id = ?",
            (new_id,),
        ).fetchone()
        assert place == (18.25, 109.51, "三亚", "manual", "2026-12-01T00:00:00+00:00")

        new_marks = {
            str(row[0])
            for row in conn.execute(
                "SELECT kind FROM photo_mark WHERE photo_id = ? AND undone_at IS NULL",
                (new_id,),
            )
        }
        assert new_marks == {"star", "lock"}

        decision = conn.execute(
            "SELECT action FROM decision WHERE photo_id = ? AND undone_at IS NULL"
            " ORDER BY id DESC LIMIT 1",
            (new_id,),
        ).fetchone()
        assert decision == ("keep",)

        shifted = conn.execute(
            "SELECT offset_ms, vec FROM video_frame_embedding WHERE photo_id = ?"
            " ORDER BY offset_ms",
            (new_id,),
        ).fetchall()
        assert [int(row[0]) for row in shifted] == [500, 3_500]
        assert [bytes(row[1]) for row in shifted] == [
            (2_000).to_bytes(4, "big"),
            (5_000).to_bytes(4, "big"),
        ]
        assert conn.execute(
            "SELECT 1 FROM video_frame_embedding WHERE photo_id = ? ORDER BY offset_ms LIMIT 1",
            (source_id,),
        ).fetchone() is not None


def test_trim_zero_reused_frames_still_registers(tmp_path: Path) -> None:
    backend = FakeTrimVideoBackend()
    _folder, db, ids = _setup_videos(tmp_path, backend)
    source_id = ids["IMG_2000.MOV"]
    with store.connect(db) as conn:
        conn.execute(
            "INSERT INTO video_frame_embedding"
            " VALUES (?, 0, 'siglip2-b16-224/1', 2, ?, 'then')",
            (source_id, b"\x00\x01"),
        )
    store.upsert_video_trim(db, source_id, start_ms=2_000, end_ms=8_000)
    backend.actual_start_ms = 3_000
    backend.actual_end_ms = 7_000

    report = quarantine.apply_purge(db, video_backend=backend)
    assert report.exit_code == quarantine.OK
    assert report.trim_applied[0].reused_frames == 0
    new_id = report.trim_applied[0].derived_photo_id
    with store.connect(db) as conn:
        assert conn.execute(
            "SELECT 1 FROM photo WHERE id = ?", (new_id,)
        ).fetchone() is not None
        rows = conn.execute(
            "SELECT * FROM video_frame_embedding WHERE photo_id = ?", (new_id,)
        ).fetchall()
        assert rows == []


def test_drop_takes_priority_over_trim_for_unlocked_video(tmp_path: Path) -> None:
    backend = FakeTrimVideoBackend()
    _folder, db, ids = _setup_videos(tmp_path, backend)
    source_id = ids["IMG_2000.MOV"]
    store.upsert_video_trim(db, source_id, start_ms=2_000, end_ms=8_000)
    decisions.record(db, source_id, decisions.DROP)

    preview = quarantine.preview_purge(db)
    assert preview.trim_candidates == ()
    assert len(preview.candidates) == 1
    assert preview.candidates[0].photo_id == source_id

    report = quarantine.apply_purge(db, video_backend=backend)
    assert report.exit_code == quarantine.OK
    assert backend.trim_calls == []
    assert report.trim_applied == ()
    assert len(report.items) == 1


def test_target_conflict_shifts_to_trim_2(tmp_path: Path) -> None:
    backend = FakeTrimVideoBackend()
    folder, db, ids = _setup_videos(tmp_path, backend)
    source_id = ids["IMG_2000.MOV"]
    existing = folder.resolve() / "IMG_2000_trim.MOV"
    existing.write_bytes(b"already-here")
    store.upsert_video_trim(db, source_id, start_ms=2_000, end_ms=8_000)

    preview = quarantine.preview_purge(db)
    assert len(preview.trim_candidates) == 1
    assert Path(preview.trim_candidates[0].derived_path).name == "IMG_2000_trim_2.MOV"

    report = quarantine.apply_purge(db, video_backend=backend)
    assert report.exit_code == quarantine.OK
    derived = Path(report.trim_applied[0].derived_path)
    assert derived.name == "IMG_2000_trim_2.MOV"
    assert derived.exists()
    assert existing.read_bytes() == b"already-here"


def test_all_target_names_occupied_returns_partial(tmp_path: Path) -> None:
    backend = FakeTrimVideoBackend()
    folder, db, ids = _setup_videos(tmp_path, backend)
    source_id = ids["IMG_2000.MOV"]
    resolved = folder.resolve()
    (resolved / "IMG_2000_trim.MOV").write_bytes(b"occupied")
    for index_num in range(2, 10):
        (resolved / f"IMG_2000_trim_{index_num}.MOV").write_bytes(b"occupied")
    store.upsert_video_trim(db, source_id, start_ms=2_000, end_ms=8_000)

    preview = quarantine.preview_purge(db)
    assert preview.trim_candidates == ()
    assert [item.reason for item in preview.trim_skipped] == ["destination-exists"]

    report = quarantine.apply_purge(db, video_backend=backend)
    assert report.exit_code == quarantine.PARTIAL
    assert report.batch_id is None
    assert report.trim_applied == ()
    assert [item.reason for item in report.trim_skipped] == ["destination-exists"]
    assert backend.trim_calls == []
    assert (resolved / "IMG_2000.MOV").exists()


def test_conflict_appearing_before_move_skips_and_keeps_original(tmp_path: Path) -> None:
    backend = FakeTrimVideoBackend()
    folder, db, ids = _setup_videos(tmp_path, backend)
    source_id = ids["IMG_2000.MOV"]
    resolved = folder.resolve()
    conflict = resolved / "IMG_2000_trim.MOV"

    def create_conflict(source: Path) -> None:
        source.with_name("IMG_2000_trim.MOV").write_bytes(b"late-conflict")

    backend.on_trim = create_conflict
    store.upsert_video_trim(db, source_id, start_ms=2_000, end_ms=8_000)

    preview = quarantine.preview_purge(db)
    assert len(preview.trim_candidates) == 1

    report = quarantine.apply_purge(db, video_backend=backend)
    assert report.exit_code == quarantine.PARTIAL
    assert report.trim_applied == ()
    assert [item.reason for item in report.trim_skipped] == ["destination-exists"]
    assert (resolved / "IMG_2000.MOV").exists()
    assert conflict.read_bytes() == b"late-conflict"


def test_trim_failure_degrades_without_stopping_batch(tmp_path: Path) -> None:
    backend = FakeTrimVideoBackend(fail_names={"IMG_A.MOV"})
    folder, db, ids = _setup_videos(
        tmp_path, backend, names=("IMG_A.MOV", "IMG_B.MOV"), add_companion=False
    )
    a_id = ids["IMG_A.MOV"]
    b_id = ids["IMG_B.MOV"]
    store.upsert_video_trim(db, a_id, start_ms=1_000, end_ms=6_000)
    store.upsert_video_trim(db, b_id, start_ms=1_000, end_ms=6_000)

    preview = quarantine.preview_purge(db)
    assert len(preview.trim_candidates) == 2

    report = quarantine.apply_purge(db, video_backend=backend)
    assert report.exit_code == quarantine.PARTIAL
    assert len(report.trim_applied) == 1
    assert report.trim_applied[0].photo_id == b_id
    assert [item.reason for item in report.trim_skipped] == ["trim-failed"]
    assert report.trim_skipped[0].photo_id == a_id
    resolved = folder.resolve()
    assert (resolved / "IMG_A.MOV").exists()
    assert (resolved / "IMG_B_trim.MOV").exists()
    assert not (resolved / "IMG_B.MOV").exists()
    with store.connect(db) as conn:
        assert conn.execute(
            "SELECT 1 FROM video_trim WHERE photo_id = ?", (a_id,)
        ).fetchone() is not None
        old_a = conn.execute(
            "SELECT missing_at FROM photo WHERE id = ?", (a_id,)
        ).fetchone()
        assert old_a == (None,)


def test_video_unavailable_degrades_to_partial(tmp_path: Path) -> None:
    backend = FakeTrimVideoBackend()
    folder, db, ids = _setup_videos(tmp_path, backend)
    source_id = ids["IMG_2000.MOV"]
    store.upsert_video_trim(db, source_id, start_ms=2_000, end_ms=8_000)
    backend.available = False

    report = quarantine.apply_purge(db, video_backend=backend)
    assert report.exit_code == quarantine.PARTIAL
    assert report.trim_applied == ()
    assert [item.reason for item in report.trim_skipped] == ["video-unavailable"]
    assert backend.trim_calls == []
    assert (folder.resolve() / "IMG_2000.MOV").exists()


def test_upsert_and_clear_trim_validation(tmp_path: Path) -> None:
    backend = FakeTrimVideoBackend()
    _folder, db, ids = _setup_videos(tmp_path, backend)
    source_id = ids["IMG_2000.MOV"]

    first = store.upsert_video_trim(db, source_id, start_ms=1_000, end_ms=5_000)
    assert (first.photo_id, first.start_ms, first.end_ms) == (source_id, 1_000, 5_000)
    updated = store.upsert_video_trim(db, source_id, start_ms=2_000, end_ms=6_000)
    assert (updated.start_ms, updated.end_ms) == (2_000, 6_000)
    assert store.clear_video_trim(db, source_id) is True
    assert store.clear_video_trim(db, source_id) is False

    with pytest.raises(LookupError):
        store.upsert_video_trim(db, 999_999, start_ms=0, end_ms=1_000)
    with pytest.raises(ValueError):
        store.upsert_video_trim(db, source_id, start_ms=-1, end_ms=1_000)
    with pytest.raises(ValueError):
        store.upsert_video_trim(db, source_id, start_ms=5_000, end_ms=5_000)
    with pytest.raises(ValueError):
        store.upsert_video_trim(db, source_id, start_ms=0, end_ms=13_000)
    with pytest.raises(ValueError):
        store.upsert_video_trim(db, source_id, start_ms=0, end_ms=12_000)
    assert store.estimate_trim_saved_bytes(100, 10_000, 0, 10_000) == 0
    assert store.estimate_trim_saved_bytes(100, 10_000, 9_000, 10_000) == 90
