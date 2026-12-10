"""瑕疵信号的数学：像素进、数字出，不认识库也不认识路径。

边界（模块契约第五节规则 5）：本模块不 import ``store`` / ``pathlib`` / ``sqlite3``。
路径、库、版本号都是 ``scores`` 的事；这里只有 PIL 图与浮点数，所以每一条口径
都能用内存里造的图钉死（``tests/test_signals.py``）。

三个信号同一次归一化算完，全部在 **1024 长边**上量，所以数值只在同一 ``algo``
内可比（``ALGO`` 把口径写进字符串：换口径就是换 algo，旧数值不参与新一致率）。

``tag`` 不落库（m2-plan §4.2）：``tag_of(signal, value, cutoffs)`` 是纯函数，
读时算。换来的是"改切点只重打标签，不重新解码"。切点是**展示默认值，非标定**（M5）。
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Final

from PIL import Image, ImageChops, ImageFilter, ImageStat

SIGNALS: Final = ("sharpness", "highlight_clip", "shadow_clip")
ALGO: Final[dict[str, str]] = {
    "sharpness": "lapvar1024/1",
    "highlight_clip": "clip250-all/1",
    "shadow_clip": "clip5-all/1",
}

DEFAULT_LONG_EDGE: Final = 1024

# 3×3 拉普拉斯核。offset 128 是为了让负响应落在 0..255 里（PIL 的 Kernel 会截断）。
_LAPLACIAN_KERNEL: Final = (0, -1, 0, -1, 4, -1, 0, -1, 0)
_LAPLACIAN_OFFSET: Final = 128
_HIGHLIGHT_LEVEL: Final = 250
_SHADOW_LEVEL: Final = 5

_PHASH_SOURCE: Final = 32
_PHASH_LOW: Final = 8


@dataclass(frozen=True)
class Cutoffs:
    """切点。默认值是展示默认值，非标定（M5），只住在 ``rate_run.cutoffs``。"""

    sharpness: float = 40.0
    highlight_clip: float = 2.0
    shadow_clip: float = 5.0

    def as_payload(self) -> dict[str, float]:
        return {
            "sharpness": self.sharpness,
            "highlight_clip": self.highlight_clip,
            "shadow_clip": self.shadow_clip,
        }

    @classmethod
    def from_payload(cls, payload: dict[str, object]) -> Cutoffs:
        return cls(
            sharpness=float(payload["sharpness"]),  # type: ignore[arg-type]
            highlight_clip=float(payload["highlight_clip"]),  # type: ignore[arg-type]
            shadow_clip=float(payload["shadow_clip"]),  # type: ignore[arg-type]
        )


@dataclass(frozen=True)
class Measurements:
    """一张照片的三个数值。写库时按 ``SIGNALS`` 的顺序逐条落 ``score`` 行。"""

    sharpness: float
    highlight_clip: float
    shadow_clip: float


def measure(image: Image.Image, *, long_edge: int = DEFAULT_LONG_EDGE) -> Measurements:
    """一次归一化，算出三个信号。输入原图，不改动它。"""
    normalized = normalize(image, long_edge)
    return Measurements(
        sharpness=round(_sharpness(normalized), 1),
        highlight_clip=round(_clip_share(normalized, minimum=_HIGHLIGHT_LEVEL), 1),
        shadow_clip=round(_clip_share(normalized, maximum=_SHADOW_LEVEL), 1),
    )


def normalize(image: Image.Image, long_edge: int = DEFAULT_LONG_EDGE) -> Image.Image:
    """转 RGB 并把长边缩到 ``long_edge`` 以内；比它小的图不放大。"""
    copy = image.convert("RGB")
    copy.thumbnail((long_edge, long_edge), Image.Resampling.LANCZOS)
    return copy


def tag_of(signal: str, value: float, cutoffs: Cutoffs) -> str:
    """把数值翻成标签。边界与 m2-plan §4.2 逐字一致：糊是 ``<``，两个 clip 是 ``>=``。"""
    if signal == "sharpness":
        return "blur" if value < cutoffs.sharpness else "ok"
    if signal == "highlight_clip":
        return "overexposed" if value >= cutoffs.highlight_clip else "ok"
    if signal == "shadow_clip":
        return "underexposed" if value >= cutoffs.shadow_clip else "ok"
    msg = f"未知信号 {signal!r}，只能是 {SIGNALS}"
    raise ValueError(msg)


def phash(image: Image.Image) -> bytes:
    """64 bit 感知哈希，大端 8 字节 —— SQLite INTEGER 是有符号的，装不下高半区。

    本刀**没有任何代码读它**（m2-plan §4.5）：它买的只是"将来不必把整库再解码一遍"。
    """
    pixels = _phash_pixels(image)
    coefficients = _dct_low(pixels)
    ordered = sorted(coefficients)
    middle = len(ordered) // 2
    median = (ordered[middle - 1] + ordered[middle]) / 2
    bits = 0
    for coefficient in coefficients:
        bits = (bits << 1) | int(coefficient > median)
    return bits.to_bytes(8, "big")


def _sharpness(image: Image.Image) -> float:
    """灰度拉普拉斯响应的方差（``lapvar1024/1``）。

    PIL 的 ``Kernel`` 不计算边界像素（整圈写成 0，offset 也不加），那是卷积伪影
    而不是像素事实 —— 留着它，纯黑图的方差会莫名变成 4000 量级。所以裁掉 1px。
    """
    grey = image.convert("L").filter(
        ImageFilter.Kernel((3, 3), _LAPLACIAN_KERNEL, scale=1, offset=_LAPLACIAN_OFFSET)
    )
    width, height = grey.size
    interior = grey.crop((1, 1, width - 1, height - 1)) if width > 2 and height > 2 else grey
    return float(ImageStat.Stat(interior).var[0])


def _clip_share(
    image: Image.Image, *, minimum: int | None = None, maximum: int | None = None
) -> float:
    """三通道**同时**越界的像素占全部的百分比（``clip*-all/1``）。"""
    masks = [_channel_mask(band, minimum, maximum) for band in image.split()]
    combined = masks[0]
    for mask in masks[1:]:
        combined = ImageChops.logical_and(combined, mask)
    width, height = combined.size
    total = width * height
    if total == 0:
        return 0.0
    # mode "1" 的直方图仍然有 256 个桶，命中全部落在 255 那一格。
    return 100.0 * combined.histogram()[-1] / total


def _channel_mask(
    band: Image.Image, minimum: int | None, maximum: int | None
) -> Image.Image:
    if minimum is not None:
        return band.point(lambda value: 255 if value >= minimum else 0, mode="1")
    if maximum is None:
        msg = "clip 判定必须给 minimum 或 maximum"
        raise ValueError(msg)
    return band.point(lambda value: 255 if value <= maximum else 0, mode="1")


def _phash_pixels(image: Image.Image) -> list[int]:
    grey = normalize(image, _PHASH_SOURCE).convert("L")
    square = grey.resize((_PHASH_SOURCE, _PHASH_SOURCE), Image.Resampling.LANCZOS)
    # mode "L" 的 tobytes 恰好每像素一字节；避免 getdata（Pillow 14 移除）。
    return list(square.tobytes())


def _dct_low(pixels: list[int]) -> list[float]:
    """32×32 灰度图的前 8×8 个 DCT 系数（低频）。纯 Python，不引入 numpy。"""
    cosine = [
        [math.cos((2 * position + 1) * frequency * math.pi / (2 * _PHASH_SOURCE))
         for position in range(_PHASH_SOURCE)]
        for frequency in range(_PHASH_LOW)
    ]
    coefficients: list[float] = []
    for u in range(_PHASH_LOW):
        horizontal = cosine[u]
        for v in range(_PHASH_LOW):
            vertical = cosine[v]
            total = 0.0
            for y in range(_PHASH_SOURCE):
                weight = vertical[y]
                row = y * _PHASH_SOURCE
                for x in range(_PHASH_SOURCE):
                    total += pixels[row + x] * horizontal[x] * weight
            coefficients.append(total)
    return coefficients
