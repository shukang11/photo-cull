"""离线地点反查与场地管理（``cull.places``）单元测试。"""

from __future__ import annotations

import math
import sqlite3
from pathlib import Path

import piexif
import pytest
from PIL import Image

from cull import places, store

_PHOTO_PLACE_DDL = """
CREATE TABLE IF NOT EXISTS photo_place (
    photo_id    INTEGER PRIMARY KEY REFERENCES photo(id),
    lat         REAL,
    lon         REAL,
    place_name  TEXT    NOT NULL,
    source      TEXT    NOT NULL CHECK (source IN ('gps', 'folder', 'manual')),
    updated_at  TEXT    NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_photo_place_name
    ON photo_place (place_name);
"""


def _open_test_db(tmp_path: Path) -> tuple[Path, sqlite3.Connection]:
    db_path = tmp_path / "places-test.db"
    db = store.connect(db_path)
    db.executescript(_PHOTO_PLACE_DDL)
    db.commit()
    return db_path, db


def _insert_photo(
    db: sqlite3.Connection,
    path: Path,
    *,
    media_kind: str = "photo",
    missing_at: str | None = None,
) -> int:
    cur = db.execute(
        "INSERT INTO photo (path, size, mtime_ns, content_hash, indexed_at, media_kind, missing_at)"
        " VALUES (?, 1024, 1, ?, '2026-12-10T00:00:00+00:00', ?, ?)",
        (str(path), f"hash-{path.name}-{id(path)}", media_kind, missing_at),
    )
    db.commit()
    assert cur.lastrowid is not None
    return int(cur.lastrowid)


def _deg_to_dms_rationals(
    decimal_deg: float,
) -> tuple[tuple[int, int], tuple[int, int], tuple[int, int]]:
    abs_val = abs(decimal_deg)
    deg = int(abs_val)
    minutes_full = (abs_val - deg) * 60.0
    minutes = int(minutes_full)
    seconds = round((minutes_full - minutes) * 60.0 * 10000)
    return ((deg, 1), (minutes, 1), (seconds, 10000))


def _write_jpeg_with_gps(path: Path, lat: float | None, lon: float | None) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    img = Image.new("RGB", (32, 24), color=(120, 160, 200))
    if lat is not None and lon is not None:
        gps_ifd = {
            piexif.GPSIFD.GPSLatitudeRef: b"N" if lat >= 0 else b"S",
            piexif.GPSIFD.GPSLatitude: _deg_to_dms_rationals(lat),
            piexif.GPSIFD.GPSLongitudeRef: b"E" if lon >= 0 else b"W",
            piexif.GPSIFD.GPSLongitude: _deg_to_dms_rationals(lon),
        }
        exif_bytes = piexif.dump({"GPS": gps_ifd})
        img.save(path, format="JPEG", exif=exif_bytes)
    else:
        img.save(path, format="JPEG")
    return path


def test_gazetteer_size_uniqueness_and_required_cities() -> None:
    names = [name for name, _, _ in places.PLACES_GAZETTEER]
    assert len(names) >= 120
    assert len(names) == len(set(names))

    required = {
        "三亚", "海口", "万宁", "陵水", "北京", "上海", "杭州", "成都", "深圳", "广州",
        "重庆", "西安", "南京", "苏州", "武汉", "厦门", "青岛", "大理", "丽江", "拉萨",
        "长沙", "珠海", "香港", "澳门", "台北", "东京", "大阪", "京都", "首尔", "新加坡",
        "曼谷", "清迈", "巴厘岛", "巴黎", "伦敦", "纽约", "洛杉矶", "旧金山", "悉尼",
    }
    assert required.issubset(set(names))

    for _, lat, lon in places.PLACES_GAZETTEER:
        assert -90.0 <= lat <= 90.0
        assert -180.0 <= lon <= 180.0


