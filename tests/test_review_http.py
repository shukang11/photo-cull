"""审查页的主接缝是 HTTP（模块契约第六节）：TestClient 打请求，不起真端口。

页面只做两件事——读簇、写标记。所以这里断言的也是这两件事：列表、单簇、
标记、撤销、进度、缩略图。缩略图 200 就是"页面能看见照片"的可观测形式。
"""

from __future__ import annotations

import shutil
import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from cull import embed, group, index, scores, signals
from cull.review import create_app
from fixtures.make_library import LibraryManifest

_FORBIDDEN_IN_PAGE = ("选一张", "留一张", "留下", "择优", "建议保留")


def _wait_for_index_state(
    client: TestClient, states: set[str], *, timeout: float = 8.0
) -> dict[str, object]:
    deadline = time.time() + timeout
    last: dict[str, object] = {}
    while time.time() < deadline:
        last = client.get("/api/search/status").json()
        if str(last.get("state")) in states:
            return last
        time.sleep(0.02)
    raise AssertionError(f"索引任务未在 {timeout}s 内进入 {states}：{last}")


@pytest.fixture
def client(library: LibraryManifest, tmp_path: Path) -> TestClient:
    db = tmp_path / "cull.sqlite"
    index.scan_folder(library.library_root, db)
    group.rebuild(db)
    return TestClient(create_app(db, tmp_path / "thumbs"))


def _session(client: TestClient) -> dict[str, object]:
    response = client.get("/api/session")
    assert response.status_code == 200
    payload: dict[str, object] = response.json()
    return payload


def _first_group(client: TestClient) -> dict[str, object]:
    groups = _session(client)["groups"]
    assert isinstance(groups, list) and groups
    group_payload: dict[str, object] = groups[0]
    return group_payload


def _first_photo(client: TestClient) -> tuple[int, int]:
    cluster_id = int(_first_group(client)["id"])
    photos = client.get(f"/api/clusters/{cluster_id}").json()["photos"]
    return cluster_id, int(photos[0]["id"])


def test_page_is_served_and_never_offers_a_tournament(client: TestClient) -> None:
    response = client.get("/")

    assert response.status_code == 200
    body = response.text
    assert "不要" in body
    for phrase in _FORBIDDEN_IN_PAGE:
        assert phrase not in body, f"页面出现锦标赛话术：{phrase}"


def test_page_mode_is_off_unless_calibrating(client: TestClient, tmp_path: Path) -> None:
    """默认页面只做审片；标定模式（`--calibrate`）才露出量具（作者 2026-11-20）。"""
    assert 'data-calibrate="0"' in client.get("/").text, "默认不该露分组反馈与诊断"
    with TestClient(
        create_app(tmp_path / "cull.sqlite", tmp_path / "thumbs", calibrate=True)
    ) as calibrated:
        assert 'data-calibrate="1"' in calibrated.get("/").text


def test_static_assets_are_served(client: TestClient) -> None:
    assert client.get("/static/app.css").status_code == 200
    script = client.get("/static/app.js")
    assert script.status_code == 200
    for phrase in _FORBIDDEN_IN_PAGE:
        assert phrase not in script.text, f"前端脚本出现锦标赛话术：{phrase}"


def test_session_lists_all_clusters_with_progress_and_disclosure(client: TestClient) -> None:
    payload = _session(client)

    assert payload["progress"] == {"decided": 0, "total": 23}
    assert len(payload["groups"]) == 8
    assert payload["window_s"] == 10
    assert payload["max_span_s"] == 60
    assert payload["scan"]["excluded"] == {"videos": 0, "png": 0, "raw": 0, "sidecars": 0}
    assert payload["dropped"] == []
    first = payload["groups"][0]
    assert set(first) == {
        "id",
        "reason",
        "size",
        "started_at",
        "span_s",
        "max_gap_s",
        "device_key",
        "offset",
        "decided",
        "photos",
        "feedback",
        "feedback_stale",
    }
    assert len(first["photos"]) == first["size"], "时间线要一次拿全成员"


def test_single_cluster_carries_members_and_timezone(client: TestClient) -> None:
    cluster_id = int(_first_group(client)["id"])

    payload = client.get(f"/api/clusters/{cluster_id}").json()

    assert payload["group"]["id"] == cluster_id
    assert len(payload["photos"]) == payload["group"]["size"]
    photo = payload["photos"][0]
    assert photo["taken_offset"] is None, "合成夹具没有偏移 → 页面标时区未知"
    assert photo["decision"] is None
    assert photo["width"] == 1024 and photo["height"] == 768


def test_unknown_cluster_is_404(client: TestClient) -> None:
    assert client.get("/api/clusters/99999").status_code == 404


def test_marking_a_photo_drop_is_immediately_visible(client: TestClient) -> None:
    cluster_id, photo_id = _first_photo(client)

    response = client.post("/api/decisions", json={"photo_id": photo_id, "action": "drop"})

    assert response.status_code == 200
    assert response.json()["decision"]["action"] == "drop"
    state = _session(client)
    assert state["progress"]["decided"] == 1
    assert [entry["photo_id"] for entry in state["dropped"]] == [photo_id]
    detail = client.get(f"/api/clusters/{cluster_id}").json()
    assert detail["photos"][0]["decision"] == "drop"
    assert detail["group"]["decided"] == 1


def test_a_new_client_sees_the_same_state(client: TestClient, tmp_path: Path) -> None:
    _, photo_id = _first_photo(client)
    client.post("/api/decisions", json={"photo_id": photo_id, "action": "drop"})

    fresh = TestClient(create_app(tmp_path / "cull.sqlite", tmp_path / "thumbs"))

    assert _session(fresh)["progress"]["decided"] == 1


def test_deleting_the_marker_undoes_it(client: TestClient) -> None:
    _, photo_id = _first_photo(client)
    client.post("/api/decisions", json={"photo_id": photo_id, "action": "drop"})

    response = client.delete(f"/api/decisions/{photo_id}")

    assert response.status_code == 200
    assert response.json()["decision"]["undone_at"] is not None
    state = _session(client)
    assert state["progress"]["decided"] == 0
    assert state["dropped"] == []


def test_deleting_a_marker_that_does_not_exist_is_404(client: TestClient) -> None:
    _, photo_id = _first_photo(client)

    assert client.delete(f"/api/decisions/{photo_id}").status_code == 404


def test_marking_an_unknown_photo_is_404(client: TestClient) -> None:
    response = client.post("/api/decisions", json={"photo_id": 99999, "action": "drop"})

    assert response.status_code == 404


def test_an_unknown_action_is_rejected(client: TestClient) -> None:
    _, photo_id = _first_photo(client)

    response = client.post("/api/decisions", json={"photo_id": photo_id, "action": "maybe"})

    assert response.status_code == 422, "动作只有 keep/drop，别的写法不能被静默接受"


def test_marking_the_whole_cluster_drop_is_just_n_posts(client: TestClient) -> None:
    cluster_id = int(_first_group(client)["id"])
    photos = client.get(f"/api/clusters/{cluster_id}").json()["photos"]

    for photo in photos:
        assert (
            client.post(
                "/api/decisions", json={"photo_id": photo["id"], "action": "drop"}
            ).status_code
            == 200
        )

    detail = client.get(f"/api/clusters/{cluster_id}").json()
    assert detail["group"]["decided"] == detail["group"]["size"]


def test_thumbnails_are_served_at_both_sizes(client: TestClient) -> None:
    _, photo_id = _first_photo(client)

    for size in (160, 320):
        response = client.get(f"/thumbs/{photo_id}?size={size}")
        assert response.status_code == 200
        assert response.headers["content-type"] == "image/jpeg"
        assert response.content.startswith(b"\xff\xd8")


def test_only_the_two_documented_sizes_are_accepted(client: TestClient) -> None:
    _, photo_id = _first_photo(client)

    assert client.get(f"/thumbs/{photo_id}?size=999").status_code == 422


def test_thumbnail_for_an_unknown_photo_is_404(client: TestClient) -> None:
    assert client.get("/thumbs/99999").status_code == 404


@pytest.mark.parametrize("kind", ["star", "lock"])
def test_mark_routes_persist_are_idempotent_and_undo(client: TestClient, kind: str) -> None:
    cluster_id, photo_id = _first_photo(client)
    body = {"photo_id": photo_id, "kind": kind}
    first = client.post('/api/marks', json=body)
    assert first.status_code == 200
    assert first.json()['mark']['kind'] == kind
    assert client.post('/api/marks', json=body).json() == first.json()
    state = _session(client)
    assert state['progress']['decided'] == 1
    assert state['groups'][0]['photos'][0]['marks'] == [kind]
    assert state['dropped'] == []
    detail = client.get(f'/api/clusters/{cluster_id}').json()
    assert detail['photos'][0]['marks'] == [kind]
    assert detail['group']['decided'] == 1
    undone = client.delete(f'/api/marks/{photo_id}?kind={kind}')
    assert undone.status_code == 200
    assert undone.json()['mark']['undone_at'] is not None
    assert _session(client)['progress']['decided'] == 0
    assert client.delete(f'/api/marks/{photo_id}?kind={kind}').status_code == 404


def test_mark_routes_reject_lock_drop_both_directions(client: TestClient) -> None:
    _, photo_id = _first_photo(client)
    assert client.post('/api/marks', json={'photo_id': photo_id, 'kind': 'lock'}).status_code == 200
    assert client.post('/api/decisions', json={
        'photo_id': photo_id, 'action': 'drop',
    }).status_code == 409
    client.delete(f'/api/marks/{photo_id}?kind=lock')
    assert client.post('/api/decisions', json={
        'photo_id': photo_id, 'action': 'drop',
    }).status_code == 200
    assert client.post('/api/marks', json={'photo_id': photo_id, 'kind': 'lock'}).status_code == 409
    assert client.post('/api/marks', json={'photo_id': photo_id, 'kind': 'star'}).status_code == 200
    assert _session(client)['progress']['decided'] == 1


@pytest.mark.parametrize('body', [
    {}, {'photo_id': 1}, {'photo_id': 1, 'kind': 'maybe'}, {'kind': 'star'},
    {'photo_id': 'bad', 'kind': 'star'},
])
def test_mark_post_validation(client: TestClient, body: dict[str, object]) -> None:
    assert client.post('/api/marks', json=body).status_code == 422


@pytest.mark.parametrize('query', ['', '?kind=maybe'])
def test_mark_delete_requires_valid_kind(client: TestClient, query: str) -> None:
    assert client.delete(f'/api/marks/1{query}').status_code == 422


def test_mark_unknown_photo_is_404(client: TestClient) -> None:
    assert client.post('/api/marks', json={'photo_id': 99999, 'kind': 'star'}).status_code == 404
    assert client.delete('/api/marks/99999?kind=star').status_code == 404


# ------------------------------------------------------- 信号：载荷形状（M2-1 步骤 6）

# 合成夹具在默认切点下一个信号都不触发，所以断言"形状"时用一刀把主张逼出来；
# 切点调高不是结论，只是让断言有对象（M5）。
_FORCE_CLAIMS = signals.Cutoffs(sharpness=1e6)


@pytest.fixture(scope="module")
def rated_db(
    tmp_path_factory: pytest.TempPathFactory, library: LibraryManifest
) -> Path:
    """只扫一个场景（5 张）并评一次分：解码是这些测试里唯一贵的东西，形状与张数无关。"""
    db = tmp_path_factory.mktemp("rated") / "rated.sqlite"
    index.scan_folder(library.library_root / "scene-01", db)
    group.rebuild(db)
    scores.run(db, cutoffs=_FORCE_CLAIMS)
    return db


@pytest.fixture
def rated_client(rated_db: Path, tmp_path: Path) -> TestClient:
    # 每个测试拿一份**库副本**：复制 20KB 比重新扫描 + 评分快一个数量级。
    db = tmp_path / "rated.sqlite"
    shutil.copyfile(rated_db, db)
    return TestClient(create_app(db, tmp_path / "thumbs"))


