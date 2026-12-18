"""v0.3 语义检索、动态关键帧计划、float16 编解码与无权重优雅降级单测（零真权重/ffmpeg）。"""

from __future__ import annotations

import io
import threading
from collections.abc import Callable, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest
from PIL import Image

from cull import index, semantic, store, video
from cull.cluster import TakenAt

_FAKE_JPEG = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xd9"


def _solid_image(rgb: tuple[int, int, int], size: tuple[int, int] = (32, 32)) -> Image.Image:
    return Image.new("RGB", size, rgb)


def _write_jpeg(path: Path, rgb: tuple[int, int, int]) -> None:
    buf = io.BytesIO()
    _solid_image(rgb).save(buf, format="JPEG", quality=95)
    path.write_bytes(buf.getvalue())


class FakeVideoBackend:
    """离线假视频后端：支持 probe 与按帧自定义 RGB 颜色的 extract_keyframes。"""

    def __init__(
        self,
        *,
        available: bool = True,
        durations_by_name: dict[str, int] | None = None,
        frames_by_name: dict[str, list[tuple[int, tuple[int, int, int]]]] | None = None,
    ) -> None:
        self.available = available
        self.durations_by_name = durations_by_name or {}
        self.frames_by_name = frames_by_name or {}
        self.keyframe_calls: list[tuple[str, int | None, int]] = []
        self.filmstrip_calls: list[tuple[str, int | None, int, int]] = []

    def is_available(self) -> bool:
        return self.available

    def probe(self, path: Path) -> video.VideoMeta:
        if not self.available:
            raise video.VideoUnavailableError("unavailable")
        duration = self.durations_by_name.get(path.name, 10_000)
        return video.VideoMeta(
            width=1920,
            height=1080,
            duration_ms=duration,
            codec="h264",
            device="Apple|iPhone 15 Pro|",
            taken=TakenAt(local=datetime(2026, 3, 3, 9, 15, 0), offset="+08:00"),
        )

    def extract_poster(self, path: Path, size: int) -> bytes:
        return _FAKE_JPEG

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
        _solid_image((40, 80, 120), (max(1, frames) * height, height)).save(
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
        if not self.available:
            raise video.VideoUnavailableError("unavailable")
        self.keyframe_calls.append((path.name, duration_ms, max_frames))
        custom = self.frames_by_name.get(path.name)
        if custom is not None:
            return [(offset_ms, _solid_image(rgb)) for offset_ms, rgb in custom]
        offsets = video.plan_keyframe_offsets_ms(duration_ms, max_frames=max_frames)
        return [(offset_ms, _solid_image((20, 20, 220))) for offset_ms in offsets]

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
        if not self.available:
            raise video.VideoUnavailableError("unavailable")
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(b"fake-mp4")
        return video.TrimCopyResult(
            output_path=dest,
            duration_ms=end_ms - start_ms,
            size_bytes=8,
            width=1920,
            height=1080,
            codec="h264",
            actual_start_ms=start_ms,
            actual_end_ms=end_ms,
            device="Apple|iPhone 15 Pro|",
            taken=None,
        )


class FakeSemanticEncoder:
    """离线假语义编码器：按图像平均 RGB 通道映射 4 维向量，文本按关键词映射。"""

    def __init__(self, *, available: bool = True, dim: int = 4) -> None:
        self.kind = semantic.SIGLIP2_KIND
        self.dim = dim
        self._available = available
        self.image_calls = 0
        self.text_calls: list[str] = []

    def is_available(self) -> bool:
        return self._available

    def encode_images(self, images: Sequence[Image.Image]) -> list[bytes]:
        if not self._available:
            raise semantic.SemanticUnavailableError("fake encoder unavailable")
        self.image_calls += len(images)
        out: list[bytes] = []
        for img in images:
            r, g, b = img.convert("RGB").getpixel((0, 0))  # type: ignore[misc]
            vec = [float(r) / 255.0, float(g) / 255.0, float(b) / 255.0, 0.01]
            vec = vec[: self.dim] + [0.0] * max(0, self.dim - len(vec))
            out.append(semantic.pack_f32(semantic._l2_normalize(vec)))
        return out

    def encode_text(self, text: str) -> list[float]:
        if not self._available:
            raise semantic.SemanticUnavailableError("fake encoder unavailable")
        self.text_calls.append(text)
        if "吃早饭" in text or "红" in text:
            vec = [1.0, 0.0, 0.0, 0.0]
        elif "沙滩" in text or "绿" in text:
            vec = [0.0, 1.0, 0.0, 0.0]
        elif "海" in text or "蓝" in text:
            vec = [0.0, 0.0, 1.0, 0.0]
        else:
            vec = [0.5, 0.5, 0.5, 0.5]
        return semantic._l2_normalize(vec[: self.dim])


def test_plan_keyframe_offsets_ms_dynamic_intervals_and_cap() -> None:
    assert video.plan_keyframe_offsets_ms(None) == [0]
    assert video.plan_keyframe_offsets_ms(0) == [0]
    assert video.plan_keyframe_offsets_ms(-500) == [0]

    # < 15s -> 2s
    assert video.plan_keyframe_offsets_ms(10_000) == [0, 2_000, 4_000, 6_000, 8_000]
    # 15-60s -> 5s
    assert video.plan_keyframe_offsets_ms(30_000) == [0, 5_000, 10_000, 15_000, 20_000, 25_000]
    assert len(video.plan_keyframe_offsets_ms(60_000)) == 12
    # 1-3m -> 10s
    assert video.plan_keyframe_offsets_ms(120_000) == list(range(0, 120_000, 10_000))
    # 3-10m -> 15s
    assert video.plan_keyframe_offsets_ms(300_000) == list(range(0, 300_000, 15_000))
    # > 10m -> 30s (within 40 frames)
    assert video.plan_keyframe_offsets_ms(900_000) == list(range(0, 900_000, 30_000))

    # 超长视频（30 分钟）均匀采样硬上限 40 帧
    long_offsets = video.plan_keyframe_offsets_ms(1_800_000, max_frames=40)
    assert len(long_offsets) == 40
    assert long_offsets[0] == 0
    assert long_offsets == sorted(long_offsets)
    assert all(0 <= ms < 1_800_000 for ms in long_offsets)
    assert len(set(long_offsets)) == 40


def test_split_jpeg_stream_parses_multiple_frames() -> None:
    buf1 = io.BytesIO()
    _solid_image((255, 0, 0), (8, 8)).save(buf1, format="JPEG")
    buf2 = io.BytesIO()
    _solid_image((0, 255, 0), (8, 8)).save(buf2, format="JPEG")

    stream = b"noise" + buf1.getvalue() + buf2.getvalue() + b"\xff\xd8truncated"
    frames = video._split_jpeg_stream(stream)
    assert len(frames) == 2
    assert frames[0].startswith(b"\xff\xd8") and frames[0].endswith(b"\xff\xd9")
    assert frames[1].startswith(b"\xff\xd8") and frames[1].endswith(b"\xff\xd9")


def test_build_keyframe_ffmpeg_cmd_places_skip_frame_nokey_before_input() -> None:
    offsets = video.plan_keyframe_offsets_ms(1_500_000, max_frames=40)
    cmd = video._build_keyframe_ffmpeg_cmd("ffmpeg", Path("/tmp/long.mov"), offsets)
    assert "-skip_frame" in cmd
    skip_idx = cmd.index("-skip_frame")
    input_idx = cmd.index("-i")
    assert cmd[skip_idx + 1] == "nokey"
    assert skip_idx < input_idx, "-skip_frame nokey 必须置于 -i 之前以跳过非关键帧软解"
    assert cmd[cmd.index("-frames:v") + 1] == "40"

    fallback = video._build_keyframe_ffmpeg_cmd(
        "ffmpeg", Path("/tmp/long.mov"), [0], skip_non_key=False
    )
    assert "-skip_frame" not in fallback
    assert fallback[fallback.index("-frames:v") + 1] == "1"


def test_pack_and_unpack_f16_roundtrip_and_validation() -> None:
    vec = [0.0, 1.0, -0.5, 0.25, 0.70703125]
    blob = semantic.pack_f16(vec)
    assert len(blob) == len(vec) * 2
    restored = semantic.unpack_f16(blob)
    assert len(restored) == len(vec)
    for expected, actual in zip(vec, restored, strict=True):
        assert actual == pytest.approx(expected, abs=1e-3)

    assert semantic.pack_f16([]) == b""
    assert semantic.unpack_f16(b"") == []
    with pytest.raises(ValueError, match="偶数"):
        semantic.unpack_f16(b"\x00\x01\x02")


def test_parse_query_splits_place_media_and_semantic_terms() -> None:
    known = ["三亚", "三亚亚龙湾", "北京", "Tokyo"]

    p1 = semantic.parse_query("三亚 吃早饭的视频", known)
    assert p1.place_filter == "三亚"
    assert p1.media_filter == "video"
    assert p1.semantic_query == "吃早饭"

    # 最长匹配优先「三亚亚龙湾」而非「三亚」
    p2 = semantic.parse_query("在三亚亚龙湾拍的沙滩照片", known)
    assert p2.place_filter == "三亚亚龙湾"
    assert p2.media_filter == "photo"
    assert p2.semantic_query == "拍的沙滩"

    p3 = semantic.parse_query("在三亚里吃早饭的视频", known)
    assert p3.place_filter == "三亚"
    assert p3.media_filter == "video"
    assert p3.semantic_query == "吃早饭"

    p4 = semantic.parse_query("Tokyo sunset video", known)
    assert p4.place_filter == "Tokyo"
    assert p4.media_filter == "video"
    assert p4.semantic_query == "sunset"

    p5 = semantic.parse_query("三亚", known)
    assert p5.place_filter == "三亚"
    assert p5.media_filter is None
    assert p5.semantic_query == ""

    p6 = semantic.parse_query("海边日落", known)
    assert p6.place_filter is None
    assert p6.media_filter is None
    assert p6.semantic_query == "海边日落"


def test_index_semantic_incremental_reuse_and_video_best_offset_search(tmp_path: Path) -> None:
    folder = tmp_path / "trip"
    folder.mkdir()
    _write_jpeg(folder / "breakfast.jpg", (240, 10, 10))  # 红色 -> 匹配「吃早饭」
    _write_jpeg(folder / "beach.jpg", (10, 240, 10))      # 绿色 -> 匹配「沙滩」
    (folder / "vlog.mov").write_bytes(b"fake-video-1")
    (folder / "other.mov").write_bytes(b"fake-video-2")

    video_backend = FakeVideoBackend(
        durations_by_name={"vlog.mov": 25_000, "other.mov": 12_000},
        frames_by_name={
            # vlog.mov 在 15_000ms 处最匹配「吃早饭」(红色)
            "vlog.mov": [
                (0, (10, 20, 230)),
                (5_000, (10, 220, 20)),
                (15_000, (250, 10, 10)),
                (20_000, (20, 20, 200)),
            ],
            # other.mov 全是蓝色（海）
            "other.mov": [
                (0, (10, 20, 240)),
                (2_000, (10, 30, 235)),
            ],
        },
    )
    db_path = tmp_path / "cull.sqlite"
    scan = index.scan_folder(folder, db_path, video_backend=video_backend)
    assert len(scan.photos) == 4

    by_name = {Path(p.path).name: p.id for p in scan.photos}
    with store.connect(db_path) as db:
        db.executemany(
            "INSERT INTO photo_place (photo_id, lat, lon, place_name, source, updated_at)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            [
                (by_name["breakfast.jpg"], 18.25, 109.51, "三亚", "gps", "2026-03-03T10:00:00Z"),
                (by_name["vlog.mov"], 18.25, 109.51, "三亚", "gps", "2026-03-03T10:00:00Z"),
                (by_name["beach.jpg"], 39.90, 116.40, "北京", "manual", "2026-03-03T10:00:00Z"),
                (by_name["other.mov"], 18.25, 109.51, "三亚", "folder", "2026-03-03T10:00:00Z"),
            ],
        )
        db.commit()

    encoder = FakeSemanticEncoder(available=True, dim=4)
    progress: list[tuple[int, int]] = []
    first = semantic.index_semantic(
        db_path,
        encoder=encoder,
        video_backend=video_backend,
        on_progress=lambda d, t: progress.append((d, t)),
    )
    assert first.available is True
    assert first.photos_total == 2
    assert first.photos_computed == 2
    assert first.photos_reused == 0
    assert first.videos_total == 2
    assert first.videos_computed == 2
    assert first.videos_reused == 0
    assert first.video_frames_written == 6
    assert progress[-1] == (4, 4)

    # 验证落库格式：embedding 为 float32 (dim*4)，video_frame_embedding 为 float16 (dim*2)
    with store.connect(db_path) as db:
        photo_blob_lens = [
            len(row[0])
            for row in db.execute(
                "SELECT vec FROM embedding WHERE kind = ?", (semantic.SIGLIP2_KIND,)
            ).fetchall()
        ]
        frame_blob_lens = [
            len(row[0])
            for row in db.execute(
                "SELECT vec FROM video_frame_embedding WHERE kind = ?", (semantic.SIGLIP2_KIND,)
            ).fetchall()
        ]
    assert photo_blob_lens == [16, 16]
    assert frame_blob_lens == [8] * 6

    # 二次增量索引：零重新编码、零重新抽帧
    encoder.image_calls = 0
    video_backend.keyframe_calls.clear()
    second = semantic.index_semantic(db_path, encoder=encoder, video_backend=video_backend)
    assert second.photos_computed == 0
    assert second.photos_reused == 2
    assert second.videos_computed == 0
    assert second.videos_reused == 2
    assert encoder.image_calls == 0
    assert video_backend.keyframe_calls == []

    # 联合检索：「三亚 吃早饭的视频」-> 仅视频 + 仅三亚 + vlog.mov 排第一且命中 15_000ms
    video_search = semantic.search_library(db_path, query="三亚 吃早饭的视频", encoder=encoder)
    assert video_search.semantic_available is True
    assert video_search.parsed.place_filter == "三亚"
    assert video_search.parsed.media_filter == "video"
    assert video_search.parsed.semantic_query == "吃早饭"
    assert video_search.media == "video"
    assert video_search.place == "三亚"
    assert len(video_search.hits) == 1
    assert video_search.filtered_low_score_count == 1
    top = video_search.hits[0]
    assert top.photo_id == by_name["vlog.mov"]
    assert top.media_kind == "video"
    assert top.best_offset_ms == 15_000
    assert top.score is not None and top.score > 0.95
    assert top.place is not None and top.place.place_name == "三亚"

    # 混合照片与视频检索：照片 best_offset_ms 为 None，视频为非负毫秒；低分项默认过滤
    mixed_search = semantic.search_library(db_path, query="三亚 吃早饭", encoder=encoder)
    assert len(mixed_search.hits) == 2
    assert mixed_search.filtered_low_score_count == 1
    by_hit_id = {h.photo_id: h for h in mixed_search.hits}
    assert by_hit_id[by_name["breakfast.jpg"]].best_offset_ms is None
    assert by_hit_id[by_name["vlog.mov"]].best_offset_ms == 15_000
    scores_desc = [h.score or 0.0 for h in mixed_search.hits]
    assert scores_desc == sorted(scores_desc, reverse=True)

    # include_weak=True 放宽阈值，低分项重新出现
    weak_search = semantic.search_library(
        db_path, query="三亚 吃早饭", encoder=encoder, include_weak=True
    )
    assert len(weak_search.hits) == 3
    assert weak_search.filtered_low_score_count == 0


