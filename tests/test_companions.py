"""A-1：苹果导出目录的伴生绑定、增量同步与报告披露（规格 2026-11-25 §4.2 / §5.1）。

断言只走 CLI 与 sqlite，不 import index 的内部函数 —— 契约在盘上，不在调用栈里。
"""

from __future__ import annotations

import os
import sqlite3
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

import pytest

from cli_harness import CullRun, json_payload
from cull import video
from fixtures.make_library import LibraryManifest

_CULL = Callable[[Sequence[str]], CullRun]


@pytest.fixture(autouse=True)
def _disable_real_ffmpeg(monkeypatch: pytest.MonkeyPatch) -> None:
    """本模块构造的是占位假 .MOV 字节，单测不触发真实 ffmpeg 子进程（P0）。"""
    monkeypatch.setattr(video.FfmpegVideoBackend, "is_available", lambda self: False)


def _frame(library: LibraryManifest) -> bytes:
    return library.by_group("scene-01")[0].path.read_bytes()


def _album(library: LibraryManifest, tmp_path: Path) -> Path:
    """标准苹果导出目录：一张 Live Photo + 一个编辑记录 + 一个修饰版成品。"""
    folder = tmp_path / "export"
    folder.mkdir()
    frame = _frame(library)
    (folder / "IMG_1234.JPG").write_bytes(frame)
    (folder / "IMG_1234.MOV").write_bytes(b"\x00" * 32)
    (folder / "IMG_1234.AAE").write_bytes(b"<?xml version='1.0'?>\n")
    (folder / "IMG_E1234.JPG").write_bytes(frame)
    (folder / "IMG_5678.JPG").write_bytes(frame)
    return folder


def _scan(cull: _CULL, folder: Path, db: Path) -> dict[str, Any]:
    payload = json_payload(cull(["scan", str(folder), "--db", str(db), "--format", "json"]))
    data: dict[str, Any] = payload["data"]
    return data


def _names(data: dict[str, Any]) -> list[str]:
    return [Path(str(item["path"])).name for item in data["photos"]]


def _companions(db: Path) -> list[tuple[str, str, str]]:
    """(伴生文件名, kind, 主图文件名)，按伴生路径排序。"""
    with sqlite3.connect(db) as connection:
        rows = connection.execute(
            "SELECT c.path, c.kind, p.path FROM companion c JOIN photo p ON p.id = c.photo_id"
            " ORDER BY c.path"
        ).fetchall()
    return [(Path(str(row[0])).name, str(row[1]), Path(str(row[2])).name) for row in rows]


def _missing(db: Path) -> dict[str, str | None]:
    with sqlite3.connect(db) as connection:
        rows = connection.execute("SELECT path, missing_at FROM companion").fetchall()
    return {Path(str(row[0])).name: row[1] for row in rows}


def test_standard_apple_export_binds_without_touching_photo_rows(
    library: LibraryManifest, cull: _CULL, tmp_path: Path
) -> None:
    folder = _album(library, tmp_path)
    db = tmp_path / "cull.sqlite"

    run = cull(["scan", str(folder), "--db", str(db), "--format", "json"])
    data = json_payload(run)["data"]

    assert run.exit_code == 0
    assert data["excluded"] == {"videos": 0, "png": 0, "raw": 0, "sidecars": 0}
    assert data["stats"]["candidates"] == 2, "IMG_E1234.JPG 不是独立主图"
    assert _names(data) == ["IMG_1234.JPG", "IMG_5678.JPG"]
    assert _companions(db) == [
        ("IMG_1234.AAE", "edit-record", "IMG_1234.JPG"),
        ("IMG_1234.MOV", "live-photo", "IMG_1234.JPG"),
        ("IMG_E1234.JPG", "edited-render", "IMG_1234.JPG"),
    ]


