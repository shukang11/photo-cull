"""Agent 只读素材检索 CLI 单测：rate --help、db/folder/env 解析、search 扩展字段、places、show。"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from pathlib import Path

import pytest

from cli_harness import CullRun, json_payload
from cull import decisions, group, index, marks, places, scores, store
from fixtures.make_library import LibraryManifest
from test_video import FakeVideoBackend

_CULL = Callable[[Sequence[str]], CullRun]


def _build_demo_folder(library: LibraryManifest, tmp_path: Path) -> tuple[Path, Path]:
    root = tmp_path / "album"
    sanya = root / "2026_三亚"
    sanya.mkdir(parents=True)
    burst = library.by_group("scene-01")[:2]
    for idx, item in enumerate(burst, start=1):
        (sanya / f"IMG_000{idx}.JPG").write_bytes(item.path.read_bytes())
    (sanya / "VID_0001.MOV").write_bytes(b"fake-video-bytes")

    db_path = root / ".cull" / "cull.sqlite"
    backend = FakeVideoBackend(available=True)
    index.scan_folder(root, db_path, video_backend=backend)
    scores.run(db_path)
    group.rebuild(db_path, window_s=10)
    with store.connect(db_path) as db:
        places.backfill_places(db, scan_root=root)
        db.commit()
    return root, db_path


def test_rate_help_does_not_crash_on_percent_formatting(cull: _CULL) -> None:
    run = cull(["rate", "--help"])
    assert run.exit_code == 0
    assert "--over-clip" in run.stdout
    assert "--under-clip" in run.stdout


def test_db_path_resolution_priority_folder_and_env(
    library: LibraryManifest,
    cull: _CULL,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root, db_path = _build_demo_folder(library, tmp_path)
    monkeypatch.delenv("CULL_DB", raising=False)
    monkeypatch.delenv("CULL_FOLDER", raising=False)

    # 1. 都缺失时报错（USAGE=2）
    missing = cull(["places", "--format", "json"])
    assert missing.exit_code == 2
    assert json_payload(missing)["error"]["kind"] == "usage"

    # 2. CULL_FOLDER 生效
    monkeypatch.setenv("CULL_FOLDER", str(root))
    by_env_folder = cull(["places", "--format", "json"])
    assert by_env_folder.exit_code == 0
    assert json_payload(by_env_folder)["data"]["total_places"] == 1

    # 3. CULL_DB 优先于 CULL_FOLDER
    empty_db = tmp_path / "empty.sqlite"
    store.connect(empty_db).close()
    monkeypatch.setenv("CULL_DB", str(empty_db))
    by_env_db = cull(["places", "--format", "json"])
    assert by_env_db.exit_code == 0
    assert json_payload(by_env_db)["data"]["total_places"] == 0

    # 4. --folder 优先于 CULL_DB
    by_folder = cull(["places", "--folder", str(root), "--format", "json"])
    assert by_folder.exit_code == 0
    assert json_payload(by_folder)["data"]["total_places"] == 1

    # 5. --db 优先于 --folder
    by_db = cull(
        ["places", "--folder", str(root), "--db", str(empty_db), "--format", "json"]
    )
    assert by_db.exit_code == 0
    assert json_payload(by_db)["data"]["total_places"] == 0

    # 6. report 也支持 --folder
    rep = cull(["report", "--folder", str(root), "--format", "json"])
    assert rep.exit_code == 0
    assert json_payload(rep)["command"] == "report"
    _ = db_path


def test_search_places_and_show_readonly_cli_contracts(
    library: LibraryManifest,
    cull: _CULL,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CULL_MODEL_DIR", str(tmp_path / "no-models"))
    root, db_path = _build_demo_folder(library, tmp_path)

    # 1. cull places 返回照片/视频分项计数
    places_run = cull(["places", "--folder", str(root), "--format", "json"])
    assert places_run.exit_code == 0
    places_data = json_payload(places_run)["data"]
    assert places_data == {
        "places": [{"place_name": "三亚", "total": 3, "photos": 2, "videos": 1}],
        "total_places": 1,
    }

    # 2. cull search 返回扩展只读字段（path / taken_local / width / height / duration_ms / size）
    search_run = cull(["search", "三亚", "--folder", str(root), "--format", "json"])
    assert search_run.exit_code == 0
    hits = json_payload(search_run)["data"]["hits"]
    assert len(hits) == 3
    photo_hit = next(h for h in hits if h["media_kind"] == "photo")
    video_hit = next(h for h in hits if h["media_kind"] == "video")
    assert Path(photo_hit["path"]).name.startswith("IMG_000")
    assert photo_hit["taken_local"] is not None
    assert isinstance(photo_hit["width"], int) and photo_hit["width"] > 0
    assert isinstance(photo_hit["height"], int) and photo_hit["height"] > 0
    assert photo_hit["duration_ms"] is None
    assert isinstance(photo_hit["size"], int) and photo_hit["size"] > 0
    assert Path(video_hit["path"]).name == "VID_0001.MOV"
    assert video_hit["duration_ms"] == 12_500
    assert video_hit["size"] > 0

    # 3. 写入一条星标和决策，验证 cull show 返回完整只读事实与同组连拍成员
    photo_id = int(photo_hit["photo_id"])
    decisions.record(db_path, photo_id, decisions.KEEP)
    marks.record(db_path, photo_id, "star")

    show_run = cull(["show", str(photo_id), "--folder", str(root), "--format", "json"])
    assert show_run.exit_code == 0
    show_data = json_payload(show_run)["data"]
    assert show_data["photo"]["id"] == photo_id
    assert show_data["photo"]["path"] == photo_hit["path"]
    assert show_data["photo"]["size"] == photo_hit["size"]
    assert show_data["photo"]["fps"] is None
    assert show_data["photo"]["hdr_format"] is None
    assert show_data["photo"]["has_audio"] is None
    assert show_data["place"]["place_name"] == "三亚"
    assert show_data["place"]["source"] == "folder"
    assert show_data["group_id"] is not None
    assert len(show_data["group_members"]) == 2
    assert show_data["decision"] == "keep"
    assert show_data["marks"] == ["star"]
    assert isinstance(show_data["signals"], list)
    assert isinstance(show_data["companions"], list)

    # 4. 不存在的 photo_id 返回非零退出码与清晰 JSON 错误
    missing_run = cull(["show", "999999", "--folder", str(root), "--format", "json"])
    assert missing_run.exit_code == 3
    err_payload = json_payload(missing_run)
    assert err_payload["command"] == "show"
    assert err_payload["error"]["kind"] == "not_found"


def _video_row(db_path: Path) -> tuple[int, int]:
    with store.connect(db_path) as db:
        row = db.execute(
            "SELECT id, size FROM photo WHERE media_kind = 'video'"
        ).fetchone()
    assert row is not None
    return int(row[0]), int(row[1])


def test_show_reports_video_trim_json(
    library: LibraryManifest, cull: _CULL, tmp_path: Path
) -> None:
    _, db_path = _build_demo_folder(library, tmp_path)
    video_id, _ = _video_row(db_path)

    before = cull(["show", str(video_id), "--db", str(db_path), "--format", "json"])
    assert before.exit_code == 0
    before_data = json_payload(before)["data"]
    assert before_data["trim"] is None
    assert before_data["photo"]["fps"] == 30.0
    assert before_data["photo"]["hdr_format"] == "hlg"
    assert before_data["photo"]["has_audio"] is True

    store.upsert_video_trim(db_path, video_id, start_ms=2_000, end_ms=7_500)

    after = cull(["show", str(video_id), "--db", str(db_path), "--format", "json"])
    assert after.exit_code == 0
    assert json_payload(after)["data"]["trim"] == {
        "start_ms": 2_000,
        "end_ms": 7_500,
    }


def test_show_reports_null_tech_for_unbackfilled_video(
    library: LibraryManifest, cull: _CULL, tmp_path: Path
) -> None:
    _, db_path = _build_demo_folder(library, tmp_path)
    video_id, _ = _video_row(db_path)
    with store.connect(db_path) as db:
        db.execute(
            "UPDATE photo SET fps = NULL, hdr_format = NULL, has_audio = NULL WHERE id = ?",
            (video_id,),
        )
    run = cull(["show", str(video_id), "--db", str(db_path), "--format", "json"])
    assert run.exit_code == 0
    photo = json_payload(run)["data"]["photo"]
    assert photo["fps"] is None
    assert photo["hdr_format"] is None
    assert photo["has_audio"] is None
    assert {"fps", "hdr_format", "has_audio"} <= set(photo)


def test_purge_preview_reports_trim_candidates_json(
    library: LibraryManifest, cull: _CULL, tmp_path: Path
) -> None:
    _, db_path = _build_demo_folder(library, tmp_path)
    video_id, size = _video_row(db_path)
    store.upsert_video_trim(db_path, video_id, start_ms=2_000, end_ms=7_500)
    expected = store.estimate_trim_saved_bytes(size, 12_500, 2_000, 7_500)
    assert expected > 0

    preview = cull(["purge", "--db", str(db_path), "--format", "json"])
    assert preview.exit_code == 0
    payload = json_payload(preview)["data"]
    assert payload["applied"] is False
    assert len(payload["trim_candidates"]) == 1
    candidate = payload["trim_candidates"][0]
    assert candidate["photo_id"] == video_id
    assert candidate["start_ms"] == 2_000
    assert candidate["end_ms"] == 7_500
    assert payload["estimated_trim_saved_bytes"] == expected

    text_preview = cull(["purge", "--db", str(db_path)])
    assert text_preview.exit_code == 0
    assert "待裁剪 1 条" in text_preview.stdout
    assert str(expected) in text_preview.stdout


def test_purge_apply_reports_trim_applied_json(
    library: LibraryManifest, cull: _CULL, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, db_path = _build_demo_folder(library, tmp_path)
    video_id, _ = _video_row(db_path)
    store.upsert_video_trim(db_path, video_id, start_ms=2_000, end_ms=7_500)
    backend = FakeVideoBackend(available=True)
    monkeypatch.setattr("cull.video.default_backend", lambda: backend)

    applied_run = cull(["purge", "--db", str(db_path), "--apply", "--format", "json"])
    assert applied_run.exit_code == 0
    payload = json_payload(applied_run)["data"]
    assert payload["applied"] is True
    assert len(payload["trim_applied"]) == 1
    applied = payload["trim_applied"][0]
    assert applied["photo_id"] == video_id
    assert applied["derived_photo_id"] != video_id
    assert Path(applied["derived_path"]).is_file()
    assert payload["trim_skipped"] == []