def test_unavailable_encoder_degrades_gracefully_and_allows_place_and_media_queries(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    folder = tmp_path / "offline"
    folder.mkdir()
    _write_jpeg(folder / "sanya.jpg", (200, 100, 50))
    _write_jpeg(folder / "beijing.jpg", (50, 100, 200))
    (folder / "clip.mov").write_bytes(b"fake-video")

    db_path = tmp_path / "cull.sqlite"
    scan = index.scan_folder(folder, db_path, video_backend=FakeVideoBackend())

    by_name = {Path(p.path).name: p.id for p in scan.photos}
    with store.connect(db_path) as db:
        db.executemany(
            "INSERT INTO photo_place (photo_id, lat, lon, place_name, source, updated_at)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            [
                (by_name["sanya.jpg"], 18.25, 109.51, "三亚", "gps", "2026-03-03T10:00:00Z"),
                (by_name["clip.mov"], 18.25, 109.51, "三亚", "manual", "2026-03-03T10:00:00Z"),
                (by_name["beijing.jpg"], 39.90, 116.40, "北京", "folder", "2026-03-03T10:00:00Z"),
            ],
        )
        db.commit()

    # 空模型目录：OnnxSiglip2Encoder 报告不可用但不联网不崩溃
    monkeypatch.setenv("CULL_MODEL_DIR", str(tmp_path / "empty-models"))
    real_enc = semantic.OnnxSiglip2Encoder()
    assert real_enc.is_available() is False
    status = semantic.siglip2_status()
    assert status.available is False
    assert set(status.missing_files) == {
        semantic.SIGLIP2_VISION_FILE,
        semantic.SIGLIP2_TEXT_FILE,
        semantic.SIGLIP2_TOKENIZER_FILE,
    }

    idx_report = semantic.index_semantic(db_path, encoder=real_enc)
    assert idx_report.available is False
    assert idx_report.reason is not None

    # 纯地点查询在无权重时依然可用
    place_only = semantic.search_library(db_path, query="三亚", encoder=real_enc)
    assert place_only.semantic_available is False
    assert place_only.reason is None
    assert place_only.place == "三亚"
    assert {h.photo_id for h in place_only.hits} == {by_name["sanya.jpg"], by_name["clip.mov"]}
    assert all(h.score is None and h.best_offset_ms is None for h in place_only.hits)

    # 纯地点 + 媒体过滤在无权重时依然可用
    place_video = semantic.search_library(db_path, query="三亚的视频", encoder=real_enc)
    assert [h.photo_id for h in place_video.hits] == [by_name["clip.mov"]]

    # 含语义词查询在无权重时优雅降级并给出原因
    semantic_needed = semantic.search_library(db_path, query="三亚 吃早饭", encoder=real_enc)
    assert semantic_needed.semantic_available is False
    assert semantic_needed.hits == ()
    assert semantic_needed.reason is not None


