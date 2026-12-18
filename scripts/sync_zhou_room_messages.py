#!/usr/bin/env python3
"""把周老师所在群的消息写入指定飞书多维表格。不推进视频同步游标。"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from dotenv import load_dotenv

load_dotenv(ROOT / ".env")

from wecom_msgaudit.access_token import AccessTokenProvider
from wecom_msgaudit.config import FeishuConfig, WecomMsgauditConfig
from wecom_msgaudit.feishu_bitable_client import FeishuBitableClient
from wecom_msgaudit.feishu_token import FeishuTenantTokenProvider
from wecom_msgaudit.finance_sdk import WeWorkFinanceSDK
from wecom_msgaudit.http_client import MsgauditHttpClient
from wecom_msgaudit.keyword_watch import GroupSenderResolver, load_room_allowlist
from wecom_msgaudit.room_message_sync import (
    APP_TOKEN,
    TABLE_ID,
    catch_up_from_sdk,
    load_jsonl,
    read_last_seq,
    state_path_default,
    sync_saved_messages,
    write_run_state,
)


def main() -> int:
    parser = argparse.ArgumentParser(description="同步周老师所在群消息到飞书多维表格")
    parser.add_argument("--jsonl", type=str, default="", help="先写入这份已归档的 jsonl，再从其中最大 seq 继续")
    parser.add_argument("--sync-start-seq", type=int, default=None, help="覆盖状态文件中的起始 seq")
    parser.add_argument("--max-batches", type=int, default=80, help="本次最多向后扫描的批次数")
    parser.add_argument("--no-save-state", action="store_true")
    args = parser.parse_args()

    rooms = load_room_allowlist(ROOT / "docs" / "zhoulaoshi_在群清单.tsv")
    if not rooms:
        print("群白名单为空", file=sys.stderr)
        return 2

    fcfg = FeishuConfig.from_env()
    wcfg = WecomMsgauditConfig.from_env()
    bitable = FeishuBitableClient(FeishuTenantTokenProvider(fcfg.app_id, fcfg.app_secret))
    removed = 0

    app_secret = os.environ.get("WECOM_APP_SECRET", "").strip()
    http = MsgauditHttpClient(
        AccessTokenProvider(wcfg.corp_id, wcfg.msgaudit_secret),
        customer_token_provider=AccessTokenProvider(wcfg.corp_id, app_secret) if app_secret else None,
    )
    resolver = GroupSenderResolver(http)
    state_path = state_path_default(ROOT)
    seen: set[str] = set()
    written = 0
    last_seq = read_last_seq(state_path)

    if args.jsonl:
        rows = load_jsonl(Path(args.jsonl))
        n, jsonl_seq = sync_saved_messages(bitable, rows, resolver, seen_msgids=seen)
        written += n
        last_seq = max(last_seq, jsonl_seq)

    start_seq = args.sync_start_seq if args.sync_start_seq is not None else last_seq
    with WeWorkFinanceSDK(wcfg.corp_id, wcfg.msgaudit_secret) as sdk:
        caught = catch_up_from_sdk(
            sdk,
            bitable,
            rooms,
            resolver,
            start_seq=start_seq,
            max_batches=max(1, args.max_batches),
            seen_msgids=seen,
        )
    written += int(caught["written"])
    last_seq = max(last_seq, int(caught["last_seq"]))
    if not args.no_save_state:
        write_run_state(state_path, last_seq=last_seq, written=written)
    print(
        json.dumps(
            {
                "blank_rows_removed": removed,
                "written": written,
                "last_seq": last_seq,
                "catch_up": caught,
                "table": f"https://guanghe.feishu.cn/base/{APP_TOKEN}?table={TABLE_ID}",
            },
            ensure_ascii=False,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
