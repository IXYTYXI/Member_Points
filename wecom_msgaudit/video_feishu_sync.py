"""
将企业微信会话存档中的「视频」消息同步到飞书多维表格。

## 调用链（从运维到落库）

1. **触发**：`deploy/systemd/wecom-video-sync-feishu.timer` → `.service` → `scripts/wecom_video_sync_daily.sh`
2. **CLI**：`main.py` 子命令 `sync-videos-feishu` → 本模块 `run_video_feishu_sync()`
3. **读存档**：`WeWorkFinanceSDK.get_chat_data(seq)`（C SDK GetChatData + DecryptData）
4. **写飞书**：`FeishuBitableClient.upload_bitable_media` + `create_record`
5. **游标**：`.wecom_video_sync_state.json` 的 `last_seq`（见 `_load_state` / `_save_state`）

## 主流程三阶段（`run_video_feishu_sync`）

- **阶段 A 初始化**：时间窗、群白名单、飞书列名、可选 `MsgauditHttpClient`（群名/发送者/外部群）
- **阶段 B 扫描**：按 seq 分批拉密文，解密后按 `msgtime` 与时间窗筛视频，**不下载媒体**
- **阶段 C 写入**：逐条去重 → `get_media_data` → 上传飞书 → `create_record` → 按策略更新 `last_seq`

## 业务规则摘要

- 时间窗：默认「昨日 23:30」至「今日 23:30」（Asia/Shanghai），供 cron 在每日 23:30 执行。
- 拉取：GetChatData seq 游标（state 持久化）；按规范化 msgtime（兼容秒/毫秒）与 **msgtype=video** 过滤；可选把 **msgtype=file** 且扩展名命中 `WECOM_VIDEO_SYNC_FILE_VIDEO_EXTS` 的当作视频媒体同步（常见 mp4 以文件形式发送）。
- 群名：解密体无群名时按 `roomid` 解析——先 `msgaudit/groupchat/get`（内部群）；失败时可再调 `externalcontact/groupchat/get`（外部群，`chat_id` 为会话存档中的同一 `roomid`）；可关 `WECOM_FETCH_GROUP_NAME_FOR_VIDEO_SYNC` / `WECOM_VIDEO_SYNC_TRY_EXTERNAL_GROUP_NAME`。
- 发送人：外部群优先 `externalcontact/groupchat/get` 的群内展示（**group_nickname** 优先，否则 **name**）；群昵称与微信名不同时默认写入「群昵称（微信：xx）」；可关 `WECOM_RESOLVE_SENDER_GROUP_NICKNAME` / `WECOM_SENDER_APPEND_WX_IN_COLUMN` / `WECOM_RESOLVE_SENDER_NAME`。
- 飞书：`medias/upload_all`（≤ 约 20MB，可调）或 `upload_prepare` + `upload_part` + `upload_finish` 分片上传后写入附件列。

上传失败时：若配置了 FEISHU_COL_NOTE 则写入备注列，否则仅 stderr 日志。

可选：`WECOM_VIDEO_SYNC_WINDOW_START` / `WECOM_VIDEO_SYNC_WINDOW_END`（或 CLI `--window-start` / `--window-end`）指定闭区间时间窗（解析为 Asia/Shanghai，见 `_parse_window_iso`）；`WECOM_VIDEO_SYNC_ROOM_ID` 或 `--filter-room-id` 仅同步指定群 `roomid`；`FEISHU_COL_SENDER_ID` 写入解密体 `from`。
去重：默认 `WECOM_VIDEO_SYNC_DEDUP_BY_MSGID=1`，写入前按「记录 id」列（`FEISHU_COL_MSGID`）调用飞书 records/search；已存在同 `msgid` 则跳过拉媒体与 create_record。
`FEISHU_COL_SENDER_ID`：环境变量中若**显式写空**（`FEISHU_COL_SENDER_ID=`）则不写入发送者 id 列（表无「发送者id」时用）。
仅群聊：`--only-group-chat` 或 `WECOM_VIDEO_SYNC_ONLY_GROUP_CHAT=1` 时跳过无 `roomid` 的消息（会话存档里单聊通常无 roomid，多为私聊视频）。
发送者过滤（勿仅用 wm/wo 前缀：`woc…` 会以 `wo` 开头导致误判）：
- `WECOM_VIDEO_SYNC_ONLY_CUSTOMER_CONTACT_SENDERS=1`（**严格**，推荐）：仅当 `externalcontact/get` 能识别为外部联系人时写入；通讯录成员与「识别失败 unknown」一律不写，最接近「只要客户发的视频」。
- `WECOM_VIDEO_SYNC_SKIP_INTERNAL_SENDERS=1`：跳过通讯录成员；**unknown 默认仍写入**（除非配 unknown 策略）。若你以为关了老师却仍混入大量非客户，多半这里是 unknown 被保留——请改用上一项或设 `WECOM_VIDEO_SYNC_INTERNAL_FILTER_UNKNOWN=skip`。
- `WECOM_VIDEO_SYNC_INTERNAL_FILTER_UNKNOWN`：与「仅跳过 internal」联用；`only_customer` 模式下不需要（该模式已跳过 unknown）。
- `WECOM_VIDEO_SYNC_SKIP_SENDER_IDS` / `WECOM_VIDEO_SYNC_SKIP_SENDER_SUFFIXES`：精确/后缀黑名单。
"""

from __future__ import annotations

import json
import os
import re
import sys
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from wecom_msgaudit.access_token import AccessTokenProvider
from wecom_msgaudit.alert_email import send_email_alert
from wecom_msgaudit.config import WecomMsgauditConfig
from wecom_msgaudit.feishu_bitable_client import FeishuBitableClient
from wecom_msgaudit.feishu_token import FeishuTenantTokenProvider
from wecom_msgaudit.finance_sdk import WeWorkFinanceSDK
from wecom_msgaudit.http_client import ExternalGroupMemberProfile, MsgauditHttpClient

TZ_SH = ZoneInfo("Asia/Shanghai")
# 约 2001-09-09 的毫秒时间戳数量级；小于此视为「秒」再乘 1000
_MS_FLOOR = 10**12


def _parse_window_iso(s: str) -> datetime:
    """
    解析时间窗边界。支持 ISO8601；无时区则按 Asia/Shanghai。
    例：2026-05-07T14:30:00、2026-05-07 14:30:00+08:00
    """
    raw = s.strip()
    if not raw:
        raise ValueError("时间窗字符串为空")
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    if "T" not in raw and " " in raw:
        raw = raw.replace(" ", "T", 1)
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError as e:
        raise ValueError(f"无法解析时间窗: {raw!r}，请使用 ISO 格式如 2026-05-07T14:30:00") from e
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=TZ_SH)
    return dt.astimezone(TZ_SH)


def resolve_sync_window_ms(
    *,
    window_start_iso: str | None,
    window_end_iso: str | None,
) -> tuple[int, int, str]:
    """
    返回 (start_ms, end_ms, mode)。
    mode: custom_iso | default_2330
    """
    ws = (window_start_iso or os.environ.get("WECOM_VIDEO_SYNC_WINDOW_START", "")).strip()
    we = (window_end_iso or os.environ.get("WECOM_VIDEO_SYNC_WINDOW_END", "")).strip()
    if ws and we:
        t0 = _parse_window_iso(ws)
        t1 = _parse_window_iso(we)
        a = int(t0.timestamp() * 1000)
        b = int(t1.timestamp() * 1000)
        if a > b:
            a, b = b, a
        return a, b, "custom_iso"
    if ws or we:
        raise ValueError(
            "指定时间窗须同时提供开始与结束："
            "环境变量 WECOM_VIDEO_SYNC_WINDOW_START 与 WECOM_VIDEO_SYNC_WINDOW_END，"
            "或命令行 --window-start 与 --window-end（ISO 格式，见 README）。"
        )
    a, b = window_yesterday_2330_to_today_2330_ms()
    return a, b, "default_2330"


def _msgtime_to_ms(mt: Any) -> int | None:
    """企业微信 msgtime 一般为毫秒；若为秒级（数值较小）则换算为毫秒。"""
    if mt is None:
        return None
    try:
        v = int(float(mt))
    except (TypeError, ValueError):
        return None
    if v <= 0:
        return None
    if v < _MS_FLOOR:
        return v * 1000
    return v


