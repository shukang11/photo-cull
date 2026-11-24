"""通过 CLI 驱动 cull —— 测试只碰 argv / stdout / SQLite，不碰任何内部函数（规格 §8.1）。"""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from cull.cli import main

REPO_ROOT = Path(__file__).resolve().parents[1]


@dataclass(frozen=True)
class CullRun:
    """一次 CLI 调用的完整可观测面。"""

    exit_code: int
    stdout: str
    stderr: str


def run_cull(argv: Sequence[str], capsys: pytest.CaptureFixture[str]) -> CullRun:
    code = main(list(argv))
    captured = capsys.readouterr()
    return CullRun(exit_code=code, stdout=captured.out, stderr=captured.err)


def json_payload(run: CullRun) -> dict[str, Any]:
    """把 stdout 整体当作一个 JSON 文档解析；有多余字节就会在这里炸。"""
    payload: dict[str, Any] = json.loads(run.stdout)
    return payload
