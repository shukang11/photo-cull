"""本地审查页：读簇写标记，并在「待删清单」二次确认后经 ``quarantine`` 同盘隔离或放回。

**没有永久物理删除（unlink/rmtree）的路由** —— P2 在路由层与静态护栏不可绕过。
web 层不写 SQL（模块契约第五节），读走 ``store``，写走 ``decisions`` / ``marks`` / ``quarantine``。
模板与静态资源按包相对路径加载，不依赖 cwd。

只绑 ``127.0.0.1``：绑定地址由 ``cli`` 的 ``review`` 命令决定，本模块不提供
公网/内网开关（P3）。
"""

from __future__ import annotations

from importlib.resources import files
from pathlib import Path
from typing import Annotated, Literal

from fastapi import FastAPI, HTTPException, Response
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from jinja2 import Environment, PackageLoader, select_autoescape
from pydantic import BaseModel, ConfigDict, Field

from cull import decisions, feedback, group_review, marks, quarantine, scores, store, trials
from cull.thumbs import ThumbnailCache

HOST = "127.0.0.1"
DEFAULT_PORT = 8765
THUMB_SIZES = (160, 320, 960, 1600)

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


def create_app(db_path: Path, thumbs_root: Path, *, calibrate: bool = False) -> FastAPI:
    """把库和缓存根注入进来 —— 测试用 tmp_path，不碰真实数据。

    ``calibrate`` 默认关：页面上只留「看照片 → 要不要 → 确认」。分组反馈与信号表态是
    给标定用的量具，不是给人日常用的功能（作者 2026-11-20），要开就显式 ``--calibrate``。
    """
    database = db_path.resolve()
    cache = ThumbnailCache(thumbs_root)
    templates = Environment(
        loader=PackageLoader("cull.web", "templates"),
        autoescape=select_autoescape(["html"]),
    )
    static_root = files("cull.web").joinpath("static")

    app = FastAPI(title="cull review", docs_url=None, redoc_url=None)
    app.mount("/static", StaticFiles(directory=str(static_root)), name="static")

    @app.get("/", response_class=HTMLResponse)
    def index() -> HTMLResponse:
        return HTMLResponse(templates.get_template("index.html").render(calibrate=calibrate))

    @app.get("/api/session", response_model=None)
    def session() -> dict[str, object]:
        return store.session_state(database).as_payload()

    @app.get("/api/clusters/{cluster_id}", response_model=None)
    def cluster(cluster_id: int) -> dict[str, object]:
        detail = store.group_detail(database, cluster_id)
        if detail is None:
            raise HTTPException(status_code=404, detail="没有这个簇")
        return detail.as_payload()

    @app.post("/api/decisions", response_model=None)
    def record_decision(request: DecisionRequest) -> dict[str, object]:
        try:
            decision = decisions.record(database, request.photo_id, request.action)
        except decisions.UnknownPhotoError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except decisions.LockedPhotoError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {"decision": decision.as_payload()}

    @app.delete("/api/decisions/{photo_id}", response_model=None)
    def undo_decision(photo_id: int) -> dict[str, object]:
        try:
            decision = decisions.undo_current(database, photo_id)
        except decisions.UnknownDecisionError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return {"decision": decision.as_payload()}

    @app.post("/api/marks", response_model=None)
    def record_mark(request: MarkRequest) -> dict[str, object]:
        try:
            mark = marks.record(database, request.photo_id, request.kind)
        except marks.UnknownPhotoError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except marks.DroppedPhotoError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {"mark": mark.as_payload()}

    @app.delete("/api/marks/{photo_id}", response_model=None)
    def undo_mark(photo_id: int, kind: marks.MarkKind) -> dict[str, object]:
        try:
            mark = marks.undo_current(database, photo_id, kind)
        except marks.UnknownMarkError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return {"mark": mark.as_payload()}

    @app.post("/api/signals/{photo_id}/verdict", response_model=None)
    def record_signal_verdict(
        photo_id: int, request: SignalVerdictRequest
    ) -> dict[str, object]:
        try:
            verdict = scores.record_verdict(
                database, photo_id, request.signal, request.verdict
            )
        except (scores.UnknownPhotoError, scores.NoClaimError) as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return {"verdict": verdict.as_payload()}

    @app.delete("/api/signals/{photo_id}/verdict", response_model=None)
    def undo_signal_verdict(photo_id: int, signal: SignalName) -> dict[str, object]:
        try:
            verdict = scores.undo_verdict(database, photo_id, signal)
        except scores.NoClaimError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return {"verdict": verdict.as_payload()}

    @app.get("/full/{photo_id}")
    def full(photo_id: int) -> Response:
        """原分辨率 JPEG —— 只给工作台的 100%（把 1600 放大不是 100%）。"""
        path = store.photo_path(database, photo_id)
        if path is None:
            raise HTTPException(status_code=404, detail="库里没有这张照片")
        payload = cache.get_full(path)
        if payload is None:
            raise HTTPException(status_code=404, detail="这张图解不出原图")
        return Response(content=payload, media_type="image/jpeg")

    @app.post("/api/decisions/batch", response_model=None)
    def record_batch(request: BatchDecisionRequest) -> dict[str, object]:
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
        try:
            undone = decisions.undo_batch(database, batch_id)
        except decisions.UnknownBatchError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return {"batch": undone.as_payload()}

    def change_feedback(
        group_id: int, kind: feedback.FeedbackKind, *, undo: bool,
    ) -> dict[str, object]:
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
        try:
            review = group_review.record_view(database, photo_id)
        except group_review.UnknownPhotoError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return {"review": review.as_payload()}

    @app.post("/api/groups/{group_id}/review", response_model=None)
    def mark_group_review(group_id: int, request: GroupReviewRequest) -> dict[str, object]:
        try:
            review = group_review.mark(database, group_id, request.status)
        except group_review.UnknownGroupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return {"review": review.as_payload()}

    @app.delete("/api/groups/{group_id}/review", response_model=None)
    def clear_group_review(group_id: int) -> dict[str, object]:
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
        return {"preview": quarantine.preview_purge(database).as_payload()}

    @app.post("/api/quarantine/purge", response_model=None)
    def quarantine_purge(request: QuarantinePurgeRequest) -> dict[str, object]:
        _ = request.confirm
        try:
            report = quarantine.purge(database, apply=True)
        except quarantine.InvalidTargetError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return {"purge": report.as_payload()}

    @app.get("/api/quarantine/batches", response_model=None)
    def quarantine_batches() -> dict[str, object]:
        batches = quarantine.list_batches(database)
        return {"batches": [batch.as_payload() for batch in batches]}

    @app.post("/api/quarantine/restore", response_model=None)
    def quarantine_restore(request: QuarantineRestoreRequest) -> dict[str, object]:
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
