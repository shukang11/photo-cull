"""第二阶段安全隔离：只做同盘移动与原路放回，绝不物理删除或静默覆盖。"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Final, Literal

from cull import store

TRASH_DIR_NAME: Final = "_cull_trash"
MANIFEST_NAME: Final = "manifest.json"
OK: Final = 0
PARTIAL: Final = 1

FailureReason = Literal[
    "source-missing",
    "quarantine-missing",
    "destination-exists",
    "cross-device",
    "no-scan-root",
    "io-error",
]


class UnknownBatchError(LookupError):
    """库里没有这个隔离批次。"""


class UnknownItemError(LookupError):
    """库里没有这张照片对应的活跃隔离记录。"""


class InvalidTargetError(ValueError):
    """隔离目标或恢复参数不合法。"""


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

    def as_payload(self) -> dict[str, object]:
        return {
            "photo_id": self.photo_id,
            "decision_id": self.decision_id,
            "original_path": self.original_path,
            "target_path": self.target_path,
            "content_hash": self.content_hash,
            "starred": self.starred,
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
class PurgePreview:
    candidates: tuple[PurgeCandidate, ...]
    skipped: tuple[PurgeFailure, ...]
    excluded_locked: int
    trash_roots: tuple[str, ...]

    def as_payload(self) -> dict[str, object]:
        return {
            "count": len(self.candidates),
            "candidates": [item.as_payload() for item in self.candidates],
            "skipped": [item.as_payload() for item in self.skipped],
            "excluded_locked": self.excluded_locked,
            "trash_roots": list(self.trash_roots),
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

    @property
    def exit_code(self) -> int:
        return PARTIAL if self.skipped else OK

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
        }


@dataclass(frozen=True)
class QuarantineBatchItem:
    id: int
    photo_id: int
    original_path: str
    quarantine_path: str
    moved_at: str
    restored_at: str | None

    def as_payload(self) -> dict[str, object]:
        return {
            "id": self.id,
            "photo_id": self.photo_id,
            "original_path": self.original_path,
            "quarantine_path": self.quarantine_path,
            "moved_at": self.moved_at,
            "restored_at": self.restored_at,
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
class _ActiveItem:
    item_id: int
    photo_id: int
    decision_id: int
    original_path: Path
    quarantine_path: Path


def preview_purge(db_path: Path, *, trash_dir: Path | None = None) -> PurgePreview:
    """只读预演：返回当前可安全移出的照片、跳过项与目标隔离目录，不碰磁盘。"""
    resolved_override = _resolve_trash_override(trash_dir)
    with store.connect(db_path.resolve()) as db:
        next_row = db.execute("SELECT COALESCE(MAX(id), 0) + 1 FROM quarantine_batch").fetchone()
        next_id = int(next_row[0]) if next_row is not None else 1
        dir_name = _batch_dir_name(_utc_now(), next_id)
        candidates, skipped, excluded_locked = _plan_purge(
            db, dir_name=dir_name, trash_override=resolved_override
        )
    roots = tuple(sorted({item.trash_root for item in candidates}))
    return PurgePreview(
        candidates=candidates,
        skipped=skipped,
        excluded_locked=excluded_locked,
        trash_roots=roots,
    )


def purge(
    db_path: Path, *, trash_dir: Path | None = None, apply: bool = False
) -> PurgeReport:
    """将已标「不要」且未锁定的照片移入隔离目录；默认只预览（``apply=False``）。"""
    if not apply:
        preview = preview_purge(db_path, trash_dir=trash_dir)
        return PurgeReport(
            batch_id=None,
            applied=False,
            moved=0,
            skipped=preview.skipped,
            excluded_locked=preview.excluded_locked,
            trash_roots=preview.trash_roots,
            manifests=(),
            items=preview.candidates,
        )

    resolved_override = _resolve_trash_override(trash_dir)
    now_dt = _utc_now()
    now_iso = now_dt.isoformat(timespec="seconds")
    with store.connect(db_path.resolve()) as db:
        db.execute("BEGIN IMMEDIATE")
        preview_candidates, pre_skipped, excluded_locked = _plan_purge(
            db, dir_name="pending", trash_override=resolved_override
        )
        if not preview_candidates:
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

        moved_items: list[PurgeCandidate] = []
        skipped: list[PurgeFailure] = list(pre_skipped)
        for item in planned:
            src = Path(item.original_path)
            dest = Path(item.target_path)
            if dest.exists(follow_symlinks=False):
                skipped.append(
                    PurgeFailure(item.photo_id, item.original_path, "destination-exists", str(dest))
                )
                continue
            try:
                dest.parent.mkdir(parents=True, exist_ok=True)
                src.rename(dest)
            except OSError as exc:
                skipped.append(
                    PurgeFailure(
                        item.photo_id, item.original_path, "io-error", exc.strerror or str(exc)
                    )
                )
                continue
            db.execute(
                "INSERT INTO quarantine_item"
                " (batch_id, photo_id, decision_id, original_path, quarantine_path,"
                " content_hash, moved_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    batch_id,
                    item.photo_id,
                    item.decision_id,
                    item.original_path,
                    item.target_path,
                    item.content_hash,
                    now_iso,
                ),
            )
            db.execute("UPDATE photo SET missing_at = ? WHERE id = ?", (now_iso, item.photo_id))
            moved_items.append(item)

        if not moved_items:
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
            )

        roots = tuple(sorted({item.trash_root for item in moved_items}))
        stored_root = str(resolved_override) if resolved_override else (
            roots[0] if len(roots) == 1 else None
        )
        db.execute(
            "UPDATE quarantine_batch"
            " SET dir_name = ?, trash_root = ?, moved = ?, skipped = ? WHERE id = ?",
            (dir_name, stored_root, len(moved_items), len(skipped), batch_id),
        )

    manifests = _write_manifests(batch_id, now_iso, dir_name, moved_items)
    return PurgeReport(
        batch_id=batch_id,
        applied=True,
        moved=len(moved_items),
        skipped=tuple(skipped),
        excluded_locked=excluded_locked,
        trash_roots=roots,
        manifests=manifests,
        items=tuple(moved_items),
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

    by_batch: dict[int, list[QuarantineBatchItem]] = {}
    for row in item_rows:
        item = QuarantineBatchItem(
            id=int(row[0]),
            photo_id=int(row[2]),
            original_path=str(row[3]),
            quarantine_path=str(row[4]),
            moved_at=str(row[5]),
            restored_at=None if row[6] is None else str(row[6]),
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
            failure = _restore_one_file(item)
            if failure is not None:
                skipped.append(failure)
                continue
            db.execute(
                "UPDATE quarantine_item SET restored_at = ?, restore_reason = ? WHERE id = ?",
                (now_iso, reason, item.item_id),
            )
            db.execute("UPDATE photo SET missing_at = NULL WHERE id = ?", (item.photo_id,))
            db.execute(
                "UPDATE decision SET undone_at = ?"
                " WHERE id = ? AND action = 'drop' AND undone_at IS NULL",
                (now_iso, item.decision_id),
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
            if root is not None:
                rel = item.path.relative_to(root)
                rel_path = Path(f"r{root_indices[root]}") / rel if multi_root else rel
            else:
                rel_path = Path("unrooted") / f"{item.photo_id}_{item.path.name}"

        dest = trash_root / dir_name / rel_path
        failure = _validate_move(item.photo_id, item.path, dest, missing_reason="source-missing")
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
            )
        )
    return tuple(candidates), tuple(skipped), excluded_locked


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
    missing_reason: Literal["source-missing", "quarantine-missing"],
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


def _existing_ancestor_dev(path: Path) -> int:
    candidate = path
    while not candidate.exists(follow_symlinks=False):
        parent = candidate.parent
        if parent == candidate:
            break
        candidate = parent
    return candidate.stat(follow_symlinks=False).st_dev


def _write_manifests(
    batch_id: int,
    created_at: str,
    dir_name: str,
    items: list[PurgeCandidate],
) -> tuple[str, ...]:
    grouped: dict[str, list[PurgeCandidate]] = {}
    for item in items:
        grouped.setdefault(item.trash_root, []).append(item)
    paths: list[str] = []
    for trash_root, group_items in sorted(grouped.items()):
        manifest_path = Path(trash_root) / dir_name / MANIFEST_NAME
        payload = {
            "batch_id": batch_id,
            "dir_name": dir_name,
            "created_at": created_at,
            "items": [
                {
                    "photo_id": entry.photo_id,
                    "original_path": entry.original_path,
                    "quarantine_relpath": entry.rel_path,
                    "content_hash": entry.content_hash,
                }
                for entry in group_items
            ],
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
        reason = "batch-restore"
    else:
        rows = db.execute(
            "SELECT id, photo_id, decision_id, original_path, quarantine_path"
            " FROM quarantine_item WHERE photo_id = ? AND restored_at IS NULL ORDER BY id",
            (photo_id,),
        ).fetchall()
        if not rows:
            raise UnknownItemError(f"照片 id={photo_id} 当前不在隔离区")
        reason = "photo-restore"
    return [
        _ActiveItem(
            item_id=int(row[0]),
            photo_id=int(row[1]),
            decision_id=int(row[2]),
            original_path=Path(str(row[3])),
            quarantine_path=Path(str(row[4])),
        )
        for row in rows
    ], reason


def _restore_one_file(item: _ActiveItem) -> PurgeFailure | None:
    failure = _validate_move(
        item.photo_id,
        item.quarantine_path,
        item.original_path,
        missing_reason="quarantine-missing",
    )
    if failure is not None:
        return failure
    try:
        item.original_path.parent.mkdir(parents=True, exist_ok=True)
        item.quarantine_path.rename(item.original_path)
    except OSError as exc:
        return PurgeFailure(
            item.photo_id, str(item.quarantine_path), "io-error", exc.strerror or str(exc)
        )
    return None
