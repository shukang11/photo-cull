"""T1 验收：CLI 面存在且 ``--format json`` 从第一个命令就是合法的（规格 §8.1、§7.1 CLI 面）。"""

from __future__ import annotations

import json
import re
import subprocess
from collections.abc import Callable, Sequence

from cli_harness import REPO_ROOT, CullRun, json_payload

_SEMVER = re.compile(r"\d+\.\d+\.\d+")


def test_version_json_is_one_valid_json_document(cull: Callable[[Sequence[str]], CullRun]) -> None:
    run = cull(["--version", "--format", "json"])

    assert run.exit_code == 0
    payload = json_payload(run)
    assert payload["command"] == "version"
    assert payload["data"]["name"] == "cull"
    assert _SEMVER.fullmatch(payload["data"]["version"])


def test_format_flag_works_before_the_command_too(cull: Callable[[Sequence[str]], CullRun]) -> None:
    run = cull(["--format", "json", "--version"])

    assert run.exit_code == 0
    assert json_payload(run)["data"]["name"] == "cull"


def test_version_text_mode_stays_human(cull: Callable[[Sequence[str]], CullRun]) -> None:
    run = cull(["--version"])

    assert run.exit_code == 0
    assert re.fullmatch(r"cull \d+\.\d+\.\d+\n", run.stdout)


def test_unknown_command_is_a_usage_error(cull: Callable[[Sequence[str]], CullRun]) -> None:
    run = cull(["no-such-command"])

    assert run.exit_code == 2
    assert run.stdout == ""
    assert "usage:" in run.stderr


def test_console_script_entry_point_is_wired() -> None:
    """真实入口（uv 装出来的 ``cull`` 可执行文件），不是进程内调用。"""
    completed = subprocess.run(
        ["uv", "run", "cull", "--version", "--format", "json"],
        capture_output=True,
        text=True,
        cwd=REPO_ROOT,
        timeout=120,
        check=False,
    )

    assert completed.returncode == 0, completed.stderr
    assert json.loads(completed.stdout)["data"]["name"] == "cull"
