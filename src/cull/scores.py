"""评分编排：谁要重算、写哪些行、一致率怎么算。

形状照 ``decisions.py`` / ``marks.py``：域模块持有 DML，web 层只调函数。
本模块是 ``score`` / ``signal_verdict`` / ``photo_hash`` / ``rate_run`` 的**唯一**写者。

三条纪律（m2-plan §4.2 / §4.6）：

* **切点不落进 score 行**：``rate_run.cutoffs`` 是切点的唯一来源，``tag`` 读时算，
  所以"只改切点的那次 rate"一个像素都不重算（``computed == 0``）。
* **缓存判据是 (size, mtime_ns, algo)**：``score`` 表没有 stat 列（§4.5 的 DDL 冻结），
  所以 stat 的一维由 ``photo.size`` / ``photo.mtime_ns`` 与盘上现状比对表达，
  "文件被重新索引过"由 ``score.computed_at >= photo.indexed_at`` 表达
  （见 module-boundaries §九的实现回写）。
* **读不出的照片只记账**：计入 ``unreadable``，退出码 ``PARTIAL``，不静默跳过。
"""

from __future__ import annotations

import json
import math
import sqlite3
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Final

from cull import imaging, signals, store

PHASH_ALGO: Final = "phash64/1"
VERDICTS: Final = ("agree", "disagree")

OK: Final = 0
PARTIAL: Final = 1

_DECIMALS = 1


class UnknownPhotoError(LookupError):
    """库里没有这张照片。"""


class NoClaimError(LookupError):
    """这张照片的这个信号当前没有主张（不能表态）或没有生效表态（不能撤销）。"""


@dataclass(frozen=True)
class Percentiles:
    """只给数，不给"最优切点"—— 这是 M5 允许的最大信息量。"""

    min: float | None
    p10: float | None
    median: float | None
    p90: float | None
    max: float | None

    def as_payload(self) -> dict[str, float | None]:
        return {
            "min": self.min,
            "p10": self.p10,
            "median": self.median,
            "p90": self.p90,
            "max": self.max,
        }


@dataclass(frozen=True)
class RateReport:
    scored_at: str
    algo: str
    cutoffs: signals.Cutoffs
    photos: int
    computed: int
    reused: int
    unreadable: int
    distribution: dict[str, Percentiles]

    def as_payload(self) -> dict[str, object]:
        return {
            "scored_at": self.scored_at,
            "algo": self.algo,
            "cutoffs": self.cutoffs.as_payload(),
            "photos": self.photos,
            "computed": self.computed,
            "reused": self.reused,
            "unreadable": self.unreadable,
            "distribution": {
                signal: percentiles.as_payload()
                for signal, percentiles in self.distribution.items()
            },
        }

    @property
    def exit_code(self) -> int:
        """读不出的照片 = 部分完成；与 ``scan`` 的 ``skipped`` 同一语义。"""
        return PARTIAL if self.unreadable else OK


@dataclass(frozen=True)
class SignalVerdict:
    id: int
    photo_id: int
    signal: str
    verdict: str
    value_at: float
    algo_at: str
    at: str
    undone_at: str | None

    def as_payload(self) -> dict[str, object]:
        return {
            "id": self.id,
            "photo_id": self.photo_id,
            "signal": self.signal,
            "verdict": self.verdict,
            "value_at": self.value_at,
            "algo_at": self.algo_at,
            "at": self.at,
            "undone_at": self.undone_at,
        }


