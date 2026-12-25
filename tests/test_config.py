"""全局配置、首次交互引导、单命令入口与 GET/POST /api/config 测试。"""

from __future__ import annotations

import io
import json
from pathlib import Path

import pytest
import uvicorn
from fastapi.testclient import TestClient

from cull import cli, config, embed, review


def _fake_status(*, installed: bool, present: bool) -> embed.ModelStatus:
    return embed.ModelStatus(
        kind=embed.DEFAULT_MODEL_KIND,
        label="DINOv2-small",
        dim=embed.DEFAULT_MODEL_DIM,
        available=installed and present,
        vision_installed=installed,
        weights_present=present,
        weights_path="/tmp/fake/dinov2-small.onnx",
        reason=None if (installed and present) else "not ready",
    )


def _fake_pull_result() -> embed.PullResult:
    return embed.PullResult(
        kind=embed.DEFAULT_MODEL_KIND,
        weights_path="/tmp/fake/dinov2-small.onnx",
        size_bytes=2 * 1024 * 1024,
        sha256="a" * 64,
    )


def test_config_roundtrip_and_corrupt_fallback(tmp_path: Path) -> None:
    cfg_file = tmp_path / "cull" / "config.json"
    assert not config.exists(cfg_file)
    assert config.load(cfg_file) == config.CullConfig()

    custom = config.CullConfig(
        vision_enabled=False,
        default_mode="visual",
        port=9090,
        open_browser=False,
        time_window=20,
        phash_threshold=6,
        visual_threshold=0.88,
        max_group_size=12,
    )
    config.save(custom, cfg_file)
    assert config.exists(cfg_file)
    assert config.load(cfg_file) == custom

    # reset 覆写回默认配置而非删除文件
    restored = config.reset(cfg_file)
    assert restored == config.CullConfig()
    assert cfg_file.is_file()

    # 损坏 JSON 安全回退默认值
    cfg_file.write_text("{broken json", encoding="utf-8")
    assert config.load(cfg_file) == config.CullConfig()


def test_first_time_setup_declines_vision(tmp_path: Path) -> None:
    cfg_file = tmp_path / "config.json"
    out = io.StringIO()
    pulled: list[str] = []

    cfg = config.run_first_time_setup(
        path=cfg_file,
        stdin=io.StringIO("n\n\n"),
        stdout=out,
        model_status_fn=lambda: _fake_status(installed=False, present=False),
        pull_model_fn=lambda kind: (pulled.append(kind), _fake_pull_result())[1],
    )

    assert cfg.vision_enabled is False
    assert pulled == []
    assert config.load(cfg_file).vision_enabled is False
    text = out.getvalue()
    assert "http://127.0.0.1:8765" in text
    assert "轻量模式" in text


def test_first_time_setup_installs_vision_and_downloads_weights(tmp_path: Path) -> None:
    cfg_file = tmp_path / "config.json"
    out = io.StringIO()
    installed_flag = {"done": False}
    pulled: list[str] = []

    def fake_status() -> embed.ModelStatus:
        return _fake_status(installed=installed_flag["done"], present=False)

    def fake_install() -> tuple[bool, str]:
        installed_flag["done"] = True
        return True, "安装完成"

    def fake_pull(kind: str) -> embed.PullResult:
        pulled.append(kind)
        return _fake_pull_result()

    # 依次输入：启用模型(y) -> 自动安装 vision(y) -> 回车确认启动
    cfg = config.run_first_time_setup(
        path=cfg_file,
        port_override=9123,
        stdin=io.StringIO("y\ny\n\n"),
        stdout=out,
        model_status_fn=fake_status,
        install_vision_fn=fake_install,
        pull_model_fn=fake_pull,
    )

    assert cfg.vision_enabled is True
    assert cfg.port == 9123
    assert installed_flag["done"] is True
    assert pulled == [embed.DEFAULT_MODEL_KIND]
    assert "http://127.0.0.1:9123" in out.getvalue()


