"""
数据持久化仓储层：同时提供 InMemoryPointsRepository（零外部依赖毫秒级单测）
与 PostgresPointsRepository（对接临时 PG 17 及未来云端 RDS PostgreSQL）。
"""

from __future__ import annotations

import json
from abc import ABC, abstractmethod
from contextlib import contextmanager, nullcontext
from datetime import date, datetime
from pathlib import Path
from typing import Any

from member_points.models import (
    ACTION_REQUIRED_MEDIA_TYPES,
    ActivityTemplate,
    AuditLogEntry,
    CheckinRecord,
    CheckinStatus,
    LiveSession,
    MediaItem,
    ParentProfile,
    ParentRoomSummary,
    RawMessage,
    RoomConfig,
)


def _is_unpaired_checkin(
    record: CheckinRecord,
    *,
    need_media: bool,
    media_types: set[str] | None,
    required_media_type: str | None,
) -> bool:
    attached_types = {item.media_type for item in record.media_attachments}
    if need_media:
        required = ACTION_REQUIRED_MEDIA_TYPES.get(record.action_type)
        if not record.raw_text.strip():
            return False
        if required:
            return required not in attached_types and (media_types is None or required in media_types)
        return not attached_types
    return (
        not record.raw_text.strip()
        and bool(attached_types)
        and (required_media_type is None or required_media_type in attached_types)
    )


class PointsRepository(ABC):
    """积分系统持久化抽象接口。"""

    def transaction(self) -> Any:
        return nullcontext()

    @abstractmethod
    def get_cursor(self, cursor_name: str) -> tuple[int, datetime | None]:
        raise NotImplementedError

    @abstractmethod
    def save_cursor(
        self, cursor_name: str, seq_value: int, cursor_ts: datetime | None = None
    ) -> None:
        raise NotImplementedError

    @abstractmethod
    def upsert_room(self, room: RoomConfig) -> None:
        raise NotImplementedError

    @abstractmethod
    def get_active_rooms(self) -> dict[str, RoomConfig]:
        raise NotImplementedError

    @abstractmethod
    def upsert_live_session(self, session: LiveSession) -> LiveSession:
        raise NotImplementedError

    @abstractmethod
    def set_live_watch_record(
        self,
        live_session_id: int,
        parent_id: str,
        watch_minutes: float,
        is_qualified: bool,
        verify_source: str = "manual",
    ) -> None:
        raise NotImplementedError

    @abstractmethod
    def get_parent_live_watch_qualifications(self, parent_id: str) -> dict[int, bool]:
        raise NotImplementedError

    @abstractmethod
    def upsert_template(self, tpl: ActivityTemplate) -> ActivityTemplate:
        raise NotImplementedError

    @abstractmethod
    def list_active_templates(self) -> list[ActivityTemplate]:
        raise NotImplementedError

    @abstractmethod
    def get_raw_message(self, msgid: str) -> RawMessage | None:
        raise NotImplementedError

    @abstractmethod
    def save_raw_message(self, msg: RawMessage) -> None:
        raise NotImplementedError

    @abstractmethod
    def list_unfinished_raw_messages(self) -> list[RawMessage]:
        raise NotImplementedError

    @abstractmethod
    def get_checkin_by_message(self, msgid: str) -> CheckinRecord | None:
        raise NotImplementedError

    @abstractmethod
    def mark_raw_message_revoked(
        self, target_msgid: str, revoke_msgid: str, revoked_at: datetime
    ) -> RawMessage | None:
        raise NotImplementedError

    @abstractmethod
    def get_parent(self, parent_id: str) -> ParentProfile | None:
        raise NotImplementedError

    @abstractmethod
    def save_parent(self, parent: ParentProfile) -> None:
        raise NotImplementedError

    @abstractmethod
    def list_parents_needing_feishu_sync(self, limit: int = 200) -> list[ParentProfile]:
        raise NotImplementedError

    @abstractmethod
    def list_parents_with_period_points(self) -> list[ParentProfile]:
        """返回当前 today_points > 0 或 week_points > 0 的家长，用于跨天/跨周零点自动滚动归零检查。"""
        raise NotImplementedError

    @abstractmethod
    def mark_parent_feishu_synced(
        self, parent_id: str, feishu_record_id: str, synced_at: datetime
    ) -> None:
        raise NotImplementedError

    @abstractmethod
    def get_parent_room_summary(
        self, parent_id: str, room_id: str
    ) -> ParentRoomSummary | None:
        raise NotImplementedError

    @abstractmethod
    def list_parent_room_summaries_for_parent(
        self, parent_id: str
    ) -> list[ParentRoomSummary]:
        raise NotImplementedError

    @abstractmethod
    def save_parent_room_summary(self, summary: ParentRoomSummary) -> None:
        raise NotImplementedError

    @abstractmethod
    def list_parent_rooms_needing_feishu_sync(
        self, limit: int = 200
    ) -> list[ParentRoomSummary]:
        raise NotImplementedError

    @abstractmethod
    def list_parent_rooms_with_period_points(self) -> list[ParentRoomSummary]:
        raise NotImplementedError

    @abstractmethod
    def mark_parent_room_feishu_synced(
        self,
        parent_id: str,
        room_id: str,
        feishu_record_id: str | None,
        synced_at: datetime,
    ) -> None:
        raise NotImplementedError

    @abstractmethod
    def get_checkin_by_id(self, checkin_id: int) -> CheckinRecord | None:
        raise NotImplementedError

    @abstractmethod
    def get_checkin_by_primary_msgid(self, msgid: str) -> CheckinRecord | None:
        raise NotImplementedError

    @abstractmethod
    def get_checkin_by_feishu_record_id(self, feishu_record_id: str) -> CheckinRecord | None:
        raise NotImplementedError

    @abstractmethod
    def find_recent_checkin_in_window(
        self,
        *,
        room_id: str,
        parent_id: str,
        window_start: datetime,
        window_end: datetime,
        allowed_action_types: set[str] | None = None,
    ) -> CheckinRecord | None:
        raise NotImplementedError

    @abstractmethod
    def find_unpaired_checkin_same_day(
        self,
        *,
        room_id: str,
        parent_id: str,
        biz_date: date,
        need_media: bool,
        media_types: set[str] | None = None,
        required_media_type: str | None = None,
    ) -> CheckinRecord | None:
        """
        在同一自然日 + 同群 + 同家长范围内，按时间先后 (FIFO) 查找尚未配对完整的一条待核验记录：
        - need_media=True : 查找已有文字但缺少所需媒体类型的记录，且能与本次媒体配对；
        - need_media=False: 查找尚无文字且包含当前动作所需媒体类型的记录。
        """
        raise NotImplementedError

    @abstractmethod
    def find_valid_checkin_by_dedup_key(
        self, dedup_key: str, *, exclude_checkin_id: int | None = None
    ) -> CheckinRecord | None:
        raise NotImplementedError

    @abstractmethod
    def list_checkins_by_dedup_key(self, dedup_key: str) -> list[CheckinRecord]:
        raise NotImplementedError

    @abstractmethod
    def list_checkins_for_parent(self, parent_id: str) -> list[CheckinRecord]:
        raise NotImplementedError

    @abstractmethod
    def list_parent_ids_with_checkins(self) -> list[str]:
        raise NotImplementedError

    @abstractmethod
    def save_checkin(self, record: CheckinRecord) -> CheckinRecord:
        raise NotImplementedError

    @abstractmethod
    def list_checkins_needing_feishu_sync(self, limit: int = 200) -> list[CheckinRecord]:
        raise NotImplementedError

    @abstractmethod
    def mark_checkin_feishu_synced(
        self, checkin_id: int, feishu_record_id: str, synced_at: datetime
    ) -> None:
        raise NotImplementedError

    @abstractmethod
    def append_audit_log(self, entry: AuditLogEntry) -> AuditLogEntry:
        raise NotImplementedError

    @abstractmethod
    def list_audit_logs_for_checkin(self, checkin_id: int) -> list[AuditLogEntry]:
        raise NotImplementedError


