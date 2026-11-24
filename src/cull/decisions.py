"""决策：把「保留 / 不留」记成数据库里的一行标记。

P2（永不真删）在这里落地：本模块只写 SQLite，不 open、不 move、不 unlink
任何照片路径。任何"物理动作"属于第二阶段，不在本模块的词汇里。

M0 的边界：记标记、撤销标记。不批量、不自动、不做"最优张数"之类的判断（P1）。
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Final

from cull import store

KEEP: Final = "keep"
DROP: Final = "drop"
ACTIONS: Final = (KEEP, DROP)


class UnknownPhotoError(LookupError):
    """库里没有这张照片 —— 决策不能凭空产生。"""


class UnknownDecisionError(LookupError):
    """库里没有这条决策。"""


class LockedPhotoError(Exception):
    """标不要前必须先解锁。"""


class AlreadyUndoneError(Exception):
    """这条决策已经被撤销过了 —— 重复撤销不能静默成功。"""


class UnknownGroupError(LookupError):
    """库里没有这个簇（或它已经没有成员）。"""


class UnknownBatchError(LookupError):
    """库里没有这个批次 —— 撤销批量的入口不能凭空成功。"""


@dataclass(frozen=True)
class BatchReport:
    """一次批量标不要的结果。跳过项如实回报，不做假成功。"""

    id: int
    action: str
    requested: int
    applied: int
    skipped_locked: int
    skipped_already: int

    def as_payload(self) -> dict[str, object]:
        return {
            "id": self.id,
            "action": self.action,
            "requested": self.requested,
            "applied": self.applied,
            "skipped_locked": self.skipped_locked,
            "skipped_already": self.skipped_already,
        }


@dataclass(frozen=True)
class BatchItem:
    photo_id: int
    decision_id: int


@dataclass(frozen=True)
class BatchUndo:
    """撤销一批：``kept`` 是"该批之后被改过、因此不动"的条数。"""

    id: int
    undone: int
    kept: int

    def as_payload(self) -> dict[str, object]:
        return {"id": self.id, "undone": self.undone, "kept": self.kept}


@dataclass(frozen=True)
class Decision:
    id: int
    photo_id: int
    action: str
    at: str
    undone_at: str | None

    def as_payload(self) -> dict[str, object]:
        return {
            "id": self.id,
            "photo_id": self.photo_id,
            "action": self.action,
            "at": self.at,
            "undone_at": self.undone_at,
        }


def record(db_path: Path, photo_id: int, action: str) -> Decision:
    """给一张已经入索引的照片记一条 keep/drop 标记。"""
    if action not in ACTIONS:
        msg = f"未知动作 {action!r}，只能是 {ACTIONS}"
        raise ValueError(msg)

    with store.connect(db_path.resolve()) as db:
        db.execute("BEGIN IMMEDIATE")
        if not store.photo_exists(db, photo_id):
            msg = f"库里没有 id={photo_id} 的照片，先 scan 再 decide"
            raise UnknownPhotoError(msg)
        if action == DROP and "lock" in store.photo_marks(db, photo_id):
            raise LockedPhotoError("这张已锁定，先解锁再标不要")
        row = db.execute(
            "INSERT INTO decision (photo_id, action, at) VALUES (?, ?, ?)"
            " RETURNING id, photo_id, action, at, undone_at",
            (photo_id, action, _now()),
        ).fetchone()
    if row is None:
        msg = "写入 decision 失败"
        raise RuntimeError(msg)
    return _decision_from_row(row)


def record_batch(
    db_path: Path,
    photo_ids: Sequence[int] | None = None,
    *,
    group_id: int | None = None,
    action: str = DROP,
) -> BatchReport:
    """一次写入有身份：要么整批落库，要么什么都不写（同一写事务）。

    ``photo_ids`` 与 ``group_id`` 二选一：簇的成员由**服务端**从 ``group_member`` 取，
    客户端不该自己算"这一簇现在有哪几张"。
    """
    if action not in ACTIONS:
        msg = f"未知动作 {action!r}，只能是 {ACTIONS}"
        raise ValueError(msg)
    if (photo_ids is None) == (group_id is None):
        msg = "要么给 photo_ids，要么给 group_id，二选一"
        raise ValueError(msg)

    with store.connect(db_path.resolve()) as db:
        db.execute("BEGIN IMMEDIATE")
        targets = _batch_targets(db, photo_ids, group_id)
        locked = 0
        already = 0
        pending: list[int] = []
        for photo_id in targets:
            if "lock" in store.photo_marks(db, photo_id):
                locked += 1
                continue
            if _has_active_drop(db, photo_id):
                already += 1
                continue
            pending.append(photo_id)
        row = db.execute(
            "INSERT INTO mark_batch"
            " (at, action, requested, applied, skipped_locked, skipped_already)"
            " VALUES (?, ?, ?, ?, ?, ?) RETURNING id",
            (_now(), action, len(targets), len(pending), locked, already),
        ).fetchone()
        if row is None:
            msg = "写入 mark_batch 失败"
            raise RuntimeError(msg)
        batch_id = int(row[0])
        now = _now()
        for photo_id in pending:
            written = db.execute(
                "INSERT INTO decision (photo_id, action, at) VALUES (?, ?, ?) RETURNING id",
                (photo_id, action, now),
            ).fetchone()
            if written is None:
                msg = f"写入 decision 失败：photo {photo_id}"
                raise RuntimeError(msg)
            db.execute(
                "INSERT INTO mark_batch_item (batch_id, photo_id, decision_id)"
                " VALUES (?, ?, ?)",
                (batch_id, photo_id, int(written[0])),
            )
        if group_id is not None and action == DROP:
            _mark_group_done_for_batch(db, batch_id, group_id, now)
    return BatchReport(
        id=batch_id,
        action=action,
        requested=len(targets),
        applied=len(pending),
        skipped_locked=locked,
        skipped_already=already,
    )


def batch_items(db_path: Path, batch_id: int) -> tuple[BatchItem, ...]:
    with store.connect(db_path.resolve()) as db:
        if db.execute("SELECT 1 FROM mark_batch WHERE id = ?", (batch_id,)).fetchone() is None:
            msg = f"库里没有 id={batch_id} 的批次"
            raise UnknownBatchError(msg)
        rows = db.execute(
            "SELECT photo_id, decision_id FROM mark_batch_item WHERE batch_id = ?"
            " ORDER BY photo_id",
            (batch_id,),
        ).fetchall()
    return tuple(BatchItem(photo_id=int(row[0]), decision_id=int(row[1])) for row in rows)


def undo_batch(db_path: Path, batch_id: int) -> BatchUndo:
    """只回放这一批写下的行；该批之后被改过的行原样留着，并计入 ``kept``。"""
    with store.connect(db_path.resolve()) as db:
        db.execute("BEGIN IMMEDIATE")
        if db.execute("SELECT 1 FROM mark_batch WHERE id = ?", (batch_id,)).fetchone() is None:
            msg = f"库里没有 id={batch_id} 的批次"
            raise UnknownBatchError(msg)
        rows = db.execute(
            "SELECT decision_id FROM mark_batch_item WHERE batch_id = ?", (batch_id,)
        ).fetchall()
        now = _now()
        undone = 0
        for (decision_id,) in rows:
            changed = db.execute(
                "UPDATE decision SET undone_at = ?"
                " WHERE id = ? AND undone_at IS NULL RETURNING id",
                (now, int(decision_id)),
            ).fetchone()
            if changed is None:
                continue
            undone += 1
        _undo_batch_group_review(db, batch_id, now)
    return BatchUndo(id=batch_id, undone=undone, kept=len(rows) - undone)


def _mark_group_done_for_batch(
    db: sqlite3.Connection, batch_id: int, group_id: int, now: str
) -> None:
    """整组标不要后同步记组复核 done，并登记到 mark_batch_review 以便整批撤销。"""
    anchor = store.group_anchor_in(db, group_id)
    members = store.group_members(db, group_id)
    if anchor is None or not members:
        return
    if _all_viewed(db, members):
        return
    snapshot = json.dumps(list(members))
    existing = db.execute(
        "SELECT status, member_ids FROM group_review"
        " WHERE anchor_photo_id = ? AND undone_at IS NULL",
        (anchor,),
    ).fetchone()
    if existing is not None and str(existing[0]) == "done" and str(existing[1]) == snapshot:
        return
    db.execute(
        "INSERT INTO group_review (anchor_photo_id, member_ids, status, at)"
        " VALUES (?, ?, 'done', ?)"
        " ON CONFLICT(anchor_photo_id) WHERE undone_at IS NULL"
        " DO UPDATE SET status = 'done', member_ids = excluded.member_ids, at = excluded.at",
        (anchor, snapshot, now),
    )
    db.execute(
        "INSERT INTO mark_batch_review (batch_id, anchor_photo_id) VALUES (?, ?)",
        (batch_id, anchor),
    )


def _undo_batch_group_review(db: sqlite3.Connection, batch_id: int, now: str) -> None:
    linked = db.execute(
        "SELECT anchor_photo_id FROM mark_batch_review WHERE batch_id = ?", (batch_id,)
    ).fetchone()
    if linked is None:
        return
    anchor = int(linked[0])
    row = db.execute(
        "SELECT member_ids FROM group_review"
        " WHERE anchor_photo_id = ? AND status = 'done' AND undone_at IS NULL",
        (anchor,),
    ).fetchone()
    if row is None:
        return
    members = tuple(int(pid) for pid in json.loads(str(row[0])))
    if members and _all_viewed(db, members):
        return
    db.execute(
        "UPDATE group_review SET undone_at = ?"
        " WHERE anchor_photo_id = ? AND status = 'done' AND undone_at IS NULL",
        (now, anchor),
    )


def _all_viewed(db: sqlite3.Connection, members: tuple[int, ...]) -> bool:
    placeholders = ",".join("?" for _ in members)
    viewed = db.execute(
        f"SELECT COUNT(*) FROM photo_view WHERE photo_id IN ({placeholders})", members
    ).fetchone()[0]
    return int(viewed) == len(members)


def _batch_targets(
    db: sqlite3.Connection, photo_ids: Sequence[int] | None, group_id: int | None
) -> list[int]:
    if group_id is not None:
        rows = db.execute(
            "SELECT photo_id FROM group_member WHERE group_id = ? ORDER BY photo_id",
            (group_id,),
        ).fetchall()
        if not rows:
            msg = f"库里没有 id={group_id} 的簇"
            raise UnknownGroupError(msg)
        return [int(row[0]) for row in rows]
    assert photo_ids is not None
    targets = list(dict.fromkeys(int(photo_id) for photo_id in photo_ids))
    if not targets:
        msg = "photo_ids 为空：空批量不是一次操作"
        raise UnknownBatchError(msg)
    missing = [photo_id for photo_id in targets if not store.photo_exists(db, photo_id)]
    if missing:
        msg = f"库里没有这些照片：{missing}"
        raise UnknownPhotoError(msg)
    return targets


def _has_active_drop(db: sqlite3.Connection, photo_id: int) -> bool:
    return db.execute(
        "SELECT 1 FROM decision WHERE photo_id = ? AND action = 'drop' AND undone_at IS NULL"
        " LIMIT 1",
        (photo_id,),
    ).fetchone() is not None


def undo(db_path: Path, decision_id: int) -> Decision:
    """撤销一条决策：就地在原行上打戳，不新建记录，不碰文件。

    这里刻意不去查照片还在不在盘上 —— 撤销判的是库里那条标记，
    “照片必须还在” 是文件系统的要求，而 P2 说的是标记可以单独撤销。
    """
    with store.connect(db_path.resolve()) as db:
        row = db.execute(
            "UPDATE decision SET undone_at = ? WHERE id = ? AND undone_at IS NULL"
            " RETURNING id, photo_id, action, at, undone_at",
            (_now(), decision_id),
        ).fetchone()
        if row is not None:
            return _decision_from_row(row)
        known = db.execute(
            "SELECT undone_at FROM decision WHERE id = ?", (decision_id,)
        ).fetchone()

    if known is None:
        msg = f"库里没有 id={decision_id} 的决策"
        raise UnknownDecisionError(msg)
    msg = f"决策 {decision_id} 已经被撤销过了"
    raise AlreadyUndoneError(msg)


def undo_current(db_path: Path, photo_id: int) -> Decision:
    """撤销这张照片当前生效的那条标记（审查页的"再点一次 = 取消"）。

    与 ``undo`` 的区别是入口：这里按照片找最新一条有效标记，页面只知道照片 id。
    没有生效中的标记就是错误 —— 不能让"取消"静默成功。
    """
    with store.connect(db_path.resolve()) as db:
        row = db.execute(
            "UPDATE decision SET undone_at = ?"
            " WHERE id = (SELECT id FROM decision"
            "             WHERE photo_id = ? AND undone_at IS NULL"
            "             ORDER BY id DESC LIMIT 1)"
            " RETURNING id, photo_id, action, at, undone_at",
            (_now(), photo_id),
        ).fetchone()
    if row is None:
        msg = f"照片 {photo_id} 没有生效中的标记"
        raise UnknownDecisionError(msg)
    return _decision_from_row(row)


def _decision_from_row(row: tuple[int, int, str, str, str | None]) -> Decision:
    return Decision(id=row[0], photo_id=row[1], action=row[2], at=row[3], undone_at=row[4])


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")
