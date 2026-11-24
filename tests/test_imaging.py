"""imaging（模块契约第四节）：一次打开、两种用途 —— EXIF 事实与缩略图字节。

合成 JPEG 是主断言来源（自己写 EXIF，形状可控）；真实样本里的 HEIC/DJI 用
``skipif`` 做回归，换机器没有样本时自动跳过，不让主断言依赖它。
"""

from __future__ import annotations

import io
from datetime import datetime
from pathlib import Path

import piexif
import pytest
from PIL import Image

from cull import imaging
from cull.cluster import TakenAt

REAL_SAMPLE = Path(__file__).resolve().parents[1] / "test-photos" / "real-sample"


def _write_jpeg(path: Path, *, exif: bytes | None = None) -> Path:
    image = Image.new("RGB", (64, 48), (10, 20, 30))
    if exif is None:
        image.save(path, format="JPEG")
    else:
        image.save(path, format="JPEG", exif=exif)
    return path


def _exif(
    *,
    make: str = "TestMake",
    model: str = "TestModel",
    lens: str | None = None,
    serial: str | None = None,
    taken: str = "2026:06:21 10:19:43",
    offset: str | None = "+08:00",
    subsec: str | None = "121",
) -> bytes:
    zeroth: dict[int, bytes] = {
        piexif.ImageIFD.Make: make.encode("ascii"),
        piexif.ImageIFD.Model: model.encode("ascii"),
    }
    exif_ifd: dict[int, bytes] = {
        piexif.ExifIFD.DateTimeOriginal: taken.encode("ascii"),
    }
    if lens is not None:
        exif_ifd[piexif.ExifIFD.LensModel] = lens.encode("ascii")
    if serial is not None:
        exif_ifd[piexif.ExifIFD.BodySerialNumber] = serial.encode("ascii")
    if offset is not None:
        exif_ifd[piexif.ExifIFD.OffsetTimeOriginal] = offset.encode("ascii")
    if subsec is not None:
        exif_ifd[piexif.ExifIFD.SubSecTimeOriginal] = subsec.encode("ascii")
    return piexif.dump({"0th": zeroth, "Exif": exif_ifd, "GPS": {}, "1st": {}, "thumbnail": None})


# --------------------------------------------------------------------- read_facts


def test_read_facts_returns_time_device_and_size(tmp_path: Path) -> None:
    path = _write_jpeg(tmp_path / "photo.jpg", exif=_exif())

    facts = imaging.read_facts(path)

    assert facts.width == 64
    assert facts.height == 48
    assert facts.taken is not None
    assert facts.taken.local == datetime(2026, 6, 21, 10, 19, 43)
    assert facts.taken.offset == "+08:00"
    assert facts.taken.subsec == "121"
    assert facts.taken.subsec_known is True
    assert facts.device is not None
    assert facts.device.startswith("TestMake|TestModel")


def test_device_key_carries_lens_and_serial_so_front_and_back_never_merge(
    tmp_path: Path,
) -> None:
    front = imaging.read_facts(
        _write_jpeg(tmp_path / "front.jpg", exif=_exif(lens="front camera 2.7mm"))
    )
    back = imaging.read_facts(
        _write_jpeg(tmp_path / "back.jpg", exif=_exif(lens="back camera 6.8mm"))
    )
    dji = imaging.read_facts(_write_jpeg(tmp_path / "dji.jpg", exif=_exif(serial="SN-1")))

    assert front.device != back.device
    assert dji.device is not None
    assert dji.device.endswith("SN-1")


def test_missing_offset_means_no_utc_and_no_pretend_precision(tmp_path: Path) -> None:
    facts = imaging.read_facts(_write_jpeg(tmp_path / "dji.jpg", exif=_exif(offset=None)))

    assert facts.taken is not None
    assert facts.taken.offset is None
    assert facts.taken.utc is None
    assert facts.taken.subsec == "121"


def test_missing_subsec_is_recorded_as_unknown_not_zero(tmp_path: Path) -> None:
    facts = imaging.read_facts(_write_jpeg(tmp_path / "dji.jpg", exif=_exif(subsec=None)))

    assert facts.taken is not None
    assert facts.taken.subsec is None
    assert facts.taken.subsec_known is False


