"""CLI 接线：两个新子命令，以及把重复的 try/except 收成一个 guard。"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from pathlib import Path

import pytest
import uvicorn

from cli_harness import CullRun, json_payload
from cull import review
from cull.cli import main
from fixtures.make_library import LibraryManifest

_CULL = Callable[[Sequence[str]], CullRun]


def test_group_reports_what_it_covered(
    library: LibraryManifest, cull: _CULL, tmp_path: Path
) -> None:
    db = tmp_path / "cull.sqlite"
    cull(["scan", str(library.library_root / "scene-01"), "--db", str(db), "--format", "json"])

    run = cull(["group", "--db", str(db), "--format", "json"])
    payload = json_payload(run)

    assert run.exit_code == 0
    assert payload["command"] == "group"
    assert payload["data"] == {
        "clusters": 1,
        "photos": 5,
        "no_time": 0,
        "window_s": 10,
        "mode": "auto",
        "phash_threshold": 8,
        "visual_threshold": 0.82,
        "max_group_size": 24,
        "visual_algo": None,
        "near_duplicate": 0,
        "visual_similar": 0,
    }


def test_group_text_mode_says_the_window_is_a_display_default(
    library: LibraryManifest, cull: _CULL, tmp_path: Path
) -> None:
    """M5：10s 是展示默认值，不是标定值；CLI 必须这么说。"""
    db = tmp_path / "cull.sqlite"
    cull(["scan", str(library.library_root / "scene-01"), "--db", str(db)])

    run = cull(["group", "--db", str(db)])

    assert run.exit_code == 0
    assert run.stdout.startswith("group:")
    assert "展示默认值" in run.stdout
    assert "10s" in run.stdout


def test_group_time_window_is_a_flag(
    library: LibraryManifest, cull: _CULL, tmp_path: Path
) -> None:
    db = tmp_path / "cull.sqlite"
    cull(["scan", str(library.library_root / "scene-01"), "--db", str(db)])

    payload = json_payload(
        cull(["group", "--db", str(db), "--time-window", "0", "--format", "json"])
    )

    assert payload["data"]["clusters"] == 5
    assert payload["data"]["window_s"] == 0


def test_review_binds_loopback_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    recorded: dict[str, object] = {}

    def fake_run(app: object, **kwargs: object) -> None:
        recorded.update(kwargs)
        recorded["app"] = app

    monkeypatch.setattr(uvicorn, "run", fake_run)

    code = main(["review", "--db", str(tmp_path / "cull.sqlite"), "--port", "9123"])

    assert code == 0
    assert recorded["host"] == "127.0.0.1", "P3：不允许绑 0.0.0.0"
    assert recorded["port"] == 9123
    assert recorded["app"] is not None


def test_review_puts_the_cache_next_to_the_database(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    recorded: dict[str, object] = {}

    def fake_create_app(db_path: Path, thumbs_root: Path, *, calibrate: bool) -> object:
        recorded["db"] = db_path
        recorded["thumbs"] = thumbs_root
        recorded["calibrate"] = calibrate
        return object()

    monkeypatch.setattr(review, "create_app", fake_create_app)
    monkeypatch.setattr(uvicorn, "run", lambda app, **kwargs: None)
    db = tmp_path / "nested" / "cull.sqlite"

    main(["review", "--db", str(db)])

    assert recorded["thumbs"] == db.parent / "thumbs"
    assert recorded["calibrate"] is False, "默认不带量具"


def test_review_calibrate_flag_is_forwarded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`--calibrate` 是量具的唯一入口：它必须真的传到 app 工厂。"""
    recorded: dict[str, object] = {}

    def fake_create_app(db_path: Path, thumbs_root: Path, *, calibrate: bool) -> object:
        recorded["calibrate"] = calibrate
        return object()

    monkeypatch.setattr(review, "create_app", fake_create_app)
    monkeypatch.setattr(uvicorn, "run", lambda app, **kwargs: None)

    main(["review", "--db", str(tmp_path / "cull.sqlite"), "--calibrate"])

    assert recorded["calibrate"] is True


@pytest.mark.parametrize(
    ("argv", "kind"),
    [
        (["decide", "--db", "{db}", "--photo", "42", "--drop"], "state"),
        (["scan", "{missing}", "--db", "{db}"], "io"),
        (["decide", "--db", "{db}"], "usage"),
    ],
)
def test_one_guard_maps_known_failures(
    cull: _CULL, tmp_path: Path, argv: list[str], kind: str
) -> None:
    db = tmp_path / "cull.sqlite"
    resolved = [part.format(db=str(db), missing=str(tmp_path / "nope")) for part in argv]

    payload = json_payload(cull([*resolved, "--format", "json"]))

    assert payload["error"]["kind"] == kind
