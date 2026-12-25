"""本地审查页：读簇写标记，并在「待删清单」二次确认后经 ``quarantine`` 同盘隔离或放回。

**没有永久物理删除（unlink/rmtree）的路由** —— P2 在路由层与静态护栏不可绕过。
web 层不写 SQL（模块契约第五节），读走 ``store``，写走 ``decisions`` / ``marks`` / ``quarantine``。
模板与静态资源按包相对路径加载，不依赖 cwd。

只绑 ``127.0.0.1``：绑定地址由 ``cli`` 的 ``open`` / ``review`` 命令决定，本模块不提供
公网/内网开关（P3）。
"""

from __future__ import annotations

import contextlib
import json
import os
import subprocess
import sys
import threading
from collections.abc import AsyncIterator, Callable, Iterator
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from importlib.resources import files
from pathlib import Path
from typing import Annotated, Literal

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from jinja2 import Environment, PackageLoader, select_autoescape
from pydantic import BaseModel, ConfigDict, Field

from cull import (
    cluster,
    config,
    decisions,
    embed,
    feedback,
    group,
    group_review,
    hardware,
    index,
    marks,
    objects,
    persons,
    places,
    quarantine,
    scores,
    search_worker,
    semantic,
    store,
    thumbs,
    trials,
    video,
    vlm,
)
from cull.thumbs import ThumbnailCache
from cull.video import VideoTranscodeCache

HOST = "127.0.0.1"
DEFAULT_PORT = 8765
THUMB_SIZES = (160, 320, 960, 1600)
LIVE_CHUNK = 64 * 1024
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


class PhotoPlaceRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    place_name: str


class VideoTrimRequest(BaseModel):
    """独立视频无损裁剪区间；非法区间统一交给 store 校验并映射为 400。"""

    model_config = ConfigDict(extra="forbid")

    start_ms: int
    end_ms: int


class QuarantineRestoreRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    batch_id: int | None = None
    photo_id: int | None = None


class OpenWorkspaceRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    folder: str = Field(min_length=1)
    time_window: int | None = Field(default=None, ge=0, le=3600)
    mode: cluster.GroupMode | None = None


class RemoveRecentRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    folder: str = Field(min_length=1)


class ConfigUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    vision_enabled: bool | None = None
    default_mode: cluster.GroupMode | None = None
    port: int | None = Field(default=None, ge=1024, le=65535)
    open_browser: bool | None = None
    time_window: int | None = Field(default=None, ge=0, le=3600)
    phash_threshold: int | None = Field(default=None, ge=0, le=64)
    visual_threshold: float | None = Field(default=None, ge=0.0, le=1.0)
    max_group_size: int | None = Field(default=None, ge=2, le=200)
    vision_tier: hardware.VisionTier | None = None


class SearchProfileRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    vision_tier: hardware.VisionTier | None = None
    tier: hardware.VisionTier | None = None


class PersonRenameRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str


class GroupRebuildRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: cluster.GroupMode = "auto"
    window_s: int = Field(default=10, ge=0, le=3600)
    phash_threshold: int = Field(default=cluster.DEFAULT_PHASH_THRESHOLD, ge=0, le=64)
    visual_threshold: float = Field(default=cluster.DEFAULT_VISUAL_THRESHOLD, ge=0.0, le=1.0)
    max_group_size: int = Field(default=cluster.DEFAULT_MAX_GROUP_SIZE, ge=2, le=200)
    visual_model: str = embed.DEFAULT_MODEL_KIND


class EmbedRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    model: str = embed.DEFAULT_MODEL_KIND
    batch_size: int = Field(default=16, ge=1, le=128)


@dataclass
class _WorkspaceState:
    database: Path | None
    cache: ThumbnailCache | None
    root_folder: Path | None
    video_cache: VideoTranscodeCache | None = None

    def require_loaded(self) -> tuple[Path, ThumbnailCache]:
        if self.database is None or self.cache is None:
            raise HTTPException(status_code=409, detail="未选择图库")
        return self.database, self.cache

    def require_video_cache(self) -> tuple[Path, VideoTranscodeCache]:
        if self.database is None or self.video_cache is None:
            raise HTTPException(status_code=409, detail="未选择图库")
        return self.database, self.video_cache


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


