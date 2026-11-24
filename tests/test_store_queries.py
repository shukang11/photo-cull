"""store 的页面读接口（模块契约第四节）：web 只能调这些函数，不许自己写 SQL。"""

from __future__ import annotations

from pathlib import Path

from cull import decisions, group, index, store
from fixtures.make_library import LibraryManifest


def _prepared(db: Path, folder: Path) -> None:
    index.scan_folder(folder, db)
    group.rebuild(db)


def test_session_state_describes_groups_progress_and_scan(
    library: LibraryManifest, tmp_path: Path
) -> None:
    db = tmp_path / "cull.sqlite"
    _prepared(db, library.library_root)

    state = store.session_state(db)

    assert state.total == 23
    assert state.decided == 0
    assert (state.window_s, state.max_span_s) == (10, 60)
    assert len(state.groups) == 8
    assert sum(len(group.photos) for group in state.groups) == state.total
    assert state.scan is not None
    assert state.scan.folder == str(library.library_root.resolve())
    assert state.scan.as_payload()["excluded"] == {
        "videos": 0,
        "png": 0,
        "raw": 0,
        "sidecars": 0,
    }
    assert sum(group.summary.size for group in state.groups) == state.total


def test_untimed_cluster_sorts_last_and_has_no_start(
    library: LibraryManifest, tmp_path: Path
) -> None:
    db = tmp_path / "cull.sqlite"
    _prepared(db, library.library_root)

    state = store.session_state(db)

    assert [group.summary.started_at for group in state.groups][-1] is None
    assert state.groups[-1].summary.reason == "no-time"


def test_group_detail_members_are_in_time_order_with_span_and_gap(
    library: LibraryManifest, tmp_path: Path
) -> None:
    db = tmp_path / "cull.sqlite"
    _prepared(db, library.library_root / "scene-01")
    group_id = store.session_state(db).groups[0].summary.id

    detail = store.group_detail(db, group_id)

    assert detail is not None
    assert detail.summary.reason == "time-window"
    assert detail.summary.size == 5
    assert detail.summary.span_s == 1.2
    assert detail.summary.max_gap_s == 0.3
    assert detail.summary.device_key == "Cull|Cull Synthetic X1|"
    assert detail.summary.offset is None
    assert [photo.subsec for photo in detail.photos] == ["00", "30", "60", "90", "20"]


def test_decision_status_is_visible_and_undoable(
    library: LibraryManifest, tmp_path: Path
) -> None:
    db = tmp_path / "cull.sqlite"
    _prepared(db, library.library_root / "scene-01")
    state = store.session_state(db)
    photo_id = state.groups[0].photos[0].id

    decision = decisions.record(db, photo_id, decisions.DROP)

    state = store.session_state(db)
    detail = store.group_detail(db, state.groups[0].summary.id)
    assert state.decided == 1
    assert state.groups[0].summary.decided == 1
    assert [(photo.photo_id, photo.action) for photo in state.dropped] == [(photo_id, "drop")]
    assert detail is not None
    assert detail.photos[0].decision == "drop"
    assert detail.photos[0].decision_id == decision.id

    decisions.undo(db, decision.id)

    state = store.session_state(db)
    assert state.decided == 0
    assert state.dropped == ()


def test_latest_active_decision_wins(library: LibraryManifest, tmp_path: Path) -> None:
    db = tmp_path / "cull.sqlite"
    _prepared(db, library.library_root / "scene-01")
    photo_id = store.session_state(db).groups[0].photos[0].id

    decisions.record(db, photo_id, decisions.KEEP)
    latest = decisions.record(db, photo_id, decisions.DROP)

    detail = store.group_detail(db, store.session_state(db).groups[0].summary.id)
    assert detail is not None
    assert detail.photos[0].decision_id == latest.id
    assert [photo.action for photo in store.session_state(db).dropped] == ["drop"]


def test_unknown_group_and_photo_are_none(tmp_path: Path) -> None:
    db = tmp_path / "cull.sqlite"

    assert store.group_detail(db, 999) is None
    assert store.photo_path(db, 999) is None


def test_photo_path_round_trips(library: LibraryManifest, tmp_path: Path) -> None:
    db = tmp_path / "cull.sqlite"
    _prepared(db, library.library_root / "scene-01")
    detail = store.group_detail(db, store.session_state(db).groups[0].summary.id)
    assert detail is not None
    photo = detail.photos[0]

    assert store.photo_path(db, photo.id) == Path(photo.path)


def test_scan_and_group_run_are_null_before_they_happen(tmp_path: Path) -> None:
    state = store.session_state(tmp_path / "empty.sqlite")

    assert state.scan is None
    assert (state.window_s, state.max_span_s) == (None, None)
    assert state.groups == ()
    assert state.total == 0


def test_session_carries_every_cluster_member_in_time_order(
    library: LibraryManifest, tmp_path: Path
) -> None:
    """时间线页一次拿全成员，才能上下并排看；顺序必须已经按时间排好。"""
    db = tmp_path / "cull.sqlite"
    _prepared(db, library.library_root)

    state = store.session_state(db)
    burst = next(
        group
        for group in state.groups
        if any("scene-01" in photo.path for photo in group.photos)
    )

    assert [photo.subsec for photo in burst.photos] == ["00", "30", "60", "90", "20"]
    payload = burst.as_payload()
    assert payload["id"] == burst.summary.id
    assert payload["size"] == len(payload["photos"]) == 5