def test_search_min_score_threshold_and_include_weak(tmp_path: Path) -> None:
    folder = tmp_path / "threshold"
    folder.mkdir()
    _write_jpeg(folder / "red.jpg", (240, 10, 10))
    _write_jpeg(folder / "green.jpg", (10, 240, 10))
    db_path = tmp_path / "cull.sqlite"
    scan = index.scan_folder(folder, db_path, video_backend=FakeVideoBackend())
    by_name = {Path(p.path).name: p.id for p in scan.photos}

    encoder = FakeSemanticEncoder(available=True, dim=4)
    semantic.index_semantic(db_path, encoder=encoder, video_backend=FakeVideoBackend())

    base = semantic.search_library(db_path, query="吃早饭", encoder=encoder)
    assert base.reason_code is None
    assert base.total == 1
    assert [hit.photo_id for hit in base.hits] == [by_name["red.jpg"]]
    assert base.filtered_low_score_count == 1

    weak = semantic.search_library(
        db_path, query="吃早饭", encoder=encoder, include_weak=True
    )
    assert len(weak.hits) == 2
    assert weak.filtered_low_score_count == 0

    harsh = semantic.search_library(db_path, query="吃早饭", encoder=encoder, min_score=0.999)
    assert harsh.hits == ()
    assert harsh.total == 0
    assert harsh.reason_code == "low_score_filtered"
    assert harsh.reason is not None
    assert harsh.filtered_low_score_count == 2


