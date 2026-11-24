"""确定性合成图库 —— M0 用来"先造眼睛"的那批照片。

为什么是程序合成而不是真实照片（作者 2026-11-16 决策，规格 §M5）：
真实样本还没到手，而夹具必须能被任何人重跑出**逐字节相同**的结果，
否则"测试变红"这件事无法归因到代码。合成图只解决结构问题（谁和谁是一个
场景、谁是副本、哪些文件是坏的），不承担任何“像不像真实照片”的判断 ——
阈值标定等真实样本（M2）。

确定性从三条来，缺一条就不再确定：
1. 随机数只来自固定种子（``SEED``），且每个场景用自己的派生种子；
2. 只用几何绘制，不渲染任何字体（字形随系统变化）；
3. 不写时间戳进图片内容，EXIF 时间全部是固定字面量。

产物结构（``fixtures-out/``，已 gitignore）：:

    fixtures-out/
      manifest.json          # 生成清单 + ground truth，供 M1/M2 断言
      library/               # 照片树，scan 的目标
        scene-01/IMG_0001.jpg ...   # 3 个场景 × 5 帧连拍（间隔 0.3s）
        duplicates/                 # 同一张的缩放 / 重压缩 / 裁剪副本
        cross-year/                 # 2024/2025/2026 同一角度的相似构图
        malformed/                  # 截断 JPEG + 0 字节文件
        no-exif/                    # 没有 EXIF 的照片

命令行用法（重建夹具后可直接拿 ``fixtures-out/library`` 做实验）::

    uv run python tests/fixtures/make_library.py
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import random
import shutil
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

import piexif
from PIL import Image, ImageDraw, ImageEnhance

SEED = 20261116
DEVICE = "Cull Synthetic X1"
IMAGE_SIZE = (1024, 768)  # 长边 1024px ≥ 512px：留足 pHash 退化余量
JPEG_QUALITY = 88
_PAD = 16  # 画面外的余量，用来做"构图微移"而不露黑边

MANIFEST_NAME = "manifest.json"
LIBRARY_DIRNAME = "library"

_Color = tuple[int, int, int]


@dataclass(frozen=True)
class _Palette:
    """一个场景的配色。三个场景的色相与地标高度各不相同，肉眼可区分。"""

    name: str
    sky_top: _Color
    sky_bottom: _Color
    ground: _Color
    sun: _Color
    landmark: _Color
    landmark_heights: tuple[float, ...]


_SCENE_PALETTES: tuple[_Palette, ...] = (
    _Palette(
        name="scene-01",
        sky_top=(38, 70, 140),
        sky_bottom=(198, 216, 232),
        ground=(74, 92, 62),
        sun=(255, 226, 160),
        landmark=(46, 66, 48),
        landmark_heights=(0.34, 0.46, 0.28),
    ),
    _Palette(
        name="scene-02",
        sky_top=(196, 128, 82),
        sky_bottom=(244, 208, 168),
        ground=(96, 78, 60),
        sun=(255, 248, 214),
        landmark=(70, 52, 40),
        landmark_heights=(0.22, 0.38, 0.52),
    ),
    _Palette(
        name="scene-03",
        sky_top=(58, 62, 78),
        sky_bottom=(150, 156, 170),
        ground=(58, 60, 66),
        sun=(226, 232, 244),
        landmark=(34, 36, 44),
        landmark_heights=(0.40, 0.30, 0.36),
    ),
)

_DUPLICATE_PALETTE = _Palette(
    name="duplicates",
    sky_top=(24, 96, 120),
    sky_bottom=(176, 224, 226),
    ground=(48, 84, 72),
    sun=(252, 244, 196),
    landmark=(20, 56, 60),
    landmark_heights=(0.36, 0.26, 0.44),
)

_CROSS_YEAR_PALETTE = _Palette(
    name="cross-year",
    sky_top=(66, 92, 132),
    sky_bottom=(214, 220, 214),
    ground=(88, 96, 70),
    sun=(252, 236, 186),
    landmark=(40, 52, 44),
    landmark_heights=(0.30, 0.42, 0.34),
)


@dataclass(frozen=True)
class FixtureFile:
    """一张夹具照片 —— 同时也是它的 ground truth。"""

    path: Path
    relative_path: str
    sha256: str
    size: int
    model: str | None
    taken_at: str | None
    subsec: str | None
    group: str | None
    kind: str


@dataclass(frozen=True)
class LibraryManifest:
    """一次生成的全部事实。``library_root`` 是照片树，可以直接交给 ``cull scan``。"""

    root: Path
    library_root: Path
    seed: int
    device: str
    files: tuple[FixtureFile, ...] = field(default_factory=tuple)

    def by_group(self, group: str) -> tuple[FixtureFile, ...]:
        return tuple(photo for photo in self.files if photo.group == group)


def build_library(dest: Path) -> LibraryManifest:
    """在 ``dest`` 下重建整套夹具，返回生成清单。同一个 ``dest`` 反复调用结果一致。"""
    dest = dest.resolve()
    _prepare_dest(dest)
    library_root = dest / LIBRARY_DIRNAME

    files = [
        *_write_scenes(library_root),
        *_write_duplicates(library_root),
        *_write_cross_year(library_root),
        *_write_malformed(library_root),
        *_write_no_exif(library_root),
    ]

    manifest = LibraryManifest(
        root=dest,
        library_root=library_root,
        seed=SEED,
        device=DEVICE,
        files=tuple(files),
    )
    _write_manifest(manifest)
    return manifest


def _prepare_dest(dest: Path) -> None:
    """只在"确实是自己上一次产出的目录"上重建。

    硬规则 5（永不真删）在这里同样成立：删之前必须能证明这棵树是生成器写的，
    否则一律拒绝。缺清单文件说明这可能是任何人的照片目录。
    """
    if not dest.exists():
        dest.mkdir(parents=True)
        return
    if not (dest / MANIFEST_NAME).is_file():
        msg = f"{dest} 里没有 {MANIFEST_NAME}，不像是本生成器的产物，拒绝覆盖"
        raise FileExistsError(msg)
    shutil.rmtree(dest)
    dest.mkdir(parents=True)


def _write_scenes(library_root: Path) -> Iterable[FixtureFile]:
    """3 个场景 × 5 帧：同机型、0.3s 一帧、构图微移、亮度微变。"""
    base_moments = (
        datetime(2026, 3, 1, 10, 0, 0),
        datetime(2026, 3, 2, 14, 30, 0),
        datetime(2026, 3, 3, 9, 15, 0),
    )
    for index, palette in enumerate(_SCENE_PALETTES):
        rng = random.Random(SEED + index)
        canvas = _render(palette)
        moments = _burst_moments(base_moments[index], count=5, step_ms=300)
        for frame, moment in enumerate(moments, start=1):
            image = _frame(canvas, rng)
            relative = f"{palette.name}/IMG_{frame:04d}.jpg"
            path = library_root / relative
            _save_jpeg(image, path, _exif_bytes(DEVICE, moment))
            yield _describe(path, library_root, relative, DEVICE, moment, palette.name, "burst")


def _write_duplicates(library_root: Path) -> Iterable[FixtureFile]:
    """同一张的缩放 / 重压缩 / 裁剪副本 —— M1 的"同一张"归组素材。"""
    rng = random.Random(SEED + 100)
    base = _frame(_render(_DUPLICATE_PALETTE), rng)
    moment = datetime(2026, 5, 4, 16, 20, 0)
    exif = _exif_bytes(DEVICE, moment)

    width, height = base.size
    variants: tuple[tuple[str, Image.Image, int], ...] = (
        ("CULL_0001_original.jpg", base, JPEG_QUALITY),
        (
            "CULL_0002_scaled.jpg",
            base.resize((int(width * 0.6), int(height * 0.6)), Image.Resampling.LANCZOS),
            JPEG_QUALITY,
        ),
        ("CULL_0003_recompressed.jpg", base, 30),
        (
            "CULL_0004_cropped.jpg",
            base.crop(
                (
                    int(width * 0.08),
                    int(height * 0.08),
                    int(width * 0.92),
                    int(height * 0.92),
                )
            ),
            JPEG_QUALITY,
        ),
    )
    for filename, image, quality in variants:
        relative = f"duplicates/{filename}"
        path = library_root / relative
        _save_jpeg(image, path, exif, quality=quality)
        yield _describe(
            path, library_root, relative, DEVICE, moment, "duplicates", "copy"
        )


def _write_cross_year(library_root: Path) -> Iterable[FixtureFile]:
    """同一构图、不同年份 —— M1 的"不许误判为重复"素材（规格 §8.2 用例 6）。"""
    rng = random.Random(SEED + 200)
    canvas = _render(_CROSS_YEAR_PALETTE)
    moments = (
        datetime(2024, 7, 15, 18, 0, 0),
        datetime(2025, 7, 15, 18, 0, 0),
        datetime(2026, 7, 15, 18, 0, 0),
    )
    for moment in moments:
        image = _frame(canvas, rng, shift=0)
        relative = f"cross-year/anniversary-{moment.year}.jpg"
        path = library_root / relative
        _save_jpeg(image, path, _exif_bytes(DEVICE, moment))
        yield _describe(
            path, library_root, relative, DEVICE, moment, "cross-year", "cross-year"
        )


def _write_malformed(library_root: Path) -> Iterable[FixtureFile]:
    """两个坏文件：截断的 JPEG（有字节、加载即炸）与 0 字节文件。"""
    rng = random.Random(SEED + 300)
    image = _frame(_render(_SCENE_PALETTES[0]), rng)
    moment = datetime(2026, 6, 8, 11, 5, 0)
    good_bytes = _jpeg_bytes(image, _exif_bytes(DEVICE, moment))

    truncated_relative = "malformed/truncated.jpg"
    truncated_path = library_root / truncated_relative
    truncated_path.parent.mkdir(parents=True, exist_ok=True)
    # 砍掉尾部：既没有 EOI 标记，解码也会在中途失败。
    truncated_path.write_bytes(good_bytes[: len(good_bytes) // 3])
    # 坏文件不记元数据：它们的字节里可能有残存的 EXIF，但没人应该去信它。
    yield _describe(
        truncated_path,
        library_root,
        truncated_relative,
        None,
        None,
        None,
        "malformed-truncated",
    )

    empty_relative = "malformed/empty.jpg"
    empty_path = library_root / empty_relative
    empty_path.write_bytes(b"")
    yield _describe(empty_path, library_root, empty_relative, None, None, None, "malformed-empty")


def _write_no_exif(library_root: Path) -> Iterable[FixtureFile]:
    """一个完全不带 EXIF 的照片：L0 只靠文件系统信息也得能处理。"""
    rng = random.Random(SEED + 400)
    image = _frame(_render(_SCENE_PALETTES[1]), rng)
    relative = "no-exif/plain.jpg"
    path = library_root / relative
    _save_jpeg(image, path, None)
    yield _describe(path, library_root, relative, None, None, None, "no-exif")


def _render(palette: _Palette) -> Image.Image:
    """画一个场景的超采样画布；后续靠裁窗口做构图微移。"""
    width = IMAGE_SIZE[0] + 2 * _PAD
    height = IMAGE_SIZE[1] + 2 * _PAD
    image = Image.new("RGB", (width, height), palette.sky_bottom)
    draw = ImageDraw.Draw(image)

    horizon = int(height * 0.62)
    for row in range(horizon):
        ratio = row / max(horizon - 1, 1)
        draw.line([(0, row), (width, row)], fill=_mix(palette.sky_top, palette.sky_bottom, ratio))
    draw.rectangle([(0, horizon), (width, height)], fill=palette.ground)

    sun_radius = int(width * 0.09)
    sun_x = int(width * 0.70)
    sun_y = int(height * 0.22)
    draw.ellipse(
        [(sun_x - sun_radius, sun_y - sun_radius), (sun_x + sun_radius, sun_y + sun_radius)],
        fill=palette.sun,
    )

    for x_ratio, height_ratio in zip(
        (0.18, 0.44, 0.82), palette.landmark_heights, strict=True
    ):
        trunk_width = int(width * 0.05)
        trunk_x = int(width * x_ratio)
        trunk_top = horizon - int(height * height_ratio)
        draw.rectangle(
            [(trunk_x, trunk_top), (trunk_x + trunk_width, horizon)], fill=palette.landmark
        )
    return image


def _frame(canvas: Image.Image, rng: random.Random, shift: int | None = None) -> Image.Image:
    """从画布裁一帧：构图微移（像素级）+ 亮度微变（±4%）。"""
    max_shift = 6 if shift is None else shift
    offset_x = rng.randint(-max_shift, max_shift)
    offset_y = rng.randint(-max_shift // 2 - 1, max_shift // 2 + 1)
    gain = 1.0 + rng.uniform(-0.04, 0.04)

    left = _PAD + offset_x
    top = _PAD + offset_y
    window = canvas.crop((left, top, left + IMAGE_SIZE[0], top + IMAGE_SIZE[1]))
    return ImageEnhance.Brightness(window).enhance(gain)


def _mix(start: _Color, end: _Color, ratio: float) -> _Color:
    return (
        round(start[0] + (end[0] - start[0]) * ratio),
        round(start[1] + (end[1] - start[1]) * ratio),
        round(start[2] + (end[2] - start[2]) * ratio),
    )


def _burst_moments(base: datetime, count: int, step_ms: int) -> tuple[datetime, ...]:
    return tuple(base + timedelta(milliseconds=step_ms * index) for index in range(count))


def _exif_bytes(model: str, moment: datetime) -> bytes:
    """写机型 + DateTimeOriginal + SubSecTimeOriginal。

    EXIF 的时间只有秒精度，0.3s 的连拍间隔全靠 SubSecTimeOriginal 承载 ——
    这也是 M1 的 L0 时间窗唯一可用的依据。
    """
    zeroth: dict[int, bytes] = {
        piexif.ImageIFD.Make: b"Cull",
        piexif.ImageIFD.Model: model.encode("ascii"),
    }
    exif_ifd: dict[int, bytes] = {
        piexif.ExifIFD.DateTimeOriginal: moment.strftime("%Y:%m:%d %H:%M:%S").encode("ascii"),
        piexif.ExifIFD.SubSecTimeOriginal: _subsec(moment).encode("ascii"),
    }
    dumped: bytes = piexif.dump(
        {"0th": zeroth, "Exif": exif_ifd, "GPS": {}, "1st": {}, "thumbnail": None}
    )
    return dumped


def _subsec(moment: datetime) -> str:
    return f"{moment.microsecond // 10_000:02d}"


def _jpeg_bytes(image: Image.Image, exif: bytes | None, quality: int = JPEG_QUALITY) -> bytes:
    buffer = io.BytesIO()
    if exif is None:
        image.save(buffer, format="JPEG", quality=quality)
    else:
        image.save(buffer, format="JPEG", quality=quality, exif=exif)
    return buffer.getvalue()


def _save_jpeg(
    image: Image.Image,
    path: Path,
    exif: bytes | None,
    quality: int = JPEG_QUALITY,
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(_jpeg_bytes(image, exif, quality))


def _describe(
    path: Path,
    library_root: Path,
    relative_path: str,
    model: str | None,
    moment: datetime | None,
    group: str | None,
    kind: str,
) -> FixtureFile:
    payload = path.read_bytes()
    return FixtureFile(
        path=path,
        relative_path=relative_path,
        sha256=hashlib.sha256(payload).hexdigest(),
        size=len(payload),
        model=model,
        taken_at=None if moment is None else moment.strftime("%Y:%m:%d %H:%M:%S"),
        subsec=None if moment is None else _subsec(moment),
        group=group,
        kind=kind,
    )


def _write_manifest(manifest: LibraryManifest) -> None:
    payload = {
        "seed": manifest.seed,
        "device": manifest.device,
        "image_size": list(IMAGE_SIZE),
        "library_root": LIBRARY_DIRNAME,
        "files": [
            {
                "path": photo.relative_path,
                "sha256": photo.sha256,
                "size": photo.size,
                "model": photo.model,
                "taken_at": photo.taken_at,
                "subsec": photo.subsec,
                "group": photo.group,
                "kind": photo.kind,
            }
            for photo in manifest.files
        ],
    }
    text = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    (manifest.root / MANIFEST_NAME).write_text(text, encoding="utf-8", newline="\n")


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="make_library.py",
        description="生成确定性的合成图库（默认写到 ./fixtures-out）",
    )
    parser.add_argument("--dest", default="fixtures-out", help="输出目录")
    args = parser.parse_args(argv)

    manifest = build_library(Path(args.dest))
    print(f"{len(manifest.files)} 个文件 -> {manifest.library_root}")
    print(f"清单 -> {manifest.root / MANIFEST_NAME}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
