"""离线地点反查与场地管理（v0.3）。

纯本地、零外网请求（P3）、不依赖 web 层、零物理删除调用（P2）：
- 内置离线城市/目的地经纬度表，用 Haversine 最近邻把 GPS 反查为可读地名；
- 支持照片 EXIF GPSInfo（Pillow + pillow-heif）与视频 ISO 6709 字符串解析；
- 支持从相对路径目录名推断已知地名作为无 GPS 时的回退；
- 读写 ``photo_place`` 表时严格守护覆盖优先级：``manual > gps > folder``。
"""

from __future__ import annotations

import math
import re
import sqlite3
from collections.abc import Callable, Sequence
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal, cast

import pillow_heif
from PIL import ExifTags, Image, UnidentifiedImageError

from cull import store

pillow_heif.register_heif_opener()

PlaceSource = Literal["gps", "folder", "manual"]
PLACE_SOURCES: tuple[PlaceSource, ...] = ("gps", "folder", "manual")

_SOURCE_PRIORITY: dict[PlaceSource, int] = {
    "folder": 1,
    "gps": 2,
    "manual": 3,
}

_EARTH_RADIUS_KM = 6371.0088
_GPS_IFD_TAG = int(ExifTags.IFD.GPSInfo)
_VIDEO_GPS_CHUNK_BYTES = 256 * 1024

_ISO6709_RE = re.compile(
    r"^\s*([+-]\d+(?:\.\d+)?)([+-]\d+(?:\.\d+)?)(?:[+-]\d+(?:\.\d+)?)?/?\s*$"
)
_VIDEO_ISO6709_BYTES_RE = re.compile(
    rb"([+-]\d{1,2}\.\d{3,}[+-]\d{1,3}\.\d{3,}(?:[+-]\d+(?:\.\d+)?)?/?)"
)


@dataclass(frozen=True)
class PlaceRecord:
    """单张照片或视频的场地标注记录。"""

    photo_id: int
    place_name: str
    source: PlaceSource
    lat: float | None
    lon: float | None
    updated_at: str

    def as_payload(self) -> dict[str, object]:
        return {
            "photo_id": self.photo_id,
            "place_name": self.place_name,
            "source": self.source,
            "lat": self.lat,
            "lon": self.lon,
            "updated_at": self.updated_at,
        }


