"""
企业微信会话存档增量采集、媒体文件永久留底、短时间窗图文/视频合并与撤回联动处理。

复用现有 wecom_msgaudit 包的能力：
- finance_sdk.WeWorkFinanceSDK (get_chat_data / get_media_data)
- keyword_watch.extract_message_text / GroupSenderResolver
- video_feishu_sync._msgtime_to_ms / _room_info
"""

from __future__ import annotations

import hashlib
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Callable
from zoneinfo import ZoneInfo

from member_points.engine import PointsEngine
from member_points.matcher import evaluate_message_against_templates
from member_points.models import (
    ACTION_REQUIRED_MEDIA_TYPES,
    ActionType,
    MediaItem,
    RawMessage,
    RoomConfig,
)
from member_points.repository import PointsRepository
from wecom_msgaudit.keyword_watch import extract_message_text
from wecom_msgaudit.video_feishu_sync import _msgtime_to_ms, _room_info

TZ_SH = ZoneInfo("Asia/Shanghai")

CURSOR_WECOM_SEQ = "wecom_member_points_seq"
MEDIA_RETENTION_DAYS = 14

# (room_id, sender_id) -> (wx_name, group_nickname)
SenderResolverFn = Callable[[str, str], tuple[str, str]]
# (room_id, sender_id) -> bool (True 表示内部员工/助教/机器人，不计入家长积分)
InternalSenderCheckFn = Callable[[str, str], bool]
# sdkfileid -> bytes
MediaDownloaderFn = Callable[[str], bytes]


class WecomGroupDirectory:
    """
    按群一次拉取并缓存外部群成员名册（externalcontact/groupchat/get need_name=1）：
    - 同时拿到所有群成员的 (wx_name, group_nickname) 与官方身份类型 (type=1 企业内部员工, type=2 外部联系人家长)；
    - 结合本地人员清单 (docs/所有人员清单.tsv) 与环境变量黑名单，精准过滤老师/助教群发海报与通知，且大幅减少 HTTP 请求数。
    """

    def __init__(
        self,
        http: Any,
        *,
        staff_tsv_path: Path | None = None,
        skip_sender_ids: set[str] | None = None,
        skip_sender_suffixes: tuple[str, ...] = ("laos", "laoshi", "zhushou"),
    ) -> None:
        self._http = http
        self._room_members: dict[str, dict[str, tuple[str, str, int]]] = {}
        self._fallback_names: dict[str, str] = {}
        self._fallback_roles: dict[str, str] = {}
        self._known_internal: set[str] = set(skip_sender_ids or set())
        self._skip_suffixes = tuple(s.lower() for s in skip_sender_suffixes if s)

        if staff_tsv_path and staff_tsv_path.is_file():
            for raw in staff_tsv_path.read_text(encoding="utf-8").splitlines():
                parts = raw.strip().split("\t")
                if len(parts) >= 3 and parts[2].strip().lower() == "internal":
                    self._known_internal.add(parts[0].strip())

    def _ensure_room_loaded(self, room_id: str) -> None:
        rid = (room_id or "").strip()
        if not rid or rid in self._room_members:
            return
        d = self._http._post_json_any(
            "/cgi-bin/externalcontact/groupchat/get",
            {"chat_id": rid, "need_name": 1},
            use_customer_api=True,
        )
        mapping: dict[str, tuple[str, str, int]] = {}
        if d.get("errcode", 0) == 0:
            gc = d.get("group_chat")
            if isinstance(gc, dict):
                for m in gc.get("member_list") or []:
                    if not isinstance(m, dict):
                        continue
                    uid = str(m.get("userid") or "").strip()
                    if not uid:
                        continue
                    wx_name = str(m.get("name") or "").strip()
                    group_nick = str(m.get("group_nickname") or "").strip()
                    mtype = int(m.get("type") or 0)
                    mapping[uid] = (wx_name, group_nick, mtype)
        self._room_members[rid] = mapping

    def is_internal(self, room_id: str, sender_id: str) -> bool:
        uid = (sender_id or "").strip()
        if not uid:
            return False
        low = uid.lower()
        if low.startswith("wb") or uid in self._known_internal:
            return True
        if any(low.endswith(suf) for suf in self._skip_suffixes):
            return True

        self._ensure_room_loaded(room_id)
        info = self._room_members.get(room_id, {}).get(uid)
        if info is not None:
            # 企微官方定义：type=1 企业成员，type=2 外部联系人
            if info[2] == 1:
                self._known_internal.add(uid)
                return True
            if info[2] == 2:
                return False

        if uid not in self._fallback_roles:
            self._fallback_roles[uid] = self._http.probe_sender_identity(uid)
        role = self._fallback_roles[uid]
        if role == "internal":
            self._known_internal.add(uid)
            return True
        if role == "external":
            return False
        # 既不在外部联系人名册，也非 wm/wo 外部账号前缀（如已离群的内部工号/手机号账号）
        return not (uid.startswith("wm") or uid.startswith("wo"))

    def resolve_sender(self, room_id: str, sender_id: str) -> tuple[str, str]:
        uid = (sender_id or "").strip()
        if not uid:
            return ("", "")
        self._ensure_room_loaded(room_id)
        info = self._room_members.get(room_id, {}).get(uid)
        if info is not None and (info[0] or info[1]):
            return (info[0], info[1])
        if uid not in self._fallback_names:
            self._fallback_names[uid] = self._http.resolve_sender_display_name(uid)
        return (self._fallback_names[uid], "")

