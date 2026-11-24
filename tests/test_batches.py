"""批量标不要（2026-11-19 重设计 S2）：一次写入有身份、能只撤销这一批。

作者在真实试用里用「整簇标不要」做了两次（8 张、16 张），然后逐张救回。
旧实现是浏览器逐条 POST：中途失败会留半批、没有批次身份、埋点也漏记。
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from cull import decisions, group, index, marks
from cull.review import create_app
from fixtures.make_library import LibraryManifest

SCENE = "scene-01"


@pytest.fixture
def scene_db(tmp_path: Path, library: LibraryManifest) -> Path:
    db = tmp_path / "cull.sqlite"
    index.scan_folder(library.library_root / SCENE, db)
    group.rebuild(db)
    return db


@pytest.fixture
def client(scene_db: Path, tmp_path: Path) -> TestClient:
    return TestClient(create_app(scene_db, tmp_path / "thumbs"))


def _photo_ids(db: Path) -> list[int]:
    with sqlite3.connect(db) as connection:
        return [row[0] for row in connection.execute("SELECT id FROM photo ORDER BY id")]


def _decisions(db: Path, photo_id: int) -> list[tuple[object, ...]]:
    with sqlite3.connect(db) as connection:
        return connection.execute(
            "SELECT id, action, undone_at FROM decision WHERE photo_id = ? ORDER BY id",
            (photo_id,),
        ).fetchall()


def test_a_batch_writes_every_photo_and_keeps_its_identity(scene_db: Path) -> None:
    ids = _photo_ids(scene_db)

    batch = decisions.record_batch(scene_db, ids)

    assert (batch.requested, batch.applied, batch.skipped_locked, batch.skipped_already) == (
        len(ids),
        len(ids),
        0,
        0,
    )
    for photo_id in ids:
        rows = _decisions(scene_db, photo_id)
        assert [(row[1], row[2]) for row in rows] == [("drop", None)]
    items = decisions.batch_items(scene_db, batch.id)
    assert {item.photo_id for item in items} == set(ids)
    assert {item.decision_id for item in items} == {
        row[0] for photo_id in ids for row in _decisions(scene_db, photo_id)
    }


def test_locked_photos_are_skipped_and_reported(scene_db: Path) -> None:
    ids = _photo_ids(scene_db)
    marks.record(scene_db, ids[0], "lock")

    batch = decisions.record_batch(scene_db, ids)

    assert (batch.applied, batch.skipped_locked) == (len(ids) - 1, 1)
    assert _decisions(scene_db, ids[0]) == [], "锁定照片不能被批量标不要"


def test_photos_already_dropped_are_not_written_twice(scene_db: Path) -> None:
    ids = _photo_ids(scene_db)
    decisions.record(scene_db, ids[0], "drop")

    batch = decisions.record_batch(scene_db, ids)

    assert (batch.applied, batch.skipped_already) == (len(ids) - 1, 1)
    assert len(_decisions(scene_db, ids[0])) == 1


def test_undoing_a_batch_reverts_only_that_batch(scene_db: Path) -> None:
    ids = _photo_ids(scene_db)
    decisions.record(scene_db, ids[0], "drop")  # 批次之前就有的决定
    batch = decisions.record_batch(scene_db, ids)

    undone = decisions.undo_batch(scene_db, batch.id)

    assert undone.undone == len(ids) - 1
    assert undone.kept == 0
    assert _decisions(scene_db, ids[0])[0][2] is None, "批次之前的决定不能被顺手撤销"
    for photo_id in ids[1:]:
        assert _decisions(scene_db, photo_id)[0][2] is not None


def test_a_decision_changed_after_the_batch_is_left_alone(scene_db: Path) -> None:
    ids = _photo_ids(scene_db)
    batch = decisions.record_batch(scene_db, ids)
    # 批次之后用户又单独撤了其中一张，再重新标不要（新的 decision 行）
    decisions.undo_current(scene_db, ids[0])
    decisions.record(scene_db, ids[0], "drop")

    undone = decisions.undo_batch(scene_db, batch.id)

    assert undone.undone == len(ids) - 1
    assert undone.kept == 1
    active = [row for row in _decisions(scene_db, ids[0]) if row[2] is None]
    assert len(active) == 1, "该批之后的新决定必须还在"


def test_an_unknown_batch_cannot_be_undone(scene_db: Path) -> None:
    with pytest.raises(decisions.UnknownBatchError):
        decisions.undo_batch(scene_db, 99999)


def test_a_batch_can_be_given_a_cluster(scene_db: Path) -> None:
    batch = decisions.record_batch(scene_db, group_id=1)

    assert batch.applied == batch.requested == 5


def test_an_unknown_cluster_or_empty_batch_is_refused(scene_db: Path) -> None:
    with pytest.raises(decisions.UnknownBatchError):
        decisions.record_batch(scene_db, [])
    with pytest.raises(decisions.UnknownGroupError):
        decisions.record_batch(scene_db, group_id=99999)


# ------------------------------------------------------------------ HTTP


def test_batch_routes_record_and_undo(client: TestClient, scene_db: Path) -> None:
    ids = _photo_ids(scene_db)
    body = {"photo_ids": ids}

    created = client.post("/api/decisions/batch", json=body)
    assert created.status_code == 200
    batch = created.json()["batch"]
    assert (batch["requested"], batch["applied"], batch["skipped_locked"]) == (5, 5, 0)
    state = client.get("/api/session").json()
    assert state["progress"]["decided"] == 5

    undone = client.delete(f"/api/decisions/batch/{batch['id']}")
    assert undone.status_code == 200
    assert undone.json()["batch"]["undone"] == 5
    assert client.get("/api/session").json()["progress"]["decided"] == 0


def test_batch_route_accepts_a_cluster(client: TestClient) -> None:
    response = client.post("/api/decisions/batch", json={"group_id": 1})

    assert response.status_code == 200
    assert response.json()["batch"]["applied"] == 5


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"photo_ids": []},
        {"group_id": "x"},
        {"photo_ids": [1], "group_id": 1},
    ],
)
def test_batch_route_rejects_bad_shapes(client: TestClient, body: dict[str, object]) -> None:
    assert client.post("/api/decisions/batch", json=body).status_code == 422


def test_undoing_an_unknown_batch_is_404(client: TestClient) -> None:
    assert client.delete("/api/decisions/batch/99999").status_code == 404


def test_an_unknown_photo_or_cluster_inside_a_batch_is_404(client: TestClient) -> None:
    assert client.post("/api/decisions/batch", json={"photo_ids": [99999]}).status_code == 404
    assert client.post("/api/decisions/batch", json={"group_id": 99999}).status_code == 404


def test_batching_never_touches_the_photo_files(
    client: TestClient, library: LibraryManifest
) -> None:
    files = sorted((library.library_root / SCENE).iterdir())
    before = [(path.stat().st_size, path.stat().st_mtime_ns) for path in files]

    client.post("/api/decisions/batch", json={"group_id": 1})

    assert [(path.stat().st_size, path.stat().st_mtime_ns) for path in files] == before
