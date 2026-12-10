"""视觉嵌入编排、模型状态与 CLI 接缝测试（注入 FakeEmbedder，零外部模型依赖）。"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from pathlib import Path

import pytest
from PIL import Image

from cli_harness import CullRun, json_payload
from cull import embed, group, index, store
from fixtures.make_library import LibraryManifest

_CULL = Callable[[Sequence[str]], CullRun]


class _FakeEmbedder:
    kind = "dinov2-small/1"
    dim = 4

    def __init__(self) -> None:
        self.calls = 0

    def encode_batch(self, images: Sequence[Image.Image]) -> list[tuple[float, ...]]:
        self.calls += len(images)
        result: list[tuple[float, ...]] = []
        for img in images:
            # 用左上角像素均值造稳定向量
            r, g, b = img.getpixel((0, 0))[:3]  # type: ignore[index]
            result.append((float(r) + 1.0, float(g) + 1.0, float(b) + 1.0, 1.0))
        return result


def test_embed_library_computes_reuses_and_tracks_unreadable(
    writable_library: LibraryManifest, tmp_path: Path
) -> None:
    folder = writable_library.library_root / "scene-01"
    db = tmp_path / "cull.sqlite"
    index.scan_folder(folder, db)

    fake = _FakeEmbedder()
    first = embed.embed_library(db, embedder=fake, batch_size=2)
    assert first.exit_code == embed.OK
    assert first.photos == 5
    assert first.computed == 5
    assert first.reused == 0
    assert first.unreadable == 0
    assert fake.calls == 5

    # 第二次运行全部增量复用，不调用模型
    second = embed.embed_library(db, embedder=fake, batch_size=2)
    assert second.computed == 0
    assert second.reused == 5
    assert fake.calls == 5

    # 破坏其中一张图，重跑只记 unreadable 并返回 PARTIAL
    target_path = next(folder.glob("*.jpg"))
    target_path.write_bytes(b"not-a-jpeg")
    third = embed.embed_library(db, embedder=fake, batch_size=2)
    assert third.exit_code == embed.PARTIAL
    assert third.unreadable == 1
    assert third.reused == 4


def test_model_status_reports_missing_weights_and_cli_json_is_pure(
    cull: _CULL, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    empty_dir = tmp_path / "models"
    monkeypatch.setenv("CULL_MODEL_DIR", str(empty_dir))

    statuses = embed.list_models()
    assert len(statuses) == 1
    assert statuses[0].kind == embed.DEFAULT_MODEL_KIND
    assert statuses[0].weights_present is False
    assert statuses[0].available is False
    assert statuses[0].reason is not None

    run = cull(["model", "status", "--format", "json"])
    assert run.exit_code == 0
    payload = json_payload(run)
    assert payload["command"] == "model"
    assert len(payload["data"]["models"]) == 1
    assert payload["data"]["models"][0]["weights_present"] is False


def test_cli_group_visual_mode_and_embed_error_when_model_not_ready(
    writable_library: LibraryManifest,
    cull: _CULL,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CULL_MODEL_DIR", str(tmp_path / "no-models"))
    folder = writable_library.library_root / "scene-01"
    db = tmp_path / "cull.sqlite"
    index.scan_folder(folder, db)

    # 未就绪时 cull embed 明确报错退出，不静默联网
    failed = cull(["embed", "--db", str(db), "--format", "json"])
    assert failed.exit_code != 0
    err = json_payload(failed)
    assert "error" in err

    # 注入假向量后，cull group --mode visual 可正常聚成视觉组
    embed.embed_library(db, embedder=_FakeEmbedder())
    run = cull(
        [
            "group",
            "--db",
            str(db),
            "--mode",
            "visual",
            "--visual-threshold",
            "0.5",
            "--max-group-size",
            "10",
            "--format",
            "json",
        ]
    )
    assert run.exit_code == 0
    payload = json_payload(run)
    assert payload["data"]["mode"] == "visual"
    assert payload["data"]["visual_algo"] == "dinov2-small/1"
    assert payload["data"]["visual_similar"] >= 1

    with store.connect(db) as conn:
        assert conn.execute("SELECT COUNT(*) FROM embed_run").fetchone() == (1,)
        assert group.rebuild(db, mode="time").mode == "time"


def test_vision_and_video_are_core_dependencies_and_ort_provider_selection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cull import video

    assert embed.vision_installed() is True
    assert video.is_available() is True

    # macOS 上 DINOv2-small 默认优先 CPU，避开 CoreML 86 分区碎片 4.1× 退化
    assert embed._select_ort_providers(
        ["CoreMLExecutionProvider", "CPUExecutionProvider"],
        kind="dinov2-small/1",
        platform="darwin",
        env_override="",
    ) == ["CPUExecutionProvider"]

    # 环境变量显式覆盖生效
    assert embed._select_ort_providers(
        ["CoreMLExecutionProvider", "CPUExecutionProvider"],
        kind="dinov2-small/1",
        platform="darwin",
        env_override="CoreMLExecutionProvider, CPUExecutionProvider",
    ) == ["CoreMLExecutionProvider", "CPUExecutionProvider"]

    # 非 macOS 仍优先 CUDA
    assert embed._select_ort_providers(
        ["CUDAExecutionProvider", "CPUExecutionProvider"],
        kind="dinov2-small/1",
        platform="linux",
        env_override="",
    ) == ["CUDAExecutionProvider", "CPUExecutionProvider"]

    # 未安装视觉组件时的提示文案指向 uv sync（不再要求 --extra vision）
    monkeypatch.setattr(embed, "vision_installed", lambda: False)
    status = embed.model_status()
    assert status.available is False
    assert status.reason is not None
    assert "uv sync" in status.reason
    assert "--extra vision" not in status.reason
