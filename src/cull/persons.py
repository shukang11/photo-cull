"""本地人脸检测与增量余弦聚类（v0.5 Phase 2C）。

设计纪律：
* 检测器藏在 ``FaceDetector`` 协议后：单测注入假实现，零权重跑全量测试（P0）。
* 只做可反驳的技术聚类，不做颜值/美学评分（P1）；绝不调用物理删除（P2）。
* ``insightface`` 延迟导入，未安装时安全返回不可用，绝不静默联网下载模型（P3）。
* 增量跳过同一 ``model_kind`` 已检测照片，支持平滑暂停与断点续跑。
"""

from __future__ import annotations

import importlib
import importlib.util
import math
import os
import sqlite3
import struct
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final, Protocol

from PIL import Image

from cull import imaging, store, thumbs

DEFAULT_CLUSTER_THRESHOLD: Final = 0.55
INSIGHTFACE_DIM: Final = 512
_INSIGHTFACE_ROOT_ENV: Final = "CULL_INSIGHTFACE_ROOT"
_FAST_PHOTO_SUFFIXES: Final = frozenset({".jpg", ".jpeg", ".heic", ".heif"})
_VIDEO_SUFFIXES: Final = frozenset({".mov", ".mp4", ".m4v"})
_FACE_THUMB_SIZES: Final = (224, 256, 320, 384, 512, 640, 960, 1280, 1600)


@dataclass(frozen=True)
class DetectedFace:
    """单张人脸的检测结果。"""

    bbox: tuple[float, float, float, float]
    embedding: Sequence[float]
    score: float


class FaceDetector(Protocol):
    """人脸检测与特征提取后端协议（单测注入假实现）。"""

    kind: str
    dim: int

    def is_available(self) -> bool: ...

    def detect_faces(self, image: Image.Image) -> list[DetectedFace]: ...


@dataclass(frozen=True)
class PersonIndexReport:
    """增量人脸索引运行摘要。"""

    indexed_at: str
    model_kind: str
    available: bool
    reason: str | None
    photos_total: int
    photos_computed: int
    photos_reused: int
    unreadable: int
    faces_written: int
    clusters: int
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
            "faces_written": self.faces_written,
            "clusters": self.clusters,
            "paused": self.paused,
        }


def _insightface_installed() -> bool:
    try:
        return importlib.util.find_spec("insightface") is not None
    except (ImportError, ModuleNotFoundError, ValueError):
        return False


class InsightFaceDetector:
    """基于 InsightFace 的懒加载人脸检测器（未安装或本地权重缺失时安全不可用）。"""

    def __init__(
        self,
        *,
        model_name: str = "buffalo_l",
        det_size: tuple[int, int] = (640, 640),
        model_root: Path | None = None,
    ) -> None:
        self.kind = f"insightface-{model_name}/1"
        self.dim = INSIGHTFACE_DIM
        self._model_name = model_name
        self._det_size = det_size
        self._model_root = model_root
        self._app: Any = None

    def _resolve_model_root(self) -> Path:
        if self._model_root is not None:
            return self._model_root.expanduser().resolve()
        env_root = os.environ.get(_INSIGHTFACE_ROOT_ENV)
        if env_root:
            return Path(env_root).expanduser().resolve()
        return (Path.home() / ".insightface").resolve()

    def _model_dir(self) -> Path:
        return self._resolve_model_root() / "models" / self._model_name

    def _weights_present(self) -> bool:
        model_dir = self._model_dir()
        try:
            if not model_dir.is_dir():
                return False
            return any(
                path.is_file() and path.stat().st_size > 0
                for path in model_dir.rglob("*.onnx")
            )
        except OSError:
            return False

    def is_available(self) -> bool:
        return _insightface_installed() and self._weights_present()

    def _ensure_loaded(self) -> Any:
        if self._app is not None:
            return self._app
        if not _insightface_installed():
            raise RuntimeError("尚未安装可选人脸检测后端 insightface")
        model_root = self._resolve_model_root()
        if not self._weights_present():
            raise RuntimeError(
                f"本地缺少 InsightFace 权重：{self._model_dir()}"
                f"（请预置本地模型并设置 {_INSIGHTFACE_ROOT_ENV}）"
            )
        app_module = importlib.import_module("insightface.app")
        app = app_module.FaceAnalysis(
            name=self._model_name,
            root=str(model_root),
            providers=["CPUExecutionProvider"],
        )
        app.prepare(ctx_id=-1, det_size=self._det_size)
        self._app = app
        return app

    def detect_faces(self, image: Image.Image) -> list[DetectedFace]:
        import numpy as np

        app = self._ensure_loaded()
        rgb = image if image.mode == "RGB" else image.convert("RGB")
        # InsightFace 期望 BGR 排列的 ndarray。
        bgr = np.asarray(rgb, dtype=np.uint8)[:, :, ::-1]
        results = app.get(bgr)
        detected: list[DetectedFace] = []
        for face in results:
            bbox_raw = face.bbox
            bbox = (
                float(bbox_raw[0]),
                float(bbox_raw[1]),
                float(bbox_raw[2]),
                float(bbox_raw[3]),
            )
            embedding = getattr(face, "normed_embedding", None)
            if embedding is None:
                embedding = face.embedding
            score = float(getattr(face, "det_score", 1.0))
            detected.append(
                DetectedFace(
                    bbox=bbox,
                    embedding=[float(x) for x in embedding],
                    score=score,
                )
            )
        return detected


