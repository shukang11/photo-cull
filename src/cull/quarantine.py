"""第二阶段安全隔离：只做同盘移动与原路放回，绝不物理删除或静默覆盖。"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Final, Literal, cast

from cull import store, video

TRASH_DIR_NAME: Final = "_cull_trash"
TRIM_STAGING_DIR_NAME: Final = "trim_staging"
MANIFEST_NAME: Final = "manifest.json"
OK: Final = 0
PARTIAL: Final = 1

FailureReason = Literal[
    "source-missing",
    "quarantine-missing",
    "companion-missing",
    "destination-exists",
    "cross-device",
    "no-scan-root",
    "io-error",
    "trim-failed",
    "video-unavailable",
]


class UnknownBatchError(LookupError):
    """库里没有这个隔离批次。"""


class UnknownItemError(LookupError):
    """库里没有这张照片对应的活跃隔离记录。"""


class InvalidTargetError(ValueError):
    """隔离目标或恢复参数不合法。"""


@dataclass(frozen=True)
class PurgeCompanion:
    """随主图一起移入隔离区的伴生文件（live-photo / edit-record / edited-render）。"""

    companion_id: int
    kind: store.CompanionKind
    original_path: str
    target_path: str
    rel_path: str

    def as_payload(self) -> dict[str, object]:
        return {
            "companion_id": self.companion_id,
            "kind": self.kind,
            "original_path": self.original_path,
            "target_path": self.target_path,
            "rel_path": self.rel_path,
        }


@dataclass(frozen=True)
class PurgeCandidate:
    photo_id: int
    decision_id: int
    original_path: str
    target_path: str
    trash_root: str
    rel_path: str
    content_hash: str
    starred: bool
    companions: tuple[PurgeCompanion, ...] = ()

    def as_payload(self) -> dict[str, object]:
        return {
            "photo_id": self.photo_id,
            "decision_id": self.decision_id,
            "original_path": self.original_path,
            "target_path": self.target_path,
            "content_hash": self.content_hash,
            "starred": self.starred,
            "companions": [item.as_payload() for item in self.companions],
        }


@dataclass(frozen=True)
class PurgeFailure:
    photo_id: int
    path: str
    reason: FailureReason
    detail: str | None = None

    def as_payload(self) -> dict[str, object]:
        return {
            "photo_id": self.photo_id,
            "path": self.path,
            "reason": self.reason,
            "detail": self.detail,
        }


@dataclass(frozen=True)
class TrimCandidate:
    photo_id: int
    original_path: str
    derived_path: str
    trash_path: str
    trash_root: str
    rel_path: str
    start_ms: int
    end_ms: int
    duration_ms: int
    size: int
    estimated_saved_bytes: int
    content_hash: str
    starred: bool
    locked: bool
    companions: tuple[PurgeCompanion, ...] = ()

    def as_payload(self) -> dict[str, object]:
        return {
            "photo_id": self.photo_id,
            "original_path": self.original_path,
            "derived_path": self.derived_path,
            "trash_path": self.trash_path,
            "start_ms": self.start_ms,
            "end_ms": self.end_ms,
            "duration_ms": self.duration_ms,
            "size": self.size,
            "estimated_saved_bytes": self.estimated_saved_bytes,
            "content_hash": self.content_hash,
            "starred": self.starred,
            "locked": self.locked,
            "companions": [item.as_payload() for item in self.companions],
        }


@dataclass(frozen=True)
class TrimAppliedItem:
    photo_id: int
    derived_photo_id: int
    original_path: str
    derived_path: str
    quarantine_path: str
    trash_root: str
    rel_path: str
    content_hash: str
    start_ms: int
    end_ms: int
    actual_start_ms: int
    actual_end_ms: int
    duration_ms: int
    size_bytes: int
    reused_frames: int
    companions: tuple[PurgeCompanion, ...] = ()

    def as_payload(self) -> dict[str, object]:
        return {
            "photo_id": self.photo_id,
            "derived_photo_id": self.derived_photo_id,
            "original_path": self.original_path,
            "derived_path": self.derived_path,
            "quarantine_path": self.quarantine_path,
            "start_ms": self.start_ms,
            "end_ms": self.end_ms,
            "actual_start_ms": self.actual_start_ms,
            "actual_end_ms": self.actual_end_ms,
            "duration_ms": self.duration_ms,
            "size_bytes": self.size_bytes,
            "reused_frames": self.reused_frames,
            "companions": [item.as_payload() for item in self.companions],
        }


@dataclass(frozen=True)
class PurgePreview:
    candidates: tuple[PurgeCandidate, ...]
    skipped: tuple[PurgeFailure, ...]
    excluded_locked: int
    trash_roots: tuple[str, ...]
    trim_candidates: tuple[TrimCandidate, ...] = ()
    trim_skipped: tuple[PurgeFailure, ...] = ()
    estimated_trim_saved_bytes: int = 0

    def as_payload(self) -> dict[str, object]:
        return {
            "count": len(self.candidates),
            "candidates": [item.as_payload() for item in self.candidates],
            "skipped": [item.as_payload() for item in self.skipped],
            "excluded_locked": self.excluded_locked,
            "trash_roots": list(self.trash_roots),
            "trim_candidates": [item.as_payload() for item in self.trim_candidates],
            "trim_skipped": [item.as_payload() for item in self.trim_skipped],
            "estimated_trim_saved_bytes": self.estimated_trim_saved_bytes,
        }


@dataclass(frozen=True)
class PurgeReport:
    batch_id: int | None
    applied: bool
    moved: int
    skipped: tuple[PurgeFailure, ...]
    excluded_locked: int
    trash_roots: tuple[str, ...]
    manifests: tuple[str, ...]
    items: tuple[PurgeCandidate, ...]
    trim_candidates: tuple[TrimCandidate, ...] = ()
    trim_applied: tuple[TrimAppliedItem, ...] = ()
    trim_skipped: tuple[PurgeFailure, ...] = ()
    estimated_trim_saved_bytes: int = 0

    @property
    def exit_code(self) -> int:
        return PARTIAL if (self.skipped or self.trim_skipped) else OK

    def as_payload(self) -> dict[str, object]:
        return {
            "batch_id": self.batch_id,
            "applied": self.applied,
            "moved": self.moved,
            "skipped": [item.as_payload() for item in self.skipped],
            "excluded_locked": self.excluded_locked,
            "trash_roots": list(self.trash_roots),
            "manifests": list(self.manifests),
            "items": [item.as_payload() for item in self.items],
            "trim_candidates": [item.as_payload() for item in self.trim_candidates],
            "trim_applied": [item.as_payload() for item in self.trim_applied],
            "trim_skipped": [item.as_payload() for item in self.trim_skipped],
            "estimated_trim_saved_bytes": self.estimated_trim_saved_bytes,
        }


@dataclass(frozen=True)
class QuarantineBatchItem:
    id: int
    photo_id: int
    original_path: str
    quarantine_path: str
    moved_at: str
    restored_at: str | None
    companion_count: int = 0

    def as_payload(self) -> dict[str, object]:
        return {
            "id": self.id,
            "photo_id": self.photo_id,
            "original_path": self.original_path,
            "quarantine_path": self.quarantine_path,
            "moved_at": self.moved_at,
            "restored_at": self.restored_at,
            "companion_count": self.companion_count,
        }


@dataclass(frozen=True)
class QuarantineBatchSummary:
    id: int
    created_at: str
    dir_name: str
    trash_root: str | None
    moved: int
    skipped: int
    active_count: int
    items: tuple[QuarantineBatchItem, ...]

    def as_payload(self) -> dict[str, object]:
        return {
            "id": self.id,
            "created_at": self.created_at,
            "dir_name": self.dir_name,
            "trash_root": self.trash_root,
            "moved": self.moved,
            "skipped": self.skipped,
            "active_count": self.active_count,
            "items": [item.as_payload() for item in self.items],
        }


@dataclass(frozen=True)
class RestoreReport:
    restored: int
    skipped: tuple[PurgeFailure, ...]
    restored_photo_ids: tuple[int, ...]

    @property
    def exit_code(self) -> int:
        return PARTIAL if self.skipped else OK

    def as_payload(self) -> dict[str, object]:
        return {
            "restored": self.restored,
            "skipped": [item.as_payload() for item in self.skipped],
            "restored_photo_ids": list(self.restored_photo_ids),
        }


@dataclass(frozen=True)
class _RawCandidate:
    photo_id: int
    decision_id: int
    path: Path
    content_hash: str
    starred: bool


@dataclass(frozen=True)
class _ActiveCompanion:
    quarantine_companion_id: int
    companion_id: int
    original_path: Path
    quarantine_path: Path


@dataclass(frozen=True)
class _ActiveItem:
    item_id: int
    photo_id: int
    decision_id: int | None
    original_path: Path
    quarantine_path: Path
    companions: tuple[_ActiveCompanion, ...] = ()


def preview_purge(
    db_path: Path,
    *,
    trash_dir: Path | None = None,
    video_backend: video.VideoBackend | None = None,
) -> PurgePreview:
    """只读预演：返回当前可安全移出的照片、跳过项与目标隔离目录，不碰磁盘。"""
    del video_backend
    resolved_override = _resolve_trash_override(trash_dir)
    with store.connect(db_path.resolve()) as db:
        next_row = db.execute("SELECT COALESCE(MAX(id), 0) + 1 FROM quarantine_batch").fetchone()
        next_id = int(next_row[0]) if next_row is not None else 1
        dir_name = _batch_dir_name(_utc_now(), next_id)
        candidates, skipped, excluded_locked = _plan_purge(
            db, dir_name=dir_name, trash_override=resolved_override
        )
        trim_candidates, trim_skipped = _plan_trims(
            db, dir_name=dir_name, trash_override=resolved_override
        )
    roots = tuple(
        sorted(
            {item.trash_root for item in candidates}
            | {item.trash_root for item in trim_candidates}
        )
    )
    estimated = sum(item.estimated_saved_bytes for item in trim_candidates)
    return PurgePreview(
        candidates=candidates,
        skipped=skipped,
        excluded_locked=excluded_locked,
        trash_roots=roots,
        trim_candidates=trim_candidates,
        trim_skipped=trim_skipped,
        estimated_trim_saved_bytes=estimated,
    )


def purge(
    db_path: Path,
    *,
    trash_dir: Path | None = None,
    apply: bool = False,
    video_backend: video.VideoBackend | None = None,
) -> PurgeReport:
    """将已标「不要」且未锁定的照片移入隔离目录；默认只预览（``apply=False``）。"""
    if not apply:
        preview = preview_purge(db_path, trash_dir=trash_dir, video_backend=video_backend)
        return PurgeReport(
            batch_id=None,
            applied=False,
            moved=0,
            skipped=preview.skipped,
            excluded_locked=preview.excluded_locked,
            trash_roots=preview.trash_roots,
            manifests=(),
            items=preview.candidates,
            trim_candidates=preview.trim_candidates,
            trim_applied=(),
            trim_skipped=preview.trim_skipped,
            estimated_trim_saved_bytes=preview.estimated_trim_saved_bytes,
        )

    resolved_db = db_path.resolve()
    staging_root = resolved_db.parent / TRIM_STAGING_DIR_NAME
    active_backend: video.VideoBackend = (
        video.default_backend() if video_backend is None else video_backend
    )
    resolved_override = _resolve_trash_override(trash_dir)
    now_dt = _utc_now()
    now_iso = now_dt.isoformat(timespec="seconds")
    with store.connect(resolved_db) as db:
        db.execute("BEGIN IMMEDIATE")
        preview_candidates, pre_skipped, excluded_locked = _plan_purge(
            db, dir_name="pending", trash_override=resolved_override
        )
        preview_trims, pre_trim_skipped = _plan_trims(
            db, dir_name="pending", trash_override=resolved_override
        )
        if not preview_candidates and not preview_trims:
            db.rollback()
            return PurgeReport(
                batch_id=None,
                applied=True,
                moved=0,
                skipped=pre_skipped,
                excluded_locked=excluded_locked,
                trash_roots=(),
                manifests=(),
                items=(),
                trim_candidates=(),
                trim_applied=(),
                trim_skipped=pre_trim_skipped,
                estimated_trim_saved_bytes=0,
            )

        batch_row = db.execute(
            "INSERT INTO quarantine_batch"
            " (created_at, dir_name, trash_root, moved, skipped)"
            " VALUES (?, ?, ?, 0, 0) RETURNING id",
            (now_iso, f"pending-{now_dt.timestamp()}", str(resolved_override or "")),
        ).fetchone()
        if batch_row is None:
            raise RuntimeError("写入 quarantine_batch 失败")
        batch_id = int(batch_row[0])
        dir_name = _batch_dir_name(now_dt, batch_id)
        planned, pre_skipped, excluded_locked = _plan_purge(
            db, dir_name=dir_name, trash_override=resolved_override
        )
        planned_trims, pre_trim_skipped = _plan_trims(
            db, dir_name=dir_name, trash_override=resolved_override
        )

        moved_items: list[PurgeCandidate] = []
        skipped: list[PurgeFailure] = list(pre_skipped)
        for item in planned:
            failure = _move_bundle(
                item.photo_id,
                [(Path(item.original_path), Path(item.target_path))]
                + [
                    (Path(companion.original_path), Path(companion.target_path))
                    for companion in item.companions
                ],
            )
            if failure is not None:
                skipped.append(failure)
                continue
            row = db.execute(
                "INSERT INTO quarantine_item"
                " (batch_id, photo_id, decision_id, original_path, quarantine_path,"
                " content_hash, moved_at, action)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, 'drop') RETURNING id",
                (
                    batch_id,
                    item.photo_id,
                    item.decision_id,
                    item.original_path,
                    item.target_path,
                    item.content_hash,
                    now_iso,
                ),
            ).fetchone()
            if row is None:
                raise RuntimeError("写入 quarantine_item 失败")
            item_id = int(row[0])
            for companion in item.companions:
                db.execute(
                    "INSERT INTO quarantine_companion"
                    " (item_id, batch_id, companion_id, kind, original_path,"
                    " quarantine_path, moved_at)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (
                        item_id,
                        batch_id,
                        companion.companion_id,
                        companion.kind,
                        companion.original_path,
                        companion.target_path,
                        now_iso,
                    ),
                )
                db.execute(
                    "UPDATE companion SET missing_at = ? WHERE id = ?",
                    (now_iso, companion.companion_id),
                )
            db.execute("UPDATE photo SET missing_at = ? WHERE id = ?", (now_iso, item.photo_id))
            moved_items.append(item)

        trim_applied: list[TrimAppliedItem] = []
        trim_skipped: list[PurgeFailure] = list(pre_trim_skipped)
        for trim_item in planned_trims:
            applied, failure = _apply_one_trim(
                db,
                trim_item,
                batch_id=batch_id,
                now_iso=now_iso,
                backend=active_backend,
                staging_root=staging_root,
            )
            if failure is not None:
                trim_skipped.append(failure)
                continue
            assert applied is not None
            trim_applied.append(applied)

        if not moved_items and not trim_applied:
            db.rollback()
            return PurgeReport(
                batch_id=None,
                applied=True,
                moved=0,
                skipped=tuple(skipped),
                excluded_locked=excluded_locked,
                trash_roots=(),
                manifests=(),
                items=(),
                trim_candidates=tuple(planned_trims),
                trim_applied=(),
                trim_skipped=tuple(trim_skipped),
                estimated_trim_saved_bytes=sum(
                    item.estimated_saved_bytes for item in planned_trims
                ),
            )

        total_moved = len(moved_items) + len(trim_applied)
        roots = tuple(
            sorted(
                {item.trash_root for item in moved_items}
                | {item.trash_root for item in trim_applied}
            )
        )
        stored_root = str(resolved_override) if resolved_override else (
            roots[0] if len(roots) == 1 else None
        )
        db.execute(
            "UPDATE quarantine_batch"
            " SET dir_name = ?, trash_root = ?, moved = ?, skipped = ? WHERE id = ?",
            (
                dir_name,
                stored_root,
                total_moved,
                len(skipped) + len(trim_skipped),
                batch_id,
            ),
        )

    manifests = _write_manifests(batch_id, now_iso, dir_name, moved_items, trim_applied)
    return PurgeReport(
        batch_id=batch_id,
        applied=True,
        moved=total_moved,
        skipped=tuple(skipped),
        excluded_locked=excluded_locked,
        trash_roots=roots,
        manifests=manifests,
        items=tuple(moved_items),
        trim_candidates=tuple(planned_trims),
        trim_applied=tuple(trim_applied),
        trim_skipped=tuple(trim_skipped),
        estimated_trim_saved_bytes=sum(
            item.estimated_saved_bytes for item in planned_trims
        ),
    )


def apply_purge(
    db_path: Path,
    *,
    trash_dir: Path | None = None,
    video_backend: video.VideoBackend | None = None,
) -> PurgeReport:
    """便捷入口：直接执行 ``purge(apply=True)``。"""
    return purge(
        db_path,
        trash_dir=trash_dir,
        apply=True,
        video_backend=video_backend,
    )


def list_batches(db_path: Path) -> tuple[QuarantineBatchSummary, ...]:
    """按最新优先列出历史隔离批次及其明细。"""
    with store.connect(db_path.resolve()) as db:
        batch_rows = db.execute(
            "SELECT id, created_at, dir_name, trash_root, moved, skipped"
            " FROM quarantine_batch ORDER BY id DESC"
        ).fetchall()
        item_rows = db.execute(
            "SELECT id, batch_id, photo_id, original_path, quarantine_path, moved_at, restored_at"
            " FROM quarantine_item ORDER BY id"
        ).fetchall()
        companion_counts = {
            int(row[0]): int(row[1])
            for row in db.execute(
                "SELECT item_id, COUNT(*) FROM quarantine_companion GROUP BY item_id"
            )
        }

    by_batch: dict[int, list[QuarantineBatchItem]] = {}
    for row in item_rows:
        item_id = int(row[0])
        item = QuarantineBatchItem(
            id=item_id,
            photo_id=int(row[2]),
            original_path=str(row[3]),
            quarantine_path=str(row[4]),
            moved_at=str(row[5]),
            restored_at=None if row[6] is None else str(row[6]),
            companion_count=companion_counts.get(item_id, 0),
        )
        by_batch.setdefault(int(row[1]), []).append(item)

    summaries: list[QuarantineBatchSummary] = []
    for row in batch_rows:
        batch_id = int(row[0])
        items = tuple(by_batch.get(batch_id, ()))
        summaries.append(
            QuarantineBatchSummary(
                id=batch_id,
                created_at=str(row[1]),
                dir_name=str(row[2]),
                trash_root=None if row[3] is None else str(row[3]),
                moved=int(row[4]),
                skipped=int(row[5]),
                active_count=sum(1 for item in items if item.restored_at is None),
                items=items,
            )
        )
    return tuple(summaries)


def restore(
    db_path: Path, *, batch_id: int | None = None, photo_id: int | None = None
) -> RestoreReport:
    """从隔离目录原路放回整批或单张，并自动撤销对应 ``drop`` 决策。"""
    if (batch_id is None) == (photo_id is None):
        raise InvalidTargetError("batch_id 与 photo_id 必须且只能给一个")

    now_iso = _utc_now().isoformat(timespec="seconds")
    with store.connect(db_path.resolve()) as db:
        db.execute("BEGIN IMMEDIATE")
        targets, reason = _load_restore_targets(db, batch_id=batch_id, photo_id=photo_id)
        restored_ids: list[int] = []
        skipped: list[PurgeFailure] = []
        for item in targets:
            failure = _restore_one_bundle(item)
            if failure is not None:
                skipped.append(failure)
                continue
            db.execute(
                "UPDATE quarantine_item SET restored_at = ?, restore_reason = ? WHERE id = ?",
                (now_iso, reason, item.item_id),
            )
            db.execute("UPDATE photo SET missing_at = NULL WHERE id = ?", (item.photo_id,))
            if item.decision_id is not None:
                db.execute(
                    "UPDATE decision SET undone_at = ?"
                    " WHERE id = ? AND action = 'drop' AND undone_at IS NULL",
                    (now_iso, item.decision_id),
                )
            for companion in item.companions:
                db.execute(
                    "UPDATE quarantine_companion SET restored_at = ? WHERE id = ?",
                    (now_iso, companion.quarantine_companion_id),
                )
                db.execute(
                    "UPDATE companion SET missing_at = NULL WHERE id = ?",
                    (companion.companion_id,),
                )
            restored_ids.append(item.photo_id)
    return RestoreReport(
        restored=len(restored_ids),
        skipped=tuple(skipped),
        restored_photo_ids=tuple(restored_ids),
    )


def _resolve_trash_override(trash_dir: Path | None) -> Path | None:
    if trash_dir is None:
        return None
    resolved = trash_dir.resolve()
    if resolved.exists(follow_symlinks=False) and not resolved.is_dir():
        raise InvalidTargetError(f"隔离目录不是文件夹：{resolved}")
    return resolved


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _batch_dir_name(moment: datetime, batch_id: int) -> str:
    return f"{moment.strftime('%Y%m%d-%H%M%S')}-b{batch_id}"


def _plan_purge(
    db: sqlite3.Connection, *, dir_name: str, trash_override: Path | None
) -> tuple[tuple[PurgeCandidate, ...], tuple[PurgeFailure, ...], int]:
    raw_candidates, excluded_locked = _query_drop_candidates(db)
    companions_by_photo = _active_companions_for(db, [item.photo_id for item in raw_candidates])
    scan_roots = _load_scan_roots(db)
    matched_roots = {
        item.photo_id: _match_scan_root(item.path, scan_roots) for item in raw_candidates
    }
    distinct_roots = sorted(
        {root for root in matched_roots.values() if root is not None},
        key=str,
    )
    root_indices = {root: idx + 1 for idx, root in enumerate(distinct_roots)}
    multi_root = len(distinct_roots) > 1

    candidates: list[PurgeCandidate] = []
    skipped: list[PurgeFailure] = []
    for item in raw_candidates:
        root = matched_roots[item.photo_id]
        if trash_override is None and root is None:
            skipped.append(
                PurgeFailure(item.photo_id, str(item.path), "no-scan-root", "未匹配到扫描根目录")
            )
            continue

        if trash_override is None:
            assert root is not None
            trash_root = root / TRASH_DIR_NAME
            rel_path = item.path.relative_to(root)
        else:
            trash_root = trash_override
            rel_path = _relative_layout(
                item.path, item.photo_id, root, root_indices, multi_root=multi_root
            )

        dest = trash_root / dir_name / rel_path
        companions: list[PurgeCompanion] = []
        for record in companions_by_photo.get(item.photo_id, ()):
            companion_path = Path(record.path)
            companion_rel = _relative_layout(
                companion_path,
                item.photo_id,
                root,
                root_indices,
                multi_root=multi_root and trash_override is not None,
            )
            companions.append(
                PurgeCompanion(
                    companion_id=record.id,
                    kind=record.kind,
                    original_path=record.path,
                    target_path=str(trash_root / dir_name / companion_rel),
                    rel_path=companion_rel.as_posix(),
                )
            )

        failure = _preflight_bundle(item.photo_id, item.path, dest, tuple(companions))
        if failure is not None:
            skipped.append(failure)
            continue

        candidates.append(
            PurgeCandidate(
                photo_id=item.photo_id,
                decision_id=item.decision_id,
                original_path=str(item.path),
                target_path=str(dest),
                trash_root=str(trash_root),
                rel_path=rel_path.as_posix(),
                content_hash=item.content_hash,
                starred=item.starred,
                companions=tuple(companions),
            )
        )
    return tuple(candidates), tuple(skipped), excluded_locked


def _plan_trims(
    db: sqlite3.Connection, *, dir_name: str, trash_override: Path | None
) -> tuple[tuple[TrimCandidate, ...], tuple[PurgeFailure, ...]]:
    pending = store.list_pending_trims(db)
    if not pending:
        return (), ()
    companions_by_photo = _active_companions_for(db, [item.photo_id for item in pending])
    scan_roots = _load_scan_roots(db)
    matched_roots = {
        item.photo_id: _match_scan_root(Path(item.path), scan_roots) for item in pending
    }
    distinct_roots = sorted(
        {root for root in matched_roots.values() if root is not None},
        key=str,
    )
    root_indices = {root: idx + 1 for idx, root in enumerate(distinct_roots)}
    multi_root = len(distinct_roots) > 1

    candidates: list[TrimCandidate] = []
    skipped: list[PurgeFailure] = []
    for item in pending:
        source = Path(item.path)
        root = matched_roots[item.photo_id]
        if trash_override is None and root is None:
            skipped.append(
                PurgeFailure(item.photo_id, str(source), "no-scan-root", "未匹配到扫描根目录")
            )
            continue
        if trash_override is None:
            assert root is not None
            trash_root = root / TRASH_DIR_NAME
            rel_path = source.relative_to(root)
        else:
            trash_root = trash_override
            rel_path = _relative_layout(
                source,
                item.photo_id,
                root,
                root_indices,
                multi_root=multi_root,
            )
        trash_dest = trash_root / dir_name / rel_path
        derived = _choose_derived_path(source)
        if derived is None:
            skipped.append(
                PurgeFailure(
                    item.photo_id,
                    str(source),
                    "destination-exists",
                    "所有 _trim 目标名称均已被占用",
                )
            )
            continue
        companions: list[PurgeCompanion] = []
        for record in companions_by_photo.get(item.photo_id, ()):
            companion_path = Path(record.path)
            companion_rel = _relative_layout(
                companion_path,
                item.photo_id,
                root,
                root_indices,
                multi_root=multi_root and trash_override is not None,
            )
            companions.append(
                PurgeCompanion(
                    companion_id=record.id,
                    kind=record.kind,
                    original_path=record.path,
                    target_path=str(trash_root / dir_name / companion_rel),
                    rel_path=companion_rel.as_posix(),
                )
            )
        failure = _preflight_bundle(item.photo_id, source, trash_dest, tuple(companions))
        if failure is not None:
            skipped.append(failure)
            continue
        candidates.append(
            TrimCandidate(
                photo_id=item.photo_id,
                original_path=str(source),
                derived_path=str(derived),
                trash_path=str(trash_dest),
                trash_root=str(trash_root),
                rel_path=rel_path.as_posix(),
                start_ms=item.start_ms,
                end_ms=item.end_ms,
                duration_ms=item.duration_ms,
                size=item.size,
                estimated_saved_bytes=item.estimated_saved_bytes,
                content_hash=item.content_hash,
                starred=item.starred,
                locked=item.locked,
                companions=tuple(companions),
            )
        )
    return tuple(candidates), tuple(skipped)


def _choose_derived_path(source: Path) -> Path | None:
    suffix = source.suffix
    stem = source.stem
    first = source.with_name(f"{stem}_trim{suffix}")
    if not first.exists(follow_symlinks=False):
        return first
    for index in range(2, 10):
        candidate = source.with_name(f"{stem}_trim_{index}{suffix}")
        if not candidate.exists(follow_symlinks=False):
            return candidate
    return None


def _relative_layout(
    path: Path,
    photo_id: int,
    root: Path | None,
    root_indices: dict[Path, int],
    *,
    multi_root: bool,
) -> Path:
    """主图与伴生共用一套隔离目录布局，保证同目录绑定在隔离区仍然相邻。"""
    if root is not None and path.is_relative_to(root):
        rel = path.relative_to(root)
        return Path(f"r{root_indices[root]}") / rel if multi_root else rel
    return Path("unrooted") / f"{photo_id}_{path.name}"


def _active_companions_for(
    db: sqlite3.Connection, photo_ids: list[int]
) -> dict[int, tuple[store.CompanionRecord, ...]]:
    """只取活跃伴生（``missing_at IS NULL``）：离盘的不参与原子单元，也不该被移走。"""
    if not photo_ids:
        return {}
    placeholders = ",".join("?" for _ in photo_ids)
    rows = db.execute(
        "SELECT id, photo_id, kind, path FROM companion"
        f" WHERE missing_at IS NULL AND photo_id IN ({placeholders}) ORDER BY id",
        tuple(photo_ids),
    ).fetchall()
    buckets: dict[int, list[store.CompanionRecord]] = {}
    for row in rows:
        record = store.CompanionRecord(
            id=int(row[0]),
            photo_id=int(row[1]),
            kind=cast(store.CompanionKind, str(row[2])),
            path=str(row[3]),
            size=0,
            mtime_ns=0,
        )
        buckets.setdefault(record.photo_id, []).append(record)
    return {photo_id: tuple(records) for photo_id, records in buckets.items()}


def _query_drop_candidates(db: sqlite3.Connection) -> tuple[list[_RawCandidate], int]:
    rows = db.execute(
        """
        SELECT p.id, d.id, p.path, p.content_hash
        FROM photo p
        JOIN decision d ON d.photo_id = p.id
        WHERE p.missing_at IS NULL
          AND d.undone_at IS NULL
          AND d.id = (
              SELECT MAX(id) FROM decision
              WHERE photo_id = p.id AND undone_at IS NULL
          )
          AND d.action = 'drop'
          AND NOT EXISTS (
              SELECT 1 FROM quarantine_item q
              WHERE q.photo_id = p.id AND q.restored_at IS NULL
          )
        ORDER BY p.id
        """
    ).fetchall()
    locks = {
        int(row[0])
        for row in db.execute(
            "SELECT photo_id FROM photo_mark WHERE kind = 'lock' AND undone_at IS NULL"
        )
    }
    stars = {
        int(row[0])
        for row in db.execute(
            "SELECT photo_id FROM photo_mark WHERE kind = 'star' AND undone_at IS NULL"
        )
    }
    excluded_locked = 0
    candidates: list[_RawCandidate] = []
    for photo_id, decision_id, path_str, content_hash in rows:
        pid = int(photo_id)
        if pid in locks:
            excluded_locked += 1
            continue
        candidates.append(
            _RawCandidate(
                photo_id=pid,
                decision_id=int(decision_id),
                path=Path(str(path_str)),
                content_hash=str(content_hash),
                starred=pid in stars,
            )
        )
    return candidates, excluded_locked


def _load_scan_roots(db: sqlite3.Connection) -> tuple[Path, ...]:
    rows = db.execute("SELECT DISTINCT folder FROM scan_run").fetchall()
    roots = [Path(str(row[0])).resolve() for row in rows]
    return tuple(sorted(roots, key=lambda p: len(p.parts), reverse=True))


def _match_scan_root(photo_path: Path, roots: tuple[Path, ...]) -> Path | None:
    resolved = photo_path.resolve()
    for root in roots:
        if resolved.is_relative_to(root):
            return root
    return None


def _validate_move(
    photo_id: int,
    src: Path,
    dest: Path,
    *,
    missing_reason: Literal["source-missing", "quarantine-missing", "companion-missing"],
) -> PurgeFailure | None:
    if not src.exists(follow_symlinks=False) or not src.is_file():
        return PurgeFailure(photo_id, str(src), missing_reason, "源文件不在盘上或非普通文件")
    if dest.exists(follow_symlinks=False):
        return PurgeFailure(photo_id, str(dest), "destination-exists", "目标路径已存在文件")
    try:
        src_dev = src.stat(follow_symlinks=False).st_dev
        dest_dev = _existing_ancestor_dev(dest.parent)
    except OSError as exc:
        return PurgeFailure(photo_id, str(src), "io-error", exc.strerror or str(exc))
    if src_dev != dest_dev:
        return PurgeFailure(
            photo_id, str(src), "cross-device", f"跨文件系统移动不受支持（目标 {dest.parent}）"
        )
    return None


def _preflight_bundle(
    photo_id: int,
    main_src: Path,
    main_dest: Path,
    companions: tuple[PurgeCompanion, ...],
) -> PurgeFailure | None:
    """主图 + 全部活跃伴生的全量预检；任一失败，整张照片跳过，不留半移。"""
    failure = _validate_move(photo_id, main_src, main_dest, missing_reason="source-missing")
    if failure is not None:
        return failure
    for companion in companions:
        failure = _validate_move(
            photo_id,
            Path(companion.original_path),
            Path(companion.target_path),
            missing_reason="companion-missing",
        )
        if failure is not None:
            return failure
    return None


def _move_bundle(photo_id: int, moves: list[tuple[Path, Path]]) -> PurgeFailure | None:
    """按序同盘 ``os.rename``；中途失败则逆序回滚本张已移出的文件。"""
    done: list[tuple[Path, Path]] = []
    try:
        for src, dest in moves:
            dest.parent.mkdir(parents=True, exist_ok=True)
            os.rename(src, dest)  # noqa: PTH104 —— 规格要求同盘 os.rename，失败可逆序回滚
            done.append((src, dest))
    except OSError as exc:
        _rollback_moves(done)
        return PurgeFailure(photo_id, str(src), "io-error", exc.strerror or str(exc))
    return None


def _rollback_moves(done: list[tuple[Path, Path]]) -> None:
    for original, moved in reversed(done):
        try:
            os.rename(moved, original)  # noqa: PTH104 —— 回滚同样是原子 rename
        except OSError:
            # 回滚本身失败时不抛：原始失败已足够解释这张照片为什么留在原地。
            continue


def _existing_ancestor_dev(path: Path) -> int:
    candidate = path
    while not candidate.exists(follow_symlinks=False):
        parent = candidate.parent
        if parent == candidate:
            break
        candidate = parent
    return candidate.stat(follow_symlinks=False).st_dev


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _rollback_derived_to_staging(derived: Path, staged: Path) -> None:
    try:
        os.rename(derived, staged)  # noqa: PTH104 —— 回滚成片回到暂存位置
    except OSError:
        return


def _apply_one_trim(
    db: sqlite3.Connection,
    item: TrimCandidate,
    *,
    batch_id: int,
    now_iso: str,
    backend: video.VideoBackend,
    staging_root: Path,
) -> tuple[TrimAppliedItem | None, PurgeFailure | None]:
    source = Path(item.original_path)
    derived = Path(item.derived_path)
    if not backend.is_available():
        return None, PurgeFailure(
            item.photo_id, str(source), "video-unavailable", "视频能力不可用"
        )
    try:
        source_stat = source.stat(follow_symlinks=False)
    except OSError as exc:
        return None, PurgeFailure(
            item.photo_id, str(source), "source-missing", exc.strerror or str(exc)
        )
    try:
        staging_root.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return None, PurgeFailure(
            item.photo_id, str(source), "io-error", exc.strerror or str(exc)
        )
    staging = staging_root / f"{item.photo_id}_{time.time_ns()}.part{source.suffix}"
    try:
        result = backend.trim_copy(
            source, staging, start_ms=item.start_ms, end_ms=item.end_ms
        )
    except video.VideoUnavailableError as exc:
        return None, PurgeFailure(
            item.photo_id, str(source), "video-unavailable", str(exc)
        )
    except (video.UnreadableVideoError, OSError, RuntimeError, ValueError) as exc:
        return None, PurgeFailure(
            item.photo_id, str(source), "trim-failed", str(exc)
        )
    staged = result.output_path
    if result.duration_ms <= 0:
        return None, PurgeFailure(
            item.photo_id, str(source), "trim-failed", "裁剪输出时长无效"
        )
    if not staged.is_file() or staged.stat().st_size <= 0:
        return None, PurgeFailure(
            item.photo_id, str(source), "trim-failed", "裁剪输出不存在或为空"
        )
    if derived.exists(follow_symlinks=False):
        return None, PurgeFailure(
            item.photo_id, str(derived), "destination-exists", "目标路径已存在文件"
        )

    moves = [(source, Path(item.trash_path))] + [
        (Path(companion.original_path), Path(companion.target_path))
        for companion in item.companions
    ]
    move_failure = _move_bundle(item.photo_id, moves)
    if move_failure is not None:
        return None, move_failure
    try:
        os.rename(staged, derived)  # noqa: PTH104 —— 成片原子落盘
    except OSError as exc:
        _rollback_moves(moves)
        return None, PurgeFailure(
            item.photo_id, str(derived), "io-error", exc.strerror or str(exc)
        )
    try:
        os.utime(derived, ns=(source_stat.st_atime_ns, source_stat.st_mtime_ns))
        derived_stat = derived.stat()
        derived_size = derived_stat.st_size
        derived_mtime_ns = derived_stat.st_mtime_ns
        derived_hash = _sha256_file(derived)
    except OSError as exc:
        _rollback_derived_to_staging(derived, staged)
        _rollback_moves(moves)
        return None, PurgeFailure(
            item.photo_id, str(derived), "io-error", exc.strerror or str(exc)
        )

    db.execute("SAVEPOINT trim_item")
    try:
        registration = store.register_trimmed_video(
            db,
            source_photo_id=item.photo_id,
            new_path=str(derived),
            size=derived_size,
            mtime_ns=derived_mtime_ns,
            content_hash=derived_hash,
            width=result.width,
            height=result.height,
            duration_ms=result.duration_ms,
            video_codec=result.codec,
            actual_start_ms=result.actual_start_ms,
            actual_end_ms=result.actual_end_ms,
            fps=result.fps,
            hdr_format=result.hdr_format,
            has_audio=result.has_audio,
        )
        row = db.execute(
            "INSERT INTO quarantine_item"
            " (batch_id, photo_id, decision_id, original_path, quarantine_path,"
            " content_hash, moved_at, action, derived_photo_id)"
            " VALUES (?, ?, NULL, ?, ?, ?, ?, 'trim', ?) RETURNING id",
            (
                batch_id,
                item.photo_id,
                item.original_path,
                item.trash_path,
                item.content_hash,
                now_iso,
                registration.new_photo_id,
            ),
        ).fetchone()
        if row is None:
            raise RuntimeError("写入 quarantine_item 失败")
        item_id = int(row[0])
        for companion in item.companions:
            db.execute(
                "INSERT INTO quarantine_companion"
                " (item_id, batch_id, companion_id, kind, original_path,"
                " quarantine_path, moved_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    item_id,
                    batch_id,
                    companion.companion_id,
                    companion.kind,
                    companion.original_path,
                    companion.target_path,
                    now_iso,
                ),
            )
            db.execute(
                "UPDATE companion SET missing_at = ? WHERE id = ?",
                (now_iso, companion.companion_id),
            )
        db.execute("UPDATE photo SET missing_at = ? WHERE id = ?", (now_iso, item.photo_id))
        db.execute("RELEASE SAVEPOINT trim_item")
    except (sqlite3.Error, RuntimeError, OSError) as exc:
        db.execute("ROLLBACK TO SAVEPOINT trim_item")
        db.execute("RELEASE SAVEPOINT trim_item")
        _rollback_derived_to_staging(derived, staged)
        _rollback_moves(moves)
        return None, PurgeFailure(item.photo_id, str(derived), "trim-failed", str(exc))

    return (
        TrimAppliedItem(
            photo_id=item.photo_id,
            derived_photo_id=registration.new_photo_id,
            original_path=item.original_path,
            derived_path=str(derived),
            quarantine_path=item.trash_path,
            trash_root=item.trash_root,
            rel_path=item.rel_path,
            content_hash=item.content_hash,
            start_ms=item.start_ms,
            end_ms=item.end_ms,
            actual_start_ms=result.actual_start_ms,
            actual_end_ms=result.actual_end_ms,
            duration_ms=result.duration_ms,
            size_bytes=result.size_bytes,
            reused_frames=registration.reused_frames,
            companions=item.companions,
        ),
        None,
    )


def _write_manifests(
    batch_id: int,
    created_at: str,
    dir_name: str,
    items: list[PurgeCandidate],
    trim_items: list[TrimAppliedItem],
) -> tuple[str, ...]:
    grouped: dict[str, list[dict[str, object]]] = {}
    for item in items:
        grouped.setdefault(item.trash_root, []).append(
            {
                "photo_id": item.photo_id,
                "original_path": item.original_path,
                "quarantine_relpath": item.rel_path,
                "content_hash": item.content_hash,
                "action": "drop",
                "companions": [
                    {
                        "kind": companion.kind,
                        "original_path": companion.original_path,
                        "quarantine_path": companion.target_path,
                        "rel_path": companion.rel_path,
                    }
                    for companion in item.companions
                ],
            }
        )
    for trim in trim_items:
        grouped.setdefault(trim.trash_root, []).append(
            {
                "photo_id": trim.photo_id,
                "original_path": trim.original_path,
                "quarantine_relpath": trim.rel_path,
                "content_hash": trim.content_hash,
                "action": "trim",
                "derived_path": trim.derived_path,
                "derived_photo_id": trim.derived_photo_id,
                "companions": [
                    {
                        "kind": companion.kind,
                        "original_path": companion.original_path,
                        "quarantine_path": companion.target_path,
                        "rel_path": companion.rel_path,
                    }
                    for companion in trim.companions
                ],
            }
        )
    paths: list[str] = []
    for trash_root, entries in sorted(grouped.items()):
        manifest_path = Path(trash_root) / dir_name / MANIFEST_NAME
        payload = {
            "batch_id": batch_id,
            "dir_name": dir_name,
            "created_at": created_at,
            "items": entries,
        }
        manifest_path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        paths.append(str(manifest_path))
    return tuple(paths)


def _load_restore_targets(
    db: sqlite3.Connection, *, batch_id: int | None, photo_id: int | None
) -> tuple[list[_ActiveItem], str]:
    if batch_id is not None:
        exists = db.execute("SELECT 1 FROM quarantine_batch WHERE id = ?", (batch_id,)).fetchone()
        if exists is None:
            raise UnknownBatchError(f"库里没有 id={batch_id} 的隔离批次")
        rows = db.execute(
            "SELECT id, photo_id, decision_id, original_path, quarantine_path"
            " FROM quarantine_item WHERE batch_id = ? AND restored_at IS NULL ORDER BY id",
            (batch_id,),
        ).fetchall()
        companion_rows = db.execute(
            "SELECT qc.id, qc.item_id, qc.companion_id, qc.original_path, qc.quarantine_path"
            " FROM quarantine_companion qc JOIN quarantine_item qi ON qi.id = qc.item_id"
            " WHERE qi.batch_id = ? AND qc.restored_at IS NULL ORDER BY qc.id",
            (batch_id,),
        ).fetchall()
        reason = "batch-restore"
    else:
        rows = db.execute(
            "SELECT id, photo_id, decision_id, original_path, quarantine_path"
            " FROM quarantine_item WHERE photo_id = ? AND restored_at IS NULL ORDER BY id",
            (photo_id,),
        ).fetchall()
        if not rows:
            raise UnknownItemError(f"照片 id={photo_id} 当前不在隔离区")
        companion_rows = db.execute(
            "SELECT qc.id, qc.item_id, qc.companion_id, qc.original_path, qc.quarantine_path"
            " FROM quarantine_companion qc JOIN quarantine_item qi ON qi.id = qc.item_id"
            " WHERE qi.photo_id = ? AND qc.restored_at IS NULL ORDER BY qc.id",
            (photo_id,),
        ).fetchall()
        reason = "photo-restore"

    companions_by_item: dict[int, list[_ActiveCompanion]] = {}
    for row in companion_rows:
        companions_by_item.setdefault(int(row[1]), []).append(
            _ActiveCompanion(
                quarantine_companion_id=int(row[0]),
                companion_id=int(row[2]),
                original_path=Path(str(row[3])),
                quarantine_path=Path(str(row[4])),
            )
        )
    return [
        _ActiveItem(
            item_id=int(row[0]),
            photo_id=int(row[1]),
            decision_id=None if row[2] is None else int(row[2]),
            original_path=Path(str(row[3])),
            quarantine_path=Path(str(row[4])),
            companions=tuple(companions_by_item.get(int(row[0]), ())),
        )
        for row in rows
    ], reason


def _restore_one_bundle(item: _ActiveItem) -> PurgeFailure | None:
    """主图 + 伴生原子放回：先全量预检，再同盘按序 ``os.rename``，失败逆序回滚。"""
    failure = _validate_move(
        item.photo_id,
        item.quarantine_path,
        item.original_path,
        missing_reason="quarantine-missing",
    )
    if failure is not None:
        return failure
    for companion in item.companions:
        failure = _validate_move(
            item.photo_id,
            companion.quarantine_path,
            companion.original_path,
            missing_reason="companion-missing",
        )
        if failure is not None:
            return failure
    moves = [(item.quarantine_path, item.original_path)] + [
        (companion.quarantine_path, companion.original_path) for companion in item.companions
    ]
    return _move_bundle(item.photo_id, moves)
