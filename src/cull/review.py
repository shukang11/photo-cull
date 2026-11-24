"""本地审查页：读簇写标记，并在「待删清单」二次确认后经 ``quarantine`` 同盘隔离或放回。

**没有永久物理删除（unlink/rmtree）的路由** —— P2 在路由层与静态护栏不可绕过。
web 层不写 SQL（模块契约第五节），读走 ``store``，写走 ``decisions`` / ``marks`` / ``quarantine``。
模板与静态资源按包相对路径加载，不依赖 cwd。

只绑 ``127.0.0.1``：绑定地址由 ``cli`` 的 ``open`` / ``review`` 命令决定，本模块不提供
公网/内网开关（P3）。
"""

from __future__ import annotations

import json
import subprocess
import sys
from dataclasses import dataclass
from datetime import UTC, datetime
from importlib.resources import files
from pathlib import Path
from typing import Annotated, Literal

from fastapi import FastAPI, HTTPException, Response
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from jinja2 import Environment, PackageLoader, select_autoescape
from pydantic import BaseModel, ConfigDict, Field

from cull import (
    decisions,
    feedback,
    group,
    group_review,
    index,
    marks,
    quarantine,
    scores,
    store,
    trials,
)
from cull.thumbs import ThumbnailCache

HOST = "127.0.0.1"
DEFAULT_PORT = 8765
THUMB_SIZES = (160, 320, 960, 1600)
DEFAULT_RECENT_FILE = Path.home() / ".cull" / "recent.json"
_MAX_RECENT = 8

# 信号键就是 ``signals.SIGNALS``；写成 Literal 是为了让 FastAPI 把非法值直接当 422。
SignalName = Literal["sharpness", "highlight_clip", "shadow_clip"]

# 试用轨迹的 session id：页面生成，只要形状对得上就能归档，不校验存在性。
SessionId = Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9-]{7,63}$")]


class DecisionRequest(BaseModel):
    photo_id: int
    action: Literal["keep", "drop"]


class MarkRequest(BaseModel):
    photo_id: int
    kind: marks.MarkKind


class SignalVerdictRequest(BaseModel):
    """照片 id 在路径上；body 只有“哪个信号、同意与否”。"""

    signal: SignalName
    verdict: Literal["agree", "disagree"]


class BatchDecisionRequest(BaseModel):
    """批量标不要：要么给照片清单，要么给簇（成员由服务端算）。"""

    photo_ids: list[int] | None = Field(default=None, max_length=500)
    group_id: int | None = None


class GroupFeedbackRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: feedback.FeedbackKind


class GroupReviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: Literal["done", "later"]


class TrialEventPayload(BaseModel):
    """页面写得出的一种动作。``payload`` 是自由键值对（备注原文、开关状态）。"""

    seq: int = Field(ge=0)
    client_ms: int | None = Field(default=None, ge=0)
    kind: trials.EventKind
    cluster_id: int | None = None
    photo_id: int | None = None
    payload: dict[str, object] = Field(default_factory=dict)


class TrialBatchRequest(BaseModel):
    # 上限写进模型：超一批要页面自己拆，不在路由里再写一个 if。
    events: list[TrialEventPayload] = Field(min_length=1, max_length=trials.MAX_BATCH)


class QuarantinePurgeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    confirm: Literal[True]


class QuarantineRestoreRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    batch_id: int | None = None
    photo_id: int | None = None


class OpenWorkspaceRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    folder: str = Field(min_length=1)
    time_window: int = Field(default=10, ge=0, le=3600)


@dataclass
class _WorkspaceState:
    database: Path | None
    cache: ThumbnailCache | None
    root_folder: Path | None

    def require_loaded(self) -> tuple[Path, ThumbnailCache]:
        if self.database is None or self.cache is None:
            raise HTTPException(status_code=409, detail="未选择图库")
        return self.database, self.cache


