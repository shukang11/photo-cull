"""schema 迁移（模块契约第五节）：旧库升级后新列存在、旧数据还在、重复连接幂等。"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from cull import store

# M0 的库没有 ``PRAGMA user_version``，只有三张表。造一个逐字照抄的旧库，
# 才能证明迁移认的是"盘上已有的形状"，不是"我们自己刚建的新库"。
_M0_DDL = """
CREATE TABLE photo (
    id           INTEGER PRIMARY KEY,
    path         TEXT    NOT NULL UNIQUE,
    size         INTEGER NOT NULL,
    mtime_ns     INTEGER NOT NULL,
    content_hash TEXT    NOT NULL,
    indexed_at   TEXT    NOT NULL
);
CREATE TABLE scan_skip (
    path          TEXT    PRIMARY KEY,
    reason        TEXT    NOT NULL,
    detail        TEXT,
    first_seen_at TEXT    NOT NULL,
    last_seen_at  TEXT    NOT NULL,
    times_seen    INTEGER NOT NULL
);
CREATE TABLE decision (
    id        INTEGER PRIMARY KEY,
    photo_id  INTEGER NOT NULL REFERENCES photo(id),
    action    TEXT    NOT NULL CHECK (action IN ('keep', 'drop')),
    at        TEXT    NOT NULL,
    undone_at TEXT
);
"""

_NEW_PHOTO_COLUMNS = {
    "width",
    "height",
    "device_key",
    "taken_local",
    "taken_offset",
    "taken_at_utc",
    "subsec",
    "subsec_known",
    "metadata_extracted",
}


def _make_v1_db(path: Path) -> None:
    with sqlite3.connect(path) as db:
        db.executescript(_M0_DDL)
        db.execute(
            "INSERT INTO photo (id, path, size, mtime_ns, content_hash, indexed_at)"
            " VALUES (7, '/photos/old.jpg', 1234, 99, 'abc', '2026-11-16T00:00:00+00:00')"
        )
        db.execute(
            "INSERT INTO decision (photo_id, action, at)"
            " VALUES (7, 'drop', '2026-11-16T00:00:00+00:00')"
        )


def test_v1_database_is_upgraded_in_place(tmp_path: Path) -> None:
    db_path = tmp_path / "m0.sqlite"
    _make_v1_db(db_path)

    with store.connect(db_path) as db:
        columns = {row[1] for row in db.execute("PRAGMA table_info(photo)")}
        row = db.execute(
            "SELECT id, path, content_hash, metadata_extracted FROM photo WHERE id = 7"
        ).fetchone()
        decision = db.execute("SELECT action FROM decision WHERE photo_id = 7").fetchone()
        version = db.execute("PRAGMA user_version").fetchone()[0]

    assert columns >= _NEW_PHOTO_COLUMNS
    assert "missing_at" in columns
    assert row == (7, "/photos/old.jpg", "abc", 0), "旧行必须还在，且未提取元数据"
    assert decision == ("drop",)
    assert version == 20


def test_reconnecting_does_not_reapply_migrations(tmp_path: Path) -> None:
    db_path = tmp_path / "m0.sqlite"
    _make_v1_db(db_path)
    store.connect(db_path).close()

    store.connect(db_path).close()  # 再跑一次：重复 ALTER 会炸，说明版本号没生效


def test_fresh_database_lands_on_the_latest_version(tmp_path: Path) -> None:
    with store.connect(tmp_path / "new.sqlite") as db:
        version = db.execute("PRAGMA user_version").fetchone()[0]
        tables = {
            row[0]
            for row in db.execute("SELECT name FROM sqlite_master WHERE type IN ('table','view')")
        }

    assert version == 20
    assert {
        "photo_view",
        "photo",
        "scan_skip",
        "decision",
        "photo_group",
        "group_member",
        "scan_run",
        "group_run",
        "companion",
        "quarantine_companion",
        "video_frame_embedding",
        "photo_place",
        "video_trim",
        "photo_caption",
        "photo_caption_fts",
        "person_cluster",
        "face_detection",
        "photo_object",
    } <= tables


# 字面 v3 快照，不引用被测模块的迁移 SQL。
_V3_DDL = _M0_DDL + """
ALTER TABLE photo ADD COLUMN width INTEGER;
ALTER TABLE photo ADD COLUMN height INTEGER;
ALTER TABLE photo ADD COLUMN device_key TEXT;
ALTER TABLE photo ADD COLUMN taken_local TEXT;
ALTER TABLE photo ADD COLUMN taken_offset TEXT;
ALTER TABLE photo ADD COLUMN taken_at_utc TEXT;
ALTER TABLE photo ADD COLUMN subsec TEXT;
ALTER TABLE photo ADD COLUMN subsec_known INTEGER NOT NULL DEFAULT 0;
ALTER TABLE photo ADD COLUMN metadata_extracted INTEGER NOT NULL DEFAULT 0;
CREATE TABLE photo_group (
    id INTEGER PRIMARY KEY, reason TEXT NOT NULL CHECK (reason IN ('time-window','no-time'))
);
CREATE TABLE group_member (
    group_id INTEGER NOT NULL REFERENCES photo_group(id) ON DELETE CASCADE,
    photo_id INTEGER NOT NULL UNIQUE REFERENCES photo(id), PRIMARY KEY (group_id, photo_id)
);
CREATE TABLE scan_run (
    id INTEGER PRIMARY KEY, folder TEXT NOT NULL, scanned_at TEXT NOT NULL,
    photos INTEGER NOT NULL, hashed INTEGER NOT NULL, unchanged INTEGER NOT NULL,
    skipped INTEGER NOT NULL, videos INTEGER NOT NULL, png INTEGER NOT NULL,
    raw INTEGER NOT NULL, sidecars INTEGER NOT NULL
);
CREATE TABLE group_run (
    id INTEGER PRIMARY KEY, grouped_at TEXT NOT NULL, window_s INTEGER NOT NULL,
    max_span_s INTEGER NOT NULL, clusters INTEGER NOT NULL,
    photos INTEGER NOT NULL, no_time INTEGER NOT NULL
);
PRAGMA user_version = 3;
"""


def test_literal_v3_upgrades_marks_and_preserves_data(tmp_path: Path) -> None:
    path = tmp_path / 'v3.sqlite'
    with sqlite3.connect(path) as db:
        db.executescript(_V3_DDL)
        db.execute("INSERT INTO photo VALUES (7,'old.jpg',12,99,'abc','then',"
                   "1024,768,NULL,NULL,NULL,NULL,NULL,0,1)")
        db.execute("INSERT INTO decision VALUES (1,7,'drop','then',NULL)")
        db.execute("INSERT INTO photo_group VALUES (1,'no-time')")
        db.execute("INSERT INTO group_member VALUES (1,7)")
        db.execute("INSERT INTO group_run VALUES (1,'then',10,60,1,1,1)")
    with store.connect(path) as db:
        assert db.execute('PRAGMA user_version').fetchone() == (20,)
        assert [r[1] for r in db.execute('PRAGMA table_info(photo_mark)')] == [
            'id', 'photo_id', 'kind', 'at', 'undone_at',
        ]
        indexes = db.execute('PRAGMA index_list(photo_mark)').fetchall()
        assert any(r[1] == 'ux_photo_mark_active' and r[2] == 1 and r[4] == 1
                   for r in indexes)
        assert db.execute('SELECT path, content_hash FROM photo').fetchone() == ('old.jpg', 'abc')
        assert db.execute('SELECT action FROM decision').fetchone() == ('drop',)
        assert db.execute('SELECT * FROM group_member').fetchall() == [(1, 7)]
        assert db.execute('SELECT window_s FROM group_run').fetchone() == (10,)
    store.connect(path).close()


# 字面 v4 快照（M2-0 落库后的形状），同样不引用被测模块的迁移 SQL。
_V4_DDL = _V3_DDL.replace("PRAGMA user_version = 3;", "") + """
CREATE TABLE photo_mark (
    id INTEGER PRIMARY KEY,
    photo_id INTEGER NOT NULL REFERENCES photo(id),
    kind TEXT NOT NULL CHECK (kind IN ('star', 'lock')),
    at TEXT NOT NULL,
    undone_at TEXT
);
CREATE UNIQUE INDEX ux_photo_mark_active
    ON photo_mark(photo_id, kind) WHERE undone_at IS NULL;
