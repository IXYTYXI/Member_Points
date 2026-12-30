"""基于原始消息重算机器判定，保留积分明细及人工复核历史。"""

from __future__ import annotations

from copy import deepcopy
from dataclasses import replace
from datetime import datetime

from member_points.bootstrap import seed_default_templates_if_empty
from member_points.engine import (
    DEFAULT_ACTION_DEDUP_SCOPE,
    PointsEngine,
    build_base_dedup_key,
    build_summary_title,
    is_unverified_sender_id,
    TZ_SH,
)
from member_points.ingestor import ArchiveIngestor
from member_points.models import (
    AuditLogEntry,
    CheckinRecord,
    CheckinStatus,
    DedupScope,
    ManualStatus,
)
from member_points.repository import InMemoryPointsRepository, PostgresPointsRepository


def reprocess_raw(
    repo: PostgresPointsRepository,
    *,
    merge_window_seconds: int,
    reset_templates: bool = False,
) -> dict[str, int]:
    """在一次事务内重算并更新原有明细、审计和飞书映射。"""
    with repo.transaction():
        conn = repo._get_conn()
        conn.execute(
            "ALTER TABLE checkin_records ADD COLUMN IF NOT EXISTS activity_title TEXT NOT NULL DEFAULT ''"
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS parent_room_points (
                parent_id                       TEXT NOT NULL REFERENCES parents(parent_id) ON DELETE CASCADE,
                room_id                         TEXT NOT NULL,
                room_name                       TEXT NOT NULL DEFAULT '',
                display_nickname                TEXT NOT NULL DEFAULT '',
                wx_nickname                     TEXT NOT NULL DEFAULT '',
                student_name                    TEXT NOT NULL DEFAULT '',
                grade                           TEXT NOT NULL DEFAULT '',
                shuoti_count                    INT NOT NULL DEFAULT 0,
                shuoti_points                   INT NOT NULL DEFAULT 0,
                meiriyishi_count                INT NOT NULL DEFAULT 0,
                meiriyishi_points               INT NOT NULL DEFAULT 0,
                live_share_count                INT NOT NULL DEFAULT 0,
                live_share_points               INT NOT NULL DEFAULT 0,
                live_review_count               INT NOT NULL DEFAULT 0,
                live_review_points              INT NOT NULL DEFAULT 0,
                today_points                    INT NOT NULL DEFAULT 0,
                week_points                     INT NOT NULL DEFAULT 0,
                month_points                    INT NOT NULL DEFAULT 0,
                total_points                    INT NOT NULL DEFAULT 0,
                points_source_summary           TEXT NOT NULL DEFAULT '',
                last_checkin_at                 TIMESTAMPTZ,
                feishu_room_summary_record_id   TEXT UNIQUE,
                feishu_need_sync                BOOLEAN NOT NULL DEFAULT TRUE,
                feishu_synced_at                TIMESTAMPTZ,
                created_at                      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                updated_at                      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                PRIMARY KEY (parent_id, room_id)
            )
            """
        )
        conn.execute(
            "ALTER TABLE activity_templates DROP CONSTRAINT IF EXISTS activity_templates_dedup_scope_check"
        )
        conn.execute(
            "ALTER TABLE activity_templates ADD CONSTRAINT activity_templates_dedup_scope_check "
            "CHECK (dedup_scope IN ('daily', 'live_session', 'per_video', 'per_message'))"
        )
        if reset_templates:
            # 外键 ON DELETE SET NULL，仅清除模板配置；明细及审计记录仍保留。
            conn.execute("DELETE FROM activity_templates")
        seed_default_templates_if_empty(repo)

        records = [
            repo._row_to_checkin(row)
            for row in conn.execute(
                "SELECT * FROM checkin_records ORDER BY id"
            ).fetchall()
        ]
        original_records = {rec.primary_msgid: rec for rec in records}
        raw_messages = [
            repo._row_to_raw_message(row)
            for row in conn.execute(
                "SELECT * FROM raw_messages ORDER BY seq"
            ).fetchall()
        ]
        parents = [
            repo._row_to_parent(row)
            for row in conn.execute("SELECT * FROM parents").fetchall()
        ]
        original_parents = {parent.parent_id: parent for parent in parents}

        # 先在内存仓储计算结果，避免旧的有效记录占用新的去重键。
        replay = InMemoryPointsRepository()
        replay.rooms = repo.get_active_rooms()
        replay.templates = {tpl.id: tpl for tpl in repo.list_active_templates()}
        replay.raw_messages = {msg.msgid: msg for msg in deepcopy(raw_messages)}
        replay.parents = deepcopy(original_parents)
        replay._next_checkin_id = (
            max((rec.id or 0 for rec in original_records.values()), default=0) + 1
        )
        engine = PointsEngine(replay)
        ingestor = ArchiveIngestor(
            repo=replay, engine=engine, merge_window_seconds=merge_window_seconds
        )
        reference_date = datetime.now(TZ_SH).date()

        # 已有关联的图文、视频一起重判，保持历史明细的身份与证据归属。
        related_ids = {
            msgid for rec in original_records.values() for msgid in rec.related_msgids
        }
        media_tokens = {
            item.sdkfileid: item.feishu_file_token
            for rec in original_records.values()
            for item in rec.media_attachments
            if item.sdkfileid and item.feishu_file_token
        }

        def recalculate_existing(original: CheckinRecord) -> None:
            rec = deepcopy(original)
            primary = replay.raw_messages[rec.primary_msgid]
            room = replay.rooms.get(primary.room_id)
            if rec.manual_status != ManualStatus.NONE:
                rec.dedup_key = None  # 人工结果稍后按新规则重新占用去重键。
            if primary.is_revoked or room is None:
                rec.auto_status = CheckinStatus.REJECTED
                rec.auto_points = 0
                rec.auto_reason = (
                    "家长已撤回原群消息"
                    if primary.is_revoked
                    else "来源群当前未启用积分"
                )
                rec.matched_template_id = None
                if rec.manual_status == ManualStatus.NONE:
                    rec.effective_status = CheckinStatus.REJECTED
                    rec.effective_points = 0
                replay.save_checkin(rec)
            else:
                evidence = [primary] + [
                    replay.raw_messages[mid]
                    for mid in rec.related_msgids
                    if mid in replay.raw_messages
                ]
                evidence = sorted(
                    (msg for msg in evidence if not msg.is_revoked),
                    key=lambda msg: msg.seq,
                )
                text = next(
                    (
                        msg.text_content
                        for msg in reversed(evidence)
                        if msg.text_content.strip()
                    ),
                    "",
                )
                combined = replace(
                    primary,
                    text_content=text,
                    media_items=[item for msg in evidence for item in msg.media_items],
                )
                rec.raw_text = ""
                rec.media_attachments = []
                engine.evaluate_and_record_checkin(
                    msg=combined,
                    room=room,
                    parent=replay.parents[rec.parent_id],
                    identity_unverified=is_unverified_sender_id(primary.sender_id),
                    existing_record=rec,
                    reference_date=reference_date,
                )
                if (primary.raw_payload or {}).get("source") == "legacy_video_bitable":
                    transcript_note = str((primary.raw_payload or {}).get("display_note") or "").strip()
                    if transcript_note:
                        rec.raw_text = transcript_note
                    rec.auto_reason = "12-10~12-15历史说题视频回补（待人工核验通过后计10分）"

            if rec.manual_status != ManualStatus.NONE:
                tpl = replay.templates.get(rec.matched_template_id)
                base_key = build_base_dedup_key(
                    parent_id=rec.parent_id,
                    action_type=rec.action_type,
                    dedup_scope=(
                        tpl.dedup_scope
                        if tpl
                        else DEFAULT_ACTION_DEDUP_SCOPE.get(
                            rec.action_type, DedupScope.DAILY
                        )
                    ),
                    biz_date=rec.biz_date,
                    live_session_id=rec.live_session_id,
                    matched_template_id=rec.matched_template_id,
                    primary_msgid=rec.primary_msgid,
                )
                if base_key is None and original.dedup_key:
                    base_key = original.dedup_key.split("|manual_override:")[0]
                rec.dedup_key = base_key
                if (
                    rec.effective_status == CheckinStatus.VALID
                    and base_key
                    and replay.find_valid_checkin_by_dedup_key(
                        base_key, exclude_checkin_id=rec.id
                    )
                ):
                    rec.dedup_key = f"{base_key}|manual_override:{rec.id}"
            rec.summary_title = build_summary_title(
                msg_time=rec.msg_time,
                room_name=rec.room_name,
                action_type=rec.action_type,
                effective_status=rec.effective_status,
                effective_points=rec.effective_points,
            )
            replay.save_checkin(rec)
            primary.process_status = "matched"
            for msgid in rec.related_msgids:
                if msgid in replay.raw_messages:
                    replay.raw_messages[msgid].process_status = (
                        "merged_media"
                        if replay.raw_messages[msgid].media_items
                        else "matched"
                    )

        # 人工裁决优先于机器重算，仍保留原始人工分值、操作人及时间。
        for rec in original_records.values():
            if rec.manual_status != ManualStatus.NONE:
                recalculate_existing(rec)

        for msg in replay.raw_messages.values():
            original = original_records.get(msg.msgid)
            if original is not None:
                if original.manual_status == ManualStatus.NONE:
                    recalculate_existing(original)
            elif msg.msgid not in related_ids and msg.msg_type != "revoke":
                room = replay.rooms.get(msg.room_id)
                if room is not None:
                    ingestor.process_raw_message(
                        msg, room, reference_date=reference_date
                    )

        # 释放旧有效键，再写入最终状态。事务失败会整体回滚，不留中间结果。
        conn.execute(
            "UPDATE checkin_records SET effective_status = 'rejected', effective_points = 0 WHERE effective_status = 'valid'"
        )
        for parent_id, parent in replay.parents.items():
            if parent_id not in original_parents:
                repo.save_parent(parent)

        engine = PointsEngine(repo)
        for rec in replay.checkins.values():
            original = original_records.get(rec.primary_msgid)
            if original is None:
                rec.id = None
            for item in rec.media_attachments:
                if not item.feishu_file_token:
                    item.feishu_file_token = media_tokens.get(item.sdkfileid, "")
            rec.feishu_need_sync = True
            rec = repo.save_checkin(rec)
            if original and (original.effective_status, original.effective_points) != (
                rec.effective_status,
                rec.effective_points,
            ):
                repo.append_audit_log(
                    AuditLogEntry(
                        id=None,
                        checkin_id=rec.id,
                        parent_id=rec.parent_id,
                        change_source="rule_recalc",
                        old_effective_status=original.effective_status,
                        new_effective_status=rec.effective_status,
                        old_effective_points=original.effective_points,
                        new_effective_points=rec.effective_points,
                        old_manual_status=original.manual_status,
                        new_manual_status=rec.manual_status,
                        reason="按最新模板规则重算积分",
                        operator_name="系统重算",
                    )
                )
                rec.audit_history_text = engine._build_audit_history_text(rec.id)
                repo.save_checkin(rec)

        for raw in raw_messages:
            processed = replay.raw_messages[raw.msgid]
            if raw.process_status != processed.process_status:
                repo.save_raw_message(processed)
        for parent_id in replay.parents:
            engine.recalculate_parent_summary(parent_id, reference_date=reference_date)

        scored = conn.execute(
            "SELECT count(*) AS parents_scored, COALESCE(sum(total_points), 0) AS sum_pts "
            "FROM parents WHERE total_points > 0"
        ).fetchone()
        return {
            "replayed_raw_messages": len(raw_messages),
            "parents_scored": int(scored["parents_scored"]),
            "total_points_awarded": int(scored["sum_pts"]),
        }
