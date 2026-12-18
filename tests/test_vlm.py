"""Phase 2B VLM 理解单测：拼图、容错解析、分词、增量/视频拼图/暂停续跑。"""

from __future__ import annotations

import io
import sys
from pathlib import Path
from typing import Any

import pytest
from PIL import Image

from cull import index, store, vlm
from cull.hardware import HardwareInfo, resolve_vision_profile
from test_semantic import FakeVideoBackend


def _write_jpeg(path: Path, rgb: tuple[int, int, int], size: tuple[int, int] = (64, 48)) -> None:
    buf = io.BytesIO()
    Image.new("RGB", size, rgb).save(buf, format="JPEG", quality=95)
    path.write_bytes(buf.getvalue())


def test_build_contact_sheet_grid_size_and_empty_cells() -> None:
    frames = [Image.new("RGB", (40, 30), (rgb, 0, 0)) for rgb in (10, 120, 240)]
    sheet = vlm.build_contact_sheet(frames, cols=3, rows=2, tile_size=20)
    assert sheet.size == (60, 40)
    assert sheet.mode == "RGB"
    # 第一格取第 1 帧，第二格取第 2 帧，空位保持深色背景
    assert sheet.getpixel((5, 5))[0] > 0
    assert sheet.getpixel((25, 5))[0] > 100
    assert sheet.getpixel((5, 25)) == (18, 18, 20)
    empty = vlm.build_contact_sheet([], cols=2, rows=2, tile_size=16)
    assert empty.size == (32, 32)


def test_parse_vlm_caption_json_handles_markdown_missing_and_plain_text() -> None:
    fenced = '''```json
    {"summary": "海边日落", "tags": ["海边", "日落", "海边"],
     "scene": "自然", "ocr_text": "禁止游泳"}
    ```'''
    parsed = vlm.parse_vlm_caption_json(fenced)
    assert parsed.summary == "海边日落"
    assert parsed.tags == ("海边", "日落")
    assert parsed.scene == "自然"
    assert parsed.ocr_text == "禁止游泳"

    partial = vlm.parse_vlm_caption_json('{"summary": "一只猫", "tags": "猫，室内"}')
    assert partial.summary == "一只猫"
    assert partial.tags == ("猫", "室内")
    assert partial.scene == ""
    assert partial.ocr_text == ""

    plain = vlm.parse_vlm_caption_json("  一只趴在窗台上的橘猫  ")
    assert plain == vlm.CaptionResult(
        summary="一只趴在窗台上的橘猫", tags=(), scene="", ocr_text=""
    )
    assert vlm.parse_vlm_caption_json("") == vlm.CaptionResult("", (), "", "")


def test_tokenize_for_fts_chinese_ngrams_and_english_tokens() -> None:
    tokens = store.tokenize_for_fts("Hello 星巴克 Coffee2026")
    assert tokens == "hello 星 巴 克 星巴 巴克 coffee2026"
    assert store.tokenize_for_fts("海边 日落").split() == [
        "海",
        "边",
        "海边",
        "日",
        "落",
        "日落",
    ]


class FakeDescriber:
    kind = "fake-vlm/1"

    def __init__(self) -> None:
        self.calls: list[tuple[tuple[int, int], bool, tuple[int, int, int]]] = []

    def is_available(self) -> bool:
        return True

    def describe_image(
        self, image: Image.Image, *, is_contact_sheet: bool = False
    ) -> vlm.CaptionResult:
        pixel = image.convert("RGB").getpixel((0, 0))
        self.calls.append((image.size, is_contact_sheet, pixel))
        if is_contact_sheet:
            return vlm.CaptionResult(
                summary="视频拼图内容",
                tags=("vlog", "街景"),
                scene="街景",
                ocr_text="星巴克",
            )
        return vlm.CaptionResult(
            summary="照片描述",
            tags=("测试",),
            scene="室内",
            ocr_text="",
        )