# 内置离线地名经纬度表（WGS-84）：覆盖中国主要城市、高频旅游目的地及常见国际城市。
# 条目保持城市/目的地粒度，避免局部景点遮蔽所在城市。
PLACES_GAZETTEER: tuple[tuple[str, float, float], ...] = (
    # 海南
    ("三亚", 18.2528, 109.5119),
    ("海口", 20.0440, 110.1999),
    ("万宁", 18.7952, 110.3897),
    ("陵水", 18.5060, 110.0372),
    ("文昌", 19.5433, 110.7977),
    ("琼海", 19.2584, 110.4746),
    ("儋州", 19.5211, 109.5809),
    # 直辖市
    ("北京", 39.9042, 116.4074),
    ("上海", 31.2304, 121.4737),
    ("天津", 39.0842, 117.2009),
    ("重庆", 29.5630, 106.5516),
    # 华东
    ("杭州", 30.2741, 120.1551),
    ("南京", 32.0603, 118.7969),
    ("苏州", 31.2990, 120.5853),
    ("无锡", 31.4912, 120.3119),
    ("常州", 31.8112, 119.9741),
    ("扬州", 32.3942, 119.4129),
    ("南通", 31.9802, 120.8943),
    ("徐州", 34.2044, 117.2859),
    ("宁波", 29.8683, 121.5440),
    ("温州", 27.9943, 120.6994),
    ("嘉兴", 30.7461, 120.7555),
    ("绍兴", 30.0303, 120.5802),
    ("湖州", 30.8943, 120.0868),
    ("舟山", 29.9855, 122.2072),
    ("金华", 29.0791, 119.6474),
    ("台州", 28.6564, 121.4208),
    ("厦门", 24.4798, 118.0894),
    ("福州", 26.0745, 119.2965),
    ("泉州", 24.8741, 118.6757),
    ("漳州", 24.5130, 117.6471),
    ("武夷山", 27.7566, 118.0353),
    ("青岛", 36.0671, 120.3826),
    ("济南", 36.6512, 117.1201),
    ("烟台", 37.4638, 121.4479),
    ("威海", 37.5131, 122.1204),
    ("泰安", 36.2003, 117.0876),
    ("合肥", 31.8206, 117.2272),
    ("黄山", 29.7147, 118.3375),
    ("南昌", 28.6829, 115.8582),
    ("景德镇", 29.2688, 117.1784),
    ("婺源", 29.2484, 117.8617),
    ("九江", 29.7051, 116.0019),
    # 华南
    ("广州", 23.1291, 113.2644),
    ("深圳", 22.5431, 114.0579),
    ("珠海", 22.2710, 113.5767),
    ("佛山", 23.0215, 113.1214),
    ("东莞", 23.0207, 113.7518),
    ("惠州", 23.1118, 114.4162),
    ("中山", 22.5176, 113.3928),
    ("汕头", 23.3541, 116.6819),
    ("潮州", 23.6570, 116.6226),
    ("湛江", 21.2707, 110.3594),
    ("南宁", 22.8170, 108.3665),
    ("桂林", 25.2736, 110.2902),
    ("阳朔", 24.7784, 110.4966),
    ("北海", 21.4812, 109.1199),
    # 华中
    ("武汉", 30.5928, 114.3055),
    ("宜昌", 30.6919, 111.2865),
    ("恩施", 30.2722, 109.4882),
    ("长沙", 28.2282, 112.9388),
    ("张家界", 29.1171, 110.4792),
    ("凤凰", 27.9484, 109.5990),
    ("郑州", 34.7466, 113.6254),
    ("洛阳", 34.6197, 112.4540),
    ("开封", 34.7972, 114.3076),
    # 西南
    ("成都", 30.5728, 104.0668),
    ("乐山", 29.5521, 103.7656),
    ("九寨沟", 33.2600, 103.9186),
    ("康定", 30.0497, 101.9624),
    ("稻城", 29.0379, 100.2981),
    ("昆明", 24.8801, 102.8329),
    ("大理", 25.6065, 100.2676),
    ("丽江", 26.8721, 100.2299),
    ("香格里拉", 27.8269, 99.7060),
    ("西双版纳", 22.0077, 100.7979),
    ("腾冲", 25.0206, 98.4906),
    ("泸沽湖", 27.7167, 100.7833),
    ("贵阳", 26.6470, 106.6302),
    ("遵义", 27.7257, 106.9274),
    ("安顺", 26.2537, 105.9476),
    ("拉萨", 29.6525, 91.1721),
    ("林芝", 29.6491, 94.3615),
    ("日喀则", 29.2669, 88.8806),
    # 西北
    ("西安", 34.3416, 108.9398),
    ("延安", 36.5854, 109.4898),
    ("兰州", 36.0611, 103.8343),
    ("敦煌", 40.1421, 94.6620),
    ("张掖", 38.9259, 100.4498),
    ("嘉峪关", 39.7731, 98.2892),
    ("西宁", 36.6171, 101.7782),
    ("青海湖", 36.8900, 100.2000),
    ("银川", 38.4872, 106.2309),
    ("乌鲁木齐", 43.8256, 87.6168),
    ("吐鲁番", 42.9513, 89.1898),
    ("喀什", 39.4677, 75.9898),
    ("伊犁", 43.9169, 81.3241),
    ("阿勒泰", 47.8449, 88.1413),
    ("喀纳斯", 48.7167, 87.0167),
    # 华北
    ("石家庄", 38.0428, 114.5149),
    ("秦皇岛", 39.9354, 119.6005),
    ("承德", 40.9515, 117.9634),
    ("太原", 37.8706, 112.5489),
    ("大同", 40.0768, 113.3001),
    ("平遥", 37.1892, 112.1758),
    ("呼和浩特", 40.8426, 111.7492),
    ("呼伦贝尔", 49.2116, 119.7657),
    # 东北
    ("哈尔滨", 45.8038, 126.5350),
    ("长春", 43.8171, 125.3235),
    ("延吉", 42.8913, 129.5089),
    ("长白山", 42.0060, 128.0550),
    ("沈阳", 41.8057, 123.4315),
    ("大连", 38.9140, 121.6147),
    ("丹东", 40.0005, 124.3544),
    ("漠河", 52.9720, 122.5363),
    # 港澳台
    ("香港", 22.3193, 114.1694),
    ("澳门", 22.1987, 113.5439),
    ("台北", 25.0330, 121.5654),
    ("台中", 24.1477, 120.6736),
    ("高雄", 22.6273, 120.3014),
    ("花莲", 23.9872, 121.6016),
    ("垦丁", 21.9449, 120.7977),
    # 东亚与东南亚
    ("东京", 35.6762, 139.6503),
    ("大阪", 34.6937, 135.5023),
    ("京都", 35.0116, 135.7681),
    ("奈良", 34.6851, 135.8048),
    ("札幌", 43.0618, 141.3545),
    ("福冈", 33.5902, 130.4017),
    ("冲绳", 26.2124, 127.6809),
    ("名古屋", 35.1815, 136.9066),
    ("首尔", 37.5665, 126.9780),
    ("釜山", 35.1796, 129.0756),
    ("济州岛", 33.4996, 126.5312),
    ("新加坡", 1.3521, 103.8198),
    ("曼谷", 13.7563, 100.5018),
    ("清迈", 18.7883, 98.9853),
    ("普吉岛", 7.8804, 98.3923),
    ("芭堤雅", 12.9236, 100.8825),
    ("苏梅岛", 9.5120, 100.0136),
    ("巴厘岛", -8.4095, 115.1889),
    ("吉隆坡", 3.1390, 101.6869),
    ("槟城", 5.4141, 100.3288),
    ("亚庇", 5.9804, 116.0735),
    ("河内", 21.0285, 105.8542),
    ("胡志明市", 10.8231, 106.6297),
    ("岘港", 16.0544, 108.2022),
    ("暹粒", 13.3633, 103.8564),
    ("马尼拉", 14.5995, 120.9842),
    # 欧洲
    ("巴黎", 48.8566, 2.3522),
    ("尼斯", 43.7102, 7.2620),
    ("伦敦", 51.5074, -0.1278),
    ("爱丁堡", 55.9533, -3.1883),
    ("罗马", 41.9028, 12.4964),
    ("米兰", 45.4642, 9.1900),
    ("威尼斯", 45.4408, 12.3155),
    ("佛罗伦萨", 43.7696, 11.2558),
    ("马德里", 40.4168, -3.7038),
    ("巴塞罗那", 41.3874, 2.1686),
    ("里斯本", 38.7223, -9.1393),
    ("柏林", 52.5200, 13.4050),
    ("慕尼黑", 48.1351, 11.5820),
    ("法兰克福", 50.1109, 8.6821),
    ("苏黎世", 47.3769, 8.5417),
    ("日内瓦", 46.2044, 6.1432),
    ("维也纳", 48.2082, 16.3738),
    ("布拉格", 50.0755, 14.4378),
    ("阿姆斯特丹", 52.3676, 4.9041),
    ("雅典", 37.9838, 23.7275),
    ("圣托里尼", 36.3932, 25.4615),
    ("雷克雅未克", 64.1466, -21.9426),
    ("斯德哥尔摩", 59.3293, 18.0686),
    ("哥本哈根", 55.6761, 12.5683),
    ("伊斯坦布尔", 41.0082, 28.9784),
    ("莫斯科", 55.7558, 37.6173),
    # 美洲
    ("纽约", 40.7128, -74.0060),
    ("洛杉矶", 34.0522, -118.2437),
    ("旧金山", 37.7749, -122.4194),
    ("西雅图", 47.6062, -122.3321),
    ("芝加哥", 41.8781, -87.6298),
    ("波士顿", 42.3601, -71.0589),
    ("华盛顿", 38.9072, -77.0369),
    ("拉斯维加斯", 36.1699, -115.1398),
    ("迈阿密", 25.7617, -80.1918),
    ("檀香山", 21.3069, -157.8583),
    ("多伦多", 43.6532, -79.3832),
    ("温哥华", 49.2827, -123.1207),
    ("蒙特利尔", 45.5017, -73.5673),
    ("班夫", 51.1784, -115.5708),
    ("墨西哥城", 19.4326, -99.1332),
    ("坎昆", 21.1619, -86.8515),
    ("里约热内卢", -22.9068, -43.1729),
    ("布宜诺斯艾利斯", -34.6037, -58.3816),
    # 大洋洲、中东与非洲
    ("悉尼", -33.8688, 151.2093),
    ("墨尔本", -37.8136, 144.9631),
    ("布里斯班", -27.4698, 153.0251),
    ("黄金海岸", -28.0167, 153.4000),
    ("凯恩斯", -16.9186, 145.7781),
    ("珀斯", -31.9505, 115.8605),
    ("奥克兰", -36.8485, 174.7633),
    ("皇后镇", -45.0312, 168.6626),
    ("迪拜", 25.2048, 55.2708),
    ("阿布扎比", 24.4539, 54.3773),
    ("多哈", 25.2854, 51.5310),
    ("开罗", 30.0444, 31.2357),
    ("开普敦", -33.9249, 18.4241),
    ("马尔代夫", 4.1755, 73.5093),
)

