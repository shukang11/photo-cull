"""全局用户偏好配置与首次交互引导。

设计纪律：
* 配置文件默认落于 ``~/.config/cull/config.json``，支持 ``CULL_CONFIG`` 环境变量覆盖（测试隔离）。
* ``reset`` 只覆写默认值，不调用 ``unlink`` / ``remove``（遵循 P2 静态护栏）。
* 交互向导的所有 I/O、模型状态检测、依赖安装器与下载器均支持注入，单测零网络、零真实子进程（P0）。
"""

from __future__ import annotations

import importlib
import json
import os
import shutil
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Final, TextIO

from cull import cluster, embed, hardware

CONFIG_ENV: Final = "CULL_CONFIG"
DEFAULT_PORT: Final = 8765


@dataclass(frozen=True)
class CullConfig:
    """用户级全局默认配置（可被当前相册 Web 操作或单次 CLI 参数覆盖）。"""

    vision_enabled: bool = True
    default_mode: cluster.GroupMode = "auto"
    port: int = DEFAULT_PORT
    open_browser: bool = True
    time_window: int = 10
    phash_threshold: int = cluster.DEFAULT_PHASH_THRESHOLD
    visual_threshold: float = cluster.DEFAULT_VISUAL_THRESHOLD
    max_group_size: int = cluster.DEFAULT_MAX_GROUP_SIZE
    vision_tier: hardware.VisionTier = "auto"

    def as_payload(self) -> dict[str, object]:
        return {
            "vision_enabled": self.vision_enabled,
            "default_mode": self.default_mode,
            "port": self.port,
            "open_browser": self.open_browser,
            "time_window": self.time_window,
            "phash_threshold": self.phash_threshold,
            "visual_threshold": self.visual_threshold,
            "max_group_size": self.max_group_size,
            "vision_tier": self.vision_tier,
        }


def config_path(override: Path | None = None) -> Path:
    """解析全局配置文件路径（优先显式参数，其次 CULL_CONFIG，最后 ~/.config/cull/config.json）。"""
    if override is not None:
        return override.expanduser()
    env = os.environ.get(CONFIG_ENV)
    if env:
        return Path(env).expanduser()
    return Path.home() / ".config" / "cull" / "config.json"


def exists(path: Path | None = None) -> bool:
    return config_path(path).is_file()


def _coerce_bool(value: object, default: bool) -> bool:
    return value if isinstance(value, bool) else default


