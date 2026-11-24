"""契约 10（规格 §8.2 用例 10）：`--format json` 时 stdout 只有合法 JSON。

关键不在"能解析"，而在"同时有进度输出时仍然只有一个文档"—— 所以每条都额外
断言 stderr 非空：没有进度发生，这条测试就退化成"测什么也没打印"。
"""

from __future__ import annotations

import json
from collections.abc import Callable, Sequence
from pathlib import Path

from cli_harness import CullRun
from fixtures.make_library import LibraryManifest

_CULL = Callable[[Sequence[str]], CullRun]


def test_scan_json_stdout_is_one_document_while_progress_runs(
    library: LibraryManifest, cull: _CULL, tmp_path: Path
) -> None:
    run = cull(
        [
            "scan",
            str(library.library_root / "scene-01"),
            "--db",
            str(tmp_path / "db.sqlite"),
            "--format",
            "json",
        ]
    )

    assert run.exit_code == 0
    assert _single_document(run.stdout)["command"] == "scan"
    assert run.stderr.strip(), "进度行没有真的发生，这条测试就没有意义"


def test_decide_json_stdout_is_one_document_while_progress_runs(
    library: LibraryManifest, cull: _CULL, tmp_path: Path
) -> None:
    db = tmp_path / "db.sqlite"
    scan = _single_document(
        cull(
            [
                "scan",
                str(library.library_root / "scene-02"),
                "--db",
                str(db),
                "--format",
                "json",
            ]
        ).stdout
    )
    photo_id = scan["data"]["photos"][0]["id"]

    run = cull(["decide", "--db", str(db), "--photo", str(photo_id), "--keep", "--format", "json"])

    assert run.exit_code == 0
    assert _single_document(run.stdout)["data"]["decision"]["action"] == "keep"
    assert run.stderr.strip()


def test_error_path_stays_json_too(cull: _CULL, tmp_path: Path) -> None:
    """出错时 stdout 也不能混进人话 —— 否则 --format json 只在顺利时有意义。"""
    run = cull(
        ["scan", str(tmp_path / "missing"), "--db", str(tmp_path / "db.sqlite"), "--format", "json"]
    )

    assert run.exit_code == 3
    assert _single_document(run.stdout)["error"]["kind"] == "io"


def test_text_mode_keeps_the_two_channels_apart(
    library: LibraryManifest, cull: _CULL, tmp_path: Path
) -> None:
    run = cull(
        ["scan", str(library.library_root / "scene-03"), "--db", str(tmp_path / "db.sqlite")]
    )

    assert run.exit_code == 0
    assert run.stdout.startswith("scan:"), "结果走 stdout"
    assert run.stderr.strip(), "进度走 stderr"
    assert "scan:" in run.stderr


def _single_document(stdout: str) -> dict[str, object]:
    """整份 stdout 必须是一个 JSON 文档，且只有那一行。"""
    assert stdout.count("\n") == 1, f"stdout 有 {stdout.count(chr(10))} 行，json 模式只允许一行"
    payload: dict[str, object] = json.loads(stdout)
    return payload
