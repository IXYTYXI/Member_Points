"""
周老师所在群的关键词监听。

复用会话存档 C SDK（GetChatData / DecryptData），只保留群清单里的群聊，
命中关键词后记下微信名和正文。状态文件与视频同步分开，不推进视频游标。
"""

from __future__ import annotations

import json
import os
from datetime import datetime
from pathlib import Path
from typing import Any, Callable
from zoneinfo import ZoneInfo

from wecom_msgaudit.http_client import MsgauditHttpClient
from wecom_msgaudit.video_feishu_sync import _msgtime_to_ms, _room_info

TZ_SH = ZoneInfo("Asia/Shanghai")

SenderResolver = Callable[[str, str], tuple[str, str]]


def load_keywords(path: Path) -> list[str]:
    """每行一个关键词。空行和 # 开头的行忽略。保持文件中的先后顺序，去重。"""
    if not path.is_file():
        return []
    seen: set[str] = set()
    out: list[str] = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line in seen:
            continue
        seen.add(line)
        out.append(line)
    return out


def load_room_allowlist(path: Path) -> dict[str, str]:
    """
    读取群白名单，返回 roomid -> 群名。

    支持 ``roomid<TAB>群名``，也支持在群清单：首列 chat_id，第二列群名称，表头跳过。
    """
    if not path.is_file():
        return {}
    out: dict[str, str] = {}
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split("\t") if "\t" in line else line.split(",")
        rid = parts[0].strip()
        if not rid or rid in ("chat_id", "roomid", "room_id"):
            continue
        name = parts[1].strip() if len(parts) > 1 else ""
        out[rid] = name
    return out


def extract_message_text(dec: dict[str, Any]) -> str:
    """从解密消息里取出可检索的正文。图片、语音、视频等无文本的类型返回空串。"""
    msgtype = str(dec.get("msgtype") or "").strip().lower()
    if msgtype in ("revoke", "image", "voice", "video", "emotion", "file", "voiptext"):
        return ""
    if msgtype == "text":
        body = dec.get("text")
        if isinstance(body, dict):
            return str(body.get("content") or "").strip()
        return ""
    if msgtype == "link":
        body = dec.get("link")
        if isinstance(body, dict):
            return _join_parts(body.get("title"), body.get("description"))
        return ""
    if msgtype == "weapp":
        body = dec.get("weapp")
        if isinstance(body, dict):
            return _join_parts(body.get("title"), body.get("description"), body.get("displayname"))
        return ""
    if msgtype == "markdown":
        info = dec.get("info")
        if isinstance(info, dict):
            return str(info.get("content") or "").strip()
        return ""
    if msgtype in ("mixed", "chatrecord"):
        return _items_text(dec.get(msgtype))
    return ""


def match_keywords(text: str, keywords: list[str]) -> list[str]:
    if not text or not keywords:
        return []
    return [kw for kw in keywords if kw and kw in text]


def _join_parts(*parts: Any) -> str:
    bits = [str(p).strip() for p in parts if p not in (None, "")]
    return "\n".join(b for b in bits if b)


def _nested_text(raw: Any) -> str:
    if isinstance(raw, dict):
        return str(raw.get("content") or raw.get("title") or "").strip()
    if not isinstance(raw, str):
        return ""
    s = raw.strip()
    if s.startswith("{"):
        try:
            obj = json.loads(s)
        except json.JSONDecodeError:
            return s
        if isinstance(obj, dict):
            return str(obj.get("content") or obj.get("title") or "").strip()
    return s


def _items_text(body: Any) -> str:
    if not isinstance(body, dict):
        return ""
    chunks: list[str] = []
    title = str(body.get("title") or "").strip()
    if title:
        chunks.append(title)
    items = body.get("item")
    if isinstance(items, list):
        for item in items:
            if not isinstance(item, dict):
                continue
            piece = _nested_text(item.get("content"))
            if piece:
                chunks.append(piece)
    return "\n".join(chunks)


class GroupSenderResolver:
    """按群缓存成员资料。微信名来自外部群 member.name，群昵称来自 group_nickname。"""

    def __init__(self, http: MsgauditHttpClient) -> None:
        self._http = http
        self._members: dict[str, dict[str, Any]] = {}
        self._fallback: dict[str, str] = {}

    def __call__(self, roomid: str, sender_id: str) -> tuple[str, str]:
        rid = (roomid or "").strip()
        uid = (sender_id or "").strip()
        if rid and rid not in self._members:
            self._members[rid] = self._http.get_external_group_member_profiles(rid)
        prof = self._members.get(rid, {}).get(uid) if rid else None
        if prof is not None:
            wx_name = str(getattr(prof, "wx_name", "") or "")
            group_nickname = str(getattr(prof, "group_nickname", "") or "")
            if wx_name or group_nickname:
                return wx_name, group_nickname
        if uid and uid not in self._fallback:
            self._fallback[uid] = self._http.resolve_sender_display_name(uid)
        return self._fallback.get(uid, ""), ""