def test_orphans_keep_the_old_disclosure_and_still_index_as_photos(
    library: LibraryManifest, cull: _CULL, tmp_path: Path
) -> None:
    folder = tmp_path / "orphans"
    folder.mkdir()
    frame = _frame(library)
    (folder / "IMG_0001.JPG").write_bytes(frame)
    (folder / "IMG_E9999.JPG").write_bytes(frame)
    (folder / "IMG_7777.MOV").write_bytes(b"\x00" * 32)
    (folder / "IMG_8888.AAE").write_bytes(b"<?xml version='1.0'?>\n")
    db = tmp_path / "cull.sqlite"

    data = _scan(cull, folder, db)

    assert data["excluded"] == {"videos": 0, "png": 0, "raw": 0, "sidecars": 1}
    assert _names(data) == [
        "IMG_0001.JPG",
        "IMG_7777.MOV",
        "IMG_E9999.JPG",
    ], "独立视频入主表，没有原图的修饰版仍是一张主图"
    assert _companions(db) == []


def test_host_priority_and_case_insensitive_matching(
    library: LibraryManifest, cull: _CULL, tmp_path: Path
) -> None:
    folder = tmp_path / "priority"
    folder.mkdir()
    frame = _frame(library)
    (folder / "IMG_1234.JPG").write_bytes(frame)
    (folder / "IMG_1234.JPEG").write_bytes(frame)
    (folder / "IMG_1234.MOV").write_bytes(b"\x00" * 32)
    (folder / "img_9999.jpg").write_bytes(frame)
    (folder / "IMG_9999.MOV").write_bytes(b"\x00" * 32)
    db = tmp_path / "cull.sqlite"

    _scan(cull, folder, db)

    assert _companions(db) == [
        ("IMG_1234.MOV", "live-photo", "IMG_1234.JPEG"),
        ("IMG_9999.MOV", "live-photo", "img_9999.jpg"),
    ]


def test_original_sidecar_naming_binds_edit_record(
    library: LibraryManifest, cull: _CULL, tmp_path: Path
) -> None:
    folder = tmp_path / "original"
    folder.mkdir()
    (folder / "IMG_1234.JPG").write_bytes(_frame(library))
    (folder / "IMG_O1234.AAE").write_bytes(b"<?xml version='1.0'?>\n")
    db = tmp_path / "cull.sqlite"

    _scan(cull, folder, db)

    assert _companions(db) == [("IMG_O1234.AAE", "edit-record", "IMG_1234.JPG")]