def _session_stats(session: store.SessionState) -> tuple[int, int, int, int]:
    reviewed_clusters = 0
    if session.review is not None:
        counts = session.review.as_payload().get("counts")
        if isinstance(counts, dict):
            raw_done = counts.get("done", 0)
            if isinstance(raw_done, int):
                reviewed_clusters = raw_done
    return session.total, reviewed_clusters, len(session.groups), len(session.dropped)


def _read_recent_raw(recent_path: Path) -> list[dict[str, object]]:
    if not recent_path.is_file():
        return []
    try:
        parsed = json.loads(recent_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    if not isinstance(parsed, list):
        return []
    return [
        entry
        for entry in parsed
        if isinstance(entry, dict) and isinstance(entry.get("folder"), str)
    ]


def _int_field(entry: dict[str, object], key: str) -> int:
    value = entry.get(key)
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def _list_recent(recent_path: Path) -> list[dict[str, object]]:
    items: list[dict[str, object]] = []
    for entry in _read_recent_raw(recent_path):
        folder_str = str(entry["folder"])
        folder_path = Path(folder_str)
        if not folder_path.is_dir():
            continue
        name = str(entry.get("name") or folder_path.name or folder_str)
        last_opened = str(entry.get("last_opened") or "")
        total_photos = _int_field(entry, "total_photos")
        reviewed_clusters = _int_field(entry, "reviewed_clusters")
        total_clusters = _int_field(entry, "total_clusters")
        dropped = _int_field(entry, "dropped")

        db_candidate = folder_path / ".cull" / "cull.sqlite"
        if db_candidate.is_file():
            try:
                live = store.session_state(db_candidate)
                total_photos, reviewed_clusters, total_clusters, dropped = _session_stats(live)
            except Exception:
                pass

        items.append(
            {
                "folder": folder_str,
                "name": name,
                "last_opened": last_opened,
                "total_photos": total_photos,
                "reviewed_clusters": reviewed_clusters,
                "total_clusters": total_clusters,
                "dropped": dropped,
            }
        )
    return items[:_MAX_RECENT]


def _record_recent(recent_path: Path, folder: Path, session: store.SessionState) -> None:
    folder_str = str(folder)
    total_photos, reviewed_clusters, total_clusters, dropped = _session_stats(session)
    existing = [
        entry
        for entry in _read_recent_raw(recent_path)
        if entry.get("folder") != folder_str
    ]
    current: dict[str, object] = {
        "folder": folder_str,
        "name": folder.name or folder_str,
        "last_opened": datetime.now(UTC).isoformat(timespec="seconds"),
        "total_photos": total_photos,
        "reviewed_clusters": reviewed_clusters,
        "total_clusters": total_clusters,
        "dropped": dropped,
    }
    updated = [current, *existing][:_MAX_RECENT]
    try:
        recent_path.parent.mkdir(parents=True, exist_ok=True)
        recent_path.write_text(
            json.dumps(updated, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
    except OSError:
        pass


def create_app(
    db_path: Path | None = None,
    thumbs_root: Path | None = None,
    *,
    calibrate: bool = False,
    recent_file: Path | None = None,
) -> FastAPI:
    """把库和缓存根注入进来 —— 测试用 tmp_path，不碰真实数据。

    ``db_path=None`` 时进入应用内启动引导页，通过本地工作区 API 动态选目录并初始化图库。
    ``calibrate`` 默认关：页面上只留「看照片 → 要不要 → 确认」。分组反馈与信号表态是
    给标定用的量具，不是给人日常用的功能（作者 2026-11-20），要开就显式 ``--calibrate``。
    """
    if db_path is not None:
        resolved_db = db_path.resolve()
        resolved_thumbs = (
            thumbs_root if thumbs_root is not None else resolved_db.parent / "thumbs"
        )
        root_folder = resolved_db.parent.parent if resolved_db.parent.name == ".cull" else None
        workspace = _WorkspaceState(
            database=resolved_db,
            cache=ThumbnailCache(resolved_thumbs),
            root_folder=root_folder,
        )
    else:
        workspace = _WorkspaceState(database=None, cache=None, root_folder=None)

    recent_path = DEFAULT_RECENT_FILE if recent_file is None else recent_file
    templates = Environment(
        loader=PackageLoader("cull.web", "templates"),
        autoescape=select_autoescape(["html"]),
    )
    static_root = files("cull.web").joinpath("static")

    app = FastAPI(title="cull review", docs_url=None, redoc_url=None)
    app.mount("/static", StaticFiles(directory=str(static_root)), name="static")

    @app.get("/", response_class=HTMLResponse)
    def root_page() -> HTMLResponse:
        return HTMLResponse(
            templates.get_template("index.html").render(
                calibrate=calibrate,
                workspace_loaded=workspace.database is not None,
            )
        )

    @app.get("/api/workspace", response_model=None)
    def workspace_status() -> dict[str, object]:
        return {
            "loaded": workspace.database is not None,
            "folder": None if workspace.root_folder is None else str(workspace.root_folder),
            "db_path": None if workspace.database is None else str(workspace.database),
            "can_pick_folder": sys.platform == "darwin",
            "recent": _list_recent(recent_path),
        }

    @app.post("/api/workspace/pick-folder", response_model=None)
    def workspace_pick_folder() -> dict[str, object]:
        if sys.platform != "darwin":
            raise HTTPException(
                status_code=501,
                detail="当前系统不支持原生文件夹选择器，请直接粘贴路径",
            )
        completed = subprocess.run(
            [
                "osascript",
                "-e",
                'POSIX path of (choose folder with prompt "选择要挑片的照片文件夹")',
            ],
            capture_output=True,
            text=True,
            check=False,
            timeout=120,
        )
        if completed.returncode != 0:
            return {"folder": None, "cancelled": True}
        chosen = completed.stdout.strip().rstrip("/") or "/"
        return {"folder": chosen, "cancelled": False}

    @app.post("/api/workspace/open", response_model=None)
    def workspace_open(request: OpenWorkspaceRequest) -> dict[str, object]:
        raw = request.folder.strip()
        root = Path(raw).expanduser().resolve()
        if not raw or not root.is_dir():
            raise HTTPException(status_code=400, detail=f"找不到这个文件夹：{request.folder}")

        target_db = root / ".cull" / "cull.sqlite"
        target_db.parent.mkdir(parents=True, exist_ok=True)
        target_thumbs = target_db.parent / "thumbs"

        scan_report = index.scan_folder(root, target_db)
        group_report = group.rebuild(target_db, window_s=request.time_window)
        scores.run(target_db)

        workspace.database = target_db
        workspace.cache = ThumbnailCache(target_thumbs)
        workspace.root_folder = root

        live_session = store.session_state(target_db)
        _record_recent(recent_path, root, live_session)

        return {
            "folder": str(root),
            "photos": len(scan_report.photos),
            "clusters": group_report.clusters,
            "hashed": scan_report.stats.hashed,
            "unchanged": scan_report.stats.unchanged,
        }

    @app.get("/api/session", response_model=None)
    def session() -> dict[str, object]:
        database, _ = workspace.require_loaded()
        return store.session_state(database).as_payload()

    @app.get("/api/clusters/{cluster_id}", response_model=None)
    def cluster(cluster_id: int) -> dict[str, object]:
        database, _ = workspace.require_loaded()
        detail = store.group_detail(database, cluster_id)
        if detail is None:
            raise HTTPException(status_code=404, detail="没有这个簇")
        return detail.as_payload()

    @app.post("/api/decisions", response_model=None)
    def record_decision(request: DecisionRequest) -> dict[str, object]:
        database, _ = workspace.require_loaded()
        try:
            decision = decisions.record(database, request.photo_id, request.action)
        except decisions.UnknownPhotoError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except decisions.LockedPhotoError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {"decision": decision.as_payload()}

    @app.delete("/api/decisions/{photo_id}", response_model=None)
    def undo_decision(photo_id: int) -> dict[str, object]:
        database, _ = workspace.require_loaded()
        try:
            decision = decisions.undo_current(database, photo_id)
        except decisions.UnknownDecisionError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return {"decision": decision.as_payload()}

    @app.post("/api/marks", response_model=None)
    def record_mark(request: MarkRequest) -> dict[str, object]:
        database, _ = workspace.require_loaded()
        try:
            mark = marks.record(database, request.photo_id, request.kind)
        except marks.UnknownPhotoError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except marks.DroppedPhotoError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {"mark": mark.as_payload()}

    @app.delete("/api/marks/{photo_id}", response_model=None)
    def undo_mark(photo_id: int, kind: marks.MarkKind) -> dict[str, object]:
        database, _ = workspace.require_loaded()
        try:
            mark = marks.undo_current(database, photo_id, kind)
        except marks.UnknownMarkError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return {"mark": mark.as_payload()}

    @app.post("/api/signals/{photo_id}/verdict", response_model=None)
    def record_signal_verdict(
        photo_id: int, request: SignalVerdictRequest
    ) -> dict[str, object]:
        database, _ = workspace.require_loaded()
        try:
            verdict = scores.record_verdict(
                database, photo_id, request.signal, request.verdict
            )
        except (scores.UnknownPhotoError, scores.NoClaimError) as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return {"verdict": verdict.as_payload()}

    @app.delete("/api/signals/{photo_id}/verdict", response_model=None)
    def undo_signal_verdict(photo_id: int, signal: SignalName) -> dict[str, object]:
        database, _ = workspace.require_loaded()
        try:
            verdict = scores.undo_verdict(database, photo_id, signal)
        except scores.NoClaimError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return {"verdict": verdict.as_payload()}

    @app.get("/full/{photo_id}")
    def full(photo_id: int) -> Response:
        """原分辨率 JPEG —— 只给工作台的 100%（把 1600 放大不是 100%）。"""
        database, cache = workspace.require_loaded()
        path = store.photo_path(database, photo_id)
        if path is None:
            raise HTTPException(status_code=404, detail="库里没有这张照片")
        payload = cache.get_full(path)
        if payload is None:
            raise HTTPException(status_code=404, detail="这张图解不出原图")
        return Response(content=payload, media_type="image/jpeg")

    @app.post("/api/decisions/batch", response_model=None)
    def record_batch(request: BatchDecisionRequest) -> dict[str, object]:
        database, _ = workspace.require_loaded()
        if (request.photo_ids is None) == (request.group_id is None):
            raise HTTPException(status_code=422, detail="photo_ids 与 group_id 必须二选一")
        try:
            batch = decisions.record_batch(
                database, request.photo_ids, group_id=request.group_id
            )
        except (decisions.UnknownPhotoError, decisions.UnknownGroupError) as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except decisions.UnknownBatchError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return {"batch": batch.as_payload()}

    @app.delete("/api/decisions/batch/{batch_id}", response_model=None)
    def undo_batch(batch_id: int) -> dict[str, object]:
        database, _ = workspace.require_loaded()
        try:
            undone = decisions.undo_batch(database, batch_id)
        except decisions.UnknownBatchError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return {"batch": undone.as_payload()}

    def change_feedback(
        group_id: int, kind: feedback.FeedbackKind, *, undo: bool,
    ) -> dict[str, object]:
        database, _ = workspace.require_loaded()
        try:
            return {"feedback": feedback.change(database, group_id, kind, undo=undo)}
        except feedback.UnknownTargetError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except feedback.InapplicableFeedbackError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/api/groups/{group_id}/feedback", response_model=None)
    def record_group_feedback(group_id: int, request: GroupFeedbackRequest) -> dict[str, object]:
        return change_feedback(group_id, request.kind, undo=False)

    @app.delete("/api/groups/{group_id}/feedback", response_model=None)
    def undo_group_feedback(group_id: int, kind: feedback.FeedbackKind) -> dict[str, object]:
        return change_feedback(group_id, kind, undo=True)

    @app.put("/api/photos/{photo_id}/viewed", response_model=None)
    def record_photo_view(photo_id: int) -> dict[str, object]:
        database, _ = workspace.require_loaded()
        try:
            review = group_review.record_view(database, photo_id)
        except group_review.UnknownPhotoError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return {"review": review.as_payload()}

    @app.post("/api/groups/{group_id}/review", response_model=None)
    def mark_group_review(group_id: int, request: GroupReviewRequest) -> dict[str, object]:
        database, _ = workspace.require_loaded()
        try:
            review = group_review.mark(database, group_id, request.status)
        except group_review.UnknownGroupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return {"review": review.as_payload()}

    @app.delete("/api/groups/{group_id}/review", response_model=None)
    def clear_group_review(group_id: int) -> dict[str, object]:
        database, _ = workspace.require_loaded()
        try:
            review = group_review.clear(database, group_id)
        except group_review.UnknownGroupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except group_review.UnknownReviewError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return {"review": review.as_payload()}

    @app.post("/api/trials/{session_id}/events", response_model=None)
    def append_trial_events(
        session_id: SessionId, request: TrialBatchRequest
    ) -> dict[str, object]:
        database, _ = workspace.require_loaded()
        try:
            appended = trials.record_events(
                database,
                session_id,
                [
                    trials.TrialEvent(
                        seq=event.seq,
                        kind=event.kind,
                        cluster_id=event.cluster_id,
                        photo_id=event.photo_id,
                        payload=event.payload,
                        client_ms=event.client_ms,
                    )
                    for event in request.events
                ],
            )
        except (trials.UnknownKindError, trials.BatchTooLargeError) as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return {"append": appended.as_payload()}

    @app.get("/thumbs/{photo_id}")
    def thumb(photo_id: int, size: int = 160) -> Response:
        database, cache = workspace.require_loaded()
        if size not in THUMB_SIZES:
            raise HTTPException(status_code=422, detail=f"size 只能是 {THUMB_SIZES}")
        path = store.photo_path(database, photo_id)
        if path is None:
            raise HTTPException(status_code=404, detail="库里没有这张照片")
        payload = cache.get(photo_id, path, size)
        if payload is None:
            raise HTTPException(status_code=404, detail="这张图解不出缩略图")
        return Response(content=payload, media_type="image/jpeg")

    @app.get("/api/quarantine/preview", response_model=None)
    def quarantine_preview() -> dict[str, object]:
        database, _ = workspace.require_loaded()
        return {"preview": quarantine.preview_purge(database).as_payload()}

    @app.post("/api/quarantine/purge", response_model=None)
    def quarantine_purge(request: QuarantinePurgeRequest) -> dict[str, object]:
        database, _ = workspace.require_loaded()
        _ = request.confirm
        try:
            report = quarantine.purge(database, apply=True)
        except quarantine.InvalidTargetError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return {"purge": report.as_payload()}

    @app.get("/api/quarantine/batches", response_model=None)
    def quarantine_batches() -> dict[str, object]:
        database, _ = workspace.require_loaded()
        batches = quarantine.list_batches(database)
        return {"batches": [batch.as_payload() for batch in batches]}

    @app.post("/api/quarantine/restore", response_model=None)
    def quarantine_restore(request: QuarantineRestoreRequest) -> dict[str, object]:
        database, _ = workspace.require_loaded()
        if (request.batch_id is None) == (request.photo_id is None):
            raise HTTPException(status_code=422, detail="batch_id 与 photo_id 必须二选一")
        try:
            report = quarantine.restore(
                database, batch_id=request.batch_id, photo_id=request.photo_id
            )
        except (quarantine.UnknownBatchError, quarantine.UnknownItemError) as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except quarantine.InvalidTargetError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return {"restore": report.as_payload()}

    return app