# 按名称长度降序排列，目录名匹配时优先最长匹配（如「西双版纳」「香格里拉」优先于短名）。
_KNOWN_NAMES_BY_LENGTH: tuple[str, ...] = tuple(
    sorted({name for name, _, _ in PLACES_GAZETTEER}, key=len, reverse=True)
)

# 常见英文目录名别名（大小写不敏感、按词边界匹配，避免误伤普通英文单词）。
_ASCII_ALIASES: tuple[tuple[str, str], ...] = (
    ("san francisco", "旧金山"),
    ("los angeles", "洛杉矶"),
    ("new york", "纽约"),
    ("hong kong", "香港"),
    ("las vegas", "拉斯维加斯"),
    ("gold coast", "黄金海岸"),
    ("sanya", "三亚"),
    ("haikou", "海口"),
    ("wanning", "万宁"),
    ("lingshui", "陵水"),
    ("beijing", "北京"),
    ("shanghai", "上海"),
    ("hangzhou", "杭州"),
    ("chengdu", "成都"),
    ("shenzhen", "深圳"),
    ("guangzhou", "广州"),
    ("chongqing", "重庆"),
    ("xian", "西安"),
    ("nanjing", "南京"),
    ("suzhou", "苏州"),
    ("wuhan", "武汉"),
    ("xiamen", "厦门"),
    ("qingdao", "青岛"),
    ("dali", "大理"),
    ("lijiang", "丽江"),
    ("lhasa", "拉萨"),
    ("changsha", "长沙"),
    ("zhuhai", "珠海"),
    ("macau", "澳门"),
    ("taipei", "台北"),
    ("tokyo", "东京"),
    ("osaka", "大阪"),
    ("kyoto", "京都"),
    ("seoul", "首尔"),
    ("singapore", "新加坡"),
    ("bangkok", "曼谷"),
    ("chiang mai", "清迈"),
    ("phuket", "普吉岛"),
    ("bali", "巴厘岛"),
    ("paris", "巴黎"),
    ("london", "伦敦"),
    ("sydney", "悉尼"),
    ("melbourne", "墨尔本"),
    ("dubai", "迪拜"),
)