def _drop_recent(recent_path: Path, folder: str) -> None:
    """仅从最近打开历史移除记录，绝不碰磁盘照片或数据库。"""
    existing = [
        entry
        for entry in _read_recent_raw(recent_path)
        if entry.get("folder") != folder
    ]
    try:
        recent_path.parent.mkdir(parents=True, exist_ok=True)
        recent_path.write_text(
            json.dumps(existing, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
    except OSError:
        pass


def _parse_single_range(value: str, total: int) -> tuple[int, int] | None:
    """只接受单段 ``bytes=``：返回闭区间 (start, end)，其余一律 ``None``。"""
    unit, sep, spec = value.partition("=")
    if sep != "=" or unit.strip().lower() != "bytes":
        return None
    spec = spec.strip()
    if not spec or "," in spec:
        return None
    start_text, sep, end_text = spec.partition("-")
    if sep != "-":
        return None
    start_text = start_text.strip()
    end_text = end_text.strip()
    if start_text == "":
        if end_text == "" or not end_text.isdigit():
            return None
        suffix = int(end_text)
        if suffix == 0 or total == 0:
            return None
        return max(total - suffix, 0), total - 1
    if not start_text.isdigit() or total == 0:
        return None
    start = int(start_text)
    if start >= total:
        return None
    if end_text == "":
        return start, total - 1
    if not end_text.isdigit():
        return None
    end = int(end_text)
    if end < start:
        return None
    return start, min(end, total - 1)


def _stream_file(path: Path, *, start: int, length: int) -> Iterator[bytes]:
    """按 64KB 分块读 —— 视频远大于缩略图，绝不整文件 ``read_bytes()``。"""
    with path.open("rb") as handle:
        handle.seek(start)
        remaining = length
        while remaining > 0:
            chunk = handle.read(min(LIVE_CHUNK, remaining))
            if not chunk:
                return
            remaining -= len(chunk)
            yield chunk


def _serve_range_stream(path: Path, request: Request, *, media_type: str) -> Response:
    """最小单段 Range 流：支持 200 / 206 / 416，供 ``/live`` 与 ``/video`` 共用。"""
    total = path.stat().st_size
    range_header = request.headers.get("range")
    if range_header is None:
        start, end = 0, total - 1
        status = 200
        headers = {
            "Accept-Ranges": "bytes",
            "Content-Length": str(total),
        }
    else:
        parsed = _parse_single_range(range_header, total)
        if parsed is None:
            return Response(
                status_code=416,
                headers={
                    "Accept-Ranges": "bytes",
                    "Content-Range": f"bytes */{total}",
                },
            )
        start, end = parsed
        status = 206
        headers = {
            "Accept-Ranges": "bytes",
            "Content-Range": f"bytes {start}-{end}/{total}",
            "Content-Length": str(end - start + 1),
        }
    return StreamingResponse(
        _stream_file(path, start=start, length=max(end - start + 1, 0)),
        status_code=status,
        media_type=media_type,
        headers=headers,
    )


class _ProgressTracker:
    """一个应用一份的内存进度快照；写入在锁内，读取返回副本。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._state: dict[str, object] = {
            "active": False,
            "task": None,
            "stage": None,
            "stage_label": "",
            "done": 0,
            "total": 0,
            "percent": None,
            "message": "",
        }

    def snapshot(self) -> dict[str, object]:
        with self._lock:
            return dict(self._state)

    def begin(self, task: str, stage: str, stage_label: str, message: str = "") -> None:
        with self._lock:
            self._state.update(
                active=True,
                task=task,
                stage=stage,
                stage_label=stage_label,
                done=0,
                total=0,
                percent=None,
                message=message,
            )

    def stage(self, stage: str, stage_label: str, message: str = "") -> None:
        with self._lock:
            self._state.update(
                stage=stage,
                stage_label=stage_label,
                done=0,
                total=0,
                percent=None,
                message=message,
            )

    def on_progress(self, done: int, total: int) -> None:
        with self._lock:
            self._state["done"] = done
            self._state["total"] = total
            self._state["percent"] = (
                None if total <= 0 else max(0, min(100, round(done * 100 / total)))
            )

    def finish(self) -> None:
        with self._lock:
            self._state["active"] = False


def _dir_bytes(path: Path) -> int:
    if not path.is_dir():
        return 0
    total = 0
    for dirpath, _, filenames in os.walk(path):
        base = Path(dirpath)
        for name in filenames:
            with contextlib.suppress(OSError):
                total += (base / name).stat().st_size
    return total


def _cache_info(workspace: _WorkspaceState) -> dict[str, object] | None:
    if workspace.database is None:
        return None
    cache_dir = workspace.database.parent
    db_bytes = 0
    for candidate in (
        workspace.database,
        Path(f"{workspace.database}-wal"),
        Path(f"{workspace.database}-shm"),
    ):
        with contextlib.suppress(OSError):
            if candidate.is_file():
                db_bytes += candidate.stat().st_size
    thumbs_root = workspace.cache.root if workspace.cache is not None else cache_dir / "thumbs"
    video_cache_root = (
        workspace.video_cache.root
        if workspace.video_cache is not None
        else cache_dir / "video_cache"
    )
    thumbs_bytes = _dir_bytes(thumbs_root)
    video_cache_bytes = _dir_bytes(video_cache_root)
    return {
        "cache_dir": str(cache_dir),
        "db_bytes": db_bytes,
        "thumbs_bytes": thumbs_bytes,
        "video_cache_bytes": video_cache_bytes,
        "total_bytes": db_bytes + thumbs_bytes + video_cache_bytes,
    }


def _vision_profile_payload(
    cfg: config.CullConfig,
    profile: hardware.VisionProfile | None = None,
) -> dict[str, object]:
    active = hardware.resolve_vision_profile(cfg.vision_tier) if profile is None else profile
    return {
        "configured_tier": cfg.vision_tier,
        "effective_tier": active.tier,
        "backend": active.semantic_backend,
        "hardware_summary": active.hardware_summary,
        "decode_workers": active.decode_workers,
        "video_extract_workers": active.video_extract_workers,
    }


def _current_platform() -> str:
    return sys.platform


def _default_reveal_dir(target: Path) -> tuple[bool, str]:
    if not target.is_dir():
        return False, f"缓存目录不存在：{target}"
    plat = _current_platform()
    if plat == "win32":
        startfile = getattr(os, "startfile", None)
        if startfile is not None:
            try:
                startfile(str(target))
            except OSError as exc:
                return False, f"无法打开缓存目录：{exc}"
            return True, ""
        try:
            subprocess.Popen(["explorer", str(target)])
        except (OSError, subprocess.SubprocessError) as exc:
            return False, f"无法打开缓存目录：{exc}"
        return True, ""
    cmd = ["open", str(target)] if plat == "darwin" else ["xdg-open", str(target)]
    try:
        completed = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=15,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return False, f"无法打开缓存目录：{exc}"
    if completed.returncode != 0:
        return False, completed.stderr.strip() or "无法打开缓存目录"
    return True, ""


def create_app(
    db_path: Path | None = None,
    thumbs_root: Path | None = None,
    *,
    calibrate: bool = False,
    recent_file: Path | None = None,
    video_backend: video.VideoBackend | None = None,
    video_cache_root: Path | None = None,
    reveal_dir: Callable[[Path], tuple[bool, str]] | None = None,
    semantic_encoder: semantic.SemanticEncoder | None = None,
    vlm_describer: vlm.VlmDescriber | None = None,
    face_detector: persons.FaceDetector | None = None,
    object_detector: objects.ObjectDetector | None = None,
    auto_index_search: bool = True,
) -> FastAPI:
    """把库和缓存根注入进来 —— 测试用 tmp_path，不碰真实数据。

    ``db_path=None`` 时进入应用内启动引导页，通过本地工作区 API 动态选目录并初始化图库。
    ``calibrate`` 默认关：页面上只留「看照片 → 要不要 → 确认」。分组反馈与信号表态是
    给标定用的量具，不是给人日常用的功能（作者 2026-11-20），要开就显式 ``--calibrate``。
    """
    model_setup_lock = threading.Lock()
    video_setup_lock = threading.Lock()
    encoder_cache_lock = threading.Lock()
    encoder_cache: dict[tuple[object, ...], semantic.SemanticEncoder] = {}
    progress = _ProgressTracker()

    def _resolve_semantic_encoder(
        profile: hardware.VisionProfile,
    ) -> semantic.SemanticEncoder:
        if semantic_encoder is not None:
            return semantic_encoder
        cache_key = (
            profile.tier,
            profile.semantic_backend,
            profile.semantic_model_kind,
            str(semantic.resolve_siglip2_dir()),
        )
        with encoder_cache_lock:
            cached = encoder_cache.get(cache_key)
            if cached is None:
                cached = semantic.default_encoder(profile)
                encoder_cache[cache_key] = cached
            return cached
    active_video_backend = (
        video.default_backend() if video_backend is None else video_backend
    )
    def _profile_provider() -> hardware.VisionProfile:
        return hardware.resolve_vision_profile(config.load().vision_tier)

    index_worker = search_worker.SearchIndexWorker(
        encoder=semantic_encoder,
        video_backend=active_video_backend,
        profile_provider=_profile_provider,
        vlm_describer=vlm_describer,
        face_detector=face_detector,
        object_detector=object_detector,
    )
    active_reveal_dir = _default_reveal_dir if reveal_dir is None else reveal_dir
    if db_path is not None:
        resolved_db = db_path.resolve()
        resolved_thumbs = (
            thumbs_root if thumbs_root is not None else resolved_db.parent / "thumbs"
        )
        resolved_video_cache = (
            video_cache_root
            if video_cache_root is not None
            else resolved_db.parent / "video_cache"
        )
        root_folder = resolved_db.parent.parent if resolved_db.parent.name == ".cull" else None
        workspace = _WorkspaceState(
            database=resolved_db,
            cache=ThumbnailCache(resolved_thumbs, video_backend=active_video_backend),
            root_folder=root_folder,
            video_cache=VideoTranscodeCache(resolved_video_cache, backend=active_video_backend),
        )
    else:
        workspace = _WorkspaceState(
            database=None, cache=None, root_folder=None, video_cache=None
        )

    recent_path = DEFAULT_RECENT_FILE if recent_file is None else recent_file
    templates = Environment(
        loader=PackageLoader("cull.web", "templates"),
        autoescape=select_autoescape(["html"]),
    )
    static_root = files("cull.web").joinpath("static")

    @contextlib.asynccontextmanager
    async def _lifespan(_app: FastAPI) -> AsyncIterator[None]:
        try:
            yield
        finally:
            index_worker.shutdown()

    app = FastAPI(
        title="cull review", docs_url=None, redoc_url=None, lifespan=_lifespan
    )
    app.state.search_worker = index_worker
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
            "can_pick_folder": sys.platform in {"darwin", "win32"},
            "video_available": active_video_backend.is_available(),
            "cache_info": _cache_info(workspace),
            "recent": _list_recent(recent_path),
        }

    @app.post("/api/workspace/reveal-cache", response_model=None)
    def workspace_reveal_cache() -> Response | dict[str, object]:
        database, _ = workspace.require_loaded()
        cache_dir = database.parent
        ok, detail = active_reveal_dir(cache_dir)
        if not ok:
            return JSONResponse(
                status_code=503,
                content={
                    "ok": False,
                    "cache_dir": str(cache_dir),
                    "detail": detail or "无法打开缓存目录",
                },
            )
        return {"ok": True, "cache_dir": str(cache_dir)}

    @app.get("/api/progress", response_model=None)
    def progress_status() -> dict[str, object]:
        return progress.snapshot()

    @app.post("/api/workspace/recent/remove", response_model=None)
    def workspace_remove_recent(request: RemoveRecentRequest) -> dict[str, object]:
        _drop_recent(recent_path, request.folder)
        return {"recent": _list_recent(recent_path)}

    @app.post("/api/workspace/pick-folder", response_model=None)
    def workspace_pick_folder() -> dict[str, object]:
        plat = _current_platform()
        if plat == "darwin":
            cmd = [
                "osascript",
                "-e",
                'POSIX path of (choose folder with prompt "选择要挑片的照片文件夹")',
            ]
        elif plat == "win32":
            ps = (
                "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; "
                "Add-Type -AssemblyName System.Windows.Forms; "
                "$owner = New-Object System.Windows.Forms.Form; "
                "$owner.TopMost = $true; "
                "$owner.StartPosition = 'CenterScreen'; "
                "$d = New-Object System.Windows.Forms.FolderBrowserDialog; "
                "$d.Description = '选择要挑片的照片文件夹'; "
                "try { if ($d.ShowDialog($owner) -eq 'OK') { "
                "[Console]::Out.WriteLine($d.SelectedPath) } } "
                "finally { $d.Dispose(); $owner.Dispose() }"
            )
            cmd = ["powershell", "-NoProfile", "-STA", "-Command", ps]
        else:
            raise HTTPException(
                status_code=501,
                detail="当前系统不支持原生文件夹选择器，请直接粘贴路径",
            )
        completed = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=120,
        )
        chosen = completed.stdout.strip()
        if completed.returncode != 0 or not chosen:
            return {"folder": None, "cancelled": True}
        if plat == "darwin":
            chosen = chosen.rstrip("/") or "/"
        return {"folder": chosen, "cancelled": False}

    @app.get("/api/config", response_model=None)
    def get_config() -> dict[str, object]:
        cfg_file = config.config_path()
        return {
            "path": str(cfg_file),
            "configured": config.exists(cfg_file),
            "config": config.load(cfg_file).as_payload(),
        }

    @app.post("/api/config", response_model=None)
    def update_config(request: ConfigUpdateRequest) -> dict[str, object]:
        cfg_file = config.config_path()
        current = config.load(cfg_file)
        updated = replace(
            current,
            vision_enabled=(
                current.vision_enabled if request.vision_enabled is None else request.vision_enabled
            ),
            default_mode=(
                current.default_mode if request.default_mode is None else request.default_mode
            ),
            port=current.port if request.port is None else request.port,
            open_browser=(
                current.open_browser if request.open_browser is None else request.open_browser
            ),
            time_window=(
                current.time_window if request.time_window is None else request.time_window
            ),
            phash_threshold=(
                current.phash_threshold
                if request.phash_threshold is None
                else request.phash_threshold
            ),
            visual_threshold=(
                current.visual_threshold
                if request.visual_threshold is None
                else request.visual_threshold
            ),
            max_group_size=(
                current.max_group_size if request.max_group_size is None else request.max_group_size
            ),
            vision_tier=(
                current.vision_tier if request.vision_tier is None else request.vision_tier
            ),
        )
        saved_path = config.save(updated, cfg_file)
        return {
            "path": str(saved_path),
            "configured": True,
            "config": updated.as_payload(),
        }

    @app.post("/api/model/setup", response_model=None)
    def setup_vision_model() -> dict[str, object]:
        """用户主动点击后，按需安装 vision 组件并下载本地模型权重（绝不静默联网）。"""
        if not model_setup_lock.acquire(blocking=False):
            raise HTTPException(status_code=409, detail="正在准备本地模型，请稍候")
        progress.begin("model-setup", "install", "准备本地模型", "正在准备本地模型")
        try:
            status = embed.model_status()
            if not status.vision_installed:
                progress.stage("install", "安装画面识别组件", "正在安装画面识别组件")
                ok, msg = config.install_vision_extra()
                if not ok:
                    raise HTTPException(status_code=503, detail=msg)
                status = embed.model_status()
                if not status.vision_installed:
                    raise HTTPException(
                        status_code=503,
                        detail="组件已安装但当前进程尚未加载，请重启 Cull 后重试",
                    )

            if not status.weights_present:
                progress.stage("download", "下载模型权重", "正在下载本地模型权重")
                try:
                    embed.pull_model(status.kind)
                except (OSError, ValueError) as exc:
                    raise HTTPException(
                        status_code=502, detail=f"模型下载失败：{exc}"
                    ) from exc
                status = embed.model_status()

            siglip_status = embed.model_status(embed.SIGLIP2_MODEL_KIND)
            if not siglip_status.weights_present:
                progress.stage(
                    "download", "下载语义模型权重", "正在下载本地语义模型权重"
                )
                try:
                    embed.pull_model(embed.SIGLIP2_MODEL_KIND)
                except (OSError, ValueError) as exc:
                    raise HTTPException(
                        status_code=502, detail=f"语义模型下载失败：{exc}"
                    ) from exc
                siglip_status = embed.model_status(embed.SIGLIP2_MODEL_KIND)

            progress.stage("config", "保存配置", "正在保存配置")
            cfg_file = config.config_path()
            updated = replace(config.load(cfg_file), vision_enabled=True)
            config.save(updated, cfg_file)
            return {
                "model": status.as_payload(),
                "semantic_model": siglip_status.as_payload(),
                "config": updated.as_payload(),
            }
        finally:
            progress.finish()
            model_setup_lock.release()

    @app.post("/api/video/setup", response_model=None)
    def setup_video_support() -> Response | dict[str, object]:
        """用户主动点击后，按需安装 video 扩展（imageio-ffmpeg）。"""
        if not video_setup_lock.acquire(blocking=False):
            raise HTTPException(status_code=409, detail="正在准备视频支持组件，请稍候")
        progress.begin("video-setup", "install", "安装视频支持组件", "正在安装视频支持组件")
        try:
            if active_video_backend.is_available():
                return {
                    "ok": True,
                    "video_available": True,
                    "command": video.INSTALL_VIDEO_CMD,
                    "message": "视频支持组件已就绪",
                }
            ok, msg = config.install_video_extra()
            if not ok:
                return JSONResponse(
                    status_code=503,
                    content={
                        "ok": False,
                        "video_available": False,
                        "detail": msg,
                        "error": msg,
                        "command": video.INSTALL_VIDEO_CMD,
                    },
                )
            if not active_video_backend.is_available():
                restart_msg = "组件已安装但当前进程尚未加载，请重启 Cull 后重试"
                return JSONResponse(
                    status_code=503,
                    content={
                        "ok": False,
                        "video_available": False,
                        "detail": restart_msg,
                        "error": restart_msg,
                        "command": video.INSTALL_VIDEO_CMD,
                    },
                )
            return {
                "ok": True,
                "video_available": True,
                "command": video.INSTALL_VIDEO_CMD,
                "message": msg,
            }
        finally:
            progress.finish()
            video_setup_lock.release()

    @app.post("/api/workspace/open", response_model=None)
    def workspace_open(request: OpenWorkspaceRequest) -> dict[str, object]:
        raw = request.folder.strip()
        if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in {'"', "'"}:
            raw = raw[1:-1].strip()
        if not raw:
            raise HTTPException(status_code=400, detail=f"找不到这个文件夹：{request.folder}")
        root = Path(raw).expanduser().resolve()
        if not root.is_dir():
            raise HTTPException(status_code=400, detail=f"找不到这个文件夹：{request.folder}")

        target_db = root / ".cull" / "cull.sqlite"
        target_db.parent.mkdir(parents=True, exist_ok=True)
        target_thumbs = target_db.parent / "thumbs"

        cfg = config.load()
        effective_mode = cfg.default_mode if request.mode is None else request.mode
        effective_window = cfg.time_window if request.time_window is None else request.time_window

        progress.begin("workspace-open", "scan", "扫描照片", "正在扫描照片")
        try:
            scan_report = index.scan_folder(
                root,
                target_db,
                on_progress=progress.on_progress,
                video_backend=active_video_backend,
            )
            progress.stage("rate", "检测清晰度与曝光", "正在检测清晰度与曝光")
            scores.run(target_db, on_progress=progress.on_progress)
            if effective_mode != "time" and cfg.vision_enabled:
                status = embed.model_status()
                if status.available:
                    progress.stage("embed", "分析画面特征", "正在本地分析画面特征")
                    embed.embed_library(
                        target_db, kind=status.kind, on_progress=progress.on_progress
                    )
            progress.stage("group", "智能分组", "正在智能分组")
            group_report = group.rebuild(
                target_db,
                window_s=effective_window,
                mode=effective_mode,
                phash_threshold=cfg.phash_threshold,
                visual_threshold=cfg.visual_threshold,
                max_group_size=cfg.max_group_size,
            )

            workspace.database = target_db
            workspace.cache = ThumbnailCache(target_thumbs, video_backend=active_video_backend)
            workspace.video_cache = VideoTranscodeCache(
                target_db.parent / "video_cache", backend=active_video_backend
            )
            workspace.root_folder = root

            live_session = store.session_state(target_db)
            _record_recent(recent_path, root, live_session)
            if auto_index_search:
                index_worker.start(target_db, scan_root=root)

            return {
                "folder": str(root),
                "photos": len(scan_report.photos),
                "clusters": group_report.clusters,
                "hashed": scan_report.stats.hashed,
                "unchanged": scan_report.stats.unchanged,
            }
        finally:
            progress.finish()

    @app.get("/api/session", response_model=None)
    def session() -> dict[str, object]:
        database, _ = workspace.require_loaded()
        payload = store.session_state(database).as_payload()
        payload["video_available"] = active_video_backend.is_available()
        payload["cache_info"] = _cache_info(workspace)
        clustering = payload.get("clustering")
        if isinstance(clustering, dict):
            clustering["models"] = [m.as_payload() for m in embed.list_models()]
        return payload

    @app.get("/api/overview", response_model=None)
    def overview() -> dict[str, object]:
        database, _ = workspace.require_loaded()
        return store.overview_stats(database)

    @app.get("/api/search", response_model=None)
    def search_photos(
        q: str = "",
        media: str = "all",
        place: str | None = None,
        limit: int = 60,
        include_weak: bool = False,
    ) -> dict[str, object]:
        database, _ = workspace.require_loaded()
        cfg = config.load()
        profile = hardware.resolve_vision_profile(cfg.vision_tier)
        active_encoder = _resolve_semantic_encoder(profile)
        report_obj = semantic.search_library(
            database,
            query=q,
            media=media,
            place=place,
            limit=limit,
            encoder=active_encoder,
            include_weak=include_weak,
        )
        active_kind = active_encoder.kind
        with store.connect(database) as db:
            known_places = store.list_known_places(db)
            known_persons = store.list_named_persons(db)
            stats = store.semantic_index_stats(db, active_kind)
        return {
            "query": report_obj.query,
            "parsed": {
                "place_filter": report_obj.parsed.place_filter,
                "media_filter": report_obj.parsed.media_filter,
                "semantic_query": report_obj.parsed.semantic_query,
                "person_filter": report_obj.parsed.person_filter,
            },
            "encoder_available": report_obj.semantic_available,
            "total": report_obj.total,
            "reason": report_obj.reason,
            "reason_code": report_obj.reason_code,
            "filtered_low_score_count": report_obj.filtered_low_score_count,
            "include_weak": include_weak,
            "indexed_photos": stats.indexed_photos,
            "indexed_videos": stats.indexed_videos,
            "indexed_video_frames": stats.video_frames,
            "known_places": known_places,
            "known_persons": known_persons,
            "items": [hit.as_payload() for hit in report_obj.hits],
        }

    @app.get("/api/persons", response_model=None)
    def list_persons() -> dict[str, object]:
        database, _ = workspace.require_loaded()
        with store.connect(database) as db:
            clusters = store.list_person_clusters(db)
        return {"persons": [cluster.as_payload() for cluster in clusters]}

    @app.post("/api/persons/{cluster_id}/rename", response_model=None)
    def rename_person(cluster_id: int, request: PersonRenameRequest) -> dict[str, object]:
        database, _ = workspace.require_loaded()
        with store.connect(database) as db:
            try:
                cluster = store.rename_person_cluster(db, cluster_id, request.name)
            except LookupError as exc:
                raise HTTPException(status_code=404, detail=str(exc)) from exc
            db.commit()
        return {"person": cluster.as_payload()}

    @app.get("/api/search/status", response_model=None)
    def search_index_status() -> dict[str, object]:
        database, _ = workspace.require_loaded()
        cfg = config.load()
        profile = hardware.resolve_vision_profile(cfg.vision_tier)
        payload: dict[str, object] = dict(index_worker.status(database))
        payload["encoder_available"] = _resolve_semantic_encoder(profile).is_available()
        active_describer = (
            vlm_describer
            if vlm_describer is not None
            else vlm.default_describer(profile)
        )
        payload["vlm_available"] = bool(
            profile.vlm_model_kind is not None
            and active_describer is not None
            and active_describer.is_available()
        )
        payload["vlm_model_kind"] = profile.vlm_model_kind
        with store.connect(database) as db:
            caption_stats = store.caption_index_stats(db)
            person_stats = store.person_index_stats(db)
            object_stats = store.object_index_stats(db)
        worker_persons = payload.get("persons_indexed")
        persons_value = worker_persons if isinstance(worker_persons, int) else 0
        payload["persons_indexed"] = max(persons_value, person_stats.indexed)
        payload["persons_clusters"] = person_stats.clusters
        worker_objects = payload.get("objects_indexed")
        objects_value = worker_objects if isinstance(worker_objects, int) else 0
        payload["objects_indexed"] = max(objects_value, object_stats.indexed)
        if "face_detector_available" not in payload:
            payload["face_detector_available"] = False
        if "object_detector_available" not in payload:
            payload["object_detector_available"] = False
        worker_indexed = payload.get("captions_indexed")
        worker_total = payload.get("captions_total")
        indexed_value = worker_indexed if isinstance(worker_indexed, int) else 0
        total_value = worker_total if isinstance(worker_total, int) else 0
        payload["captions_indexed"] = max(indexed_value, caption_stats.indexed)
        payload["captions_total"] = caption_stats.total or total_value
        payload["profile"] = _vision_profile_payload(cfg, profile)
        return payload

    @app.post("/api/search/profile", response_model=None)
    def update_search_profile(request: SearchProfileRequest) -> dict[str, object]:
        selected_tier = (
            request.vision_tier if request.vision_tier is not None else request.tier
        )
        if selected_tier is None:
            raise HTTPException(status_code=400, detail="请选择视觉性能档位")
        cfg_file = config.config_path()
        updated = replace(config.load(cfg_file), vision_tier=selected_tier)
        config.save(updated, cfg_file)
        profile = hardware.resolve_vision_profile(updated.vision_tier)
        return {
            "profile": _vision_profile_payload(updated, profile),
            "config": updated.as_payload(),
        }

    @app.post("/api/photos/{photo_id}/place", response_model=None)
    def update_photo_place(photo_id: int, request: PhotoPlaceRequest) -> dict[str, object]:
        database, _ = workspace.require_loaded()
        try:
            record = places.set_manual_place(database, photo_id, request.place_name)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return {
            "photo_id": photo_id,
            "place": None if record is None else record.as_payload(),
        }

    @app.put("/api/photos/{photo_id}/trim", response_model=None)
    def set_video_trim(photo_id: int, request: VideoTrimRequest) -> dict[str, object]:
        database, _ = workspace.require_loaded()
        try:
            record = store.upsert_video_trim(
                database, photo_id, start_ms=request.start_ms, end_ms=request.end_ms
            )
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return record.as_payload()

    @app.delete("/api/photos/{photo_id}/trim", response_model=None)
    def clear_video_trim(photo_id: int) -> dict[str, object]:
        database, _ = workspace.require_loaded()
        store.clear_video_trim(database, photo_id)
        return {"photo_id": photo_id, "cleared": True}

    @app.post("/api/search/index", response_model=None)
    def run_search_index() -> dict[str, object]:
        database, _ = workspace.require_loaded()
        return dict(index_worker.start(database, scan_root=workspace.root_folder))

    @app.post("/api/search/index/pause", response_model=None)
    def pause_search_index() -> dict[str, object]:
        database, _ = workspace.require_loaded()
        index_worker.pause()
        return dict(index_worker.status(database))

    @app.post("/api/group/rebuild", response_model=None)
    def rebuild_groups(request: GroupRebuildRequest) -> dict[str, object]:
        database, _ = workspace.require_loaded()
        report_obj = group.rebuild(
            database,
            window_s=request.window_s,
            mode=request.mode,
            phash_threshold=request.phash_threshold,
            visual_threshold=request.visual_threshold,
            max_group_size=request.max_group_size,
            visual_kind=request.visual_model,
        )
        return {"group": report_obj.as_payload()}

    @app.post("/api/embed", response_model=None)
    def run_embed(request: EmbedRequest) -> dict[str, object]:
        database, _ = workspace.require_loaded()
        progress.begin("embed", "embed", "计算视觉向量", "正在计算视觉向量")
        try:
            report_obj = embed.embed_library(
                database,
                kind=request.model,
                batch_size=request.batch_size,
                on_progress=progress.on_progress,
            )
        except embed.UnknownModelError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except embed.ModelNotReadyError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        finally:
            progress.finish()
        return {"embed": report_obj.as_payload()}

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

    def _resolve_compat_video(
        source: Path,
        video_cache: VideoTranscodeCache,
        *,
        duration_ms: int | None = None,
    ) -> Path:
        try:
            return video_cache.get_or_transcode(source, duration_ms=duration_ms)
        except video.VideoUnavailableError as exc:
            raise HTTPException(status_code=501, detail=str(exc)) from exc
        except video.UnreadableVideoError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except video.TranscodeCancelledError as exc:
            raise HTTPException(status_code=499, detail=str(exc)) from exc

    @app.get("/live/{photo_id}")
    def live(photo_id: int, request: Request, compat: bool = False) -> Response:
        """Live Photo 的最小单段 Range 流；``?compat=1`` 按需转码为 H.264 MP4。"""
        database, video_cache = workspace.require_video_cache()
        with store.connect(database) as db:
            path = store.live_photo_path(db, photo_id)
        if path is None or not path.is_file():
            raise HTTPException(status_code=404, detail="这张照片没有可播放的 Live Photo")
        if compat:
            transcoded = _resolve_compat_video(path, video_cache)
            return _serve_range_stream(transcoded, request, media_type="video/mp4")
        return _serve_range_stream(path, request, media_type="video/quicktime")

    @app.get("/video/{photo_id}")
    def video_stream(photo_id: int, request: Request, compat: bool = False) -> Response:
        """独立视频的单段 Range 流；``?compat=1`` 按需转码为 H.264 MP4。"""
        database, video_cache = workspace.require_video_cache()
        info = store.photo_file_info(database, photo_id)
        if info is None or info.media_kind != "video" or not info.path.is_file():
            raise HTTPException(status_code=404, detail="库里没有可播放的视频")
        if compat:
            transcoded = _resolve_compat_video(
                info.path, video_cache, duration_ms=info.duration_ms
            )
            return _serve_range_stream(transcoded, request, media_type="video/mp4")
        return _serve_range_stream(
            info.path, request, media_type=video.media_type_for(info.path)
        )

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
        info = store.photo_file_info(database, photo_id)
        if info is None:
            raise HTTPException(status_code=404, detail="库里没有这张照片")
        payload = cache.get(photo_id, info.path, size, media_kind=info.media_kind)
        if payload is None:
            raise HTTPException(status_code=404, detail="这张图解不出缩略图")
        return Response(content=payload, media_type="image/jpeg")

    @app.get("/thumbs/{photo_id}/filmstrip")
    def filmstrip(photo_id: int) -> Response:
        database, cache = workspace.require_loaded()
        info = store.photo_file_info(database, photo_id)
        if info is None or info.media_kind != "video" or not info.path.is_file():
            raise HTTPException(status_code=404, detail="库里没有可播放的视频")
        with store.connect(database) as db:
            known = index._known_photo(db, info.path)
        if known is None or known.missing_at is not None:
            raise HTTPException(status_code=404, detail="这张视频当前不在活跃库中")
        try:
            strip_path = thumbs.get_or_create_filmstrip(
                cache.root,
                known.photo.content_hash,
                info.path,
                backend=active_video_backend,
                duration_ms=info.duration_ms,
            )
            content = strip_path.read_bytes()
        except (video.VideoUnavailableError, video.UnreadableVideoError, OSError) as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return Response(
            content=content,
            media_type="image/jpeg",
            headers={"Cache-Control": "private, max-age=86400"},
        )

    @app.get("/api/quarantine/preview", response_model=None)
    def quarantine_preview() -> dict[str, object]:
        database, _ = workspace.require_loaded()
        return {
            "preview": quarantine.preview_purge(
                database, video_backend=active_video_backend
            ).as_payload()
        }

    @app.post("/api/quarantine/purge", response_model=None)
    def quarantine_purge(request: QuarantinePurgeRequest) -> dict[str, object]:
        database, _ = workspace.require_loaded()
        _ = request.confirm
        try:
            report = quarantine.purge(
                database, apply=True, video_backend=active_video_backend
            )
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

    if auto_index_search and workspace.database is not None:
        index_worker.start(workspace.database, scan_root=workspace.root_folder)

    return app
