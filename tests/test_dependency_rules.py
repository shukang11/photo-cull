"""四条依赖规则（模块契约第五节）：比类型更能防退化的机械检查。

规则一旦只能靠人记，迟早会被下一个人（或下一个 agent）绕过去。所以用 ast
扫源码：web 不许碰 SQL，cluster 保持纯函数，imaging 不知道库的存在。
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src" / "cull"
WEB_LAYER = (SRC / "review.py", *sorted((SRC / "web").rglob("*.py")))

_SQL = re.compile(r"\b(SELECT|INSERT INTO|UPDATE|DELETE FROM|CREATE TABLE)\b")


def _imports(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module is not None:
            names.add(node.module)
            names.update(f"{node.module}.{alias.name}" for alias in node.names)
    return names


def test_web_layer_never_imports_sqlite3() -> None:
    for path in WEB_LAYER:
        assert "sqlite3" not in _imports(path), f"{path} 在 web 层直接摸 sqlite3"


def test_web_layer_never_writes_sql() -> None:
    for path in WEB_LAYER:
        assert not _SQL.search(path.read_text(encoding="utf-8")), f"{path} 里有 SQL"


def test_web_layer_never_prints() -> None:
    """进度与诊断只走 stderr，且只有一个去向（模块契约第二节，坏味道 5）。"""
    for path in WEB_LAYER:
        assert "print(" not in path.read_text(encoding="utf-8"), f"{path} 在 web 层 print"


def test_cluster_is_a_pure_function_module() -> None:
    imports = _imports(SRC / "cluster.py")

    forbidden = {
        name
        for name in imports
        if name == "pathlib" or name.split(".")[0] in {"pathlib", "sqlite3", "onnxruntime"}
        or name.startswith("cull.store")
        or name.startswith("cull.imaging")
        or name.startswith("cull.embed")
    }
    assert not forbidden, f"cluster 不再是纯函数模块：{sorted(forbidden)}"


def test_imaging_does_not_know_about_the_database() -> None:
    for path in (SRC / "imaging.py", SRC / "thumbs.py"):
        assert not any(name.startswith("cull.store") for name in _imports(path))


def test_video_does_not_depend_on_database_or_web() -> None:
    imports = _imports(SRC / "video.py")
    forbidden = {
        name
        for name in imports
        if name.split(".")[0] in {"sqlite3", "fastapi"}
        or name.startswith(("cull.store", "cull.review", "cull.web"))
    }
    assert not forbidden, f"video.py 不应依赖数据库或 web 层：{sorted(forbidden)}"


def test_decisions_reads_lock_state_without_importing_marks() -> None:
    assert not any(name.startswith('cull.marks') for name in _imports(SRC / 'decisions.py'))


def test_signals_does_not_know_about_paths_or_the_database() -> None:
    """模块契约第五节规则 5：它只知道像素与数字。"""
    imports = _imports(SRC / "signals.py")

    forbidden = {
        name
        for name in imports
        if name.split(".")[0] in {"sqlite3", "pathlib"}
        or name.startswith("cull.store")
    }
    assert not forbidden, f"signals 不再是纯函数模块：{sorted(forbidden)}"


def test_review_exposes_exactly_thirty_three_routes() -> None:
    """路由计数不再靠文档自觉（module-boundaries §四之二）：直接数 @app. 装饰器。"""
    tree = ast.parse((SRC / "review.py").read_text(encoding="utf-8"))
    routes = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef)
        for decorator in node.decorator_list
        if isinstance(decorator, ast.Call)
        and isinstance(decorator.func, ast.Attribute)
        and isinstance(decorator.func.value, ast.Name)
        and decorator.func.value.id == "app"
    ]

    assert len(routes) == 49, (
        "19 条阶段一审查路由 + 4 条阶段二隔离/放回路由 + 5 条工作区路由"
        "（含移除最近打开与打开缓存目录）"
        " + 2 条视觉成簇与嵌入路由（group/rebuild、embed）"
        " + 2 条全局配置路由（GET/POST /api/config）"
        " + 1 条本地模型一键启用路由（POST /api/model/setup）"
        " + 1 条 Live Photo 单段 Range 路由（GET /live/{photo_id}）"
        " + 1 条内存实时进度路由（GET /api/progress）"
        " + 1 条总览统计路由（GET /api/overview）"
        " + 1 条独立视频单段 Range 与兼容转码路由（GET /video/{photo_id}）"
        " + 1 条视频支持一键启用路由（POST /api/video/setup）"
        " + 3 条 v0.3 语义检索与场地路由"
        "（/api/search、/api/photos/{id}/place、/api/search/index）"
        " + 2 条 v0.4 独立视频裁剪路由"
        "（PUT/DELETE /api/photos/{photo_id}/trim）"
        " + 1 条 v0.4 独立视频胶片缩略图条路由"
        "（GET /thumbs/{photo_id}/filmstrip）"
        " + 1 条 v0.4 语义索引状态路由（GET /api/search/status）"
        " + 1 条 v0.4 语义索引暂停路由（POST /api/search/index/pause）"
        " + 1 条 v0.5 视觉性能档位切换路由（POST /api/search/profile）"
        " + 2 条 v0.5 Phase 2C 人物聚类路由"
        "（GET /api/persons、POST /api/persons/{cluster_id}/rename）"
    )


def test_quarantine_does_not_depend_on_web_or_index() -> None:
    forbidden_prefixes = (
        "cull.review",
        "cull.web",
        "cull.index",
        "cull.decisions",
        "cull.marks",
    )
    forbidden = {
        name
        for name in _imports(SRC / "quarantine.py")
        if name.startswith(forbidden_prefixes)
    }
    assert not forbidden, f"quarantine 不应反向依赖上层或兄弟域模块：{sorted(forbidden)}"


def test_no_permanent_file_deletion_anywhere_in_package() -> None:
    """P2 永不真删：src/cull 下任何模块禁止出现 unlink / remove / rmtree 调用。"""
    forbidden_attrs = {"unlink", "remove", "rmtree"}
    for path in sorted(SRC.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                assert node.func.attr not in forbidden_attrs, (
                    f"{path} 出现禁止的物理删除调用 .{node.func.attr}()"
                )