_ASCII_ALIAS_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = tuple(
    (
        re.compile(rf"(?<![a-zA-Z]){re.escape(alias)}(?![a-zA-Z])", re.IGNORECASE),
        canonical,
    )
    for alias, canonical in _ASCII_ALIASES
)

_ADMIN_SUFFIXES: tuple[str, ...] = ("特别行政区", "自治区", "省", "市", "区", "县")

_CANONICAL_PLACE_NAMES: frozenset[str] = frozenset(
    {name for name, _, _ in PLACES_GAZETTEER}
    | {canonical for _, canonical in _ASCII_ALIASES}
)


def place_aliases(place: str) -> tuple[str, ...]:
    """返回某个规范地名的英文别名元组（未注册别名时为空）。"""
    return tuple(alias for alias, canonical in _ASCII_ALIASES if canonical == place)


def _strip_admin_suffix(text: str) -> str:
    for suffix in _ADMIN_SUFFIXES:
        if len(text) > len(suffix) and text.endswith(suffix):
            stem = text[: -len(suffix)].strip()
            if stem in _CANONICAL_PLACE_NAMES:
                return stem
    return text


def normalize_place_query(raw: str) -> str:
    """归一化地点查询：去首尾与多余空白、大小写折叠、英文别名映射与行政后缀剥离。"""
    collapsed = " ".join(str(raw).strip().split())
    if not collapsed:
        return ""
    alias_map = {alias.casefold(): canonical for alias, canonical in _ASCII_ALIASES}
    folded = collapsed.casefold()
    if folded in alias_map:
        return alias_map[folded]
    stripped = _strip_admin_suffix(collapsed)
    if stripped != collapsed:
        return stripped
    return folded


