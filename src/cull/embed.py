"""本地视觉嵌入编排与模型管理（B 方案主力，C 方案预留）。

本模块是 ``embedding`` / ``embed_run`` 的唯一写者。
设计纪律：
* 模型访问藏在 ``Embedder`` 协议后：单测注入假适配器，零模型文件跑全量测试（P0）。
* 可选依赖 ``numpy`` / ``onnxruntime`` 延迟导入：未装 ``vision`` 扩展时只报告状态并优雅降级。
* 绝不静默联网、绝不上传图片（P3）：仅显式调用 ``pull_model`` 时从公开镜像下载 ONNX 权重。
"""

from __future__ import annotations

import hashlib
import importlib.util
import math
import os
import sqlite3
import struct
import sys
import urllib.request
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Final, Protocol

from PIL import Image, ImageOps

from cull import imaging, store

DEFAULT_MODEL_KIND: Final = "dinov2-small/1"
DEFAULT_MODEL_DIM: Final = 384
SIGLIP2_MODEL_KIND: Final = "siglip2-b16-224/1"
_SIGLIP2_HF_REPO: Final = "https://huggingface.co/onnx-community/siglip2-base-patch16-224-ONNX/resolve/main"

OK: Final = 0
PARTIAL: Final = 1

_MODEL_DIR_ENV = "CULL_MODEL_DIR"
_ORT_PROVIDERS_ENV: Final = "CULL_ORT_PROVIDERS"
_IMAGENET_MEAN = (0.485, 0.456, 0.406)
_IMAGENET_STD = (0.229, 0.224, 0.225)


class ModelNotReadyError(RuntimeError):
    """本地视觉扩展未安装或权重文件尚未就绪。"""


class UnknownModelError(ValueError):
    """请求了未注册的模型标识。"""


class Embedder(Protocol):
    """视觉编码器统一协议（单测可注入假实现，C 方案可挂接 CLIP/人脸编码器）。"""

    kind: str
    dim: int

    def encode_batch(self, images: Sequence[Image.Image]) -> list[tuple[float, ...]]: ...


@dataclass(frozen=True)
class ModelFileSpec:
    """多文件模型包里的单个文件。"""

    filename: str
    default_url: str
    size_bytes: int | None = None
    sha256: str | None = None


@dataclass(frozen=True)
class ModelSpec:
    kind: str
    label: str
    dim: int
    filename: str
    default_url: str
    input_size: int = 224
    files: tuple[ModelFileSpec, ...] = ()
    subdir: str | None = None

    @property
    def is_multifile(self) -> bool:
        return bool(self.files)


_MODEL_REGISTRY: Final[dict[str, ModelSpec]] = {
    DEFAULT_MODEL_KIND: ModelSpec(
        kind=DEFAULT_MODEL_KIND,
        label="DINOv2-small（本地画面识别）",
        dim=DEFAULT_MODEL_DIM,
        filename="dinov2-small.onnx",
        default_url=(
            "https://huggingface.co/onnx-community/dinov2-small-ONNX/"
            "resolve/main/onnx/model.onnx"
        ),
        input_size=224,
    ),
    SIGLIP2_MODEL_KIND: ModelSpec(
        kind=SIGLIP2_MODEL_KIND,
        label="SigLIP2-base（本地语义检索）",
        dim=768,
        filename="siglip2-b16-224",
        default_url="",
        input_size=224,
        subdir="siglip2-b16-224",
        files=(
            ModelFileSpec(
                filename="vision_model_fp16.onnx",
                default_url=f"{_SIGLIP2_HF_REPO}/onnx/vision_model_fp16.onnx",
            ),
            ModelFileSpec(
                filename="text_model_int8.onnx",
                default_url=f"{_SIGLIP2_HF_REPO}/onnx/text_model_int8.onnx",
            ),
            ModelFileSpec(
                filename="tokenizer.json",
                default_url=f"{_SIGLIP2_HF_REPO}/tokenizer.json",
            ),
        ),
    ),
}


