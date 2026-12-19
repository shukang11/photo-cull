"""索引：把一个文件夹里的照片落进 SQLite，并记录哪些文件被跳过或被排除。

M1 的边界：

* 枚举、stat、内容哈希、跳过记账仍是索引的事；
* EXIF 事实由 ``imaging.read_facts`` 提供，索引只负责落库；
* 不分组、不打分、不碰阈值 —— 切簇在 ``group``（M1 的 L0），评分是 M2。

"不重复计算"的判据是 ``(size, mtime_ns, metadata_extracted)``：前两者没变
且元数据已经提取过，才复用已有行。少了第三维，M0 的旧库会被假复用成
"永远没有 EXIF" —— 旧行只能靠一次真读补上时间。

排除项（视频 / PNG / DNG / aae）只计数披露，不进索引、不影响退出码。
退出码只表达一件事：**有没有文件坏了**。这条规则住在 ``ScanReport`` 里，
CLI 不再自己判断（模块契约第二节，坏味道 1）。

苹果导出的伴生文件（同名 .MOV / .AAE、``IMG_E*`` 修饰版）绑定到同目录主图，
住 ``companion`` 表、不进 ``photo``：进了会污染总数、进度分母与时间窗分组。
伴生自己的增量判据是 ``(size, mtime_ns)``；主图离盘时级联软标它的伴生。
"""

from __future__ import annotations

import hashlib
import os
import sqlite3
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from stat import S_ISREG
from typing import Final

from cull import imaging, store, video
from cull.cluster import TakenAt

PHOTO_SUFFIXES: Final = frozenset({".jpg", ".jpeg", ".heic", ".heif"})
VIDEO_SUFFIXES: Final = video.VIDEO_SUFFIXES
_IGNORED_DIRS: Final = frozenset({"_cull_trash", ".cull"})

# 只披露、不处理的格式。类别名就是 JSON 与页面上的键，改名字要同步改契约。
EXCLUDED_SUFFIXES: Final[dict[str, str]] = {
    ".png": "png",
    ".dng": "raw",
    ".aae": "sidecars",
}
EXCLUDED_KINDS: Final = ("videos", "png", "raw", "sidecars")

OK: Final = 0
PARTIAL: Final = 1

# 主图宿主优先级：HEIC 是苹果原生容器，JPEG 只在没有 HEIC 时当宿主；
# 同级按路径字典序 —— 同一份导出在两台机器上必须选出同一个宿主。
_PHOTO_PRIORITY: Final[dict[str, int]] = {".heic": 0, ".heif": 0, ".jpg": 1, ".jpeg": 1}
_VIDEO_PRIORITY: Final[dict[str, int]] = {".mov": 0, ".mp4": 1, ".m4v": 2}
_EDITED_PREFIX: Final = "img_e"
_ORIGINAL_PREFIX: Final = "img_o"

_HASH_CHUNK = 1 << 20


@dataclass(frozen=True)
class SkipRecord:
    path: str
    reason: str
    detail: str | None

    def as_payload(self) -> dict[str, object]:
        return {"path": self.path, "reason": self.reason, "detail": self.detail}


@dataclass(frozen=True)
class _CompanionBinding:
    """一个待落库的伴生绑定：谁的、哪一种、挂在哪张主图下。"""

    path: Path
    kind: store.CompanionKind
    host: Path


@dataclass(frozen=True)
class IndexedPhoto:
    id: int
    path: str
    size: int
    mtime_ns: int
    content_hash: str
    width: int | None
    height: int | None
    device_key: str | None
    taken_local: str | None
    taken_offset: str | None
    taken_at_utc: str | None
    subsec: str | None
    subsec_known: bool
    media_kind: store.MediaKind = "photo"
    duration_ms: int | None = None
    video_codec: str | None = None
    fps: float | None = None
    hdr_format: str | None = None
    has_audio: bool | None = None

    def as_payload(self) -> dict[str, object]:
        return {
            "id": self.id,
            "path": self.path,
            "size": self.size,
            "mtime_ns": self.mtime_ns,
            "content_hash": self.content_hash,
            "width": self.width,
            "height": self.height,
            "device_key": self.device_key,
            "taken_local": self.taken_local,
            "taken_offset": self.taken_offset,
            "taken_at_utc": self.taken_at_utc,
            "subsec": self.subsec,
            "subsec_known": self.subsec_known,
            "media_kind": self.media_kind,
            "duration_ms": self.duration_ms,
            "video_codec": self.video_codec,
            "fps": self.fps,
            "hdr_format": self.hdr_format,
            "has_audio": self.has_audio,
        }