# ============================================================================
# 内存实现（用于全流程验收单测与本地沙箱模拟）
# ============================================================================
class InMemoryPointsRepository(PointsRepository):
    def __init__(self) -> None:
        self.cursors: dict[str, tuple[int, datetime | None]] = {}
        self.rooms: dict[str, RoomConfig] = {}
        self.live_sessions: dict[int, LiveSession] = {}
        self._next_session_id = 1
        self.live_watch: dict[tuple[int, str], tuple[float, bool, str]] = {}
        self.templates: dict[int, ActivityTemplate] = {}
        self._next_tpl_id = 1
        self.raw_messages: dict[str, RawMessage] = {}
        self.parents: dict[str, ParentProfile] = {}
        self.parent_room_summaries: dict[tuple[str, str], ParentRoomSummary] = {}
        self.checkins: dict[int, CheckinRecord] = {}
        self._next_checkin_id = 1
        self.audit_logs: list[AuditLogEntry] = []
        self._next_audit_id = 1

    def get_cursor(self, cursor_name: str) -> tuple[int, datetime | None]:
        return self.cursors.get(cursor_name, (0, None))

    def save_cursor(
        self, cursor_name: str, seq_value: int, cursor_ts: datetime | None = None
    ) -> None:
        self.cursors[cursor_name] = (int(seq_value), cursor_ts)

    def upsert_room(self, room: RoomConfig) -> None:
        self.rooms[room.room_id] = room

    def get_active_rooms(self) -> dict[str, RoomConfig]:
        return {rid: r for rid, r in self.rooms.items() if r.is_active}

    def upsert_live_session(self, session: LiveSession) -> LiveSession:
        for existing in self.live_sessions.values():
            if existing.session_code == session.session_code:
                session.id = existing.id
                break
        if session.id is None:
            session.id = self._next_session_id
            self._next_session_id += 1
        self.live_sessions[session.id] = session
        return session

    def set_live_watch_record(
        self,
        live_session_id: int,
        parent_id: str,
        watch_minutes: float,
        is_qualified: bool,
        verify_source: str = "manual",
    ) -> None:
        self.live_watch[(live_session_id, parent_id)] = (
            float(watch_minutes),
            bool(is_qualified),
            verify_source,
        )

    def get_parent_live_watch_qualifications(self, parent_id: str) -> dict[int, bool]:
        out: dict[int, bool] = {}
        for (sid, pid), (_, qual, _) in self.live_watch.items():
            if pid == parent_id:
                out[sid] = qual
        return out

    def upsert_template(self, tpl: ActivityTemplate) -> ActivityTemplate:
        if tpl.feishu_record_id:
            for existing in self.templates.values():
                if existing.feishu_record_id == tpl.feishu_record_id:
                    tpl.id = existing.id
                    break
        if tpl.id is None:
            tpl.id = self._next_tpl_id
            self._next_tpl_id += 1
        self.templates[tpl.id] = tpl
        return tpl

    def list_active_templates(self) -> list[ActivityTemplate]:
        return [t for t in self.templates.values() if t.is_active]

    def get_raw_message(self, msgid: str) -> RawMessage | None:
        return self.raw_messages.get(msgid)

    def save_raw_message(self, msg: RawMessage) -> None:
        self.raw_messages[msg.msgid] = msg

    def list_unfinished_raw_messages(self) -> list[RawMessage]:
        return sorted(
            [
                msg for msg in self.raw_messages.values()
                if msg.process_status == "pending"
                or (msg.process_status in ("matched", "merged_media")
                    and self.get_checkin_by_message(msg.msgid) is None)
            ],
            key=lambda msg: msg.seq,
        )

    def get_checkin_by_message(self, msgid: str) -> CheckinRecord | None:
        return self.get_checkin_by_primary_msgid(msgid) or next(
            (record for record in self.checkins.values() if msgid in record.related_msgids), None
        )

    def mark_raw_message_revoked(
        self, target_msgid: str, revoke_msgid: str, revoked_at: datetime
    ) -> RawMessage | None:
        msg = self.raw_messages.get(target_msgid)
        if msg is None:
            return None
        msg.is_revoked = True
        msg.revoked_at = revoked_at
        msg.revoke_msgid = revoke_msgid
        return msg

    def get_parent(self, parent_id: str) -> ParentProfile | None:
        return self.parents.get(parent_id)

    def save_parent(self, parent: ParentProfile) -> None:
        self.parents[parent.parent_id] = parent

    def list_parents_needing_feishu_sync(self, limit: int = 200) -> list[ParentProfile]:
        parent_ids_with_checkins = {r.parent_id for r in self.checkins.values()}
        items = [
            p
            for p in self.parents.values()
            if p.feishu_need_sync
            and (
                p.feishu_summary_record_id is not None
                or p.parent_id in parent_ids_with_checkins
            )
        ]
        return items[:limit]

    def list_parents_with_period_points(self) -> list[ParentProfile]:
        return [
            p
            for p in self.parents.values()
            if p.today_points > 0 or p.week_points > 0
        ]

    def mark_parent_feishu_synced(
        self, parent_id: str, feishu_record_id: str, synced_at: datetime
    ) -> None:
        p = self.parents.get(parent_id)
        if p is not None:
            p.feishu_summary_record_id = feishu_record_id
            p.feishu_need_sync = False
            p.feishu_synced_at = synced_at

    def get_parent_room_summary(
        self, parent_id: str, room_id: str
    ) -> ParentRoomSummary | None:
        return self.parent_room_summaries.get((parent_id, room_id))

    def list_parent_room_summaries_for_parent(
        self, parent_id: str
    ) -> list[ParentRoomSummary]:
        return [
            s
            for (pid, _), s in self.parent_room_summaries.items()
            if pid == parent_id
        ]

    def save_parent_room_summary(self, summary: ParentRoomSummary) -> None:
        self.parent_room_summaries[(summary.parent_id, summary.room_id)] = summary

    def list_parent_rooms_needing_feishu_sync(
        self, limit: int = 200
    ) -> list[ParentRoomSummary]:
        items = [
            s
            for s in self.parent_room_summaries.values()
            if s.feishu_need_sync
            and (s.feishu_room_summary_record_id is not None or s.total_points > 0)
        ]
        return items[:limit]

    def list_parent_rooms_with_period_points(self) -> list[ParentRoomSummary]:
        return [
            s
            for s in self.parent_room_summaries.values()
            if s.today_points > 0 or s.week_points > 0
        ]

    def mark_parent_room_feishu_synced(
        self,
        parent_id: str,
        room_id: str,
        feishu_record_id: str | None,
        synced_at: datetime,
    ) -> None:
        s = self.parent_room_summaries.get((parent_id, room_id))
        if s is not None:
            s.feishu_room_summary_record_id = feishu_record_id
            s.feishu_need_sync = False
            s.feishu_synced_at = synced_at

    def get_checkin_by_id(self, checkin_id: int) -> CheckinRecord | None:
        return self.checkins.get(checkin_id)

    def get_checkin_by_primary_msgid(self, msgid: str) -> CheckinRecord | None:
        for rec in self.checkins.values():
            if rec.primary_msgid == msgid:
                return rec
        return None

    def get_checkin_by_feishu_record_id(self, feishu_record_id: str) -> CheckinRecord | None:
        for rec in self.checkins.values():
            if rec.feishu_detail_record_id == feishu_record_id:
                return rec
        return None

    def find_recent_checkin_in_window(
        self,
        *,
        room_id: str,
        parent_id: str,
        window_start: datetime,
        window_end: datetime,
        allowed_action_types: set[str] | None = None,
    ) -> CheckinRecord | None:
        candidates = [
            r
            for r in self.checkins.values()
            if r.room_id == room_id
            and r.parent_id == parent_id
            and window_start <= r.msg_time <= window_end
            and (allowed_action_types is None or r.action_type in allowed_action_types)
        ]
        if not candidates:
            return None
        candidates.sort(key=lambda x: (x.msg_time, x.id or 0), reverse=True)
        return candidates[0]

    def find_unpaired_checkin_same_day(
        self,
        *,
        room_id: str,
        parent_id: str,
        biz_date: date,
        need_media: bool,
        media_types: set[str] | None = None,
        required_media_type: str | None = None,
    ) -> CheckinRecord | None:
        candidates: list[CheckinRecord] = []
        for r in self.checkins.values():
            if (
                r.room_id != room_id
                or r.parent_id != parent_id
                or r.biz_date != biz_date
                or r.manual_status != "none"
                or r.effective_status != CheckinStatus.PENDING_REVIEW
            ):
                continue
            if _is_unpaired_checkin(
                r, need_media=need_media, media_types=media_types, required_media_type=required_media_type
            ):
                candidates.append(r)
        if not candidates:
            return None
        candidates.sort(key=lambda x: (x.msg_time, x.id or 0))
        return candidates[0]

    def find_valid_checkin_by_dedup_key(
        self, dedup_key: str, *, exclude_checkin_id: int | None = None
    ) -> CheckinRecord | None:
        for rec in self.checkins.values():
            if exclude_checkin_id is not None and rec.id == exclude_checkin_id:
                continue
            if rec.dedup_key == dedup_key and rec.effective_status == CheckinStatus.VALID:
                return rec
        return None

    def list_checkins_by_dedup_key(self, dedup_key: str) -> list[CheckinRecord]:
        items = [r for r in self.checkins.values() if r.dedup_key == dedup_key]
        items.sort(key=lambda x: (x.msg_time, x.id or 0))
        return items

    def list_checkins_for_parent(self, parent_id: str) -> list[CheckinRecord]:
        items = [r for r in self.checkins.values() if r.parent_id == parent_id]
        items.sort(key=lambda x: (x.msg_time, x.id or 0))
        return items

    def list_parent_ids_with_checkins(self) -> list[str]:
        return sorted({r.parent_id for r in self.checkins.values() if r.parent_id})

    def save_checkin(self, record: CheckinRecord) -> CheckinRecord:
        if (
            record.effective_status == CheckinStatus.VALID
            and record.dedup_key is not None
        ):
            conflict = self.find_valid_checkin_by_dedup_key(
                record.dedup_key, exclude_checkin_id=record.id
            )
            if conflict is not None:
                raise ValueError(
                    f"违反唯一有效去重约束: dedup_key={record.dedup_key} 已被 checkin_id={conflict.id} 占用"
                )
        if record.id is None:
            record.id = self._next_checkin_id
            self._next_checkin_id += 1
        self.checkins[record.id] = record
        return record

    def list_checkins_needing_feishu_sync(self, limit: int = 200) -> list[CheckinRecord]:
        items = [r for r in self.checkins.values() if r.feishu_need_sync]
        items.sort(key=lambda x: (x.msg_time, x.id or 0))
        return items[:limit]

    def mark_checkin_feishu_synced(
        self, checkin_id: int, feishu_record_id: str, synced_at: datetime
    ) -> None:
        rec = self.checkins.get(checkin_id)
        if rec is not None:
            rec.feishu_detail_record_id = feishu_record_id
            rec.feishu_need_sync = False
            rec.feishu_synced_at = synced_at

    def append_audit_log(self, entry: AuditLogEntry) -> AuditLogEntry:
        entry.id = self._next_audit_id
        self._next_audit_id += 1
        if entry.created_at is None:
            entry.created_at = datetime.now().astimezone()
        self.audit_logs.append(entry)
        return entry

    def list_audit_logs_for_checkin(self, checkin_id: int) -> list[AuditLogEntry]:
        return [a for a in self.audit_logs if a.checkin_id == checkin_id]


