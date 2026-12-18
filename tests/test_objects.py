"""专用物体标签检测与 COCO 中英文映射单测（零真实权重）。"""

from __future__ import annotations

import io
import sys
import threading
from pathlib import Path
from typing import Any

import pytest
from PIL import Image

from cull import index, objects, store


def _write_jpeg(path: Path, rgb: tuple[int, int, int]) -> None:
    buf = io.BytesIO()
    Image.new("RGB", (32, 32), rgb).save(buf, format="JPEG", quality=95)
    path.write_bytes(buf.getvalue())


class FakeObjectDetector:
    kind = "fake-yolo/1"

    def __init__(self) -> None:
        self.calls = 0

    def is_available(self) -> bool:
        return True

    def detect_objects(
        self, image: Image.Image, *, min_confidence: float = 0.35
    ) -> list[objects.DetectedObject]:
        self.calls += 1
        r, g, _b = image.convert("RGB").getpixel((0, 0))  # type: ignore[misc]
        if r > 200:
            label = "cat"
        elif g > 200:
            label = "dog"
        else:
            label = "car"
        if min_confidence > 0.9:
            return []
        return [
            objects.DetectedObject(
                label=label,
                confidence=0.91,
                bbox=(2.0, 3.0, 20.0, 22.0),
            )
        ]


def test_coco_label_mapping_and_alias_resolution() -> None:
    assert len(objects.COCO_LABEL_ZH) == 80
    expected = {
        "person": "人物",
        "cat": "猫",
        "dog": "狗",
        "car": "汽车",
        "bicycle": "自行车",
        "bird": "鸟",
        "boat": "船",
        "cup": "杯子",
        "bowl": "碗",
        "cake": "蛋糕",
        "pizza": "披萨",
        "chair": "椅子",
        "laptop": "电脑",
        "cell phone": "手机",
    }
    for label, zh in expected.items():
        assert objects.COCO_LABEL_ZH[label] == zh

    assert objects.resolve_object_labels("猫") == ("cat",)
    assert objects.resolve_object_labels("cat") == ("cat",)
    assert objects.resolve_object_labels("猫咪") == ("cat",)
    assert objects.resolve_object_labels("汽车") == ("car",)
    assert objects.resolve_object_labels("laptop") == ("laptop",)
    assert objects.resolve_object_labels("海边 猫") == ("cat",)
    assert objects.resolve_object_labels("完全未知的词") == ()
    assert objects.resolve_object_labels("") == ()


def test_index_objects_incremental_write_and_pause_resume(tmp_path: Path) -> None:
    folder = tmp_path / "objects"
    folder.mkdir()
    _write_jpeg(folder / "cat.jpg", (240, 10, 10))
    _write_jpeg(folder / "dog.jpg", (10, 240, 10))
    _write_jpeg(folder / "car.jpg", (10, 10, 240))
    db_path = tmp_path / "objects.sqlite"
    index.scan_folder(folder, db_path)

    detector = FakeObjectDetector()
    report = objects.index_objects(db_path, detector=detector)
    assert report.available is True
    assert report.photos_total == 3
    assert report.photos_computed == 3
    assert report.photos_reused == 0
    assert report.objects_written == 3

    with store.connect(db_path) as db:
        stats = store.object_index_stats(db)
        assert stats.total == 3
        assert stats.indexed == 3
        assert stats.objects == 3
        assert stats.labels == ("car", "cat", "dog")
        cat_ids = store.search_photos_by_object(db, "猫")
        dog_ids = store.search_photos_by_object(db, "dog")
        assert len(cat_ids) == 1
        assert len(dog_ids) == 1
        matches = store.object_matches_for_photos(db, ["cat"])
        assert matches == {cat_ids[0]: ("猫",)}
        objects_list = store.list_photo_objects(db, cat_ids[0])
        assert len(objects_list) == 1
        assert objects_list[0].label == "cat"
        assert objects_list[0].label_zh == "猫"

    # 增量复用：二次运行不再调用检测器
    detector.calls = 0
    second = objects.index_objects(db_path, detector=detector)
    assert second.photos_reused == 3
    assert second.photos_computed == 0
    assert second.objects_written == 0
    assert detector.calls == 0

    # 暂停续跑：首张完成后暂停，续跑补齐剩余照片
    pause_folder = tmp_path / "pause-objects"
    pause_folder.mkdir()
    for name, rgb in (
        ("p1.jpg", (240, 10, 10)),
        ("p2.jpg", (10, 240, 10)),
        ("p3.jpg", (10, 10, 240)),
    ):
        _write_jpeg(pause_folder / name, rgb)
    pause_db = tmp_path / "pause-objects.sqlite"
    index.scan_folder(pause_folder, pause_db)
    stop_flag = threading.Event()

    def on_progress(done: int, _total: int) -> None:
        if done >= 1:
            stop_flag.set()

    partial = objects.index_objects(
        pause_db,
        detector=FakeObjectDetector(),
        on_progress=on_progress,
        should_stop=stop_flag.is_set,
    )
    assert partial.paused is True
    assert partial.photos_computed == 1
    assert partial.objects_written == 1

    resumed = objects.index_objects(pause_db, detector=FakeObjectDetector())
    assert resumed.paused is False
    assert resumed.photos_reused == 1
    assert resumed.photos_computed == 2
    assert resumed.objects_written == 2
    with store.connect(pause_db) as db:
        assert store.object_index_stats(db).indexed == 3


