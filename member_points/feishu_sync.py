"""
飞书多维表格（Base / Bitable）自动建表与 PG <-> 飞书双向同步引擎。

核心设计：
1. 一键初始化 3 张多维表格（《活动模板配置表》《家长积分汇总表》《积分明细表》）及双向关联字段；
2. 机器只写列与运营人工复核列严格分离：更新已有明细行时绝不触碰「人工复核结论 / 人工调整分值 / 复核原因」；
3. 增量捕获运营在多维表格中的人工改判（含读取飞书系统「最后修改人」），写入 PG 审计表、重算积分并回写历史流水与汇总表。
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from member_points.engine import PointsEngine
from member_points.ingestor import LocalMediaArchiver, MEDIA_RETENTION_DAYS
from member_points.models import (
    ActionType,
    ActivityTemplate,
    CheckinRecord,
    CheckinStatus,
    DedupScope,
    ManualStatus,
    ParentProfile,
    ParentRoomSummary,
    RoomType,
)
from member_points.repository import PointsRepository
from wecom_msgaudit.feishu_bitable_client import FeishuBitableClient

TZ_SH = ZoneInfo("Asia/Shanghai")

DEDUP_SCOPE_TO_LABEL: dict[str, str] = {
    DedupScope.DAILY: "每天最多1次",
    DedupScope.LIVE_SESSION: "每场直播最多1次",
    DedupScope.PER_VIDEO: "按视频个数计分",
    DedupScope.PER_MESSAGE: "按每条有效消息计分",
}
LABEL_TO_DEDUP_SCOPE: dict[str, str] = {v: k for k, v in DEDUP_SCOPE_TO_LABEL.items()}

ROOM_TYPE_TO_LABEL: dict[str, str] = {
    RoomType.SHUOTI: "说题打卡群",
    RoomType.MEIRIYISHI: "每日一识群",
    RoomType.GENERAL: "综合群",
}
LABEL_TO_ROOM_TYPE: dict[str, str] = {v: k for k, v in ROOM_TYPE_TO_LABEL.items()}


def _extract_feishu_text(val: Any) -> str:
    """兼容飞书 Bitable GET records 与 POST records/search 的多种文本/单选结构。"""
    if val is None:
        return ""
    if isinstance(val, str):
        return val.strip()
    if isinstance(val, (int, float, bool)):
        return str(val).strip()
    if isinstance(val, dict):
        return str(val.get("text") or val.get("name") or "").strip()
    if isinstance(val, list):
        parts: list[str] = []
        for item in val:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                t = item.get("text") or item.get("name")
                if t is not None:
                    parts.append(str(t))
        return "".join(parts).strip()
    return str(val).strip()


def _extract_feishu_int(val: Any) -> int | None:
    if val is None or val == "":
        return None
    if isinstance(val, bool):
        return int(val)
    if isinstance(val, (int, float)):
        return int(round(val))
    txt = _extract_feishu_text(val)
    if not txt:
        return None
    try:
        return int(round(float(txt)))
    except ValueError:
        return None


def _extract_feishu_date(val: Any) -> date | None:
    if val is None or val == "":
        return None
    if isinstance(val, (int, float)):
        ms = int(val)
        return datetime.fromtimestamp(ms / 1000.0, tz=TZ_SH).date()
    txt = _extract_feishu_text(val)
    if not txt:
        return None
    if txt.isdigit():
        return datetime.fromtimestamp(int(txt) / 1000.0, tz=TZ_SH).date()
    for sep in ("/", "-"):
        parts = txt[:10].split(sep)
        if len(parts) == 3 and all(p.isdigit() for p in parts):
            return date(int(parts[0]), int(parts[1]), int(parts[2]))
    return None


def _extract_feishu_user(val: Any) -> tuple[str, str]:
    """从飞书系统字段「最后修改人」提取 (operator_name, operator_id)。"""
    if isinstance(val, list) and val:
        first = val[0]
        if isinstance(first, dict):
            return (
                str(first.get("name") or first.get("en_name") or "").strip(),
                str(first.get("id") or "").strip(),
            )
    if isinstance(val, dict):
        return (
            str(val.get("name") or val.get("en_name") or "").strip(),
            str(val.get("id") or "").strip(),
        )
    return ("", "")


def _dt_to_ms(dt: datetime | None) -> int | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=TZ_SH)
    return int(dt.timestamp() * 1000)


def _date_to_ms(d: date | None) -> int | None:
    if d is None:
        return None
    dt = datetime(d.year, d.month, d.day, 0, 0, 0, tzinfo=TZ_SH)
    return int(dt.timestamp() * 1000)


class FeishuPointsSyncService:
    """
    负责积分系统与飞书多维表格之间的表结构初始化及双向增量数据同步。
    """

    def __init__(
        self,
        *,
        bitable: FeishuBitableClient,
        repo: PointsRepository,
        engine: PointsEngine,
        base_token: str,
        template_table_id: str | None = None,
        summary_table_id: str | None = None,
        detail_table_id: str | None = None,
        room_summary_table_id: str | None = None,
        archiver: LocalMediaArchiver | None = None,
    ) -> None:
        self.bitable = bitable
        self.repo = repo
        self.engine = engine
        self.base_token = base_token
        self.template_table_id = template_table_id
        self.summary_table_id = summary_table_id
        self.detail_table_id = detail_table_id
        self.room_summary_table_id = room_summary_table_id
        self.archiver = archiver

    # ------------------------------------------------------------------
    # 1. 多维表格核心表及双向关联字段一键初始化
    # ------------------------------------------------------------------
    def setup_tables_and_fields(self) -> dict[str, str]:
        """
        在 base_token 下按需创建或补齐 4 张核心表及全部字段（含双向关联字段与《分群家长积分榜》）。
        返回 {"template_table_id": ..., "summary_table_id": ..., "detail_table_id": ..., "room_summary_table_id": ...}。
        """
        raw_tables = self.bitable.list_tables(self.base_token, page_size=100)
        existing_tables = {
            str(t.get("name") or ""): str(t.get("table_id") or "")
            for t in ((raw_tables.get("data") or {}).get("items") or [])
        }

        def get_or_create_table(tid: str | None, default_name: str) -> str:
            if tid:
                return tid
            if default_name in existing_tables and existing_tables[default_name]:
                return existing_tables[default_name]
            resp = self.bitable.create_table(self.base_token, name=default_name)
            return str((resp.get("data") or {}).get("table_id") or "")

        tpl_tid = get_or_create_table(self.template_table_id, "打卡模板与规则配置表")
        sum_tid = get_or_create_table(self.summary_table_id, "家长积分汇总表")
        det_tid = get_or_create_table(self.detail_table_id, "积分明细表")
        room_sum_tid = get_or_create_table(self.room_summary_table_id, "分群家长积分榜")

        self.template_table_id = tpl_tid
        self.summary_table_id = sum_tid
        self.detail_table_id = det_tid
        self.room_summary_table_id = room_sum_tid

        self._ensure_fields(tpl_tid, primary_name="模板名称", specs=self._template_field_specs())
        self._ensure_fields(sum_tid, primary_name="家长显示名", specs=self._summary_field_specs())
        self._ensure_fields(
            det_tid,
            primary_name="明细摘要",
            specs=self._detail_field_specs(summary_table_id=sum_tid),
        )
        self._ensure_fields(
            room_sum_tid,
            primary_name="家长显示名",
            specs=self._room_summary_field_specs(),
        )
        self._clear_initial_blank_rows(sum_tid, key_field="家长唯一ID")
        self._clear_initial_blank_rows(det_tid, key_field="原始消息ID")
        self._clear_initial_blank_rows(room_sum_tid, key_field="家长唯一ID")

        return {
            "template_table_id": tpl_tid,
            "summary_table_id": sum_tid,
            "detail_table_id": det_tid,
            "room_summary_table_id": room_sum_tid,
        }

    def _clear_initial_blank_rows(self, table_id: str, *, key_field: str) -> None:
        """清理飞书新建数据表时默认生成的 10 行空白占位行（仅删关键列为空的行，不动真实数据）。"""
        raw = self.bitable.list_records(self.base_token, table_id, page_size=100)
        items = ((raw.get("data") or {}).get("items")) or []
        blank_ids = [
            str(it.get("record_id"))
            for it in items
            if it.get("record_id") and not _extract_feishu_text((it.get("fields") or {}).get(key_field))
        ]
        if blank_ids:
            self.bitable.batch_delete_records(self.base_token, table_id, blank_ids)

    def seed_templates_to_feishu_if_empty(self) -> int:
        """若飞书《活动模板配置表》尚无有效模板记录，自动写入 4 条默认打卡模板供运营直接查看与修改。"""
        if not self.template_table_id:
            return 0
        raw = self.bitable.list_records(self.base_token, self.template_table_id, page_size=20)
        items = ((raw.get("data") or {}).get("items")) or []
        valid_existing = [
            it for it in items if _extract_feishu_text((it.get("fields") or {}).get("积分动作"))
        ]
        if valid_existing:
            return 0

        # 清理新建表自带的空白占位行
        blank_ids = [
            str(it.get("record_id"))
            for it in items
            if it.get("record_id") and not _extract_feishu_text((it.get("fields") or {}).get("积分动作"))
        ]
        if blank_ids:
            self.bitable.batch_delete_records(self.base_token, self.template_table_id, blank_ids)

        seed_rows = [
            {
                "模板名称": "默认-说题打卡模板",
                "积分动作": "说题打卡",
                "标准模板文字": "日积跬步，以至千里，养成输出习惯，才能内化知识。x年级xx同学，说题打卡第x天",
                "连续匹配字数阈值": 5,
                "单次分值": 10,
                "去重口径": "按视频个数计分",
                "适用群类型": ["说题打卡群", "综合群"],
                "要求附带截图或视频": True,
                "是否启用": True,
            },
            {
                "模板名称": "默认-每日一识模板",
                "积分动作": "每日一识",
                "标准模板文字": "每日小知识问答第x天已完成；第1题：答案｜第2题：答案",
                "连续匹配字数阈值": 5,
                "单次分值": 5,
                "去重口径": "每天最多1次",
                "适用群类型": ["每日一识群", "综合群"],
                "要求附带截图或视频": False,
                "是否启用": True,
            },
            {
                "模板名称": "默认-直播分享模板",
                "积分动作": "直播分享",
                "标准模板文字": "xx同学已分享，并按要求保留分享记录、在群内发送截图",
                "连续匹配字数阈值": 5,
                "单次分值": 10,
                "去重口径": "每场直播最多1次",
                "适用群类型": ["说题打卡群", "每日一识群", "综合群"],
                "要求附带截图或视频": True,
                "是否启用": True,
            },
            {
                "模板名称": "默认-直播心得/笔记/好评识别",
                "积分动作": "直播心得",
                "标准模板文字": "",
                "识别关键词": "直播心得,直播笔记,听课笔记,听课心得,直播收获,直播好评",
                "连续匹配字数阈值": 5,
                "单次分值": 15,
                "去重口径": "每场直播最多1次",
                "适用群类型": ["说题打卡群", "每日一识群", "综合群"],
                "要求附带截图或视频": True,
                "是否启用": True,
            },
        ]
        for fields in seed_rows:
            self.bitable.create_record(self.base_token, self.template_table_id, fields)
        return len(seed_rows)

    def _ensure_fields(
        self,
        table_id: str,
        *,
        primary_name: str,
        specs: list[dict[str, Any]],
    ) -> None:
        items = self.bitable.list_all_field_items(self.base_token, table_id)
        existing_names = {str(it.get("field_name") or "") for it in items}

        # 将默认首列（索引列）重命名为可读业务主列（如“明细摘要”、“家长显示名”）
        for it in items:
            if it.get("is_primary") and it.get("field_name") != primary_name:
                if primary_name not in existing_names and it.get("type") == 1:
                    fid = str(it.get("field_id") or "")
                    if fid:
                        self.bitable._put(
                            f"/bitable/v1/apps/{self.base_token}/tables/{table_id}/fields/{fid}",
                            {"field_name": primary_name, "type": 1},
                        )
                        existing_names.add(primary_name)
                break

        for spec in specs:
            fname = spec["field_name"]
            if fname in existing_names:
                continue
            self.bitable._post(
                f"/bitable/v1/apps/{self.base_token}/tables/{table_id}/fields",
                spec,
            )
            existing_names.add(fname)

    @staticmethod
    def _template_field_specs() -> list[dict[str, Any]]:
        return [
            {
                "field_name": "积分动作",
                "type": 3,
                "property": {
                    "options": [
                        {"name": "说题打卡"},
                        {"name": "每日一识"},
                        {"name": "直播分享"},
                        {"name": "直播心得"},
                    ]
                },
            },
            {"field_name": "标准模板文字", "type": 1},
            {"field_name": "识别关键词", "type": 1},
            {"field_name": "连续匹配字数阈值", "type": 2, "property": {"formatter": "0"}},
            {"field_name": "单次分值", "type": 2, "property": {"formatter": "0"}},
            {
                "field_name": "去重口径",
                "type": 3,
                "property": {
                    "options": [
                        {"name": "每天最多1次"},
                        {"name": "每场直播最多1次"},
                        {"name": "按视频个数计分"},
                        {"name": "按每条有效消息计分"},
                    ]
                },
            },
            {
                "field_name": "适用群类型",
                "type": 4,
                "property": {
                    "options": [
                        {"name": "说题打卡群"},
                        {"name": "每日一识群"},
                        {"name": "综合群"},
                    ]
                },
            },
            {
                "field_name": "适用开始日期",
                "type": 5,
                "property": {"date_formatter": "yyyy/MM/dd", "auto_fill": False},
            },
            {
                "field_name": "适用结束日期",
                "type": 5,
                "property": {"date_formatter": "yyyy/MM/dd", "auto_fill": False},
            },
            {"field_name": "要求附带截图或视频", "type": 7},
            {"field_name": "是否启用", "type": 7},
        ]

    @staticmethod
    def _summary_field_specs() -> list[dict[str, Any]]:
        num = {"formatter": "0"}
        return [
            {"field_name": "家长唯一ID", "type": 1},
            {"field_name": "微信昵称", "type": 1},
            {"field_name": "曾用昵称", "type": 1},
            {"field_name": "学生姓名", "type": 1},
            {"field_name": "年级", "type": 1},
            {"field_name": "所在群名", "type": 1},
            {"field_name": "说题打卡次数", "type": 2, "property": num},
            {"field_name": "说题打卡积分", "type": 2, "property": num},
            {"field_name": "每日一识次数", "type": 2, "property": num},
            {"field_name": "每日一识积分", "type": 2, "property": num},
            {"field_name": "直播分享次数", "type": 2, "property": num},
            {"field_name": "直播分享积分", "type": 2, "property": num},
            {"field_name": "直播心得次数", "type": 2, "property": num},
            {"field_name": "直播心得积分", "type": 2, "property": num},
            {"field_name": "当日积分", "type": 2, "property": num},
            {"field_name": "本周积分", "type": 2, "property": num},
            {"field_name": "累计总积分", "type": 2, "property": num},
            {"field_name": "有效积分来源明细", "type": 1},
            {
                "field_name": "最近打卡时间",
                "type": 5,
                "property": {"date_formatter": "yyyy/MM/dd HH:mm", "auto_fill": False},
            },
        ]

    @staticmethod
    def _room_summary_field_specs() -> list[dict[str, Any]]:
        """《分群家长积分榜》字段定义：仅统计家长在本群获得的积分，按群分组排榜便于直接截图发群。"""
        num = {"formatter": "0"}
        return [
            {"field_name": "群名称", "type": 3, "property": {"options": []}},
            {"field_name": "群内昵称", "type": 1},
            {"field_name": "微信昵称", "type": 1},
            {"field_name": "学生姓名", "type": 1},
            {"field_name": "年级", "type": 1},
            {"field_name": "本群累计积分", "type": 2, "property": num},
            {"field_name": "本群本周积分", "type": 2, "property": num},
            {"field_name": "本群当日积分", "type": 2, "property": num},
            {"field_name": "本群说题次数", "type": 2, "property": num},
            {"field_name": "本群说题积分", "type": 2, "property": num},
            {"field_name": "本群每日一识次数", "type": 2, "property": num},
            {"field_name": "本群每日一识积分", "type": 2, "property": num},
            {"field_name": "本群直播分享次数", "type": 2, "property": num},
            {"field_name": "本群直播分享积分", "type": 2, "property": num},
            {"field_name": "本群直播心得次数", "type": 2, "property": num},
            {"field_name": "本群直播心得积分", "type": 2, "property": num},
            {"field_name": "本群积分明细", "type": 1},
            {
                "field_name": "最近打卡时间",
                "type": 5,
                "property": {"date_formatter": "yyyy/MM/dd HH:mm", "auto_fill": False},
            },
            {"field_name": "家长唯一ID", "type": 1},
            {"field_name": "群ID", "type": 1},
        ]

    @staticmethod
    def _detail_field_specs(summary_table_id: str) -> list[dict[str, Any]]:
        num = {"formatter": "0"}
        status_opts = [
            {"name": "有效"},
            {"name": "重复"},
            {"name": "待核验"},
            {"name": "未通过"},
        ]
        return [
            {
                "field_name": "所属家长",
                "type": 21,
                "property": {
                    "table_id": summary_table_id,
                    "multiple": False,
                    "back_field_name": "打卡积分明细",
                },
            },
            {"field_name": "家长唯一ID", "type": 1},
            {"field_name": "打卡当时昵称", "type": 1},
            {"field_name": "学生姓名", "type": 1},
            {"field_name": "年级", "type": 1},
            {"field_name": "群名称", "type": 1},
            {"field_name": "群ID", "type": 1},
            {
                "field_name": "归属日期",
                "type": 5,
                "property": {"date_formatter": "yyyy/MM/dd", "auto_fill": False},
            },
            {
                "field_name": "发送时间",
                "type": 5,
                "property": {"date_formatter": "yyyy/MM/dd HH:mm", "auto_fill": False},
            },
            {
                "field_name": "积分动作",
                "type": 3,
                "property": {
                    "options": [
                        {"name": "说题打卡"},
                        {"name": "每日一识"},
                        {"name": "直播分享"},
                        {"name": "直播心得"},
                        {"name": "待识别动作"},
                    ]
                },
            },
            {"field_name": "所属活动", "type": 1},
            {"field_name": "原始消息", "type": 1},
            {"field_name": "原始消息ID", "type": 1},
            {"field_name": "截图／附件", "type": 17},
            {"field_name": "附件归档路径", "type": 1},
            {"field_name": "命中模板", "type": 1},
            {"field_name": "匹配文字", "type": 1},
            {"field_name": "匹配字数", "type": 2, "property": num},
            {"field_name": "机器初判状态", "type": 3, "property": {"options": status_opts}},
            {"field_name": "机器初判原因", "type": 1},
            {"field_name": "最终有效状态", "type": 3, "property": {"options": status_opts}},
            {"field_name": "本次生效积分", "type": 2, "property": num},
            {"field_name": "去重键", "type": 1},
            {
                "field_name": "人工复核结论",
                "type": 3,
                "property": {
                    "options": [
                        {"name": "未介入"},
                        {"name": "人工判定有效"},
                        {"name": "人工驳回"},
                        {"name": "人工调分"},
                    ]
                },
            },
            {"field_name": "人工调整分值", "type": 2, "property": num},
            {"field_name": "复核原因", "type": 1},
            {"field_name": "人工复核记录", "type": 1},
            {"field_name": "最后修改人", "type": 1004},
            {
                "field_name": "最后修改时间",
                "type": 1002,
                "property": {"date_formatter": "yyyy/MM/dd HH:mm"},
            },
        ]

    # ------------------------------------------------------------------
    # 2. 从飞书《活动模板配置表》同步运营配置的模板到 PG
    # ------------------------------------------------------------------
    def pull_templates_from_feishu(self) -> int:
        if not self.template_table_id:
            return 0
        synced = 0
        page_token: str | None = None
        while True:
            raw = self.bitable.list_records(
                self.base_token, self.template_table_id, page_size=200, page_token=page_token
            )
            data = raw.get("data") or {}
            for item in data.get("items") or []:
                rid = str(item.get("record_id") or "").strip()
                fields = item.get("fields") or {}
                if not rid or not fields:
                    continue
                act_label = _extract_feishu_text(fields.get("积分动作"))
                action_type = ActionType.LABEL_TO_CODE.get(act_label)
                if not action_type or action_type == ActionType.UNKNOWN:
                    continue

                tpl_text = _extract_feishu_text(fields.get("标准模板文字"))
                kw_raw = _extract_feishu_text(fields.get("识别关键词"))
                keywords = [
                    k.strip()
                    for k in kw_raw.replace("｜", "|").replace("，", ",").replace("|", ",").split(",")
                    if k.strip()
                ]
                if not tpl_text and not keywords:
                    continue

                min_chars = _extract_feishu_int(fields.get("连续匹配字数阈值")) or 5
                pts = _extract_feishu_int(fields.get("单次分值"))
                if pts is None:
                    pts = {
                        ActionType.SHUOTI: 10,
                        ActionType.MEIRIYISHI: 5,
                        ActionType.LIVE_SHARE: 10,
                        ActionType.LIVE_REVIEW: 15,
                    }.get(action_type, 10)

                scope_lbl = _extract_feishu_text(fields.get("去重口径"))
                dedup_scope = LABEL_TO_DEDUP_SCOPE.get(scope_lbl, DedupScope.DAILY)

                raw_rtypes = fields.get("适用群类型")
                room_types: list[str] = []
                if isinstance(raw_rtypes, list):
                    for rt in raw_rtypes:
                        code = LABEL_TO_ROOM_TYPE.get(_extract_feishu_text(rt))
                        if code:
                            room_types.append(code)
                if not room_types:
                    room_types = [RoomType.SHUOTI, RoomType.MEIRIYISHI, RoomType.GENERAL]

                is_active_val = fields.get("是否启用")
                is_active = True if is_active_val is None else bool(is_active_val)

                tpl = ActivityTemplate(
                    id=None,
                    action_type=action_type,
                    title=_extract_feishu_text(fields.get("模板名称")) or act_label,
                    template_text=tpl_text,
                    points_value=max(0, pts),
                    min_match_chars=max(1, min_chars),
                    dedup_scope=dedup_scope,
                    applicable_room_types=room_types,
                    valid_date_start=_extract_feishu_date(fields.get("适用开始日期")),
                    valid_date_end=_extract_feishu_date(fields.get("适用结束日期")),
                    keywords=keywords,
                    require_media=bool(fields.get("要求附带截图或视频")),
                    is_active=is_active,
                    feishu_record_id=rid,
                )
                self.repo.upsert_template(tpl)
                synced += 1

            if not data.get("has_more") or not data.get("page_token"):
                break
            page_token = str(data["page_token"])
        return synced

    # ------------------------------------------------------------------
    # 3. 轮询飞书《积分明细表》捕获运营人工复核变更 -> 写 PG 审计表 -> 重算积分
    # ------------------------------------------------------------------
    def _attachment_cutoff(self, reference_date: date | None = None) -> date | None:
        retention_days = self.archiver.retention_days if self.archiver else MEDIA_RETENTION_DAYS
        if retention_days <= 0:
            return None
        return (reference_date or datetime.now(TZ_SH).date()) - timedelta(days=retention_days)

    def poll_manual_reviews_from_feishu(
        self, *, reference_date: date | None = None
    ) -> int:
        return self.poll_detail_records_from_feishu(
            reference_date=reference_date, cleanup_expired_attachments=False
        )["manual_reviews_applied"]

    def poll_detail_records_from_feishu(
        self,
        *,
        reference_date: date | None = None,
        cleanup_expired_attachments: bool = True,
    ) -> dict[str, int]:
        """先读取人工改判，再清空过期的截图字段，避免清理覆盖最后修改人。"""
        if not self.detail_table_id:
            return {"manual_reviews_applied": 0, "expired_attachments_cleared": 0}
        applied = 0
        cutoff = self._attachment_cutoff(reference_date) if cleanup_expired_attachments else None
        expired_record_ids: list[str] = []
        page_token: str | None = None
        while True:
            raw = self.bitable.list_records(
                self.base_token, self.detail_table_id, page_size=200, page_token=page_token
            )
            data = raw.get("data") or {}
            for item in data.get("items") or []:
                feishu_rid = str(item.get("record_id") or "").strip()
                fields = item.get("fields") or {}
                if not feishu_rid or not fields:
                    continue

                rec = self.repo.get_checkin_by_feishu_record_id(feishu_rid)
                if cutoff is not None and fields.get("截图／附件"):
                    biz_date = rec.biz_date if rec else _extract_feishu_date(fields.get("归属日期"))
                    if biz_date is None:
                        biz_date = _extract_feishu_date(fields.get("发送时间"))
                    if biz_date is not None and biz_date < cutoff:
                        expired_record_ids.append(feishu_rid)
                if rec is None or rec.id is None:
                    continue

                raw_conclusion = _extract_feishu_text(fields.get("人工复核结论"))
                feishu_manual_status = ManualStatus.LABEL_TO_CODE.get(
                    raw_conclusion, ManualStatus.NONE
                )
                feishu_manual_points = _extract_feishu_int(fields.get("人工调整分值"))
                feishu_reason = _extract_feishu_text(fields.get("复核原因"))

                # 幂等比对：仅当运营操作列与 PG 快照不一致时才触发审计与重算，杜绝死循环
                if (
                    feishu_manual_status == rec.manual_status
                    and feishu_manual_points == rec.manual_points
                    and feishu_reason == rec.manual_reason
                ):
                    continue

                op_name, op_id = _extract_feishu_user(fields.get("最后修改人"))
                mod_ms = _extract_feishu_int(fields.get("最后修改时间"))
                op_dt = (
                    datetime.fromtimestamp(mod_ms / 1000.0, tz=TZ_SH)
                    if mod_ms
                    else datetime.now(TZ_SH)
                )

                self.engine.apply_manual_review(
                    checkin_id=rec.id,
                    manual_status=feishu_manual_status,
                    manual_points=feishu_manual_points,
                    reason=feishu_reason,
                    operator_name=op_name or "飞书运营复核",
                    operator_id=op_id,
                    operated_at=op_dt,
                    reference_date=reference_date,
                )
                applied += 1

            if not data.get("has_more") or not data.get("page_token"):
                break
            page_token = str(data["page_token"])
        # 完成分页读取后再清理，避免修改记录影响分页及本轮人工审核识别。
        for rid in expired_record_ids:
            self.bitable.update_record(
                self.base_token, self.detail_table_id, rid, {"截图／附件": None}
            )
        return {
            "manual_reviews_applied": applied,
            "expired_attachments_cleared": len(expired_record_ids),
        }

    # ------------------------------------------------------------------
    # 4. 将 PG 待同步的家长汇总与打卡明细增量推送至飞书多维表格
    # ------------------------------------------------------------------
    def push_dirty_records_to_feishu(
        self, *, batch_limit: int = 200, reference_date: date | None = None
    ) -> dict[str, int]:
        """
        先同步《家长积分汇总表》确保拿到每位家长的 feishu_summary_record_id，
        再同步《分群家长积分榜》与《积分明细表》并自动建立双向关联与上传附件。
        """
        parents_synced = self._push_dirty_parents(limit=batch_limit)
        room_parents_synced = self._push_dirty_parent_rooms(limit=batch_limit)
        checkins_synced = self._push_dirty_checkins(
            limit=batch_limit, attachment_cutoff=self._attachment_cutoff(reference_date)
        )
        return {
            "parents_synced": parents_synced,
            "room_parents_synced": room_parents_synced,
            "checkins_synced": checkins_synced,
        }

    def _push_dirty_parents(self, *, limit: int) -> int:
        if not self.summary_table_id:
            return 0
        dirty = self.repo.list_parents_needing_feishu_sync(limit=limit)
        count = 0
        now_dt = datetime.now(timezone.utc)

        to_create: list[tuple[ParentProfile, dict[str, Any]]] = []
        to_update: list[tuple[ParentProfile, dict[str, Any]]] = []
        for p in dirty:
            fields = self._build_parent_feishu_fields(p)
            if p.feishu_summary_record_id:
                to_update.append((p, fields))
            else:
                to_create.append((p, fields))

        if to_update:
            if hasattr(self.bitable, "batch_update_records"):
                for i in range(0, len(to_update), 100):
                    chunk = to_update[i : i + 100]
                    self.bitable.batch_update_records(
                        self.base_token,
                        self.summary_table_id,
                        [
                            {"record_id": p.feishu_summary_record_id, "fields": f}
                            for p, f in chunk
                        ],
                    )
                    for p, _ in chunk:
                        if p.feishu_summary_record_id:
                            self.repo.mark_parent_feishu_synced(
                                p.parent_id, p.feishu_summary_record_id, now_dt
                            )
                            count += 1
            else:
                for p, fields in to_update:
                    assert p.feishu_summary_record_id is not None
                    self.bitable.update_record(
                        self.base_token,
                        self.summary_table_id,
                        p.feishu_summary_record_id,
                        fields,
                    )
                    self.repo.mark_parent_feishu_synced(
                        p.parent_id, p.feishu_summary_record_id, now_dt
                    )
                    count += 1

        if to_create and hasattr(self.bitable, "batch_create_records"):
            for i in range(0, len(to_create), 100):
                chunk = to_create[i : i + 100]
                resp = self.bitable.batch_create_records(
                    self.base_token,
                    self.summary_table_id,
                    [{"fields": f} for _, f in chunk],
                )
                created_recs = ((resp.get("data") or {}).get("records")) or []
                for (p, _), item in zip(chunk, created_recs):
                    rid = str((item or {}).get("record_id") or "")
                    if rid:
                        self.repo.mark_parent_feishu_synced(p.parent_id, rid, now_dt)
                        count += 1
        else:
            for p, fields in to_create:
                resp = self.bitable.create_record(
                    self.base_token, self.summary_table_id, fields
                )
                rid = str(((resp.get("data") or {}).get("record") or {}).get("record_id") or "")
                if rid:
                    self.repo.mark_parent_feishu_synced(p.parent_id, rid, now_dt)
                    count += 1
        return count

    def _push_dirty_checkins(self, *, limit: int, attachment_cutoff: date | None) -> int:
        if not self.detail_table_id:
            return 0
        dirty = self.repo.list_checkins_needing_feishu_sync(limit=limit)
        count = 0
        now_dt = datetime.now(timezone.utc)
        to_create: list[tuple[CheckinRecord, dict[str, Any]]] = []
        to_update: list[tuple[CheckinRecord, dict[str, Any]]] = []

        for rec in dirty:
            if rec.id is None:
                continue
            parent = self.repo.get_parent(rec.parent_id)
            if (
                parent is not None
                and not parent.feishu_summary_record_id
                and self.summary_table_id
            ):
                resp_p = self.bitable.create_record(
                    self.base_token,
                    self.summary_table_id,
                    self._build_parent_feishu_fields(parent),
                )
                prid = str(
                    ((resp_p.get("data") or {}).get("record") or {}).get("record_id") or ""
                )
                if prid:
                    self.repo.mark_parent_feishu_synced(parent.parent_id, prid, now_dt)
                    parent.feishu_summary_record_id = prid

            # 按评论约定：仅对直播分享、直播心得（及待核验图片）上传图片附件，说题视频和每日一识不传附件以保证多维表格流畅
            attachments_expired = attachment_cutoff is not None and rec.biz_date < attachment_cutoff
            need_feishu_attachment = not attachments_expired and rec.action_type in (
                ActionType.LIVE_SHARE,
                ActionType.LIVE_REVIEW,
                ActionType.UNKNOWN,
            )
            media_changed = False
            if need_feishu_attachment:
                for m in rec.media_attachments:
                    if m.media_type != "image":
                        continue
                    if not m.feishu_file_token and self.archiver is not None:
                        raw_bytes = self.archiver.read_archived_bytes(m)
                        if raw_bytes:
                            fname = m.file_name or f"{m.media_type}_{rec.primary_msgid[:10]}.{m.ext or 'jpg'}"
                            m.feishu_file_token = self.bitable.upload_bitable_media(
                                self.base_token, fname, raw_bytes
                            )
                            media_changed = True
            if media_changed:
                self.repo.save_checkin(rec)

            is_new = not bool(rec.feishu_detail_record_id)
            fields = self._build_checkin_feishu_fields(
                rec,
                parent_feishu_record_id=(
                    parent.feishu_summary_record_id if parent else None
                ),
                include_human_init_defaults=is_new,
                attachments_expired=attachments_expired,
            )

            if not is_new and rec.feishu_detail_record_id:
                to_update.append((rec, fields))
            else:
                to_create.append((rec, fields))

        if to_update:
            if hasattr(self.bitable, "batch_update_records"):
                for i in range(0, len(to_update), 100):
                    chunk = to_update[i : i + 100]
                    self.bitable.batch_update_records(
                        self.base_token,
                        self.detail_table_id,
                        [
                            {
                                "record_id": rec.feishu_detail_record_id,
                                "fields": f,
                            }
                            for rec, f in chunk
                        ],
                    )
                    for rec, _ in chunk:
                        if rec.id is not None and rec.feishu_detail_record_id:
                            self.repo.mark_checkin_feishu_synced(
                                rec.id, rec.feishu_detail_record_id, now_dt
                            )
                            count += 1
            else:
                for rec, fields in to_update:
                    assert rec.id is not None and rec.feishu_detail_record_id is not None
                    self.bitable.update_record(
                        self.base_token,
                        self.detail_table_id,
                        rec.feishu_detail_record_id,
                        fields,
                    )
                    self.repo.mark_checkin_feishu_synced(
                        rec.id, rec.feishu_detail_record_id, now_dt
                    )
                    count += 1

        if to_create and hasattr(self.bitable, "batch_create_records"):
            for i in range(0, len(to_create), 100):
                chunk = to_create[i : i + 100]
                resp = self.bitable.batch_create_records(
                    self.base_token,
                    self.detail_table_id,
                    [{"fields": f} for _, f in chunk],
                )
                created_recs = ((resp.get("data") or {}).get("records")) or []
                for (rec, _), item in zip(chunk, created_recs):
                    drid = str((item or {}).get("record_id") or "")
                    if drid and rec.id is not None:
                        self.repo.mark_checkin_feishu_synced(rec.id, drid, now_dt)
                        count += 1
        else:
            for rec, fields in to_create:
                resp = self.bitable.create_record(
                    self.base_token, self.detail_table_id, fields
                )
                drid = str(
                    ((resp.get("data") or {}).get("record") or {}).get("record_id") or ""
                )
                if drid and rec.id is not None:
                    self.repo.mark_checkin_feishu_synced(rec.id, drid, now_dt)
                    count += 1

        return count

    @staticmethod
    def _build_parent_feishu_fields(p: ParentProfile) -> dict[str, Any]:
        base_name = p.wx_nickname or p.parent_id
        tag_parts = [x for x in (p.grade, p.student_name) if x]
        display_title = f"{base_name}（{'·'.join(tag_parts)}）" if tag_parts else base_name

        fields: dict[str, Any] = {
            "家长显示名": display_title,
            "家长唯一ID": p.parent_id,
            "微信昵称": p.wx_nickname,
            "曾用昵称": "、".join(p.nickname_history),
            "学生姓名": p.student_name,
            "年级": p.grade,
            "所在群名": "\n".join(p.joined_room_names),
            "说题打卡次数": p.shuoti_count,
            "说题打卡积分": p.shuoti_points,
            "每日一识次数": p.meiriyishi_count,
            "每日一识积分": p.meiriyishi_points,
            "直播分享次数": p.live_share_count,
            "直播分享积分": p.live_share_points,
            "直播心得次数": p.live_review_count,
            "直播心得积分": p.live_review_points,
            "当日积分": p.today_points,
            "本周积分": p.week_points,
            "累计总积分": p.total_points,
            "有效积分来源明细": p.points_source_summary,
        }
        last_ms = _dt_to_ms(p.last_checkin_at)
        if last_ms is not None:
            fields["最近打卡时间"] = last_ms
        return fields

    def _push_dirty_parent_rooms(self, *, limit: int) -> int:
        """同步《分群家长积分榜》：仅展示本群累计积分 > 0 的活跃家长；若撤回/驳回后归零则自动移除。"""
        if not self.room_summary_table_id:
            return 0
        dirty = self.repo.list_parent_rooms_needing_feishu_sync(limit=limit)
        if not dirty:
            return 0

        count = 0
        now_dt = datetime.now(timezone.utc)
        to_create: list[tuple[ParentRoomSummary, dict[str, Any]]] = []
        to_update: list[tuple[ParentRoomSummary, dict[str, Any]]] = []
        to_delete: list[ParentRoomSummary] = []

        for s in dirty:
            if s.total_points <= 0:
                if s.feishu_room_summary_record_id:
                    to_delete.append(s)
                else:
                    self.repo.mark_parent_room_feishu_synced(
                        s.parent_id, s.room_id, None, now_dt
                    )
                continue
            fields = self._build_parent_room_feishu_fields(s)
            if s.feishu_room_summary_record_id:
                to_update.append((s, fields))
            else:
                to_create.append((s, fields))

        if to_delete:
            if hasattr(self.bitable, "batch_delete_records"):
                for i in range(0, len(to_delete), 100):
                    chunk = to_delete[i : i + 100]
                    rids = [
                        s.feishu_room_summary_record_id
                        for s in chunk
                        if s.feishu_room_summary_record_id
                    ]
                    if rids:
                        self.bitable.batch_delete_records(
                            self.base_token, self.room_summary_table_id, rids
                        )
                    for s in chunk:
                        self.repo.mark_parent_room_feishu_synced(
                            s.parent_id, s.room_id, None, now_dt
                        )
                        count += 1
            else:
                for s in to_delete:
                    assert s.feishu_room_summary_record_id is not None
                    self.bitable.update_record(
                        self.base_token,
                        self.room_summary_table_id,
                        s.feishu_room_summary_record_id,
                        self._build_parent_room_feishu_fields(s),
                    )
                    self.repo.mark_parent_room_feishu_synced(
                        s.parent_id,
                        s.room_id,
                        s.feishu_room_summary_record_id,
                        now_dt,
                    )
                    count += 1

        if to_update:
            if hasattr(self.bitable, "batch_update_records"):
                for i in range(0, len(to_update), 100):
                    chunk = to_update[i : i + 100]
                    self.bitable.batch_update_records(
                        self.base_token,
                        self.room_summary_table_id,
                        [
                            {
                                "record_id": s.feishu_room_summary_record_id,
                                "fields": f,
                            }
                            for s, f in chunk
                        ],
                    )
                    for s, _ in chunk:
                        if s.feishu_room_summary_record_id:
                            self.repo.mark_parent_room_feishu_synced(
                                s.parent_id,
                                s.room_id,
                                s.feishu_room_summary_record_id,
                                now_dt,
                            )
                            count += 1
            else:
                for s, fields in to_update:
                    assert s.feishu_room_summary_record_id is not None
                    self.bitable.update_record(
                        self.base_token,
                        self.room_summary_table_id,
                        s.feishu_room_summary_record_id,
                        fields,
                    )
                    self.repo.mark_parent_room_feishu_synced(
                        s.parent_id,
                        s.room_id,
                        s.feishu_room_summary_record_id,
                        now_dt,
                    )
                    count += 1

        if to_create:
            if hasattr(self.bitable, "batch_create_records"):
                for i in range(0, len(to_create), 100):
                    chunk = to_create[i : i + 100]
                    resp = self.bitable.batch_create_records(
                        self.base_token,
                        self.room_summary_table_id,
                        [{"fields": f} for _, f in chunk],
                    )
                    created_recs = ((resp.get("data") or {}).get("records")) or []
                    for (s, _), item in zip(chunk, created_recs):
                        rid = str((item or {}).get("record_id") or "")
                        if rid:
                            self.repo.mark_parent_room_feishu_synced(
                                s.parent_id, s.room_id, rid, now_dt
                            )
                            count += 1
            else:
                for s, fields in to_create:
                    resp = self.bitable.create_record(
                        self.base_token, self.room_summary_table_id, fields
                    )
                    rid = str(
                        ((resp.get("data") or {}).get("record") or {}).get("record_id")
                        or ""
                    )
                    if rid:
                        self.repo.mark_parent_room_feishu_synced(
                            s.parent_id, s.room_id, rid, now_dt
                        )
                        count += 1

        return count

    @staticmethod
    def _build_parent_room_feishu_fields(s: ParentRoomSummary) -> dict[str, Any]:
        base_name = s.display_nickname or s.wx_nickname or s.parent_id
        tag_parts = [x for x in (s.grade, s.student_name) if x]
        display_title = f"{base_name}（{'·'.join(tag_parts)}）" if tag_parts else base_name
        room_label = (s.room_name or s.room_id).strip()

        fields: dict[str, Any] = {
            "家长显示名": display_title,
            "群名称": room_label,
            "群内昵称": s.display_nickname,
            "微信昵称": s.wx_nickname,
            "学生姓名": s.student_name,
            "年级": s.grade,
            "本群累计积分": s.total_points,
            "本群本周积分": s.week_points,
            "本群当日积分": s.today_points,
            "本群说题次数": s.shuoti_count,
            "本群说题积分": s.shuoti_points,
            "本群每日一识次数": s.meiriyishi_count,
            "本群每日一识积分": s.meiriyishi_points,
            "本群直播分享次数": s.live_share_count,
            "本群直播分享积分": s.live_share_points,
            "本群直播心得次数": s.live_review_count,
            "本群直播心得积分": s.live_review_points,
            "本群积分明细": s.points_source_summary,
            "家长唯一ID": s.parent_id,
            "群ID": s.room_id,
        }
        last_ms = _dt_to_ms(s.last_checkin_at)
        if last_ms is not None:
            fields["最近打卡时间"] = last_ms
        return fields

    @staticmethod
    def _build_checkin_feishu_fields(
        rec: CheckinRecord,
        *,
        parent_feishu_record_id: str | None,
        include_human_init_defaults: bool,
        attachments_expired: bool = False,
    ) -> dict[str, Any]:
        """
        构造写入飞书《积分明细表》的字段字典。
        关键防覆盖保护：仅在首次新建记录 (include_human_init_defaults=True) 时初始化
        `人工复核结论 = 未介入`；后续任何机器更新均绝不携带运营操作列！
        """
        all_msgids = [rec.primary_msgid, *rec.related_msgids]
        archive_paths = [m.archive_path for m in rec.media_attachments if m.archive_path]
        attachments = [
            {"file_token": m.feishu_file_token}
            for m in rec.media_attachments
            if m.media_type == "image" and m.feishu_file_token
        ]

        fields: dict[str, Any] = {
            "明细摘要": rec.summary_title,
            "家长唯一ID": rec.parent_id,
            "打卡当时昵称": rec.display_nickname,
            "学生姓名": rec.student_name_snapshot,
            "年级": rec.grade_snapshot,
            "群名称": rec.room_name,
            "群ID": rec.room_id,
            "归属日期": _date_to_ms(rec.biz_date),
            "发送时间": _dt_to_ms(rec.msg_time),
            "积分动作": ActionType.label(rec.action_type),
            "所属活动": rec.activity_title or ActionType.label(rec.action_type),
            "原始消息": rec.raw_text,
            "原始消息ID": ",".join(all_msgids),
            "附件归档路径": "\n".join(archive_paths),
            "命中模板": rec.matched_template_text,
            "匹配文字": rec.matched_substring,
            "匹配字数": rec.matched_char_count,
            "机器初判状态": CheckinStatus.label(rec.auto_status),
            "机器初判原因": rec.auto_reason,
            "最终有效状态": CheckinStatus.label(rec.effective_status),
            "本次生效积分": rec.effective_points,
            "去重键": rec.dedup_key or "",
            "人工复核记录": rec.audit_history_text,
        }
        if parent_feishu_record_id:
            fields["所属家长"] = [parent_feishu_record_id]
        if attachments_expired:
            if not include_human_init_defaults:
                fields["截图／附件"] = None
        elif rec.action_type in (ActionType.LIVE_SHARE, ActionType.LIVE_REVIEW, ActionType.UNKNOWN):
            if attachments:
                fields["截图／附件"] = attachments
            elif not include_human_init_defaults:
                fields["截图／附件"] = None
        if include_human_init_defaults:
            fields["人工复核结论"] = ManualStatus.label(rec.manual_status)

        return fields
