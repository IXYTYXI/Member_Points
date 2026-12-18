#!/usr/bin/env python3
"""将飞书表中「发送人」仍为企微 external_userid 的行，用 API/映射表回填为可读昵称。"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from dotenv import load_dotenv

load_dotenv(ROOT / ".env")

from wecom_msgaudit.access_token import AccessTokenProvider
from wecom_msgaudit.config import FeishuBitableConfig, FeishuConfig, WecomMsgauditConfig
from wecom_msgaudit.feishu_bitable_client import FeishuBitableClient
from wecom_msgaudit.feishu_token import FeishuTenantTokenProvider
from wecom_msgaudit.http_client import MsgauditHttpClient
from wecom_msgaudit.video_feishu_sync import (
    VideoSyncFieldNames,
    _load_sender_name_map,
    _resolve_sender_display,
)

ID_RE = re.compile(r"^wm[a-zA-Z0-9_-]{10,}$")


def _text_val(raw: object) -> str:
    if raw is None:
        return ""
    if isinstance(raw, str):
        return raw.strip()
    if isinstance(raw, list) and raw and isinstance(raw[0], dict):
        return str(raw[0].get("text") or "").strip()
    return str(raw).strip()


def _looks_like_sender_id(s: str) -> bool:
    s = (s or "").strip()
    if not s:
        return False
    if ID_RE.match(s):
        return True
    return s.startswith("wmcJImbg") and len(s) > 20


def main() -> int:
    parser = argparse.ArgumentParser(description="回填飞书多维表格「发送人」列（ID → 昵称）")
    parser.add_argument("--dry-run", action="store_true", help="只打印将更新的行，不写飞书")
    args = parser.parse_args()

    fcfg = FeishuConfig.from_env()
    bcfg = FeishuBitableConfig.from_env()
    wcfg = WecomMsgauditConfig.from_env()
    fields = VideoSyncFieldNames.from_env()
    sender_col = fields.sender or "发送人"
    sender_id_col = fields.sender_id or "发送者id"
    room_id_col = fields.room_id or "群聊id"

    manual_map = _load_sender_name_map(os.environ.get("WECOM_SENDER_NAME_MAP_FILE", "").strip())
    app_secret = os.environ.get("WECOM_APP_SECRET", "").strip()
    audit = AccessTokenProvider(wcfg.corp_id, wcfg.msgaudit_secret)
    customer = AccessTokenProvider(wcfg.corp_id, app_secret) if app_secret else None
    http = MsgauditHttpClient(audit, customer_token_provider=customer)

    bitable = FeishuBitableClient(FeishuTenantTokenProvider(fcfg.app_id, fcfg.app_secret))
    sender_cache: dict[str, str] = {}
    group_member_maps: dict[str, dict] = {}

    to_fix: list[dict[str, str]] = []
    page_token = None
    while True:
        resp = bitable.list_records(bcfg.app_token, bcfg.table_id, page_size=500, page_token=page_token)
        data = resp.get("data") or {}
        for item in data.get("items") or []:
            f = item.get("fields") or {}
            sender = _text_val(f.get(sender_col))
            sid = _text_val(f.get(sender_id_col)) or sender
            if not sid or not _looks_like_sender_id(sender):
                continue
            to_fix.append(
                {
                    "record_id": str(item.get("record_id") or ""),
                    "sender_id": sid,
                    "room_id": _text_val(f.get(room_id_col)),
                    "old_sender": sender,
                }
            )
        if not data.get("has_more"):
            break
        page_token = data.get("page_token")

    updated = skipped = failed = 0
    for row in to_fix:
        rid = row["room_id"]
        uid = row["sender_id"]
        if rid and rid not in group_member_maps and http is not None:
            group_member_maps[rid] = http.get_external_group_member_profiles(rid)

        dec = {"from": uid, "roomid": rid}
        name = _resolve_sender_display(
            dec,
            http,
            sender_cache,
            manual_map,
            fetch_via_api=True,
            room_id=rid,
            group_member_maps=group_member_maps,
        )
        if not name or _looks_like_sender_id(name) or name == row["old_sender"]:
            skipped += 1
            print(json.dumps({"skip": True, **row, "resolved": name or None}, ensure_ascii=False))
            continue

        payload = {sender_col: name}
        print(json.dumps({"update": True, **row, "new_sender": name}, ensure_ascii=False))
        if args.dry_run:
            updated += 1
            continue
        try:
            bitable.update_record(bcfg.app_token, bcfg.table_id, row["record_id"], payload)
            updated += 1
        except Exception as e:
            failed += 1
            print(json.dumps({"error": str(e), **row}, ensure_ascii=False), file=sys.stderr)

    print(
        json.dumps(
            {
                "backfill_sender_names": {
                    "candidates": len(to_fix),
                    "updated": updated,
                    "skipped": skipped,
                    "failed": failed,
                    "dry_run": bool(args.dry_run),
                }
            },
            ensure_ascii=False,
        )
    )
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
