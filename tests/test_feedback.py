"""Behavior contracts for grouping feedback and its report."""

import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from cull import group, index, report
from cull.review import create_app
from fixtures.make_library import LibraryManifest


@pytest.fixture
def library_client(tmp_path: Path, library: LibraryManifest) -> tuple[TestClient, Path]:
    db = tmp_path / "feedback.sqlite"
    index.scan_folder(library.library_root, db)
    group.rebuild(db)
    return TestClient(create_app(db, tmp_path / "thumbs")), db


def test_feedback_persists_independently_and_undo_keeps_history(
    library_client: tuple[TestClient, Path],
) -> None:
    client, db = library_client
    before = client.get("/api/session").json()
    target = next(g for g in before["groups"] if g["size"] > 1)
    route = f"/api/groups/{target['id']}/feedback"
    first = client.post(route, json={"kind": "mismerge"})
    assert first.status_code == 200
    entry = first.json()["feedback"]
    assert set(entry["member_ids"]) == {p["id"] for p in target["photos"]}
    assert entry["photo_id"] == target["photos"][0]["id"]
    assert client.post(route, json={"kind": "mismerge"}).json()["feedback"] == entry
    assert client.post(route, json={"kind": "missed"}).status_code == 200
    after = TestClient(create_app(db, db.parent / "thumbs")).get("/api/session").json()
    assert next(g for g in after["groups"] if g["id"] == target["id"])["feedback"] == [
        "mismerge", "missed",
    ]
    assert after["progress"] == before["progress"]
    assert after["review"] == before["review"]
    payload = report.build(db).as_payload()
    assert payload["flagged_mismerge"] == payload["flagged_missed"] == 1
    assert payload["mismerge_rate"] == 1 / len(before["groups"])
    assert payload["resolution"] == {"resolved": 2, "stale": 0}
    assert client.delete(route, params={"kind": "mismerge"}).status_code == 200
    assert report.build(db).as_payload()["mismerge_rate"] == 0
    assert client.delete(route, params={"kind": "mismerge"}).status_code == 404
    fresh = client.post(route, json={"kind": "mismerge"}).json()["feedback"]
    assert fresh["id"] != entry["id"]
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT undone_at FROM group_feedback WHERE id = ?", (
            entry["id"],
        )).fetchone()[0] is not None


def test_feedback_validates_targets_and_kind(library_client: tuple[TestClient, Path]) -> None:
    client, _ = library_client
    singleton = next(g for g in client.get("/api/session").json()["groups"] if g["size"] == 1)
    route = f"/api/groups/{singleton['id']}/feedback"
    assert client.post(route, json={"kind": "mismerge"}).status_code == 409
    assert client.delete(route, params={"kind": "mismerge"}).status_code == 409
    assert client.post(route, json={"kind": "missed"}).status_code == 200
    for body in ({}, {"kind": "no"}, {"kind": "missed", "photo_id": 1}):
        assert client.post(route, json=body).status_code == 422
    assert client.delete(route).status_code == 422
    assert client.post("/api/groups/99999/feedback", json={"kind": "missed"}).status_code == 404


def test_changed_members_make_feedback_stale_until_resubmitted(
    library_client: tuple[TestClient, Path],
) -> None:
    client, db = library_client
    groups = client.get("/api/session").json()["groups"]
    target = next(g for g in groups if g["size"] >= 3)
    route = f"/api/groups/{target['id']}/feedback"
    first = client.post(route, json={"kind": "mismerge"}).json()["feedback"]
    other = next(g for g in groups if g["size"] == 1 and g["id"] != target["id"])
    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE group_member SET group_id = ? WHERE photo_id = ?", (
            other["id"], target["photos"][-1]["id"],
        ))
        conn.execute("UPDATE group_feedback SET at = 'old' WHERE id = ?", (first["id"],))
    groups = client.get("/api/session").json()["groups"]
    current = next(g for g in groups if g["id"] == target["id"])
    assert current["feedback_stale"] == ["mismerge"]
    assert current["feedback"] == []
    stale = report.build(db).as_payload()
    assert stale["resolution"] == {"resolved": 0, "stale": 1}
    assert stale["flagged_mismerge"] == 0
    updated = client.post(route, json={"kind": "mismerge"}).json()["feedback"]
    assert updated["id"] == first["id"]
    assert updated["at"] != "old"
    assert len(updated["member_ids"]) == current["size"]
    assert report.build(db).as_payload()["flagged_mismerge"] == 1


def test_empty_report_does_not_invent_a_rate(tmp_path: Path) -> None:
    payload = report.build(tmp_path / "empty.sqlite").as_payload()
    assert payload["mismerge_rate"] is None
    assert "missed_rate" not in payload
