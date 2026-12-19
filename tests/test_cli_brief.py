"""cull brief CLI 契约单测：JSON 信封、参数校验、章节展开过滤与错误码。"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Sequence
from pathlib import Path

import pytest

from cli_harness import CullRun, json_payload
from cull import semantic, signals, store

_CULL = Callable[[Sequence[str]], CullRun]

_POINTER_KEYS = {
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
}


def _ensure_v20(db: sqlite3.Connection) -> None:
    cols = {str(row[1]) for row in db.execute("PRAGMA table_info(photo)")}
    if "fps" not in cols:
        db.execute("ALTER TABLE photo ADD COLUMN fps REAL")
    if "hdr_format" not in cols:
        db.execute("ALTER TABLE photo ADD COLUMN hdr_format TEXT")
    if "has_audio" not in cols:
        db.execute("ALTER TABLE photo ADD COLUMN has_audio INTEGER")


def _insert_photo(
    db: sqlite3.Connection,
    photo_id: int,
    *,
    taken_local: str | None = "2026-06-18T09:00:00",
    width: int | None = 4000,
    height: int | None = 3000,
    media_kind: str = "photo",
    duration_ms: int | None = None,
    video_codec: str | None = None,
    fps: float | None = None,
    hdr_format: str | None = None,
    has_audio: int | None = None,
    missing_at: str | None = None,
) -> None:
    suffix = ".MOV" if media_kind == "video" else ".JPG"
    db.execute(
        "INSERT INTO photo (id, path, size, mtime_ns, content_hash, indexed_at,"
        " width, height, taken_local, media_kind, duration_ms, video_codec,"
        " fps, hdr_format, has_audio, missing_at)"
        " VALUES (?, ?, 100, 1, ?, '2026-01-01T00:00:00+00:00',"
        " ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            photo_id,
            f"/photos/{photo_id}{suffix}",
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


def _seed_macro_db(root: Path) -> Path:
    db_path = root / ".cull" / "cull.sqlite"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with store.connect(db_path) as db:
        _ensure_v20(db)
        _insert_photo(db, 1, taken_local="2026-06-18T09:00:00")
        _insert_photo(db, 2, taken_local="2026-06-18T09:01:00")
        _insert_photo(
            db,
            3,
            taken_local="2026-06-18T09:02:00",
            width=1920,
            height=1080,
            media_kind="video",
            duration_ms=5_000,
        )
        db.execute(
            "INSERT INTO photo_place"
            " (photo_id, lat, lon, place_name, source, updated_at)"
            " VALUES (1, 0, 0, '三亚', 'gps', 't')"
        )
    return db_path


def _seed_chapter_db(tmp_path: Path) -> Path:
    db_path = tmp_path / "chapter.sqlite"
    with store.connect(db_path) as db:
        _ensure_v20(db)
        _insert_photo(db, 1, taken_local="2026-06-18T09:00:00")
        _mark(db, 1, "star")
        _decide(db, 1, "keep")
        db.execute(
            "INSERT INTO photo_place"
            " (photo_id, lat, lon, place_name, source, updated_at)"
            " VALUES (1, 0, 0, '三亚', 'gps', 't')"
        )
        db.execute(
            "INSERT INTO photo_caption"
            " (photo_id, model_kind, summary, tags, scene, ocr_text,"
            "  search_tokens, computed_at)"
            " VALUES (1, 'vlm', '海边日落', ?, '海边', '', '', 't')",
            (json.dumps(["海边", "日落"], ensure_ascii=False),),
        )
        db.execute(
            "INSERT INTO person_cluster (id, name, photo_count, updated_at)"
            " VALUES (1, '妈妈', 0, 't')"
        )
        db.execute(
            "INSERT INTO face_detection"
            " (photo_id, bbox_json, dim, embedding, cluster_id, det_score,"
            "  model_kind, computed_at)"
            " VALUES (1, '[]', 4, ?, 1, 0.9, 'face', 't')",
            (b"\x00\x00\x00\x00",),
        )
        db.execute(
            "INSERT INTO photo_object"
            " (photo_id, label, label_zh, confidence, bbox_json, model_kind, computed_at)"
            " VALUES (1, 'boat', '船', 0.95, '[]', 'obj', 't')"
        )
        db.execute(
            "INSERT INTO rate_run"
            " (scored_at, algo, cutoffs, photos, computed, reused, unreadable)"
            " VALUES ('t', 'test', ?, 0, 0, 0, 0)",
            (json.dumps(signals.Cutoffs().as_payload()),),
        )
        db.execute(
            "INSERT INTO score (photo_id, signal, value, algo, computed_at)"
            " VALUES (1, 'sharpness', 10.0, ?, 't')",
            (signals.ALGO["sharpness"],),
        )
        _insert_photo(db, 2, taken_local="2026-06-18T09:01:00")
        db.execute(
            "INSERT INTO embedding (photo_id, kind, dim, vec, computed_at)"
            " VALUES (1, ?, 1, ?, 't')",
            (semantic.SIGLIP2_KIND, b"\x00\x00"),
        )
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
        _mark(db, 3, "star")
        db.execute(
            "INSERT INTO video_trim (photo_id, start_ms, end_ms, updated_at)"
            " VALUES (3, 1000, 4000, 't')"
        )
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
        _insert_photo(db, 5, taken_local="2026-06-18T09:04:00")
        _decide(db, 5, "drop")
    return db_path


def test_brief_macro_json_envelope_and_stdout_purity(
    tmp_path: Path, cull: _CULL
) -> None:
    root = tmp_path / "album"
    db_path = _seed_macro_db(root)

    run = cull(["brief", "--db", str(db_path), "--format", "json"])
    assert run.exit_code == 0
    payload = json_payload(run)
    assert set(payload) == {"command", "data", "meta"}
    assert payload["command"] == "brief"
    assert isinstance(payload["meta"]["elapsed_ms"], (int, float))
    data = payload["data"]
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
    assert data["overview"]["scope_count"] == {
        "total": 3,
        "photos": 2,
        "videos": 1,
    }
    assert len(run.stdout.strip().splitlines()) == 1
    assert "brief:" in run.stderr

    top_format = cull(["--format", "json", "brief", "--db", str(db_path)])
    assert top_format.exit_code == 0
    assert json_payload(top_format)["command"] == "brief"
    assert json_payload(top_format)["data"] == data

    by_folder = cull(["brief", "--folder", str(root), "--format", "json"])
    assert by_folder.exit_code == 0
    assert json_payload(by_folder)["data"]["overview"] == data["overview"]

    other_db = tmp_path / "other.sqlite"
    store.connect(other_db).close()
    by_db_priority = cull(
        [
            "brief",
            "--folder",
            str(root),
            "--db",
            str(other_db),
            "--format",
            "json",
        ]
    )
    assert by_db_priority.exit_code == 0
    assert json_payload(by_db_priority)["data"]["overview"]["scope_count"]["total"] == 0

    text_run = cull(["brief", "--db", str(db_path)])
    assert text_run.exit_code == 0
    assert "brief:" in text_run.stdout
    assert "scope=usable" in text_run.stdout
    assert "library:" in text_run.stdout
    assert not text_run.stdout.lstrip().startswith("{")


def test_brief_chapter_expansion_json_filters(tmp_path: Path, cull: _CULL) -> None:
    db_path = _seed_chapter_db(tmp_path)

    run = cull(
        ["brief", "--chapter", "ch-01", "--db", str(db_path), "--format", "json"]
    )
    assert run.exit_code == 0
    payload = json_payload(run)
    assert payload["command"] == "brief"
    data = payload["data"]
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
    assert [clip["photo_id"] for clip in data["clips"]] == [1, 2, 3, 4]
    clip1 = data["clips"][0]
    assert set(clip1) >= _POINTER_KEYS
    assert set(clip1) >= {
        "place_name",
        "caption",
        "objects",
        "persons",
    }
    assert clip1["caption"]["summary"] == "海边日落"
    assert clip1["objects"] == [
        {"label": "boat", "label_zh": "船", "confidence": 0.95}
    ]
    assert clip1["persons"] == ["妈妈"]
    assert clip1["signals"] == [
        {"signal": "sharpness", "value": 10.0, "tag": "blur", "verdict": None}
    ]
    assert clip1["marks"] == ["star"]
    assert clip1["decision"] == "keep"
    clip3 = data["clips"][2]
    assert clip3["trim"] == {"start_ms": 1000, "end_ms": 4000}
    assert clip3["net_duration_ms"] == 3000

    videos = cull(
        [
            "brief",
            "--chapter",
            "ch-01",
            "--media",
            "video",
            "--db",
            str(db_path),
            "--format",
            "json",
        ]
    )
    assert videos.exit_code == 0
    video_data = json_payload(videos)["data"]
    assert video_data["filters"]["media"] == "video"
    assert video_data["total"] == 2
    assert [clip["photo_id"] for clip in video_data["clips"]] == [3, 4]

    starred = cull(
        [
            "brief",
            "--chapter",
            "ch-01",
            "--starred-only",
            "--db",
            str(db_path),
            "--format",
            "json",
        ]
    )
    assert starred.exit_code == 0
    starred_data = json_payload(starred)["data"]
    assert starred_data["filters"]["starred_only"] is True
    assert [clip["photo_id"] for clip in starred_data["clips"]] == [1, 3]

    limited = cull(
        [
            "brief",
            "--chapter",
            "ch-01",
            "--limit",
            "1",
            "--db",
            str(db_path),
            "--format",
            "json",
        ]
    )
    assert limited.exit_code == 0
    limited_data = json_payload(limited)["data"]
    assert limited_data["filters"]["limit"] == 1
    assert limited_data["total"] == 4
    assert limited_data["returned"] == 1
    assert limited_data["truncated"] is True

    combined = cull(
        [
            "brief",
            "--chapter",
            "ch-01",
            "--media",
            "video",
            "--starred-only",
            "--limit",
            "1",
            "--db",
            str(db_path),
            "--format",
            "json",
        ]
    )
    assert combined.exit_code == 0
    combined_data = json_payload(combined)["data"]
    assert combined_data["filters"] == {
        "media": "video",
        "starred_only": True,
        "limit": 1,
    }
    assert combined_data["total"] == 1
    assert combined_data["returned"] == 1
    assert combined_data["truncated"] is False
    assert [clip["photo_id"] for clip in combined_data["clips"]] == [3]

    all_scope = cull(
        [
            "brief",
            "--chapter",
            "ch-01",
            "--scope",
            "all",
            "--db",
            str(db_path),
            "--format",
            "json",
        ]
    )
    assert all_scope.exit_code == 0
    all_scope_data = json_payload(all_scope)["data"]
    assert all_scope_data["scope"] == "all"
    assert all_scope_data["chapter_gap_hours"] == 6.0
    assert all_scope_data["total"] == 5
    assert [clip["photo_id"] for clip in all_scope_data["clips"]] == [1, 2, 3, 4, 5]
    assert all_scope_data["chapter"]["counts"]["total"] == 5

    all_macro = cull(
        ["brief", "--scope", "all", "--db", str(db_path), "--format", "json"]
    )
    assert all_macro.exit_code == 0
    all_macro_data = json_payload(all_macro)["data"]
    assert all_macro_data["scope"] == "all"
    assert all_macro_data["chapters"][0]["chapter_id"] == all_scope_data["chapter_id"]
    assert all_macro_data["chapters"][0]["counts"]["total"] == 5

    custom_gap = cull(
        [
            "brief",
            "--chapter",
            "ch-02",
            "--chapter-gap-hours",
            "0.01",
            "--db",
            str(db_path),
            "--format",
            "json",
        ]
    )
    assert custom_gap.exit_code == 0
    custom_data = json_payload(custom_gap)["data"]
    assert custom_data["chapter_gap_hours"] == 0.01
    assert [clip["photo_id"] for clip in custom_data["clips"]] == [2]

    custom_macro = cull(
        [
            "brief",
            "--chapter-gap-hours",
            "0.01",
            "--db",
            str(db_path),
            "--format",
            "json",
        ]
    )
    assert custom_macro.exit_code == 0
    macro_data = json_payload(custom_macro)["data"]
    assert len(macro_data["chapters"]) == 4
    assert [c["chapter_id"] for c in macro_data["chapters"]] == [
        "ch-01",
        "ch-02",
        "ch-03",
        "ch-04",
    ]

    text_run = cull(
        ["brief", "--chapter", "ch-01", "--db", str(db_path), "--format", "text"]
    )
    assert text_run.exit_code == 0
    assert "brief:" in text_run.stdout
    assert "ch-01" in text_run.stdout
    assert "4/4" in text_run.stdout


@pytest.mark.parametrize(
    "extra",
    [
        ["--chapter-gap-hours", "0"],
        ["--chapter-gap-hours", "-1"],
        ["--top-k", "0"],
        ["--reps", "-1"],
        ["--chapter", "ch-01", "--top-k", "5"],
        ["--chapter", "ch-01", "--reps", "0"],
        ["--media", "video"],
        ["--starred-only"],
        ["--limit", "5"],
        ["--chapter", "ch-01", "--limit", "0"],
    ],
)
def test_brief_usage_errors(
    tmp_path: Path, cull: _CULL, extra: list[str]
) -> None:
    db_path = _seed_macro_db(tmp_path / "album")
    run = cull(["brief", "--db", str(db_path), *extra, "--format", "json"])
    assert run.exit_code == 2
    payload = json_payload(run)
    assert payload["command"] == "brief"
    assert payload["error"]["kind"] == "usage"
    assert payload["error"]["message"]
    assert isinstance(payload["meta"]["elapsed_ms"], (int, float))


def test_brief_argparse_invalid_choice_is_usage(tmp_path: Path, cull: _CULL) -> None:
    db_path = _seed_macro_db(tmp_path / "album")
    bad_scope = cull(["brief", "--db", str(db_path), "--scope", "bogus"])
    assert bad_scope.exit_code == 2
    bad_media = cull(
        ["brief", "--db", str(db_path), "--chapter", "ch-01", "--media", "bogus"]
    )
    assert bad_media.exit_code == 2


def test_brief_missing_db_argument_is_usage(
    cull: _CULL, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("CULL_DB", raising=False)
    monkeypatch.delenv("CULL_FOLDER", raising=False)
    run = cull(["brief", "--format", "json"])
    assert run.exit_code == 2
    payload = json_payload(run)
    assert payload["error"]["kind"] == "usage"


def test_brief_chapter_unknown_returns_not_found(
    tmp_path: Path, cull: _CULL
) -> None:
    db_path = _seed_macro_db(tmp_path / "album")

    unknown = cull(
        ["brief", "--chapter", "ch-99", "--db", str(db_path), "--format", "json"]
    )
    assert unknown.exit_code == 3
    payload = json_payload(unknown)
    assert payload["command"] == "brief"
    assert payload["error"]["kind"] == "not_found"
    assert payload["error"]["message"]
    assert isinstance(payload["meta"]["elapsed_ms"], (int, float))

    undated = cull(
        ["brief", "--chapter", "undated", "--db", str(db_path), "--format", "json"]
    )
    assert undated.exit_code == 3
    assert json_payload(undated)["error"]["kind"] == "not_found"

    text_unknown = cull(["brief", "--chapter", "ch-99", "--db", str(db_path)])
    assert text_unknown.exit_code == 3
    assert text_unknown.stdout == ""
    assert "brief:" in text_unknown.stderr

    missing_db = tmp_path / "missing.sqlite"
    missing = cull(
        ["brief", "--db", str(missing_db), "--format", "json"]
    )
    assert missing.exit_code == 3
    assert json_payload(missing)["error"]["kind"] == "not_found"
    assert not missing_db.exists()

    bad_schema = tmp_path / "bad.sqlite"
    conn = sqlite3.connect(bad_schema)
    try:
        conn.execute("CREATE TABLE other (id INTEGER)")
        conn.commit()
    finally:
        conn.close()
    broken = cull(["brief", "--db", str(bad_schema), "--format", "json"])
    assert broken.exit_code == 3
    assert json_payload(broken)["error"]["kind"] == "io"
