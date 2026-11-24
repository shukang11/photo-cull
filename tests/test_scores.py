"""``scores`` 的编排与 DML：缓存判据、切点变化不重算、一致率的口径。

这里断言的是**账本**：谁被重算了、谁被复用了、库里的行有没有被无谓地改。
阈值好不好不在这一层的讨论范围里（M5）。

评分只跑一个场景（5 张）：解码是这些测试里唯一贵的东西，而账本的形状与
照片张数无关；库级的 64 张在真实样本测试里跑。
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from cull import group, index, scores, signals, store
from fixtures.make_library import LibraryManifest

SCENE = "scene-01"
SCENE_SIZE = 5


def _scan(path: Path, folder: Path) -> Path:
    index.scan_folder(folder, path)
    group.rebuild(path)
    return path


def _scene(path: Path, library: LibraryManifest) -> Path:
    return _scan(path, library.library_root / SCENE)


def _scene_files(library: LibraryManifest) -> list[Path]:
    return [photo.path for photo in library.files if photo.relative_path.startswith(SCENE)]


def _reset(path: Path) -> None:
    """把评分状态清回"没跑过 rate"，让每个测试自己从零记账（库与照片都不重扫）。"""
    with sqlite3.connect(path) as connection:
        for table in ("score", "rate_run", "photo_hash", "signal_verdict"):
            connection.execute(f"DELETE FROM {table}")


@pytest.fixture(scope="module")
def db(tmp_path_factory: pytest.TempPathFactory, library: LibraryManifest) -> Path:
    return _scene(tmp_path_factory.mktemp("scores") / "cull.sqlite", library)


@pytest.fixture
def fresh_db(tmp_path: Path, library: LibraryManifest) -> Path:
    return _scene(tmp_path / "cull.sqlite", library)


def _score_rows(path: Path) -> list[tuple[object, ...]]:
    with sqlite3.connect(path) as connection:
        return connection.execute(
            "SELECT photo_id, signal, value, algo, computed_at FROM score"
            " ORDER BY photo_id, signal"
        ).fetchall()


def _rate_runs(path: Path) -> list[tuple[object, ...]]:
    with sqlite3.connect(path) as connection:
        return connection.execute(
            "SELECT algo, cutoffs, photos, computed, reused, unreadable FROM rate_run ORDER BY id"
        ).fetchall()


def test_the_first_run_computes_every_photo_and_records_the_run(db: Path) -> None:
    _reset(db)
    report = scores.run(db)

    assert (report.photos, report.computed, report.reused, report.unreadable) == (
        SCENE_SIZE,
        SCENE_SIZE,
        0,
        0,
    )
    assert len(_score_rows(db)) == SCENE_SIZE * len(signals.SIGNALS)
    runs = _rate_runs(db)
    assert len(runs) == 1
    algo, cutoffs, photos, computed, reused, unreadable = runs[0]
    assert algo == "+".join(signals.ALGO[signal] for signal in signals.SIGNALS)
    assert json.loads(cutoffs) == signals.Cutoffs().as_payload()
    assert (photos, computed, reused, unreadable) == (SCENE_SIZE, SCENE_SIZE, 0, 0)
    assert report.exit_code == index.OK


def test_the_distribution_reports_numbers_not_a_best_cutoff(db: Path) -> None:
    _reset(db)
    report = scores.run(db)
    payload = report.as_payload()

    distribution = payload["distribution"]
    assert isinstance(distribution, dict)
    assert set(distribution) == set(signals.SIGNALS)
    values = [row[2] for row in _score_rows(db) if row[1] == "sharpness"]
    sharpness = distribution["sharpness"]
    assert isinstance(sharpness, dict)
    assert sharpness["min"] == round(min(values), 1)
    assert sharpness["max"] == round(max(values), 1)
    assert set(sharpness) == {"min", "p10", "median", "p90", "max"}
    ordered = [sharpness[key] for key in ("min", "p10", "median", "p90", "max")]
    assert ordered == sorted(ordered)
    text = json.dumps(payload).lower()
    for phrase in ("recommended", "optimal", "best"):
        assert phrase not in text, "只给数，不给最优切点结论"


def test_a_second_run_reuses_everything_and_touches_no_score_row(db: Path) -> None:
    _reset(db)
    scores.run(db)
    before = _score_rows(db)

    report = scores.run(db)

    assert (report.computed, report.reused) == (0, SCENE_SIZE)
    assert _score_rows(db) == before, "缓存命中必须一个字都不改"
    assert len(_rate_runs(db)) == 2, "每次 rate 一行 rate_run，即使一个像素都没算"


def test_changing_the_cutoffs_decodes_nothing_and_writes_only_a_rate_run(db: Path) -> None:
    _reset(db)
    scores.run(db)
    before = _score_rows(db)

    stricter = signals.Cutoffs(sharpness=1.0, highlight_clip=9.0, shadow_clip=9.0)
    report = scores.run(db, cutoffs=stricter)

    assert (report.computed, report.reused) == (0, SCENE_SIZE), "切点只在读时打标签，不该重新解码"
    assert _score_rows(db) == before
    assert json.loads(_rate_runs(db)[-1][1]) == stricter.as_payload()
    params = store.session_state(db).signals
    assert params is not None
    assert params.params.cutoffs == stricter.as_payload()


def test_force_recomputes_every_photo(db: Path) -> None:
    _reset(db)
    scores.run(db)
    report = scores.run(db, force=True)

    assert (report.computed, report.reused) == (SCENE_SIZE, 0)


def test_a_changed_algo_recomputes_the_old_rows(
    db: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _reset(db)
    scores.run(db)
    monkeypatch.setitem(signals.ALGO, "sharpness", "lapvar1024/2")

    report = scores.run(db)

    assert (report.computed, report.reused) == (
        SCENE_SIZE,
        0,
    ), "口径换了，旧数值不能继续冒充新算法"
    algos = {row[3] for row in _score_rows(db) if row[1] == "sharpness"}
    assert algos == {"lapvar1024/2"}


def test_a_file_changed_on_disk_is_recomputed_alone(
    tmp_path: Path, writable_library: LibraryManifest
) -> None:
    path = _scene(tmp_path / "cull.sqlite", writable_library)
    scores.run(path)
    target = _scene_files(writable_library)[0]
    target.write_bytes(target.read_bytes() + b"\x00" * 7)  # 长度与 mtime 都变了

    report = scores.run(path)

    assert (report.computed, report.reused) == (1, SCENE_SIZE - 1)


def test_unreadable_photos_are_counted_and_make_the_run_partial(
    tmp_path: Path, writable_library: LibraryManifest
) -> None:
    path = _scene(tmp_path / "cull.sqlite", writable_library)
    _scene_files(writable_library)[0].unlink()

    report = scores.run(path)

    assert report.photos == SCENE_SIZE
    assert report.unreadable == 1
    assert report.computed + report.reused == SCENE_SIZE - 1
    assert report.exit_code == index.PARTIAL
    assert _rate_runs(path)[-1][5] == 1


def test_the_phash_is_stored_even_though_nothing_reads_it(db: Path) -> None:
    _reset(db)
    scores.run(db)

    with sqlite3.connect(db) as connection:
        rows = connection.execute("SELECT photo_id, phash, algo FROM photo_hash").fetchall()

    assert len(rows) == SCENE_SIZE
    assert {len(row[1]) for row in rows} == {8}
    assert {row[2] for row in rows} == {"phash64/1"}


def test_values_land_with_one_decimal_and_a_known_algo(db: Path) -> None:
    _reset(db)
    scores.run(db)

    for _, signal, value, algo, _ in _score_rows(db):
        assert round(float(value), 1) == float(value)
        assert algo == signals.ALGO[str(signal)]


def test_decoding_never_writes_to_the_photo_files(
    tmp_path: Path, writable_library: LibraryManifest
) -> None:
    path = _scene(tmp_path / "cull.sqlite", writable_library)

    def fingerprint() -> list[tuple[int, int]]:
        return [(target.stat().st_size, target.stat().st_mtime_ns)
                for target in _scene_files(writable_library)]

    before = fingerprint()

    scores.run(path)

    assert fingerprint() == before, "P2：照片文件全程零写入"


def test_an_empty_library_yields_null_percentiles(fresh_db: Path) -> None:
    with sqlite3.connect(fresh_db) as connection:
        connection.execute("DELETE FROM photo")

    report = scores.run(fresh_db)

    assert report.photos == 0
    assert report.distribution["sharpness"].as_payload() == {
        "min": None,
        "p10": None,
        "median": None,
        "p90": None,
        "max": None,
    }


# ------------------------------------------------------------------ 表态与一致率

# 主张 = 已打标的信号。合成夹具在默认切点下**一个都不触发**（这正是保守默认值
# 该有的样子），所以表态测试用一刀把它逼出来：切点调高 ≠ 结论，只是让断言有对象。
_FORCE_CLAIMS = signals.Cutoffs(sharpness=1e6)


@pytest.fixture
def claimed(tmp_path: Path, library: LibraryManifest) -> tuple[Path, tuple[int, ...]]:
    path = _scene(tmp_path / "cull.sqlite", library)
    scores.run(path, cutoffs=_FORCE_CLAIMS)
    state = store.session_state(path).signals
    assert state is not None
    photo_ids = tuple(sorted(state.by_photo))
    assert len(photo_ids) == SCENE_SIZE, "每张照片恰好一个主张（sharpness）"
    return path, photo_ids


def _verdict_rows(path: Path) -> list[tuple[object, ...]]:
    with sqlite3.connect(path) as connection:
        return connection.execute(
            "SELECT id, photo_id, signal, verdict, undone_at FROM signal_verdict ORDER BY id"
        ).fetchall()


def _agreement_of(path: Path, signal: str) -> store.SignalAgreement:
    return next(entry for entry in scores.agreement(path) if entry.signal == signal)


def test_a_verdict_records_the_evidence_it_saw(claimed: tuple[Path, tuple[int, ...]]) -> None:
    path, photo_ids = claimed
    photo_id = photo_ids[0]

    verdict = scores.record_verdict(path, photo_id, "sharpness", "agree")

    value = _score_rows(path)
    seen = next(row[2] for row in value if row[0] == photo_id and row[1] == "sharpness")
    assert verdict.verdict == "agree"
    assert verdict.undone_at is None
    assert verdict.value_at == seen
    assert verdict.algo_at == signals.ALGO["sharpness"]


def test_the_same_verdict_twice_is_one_row_with_one_timestamp(
    claimed: tuple[Path, tuple[int, ...]]
) -> None:
    path, photo_ids = claimed
    photo_id = photo_ids[0]

    first = scores.record_verdict(path, photo_id, "sharpness", "agree")
    again = scores.record_verdict(path, photo_id, "sharpness", "agree")

    assert again.id == first.id
    assert again.at == first.at
    assert len(_verdict_rows(path)) == 1


def test_changing_a_verdict_updates_the_same_row(
    claimed: tuple[Path, tuple[int, ...]]
) -> None:
    path, photo_ids = claimed
    photo_id = photo_ids[0]

    agreed = scores.record_verdict(path, photo_id, "sharpness", "agree")
    changed = scores.record_verdict(path, photo_id, "sharpness", "disagree")

    assert changed.id == agreed.id, "改判是 UPDATE，不是第二条主张"
    assert changed.verdict == "disagree"
    assert len(_verdict_rows(path)) == 1


def test_undo_marks_the_row_and_a_new_verdict_is_a_new_row(
    claimed: tuple[Path, tuple[int, ...]]
) -> None:
    path, photo_ids = claimed
    photo_id = photo_ids[0]

    first = scores.record_verdict(path, photo_id, "sharpness", "agree")
    undone = scores.undo_verdict(path, photo_id, "sharpness")
    again = scores.record_verdict(path, photo_id, "sharpness", "disagree")

    assert undone.id == first.id
    assert undone.undone_at is not None
    assert again.id != first.id
    rows = _verdict_rows(path)
    assert len(rows) == 2
    assert [row[4] is None for row in rows] == [False, True]


def test_undo_without_an_active_verdict_is_an_error(
    claimed: tuple[Path, tuple[int, ...]]
) -> None:
    path, photo_ids = claimed
    photo_id = photo_ids[0]

    with pytest.raises(scores.NoClaimError):
        scores.undo_verdict(path, photo_id, "sharpness")


def test_voting_on_a_signal_without_a_claim_is_refused(fresh_db: Path) -> None:
    scores.run(fresh_db, cutoffs=signals.Cutoffs())
    photo_id = store.session_state(fresh_db).groups[0].photos[0].id

    with pytest.raises(scores.NoClaimError):
        scores.record_verdict(fresh_db, photo_id, "sharpness", "agree")


def test_voting_on_an_unknown_photo_or_signal_is_refused(
    claimed: tuple[Path, tuple[int, ...]]
) -> None:
    path, photo_ids = claimed
    photo_id = photo_ids[0]

    with pytest.raises(scores.UnknownPhotoError):
        scores.record_verdict(path, 99999, "sharpness", "agree")
    with pytest.raises(ValueError):
        scores.record_verdict(path, photo_id, "noise", "agree")
    with pytest.raises(ValueError):
        scores.record_verdict(path, photo_id, "sharpness", "maybe")


def test_agreement_starts_at_null_not_zero(claimed: tuple[Path, tuple[int, ...]]) -> None:
    path, _ = claimed

    for entry in scores.agreement(path):
        assert entry.rate is None, "分母 0 是 null；给 0.0 就是造一个没人同意的比例"
        assert (entry.agree, entry.disagree) == (0, 0)


def test_agreement_is_agree_over_all_votes(claimed: tuple[Path, tuple[int, ...]]) -> None:
    path, photo_ids = claimed

    scores.record_verdict(path, photo_ids[0], "sharpness", "agree")
    scores.record_verdict(path, photo_ids[1], "sharpness", "disagree")
    scores.record_verdict(path, photo_ids[2], "sharpness", "agree")

    sharpness = _agreement_of(path, "sharpness")
    assert (sharpness.agree, sharpness.disagree) == (2, 1)
    assert sharpness.rate == 0.667
    assert sharpness.orphaned == 0


def test_a_claim_that_disappears_orphans_its_verdict_and_leaves_the_rate(
    claimed: tuple[Path, tuple[int, ...]]
) -> None:
    path, photo_ids = claimed
    photo_id, other = photo_ids[0], photo_ids[1]
    scores.record_verdict(path, photo_id, "sharpness", "agree")
    scores.record_verdict(path, other, "sharpness", "agree")

    # 切点回到默认值：合成夹具不再有任何 sharpness 主张。
    scores.run(path, cutoffs=signals.Cutoffs())
    state = store.session_state(path).signals
    assert state is not None

    assert state.counts.orphaned == 2, "主张没了，表态还算在库里，但只报告、不进分子分母"
    assert (state.counts.agree, state.counts.disagree) == (0, 0)
    assert [entry.rate for entry in state.agreement] == [None, None, None]


def test_orphans_are_counted_per_signal(claimed: tuple[Path, tuple[int, ...]]) -> None:
    path, photo_ids = claimed
    photo_id = photo_ids[0]
    scores.record_verdict(path, photo_id, "shadow_clip", "agree") if False else None

    scores.run(path, cutoffs=_FORCE_CLAIMS)
    scores.record_verdict(path, photo_id, "sharpness", "agree")
    scores.run(path, cutoffs=signals.Cutoffs())

    sharpness = _agreement_of(path, "sharpness")
    assert sharpness.orphaned == 1
    assert sharpness.rate is None


def test_a_verdict_never_counts_as_progress(claimed: tuple[Path, tuple[int, ...]]) -> None:
    path, photo_ids = claimed
    photo_id = photo_ids[0]
    before = store.session_state(path).decided

    scores.record_verdict(path, photo_id, "sharpness", "agree")

    assert before == 0
    assert store.session_state(path).decided == 0, "表态不进「已处理 N/M」"