def test_session_says_honestly_that_no_rate_run_happened(client: TestClient) -> None:
    assert _session(client)["signals"] is None, "没跑过 rate 就是 null，不假装算过"


def test_session_carries_params_counts_and_per_signal_agreement(
    rated_client: TestClient,
) -> None:
    block = _session(rated_client)["signals"]

    assert block is not None
    assert set(block) == {"params", "counts", "agreement"}
    assert set(block["params"]) == {"algo", "cutoffs"}
    assert block["params"]["algo"] == "+".join(
        signals.ALGO[signal] for signal in signals.SIGNALS
    )
    assert block["params"]["cutoffs"] == _FORCE_CLAIMS.as_payload()
    assert block["counts"] == {"flagged": 5, "agree": 0, "disagree": 0, "orphaned": 0}
    agreement = block["agreement"]
    assert [entry["signal"] for entry in agreement] == list(signals.SIGNALS)
    for entry in agreement:
        assert set(entry) == {"signal", "agree", "disagree", "rate"}
        assert entry["rate"] is None, "分母 0 是 null"


def test_photo_payload_carries_only_the_triggered_signals(rated_client: TestClient) -> None:
    groups = _session(rated_client)["groups"]

    for cluster in groups:
        for photo in cluster["photos"]:
            assert [flag["signal"] for flag in photo["signals"]] == ["sharpness"]
            assert set(photo["signals"][0]) == {"signal", "value", "tag", "verdict"}
            assert photo["signals"][0]["tag"] == "blur"
            assert photo["signals"][0]["verdict"] is None


def test_an_untriggered_photo_carries_an_empty_signal_list(client: TestClient) -> None:
    groups = _session(client)["groups"]

    assert all(photo["signals"] == [] for cluster in groups for photo in cluster["photos"])


# ------------------------------------------------------- 信号表态路由（M2-1 步骤 7）


def _first_rated_photo(client: TestClient) -> int:
    return int(_session(client)["groups"][0]["photos"][0]["id"])


def test_signal_verdict_routes_record_change_and_undo(rated_client: TestClient) -> None:
    photo_id = _first_rated_photo(rated_client)
    body = {"signal": "sharpness", "verdict": "agree"}

    first = rated_client.post(f"/api/signals/{photo_id}/verdict", json=body)
    assert first.status_code == 200
    assert first.json()["verdict"]["verdict"] == "agree"
    assert first.json()["verdict"]["algo_at"] == signals.ALGO["sharpness"]
    block = _session(rated_client)["signals"]
    assert block["counts"] == {"flagged": 5, "agree": 1, "disagree": 0, "orphaned": 0}
    assert block["agreement"][0]["rate"] == 1.0

    changed = rated_client.post(
        f"/api/signals/{photo_id}/verdict", json={"signal": "sharpness", "verdict": "disagree"}
    )
    assert changed.status_code == 200
    assert changed.json()["verdict"]["id"] == first.json()["verdict"]["id"], "改判同一个 id"
    assert _session(rated_client)["signals"]["agreement"][0]["rate"] == 0.0

    undone = rated_client.delete(f"/api/signals/{photo_id}/verdict?signal=sharpness")
    assert undone.status_code == 200
    assert undone.json()["verdict"]["undone_at"] is not None
    assert _session(rated_client)["signals"]["counts"] == {
        "flagged": 5,
        "agree": 0,
        "disagree": 0,
        "orphaned": 0,
    }
    assert rated_client.delete(
        f"/api/signals/{photo_id}/verdict?signal=sharpness"
    ).status_code == 404


def test_signal_verdict_for_an_unknown_photo_is_404(rated_client: TestClient) -> None:
    response = rated_client.post(
        "/api/signals/99999/verdict", json={"signal": "sharpness", "verdict": "agree"}
    )

    assert response.status_code == 404


def test_signal_verdict_without_a_claim_is_404(client: TestClient) -> None:
    photo_id = _first_rated_photo(client)

    response = client.post(
        f"/api/signals/{photo_id}/verdict", json={"signal": "sharpness", "verdict": "agree"}
    )

    assert response.status_code == 404, "没有主张就没有可表态的对象"


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"signal": "sharpness"},
        {"verdict": "agree"},
        {"signal": "noise", "verdict": "agree"},
        {"signal": "sharpness", "verdict": "maybe"},
        {"signal": ["sharpness"], "verdict": "agree"},
    ],
)
def test_signal_verdict_post_validation(rated_client: TestClient, body: dict[str, object]) -> None:
    assert rated_client.post("/api/signals/1/verdict", json=body).status_code == 422


@pytest.mark.parametrize("query", ["", "?signal=noise"])
def test_signal_verdict_delete_requires_a_valid_signal(
    rated_client: TestClient, query: str
) -> None:
    assert rated_client.delete(f"/api/signals/1/verdict{query}").status_code == 422


# ------------------------------------------------------- 右栏与顶栏（M2-1 步骤 8）


def test_the_page_carries_a_workbench_instead_of_a_rail(client: TestClient) -> None:
    body = client.get("/").text

    assert 'id="workbench"' in body
    assert 'id="app-rail"' in body, "左侧极简导航 + 暗房画布（2026-11-23 重设计）"
    assert 'id="trash-view"' in body and 'id="library-view"' in body
    assert 'id="wb-100"' in body and 'id="wb-pair"' not in body
    assert "展示默认值，非标定" in body, "一致率旁边必须常挂这句话（M5）"
    assert 'id="only-flagged"' in body
    assert 'id="agreement"' in body


def test_the_page_documents_escape_as_returning_to_the_grid(client: TestClient) -> None:
    body = client.get("/").text

    assert "关大图" not in body
    assert "相册 (Esc)" in body
    assert 'id="view-overview"' in body
    assert 'id="overview-view"' in body


def test_the_script_reads_signals_and_never_computes_them(client: TestClient) -> None:
    script = client.get("/static/app.js").text

    assert "/api/signals/" in script
    assert "还没算过信号" in script, "没跑过 rate 就如实说，不现场算"
    assert "signals.ALGO" not in script
    assert "/full/" in script, "100% 必须请求原图像素，而不是把 1600 放大"
    for phrase in _FORBIDDEN_IN_PAGE:
        assert phrase not in script


def test_the_hidden_rule_still_beats_display_rules(client: TestClient) -> None:
    css = client.get("/static/app.css").text

    assert "[hidden]" in css and "display: none !important" in css


# ------------------------------------------------------- 诊断开关与试用轨迹（M2.5）


def test_the_page_hides_the_calibration_instruments_by_default(client: TestClient) -> None:
    body = client.get("/").text

    assert 'id="diagnostic"' in body, "诊断开关必须在"
    assert 'id="calibrate-card" hidden' in body, "标定卡片默认隐藏"
    assert 'id="agreement" class="agreement" hidden' in body, "一致率默认不出现"
    assert 'id="agreement-note" class="note" hidden' in body
    # 2026-11-19 作者决定：试用备注与「看不清待定」都删掉（试用已结束，出口不再留在产品里）。
    assert 'id="note-input"' not in body
    assert 'id="defer-photo"' not in body


def test_the_script_traces_locally_and_gates_the_votes(client: TestClient) -> None:
    script = client.get("/static/app.js").text

    assert "/api/trials/" in script, "轨迹只发本地路由"
    assert "navigator.sendBeacon" in script, "关页面时最后一笔也要落库"
    assert "state.diagnostic" in script
    assert "sendBeacon(\"https" not in script
    for word in ("analytics", "gtag", "sentry", "http://", "https://"):
        assert word not in script, f"轨迹不许外发：{word}"


def test_the_trace_route_is_the_only_new_one(rated_client: TestClient) -> None:
    response = rated_client.post(
        "/api/trials/s-abc12345/events",
        json={"events": [{"seq": 1, "kind": "session_start"}]},
    )

    assert response.status_code == 200
    assert response.json()["append"]["appended"] == 1


# ------------------------------------------------------- 工作台（2026-11-19 重设计 S1）


def test_large_previews_are_served_for_the_workbench(client: TestClient) -> None:
    _, photo_id = _first_photo(client)

    for size in (960, 1600):
        response = client.get(f"/thumbs/{photo_id}?size={size}")
        assert response.status_code == 200
        assert response.content.startswith(b"\xff\xd8")


def test_full_preview_keeps_the_original_pixel_size(client: TestClient) -> None:
    from io import BytesIO

    from PIL import Image

    _, photo_id = _first_photo(client)

    response = client.get(f"/full/{photo_id}")

    assert response.status_code == 200
    assert response.headers["content-type"] == "image/jpeg"
    with Image.open(BytesIO(response.content)) as decoded:
        assert decoded.size == (1024, 768), "100% 是原图像素：合成夹具就是 1024×768"


def test_full_preview_for_an_unknown_photo_is_404(client: TestClient) -> None:
    assert client.get("/full/99999").status_code == 404


def test_the_workbench_keeps_the_grid_card_markup(client: TestClient) -> None:
    body = client.get("/").text

    assert 'id="timeline"' in body, "网格仍是默认态"
    assert 'class="photos"' not in body, "网格由脚本渲染，模板只提供容器"


def test_quarantine_routes_preview_purge_list_and_restore(
    writable_library: LibraryManifest, tmp_path: Path
) -> None:
    db = tmp_path / "cull.sqlite"
    index.scan_folder(writable_library.library_root, db)
    group.rebuild(db)
    with TestClient(create_app(db, tmp_path / "thumbs")) as local:
        target = _session(local)["groups"][0]["photos"][0]
        photo_id = int(target["id"])
        photo_path = Path(str(target["path"]))
        drop_res = local.post("/api/decisions", json={"photo_id": photo_id, "action": "drop"})
        assert drop_res.status_code == 200

        preview = local.get("/api/quarantine/preview")
        assert preview.status_code == 200
        assert preview.json()["preview"]["count"] == 1
        assert photo_path.exists()

        # 未确认不允许移出
        assert local.post("/api/quarantine/purge", json={"confirm": False}).status_code == 422

        purged = local.post("/api/quarantine/purge", json={"confirm": True})
        assert purged.status_code == 200
        assert purged.json()["purge"]["moved"] == 1
        assert not photo_path.exists()
        assert _session(local)["dropped"] == []
        assert _session(local)["scan"]["quarantined"] == 1

        batches = local.get("/api/quarantine/batches")
        assert batches.status_code == 200
        assert len(batches.json()["batches"]) == 1
        batch_id = int(batches.json()["batches"][0]["id"])
        assert batches.json()["batches"][0]["active_count"] == 1

        # 参数校验
        assert local.post("/api/quarantine/restore", json={}).status_code == 422
        assert local.post(
            "/api/quarantine/restore", json={"batch_id": 1, "photo_id": 1}
        ).status_code == 422
        assert local.post("/api/quarantine/restore", json={"batch_id": 999}).status_code == 404

        restored = local.post("/api/quarantine/restore", json={"batch_id": batch_id})
        assert restored.status_code == 200
        assert restored.json()["restore"]["restored"] == 1
        assert photo_path.exists()
        assert _session(local)["scan"]["quarantined"] == 0


# ------------------------------------------------------- 工作区与启动引导页 API


def test_unloaded_workspace_serves_launch_page_and_returns_409_for_data_apis(
    tmp_path: Path,
) -> None:
    recent_file = tmp_path / "recent.json"
    with TestClient(create_app(None, None, recent_file=recent_file)) as local:
        page = local.get("/")
        assert page.status_code == 200
        assert 'data-loaded="0"' in page.text
        assert 'id="launch-view"' in page.text

        ws = local.get("/api/workspace")
        assert ws.status_code == 200
        payload = ws.json()
        assert payload["loaded"] is False
        assert payload["folder"] is None
        assert payload["db_path"] is None
        assert payload["recent"] == []

        session_res = local.get("/api/session")
        assert session_res.status_code == 409
        assert "未选择图库" in session_res.json()["detail"]
        assert local.get("/api/clusters/1").status_code == 409


