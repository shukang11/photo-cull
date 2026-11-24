"""包内资源：模板与静态文件必须从 ``cull.web`` 加载，不能依赖进程 cwd。

本轮不打包，但这条测试替将来的 wheel / pywebview 守门：谁把资源路径改成
相对 cwd 的字符串，这里就会从另一个目录启动并变红。
"""

from __future__ import annotations

from importlib.resources import files
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from cull import group, index
from cull.review import create_app
from fixtures.make_library import LibraryManifest


def _prepared(db: Path, library: LibraryManifest) -> None:
    index.scan_folder(library.library_root / "scene-01", db)
    group.rebuild(db)


def test_assets_live_inside_the_web_package() -> None:
    root = files("cull.web")

    assert root.joinpath("templates", "index.html").is_file()
    assert root.joinpath("static", "app.js").is_file()
    assert root.joinpath("static", "app.css").is_file()


def test_app_serves_from_another_working_directory(
    library: LibraryManifest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = tmp_path / "cull.sqlite"
    _prepared(db, library)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)

    client = TestClient(create_app(db, tmp_path / "thumbs"))

    assert client.get("/").status_code == 200
    assert client.get("/static/app.js").status_code == 200
    assert client.get("/static/app.css").status_code == 200


def test_hidden_attribute_always_wins_over_display_rules() -> None:
    """守 2026-11-18 真浏览器抓到的坑：.viewer 的 display:grid 曾压过 hidden。"""
    css = files("cull.web").joinpath("static", "app.css").read_text(encoding="utf-8")

    assert "[hidden]" in css and "display: none !important" in css
