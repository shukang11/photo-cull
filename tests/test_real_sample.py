"""真实样本回归（M1 验收 1–5）：换机器没有样本时整文件跳过。

这里断言的是**真实世界**的事实，不是合成夹具：HEIC 能不能进索引、DJI 会不会
被误判截断、连拍会不会被切错。合成夹具永远不会产出我们没预料的形状。
样本 gitignored（约 526MB），ground truth 在 manifest.json。
"""

from __future__ import annotations

import os
import sqlite3
from collections import Counter
from collections.abc import Callable, Sequence
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from cli_harness import CullRun, json_payload
from cull import group, index, scores, signals, store
from cull.review import create_app

REAL = Path(__file__).resolve().parents[1] / "test-photos" / "real-sample"

pytestmark = pytest.mark.skipif(
    not (REAL / "manifest.json").is_file(), reason="真实样本不在盘上（gitignored）"
)


@pytest.fixture(scope="module")
def real_db(tmp_path_factory: pytest.TempPathFactory) -> Path:
    db = tmp_path_factory.mktemp("real-sample") / "m1.sqlite"
    index.scan_folder(REAL, db)
    group.rebuild(db)
    return db


def test_all_still_images_are_indexed_and_the_fake_heic_is_disclosed(
    real_db: Path,
) -> None:
    report = index.scan_folder(REAL, real_db)

    suffixes = Counter(Path(photo.path).suffix.lower() for photo in report.photos)
    assert suffixes[".heic"] == 52, "52 张真 HEIC 必须全部进索引"
    assert suffixes[".jpg"] + suffixes[".jpeg"] == 12, "12 张 jpg/jpeg 必须全部进索引"
    assert [Path(record.path).name for record in report.skipped] == [
        "IMG_0687-9EC2A6.HEIC"
    ], "这个后缀是 .HEIC、内容其实是 QuickTime 的文件应被披露，而不是静默吞掉"
    assert report.skipped[0].reason == "not-an-image"


def test_dji_stills_are_not_misjudged_as_truncated(real_db: Path) -> None:
    report = index.scan_folder(REAL, real_db)

    dji = [
        photo
        for photo in report.photos
        if Path(photo.path).parent.name.startswith("device-dji")
    ]
    assert len(dji) == 5, "DJI 的 4 张连拍 + 1 张独照"
    assert not [
        record for record in report.skipped if "DJI" in record.path
    ], "78bf7bd 的教训：EOI 之后有尾随字节不是截断"


def test_excluded_kinds_are_counted(real_db: Path) -> None:
    report = index.scan_folder(REAL, real_db)

    assert report.excluded.as_payload() == {
        "videos": 0,
        "png": 2,
        "raw": 5,
        "sidecars": 0,
    }


def test_burst_16_is_one_cluster_with_a_14_second_span(real_db: Path) -> None:
    state = store.session_state(real_db)
    clusters = [
        store.group_detail(real_db, entry.summary.id) for entry in state.groups
    ]
    burst = [
        detail
        for detail in clusters
        if detail is not None and any("burst-16" in photo.path for photo in detail.photos)
    ]

    assert len(burst) == 1
    detail = burst[0]
    assert detail is not None
    assert detail.summary.size == 16
    # ground truth 是整秒 14s（Apple asset-map），EXIF 亚秒给出 13.6s；
    # 两者不矛盾，断在秒粒度上。
    assert detail.summary.span_s is not None
    assert round(detail.summary.span_s) == 14
    assert all("front camera" in photo.device_key for photo in detail.photos if photo.device_key)


def test_gap_3_30min_is_never_merged(real_db: Path) -> None:
    state = store.session_state(real_db)
    details = [store.group_detail(real_db, entry.summary.id) for entry in state.groups]

    for detail in details:
        assert detail is not None
        if any("gap-3-30min" in photo.path for photo in detail.photos):
            assert detail.summary.size == 1, f"间隔 3–30 分钟被合并了：{detail.summary}"


