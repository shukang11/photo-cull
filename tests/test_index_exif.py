"""索引的 M1 增量：EXIF 事实落库、复用判据多一维、excluded 计数、退出码归位。"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Sequence
from pathlib import Path

import pytest

from cli_harness import CullRun, json_payload
from cull import video
from fixtures.make_library import LibraryManifest

_CULL = Callable[[Sequence[str]], CullRun]


@pytest.fixture(autouse=True)
def _disable_real_ffmpeg(monkeypatch: pytest.MonkeyPatch) -> None:
    """本模块写入的是 16 字节占位 .mov/.MP4，单测不触发真实 ffmpeg 子进程（P0）。"""
    monkeypatch.setattr(video.FfmpegVideoBackend, "is_available", lambda self: False)


def test_scan_writes_exif_facts_into_the_photo_row(
    library: LibraryManifest, cull: _CULL, tmp_path: Path
) -> None:
    db = tmp_path / "cull.sqlite"

    payload = json_payload(
        cull(["scan", str(library.library_root / "scene-01"), "--db", str(db), "--format", "json"])
    )

    first = payload["data"]["photos"][0]
    assert first["taken_local"] == "2026-03-01T10:00:00"
    assert first["taken_offset"] is None, "合成夹具没写偏移"
    assert first["taken_at_utc"] is None, "没有偏移就没有 UTC，不假装有"
    assert first["subsec"] == "00"
    assert first["subsec_known"] is True
    assert first["device_key"] == "Cull|Cull Synthetic X1|"
    assert (first["width"], first["height"]) == (1024, 768)


def test_second_scan_reuses_extracted_metadata(
    library: LibraryManifest, cull: _CULL, tmp_path: Path
) -> None:
    db = tmp_path / "cull.sqlite"
    folder = library.library_root / "scene-02"
    cull(["scan", str(folder), "--db", str(db), "--format", "json"])

    second = json_payload(cull(["scan", str(folder), "--db", str(db), "--format", "json"]))

    assert second["data"]["stats"] == {
        "candidates": 5,
        "hashed": 0,
        "unchanged": 5,
        "skipped": 0,
    }
    assert _metadata_extracted(db) == [1] * 5


def test_index_rows_without_metadata_are_backfilled_on_the_next_scan(
    library: LibraryManifest, cull: _CULL, tmp_path: Path
) -> None:
    """M0 的库有 (size, mtime_ns) 但没有 EXIF；只按两维复用会永远缺时间。"""
    db = tmp_path / "cull.sqlite"
    folder = library.library_root / "scene-03"
    cull(["scan", str(folder), "--db", str(db), "--format", "json"])
    # 模拟 M0 的行：文件事实还在，元数据那一维还没提取过。
    with sqlite3.connect(db) as connection:
        connection.execute(
            "UPDATE photo SET taken_local = NULL, taken_at_utc = NULL, metadata_extracted = 0"
        )

    payload = json_payload(cull(["scan", str(folder), "--db", str(db), "--format", "json"]))

    assert payload["data"]["stats"] == {
        "candidates": 5,
        "hashed": 5,
        "unchanged": 0,
        "skipped": 0,
    }
    row = _photo_row(db, str(sorted(folder.glob("*.jpg"))[0].resolve()))
    assert row["taken_local"] == "2026-03-03T09:15:00"
    assert row["metadata_extracted"] == 1


def test_excluded_kinds_are_counted_and_do_not_touch_the_index(
    library: LibraryManifest, cull: _CULL, tmp_path: Path
) -> None:
    folder = tmp_path / "album"
    folder.mkdir()
    (folder / "keep.jpg").write_bytes(library.by_group("scene-01")[0].path.read_bytes())
    (folder / "clip.mov").write_bytes(b"\x00" * 16)
    (folder / "clip.MP4").write_bytes(b"\x00" * 16)
    (folder / "shot.png").write_bytes(b"\x00" * 16)
    (folder / "raw.dng").write_bytes(b"\x00" * 16)
    (folder / "sidecar.aae").write_bytes(b"<?xml?>")

    payload = json_payload(
        cull(["scan", str(folder), "--db", str(tmp_path / "db.sqlite"), "--format", "json"])
    )

    assert payload["data"]["excluded"] == {"videos": 0, "png": 1, "raw": 1, "sidecars": 1}
    assert len(payload["data"]["photos"]) == 3
    kinds = {Path(p["path"]).name: p["media_kind"] for p in payload["data"]["photos"]}
    assert kinds == {"keep.jpg": "photo", "clip.mov": "video", "clip.MP4": "video"}
    assert payload["data"]["skipped"] == []


def test_excluded_does_not_change_the_exit_code(
    library: LibraryManifest, cull: _CULL, tmp_path: Path
) -> None:
    folder = tmp_path / "album"
    folder.mkdir()
    (folder / "keep.jpg").write_bytes(library.by_group("scene-01")[0].path.read_bytes())
    (folder / "clip.mov").write_bytes(b"\x00" * 16)

    run = cull(["scan", str(folder), "--db", str(tmp_path / "db.sqlite"), "--format", "json"])

    assert run.exit_code == 0, "排除项是披露，不是错误"


def test_scan_report_owns_the_exit_code_rule(
    library: LibraryManifest, cull: _CULL, tmp_path: Path
) -> None:
    clean = cull(
        ["scan", str(library.library_root / "scene-01"), "--db", str(tmp_path / "a.sqlite")]
    )
    partial = cull(
        ["scan", str(library.library_root / "malformed"), "--db", str(tmp_path / "b.sqlite")]
    )

    assert (clean.exit_code, partial.exit_code) == (0, 1)


def test_scan_records_the_run_for_the_review_header(
    library: LibraryManifest, cull: _CULL, tmp_path: Path
) -> None:
    db = tmp_path / "cull.sqlite"
    folder = tmp_path / "album"
    folder.mkdir()
    (folder / "keep.jpg").write_bytes(library.by_group("scene-01")[0].path.read_bytes())
    (folder / "clip.mov").write_bytes(b"\x00" * 16)

    cull(["scan", str(folder), "--db", str(db), "--format", "json"])

    with sqlite3.connect(db) as connection:
        row = connection.execute(
            "SELECT folder, photos, skipped, videos FROM scan_run ORDER BY id DESC LIMIT 1"
        ).fetchone()

    assert row == (str(folder.resolve()), 2, 0, 0)


def _metadata_extracted(db: Path) -> list[int]:
    with sqlite3.connect(db) as connection:
        rows: list[int] = [
            row[0] for row in connection.execute("SELECT metadata_extracted FROM photo ORDER BY id")
        ]
    return rows


def _photo_row(db: Path, path: str) -> dict[str, object]:
    with sqlite3.connect(db) as connection:
        connection.row_factory = sqlite3.Row
        row = connection.execute(
            "SELECT taken_local, metadata_extracted FROM photo WHERE path = ?", (path,)
        ).fetchone()
    assert row is not None
    return dict(row)
