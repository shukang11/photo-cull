"""组复核（2026-11-19 重设计 S3）：把"看完了"和"标了什么"分开。

旧的「已处理 N/M」= `decision ∪ star/lock` 的 DISTINCT 照片数，于是：
一簇全留时它像没干活，而一次「整簇标不要」又瞬间像做完了判断。
这里引入独立的组级状态（看完 / 稍后再看），并且**重切后自动失效**。
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from cull import decisions, group, group_review, index, store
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


def _review(scene_db: Path) -> store.GroupReviewSummary:
    state = store.session_state(scene_db).review
    assert state is not None
    return state


def test_marking_a_group_done_shows_up_without_touching_any_decision(
    scene_db: Path,
) -> None:
    before = store.session_state(scene_db).decided

    review = group_review.mark(scene_db, 1, "done")
    state = _review(scene_db)

    assert review.status == "done"
    assert state.statuses == {1: "done"}
    assert (state.counts.done, state.counts.later, state.counts.stale) == (1, 0, 0)
    assert store.session_state(scene_db).decided == before, "复核不是照片决定"


def test_a_group_can_be_marked_later_and_switched_back(scene_db: Path) -> None:
    group_review.mark(scene_db, 1, "later")
    assert _review(scene_db).statuses == {1: "later"}

    group_review.mark(scene_db, 1, "done")

    assert _review(scene_db).statuses == {1: "done"}
    with sqlite3.connect(scene_db) as connection:
        rows = connection.execute("SELECT status, undone_at FROM group_review").fetchall()
    assert rows == [("done", None)], "改状态是同一行，不产生第二条"


def test_clearing_a_review_and_clearing_again(scene_db: Path) -> None:
    group_review.mark(scene_db, 1, "done")

    cleared = group_review.clear(scene_db, 1)

    assert cleared.undone_at is not None
    assert _review(scene_db).statuses == {}
    with pytest.raises(group_review.UnknownReviewError):
        group_review.clear(scene_db, 1)


def test_unknown_group_or_bad_status_is_refused(scene_db: Path) -> None:
    with pytest.raises(group_review.UnknownGroupError):
        group_review.mark(scene_db, 99999, "done")
    with pytest.raises(ValueError):
        group_review.mark(scene_db, 1, "maybe")


def test_the_anchor_is_the_earliest_photo_in_time_not_the_smallest_id(
    scene_db: Path,
) -> None:
    # 把 id 最大的那张改成簇里最早的时刻：锚点必须跟着时间走。
    with sqlite3.connect(scene_db) as connection:
        last = connection.execute("SELECT MAX(photo_id) FROM group_member").fetchone()[0]
        connection.execute(
            "UPDATE photo SET taken_local = '2026-03-01T09:59:50' WHERE id = ?", (last,)
        )

    anchor = store.group_anchor(scene_db, 1)

    assert anchor == last, "photo_id 是插入顺序，不是时间顺序"


def test_a_review_goes_stale_when_the_members_change(scene_db: Path) -> None:
    group_review.mark(scene_db, 1, "done")
    # 模拟重切：把另一张照片并进这个簇（成员集合变了）。
    with sqlite3.connect(scene_db) as connection:
        other = connection.execute(
            "SELECT photo_id FROM group_member WHERE group_id != 1 LIMIT 1"
        ).fetchone()
    if other is None:
        pytest.skip("这个夹具只有一个簇，无法模拟成员变化")
    with sqlite3.connect(scene_db) as connection:
        connection.execute(
            "UPDATE group_member SET group_id = 1 WHERE photo_id = ?", (other[0],)
        )

    state = _review(scene_db)

    assert state.statuses == {}, "内容已变化的复核不能继续冒充'看完'"
    assert state.stale == (1,)
    assert (state.counts.done, state.counts.stale) == (0, 1)


def test_marking_again_resolves_a_stale_review(scene_db: Path) -> None:
    group_review.mark(scene_db, 1, "done")
    with sqlite3.connect(scene_db) as connection:
        other = connection.execute(
            "SELECT photo_id FROM group_member WHERE group_id != 1 LIMIT 1"
        ).fetchone()
    if other is None:
        pytest.skip("这个夹具只有一个簇，无法模拟成员变化")
    with sqlite3.connect(scene_db) as connection:
        connection.execute(
            "UPDATE group_member SET group_id = 1 WHERE photo_id = ?", (other[0],)
        )

    group_review.mark(scene_db, 1, "done")

    assert _review(scene_db).statuses == {1: "done"}


def test_a_fully_kept_group_can_still_be_reviewed(scene_db: Path) -> None:
    """这正是旧进度做不到的：什么都没标，也能"看完"。"""
    group_review.mark(scene_db, 1, "done")

    state = store.session_state(scene_db)

    assert state.decided == 0
    assert state.review is not None and state.review.counts.done == 1


# ------------------------------------------------------------------ HTTP


def test_review_routes_mark_switch_and_clear(client: TestClient) -> None:
    payload = client.get("/api/session").json()
    assert payload["review"]["counts"] == {"done": 0, "later": 0, "stale": 0, "total": 1}

    created = client.post("/api/groups/1/review", json={"status": "done"})
    assert created.status_code == 200
    assert created.json()["review"]["status"] == "done"
    state = client.get("/api/session").json()["review"]
    assert state["statuses"] == {"1": "done"}
    assert state["counts"]["done"] == 1

    again = client.post("/api/groups/1/review", json={"status": "later"})
    assert again.json()["review"]["id"] == created.json()["review"]["id"]
    assert client.get("/api/session").json()["review"]["statuses"] == {"1": "later"}

    cleared = client.delete("/api/groups/1/review")
    assert cleared.status_code == 200
    assert client.get("/api/session").json()["review"]["statuses"] == {}


@pytest.mark.parametrize("body", [{}, {"status": "maybe"}, {"status": "done", "x": 1}])
def test_review_route_validates_the_status(client: TestClient, body: dict[str, object]) -> None:
    assert client.post("/api/groups/1/review", json=body).status_code == 422


def test_review_route_unknown_group_and_missing_review(client: TestClient) -> None:
    assert client.post("/api/groups/99999/review", json={"status": "done"}).status_code == 404
    assert client.delete("/api/groups/1/review").status_code == 404


def test_page_keeps_group_review_separate_from_photo_decisions(client: TestClient) -> None:
    body = client.get("/").text

    assert 'id="review-meter"' in body
    assert 'id="wb-skip"' in body and 'id="wb-next"' not in body
    assert 'id="done-bar"' in body


def test_reviewing_never_writes_photo_files(
    client: TestClient, library: LibraryManifest
) -> None:
    files = sorted((library.library_root / SCENE).iterdir())
    before = [(path.stat().st_size, path.stat().st_mtime_ns) for path in files]

    client.post("/api/groups/1/review", json={"status": "done"})

    assert [(path.stat().st_size, path.stat().st_mtime_ns) for path in files] == before


def test_views_accumulate_without_changing_photo_decisions(client: TestClient) -> None:
    def review() -> dict[str, object]:
        payload = client.get("/api/session").json()
        assert payload["progress"]["decided"] == 0
        return payload["review"]  # type: ignore[no-any-return]

    photos = client.get("/api/session").json()["groups"][0]["photos"]
    ids = [photo["id"] for photo in photos]
    assert len(ids) >= 2
    assert client.put("/api/photos/99999/viewed").status_code == 404
    for photo_id in [ids[-1], ids[-1]]:
        assert client.put(f"/api/photos/{photo_id}/viewed").status_code == 200
    assert review()["viewed"] == [ids[-1]]
    assert review()["statuses"] == {}
    for photo_id in ids[:-1]:
        saved = client.put(f"/api/photos/{photo_id}/viewed")
        assert saved.status_code == 200
    state = review()
    assert state["viewed"] == sorted(ids)
    assert state["statuses"] == {"1": "done"}
    assert saved.json()["review"] == state


def test_a_drop_batch_marks_group_done_and_undo_reverts_it(client: TestClient) -> None:
    created = client.post("/api/decisions/batch", json={"group_id": 1})
    assert created.status_code == 200
    batch_id = created.json()["batch"]["id"]

    assert client.get("/api/session").json()["review"]["statuses"] == {"1": "done"}
    assert decisions.DROP in {"drop"}

    undone = client.delete(f"/api/decisions/batch/{batch_id}")
    assert undone.status_code == 200
    assert client.get("/api/session").json()["review"]["statuses"] == {}


def test_a_drop_batch_undo_keeps_done_when_all_photos_were_viewed(client: TestClient) -> None:
    photos = client.get("/api/session").json()["groups"][0]["photos"]
    for photo in photos:
        assert client.put(f"/api/photos/{photo['id']}/viewed").status_code == 200

    created = client.post("/api/decisions/batch", json={"group_id": 1})
    batch_id = created.json()["batch"]["id"]
    assert client.delete(f"/api/decisions/batch/{batch_id}").status_code == 200
    assert client.get("/api/session").json()["review"]["statuses"] == {"1": "done"}


def test_the_report_carries_the_review_counts(scene_db: Path) -> None:
    from cull import report

    group_review.mark(scene_db, 1, "done")

    payload = report.build(scene_db).as_payload()
    review = payload["review"]

    assert review["counts"] == {"done": 1, "later": 0, "stale": 0, "total": 1}
    assert any("已复核 1/1 组" in line for line in report.build(scene_db).summary_lines())


# ------------------------------------------------- 中途收尾 / 上次位置（2026-11-20 反馈）


def test_session_remembers_where_you_stopped(scene_db: Path) -> None:
    from cull import trials

    state = store.session_state(scene_db)
    assert state.resume is None, "没看过任何照片就没有'上次位置'"

    trials.record_events(scene_db, "s-1", [
        trials.TrialEvent(seq=1, kind="focus", cluster_id=1, photo_id=3),
        trials.TrialEvent(seq=2, kind="focus", cluster_id=1, photo_id=4),
    ])

    resume = store.session_state(scene_db).resume
    assert resume is not None
    assert (resume.group_id, resume.photo_id) == (1, 4), "最近一次 focus 才是'停在哪'"


def test_a_resume_point_that_no_longer_exists_is_ignored(scene_db: Path) -> None:
    from cull import trials

    trials.record_events(scene_db, "s-1", [
        trials.TrialEvent(seq=1, kind="focus", cluster_id=1, photo_id=3),
    ])
    with sqlite3.connect(scene_db) as connection:
        connection.execute("DELETE FROM group_member WHERE photo_id = 3")

    assert store.session_state(scene_db).resume is None


def test_the_page_offers_a_midway_wrapup_and_an_obvious_way_back(client: TestClient) -> None:
    body = client.get("/").text

    assert 'id="trash-view"' in body, "只做一半也要能收一波"
    assert 'id="wrapup-continue"' in body and 'id="wrapup-copy"' in body
    assert 'id="wrapup-resume"' in body
    assert 'id="view-grid"' in body, "返回总览入口要显眼"


def test_the_wrapup_lists_dropped_photos_as_thumbnails(client: TestClient) -> None:
    script = client.get("/static/app.js").text
    css = client.get("/static/app.css").text

    assert "wrapup-grid" in css and "wrapup-card" in css
    assert "wrapup-card" in script, "收尾面板的已标不要要带缩略图，不能只有文件名"
    assert "/thumbs/" in script
    # 2026-11-20 作者要求：自适应 + 完整显示（不裁切），所以是 contain 不是 cover。
    assert "object-fit: contain" in css
    assert ".chip" not in css and "wrapup-chips" not in script, "簇级 chip 行已删除"


def test_the_sticky_offsets_follow_the_real_topbar_height(client: TestClient) -> None:
    script = client.get("/static/app.js").text

    # 提示条和页头会随内容换行，写死偏移会让状态条盖住日期抬头。
    assert "syncStickyOffsets" in script and "--toast-h" in script and "--grid-head" in script
    assert "ResizeObserver" in script
