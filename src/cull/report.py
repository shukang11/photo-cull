"""``cull report``：把库里的**事实**读成人能看的一页。

读测量条件、分组反馈与试用轨迹；没有人工反馈时，零条反馈不代表分组正确。

三条纪律：

* **只读**：不 rebuild、不写任何业务表。唯一副作用是 ``store.connect()`` 会顺手把
  旧库迁到最新版本 —— 这是全仓共用一条 connect 路径的必然结果，别误读成 report 在写数据。
* **条件从落库的 run 行来**：`scan_run` / `group_run` 的最新一行，不现场重算。
* **轨迹只回答"时间花在哪"**：不给阈值结论（M5），也不改任何标记。
"""

from __future__ import annotations

import sqlite3
import statistics
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from cull import store

TRACE_KINDS: Final = ("focus", "mark", "filter", "diagnostic", "note", "defer")


@dataclass(frozen=True)
class Conditions:
    db_path: str
    folder: str | None
    photos: int | None
    window_s: int | None
    generated_at: str

    def as_payload(self) -> dict[str, object]:
        return {
            "db_path": self.db_path,
            "folder": self.folder,
            "photos": self.photos,
            "window_s": self.window_s,
            "generated_at": self.generated_at,
        }


@dataclass(frozen=True)
class TraceSession:
    """一次试用。``dwell_s`` 是"在一个簇里停留多久"的中位数与最大值（按簇累加）。"""

    id: str
    started_at: str | None
    ended_at: str | None
    events: int
    clusters_seen: int
    photos_focused: int
    switches: int
    dwell_median_s: float | None
    dwell_max_s: float | None
    marks: dict[str, int]
    undos: int
    defers: int
    notes: tuple[dict[str, object], ...]
    raw: tuple[dict[str, object], ...]

    def as_payload(self) -> dict[str, object]:
        return {
            "id": self.id,
            "started_at": self.started_at,
            "ended_at": self.ended_at,
            "events": self.events,
            "clusters_seen": self.clusters_seen,
            "photos_focused": self.photos_focused,
            "switches": self.switches,
            "dwell_s": {"median": self.dwell_median_s, "max": self.dwell_max_s},
            "marks": dict(self.marks),
            "undos": self.undos,
            "defers": self.defers,
            "notes": list(self.notes),
            "events_raw": list(self.raw),
        }


@dataclass(frozen=True)
class Report:
    clusters: int
    conditions: Conditions
    sessions: tuple[TraceSession, ...]
    review: dict[str, object]
    feedback: store.GroupFeedbackSummary
    companions: dict[str, int]

    def as_payload(self) -> dict[str, object]:
        mismerge = sum("mismerge" in kinds for kinds in self.feedback.resolved.values())
        return {
            "clusters": self.clusters,
            "flagged_mismerge": mismerge,
            "mismerge_rate": mismerge / self.clusters if self.clusters else None,
            "flagged_missed": sum("missed" in kinds for kinds in self.feedback.resolved.values()),
            "resolution": {
                "resolved": self.feedback.resolved_count, "stale": self.feedback.stale_count,
            },
            "conditions": self.conditions.as_payload(),
            "review": self.review,
            "companions": dict(self.companions),
            "trace": {"sessions": [session.as_payload() for session in self.sessions]},
        }

    def summary_lines(self) -> list[str]:
        counts = self.review.get("counts", {})
        assert isinstance(counts, dict)
        lines = [
            f"report: {self.clusters} 簇，{self.conditions.photos or 0} 张"
            f"（窗口 {self.conditions.window_s or '—'}s 是展示默认值，非标定）",
            f"report: 已复核 {counts.get('done', 0)}/{counts.get('total', 0)} 组"
            + (f"，稍后 {counts.get('later', 0)}" if counts.get("later") else "")
            + (f"，失效 {counts.get('stale', 0)}" if counts.get("stale") else ""),
        ]
        metrics = self.as_payload()
        lines.append(
            f"report: 错合 {metrics['flagged_mismerge']}/{self.clusters} 簇，"
            f"漏合 {metrics['flagged_missed']} 簇（只计数，没有可靠分母），"
            f"失效反馈 {self.feedback.stale_count} 条不计入"
        )
        bound = sum(self.companions.values())
        if bound:
            detail = " / ".join(f"{kind} {count}" for kind, count in self.companions.items())
            lines.append(f"report: 已绑定伴生 {bound} 个（{detail}）")
        if not self.feedback.resolved_count:
            lines.append("report: 没有可计入的分组反馈，不代表分组无误")
        if not self.sessions:
            lines.append("report: 还没有试用轨迹（在页面上过一遍照片就会写进来）")
            return lines
        for session in self.sessions:
            dwell = (
                "—" if session.dwell_median_s is None
                else f"中位 {session.dwell_median_s}s / 最长 {session.dwell_max_s}s"
            )
            marks = "/".join(f"{kind} {count}" for kind, count in session.marks.items())
            lines.append(
                f"试用 {session.id}: 事件 {session.events}，"
                f"簇 {session.clusters_seen}，照片 {session.photos_focused}，"
                f"切图 {session.switches}，停留 {dwell}；"
                f"标记 {marks or '无'}，撤销 {session.undos}，待定 {session.defers}，"
                f"备注 {len(session.notes)} 条"
            )
        for session in self.sessions:
            for note in session.notes:
                lines.append(f"  备注 {note['at']} · 簇 {note['cluster_id']}: {note['text']}")
        return lines