def match_known_places(raw: str, known_places: Sequence[str]) -> tuple[str, ...]:
    """把任意地点查询（别名/大小写/后缀/子串）归一化匹配到库内已知规范地名。"""
    target = normalize_place_query(raw)
    if not target:
        return ()
    exact: list[str] = []
    fuzzy: list[str] = []
    seen: set[str] = set()
    for place in known_places:
        cleaned = str(place).strip()
        if not cleaned or cleaned in seen:
            continue
        seen.add(cleaned)
        candidates = {normalize_place_query(cleaned)}
        candidates.update(alias.casefold() for alias in place_aliases(cleaned))
        non_empty = {item for item in candidates if item}
        if target in non_empty:
            exact.append(cleaned)
        elif any(target in item or item in target for item in non_empty):
            fuzzy.append(cleaned)
    exact.sort(key=lambda item: (-len(item), item))
    fuzzy.sort(key=lambda item: (-len(item), item))
    return (*exact, *fuzzy)


def _haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlambda = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2.0) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlambda / 2.0) ** 2
    return 2.0 * _EARTH_RADIUS_KM * math.asin(min(1.0, math.sqrt(a)))


def _valid_coords(lat: float, lon: float) -> bool:
    return (
        math.isfinite(lat)
        and math.isfinite(lon)
        and -90.0 <= lat <= 90.0
        and -180.0 <= lon <= 180.0
    )


def reverse_geocode(lat: float, lon: float, *, max_km: float = 80.0) -> str | None:
    """用 Haversine 最近邻离线反查经纬度，超出 ``max_km`` 或非法坐标返回 ``None``。"""
    if max_km < 0.0 or not _valid_coords(lat, lon):
        return None
    best_name: str | None = None
    best_dist = math.inf
    for name, ref_lat, ref_lon in PLACES_GAZETTEER:
        dist = _haversine_km(lat, lon, ref_lat, ref_lon)
        if dist < best_dist:
            best_dist = dist
            best_name = name
    if best_name is None or best_dist > max_km:
        return None
    return best_name