def test_search_empty_index_reason(tmp_path: Path) -> None:
    folder = tmp_path / "empty-index"
    folder.mkdir()
    _write_jpeg(folder / "sanya.jpg", (240, 10, 10))
    db_path = tmp_path / "cull.sqlite"
    scan = index.scan_folder(folder, db_path, video_backend=FakeVideoBackend())
    pid = scan.photos[0].id
    with store.connect(db_path) as db:
        db.execute(
            "INSERT INTO photo_place (photo_id, lat, lon, place_name, source, updated_at)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (pid, 18.25, 109.51, "三亚", "manual", "2026-03-03T10:00:00Z"),
        )
        db.commit()

    encoder = FakeSemanticEncoder(available=True, dim=4)
    hybrid = semantic.search_library(db_path, query="三亚 海边", encoder=encoder)
    assert hybrid.parsed.place_filter == "三亚"
    assert hybrid.parsed.semantic_query == "海边"
    assert hybrid.hits == ()
    assert hybrid.total == 0
    assert hybrid.reason_code == "index_empty"
    assert hybrid.reason == "尚未建立画面语义索引"

    pure_semantic = semantic.search_library(db_path, query="海边", encoder=encoder)
    assert pure_semantic.reason_code == "index_empty"

    place_only = semantic.search_library(db_path, query="三亚", encoder=encoder)
    assert place_only.reason_code is None
    assert len(place_only.hits) == 1

    unavailable = semantic.search_library(
        db_path, query="海边", encoder=FakeSemanticEncoder(available=False)
    )
    assert unavailable.reason_code == "encoder_unavailable"
    assert unavailable.reason is not None


def test_search_place_alias_filter(tmp_path: Path) -> None:
    folder = tmp_path / "places"
    folder.mkdir()
    _write_jpeg(folder / "sanya.jpg", (240, 10, 10))
    _write_jpeg(folder / "hefei.jpg", (240, 10, 10))
    _write_jpeg(folder / "yalong.jpg", (240, 10, 10))
    db_path = tmp_path / "cull.sqlite"
    scan = index.scan_folder(folder, db_path, video_backend=FakeVideoBackend())
    by_name = {Path(p.path).name: p.id for p in scan.photos}
    with store.connect(db_path) as db:
        db.executemany(
            "INSERT INTO photo_place (photo_id, lat, lon, place_name, source, updated_at)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            [
                (by_name["sanya.jpg"], 18.25, 109.51, "三亚", "manual", "2026-03-03T10:00:00Z"),
                (by_name["hefei.jpg"], 31.82, 117.22, "合肥", "manual", "2026-03-03T10:00:00Z"),
                (by_name["yalong.jpg"], 18.20, 109.63, "亚龙湾", "manual", "2026-03-03T10:00:00Z"),
            ],
        )
        db.commit()
    encoder = FakeSemanticEncoder(available=True, dim=4)
    semantic.index_semantic(db_path, encoder=encoder, video_backend=FakeVideoBackend())

    alias = semantic.search_library(db_path, query="Sanya 吃早饭", encoder=encoder)
    assert alias.parsed.place_filter == "三亚"
    assert alias.place == "三亚"
    assert [hit.photo_id for hit in alias.hits] == [by_name["sanya.jpg"]]

    suffix = semantic.search_library(db_path, query="合肥市 吃早饭", encoder=encoder)
    assert suffix.parsed.place_filter == "合肥"
    assert [hit.photo_id for hit in suffix.hits] == [by_name["hefei.jpg"]]

    pure_alias = semantic.search_library(db_path, query="sanya", encoder=encoder)
    assert pure_alias.parsed.place_filter == "三亚"
    assert [hit.photo_id for hit in pure_alias.hits] == [by_name["sanya.jpg"]]

    explicit_alias = semantic.search_library(db_path, query="", place="Sanya", encoder=encoder)
    assert explicit_alias.place == "三亚"
    assert [hit.photo_id for hit in explicit_alias.hits] == [by_name["sanya.jpg"]]

    fuzzy = semantic.search_library(db_path, query="亚龙 吃早饭", encoder=encoder)
    assert fuzzy.parsed.place_filter == "亚龙湾"
    assert [hit.photo_id for hit in fuzzy.hits] == [by_name["yalong.jpg"]]


def test_index_semantic_stages_and_pause(tmp_path: Path) -> None:
    folder = tmp_path / "stages"
    folder.mkdir()
    _write_jpeg(folder / "a.jpg", (240, 10, 10))
    _write_jpeg(folder / "b.jpg", (10, 240, 10))
    (folder / "clip.mov").write_bytes(b"fake-video")
    db_path = tmp_path / "cull.sqlite"
    backend = FakeVideoBackend()
    index.scan_folder(folder, db_path, video_backend=backend)
    encoder = FakeSemanticEncoder(available=True, dim=4)

    photos_only = semantic.index_semantic(
        db_path, encoder=encoder, video_backend=backend, stages=("photos",)
    )
    assert photos_only.photos_computed == 2
    assert photos_only.videos_total == 0
    assert photos_only.video_frames_written == 0
    assert photos_only.paused is False

    videos_only = semantic.index_semantic(
        db_path, encoder=encoder, video_backend=backend, stages=("videos",)
    )
    assert videos_only.photos_total == 0
    assert videos_only.videos_computed == 1
    assert videos_only.video_frames_written > 0
    assert videos_only.paused is False

    paused_folder = tmp_path / "paused"
    paused_folder.mkdir()
    _write_jpeg(paused_folder / "a.jpg", (240, 10, 10))
    _write_jpeg(paused_folder / "b.jpg", (10, 240, 10))
    (paused_folder / "clip.mov").write_bytes(b"fake-video")
    paused_db = tmp_path / "paused.sqlite"
    index.scan_folder(paused_folder, paused_db, video_backend=backend)
    calls = {"n": 0}

    def should_stop() -> bool:
        calls["n"] += 1
        return calls["n"] > 1

    partial = semantic.index_semantic(
        paused_db,
        encoder=encoder,
        video_backend=backend,
        batch_size=1,
        should_stop=should_stop,
    )
    assert partial.paused is True
    assert partial.photos_computed == 1
    assert partial.videos_computed == 0


def _write_sized_jpeg(path: Path, rgb: tuple[int, int, int], dims: tuple[int, int]) -> None:
    buf = io.BytesIO()
    _solid_image(rgb, dims).save(buf, format="JPEG", quality=95)
    path.write_bytes(buf.getvalue())


