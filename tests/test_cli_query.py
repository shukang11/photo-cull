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
