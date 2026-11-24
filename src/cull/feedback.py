"""Record and undo local grouping feedback without changing photos or their decisions."""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from cull import store

FeedbackKind = Literal["mismerge", "missed"]


class UnknownTargetError(LookupError):
    """No such group or active feedback."""


class InapplicableFeedbackError(ValueError):
    """A singleton cannot be a mismerge."""


def change(
    db_path: Path, group_id: int, kind: FeedbackKind, *, undo: bool = False,
) -> dict[str, object]:
    with store.connect(db_path.resolve()) as db:
        db.execute("BEGIN IMMEDIATE")
        anchor = store.group_anchor_in(db, group_id)
        if anchor is None:
            raise UnknownTargetError("找不到这个簇")
        members = store.group_members(db, group_id)
        if kind == "mismerge" and len(members) < 2:
            raise InapplicableFeedbackError("单张簇不能标为错合")
        active = _active(db, group_id, anchor, kind, members)
        now = datetime.now(UTC).isoformat(timespec="microseconds")
        snapshot = json.dumps(members)
        if undo:
            if active is None:
                raise UnknownTargetError("找不到生效的分组反馈")
            row = db.execute(
                "UPDATE group_feedback SET undone_at = ? WHERE id = ? RETURNING *",
                (now, active[0]),
            ).fetchone()
        elif active is None:
            row = db.execute(
                "INSERT INTO group_feedback (photo_id, kind, member_ids, at)"
                " VALUES (?, ?, ?, ?) RETURNING *", (anchor, kind, snapshot, now),
            ).fetchone()
        elif set(json.loads(str(active[3]))) == set(members):
            row = active
        else:
            row = db.execute(
                "UPDATE group_feedback SET photo_id = ?, member_ids = ?, at = ?"
                " WHERE id = ? RETURNING *", (anchor, snapshot, now, active[0]),
            ).fetchone()
        assert row is not None
    return {
        "id": row[0], "photo_id": row[1], "kind": row[2],
        "member_ids": json.loads(str(row[3])), "at": row[4], "undone_at": row[5],
    }


def _active(
    db: sqlite3.Connection, group_id: int, anchor: int, kind: FeedbackKind,
    members: tuple[int, ...],
) -> tuple[object, ...] | None:
    rows: list[tuple[object, ...]] = db.execute(
        "SELECT f.* FROM group_feedback f JOIN group_member m ON m.photo_id = f.photo_id"
        " WHERE m.group_id = ? AND f.kind = ? AND f.undone_at IS NULL"
        " ORDER BY (f.photo_id = ?) DESC, f.id DESC", (group_id, kind, anchor),
    ).fetchall()
    current = set(members)
    for row in rows:
        if set(json.loads(str(row[3]))) == current:
            return row
    return rows[0] if rows else None
