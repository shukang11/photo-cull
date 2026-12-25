"""视频元数据探测、封面抽帧与按需 H.264 兼容转码缓存。

设计纪律：
* 不 import ``sqlite3``、``cull.store``、``fastapi``，只知道路径、字节与 ``TakenAt``。
* 可选依赖 ``imageio_ffmpeg`` 延迟导入：未安装 ``video`` 扩展时只报告不可用并优雅降级。
* 所有外部 ffmpeg 子进程藏在 ``VideoBackend`` 协议后：单测注入假实现，零真实 ffmpeg（P0）。
* 绝不调用 ``unlink`` / ``remove`` / ``rmtree``（P2 静态护栏）：转码写 ``.part.mp4`` 后原子替换。
"""

from __future__ import annotations

import hashlib
import importlib.util
import io
import re
import subprocess
import sys
import threading
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Final, Literal, Protocol

from PIL import Image

from cull.cluster import TakenAt

VIDEO_SUFFIXES: Final = frozenset({".mov", ".mp4", ".m4v"})
VIDEO_MIME_TYPES: Final[dict[str, str]] = {
    ".mov": "video/quicktime",
    ".mp4": "video/mp4",
    ".m4v": "video/mp4",
}
LONG_VIDEO_THRESHOLD_MS: Final = 60_000
DEFAULT_MAX_KEYFRAMES: Final = 40
_KEYFRAME_MAX_EDGE: Final = 384
INSTALL_VIDEO_CMD: Final = "uv sync"

_DURATION_RE = re.compile(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)")
_VIDEO_STREAM_RE = re.compile(r"Stream\s+#\d+:\d+[^:]*:\s*Video:\s*([a-zA-Z0-9_+-]+)(.*)")
_DIM_RE = re.compile(r"(?:^|[\s,])(\d{2,5})x(\d{2,5})(?:[\s,\[]|$)")
_ROTATE_RE = re.compile(r"(?:rotate\s*:\s*(-?\d+)|rotation of\s+(-?\d+(?:\.\d+)?))")
_APPLE_CREATION_DATE_RE = re.compile(
    r"com\.apple\.quicktime\.creationdate\s*:\s*([0-9T:\-+Z.]+)", re.IGNORECASE
)
_CREATION_TIME_RE = re.compile(r"creation_time\s*:\s*([0-9T:\-+Z.]+)")
_MAKE_RE = re.compile(r"(?:com\.apple\.quicktime\.make|^\s*make)\s*:\s*(.+)", re.IGNORECASE)
_MODEL_RE = re.compile(r"(?:com\.apple\.quicktime\.model|^\s*model)\s*:\s*(.+)", re.IGNORECASE)
_FPS_RE = re.compile(r"(\d+(?:\.\d+)?)\s+fps\b", re.IGNORECASE)
_AUDIO_STREAM_RE = re.compile(r"Stream\s+#\d+:\d+[^\n]*?:\s*Audio:", re.IGNORECASE)
_HLG_RE = re.compile(r"arib[-_ ]?std[-_ ]?b67|\bhlg\b", re.IGNORECASE)
_DOVI_RE = re.compile(
    r"dovi configuration record|dolby vision|\bdvhe\b|\bdvh1\b", re.IGNORECASE
)
_PQ_RE = re.compile(
    r"smpte[-_ ]?(?:st[-_ ]?)?2084|\bpq\b[^\n]*\btransfer\b"
    r"|\btransfer\b[^\n]*\bpq\b",
    re.IGNORECASE,
)
_STREAM_HEADER_RE = re.compile(r"^\s*Stream\s+#\d+:\d+")

_HWACCEL_CACHE: dict[str, bool] = {}
_HWACCEL_LOCK = threading.Lock()



class VideoUnavailableError(RuntimeError):
    """未安装 ``video`` 可选扩展（``imageio-ffmpeg``）。"""


class UnreadableVideoError(ValueError):
    """视频文件损坏或无法被解码。"""

    def __init__(self, reason: str, detail: str | None = None) -> None:
        super().__init__(detail or reason)
        self.reason = reason


class TranscodeCancelledError(RuntimeError):
    """按需兼容转码已被调用方取消。"""