def _load_state(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _append_hit(path: Path, hit: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(hit, ensure_ascii=False) + "\n")


def run_keyword_watch(
    sdk: Any,
    *,
    rooms: dict[str, str],
    keywords: list[str],
    start_seq: int,
    max_batches: int,
    resolve_sender: SenderResolver,
    hits_path: Path,
    state_path: Path,
    save_state: bool,
    dry_run: bool,
) -> dict[str, Any]:
    """从 start_seq 起扫描。dry_run 时不写命中文件、不更新状态。返回值只有计数。"""
    if not rooms:
        raise ValueError("群白名单为空")
    if not keywords:
        raise ValueError("关键词为空")

    cur_seq = int(start_seq)
    max_seen_seq = cur_seq
    batches = 0
    rows_scanned = 0
    text_in_rooms = 0
    matched = 0
    name_resolved = 0

    while batches < max_batches:
        batches += 1
        prev_cur = cur_seq
        rows = sdk.get_chat_data(cur_seq, 1000)
        if not rows:
            break
        rows_scanned += len(rows)
        batch_max = max(int(r["seq"]) for r in rows)
        max_seen_seq = max(max_seen_seq, batch_max)
        for row in rows:
            dec = row.get("decrypted_chat_msg")
            if not isinstance(dec, dict):
                continue
            rid, decrypt_name = _room_info(dec)
            if not rid or rid not in rooms:
                continue
            text = extract_message_text(dec)
            if not text:
                continue
            text_in_rooms += 1
            hit_kws = match_keywords(text, keywords)
            if not hit_kws:
                continue
            matched += 1
            sender_id = str(dec.get("from") or "").strip()
            wx_name, group_nickname = resolve_sender(rid, sender_id)
            if wx_name or group_nickname:
                name_resolved += 1
            mti = _msgtime_to_ms(dec.get("msgtime"))
            msg_time = (
                datetime.fromtimestamp(mti / 1000, TZ_SH).isoformat() if mti is not None else ""
            )
            hit = {
                "msgid": str(dec.get("msgid") or ""),
                "msgtime": msg_time,
                "roomid": rid,
                "room_name": rooms.get(rid) or decrypt_name,
                "sender_id": sender_id,
                "wx_name": wx_name,
                "group_nickname": group_nickname,
                "keywords": hit_kws,
                "msgtype": str(dec.get("msgtype") or ""),
                "content": text,
            }
            if not dry_run:
                _append_hit(hits_path, hit)
        if batch_max > prev_cur:
            cur_seq = batch_max
        else:
            cur_seq = prev_cur + 1

    if save_state and not dry_run:
        state_path.parent.mkdir(parents=True, exist_ok=True)
        state = {
            "last_seq": max_seen_seq,
            "last_run_at": datetime.now(TZ_SH).isoformat(),
            "matched": matched,
        }
        state_path.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    return {
        "batches": batches,
        "rows_scanned": rows_scanned,
        "rooms": len(rooms),
        "keywords": len(keywords),
        "text_in_rooms": text_in_rooms,
        "matched": matched,
        "name_resolved": name_resolved,
        "last_seq": max_seen_seq,
        "dry_run": dry_run,
        "hits_file": "" if dry_run else str(hits_path),
    }


def default_paths(project_root: Path) -> tuple[Path, Path, Path, Path]:
    """群清单仍读项目里已有的文件。关键词、命中和游标默认放在本目录，避免写满的 /data。"""
    here = Path(__file__).resolve().parent
    rooms = Path(
        os.environ.get("WECOM_KEYWORD_ROOMS_FILE", "").strip()
        or project_root / "docs" / "zhoulaoshi_在群清单.tsv"
    )
    keywords = Path(os.environ.get("WECOM_KEYWORD_FILE", "").strip() or here / "keyword_watch.txt")
    hits = Path(os.environ.get("WECOM_KEYWORD_HITS_FILE", "").strip() or here / "keyword_watch.jsonl")
    state = Path(
        os.environ.get("WECOM_KEYWORD_WATCH_STATE", "").strip() or here / "keyword_watch_state.json"
    )
    return rooms, keywords, hits, state


def initial_seq(state_path: Path, video_state_path: Path) -> int:
    """本服务自己的游标优先。没有时从视频同步当前游标接着看新消息，避免第一次扫完全部历史。"""
    own = _load_state(state_path)
    if "last_seq" in own:
        try:
            return int(own["last_seq"])
        except (TypeError, ValueError):
            pass
    video = _load_state(video_state_path)
    try:
        return int(video.get("last_seq", 0))
    except (TypeError, ValueError):
        return 0