def _parse_iso6709_component(token: str, *, deg_digits: int) -> float | None:
    sign = -1.0 if token.startswith("-") else 1.0
    body = token[1:]
    int_part, _, frac_part = body.partition(".")
    try:
        if len(int_part) <= deg_digits:
            value = float(body)
        elif len(int_part) == deg_digits + 2:
            deg = int(int_part[:deg_digits])
            min_str = int_part[deg_digits:]
            minutes = float(f"{min_str}.{frac_part}" if frac_part else min_str)
            if minutes >= 60.0:
                return None
            value = deg + minutes / 60.0
        elif len(int_part) == deg_digits + 4:
            deg = int(int_part[:deg_digits])
            minutes = int(int_part[deg_digits : deg_digits + 2])
            sec_str = int_part[deg_digits + 2 :]
            seconds = float(f"{sec_str}.{frac_part}" if frac_part else sec_str)
            if minutes >= 60 or seconds >= 60.0:
                return None
            value = deg + minutes / 60.0 + seconds / 3600.0
        else:
            return None
    except ValueError:
        return None
    return sign * value


def parse_iso6709(raw: str) -> tuple[float, float] | None:
    """解析 ISO 6709 定位串（如 Apple QuickTime ``+18.2528+109.5119+012.345/``）。"""
    if not raw:
        return None
    match = _ISO6709_RE.match(raw)
    if match is None:
        return None
    lat = _parse_iso6709_component(match.group(1), deg_digits=2)
    lon = _parse_iso6709_component(match.group(2), deg_digits=3)
    if lat is None or lon is None or not _valid_coords(lat, lon):
        return None
    return (lat, lon)


def _rational_to_float(value: object) -> float | None:
    if isinstance(value, (int, float)):
        result = float(value)
        return result if math.isfinite(result) else None
    if isinstance(value, tuple) and len(value) == 2:
        num, den = value
        if isinstance(num, (int, float)) and isinstance(den, (int, float)) and den != 0:
            result = float(num) / float(den)
            return result if math.isfinite(result) else None
        return None
    # Pillow IFDRational 可直接 float() 转换，分母为 0 时抛 ZeroDivisionError。
    try:
        result = float(cast(float, value))
    except (TypeError, ValueError, ZeroDivisionError):
        return None
    return result if math.isfinite(result) else None


def _dms_to_decimal(dms: object, ref: object) -> float | None:
    if not isinstance(dms, (tuple, list)) or len(dms) != 3:
        return None
    deg = _rational_to_float(dms[0])
    minutes = _rational_to_float(dms[1])
    seconds = _rational_to_float(dms[2])
    if deg is None or minutes is None or seconds is None:
        return None
    value = abs(deg) + abs(minutes) / 60.0 + abs(seconds) / 3600.0
    if isinstance(ref, bytes):
        ref_str = ref.decode("ascii", errors="ignore").strip("\x00 ").upper()
    elif isinstance(ref, str):
        ref_str = ref.strip("\x00 ").upper()
    else:
        return None
    if ref_str in ("S", "W"):
        return -value
    if ref_str in ("N", "E"):
        return value
    return None


def extract_photo_gps(path: Path) -> tuple[float, float] | None:
    """用 Pillow / pillow-heif 读取图片 EXIF GPSInfo；缺失或坏文件优雅返回 ``None``。"""
    try:
        with Image.open(path) as image:
            exif = image.getexif()
            if not exif:
                return None
            gps_ifd: object = exif.get_ifd(_GPS_IFD_TAG)
            if not isinstance(gps_ifd, dict) or not gps_ifd:
                gps_ifd = exif.get(_GPS_IFD_TAG)
            if not isinstance(gps_ifd, dict) or not gps_ifd:
                return None
            lat = _dms_to_decimal(gps_ifd.get(2), gps_ifd.get(1))
            lon = _dms_to_decimal(gps_ifd.get(4), gps_ifd.get(3))
    except (OSError, UnidentifiedImageError, ValueError, TypeError, KeyError, ZeroDivisionError):
        return None
    if lat is None or lon is None or not _valid_coords(lat, lon):
        return None
    return (lat, lon)


