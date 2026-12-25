"""v0.6 只读图库画像（Library Brief）引擎。

面向下游 AI 剪辑的素材大脑入口：只读 SQLite，聚合可用素材盘子、索引覆盖、
自然章节、地点/人物/主题分布、技术特征与客观代表素材指针。

严格边界（见 2026-12-17-v06-library-brief.md）：

* 只读：使用 SQLite URI ``mode=ro`` + ``PRAGMA query_only = ON``，不调用会触发
  迁移的 ``store.connect()``，不创建文件、不写库、不迁移旧库、不探测媒体文件。
* 不做美学判断（P1）：代表素材只按客观规则（锁定/星标、避开瑕疵、时间首中尾分桶）
  选取；瑕疵判定只读最新 ``rate_run.cutoffs`` 并用 ``signals.tag_of`` 计算。
* 纯本地离线（P3）：不联网、不启动 ffmpeg、不读写缓存目录。
* 兼容旧库：通过 ``PRAGMA table_info`` 与 ``sqlite_master`` 动态探测列/表，v19 缺
  v20 三列或可选索引表缺失时按 ``NULL`` / 零覆盖降级，绝不写库修复。
"""

from __future__ import annotations

import json
import math
import sqlite3
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path, PurePath
from typing import Final, Literal

from cull import semantic, signals, store

Scope = Literal["usable", "all"]
MediaFilter = Literal["all", "video", "photo"]

SCOPES: Final[tuple[Scope, ...]] = ("usable", "all")
MEDIA_FILTERS: Final[tuple[MediaFilter, ...]] = ("all", "video", "photo")
_HDR_VALUES: Final = frozenset({"sdr", "hlg", "pq", "dovi"})
_HDR_BUCKETS: Final = ("sdr", "hlg", "pq", "dovi", "unknown")
_DEFAULT_TOP_K: Final = 10
_DEFAULT_REPS: Final = 3
_DEFAULT_GAP_HOURS: Final = 6.0
_DEFAULT_LIMIT: Final = 100


class BriefError(Exception):
    """图库画像的公共错误基类。"""


class BriefNotFoundError(BriefError):
    """数据库文件或指定章节不存在。"""


class BriefDatabaseError(BriefError):
    """数据库不可读、缺少基础表或基础查询失败。"""


# --------------------------------------------------------------------- 只读连接


def _is_clean_wal_database(path: Path) -> bool:
    """数据库头标记为 WAL 模式、且盘上没有未合并 -wal 文件（已干净关闭）。"""
    try:
        with path.open("rb") as handle:
            header = handle.read(20)
    except OSError:
        return False
    if len(header) < 20 or header[18] != 2 or header[19] != 2:
        return False
    return not Path(f"{path}-wal").exists()


def _sqlite_readonly_uri(path: PurePath, *, immutable: bool = False) -> str:
    """把路径编码为 SQLite 只读 file URI，兼容 POSIX、Windows 盘符与 UNC 路径。"""
    resolved = path.resolve() if isinstance(path, Path) else path
    query = "mode=ro&immutable=1" if immutable else "mode=ro"
    return f"{resolved.as_uri()}?{query}"


@contextmanager
def _readonly_connection(db_path: Path) -> Iterator[sqlite3.Connection]:
    """以 SQLite 只读 URI 打开数据库并关闭写入能力；不创建、不迁移、不建 -wal。

    普通日志模式的库直接使用 ``mode=ro``；已干净关闭的 WAL 库若仍用 ``mode=ro``，
    SQLite 会在目录里补建 ``-wal`` / ``-shm``，因此改用 ``mode=ro&immutable=1``
    读取主文件，保证磁盘零新增文件。
    """
    path = db_path.expanduser()
    if not path.exists():
        raise BriefNotFoundError(f"数据库文件不存在：{path}")
    if not path.is_file():
        raise BriefDatabaseError(f"数据库路径不是文件：{path}")
    uri = _sqlite_readonly_uri(path, immutable=_is_clean_wal_database(path))
    try:
        connection = sqlite3.connect(uri, uri=True)
    except sqlite3.Error as exc:
        raise BriefDatabaseError(f"无法只读打开数据库：{path}（{exc}）") from exc
    try:
        connection.execute("PRAGMA query_only = ON")
    except sqlite3.Error as exc:
        connection.close()
        raise BriefDatabaseError(f"无法设置只读查询模式：{path}（{exc}）") from exc
    try:
        yield connection
    finally:
        connection.close()


# ------------------------------------------------------------------- 数据装载


@dataclass(frozen=True)
class _Photo:
    id: int
    path: str
    width: int | None
    height: int | None
    taken_local: str | None
    media_kind: str
    duration_ms: int | None
    video_codec: str | None
    fps: float | None
    hdr_format: str | None
    has_audio: bool | None
    missing_at: str | None


@dataclass(frozen=True)
class _Caption:
    model_kind: str
    summary: str
    tags: tuple[str, ...]
    scene: str
    ocr_text: str


@dataclass(frozen=True)
class _Object:
    label: str
    label_zh: str
    confidence: float


@dataclass(frozen=True)
class _Dataset:
    photos: dict[int, _Photo]
    marks: dict[int, tuple[str, ...]]
    decisions: dict[int, str]
    viewed: set[int]
    quarantined: set[int]
    places: dict[int, str]
    trims: dict[int, tuple[int | None, int | None]]
    signal_flags: dict[int, tuple[store.SignalFlag, ...]]
    captions: dict[int, _Caption]
    objects: dict[int, list[_Object]]
    faces: dict[int, list[int | None]]
    cluster_names: dict[int, str]
    semantic_photos: set[int]
    semantic_video_frames: dict[int, int]