def test_workspace_open_valid_and_invalid_folder_and_persists_recent(
    writable_library: LibraryManifest, tmp_path: Path
) -> None:
    recent_file = tmp_path / "recent.json"
    folder = writable_library.library_root / "scene-01"

    with TestClient(create_app(None, None, recent_file=recent_file)) as local:
        bad = local.post("/api/workspace/open", json={"folder": str(tmp_path / "missing")})
        assert bad.status_code == 400

        opened = local.post("/api/workspace/open", json={"folder": str(folder)})
        assert opened.status_code == 200
        data = opened.json()
        assert data["folder"] == str(folder.resolve())
        assert data["photos"] == 5
        assert data["clusters"] == 1
        assert data["hashed"] == 5
        assert (folder / ".cull" / "cull.sqlite").is_file()

        ws = local.get("/api/workspace").json()
        assert ws["loaded"] is True
        assert ws["folder"] == str(folder.resolve())
        assert len(ws["recent"]) == 1
        assert ws["recent"][0]["name"] == "scene-01"
        assert ws["recent"][0]["total_photos"] == 5
        assert ws["recent"][0]["total_clusters"] == 1

        session = _session(local)
        assert session["progress"] == {"decided": 0, "total": 5}

    # 重启空应用后，最近记录仍可读取
    with TestClient(create_app(None, None, recent_file=recent_file)) as fresh:
        ws = fresh.get("/api/workspace").json()
        assert ws["loaded"] is False
        assert len(ws["recent"]) == 1
        assert ws["recent"][0]["folder"] == str(folder.resolve())


