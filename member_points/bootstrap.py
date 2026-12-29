"""
初始化种子配置与周老师群清单导入工具。
"""

from __future__ import annotations

from pathlib import Path

from member_points.matcher import infer_room_config_from_name
from member_points.models import (
    ActionType,
    ActivityTemplate,
    DedupScope,
    RoomType,
)
from member_points.repository import PointsRepository


def seed_default_templates_if_empty(repo: PointsRepository) -> int:
    """当模板表为空时，按需求文档第 2/3 节写入 4 条默认打卡模板种子。"""
    if repo.list_active_templates():
        return 0

    defaults = [
        ActivityTemplate(
            id=None,
            action_type=ActionType.SHUOTI,
            title="默认-说题打卡模板",
            template_text="日积跬步，以至千里，养成输出习惯，才能内化知识。x年级xx同学，说题打卡第x天",
            points_value=10,
            min_match_chars=5,
            dedup_scope=DedupScope.PER_VIDEO,
            applicable_room_types=[RoomType.SHUOTI, RoomType.GENERAL],
            require_media=True,
            is_active=True,
        ),
        ActivityTemplate(
            id=None,
            action_type=ActionType.MEIRIYISHI,
            title="默认-每日一识模板",
            template_text="每日小知识问答第x天已完成；第1题：答案｜第2题：答案",
            points_value=5,
            min_match_chars=5,
            dedup_scope=DedupScope.DAILY,
            applicable_room_types=[RoomType.MEIRIYISHI, RoomType.GENERAL],
            require_media=False,
            is_active=True,
        ),
        ActivityTemplate(
            id=None,
            action_type=ActionType.LIVE_SHARE,
            title="默认-直播分享模板",
            template_text="xx同学已分享，并按要求保留分享记录、在群内发送截图",
            points_value=10,
            min_match_chars=5,
            dedup_scope=DedupScope.LIVE_SESSION,
            applicable_room_types=[RoomType.SHUOTI, RoomType.MEIRIYISHI, RoomType.GENERAL],
            require_media=True,
            is_active=True,
        ),
        ActivityTemplate(
            id=None,
            action_type=ActionType.LIVE_REVIEW,
            title="默认-直播心得/笔记/好评识别",
            template_text="",
            keywords=["直播心得", "直播笔记", "听课笔记", "听课心得", "直播收获", "直播好评"],
            points_value=15,
            min_match_chars=5,
            dedup_scope=DedupScope.LIVE_SESSION,
            applicable_room_types=[RoomType.SHUOTI, RoomType.MEIRIYISHI, RoomType.GENERAL],
            require_media=True,
            is_active=True,
        ),
    ]
    for tpl in defaults:
        repo.upsert_template(tpl)
    return len(defaults)


def parse_rooms_tsv(tsv_path: Path) -> list[tuple[str, str]]:
    """解析群清单 TSV 文件，返回 [(room_id, room_name), ...]（支持 # 注释行）。"""
    if not tsv_path.is_file():
        raise FileNotFoundError(f"群清单文件不存在: {tsv_path}")

    seen: dict[str, str] = {}
    for raw_line in tsv_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        parts = raw_line.split("\t") if "\t" in raw_line else line.split(",")
        rid = parts[0].strip()
        if not rid or rid in ("chat_id", "roomid", "room_id"):
            continue
        rname = parts[1].strip() if len(parts) > 1 else ""
        seen[rid] = rname
    return list(seen.items())


def import_rooms_from_tsv(repo: PointsRepository, tsv_path: Path) -> int:
    """
    从 config/member_points_rooms.tsv 导入群配置并自动分类群类型（增量启用）。
    """
    entries = parse_rooms_tsv(tsv_path)
    for rid, rname in entries:
        room_cfg = infer_room_config_from_name(rid, rname)
        repo.upsert_room(room_cfg)
    return len(entries)


def sync_rooms_from_tsv(repo: PointsRepository, tsv_path: Path) -> dict[str, int]:
    """
    以项目独立群文件（如 config/member_points_rooms.tsv）为准同步监控群白名单：
    - 文件中存在的群自动启用（新增或更新群名/群类型）；
    - 已在数据库中启用但从文件中移除（或被 # 注释）的群自动置为 is_active=False（保留历史打卡数据）；
    - 若文件为空（0 个有效群），跳过停用动作以防误清空。
    """
    entries = parse_rooms_tsv(tsv_path)
    if not entries:
        return {"active_rooms": 0, "upserted": 0, "deactivated": 0}

    current_active = repo.get_active_rooms()
    desired_ids: set[str] = set()
    upserted = 0

    for rid, rname in entries:
        desired_ids.add(rid)
        inferred = infer_room_config_from_name(rid, rname)
        existing = current_active.get(rid)
        if existing is not None and not rname and existing.room_name:
            inferred = infer_room_config_from_name(rid, existing.room_name)
        if (
            existing is None
            or existing.room_name != inferred.room_name
            or existing.room_type != inferred.room_type
            or existing.grade_hint != inferred.grade_hint
            or not existing.is_active
        ):
            repo.upsert_room(inferred)
            upserted += 1

    deactivated = 0
    for rid, old_cfg in current_active.items():
        if rid not in desired_ids:
            old_cfg.is_active = False
            repo.upsert_room(old_cfg)
            deactivated += 1

    return {
        "active_rooms": len(desired_ids),
        "upserted": upserted,
        "deactivated": deactivated,
    }
