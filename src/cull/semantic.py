"""本地多模态语义检索与索引编排（SigLIP2 双模型并存，v0.3）。

本模块是 ``video_frame_embedding`` 的唯一写者，并按 ``kind='siglip2-b16-224/1'``
与 ``embed.py`` 的 ``dinov2-small/1`` 在 ``embedding`` 表中隔离并存。

设计纪律：
* 模型推理藏在 ``SemanticEncoder`` 协议后：单测注入假实现，零权重跑全量测试（P0）。
* 绝不参与美学打分或自动淘汰建议（P1）。
* 绝不调用 ``unlink`` / ``remove`` / ``rmtree``（P2）。
* 绝不静默联网、绝不上传照片或查询词（P3）；``onnxruntime`` / ``tokenizers`` / ``numpy`` 延迟导入。
* 不 import ``fastapi``。
"""

from __future__ import annotations

import importlib.util
import math
import os
import re
import sqlite3
import struct
import sys
import threading
from collections.abc import Callable, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final, Protocol

from PIL import Image

from cull import hardware, imaging, objects, places, store, thumbs, video

SIGLIP2_KIND: Final = "siglip2-b16-224/1"
DEFAULT_MIN_SCORE: Final = 0.08
SIGLIP2_DIM: Final = 768
SIGLIP2_DIR_NAME: Final = "siglip2-b16-224"
SIGLIP2_VISION_FILE: Final = "vision_model_fp16.onnx"
SIGLIP2_TEXT_FILE: Final = "text_model_int8.onnx"
SIGLIP2_TOKENIZER_FILE: Final = "tokenizer.json"
SIGLIP2_INPUT_SIZE: Final = 224
SIGLIP2_MAX_LENGTH: Final = 64

_MODEL_DIR_ENV: Final = "CULL_MODEL_DIR"
_ORT_PROVIDERS_ENV: Final = "CULL_ORT_PROVIDERS"
_REQUIRED_FILES: Final = (
    SIGLIP2_VISION_FILE,
    SIGLIP2_TEXT_FILE,
    SIGLIP2_TOKENIZER_FILE,
)

_VIDEO_ZH_RE = re.compile(r"视频")
_PHOTO_ZH_RE = re.compile(r"(?:照片|图片)")
_VIDEO_EN_RE = re.compile(r"(?<![A-Za-z0-9])videos?(?![A-Za-z0-9])", re.IGNORECASE)
_PHOTO_EN_RE = re.compile(r"(?<![A-Za-z0-9])photos?(?![A-Za-z0-9])", re.IGNORECASE)
_CONNECTOR_TOKENS: Final = frozenset({"的", "在", "里"})
_EDGE_PUNCT: Final = " \t\r\n,，、/|\\-—_:：;；。!！?？"
_SQL_CHUNK_SIZE: Final = 400
_SEMANTIC_THUMB_SIZES: Final = (224, 256, 320, 384, 512, 640, 960, 1280, 1600)
_FAST_PHOTO_SUFFIXES: Final = frozenset({".jpg", ".jpeg", ".heic", ".heif"})


class SemanticUnavailableError(RuntimeError):
    """语义检索运行时或 SigLIP2 本地权重尚未就绪。"""


class SemanticEncoder(Protocol):
    """多模态语义编码器协议（单测可注入假实现，零真实权重跑全量测试）。"""

    kind: str
    dim: int

    def is_available(self) -> bool: ...

    def encode_images(self, images: Sequence[Image.Image]) -> list[bytes]: ...

    def encode_text(self, text: str) -> list[float]: ...


@dataclass(frozen=True)
class SemanticModelStatus:
    """SigLIP2 本地模型就绪状态。"""

    kind: str
    dim: int
    available: bool
    runtime_installed: bool
    weights_present: bool
    weights_dir: str
    missing_files: tuple[str, ...]
    reason: str | None

    def as_payload(self) -> dict[str, object]:
        return {
            "kind": self.kind,
            "dim": self.dim,
            "available": self.available,
            "runtime_installed": self.runtime_installed,
            "weights_present": self.weights_present,
            "weights_dir": self.weights_dir,
            "missing_files": list(self.missing_files),
            "reason": self.reason,
        }


@dataclass(frozen=True)
class ParsedQuery:
    """自然语言搜索词的透明拆解结果（守 P0/P5 可观测性）。"""

    raw: str
    place_filter: str | None
    media_filter: str | None
    semantic_query: str
    person_filter: str | None = None

    def as_payload(self) -> dict[str, object]:
        return {
            "raw": self.raw,
            "place_filter": self.place_filter,
            "media_filter": self.media_filter,
            "semantic_query": self.semantic_query,
            "person_filter": self.person_filter,
        }


@dataclass(frozen=True)
class SemanticIndexReport:
    """增量语义索引运行摘要。"""

    indexed_at: str
    kind: str
    dim: int
    available: bool
    reason: str | None
    photos_total: int
    photos_computed: int
    photos_reused: int
    videos_total: int
    videos_computed: int
    videos_reused: int
    video_frames_written: int
    unreadable: int
    paused: bool = False

    def as_payload(self) -> dict[str, object]:
        return {
            "indexed_at": self.indexed_at,
            "kind": self.kind,
            "dim": self.dim,
            "available": self.available,
            "reason": self.reason,
            "photos_total": self.photos_total,
            "photos_computed": self.photos_computed,
            "photos_reused": self.photos_reused,
            "videos_total": self.videos_total,
            "videos_computed": self.videos_computed,
            "videos_reused": self.videos_reused,
            "video_frames_written": self.video_frames_written,
            "unreadable": self.unreadable,
            "paused": self.paused,
        }


@dataclass(frozen=True)
class SearchPlace:
    """命中项的场地标注快照。"""

    place_name: str
    source: str

    def as_payload(self) -> dict[str, object]:
        return {"place_name": self.place_name, "source": self.source}


@dataclass(frozen=True)
class SearchHit:
    """单条搜索命中记录。"""

    photo_id: int
    media_kind: str
    score: float | None
    best_offset_ms: int | None
    place: SearchPlace | None
    path: str = ""
    taken_local: str | None = None
    width: int | None = None
    height: int | None = None
    duration_ms: int | None = None
    size: int = 0
    caption_summary: str | None = None
    caption_tags: tuple[str, ...] = ()
    match_sources: tuple[str, ...] = ()
    matched_objects: tuple[str, ...] = ()
    persons: tuple[str, ...] = ()

    def as_payload(self) -> dict[str, object]:
        return {
            "photo_id": self.photo_id,
            "media_kind": self.media_kind,
            "score": self.score,
            "best_offset_ms": self.best_offset_ms,
            "place": None if self.place is None else self.place.as_payload(),
            "path": self.path,
            "taken_local": self.taken_local,
            "width": self.width,
            "height": self.height,
            "duration_ms": self.duration_ms,
            "size": self.size,
            "caption_summary": self.caption_summary,
            "caption_tags": list(self.caption_tags),
            "match_sources": list(self.match_sources),
            "matched_objects": list(self.matched_objects),
            "persons": list(self.persons),
        }


@dataclass(frozen=True)
class SearchReport:
    """一次库检索的完整返回结构。"""

    query: str
    parsed: ParsedQuery
    media: str
    place: str | None
    semantic_available: bool
    reason: str | None
    total: int
    hits: tuple[SearchHit, ...]
    filtered_low_score_count: int = 0
    reason_code: str | None = None

    def as_payload(self) -> dict[str, object]:
        return {
            "query": self.query,
            "parsed": self.parsed.as_payload(),
            "media": self.media,
            "place": self.place,
            "semantic_available": self.semantic_available,
            "reason": self.reason,
            "reason_code": self.reason_code,
            "total": self.total,
            "filtered_low_score_count": self.filtered_low_score_count,
            "hits": [hit.as_payload() for hit in self.hits],
        }


def default_model_root() -> Path:
    """返回本地模型缓存根目录（优先 ``CULL_MODEL_DIR``，默认 ``~/.cache/cull/models``）。"""
    env_dir = os.environ.get(_MODEL_DIR_ENV)
    if env_dir:
        return Path(env_dir).expanduser().resolve()
    return (Path.home() / ".cache" / "cull" / "models").resolve()


def resolve_siglip2_dir(model_dir: Path | None = None) -> Path:
    """返回 SigLIP2 权重目录 ``<model_dir>/siglip2-b16-224``。"""
    base = default_model_root() if model_dir is None else model_dir.expanduser().resolve()
    return base / SIGLIP2_DIR_NAME


