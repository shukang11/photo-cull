"""信号数学：只有像素进、数字出（模块契约 §四之三、m2-plan §4.2）。

这里钉死的是**口径**，不是阈值好不好的结论（M5）：同一张图在同一 algo 下的
数值必须可重复，切点上的边界必须与 §4.2 的 `<` / `>=` 逐字一致。
"""

from __future__ import annotations

import pytest
from PIL import Image

from cull import signals

BLACK = (0, 0, 0)
WHITE = (255, 255, 255)


def solid(size: tuple[int, int], color: tuple[int, int, int]) -> Image.Image:
    return Image.new("RGB", size, color)


def checkerboard(
    size: tuple[int, int], cell: int = 8, colors: tuple[tuple[int, int, int], ...] = (BLACK, WHITE)
) -> Image.Image:
    image = Image.new("RGB", size, colors[0])
    pixels = image.load()
    assert pixels is not None
    for x in range(size[0]):
        for y in range(size[1]):
            if (x // cell + y // cell) % 2:
                pixels[x, y] = colors[1]
    return image


def gradient_with_a_white_square(size: tuple[int, int] = (1400, 1000)) -> Image.Image:
    """明暗都不越界的渐变 + 一块纯白：过曝比例由几何决定，跟长边无关。"""
    image = Image.new("RGB", size)
    pixels = image.load()
    assert pixels is not None
    for y in range(size[1]):
        level = 40 + int(175 * y / (size[1] - 1))
        for x in range(size[0]):
            pixels[x, y] = (level, level, level)
    for x in range(size[0] // 2 - 50, size[0] // 2 + 50):
        for y in range(size[1] // 2 - 50, size[1] // 2 + 50):
            pixels[x, y] = WHITE
    return image


def test_the_three_signals_and_their_algo_strings() -> None:
    assert signals.SIGNALS == ("sharpness", "highlight_clip", "shadow_clip")
    assert signals.ALGO == {
        "sharpness": "lapvar1024/1",
        "highlight_clip": "clip250-all/1",
        "shadow_clip": "clip5-all/1",
    }


def test_pure_black_and_pure_white_are_flat_and_clipped_only_on_one_side() -> None:
    black = signals.measure(solid((64, 64), BLACK))
    white = signals.measure(solid((64, 64), WHITE))

    assert (black.sharpness, black.highlight_clip, black.shadow_clip) == (0.0, 0.0, 100.0)
    assert (white.sharpness, white.highlight_clip, white.shadow_clip) == (0.0, 100.0, 0.0)


def test_a_checkerboard_is_sharp_with_no_clipping() -> None:
    # 200 / 60 两级灰：边缘锐利，但没有像素碰到 250 或 5。
    measured = signals.measure(checkerboard((128, 128), colors=((200,) * 3, (60,) * 3)))

    assert measured.sharpness > 100.0
    assert measured.highlight_clip == 0.0, "三通道都 ≥250 才算过曝"
    assert measured.shadow_clip == 0.0


def test_clipping_is_the_share_of_all_three_channels_together() -> None:
    # 10×10 图，左上 2×2 纯白，其余纯黑：过曝恰好 4%，欠曝恰好 96%。
    image = solid((10, 10), BLACK)
    for x in range(2):
        for y in range(2):
            image.putpixel((x, y), WHITE)

    measured = signals.measure(image)

    assert measured.highlight_clip == 4.0
    assert measured.shadow_clip == 96.0


def test_clipping_needs_every_channel_not_just_one() -> None:
    # 只红通道到顶：不是过曝。三通道同时压到 5 以下才算欠曝。
    image = solid((10, 10), (255, 0, 0))
    measured = signals.measure(image)

    assert measured.highlight_clip == 0.0
    assert measured.shadow_clip == 0.0


def test_sharpness_is_reported_with_one_decimal() -> None:
    value = signals.measure(checkerboard((96, 96), colors=((200,) * 3, (60,) * 3))).sharpness

    assert round(value, 1) == value


def test_values_are_comparable_across_normalized_sizes() -> None:
    image = gradient_with_a_white_square()

    small = signals.measure(image, long_edge=512)
    large = signals.measure(image)

    expected = 100.0 * 100 * 100 / (1400 * 1000)  # 纯白方块占全图的百分比
    assert large.highlight_clip == pytest.approx(expected, abs=0.2)
    assert small.highlight_clip == pytest.approx(large.highlight_clip, abs=0.2)
    assert small.shadow_clip == large.shadow_clip == 0.0
    assert large.sharpness > 0.0
    assert 0.5 <= small.sharpness / large.sharpness <= 2.0


@pytest.mark.parametrize(
    ("signal", "value", "cutoffs", "expected"),
    [
        # sharpness 是 `<` 触发：等于切点不糊。
        ("sharpness", 39.9, signals.Cutoffs(), "blur"),
        ("sharpness", 40.0, signals.Cutoffs(), "ok"),
        ("sharpness", 40.1, signals.Cutoffs(), "ok"),
        # 两个 clip 是 `>=` 触发：等于切点就触发。
        ("highlight_clip", 1.9, signals.Cutoffs(), "ok"),
        ("highlight_clip", 2.0, signals.Cutoffs(), "overexposed"),
        ("shadow_clip", 4.9, signals.Cutoffs(), "ok"),
        ("shadow_clip", 5.0, signals.Cutoffs(), "underexposed"),
        # 切点可改：同一个数值换个切点就换个标签。
        ("sharpness", 40.0, signals.Cutoffs(sharpness=45.0), "blur"),
        ("highlight_clip", 2.0, signals.Cutoffs(highlight_clip=2.5), "ok"),
    ],
)
def test_tag_of_edges_follow_the_documented_comparisons(
    signal: str, value: float, cutoffs: signals.Cutoffs, expected: str
) -> None:
    assert signals.tag_of(signal, value, cutoffs) == expected


def test_tag_of_rejects_an_unknown_signal() -> None:
    with pytest.raises(ValueError):
        signals.tag_of("noise", 1.0, signals.Cutoffs())


def test_cutoffs_defaults_are_the_display_defaults_not_calibrated_ones() -> None:
    cutoffs = signals.Cutoffs()

    assert (cutoffs.sharpness, cutoffs.highlight_clip, cutoffs.shadow_clip) == (40.0, 2.0, 5.0)
    assert cutoffs.as_payload() == {
        "sharpness": 40.0,
        "highlight_clip": 2.0,
        "shadow_clip": 5.0,
    }


def test_phash_is_eight_bytes_and_separates_black_from_white() -> None:
    black = signals.phash(solid((256, 256), BLACK))
    white = signals.phash(solid((256, 256), WHITE))

    assert len(black) == 8, "64 bit 大端；SQLite INTEGER 装不下高半区"
    assert len(white) == 8
    assert black != white


def test_phash_is_stable_for_the_same_pixels() -> None:
    image = checkerboard((256, 256))

    assert signals.phash(image) == signals.phash(image.copy())


def test_measure_and_phash_do_not_mutate_the_input() -> None:
    image = solid((64, 64), WHITE)

    signals.measure(image)
    signals.phash(image)

    assert image.size == (64, 64)
    assert image.getpixel((0, 0)) == WHITE