@dataclass(frozen=True)
class ScanStats:
    candidates: int
    hashed: int
    unchanged: int
    skipped: int

    def as_payload(self) -> dict[str, object]:
        return {
            "candidates": self.candidates,
            "hashed": self.hashed,
            "unchanged": self.unchanged,
            "skipped": self.skipped,
        }


@dataclass(frozen=True)
class Excluded:
    videos: int = 0
    png: int = 0
    raw: int = 0
    sidecars: int = 0

    def as_payload(self) -> dict[str, int]:
        return {
            "videos": self.videos,
            "png": self.png,
            "raw": self.raw,
            "sidecars": self.sidecars,
        }


@dataclass(frozen=True)
class ScanReport:
    folder: str
    db: str
    photos: tuple[IndexedPhoto, ...]
    skipped: tuple[SkipRecord, ...]
    stats: ScanStats
    excluded: Excluded
    missing: tuple[str, ...] = ()

    def as_payload(self) -> dict[str, object]:
        return {
            "folder": self.folder,
            "db": self.db,
            "photos": [photo.as_payload() for photo in self.photos],
            "skipped": [record.as_payload() for record in self.skipped],
            "stats": self.stats.as_payload(),
            "excluded": self.excluded.as_payload(),
            "missing": list(self.missing),
        }

    @property
    def exit_code(self) -> int:
        """有跳过 = 部分完成；排除项不算（§8.2 用例 2）。"""
        return PARTIAL if self.skipped else OK


@dataclass(frozen=True)
class _StoredPhoto:
    photo: IndexedPhoto
    metadata_extracted: bool
    missing_at: str | None