def semantic_runtime_installed() -> bool:
    """检查 ``numpy`` / ``onnxruntime`` / ``tokenizers`` 是否已安装。"""
    return (
        importlib.util.find_spec("numpy") is not None
        and importlib.util.find_spec("onnxruntime") is not None
        and importlib.util.find_spec("tokenizers") is not None
    )


def siglip2_status(model_dir: Path | None = None) -> SemanticModelStatus:
    """检查 SigLIP2 运行时与三个本地权重文件是否就绪。"""
    installed = semantic_runtime_installed()
    weights_dir = resolve_siglip2_dir(model_dir)
    missing = tuple(
        name
        for name in _REQUIRED_FILES
        if not ((weights_dir / name).is_file() and (weights_dir / name).stat().st_size > 0)
    )
    present = len(missing) == 0
    reason: str | None = None
    if not installed:
        reason = "尚未安装语义检索组件（onnxruntime / tokenizers / numpy），请运行：uv sync"
    elif not present:
        reason = (
            f"尚未下载本地语义检索模型（缺少 {', '.join(missing)}），"
            f"请运行：uv run cull model pull --model {SIGLIP2_KIND}"
        )
    return SemanticModelStatus(
        kind=SIGLIP2_KIND,
        dim=SIGLIP2_DIM,
        available=installed and present,
        runtime_installed=installed,
        weights_present=present,
        weights_dir=str(weights_dir),
        missing_files=missing,
        reason=reason,
    )


def pack_f16(vec: Sequence[float]) -> bytes:
    """将浮点向量编码为 little-endian IEEE 754 float16 字节串。"""
    if not vec:
        return b""
    return struct.pack(f"<{len(vec)}e", *(float(x) for x in vec))


def unpack_f16(blob: bytes) -> list[float]:
    """将 little-endian float16 字节串解码为 Python 浮点列表。"""
    if not blob:
        return []
    if len(blob) % 2 != 0:
        msg = f"float16 BLOB 字节长度必须为偶数，实际为 {len(blob)}"
        raise ValueError(msg)
    count = len(blob) // 2
    return [float(x) for x in struct.unpack(f"<{count}e", blob)]


def pack_f32(vec: Sequence[float]) -> bytes:
    """将浮点向量编码为 little-endian float32 字节串。"""
    if not vec:
        return b""
    return struct.pack(f"<{len(vec)}f", *(float(x) for x in vec))


def unpack_f32(blob: bytes) -> list[float]:
    """将 little-endian float32 字节串解码为 Python 浮点列表。"""
    if not blob:
        return []
    if len(blob) % 4 != 0:
        msg = f"float32 BLOB 字节长度必须为 4 的倍数，实际为 {len(blob)}"
        raise ValueError(msg)
    count = len(blob) // 4
    return [float(x) for x in struct.unpack(f"<{count}f", blob)]


def _l2_normalize(vec: Sequence[float]) -> list[float]:
    norm = math.sqrt(sum(float(v) * float(v) for v in vec))
    if norm <= 1e-12:
        return [float(v) for v in vec]
    inv = 1.0 / norm
    return [float(v) * inv for v in vec]


def _decode_encoder_blob(blob: bytes, dim: int) -> list[float]:
    """兼容解码编码器输出的 float32 或 float16 BLOB。"""
    if len(blob) == dim * 4:
        return unpack_f32(blob)
    if len(blob) == dim * 2:
        return unpack_f16(blob)
    msg = f"编码器向量长度与维度不匹配：期望 {dim * 4} 或 {dim * 2} 字节，实际 {len(blob)}"
    raise ValueError(msg)


def _select_ort_providers(
    available: Sequence[str],
    *,
    platform: str | None = None,
    env_override: str | None = None,
) -> list[str]:
    """选择 ONNX Runtime 执行后端（非 macOS 优先 CUDA/DirectML，回落 CPU）。"""
    avail_set = set(available)
    raw = os.environ.get(_ORT_PROVIDERS_ENV) if env_override is None else env_override
    if raw is not None and raw.strip():
        requested = [item.strip() for item in raw.split(",") if item.strip()]
        matched = [p for p in requested if p in avail_set]
        if matched:
            return matched
    plat = sys.platform if platform is None else platform
    if plat != "darwin":
        preferred = (
            "CUDAExecutionProvider",
            "DmlExecutionProvider",
            "CPUExecutionProvider",
        )
        matched = [p for p in preferred if p in avail_set]
        if matched:
            return matched
    if "CPUExecutionProvider" in avail_set:
        return ["CPUExecutionProvider"]
    return list(available) or ["CPUExecutionProvider"]


def _extract_pooled_output(outputs: Sequence[Any], output_names: Sequence[str]) -> Any:
    """从 SigLIP2 ONNX 输出中选取 2D pooled embedding（优先 pooler_output/embeds）。"""
    preferred = ("pooler_output", "image_embeds", "text_embeds")
    for target in preferred:
        for name, arr in zip(output_names, outputs, strict=False):
            if name == target and getattr(arr, "ndim", 0) == 2:
                return arr
    for arr in outputs:
        if getattr(arr, "ndim", 0) == 2:
            return arr
    first = outputs[0]
    if getattr(first, "ndim", 0) == 3:
        return first.mean(axis=1)
    return first


class OnnxSiglip2Encoder:
    """基于 ONNX Runtime + tokenizers 的纯离线 SigLIP2 图文双塔编码器。"""

    def __init__(self, *, model_dir: Path | None = None) -> None:
        self.kind = SIGLIP2_KIND
        self.dim = SIGLIP2_DIM
        self._model_dir = model_dir
        self._np: Any = None
        self._vision_session: Any = None
        self._text_session: Any = None
        self._tokenizer: Any = None

    def is_available(self) -> bool:
        return siglip2_status(self._model_dir).available

    def _ensure_loaded(self) -> None:
        if (
            self._vision_session is not None
            and self._text_session is not None
            and self._tokenizer is not None
        ):
            return

        status = siglip2_status(self._model_dir)
        if not status.available:
            raise SemanticUnavailableError(status.reason or "SigLIP2 语义模型尚未就绪")

        try:
            import numpy as np
            import onnxruntime as ort
            from tokenizers import Tokenizer
        except ImportError as exc:
            msg = "未安装语义检索组件（onnxruntime / tokenizers / numpy），请运行：uv sync"
            raise SemanticUnavailableError(msg) from exc

        weights_dir = Path(status.weights_dir)
        providers = _select_ort_providers(ort.get_available_providers())

        self._np = np
        self._vision_session = ort.InferenceSession(
            str(weights_dir / SIGLIP2_VISION_FILE),
            providers=providers,
        )
        self._text_session = ort.InferenceSession(
            str(weights_dir / SIGLIP2_TEXT_FILE),
            providers=providers,
        )
        tokenizer = Tokenizer.from_file(str(weights_dir / SIGLIP2_TOKENIZER_FILE))
        pad_id = tokenizer.token_to_id("<pad>")
        if pad_id is None:
            pad_id = 0
        tokenizer.enable_truncation(max_length=SIGLIP2_MAX_LENGTH)
        tokenizer.enable_padding(length=SIGLIP2_MAX_LENGTH, pad_id=pad_id)
        self._tokenizer = tokenizer

    def encode_images(self, images: Sequence[Image.Image]) -> list[bytes]:
        if not images:
            return []
        self._ensure_loaded()
        np = self._np

        batch_arrays = []
        for image in images:
            if image.mode == "RGB" and image.size == (SIGLIP2_INPUT_SIZE, SIGLIP2_INPUT_SIZE):
                resized = image
            else:
                rgb = image.convert("RGB")
                if rgb.size == (SIGLIP2_INPUT_SIZE, SIGLIP2_INPUT_SIZE):
                    resized = rgb
                else:
                    resized = rgb.resize(
                        (SIGLIP2_INPUT_SIZE, SIGLIP2_INPUT_SIZE),
                        resample=Image.Resampling.BILINEAR,
                    )
            arr = (np.asarray(resized, dtype=np.float32) / 255.0 - 0.5) / 0.5
            batch_arrays.append(np.transpose(arr, (2, 0, 1)))
        tensor = np.stack(batch_arrays, axis=0).astype(np.float32, copy=False)

        input_name: str = self._vision_session.get_inputs()[0].name
        output_names = [out.name for out in self._vision_session.get_outputs()]
        outputs = self._vision_session.run(None, {input_name: tensor})
        vecs = np.asarray(_extract_pooled_output(outputs, output_names), dtype=np.float32)
        norms = np.linalg.norm(vecs, axis=1, keepdims=True)
        norms = np.where(norms > 1e-12, norms, 1.0)
        normed = (vecs / norms).astype("<f4", copy=False)
        return [bytes(row.tobytes()) for row in normed]

    def encode_text(self, text: str) -> list[float]:
        self._ensure_loaded()
        np = self._np

        encoded = self._tokenizer.encode(text.strip())
        input_ids = np.asarray([encoded.ids], dtype=np.int64)
        feeds: dict[str, Any] = {}
        for inp in self._text_session.get_inputs():
            if inp.name == "attention_mask":
                feeds[inp.name] = np.asarray([encoded.attention_mask], dtype=np.int64)
            else:
                feeds[inp.name] = input_ids
        output_names = [out.name for out in self._text_session.get_outputs()]
        outputs = self._text_session.run(None, feeds)
        vec = np.asarray(_extract_pooled_output(outputs, output_names), dtype=np.float32)[0]
        norm = float(np.linalg.norm(vec))
        if norm > 1e-12:
            vec = vec / norm
        return [float(x) for x in vec.tolist()]