@dataclass(frozen=True)
class VideoMeta:
    """从视频容器读出的元数据事实；缺失字段一律为 ``None``。"""

    width: int | None
    height: int | None
    duration_ms: int | None
    codec: str | None
    device: str | None = None
    taken: TakenAt | None = None
    fps: float | None = None
    hdr_format: Literal["sdr", "hlg", "pq", "dovi"] | None = None
    has_audio: bool | None = None


@dataclass(frozen=True)
class TrimCopyResult:
    """无损流拷贝成片的实际事实（回读自输出文件）。"""

    output_path: Path
    duration_ms: int
    size_bytes: int
    width: int | None
    height: int | None
    codec: str | None
    actual_start_ms: int
    actual_end_ms: int
    device: str | None = None
    taken: str | None = None
    fps: float | None = None
    hdr_format: Literal["sdr", "hlg", "pq", "dovi"] | None = None
    has_audio: bool | None = None


class VideoBackend(Protocol):
    """视频能力协议：单测可注入假实现，零 ffmpeg 子进程跑全量测试（P0）。"""

    def is_available(self) -> bool: ...

    def probe(self, path: Path) -> VideoMeta: ...

    def extract_poster(self, path: Path, size: int) -> bytes: ...

    def extract_keyframes(
        self,
        path: Path,
        *,
        duration_ms: int | None,
        max_frames: int = DEFAULT_MAX_KEYFRAMES,
    ) -> list[tuple[int, Image.Image]]: ...

    def extract_filmstrip(
        self,
        path: Path,
        *,
        duration_ms: int | None,
        frames: int = 12,
        height: int = 72,
    ) -> bytes: ...

    def transcode_h264(
        self,
        source: Path,
        dest: Path,
        *,
        duration_ms: int | None = None,
        on_progress: Callable[[int, int], None] | None = None,
        cancel_event: threading.Event | None = None,
    ) -> None: ...

    def trim_copy(
        self, source: Path, dest: Path, *, start_ms: int, end_ms: int
    ) -> TrimCopyResult: ...


def media_type_for(path: Path) -> str:
    """按视频后缀返回 MIME 类型，未知后缀回退 ``video/mp4``。"""
    return VIDEO_MIME_TYPES.get(path.suffix.lower(), "video/mp4")


def _ffmpeg_executable() -> str:
    try:
        import imageio_ffmpeg
    except ImportError as exc:
        msg = f"未安装视频扩展，请运行：{INSTALL_VIDEO_CMD}"
        raise VideoUnavailableError(msg) from exc
    try:
        exe = str(imageio_ffmpeg.get_ffmpeg_exe())
    except RuntimeError as exc:
        msg = f"无法定位 ffmpeg 二进制，请重新运行：{INSTALL_VIDEO_CMD}"
        raise VideoUnavailableError(msg) from exc
    return exe


def _parse_creation_time(raw: str) -> TakenAt | None:
    text = raw.strip()
    if not text:
        return None
    offset: str | None = None
    normalized = text
    if normalized.endswith("Z"):
        offset = "+00:00"
        normalized = normalized[:-1]
    else:
        tz_match = re.search(r"([+-]\d{2}):?(\d{2})$", normalized)
        if tz_match:
            offset = f"{tz_match.group(1)}:{tz_match.group(2)}"
            normalized = normalized[: tz_match.start()]
    subsec: str | None = None
    subsec_known = False
    if "." in normalized:
        main_part, frac = normalized.split(".", 1)
        digits = "".join(ch for ch in frac if ch.isdigit())
        if digits:
            subsec = digits[:6]
            subsec_known = True
        normalized = main_part
    try:
        local = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    return TakenAt(
        local=local.replace(tzinfo=None),
        offset=offset,
        subsec=subsec,
        subsec_known=subsec_known,
    )


