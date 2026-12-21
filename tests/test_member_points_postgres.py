"""PostgreSQL 回归测试，使用 MEMBER_POINTS_TEST_DATABASE_URL 指定测试数据库。"""

from __future__ import annotations

import os
import unittest
from datetime import date, datetime, timezone
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4
from zoneinfo import ZoneInfo

from member_points.bootstrap import seed_default_templates_if_empty
from member_points.engine import PointsEngine
from member_points.ingestor import ArchiveIngestor, CURSOR_WECOM_SEQ
from member_points.models import (
    ActionType,
    ActivityTemplate,
    CheckinStatus,
    LiveSession,
    ManualStatus,
    RawMessage,
    RoomConfig,
)
from member_points.reprocess import reprocess_raw
from member_points.repository import PostgresPointsRepository


class FakeSDK:
    def __init__(self, rows):
        self.rows = rows

    def get_chat_data(self, seq, limit):
        return [row for row in self.rows if row["seq"] > seq][:limit]


def text_row(
    seq, msgid, sender="parent-a", text="每日小知识问答第1天已完成；第1题：答案"
):
    timestamp = datetime(2026, 12, 16, 10, seq, tzinfo=ZoneInfo("Asia/Shanghai"))
    return {
        "seq": seq,
        "decrypted_chat_msg": {
            "msgid": msgid,
            "roomid": "room",
            "from": sender,
            "msgtime": int(timestamp.timestamp() * 1000),
            "msgtype": "text",
            "text": {"content": text},
        },
    }


