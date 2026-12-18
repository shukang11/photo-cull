"""专用物体标签检测与 COCO 80 类中英文归一化（v0.5 Phase 2C）。

设计纪律：
* 检测器藏在 ``ObjectDetector`` 协议后：单测注入假实现，零权重跑全量测试（P0）。
* 只记录可反驳的物体标签与置信度，不做美学打分（P1）；绝不调用物理删除（P2）。
* ``ultralytics`` 延迟导入，未安装时安全返回不可用，绝不静默联网下载模型（P3）。
* 增量跳过同一 ``model_kind`` 已检测照片，优先复用缩略图，支持暂停续跑。
"""

from __future__ import annotations

import importlib
import importlib.util
import os
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final, Protocol

from PIL import Image

from cull import imaging, store, thumbs

DEFAULT_MIN_CONFIDENCE: Final = 0.35
_YOLO_MODEL_DIR_ENV: Final = "CULL_YOLO_MODEL_DIR"
_FAST_PHOTO_SUFFIXES: Final = frozenset({".jpg", ".jpeg", ".heic", ".heif"})
_VIDEO_SUFFIXES: Final = frozenset({".mov", ".mp4", ".m4v"})
_OBJECT_THUMB_SIZES: Final = (224, 256, 320, 384, 512, 640, 960, 1280, 1600)

COCO_LABEL_ZH: Final[dict[str, str]] = {
    "person": "人物",
    "bicycle": "自行车",
    "car": "汽车",
    "motorcycle": "摩托车",
    "airplane": "飞机",
    "bus": "公交车",
    "train": "火车",
    "truck": "卡车",
    "boat": "船",
    "traffic light": "交通灯",
    "fire hydrant": "消防栓",
    "stop sign": "停车标志",
    "parking meter": "停车计时器",
    "bench": "长椅",
    "bird": "鸟",
    "cat": "猫",
    "dog": "狗",
    "horse": "马",
    "sheep": "羊",
    "cow": "牛",
    "elephant": "大象",
    "bear": "熊",
    "zebra": "斑马",
    "giraffe": "长颈鹿",
    "backpack": "背包",
    "umbrella": "雨伞",
    "handbag": "手提包",
    "tie": "领带",
    "suitcase": "行李箱",
    "frisbee": "飞盘",
    "skis": "滑雪板",
    "snowboard": "单板滑雪板",
    "sports ball": "球",
    "kite": "风筝",
    "baseball bat": "棒球棒",
    "baseball glove": "棒球手套",
    "skateboard": "滑板",
    "surfboard": "冲浪板",
    "tennis racket": "网球拍",
    "bottle": "瓶子",
    "wine glass": "酒杯",
    "cup": "杯子",
    "fork": "叉子",
    "knife": "刀",
    "spoon": "勺子",
    "bowl": "碗",
    "banana": "香蕉",
    "apple": "苹果",
    "sandwich": "三明治",
    "orange": "橙子",
    "broccoli": "西兰花",
    "carrot": "胡萝卜",
    "hot dog": "热狗",
    "pizza": "披萨",
    "donut": "甜甜圈",
    "cake": "蛋糕",
    "chair": "椅子",
    "couch": "沙发",
    "potted plant": "盆栽",
    "bed": "床",
    "dining table": "餐桌",
    "toilet": "马桶",
    "tv": "电视",
    "laptop": "电脑",
    "mouse": "鼠标",
    "remote": "遥控器",
    "keyboard": "键盘",
    "cell phone": "手机",
    "microwave": "微波炉",
    "oven": "烤箱",
    "toaster": "烤面包机",
    "sink": "水槽",
    "refrigerator": "冰箱",
    "book": "书",
    "clock": "时钟",
    "vase": "花瓶",
    "scissors": "剪刀",
    "teddy bear": "泰迪熊",
    "hair drier": "吹风机",
    "toothbrush": "牙刷",
}