def test_front_and_back_cameras_never_share_a_cluster(real_db: Path) -> None:
    state = store.session_state(real_db)
    details = [store.group_detail(real_db, entry.summary.id) for entry in state.groups]

    for detail in details:
        assert detail is not None
        lenses = {photo.device_key for photo in detail.photos}
        assert len(lenses) == 1, f"一簇里混了不同设备/镜头：{lenses}"


def test_dji_has_no_timezone_and_never_pretends_utc(real_db: Path) -> None:
    state = store.session_state(real_db)
    details = [store.group_detail(real_db, entry.summary.id) for entry in state.groups]
    dji = [
        photo
        for detail in details
        if detail is not None
        for photo in detail.photos
        if "DJI" in photo.path
    ]

    assert len(dji) == 5
    for photo in dji:
        assert photo.taken_offset is None, "DJI 实测没有 OffsetTimeOriginal"
        assert photo.taken_at_utc is None, "没有偏移就没有 UTC"
        assert photo.subsec_known is False


def test_every_photo_is_in_exactly_one_cluster(real_db: Path) -> None:
    state = store.session_state(real_db)

    # 52 HEIC + 12 JPG/JPEG = 64 张真照片；live-photo/ 下 3 个 *_3.mov 已绑定为伴生视频
    assert state.total == 64
    assert sum(entry.summary.size for entry in state.groups) == 64


def test_real_sample_feedback_report(
    real_db: Path, cull: Callable[[Sequence[str]], CullRun], tmp_path: Path,
) -> None:
    evidence = os.environ.get("CULL_FEEDBACK_EVIDENCE")
    with TestClient(create_app(real_db, tmp_path / "thumbs")) as client:
        session = client.get("/api/session").json()
        target = next(group for group in session["groups"] if group["size"] > 1)
        route = f"/api/groups/{target['id']}/feedback"
        assert client.post(route, json={"kind": "mismerge"}).status_code == 200
        for expected, name in ((1, "report-marked.json"), (0, "report-undone.json")):
            if not expected:
                assert client.delete(route, params={"kind": "mismerge"}).status_code == 200
            result = cull(["report", "--db", str(real_db), "--format", "json"])
            assert result.exit_code == 0
            data = json_payload(result)["data"]
            assert data["clusters"] == 30 and data["flagged_mismerge"] == expected
            assert data["mismerge_rate"] == expected / 30
            assert data["conditions"]["photos"] == 64 and data["conditions"]["window_s"] == 10
            assert data["companions"]["live-photo"] == 3
            if evidence:
                output = Path(evidence)
                output.mkdir(parents=True, exist_ok=True)
                (output / name).write_text(result.stdout, encoding="utf-8")


# --------------------------------------------------- M2-1：瑕疵信号（真实数字，不是结论）


@pytest.fixture(scope="module")
def scored(real_db: Path) -> scores.RateReport:
    """64 张真照片评一次分。HEIC 解码约 140ms/张，所以整个模块只跑一次。"""
    return scores.run(real_db)


def test_rate_scores_every_real_photo_without_a_threshold_conclusion(
    scored: scores.RateReport, real_db: Path
) -> None:
    assert scored.photos == 64
    assert scored.unreadable == 0, "M1 的坏文件在 scan 阶段就被披露了，不该走到评分"
    assert scored.computed + scored.reused == 64
    for signal in signals.SIGNALS:
        percentiles = scored.distribution[signal].as_payload()
        assert percentiles["median"] is not None, "每张照片三个数值，分布必须能算出来"
    # M5：这里不断言任何切点好坏，只断言"数值落下来了且口径写在 algo 里"。
    with sqlite3.connect(real_db) as db:
        rows = db.execute("SELECT signal, algo, COUNT(*) FROM score GROUP BY signal, algo")
        counts = {row[0]: (row[1], row[2]) for row in rows}
    assert counts == {
        signal: (signals.ALGO[signal], 64) for signal in signals.SIGNALS
    }


def test_a_second_rate_reuses_all_64(scored: scores.RateReport, real_db: Path) -> None:
    assert scored.computed == 64

    again = scores.run(real_db)

    assert (again.computed, again.reused) == (0, 64)