def scan_folder(
    folder: Path,
    db_path: Path,
    *,
    on_progress: Callable[[int, int], None] | None = None,
    video_backend: video.VideoBackend | None = None,
) -> ScanReport:
    """索引 ``folder``，返回本次到底做了多少工作。"""
    root = folder.resolve()
    if not root.is_dir():
        msg = f"不是文件夹：{root}"
        raise NotADirectoryError(msg)
    database = db_path.resolve()
    active_video_backend = (
        video.default_backend() if video_backend is None else video_backend
    )

    directory_skips: list[SkipRecord] = []

    def note_directory_error(exc: OSError, where: Path) -> None:
        detail = exc.strerror or "无法进入目录"
        directory_skips.append(SkipRecord(str(where), "unreadable", detail))

    candidates, counts, bindings = _collect(root, note_directory_error)
    excluded = Excluded(**counts)
    now = _now()
    photos: list[IndexedPhoto] = []
    # 目录级跳过先入账：它们是在枚举阶段发现的，比逐文件的跳过更早。
    skipped: list[SkipRecord] = sorted(directory_skips, key=lambda record: record.path)
    hashed = 0
    unchanged = 0
    total = len(candidates)
    done = 0

    def tick() -> None:
        nonlocal done
        done += 1
        if on_progress is not None:
            on_progress(done, total)

    with store.connect(database) as db:
        for record in directory_skips:
            _record_skip(db, record, now)

        for path in candidates:
            try:
                stat = path.stat()
            except OSError as exc:
                record = SkipRecord(str(path), "unreadable", exc.strerror)
                skipped.append(record)
                _record_skip(db, record, now)
                tick()
                continue

            if not S_ISREG(stat.st_mode):
                # 路径长得像照片但不是普通文件（目录、设备…）。
                record = SkipRecord(str(path), "unreadable", "不是普通文件")
                skipped.append(record)
                _record_skip(db, record, now)
                tick()
                continue

            known = _known_photo(db, path)
            is_video = path.suffix.lower() in VIDEO_SUFFIXES
            if (
                known is not None
                and known.photo.size == stat.st_size
                and known.photo.mtime_ns == stat.st_mtime_ns
                and known.metadata_extracted
                and not (
                    known.photo.media_kind == "video"
                    and known.photo.duration_ms is None
                    and active_video_backend.is_available()
                )
            ):
                if known.missing_at is not None:
                    db.execute("UPDATE photo SET missing_at = NULL WHERE id = ?", (known.photo.id,))
                    _sync_restored_on_rescan(db, known.photo.id, now)
                unchanged += 1
                photos.append(known.photo)
                tick()
                continue

            if is_video:
                try:
                    meta = video.probe_meta(path, backend=active_video_backend)
                    content_hash = _hash_file(path)
                except video.UnreadableVideoError as exc:
                    record = SkipRecord(str(path), exc.reason, None)
                    skipped.append(record)
                    _record_skip(db, record, now)
                    tick()
                    continue
                except OSError as exc:
                    record = SkipRecord(str(path), "unreadable", exc.strerror or str(exc))
                    skipped.append(record)
                    _record_skip(db, record, now)
                    tick()
                    continue

                taken = (
                    meta.taken
                    if (meta is not None and meta.taken is not None)
                    else _taken_from_mtime(stat.st_mtime_ns)
                )
                facts = imaging.ImageFacts(
                    width=None if meta is None else meta.width,
                    height=None if meta is None else meta.height,
                    device=None if meta is None else meta.device,
                    taken=taken,
                )
                media_kind: store.MediaKind = "video"
                duration_ms = None if meta is None else meta.duration_ms
                video_codec = None if meta is None else meta.codec
                fps = None if meta is None else meta.fps
                hdr_format = None if meta is None else meta.hdr_format
                has_audio = None if meta is None else meta.has_audio
            else:
                try:
                    facts = imaging.read_facts(path)
                    content_hash = _hash_file(path)
                except imaging.UnreadableImageError as exc:
                    record = SkipRecord(str(path), exc.reason, None)
                    skipped.append(record)
                    _record_skip(db, record, now)
                    tick()
                    continue
                except OSError as exc:
                    record = SkipRecord(str(path), "unreadable", exc.strerror or str(exc))
                    skipped.append(record)
                    _record_skip(db, record, now)
                    tick()
                    continue
                media_kind = "photo"
                duration_ms = None
                video_codec = None
                fps = None
                hdr_format = None
                has_audio = None

            hashed += 1
            indexed = _upsert_photo(
                db,
                path,
                stat.st_size,
                stat.st_mtime_ns,
                content_hash,
                facts,
                now,
                media_kind=media_kind,
                duration_ms=duration_ms,
                video_codec=video_codec,
                fps=fps,
                hdr_format=hdr_format,
                has_audio=has_audio,
            )
            if known is not None and known.missing_at is not None:
                _sync_restored_on_rescan(db, indexed.id, now)
            photos.append(indexed)
            tick()

        missing = _mark_missing(db, root, candidates, directory_skips, now)
        _backfill_video_tech(db, active_video_backend)
        for record in _sync_companions(
            db,
            root,
            bindings,
            tuple(Path(item.path) for item in directory_skips),
            now,
        ):
            skipped.append(record)
            _record_skip(db, record, now)
        _record_scan_run(
            db, root, now, photos, hashed, unchanged, len(skipped), excluded, len(missing)
        )

    return ScanReport(
        folder=str(root),
        db=str(database),
        photos=tuple(photos),
        skipped=tuple(skipped),
        stats=ScanStats(
            candidates=len(candidates),
            hashed=hashed,
            unchanged=unchanged,
            skipped=len(skipped),
        ),
        excluded=excluded,
        missing=missing,
    )