def default_face_detector() -> FaceDetector | None:
    """返回可用人脸检测器；未安装可选依赖时返回 None，绝不阻塞主流程。"""
    detector = InsightFaceDetector()
    if not detector.is_available():
        return None
    return detector


def _pack_f32(vec: Sequence[float]) -> bytes:
    if not vec:
        return b""
    return struct.pack(f"<{len(vec)}f", *(float(x) for x in vec))


def _unpack_f32(blob: bytes, dim: int) -> list[float]:
    if dim <= 0 or len(blob) != dim * 4:
        return []
    return [float(x) for x in struct.unpack(f"<{dim}f", blob)]


def _normalize(vec: Sequence[float]) -> list[float]:
    norm = math.sqrt(sum(float(v) * float(v) for v in vec))
    if norm <= 1e-12:
        return [float(v) for v in vec]
    inv = 1.0 / norm
    return [float(v) * inv for v in vec]


def _dot(a: Sequence[float], b: Sequence[float]) -> float:
    return sum(float(x) * float(y) for x, y in zip(a, b, strict=False))


def _open_photo_for_person(
    path: Path,
    *,
    thumbs_root: Path | None,
    mtime_ns: int,
    size: int,
) -> Image.Image | None:
    """优先复用缩略图缓存，其次 JPEG draft / HEIF 快速打开，最后回落原图。"""
    if thumbs_root is not None and path.suffix.lower() not in _VIDEO_SUFFIXES:
        for thumb_size in _FACE_THUMB_SIZES:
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


def cluster_faces(
    db: sqlite3.Connection,
    *,
    threshold: float = DEFAULT_CLUSTER_THRESHOLD,
) -> int:
    """增量余弦聚类：保留已命名簇质心，重新归档未归属人脸并刷新簇统计。

    返回当前库内人物簇总数。
    """
    now = datetime.now(UTC).isoformat(timespec="seconds")
    cluster_rows = db.execute(
        "SELECT id, name FROM person_cluster ORDER BY id"
    ).fetchall()
    named_ids = {int(row[0]) for row in cluster_rows if str(row[1]).strip()}
    unnamed_ids = [int(row[0]) for row in cluster_rows if not str(row[1]).strip()]

    if unnamed_ids:
        placeholders = ",".join("?" for _ in unnamed_ids)
        db.execute(
            f"UPDATE face_detection SET cluster_id = NULL"
            f" WHERE cluster_id IN ({placeholders})",
            unnamed_ids,
        )
        db.execute(
            f"DELETE FROM person_cluster WHERE id IN ({placeholders})",
            unnamed_ids,
        )

    face_rows = db.execute(
        "SELECT id, photo_id, dim, embedding, cluster_id"
        " FROM face_detection ORDER BY id"
    ).fetchall()

    vectors: dict[int, list[float]] = {}
    assigned_cluster: dict[int, int | None] = {}
    dims: dict[int, int] = {}
    for row in face_rows:
        face_id = int(row[0])
        dim = int(row[2])
        vec = _normalize(_unpack_f32(bytes(row[3]), dim))
        if vec:
            vectors[face_id] = vec
            dims[face_id] = dim
        assigned_cluster[face_id] = None if row[4] is None else int(row[4])

    # 已命名簇：用簇内现有成员向量归一化求和得到质心。
    centroids: dict[int, list[float]] = {}
    counts: dict[int, int] = {}
    for face_id, vec in vectors.items():
        cid = assigned_cluster.get(face_id)
        if cid is None or cid not in named_ids:
            continue
        if cid not in centroids:
            centroids[cid] = [0.0] * len(vec)
            counts[cid] = 0
        centroid = centroids[cid]
        for idx, value in enumerate(vec):
            centroid[idx] += value
        counts[cid] += 1
    for cid, centroid in list(centroids.items()):
        centroids[cid] = _normalize(centroid)

    for face_id, vec in vectors.items():
        cid = assigned_cluster.get(face_id)
        if cid is not None and cid in named_ids:
            continue
        best_cid: int | None = None
        best_sim = -2.0
        for candidate_id, centroid in centroids.items():
            if len(centroid) != len(vec):
                continue
            sim = _dot(vec, centroid)
            if sim > best_sim:
                best_sim = sim
                best_cid = candidate_id
        if best_cid is not None and best_sim >= threshold:
            target = best_cid
        else:
            inserted = db.execute(
                "INSERT INTO person_cluster (name, cover_face_id, photo_count, updated_at)"
                " VALUES ('', NULL, 0, ?) RETURNING id",
                (now,),
            ).fetchone()
            if inserted is None:
                raise RuntimeError("创建人物簇失败")
            target = int(inserted[0])
            centroids[target] = list(vec)
            counts[target] = 0
        db.execute(
            "UPDATE face_detection SET cluster_id = ? WHERE id = ?",
            (target, face_id),
        )
        assigned_cluster[face_id] = target
        if target in centroids:
            centroid = centroids[target]
            member_count = counts.get(target, 0)
            merged = [
                centroid[idx] * member_count + vec[idx]
                for idx in range(min(len(centroid), len(vec)))
            ]
            centroids[target] = _normalize(merged) if merged else list(vec)
        else:
            centroids[target] = list(vec)
        counts[target] = counts.get(target, 0) + 1

    # 刷新每个簇的照片数与封面人脸。
    cluster_ids = [
        int(row[0])
        for row in db.execute("SELECT id FROM person_cluster ORDER BY id").fetchall()
    ]
    for cid in cluster_ids:
        stat = db.execute(
            "SELECT COUNT(DISTINCT photo_id), MIN(id) FROM face_detection"
            " WHERE cluster_id = ?",
            (cid,),
        ).fetchone()
        photo_count = int(stat[0] or 0) if stat is not None else 0
        cover_face_id = None if stat is None or stat[1] is None else int(stat[1])
        db.execute(
            "UPDATE person_cluster SET photo_count = ?, cover_face_id = ?, updated_at = ?"
            " WHERE id = ?",
            (photo_count, cover_face_id, now, cid),
        )
    db.commit()
    return len(cluster_ids)


