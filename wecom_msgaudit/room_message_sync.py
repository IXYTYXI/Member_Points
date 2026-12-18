"""
把周老师所在群的会话消息写入飞书多维表格。

和视频同步分开：使用自己的 seq 游标，不改 ``.wecom_video_sync_state.json``。
每天 18:00 从上次游标继续扫新消息。关键词筛选留到后续步骤，这一步原样保存。
"""

from __future__ import annotations

import json
import os
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from wecom_msgaudit.feishu_bitable_client import FeishuBitableClient
from wecom_msgaudit.keyword_watch import extract_message_text
from wecom_msgaudit.video_feishu_sync import _msgtime_to_ms, _room_info

TZ_SH = ZoneInfo("Asia/Shanghai")

APP_TOKEN = "XFc9blYvca186VsmpascxM3knHg"
TABLE_ID = "tbl2oh5arUWcjMjo"

TEXT_FIELDS = ("消息id", "群名称", "微信名", "群昵称", "消息类型", "消息内容", "发送者id")
DATETIME_FIELD = "发送时间"

_TYPE_LABEL = {
    "image": "[图片]",
    "video": "[视频]",
    "voice": "[语音]",
    "file": "[文件]",
    "emotion": "[表情]",
    "revoke": "[撤回]",
    "sphfeed": "[视频号]",
    "solitaire": "[接龙]",
}


def content_of(msgtype: str, text: str) -> str:
    body = (text or "").strip()
    if body:
        return body[:20000]
    return _TYPE_LABEL.get(msgtype, f"[{msgtype}]" if msgtype else "")


def record_fields(
    *,
    msgid: str,
    msgtime_ms: int | None,
    room_name: str,
    wx_name: str,
    group_nickname: str,
    msgtype: str,
    content: str,
    sender_id: str,
) -> dict[str, Any]:
    fields: dict[str, Any] = {
        "消息id": msgid,
        "群名称": room_name,
        "微信名": wx_name,
        "群昵称": group_nickname,
        "消息类型": msgtype,
        "消息内容": content_of(msgtype, content),
        "发送者id": sender_id,
    }
    if msgtime_ms is not None:
        fields[DATETIME_FIELD] = msgtime_ms
    return fields


def ensure_table_fields(bitable: FeishuBitableClient, app_token: str, table_id: str) -> None:
    existing = {str(item.get("field_name") or "") for item in bitable.list_all_field_items(app_token, table_id)}
    if DATETIME_FIELD not in existing:
        bitable.create_datetime_field(app_token, table_id, DATETIME_FIELD)
    for name in TEXT_FIELDS:
        if name not in existing:
            bitable.create_text_field(app_token, table_id, name)


def delete_blank_rows(bitable: FeishuBitableClient, app_token: str, table_id: str) -> int:
    """删掉建表时留下的空行。已经写过业务字段的行不动。"""
    removed = 0
    while True:
        raw = bitable.list_records(app_token, table_id, page_size=100)
        items = (raw.get("data") or {}).get("items") or []
        blank_ids: list[str] = []
        for item in items:
            fields = item.get("fields") or {}
            if any(fields.get(name) not in (None, "", []) for name in (*TEXT_FIELDS, DATETIME_FIELD)):
                continue
            rid = str(item.get("record_id") or "")
            if rid:
                blank_ids.append(rid)
        if not blank_ids:
            break
        bitable.batch_delete_records(app_token, table_id, blank_ids)
        removed += len(blank_ids)
        if len(items) < 100:
            break
    return removed