def _collect(
    root: Path, on_directory_error: Callable[[OSError, Path], None]
) -> tuple[list[Path], dict[str, int], list[_CompanionBinding]]:
    """枚举一遍：主图候选、伴生绑定、"只计数"的排除项三件事一次分清。"""
    counts: dict[str, int] = dict.fromkeys(EXCLUDED_KINDS, 0)
    directory_like: list[Path] = []
    by_parent: dict[Path, list[Path]] = {}
    for path, looks_like_directory in _iter_files(root, on_directory_error):
        if looks_like_directory:
            directory_like.append(path)
            continue
        by_parent.setdefault(path.parent, []).append(path)

    candidates: list[Path] = []
    bindings: list[_CompanionBinding] = []
    for parent in sorted(by_parent):
        files = sorted(by_parent[parent])
        mains, bound = _bind_directory(files)
        candidates.extend(mains)
        bindings.extend(bound)
        companions = {item.path for item in bound}
        for path in files:
            if path in companions:
                continue
            suffix = path.suffix.lower()
            if suffix in EXCLUDED_SUFFIXES:
                counts[EXCLUDED_SUFFIXES[suffix]] += 1
    candidates.extend(directory_like)
    return candidates, counts, bindings


def _iter_files(
    root: Path, on_directory_error: Callable[[OSError, Path], None]
) -> Iterator[tuple[Path, bool]]:
    """按目录逐个枚举文件（含排除项），顺便把"走不进去的目录"报给调用方。

    为什么不用 ``Path.rglob``：它遇到 ``PermissionError`` 会当作"这个目录不存在"，
    结果是漏扫一整个子树还报 exit=0。§8.2 用例 2 要的是"跳过并记录 + 退出码可
    区分"，所以改用 ``os.walk`` 并把 ``onerror`` 接出来（规格 §6 的 P0）。
    """

    def handle(exc: OSError) -> None:
        failed = exc.filename if isinstance(exc.filename, str) else str(root)
        on_directory_error(exc, Path(failed))

    for dirpath, dirnames, filenames in os.walk(root, onerror=handle):
        # 隔离目录（_cull_trash）与默认工作目录（.cull）属于工具产物，
        # 重扫绝不回流也不计入 excluded。
        dirnames[:] = sorted(name for name in dirnames if name not in _IGNORED_DIRS)
        # 名字叫 ``.jpg`` 的目录仍然是"长得像照片的东西"，交给 S_ISREG 判定
        # 去记 unreadable —— 这也是 Windows 上造"打不开"的测验手段。
        for name in dirnames:
            path = Path(dirpath) / name
            if path.suffix.lower() in PHOTO_SUFFIXES or path.suffix.lower() in VIDEO_SUFFIXES:
                yield path, True
        for name in sorted(filenames):
            yield Path(dirpath) / name, False