def test_reverse_geocode_known_cities_and_boundaries() -> None:
    # 三亚亚龙湾（距三亚市区约 15km）
    assert places.reverse_geocode(18.2030, 109.6350) == "三亚"
    assert places.reverse_geocode(20.0440, 110.1999) == "海口"
    assert places.reverse_geocode(18.7952, 110.3897) == "万宁"
    assert places.reverse_geocode(18.5060, 110.0372) == "陵水"
    assert places.reverse_geocode(35.6762, 139.6503) == "东京"
    assert places.reverse_geocode(-33.8688, 151.2093) == "悉尼"
    assert places.reverse_geocode(37.7749, -122.4194) == "旧金山"

    # 紧阈值过滤掉 15km 外的点
    assert places.reverse_geocode(18.2030, 109.6350, max_km=5.0) is None
    assert places.reverse_geocode(18.2030, 109.6350, max_km=25.0) == "三亚"

    # 公海与非法坐标
    assert places.reverse_geocode(0.0, 0.0) is None
    assert places.reverse_geocode(30.0, -150.0) is None
    assert places.reverse_geocode(91.0, 109.5) is None
    assert places.reverse_geocode(18.2, 181.0) is None
    assert places.reverse_geocode(math.nan, 109.5) is None
    assert places.reverse_geocode(18.25, 109.51, max_km=-1.0) is None


def test_parse_iso6709_formats_and_invalid_inputs() -> None:
    coords = places.parse_iso6709("+18.2528+109.5119+012.345/")
    assert coords == pytest.approx((18.2528, 109.5119))

    assert places.parse_iso6709("+18.2528+109.5119/") == pytest.approx((18.2528, 109.5119))
    assert places.parse_iso6709("-33.8688+151.2093/") == pytest.approx((-33.8688, 151.2093))
    assert places.parse_iso6709("+37.7749-122.4194+005.000/") == pytest.approx((37.7749, -122.4194))
    assert places.parse_iso6709("+35.6762+139.6503") == pytest.approx((35.6762, 139.6503))

    # DDMM.m 与 DDMMSS 格式
    assert places.parse_iso6709("+1815.00+10930.00/") == pytest.approx((18.25, 109.5))
    assert places.parse_iso6709("+181500+1093000/") == pytest.approx((18.25, 109.5))

    # 非法输入
    assert places.parse_iso6709("") is None
    assert places.parse_iso6709("not-a-location") is None
    assert places.parse_iso6709("+95.0000+109.5119/") is None
    assert places.parse_iso6709("+18.2528+190.0000/") is None
    assert places.parse_iso6709("+1865.00+10930.00/") is None


def test_extract_photo_gps_and_corrupt_files(tmp_path: Path) -> None:
    sanya_jpg = _write_jpeg_with_gps(tmp_path / "sanya.jpg", 18.2528, 109.5119)
    gps = places.extract_photo_gps(sanya_jpg)
    assert gps is not None
    assert gps == pytest.approx((18.2528, 109.5119), abs=1e-4)
    assert places.reverse_geocode(*gps) == "三亚"

    # 南半球与西半球符号
    sf_jpg = _write_jpeg_with_gps(tmp_path / "sf.jpg", 37.7749, -122.4194)
    sf_gps = places.extract_photo_gps(sf_jpg)
    assert sf_gps is not None
    assert sf_gps == pytest.approx((37.7749, -122.4194), abs=1e-4)
    assert places.reverse_geocode(*sf_gps) == "旧金山"

    sydney_jpg = _write_jpeg_with_gps(tmp_path / "sydney.jpg", -33.8688, 151.2093)
    sydney_gps = places.extract_photo_gps(sydney_jpg)
    assert sydney_gps is not None
    assert sydney_gps == pytest.approx((-33.8688, 151.2093), abs=1e-4)
    assert places.reverse_geocode(*sydney_gps) == "悉尼"

    # 无 GPS EXIF
    no_gps = _write_jpeg_with_gps(tmp_path / "plain.jpg", None, None)
    assert places.extract_photo_gps(no_gps) is None

    # 坏文件、空文件、不存在文件均优雅返回 None
    missing = tmp_path / "missing.jpg"
    assert places.extract_photo_gps(missing) is None

    empty = tmp_path / "empty.jpg"
    empty.write_bytes(b"")
    assert places.extract_photo_gps(empty) is None

    corrupt = tmp_path / "corrupt.jpg"
    corrupt.write_bytes(b"not a valid jpeg payload")
    assert places.extract_photo_gps(corrupt) is None


