"""契约 2（规格 §8.2 用例 2）：坏文件跳过并记录，退出码区分"完成"与"完成但有跳过"。"""

from __future__ import annotations

import os
import shutil
import sqlite3
from collections.abc import Callable, Sequence
from pathlib import Path

import pytest

from cli_harness import CullRun, json_payload
from fixtures.make_library import LibraryManifest

_CULL = Callable[[Sequence[str]], CullRun]


def test_broken_folder_completes_with_partial_exit_code(
    library: LibraryManifest, cull: _CULL, tmp_path: Path
) -> None:
    db = tmp_path / "cull.sqlite"
    folder = library.library_root / "malformed"

    run = cull(["scan", str(folder), "--db", str(db), "--format", "json"])
    payload = json_payload(run)

    assert run.exit_code == 1, "坏文件不阻止流程，但退出码必须和‘全部完成’区分开"
    assert payload["data"]["photos"] == []
    assert payload["data"]["stats"]["skipped"] == 2
    assert sorted(record["reason"] for record in payload["data"]["skipped"]) == [
        "empty",
        "truncated",
    ]


def test_skips_are_recorded_in_the_database_only_once(
    library: LibraryManifest, cull: _CULL, tmp_path: Path
) -> None:
    db = tmp_path / "cull.sqlite"
    folder = library.library_root / "malformed"

    cull(["scan", str(folder), "--db", str(db), "--format", "json"])
    second = json_payload(cull(["scan", str(folder), "--db", str(db), "--format", "json"]))

    assert len(_skip_rows(db)) == 2, "跳过记账是 upsert，不该随扫描次数变多"
    assert second["data"]["stats"]["skipped"] == 2


def test_clean_folder_exits_zero(
    library: LibraryManifest, cull: _CULL, tmp_path: Path
) -> None:
    db = tmp_path / "cull.sqlite"

    run = cull(
        ["scan", str(library.library_root / "scene-03"), "--db", str(db), "--format", "json"]
    )

    assert run.exit_code == 0
    assert json_payload(run)["data"]["skipped"] == []


def test_unreadable_file_is_skipped_with_a_reason(
    library: LibraryManifest, cull: _CULL, tmp_path: Path
) -> None:
    """用目录冒充 ``.jpg`` 制造"打不开"。

    Windows 没法用 chmod 造出不可读文件，而"打不开"实际走的是同一条 OSError
    通道 —— 断言的是代码面对 OSError 的行为，不是某个平台的权限模型。
    """
    folder = tmp_path / "photos"
    folder.mkdir()
    shutil.copyfile(library.by_group("scene-01")[0].path, folder / "ok.jpg")
    (folder / "denied.jpg").mkdir()

    run = cull(["scan", str(folder), "--db", str(tmp_path / "db.sqlite"), "--format", "json"])
    payload = json_payload(run)

    assert run.exit_code == 1
    assert [record["reason"] for record in payload["data"]["skipped"]] == ["unreadable"]
    assert payload["data"]["stats"]["unchanged"] == 0
    assert len(payload["data"]["photos"]) == 1


def test_trailing_bytes_after_eoi_are_not_truncation(
    library: LibraryManifest, cull: _CULL, tmp_path: Path
) -> None:
    """真实相机（DJI 实测）会在 FFD9 之后追加几百字节；判成坏文件是误报。

    截断的判据是"整份文件里找不到 EOI"，不是"EOI 必须正好落在最后一字节"。
    """
    folder = tmp_path / "photos"
    folder.mkdir()
    source = library.by_group("scene-01")[0].path
    (folder / "dji-like.JPG").write_bytes(source.read_bytes() + b"\x00" * 680)

    run = cull(["scan", str(folder), "--db", str(tmp_path / "db.sqlite"), "--format", "json"])
    payload = json_payload(run)

    assert run.exit_code == 0, f"尾随字节被误判：{payload['data']['skipped']}"
    assert payload["data"]["stats"]["skipped"] == 0
    assert len(payload["data"]["photos"]) == 1


@pytest.mark.skipif(os.name != "posix", reason="chmod 000 只在 POSIX 上真能造出不可读目录")
def test_unreadable_subdirectory_is_recorded_not_silently_dropped(
    library: LibraryManifest, cull: _CULL, tmp_path: Path
) -> None:
    """漏扫一整个子树还报 exit=0，等于骗用户“扫全了”。

    ``Path.rglob`` 遇到 ``PermissionError`` 当作“这个目录不存在”，于是子树里的
    照片既不进 ``photos`` 也不进 ``skipped``。§8.2 用例 2 要的是“跳过并记录 + 退出
    码可区分”，无权限目录与损坏文件是同一类事实。
    """
    photos = tmp_path / "photos"
    (photos / "visible").mkdir(parents=True)
    (photos / "locked").mkdir()
    frames = library.by_group("scene-01")
    shutil.copyfile(frames[0].path, photos / "visible" / "ok.jpg")
    shutil.copyfile(frames[1].path, photos / "locked" / "hidden.jpg")
    locked = photos / "locked"
    locked.chmod(0o000)

    try:
        run = cull(["scan", str(photos), "--db", str(tmp_path / "db.sqlite"), "--format", "json"])
    finally:
        locked.chmod(0o755)

    payload = json_payload(run)

    assert run.exit_code == 1, "漏扫一个子树却报 exit=0，等于骗用户扫全了"
    assert payload["data"]["stats"]["candidates"] == 1
    assert [record["reason"] for record in payload["data"]["skipped"]] == ["unreadable"]
    assert payload["data"]["skipped"][0]["path"].endswith("/locked")


def test_missing_folder_is_a_fatal_error_not_a_skip(cull: _CULL, tmp_path: Path) -> None:
    """3（错误）与 1（部分完成）必须分得开：前者是"你给错了"，后者是"我跳过了"。"""
    run = cull(
        ["scan", str(tmp_path / "nope"), "--db", str(tmp_path / "db.sqlite"), "--format", "json"]
    )

    assert run.exit_code == 3
    payload = json_payload(run)
    assert payload["error"]["kind"] == "io"
    assert "nope" in payload["error"]["message"]


def _skip_rows(db: Path) -> list[tuple[str, str]]:
    with sqlite3.connect(db) as connection:
        rows: list[tuple[str, str]] = connection.execute(
            "SELECT path, reason FROM scan_skip ORDER BY path"
        ).fetchall()
    return rows