@unittest.skipUnless(
    os.environ.get("MEMBER_POINTS_TEST_DATABASE_URL"), "未配置 PostgreSQL 测试数据库"
)
class TestMemberPointsPostgres(unittest.TestCase):
    def setUp(self):
        import psycopg
        from psycopg import sql
        from psycopg.conninfo import make_conninfo

        db_url = os.environ["MEMBER_POINTS_TEST_DATABASE_URL"]
        schema = f"test_member_points_{uuid4().hex}"
        admin = psycopg.connect(db_url, autocommit=True)
        self.addCleanup(admin.close)
        admin.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
        self.addCleanup(
            admin.execute,
            sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)),
        )
        self.repo = PostgresPointsRepository(
            make_conninfo(db_url, options=f"-c search_path={schema}")
        )
        self.addCleanup(self.repo.close)
        self.repo.apply_schema_file(
            Path(__file__).resolve().parents[1] / "sql/001_init_member_points.sql"
        )
        seed_default_templates_if_empty(self.repo)
        self.repo.upsert_room(RoomConfig(room_id="room", room_name="测试群"))
        self.engine = PointsEngine(self.repo)
        self.ingestor = ArchiveIngestor(repo=self.repo, engine=self.engine)

    def test_reprocess_preserves_review_history_and_feishu_links(self):
        rows = [
            text_row(1, "first"),
            text_row(2, "reviewed"),
            text_row(3, "auto", sender="parent-b"),
        ]
        self.ingestor.ingest_sdk_batches(FakeSDK(rows))
        first = self.repo.get_checkin_by_primary_msgid("first")
        reviewed = self.repo.get_checkin_by_primary_msgid("reviewed")
        auto = self.repo.get_checkin_by_primary_msgid("auto")
        self.engine.apply_manual_review(
            checkin_id=reviewed.id,
            manual_status=ManualStatus.APPROVED,
            manual_points=7,
            reason="人工核实有效",
            operator_id="operator",
            operator_name="审核员",
        )
        now = datetime.now(timezone.utc)
        self.repo.mark_parent_feishu_synced("parent-a", "feishu-parent", now)
        self.repo.mark_checkin_feishu_synced(reviewed.id, "feishu-reviewed", now)
        self.repo.mark_checkin_feishu_synced(auto.id, "feishu-auto", now)
        before = self.repo.get_checkin_by_id(reviewed.id)
        old_logs = self.repo.list_audit_logs_for_checkin(reviewed.id)
        old_first_logs = self.repo.list_audit_logs_for_checkin(first.id)
        session = self.repo.upsert_live_session(
            LiveSession(None, "live", "直播", date(2026, 12, 16))
        )
        self.repo.set_live_watch_record(session.id, "parent-a", 35, True)
        template = next(
            t
            for t in self.repo.list_active_templates()
            if t.action_type == ActionType.MEIRIYISHI
        )
        template.points_value = 8
        self.repo.upsert_template(template)

        result = reprocess_raw(self.repo, merge_window_seconds=180)
        after = self.repo.get_checkin_by_id(reviewed.id)
        for field in (
            "manual_status",
            "manual_points",
            "manual_reason",
            "manual_operator_id",
            "manual_operator_name",
            "manual_updated_at",
            "audit_history_text",
            "feishu_detail_record_id",
            "effective_status",
            "effective_points",
        ):
            self.assertEqual(getattr(after, field), getattr(before, field), field)
        self.assertEqual(self.repo.list_audit_logs_for_checkin(reviewed.id), old_logs)
        self.assertEqual(
            self.repo.list_audit_logs_for_checkin(first.id), old_first_logs
        )
        self.assertEqual(
            self.repo.get_checkin_by_id(first.id).effective_status,
            CheckinStatus.DUPLICATE,
        )
        self.assertEqual(self.repo.get_checkin_by_id(auto.id).effective_points, 8)
        self.assertEqual(
            self.repo.get_checkin_by_id(auto.id).feishu_detail_record_id, "feishu-auto"
        )
        self.assertEqual(
            self.repo.get_parent("parent-a").feishu_summary_record_id, "feishu-parent"
        )
        self.assertEqual(
            self.repo.get_parent_live_watch_qualifications("parent-a"),
            {session.id: True},
        )
        self.assertEqual(result["total_points_awarded"], 15)
        self.assertEqual(self.repo.get_cursor(CURSOR_WECOM_SEQ)[0], 3)
        auto_logs = self.repo.list_audit_logs_for_checkin(auto.id)
        self.assertEqual(auto_logs[-1].change_source, "rule_recalc")
        self.assertEqual(
            (auto_logs[-1].old_effective_points, auto_logs[-1].new_effective_points),
            (5, 8),
        )
        reprocess_raw(self.repo, merge_window_seconds=180)
        self.assertEqual(self.repo.list_audit_logs_for_checkin(auto.id), auto_logs)
        reprocess_raw(self.repo, merge_window_seconds=180, reset_templates=True)
        self.assertEqual(self.repo.get_checkin_by_id(reviewed.id).effective_points, 7)
        self.assertEqual(self.repo.get_checkin_by_id(auto.id).effective_points, 5)
        self.assertEqual(self.repo.list_audit_logs_for_checkin(reviewed.id), old_logs)

    def test_ingest_failure_rolls_back_message_and_retries(self):
        sdk = FakeSDK([text_row(1, "new")])
        with patch.object(
            self.engine, "recalculate_parent_summary", side_effect=RuntimeError("中断")
        ):
            with self.assertRaises(RuntimeError):
                self.ingestor.ingest_sdk_batches(sdk)
        self.assertEqual(self.repo.get_raw_message("new").process_status, "pending")
        self.assertIsNone(self.repo.get_checkin_by_primary_msgid("new"))
        self.assertIsNone(self.repo.get_parent("parent-a"))
        self.assertEqual(self.repo.get_cursor(CURSOR_WECOM_SEQ)[0], 0)
        # 即使企微下一次不再返回这条消息，仍可从 PostgreSQL 补算。
        self.ingestor.ingest_sdk_batches(FakeSDK([]))
        self.assertEqual(self.repo.get_parent("parent-a").total_points, 5)
        self.assertEqual(self.repo.get_raw_message("new").process_status, "matched")
        self.assertEqual(self.repo.get_cursor(CURSOR_WECOM_SEQ)[0], 0)
        self.ingestor.ingest_sdk_batches(sdk, start_seq=0)
        self.assertEqual(self.repo.get_parent("parent-a").total_points, 5)
        self.assertEqual(self.repo.get_cursor(CURSOR_WECOM_SEQ)[0], 1)

    def test_media_merge_failure_and_reprocess_preserve_message_links(self):
        text = text_row(
            1, "text", text="日积跬步，以至千里，养成输出习惯，说题打卡第1天"
        )
        video = text_row(2, "video")
        dec = video["decrypted_chat_msg"]
        dec.pop("text")
        dec.update(
            msgtype="video", video={"sdkfileid": "video-id", "md5sum": "video-md5"}
        )
        self.ingestor.ingest_sdk_batches(FakeSDK([text]))
        original = self.repo.get_checkin_by_primary_msgid("text")
        self.assertEqual(original.effective_status, CheckinStatus.PENDING_REVIEW)
        with patch.object(
            self.engine,
            "recalculate_parent_summary",
            side_effect=RuntimeError("合并中断"),
        ):
            with self.assertRaises(RuntimeError):
                self.ingestor.ingest_sdk_batches(FakeSDK([video]))
        self.assertEqual(self.repo.get_raw_message("video").process_status, "pending")
        self.assertEqual(self.repo.get_checkin_by_id(original.id), original)
        self.assertEqual(self.repo.get_cursor(CURSOR_WECOM_SEQ)[0], 1)

        self.ingestor.ingest_sdk_batches(FakeSDK([video]))
        after = self.repo.get_checkin_by_id(original.id)
        self.assertEqual(after.effective_points, 10)
        self.assertEqual(after.related_msgids, ["video"])
        self.assertEqual(
            self.repo.get_raw_message("video").process_status, "merged_media"
        )
        template = next(
            t
            for t in self.repo.list_active_templates()
            if t.action_type == ActionType.SHUOTI
        )
        template.points_value = 12
        self.repo.upsert_template(template)
        reprocess_raw(self.repo, merge_window_seconds=180)
        after = self.repo.get_checkin_by_id(original.id)
        self.assertEqual(after.effective_points, 12)
        self.assertEqual(after.related_msgids, ["video"])
        self.assertEqual(len(after.media_attachments), 1)
        self.assertEqual(self.repo.get_parent("parent-a").total_points, 12)
        self.assertEqual(len(self.repo.list_checkins_for_parent("parent-a")), 1)

    def test_recover_legacy_unfinished_messages_with_advanced_cursor(self):
        for seq, status in enumerate(("pending", "matched", "merged_media"), 1):
            row = text_row(seq, f"legacy-{seq}", sender=f"parent-{seq}")
            dec = row["decrypted_chat_msg"]
            msg_time = datetime.fromtimestamp(dec["msgtime"] / 1000, tz=timezone.utc)
            self.repo.save_raw_message(
                RawMessage(
                    msgid=dec["msgid"],
                    seq=seq,
                    room_id="room",
                    room_name="测试群",
                    sender_id=dec["from"],
                    sender_wx_name="",
                    sender_group_nick="",
                    msg_type="text",
                    msg_time=msg_time,
                    biz_date=date(2026, 12, 16),
                    text_content=dec["text"]["content"],
                    process_status=status,
                    raw_payload=dec,
                )
            )
        self.repo.save_cursor(CURSOR_WECOM_SEQ, 10)
        result = self.ingestor.ingest_sdk_batches(FakeSDK([]))
        self.assertEqual(result["recovered_raw_messages"], 3)
        for seq in range(1, 4):
            self.assertEqual(
                self.repo.get_raw_message(f"legacy-{seq}").process_status, "matched"
            )
            self.assertEqual(self.repo.get_parent(f"parent-{seq}").total_points, 5)
        self.assertEqual(self.repo.get_cursor(CURSOR_WECOM_SEQ)[0], 10)
        self.assertEqual(
            self.ingestor.ingest_sdk_batches(FakeSDK([]))["recovered_raw_messages"], 0
        )

    def test_reprocess_failure_rolls_back_all_changes(self):
        self.ingestor.ingest_sdk_batches(FakeSDK([text_row(1, "new")]))
        rec = self.repo.get_checkin_by_primary_msgid("new")
        self.engine.apply_manual_review(
            checkin_id=rec.id, manual_status=ManualStatus.ADJUSTED, manual_points=9
        )
        before = self.repo.get_checkin_by_id(rec.id)
        logs = self.repo.list_audit_logs_for_checkin(rec.id)
        with patch.object(self.repo, "save_checkin", side_effect=RuntimeError("中断")):
            with self.assertRaises(RuntimeError):
                reprocess_raw(self.repo, merge_window_seconds=180, reset_templates=True)
        self.assertEqual(self.repo.get_checkin_by_id(rec.id), before)
        self.assertEqual(self.repo.list_audit_logs_for_checkin(rec.id), logs)
        self.assertEqual(self.repo.get_parent("parent-a").total_points, 9)

    def test_reprocess_matches_new_template_and_preserves_manual_rejection(self):
        unfamiliar = "天空晴朗万里无云"
        self.ingestor.ingest_sdk_batches(
            FakeSDK(
                [
                    text_row(1, "unmatched", sender="parent-b", text=unfamiliar),
                    text_row(2, "rejected"),
                ]
            )
        )
        self.assertIsNone(self.repo.get_checkin_by_primary_msgid("unmatched"))
        rec = self.repo.get_checkin_by_primary_msgid("rejected")
        self.engine.apply_manual_review(
            checkin_id=rec.id, manual_status=ManualStatus.REJECTED, reason="重复提交"
        )
        old_logs = self.repo.list_audit_logs_for_checkin(rec.id)
        self.repo.upsert_template(
            ActivityTemplate(None, ActionType.MEIRIYISHI, "新活动", unfamiliar, 6)
        )

        reprocess_raw(self.repo, merge_window_seconds=180)
        self.assertEqual(self.repo.get_parent("parent-b").total_points, 6)
        self.assertEqual(
            self.repo.get_raw_message("unmatched").process_status, "matched"
        )
        self.assertEqual(
            self.repo.get_checkin_by_id(rec.id).effective_status, CheckinStatus.REJECTED
        )
        self.assertEqual(self.repo.get_checkin_by_id(rec.id).manual_reason, "重复提交")
        self.assertEqual(self.repo.list_audit_logs_for_checkin(rec.id), old_logs)

    def test_live_screenshot_reprocess_and_delayed_media_pairing(self):
        share_text = "张小宝同学已分享，并按要求保留分享记录、在群内发送截图"
        row = text_row(1, "share", text=share_text)
        dec = row["decrypted_chat_msg"]
        dec.pop("text")
        dec.update(
            msgtype="mixed",
            mixed={
                "item": [
                    {"type": "text", "content": {"content": share_text}},
                    {"type": "video", "content": {"sdkfileid": "video"}},
                ]
            },
        )
        self.ingestor.ingest_sdk_batches(FakeSDK([row]))
        record = self.repo.get_checkin_by_primary_msgid("share")
        self.assertEqual(record.effective_status, CheckinStatus.PENDING_REVIEW)

        # 模拟旧版误判为有效的数据，历史重算应按新的截图规则纠正。
        record.auto_status = record.effective_status = CheckinStatus.VALID
        record.auto_points = record.effective_points = 10
        self.repo.save_checkin(record)
        self.engine.recalculate_parent_summary(record.parent_id)
        reprocess_raw(self.repo, merge_window_seconds=180)
        self.assertEqual(self.repo.get_checkin_by_id(record.id).effective_points, 0)
        self.assertEqual(self.repo.get_parent(record.parent_id).total_points, 0)

        shot = text_row(10, "shot")
        dec = shot["decrypted_chat_msg"]
        dec.pop("text")
        dec.update(msgtype="image", image={"sdkfileid": "screenshot"})
        self.ingestor.ingest_sdk_batches(FakeSDK([shot]))
        updated = self.repo.get_checkin_by_id(record.id)
        self.assertEqual(updated.related_msgids, ["shot"])
        self.assertEqual(updated.effective_points, 10)

        video = text_row(11, "another-video")
        dec = video["decrypted_chat_msg"]
        dec.pop("text")
        dec["msgtime"] = row["decrypted_chat_msg"]["msgtime"] + 120_000
        dec.update(msgtype="video", video={"sdkfileid": "another-video"})
        self.ingestor.ingest_sdk_batches(FakeSDK([video]))
        self.assertEqual(
            self.repo.get_checkin_by_id(record.id).related_msgids, ["shot"]
        )
        self.assertEqual(self.repo.get_parent(record.parent_id).total_points, 10)