def _unavailable_report(model_kind: str, now: str, reason: str) -> PersonIndexReport:
    return PersonIndexReport(
        indexed_at=now,
        model_kind=model_kind,
        available=False,
        reason=reason,
        photos_total=0,
        photos_computed=0,
        photos_reused=0,
        unreadable=0,
        faces_written=0,
        clusters=0,
        paused=False,
    )


def index_persons(
    db_path: Path,
    *,
    detector: FaceDetector | None = None,
    thumbs_root: Path | None = None,
    should_stop: Callable[[], bool] | None = None,
    on_progress: Callable[[int, int], None] | None = None,
    cluster_threshold: float = DEFAULT_CLUSTER_THRESHOLD,
) -> PersonIndexReport:
    """增量检测活跃照片中的人脸并写入 ``face_detection``，完成后执行聚类。"""
    now = datetime.now(UTC).isoformat(timespec="seconds")
    active_detector: FaceDetector | None = (
        default_face_detector() if detector is None else detector
    )
    if active_detector is None:
        return _unavailable_report("", now, "当前环境未安装人脸检测后端（insightface）")
    model_kind = active_detector.kind
    if not active_detector.is_available():
        return _unavailable_report(model_kind, now, "人脸检测后端尚未就绪")

    with store.connect(db_path.resolve()) as db:
        photo_rows = db.execute(
            "SELECT id, path, size, mtime_ns FROM photo"
            " WHERE missing_at IS NULL AND media_kind = 'photo' ORDER BY id"
        ).fetchall()
        existing = {
            int(row[0])
            for row in db.execute(
                "SELECT DISTINCT photo_id FROM face_detection WHERE model_kind = ?",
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
        faces_written = 0
        paused = False
        for pid, path, size, mtime_ns in todo:
            if should_stop is not None and should_stop():
                paused = True
                break
            image = _open_photo_for_person(
                path, thumbs_root=thumbs_root, mtime_ns=mtime_ns, size=size
            )
            if image is None:
                unreadable += 1
            else:
                try:
                    faces = active_detector.detect_faces(image)
                except Exception:
                    unreadable += 1
                else:
                    rows: list[
                        tuple[tuple[float, float, float, float], bytes, int, float]
                    ] = []
                    for face in faces:
                        vec = _normalize(list(face.embedding))
                        if not vec:
                            continue
                        rows.append(
                            (
                                (
                                    float(face.bbox[0]),
                                    float(face.bbox[1]),
                                    float(face.bbox[2]),
                                    float(face.bbox[3]),
                                ),
                                _pack_f32(vec),
                                len(vec),
                                float(face.score),
                            )
                        )
                    faces_written += store.replace_photo_faces(
                        db, pid, rows, model_kind=model_kind, computed_at=now
                    )
                    db.commit()
                    computed += 1
                finally:
                    image.close()
            done += 1
            if on_progress is not None:
                on_progress(done, total)

        if paused:
            cluster_count = store.person_index_stats(db).clusters
        else:
            cluster_count = cluster_faces(db, threshold=cluster_threshold)
            db.commit()
        return PersonIndexReport(
            indexed_at=now,
            model_kind=model_kind,
            available=True,
            reason=None,
            photos_total=total,
            photos_computed=computed,
            photos_reused=reused,
            unreadable=unreadable,
            faces_written=faces_written,
            clusters=cluster_count,
            paused=paused,
        )