PRAGMA user_version = 4;
"""


def test_literal_v4_upgrades_score_tables_and_preserves_data(tmp_path: Path) -> None:
    path = tmp_path / 'v4.sqlite'
    with sqlite3.connect(path) as db:
        db.executescript(_V4_DDL)
        db.execute("INSERT INTO photo VALUES (7,'old.jpg',12,99,'abc','then',"
                   "1024,768,NULL,NULL,NULL,NULL,NULL,0,1)")
        db.execute("INSERT INTO decision VALUES (1,7,'drop','then',NULL)")
        db.execute("INSERT INTO photo_mark VALUES (1,7,'star','then',NULL)")
        db.execute("INSERT INTO photo_group VALUES (1,'no-time')")
        db.execute("INSERT INTO group_member VALUES (1,7)")
        db.execute("INSERT INTO group_run VALUES (1,'then',10,60,1,1,1)")
    with store.connect(path) as db:
        assert db.execute('PRAGMA user_version').fetchone() == (20,)
        tables = {
            row[0]
            for row in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
        assert {'rate_run', 'score', 'photo_hash', 'signal_verdict'} <= tables
        assert [r[1] for r in db.execute('PRAGMA table_info(score)')] == [
            'photo_id', 'signal', 'value', 'algo', 'computed_at',
        ]
        indexes = db.execute('PRAGMA index_list(signal_verdict)').fetchall()
        assert any(r[1] == 'ux_signal_verdict_active' and r[2] == 1 and r[4] == 1
                   for r in indexes), '部分唯一索引（WHERE undone_at IS NULL）必须建出来'
        assert db.execute('SELECT path, content_hash FROM photo').fetchone() == ('old.jpg', 'abc')
        assert db.execute('SELECT action FROM decision').fetchone() == ('drop',)
        assert db.execute('SELECT kind FROM photo_mark').fetchone() == ('star',)
        assert db.execute('SELECT window_s FROM group_run').fetchone() == (10,)
    store.connect(path).close()


# 字面 v5 快照（M2-1 落库后的形状）。
_V5_DDL = _V4_DDL.replace("PRAGMA user_version = 4;", "") + """
CREATE TABLE rate_run (
    id INTEGER PRIMARY KEY, scored_at TEXT NOT NULL, algo TEXT NOT NULL, cutoffs TEXT NOT NULL,
    photos INTEGER NOT NULL, computed INTEGER NOT NULL, reused INTEGER NOT NULL,
    unreadable INTEGER NOT NULL
);
CREATE TABLE score (
    photo_id INTEGER NOT NULL REFERENCES photo(id),
    signal TEXT NOT NULL CHECK (signal IN ('sharpness','highlight_clip','shadow_clip')),
    value REAL NOT NULL, algo TEXT NOT NULL, computed_at TEXT NOT NULL,
    PRIMARY KEY (photo_id, signal)
);
CREATE TABLE photo_hash (
    photo_id INTEGER PRIMARY KEY REFERENCES photo(id), phash BLOB NOT NULL,
    algo TEXT NOT NULL, computed_at TEXT NOT NULL
);
CREATE TABLE signal_verdict (
    id INTEGER PRIMARY KEY, photo_id INTEGER NOT NULL REFERENCES photo(id),
    signal TEXT NOT NULL CHECK (signal IN ('sharpness','highlight_clip','shadow_clip')),
    verdict TEXT NOT NULL CHECK (verdict IN ('agree','disagree')),
    value_at REAL NOT NULL, algo_at TEXT NOT NULL, at TEXT NOT NULL, undone_at TEXT
);
CREATE UNIQUE INDEX ux_signal_verdict_active
    ON signal_verdict(photo_id, signal) WHERE undone_at IS NULL;
