"""唯一验证入口的契约：顺序、遇错即停、退出码透传、耗时打印。"""

from __future__ import annotations

import re
import shutil
from collections.abc import Iterator
from pathlib import Path

import pytest

import verify
from verify import STEPS, Step, main, run_steps


def test_steps_are_the_three_gates_in_order() -> None:
    assert [step.name for step in STEPS] == ["ruff", "mypy", "pytest"]
    assert [step.argv for step in STEPS] == [("ruff", "check"), ("mypy", "src"), ("pytest", "-q")]


def test_all_green_returns_zero_and_reports_total() -> None:
    printed: list[str] = []
    codes = iter([0, 0, 0])

    code = run_steps(invoke=lambda step: next(codes), clock=_fake_clock(), echo=printed.append)

    assert code == 0
    assert re.fullmatch(r"verify OK \(total \d+\.\d\ds\)", printed[-1])


def test_first_failure_stops_the_line_and_propagates_the_code() -> None:
    printed: list[str] = []
    invoked: list[str] = []
    codes = {"ruff": 0, "mypy": 7, "pytest": 0}

    def invoke(step: Step) -> int:
        invoked.append(step.name)
        return codes[step.name]

    code = run_steps(invoke=invoke, clock=_fake_clock(), echo=printed.append)

    assert code == 7
    assert invoked == ["ruff", "mypy"], "失败后不许继续跑后面的门禁"
    assert printed[-1].startswith("verify FAILED at mypy (total ")


def test_every_step_prints_its_own_elapsed_time() -> None:
    printed: list[str] = []

    run_steps(invoke=lambda step: 0, clock=_fake_clock(), echo=printed.append)

    timings = [line for line in printed if line.startswith("<==")]
    assert [line.split(":")[0] for line in timings] == ["<== ruff", "<== mypy", "<== pytest"]
    assert all(re.fullmatch(r"<== \w+: exit=0 \d+\.\d\ds", line) for line in timings)


def test_main_without_uv_is_a_configuration_error(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(shutil, "which", lambda name: None)

    assert main([]) == 2
    assert "未找到 uv" in capsys.readouterr().err


def test_main_runs_the_real_steps_when_uv_exists(monkeypatch: pytest.MonkeyPatch) -> None:
    """不真跑门禁：只证明 main 把 STEPS 原样交给 run_uv。"""

    seen: list[tuple[str, ...]] = []
    monkeypatch.setattr(shutil, "which", lambda name: "/usr/bin/uv")
    monkeypatch.setattr(verify, "run_uv", lambda step: seen.append(step.argv) or 0)

    assert main([]) == 0
    assert seen == [("ruff", "check"), ("mypy", "src"), ("pytest", "-q")]


def test_docs_name_the_entry_and_the_pwsh_one_is_gone() -> None:
    """入口搬过一次家，文档必须跟着搬 —— 这条盯的就是文档漂移。"""

    root = Path(__file__).resolve().parents[1]

    assert (root / "scripts" / "verify.py").is_file()
    assert not (root / "scripts" / "verify.ps1").exists()
    for doc in ("AGENTS.md", "README.md"):
        text = (root / doc).read_text(encoding="utf-8")
        assert "scripts/verify.py" in text, f"{doc} 没指向新入口"
        assert "verify.ps1" not in text, f"{doc} 还指着已删除的 pwsh 入口"


def _fake_clock(step: float = 1.0) -> verify.Clock:
    """每读一次前进 ``step`` 秒：耗时断言因此可算，且不必分配下标。"""

    def clock() -> float:
        return next(counter) * step

    counter: Iterator[int] = iter(range(10_000))
    return clock