def test_extract_video_gps_quicktime_head_tail_and_errors(tmp_path: Path) -> None:
    # 1. 模拟大体积 .MOV：mdat 占中间 > 512KB，moov/meta 在文件尾部含 Apple ISO6709
    tail_mov = tmp_path / "sanya_tail.mov"
    tail_payload = (
        b"\x00\x00\x00\x14ftypqt  \x00\x00\x00\x00qt  "
        + b"\x00" * (600 * 1024)
        + b"moov\x00\x00\x00\x40meta\x00\x00com.apple.quicktime.location.ISO6709"
        + b"+18.2528+109.5119+012.345/\x00\x00"
    )
    tail_mov.write_bytes(tail_payload)
    tail_gps = places.extract_video_gps(tail_mov)
    assert tail_gps == pytest.approx((18.2528, 109.5119))
    assert tail_gps is not None
    assert places.reverse_geocode(*tail_gps) == "三亚"

    # 2. 模拟 faststart .MOV：moov 在文件头部含 ©xyz
    head_mov = tmp_path / "sydney_head.mov"
    head_payload = (
        b"\x00\x00\x00\x14ftypqt  moov\xa9xyz\x00\x12-33.8688+151.2093/"
        + b"\x00" * (600 * 1024)
    )
    head_mov.write_bytes(head_payload)
    head_gps = places.extract_video_gps(head_mov)
    assert head_gps == pytest.approx((-33.8688, 151.2093))
    assert head_gps is not None
    assert places.reverse_geocode(*head_gps) == "悉尼"

    # 3. 越界坐标、Null Island 占位、无 GPS、空文件、缺失文件均优雅返回 None
    invalid_mov = tmp_path / "invalid.mov"
    invalid_mov.write_bytes(b"moov+95.1234+199.1234/+00.0000+000.0000/")
    assert places.extract_video_gps(invalid_mov) is None

    plain_mov = tmp_path / "plain.mov"
    plain_mov.write_bytes(b"ftypmp42\x00\x00\x00\x00mdatno-gps-here")
    assert places.extract_video_gps(plain_mov) is None

    empty_mov = tmp_path / "empty.mov"
    empty_mov.write_bytes(b"")
    assert places.extract_video_gps(empty_mov) is None

    assert places.extract_video_gps(tmp_path / "missing.mov") is None


def test_extract_folder_place_matching_rules() -> None:
    root = Path("/photos")
    assert places.extract_folder_place(root / "2026 三亚_大疆" / "IMG_0001.JPG", root) == "三亚"
    # 深层目录优先于浅层目录
    assert (
        places.extract_folder_place(root / "北京出发" / "2026_三亚_度假" / "IMG_0001.JPG", root)
        == "三亚"
    )
    # 长地名匹配
    assert places.extract_folder_place(root / "2026_西双版纳之旅" / "IMG.JPG", root) == "西双版纳"
    # scan_root 之上的父目录不参与匹配
    assert (
        places.extract_folder_place(
            Path("/Users/三亚/photos/2026_日常/IMG.JPG"),
            scan_root=Path("/Users/三亚/photos"),
        )
        is None
    )
    # 仅匹配目录名，不匹配文件名
    assert places.extract_folder_place(root / "2026_日常" / "三亚_001.JPG", root) is None
    # 英文别名按词边界匹配
    assert places.extract_folder_place(root / "2026_Tokyo_Trip" / "IMG.JPG", root) == "东京"
    assert places.extract_folder_place(root / "my_parisienne" / "IMG.JPG", root) is None