_ALLOWED_MEDIA_FILE_EXTS = frozenset(
    {"jpg", "jpeg", "png", "webp", "gif", "heic", "mp4", "mov", "m4v", "webm"}
)


class LocalMediaArchiver:
    """
    将企微会话存档中的打卡截图按日期目录与 MD5 去重落盘，并支持定期自动清理（默认保留 14 天）。
    依据业务确认（文档评论）：
    - 说题打卡（大视频）与每日一识不需要保存媒体文件（说题视频直接用企微解密明文中的 md5sum/sdkfileid 计数，免下载提速百倍）；
    - 仅直播分享与直播心得的截图需要下载展示，两周自动清理过期缓存即可。
    """

    def __init__(
        self,
        base_dir: Path,
        downloader: MediaDownloaderFn | None = None,
        *,
        archive_videos: bool = False,
        retention_days: int = MEDIA_RETENTION_DAYS,
    ) -> None:
        self.base_dir = base_dir
        self.downloader = downloader
        self.archive_videos = archive_videos
        self.retention_days = retention_days

    def archive_media(self, item: MediaItem, biz_date: date) -> MediaItem:
        if item.media_type == "video" and not self.archive_videos:
            # 仅保留元数据用于说题视频个数去重统计，不拉取大视频二进制流
            return item
        if not item.sdkfileid and not item.archive_path:
            return item

        rel_dir = Path(f"{biz_date.year:04d}/{biz_date.month:02d}/{biz_date.day:02d}")
        # 若解密 JSON 已带 md5sum 且本地已归档同文件，直接复用免重复下载大视频
        if item.md5 and item.ext:
            clean_ext = item.ext.lstrip(".").lower()
            candidate_rel = rel_dir / f"{item.md5}.{clean_ext}"
            candidate_full = self.base_dir / candidate_rel
            if candidate_full.is_file():
                item.ext = clean_ext
                item.size = item.size or candidate_full.stat().st_size
                if not item.file_name:
                    item.file_name = f"{item.media_type}_{item.md5[:10]}.{clean_ext}"
                item.archive_path = candidate_rel.as_posix()
                return item

        if self.downloader is None or not item.sdkfileid:
            return item

        content = self.downloader(item.sdkfileid)
        if not content:
            return item

        digest = hashlib.md5(content).hexdigest()
        ext = (item.ext or self._guess_ext(content, item.media_type)).lstrip(".").lower()
        rel_path = rel_dir / f"{digest}.{ext}"
        full_path = self.base_dir / rel_path
        full_path.parent.mkdir(parents=True, exist_ok=True)
        if not full_path.exists():
            full_path.write_bytes(content)

        item.md5 = digest
        item.ext = ext
        item.size = len(content)
        if not item.file_name:
            item.file_name = f"{item.media_type}_{digest[:10]}.{ext}"
        item.archive_path = rel_path.as_posix()
        return item

    def read_archived_bytes(self, item: MediaItem) -> bytes | None:
        if item.media_type == "video" and not self.archive_videos:
            return None
        if item.archive_path:
            full = self.base_dir / item.archive_path
            if full.is_file():
                return full.read_bytes()
        if self.downloader is not None and item.sdkfileid:
            return self.downloader(item.sdkfileid)
        return None

    def cleanup_expired_media(self, *, today: date | None = None) -> int:
        """自动清理超过 retention_days（默认14天/两周）的历史本地图片缓存目录。"""
        if not self.base_dir.is_dir() or self.retention_days <= 0:
            return 0
        import shutil

        cutoff = (today or datetime.now(TZ_SH).date()) - timedelta(days=self.retention_days)
        removed_files = 0
        for year_dir in self.base_dir.iterdir():
            if not year_dir.is_dir() or not year_dir.name.isdigit():
                continue
            for month_dir in year_dir.iterdir():
                if not month_dir.is_dir() or not month_dir.name.isdigit():
                    continue
                for day_dir in month_dir.iterdir():
                    if not day_dir.is_dir() or not day_dir.name.isdigit():
                        continue
                    try:
                        folder_date = date(int(year_dir.name), int(month_dir.name), int(day_dir.name))
                    except ValueError:
                        continue
                    if folder_date < cutoff:
                        removed_files += sum(1 for f in day_dir.glob("*") if f.is_file())
                        shutil.rmtree(day_dir, ignore_errors=True)
        return removed_files

    @staticmethod
    def _guess_ext(data: bytes, media_type: str) -> str:
        if data.startswith(b"\xff\xd8\xff"):
            return "jpg"
        if data.startswith(b"\x89PNG\r\n\x1a\n"):
            return "png"
        if data.startswith(b"GIF8"):
            return "gif"
        if len(data) > 12 and data[4:8] == b"ftyp":
            return "mp4"
        return "mp4" if media_type == "video" else "jpg"


