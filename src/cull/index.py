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
"""

from __future__ import annotations

import hashlib
import os
import sqlite3
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from stat import S_ISREG
from typing import Final

from cull import imaging, store
from cull.cluster import TakenAt

PHOTO_SUFFIXES: Final = frozenset({".jpg", ".jpeg", ".heic", ".heif"})
_IGNORED_DIRS: Final = frozenset({"_cull_trash", ".cull"})

# 只披露、不处理的格式。类别名就是 JSON 与页面上的键，改名字要同步改契约。
EXCLUDED_SUFFIXES: Final[dict[str, str]] = {
    ".mov": "videos",
    ".mp4": "videos",
    ".m4v": "videos",
    ".png": "png",
    ".dng": "raw",
    ".aae": "sidecars",
}
EXCLUDED_KINDS: Final = ("videos", "png", "raw", "sidecars")

OK: Final = 0
PARTIAL: Final = 1

_HASH_CHUNK = 1 << 20


@dataclass(frozen=True)
class SkipRecord:
    path: str
    reason: str
    detail: str | None

    def as_payload(self) -> dict[str, object]:
        return {"path": self.path, "reason": self.reason, "detail": self.detail}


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


def scan_folder(folder: Path, db_path: Path) -> ScanReport:
    """索引 ``folder``，返回本次到底做了多少工作。"""
    root = folder.resolve()
    if not root.is_dir():
        msg = f"不是文件夹：{root}"
        raise NotADirectoryError(msg)
    database = db_path.resolve()

    directory_skips: list[SkipRecord] = []

    def note_directory_error(exc: OSError, where: Path) -> None:
        detail = exc.strerror or "无法进入目录"
        directory_skips.append(SkipRecord(str(where), "unreadable", detail))

    candidates, excluded = _collect(root, note_directory_error)
    now = _now()
    photos: list[IndexedPhoto] = []
    # 目录级跳过先入账：它们是在枚举阶段发现的，比逐文件的跳过更早。
    skipped: list[SkipRecord] = sorted(directory_skips, key=lambda record: record.path)
    hashed = 0
    unchanged = 0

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
                continue

            if not S_ISREG(stat.st_mode):
                # 路径长得像照片但不是普通文件（目录、设备…）。
                record = SkipRecord(str(path), "unreadable", "不是普通文件")
                skipped.append(record)
                _record_skip(db, record, now)
                continue

            known = _known_photo(db, path)
            if (
                known is not None
                and known.photo.size == stat.st_size
                and known.photo.mtime_ns == stat.st_mtime_ns
                and known.metadata_extracted
            ):
                if known.missing_at is not None:
                    db.execute("UPDATE photo SET missing_at = NULL WHERE id = ?", (known.photo.id,))
                    _sync_restored_on_rescan(db, known.photo.id, now)
                unchanged += 1
                photos.append(known.photo)
                continue

            try:
                facts = imaging.read_facts(path)
                content_hash = _hash_file(path)
            except imaging.UnreadableImageError as exc:
                record = SkipRecord(str(path), exc.reason, None)
                skipped.append(record)
                _record_skip(db, record, now)
                continue
            except OSError as exc:
                record = SkipRecord(str(path), "unreadable", exc.strerror or str(exc))
                skipped.append(record)
                _record_skip(db, record, now)
                continue

            hashed += 1
            indexed = _upsert_photo(
                db, path, stat.st_size, stat.st_mtime_ns, content_hash, facts, now
            )
            if known is not None and known.missing_at is not None:
                _sync_restored_on_rescan(db, indexed.id, now)
            photos.append(indexed)

        missing = _mark_missing(db, root, candidates, directory_skips, now)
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
) -> tuple[list[Path], Excluded]:
    """枚举一遍，把候选照片与"只计数"的排除项分开。"""
    candidates: list[Path] = []
    counts: dict[str, int] = dict.fromkeys(EXCLUDED_KINDS, 0)
    for path in _iter_files(root, on_directory_error):
        suffix = path.suffix.lower()
        if suffix in PHOTO_SUFFIXES:
            candidates.append(path)
        elif suffix in EXCLUDED_SUFFIXES:
            counts[EXCLUDED_SUFFIXES[suffix]] += 1
    return candidates, Excluded(**counts)


def _iter_files(
    root: Path, on_directory_error: Callable[[OSError, Path], None]
) -> Iterator[Path]:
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
            if path.suffix.lower() in PHOTO_SUFFIXES:
                yield path
        for name in sorted(filenames):
            yield Path(dirpath) / name


def _known_photo(db: sqlite3.Connection, path: Path) -> _StoredPhoto | None:
    row = db.execute(
        "SELECT id, size, mtime_ns, content_hash, width, height, device_key, taken_local,"
        " taken_offset, taken_at_utc, subsec, subsec_known, metadata_extracted, missing_at"
        " FROM photo WHERE path = ?",
        (str(path),),
    ).fetchone()
    if row is None:
        return None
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
) -> IndexedPhoto:
    taken = facts.taken
    local, offset, utc, subsec, subsec_known = _taken_columns(taken)
    row = db.execute(
        """
        INSERT INTO photo (
            path, size, mtime_ns, content_hash, indexed_at,
            width, height, device_key,
            taken_local, taken_offset, taken_at_utc, subsec, subsec_known,
            metadata_extracted, missing_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, NULL)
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
            missing_at = NULL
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
    )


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
