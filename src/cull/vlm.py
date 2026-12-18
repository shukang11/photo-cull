"""多设备分档 VLM 深度理解 + 视频 3×3 拼图单次推理（v0.5 Phase 2B）。

设计纪律：
* 推理藏在 ``VlmDescriber`` 协议后：单测注入假实现，零真实权重跑全量测试（P0）。
* VLM 只做可反驳的结构化事实描述（summary / tags / scene / OCR），不打美学分（P1）。
* 绝不调用任何物理删除接口（P2）；绝不静默联网下载模型（P3）。
* 视频最多抽 9 帧拼成 3×3 网格图，单次 VLM 推理即可覆盖整段视频（压缩 8–10x 调用）。
* 增量跳过同一 ``model_kind`` 已计算的资产，支持平滑暂停与断点续跑。
"""

from __future__ import annotations

import importlib
import importlib.util
import json
import os
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final, Protocol

from PIL import Image, ImageOps

from cull import hardware, imaging, store, thumbs, video

CONTACT_SHEET_COLS: Final = 3
CONTACT_SHEET_ROWS: Final = 3
CONTACT_SHEET_TILE_SIZE: Final = 336
VIDEO_CONTACT_MAX_FRAMES: Final = CONTACT_SHEET_COLS * CONTACT_SHEET_ROWS
_CAPTION_THUMB_SIZES: Final = (224, 256, 320, 384, 512, 640, 960, 1280, 1600)
_FAST_PHOTO_SUFFIXES: Final = frozenset({".jpg", ".jpeg", ".heic", ".heif"})
_VIDEO_SUFFIXES: Final = frozenset({".mov", ".mp4", ".m4v"})
_TAG_SPLIT_RE: Final = re.compile(r"[,，、;；\n]+")
_FENCE_RE: Final = re.compile(r"^```(?:json|JSON)?\s*$")
_VLM_MODEL_DIR_ENV: Final = "CULL_VLM_MODEL_DIR"
_VLM_WEIGHT_SUFFIXES: Final = frozenset({".safetensors", ".npz", ".bin", ".pt"})

_VLM_PROMPT: Final = (
    "你是本地照片归档助手。只根据画面中可观察到的事实输出 JSON，不要评价美感。"
    '格式：{"summary": "一句话客观描述", "tags": ["标签1", "标签2"], '
    '"scene": "场景类别", "ocr_text": "画面中可读文字，没有则为空字符串"}。只输出 JSON。'
)
_VLM_CONTACT_SHEET_PROMPT: Final = (
    "这是同一段视频按时间顺序抽取的多帧 3×3 拼图（从左到右、从上到下）。"
    "只根据画面中可观察到的事实输出 JSON，不要评价美感。"
    '格式：{"summary": "整段视频内容的一句话客观描述", "tags": ["标签1", "标签2"], '
    '"scene": "场景类别", "ocr_text": "画面中可读文字，没有则为空字符串"}。只输出 JSON。'
)


@dataclass(frozen=True)
class CaptionResult:
    """单张照片或单段视频的结构化理解结果。"""

    summary: str
    tags: tuple[str, ...]
    scene: str
    ocr_text: str

    def as_payload(self) -> dict[str, object]:
        return {
            "summary": self.summary,
            "tags": list(self.tags),
            "scene": self.scene,
            "ocr_text": self.ocr_text,
        }


@dataclass(frozen=True)
class CaptionIndexReport:
    """增量 caption 索引运行摘要。"""

    indexed_at: str
    model_kind: str
    available: bool
    reason: str | None
    photos_total: int
    photos_computed: int
    photos_reused: int
    videos_total: int
    videos_computed: int
    videos_reused: int
    unreadable: int
    paused: bool = False

    def as_payload(self) -> dict[str, object]:
        return {
            "indexed_at": self.indexed_at,
            "model_kind": self.model_kind,
            "available": self.available,
            "reason": self.reason,
            "photos_total": self.photos_total,
            "photos_computed": self.photos_computed,
            "photos_reused": self.photos_reused,
            "videos_total": self.videos_total,
            "videos_computed": self.videos_computed,
            "videos_reused": self.videos_reused,
            "unreadable": self.unreadable,
            "paused": self.paused,
        }


