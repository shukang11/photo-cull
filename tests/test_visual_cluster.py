"""混合视觉成簇（A pHash 兜底 + B 视觉质心约束聚类）纯函数与落库单测。"""

from __future__ import annotations

import math
import struct
from datetime import datetime
from pathlib import Path

from cull import group, store
from cull.cluster import (
    GroupConfig,
    PhotoFact,
    TakenAt,
    group_photos_hybrid,
    hamming_distance_64,
)


def _fact(pid: int, *, sec: int | None = None, device: str = "cam-a") -> PhotoFact:
    taken = None if sec is None else TakenAt(local=datetime(2026, 11, 1, 12, 0, sec))
    return PhotoFact(id=pid, device_key=device, taken=taken)


def _unit(angle_deg: float) -> tuple[float, float]:
    rad = math.radians(angle_deg)
    return (math.cos(rad), math.sin(rad))


def test_hamming_distance_64_counts_differing_bits() -> None:
    assert hamming_distance_64(0x0, 0x0) == 0
    assert hamming_distance_64(0xFF, 0x0F) == 4
    assert hamming_distance_64(0, (1 << 64) - 1) == 64


def test_phash_groups_untimed_near_duplicates_without_embeddings() -> None:
    facts = [_fact(1), _fact(2), _fact(3)]
    phashes = {1: 0b1111_0000, 2: 0b1111_0011, 3: 0xFFFF_FFFF_FFFF_0000}

    clusters = group_photos_hybrid(
        facts,
        config=GroupConfig(mode="auto", phash_threshold=4),
        phashes=phashes,
    )

    by_reason = {c.reason: [m.id for m in c.members] for c in clusters}
    assert by_reason["near-duplicate"] == [1, 2]
    assert by_reason["no-time"] == [3]


def test_visual_clustering_groups_similar_untimed_photos_and_prevents_chain_drift() -> None:
    # 5 张无时间照片：每隔 25° 摆一张（cos(25°) ≈ 0.906 >= 0.85），
    # 但 0° 到 100° 的夹角太大（cos(100°) < 0），质心约束必须阻止链式漂移把 5 张全糊在一起。
    facts = [_fact(i) for i in range(1, 6)]
    embeddings = {i: _unit((i - 1) * 25.0) for i in range(1, 6)}

    clusters = group_photos_hybrid(
        facts,
        config=GroupConfig(mode="auto", visual_threshold=0.85, max_group_size=10),
        embeddings=embeddings,
    )

    sizes = sorted(len(c.members) for c in clusters)
    assert max(sizes) < 5
    assert any(c.reason == "visual-similar" and len(c.members) >= 2 for c in clusters)


def test_visual_clustering_respects_max_group_size_cap() -> None:
    facts = [_fact(i) for i in range(1, 7)]
    # 6 张几乎完全相同的向量，上限设为 3，必须拆成两组每组最多 3 张
    embeddings = dict.fromkeys(range(1, 7), (1.0, 0.0, 0.0))

    clusters = group_photos_hybrid(
        facts,
        config=GroupConfig(mode="visual", visual_threshold=0.9, max_group_size=3),
        embeddings=embeddings,
    )

    assert all(len(c.members) <= 3 for c in clusters)
    assert sorted(m.id for c in clusters for m in c.members) == [1, 2, 3, 4, 5, 6]


def test_auto_mode_keeps_existing_time_burst_intact_while_visual_mode_ignores_time() -> None:
    # 1,2 是连拍；3 是不同时间但视觉上和 1,2 很像的散图；4 是另一张和 3 很像的散图
    facts = [
        _fact(1, sec=0),
        _fact(2, sec=2),
        _fact(3, sec=50),
        _fact(4, sec=55),
    ]
    # 3 和 4 相隔 5s 但在不同设备，L0 不会合并它们
    facts[3] = _fact(4, sec=55, device="cam-b")
    embeddings = {
        1: (1.0, 0.0),
        2: (1.0, 0.0),
        3: (0.99, 0.14),
        4: (0.99, 0.14),
    }

    auto_clusters = group_photos_hybrid(
        facts, config=GroupConfig(mode="auto", visual_threshold=0.9), embeddings=embeddings
    )
    auto_map = {(c.reason, tuple(m.id for m in c.members)) for c in auto_clusters}
    assert ("time-window", (1, 2)) in auto_map
    assert ("visual-similar", (3, 4)) in auto_map

    visual_clusters = group_photos_hybrid(
        facts, config=GroupConfig(mode="visual", visual_threshold=0.9), embeddings=embeddings
    )
    assert len(visual_clusters) == 1
    assert visual_clusters[0].reason == "visual-similar"
    assert [m.id for m in visual_clusters[0].members] == [1, 2, 3, 4]

    time_clusters = group_photos_hybrid(
        facts, config=GroupConfig(mode="time", visual_threshold=0.9), embeddings=embeddings
    )
    assert all(c.reason == "time-window" for c in time_clusters)
    assert sorted(len(c.members) for c in time_clusters) == [1, 1, 2]


def test_group_rebuild_reads_phash_and_embedding_from_sqlite_and_preserves_decisions(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "cull.sqlite"
    with store.connect(db_path) as db:
        for pid in (1, 2, 3, 4):
            db.execute(
                "INSERT INTO photo (id, path, size, mtime_ns, content_hash, indexed_at,"
                " metadata_extracted) VALUES (?, ?, 100, 1, ?, '2026-11-24T00:00:00+00:00', 1)",
                (pid, f"p{pid}.jpg", f"h{pid}"),
            )
        # 1 和 2 近似副本（pHash 距离 = 1）
        db.execute(
            "INSERT INTO photo_hash VALUES (1, ?, 'phash64/1', '2026-11-24T00:00:00+00:00')",
            ((0x1111_2222_3333_4444).to_bytes(8, "big"),),
        )
        db.execute(
            "INSERT INTO photo_hash VALUES (2, ?, 'phash64/1', '2026-11-24T00:00:00+00:00')",
            ((0x1111_2222_3333_4445).to_bytes(8, "big"),),
        )
        # 3 和 4 视觉相似向量
        vec = struct.pack("<3f", 1.0, 0.0, 0.0)
        for pid in (3, 4):
            db.execute(
                "INSERT INTO embedding VALUES (?, 'dinov2-small/1', 3, ?,"
                " '2026-11-24T00:00:00+00:00')",
                (pid, vec),
            )
        db.execute(
            "INSERT INTO decision (photo_id, action, at) VALUES (1, 'drop', 'now')"
        )
        db.commit()

    report = group.rebuild(db_path, mode="auto", phash_threshold=8, visual_threshold=0.82)
    assert report.clusters == 2
    assert report.near_duplicate == 1
    assert report.visual_similar == 1
    assert report.visual_algo == "dinov2-small/1"

    with store.connect(db_path) as db:
        # 决策毫发无损（P2）
        assert db.execute("SELECT action FROM decision WHERE photo_id = 1").fetchone() == ("drop",)
        run_row = db.execute(
            "SELECT mode, phash_threshold, visual_threshold, max_group_size, visual_algo"
            " FROM group_run ORDER BY id DESC LIMIT 1"
        ).fetchone()
        assert run_row == ("auto", 8, 0.82, 24, "dinov2-small/1")
