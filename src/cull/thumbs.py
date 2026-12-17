"""缩略图磁盘缓存：很薄，但把"一张坏图不该让整页 500"关在这里。

缓存键 = ``sha256(path | mtime_ns | size_on_disk | thumb_size)``：文件内容
变了、或请求的尺寸变了，都会落到新键，旧键不删（重跑只补缺）。命名与缓存
位置不是 ``imaging`` 的事，``review`` 只负责把 db 同目录的 ``thumbs/`` 注进来。
"""

from __future__ import annotations

import hashlib
from pathlib import Path

from cull import imaging, video

_FULL = "full"


class ThumbnailCache:
    """``root/<哈希前两位>/<哈希>.jpg``。``get`` 返回 None 表示这张图解不出。"""

    def __init__(
        self, root: Path, *, video_backend: video.VideoBackend | None = None
    ) -> None:
        self._root = root
        self._video_backend = video_backend

    @property
    def root(self) -> Path:
        return self._root

    def get(
        self, photo_id: int, path: Path, size: int, *, media_kind: str = "photo"
    ) -> bytes | None:
        try:
            stat = path.stat()
        except OSError:
            return None
        target = self._target(path, stat.st_mtime_ns, stat.st_size, size)
        if target.is_file():
            return target.read_bytes()
        if media_kind == "video":
            payload = video.render_poster(path, size, backend=self._video_backend)
            if payload is None:
                return None
        else:
            try:
                payload = imaging.render_thumb(path, size)
            except (imaging.UnreadableImageError, OSError):
                return None
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(payload)
        return payload

    def get_full(self, path: Path) -> bytes | None:
        """原分辨率预览（100% 用）。``None`` 与 ``get`` 同一含义：这张图解不出。"""
        try:
            stat = path.stat()
        except OSError:
            return None
        target = self._target(path, stat.st_mtime_ns, stat.st_size, _FULL)
        if target.is_file():
            return target.read_bytes()
        try:
            payload = imaging.render_full(path)
        except (imaging.UnreadableImageError, OSError):
            return None
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(payload)
        return payload

    def _target(self, path: Path, mtime_ns: int, size_on_disk: int, thumb_size: int | str) -> Path:
        return cache_target(self._root, path, mtime_ns, size_on_disk, thumb_size)


def cache_target(
    root: Path,
    path: Path,
    mtime_ns: int,
    size_on_disk: int,
    thumb_size: int | str,
) -> Path:
    """按缓存键规则返回缩略图目标路径（不创建目录、不读盘）。"""
    key = f"{path}|{mtime_ns}|{size_on_disk}|{thumb_size}".encode()
    digest = hashlib.sha256(key).hexdigest()
    return root / digest[:2] / f"{digest}.jpg"


def get_or_create_filmstrip(
    cache_dir: Path,
    content_hash: str,
    source: Path,
    *,
    backend: video.VideoBackend,
    duration_ms: int | None,
    frames: int = 12,
    height: int = 72,
) -> Path:
    """按内容哈希缓存视频胶片条 JPEG；首次生成先写 ``.part`` 再原子替换。

    ``cache_dir`` 是缩略图根目录（即 ``thumbs/``），目标路径为
    ``cache_dir/filmstrip/<hash[:2]>/<hash>.jpg``（非默认尺寸会附加参数后缀，
    避免不同规格互相覆盖）。命中缓存时不调用 ``backend``。
    """
    normalized_frames = max(1, frames)
    normalized_height = max(16, height)
    suffix = "" if (normalized_frames == 12 and normalized_height == 72) else (
        f"_{normalized_frames}x{normalized_height}"
    )
    target = (
        cache_dir
        / "filmstrip"
        / content_hash[:2]
        / f"{content_hash}{suffix}.jpg"
    )
    if target.is_file() and target.stat().st_size > 0:
        return target
    payload = backend.extract_filmstrip(
        source,
        duration_ms=duration_ms,
        frames=normalized_frames,
        height=normalized_height,
    )
    target.parent.mkdir(parents=True, exist_ok=True)
    part = target.with_name(f"{target.name}.part")
    part.write_bytes(payload)
    part.replace(target)
    return target
