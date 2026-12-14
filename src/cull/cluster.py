"""切簇：纯函数，不许有 I/O。

``group_photos`` 只回答一个数学问题：给定一批照片事实，按「同设备 + 时间相邻」
怎么切。文件系统、SQLite、EXIF 解析都不在它的词汇里（依赖规则见模块契约
第五节）—— 所以它能被喂假对象，边界条件可以逐条钉死。

``TakenAt`` 也住在这里：它是切簇唯一需要的时间事实（墙钟 + 偏移 + 亚秒），
同时被 ``imaging`` 产出、被 ``group`` 从库里重建。让 ``imaging`` 依赖它、
而不是让 ``cluster`` 依赖 ``imaging``，是为了守住「cluster 不许 import imaging」。
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal

GroupMode = Literal["auto", "time", "visual"]
ClusterReason = Literal["time-window", "no-time", "near-duplicate", "visual-similar"]

DEFAULT_PHASH_THRESHOLD = 8
DEFAULT_PHASH_MAX_TIME_GAP_S = 86400.0
DEFAULT_VISUAL_THRESHOLD = 0.82
DEFAULT_MAX_GROUP_SIZE = 24
DEFAULT_TIME_SPLIT_THRESHOLD = 0.45
DEFAULT_TIME_SPLIT_CROSS_MARGIN = 0.10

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
    """切簇只需要这四个事实；路径、尺寸、哈希都不在词汇里。"""

    id: int
    device_key: DeviceKey
    taken: TakenAt | None
    media_kind: Literal["photo", "video"] = "photo"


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


@dataclass(frozen=True)
class GroupConfig:
    """混合成簇参数：初始阈值均为展示默认值，非标定（M5）。"""

    mode: GroupMode = "auto"
    window_s: int = 10
    max_span_s: int = 60
    phash_threshold: int = DEFAULT_PHASH_THRESHOLD
    phash_max_time_gap_s: float = DEFAULT_PHASH_MAX_TIME_GAP_S
    visual_threshold: float = DEFAULT_VISUAL_THRESHOLD
    max_group_size: int = DEFAULT_MAX_GROUP_SIZE
    time_split_threshold: float | None = DEFAULT_TIME_SPLIT_THRESHOLD
    time_split_cross_margin: float = DEFAULT_TIME_SPLIT_CROSS_MARGIN


def hamming_distance_64(a: int, b: int) -> int:
    """两个 64-bit 感知哈希的汉明距离。"""
    return ((a ^ b) & 0xFFFFFFFFFFFFFFFF).bit_count()


def group_photos_hybrid(
    facts: Iterable[PhotoFact],
    *,
    config: GroupConfig = GroupConfig(),
    phashes: Mapping[int, int] | None = None,
    embeddings: Mapping[int, Sequence[float]] | None = None,
) -> list[Cluster]:
    """三层漏斗成簇：L0 时间窗 + A(pHash 近似副本) + B(视觉质心约束聚类)。

    * ``mode == "time"``：仅跑 L0，保持原有纯时间窗语义。
    * ``mode == "auto"``：L0 先锁定 ``size >= 2`` 的连拍组，不拆不并；
      其余散图依次走 A (pHash) → B (视觉质心)。
    * ``mode == "visual"``：跳过 L0，全量走 A → B。
    """
    fact_list = list(facts)
    if config.mode == "time":
        return group_photos(fact_list, window_s=config.window_s, max_span_s=config.max_span_s)

    max_size = max(2, config.max_group_size)
    fixed_clusters: list[Cluster] = []
    pool: list[PhotoFact] = []

    if config.mode == "auto":
        for cluster in group_photos(
            fact_list, window_s=config.window_s, max_span_s=config.max_span_s
        ):
            if len(cluster.members) >= 2:
                sub_clusters = _split_time_cluster(
                    cluster,
                    embeddings or {},
                    threshold=config.time_split_threshold,
                    cross_margin=config.time_split_cross_margin,
                )
                for sub in sub_clusters:
                    if len(sub.members) >= 2:
                        fixed_clusters.append(sub)
                    else:
                        pool.extend(sub.members)
            else:
                pool.extend(cluster.members)
    else:
        pool = sorted(fact_list, key=lambda item: item.id)

    # L1 pHash 与 L2b 视觉聚类仅作用于静态照片；独立视频跳过视觉聚类直接落回单元素簇。
    photo_pool = [fact for fact in pool if fact.media_kind == "photo"]
    video_pool = [fact for fact in pool if fact.media_kind == "video"]

    # A 阶段：pHash 近似副本（auto 模式下受时间兼容性护栏约束，visual 模式忽略时间）
    phash_max_time_gap_s = config.phash_max_time_gap_s if config.mode == "auto" else None
    dup_clusters, remaining = _cluster_phash(
        photo_pool,
        phashes or {},
        threshold=config.phash_threshold,
        max_size=max_size,
        max_time_gap_s=phash_max_time_gap_s,
    )

    # B 阶段：视觉向量质心约束聚类
    vis_clusters, photo_leftovers = _cluster_visual(
        remaining, embeddings or {}, threshold=config.visual_threshold, max_size=max_size
    )

    # 仍未成组的照片与独立视频退回单张簇
    leftovers = [*photo_leftovers, *video_pool]
    singles = [
        Cluster(reason="no-time" if fact.taken is None else "time-window", members=(fact,))
        for fact in sorted(leftovers, key=lambda item: item.id)
    ]

    result = [*fixed_clusters, *dup_clusters, *vis_clusters, *singles]
    result.sort(key=_cluster_sort_key)
    return result


def _split_time_cluster(
    cluster: Cluster,
    embeddings: Mapping[int, Sequence[float]],
    *,
    threshold: float | None,
    cross_margin: float,
) -> list[Cluster]:
    """按视觉余弦断链拆分时间窗组（L0 换场景防错合）。

    仅在有视觉向量且 ``threshold`` 非 ``None`` 时生效：对时间序相邻照片满足
    ``adj < threshold`` 且左右子段跨段最大余弦 ``< threshold + cross_margin`` 处断链。
    混合组被拆分时，独立视频拆出为单元素簇；无向量或未触发断链时原样返回。
    """
    if threshold is None or not embeddings or len(cluster.members) < 2:
        return [cluster]

    photos = [m for m in cluster.members if m.media_kind == "photo"]
    videos = [m for m in cluster.members if m.media_kind == "video"]
    if len(photos) < 2:
        return [cluster]

    vecs: list[tuple[float, ...] | None] = []
    dim: int | None = None
    valid_count = 0
    for photo in photos:
        raw = embeddings.get(photo.id)
        vec = None if raw is None else _normalize_vec(raw)
        if vec is not None:
            if dim is None:
                dim = len(vec)
            if len(vec) != dim:
                vec = None
            else:
                valid_count += 1
        vecs.append(vec)

    if valid_count < 2:
        return [cluster]

    cross_limit = threshold + cross_margin
    split_points: list[int] = []
    for k in range(1, len(photos)):
        left_v = vecs[k - 1]
        right_v = vecs[k]
        if left_v is None or right_v is None:
            continue
        if _dot(left_v, right_v) >= threshold:
            continue
        cross_max = max(
            _dot(lv, rv)
            for lv in vecs[:k]
            if lv is not None
            for rv in vecs[k:]
            if rv is not None
        )
        if cross_max < cross_limit:
            split_points.append(k)

    if not split_points:
        return [cluster]

    starts = [0, *split_points]
    ends = [*split_points, len(photos)]
    result = [
        Cluster(reason="time-window", members=tuple(photos[s:e]))
        for s, e in zip(starts, ends, strict=True)
    ]
    for video_fact in videos:
        result.append(Cluster(reason="time-window", members=(video_fact,)))
    return result


def _cluster_sort_key(cluster: Cluster) -> tuple[int, str, int]:
    """稳定排序：有时间的簇排在前（按最早时间），无时间的排在后（按最小 id）。"""
    timed = [m.taken.sort_key() for m in cluster.members if m.taken is not None]
    min_id = min(m.id for m in cluster.members)
    if timed:
        return (0, min(timed).isoformat(), min_id)
    return (1, "", min_id)


def _sort_members(members: list[PhotoFact]) -> tuple[PhotoFact, ...]:
    return tuple(
        sorted(
            members,
            key=lambda m: (
                0 if m.taken is not None else 1,
                "" if m.taken is None else m.taken.sort_key().isoformat(),
                m.id,
            ),
        )
    )


def _cluster_phash(
    pool: list[PhotoFact],
    phashes: Mapping[int, int],
    *,
    threshold: int,
    max_size: int,
    max_time_gap_s: float | None = None,
) -> tuple[list[Cluster], list[PhotoFact]]:
    if threshold < 0 or not phashes:
        return [], pool

    hashed = sorted((fact for fact in pool if fact.id in phashes), key=lambda f: f.id)
    unhashed = [fact for fact in pool if fact.id not in phashes]
    if len(hashed) < 2:
        return [], pool

    gap_limit = None if max_time_gap_s is None else timedelta(seconds=max_time_gap_s)
    taken_time: dict[int, datetime | None] = {
        f.id: (None if f.taken is None else f.taken.sort_key()) for f in hashed
    }

    edges: list[tuple[int, int, int]] = []
    for i in range(len(hashed)):
        id_a = hashed[i].id
        hash_a = phashes[id_a]
        time_a = taken_time[id_a]
        for j in range(i + 1, len(hashed)):
            id_b = hashed[j].id
            if gap_limit is not None:
                time_b = taken_time[id_b]
                if (time_a is None) != (time_b is None):
                    continue
                if time_a is not None and time_b is not None and abs(time_a - time_b) > gap_limit:
                    continue
            dist = hamming_distance_64(hash_a, phashes[id_b])
            if dist <= threshold:
                edges.append((dist, id_a, id_b))
    edges.sort()

    parent: dict[int, int] = {f.id: f.id for f in hashed}
    members: dict[int, list[PhotoFact]] = {f.id: [f] for f in hashed}
    span_bounds: dict[int, tuple[datetime, datetime]] = {
        pid: (ts, ts) for pid, ts in taken_time.items() if ts is not None
    }

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for _, id_a, id_b in edges:
        ra, rb = find(id_a), find(id_b)
        if ra == rb:
            continue
        if len(members[ra]) + len(members[rb]) > max_size:
            continue
        if gap_limit is not None and ra in span_bounds and rb in span_bounds:
            lo_a, hi_a = span_bounds[ra]
            lo_b, hi_b = span_bounds[rb]
            if max(hi_a, hi_b) - min(lo_a, lo_b) > gap_limit:
                continue
        if ra > rb:
            ra, rb = rb, ra
        parent[rb] = ra
        members[ra].extend(members.pop(rb))
        if gap_limit is not None and ra in span_bounds and rb in span_bounds:
            lo_a, hi_a = span_bounds[ra]
            lo_b, hi_b = span_bounds.pop(rb)
            span_bounds[ra] = (min(lo_a, lo_b), max(hi_a, hi_b))

    clusters: list[Cluster] = []
    remaining: list[PhotoFact] = list(unhashed)
    for root in sorted(members):
        group = members[root]
        if len(group) >= 2:
            clusters.append(Cluster(reason="near-duplicate", members=_sort_members(group)))
        else:
            remaining.extend(group)
    return clusters, remaining


def _normalize_vec(raw: Sequence[float]) -> tuple[float, ...] | None:
    if not raw:
        return None
    norm = math.sqrt(sum(v * v for v in raw))
    if norm <= 1e-12:
        return None
    inv = 1.0 / norm
    return tuple(v * inv for v in raw)


def _dot(a: Sequence[float], b: Sequence[float]) -> float:
    return sum(x * y for x, y in zip(a, b, strict=True))


def _pairwise_visual_edges(
    ids: list[int],
    vecs: list[tuple[float, ...]],
    threshold: float,
) -> list[tuple[float, int, int]]:
    """计算两两余弦相似度并抽取超过阈值的候选边；若已装 numpy 则走矩阵乘加速。"""
    edges: list[tuple[float, int, int]] = []
    n = len(ids)
    try:
        import numpy as np
    except ImportError:
        for i in range(n):
            vi = vecs[i]
            id_a = ids[i]
            for j in range(i + 1, n):
                sim = _dot(vi, vecs[j])
                if sim >= threshold:
                    edges.append((-sim, id_a, ids[j]))
        edges.sort()
        return edges

    mat = np.asarray(vecs, dtype=np.float32)
    sim_mat = mat @ mat.T
    rows, cols = np.where(np.triu(sim_mat >= threshold, k=1))
    for r, c in zip(rows.tolist(), cols.tolist(), strict=True):
        edges.append((-float(sim_mat[r, c]), ids[r], ids[c]))
    edges.sort()
    return edges


def _cluster_visual(
    pool: list[PhotoFact],
    embeddings: Mapping[int, Sequence[float]],
    *,
    threshold: float,
    max_size: int,
) -> tuple[list[Cluster], list[PhotoFact]]:
    if not embeddings or len(pool) < 2:
        return [], pool

    embedded: list[PhotoFact] = []
    unembedded: list[PhotoFact] = []
    normed: dict[int, tuple[float, ...]] = {}
    dim: int | None = None

    for fact in sorted(pool, key=lambda f: f.id):
        raw = embeddings.get(fact.id)
        vec = None if raw is None else _normalize_vec(raw)
        if vec is None:
            unembedded.append(fact)
            continue
        if dim is None:
            dim = len(vec)
        if len(vec) != dim:
            unembedded.append(fact)
            continue
        embedded.append(fact)
        normed[fact.id] = vec

    if len(embedded) < 2:
        return [], pool

    ids = [f.id for f in embedded]
    vecs = [normed[pid] for pid in ids]
    edges = _pairwise_visual_edges(ids, vecs, threshold)

    parent: dict[int, int] = {f.id: f.id for f in embedded}
    members: dict[int, list[PhotoFact]] = {f.id: [f] for f in embedded}
    sum_vecs: dict[int, list[float]] = {pid: list(normed[pid]) for pid in ids}
    centroids: dict[int, tuple[float, ...]] = {pid: normed[pid] for pid in ids}

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for _, id_a, id_b in edges:
        ra, rb = find(id_a), find(id_b)
        if ra == rb:
            continue
        if len(members[ra]) + len(members[rb]) > max_size:
            continue
        if _dot(centroids[ra], centroids[rb]) < threshold:
            continue
        if ra > rb:
            ra, rb = rb, ra
        parent[rb] = ra
        members[ra].extend(members.pop(rb))
        vec_a = sum_vecs[ra]
        vec_b = sum_vecs.pop(rb)
        merged_sum = [x + y for x, y in zip(vec_a, vec_b, strict=True)]
        sum_vecs[ra] = merged_sum
        centroids.pop(rb)
        merged_centroid = _normalize_vec(merged_sum)
        if merged_centroid is not None:
            centroids[ra] = merged_centroid

    clusters: list[Cluster] = []
    leftovers: list[PhotoFact] = list(unembedded)
    for root in sorted(members):
        group = members[root]
        if len(group) >= 2:
            clusters.append(Cluster(reason="visual-similar", members=_sort_members(group)))
        else:
            leftovers.extend(group)
    return clusters, leftovers


def _members(items: list[tuple[datetime, PhotoFact]]) -> tuple[PhotoFact, ...]:
    return tuple(fact for _, fact in items)