def parse_ffmpeg_probe(stderr: str) -> VideoMeta:
    """解析 ``ffmpeg -hide_banner -i <file>`` 的 stderr 输出。"""
    duration_ms: int | None = None
    dur_match = _DURATION_RE.search(stderr)
    if dur_match:
        hours = int(dur_match.group(1))
        minutes = int(dur_match.group(2))
        seconds = float(dur_match.group(3))
        duration_ms = round((hours * 3600 + minutes * 60 + seconds) * 1000)

    codec: str | None = None
    width: int | None = None
    height: int | None = None
    fps: float | None = None
    hdr_format: Literal["sdr", "hlg", "pq", "dovi"] | None = None
    has_audio: bool | None = None
    stream_match = _VIDEO_STREAM_RE.search(stderr)
    if stream_match:
        codec = stream_match.group(1).lower()
        dim_match = _DIM_RE.search(stream_match.group(2))
        if dim_match:
            width = int(dim_match.group(1))
            height = int(dim_match.group(2))
        lines = stderr.splitlines()
        video_index = next(
            (idx for idx, line in enumerate(lines) if _VIDEO_STREAM_RE.search(line)),
            None,
        )
        video_block: list[str] = []
        if video_index is not None:
            for line in lines[video_index:]:
                if video_block and _STREAM_HEADER_RE.match(line):
                    break
                video_block.append(line)
        block_text = "\n".join(video_block)
        for fps_match in _FPS_RE.finditer(lines[video_index] if video_index is not None else ""):
            value = float(fps_match.group(1))
            if value > 0:
                fps = round(value, 3)
                break
        if video_block:
            if _HLG_RE.search(block_text):
                hdr_format = "hlg"
            elif _DOVI_RE.search(block_text):
                hdr_format = "dovi"
            elif _PQ_RE.search(block_text):
                hdr_format = "pq"
            else:
                hdr_format = "sdr"
            has_audio = _AUDIO_STREAM_RE.search(stderr) is not None

    if duration_ms is None and codec is None:
        raise UnreadableVideoError("corrupt-video", "无法解析视频流信息")

    rot_match = _ROTATE_RE.search(stderr)
    if rot_match and width is not None and height is not None:
        angle_raw = rot_match.group(1) or rot_match.group(2)
        if angle_raw is not None:
            angle = abs(round(float(angle_raw))) % 360
            if angle in {90, 270}:
                width, height = height, width

    taken: TakenAt | None = None
    # iPhone .mov 的 QuickTime creation_time 通常为 UTC (Z)，而 com.apple.quicktime.creationdate
    # 携带实际拍摄墙钟时间与时区偏移（如 +0800），优先读取以与同场景照片 EXIF 对齐。
    apple_date_match = _APPLE_CREATION_DATE_RE.search(stderr)
    if apple_date_match:
        taken = _parse_creation_time(apple_date_match.group(1))
    if taken is None:
        creation_match = _CREATION_TIME_RE.search(stderr)
        if creation_match:
            taken = _parse_creation_time(creation_match.group(1))

    make: str | None = None
    model: str | None = None
    for line in stderr.splitlines():
        if make is None:
            m_make = _MAKE_RE.search(line)
            if m_make:
                make = m_make.group(1).strip()
        if model is None:
            m_model = _MODEL_RE.search(line)
            if m_model:
                model = m_model.group(1).strip()
    device: str | None = None
    if make or model:
        device = f"{make or ''}|{model or ''}|"

    return VideoMeta(
        width=width,
        height=height,
        duration_ms=duration_ms,
        codec=codec,
        device=device,
        taken=taken,
        fps=fps,
        hdr_format=hdr_format,
        has_audio=has_audio,
    )


def plan_keyframe_offsets_ms(
    duration_ms: int | None,
    *,
    max_frames: int = DEFAULT_MAX_KEYFRAMES,
) -> list[int]:
    """按视频时长规划动态间隔关键帧偏移（毫秒）。

    分段策略（v0.3 规格 §3.3）：
    * ``< 15s``：每 2s
    * ``15–60s``：每 5s
    * ``1–3min``：每 10s
    * ``3–10min``：每 15s
    * ``> 10min``：每 30s
    单条视频上限 ``max_frames`` 帧（超长视频均匀采样），且至少包含 ``[0]``。
    """
    cap = max(1, max_frames)
    if duration_ms is None or duration_ms <= 0 or cap == 1:
        return [0]

    if duration_ms < 15_000:
        step_ms = 2_000
    elif duration_ms <= 60_000:
        step_ms = 5_000
    elif duration_ms <= 180_000:
        step_ms = 10_000
    elif duration_ms <= 600_000:
        step_ms = 15_000
    else:
        step_ms = 30_000

    offsets = list(range(0, duration_ms, step_ms))
    if not offsets:
        return [0]
    if len(offsets) <= cap:
        return offsets
    return [int(i * duration_ms / cap) for i in range(cap)]


