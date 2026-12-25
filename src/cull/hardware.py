"""多设备视觉性能档位与只读硬件探测（v0.5 Phase 2A）。

* 只读探测平台、架构、总内存与可选 MLX 运行时，不安装依赖、不联网。
* ``VisionProfile`` 把档位（``auto/light/balanced/high``）解析成可观测的执行参数，
  供语义索引、后台 worker 与 Web 状态条统一使用。
* 不 import 任何重运行时（mlx / onnxruntime / torch）：这里只做策略决策。
"""

from __future__ import annotations

import importlib.util
import os
import platform
from dataclasses import dataclass
from typing import Final, Literal, cast

VisionTier = Literal["auto", "light", "balanced", "high"]
ResolvedVisionTier = Literal["light", "balanced", "high"]
SemanticBackend = Literal["mlx", "onnx"]

_VALID_TIERS: Final = ("auto", "light", "balanced", "high")
_GIB: Final = 1024**3
_SIGLIP2_MODEL_KIND: Final = "siglip2-b16-224/1"
_VLM_MODEL_BY_TIER: Final[dict[ResolvedVisionTier, str | None]] = {
    "light": None,
    "balanced": "qwen2.5-vl-3b-instruct-4bit",
    "high": "qwen2.5-vl-7b-instruct-4bit",
}


@dataclass(frozen=True)
class HardwareInfo:
    """只读硬件快照；所有外部探测都收敛在 ``detect_hardware``。"""

    system: str
    machine: str
    memory_bytes: int
    mlx_available: bool

    @property
    def is_apple_silicon(self) -> bool:
        return self.system == "Darwin" and self.machine in {"arm64", "aarch64"}

    @property
    def platform_system(self) -> str:
        return self.system

    @property
    def platform_machine(self) -> str:
        return self.machine

    @property
    def arch(self) -> str:
        return self.machine

    @property
    def mem_bytes(self) -> int:
        return self.memory_bytes


@dataclass(frozen=True)
class VisionProfile:
    """当前生效的视觉性能档位（Phase 2A 执行参数 + 后续阶段模型槽位）。"""

    tier: ResolvedVisionTier
    semantic_backend: SemanticBackend
    semantic_model_kind: str
    vlm_model_kind: str | None
    decode_workers: int
    video_extract_workers: int
    photo_batch_size: int
    video_batch_size: int
    hardware_summary: str

    def as_payload(self) -> dict[str, object]:
        return {
            "tier": self.tier,
            "semantic_backend": self.semantic_backend,
            "semantic_model_kind": self.semantic_model_kind,
            "vlm_model_kind": self.vlm_model_kind,
            "decode_workers": self.decode_workers,
            "video_extract_workers": self.video_extract_workers,
            "photo_batch_size": self.photo_batch_size,
            "video_batch_size": self.video_batch_size,
            "hardware_summary": self.hardware_summary,
        }


def coerce_vision_tier(value: object, default: VisionTier = "auto") -> VisionTier:
    """把配置文件里的任意值归一成合法的视觉档位字面量。"""
    if isinstance(value, str) and value in _VALID_TIERS:
        return cast(VisionTier, value)
    return default


def mlx_available() -> bool:
    """检查当前 Python 环境是否安装了可选 ``mlx`` 包（不导入它）。"""
    try:
        return importlib.util.find_spec("mlx") is not None
    except (ImportError, ModuleNotFoundError, ValueError):
        return False


def _windows_total_memory_bytes() -> int:
    """在 Windows 上通过 Win32 ``GlobalMemoryStatusEx`` 读取物理总内存。"""
    import ctypes

    class _MemoryStatusEx(ctypes.Structure):
        _fields_ = [
            ("dwLength", ctypes.c_ulong),
            ("dwMemoryLoad", ctypes.c_ulong),
            ("ullTotalPhys", ctypes.c_ulonglong),
            ("ullAvailPhys", ctypes.c_ulonglong),
            ("ullTotalPageFile", ctypes.c_ulonglong),
            ("ullAvailPageFile", ctypes.c_ulonglong),
            ("ullTotalVirtual", ctypes.c_ulonglong),
            ("ullAvailVirtual", ctypes.c_ulonglong),
            ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
        ]

    windll = getattr(ctypes, "windll", None)
    if windll is None:
        return 0
    try:
        status = _MemoryStatusEx()
        status.dwLength = ctypes.sizeof(_MemoryStatusEx)
        if not windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
            return 0
        total = int(status.ullTotalPhys)
        return total if total > 0 else 0
    except (AttributeError, OSError, ValueError):
        return 0