def _clean_semantic_remainder(text: str) -> str:
    """清洗拆出地名与媒体词后残余的连接词（的 / 在 / 里）与标点。"""
    cleaned = text.strip(_EDGE_PUNCT)
    if not cleaned:
        return ""
    tokens: list[str] = []
    for raw_tok in re.split(r"[\s,，、/|]+", cleaned):
        tok = raw_tok.strip(_EDGE_PUNCT)
        while tok:
            if tok in _CONNECTOR_TOKENS:
                tok = ""
                break
            if tok.startswith(("在", "的", "里")) and len(tok) > 1:
                tok = tok[1:].strip(_EDGE_PUNCT)
                continue
            if tok.endswith(("的", "里")) and len(tok) > 1:
                tok = tok[:-1].strip(_EDGE_PUNCT)
                continue
            break
        if tok:
            tokens.append(tok)
    return " ".join(tokens)


def _place_match_pattern(place: str) -> re.Pattern[str]:
    """构造单个人工地点的查询匹配正则：规范名 + 英文别名 + 常见行政后缀。"""
    terms = sorted(
        {term.strip() for term in (place, *places.place_aliases(place)) if term.strip()},
        key=len,
        reverse=True,
    )
    parts: list[str] = []
    for term in terms:
        escaped = re.escape(term)
        if term.isascii():
            parts.append(rf"(?<![A-Za-z0-9]){escaped}(?![A-Za-z0-9])")
        else:
            parts.append(rf"{escaped}(?:特别行政区|自治区|省|市|区|县)?")
    return re.compile("|".join(parts), re.IGNORECASE)


def parse_query(
    raw: str,
    known_places: Sequence[str],
    known_persons: Sequence[str] = (),
) -> ParsedQuery:
    """将用户自然语言查询拆解为已知人物/地名过滤 + 媒体过滤 + 剩余语义词。

    匹配规则：
    1. 已命名人物按长度降序最长匹配；
    2. 已知地名按长度降序最长匹配（如优先匹配「三亚亚龙湾」而非「三亚」）；
    3. 媒体词识别（「视频」/``video`` → ``video``，「照片」/「图片」/``photo`` → ``photo``）；
    4. 清洗剩余连接词（「的」「在」「里」）与标点得到 ``semantic_query``。
    """
    normalized = " ".join(raw.strip().split())
    if not normalized:
        return ParsedQuery(
            raw=raw,
            place_filter=None,
            media_filter=None,
            semantic_query="",
            person_filter=None,
        )

    remaining = normalized
    person_filter: str | None = None
    unique_persons = sorted(
        {p.strip() for p in known_persons if p and p.strip()},
        key=lambda item: (-len(item), item),
    )
    for person in unique_persons:
        escaped = re.escape(person)
        if person.isascii():
            pattern = rf"(?<![A-Za-z0-9]){escaped}(?![A-Za-z0-9])"
            match = re.search(pattern, remaining, re.IGNORECASE)
        else:
            match = re.search(escaped, remaining)
        if match is not None:
            person_filter = person
            remaining = remaining[: match.start()] + " " + remaining[match.end() :]
            break

    place_filter: str | None = None
    unique_places = sorted(
        {p.strip() for p in known_places if p and p.strip()},
        key=lambda item: (-len(item), item),
    )
    for place in unique_places:
        match = _place_match_pattern(place).search(remaining)
        if match is not None:
            place_filter = place
            remaining = remaining[: match.start()] + " " + remaining[match.end() :]
            break
    if place_filter is None:
        for token in re.split(r"[\s,，、/|]+", remaining):
            cleaned = token.strip(_EDGE_PUNCT)
            if not cleaned:
                continue
            matched_places = places.match_known_places(cleaned, unique_places)
            if matched_places:
                place_filter = matched_places[0]
                remaining = remaining.replace(cleaned, " ", 1)
                break

    media_filter: str | None = None
    if _VIDEO_ZH_RE.search(remaining) or _VIDEO_EN_RE.search(remaining):
        media_filter = "video"
        remaining = _VIDEO_ZH_RE.sub(" ", remaining)
        remaining = _VIDEO_EN_RE.sub(" ", remaining)
    elif _PHOTO_ZH_RE.search(remaining) or _PHOTO_EN_RE.search(remaining):
        media_filter = "photo"
        remaining = _PHOTO_ZH_RE.sub(" ", remaining)
        remaining = _PHOTO_EN_RE.sub(" ", remaining)

    semantic_query = _clean_semantic_remainder(remaining)
    return ParsedQuery(
        raw=raw,
        place_filter=place_filter,
        media_filter=media_filter,
        semantic_query=semantic_query,
        person_filter=person_filter,
    )


def _file_unchanged(path: Path, size: int, mtime_ns: int) -> bool:
    try:
        stat = path.stat()
    except OSError:
        return False
    return stat.st_size == size and stat.st_mtime_ns == mtime_ns


def _open_photo_fast(path: Path) -> Image.Image | None:
    """JPEG draft 模式 / HEIF 快速打开；失败时返回 None 让调用方回落原图解码。"""
    if path.suffix.lower() not in _FAST_PHOTO_SUFFIXES:
        return None
    try:
        with Image.open(path) as image:
            image.draft("RGB", (SIGLIP2_INPUT_SIZE, SIGLIP2_INPUT_SIZE))
            image.load()
            rgb = image.convert("RGB")
            if max(rgb.size) > 512:
                rgb.thumbnail((512, 512), Image.Resampling.BILINEAR)
            return rgb.copy()
    except (OSError, ValueError):
        return None


def _open_photo_for_semantic(
    path: Path,
    *,
    thumbs_root: Path | None = None,
    mtime_ns: int | None = None,
    size: int | None = None,
) -> Image.Image | None:
    """优先复用缩略图缓存，其次 JPEG draft / HEIF 快速打开，最后回落原图解码。"""
    if thumbs_root is not None and path.suffix.lower() not in {".mov", ".mp4", ".m4v"}:
        resolved_mtime = mtime_ns
        resolved_size = size
        if resolved_mtime is None or resolved_size is None:
            try:
                stat = path.stat()
            except OSError:
                stat = None
            if stat is not None:
                if resolved_mtime is None:
                    resolved_mtime = stat.st_mtime_ns
                if resolved_size is None:
                    resolved_size = stat.st_size
        if resolved_mtime is not None and resolved_size is not None:
            for thumb_size in _SEMANTIC_THUMB_SIZES:
                target = thumbs.cache_target(
                    thumbs_root, path, resolved_mtime, resolved_size, thumb_size
                )
                if not target.is_file():
                    continue
                try:
                    with Image.open(target) as cached:
                        if max(cached.size) < SIGLIP2_INPUT_SIZE:
                            continue
                        return cached.convert("RGB").copy()
                except (OSError, ValueError):
                    continue
    fast = _open_photo_fast(path)
    if fast is not None:
        return fast
    try:
        with imaging.open_normalized(path, long_edge=512) as img:
            return img.copy()
    except (OSError, imaging.UnreadableImageError, ValueError):
        return None


