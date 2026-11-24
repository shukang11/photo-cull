"""组级复核：看完 / 稍后再看。它**不是**照片决定，也不替代照片决定。

为什么单独一张表（2026-11-19 重设计 S3）：

* 旧进度「已处理 N/M」由 `decision ∪ star/lock` 推出，于是"一簇全留"像没干活，
  而"整簇标不要"又瞬间像做完了判断；
* 重切后 `group_id` 会复用，所以锚点用**时间最早那张照片的 id**，并同时存成员快照；
  成员集合一变，旧复核自动失效（`store.group_reviews` 里判 stale）。

本模块写组级复核和逐张已看记录。照片决定仍归 `decisions` / `marks`。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Final, Literal

from cull import store

ReviewStatus = Literal["done", "later"]
STATUSES: Final = ("done", "later")


class UnknownPhotoError(LookupError):
    """库里没有这张照片。"""


class UnknownGroupError(LookupError):
    """库里没有这个簇。"""


class UnknownReviewError(LookupError):
    """这个簇没有生效中的复核状态。"""


@dataclass(frozen=True)
class GroupReview:
    id: int
    anchor_photo_id: int
    member_ids: tuple[int, ...]
    status: str
    at: str
    undone_at: str | None

    def as_payload(self) -> dict[str, object]:
        return {
            "id": self.id,
            "anchor_photo_id": self.anchor_photo_id,
            "member_ids": list(self.member_ids),
            "status": self.status,
            "at": self.at,
            "undone_at": self.undone_at,
        }


def record_view(db_path: Path, photo_id: int) -> store.GroupReviewSummary:
    """记下大图已显示，返回与会话、报告共用的复核状态。"""
    with store.connect(db_path.resolve()) as db:
        if db.execute("SELECT 1 FROM photo WHERE id = ?", (photo_id,)).fetchone() is None:
            raise UnknownPhotoError(f"库里没有 id={photo_id} 的照片")
        db.execute(
            "INSERT INTO photo_view (photo_id) VALUES (?) ON CONFLICT DO NOTHING", (photo_id,)
        )
        return store.group_reviews(db)


def mark(db_path: Path, group_id: int, status: str) -> GroupReview:
    """重复提交幂等；换状态是同一行 UPDATE（成员快照一起刷新，stale 因此被解决）。"""
    if status not in STATUSES:
        msg = f"未知复核状态 {status!r}，只能是 {STATUSES}"
        raise ValueError(msg)
    database = db_path.resolve()
    anchor = store.group_anchor(database, group_id)
    if anchor is None:
        msg = f"库里没有 id={group_id} 的簇"
        raise UnknownGroupError(msg)
    with store.connect(database) as db:
        members = store.group_members(db, group_id)
        row = db.execute(
            "INSERT INTO group_review (anchor_photo_id, member_ids, status, at)"
            " VALUES (?, ?, ?, ?)"
            " ON CONFLICT(anchor_photo_id) WHERE undone_at IS NULL"
            " DO UPDATE SET status = excluded.status,"
            "  member_ids = excluded.member_ids,"
            "  at = CASE WHEN group_review.status = excluded.status"
            "            THEN group_review.at ELSE excluded.at END"
            " RETURNING id, anchor_photo_id, member_ids, status, at, undone_at",
            (anchor, json.dumps(list(members)), status, _now()),
        ).fetchone()
    if row is None:
        msg = "写入 group_review 失败"
        raise RuntimeError(msg)
    return _review_from_row(row)


def clear(db_path: Path, group_id: int) -> GroupReview:
    """撤销就地在原行打戳；没有生效复核是错误，不静默成功。"""
    database = db_path.resolve()
    anchor = store.group_anchor(database, group_id)
    if anchor is None:
        msg = f"库里没有 id={group_id} 的簇"
        raise UnknownGroupError(msg)
    with store.connect(database) as db:
        row = db.execute(
            "UPDATE group_review SET undone_at = ?"
            " WHERE anchor_photo_id = ? AND undone_at IS NULL"
            " RETURNING id, anchor_photo_id, member_ids, status, at, undone_at",
            (_now(), anchor),
        ).fetchone()
    if row is None:
        msg = f"簇 {group_id} 没有生效中的复核状态"
        raise UnknownReviewError(msg)
    return _review_from_row(row)


def _review_from_row(row: tuple[object, ...]) -> GroupReview:
    return GroupReview(
        id=int(row[0]),  # type: ignore[call-overload]
        anchor_photo_id=int(row[1]),  # type: ignore[call-overload]
        member_ids=tuple(int(value) for value in json.loads(str(row[2]))),
        status=str(row[3]),
        at=str(row[4]),
        undone_at=None if row[5] is None else str(row[5]),
    )


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")
