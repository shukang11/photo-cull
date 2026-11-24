"""试用轨迹（M2.5）：写路由、读数命令、以及"页面默认不推指标"的回归。

三条断言值得单独说：

* `(session_id, seq)` 重复不写第二遍 —— 页面用 sendBeacon 重发时不能把轨迹写双份。
* 空库跑 `report` 是**可报告的事实**，退出码 0，不是错误。
* 轨迹与照片文件无关：整段流程结束后，照片的 size / mtime_ns 一个都没变（P2）。
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Sequence
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from cli_harness import CullRun, json_payload
from cull import group, index, report, trials
from cull.review import create_app
from fixtures.make_library import LibraryManifest

_CULL = Callable[[Sequence[str]], CullRun]
SCENE = "scene-01"


def _prepared(tmp_path: Path, library: LibraryManifest) -> tuple[Path, TestClient]:
    db = tmp_path / "cull.sqlite"
    index.scan_folder(library.library_root / SCENE, db)
    group.rebuild(db)
    return db, TestClient(create_app(db, tmp_path / "thumbs"))


def _events(db: Path, session: str) -> list[tuple[object, ...]]:
    with sqlite3.connect(db) as connection:
        return connection.execute(
            "SELECT seq, kind, cluster_id, photo_id, payload FROM trial_event"
            " WHERE session_id = ? ORDER BY seq", (session,)
        ).fetchall()


# ------------------------------------------------------------------ 写路径


def test_a_batch_is_appended_once(tmp_path: Path, library: LibraryManifest) -> None:
    db, _ = _prepared(tmp_path, library)
    events = [
        trials.TrialEvent(seq=1, kind="session_start"),
        trials.TrialEvent(seq=2, kind="focus", cluster_id=1, photo_id=1),
        trials.TrialEvent(seq=3, kind="note", cluster_id=1, photo_id=1,
                          payload={"text": "这张脸看不清"}),
    ]

    appended = trials.record_events(db, "s-1", events)

    assert (appended.received, appended.appended) == (3, 3)
    rows = _events(db, "s-1")
    assert [row[1] for row in rows] == ["session_start", "focus", "note"]
    assert json.loads(rows[2][4]) == {"text": "这张脸看不清"}


def test_the_same_seq_twice_is_written_once(
    tmp_path: Path, library: LibraryManifest
) -> None:
    db, _ = _prepared(tmp_path, library)
    events = [trials.TrialEvent(seq=1, kind="focus", cluster_id=2, photo_id=3)]

    trials.record_events(db, "s-1", events)
    again = trials.record_events(db, "s-1", events)

    assert again.appended == 0, "重发同一批（sendBeacon 重试）不能写第二遍"
    assert len(_events(db, "s-1")) == 1


def test_an_unknown_kind_or_an_empty_batch_is_refused(
    tmp_path: Path, library: LibraryManifest
) -> None:
    db, _ = _prepared(tmp_path, library)

    with pytest.raises(trials.BatchTooLargeError):
        trials.record_events(db, "s-1", [])
    with pytest.raises(trials.UnknownKindError):
        trials.record_events(db, "s-1", [trials.TrialEvent(seq=1, kind="scroll")])


def test_a_batch_over_the_cap_is_refused(tmp_path: Path, library: LibraryManifest) -> None:
    db, _ = _prepared(tmp_path, library)
    events = [
        trials.TrialEvent(seq=index, kind="focus") for index in range(trials.MAX_BATCH + 1)
    ]

    with pytest.raises(trials.BatchTooLargeError):
        trials.record_events(db, "s-1", events)


# ------------------------------------------------------------------ HTTP


def test_events_route_appends_and_is_idempotent(
    tmp_path: Path, library: LibraryManifest
) -> None:
    db, client = _prepared(tmp_path, library)
    body = {
        "events": [
            {"seq": 1, "kind": "session_start"},
            {"seq": 2, "kind": "focus", "cluster_id": 1, "photo_id": 1},
            {"seq": 3, "kind": "defer", "cluster_id": 1, "photo_id": 1},
        ]
    }

    first = client.post("/api/trials/s-abc12345/events", json=body)
    again = client.post("/api/trials/s-abc12345/events", json=body)

    assert first.status_code == 200
    assert first.json()["append"] == {"session_id": "s-abc12345", "received": 3, "appended": 3}
    assert again.json()["append"]["appended"] == 0
    assert len(_events(db, "s-abc12345")) == 3


@pytest.mark.parametrize(
    "path,body",
    [
        ("/api/trials/short/events", {"events": [{"seq": 1, "kind": "focus"}]}),
        ("/api/trials/s-abc12345/events", {"events": []}),
        ("/api/trials/s-abc12345/events", {"events": [{"seq": 1, "kind": "scroll"}]}),
        ("/api/trials/s-abc12345/events", {"events": [{"kind": "focus"}]}),
        ("/api/trials/s-abc12345/events", {"not_events": []}),
        ("/api/trials/s-abc12345/events",
         {"events": [{"seq": 1, "kind": "focus", "cluster_id": "x"}]}),
    ],
)
def test_events_route_validation(
    tmp_path: Path, library: LibraryManifest, path: str, body: dict[str, object]
) -> None:
    _, client = _prepared(tmp_path, library)

    assert client.post(path, json=body).status_code == 422


def test_tracing_never_touches_the_photo_files(
    tmp_path: Path, library: LibraryManifest
) -> None:
    _, client = _prepared(tmp_path, library)
    files = sorted((library.library_root / SCENE).iterdir())
    before = [(path.stat().st_size, path.stat().st_mtime_ns) for path in files]

    client.post(
        "/api/trials/s-abc12345/events",
        json={"events": [
            {"seq": 1, "kind": "session_start"},
            {"seq": 2, "kind": "focus", "cluster_id": 1, "photo_id": 1},
            {"seq": 3, "kind": "note", "cluster_id": 1, "photo_id": 1,
             "payload": {"text": "对比太慢"}},
            {"seq": 4, "kind": "session_end"},
        ]},
    )

    assert [(path.stat().st_size, path.stat().st_mtime_ns) for path in files] == before


# ------------------------------------------------------------------ 读数


def test_report_on_an_empty_database_is_a_fact_not_an_error(
    cull: _CULL, tmp_path: Path
) -> None:
    db = tmp_path / "empty.sqlite"

    run = cull(["report", "--db", str(db), "--format", "json"])
    payload = json_payload(run)

    assert run.exit_code == 0, "没分组、没轨迹都是可报告的事实"
    assert payload["command"] == "report"
    assert payload["data"]["clusters"] == 0
    assert payload["data"]["trace"]["sessions"] == []
    assert payload["data"]["conditions"]["window_s"] is None


def test_report_describes_the_trial_trace(
    tmp_path: Path, library: LibraryManifest, cull: _CULL
) -> None:
    db, _ = _prepared(tmp_path, library)
    trials.record_events(db, "s-trial01", [
        trials.TrialEvent(seq=1, kind="session_start"),
        trials.TrialEvent(seq=2, kind="focus", cluster_id=4, photo_id=7),
        trials.TrialEvent(seq=3, kind="mark", cluster_id=4, photo_id=7,
                          payload={"kind": "drop", "on": True}),
        trials.TrialEvent(seq=4, kind="mark", cluster_id=4, photo_id=7,
                          payload={"kind": "drop", "on": False}),
        trials.TrialEvent(seq=5, kind="focus", cluster_id=4, photo_id=8),
        trials.TrialEvent(seq=6, kind="defer", cluster_id=4, photo_id=8),
        trials.TrialEvent(seq=7, kind="note", cluster_id=4, photo_id=8,
                          payload={"text": "这两张分不出"}),
        trials.TrialEvent(seq=8, kind="session_end"),
    ])

    payload = json_payload(cull(["report", "--db", str(db), "--format", "json"]))
    session = payload["data"]["trace"]["sessions"][0]

    assert payload["data"]["clusters"] == 1
    assert payload["data"]["conditions"]["photos"] == 5
    assert payload["data"]["conditions"]["window_s"] == 10
    assert session["id"] == "s-trial01"
    assert session["events"] == 8
    assert session["clusters_seen"] == 1
    assert session["photos_focused"] == 2
    assert session["switches"] == 1
    assert session["marks"]["drop"] == 1 and session["undos"] == 1
    assert session["defers"] == 1
    assert [note["text"] for note in session["notes"]] == ["这两张分不出"]
    assert session["dwell_s"]["max"] is not None
    assert len(session["events_raw"]) == 8


def test_dwell_comes_from_the_client_clock_not_the_receive_time(
    tmp_path: Path, library: LibraryManifest
) -> None:
    db, _ = _prepared(tmp_path, library)
    # 同一批上报（at 全在同一秒），但动作之间隔了 40 秒。
    trials.record_events(db, "s-trial01", [
        trials.TrialEvent(seq=1, kind="session_start", client_ms=1_000_000),
        trials.TrialEvent(seq=2, kind="focus", cluster_id=4, photo_id=7, client_ms=1_000_000),
        trials.TrialEvent(seq=3, kind="focus", cluster_id=5, photo_id=9, client_ms=1_040_000),
        trials.TrialEvent(seq=4, kind="session_end", client_ms=1_052_000),
    ])

    session = report.build(db).sessions[0]

    assert session.dwell_max_s == 40.0, "两个簇：40s 与 12s"
    assert session.dwell_median_s == 26.0


def test_report_text_mode_lists_the_notes(
    tmp_path: Path, library: LibraryManifest, cull: _CULL
) -> None:
    db, _ = _prepared(tmp_path, library)
    trials.record_events(db, "s-trial01", [
        trials.TrialEvent(seq=1, kind="session_start"),
        trials.TrialEvent(seq=2, kind="note", cluster_id=1, photo_id=1,
                          payload={"text": "看不清眼睛"}),
    ])

    run = cull(["report", "--db", str(db)])

    assert run.exit_code == 0
    assert run.stdout.startswith("report:")
    assert "看不清眼睛" in run.stdout
    assert "展示默认值" in run.stdout


def test_report_is_read_only(tmp_path: Path, library: LibraryManifest) -> None:
    db, _ = _prepared(tmp_path, library)
    before = _snapshot(db)

    build = report.build(db)

    assert build.clusters == 1
    assert _snapshot(db) == before


def _snapshot(db: Path) -> dict[str, int]:
    with sqlite3.connect(db) as connection:
        return {
            table: connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            for table in ("photo", "photo_group", "group_member", "decision", "trial_event")
        }