def _file_video_exts_from_env() -> frozenset[str]:
    """
    非空时：把 msgtype=file 且 fileext 命中扩展名的消息也当作「可拉取的视频媒体」同步。
    例：WECOM_VIDEO_SYNC_FILE_VIDEO_EXTS=mp4,mov,m4v,webm
    （用户常把 mp4 当「文件」发，官方 msgtype 为 file 而非 video。）
    """
    raw = os.environ.get("WECOM_VIDEO_SYNC_FILE_VIDEO_EXTS", "").strip().lower()
    if not raw:
        return frozenset()
    return frozenset(x.strip().lstrip(".") for x in raw.split(",") if x.strip())


def _skip_sender_ids_from_env() -> frozenset[str]:
    raw = os.environ.get("WECOM_VIDEO_SYNC_SKIP_SENDER_IDS", "").strip()
    return frozenset(x.strip() for x in raw.split(",") if x.strip())


def _skip_sender_suffixes_from_env() -> tuple[str, ...]:
    raw = os.environ.get("WECOM_VIDEO_SYNC_SKIP_SENDER_SUFFIXES", "").strip()
    if not raw:
        return ()
    return tuple(x.strip().lower() for x in raw.split(",") if x.strip())


def _unknown_sender_policy_from_env() -> str:
    v = os.environ.get("WECOM_VIDEO_SYNC_INTERNAL_FILTER_UNKNOWN", "keep").strip().lower()
    return v if v in ("keep", "skip") else "keep"


def _should_skip_sender_by_policy(
    uid: str,
    http: MsgauditHttpClient | None,
    *,
    skip_ids: frozenset[str],
    suffixes: tuple[str, ...],
    only_customer_contact: bool,
    use_api_internal: bool,
    unknown_mode: str,
    identity_cache: dict[str, str],
) -> tuple[bool, str | None]:
    """是否因发送者策略跳过同步。返回 (是否跳过, 统计用 reason)。"""
    u = (uid or "").strip()
    if u in skip_ids:
        return True, "skip_sender_ids"
    ul = u.lower()
    for suf in suffixes:
        if suf and ul.endswith(suf):
            return True, "skip_sender_suffix"

    if only_customer_contact:
        if http is None:
            return True, "only_customer_no_http"
        if u not in identity_cache:
            identity_cache[u] = http.probe_sender_identity(u)
        role = identity_cache[u]
        if role == "external":
            return False, None
        if role == "internal":
            return True, "only_customer_internal"
        return True, "only_customer_unknown"

    if not use_api_internal:
        return False, None
    if http is None:
        return False, None
    if u not in identity_cache:
        identity_cache[u] = http.probe_sender_identity(u)
    role = identity_cache[u]
    if role == "internal":
        return True, "internal_member"
    if role == "unknown" and unknown_mode == "skip":
        return True, "sender_identity_unknown"
    return False, None


def _extract_video_sync_sdkfileid(dec: dict[str, Any]) -> tuple[str | None, str]:
    """
    返回 (sdkfileid, kind)。kind 用于日志/文件名：video | file | none
    """
    t = (dec.get("msgtype") or "").strip().lower()
    if t == "video":
        vid = dec.get("video")
        if isinstance(vid, dict):
            sfi = vid.get("sdkfileid")
            if sfi:
                return str(sfi), "video"
        return None, "video_no_sdkfileid"
    exts = _file_video_exts_from_env()
    if exts and t == "file":
        f = dec.get("file")
        if isinstance(f, dict):
            ext = (f.get("fileext") or "").strip().lower().lstrip(".")
            if ext in exts:
                sfi = f.get("sdkfileid")
                if sfi:
                    return str(sfi), "file"
        return None, "file_skip"
    return None, "skip"


def _debug_sample_batch(
    rows: list[dict[str, Any]], start_ms: int, end_ms: int, *, limit: int = 8
) -> None:
    samples: list[dict[str, Any]] = []
    for row in rows[:limit]:
        dec = row.get("decrypted_chat_msg")
        if not isinstance(dec, dict):
            continue
        m = _msgtime_to_ms(dec.get("msgtime"))
        samples.append(
            {
                "msgtype": dec.get("msgtype"),
                "msgtime_raw": dec.get("msgtime"),
                "msgtime_ms": m,
                "in_window": m is not None and start_ms <= m <= end_ms,
            }
        )
    print(json.dumps({"debug_sample_msgs": samples}, ensure_ascii=False))


def _truthy_env(name: str, default: bool = False) -> bool:
    v = os.environ.get(name, "").strip().lower()
    if not v:
        return default
    return v in ("1", "true", "yes", "on")


def _parse_room_ids_csv(raw: str) -> frozenset[str]:
    if not raw or not raw.strip():
        return frozenset()
    parts = [p.strip() for p in raw.replace("\n", ",").split(",")]
    return frozenset(p for p in parts if p)


def _resolve_room_allowlist(
    *,
    filter_room_ids_csv: str | None,
    filter_room_id_single: str | None,
    room_manual_map: dict[str, str],
) -> tuple[frozenset[str] | None, str, str | None]:
    """返回 (允许同步的 roomid 集合或 None（不限制）, 来源说明, 错误信息)。"""
    env_csv = os.environ.get("WECOM_VIDEO_SYNC_ROOM_IDS", "").strip()
    merged_csv = ((filter_room_ids_csv or "").strip() or env_csv).strip()
    ids = _parse_room_ids_csv(merged_csv)
    if ids:
        if (filter_room_ids_csv or "").strip():
            src = "--filter-room-ids"
        elif env_csv:
            src = "WECOM_VIDEO_SYNC_ROOM_IDS"
        else:
            src = "room_ids_csv"
        return frozenset(ids), src, None
    if _truthy_env("WECOM_VIDEO_SYNC_ROOM_ALLOWLIST_FROM_NAME_MAP"):
        if not room_manual_map:
            return (
                None,
                "",
                "WECOM_VIDEO_SYNC_ROOM_ALLOWLIST_FROM_NAME_MAP=1 时需配置 WECOM_ROOM_NAME_MAP_FILE "
                "且文件中至少有一条 roomid<TAB>群名",
            )
        return frozenset(room_manual_map.keys()), "WECOM_ROOM_NAME_MAP_FILE(roomid keys)", None
    single = (filter_room_id_single or os.environ.get("WECOM_VIDEO_SYNC_ROOM_ID", "")).strip() or None
    if single:
        return frozenset({single}), "WECOM_VIDEO_SYNC_ROOM_ID / --filter-room-id", None
    return None, "none", None


def _room_info(dec: dict[str, Any]) -> tuple[str, str]:
    """从解密消息中取群聊 id、群名（单聊通常无 roomid；群名未必在消息体中）。"""
    rid = dec.get("roomid") if dec.get("roomid") is not None else dec.get("room_id")
    name = (
        dec.get("room_name")
        or dec.get("roomname")
        or dec.get("chatname")
        or dec.get("name")
    )
    rid_s = str(rid).strip() if rid not in (None, "") else ""
    name_s = str(name).strip() if name not in (None, "") else ""
    return rid_s, name_s


def _load_room_name_map(path_raw: str) -> dict[str, str]:
    """
    从 roomid->群名映射文件加载手工映射。
    文件格式：每行一条，支持 `roomid<TAB>群名`（推荐）或逗号分隔。
    """
    p = Path(path_raw).expanduser()
    if not path_raw or not p.is_file():
        return {}
    out: dict[str, str] = {}
    with open(p, encoding="utf-8") as f:
        for n, line in enumerate(f, start=1):
            s = line.strip()
            if not s or s.startswith("#"):
                continue
            if "\t" in s:
                rid, name = s.split("\t", 1)
            elif "," in s:
                rid, name = s.split(",", 1)
            else:
                print(
                    json.dumps(
                        {"warn": "room_name_map_bad_line", "line": n, "content": s[:160]},
                        ensure_ascii=False,
                    ),
                    file=sys.stderr,
                )
                continue
            r = rid.strip()
            nm = name.strip()
            if not r or not nm:
                continue
            out[r] = nm
    return out