PRAGMA user_version = 5;
"""


def test_literal_v5_upgrades_trial_events_and_preserves_data(tmp_path: Path) -> None:
    path = tmp_path / 'v5.sqlite'
    with sqlite3.connect(path) as db:
        db.executescript(_V5_DDL)
        db.execute("INSERT INTO photo VALUES (7,'old.jpg',12,99,'abc','then',"
                   "1024,768,NULL,NULL,NULL,NULL,NULL,0,1)")
        db.execute("INSERT INTO decision VALUES (1,7,'drop','then',NULL)")
        db.execute("INSERT INTO score VALUES (7,'sharpness',12.5,'lapvar1024/1','then')")
        db.execute("INSERT INTO rate_run VALUES (1,'then','sig','{}',1,1,0,0)")
    with store.connect(path) as db:
        assert db.execute('PRAGMA user_version').fetchone() == (20,)
        assert [r[1] for r in db.execute('PRAGMA table_info(trial_event)')] == [
            'id', 'session_id', 'seq', 'at', 'client_ms', 'kind',
            'cluster_id', 'photo_id', 'payload',
        ]
        indexes = db.execute('PRAGMA index_list(trial_event)').fetchall()
        assert any(r[1] == 'ux_trial_event_seq' and r[2] == 1 for r in indexes)
        assert db.execute('SELECT path FROM photo').fetchone() == ('old.jpg',)
        assert db.execute('SELECT action FROM decision').fetchone() == ('drop',)
        assert db.execute('SELECT value FROM score').fetchone() == (12.5,)
    store.connect(path).close()


# 字面 v6 快照（M2.5 落库后的形状）。
_V6_DDL = _V5_DDL.replace("PRAGMA user_version = 5;", "") + """
CREATE TABLE trial_event (
    id INTEGER PRIMARY KEY, session_id TEXT NOT NULL, seq INTEGER NOT NULL,
    at TEXT NOT NULL, client_ms INTEGER NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('session_start','session_end','focus','mark',
                                       'filter','diagnostic','note','defer')),
    cluster_id INTEGER, photo_id INTEGER, payload TEXT NOT NULL DEFAULT '{}'
);
CREATE UNIQUE INDEX ux_trial_event_seq ON trial_event(session_id, seq);
PRAGMA user_version = 6;
"""


def test_literal_v6_upgrades_batches_and_preserves_data(tmp_path: Path) -> None:
    path = tmp_path / 'v6.sqlite'
    with sqlite3.connect(path) as db:
        db.executescript(_V6_DDL)
        db.execute("INSERT INTO photo VALUES (7,'old.jpg',12,99,'abc','then',"
                   "1024,768,NULL,NULL,NULL,NULL,NULL,0,1)")
        db.execute("INSERT INTO decision VALUES (1,7,'drop','then',NULL)")
        db.execute("INSERT INTO trial_event (session_id, seq, at, client_ms, kind)"
                   " VALUES ('s-1', 1, 'then', 5, 'focus')")
    with store.connect(path) as db:
        assert db.execute('PRAGMA user_version').fetchone() == (20,)
        assert [r[1] for r in db.execute('PRAGMA table_info(mark_batch)')] == [
            'id', 'at', 'action', 'requested', 'applied', 'skipped_locked', 'skipped_already',
        ]
        assert [r[1] for r in db.execute('PRAGMA table_info(mark_batch_item)')] == [
            'batch_id', 'photo_id', 'decision_id',
        ]
        assert db.execute('SELECT path FROM photo').fetchone() == ('old.jpg',)
        assert db.execute('SELECT action FROM decision').fetchone() == ('drop',)
        assert db.execute('SELECT kind FROM trial_event').fetchone() == ('focus',)
    store.connect(path).close()


_V10_DDL = _V6_DDL.replace("PRAGMA user_version = 6;", "") + """
CREATE TABLE mark_batch (
    id INTEGER PRIMARY KEY, at TEXT NOT NULL, action TEXT NOT NULL CHECK (action IN ('drop')),
    requested INTEGER NOT NULL, applied INTEGER NOT NULL,
    skipped_locked INTEGER NOT NULL, skipped_already INTEGER NOT NULL
);
CREATE TABLE mark_batch_item (
    batch_id INTEGER NOT NULL REFERENCES mark_batch(id),
    photo_id INTEGER NOT NULL REFERENCES photo(id),
    decision_id INTEGER NOT NULL REFERENCES decision(id),
    PRIMARY KEY (batch_id, photo_id)
);
CREATE TABLE group_review (
    id INTEGER PRIMARY KEY,
    anchor_photo_id INTEGER NOT NULL REFERENCES photo(id),
    member_ids TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('done', 'later')),
    at TEXT NOT NULL,
    undone_at TEXT
);
CREATE UNIQUE INDEX ux_group_review_active
    ON group_review(anchor_photo_id) WHERE undone_at IS NULL;
CREATE TABLE photo_view (
    photo_id INTEGER PRIMARY KEY REFERENCES photo(id)
);
CREATE TABLE group_feedback (
    id INTEGER PRIMARY KEY,
    photo_id INTEGER NOT NULL REFERENCES photo(id),
    kind TEXT NOT NULL CHECK (kind IN ('mismerge', 'missed')),
    member_ids TEXT NOT NULL,
    at TEXT NOT NULL,
    undone_at TEXT
);
CREATE UNIQUE INDEX ux_group_feedback_active
    ON group_feedback(photo_id, kind) WHERE undone_at IS NULL;