class VlmDescriber(Protocol):
    """视觉理解后端协议（单测注入假实现，零真实权重跑全量测试）。"""

    kind: str

    def is_available(self) -> bool: ...

    def describe_image(
        self, image: Image.Image, *, is_contact_sheet: bool = False
    ) -> CaptionResult: ...


def build_contact_sheet(
    frames: Sequence[Image.Image],
    *,
    cols: int = CONTACT_SHEET_COLS,
    rows: int = CONTACT_SHEET_ROWS,
    tile_size: int = CONTACT_SHEET_TILE_SIZE,
) -> Image.Image:
    """把视频关键帧按时间顺序拼成 cols×rows 网格图（不足格填深色背景）。"""
    safe_cols = max(1, cols)
    safe_rows = max(1, rows)
    safe_tile = max(1, tile_size)
    sheet = Image.new(
        "RGB", (safe_cols * safe_tile, safe_rows * safe_tile), (18, 18, 20)
    )
    max_tiles = safe_cols * safe_rows
    for index, frame in enumerate(frames[:max_tiles]):
        rgb = frame if frame.mode == "RGB" else frame.convert("RGB")
        tile = ImageOps.fit(
            rgb, (safe_tile, safe_tile), method=Image.Resampling.BILINEAR
        )
        col = index % safe_cols
        row = index // safe_cols
        sheet.paste(tile, (col * safe_tile, row * safe_tile))
        if tile is not rgb and tile is not frame:
            tile.close()
    return sheet


def _coerce_text(value: object) -> str:
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return str(value)
    return ""


def _coerce_tags(value: object) -> tuple[str, ...]:
    if isinstance(value, list):
        raw = parse_tags(value)
        return raw
    if isinstance(value, str):
        return _split_tags(value)
    return ()


def _split_tags(raw: str) -> tuple[str, ...]:
    parts = [part.strip().strip("\"'") for part in _TAG_SPLIT_RE.split(raw)]
    return tuple(dict.fromkeys(part for part in parts if part))


def parse_tags(values: Sequence[object]) -> tuple[str, ...]:
    """把任意 tags 数组归一为去重、去空的字符串元组。"""
    out: list[str] = []
    for item in values:
        if isinstance(item, str):
            text = item.strip()
        elif isinstance(item, (int, float)) and not isinstance(item, bool):
            text = str(item)
        else:
            text = ""
        if text:
            out.append(text)
    return tuple(dict.fromkeys(out))


def _strip_code_fence(raw: str) -> str:
    text = raw.strip()
    if not text.startswith("```"):
        return text
    lines = text.splitlines()
    if lines and _FENCE_RE.match(lines[0].strip()):
        lines = lines[1:]
    if lines and lines[-1].strip().startswith("```"):
        lines = lines[:-1]
    return "\n".join(lines).strip()


def _extract_json_object(text: str) -> object | None:
    try:
        loaded: object = json.loads(text)
    except ValueError:
        pass
    else:
        return loaded
    start = text.find("{")
    end = text.rfind("}")
    if start == -1 or end <= start:
        return None
    try:
        extracted: object = json.loads(text[start : end + 1])
    except ValueError:
        return None
    return extracted


