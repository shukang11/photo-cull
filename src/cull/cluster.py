"""切簇：纯函数，不许有 I/O。

``group_photos`` 只回答一个数学问题：给定一批照片事实，按「同设备 + 时间相邻」
怎么切。文件系统、SQLite、EXIF 解析都不在它的词汇里（依赖规则见模块契约
第五节）—— 所以它能被喂假对象，边界条件可以逐条钉死。

``TakenAt`` 也住在这里：它是切簇唯一需要的时间事实（墙钟 + 偏移 + 亚秒），
同时被 ``imaging`` 产出、被 ``group`` 从库里重建。让 ``imaging`` 依赖它、
而不是让 ``cluster`` 依赖 ``imaging``，是为了守住「cluster 不许 import imaging」。
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

# 设备键是 ``Make|Model|LensModel[|Serial]`` 的字符串：M1 不拆开比较，
# 只要求"不同设备/不同镜头绝不相等"。原样保留空段（缺镜头就是空段），
# 这样"有镜头"与"没镜头"不会被拼成同一个键。
DeviceKey = str


@dataclass(frozen=True)
class TakenAt:
    """EXIF 写下的墙钟时间，加两条独立事实：时区偏移与亚秒。

    ``utc`` 是派生值：没有偏移就没有 UTC，绝不假设 +08:00（DJI 实测没有偏移）。
    ``subsec_known=False`` 表示"这条时间戳没有亚秒"，排序时按 ``.0`` 处理 ——
    但"不知道"是一个要保留的事实，不能抹成零。
    """

    local: datetime
    offset: str | None = None
    subsec: str | None = None
    subsec_known: bool = False

    @classmethod
    def from_stored(
        cls,
        local: str | None,
        offset: str | None,
        subsec: str | None,
        subsec_known: bool,
    ) -> TakenAt | None:
        """从库里那五列原样重建。``local`` 为空表示这张照片没有时间。"""
        if local is None:
            return None
        return cls(
            local=datetime.fromisoformat(local),
            offset=offset,
            subsec=subsec,
            subsec_known=subsec_known,
        )

    def sort_key(self) -> datetime:
        """同一秒内的先后靠亚秒分；没有亚秒的按 .0 排在最前。"""
        return self.local + timedelta(microseconds=_subsec_microseconds(self.subsec))

    @property
    def utc(self) -> datetime | None:
        if self.offset is None:
            return None
        zone = datetime.strptime(self.offset, "%z").tzinfo
        if zone is None:
            return None
        return self.local.replace(tzinfo=zone).astimezone(UTC)


def _subsec_microseconds(subsec: str | None) -> int:
    if subsec is None or not subsec.isdigit():
        return 0
    return int((subsec + "000000")[:6])


@dataclass(frozen=True)
class PhotoFact:
    """切簇只需要这三个事实；路径、尺寸、哈希都不在词汇里。"""

    id: int
    device_key: DeviceKey
    taken: TakenAt | None


@dataclass(frozen=True)
class Cluster:
    """一簇照片。``reason`` 只区分"按时间窗"与"没有时间"。"""

    reason: str
    members: tuple[PhotoFact, ...]


def group_photos(
    facts: Iterable[PhotoFact], *, window_s: int = 10, max_span_s: int = 60
) -> list[Cluster]:
    """按「同设备 + 时间相邻」切簇：链式连接，且一簇总跨度不超过 ``max_span_s``。

    链式（相邻间隔 ≤ window）而不是"都靠近簇首"：真实连拍逐秒推进，用簇首
    距离会在第 11 秒把连拍腰斩。跨度上限是防漂移的另一条闸：每 9 秒一张、
    连拍一小时，链式会全部连起来，上限把它切断。
    """
    timed: dict[DeviceKey, list[tuple[datetime, PhotoFact]]] = {}
    untimed: list[PhotoFact] = []
    for fact in facts:
        if fact.taken is None:
            untimed.append(fact)
        else:
            timed.setdefault(fact.device_key, []).append((fact.taken.sort_key(), fact))

    clusters: list[Cluster] = []
    for device_key in sorted(timed):
        ordered = sorted(timed[device_key], key=lambda item: (item[0], item[1].id))
        clusters.extend(_slice_device(ordered, window_s=window_s, max_span_s=max_span_s))

    for fact in sorted(untimed, key=lambda item: item.id):
        clusters.append(Cluster(reason="no-time", members=(fact,)))
    return clusters


def _slice_device(
    ordered: list[tuple[datetime, PhotoFact]], *, window_s: int, max_span_s: int
) -> list[Cluster]:
    window = timedelta(seconds=window_s)
    span_cap = timedelta(seconds=max_span_s)
    clusters: list[Cluster] = []
    current: list[tuple[datetime, PhotoFact]] = []
    for item in ordered:
        if current:
            gap = item[0] - current[-1][0]
            span = item[0] - current[0][0]
            if gap > window or span > span_cap:
                clusters.append(Cluster(reason="time-window", members=_members(current)))
                current = []
        current.append(item)
    if current:
        clusters.append(Cluster(reason="time-window", members=_members(current)))
    return clusters


def _members(items: list[tuple[datetime, PhotoFact]]) -> tuple[PhotoFact, ...]:
    return tuple(fact for _, fact in items)