def _opt_str(value: object) -> str | None:
    return value if isinstance(value, str) else None


def _opt_int(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    return value if isinstance(value, int) else None


def _opt_float(value: object) -> float | None:
    if isinstance(value, bool):
        return None
    return float(value) if isinstance(value, (int, float)) else None


def _require_int(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise BriefDatabaseError(f"数据库行期望整数，读到 {value!r}")
    return value


def _opt_codec(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    return value if value.strip() else None


def _valid_fps(value: object) -> float | None:
    number = _opt_float(value)
    if number is None or not math.isfinite(number) or number <= 0:
        return None
    return number


def _opt_audio(value: object) -> bool | None:
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        if value == 1:
            return True
        if value == 0:
            return False
    return None


def _canonical_hdr(value: str | None) -> str | None:
    if value is None:
        return None
    return value if value in _HDR_VALUES else None


def _table_names(db: sqlite3.Connection) -> set[str]:
    return {
        str(row[0])
        for row in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        if isinstance(row[0], str)
    }


def _table_columns(db: sqlite3.Connection, table: str) -> set[str]:
    return {
        str(row[1])
        for row in db.execute(f"PRAGMA table_info({table})")
        if isinstance(row[1], str)
    }


def _load_photos(
    db: sqlite3.Connection, tables: set[str], photo_columns: set[str]
) -> dict[int, _Photo]:
    if "photo" not in tables:
        raise BriefDatabaseError("数据库缺少 photo 表，无法生成图库画像")
    if not {"id", "path"} <= photo_columns:
        raise BriefDatabaseError("数据库 photo 表缺少基础列（id/path）")

    def col(name: str) -> str:
        return name if name in photo_columns else "NULL"

    sql = (
        "SELECT id, path,"
        f" {col('width')}, {col('height')}, {col('taken_local')},"
        f" {col('media_kind')}, {col('duration_ms')}, {col('video_codec')},"
        f" {col('fps')}, {col('hdr_format')}, {col('has_audio')}, {col('missing_at')}"
        " FROM photo ORDER BY id"
    )
    photos: dict[int, _Photo] = {}
    for row in db.execute(sql):
        photo_id = _require_int(row[0])
        raw_path = row[1]
        if not isinstance(raw_path, str):
            raise BriefDatabaseError(f"photo id={photo_id} 的 path 不是文本")
        media_raw = _opt_str(row[5])
        photos[photo_id] = _Photo(
            id=photo_id,
            path=raw_path,
            width=_opt_int(row[2]),
            height=_opt_int(row[3]),
            taken_local=_opt_str(row[4]),
            media_kind="video" if media_raw == "video" else "photo",
            duration_ms=_opt_int(row[6]),
            video_codec=_opt_codec(row[7]),
            fps=_valid_fps(row[8]),
            hdr_format=_opt_str(row[9]),
            has_audio=_opt_audio(row[10]),
            missing_at=_opt_str(row[11]),
        )
    return photos


def _load_marks(db: sqlite3.Connection, tables: set[str]) -> dict[int, tuple[str, ...]]:
    if "photo_mark" not in tables:
        return {}
    buckets: dict[int, set[str]] = {}
    for row in db.execute(
        "SELECT photo_id, kind FROM photo_mark WHERE undone_at IS NULL ORDER BY id"
    ):
        photo_id = _require_int(row[0])
        kind = _opt_str(row[1])
        if kind is not None:
            buckets.setdefault(photo_id, set()).add(kind)
    return {
        photo_id: tuple(kind for kind in ("star", "lock") if kind in kinds)
        for photo_id, kinds in buckets.items()
    }


def _load_decisions(db: sqlite3.Connection, tables: set[str]) -> dict[int, str]:
    if "decision" not in tables:
        return {}
    rows = db.execute(
        "SELECT d.photo_id, d.action FROM decision d"
        " WHERE d.undone_at IS NULL"
        " AND d.id = ("
        "   SELECT MAX(id) FROM decision"
        "   WHERE photo_id = d.photo_id AND undone_at IS NULL"
        " )"
    ).fetchall()
    decisions: dict[int, str] = {}
    for row in rows:
        photo_id = _require_int(row[0])
        action = _opt_str(row[1])
        if action is not None:
            decisions[photo_id] = action
    return decisions


def _load_id_set(db: sqlite3.Connection, tables: set[str], table: str, where: str = "") -> set[int]:
    if table not in tables:
        return set()
    sql = f"SELECT photo_id FROM {table}" + (f" WHERE {where}" if where else "")
    return {_require_int(row[0]) for row in db.execute(sql)}


def _load_places(db: sqlite3.Connection, tables: set[str]) -> dict[int, str]:
    if "photo_place" not in tables:
        return {}
    places: dict[int, str] = {}
    for row in db.execute("SELECT photo_id, place_name FROM photo_place"):
        photo_id = _require_int(row[0])
        name = _opt_str(row[1])
        if name is not None:
            places[photo_id] = name
    return places


def _load_trims(
    db: sqlite3.Connection, tables: set[str]
) -> dict[int, tuple[int | None, int | None]]:
    if "video_trim" not in tables:
        return {}
    trims: dict[int, tuple[int | None, int | None]] = {}
    for row in db.execute("SELECT photo_id, start_ms, end_ms FROM video_trim"):
        photo_id = _require_int(row[0])
        trims[photo_id] = (_opt_int(row[1]), _opt_int(row[2]))
    return trims


def _load_signal_flags(
    db: sqlite3.Connection, tables: set[str]
) -> dict[int, tuple[store.SignalFlag, ...]]:
    if "rate_run" not in tables or "score" not in tables:
        return {}
    run_row = db.execute(
        "SELECT cutoffs FROM rate_run ORDER BY id DESC LIMIT 1"
    ).fetchone()
    if run_row is None:
        return {}
    try:
        cutoffs = signals.Cutoffs.from_payload(json.loads(str(run_row[0])))
    except (TypeError, ValueError, KeyError) as exc:
        raise BriefDatabaseError(f"rate_run.cutoffs 无法解析：{exc}") from exc

    verdicts: dict[tuple[int, str], str] = {}
    if "signal_verdict" in tables:
        for row in db.execute(
            "SELECT photo_id, signal, verdict FROM signal_verdict WHERE undone_at IS NULL"
        ):
            photo_id = _require_int(row[0])
            signal = _opt_str(row[1])
            verdict = _opt_str(row[2])
            if signal is not None and verdict is not None:
                verdicts[(photo_id, signal)] = verdict

    buckets: dict[int, list[store.SignalFlag]] = {}
    for row in db.execute("SELECT photo_id, signal, value, algo FROM score"):
        photo_id = _require_int(row[0])
        signal = _opt_str(row[1])
        value = _opt_float(row[2])
        algo = _opt_str(row[3])
        if signal is None or value is None or signal not in signals.ALGO:
            continue
        if algo != signals.ALGO[signal]:
            continue
        tag = signals.tag_of(signal, value, cutoffs)
        if tag == "ok":
            continue
        buckets.setdefault(photo_id, []).append(
            store.SignalFlag(
                signal=signal,
                value=value,
                tag=tag,
                verdict=verdicts.get((photo_id, signal)),
            )
        )
    return {
        photo_id: tuple(sorted(flags, key=lambda flag: signals.SIGNALS.index(flag.signal)))
        for photo_id, flags in buckets.items()
    }


def _load_captions(db: sqlite3.Connection, tables: set[str]) -> dict[int, _Caption]:
    if "photo_caption" not in tables:
        return {}
    captions: dict[int, _Caption] = {}
    for row in db.execute(
        "SELECT photo_id, model_kind, summary, tags, scene, ocr_text FROM photo_caption"
    ):
        photo_id = _require_int(row[0])
        captions[photo_id] = _Caption(
            model_kind=_opt_str(row[1]) or "",
            summary=_opt_str(row[2]) or "",
            tags=store._parse_tags(row[3]),
            scene=_opt_str(row[4]) or "",
            ocr_text=_opt_str(row[5]) or "",
        )
    return captions


def _load_objects(db: sqlite3.Connection, tables: set[str]) -> dict[int, list[_Object]]:
    if "photo_object" not in tables:
        return {}
    objects: dict[int, list[_Object]] = {}
    for row in db.execute(
        "SELECT photo_id, label, label_zh, confidence FROM photo_object ORDER BY id"
    ):
        photo_id = _require_int(row[0])
        label = _opt_str(row[1]) or ""
        label_zh = _opt_str(row[2]) or ""
        confidence = _opt_float(row[3]) or 0.0
        objects.setdefault(photo_id, []).append(
            _Object(label=label, label_zh=label_zh, confidence=confidence)
        )
    return objects


def _load_faces(db: sqlite3.Connection, tables: set[str]) -> dict[int, list[int | None]]:
    if "face_detection" not in tables:
        return {}
    faces: dict[int, list[int | None]] = {}
    for row in db.execute("SELECT photo_id, cluster_id FROM face_detection ORDER BY id"):
        photo_id = _require_int(row[0])
        faces.setdefault(photo_id, []).append(_opt_int(row[1]))
    return faces


def _load_cluster_names(db: sqlite3.Connection, tables: set[str]) -> dict[int, str]:
    if "person_cluster" not in tables:
        return {}
    names: dict[int, str] = {}
    for row in db.execute("SELECT id, name FROM person_cluster"):
        cluster_id = _require_int(row[0])
        names[cluster_id] = _opt_str(row[1]) or ""
    return names


def _load_semantic_photos(db: sqlite3.Connection, tables: set[str]) -> set[int]:
    if "embedding" not in tables:
        return set()
    return {
        _require_int(row[0])
        for row in db.execute(
            "SELECT photo_id FROM embedding WHERE kind = ?", (semantic.SIGLIP2_KIND,)
        )
    }


def _load_semantic_video_frames(
    db: sqlite3.Connection, tables: set[str]
) -> dict[int, int]:
    if "video_frame_embedding" not in tables:
        return {}
    frames: dict[int, int] = {}
    for row in db.execute(
        "SELECT photo_id, COUNT(*) FROM video_frame_embedding"
        " WHERE kind = ? GROUP BY photo_id",
        (semantic.SIGLIP2_KIND,),
    ):
        frames[_require_int(row[0])] = _require_int(row[1])
    return frames


def _load_dataset(db_path: Path) -> _Dataset:
    try:
        with _readonly_connection(db_path) as db:
            tables = _table_names(db)
            photo_columns = _table_columns(db, "photo") if "photo" in tables else set()
            photos = _load_photos(db, tables, photo_columns)
            return _Dataset(
                photos=photos,
                marks=_load_marks(db, tables),
                decisions=_load_decisions(db, tables),
                viewed=_load_id_set(db, tables, "photo_view"),
                quarantined=_load_id_set(
                    db, tables, "quarantine_item", "restored_at IS NULL"
                ),
                places=_load_places(db, tables),
                trims=_load_trims(db, tables),
                signal_flags=_load_signal_flags(db, tables),
                captions=_load_captions(db, tables),
                objects=_load_objects(db, tables),
                faces=_load_faces(db, tables),
                cluster_names=_load_cluster_names(db, tables),
                semantic_photos=_load_semantic_photos(db, tables),
                semantic_video_frames=_load_semantic_video_frames(db, tables),
            )
    except sqlite3.Error as exc:
        raise BriefDatabaseError(f"无法读取数据库：{exc}") from exc


# ----------------------------------------------------------------- 通用派生规则


def _is_video(photo: _Photo) -> bool:
    return photo.media_kind == "video"


def _orientation(photo: _Photo) -> str:
    width, height = photo.width, photo.height
    if width is None or height is None or width <= 0 or height <= 0:
        return "unknown"
    if width > height:
        return "landscape"
    if height > width:
        return "portrait"
    return "square"


def _resolution_bucket(photo: _Photo) -> str:
    width, height = photo.width, photo.height
    if width is None or height is None or width <= 0 or height <= 0:
        return "unknown"
    long_edge = max(width, height)
    if long_edge >= 3840:
        return "4k_plus"
    if long_edge >= 1920:
        return "1080p_plus"
    if long_edge >= 1280:
        return "720p_plus"
    return "below_720p"


def _effective_trim(photo: _Photo, dataset: _Dataset) -> dict[str, int] | None:
    if not _is_video(photo) or photo.duration_ms is None:
        return None
    raw = dataset.trims.get(photo.id)
    if raw is None:
        return None
    start, end = raw
    if start is None or end is None:
        return None
    if 0 <= start < end <= photo.duration_ms:
        return {"start_ms": start, "end_ms": end}
    return None


def _net_duration_ms(photo: _Photo, dataset: _Dataset) -> int | None:
    if not _is_video(photo) or photo.duration_ms is None:
        return None
    trim = _effective_trim(photo, dataset)
    if trim is not None:
        return trim["end_ms"] - trim["start_ms"]
    return photo.duration_ms


def _parse_local(value: str | None) -> datetime | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is not None:
        parsed = parsed.replace(tzinfo=None)
    return parsed


def _ordered_photos(photos: Sequence[_Photo]) -> list[_Photo]:
    timed: list[tuple[datetime, _Photo]] = []
    undated: list[_Photo] = []
    for photo in photos:
        parsed = _parse_local(photo.taken_local)
        if parsed is None:
            undated.append(photo)
        else:
            timed.append((parsed, photo))
    timed.sort(key=lambda item: (item[0], item[1].id))
    undated.sort(key=lambda photo: photo.id)
    return [photo for _, photo in timed] + undated


def _selected_ids(dataset: _Dataset, scope: Scope) -> set[int]:
    selected: set[int] = set()
    for photo_id, photo in dataset.photos.items():
        quarantined = photo_id in dataset.quarantined
        if scope == "all":
            if quarantined or photo.missing_at is None:
                selected.add(photo_id)
            continue
        if quarantined or photo.missing_at is not None or _is_dropped(photo_id, dataset):
            continue
        selected.add(photo_id)
    return selected


def _is_dropped(photo_id: int, dataset: _Dataset) -> bool:
    locked = "lock" in dataset.marks.get(photo_id, ())
    return dataset.decisions.get(photo_id) == "drop" and not locked


def _ratio(indexed: int, total: int) -> float | None:
    if total <= 0:
        return None
    return round(indexed / total, 3)


# ------------------------------------------------------------------- 宏观聚合


@dataclass(frozen=True)
class _ScopeView:
    ids: set[int]
    all_rows: list[_Photo]
    photos: list[_Photo]
    videos: list[_Photo]


def _scope_view(dataset: _Dataset, scope: Scope) -> _ScopeView:
    ids = _selected_ids(dataset, scope)
    rows = [dataset.photos[photo_id] for photo_id in sorted(ids)]
    photos = [photo for photo in rows if not _is_video(photo)]
    videos = [photo for photo in rows if _is_video(photo)]
    return _ScopeView(ids=ids, all_rows=rows, photos=photos, videos=videos)


def _build_overview(dataset: _Dataset, view: _ScopeView) -> dict[str, object]:
    total = 0
    active = 0
    quarantined = 0
    dropped = 0
    kept_viewed = 0
    unviewed = 0
    usable = 0
    missing = 0
    starred = 0
    locked = 0

    for photo_id, photo in dataset.photos.items():
        is_quarantined = photo_id in dataset.quarantined
        if photo.missing_at is not None and not is_quarantined:
            missing += 1
            continue
        if is_quarantined:
            quarantined += 1
            continue
        marks = dataset.marks.get(photo_id, ())
        is_locked = "lock" in marks
        is_starred = "star" in marks
        if is_locked:
            locked += 1
        if is_starred:
            starred += 1
        if _is_dropped(photo_id, dataset):
            dropped += 1
        elif photo_id in dataset.viewed:
            kept_viewed += 1
        else:
            unviewed += 1

    active = dropped + kept_viewed + unviewed
    usable = kept_viewed + unviewed
    total = active + quarantined
    return {
        "scope_count": {
            "total": len(view.ids),
            "photos": len(view.photos),
            "videos": len(view.videos),
        },
        "library": {
            "total": total,
            "active": active,
            "quarantined": quarantined,
            "dropped": dropped,
            "kept_viewed": kept_viewed,
            "unviewed": unviewed,
            "usable": usable,
            "missing": missing,
            "starred": starred,
            "locked": locked,
        },
    }


def _cluster_photo_map(
    dataset: _Dataset, scope_photo_ids: set[int]
) -> dict[int, set[int]]:
    clusters: dict[int, set[int]] = {}
    for photo_id in scope_photo_ids:
        for cluster_id in dataset.faces.get(photo_id, ()):
            if cluster_id is None:
                continue
            clusters.setdefault(cluster_id, set()).add(photo_id)
    return clusters


def _build_index_coverage(dataset: _Dataset, view: _ScopeView) -> dict[str, object]:
    scope_ids = view.ids
    scope_photo_ids = {photo.id for photo in view.photos}
    scope_video_ids = {photo.id for photo in view.videos}

    places_indexed = sum(1 for photo_id in scope_ids if photo_id in dataset.places)
    semantic_photos_indexed = len(scope_photo_ids & dataset.semantic_photos)
    semantic_videos_indexed = sum(
        1 for photo_id in scope_video_ids if dataset.semantic_video_frames.get(photo_id, 0) > 0
    )
    semantic_frames = sum(
        dataset.semantic_video_frames.get(photo_id, 0) for photo_id in scope_video_ids
    )

    face_photo_ids = {
        photo_id for photo_id in scope_photo_ids if photo_id in dataset.faces
    }
    face_count = sum(len(dataset.faces.get(photo_id, ())) for photo_id in scope_photo_ids)
    clusters = _cluster_photo_map(dataset, scope_photo_ids)
    named_clusters = sum(
        1
        for cluster_id in clusters
        if dataset.cluster_names.get(cluster_id, "").strip()
    )
    unnamed_clusters = len(clusters) - named_clusters

    object_photo_ids = {
        photo_id for photo_id in scope_photo_ids if photo_id in dataset.objects
    }
    object_count = sum(len(dataset.objects.get(photo_id, ())) for photo_id in scope_photo_ids)

    caption_scope_ids = {
        photo_id for photo_id in scope_ids if photo_id in dataset.captions
    }
    caption_photo_ids = caption_scope_ids & scope_photo_ids
    caption_video_ids = caption_scope_ids & scope_video_ids
    models = sorted(
        {dataset.captions[photo_id].model_kind for photo_id in caption_scope_ids}
    )

    return {
        "places": {
            "total": len(scope_ids),
            "indexed": places_indexed,
            "ratio": _ratio(places_indexed, len(scope_ids)),
        },
        "semantic": {
            "kind": semantic.SIGLIP2_KIND,
            "photos": {
                "total": len(scope_photo_ids),
                "indexed": semantic_photos_indexed,
                "ratio": _ratio(semantic_photos_indexed, len(scope_photo_ids)),
            },
            "videos": {
                "total": len(scope_video_ids),
                "indexed": semantic_videos_indexed,
                "ratio": _ratio(semantic_videos_indexed, len(scope_video_ids)),
            },
            "video_frames": semantic_frames,
        },
        "persons": {
            "total": len(scope_photo_ids),
            "indexed": len(face_photo_ids),
            "ratio": _ratio(len(face_photo_ids), len(scope_photo_ids)),
            "faces": face_count,
            "clusters": len(clusters),
            "named_clusters": named_clusters,
            "unnamed_clusters": unnamed_clusters,
        },
        "objects": {
            "total": len(scope_photo_ids),
            "indexed": len(object_photo_ids),
            "ratio": _ratio(len(object_photo_ids), len(scope_photo_ids)),
            "objects": object_count,
        },
        "captions": {
            "total": len(scope_ids),
            "indexed": len(caption_scope_ids),
            "ratio": _ratio(len(caption_scope_ids), len(scope_ids)),
            "photos": {
                "total": len(scope_photo_ids),
                "indexed": len(caption_photo_ids),
                "ratio": _ratio(len(caption_photo_ids), len(scope_photo_ids)),
            },
            "videos": {
                "total": len(scope_video_ids),
                "indexed": len(caption_video_ids),
                "ratio": _ratio(len(caption_video_ids), len(scope_video_ids)),
            },
            "models": models,
        },
    }


def _build_technical(dataset: _Dataset, view: _ScopeView) -> dict[str, object]:
    orientation: dict[str, int] = {
        "landscape": 0,
        "portrait": 0,
        "square": 0,
        "unknown": 0,
    }
    resolution: dict[str, int] = {
        "4k_plus": 0,
        "1080p_plus": 0,
        "720p_plus": 0,
        "below_720p": 0,
        "unknown": 0,
    }
    fps: dict[str, int] = {
        "lt_24": 0,
        "24_30": 0,
        "30_60": 0,
        "gte_60": 0,
        "unknown": 0,
    }
    codec: dict[str, int] = {"unknown": 0}
    hdr: dict[str, int] = dict.fromkeys(_HDR_BUCKETS, 0)
    has_audio: dict[str, int] = {"with_audio": 0, "silent": 0, "unknown": 0}

    videos = 0
    total_ms = 0
    net_ms = 0
    trimmed_videos = 0
    unknown_duration = 0

    for photo in view.all_rows:
        orientation[_orientation(photo)] += 1
        resolution[_resolution_bucket(photo)] += 1
        if not _is_video(photo):
            continue
        videos += 1
        if photo.fps is None:
            fps["unknown"] += 1
        elif photo.fps < 24:
            fps["lt_24"] += 1
        elif photo.fps < 30:
            fps["24_30"] += 1
        elif photo.fps < 60:
            fps["30_60"] += 1
        else:
            fps["gte_60"] += 1

        if photo.video_codec is None:
            codec["unknown"] += 1
        else:
            codec_key = photo.video_codec.strip().lower()
            if not codec_key:
                codec["unknown"] += 1
            else:
                codec[codec_key] = codec.get(codec_key, 0) + 1

        hdr_key = _canonical_hdr(photo.hdr_format) or "unknown"
        hdr[hdr_key] += 1

        if photo.has_audio is True:
            has_audio["with_audio"] += 1
        elif photo.has_audio is False:
            has_audio["silent"] += 1
        else:
            has_audio["unknown"] += 1

        if photo.duration_ms is None:
            unknown_duration += 1
            continue
        total_ms += photo.duration_ms
        net = _net_duration_ms(photo, dataset)
        if net is None:
            net = photo.duration_ms
        net_ms += net
        if _effective_trim(photo, dataset) is not None:
            trimmed_videos += 1

    return {
        "counts": {
            "total": len(view.all_rows),
            "photos": len(view.photos),
            "videos": len(view.videos),
        },
        "orientation": orientation,
        "resolution": resolution,
        "fps": fps,
        "codec": codec,
        "hdr_format": hdr,
        "has_audio": has_audio,
        "duration": {
            "videos": videos,
            "total_ms": total_ms,
            "net_ms": net_ms,
            "trimmed_videos": trimmed_videos,
            "trim_saved_ms": total_ms - net_ms,
            "unknown_duration_videos": unknown_duration,
        },
    }


# ------------------------------------------------------------------- 代表素材


def _has_defect(photo: _Photo, dataset: _Dataset) -> bool:
    if _is_video(photo):
        return False
    return bool(dataset.signal_flags.get(photo.id, ()))


def _choose_representatives(
    photo_ids: Sequence[int], dataset: _Dataset, reps: int
) -> list[dict[str, object]]:
    if reps <= 0 or not photo_ids:
        return []
    pool = _ordered_photos([dataset.photos[photo_id] for photo_id in photo_ids])
    bucket_count = min(reps, len(pool))
    if bucket_count <= 0:
        return []
    n = len(pool)
    chosen: list[_Photo] = []
    for index in range(bucket_count):
        start = index * n // bucket_count
        end = (index + 1) * n // bucket_count
        bucket = pool[start:end]
        if not bucket:
            continue
        selected = min(bucket, key=lambda photo: _rep_key(photo, dataset))
        chosen.append(selected)
    return [_pointer(photo, dataset) for photo in chosen]


def _rep_key(photo: _Photo, dataset: _Dataset) -> tuple[int, int, int, int]:
    marks = dataset.marks.get(photo.id, ())
    locked = "lock" in marks
    starred = "star" in marks
    has_defect = _has_defect(photo, dataset)
    return (
        0 if locked else 1,
        0 if starred else 1,
        1 if has_defect else 0,
        photo.id,
    )


def _pointer(photo: _Photo, dataset: _Dataset) -> dict[str, object]:
    photo_id = photo.id
    trim = _effective_trim(photo, dataset)
    duration_ms = photo.duration_ms if _is_video(photo) else None
    return {
        "photo_id": photo_id,
        "path": photo.path,
        "media_kind": photo.media_kind,
        "taken_local": photo.taken_local,
        "width": photo.width,
        "height": photo.height,
        "orientation": _orientation(photo),
        "video_codec": photo.video_codec,
        "fps": photo.fps,
        "hdr_format": _canonical_hdr(photo.hdr_format),
        "has_audio": photo.has_audio,
        "duration_ms": duration_ms,
        "trim": trim,
        "net_duration_ms": _net_duration_ms(photo, dataset),
        "decision": dataset.decisions.get(photo_id),
        "marks": list(dataset.marks.get(photo_id, ())),
        "signals": [
            flag.as_payload() for flag in dataset.signal_flags.get(photo_id, ())
        ],
    }


# --------------------------------------------------------------------- 章节


@dataclass(frozen=True)
class _Chapter:
    chapter_id: str
    members: list[_Photo]


def _segment_chapters(rows: Sequence[_Photo], gap_hours: float) -> list[_Chapter]:
    ordered = _ordered_photos(rows)
    timed: list[tuple[datetime, _Photo]] = []
    undated: list[_Photo] = []
    for photo in ordered:
        parsed = _parse_local(photo.taken_local)
        if parsed is None:
            undated.append(photo)
        else:
            timed.append((parsed, photo))

    timed.sort(key=lambda item: (item[0], item[1].id))
    chapters: list[_Chapter] = []
    current: list[_Photo] = []
    previous: datetime | None = None
    limit_s = gap_hours * 3600.0
    for parsed, photo in timed:
        if (
            current
            and previous is not None
            and (parsed - previous).total_seconds() > limit_s
        ):
            chapters.append(
                _Chapter(
                    chapter_id=f"ch-{len(chapters) + 1:02d}",
                    members=current,
                )
            )
            current = []
        current.append(photo)
        previous = parsed
    if current:
        chapters.append(
            _Chapter(chapter_id=f"ch-{len(chapters) + 1:02d}", members=current)
        )
    if undated:
        chapters.append(
            _Chapter(
                chapter_id="undated",
                members=sorted(undated, key=lambda photo: photo.id),
            )
        )
    return chapters


def _place_counts(members: Sequence[_Photo], dataset: _Dataset) -> list[dict[str, object]]:
    tally: dict[str, dict[str, int]] = {}
    for photo in members:
        place_name = dataset.places.get(photo.id)
        if place_name is None:
            continue
        bucket = tally.setdefault(place_name, {"total": 0, "photos": 0, "videos": 0})
        bucket["total"] += 1
        if _is_video(photo):
            bucket["videos"] += 1
        else:
            bucket["photos"] += 1
    ordered = sorted(tally.items(), key=lambda item: (-item[1]["total"], item[0]))
    return [
        {
            "place_name": name,
            "total": counts["total"],
            "photos": counts["photos"],
            "videos": counts["videos"],
        }
        for name, counts in ordered
    ]


def _chapter_summary(chapter: _Chapter, dataset: _Dataset) -> dict[str, object]:
    timed = [photo for photo in chapter.members if _parse_local(photo.taken_local) is not None]
    start_local = timed[0].taken_local if timed else None
    end_local = timed[-1].taken_local if timed else None
    place_counts = _place_counts(chapter.members, dataset)
    primary = str(place_counts[0]["place_name"]) if place_counts else None
    secondary = [str(entry["place_name"]) for entry in place_counts[1:]]
    videos = sum(1 for photo in chapter.members if _is_video(photo))
    return {
        "chapter_id": chapter.chapter_id,
        "start_local": start_local,
        "end_local": end_local,
        "counts": {
            "total": len(chapter.members),
            "photos": len(chapter.members) - videos,
            "videos": videos,
        },
        "primary_place": primary,
        "secondary_places": secondary,
        "place_counts": place_counts,
    }


# --------------------------------------------------------------- 地点/人物/主题


def _build_places(
    dataset: _Dataset, view: _ScopeView, top_k: int, reps: int
) -> tuple[list[dict[str, object]], int]:
    by_place: dict[str, list[int]] = {}
    for photo in view.all_rows:
        place_name = dataset.places.get(photo.id)
        if place_name is not None:
            by_place.setdefault(place_name, []).append(photo.id)
    entries: list[tuple[str, list[int], int, int]] = []
    for place_name, photo_ids in by_place.items():
        members = [dataset.photos[photo_id] for photo_id in photo_ids]
        videos = sum(1 for photo in members if _is_video(photo))
        entries.append((place_name, photo_ids, len(members) - videos, videos))
    entries.sort(key=lambda entry: (-len(entry[1]), entry[0]))
    total = len(entries)
    payload: list[dict[str, object]] = []
    for place_name, photo_ids, photos_count, videos_count in entries[:top_k]:
        payload.append(
            {
                "place_name": place_name,
                "total": len(photo_ids),
                "photos": photos_count,
                "videos": videos_count,
                "representatives": _choose_representatives(photo_ids, dataset, reps),
            }
        )
    return payload, total


def _build_persons(
    dataset: _Dataset, view: _ScopeView, top_k: int, reps: int
) -> tuple[list[dict[str, object]], int]:
    scope_photo_ids = {photo.id for photo in view.photos}
    clusters = _cluster_photo_map(dataset, scope_photo_ids)
    entries: list[tuple[int, str, list[int]]] = []
    for cluster_id, photo_ids in clusters.items():
        name = dataset.cluster_names.get(cluster_id, "").strip()
        entries.append((cluster_id, name, sorted(photo_ids)))
    entries.sort(
        key=lambda item: (
            0 if item[1] else 1,
            -len(item[2]),
            item[1],
            item[0],
        )
    )
    total = len(entries)
    payload: list[dict[str, object]] = []
    for cluster_id, name, member_ids in entries[:top_k]:
        payload.append(
            {
                "cluster_id": cluster_id,
                "name": name,
                "total": len(member_ids),
                "representatives": _choose_representatives(member_ids, dataset, reps),
            }
        )
    return payload, total


def _theme_sets(
    dataset: _Dataset, view: _ScopeView
) -> tuple[dict[str, set[int]], dict[str, set[int]], dict[str, set[int]]]:
    total_photos: dict[str, set[int]] = {}
    caption_photos: dict[str, set[int]] = {}
    object_photos: dict[str, set[int]] = {}
    for photo in view.all_rows:
        photo_id = photo.id
        caption = dataset.captions.get(photo_id)
        if caption is not None:
            caption_labels: set[str] = set()
            for tag in caption.tags:
                normalized = tag.strip().lower()
                if normalized:
                    caption_labels.add(normalized)
            scene = caption.scene.strip().lower() if isinstance(caption.scene, str) else ""
            if scene:
                caption_labels.add(scene)
            for label in caption_labels:
                caption_photos.setdefault(label, set()).add(photo_id)
                total_photos.setdefault(label, set()).add(photo_id)
        object_labels: set[str] = set()
        for obj in dataset.objects.get(photo_id, ()):
            display = obj.label_zh.strip() or obj.label.strip()
            if display:
                normalized = display.lower()
                if normalized:
                    object_labels.add(normalized)
        for label in object_labels:
            object_photos.setdefault(label, set()).add(photo_id)
            total_photos.setdefault(label, set()).add(photo_id)
    return total_photos, caption_photos, object_photos


def _build_themes(
    dataset: _Dataset, view: _ScopeView, top_k: int, reps: int
) -> tuple[list[dict[str, object]], int]:
    total_photos, caption_photos, object_photos = _theme_sets(dataset, view)
    entries = [
        (
            theme,
            len(photo_ids),
            len(caption_photos.get(theme, set())),
            len(object_photos.get(theme, set())),
            sorted(photo_ids),
        )
        for theme, photo_ids in total_photos.items()
    ]
    entries.sort(key=lambda item: (-item[1], item[0]))
    total = len(entries)
    payload: list[dict[str, object]] = []
    for theme, count, caption_count, object_count, photo_ids in entries[:top_k]:
        payload.append(
            {
                "theme": theme,
                "total": count,
                "caption": caption_count,
                "object": object_count,
                "representatives": _choose_representatives(photo_ids, dataset, reps),
            }
        )
    return payload, total


# ------------------------------------------------------------------- 公共入口


def build_brief(
    db_path: Path,
    *,
    scope: Scope = "usable",
    chapter_gap_hours: float = _DEFAULT_GAP_HOURS,
    top_k: int = _DEFAULT_TOP_K,
    reps: int = _DEFAULT_REPS,
) -> dict[str, object]:
    """生成全局宏观图库画像（只读）。"""
    dataset = _load_dataset(db_path)
    view = _scope_view(dataset, scope)

    chapters = _segment_chapters(view.all_rows, chapter_gap_hours)
    chapter_payloads: list[dict[str, object]] = []
    for chapter in chapters:
        summary = _chapter_summary(chapter, dataset)
        summary["representatives"] = _choose_representatives(
            [photo.id for photo in chapter.members], dataset, reps
        )
        chapter_payloads.append(summary)

    places, places_total = _build_places(dataset, view, top_k, reps)
    persons, persons_total = _build_persons(dataset, view, top_k, reps)
    themes, themes_total = _build_themes(dataset, view, top_k, reps)

    return {
        "scope": scope,
        "chapter_gap_hours": float(chapter_gap_hours),
        "top_k": top_k,
        "reps": reps,
        "overview": _build_overview(dataset, view),
        "index_coverage": _build_index_coverage(dataset, view),
        "totals": {
            "chapters": len(chapter_payloads),
            "places": places_total,
            "persons": persons_total,
            "themes": themes_total,
        },
        "chapters": chapter_payloads,
        "places": places,
        "persons": persons,
        "technical": _build_technical(dataset, view),
        "themes": themes,
    }


def _clip_objects(objects: Sequence[_Object]) -> list[dict[str, object]]:
    grouped: dict[str, tuple[float, str]] = {}
    for obj in objects:
        label = obj.label
        if not label:
            continue
        zh = obj.label_zh.strip()
        existing = grouped.get(label)
        if existing is None:
            grouped[label] = (obj.confidence, zh)
            continue
        best_conf, best_zh = existing
        if obj.confidence > best_conf:
            grouped[label] = (obj.confidence, zh or best_zh)
        elif not best_zh and zh:
            grouped[label] = (best_conf, zh)
    ordered = sorted(grouped.items(), key=lambda item: (-item[1][0], item[0]))
    return [
        {"label": label, "label_zh": zh, "confidence": confidence}
        for label, (confidence, zh) in ordered
    ]


def _clip_persons(cluster_ids: Sequence[int | None], dataset: _Dataset) -> list[str]:
    names: set[str] = set()
    for cluster_id in cluster_ids:
        if cluster_id is None:
            continue
        name = dataset.cluster_names.get(cluster_id, "").strip()
        if name:
            names.add(name)
    return sorted(names)


def _clip_payload(photo: _Photo, dataset: _Dataset) -> dict[str, object]:
    payload = _pointer(photo, dataset)
    caption = dataset.captions.get(photo.id)
    payload["place_name"] = dataset.places.get(photo.id)
    payload["caption"] = (
        None
        if caption is None
        else {
            "summary": caption.summary,
            "tags": list(caption.tags),
            "scene": caption.scene,
            "ocr_text": caption.ocr_text,
        }
    )
    payload["objects"] = _clip_objects(dataset.objects.get(photo.id, ()))
    payload["persons"] = _clip_persons(dataset.faces.get(photo.id, ()), dataset)
    return payload


def build_chapter(
    db_path: Path,
    *,
    chapter_id: str,
    chapter_gap_hours: float = _DEFAULT_GAP_HOURS,
    scope: Scope = "usable",
    media: MediaFilter = "all",
    starred_only: bool = False,
    limit: int = _DEFAULT_LIMIT,
) -> dict[str, object]:
    """展开指定章节的可剪镜头清单（只读）。"""
    dataset = _load_dataset(db_path)
    view = _scope_view(dataset, scope)
    chapters = _segment_chapters(view.all_rows, chapter_gap_hours)
    target = next((chapter for chapter in chapters if chapter.chapter_id == chapter_id), None)
    if target is None:
        raise BriefNotFoundError(f"章节不存在：{chapter_id}")

    summary = _chapter_summary(target, dataset)
    filtered = list(target.members)
    if media != "all":
        filtered = [
            photo
            for photo in filtered
            if (photo.media_kind == "video") == (media == "video")
        ]
    if starred_only:
        filtered = [
            photo
            for photo in filtered
            if "star" in dataset.marks.get(photo.id, ())
        ]
    ordered = _ordered_photos(filtered)
    total = len(ordered)
    selected = ordered[:limit]
    clips = [_clip_payload(photo, dataset) for photo in selected]
    return {
        "chapter_id": target.chapter_id,
        "scope": scope,
        "chapter_gap_hours": float(chapter_gap_hours),
        "chapter": summary,
        "filters": {
            "media": media,
            "starred_only": bool(starred_only),
            "limit": limit,
        },
        "total": total,
        "returned": len(clips),
        "truncated": total > len(clips),
        "clips": clips,
    }