def test_interactive_config_updates_preferences(tmp_path: Path) -> None:
    cfg_file = tmp_path / "config.json"
    out = io.StringIO()

    # 1. 关闭视觉模型(n)  2. 模式选 3(time)  3. 端口 9005  4. 自动开浏览器(n)
    updated = config.run_interactive_config(
        path=cfg_file,
        stdin=io.StringIO("n\n3\n9005\nn\n"),
        stdout=out,
        model_status_fn=lambda: _fake_status(installed=True, present=True),
    )

    assert updated.vision_enabled is False
    assert updated.default_mode == "time"
    assert updated.port == 9005
    assert updated.open_browser is False
    assert config.load(cfg_file) == updated


def test_cli_config_show_and_reset_json(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cfg_file = tmp_path / "config.json"
    monkeypatch.setenv(config.CONFIG_ENV, str(cfg_file))

    code = cli.main(["config", "show", "--format", "json"])
    assert code == 0
    doc = json.loads(capsys.readouterr().out)
    assert doc["command"] == "config"
    assert doc["data"]["configured"] is False
    assert doc["data"]["config"]["port"] == 8765

    code = cli.main(["config", "reset", "--format", "json"])
    assert code == 0
    doc2 = json.loads(capsys.readouterr().out)
    assert doc2["data"]["configured"] is True
    assert cfg_file.is_file()


def test_cli_single_command_folder_and_config_precedence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg_file = tmp_path / "config.json"
    monkeypatch.setenv(config.CONFIG_ENV, str(cfg_file))
    config.save(
        config.CullConfig(vision_enabled=False, default_mode="auto", port=9222, open_browser=False),
        cfg_file,
    )

    folder = tmp_path / "photos"
    folder.mkdir()

    seen_ports: list[int] = []
    embed_called = False

    def fake_run(_app: object, *, host: str, port: int, log_level: str) -> None:
        assert host == review.HOST
        assert log_level == "warning"
        seen_ports.append(port)

    def fail_embed(*_args: object, **_kwargs: object) -> object:
        nonlocal embed_called
        embed_called = True
        raise AssertionError("vision_enabled=False 时不应调用 embed")

    monkeypatch.setattr(uvicorn, "run", fake_run)
    monkeypatch.setattr(embed, "embed_library", fail_embed)

    # 省略 open 子命令，直接传目录；读取 config 里的 port=9222 且跳过 embed
    assert cli.main([str(folder)]) == 0
    assert seen_ports == [9222]
    assert embed_called is False

    # CLI 显式 --port 覆盖全局配置
    assert cli.main([str(folder), "--port", "9333"]) == 0
    assert seen_ports == [9222, 9333]


def test_cli_help_groups_primary_and_advanced_commands(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert cli.main(["--help"]) == 0
    out = capsys.readouterr().out
    assert "cull <照片文件夹>" in out
    assert "cull config" in out
    assert "高级 / 脚本命令" in out


def test_http_get_and_post_config_and_workspace_respects_vision_flag(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg_file = tmp_path / "config.json"
    monkeypatch.setenv(config.CONFIG_ENV, str(cfg_file))

    app = review.create_app(None, None, recent_file=tmp_path / "recent.json")
    client = TestClient(app)

    r1 = client.get("/api/config")
    assert r1.status_code == 200
    assert r1.json()["configured"] is False
    assert r1.json()["config"]["vision_enabled"] is True

    r2 = client.post(
        "/api/config",
        json={
            "vision_enabled": False,
            "default_mode": "visual",
            "time_window": 15,
            "visual_threshold": 0.85,
            "max_group_size": 16,
        },
    )
    assert r2.status_code == 200
    body = r2.json()
    assert body["configured"] is True
    assert body["config"]["vision_enabled"] is False
    assert body["config"]["default_mode"] == "visual"
    assert body["config"]["time_window"] == 15
    assert body["config"]["visual_threshold"] == 0.85
    assert body["config"]["max_group_size"] == 16

    # 打开新目录时应遵守 vision_enabled=False（不调用 embed）
    folder = tmp_path / "album"
    folder.mkdir()

    def fail_embed(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("vision_enabled=False 时不应触发 embed")

    monkeypatch.setattr(embed, "embed_library", fail_embed)
    r3 = client.post("/api/workspace/open", json={"folder": str(folder)})
    assert r3.status_code == 200
    assert r3.json()["folder"] == str(folder.resolve())


def test_cli_open_triggers_first_time_setup_once_when_interactive(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg_file = tmp_path / "config.json"
    monkeypatch.setenv(config.CONFIG_ENV, str(cfg_file))

    setup_calls: list[int | None] = []
    seen_ports: list[int] = []

    def fake_setup(*, port_override: int | None = None) -> config.CullConfig:
        setup_calls.append(port_override)
        cfg = config.CullConfig(
            vision_enabled=False,
            port=9444 if port_override is None else port_override,
            open_browser=False,
        )
        config.save(cfg, cfg_file)
        return cfg

    def fake_run(_app: object, *, host: str, port: int, log_level: str) -> None:
        assert host == review.HOST
        assert log_level == "warning"
        seen_ports.append(port)

    monkeypatch.setattr(config, "is_interactive", lambda *_a, **_kw: True)
    monkeypatch.setattr(config, "run_first_time_setup", fake_setup)
    monkeypatch.setattr(uvicorn, "run", fake_run)

    # 第一次运行：无配置 + 交互终端 → 触发首次引导并使用引导保存的端口
    assert cli.main([]) == 0
    assert setup_calls == [None]
    assert seen_ports == [9444]

    # 第二次运行：已有配置 → 不再重复触发首次引导
    assert cli.main([]) == 0
    assert setup_calls == [None]
    assert seen_ports == [9444, 9444]


def test_http_model_setup_installs_pulls_and_enables_vision(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg_file = tmp_path / "config.json"
    monkeypatch.setenv(config.CONFIG_ENV, str(cfg_file))
    config.save(config.CullConfig(vision_enabled=False), cfg_file)

    state = {"installed": False, "present": False}

    def fake_status(*_a: object, **_kw: object) -> embed.ModelStatus:
        return _fake_status(installed=state["installed"], present=state["present"])

    def fake_install() -> tuple[bool, str]:
        state["installed"] = True
        return True, "安装完成"

    def fake_pull(_kind: str) -> embed.PullResult:
        state["present"] = True
        return _fake_pull_result()

    monkeypatch.setattr(embed, "model_status", fake_status)
    monkeypatch.setattr(config, "install_vision_extra", fake_install)
    monkeypatch.setattr(embed, "pull_model", fake_pull)

    app = review.create_app(None, None, recent_file=tmp_path / "recent.json")
    client = TestClient(app)

    res = client.post("/api/model/setup")
    assert res.status_code == 200
    body = res.json()
    assert body["model"]["available"] is True
    assert body["config"]["vision_enabled"] is True
    assert config.load(cfg_file).vision_enabled is True


def test_http_model_setup_returns_503_when_install_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg_file = tmp_path / "config.json"
    monkeypatch.setenv(config.CONFIG_ENV, str(cfg_file))
    config.save(config.CullConfig(vision_enabled=False), cfg_file)

    monkeypatch.setattr(
        embed, "model_status", lambda *_a, **_kw: _fake_status(installed=False, present=False)
    )
    monkeypatch.setattr(config, "install_vision_extra", lambda: (False, "未检测到 uv"))

    app = review.create_app(None, None, recent_file=tmp_path / "recent.json")
    client = TestClient(app)

    res = client.post("/api/model/setup")
    assert res.status_code == 503
    assert "未检测到 uv" in res.json()["detail"]
    assert config.load(cfg_file).vision_enabled is False




def test_vision_profile_auto_and_override(tmp_path: Path) -> None:
    from cull import hardware

    gib = 1024**3

    def hw(system: str, machine: str, mem_gb: int, mlx: bool) -> hardware.HardwareInfo:
        return hardware.HardwareInfo(
            system=system,
            machine=machine,
            memory_bytes=mem_gb * gib,
            mlx_available=mlx,
        )

    # auto 按内存与 Apple Silicon 分档，并在 Apple Silicon + MLX 时选择 mlx 后端
    p8 = hardware.resolve_vision_profile("auto", hardware=hw("Darwin", "arm64", 8, True))
    assert (p8.tier, p8.semantic_backend) == ("light", "mlx")
    assert (p8.decode_workers, p8.video_extract_workers) == (2, 2)
    assert (p8.photo_batch_size, p8.video_batch_size) == (16, 16)
    assert p8.semantic_model_kind == "siglip2-b16-224/1"
    assert p8.vlm_model_kind is None
    assert "MLX" in p8.hardware_summary

    p16 = hardware.resolve_vision_profile("auto", hardware=hw("Darwin", "arm64", 16, True))
    assert (p16.tier, p16.semantic_backend) == ("balanced", "mlx")
    assert (p16.decode_workers, p16.photo_batch_size) == (4, 32)

    p32 = hardware.resolve_vision_profile("auto", hardware=hw("Darwin", "arm64", 32, True))
    assert (p32.tier, p32.semantic_backend) == ("high", "mlx")
    assert (p32.decode_workers, p32.video_extract_workers) == (6, 6)
    assert (p32.photo_batch_size, p32.video_batch_size) == (64, 64)
    assert p32.vlm_model_kind is not None
    assert "32GB" in p32.hardware_summary and "MLX" in p32.hardware_summary

    p16_onnx = hardware.resolve_vision_profile(
        "auto", hardware=hw("Darwin", "arm64", 16, False)
    )
    assert (p16_onnx.tier, p16_onnx.semantic_backend) == ("balanced", "onnx")
    assert (p16_onnx.decode_workers, p16_onnx.photo_batch_size) == (4, 16)
    assert "ONNX" in p16_onnx.hardware_summary

    p_x86 = hardware.resolve_vision_profile("auto", hardware=hw("Darwin", "x86_64", 64, True))
    assert (p_x86.tier, p_x86.semantic_backend) == ("light", "onnx")
    p_linux = hardware.resolve_vision_profile("auto", hardware=hw("Linux", "x86_64", 64, False))
    assert (p_linux.tier, p_linux.semantic_backend) == ("light", "onnx")
    p_win = hardware.resolve_vision_profile("auto", hardware=hw("Windows", "AMD64", 32, False))
    assert (p_win.tier, p_win.semantic_backend) == ("light", "onnx")
    assert "Windows AMD64" in p_win.hardware_summary and "32GB" in p_win.hardware_summary
    detected = hardware.detect_hardware()
    assert detected.memory_bytes > 0

    # 手动覆盖档位：仍按硬件决定 MLX 是否可用
    ov_light = hardware.resolve_vision_profile("light", hardware=hw("Darwin", "arm64", 32, True))
    assert (ov_light.tier, ov_light.semantic_backend) == ("light", "mlx")
    assert (ov_light.decode_workers, ov_light.photo_batch_size) == (2, 16)
    ov_high = hardware.resolve_vision_profile("high", hardware=hw("Darwin", "arm64", 16, False))
    assert (ov_high.tier, ov_high.semantic_backend) == ("high", "onnx")
    assert (ov_high.decode_workers, ov_high.photo_batch_size) == (6, 16)

    # 配置持久化：旧 config.json 缺 vision_tier 时向后兼容为 auto
    cfg_file = tmp_path / "cull" / "config.json"
    cfg_file.parent.mkdir(parents=True)
    cfg_file.write_text(json.dumps({"port": 8765}), encoding="utf-8")
    legacy = config.load(cfg_file)
    assert legacy.vision_tier == "auto"
    assert legacy.as_payload()["vision_tier"] == "auto"

    config.save(
        config.CullConfig(vision_tier="balanced", port=9100, open_browser=False),
        cfg_file,
    )
    assert config.load(cfg_file).vision_tier == "balanced"

    cfg_file.write_text(json.dumps({"vision_tier": "turbo"}), encoding="utf-8")
    assert config.load(cfg_file).vision_tier == "auto"
