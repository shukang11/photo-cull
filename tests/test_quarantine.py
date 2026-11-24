"""第二阶段安全隔离与放回契约（quarantine 模块）。"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest

from cull import decisions, group, index, marks, quarantine, store
from fixtures.make_library import LibraryManifest


def _prepare(root: Path, db: Path) -> list[int]:
    index.scan_folder(root, db)
    group.rebuild(db)
    state = store.session_state(db)
    return [photo.id for cluster in state.groups for photo in cluster.photos]


def test_preview_does_not_touch_filesystem_or_create_batch(
    writable_library: LibraryManifest, tmp_path: Path
) -> None:
    db = tmp_path / "cull.sqlite"
    root = writable_library.library_root
    ids = _prepare(root, db)
    decisions.record(db, ids[0], decisions.DROP)
    decisions.record(db, ids[1], decisions.DROP)

    preview = quarantine.preview_purge(db)

    assert len(preview.candidates) == 2
    assert preview.skipped == ()
    assert preview.excluded_locked == 0
    assert not (root / "_cull_trash").exists()
    assert quarantine.list_batches(db) == ()

    report = quarantine.purge(db, apply=False)
    assert report.applied is False
    assert report.batch_id is None
    assert report.moved == 0
    assert len(report.items) == 2
    assert not (root / "_cull_trash").exists()


def test_purge_apply_moves_only_active_drops_and_excludes_locked_and_rekept(
    writable_library: LibraryManifest, tmp_path: Path
) -> None:
    db = tmp_path / "cull.sqlite"
    root = writable_library.library_root
    ids = _prepare(root, db)
    drop_id, keep_later_id, undone_id, locked_id = ids[:4]

    decisions.record(db, drop_id, decisions.DROP)
    decisions.record(db, keep_later_id, decisions.DROP)
    decisions.record(db, keep_later_id, decisions.KEEP)
    undone_dec = decisions.record(db, undone_id, decisions.DROP)
    decisions.undo(db, undone_dec.id)
    marks.record(db, locked_id, "lock")
    # 即使外部直接写库制造了 lock + drop 共存，阶段二也必须绝对排除
    with sqlite3.connect(db) as conn:
        conn.execute(
            "INSERT INTO decision (photo_id, action, at)"
            " VALUES (?, 'drop', '2026-11-23T00:00:00Z')",
            (locked_id,),
        )

    report = quarantine.purge(db, apply=True)

    assert report.applied is True
    assert report.batch_id == 1
    assert report.moved == 1
    assert report.excluded_locked == 1
    assert report.exit_code == 0

    moved = report.items[0]
    assert moved.photo_id == drop_id
    assert not Path(moved.original_path).exists()
    assert Path(moved.target_path).exists()
    assert Path(moved.target_path).is_relative_to(root / "_cull_trash")
    assert len(report.manifests) == 1
    manifest = json.loads(Path(report.manifests[0]).read_text(encoding="utf-8"))
    assert manifest["batch_id"] == 1
    assert [entry["photo_id"] for entry in manifest["items"]] == [drop_id]

    state = store.session_state(db)
    assert state.dropped == ()
    assert state.scan is not None
    assert state.scan.quarantined == 1
    assert state.scan.missing == 0

    # 重扫不会把 _cull_trash 扫回，也不会将已隔离照片重记为 missing
    rescan = index.scan_folder(root, db)
    assert rescan.missing == ()
    assert len(rescan.photos) == 22


def test_restore_batch_and_single_photo_undo_drop_and_keep_empty_dirs(
    writable_library: LibraryManifest, tmp_path: Path
) -> None:
    db = tmp_path / "cull.sqlite"
    root = writable_library.library_root
    ids = _prepare(root, db)
    first_id, second_id = ids[0], ids[1]
    decisions.record(db, first_id, decisions.DROP)
    decisions.record(db, second_id, decisions.DROP)

    purged = quarantine.purge(db, apply=True)
    assert purged.batch_id == 1
    assert purged.moved == 2

    # 单张放回第一张
    one = quarantine.restore(db, photo_id=first_id)
    assert one.restored == 1
    assert one.restored_photo_ids == (first_id,)
    assert Path(purged.items[0].original_path).exists()
    assert not Path(purged.items[0].target_path).exists()
    assert not Path(purged.items[1].original_path).exists()

    # 放回后原 drop 自动撤销：再跑 purge 不会把刚救回的照片又移走
    assert [d.photo_id for d in store.session_state(db).dropped] == []
    assert quarantine.preview_purge(db).candidates == ()

    # 整批放回剩余第二张
    rest = quarantine.restore(db, batch_id=1)
    assert rest.restored == 1
    assert rest.restored_photo_ids == (second_id,)
    assert Path(purged.items[1].original_path).exists()
    assert store.session_state(db).total == 23
    assert store.session_state(db).scan is not None
    assert store.session_state(db).scan.quarantined == 0


def test_purge_and_restore_never_overwrite_existing_destination(
    writable_library: LibraryManifest, tmp_path: Path
) -> None:
    db = tmp_path / "cull.sqlite"
    root = writable_library.library_root
    ids = _prepare(root, db)
    photo_id = ids[0]
    decisions.record(db, photo_id, decisions.DROP)

    purged = quarantine.purge(db, apply=True)
    orig = Path(purged.items[0].original_path)
    orig.write_bytes(b"occupied-new-photo")

    res = quarantine.restore(db, batch_id=1)
    assert res.restored == 0
    assert res.exit_code == 1
    assert res.skipped[0].reason == "destination-exists"
    assert orig.read_bytes() == b"occupied-new-photo"
    assert Path(purged.items[0].target_path).exists()


def test_purge_skips_cross_device_without_deleting_source(
    writable_library: LibraryManifest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = tmp_path / "cull.sqlite"
    root = writable_library.library_root
    ids = _prepare(root, db)
    photo_id = ids[0]
    decisions.record(db, photo_id, decisions.DROP)
    other_trash = tmp_path / "external-trash"
    other_trash.mkdir()

    orig_stat = Path.stat

    def fake_stat(self: Path, *, follow_symlinks: bool = True) -> object:
        st = orig_stat(self, follow_symlinks=follow_symlinks)
        if self == other_trash or other_trash in self.parents:
            return SimpleNamespace(st_dev=st.st_dev + 999, st_mode=st.st_mode)
        return st

    monkeypatch.setattr(Path, "stat", fake_stat)
    report = quarantine.purge(db, trash_dir=other_trash, apply=True)

    assert report.moved == 0
    assert report.batch_id is None
    assert report.exit_code == 1
    assert report.skipped[0].reason == "cross-device"
    assert Path(store.photo_path(db, photo_id) or "").exists()


def test_manual_restore_on_disk_syncs_quarantine_ledger_on_rescan(
    writable_library: LibraryManifest, tmp_path: Path
) -> None:
    db = tmp_path / "cull.sqlite"
    root = writable_library.library_root
    ids = _prepare(root, db)
    photo_id = ids[0]
    decisions.record(db, photo_id, decisions.DROP)

    purged = quarantine.purge(db, apply=True)
    orig = Path(purged.items[0].original_path)
    q_path = Path(purged.items[0].target_path)
    q_path.rename(orig)

    index.scan_folder(root, db)

    batches = quarantine.list_batches(db)
    assert batches[0].active_count == 0
    assert batches[0].items[0].restored_at is not None
    assert store.session_state(db).scan is not None
    assert store.session_state(db).scan.quarantined == 0


def test_restore_unknown_targets_raise(tmp_path: Path) -> None:
    db = tmp_path / "cull.sqlite"
    store.connect(db).close()
    with pytest.raises(quarantine.UnknownBatchError):
        quarantine.restore(db, batch_id=999)
    with pytest.raises(quarantine.UnknownItemError):
        quarantine.restore(db, photo_id=999)
    with pytest.raises(quarantine.InvalidTargetError):
        quarantine.restore(db)
