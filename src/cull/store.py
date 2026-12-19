"""SQLite 存储：表结构、版本迁移与连接。

所有 DDL 只在这一个文件里写，其它模块一律通过 SQL 访问 —— 表结构改一次
就够改一处，也不会出现"某个模块自己建了一张影子表"。

M1 起引入 ``PRAGMA user_version`` 迁移：M0 的库没有版本号（=0），而
``CREATE TABLE IF NOT EXISTS`` 只会建表、不会补列。没有迁移机制时，加列的
结果是"旧库静默缺列"。规则只有一条：**迁移只能前进，不可回退**。

版本 1 = M0 的三张表（photo / scan_skip / decision）；
版本 2 = M1：photo 的时间与设备列、photo_group / group_member（切簇结果）、
scan_run（一次扫描的计数，页面抬头要读它）。

版本 3 = M1 审查页：group_run（一次切簇的参数，页面必须说实话地显示
"窗口 10s 是展示默认值，不是标定值"）。

版本 4 = M2-0：photo_mark（星标 / 锁定，与决策独立）。

版本 5 = M2-1：score / rate_run / signal_verdict / photo_hash（瑕疵信号与表态）。
``rate_run.cutoffs`` 是切点的唯一来源，``score`` 只存数值不存标签。

版本 6 = M2.5：trial_event（试用轨迹：人做了什么、在哪里停住、写了什么备注）。

版本 7 = M2.6：mark_batch / mark_batch_item（批量标不要的批次身份，撤销只回放该批）。

版本 8 = M2.6：group_review（旧组级复核状态，与照片决定分开）。
版本 9 = M2.6：photo_view（审片大图成功显示过的照片，与照片决定分开）。
版本 10 = M2-2：group_feedback（分组反馈与写反馈时的成员快照）。
版本 11 = 增量重扫感知：photo.missing_at（盘上消失软标记）、scan_run.missing、mark_batch_review。
版本 12 = 第二阶段：quarantine_batch / quarantine_item（安全隔离移出与按批放回台账）。
版本 13 = 视觉成簇：photo_group.reason 扩展（near-duplicate / visual-similar）、
group_run 参数列、embedding / embed_run。
版本 14 = 苹果伴生文件：companion（live-photo / edit-record / edited-render）与
quarantine_companion（隔离批次里的伴生台账）。
版本 15 = 独立视频：photo.media_kind / duration_ms / video_codec。
版本 16 = 本地语义检索与场地标注：video_frame_embedding（float16 视频关键帧向量）与
photo_place（GPS / 目录 / 手工场地标签）。
版本 17 = v0.4 独立视频无损裁剪：video_trim（两阶段裁剪区间）与 quarantine_item
的 action / derived_photo_id（decision_id 放宽为可空以承载 trim 隔离项）。
版本 18 = v0.5 Phase 2B：photo_caption（VLM 结构化理解）与 photo_caption_fts
（FTS5 中英文 1/2-gram 全文检索索引）。
版本 19 = v0.5 Phase 2C：person_cluster / face_detection（人脸检测与人物聚类）与
photo_object（专用物体标签检测）。
版本 20 = v0.6 视频底层元数据：photo.fps / hdr_format / has_audio。

``session_state`` / ``group_detail`` / ``photo_path`` 是给 web 的唯一读接口：
web 层不许写 SQL（模块契约第五节），所以读的形状在这里定死。
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from itertools import pairwise
from pathlib import Path
from typing import Final, Literal, cast

from cull import signals, video
from cull.cluster import TakenAt

_BASELINE_VERSION = 1

# M0 的形状。旧库上重放是空操作（IF NOT EXISTS），新库上它就是地基。
_BASELINE_DDL = """
CREATE TABLE IF NOT EXISTS photo (
    id           INTEGER PRIMARY KEY,
    path         TEXT    NOT NULL UNIQUE,
    size         INTEGER NOT NULL,
    mtime_ns     INTEGER NOT NULL,
    content_hash TEXT    NOT NULL,
    indexed_at   TEXT    NOT NULL
);

-- 跳过记账：同一个路径只有一行，重复扫描只累加 times_seen，
-- 免得"跳过"这份事实把库撑大、也让第二次 scan 的输出保持可比。
CREATE TABLE IF NOT EXISTS scan_skip (
    path          TEXT    PRIMARY KEY,
    reason        TEXT    NOT NULL,
    detail        TEXT,
    first_seen_at TEXT    NOT NULL,
    last_seen_at  TEXT    NOT NULL,
    times_seen    INTEGER NOT NULL
);

-- 只记标记，不落任何文件系统动作（P2：永不真删）。
-- undone_at：撤销就地打戳（NULL = 仍然有效）。M0 不需要"指向撤销记录"的指针：
-- 一次撤销之后就回到"未决策"，没有"再撤销撤销"这回事。
CREATE TABLE IF NOT EXISTS decision (
    id        INTEGER PRIMARY KEY,
    photo_id  INTEGER NOT NULL REFERENCES photo(id),
    action    TEXT    NOT NULL CHECK (action IN ('keep', 'drop')),
    at        TEXT    NOT NULL,
    undone_at TEXT
);
"""

# M1：时间三列 + 亚秒位 + 设备键 + 尺寸；metadata_extracted 是复用判据的第四维，
# 否则 M0 的旧行会被 (size, mtime_ns) 假复用成"永远没有 EXIF"。
_M1_DDL = """
ALTER TABLE photo ADD COLUMN width INTEGER;
ALTER TABLE photo ADD COLUMN height INTEGER;
ALTER TABLE photo ADD COLUMN device_key TEXT;
ALTER TABLE photo ADD COLUMN taken_local TEXT;
ALTER TABLE photo ADD COLUMN taken_offset TEXT;
ALTER TABLE photo ADD COLUMN taken_at_utc TEXT;
ALTER TABLE photo ADD COLUMN subsec TEXT;
ALTER TABLE photo ADD COLUMN subsec_known INTEGER NOT NULL DEFAULT 0;
ALTER TABLE photo ADD COLUMN metadata_extracted INTEGER NOT NULL DEFAULT 0;

-- 切簇结果。整表重建（见 group.py），所以这里只需要"哪张照片属于哪一簇"。
-- 簇的跨度/间隔/设备从成员行派生，不落列：派生值一旦落库就会和成员分叉。
CREATE TABLE IF NOT EXISTS photo_group (
    id     INTEGER PRIMARY KEY,
    reason TEXT    NOT NULL CHECK (reason IN ('time-window', 'no-time'))
);

CREATE TABLE IF NOT EXISTS group_member (
    group_id INTEGER NOT NULL REFERENCES photo_group(id) ON DELETE CASCADE,
    photo_id INTEGER NOT NULL UNIQUE REFERENCES photo(id),
    PRIMARY KEY (group_id, photo_id)
);

-- 每次 scan 一行。页面抬头要显示 excluded 计数，而 review 不做枚举，
-- 所以这份事实必须由 scan 落库，不能现场重算。
CREATE TABLE IF NOT EXISTS scan_run (
    id         INTEGER PRIMARY KEY,
    folder     TEXT    NOT NULL,
    scanned_at TEXT    NOT NULL,
    photos     INTEGER NOT NULL,
    hashed     INTEGER NOT NULL,
    unchanged  INTEGER NOT NULL,
    skipped    INTEGER NOT NULL,
    videos     INTEGER NOT NULL,
    png        INTEGER NOT NULL,
    raw        INTEGER NOT NULL,
    sidecars   INTEGER NOT NULL
);
"""

_M2_DDL = """
CREATE TABLE IF NOT EXISTS group_run (
    id         INTEGER PRIMARY KEY,
    grouped_at TEXT    NOT NULL,
    window_s   INTEGER NOT NULL,
    max_span_s INTEGER NOT NULL,
    clusters   INTEGER NOT NULL,
    photos     INTEGER NOT NULL,
    no_time    INTEGER NOT NULL
);
"""

_PHOTO_MARK_DDL = """
CREATE TABLE IF NOT EXISTS photo_mark (
    id INTEGER PRIMARY KEY,
    photo_id INTEGER NOT NULL REFERENCES photo(id),
    kind TEXT NOT NULL CHECK (kind IN ('star', 'lock')),
    at TEXT NOT NULL,
    undone_at TEXT
);
CREATE UNIQUE INDEX ux_photo_mark_active
    ON photo_mark(photo_id, kind) WHERE undone_at IS NULL;