def _scan_iso6709_bytes(chunk: bytes) -> tuple[float, float] | None:
    for match in _VIDEO_ISO6709_BYTES_RE.finditer(chunk):
        coords = parse_iso6709(match.group(1).decode("ascii"))
        if coords is not None and coords != (0.0, 0.0):
            return coords
    return None


def extract_video_gps(path: Path) -> tuple[float, float] | None:
    """轻量读取视频文件首尾各 256KB，提取 QuickTime ``moov/meta`` 中的 ISO 6709 坐标。

    零子进程、纯离线；缺失或不可读文件优雅返回 ``None``。
    """
    try:
        size = path.stat().st_size
        if size <= 0:
            return None
        with path.open("rb") as handle:
            if size <= _VIDEO_GPS_CHUNK_BYTES * 2:
                return _scan_iso6709_bytes(handle.read())
            head = handle.read(_VIDEO_GPS_CHUNK_BYTES)
            coords = _scan_iso6709_bytes(head)
            if coords is not None:
                return coords
            handle.seek(size - _VIDEO_GPS_CHUNK_BYTES)
            tail = handle.read(_VIDEO_GPS_CHUNK_BYTES)
            return _scan_iso6709_bytes(tail)
    except OSError:
        return None


def extract_folder_place(path: Path, scan_root: Path | None = None) -> str | None:
    """从相对路径的目录名中匹配已知地名（如 ``2026 三亚_大疆`` -> ``三亚``）。

    按目录由深到浅扫描（越靠近文件的目录越具体），优先最长中文地名匹配，再兜底常见英文别名。
    """
    parent = path.parent
    if scan_root is not None:
        try:
            rel_parent = path.relative_to(scan_root).parent
        except ValueError:
            try:
                rel_parent = path.resolve().relative_to(scan_root.resolve()).parent
            except (OSError, ValueError):
                rel_parent = parent
        parts = rel_parent.parts
    else:
        parts = parent.parts

    for segment in reversed(parts):
        if not segment or segment in (".", "..", "/", "\\"):
            continue
        for name in _KNOWN_NAMES_BY_LENGTH:
            if name in segment:
                return name
        for pattern, canonical in _ASCII_ALIAS_PATTERNS:
            if pattern.search(segment) is not None:
                return canonical
    return None


def _validate_source(source: str) -> PlaceSource:
    if source == "gps":
        return "gps"
    if source == "folder":
        return "folder"
    if source == "manual":
        return "manual"
    raise ValueError(f"未知场地来源 {source!r}，只能是 {PLACE_SOURCES}")


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def upsert_place(
    db: sqlite3.Connection,
    photo_id: int,
    *,
    place_name: str,
    source: PlaceSource,
    lat: float | None = None,
    lon: float | None = None,
    now: str | None = None,
) -> PlaceRecord | None:
    """写入或更新 ``photo_place``，严格守护 ``manual > gps > folder`` 优先级。

    - 已有更高优先级记录时不覆盖，直接返回原记录；
    - 当 ``source == 'manual'`` 且 ``place_name.strip() == ''`` 时，删除该 ``photo_id`` 的
      ``manual`` 记录并返回 ``None``（允许后续自动重扫回退）；
    - 当 ``source in ('gps', 'folder')`` 且 ``place_name.strip() == ''`` 时不做写入并返回 ``None``。
    """
    validated_source = _validate_source(source)
    cleaned = place_name.strip()

    if validated_source == "manual" and not cleaned:
        db.execute(
            "DELETE FROM photo_place WHERE photo_id = ? AND source = 'manual'",
            (photo_id,),
        )
        return None
    if not cleaned:
        return None

    existing = db.execute(
        "SELECT photo_id, place_name, source, lat, lon, updated_at"
        " FROM photo_place WHERE photo_id = ?",
        (photo_id,),
    ).fetchone()

    effective_lat = lat
    effective_lon = lon
    if existing is not None:
        existing_record = PlaceRecord(
            photo_id=int(existing[0]),
            place_name=str(existing[1]),
            source=_validate_source(str(existing[2])),
            lat=float(existing[3]) if existing[3] is not None else None,
            lon=float(existing[4]) if existing[4] is not None else None,
            updated_at=str(existing[5]),
        )
        if _SOURCE_PRIORITY[existing_record.source] > _SOURCE_PRIORITY[validated_source]:
            return existing_record
        if validated_source == "manual" and effective_lat is None and effective_lon is None:
            effective_lat = existing_record.lat
            effective_lon = existing_record.lon

    timestamp = now if now is not None else _now()
    db.execute(
        "INSERT INTO photo_place (photo_id, lat, lon, place_name, source, updated_at)"
        " VALUES (?, ?, ?, ?, ?, ?)"
        " ON CONFLICT(photo_id) DO UPDATE SET"
        " lat = excluded.lat,"
        " lon = excluded.lon,"
        " place_name = excluded.place_name,"
        " source = excluded.source,"
        " updated_at = excluded.updated_at",
        (photo_id, effective_lat, effective_lon, cleaned, validated_source, timestamp),
    )
    return PlaceRecord(
        photo_id=photo_id,
        place_name=cleaned,
        source=validated_source,
        lat=effective_lat,
        lon=effective_lon,
        updated_at=timestamp,
    )


