"""``cull open`` 一行启动命令与 ``.cull`` 目录自动跳过测试。"""

from __future__ import annotations

import threading
import webbrowser
from collections.abc import Callable, Sequence
from pathlib import Path

import pytest
import uvicorn

from cli_harness import CullRun, json_payload
from cull import cli, review, store
from fixtures.make_library import LibraryManifest

_CULL = Callable[[Sequence[str]], CullRun]


def test_open_defaults_db_under_dot_cull_and_runs_full_pipeline(
    writable_library: LibraryManifest, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = writable_library.library_root / "scene-01"
    recorded: dict[str, object] = {}

    def fake_create_app(db_path: Path, thumbs_root: Path, *, calibrate: bool) -> object:
        recorded["db"] = db_path
        recorded["thumbs"] = thumbs_root
        recorded["calibrate"] = calibrate
        return object()

    def fake_run(app: object, **kwargs: object) -> None:
        recorded["app"] = app
        recorded.update(kwargs)

    monkeypatch.setattr(review, "create_app", fake_create_app)
    monkeypatch.setattr(uvicorn, "run", fake_run)

    code = cli.main(["open", str(folder), "--no-browser"])

    expected_db = folder.resolve() / ".cull" / "cull.sqlite"
    assert code == 0
    assert expected_db.is_file()
    assert recorded["db"] == expected_db
    assert recorded["thumbs"] == expected_db.parent / "thumbs"
    assert recorded["calibrate"] is False
    assert recorded["host"] == "127.0.0.1", "P3：不允许绑 0.0.0.0"
    assert recorded["port"] == 8765

    with store.connect(expected_db) as db:
        photos = db.execute("SELECT COUNT(*) FROM photo WHERE missing_at IS NULL").fetchone()
        groups = db.execute("SELECT COUNT(*) FROM photo_group").fetchone()
        rated = db.execute("SELECT COUNT(DISTINCT photo_id) FROM score").fetchone()

    assert photos is not None and photos[0] == 5
    assert groups is not None and groups[0] == 1
    assert rated is not None and rated[0] == 5


def test_scan_and_open_ignore_dot_cull_directory(
    writable_library: LibraryManifest, cull: _CULL, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = writable_library.library_root / "scene-01"
    dot_cull = folder / ".cull"
    thumbs = dot_cull / "thumbs"
    thumbs.mkdir(parents=True)
    sample = next(folder.glob("*.jpg"))
    (thumbs / "cached.jpg").write_bytes(sample.read_bytes())
    (thumbs / "side.mov").write_bytes(b"not-counted")

    db = dot_cull / "cull.sqlite"
    payload = json_payload(cull(["scan", str(folder), "--db", str(db), "--format", "json"]))

    assert payload["data"]["stats"]["candidates"] == 5
    assert payload["data"]["stats"]["hashed"] == 5
    assert payload["data"]["excluded"] == {"videos": 0, "png": 0, "raw": 0, "sidecars": 0}

    monkeypatch.setattr(review, "create_app", lambda *args, **kwargs: object())
    monkeypatch.setattr(uvicorn, "run", lambda app, **kwargs: None)

    code = cli.main(["open", str(folder), "--no-browser"])
    assert code == 0

    with store.connect(db) as conn:
        photos = conn.execute("SELECT COUNT(*) FROM photo WHERE missing_at IS NULL").fetchone()
    assert photos is not None and photos[0] == 5


def test_open_forwards_custom_db_port_time_window_and_calibrate(
    writable_library: LibraryManifest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = writable_library.library_root / "scene-01"
    custom_db = tmp_path / "nested" / "custom.sqlite"
    recorded: dict[str, object] = {}

    def fake_create_app(db_path: Path, thumbs_root: Path, *, calibrate: bool) -> object:
        recorded["db"] = db_path
        recorded["thumbs"] = thumbs_root
        recorded["calibrate"] = calibrate
        return object()

    def fake_run(app: object, **kwargs: object) -> None:
        recorded.update(kwargs)

    monkeypatch.setattr(review, "create_app", fake_create_app)
    monkeypatch.setattr(uvicorn, "run", fake_run)

    code = cli.main(
        [
            "open",
            str(folder),
            "--db",
            str(custom_db),
            "--port",
            "9123",
            "--time-window",
            "0",
            "--mode",
            "time",
            "--calibrate",
            "--no-browser",
        ]
    )

    assert code == 0
    assert custom_db.is_file()
    assert not (folder / ".cull").exists()
    assert recorded["db"] == custom_db
    assert recorded["thumbs"] == custom_db.parent / "thumbs"
    assert recorded["port"] == 9123
    assert recorded["calibrate"] is True

    with store.connect(custom_db) as db:
        groups = db.execute("SELECT COUNT(*) FROM photo_group").fetchone()
    assert groups is not None and groups[0] == 5


def test_open_schedules_browser_only_when_enabled(
    writable_library: LibraryManifest, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = writable_library.library_root / "scene-01"
    opened_urls: list[str] = []
    cancelled: list[bool] = []

    class FakeTimer:
        def cancel(self) -> None:
            cancelled.append(True)

    def fake_schedule(url: str) -> FakeTimer:
        opened_urls.append(url)
        return FakeTimer()

    monkeypatch.setattr(cli, "_schedule_browser_open", fake_schedule)
    monkeypatch.setattr(review, "create_app", lambda *args, **kwargs: object())
    monkeypatch.setattr(uvicorn, "run", lambda app, **kwargs: None)

    assert cli.main(["open", str(folder), "--no-browser"]) == 0
    assert opened_urls == []
    assert cancelled == []

    assert cli.main(["open", str(folder), "--port", "9001"]) == 0
    assert opened_urls == ["http://127.0.0.1:9001"]
    assert cancelled == [True]


def test_schedule_browser_open_calls_webbrowser_in_background(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    done = threading.Event()
    called_with: list[str] = []

    def fake_open(url: str) -> bool:
        called_with.append(url)
        done.set()
        return True

    monkeypatch.setattr(cli, "_BROWSER_OPEN_DELAY_S", 0.0)
    monkeypatch.setattr(webbrowser, "open", fake_open)

    timer = cli._schedule_browser_open("http://127.0.0.1:8765")
    try:
        assert done.wait(timeout=2.0)
        assert called_with == ["http://127.0.0.1:8765"]
    finally:
        timer.cancel()


def test_open_missing_folder_returns_error_without_creating_dot_cull(
    tmp_path: Path,
) -> None:
    missing = tmp_path / "does-not-exist"

    code = cli.main(["open", str(missing), "--no-browser"])

    assert code == int(cli.ExitCode.ERROR)
    assert not (missing / ".cull").exists()


def test_open_without_folder_starts_launch_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    recorded: dict[str, object] = {}

    def fake_create_app(
        db_path: Path | None, thumbs_root: Path | None, *, calibrate: bool
    ) -> object:
        recorded["db"] = db_path
        recorded["thumbs"] = thumbs_root
        recorded["calibrate"] = calibrate
        return object()

    def fake_run(app: object, **kwargs: object) -> None:
        recorded["app"] = app
        recorded.update(kwargs)

    monkeypatch.setattr(review, "create_app", fake_create_app)
    monkeypatch.setattr(uvicorn, "run", fake_run)

    code = cli.main(["open", "--port", "9012", "--no-browser"])

    assert code == 0
    assert recorded["db"] is None
    assert recorded["thumbs"] is None
    assert recorded["calibrate"] is False
    assert recorded["host"] == "127.0.0.1", "P3：不允许绑 0.0.0.0"
    assert recorded["port"] == 9012


def test_bare_cull_starts_launch_mode_and_schedules_browser(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorded: dict[str, object] = {}
    opened_urls: list[str] = []

    class FakeTimer:
        def cancel(self) -> None:
            recorded["cancelled"] = True

    def fake_schedule(url: str) -> FakeTimer:
        opened_urls.append(url)
        return FakeTimer()

    def fake_create_app(
        db_path: Path | None, thumbs_root: Path | None, *, calibrate: bool
    ) -> object:
        recorded["db"] = db_path
        recorded["thumbs"] = thumbs_root
        recorded["calibrate"] = calibrate
        return object()

    def fake_run(app: object, **kwargs: object) -> None:
        recorded.update(kwargs)

    monkeypatch.setattr(cli, "_schedule_browser_open", fake_schedule)
    monkeypatch.setattr(review, "create_app", fake_create_app)
    monkeypatch.setattr(uvicorn, "run", fake_run)

    code = cli.main([])

    assert code == 0
    assert recorded["db"] is None
    assert recorded["thumbs"] is None
    assert recorded["host"] == "127.0.0.1"
    assert recorded["port"] == 8765
    assert opened_urls == ["http://127.0.0.1:8765"]
    assert recorded["cancelled"] is True
