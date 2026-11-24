"""切簇的数学（模块契约第四节）：只喂事实对象，不碰文件、不碰库。

边界按参数化钉死：窗口、60s 跨度上限、设备/镜头隔离、同秒亚秒、无时间。
"每张照片恰好出现在一个簇里"是唯一的结构不变量，所有用例都顺带守它。
"""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from cull.cluster import Cluster, PhotoFact, TakenAt, group_photos

_BASE = datetime(2026, 6, 21, 10, 19, 43)


def _fact(
    photo_id: int,
    offset_s: float,
    *,
    device: str = "Apple|iPhone|back",
    subsec: str | None = None,
) -> PhotoFact:
    if offset_s < 0:
        taken: TakenAt | None = None
    else:
        taken = TakenAt(
            local=_BASE + timedelta(seconds=offset_s),
            subsec=subsec,
            subsec_known=subsec is not None,
        )
    return PhotoFact(id=photo_id, device_key=device, taken=taken)


def _ids(cluster: Cluster) -> list[int]:
    return [member.id for member in cluster.members]


@pytest.mark.parametrize(
    ("offsets", "expected"),
    [
        pytest.param([0, 9, 18], [[1, 2, 3]], id="chain-through-window"),
        pytest.param([0, 11], [[1], [2]], id="gap-over-window"),
        pytest.param(
            [0, 10, 20, 30, 40, 50, 60, 70], [[1, 2, 3, 4, 5, 6, 7], [8]], id="max-span-60s"
        ),
        pytest.param([0], [[1]], id="single-photo-is-a-cluster"),
        pytest.param([], [], id="empty-input"),
    ],
)
def test_time_window_grouping(offsets: list[int], expected: list[list[int]]) -> None:
    facts = [_fact(index + 1, offset) for index, offset in enumerate(offsets)]

    clusters = group_photos(facts)

    assert [_ids(cluster) for cluster in clusters] == expected
    assert all(cluster.reason == "time-window" for cluster in clusters)


def test_window_is_a_parameter() -> None:
    facts = [_fact(1, 0), _fact(2, 5)]

    assert [len(c.members) for c in group_photos(facts, window_s=10)] == [2]
    assert [len(c.members) for c in group_photos(facts, window_s=1)] == [1, 1]


def test_different_devices_never_share_a_cluster() -> None:
    facts = [
        _fact(1, 0, device="Apple|iPhone|back"),
        _fact(2, 0, device="DJI|OP-041|"),
        _fact(3, 1, device="Apple|iPhone|back"),
    ]

    clusters = group_photos(facts)

    assert sorted(_ids(cluster) for cluster in clusters) == [[1, 3], [2]]


def test_front_and_back_cameras_never_share_a_cluster() -> None:
    facts = [
        _fact(1, 0, device="Apple|iPhone 17|back camera"),
        _fact(2, 0, device="Apple|iPhone 17|front camera"),
    ]

    clusters = group_photos(facts)

    assert sorted(_ids(cluster) for cluster in clusters) == [[1], [2]]


def test_members_are_sorted_by_subsec_and_input_order_does_not_matter() -> None:
    facts = [
        _fact(3, 0, subsec="834"),
        _fact(1, 0, subsec="121"),
        _fact(2, 0, subsec="502"),
    ]

    clusters = group_photos(list(reversed(facts)))

    assert [_ids(cluster) for cluster in clusters] == [[1, 2, 3]]


def test_untimed_photos_each_get_their_own_cluster() -> None:
    facts = [_fact(1, -1), _fact(2, -1), _fact(3, 0)]

    clusters = group_photos(facts)

    assert [cluster.reason for cluster in clusters] == ["time-window", "no-time", "no-time"]
    assert sorted(_ids(cluster) for cluster in clusters if cluster.reason == "no-time") == [
        [1],
        [2],
    ]


def test_every_photo_lands_in_exactly_one_cluster() -> None:
    facts = [_fact(1, 0), _fact(2, 3), _fact(3, 15), _fact(4, 90), _fact(5, -1)]

    seen = [member.id for cluster in group_photos(facts) for member in cluster.members]

    assert sorted(seen) == [1, 2, 3, 4, 5]
    assert len(seen) == len(set(seen))
