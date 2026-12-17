"""pytest 夹具：所有测试共享的入口与合成图库。"""

from __future__ import annotations

import shutil
from collections.abc import Callable, Sequence
from dataclasses import replace
from pathlib import Path

import pytest

from cli_harness import CullRun, run_cull
from fixtures.make_library import LibraryManifest, build_library


@pytest.fixture(autouse=True)
def _isolate_model_cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """测试默认不碰真实 ~/.cache/cull/models（后台索引线程零真实权重、零联网）。"""
    monkeypatch.setenv("CULL_MODEL_DIR", str(tmp_path / "cull-models"))


@pytest.fixture
def cull(capsys: pytest.CaptureFixture[str]) -> Callable[[Sequence[str]], CullRun]:
    """把 ``cull <argv>`` 当函数调用，返回退出码 + 两个输出通道。"""

    def invoke(argv: Sequence[str]) -> CullRun:
        return run_cull(argv, capsys)

    return invoke


@pytest.fixture(scope="session")
def library(tmp_path_factory: pytest.TempPathFactory) -> LibraryManifest:
    """整套合成图库。每个测试会话只生成一次 —— 确定性由 make_library.py 保证。"""
    return build_library(tmp_path_factory.mktemp("fixtures") / "fixtures-out")


@pytest.fixture
def writable_library(library: LibraryManifest, tmp_path: Path) -> LibraryManifest:
    """共享图库的一份可改副本。

    会动文件系统的测试（改 mtime、删文件）必须用它：断言“文件没变”的测试和
    “故意改文件”的测试如果共用一棵树，失败会互相栽赃。
    """
    target = tmp_path / "library"
    shutil.copytree(library.library_root, target)
    files = tuple(
        replace(photo, path=target / Path(photo.relative_path)) for photo in library.files
    )
    return replace(library, root=tmp_path, library_root=target, files=files)