def load_jsonl(path: Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    if not path.is_file():
        return rows
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        item = json.loads(line)
        if isinstance(item, dict):
            rows.append(item)
    return rows


def _load_state(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _save_state(path: Path, state: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def format_text_record(fields: dict[str, Any]) -> str:
    """当前表还不能新增列时，把一条消息收成「文本」列里的固定格式。"""
    sent = fields.get(DATETIME_FIELD)
    if isinstance(sent, int):
        sent_text = datetime.fromtimestamp(sent / 1000, TZ_SH).strftime("%Y-%m-%d %H:%M:%S")
    else:
        sent_text = str(sent or "")
    lines = [
        f"消息id: {fields.get('消息id') or ''}",
        f"发送时间: {sent_text}",
        f"群名称: {fields.get('群名称') or ''}",
        f"微信名: {fields.get('微信名') or ''}",
        f"群昵称: {fields.get('群昵称') or ''}",
        f"消息类型: {fields.get('消息类型') or ''}",
        f"发送者id: {fields.get('发送者id') or ''}",
        f"消息内容: {fields.get('消息内容') or ''}",
    ]
    return "\n".join(lines)


def write_text_records_as_user(records: list[dict[str, Any]], *, batch_size: int = 200) -> int:
    """用已登录的用户身份写入。应用身份对这张表没有编辑权限。"""
    import subprocess
    import tempfile

    url = f"/open-apis/bitable/v1/apps/{APP_TOKEN}/tables/{TABLE_ID}/records/batch_create"
    written = 0
    for i in range(0, len(records), batch_size):
        chunk = records[i : i + batch_size]
        body = {"records": [{"fields": {"文本": format_text_record(row)}} for row in chunk]}
        # lark-cli 只接受当前目录内的相对路径。
        work = Path.cwd()
        fd, raw_name = tempfile.mkstemp(prefix=".feishu-batch-", suffix=".json", dir=work)
        tmp = Path(raw_name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(body, f, ensure_ascii=False)
            proc = subprocess.run(
                ["lark-cli", "api", "POST", url, "--as", "user", "--data", f"@{tmp.name}"],
                check=False,
                capture_output=True,
                text=True,
                cwd=work,
            )
        finally:
            tmp.unlink(missing_ok=True)
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip()
            raise RuntimeError(f"写入飞书失败 exit={proc.returncode} {detail[:500]}")
        written += len(chunk)
        print(json.dumps({"written": written, "total": len(records)}, ensure_ascii=False), flush=True)
    return written


def _write_batches(
    bitable: FeishuBitableClient,
    app_token: str,
    table_id: str,
    records: list[dict[str, Any]],
    *,
    batch_size: int = 200,
) -> int:
    del bitable, app_token, table_id
    return write_text_records_as_user(records, batch_size=batch_size)


def sync_saved_messages(
    bitable: FeishuBitableClient,
    rows: list[dict[str, Any]],
    resolve_sender,
    *,
    app_token: str = APP_TOKEN,
    table_id: str = TABLE_ID,
    seen_msgids: set[str] | None = None,
) -> tuple[int, int]:
    """把已解密的消息写入表格。返回 (写入条数, 本批最大 seq)。"""
    seen = seen_msgids if seen_msgids is not None else set()
    pending: list[dict[str, Any]] = []
    max_seq = 0
    for row in rows:
        msgid = str(row.get("msgid") or "").strip()
        if msgid and msgid in seen:
            continue
        seq = int(row.get("seq") or 0)
        max_seq = max(max_seq, seq)
        msgtype = str(row.get("msgtype") or "")
        text = str(row.get("content") or "")
        roomid = str(row.get("roomid") or "")
        sender_id = str(row.get("sender_id") or "")
        wx_name, group_nickname = resolve_sender(roomid, sender_id)
        msgtime_ms = _iso_to_ms(str(row.get("msgtime") or ""))
        pending.append(
            record_fields(
                msgid=msgid,
                msgtime_ms=msgtime_ms,
                room_name=str(row.get("room_name") or ""),
                wx_name=wx_name,
                group_nickname=group_nickname,
                msgtype=msgtype,
                content=text,
                sender_id=sender_id,
            )
        )
        if msgid:
            seen.add(msgid)
    written = _write_batches(bitable, app_token, table_id, pending)
    return written, max_seq


def catch_up_from_sdk(
    sdk,
    bitable: FeishuBitableClient,
    rooms: dict[str, str],
    resolve_sender,
    *,
    start_seq: int,
    max_batches: int,
    app_token: str = APP_TOKEN,
    table_id: str = TABLE_ID,
    seen_msgids: set[str] | None = None,
) -> dict[str, Any]:
    """从 start_seq 之后继续拉存档，只写周老师所在群。"""
    seen = seen_msgids if seen_msgids is not None else set()
    cur = int(start_seq)
    max_seen = cur
    batches = 0
    scanned = 0
    written = 0
    while batches < max_batches:
        batches += 1
        prev = cur
        data = sdk.get_chat_data(cur, 1000)
        if not data:
            break
        scanned += len(data)
        batch_max = max(int(row["seq"]) for row in data)
        max_seen = max(max_seen, batch_max)
        pending_rows: list[dict[str, Any]] = []
        for row in data:
            dec = row.get("decrypted_chat_msg")
            if not isinstance(dec, dict):
                continue
            rid, decrypt_name = _room_info(dec)
            if not rid or rid not in rooms:
                continue
            msgid = str(dec.get("msgid") or "")
            if msgid and msgid in seen:
                continue
            mti = _msgtime_to_ms(dec.get("msgtime"))
            msg_time = datetime.fromtimestamp(mti / 1000, TZ_SH).isoformat() if mti else ""
            pending_rows.append(
                {
                    "seq": int(row["seq"]),
                    "msgid": msgid,
                    "msgtime": msg_time,
                    "roomid": rid,
                    "room_name": rooms.get(rid) or decrypt_name,
                    "sender_id": str(dec.get("from") or ""),
                    "msgtype": str(dec.get("msgtype") or ""),
                    "content": extract_message_text(dec),
                }
            )
        if pending_rows:
            n, _ = sync_saved_messages(
                bitable,
                pending_rows,
                resolve_sender,
                app_token=app_token,
                table_id=table_id,
                seen_msgids=seen,
            )
            written += n
        if batch_max > prev:
            cur = batch_max
        else:
            cur = prev + 1
    return {"batches": batches, "rows_scanned": scanned, "written": written, "last_seq": max_seen}


def _iso_to_ms(value: str) -> int | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=TZ_SH)
    return int(dt.timestamp() * 1000)


def state_path_default(root: Path) -> Path:
    raw = os.environ.get("WECOM_ROOM_MESSAGE_SYNC_STATE", "").strip()
    return Path(raw) if raw else root / ".wecom_room_message_sync_state.json"


def read_last_seq(path: Path) -> int:
    try:
        return int(_load_state(path).get("last_seq") or 0)
    except (TypeError, ValueError):
        return 0


def write_run_state(path: Path, *, last_seq: int, written: int) -> None:
    prev = _load_state(path)
    prev.update(
        {
            "last_seq": last_seq,
            "last_run_at": datetime.now(TZ_SH).isoformat(),
            "last_written": written,
            "app_token": APP_TOKEN,
            "table_id": TABLE_ID,
        }
    )
    _save_state(path, prev)