def run(
    db_path: Path,
    *,
    force: bool = False,
    cutoffs: signals.Cutoffs | None = None,
    on_progress: Callable[[int, int], None] | None = None,
) -> RateReport:
    """算一遍库里的照片；命中缓存的不重算，切点变了也不重算。"""
    database = db_path.resolve()
    active = signals.Cutoffs() if cutoffs is None else cutoffs
    algo_signature = "+".join(signals.ALGO[signal] for signal in signals.SIGNALS)
    now = _now()
    computed = 0
    reused = 0
    unreadable = 0

    with store.connect(database) as db:
        photos = db.execute(
            "SELECT id, path, size, mtime_ns, indexed_at FROM photo"
            " WHERE missing_at IS NULL AND media_kind = 'photo' ORDER BY id"
        ).fetchall()
        total = len(photos)
        for done, (photo_id, path, size, mtime_ns, indexed_at) in enumerate(photos, start=1):
            target = Path(path)
            if not force and _is_current(db, photo_id, target, size, mtime_ns, indexed_at):
                reused += 1
                if on_progress is not None:
                    on_progress(done, total)
                continue
            try:
                measured, digest = _measure_file(target)
            except (imaging.UnreadableImageError, OSError):
                unreadable += 1
                if on_progress is not None:
                    on_progress(done, total)
                continue
            _write_scores(db, photo_id, measured, digest, now)
            computed += 1
            if on_progress is not None:
                on_progress(done, total)
        distribution = _distribution(db)
        db.execute(
            "INSERT INTO rate_run (scored_at, algo, cutoffs, photos, computed, reused, unreadable)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                now,
                algo_signature,
                json.dumps(active.as_payload(), sort_keys=True),
                len(photos),
                computed,
                reused,
                unreadable,
            ),
        )

    return RateReport(
        scored_at=now,
        algo=algo_signature,
        cutoffs=active,
        photos=len(photos),
        computed=computed,
        reused=reused,
        unreadable=unreadable,
        distribution=distribution,
    )


def agreement(db_path: Path) -> tuple[store.SignalAgreement, ...]:
    """按信号分开的一致率（精确率）；分母 0 时 ``rate is None``，不是 0.0。"""
    with store.connect(db_path.resolve()) as db:
        state = store.signal_state(db)
    return () if state is None else state.agreement


def record_verdict(db_path: Path, photo_id: int, signal: str, verdict: str) -> SignalVerdict:
    """对**已打标的主张**表态；改判是同一行 UPDATE，重复提交幂等。"""
    _validate_verdict(signal, verdict)
    with store.connect(db_path.resolve()) as db:
        # 检查主张与写入共用写事务，避免并发各自读到旧状态。
        db.execute("BEGIN IMMEDIATE")
        if not store.photo_exists(db, photo_id):
            msg = f"库里没有 id={photo_id} 的照片"
            raise UnknownPhotoError(msg)
        claim = _claim_of(db, photo_id, signal)
        if claim is None:
            msg = f"照片 {photo_id} 的 {signal} 当前没有主张，无从表态"
            raise NoClaimError(msg)
        value_at, algo_at = claim
        row = db.execute(
            "INSERT INTO signal_verdict (photo_id, signal, verdict, value_at, algo_at, at)"
            " VALUES (?, ?, ?, ?, ?, ?)"
            " ON CONFLICT(photo_id, signal) WHERE undone_at IS NULL"
            " DO UPDATE SET verdict = excluded.verdict,"
            "  value_at = excluded.value_at,"
            "  algo_at = excluded.algo_at,"
            "  at = CASE WHEN signal_verdict.verdict = excluded.verdict"
            "           THEN signal_verdict.at ELSE excluded.at END"
            " RETURNING id, photo_id, signal, verdict, value_at, algo_at, at, undone_at",
            (photo_id, signal, verdict, value_at, algo_at, _now()),
        ).fetchone()
    if row is None:
        msg = "写入 signal_verdict 失败"
        raise RuntimeError(msg)
    return _verdict_from_row(row)


def undo_verdict(db_path: Path, photo_id: int, signal: str) -> SignalVerdict:
    """撤销就地在原行打戳；没有生效表态就是错误，不静默成功。"""
    if signal not in signals.SIGNALS:
        msg = f"未知信号 {signal!r}，只能是 {signals.SIGNALS}"
        raise ValueError(msg)
    with store.connect(db_path.resolve()) as db:
        row = db.execute(
            "UPDATE signal_verdict SET undone_at = ?"
            " WHERE photo_id = ? AND signal = ? AND undone_at IS NULL"
            " RETURNING id, photo_id, signal, verdict, value_at, algo_at, at, undone_at",
            (_now(), photo_id, signal),
        ).fetchone()
    if row is None:
        msg = f"照片 {photo_id} 的 {signal} 没有生效中的表态"
        raise NoClaimError(msg)
    return _verdict_from_row(row)


def _validate_verdict(signal: str, verdict: str) -> None:
    if signal not in signals.SIGNALS:
        msg = f"未知信号 {signal!r}，只能是 {signals.SIGNALS}"
        raise ValueError(msg)
    if verdict not in VERDICTS:
        msg = f"未知表态 {verdict!r}，只能是 {VERDICTS}"
        raise ValueError(msg)