def test_yolo_detector_missing_is_safely_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(objects, "_ultralytics_installed", lambda: False)
    detector = objects.YoloObjectDetector()
    assert detector.is_available() is False
    assert objects.default_object_detector() is None

    folder = tmp_path / "unavailable-objects"
    folder.mkdir()
    _write_jpeg(folder / "a.jpg", (240, 10, 10))
    db_path = tmp_path / "unavailable-objects.sqlite"
    index.scan_folder(folder, db_path)
    report = objects.index_objects(db_path)
    assert report.available is False
    assert report.reason is not None
    assert report.photos_computed == 0


def test_yolo_requires_local_weights_before_loading(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """依赖已装但本地权重缺失：不可用且绝不调用 YOLO() 触发下载。"""
    import types

    created: list[str] = []

    class FakeYOLO:
        def __init__(self, path: str) -> None:
            created.append(path)

    fake_module = types.ModuleType("ultralytics")
    fake_module.YOLO = FakeYOLO  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "ultralytics", fake_module)
    monkeypatch.setattr(objects, "_ultralytics_installed", lambda: True)
    monkeypatch.setenv("CULL_YOLO_MODEL_DIR", str(tmp_path / "missing-yolo"))

    detector = objects.YoloObjectDetector()
    assert detector.is_available() is False
    with pytest.raises(RuntimeError, match=r"本地.*权重"):
        detector.detect_objects(Image.new("RGB", (8, 8), (1, 2, 3)))
    assert created == []


def test_yolo_available_with_local_weights_passes_local_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """本地 YOLO 权重就绪时放行，并把本地路径传给 YOLO()。"""
    import types

    weights_dir = tmp_path / "yolo-weights"
    weights_dir.mkdir()
    weight_path = weights_dir / "yolo11n.pt"
    weight_path.write_bytes(b"weights")
    created: list[str] = []

    class FakeModel:
        def predict(self, **kwargs: Any) -> list[Any]:
            return []

    class FakeYOLO:
        def __init__(self, path: str) -> None:
            created.append(path)

        def predict(self, **kwargs: Any) -> list[Any]:
            return FakeModel().predict(**kwargs)

    fake_module = types.ModuleType("ultralytics")
    fake_module.YOLO = FakeYOLO  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "ultralytics", fake_module)
    monkeypatch.setattr(objects, "_ultralytics_installed", lambda: True)
    monkeypatch.setenv("CULL_YOLO_MODEL_DIR", str(weights_dir))

    detector = objects.YoloObjectDetector()
    assert detector.is_available() is True
    assert detector.detect_objects(Image.new("RGB", (8, 8), (1, 2, 3))) == []
    assert created == [str(weight_path.resolve())]