_EXTRA_ALIASES: Final[dict[str, tuple[str, ...]]] = {
    "人物": ("person",),
    "人": ("person",),
    "people": ("person",),
    "persons": ("person",),
    "cats": ("cat",),
    "猫咪": ("cat",),
    "dogs": ("dog",),
    "狗狗": ("dog",),
    "cars": ("car",),
    "车": ("car",),
    "轿车": ("car",),
    "单车": ("bicycle",),
    "脚踏车": ("bicycle",),
    "bikes": ("bicycle",),
    "boats": ("boat",),
    "小船": ("boat",),
    "杯子": ("cup",),
    "水杯": ("cup",),
    "杯": ("cup",),
    "笔记本电脑": ("laptop",),
    "笔记本": ("laptop",),
    "电脑": ("laptop",),
    "手机": ("cell phone",),
    "电话": ("cell phone",),
    "cellphone": ("cell phone",),
    "比萨": ("pizza",),
    "椅": ("chair",),
    "碗": ("bowl",),
    "鸟": ("bird",),
    "船": ("boat",),
    "猫": ("cat",),
    "狗": ("dog",),
    "汽车": ("car",),
    "自行车": ("bicycle",),
    "蛋糕": ("cake",),
    "披萨": ("pizza",),
    "椅子": ("chair",),
}


def _build_alias_index() -> tuple[
    dict[str, tuple[str, ...]], tuple[tuple[str, tuple[str, ...]], ...]
]:
    index: dict[str, list[str]] = {}
    for label, zh in COCO_LABEL_ZH.items():
        index.setdefault(label.lower(), []).append(label)
        index.setdefault(zh.lower(), []).append(label)
    for alias, labels in _EXTRA_ALIASES.items():
        index.setdefault(alias.lower(), []).extend(labels)
    normalized: dict[str, tuple[str, ...]] = {}
    for alias, alias_labels in index.items():
        normalized[alias] = tuple(dict.fromkeys(alias_labels))
    ordered = tuple(
        sorted(normalized.items(), key=lambda item: (-len(item[0]), item[0]))
    )
    return normalized, ordered


_ALIAS_INDEX, _ORDERED_ALIASES = _build_alias_index()


def resolve_object_labels(query: str) -> tuple[str, ...]:
    """把自由文本中的中英文物体别名解析为规范 COCO 英文标签元组。"""
    normalized = " ".join(query.strip().split()).lower()
    if not normalized:
        return ()
    found: list[str] = []
    exact = _ALIAS_INDEX.get(normalized)
    if exact is not None:
        found.extend(exact)
    for alias, labels in _ORDERED_ALIASES:
        if alias == normalized:
            continue
        if alias.isascii():
            pattern = rf"(?<![a-z0-9]){re.escape(alias)}(?![a-z0-9])"
            if re.search(pattern, normalized) is None:
                continue
        elif alias not in normalized:
            continue
        for label in labels:
            if label not in found:
                found.append(label)
    return tuple(found)


@dataclass(frozen=True)
class DetectedObject:
    """单条物体检测结果。"""

    label: str
    confidence: float
    bbox: tuple[float, float, float, float]


class ObjectDetector(Protocol):
    """物体检测后端协议（单测注入假实现）。"""

    kind: str

    def is_available(self) -> bool: ...

    def detect_objects(
        self, image: Image.Image, *, min_confidence: float = DEFAULT_MIN_CONFIDENCE
    ) -> list[DetectedObject]: ...


@dataclass(frozen=True)
class ObjectIndexReport:
    """增量物体标签索引运行摘要。"""

    indexed_at: str
    model_kind: str
    available: bool
    reason: str | None
    photos_total: int
    photos_computed: int
    photos_reused: int
    unreadable: int
    objects_written: int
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
            "unreadable": self.unreadable,
            "objects_written": self.objects_written,
            "paused": self.paused,
        }


def _ultralytics_installed() -> bool:
    try:
        return importlib.util.find_spec("ultralytics") is not None
    except (ImportError, ModuleNotFoundError, ValueError):
        return False