def test_index_semantic_prefers_thumbs_and_parallel_prefetch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import time

    from cull import thumbs

    folder = tmp_path / "photos"
    folder.mkdir()
    names = ["a_thumbed.jpg", "b_small_thumb.jpg", "c_plain.jpg", "d_plain.jpg"]
    for name in names:
        _write_sized_jpeg(folder / name, (240, 10, 10), (320, 240))

    thumbs_root = tmp_path / "thumbs"
    thumbed = folder / names[0]
    stat = thumbed.stat()
    target = thumbs.cache_target(
        thumbs_root, thumbed, stat.st_mtime_ns, stat.st_size, 320
    )
    target.parent.mkdir(parents=True, exist_ok=True)
    _solid_image((10, 240, 10), (320, 320)).save(target, format="JPEG", quality=90)

    small = folder / names[1]
    small_stat = small.stat()
    small_target = thumbs.cache_target(
        thumbs_root, small, small_stat.st_mtime_ns, small_stat.st_size, 320
    )
    small_target.parent.mkdir(parents=True, exist_ok=True)
    # 边长 <224 的缓存图不能冒充语义缩略图，应回落原图红色
    _solid_image((10, 10, 240), (200, 200)).save(small_target, format="JPEG", quality=90)

    db_path = tmp_path / "cull.sqlite"
    index.scan_folder(folder, db_path, video_backend=FakeVideoBackend())

    real_open = semantic._open_photo_for_semantic
    seen_threads: set[str] = set()
    lock = threading.Lock()

    def tracked_open(path: Path, **kwargs: object) -> Image.Image | None:
        with lock:
            seen_threads.add(threading.current_thread().name)
        time.sleep(0.01)
        return real_open(path, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(semantic, "_open_photo_for_semantic", tracked_open)
    encoder = FakeSemanticEncoder(available=True, dim=4)
    report = semantic.index_semantic(
        db_path,
        encoder=encoder,
        video_backend=FakeVideoBackend(),
        batch_size=1,
        stages=("photos",),
        thumbs_root=thumbs_root,
        decode_workers=2,
    )
    assert report.photos_computed == 4
    assert seen_threads
    assert all(name.startswith("cull-decode") for name in seen_threads)

    with store.connect(db_path) as db:
        parallel_rows = db.execute(
            "SELECT p.path, e.vec FROM embedding e JOIN photo p ON p.id = e.photo_id"
            " ORDER BY p.path"
        ).fetchall()
    vectors = {Path(str(row[0])).name: semantic.unpack_f32(bytes(row[1])) for row in parallel_rows}
    assert set(vectors) == set(names)
    green_vec = vectors[names[0]]
    assert green_vec[1] > 0.9 and green_vec[0] < 0.1
    red_vec = vectors[names[1]]
    assert red_vec[0] > 0.9 and red_vec[2] < 0.1
    for name in names[2:]:
        assert vectors[name][0] > 0.9 and vectors[name][2] < 0.1

    # 顺序解码结果必须与并行预取完全一致（顺序与向量逐项对齐）
    db_seq = tmp_path / "seq.sqlite"
    index.scan_folder(folder, db_seq, video_backend=FakeVideoBackend())
    semantic.index_semantic(
        db_seq,
        encoder=FakeSemanticEncoder(available=True, dim=4),
        video_backend=FakeVideoBackend(),
        batch_size=1,
        stages=("photos",),
        thumbs_root=thumbs_root,
        decode_workers=1,
    )
    with store.connect(db_seq) as db:
        seq_rows = db.execute(
            "SELECT p.path, e.vec FROM embedding e JOIN photo p ON p.id = e.photo_id"
            " ORDER BY p.path"
        ).fetchall()
    seq_vectors = {Path(str(row[0])).name: semantic.unpack_f32(bytes(row[1])) for row in seq_rows}
    for name in names:
        assert seq_vectors[name] == pytest.approx(vectors[name])


def test_index_semantic_parallel_video_and_pause(tmp_path: Path) -> None:
    import time

    class _SlowParallelBackend(FakeVideoBackend):
        def __init__(self, *, delay_s: float = 0.05) -> None:
            super().__init__()
            self.delay_s = delay_s
            self.active = 0
            self.max_active = 0
            self.lock = threading.Lock()

        def extract_keyframes(
            self,
            path: Path,
            *,
            duration_ms: int | None,
            max_frames: int = video.DEFAULT_MAX_KEYFRAMES,
        ) -> list[tuple[int, Image.Image]]:
            with self.lock:
                self.active += 1
                self.max_active = max(self.max_active, self.active)
            try:
                time.sleep(self.delay_s)
                self.keyframe_calls.append((path.name, duration_ms, max_frames))
                return [
                    (0, _solid_image((240, 10, 10))),
                    (1_000, _solid_image((10, 10, 240))),
                ]
            finally:
                with self.lock:
                    self.active -= 1

    folder = tmp_path / "videos"
    folder.mkdir()
    for name in ("v1.mov", "v2.mov", "v3.mov", "v4.mov"):
        (folder / name).write_bytes(b"fake-video-" + name.encode())

    db_path = tmp_path / "parallel-videos.sqlite"
    backend = _SlowParallelBackend()
    index.scan_folder(folder, db_path, video_backend=backend)
    report = semantic.index_semantic(
        db_path,
        encoder=FakeSemanticEncoder(available=True, dim=4),
        video_backend=backend,
        batch_size=2,
        stages=("videos",),
        video_extract_workers=3,
    )
    assert report.videos_computed == 4
    assert report.video_frames_written == 8
    assert backend.max_active >= 2, "多条视频关键帧應并发抽取"

    # 并行抽帧 + 暂停：首个视频提交后暂停，剩余视频未落库，续跑补齐不丢数据
    pause_folder = tmp_path / "pause-videos"
    pause_folder.mkdir()
    for name in ("p1.mov", "p2.mov", "p3.mov", "p4.mov"):
        (pause_folder / name).write_bytes(b"fake-video-" + name.encode())
    pause_db = tmp_path / "paused-videos.sqlite"
    pause_backend = _SlowParallelBackend(delay_s=0.03)
    index.scan_folder(pause_folder, pause_db, video_backend=pause_backend)
    stop_flag = threading.Event()

    def on_progress(done: int, _total: int) -> None:
        if done >= 1:
            stop_flag.set()

    partial = semantic.index_semantic(
        pause_db,
        encoder=FakeSemanticEncoder(available=True, dim=4),
        video_backend=pause_backend,
        batch_size=2,
        stages=("videos",),
        video_extract_workers=3,
        on_progress=on_progress,
        should_stop=stop_flag.is_set,
    )
    assert partial.paused is True
    assert partial.videos_computed == 1
    assert partial.video_frames_written == 2

    resumed = semantic.index_semantic(
        pause_db,
        encoder=FakeSemanticEncoder(available=True, dim=4),
        video_backend=pause_backend,
        batch_size=2,
        stages=("videos",),
        video_extract_workers=3,
    )
    assert resumed.paused is False
    assert resumed.videos_reused == 1
    assert resumed.videos_computed == 3
    assert resumed.video_frames_written == 6

    with store.connect(pause_db) as db:
        video_count, frame_count = db.execute(
            "SELECT COUNT(DISTINCT photo_id), COUNT(*) FROM video_frame_embedding"
        ).fetchone()
    assert (int(video_count), int(frame_count)) == (4, 8)


def test_mlx_onnx_encoder_parity_and_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cull import hardware, semantic_mlx

    gib = 1024**3
    mlx_profile = hardware.resolve_vision_profile(
        "auto",
        hardware=hardware.HardwareInfo("Darwin", "arm64", 32 * gib, True),
    )
    onnx_profile = hardware.resolve_vision_profile(
        "auto",
        hardware=hardware.HardwareInfo("Darwin", "arm64", 32 * gib, False),
    )
    assert mlx_profile.semantic_backend == "mlx"
    assert onnx_profile.semantic_backend == "onnx"

    models = tmp_path / "models"
    models.mkdir()
    mlx_encoder = semantic_mlx.MlxSiglip2Encoder(model_dir=models)
    assert mlx_encoder.kind == semantic.SIGLIP2_KIND
    assert mlx_encoder.dim == semantic.SIGLIP2_DIM
    assert mlx_encoder.is_available() is False

    fallback = semantic.default_encoder(mlx_profile, models)
    assert isinstance(fallback, semantic.OnnxSiglip2Encoder)
    assert isinstance(
        semantic.default_encoder(onnx_profile, models), semantic.OnnxSiglip2Encoder
    )

    with monkeypatch.context() as patch:
        patch.setattr(semantic_mlx.MlxSiglip2Encoder, "is_available", lambda self: True)
        selected = semantic.default_encoder(mlx_profile, models)
        assert isinstance(selected, semantic_mlx.MlxSiglip2Encoder)

    # 本机同时具备 MLX 与 ONNX 权重时，要求同权重向量余弦相似度 >= 0.99
    real_mlx = semantic_mlx.MlxSiglip2Encoder(model_dir=models)
    real_onnx = semantic.OnnxSiglip2Encoder(model_dir=models)
    if real_mlx.is_available() and real_onnx.is_available():
        image = _solid_image((200, 100, 50), (64, 64))
        mlx_vec = semantic.unpack_f32(real_mlx.encode_images([image])[0])
        onnx_vec = semantic.unpack_f32(real_onnx.encode_images([image])[0])
        image_cos = sum(a * b for a, b in zip(mlx_vec, onnx_vec, strict=True))
        assert image_cos >= 0.99
        mlx_text = real_mlx.encode_text("a beach at sunset")
        onnx_text = real_onnx.encode_text("a beach at sunset")
        text_cos = sum(a * b for a, b in zip(mlx_text, onnx_text, strict=True))
        assert text_cos >= 0.99


def test_mlx_prepare_images_reuses_preprocessing_pool(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """预处理线程池应跨 batch 复用，而不是每次 encode_images 新建。"""
    from cull import semantic_mlx

    created: list[Any] = []
    shutdowns: list[tuple[bool, bool]] = []

    class FakeExecutor:
        def __init__(
            self, *, max_workers: int | None = None, thread_name_prefix: str = ""
        ) -> None:
            self.max_workers = max_workers
            self.thread_name_prefix = thread_name_prefix
            self.map_calls = 0
            created.append(self)

        def map(self, fn: Any, items: Any) -> list[Any]:
            self.map_calls += 1
            return [fn(item) for item in items]

        def shutdown(self, wait: bool = True, cancel_futures: bool = False) -> None:
            shutdowns.append((wait, cancel_futures))

    class FakeMx:
        def array(self, value: Any) -> Any:
            return value

    monkeypatch.setattr(semantic_mlx, "ThreadPoolExecutor", FakeExecutor)
    encoder = semantic_mlx.MlxSiglip2Encoder(model_dir=tmp_path / "no-weights")
    encoder._mx = FakeMx()
    images = [
        Image.new("RGB", (224, 224), (10, 20, 30)),
        Image.new("RGB", (224, 224), (40, 50, 60)),
    ]
    first = encoder._prepare_images(images)
    second = encoder._prepare_images(images)
    assert len(created) == 1
    assert created[0].map_calls == 2
    assert first.shape == (2, 3, 224, 224)
    assert second.shape == (2, 3, 224, 224)
    encoder.close()
    assert shutdowns == [(True, True)]
    assert encoder._prep_executor is None
    encoder.close()
    assert len(shutdowns) == 1


def test_index_semantic_cross_video_batching(tmp_path: Path) -> None:
    class _RecordingEncoder(FakeSemanticEncoder):
        def __init__(self, *, dim: int = 4) -> None:
            super().__init__(available=True, dim=dim)
            self.batch_sizes: list[int] = []

        def encode_images(self, images: Sequence[Image.Image]) -> list[bytes]:
            self.batch_sizes.append(len(images))
            return super().encode_images(images)

    folder = tmp_path / "cross-video"
    folder.mkdir()
    frames_by_name: dict[str, list[tuple[int, tuple[int, int, int]]]] = {}
    for idx in range(5):
        name = f"clip-{idx}.mov"
        (folder / name).write_bytes(b"fake-video-" + name.encode())
        frames_by_name[name] = [
            (0, (250, 10, 10)),
            (1_000, (10, 250, 10)),
        ]

    backend = FakeVideoBackend(frames_by_name=frames_by_name)
    db_path = tmp_path / "batching.sqlite"
    scan = index.scan_folder(folder, db_path, video_backend=backend)
    video_ids = {Path(p.path).name: p.id for p in scan.photos}

    encoder = _RecordingEncoder()
    report = semantic.index_semantic(
        db_path,
        encoder=encoder,
        video_backend=backend,
        batch_size=4,
        stages=("videos",),
        video_extract_workers=2,
    )
    assert report.videos_computed == 5
    assert report.video_frames_written == 10
    assert encoder.image_calls == 10
    assert len(encoder.batch_sizes) == 3
    assert sorted(encoder.batch_sizes, reverse=True) == [4, 4, 2]

    with store.connect(db_path) as db:
        for pid in video_ids.values():
            rows = db.execute(
                "SELECT offset_ms, vec FROM video_frame_embedding"
                " WHERE photo_id = ? ORDER BY offset_ms",
                (pid,),
            ).fetchall()
            assert [int(row[0]) for row in rows] == [0, 1_000]
            first_vec = semantic.unpack_f16(bytes(rows[0][1]))
            second_vec = semantic.unpack_f16(bytes(rows[1][1]))
            assert first_vec[0] > 0.9 and first_vec[1] < 0.1
            assert second_vec[1] > 0.9 and second_vec[0] < 0.1

    # 暂停时不丢帧且关闭未编码图片：首条视频完成后暂停，续跑补齐剩余视频
    pause_folder = tmp_path / "cross-video-pause"
    pause_folder.mkdir()
    pause_frames: dict[str, list[tuple[int, tuple[int, int, int]]]] = {}
    for idx in range(5):
        name = f"p{idx}.mov"
        (pause_folder / name).write_bytes(b"fake-video-" + name.encode())
        pause_frames[name] = [
            (0, (250, 10, 10)),
            (1_000, (10, 10, 250)),
        ]
    pause_backend = FakeVideoBackend(frames_by_name=pause_frames)
    pause_db = tmp_path / "cross-video-pause.sqlite"
    index.scan_folder(pause_folder, pause_db, video_backend=pause_backend)
    stop_flag = threading.Event()

    def on_progress(done: int, _total: int) -> None:
        if done >= 1:
            stop_flag.set()

    partial = semantic.index_semantic(
        pause_db,
        encoder=_RecordingEncoder(),
        video_backend=pause_backend,
        batch_size=2,
        stages=("videos",),
        video_extract_workers=2,
        on_progress=on_progress,
        should_stop=stop_flag.is_set,
    )
    assert partial.paused is True
    assert partial.videos_computed == 1
    assert partial.video_frames_written == 2

    resumed = semantic.index_semantic(
        pause_db,
        encoder=_RecordingEncoder(),
        video_backend=pause_backend,
        batch_size=2,
        stages=("videos",),
        video_extract_workers=2,
    )
    assert resumed.paused is False
    assert resumed.videos_reused == 1
    assert resumed.videos_computed == 4
    assert resumed.video_frames_written == 8
    with store.connect(pause_db) as db:
        video_count, frame_count = db.execute(
            "SELECT COUNT(DISTINCT photo_id), COUNT(*) FROM video_frame_embedding"
        ).fetchone()
    assert (int(video_count), int(frame_count)) == (5, 10)


def test_search_library_vector_cache_invalidation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    semantic._VECTOR_MATRIX_CACHE.clear()

    folder = tmp_path / "cache"
    folder.mkdir()
    _write_jpeg(folder / "red.jpg", (240, 10, 10))
    _write_jpeg(folder / "green.jpg", (10, 240, 10))
    db_path = tmp_path / "cache.sqlite"
    scan = index.scan_folder(folder, db_path, video_backend=FakeVideoBackend())
    by_name = {Path(p.path).name: p.id for p in scan.photos}

    encoder = FakeSemanticEncoder(available=True, dim=4)
    semantic.index_semantic(db_path, encoder=encoder, video_backend=FakeVideoBackend())

    rebuilds = {"n": 0}
    real_normalize = semantic._normalize_matrix_rows

    def tracked_normalize(*args: object, **kwargs: object) -> object:
        rebuilds["n"] += 1
        return real_normalize(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(semantic, "_normalize_matrix_rows", tracked_normalize)

    first = semantic.search_library(db_path, query="红", encoder=encoder)
    assert [hit.photo_id for hit in first.hits] == [by_name["red.jpg"]]
    assert rebuilds["n"] == 1
    assert len(semantic._VECTOR_MATRIX_CACHE) >= 1

    second = semantic.search_library(db_path, query="红", encoder=encoder)
    assert [hit.photo_id for hit in second.hits] == [by_name["red.jpg"]]
    assert rebuilds["n"] == 1, "连续查询应命中进程内向量矩阵缓存"

    _write_jpeg(folder / "blue.jpg", (10, 10, 240))
    rescan = index.scan_folder(folder, db_path, video_backend=FakeVideoBackend())
    by_name.update({Path(p.path).name: p.id for p in rescan.photos})
    semantic.index_semantic(db_path, encoder=encoder, video_backend=FakeVideoBackend())

    third = semantic.search_library(db_path, query="蓝", encoder=encoder)
    assert rebuilds["n"] == 2, "新增向量后缓存签名失效并重建"
    assert [hit.photo_id for hit in third.hits] == [by_name["blue.jpg"]]


def test_search_library_hybrid_fts_and_vector_fusion(tmp_path: Path) -> None:
    """FTS5 召回 OCR/标签，且同时命中向量与 FTS5 的条目获得联合提权。"""
    import struct

    class _HybridEncoder:
        kind = semantic.SIGLIP2_KIND
        dim = 4

        def is_available(self) -> bool:
            return True

        def encode_images(self, images: Sequence[Image.Image]) -> list[bytes]:
            out: list[bytes] = []
            for img in images:
                r, g, _b = img.convert("RGB").getpixel((0, 0))  # type: ignore[misc]
                if r > 200 and g > 200:
                    vec = (0.95, 0.05, 0.0, 0.0)
                elif r > 200:
                    vec = (1.0, 0.0, 0.0, 0.0)
                else:
                    vec = (0.0, 1.0, 0.0, 0.0)
                out.append(struct.pack("<4f", *vec))
            return out

        def encode_text(self, text: str) -> list[float]:
            return [1.0, 0.0, 0.0, 0.0]

    folder = tmp_path / "hybrid"
    folder.mkdir()
    _write_jpeg(folder / "vector_only.jpg", (240, 10, 10))
    _write_jpeg(folder / "both.jpg", (240, 240, 10))
    _write_jpeg(folder / "fts_only.jpg", (10, 240, 10))
    db_path = tmp_path / "hybrid.sqlite"
    scan = index.scan_folder(folder, db_path, video_backend=FakeVideoBackend())
    by_name = {Path(p.path).name: p.id for p in scan.photos}
    encoder = _HybridEncoder()
    semantic.index_semantic(
        db_path, encoder=encoder, video_backend=FakeVideoBackend(), stages=("photos",)
    )

    with store.connect(db_path) as db:
        store.upsert_photo_caption(
            db,
            by_name["both.jpg"],
            model_kind="fake-vlm/1",
            summary="街角咖啡店",
            tags=("咖啡", "星巴克"),
            scene="街景",
            ocr_text="星巴克",
            computed_at="2026-03-03T10:00:00+00:00",
        )
        store.upsert_photo_caption(
            db,
            by_name["fts_only.jpg"],
            model_kind="fake-vlm/1",
            summary="绿色招牌",
            tags=("招牌",),
            scene="街景",
            ocr_text="星巴克",
            computed_at="2026-03-03T10:00:00+00:00",
        )
        db.commit()

    report = semantic.search_library(db_path, query="星巴克", encoder=encoder)
    assert report.reason_code is None
    assert report.total == 3
    by_id = {hit.photo_id: hit for hit in report.hits}
    both = by_id[by_name["both.jpg"]]
    vector_only = by_id[by_name["vector_only.jpg"]]
    fts_only = by_id[by_name["fts_only.jpg"]]

    assert both.match_sources == ("vector", "fts")
    assert both.caption_summary == "街角咖啡店"
    assert both.caption_tags == ("咖啡", "星巴克")
    assert vector_only.match_sources == ("vector",)
    assert vector_only.caption_summary is None
    assert vector_only.caption_tags == ()
    # 仅命中 FTS5 的条目未过向量阈值仍被召回
    assert fts_only.match_sources == ("fts",)
    assert fts_only.score is None
    assert fts_only.caption_summary == "绿色招牌"
    # 同时命中两项的条目联合提权排第一
    assert report.hits[0].photo_id == by_name["both.jpg"]
    assert report.filtered_low_score_count == 0

    # 子串「巴克」也能精准命中 OCR 文本
    substring = semantic.search_library(db_path, query="巴克", encoder=encoder)
    substring_ids = {hit.photo_id for hit in substring.hits}
    assert {by_name["both.jpg"], by_name["fts_only.jpg"]} <= substring_ids

    # 即使阈值极高，FTS5 命中仍不被低分过滤丢弃
    strict = semantic.search_library(
        db_path, query="星巴克", encoder=encoder, min_score=1.1
    )
    strict_ids = {hit.photo_id for hit in strict.hits}
    assert {by_name["both.jpg"], by_name["fts_only.jpg"]} <= strict_ids
    assert by_name["vector_only.jpg"] not in strict_ids
    assert strict.filtered_low_score_count == 1

    # 只有 caption 索引、没有任何向量时也不报 index_empty
    vectorless_db = tmp_path / "vectorless.sqlite"
    scan2 = index.scan_folder(folder, vectorless_db, video_backend=FakeVideoBackend())
    pid = next(p.id for p in scan2.photos if Path(p.path).name == "both.jpg")
    with store.connect(vectorless_db) as db:
        store.upsert_photo_caption(
            db,
            pid,
            model_kind="fake-vlm/1",
            summary="只有文字索引",
            tags=("星巴克",),
            scene="",
            ocr_text="",
            computed_at="2026-03-03T10:00:00+00:00",
        )
        db.commit()
    caption_only = semantic.search_library(vectorless_db, query="星巴克", encoder=encoder)
    assert caption_only.reason_code != "index_empty"
    assert [hit.photo_id for hit in caption_only.hits] == [pid]


def test_search_library_person_filter_and_person_only_query(tmp_path: Path) -> None:
    from cull import persons

    folder = tmp_path / "persons-search"
    folder.mkdir()
    _write_jpeg(folder / "mom_beach.jpg", (10, 10, 240))
    _write_jpeg(folder / "mom_city.jpg", (240, 10, 10))
    _write_jpeg(folder / "other_beach.jpg", (10, 10, 240))
    db_path = tmp_path / "persons-search.sqlite"
    scan = index.scan_folder(folder, db_path, video_backend=FakeVideoBackend())
    by_name = {Path(p.path).name: p.id for p in scan.photos}

    with store.connect(db_path) as db:
        for name, vec in (
            ("mom_beach.jpg", [1.0, 0.0, 0.0, 0.0]),
            ("mom_city.jpg", [1.0, 0.0, 0.0, 0.0]),
            ("other_beach.jpg", [0.0, 1.0, 0.0, 0.0]),
        ):
            store.replace_photo_faces(
                db,
                by_name[name],
                [((1.0, 2.0, 20.0, 22.0), semantic.pack_f32(vec), 4, 0.9)],
                model_kind="fake-face/1",
                computed_at="now",
            )
        assert persons.cluster_faces(db) == 2
        clusters = store.list_person_clusters(db)
        mom_cluster = next(cluster for cluster in clusters if cluster.photo_count == 2)
        store.rename_person_cluster(db, mom_cluster.id, "妈妈")
        db.commit()

    encoder = FakeSemanticEncoder(available=True)
    semantic.index_semantic(
        db_path, encoder=encoder, video_backend=FakeVideoBackend(), stages=("photos",)
    )

    report = semantic.search_library(db_path, query="妈妈 海边", encoder=encoder)
    assert report.parsed.person_filter == "妈妈"
    assert report.parsed.place_filter is None
    assert report.parsed.semantic_query == "海边"
    assert [hit.photo_id for hit in report.hits] == [by_name["mom_beach.jpg"]]
    hit = report.hits[0]
    assert hit.persons == ("妈妈",)
    assert hit.match_sources == ("vector",)
    assert hit.matched_objects == ()

    # 仅按人物名查询：无语义词也能直接返回该人物全部照片
    person_only = semantic.search_library(db_path, query="妈妈", encoder=encoder)
    assert person_only.parsed.person_filter == "妈妈"
    assert person_only.parsed.semantic_query == ""
    assert {item.photo_id for item in person_only.hits} == {
        by_name["mom_beach.jpg"],
        by_name["mom_city.jpg"],
    }
    assert person_only.total == 2
    assert all(item.persons == ("妈妈",) for item in person_only.hits)
    assert all("person" in item.match_sources for item in person_only.hits)
    assert by_name["other_beach.jpg"] not in {item.photo_id for item in person_only.hits}


def test_search_library_object_signal_and_unavailable_fallback(tmp_path: Path) -> None:
    folder = tmp_path / "objects-search"
    folder.mkdir()
    _write_jpeg(folder / "cat.jpg", (240, 10, 10))
    _write_jpeg(folder / "dog.jpg", (10, 240, 10))
    db_path = tmp_path / "objects-search.sqlite"
    scan = index.scan_folder(folder, db_path, video_backend=FakeVideoBackend())
    by_name = {Path(p.path).name: p.id for p in scan.photos}
    encoder = FakeSemanticEncoder(available=True)
    semantic.index_semantic(
        db_path, encoder=encoder, video_backend=FakeVideoBackend(), stages=("photos",)
    )

    with store.connect(db_path) as db:
        store.replace_photo_objects(
            db,
            by_name["cat.jpg"],
            [("cat", "猫", 0.95, (1.0, 1.0, 20.0, 20.0))],
            model_kind="fake-yolo/1",
            computed_at="now",
        )
        store.replace_photo_objects(
            db,
            by_name["dog.jpg"],
            [("dog", "狗", 0.90, (1.0, 1.0, 20.0, 20.0))],
            model_kind="fake-yolo/1",
            computed_at="now",
        )
        db.commit()

    strict = semantic.search_library(
        db_path, query="猫", encoder=encoder, min_score=0.999
    )
    assert [hit.photo_id for hit in strict.hits] == [by_name["cat.jpg"]]
    cat_hit = strict.hits[0]
    assert cat_hit.match_sources == ("object",)
    assert cat_hit.matched_objects == ("猫",)
    assert cat_hit.score is None
    assert strict.filtered_low_score_count == 1

    # 语义模型不可用时，物体标签命中仍作为降级信号返回
    unavailable = semantic.search_library(
        db_path, query="猫", encoder=FakeSemanticEncoder(available=False)
    )
    assert [hit.photo_id for hit in unavailable.hits] == [by_name["cat.jpg"]]
    assert unavailable.hits[0].match_sources == ("object",)
    assert unavailable.hits[0].matched_objects == ("猫",)