PRAGMA user_version = 10;
"""


def test_literal_v10_upgrades_missing_columns_and_preserves_data(tmp_path: Path) -> None:
    path = tmp_path / 'v10.sqlite'
    with sqlite3.connect(path) as db:
        db.executescript(_V10_DDL)
        db.execute("INSERT INTO photo VALUES (7,'old.jpg',12,99,'abc','then',"
                   "1024,768,NULL,NULL,NULL,NULL,NULL,0,1)")
        db.execute("INSERT INTO scan_run VALUES (1,'/photos','then',1,1,0,0,0,0,0,0)")
        db.execute("INSERT INTO decision VALUES (1,7,'drop','then',NULL)")
    with store.connect(path) as db:
        assert db.execute('PRAGMA user_version').fetchone() == (20,)
        photo_cols = {row[1] for row in db.execute('PRAGMA table_info(photo)')}
        scan_cols = {row[1] for row in db.execute('PRAGMA table_info(scan_run)')}
        assert 'missing_at' in photo_cols
        assert 'missing' in scan_cols
        assert db.execute('SELECT missing_at FROM photo WHERE id = 7').fetchone() == (None,)
        assert db.execute('SELECT missing FROM scan_run WHERE id = 1').fetchone() == (0,)
        assert db.execute('SELECT action FROM decision WHERE photo_id = 7').fetchone() == ('drop',)
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert 'mark_batch_review' in tables
    store.connect(path).close()


_V11_DDL = _V10_DDL.replace("PRAGMA user_version = 10;", "") + """
ALTER TABLE photo ADD COLUMN missing_at TEXT;
ALTER TABLE scan_run ADD COLUMN missing INTEGER NOT NULL DEFAULT 0;
CREATE TABLE mark_batch_review (
    batch_id INTEGER PRIMARY KEY REFERENCES mark_batch(id),
    anchor_photo_id INTEGER NOT NULL REFERENCES photo(id)
);
PRAGMA user_version = 11;
"""


def test_literal_v11_upgrades_quarantine_tables_and_preserves_data(tmp_path: Path) -> None:
    path = tmp_path / 'v11.sqlite'
    with sqlite3.connect(path) as db:
        db.executescript(_V11_DDL)
        db.execute(
            "INSERT INTO photo VALUES (7,'old.jpg',12,99,'abc','then',"
            "1024,768,NULL,NULL,NULL,NULL,NULL,0,1,NULL)"
        )
        db.execute("INSERT INTO scan_run VALUES (1,'/photos','then',1,1,0,0,0,0,0,0,0)")
        db.execute("INSERT INTO decision VALUES (1,7,'drop','then',NULL)")
    with store.connect(path) as db:
        assert db.execute('PRAGMA user_version').fetchone() == (20,)
        assert [r[1] for r in db.execute('PRAGMA table_info(quarantine_batch)')] == [
            'id', 'created_at', 'dir_name', 'trash_root', 'moved', 'skipped',
        ]
        assert [r[1] for r in db.execute('PRAGMA table_info(quarantine_item)')] == [
            'id', 'batch_id', 'photo_id', 'decision_id', 'original_path',
            'quarantine_path', 'content_hash', 'moved_at', 'restored_at', 'restore_reason',
            'action', 'derived_photo_id',
        ]
        indexes = db.execute('PRAGMA index_list(quarantine_item)').fetchall()
        assert any(
            r[1] == 'ux_quarantine_item_active' and r[2] == 1 and r[4] == 1 for r in indexes
        )
        assert db.execute('SELECT path FROM photo WHERE id = 7').fetchone() == ('old.jpg',)
        assert db.execute('SELECT action FROM decision WHERE photo_id = 7').fetchone() == ('drop',)
    store.connect(path).close()


_V12_DDL = _V11_DDL.replace("PRAGMA user_version = 11;", "") + """
CREATE TABLE quarantine_batch (
    id          INTEGER PRIMARY KEY,
    created_at  TEXT    NOT NULL,
    dir_name    TEXT    NOT NULL UNIQUE,
    trash_root  TEXT,
    moved       INTEGER NOT NULL,
    skipped     INTEGER NOT NULL
);
CREATE TABLE quarantine_item (
    id              INTEGER PRIMARY KEY,
    batch_id        INTEGER NOT NULL REFERENCES quarantine_batch(id),
    photo_id        INTEGER NOT NULL REFERENCES photo(id),
    decision_id     INTEGER NOT NULL REFERENCES decision(id),
    original_path   TEXT    NOT NULL,
    quarantine_path TEXT    NOT NULL,
    content_hash    TEXT    NOT NULL,
    moved_at        TEXT    NOT NULL,
    restored_at     TEXT,
    restore_reason  TEXT
);
CREATE UNIQUE INDEX ux_quarantine_item_active
    ON quarantine_item(photo_id) WHERE restored_at IS NULL;