def test_a_photo_without_exif_still_yields_facts(tmp_path: Path) -> None:
    facts = imaging.read_facts(_write_jpeg(tmp_path / "plain.jpg"))

    assert facts.taken is None
    assert facts.device is None
    assert (facts.width, facts.height) == (64, 48)


def test_offset_moves_the_utc_instant(tmp_path: Path) -> None:
    exif = _exif(offset="-05:30", taken="2026:06:21 10:00:00")
    facts = imaging.read_facts(_write_jpeg(tmp_path / "photo.jpg", exif=exif))

    assert facts.taken is not None
    assert facts.taken.utc == datetime.fromisoformat("2026-06-21T15:30:00+00:00")


# ------------------------------------------------------------------------ 错误模式


def test_empty_file_is_reported_as_empty(tmp_path: Path) -> None:
    path = tmp_path / "empty.jpg"
    path.write_bytes(b"")

    with pytest.raises(imaging.UnreadableImageError) as excinfo:
        imaging.read_facts(path)

    assert excinfo.value.reason == "empty"


def test_truncated_jpeg_is_reported_as_truncated(tmp_path: Path) -> None:
    good = _write_jpeg(tmp_path / "good.jpg", exif=_exif()).read_bytes()
    truncated = tmp_path / "truncated.jpg"
    truncated.write_bytes(good[: len(good) // 3])

    with pytest.raises(imaging.UnreadableImageError) as excinfo:
        imaging.read_facts(truncated)

    assert excinfo.value.reason == "truncated"


def test_trailing_bytes_after_eoi_are_not_truncation(tmp_path: Path) -> None:
    good = _write_jpeg(tmp_path / "good.jpg", exif=_exif()).read_bytes()
    path = tmp_path / "dji-like.JPG"
    path.write_bytes(good + b"\x00" * 680)

    facts = imaging.read_facts(path)

    assert facts.width == 64


def test_non_image_content_is_reported_as_not_an_image(tmp_path: Path) -> None:
    path = tmp_path / "notes.jpg"
    path.write_bytes(b"this is not a photo")

    with pytest.raises(imaging.UnreadableImageError) as excinfo:
        imaging.read_facts(path)

    assert excinfo.value.reason == "not-an-image"


# --------------------------------------------------------------------- render_thumb


def test_render_thumb_returns_a_jpeg_no_larger_than_requested(tmp_path: Path) -> None:
    path = _write_jpeg(tmp_path / "photo.jpg", exif=_exif())

    payload = imaging.render_thumb(path, 32)

    with Image.open(io.BytesIO(payload)) as thumb:
        assert thumb.format == "JPEG"
        assert max(thumb.size) <= 32


def test_render_thumb_raises_the_same_unreadable_error(tmp_path: Path) -> None:
    path = tmp_path / "notes.jpg"
    path.write_bytes(b"this is not a photo")

    with pytest.raises(imaging.UnreadableImageError):
        imaging.render_thumb(path, 32)


# ------------------------------------------------------------------ TakenAt 不变量


def test_taken_at_sort_key_uses_subsec_for_same_second_frames() -> None:
    early = TakenAt(local=datetime(2026, 6, 21, 10, 19, 43), subsec="121", subsec_known=True)
    late = TakenAt(local=datetime(2026, 6, 21, 10, 19, 43), subsec="834", subsec_known=True)

    assert early.sort_key() < late.sort_key()


def test_taken_at_without_subsec_sorts_before_known_subsec() -> None:
    base = datetime(2026, 6, 21, 10, 19, 43)
    unknown = TakenAt(local=base)
    known = TakenAt(local=base, subsec="121", subsec_known=True)

    assert unknown.sort_key() < known.sort_key()


def test_utc_is_derived_only_when_offset_is_known() -> None:
    known = TakenAt(local=datetime(2026, 6, 21, 10, 0, 0), offset="+02:00")
    unknown = TakenAt(local=datetime(2026, 6, 21, 10, 0, 0))

    assert known.utc == datetime.fromisoformat("2026-06-21T08:00:00+00:00")
    assert unknown.utc is None


# --------------------------------------------------------------- 真实样本（skipif）


@pytest.mark.skipif(not REAL_SAMPLE.is_dir(), reason="真实样本不在盘上")
def test_real_iphone_heic_has_offset_and_subsec() -> None:
    path = sorted((REAL_SAMPLE / "burst-16").glob("*.heic"))[0]

    facts = imaging.read_facts(path)

    assert facts.taken is not None
    assert facts.taken.offset == "+08:00"
    assert facts.taken.subsec_known is True
    assert facts.taken.utc is not None
    assert facts.device is not None and "iPhone" in facts.device


@pytest.mark.skipif(not REAL_SAMPLE.is_dir(), reason="真实样本不在盘上")
def test_real_dji_jpeg_has_no_offset_and_keeps_its_serial() -> None:
    path = sorted((REAL_SAMPLE / "device-dji-burst").glob("*.JPG"))[0]

    facts = imaging.read_facts(path)

    assert facts.taken is not None
    assert facts.taken.offset is None
    assert facts.taken.utc is None
    assert facts.device is not None
    assert facts.device.startswith("DJI|OP-041|")


@pytest.mark.skipif(not REAL_SAMPLE.is_dir(), reason="真实样本不在盘上")
def test_real_heic_renders_a_thumbnail() -> None:
    path = sorted((REAL_SAMPLE / "burst-16").glob("*.heic"))[0]

    payload = imaging.render_thumb(path, 160)

    with Image.open(io.BytesIO(payload)) as thumb:
        assert max(thumb.size) <= 160
        assert thumb.format == "JPEG"


# ---------------------------------------------------------------------- open_normalized


def _write_measure_jpeg(path: Path) -> Path:
    """渐变 + 纯白方块 + 一条黑色细线：三个信号都有明确几何答案。"""
    image = Image.new("RGB", (1024, 768))
    pixels = image.load()
    assert pixels is not None
    for y in range(768):
        level = 40 + int(175 * y / 767)
        for x in range(1024):
            pixels[x, y] = (level, level, level)
    for x in range(462, 562):
        for y in range(334, 434):
            pixels[x, y] = (255, 255, 255)
    image.save(path, format="JPEG", quality=95)
    return path


def test_open_normalized_scales_the_long_edge_without_moving_the_clip_shares(
    tmp_path: Path,
) -> None:
    from cull import signals

    path = _write_measure_jpeg(tmp_path / "shot.jpg")

    with imaging.open_normalized(path, long_edge=512) as small_image:
        assert max(small_image.size) == 512
        assert small_image.mode == "RGB"
        small = signals.measure(small_image)
    with imaging.open_normalized(path) as large_image:
        assert max(large_image.size) == 1024
        large = signals.measure(large_image)

    expected = 100.0 * 100 * 100 / (1024 * 768)
    assert large.highlight_clip == pytest.approx(expected, abs=0.5)
    assert small.highlight_clip == pytest.approx(large.highlight_clip, abs=0.5)
    assert small.shadow_clip == large.shadow_clip == 0.0
    assert large.sharpness > 0.0
    assert 0.3 <= small.sharpness / large.sharpness <= 3.0, "缩长边不改变量级"


def test_open_normalized_does_not_upscale_a_small_photo(tmp_path: Path) -> None:
    path = _write_jpeg(tmp_path / "small.jpg")

    with imaging.open_normalized(path) as image:
        assert image.size == (64, 48)


def test_open_normalized_raises_the_same_unreadable_error(tmp_path: Path) -> None:
    broken = tmp_path / "broken.jpg"
    broken.write_bytes(b"not an image at all")

    with pytest.raises(imaging.UnreadableImageError), imaging.open_normalized(broken):
        pass


# --------------------------------------------------------------------- render_full


def test_render_full_keeps_the_original_pixels(tmp_path: Path) -> None:
    source = Image.new("RGB", (1400, 900), (30, 90, 140))
    path = tmp_path / "big.jpg"
    source.save(path, format="JPEG", quality=95)

    payload = imaging.render_full(path)

    with Image.open(io.BytesIO(payload)) as decoded:
        assert decoded.size == (1400, 900), "100% 必须是原图像素，不能缩"
        assert decoded.convert("RGB").getpixel((10, 10)) == pytest.approx(
            (30, 90, 140), abs=6
        )


def test_render_full_raises_the_same_unreadable_error(tmp_path: Path) -> None:
    broken = tmp_path / "broken.jpg"
    broken.write_bytes(b"")

    with pytest.raises(imaging.UnreadableImageError):
        imaging.render_full(broken)