def _claim_of(
    db: sqlite3.Connection, photo_id: int, signal: str
) -> tuple[float, str] | None:
    """当前主张 = 同 algo 的 score 行 + 当前切点下 `tag != ok`。"""
    state = store.signal_state(db)
    if state is None:
        return None
    for flag in state.by_photo.get(photo_id, ()):
        if flag.signal == signal:
            score = db.execute(
                "SELECT value, algo FROM score WHERE photo_id = ? AND signal = ?",
                (photo_id, signal),
            ).fetchone()
            if score is None:
                return None
            return float(score[0]), str(score[1])
    return None


def _is_current(
    db: sqlite3.Connection,
    photo_id: int,
    path: Path,
    size: int,
    mtime_ns: int,
    indexed_at: str,
) -> bool:
    """缓存判据 (size, mtime_ns, algo)：三条都成立才复用。"""
    rows = db.execute(
        "SELECT signal, algo, computed_at FROM score WHERE photo_id = ?", (photo_id,)
    ).fetchall()
    if len(rows) != len(signals.SIGNALS):
        return False
    for signal, algo, computed_at in rows:
        if algo != signals.ALGO.get(str(signal)):
            return False
        if str(computed_at) < str(indexed_at):
            return False  # 照片被重新索引过 → 旧数值不再对应这个文件
    try:
        stat = path.stat()
    except OSError:
        return False
    return stat.st_size == size and stat.st_mtime_ns == mtime_ns


def _measure_file(path: Path) -> tuple[signals.Measurements, bytes]:
    """一次解码算完三样 + 一条 pHash。"""
    with imaging.open_normalized(path) as image:
        return signals.measure(image), signals.phash(image)


def _write_scores(
    db: sqlite3.Connection,
    photo_id: int,
    measured: signals.Measurements,
    digest: bytes,
    computed_at: str,
) -> None:
    for signal in signals.SIGNALS:
        db.execute(
            "INSERT INTO score (photo_id, signal, value, algo, computed_at)"
            " VALUES (?, ?, ?, ?, ?)"
            " ON CONFLICT(photo_id, signal) DO UPDATE SET"
            "  value = excluded.value, algo = excluded.algo,"
            "  computed_at = excluded.computed_at",
            (
                photo_id,
                signal,
                round(getattr(measured, signal), _DECIMALS),
                signals.ALGO[signal],
                computed_at,
            ),
        )
    db.execute(
        "INSERT INTO photo_hash (photo_id, phash, algo, computed_at) VALUES (?, ?, ?, ?)"
        " ON CONFLICT(photo_id) DO UPDATE SET"
        "  phash = excluded.phash, algo = excluded.algo, computed_at = excluded.computed_at",
        (photo_id, digest, PHASH_ALGO, computed_at),
    )


def _distribution(db: sqlite3.Connection) -> dict[str, Percentiles]:
    buckets: dict[str, list[float]] = {signal: [] for signal in signals.SIGNALS}
    for signal, value in db.execute("SELECT signal, value FROM score"):
        buckets.setdefault(str(signal), []).append(float(value))
    return {
        signal: _percentiles(buckets.get(signal, [])) for signal in signals.SIGNALS
    }


def _percentiles(values: Sequence[float]) -> Percentiles:
    if not values:
        return Percentiles(None, None, None, None, None)
    ordered = sorted(values)
    return Percentiles(
        min=round(ordered[0], _DECIMALS),
        p10=round(_quantile(ordered, 0.10), _DECIMALS),
        median=round(_quantile(ordered, 0.50), _DECIMALS),
        p90=round(_quantile(ordered, 0.90), _DECIMALS),
        max=round(ordered[-1], _DECIMALS),
    )


def _quantile(ordered: Sequence[float], fraction: float) -> float:
    """线性插值分位数；不引入 statistics/numpy，口径写在这里。"""
    position = (len(ordered) - 1) * fraction
    low = math.floor(position)
    high = min(low + 1, len(ordered) - 1)
    weight = position - low
    return ordered[low] * (1 - weight) + ordered[high] * weight


def _verdict_from_row(row: tuple[object, ...]) -> SignalVerdict:
    return SignalVerdict(
        id=int(row[0]),  # type: ignore[call-overload]
        photo_id=int(row[1]),  # type: ignore[call-overload]
        signal=str(row[2]),
        verdict=str(row[3]),
        value_at=float(row[4]),  # type: ignore[arg-type]
        algo_at=str(row[5]),
        at=str(row[6]),
        undone_at=None if row[7] is None else str(row[7]),
    )


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")