PRAGMA user_version = 12;
"""


def test_literal_v12_upgrades_visual_clustering_tables_and_preserves_data(tmp_path: Path) -> None:
    path = tmp_path / 'v12.sqlite'
    with sqlite3.connect(path) as db:
        db.executescript(_V12_DDL)
        db.execute(
            "INSERT INTO photo VALUES (7,'old.jpg',12,99,'abc','then',"
            "1024,768,NULL,NULL,NULL,NULL,NULL,0,1,NULL)"
        )
        db.execute("INSERT INTO photo_group VALUES (1, 'no-time')")
        db.execute("INSERT INTO group_member VALUES (1, 7)")
        db.execute("INSERT INTO group_run VALUES (1, 'then', 10, 60, 1, 1, 1)")
    with store.connect(path) as db:
        assert db.execute('PRAGMA user_version').fetchone() == (20,)
        assert db.execute('SELECT reason FROM photo_group WHERE id = 1').fetchone() == ('no-time',)
        assert db.execute('SELECT photo_id FROM group_member WHERE group_id = 1').fetchone() == (7,)
        db.execute("INSERT INTO photo_group (reason) VALUES ('near-duplicate')")
        db.execute("INSERT INTO photo_group (reason) VALUES ('visual-similar')")
        group_run_cols = {r[1] for r in db.execute('PRAGMA table_info(group_run)')}
        expected_cols = {
            'mode', 'phash_threshold', 'visual_threshold', 'max_group_size', 'visual_algo',
        }
        assert expected_cols <= group_run_cols
        assert db.execute('SELECT mode FROM group_run WHERE id = 1').fetchone() == ('time',)
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert {'embedding', 'embed_run'} <= tables
    store.connect(path).close()


# 字面 v13 快照（视觉成簇落库后的形状），同样不引用被测模块的迁移 SQL。
_V13_DDL = _V12_DDL.replace("PRAGMA user_version = 12;", "") + """
CREATE TABLE photo_group_v13 (
    id     INTEGER PRIMARY KEY,
    reason TEXT    NOT NULL CHECK (
        reason IN ('time-window', 'no-time', 'near-duplicate', 'visual-similar')
    )
);
INSERT INTO photo_group_v13 (id, reason) SELECT id, reason FROM photo_group;
DROP TABLE photo_group;
ALTER TABLE photo_group_v13 RENAME TO photo_group;
ALTER TABLE group_run ADD COLUMN mode TEXT NOT NULL DEFAULT 'time';
ALTER TABLE group_run ADD COLUMN phash_threshold INTEGER;
ALTER TABLE group_run ADD COLUMN visual_threshold REAL;
ALTER TABLE group_run ADD COLUMN max_group_size INTEGER;
ALTER TABLE group_run ADD COLUMN visual_algo TEXT;
CREATE TABLE embedding (
    photo_id    INTEGER NOT NULL REFERENCES photo(id),
    kind        TEXT    NOT NULL,
    dim         INTEGER NOT NULL,
    vec         BLOB    NOT NULL,
    computed_at TEXT    NOT NULL,
    PRIMARY KEY (photo_id, kind)
);
CREATE TABLE embed_run (
    id          INTEGER PRIMARY KEY,
    embedded_at TEXT    NOT NULL,
    kind        TEXT    NOT NULL,
    dim         INTEGER NOT NULL,
    photos      INTEGER NOT NULL,
    computed    INTEGER NOT NULL,
    reused      INTEGER NOT NULL,
    unreadable  INTEGER NOT NULL
);
PRAGMA user_version = 13;
"""


def test_literal_v13_upgrades_companion_tables_and_preserves_data(tmp_path: Path) -> None:
    path = tmp_path / 'v13.sqlite'
    with sqlite3.connect(path) as db:
        db.executescript(_V13_DDL)
        db.execute(
            "INSERT INTO photo VALUES (7,'old.jpg',12,99,'abc','then',"
            "1024,768,NULL,NULL,NULL,NULL,NULL,0,1,NULL)"
        )
        db.execute("INSERT INTO decision VALUES (1,7,'drop','then',NULL)")
        db.execute("INSERT INTO photo_group VALUES (1,'near-duplicate')")
        db.execute("INSERT INTO group_member VALUES (1,7)")
        db.execute(
            "INSERT INTO group_run"
            " (id, grouped_at, window_s, max_span_s, clusters, photos, no_time)"
            " VALUES (1,'then',10,60,1,1,1)"
        )
    with store.connect(path) as db:
        assert db.execute('PRAGMA user_version').fetchone() == (20,)
        assert [r[1] for r in db.execute('PRAGMA table_info(companion)')] == [
            'id', 'photo_id', 'kind', 'path', 'size', 'mtime_ns', 'bound_at', 'missing_at',
        ]
        assert [r[1] for r in db.execute('PRAGMA table_info(quarantine_companion)')] == [
            'id', 'item_id', 'batch_id', 'companion_id', 'kind',
            'original_path', 'quarantine_path', 'moved_at', 'restored_at',
        ]
        assert 'ix_companion_photo' in {
            r[1] for r in db.execute('PRAGMA index_list(companion)')
        }
        assert 'ix_quarantine_companion_item' in {
            r[1] for r in db.execute('PRAGMA index_list(quarantine_companion)')
        }
        db.execute(
            "INSERT INTO companion (photo_id, kind, path, size, mtime_ns, bound_at)"
            " VALUES (7, 'live-photo', '/photos/IMG_1.MOV', 40, 99, 'then')"
        )
        with pytest.raises(sqlite3.IntegrityError):
            db.execute(
                "INSERT INTO companion (photo_id, kind, path, size, mtime_ns, bound_at)"
                " VALUES (7, 'cover-art', '/photos/IMG_2.MOV', 40, 99, 'then')"
            )
        assert db.execute('SELECT reason FROM photo_group WHERE id = 1').fetchone() == (
            'near-duplicate',
        )
        assert db.execute('SELECT kind FROM companion').fetchone() == ('live-photo',)
        assert db.execute(
            'SELECT action FROM decision WHERE photo_id = 7'
        ).fetchone() == ('drop',)
    store.connect(path).close()


_V14_DDL = _V13_DDL.replace("PRAGMA user_version = 13;", "") + """
CREATE TABLE companion (
    id         INTEGER PRIMARY KEY,
    photo_id   INTEGER NOT NULL REFERENCES photo(id),
    kind       TEXT    NOT NULL CHECK (kind IN ('live-photo', 'edit-record', 'edited-render')),
    path       TEXT    NOT NULL UNIQUE,
    size       INTEGER NOT NULL,
    mtime_ns   INTEGER NOT NULL,
    bound_at   TEXT    NOT NULL,
    missing_at TEXT
);
CREATE INDEX ix_companion_photo ON companion(photo_id);
CREATE TABLE quarantine_companion (
    id              INTEGER PRIMARY KEY,
    item_id         INTEGER NOT NULL REFERENCES quarantine_item(id),
    batch_id        INTEGER NOT NULL REFERENCES quarantine_batch(id),
    companion_id    INTEGER NOT NULL REFERENCES companion(id),
    kind            TEXT    NOT NULL CHECK (kind IN ('live-photo', 'edit-record', 'edited-render')),
    original_path   TEXT    NOT NULL,
    quarantine_path TEXT    NOT NULL,
    moved_at        TEXT    NOT NULL,
    restored_at     TEXT
);
CREATE INDEX ix_quarantine_companion_item ON quarantine_companion(item_id);
PRAGMA user_version = 14;
"""


def test_literal_v14_upgrades_video_columns_and_preserves_data(tmp_path: Path) -> None:
    path = tmp_path / "v14.sqlite"
    with sqlite3.connect(path) as db:
        db.executescript(_V14_DDL)
        db.execute(
            "INSERT INTO photo VALUES (7,'old.jpg',12,99,'abc','then',"
            "1024,768,NULL,NULL,NULL,NULL,NULL,0,1,NULL)"
        )
    with store.connect(path) as db:
        assert db.execute("PRAGMA user_version").fetchone() == (20,)
        cols = {row[1] for row in db.execute("PRAGMA table_info(photo)")}
        assert {"media_kind", "duration_ms", "video_codec"} <= cols
        assert db.execute(
            "SELECT media_kind, duration_ms, video_codec FROM photo WHERE id = 7"
        ).fetchone() == ("photo", None, None)
        with pytest.raises(sqlite3.IntegrityError):
            db.execute(
                "INSERT INTO photo (path, size, mtime_ns, content_hash, indexed_at, media_kind)"
                " VALUES ('bad.avi', 1, 1, 'x', 'now', 'audio')"
            )
    store.connect(path).close()


_V15_DDL = _V14_DDL.replace("PRAGMA user_version = 14;", "") + """
ALTER TABLE photo ADD COLUMN media_kind  TEXT NOT NULL DEFAULT 'photo'
    CHECK (media_kind IN ('photo', 'video'));
