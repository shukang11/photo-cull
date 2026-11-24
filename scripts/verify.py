"""Cull 的唯一验证入口：ruff check -> mypy src -> pytest -q。

为什么是 Python 而不是 PowerShell（作者 2026-11-18 决定）：同一份仓库要在 Windows
和 macOS 上都能验证，``pwsh`` 不是处处都有。入口只有一条，文档里不要并列列出三步 ——
"融过了吗"只有一个答案来源。

每一步打印自己的耗时，末尾打印总耗时；任一步非零立即退出并返回该退出码。

用法::

    uv run python scripts/verify.py
"""

from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass

UV = "uv"


@dataclass(frozen=True)
class Step:
    """一道门禁：名字只用来打印，argv 交给 ``uv run``。"""

    name: str
    argv: tuple[str, ...]


STEPS: tuple[Step, ...] = (
    Step("ruff", ("ruff", "check")),
    Step("mypy", ("mypy", "src")),
    Step("pytest", ("pytest", "-q")),
)

def say(line: str) -> None:
    """立刻落盘：子进程直接写 fd，本进程若攒着缓冲，输出顺序会乱。"""

    print(line, flush=True)


Invoke = Callable[[Step], int]
Clock = Callable[[], float]
Echo = Callable[[str], None]


def run_uv(step: Step) -> int:
    """真跑一道门禁；``uv`` 由 main 先确认存在，这里不再兜底。"""

    return subprocess.run([UV, "run", *step.argv], check=False).returncode


def run_steps(
    steps: Sequence[Step] = STEPS,
    invoke: Invoke | None = None,
    clock: Clock = time.monotonic,
    echo: Echo = say,
) -> int:
    """按顺序跑，遇错即停，返回该步的退出码（全绿为 0）。只做编排，不做判断。"""

    runner = run_uv if invoke is None else invoke
    started = clock()
    for step in steps:
        echo(f"==> {step.name}")
        begin = clock()
        code = runner(step)
        echo(f"<== {step.name}: exit={code} {clock() - begin:.2f}s")
        if code != 0:
            echo(f"verify FAILED at {step.name} (total {clock() - started:.2f}s)")
            return code
    echo(f"verify OK (total {clock() - started:.2f}s)")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="verify.py", description="唯一验证入口：ruff -> mypy -> pytest。"
    )
    parser.parse_args(argv)
    if shutil.which(UV) is None:
        print(f"[ERROR] 未找到 {UV}。装上 uv 再重试：https://docs.astral.sh/uv/", file=sys.stderr)
        return 2
    return run_steps()


if __name__ == "__main__":
    sys.exit(main())
