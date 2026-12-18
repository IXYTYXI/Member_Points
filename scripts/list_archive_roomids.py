#!/usr/bin/env python3
"""
扫描企业微信会话存档，列出近期出现过的群聊 roomid，并尝试解析群名称。

用于核对 room_name_map.tsv 是否遗漏群：输出「已配置 / 未配置」及建议追加行。

用法（项目根目录）:
  .venv/bin/python scripts/list_archive_roomids.py --resolve-names
  .venv/bin/python scripts/list_archive_roomids.py --days 7 --max-batches 80

结果写入 logs/discovered_roomids.tsv
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from dotenv import load_dotenv

load_dotenv(ROOT / ".env")

from wecom_msgaudit.access_token import AccessTokenProvider
from wecom_msgaudit.config import WecomMsgauditConfig
from wecom_msgaudit.finance_sdk import WeWorkFinanceSDK
from wecom_msgaudit.http_client import MsgauditHttpClient
from wecom_msgaudit.video_feishu_sync import (
    TZ_SH,
    _load_room_name_map,
    _msgtime_to_ms,
    _room_info,
)


@dataclass
class RoomStats:
    msg_count: int = 0
    video_count: int = 0
    names_from_decrypt: Counter[str] = field(default_factory=Counter)


def _load_state_seq() -> int:
    p = Path(os.environ.get("WECOM_VIDEO_SYNC_STATE", "").strip() or ROOT / ".wecom_video_sync_state.json")
    if p.is_file():
        data = json.loads(p.read_text(encoding="utf-8"))
        return int(data.get("last_seq", 0))
    return 0


def _parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="扫描存档，列出群 roomid 及是否已在映射表")
    p.add_argument("--start-seq", type=int, default=None, help="起始 seq")
    p.add_argument("--lookback-seq", type=int, default=80_000, help="从 last_seq 回退跨度")
    p.add_argument("--max-batches", type=int, default=50, help="最多批次数")
    p.add_argument("--days", type=int, default=14, help="只统计最近 N 天（0=不过滤）")
    p.add_argument("--resolve-names", action="store_true", help="调 API 解析群名")
    p.add_argument("--map-file", type=str, default="", help="映射表路径")
    return p.parse_args()


def main() -> int:
    args = _parse_args()
    map_path = args.map_file.strip() or os.environ.get(
        "WECOM_ROOM_NAME_MAP_FILE", str(ROOT / "config" / "room_name_map.tsv")
    )
    known = _load_room_name_map(map_path)

    last_seq = _load_state_seq()
    start_seq = args.start_seq if args.start_seq is not None else max(0, last_seq - args.lookback_seq)

    now_ms = int(datetime.now(TZ_SH).timestamp() * 1000)
    min_ms = 0
    if args.days > 0:
        min_ms = now_ms - args.days * 24 * 3600 * 1000

    rooms: dict[str, RoomStats] = {}
    cfg = WecomMsgauditConfig.from_env()
    batches = 0
    rows_scanned = 0

    print(
        json.dumps(
            {
                "last_seq_in_state": last_seq,
                "scan_start_seq": start_seq,
                "max_batches": args.max_batches,
                "days_filter": args.days if args.days > 0 else None,
                "known_map_entries": len(known),
            },
            ensure_ascii=False,
        ),
        file=sys.stderr,
    )

    with WeWorkFinanceSDK(cfg.corp_id, cfg.msgaudit_secret) as sdk:
        cur = start_seq
        while batches < args.max_batches:
            batches += 1
            rows = sdk.get_chat_data(cur, 1000)
            if not rows:
                break
            rows_scanned += len(rows)
            batch_max = max(int(r["seq"]) for r in rows)
            prev_cur = cur
            for row in rows:
                dec = row.get("decrypted_chat_msg")
                if not isinstance(dec, dict):
                    continue
                rid, rname = _room_info(dec)
                if not rid:
                    continue
                mti = _msgtime_to_ms(dec.get("msgtime"))
                if min_ms and mti is not None and mti < min_ms:
                    continue
                st = rooms.setdefault(rid, RoomStats())
                st.msg_count += 1
                if rname:
                    st.names_from_decrypt[rname] += 1
                if (dec.get("msgtype") or "").strip().lower() == "video":
                    st.video_count += 1
            cur = batch_max if batch_max > prev_cur else prev_cur + 1

    http: MsgauditHttpClient | None = None
    if args.resolve_names:
        app_secret = os.environ.get("WECOM_APP_SECRET", "").strip()
        customer = AccessTokenProvider(cfg.corp_id, app_secret) if app_secret else None
        http = MsgauditHttpClient(
            AccessTokenProvider(cfg.corp_id, cfg.msgaudit_secret),
            customer_token_provider=customer,
        )

    out_path = ROOT / "logs" / "discovered_roomids.tsv"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    lines = ["status\tmsg_count\tvideo_count\tmap_name\tapi_name\tdecrypt_name\troomid"]

    print("\n状态\t消息数\t视频数\t映射表\tAPI群名\t解密群名\troomid")
    missing_count = 0
    for rid, st in sorted(rooms.items(), key=lambda kv: (-kv[1].video_count, -kv[1].msg_count)):
        in_map = rid in known
        status = "已配置" if in_map else "未配置"
        if not in_map:
            missing_count += 1
        map_name = known.get(rid, "")
        decrypt_hint = st.names_from_decrypt.most_common(1)[0][0] if st.names_from_decrypt else ""
        api_name = ""
        if http is not None:
            try:
                api_name = http.resolve_room_display_name(rid)
            except Exception as e:
                api_name = f"(err:{e})"
        suggest = api_name or decrypt_hint or "待命名"
        lines.append(
            f"{status}\t{st.msg_count}\t{st.video_count}\t{map_name}\t{api_name}\t{decrypt_hint}\t{rid}"
        )
        print(
            f"{status}\t{st.msg_count}\t{st.video_count}\t{map_name or '-'}\t"
            f"{api_name or '-'}\t{decrypt_hint or '-'}\t{rid}"
        )
        if not in_map:
            print(f"  → 建议追加到 room_name_map.tsv: {rid}\t{suggest}", file=sys.stderr)

    out_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(json.dumps({"distinct_rooms": len(rooms), "missing_from_map": missing_count, "output": str(out_path)}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