ALTER TABLE photo ADD COLUMN duration_ms INTEGER;
ALTER TABLE photo ADD COLUMN video_codec TEXT;
PRAGMA user_version = 15;
"""


def test_literal_v15_upgrades_semantic_search_tables_and_preserves_data(tmp_path: Path) -> None:
    path = tmp_path / "v15.sqlite"
    with sqlite3.connect(path) as db:
        db.executescript(_V15_DDL)
        db.execute(
            "INSERT INTO photo VALUES (7,'old.jpg',12,99,'abc','then',"
            "1024,768,NULL,NULL,NULL,NULL,NULL,0,1,NULL,'photo',NULL,NULL)"
        )
    with store.connect(path) as db:
        assert db.execute("PRAGMA user_version").fetchone() == (20,)
        assert [r[1] for r in db.execute("PRAGMA table_info(video_frame_embedding)")] == [
            "photo_id",
            "offset_ms",
            "kind",
            "dim",
            "vec",
            "computed_at",
        ]
        assert [r[1] for r in db.execute("PRAGMA table_info(photo_place)")] == [
            "photo_id",
            "lat",
            "lon",
            "place_name",
            "source",
            "updated_at",
        ]
        assert "idx_vfe_kind_photo" in {
            r[1] for r in db.execute("PRAGMA index_list(video_frame_embedding)")
        }
        assert "idx_photo_place_name" in {
            r[1] for r in db.execute("PRAGMA index_list(photo_place)")
        }
        # 正常写入与约束检验
        db.execute(
            "INSERT INTO video_frame_embedding VALUES (7, 0, 'siglip2-b16-224/1', 2, ?, 'now')",
            (b"\x00\x00\x00\x00",),
        )
        with pytest.raises(sqlite3.IntegrityError):
            db.execute(
                "INSERT INTO video_frame_embedding"
                " VALUES (7, -1, 'siglip2-b16-224/1', 2, ?, 'now')",
                (b"\x00\x00\x00\x00",),
            )
        db.execute(
            "INSERT INTO photo_place VALUES (7, 18.25, 109.51, '三亚', 'gps', 'now')"
        )
        with pytest.raises(sqlite3.IntegrityError):
            db.execute(
                "INSERT INTO photo_place VALUES (7, NULL, NULL, '三亚', 'ai-guess', 'now')"
            )
        assert db.execute("SELECT path FROM photo WHERE id = 7").fetchone() == ("old.jpg",)
        row = db.execute(
            "SELECT place_name, source FROM photo_place WHERE photo_id = 7"
        ).fetchone()
        assert row == ("三亚", "gps")
    store.connect(path).close()


_V16_DDL = _V15_DDL.replace("PRAGMA user_version = 15;", "") + """
CREATE TABLE video_frame_embedding (
    photo_id    INTEGER NOT NULL REFERENCES photo(id),
    offset_ms   INTEGER NOT NULL CHECK (offset_ms >= 0),
    kind        TEXT    NOT NULL,
    dim         INTEGER NOT NULL,
    vec         BLOB    NOT NULL,
    computed_at TEXT    NOT NULL,
    PRIMARY KEY (photo_id, offset_ms, kind)
);
CREATE INDEX idx_vfe_kind_photo ON video_frame_embedding (kind, photo_id);
CREATE TABLE photo_place (
    photo_id    INTEGER PRIMARY KEY REFERENCES photo(id),
    lat         REAL,
    lon         REAL,
    place_name  TEXT    NOT NULL,
    source      TEXT    NOT NULL CHECK (source IN ('gps', 'folder', 'manual')),
    updated_at  TEXT    NOT NULL
);
CREATE INDEX idx_photo_place_name ON photo_place (place_name);
PRAGMA user_version = 16;
"""


def test_v16_to_v17_video_trim(tmp_path: Path) -> None:
    path = tmp_path / "v16.sqlite"
    with sqlite3.connect(path) as db:
        db.executescript(_V16_DDL)
        db.execute(
            "INSERT INTO photo VALUES (7,'old.mov',12,99,'abc','then',"
            "1024,768,NULL,NULL,NULL,NULL,NULL,0,1,NULL,'video',12000,'h264')"
        )
        db.execute("INSERT INTO decision VALUES (1,7,'drop','then',NULL)")
        db.execute(
            "INSERT INTO quarantine_batch (id, created_at, dir_name, trash_root, moved, skipped)"
            " VALUES (1,'then','batch-1','/photos/_cull_trash',1,0)"
        )
        db.execute(
            "INSERT INTO quarantine_item (id, batch_id, photo_id, decision_id, original_path,"
            " quarantine_path, content_hash, moved_at, restored_at, restore_reason)"
            " VALUES (1,1,7,1,'/photos/old.mov','/trash/old.mov','abc','then',NULL,NULL)"
        )

    with store.connect(path) as db:
        assert db.execute("PRAGMA user_version").fetchone() == (20,)
        assert [r[1] for r in db.execute("PRAGMA table_info(quarantine_item)")] == [
            "id",
            "batch_id",
            "photo_id",
            "decision_id",
            "original_path",
            "quarantine_path",
            "content_hash",
            "moved_at",
            "restored_at",
            "restore_reason",
            "action",
            "derived_photo_id",
        ]
        old_row = db.execute(
            "SELECT id, decision_id, action, derived_photo_id FROM quarantine_item WHERE id = 1"
        ).fetchone()
        assert old_row == (1, 1, "drop", None)
        indexes = db.execute("PRAGMA index_list(quarantine_item)").fetchall()
        assert any(
            r[1] == "ux_quarantine_item_active" and r[2] == 1 and r[4] == 1 for r in indexes
        )
        assert [r[1] for r in db.execute("PRAGMA table_info(video_trim)")] == [
            "photo_id",
            "start_ms",
            "end_ms",
            "updated_at",
        ]
        db.execute(
            "INSERT INTO photo (id,path,size,mtime_ns,content_hash,indexed_at)"
            " VALUES (8,'new.mov',10,1,'newhash','now')"
        )
        db.execute(
            "INSERT INTO quarantine_item"
            " (batch_id, photo_id, decision_id, original_path, quarantine_path,"
            "  content_hash, moved_at, action, derived_photo_id)"
            " VALUES (1, 8, NULL, '/photos/new.mov', '/trash/new.mov',"
            "  'newhash', 'now', 'trim', 7)"
        )
        trim_row = db.execute(
            "SELECT decision_id, action, derived_photo_id FROM quarantine_item"
            " WHERE photo_id = 8"
        ).fetchone()
        assert trim_row == (None, "trim", 7)
        with pytest.raises(sqlite3.IntegrityError):
            db.execute(
                "INSERT INTO quarantine_item"
                " (batch_id, photo_id, decision_id, original_path, quarantine_path,"
                "  content_hash, moved_at, action)"
                " VALUES (1, 7, 1, '/photos/x.mov', '/trash/x.mov', 'abc', 'now', 'bogus')"
            )
        db.execute(
            "INSERT INTO video_trim (photo_id, start_ms, end_ms, updated_at)"
            " VALUES (7, 1000, 5000, 'now')"
        )
        with pytest.raises(sqlite3.IntegrityError):
            db.execute(
                "INSERT INTO video_trim (photo_id, start_ms, end_ms, updated_at)"
                " VALUES (8, -1, 5000, 'now')"
            )
        with pytest.raises(sqlite3.IntegrityError):
            db.execute(
                "INSERT INTO video_trim (photo_id, start_ms, end_ms, updated_at)"
                " VALUES (8, 5000, 5000, 'now')"
            )
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
    store.connect(path).close()



_V17_DDL = _V16_DDL.replace("PRAGMA user_version = 16;", "") + """
CREATE TABLE video_trim (
    photo_id   INTEGER PRIMARY KEY REFERENCES photo(id),
    start_ms   INTEGER NOT NULL CHECK (start_ms >= 0),
    end_ms     INTEGER NOT NULL CHECK (end_ms > start_ms),
    updated_at TEXT    NOT NULL
);
PRAGMA foreign_keys = OFF;
CREATE TABLE quarantine_item_v17 (
    id               INTEGER PRIMARY KEY,
    batch_id         INTEGER NOT NULL REFERENCES quarantine_batch(id),
    photo_id         INTEGER NOT NULL REFERENCES photo(id),
    decision_id      INTEGER REFERENCES decision(id),
    original_path    TEXT    NOT NULL,
    quarantine_path  TEXT    NOT NULL,
    content_hash     TEXT    NOT NULL,
    moved_at         TEXT    NOT NULL,
    restored_at      TEXT,
    restore_reason   TEXT,
    action           TEXT    NOT NULL DEFAULT 'drop' CHECK (action IN ('drop', 'trim')),
    derived_photo_id INTEGER REFERENCES photo(id)
);
INSERT INTO quarantine_item_v17 (
    id, batch_id, photo_id, decision_id, original_path, quarantine_path,
    content_hash, moved_at, restored_at, restore_reason, action, derived_photo_id
)
SELECT id, batch_id, photo_id, decision_id, original_path, quarantine_path,
       content_hash, moved_at, restored_at, restore_reason, 'drop', NULL
