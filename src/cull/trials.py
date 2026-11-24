"""试用轨迹（M2.5）：写路径与读数。

为什么轨迹要落库而不是只打控制台：作者要"记录操作轨迹，好在说感受时对上号"，
而控制台在页面刷新后就没了。落库也让它能被 ``cull report`` 读出来、被测试断言。

边界：**只写本地 SQLite**。它不碰照片（P2），不发网络请求（P3），
也不参与任何阈值判断（M5）—— 轨迹只回答"时间花在哪"。
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Final, Literal

from cull import store

EventKind = Literal[
    "session_start",
    "session_end",
    "focus",
    "mark",
    "filter",
    "diagnostic",
    "note",
    "defer",
]

EVENT_KINDS: Final = (
    "session_start",
    "session_end",
    "focus",
    "mark",
    "filter",
    "diagnostic",
    "note",
    "defer",
)
MAX_BATCH: Final = 500


class UnknownKindError(ValueError):
    """kind 不在白名单里 —— 轨迹表只认页面写得出的那几种动作。"""


class BatchTooLargeError(ValueError):
    """一次塞太多事件：宁可让页面分批发，也不要一张表被一次请求撑爆。"""


@dataclass(frozen=True)
class TrialEvent:
    seq: int
    kind: str
    cluster_id: int | None = None
    photo_id: int | None = None
    payload: dict[str, object] = field(default_factory=dict)
    client_ms: int | None = None


@dataclass(frozen=True)
class TrialAppend:
    session_id: str
    received: int
    appended: int

    def as_payload(self) -> dict[str, object]:
        return {
            "session_id": self.session_id,
            "received": self.received,
            "appended": self.appended,
        }


def record_events(db_path: Path, session_id: str, events: Sequence[TrialEvent]) -> TrialAppend:
    """批量追加。``(session_id, seq)`` 唯一，所以页面重发同一批不会写两遍。"""
    if not events:
        msg = "batch 为空：没有事件就没有可记的东西"
        raise BatchTooLargeError(msg)
    if len(events) > MAX_BATCH:
        msg = f"一次最多 {MAX_BATCH} 条事件，收到 {len(events)}"
        raise BatchTooLargeError(msg)
    for event in events:
        if event.kind not in EVENT_KINDS:
            msg = f"未知事件 {event.kind!r}，只能是 {EVENT_KINDS}"
            raise UnknownKindError(msg)

    now = _now()
    fallback_ms = _epoch_ms()
    with store.connect(db_path.resolve()) as db:
        before = db.total_changes
        for event in events:
            db.execute(
                "INSERT INTO trial_event"
                " (session_id, seq, at, client_ms, kind, cluster_id, photo_id, payload)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?)"
                " ON CONFLICT(session_id, seq) DO NOTHING",
                (
                    session_id,
                    event.seq,
                    now,
                    fallback_ms if event.client_ms is None else event.client_ms,
                    event.kind,
                    event.cluster_id,
                    event.photo_id,
                    json.dumps(event.payload, ensure_ascii=False, sort_keys=True),
                ),
            )
        appended = db.total_changes - before
    return TrialAppend(session_id=session_id, received=len(events), appended=appended)


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _epoch_ms() -> int:
    return int(datetime.now(UTC).timestamp() * 1000)