def _load_sender_name_map(path_raw: str) -> dict[str, str]:
    """
    从 sender_id->昵称映射文件加载手工映射。
    文件格式：每行一条，支持 `sender_id<TAB>昵称`（推荐）或逗号分隔。
    """
    p = Path(path_raw).expanduser()
    if not path_raw or not p.is_file():
        return {}
    out: dict[str, str] = {}
    with open(p, encoding="utf-8") as f:
        for n, line in enumerate(f, start=1):
            s = line.strip()
            if not s or s.startswith("#"):
                continue
            if "\t" in s:
                sid, name = s.split("\t", 1)
            elif "," in s:
                sid, name = s.split(",", 1)
            else:
                print(
                    json.dumps(
                        {"warn": "sender_name_map_bad_line", "line": n, "content": s[:160]},
                        ensure_ascii=False,
                    ),
                    file=sys.stderr,
                )
                continue
            s_id = sid.strip()
            nm = name.strip()
            if not s_id or not nm:
                continue
            out[s_id] = nm
    return out


def _resolve_room_name_via_api(
    room_id: str,
    http: MsgauditHttpClient,
    cache: dict[str, str],
) -> str:
    """内部群 +（可选）外部群接口补全群显示名；结果写入 cache（含空串避免重复打接口）。"""
    if not room_id:
        return ""
    if room_id in cache:
        return cache[room_id]
    try_external = os.environ.get(
        "WECOM_VIDEO_SYNC_TRY_EXTERNAL_GROUP_NAME", "1"
    ).strip().lower() not in ("0", "false", "no")
    try:
        name = http.resolve_room_display_name(room_id, try_external_group=try_external)
        cache[room_id] = name
        return name
    except Exception as e:
        cache[room_id] = ""
        verbose = os.environ.get("WECOM_VIDEO_SYNC_VERBOSE_GROUPCHAT", "").strip() in (
            "1",
            "true",
            "yes",
        )
        if verbose:
            print(
                json.dumps(
                    {"warn": "解析群名失败", "roomid": room_id, "error": str(e)},
                    ensure_ascii=False,
                ),
                file=sys.stderr,
            )
        return ""


def _room_id_name_for_sync(
    dec: dict[str, Any],
    http: MsgauditHttpClient | None,
    cache: dict[str, str],
    manual_map: dict[str, str],
    *,
    fetch_via_api: bool,
    room_name_map_overrides_api: bool,
) -> tuple[str, str]:
    rid, name = _room_info(dec)
    # room_name_map_overrides_api=True（默认）：有 room_name_map 行则直接使用（简短别名会覆盖接口全名）。
    # 设 WECOM_ROOM_NAME_MAP_USE_AS_FALLBACK_ONLY=1 时为 False：先接口/解密名，再走映射兜底。
    if room_name_map_overrides_api and rid and manual_map.get(rid):
        return rid, manual_map[rid]

    resolved = ""
    if rid and fetch_via_api and http is not None:
        resolved = _resolve_room_name_via_api(rid, http, cache)

    merged = resolved or name
    return rid, merged or manual_map.get(rid, "")



def _is_external_group_chat(
    room_id: str,
    http: MsgauditHttpClient | None,
    cache: dict[str, bool],
) -> bool:
    """是否属于 externalcontact/groupchat/get 可识别的外部群。"""
    rid = (room_id or "").strip()
    if not rid or http is None:
        return False
    if rid in cache:
        return cache[rid]
    ok = http.probe_external_groupchat(rid)
    cache[rid] = ok
    return ok


def _sender_nick_from_decrypt(dec: dict[str, Any]) -> str:
    """解密 JSON 中可能自带的展示名（不同消息类型字段略有差异）。"""
    for key in ("from_name", "sender_name", "nick", "nickname", "senderNickname", "userName", "username"):
        v = dec.get(key)
        if isinstance(v, str) and v.strip():
            return v.strip()
    fi = dec.get("from_info")
    if isinstance(fi, dict):
        for key in ("name", "nickname", "nick"):
            v = fi.get(key)
            if isinstance(v, str) and v.strip():
                return v.strip()
    return ""


def _preload_external_group_member_profiles(
    items: list[tuple[Any, ...]],
    http: MsgauditHttpClient | None,
    group_member_maps: dict[str, dict[str, ExternalGroupMemberProfile]],
    external_group_cache: dict[str, bool],
    *,
    fetch_via_api: bool,
) -> None:
    """写入阶段前预拉外部群成员，避免逐条重复请求 groupchat/get。"""
    if not fetch_via_api or http is None or not _truthy_env("WECOM_RESOLVE_SENDER_GROUP_NICKNAME", default=True):
        return
    room_ids: set[str] = set()
    for item in items:
        dec = item[1]
        if not isinstance(dec, dict):
            continue
        rid, _ = _room_info(dec)
        if rid:
            room_ids.add(rid)
    for rid in room_ids:
        if rid in group_member_maps:
            continue
        if _is_external_group_chat(rid, http, external_group_cache):
            group_member_maps[rid] = http.get_external_group_member_profiles(rid)


def _resolve_sender_display(
    dec: dict[str, Any],
    http: MsgauditHttpClient | None,
    cache: dict[str, str],
    manual_map: dict[str, str],
    *,
    fetch_via_api: bool,
    room_id: str = "",
    group_member_maps: dict[str, dict[str, ExternalGroupMemberProfile]] | None = None,
) -> str:
    """
    写入「发送人」列：与企微群聊里气泡旁看到的名字一致，无需再点开视频核对。
    外部群：group_nickname → name；二者不同时可带「（微信：xx）」；再解密体昵称；最后通讯录/客户接口。
    """
    uid = str(dec.get("from") or "").strip()
    if uid and manual_map.get(uid):
        return manual_map[uid]

    use_group_nick = _truthy_env("WECOM_RESOLVE_SENDER_GROUP_NICKNAME", default=True)
    append_wx = _truthy_env("WECOM_SENDER_APPEND_WX_IN_COLUMN", default=True)
    rid = (room_id or _room_info(dec)[0] or "").strip()
    if use_group_nick and rid and uid and fetch_via_api and http is not None and group_member_maps is not None:
        if rid not in group_member_maps:
            group_member_maps[rid] = http.get_external_group_member_profiles(rid)
        prof = group_member_maps[rid].get(uid)
        if prof:
            label = prof.feishu_sender(append_wx_when_differ=append_wx)
            if label:
                return label

    nick = _sender_nick_from_decrypt(dec)
    if nick:
        return nick
    if not uid:
        return ""
    if not fetch_via_api or http is None:
        return uid
    if uid in cache:
        got = cache[uid]
        return got if got else uid
    try:
        name = http.resolve_sender_display_name(uid)
    except Exception as e:
        name = ""
        verbose = os.environ.get("WECOM_VIDEO_SYNC_VERBOSE_SENDER", "").strip() in ("1", "true", "yes")
        if verbose:
            print(
                json.dumps({"warn": "发送者姓名解析失败", "from": uid, "error": str(e)}, ensure_ascii=False),
                file=sys.stderr,
            )
    cache[uid] = name
    return name or uid


@dataclass(frozen=True)
class VideoSyncFieldNames:
    """与多维表格「字段名称」一致。"""

    msg_time: str
    sender: str
    sender_id: str | None
    msg_id: str
    video: str
    room_id: str
    room_name: str
    note: str | None

    @classmethod
    def from_env(cls) -> VideoSyncFieldNames:
        note_raw = os.environ.get("FEISHU_COL_NOTE", "").strip()
        # 未设置 FEISHU_COL_SENDER_ID 时默认列名「发送者id」；若显式置空字符串则不写入该列（表无此列时可跳过）
        if "FEISHU_COL_SENDER_ID" not in os.environ:
            sender_id_col: str | None = "发送者id"
        else:
            sender_id_col = os.environ["FEISHU_COL_SENDER_ID"].strip() or None
        return cls(
            msg_time=os.environ.get("FEISHU_COL_MSG_TIME", "发送时间").strip(),
            sender=os.environ.get("FEISHU_COL_SENDER", "发送人").strip(),
            sender_id=sender_id_col,
            msg_id=os.environ.get("FEISHU_COL_MSGID", "记录id").strip(),
            video=os.environ.get("FEISHU_COL_VIDEO", "视频文件").strip(),
            room_id=os.environ.get("FEISHU_COL_ROOM_ID", "群聊id").strip(),
            room_name=os.environ.get("FEISHU_COL_ROOM_NAME", "群聊名称").strip(),
            note=note_raw or None,
        )


def _default_state_path() -> Path:
    p = os.environ.get("WECOM_VIDEO_SYNC_STATE", "").strip()
    if p:
        return Path(p)
    return Path.cwd() / ".wecom_video_sync_state.json"