FROM quarantine_item;
DROP TABLE quarantine_item;
ALTER TABLE quarantine_item_v17 RENAME TO quarantine_item;
CREATE UNIQUE INDEX IF NOT EXISTS ux_quarantine_item_active
    ON quarantine_item(photo_id) WHERE restored_at IS NULL;
PRAGMA foreign_keys = ON;
PRAGMA user_version = 17;
"""


def test_v17_to_v19_caption_tables_and_idempotent_migration(tmp_path: Path) -> None:
    path = tmp_path / "v17.sqlite"
    with sqlite3.connect(path) as db:
        db.executescript(_V17_DDL)
        db.execute(
            "INSERT INTO photo VALUES (7,'old.jpg',12,99,'abc','then',"
            "1024,768,NULL,NULL,NULL,NULL,NULL,0,1,NULL,'photo',NULL,NULL)"
        )
        db.execute("INSERT INTO video_trim VALUES (7, 1000, 5000, 'now')")

    with store.connect(path) as db:
        assert db.execute("PRAGMA user_version").fetchone() == (20,)
        assert [r[1] for r in db.execute("PRAGMA table_info(photo_caption)")] == [
            "photo_id",
            "model_kind",
            "summary",
            "tags",
            "scene",
            "ocr_text",
            "search_tokens",
            "computed_at",
        ]
        tables = {
            r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
        assert {"photo_caption", "photo_caption_fts"} <= tables
        assert db.execute("SELECT start_ms, end_ms FROM video_trim").fetchone() == (1000, 5000)

        caption = store.upsert_photo_caption(
            db,
            7,
            model_kind="qwen2.5-vl-3b-instruct-4bit",
            summary="海边咖啡店门口",
            tags=("咖啡", "招牌"),
            scene="街景",
            ocr_text="星巴克",
            computed_at="now",
        )
        db.commit()
        assert caption.search_tokens
        assert store.search_captions_fts(db, "星巴克") == [7]
        assert store.search_captions_fts(db, "巴克") == [7]
        assert store.search_captions_fts(db, "coffee") == []
        loaded = store.get_photo_caption(db, 7)
        assert loaded is not None
        assert loaded.tags == ("咖啡", "招牌")
        assert loaded.ocr_text == "星巴克"

    # 重连两次：迁移不重放，caption 数据仍在
    store.connect(path).close()
    with store.connect(path) as db:
        assert db.execute("PRAGMA user_version").fetchone() == (20,)
        assert store.get_photo_caption(db, 7) is not None


_V18_DDL = _V17_DDL.replace("PRAGMA user_version = 17;", "") + """
CREATE TABLE photo_caption (
    photo_id      INTEGER PRIMARY KEY REFERENCES photo(id) ON DELETE CASCADE,
    model_kind    TEXT    NOT NULL,
    summary       TEXT    NOT NULL,
    tags          TEXT    NOT NULL,
    scene         TEXT    NOT NULL,
    ocr_text      TEXT    NOT NULL,
    search_tokens TEXT    NOT NULL,
    computed_at   TEXT    NOT NULL
);
CREATE VIRTUAL TABLE photo_caption_fts USING fts5(
    photo_id UNINDEXED,
    search_tokens
);
PRAGMA user_version = 18;
"""


def test_v18_to_v19_person_object_tables_and_idempotent_migration(tmp_path: Path) -> None:
    path = tmp_path / "v18.sqlite"
    with sqlite3.connect(path) as db:
        db.executescript(_V18_DDL)
        db.execute(
            "INSERT INTO photo VALUES (7,'old.jpg',12,99,'abc','then',"
            "1024,768,NULL,NULL,NULL,NULL,NULL,0,1,NULL,'photo',NULL,NULL)"
        )
        db.execute(
            "INSERT INTO photo VALUES (8,'old2.jpg',12,99,'def','then',"
            "1024,768,NULL,NULL,NULL,NULL,NULL,0,1,NULL,'photo',NULL,NULL)"
        )
        db.execute(
            "INSERT INTO photo_caption VALUES"
            " (7,'fake-vlm/1','旧描述','[\"旧标签\"]','街景','招牌','旧 描述','then')"
        )

    with store.connect(path) as db:
        assert db.execute("PRAGMA user_version").fetchone() == (20,)
        assert [r[1] for r in db.execute("PRAGMA table_info(person_cluster)")] == [
            "id",
            "name",
            "cover_face_id",
            "photo_count",
            "updated_at",
        ]
        assert [r[1] for r in db.execute("PRAGMA table_info(face_detection)")] == [
            "id",
            "photo_id",
            "bbox_json",
            "dim",
            "embedding",
            "cluster_id",
            "det_score",
            "model_kind",
            "computed_at",
        ]
        assert [r[1] for r in db.execute("PRAGMA table_info(photo_object)")] == [
            "id",
            "photo_id",
            "label",
            "label_zh",
            "confidence",
            "bbox_json",
            "model_kind",
            "computed_at",
        ]
        face_indexes = {r[1] for r in db.execute("PRAGMA index_list(face_detection)")}
        object_indexes = {r[1] for r in db.execute("PRAGMA index_list(photo_object)")}
        assert {"idx_face_detection_photo", "idx_face_detection_cluster"} <= face_indexes
        assert {
            "idx_photo_object_photo",
            "idx_photo_object_label",
            "idx_photo_object_label_zh",
        } <= object_indexes

        embedding = b"\x00\x00\x80\x3f\x00\x00\x00\x00"
        assert store.replace_photo_faces(
            db,
            7,
            [((1.0, 2.0, 30.0, 40.0), embedding, 2, 0.9)],
            model_kind="fake-face/1",
            computed_at="now",
        ) == 1
        assert store.replace_photo_objects(
            db,
            7,
            [("cat", "猫", 0.88, (2.0, 3.0, 12.0, 18.0))],
            model_kind="fake-yolo/1",
            computed_at="now",
        ) == 1
        db.commit()
        assert store.person_index_stats(db).faces == 1
        assert store.object_index_stats(db).objects == 1
        assert store.search_photos_by_object(db, "猫") == [7]
        assert store.search_photos_by_object(db, "cat") == [7]
        objects = store.list_photo_objects(db, 7)
        assert len(objects) == 1 and objects[0].label_zh == "猫"
        assert store.get_photo_caption(db, 7) is not None

        # 删除照片时人脸与物体记录级联清理
        db.execute("DELETE FROM photo WHERE id = 7")
        db.commit()
        assert db.execute("SELECT COUNT(*) FROM face_detection").fetchone() == (0,)
        assert db.execute("SELECT COUNT(*) FROM photo_object").fetchone() == (0,)

    # 重连两次：迁移不重放，原有数据仍在
    store.connect(path).close()
    with store.connect(path) as db:
        assert db.execute("PRAGMA user_version").fetchone() == (20,)
        assert db.execute("SELECT path FROM photo WHERE id = 8").fetchone() == ("old2.jpg",)


# 字面 v19 快照（person_cluster / face_detection / photo_object 落库后的形状）。
_V19_DDL = _V18_DDL.replace("PRAGMA user_version = 18;", "") + """
CREATE TABLE person_cluster (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL DEFAULT '',
    cover_face_id INTEGER,
    photo_count INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL
);
CREATE TABLE face_detection (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    photo_id INTEGER NOT NULL REFERENCES photo(id) ON DELETE CASCADE,
    bbox_json TEXT NOT NULL,
    dim INTEGER NOT NULL,
    embedding BLOB NOT NULL,
    cluster_id INTEGER REFERENCES person_cluster(id) ON DELETE SET NULL,
    det_score REAL NOT NULL,
    model_kind TEXT NOT NULL,
    computed_at TEXT NOT NULL
);
CREATE INDEX idx_face_detection_photo ON face_detection(photo_id);
CREATE INDEX idx_face_detection_cluster ON face_detection(cluster_id);
CREATE TABLE photo_object (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    photo_id INTEGER NOT NULL REFERENCES photo(id) ON DELETE CASCADE,
    label TEXT NOT NULL,
    label_zh TEXT NOT NULL DEFAULT '',
    confidence REAL NOT NULL,
    bbox_json TEXT NOT NULL,
    model_kind TEXT NOT NULL,
    computed_at TEXT NOT NULL
);
CREATE INDEX idx_photo_object_photo ON photo_object(photo_id);
CREATE INDEX idx_photo_object_label ON photo_object(label);
CREATE INDEX idx_photo_object_label_zh ON photo_object(label_zh);
PRAGMA user_version = 19;
"""


def test_v19_to_v20_video_tech_columns_and_constraints(tmp_path: Path) -> None:
    path = tmp_path / "v19.sqlite"
    with sqlite3.connect(path) as db:
        db.executescript(_V19_DDL)
        db.execute(
            "INSERT INTO photo VALUES (7,'old.mov',12,99,'abc','then',"
            "1024,768,NULL,NULL,NULL,NULL,NULL,0,1,NULL,'video',12000,'hevc')"
        )

    with store.connect(path) as db:
        assert db.execute("PRAGMA user_version").fetchone() == (20,)
        photo_cols = {row[1] for row in db.execute("PRAGMA table_info(photo)")}
        assert {"fps", "hdr_format", "has_audio"} <= photo_cols
        assert db.execute(
            "SELECT fps, hdr_format, has_audio FROM photo WHERE id = 7"
        ).fetchone() == (None, None, None)
        for hdr in ("sdr", "hlg", "pq", "dovi"):
            db.execute(
                "UPDATE photo SET fps=?, hdr_format=?, has_audio=? WHERE id = 7",
                (29.97, hdr, 1),
            )
            assert db.execute(
                "SELECT fps, hdr_format, has_audio FROM photo WHERE id = 7"
            ).fetchone() == (29.97, hdr, 1)
        db.execute(
            "UPDATE photo SET hdr_format=NULL, has_audio=0 WHERE id = 7"
        )
        assert db.execute(
            "SELECT hdr_format, has_audio FROM photo WHERE id = 7"
        ).fetchone() == (None, 0)
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("UPDATE photo SET hdr_format='hdr10' WHERE id = 7")
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("UPDATE photo SET has_audio=2 WHERE id = 7")
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("UPDATE photo SET has_audio=-1 WHERE id = 7")

    store.connect(path).close()
    with store.connect(path) as db:
        assert db.execute("PRAGMA user_version").fetchone() == (20,)
        assert db.execute("SELECT path FROM photo WHERE id = 7").fetchone() == ("old.mov",)