def _coerce_int(value: object, default: int, *, low: int, high: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        return default
    return value if low <= value <= high else default


def _coerce_float(value: object, default: float, *, low: float, high: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return default
    val = float(value)
    return val if low <= val <= high else default


def _coerce_mode(value: object, default: cluster.GroupMode) -> cluster.GroupMode:
    if value == "auto":
        return "auto"
    if value == "time":
        return "time"
    if value == "visual":
        return "visual"
    return default


def load(path: Path | None = None) -> CullConfig:
    """读取全局配置；文件缺失或损坏时回退默认值。"""
    target = config_path(path)
    if not target.is_file():
        return CullConfig()
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return CullConfig()
    if not isinstance(raw, dict):
        return CullConfig()

    defaults = CullConfig()
    return CullConfig(
        vision_enabled=_coerce_bool(raw.get("vision_enabled"), defaults.vision_enabled),
        default_mode=_coerce_mode(raw.get("default_mode"), defaults.default_mode),
        port=_coerce_int(raw.get("port"), defaults.port, low=1024, high=65535),
        open_browser=_coerce_bool(raw.get("open_browser"), defaults.open_browser),
        time_window=_coerce_int(raw.get("time_window"), defaults.time_window, low=0, high=3600),
        phash_threshold=_coerce_int(
            raw.get("phash_threshold"), defaults.phash_threshold, low=0, high=64
        ),
        visual_threshold=_coerce_float(
            raw.get("visual_threshold"), defaults.visual_threshold, low=0.0, high=1.0
        ),
        max_group_size=_coerce_int(
            raw.get("max_group_size"), defaults.max_group_size, low=2, high=200
        ),
        vision_tier=hardware.coerce_vision_tier(raw.get("vision_tier"), defaults.vision_tier),
    )


def save(cfg: CullConfig, path: Path | None = None) -> Path:
    """保存全局配置为 UTF-8 JSON。"""
    target = config_path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(cfg.as_payload(), ensure_ascii=False, indent=2) + "\n"
    target.write_text(text, encoding="utf-8")
    return target


def reset(path: Path | None = None) -> CullConfig:
    """重置全局配置为内置默认值（覆写而非删除文件）。"""
    defaults = CullConfig()
    save(defaults, path)
    return defaults


def is_interactive(stdin: TextIO | None = None, stdout: TextIO | None = None) -> bool:
    """判断当前是否处于交互式终端。"""
    in_stream = sys.stdin if stdin is None else stdin
    out_stream = sys.stdout if stdout is None else stdout
    try:
        return bool(in_stream.isatty() and out_stream.isatty())
    except (AttributeError, ValueError):
        return False


def install_vision_extra() -> tuple[bool, str]:
    """尝试通过 uv 同步本地依赖（含 onnxruntime + numpy）。"""
    uv_bin = shutil.which("uv")
    if uv_bin is None:
        return False, "未检测到 uv，请手动安装：uv sync"
    completed = subprocess.run(
        [uv_bin, "sync"],
        check=False,
    )
    importlib.invalidate_caches()
    if completed.returncode != 0:
        return False, "自动安装未成功，可稍后手动运行：uv sync"
    return True, "本地视觉推理引擎安装完成"


def install_video_extra() -> tuple[bool, str]:
    """尝试通过 uv 同步本地依赖（含 imageio-ffmpeg）。"""
    uv_bin = shutil.which("uv")
    if uv_bin is None:
        return False, "未检测到 uv，请手动安装：uv sync"
    completed = subprocess.run(
        [uv_bin, "sync"],
        check=False,
    )
    importlib.invalidate_caches()
    if completed.returncode != 0:
        return False, "自动安装未成功，可稍后手动运行：uv sync"
    return True, "视频支持组件安装完成"


def _ask_line(prompt: str, stdin: TextIO, stdout: TextIO) -> str:
    stdout.write(prompt)
    stdout.flush()
    line = stdin.readline()
    return line.strip()


def _ask_yes_no(prompt: str, *, default: bool, stdin: TextIO, stdout: TextIO) -> bool:
    hint = "[Y/n]" if default else "[y/N]"
    answer = _ask_line(f"{prompt} {hint}: ", stdin, stdout).lower()
    if not answer:
        return default
    if answer in {"y", "yes", "1", "是"}:
        return True
    if answer in {"n", "no", "0", "否"}:
        return False
    return default


def _ensure_vision_ready(
    stdin: TextIO,
    stdout: TextIO,
    *,
    model_status_fn: Callable[[], embed.ModelStatus],
    install_vision_fn: Callable[[], tuple[bool, str]],
    pull_model_fn: Callable[[str], embed.PullResult],
) -> None:
    """用户选择启用画面识别时，按需引导安装依赖并下载本地模型。"""
    status = model_status_fn()
    if not status.vision_installed:
        if _ask_yes_no(
            "首次使用画面识别需安装本地推理组件，是否现在自动安装",
            default=True,
            stdin=stdin,
            stdout=stdout,
        ):
            ok, msg = install_vision_fn()
            stdout.write(f"→ {msg}\n")
            if ok:
                status = model_status_fn()
        else:
            stdout.write("→ 已跳过安装，本次将以轻量模式启动。\n")
            return

    if not status.vision_installed:
        stdout.write("→ 当前先以轻量模式启动，安装完成后下次将自动启用画面识别。\n")
        return

    if not status.weights_present:
        stdout.write("正在下载本地识别模型（仅需一次，完成后完全离线可用）…\n")
        stdout.flush()
        try:
            pulled = pull_model_fn(status.kind)
        except (OSError, ValueError) as exc:
            stdout.write(
                f"→ 模型下载未完成（{exc}），本次先以轻量模式启动，"
                "稍后可运行 `cull model pull` 重试。\n"
            )
            return
        size_mb = pulled.size_bytes / (1024 * 1024)
        stdout.write(f"→ 本地识别模型已就绪（{size_mb:.1f} MB）\n")
    else:
        stdout.write("→ 本地识别模型已就绪。\n")


def run_first_time_setup(
    *,
    path: Path | None = None,
    port_override: int | None = None,
    stdin: TextIO | None = None,
    stdout: TextIO | None = None,
    model_status_fn: Callable[[], embed.ModelStatus] = embed.model_status,
    install_vision_fn: Callable[[], tuple[bool, str]] = install_vision_extra,
    pull_model_fn: Callable[[str], embed.PullResult] = embed.pull_model,
    confirm_launch: bool = True,
) -> CullConfig:
    """首次运行极简引导：核心问一句是否启用本地画面识别，确认端口后自动启动。"""
    in_stream = sys.stdin if stdin is None else stdin
    out_stream = sys.stdout if stdout is None else stdout

    out_stream.write("\n欢迎使用 Cull · 首次启动设置\n")
    vision_enabled = _ask_yes_no(
        "启用本地画面识别？（可按画面自动归组，全程本地运行、不上云）",
        default=True,
        stdin=in_stream,
        stdout=out_stream,
    )

    if vision_enabled:
        _ensure_vision_ready(
            in_stream,
            out_stream,
            model_status_fn=model_status_fn,
            install_vision_fn=install_vision_fn,
            pull_model_fn=pull_model_fn,
        )

    defaults = CullConfig()
    effective_port = defaults.port if port_override is None else port_override
    cfg = replace(defaults, vision_enabled=vision_enabled, port=effective_port)
    save(cfg, path)

    mode_label = (
        "智能模式（含本地画面识别）"
        if cfg.vision_enabled
        else "轻量模式（按拍摄时间与相似图归组）"
    )
    out_stream.write(
        "\n设置已保存\n"
        f"  分组方式：{mode_label}\n"
        f"  服务地址：http://127.0.0.1:{cfg.port}\n"
    )
    if confirm_launch:
        _ask_line("按 Enter 键启动并在浏览器中打开：", in_stream, out_stream)
    return cfg


def run_interactive_config(
    *,
    path: Path | None = None,
    stdin: TextIO | None = None,
    stdout: TextIO | None = None,
    model_status_fn: Callable[[], embed.ModelStatus] = embed.model_status,
    install_vision_fn: Callable[[], tuple[bool, str]] = install_vision_extra,
    pull_model_fn: Callable[[str], embed.PullResult] = embed.pull_model,
) -> CullConfig:
    """``cull config`` 交互式查看并修改全局默认配置。"""
    in_stream = sys.stdin if stdin is None else stdin
    out_stream = sys.stdout if stdout is None else stdout

    current = load(path)
    mode_labels = {"auto": "智能融合", "visual": "按画面相似", "time": "仅按拍摄时间"}
    out_stream.write(f"\nCull 全局设置（{config_path(path)}）\n")
    out_stream.write(
        f"  当前：本地画面识别={'开启' if current.vision_enabled else '关闭'} · "
        f"默认分组={mode_labels[current.default_mode]} · 端口={current.port} · "
        f"自动打开浏览器={'是' if current.open_browser else '否'}\n\n"
    )

    vision_enabled = _ask_yes_no(
        "1. 启用本地画面识别",
        default=current.vision_enabled,
        stdin=in_stream,
        stdout=out_stream,
    )

    mode_prompt = (
        "2. 默认分组方式 [1=智能融合 / 2=按画面相似 / 3=仅按拍摄时间]"
        f"（回车保持 {mode_labels[current.default_mode]}）: "
    )
    raw_mode = _ask_line(mode_prompt, in_stream, out_stream).lower()
    mode_map: dict[str, cluster.GroupMode] = {
        "1": "auto",
        "auto": "auto",
        "2": "visual",
        "visual": "visual",
        "3": "time",
        "time": "time",
    }
    default_mode = mode_map.get(raw_mode, current.default_mode)

    raw_port = _ask_line(
        f"3. 本地服务端口（回车保持 {current.port}）: ", in_stream, out_stream
    )
    port = current.port
    if raw_port.isdigit():
        candidate = int(raw_port)
        if 1024 <= candidate <= 65535:
            port = candidate

    open_browser = _ask_yes_no(
        "4. 启动时自动打开浏览器",
        default=current.open_browser,
        stdin=in_stream,
        stdout=out_stream,
    )

    if vision_enabled:
        _ensure_vision_ready(
            in_stream,
            out_stream,
            model_status_fn=model_status_fn,
            install_vision_fn=install_vision_fn,
            pull_model_fn=pull_model_fn,
        )

    updated = replace(
        current,
        vision_enabled=vision_enabled,
        default_mode=default_mode,
        port=port,
        open_browser=open_browser,
    )
    save(updated, path)
    out_stream.write("\n设置已保存。\n")
    return updated