def test_rescan_syncs_companions_by_size_and_mtime(
    library: LibraryManifest, cull: _CULL, tmp_path: Path
) -> None:
    folder = _album(library, tmp_path)
    db = tmp_path / "cull.sqlite"

    first = _scan(cull, folder, db)
    assert first["stats"] == {"candidates": 2, "hashed": 2, "unchanged": 0, "skipped": 0}
    before = _companions(db)

    second = _scan(cull, folder, db)

    assert second["stats"] == {"candidates": 2, "hashed": 0, "unchanged": 2, "skipped": 0}
    assert _companions(db) == before
    assert set(_missing(db).values()) == {None}

    mov = folder / "IMG_1234.MOV"
    original = mov.read_bytes()
    stat = mov.stat()
    mov.unlink()
    vanished = _scan(cull, folder, db)

    assert vanished["excluded"]["videos"] == 0, (
        "离盘的伴生不是 excluded：它看不见，只能软标 missing_at"
    )
    assert _missing(db)["IMG_1234.MOV"] is not None
    assert len(_companions(db)) == 3, "行要保留，不物理删（P2）"

    mov.write_bytes(original)
    os.utime(mov, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    restored = _scan(cull, folder, db)

    assert restored["excluded"]["videos"] == 0
    assert _missing(db)["IMG_1234.MOV"] is None


def test_missing_host_cascades_and_discloses_unbound_companions(
    library: LibraryManifest, cull: _CULL, tmp_path: Path
) -> None:
    folder = _album(library, tmp_path)
    db = tmp_path / "cull.sqlite"
    _scan(cull, folder, db)

    removed = folder / "IMG_1234.JPG"
    removed.unlink()
    data = _scan(cull, folder, db)

    assert data["missing"] == [str(removed.resolve())]
    assert _names(data) == [
        "IMG_1234.MOV",
        "IMG_5678.JPG",
        "IMG_E1234.JPG",
    ], "原图消失后，原 Live Photo .MOV 退回独立视频、修饰版退回主图，均不丢失"
    assert data["excluded"] == {"videos": 0, "png": 0, "raw": 0, "sidecars": 0}
    missing_map = _missing(db)
    assert missing_map["IMG_1234.MOV"] is not None
    assert missing_map["IMG_E1234.JPG"] is not None
    # IMG_1234.AAE 同名重新绑定到退回主表的独立视频 IMG_1234.MOV
    assert missing_map["IMG_1234.AAE"] is None


def test_report_discloses_active_companions_by_kind(
    library: LibraryManifest, cull: _CULL, tmp_path: Path
) -> None:
    folder = _album(library, tmp_path)
    db = tmp_path / "cull.sqlite"
    _scan(cull, folder, db)

    payload = json_payload(cull(["report", "--db", str(db), "--format", "json"]))

    assert {"clusters", "conditions", "review", "trace", "companions"} <= set(payload["data"])
    assert payload["data"]["companions"] == {
        "live-photo": 1,
        "edit-record": 1,
        "edited-render": 1,
    }


def test_report_without_companions_reports_stable_zeros(
    library: LibraryManifest, cull: _CULL, tmp_path: Path
) -> None:
    folder = tmp_path / "plain"
    folder.mkdir()
    (folder / "IMG_0001.JPG").write_bytes(_frame(library))
    db = tmp_path / "cull.sqlite"
    _scan(cull, folder, db)

    payload = json_payload(cull(["report", "--db", str(db), "--format", "json"]))

    assert payload["data"]["companions"] == {
        "live-photo": 0,
        "edit-record": 0,
        "edited-render": 0,
    }


def test_apple_photos_library_suffix_companions_bind_and_keep_orphan_3_mov_standalone(
    library: LibraryManifest, cull: _CULL, tmp_path: Path
) -> None:
    """Apple Photos 原片导出目录中的 <UUID>_3.mov 与 <UUID>_5.aae 绑定，且不误伤独立 *_3.mov。"""
    folder = tmp_path / "originals-4"
    folder.mkdir()
    frame = _frame(library)
    (folder / "4009AC16.JPG").write_bytes(frame)
    (folder / "4009AC16_3.mov").write_bytes(b"\x00" * 32)
    (folder / "4009AC16_5.aae").write_bytes(b"<?xml version='1.0'?>\n")
    (folder / "4018713D.mov").write_bytes(b"\x00" * 32)
    (folder / "4018713D_5.aae").write_bytes(b"<?xml version='1.0'?>\n")
    # 无同名主静图时，带 _3 后缀的视频保持独立视频，不误绑；孤立 _5.aae 记入 sidecars
    (folder / "trip_3.mov").write_bytes(b"\x00" * 32)
    (folder / "orphan_5.aae").write_bytes(b"<?xml version='1.0'?>\n")
    db = tmp_path / "cull.sqlite"

    data = _scan(cull, folder, db)

    assert _names(data) == ["4009AC16.JPG", "4018713D.mov", "trip_3.mov"]
    assert data["excluded"] == {"videos": 0, "png": 0, "raw": 0, "sidecars": 1}
    assert _companions(db) == [
        ("4009AC16_3.mov", "live-photo", "4009AC16.JPG"),
        ("4009AC16_5.aae", "edit-record", "4009AC16.JPG"),
        ("4018713D_5.aae", "edit-record", "4018713D.mov"),
    ]