def _total_memory_bytes() -> int:
    """读取系统物理总内存（字节）；不支持的平台返回 0。"""
    if platform.system() == "Windows":
        return _windows_total_memory_bytes()
    sysconf = getattr(os, "sysconf", None)
    if sysconf is None:
        return 0
    try:
        pages = int(sysconf("SC_PHYS_PAGES"))
        page_size = int(sysconf("SC_PAGE_SIZE"))
    except (AttributeError, OSError, ValueError):
        return 0
    if pages <= 0 or page_size <= 0:
        return 0
    return pages * page_size


def detect_hardware() -> HardwareInfo:
    """只读探测当前设备平台、架构、总内存与 MLX 可用性。"""
    return HardwareInfo(
        system=platform.system(),
        machine=platform.machine(),
        memory_bytes=_total_memory_bytes(),
        mlx_available=mlx_available(),
    )


def _auto_tier(hardware: HardwareInfo) -> ResolvedVisionTier:
    if not hardware.is_apple_silicon:
        return "light"
    if hardware.memory_bytes < 16 * _GIB:
        return "light"
    if hardware.memory_bytes >= 32 * _GIB:
        return "high"
    return "balanced"


def _normalize_configured_tier(configured_tier: str) -> VisionTier:
    if configured_tier in _VALID_TIERS:
        return cast(VisionTier, configured_tier)
    return "auto"


def _memory_label(memory_bytes: int) -> str:
    if memory_bytes <= 0:
        return "未知内存"
    gib = memory_bytes / _GIB
    if abs(gib - round(gib)) < 0.05:
        return f"{round(gib)}GB"
    return f"{gib:.1f}GB"


def _hardware_summary(hardware: HardwareInfo, backend: SemanticBackend) -> str:
    chip = (
        "Apple Silicon"
        if hardware.is_apple_silicon
        else " ".join(part for part in (hardware.system, hardware.machine) if part) or "Unknown"
    )
    return f"{chip} · {_memory_label(hardware.memory_bytes)} · {backend.upper()}"


def resolve_vision_profile(
    configured_tier: VisionTier | str = "auto",
    *,
    hardware: HardwareInfo | None = None,
) -> VisionProfile:
    """把配置档位与硬件能力解析为具体执行参数。

    ``auto`` 规则：``<16GB`` 或非 Apple Silicon → ``light``；Apple Silicon 且
    ``16–24GB`` → ``balanced``；Apple Silicon 且 ``>=32GB`` → ``high``。
    手动档位覆盖 ``auto`` 推荐，但仍按硬件决定可否使用 MLX。
    """
    hw = detect_hardware() if hardware is None else hardware
    requested = _normalize_configured_tier(configured_tier)
    tier: ResolvedVisionTier = _auto_tier(hw) if requested == "auto" else requested
    backend: SemanticBackend = (
        "mlx" if hw.is_apple_silicon and hw.mlx_available else "onnx"
    )
    workers = {"light": 2, "balanced": 4, "high": 6}[tier]
    batch = {"light": 16, "balanced": 32, "high": 64}[tier] if backend == "mlx" else 16
    return VisionProfile(
        tier=tier,
        semantic_backend=backend,
        semantic_model_kind=_SIGLIP2_MODEL_KIND,
        vlm_model_kind=_VLM_MODEL_BY_TIER[tier],
        decode_workers=workers,
        video_extract_workers=workers,
        photo_batch_size=batch,
        video_batch_size=batch,
        hardware_summary=_hardware_summary(hw, backend),
    )
