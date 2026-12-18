"""后台全自动排队索引：按「地点 → 照片 → 视频 → 理解」顺序增量执行，可暂停/断点续跑。

* 单工作线程、daemon、按图库路径隔离状态；
* 每批照片 / 每条视频检查暂停信号，暂停只停在安全边界（已提交的 batch 不回滚）；
* 不写 stdout（页面层只走 HTTP）、不调用任何物理删除接口（P2）。
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from pathlib import Path
from typing import Literal, TypedDict, cast

from cull import config, hardware, objects, persons, places, semantic, store, video, vlm

WorkerState = Literal["idle", "running", "paused", "done", "error"]
WorkerStage = Literal[
    "idle", "places", "photos", "videos", "persons", "objects", "captions", "done"
]


class SearchIndexStatus(TypedDict):
    state: WorkerState
    stage: WorkerStage
    places_done: int
    places_total: int
    photos_indexed: int
    photos_total: int
    videos_indexed: int
    videos_total: int
    video_frames_indexed: int
    encoder_available: bool
    persons_indexed: int
    persons_clusters: int
    objects_indexed: int
    face_detector_available: bool
    object_detector_available: bool
    captions_indexed: int
    captions_total: int
    vlm_available: bool
    vlm_model_kind: str | None
    error: str | None


def _idle_status(
    encoder_available: bool,
    *,
    vlm_available: bool = False,
    vlm_model_kind: str | None = None,
    face_detector_available: bool = False,
    object_detector_available: bool = False,
) -> SearchIndexStatus:
    return {
        "state": "idle",
        "stage": "idle",
        "places_done": 0,
        "places_total": 0,
        "photos_indexed": 0,
        "photos_total": 0,
        "videos_indexed": 0,
        "videos_total": 0,
        "video_frames_indexed": 0,
        "encoder_available": encoder_available,
        "persons_indexed": 0,
        "persons_clusters": 0,
        "objects_indexed": 0,
        "face_detector_available": face_detector_available,
        "object_detector_available": object_detector_available,
        "captions_indexed": 0,
        "captions_total": 0,
        "vlm_available": vlm_available,
        "vlm_model_kind": vlm_model_kind,
        "error": None,
    }


class SearchIndexWorker:
    """按图库隔离的后台索引调度器（每库同一时间至多一个线程）。"""

    def __init__(
        self,
        encoder: semantic.SemanticEncoder | None = None,
        video_backend: video.VideoBackend | None = None,
        profile_provider: Callable[[], hardware.VisionProfile] | None = None,
        model_dir: Path | None = None,
        vlm_describer: vlm.VlmDescriber | None = None,
        face_detector: persons.FaceDetector | None = None,
        object_detector: objects.ObjectDetector | None = None,
    ) -> None:
        self._encoder = encoder
        self._video_backend = video_backend
        self._profile_provider = profile_provider
        self._model_dir = model_dir
        self._vlm_describer = vlm_describer
        self._face_detector = face_detector
        self._object_detector = object_detector
        self._lock = threading.Lock()
        self._encoder_lock = threading.Lock()
        self._encoder_cache: dict[tuple[object, ...], semantic.SemanticEncoder] = {}
        self._statuses: dict[str, dict[str, object]] = {}
        self._threads: dict[str, threading.Thread] = {}
        self._pause_events: dict[str, threading.Event] = {}
        self._active_key: str | None = None

    def _current_profile(self) -> hardware.VisionProfile:
        if self._profile_provider is not None:
            return self._profile_provider()
        return hardware.resolve_vision_profile(config.load().vision_tier)

    def _active_encoder(
        self, profile: hardware.VisionProfile | None = None
    ) -> semantic.SemanticEncoder:
        if self._encoder is not None:
            return self._encoder
        active_profile = self._current_profile() if profile is None else profile
        cache_key = (
            active_profile.tier,
            active_profile.semantic_backend,
            active_profile.semantic_model_kind,
            str(semantic.resolve_siglip2_dir(self._model_dir)),
        )
        with self._encoder_lock:
            cached = self._encoder_cache.get(cache_key)
            if cached is None:
                cached = semantic.default_encoder(active_profile, self._model_dir)
                self._encoder_cache[cache_key] = cached
            return cached

    def _encoder_available(self) -> bool:
        return self._active_encoder().is_available()

    def _kind(self) -> str:
        return self._active_encoder().kind

    def _active_describer(
        self, profile: hardware.VisionProfile | None = None
    ) -> vlm.VlmDescriber | None:
        if self._vlm_describer is not None:
            return self._vlm_describer
        active_profile = self._current_profile() if profile is None else profile
        return vlm.default_describer(active_profile)

    def _vlm_status(self) -> tuple[bool, str | None]:
        profile = self._current_profile()
        describer = self._active_describer(profile)
        available = bool(
            profile.vlm_model_kind is not None
            and describer is not None
            and describer.is_available()
        )
        return available, profile.vlm_model_kind

    def _active_face_detector(self) -> persons.FaceDetector | None:
        if self._face_detector is not None:
            return self._face_detector
        return persons.default_face_detector()

    def _active_object_detector(self) -> objects.ObjectDetector | None:
        if self._object_detector is not None:
            return self._object_detector
        return objects.default_object_detector()

    def _detector_flags(self) -> tuple[bool, bool]:
        face_detector = self._active_face_detector()
        object_detector = self._active_object_detector()
        return (
            bool(face_detector is not None and face_detector.is_available()),
            bool(object_detector is not None and object_detector.is_available()),
        )

    def status(self, db_path: Path | str | None = None) -> SearchIndexStatus:
        key = self._key(db_path) if db_path is not None else self._active_key
        with self._lock:
            if key is not None and key in self._statuses:
                payload = dict(self._statuses[key])
                return cast(SearchIndexStatus, payload)
        vlm_available, vlm_model_kind = self._vlm_status()
        face_available, object_available = self._detector_flags()
        return _idle_status(
            self._encoder_available(),
            vlm_available=vlm_available,
            vlm_model_kind=vlm_model_kind,
            face_detector_available=face_available,
            object_detector_available=object_available,
        )

    def start(self, db_path: Path | str, scan_root: Path | None = None) -> SearchIndexStatus:
        resolved = Path(db_path).resolve()
        key = str(resolved)
        with self._lock:
            existing_thread = self._threads.get(key)
            existing_status = self._statuses.get(key)
            if (
                existing_thread is not None
                and existing_thread.is_alive()
                and existing_status is not None
                and existing_status.get("state") == "running"
            ):
                return cast(SearchIndexStatus, dict(existing_status))
            previous_thread = existing_thread
        if previous_thread is not None and previous_thread.is_alive():
            event = self._pause_events.get(key)
            if event is not None:
                event.set()
            previous_thread.join(timeout=2.0)
        event = threading.Event()
        with self._lock:
            previous = self._statuses.get(key)
            vlm_available, vlm_model_kind = self._vlm_status()
            face_available, object_available = self._detector_flags()
            base = _idle_status(
                self._encoder_available(),
                vlm_available=vlm_available,
                vlm_model_kind=vlm_model_kind,
                face_detector_available=face_available,
                object_detector_available=object_available,
            )
            if previous is not None and previous.get("state") == "paused":
                for field in (
                    "places_done",
                    "places_total",
                    "photos_indexed",
                    "photos_total",
                    "videos_indexed",
                    "videos_total",
                    "video_frames_indexed",
                    "persons_indexed",
                    "persons_clusters",
                    "objects_indexed",
                    "captions_indexed",
                    "captions_total",
                ):
                    value = previous.get(field, 0)
                    if isinstance(value, int):
                        base[field] = value
            base["state"] = "running"
            base["stage"] = "places"
            base["error"] = None
            base["encoder_available"] = self._encoder_available()
            self._statuses[key] = dict(base)
            self._pause_events[key] = event
            self._active_key = key
            thread = threading.Thread(
                target=self._run,
                args=(key, resolved, scan_root, event),
                name="cull-search-index",
                daemon=True,
            )
            self._threads[key] = thread
            thread.start()
            return cast(SearchIndexStatus, dict(self._statuses[key]))

    def pause(self) -> SearchIndexStatus:
        with self._lock:
            keys = [self._active_key] if self._active_key is not None else list(self._statuses)
            for key in keys:
                event = self._pause_events.get(key)
                if event is not None:
                    event.set()
                payload = self._statuses.get(key)
                if payload is not None and payload.get("state") == "running":
                    payload["state"] = "paused"
        return self.status()

    def shutdown(self) -> None:
        with self._lock:
            events = list(self._pause_events.values())
            threads = list(self._threads.values())
        for event in events:
            event.set()
        for thread in threads:
            if thread.is_alive() and thread is not threading.current_thread():
                thread.join(timeout=2.0)

    @staticmethod
    def _key(db_path: Path | str) -> str:
        return str(Path(db_path).resolve())

    def _update(self, key: str, **changes: object) -> None:
        with self._lock:
            payload = self._statuses.get(key)
            if payload is None:
                return
            payload.update(changes)

    def _set_paused(self, key: str, stage: WorkerStage) -> None:
        self._update(key, state="paused", stage=stage)

    def _counts(self, db_path: Path) -> tuple[int, int]:
        with store.connect(db_path.resolve()) as db:
            row = db.execute(
                "SELECT"
                " SUM(CASE WHEN media_kind = 'photo' THEN 1 ELSE 0 END),"
                " SUM(CASE WHEN media_kind = 'video' THEN 1 ELSE 0 END)"
                " FROM photo WHERE missing_at IS NULL"
            ).fetchone()
        if row is None:
            return (0, 0)
        return (int(row[0] or 0), int(row[1] or 0))

    def _coverage(self, db_path: Path) -> tuple[int, int, int]:
        with store.connect(db_path.resolve()) as db:
            stats = store.semantic_index_stats(db, self._kind())
        return (stats.indexed_photos, stats.indexed_videos, stats.video_frames)

    def _run(
        self,
        key: str,
        db_path: Path,
        scan_root: Path | None,
        pause_event: threading.Event,
    ) -> None:
        try:
            photos_total, videos_total = self._counts(db_path)
            self._update(
                key,
                state="running",
                stage="places",
                places_total=photos_total + videos_total,
                photos_total=photos_total,
                videos_total=videos_total,
            )

            def on_places(done: int, total: int) -> None:
                self._update(key, places_done=done, places_total=total)

            with store.connect(db_path.resolve()) as db:
                places.backfill_places(
                    db,
                    scan_root=scan_root,
                    should_stop=pause_event.is_set,
                    on_progress=on_places,
                )
                db.commit()
            if pause_event.is_set():
                self._set_paused(key, "places")
                return
            self._update(
                key,
                places_done=photos_total + videos_total,
                places_total=photos_total + videos_total,
            )

            profile = self._current_profile()
            active_encoder = self._active_encoder(profile)
            thumbs_root = db_path.parent / "thumbs"
            self._update(key, stage="photos")
            photos_indexed, videos_indexed, frames_indexed = self._coverage(db_path)
            self._update(
                key,
                photos_indexed=photos_indexed,
                videos_indexed=videos_indexed,
                video_frames_indexed=frames_indexed,
            )
            if pause_event.is_set():
                self._set_paused(key, "photos")
                return
            photo_report = semantic.index_semantic(
                db_path,
                encoder=active_encoder,
                video_backend=self._video_backend,
                model_dir=self._model_dir,
                batch_size=profile.photo_batch_size,
                stages=("photos",),
                should_stop=pause_event.is_set,
                thumbs_root=thumbs_root,
                decode_workers=profile.decode_workers,
                video_extract_workers=profile.video_extract_workers,
                profile=profile,
                on_progress=lambda done, total: self._update(
                    key, photos_indexed=done, photos_total=total
                ),
            )
            self._update(key, encoder_available=photo_report.available)
            photos_indexed, videos_indexed, frames_indexed = self._coverage(db_path)
            self._update(
                key,
                photos_indexed=photos_indexed,
                videos_indexed=videos_indexed,
                video_frames_indexed=frames_indexed,
            )
            if photo_report.paused or pause_event.is_set():
                self._set_paused(key, "photos")
                return

            self._update(key, stage="videos")
            if pause_event.is_set():
                self._set_paused(key, "videos")
                return
            video_report = semantic.index_semantic(
                db_path,
                encoder=active_encoder,
                video_backend=self._video_backend,
                model_dir=self._model_dir,
                batch_size=profile.video_batch_size,
                stages=("videos",),
                should_stop=pause_event.is_set,
                thumbs_root=thumbs_root,
                decode_workers=profile.decode_workers,
                video_extract_workers=profile.video_extract_workers,
                profile=profile,
                on_progress=lambda done, total: self._update(
                    key, videos_indexed=done, videos_total=total
                ),
            )
            self._update(key, encoder_available=video_report.available)
            photos_indexed, videos_indexed, frames_indexed = self._coverage(db_path)
            self._update(
                key,
                photos_indexed=photos_indexed,
                videos_indexed=videos_indexed,
                video_frames_indexed=frames_indexed,
            )
            if video_report.paused or pause_event.is_set():
                self._set_paused(key, "videos")
                return

            face_detector = self._active_face_detector()
            face_available = bool(
                face_detector is not None and face_detector.is_available()
            )
            with store.connect(db_path.resolve()) as db:
                person_stats = store.person_index_stats(db)
            self._update(
                key,
                stage="persons",
                face_detector_available=face_available,
                persons_indexed=person_stats.indexed,
                persons_clusters=person_stats.clusters,
            )
            if pause_event.is_set():
                self._set_paused(key, "persons")
                return
            if face_available and face_detector is not None:
                person_report = persons.index_persons(
                    db_path,
                    detector=face_detector,
                    thumbs_root=thumbs_root,
                    should_stop=pause_event.is_set,
                    on_progress=lambda done, total: self._update(
                        key, persons_indexed=done
                    ),
                )
                with store.connect(db_path.resolve()) as db:
                    person_stats = store.person_index_stats(db)
                self._update(
                    key,
                    persons_indexed=person_stats.indexed,
                    persons_clusters=person_stats.clusters,
                )
                if person_report.paused or pause_event.is_set():
                    self._set_paused(key, "persons")
                    return

            object_detector = self._active_object_detector()
            object_available = bool(
                object_detector is not None and object_detector.is_available()
            )
            with store.connect(db_path.resolve()) as db:
                object_stats = store.object_index_stats(db)
            self._update(
                key,
                stage="objects",
                object_detector_available=object_available,
                objects_indexed=object_stats.indexed,
            )
            if pause_event.is_set():
                self._set_paused(key, "objects")
                return
            if object_available and object_detector is not None:
                object_report = objects.index_objects(
                    db_path,
                    detector=object_detector,
                    thumbs_root=thumbs_root,
                    should_stop=pause_event.is_set,
                    on_progress=lambda done, total: self._update(
                        key, objects_indexed=done
                    ),
                )
                with store.connect(db_path.resolve()) as db:
                    object_stats = store.object_index_stats(db)
                self._update(
                    key, objects_indexed=object_stats.indexed
                )
                if object_report.paused or pause_event.is_set():
                    self._set_paused(key, "objects")
                    return

            describer = self._active_describer(profile)
            captions_enabled = bool(
                profile.vlm_model_kind is not None
                and describer is not None
                and describer.is_available()
            )
            self._update(
                key,
                vlm_available=captions_enabled,
                vlm_model_kind=profile.vlm_model_kind,
            )
            if not captions_enabled or describer is None:
                self._update(key, state="done", stage="done", error=None)
                return

            with store.connect(db_path.resolve()) as db:
                caption_stats = store.caption_index_stats(db)
            self._update(
                key,
                stage="captions",
                captions_indexed=caption_stats.indexed,
                captions_total=caption_stats.total,
            )
            if pause_event.is_set():
                self._set_paused(key, "captions")
                return
            caption_report = vlm.index_captions(
                db_path,
                describer=describer,
                video_backend=self._video_backend,
                thumbs_root=thumbs_root,
                profile=profile,
                should_stop=pause_event.is_set,
                on_progress=lambda done, total: self._update(
                    key, captions_indexed=done, captions_total=total
                ),
            )
            with store.connect(db_path.resolve()) as db:
                caption_stats = store.caption_index_stats(db)
            self._update(
                key,
                captions_indexed=caption_stats.indexed,
                captions_total=caption_stats.total,
                vlm_available=caption_report.available,
            )
            if caption_report.paused or pause_event.is_set():
                self._set_paused(key, "captions")
                return
            self._update(key, state="done", stage="done", error=None)
        except Exception as exc:
            self._update(key, state="error", error=str(exc))
