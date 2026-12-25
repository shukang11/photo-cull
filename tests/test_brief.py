"""v0.6 只读图库画像引擎（brief.py）单元测试。

覆盖 Verification Plan 中属于 brief 的全部验收点，以及已拍板的边界：
--scope all 口径、persons 未命名簇补足、HDR dovi、themes 小写折叠与 scene 纳入、
v19 旧库只读兼容、严格只读快照与缺失索引降级。全部使用临时 SQLite 库，离线零权重。
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path, PurePosixPath, PureWindowsPath

import pytest

from cull import brief, semantic, signals, store

_MINIMAL_PHOTO_DDL = """
CREATE TABLE photo (
    id           INTEGER PRIMARY KEY,
    path         TEXT    NOT NULL UNIQUE,
    size         INTEGER NOT NULL,
    mtime_ns     INTEGER NOT NULL,
    content_hash TEXT    NOT NULL,
    indexed_at   TEXT    NOT NULL,
    width        INTEGER,
    height       INTEGER,
    taken_local  TEXT,
    media_kind   TEXT    NOT NULL DEFAULT 'photo',
    duration_ms  INTEGER,
    video_codec  TEXT,
    fps          REAL,
    hdr_format   TEXT,
    has_audio    INTEGER,
    missing_at   TEXT
);
"""

_VIDEO_TRIM_DDL = """
CREATE TABLE video_trim (
    photo_id   INTEGER PRIMARY KEY,
    start_ms   INTEGER NOT NULL,
    end_ms     INTEGER NOT NULL,
    updated_at TEXT    NOT NULL
);
"""


def _ensure_v20(db: sqlite3.Connection) -> None:
    cols = {str(row[1]) for row in db.execute("PRAGMA table_info(photo)")}
    if "fps" not in cols:
        db.execute("ALTER TABLE photo ADD COLUMN fps REAL")
    if "hdr_format" not in cols:
        db.execute("ALTER TABLE photo ADD COLUMN hdr_format TEXT")
    if "has_audio" not in cols:
        db.execute("ALTER TABLE photo ADD COLUMN has_audio INTEGER")


def _make_db(path: Path) -> Path:
    with store.connect(path) as db:
        _ensure_v20(db)
    return path


def _make_minimal_db(path: Path, *, with_trim: bool = False) -> Path:
    conn = sqlite3.connect(path)
    try:
        conn.executescript(
            _MINIMAL_PHOTO_DDL + (_VIDEO_TRIM_DDL if with_trim else "")
        )
        conn.commit()
    finally:
        conn.close()
    return path


def _insert_photo(
    db: sqlite3.Connection,
    photo_id: int,
    *,
    taken_local: str | None = None,
    width: int | None = None,
    height: int | None = None,
    media_kind: str = "photo",
    duration_ms: int | None = None,
    video_codec: str | None = None,
    fps: float | None = None,
    hdr_format: str | None = None,
    has_audio: int | None = None,
    missing_at: str | None = None,
    path: str | None = None,
    size: int = 100,
) -> None:
    suffix = ".MOV" if media_kind == "video" else ".JPG"
    resolved_path = path or f"/photos/{photo_id}{suffix}"
    db.execute(
        "INSERT INTO photo (id, path, size, mtime_ns, content_hash, indexed_at,"
        " width, height, taken_local, media_kind, duration_ms, video_codec,"
        " fps, hdr_format, has_audio, missing_at)"
        " VALUES (?, ?, ?, 1, ?, '2026-01-01T00:00:00+00:00',"
        " ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            photo_id,
            resolved_path,
            size,
            f"hash-{photo_id}",
            width,
            height,
            taken_local,
            media_kind,
            duration_ms,
            video_codec,
            fps,
            hdr_format,
            has_audio,
            missing_at,
        ),
    )


def _mark(db: sqlite3.Connection, photo_id: int, kind: str) -> None:
    db.execute(
        "INSERT INTO photo_mark (photo_id, kind, at) VALUES (?, ?, 't')",
        (photo_id, kind),
    )


def _decide(db: sqlite3.Connection, photo_id: int, action: str) -> None:
    db.execute(
        "INSERT INTO decision (photo_id, action, at) VALUES (?, ?, 't')",
        (photo_id, action),
    )


def _view(db: sqlite3.Connection, photo_id: int) -> None:
    db.execute("INSERT INTO photo_view (photo_id) VALUES (?)", (photo_id,))


def _place(db: sqlite3.Connection, photo_id: int, name: str) -> None:
    db.execute(
        "INSERT INTO photo_place (photo_id, lat, lon, place_name, source, updated_at)"
        " VALUES (?, 0, 0, ?, 'gps', 't')",
        (photo_id, name),
    )


def _quarantine(db: sqlite3.Connection, photo_id: int) -> None:
    cursor = db.execute(
        "INSERT INTO quarantine_batch (created_at, dir_name, moved, skipped)"
        " VALUES ('t', ?, 1, 0) RETURNING id",
        (f"batch-{photo_id}",),
    )
    row = cursor.fetchone()
    assert row is not None
    batch_id = int(row[0])
    dec = db.execute(
        "INSERT INTO decision (photo_id, action, at) VALUES (?, 'drop', 't') RETURNING id",
        (photo_id,),
    ).fetchone()
    assert dec is not None
    db.execute(
        "INSERT INTO quarantine_item"
        " (batch_id, photo_id, decision_id, original_path, quarantine_path,"
        "  content_hash, moved_at)"
        " VALUES (?, ?, ?, ?, ?, ?, 't')",
        (
            batch_id,
            photo_id,
            int(dec[0]),
            f"/orig/{photo_id}.JPG",
            f"/trash/{photo_id}.JPG",
            f"hash-{photo_id}",
        ),
    )


def _add_trim(db: sqlite3.Connection, photo_id: int, start_ms: int, end_ms: int) -> None:
    db.execute(
        "INSERT INTO video_trim (photo_id, start_ms, end_ms, updated_at)"
        " VALUES (?, ?, ?, 't')",
        (photo_id, start_ms, end_ms),
    )


def _add_rate_run(db: sqlite3.Connection, cutoffs: signals.Cutoffs) -> None:
    db.execute(
        "INSERT INTO rate_run"
        " (scored_at, algo, cutoffs, photos, computed, reused, unreadable)"
        " VALUES ('t', 'test', ?, 0, 0, 0, 0)",
        (json.dumps(cutoffs.as_payload(), ensure_ascii=False),),
    )


def _add_score(
    db: sqlite3.Connection, photo_id: int, signal: str, value: float
) -> None:
    db.execute(
        "INSERT INTO score (photo_id, signal, value, algo, computed_at)"
        " VALUES (?, ?, ?, ?, 't')",
        (photo_id, signal, value, signals.ALGO[signal]),
    )


def _add_caption(
    db: sqlite3.Connection,
    photo_id: int,
    *,
    tags: list[str],
    scene: str,
    summary: str = "摘要",
    ocr_text: str = "",
    model_kind: str = "vlm-test/1",
) -> None:
    db.execute(
        "INSERT INTO photo_caption"
        " (photo_id, model_kind, summary, tags, scene, ocr_text,"
        "  search_tokens, computed_at)"
        " VALUES (?, ?, ?, ?, ?, ?, '', 't')",
        (
            photo_id,
            model_kind,
            summary,
            json.dumps(tags, ensure_ascii=False),
            scene,
            ocr_text,
        ),
    )


def _add_cluster(db: sqlite3.Connection, cluster_id: int, name: str) -> None:
    db.execute(
        "INSERT INTO person_cluster (id, name, photo_count, updated_at)"
        " VALUES (?, ?, 0, 't')",
        (cluster_id, name),
    )


def _add_face(
    db: sqlite3.Connection, photo_id: int, cluster_id: int | None
) -> None:
    db.execute(
        "INSERT INTO face_detection"
        " (photo_id, bbox_json, dim, embedding, cluster_id, det_score,"
        "  model_kind, computed_at)"
        " VALUES (?, '[]', 4, ?, ?, 0.9, 'test-face', 't')",
        (photo_id, b"\x00\x00\x00\x00", cluster_id),
    )


def _add_object(
    db: sqlite3.Connection,
    photo_id: int,
    label: str,
    label_zh: str,
    confidence: float,
) -> None:
    db.execute(
        "INSERT INTO photo_object"
        " (photo_id, label, label_zh, confidence, bbox_json, model_kind, computed_at)"
        " VALUES (?, ?, ?, ?, '[]', 'test-object', 't')",
        (photo_id, label, label_zh, confidence),
    )


def _add_embedding(
    db: sqlite3.Connection, photo_id: int, kind: str = semantic.SIGLIP2_KIND
) -> None:
    db.execute(
        "INSERT INTO embedding (photo_id, kind, dim, vec, computed_at)"
        " VALUES (?, ?, 1, ?, 't')",
        (photo_id, kind, b"\x00\x00"),
    )


def _add_video_frame(
    db: sqlite3.Connection,
    photo_id: int,
    offset_ms: int,
    kind: str = semantic.SIGLIP2_KIND,
) -> None:
    db.execute(
        "INSERT INTO video_frame_embedding"
        " (photo_id, offset_ms, kind, dim, vec, computed_at)"
        " VALUES (?, ?, ?, 1, ?, 't')",
        (photo_id, offset_ms, kind, b"\x00\x00"),
    )


def _seed_funnel_db(tmp_path: Path) -> Path:
    db_path = tmp_path / "funnel.sqlite"
    with store.connect(db_path) as db:
        _ensure_v20(db)
        _insert_photo(db, 1, taken_local="2026-06-18T09:00:00", width=4000, height=3000)
        _view(db, 1)
        _mark(db, 1, "star")
        _insert_photo(db, 2, taken_local="2026-06-18T10:00:00", width=4000, height=3000)
        _insert_photo(db, 3, taken_local="2026-06-18T11:00:00", width=4000, height=3000)
        _decide(db, 3, "drop")
        _insert_photo(db, 4, taken_local="2026-06-18T12:00:00", width=4000, height=3000)
        _mark(db, 4, "lock")
        _decide(db, 4, "drop")
        _insert_photo(db, 5, taken_local="2026-06-18T13:00:00", width=4000, height=3000)
        _quarantine(db, 5)
        _insert_photo(
            db,
            6,
            taken_local="2026-06-18T14:00:00",
            width=4000,
            height=3000,
            missing_at="2026-06-19T00:00:00",
        )
        _insert_photo(
            db,
            7,
            taken_local="2026-06-18T15:00:00",
            width=1920,
            height=1080,
            media_kind="video",
            duration_ms=5_000,
            video_codec="hevc",
        )
        _mark(db, 7, "star")
    return db_path


def test_scope_usable_excludes_dropped_and_quarantined(tmp_path: Path) -> None:
    db_path = _seed_funnel_db(tmp_path)
    data = brief.build_brief(db_path, scope="usable", top_k=10, reps=0)
    assert data["scope"] == "usable"

    overview = data["overview"]
    assert isinstance(overview, dict)
    assert overview["scope_count"] == {"total": 4, "photos": 3, "videos": 1}
    library = overview["library"]
    assert library == {
        "total": 6,
        "active": 5,
        "quarantined": 1,
        "dropped": 1,
        "kept_viewed": 1,
        "unviewed": 3,
        "usable": 4,
        "missing": 1,
        "starred": 2,
        "locked": 1,
    }
    assert library["usable"] == library["kept_viewed"] + library["unviewed"]

    chapters = data["chapters"]
    assert isinstance(chapters, list)
    assert len(chapters) == 1
    chapter = chapters[0]
    assert isinstance(chapter, dict)
    assert chapter["chapter_id"] == "ch-01"
    assert chapter["counts"] == {"total": 4, "photos": 3, "videos": 1}


def test_scope_all_matches_overview_funnel(tmp_path: Path) -> None:
    db_path = _seed_funnel_db(tmp_path)
    data = brief.build_brief(db_path, scope="all", top_k=10, reps=0)
    overview = data["overview"]
    assert isinstance(overview, dict)
    scope_count = overview["scope_count"]
    library = overview["library"]
    assert isinstance(scope_count, dict)
    assert isinstance(library, dict)
    assert scope_count == {"total": 6, "photos": 5, "videos": 1}
    assert scope_count["total"] == library["total"]

    stats = store.overview_stats(db_path)["core"]["photos"]
    assert isinstance(stats, dict)
    for key in (
        "total",
        "active",
        "quarantined",
        "dropped",
        "kept_viewed",
        "unviewed",
        "missing",
        "starred",
        "locked",
    ):
        assert library[key] == stats[key], f"library.{key} 与 overview_stats 不一致"


def test_chapter_segmentation_time_gap_and_undated(tmp_path: Path) -> None:
    db_path = tmp_path / "chapters.sqlite"
    with store.connect(db_path) as db:
        _ensure_v20(db)
        _insert_photo(db, 1, taken_local="2026-06-18T09:00:00")
        _insert_photo(db, 2, taken_local="2026-06-18T15:00:00")
        _insert_photo(db, 3, taken_local="2026-06-18T21:00:01")
        _insert_photo(db, 4, taken_local="2026-06-19T03:00:01")
        _insert_photo(db, 5, taken_local=None)
        _insert_photo(db, 6, taken_local="not-a-date")

    data = brief.build_brief(db_path, reps=0)
    chapters = data["chapters"]
    assert isinstance(chapters, list)
    assert [c["chapter_id"] for c in chapters] == ["ch-01", "ch-02", "undated"]
    ch1, ch2, undated = chapters
    assert ch1["start_local"] == "2026-06-18T09:00:00"
    assert ch1["end_local"] == "2026-06-18T15:00:00"
    assert ch2["start_local"] == "2026-06-18T21:00:01"
    assert ch2["end_local"] == "2026-06-19T03:00:01"
    assert undated["start_local"] is None
    assert undated["end_local"] is None
    assert undated["counts"] == {"total": 2, "photos": 2, "videos": 0}

    ch1_data = brief.build_chapter(db_path, chapter_id="ch-01")
    ch2_data = brief.build_chapter(db_path, chapter_id="ch-02")
    und_data = brief.build_chapter(db_path, chapter_id="undated")
    assert [clip["photo_id"] for clip in ch1_data["clips"]] == [1, 2]
    assert [clip["photo_id"] for clip in ch2_data["clips"]] == [3, 4]
    assert [clip["photo_id"] for clip in und_data["clips"]] == [5, 6]


def test_chapter_ids_stable_and_custom_gap(tmp_path: Path) -> None:
    db_path = tmp_path / "gap.sqlite"
    with store.connect(db_path) as db:
        _ensure_v20(db)
        _insert_photo(db, 1, taken_local="2026-06-18T09:00:00")
        _insert_photo(db, 2, taken_local="2026-06-18T11:00:00")
        _insert_photo(db, 3, taken_local="2026-06-18T13:00:00")

    default_a = brief.build_brief(db_path, reps=0)
    default_b = brief.build_brief(db_path, reps=0)
    assert [c["chapter_id"] for c in default_a["chapters"]] == ["ch-01"]
    assert default_a["chapters"] == default_b["chapters"]

    custom = brief.build_brief(db_path, chapter_gap_hours=1.5, reps=0)
    assert [c["chapter_id"] for c in custom["chapters"]] == ["ch-01", "ch-02", "ch-03"]
    exact = brief.build_brief(db_path, chapter_gap_hours=2.0, reps=0)
    assert [c["chapter_id"] for c in exact["chapters"]] == ["ch-01"]

    expanded = brief.build_chapter(db_path, chapter_id="ch-02", chapter_gap_hours=1.5)
    assert [clip["photo_id"] for clip in expanded["clips"]] == [2]
    assert expanded["chapter_gap_hours"] == 1.5
    assert expanded["scope"] == "usable"


def test_chapter_ids_beyond_99(tmp_path: Path) -> None:
    db_path = tmp_path / "many-chapters.sqlite"
    with store.connect(db_path) as db:
        _ensure_v20(db)
        for index in range(101):
            hour = index % 24
            day = 1 + index // 24
            _insert_photo(
                db,
                index + 1,
                taken_local=f"2026-06-{day:02d}T{hour:02d}:00:00",
            )
    data = brief.build_brief(db_path, chapter_gap_hours=0.5, reps=0)
    ids = [c["chapter_id"] for c in data["chapters"]]
    assert len(ids) == 101
    assert ids[0] == "ch-01"
    assert ids[99] == "ch-100"
    assert ids[100] == "ch-101"


def test_chapter_places_with_and_without_place_index(tmp_path: Path) -> None:
    db_path = tmp_path / "places.sqlite"
    with store.connect(db_path) as db:
        _ensure_v20(db)
        _insert_photo(db, 1, taken_local="2026-06-18T09:00:00")
        _place(db, 1, "三亚")
        _insert_photo(db, 2, taken_local="2026-06-18T10:00:00")
        _place(db, 2, "三亚")
        _insert_photo(db, 3, taken_local="2026-06-18T11:00:00")
        _place(db, 3, "海口")
        _insert_photo(
            db,
            4,
            taken_local="2026-06-18T12:00:00",
            media_kind="video",
            duration_ms=5_000,
        )
        _place(db, 4, "三亚")
        _insert_photo(db, 5, taken_local="2026-06-18T13:00:00")

    data = brief.build_brief(db_path, reps=0)
    chapter = data["chapters"][0]
    assert chapter["primary_place"] == "三亚"
    assert chapter["secondary_places"] == ["海口"]
    assert chapter["place_counts"] == [
        {"place_name": "三亚", "total": 3, "photos": 2, "videos": 1},
        {"place_name": "海口", "total": 1, "photos": 1, "videos": 0},
    ]
    assert data["places"] == [
        {
            "place_name": "三亚",
            "total": 3,
            "photos": 2,
            "videos": 1,
            "representatives": [],
        },
        {
            "place_name": "海口",
            "total": 1,
            "photos": 1,
            "videos": 0,
            "representatives": [],
        },
    ]
    assert data["index_coverage"]["places"] == {"total": 5, "indexed": 4, "ratio": 0.8}

    raw = sqlite3.connect(db_path)
    try:
        raw.execute("DROP TABLE photo_place")
        raw.commit()
    finally:
        raw.close()

    degraded = brief.build_brief(db_path, reps=0)
    degraded_chapter = degraded["chapters"][0]
    assert degraded_chapter["chapter_id"] == "ch-01"
    assert degraded_chapter["counts"]["total"] == 5
    assert degraded_chapter["primary_place"] is None
    assert degraded_chapter["secondary_places"] == []
    assert degraded_chapter["place_counts"] == []
    assert degraded["places"] == []
    assert degraded["totals"]["places"] == 0
    assert degraded["index_coverage"]["places"] == {
        "total": 5,
        "indexed": 0,
        "ratio": 0.0,
    }


def test_macro_payload_shape_and_index_coverage(tmp_path: Path) -> None:
    db_path = tmp_path / "coverage.sqlite"
    with store.connect(db_path) as db:
        _ensure_v20(db)
        _insert_photo(db, 1, taken_local="2026-06-18T09:00:00", width=4000, height=3000)
        _place(db, 1, "三亚")
        _add_embedding(db, 1)
        _add_caption(db, 1, tags=["海边"], scene="海边", model_kind="vlm-a")
        _add_object(db, 1, "boat", "船", 0.9)
        _add_object(db, 1, "cat", "猫", 0.8)
        _add_cluster(db, 1, "妈妈")
        _add_face(db, 1, 1)

        _insert_photo(db, 2, taken_local="2026-06-18T10:00:00", width=4000, height=3000)
        _add_embedding(db, 2, "dinov2-small/1")
        _add_cluster(db, 2, "")
        _add_face(db, 2, 2)

        _insert_photo(
            db,
            3,
            taken_local="2026-06-18T11:00:00",
            width=1920,
            height=1080,
            media_kind="video",
            duration_ms=8_000,
        )
        _add_video_frame(db, 3, 0)
        _add_video_frame(db, 3, 1_000)
        _add_video_frame(db, 3, 2_000, "dinov2-small/1")
        _add_caption(db, 3, tags=["海边"], scene="", model_kind="vlm-b")

    data = brief.build_brief(db_path)
    assert set(data) == {
        "scope",
        "chapter_gap_hours",
        "top_k",
        "reps",
        "overview",
        "index_coverage",
        "totals",
        "chapters",
        "places",
        "persons",
        "technical",
        "themes",
    }
    assert data["scope"] == "usable"
    assert data["chapter_gap_hours"] == 6.0
    assert data["top_k"] == 10
    assert data["reps"] == 3

    coverage = data["index_coverage"]
    assert coverage["places"] == {"total": 3, "indexed": 1, "ratio": 0.333}
    assert coverage["semantic"] == {
        "kind": semantic.SIGLIP2_KIND,
        "photos": {"total": 2, "indexed": 1, "ratio": 0.5},
        "videos": {"total": 1, "indexed": 1, "ratio": 1.0},
        "video_frames": 2,
    }
    assert coverage["persons"] == {
        "total": 2,
        "indexed": 2,
        "ratio": 1.0,
        "faces": 2,
        "clusters": 2,
        "named_clusters": 1,
        "unnamed_clusters": 1,
    }
    assert coverage["objects"] == {
        "total": 2,
        "indexed": 1,
        "ratio": 0.5,
        "objects": 2,
    }
    assert coverage["captions"] == {
        "total": 3,
        "indexed": 2,
        "ratio": 0.667,
        "photos": {"total": 2, "indexed": 1, "ratio": 0.5},
        "videos": {"total": 1, "indexed": 1, "ratio": 1.0},
        "models": ["vlm-a", "vlm-b"],
    }


def test_missing_optional_index_tables_degrade_to_zero_coverage(tmp_path: Path) -> None:
    db_path = _make_minimal_db(tmp_path / "bare.sqlite")
    conn = sqlite3.connect(db_path)
    try:
        _insert_photo(conn, 1, taken_local="2026-06-18T09:00:00", width=4000, height=3000)
        _insert_photo(conn, 2, taken_local="2026-06-18T10:00:00", width=4000, height=3000)
        conn.commit()
    finally:
        conn.close()

    data = brief.build_brief(db_path, reps=0)
    coverage = data["index_coverage"]
    assert coverage["places"] == {"total": 2, "indexed": 0, "ratio": 0.0}
    assert coverage["semantic"] == {
        "kind": semantic.SIGLIP2_KIND,
        "photos": {"total": 2, "indexed": 0, "ratio": 0.0},
        "videos": {"total": 0, "indexed": 0, "ratio": None},
        "video_frames": 0,
    }
    assert coverage["persons"] == {
        "total": 2,
        "indexed": 0,
        "ratio": 0.0,
        "faces": 0,
        "clusters": 0,
        "named_clusters": 0,
        "unnamed_clusters": 0,
    }
    assert coverage["objects"] == {
        "total": 2,
        "indexed": 0,
        "ratio": 0.0,
        "objects": 0,
    }
    assert coverage["captions"] == {
        "total": 2,
        "indexed": 0,
        "ratio": 0.0,
        "photos": {"total": 2, "indexed": 0, "ratio": 0.0},
        "videos": {"total": 0, "indexed": 0, "ratio": None},
        "models": [],
    }
    assert data["places"] == []
    assert data["persons"] == []
    assert data["themes"] == []
    assert len(data["chapters"]) == 1


def test_top_k_reps_and_totals(tmp_path: Path) -> None:
    db_path = tmp_path / "topk.sqlite"
    times = [
        "2026-06-18T09:00:00",
        "2026-06-18T16:00:00",
        "2026-06-18T23:00:00",
        "2026-06-19T06:00:00",
        "2026-06-19T13:00:00",
    ]
    with store.connect(db_path) as db:
        _ensure_v20(db)
        for index, taken in enumerate(times, start=1):
            _insert_photo(db, index, taken_local=taken)
        for photo_id, place_name in ((1, "A"), (2, "B"), (3, "C"), (4, "D"), (5, "A")):
            _place(db, photo_id, place_name)
        for index, name in enumerate(("Alice", "Bob", "Cara", "Dan"), start=1):
            _add_cluster(db, index, name)
            _add_face(db, index, index)
        for index, tag in enumerate(("t1", "t2", "t3", "t4"), start=1):
            _add_caption(db, index, tags=[tag], scene="")

    data = brief.build_brief(db_path, top_k=2, reps=0)
    assert data["totals"] == {"chapters": 5, "places": 4, "persons": 4, "themes": 4}
    assert len(data["chapters"]) == 5
    assert len(data["places"]) == 2
    assert len(data["persons"]) == 2
    assert len(data["themes"]) == 2
    assert [entry["place_name"] for entry in data["places"]] == ["A", "B"]
    assert [entry["name"] for entry in data["persons"]] == ["Alice", "Bob"]
    assert [entry["theme"] for entry in data["themes"]] == ["t1", "t2"]
    for entry in data["places"] + data["persons"] + data["themes"]:
        assert entry["representatives"] == []
    for chapter in data["chapters"]:
        assert chapter["representatives"] == []


def test_persons_unnamed_clusters_fill_top_k(tmp_path: Path) -> None:
    db_path = tmp_path / "persons.sqlite"
    with store.connect(db_path) as db:
        _ensure_v20(db)
        for photo_id in range(1, 7):
            _insert_photo(db, photo_id, taken_local=f"2026-06-18T09:0{photo_id}:00")
        _add_cluster(db, 1, "Bob")
        _add_cluster(db, 2, "Alice")
        _add_cluster(db, 3, "")
        _add_cluster(db, 4, "   ")
        _add_face(db, 1, 1)
        _add_face(db, 2, 1)
        _add_face(db, 3, 2)
        _add_face(db, 4, 2)
        _add_face(db, 5, 3)
        _add_face(db, 6, 3)
        _add_face(db, 6, 4)

    top3 = brief.build_brief(db_path, top_k=3, reps=0)
    assert top3["totals"]["persons"] == 4
    assert top3["index_coverage"]["persons"]["clusters"] == 4
    assert top3["index_coverage"]["persons"]["named_clusters"] == 2
    assert top3["index_coverage"]["persons"]["unnamed_clusters"] == 2
    assert [(p["cluster_id"], p["name"], p["total"]) for p in top3["persons"]] == [
        (2, "Alice", 2),
        (1, "Bob", 2),
        (3, "", 2),
    ]

    full = brief.build_brief(db_path, top_k=10, reps=0)
    assert [(p["cluster_id"], p["name"], p["total"]) for p in full["persons"]] == [
        (2, "Alice", 2),
        (1, "Bob", 2),
        (3, "", 2),
        (4, "", 1),
    ]


def test_representatives_objective_priority_and_time_spread(tmp_path: Path) -> None:
    db_path = tmp_path / "reps.sqlite"
    with store.connect(db_path) as db:
        _ensure_v20(db)
        for photo_id in range(1, 10):
            _insert_photo(
                db,
                photo_id,
                taken_local=f"2026-06-18T09:0{photo_id}:00",
                width=4000,
                height=3000,
            )
        _add_rate_run(db, signals.Cutoffs())
        _mark(db, 1, "star")
        _add_score(db, 1, "sharpness", 10.0)
        _mark(db, 4, "star")
        _mark(db, 5, "lock")
        _add_score(db, 5, "highlight_clip", 5.0)
        _add_score(db, 7, "shadow_clip", 10.0)

    data = brief.build_brief(db_path, reps=3)
    chapter = data["chapters"][0]
    reps = chapter["representatives"]
    assert [rep["photo_id"] for rep in reps] == [1, 5, 8]
    assert reps[0]["marks"] == ["star"]
    assert reps[0]["signals"][0]["tag"] == "blur"
    assert reps[1]["marks"] == ["lock"]
    assert reps[1]["signals"][0]["tag"] == "overexposed"
    assert reps[2]["marks"] == []
    assert reps[2]["signals"] == []


def test_representatives_use_rate_run_cutoffs_only(tmp_path: Path) -> None:
    db_path = tmp_path / "cutoffs.sqlite"
    with store.connect(db_path) as db:
        _ensure_v20(db)
        _insert_photo(db, 1, taken_local="2026-06-18T09:00:00")
        _insert_photo(db, 2, taken_local="2026-06-18T09:01:00")
        _add_rate_run(db, signals.Cutoffs())
        _add_score(db, 1, "sharpness", 30.0)
        _add_score(db, 2, "sharpness", 50.0)

    first = brief.build_brief(db_path, reps=1)
    first_reps = first["chapters"][0]["representatives"]
    assert [rep["photo_id"] for rep in first_reps] == [2]
    first_clips = brief.build_chapter(db_path, chapter_id="ch-01")["clips"]
    by_id = {clip["photo_id"]: clip for clip in first_clips}
    assert by_id[1]["signals"][0]["signal"] == "sharpness"
    assert by_id[2]["signals"] == []

    raw = sqlite3.connect(db_path)
    try:
        _add_rate_run(
            raw,
            signals.Cutoffs(sharpness=20.0, highlight_clip=2.0, shadow_clip=5.0),
        )
        raw.commit()
    finally:
        raw.close()

    second = brief.build_brief(db_path, reps=1)
    assert [rep["photo_id"] for rep in second["chapters"][0]["representatives"]] == [1]
    second_clips = brief.build_chapter(db_path, chapter_id="ch-01")["clips"]
    assert all(clip["signals"] == [] for clip in second_clips)

    raw = sqlite3.connect(db_path)
    try:
        raw.execute("DELETE FROM rate_run")
        raw.commit()
    finally:
        raw.close()

    third = brief.build_brief(db_path, reps=1)
    assert [rep["photo_id"] for rep in third["chapters"][0]["representatives"]] == [1]
    third_clips = brief.build_chapter(db_path, chapter_id="ch-01")["clips"]
    assert all(clip["signals"] == [] for clip in third_clips)


def test_video_pointer_includes_trim_and_tech_fields(tmp_path: Path) -> None:
    db_path = tmp_path / "video-pointer.sqlite"
    with store.connect(db_path) as db:
        _ensure_v20(db)
        _insert_photo(
            db,
            1,
            taken_local="2026-06-18T09:00:00",
            width=3840,
            height=2160,
            media_kind="video",
            duration_ms=12_500,
            video_codec="hevc",
            fps=59.94,
            hdr_format="hlg",
            has_audio=1,
        )
        _add_trim(db, 1, 2_000, 7_500)
        _mark(db, 1, "star")
        _decide(db, 1, "keep")
        _insert_photo(
            db,
            2,
            taken_local="2026-06-18T09:01:00",
            width=1920,
            height=1080,
            media_kind="video",
            duration_ms=5_000,
        )
        _add_trim(db, 2, 2_000, 8_000)
        _insert_photo(
            db, 3, taken_local="2026-06-18T09:02:00", width=1000, height=2000
        )

    chapter_data = brief.build_chapter(db_path, chapter_id="ch-01")
    clips = chapter_data["clips"]
    assert isinstance(clips, list)
    v1, v2, photo = clips
    assert v1["orientation"] == "landscape"
    assert v1["video_codec"] == "hevc"
    assert v1["fps"] == 59.94
    assert v1["hdr_format"] == "hlg"
    assert v1["has_audio"] is True
    assert v1["duration_ms"] == 12_500
    assert v1["trim"] == {"start_ms": 2_000, "end_ms": 7_500}
    assert v1["net_duration_ms"] == 5_500
    assert v1["decision"] == "keep"
    assert v1["marks"] == ["star"]
    assert v1["signals"] == []

    assert v2["video_codec"] is None
    assert v2["fps"] is None
    assert v2["hdr_format"] is None
    assert v2["has_audio"] is None
    assert v2["duration_ms"] == 5_000
    assert v2["trim"] is None
    assert v2["net_duration_ms"] == 5_000

    assert photo["media_kind"] == "photo"
    assert photo["orientation"] == "portrait"
    assert photo["duration_ms"] is None
    assert photo["trim"] is None
    assert photo["net_duration_ms"] is None

    macro = brief.build_brief(db_path, reps=3)
    chapter_reps = macro["chapters"][0]["representatives"]
    assert [rep["photo_id"] for rep in chapter_reps] == [1, 2, 3]
    assert chapter_reps[0] == {
        key: v1[key]
        for key in (
            "photo_id",
            "path",
            "media_kind",
            "taken_local",
            "width",
            "height",
            "orientation",
            "video_codec",
            "fps",
            "hdr_format",
            "has_audio",
            "duration_ms",
            "trim",
            "net_duration_ms",
            "decision",
            "marks",
            "signals",
        )
    }


def test_hdr_format_normative_values_and_unknown_bucket(tmp_path: Path) -> None:
    db_path = _make_minimal_db(tmp_path / "hdr.sqlite")
    conn = sqlite3.connect(db_path)
    try:
        formats = ["dovi", "hlg", "pq", "sdr", "DOLBY", None]
        for index, hdr in enumerate(formats, start=1):
            _insert_photo(
                conn,
                index,
                taken_local=f"2026-06-18T09:0{index}:00",
                width=1920,
                height=1080,
                media_kind="video",
                duration_ms=5_000,
                hdr_format=hdr,
            )
        conn.commit()
    finally:
        conn.close()

    data = brief.build_brief(db_path, reps=0)
    technical = data["technical"]
    assert technical["hdr_format"] == {
        "sdr": 1,
        "hlg": 1,
        "pq": 1,
        "dovi": 1,
        "unknown": 2,
    }
    clips = brief.build_chapter(db_path, chapter_id="ch-01", limit=10)["clips"]
    hdr_by_id = {clip["photo_id"]: clip["hdr_format"] for clip in clips}
    assert hdr_by_id == {
        1: "dovi",
        2: "hlg",
        3: "pq",
        4: "sdr",
        5: None,
        6: None,
    }


def test_technical_distributions_and_net_duration(tmp_path: Path) -> None:
    db_path = _make_minimal_db(tmp_path / "technical.sqlite", with_trim=True)
    conn = sqlite3.connect(db_path)
    try:
        _insert_photo(
            conn, 1, taken_local="2026-06-18T09:00:00", width=4000, height=3000
        )
        _insert_photo(
            conn, 2, taken_local="2026-06-18T09:01:00", width=1080, height=1920
        )
        _insert_photo(
            conn, 3, taken_local="2026-06-18T09:02:00", width=1280, height=1280
        )
        _insert_photo(conn, 4, taken_local="2026-06-18T09:03:00")
        _insert_photo(
            conn, 5, taken_local="2026-06-18T09:04:00", width=1000, height=800
        )
        _insert_photo(
            conn,
            6,
            taken_local="2026-06-18T09:05:00",
            width=3840,
            height=2160,
            media_kind="video",
            duration_ms=10_000,
            video_codec="hevc",
            fps=60.0,
            hdr_format="hlg",
            has_audio=1,
        )
        _add_trim(conn, 6, 2_000, 7_000)
        _insert_photo(
            conn,
            7,
            taken_local="2026-06-18T09:06:00",
            width=1920,
            height=1080,
            media_kind="video",
            duration_ms=5_000,
            video_codec="H264",
            fps=24.0,
            hdr_format="sdr",
            has_audio=0,
        )
        _insert_photo(
            conn,
            8,
            taken_local="2026-06-18T09:07:00",
            width=1280,
            height=720,
            media_kind="video",
            duration_ms=None,
            fps=30.0,
            hdr_format="dovi",
            has_audio=None,
        )
        _insert_photo(
            conn,
            9,
            taken_local="2026-06-18T09:08:00",
            width=640,
            height=480,
            media_kind="video",
            duration_ms=3_000,
            fps=23.976,
            hdr_format="pq",
            has_audio=1,
        )
        _add_trim(conn, 9, 0, 5_000)
        _insert_photo(
            conn,
            10,
            taken_local="2026-06-18T09:09:00",
            width=640,
            height=480,
            media_kind="video",
            duration_ms=4_000,
            video_codec="vp9",
            fps=None,
            hdr_format=None,
            has_audio=None,
        )
        conn.commit()
    finally:
        conn.close()

    data = brief.build_brief(db_path, reps=0)
    technical = data["technical"]
    assert technical["counts"] == {"total": 10, "photos": 5, "videos": 5}
    assert technical["orientation"] == {
        "landscape": 7,
        "portrait": 1,
        "square": 1,
        "unknown": 1,
    }
    assert technical["resolution"] == {
        "4k_plus": 2,
        "1080p_plus": 2,
        "720p_plus": 2,
        "below_720p": 3,
        "unknown": 1,
    }
    assert technical["fps"] == {
        "lt_24": 1,
        "24_30": 1,
        "30_60": 1,
        "gte_60": 1,
        "unknown": 1,
    }
    assert technical["codec"] == {
        "unknown": 2,
        "hevc": 1,
        "h264": 1,
        "vp9": 1,
    }
    assert technical["hdr_format"] == {
        "sdr": 1,
        "hlg": 1,
        "pq": 1,
        "dovi": 1,
        "unknown": 1,
    }
    assert technical["has_audio"] == {
        "with_audio": 2,
        "silent": 1,
        "unknown": 2,
    }
    assert technical["duration"] == {
        "videos": 5,
        "total_ms": 22_000,
        "net_ms": 17_000,
        "trimmed_videos": 1,
        "trim_saved_ms": 5_000,
        "unknown_duration_videos": 1,
    }


def test_themes_aggregate_caption_and_objects(tmp_path: Path) -> None:
    db_path = tmp_path / "themes.sqlite"
    with store.connect(db_path) as db:
        _ensure_v20(db)
        for photo_id in range(1, 5):
            _insert_photo(db, photo_id, taken_local=f"2026-06-18T09:0{photo_id}:00")
        _add_caption(db, 1, tags=["Beach", "beach", " 海边 "], scene="beach")
        _add_object(db, 1, "boat", "船", 0.9)
        _add_object(db, 1, "cat", "猫", 0.8)
        _add_caption(db, 2, tags=["beach"], scene="")
        _add_object(db, 2, "boat", "船", 0.9)
        _add_caption(db, 3, tags=[], scene=" 海边 ")
        _add_object(db, 3, "Dog", " ", 0.7)
        _add_object(db, 4, "cat", "猫", 0.8)

    data = brief.build_brief(db_path, top_k=10, reps=2)
    assert data["totals"]["themes"] == 5
    themes = {entry["theme"]: entry for entry in data["themes"]}
    assert set(themes) == {"beach", "海边", "船", "猫", "dog"}
    assert (themes["beach"]["total"], themes["beach"]["caption"]) == (2, 2)
    assert themes["beach"]["object"] == 0
    assert themes["海边"]["total"] == 2
    assert themes["海边"]["caption"] == 2
    assert (themes["船"]["total"], themes["船"]["caption"], themes["船"]["object"]) == (
        2,
        0,
        2,
    )
    assert (themes["猫"]["total"], themes["猫"]["object"]) == (2, 2)
    assert (themes["dog"]["total"], themes["dog"]["object"]) == (1, 1)
    ordered = [
        (-entry["total"], entry["theme"]) for entry in data["themes"]
    ]
    assert ordered == sorted(ordered)
    beach_reps = themes["beach"]["representatives"]
    assert [rep["photo_id"] for rep in beach_reps] == [1, 2]

    raw = sqlite3.connect(db_path)
    try:
        raw.execute("DROP TABLE photo_caption")
        raw.execute("DROP TABLE photo_object")
        raw.commit()
    finally:
        raw.close()

    degraded = brief.build_brief(db_path, reps=0)
    assert degraded["themes"] == []
    assert degraded["totals"]["themes"] == 0
    assert degraded["index_coverage"]["captions"]["total"] == 4
    assert degraded["index_coverage"]["captions"]["indexed"] == 0
    assert degraded["index_coverage"]["captions"]["ratio"] == 0.0
    assert degraded["index_coverage"]["objects"]["total"] == 4
    assert degraded["index_coverage"]["objects"]["indexed"] == 0
    assert degraded["index_coverage"]["objects"]["ratio"] == 0.0


def test_chapter_expansion_filters_and_clip_payload(tmp_path: Path) -> None:
    db_path = tmp_path / "expansion.sqlite"
    with store.connect(db_path) as db:
        _ensure_v20(db)
        _insert_photo(
            db, 1, taken_local="2026-06-18T09:00:00", width=4000, height=3000
        )
        _place(db, 1, "三亚")
        _mark(db, 1, "star")
        _decide(db, 1, "keep")
        _add_rate_run(db, signals.Cutoffs())
        _add_score(db, 1, "sharpness", 10.0)
        _add_caption(
            db,
            1,
            tags=["海边", "日落"],
            scene="海边",
            summary="海边日落",
            ocr_text="OCR",
        )
        _add_cluster(db, 1, "妈妈")
        _add_face(db, 1, 1)
        _add_face(db, 1, 1)
        _add_object(db, 1, "boat", "船", 0.80)
        _add_object(db, 1, "boat", "船", 0.95)
        _add_object(db, 1, "cat", "", 0.90)

        _insert_photo(
            db, 2, taken_local="2026-06-18T09:01:00", width=3000, height=4000
        )
        _place(db, 2, "海口")
        _add_cluster(db, 2, "")
        _add_face(db, 2, 2)

        _insert_photo(
            db,
            3,
            taken_local="2026-06-18T09:02:00",
            width=1920,
            height=1080,
            media_kind="video",
            duration_ms=12_000,
            video_codec="hevc",
            fps=30.0,
            hdr_format="sdr",
            has_audio=0,
        )
        _add_trim(db, 3, 1_000, 4_000)
        _mark(db, 3, "star")

        _insert_photo(
            db,
            4,
            taken_local="2026-06-18T09:03:00",
            width=1920,
            height=1080,
            media_kind="video",
            duration_ms=8_000,
            video_codec="h264",
            fps=24.0,
            hdr_format="pq",
            has_audio=1,
        )

    data = brief.build_chapter(db_path, chapter_id="ch-01")
    assert set(data) == {
        "chapter_id",
        "scope",
        "chapter_gap_hours",
        "chapter",
        "filters",
        "total",
        "returned",
        "truncated",
        "clips",
    }
    assert data["chapter_id"] == "ch-01"
    assert data["scope"] == "usable"
    assert data["chapter_gap_hours"] == 6.0
    assert data["filters"] == {"media": "all", "starred_only": False, "limit": 100}
    assert data["total"] == 4
    assert data["returned"] == 4
    assert data["truncated"] is False
    chapter = data["chapter"]
    assert set(chapter) == {
        "chapter_id",
        "start_local",
        "end_local",
        "counts",
        "primary_place",
        "secondary_places",
        "place_counts",
    }
    assert chapter["counts"] == {"total": 4, "photos": 2, "videos": 2}
    assert chapter["primary_place"] == "三亚"
    assert chapter["secondary_places"] == ["海口"]

    clips = data["clips"]
    assert [clip["photo_id"] for clip in clips] == [1, 2, 3, 4]
    clip1 = clips[0]
    assert clip1["path"] == "/photos/1.JPG"
    assert clip1["media_kind"] == "photo"
    assert clip1["width"] == 4000
    assert clip1["height"] == 3000
    assert clip1["orientation"] == "landscape"
    assert clip1["duration_ms"] is None
    assert clip1["trim"] is None
    assert clip1["net_duration_ms"] is None
    assert clip1["decision"] == "keep"
    assert clip1["marks"] == ["star"]
    assert clip1["signals"] == [
        {"signal": "sharpness", "value": 10.0, "tag": "blur", "verdict": None}
    ]
    assert clip1["place_name"] == "三亚"
    assert clip1["caption"] == {
        "summary": "海边日落",
        "tags": ["海边", "日落"],
        "scene": "海边",
        "ocr_text": "OCR",
    }
    assert clip1["objects"] == [
        {"label": "boat", "label_zh": "船", "confidence": 0.95},
        {"label": "cat", "label_zh": "", "confidence": 0.9},
    ]
    assert clip1["persons"] == ["妈妈"]

    clip2 = clips[1]
    assert clip2["place_name"] == "海口"
    assert clip2["caption"] is None
    assert clip2["objects"] == []
    assert clip2["persons"] == []
    assert clip2["decision"] is None
    assert clip2["marks"] == []

    clip3 = clips[2]
    assert clip3["duration_ms"] == 12_000
    assert clip3["trim"] == {"start_ms": 1_000, "end_ms": 4_000}
    assert clip3["net_duration_ms"] == 3_000
    assert clip3["has_audio"] is False
    assert clip3["hdr_format"] == "sdr"
    assert clip3["marks"] == ["star"]

    clip4 = clips[3]
    assert clip4["has_audio"] is True
    assert clip4["hdr_format"] == "pq"

    videos = brief.build_chapter(db_path, chapter_id="ch-01", media="video")
    assert videos["filters"]["media"] == "video"
    assert videos["total"] == 2
    assert [clip["photo_id"] for clip in videos["clips"]] == [3, 4]

    photos = brief.build_chapter(db_path, chapter_id="ch-01", media="photo")
    assert [clip["photo_id"] for clip in photos["clips"]] == [1, 2]

    starred = brief.build_chapter(db_path, chapter_id="ch-01", starred_only=True)
    assert starred["filters"]["starred_only"] is True
    assert starred["total"] == 2
    assert [clip["photo_id"] for clip in starred["clips"]] == [1, 3]

    starred_photos = brief.build_chapter(
        db_path, chapter_id="ch-01", media="photo", starred_only=True
    )
    assert starred_photos["total"] == 1
    assert [clip["photo_id"] for clip in starred_photos["clips"]] == [1]

    limited = brief.build_chapter(db_path, chapter_id="ch-01", limit=1)
    assert limited["total"] == 4
    assert limited["returned"] == 1
    assert limited["truncated"] is True
    assert [clip["photo_id"] for clip in limited["clips"]] == [1]

    limited_video = brief.build_chapter(
        db_path, chapter_id="ch-01", media="video", limit=1
    )
    assert limited_video["total"] == 2
    assert limited_video["returned"] == 1
    assert limited_video["truncated"] is True
    assert [clip["photo_id"] for clip in limited_video["clips"]] == [3]


def test_chapter_expansion_scope_all_matches_macro(tmp_path: Path) -> None:
    db_path = tmp_path / "chapter-scope.sqlite"
    with store.connect(db_path) as db:
        _ensure_v20(db)
        _insert_photo(db, 1, taken_local="2026-06-18T09:00:00")
        _insert_photo(db, 2, taken_local="2026-06-18T09:01:00")
        _decide(db, 2, "drop")
        _insert_photo(
            db,
            3,
            taken_local="2026-06-18T09:02:00",
            missing_at="2026-06-19T00:00:00",
        )
        _insert_photo(db, 4, taken_local="2026-06-18T09:03:00")
        _quarantine(db, 4)

    usable_macro = brief.build_brief(db_path, scope="usable", reps=0)
    all_macro = brief.build_brief(db_path, scope="all", reps=0)
    assert [c["chapter_id"] for c in usable_macro["chapters"]] == ["ch-01"]
    assert [c["chapter_id"] for c in all_macro["chapters"]] == ["ch-01"]
    assert usable_macro["chapters"][0]["counts"]["total"] == 1
    assert all_macro["chapters"][0]["counts"]["total"] == 3

    usable_chapter = brief.build_chapter(
        db_path, chapter_id="ch-01", scope="usable"
    )
    assert usable_chapter["scope"] == "usable"
    assert usable_chapter["chapter_gap_hours"] == 6.0
    assert usable_chapter["total"] == 1
    assert [clip["photo_id"] for clip in usable_chapter["clips"]] == [1]

    all_chapter = brief.build_chapter(db_path, chapter_id="ch-01", scope="all")
    assert all_chapter["scope"] == "all"
    assert all_chapter["chapter_gap_hours"] == 6.0
    assert all_chapter["chapter"]["counts"]["total"] == 3
    assert all_chapter["total"] == 3
    assert [clip["photo_id"] for clip in all_chapter["clips"]] == [1, 2, 4]


def test_unknown_chapter_raises_not_found(tmp_path: Path) -> None:
    db_path = tmp_path / "unknown.sqlite"
    with store.connect(db_path) as db:
        _ensure_v20(db)
        _insert_photo(db, 1, taken_local="2026-06-18T09:00:00")
    with pytest.raises(brief.BriefNotFoundError):
        brief.build_chapter(db_path, chapter_id="ch-99")
    with pytest.raises(brief.BriefNotFoundError):
        brief.build_chapter(db_path, chapter_id="undated")


def test_missing_or_unusable_database_raises_clear_errors(tmp_path: Path) -> None:
    missing = tmp_path / "missing.sqlite"
    with pytest.raises(brief.BriefNotFoundError):
        brief.build_brief(missing)
    assert not missing.exists()

    bad_schema = tmp_path / "bad-schema.sqlite"
    conn = sqlite3.connect(bad_schema)
    try:
        conn.execute("CREATE TABLE other (id INTEGER)")
        conn.commit()
    finally:
        conn.close()
    with pytest.raises(brief.BriefDatabaseError, match="photo"):
        brief.build_brief(bad_schema)

    corrupt = tmp_path / "corrupt.sqlite"
    corrupt.write_bytes(b"this is not a sqlite database")
    with pytest.raises(brief.BriefDatabaseError):
        brief.build_brief(corrupt)


def _db_state(db_path: Path) -> tuple[str, int, int, int, list[str], list[str], dict[str, int]]:
    digest = hashlib.sha256(db_path.read_bytes()).hexdigest()
    stat = db_path.stat()
    conn = sqlite3.connect(db_path)
    try:
        version_row = conn.execute("PRAGMA user_version").fetchone()
        assert version_row is not None
        version = int(version_row[0])
        tables = sorted(
            str(row[0])
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        )
        columns = [
            str(row[1]) for row in conn.execute("PRAGMA table_info(photo)")
        ]
        counts: dict[str, int] = {}
        for table in ("photo", "photo_mark", "decision", "photo_place"):
            if table in tables:
                row = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()
                assert row is not None
                counts[table] = int(row[0])
    finally:
        conn.close()
    return digest, stat.st_mtime_ns, stat.st_size, version, tables, columns, counts


def test_brief_is_strictly_readonly_and_tolerates_v19_schema(tmp_path: Path) -> None:
    roster = tmp_path / "ro"
    roster.mkdir()
    db_path = roster / "v19.sqlite"
    with store.connect(db_path) as db:
        _ensure_v20(db)
        _insert_photo(
            db,
            1,
            taken_local="2026-06-18T09:00:00",
            width=4000,
            height=3000,
            fps=30.0,
            hdr_format="hlg",
            has_audio=1,
        )
        _place(db, 1, "三亚")
        _mark(db, 1, "star")
        _decide(db, 1, "keep")
        _insert_photo(
            db,
            2,
            taken_local="2026-06-18T09:01:00",
            width=1920,
            height=1080,
            media_kind="video",
            duration_ms=5_000,
            video_codec="hevc",
            fps=59.94,
            hdr_format="pq",
            has_audio=0,
        )
        cols = {str(row[1]) for row in db.execute("PRAGMA table_info(photo)")}
        for column in ("fps", "hdr_format", "has_audio"):
            if column in cols:
                db.execute(f"ALTER TABLE photo DROP COLUMN {column}")
        db.execute("PRAGMA user_version = 19")

    before = _db_state(db_path)
    assert before[3] == 19
    assert "fps" not in before[5]
    assert "hdr_format" not in before[5]
    assert "has_audio" not in before[5]
    files_before = sorted(path.name for path in roster.iterdir())
    assert files_before == ["v19.sqlite"]

    data = brief.build_brief(db_path, reps=2)
    chapter = brief.build_chapter(db_path, chapter_id="ch-01")

    after = _db_state(db_path)
    files_after = sorted(path.name for path in roster.iterdir())
    assert after == before
    assert files_after == files_before
    assert not (roster / "v19.sqlite-wal").exists()
    assert not (roster / "v19.sqlite-shm").exists()

    technical = data["technical"]
    assert technical["hdr_format"] == {
        "sdr": 0,
        "hlg": 0,
        "pq": 0,
        "dovi": 0,
        "unknown": 1,
    }
    assert technical["fps"]["unknown"] == 1
    assert technical["has_audio"] == {
        "with_audio": 0,
        "silent": 0,
        "unknown": 1,
    }
    clip = chapter["clips"][0]
    assert clip["photo_id"] == 1
    assert clip["fps"] is None
    assert clip["hdr_format"] is None
    assert clip["has_audio"] is None
    assert clip["signals"] == []
    video_clip = chapter["clips"][1]
    assert video_clip["media_kind"] == "video"
    assert video_clip["duration_ms"] == 5_000
    assert video_clip["net_duration_ms"] == 5_000
    assert video_clip["fps"] is None
    assert video_clip["hdr_format"] is None
    assert video_clip["has_audio"] is None

def test_sqlite_readonly_uri_encodes_posix_and_special_characters(tmp_path: Path) -> None:
    special = PurePosixPath("/tmp/图 库/#1?x.sqlite")
    assert brief._sqlite_readonly_uri(special) == (
        "file:///tmp/%E5%9B%BE%20%E5%BA%93/%231%3Fx.sqlite?mode=ro"
    )
    assert brief._sqlite_readonly_uri(special, immutable=True) == (
        "file:///tmp/%E5%9B%BE%20%E5%BA%93/%231%3Fx.sqlite"
        "?mode=ro&immutable=1"
    )

    roster = tmp_path / "相册 2026 #1"
    roster.mkdir()
    db_path = _make_minimal_db(roster / "cull library.sqlite")
    assert brief._sqlite_readonly_uri(db_path) == (
        f"{db_path.resolve().as_uri()}?mode=ro"
    )
    assert brief.build_brief(db_path, reps=0)["overview"]["library"]["total"] == 0


def test_sqlite_readonly_uri_handles_windows_drive_and_unc_paths() -> None:
    drive = PureWindowsPath(r"C:\Users\张三\照片 集 #1?\cull.sqlite")
    assert brief._sqlite_readonly_uri(drive) == (
        "file:///C:/Users/%E5%BC%A0%E4%B8%89/"
        "%E7%85%A7%E7%89%87%20%E9%9B%86%20%231%3F/cull.sqlite?mode=ro"
    )
    assert brief._sqlite_readonly_uri(drive, immutable=True) == (
        "file:///C:/Users/%E5%BC%A0%E4%B8%89/"
        "%E7%85%A7%E7%89%87%20%E9%9B%86%20%231%3F/cull.sqlite?mode=ro&immutable=1"
    )

    unc = PureWindowsPath(r"\\server\share\照片 库\cull.sqlite")
    assert brief._sqlite_readonly_uri(unc) == (
        "file://server/share/%E7%85%A7%E7%89%87%20%E5%BA%93/cull.sqlite?mode=ro"
    )


def test_readonly_wal_database_creates_no_wal_or_shm(tmp_path: Path) -> None:
    roster = tmp_path / "wal-ro"
    roster.mkdir()
    db_path = _make_minimal_db(roster / "wal.sqlite")
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("PRAGMA journal_mode = WAL")
        _insert_photo(
            conn,
            1,
            taken_local="2026-06-18T09:00:00",
            width=4000,
            height=3000,
        )
        conn.commit()
    finally:
        conn.close()
    assert sorted(path.name for path in roster.iterdir()) == ["wal.sqlite"]

    data = brief.build_brief(db_path, reps=0)
    assert data["overview"]["scope_count"]["total"] == 1
    assert sorted(path.name for path in roster.iterdir()) == ["wal.sqlite"]

