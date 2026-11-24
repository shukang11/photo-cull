"""缩略图缓存（模块契约第四节 thumbs.py）：按键寻址、只补缺、解不出返回 None。"""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from PIL import Image

from cull import imaging, thumbs


def _jpeg(path: Path, color: tuple[int, int, int] = (10, 20, 30)) -> Path:
    Image.new("RGB", (64, 48), color).save(path, format="JPEG")
    return path


def test_first_get_renders_and_writes_a_cache_file(tmp_path: Path) -> None:
    photo = _jpeg(tmp_path / "photo.jpg")
    cache = thumbs.ThumbnailCache(tmp_path / "thumbs")

    payload = cache.get(1, photo, 160)

    assert payload is not None
    files = list((tmp_path / "thumbs").rglob("*.jpg"))
    assert len(files) == 1
    assert files[0].read_bytes() == payload


def test_second_get_reuses_the_cache_instead_of_decoding_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    photo = _jpeg(tmp_path / "photo.jpg")
    cache = thumbs.ThumbnailCache(tmp_path / "thumbs")
    calls = 0

    def counted(path: Path, size: int) -> bytes:
        nonlocal calls
        calls += 1
        return b"rendered"

    monkeypatch.setattr(imaging, "render_thumb", counted)

    first = cache.get(1, photo, 160)
    second = cache.get(1, photo, 160)

    assert first == second == b"rendered"
    assert calls == 1, "第二次应当命中缓存，不该再解一次 HEIC"


def test_the_cache_key_includes_the_thumbnail_size(tmp_path: Path) -> None:
    photo = _jpeg(tmp_path / "photo.jpg")
    cache = thumbs.ThumbnailCache(tmp_path / "thumbs")

    cache.get(1, photo, 160)
    cache.get(1, photo, 320)

    assert len(list((tmp_path / "thumbs").rglob("*.jpg"))) == 2


def test_the_cache_key_notices_a_changed_file(tmp_path: Path) -> None:
    photo = _jpeg(tmp_path / "photo.jpg")
    cache = thumbs.ThumbnailCache(tmp_path / "thumbs")
    cache.get(1, photo, 160)

    stat = photo.stat()
    os.utime(photo, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000))
    cache.get(1, photo, 160)

    assert len(list((tmp_path / "thumbs").rglob("*.jpg"))) == 2


def test_an_unreadable_photo_returns_none_instead_of_raising(tmp_path: Path) -> None:
    broken = tmp_path / "broken.jpg"
    broken.write_bytes(b"not a photo")
    cache = thumbs.ThumbnailCache(tmp_path / "thumbs")

    assert cache.get(1, broken, 160) is None


def test_a_missing_photo_returns_none_instead_of_raising(tmp_path: Path) -> None:
    cache = thumbs.ThumbnailCache(tmp_path / "thumbs")

    assert cache.get(1, tmp_path / "gone.jpg", 160) is None


def test_the_cache_root_is_injected_not_assumed(tmp_path: Path) -> None:
    photo = _jpeg(tmp_path / "photo.jpg")
    root = tmp_path / "somewhere" / "else"
    cache = thumbs.ThumbnailCache(root)

    cache.get(1, photo, 160)

    assert list(root.rglob("*.jpg")), "缓存只能写进注入的根目录"


def test_full_size_preview_is_cached_separately(tmp_path: Path) -> None:
    from PIL import Image

    path = tmp_path / "photo.jpg"
    Image.new("RGB", (1200, 800), (10, 120, 30)).save(path, format="JPEG")
    cache = thumbs.ThumbnailCache(tmp_path / "cache")

    first = cache.get_full(path)
    second = cache.get_full(path)

    assert first is not None and first.startswith(b"\xff\xd8")
    assert second == first
    assert list((tmp_path / "cache").rglob("*.jpg"))
    thumb = cache.get(1, path, 160)
    assert thumb is not None and thumb != first, "原图与缩略图必须落在不同的键"
