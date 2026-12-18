#!/usr/bin/env python3
"""
验证外部客户群：externalcontact/groupchat/get 返回的 group_nickname vs name（微信名）。
用法（项目根目录）:
  .venv/bin/python scripts/verify_external_group_nicknames.py
  .venv/bin/python scripts/verify_external_group_nicknames.py --room-id wrcJImbgAAqqEOG3ErRmryUQVk1SME-Q
  .venv/bin/python scripts/verify_external_group_nicknames.py --limit-members 15
"""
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
from wecom_msgaudit.http_client import MsgauditHttpClient


def _load_room_ids_from_map() -> list[tuple[str, str]]:
    p = os.environ.get("WECOM_ROOM_NAME_MAP_FILE", "").strip()
    if not p:
        p = str(ROOT / "config" / "room_name_map.tsv")
    path = Path(p)
    if not path.is_file():
        return []
    out: list[tuple[str, str]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        if "\t" in s:
            rid, name = s.split("\t", 1)
            out.append((rid.strip(), name.strip()))
    return out


def _member_rows(http: MsgauditHttpClient, chat_id: str, *, need_name: int) -> dict:
    d = http._post_json_any(
        "/cgi-bin/externalcontact/groupchat/get",
        {"chat_id": chat_id, "need_name": need_name},
        use_customer_api=True,
    )
    return d


def main() -> int:
    parser = argparse.ArgumentParser(description="验证外部群成员 group_nickname / name")
    parser.add_argument("--room-id", default="", help="只查一个 roomid；默认查 room_name_map 全部")
    parser.add_argument("--limit-members", type=int, default=12, help="每个群最多展示成员条数")
    args = parser.parse_args()

    corp = os.environ.get("WECOM_CORP_ID", "").strip()
    audit_secret = os.environ.get("WECOM_MSGAUDIT_SECRET", "").strip()
    app_secret = os.environ.get("WECOM_APP_SECRET", "").strip()
    if not corp or not audit_secret:
        print("请配置 WECOM_CORP_ID、WECOM_MSGAUDIT_SECRET", file=sys.stderr)
        return 1
    if not app_secret:
        print("警告: 未配置 WECOM_APP_SECRET，externalcontact/* 可能 errcode=48002", file=sys.stderr)

    audit_tokens = AccessTokenProvider(corp, audit_secret)
    customer_tokens = AccessTokenProvider(corp, app_secret) if app_secret else None
    http = MsgauditHttpClient(audit_tokens, customer_token_provider=customer_tokens)

    if args.room_id:
        rooms = [(args.room_id.strip(), "(cli)")]
    else:
        rooms = _load_room_ids_from_map()
    if not rooms:
        print("无 roomid；请 --room-id 或配置 WECOM_ROOM_NAME_MAP_FILE", file=sys.stderr)
        return 1

    for rid, map_name in rooms:
        print("=" * 72)
        print(json.dumps({"roomid": rid, "map_name": map_name}, ensure_ascii=False))

        internal = http._post_json_any("/cgi-bin/msgaudit/groupchat/get", {"roomid": rid})
        ext_probe = http.probe_external_groupchat(rid)
        print(
            json.dumps(
                {
                    "msgaudit_groupchat_get_errcode": internal.get("errcode"),
                    "is_external_groupchat": ext_probe,
                    "group_name_via_api": http.resolve_room_display_name(rid),
                },
                ensure_ascii=False,
            )
        )

        if not ext_probe:
            print("  → 非 externalcontact 可识别的客户群，发送人不会走 group_nickname 逻辑")
            continue

        raw0 = _member_rows(http, rid, need_name=0)
        raw1 = _member_rows(http, rid, need_name=1)
        err0, err1 = raw0.get("errcode"), raw1.get("errcode")
        if err1 != 0:
            print(json.dumps({"external_groupchat_get_failed": raw1}, ensure_ascii=False))
            continue

        gc = raw1.get("group_chat") or {}
        members = gc.get("member_list") or []
        display_map = http.get_external_group_member_display_map(rid)

        stats = {
            "member_count": len(members),
            "with_group_nickname": 0,
            "with_name_only": 0,
            "external_type_2": 0,
            "internal_type_1": 0,
            "nickname_differs_from_name": 0,
        }
        samples: list[dict] = []

        for m in members:
            if not isinstance(m, dict):
                continue
            uid = str(m.get("userid") or "")
            mtype = m.get("type")
            gn = str(m.get("group_nickname") or "").strip()
            nm = str(m.get("name") or "").strip()
            if mtype == 2:
                stats["external_type_2"] += 1
            if mtype == 1:
                stats["internal_type_1"] += 1
            if gn:
                stats["with_group_nickname"] += 1
            if nm and not gn:
                stats["with_name_only"] += 1
            if gn and nm and gn != nm:
                stats["nickname_differs_from_name"] += 1

            if len(samples) < args.limit_members:
                sync_uses = display_map.get(uid, "")
                wx_via_get = ""
                if uid and mtype == 2:
                    try:
                        wx_via_get = http.resolve_sender_display_name(uid)
                    except Exception as e:
                        wx_via_get = f"<error:{e}>"
                samples.append(
                    {
                        "userid": uid[:24] + ("..." if len(uid) > 24 else ""),
                        "type": mtype,
                        "type_hint": "2=外部客户" if mtype == 2 else ("1=企业成员" if mtype == 1 else "?"),
                        "group_nickname": gn or None,
                        "name_need_name_1": nm or None,
                        "sync_sender_column_uses": sync_uses or None,
                        "externalcontact_get_name": wx_via_get or None,
                        "same_as_wx_name": (sync_uses == wx_via_get) if wx_via_get and not wx_via_get.startswith("<") else None,
                    }
                )

        print(json.dumps({"summary": stats, "need_name_0_errcode": err0}, ensure_ascii=False, indent=2))
        print("成员样本（sync 发送人列 = group_nickname 优先，否则 name）：")
        for row in samples:
            print(json.dumps(row, ensure_ascii=False))

    print("=" * 72)
    print(
        "说明: 若 group_nickname 多为空而 name 有值，飞书「发送人」会与微信名一致；"
        "仅当 group_nickname 有值且与 name 不同时，两列才会不同。"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