def set_manual_place(db_path: Path, photo_id: int, place_name: str) -> PlaceRecord | None:
    """为指定照片写入或清除手工场地标注；照片不存在时抛 ``LookupError``。"""
    with closing(store.connect(db_path.resolve())) as db, db:
        db.execute("BEGIN IMMEDIATE")
        if not store.photo_exists(db, photo_id):
            raise LookupError(f"库里没有 id={photo_id} 的照片")
        return upsert_place(
            db,
            photo_id,
            place_name=place_name,
            source="manual",
        )


def backfill_places(
    db: sqlite3.Connection,
    *,
    scan_root: Path | None = None,
    should_stop: Callable[[], bool] | None = None,
    on_progress: Callable[[int, int], None] | None = None,
) -> int:
    """扫描在库活跃媒体（未缺失且无 ``manual`` 标注），提取 GPS 或目录名回填 ``photo_place``。

    返回本次新增或更新的条数；幂等可重跑（已有 ``gps`` 记录不再重读 EXIF）。
    """
    rows = db.execute(
        "SELECT p.id, p.path, p.media_kind, pl.source, pl.place_name"
        " FROM photo p"
        " LEFT JOIN photo_place pl ON pl.photo_id = p.id"
        " WHERE p.missing_at IS NULL"
        "   AND (pl.source IS NULL OR pl.source != 'manual')"
        " ORDER BY p.id"
    ).fetchall()

    updated = 0
    total = len(rows)
    for processed, row in enumerate(rows, start=1):
        if should_stop is not None and should_stop():
            break
        photo_id = int(row[0])
        path = Path(str(row[1]))
        media_kind = str(row[2]) if row[2] is not None else "photo"
        existing_source = str(row[3]) if row[3] is not None else None
        existing_place = str(row[4]) if row[4] is not None else None

        if existing_source != "gps":
            coords = extract_video_gps(path) if media_kind == "video" else extract_photo_gps(path)
            handled = False
            if coords is not None:
                lat, lon = coords
                geo_name = reverse_geocode(lat, lon)
                if geo_name is not None:
                    upsert_place(
                        db,
                        photo_id,
                        place_name=geo_name,
                        source="gps",
                        lat=lat,
                        lon=lon,
                    )
                    updated += 1
                    handled = True
            if not handled:
                folder_name = extract_folder_place(path, scan_root=scan_root)
                if folder_name is not None and (
                    existing_source != "folder" or existing_place != folder_name
                ):
                    upsert_place(
                        db,
                        photo_id,
                        place_name=folder_name,
                        source="folder",
                    )
                    updated += 1

        if on_progress is not None:
            on_progress(processed, total)

    return updated
