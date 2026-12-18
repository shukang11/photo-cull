"""人物/人脸检测与余弦聚类单测（零真实权重）。"""

from __future__ import annotations

import io
import sys
import threading
from pathlib import Path
from typing import Any

import pytest
from PIL import Image

from cull import index, persons, store


def _write_jpeg(path: Path, rgb: tuple[int, int, int]) -> None:
    buf = io.BytesIO()
    Image.new("RGB", (32, 32), rgb).save(buf, format="JPEG", quality=95)
    path.write_bytes(buf.getvalue())


class FakeFaceDetector:
    kind = "fake-face/1"
    dim = 4

    def __init__(self) -> None:
        self.calls = 0

    def is_available(self) -> bool:
        return True

    def detect_faces(self, image: Image.Image) -> list[persons.DetectedFace]:
        self.calls += 1
        r, g, _b = image.convert("RGB").getpixel((0, 0))  # type: ignore[misc]
        if r > 200:
            vec = [1.0, 0.0, 0.0, 0.0]
        elif g > 200:
            vec = [0.98, 0.02, 0.0, 0.0]
        else:
            vec = [0.0, 1.0, 0.0, 0.0]
        return [
            persons.DetectedFace(
                bbox=(1.0, 2.0, 20.0, 24.0),
                embedding=vec,
                score=0.92,
            )
        ]


def test_index_persons_incremental_clustering_and_named_centroid_preserved(
    tmp_path: Path,
) -> None:
    folder = tmp_path / "faces"
    folder.mkdir()
    _write_jpeg(folder / "a.jpg", (240, 10, 10))
    _write_jpeg(folder / "b.jpg", (10, 240, 10))
    _write_jpeg(folder / "c.jpg", (10, 10, 240))
    db_path = tmp_path / "faces.sqlite"
    index.scan_folder(folder, db_path)

    detector = FakeFaceDetector()
    report = persons.index_persons(db_path, detector=detector)
    assert report.available is True
    assert report.photos_total == 3
    assert report.photos_computed == 3
    assert report.photos_reused == 0
    assert report.faces_written == 3
    assert report.clusters == 2
    assert report.paused is False

    with store.connect(db_path) as db:
        clusters = store.list_person_clusters(db)
        assert len(clusters) == 2
        assert clusters[0].photo_count == 2
        assert clusters[1].photo_count == 1
        named_id = clusters[0].id
        assert clusters[0].cover_photo_id is not None
        renamed = store.rename_person_cluster(db, named_id, " 妈妈 ")
        db.commit()
        assert renamed.name == "妈妈"
        assert store.list_named_persons(db) == ["妈妈"]
        with pytest.raises(LookupError):
            store.rename_person_cluster(db, 9999, "不存在")
        stats = store.person_index_stats(db)
        assert stats.total == 3
        assert stats.indexed == 3
        assert stats.faces == 3
        assert stats.clusters == 2
        assert stats.named_clusters == 1

    # 二次运行增量跳过已检测照片，并保留已命名簇 id 与质心
    second = persons.index_persons(db_path, detector=detector)
    assert second.photos_reused == 3
    assert second.photos_computed == 0
    assert second.faces_written == 0
    assert second.clusters == 2
    with store.connect(db_path) as db:
        clusters = store.list_person_clusters(db)
        named = next(cluster for cluster in clusters if cluster.id == named_id)
        assert named.name == "妈妈"
        assert named.photo_count == 2

    # 新照片与已命名簇质心相似 -> 直接归入已命名簇，不新建簇
    _write_jpeg(folder / "d.jpg", (10, 240, 10))
    index.scan_folder(folder, db_path)
    third = persons.index_persons(db_path, detector=detector)
    assert third.photos_reused == 3
    assert third.photos_computed == 1
    assert third.faces_written == 1
    assert third.clusters == 2
    with store.connect(db_path) as db:
        clusters = store.list_person_clusters(db)
        named = next(cluster for cluster in clusters if cluster.id == named_id)
        assert named.name == "妈妈"
        assert named.photo_count == 3