def _bind_directory(files: Sequence[Path]) -> tuple[list[Path], list[_CompanionBinding]]:
    """一个目录内按苹果导出命名归集：主图、独立视频与伴生绑定（规格 §4.2）。

    先绑定静态图与 Live Photo 伴生 ``.MOV``；剩余独立视频入主表，并同样按同目录
    命名绑定 ``IMG_E*`` 修饰版视频与 ``.AAE`` 侧车。
    """
    photos = [path for path in files if path.suffix.lower() in PHOTO_SUFFIXES]
    by_stem: dict[str, list[Path]] = {}
    for path in photos:
        by_stem.setdefault(path.stem.lower(), []).append(path)

    edited: dict[Path, Path] = {}
    for path in photos:
        rest = _edited_rest(path.stem)
        if rest is None:
            continue
        host = _pick_host(by_stem.get(f"img_{rest.lower()}", []))
        if host is not None:
            edited[path] = host

    # 宿主本身也是伴生（如 IMG_EE1234 → IMG_E1234）时不链式绑定：
    # 退回普通主图，宁可多一张能看的照片，也不让照片凭空消失（P2）。
    mains_set = {path for path in photos if path not in edited}
    edited = {path: host for path, host in edited.items() if host in mains_set}
    photo_mains = [path for path in photos if path not in edited]

    photo_mains_by_stem: dict[str, list[Path]] = {}
    for path in photo_mains:
        photo_mains_by_stem.setdefault(path.stem.lower(), []).append(path)

    bindings = [
        _CompanionBinding(path=path, kind="edited-render", host=host)
        for path, host in edited.items()
    ]

    live_bound: set[Path] = set()
    for path in files:
        if path.suffix.lower() == ".mov":
            stem_lower = path.stem.lower()
            host = _pick_host(photo_mains_by_stem.get(stem_lower, []))
            if host is None and stem_lower.endswith("_3") and len(stem_lower) > 2:
                # Apple Photos 原片导出目录中 Live Photo 伴生视频命名为 <UUID>_3.mov
                host = _pick_host(photo_mains_by_stem.get(stem_lower[:-2], []))
            if host is not None:
                bindings.append(_CompanionBinding(path, "live-photo", host))
                live_bound.add(path)

    # 剩余未绑定为主图 Live Photo 的视频文件作为独立视频候选，绑定其 IMG_E* 修饰版视频
    standalone_videos = [
        path
        for path in files
        if path.suffix.lower() in VIDEO_SUFFIXES and path not in live_bound
    ]
    video_by_stem: dict[str, list[Path]] = {}
    for path in standalone_videos:
        video_by_stem.setdefault(path.stem.lower(), []).append(path)

    video_edited: dict[Path, Path] = {}
    for path in standalone_videos:
        rest = _edited_rest(path.stem)
        if rest is None:
            continue
        host = _pick_video_host(video_by_stem.get(f"img_{rest.lower()}", []))
        if host is not None:
            video_edited[path] = host

    video_mains_set = {path for path in standalone_videos if path not in video_edited}
    video_edited = {
        path: host for path, host in video_edited.items() if host in video_mains_set
    }
    video_mains = [path for path in standalone_videos if path not in video_edited]
    for path, host in video_edited.items():
        bindings.append(_CompanionBinding(path=path, kind="edited-render", host=host))

    video_mains_by_stem: dict[str, list[Path]] = {}
    for path in video_mains:
        video_mains_by_stem.setdefault(path.stem.lower(), []).append(path)

    for path in files:
        if path.suffix.lower() == ".aae":
            candidate_stems = _aae_candidate_stems(path.stem)
            host = None
            for stem in candidate_stems:
                host = _pick_host(photo_mains_by_stem.get(stem, []))
                if host is not None:
                    break
            if host is None:
                for stem in candidate_stems:
                    host = _pick_video_host(video_mains_by_stem.get(stem, []))
                    if host is not None:
                        break
            if host is not None:
                bindings.append(_CompanionBinding(path, "edit-record", host))

    mains = sorted([*photo_mains, *video_mains])
    return mains, bindings


def _aae_candidate_stems(stem: str) -> list[str]:
    """按优先级列出 .AAE 侧车对应的宿主 stem（同名 > IMG_O* > Apple Photos *_5）。"""
    stem_lower = stem.lower()
    stems = [stem_lower]
    rest = _original_rest(stem)
    if rest is not None:
        stems.append(f"img_{rest.lower()}")
    if stem_lower.endswith("_5") and len(stem_lower) > 2:
        stems.append(stem_lower[:-2])
    return stems


def _edited_rest(stem: str) -> str | None:
    """``IMG_E1234`` → ``1234``；不是修饰版命名则 ``None``。"""
    head = stem[: len(_EDITED_PREFIX)]
    if len(stem) <= len(_EDITED_PREFIX) or head.lower() != _EDITED_PREFIX:
        return None
    return stem[len(_EDITED_PREFIX) :]


def _original_rest(stem: str) -> str | None:
    """``IMG_O1234`` → ``1234``（.AAE 侧车的另一种写法）。"""
    head = stem[: len(_ORIGINAL_PREFIX)]
    if len(stem) <= len(_ORIGINAL_PREFIX) or head.lower() != _ORIGINAL_PREFIX:
        return None
    return stem[len(_ORIGINAL_PREFIX) :]