def extract_media_items_from_decrypted(dec: dict[str, Any]) -> list[MediaItem]:
    """
    从企微解密消息 JSON 中提取图片/视频/媒体文件元数据（自动忽略 emotion 聊天表情包）。
    支持 text/image/video/file 以及 mixed 图文混合消息。
    """
    msgtype = str(dec.get("msgtype") or "").strip().lower()
    items: list[MediaItem] = []

    if msgtype == "emotion":
        return items

    if msgtype in ("image", "video"):
        body = dec.get(msgtype)
        if isinstance(body, dict) and body.get("sdkfileid"):
            default_ext = "jpg" if msgtype == "image" else "mp4"
            items.append(
                MediaItem(
                    sdkfileid=str(body["sdkfileid"]),
                    media_type=msgtype,
                    md5=str(body.get("md5sum") or ""),
                    ext=str(body.get("fileext") or default_ext).lstrip(".").lower(),
                    size=int(body.get("filesize") or 0),
                )
            )
        return items

    if msgtype == "file":
        body = dec.get("file")
        if isinstance(body, dict) and body.get("sdkfileid"):
            ext = str(body.get("fileext") or "").strip().lstrip(".").lower()
            if ext in _ALLOWED_MEDIA_FILE_EXTS:
                mtype = "video" if ext in ("mp4", "mov", "m4v", "webm") else "image"
                items.append(
                    MediaItem(
                        sdkfileid=str(body["sdkfileid"]),
                        media_type=mtype,
                        md5=str(body.get("md5sum") or ""),
                        ext=ext,
                        size=int(body.get("filesize") or 0),
                        file_name=str(body.get("filename") or ""),
                    )
                )
        return items

    if msgtype == "mixed":
        mixed = dec.get("mixed")
        raw_list = mixed.get("item") if isinstance(mixed, dict) else None
        if isinstance(raw_list, list):
            import json

            for sub in raw_list:
                if not isinstance(sub, dict):
                    continue
                stype = str(sub.get("type") or "").strip().lower()
                if stype not in ("image", "video"):
                    continue
                content = sub.get("content")
                if isinstance(content, str) and content.strip().startswith("{"):
                    try:
                        content = json.loads(content)
                    except Exception:
                        content = None
                if isinstance(content, dict) and content.get("sdkfileid"):
                    default_ext = "jpg" if stype == "image" else "mp4"
                    items.append(
                        MediaItem(
                            sdkfileid=str(content["sdkfileid"]),
                            media_type=stype,
                            md5=str(content.get("md5sum") or ""),
                            ext=str(content.get("fileext") or default_ext).lstrip(".").lower(),
                            size=int(content.get("filesize") or 0),
                        )
                    )
    return items