class YoloObjectDetector:
    """基于 ultralytics YOLO 的懒加载物体检测器（未安装或本地权重缺失时安全不可用）。"""

    def __init__(
        self, *, model_name: str = "yolo11n.pt", model_dir: Path | None = None
    ) -> None:
        self._model_name = model_name
        self._model_dir = model_dir
        self.kind = f"yolo-{Path(model_name).stem}/1"
        self._model: Any = None

    def _resolve_model_path(self) -> Path | None:
        candidate = Path(self._model_name).expanduser()
        try:
            if candidate.is_file() and candidate.stat().st_size > 0:
                return candidate.resolve()
        except OSError:
            return None
        if candidate.is_absolute():
            return None
        configured = self._model_dir
        if configured is None:
            env_dir = os.environ.get(_YOLO_MODEL_DIR_ENV)
            configured = (
                Path(env_dir).expanduser()
                if env_dir
                else Path.home() / ".cache" / "cull" / "models" / "ultralytics"
            )
        path = configured.expanduser() / self._model_name
        try:
            if path.is_file() and path.stat().st_size > 0:
                return path.resolve()
        except OSError:
            return None
        return None

    def is_available(self) -> bool:
        return _ultralytics_installed() and self._resolve_model_path() is not None

    def _ensure_loaded(self) -> Any:
        if self._model is not None:
            return self._model
        if not _ultralytics_installed():
            raise RuntimeError("尚未安装可选物体检测后端 ultralytics")
        model_path = self._resolve_model_path()
        if model_path is None:
            raise RuntimeError(
                f"本地缺少 YOLO 权重：{self._model_name}"
                f"（请预置本地权重并设置 {_YOLO_MODEL_DIR_ENV}）"
            )
        module = importlib.import_module("ultralytics")
        self._model = module.YOLO(str(model_path))
        return self._model

    def detect_objects(
        self, image: Image.Image, *, min_confidence: float = DEFAULT_MIN_CONFIDENCE
    ) -> list[DetectedObject]:
        model = self._ensure_loaded()
        rgb = image if image.mode == "RGB" else image.convert("RGB")
        results = model.predict(
            source=rgb, conf=float(min_confidence), verbose=False
        )
        detected: list[DetectedObject] = []
        for result in results:
            names = getattr(result, "names", {}) or {}
            boxes = getattr(result, "boxes", None)
            if boxes is None:
                continue
            xyxy_values = boxes.xyxy.tolist()
            conf_values = boxes.conf.tolist()
            cls_values = boxes.cls.tolist()
            for coords, conf, cls_id in zip(
                xyxy_values, conf_values, cls_values, strict=False
            ):
                label = str(names.get(int(cls_id), int(cls_id)))
                detected.append(
                    DetectedObject(
                        label=label,
                        confidence=float(conf),
                        bbox=(
                            float(coords[0]),
                            float(coords[1]),
                            float(coords[2]),
                            float(coords[3]),
                        ),
                    )
                )
        return detected


def default_object_detector() -> ObjectDetector | None:
    """返回可用物体检测器；未安装可选依赖时返回 None，绝不阻塞主流程。"""
    detector = YoloObjectDetector()
    if not detector.is_available():
        return None
    return detector


def _open_photo_for_object(
    path: Path,
    *,
    thumbs_root: Path | None,
    mtime_ns: int,
    size: int,
) -> Image.Image | None:
    """优先复用缩略图缓存，其次 JPEG draft / HEIF 快速打开，最后回落原图。"""
    if thumbs_root is not None and path.suffix.lower() not in _VIDEO_SUFFIXES:
        for thumb_size in _OBJECT_THUMB_SIZES:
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
                image.draft("RGB", (1024, 1024))
                image.load()
                rgb = image.convert("RGB")
                if max(rgb.size) > 1024:
                    rgb.thumbnail((1024, 1024), Image.Resampling.BILINEAR)
                return rgb.copy()
        except (OSError, ValueError):
            pass
    try:
        with imaging.open_normalized(path, long_edge=1024) as img:
            return img.convert("RGB").copy()
    except (OSError, imaging.UnreadableImageError, ValueError):
        return None