def _pick_host(candidates: Sequence[Path]) -> Path | None:
    """宿主优先级：.heic/.heif > .jpg/.jpeg，同级按路径字典序。"""
    if not candidates:
        return None
    return min(candidates, key=lambda path: (_PHOTO_PRIORITY[path.suffix.lower()], str(path)))


def _pick_video_host(candidates: Sequence[Path]) -> Path | None:
    """独立视频宿主优先级：.mov > .mp4 > .m4v，同级按路径字典序。"""
    if not candidates:
        return None
    return min(candidates, key=lambda path: (_VIDEO_PRIORITY[path.suffix.lower()], str(path)))


def _sync_companions(
    db: sqlite3.Connection,
    root: Path,
    bindings: Sequence[_CompanionBinding],
    skipped_dirs: tuple[Path, ...],
    now: str,
) -> tuple[SkipRecord, ...]:
    """把绑定写进 ``companion``：各自按 (size, mtime_ns) 增量，盘外软标 missing_at。

    返回"挂不上主图"的跳过记录 —— 主图坏掉时伴生不能静默消失（P2）。
    """
    photos: dict[str, tuple[int, str | None]] = {
        str(row[1]): (int(row[0]), None if row[2] is None else str(row[2]))
        for row in db.execute("SELECT id, path, missing_at FROM photo")
    }
    existing: dict[str, tuple[int, str, int, int, str | None]] = {}
    for path, photo_id, kind, size, mtime_ns, missing_at in db.execute(
        "SELECT path, photo_id, kind, size, mtime_ns, missing_at FROM companion"
    ):
        existing[str(path)] = (
            int(photo_id),
            str(kind),
            int(size),
            int(mtime_ns),
            None if missing_at is None else str(missing_at),
        )

    seen: set[str] = set()
    skips: list[SkipRecord] = []
    for binding in bindings:
        raw = str(binding.path)
        host = photos.get(str(binding.host))
        if host is None:
            skips.append(SkipRecord(raw, "companion-unbound", "主图未入库"))
            continue
        try:
            stat = binding.path.stat()
        except OSError as exc:
            skips.append(SkipRecord(raw, "unreadable", exc.strerror or "读不到伴生文件"))
            continue
        seen.add(raw)
        host_id, host_missing = host
        current = (host_id, str(binding.kind), stat.st_size, stat.st_mtime_ns, host_missing)
        if existing.get(raw) == current:
            continue
        db.execute(
            "INSERT INTO companion (photo_id, kind, path, size, mtime_ns, bound_at, missing_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)"
            " ON CONFLICT(path) DO UPDATE SET"
            " photo_id = excluded.photo_id, kind = excluded.kind,"
            " size = excluded.size, mtime_ns = excluded.mtime_ns,"
            " missing_at = excluded.missing_at",
            (host_id, binding.kind, raw, stat.st_size, stat.st_mtime_ns, now, host_missing),
        )

    for raw, previous in existing.items():
        if raw in seen or previous[4] is not None:
            continue
        target = Path(raw)
        if not target.is_relative_to(root):
            continue
        if any(target.is_relative_to(skipped) for skipped in skipped_dirs):
            continue
        db.execute("UPDATE companion SET missing_at = ? WHERE path = ?", (now, raw))

    # 主图本轮才离盘、伴生行还活跃时补一刀（已绑定的不会走到这里）。
    db.execute(
        "UPDATE companion SET missing_at = ? WHERE missing_at IS NULL"
        " AND photo_id IN (SELECT id FROM photo WHERE missing_at IS NOT NULL)",
        (now,),
    )
    return tuple(skips)