def test_index_captions_incremental_video_contact_sheet_and_pause_resume(
    tmp_path: Path,
) -> None:
    folder = tmp_path / "album"
    folder.mkdir()
    _write_jpeg(folder / "a.jpg", (240, 10, 10))
    _write_jpeg(folder / "b.jpg", (10, 240, 10))
    (folder / "clip.mov").write_bytes(b"fake-video")
    db_path = tmp_path / "cull.sqlite"
    backend = FakeVideoBackend(
        frames_by_name={
            "clip.mov": [(0, (10, 20, 200)), (2000, (200, 20, 10))],
        }
    )
    scan = index.scan_folder(folder, db_path, video_backend=backend)
    by_name = {Path(p.path).name: p.id for p in scan.photos}

    # 提前放一张缩略图缓存：照片理解应优先读到缓存里的绿色，而非原图红色
    from cull import thumbs

    thumbs_root = tmp_path / "thumbs"
    photo_a = folder / "a.jpg"
    stat = photo_a.stat()
    target = thumbs.cache_target(thumbs_root, photo_a, stat.st_mtime_ns, stat.st_size, 320)
    target.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (320, 240), (10, 240, 10)).save(target, format="JPEG", quality=90)

    describer = FakeDescriber()
    calls = {"n": 0}

    def should_stop() -> bool:
        calls["n"] += 1
        return calls["n"] > 1

    progress: list[tuple[int, int]] = []
    partial = vlm.index_captions(
        db_path,
        describer=describer,
        video_backend=backend,
        thumbs_root=thumbs_root,
        should_stop=should_stop,
        on_progress=lambda done, total: progress.append((done, total)),
    )
    assert partial.available is True
    assert partial.paused is True
    assert partial.photos_total == 2
    assert partial.videos_total == 1
    assert partial.photos_computed == 1
    assert partial.videos_computed == 0
    assert partial.photos_reused == 0
    assert progress[-1] == (1, 3)

    resumed = vlm.index_captions(
        db_path,
        describer=describer,
        video_backend=backend,
        thumbs_root=thumbs_root,
    )
    assert resumed.paused is False
    assert resumed.photos_reused == 1
    assert resumed.photos_computed == 1
    assert resumed.videos_computed == 1
    assert resumed.videos_reused == 0
    assert resumed.unreadable == 0

    # 视频只抽最多 9 帧，并只触发一次拼图推理
    assert backend.keyframe_calls[-1][2] == 9
    contact_calls = [call for call in describer.calls if call[1]]
    assert len(contact_calls) == 1
    assert contact_calls[0][0] == (1008, 1008)
    # 缩略图优先：第一张照片描述时读到缓存绿色
    assert describer.calls[0][0] == (320, 240)
    assert describer.calls[0][2][1] > describer.calls[0][2][0]

    with store.connect(db_path) as db:
        caption = store.get_photo_caption(db, by_name["clip.mov"])
        assert caption is not None
        assert caption.model_kind == "fake-vlm/1"
        assert caption.summary == "视频拼图内容"
        assert caption.tags == ("vlog", "街景")
        assert caption.ocr_text == "星巴克"
        assert store.search_captions_fts(db, "星巴克") == [by_name["clip.mov"]]
        assert store.search_captions_fts(db, "vlog") == [by_name["clip.mov"]]
        stats = store.caption_index_stats(db)
        assert stats.total == 3
        assert stats.indexed == 3

    # 二次增量：零调用
    before = len(describer.calls)
    again = vlm.index_captions(
        db_path, describer=describer, video_backend=backend, thumbs_root=thumbs_root
    )
    assert again.photos_computed == 0
    assert again.photos_reused == 2
    assert again.videos_computed == 0
    assert again.videos_reused == 1
    assert len(describer.calls) == before

    # 换模型 kind 会全部重算
    class OtherDescriber(FakeDescriber):
        kind = "fake-vlm/2"

    other = OtherDescriber()
    recomputed = vlm.index_captions(
        db_path, describer=other, video_backend=backend, thumbs_root=thumbs_root
    )
    assert recomputed.photos_computed == 2
    assert recomputed.videos_computed == 1


