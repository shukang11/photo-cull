"""切簇并落库：读照片事实 → 纯函数切 → 整表重建。

为什么整表重建而不是增量：切簇是全局性质（一张照片的时间变了，邻居的簇都
变），增量维护的复杂度远超它省下的时间（198 簇是毫秒级）。重建只碰
``photo_group`` / ``group_member``，**不碰 decision** —— 标记挂在照片上，
不挂簇，重切不会丢任何决策（P2）。

设备键为 NULL 的照片（没有 EXIF Make/Model）不与他人成群：没有设备证据就
不能声称"同一台机器拍的"，给每张一个独占键，宁可少合（L0 的取向）。
"""

from __future__ import annotations

import sqlite3
import struct
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from cull import store
from cull.cluster import (
    DEFAULT_MAX_GROUP_SIZE,
    DEFAULT_PHASH_THRESHOLD,
    DEFAULT_VISUAL_THRESHOLD,
    Cluster,
    GroupConfig,
    GroupMode,
    PhotoFact,
    TakenAt,
    group_photos_hybrid,
)

DEFAULT_VISUAL_KIND = "dinov2-small/1"


@dataclass(frozen=True)
class GroupReport:
    clusters: int
    photos: int
    no_time: int
    window_s: int
    mode: GroupMode = "auto"
    phash_threshold: int = DEFAULT_PHASH_THRESHOLD
    visual_threshold: float = DEFAULT_VISUAL_THRESHOLD
    max_group_size: int = DEFAULT_MAX_GROUP_SIZE
    visual_algo: str | None = None
    near_duplicate: int = 0
    visual_similar: int = 0

    def as_payload(self) -> dict[str, object]:
        return {
            "clusters": self.clusters,
            "photos": self.photos,
            "no_time": self.no_time,
            "window_s": self.window_s,
            "mode": self.mode,
            "phash_threshold": self.phash_threshold,
            "visual_threshold": self.visual_threshold,
            "max_group_size": self.max_group_size,
            "visual_algo": self.visual_algo,
            "near_duplicate": self.near_duplicate,
            "visual_similar": self.visual_similar,
        }


def rebuild(
    db_path: Path,
    *,
    window_s: int = 10,
    mode: GroupMode = "auto",
    phash_threshold: int = DEFAULT_PHASH_THRESHOLD,
    visual_threshold: float = DEFAULT_VISUAL_THRESHOLD,
    max_group_size: int = DEFAULT_MAX_GROUP_SIZE,
    visual_kind: str = DEFAULT_VISUAL_KIND,
) -> GroupReport:
    """按当前库里的照片事实（时间 + pHash + 视觉向量）重切一遍簇，返回覆盖情况。"""
    max_span_s = 60
    config = GroupConfig(
        mode=mode,
        window_s=window_s,
        max_span_s=max_span_s,
        phash_threshold=phash_threshold,
        visual_threshold=visual_threshold,
        max_group_size=max_group_size,
    )
    with store.connect(db_path.resolve()) as db:
        facts = _facts(db)
        phashes = _phashes(db) if mode != "time" else {}
        embeddings = _embeddings(db, visual_kind) if mode != "time" else {}
        clusters = group_photos_hybrid(
            facts, config=config, phashes=phashes, embeddings=embeddings
        )
        _replace_groups(db, clusters)
        used_visual_algo = visual_kind if embeddings else None
        report = GroupReport(
            clusters=len(clusters),
            photos=sum(len(cluster.members) for cluster in clusters),
            no_time=sum(1 for cluster in clusters if cluster.reason == "no-time"),
            window_s=window_s,
            mode=mode,
            phash_threshold=phash_threshold,
            visual_threshold=visual_threshold,
            max_group_size=max_group_size,
            visual_algo=used_visual_algo,
            near_duplicate=sum(1 for cluster in clusters if cluster.reason == "near-duplicate"),
            visual_similar=sum(1 for cluster in clusters if cluster.reason == "visual-similar"),
        )
        _record_run(db, report, max_span_s)
    return report


def _record_run(db: sqlite3.Connection, report: GroupReport, max_span_s: int) -> None:
    """页面要说明"这些参数是展示默认值"，所以参数必须落库，不能靠 review 猜。"""
    db.execute(
        "INSERT INTO group_run ("
        "grouped_at, window_s, max_span_s, clusters, photos, no_time,"
        " mode, phash_threshold, visual_threshold, max_group_size, visual_algo"
        ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            datetime.now(UTC).isoformat(timespec="seconds"),
            report.window_s,
            max_span_s,
            report.clusters,
            report.photos,
            report.no_time,
            report.mode,
            report.phash_threshold,
            report.visual_threshold,
            report.max_group_size,
            report.visual_algo,
        ),
    )


def _phashes(db: sqlite3.Connection) -> dict[int, int]:
    rows = db.execute("SELECT photo_id, phash FROM photo_hash").fetchall()
    result: dict[int, int] = {}
    for photo_id, blob in rows:
        if isinstance(blob, bytes) and len(blob) == 8:
            result[int(photo_id)] = int.from_bytes(blob, "big")
    return result


def _embeddings(db: sqlite3.Connection, kind: str) -> dict[int, tuple[float, ...]]:
    rows = db.execute(
        "SELECT photo_id, dim, vec FROM embedding WHERE kind = ?", (kind,)
    ).fetchall()
    result: dict[int, tuple[float, ...]] = {}
    for photo_id, dim, blob in rows:
        if isinstance(blob, bytes) and isinstance(dim, int) and len(blob) == dim * 4:
            result[int(photo_id)] = struct.unpack(f"<{dim}f", blob)
    return result


def _facts(db: sqlite3.Connection) -> list[PhotoFact]:
    rows = db.execute(
        "SELECT id, device_key, taken_local, taken_offset, subsec, subsec_known, media_kind"
        " FROM photo WHERE missing_at IS NULL ORDER BY id"
    ).fetchall()
    return [
        PhotoFact(
            id=row[0],
            device_key=row[1] if row[1] is not None else f"unknown:{row[0]}",
            taken=_taken(row),
            media_kind="video" if str(row[6]) == "video" else "photo",
        )
        for row in rows
    ]


def _taken(row: tuple[object, ...]) -> TakenAt | None:
    return TakenAt.from_stored(
        local=row[2] if isinstance(row[2], str) else None,
        offset=row[3] if isinstance(row[3], str) else None,
        subsec=row[4] if isinstance(row[4], str) else None,
        subsec_known=bool(row[5]),
    )


def _replace_groups(db: sqlite3.Connection, clusters: list[Cluster]) -> None:
    db.execute("DELETE FROM group_member")
    db.execute("DELETE FROM photo_group")
    for cluster in clusters:
        row = db.execute(
            "INSERT INTO photo_group (reason) VALUES (?) RETURNING id", (cluster.reason,)
        ).fetchone()
        if row is None:
            msg = "写入 photo_group 失败"
            raise RuntimeError(msg)
        db.executemany(
            "INSERT INTO group_member (group_id, photo_id) VALUES (?, ?)",
            [(row[0], member.id) for member in cluster.members],
        )