"""

# M2-1：瑕疵信号的数值、一次评分运行的参数、人的表态、以及一条暂时没人读的 pHash。
# 为什么 tag 不落库、phash 为什么是 BLOB：见 m2-plan §4.2 / §4.5。
_SCORE_DDL = """
CREATE TABLE IF NOT EXISTS rate_run (
    id INTEGER PRIMARY KEY,
    scored_at TEXT NOT NULL,
    algo TEXT NOT NULL,
    cutoffs TEXT NOT NULL,
    photos INTEGER NOT NULL,
    computed INTEGER NOT NULL,
    reused INTEGER NOT NULL,
    unreadable INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS score (
    photo_id INTEGER NOT NULL REFERENCES photo(id),
    signal TEXT NOT NULL CHECK (signal IN ('sharpness', 'highlight_clip', 'shadow_clip')),
    value REAL NOT NULL,
    algo TEXT NOT NULL,
    computed_at TEXT NOT NULL,
    PRIMARY KEY (photo_id, signal)
);

CREATE TABLE IF NOT EXISTS photo_hash (
    photo_id INTEGER PRIMARY KEY REFERENCES photo(id),
    phash BLOB NOT NULL,
    algo TEXT NOT NULL,
    computed_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS signal_verdict (
    id INTEGER PRIMARY KEY,
    photo_id INTEGER NOT NULL REFERENCES photo(id),
    signal TEXT NOT NULL CHECK (signal IN ('sharpness', 'highlight_clip', 'shadow_clip')),
    verdict TEXT NOT NULL CHECK (verdict IN ('agree', 'disagree')),
    value_at REAL NOT NULL,
    algo_at TEXT NOT NULL,
    at TEXT NOT NULL,
    undone_at TEXT
);
CREATE UNIQUE INDEX ux_signal_verdict_active
    ON signal_verdict(photo_id, signal) WHERE undone_at IS NULL;
"""

# M2.5：试用轨迹。记的是"当时看到的东西"，所以 cluster_id / photo_id 不加外键：
# group_id 重切后会指向另一个簇，外键会逼着历史跟着变。
_TRIAL_DDL = """
CREATE TABLE IF NOT EXISTS trial_event (
    id INTEGER PRIMARY KEY,
    session_id TEXT NOT NULL,
    seq INTEGER NOT NULL,
    at TEXT NOT NULL,
    client_ms INTEGER NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN (
        'session_start', 'session_end', 'focus', 'mark', 'filter',
        'diagnostic', 'note', 'defer')),
    cluster_id INTEGER,
    photo_id INTEGER,
    payload TEXT NOT NULL DEFAULT '{}'
);
CREATE UNIQUE INDEX ux_trial_event_seq ON trial_event(session_id, seq);
"""

# M2.6：批量标不要的批次。一次批量写入有身份，撤销时只回放该批写下的那些行。
_BATCH_DDL = """
CREATE TABLE IF NOT EXISTS mark_batch (
    id INTEGER PRIMARY KEY,
    at TEXT NOT NULL,
    action TEXT NOT NULL CHECK (action IN ('drop')),
    requested INTEGER NOT NULL,
    applied INTEGER NOT NULL,
    skipped_locked INTEGER NOT NULL,
    skipped_already INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS mark_batch_item (
    batch_id INTEGER NOT NULL REFERENCES mark_batch(id),
    photo_id INTEGER NOT NULL REFERENCES photo(id),
    decision_id INTEGER NOT NULL REFERENCES decision(id),
    PRIMARY KEY (batch_id, photo_id)
);
"""

# M2.6：组级复核。锚点用**照片**而不是 group_id（group_id 重切后会复用），
# member_ids 是当时的成员快照：集合一变，旧复核自动失效。
_GROUP_REVIEW_DDL = """
CREATE TABLE IF NOT EXISTS group_review (
    id INTEGER PRIMARY KEY,
    anchor_photo_id INTEGER NOT NULL REFERENCES photo(id),
    member_ids TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('done', 'later')),
    at TEXT NOT NULL,
    undone_at TEXT
);
CREATE UNIQUE INDEX ux_group_review_active
    ON group_review(anchor_photo_id) WHERE undone_at IS NULL;
"""

_PHOTO_VIEW_DDL = """
CREATE TABLE IF NOT EXISTS photo_view (
    photo_id INTEGER PRIMARY KEY REFERENCES photo(id)
);
"""

_GROUP_FEEDBACK_DDL = """
CREATE TABLE IF NOT EXISTS group_feedback (
    id INTEGER PRIMARY KEY,
    photo_id INTEGER NOT NULL REFERENCES photo(id),
    kind TEXT NOT NULL CHECK (kind IN ('mismerge', 'missed')),
    member_ids TEXT NOT NULL,
    at TEXT NOT NULL,
    undone_at TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_group_feedback_active
    ON group_feedback(photo_id, kind) WHERE undone_at IS NULL;
"""

_MISSING_PHOTO_DDL = """
ALTER TABLE photo ADD COLUMN missing_at TEXT;
ALTER TABLE scan_run ADD COLUMN missing INTEGER NOT NULL DEFAULT 0;
CREATE TABLE IF NOT EXISTS mark_batch_review (
    batch_id INTEGER PRIMARY KEY REFERENCES mark_batch(id),
    anchor_photo_id INTEGER NOT NULL REFERENCES photo(id)
);
"""

_QUARANTINE_DDL = """
CREATE TABLE IF NOT EXISTS quarantine_batch (
    id          INTEGER PRIMARY KEY,
    created_at  TEXT    NOT NULL,
    dir_name    TEXT    NOT NULL UNIQUE,
    trash_root  TEXT,
    moved       INTEGER NOT NULL,
    skipped     INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS quarantine_item (
    id              INTEGER PRIMARY KEY,
    batch_id        INTEGER NOT NULL REFERENCES quarantine_batch(id),
    photo_id        INTEGER NOT NULL REFERENCES photo(id),
    decision_id     INTEGER NOT NULL REFERENCES decision(id),
    original_path   TEXT    NOT NULL,
    quarantine_path TEXT    NOT NULL,
    content_hash    TEXT    NOT NULL,
    moved_at        TEXT    NOT NULL,
    restored_at     TEXT,
    restore_reason  TEXT
);

CREATE UNIQUE INDEX IF NOT EXISTS ux_quarantine_item_active
    ON quarantine_item(photo_id) WHERE restored_at IS NULL;
"""

_VISUAL_CLUSTER_DDL = """
PRAGMA foreign_keys = OFF;

CREATE TABLE photo_group_v13 (
    id     INTEGER PRIMARY KEY,
    reason TEXT    NOT NULL CHECK (
        reason IN ('time-window', 'no-time', 'near-duplicate', 'visual-similar')
    )
);
INSERT INTO photo_group_v13 (id, reason) SELECT id, reason FROM photo_group;
DROP TABLE photo_group;
ALTER TABLE photo_group_v13 RENAME TO photo_group;

PRAGMA foreign_keys = ON;

ALTER TABLE group_run ADD COLUMN mode TEXT NOT NULL DEFAULT 'time';
ALTER TABLE group_run ADD COLUMN phash_threshold INTEGER;
ALTER TABLE group_run ADD COLUMN visual_threshold REAL;
ALTER TABLE group_run ADD COLUMN max_group_size INTEGER;
ALTER TABLE group_run ADD COLUMN visual_algo TEXT;

CREATE TABLE IF NOT EXISTS embedding (
    photo_id    INTEGER NOT NULL REFERENCES photo(id),
    kind        TEXT    NOT NULL,
    dim         INTEGER NOT NULL,
    vec         BLOB    NOT NULL,
    computed_at TEXT    NOT NULL,
    PRIMARY KEY (photo_id, kind)
);

CREATE TABLE IF NOT EXISTS embed_run (
    id          INTEGER PRIMARY KEY,
    embedded_at TEXT    NOT NULL,
    kind        TEXT    NOT NULL,
    dim         INTEGER NOT NULL,
    photos      INTEGER NOT NULL,
    computed    INTEGER NOT NULL,
    reused      INTEGER NOT NULL,
    unreadable  INTEGER NOT NULL
);
"""

# v14：苹果导出目录的伴生文件。**不进 photo 表** —— 进了会污染 total_photos、
# 审片进度分母、时间窗分组（.MOV 没有 EXIF）与 Pillow 像素评分。
_COMPANION_DDL = """
CREATE TABLE IF NOT EXISTS companion (
    id         INTEGER PRIMARY KEY,
    photo_id   INTEGER NOT NULL REFERENCES photo(id),
    kind       TEXT    NOT NULL CHECK (kind IN ('live-photo', 'edit-record', 'edited-render')),
    path       TEXT    NOT NULL UNIQUE,
    size       INTEGER NOT NULL,
    mtime_ns   INTEGER NOT NULL,
    bound_at   TEXT    NOT NULL,
    missing_at TEXT
);

CREATE INDEX IF NOT EXISTS ix_companion_photo ON companion(photo_id);

CREATE TABLE IF NOT EXISTS quarantine_companion (
    id              INTEGER PRIMARY KEY,
    item_id         INTEGER NOT NULL REFERENCES quarantine_item(id),
    batch_id        INTEGER NOT NULL REFERENCES quarantine_batch(id),
    companion_id    INTEGER NOT NULL REFERENCES companion(id),
    kind            TEXT    NOT NULL CHECK (kind IN ('live-photo', 'edit-record', 'edited-render')),
    original_path   TEXT    NOT NULL,
    quarantine_path TEXT    NOT NULL,
    moved_at        TEXT    NOT NULL,
    restored_at     TEXT
);

CREATE INDEX IF NOT EXISTS ix_quarantine_companion_item ON quarantine_companion(item_id);
"""

_VIDEO_DDL = """
ALTER TABLE photo ADD COLUMN media_kind  TEXT NOT NULL DEFAULT 'photo'
    CHECK (media_kind IN ('photo', 'video'));
ALTER TABLE photo ADD COLUMN duration_ms INTEGER;
ALTER TABLE photo ADD COLUMN video_codec TEXT;
"""

_SEMANTIC_SEARCH_DDL = """
CREATE TABLE IF NOT EXISTS video_frame_embedding (
    photo_id    INTEGER NOT NULL REFERENCES photo(id),
    offset_ms   INTEGER NOT NULL CHECK (offset_ms >= 0),
    kind        TEXT    NOT NULL,
    dim         INTEGER NOT NULL,
    vec         BLOB    NOT NULL,
    computed_at TEXT    NOT NULL,
    PRIMARY KEY (photo_id, offset_ms, kind)
);
CREATE INDEX IF NOT EXISTS idx_vfe_kind_photo
    ON video_frame_embedding (kind, photo_id);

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

_VIDEO_TRIM_DDL = """
CREATE TABLE IF NOT EXISTS video_trim (
    photo_id   INTEGER PRIMARY KEY REFERENCES photo(id),
    start_ms   INTEGER NOT NULL CHECK (start_ms >= 0),
    end_ms     INTEGER NOT NULL CHECK (end_ms > start_ms),
    updated_at TEXT    NOT NULL
);

PRAGMA foreign_keys = OFF;

CREATE TABLE quarantine_item_v17 (
    id               INTEGER PRIMARY KEY,
    batch_id         INTEGER NOT NULL REFERENCES quarantine_batch(id),
    photo_id         INTEGER NOT NULL REFERENCES photo(id),
    decision_id      INTEGER REFERENCES decision(id),
    original_path    TEXT    NOT NULL,
    quarantine_path  TEXT    NOT NULL,
    content_hash     TEXT    NOT NULL,
    moved_at         TEXT    NOT NULL,
    restored_at      TEXT,
    restore_reason   TEXT,
    action           TEXT    NOT NULL DEFAULT 'drop' CHECK (action IN ('drop', 'trim')),
    derived_photo_id INTEGER REFERENCES photo(id)
);

INSERT INTO quarantine_item_v17 (
    id, batch_id, photo_id, decision_id, original_path, quarantine_path,
    content_hash, moved_at, restored_at, restore_reason, action, derived_photo_id
)
SELECT id, batch_id, photo_id, decision_id, original_path, quarantine_path,
       content_hash, moved_at, restored_at, restore_reason, 'drop', NULL
FROM quarantine_item;

DROP TABLE quarantine_item;
ALTER TABLE quarantine_item_v17 RENAME TO quarantine_item;

CREATE UNIQUE INDEX IF NOT EXISTS ux_quarantine_item_active
    ON quarantine_item(photo_id) WHERE restored_at IS NULL;

PRAGMA foreign_keys = ON;
"""

_CAPTION_DDL = """
CREATE TABLE IF NOT EXISTS photo_caption (
    photo_id      INTEGER PRIMARY KEY REFERENCES photo(id) ON DELETE CASCADE,
    model_kind    TEXT    NOT NULL,
    summary       TEXT    NOT NULL,
    tags          TEXT    NOT NULL,
    scene         TEXT    NOT NULL,
    ocr_text      TEXT    NOT NULL,
    search_tokens TEXT    NOT NULL,
    computed_at   TEXT    NOT NULL
);

CREATE VIRTUAL TABLE IF NOT EXISTS photo_caption_fts USING fts5(
    photo_id UNINDEXED,
    search_tokens
);
"""

_PERSON_OBJECT_DDL = """
CREATE TABLE IF NOT EXISTS person_cluster (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL DEFAULT "",
    cover_face_id INTEGER,
    photo_count INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS face_detection (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    photo_id INTEGER NOT NULL REFERENCES photo(id) ON DELETE CASCADE,
    bbox_json TEXT NOT NULL,
    dim INTEGER NOT NULL,
    embedding BLOB NOT NULL,
    cluster_id INTEGER REFERENCES person_cluster(id) ON DELETE SET NULL,
    det_score REAL NOT NULL,
    model_kind TEXT NOT NULL,
    computed_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_face_detection_photo ON face_detection(photo_id);
CREATE INDEX IF NOT EXISTS idx_face_detection_cluster ON face_detection(cluster_id);

CREATE TABLE IF NOT EXISTS photo_object (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    photo_id INTEGER NOT NULL REFERENCES photo(id) ON DELETE CASCADE,
    label TEXT NOT NULL,
    label_zh TEXT NOT NULL DEFAULT "",
    confidence REAL NOT NULL,
    bbox_json TEXT NOT NULL,
    model_kind TEXT NOT NULL,
    computed_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_photo_object_photo ON photo_object(photo_id);
CREATE INDEX IF NOT EXISTS idx_photo_object_label ON photo_object(label);
CREATE INDEX IF NOT EXISTS idx_photo_object_label_zh ON photo_object(label_zh);
"""

_VIDEO_TECH_DDL = """
ALTER TABLE photo ADD COLUMN fps REAL;
ALTER TABLE photo ADD COLUMN hdr_format TEXT
    CHECK (hdr_format IS NULL OR hdr_format IN ('sdr', 'hlg', 'pq', 'dovi'));
ALTER TABLE photo ADD COLUMN has_audio INTEGER
    CHECK (has_audio IS NULL OR has_audio IN (0, 1));
"""

_MIGRATIONS: tuple[tuple[int, str], ...] = (
    (2, _M1_DDL),
    (3, _M2_DDL),
    (4, _PHOTO_MARK_DDL),
    (5, _SCORE_DDL),
    (6, _TRIAL_DDL),
    (7, _BATCH_DDL),
    (8, _GROUP_REVIEW_DDL),
    (9, _PHOTO_VIEW_DDL),
    (10, _GROUP_FEEDBACK_DDL),
    (11, _MISSING_PHOTO_DDL),
    (12, _QUARANTINE_DDL),
    (13, _VISUAL_CLUSTER_DDL),
    (14, _COMPANION_DDL),
    (15, _VIDEO_DDL),
    (16, _SEMANTIC_SEARCH_DDL),
    (17, _VIDEO_TRIM_DDL),
    (18, _CAPTION_DDL),
    (19, _PERSON_OBJECT_DDL),
    (20, _VIDEO_TECH_DDL),
)
_LATEST_VERSION = _MIGRATIONS[-1][0]
SCHEMA_VERSION: Final = _LATEST_VERSION


def connect(db_path: Path) -> sqlite3.Connection:
    """打开（必要时新建）数据库，并把 schema 升到最新版本。"""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(db_path)
    connection.execute("PRAGMA foreign_keys = ON")
    connection.executescript(_BASELINE_DDL)
    _migrate(connection)
    connection.commit()
    return connection


def _migrate(connection: sqlite3.Connection) -> None:
    """按 ``PRAGMA user_version`` 前进。0 表示"基线表已经在了，只是没记版本"。"""
    row = connection.execute("PRAGMA user_version").fetchone()
    version: int = row[0] if row is not None else 0
    if version == 0:
        version = _BASELINE_VERSION
        connection.execute(f"PRAGMA user_version = {version}")
    for target, script in _MIGRATIONS:
        if target > version:
            connection.executescript(script)
            # PRAGMA 不支持占位符；target 来自本文件的常量，不是外部输入。
            connection.execute(f"PRAGMA user_version = {target}")


# ----------------------------------------------------------- 视频无损裁剪（v17）


def estimate_trim_saved_bytes(
    size: int, duration_ms: int, start_ms: int, end_ms: int
) -> int:
    """按保留时长比例估算无损流拷贝可省下的字节数（边界兜底 >= 0）。"""
    if size <= 0 or duration_ms <= 0:
        return 0
    kept_ratio = (end_ms - start_ms) / duration_ms
    return max(0, round(size * (1 - kept_ratio)))


@dataclass(frozen=True)
class VideoTrim:
    photo_id: int
    start_ms: int
    end_ms: int
    updated_at: str
    estimated_saved_bytes: int

    def as_payload(self) -> dict[str, object]:
        return {
            "photo_id": self.photo_id,
            "start_ms": self.start_ms,
            "end_ms": self.end_ms,
            "updated_at": self.updated_at,
            "estimated_saved_bytes": self.estimated_saved_bytes,
        }


@dataclass(frozen=True)
class PendingTrim:
    photo_id: int
    path: str
    size: int
    duration_ms: int
    start_ms: int
    end_ms: int
    updated_at: str
    estimated_saved_bytes: int
    content_hash: str
    starred: bool
    locked: bool


@dataclass(frozen=True)
class TrimRegistration:
    new_photo_id: int
    reused_frames: int


def upsert_video_trim(
    db_path: Path, photo_id: int, *, start_ms: int, end_ms: int
) -> VideoTrim:
    """记录或更新一条独立视频的待裁剪区间；只写库，不碰磁盘。"""
    with connect(db_path.resolve()) as db:
        row = db.execute(
            "SELECT p.size, p.media_kind, p.duration_ms, p.missing_at,"
            " EXISTS(SELECT 1 FROM quarantine_item q"
            "   WHERE q.photo_id = p.id AND q.restored_at IS NULL)"
            " FROM photo p WHERE p.id = ?",
            (photo_id,),
        ).fetchone()
        if row is None:
            raise LookupError(f"库里没有 id={photo_id} 的照片")
        size = int(row[0])
        media_kind = str(row[1])
        duration_ms = _opt_int(row[2])
        missing_at = _opt_str(row[3])
        quarantined = bool(row[4])
        if missing_at is not None or quarantined:
            raise ValueError("目标已缺失或处于隔离区，不能设置裁剪区间")
        if media_kind != "video":
            raise ValueError("仅独立视频支持无损裁剪")
        if duration_ms is None or duration_ms <= 0:
            raise ValueError("视频缺少有效时长，不能设置裁剪区间")
        if not (0 <= start_ms < end_ms <= duration_ms):
            raise ValueError("裁剪区间不合法：需满足 0 <= start_ms < end_ms <= duration_ms")
        if start_ms == 0 and end_ms == duration_ms:
            raise ValueError("裁剪区间不能覆盖全长")
        updated_at = datetime.now(UTC).isoformat(timespec="seconds")
        db.execute(
            "INSERT INTO video_trim (photo_id, start_ms, end_ms, updated_at)"
            " VALUES (?, ?, ?, ?)"
            " ON CONFLICT(photo_id) DO UPDATE SET"
            " start_ms = excluded.start_ms, end_ms = excluded.end_ms,"
            " updated_at = excluded.updated_at",
            (photo_id, start_ms, end_ms, updated_at),
        )
    return VideoTrim(
        photo_id=photo_id,
        start_ms=start_ms,
        end_ms=end_ms,
        updated_at=updated_at,
        estimated_saved_bytes=estimate_trim_saved_bytes(
            size, duration_ms, start_ms, end_ms
        ),
    )


def clear_video_trim(db_path: Path, photo_id: int) -> bool:
    """清除待裁剪标记（幂等）；返回清除前是否存在记录。"""
    with connect(db_path.resolve()) as db:
        cursor = db.execute("DELETE FROM video_trim WHERE photo_id = ?", (photo_id,))
        return cursor.rowcount > 0


def list_pending_trims(conn: sqlite3.Connection) -> list[PendingTrim]:
    """列出活跃且应执行的待裁剪视频（淘汰优先：未锁定的 drop 排除）。"""
    rows = conn.execute(
        """
        SELECT vt.photo_id, p.path, p.size, p.duration_ms,
               vt.start_ms, vt.end_ms, vt.updated_at, p.content_hash,
               EXISTS(SELECT 1 FROM photo_mark pm
                      WHERE pm.photo_id = p.id AND pm.kind = 'star'
                        AND pm.undone_at IS NULL),
               EXISTS(SELECT 1 FROM photo_mark pm
                      WHERE pm.photo_id = p.id AND pm.kind = 'lock'
                        AND pm.undone_at IS NULL)
        FROM video_trim vt
        JOIN photo p ON p.id = vt.photo_id
        WHERE p.missing_at IS NULL
          AND p.media_kind = 'video'
          AND p.duration_ms IS NOT NULL AND p.duration_ms > 0
          AND NOT EXISTS (
              SELECT 1 FROM quarantine_item qi
              WHERE qi.photo_id = p.id AND qi.restored_at IS NULL
          )
          AND (
              EXISTS(SELECT 1 FROM photo_mark pm
                     WHERE pm.photo_id = p.id AND pm.kind = 'lock'
                       AND pm.undone_at IS NULL)
              OR NOT EXISTS (
                  SELECT 1 FROM decision d
                  WHERE d.photo_id = p.id AND d.undone_at IS NULL
                    AND d.action = 'drop'
                    AND d.id = (
                        SELECT MAX(id) FROM decision
                        WHERE photo_id = p.id AND undone_at IS NULL
                    )
              )
          )
        ORDER BY vt.photo_id
        """
    ).fetchall()
    pending: list[PendingTrim] = []
    for row in rows:
        duration_ms = int(row[3])
        start_ms = int(row[4])
        end_ms = int(row[5])
        size = int(row[2])
        pending.append(
            PendingTrim(
                photo_id=int(row[0]),
                path=str(row[1]),
                size=size,
                duration_ms=duration_ms,
                start_ms=start_ms,
                end_ms=end_ms,
                updated_at=str(row[6]),
                estimated_saved_bytes=estimate_trim_saved_bytes(
                    size, duration_ms, start_ms, end_ms
                ),
                content_hash=str(row[7]),
                starred=bool(row[8]),
                locked=bool(row[9]),
            )
        )
    return pending


def register_trimmed_video(
    conn: sqlite3.Connection,
    *,
    source_photo_id: int,
    new_path: str,
    size: int,
    mtime_ns: int,
    content_hash: str,
    width: int | None,
    height: int | None,
    duration_ms: int | None,
    video_codec: str | None,
    actual_start_ms: int,
    actual_end_ms: int,
    taken_local: str | None = None,
    taken_at_utc: str | None = None,
    device_key: str | None = None,
    fps: float | None = None,
    hdr_format: str | None = None,
    has_audio: bool | None = None,
) -> TrimRegistration:
    """在调用方事务内把新成片入库，并继承原片的标注、场地与窗口内语义向量。"""
    source = conn.execute(
        "SELECT taken_local, taken_offset, taken_at_utc, subsec, subsec_known, device_key"
        " FROM photo WHERE id = ?",
        (source_photo_id,),
    ).fetchone()
    if source is None:
        raise LookupError(f"库里没有 id={source_photo_id} 的源视频")
    now_iso = datetime.now(UTC).isoformat(timespec="seconds")
    resolved_local = taken_local if taken_local is not None else _opt_str(source[0])
    resolved_offset = _opt_str(source[1])
    resolved_utc = taken_at_utc if taken_at_utc is not None else _opt_str(source[2])
    resolved_subsec = _opt_str(source[3])
    resolved_subsec_known = bool(source[4])
    resolved_device = device_key if device_key is not None else _opt_str(source[5])

    new_row = conn.execute(
        """
        INSERT INTO photo (
            path, size, mtime_ns, content_hash, indexed_at,
            width, height, device_key,
            taken_local, taken_offset, taken_at_utc, subsec, subsec_known,
            metadata_extracted, missing_at, media_kind, duration_ms, video_codec,
            fps, hdr_format, has_audio
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, NULL, 'video', ?, ?, ?, ?, ?)
        RETURNING id
        """,
        (
            new_path,
            size,
            mtime_ns,
            content_hash,
            now_iso,
            width,
            height,
            resolved_device,
            resolved_local,
            resolved_offset,
            resolved_utc,
            resolved_subsec,
            int(resolved_subsec_known),
            duration_ms,
            video_codec,
            fps,
            hdr_format,
            None if has_audio is None else int(has_audio),
        ),
    ).fetchone()
    if new_row is None:
        raise RuntimeError("写入裁剪后的 photo 失败")
    new_photo_id = int(new_row[0])

    conn.execute(
        "INSERT INTO photo_place (photo_id, lat, lon, place_name, source, updated_at)"
        " SELECT ?, lat, lon, place_name, source, updated_at"
        " FROM photo_place WHERE photo_id = ?",
        (new_photo_id, source_photo_id),
    )

    conn.execute(
        "INSERT OR IGNORE INTO group_member (group_id, photo_id)"
        " SELECT group_id, ? FROM group_member WHERE photo_id = ?",
        (new_photo_id, source_photo_id),
    )

    marks = conn.execute(
        "SELECT kind FROM photo_mark WHERE photo_id = ? AND undone_at IS NULL"
        " ORDER BY id",
        (source_photo_id,),
    ).fetchall()
    for mark_row in marks:
        conn.execute(
            "INSERT INTO photo_mark (photo_id, kind, at) VALUES (?, ?, ?)",
            (new_photo_id, str(mark_row[0]), now_iso),
        )

    decision_row = conn.execute(
        "SELECT action FROM decision WHERE photo_id = ? AND undone_at IS NULL"
        " ORDER BY id DESC LIMIT 1",
        (source_photo_id,),
    ).fetchone()
    if decision_row is not None and str(decision_row[0]) == "keep":
        conn.execute(
            "INSERT INTO decision (photo_id, action, at) VALUES (?, 'keep', ?)",
            (new_photo_id, now_iso),
        )

    shifted = conn.execute(
        "INSERT OR IGNORE INTO video_frame_embedding"
        " (photo_id, offset_ms, kind, dim, vec, computed_at)"
        " SELECT ?, offset_ms - ?, kind, dim, vec, computed_at"
        " FROM video_frame_embedding"
        " WHERE photo_id = ? AND offset_ms >= ? AND offset_ms <= ?",
        (
            new_photo_id,
            actual_start_ms,
            source_photo_id,
            actual_start_ms,
            actual_end_ms,
        ),
    )
    reused_frames = max(0, int(shifted.rowcount))

    conn.execute("DELETE FROM video_trim WHERE photo_id = ?", (source_photo_id,))
    return TrimRegistration(new_photo_id=new_photo_id, reused_frames=reused_frames)


# ------------------------------------------------ 视频底层元数据回填（v20）


@dataclass(frozen=True)
class VideoTechBackfill:
    """一条等待轻量补探测的活跃视频（只带定位所需字段）。"""

    photo_id: int
    path: str


def active_videos_missing_tech(db: sqlite3.Connection) -> tuple[VideoTechBackfill, ...]:
    """活跃视频中仍缺 fps / hdr_format / has_audio 任一列的行。"""
    rows = db.execute(
        "SELECT id, path FROM photo"
        " WHERE media_kind = 'video' AND missing_at IS NULL"
        "   AND (fps IS NULL OR hdr_format IS NULL OR has_audio IS NULL)"
        " ORDER BY id"
    ).fetchall()
    return tuple(
        VideoTechBackfill(photo_id=int(row[0]), path=str(row[1])) for row in rows
    )


def fill_missing_video_tech(
    db: sqlite3.Connection,
    photo_id: int,
    *,
    fps: float | None,
    hdr_format: str | None,
    has_audio: bool | None,
) -> None:
    """只填空缺列（COALESCE 保留已有非空值），不碰任何其他列。"""
    db.execute(
        "UPDATE photo SET fps = COALESCE(fps, ?),"
        " hdr_format = COALESCE(hdr_format, ?),"
        " has_audio = COALESCE(has_audio, ?)"
        " WHERE id = ? AND media_kind = 'video'",
        (
            fps,
            hdr_format,
            None if has_audio is None else int(has_audio),
            photo_id,
        ),
    )


# --------------------------------------------------------------- 伴生文件（v14）


MediaKind = Literal["photo", "video"]
CompanionKind = Literal["live-photo", "edit-record", "edited-render"]
COMPANION_KINDS: tuple[CompanionKind, ...] = ("live-photo", "edit-record", "edited-render")


@dataclass(frozen=True)
class PhotoFileInfo:
    """单条媒体文件的路径、类型与时长（供缩略图、原图与视频流路由使用）。"""

    path: Path
    media_kind: MediaKind
    duration_ms: int | None


@dataclass(frozen=True)
class CompanionRecord:
    """一条绑定的伴生文件。``missing_at`` 非空 = 盘上暂时不在（行保留，P2）。"""

    id: int
    photo_id: int
    kind: CompanionKind
    path: str
    size: int
    mtime_ns: int
    missing_at: str | None = None

    def as_payload(self) -> dict[str, object]:
        return {
            "id": self.id,
            "photo_id": self.photo_id,
            "kind": self.kind,
            "path": self.path,
            "size": self.size,
            "mtime_ns": self.mtime_ns,
            "missing_at": self.missing_at,
        }


def companions_for_photo(
    db: sqlite3.Connection, photo_id: int
) -> tuple[CompanionRecord, ...]:
    """一张主图当前仍在盘上的伴生文件（按 kind 顺序、再按路径）。"""
    rows = db.execute(
        "SELECT id, photo_id, kind, path, size, mtime_ns, missing_at FROM companion"
        " WHERE photo_id = ? AND missing_at IS NULL",
        (photo_id,),
    ).fetchall()
    return _sorted_companions(_companion_of_row(row) for row in rows)


def active_companions(db: sqlite3.Connection) -> dict[int, tuple[CompanionRecord, ...]]:
    """整页一次读全：photo_id → 活跃伴生。session 不为每张照片再查库。"""
    buckets: dict[int, list[CompanionRecord]] = {}
    for row in db.execute(
        "SELECT id, photo_id, kind, path, size, mtime_ns, missing_at FROM companion"
        " WHERE missing_at IS NULL"
    ):
        record = _companion_of_row(row)
        buckets.setdefault(record.photo_id, []).append(record)
    return {photo_id: _sorted_companions(records) for photo_id, records in buckets.items()}


def companion_counts(db: sqlite3.Connection) -> dict[str, int]:
    """活跃伴生按 kind 汇总；三种都出现，缺失的记 0，报告字段才是稳定的。"""
    counts: dict[str, int] = dict.fromkeys(COMPANION_KINDS, 0)
    rows = db.execute(
        "SELECT c.kind, COUNT(*) FROM companion c JOIN photo p ON p.id = c.photo_id"
        " WHERE c.missing_at IS NULL AND p.missing_at IS NULL GROUP BY c.kind"
    ).fetchall()
    for kind, total in rows:
        counts[cast(CompanionKind, str(kind))] = int(total)
    return counts


def _companion_of_row(row: tuple[object, ...]) -> CompanionRecord:
    return CompanionRecord(
        id=_require_int(row[0]),
        photo_id=_require_int(row[1]),
        kind=cast(CompanionKind, str(row[2])),
        path=str(row[3]),
        size=_require_int(row[4]),
        mtime_ns=_require_int(row[5]),
        missing_at=_opt_str(row[6]),
    )


def _sorted_companions(records: Iterable[CompanionRecord]) -> tuple[CompanionRecord, ...]:
    return tuple(
        sorted(records, key=lambda record: (COMPANION_KINDS.index(record.kind), record.path))
    )


# --------------------------------------------------------------------- 页面读接口


@dataclass(frozen=True)
class ScanSummary:
    folder: str
    photos: int
    skipped: int
    videos: int
    png: int
    raw: int
    sidecars: int
    missing: int = 0
    quarantined: int = 0

    def as_payload(self) -> dict[str, object]:
        return {
            "folder": self.folder,
            "photos": self.photos,
            "skipped": self.skipped,
            "missing": self.missing,
            "quarantined": self.quarantined,
            "excluded": {
                "videos": self.videos,
                "png": self.png,
                "raw": self.raw,
                "sidecars": self.sidecars,
            },
        }


@dataclass(frozen=True)
class GroupSummary:
    id: int
    reason: str
    size: int
    started_at: str | None
    span_s: float | None
    max_gap_s: float | None
    device_key: str | None
    offset: str | None
    decided: int

    def as_payload(self) -> dict[str, object]:
        return {
            "id": self.id,
            "reason": self.reason,
            "size": self.size,
            "started_at": self.started_at,
            "span_s": self.span_s,
            "max_gap_s": self.max_gap_s,
            "device_key": self.device_key,
            "offset": self.offset,
            "decided": self.decided,
        }


@dataclass(frozen=True)
class ResumePoint:
    """上次停在哪：由轨迹里最近一次 focus 事件算出，页面据此"接着干"。"""

    group_id: int
    photo_id: int
    at: str

    def as_payload(self) -> dict[str, object]:
        return {"group_id": self.group_id, "photo_id": self.photo_id, "at": self.at}


@dataclass(frozen=True)
class ReviewCounts:
    done: int
    later: int
    stale: int
    total: int

    def as_payload(self) -> dict[str, int]:
        return {
            "done": self.done,
            "later": self.later,
            "stale": self.stale,
            "total": self.total,
        }


@dataclass(frozen=True)
class GroupReviewSummary:
    """当前组复核状态与逐张已看记录，均不依赖照片标记。"""

    statuses: dict[int, str]
    stale: tuple[int, ...]
    counts: ReviewCounts
    viewed: tuple[int, ...]

    def as_payload(self) -> dict[str, object]:
        return {
            "statuses": {str(group_id): status for group_id, status in self.statuses.items()},
            "stale": list(self.stale),
            "counts": self.counts.as_payload(),
            "viewed": list(self.viewed),
        }


@dataclass(frozen=True)
class TrialEventRow:
    """一行轨迹。``cluster_id`` / ``photo_id`` 是**当时**的 id，不做外键约束。

    ``at`` 是服务端收到的时间，``client_ms`` 是**动作发生**的时刻：页面批量上报，
    同一批的 ``at`` 会挤在同一秒，停留时长只能用 ``client_ms`` 算。
    """

    session_id: str
    seq: int
    at: str
    client_ms: int
    kind: str
    cluster_id: int | None
    photo_id: int | None
    payload: dict[str, object]

    def as_payload(self) -> dict[str, object]:
        return {
            "seq": self.seq,
            "at": self.at,
            "kind": self.kind,
            "cluster_id": self.cluster_id,
            "photo_id": self.photo_id,
            "payload": self.payload,
        }


def trial_events(
    db: sqlite3.Connection, session_id: str | None = None
) -> tuple[TrialEventRow, ...]:
    """整表读（按 session + seq 排序）。轨迹由 ``cull report`` 读，页面不回放自己。"""
    sql = (
        "SELECT session_id, seq, at, client_ms, kind, cluster_id, photo_id, payload"
        " FROM trial_event"
    )
    if session_id is None:
        rows = db.execute(f"{sql} ORDER BY session_id, seq").fetchall()
    else:
        rows = db.execute(
            f"{sql} WHERE session_id = ? ORDER BY seq", (session_id,)
        ).fetchall()
    return tuple(
        TrialEventRow(
            session_id=str(row[0]),
            seq=int(row[1]),
            at=str(row[2]),
            client_ms=int(row[3]),
            kind=str(row[4]),
            cluster_id=_opt_int(row[5]),
            photo_id=_opt_int(row[6]),
            payload=json.loads(str(row[7])),
        )
        for row in rows
    )


@dataclass(frozen=True)
class SignalFlag:
    """一个**已触发**的信号。未触发的信号不传也不渲染（m2-plan §4.1）。"""

    signal: str
    value: float
    tag: str
    verdict: str | None

    def as_payload(self) -> dict[str, object]:
        return {
            "signal": self.signal,
            "value": self.value,
            "tag": self.tag,
            "verdict": self.verdict,
        }


@dataclass(frozen=True)
class SignalAgreement:
    """一个信号的一致率：精确率，分母为 0 时 ``rate is None``（不是 0.0）。"""

    signal: str
    agree: int
    disagree: int
    rate: float | None
    orphaned: int

    def as_payload(self) -> dict[str, object]:
        return {
            "signal": self.signal,
            "agree": self.agree,
            "disagree": self.disagree,
            "rate": self.rate,
        }


@dataclass(frozen=True)
class SignalParams:
    """这轮评分用的口径与切点 —— 切点只住在 ``rate_run.cutoffs``。"""

    algo: str
    cutoffs: dict[str, float]

    def as_payload(self) -> dict[str, object]:
        return {"algo": self.algo, "cutoffs": dict(self.cutoffs)}


@dataclass(frozen=True)
class SignalCounts:
    flagged: int
    agree: int
    disagree: int
    orphaned: int

    def as_payload(self) -> dict[str, int]:
        return {
            "flagged": self.flagged,
            "agree": self.agree,
            "disagree": self.disagree,
            "orphaned": self.orphaned,
        }


@dataclass(frozen=True)
class SignalState:
    """页面的信号块：口径、计数、分信号一致率，以及每张照片的触发项。

    ``by_photo`` 不进载荷 —— 触发项随 ``PhotoEntry.signals`` 下发，一个事实一个去处。
    """

    params: SignalParams
    counts: SignalCounts
    agreement: tuple[SignalAgreement, ...]
    by_photo: dict[int, tuple[SignalFlag, ...]]

    def as_payload(self) -> dict[str, object]:
        return {
            "params": self.params.as_payload(),
            "counts": self.counts.as_payload(),
            "agreement": [entry.as_payload() for entry in self.agreement],
        }


@dataclass(frozen=True)
class PhotoEntry:
    id: int
    path: str
    width: int | None
    height: int | None
    taken_local: str | None
    taken_offset: str | None
    taken_at_utc: str | None
    subsec: str | None
    subsec_known: bool
    device_key: str | None
    decision: str | None
    decision_id: int | None
    marks: tuple[str, ...]
    signals: tuple[SignalFlag, ...]
    has_live: bool = False
    companions: tuple[tuple[str, str], ...] = ()
    media_kind: MediaKind = "photo"
    duration_ms: int | None = None
    sharpness: float | None = None
    highlight_clip: float | None = None
    shadow_clip: float | None = None
    place_name: str | None = None
    place_source: str | None = None
    trim: dict[str, int] | None = None
    fps: float | None = None
    hdr_format: str | None = None
    has_audio: bool | None = None

    def as_payload(self) -> dict[str, object]:
        return {
            "id": self.id,
            "path": self.path,
            "width": self.width,
            "height": self.height,
            "taken_local": self.taken_local,
            "taken_offset": self.taken_offset,
            "taken_at_utc": self.taken_at_utc,
            "subsec": self.subsec,
            "subsec_known": self.subsec_known,
            "device_key": self.device_key,
            "decision": self.decision,
            "decision_id": self.decision_id,
            "marks": list(self.marks),
            "signals": [flag.as_payload() for flag in self.signals],
            "has_live": self.has_live,
            "companions": [
                {"kind": kind, "name": name} for kind, name in self.companions
            ],
            "media_kind": self.media_kind,
            "duration_ms": self.duration_ms,
            "sharpness": self.sharpness,
            "highlight_clip": self.highlight_clip,
            "shadow_clip": self.shadow_clip,
            "place_name": self.place_name,
            "place_source": self.place_source,
            "trim": self.trim,
            "fps": self.fps,
            "hdr_format": self.hdr_format,
            "has_audio": self.has_audio,
        }


@dataclass(frozen=True)
class GroupDetail:
    summary: GroupSummary
    photos: tuple[PhotoEntry, ...]

    def as_payload(self) -> dict[str, object]:
        return {
            "group": self.summary.as_payload(),
            "photos": [photo.as_payload() for photo in self.photos],
        }


@dataclass(frozen=True)
class DroppedPhoto:
    photo_id: int
    cluster_id: int | None
    path: str
    action: str

    def as_payload(self) -> dict[str, object]:
        return {
            "photo_id": self.photo_id,
            "cluster_id": self.cluster_id,
            "path": self.path,
            "action": self.action,
        }


@dataclass(frozen=True)
class GroupFeedbackSummary:
    resolved: dict[int, set[str]]
    stale: dict[int, set[str]]
    resolved_count: int
    stale_count: int


def group_feedback_summary(db: sqlite3.Connection) -> GroupFeedbackSummary:
    rows = db.execute(
        "SELECT f.kind, f.member_ids, m.group_id FROM group_feedback f"
        " LEFT JOIN group_member m ON m.photo_id = f.photo_id WHERE f.undone_at IS NULL"
    ).fetchall()
    resolved: dict[int, set[str]] = {}
    stale: dict[int, set[str]] = {}
    resolved_count = stale_count = 0
    if not rows:
        return GroupFeedbackSummary(resolved, stale, resolved_count, stale_count)
    members: dict[int, set[int]] = {}
    for group_id, photo_id in db.execute("SELECT group_id, photo_id FROM group_member"):
        members.setdefault(int(group_id), set()).add(int(photo_id))
    for kind, snapshot, group_id in rows:
        if group_id is not None and set(json.loads(snapshot)) == members[group_id]:
            resolved.setdefault(group_id, set()).add(kind)
            resolved_count += 1
        else:
            stale_count += 1
            if group_id is not None:
                stale.setdefault(group_id, set()).add(kind)
    return GroupFeedbackSummary(resolved, stale, resolved_count, stale_count)


@dataclass(frozen=True)
class SessionGroup:
    """时间线页的一块：簇抬头 + 已按时间排好的成员。"""

    summary: GroupSummary
    photos: tuple[PhotoEntry, ...]

    feedback: tuple[str, ...] = ()
    feedback_stale: tuple[str, ...] = ()

    def as_payload(self) -> dict[str, object]:
        return {
            **self.summary.as_payload(),
            "photos": [photo.as_payload() for photo in self.photos],
            "feedback": list(self.feedback),
            "feedback_stale": list(self.feedback_stale),
        }


@dataclass(frozen=True)
class ClusteringState:
    mode: str
    window_s: int
    max_span_s: int
    phash_threshold: int
    visual_threshold: float
    max_group_size: int
    visual_algo: str | None
    embedded_by_kind: dict[str, int]
    total_photos: int

    def as_payload(self) -> dict[str, object]:
        return {
            "mode": self.mode,
            "window_s": self.window_s,
            "max_span_s": self.max_span_s,
            "phash_threshold": self.phash_threshold,
            "visual_threshold": self.visual_threshold,
            "max_group_size": self.max_group_size,
            "visual_algo": self.visual_algo,
            "embedded_by_kind": dict(self.embedded_by_kind),
            "total_photos": self.total_photos,
        }


@dataclass(frozen=True)
class SessionState:
    scan: ScanSummary | None
    window_s: int | None
    max_span_s: int | None
    decided: int
    total: int
    groups: tuple[SessionGroup, ...]
    dropped: tuple[DroppedPhoto, ...]
    signals: SignalState | None
    review: GroupReviewSummary | None
    resume: ResumePoint | None
    clustering: ClusteringState | None = None
    video_available: bool = False

    def as_payload(self) -> dict[str, object]:
        return {
            "scan": None if self.scan is None else self.scan.as_payload(),
            "window_s": self.window_s,
            "max_span_s": self.max_span_s,
            "progress": {"decided": self.decided, "total": self.total},
            "groups": [group.as_payload() for group in self.groups],
            "dropped": [photo.as_payload() for photo in self.dropped],
            "signals": None if self.signals is None else self.signals.as_payload(),
            "review": None if self.review is None else self.review.as_payload(),
            "resume": None if self.resume is None else self.resume.as_payload(),
            "clustering": None if self.clustering is None else self.clustering.as_payload(),
            "video_available": self.video_available,
        }


def session_state(db_path: Path) -> SessionState:
    """页面一次拿全：簇元数据 + 进度 + 扫描披露 + 已标不要的照片 + 信号。"""
    with connect(db_path.resolve()) as db:
        decided, total, missing, quarantined = _photo_counts(db)
        scan = _scan_summary(db, missing=missing, quarantined=quarantined)
        run = db.execute(
            "SELECT window_s, max_span_s, mode, phash_threshold,"
            " visual_threshold, max_group_size, visual_algo"
            " FROM group_run ORDER BY id DESC LIMIT 1"
        )
        run_row = run.fetchone()
        embedded_by_kind = {
            str(r[0]): int(r[1])
            for r in db.execute(
                "SELECT e.kind, COUNT(*)"
                " FROM embedding e"
                " JOIN photo p ON p.id = e.photo_id"
                " WHERE p.missing_at IS NULL"
                " GROUP BY e.kind"
            ).fetchall()
        }
        clustering = ClusteringState(
            mode="auto" if run_row is None else str(run_row[2]),
            window_s=10 if run_row is None else int(run_row[0]),
            max_span_s=60 if run_row is None else int(run_row[1]),
            phash_threshold=8 if (run_row is None or run_row[3] is None) else int(run_row[3]),
            visual_threshold=(
                0.82 if (run_row is None or run_row[4] is None) else float(run_row[4])
            ),
            max_group_size=24 if (run_row is None or run_row[5] is None) else int(run_row[5]),
            visual_algo=None if (run_row is None or run_row[6] is None) else str(run_row[6]),
            embedded_by_kind=embedded_by_kind,
            total_photos=total,
        )
        signal_state_ = signal_state(db)
        flags = {} if signal_state_ is None else signal_state_.by_photo
        feedback = group_feedback_summary(db)
        active_marks, companions = _active_photo_annotations(db)
        groups = tuple(
            _attach_feedback(group, feedback)
            for group in _session_groups(db, flags, active_marks, companions)
        )
        dropped = _dropped_photos(db)
        review = group_reviews(db)
        resume = _resume_point(db)
    return SessionState(
        scan=scan,
        window_s=None if run_row is None else run_row[0],
        max_span_s=None if run_row is None else run_row[1],
        decided=decided,
        total=total,
        groups=groups,
        dropped=dropped,
        signals=signal_state_,
        review=review,
        resume=resume,
        clustering=clustering,
        video_available=video.is_available(),
    )


def _attach_feedback(group: SessionGroup, feedback: GroupFeedbackSummary) -> SessionGroup:
    group_id = group.summary.id
    active = feedback.resolved.get(group_id, set())
    return replace(
        group,
        feedback=tuple(sorted(active)),
        feedback_stale=tuple(sorted(feedback.stale.get(group_id, set()) - active)),
    )


def group_detail(db_path: Path, group_id: int) -> GroupDetail | None:
    with connect(db_path.resolve()) as db:
        members = _member_rows(db, group_id=group_id)
        active_marks, companions = _active_photo_annotations(db)
        state = signal_state(db)
    if not members:
        return None
    flags = {} if state is None else state.by_photo
    group = _describe_group(
        group_id, members[0][1], members, active_marks, flags, companions
    )
    return GroupDetail(summary=group.summary, photos=group.photos)


def signal_state(db: sqlite3.Connection) -> SignalState | None:
    """信号块 + 每张照片的触发项。没有跑过 ``rate`` 就是 ``None``（页面如实说“还没算过”）。

    “主张仍在”的判据（module-boundaries §九）：``score`` 行存在、algo 是**当前**
    口径、且当前切点下 ``tag != ok``。表态本身不按 algo 筛（对象是照片，
    不是某次算法输出），所以换 algo 后旧表态仍算数、只是可能变 orphaned。
    """
    row = db.execute("SELECT algo, cutoffs FROM rate_run ORDER BY id DESC LIMIT 1").fetchone()
    if row is None:
        return None
    cutoffs = signals.Cutoffs.from_payload(json.loads(str(row[1])))
    verdicts = {
        (int(photo_id), str(signal)): str(verdict)
        for photo_id, signal, verdict in db.execute(
            "SELECT photo_id, signal, verdict FROM signal_verdict WHERE undone_at IS NULL"
        )
    }
    buckets: dict[int, list[SignalFlag]] = {}
    claims: set[tuple[int, str]] = set()
    for photo_id, signal, value, algo in db.execute(
        "SELECT photo_id, signal, value, algo FROM score"
    ):
        key = (int(photo_id), str(signal))
        if str(algo) != signals.ALGO.get(key[1]):
            continue  # 旧口径的数值不参与新一致率
        tag = signals.tag_of(key[1], float(value), cutoffs)
        if tag == "ok":
            continue
        claims.add(key)
        buckets.setdefault(key[0], []).append(
            SignalFlag(
                signal=key[1],
                value=float(value),
                tag=tag,
                verdict=verdicts.get(key),
            )
        )
    by_photo = {
        photo_id: tuple(sorted(flags, key=lambda flag: signals.SIGNALS.index(flag.signal)))
        for photo_id, flags in buckets.items()
    }
    agreement = tuple(
        _agreement_of(signal, claims, verdicts) for signal in signals.SIGNALS
    )
    counts = SignalCounts(
        flagged=len(claims),
        agree=sum(1 for key in claims if verdicts.get(key) == "agree"),
        disagree=sum(1 for key in claims if verdicts.get(key) == "disagree"),
        orphaned=len(set(verdicts) - claims),
    )
    return SignalState(
        params=SignalParams(algo=str(row[0]), cutoffs=cutoffs.as_payload()),
        counts=counts,
        agreement=agreement,
        by_photo=by_photo,
    )


def _agreement_of(
    signal: str, claims: set[tuple[int, str]], verdicts: dict[tuple[int, str], str]
) -> SignalAgreement:
    agree = 0
    disagree = 0
    orphaned = 0
    for key, verdict in verdicts.items():
        if key[1] != signal:
            continue
        if key not in claims:
            orphaned += 1
        elif verdict == "agree":
            agree += 1
        else:
            disagree += 1
    denominator = agree + disagree
    rate = None if denominator == 0 else round(agree / denominator, 3)
    return SignalAgreement(
        signal=signal, agree=agree, disagree=disagree, rate=rate, orphaned=orphaned
    )


def group_anchor(db_path: Path, group_id: int) -> int | None:
    """簇里**时间最早**那张的 photo_id；没有时间就退到最小 photo_id。

    绝不用 `group_id`（重切后 rowid 会复用，会指到另一个簇），也不直接用
    `MIN(photo_id)`（那是插入顺序，不是时间顺序）。
    """
    with connect(db_path.resolve()) as db:
        return group_anchor_in(db, group_id)


def group_anchor_in(db: sqlite3.Connection, group_id: int) -> int | None:
    rows = db.execute(
        "SELECT p.id, p.taken_local, p.taken_offset, p.subsec, p.subsec_known"
        " FROM group_member m JOIN photo p ON p.id = m.photo_id"
        " WHERE m.group_id = ?",
        (group_id,),
    ).fetchall()
    if not rows:
        return None
    timed: list[tuple[TakenAt, int]] = []
    for row in rows:
        stored = TakenAt.from_stored(
            local=_opt_str(row[1]), offset=_opt_str(row[2]),
            subsec=_opt_str(row[3]), subsec_known=bool(row[4]),
        )
        if stored is not None:
            timed.append((stored, int(row[0])))
    if not timed:
        return min(int(row[0]) for row in rows)
    _, photo_id = min(timed, key=lambda item: (item[0].sort_key(), item[1]))
    return photo_id


def group_members(db: sqlite3.Connection, group_id: int) -> tuple[int, ...]:
    rows = db.execute(
        "SELECT photo_id FROM group_member WHERE group_id = ? ORDER BY photo_id", (group_id,)
    ).fetchall()
    return tuple(int(row[0]) for row in rows)


def _resume_point(db: sqlite3.Connection) -> ResumePoint | None:
    """最近一次 focus 落在仍然存在的簇里，才算"上次停在这"。

    只读轨迹：页面从未把"我看到哪"写进业务表，所以这里不新增任何状态。
    """
    row = db.execute(
        "SELECT cluster_id, photo_id, at FROM trial_event"
        " WHERE kind = 'focus' AND cluster_id IS NOT NULL AND photo_id IS NOT NULL"
        " ORDER BY id DESC LIMIT 1"
    ).fetchone()
    if row is None:
        return None
    group_id, photo_id, at = int(row[0]), int(row[1]), str(row[2])
    known = db.execute(
        "SELECT 1 FROM group_member m JOIN photo p ON p.id = m.photo_id"
        " WHERE m.group_id = ? AND m.photo_id = ? AND p.missing_at IS NULL",
        (group_id, photo_id),
    ).fetchone()
    if known is None:
        return None
    return ResumePoint(group_id=group_id, photo_id=photo_id, at=at)


def group_reviews(db: sqlite3.Connection) -> GroupReviewSummary:
    """读全部生效复核，并按**当前**成员集合判定是否仍然有效。

    一次查询读全成员（不为每簇再查一次）：session 的查询数必须与簇数无关，
    ``test_store_queries`` 盯着这条。
    """
    members: dict[int, set[int]] = {}
    entries: dict[int, list[tuple[TakenAt | None, int]]] = {}
    for group_id, photo_id, local, offset, subsec, known in db.execute(
        "SELECT m.group_id, p.id, p.taken_local, p.taken_offset, p.subsec, p.subsec_known"
        " FROM group_member m JOIN photo p ON p.id = m.photo_id"
        " WHERE p.missing_at IS NULL"
    ):
        group = int(group_id)
        photo = int(photo_id)
        members.setdefault(group, set()).add(photo)
        entries.setdefault(group, []).append(
            (
                TakenAt.from_stored(
                    local=_opt_str(local),
                    offset=_opt_str(offset),
                    subsec=_opt_str(subsec),
                    subsec_known=bool(known),
                ),
                photo,
            )
        )
    anchors: dict[int, int] = {}
    photo_to_group: dict[int, int] = {}
    for group, rows in entries.items():
        timed = [(taken, photo) for taken, photo in rows if taken is not None]
        if timed:
            _, anchor = min(timed, key=lambda item: (item[0].sort_key(), item[1]))
        else:
            anchor = min(photo for _, photo in rows)
        anchors[anchor] = group
        for _, photo in rows:
            photo_to_group[photo] = group

    statuses: dict[int, str] = {}
    stale: list[int] = []
    review_rows = db.execute(
        "SELECT anchor_photo_id, member_ids, status FROM group_review WHERE undone_at IS NULL"
    ).fetchall()
    if review_rows:
        missing_ids = {
            int(row[0]) for row in db.execute("SELECT id FROM photo WHERE missing_at IS NOT NULL")
        }
        for anchor, member_ids, status in review_rows:
            snapshot = {int(pid) for pid in json.loads(str(member_ids))}
            active_snapshot = snapshot - missing_ids
            if not active_snapshot:
                continue  # 整组均已离盘，归档不再计入活跃或失效
            group_id = anchors.get(int(anchor))
            if group_id is None and int(anchor) in missing_ids:
                group_id = photo_to_group.get(min(active_snapshot))
            if group_id is None:
                stale.append(int(anchor))
                continue
            if active_snapshot != members[group_id]:
                stale.append(group_id)
                continue
            statuses[group_id] = str(status)
    viewed = {int(row[0]) for row in db.execute("SELECT photo_id FROM photo_view")}
    for group_id, photos in members.items():
        if photos <= viewed:
            statuses[group_id] = "done"
    counts = ReviewCounts(
        done=sum(1 for status in statuses.values() if status == "done"),
        later=sum(1 for status in statuses.values() if status == "later"),
        stale=len(stale),
        total=len(members),
    )
    return GroupReviewSummary(
        statuses=statuses, stale=tuple(sorted(stale)), counts=counts, viewed=tuple(sorted(viewed)),
    )


def photo_path(db_path: Path, photo_id: int) -> Path | None:
    with connect(db_path.resolve()) as db:
        row = db.execute("SELECT path FROM photo WHERE id = ?", (photo_id,)).fetchone()
    return None if row is None else Path(row[0])


def photo_file_info(db_path: Path, photo_id: int) -> PhotoFileInfo | None:
    with connect(db_path.resolve()) as db:
        row = db.execute(
            "SELECT path, media_kind, duration_ms FROM photo WHERE id = ?", (photo_id,)
        ).fetchone()
    if row is None:
        return None
    kind: MediaKind = "video" if str(row[1]) == "video" else "photo"
    return PhotoFileInfo(path=Path(str(row[0])), media_kind=kind, duration_ms=_opt_int(row[2]))


def photo_exists(db: sqlite3.Connection, photo_id: int) -> bool:
    return db.execute("SELECT 1 FROM photo WHERE id = ?", (photo_id,)).fetchone() is not None


def photo_marks(db: sqlite3.Connection, photo_id: int) -> tuple[str, ...]:
    """单张读取，也供决策写事务里的锁定检查使用。"""
    rows = db.execute(
        "SELECT kind FROM photo_mark WHERE photo_id = ? AND undone_at IS NULL"
        " ORDER BY id", (photo_id,),
    ).fetchall()
    return tuple(kind for kind in ("star", "lock") if any(row[0] == kind for row in rows))


def photo_is_dropped(db: sqlite3.Connection, photo_id: int) -> bool:
    # 保护不能与任何生效 drop 共存，即使另有较新的 keep 行。
    return db.execute(
        "SELECT 1 FROM decision WHERE photo_id = ? AND action = 'drop'"
        " AND undone_at IS NULL LIMIT 1", (photo_id,),
    ).fetchone() is not None


def live_photo_path(db: sqlite3.Connection, photo_id: int) -> Path | None:
    """这张照片当前仍在盘上的 Live Photo 伴生路径；没有就返回 ``None``。"""
    row = db.execute(
        "SELECT path FROM companion"
        " WHERE photo_id = ? AND kind = 'live-photo' AND missing_at IS NULL"
        " ORDER BY id LIMIT 1",
        (photo_id,),
    ).fetchone()
    return None if row is None else Path(str(row[0]))


def _active_photo_annotations(
    db: sqlite3.Connection,
) -> tuple[
    dict[int, tuple[str, ...]],
    dict[int, tuple[tuple[str, str], ...]],
]:
    """一次读全标记与活跃伴生：session 不为每张照片再查库，也不多占一条 SELECT。"""
    marks: dict[int, set[str]] = {}
    companions: dict[int, list[tuple[str, str]]] = {}
    for source, photo_id, kind, path in db.execute(
        "SELECT 'mark', photo_id, kind, NULL FROM photo_mark WHERE undone_at IS NULL"
        " UNION ALL "
        "SELECT 'companion', photo_id, kind, path FROM companion"
        " WHERE missing_at IS NULL"
    ):
        pid = int(photo_id)
        if source == "mark":
            marks.setdefault(pid, set()).add(str(kind))
            continue
        companions.setdefault(pid, []).append((str(kind), Path(str(path)).name))
    active_marks: dict[int, tuple[str, ...]] = {}
    for photo_id, kinds in marks.items():
        ordered: list[str] = [kind for kind in ("star", "lock") if kind in kinds]
        active_marks[photo_id] = tuple(ordered)
    briefs = {
        photo_id: tuple(
            sorted(
                items,
                key=lambda item: (
                    COMPANION_KINDS.index(cast(CompanionKind, item[0])),
                    item[1],
                ),
            )
        )
        for photo_id, items in companions.items()
    }
    return active_marks, briefs


def _scan_summary(
    db: sqlite3.Connection, *, missing: int, quarantined: int = 0
) -> ScanSummary | None:
    row = db.execute(
        "SELECT folder, photos, skipped, videos, png, raw, sidecars"
        " FROM scan_run ORDER BY id DESC LIMIT 1"
    ).fetchone()
    if row is None:
        return None
    return ScanSummary(
        folder=row[0],
        photos=row[1],
        skipped=row[2],
        videos=row[3],
        png=row[4],
        raw=row[5],
        sidecars=row[6],
        missing=missing,
        quarantined=quarantined,
    )


def _photo_counts(db: sqlite3.Connection) -> tuple[int, int, int, int]:
    """一次查询拿到：活跃已决策数、活跃总数、盘外失联数、已隔离数。"""
    counts = db.execute(
        "SELECT"
        " COALESCE(SUM(CASE WHEN p.missing_at IS NULL THEN 1 ELSE 0 END), 0),"
        " COALESCE(SUM(CASE WHEN p.missing_at IS NOT NULL AND q.id IS NULL THEN 1 ELSE 0 END), 0),"
        " COALESCE(SUM(CASE WHEN q.id IS NOT NULL THEN 1 ELSE 0 END), 0)"
        " FROM photo p"
        " LEFT JOIN quarantine_item q ON q.photo_id = p.id AND q.restored_at IS NULL"
    ).fetchone()
    total = int(counts[0])
    missing = int(counts[1])
    quarantined = int(counts[2])
    decided = db.execute(
        "SELECT COUNT(*) FROM ("
        "SELECT d.photo_id FROM decision d JOIN photo p ON p.id = d.photo_id"
        " WHERE d.undone_at IS NULL AND p.missing_at IS NULL UNION "
        "SELECT m.photo_id FROM photo_mark m JOIN photo p ON p.id = m.photo_id"
        " WHERE m.undone_at IS NULL AND p.missing_at IS NULL)"
    ).fetchone()[0]
    return int(decided), total, missing, quarantined


# 每行 = 一张照片 + 它所在簇 + 当前生效的决策。两个相关子查询取"最新一条
# 未撤销的决策"：同一张照片可能被标过多次，页面只认最后那条。
_MEMBER_SQL = """
SELECT m.group_id, g.reason, p.id, p.path, p.width, p.height,
       p.taken_local, p.taken_offset, p.taken_at_utc, p.subsec, p.subsec_known, p.device_key,
       (SELECT d.action FROM decision d
          WHERE d.photo_id = p.id AND d.undone_at IS NULL ORDER BY d.id DESC LIMIT 1),
       (SELECT d.id FROM decision d
          WHERE d.photo_id = p.id AND d.undone_at IS NULL ORDER BY d.id DESC LIMIT 1),
       p.media_kind, p.duration_ms, s.value, sh.value, ss.value,
       pl.place_name, pl.source, vt.start_ms, vt.end_ms,
       p.fps, p.hdr_format, p.has_audio
FROM group_member m
JOIN photo_group g ON g.id = m.group_id
JOIN photo p ON p.id = m.photo_id
LEFT JOIN score s ON s.photo_id = p.id AND s.signal = 'sharpness'
LEFT JOIN score sh ON sh.photo_id = p.id AND sh.signal = 'highlight_clip'
LEFT JOIN score ss ON ss.photo_id = p.id AND ss.signal = 'shadow_clip'
LEFT JOIN photo_place pl ON pl.photo_id = p.id
LEFT JOIN video_trim vt ON vt.photo_id = p.id
"""


def _member_rows(
    db: sqlite3.Connection, *, group_id: int | None = None
) -> list[tuple[object, ...]]:
    if group_id is None:
        rows = db.execute(
            f"{_MEMBER_SQL} WHERE p.missing_at IS NULL ORDER BY m.group_id, p.id"
        ).fetchall()
    else:
        rows = db.execute(
            f"{_MEMBER_SQL} WHERE m.group_id = ? AND p.missing_at IS NULL ORDER BY p.id",
            (group_id,),
        ).fetchall()
    return rows


def _session_groups(
    db: sqlite3.Connection,
    flags: dict[int, tuple[SignalFlag, ...]],
    active_marks: dict[int, tuple[str, ...]],
    companions: dict[int, tuple[tuple[str, str], ...]],
) -> tuple[SessionGroup, ...]:
    buckets: dict[int, list[tuple[object, ...]]] = {}
    for row in _member_rows(db):
        buckets.setdefault(_require_int(row[0]), []).append(row)
    groups = [
        _describe_group(group_id, rows[0][1], rows, active_marks, flags, companions)
        for group_id, rows in buckets.items()
    ]
    return tuple(sorted(groups, key=lambda group: _session_order(group.summary)))


def _session_order(group: GroupSummary) -> tuple[bool, str, int]:
    """按日期排；没有时间的簇排在最后。"""
    return (group.started_at is None, group.started_at or "", group.id)


def _describe_group(
    group_id: int, reason: object, rows: list[tuple[object, ...]],
    active_marks: dict[int, tuple[str, ...]],
    flags: dict[int, tuple[SignalFlag, ...]],
    companions: dict[int, tuple[tuple[str, str], ...]],
) -> SessionGroup:
    entries = [
        (_photo_entry(row, active_marks, flags, companions), _taken_of(row))
        for row in rows
    ]
    timed = sorted(
        ((taken, photo) for photo, taken in entries if taken is not None),
        key=lambda item: (item[0].sort_key(), item[1].id),
    )
    photos = tuple(photo for _, photo in timed) if timed else tuple(p for p, _ in entries)
    devices = {photo.device_key for photo, _ in entries}
    offsets = {photo.taken_offset for photo, _ in entries}
    span_s: float | None = None
    max_gap_s: float | None = None
    if timed:
        keys = [taken.sort_key() for taken, _ in timed]
        span_s = round((keys[-1] - keys[0]).total_seconds(), 1)
        gaps = [round((later - earlier).total_seconds(), 1) for earlier, later in pairwise(keys)]
        max_gap_s = max(gaps) if gaps else 0.0
    summary = GroupSummary(
        id=group_id,
        reason=str(reason),
        size=len(entries),
        started_at=photos[0].taken_local if timed else None,
        span_s=span_s,
        max_gap_s=max_gap_s,
        device_key=devices.pop() if len(devices) == 1 else None,
        offset=offsets.pop() if len(offsets) == 1 else None,
        decided=sum(1 for photo, _ in entries if photo.decision is not None or photo.marks),
    )
    return SessionGroup(summary=summary, photos=photos)


def _photo_entry(
    row: tuple[object, ...], active_marks: dict[int, tuple[str, ...]],
    flags: dict[int, tuple[SignalFlag, ...]],
    companions: dict[int, tuple[tuple[str, str], ...]],
) -> PhotoEntry:
    photo_id = _require_int(row[2])
    briefs = companions.get(photo_id, ())
    is_video = str(row[14]) == "video"
    trim_start = _opt_int(row[21])
    trim_end = _opt_int(row[22])
    trim = (
        {"start_ms": trim_start, "end_ms": trim_end}
        if trim_start is not None and trim_end is not None
        else None
    )
    return PhotoEntry(
        id=_require_int(row[2]),
        path=str(row[3]),
        width=_opt_int(row[4]),
        height=_opt_int(row[5]),
        taken_local=_opt_str(row[6]),
        taken_offset=_opt_str(row[7]),
        taken_at_utc=_opt_str(row[8]),
        subsec=_opt_str(row[9]),
        subsec_known=bool(row[10]),
        device_key=_opt_str(row[11]),
        decision=_opt_str(row[12]),
        decision_id=_opt_int(row[13]),
        marks=active_marks.get(photo_id, ()),
        signals=flags.get(photo_id, ()),
        has_live=any(kind == "live-photo" for kind, _ in briefs),
        companions=briefs,
        media_kind="video" if is_video else "photo",
        duration_ms=_opt_int(row[15]),
        sharpness=None if is_video else _opt_float(row[16]),
        highlight_clip=None if is_video else _opt_float(row[17]),
        shadow_clip=None if is_video else _opt_float(row[18]),
        place_name=_opt_str(row[19]),
        place_source=_opt_str(row[20]),
        trim=trim,
        fps=_opt_float(row[23]),
        hdr_format=_opt_str(row[24]),
        has_audio=_opt_bool(row[25]),
    )


def _taken_of(row: tuple[object, ...]) -> TakenAt | None:
    return TakenAt.from_stored(
        local=_opt_str(row[6]),
        offset=_opt_str(row[7]),
        subsec=_opt_str(row[9]),
        subsec_known=bool(row[10]),
    )


def _dropped_photos(db: sqlite3.Connection) -> tuple[DroppedPhoto, ...]:
    rows = db.execute(
        """
        SELECT p.id, m.group_id, p.path, d.action
        FROM decision d
        JOIN photo p ON p.id = d.photo_id
        LEFT JOIN group_member m ON m.photo_id = p.id
        WHERE d.undone_at IS NULL
          AND p.missing_at IS NULL
          AND d.id = (SELECT MAX(id) FROM decision
                        WHERE photo_id = d.photo_id AND undone_at IS NULL)
          AND d.action = 'drop'
          AND NOT EXISTS (
              SELECT 1 FROM photo_mark pm
              WHERE pm.photo_id = p.id AND pm.kind = 'lock' AND pm.undone_at IS NULL
          )
        ORDER BY p.id
        """
    ).fetchall()
    return tuple(
        DroppedPhoto(
            photo_id=int(row[0]),
            cluster_id=_opt_int(row[1]),
            path=str(row[2]),
            action=str(row[3]),
        )
        for row in rows
    )


def _opt_str(value: object) -> str | None:
    return value if isinstance(value, str) else None


def _opt_int(value: object) -> int | None:
    return value if isinstance(value, int) else None


def _opt_bool(value: object) -> bool | None:
    if isinstance(value, bool):
        return value
    if isinstance(value, int):
        return bool(value)
    return None


def _opt_float(value: object) -> float | None:
    if isinstance(value, bool):
        return None
    return float(value) if isinstance(value, (int, float)) else None


def _require_int(value: object) -> int:
    if not isinstance(value, int):
        msg = f"期望整数，读到 {value!r}"
        raise TypeError(msg)
    return value


@dataclass(frozen=True)
class SemanticIndexStats:
    """语义索引与场地标注的只读汇总。"""

    kind: str
    indexed_photos: int
    indexed_videos: int
    video_frames: int
    places: int

    def as_payload(self) -> dict[str, object]:
        return {
            "kind": self.kind,
            "indexed_photos": self.indexed_photos,
            "indexed_videos": self.indexed_videos,
            "video_frames": self.video_frames,
            "places": self.places,
        }


def list_known_places(db: sqlite3.Connection) -> list[str]:
    """返回活跃媒体中已标注的去重地点列表（按出现频次降序、名称升序）。"""
    return [entry.place_name for entry in place_counts(db)]


@dataclass(frozen=True)
class PlaceCount:
    """单个场地的活跃素材计数。"""

    place_name: str
    total: int
    photos: int
    videos: int

    def as_payload(self) -> dict[str, object]:
        return {
            "place_name": self.place_name,
            "total": self.total,
            "photos": self.photos,
            "videos": self.videos,
        }


def place_counts(db: sqlite3.Connection) -> tuple[PlaceCount, ...]:
    """返回库内所有已知场地的活跃素材统计（按总数降序、名称升序）。"""
    rows = db.execute(
        "SELECT pl.place_name,"
        " COUNT(*) AS total,"
        " SUM(CASE WHEN p.media_kind = 'photo' THEN 1 ELSE 0 END) AS photos,"
        " SUM(CASE WHEN p.media_kind = 'video' THEN 1 ELSE 0 END) AS videos"
        " FROM photo_place pl"
        " JOIN photo p ON p.id = pl.photo_id"
        " WHERE p.missing_at IS NULL"
        " GROUP BY pl.place_name"
        " ORDER BY total DESC, pl.place_name ASC"
    ).fetchall()
    return tuple(
        PlaceCount(
            place_name=str(row[0]),
            total=int(row[1]),
            photos=int(row[2]),
            videos=int(row[3]),
        )
        for row in rows
    )


@dataclass(frozen=True)
class PhotoDetail:
    """单条素材的完整只读事实（供 ``cull show`` 与只读检索 Agent 使用）。"""

    photo: PhotoEntry
    size: int
    video_codec: str | None
    missing_at: str | None
    place: dict[str, object] | None
    group_id: int | None
    group_reason: str | None
    group_members: tuple[dict[str, object], ...]
    trim: dict[str, int] | None = None
    fps: float | None = None
    hdr_format: str | None = None
    has_audio: bool | None = None

    def as_payload(self) -> dict[str, object]:
        return {
            "photo": {
                **self.photo.as_payload(),
                "size": self.size,
                "video_codec": self.video_codec,
                "missing_at": self.missing_at,
            },
            "signals": [flag.as_payload() for flag in self.photo.signals],
            "place": self.place,
            "group_id": self.group_id,
            "group_reason": self.group_reason,
            "group_members": list(self.group_members),
            "companions": [
                {"kind": kind, "name": name} for kind, name in self.photo.companions
            ],
            "decision": self.photo.decision,
            "marks": list(self.photo.marks),
            "trim": self.trim,
        }


def photo_detail(db: sqlite3.Connection, photo_id: int) -> PhotoDetail | None:
    """只读返回单条素材完整事实（基本信息、信号、场地、同组连拍、伴生、决策与标记）。"""
    row = db.execute(
        "SELECT p.id, p.path, p.width, p.height, p.size,"
        " p.taken_local, p.taken_offset, p.taken_at_utc, p.subsec, p.subsec_known, p.device_key,"
        " (SELECT d.action FROM decision d"
        "   WHERE d.photo_id = p.id AND d.undone_at IS NULL ORDER BY d.id DESC LIMIT 1),"
        " (SELECT d.id FROM decision d"
        "   WHERE d.photo_id = p.id AND d.undone_at IS NULL ORDER BY d.id DESC LIMIT 1),"
        " p.media_kind, p.duration_ms, p.video_codec, p.missing_at,"
        " s.value, sh.value, ss.value,"
        " pl.place_name, pl.source, pl.lat, pl.lon,"
        " m.group_id, g.reason, vt.start_ms, vt.end_ms,"
        " p.fps, p.hdr_format, p.has_audio"
        " FROM photo p"
        " LEFT JOIN score s ON s.photo_id = p.id AND s.signal = 'sharpness'"
        " LEFT JOIN score sh ON sh.photo_id = p.id AND sh.signal = 'highlight_clip'"
        " LEFT JOIN score ss ON ss.photo_id = p.id AND ss.signal = 'shadow_clip'"
        " LEFT JOIN photo_place pl ON pl.photo_id = p.id"
        " LEFT JOIN group_member m ON m.photo_id = p.id"
        " LEFT JOIN photo_group g ON g.id = m.group_id"
        " LEFT JOIN video_trim vt ON vt.photo_id = p.id"
        " WHERE p.id = ?",
        (photo_id,),
    ).fetchone()
    if row is None:
        return None

    sig_state = signal_state(db)
    flags = {} if sig_state is None else sig_state.by_photo
    active_marks, companions = _active_photo_annotations(db)
    pid = int(row[0])
    briefs = companions.get(pid, ())
    is_video = str(row[13]) == "video"
    place_name = _opt_str(row[20])
    place_source = _opt_str(row[21])
    trim_start = _opt_int(row[26])
    trim_end = _opt_int(row[27])
    trim = (
        {"start_ms": trim_start, "end_ms": trim_end}
        if trim_start is not None and trim_end is not None
        else None
    )
    entry = PhotoEntry(
        id=pid,
        path=str(row[1]),
        width=_opt_int(row[2]),
        height=_opt_int(row[3]),
        taken_local=_opt_str(row[5]),
        taken_offset=_opt_str(row[6]),
        taken_at_utc=_opt_str(row[7]),
        subsec=_opt_str(row[8]),
        subsec_known=bool(row[9]),
        device_key=_opt_str(row[10]),
        decision=_opt_str(row[11]),
        decision_id=_opt_int(row[12]),
        marks=active_marks.get(pid, ()),
        signals=flags.get(pid, ()),
        has_live=any(kind == "live-photo" for kind, _ in briefs),
        companions=briefs,
        media_kind="video" if is_video else "photo",
        duration_ms=_opt_int(row[14]),
        sharpness=None if is_video else _opt_float(row[17]),
        highlight_clip=None if is_video else _opt_float(row[18]),
        shadow_clip=None if is_video else _opt_float(row[19]),
        place_name=place_name,
        place_source=place_source,
        trim=trim,
        fps=_opt_float(row[28]),
        hdr_format=_opt_str(row[29]),
        has_audio=_opt_bool(row[30]),
    )
    place_payload: dict[str, object] | None = (
        {
            "place_name": place_name,
            "source": place_source,
            "lat": _opt_float(row[22]),
            "lon": _opt_float(row[23]),
        }
        if place_name is not None and place_source is not None
        else None
    )
    group_id = _opt_int(row[24])
    group_reason = _opt_str(row[25])
    siblings: list[dict[str, object]] = []
    if group_id is not None:
        member_rows = _member_rows(db, group_id=group_id)
        if member_rows:
            described = _describe_group(
                group_id, member_rows[0][1], member_rows, active_marks, flags, companions
            )
            siblings = [
                {
                    "id": member.id,
                    "path": member.path,
                    "media_kind": member.media_kind,
                    "taken_local": member.taken_local,
                    "sharpness": member.sharpness,
                    "decision": member.decision,
                    "marks": list(member.marks),
                }
                for member in described.photos
            ]
    return PhotoDetail(
        photo=entry,
        size=int(row[4]),
        video_codec=_opt_str(row[15]),
        missing_at=_opt_str(row[16]),
        place=place_payload,
        group_id=group_id,
        group_reason=group_reason,
        group_members=tuple(siblings),
        trim=trim,
        fps=entry.fps,
        hdr_format=entry.hdr_format,
        has_audio=entry.has_audio,
    )


_FTS_TOKEN_RE: Final = re.compile(
    r"[A-Za-z0-9_]+|[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]+"
)


def tokenize_for_fts(text: str) -> str:
    """纯 Python 中英文混合分词：英文/数字保留整词，中文生成 1-gram + 2-gram。

    中文没有空格分词，FTS5 默认 unicode61 会把连续汉字当成一个超长词元，
    导致任意子串（例如招牌 OCR 的「巴克」）都无法命中。这里把每个连续中文
    片段拆成单字与相邻双字，以空格分隔写入 FTS，查询侧复用同一函数即可
    做到零外部依赖的精准子串检索。
    """
    tokens: list[str] = []
    for match in _FTS_TOKEN_RE.finditer(text):
        piece = match.group(0)
        if piece[0].isascii():
            tokens.append(piece.lower())
            continue
        chars = list(piece)
        tokens.extend(chars)
        tokens.extend(chars[i] + chars[i + 1] for i in range(len(chars) - 1))
    return " ".join(tokens)


@dataclass(frozen=True)
class PhotoCaption:
    """一条 VLM 结构化理解记录。"""

    photo_id: int
    model_kind: str
    summary: str
    tags: tuple[str, ...]
    scene: str
    ocr_text: str
    search_tokens: str
    computed_at: str

    def as_payload(self) -> dict[str, object]:
        return {
            "photo_id": self.photo_id,
            "model_kind": self.model_kind,
            "summary": self.summary,
            "tags": list(self.tags),
            "scene": self.scene,
            "ocr_text": self.ocr_text,
            "computed_at": self.computed_at,
        }


@dataclass(frozen=True)
class CaptionIndexStats:
    """caption 索引覆盖统计（仅计活跃媒体）。"""

    total: int
    indexed: int
    models: tuple[str, ...] = ()

    def as_payload(self) -> dict[str, object]:
        return {
            "total": self.total,
            "indexed": self.indexed,
            "models": list(self.models),
        }


def _parse_tags(raw: object) -> tuple[str, ...]:
    if not isinstance(raw, str) or not raw.strip():
        return ()
    try:
        loaded = json.loads(raw)
    except ValueError:
        return tuple(part.strip() for part in raw.replace("、", ",").split(",") if part.strip())
    if isinstance(loaded, list):
        return tuple(str(item).strip() for item in loaded if str(item).strip())
    return ()


def upsert_photo_caption(
    db: sqlite3.Connection,
    photo_id: int,
    *,
    model_kind: str,
    summary: str,
    tags: Iterable[str] | str,
    scene: str,
    ocr_text: str,
    computed_at: str | None = None,
) -> PhotoCaption:
    """写入/更新单条 caption 并同步 FTS5 索引（调用方负责 commit）。"""
    if isinstance(tags, str):
        raw_tags: Iterable[str] = tags.replace("、", ",").split(",")
    else:
        raw_tags = tags
    tag_tuple = tuple(dict.fromkeys(tag.strip() for tag in raw_tags if tag.strip()))
    timestamp = computed_at or datetime.now(UTC).isoformat(timespec="seconds")
    search_text = " ".join(part for part in (summary, scene, ocr_text, *tag_tuple) if part)
    search_tokens = tokenize_for_fts(search_text)
    tags_json = json.dumps(list(tag_tuple), ensure_ascii=False)
    db.execute(
        "INSERT INTO photo_caption"
        " (photo_id, model_kind, summary, tags, scene, ocr_text, search_tokens, computed_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?)"
        " ON CONFLICT(photo_id) DO UPDATE SET"
        " model_kind = excluded.model_kind,"
        " summary = excluded.summary,"
        " tags = excluded.tags,"
        " scene = excluded.scene,"
        " ocr_text = excluded.ocr_text,"
        " search_tokens = excluded.search_tokens,"
        " computed_at = excluded.computed_at",
        (photo_id, model_kind, summary, tags_json, scene, ocr_text, search_tokens, timestamp),
    )
    db.execute("DELETE FROM photo_caption_fts WHERE photo_id = ?", (photo_id,))
    db.execute(
        "INSERT INTO photo_caption_fts (photo_id, search_tokens) VALUES (?, ?)",
        (photo_id, search_tokens),
    )
    return PhotoCaption(
        photo_id=photo_id,
        model_kind=model_kind,
        summary=summary,
        tags=tag_tuple,
        scene=scene,
        ocr_text=ocr_text,
        search_tokens=search_tokens,
        computed_at=timestamp,
    )


def get_photo_caption(
    db: sqlite3.Connection, photo_id: int
) -> PhotoCaption | None:
    """读取单条 caption；不存在返回 None。"""
    row = db.execute(
        "SELECT photo_id, model_kind, summary, tags, scene, ocr_text,"
        " search_tokens, computed_at FROM photo_caption WHERE photo_id = ?",
        (photo_id,),
    ).fetchone()
    if row is None:
        return None
    return PhotoCaption(
        photo_id=int(row[0]),
        model_kind=str(row[1]),
        summary=str(row[2]),
        tags=_parse_tags(row[3]),
        scene=str(row[4]),
        ocr_text=str(row[5]),
        search_tokens=str(row[6]),
        computed_at=str(row[7]),
    )


def search_captions_fts(
    db: sqlite3.Connection, query: str, *, limit: int = 200
) -> list[int]:
    """在 caption FTS5 索引中检索，按 bm25 相关度返回活跃照片 id 列表。"""
    terms = list(dict.fromkeys(tokenize_for_fts(query).split()))
    if not terms or limit <= 0:
        return []
    match_expr = " AND ".join(f'"{term}"' for term in terms)
    rows = db.execute(
        "SELECT f.photo_id"
        " FROM photo_caption_fts f"
        " JOIN photo_caption c ON c.photo_id = f.photo_id"
        " JOIN photo p ON p.id = f.photo_id"
        " WHERE photo_caption_fts MATCH ? AND p.missing_at IS NULL"
        " ORDER BY bm25(photo_caption_fts), f.photo_id"
        " LIMIT ?",
        (match_expr, limit),
    ).fetchall()
    return [int(row[0]) for row in rows]


def caption_index_stats(db: sqlite3.Connection) -> CaptionIndexStats:
    """统计活跃媒体的 caption 覆盖数与已用模型。"""
    total_row = db.execute(
        "SELECT COUNT(*) FROM photo WHERE missing_at IS NULL"
    ).fetchone()
    total = int(total_row[0]) if total_row is not None else 0
    indexed_row = db.execute(
        "SELECT COUNT(*)"
        " FROM photo_caption c"
        " JOIN photo p ON p.id = c.photo_id"
        " WHERE p.missing_at IS NULL"
    ).fetchone()
    indexed = int(indexed_row[0]) if indexed_row is not None else 0
    model_rows = db.execute(
        "SELECT DISTINCT c.model_kind"
        " FROM photo_caption c"
        " JOIN photo p ON p.id = c.photo_id"
        " WHERE p.missing_at IS NULL"
        " ORDER BY c.model_kind"
    ).fetchall()
    return CaptionIndexStats(
        total=total,
        indexed=indexed,
        models=tuple(str(row[0]) for row in model_rows),
    )


def semantic_index_stats(
    db: sqlite3.Connection, kind: str = "siglip2-b16-224/1"
) -> SemanticIndexStats:
    """统计当前库内活跃媒体的语义向量与场地标注覆盖情况。"""
    indexed_photos = int(
        db.execute(
            "SELECT COUNT(*)"
            " FROM embedding e"
            " JOIN photo p ON p.id = e.photo_id"
            " WHERE p.missing_at IS NULL AND p.media_kind = 'photo' AND e.kind = ?",
            (kind,),
        ).fetchone()[0]
    )
    vfe_row = db.execute(
        "SELECT COUNT(DISTINCT v.photo_id), COUNT(*)"
        " FROM video_frame_embedding v"
        " JOIN photo p ON p.id = v.photo_id"
        " WHERE p.missing_at IS NULL AND p.media_kind = 'video' AND v.kind = ?",
        (kind,),
    ).fetchone()
    indexed_videos = int(vfe_row[0])
    video_frames = int(vfe_row[1])
    places = int(
        db.execute(
            "SELECT COUNT(*)"
            " FROM photo_place pl"
            " JOIN photo p ON p.id = pl.photo_id"
            " WHERE p.missing_at IS NULL"
        ).fetchone()[0]
    )
    return SemanticIndexStats(
        kind=kind,
        indexed_photos=indexed_photos,
        indexed_videos=indexed_videos,
        video_frames=video_frames,
        places=places,
    )


# ------------------------------------------------------------ 人物与物体（v19）


@dataclass(frozen=True)
class PersonCluster:
    """人物聚类簇（可命名）。"""

    id: int
    name: str
    cover_face_id: int | None
    cover_photo_id: int | None
    photo_count: int
    updated_at: str

    def as_payload(self) -> dict[str, object]:
        return {
            "id": self.id,
            "name": self.name,
            "photo_count": self.photo_count,
            "cover_photo_id": self.cover_photo_id,
        }


@dataclass(frozen=True)
class PersonIndexStats:
    """活跃照片的人脸检测与人物聚类覆盖统计。"""

    total: int
    indexed: int
    faces: int
    clusters: int
    named_clusters: int

    def as_payload(self) -> dict[str, object]:
        return {
            "total": self.total,
            "indexed": self.indexed,
            "faces": self.faces,
            "clusters": self.clusters,
            "named_clusters": self.named_clusters,
        }


@dataclass(frozen=True)
class PhotoObject:
    """一条检测到的物体标签。"""

    id: int
    photo_id: int
    label: str
    label_zh: str
    confidence: float
    bbox: tuple[float, float, float, float]
    model_kind: str
    computed_at: str

    def as_payload(self) -> dict[str, object]:
        return {
            "id": self.id,
            "photo_id": self.photo_id,
            "label": self.label,
            "label_zh": self.label_zh,
            "confidence": self.confidence,
            "bbox": list(self.bbox),
            "model_kind": self.model_kind,
            "computed_at": self.computed_at,
        }


@dataclass(frozen=True)
class ObjectIndexStats:
    """活跃照片的物体标签覆盖统计。"""

    total: int
    indexed: int
    objects: int
    labels: tuple[str, ...] = ()

    def as_payload(self) -> dict[str, object]:
        return {
            "total": self.total,
            "indexed": self.indexed,
            "objects": self.objects,
            "labels": list(self.labels),
        }


def _bbox_json(bbox: Sequence[float]) -> str:
    return json.dumps([float(value) for value in bbox[:4]], ensure_ascii=False)


def _bbox_from_json(raw: str) -> tuple[float, float, float, float]:
    loaded = json.loads(raw)
    if isinstance(loaded, list) and len(loaded) >= 4:
        return (
            float(loaded[0]),
            float(loaded[1]),
            float(loaded[2]),
            float(loaded[3]),
        )
    return (0.0, 0.0, 0.0, 0.0)


def replace_photo_faces(
    db: sqlite3.Connection,
    photo_id: int,
    faces: Iterable[tuple[tuple[float, float, float, float], bytes, int, float]],
    *,
    model_kind: str,
    computed_at: str | None = None,
) -> int:
    """整张替换某人照片的人脸记录（bbox / embedding blob / dim / score 四元组）。"""
    timestamp = computed_at or datetime.now(UTC).isoformat(timespec="seconds")
    db.execute("DELETE FROM face_detection WHERE photo_id = ?", (photo_id,))
    written = 0
    for bbox, embedding, dim, score in faces:
        db.execute(
            "INSERT INTO face_detection"
            " (photo_id, bbox_json, dim, embedding, cluster_id, det_score,"
            "  model_kind, computed_at)"
            " VALUES (?, ?, ?, ?, NULL, ?, ?, ?)",
            (
                photo_id,
                _bbox_json(bbox),
                int(dim),
                bytes(embedding),
                float(score),
                model_kind,
                timestamp,
            ),
        )
        written += 1
    return written


def _person_cluster_from_row(row: tuple[object, ...]) -> PersonCluster:
    return PersonCluster(
        id=_require_int(row[0]),
        name=str(row[1]) if row[1] is not None else "",
        cover_face_id=_opt_int(row[2]),
        cover_photo_id=_opt_int(row[3]),
        photo_count=_opt_int(row[4]) or 0,
        updated_at=str(row[5]),
    )


def list_person_clusters(db: sqlite3.Connection) -> tuple[PersonCluster, ...]:
    """列出全部人物簇（含未命名），按照片数降序、id 升序。"""
    rows = db.execute(
        "SELECT pc.id, pc.name, pc.cover_face_id, fd.photo_id,"
        " pc.photo_count, pc.updated_at"
        " FROM person_cluster pc"
        " LEFT JOIN face_detection fd ON fd.id = pc.cover_face_id"
        " ORDER BY pc.photo_count DESC, pc.id ASC"
    ).fetchall()
    return tuple(_person_cluster_from_row(row) for row in rows)


def rename_person_cluster(
    db: sqlite3.Connection, cluster_id: int, name: str
) -> PersonCluster:
    """为人物簇命名（空字符串表示取消命名）；簇不存在抛 LookupError。"""
    cleaned = name.strip()
    timestamp = datetime.now(UTC).isoformat(timespec="seconds")
    cursor = db.execute(
        "UPDATE person_cluster SET name = ?, updated_at = ? WHERE id = ?",
        (cleaned, timestamp, cluster_id),
    )
    if cursor.rowcount == 0:
        raise LookupError(f"库里没有 id={cluster_id} 的人物簇")
    row = db.execute(
        "SELECT pc.id, pc.name, pc.cover_face_id, fd.photo_id,"
        " pc.photo_count, pc.updated_at"
        " FROM person_cluster pc"
        " LEFT JOIN face_detection fd ON fd.id = pc.cover_face_id"
        " WHERE pc.id = ?",
        (cluster_id,),
    ).fetchone()
    if row is None:
        raise LookupError(f"库里没有 id={cluster_id} 的人物簇")
    return _person_cluster_from_row(row)


def list_named_persons(db: sqlite3.Connection) -> list[str]:
    """返回所有已命名人物名称（去重、排序）。"""
    rows = db.execute(
        "SELECT DISTINCT name FROM person_cluster"
        " WHERE name != '' ORDER BY name"
    ).fetchall()
    return [str(row[0]) for row in rows if row[0]]


def person_index_stats(
    db: sqlite3.Connection, model_kind: str | None = None
) -> PersonIndexStats:
    """统计活跃照片的人脸与聚类覆盖。"""
    total_row = db.execute(
        "SELECT COUNT(*) FROM photo"
        " WHERE missing_at IS NULL AND media_kind = 'photo'"
    ).fetchone()
    total = int(total_row[0]) if total_row is not None else 0
    if model_kind is None:
        indexed_row = db.execute(
            "SELECT COUNT(DISTINCT fd.photo_id), COUNT(*)"
            " FROM face_detection fd JOIN photo p ON p.id = fd.photo_id"
            " WHERE p.missing_at IS NULL"
        ).fetchone()
    else:
        indexed_row = db.execute(
            "SELECT COUNT(DISTINCT fd.photo_id), COUNT(*)"
            " FROM face_detection fd JOIN photo p ON p.id = fd.photo_id"
            " WHERE p.missing_at IS NULL AND fd.model_kind = ?",
            (model_kind,),
        ).fetchone()
    indexed = int(indexed_row[0] or 0) if indexed_row is not None else 0
    faces = int(indexed_row[1] or 0) if indexed_row is not None else 0
    cluster_row = db.execute(
        "SELECT COUNT(*), COALESCE(SUM(CASE WHEN name != '' THEN 1 ELSE 0 END), 0)"
        " FROM person_cluster"
    ).fetchone()
    clusters = int(cluster_row[0] or 0) if cluster_row is not None else 0
    named = int(cluster_row[1] or 0) if cluster_row is not None else 0
    return PersonIndexStats(
        total=total,
        indexed=indexed,
        faces=faces,
        clusters=clusters,
        named_clusters=named,
    )


def replace_photo_objects(
    db: sqlite3.Connection,
    photo_id: int,
    objects: Iterable[tuple[str, str, float, tuple[float, float, float, float]]],
    *,
    model_kind: str,
    computed_at: str | None = None,
) -> int:
    """整张替换某照片的物体检测标签（label / label_zh / confidence / bbox）。"""
    timestamp = computed_at or datetime.now(UTC).isoformat(timespec="seconds")
    db.execute("DELETE FROM photo_object WHERE photo_id = ?", (photo_id,))
    written = 0
    for label, label_zh, confidence, bbox in objects:
        db.execute(
            "INSERT INTO photo_object"
            " (photo_id, label, label_zh, confidence, bbox_json, model_kind, computed_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                photo_id,
                label,
                label_zh,
                float(confidence),
                _bbox_json(bbox),
                model_kind,
                timestamp,
            ),
        )
        written += 1
    return written


def list_photo_objects(db: sqlite3.Connection, photo_id: int) -> tuple[PhotoObject, ...]:
    rows = db.execute(
        "SELECT id, photo_id, label, label_zh, confidence, bbox_json,"
        " model_kind, computed_at FROM photo_object"
        " WHERE photo_id = ? ORDER BY confidence DESC, id ASC",
        (photo_id,),
    ).fetchall()
    return tuple(
        PhotoObject(
            id=_require_int(row[0]),
            photo_id=_require_int(row[1]),
            label=str(row[2]),
            label_zh=str(row[3]),
            confidence=float(row[4]),
            bbox=_bbox_from_json(str(row[5])),
            model_kind=str(row[6]),
            computed_at=str(row[7]),
        )
        for row in rows
    )


def _normalize_object_labels(labels: str | Sequence[str]) -> list[str]:
    raw = [labels] if isinstance(labels, str) else list(labels)
    cleaned = [str(label).strip() for label in raw if str(label).strip()]
    return list(dict.fromkeys(cleaned))


_OBJECT_MATCH_SQL = (
    "SELECT po.photo_id, po.label, po.label_zh, po.confidence"
    " FROM photo_object po"
    " JOIN photo p ON p.id = po.photo_id"
    " WHERE p.missing_at IS NULL"
    " AND (po.label IN ({placeholders}) OR po.label_zh IN ({placeholders}))"
    " AND po.confidence >= ?"
    " ORDER BY po.confidence DESC, po.photo_id ASC, po.id ASC"
)


def search_photos_by_object(
    db: sqlite3.Connection,
    labels: str | Sequence[str],
    *,
    min_confidence: float = 0.0,
    limit: int = 500,
) -> list[int]:
    """按英文 label 或中文 label_zh 检索命中照片，按最高置信度降序返回 id。"""
    cleaned = _normalize_object_labels(labels)
    if not cleaned or limit <= 0:
        return []
    placeholders = ",".join("?" for _ in cleaned)
    sql = (
        _OBJECT_MATCH_SQL.format(placeholders=placeholders)
        + " LIMIT ?"
    )
    rows = db.execute(sql, (*cleaned, *cleaned, float(min_confidence), limit)).fetchall()
    ordered: list[int] = []
    seen: set[int] = set()
    for row in rows:
        pid = int(row[0])
        if pid not in seen:
            seen.add(pid)
            ordered.append(pid)
    return ordered


def object_matches_for_photos(
    db: sqlite3.Connection,
    labels: str | Sequence[str],
    *,
    min_confidence: float = 0.0,
    limit: int = 500,
) -> dict[int, tuple[str, ...]]:
    """返回 photo_id → 命中的物体展示标签（中文优先），按置信度降序。"""
    cleaned = _normalize_object_labels(labels)
    if not cleaned or limit <= 0:
        return {}
    placeholders = ",".join("?" for _ in cleaned)
    sql = _OBJECT_MATCH_SQL.format(placeholders=placeholders)
    rows = db.execute(sql, (*cleaned, *cleaned, float(min_confidence))).fetchall()
    result: dict[int, list[str]] = {}
    for row in rows:
        pid = int(row[0])
        if pid not in result and len(result) >= limit:
            continue
        display = str(row[2]).strip() or str(row[1]).strip()
        if not display:
            continue
        bucket = result.setdefault(pid, [])
        if display not in bucket:
            bucket.append(display)
    return {pid: tuple(values) for pid, values in result.items()}


def object_index_stats(
    db: sqlite3.Connection, model_kind: str | None = None
) -> ObjectIndexStats:
    """统计活跃照片的物体标签覆盖。"""
    total_row = db.execute(
        "SELECT COUNT(*) FROM photo"
        " WHERE missing_at IS NULL AND media_kind = 'photo'"
    ).fetchone()
    total = int(total_row[0]) if total_row is not None else 0
    if model_kind is None:
        indexed_row = db.execute(
            "SELECT COUNT(DISTINCT po.photo_id), COUNT(*)"
            " FROM photo_object po JOIN photo p ON p.id = po.photo_id"
            " WHERE p.missing_at IS NULL"
        ).fetchone()
        label_rows = db.execute(
            "SELECT DISTINCT po.label FROM photo_object po"
            " JOIN photo p ON p.id = po.photo_id"
            " WHERE p.missing_at IS NULL ORDER BY po.label"
        ).fetchall()
    else:
        indexed_row = db.execute(
            "SELECT COUNT(DISTINCT po.photo_id), COUNT(*)"
            " FROM photo_object po JOIN photo p ON p.id = po.photo_id"
            " WHERE p.missing_at IS NULL AND po.model_kind = ?",
            (model_kind,),
        ).fetchone()
        label_rows = db.execute(
            "SELECT DISTINCT po.label FROM photo_object po"
            " JOIN photo p ON p.id = po.photo_id"
            " WHERE p.missing_at IS NULL AND po.model_kind = ? ORDER BY po.label",
            (model_kind,),
        ).fetchall()
    indexed = int(indexed_row[0] or 0) if indexed_row is not None else 0
    objects = int(indexed_row[1] or 0) if indexed_row is not None else 0
    return ObjectIndexStats(
        total=total,
        indexed=indexed,
        objects=objects,
        labels=tuple(str(row[0]) for row in label_rows if row[0]),
    )


def overview_stats(db_path: Path) -> dict[str, object]:
    """只读聚合当前图库的总览统计（core + facets），供总览中控台展示。"""
    with connect(db_path.resolve()) as db:
        scan_row = db.execute(
            "SELECT folder FROM scan_run ORDER BY id DESC LIMIT 1"
        ).fetchone()
        folder = None if scan_row is None else str(scan_row[0])

        photo_rows = db.execute(
            """
            SELECT p.id, p.size, p.taken_local, p.device_key, p.missing_at,
                   CASE WHEN q.id IS NOT NULL THEN 1 ELSE 0 END AS is_quarantined,
                   p.media_kind
            FROM photo p
            LEFT JOIN quarantine_item q
              ON q.photo_id = p.id AND q.restored_at IS NULL
            """
        ).fetchall()

        latest_decisions: dict[int, str] = {}
        for photo_id, action in db.execute(
            """
            SELECT d.photo_id, d.action
            FROM decision d
            WHERE d.undone_at IS NULL
              AND d.id = (
                  SELECT MAX(id) FROM decision
                  WHERE photo_id = d.photo_id AND undone_at IS NULL
              )
            """
        ):
            latest_decisions[int(photo_id)] = str(action)

        marks_by_photo: dict[int, set[str]] = {}
        for photo_id, kind in db.execute(
            "SELECT photo_id, kind FROM photo_mark WHERE undone_at IS NULL"
        ):
            marks_by_photo.setdefault(int(photo_id), set()).add(str(kind))

        viewed_ids: set[int] = {
            int(row[0]) for row in db.execute("SELECT photo_id FROM photo_view")
        }

        comp_bytes_by_photo: dict[int, int] = {}
        comp_counts: dict[str, int] = dict.fromkeys(COMPANION_KINDS, 0)
        for photo_id, kind, size in db.execute(
            "SELECT photo_id, kind, size FROM companion WHERE missing_at IS NULL"
        ):
            pid = int(photo_id)
            comp_bytes_by_photo[pid] = comp_bytes_by_photo.get(pid, 0) + int(size)
            k = str(kind)
            if k in comp_counts:
                comp_counts[k] += 1

        q_comp_bytes = int(
            db.execute(
                """
                SELECT COALESCE(SUM(c.size), 0)
                FROM quarantine_companion qc
                JOIN companion c ON c.id = qc.companion_id
                WHERE qc.restored_at IS NULL
                """
            ).fetchone()[0]
        )

        # 严格互斥四分区：quarantined > dropped > kept_viewed > unviewed
        quarantined_count = 0
        dropped_count = 0
        kept_viewed_count = 0
        unviewed_count = 0
        missing_count = 0

        # 独立叠加标记（不混入互斥四分区）
        locked_count = 0
        starred_count = 0
        video_count = 0

        active_bytes = 0
        dropped_bytes = 0
        quarantined_bytes = q_comp_bytes

        day_buckets: dict[str, dict[str, int]] = {}
        device_counts: dict[str, int] = {}
        active_ids: set[int] = set()

        for row in photo_rows:
            pid = int(row[0])
            size = int(row[1])
            taken_local = _opt_str(row[2])
            device_key = _opt_str(row[3])
            missing_at = _opt_str(row[4])
            is_q = bool(row[5])
            media_kind = str(row[6])

            if missing_at is not None and not is_q:
                missing_count += 1
                continue

            day = taken_local[:10] if taken_local and len(taken_local) >= 10 else "no-time"
            bucket = day_buckets.setdefault(
                day,
                {
                    "total": 0,
                    "quarantined": 0,
                    "dropped": 0,
                    "kept_viewed": 0,
                    "unviewed": 0,
                },
            )
            bucket["total"] += 1

            if device_key:
                device_counts[device_key] = device_counts.get(device_key, 0) + 1

            if is_q:
                quarantined_count += 1
                quarantined_bytes += size
                bucket["quarantined"] += 1
                continue

            active_ids.add(pid)
            if media_kind == "video":
                video_count += 1
            c_bytes = comp_bytes_by_photo.get(pid, 0)
            active_bytes += size + c_bytes

            marks = marks_by_photo.get(pid, set())
            is_locked = "lock" in marks
            is_starred = "star" in marks
            is_dropped = latest_decisions.get(pid) == "drop" and not is_locked
            is_viewed = pid in viewed_ids

            if is_locked:
                locked_count += 1
            if is_starred:
                starred_count += 1

            if is_dropped:
                dropped_count += 1
                dropped_bytes += size + c_bytes
                bucket["dropped"] += 1
            elif is_viewed:
                kept_viewed_count += 1
                bucket["kept_viewed"] += 1
            else:
                unviewed_count += 1
                bucket["unviewed"] += 1

        pending_trims = list_pending_trims(db)
        pending_trim_count = len(pending_trims)
        trim_releasable_bytes = sum(
            trim.estimated_saved_bytes for trim in pending_trims
        )

        active_count = dropped_count + kept_viewed_count + unviewed_count
        total_photos = quarantined_count + active_count
        total_bytes = active_bytes + quarantined_bytes
        releasable_bytes = dropped_bytes + quarantined_bytes + trim_releasable_bytes

        # 分组概况与按来源拆解（单一口径进度：组复核）
        group_rows = db.execute(
            """
            SELECT g.id, g.reason, COUNT(*) AS cnt
            FROM group_member m
            JOIN photo_group g ON g.id = m.group_id
            JOIN photo p ON p.id = m.photo_id
            WHERE p.missing_at IS NULL
            GROUP BY g.id, g.reason
            """
        ).fetchall()
        multi_groups = 0
        multi_photos = 0
        single_groups = 0
        by_reason: dict[str, int] = {
            "time-window": 0,
            "near-duplicate": 0,
            "visual-similar": 0,
            "no-time": 0,
        }
        for _, reason_raw, cnt_raw in group_rows:
            cnt = int(cnt_raw)
            reason = str(reason_raw)
            if cnt > 1:
                multi_groups += 1
                multi_photos += cnt
                if reason in by_reason:
                    by_reason[reason] += 1
            else:
                single_groups += 1
                if reason == "no-time":
                    by_reason["no-time"] += 1

        total_groups = len(group_rows)
        review_summary = group_reviews(db)
        done_groups = review_summary.counts.done
        remaining_groups = max(0, total_groups - done_groups)

        grun = db.execute(
            "SELECT mode, window_s, visual_algo FROM group_run ORDER BY id DESC LIMIT 1"
        ).fetchone()
        group_mode = None if grun is None else str(grun[0])
        group_window = None if grun is None else int(grun[1])
        visual_algo = None if grun is None else _opt_str(grun[2])

        # 可插拔 facets（有真实计数才返回，零噪音、无命中率）
        facets: list[dict[str, object]] = []
        if video_count > 0:
            facets.append(
                {
                    "id": "video",
                    "kind": "media",
                    "label": "视频",
                    "unit": "个",
                    "count": video_count,
                    "filter": {"media": "video"},
                }
            )
        if by_reason["near-duplicate"] > 0:
            facets.append(
                {
                    "id": "near-duplicate",
                    "kind": "dup",
                    "label": "近似重复",
                    "unit": "组",
                    "count": by_reason["near-duplicate"],
                    "filter": {"reason": "near-duplicate"},
                }
            )
        if visual_algo is not None and by_reason["visual-similar"] > 0:
            facets.append(
                {
                    "id": "visual-similar",
                    "kind": "dup",
                    "label": "画面相似",
                    "unit": "组",
                    "count": by_reason["visual-similar"],
                    "filter": {"reason": "visual-similar"},
                }
            )

        sig_state = signal_state(db)
        if sig_state is not None:
            sig_labels = {
                "sharpness": "疑似糊片",
                "highlight_clip": "高光过曝",
                "shadow_clip": "暗部欠曝",
            }
            for sig_name in signals.SIGNALS:
                flagged_active = sum(
                    1
                    for pid, flags in sig_state.by_photo.items()
                    if pid in active_ids and any(f.signal == sig_name for f in flags)
                )
                if flagged_active > 0:
                    facets.append(
                        {
                            "id": sig_name,
                            "kind": "flag",
                            "label": sig_labels[sig_name],
                            "unit": "张",
                            "count": flagged_active,
                            "filter": {"flag": sig_name},
                        }
                    )

        if missing_count > 0:
            facets.append(
                {
                    "id": "missing",
                    "kind": "issue",
                    "label": "原文件已移走",
                    "unit": "张",
                    "count": missing_count,
                    "filter": None,
                }
            )

        # 按日期排序（no-time 置尾）
        dated_days = sorted(d for d in day_buckets if d != "no-time")
        if "no-time" in day_buckets:
            dated_days.append("no-time")
        by_day = [
            {
                "day": d,
                "total": day_buckets[d]["total"],
                "quarantined": day_buckets[d]["quarantined"],
                "dropped": day_buckets[d]["dropped"],
                "kept_viewed": day_buckets[d]["kept_viewed"],
                "unviewed": day_buckets[d]["unviewed"],
            }
            for d in dated_days
        ]

        devices = [
            {"name": name, "count": count}
            for name, count in sorted(
                device_counts.items(), key=lambda kv: (-kv[1], kv[0])
            )[:6]
        ]

        has_activity = bool(
            kept_viewed_count > 0
            or quarantined_count > 0
            or dropped_count > 0
            or locked_count > 0
            or starred_count > 0
            or done_groups > 0
        )

    return {
        "core": {
            "folder": folder,
            "photos": {
                "total": total_photos,
                "active": active_count,
                "quarantined": quarantined_count,
                "dropped": dropped_count,
                "kept_viewed": kept_viewed_count,
                "unviewed": unviewed_count,
                "missing": missing_count,
                "starred": starred_count,
                "locked": locked_count,
                "pending_trims": pending_trim_count,
                "has_activity": has_activity,
            },
            "bytes": {
                "total": total_bytes,
                "active": active_bytes,
                "dropped": dropped_bytes,
                "quarantined": quarantined_bytes,
                "trim_releasable": trim_releasable_bytes,
                "releasable": releasable_bytes,
            },
            "groups": {
                "total": total_groups,
                "done": done_groups,
                "remaining": remaining_groups,
                "multi": multi_groups,
                "multi_photos": multi_photos,
                "single": single_groups,
                "by_reason": by_reason,
                "mode": group_mode,
                "window_s": group_window,
                "visual_algo": visual_algo,
            },
            "companions": {
                **comp_counts,
                "total": sum(comp_counts.values()),
            },
            "by_day": by_day,
            "devices": devices,
        },
        "facets": facets,
    }