@dataclass(frozen=True)
class ModelStatus:
    kind: str
    label: str
    dim: int
    available: bool
    vision_installed: bool
    weights_present: bool
    weights_path: str
    reason: str | None

    def as_payload(self) -> dict[str, object]:
        return {
            "kind": self.kind,
            "label": self.label,
            "dim": self.dim,
            "available": self.available,
            "vision_installed": self.vision_installed,
            "weights_present": self.weights_present,
            "weights_path": self.weights_path,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class EmbedReport:
    embedded_at: str
    kind: str
    dim: int
    photos: int
    computed: int
    reused: int
    unreadable: int

    def as_payload(self) -> dict[str, object]:
        return {
            "embedded_at": self.embedded_at,
            "kind": self.kind,
            "dim": self.dim,
            "photos": self.photos,
            "computed": self.computed,
            "reused": self.reused,
            "unreadable": self.unreadable,
        }

    @property
    def exit_code(self) -> int:
        return PARTIAL if self.unreadable else OK


@dataclass(frozen=True)
class PullResult:
    kind: str
    weights_path: str
    size_bytes: int
    sha256: str

    def as_payload(self) -> dict[str, object]:
        return {
            "kind": self.kind,
            "weights_path": self.weights_path,
            "size_bytes": self.size_bytes,
            "sha256": self.sha256,
        }


def default_model_dir() -> Path:
    env_dir = os.environ.get(_MODEL_DIR_ENV)
    if env_dir:
        return Path(env_dir).expanduser().resolve()
    return (Path.home() / ".cache" / "cull" / "models").resolve()


def vision_installed() -> bool:
    return (
        importlib.util.find_spec("numpy") is not None
        and importlib.util.find_spec("onnxruntime") is not None
    )


def get_model_spec(kind: str) -> ModelSpec:
    spec = _MODEL_REGISTRY.get(kind)
    if spec is None:
        known = ", ".join(sorted(_MODEL_REGISTRY))
        msg = f"未知视觉模型：{kind}（支持：{known}）"
        raise UnknownModelError(msg)
    return spec


def _runtime_installed(spec: ModelSpec) -> bool:
    if spec.kind.startswith("siglip2"):
        return (
            vision_installed()
            and importlib.util.find_spec("tokenizers") is not None
        )
    return vision_installed()


def resolve_model_files(
    kind: str = DEFAULT_MODEL_KIND,
    *,
    model_dir: Path | None = None,
) -> tuple[Path, ...]:
    """返回模型包需要检查/下载的全部文件路径（单文件模型返回单元素元组）。"""
    spec = get_model_spec(kind)
    base = default_model_dir() if model_dir is None else model_dir.expanduser().resolve()
    if spec.files:
        root = base / (spec.subdir or spec.filename)
        return tuple(root / item.filename for item in spec.files)
    return (base / spec.filename,)


def resolve_weights_path(
    kind: str = DEFAULT_MODEL_KIND,
    *,
    model_dir: Path | None = None,
    model_path: Path | None = None,
) -> Path:
    if model_path is not None:
        return model_path.expanduser().resolve()
    spec = get_model_spec(kind)
    base = default_model_dir() if model_dir is None else model_dir.expanduser().resolve()
    if spec.files:
        return base / (spec.subdir or spec.filename)
    return base / spec.filename


def _files_present(paths: Sequence[Path]) -> bool:
    return bool(paths) and all(path.is_file() and path.stat().st_size > 0 for path in paths)


def list_models(model_dir: Path | None = None) -> list[ModelStatus]:
    statuses: list[ModelStatus] = []
    for spec in _MODEL_REGISTRY.values():
        installed = _runtime_installed(spec)
        path = resolve_weights_path(spec.kind, model_dir=model_dir)
        present = _files_present(resolve_model_files(spec.kind, model_dir=model_dir))
        reason: str | None = None
        if not installed:
            reason = "尚未安装画面识别组件，请运行：uv sync"
        elif not present:
            reason = f"尚未下载本地模型，请运行：uv run cull model pull --model {spec.kind}"
        statuses.append(
            ModelStatus(
                kind=spec.kind,
                label=spec.label,
                dim=spec.dim,
                available=installed and present,
                vision_installed=installed,
                weights_present=present,
                weights_path=str(path),
                reason=reason,
            )
        )
    return statuses


def model_status(
    kind: str = DEFAULT_MODEL_KIND,
    *,
    model_dir: Path | None = None,
    model_path: Path | None = None,
) -> ModelStatus:
    spec = get_model_spec(kind)
    installed = _runtime_installed(spec)
    path = resolve_weights_path(kind, model_dir=model_dir, model_path=model_path)
    if model_path is not None:
        present = path.is_file() and path.stat().st_size > 0
    else:
        present = _files_present(resolve_model_files(kind, model_dir=model_dir))
    reason: str | None = None
    if not installed:
        reason = "尚未安装画面识别组件，请运行：uv sync"
    elif not present:
        reason = f"尚未下载本地模型，请运行：uv run cull model pull --model {spec.kind}"
    return ModelStatus(
        kind=spec.kind,
        label=spec.label,
        dim=spec.dim,
        available=installed and present,
        vision_installed=installed,
        weights_present=present,
        weights_path=str(path),
        reason=reason,
    )


def pull_model(
    kind: str = DEFAULT_MODEL_KIND,
    *,
    model_dir: Path | None = None,
    url: str | None = None,
    progress_cb: Callable[[int, int | None], None] | None = None,
) -> PullResult:
    """显式从公开镜像下载 ONNX 权重（支持单文件与多文件模型包），并计算 SHA-256。"""
    spec = get_model_spec(kind)
    base = default_model_dir() if model_dir is None else model_dir.expanduser().resolve()
    if spec.files:
        root = base / (spec.subdir or spec.filename)
        targets: list[tuple[Path, str]] = [
            (
                root / item.filename,
                item.default_url
                if url is None
                else f"{url.rstrip('/')}/{item.filename}",
            )
            for item in spec.files
        ]
        weights_path = str(root)
    else:
        targets = [(base / spec.filename, spec.default_url if url is None else url)]
        weights_path = str(targets[0][0])

    combined_digest = hashlib.sha256()
    downloaded_total = 0
    final_sha = ""
    for target, source_url in targets:
        target.parent.mkdir(parents=True, exist_ok=True)
        part_path = target.with_suffix(target.suffix + ".part")
        file_digest = hashlib.sha256()
        downloaded = 0
        request = urllib.request.Request(source_url, headers={"User-Agent": "cull-cli/0.1"})
        with urllib.request.urlopen(request, timeout=120) as response:
            content_len = response.headers.get("Content-Length")
            total = int(content_len) if content_len and content_len.isdigit() else None
            with part_path.open("wb") as handle:
                while True:
                    chunk = response.read(1024 * 256)
                    if not chunk:
                        break
                    handle.write(chunk)
                    file_digest.update(chunk)
                    downloaded += len(chunk)
                    if progress_cb is not None:
                        progress_cb(
                            downloaded_total + downloaded,
                            None if total is None else downloaded_total + total,
                        )
        part_path.replace(target)
        file_sha = file_digest.hexdigest()
        downloaded_total += downloaded
        final_sha = file_sha
        combined_digest.update(f"{target.name}:{file_sha}\n".encode())
    if spec.files:
        final_sha = combined_digest.hexdigest()
    return PullResult(
        kind=spec.kind,
        weights_path=weights_path,
        size_bytes=downloaded_total,
        sha256=final_sha,
    )


def _select_ort_providers(
    available: Sequence[str],
    *,
    kind: str = DEFAULT_MODEL_KIND,
    platform: str | None = None,
    env_override: str | None = None,
) -> list[str]:
    """选择 ONNX Runtime 执行后端。

    macOS 上 DINOv2-small 走 CoreML 会触发 86 分区碎片退化（实测慢 4.1×、RSS 8.3GB），
    因此默认优先 CPUExecutionProvider；如需强制指定可通过 ``CULL_ORT_PROVIDERS`` 覆盖。
    """
    avail_set = set(available)
    raw_override = os.environ.get(_ORT_PROVIDERS_ENV) if env_override is None else env_override
    if raw_override is not None and raw_override.strip():
        requested = [item.strip() for item in raw_override.split(",") if item.strip()]
        matched = [p for p in requested if p in avail_set]
        if matched:
            return matched

    plat = sys.platform if platform is None else platform
    if plat == "darwin" and kind.startswith("dinov2-small"):
        preferred: tuple[str, ...] = ("CPUExecutionProvider",)
    else:
        preferred = (
            "CoreMLExecutionProvider",
            "CUDAExecutionProvider",
            "DmlExecutionProvider",
            "CPUExecutionProvider",
        )
    providers = [p for p in preferred if p in avail_set]
    return providers or ["CPUExecutionProvider"]


class OnnxDinov2Embedder:
    """基于 ONNX Runtime 的本地 DINOv2-small 视觉编码器（纯离线，支持 CPU/CUDA/CoreML）。"""

    def __init__(self, weights_path: Path, *, spec: ModelSpec | None = None) -> None:
        resolved_spec = get_model_spec(DEFAULT_MODEL_KIND) if spec is None else spec
        self.kind = resolved_spec.kind
        self.dim = resolved_spec.dim
        self._input_size = resolved_spec.input_size

        try:
            import numpy as np
            import onnxruntime as ort
        except ImportError as exc:
            msg = "未安装视觉扩展，请运行：uv sync"
            raise ModelNotReadyError(msg) from exc

        if not weights_path.is_file():
            msg = f"未找到模型权重：{weights_path}（请先运行 uv run cull model pull）"
            raise ModelNotReadyError(msg)

        providers = _select_ort_providers(ort.get_available_providers(), kind=self.kind)

        self._np = np
        self._session = ort.InferenceSession(str(weights_path), providers=providers)
        self._input_name: str = self._session.get_inputs()[0].name

    def encode_batch(self, images: Sequence[Image.Image]) -> list[tuple[float, ...]]:
        if not images:
            return []
        np = self._np
        size = self._input_size
        mean = np.asarray(_IMAGENET_MEAN, dtype=np.float32).reshape(1, 3, 1, 1)
        std = np.asarray(_IMAGENET_STD, dtype=np.float32).reshape(1, 3, 1, 1)

        batch_arrays = []
        for image in images:
            rgb = image.convert("RGB")
            fitted = ImageOps.fit(rgb, (size, size), method=Image.Resampling.BICUBIC)
            arr = np.asarray(fitted, dtype=np.float32) / 255.0
            batch_arrays.append(np.transpose(arr, (2, 0, 1)))
        tensor = (np.stack(batch_arrays, axis=0) - mean) / std

        outputs = self._session.run(None, {self._input_name: tensor})
        raw = outputs[0]
        # DINOv2 ONNX 通常输出 last_hidden_state (B, seq, D)，取 CLS token [:, 0, :]
        vecs = raw[:, 0, :] if raw.ndim == 3 else raw
        norms = np.linalg.norm(vecs, axis=1, keepdims=True)
        norms = np.where(norms > 1e-12, norms, 1.0)
        normed = vecs / norms
        return [tuple(float(x) for x in row) for row in normed.tolist()]


def load_embedder(
    kind: str = DEFAULT_MODEL_KIND,
    *,
    model_dir: Path | None = None,
    model_path: Path | None = None,
) -> Embedder:
    status = model_status(kind, model_dir=model_dir, model_path=model_path)
    if not status.available:
        raise ModelNotReadyError(status.reason or "本地视觉模型未就绪")
    spec = get_model_spec(kind)
    return OnnxDinov2Embedder(Path(status.weights_path), spec=spec)


def _l2_normalize(vec: Sequence[float]) -> tuple[float, ...]:
    norm = math.sqrt(sum(v * v for v in vec))
    if norm <= 1e-12:
        return tuple(float(v) for v in vec)
    inv = 1.0 / norm
    return tuple(float(v) * inv for v in vec)


def _open_for_embed(path: Path) -> Image.Image | None:
    try:
        with imaging.open_normalized(path, long_edge=512) as img:
            return img.copy()
    except (OSError, imaging.UnreadableImageError, ValueError):
        return None


def embed_library(
    db_path: Path,
    *,
    embedder: Embedder | None = None,
    kind: str = DEFAULT_MODEL_KIND,
    model_dir: Path | None = None,
    model_path: Path | None = None,
    batch_size: int = 16,
    on_progress: Callable[[int, int], None] | None = None,
    progress_cb: Callable[[int, int], None] | None = None,
) -> EmbedReport:
    """增量计算库内照片的视觉向量并落入 ``embedding`` 与 ``embed_run``。"""
    if on_progress is None:
        on_progress = progress_cb  # 兼容旧调用点；新代码统一用 on_progress。
    active_embedder = (
        embedder
        if embedder is not None
        else load_embedder(kind, model_dir=model_dir, model_path=model_path)
    )
    active_kind = active_embedder.kind
    active_dim = active_embedder.dim
    effective_batch = max(1, batch_size)

    with store.connect(db_path.resolve()) as db:
        rows = db.execute(
            "SELECT id, path, size, mtime_ns, indexed_at"
            " FROM photo WHERE missing_at IS NULL AND media_kind = 'photo' ORDER BY id"
        ).fetchall()
        existing = {
            int(row[0]): (int(row[1]), str(row[2]))
            for row in db.execute(
                "SELECT photo_id, dim, computed_at FROM embedding WHERE kind = ?",
                (active_kind,),
            ).fetchall()
        }

        to_compute: list[tuple[int, Path]] = []
        reused = 0
        unreadable = 0

        for photo_id, path_str, size, mtime_ns, indexed_at in rows:
            pid = int(photo_id)
            path = Path(str(path_str))
            cached = existing.get(pid)
            if cached is not None and cached[0] == active_dim and cached[1] >= str(indexed_at):
                try:
                    stat = path.stat()
                except OSError:
                    stat = None
                if (
                    stat is not None
                    and stat.st_size == int(size)
                    and stat.st_mtime_ns == int(mtime_ns)
                ):
                    reused += 1
                    continue
            to_compute.append((pid, path))

        computed = 0
        now = datetime.now(UTC).isoformat(timespec="seconds")
        total_todo = len(to_compute)
        total = len(rows)
        if on_progress is not None and reused:
            on_progress(reused, total)

        for start in range(0, total_todo, effective_batch):
            chunk = to_compute[start : start + effective_batch]
            loaded_ids: list[int] = []
            loaded_images: list[Image.Image] = []
            for pid, path in chunk:
                image = _open_for_embed(path)
                if image is None:
                    unreadable += 1
                else:
                    loaded_ids.append(pid)
                    loaded_images.append(image)

            if loaded_images:
                vectors = active_embedder.encode_batch(loaded_images)
                for img in loaded_images:
                    img.close()
                for pid, raw_vec in zip(loaded_ids, vectors, strict=True):
                    normed = _l2_normalize(raw_vec)
                    blob = struct.pack(f"<{len(normed)}f", *normed)
                    db.execute(
                        "INSERT INTO embedding (photo_id, kind, dim, vec, computed_at)"
                        " VALUES (?, ?, ?, ?, ?)"
                        " ON CONFLICT(photo_id, kind) DO UPDATE SET"
                        " dim = excluded.dim, vec = excluded.vec,"
                        " computed_at = excluded.computed_at",
                        (pid, active_kind, len(normed), blob, now),
                    )
                    computed += 1
                db.commit()

            if on_progress is not None:
                on_progress(reused + min(start + len(chunk), total_todo), total)

        report = EmbedReport(
            embedded_at=now,
            kind=active_kind,
            dim=active_dim,
            photos=len(rows),
            computed=computed,
            reused=reused,
            unreadable=unreadable,
        )
        _record_embed_run(db, report)
        db.commit()
    return report


def _record_embed_run(db: sqlite3.Connection, report: EmbedReport) -> None:
    db.execute(
        "INSERT INTO embed_run ("
        "embedded_at, kind, dim, photos, computed, reused, unreadable"
        ") VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            report.embedded_at,
            report.kind,
            report.dim,
            report.photos,
            report.computed,
            report.reused,
            report.unreadable,
        ),
    )