def _resize_for_semantic(image: Image.Image) -> Image.Image:
    """把解码线程拿到的图像一次性缩到编码器输入尺寸（已是 224 RGB 时零拷贝）。"""
    if image.mode == "RGB" and image.size == (SIGLIP2_INPUT_SIZE, SIGLIP2_INPUT_SIZE):
        return image
    rgb = image if image.mode == "RGB" else image.convert("RGB")
    resized = rgb
    if rgb.size != (SIGLIP2_INPUT_SIZE, SIGLIP2_INPUT_SIZE):
        resized = rgb.resize(
            (SIGLIP2_INPUT_SIZE, SIGLIP2_INPUT_SIZE),
            resample=Image.Resampling.BILINEAR,
        )
    if resized is not image:
        image.close()
    return resized


def _decode_photo_chunk(
    chunk: Sequence[tuple[int, Path, int, int]],
    thumbs_root: Path | None,
) -> list[tuple[int, Image.Image | None]]:
    decoded: list[tuple[int, Image.Image | None]] = []
    for pid, path, mtime_ns, size in chunk:
        image = _open_photo_for_semantic(
            path,
            thumbs_root=thumbs_root,
            mtime_ns=mtime_ns,
            size=size,
        )
        decoded.append((pid, None if image is None else _resize_for_semantic(image)))
    return decoded


def _extract_video_keyframes(
    backend: video.VideoBackend,
    path: Path,
    duration_ms: int | None,
    max_frames: int,
) -> tuple[bool, list[tuple[int, Image.Image]]]:
    try:
        keyframes = backend.extract_keyframes(
            path,
            duration_ms=duration_ms,
            max_frames=max_frames,
        )
    except (video.VideoUnavailableError, video.UnreadableVideoError, OSError):
        return False, []
    return True, keyframes


def _close_keyframes(keyframes: Sequence[tuple[int, Image.Image]]) -> None:
    for _, image in keyframes:
        image.close()


def default_encoder(
    profile: hardware.VisionProfile | None = None,
    model_dir: Path | None = None,
) -> SemanticEncoder:
    """按性能档位选择 MLX 或 ONNX SigLIP2 编码器；MLX 不可用时平滑回落 ONNX。"""
    active_profile = hardware.resolve_vision_profile("auto") if profile is None else profile
    if active_profile.semantic_backend == "mlx":
        from cull.semantic_mlx import MlxSiglip2Encoder

        mlx_encoder = MlxSiglip2Encoder(model_dir=model_dir)
        if mlx_encoder.is_available():
            return mlx_encoder
    return OnnxSiglip2Encoder(model_dir=model_dir)