def clear_hwaccel_cache() -> None:
    """清空进程内 ffmpeg 硬件加速探测缓存（仅供测试隔离）。"""
    with _HWACCEL_LOCK:
        _HWACCEL_CACHE.clear()


def _current_platform() -> str:
    return sys.platform


def _probe_videotoolbox(exe: str) -> bool:
    """探测 ffmpeg 是否支持 VideoToolbox；仅 macOS 尝试，并缓存结果。"""
    if _current_platform() != "darwin":
        return False
    with _HWACCEL_LOCK:
        cached = _HWACCEL_CACHE.get(exe)
        if cached is not None:
            return cached
    supported = False
    try:
        completed = subprocess.run(
            [exe, "-hide_banner", "-hwaccels"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=5,
        )
        raw_out: object = completed.stdout
        output = (
            raw_out.decode("utf-8", errors="replace")
            if isinstance(raw_out, bytes)
            else str(raw_out)
        )
        supported = completed.returncode == 0 and any(
            line.strip().lower() == "videotoolbox" for line in output.splitlines()
        )
    except (OSError, subprocess.SubprocessError):
        supported = False
    with _HWACCEL_LOCK:
        _HWACCEL_CACHE[exe] = supported
    return supported


def _split_jpeg_stream(stream: bytes) -> list[bytes]:
    """从 ffmpeg ``image2pipe -vcodec mjpeg`` 输出流切分出单帧 JPEG 字节块。"""
    frames: list[bytes] = []
    pos = 0
    total = len(stream)
    while pos < total:
        start = stream.find(b"\xff\xd8", pos)
        if start < 0:
            break
        end = stream.find(b"\xff\xd9", start + 2)
        if end < 0:
            break
        frames.append(stream[start : end + 2])
        pos = end + 2
    return frames


def _build_keyframe_ffmpeg_cmd(
    exe: str,
    path: Path,
    offsets: Sequence[int],
    *,
    skip_non_key: bool = True,
    hwaccel: str | None = None,
) -> list[str]:
    """构造单进程关键帧抽取命令；``skip_non_key`` 将 ``-skip_frame nokey`` 置于 ``-i`` 前。"""
    edge = _KEYFRAME_MAX_EDGE
    scale_vf = f"scale='if(gt(iw,ih),min(iw,{edge}),-2)':'if(gt(iw,ih),-2,min(ih,{edge}))'"
    if len(offsets) <= 1:
        vf = scale_vf
        frame_count = 1
    else:
        step_s = max(0.25, (offsets[1] - offsets[0]) / 1000.0)
        vf = f"fps=1/{step_s:.6f},{scale_vf}"
        frame_count = len(offsets)

    cmd = [exe, "-hide_banner", "-loglevel", "error"]
    if hwaccel is not None:
        cmd.extend(["-hwaccel", hwaccel])
    if skip_non_key:
        cmd.extend(["-skip_frame", "nokey"])
    cmd.extend(
        [
            "-i",
            str(path),
            "-vf",
            vf,
            "-frames:v",
            str(frame_count),
            "-f",
            "image2pipe",
            "-vcodec",
            "mjpeg",
            "-q:v",
            "3",
            "pipe:1",
        ]
    )
    return cmd


def _build_trim_ffmpeg_cmd(
    exe: str,
    source: Path,
    dest: Path,
    *,
    start_ms: int,
    end_ms: int,
) -> list[str]:
    """构造无损裁剪命令：保留 QuickTime 自定义 metadata 并避免结构 tag 重复。"""
    return [
        exe,
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-ss",
        f"{start_ms / 1000:.3f}",
        "-to",
        f"{end_ms / 1000:.3f}",
        "-i",
        str(source),
        "-c",
        "copy",
        "-map",
        "0:v?",
        "-map",
        "0:a?",
        "-map_metadata",
        "0",
        # mov/mp4 muxer 默认会丢弃 com.apple.quicktime.* 等自定义 mdta tag；
        # use_metadata_tags 才能写入。同时清空会被 muxer 重复写入的结构 tag，
        # 避免 major_brand / minor_version / compatible_brands 出现拼接重复。
        "-metadata",
        "major_brand=",
        "-metadata",
        "minor_version=",
        "-metadata",
        "compatible_brands=",
        "-movflags",
        "+faststart+use_metadata_tags",
        str(dest),
    ]


def _scale_filter_for_transcode(duration_ms: int | None) -> str:
    """超过 60 秒的长视频短边上限 720p；短视频保持原分辨率并确保偶数宽高。"""
    if duration_ms is not None and duration_ms > LONG_VIDEO_THRESHOLD_MS:
        return "scale='if(gt(iw,ih),-2,min(iw,720))':'if(gt(iw,ih),min(ih,720),-2)'"
    return "scale=trunc(iw/2)*2:trunc(ih/2)*2"


def _is_valid_jpeg_stream(payload: bytes) -> bool:
    """单帧与 hstack 胶片条都必须是非空 JPEG（SOI + EOI）。"""
    return len(payload) > 4 and payload.startswith(b"\xff\xd8") and payload.rstrip().endswith(
        b"\xff\xd9"
    )


class FfmpegVideoBackend:
    """基于 ``imageio-ffmpeg`` 静态二进制的默认视频后端。"""

    def is_available(self) -> bool:
        return importlib.util.find_spec("imageio_ffmpeg") is not None

    def probe(self, path: Path) -> VideoMeta:
        exe = _ffmpeg_executable()
        try:
            completed = subprocess.run(
                [exe, "-hide_banner", "-i", str(path)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
                timeout=30,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise UnreadableVideoError("corrupt-video", str(exc)) from exc
        return parse_ffmpeg_probe(completed.stderr)

    def extract_poster(self, path: Path, size: int) -> bytes:
        exe = _ffmpeg_executable()
        vf = f"scale='if(gt(iw,ih),min(iw,{size}),-2)':'if(gt(iw,ih),-2,min(ih,{size}))'"
        for seek in ("0.1", "0"):
            cmd = [
                exe,
                "-hide_banner",
                "-loglevel",
                "error",
                "-ss",
                seek,
                "-i",
                str(path),
                "-frames:v",
                "1",
                "-vf",
                vf,
                "-f",
                "image2pipe",
                "-vcodec",
                "mjpeg",
                "-q:v",
                "3",
                "pipe:1",
            ]
            try:
                completed = subprocess.run(
                    cmd,
                    capture_output=True,
                    check=False,
                    timeout=30,
                )
            except (OSError, subprocess.SubprocessError) as exc:
                raise UnreadableVideoError("corrupt-video", str(exc)) from exc
            if completed.returncode == 0 and completed.stdout.startswith(b"\xff\xd8"):
                return completed.stdout
        raise UnreadableVideoError("corrupt-video", "无法抽取视频封面帧")

    def extract_filmstrip(
        self,
        path: Path,
        *,
        duration_ms: int | None,
        frames: int = 12,
        height: int = 72,
    ) -> bytes:
        if not self.is_available():
            msg = f"未安装视频扩展，请运行：{INSTALL_VIDEO_CMD}"
            raise VideoUnavailableError(msg)
        exe = _ffmpeg_executable()
        frame_budget = max(1, frames)
        target_height = max(16, height)
        effective_duration = duration_ms
        if effective_duration is None or effective_duration <= 0:
            effective_duration = self.probe(path).duration_ms
        if effective_duration is not None and effective_duration > 0 and frame_budget > 1:
            duration_s = effective_duration / 1000.0
            multi_cmd = [exe, "-hide_banner", "-loglevel", "error"]
            scale_chains: list[str] = []
            for index in range(frame_budget):
                timestamp_s = (index + 0.5) * duration_s / frame_budget
                multi_cmd.extend(
                    [
                        "-noaccurate_seek",
                        "-ss",
                        f"{timestamp_s:.3f}",
                        "-an",
                        "-sn",
                        "-dn",
                        "-i",
                        str(path),
                    ]
                )
                scale_chains.append(
                    f"[{index}:v]scale=-2:{target_height},setsar=1[v{index}]"
                )
            filter_complex = (
                ";".join(scale_chains)
                + ";"
                + "".join(f"[v{index}]" for index in range(frame_budget))
                + f"hstack=inputs={frame_budget}[out]"
            )
            multi_cmd.extend(
                [
                    "-filter_complex",
                    filter_complex,
                    "-map",
                    "[out]",
                    "-frames:v",
                    "1",
                    "-f",
                    "image2pipe",
                    "-vcodec",
                    "mjpeg",
                    "-q:v",
                    "6",
                    "pipe:1",
                ]
            )
            try:
                completed = subprocess.run(
                    multi_cmd,
                    capture_output=True,
                    check=False,
                    timeout=30,
                )
            except (OSError, subprocess.SubprocessError):
                completed = None
            if (
                completed is not None
                and completed.returncode == 0
                and _is_valid_jpeg_stream(completed.stdout)
            ):
                return completed.stdout

        single_cmd = [
            exe,
            "-hide_banner",
            "-loglevel",
            "error",
            "-noaccurate_seek",
            "-ss",
            "0",
            "-an",
            "-sn",
            "-dn",
            "-i",
            str(path),
            "-frames:v",
            "1",
            "-vf",
            f"scale=-2:{target_height},setsar=1",
            "-f",
            "image2pipe",
            "-vcodec",
            "mjpeg",
            "-q:v",
            "6",
            "pipe:1",
        ]
        try:
            completed = subprocess.run(
                single_cmd,
                capture_output=True,
                check=False,
                timeout=30,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise UnreadableVideoError("filmstrip-failed", str(exc)) from exc
        if completed.returncode == 0 and _is_valid_jpeg_stream(completed.stdout):
            return completed.stdout
        stderr_text = completed.stderr.decode("utf-8", errors="replace").strip()
        raise UnreadableVideoError("filmstrip-failed", stderr_text or "无法抽取胶片条帧")

    def extract_keyframes(
        self,
        path: Path,
        *,
        duration_ms: int | None,
        max_frames: int = DEFAULT_MAX_KEYFRAMES,
    ) -> list[tuple[int, Image.Image]]:
        exe = _ffmpeg_executable()
        offsets = plan_keyframe_offsets_ms(duration_ms, max_frames=max_frames)
        timeout_s = 240 if (duration_ms is not None and duration_ms > 180_000) else 120

        def _run_keyframe_cmd(
            candidate_offsets: Sequence[int],
            *,
            skip_non_key: bool,
            hwaccel: str | None,
            timeout: int,
        ) -> tuple[subprocess.CompletedProcess[bytes] | None, list[bytes]]:
            cmd = _build_keyframe_ffmpeg_cmd(
                exe,
                path,
                candidate_offsets,
                skip_non_key=skip_non_key,
                hwaccel=hwaccel,
            )
            try:
                completed_proc = subprocess.run(
                    cmd,
                    capture_output=True,
                    check=False,
                    timeout=timeout,
                )
            except (OSError, subprocess.SubprocessError):
                return None, []
            frames = _split_jpeg_stream(completed_proc.stdout)
            if completed_proc.returncode != 0:
                return completed_proc, []
            return completed_proc, frames

        raw_frames: list[bytes] = []
        completed: subprocess.CompletedProcess[bytes] | None = None

        # macOS 优先尝试 VideoToolbox 硬件解码；任何异常/非零/空输出都回落纯软件
        if _probe_videotoolbox(exe):
            completed, raw_frames = _run_keyframe_cmd(
                offsets,
                skip_non_key=True,
                hwaccel="videotoolbox",
                timeout=timeout_s,
            )

        # 优先仅解码 I-frame 关键帧，避免超长 4K HEVC 全帧软解超时
        if not raw_frames:
            completed, raw_frames = _run_keyframe_cmd(
                offsets,
                skip_non_key=True,
                hwaccel=None,
                timeout=timeout_s,
            )

        # 若仅关键帧解码返回 0 帧或超时，回退到不带 -skip_frame 的单帧首帧提取
        if not raw_frames:
            fallback, raw_frames = _run_keyframe_cmd(
                [0],
                skip_non_key=False,
                hwaccel=None,
                timeout=60,
            )
            if not raw_frames:
                if fallback is None and completed is None:
                    raise UnreadableVideoError("corrupt-video", "无法抽取视频关键帧")
                err_source = fallback if fallback is not None else completed
                err = (
                    err_source.stderr.decode("utf-8", errors="replace").strip()
                    if err_source is not None and err_source.stderr
                    else ""
                )
                raise UnreadableVideoError("corrupt-video", err or "无法抽取视频关键帧")
            offsets = [0]

        results: list[tuple[int, Image.Image]] = []
        for offset_ms, frame_bytes in zip(offsets, raw_frames, strict=False):
            try:
                with Image.open(io.BytesIO(frame_bytes)) as opened:
                    results.append((offset_ms, opened.convert("RGB")))
            except OSError:
                continue
        return results

    def transcode_h264(
        self,
        source: Path,
        dest: Path,
        *,
        duration_ms: int | None = None,
        on_progress: Callable[[int, int], None] | None = None,
        cancel_event: threading.Event | None = None,
    ) -> None:
        exe = _ffmpeg_executable()
        dest.parent.mkdir(parents=True, exist_ok=True)
        part = dest.with_suffix(".part.mp4")
        vf = _scale_filter_for_transcode(duration_ms)

        attempts: list[list[str]] = []
        if _current_platform() == "darwin":
            attempts.append(["-c:v", "h264_videotoolbox", "-b:v", "4M", "-pix_fmt", "yuv420p"])
        attempts.append(
            ["-c:v", "libx264", "-preset", "ultrafast", "-crf", "23", "-pix_fmt", "yuv420p"]
        )

        last_err = "转码失败"
        for video_args in attempts:
            if cancel_event is not None and cancel_event.is_set():
                raise TranscodeCancelledError("转码已取消")
            cmd = [
                exe,
                "-hide_banner",
                "-loglevel",
                "error",
                "-y",
                "-i",
                str(source),
                "-vf",
                vf,
                *video_args,
                "-c:a",
                "aac",
                "-b:a",
                "128k",
                "-movflags",
                "+faststart",
                "-progress",
                "pipe:1",
                "-nostats",
                "-f",
                "mp4",
                str(part),
            ]
            rc, err_text = _run_transcode_process(
                cmd,
                duration_ms=duration_ms,
                on_progress=on_progress,
                cancel_event=cancel_event,
            )
            if rc == 0 and part.is_file() and part.stat().st_size > 0:
                part.replace(dest)
                if on_progress is not None and duration_ms is not None and duration_ms > 0:
                    on_progress(duration_ms, duration_ms)
                return
            if err_text:
                last_err = err_text
        raise UnreadableVideoError("transcode-failed", last_err)

    def trim_copy(
        self, source: Path, dest: Path, *, start_ms: int, end_ms: int
    ) -> TrimCopyResult:
        if not self.is_available():
            msg = f"未安装视频扩展，请运行：{INSTALL_VIDEO_CMD}"
            raise VideoUnavailableError(msg)
        exe = _ffmpeg_executable()
        dest.parent.mkdir(parents=True, exist_ok=True)
        cmd = _build_trim_ffmpeg_cmd(
            exe, source, dest, start_ms=start_ms, end_ms=end_ms
        )
        try:
            completed = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
                timeout=300,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise UnreadableVideoError("trim-failed", str(exc)) from exc
        if completed.returncode != 0:
            detail = completed.stderr.strip() or "ffmpeg 无损流拷贝失败"
            raise UnreadableVideoError("trim-failed", detail)
        if not dest.is_file() or dest.stat().st_size <= 0:
            raise UnreadableVideoError("trim-failed", "裁剪输出不存在或为空")
        meta = self.probe(dest)
        if meta.duration_ms is None or meta.duration_ms <= 0:
            raise UnreadableVideoError("trim-failed", "裁剪输出时长无效")
        taken_text = None if meta.taken is None else meta.taken.local.isoformat()
        return TrimCopyResult(
            output_path=dest,
            duration_ms=meta.duration_ms,
            size_bytes=dest.stat().st_size,
            width=meta.width,
            height=meta.height,
            codec=meta.codec,
            actual_start_ms=start_ms,
            actual_end_ms=start_ms + meta.duration_ms,
            device=meta.device,
            taken=taken_text,
            fps=meta.fps,
            hdr_format=meta.hdr_format,
            has_audio=meta.has_audio,
        )


def _run_transcode_process(
    cmd: list[str],
    *,
    duration_ms: int | None,
    on_progress: Callable[[int, int], None] | None,
    cancel_event: threading.Event | None,
) -> tuple[int, str]:
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    try:
        assert proc.stdout is not None
        for line in proc.stdout:
            if cancel_event is not None and cancel_event.is_set():
                proc.terminate()
                proc.wait(timeout=5)
                raise TranscodeCancelledError("转码已取消")
            if on_progress is not None and duration_ms and line.startswith("out_time_us="):
                raw_us = line.partition("=")[2].strip()
                if raw_us.isdigit():
                    done_ms = min(duration_ms, int(raw_us) // 1000)
                    on_progress(done_ms, duration_ms)
        _, stderr = proc.communicate(timeout=30)
        return proc.returncode, stderr.strip()
    except TranscodeCancelledError:
        raise
    except (OSError, subprocess.SubprocessError) as exc:
        proc.kill()
        proc.wait()
        return 1, str(exc)


class VideoTranscodeCache:
    """按内容指纹幂等缓存兼容 H.264 MP4：``root/<哈希前两位>/<哈希>.mp4``。

    不提供删除缓存文件的方法（严守 P2 AST 零删除规则）。
    """

    def __init__(self, root: Path, *, backend: VideoBackend | None = None) -> None:
        self._root = root
        self._backend: VideoBackend = FfmpegVideoBackend() if backend is None else backend
        self._guard = threading.Lock()
        self._key_locks: dict[str, threading.Lock] = {}

    @property
    def root(self) -> Path:
        return self._root

    @property
    def backend(self) -> VideoBackend:
        return self._backend

    def _lock_for(self, key: str) -> threading.Lock:
        with self._guard:
            lock = self._key_locks.get(key)
            if lock is None:
                lock = threading.Lock()
                self._key_locks[key] = lock
            return lock

    def target_for(self, source: Path, mtime_ns: int, size_on_disk: int) -> Path:
        raw_key = f"{source}|{mtime_ns}|{size_on_disk}|h264-v1".encode()
        digest = hashlib.sha256(raw_key).hexdigest()
        return self._root / digest[:2] / f"{digest}.mp4"

    def get_or_transcode(
        self,
        source: Path,
        *,
        duration_ms: int | None = None,
        on_progress: Callable[[int, int], None] | None = None,
        cancel_event: threading.Event | None = None,
    ) -> Path:
        stat = source.stat()
        target = self.target_for(source, stat.st_mtime_ns, stat.st_size)
        if target.is_file() and target.stat().st_size > 0:
            return target
        if not self._backend.is_available():
            msg = f"未安装视频扩展，无法进行兼容转码，请运行：{INSTALL_VIDEO_CMD}"
            raise VideoUnavailableError(msg)
        lock = self._lock_for(str(target))
        with lock:
            if target.is_file() and target.stat().st_size > 0:
                return target
            self._backend.transcode_h264(
                source,
                target,
                duration_ms=duration_ms,
                on_progress=on_progress,
                cancel_event=cancel_event,
            )
        return target


_DEFAULT_BACKEND = FfmpegVideoBackend()


def default_backend() -> VideoBackend:
    return _DEFAULT_BACKEND


def is_available(backend: VideoBackend | None = None) -> bool:
    active = _DEFAULT_BACKEND if backend is None else backend
    return active.is_available()


def probe_meta(path: Path, *, backend: VideoBackend | None = None) -> VideoMeta | None:
    """探测视频元数据；未安装扩展返回 ``None``，损坏视频抛出 ``UnreadableVideoError``。"""
    active = _DEFAULT_BACKEND if backend is None else backend
    if not active.is_available():
        return None
    return active.probe(path)


def render_poster(
    path: Path, size: int, *, backend: VideoBackend | None = None
) -> bytes | None:
    """抽取视频封面帧 JPEG；未安装扩展或视频损坏返回 ``None``。"""
    active = _DEFAULT_BACKEND if backend is None else backend
    if not active.is_available():
        return None
    try:
        return active.extract_poster(path, size)
    except (VideoUnavailableError, UnreadableVideoError, OSError):
        return None


def extract_keyframes(
    path: Path,
    *,
    duration_ms: int | None,
    max_frames: int = DEFAULT_MAX_KEYFRAMES,
    backend: VideoBackend | None = None,
) -> list[tuple[int, Image.Image]]:
    """按动态间隔抽取视频关键帧；未安装扩展返回空列表。"""
    active = _DEFAULT_BACKEND if backend is None else backend
    if not active.is_available():
        return []
    return active.extract_keyframes(path, duration_ms=duration_ms, max_frames=max_frames)