def _known_photo(db: sqlite3.Connection, path: Path) -> _StoredPhoto | None:
    row = db.execute(
        "SELECT id, size, mtime_ns, content_hash, width, height, device_key, taken_local,"
        " taken_offset, taken_at_utc, subsec, subsec_known, metadata_extracted, missing_at,"
        " media_kind, duration_ms, video_codec, fps, hdr_format, has_audio"
        " FROM photo WHERE path = ?",
        (str(path),),
    ).fetchone()
    if row is None:
        return None
    kind: store.MediaKind = "video" if str(row[14]) == "video" else "photo"
    return _StoredPhoto(
        photo=IndexedPhoto(
            id=row[0],
            path=str(path),
            size=row[1],
            mtime_ns=row[2],
            content_hash=row[3],
            width=row[4],
            height=row[5],
            device_key=row[6],
            taken_local=row[7],
            taken_offset=row[8],
            taken_at_utc=row[9],
            subsec=row[10],
            subsec_known=bool(row[11]),
            media_kind=kind,
            duration_ms=row[15],
            video_codec=row[16],
            fps=None if row[17] is None else float(row[17]),
            hdr_format=None if row[18] is None else str(row[18]),
            has_audio=None if row[19] is None else bool(row[19]),
        ),
        metadata_extracted=bool(row[12]),
        missing_at=None if row[13] is None else str(row[13]),
    )


def _upsert_photo(
    db: sqlite3.Connection,
    path: Path,
    size: int,
    mtime_ns: int,
    content_hash: str,
    facts: imaging.ImageFacts,
    now: str,
    *,
    media_kind: store.MediaKind = "photo",
    duration_ms: int | None = None,
    video_codec: str | None = None,
    fps: float | None = None,
    hdr_format: str | None = None,
    has_audio: bool | None = None,
) -> IndexedPhoto:
    taken = facts.taken
    local, offset, utc, subsec, subsec_known = _taken_columns(taken)
    row = db.execute(
        """
        INSERT INTO photo (
            path, size, mtime_ns, content_hash, indexed_at,
            width, height, device_key,
            taken_local, taken_offset, taken_at_utc, subsec, subsec_known,
            metadata_extracted, missing_at, media_kind, duration_ms, video_codec,
            fps, hdr_format, has_audio
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, NULL, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(path) DO UPDATE SET
            size = excluded.size,
            mtime_ns = excluded.mtime_ns,
            content_hash = excluded.content_hash,
            indexed_at = excluded.indexed_at,
            width = excluded.width,
            height = excluded.height,
            device_key = excluded.device_key,
            taken_local = excluded.taken_local,
            taken_offset = excluded.taken_offset,
            taken_at_utc = excluded.taken_at_utc,
            subsec = excluded.subsec,
            subsec_known = excluded.subsec_known,
            metadata_extracted = 1,
            missing_at = NULL,
            media_kind = excluded.media_kind,
            duration_ms = excluded.duration_ms,
            video_codec = excluded.video_codec,
            fps = excluded.fps,
            hdr_format = excluded.hdr_format,
            has_audio = excluded.has_audio
        RETURNING id
        """,
        (
            str(path),
            size,
            mtime_ns,
            content_hash,
            now,
            facts.width,
            facts.height,
            facts.device,
            local,
            offset,
            utc,
            subsec,
            int(subsec_known),
            media_kind,
            duration_ms,
            video_codec,
            fps,
            hdr_format,
            None if has_audio is None else int(has_audio),
        ),
    ).fetchone()
    if row is None:
        msg = f"写入 photo 失败：{path}"
        raise RuntimeError(msg)
    return IndexedPhoto(
        id=row[0],
        path=str(path),
        size=size,
        mtime_ns=mtime_ns,
        content_hash=content_hash,
        width=facts.width,
        height=facts.height,
        device_key=facts.device,
        taken_local=local,
        taken_offset=offset,
        taken_at_utc=utc,
        subsec=subsec,
        subsec_known=subsec_known,
        media_kind=media_kind,
        duration_ms=duration_ms,
        video_codec=video_codec,
        fps=fps,
        hdr_format=hdr_format,
        has_audio=has_audio,
    )