def test_upsert_place_priority_invariant_and_clear_manual(tmp_path: Path) -> None:
    _, db = _open_test_db(tmp_path)
    try:
        pid = _insert_photo(db, tmp_path / "a.jpg")

        # 1. folder 初始写入
        rec_folder = places.upsert_place(
            db, pid, place_name="海口", source="folder", now="2026-12-10T01:00:00+00:00"
        )
        assert rec_folder is not None
        assert rec_folder.as_payload() == {
            "photo_id": pid,
            "place_name": "海口",
            "source": "folder",
            "lat": None,
            "lon": None,
            "updated_at": "2026-12-10T01:00:00+00:00",
        }

        # 2. gps 覆盖 folder
        rec_gps = places.upsert_place(
            db,
            pid,
            place_name="三亚",
            source="gps",
            lat=18.2528,
            lon=109.5119,
            now="2026-12-10T02:00:00+00:00",
        )
        assert rec_gps is not None
        assert rec_gps.source == "gps"
        assert rec_gps.place_name == "三亚"

        # 3. folder 不能覆盖 gps
        kept_gps = places.upsert_place(
            db, pid, place_name="万宁", source="folder", now="2026-12-10T03:00:00+00:00"
        )
        assert kept_gps is not None
        assert kept_gps.source == "gps"
        assert kept_gps.place_name == "三亚"

        # 4. manual 覆盖 gps，且保留既有经纬度
        rec_manual = places.upsert_place(
            db, pid, place_name="三亚亚龙湾", source="manual", now="2026-12-10T04:00:00+00:00"
        )
        assert rec_manual is not None
        assert rec_manual.source == "manual"
        assert rec_manual.place_name == "三亚亚龙湾"
        assert rec_manual.lat == pytest.approx(18.2528)
        assert rec_manual.lon == pytest.approx(109.5119)

        # 5. gps 与 folder 均不能覆盖 manual
        still_manual_1 = places.upsert_place(db, pid, place_name="三亚", source="gps")
        still_manual_2 = places.upsert_place(db, pid, place_name="海口", source="folder")
        assert still_manual_1 is not None and still_manual_1.source == "manual"
        assert still_manual_2 is not None and still_manual_2.source == "manual"

        # 6. manual 传空字符串清除 manual 记录，允许回退自动来源
        cleared = places.upsert_place(db, pid, place_name="   ", source="manual")
        assert cleared is None
        row = db.execute("SELECT * FROM photo_place WHERE photo_id = ?", (pid,)).fetchone()
        assert row is None

        # 回退后 folder 可以重新写入
        re_folder = places.upsert_place(db, pid, place_name="陵水", source="folder")
        assert re_folder is not None
        assert re_folder.source == "folder"
        assert re_folder.place_name == "陵水"

        # 对非 manual 记录调用空 manual 不会误删 gps/folder
        assert places.upsert_place(db, pid, place_name="", source="manual") is None
        row_after = db.execute(
            "SELECT place_name, source FROM photo_place WHERE photo_id = ?", (pid,)
        ).fetchone()
        assert row_after == ("陵水", "folder")

        # 空地名的自动来源不做写入
        pid2 = _insert_photo(db, tmp_path / "b.jpg")
        assert places.upsert_place(db, pid2, place_name="  ", source="folder") is None
        empty_row = db.execute(
            "SELECT * FROM photo_place WHERE photo_id = ?", (pid2,)
        ).fetchone()
        assert empty_row is None

        with pytest.raises(ValueError, match="未知场地来源"):
            places.upsert_place(db, pid2, place_name="三亚", source="unknown")  # type: ignore[arg-type]
    finally:
        db.close()


def test_set_manual_place_and_missing_photo(tmp_path: Path) -> None:
    db_path, db = _open_test_db(tmp_path)
    try:
        pid = _insert_photo(db, tmp_path / "p.jpg")
    finally:
        db.close()

    rec = places.set_manual_place(db_path, pid, "  大理洱海  ")
    assert rec is not None
    assert rec.place_name == "大理洱海"
    assert rec.source == "manual"

    cleared = places.set_manual_place(db_path, pid, "")
    assert cleared is None

    with pytest.raises(LookupError):
        places.set_manual_place(db_path, 999999, "三亚")