def test_workspace_pick_folder_handles_macos_and_non_macos(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import subprocess
    import sys
    from types import SimpleNamespace

    recent_file = tmp_path / "recent.json"
    with TestClient(create_app(None, None, recent_file=recent_file)) as local:
        monkeypatch.setattr(sys, "platform", "linux")
        assert local.post("/api/workspace/pick-folder").status_code == 501

        monkeypatch.setattr(sys, "platform", "darwin")
        monkeypatch.setattr(
            subprocess,
            "run",
            lambda *args, **kwargs: SimpleNamespace(returncode=1, stdout="", stderr="-128"),
        )
        cancelled = local.post("/api/workspace/pick-folder")
        assert cancelled.status_code == 200
        assert cancelled.json() == {"folder": None, "cancelled": True}

        monkeypatch.setattr(
            subprocess,
            "run",
            lambda *args, **kwargs: SimpleNamespace(
                returncode=0, stdout="/tmp/my-photos/\n", stderr=""
            ),
        )
        picked = local.post("/api/workspace/pick-folder")
        assert picked.status_code == 200
        assert picked.json() == {"folder": "/tmp/my-photos", "cancelled": False}


# ------------------------------------------------------- 分组设置与视觉嵌入路由


def test_clustering_routes_rebuild_and_embed_status(
    writable_library: LibraryManifest,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CULL_MODEL_DIR", str(tmp_path / "empty-models"))
    folder = writable_library.library_root / "scene-01"
    db = tmp_path / "cull.sqlite"
    index.scan_folder(folder, db)
    scores.run(db)
    group.rebuild(db, window_s=10)

    with TestClient(create_app(db, tmp_path / "thumbs")) as local:
        session_data = _session(local)
        clustering = session_data["clustering"]
        assert clustering["mode"] == "auto"
        assert clustering["window_s"] == 10
        assert clustering["total_photos"] == 5
        assert len(clustering["models"]) == 2
        assert all(model["available"] is False for model in clustering["models"])

        # 本地无模型时 POST /api/embed 返回 409 而不是静默联网
        embed_res = local.post("/api/embed", json={"model": "dinov2-small/1"})
        assert embed_res.status_code == 409

        # 先标一张不要，验证在线重分组不丢决策
        first_photo_id = session_data["groups"][0]["photos"][0]["id"]
        assert local.post(
            "/api/decisions", json={"photo_id": first_photo_id, "action": "drop"}
        ).status_code == 200

        rebuilt = local.post(
            "/api/group/rebuild",
            json={
                "mode": "time",
                "window_s": 0,
                "phash_threshold": 6,
                "visual_threshold": 0.85,
                "max_group_size": 12,
            },
        )
        assert rebuilt.status_code == 200
        assert rebuilt.json()["group"]["mode"] == "time"
        assert rebuilt.json()["group"]["clusters"] == 5

        after = _session(local)
        assert after["clustering"]["mode"] == "time"
        assert after["clustering"]["window_s"] == 0
        assert after["clustering"]["max_group_size"] == 12
        assert len(after["dropped"]) == 1
        assert after["dropped"][0]["photo_id"] == first_photo_id


# ------------------------------------------------------- Live Photo 单段 Range

_LIVE_BYTES = bytes(range(256)) * 400  # 102400 字节，跨多个 64KB 分块


def _live_client(
    library: LibraryManifest, tmp_path: Path
) -> tuple[TestClient, int, Path]:
    """一张带同名 .MOV 的主图；只走公开 HTTP/索引入口，不碰内部函数。"""
    folder = tmp_path / "live-export"
    folder.mkdir()
    frame = library.by_group("scene-01")[0].path.read_bytes()
    (folder / "IMG_1234.JPG").write_bytes(frame)
    live_path = folder / "IMG_1234.MOV"
    live_path.write_bytes(_LIVE_BYTES)
    db = tmp_path / "live.sqlite"
    index.scan_folder(folder, db)
    group.rebuild(db)
    client = TestClient(create_app(db, tmp_path / "live-thumbs"))
    photo_id = int(_session(client)["groups"][0]["photos"][0]["id"])
    return client, photo_id, live_path


def test_session_and_cluster_expose_live_flag_and_companion_names(
    library: LibraryManifest, tmp_path: Path
) -> None:
    client, photo_id, _ = _live_client(library, tmp_path)
    session = _session(client)
    photo = next(
        item
        for group in session["groups"]
        for item in group["photos"]
        if item["id"] == photo_id
    )
    expected = [{"kind": "live-photo", "name": "IMG_1234.MOV"}]
    assert photo["has_live"] is True
    assert photo["companions"] == expected
    assert all(set(entry) == {"kind", "name"} for entry in photo["companions"]), (
        "伴生摘要只下发 kind 与文件名，绝不暴露绝对路径"
    )

    cluster_id = int(session["groups"][0]["id"])
    detail = client.get(f"/api/clusters/{cluster_id}").json()
    detail_photo = next(item for item in detail["photos"] if item["id"] == photo_id)
    assert detail_photo["has_live"] is True
    assert detail_photo["companions"] == expected


def test_live_route_serves_full_file_with_accept_ranges(
    library: LibraryManifest, tmp_path: Path
) -> None:
    client, photo_id, _ = _live_client(library, tmp_path)

    response = client.get(f"/live/{photo_id}")

    assert response.status_code == 200
    assert response.headers["accept-ranges"] == "bytes"
    assert response.headers["content-type"] == "video/quicktime"
    assert response.headers["content-length"] == str(len(_LIVE_BYTES))
    assert response.content == _LIVE_BYTES


@pytest.mark.parametrize(
    ("range_header", "start", "end"),
    [
        ("bytes=10-19", 10, 19),
        ("bytes=65530-", 65530, len(_LIVE_BYTES) - 1),
        ("bytes=-10", len(_LIVE_BYTES) - 10, len(_LIVE_BYTES) - 1),
        ("bytes=0-999999", 0, len(_LIVE_BYTES) - 1),
    ],
)
def test_live_route_serves_single_range_206(
    library: LibraryManifest,
    tmp_path: Path,
    range_header: str,
    start: int,
    end: int,
) -> None:
    client, photo_id, _ = _live_client(library, tmp_path)

    response = client.get(f"/live/{photo_id}", headers={"Range": range_header})

    assert response.status_code == 206
    assert response.headers["accept-ranges"] == "bytes"
    assert response.headers["content-type"] == "video/quicktime"
    assert response.headers["content-range"] == f"bytes {start}-{end}/{len(_LIVE_BYTES)}"
    assert response.headers["content-length"] == str(end - start + 1)
    assert response.content == _LIVE_BYTES[start : end + 1]


@pytest.mark.parametrize(
    "range_header",
    ["bytes=999999-", "bytes=0-1,5-6", "bytes=abc", "bytes=-0"],
)
def test_live_route_rejects_invalid_or_multi_range_416(
    library: LibraryManifest, tmp_path: Path, range_header: str
) -> None:
    client, photo_id, _ = _live_client(library, tmp_path)

    response = client.get(f"/live/{photo_id}", headers={"Range": range_header})

    assert response.status_code == 416
    assert response.headers["accept-ranges"] == "bytes"
    assert response.headers["content-range"] == f"bytes */{len(_LIVE_BYTES)}"


def test_live_route_404_without_live_companion(client: TestClient) -> None:
    _, photo_id = _first_photo(client)

    assert client.get(f"/live/{photo_id}").status_code == 404
    assert client.get("/live/99999").status_code == 404


def test_live_route_404_when_file_is_missing_on_disk(
    library: LibraryManifest, tmp_path: Path
) -> None:
    client, photo_id, live_path = _live_client(library, tmp_path)
    live_path.unlink()

    assert client.get(f"/live/{photo_id}").status_code == 404


def test_workspace_pick_folder_supports_windows_and_rejects_linux(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    import subprocess

    from cull import review as review_mod

    seen: list[tuple[list[str], dict[str, object]]] = []

    def fake_run(
        cmd: list[str], **kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        seen.append((list(cmd), dict(kwargs)))
        return subprocess.CompletedProcess(
            cmd, 0, stdout="E:\\01照片\\三亚\r\n", stderr=""
        )

    monkeypatch.setattr(review_mod.sys, "platform", "win32")
    monkeypatch.setattr(review_mod.subprocess, "run", fake_run)
    assert client.get("/api/workspace").json()["can_pick_folder"] is True
    picked = client.post("/api/workspace/pick-folder")
    assert picked.status_code == 200
    assert picked.json() == {"folder": "E:\\01照片\\三亚", "cancelled": False}
    assert seen
    cmd, kwargs = seen[0]
    assert "-STA" in cmd
    assert kwargs.get("encoding") == "utf-8"

    monkeypatch.setattr(review_mod.sys, "platform", "linux")
    assert client.get("/api/workspace").json()["can_pick_folder"] is False
    assert client.post("/api/workspace/pick-folder").status_code == 501


def test_default_reveal_dir_uses_startfile_on_windows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cull import review as review_mod

    target = tmp_path / "cache"
    target.mkdir()
    opened: list[str] = []

    monkeypatch.setattr(review_mod.sys, "platform", "win32")
    monkeypatch.setattr(review_mod.os, "startfile", opened.append, raising=False)
    ok, detail = review_mod._default_reveal_dir(target)
    assert (ok, detail) == (True, "")
    assert opened == [str(target)]

    def fail_startfile(_path: str) -> None:
        raise OSError("shell unavailable")

    monkeypatch.setattr(review_mod.os, "startfile", fail_startfile, raising=False)
    ok_fail, detail_fail = review_mod._default_reveal_dir(target)
    assert ok_fail is False
    assert "shell unavailable" in detail_fail


def test_workspace_open_strips_surrounding_quotes_from_copy_as_path(
    tmp_path: Path,
) -> None:
    folder = tmp_path / "Quoted Photos"
    folder.mkdir()
    Image.new("RGB", (32, 32), (200, 100, 50)).save(folder / "a.jpg", "JPEG")
    with TestClient(
        create_app(None, None, recent_file=tmp_path / "recent.json", auto_index_search=False)
    ) as local:
        resp = local.post("/api/workspace/open", json={"folder": f'"{folder}"'})
        assert resp.status_code == 200
        assert Path(resp.json()["folder"]) == folder.resolve()


# ------------------------------------------------------- 实时进度与回调契约


def test_progress_route_reports_the_idle_snapshot(client: TestClient) -> None:
    response = client.get("/api/progress")

    assert response.status_code == 200
    assert response.json() == {
        "active": False,
        "task": None,
        "stage": None,
        "stage_label": "",
        "done": 0,
        "total": 0,
        "percent": None,
        "message": "",
    }


def test_scan_progress_callback_reports_every_candidate_in_order(
    library: LibraryManifest, tmp_path: Path
) -> None:
    db = tmp_path / "cull.sqlite"
    calls: list[tuple[int, int]] = []

    index.scan_folder(
        library.library_root / "scene-01",
        db,
        on_progress=lambda done, total: calls.append((done, total)),
    )

    assert calls
    total = calls[-1][1]
    assert calls == [(done, total) for done in range(1, total + 1)]


def test_rate_progress_callback_reports_every_photo_in_order(
    library: LibraryManifest, tmp_path: Path
) -> None:
    db = tmp_path / "cull.sqlite"
    index.scan_folder(library.library_root / "scene-01", db)
    calls: list[tuple[int, int]] = []

    report = scores.run(db, on_progress=lambda done, total: calls.append((done, total)))

    assert report.photos > 0
    assert calls == [(done, report.photos) for done in range(1, report.photos + 1)]


class _TinyEmbedder:
    kind = embed.DEFAULT_MODEL_KIND
    dim = 4

    def encode_batch(self, images: list[Image.Image]) -> list[tuple[float, ...]]:
        return [(1.0, 2.0, 3.0, 1.0) for _ in images]


def test_embed_progress_callback_reports_compute_and_reuse_batches(
    library: LibraryManifest, tmp_path: Path
) -> None:
    db = tmp_path / "cull.sqlite"
    index.scan_folder(library.library_root / "scene-01", db)
    first_calls: list[tuple[int, int]] = []

    first = embed.embed_library(
        db,
        embedder=_TinyEmbedder(),
        batch_size=2,
        on_progress=lambda done, total: first_calls.append((done, total)),
    )

    assert first.computed == first.photos == 5
    assert first_calls == [(2, 5), (4, 5), (5, 5)]

    reused_calls: list[tuple[int, int]] = []
    second = embed.embed_library(
        db,
        embedder=_TinyEmbedder(),
        batch_size=2,
        on_progress=lambda done, total: reused_calls.append((done, total)),
    )

    assert second.reused == 5
    assert reused_calls == [(5, 5)]


def test_workspace_remove_recent_only_edits_history(
    library: LibraryManifest, tmp_path: Path
) -> None:
    recent_file = tmp_path / "recent.json"
    app = create_app(None, tmp_path / "thumbs", recent_file=recent_file)
    with TestClient(app) as tc:
        folder = str(library.library_root / "scene-01")
        opened = tc.post("/api/workspace/open", json={"folder": folder})
        assert opened.status_code == 200
        assert any(item["folder"] == folder for item in tc.get("/api/workspace").json()["recent"])

        removed = tc.post("/api/workspace/recent/remove", json={"folder": folder})
        assert removed.status_code == 200
        assert all(item["folder"] != folder for item in removed.json()["recent"])
        assert (library.library_root / "scene-01").is_dir()


def test_overview_endpoint_summarizes_photos_savings_groups_and_quarantine(
    writable_library: LibraryManifest, tmp_path: Path
) -> None:
    folder = writable_library.library_root / "scene-01"
    db = tmp_path / "cull.sqlite"
    index.scan_folder(folder, db)
    group.rebuild(db, window_s=10)
    scores.run(db)

    app = create_app(db, tmp_path / "thumbs")
    with TestClient(app) as tc:
        # 诚实口径与去标定量具守卫
        page = tc.get("/").text
        assert "已省空间" not in page
        assert "瑕疵排雷命中" not in page
        assert "预计可释放空间" in page

        initial = tc.get("/api/overview")
        assert initial.status_code == 200
        data = initial.json()
        core = data["core"]
        photos = core["photos"]
        assert photos["total"] == 5
        assert photos["active"] == 5
        assert photos["quarantined"] == 0
        assert photos["has_activity"] is False
        # 严格互斥四分区不变量
        assert (
            photos["quarantined"]
            + photos["dropped"]
            + photos["kept_viewed"]
            + photos["unviewed"]
            == photos["total"]
        )
        assert core["bytes"]["total"] > 0
        assert core["bytes"]["releasable"] == 0
        assert core["groups"]["total"] >= 1
        assert len(core["by_day"]) >= 1
        for d in core["by_day"]:
            assert (
                d["quarantined"] + d["dropped"] + d["kept_viewed"] + d["unviewed"]
                == d["total"]
            )
        # facets 仅返回 count > 0 的项
        assert all(f["count"] > 0 for f in data["facets"])

        # 标 2 张不要、1 张星标、1 张保护，浏览 2 张（含星标与不要，验证重叠不破坏互斥）
        session = tc.get("/api/session").json()
        photo_ids = [p["id"] for g in session["groups"] for p in g["photos"]]
        r1 = tc.post("/api/decisions", json={"photo_id": photo_ids[0], "action": "drop"})
        r2 = tc.post("/api/decisions", json={"photo_id": photo_ids[1], "action": "drop"})
        r3 = tc.post("/api/marks", json={"photo_id": photo_ids[2], "kind": "star"})
        r4 = tc.post("/api/marks", json={"photo_id": photo_ids[3], "kind": "lock"})
        # 星标与不要同时存在于同一张照片上时，主分区仍必须严格等于 total
        r5 = tc.post("/api/marks", json={"photo_id": photo_ids[0], "kind": "star"})
        assert all(r.status_code == 200 for r in (r1, r2, r3, r4, r5))
        assert tc.put(f"/api/photos/{photo_ids[0]}/viewed").status_code == 200
        assert tc.put(f"/api/photos/{photo_ids[2]}/viewed").status_code == 200

        mid = tc.get("/api/overview").json()["core"]
        mp = mid["photos"]
        assert mp["dropped"] == 2
        assert mp["starred"] == 2
        assert mp["locked"] == 1
        assert mp["kept_viewed"] == 1
        assert mp["unviewed"] == 2
        assert (
            mp["quarantined"] + mp["dropped"] + mp["kept_viewed"] + mp["unviewed"]
            == mp["total"]
            == 5
        )
        assert mp["has_activity"] is True
        assert mid["bytes"]["releasable"] == mid["bytes"]["dropped"] > 0

        # 执行同盘隔离：2 张从待删变为已隔离，总原始体量保持 5 张不变
        purged = tc.post("/api/quarantine/purge", json={"confirm": True})
        assert purged.status_code == 200
        after = tc.get("/api/overview").json()["core"]
        ap = after["photos"]
        assert ap["total"] == 5
        assert ap["active"] == 3
        assert ap["quarantined"] == 2
        assert ap["dropped"] == 0
        assert (
            ap["quarantined"] + ap["dropped"] + ap["kept_viewed"] + ap["unviewed"]
            == ap["total"]
        )
        assert after["bytes"]["quarantined"] > 0
        assert after["bytes"]["releasable"] == after["bytes"]["quarantined"]
        assert after["bytes"]["total"] == mid["bytes"]["total"]


def test_overview_endpoint_handles_empty_library(tmp_path: Path) -> None:
    empty_dir = tmp_path / "empty"
    empty_dir.mkdir()
    db = tmp_path / "cull.sqlite"
    index.scan_folder(empty_dir, db)
    group.rebuild(db, window_s=10)

    app = create_app(db, tmp_path / "thumbs")
    with TestClient(app) as tc:
        resp = tc.get("/api/overview")
        assert resp.status_code == 200
        data = resp.json()
        core = data["core"]
        assert core["photos"]["total"] == 0
        assert core["photos"]["has_activity"] is False
        assert core["bytes"]["total"] == 0
        assert core["bytes"]["releasable"] == 0
        assert core["by_day"] == []
        assert data["facets"] == []


# ------------------------------------------------------- 视频流、兼容转码、总览 facet 与一键安装


def test_video_routes_stream_range_compat_poster_overview_and_setup(
    library: LibraryManifest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cull import config as cull_config
    from test_video import _FAKE_JPEG, _FAKE_MP4, FakeVideoBackend

    folder = tmp_path / "video-http"
    folder.mkdir()
    frame = library.by_group("scene-01")[0].path.read_bytes()
    (folder / "IMG_1001.JPG").write_bytes(frame)
    (folder / "IMG_1001.MOV").write_bytes(_LIVE_BYTES)
    video_bytes = b"0123456789" * 100
    (folder / "clip.mp4").write_bytes(video_bytes)

    backend = FakeVideoBackend(available=True)
    db = tmp_path / "cull.sqlite"
    index.scan_folder(folder, db, video_backend=backend)
    group.rebuild(db, window_s=10)

    app = create_app(db, tmp_path / "thumbs", video_backend=backend)
    with TestClient(app) as tc:
        ws = tc.get("/api/workspace").json()
        assert ws["video_available"] is True

        sess = tc.get("/api/session").json()
        assert sess["video_available"] is True
        all_items = [p for g in sess["groups"] for p in g["photos"]]
        photo_item = next(p for p in all_items if p["media_kind"] == "photo")
        video_item = next(p for p in all_items if p["media_kind"] == "video")
        assert photo_item["duration_ms"] is None
        assert video_item["duration_ms"] == 12_500

        # Overview 包含 video facet
        ov = tc.get("/api/overview").json()
        video_facets = [f for f in ov["facets"] if f["id"] == "video"]
        assert video_facets == [
            {
                "id": "video",
                "kind": "media",
                "label": "视频",
                "unit": "个",
                "count": 1,
                "filter": {"media": "video"},
            }
        ]

        vid_id = int(video_item["id"])
        photo_id = int(photo_item["id"])

        # GET /video/{id} 全量 200 / 单段 Range 206 / 越界 416 / 非视频或不存在 404
        full_resp = tc.get(f"/video/{vid_id}")
        assert full_resp.status_code == 200
        assert full_resp.headers["content-type"] == "video/mp4"
        assert full_resp.headers["accept-ranges"] == "bytes"
        assert full_resp.content == video_bytes

        part_resp = tc.get(f"/video/{vid_id}", headers={"Range": "bytes=10-19"})
        assert part_resp.status_code == 206
        assert part_resp.headers["content-range"] == f"bytes 10-19/{len(video_bytes)}"
        assert part_resp.content == video_bytes[10:20]

        assert tc.get(f"/video/{vid_id}", headers={"Range": "bytes=99999-"}).status_code == 416
        assert tc.get(f"/video/{photo_id}").status_code == 404
        assert tc.get("/video/99999").status_code == 404

        # GET /video/{id}?compat=1 与 GET /live/{id}?compat=1 走按需转码缓存
        compat_vid = tc.get(f"/video/{vid_id}?compat=1")
        assert compat_vid.status_code == 200
        assert compat_vid.headers["content-type"] == "video/mp4"
        assert compat_vid.content == _FAKE_MP4

        compat_live = tc.get(f"/live/{photo_id}?compat=1")
        assert compat_live.status_code == 200
        assert compat_live.headers["content-type"] == "video/mp4"
        assert compat_live.content == _FAKE_MP4

        # GET /thumbs/{vid_id} 走封面抽帧
        thumb_resp = tc.get(f"/thumbs/{vid_id}?size=320")
        assert thumb_resp.status_code == 200
        assert thumb_resp.content == _FAKE_JPEG

        # POST /api/video/setup 已就绪直接返回 ok
        setup_ok = tc.post("/api/video/setup")
        assert setup_ok.status_code == 200
        assert setup_ok.json()["ok"] is True
        assert setup_ok.json()["video_available"] is True

    # 未安装 video 扩展时：?compat=1 返回 501，封面 404，setup 失败返回 503 + 命令提示
    unavailable = FakeVideoBackend(available=False)
    app_unavail = create_app(
        db,
        tmp_path / "thumbs-unavail",
        video_backend=unavailable,
        video_cache_root=tmp_path / "vcache-unavail",
    )
    with TestClient(app_unavail) as tc_u:
        assert tc_u.get("/api/workspace").json()["video_available"] is False
        assert tc_u.get("/api/session").json()["video_available"] is False
        assert tc_u.get(f"/video/{vid_id}?compat=1").status_code == 501
        assert tc_u.get(f"/live/{photo_id}?compat=1").status_code == 501
        assert tc_u.get(f"/thumbs/{vid_id}?size=320").status_code == 404

        monkeypatch.setattr(
            cull_config,
            "install_video_extra",
            lambda: (False, "未检测到 uv，请手动安装：uv sync"),
        )
        setup_fail = tc_u.post("/api/video/setup")
        assert setup_fail.status_code == 503
        fail_body = setup_fail.json()
        assert fail_body["ok"] is False
        assert fail_body["command"] == "uv sync"
        assert "uv sync" in fail_body["error"]

        # 无视频库时 overview 不含 video facet
        empty_folder = tmp_path / "photos-only"
        empty_folder.mkdir()
        (empty_folder / "only.jpg").write_bytes(frame)
        db_only = tmp_path / "only.sqlite"
        index.scan_folder(empty_folder, db_only, video_backend=unavailable)
        group.rebuild(db_only)
        with TestClient(create_app(db_only, tmp_path / "t-only")) as tc_only:
            facets = tc_only.get("/api/overview").json()["facets"]
            assert not any(f["id"] == "video" for f in facets)


def test_workspace_cache_info_and_reveal_cache_route(
    library: LibraryManifest, tmp_path: Path
) -> None:
    recent_file = tmp_path / "recent.json"
    with TestClient(create_app(None, None, recent_file=recent_file)) as unloaded:
        ws = unloaded.get("/api/workspace").json()
        assert ws["cache_info"] is None
        assert unloaded.post("/api/workspace/reveal-cache").status_code == 409

    folder = tmp_path / "cache-album"
    folder.mkdir()
    (folder / "IMG_0001.JPG").write_bytes(library.by_group("scene-01")[0].path.read_bytes())
    cache_dir = folder / ".cull"
    db = cache_dir / "cull.sqlite"
    thumbs_dir = cache_dir / "thumbs"
    video_cache_dir = cache_dir / "video_cache"
    index.scan_folder(folder, db)
    group.rebuild(db)

    (thumbs_dir / "ab").mkdir(parents=True, exist_ok=True)
    (thumbs_dir / "ab" / "sample.jpg").write_bytes(b"x" * 123)
    (video_cache_dir / "cd").mkdir(parents=True, exist_ok=True)
    (video_cache_dir / "cd" / "sample.mp4").write_bytes(b"y" * 456)

    revealed: list[Path] = []
    app_ok = create_app(
        db,
        thumbs_dir,
        video_cache_root=video_cache_dir,
        reveal_dir=lambda target: (revealed.append(target) or True, ""),
    )
    with TestClient(app_ok) as tc:
        ws_info = tc.get("/api/workspace").json()["cache_info"]
        sess_info = tc.get("/api/session").json()["cache_info"]
        assert ws_info == sess_info
        assert ws_info["cache_dir"] == str(cache_dir.resolve())
        assert ws_info["db_bytes"] > 0
        assert ws_info["thumbs_bytes"] == 123
        assert ws_info["video_cache_bytes"] == 456
        assert ws_info["total_bytes"] == (
            ws_info["db_bytes"] + ws_info["thumbs_bytes"] + ws_info["video_cache_bytes"]
        )

        ok_resp = tc.post("/api/workspace/reveal-cache")
        assert ok_resp.status_code == 200
        assert ok_resp.json() == {"ok": True, "cache_dir": str(cache_dir.resolve())}
        assert revealed == [cache_dir.resolve()]

    app_fail = create_app(
        db,
        thumbs_dir,
        video_cache_root=video_cache_dir,
        reveal_dir=lambda _target: (False, "finder unavailable"),
    )
    with TestClient(app_fail) as tc_fail:
        fail_resp = tc_fail.post("/api/workspace/reveal-cache")
        assert fail_resp.status_code == 503
        assert fail_resp.json() == {
            "ok": False,
            "cache_dir": str(cache_dir.resolve()),
            "detail": "finder unavailable",
        }


def test_session_exposes_sharpness_for_rated_photos_and_none_for_unrated_or_videos(
    library: LibraryManifest, tmp_path: Path
) -> None:
    from test_video import FakeVideoBackend

    folder = tmp_path / "sharpness-album"
    folder.mkdir()
    (folder / "IMG_0001.JPG").write_bytes(library.by_group("scene-01")[0].path.read_bytes())
    (folder / "clip.mp4").write_bytes(b"video-bytes")
    db = tmp_path / "cull.sqlite"
    backend = FakeVideoBackend(available=True)
    index.scan_folder(folder, db, video_backend=backend)
    group.rebuild(db, window_s=10)

    # 未运行 rate 前，照片与视频的 sharpness 均为 None
    with TestClient(create_app(db, tmp_path / "thumbs", video_backend=backend)) as tc:
        before_items = [p for g in tc.get("/api/session").json()["groups"] for p in g["photos"]]
        assert all("sharpness" in item and item["sharpness"] is None for item in before_items)

    # 运行 rate 后，照片有 float 清晰度值，视频仍为 None
    scores.run(db)
    with TestClient(create_app(db, tmp_path / "thumbs", video_backend=backend)) as tc:
        after_items = [p for g in tc.get("/api/session").json()["groups"] for p in g["photos"]]
        photo_item = next(p for p in after_items if p["media_kind"] == "photo")
        video_item = next(p for p in after_items if p["media_kind"] == "video")
        assert isinstance(photo_item["sharpness"], float)
        assert isinstance(photo_item["highlight_clip"], float)
        assert isinstance(photo_item["shadow_clip"], float)
        assert video_item["sharpness"] is None
        assert video_item["highlight_clip"] is None
        assert video_item["shadow_clip"] is None


def test_semantic_search_place_and_index_routes_and_cli(
    library: LibraryManifest,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import struct
    from collections.abc import Sequence

    from PIL import Image

    from cli_harness import json_payload, run_cull
    from cull import semantic
    from test_video import FakeVideoBackend

    class _FakeEncoder:
        kind = semantic.SIGLIP2_KIND
        dim = 4

        def __init__(self, *, available: bool = True) -> None:
            self._available = available

        def is_available(self) -> bool:
            return self._available

        def encode_images(self, images: Sequence[Image.Image]) -> list[bytes]:
            out: list[bytes] = []
            for img in images:
                r = float(img.getpixel((0, 0))[0])  # type: ignore[index]
                vec = (1.0, 0.0, 0.0, 0.0) if r > 128 else (0.0, 1.0, 0.0, 0.0)
                out.append(struct.pack("<4f", *vec))
            return out

        def encode_text(self, text: str) -> list[float]:
            if "早饭" in text:
                return [1.0, 0.0, 0.0, 0.0]
            return [0.0, 1.0, 0.0, 0.0]

    class _FakeKeyframeBackend(FakeVideoBackend):
        def extract_keyframes(
            self, path: Path, *, duration_ms: int | None, max_frames: int = 40
        ) -> list[tuple[int, Image.Image]]:
            return [
                (0, Image.new("RGB", (8, 8), (10, 10, 10))),
                (4000, Image.new("RGB", (8, 8), (240, 240, 240))),
            ]

    folder = tmp_path / "library"
    sub = folder / "2026_三亚"
    sub.mkdir(parents=True)
    img_path = sub / "IMG_0001.JPG"
    img_path.write_bytes(library.by_group("scene-01")[0].path.read_bytes())
    vid_path = sub / "VID_0001.MOV"
    vid_path.write_bytes(b"fake-video-bytes")

    db = folder / ".cull" / "cull.sqlite"
    backend = _FakeKeyframeBackend(available=True)
    index.scan_folder(folder, db, video_backend=backend)
    group.rebuild(db, window_s=10)

    with TestClient(
        create_app(
            db,
            tmp_path / "t1",
            video_backend=backend,
            semantic_encoder=_FakeEncoder(available=False),
            auto_index_search=False,
        )
    ) as tc_unavail:
        # 1. 无权重时 /api/search/index 启动后台任务、仍能回填目录地点
        idx_res = tc_unavail.post("/api/search/index")
        assert idx_res.status_code == 200
        idx_status = _wait_for_index_state(tc_unavail, {"done", "error", "paused"})
        assert idx_status["state"] == "done"
        assert idx_status["places_total"] == 2
        assert idx_status["places_done"] == 2
        assert idx_status["encoder_available"] is False

        # 2. 纯地点查询无权重仍可工作
        place_only = tc_unavail.get("/api/search", params={"q": "三亚"})
        assert place_only.status_code == 200
        place_body = place_only.json()
        assert place_body["encoder_available"] is False
        assert place_body["parsed"] == {
            "place_filter": "三亚",
            "media_filter": None,
            "semantic_query": "",
            "person_filter": None,
        }
        assert place_body["known_places"] == ["三亚"]
        assert place_body["known_persons"] == []
        assert len(place_body["items"]) == 2

        # 3. 语义词在无权重时优雅降级
        sem_unavail = tc_unavail.get("/api/search", params={"q": "三亚 吃早饭"})
        assert sem_unavail.status_code == 200
        assert sem_unavail.json()["encoder_available"] is False
        assert sem_unavail.json()["items"] == []

        # 4. 手工标注场地 + 清空 + 404
        all_photos = [
            p for g in tc_unavail.get("/api/session").json()["groups"] for p in g["photos"]
        ]
        photo_id = next(p["id"] for p in all_photos if p["media_kind"] == "photo")
        vid_id = next(p["id"] for p in all_photos if p["media_kind"] == "video")

        set_place = tc_unavail.post(f"/api/photos/{photo_id}/place", json={"place_name": "亚龙湾"})
        assert set_place.status_code == 200
        assert set_place.json()["photo_id"] == photo_id
        assert set_place.json()["place"]["place_name"] == "亚龙湾"
        assert set_place.json()["place"]["source"] == "manual"

        clear_place = tc_unavail.post(f"/api/photos/{photo_id}/place", json={"place_name": ""})
        assert clear_place.status_code == 200
        assert clear_place.json() == {"photo_id": photo_id, "place": None}

        not_found = tc_unavail.post("/api/photos/99999/place", json={"place_name": "三亚"})
        assert not_found.status_code == 404

        # 恢复 photo_id 地点便于后续搜索验证
        tc_unavail.post(f"/api/photos/{photo_id}/place", json={"place_name": "三亚"})

    # 5. 注入 FakeSemanticEncoder：索引 + 视频 best_offset_ms 搜索
    encoder = _FakeEncoder(available=True)
    with TestClient(
        create_app(
            db,
            tmp_path / "t2",
            video_backend=backend,
            semantic_encoder=encoder,
            auto_index_search=False,
        )
    ) as tc:
        idx_ok = tc.post("/api/search/index")
        assert idx_ok.status_code == 200
        idx_done = _wait_for_index_state(tc, {"done", "error", "paused"})
        assert idx_done["state"] == "done"
        assert idx_done["encoder_available"] is True
        assert idx_done["photos_indexed"] == 1
        assert idx_done["videos_indexed"] == 1
        assert idx_done["video_frames_indexed"] == 2

        search_res = tc.get("/api/search", params={"q": "三亚 吃早饭的视频"})
        assert search_res.status_code == 200
        body = search_res.json()
        assert body["encoder_available"] is True
        assert body["indexed_photos"] == 1
        assert body["indexed_videos"] == 1
        assert body["indexed_video_frames"] == 2
        assert body["total"] == 1
        assert body["reason"] is None
        assert body["reason_code"] is None
        assert body["filtered_low_score_count"] == 0
        assert body["include_weak"] is False
        assert body["parsed"] == {
            "place_filter": "三亚",
            "media_filter": "video",
            "semantic_query": "吃早饭",
            "person_filter": None,
        }
        assert len(body["items"]) == 1
        assert body["items"][0]["photo_id"] == vid_id
        assert body["items"][0]["media_kind"] == "video"
        assert body["items"][0]["best_offset_ms"] == 4000
        assert body["items"][0]["place"] == {"place_name": "三亚", "source": "folder"}

    # 6. CLI search / index-search JSON 契约（无权重环境）
    monkeypatch.setenv("CULL_MODEL_DIR", str(tmp_path / "empty-models"))
    search_cli = run_cull(["search", "三亚", "--db", str(db), "--format", "json"], capsys)
    assert search_cli.exit_code == 0
    search_payload = json_payload(search_cli)
    assert search_payload["command"] == "search"
    assert search_payload["data"]["total"] == 2

    idx_cli = run_cull(["index-search", "--db", str(db), "--format", "json"], capsys)
    assert idx_cli.exit_code == 0
    idx_payload = json_payload(idx_cli)
    assert idx_payload["command"] == "index-search"
    assert idx_payload["data"]["semantic"]["available"] is False


# ------------------------------------------------------- v0.4 独立视频裁剪 HTTP 契约

_VIDEO_DURATION_MS = 12_500


def _video_trim_client(
    library: LibraryManifest, tmp_path: Path
) -> tuple[TestClient, int, int, int, Path]:
    """带独立视频、静态照片与 Live Photo 的图库；注入离线 FakeVideoBackend。"""
    from test_video import FakeVideoBackend

    folder = tmp_path / "video-trim"
    folder.mkdir()
    frame = library.by_group("scene-01")[0].path.read_bytes()
    (folder / "IMG_1001.JPG").write_bytes(frame)
    (folder / "IMG_2001.JPG").write_bytes(frame)
    (folder / "IMG_2001.MOV").write_bytes(_LIVE_BYTES)
    video_path = folder / "clip.MOV"
    video_path.write_bytes(b"v" * 1000)

    backend = FakeVideoBackend(available=True)
    db = tmp_path / "cull.sqlite"
    index.scan_folder(folder, db, video_backend=backend)
    group.rebuild(db, window_s=10)

    client = TestClient(create_app(db, tmp_path / "thumbs", video_backend=backend))
    items = [p for g in _session(client)["groups"] for p in g["photos"]]
    by_name = {Path(str(p["path"])).name: p for p in items}
    video_id = int(by_name["clip.MOV"]["id"])
    static_id = int(by_name["IMG_1001.JPG"]["id"])
    live_id = int(by_name["IMG_2001.JPG"]["id"])
    assert by_name["IMG_2001.JPG"]["has_live"] is True
    return client, video_id, static_id, live_id, video_path


def test_video_trim_put_sets_updates_and_session_exposes_trim(
    library: LibraryManifest, tmp_path: Path
) -> None:
    tc, video_id, _, _, video_path = _video_trim_client(library, tmp_path)
    size = video_path.stat().st_size
    expected_first = round(size * (1 - (8_000 - 2_000) / _VIDEO_DURATION_MS))

    response = tc.put(
        f"/api/photos/{video_id}/trim", json={"start_ms": 2_000, "end_ms": 8_000}
    )
    assert response.status_code == 200
    body = response.json()
    assert set(body) == {
        "photo_id",
        "start_ms",
        "end_ms",
        "updated_at",
        "estimated_saved_bytes",
    }
    assert body["photo_id"] == video_id
    assert body["start_ms"] == 2_000
    assert body["end_ms"] == 8_000
    assert isinstance(body["updated_at"], str) and body["updated_at"]
    assert body["estimated_saved_bytes"] == expected_first > 0

    updated = tc.put(
        f"/api/photos/{video_id}/trim", json={"start_ms": 1_000, "end_ms": 6_500}
    )
    assert updated.status_code == 200
    updated_body = updated.json()
    assert updated_body["start_ms"] == 1_000
    assert updated_body["end_ms"] == 6_500
    assert updated_body["estimated_saved_bytes"] == round(
        size * (1 - (6_500 - 1_000) / _VIDEO_DURATION_MS)
    )

    items = [p for g in _session(tc)["groups"] for p in g["photos"]]
    item = next(p for p in items if p["id"] == video_id)
    assert item["trim"] == {"start_ms": 1_000, "end_ms": 6_500}


def test_video_trim_delete_is_idempotent(library: LibraryManifest, tmp_path: Path) -> None:
    tc, video_id, _, _, _ = _video_trim_client(library, tmp_path)

    first = tc.delete(f"/api/photos/{video_id}/trim")
    assert first.status_code == 200
    assert first.json() == {"photo_id": video_id, "cleared": True}

    assert (
        tc.put(
            f"/api/photos/{video_id}/trim", json={"start_ms": 2_000, "end_ms": 8_000}
        ).status_code
        == 200
    )
    cleared = tc.delete(f"/api/photos/{video_id}/trim")
    assert cleared.status_code == 200
    assert cleared.json() == {"photo_id": video_id, "cleared": True}

    items = [p for g in _session(tc)["groups"] for p in g["photos"]]
    assert next(p for p in items if p["id"] == video_id)["trim"] is None

    again = tc.delete(f"/api/photos/{video_id}/trim")
    assert again.status_code == 200
    assert again.json() == {"photo_id": video_id, "cleared": True}

    unknown = tc.delete("/api/photos/99999/trim")
    assert unknown.status_code == 200
    assert unknown.json() == {"photo_id": 99999, "cleared": True}


def test_video_trim_rejects_unknown_non_video_and_invalid_ranges(
    library: LibraryManifest, tmp_path: Path
) -> None:
    tc, video_id, static_id, live_id, _ = _video_trim_client(library, tmp_path)
    valid = {"start_ms": 2_000, "end_ms": 8_000}

    assert tc.put("/api/photos/99999/trim", json=valid).status_code == 404
    assert tc.put(f"/api/photos/{static_id}/trim", json=valid).status_code == 400
    assert tc.put(f"/api/photos/{live_id}/trim", json=valid).status_code == 400

    invalid_ranges = (
        {"start_ms": -1, "end_ms": 5_000},
        {"start_ms": 5_000, "end_ms": 5_000},
        {"start_ms": 6_000, "end_ms": 5_000},
        {"start_ms": 0, "end_ms": _VIDEO_DURATION_MS + 1},
        {"start_ms": 0, "end_ms": _VIDEO_DURATION_MS},
    )
    for payload in invalid_ranges:
        response = tc.put(f"/api/photos/{video_id}/trim", json=payload)
        assert response.status_code == 400, f"非法区间未被拒绝：{payload}"

    extra = tc.put(
        f"/api/photos/{video_id}/trim",
        json={"start_ms": 2_000, "end_ms": 8_000, "extra": 1},
    )
    assert extra.status_code == 422


def test_video_trim_rejects_quarantined_video(
    library: LibraryManifest, tmp_path: Path
) -> None:
    tc, video_id, _, _, _ = _video_trim_client(library, tmp_path)
    assert (
        tc.post(
            "/api/decisions", json={"photo_id": video_id, "action": "drop"}
        ).status_code
        == 200
    )
    assert tc.post("/api/quarantine/purge", json={"confirm": True}).status_code == 200

    response = tc.put(
        f"/api/photos/{video_id}/trim", json={"start_ms": 2_000, "end_ms": 8_000}
    )
    assert response.status_code == 400


def test_locked_video_allows_video_trim(library: LibraryManifest, tmp_path: Path) -> None:
    tc, video_id, _, _, _ = _video_trim_client(library, tmp_path)
    lock = tc.post("/api/marks", json={"photo_id": video_id, "kind": "lock"})
    assert lock.status_code == 200

    response = tc.put(
        f"/api/photos/{video_id}/trim", json={"start_ms": 2_000, "end_ms": 8_000}
    )
    assert response.status_code == 200
    preview = tc.get("/api/quarantine/preview").json()["preview"]
    assert [item["photo_id"] for item in preview["trim_candidates"]] == [video_id]
    assert preview["trim_candidates"][0]["locked"] is True


def test_video_trim_flows_through_session_overview_preview_and_purge(
    library: LibraryManifest, tmp_path: Path
) -> None:
    tc, video_id, _, _, _ = _video_trim_client(library, tmp_path)

    put = tc.put(
        f"/api/photos/{video_id}/trim", json={"start_ms": 2_000, "end_ms": 8_000}
    )
    assert put.status_code == 200
    estimated = int(put.json()["estimated_saved_bytes"])
    assert estimated > 0

    overview = tc.get("/api/overview").json()["core"]
    assert overview["photos"]["pending_trims"] == 1
    assert overview["bytes"]["trim_releasable"] == estimated
    assert overview["bytes"]["releasable"] == estimated

    preview = tc.get("/api/quarantine/preview").json()["preview"]
    assert len(preview["trim_candidates"]) == 1
    candidate = preview["trim_candidates"][0]
    assert candidate["photo_id"] == video_id
    assert candidate["start_ms"] == 2_000
    assert candidate["end_ms"] == 8_000
    assert preview["estimated_trim_saved_bytes"] == estimated
    assert preview["trim_skipped"] == []

    purged = tc.post("/api/quarantine/purge", json={"confirm": True})
    assert purged.status_code == 200
    report = purged.json()["purge"]
    assert len(report["trim_applied"]) == 1
    applied = report["trim_applied"][0]
    assert applied["photo_id"] == video_id
    derived_id = int(applied["derived_photo_id"])
    assert derived_id != video_id
    assert Path(str(applied["derived_path"])).name == "clip_trim.MOV"
    assert Path(str(applied["derived_path"])).is_file()
    assert report["trim_skipped"] == []

    after_overview = tc.get("/api/overview").json()["core"]
    assert after_overview["photos"]["pending_trims"] == 0
    assert after_overview["bytes"]["trim_releasable"] == 0
    assert after_overview["photos"]["quarantined"] == 1

    after_session = _session(tc)
    assert after_session["scan"]["quarantined"] == 1
    visible = [p for g in after_session["groups"] for p in g["photos"]]
    assert all(p["id"] != video_id for p in visible)
    assert all(p["trim"] is None for p in visible)


def test_filmstrip_route_serves_video_jpeg_and_rejects_non_videos(
    library: LibraryManifest, tmp_path: Path
) -> None:
    tc, video_id, static_id, live_id, _ = _video_trim_client(library, tmp_path)

    response = tc.get(f"/thumbs/{video_id}/filmstrip")
    assert response.status_code == 200
    assert response.headers["content-type"] == "image/jpeg"
    assert "max-age=86400" in response.headers["cache-control"]
    assert response.content.startswith(b"\xff\xd8")

    assert tc.get(f"/thumbs/{static_id}/filmstrip").status_code == 404
    assert tc.get(f"/thumbs/{live_id}/filmstrip").status_code == 404
    assert tc.get("/thumbs/99999/filmstrip").status_code == 404


def test_filmstrip_route_returns_404_when_video_backend_unavailable(
    library: LibraryManifest, tmp_path: Path
) -> None:
    from test_video import FakeVideoBackend

    folder = tmp_path / "filmstrip-unavail"
    folder.mkdir()
    (folder / "clip.MOV").write_bytes(b"v" * 1000)
    db = tmp_path / "cull.sqlite"
    index.scan_folder(folder, db, video_backend=FakeVideoBackend(available=True))
    group.rebuild(db, window_s=10)

    app = create_app(
        db,
        tmp_path / "thumbs",
        video_backend=FakeVideoBackend(available=False),
    )
    with TestClient(app) as tc:
        items = [p for g in _session(tc)["groups"] for p in g["photos"]]
        video_id = next(int(p["id"]) for p in items if p["media_kind"] == "video")
        assert tc.get(f"/thumbs/{video_id}/filmstrip").status_code == 404


# ------------------------------------------------------- v0.4 语义/地点检索产品闭环


class _HttpFakeEncoder:
    kind = "siglip2-b16-224/1"

    def __init__(self, *, available: bool = True, dim: int = 4) -> None:
        self.dim = dim
        self._available = available
        self.image_calls = 0

    def is_available(self) -> bool:
        return self._available

    def encode_images(self, images: list[Image.Image]) -> list[bytes]:
        import struct

        self.image_calls += len(images)
        out: list[bytes] = []
        for img in images:
            r = float(img.getpixel((0, 0))[0])  # type: ignore[index]
            vec = (1.0, 0.0, 0.0, 0.0) if r > 128 else (0.0, 1.0, 0.0, 0.0)
            out.append(struct.pack("<4f", *vec))
        return out

    def encode_text(self, text: str) -> list[float]:
        if "早饭" in text:
            return [1.0, 0.0, 0.0, 0.0]
        return [0.0, 1.0, 0.0, 0.0]


def test_search_empty_index_reason(tmp_path: Path) -> None:
    folder = tmp_path / "empty-index"
    folder.mkdir()
    Image.new("RGB", (32, 32), (240, 10, 10)).save(folder / "a.jpg", "JPEG")
    db = tmp_path / "cull.sqlite"
    index.scan_folder(folder, db)
    group.rebuild(db, window_s=10)
    encoder = _HttpFakeEncoder(available=True)

    with TestClient(
        create_app(db, tmp_path / "thumbs", semantic_encoder=encoder, auto_index_search=False)
    ) as tc:
        session = tc.get("/api/session").json()
        photo_id = int(session["groups"][0]["photos"][0]["id"])
        tc.post(f"/api/photos/{photo_id}/place", json={"place_name": "三亚"})

        hybrid = tc.get("/api/search", params={"q": "三亚 海边"})
        assert hybrid.status_code == 200
        body = hybrid.json()
        assert body["parsed"]["place_filter"] == "三亚"
        assert body["parsed"]["semantic_query"] == "海边"
        assert body["encoder_available"] is True
        assert body["total"] == 0
        assert body["items"] == []
        assert body["reason_code"] == "index_empty"
        assert body["reason"] == "尚未建立画面语义索引"
        assert body["filtered_low_score_count"] == 0
        assert body["indexed_photos"] == 0
        assert body["indexed_video_frames"] == 0
        assert body["include_weak"] is False

        pure_semantic = tc.get("/api/search", params={"q": "海边"}).json()
        assert pure_semantic["reason_code"] == "index_empty"
        assert pure_semantic["items"] == []

        place_only = tc.get("/api/search", params={"q": "三亚"}).json()
        assert place_only["reason_code"] is None
        assert len(place_only["items"]) == 1

        status = tc.get("/api/search/status").json()
        assert status["state"] == "idle"
        assert status["encoder_available"] is True

    with TestClient(
        create_app(
            db,
            tmp_path / "thumbs-u",
            semantic_encoder=_HttpFakeEncoder(available=False),
            auto_index_search=False,
        )
    ) as tc_unavail:
        unavailable = tc_unavail.get("/api/search", params={"q": "海边"}).json()
        assert unavailable["reason_code"] == "encoder_unavailable"


def test_search_index_auto_queue_and_pause_resume(tmp_path: Path) -> None:
    from test_semantic import FakeVideoBackend

    folder = tmp_path / "auto"
    sub = folder / "2026_三亚"
    sub.mkdir(parents=True)
    Image.new("RGB", (32, 32), (240, 10, 10)).save(sub / "a.jpg", "JPEG")
    Image.new("RGB", (32, 32), (10, 240, 10)).save(sub / "b.jpg", "JPEG")
    (sub / "clip.mov").write_bytes(b"fake-video")
    db = folder / ".cull" / "cull.sqlite"
    backend = FakeVideoBackend(available=True)
    index.scan_folder(folder, db, video_backend=backend)
    group.rebuild(db, window_s=10)
    encoder = _HttpFakeEncoder(available=True)

    recent_file = tmp_path / "recent.json"
    with TestClient(
        create_app(
            None,
            None,
            recent_file=recent_file,
            video_backend=backend,
            semantic_encoder=encoder,
        )
    ) as tc:
        opened = tc.post("/api/workspace/open", json={"folder": str(folder)})
        assert opened.status_code == 200
        status = _wait_for_index_state(tc, {"done", "error", "paused"})
        assert status["state"] == "done"
        assert status["stage"] == "done"
        assert status["places_total"] == 3
        assert status["places_done"] == 3
        assert status["photos_total"] == 2
        assert status["photos_indexed"] == 2
        assert status["videos_total"] == 1
        assert status["videos_indexed"] == 1
        assert int(status["video_frames_indexed"]) > 0
        assert status["encoder_available"] is True
        assert status["error"] is None
        assert tc.get("/api/session").json()["progress"]["total"] == 3

    # 暂停 / 断点续跑：首个编码 batch 被卡住时请求暂停
    class _BlockingEncoder(_HttpFakeEncoder):
        def __init__(self) -> None:
            super().__init__(available=True)
            self.entered = threading.Event()
            self.release = threading.Event()
            self._blocked = False

        def encode_images(self, images: list[Image.Image]) -> list[bytes]:
            if not self._blocked:
                self._blocked = True
                self.entered.set()
                self.release.wait(timeout=5)
            return super().encode_images(images)

    pause_folder = tmp_path / "pause"
    psub = pause_folder / "2026_三亚"
    psub.mkdir(parents=True)
    Image.new("RGB", (32, 32), (240, 10, 10)).save(psub / "a.jpg", "JPEG")
    Image.new("RGB", (32, 32), (10, 240, 10)).save(psub / "b.jpg", "JPEG")
    (psub / "clip.mov").write_bytes(b"fake-video")
    pause_db = tmp_path / "pause.sqlite"
    backend2 = FakeVideoBackend(available=True)
    index.scan_folder(pause_folder, pause_db, video_backend=backend2)
    group.rebuild(pause_db, window_s=10)
    blocking = _BlockingEncoder()

    with TestClient(
        create_app(
            pause_db,
            tmp_path / "pause-thumbs",
            video_backend=backend2,
            semantic_encoder=blocking,
        )
    ) as tc:
        assert blocking.entered.wait(timeout=3.0), "后台任务未进入照片编码"
        pause_res = tc.post("/api/search/index/pause")
        assert pause_res.status_code == 200
        blocking.release.set()
        deadline = time.time() + 8.0
        paused: dict[str, object] = {}
        while time.time() < deadline:
            paused = tc.get("/api/search/status").json()
            if paused.get("state") == "paused" and paused.get("photos_indexed") == 2:
                break
            time.sleep(0.02)
        assert paused.get("state") == "paused"
        assert paused.get("photos_indexed") == 2

        resumed = tc.post("/api/search/index")
        assert resumed.status_code == 200
        done = _wait_for_index_state(tc, {"done", "error"})
        assert done["state"] == "done"
        assert done["photos_indexed"] == 2
        assert done["videos_indexed"] == 1
        frames = int(done["video_frames_indexed"])
        assert frames > 0
        # 续跑复用已完成照片向量，只额外编码视频关键帧
        assert blocking.image_calls == 2 + frames

    # 含索引为 0 时 HTTP 空索引诊断在无自动排队时也成立（同上），此处补阈值与 include_weak 契约
    weak_folder = tmp_path / "weak"
    weak_folder.mkdir()
    Image.new("RGB", (32, 32), (240, 10, 10)).save(weak_folder / "red.jpg", "JPEG")
    Image.new("RGB", (32, 32), (10, 240, 10)).save(weak_folder / "green.jpg", "JPEG")
    weak_db = tmp_path / "weak.sqlite"
    index.scan_folder(weak_folder, weak_db)
    group.rebuild(weak_db, window_s=10)
    weak_encoder = _HttpFakeEncoder(available=True)
    with TestClient(
        create_app(
            weak_db,
            tmp_path / "weak-thumbs",
            semantic_encoder=weak_encoder,
            auto_index_search=False,
        )
    ) as tc:
        assert tc.post("/api/search/index").status_code == 200
        assert _wait_for_index_state(tc, {"done", "error"})["state"] == "done"
        filtered = tc.get("/api/search", params={"q": "吃早饭"}).json()
        assert len(filtered["items"]) == 1
        assert filtered["total"] == 1
        assert filtered["filtered_low_score_count"] == 1

        weak = tc.get(
            "/api/search", params={"q": "吃早饭", "include_weak": "1"}
        ).json()
        assert len(weak["items"]) == 2
        assert weak["total"] == 2
        assert weak["filtered_low_score_count"] == 0
        assert weak["include_weak"] is True


def test_search_encoder_reuses_instance_across_requests_and_profile_switch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """未注入 semantic_encoder 时，同一档位连续搜索复用实例；切换档位后刷新（v0.5.1 Track B）。"""
    from cull import config, hardware, semantic

    cfg_file = tmp_path / "encoder-cache-config.json"
    monkeypatch.setenv(config.CONFIG_ENV, str(cfg_file))
    folder = tmp_path / "encoder-cache-album"
    folder.mkdir()
    Image.new("RGB", (32, 32), (240, 10, 10)).save(folder / "a.jpg", "JPEG")
    db = tmp_path / "encoder-cache.sqlite"
    index.scan_folder(folder, db)
    group.rebuild(db, window_s=10)

    created: list[tuple[str, str, str]] = []

    def fake_default_encoder(
        profile: hardware.VisionProfile | None = None, model_dir: Path | None = None
    ) -> _HttpFakeEncoder:
        active = hardware.resolve_vision_profile("auto") if profile is None else profile
        created.append(
            (active.tier, active.semantic_backend, active.semantic_model_kind)
        )
        return _HttpFakeEncoder(available=True)

    monkeypatch.setattr(semantic, "default_encoder", fake_default_encoder)

    with TestClient(
        create_app(db, tmp_path / "encoder-cache-thumbs", auto_index_search=False)
    ) as tc:
        first = tc.get("/api/search", params={"q": "海边"})
        second = tc.get("/api/search", params={"q": "海边"})
        assert first.status_code == 200
        assert second.status_code == 200
        assert first.json()["reason_code"] == "index_empty"
        assert len(created) == 1, "同一档位连续搜索不应重复构造 encoder"

        initial_tier = created[0][0]
        target_tier = "high" if initial_tier == "light" else "light"
        switched = tc.post("/api/search/profile", json={"vision_tier": target_tier})
        assert switched.status_code == 200
        third = tc.get("/api/search", params={"q": "海边"})
        fourth = tc.get("/api/search", params={"q": "海边"})
        assert third.status_code == 200
        assert fourth.status_code == 200
        assert len(created) == 2, "切换档位后应只重建一次 encoder"
        assert created[-1][0] == target_tier

        # 再切回默认 auto 命中已缓存实例，不重复构造
        tc.post("/api/search/profile", json={"vision_tier": "auto"})
        fifth = tc.get("/api/search", params={"q": "海边"})
        assert fifth.status_code == 200
        assert len(created) == 2


def test_search_profile_status_and_switch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cull import config, hardware

    cfg_file = tmp_path / "config.json"
    monkeypatch.setenv(config.CONFIG_ENV, str(cfg_file))
    folder = tmp_path / "profile-album"
    folder.mkdir()
    Image.new("RGB", (32, 32), (240, 10, 10)).save(folder / "a.jpg", "JPEG")
    db = tmp_path / "profile.sqlite"
    index.scan_folder(folder, db)
    group.rebuild(db, window_s=10)

    with TestClient(
        create_app(db, tmp_path / "profile-thumbs", auto_index_search=False)
    ) as tc:
        status = tc.get("/api/search/status")
        assert status.status_code == 200
        profile = status.json()["profile"]
        expected = hardware.resolve_vision_profile("auto")
        assert profile["configured_tier"] == "auto"
        assert profile["effective_tier"] == expected.tier
        assert profile["backend"] == expected.semantic_backend
        assert profile["hardware_summary"]
        assert profile["decode_workers"] == expected.decode_workers
        assert profile["video_extract_workers"] == expected.video_extract_workers

        switched = tc.post("/api/search/profile", json={"vision_tier": "light"})
        assert switched.status_code == 200
        switched_body = switched.json()
        assert switched_body["profile"]["configured_tier"] == "light"
        assert switched_body["profile"]["effective_tier"] == "light"
        assert switched_body["profile"]["decode_workers"] == 2
        assert config.load(cfg_file).vision_tier == "light"

        status_after = tc.get("/api/search/status").json()["profile"]
        assert status_after["configured_tier"] == "light"
        assert status_after["effective_tier"] == "light"

        high = tc.post("/api/search/profile", json={"vision_tier": "high"})
        assert high.status_code == 200
        assert high.json()["profile"]["effective_tier"] == "high"
        assert high.json()["profile"]["decode_workers"] == 6

        invalid = tc.post("/api/search/profile", json={"vision_tier": "turbo"})
        assert invalid.status_code == 422
        assert config.load(cfg_file).vision_tier == "high"


def test_search_status_vlm_fields_and_captions_stage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cull import config, vlm

    cfg_file = tmp_path / "vlm-config.json"
    monkeypatch.setenv(config.CONFIG_ENV, str(cfg_file))
    config.save(config.CullConfig(vision_tier="high"), cfg_file)

    class _CaptionsDescriber:
        kind = "qwen2.5-vl-7b-instruct-4bit"

        def __init__(self) -> None:
            self.calls = 0

        def is_available(self) -> bool:
            return True

        def describe_image(
            self, image: Image.Image, *, is_contact_sheet: bool = False
        ) -> vlm.CaptionResult:
            self.calls += 1
            return vlm.CaptionResult(
                summary="街角咖啡店招牌",
                tags=("咖啡", "星巴克"),
                scene="街景",
                ocr_text="星巴克",
            )

    folder = tmp_path / "captions-album"
    folder.mkdir()
    Image.new("RGB", (32, 32), (240, 10, 10)).save(folder / "a.jpg", "JPEG")
    db = tmp_path / "captions.sqlite"
    index.scan_folder(folder, db)
    group.rebuild(db, window_s=10)
    encoder = _HttpFakeEncoder(available=True)
    describer = _CaptionsDescriber()

    with TestClient(
        create_app(
            db,
            tmp_path / "captions-thumbs",
            semantic_encoder=encoder,
            vlm_describer=describer,
            auto_index_search=False,
        )
    ) as tc:
        initial = tc.get("/api/search/status").json()
        assert initial["captions_indexed"] == 0
        assert initial["captions_total"] == 1
        assert initial["vlm_available"] is True
        assert initial["vlm_model_kind"] == "qwen2.5-vl-7b-instruct-4bit"

        assert tc.post("/api/search/index").status_code == 200
        status = _wait_for_index_state(tc, {"done", "error", "paused"})
        assert status["state"] == "done"
        assert status["stage"] == "done"
        assert status["captions_indexed"] == 1
        assert status["captions_total"] == 1
        assert status["vlm_available"] is True
        assert status["vlm_model_kind"] == "qwen2.5-vl-7b-instruct-4bit"
        assert describer.calls == 1

        status_again = tc.get("/api/search/status").json()
        assert status_again["captions_indexed"] == 1
        assert status_again["captions_total"] == 1
        assert status_again["vlm_available"] is True

        body = tc.get("/api/search", params={"q": "星巴克"}).json()
        assert body["total"] == 1
        item = body["items"][0]
        assert item["caption_summary"] == "街角咖啡店招牌"
        assert item["caption_tags"] == ["咖啡", "星巴克"]
        assert "fts" in item["match_sources"]

    # 切到 light 档位：profile 下没有 VLM 模型，vlm 字段如实报告不可用
    config.save(config.CullConfig(vision_tier="light"), cfg_file)
    with TestClient(create_app(db, tmp_path / "light-thumbs", auto_index_search=False)) as tc:
        light_status = tc.get("/api/search/status").json()
        assert light_status["vlm_available"] is False
        assert light_status["vlm_model_kind"] is None
        assert light_status["captions_indexed"] == 1
        assert light_status["captions_total"] == 1


def test_persons_routes_list_rename_and_search(tmp_path: Path) -> None:
    from cull import persons, semantic, store

    folder = tmp_path / "persons-http"
    folder.mkdir()
    Image.new("RGB", (32, 32), (240, 10, 10)).save(folder / "mom1.jpg", "JPEG")
    Image.new("RGB", (32, 32), (10, 240, 10)).save(folder / "mom2.jpg", "JPEG")
    Image.new("RGB", (32, 32), (10, 10, 240)).save(folder / "other.jpg", "JPEG")
    db = tmp_path / "persons-http.sqlite"
    scan = index.scan_folder(folder, db)
    by_name = {Path(p.path).name: p.id for p in scan.photos}
    with store.connect(db) as db_conn:
        for name, vec in (
            ("mom1.jpg", [1.0, 0.0, 0.0, 0.0]),
            ("mom2.jpg", [1.0, 0.0, 0.0, 0.0]),
            ("other.jpg", [0.0, 1.0, 0.0, 0.0]),
        ):
            store.replace_photo_faces(
                db_conn,
                by_name[name],
                [((1.0, 2.0, 20.0, 22.0), semantic.pack_f32(vec), 4, 0.9)],
                model_kind="fake-face/1",
                computed_at="now",
            )
        assert persons.cluster_faces(db_conn) == 2
        db_conn.commit()

    encoder = _HttpFakeEncoder(available=True)
    with TestClient(
        create_app(
            db, tmp_path / "persons-thumbs", semantic_encoder=encoder, auto_index_search=False
        )
    ) as tc:
        listed = tc.get("/api/persons")
        assert listed.status_code == 200
        persons_payload = listed.json()["persons"]
        assert len(persons_payload) == 2
        mom_cluster = next(p for p in persons_payload if p["photo_count"] == 2)
        assert set(mom_cluster) == {"id", "name", "photo_count", "cover_photo_id"}
        assert mom_cluster["name"] == ""
        assert mom_cluster["cover_photo_id"] in {by_name["mom1.jpg"], by_name["mom2.jpg"]}

        renamed = tc.post(
            f"/api/persons/{mom_cluster['id']}/rename", json={"name": "妈妈"}
        )
        assert renamed.status_code == 200
        assert renamed.json()["person"]["name"] == "妈妈"
        assert renamed.json()["person"]["id"] == mom_cluster["id"]

        missing = tc.post("/api/persons/99999/rename", json={"name": "不存在"})
        assert missing.status_code == 404

        after = tc.get("/api/persons").json()["persons"]
        assert any(p["id"] == mom_cluster["id"] and p["name"] == "妈妈" for p in after)

        # 命名后立即按人名搜索：无语义词也能秒回该人物全部照片
        body = tc.get("/api/search", params={"q": "妈妈"}).json()
        assert body["known_persons"] == ["妈妈"]
        assert body["parsed"]["person_filter"] == "妈妈"
        assert body["total"] == 2
        assert {item["photo_id"] for item in body["items"]} == {
            by_name["mom1.jpg"],
            by_name["mom2.jpg"],
        }
        assert all(item["persons"] == ["妈妈"] for item in body["items"])


def test_six_stage_background_queue_orders_and_status_fields(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cull import config, objects, persons, vlm
    from test_semantic import FakeVideoBackend

    cfg_file = tmp_path / "phase2c-config.json"
    monkeypatch.setenv(config.CONFIG_ENV, str(cfg_file))
    config.save(config.CullConfig(vision_tier="high"), cfg_file)

    order: list[str] = []

    class _OrderEncoder(_HttpFakeEncoder):
        def encode_images(self, images: list[Image.Image]) -> list[bytes]:
            if "photos" not in order:
                order.append("photos")
            return super().encode_images(images)

    class _TrackingVideoBackend(FakeVideoBackend):
        def extract_keyframes(
            self, path: Path, *, duration_ms: int | None, max_frames: int = 40
        ) -> list[tuple[int, Image.Image]]:
            if "videos" not in order:
                order.append("videos")
            return super().extract_keyframes(
                path, duration_ms=duration_ms, max_frames=max_frames
            )

    class _FaceDetector:
        kind = "fake-face/1"
        dim = 4

        def is_available(self) -> bool:
            return True

        def detect_faces(self, image: Image.Image) -> list[persons.DetectedFace]:
            if "persons" not in order:
                order.append("persons")
            return [
                persons.DetectedFace(
                    bbox=(1.0, 2.0, 20.0, 22.0),
                    embedding=[1.0, 0.0, 0.0, 0.0],
                    score=0.9,
                )
            ]

    class _ObjectDetector:
        kind = "fake-yolo/1"

        def is_available(self) -> bool:
            return True

        def detect_objects(
            self, image: Image.Image, *, min_confidence: float = 0.35
        ) -> list[objects.DetectedObject]:
            if "objects" not in order:
                order.append("objects")
            return [
                objects.DetectedObject(
                    label="cat", confidence=0.93, bbox=(1.0, 1.0, 20.0, 20.0)
                )
            ]

    class _Describer:
        kind = "qwen2.5-vl-7b-instruct-4bit"

        def is_available(self) -> bool:
            return True

        def describe_image(
            self, image: Image.Image, *, is_contact_sheet: bool = False
        ) -> vlm.CaptionResult:
            if "captions" not in order:
                order.append("captions")
            return vlm.CaptionResult(
                summary="一只猫在窗边", tags=("猫",), scene="室内", ocr_text=""
            )

    folder = tmp_path / "six-stage"
    folder.mkdir()
    Image.new("RGB", (32, 32), (240, 10, 10)).save(folder / "a.jpg", "JPEG")
    (folder / "clip.mov").write_bytes(b"fake-six-stage-video")
    db = tmp_path / "six-stage.sqlite"
    backend = _TrackingVideoBackend(available=True)
    index.scan_folder(folder, db, video_backend=backend)
    group.rebuild(db, window_s=10)

    with TestClient(
        create_app(
            db,
            tmp_path / "six-stage-thumbs",
            video_backend=backend,
            semantic_encoder=_OrderEncoder(available=True),
            vlm_describer=_Describer(),
            face_detector=_FaceDetector(),
            object_detector=_ObjectDetector(),
            auto_index_search=False,
        )
    ) as tc:
        initial = tc.get("/api/search/status").json()
        assert initial["face_detector_available"] is True
        assert initial["object_detector_available"] is True
        assert initial["persons_indexed"] == 0
        assert initial["persons_clusters"] == 0
        assert initial["objects_indexed"] == 0

        assert tc.post("/api/search/index").status_code == 200
        status = _wait_for_index_state(tc, {"done", "error", "paused"})
        assert status["state"] == "done"
        assert status["stage"] == "done"
        assert status["photos_indexed"] == 1
        assert status["videos_indexed"] == 1
        assert status["persons_indexed"] == 1
        assert status["persons_clusters"] == 1
        assert status["objects_indexed"] == 1
        assert status["captions_indexed"] == 2
        assert status["face_detector_available"] is True
        assert status["object_detector_available"] is True
        assert status["vlm_available"] is True
        assert order == ["photos", "videos", "persons", "objects", "captions"]

        search_body = tc.get("/api/search", params={"q": "猫"}).json()
        assert any(
            "object" in item["match_sources"] and "猫" in item["matched_objects"]
            for item in search_body["items"]
        )
        persons_body = tc.get("/api/persons").json()["persons"]
        assert len(persons_body) == 1
        assert persons_body[0]["photo_count"] == 1


def test_optional_detectors_unavailable_are_skipped_without_blocking(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cull import config

    cfg_file = tmp_path / "skip-config.json"
    monkeypatch.setenv(config.CONFIG_ENV, str(cfg_file))
    config.save(config.CullConfig(vision_tier="light"), cfg_file)

    class _UnavailableDetector:
        kind = "fake-unavailable/1"

        def is_available(self) -> bool:
            return False

    folder = tmp_path / "skip-detectors"
    folder.mkdir()
    Image.new("RGB", (32, 32), (240, 10, 10)).save(folder / "a.jpg", "JPEG")
    db = tmp_path / "skip-detectors.sqlite"
    index.scan_folder(folder, db)

    with TestClient(
        create_app(
            db,
            tmp_path / "skip-thumbs",
            semantic_encoder=_HttpFakeEncoder(available=True),
            face_detector=_UnavailableDetector(),
            object_detector=_UnavailableDetector(),
            auto_index_search=False,
        )
    ) as tc:
        assert tc.post("/api/search/index").status_code == 200
        status = _wait_for_index_state(tc, {"done", "error", "paused"})
        assert status["state"] == "done"
        assert status["stage"] == "done"
        assert status["photos_indexed"] == 1
        assert status["face_detector_available"] is False
        assert status["object_detector_available"] is False
        assert status["persons_indexed"] == 0
        assert status["objects_indexed"] == 0