def parse_vlm_caption_json(raw: str) -> CaptionResult:
    """容错解析 VLM 输出：代码块、缺字段、非 JSON 纯文本都能收敛为 CaptionResult。"""
    original = raw.strip()
    if not original:
        return CaptionResult(summary="", tags=(), scene="", ocr_text="")
    cleaned = _strip_code_fence(raw)
    parsed = _extract_json_object(cleaned)
    if not isinstance(parsed, dict):
        return CaptionResult(summary=cleaned or original, tags=(), scene="", ocr_text="")

    summary = ""
    for key in ("summary", "caption", "description"):
        candidate = _coerce_text(parsed.get(key))
        if candidate:
            summary = candidate
            break
    tags = _coerce_tags(parsed.get("tags"))
    scene = _coerce_text(parsed.get("scene"))
    ocr_text = ""
    for key in ("ocr_text", "ocr", "text"):
        candidate = _coerce_text(parsed.get(key))
        if candidate:
            ocr_text = candidate
            break
    return CaptionResult(summary=summary, tags=tags, scene=scene, ocr_text=ocr_text)


def _mlx_vlm_installed() -> bool:
    try:
        return importlib.util.find_spec("mlx_vlm") is not None
    except (ImportError, ModuleNotFoundError, ValueError):
        return False


def _has_local_vlm_weights(path: Path) -> bool:
    """本地 VLM 目录需含 config.json 与至少一个常见权重文件，避免空目录误判可用。"""
    try:
        if not path.is_dir() or not (path / "config.json").is_file():
            return False
        return any(
            child.is_file()
            and child.suffix.lower() in _VLM_WEIGHT_SUFFIXES
            and child.stat().st_size > 0
            for child in path.iterdir()
        )
    except OSError:
        return False


class MlxVlmDescriber:
    """Apple Silicon 上的 MLX VLM 后端（延迟导入 ``mlx_vlm``）。

    未安装可选 ``vlm`` 依赖、``model_kind`` 为空或本地权重缺失时
    ``is_available()`` 为 False，绝不联网下载权重；只有真正调用
    ``describe_image`` 时才导入并加载本地模型目录。
    """

    def __init__(self, model_kind: str, *, model_dir: Path | None = None) -> None:
        self.kind = model_kind.strip()
        self._model_dir = model_dir
        self._model: Any = None
        self._processor: Any = None
        self._loaded = False

    def _local_model_path(self) -> Path | None:
        if not self.kind:
            return None
        direct = Path(self.kind).expanduser()
        if _has_local_vlm_weights(direct):
            return direct.resolve()
        configured = self._model_dir
        if configured is None:
            env_dir = os.environ.get(_VLM_MODEL_DIR_ENV)
            if env_dir:
                configured = Path(env_dir).expanduser()
        if configured is not None:
            explicit = configured.expanduser()
            if _has_local_vlm_weights(explicit):
                return explicit.resolve()
            nested = explicit / self.kind
            if _has_local_vlm_weights(nested):
                return nested.resolve()
        default = Path.home() / ".cache" / "cull" / "models" / "vlm" / self.kind
        if _has_local_vlm_weights(default):
            return default.resolve()
        return None

    def is_available(self) -> bool:
        return bool(self.kind) and _mlx_vlm_installed() and self._local_model_path() is not None

    def _ensure_loaded(self) -> tuple[Any, Any]:
        if self._loaded:
            return self._model, self._processor
        if not self.kind:
            raise RuntimeError("未配置 VLM 模型")
        if not _mlx_vlm_installed():
            raise RuntimeError("尚未安装可选 VLM 后端，请运行：uv sync --extra vlm")
        local_path = self._local_model_path()
        if local_path is None:
            raise RuntimeError(
                f"本地缺少 VLM 模型权重：{self.kind}"
                f"（请预置本地模型目录并设置 {_VLM_MODEL_DIR_ENV}）"
            )
        module = importlib.import_module("mlx_vlm")
        loaded = module.load(str(local_path))
        if isinstance(loaded, tuple) and len(loaded) == 2:
            self._model, self._processor = loaded
        else:
            self._model = loaded
            self._processor = getattr(module, "load_processor", lambda _k: None)(
                str(local_path)
            )
        self._loaded = True
        return self._model, self._processor

    def describe_image(
        self, image: Image.Image, *, is_contact_sheet: bool = False
    ) -> CaptionResult:
        model, processor = self._ensure_loaded()
        module = importlib.import_module("mlx_vlm")
        prompt = _VLM_CONTACT_SHEET_PROMPT if is_contact_sheet else _VLM_PROMPT
        try:
            output = module.generate(
                model,
                processor,
                prompt,
                image=[image],
                max_tokens=512,
            )
        except TypeError:
            output = module.generate(model, processor, prompt, image=image, max_tokens=512)
        raw = output if isinstance(output, str) else getattr(output, "text", str(output))
        return parse_vlm_caption_json(str(raw))