def test_backfill_places_gps_folder_manual_and_idempotency(tmp_path: Path) -> None:
    _, db = _open_test_db(tmp_path)
    scan_root = tmp_path / "album"
    try:
        p_gps = _write_jpeg_with_gps(scan_root / "日常" / "sanya.jpg", 18.2528, 109.5119)
        p_folder = _write_jpeg_with_gps(scan_root / "2026 杭州西湖" / "plain.jpg", None, None)
        p_video_gps = scan_root / "日常" / "IMG_2843.MOV"
        p_video_gps.parent.mkdir(parents=True, exist_ok=True)
        p_video_gps.write_bytes(
            b"ftypqt  moovcom.apple.quicktime.location.ISO6709+18.2528+109.5119+012.345/"
        )
        p_video_folder = scan_root / "2026 成都美食" / "clip.mp4"
        p_video_folder.parent.mkdir(parents=True, exist_ok=True)
        p_video_folder.write_bytes(b"fake-mp4")
        p_manual = _write_jpeg_with_gps(scan_root / "2026 厦门" / "manual.jpg", 18.2528, 109.5119)
        p_missing = scan_root / "2026 深圳" / "gone.jpg"

        id_gps = _insert_photo(db, p_gps)
        id_folder = _insert_photo(db, p_folder)
        id_video_gps = _insert_photo(db, p_video_gps, media_kind="video")
        id_video_folder = _insert_photo(db, p_video_folder, media_kind="video")
        id_manual = _insert_photo(db, p_manual)
        id_missing = _insert_photo(db, p_missing, missing_at="2026-12-10T00:00:00+00:00")

        places.upsert_place(db, id_manual, place_name="手工场地", source="manual")
        db.commit()

        count1 = places.backfill_places(db, scan_root=scan_root)
        db.commit()
        assert count1 == 4

        rows = {
            int(r[0]): (str(r[1]), str(r[2]))
            for r in db.execute("SELECT photo_id, place_name, source FROM photo_place").fetchall()
        }
        assert rows[id_gps] == ("三亚", "gps")
        assert rows[id_folder] == ("杭州", "folder")
        assert rows[id_video_gps] == ("三亚", "gps")
        assert rows[id_video_folder] == ("成都", "folder")
        assert rows[id_manual] == ("手工场地", "manual")
        assert id_missing not in rows

        # 幂等：二次运行不产生多余更新
        count2 = places.backfill_places(db, scan_root=scan_root)
        assert count2 == 0
    finally:
        db.close()


def test_place_query_alias_and_fuzzy_match() -> None:
    assert places.normalize_place_query("  Sanya  ") == "三亚"
    assert places.normalize_place_query("sanya") == "三亚"
    assert places.normalize_place_query("三亚") == "三亚"
    assert places.normalize_place_query("合肥市") == "合肥"
    assert places.normalize_place_query("") == ""

    known = ["三亚", "三亚亚龙湾", "合肥", "北京"]
    assert places.match_known_places("Sanya", known)[0] == "三亚"
    assert "三亚" in places.match_known_places("Sanya", known)
    assert places.match_known_places("sanya", known)[0] == "三亚"
    assert places.match_known_places("合肥市", known) == ("合肥",)
    assert places.match_known_places("亚龙", known) == ("三亚亚龙湾",)
    assert places.match_known_places("海边", known) == ()
    assert places.match_known_places("   ", known) == ()


def test_backfill_places_supports_stop_and_progress(tmp_path: Path) -> None:
    _, db = _open_test_db(tmp_path)
    scan_root = tmp_path / "album"
    try:
        first = _write_jpeg_with_gps(scan_root / "2026 杭州" / "a.jpg", None, None)
        second = _write_jpeg_with_gps(scan_root / "2026 成都" / "b.jpg", None, None)
        p1 = _insert_photo(db, first)
        p2 = _insert_photo(db, second)

        progress: list[tuple[int, int]] = []
        stopped = places.backfill_places(
            db,
            scan_root=scan_root,
            should_stop=lambda: True,
            on_progress=lambda done, total: progress.append((done, total)),
        )
        assert stopped == 0
        assert progress == []

        calls = {"n": 0}

        def stop_after_first() -> bool:
            calls["n"] += 1
            return calls["n"] > 1

        partial = places.backfill_places(
            db,
            scan_root=scan_root,
            should_stop=stop_after_first,
            on_progress=lambda done, total: progress.append((done, total)),
        )
        db.commit()
        assert partial == 1
        assert progress == [(1, 2)]

        rows = {
            int(row[0]): str(row[1])
            for row in db.execute("SELECT photo_id, place_name FROM photo_place").fetchall()
        }
        assert len(rows) == 1
        assert p1 in rows or p2 in rows

        rest = places.backfill_places(db, scan_root=scan_root)
        db.commit()
        assert rest == 1
        rows = {
            int(row[0]): str(row[1])
            for row in db.execute("SELECT photo_id, place_name FROM photo_place").fetchall()
        }
        assert rows == {p1: "杭州", p2: "成都"}
    finally:
        db.close()
