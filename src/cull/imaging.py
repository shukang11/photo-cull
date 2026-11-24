"""打开相册里的任意一张图片 —— 一次打开动作，两种用途。

为什么只做一个模块：``read_facts`` 要 EXIF，``render_thumb`` 要像素，但两者
共用的是**同一块复杂度** —— "怎么把 HEIC/JPEG 打开"。HEIC 实测约 100ms/张，
谁都不该为一张照片打开两次（模块契约第二节，否决 B）。

三个入口，各有唯一用途：``read_facts``（元数据）、``render_thumb``（缩略图）、
``open_normalized``（M2-1 信号测量，长边 1024）。

边界：

* 只读文件，不写库、不写日志；
* ``UnreadableImageError.reason`` 是索引要记账的事实（``empty`` / ``truncated`` /
  ``not-an-image`` / ``unreadable``），不是程序错误；
* 不碰缓存与命名 —— 那是 ``thumbs`` 的事。

「截断」的判据延续 M0 的真实教训（``78bf7bd``）：**整份文件里找不到 EOI**
才算坏，EOI 之后有尾随字节是合法照片（DJI 实测会追加几百字节）。
"""

from __future__ import annotations

import io
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import pillow_heif
from PIL import ExifTags, Image, UnidentifiedImageError

from cull import signals
from cull.cluster import DeviceKey, TakenAt

pillow_heif.register_heif_opener()

JPEG_SUFFIXES = frozenset({".jpg", ".jpeg"})

_JPEG_MAGIC = b"\xff\xd8\xff"
_JPEG_END = b"\xff\xd9"
_CHUNK = 1 << 20

_EXIF_IFD = ExifTags.IFD.Exif
_MAKE = 271
_MODEL = 272
_DATETIME_ORIGINAL = 36867
_OFFSET_TIME_ORIGINAL = 36881
_SUBSEC_TIME_ORIGINAL = 37521
_BODY_SERIAL_NUMBER = 42033
_LENS_MODEL = 42036

_EXIF_TIME_FORMAT = "%Y:%m:%d %H:%M:%S"
_THUMB_QUALITY = 80
_FULL_QUALITY = 88


class UnreadableImageError(Exception):
    """这张文件不能当成照片读。``reason`` 是本模块对外的唯一诊断。"""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class ImageFacts:
    taken: TakenAt | None
    device: DeviceKey | None
    width: int | None
    height: int | None


def read_facts(path: Path) -> ImageFacts:
    """读出切簇与页面需要的全部图片事实；打不开则抛 ``UnreadableImageError``。"""
    with _open(path) as image:
        exif = image.getexif()
        exif_ifd = exif.get_ifd(_EXIF_IFD)
        width, height = image.size
        return ImageFacts(
            taken=_taken_at(exif_ifd),
            device=_device_key(exif, exif_ifd),
            width=width,
            height=height,
        )


def render_thumb(path: Path, size: int) -> bytes:
    """把长边缩到 ``size`` 以内，返回 JPEG 字节；解不出则抛 ``UnreadableImageError``。"""
    with _open(path) as image:
        thumbnail = image.convert("RGB")
        thumbnail.thumbnail((size, size), Image.Resampling.LANCZOS)
        buffer = io.BytesIO()
        thumbnail.save(buffer, format="JPEG", quality=_THUMB_QUALITY)
        return buffer.getvalue()


def render_full(path: Path) -> bytes:
    """原分辨率重编码成 JPEG —— 只服务工作台的 100% 局部。

    「把 1600 放大」不是 100%（前端的近似必须禁止）。这里不做任何缩放，
    所以返回的像素与源图像素一一对应；EXIF 方向由 Pillow 的 ``Image.open``
    在解码时应用，页面看到的朝向与缩略图一致。
    """
    with _open(path) as image:
        buffer = io.BytesIO()
        image.convert("RGB").save(buffer, format="JPEG", quality=_FULL_QUALITY)
        return buffer.getvalue()


@contextmanager
def open_normalized(
    path: Path, long_edge: int = signals.DEFAULT_LONG_EDGE
) -> Iterator[Image.Image]:
    """打开并把长边缩到 ``long_edge`` 以内 —— 只服务信号测量。

    第三个打开入口（m2-plan §4.7）。「一次打开、一个用途」不变量不变：
    调用方不得对同一个文件连调两个入口。归一化的规则只有一份，住在 ``signals``
    （它同样是纯像素运算），这里不再写第二套缩图参数。
    """
    with _open(path) as image:
        yield signals.normalize(image, long_edge)


@contextmanager
def _open(path: Path) -> Iterator[Image.Image]:
    """唯一的打开动作；HEIC 分发与坏文件判定都关在这里。"""
    try:
        size = path.stat().st_size
    except OSError as exc:
        raise UnreadableImageError("unreadable") from exc
    if size == 0:
        raise UnreadableImageError("empty")
    if path.suffix.lower() in JPEG_SUFFIXES:
        _require_jpeg_eoi(path, size)
    try:
        with Image.open(path) as image:
            yield image
    except UnidentifiedImageError as exc:
        raise UnreadableImageError("not-an-image") from exc
    except OSError as exc:
        raise UnreadableImageError("unreadable") from exc


def _require_jpeg_eoi(path: Path, size: int) -> None:
    if size < len(_JPEG_MAGIC) + len(_JPEG_END):
        raise UnreadableImageError("truncated")
    try:
        with path.open("rb") as handle:
            if handle.read(len(_JPEG_MAGIC)) != _JPEG_MAGIC:
                return  # 不是 JPEG 内容：交给 Pillow 按内容识别
            handle.seek(0)
            carry = b""  # 跨块保留一个字节，否则 EOI 跨在块边界上会漏看
            while chunk := handle.read(_CHUNK):
                if _JPEG_END in carry + chunk:
                    return
                carry = chunk[-1:]
    except OSError as exc:
        raise UnreadableImageError("unreadable") from exc
    raise UnreadableImageError("truncated")


def _taken_at(exif_ifd: dict[int, object]) -> TakenAt | None:
    raw = _text(exif_ifd.get(_DATETIME_ORIGINAL))
    if raw is None:
        return None
    try:
        local = datetime.strptime(raw.strip(), _EXIF_TIME_FORMAT)
    except ValueError:
        # 相机写坏的时间戳：当作"没有时间"，而不是让整张照片消失。
        return None
    subsec = _text(exif_ifd.get(_SUBSEC_TIME_ORIGINAL))
    return TakenAt(
        local=local,
        offset=_text(exif_ifd.get(_OFFSET_TIME_ORIGINAL)),
        subsec=subsec,
        subsec_known=subsec is not None,
    )


def _device_key(exif: Image.Exif, exif_ifd: dict[int, object]) -> DeviceKey | None:
    make = _text(exif.get(_MAKE))
    model = _text(exif.get(_MODEL))
    if make is None and model is None:
        return None
    lens = _text(exif_ifd.get(_LENS_MODEL))
    serial = _text(exif_ifd.get(_BODY_SERIAL_NUMBER))
    parts = [make or "", model or "", lens or ""]
    if serial is not None:
        parts.append(serial)
    return "|".join(parts)


def _text(value: object) -> str | None:
    if isinstance(value, bytes):
        text = value.decode("utf-8", errors="replace").strip("\x00 ")
    elif isinstance(value, str):
        text = value.strip("\x00 ")
    else:
        return None
    return text or None