def default_describer(
    profile: hardware.VisionProfile | None = None,
) -> VlmDescriber | None:
    """按性能档位返回可用 VLM 后端；``light`` 或运行时不具备时返回 None。"""
    active_profile = hardware.resolve_vision_profile("auto") if profile is None else profile
    if active_profile.vlm_model_kind is None:
        return None
    describer = MlxVlmDescriber(active_profile.vlm_model_kind)
    if not describer.is_available():
        return None
    return describer


def _open_photo_for_caption(
    path: Path,
    *,
    thumbs_root: Path | None,
    mtime_ns: int,
    size: int,
) -> Image.Image | None:
    """优先复用缩略图缓存，其次 JPEG draft / HEIF 快速打开，最后回落原图归一化。"""
    if thumbs_root is not None and path.suffix.lower() not in _VIDEO_SUFFIXES:
        for thumb_size in _CAPTION_THUMB_SIZES:
            target = thumbs.cache_target(thumbs_root, path, mtime_ns, size, thumb_size)
            if not target.is_file():
                continue
            try:
                with Image.open(target) as cached:
                    if max(cached.size) < 224:
                        continue
                    return cached.convert("RGB").copy()
            except (OSError, ValueError):
                continue
    if path.suffix.lower() in _FAST_PHOTO_SUFFIXES:
        try:
            with Image.open(path) as image:
                image.draft("RGB", (512, 512))
                image.load()
                rgb = image.convert("RGB")
                if max(rgb.size) > 512:
                    rgb.thumbnail((512, 512), Image.Resampling.BILINEAR)
                return rgb.copy()
        except (OSError, ValueError):
            pass
    try:
        with imaging.open_normalized(path, long_edge=1024) as img:
            return img.convert("RGB").copy()
    except (OSError, imaging.UnreadableImageError, ValueError):
        return None


def _unavailable_report(
    model_kind: str, now: str, reason: str
) -> CaptionIndexReport:
    return CaptionIndexReport(
        indexed_at=now,
        model_kind=model_kind,
        available=False,
        reason=reason,
        photos_total=0,
        photos_computed=0,
        photos_reused=0,
        videos_total=0,
        videos_computed=0,
        videos_reused=0,
        unreadable=0,
        paused=False,
    )