def test_index_persons_pause_and_resume(tmp_path: Path) -> None:
    folder = tmp_path / "pause-faces"
    folder.mkdir()
    for name, rgb in (
        ("p1.jpg", (240, 10, 10)),
        ("p2.jpg", (10, 240, 10)),
        ("p3.jpg", (10, 10, 240)),
    ):
        _write_jpeg(folder / name, rgb)
    db_path = tmp_path / "pause-faces.sqlite"
    index.scan_folder(folder, db_path)

    stop_flag = threading.Event()

    def on_progress(done: int, _total: int) -> None:
        if done >= 1:
            stop_flag.set()

    partial = persons.index_persons(
        db_path,
        detector=FakeFaceDetector(),
        on_progress=on_progress,
        should_stop=stop_flag.is_set,
    )
    assert partial.paused is True
    assert partial.photos_computed == 1
    assert partial.faces_written == 1

    resumed = persons.index_persons(db_path, detector=FakeFaceDetector())
    assert resumed.paused is False
    assert resumed.photos_reused == 1
    assert resumed.photos_computed == 2
    assert resumed.faces_written == 2
    assert resumed.clusters == 2


def test_insightface_detector_missing_is_safely_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(persons, "_insightface_installed", lambda: False)
    detector = persons.InsightFaceDetector()
    assert detector.is_available() is False
    assert persons.default_face_detector() is None

    folder = tmp_path / "unavailable-faces"
    folder.mkdir()
    _write_jpeg(folder / "a.jpg", (240, 10, 10))
    db_path = tmp_path / "unavailable-faces.sqlite"
    index.scan_folder(folder, db_path)
    report = persons.index_persons(db_path)
    assert report.available is False
    assert report.reason is not None
    assert report.photos_computed == 0


def test_insightface_requires_local_weights_before_loading(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """依赖已装但本地模型目录缺失：不可用且绝不实例化 FaceAnalysis 触发下载。"""
    import types

    created: list[tuple[Any, Any]] = []

    class FakeFaceAnalysis:
        def __init__(self, **kwargs: Any) -> None:
            created.append((kwargs, None))

        def prepare(self, **kwargs: Any) -> None:
            pass

    fake_app_module = types.ModuleType("insightface.app")
    fake_app_module.FaceAnalysis = FakeFaceAnalysis  # type: ignore[attr-defined]
    fake_root = types.ModuleType("insightface")
    monkeypatch.setitem(sys.modules, "insightface", fake_root)
    monkeypatch.setitem(sys.modules, "insightface.app", fake_app_module)
    monkeypatch.setattr(persons, "_insightface_installed", lambda: True)
    monkeypatch.setenv("CULL_INSIGHTFACE_ROOT", str(tmp_path / "missing-insightface"))

    detector = persons.InsightFaceDetector()
    assert detector.is_available() is False
    with pytest.raises(RuntimeError, match=r"本地.*权重"):
        detector.detect_faces(Image.new("RGB", (8, 8), (1, 2, 3)))
    assert created == []


def test_insightface_available_with_local_weights_passes_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """本地 buffalo_l 权重就绪时放行，并把本地 root 传给 FaceAnalysis。"""
    import types

    root = tmp_path / "insightface"
    model_dir = root / "models" / "buffalo_l"
    model_dir.mkdir(parents=True)
    (model_dir / "det_10g.onnx").write_bytes(b"weights")
    created: list[dict[str, Any]] = []

    class FakeApp:
        def prepare(self, **kwargs: Any) -> None:
            pass

        def get(self, image: Any) -> list[Any]:
            return []

    class FakeFaceAnalysis:
        def __init__(self, **kwargs: Any) -> None:
            created.append(kwargs)
            self.app = FakeApp()

        def prepare(self, **kwargs: Any) -> None:
            self.app.prepare(**kwargs)

        def get(self, image: Any) -> list[Any]:
            return self.app.get(image)

    fake_app_module = types.ModuleType("insightface.app")
    fake_app_module.FaceAnalysis = FakeFaceAnalysis  # type: ignore[attr-defined]
    fake_root = types.ModuleType("insightface")
    monkeypatch.setitem(sys.modules, "insightface", fake_root)
    monkeypatch.setitem(sys.modules, "insightface.app", fake_app_module)
    monkeypatch.setattr(persons, "_insightface_installed", lambda: True)
    monkeypatch.setenv("CULL_INSIGHTFACE_ROOT", str(root))

    detector = persons.InsightFaceDetector()
    assert detector.is_available() is True
    assert detector.detect_faces(Image.new("RGB", (8, 8), (1, 2, 3))) == []
    assert created
    assert created[0]["name"] == "buffalo_l"
    assert Path(str(created[0]["root"])) == root.resolve() or str(root) == str(created[0]["root"])
