"""T2 验收：夹具生成器必须确定性、结构可断言、EXIF 写什么读回什么。

断言的全部数值都从磁盘与 EXIF 独立读回来，不信任生成器自己写的清单
（否则就是同义反复 —— tdd 技能的反模式 2）。
"""

from __future__ import annotations

import hashlib
import itertools
import time
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path

import piexif
import pytest
from PIL import Image

from fixtures.make_library import FixtureFile, LibraryManifest, build_library

_EXPECTED_FILE_COUNT = 25


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _hashes_on_disk(root: Path) -> dict[str, str]:
    """{相对路径: sha256} —— 直接读磁盘，不问生成器。"""
    return {
        path.relative_to(root).as_posix(): _sha256(path)
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def _moment(photo: FixtureFile) -> datetime:
    assert photo.taken_at is not None
    assert photo.subsec is not None
    base = datetime.strptime(photo.taken_at, "%Y:%m:%d %H:%M:%S")
    return base + timedelta(milliseconds=int(photo.subsec) * 10)


def test_two_generations_produce_byte_identical_files(tmp_path: Path) -> None:
    first = build_library(tmp_path / "first")
    second = build_library(tmp_path / "second")

    first_hashes = _hashes_on_disk(first.library_root)
    second_hashes = _hashes_on_disk(second.library_root)

    assert first_hashes == second_hashes
    assert len(first_hashes) == _EXPECTED_FILE_COUNT


def test_manifest_records_what_is_actually_on_disk(library: LibraryManifest) -> None:
    recorded = {photo.relative_path: photo.sha256 for photo in library.files}

    assert recorded == _hashes_on_disk(library.library_root)


def test_library_structure_matches_the_task_spec(library: LibraryManifest) -> None:
    for scene in ("scene-01", "scene-02", "scene-03"):
        assert len(library.by_group(scene)) == 5, scene

    assert len(library.by_group("duplicates")) == 4
    assert len(library.by_group("cross-year")) == 3

    kinds = Counter(photo.kind for photo in library.files)
    assert kinds["malformed-truncated"] == 1
    assert kinds["malformed-empty"] == 1
    assert kinds["no-exif"] == 1


def test_generation_stays_under_two_seconds(tmp_path: Path) -> None:
    started = time.perf_counter()

    build_library(tmp_path / "timed")

    elapsed = time.perf_counter() - started
    assert elapsed < 2.0, f"夹具生成用了 {elapsed:.2f}s，超过 2s 预算"


def test_exif_reads_back_exactly_as_written(library: LibraryManifest) -> None:
    checked = 0
    for photo in library.files:
        if photo.model is None:
            continue
        loaded = piexif.load(str(photo.path))
        assert loaded["0th"][piexif.ImageIFD.Model].decode("ascii") == photo.model
        assert loaded["Exif"][piexif.ExifIFD.DateTimeOriginal].decode("ascii") == photo.taken_at
        assert loaded["Exif"][piexif.ExifIFD.SubSecTimeOriginal].decode("ascii") == photo.subsec
        checked += 1

    assert checked == _EXPECTED_FILE_COUNT - 3


def test_burst_frames_are_between_0_3_and_1_second_apart(library: LibraryManifest) -> None:
    for scene in ("scene-01", "scene-02", "scene-03"):
        moments = [_moment(photo) for photo in library.by_group(scene)]
        gaps = [(later - earlier).total_seconds() for earlier, later in itertools.pairwise(moments)]
        assert len(gaps) == 4
        assert all(0.3 <= gap <= 1.0 for gap in gaps), gaps


def test_cross_year_group_spans_three_years(library: LibraryManifest) -> None:
    years = {_moment(photo).year for photo in library.by_group("cross-year")}

    assert years == {2024, 2025, 2026}


def test_every_decodable_photo_has_a_long_edge_of_at_least_512px(
    library: LibraryManifest,
) -> None:
    for photo in library.files:
        if photo.kind.startswith("malformed"):
            continue
        with Image.open(photo.path) as image:
            assert max(image.size) >= 512, (photo.relative_path, image.size)


def test_broken_files_are_actually_broken(library: LibraryManifest) -> None:
    truncated = [photo for photo in library.files if photo.kind == "malformed-truncated"]
    empty = [photo for photo in library.files if photo.kind == "malformed-empty"]

    assert len(truncated) == 1
    assert len(empty) == 1
    assert empty[0].path.stat().st_size == 0
    assert truncated[0].path.stat().st_size > 0
    assert not truncated[0].path.read_bytes().endswith(b"\xff\xd9")
    with pytest.raises(OSError):
        Image.open(truncated[0].path).load()


def test_no_exif_file_carries_no_exif(library: LibraryManifest) -> None:
    photos = [photo for photo in library.files if photo.kind == "no-exif"]

    assert len(photos) == 1
    assert photos[0].model is None
    loaded = piexif.load(str(photos[0].path))
    assert not loaded["0th"]
    assert not loaded["Exif"]