def _unavailable_report(model_kind: str, now: str, reason: str) -> ObjectIndexReport:
    return ObjectIndexReport(
        indexed_at=now,
        model_kind=model_kind,
        available=False,
        reason=reason,
        photos_total=0,
        photos_computed=0,
        photos_reused=0,
        unreadable=0,
        objects_written=0,
        paused=False,
    )


def index_objects(
    db_path: Path,
    *,
    detector: ObjectDetector | None = None,
    thumbs_root: Path | None = None,
    should_stop: Callable[[], bool] | None = None,
    on_progress: Callable[[int, int], None] | None = None,
) -> ObjectIndexReport:
    """增量检测活跃照片中的物体标签并写入 ``photo_object``。"""
    now = datetime.now(UTC).isoformat(timespec="seconds")
    active_detector: ObjectDetector | None = (
        default_object_detector() if detector is None else detector
    )
    if active_detector is None:
        return _unavailable_report("", now, "当前环境未安装物体检测后端（ultralytics）")
    model_kind = active_detector.kind
    if not active_detector.is_available():
        return _unavailable_report(model_kind, now, "物体检测后端尚未就绪")

    with store.connect(db_path.resolve()) as db:
        photo_rows = db.execute(
            "SELECT id, path, size, mtime_ns FROM photo"
            " WHERE missing_at IS NULL AND media_kind = 'photo' ORDER BY id"
        ).fetchall()
        existing = {
            int(row[0])
            for row in db.execute(
                "SELECT DISTINCT photo_id FROM photo_object WHERE model_kind = ?",
                (model_kind,),
            ).fetchall()
        }
        total = len(photo_rows)
        todo: list[tuple[int, Path, int, int]] = []
        reused = 0
        for row in photo_rows:
            pid = int(row[0])
            if pid in existing:
                reused += 1
                continue
            todo.append((pid, Path(str(row[1])), int(row[2]), int(row[3])))

        done = reused
        if on_progress is not None and done:
            on_progress(done, total)

        computed = 0
        unreadable = 0
        objects_written = 0
        paused = False
        for pid, path, size, mtime_ns in todo:
            if should_stop is not None and should_stop():
                paused = True
                break
            image = _open_photo_for_object(
                path, thumbs_root=thumbs_root, mtime_ns=mtime_ns, size=size
            )
            if image is None:
                unreadable += 1
            else:
                try:
                    objects = active_detector.detect_objects(
                        image, min_confidence=DEFAULT_MIN_CONFIDENCE
                    )
                except Exception:
                    unreadable += 1
                else:
                    rows: list[
                        tuple[str, str, float, tuple[float, float, float, float]]
                    ] = []
                    for obj in objects:
                        label = obj.label.strip()
                        if not label:
                            continue
                        label_zh = COCO_LABEL_ZH.get(label.lower(), label)
                        rows.append(
                            (
                                label,
                                label_zh,
                                float(obj.confidence),
                                (
                                    float(obj.bbox[0]),
                                    float(obj.bbox[1]),
                                    float(obj.bbox[2]),
                                    float(obj.bbox[3]),
                                ),
                            )
                        )
                    objects_written += store.replace_photo_objects(
                        db, pid, rows, model_kind=model_kind, computed_at=now
                    )
                    db.commit()
                    computed += 1
                finally:
                    image.close()
            done += 1
            if on_progress is not None:
                on_progress(done, total)

        return ObjectIndexReport(
            indexed_at=now,
            model_kind=model_kind,
            available=True,
            reason=None,
            photos_total=total,
            photos_computed=computed,
            photos_reused=reused,
            unreadable=unreadable,
            objects_written=objects_written,
            paused=paused,
        )
