"""普通视频支持、伴生绑定、混合分组、兼容转码缓存与安全隔离单测（零真实 ffmpeg）。"""

from __future__ import annotations

import io
import sqlite3
import subprocess
import threading
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path

import pytest
from PIL import Image

from cull import cluster, decisions, embed, group, index, quarantine, scores, thumbs, video
from cull.cluster import PhotoFact, TakenAt
from fixtures.make_library import LibraryManifest

_FAKE_JPEG = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xd9"
_FAKE_MP4 = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom" + b"\xab" * 128


class FakeVideoBackend:
    """测试专用视频后端：完全离线、零子进程、可统计调用次数与模拟失败/取消。"""

    def __init__(
        self,
        *,
        available: bool = True,
        meta_by_name: dict[str, video.VideoMeta] | None = None,
        corrupt_names: set[str] | None = None,
    ) -> None:
        self.available = available
        self.meta_by_name = meta_by_name or {}
        self.corrupt_names = corrupt_names or set()
        self.probe_calls: list[str] = []
        self.poster_calls: list[tuple[str, int]] = []
        self.filmstrip_calls: list[tuple[str, int | None, int, int]] = []
        self.transcode_calls: list[tuple[str, int | None]] = []

    def is_available(self) -> bool:
        return self.available

    def probe(self, path: Path) -> video.VideoMeta:
        if not self.available:
            raise video.VideoUnavailableError("unavailable")
        self.probe_calls.append(path.name)
        if path.name in self.corrupt_names:
            raise video.UnreadableVideoError("corrupt-video", "bad stream")
        if path.name in self.meta_by_name:
            return self.meta_by_name[path.name]
        return video.VideoMeta(
            width=1920,
            height=1080,
            duration_ms=12_500,
            codec="hevc",
            device="Apple|iPhone 15 Pro|",
            taken=TakenAt(local=datetime(2026, 3, 3, 9, 15, 0), offset="+08:00"),
            fps=30.0,
            hdr_format="hlg",
            has_audio=True,
        )

    def extract_poster(self, path: Path, size: int) -> bytes:
        if not self.available:
            raise video.VideoUnavailableError("unavailable")
        self.poster_calls.append((path.name, size))
        if path.name in self.corrupt_names:
            raise video.UnreadableVideoError("corrupt-video")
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
        if path.name in self.corrupt_names:
            raise video.UnreadableVideoError("corrupt-video")
        buf = io.BytesIO()
        Image.new("RGB", (max(1, frames) * height, height), (40, 80, 120)).save(
            buf, format="JPEG", quality=85
        )
        return buf.getvalue()

    def transcode_h264(
        self,
        source: Path,
        dest: Path,
        *,
        duration_ms: int | None = None,
        on_progress: Callable[[int, int], None] | None = None,
        cancel_event: threading.Event | None = None,
    ) -> None:
        if not self.available:
            raise video.VideoUnavailableError("unavailable")
        if cancel_event is not None and cancel_event.is_set():
            raise video.TranscodeCancelledError("cancelled")
        self.transcode_calls.append((source.name, duration_ms))
        if source.name in self.corrupt_names:
            raise video.UnreadableVideoError("transcode-failed")
        if on_progress is not None and duration_ms:
            on_progress(duration_ms // 2, duration_ms)
            on_progress(duration_ms, duration_ms)
        dest.parent.mkdir(parents=True, exist_ok=True)
        part = dest.with_suffix(".part.mp4")
        part.write_bytes(_FAKE_MP4)
        part.replace(dest)

    def trim_copy(
        self, source: Path, dest: Path, *, start_ms: int, end_ms: int
    ) -> video.TrimCopyResult:
        if not self.available:
            raise video.VideoUnavailableError("unavailable")
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(_FAKE_MP4)
        return video.TrimCopyResult(
            output_path=dest,
            duration_ms=end_ms - start_ms,
            size_bytes=len(_FAKE_MP4),
            width=1920,
            height=1080,
            codec="hevc",
            actual_start_ms=start_ms,
            actual_end_ms=end_ms,
            device="Apple|iPhone 15 Pro|",
            taken=None,
        )


class _DummyEmbedder:
    kind = "dummy/1"
    dim = 4

    def encode_batch(self, images: Sequence[Image.Image]) -> list[tuple[float, ...]]:
        return [(1.0, 0.0, 0.0, 0.0) for _ in images]


def _frame(library: LibraryManifest) -> bytes:
    return library.by_group("scene-01")[0].path.read_bytes()


def test_parse_ffmpeg_probe_handles_metadata_rotation_and_errors() -> None:
    stderr = """
    Input #0, mov,mp4,m4a,3gp,3g2,mj2, from 'IMG_1001.MOV':
      Metadata:
        creation_time   : 2026-03-03T09:15:00.250000Z
        com.apple.quicktime.make: Apple
        com.apple.quicktime.model: iPhone 15 Pro
      Duration: 00:01:05.50, start: 0.000000, bitrate: 14000 kb/s
      Stream #0:0[0x1](und): Video: hevc (Main 10), yuv420p10le, 1920x1080, 30 fps
        Side data:
          displaymatrix: rotation of -90.00 degrees
    """
    meta = video.parse_ffmpeg_probe(stderr)
    assert meta.duration_ms == 65_500
    assert meta.codec == "hevc"
    assert (meta.width, meta.height) == (1080, 1920), "90 度旋转应互换宽高"
    assert meta.device == "Apple|iPhone 15 Pro|"
    assert meta.taken is not None
    assert meta.taken.local == datetime(2026, 3, 3, 9, 15, 0)
    assert meta.taken.offset == "+00:00"
    assert meta.taken.subsec == "250000"
    assert meta.taken.subsec_known is True

    with pytest.raises(video.UnreadableVideoError):
        video.parse_ffmpeg_probe("Invalid data found when processing input")


def test_parse_ffmpeg_probe_prefers_apple_quicktime_creationdate_over_utc() -> None:
    """iPhone .mov 同时存在 UTC creation_time 与带时区 creationdate 时，优先取本地墙钟时间。"""
    stderr = """
    Input #0, mov,mp4,m4a,3gp,3g2,mj2, from '4009AC16.mov':
      Metadata:
        creation_time   : 2025-11-09T08:23:47.000000Z
        com.apple.quicktime.make: Apple
        com.apple.quicktime.model: iPhone 17 Pro Max
        com.apple.quicktime.creationdate: 2025-11-09T16:23:47+0800
      Duration: 00:00:05.90, start: 0.000000, bitrate: 28477 kb/s
      Stream #0:0[0x1](und): Video: hevc (Main 10), yuv420p10le, 3840x2160, 30 fps
    """
    meta = video.parse_ffmpeg_probe(stderr)
    assert meta.taken is not None
    assert meta.taken.local == datetime(2025, 11, 9, 16, 23, 47)
    assert meta.taken.offset == "+08:00"
    assert meta.taken.utc == datetime(2025, 11, 9, 8, 23, 47, tzinfo=UTC)


def test_parse_ffmpeg_probe_iphone_hlg_profile_84_wins_over_dovi() -> None:
    stderr = (
        "\n"
        "    Input #0, mov,mp4,m4a,3gp,3g2,mj2, from 'IMG_0001.MOV':\n"
        "      Metadata:\n"
        "        com.apple.quicktime.make: Apple\n"
        "        com.apple.quicktime.model: iPhone 16 Pro\n"
        "      Duration: 00:00:12.34, start: 0.000000, bitrate: 50000 kb/s\n"
        "      Stream #0:0[0x1](und): Video: hevc (Main 10), "
        "yuv420p10le(tv, bt2020nc/bt2020/arib-std-b67), 3840x2160, 59.94 fps\n"
        "        Metadata:\n"
        "          vendor_id       : [0][0][0][0]\n"
        "        Side data:\n"
        "          DOVI configuration record: version: 1.0, profile: 8, level: 4, "
        "rpu flag: 1, el flag: 0, bl flag: 1, compatibility id: 4\n"
        "      Stream #0:1[0x2](und): Audio: aac (LC) (mp4a / 0x6134706D), "
        "48000 Hz, stereo, fltp, 192 kb/s\n"
        "    \n"
    )
    meta = video.parse_ffmpeg_probe(stderr)
    assert meta.fps == 59.94
    assert meta.hdr_format == "hlg"
    assert meta.has_audio is True


def test_parse_ffmpeg_probe_hdr10_pq_and_silent_video() -> None:
    stderr = (
        "\n"
        "    Input #0, mov,mp4,m4a,3gp,3g2,mj2, from 'HDR10.mp4':\n"
        "      Duration: 00:00:08.00, start: 0.000000, bitrate: 18000 kb/s\n"
        "      Stream #0:0[0x1](und): Video: hevc (Main 10), "
        "yuv420p10le(tv, bt2020nc/bt2020/smpte2084), 3840x2160, 23.976 fps\n"
        "        Side data:\n"
        "          Mastering Display Metadata, luminance: min: 0.0050 cd/m2, "
        "max: 1000 cd/m2\n"
        "    \n"
    )
    meta = video.parse_ffmpeg_probe(stderr)
    assert meta.fps == 23.976
    assert meta.hdr_format == "pq"
    assert meta.has_audio is False


def test_parse_ffmpeg_probe_dovi_without_hlg_is_dovi() -> None:
    stderr = (
        "\n"
        "    Input #0, mov,mp4,m4a,3gp,3g2,mj2, from 'dovi.mp4':\n"
        "      Duration: 00:00:04.00, start: 0.000000, bitrate: 30000 kb/s\n"
        "      Stream #0:0[0x1](und): Video: hevc (Main 10), yuv420p10le, "
        "3840x2160, 25 fps\n"
        "        Side data:\n"
        "          DOVI configuration record: version: 1.0, profile: 5, level: 6, "
        "rpu flag: 1, el flag: 0, bl flag: 1, compatibility id: 1\n"
        "    \n"
    )
    meta = video.parse_ffmpeg_probe(stderr)
    assert meta.fps == 25.0
    assert meta.hdr_format == "dovi"
    assert meta.has_audio is False

    dvhe_stderr = """
    Input #0, mov,mp4,m4a,3gp,3g2,mj2, from 'dvhe.mp4':
      Duration: 00:00:04.00, start: 0.000000, bitrate: 30000 kb/s
      Stream #0:0[0x1](und): Video: hevc (Main 10), dvhe.05.06, 3840x2160, 30 fps
    """
    assert video.parse_ffmpeg_probe(dvhe_stderr).hdr_format == "dovi"


def test_parse_ffmpeg_probe_sdr_audio_and_invalid_fps() -> None:
    stderr = """
    Input #0, mov,mp4,m4a,3gp,3g2,mj2, from 'sdr.mp4':
      Duration: 00:00:05.00, start: 0.000000, bitrate: 2000 kb/s
      Stream #0:0[0x1](und): Video: h264 (High), yuv420p, 1920x1080, 29.97 fps
      Stream #0:1[0x2](und): Audio: aac (LC), 44100 Hz, stereo, fltp, 128 kb/s
    """
    meta = video.parse_ffmpeg_probe(stderr)
    assert meta.fps == 29.97
    assert meta.hdr_format == "sdr"
    assert meta.has_audio is True

    zero_fps = """
    Input #0, mov,mp4,m4a,3gp,3g2,mj2, from 'weird.mp4':
      Duration: 00:00:02.00, start: 0.000000, bitrate: 1000 kb/s
      Stream #0:0[0x1](und): Video: h264, yuv420p, 1280x720, 0 fps
    """
    weird = video.parse_ffmpeg_probe(zero_fps)
    assert weird.fps is None
    assert weird.hdr_format == "sdr"
    assert weird.has_audio is False


def test_parse_ffmpeg_probe_without_video_stream_returns_none_tech_fields() -> None:
    stderr = """
    Input #0, mov,mp4,m4a,3gp,3g2,mj2, from 'audio-only.m4a':
      Duration: 00:00:03.00, start: 0.000000, bitrate: 128 kb/s
      Stream #0:0[0x1](und): Audio: aac (LC), 44100 Hz, stereo, fltp, 128 kb/s
    """
    meta = video.parse_ffmpeg_probe(stderr)
    assert meta.fps is None
    assert meta.hdr_format is None
    assert meta.has_audio is None


def test_scale_filter_caps_long_videos_at_720p() -> None:
    short_vf = video._scale_filter_for_transcode(30_000)
    long_vf = video._scale_filter_for_transcode(90_000)
    assert "720" not in short_vf
    assert "720" in long_vf


def test_scan_separates_live_photo_from_standalone_video_and_binds_video_companions(
    library: LibraryManifest, tmp_path: Path
) -> None:
    folder = tmp_path / "mixed"
    folder.mkdir()
    (folder / "IMG_1000.JPG").write_bytes(_frame(library))
    (folder / "IMG_1000.MOV").write_bytes(b"live-motion-bytes")
    (folder / "IMG_2000.MOV").write_bytes(b"standalone-video-bytes")
    (folder / "IMG_E2000.MOV").write_bytes(b"edited-video-bytes")
    (folder / "IMG_2000.AAE").write_bytes(b"<?xml version='1.0'?>")
    (folder / "clip.mp4").write_bytes(b"mp4-bytes")

    backend = FakeVideoBackend()
    db = tmp_path / "cull.sqlite"
    report = index.scan_folder(folder, db, video_backend=backend)

    assert report.exit_code == 0
    assert report.excluded.videos == 0
    by_name = {Path(p.path).name: p for p in report.photos}
    assert set(by_name) == {"IMG_1000.JPG", "IMG_2000.MOV", "clip.mp4"}
    assert by_name["IMG_1000.JPG"].media_kind == "photo"
    assert by_name["IMG_2000.MOV"].media_kind == "video"
    assert by_name["IMG_2000.MOV"].duration_ms == 12_500
    assert by_name["IMG_2000.MOV"].video_codec == "hevc"
    assert by_name["clip.mp4"].media_kind == "video"

    with sqlite3.connect(db) as conn:
        comps = conn.execute(
            "SELECT c.kind, c.path, p.path FROM companion c JOIN photo p ON p.id = c.photo_id"
            " ORDER BY c.path"
        ).fetchall()
    assert [(k, Path(cp).name, Path(pp).name) for k, cp, pp in comps] == [
        ("live-photo", "IMG_1000.MOV", "IMG_1000.JPG"),
        ("edit-record", "IMG_2000.AAE", "IMG_2000.MOV"),
        ("edited-render", "IMG_E2000.MOV", "IMG_2000.MOV"),
    ]

    # 二次增量扫描：不重复 probe 也不重复 hash
    backend.probe_calls.clear()
    second = index.scan_folder(folder, db, video_backend=backend)
    assert second.stats.hashed == 0
    assert second.stats.unchanged == 3
    assert backend.probe_calls == []


def test_scan_degrades_gracefully_without_video_extra_and_enriches_once_available(
    tmp_path: Path,
) -> None:
    folder = tmp_path / "videos-only"
    folder.mkdir()
    clip = folder / "trip.mp4"
    clip.write_bytes(b"video-content")
    db = tmp_path / "cull.sqlite"

    unavailable = FakeVideoBackend(available=False)
    first = index.scan_folder(folder, db, video_backend=unavailable)
    assert first.exit_code == 0
    assert len(first.photos) == 1
    assert first.photos[0].media_kind == "video"
    assert first.photos[0].duration_ms is None
    assert first.photos[0].taken_local is not None, "无扩展时拍摄时间回退到 mtime"

    # 仍无扩展时重扫：增量复用
    second = index.scan_folder(folder, db, video_backend=unavailable)
    assert second.stats.unchanged == 1
    assert second.stats.hashed == 0

    # 安装扩展后重扫：自动补齐元数据
    available = FakeVideoBackend(available=True)
    third = index.scan_folder(folder, db, video_backend=available)
    assert third.stats.hashed == 1
    assert third.photos[0].duration_ms == 12_500
    assert third.photos[0].video_codec == "hevc"


def test_corrupt_video_is_skipped_and_returns_partial(tmp_path: Path) -> None:
    folder = tmp_path / "broken"
    folder.mkdir()
    (folder / "broken.mov").write_bytes(b"not-a-valid-mov")
    db = tmp_path / "cull.sqlite"

    backend = FakeVideoBackend(corrupt_names={"broken.mov"})
    report = index.scan_folder(folder, db, video_backend=backend)

    assert report.exit_code == index.PARTIAL
    assert len(report.photos) == 0
    assert len(report.skipped) == 1
    assert report.skipped[0].reason == "corrupt-video"


def test_rate_and_embed_skip_videos_while_l0_allows_mixed_groups_and_visual_skips_videos(
    library: LibraryManifest, tmp_path: Path
) -> None:
    folder = tmp_path / "pipeline"
    folder.mkdir()
    (folder / "shot.jpg").write_bytes(_frame(library))
    (folder / "clip.mov").write_bytes(b"video-bytes")
    db = tmp_path / "cull.sqlite"

    # 让照片与视频同设备同时间窗，验证 L0 允许混组
    photo_facts = index.scan_folder(folder, db, video_backend=FakeVideoBackend())
    photo_item = next(p for p in photo_facts.photos if p.media_kind == "photo")
    backend = FakeVideoBackend(
        meta_by_name={
            "clip.mov": video.VideoMeta(
                width=1920,
                height=1080,
                duration_ms=5000,
                codec="h264",
                device=photo_item.device_key,
                taken=TakenAt.from_stored(
                    photo_item.taken_local,
                    photo_item.taken_offset,
                    photo_item.subsec,
                    photo_item.subsec_known,
                ),
            )
        }
    )
    db2 = tmp_path / "cull2.sqlite"
    index.scan_folder(folder, db2, video_backend=backend)

    rate_report = scores.run(db2)
    assert rate_report.photos == 1
    assert rate_report.computed == 1

    embed_report = embed.embed_library(db2, embedder=_DummyEmbedder())
    assert embed_report.photos == 1
    assert embed_report.computed == 1

    group_report = group.rebuild(db2, window_s=10, mode="auto")
    assert group_report.clusters == 1
    assert group_report.photos == 2

    # 纯函数验证：L1 pHash 与 L2b 视觉聚类跳过视频
    facts = [
        PhotoFact(
            id=1,
            device_key="cam-a",
            taken=TakenAt(datetime(2026, 1, 1, 10, 0, 0)),
            media_kind="photo",
        ),
        PhotoFact(
            id=2,
            device_key="cam-a",
            taken=TakenAt(datetime(2026, 1, 1, 10, 5, 0)),
            media_kind="photo",
        ),
        PhotoFact(
            id=3,
            device_key="cam-a",
            taken=TakenAt(datetime(2026, 1, 1, 10, 10, 0)),
            media_kind="video",
        ),
    ]
    clusters = cluster.group_photos_hybrid(
        facts,
        config=cluster.GroupConfig(mode="visual", phash_threshold=8, visual_threshold=0.8),
        phashes={1: 0, 2: 0, 3: 0},
        embeddings={1: (1.0, 0.0), 2: (1.0, 0.0), 3: (1.0, 0.0)},
    )
    reasons = {tuple(m.id for m in c.members): c.reason for c in clusters}
    assert reasons[(1, 2)] == "near-duplicate"
    assert reasons[(3,)] == "time-window"


def test_standalone_video_and_companions_quarantine_and_restore_atomically(
    tmp_path: Path,
) -> None:
    folder = tmp_path / "quarantine-video"
    folder.mkdir()
    main_vid = folder / "IMG_3000.MOV"
    edited_vid = folder / "IMG_E3000.MOV"
    aae = folder / "IMG_3000.AAE"
    main_vid.write_bytes(b"main-video")
    edited_vid.write_bytes(b"edited-video")
    aae.write_bytes(b"<plist/>")

    db = tmp_path / "cull.sqlite"
    report = index.scan_folder(folder, db, video_backend=FakeVideoBackend())
    vid_id = report.photos[0].id
    decisions.record(db, vid_id, decisions.DROP)

    purged = quarantine.purge(db, apply=True)
    assert purged.moved == 1
    assert not main_vid.exists()
    assert not edited_vid.exists()
    assert not aae.exists()

    assert purged.batch_id is not None
    restored = quarantine.restore(db, batch_id=purged.batch_id)
    assert restored.restored == 1
    assert main_vid.exists()
    assert edited_vid.exists()
    assert aae.exists()


def test_transcode_cache_idempotency_progress_cancel_and_poster_dispatch(tmp_path: Path) -> None:
    src = tmp_path / "sample.mov"
    src.write_bytes(b"raw-hevc-video")

    backend = FakeVideoBackend()
    cache = video.VideoTranscodeCache(tmp_path / "video_cache", backend=backend)

    # 取消事件生效
    cancel = threading.Event()
    cancel.set()
    with pytest.raises(video.TranscodeCancelledError):
        cache.get_or_transcode(src, duration_ms=10_000, cancel_event=cancel)

    # 正常转码 + 进度回调 + 二次命中缓存
    ticks: list[tuple[int, int]] = []
    out1 = cache.get_or_transcode(
        src, duration_ms=10_000, on_progress=lambda d, t: ticks.append((d, t))
    )
    assert out1.is_file()
    assert out1.read_bytes() == _FAKE_MP4
    assert ticks == [(5_000, 10_000), (10_000, 10_000)]
    assert len(backend.transcode_calls) == 1

    out2 = cache.get_or_transcode(src, duration_ms=10_000)
    assert out2 == out1
    assert len(backend.transcode_calls) == 1, "二次请求必须命中磁盘缓存"

    # ThumbnailCache 按 media_kind 分派到 video.render_poster
    tcache = thumbs.ThumbnailCache(tmp_path / "thumbs", video_backend=backend)
    poster = tcache.get(1, src, 320, media_kind="video")
    assert poster == _FAKE_JPEG
    assert backend.poster_calls == [("sample.mov", 320)]


def _test_jpeg(
    color: tuple[int, int, int] = (40, 80, 120), size: tuple[int, int] = (128, 72)
) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="JPEG", quality=85)
    return buf.getvalue()


