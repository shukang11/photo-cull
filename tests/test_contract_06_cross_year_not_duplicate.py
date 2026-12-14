"""契约 6（规格 §8.2 用例 6）：跨年份的相似构图不许被判成"重复"。

在默认用户流（`scan → rate → group`，`mode="auto"`）中，`rate` 落下的 pHash 由
`group` 的 L1 近似通道读取。为避免跨年份同构图及无 EXIF 照片被错误合并成
`near-duplicate` 簇（同时严守 M5，不靠调小阈值拟合合成夹具），`auto` 模式下的
pHash 通道要求时间兼容：

- 有时间与无时间照片不互连（防止无时间照片充当跨年并查集传递桥）；
- 有时间照片之间及合并后簇总时间跨度不超过 `phash_max_time_gap_s`（默认 24h）。

跨时间视觉去重仍可通过显式 `--mode visual` 启用。
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Sequence
from pathlib import Path

from cli_harness import CullRun
from fixtures.make_library import LibraryManifest

_CULL = Callable[[Sequence[str]], CullRun]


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
