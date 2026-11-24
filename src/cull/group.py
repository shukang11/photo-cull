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
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from cull import store
from cull.cluster import Cluster, PhotoFact, TakenAt, group_photos


@dataclass(frozen=True)
class GroupReport:
    clusters: int
    photos: int
    no_time: int
    window_s: int

    def as_payload(self) -> dict[str, object]:
        return {
            "clusters": self.clusters,
            "photos": self.photos,
            "no_time": self.no_time,
            "window_s": self.window_s,
        }


def rebuild(db_path: Path, *, window_s: int = 10) -> GroupReport:
    """按当前库里的照片事实重切一遍簇，返回覆盖情况。"""
    max_span_s = 60
    with store.connect(db_path.resolve()) as db:
        clusters = group_photos(_facts(db), window_s=window_s, max_span_s=max_span_s)
        _replace_groups(db, clusters)
        report = GroupReport(
            clusters=len(clusters),
            photos=sum(len(cluster.members) for cluster in clusters),
            no_time=sum(1 for cluster in clusters if cluster.reason == "no-time"),
            window_s=window_s,
        )
        _record_run(db, report, max_span_s)
    return report


def _record_run(db: sqlite3.Connection, report: GroupReport, max_span_s: int) -> None:
    """页面要说明"这个窗口是展示默认值"，所以参数必须落库，不能靠 review 猜。"""
    db.execute(
        "INSERT INTO group_run (grouped_at, window_s, max_span_s, clusters, photos, no_time)"
        " VALUES (?, ?, ?, ?, ?, ?)",
        (
            datetime.now(UTC).isoformat(timespec="seconds"),
            report.window_s,
            max_span_s,
            report.clusters,
            report.photos,
            report.no_time,
        ),
    )


def _facts(db: sqlite3.Connection) -> list[PhotoFact]:
    rows = db.execute(
        "SELECT id, device_key, taken_local, taken_offset, subsec, subsec_known"
        " FROM photo WHERE missing_at IS NULL ORDER BY id"
    ).fetchall()
    return [
        PhotoFact(
            id=row[0],
            device_key=row[1] if row[1] is not None else f"unknown:{row[0]}",
            taken=_taken(row),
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