def index_captions(
    db_path: Path,
    *,
    describer: VlmDescriber | None = None,
    video_backend: video.VideoBackend | None = None,
    thumbs_root: Path | None = None,
    profile: hardware.VisionProfile | None = None,
    should_stop: Callable[[], bool] | None = None,
    on_progress: Callable[[int, int], None] | None = None,
) -> CaptionIndexReport:
    """增量计算活跃照片与视频的 VLM caption；视频拼 3×3 网格图单次推理。"""
    now = datetime.now(UTC).isoformat(timespec="seconds")
    active_describer: VlmDescriber | None = (
        default_describer(profile) if describer is None else describer
    )
    if active_describer is None:
        return _unavailable_report("", now, "当前档位或环境未启用 VLM 深度理解")
    model_kind = active_describer.kind
    if not active_describer.is_available():
        return _unavailable_report(model_kind, now, "VLM 后端尚未就绪")
    active_video: video.VideoBackend = (
        video.default_backend() if video_backend is None else video_backend
    )

    with store.connect(db_path.resolve()) as db:
        photo_rows = db.execute(
            "SELECT id, path, size, mtime_ns FROM photo"
            " WHERE missing_at IS NULL AND media_kind = 'photo' ORDER BY id"
        ).fetchall()
        video_rows = db.execute(
            "SELECT id, path, size, mtime_ns, duration_ms FROM photo"
            " WHERE missing_at IS NULL AND media_kind = 'video' ORDER BY id"
        ).fetchall()
        existing = {
            int(row[0]): str(row[1])
            for row in db.execute(
                "SELECT photo_id, model_kind FROM photo_caption"
            ).fetchall()
        }

        total_photos = len(photo_rows)
        total_videos = len(video_rows)
        total_items = total_photos + total_videos
        photos_todo: list[tuple[int, Path, int, int]] = []
        photos_reused = 0
        for row in photo_rows:
            pid = int(row[0])
            if existing.get(pid) == model_kind:
                photos_reused += 1
                continue
            photos_todo.append((pid, Path(str(row[1])), int(row[3]), int(row[2])))
        videos_todo: list[tuple[int, Path, int | None]] = []
        videos_reused = 0
        for row in video_rows:
            pid = int(row[0])
            if existing.get(pid) == model_kind:
                videos_reused += 1
                continue
            duration_ms = None if row[4] is None else int(row[4])
            videos_todo.append((pid, Path(str(row[1])), duration_ms))

        done = photos_reused + videos_reused
        if on_progress is not None and done:
            on_progress(done, total_items)

        photos_computed = 0
        videos_computed = 0
        unreadable = 0
        paused = False

        for pid, path, mtime_ns, size in photos_todo:
            if should_stop is not None and should_stop():
                paused = True
                break
            image = _open_photo_for_caption(
                path, thumbs_root=thumbs_root, mtime_ns=mtime_ns, size=size
            )
            if image is None:
                unreadable += 1
            else:
                try:
                    result = active_describer.describe_image(
                        image, is_contact_sheet=False
                    )
                except Exception:
                    unreadable += 1
                else:
                    store.upsert_photo_caption(
                        db,
                        pid,
                        model_kind=model_kind,
                        summary=result.summary,
                        tags=result.tags,
                        scene=result.scene,
                        ocr_text=result.ocr_text,
                        computed_at=now,
                    )
                    db.commit()
                    photos_computed += 1
                finally:
                    image.close()
            done += 1
            if on_progress is not None:
                on_progress(done, total_items)

        if not paused:
            for pid, path, duration_ms in videos_todo:
                if should_stop is not None and should_stop():
                    paused = True
                    break
                frames: list[tuple[int, Image.Image]] = []
                sheet: Image.Image | None = None
                try:
                    frames = active_video.extract_keyframes(
                        path,
                        duration_ms=duration_ms,
                        max_frames=VIDEO_CONTACT_MAX_FRAMES,
                    )
                    if not frames:
                        unreadable += 1
                    else:
                        sheet = build_contact_sheet([image for _, image in frames])
                        result = active_describer.describe_image(
                            sheet, is_contact_sheet=True
                        )
                        store.upsert_photo_caption(
                            db,
                            pid,
                            model_kind=model_kind,
                            summary=result.summary,
                            tags=result.tags,
                            scene=result.scene,
                            ocr_text=result.ocr_text,
                            computed_at=now,
                        )
                        db.commit()
                        videos_computed += 1
                except Exception:
                    unreadable += 1
                finally:
                    for _, frame in frames:
                        frame.close()
                    if sheet is not None:
                        sheet.close()
                done += 1
                if on_progress is not None:
                    on_progress(done, total_items)

        return CaptionIndexReport(
            indexed_at=now,
            model_kind=model_kind,
            available=True,
            reason=None,
            photos_total=total_photos,
            photos_computed=photos_computed,
            photos_reused=photos_reused,
            videos_total=total_videos,
            videos_computed=videos_computed,
            videos_reused=videos_reused,
            unreadable=unreadable,
            paused=paused,
        )