def build(db_path: Path) -> Report:
    database = db_path.resolve()
    with store.connect(database) as db:
        clusters = int(db.execute("SELECT COUNT(*) FROM photo_group").fetchone()[0])
        conditions = _conditions(db, database)
        rows = store.trial_events(db)
        review = store.group_reviews(db).as_payload()
        feedback = store.group_feedback_summary(db)
        companions = store.companion_counts(db)
    return Report(
        clusters=clusters,
        conditions=conditions,
        sessions=_sessions(rows),
        review=review,
        feedback=feedback,
        companions=companions,
    )


def _conditions(db: sqlite3.Connection, database: Path) -> Conditions:
    scan = db.execute(
        "SELECT folder, scanned_at, photos FROM scan_run ORDER BY id DESC LIMIT 1"
    ).fetchone()
    run = db.execute(
        "SELECT window_s, grouped_at FROM group_run ORDER BY id DESC LIMIT 1"
    ).fetchone()
    generated = (scan[1] if scan is not None else None) or (
        run[1] if run is not None else None
    ) or ""
    return Conditions(
        db_path=str(database),
        folder=None if scan is None else str(scan[0]),
        photos=None if scan is None else int(scan[2]),
        window_s=None if run is None else int(run[0]),
        generated_at=str(generated),
    )


def _sessions(rows: tuple[store.TrialEventRow, ...]) -> tuple[TraceSession, ...]:
    buckets: dict[str, list[store.TrialEventRow]] = {}
    for row in rows:
        buckets.setdefault(row.session_id, []).append(row)
    return tuple(_describe_session(session, events) for session, events in buckets.items())


def _describe_session(session: str, events: list[store.TrialEventRow]) -> TraceSession:
    ordered = sorted(events, key=lambda event: event.seq)
    focus = [event for event in ordered if event.kind == "focus"]
    starts = [event.at for event in ordered if event.kind == "session_start"]
    ends = [event.at for event in ordered if event.kind == "session_end"]
    per_cluster = _dwell_per_cluster(ordered, focus)
    marks = {"drop": 0, "star": 0, "lock": 0}
    undos = 0
    for event in ordered:
        if event.kind != "mark":
            continue
        kind = str(event.payload.get("kind", ""))
        if bool(event.payload.get("on", True)):
            marks[kind] = marks.get(kind, 0) + 1
        else:
            undos += 1
    notes: tuple[dict[str, object], ...] = tuple(
        {
            "at": event.at,
            "cluster_id": event.cluster_id,
            "photo_id": event.photo_id,
            "text": str(event.payload.get("text", "")),
        }
        for event in ordered
        if event.kind == "note"
    )
    dwell_values = list(per_cluster.values())
    return TraceSession(
        id=session,
        started_at=starts[0] if starts else None,
        ended_at=ends[-1] if ends else None,
        events=len(ordered),
        clusters_seen=len(per_cluster),
        photos_focused=len({event.photo_id for event in focus if event.photo_id is not None}),
        switches=max(len(focus) - 1, 0),
        dwell_median_s=None if not dwell_values else round(statistics.median(dwell_values), 1),
        dwell_max_s=None if not dwell_values else round(max(dwell_values), 1),
        marks=marks,
        undos=undos,
        defers=sum(1 for event in ordered if event.kind == "defer"),
        notes=notes,
        raw=tuple(event.as_payload() for event in ordered),
    )


def _dwell_per_cluster(
    ordered: list[store.TrialEventRow], focus: list[store.TrialEventRow]
) -> dict[int, float]:
    """每簇累计停留：一次 focus 一直算到下一次 focus / 最后一条事件。

    用 ``client_ms``（动作发生时刻）而不是 ``at``（服务端收到时刻）：页面是批量上报的，
    同一批的 ``at`` 会挤在同一秒，用它算停留会永远得到 0。
    """
    if not focus:
        return {}
    moments = [(event.client_ms, event.cluster_id) for event in focus]
    stop = max(event.client_ms for event in ordered)
    per_cluster: dict[int, float] = {}
    for index, (started, cluster_id) in enumerate(moments):
        if cluster_id is None:
            continue
        finished = moments[index + 1][0] if index + 1 < len(moments) else stop
        seconds = max((finished - started) / 1000.0, 0.0)
        per_cluster[cluster_id] = per_cluster.get(cluster_id, 0.0) + seconds
    return per_cluster