def _load_state(path: Path) -> dict[str, Any]:
    """
    读取 seq 游标状态。文件不存在时返回 ``{"last_seq": 0}``。

    路径优先级：CLI ``--state-file`` > 环境变量 ``WECOM_VIDEO_SYNC_STATE`` > 当前目录
    ``.wecom_video_sync_state.json``。生产建议用绝对路径，避免 systemd/cron 工作目录变化。
    """
    if path.is_file():
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    return {"last_seq": 0}


def _save_state(path: Path, state: dict[str, Any]) -> None:
    """原子写状态：先写 ``.tmp`` 再 ``replace``，避免写到一半进程被杀导致 JSON 损坏。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)
    tmp.replace(path)


def window_yesterday_2330_to_today_2330_ms(now: datetime | None = None) -> tuple[int, int]:
    """
    闭区间 [start_ms, end_ms]：「**日历昨天 23:30**」至「**日历今天 23:30**」（Asia/Shanghai）。

    与「每日 23:30 跑任务拉昨日 23:30～今日 23:30」语义一致：右边界始终是 **今天** 的 23:30
    （未到点也可晚于当前时刻，用于上界）；左边界为其前一日同时刻。
    白天试跑时也会包含「今天已产生」的会话，不再误切成前天～昨天。
    """
    cur = (now or datetime.now(TZ_SH)).astimezone(TZ_SH).replace(second=0, microsecond=0)
    end = cur.replace(hour=23, minute=30, second=0, microsecond=0)
    start = end - timedelta(days=1)
    return int(start.timestamp() * 1000), int(end.timestamp() * 1000)


def _safe_video_filename(msgid: str) -> str:
    base = re.sub(r"[^\w.\-]+", "_", msgid)[:80] or "video"
    if not base.lower().endswith((".mp4", ".bin", ".mov")):
        base += ".mp4"
    return base


def _sync_media_filename(msgid: str, dec: dict[str, Any], media_kind: str) -> str:
    """上传飞书时的文件名：video 用 msgid；file 优先用后台给出的 filename。"""
    if media_kind == "file":
        f = dec.get("file")
        if isinstance(f, dict):
            fn = (f.get("filename") or "").strip()
            if fn:
                base = re.sub(r"[^\w.\-]+", "_", fn)[:120] or "video"
                low = base.lower()
                if not any(low.endswith(s) for s in (".mp4", ".mov", ".m4v", ".webm", ".avi", ".mkv", ".bin")):
                    ext = (f.get("fileext") or "mp4").strip().lstrip(".")
                    base = f"{base}.{ext}" if ext else base + ".mp4"
                return base
    return _safe_video_filename(msgid)


def _sanitize_fields_for_log(fields: dict[str, Any], video_col: str) -> dict[str, Any]:
    """终端打印用：附件列不输出真实 file_token。"""
    out = dict(fields)
    v = out.get(video_col)
    if isinstance(v, list) and v and isinstance(v[0], dict) and v[0].get("file_token"):
        out[video_col] = [{"file_token": "<已省略>"}]
    return out


def _drain_pending_media(
    sdk: WeWorkFinanceSDK,
    bitable: FeishuBitableClient,
    pending: list[dict[str, Any]],
    *,
    app_token: str,
    table_id: str,
    fields_name: VideoSyncFieldNames,
    dedup_by_msgid: bool,
    max_attempts: int,
) -> tuple[list[dict[str, Any]], dict[str, int], list[dict[str, Any]]]:
    """
    重投「死信队列」：重试上一轮因网络等原因下载/上传失败、未能落库的视频。

    为何需要：``retry`` 已能扛瞬时网络抖动；但**重试耗尽后仍失败**的视频若直接放行，
    seq 推进后该消息会被次日的时间窗排除而永久丢失（曾发生 10 条 upload_part 502 丢视频）。
    因此失败条目带 ``sdkfileid`` 持久化到状态文件，每轮开头在此独立于时间窗重投，直到成功。

    每条 ``entry`` 至少含 ``msgid`` 与 ``sdkfileid``；成功写入飞书即从队列移除。失败则
    ``attempts+1``：未超 ``max_attempts`` 时保留待下轮再试；**超过上限则放弃**（drop，不再保留），
    避免某条永久失败的视频每天重投并重复告警。返回 ``(仍失败的 pending, 统计, 本轮放弃的条目)``。
    """
    stats = {"pending_in": len(pending), "recovered": 0, "still_failed": 0, "dropped": 0}
    if not pending:
        return [], stats, []
    still: list[dict[str, Any]] = []
    dropped: list[dict[str, Any]] = []

    def _fail(entry: dict[str, Any], msgid: str, error: str) -> None:
        """记一次重投失败：超过 max_attempts 则放弃（drop+告警），否则保留下轮再试。"""
        entry["attempts"] = int(entry.get("attempts", 1)) + 1
        entry["last_error"] = error
        entry["last_try_at"] = datetime.now(TZ_SH).isoformat()
        if entry["attempts"] > max_attempts:
            dropped.append(entry)
            stats["dropped"] += 1
            print(
                json.dumps(
                    {
                        "warn": "pending_dropped_max_attempts",
                        "msgid": msgid,
                        "attempts": entry["attempts"],
                        "max_attempts": max_attempts,
                        "error": error,
                    },
                    ensure_ascii=False,
                ),
                file=sys.stderr,
            )
        else:
            still.append(entry)
            stats["still_failed"] += 1
            print(
                json.dumps(
                    {
                        "warn": "pending_still_failed",
                        "msgid": msgid,
                        "attempts": entry["attempts"],
                        "error": error,
                    },
                    ensure_ascii=False,
                ),
                file=sys.stderr,
            )

    for entry in pending:
        msgid = str(entry.get("msgid") or "")
        sdkfileid = str(entry.get("sdkfileid") or "")
        if not sdkfileid:
            stats["dropped"] += 1
            print(
                json.dumps({"warn": "pending_drop_no_sdkfileid", "msgid": msgid}, ensure_ascii=False),
                file=sys.stderr,
            )
            continue
        # 已存在同 msgid 记录（上一轮 create_record 实际已成功，或并行写入）→ 视为已恢复，移除
        if dedup_by_msgid and msgid:
            try:
                if bitable.record_exists_with_text_field_is(app_token, table_id, fields_name.msg_id, msgid):
                    stats["recovered"] += 1
                    print(
                        json.dumps(
                            {"ok": True, "pending_drained": "already_in_bitable", "msgid": msgid},
                            ensure_ascii=False,
                        )
                    )
                    continue
            except Exception:
                pass  # 查重失败则继续尝试写入
        note_parts: list[str] = []
        file_token: str | None = None
        try:
            blob = sdk.get_media_data(sdkfileid)
        except Exception as e:
            blob = b""
            note_parts.append(f"下载媒体失败: {e}")
        if blob:
            try:
                fn = str(entry.get("filename") or "") or _safe_video_filename(msgid)
                file_token = bitable.upload_bitable_media(app_token, fn, blob)
            except Exception as e:
                note_parts.append(f"上传飞书失败: {e}")
        if not file_token:
            _fail(entry, msgid, "; ".join(note_parts) or "media unavailable")
            continue
        fields: dict[str, Any] = {
            fields_name.msg_time: entry.get("msg_time_iso", ""),
            fields_name.sender: entry.get("sender", ""),
            fields_name.msg_id: msgid,
            fields_name.room_id: entry.get("room_id", ""),
            fields_name.room_name: entry.get("room_name", ""),
            fields_name.video: [{"file_token": file_token}],
        }
        if fields_name.sender_id:
            fields[fields_name.sender_id] = entry.get("sender_id", "")
        try:
            bitable.create_record(app_token, table_id, fields)
            stats["recovered"] += 1
            print(json.dumps({"ok": True, "pending_drained": msgid}, ensure_ascii=False))
        except Exception as e:
            _fail(entry, msgid, f"create_record: {e}")
    return still, stats, dropped


def _maybe_send_failure_alert(
    *,
    write_failed_count: int,
    media_failed_enqueued: int,
    pending_total: int,
    pending_drain_stats: dict[str, int],
    videos_in_window: int,
    rows_scanned: int,
    window_sh: tuple[str, str],
    state_file: str,
    bitable_table_id: str,
    write_errors: list[dict[str, Any]] | None = None,
    pending_samples: list[dict[str, Any]] | None = None,
    dropped_samples: list[dict[str, Any]] | None = None,
) -> None:
    """
    任务结束时按失败信号决定是否发邮件告警（受 ``ALERT_EMAIL_ON_FAILURE``，默认开）。

    触发条件：本轮有 ``create_record`` 写入失败、媒体下载/上传**新**入死信队列、或本轮有死信
    条目因超过重试上限被**放弃**（``dropped_samples``，数据永久丢失，最醒目）。

    注意：**单纯的死信积压（仍在重试中）不再触发告警**——否则一条永久失败的视频会每天重发同样
    的邮件。积压由日志体现；条目最终会被重试上限兜底为「放弃」并在当次告警一次。``pending_total``
    仍写入正文供参考。

    邮件正文附带具体报错明细（``write_errors`` 写入异常、``dropped_samples`` 已放弃条目的
    ``last_error``、``pending_samples`` 当前积压样本），各取前若干条，便于无需翻日志即可定位。
    """
    if not _truthy_env("ALERT_EMAIL_ON_FAILURE", default=True):
        return
    dropped_count = len(dropped_samples) if dropped_samples else 0
    had_failure = write_failed_count > 0 or media_failed_enqueued > 0 or dropped_count > 0
    if not had_failure:
        return
    lines = [
        "企业微信视频同步任务检测到失败或积压，请尽快检查。",
        "",
        f"时间窗(上海): {window_sh[0]} ~ {window_sh[1]}",
        f"目标多维表格 table_id: {bitable_table_id}",
        "",
        f"窗内候选视频: {videos_in_window}",
        f"扫描密文条数: {rows_scanned}",
        f"create_record 写入失败: {write_failed_count}",
        f"本轮媒体下载/上传失败入死信队列: {media_failed_enqueued}",
        f"死信队列当前积压(累计未成功): {pending_total}",
        f"死信重投统计: {json.dumps(pending_drain_stats, ensure_ascii=False)}",
    ]

    # 具体报错明细：各取前 MAX_DETAIL 条，单条 error 截断，避免邮件过大
    MAX_DETAIL = 10
    ERR_CLIP = 500
    if dropped_samples:
        shown = dropped_samples[:MAX_DETAIL]
        lines.append("")
        lines.append(
            f"== ⚠ 已放弃·永久丢失（重试超过上限，前 {len(shown)}/{len(dropped_samples)} 条）=="
        )
        for e in shown:
            lines.append(
                f"- msgid={e.get('msgid')} attempts={e.get('attempts')}: "
                f"{str(e.get('last_error'))[:ERR_CLIP]}"
            )
    if write_errors:
        shown = write_errors[:MAX_DETAIL]
        lines.append("")
        lines.append(f"== create_record 写入失败明细（前 {len(shown)}/{len(write_errors)} 条）==")
        for e in shown:
            lines.append(
                f"- msgid={e.get('msgid')} seq={e.get('seq')}: {str(e.get('error'))[:ERR_CLIP]}"
            )
    if pending_samples:
        shown = pending_samples[:MAX_DETAIL]
        lines.append("")
        lines.append(f"== 死信队列积压明细（前 {len(shown)}/{len(pending_samples)} 条）==")
        for e in shown:
            lines.append(
                f"- msgid={e.get('msgid')} attempts={e.get('attempts')}: "
                f"{str(e.get('last_error'))[:ERR_CLIP]}"
            )

    lines += [
        "",
        f"状态文件: {state_file}",
        "",
        "排查建议:",
        "- 查看 logs/wecom_video_sync.log 或 journalctl -u wecom-video-sync-feishu.service",
        "- 写入失败多为飞书权限/限频；媒体失败多为企微 GetMediaData 网络或 upload_part 502",
        "- 死信队列会在下轮运行开头自动重投；持续积压需人工介入",
    ]
    subject = (
        f"同步失败告警: 写入失败 {write_failed_count} / 放弃 {dropped_count} / 积压 {pending_total}"
    )
    send_email_alert(subject, "\n".join(lines))


def run_video_feishu_sync(
    *,
    dry_run: bool,
    state_path: Path | None,
    max_batches: int,
    bitable_app_token: str,
    bitable_table_id: str,
    feishu_app_id: str,
    feishu_app_secret: str,
    wecom_cfg: WecomMsgauditConfig,
    start_seq_override: int | None = None,
    max_videos: int | None = None,
    print_bitable_fields: bool = False,
    window_start_iso: str | None = None,
    window_end_iso: str | None = None,
    filter_room_id: str | None = None,
    filter_room_ids_csv: str | None = None,
    only_group_chat: bool = False,
    only_external_group_chat: bool = False,
    no_save_state: bool = False,
    strict_state_update: bool = True,
) -> int:
    """
    视频同步主入口：企业微信会话存档 → 飞书多维表格。

    Parameters
    ----------
    dry_run
        为 True 时只扫描并打印候选视频（最多 20 条预览），不写飞书、不更新 seq。
    state_path
        seq 状态 JSON 路径；默认见 ``_default_state_path()``。
    max_batches
        GetChatData 最大批次数，每批最多 1000 条密文；存档量大时需调大或改为扫到无数据为止。
    bitable_app_token, bitable_table_id
        飞书多维表格目标表。
    start_seq_override
        覆盖状态文件中的 ``last_seq``（回填/试跑用）。
    max_videos
        限制本批写入条数；与 ``strict_state_update`` 联用时截断不会推进 seq。
    window_start_iso, window_end_iso
        闭区间时间窗（上海时区）；日脚本传入「昨/今 SCHED_HOUR:00」。
    filter_room_id / filter_room_ids_csv
        仅同步指定 roomid；未指定时可用 ``WECOM_ROOM_NAME_MAP_FILE`` 的 key 作白名单。
    only_group_chat
        跳过无 roomid 的消息（私聊）。
    only_external_group_chat
        仅保留 externalcontact/groupchat/get 可识别的外部群。
    no_save_state
        不写状态文件（测试用）。
    strict_state_update
        默认 True：写入失败或 max_videos 截断时不推进 ``last_seq``，避免漏数据。

    Returns
    -------
    int
        进程退出码，0 表示正常结束（单条写入失败可能仍返回 0，见 stderr JSON）。
    """
    # ----- 阶段 A：初始化 — 游标、时间窗、过滤条件、飞书/企微客户端 -----
    state_file = state_path or _default_state_path()
    state = _load_state(state_file)
    start_seq = int(state.get("last_seq", 0))
    env_start = os.environ.get("WECOM_VIDEO_SYNC_START_SEQ", "").strip()
    if start_seq_override is not None:
        start_seq = int(start_seq_override)
    elif env_start:
        start_seq = int(env_start)
    try:
        start_ms, end_ms, window_mode = resolve_sync_window_ms(
            window_start_iso=window_start_iso,
            window_end_iso=window_end_iso,
        )
    except ValueError as e:
        print(str(e), file=sys.stderr)
        return 1
    room_name_map_path = os.environ.get("WECOM_ROOM_NAME_MAP_FILE", "").strip()
    room_name_manual_map = _load_room_name_map(room_name_map_path)
    room_allowlist, room_allowlist_source, allowlist_err = _resolve_room_allowlist(
        filter_room_ids_csv=filter_room_ids_csv,
        filter_room_id_single=filter_room_id,
        room_manual_map=room_name_manual_map,
    )
    if allowlist_err:
        print(allowlist_err, file=sys.stderr)
        return 1
    room_name_map_overrides_api = not _truthy_env("WECOM_ROOM_NAME_MAP_USE_AS_FALLBACK_ONLY")
    sender_name_map_path = os.environ.get("WECOM_SENDER_NAME_MAP_FILE", "").strip()
    sender_name_manual_map = _load_sender_name_map(sender_name_map_path)
    fields_name = VideoSyncFieldNames.from_env()
    upload_video = os.environ.get("FEISHU_UPLOAD_VIDEO", "1").strip() not in ("0", "false", "no")
    dedup_by_msgid = os.environ.get("WECOM_VIDEO_SYNC_DEDUP_BY_MSGID", "1").strip().lower() not in (
        "0",
        "false",
        "no",
    )
    # 死信队列：上一轮下载/上传重试仍失败的视频，本轮开头重投（见 _drain_pending_media）
    pending_media_in: list[dict[str, Any]] = state.get("pending_media") or []
    # 死信重投上限：同一条重投超过该次数则放弃（drop），避免永久失败的视频每天重投并重复告警
    try:
        pending_max_attempts = int(
            os.environ.get("WECOM_VIDEO_SYNC_PENDING_MAX_ATTEMPTS", "10").strip() or "10"
        )
    except ValueError:
        pending_max_attempts = 10
    if pending_max_attempts < 1:
        pending_max_attempts = 1

    print(
        json.dumps(
            {
                "state_file": str(state_file.resolve()),
                "start_seq": start_seq,
                "pending_media_in": len(pending_media_in),
                "window_ms": [start_ms, end_ms],
                "window_shanghai": [
                    datetime.fromtimestamp(start_ms / 1000, TZ_SH).isoformat(),
                    datetime.fromtimestamp(end_ms / 1000, TZ_SH).isoformat(),
                ],
                "window_mode": window_mode,
                "room_allowlist": sorted(room_allowlist) if room_allowlist else None,
                "room_allowlist_source": room_allowlist_source,
                "room_allowlist_count": len(room_allowlist) if room_allowlist else 0,
                "room_name_map_overrides_decrypt_and_api": room_name_map_overrides_api,
                "only_group_chat": only_group_chat,
                "only_external_group_chat": only_external_group_chat,
                "effective_start_seq": start_seq,
                "dry_run": dry_run,
                "room_name_map_file": room_name_map_path or None,
                "room_name_map_entries": len(room_name_manual_map),
                "sender_name_map_file": sender_name_map_path or None,
                "sender_name_map_entries": len(sender_name_manual_map),
                "sender_filter": {
                    "only_customer_contact": os.environ.get(
                        "WECOM_VIDEO_SYNC_ONLY_CUSTOMER_CONTACT_SENDERS", ""
                    )
                    .strip()
                    .lower()
                    in ("1", "true", "yes"),
                    "skip_internal_via_api": os.environ.get(
                        "WECOM_VIDEO_SYNC_SKIP_INTERNAL_SENDERS", ""
                    )
                    .strip()
                    .lower()
                    in ("1", "true", "yes"),
                    "unknown_policy": _unknown_sender_policy_from_env(),
                    "skip_sender_suffixes": list(_skip_sender_suffixes_from_env()),
                    "skip_sender_id_count": len(_skip_sender_ids_from_env()),
                },
            },
            ensure_ascii=False,
        )
    )

    f_tokens = FeishuTenantTokenProvider(feishu_app_id, feishu_app_secret)
    bitable = FeishuBitableClient(f_tokens)

    # 是否通过企微 HTTPS API 补全群名、发送者展示名（与 C SDK 解密体互补）
    fetch_group_name = os.environ.get("WECOM_FETCH_GROUP_NAME_FOR_VIDEO_SYNC", "1").strip().lower() not in (
        "0",
        "false",
        "no",
    )
    fetch_sender_name = os.environ.get("WECOM_RESOLVE_SENDER_NAME", "1").strip().lower() not in (
        "0",
        "false",
        "no",
    )
    skip_internal_via_api = os.environ.get("WECOM_VIDEO_SYNC_SKIP_INTERNAL_SENDERS", "").strip().lower() in (
        "1",
        "true",
        "yes",
    )
    only_customer_contact = os.environ.get(
        "WECOM_VIDEO_SYNC_ONLY_CUSTOMER_CONTACT_SENDERS", ""
    ).strip().lower() in ("1", "true", "yes")
    skip_sender_ids_f = _skip_sender_ids_from_env()
    skip_sender_suffixes_t = _skip_sender_suffixes_from_env()
    unknown_sender_policy = _unknown_sender_policy_from_env()
    room_name_cache: dict[str, str] = {}
    external_group_cache: dict[str, bool] = {}
    sender_display_cache: dict[str, str] = {}
    group_member_display_maps: dict[str, dict[str, ExternalGroupMemberProfile]] = {}
    sender_identity_cache: dict[str, str] = {}
    sender_filter_skips: dict[str, int] = {}
    http_audit: MsgauditHttpClient | None = None
    if (
        fetch_group_name
        or fetch_sender_name
        or skip_internal_via_api
        or only_customer_contact
        or only_external_group_chat
    ):
        we_audit_tokens = AccessTokenProvider(wecom_cfg.corp_id, wecom_cfg.msgaudit_secret)
        # 客户联系接口（externalcontact/*）建议使用自建应用 secret 对应 token。
        # 未配置时回退到会话存档 token（可能触发 48002）。
        app_secret = os.environ.get("WECOM_APP_SECRET", "").strip()
        customer_tokens = (
            AccessTokenProvider(wecom_cfg.corp_id, app_secret) if app_secret else None
        )
        http_audit = MsgauditHttpClient(
            we_audit_tokens,
            customer_token_provider=customer_tokens,
        )

    max_seen_seq = start_seq
    videos: list[tuple[int, dict[str, Any], str, str]] = []
    cur_seq = start_seq
    batches = 0
    rows_scanned = 0
    window_msgtype_counts: dict[str, int] = {}
    skipped_dedup = 0
    skipped_room_not_in_allowlist = 0
    skipped_not_group_chat = 0
    skipped_not_external_group_chat = 0
    write_failed_count = 0
    write_errors: list[dict[str, Any]] = []  # 收集 create_record 失败明细，供邮件告警携带具体报错

    debug_batch = os.environ.get("WECOM_VIDEO_SYNC_DEBUG", "").strip() in ("1", "true", "yes")

    # ----- 阶段 B：扫描 — GetChatData 按 seq 翻页，筛时间窗内视频（不下载媒体）-----
    # 注意：rows_scanned 为扫过的密文条数，多数 msgtime 可能不在时间窗内；videos_in_window 才是候选写入数。
    pending_still: list[dict[str, Any]] = list(pending_media_in)
    pending_dropped: list[dict[str, Any]] = []
    pending_drain_stats: dict[str, int] = {
        "pending_in": len(pending_media_in),
        "recovered": 0,
        "still_failed": len(pending_media_in),
        "dropped": 0,
    }
    with WeWorkFinanceSDK(wecom_cfg.corp_id, wecom_cfg.msgaudit_secret) as sdk:
        # ----- 阶段 B0：重投死信队列（上一轮失败的视频），独立于时间窗 -----
        if not dry_run and pending_media_in:
            pending_still, pending_drain_stats, pending_dropped = _drain_pending_media(
                sdk,
                bitable,
                pending_media_in,
                app_token=bitable_app_token,
                table_id=bitable_table_id,
                fields_name=fields_name,
                dedup_by_msgid=dedup_by_msgid,
                max_attempts=pending_max_attempts,
            )
            print(json.dumps({"pending_drain": pending_drain_stats}, ensure_ascii=False))

        while batches < max_batches:
            batches += 1
            prev_cur = cur_seq
            rows = sdk.get_chat_data(cur_seq, 1000)
            if not rows:
                break
            rows_scanned += len(rows)
            batch_max = max(int(r["seq"]) for r in rows)
            max_seen_seq = max(max_seen_seq, batch_max)

            if debug_batch and batches == 1:
                _debug_sample_batch(rows, start_ms, end_ms)

            for row in rows:
                dec = row.get("decrypted_chat_msg")
                if not isinstance(dec, dict):
                    continue
                mti = _msgtime_to_ms(dec.get("msgtime"))
                if mti is None:
                    continue
                if start_ms <= mti <= end_ms:
                    mt_key = (dec.get("msgtype") or "").strip().lower() or "(empty)"
                    window_msgtype_counts[mt_key] = window_msgtype_counts.get(mt_key, 0) + 1
                if mti < start_ms or mti > end_ms:
                    continue
                rid_chk, _ = _room_info(dec)
                if room_allowlist is not None:
                    if rid_chk not in room_allowlist:
                        skipped_room_not_in_allowlist += 1
                        continue
                if only_group_chat and not rid_chk:
                    skipped_not_group_chat += 1
                    continue
                if only_external_group_chat:
                    if not rid_chk:
                        skipped_not_external_group_chat += 1
                        continue
                    if not _is_external_group_chat(rid_chk, http_audit, external_group_cache):
                        skipped_not_external_group_chat += 1
                        continue
                sfi, media_kind = _extract_video_sync_sdkfileid(dec)
                if not sfi:
                    continue
                uid_from = str(dec.get("from") or "").strip()
                skip_s, s_reason = _should_skip_sender_by_policy(
                    uid_from,
                    http_audit,
                    skip_ids=skip_sender_ids_f,
                    suffixes=skip_sender_suffixes_t,
                    only_customer_contact=only_customer_contact,
                    use_api_internal=skip_internal_via_api,
                    unknown_mode=unknown_sender_policy,
                    identity_cache=sender_identity_cache,
                )
                if skip_s:
                    sender_filter_skips[s_reason or "sender_filter"] = (
                        sender_filter_skips.get(s_reason or "sender_filter", 0) + 1
                    )
                    continue
                videos.append((int(row["seq"]), dec, sfi, media_kind))

            # 下一页游标：取本批最大 seq；若与 prev_cur 相同则 +1，避免「卡在同一 seq」只扫一批就停。
            if batch_max > prev_cur:
                cur_seq = batch_max
            else:
                cur_seq = prev_cur + 1

        print(
            json.dumps(
                {
                    "videos_in_window": len(videos),
                    "new_last_seq": max_seen_seq,
                    "batches_scanned": batches,
                    "rows_scanned": rows_scanned,
                    "window_msgtype_counts": dict(
                        sorted(window_msgtype_counts.items(), key=lambda kv: (-kv[1], kv[0]))
                    ),
                    "hint": "videos_in_window 仅含 msgtype=video（及配置了 WECOM_VIDEO_SYNC_FILE_VIDEO_EXTS 时的 file）；"
                    "rows_scanned 为 seq 游标扫过的总条数，多数消息的 msgtime 可能不在当前时间窗内。"
                    + (
                        f" 已启用 room_allowlist（{len(room_allowlist)} 个 roomid，来源 {room_allowlist_source}），"
                        "仅统计白名单内群在时间窗内的视频。"
                        if room_allowlist
                        else ""
                    )
                    + (" 已启用 only_group_chat，不含私聊（无 roomid）。" if only_group_chat else "")
                    + (
                        " 已启用 only_external_group_chat，仅保留 externalcontact/groupchat/get 可识别的外部群。"
                        if only_external_group_chat
                        else ""
                    ),
                    "videos_skipped_room_allowlist": skipped_room_not_in_allowlist,
                    "videos_skipped_not_group_chat": skipped_not_group_chat,
                    "videos_skipped_not_external_group_chat": skipped_not_external_group_chat,
                    "sender_filter_skips": sender_filter_skips,
                },
                ensure_ascii=False,
            )
        )

        # dry_run：仅预览，不写飞书、不更新状态（在 with sdk 块内 return，不会进入阶段 C）
        if dry_run:
            for seq, dec, sfi, media_kind in videos[:20]:
                ri, rn = _room_id_name_for_sync(
                    dec,
                    http_audit,
                    room_name_cache,
                    room_name_manual_map,
                    fetch_via_api=fetch_group_name,
                    room_name_map_overrides_api=room_name_map_overrides_api,
                )
                ri_sd, _ = _room_info(dec)
                sd = _resolve_sender_display(
                    dec,
                    http_audit,
                    sender_display_cache,
                    sender_name_manual_map,
                    fetch_via_api=fetch_sender_name,
                    room_id=ri_sd,
                    group_member_maps=group_member_display_maps,
                )
                row: dict[str, Any] = {
                    "seq": seq,
                    "msgid": dec.get("msgid"),
                    "from": dec.get("from"),
                    "sender": sd,
                    "roomid": ri,
                    "room_name": rn,
                    "media_kind": media_kind,
                    "sdkfileid_prefix": sfi[:48] + "...",
                }
                if print_bitable_fields:
                    mti_w = _msgtime_to_ms(dec.get("msgtime")) or 0
                    msg_time_iso = datetime.fromtimestamp(mti_w / 1000, TZ_SH).isoformat()
                    uid = str(dec.get("from") or "").strip()
                    preview: dict[str, Any] = {
                        fields_name.msg_time: msg_time_iso,
                        fields_name.sender: sd,
                        fields_name.msg_id: str(dec.get("msgid", "")),
                        fields_name.room_id: ri,
                        fields_name.room_name: rn,
                        fields_name.video: "<dry-run：正式执行时此处为 [{\"file_token\": \"...\"}]>",
                    }
                    if fields_name.sender_id:
                        preview[fields_name.sender_id] = uid
                    if fields_name.note is not None:
                        preview[fields_name.note] = "<dry-run 无>"
                    row["bitable_fields_preview"] = preview
                print(json.dumps(row, ensure_ascii=False))
            if len(videos) > 20:
                print(f"... 另有 {len(videos) - 20} 条未列出")
            return 0

        if max_videos is not None and max_videos >= 0 and len(videos) > int(max_videos):
            print(
                json.dumps(
                    {
                        "warn": "本批因 --max-videos 仅写入前若干条；"
                        "同窗内其余视频不会随 seq 游标自动补写，确认后请去掉 --max-videos 再跑全量。",
                        "total_in_window": len(videos),
                        "will_write": int(max_videos),
                    },
                    ensure_ascii=False,
                ),
                file=sys.stderr,
            )

        to_write = videos if max_videos is None else videos[: max(0, int(max_videos))]
        truncated_by_max_videos = (
            max_videos is not None and max_videos >= 0 and len(videos) > int(max_videos)
        )

        created_msg_ids: set[str] = set()
        pending_new: list[dict[str, Any]] = []
        media_failed_enqueued = 0
        print(
            json.dumps(
                {
                    "write_phase": {
                        "to_write_count": len(to_write),
                        "dedup_by_msgid": dedup_by_msgid,
                        "msgid_column_name": fields_name.msg_id,
                        "sender_id_column_name": fields_name.sender_id,
                    }
                },
                ensure_ascii=False,
            )
        )

        # ----- 阶段 C：写入 — 去重、下载媒体、上传飞书、create_record -----
        # 外部群成员昵称批量预取，减少循环内 HTTP 次数。
        _preload_external_group_member_profiles(
            to_write,
            http_audit,
            group_member_display_maps,
            external_group_cache,
            fetch_via_api=fetch_sender_name,
        )

        for seq, dec, sdkfileid, media_kind in to_write:
            msgid = str(dec.get("msgid", ""))
            mti_w = _msgtime_to_ms(dec.get("msgtime"))
            if mti_w is None:
                mti_w = 0
            msg_time_iso = datetime.fromtimestamp(mti_w / 1000, TZ_SH).isoformat()
            room_id, room_name = _room_id_name_for_sync(
                dec,
                http_audit,
                room_name_cache,
                room_name_manual_map,
                fetch_via_api=fetch_group_name,
                room_name_map_overrides_api=room_name_map_overrides_api,
            )
            sender = _resolve_sender_display(
                dec,
                http_audit,
                sender_display_cache,
                sender_name_manual_map,
                fetch_via_api=fetch_sender_name,
                room_id=room_id,
                group_member_maps=group_member_display_maps,
            )
            sender_id = str(dec.get("from") or "").strip()
            note_parts: list[str] = []

            if dedup_by_msgid and msgid:
                if msgid in created_msg_ids:
                    skipped_dedup += 1
                    print(
                        json.dumps(
                            {
                                "ok": True,
                                "skipped": "dedup",
                                "reason": "duplicate_in_batch",
                                "msgid": msgid,
                                "seq": seq,
                            },
                            ensure_ascii=False,
                        )
                    )
                    continue
                try:
                    if bitable.record_exists_with_text_field_is(
                        bitable_app_token, bitable_table_id, fields_name.msg_id, msgid
                    ):
                        skipped_dedup += 1
                        print(
                            json.dumps(
                                {
                                    "ok": True,
                                    "skipped": "dedup",
                                    "reason": "already_in_bitable",
                                    "msgid": msgid,
                                    "seq": seq,
                                },
                                ensure_ascii=False,
                            )
                        )
                        continue
                except Exception as e:
                    print(
                        json.dumps(
                            {
                                "warn": "dedup_search_failed",
                                "msgid": msgid,
                                "error": str(e),
                                "hint": "将继续尝试写入；若飞书权限不足请开通 records/search 所需权限或设置 WECOM_VIDEO_SYNC_DEDUP_BY_MSGID=0",
                            },
                            ensure_ascii=False,
                        ),
                        file=sys.stderr,
                    )

            file_token: str | None = None
            if upload_video:
                try:
                    blob = sdk.get_media_data(sdkfileid)
                except Exception as e:
                    note_parts.append(f"下载媒体失败: {e}")
                    blob = b""

                if blob:
                    try:
                        fn = _sync_media_filename(msgid, dec, media_kind)
                        file_token = bitable.upload_bitable_media(bitable_app_token, fn, blob)
                    except Exception as e:
                        note_parts.append(f"上传飞书失败: {e}")
            else:
                note_parts.append("FEISHU_UPLOAD_VIDEO=0，跳过媒体下载与上传")

            # 需要附件但 retry 后仍下载/上传失败：不写"残行"，投入死信队列，下一轮开头重投。
            # （否则记录写进表却无视频，seq 推进后被时间窗排除，视频永久丢失。）
            if upload_video and not file_token:
                pending_new.append(
                    {
                        "msgid": msgid,
                        "sdkfileid": sdkfileid,
                        "media_kind": media_kind,
                        "filename": _sync_media_filename(msgid, dec, media_kind),
                        "msg_time_iso": msg_time_iso,
                        "sender": sender,
                        "sender_id": sender_id,
                        "room_id": room_id,
                        "room_name": room_name,
                        "first_failed_at": datetime.now(TZ_SH).isoformat(),
                        "attempts": 1,
                        "last_error": "; ".join(note_parts) or "media unavailable",
                    }
                )
                media_failed_enqueued += 1
                print(
                    json.dumps(
                        {
                            "warn": "media_enqueued_pending",
                            "msgid": msgid,
                            "seq": seq,
                            "error": "; ".join(note_parts),
                        },
                        ensure_ascii=False,
                    ),
                    file=sys.stderr,
                )
                continue

            fields: dict[str, Any] = {
                fields_name.msg_time: msg_time_iso,
                fields_name.sender: sender,
                fields_name.msg_id: msgid,
                fields_name.room_id: room_id,
                fields_name.room_name: room_name,
            }
            if fields_name.sender_id:
                fields[fields_name.sender_id] = sender_id
            if file_token:
                fields[fields_name.video] = [{"file_token": file_token}]
            elif fields_name.note is not None:
                note = "; ".join(note_parts) if note_parts else ""
                if sdkfileid:
                    suf = f"sdkfileid={sdkfileid[:200]}"
                    note = f"{note}; {suf}".strip("; ").strip() if note else suf
                if not note:
                    note = "无附件"
                fields[fields_name.note] = note
            elif note_parts:
                print(
                    json.dumps(
                        {"warn": "无视频且无备注列", "msgid": msgid, "detail": "; ".join(note_parts)},
                        ensure_ascii=False,
                    ),
                    file=sys.stderr,
                )

            if print_bitable_fields:
                print(
                    json.dumps(
                        {
                            "bitable_fields": _sanitize_fields_for_log(fields, fields_name.video),
                            "msgid": msgid,
                            "seq": seq,
                        },
                        ensure_ascii=False,
                    )
                )

            try:
                bitable.create_record(bitable_app_token, bitable_table_id, fields)
                print(json.dumps({"ok": True, "msgid": msgid, "seq": seq}, ensure_ascii=False))
                if msgid:
                    created_msg_ids.add(msgid)
            except Exception as e:
                write_failed_count += 1
                write_errors.append({"msgid": msgid, "seq": seq, "error": str(e)})
                print(
                    json.dumps({"ok": False, "msgid": msgid, "error": str(e)}, ensure_ascii=False),
                    file=sys.stderr,
                )

        print(
            json.dumps(
                {
                    "write_phase_summary": {
                        "skipped_dedup_by_msgid": skipped_dedup,
                        "dedup_enabled": dedup_by_msgid,
                    }
                },
                ensure_ascii=False,
            )
        )

    # ----- 阶段 D：持久化 seq 游标与死信队列 -----
    # 合并 pending：drain 后仍失败的 + 本轮新投递的（按 msgid 去重，新条目覆盖旧条目）。
    combined_pending: dict[str, dict[str, Any]] = {}
    for e in pending_still:
        mk = str(e.get("msgid") or "")
        if mk:
            combined_pending[mk] = e
    for e in pending_new:
        mk = str(e.get("msgid") or "")
        if mk:
            combined_pending[mk] = e
    new_pending = list(combined_pending.values())

    # seq 推进策略不变：严格模式下 create_record 失败或 --max-videos 截断时不推进 seq。
    # 注意：媒体下载/上传失败不再阻塞 seq——它们已入死信队列、由 drain 独立重投，与时间窗无关。
    advance_seq = True
    state_skip_reasons: list[str] = []
    if strict_state_update:
        if write_failed_count > 0:
            advance_seq = False
            state_skip_reasons.append("write_failed")
        if truncated_by_max_videos:
            advance_seq = False
            state_skip_reasons.append("max_videos_truncated")

    # 状态文件始终写入（以持久化 pending 死信队列），仅 --no-save-state 时完全不写（测试用）。
    file_written = not no_save_state
    if file_written:
        if advance_seq:
            state["last_seq"] = max_seen_seq
        state["last_run_at"] = datetime.now(TZ_SH).isoformat()
        state["pending_media"] = new_pending
        _save_state(state_file, state)
    else:
        state_skip_reasons.append("no_save_state")

    print(
        json.dumps(
            {
                "state_update": {
                    "saved": file_written,
                    "seq_advanced": file_written and advance_seq,
                    "strict_state_update": strict_state_update,
                    "no_save_state": no_save_state,
                    "write_failed_count": write_failed_count,
                    "media_failed_enqueued": media_failed_enqueued,
                    "truncated_by_max_videos": truncated_by_max_videos,
                    "skip_reasons": state_skip_reasons,
                    "next_last_seq": max_seen_seq,
                    "pending_media_count": len(new_pending),
                    "pending_drain": pending_drain_stats,
                    "state_file": str(state_file.resolve()),
                }
            },
            ensure_ascii=False,
        )
    )

    # 失败/积压时发邮件告警（成功且无积压则不发；崩溃类异常由 main.py 顶层无条件告警）
    _maybe_send_failure_alert(
        write_failed_count=write_failed_count,
        media_failed_enqueued=media_failed_enqueued,
        pending_total=len(new_pending),
        pending_drain_stats=pending_drain_stats,
        videos_in_window=len(videos),
        rows_scanned=rows_scanned,
        window_sh=(
            datetime.fromtimestamp(start_ms / 1000, TZ_SH).isoformat(),
            datetime.fromtimestamp(end_ms / 1000, TZ_SH).isoformat(),
        ),
        state_file=str(state_file.resolve()),
        bitable_table_id=bitable_table_id,
        write_errors=write_errors,
        pending_samples=new_pending,
        dropped_samples=pending_dropped,
    )
    return 0


def _list_all_field_names(bitable: FeishuBitableClient, app_token: str, table_id: str) -> set[str]:
    names: set[str] = set()
    page_token: str | None = None
    while True:
        raw = bitable.list_fields(app_token, table_id, page_size=100, page_token=page_token)
        data = raw.get("data") or {}
        for it in data.get("items") or []:
            fn = it.get("field_name")
            if fn is not None and str(fn).strip():
                names.add(str(fn).strip())
        if not data.get("has_more"):
            break
        page_token = data.get("page_token")
        if not page_token:
            break
    return names


def ensure_bitable_fields_for_video_sync(
    bitable: FeishuBitableClient,
    app_token: str,
    table_id: str,
    *,
    dry_run: bool = False,
) -> int:
    """
    在目标数据表中创建「视频同步」所需列（与 VideoSyncFieldNames 默认/env 一致）。
    已存在的同名字段会跳过；不会删除或修改已有字段。
    """
    names = VideoSyncFieldNames.from_env()
    existing = _list_all_field_names(bitable, app_token, table_id)

    text_fields: list[str] = [names.msg_time, names.sender]
    if names.sender_id:
        text_fields.append(names.sender_id)
    text_fields.extend([names.msg_id, names.room_id, names.room_name])
    if names.note:
        text_fields.append(names.note)

    plan: list[tuple[str, str]] = []
    for fn in text_fields:
        if fn and fn not in existing:
            plan.append((fn, "text"))
    if names.video and names.video not in existing:
        plan.append((names.video, "attachment"))

    if dry_run:
        print(
            json.dumps(
                {"existing_field_names": sorted(existing), "would_create": [{"name": n, "kind": k} for n, k in plan]},
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    for fn, kind in plan:
        try:
            if kind == "text":
                bitable.create_text_field(app_token, table_id, fn)
            else:
                bitable.create_attachment_field(app_token, table_id, fn)
            print(json.dumps({"ok": True, "created": fn, "kind": kind}, ensure_ascii=False))
        except Exception as e:
            print(json.dumps({"ok": False, "field": fn, "error": str(e)}, ensure_ascii=False), file=sys.stderr)
            return 1

    if not plan:
        print(json.dumps({"ok": True, "message": "所需字段已存在，未创建新列"}, ensure_ascii=False))
    return 0
