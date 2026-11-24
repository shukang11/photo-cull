"""照片标记：偏好与保护独立，撤销保留历史；只写库，不碰照片。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from cull import store

MarkKind = Literal["star", "lock"]
KINDS = ("star", "lock")


class UnknownPhotoError(LookupError):
    """库里没有这张照片。"""


class UnknownMarkError(LookupError):
    """该照片没有这种生效标记。"""


class DroppedPhotoError(Exception):
    """先撤销不要，才能锁定。"""


@dataclass(frozen=True)
class PhotoMark:
    id: int
    photo_id: int
    kind: str
    at: str
    undone_at: str | None

    def as_payload(self) -> dict[str, object]:
        return {
            "id": self.id, "photo_id": self.photo_id, "kind": self.kind,
            "at": self.at, "undone_at": self.undone_at,
        }


def record(db_path: Path, photo_id: int, kind: MarkKind) -> PhotoMark:
    """重复提交由部分唯一索引兜底，返回原行（包括原始时间）。"""
    _validate_kind(kind)
    with store.connect(db_path.resolve()) as db:
        # 互斥检查和写入共用写事务，两个方向都先抢写锁。
        db.execute("BEGIN IMMEDIATE")
        if not store.photo_exists(db, photo_id):
            raise UnknownPhotoError(f"库里没有 id={photo_id} 的照片")
        if kind == "lock" and store.photo_is_dropped(db, photo_id):
            raise DroppedPhotoError("这张已标不要，先取消再锁定")
        row = db.execute(
            "INSERT INTO photo_mark (photo_id, kind, at) VALUES (?, ?, ?)"
            " ON CONFLICT(photo_id, kind) WHERE undone_at IS NULL"
            " DO UPDATE SET photo_id = excluded.photo_id"
            " RETURNING id, photo_id, kind, at, undone_at",
            (photo_id, kind, _now()),
        ).fetchone()
    if row is None:
        raise RuntimeError("写入 photo_mark 失败")
    return PhotoMark(*row)


def undo_current(db_path: Path, photo_id: int, kind: MarkKind) -> PhotoMark:
    """就地打撤销时间，再标产生新行；没有生效标记时报错。"""
    _validate_kind(kind)
    with store.connect(db_path.resolve()) as db:
        row = db.execute(
            "UPDATE photo_mark SET undone_at = ?"
            " WHERE photo_id = ? AND kind = ? AND undone_at IS NULL"
            " RETURNING id, photo_id, kind, at, undone_at",
            (_now(), photo_id, kind),
        ).fetchone()
    if row is None:
        raise UnknownMarkError(f"照片 {photo_id} 没有生效中的 {kind} 标记")
    return PhotoMark(*row)


def _validate_kind(kind: str) -> None:
    if kind not in KINDS:
        raise ValueError(f"未知标记 {kind!r}，只能是 {KINDS}")


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")
