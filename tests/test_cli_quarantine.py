"""CLI 接缝：cull purge / cull restore 的参数校验、JSON 输出与退出码契约。"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from pathlib import Path

from cli_harness import CullRun, json_payload
from cull import decisions, group, index, store
from fixtures.make_library import LibraryManifest

_CULL = Callable[[Sequence[str]], CullRun]


def test_cli_purge_defaults_to_preview_then_applies_and_restores(
    writable_library: LibraryManifest, cull: _CULL, tmp_path: Path
) -> None:
    db = tmp_path / "cull.sqlite"
    root = writable_library.library_root
    index.scan_folder(root, db)
    group.rebuild(db)
    photos = store.session_state(db).groups[0].photos
    target = photos[0]
    decisions.record(db, target.id, decisions.DROP)

    dry = cull(["purge", "--db", str(db), "--format", "json"])
    assert dry.exit_code == 0
    dry_data = json_payload(dry)["data"]
    assert dry_data["applied"] is False
    assert dry_data["moved"] == 0
    assert len(dry_data["items"]) == 1
    assert Path(target.path).exists()

    applied = cull(["purge", "--db", str(db), "--apply", "--format", "json"])
    assert applied.exit_code == 0
    applied_data = json_payload(applied)["data"]
    assert applied_data["applied"] is True
    assert applied_data["batch_id"] == 1
    assert applied_data["moved"] == 1
    assert not Path(target.path).exists()
    assert Path(applied_data["items"][0]["target_path"]).exists()

    restored = cull(["restore", "--db", str(db), "--batch", "1", "--format", "json"])
    assert restored.exit_code == 0
    restored_data = json_payload(restored)["data"]
    assert restored_data["restored"] == 1
    assert restored_data["restored_photo_ids"] == [target.id]
    assert Path(target.path).exists()


def test_cli_restore_validates_target_flags_and_missing_batch(
    writable_library: LibraryManifest, cull: _CULL, tmp_path: Path
) -> None:
    db = tmp_path / "cull.sqlite"
    index.scan_folder(writable_library.library_root, db)

    both = cull(["restore", "--db", str(db), "--batch", "1", "--photo", "1", "--format", "json"])
    assert both.exit_code == 2
    assert json_payload(both)["error"]["kind"] == "usage"

    neither = cull(["restore", "--db", str(db), "--format", "json"])
    assert neither.exit_code == 2

    unknown = cull(["restore", "--db", str(db), "--batch", "999", "--format", "json"])
    assert unknown.exit_code == 3
    assert json_payload(unknown)["error"]["kind"] == "state"