def index_semantic(
    db_path: Path,
    *,
    encoder: SemanticEncoder | None = None,
    video_backend: video.VideoBackend | None = None,
    model_dir: Path | None = None,
    batch_size: int = 16,
    max_video_frames: int = video.DEFAULT_MAX_KEYFRAMES,
    on_progress: Callable[[int, int], None] | None = None,
    stages: tuple[str, ...] = ("photos", "videos"),
    should_stop: Callable[[], bool] | None = None,
    thumbs_root: Path | None = None,
    decode_workers: int | None = None,
    video_extract_workers: int | None = None,
    profile: hardware.VisionProfile | None = None,
) -> SemanticIndexReport:
    """增量编码库内活跃照片与视频关键帧，分别写入 ``embedding`` 与 ``video_frame_embedding``。

    无本地权重时返回 ``available=False`` 及明确指引，绝不静默联网（P3）。
    照片解码通过线程池预取并与当前批编码重叠；视频关键帧在 >1 worker 时并行抽取，
    主线程统一按批编码落库。
    """
    active_encoder: SemanticEncoder = (
        default_encoder(profile, model_dir) if encoder is None else encoder
    )
    active_video: video.VideoBackend = (
        video.default_backend() if video_backend is None else video_backend
    )
    now = datetime.now(UTC).isoformat(timespec="seconds")

    if not active_encoder.is_available():
        status = siglip2_status(model_dir)
        return SemanticIndexReport(
            indexed_at=now,
            kind=active_encoder.kind,
            dim=active_encoder.dim,
            available=False,
            reason=status.reason or "语义检索模型尚未就绪",
            photos_total=0,
            photos_computed=0,
            photos_reused=0,
            videos_total=0,
            videos_computed=0,
            videos_reused=0,
            video_frames_written=0,
            unreadable=0,
        )

    active_kind = active_encoder.kind
    active_dim = active_encoder.dim
    if profile is not None and batch_size == 16:
        photo_batch = max(1, profile.photo_batch_size)
        video_batch = max(1, profile.video_batch_size)
    else:
        photo_batch = max(1, batch_size)
        video_batch = max(1, batch_size)
    effective_decode_workers = (
        max(1, decode_workers)
        if decode_workers is not None
        else (profile.decode_workers if profile is not None else 1)
    )
    effective_video_workers = (
        max(1, video_extract_workers)
        if video_extract_workers is not None
        else (profile.video_extract_workers if profile is not None else 1)
    )
    selected_stages = set(stages)
    include_photos = "photos" in selected_stages
    include_videos = "videos" in selected_stages

    with store.connect(db_path.resolve()) as db:
        photo_rows = (
            db.execute(
                "SELECT id, path, size, mtime_ns, indexed_at"
                " FROM photo WHERE missing_at IS NULL AND media_kind = 'photo' ORDER BY id"
            ).fetchall()
            if include_photos
            else []
        )
        video_rows = (
            db.execute(
                "SELECT id, path, size, mtime_ns, indexed_at, duration_ms"
                " FROM photo WHERE missing_at IS NULL AND media_kind = 'video' ORDER BY id"
            ).fetchall()
            if include_videos
            else []
        )

        existing_photos = (
            {
                int(row[0]): (int(row[1]), str(row[2]))
                for row in db.execute(
                    "SELECT photo_id, dim, computed_at FROM embedding WHERE kind = ?",
                    (active_kind,),
                ).fetchall()
            }
            if include_photos
            else {}
        )
        existing_videos = (
            {
                int(row[0]): (int(row[1]), str(row[2]))
                for row in db.execute(
                    "SELECT photo_id, MIN(dim), MAX(computed_at)"
                    " FROM video_frame_embedding WHERE kind = ? GROUP BY photo_id",
                    (active_kind,),
                ).fetchall()
            }
            if include_videos
            else {}
        )

        total_items = len(photo_rows) + len(video_rows)
        photos_todo: list[tuple[int, Path, int, int]] = []
        photos_reused = 0
        for row in photo_rows:
            pid = int(row[0])
            path = Path(str(row[1]))
            size = int(row[2])
            mtime_ns = int(row[3])
            indexed_at = str(row[4])
            cached = existing_photos.get(pid)
            if (
                cached is not None
                and cached[0] == active_dim
                and cached[1] >= indexed_at
                and _file_unchanged(path, size, mtime_ns)
            ):
                photos_reused += 1
                continue
            photos_todo.append((pid, path, mtime_ns, size))

        videos_todo: list[tuple[int, Path, int | None]] = []
        videos_reused = 0
        for row in video_rows:
            pid = int(row[0])
            path = Path(str(row[1]))
            size = int(row[2])
            mtime_ns = int(row[3])
            indexed_at = str(row[4])
            duration_ms = None if row[5] is None else int(row[5])
            cached = existing_videos.get(pid)
            if (
                cached is not None
                and cached[0] == active_dim
                and cached[1] >= indexed_at
                and _file_unchanged(path, size, mtime_ns)
            ):
                videos_reused += 1
                continue
            videos_todo.append((pid, path, duration_ms))

        done = photos_reused + videos_reused
        if on_progress is not None and done:
            on_progress(done, total_items)

        photos_computed = 0
        videos_computed = 0
        video_frames_written = 0
        unreadable = 0
        paused = False

        if photos_todo:
            photo_chunks = [
                photos_todo[i : i + photo_batch]
                for i in range(0, len(photos_todo), photo_batch)
            ]
            photo_executor: ThreadPoolExecutor | None = (
                ThreadPoolExecutor(
                    max_workers=effective_decode_workers,
                    thread_name_prefix="cull-decode",
                )
                if effective_decode_workers > 1
                else None
            )
            next_photo_future: Future[list[tuple[int, Image.Image | None]]] | None = None
            try:
                if photo_executor is not None:
                    next_photo_future = photo_executor.submit(
                        _decode_photo_chunk, photo_chunks[0], thumbs_root
                    )
                for chunk_index, chunk in enumerate(photo_chunks):
                    if should_stop is not None and should_stop():
                        paused = True
                        break
                    if photo_executor is not None:
                        if next_photo_future is None:
                            next_photo_future = photo_executor.submit(
                                _decode_photo_chunk, chunk, thumbs_root
                            )
                        decoded = next_photo_future.result()
                        next_photo_future = None
                        if chunk_index + 1 < len(photo_chunks):
                            next_photo_future = photo_executor.submit(
                                _decode_photo_chunk,
                                photo_chunks[chunk_index + 1],
                                thumbs_root,
                            )
                    else:
                        decoded = _decode_photo_chunk(chunk, thumbs_root)
                    loaded_ids: list[int] = []
                    loaded_images: list[Image.Image] = []
                    for pid, maybe_image in decoded:
                        if maybe_image is None:
                            unreadable += 1
                        else:
                            loaded_ids.append(pid)
                            loaded_images.append(maybe_image)
                    if loaded_images:
                        try:
                            blobs = active_encoder.encode_images(loaded_images)
                        finally:
                            for img in loaded_images:
                                img.close()
                        for pid, raw_blob in zip(loaded_ids, blobs, strict=True):
                            vec = _l2_normalize(_decode_encoder_blob(raw_blob, active_dim))
                            f32_blob = pack_f32(vec)
                            db.execute(
                                "INSERT INTO embedding (photo_id, kind, dim, vec, computed_at)"
                                " VALUES (?, ?, ?, ?, ?)"
                                " ON CONFLICT(photo_id, kind) DO UPDATE SET"
                                " dim = excluded.dim, vec = excluded.vec,"
                                " computed_at = excluded.computed_at",
                                (pid, active_kind, len(vec), f32_blob, now),
                            )
                            photos_computed += 1
                        db.commit()
                    done += len(chunk)
                    if on_progress is not None:
                        on_progress(done, total_items)
            finally:
                if next_photo_future is not None:
                    if next_photo_future.cancel():
                        next_photo_future = None
                    else:
                        try:
                            leftover_photos = next_photo_future.result()
                        except Exception:
                            leftover_photos = []
                        for _, leftover_img in leftover_photos:
                            if leftover_img is not None:
                                leftover_img.close()
                if photo_executor is not None:
                    photo_executor.shutdown(wait=True, cancel_futures=True)

        if videos_todo:
            pending_frames: list[tuple[int, int, Image.Image]] = []
            # pid -> (该视频总帧数, 已编码的 (offset_ms, f16_blob))
            video_buffers: dict[int, tuple[int, list[tuple[int, bytes]]]] = {}

            def _persist_encoded_video(pid: int, encoded: list[tuple[int, bytes]]) -> None:
                db.execute(
                    "DELETE FROM video_frame_embedding WHERE photo_id = ? AND kind = ?",
                    (pid, active_kind),
                )
                for offset_ms, f16_blob in encoded:
                    db.execute(
                        "INSERT INTO video_frame_embedding"
                        " (photo_id, offset_ms, kind, dim, vec, computed_at)"
                        " VALUES (?, ?, ?, ?, ?, ?)"
                        " ON CONFLICT(photo_id, offset_ms, kind) DO UPDATE SET"
                        " dim = excluded.dim, vec = excluded.vec,"
                        " computed_at = excluded.computed_at",
                        (pid, int(offset_ms), active_kind, active_dim, f16_blob, now),
                    )
                db.commit()

            def _flush_pending_frames(*, force: bool = False) -> None:
                nonlocal done, videos_computed, video_frames_written
                while pending_frames and (force or len(pending_frames) >= video_batch):
                    take = min(video_batch, len(pending_frames))
                    chunk = pending_frames[:take]
                    del pending_frames[:take]
                    imgs = [img for _pid, _offset_ms, img in chunk]
                    try:
                        frame_blobs = active_encoder.encode_images(imgs)
                    finally:
                        for img in imgs:
                            img.close()
                    touched: list[int] = []
                    for (pid, offset_ms, _img), raw_blob in zip(chunk, frame_blobs, strict=True):
                        vec = _l2_normalize(_decode_encoder_blob(raw_blob, active_dim))
                        total, encoded = video_buffers[pid]
                        encoded.append((offset_ms, pack_f16(vec)))
                        if pid not in touched:
                            touched.append(pid)
                    for pid in touched:
                        total, encoded = video_buffers[pid]
                        if len(encoded) >= total:
                            _persist_encoded_video(pid, encoded)
                            del video_buffers[pid]
                            videos_computed += 1
                            video_frames_written += total
                            done += 1
                            if on_progress is not None:
                                on_progress(done, total_items)

            def _process_video_result(
                pid: int,
                ok: bool,
                keyframes: list[tuple[int, Image.Image]],
            ) -> None:
                nonlocal unreadable, done
                if not ok or not keyframes:
                    _close_keyframes(keyframes)
                    unreadable += 1
                    done += 1
                    if on_progress is not None:
                        on_progress(done, total_items)
                    return
                video_buffers[pid] = (len(keyframes), [])
                for offset_ms, image in keyframes:
                    pending_frames.append((pid, int(offset_ms), image))
                _flush_pending_frames()

            try:
                if not active_video.is_available():
                    for _pid, _path, _duration_ms in videos_todo:
                        if should_stop is not None and should_stop():
                            paused = True
                            break
                        unreadable += 1
                        done += 1
                        if on_progress is not None:
                            on_progress(done, total_items)
                elif effective_video_workers > 1 and len(videos_todo) > 1:
                    video_executor = ThreadPoolExecutor(
                        max_workers=effective_video_workers,
                        thread_name_prefix="cull-video",
                    )
                    pending_videos: dict[
                        int, Future[tuple[bool, list[tuple[int, Image.Image]]]]
                    ] = {}
                    next_submit = 0
                    window = max(1, effective_video_workers)

                    def _fill_video_window() -> None:
                        nonlocal next_submit
                        while next_submit < len(videos_todo) and len(pending_videos) < window:
                            _vpid, vpath, vduration = videos_todo[next_submit]
                            pending_videos[next_submit] = video_executor.submit(
                                _extract_video_keyframes,
                                active_video,
                                vpath,
                                vduration,
                                max_video_frames,
                            )
                            next_submit += 1

                    try:
                        _fill_video_window()
                        for index, (pid, _vpath, _vduration) in enumerate(videos_todo):
                            if should_stop is not None and should_stop():
                                paused = True
                                break
                            pending_future = pending_videos.pop(index, None)
                            if pending_future is None:
                                _vpid, vpath, vduration = videos_todo[index]
                                ok, keyframes = _extract_video_keyframes(
                                    active_video, vpath, vduration, max_video_frames
                                )
                            else:
                                ok, keyframes = pending_future.result()
                            _fill_video_window()
                            _process_video_result(pid, ok, keyframes)
                    finally:
                        for future in pending_videos.values():
                            future.cancel()
                        video_executor.shutdown(wait=True, cancel_futures=True)
                        for future in pending_videos.values():
                            if future.cancelled():
                                continue
                            try:
                                _, leftover_frames = future.result()
                            except Exception:
                                continue
                            _close_keyframes(leftover_frames)
                else:
                    for pid, path, duration_ms in videos_todo:
                        if should_stop is not None and should_stop():
                            paused = True
                            break
                        ok, keyframes = _extract_video_keyframes(
                            active_video, path, duration_ms, max_video_frames
                        )
                        _process_video_result(pid, ok, keyframes)
                # 暂停或全部抽完时把已攒的帧冲刷掉：不丢已完成视频，且关闭所有图片
                _flush_pending_frames(force=True)
            finally:
                for _pid, _offset_ms, img in pending_frames:
                    img.close()
                pending_frames.clear()

    return SemanticIndexReport(
        indexed_at=now,
        kind=active_kind,
        dim=active_dim,
        available=True,
        reason=None,
        photos_total=len(photo_rows),
        photos_computed=photos_computed,
        photos_reused=photos_reused,
        videos_total=len(video_rows),
        videos_computed=videos_computed,
        videos_reused=videos_reused,
        video_frames_written=video_frames_written,
        unreadable=unreadable,
        paused=paused,
    )


@dataclass(frozen=True)
class _CachedVectorMatrix:
    signature: tuple[int, str | None]
    ids: list[int]
    offsets: list[int]
    matrix: Any