def test_filmstrip_multinput_command_uses_keyframe_seeks_and_no_fps(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    clip = tmp_path / "clip.mov"
    clip.write_bytes(b"video")
    jpeg = _test_jpeg()
    calls: list[tuple[list[str], dict[str, object]]] = []

    def fake_run(
        cmd: list[str], **kwargs: object
    ) -> subprocess.CompletedProcess[bytes]:
        calls.append((cmd, kwargs))
        return subprocess.CompletedProcess(cmd, 0, stdout=jpeg, stderr=b"")

    monkeypatch.setattr(video.FfmpegVideoBackend, "is_available", lambda self: True)
    monkeypatch.setattr(video, "_ffmpeg_executable", lambda: "ffmpeg")
    monkeypatch.setattr(video.subprocess, "run", fake_run)

    result = video.FfmpegVideoBackend().extract_filmstrip(clip, duration_ms=12_000)

    assert result == jpeg
    assert len(calls) == 1
    cmd, kwargs = calls[0]
    assert kwargs["timeout"] == 30
    assert "fps=" not in " ".join(cmd)
    assert cmd.count("-noaccurate_seek") == 12
    assert cmd.count("-ss") == 12
    assert cmd.count("-an") == 12
    assert cmd.count("-sn") == 12
    assert cmd.count("-dn") == 12
    assert cmd.count("-i") == 12
    ss_positions = [idx for idx, token in enumerate(cmd) if token == "-ss"]
    i_positions = [idx for idx, token in enumerate(cmd) if token == "-i"]
    for ss_pos, i_pos in zip(ss_positions, i_positions, strict=True):
        assert ss_pos < i_pos
    ss_values = [cmd[idx + 1] for idx in ss_positions]
    assert ss_values[0] == "0.500"
    assert ss_values[-1] == "11.500"
    filter_complex = cmd[cmd.index("-filter_complex") + 1]
    assert filter_complex.count("scale=-2:72,setsar=1") == 12
    for index_value in range(12):
        assert (
            f"[{index_value}:v]scale=-2:72,setsar=1[v{index_value}]"
            in filter_complex
        )
    assert filter_complex.endswith("hstack=inputs=12[out]")
    assert cmd[cmd.index("-map") + 1] == "[out]"
    assert cmd[cmd.index("-frames:v") + 1] == "1"
    assert cmd[cmd.index("-q:v") + 1] == "6"

    # 不可用时必须在任何子进程之前报 VideoUnavailableError（P0）
    calls.clear()
    monkeypatch.setattr(video.FfmpegVideoBackend, "is_available", lambda self: False)
    with pytest.raises(video.VideoUnavailableError):
        video.FfmpegVideoBackend().extract_filmstrip(clip, duration_ms=5_000)
    assert calls == []


def test_filmstrip_falls_back_to_single_frame_and_errors_when_both_fail(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    clip = tmp_path / "clip.mov"
    clip.write_bytes(b"video")
    jpeg = _test_jpeg()
    calls: list[tuple[list[str], dict[str, object]]] = []

    def fallback_run(
        cmd: list[str], **kwargs: object
    ) -> subprocess.CompletedProcess[bytes]:
        calls.append((cmd, kwargs))
        if len(calls) == 1:
            return subprocess.CompletedProcess(cmd, 1, stdout=b"", stderr=b"multi failed")
        return subprocess.CompletedProcess(cmd, 0, stdout=jpeg, stderr=b"")

    monkeypatch.setattr(video.FfmpegVideoBackend, "is_available", lambda self: True)
    monkeypatch.setattr(video, "_ffmpeg_executable", lambda: "ffmpeg")
    monkeypatch.setattr(video.subprocess, "run", fallback_run)

    result = video.FfmpegVideoBackend().extract_filmstrip(clip, duration_ms=12_000)

    assert result == jpeg
    assert len(calls) == 2
    fallback_cmd, fallback_kwargs = calls[1]
    assert fallback_kwargs["timeout"] == 30
    assert fallback_cmd.count("-i") == 1
    assert fallback_cmd[fallback_cmd.index("-ss") + 1] == "0"
    assert fallback_cmd[fallback_cmd.index("-vf") + 1] == "scale=-2:72,setsar=1"
    assert "-noaccurate_seek" in fallback_cmd
    assert "fps=" not in " ".join(fallback_cmd)

    # frame_budget == 1 直接走单帧首帧抽取
    calls.clear()

    def ok_run(
        cmd: list[str], **kwargs: object
    ) -> subprocess.CompletedProcess[bytes]:
        calls.append((cmd, kwargs))
        return subprocess.CompletedProcess(cmd, 0, stdout=jpeg, stderr=b"")

    monkeypatch.setattr(video.subprocess, "run", ok_run)
    single = video.FfmpegVideoBackend().extract_filmstrip(
        clip, duration_ms=12_000, frames=1
    )
    assert single == jpeg
    assert len(calls) == 1
    assert calls[0][0].count("-i") == 1

    # 两次都失败时抛出 filmstrip-failed
    calls.clear()

    def fail_run(
        cmd: list[str], **kwargs: object
    ) -> subprocess.CompletedProcess[bytes]:
        calls.append((cmd, kwargs))
        return subprocess.CompletedProcess(cmd, 1, stdout=b"", stderr=b"boom")

    monkeypatch.setattr(video.subprocess, "run", fail_run)
    with pytest.raises(video.UnreadableVideoError) as exc_info:
        video.FfmpegVideoBackend().extract_filmstrip(clip, duration_ms=12_000)
    assert len(calls) == 2
    assert getattr(exc_info.value, "reason", None) == "filmstrip-failed"


def test_filmstrip_cache_writes_atomically_and_hits_without_backend(
    tmp_path: Path,
) -> None:
    source = tmp_path / "clip.mov"
    source.write_bytes(b"raw-video")
    backend = FakeVideoBackend()
    cache_dir = tmp_path / "thumbs"
    digest = "ab" * 32

    first = thumbs.get_or_create_filmstrip(
        cache_dir,
        digest,
        source,
        backend=backend,
        duration_ms=12_500,
    )
    expected = cache_dir / "filmstrip" / digest[:2] / f"{digest}.jpg"
    assert first == expected
    assert expected.is_file()
    assert not expected.with_name(f"{expected.name}.part").exists()
    with Image.open(io.BytesIO(expected.read_bytes())) as opened:
        assert opened.format == "JPEG"
    assert backend.filmstrip_calls == [("clip.mov", 12_500, 12, 72)]

    second = thumbs.get_or_create_filmstrip(
        cache_dir,
        digest,
        source,
        backend=backend,
        duration_ms=12_500,
    )
    assert second == expected
    assert len(backend.filmstrip_calls) == 1, "二次读取必须命中磁盘缓存"

    custom = thumbs.get_or_create_filmstrip(
        cache_dir,
        digest,
        source,
        backend=backend,
        duration_ms=12_500,
        frames=8,
        height=48,
    )
    assert custom == cache_dir / "filmstrip" / digest[:2] / f"{digest}_8x48.jpg"
    assert len(backend.filmstrip_calls) == 2


def test_extract_keyframes_videotoolbox_fallback(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    clip = tmp_path / "clip.mov"
    clip.write_bytes(b"video")
    frame_a = _test_jpeg((240, 10, 10))
    frame_b = _test_jpeg((10, 240, 10))
    stream = frame_a + frame_b
    calls: list[list[str]] = []
    probe_calls = 0
    hw_mode = {"nonzero": True}

    def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[bytes]:
        nonlocal probe_calls
        calls.append(list(cmd))
        if "-hwaccels" in cmd:
            probe_calls += 1
            return subprocess.CompletedProcess(
                cmd, 0, stdout=b"Hardware acceleration methods:\nvideotoolbox\n", stderr=b""
            )
        if "-hwaccel" in cmd:
            if hw_mode["nonzero"]:
                hw_mode["nonzero"] = False
                return subprocess.CompletedProcess(cmd, 1, stdout=b"", stderr=b"hw failed")
            return subprocess.CompletedProcess(cmd, 0, stdout=b"", stderr=b"hw empty")
        return subprocess.CompletedProcess(cmd, 0, stdout=stream, stderr=b"")

    monkeypatch.setattr(video.FfmpegVideoBackend, "is_available", lambda self: True)
    monkeypatch.setattr(video, "_ffmpeg_executable", lambda: "ffmpeg")
    monkeypatch.setattr(video.sys, "platform", "darwin")
    monkeypatch.setattr(video.subprocess, "run", fake_run)
    video.clear_hwaccel_cache()
    try:
        result = video.FfmpegVideoBackend().extract_keyframes(clip, duration_ms=4_000)
        assert [offset for offset, _ in result] == [0, 2_000]
        hw_cmds = [cmd for cmd in calls if "-hwaccel" in cmd]
        assert len(hw_cmds) == 1
        hw_cmd = hw_cmds[0]
        assert hw_cmd[hw_cmd.index("-hwaccel") + 1] == "videotoolbox"
        assert hw_cmd.index("-hwaccel") < hw_cmd.index("-i")
        software_cmds = [
            cmd for cmd in calls if "-hwaccels" not in cmd and "-hwaccel" not in cmd
        ]
        assert software_cmds
        assert all("-hwaccel" not in cmd for cmd in software_cmds)

        # 第二次：缓存探测结果不再调用 -hwaccels；硬解返回 0 帧仍回落软件解码
        calls.clear()
        result2 = video.FfmpegVideoBackend().extract_keyframes(clip, duration_ms=4_000)
        assert [offset for offset, _ in result2] == [0, 2_000]
        assert probe_calls == 1
        assert not any("-hwaccels" in cmd for cmd in calls)
        assert any("-hwaccel" in cmd for cmd in calls)
        assert any(
            "-hwaccel" not in cmd and "-hwaccels" not in cmd for cmd in calls
        )
    finally:
        video.clear_hwaccel_cache()


def test_trim_copy_command_preserves_quicktime_metadata_tags(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """无损裁剪命令必须保留自定义 QuickTime metadata（v0.5.1 Track A）。"""
    source = tmp_path / "IMG_0001.MOV"
    source.write_bytes(b"source-video")
    dest = tmp_path / "IMG_0001_trim.MOV"
    calls: list[list[str]] = []

    def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(list(cmd))
        if "-ss" in cmd:
            Path(cmd[-1]).write_bytes(b"trimmed-video")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        stderr = (
            "Duration: 00:00:05.02, start: 0.000000, bitrate: 0 kb/s\n"
            "  Stream #0:0[0x1](und): Video: hevc (Main 10), yuv420p10le, 3840x2160\n"
            "    com.apple.quicktime.creationdate: 2026-08-30T14:57:42+0800\n"
        )
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr=stderr)

    monkeypatch.setattr(video.FfmpegVideoBackend, "is_available", lambda self: True)
    monkeypatch.setattr(video, "_ffmpeg_executable", lambda: "ffmpeg")
    monkeypatch.setattr(video.subprocess, "run", fake_run)

    result = video.FfmpegVideoBackend().trim_copy(
        source, dest, start_ms=1_000, end_ms=6_000
    )

    trim_cmd = calls[0]
    assert trim_cmd.count("-map_metadata") == 1
    assert trim_cmd[trim_cmd.index("-map_metadata") + 1] == "0"
    movflags = trim_cmd[trim_cmd.index("-movflags") + 1]
    flags = set(movflags.lstrip("+").split("+"))
    assert {"faststart", "use_metadata_tags"} <= flags
    # 结构 tag 必须显式清空，否则 use_metadata_tags 会把 ftyp/mvhd 字段重复写成 mdta
    for structural in ("major_brand=", "minor_version=", "compatible_brands="):
        assert structural in trim_cmd
    assert result.taken == "2026-08-30T14:57:42"
    assert result.duration_ms == 5_020
