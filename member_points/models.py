"""
领域枚举、常量与核心数据模型。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any


class ActionType:
    SHUOTI = "shuoti"              # 说题打卡 (10分/次)
    MEIRIYISHI = "meiriyishi"      # 每日一识 (5分/次)
    LIVE_SHARE = "live_share"      # 直播分享 (10分/次)
    LIVE_REVIEW = "live_review"    # 直播心得体会/笔记/好评文字 (15分/次)
    UNKNOWN = "unknown"

    LABELS: dict[str, str] = {
        SHUOTI: "说题打卡",
        MEIRIYISHI: "每日一识",
        LIVE_SHARE: "直播分享",
        LIVE_REVIEW: "直播心得",
        UNKNOWN: "待识别动作",
    }
    LABEL_TO_CODE: dict[str, str] = {v: k for k, v in LABELS.items()}
    LABEL_TO_CODE["直播心得体会／笔记／好评文字"] = LIVE_REVIEW
    LABEL_TO_CODE["直播心得体会/笔记/好评文字"] = LIVE_REVIEW

    @classmethod
    def label(cls, code: str) -> str:
        return cls.LABELS.get(code, code)


class RoomType:
    SHUOTI = "shuoti"              # 说题打卡群
    MEIRIYISHI = "meiriyishi"      # 每日一识活动群（年级群）
    GENERAL = "general"            # 综合群


ACTION_REQUIRED_MEDIA_TYPES: dict[str, str] = {
    ActionType.SHUOTI: "video",
    ActionType.LIVE_SHARE: "image",
    ActionType.LIVE_REVIEW: "image",
}


class CheckinStatus:
    VALID = "valid"                # 有效
    DUPLICATE = "duplicate"        # 重复
    PENDING_REVIEW = "pending_review"  # 待核验
    REJECTED = "rejected"          # 未通过

    LABELS: dict[str, str] = {
        VALID: "有效",
        DUPLICATE: "重复",
        PENDING_REVIEW: "待核验",
        REJECTED: "未通过",
    }
    LABEL_TO_CODE: dict[str, str] = {v: k for k, v in LABELS.items()}

    @classmethod
    def label(cls, code: str) -> str:
        return cls.LABELS.get(code, code)


class ManualStatus:
    NONE = "none"                  # 未介入
    APPROVED = "approved"          # 人工判定有效
    REJECTED = "rejected"          # 人工驳回
    ADJUSTED = "adjusted"          # 人工调分

    LABELS: dict[str, str] = {
        NONE: "未介入",
        APPROVED: "人工判定有效",
        REJECTED: "人工驳回",
        ADJUSTED: "人工调分",
    }
    LABEL_TO_CODE: dict[str, str] = {
        "未介入": NONE,
        "": NONE,
        "人工判定有效": APPROVED,
        "有效": APPROVED,
        "通过": APPROVED,
        "人工通过": APPROVED,
        "人工驳回": REJECTED,
        "驳回": REJECTED,
        "未通过": REJECTED,
        "人工调分": ADJUSTED,
        "调分": ADJUSTED,
    }

    @classmethod
    def label(cls, code: str) -> str:
        return cls.LABELS.get(code, "未介入")


class DedupScope:
    DAILY = "daily"                # 家长唯一ID + 动作 + 自然日 最多 1 次
    LIVE_SESSION = "live_session"  # 家长唯一ID + 动作 + 直播场次 最多 1 次
    PER_VIDEO = "per_video"        # 按有效视频个数统计（说题打卡：发几个不同视频算几次）
    PER_MESSAGE = "per_message"    # 每条有效打卡独立计分


@dataclass
class RoomConfig:
    room_id: str
    room_name: str = ""
    room_type: str = RoomType.GENERAL
    grade_hint: str = ""
    is_active: bool = True
    feishu_record_id: str | None = None


@dataclass
class LiveSession:
    id: int | None
    session_code: str
    session_title: str
    live_date: date
    window_start: datetime | None = None
    window_end: datetime | None = None
    min_watch_minutes: int = 30
    is_active: bool = True
    feishu_record_id: str | None = None


@dataclass
class ActivityTemplate:
    id: int | None
    action_type: str
    title: str
    template_text: str
    points_value: int
    min_match_chars: int = 5
    dedup_scope: str = DedupScope.DAILY
    applicable_room_types: list[str] = field(
        default_factory=lambda: [RoomType.SHUOTI, RoomType.MEIRIYISHI, RoomType.GENERAL]
    )
    valid_date_start: date | None = None
    valid_date_end: date | None = None
    episode_tag: str = ""
    live_session_id: int | None = None
    keywords: list[str] = field(default_factory=list)
    require_media: bool = False
    is_active: bool = True
    feishu_record_id: str | None = None


@dataclass
class MediaItem:
    sdkfileid: str
    media_type: str                # image | video | file
    md5: str = ""
    ext: str = ""
    size: int = 0
    file_name: str = ""
    archive_path: str = ""         # 服务器持久化相对路径，如 2026/12/16/ab12...jpg
    oss_url: str = ""              # 可选云对象存储 URL
    feishu_file_token: str = ""    # 上传飞书多维表格后的附件 file_token

    def to_dict(self) -> dict[str, Any]:
        return {
            "sdkfileid": self.sdkfileid,
            "media_type": self.media_type,
            "md5": self.md5,
            "ext": self.ext,
            "size": self.size,
            "file_name": self.file_name,
            "archive_path": self.archive_path,
            "oss_url": self.oss_url,
            "feishu_file_token": self.feishu_file_token,
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "MediaItem":
        return cls(
            sdkfileid=str(d.get("sdkfileid") or ""),
            media_type=str(d.get("media_type") or "image"),
            md5=str(d.get("md5") or ""),
            ext=str(d.get("ext") or ""),
            size=int(d.get("size") or 0),
            file_name=str(d.get("file_name") or ""),
            archive_path=str(d.get("archive_path") or ""),
            oss_url=str(d.get("oss_url") or ""),
            feishu_file_token=str(d.get("feishu_file_token") or ""),
        )


@dataclass
class RawMessage:
    msgid: str
    seq: int
    room_id: str
    room_name: str
    sender_id: str
    sender_wx_name: str
    sender_group_nick: str
    msg_type: str
    msg_time: datetime
    biz_date: date
    text_content: str = ""
    media_items: list[MediaItem] = field(default_factory=list)
    is_revoked: bool = False
    revoked_at: datetime | None = None
    revoke_msgid: str | None = None
    process_status: str = "pending"
    raw_payload: dict[str, Any] = field(default_factory=dict)


@dataclass
class ParentProfile:
    parent_id: str
    wx_nickname: str = ""
    group_nicknames: dict[str, str] = field(default_factory=dict)
    nickname_history: list[str] = field(default_factory=list)
    student_name: str = ""
    grade: str = ""
    joined_room_ids: list[str] = field(default_factory=list)
    joined_room_names: list[str] = field(default_factory=list)

    shuoti_count: int = 0
    shuoti_points: int = 0
    meiriyishi_count: int = 0
    meiriyishi_points: int = 0
    live_share_count: int = 0
    live_share_points: int = 0
    live_review_count: int = 0
    live_review_points: int = 0

    today_points: int = 0
    week_points: int = 0
    month_points: int = 0
    total_points: int = 0
    points_source_summary: str = ""
    last_checkin_at: datetime | None = None

    feishu_summary_record_id: str | None = None
    feishu_need_sync: bool = True
    feishu_synced_at: datetime | None = None


@dataclass
class ParentRoomSummary:
    """分群家长积分汇总（一客一群一行，仅统计该家长在本群内获得的积分，用于单群发榜）。"""

    parent_id: str
    room_id: str
    room_name: str = ""
    display_nickname: str = ""
    wx_nickname: str = ""
    student_name: str = ""
    grade: str = ""

    shuoti_count: int = 0
    shuoti_points: int = 0
    meiriyishi_count: int = 0
    meiriyishi_points: int = 0
    live_share_count: int = 0
    live_share_points: int = 0
    live_review_count: int = 0
    live_review_points: int = 0

    today_points: int = 0
    week_points: int = 0
    month_points: int = 0
    total_points: int = 0
    points_source_summary: str = ""
    last_checkin_at: datetime | None = None

    feishu_room_summary_record_id: str | None = None
    feishu_need_sync: bool = True
    feishu_synced_at: datetime | None = None


@dataclass
class CheckinRecord:
    id: int | None
    summary_title: str
    parent_id: str
    display_nickname: str
    student_name_snapshot: str
    grade_snapshot: str
    room_id: str
    room_name: str
    biz_date: date
    live_session_id: int | None
    msg_time: datetime
    primary_msgid: str
    related_msgids: list[str] = field(default_factory=list)
    raw_text: str = ""
    media_attachments: list[MediaItem] = field(default_factory=list)

    # 机器识别列 (System-owned)
    action_type: str = ActionType.UNKNOWN
    activity_title: str = ""       # 对应“哪场活动”（取自命中的模板名称，如“12-17期末直播-分享”）
    matched_template_id: int | None = None
    matched_template_text: str = ""
    matched_substring: str = ""
    matched_char_count: int = 0
    auto_status: str = CheckinStatus.PENDING_REVIEW
    auto_points: int = 0
    auto_reason: str = ""

    # 运营复核列 (Human-owned)
    manual_status: str = ManualStatus.NONE
    manual_points: int | None = None
    manual_reason: str = ""
    manual_operator_id: str = ""
    manual_operator_name: str = ""
    manual_updated_at: datetime | None = None
    audit_history_text: str = ""

    # 最终生效列
    dedup_key: str | None = None
    effective_status: str = CheckinStatus.PENDING_REVIEW
    effective_points: int = 0

    # 飞书多维表格同步状态
    feishu_detail_record_id: str | None = None
    feishu_need_sync: bool = True
    feishu_synced_at: datetime | None = None


@dataclass
class AuditLogEntry:
    id: int | None
    checkin_id: int
    parent_id: str
    change_source: str             # feishu_manual | wecom_revoke | rule_recalc | system_init
    old_effective_status: str | None
    new_effective_status: str
    old_effective_points: int | None
    new_effective_points: int
    old_manual_status: str | None = None
    new_manual_status: str | None = None
    reason: str = ""
    operator_id: str = ""
    operator_name: str = ""
    extra_diff: dict[str, Any] = field(default_factory=dict)
    created_at: datetime | None = None
