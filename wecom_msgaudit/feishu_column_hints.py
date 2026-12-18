"""
根据飞书多维表格「字段列表」API 返回项，推断 sync-videos-feishu 所需的 FEISHU_COL_* 环境变量。

推断规则为启发式：若存在多个附件列或列名与默认不一致，需人工核对 .env。
"""

from __future__ import annotations

import json
import sys
from typing import Any


def _field_type_num(it: dict[str, Any]) -> int | None:
    t = it.get("type")
    if t is None:
        return None
    try:
        return int(t)
    except (TypeError, ValueError):
        return None


def _is_attachment_field(it: dict[str, Any]) -> bool:
    ut = (it.get("ui_type") or it.get("uiType") or "").strip().lower()
    if ut == "attachment":
        return True
    tn = _field_type_num(it)
    return tn == 17


def _field_name(it: dict[str, Any]) -> str:
    return str(it.get("field_name") or it.get("field_name_zh") or "").strip()


def suggest_video_sync_env_from_bitable_items(items: list[dict[str, Any]]) -> tuple[dict[str, str], list[str]]:
    """
    返回 (建议的 FEISHU_COL_* 键值，警告列表)。
    仅包含能可靠推断的键；未推断出的键需用户对照字段表手动填写。
    """
    warnings: list[str] = []
    suggested: dict[str, str] = {}

    attachments = [_field_name(it) for it in items if _is_attachment_field(it) and _field_name(it)]
    if len(attachments) == 1:
        suggested["FEISHU_COL_VIDEO"] = attachments[0]
    elif len(attachments) > 1:
        warnings.append(
            "多个「附件」类型列，无法自动确定视频列，请手动设置 FEISHU_COL_VIDEO。"
            f" 候选: {attachments}"
        )

    for it in items:
        if _is_attachment_field(it):
            continue
        name = _field_name(it)
        if not name:
            continue
        # 文本列启发式（顺序敏感：先更具体的匹配）
        if "发送时间" in name:
            if "FEISHU_COL_MSG_TIME" not in suggested:
                suggested["FEISHU_COL_MSG_TIME"] = name
        elif name == "时间" or (name.endswith("时间") and len(name) <= 8):
            if "FEISHU_COL_MSG_TIME" not in suggested:
                suggested["FEISHU_COL_MSG_TIME"] = name
        if "发送人" in name:
            if "FEISHU_COL_SENDER" not in suggested:
                suggested["FEISHU_COL_SENDER"] = name
        if "发送者id" in name or "发送人id" in name or name in ("userid", "UserId", "成员ID"):
            if "FEISHU_COL_SENDER_ID" not in suggested:
                suggested["FEISHU_COL_SENDER_ID"] = name
        nlow = name.lower()
        if "记录id" in name or "消息id" in nlow or nlow == "msgid":
            if "FEISHU_COL_MSGID" not in suggested:
                suggested["FEISHU_COL_MSGID"] = name
        if "群聊id" in name or name.endswith("群ID"):
            if "FEISHU_COL_ROOM_ID" not in suggested:
                suggested["FEISHU_COL_ROOM_ID"] = name
        if "群聊名称" in name or name in ("群名称",) or name.endswith("群名称"):
            if "FEISHU_COL_ROOM_NAME" not in suggested:
                suggested["FEISHU_COL_ROOM_NAME"] = name
        if name == "备注" or name.endswith("备注"):
            if "FEISHU_COL_NOTE" not in suggested:
                suggested["FEISHU_COL_NOTE"] = name

    required_keys = (
        "FEISHU_COL_MSG_TIME",
        "FEISHU_COL_SENDER",
        "FEISHU_COL_MSGID",
        "FEISHU_COL_VIDEO",
        "FEISHU_COL_ROOM_ID",
        "FEISHU_COL_ROOM_NAME",
    )
    missing = [k for k in required_keys if k not in suggested]
    if missing:
        warnings.append(
            "下列键未能自动匹配列名，请打开飞书表头对照后手写进 .env： " + ", ".join(missing)
        )

    return suggested, warnings


def summarize_fields_for_print(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """终端展示的精简字段列表。"""
    rows: list[dict[str, Any]] = []
    for it in items:
        rows.append(
            {
                "field_name": _field_name(it),
                "type": it.get("type"),
                "ui_type": it.get("ui_type") or it.get("uiType"),
                "is_attachment": _is_attachment_field(it),
            }
        )
    return rows


def print_video_sync_env_hints(bitable_items: list[dict[str, Any]]) -> None:
    summary = summarize_fields_for_print(bitable_items)
    suggested, warnings = suggest_video_sync_env_from_bitable_items(bitable_items)
    print(
        json.dumps(
            {
                "fields_overview": summary,
                "suggested_env": suggested,
                "warnings": warnings,
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    print("", file=sys.stderr)
    print("# 将下列行追加或合并到 .env（列名须与飞书「字段名称」完全一致）", file=sys.stderr)
    for k in (
        "FEISHU_COL_MSG_TIME",
        "FEISHU_COL_SENDER",
        "FEISHU_COL_SENDER_ID",
        "FEISHU_COL_MSGID",
        "FEISHU_COL_VIDEO",
        "FEISHU_COL_ROOM_ID",
        "FEISHU_COL_ROOM_NAME",
        "FEISHU_COL_NOTE",
    ):
        if k in suggested:
            v = suggested[k].replace("\\", "\\\\").replace("\n", " ")
            print(f"{k}={v}", file=sys.stderr)