# ============================================================================
# PostgreSQL 实现（兼容临时 Docker PG 17 与云端 RDS PostgreSQL）
# ============================================================================
class PostgresPointsRepository(PointsRepository):
    """基于 psycopg v3 的 PostgreSQL 持久化实现，内置连接断线重连保护（适配云端网关超时）。"""

    def __init__(self, database_url: str) -> None:
        if not database_url:
            raise ValueError("database_url 不能为空")
        self._dsn = database_url
        self._conn: Any = None
        self._transaction_conn: Any = None

    @contextmanager
    def transaction(self):
        previous = self._transaction_conn
        conn = self._get_conn()
        self._transaction_conn = conn
        try:
            with conn.transaction():
                yield
        finally:
            self._transaction_conn = previous

    def _get_conn(self) -> Any:
        if self._transaction_conn is not None:
            return self._transaction_conn
        import psycopg
        from psycopg.rows import dict_row

        if self._conn is None or self._conn.closed:
            self._conn = psycopg.connect(
                self._dsn,
                autocommit=True,
                row_factory=dict_row,
                keepalives=1,
                keepalives_idle=30,
                keepalives_interval=10,
                keepalives_count=3,
            )
        else:
            try:
                self._conn.execute("SELECT 1")
            except Exception:
                try:
                    self._conn.close()
                except Exception:
                    pass
                self._conn = psycopg.connect(
                    self._dsn,
                    autocommit=True,
                    row_factory=dict_row,
                    keepalives=1,
                    keepalives_idle=30,
                    keepalives_interval=10,
                    keepalives_count=3,
                )
        return self._conn

    def close(self) -> None:
        if self._conn is not None and not self._conn.closed:
            self._conn.close()

    def apply_schema_file(self, sql_path: Path) -> None:
        sql_text = sql_path.read_text(encoding="utf-8")
        conn = self._get_conn()
        conn.execute(sql_text)

    def get_cursor(self, cursor_name: str) -> tuple[int, datetime | None]:
        row = self._get_conn().execute(
            "SELECT seq_value, cursor_ts FROM sync_cursors WHERE cursor_name = %s",
            (cursor_name,),
        ).fetchone()
        if not row:
            return 0, None
        return int(row["seq_value"]), row["cursor_ts"]

    def save_cursor(
        self, cursor_name: str, seq_value: int, cursor_ts: datetime | None = None
    ) -> None:
        self._get_conn().execute(
            """
            INSERT INTO sync_cursors (cursor_name, seq_value, cursor_ts)
            VALUES (%s, %s, %s)
            ON CONFLICT (cursor_name) DO UPDATE
            SET seq_value = EXCLUDED.seq_value,
                cursor_ts = COALESCE(EXCLUDED.cursor_ts, sync_cursors.cursor_ts)
            """,
            (cursor_name, int(seq_value), cursor_ts),
        )

    def upsert_room(self, room: RoomConfig) -> None:
        self._get_conn().execute(
            """
            INSERT INTO wecom_rooms (room_id, room_name, room_type, grade_hint, is_active, feishu_record_id)
            VALUES (%s, %s, %s, %s, %s, %s)
            ON CONFLICT (room_id) DO UPDATE
            SET room_name = EXCLUDED.room_name,
                room_type = EXCLUDED.room_type,
                grade_hint = EXCLUDED.grade_hint,
                is_active = EXCLUDED.is_active,
                feishu_record_id = COALESCE(EXCLUDED.feishu_record_id, wecom_rooms.feishu_record_id)
            """,
            (
                room.room_id,
                room.room_name,
                room.room_type,
                room.grade_hint,
                room.is_active,
                room.feishu_record_id,
            ),
        )

    def get_active_rooms(self) -> dict[str, RoomConfig]:
        rows = self._get_conn().execute(
            "SELECT * FROM wecom_rooms WHERE is_active = TRUE"
        ).fetchall()
        return {
            r["room_id"]: RoomConfig(
                room_id=r["room_id"],
                room_name=r["room_name"],
                room_type=r["room_type"],
                grade_hint=r["grade_hint"],
                is_active=r["is_active"],
                feishu_record_id=r["feishu_record_id"],
            )
            for r in rows
        }

    def upsert_live_session(self, session: LiveSession) -> LiveSession:
        row = self._get_conn().execute(
            """
            INSERT INTO live_sessions (
                session_code, session_title, live_date, window_start, window_end,
                min_watch_minutes, is_active, feishu_record_id
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (session_code) DO UPDATE
            SET session_title = EXCLUDED.session_title,
                live_date = EXCLUDED.live_date,
                window_start = EXCLUDED.window_start,
                window_end = EXCLUDED.window_end,
                min_watch_minutes = EXCLUDED.min_watch_minutes,
                is_active = EXCLUDED.is_active,
                feishu_record_id = COALESCE(EXCLUDED.feishu_record_id, live_sessions.feishu_record_id)
            RETURNING id
            """,
            (
                session.session_code,
                session.session_title,
                session.live_date,
                session.window_start,
                session.window_end,
                session.min_watch_minutes,
                session.is_active,
                session.feishu_record_id,
            ),
        ).fetchone()
        session.id = int(row["id"])
        return session

    def set_live_watch_record(
        self,
        live_session_id: int,
        parent_id: str,
        watch_minutes: float,
        is_qualified: bool,
        verify_source: str = "manual",
    ) -> None:
        self._get_conn().execute(
            """
            INSERT INTO live_watch_records (live_session_id, parent_id, watch_minutes, is_qualified, verify_source)
            VALUES (%s, %s, %s, %s, %s)
            ON CONFLICT (live_session_id, parent_id) DO UPDATE
            SET watch_minutes = EXCLUDED.watch_minutes,
                is_qualified = EXCLUDED.is_qualified,
                verify_source = EXCLUDED.verify_source
            """,
            (live_session_id, parent_id, watch_minutes, is_qualified, verify_source),
        )

    def get_parent_live_watch_qualifications(self, parent_id: str) -> dict[int, bool]:
        rows = self._get_conn().execute(
            "SELECT live_session_id, is_qualified FROM live_watch_records WHERE parent_id = %s",
            (parent_id,),
        ).fetchall()
        return {int(r["live_session_id"]): bool(r["is_qualified"]) for r in rows}

    def upsert_template(self, tpl: ActivityTemplate) -> ActivityTemplate:
        conn = self._get_conn()
        if tpl.feishu_record_id:
            row = conn.execute(
                """
                INSERT INTO activity_templates (
                    action_type, title, applicable_room_types, valid_date_start, valid_date_end,
                    episode_tag, live_session_id, template_text, keywords, min_match_chars,
                    points_value, dedup_scope, require_media, is_active, feishu_record_id
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (feishu_record_id) DO UPDATE
                SET action_type = EXCLUDED.action_type,
                    title = EXCLUDED.title,
                    applicable_room_types = EXCLUDED.applicable_room_types,
                    valid_date_start = EXCLUDED.valid_date_start,
                    valid_date_end = EXCLUDED.valid_date_end,
                    episode_tag = EXCLUDED.episode_tag,
                    live_session_id = EXCLUDED.live_session_id,
                    template_text = EXCLUDED.template_text,
                    keywords = EXCLUDED.keywords,
                    min_match_chars = EXCLUDED.min_match_chars,
                    points_value = EXCLUDED.points_value,
                    dedup_scope = EXCLUDED.dedup_scope,
                    require_media = EXCLUDED.require_media,
                    is_active = EXCLUDED.is_active
                RETURNING id
                """,
                (
                    tpl.action_type,
                    tpl.title,
                    tpl.applicable_room_types,
                    tpl.valid_date_start,
                    tpl.valid_date_end,
                    tpl.episode_tag,
                    tpl.live_session_id,
                    tpl.template_text,
                    tpl.keywords,
                    tpl.min_match_chars,
                    tpl.points_value,
                    tpl.dedup_scope,
                    tpl.require_media,
                    tpl.is_active,
                    tpl.feishu_record_id,
                ),
            ).fetchone()
            tpl.id = int(row["id"])
            return tpl

        if tpl.id is not None:
            conn.execute(
                """
                UPDATE activity_templates
                SET action_type = %s, title = %s, applicable_room_types = %s,
                    valid_date_start = %s, valid_date_end = %s, episode_tag = %s,
                    live_session_id = %s, template_text = %s, keywords = %s,
                    min_match_chars = %s, points_value = %s, dedup_scope = %s,
                    require_media = %s, is_active = %s
                WHERE id = %s
                """,
                (
                    tpl.action_type,
                    tpl.title,
                    tpl.applicable_room_types,
                    tpl.valid_date_start,
                    tpl.valid_date_end,
                    tpl.episode_tag,
                    tpl.live_session_id,
                    tpl.template_text,
                    tpl.keywords,
                    tpl.min_match_chars,
                    tpl.points_value,
                    tpl.dedup_scope,
                    tpl.require_media,
                    tpl.is_active,
                    tpl.id,
                ),
            )
            return tpl

        row = conn.execute(
            """
            INSERT INTO activity_templates (
                action_type, title, applicable_room_types, valid_date_start, valid_date_end,
                episode_tag, live_session_id, template_text, keywords, min_match_chars,
                points_value, dedup_scope, require_media, is_active
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            RETURNING id
            """,
            (
                tpl.action_type,
                tpl.title,
                tpl.applicable_room_types,
                tpl.valid_date_start,
                tpl.valid_date_end,
                tpl.episode_tag,
                tpl.live_session_id,
                tpl.template_text,
                tpl.keywords,
                tpl.min_match_chars,
                tpl.points_value,
                tpl.dedup_scope,
                tpl.require_media,
                tpl.is_active,
            ),
        ).fetchone()
        tpl.id = int(row["id"])
        return tpl

    def list_active_templates(self) -> list[ActivityTemplate]:
        rows = self._get_conn().execute(
            "SELECT * FROM activity_templates WHERE is_active = TRUE ORDER BY id ASC"
        ).fetchall()
        return [
            ActivityTemplate(
                id=int(r["id"]),
                action_type=r["action_type"],
                title=r["title"],
                template_text=r["template_text"],
                points_value=int(r["points_value"]),
                min_match_chars=int(r["min_match_chars"]),
                dedup_scope=r["dedup_scope"],
                applicable_room_types=list(r["applicable_room_types"] or []),
                valid_date_start=r["valid_date_start"],
                valid_date_end=r["valid_date_end"],
                episode_tag=r["episode_tag"],
                live_session_id=r["live_session_id"],
                keywords=list(r["keywords"] or []),
                require_media=bool(r["require_media"]),
                is_active=bool(r["is_active"]),
                feishu_record_id=r["feishu_record_id"],
            )
            for r in rows
        ]

    @staticmethod
    def _row_to_raw_message(r: dict[str, Any]) -> RawMessage:
        items_raw = r["media_items"]
        if isinstance(items_raw, str):
            items_raw = json.loads(items_raw)
        payload_raw = r["raw_payload"]
        if isinstance(payload_raw, str):
            payload_raw = json.loads(payload_raw)
        return RawMessage(
            msgid=r["msgid"],
            seq=int(r["seq"]),
            room_id=r["room_id"],
            room_name=r["room_name"],
            sender_id=r["sender_id"],
            sender_wx_name=r["sender_wx_name"],
            sender_group_nick=r["sender_group_nick"],
            msg_type=r["msg_type"],
            msg_time=r["msg_time"],
            biz_date=r["biz_date"],
            text_content=r["text_content"],
            media_items=[MediaItem.from_dict(x) for x in (items_raw or [])],
            is_revoked=bool(r["is_revoked"]),
            revoked_at=r["revoked_at"],
            revoke_msgid=r["revoke_msgid"],
            process_status=r["process_status"],
            raw_payload=payload_raw or {},
        )

    def get_raw_message(self, msgid: str) -> RawMessage | None:
        row = self._get_conn().execute(
            "SELECT * FROM raw_messages WHERE msgid = %s", (msgid,)
        ).fetchone()
        return self._row_to_raw_message(row) if row else None

    def list_unfinished_raw_messages(self) -> list[RawMessage]:
        rows = self._get_conn().execute(
            """
            WITH linked_messages AS (
                SELECT primary_msgid AS msgid FROM checkin_records
                UNION
                SELECT unnest(related_msgids) FROM checkin_records
            )
            SELECT r.* FROM raw_messages r
            LEFT JOIN linked_messages linked ON linked.msgid = r.msgid
            WHERE r.process_status = 'pending'
               OR (r.process_status IN ('matched', 'merged_media') AND linked.msgid IS NULL)
            ORDER BY r.seq
            """
        ).fetchall()
        return [self._row_to_raw_message(row) for row in rows]

    def get_checkin_by_message(self, msgid: str) -> CheckinRecord | None:
        row = self._get_conn().execute(
            """
            SELECT * FROM checkin_records
            WHERE primary_msgid = %s OR %s = ANY(related_msgids)
            ORDER BY (primary_msgid = %s) DESC, id LIMIT 1
            """,
            (msgid, msgid, msgid),
        ).fetchone()
        return self._row_to_checkin(row) if row else None

    def save_raw_message(self, msg: RawMessage) -> None:
        self._get_conn().execute(
            """
            INSERT INTO raw_messages (
                msgid, seq, room_id, room_name, sender_id, sender_wx_name,
                sender_group_nick, msg_type, msg_time, biz_date, text_content,
                media_items, is_revoked, revoked_at, revoke_msgid, process_status, raw_payload
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s, %s, %s, %s, %s::jsonb)
            ON CONFLICT (msgid) DO UPDATE
            SET room_name = EXCLUDED.room_name,
                sender_wx_name = EXCLUDED.sender_wx_name,
                sender_group_nick = EXCLUDED.sender_group_nick,
                text_content = EXCLUDED.text_content,
                media_items = EXCLUDED.media_items,
                is_revoked = EXCLUDED.is_revoked,
                revoked_at = EXCLUDED.revoked_at,
                revoke_msgid = EXCLUDED.revoke_msgid,
                process_status = EXCLUDED.process_status
            """,
            (
                msg.msgid,
                msg.seq,
                msg.room_id,
                msg.room_name,
                msg.sender_id,
                msg.sender_wx_name,
                msg.sender_group_nick,
                msg.msg_type,
                msg.msg_time,
                msg.biz_date,
                msg.text_content,
                json.dumps([m.to_dict() for m in msg.media_items], ensure_ascii=False),
                msg.is_revoked,
                msg.revoked_at,
                msg.revoke_msgid,
                msg.process_status,
                json.dumps(msg.raw_payload, ensure_ascii=False),
            ),
        )

    def mark_raw_message_revoked(
        self, target_msgid: str, revoke_msgid: str, revoked_at: datetime
    ) -> RawMessage | None:
        row = self._get_conn().execute(
            """
            UPDATE raw_messages
            SET is_revoked = TRUE, revoked_at = %s, revoke_msgid = %s
            WHERE msgid = %s
            RETURNING *
            """,
            (revoked_at, revoke_msgid, target_msgid),
        ).fetchone()
        return self._row_to_raw_message(row) if row else None

    @staticmethod
    def _row_to_parent(r: dict[str, Any]) -> ParentProfile:
        gn = r["group_nicknames"]
        if isinstance(gn, str):
            gn = json.loads(gn)
        return ParentProfile(
            parent_id=r["parent_id"],
            wx_nickname=r["wx_nickname"],
            group_nicknames=dict(gn or {}),
            nickname_history=list(r["nickname_history"] or []),
            student_name=r["student_name"],
            grade=r["grade"],
            joined_room_ids=list(r["joined_room_ids"] or []),
            joined_room_names=list(r["joined_room_names"] or []),
            shuoti_count=int(r["shuoti_count"]),
            shuoti_points=int(r["shuoti_points"]),
            meiriyishi_count=int(r["meiriyishi_count"]),
            meiriyishi_points=int(r["meiriyishi_points"]),
            live_share_count=int(r["live_share_count"]),
            live_share_points=int(r["live_share_points"]),
            live_review_count=int(r["live_review_count"]),
            live_review_points=int(r["live_review_points"]),
            today_points=int(r["today_points"]),
            week_points=int(r["week_points"]),
            month_points=int(r["month_points"]),
            total_points=int(r["total_points"]),
            points_source_summary=r["points_source_summary"],
            last_checkin_at=r["last_checkin_at"],
            feishu_summary_record_id=r["feishu_summary_record_id"],
            feishu_need_sync=bool(r["feishu_need_sync"]),
            feishu_synced_at=r["feishu_synced_at"],
        )

    def get_parent(self, parent_id: str) -> ParentProfile | None:
        row = self._get_conn().execute(
            "SELECT * FROM parents WHERE parent_id = %s", (parent_id,)
        ).fetchone()
        return self._row_to_parent(row) if row else None

    def save_parent(self, parent: ParentProfile) -> None:
        self._get_conn().execute(
            """
            INSERT INTO parents (
                parent_id, wx_nickname, group_nicknames, nickname_history,
                student_name, grade, joined_room_ids, joined_room_names,
                shuoti_count, shuoti_points, meiriyishi_count, meiriyishi_points,
                live_share_count, live_share_points, live_review_count, live_review_points,
                today_points, week_points, month_points, total_points,
                points_source_summary, last_checkin_at,
                feishu_summary_record_id, feishu_need_sync, feishu_synced_at
            )
            VALUES (
                %s, %s, %s::jsonb, %s, %s, %s, %s, %s,
                %s, %s, %s, %s, %s, %s, %s, %s,
                %s, %s, %s, %s, %s, %s, %s, %s, %s
            )
            ON CONFLICT (parent_id) DO UPDATE
            SET wx_nickname = EXCLUDED.wx_nickname,
                group_nicknames = EXCLUDED.group_nicknames,
                nickname_history = EXCLUDED.nickname_history,
                student_name = EXCLUDED.student_name,
                grade = EXCLUDED.grade,
                joined_room_ids = EXCLUDED.joined_room_ids,
                joined_room_names = EXCLUDED.joined_room_names,
                shuoti_count = EXCLUDED.shuoti_count,
                shuoti_points = EXCLUDED.shuoti_points,
                meiriyishi_count = EXCLUDED.meiriyishi_count,
                meiriyishi_points = EXCLUDED.meiriyishi_points,
                live_share_count = EXCLUDED.live_share_count,
                live_share_points = EXCLUDED.live_share_points,
                live_review_count = EXCLUDED.live_review_count,
                live_review_points = EXCLUDED.live_review_points,
                today_points = EXCLUDED.today_points,
                week_points = EXCLUDED.week_points,
                month_points = EXCLUDED.month_points,
                total_points = EXCLUDED.total_points,
                points_source_summary = EXCLUDED.points_source_summary,
                last_checkin_at = EXCLUDED.last_checkin_at,
                feishu_summary_record_id = COALESCE(EXCLUDED.feishu_summary_record_id, parents.feishu_summary_record_id),
                feishu_need_sync = EXCLUDED.feishu_need_sync,
                feishu_synced_at = EXCLUDED.feishu_synced_at
            """,
            (
                parent.parent_id,
                parent.wx_nickname,
                json.dumps(parent.group_nicknames, ensure_ascii=False),
                parent.nickname_history,
                parent.student_name,
                parent.grade,
                parent.joined_room_ids,
                parent.joined_room_names,
                parent.shuoti_count,
                parent.shuoti_points,
                parent.meiriyishi_count,
                parent.meiriyishi_points,
                parent.live_share_count,
                parent.live_share_points,
                parent.live_review_count,
                parent.live_review_points,
                parent.today_points,
                parent.week_points,
                parent.month_points,
                parent.total_points,
                parent.points_source_summary,
                parent.last_checkin_at,
                parent.feishu_summary_record_id,
                parent.feishu_need_sync,
                parent.feishu_synced_at,
            ),
        )

    def list_parents_needing_feishu_sync(self, limit: int = 200) -> list[ParentProfile]:
        rows = self._get_conn().execute(
            """
            SELECT * FROM parents p
            WHERE p.feishu_need_sync = TRUE
              AND (
                  p.feishu_summary_record_id IS NOT NULL
                  OR EXISTS (SELECT 1 FROM checkin_records cr WHERE cr.parent_id = p.parent_id)
              )
            ORDER BY p.updated_at ASC
            LIMIT %s
            """,
            (limit,),
        ).fetchall()
        return [self._row_to_parent(r) for r in rows]

    def list_parents_with_period_points(self) -> list[ParentProfile]:
        rows = self._get_conn().execute(
            "SELECT * FROM parents WHERE today_points > 0 OR week_points > 0"
        ).fetchall()
        return [self._row_to_parent(r) for r in rows]

    def mark_parent_feishu_synced(
        self, parent_id: str, feishu_record_id: str, synced_at: datetime
    ) -> None:
        self._get_conn().execute(
            """
            UPDATE parents
            SET feishu_summary_record_id = %s, feishu_need_sync = FALSE, feishu_synced_at = %s
            WHERE parent_id = %s
            """,
            (feishu_record_id, synced_at, parent_id),
        )

    @staticmethod
    def _row_to_parent_room_summary(r: dict[str, Any]) -> ParentRoomSummary:
        return ParentRoomSummary(
            parent_id=r["parent_id"],
            room_id=r["room_id"],
            room_name=r["room_name"],
            display_nickname=r["display_nickname"],
            wx_nickname=r["wx_nickname"],
            student_name=r["student_name"],
            grade=r["grade"],
            shuoti_count=int(r["shuoti_count"]),
            shuoti_points=int(r["shuoti_points"]),
            meiriyishi_count=int(r["meiriyishi_count"]),
            meiriyishi_points=int(r["meiriyishi_points"]),
            live_share_count=int(r["live_share_count"]),
            live_share_points=int(r["live_share_points"]),
            live_review_count=int(r["live_review_count"]),
            live_review_points=int(r["live_review_points"]),
            today_points=int(r["today_points"]),
            week_points=int(r["week_points"]),
            month_points=int(r["month_points"]),
            total_points=int(r["total_points"]),
            points_source_summary=r["points_source_summary"],
            last_checkin_at=r["last_checkin_at"],
            feishu_room_summary_record_id=r["feishu_room_summary_record_id"],
            feishu_need_sync=bool(r["feishu_need_sync"]),
            feishu_synced_at=r["feishu_synced_at"],
        )

    def get_parent_room_summary(
        self, parent_id: str, room_id: str
    ) -> ParentRoomSummary | None:
        row = self._get_conn().execute(
            "SELECT * FROM parent_room_points WHERE parent_id = %s AND room_id = %s",
            (parent_id, room_id),
        ).fetchone()
        return self._row_to_parent_room_summary(row) if row else None

    def list_parent_room_summaries_for_parent(
        self, parent_id: str
    ) -> list[ParentRoomSummary]:
        rows = self._get_conn().execute(
            "SELECT * FROM parent_room_points WHERE parent_id = %s ORDER BY room_id ASC",
            (parent_id,),
        ).fetchall()
        return [self._row_to_parent_room_summary(r) for r in rows]

    def save_parent_room_summary(self, summary: ParentRoomSummary) -> None:
        self._get_conn().execute(
            """
            INSERT INTO parent_room_points (
                parent_id, room_id, room_name, display_nickname, wx_nickname,
                student_name, grade,
                shuoti_count, shuoti_points, meiriyishi_count, meiriyishi_points,
                live_share_count, live_share_points, live_review_count, live_review_points,
                today_points, week_points, month_points, total_points,
                points_source_summary, last_checkin_at,
                feishu_room_summary_record_id, feishu_need_sync, feishu_synced_at
            )
            VALUES (
                %s, %s, %s, %s, %s,
                %s, %s,
                %s, %s, %s, %s, %s, %s, %s, %s,
                %s, %s, %s, %s,
                %s, %s,
                %s, %s, %s
            )
            ON CONFLICT (parent_id, room_id) DO UPDATE
            SET room_name = EXCLUDED.room_name,
                display_nickname = EXCLUDED.display_nickname,
                wx_nickname = EXCLUDED.wx_nickname,
                student_name = EXCLUDED.student_name,
                grade = EXCLUDED.grade,
                shuoti_count = EXCLUDED.shuoti_count,
                shuoti_points = EXCLUDED.shuoti_points,
                meiriyishi_count = EXCLUDED.meiriyishi_count,
                meiriyishi_points = EXCLUDED.meiriyishi_points,
                live_share_count = EXCLUDED.live_share_count,
                live_share_points = EXCLUDED.live_share_points,
                live_review_count = EXCLUDED.live_review_count,
                live_review_points = EXCLUDED.live_review_points,
                today_points = EXCLUDED.today_points,
                week_points = EXCLUDED.week_points,
                month_points = EXCLUDED.month_points,
                total_points = EXCLUDED.total_points,
                points_source_summary = EXCLUDED.points_source_summary,
                last_checkin_at = EXCLUDED.last_checkin_at,
                feishu_room_summary_record_id = COALESCE(
                    EXCLUDED.feishu_room_summary_record_id,
                    parent_room_points.feishu_room_summary_record_id
                ),
                feishu_need_sync = EXCLUDED.feishu_need_sync,
                feishu_synced_at = EXCLUDED.feishu_synced_at
            """,
            (
                summary.parent_id,
                summary.room_id,
                summary.room_name,
                summary.display_nickname,
                summary.wx_nickname,
                summary.student_name,
                summary.grade,
                summary.shuoti_count,
                summary.shuoti_points,
                summary.meiriyishi_count,
                summary.meiriyishi_points,
                summary.live_share_count,
                summary.live_share_points,
                summary.live_review_count,
                summary.live_review_points,
                summary.today_points,
                summary.week_points,
                summary.month_points,
                summary.total_points,
                summary.points_source_summary,
                summary.last_checkin_at,
                summary.feishu_room_summary_record_id,
                summary.feishu_need_sync,
                summary.feishu_synced_at,
            ),
        )

    def list_parent_rooms_needing_feishu_sync(
        self, limit: int = 200
    ) -> list[ParentRoomSummary]:
        rows = self._get_conn().execute(
            """
            SELECT * FROM parent_room_points
            WHERE feishu_need_sync = TRUE
              AND (feishu_room_summary_record_id IS NOT NULL OR total_points > 0)
            ORDER BY updated_at ASC
            LIMIT %s
            """,
            (limit,),
        ).fetchall()
        return [self._row_to_parent_room_summary(r) for r in rows]

    def list_parent_rooms_with_period_points(self) -> list[ParentRoomSummary]:
        rows = self._get_conn().execute(
            "SELECT * FROM parent_room_points WHERE today_points > 0 OR week_points > 0"
        ).fetchall()
        return [self._row_to_parent_room_summary(r) for r in rows]

    def mark_parent_room_feishu_synced(
        self,
        parent_id: str,
        room_id: str,
        feishu_record_id: str | None,
        synced_at: datetime,
    ) -> None:
        self._get_conn().execute(
            """
            UPDATE parent_room_points
            SET feishu_room_summary_record_id = %s, feishu_need_sync = FALSE, feishu_synced_at = %s
            WHERE parent_id = %s AND room_id = %s
            """,
            (feishu_record_id, synced_at, parent_id, room_id),
        )

    @staticmethod
    def _row_to_checkin(r: dict[str, Any]) -> CheckinRecord:
        att = r["media_attachments"]
        if isinstance(att, str):
            att = json.loads(att)
        return CheckinRecord(
            id=int(r["id"]),
            summary_title=r["summary_title"],
            parent_id=r["parent_id"],
            display_nickname=r["display_nickname"],
            student_name_snapshot=r["student_name_snapshot"],
            grade_snapshot=r["grade_snapshot"],
            room_id=r["room_id"],
            room_name=r["room_name"],
            biz_date=r["biz_date"],
            live_session_id=r["live_session_id"],
            msg_time=r["msg_time"],
            primary_msgid=r["primary_msgid"],
            related_msgids=list(r["related_msgids"] or []),
            raw_text=r["raw_text"],
            media_attachments=[MediaItem.from_dict(x) for x in (att or [])],
            action_type=r["action_type"],
            activity_title=str(r.get("activity_title") or ""),
            matched_template_id=r["matched_template_id"],
            matched_template_text=r["matched_template_text"],
            matched_substring=r["matched_substring"],
            matched_char_count=int(r["matched_char_count"]),
            auto_status=r["auto_status"],
            auto_points=int(r["auto_points"]),
            auto_reason=r["auto_reason"],
            manual_status=r["manual_status"],
            manual_points=int(r["manual_points"]) if r["manual_points"] is not None else None,
            manual_reason=r["manual_reason"],
            manual_operator_id=r["manual_operator_id"],
            manual_operator_name=r["manual_operator_name"],
            manual_updated_at=r["manual_updated_at"],
            audit_history_text=r["audit_history_text"],
            dedup_key=r["dedup_key"],
            effective_status=r["effective_status"],
            effective_points=int(r["effective_points"]),
            feishu_detail_record_id=r["feishu_detail_record_id"],
            feishu_need_sync=bool(r["feishu_need_sync"]),
            feishu_synced_at=r["feishu_synced_at"],
        )

    def get_checkin_by_id(self, checkin_id: int) -> CheckinRecord | None:
        row = self._get_conn().execute(
            "SELECT * FROM checkin_records WHERE id = %s", (checkin_id,)
        ).fetchone()
        return self._row_to_checkin(row) if row else None

    def get_checkin_by_primary_msgid(self, msgid: str) -> CheckinRecord | None:
        row = self._get_conn().execute(
            "SELECT * FROM checkin_records WHERE primary_msgid = %s", (msgid,)
        ).fetchone()
        return self._row_to_checkin(row) if row else None

    def get_checkin_by_feishu_record_id(self, feishu_record_id: str) -> CheckinRecord | None:
        row = self._get_conn().execute(
            "SELECT * FROM checkin_records WHERE feishu_detail_record_id = %s",
            (feishu_record_id,),
        ).fetchone()
        return self._row_to_checkin(row) if row else None

    def find_recent_checkin_in_window(
        self,
        *,
        room_id: str,
        parent_id: str,
        window_start: datetime,
        window_end: datetime,
        allowed_action_types: set[str] | None = None,
    ) -> CheckinRecord | None:
        actions = sorted(allowed_action_types) if allowed_action_types is not None else None
        row = self._get_conn().execute(
            """
            SELECT * FROM checkin_records
            WHERE room_id = %s AND parent_id = %s
              AND msg_time BETWEEN %s AND %s
              AND (%s::text[] IS NULL OR action_type = ANY(%s::text[]))
            ORDER BY msg_time DESC, id DESC
            LIMIT 1
            """,
            (room_id, parent_id, window_start, window_end, actions, actions),
        ).fetchone()
        return self._row_to_checkin(row) if row else None

    def find_unpaired_checkin_same_day(
        self,
        *,
        room_id: str,
        parent_id: str,
        biz_date: date,
        need_media: bool,
        media_types: set[str] | None = None,
        required_media_type: str | None = None,
    ) -> CheckinRecord | None:
        rows = self._get_conn().execute(
            """
            SELECT * FROM checkin_records
            WHERE room_id = %s AND parent_id = %s AND biz_date = %s
              AND manual_status = 'none' AND effective_status = 'pending_review'
            ORDER BY msg_time ASC, id ASC
            """,
            (room_id, parent_id, biz_date),
        ).fetchall()
        for row in rows:
            record = self._row_to_checkin(row)
            if _is_unpaired_checkin(
                record, need_media=need_media, media_types=media_types, required_media_type=required_media_type
            ):
                return record
        return None

    def find_valid_checkin_by_dedup_key(
        self, dedup_key: str, *, exclude_checkin_id: int | None = None
    ) -> CheckinRecord | None:
        if exclude_checkin_id is not None:
            row = self._get_conn().execute(
                """
                SELECT * FROM checkin_records
                WHERE dedup_key = %s AND effective_status = 'valid' AND id <> %s
                LIMIT 1
                """,
                (dedup_key, exclude_checkin_id),
            ).fetchone()
        else:
            row = self._get_conn().execute(
                """
                SELECT * FROM checkin_records
                WHERE dedup_key = %s AND effective_status = 'valid'
                LIMIT 1
                """,
                (dedup_key,),
            ).fetchone()
        return self._row_to_checkin(row) if row else None

    def list_checkins_by_dedup_key(self, dedup_key: str) -> list[CheckinRecord]:
        rows = self._get_conn().execute(
            "SELECT * FROM checkin_records WHERE dedup_key = %s ORDER BY msg_time ASC, id ASC",
            (dedup_key,),
        ).fetchall()
        return [self._row_to_checkin(r) for r in rows]

    def list_checkins_for_parent(self, parent_id: str) -> list[CheckinRecord]:
        rows = self._get_conn().execute(
            "SELECT * FROM checkin_records WHERE parent_id = %s ORDER BY msg_time ASC, id ASC",
            (parent_id,),
        ).fetchall()
        return [self._row_to_checkin(r) for r in rows]

    def list_parent_ids_with_checkins(self) -> list[str]:
        rows = self._get_conn().execute(
            "SELECT DISTINCT parent_id FROM checkin_records ORDER BY parent_id ASC"
        ).fetchall()
        return [str(r["parent_id"]) for r in rows if r.get("parent_id")]

    def save_checkin(self, record: CheckinRecord) -> CheckinRecord:
        conn = self._get_conn()
        media_json = json.dumps(
            [m.to_dict() for m in record.media_attachments], ensure_ascii=False
        )
        params = (
            record.summary_title,
            record.parent_id,
            record.display_nickname,
            record.student_name_snapshot,
            record.grade_snapshot,
            record.room_id,
            record.room_name,
            record.biz_date,
            record.live_session_id,
            record.msg_time,
            record.primary_msgid,
            record.related_msgids,
            record.raw_text,
            media_json,
            record.action_type,
            record.activity_title,
            record.matched_template_id,
            record.matched_template_text,
            record.matched_substring,
            record.matched_char_count,
            record.auto_status,
            record.auto_points,
            record.auto_reason,
            record.manual_status,
            record.manual_points,
            record.manual_reason,
            record.manual_operator_id,
            record.manual_operator_name,
            record.manual_updated_at,
            record.audit_history_text,
            record.dedup_key,
            record.effective_status,
            record.effective_points,
            record.feishu_detail_record_id,
            record.feishu_need_sync,
            record.feishu_synced_at,
        )
        if record.id is None:
            row = conn.execute(
                """
                INSERT INTO checkin_records (
                    summary_title, parent_id, display_nickname, student_name_snapshot, grade_snapshot,
                    room_id, room_name, biz_date, live_session_id, msg_time,
                    primary_msgid, related_msgids, raw_text, media_attachments,
                    action_type, activity_title, matched_template_id, matched_template_text, matched_substring, matched_char_count,
                    auto_status, auto_points, auto_reason,
                    manual_status, manual_points, manual_reason, manual_operator_id, manual_operator_name, manual_updated_at, audit_history_text,
                    dedup_key, effective_status, effective_points,
                    feishu_detail_record_id, feishu_need_sync, feishu_synced_at
                )
                VALUES (
                    %s, %s, %s, %s, %s,
                    %s, %s, %s, %s, %s,
                    %s, %s, %s, %s::jsonb,
                    %s, %s, %s, %s, %s, %s,
                    %s, %s, %s,
                    %s, %s, %s, %s, %s, %s, %s,
                    %s, %s, %s,
                    %s, %s, %s
                )
                RETURNING id
                """,
                params,
            ).fetchone()
            record.id = int(row["id"])
        else:
            conn.execute(
                """
                UPDATE checkin_records
                SET summary_title = %s, parent_id = %s, display_nickname = %s,
                    student_name_snapshot = %s, grade_snapshot = %s,
                    room_id = %s, room_name = %s, biz_date = %s, live_session_id = %s, msg_time = %s,
                    primary_msgid = %s, related_msgids = %s, raw_text = %s, media_attachments = %s::jsonb,
                    action_type = %s, activity_title = %s, matched_template_id = %s, matched_template_text = %s,
                    matched_substring = %s, matched_char_count = %s,
                    auto_status = %s, auto_points = %s, auto_reason = %s,
                    manual_status = %s, manual_points = %s, manual_reason = %s,
                    manual_operator_id = %s, manual_operator_name = %s, manual_updated_at = %s,
                    audit_history_text = %s,
                    dedup_key = %s, effective_status = %s, effective_points = %s,
                    feishu_detail_record_id = COALESCE(%s, feishu_detail_record_id),
                    feishu_need_sync = %s, feishu_synced_at = %s
                WHERE id = %s
                """,
                (*params, record.id),
            )
        return record

    def list_checkins_needing_feishu_sync(self, limit: int = 200) -> list[CheckinRecord]:
        rows = self._get_conn().execute(
            "SELECT * FROM checkin_records WHERE feishu_need_sync = TRUE ORDER BY msg_time ASC, id ASC LIMIT %s",
            (limit,),
        ).fetchall()
        return [self._row_to_checkin(r) for r in rows]

    def mark_checkin_feishu_synced(
        self, checkin_id: int, feishu_record_id: str, synced_at: datetime
    ) -> None:
        self._get_conn().execute(
            """
            UPDATE checkin_records
            SET feishu_detail_record_id = %s, feishu_need_sync = FALSE, feishu_synced_at = %s
            WHERE id = %s
            """,
            (feishu_record_id, synced_at, checkin_id),
        )

    def append_audit_log(self, entry: AuditLogEntry) -> AuditLogEntry:
        row = self._get_conn().execute(
            """
            INSERT INTO point_audit_logs (
                checkin_id, parent_id, change_source,
                old_effective_status, new_effective_status,
                old_effective_points, new_effective_points,
                old_manual_status, new_manual_status,
                reason, operator_id, operator_name, extra_diff
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb)
            RETURNING id, created_at
            """,
            (
                entry.checkin_id,
                entry.parent_id,
                entry.change_source,
                entry.old_effective_status,
                entry.new_effective_status,
                entry.old_effective_points,
                entry.new_effective_points,
                entry.old_manual_status,
                entry.new_manual_status,
                entry.reason,
                entry.operator_id,
                entry.operator_name,
                json.dumps(entry.extra_diff, ensure_ascii=False),
            ),
        ).fetchone()
        entry.id = int(row["id"])
        entry.created_at = row["created_at"]
        return entry

    def list_audit_logs_for_checkin(self, checkin_id: int) -> list[AuditLogEntry]:
        rows = self._get_conn().execute(
            "SELECT * FROM point_audit_logs WHERE checkin_id = %s ORDER BY created_at ASC, id ASC",
            (checkin_id,),
        ).fetchall()
        out: list[AuditLogEntry] = []
        for r in rows:
            diff = r["extra_diff"]
            if isinstance(diff, str):
                diff = json.loads(diff)
            out.append(
                AuditLogEntry(
                    id=int(r["id"]),
                    checkin_id=int(r["checkin_id"]),
                    parent_id=r["parent_id"],
                    change_source=r["change_source"],
                    old_effective_status=r["old_effective_status"],
                    new_effective_status=r["new_effective_status"],
                    old_effective_points=r["old_effective_points"],
                    new_effective_points=int(r["new_effective_points"]),
                    old_manual_status=r["old_manual_status"],
                    new_manual_status=r["new_manual_status"],
                    reason=r["reason"],
                    operator_id=r["operator_id"],
                    operator_name=r["operator_name"],
                    extra_diff=diff or {},
                    created_at=r["created_at"],
                )
            )
        return out