def _backfill_video_tech(
    db: sqlite3.Connection, backend: video.VideoBackend
) -> None:
    """给旧库缺失底层视频元数据的活跃视频补探测，只填空缺列且静默降级。"""
    if not backend.is_available():
        return
    for item in store.active_videos_missing_tech(db):
        try:
            meta = backend.probe(Path(item.path))
        except (video.VideoUnavailableError, video.UnreadableVideoError, OSError):
            continue
        store.fill_missing_video_tech(
            db,
            item.photo_id,
            fps=meta.fps,
            hdr_format=meta.hdr_format,
            has_audio=meta.has_audio,
        )


def _taken_from_mtime(mtime_ns: int) -> TakenAt:
    """无视频扩展或视频容器缺失拍摄时间时，回退到文件 mtime（本地墙钟，偏移未知）。"""
    return TakenAt(local=datetime.fromtimestamp(mtime_ns / 1e9).replace(microsecond=0))


def _taken_columns(
    taken: TakenAt | None,
) -> tuple[str | None, str | None, str | None, str | None, bool]:
    if taken is None:
        return None, None, None, None, False
    utc = taken.utc
    return (
        taken.local.isoformat(),
        taken.offset,
        None if utc is None else utc.isoformat(),
        taken.subsec,
        taken.subsec_known,
    )


def _sync_restored_on_rescan(db: sqlite3.Connection, photo_id: int, now: str) -> None:
    """工具外手动放回原位的照片重扫时，同步关闭其活跃隔离记录。"""
    db.execute(
        "UPDATE quarantine_item SET restored_at = ?, restore_reason = 'rescan-found'"
        " WHERE photo_id = ? AND restored_at IS NULL",
        (now, photo_id),
    )


def _record_skip(db: sqlite3.Connection, record: SkipRecord, now: str) -> None:
    db.execute(
        """
        INSERT INTO scan_skip (path, reason, detail, first_seen_at, last_seen_at, times_seen)
        VALUES (?, ?, ?, ?, ?, 1)
        ON CONFLICT(path) DO UPDATE SET
            reason = excluded.reason,
            detail = excluded.detail,
            last_seen_at = excluded.last_seen_at,
            times_seen = times_seen + 1
        """,
        (record.path, record.reason, record.detail, now, now),
    )


def _mark_missing(
    db: sqlite3.Connection,
    root: Path,
    candidates: list[Path],
    directory_skips: list[SkipRecord],
    now: str,
) -> tuple[str, ...]:
    """把本次扫描根下、非不可读子目录内、但盘上已消失的在库照片标为 missing_at。"""
    candidate_paths = {str(path) for path in candidates}
    skipped_dirs = tuple(Path(record.path) for record in directory_skips)
    rows = db.execute("SELECT id, path FROM photo WHERE missing_at IS NULL").fetchall()
    missing: list[str] = []
    missing_ids: list[tuple[str, int]] = []
    for photo_id, raw_path in rows:
        target = Path(str(raw_path))
        if not target.is_relative_to(root):
            continue
        if any(target.is_relative_to(skipped_dir) for skipped_dir in skipped_dirs):
            continue
        if str(raw_path) in candidate_paths:
            continue
        missing.append(str(raw_path))
        missing_ids.append((now, int(photo_id)))
    if missing_ids:
        db.executemany("UPDATE photo SET missing_at = ? WHERE id = ?", missing_ids)
    return tuple(sorted(missing))


def _record_scan_run(
    db: sqlite3.Connection,
    root: Path,
    now: str,
    photos: list[IndexedPhoto],
    hashed: int,
    unchanged: int,
    skipped: int,
    excluded: Excluded,
    missing: int,
) -> None:
    db.execute(
        """
        INSERT INTO scan_run (
            folder, scanned_at, photos, hashed, unchanged, skipped,
            videos, png, raw, sidecars, missing
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            str(root),
            now,
            len(photos),
            hashed,
            unchanged,
            skipped,
            excluded.videos,
            excluded.png,
            excluded.raw,
            excluded.sidecars,
            missing,
        ),
    )


def _hash_file(path: Path) -> str:
    """整份内容的 sha256。坏不坏的判定不在这里 —— 归 ``imaging``。"""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(_HASH_CHUNK):
            digest.update(chunk)
    return digest.hexdigest()


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")
