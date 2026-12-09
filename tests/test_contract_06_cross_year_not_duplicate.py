"""契约 6（规格 §8.2 用例 6）：跨年份的相似构图不许被判成"重复"。

**这条现在是红的，而且是被严格钉住的。** `strict=True` 的意思是：一旦实现修好、
断言开始通过，pytest 会反过来报错，逼着人来把这个标记摘掉。缺陷因此不可能悄悄消失。

实测（2026-12-08，本机，合成夹具）：

- `cross-year/` 三张相隔整年、同月同日同时刻，pHash 两两汉明距离 **0**；
  把内容真换掉（不同位置/大小的人形 + 地标高度差）也只有 **2–4**。
- 默认用户流是 `scan → rate → group`（`cull open` 就是这个顺序），而 `rate` 落的 pHash
  由 `group` 的近似通道读取，**那个通道不看时间**。
- 结果：三张跨年照片 + `no-exif/plain.jpg`（无时间、同画布）被并成 **一个**
  `near-duplicate` 簇。

为什么不在这里修：把阈值调小让这条变绿，正是规格 §8.3 / M5 明令禁止的
「没有真实导入样本就产出阈值结论」—— 合成夹具上 253 对里有 168 对距离 ≤ 8，
pHash 在这批数据上本来就没有分辨力，调它只是在拟合夹具。

正确的修法方向（留给作者定，不是这条测试的事）：给 L1 近似通道加时间/设备约束，
或者只在显式 `--mode visual` 时启用它。无论哪条，都需要先有真实样本做标定。
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Sequence
from pathlib import Path

import pytest

from cli_harness import CullRun
from fixtures.make_library import LibraryManifest

_CULL = Callable[[Sequence[str]], CullRun]

# 期望行为：跨年同构图各自成簇，没有任何 near-duplicate 簇。
# 当前实现做不到，所以整条测试挂 strict xfail。
_EXPECTED_FAILURE = pytest.mark.xfail(
    strict=True,
    reason="已知缺陷：group 的 pHash 通道不看时间，跨年同构图在默认流程里被并成一簇",
)


def _near_duplicate_clusters(db: Path) -> list[list[str]]:
    """读出所有 `near-duplicate` 簇的成员路径，路径取相对图库根。"""

    con = sqlite3.connect(db)
    try:
        rows = con.execute(
            "SELECT g.id, p.path FROM photo_group g"
            " JOIN group_member m ON m.group_id = g.id"
            " JOIN photo p ON p.id = m.photo_id"
            " WHERE g.reason = 'near-duplicate'"
            " ORDER BY g.id, p.path"
        ).fetchall()
    finally:
        con.close()

    clusters: dict[int, list[str]] = {}
    for group_id, path in rows:
        clusters.setdefault(group_id, []).append(Path(path).name)
    return list(clusters.values())


@_EXPECTED_FAILURE
def test_cross_year_same_composition_is_not_a_duplicate(
    library: LibraryManifest, cull: _CULL, tmp_path: Path
) -> None:
    db = tmp_path / "cull.sqlite"

    # 默认用户流：cull open 就是这三步，顺序不能省 —— 少了 rate 就没有 pHash，
    # 这条缺陷会被掩盖成"近似通道没跑"。
    cull(["scan", str(library.library_root), "--db", str(db)])
    cull(["rate", "--db", str(db)])
    cull(["group", "--db", str(db)])

    assert _near_duplicate_clusters(db) == [], (
        "跨年同构图被判成了重复；用例 6 要防的就是这个"
    )


@_EXPECTED_FAILURE
def test_cross_year_photos_land_in_separate_clusters(
    library: LibraryManifest, cull: _CULL, tmp_path: Path
) -> None:
    """换个角度钉同一件事：三张跨年照片不该共处任何一个簇。"""

    db = tmp_path / "cull.sqlite"
    cull(["scan", str(library.library_root), "--db", str(db)])
    cull(["rate", "--db", str(db)])
    cull(["group", "--db", str(db)])

    con = sqlite3.connect(db)
    try:
        rows = con.execute(
            "SELECT p.path, m.group_id FROM photo p"
            " JOIN group_member m ON m.photo_id = p.id"
            " WHERE p.path LIKE '%cross-year%'"
        ).fetchall()
    finally:
        con.close()

    assert len(rows) == 3, f"夹具应有三张跨年照片，实得 {len(rows)}"
    assert len({group_id for _, group_id in rows}) == 3, (
        "三张跨年照片被分进了同一个簇"
    )
