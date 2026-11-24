"""M2-0：标记历史、互斥与 DISTINCT 进度，通过真实 SQLite 验证。"""
from __future__ import annotations

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

import pytest

from cull import cli, decisions, group, index, marks, store
from fixtures.make_library import LibraryManifest


@pytest.fixture
def marked_db(library: LibraryManifest, tmp_path: Path) -> tuple[Path, int]:
    path = tmp_path / "marks.sqlite"
    index.scan_folder(library.library_root, path)
    group.rebuild(path)
    photo_id = store.session_state(path).groups[0].photos[0].id
    return path, photo_id


@pytest.mark.parametrize("kind", ["star", "lock"])
def test_mark_is_idempotent_and_undo_keeps_history(
    marked_db: tuple[Path, int], kind: marks.MarkKind,
) -> None:
    path, photo_id = marked_db
    first = marks.record(path, photo_id, kind)
    assert marks.record(path, photo_id, kind) == first
    with store.connect(path) as db:
        assert db.execute("SELECT COUNT(*) FROM photo_mark").fetchone() == (1,)
    undone = marks.undo_current(path, photo_id, kind)
    assert undone.id == first.id and undone.undone_at is not None
    with pytest.raises(marks.UnknownMarkError):
        marks.undo_current(path, photo_id, kind)
    again = marks.record(path, photo_id, kind)
    assert again.id != first.id
    with store.connect(path) as db:
        assert db.execute("SELECT COUNT(*) FROM photo_mark").fetchone() == (2,)


def test_star_and_drop_coexist_and_progress_counts_photo_once(marked_db: tuple[Path, int]) -> None:
    path, photo_id = marked_db
    marks.record(path, photo_id, "star")
    decisions.record(path, photo_id, "drop")
    state = store.session_state(path)
    assert state.decided == 1 and state.groups[0].summary.decided == 1
    assert state.groups[0].photos[0].marks == ("star",)
    assert state.dropped[0].photo_id == photo_id
    decisions.undo_current(path, photo_id)
    assert store.session_state(path).decided == 1
    marks.undo_current(path, photo_id, "star")
    assert store.session_state(path).decided == 0


def test_lock_and_drop_reject_both_directions(marked_db: tuple[Path, int]) -> None:
    path, photo_id = marked_db
    marks.record(path, photo_id, "lock")
    assert store.session_state(path).decided == 1
    assert store.session_state(path).groups[0].summary.decided == 1
    with pytest.raises(decisions.LockedPhotoError):
        decisions.record(path, photo_id, "drop")
    marks.undo_current(path, photo_id, "lock")
    decisions.record(path, photo_id, "drop")
    with pytest.raises(marks.DroppedPhotoError):
        marks.record(path, photo_id, "lock")
    decisions.undo_current(path, photo_id)
    marks.record(path, photo_id, "lock")
    marks.record(path, photo_id, "star")
    assert store.session_state(path).decided == 1
    with store.connect(path) as db:
        assert store.photo_marks(db, photo_id) == ("star", "lock")
    detail = store.group_detail(path, store.session_state(path).groups[0].summary.id)
    assert detail is not None and detail.photos[0].marks == ("star", "lock")


def test_keep_is_allowed_on_a_locked_photo(marked_db: tuple[Path, int]) -> None:
    path, photo_id = marked_db
    marks.record(path, photo_id, "lock")
    decisions.record(path, photo_id, "keep")
    assert store.session_state(path).decided == 1


def test_unknown_photo_and_missing_mark(marked_db: tuple[Path, int]) -> None:
    path, _ = marked_db
    with pytest.raises(marks.UnknownPhotoError):
        marks.record(path, 99999, "star")
    with pytest.raises(marks.UnknownMarkError):
        marks.undo_current(path, 99999, "lock")


def test_concurrent_lock_and_drop_cannot_both_succeed(marked_db: tuple[Path, int]) -> None:
    path, photo_id = marked_db
    barrier = Barrier(2)

    def write(kind: str) -> str:
        barrier.wait(timeout=5)
        try:
            if kind == "lock":
                marks.record(path, photo_id, "lock")
            else:
                decisions.record(path, photo_id, "drop")
        except (marks.DroppedPhotoError, decisions.LockedPhotoError):
            return "conflict"
        return "ok"

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(write, ["lock", "drop"])) == ["conflict", "ok"]


def test_all_new_state_failures_are_registered_with_cli() -> None:
    for error in (marks.UnknownPhotoError, marks.UnknownMarkError, marks.DroppedPhotoError,
                  decisions.LockedPhotoError):
        assert cli._failure_of(error("test")) == ("state", cli.ExitCode.ERROR)


def test_session_queries_stay_bounded_as_photo_count_grows(
    marked_db: tuple[Path, int], monkeypatch: pytest.MonkeyPatch,
) -> None:
    path, _ = marked_db
    with store.connect(path) as db:
        for i in range(200):
            photo_id = db.execute(
                "INSERT INTO photo(path,size,mtime_ns,content_hash,indexed_at)"
                " VALUES (?,1,1,'hash','then') RETURNING id", (f'/extra/{i}.jpg',),
            ).fetchone()[0]
            group_id = db.execute(
                "INSERT INTO photo_group(reason) VALUES ('no-time') RETURNING id"
            ).fetchone()[0]
            db.execute('INSERT INTO group_member VALUES (?,?)', (group_id, photo_id))
            db.execute("INSERT INTO photo_mark(photo_id,kind,at) VALUES (?,'lock','then')",
                       (photo_id,))
    queries: list[str] = []
    original = store.connect

    def traced(db_path: Path) -> sqlite3.Connection:
        connection = original(db_path)
        connection.set_trace_callback(queries.append)
        return connection

    monkeypatch.setattr(store, 'connect', traced)
    state = store.session_state(path)
    assert state.decided == 200 and len(state.groups) == 208
    # 预算从 10 提到 14：M2-1 加了信号块（rate_run / 表态 / score），M2.6 加了组复核
    # （成员+时间一次读全、复核行、组数）。全部是**常数条**，与照片数无关 —— 这正是本测试守的东西。
    selects = sum(1 for query in queries if query.lstrip().upper().startswith("SELECT"))
    assert selects <= 14, f"session 的 SELECT 数随规模涨了：{selects}"


def test_database_enforces_active_unique_kind_and_keeps_undo_history(
    marked_db: tuple[Path, int],
) -> None:
    path, photo_id = marked_db
    marks.record(path, photo_id, 'star')
    with store.connect(path) as db:
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("INSERT INTO photo_mark(photo_id,kind,at) VALUES (?,'star','later')",
                       (photo_id,))
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("INSERT INTO photo_mark(photo_id,kind,at) VALUES (?,'other','later')",
                       (photo_id,))