class ArchiveIngestor:
    """
    会话存档消息入库与打卡识别流水线：
    1. 仅消费已激活打卡群 (wecom_rooms) 的消息，跳过内部员工号/机器人；
    2. 媒体文件通过 LocalMediaArchiver 永久归档；
    3. 支持短时间窗（默认 180 秒）同群同家长“文字 + 图片/视频”双向自动合并；
    4. 支持 revoke 消息撤回自动联动扣减与顺位递补。
    """

    def __init__(
        self,
        *,
        repo: PointsRepository,
        engine: PointsEngine,
        archiver: LocalMediaArchiver | None = None,
        resolve_sender: SenderResolverFn | None = None,
        is_internal_sender: InternalSenderCheckFn | None = None,
        merge_window_seconds: int = 180,
    ) -> None:
        self.repo = repo
        self.engine = engine
        self.archiver = archiver
        self.resolve_sender = resolve_sender
        self.is_internal_sender = is_internal_sender
        self.merge_window = timedelta(seconds=max(0, merge_window_seconds))

    def ingest_sdk_batches(
        self,
        sdk: Any,
        *,
        start_seq: int | None = None,
        max_batches: int = 200,
        batch_limit: int = 1000,
        dry_run: bool = False,
        reference_date: date | None = None,
    ) -> dict[str, int]:
        """从企微 WeWorkFinanceSDK 按游标增量拉取并处理。"""
        cur_seq, _ = self.repo.get_cursor(CURSOR_WECOM_SEQ)
        if start_seq is not None:
            cur_seq = int(start_seq)

        max_seen_seq = cur_seq
        stats = {
            "batches": 0,
            "rows_scanned": 0,
            "room_messages": 0,
            "checkins_created_or_updated": 0,
            "media_merged": 0,
            "revokes_handled": 0,
            "skipped_internal": 0,
            "recovered_raw_messages": 0,
            "last_seq": cur_seq,
        }

        if not dry_run:
            active_rooms = self.repo.get_active_rooms()
            for raw_msg in self.repo.list_unfinished_raw_messages():
                room = active_rooms.get(raw_msg.room_id)
                if room is None:
                    continue
                result = self.process_raw_message(raw_msg, room, recover=True, reference_date=reference_date)
                if result:
                    stats[result] += 1
                stats["recovered_raw_messages"] += 1

        while stats["batches"] < max_batches:
            stats["batches"] += 1
            prev_seq = cur_seq
            rows = sdk.get_chat_data(cur_seq, batch_limit)
            if not rows:
                break
            stats["rows_scanned"] += len(rows)
            batch_max = max(int(r["seq"]) for r in rows)
            max_seen_seq = max(max_seen_seq, batch_max)

            if not dry_run:
                batch_res = self.process_decrypted_rows(
                    rows, reference_date=reference_date
                )
                for k in (
                    "room_messages",
                    "checkins_created_or_updated",
                    "media_merged",
                    "revokes_handled",
                    "skipped_internal",
                ):
                    stats[k] += batch_res[k]

            cur_seq = batch_max if batch_max > prev_seq else (prev_seq + 1)

        stats["last_seq"] = max_seen_seq
        if not dry_run and max_seen_seq > 0:
            self.repo.save_cursor(
                CURSOR_WECOM_SEQ, max_seen_seq, datetime.now(TZ_SH)
            )
        return stats

    def process_decrypted_rows(
        self,
        rows: list[dict[str, Any]],
        *,
        reference_date: date | None = None,
    ) -> dict[str, int]:
        """
        处理一批已解密的企微消息列表（每项含 seq 与 decrypted_chat_msg）。
        幂等安全：重复传入相同 msgid 自动跳过。
        """
        active_rooms = self.repo.get_active_rooms()
        counts = {
            "room_messages": 0,
            "checkins_created_or_updated": 0,
            "media_merged": 0,
            "revokes_handled": 0,
            "skipped_internal": 0,
        }

        for row in rows:
            seq = int(row.get("seq") or 0)
            dec = row.get("decrypted_chat_msg")
            if not isinstance(dec, dict):
                continue

            msgid = str(dec.get("msgid") or "").strip()
            if not msgid:
                continue
            existing = self.repo.get_raw_message(msgid)
            if existing is not None:
                if existing.process_status != "pending":
                    if existing.process_status not in ("matched", "merged_media"):
                        continue
                    if self.repo.get_checkin_by_message(msgid) is not None:
                        continue
                room = active_rooms.get(existing.room_id)
                if room is None:
                    continue
                result = self.process_raw_message(existing, room, recover=True, reference_date=reference_date)
            else:
                room_id, dec_room_name = _room_info(dec)
                if not room_id or room_id not in active_rooms:
                    continue
                room = active_rooms[room_id]

                sender_id = str(dec.get("from") or "").strip()
                if sender_id and self.is_internal_sender and self.is_internal_sender(room_id, sender_id):
                    counts["skipped_internal"] += 1
                    continue

                mt_ms = _msgtime_to_ms(dec.get("msgtime"))
                msg_dt = (
                    datetime.fromtimestamp(mt_ms / 1000.0, tz=TZ_SH)
                    if mt_ms is not None
                    else datetime.now(TZ_SH)
                )
                biz_date = msg_dt.astimezone(TZ_SH).date()
                msgtype = str(dec.get("msgtype") or "").strip().lower()
                wx_name, group_nick = ("", "")
                if self.resolve_sender and sender_id:
                    wx_name, group_nick = self.resolve_sender(room_id, sender_id)

                text = extract_message_text(dec) if msgtype != "revoke" else ""
                media_items = extract_media_items_from_decrypted(dec) if msgtype != "revoke" else []
                if self.archiver and media_items:
                    media_items = [self.archiver.archive_media(m, biz_date) for m in media_items]

                raw_msg = RawMessage(
                    msgid=msgid,
                    seq=seq,
                    room_id=room_id,
                    room_name=room.room_name or dec_room_name,
                    sender_id=sender_id,
                    sender_wx_name=wx_name,
                    sender_group_nick=group_nick,
                    msg_type=msgtype,
                    msg_time=msg_dt,
                    biz_date=biz_date,
                    text_content=text,
                    media_items=media_items,
                    raw_payload=dec,
                )
                result = self.process_raw_message(raw_msg, room, reference_date=reference_date)
            counts["room_messages"] += 1
            if result:
                counts[result] += 1

        return counts

    def process_raw_message(
        self,
        raw_msg: RawMessage,
        room: RoomConfig,
        *,
        recover: bool = False,
        reference_date: date | None = None,
    ) -> str | None:
        """先持久化原文，计分、审计、汇总及完成状态在同一事务内提交。"""
        if not recover:
            raw_msg.process_status = "pending"
            self.repo.save_raw_message(raw_msg)

        with self.repo.transaction():
            if recover:
                linked = self.repo.get_checkin_by_message(raw_msg.msgid)
                if linked is not None:
                    # 兼容旧版本已写明细、但尚未刷新汇总或完成状态的消息。
                    self.engine.recalculate_parent_summary(linked.parent_id, reference_date=reference_date)
                    merged_media = linked.primary_msgid != raw_msg.msgid and bool(raw_msg.media_items)
                    raw_msg.process_status = "merged_media" if merged_media else "matched"
                    self.repo.save_raw_message(raw_msg)
                    return "checkins_created_or_updated"

            if raw_msg.is_revoked:
                raw_msg.process_status = "ignored"
                self.repo.save_raw_message(raw_msg)
                return None

            if raw_msg.msg_type == "revoke":
                rev_body = raw_msg.raw_payload.get("revoke")
                pre_msgid = str(rev_body.get("pre_msgid") or "").strip() if isinstance(rev_body, dict) else ""
                affected = self.engine.handle_message_revoke(
                    target_msgid=pre_msgid,
                    revoke_msgid=raw_msg.msgid,
                    revoked_at=raw_msg.msg_time,
                    reference_date=reference_date,
                ) if pre_msgid else None
                raw_msg.process_status = "ignored"
                self.repo.save_raw_message(raw_msg)
                return "revokes_handled" if affected is not None else None

            parent, identity_unverified = self.engine.upsert_parent_from_message(raw_msg, room)
            text = raw_msg.text_content
            media_items = raw_msg.media_items
            msg_dt = raw_msg.msg_time
            target_rec = None

            # 同日 FIFO 配对，兼容延迟上传及客户端时间戳倒挂。
            if not identity_unverified:
                if not text and media_items:
                    media_types = {item.media_type for item in media_items}
                    target_rec = self.repo.find_unpaired_checkin_same_day(
                        room_id=room.room_id,
                        parent_id=parent.parent_id,
                        biz_date=raw_msg.biz_date,
                        need_media=True,
                        media_types=media_types,
                    )
                    if target_rec is None and self.merge_window.total_seconds() > 0:
                        allowed_actions = {
                            action
                            for action in ActionType.LABELS
                            if action not in ACTION_REQUIRED_MEDIA_TYPES
                            or ACTION_REQUIRED_MEDIA_TYPES[action] in media_types
                        }
                        target_rec = self.repo.find_recent_checkin_in_window(
                            room_id=room.room_id,
                            parent_id=parent.parent_id,
                            window_start=msg_dt - self.merge_window,
                            window_end=msg_dt + self.merge_window,
                            allowed_action_types=allowed_actions,
                        )
                elif text and not media_items:
                    waiting_media_rec = self.repo.find_unpaired_checkin_same_day(
                        room_id=room.room_id,
                        parent_id=parent.parent_id,
                        biz_date=raw_msg.biz_date,
                        need_media=False,
                    )
                    if waiting_media_rec is not None:
                        probe = evaluate_message_against_templates(
                            text=text,
                            has_media=False,
                            has_video=False,
                            room_type=room.room_type,
                            biz_date=raw_msg.biz_date,
                            templates=self.repo.list_active_templates(),
                        )
                        if probe.is_candidate:
                            required_type = ACTION_REQUIRED_MEDIA_TYPES.get(probe.action_type)
                            if required_type and not any(
                                item.media_type == required_type
                                for item in waiting_media_rec.media_attachments
                            ):
                                waiting_media_rec = self.repo.find_unpaired_checkin_same_day(
                                    room_id=room.room_id,
                                    parent_id=parent.parent_id,
                                    biz_date=raw_msg.biz_date,
                                    need_media=False,
                                    required_media_type=required_type,
                                )
                            target_rec = waiting_media_rec

            checkin = self.engine.evaluate_and_record_checkin(
                msg=raw_msg,
                room=room,
                parent=parent,
                identity_unverified=identity_unverified,
                related_msgids=[raw_msg.msgid] if target_rec is not None else None,
                existing_record=target_rec,
                reference_date=reference_date,
            )
            if target_rec is not None:
                raw_msg.process_status = "merged_media" if media_items else "matched"
                result = "media_merged"
            elif checkin is not None:
                raw_msg.process_status = "matched"
                result = "checkins_created_or_updated"
            else:
                raw_msg.process_status = "unmatched"
                result = None
            self.repo.save_raw_message(raw_msg)
            return result