def test_index_captions_unavailable_describer_is_safe(tmp_path: Path) -> None:
    db_path = tmp_path / "empty.sqlite"
    store.connect(db_path).close()

    class UnavailableDescriber:
        kind = "none"

        def is_available(self) -> bool:
            return False

        def describe_image(
            self, image: Image.Image, *, is_contact_sheet: bool = False
        ) -> vlm.CaptionResult:
            raise AssertionError("不可用时不应调用推理")

    report = vlm.index_captions(db_path, describer=UnavailableDescriber())
    assert report.available is False
    assert report.reason
    assert report.photos_total == 0


def test_mlx_vlm_describer_and_default_describer_missing_runtime() -> None:
    import cull.vlm as vlm_module

    original = vlm_module._mlx_vlm_installed
    vlm_module._mlx_vlm_installed = lambda: False
    try:
        assert vlm.MlxVlmDescriber("").is_available() is False
        assert vlm.MlxVlmDescriber("qwen2.5-vl-3b-instruct-4bit").is_available() is False

        light = resolve_vision_profile(
            "light",
            hardware=HardwareInfo("Linux", "x86_64", 8 * 1024**3, False),
        )
        assert vlm.default_describer(light) is None
        high = resolve_vision_profile(
            "high",
            hardware=HardwareInfo("Darwin", "arm64", 64 * 1024**3, True),
        )
        assert high.vlm_model_kind is not None
        assert vlm.default_describer(high) is None
    finally:
        vlm_module._mlx_vlm_installed = original


def test_mlx_vlm_requires_local_weights_before_loading(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """依赖已装但本地权重缺失：is_available 为 False，且绝不调用 mlx_vlm.load()。"""
    import types

    loaded_paths: list[str] = []

    class FakeMlxVlm(types.ModuleType):
        def load(self, path: str) -> tuple[object, object]:
            loaded_paths.append(path)
            return object(), object()

    fake_module = FakeMlxVlm("mlx_vlm")
    monkeypatch.setitem(sys.modules, "mlx_vlm", fake_module)
    monkeypatch.setattr(vlm, "_mlx_vlm_installed", lambda: True)
    monkeypatch.setenv("CULL_VLM_MODEL_DIR", str(tmp_path / "missing-model-dir"))

    describer = vlm.MlxVlmDescriber("qwen2.5-vl-7b-instruct-4bit")
    assert describer.is_available() is False
    with pytest.raises(RuntimeError, match=r"本地.*权重"):
        describer.describe_image(Image.new("RGB", (8, 8), (1, 2, 3)))
    assert loaded_paths == []


def test_mlx_vlm_available_with_local_weights_passes_local_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """本地权重目录就绪时 is_available 为 True，并把本地路径传给加载器。"""
    import types

    model_dir = tmp_path / "vlm-model"
    model_dir.mkdir()
    (model_dir / "config.json").write_text("{}", encoding="utf-8")
    (model_dir / "model.safetensors").write_bytes(b"weights")
    loaded_paths: list[str] = []

    class FakeMlxVlm(types.ModuleType):
        def load(self, path: str) -> tuple[object, object]:
            loaded_paths.append(path)
            return object(), object()

        def generate(self, model: Any, processor: Any, prompt: str, **kwargs: Any) -> str:
            return '{"summary":"街角","tags":["咖啡"],"scene":"街景","ocr_text":""}'

    monkeypatch.setitem(sys.modules, "mlx_vlm", FakeMlxVlm("mlx_vlm"))
    monkeypatch.setattr(vlm, "_mlx_vlm_installed", lambda: True)
    monkeypatch.setenv("CULL_VLM_MODEL_DIR", str(model_dir))

    describer = vlm.MlxVlmDescriber("qwen2.5-vl-7b-instruct-4bit")
    assert describer.is_available() is True
    result = describer.describe_image(Image.new("RGB", (8, 8), (1, 2, 3)))
    assert result.summary == "街角"
    assert loaded_paths == [str(model_dir.resolve())]