class _VectorMatrixCache:
    """进程内线程安全的语义向量矩阵缓存，按库路径 + kind + 媒体域隔离。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._entries: dict[tuple[str, str, str], _CachedVectorMatrix] = {}

    def get(
        self, key: tuple[str, str, str], signature: tuple[int, str | None]
    ) -> _CachedVectorMatrix | None:
        with self._lock:
            entry = self._entries.get(key)
        if entry is None or entry.signature != signature:
            return None
        return entry

    def put(self, key: tuple[str, str, str], entry: _CachedVectorMatrix) -> None:
        with self._lock:
            self._entries[key] = entry

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)


_VECTOR_MATRIX_CACHE: Final = _VectorMatrixCache()


def _optional_numpy() -> Any | None:
    try:
        import numpy as np
    except ImportError:
        return None
    return np


def _vector_matrix_signature(
    db: sqlite3.Connection,
    *,
    kind: str,
    dim: int,
    scope: str,
) -> tuple[int, str | None]:
    if scope == "photo":
        row = db.execute(
            "SELECT COUNT(*), MAX(e.computed_at) FROM embedding e"
            " JOIN photo p ON p.id = e.photo_id"
            " WHERE p.missing_at IS NULL AND p.media_kind = 'photo'"
            " AND e.kind = ? AND e.dim = ?",
            (kind, dim),
        ).fetchone()
    else:
        row = db.execute(
            "SELECT COUNT(*), MAX(v.computed_at) FROM video_frame_embedding v"
            " JOIN photo p ON p.id = v.photo_id"
            " WHERE p.missing_at IS NULL AND p.media_kind = 'video'"
            " AND v.kind = ? AND v.dim = ?",
            (kind, dim),
        ).fetchone()
    if row is None:
        return (0, None)
    return (
        int(row[0] or 0),
        None if row[1] is None else str(row[1]),
    )


def _normalize_matrix_rows(np: Any, matrix: Any) -> Any:
    norms = np.linalg.norm(matrix, axis=1, keepdims=True)
    safe = np.where(norms > 1e-12, norms, 1.0)
    return (matrix / safe).astype(np.float32, copy=False)


def _load_photo_vector_matrix(
    db: sqlite3.Connection,
    db_path: Path,
    np: Any,
    kind: str,
    dim: int,
) -> _CachedVectorMatrix:
    key = (str(db_path.resolve()), kind, "photo")
    signature = _vector_matrix_signature(db, kind=kind, dim=dim, scope="photo")
    cached = _VECTOR_MATRIX_CACHE.get(key, signature)
    if cached is not None:
        return cached

    rows = db.execute(
        "SELECT e.photo_id, e.vec FROM embedding e"
        " JOIN photo p ON p.id = e.photo_id"
        " WHERE p.missing_at IS NULL AND p.media_kind = 'photo'"
        " AND e.kind = ? AND e.dim = ? ORDER BY e.photo_id",
        (kind, dim),
    ).fetchall()
    expected_bytes = dim * 4
    ids: list[int] = []
    blobs: list[bytes] = []
    for pid, blob in rows:
        raw = bytes(blob)
        if len(raw) == expected_bytes:
            ids.append(int(pid))
            blobs.append(raw)
    if blobs:
        matrix = (
            np.frombuffer(b"".join(blobs), dtype="<f4")
            .reshape(len(blobs), dim)
            .astype(np.float32, copy=True)
        )
        matrix = _normalize_matrix_rows(np, matrix)
    else:
        matrix = np.zeros((0, dim), dtype=np.float32)
    entry = _CachedVectorMatrix(
        signature=signature,
        ids=ids,
        offsets=[],
        matrix=matrix,
    )
    _VECTOR_MATRIX_CACHE.put(key, entry)
    return entry


def _load_video_vector_matrix(
    db: sqlite3.Connection,
    db_path: Path,
    np: Any,
    kind: str,
    dim: int,
) -> _CachedVectorMatrix:
    key = (str(db_path.resolve()), kind, "video")
    signature = _vector_matrix_signature(db, kind=kind, dim=dim, scope="video")
    cached = _VECTOR_MATRIX_CACHE.get(key, signature)
    if cached is not None:
        return cached

    rows = db.execute(
        "SELECT v.photo_id, v.offset_ms, v.vec FROM video_frame_embedding v"
        " JOIN photo p ON p.id = v.photo_id"
        " WHERE p.missing_at IS NULL AND p.media_kind = 'video'"
        " AND v.kind = ? AND v.dim = ? ORDER BY v.photo_id, v.offset_ms",
        (kind, dim),
    ).fetchall()
    expected_bytes = dim * 2
    ids: list[int] = []
    offsets: list[int] = []
    blobs: list[bytes] = []
    for pid, offset_ms, blob in rows:
        raw = bytes(blob)
        if len(raw) == expected_bytes:
            ids.append(int(pid))
            offsets.append(int(offset_ms))
            blobs.append(raw)
    if blobs:
        matrix = (
            np.frombuffer(b"".join(blobs), dtype="<f2")
            .reshape(len(blobs), dim)
            .astype(np.float32, copy=True)
        )
        matrix = _normalize_matrix_rows(np, matrix)
    else:
        matrix = np.zeros((0, dim), dtype=np.float32)
    entry = _CachedVectorMatrix(
        signature=signature,
        ids=ids,
        offsets=offsets,
        matrix=matrix,
    )
    _VECTOR_MATRIX_CACHE.put(key, entry)
    return entry


def _score_vector_matrix(
    np: Any,
    entry: _CachedVectorMatrix,
    query_vec: Sequence[float],
) -> list[float]:
    if not entry.ids:
        return []
    q = np.asarray(query_vec, dtype=np.float32)
    return [float(x) for x in (entry.matrix @ q).tolist()]


def _dot_matrix_f32(blobs: Sequence[bytes], query_vec: Sequence[float]) -> list[float]:
    if not blobs:
        return []
    try:
        import numpy as np
    except ImportError:
        return [
            sum(a * b for a, b in zip(unpack_f32(blob), query_vec, strict=False))
            for blob in blobs
        ]

    dim = len(query_vec)
    q = np.asarray(query_vec, dtype=np.float32)
    mat = np.frombuffer(b"".join(blobs), dtype="<f4").reshape(len(blobs), dim)
    return [float(x) for x in (mat @ q).tolist()]


def _dot_matrix_f16(blobs: Sequence[bytes], query_vec: Sequence[float]) -> list[float]:
    if not blobs:
        return []
    try:
        import numpy as np
    except ImportError:
        return [
            sum(a * b for a, b in zip(unpack_f16(blob), query_vec, strict=False))
            for blob in blobs
        ]

    dim = len(query_vec)
    q = np.asarray(query_vec, dtype=np.float32)
    mat = np.frombuffer(b"".join(blobs), dtype="<f2").reshape(len(blobs), dim).astype(np.float32)
    return [float(x) for x in (mat @ q).tolist()]


def _fetch_photo_embeddings(
    db: sqlite3.Connection,
    photo_ids: Sequence[int],
    *,
    kind: str,
    dim: int,
) -> list[tuple[int, bytes]]:
    rows: list[tuple[int, bytes]] = []
    expected_bytes = dim * 4
    for start in range(0, len(photo_ids), _SQL_CHUNK_SIZE):
        chunk = photo_ids[start : start + _SQL_CHUNK_SIZE]
        placeholders = ",".join("?" for _ in chunk)
        sql = (
            f"SELECT photo_id, vec FROM embedding"
            f" WHERE kind = ? AND dim = ? AND photo_id IN ({placeholders})"
        )
        for pid, blob in db.execute(sql, (kind, dim, *chunk)).fetchall():
            raw = bytes(blob)
            if len(raw) == expected_bytes:
                rows.append((int(pid), raw))
    return rows


def _fetch_video_frame_embeddings(
    db: sqlite3.Connection,
    video_ids: Sequence[int],
    *,
    kind: str,
    dim: int,
) -> list[tuple[int, int, bytes]]:
    rows: list[tuple[int, int, bytes]] = []
    expected_bytes = dim * 2
    for start in range(0, len(video_ids), _SQL_CHUNK_SIZE):
        chunk = video_ids[start : start + _SQL_CHUNK_SIZE]
        placeholders = ",".join("?" for _ in chunk)
        sql = (
            f"SELECT photo_id, offset_ms, vec FROM video_frame_embedding"
            f" WHERE kind = ? AND dim = ? AND photo_id IN ({placeholders})"
            f" ORDER BY photo_id, offset_ms"
        )
        for pid, offset_ms, blob in db.execute(sql, (kind, dim, *chunk)).fetchall():
            raw = bytes(blob)
            if len(raw) == expected_bytes:
                rows.append((int(pid), int(offset_ms), raw))
    return rows


def search_library(
    db_path: Path,
    *,
    query: str = "",
    media: str = "all",
    place: str | None = None,
    limit: int = 60,
    encoder: SemanticEncoder | None = None,
    model_dir: Path | None = None,
    min_score: float | None = DEFAULT_MIN_SCORE,
    include_weak: bool = False,
) -> SearchReport:
    """联合地点 / 媒体过滤与 SigLIP2 语义矩阵点积检索照片与视频关键帧。

    * 纯地点或纯媒体查询不依赖 SigLIP2 权重，即使未下载权重也能正常工作；
    * 视频按 ``photo_id`` 聚合，保留得分最高帧的 ``best_offset_ms``；
    * 结果严格按相关性降序返回（不做美学打分，守 P1）。
    """
    active_encoder: SemanticEncoder = (
        default_encoder(model_dir=model_dir) if encoder is None else encoder
    )
    semantic_available = active_encoder.is_available()
    effective_limit = max(1, limit)

    with store.connect(db_path.resolve()) as db:
        known_places = [
            str(row[0])
            for row in db.execute(
                "SELECT DISTINCT place_name FROM photo_place ORDER BY place_name"
            ).fetchall()
            if row[0]
        ]
        known_persons = store.list_named_persons(db)
        parsed = parse_query(query, known_places, known_persons)
        effective_person = parsed.person_filter

        explicit_place = place.strip() if place is not None and place.strip() else None
        raw_place = explicit_place if explicit_place is not None else parsed.place_filter
        matched_places = (
            places.match_known_places(raw_place, known_places) if raw_place is not None else ()
        )
        if raw_place is None:
            effective_place: str | None = None
        elif matched_places:
            effective_place = matched_places[0]
        else:
            effective_place = raw_place

        normalized_media = media.strip().lower()
        if normalized_media in {"photo", "video"}:
            effective_media = normalized_media
        elif parsed.media_filter in {"photo", "video"}:
            effective_media = parsed.media_filter
        else:
            effective_media = "all"

        where_clauses = ["p.missing_at IS NULL"]
        params: list[object] = []
        if effective_media in {"photo", "video"}:
            where_clauses.append("p.media_kind = ?")
            params.append(effective_media)
        if raw_place is not None:
            if matched_places:
                placeholders = ",".join("?" for _ in matched_places)
                where_clauses.append(f"(pl.place_name IN ({placeholders}) OR pl.place_name LIKE ?)")
                params.extend(matched_places)
                params.append(f"%{raw_place}%")
            else:
                normalized_raw = places.normalize_place_query(raw_place)
                where_clauses.append("pl.place_name LIKE ?")
                params.append(f"%{normalized_raw or raw_place}%")
        if effective_person is not None:
            where_clauses.append(
                "EXISTS (SELECT 1 FROM face_detection fd"
                " JOIN person_cluster pc ON pc.id = fd.cluster_id"
                " WHERE fd.photo_id = p.id AND pc.name = ?)"
            )
            params.append(effective_person)

        candidate_sql = (
            "SELECT p.id, p.media_kind, pl.place_name, pl.source,"
            " p.path, p.taken_local, p.width, p.height, p.duration_ms, p.size"
            " FROM photo p"
            " LEFT JOIN photo_place pl ON pl.photo_id = p.id"
            f" WHERE {' AND '.join(where_clauses)}"
            " ORDER BY COALESCE(p.taken_at_utc, p.taken_local, '') DESC, p.id DESC"
        )
        candidates = db.execute(candidate_sql, params).fetchall()

        candidate_meta: dict[
            int,
            tuple[
                str,
                SearchPlace | None,
                str,
                str | None,
                int | None,
                int | None,
                int | None,
                int,
            ],
        ] = {}
        ordered_candidate_ids: list[int] = []
        photo_ids: list[int] = []
        video_ids: list[int] = []
        for row in candidates:
            pid = int(row[0])
            media_kind = str(row[1])
            place_obj = (
                SearchPlace(place_name=str(row[2]), source=str(row[3]))
                if row[2] is not None and row[3] is not None
                else None
            )
            path_str = str(row[4]) if row[4] is not None else ""
            taken_local = str(row[5]) if row[5] is not None else None
            width = int(row[6]) if row[6] is not None else None
            height = int(row[7]) if row[7] is not None else None
            duration_ms = int(row[8]) if row[8] is not None else None
            size = int(row[9]) if row[9] is not None else 0
            candidate_meta[pid] = (
                media_kind,
                place_obj,
                path_str,
                taken_local,
                width,
                height,
                duration_ms,
                size,
            )
            ordered_candidate_ids.append(pid)
            if media_kind == "video":
                video_ids.append(pid)
            else:
                photo_ids.append(pid)

        caption_cache: dict[int, store.PhotoCaption | None] = {}

        def _caption_for(pid: int) -> store.PhotoCaption | None:
            if pid not in caption_cache:
                caption_cache[pid] = store.get_photo_caption(db, pid)
            return caption_cache[pid]

        person_names_by_photo: dict[int, tuple[str, ...]] = {}
        if ordered_candidate_ids:
            buckets: dict[int, list[str]] = {}
            for start in range(0, len(ordered_candidate_ids), _SQL_CHUNK_SIZE):
                chunk = ordered_candidate_ids[start : start + _SQL_CHUNK_SIZE]
                placeholders = ",".join("?" for _ in chunk)
                rows = db.execute(
                    "SELECT fd.photo_id, pc.name FROM face_detection fd"
                    " JOIN person_cluster pc ON pc.id = fd.cluster_id"
                    f" WHERE pc.name != '' AND fd.photo_id IN ({placeholders})"
                    " ORDER BY pc.name, fd.id",
                    chunk,
                ).fetchall()
                for photo_id_raw, name_raw in rows:
                    name = str(name_raw).strip()
                    if not name:
                        continue
                    bucket = buckets.setdefault(int(photo_id_raw), [])
                    if name not in bucket:
                        bucket.append(name)
            person_names_by_photo = {
                pid: tuple(names) for pid, names in buckets.items()
            }

        resolved_object_labels = (
            objects.resolve_object_labels(parsed.semantic_query)
            if parsed.semantic_query
            else ()
        )
        object_matches_by_photo: dict[int, tuple[str, ...]] = {}
        if resolved_object_labels:
            raw_matches = store.object_matches_for_photos(
                db,
                resolved_object_labels,
                limit=max(1, len(candidate_meta)),
            )
            object_matches_by_photo = {
                pid: labels
                for pid, labels in raw_matches.items()
                if pid in candidate_meta
            }
        object_ids = list(object_matches_by_photo)
        object_rank = {pid: rank + 1 for rank, pid in enumerate(object_ids)}

        def _make_hit(
            pid: int,
            *,
            score: float | None,
            best_offset_ms: int | None,
            match_sources: tuple[str, ...] = (),
        ) -> SearchHit:
            mk, place_obj, path_str, taken_local, width, height, duration_ms, size = (
                candidate_meta[pid]
            )
            caption = _caption_for(pid)
            return SearchHit(
                photo_id=pid,
                media_kind=mk,
                score=score,
                best_offset_ms=best_offset_ms,
                place=place_obj,
                path=path_str,
                taken_local=taken_local,
                width=width,
                height=height,
                duration_ms=duration_ms,
                size=size,
                caption_summary=None if caption is None else caption.summary,
                caption_tags=() if caption is None else caption.tags,
                match_sources=match_sources,
                matched_objects=object_matches_by_photo.get(pid, ()),
                persons=person_names_by_photo.get(pid, ()),
            )

        # 纯人物 / 纯地点 / 纯媒体查询：无需语义权重即可工作
        if not parsed.semantic_query:
            pure_sources: list[str] = []
            if effective_person is not None:
                pure_sources.append("person")
            if effective_place is not None:
                pure_sources.append("place")
            if not pure_sources:
                pure_sources.append("place")
            pure_match_sources = tuple(pure_sources)
            hits = tuple(
                _make_hit(
                    pid,
                    score=None,
                    best_offset_ms=None,
                    match_sources=pure_match_sources,
                )
                for pid in ordered_candidate_ids[:effective_limit]
            )
            return SearchReport(
                query=query,
                parsed=parsed,
                media=effective_media,
                place=effective_place,
                semantic_available=semantic_available,
                reason=None,
                total=len(ordered_candidate_ids),
                hits=hits,
            )

        caption_stats = store.caption_index_stats(db)
        object_stats = store.object_index_stats(db)
        raw_fts_ids = store.search_captions_fts(db, parsed.semantic_query)
        fts_ids = [pid for pid in raw_fts_ids if pid in candidate_meta]
        fts_rank = {pid: rank + 1 for rank, pid in enumerate(fts_ids)}

        if not semantic_available:
            if fts_ids or object_ids:
                fallback_ids = list(dict.fromkeys([*fts_ids, *object_ids]))
                fallback_hits: list[SearchHit] = []
                for pid in fallback_ids[:effective_limit]:
                    fallback_sources: list[str] = []
                    if pid in fts_rank:
                        fallback_sources.append("fts")
                    if pid in object_rank:
                        fallback_sources.append("object")
                    fallback_hits.append(
                        _make_hit(
                            pid,
                            score=None,
                            best_offset_ms=None,
                            match_sources=tuple(fallback_sources),
                        )
                    )
                return SearchReport(
                    query=query,
                    parsed=parsed,
                    media=effective_media,
                    place=effective_place,
                    semantic_available=False,
                    reason="语义模型未就绪，已返回文字理解索引命中",
                    reason_code=None,
                    total=len(fallback_ids),
                    hits=tuple(fallback_hits),
                )
            # 需要语义打分但未就绪：优雅降级并返回清晰原因
            status = siglip2_status(model_dir)
            return SearchReport(
                query=query,
                parsed=parsed,
                media=effective_media,
                place=effective_place,
                semantic_available=False,
                reason=status.reason or "尚未下载语义检索模型",
                reason_code="encoder_unavailable",
                total=0,
                hits=(),
            )

        active_kind = active_encoder.kind
        active_dim = active_encoder.dim
        indexed_photos_count = int(
            db.execute(
                "SELECT COUNT(*) FROM embedding e"
                " JOIN photo p ON p.id = e.photo_id"
                " WHERE p.missing_at IS NULL AND p.media_kind = 'photo'"
                " AND e.kind = ? AND e.dim = ?",
                (active_kind, active_dim),
            ).fetchone()[0]
        )
        indexed_frames_count = int(
            db.execute(
                "SELECT COUNT(*) FROM video_frame_embedding v"
                " JOIN photo p ON p.id = v.photo_id"
                " WHERE p.missing_at IS NULL AND p.media_kind = 'video'"
                " AND v.kind = ? AND v.dim = ?",
                (active_kind, active_dim),
            ).fetchone()[0]
        )
        if effective_media == "photo":
            scope_indexed = indexed_photos_count
        elif effective_media == "video":
            scope_indexed = indexed_frames_count
        else:
            scope_indexed = indexed_photos_count + indexed_frames_count
        if scope_indexed == 0 and caption_stats.indexed == 0 and object_stats.indexed == 0:
            return SearchReport(
                query=query,
                parsed=parsed,
                media=effective_media,
                place=effective_place,
                semantic_available=True,
                reason="尚未建立画面语义索引",
                reason_code="index_empty",
                total=0,
                hits=(),
            )

        scored: list[SearchHit] = []
        if scope_indexed > 0:
            q_vec = _l2_normalize(active_encoder.encode_text(parsed.semantic_query))
            np = _optional_numpy()
        else:
            q_vec = []
            np = None

        if scope_indexed > 0 and photo_ids:
            if np is not None:
                photo_matrix = _load_photo_vector_matrix(
                    db, db_path, np, active_kind, active_dim
                )
                if photo_matrix.ids:
                    score_by_id = dict(
                        zip(
                            photo_matrix.ids,
                            _score_vector_matrix(np, photo_matrix, q_vec),
                            strict=True,
                        )
                    )
                    for pid in photo_ids:
                        sc = score_by_id.get(pid)
                        if sc is not None:
                            scored.append(
                                _make_hit(pid, score=round(sc, 6), best_offset_ms=None)
                            )
            else:
                photo_embs = _fetch_photo_embeddings(
                    db, photo_ids, kind=active_kind, dim=active_dim
                )
                if photo_embs:
                    scores_list = _dot_matrix_f32([b for _, b in photo_embs], q_vec)
                    for (pid, _), sc in zip(photo_embs, scores_list, strict=True):
                        scored.append(_make_hit(pid, score=round(sc, 6), best_offset_ms=None))

        if scope_indexed > 0 and video_ids:
            if np is not None:
                video_matrix = _load_video_vector_matrix(
                    db, db_path, np, active_kind, active_dim
                )
                if video_matrix.ids:
                    frame_scores = _score_vector_matrix(np, video_matrix, q_vec)
                    allowed_videos = set(video_ids)
                    best_by_video: dict[int, tuple[float, int]] = {}
                    for pid, offset_ms, sc in zip(
                        video_matrix.ids,
                        video_matrix.offsets,
                        frame_scores,
                        strict=True,
                    ):
                        if pid not in allowed_videos:
                            continue
                        prev = best_by_video.get(pid)
                        if prev is None or sc > prev[0] or (sc == prev[0] and offset_ms < prev[1]):
                            best_by_video[pid] = (sc, offset_ms)
                    for pid, (best_sc, best_offset) in best_by_video.items():
                        scored.append(
                            _make_hit(pid, score=round(best_sc, 6), best_offset_ms=best_offset)
                        )
            else:
                frame_embs = _fetch_video_frame_embeddings(
                    db, video_ids, kind=active_kind, dim=active_dim
                )
                if frame_embs:
                    frame_scores = _dot_matrix_f16([b for _, _, b in frame_embs], q_vec)
                    best_by_video = {}
                    for (pid, offset_ms, _), sc in zip(frame_embs, frame_scores, strict=True):
                        prev = best_by_video.get(pid)
                        if prev is None or sc > prev[0] or (sc == prev[0] and offset_ms < prev[1]):
                            best_by_video[pid] = (sc, offset_ms)
                    for pid, (best_sc, best_offset) in best_by_video.items():
                        scored.append(
                            _make_hit(pid, score=round(best_sc, 6), best_offset_ms=best_offset)
                        )

        vector_by_id = {hit.photo_id: hit for hit in scored}
        vector_ranked = sorted(
            scored, key=lambda item: (-(item.score or 0.0), item.photo_id)
        )
        vector_rank = {hit.photo_id: rank + 1 for rank, hit in enumerate(vector_ranked)}

        _rrf_k = 60.0
        all_ids = set(vector_by_id) | set(fts_rank) | set(object_rank)

        def _fusion_key(pid: int) -> tuple[float, int]:
            vec_hit = vector_by_id.get(pid)
            vec_score = 0.0 if vec_hit is None or vec_hit.score is None else vec_hit.score
            fusion = 0.0
            if pid in vector_rank:
                fusion += 1.0 / (_rrf_k + vector_rank[pid])
            if pid in fts_rank:
                fusion += 1.0 / (_rrf_k + fts_rank[pid])
            if pid in object_rank:
                fusion += 1.0 / (_rrf_k + object_rank[pid])
            fusion += max(0.0, vec_score) * 0.05
            return (-fusion, pid)

        fused_hits: list[SearchHit] = []
        filtered_low_score_count = 0
        for pid in sorted(all_ids, key=_fusion_key):
            vec_hit = vector_by_id.get(pid)
            in_fts = pid in fts_rank
            in_object = pid in object_rank
            vec_score = None if vec_hit is None else vec_hit.score
            passes_vector = (
                vec_hit is not None
                and (
                    include_weak
                    or min_score is None
                    or (vec_score if vec_score is not None else 0.0) >= min_score
                )
            )
            if not passes_vector and not in_fts and not in_object:
                filtered_low_score_count += 1
                continue
            sources: list[str] = []
            if passes_vector:
                sources.append("vector")
            if in_fts:
                sources.append("fts")
            if in_object:
                sources.append("object")
            fused_hits.append(
                _make_hit(
                    pid,
                    score=vec_score if passes_vector else None,
                    best_offset_ms=None
                    if not passes_vector or vec_hit is None
                    else vec_hit.best_offset_ms,
                    match_sources=tuple(sources),
                )
            )
        reason_code: str | None = None
        reason: str | None = None
        if filtered_low_score_count > 0 and not fused_hits:
            reason_code = "low_score_filtered"
            reason = "低分结果已过滤，可显示更多弱相关结果"
        return SearchReport(
            query=query,
            parsed=parsed,
            media=effective_media,
            place=effective_place,
            semantic_available=True,
            reason=reason,
            reason_code=reason_code,
            total=len(fused_hits),
            filtered_low_score_count=filtered_low_score_count,
            hits=tuple(fused_hits[:effective_limit]),
        )
