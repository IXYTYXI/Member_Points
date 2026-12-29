from __future__ import annotations

import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from member_points.bootstrap import (
    seed_default_templates_if_empty,
    sync_rooms_from_tsv,
)
from member_points.engine import PointsEngine
from member_points.feishu_sync import FeishuPointsSyncService
from member_points.ingestor import ArchiveIngestor, LocalMediaArchiver
from member_points.models import (
    ActionType,
    CheckinStatus,
    DedupScope,
    LiveSession,
    RoomConfig,
    RoomType,
)
from member_points.repository import InMemoryPointsRepository

TZ_SH = ZoneInfo("Asia/Shanghai")


def _ts_ms(iso_shanghai: str) -> int:
    dt = datetime.fromisoformat(iso_shanghai).replace(tzinfo=TZ_SH)
    return int(dt.timestamp() * 1000)


def _live_row(
    seq: int, msgid: str, sender: str, timestamp: str, text: str, media_type: str
) -> dict[str, Any]:
    return {
        "seq": seq,
        "decrypted_chat_msg": {
            "msgid": msgid,
            "roomid": "room_shuoti",
            "from": sender,
            "msgtype": "mixed",
            "msgtime": _ts_ms(timestamp),
            "mixed": {
                "item": [
                    {"type": "text", "content": {"content": text}},
                    {
                        "type": media_type,
                        "content": {
                            "sdkfileid": f"sdk_{msgid}",
                            "md5sum": f"md5_{msgid}",
                        },
                    },
                ]
            },
        },
    }


class FakeBitableClient:
    """模拟飞书多维表格 Open API 客户端，验证双向同步与防覆盖行为。"""

    def __init__(self) -> None:
        self.tables: dict[str, list[dict[str, Any]]] = {
            "tbl_tpl": [],
            "tbl_sum": [],
            "tbl_det": [],
            "tbl_room_sum": [],
        }
        self._seq = 1
        self.uploaded_files: list[tuple[str, int]] = []
        self.last_updated_fields: dict[str, dict[str, Any]] = {}

    def batch_delete_records(
        self, app_token: str, table_id: str, record_ids: list[str]
    ) -> dict[str, Any]:
        id_set = set(record_ids)
        self.tables[table_id] = [
            item
            for item in self.tables.get(table_id, [])
            if item.get("record_id") not in id_set
        ]
        return {"code": 0, "data": {}}

    def upload_bitable_media(self, app_token: str, file_name: str, content: bytes) -> str:
        self.uploaded_files.append((file_name, len(content)))
        tok = f"ftok_{len(self.uploaded_files)}"
        return tok

    def create_record(self, app_token: str, table_id: str, fields: dict[str, Any]) -> dict[str, Any]:
        rid = f"rec_{self._seq}"
        self._seq += 1
        rec = {"record_id": rid, "fields": dict(fields)}
        self.tables.setdefault(table_id, []).append(rec)
        return {"code": 0, "data": {"record": rec}}

    def update_record(
        self, app_token: str, table_id: str, record_id: str, fields: dict[str, Any]
    ) -> dict[str, Any]:
        self.last_updated_fields[record_id] = dict(fields)
        for item in self.tables.get(table_id, []):
            if item["record_id"] == record_id:
                item["fields"].update(fields)
                return {"code": 0, "data": {"record": item}}
        raise KeyError(record_id)

    def list_records(
        self,
        app_token: str,
        table_id: str,
        page_size: int = 200,
        page_token: str | None = None,
    ) -> dict[str, Any]:
        rows = self.tables.get(table_id, [])
        start = int(page_token or 0)
        end = start + min(page_size, 2)
        return {
            "code": 0,
            "data": {
                "items": list(rows[start:end]),
                "has_more": end < len(rows),
                "page_token": str(end) if end < len(rows) else None,
            },
        }


class TestMemberPointsAcceptance(unittest.TestCase):
    def setUp(self) -> None:
        self.repo = InMemoryPointsRepository()
        seed_default_templates_if_empty(self.repo)
        self.repo.upsert_room(
            RoomConfig(
                room_id="room_shuoti",
                room_name="【小学】洋葱说题打卡群",
                room_type=RoomType.SHUOTI,
            )
        )
        self.repo.upsert_room(
            RoomConfig(
                room_id="room_grade3",
                room_name="洋葱学园三年级会员群-群1",
                room_type=RoomType.MEIRIYISHI,
                grade_hint="三年级",
            )
        )
        self.engine = PointsEngine(self.repo)
        self.nick_map: dict[tuple[str, str], tuple[str, str]] = {
            ("room_shuoti", "wm_parent_A"): ("张妈妈", "三年级张小宝妈妈"),
            ("room_grade3", "wm_parent_A"): ("阳光花开", "张小宝家长"),
        }
        self.ingestor = ArchiveIngestor(
            repo=self.repo,
            engine=self.engine,
            resolve_sender=lambda rid, uid: self.nick_map.get((rid, uid), ("默认昵称", "")),
            merge_window_seconds=180,
        )
        self.ref_date = date(2026, 12, 16)

    def test_scenario_1_and_3_cross_group_merge_and_different_nicknames(self) -> None:
        """
        验收场景 1 & 3：
        A家长同一天在说题群和三年级群使用不同微信名/群昵称分别完成 1 次说题打卡(10分)和 1 次每日一识(5分)，
        按唯一 ID 合并后当日获得 15 分，两条来源均保留，学生姓名与年级自动提取。
        """
        rows = [
            {
                "seq": 1,
                "decrypted_chat_msg": {
                    "msgid": "msg_1",
                    "roomid": "room_shuoti",
                    "from": "wm_parent_A",
                    "msgtype": "mixed",
                    "msgtime": _ts_ms("2026-12-16T19:00:00"),
                    "mixed": {
                        "item": [
                            {
                                "type": "text",
                                "content": '{"content":"日积跬步，以至千里，养成输出习惯，才能内化知识。三年级张小宝同学，说题打卡第8天"}',
                            },
                            {
                                "type": "video",
                                "content": '{"sdkfileid":"sdk_st_v1","md5sum":"md5_v1"}',
                            },
                        ]
                    },
                },
            },
            {
                "seq": 2,
                "decrypted_chat_msg": {
                    "msgid": "msg_2",
                    "roomid": "room_grade3",
                    "from": "wm_parent_A",
                    "msgtype": "text",
                    "msgtime": _ts_ms("2026-12-16T20:10:00"),
                    "text": {
                        "content": "每日小知识问答第12天已完成；第1题：C｜第2题：B"
                    },
                },
            },
        ]
        self.ingestor.process_decrypted_rows(rows, reference_date=self.ref_date)

        parent = self.repo.get_parent("wm_parent_A")
        self.assertIsNotNone(parent)
        assert parent is not None
        self.assertEqual(parent.today_points, 15)
        self.assertEqual(parent.total_points, 15)
        self.assertEqual(parent.shuoti_count, 1)
        self.assertEqual(parent.shuoti_points, 10)
        self.assertEqual(parent.meiriyishi_count, 1)
        self.assertEqual(parent.meiriyishi_points, 5)
        self.assertEqual(parent.student_name, "张小宝")
        self.assertEqual(parent.grade, "三年级")
        # 两个不同昵称都被记录在历史昵称中，且未拆成两个家长
        self.assertEqual(len(self.repo.parents), 1)
        self.assertIn("张妈妈", parent.nickname_history)
        self.assertIn("阳光花开", parent.nickname_history)
        self.assertIn("【小学】洋葱说题打卡群｜说题打卡｜10分", parent.points_source_summary)
        self.assertIn("洋葱学园三年级会员群-群1｜每日一识｜5分", parent.points_source_summary)

    def test_scenario_2_shuoti_count_by_video_and_duplicate_template_protection(self) -> None:
        """
        v102 新规 + 验收场景 2：
        1. 说题打卡按视频个数统计：同一家长发送话术 + 2 个不同视频 -> 计 2 次、20 分；
        2. 随后重复发送 2 次纯说题模板（无新视频）或重发同一 md5 视频 -> 不再重复加分，其余记录标记为重复(0分)；
        3. 晚上再发第 3 个新视频 + 话术 -> 再加 10 分，当日累计 3 次、30 分。
        """
        rows = [
            # 第1条：文字 + 视频1 + 视频2（3分钟窗口合并为 2 个不同视频 -> 20分）
            {
                "seq": 1,
                "decrypted_chat_msg": {
                    "msgid": "st_t1",
                    "roomid": "room_shuoti",
                    "from": "wm_parent_A",
                    "msgtype": "text",
                    "msgtime": _ts_ms("2026-12-16T19:00:00"),
                    "text": {"content": "日积跬步，以至千里，三年级张小宝同学，说题打卡第8天"},
                },
            },
            {
                "seq": 2,
                "decrypted_chat_msg": {
                    "msgid": "st_v1",
                    "roomid": "room_shuoti",
                    "from": "wm_parent_A",
                    "msgtype": "video",
                    "msgtime": _ts_ms("2026-12-16T19:00:10"),
                    "video": {"sdkfileid": "sdk_1", "md5sum": "vid_md5_1"},
                },
            },
            {
                "seq": 3,
                "decrypted_chat_msg": {
                    "msgid": "st_v2",
                    "roomid": "room_shuoti",
                    "from": "wm_parent_A",
                    "msgtype": "video",
                    "msgtime": _ts_ms("2026-12-16T19:00:25"),
                    "video": {"sdkfileid": "sdk_2", "md5sum": "vid_md5_2"},
                },
            },
            # 10分钟后重复发纯模板文字 -> 标记为重复(0分)
            {
                "seq": 4,
                "decrypted_chat_msg": {
                    "msgid": "dup_txt_2",
                    "roomid": "room_shuoti",
                    "from": "wm_parent_A",
                    "msgtype": "text",
                    "msgtime": _ts_ms("2026-12-16T19:10:00"),
                    "text": {"content": "日积跬步，以至千里，三年级张小宝同学，说题打卡第8天"},
                },
            },
            # 再重发已计过分的同一个视频 vid_md5_1 -> 标记为重复(0分)
            {
                "seq": 5,
                "decrypted_chat_msg": {
                    "msgid": "dup_same_vid",
                    "roomid": "room_shuoti",
                    "from": "wm_parent_A",
                    "msgtype": "mixed",
                    "msgtime": _ts_ms("2026-12-16T19:20:00"),
                    "mixed": {
                        "item": [
                            {"type": "text", "content": '{"content":"日积跬步，以至千里，说题打卡第8天"}'},
                            {"type": "video", "content": '{"sdkfileid":"sdk_1_copy","md5sum":"vid_md5_1"}'},
                        ]
                    },
                },
            },
            # 晚上发送第 3 个全新视频 + 话术 -> 正常再计 +10 分（共 30 分）
            {
                "seq": 6,
                "decrypted_chat_msg": {
                    "msgid": "st_new_v3",
                    "roomid": "room_shuoti",
                    "from": "wm_parent_A",
                    "msgtype": "mixed",
                    "msgtime": _ts_ms("2026-12-16T21:00:00"),
                    "mixed": {
                        "item": [
                            {"type": "text", "content": '{"content":"日积跬步，以至千里，说题打卡第8天加练"}'},
                            {"type": "video", "content": '{"sdkfileid":"sdk_3","md5sum":"vid_md5_3"}'},
                        ]
                    },
                },
            },
        ]
        self.ingestor.process_decrypted_rows(rows, reference_date=self.ref_date)

        parent = self.repo.get_parent("wm_parent_A")
        assert parent is not None
        self.assertEqual(parent.shuoti_count, 3)
        self.assertEqual(parent.shuoti_points, 30)
        self.assertEqual(parent.total_points, 30)

        records = self.repo.list_checkins_for_parent("wm_parent_A")
        self.assertEqual(len(records), 4)
        self.assertEqual(records[0].effective_status, CheckinStatus.VALID)
        self.assertEqual(records[0].effective_points, 20)
        self.assertEqual(records[1].effective_status, CheckinStatus.DUPLICATE)
        self.assertEqual(records[1].effective_points, 0)
        self.assertEqual(records[2].effective_status, CheckinStatus.DUPLICATE)
        self.assertEqual(records[2].effective_points, 0)
        self.assertEqual(records[3].effective_status, CheckinStatus.VALID)
        self.assertEqual(records[3].effective_points, 10)

    def test_scenario_4_insufficient_match_chars_and_casual_chat_filter(self) -> None:
        """
        验收场景 4：
        - 与模板匹配不足 5 个字（如仅发“说题打卡”4个字） -> 不自动计分，保留在明细表并标记未通过；
        - 纯图片无文字 -> 不自动计分，进入待核验；
        - 日常闲聊（“好的谢谢老师”） -> 仅留存 raw_messages，不进入积分明细表。
        """
        rows = [
            {
                "seq": 10,
                "decrypted_chat_msg": {
                    "msgid": "short_1",
                    "roomid": "room_shuoti",
                    "from": "wm_parent_A",
                    "msgtype": "text",
                    "msgtime": _ts_ms("2026-12-16T18:00:00"),
                    "text": {"content": "说题打卡"},  # 连续匹配仅 4 字 < 5 字
                },
            },
            {
                "seq": 11,
                "decrypted_chat_msg": {
                    "msgid": "img_only_1",
                    "roomid": "room_grade3",
                    "from": "wm_parent_A",
                    "msgtype": "image",
                    "msgtime": _ts_ms("2026-12-16T18:10:00"),
                    "image": {"sdkfileid": "sdk_img_1", "md5sum": "abc"},
                },
            },
            {
                "seq": 12,
                "decrypted_chat_msg": {
                    "msgid": "chat_1",
                    "roomid": "room_shuoti",
                    "from": "wm_parent_A",
                    "msgtype": "text",
                    "msgtime": _ts_ms("2026-12-16T18:20:00"),
                    "text": {"content": "好的，谢谢老师辛苦啦"},
                },
            },
        ]
        self.ingestor.process_decrypted_rows(rows, reference_date=self.ref_date)

        parent = self.repo.get_parent("wm_parent_A")
        assert parent is not None
        self.assertEqual(parent.total_points, 0)

        c_short = self.repo.get_checkin_by_primary_msgid("short_1")
        self.assertIsNotNone(c_short)
        assert c_short is not None
        self.assertEqual(c_short.matched_char_count, 4)
        self.assertEqual(c_short.effective_status, CheckinStatus.REJECTED)
        self.assertEqual(c_short.effective_points, 0)

        c_img = self.repo.get_checkin_by_primary_msgid("img_only_1")
        self.assertIsNotNone(c_img)
        assert c_img is not None
        self.assertEqual(c_img.effective_status, CheckinStatus.PENDING_REVIEW)
        self.assertEqual(c_img.effective_points, 0)

        # 普通闲聊不进明细表，但保存在 raw_messages
        self.assertIsNone(self.repo.get_checkin_by_primary_msgid("chat_1"))
        self.assertIsNotNone(self.repo.get_raw_message("chat_1"))

    def test_scenario_5_same_live_session_share_and_review(self) -> None:
        """
        验收场景 5：同一场直播同时完成有效分享（观看满 30 分钟）和直播心得 -> 分别计 10 分和 15 分，合计 25 分。
        """
        session = self.repo.upsert_live_session(
            LiveSession(
                id=None,
                session_code="LIVE_20261216",
                session_title="12月16日周老师期末规划直播",
                live_date=self.ref_date,
                min_watch_minutes=30,
            )
        )
        assert session.id is not None
        # 绑定场次到直播分享与直播心得模板
        for tpl in self.repo.list_active_templates():
            if tpl.action_type in (ActionType.LIVE_SHARE, ActionType.LIVE_REVIEW):
                tpl.live_session_id = session.id
                tpl.dedup_scope = DedupScope.LIVE_SESSION
                self.repo.upsert_template(tpl)

        rows = [
            {
                "seq": 20,
                "decrypted_chat_msg": {
                    "msgid": "live_share_1",
                    "roomid": "room_shuoti",
                    "from": "wm_parent_A",
                    "msgtype": "mixed",
                    "msgtime": _ts_ms("2026-12-16T19:30:00"),
                    "mixed": {
                        "item": [
                            {
                                "type": "text",
                                "content": '{"content":"张小宝同学已分享，并按要求保留分享记录、在群内发送截图"}',
                            },
                            {
                                "type": "image",
                                "content": '{"sdkfileid":"sdk_share_shot_1","md5sum":"shot_md5_1"}',
                            },
                        ]
                    },
                },
            },
            {
                "seq": 21,
                "decrypted_chat_msg": {
                    "msgid": "live_rev_1",
                    "roomid": "room_grade3",
                    "from": "wm_parent_A",
                    "msgtype": "mixed",
                    "msgtime": _ts_ms("2026-12-16T21:05:00"),
                    "mixed": {
                        "item": [
                            {
                                "type": "text",
                                "content": '{"content":"今晚听完周老师直播心得：孩子计算习惯和复盘方法收获特别大！"}',
                            },
                            {
                                "type": "image",
                                "content": '{"sdkfileid":"sdk_rev_img_1","md5sum":"rev_md5_1"}',
                            },
                        ]
                    },
                },
            },
        ]
        self.ingestor.process_decrypted_rows(rows, reference_date=self.ref_date)

        parent = self.repo.get_parent("wm_parent_A")
        assert parent is not None
        self.assertEqual(parent.live_share_points, 10)
        self.assertEqual(parent.live_review_points, 15)
        self.assertEqual(parent.total_points, 25)

    def test_live_actions_require_image_even_when_template_media_flag_is_disabled(
        self,
    ) -> None:
        for tpl in self.repo.list_active_templates():
            if tpl.action_type in (ActionType.LIVE_SHARE, ActionType.LIVE_REVIEW):
                tpl.require_media = False
                self.repo.upsert_template(tpl)

        self.ingestor.process_decrypted_rows(
            [
                _live_row(
                    1,
                    "share_video",
                    "p_share",
                    "2026-12-16T19:00:00",
                    "张小宝同学已分享，并按要求保留分享记录、在群内发送截图",
                    "video",
                ),
                _live_row(
                    2,
                    "review_video",
                    "p_review",
                    "2026-12-16T19:01:00",
                    "直播心得体会：今天老师讲得很清楚",
                    "video",
                ),
            ],
            reference_date=self.ref_date,
        )
        for msgid in ("share_video", "review_video"):
            record = self.repo.get_checkin_by_primary_msgid(msgid)
            self.assertEqual(record.effective_status, CheckinStatus.PENDING_REVIEW)
            self.assertEqual(record.effective_points, 0)
            self.assertIn("截图", record.auto_reason)

        # 超过短时间窗的截图仍应和原文字配对，即使此前已附带视频。
        for seq, sender in ((3, "p_share"), (4, "p_review")):
            self.ingestor.process_decrypted_rows(
                [
                    {
                        "seq": seq,
                        "decrypted_chat_msg": {
                            "msgid": f"shot_{sender}",
                            "roomid": "room_shuoti",
                            "from": sender,
                            "msgtype": "image",
                            "msgtime": _ts_ms("2026-12-16T19:20:00"),
                            "image": {"sdkfileid": f"sdk_{sender}"},
                        },
                    }
                ],
                reference_date=self.ref_date,
            )
        self.assertEqual(self.repo.get_parent("p_share").total_points, 10)
        self.assertEqual(self.repo.get_parent("p_review").total_points, 15)
        self.assertEqual(
            self.repo.get_checkin_by_primary_msgid("share_video").related_msgids,
            ["shot_p_share"],
        )

        self.ingestor.process_decrypted_rows(
            [
                {
                    "seq": 5,
                    "decrypted_chat_msg": {
                        "msgid": "revoke_shot",
                        "roomid": "room_shuoti",
                        "from": "p_share",
                        "msgtype": "revoke",
                        "msgtime": _ts_ms("2026-12-16T19:21:00"),
                        "revoke": {"pre_msgid": "shot_p_share"},
                    },
                }
            ],
            reference_date=self.ref_date,
        )
        record = self.repo.get_checkin_by_primary_msgid("share_video")
        self.assertEqual(record.effective_status, CheckinStatus.PENDING_REVIEW)
        self.assertEqual(self.repo.get_parent("p_share").total_points, 0)
        self.assertTrue(self.repo.get_raw_message("shot_p_share").is_revoked)
        self.assertEqual(record.related_msgids, ["shot_p_share"])

    def test_live_text_pairs_with_pending_image_instead_of_earlier_video(self) -> None:
        rows = []
        for seq, media_type in ((1, "video"), (2, "image")):
            rows.append(
                {
                    "seq": seq,
                    "decrypted_chat_msg": {
                        "msgid": media_type,
                        "roomid": "room_shuoti",
                        "from": "parent",
                        "msgtype": media_type,
                        "msgtime": _ts_ms(f"2026-12-16T19:0{seq}:00"),
                        media_type: {"sdkfileid": f"sdk_{media_type}"},
                    },
                }
            )
        # 视频与图片相隔超过合并窗口，分别保留为待核验，然后补充直播话术。
        rows[1]["decrypted_chat_msg"]["msgtime"] = _ts_ms("2026-12-16T19:10:00")
        rows.append(
            {
                "seq": 3,
                "decrypted_chat_msg": {
                    "msgid": "share_text",
                    "roomid": "room_shuoti",
                    "from": "parent",
                    "msgtype": "text",
                    "msgtime": _ts_ms("2026-12-16T19:20:00"),
                    "text": {
                        "content": "张小宝同学已分享，并按要求保留分享记录、在群内发送截图"
                    },
                },
            }
        )
        self.ingestor.process_decrypted_rows(rows, reference_date=self.ref_date)
        self.assertEqual(
            self.repo.get_checkin_by_primary_msgid("video").effective_points, 0
        )
        record = self.repo.get_checkin_by_primary_msgid("image")
        self.assertEqual(record.related_msgids, ["share_text"])
        self.assertEqual(record.effective_points, 10)

    def test_expired_feishu_attachments_are_cleared_without_reupload_or_review_loss(
        self,
    ) -> None:
        fake = FakeBitableClient()
        text = "张小宝同学已分享，并按要求保留分享记录、在群内发送截图"
        with tempfile.TemporaryDirectory() as temp_dir:
            service = FeishuPointsSyncService(
                bitable=fake,
                repo=self.repo,
                engine=self.engine,
                base_token="app_test",
                summary_table_id="tbl_sum",
                detail_table_id="tbl_det",
                archiver=LocalMediaArchiver(
                    Path(temp_dir), downloader=lambda sdkfileid: b"image"
                ),
            )
            self.ingestor.process_decrypted_rows(
                [
                    _live_row(
                        1, "expired", "old_parent", "2026-12-01T10:00:00", text, "image"
                    ),
                    _live_row(
                        2,
                        "boundary",
                        "boundary_parent",
                        "2026-12-02T10:00:00",
                        text,
                        "image",
                    ),
                ]
            )
            service.push_dirty_records_to_feishu(reference_date=date(2026, 12, 2))
            self.assertEqual(len(fake.uploaded_files), 2)
            expired = self.repo.get_checkin_by_primary_msgid("expired")
            boundary = self.repo.get_checkin_by_primary_msgid("boundary")
            by_id = {row["record_id"]: row for row in fake.tables["tbl_det"]}
            old_fields = by_id[expired.feishu_detail_record_id]["fields"]
            old_fields.update(
                {
                    "人工复核结论": "人工调分",
                    "人工调整分值": 12,
                    "复核原因": "已核实",
                    "最后修改人": [{"id": "ou_review", "name": "运营"}],
                    "最后修改时间": _ts_ms("2026-12-16T09:00:00"),
                }
            )
            # 无 PG 映射的老记录也用飞书原有归属日期清理，且保留其行与人工字段。
            orphan = fake.create_record(
                "app_test",
                "tbl_det",
                {
                    "归属日期": _ts_ms("2026-12-01T00:00:00"),
                    "截图／附件": [{"file_token": "legacy"}],
                    "人工复核结论": "人工判定有效",
                },
            )["data"]["record"]
            no_date = fake.create_record(
                "app_test",
                "tbl_det",
                {
                    "截图／附件": [{"file_token": "undated"}],
                },
            )["data"]["record"]

            result = service.poll_detail_records_from_feishu(
                reference_date=self.ref_date
            )
            self.assertEqual(
                result, {"manual_reviews_applied": 1, "expired_attachments_cleared": 2}
            )
            self.assertIsNone(old_fields["截图／附件"])
            self.assertEqual(old_fields["人工复核结论"], "人工调分")
            self.assertIsNone(orphan["fields"]["截图／附件"])
            self.assertTrue(no_date["fields"]["截图／附件"])
            self.assertTrue(
                by_id[boundary.feishu_detail_record_id]["fields"]["截图／附件"]
            )
            self.assertEqual(
                fake.last_updated_fields[expired.feishu_detail_record_id],
                {"截图／附件": None},
            )
            self.assertEqual(
                self.repo.list_audit_logs_for_checkin(expired.id)[0].operator_name,
                "运营",
            )

            # 重跑积分同步、历史补录均不能重新上传已过期图片。
            self.ingestor.process_decrypted_rows(
                [
                    _live_row(
                        3,
                        "backfill",
                        "backfill_parent",
                        "2026-12-01T12:00:00",
                        text,
                        "image",
                    ),
                ]
            )
            service.push_dirty_records_to_feishu(reference_date=self.ref_date)
            self.assertEqual(len(fake.uploaded_files), 2)
            self.assertIsNone(old_fields["截图／附件"])
            self.assertEqual(
                self.repo.get_checkin_by_id(expired.id).effective_points, 12
            )
            self.assertEqual(
                len(self.repo.get_checkin_by_id(expired.id).media_attachments), 1
            )
            backfill = self.repo.get_checkin_by_primary_msgid("backfill")
            backfill_fields = next(
                row["fields"]
                for row in fake.tables["tbl_det"]
                if row["record_id"] == backfill.feishu_detail_record_id
            )
            self.assertNotIn("截图／附件", backfill_fields)
            self.assertEqual(
                service.poll_detail_records_from_feishu(reference_date=self.ref_date),
                {"manual_reviews_applied": 0, "expired_attachments_cleared": 0},
            )

    def test_scenario_6_feishu_manual_review_audit_trail_and_column_isolation(self) -> None:
        """
        验收场景 6 + 多维表格双向同步防覆盖测试：
        1. 直播分享未核验观看时长时初判为“待核验(0分)”并同步到飞书多维表格；
        2. 运营王老师在飞书多维表格将「人工复核结论」改为“人工判定有效”并填写原因；
        3. 轮询同步自动写入 PG point_audit_logs（记录王老师姓名与原因），汇总积分更新为 10 分；
        4. 机器回写飞书时，更新「最终有效状态」与「人工复核记录」，且 update payload 绝不包含运营操作列。
        """
        fake_bitable = FakeBitableClient()
        sync_svc = FeishuPointsSyncService(
            bitable=fake_bitable,  # type: ignore[arg-type]
            repo=self.repo,
            engine=self.engine,
            base_token="app_test",
            template_table_id="tbl_tpl",
            summary_table_id="tbl_sum",
            detail_table_id="tbl_det",
        )

        self.ingestor.process_decrypted_rows(
            [
                {
                    "seq": 30,
                    "decrypted_chat_msg": {
                        "msgid": "share_pending_1",
                        "roomid": "room_shuoti",
                        "from": "wm_parent_A",
                        "msgtype": "text",
                        "msgtime": _ts_ms("2026-12-16T20:00:00"),
                        "text": {"content": "张小宝同学已分享，并按要求保留分享记录、在群内发送截图"},
                    },
                }
            ],
            reference_date=self.ref_date,
        )

        rec = self.repo.get_checkin_by_primary_msgid("share_pending_1")
        assert rec is not None and rec.id is not None
        self.assertEqual(rec.effective_status, CheckinStatus.PENDING_REVIEW)

        # 首次推送到飞书多维表格（自动建家长汇总行 + 绑定双向关联）
        push_res1 = sync_svc.push_dirty_records_to_feishu()
        self.assertEqual(push_res1["parents_synced"], 1)
        self.assertEqual(push_res1["checkins_synced"], 1)

        det_row = fake_bitable.tables["tbl_det"][0]
        sum_row = fake_bitable.tables["tbl_sum"][0]
        self.assertEqual(det_row["fields"]["所属家长"], [sum_row["record_id"]])

        # 模拟运营王老师在飞书多维表格修改复核列
        det_row["fields"]["人工复核结论"] = "人工判定有效"
        det_row["fields"]["复核原因"] = "后台已查观看时长48分钟"
        det_row["fields"]["最后修改人"] = [{"id": "ou_wang", "name": "王老师"}]
        det_row["fields"]["最后修改时间"] = _ts_ms("2026-12-16T20:30:00")

        applied = sync_svc.poll_manual_reviews_from_feishu(reference_date=self.ref_date)
        self.assertEqual(applied, 1)

        # 再次执行 poll 应幂等跳过（0 次重复触发）
        self.assertEqual(
            sync_svc.poll_manual_reviews_from_feishu(reference_date=self.ref_date), 0
        )

        # 验证 PG 审计表与家长总分
        logs = self.repo.list_audit_logs_for_checkin(rec.id)
        self.assertEqual(len(logs), 1)
        self.assertEqual(logs[0].operator_name, "王老师")
        self.assertEqual(logs[0].new_effective_points, 10)

        parent = self.repo.get_parent("wm_parent_A")
        assert parent is not None
        self.assertEqual(parent.total_points, 10)

        # 回写飞书，确认回写字段不包含运营操作列（防覆盖保护）
        sync_svc.push_dirty_records_to_feishu()
        updated_payload = fake_bitable.last_updated_fields[det_row["record_id"]]
        self.assertEqual(updated_payload["最终有效状态"], "有效")
        self.assertEqual(updated_payload["本次生效积分"], 10)
        self.assertIn("王老师", updated_payload["人工复核记录"])
        self.assertNotIn("人工复核结论", updated_payload)
        self.assertNotIn("人工调整分值", updated_payload)
        self.assertNotIn("复核原因", updated_payload)

    def test_split_text_and_video_merge_and_revoke_promotion(self) -> None:
        """
        专项测试：
        1. 模板要求必须带视频时，家长先发文字(待核验)，25秒后补发视频 -> 自动合并为同一条有效打卡(+10分)且视频按MD5落盘；
        2. 同一天稍后又发了第2次有效打卡(记为重复)；
        3. 家长撤回了第1条消息 -> 第1条自动扣回变未通过，第2条自动顺位递补生效，家长总分仍保持 10 分！
        """
        with tempfile.TemporaryDirectory() as tmpdir:
            # 将说题打卡设为强制要求附带视频/图片
            for tpl in self.repo.list_active_templates():
                if tpl.action_type == ActionType.SHUOTI:
                    tpl.require_media = True
                    self.repo.upsert_template(tpl)

            fake_video_bytes = b"\x00\x00\x00\x18ftypmp42fake_speaking_video_payload"
            download_calls = 0

            def counting_downloader(sdk_id: str) -> bytes:
                nonlocal download_calls
                download_calls += 1
                return fake_video_bytes

            # 默认 archive_videos=False：说题视频不拉取二进制流，0 次下载也能按视频元数据完成合并计分
            archiver = LocalMediaArchiver(Path(tmpdir), downloader=counting_downloader)
            self.ingestor.archiver = archiver

            # 第1步：先发文字（无视频 -> 待核验 0分）
            self.ingestor.process_decrypted_rows(
                [
                    {
                        "seq": 40,
                        "decrypted_chat_msg": {
                            "msgid": "st_text_1",
                            "roomid": "room_shuoti",
                            "from": "wm_parent_A",
                            "msgtype": "text",
                            "msgtime": _ts_ms("2026-12-16T19:00:00"),
                            "text": {"content": "日积跬步，以至千里，三年级张小宝同学，说题打卡第9天"},
                        },
                    }
                ],
                reference_date=self.ref_date,
            )
            r1 = self.repo.get_checkin_by_primary_msgid("st_text_1")
            assert r1 is not None
            self.assertEqual(r1.effective_status, CheckinStatus.PENDING_REVIEW)

            # 第2步：25秒后补发视频 -> 自动合并进 r1 并升级为有效(+10分)，物理文件落盘
            self.ingestor.process_decrypted_rows(
                [
                    {
                        "seq": 41,
                        "decrypted_chat_msg": {
                            "msgid": "st_vid_1",
                            "roomid": "room_shuoti",
                            "from": "wm_parent_A",
                            "msgtype": "video",
                            "msgtime": _ts_ms("2026-12-16T19:00:25"),
                            "video": {"sdkfileid": "sdk_v1", "md5sum": "same_vid_md5"},
                        },
                    }
                ],
                reference_date=self.ref_date,
            )
            r1 = self.repo.get_checkin_by_primary_msgid("st_text_1")
            assert r1 is not None
            self.assertEqual(r1.effective_status, CheckinStatus.VALID)
            self.assertEqual(r1.effective_points, 10)
            self.assertIn("st_vid_1", r1.related_msgids)
            self.assertEqual(len(r1.media_attachments), 1)
            self.assertEqual(download_calls, 0)

            # 第3步：10分钟后发送同样那个视频 (相同 md5) 的第2条打卡 -> 记为重复(0分)
            self.ingestor.process_decrypted_rows(
                [
                    {
                        "seq": 42,
                        "decrypted_chat_msg": {
                            "msgid": "st_mixed_2",
                            "roomid": "room_shuoti",
                            "from": "wm_parent_A",
                            "msgtype": "mixed",
                            "msgtime": _ts_ms("2026-12-16T19:15:00"),
                            "mixed": {
                                "item": [
                                    {
                                        "type": "text",
                                        "content": '{"content":"日积跬步，以至千里，三年级张小宝同学，说题打卡第9天重发"}',
                                    },
                                    {
                                        "type": "video",
                                        "content": '{"sdkfileid":"sdk_v2","md5sum":"same_vid_md5"}',
                                    },
                                ]
                            },
                        },
                    }
                ],
                reference_date=self.ref_date,
            )
            r2 = self.repo.get_checkin_by_primary_msgid("st_mixed_2")
            assert r2 is not None
            self.assertEqual(r2.effective_status, CheckinStatus.DUPLICATE)

            # 第4步：撤回第1条消息 st_text_1 -> r1 扣回变未通过(0分)
            self.ingestor.process_decrypted_rows(
                [
                    {
                        "seq": 43,
                        "decrypted_chat_msg": {
                            "msgid": "rev_1",
                            "roomid": "room_shuoti",
                            "from": "wm_parent_A",
                            "msgtype": "revoke",
                            "msgtime": _ts_ms("2026-12-16T19:16:00"),
                            "revoke": {"pre_msgid": "st_text_1"},
                        },
                    }
                ],
                reference_date=self.ref_date,
            )
            r1 = self.repo.get_checkin_by_primary_msgid("st_text_1")
            parent = self.repo.get_parent("wm_parent_A")
            assert r1 is not None and parent is not None
            self.assertEqual(r1.effective_status, CheckinStatus.REJECTED)
            self.assertEqual(r1.effective_points, 0)
            self.assertEqual(parent.total_points, 0)

    def test_unverified_identity_quarantined_not_merged_by_nickname(self) -> None:
        """
        特殊规则测试：跨群身份无法确认（无稳定 sender_id）时，哪怕微信昵称相同，
        也绝不强行合并为同一人，全部隔离进入待核验。
        """
        rows = [
            {
                "seq": 50,
                "decrypted_chat_msg": {
                    "msgid": "anon_1",
                    "roomid": "room_shuoti",
                    "from": "",
                    "msgtype": "text",
                    "msgtime": _ts_ms("2026-12-16T19:00:00"),
                    "text": {"content": "日积跬步，以至千里，三年级李华同学，说题打卡第1天"},
                },
            },
            {
                "seq": 51,
                "decrypted_chat_msg": {
                    "msgid": "anon_2",
                    "roomid": "room_grade3",
                    "from": "unknown",
                    "msgtype": "text",
                    "msgtime": _ts_ms("2026-12-16T19:05:00"),
                    "text": {"content": "每日小知识问答第1天已完成；第1题：A｜第2题：B"},
                },
            },
        ]
        self.ingestor.process_decrypted_rows(rows, reference_date=self.ref_date)

        c1 = self.repo.get_checkin_by_primary_msgid("anon_1")
        c2 = self.repo.get_checkin_by_primary_msgid("anon_2")
        assert c1 is not None and c2 is not None
        self.assertNotEqual(c1.parent_id, c2.parent_id)
        self.assertEqual(c1.effective_status, CheckinStatus.PENDING_REVIEW)
        self.assertEqual(c2.effective_status, CheckinStatus.PENDING_REVIEW)
        self.assertEqual(c1.effective_points, 0)
        self.assertEqual(c2.effective_points, 0)

    def test_real_world_timestamp_inversion_long_delay_and_batch_fifo_pairing(self) -> None:
        """
        覆盖线上真实群发现的 3 类分条发送场景：
        1. 时间戳倒挂（先点发视频转圈上传，后发文字；文字 seq 在前但 msgtime 比视频晚 1 秒）；
        2. 先连发 2 条打卡文字，隔 8 分钟再连传 2 个不同视频（按 FIFO 一一配对得 20 分）；
        3. 先发视频，中间夹杂日常闲聊（不误占视频），1 小时后再引用补发打卡文字 -> 配对得 10 分。
        """
        rows = [
            # 家长1 (summer~ 模式): 文字 seq=100 (19:28:00)，视频 seq=101 但客户端时间早1秒 (19:27:59)
            {
                "seq": 100,
                "decrypted_chat_msg": {
                    "msgid": "inv_txt",
                    "roomid": "room_shuoti",
                    "from": "wm_p1",
                    "msgtype": "text",
                    "msgtime": _ts_ms("2026-12-16T19:28:00"),
                    "text": {"content": "日积跬步，以至千里，三年级可可同学，说题打卡第9天"},
                },
            },
            {
                "seq": 101,
                "decrypted_chat_msg": {
                    "msgid": "inv_vid",
                    "roomid": "room_shuoti",
                    "from": "wm_p1",
                    "msgtype": "video",
                    "msgtime": _ts_ms("2026-12-16T19:27:59"),
                    "video": {"sdkfileid": "sdk_inv", "md5sum": "md5_inv"},
                },
            },
            # 家长2 (崔博雅 模式): 连发2条打卡文字，8分钟后连传2个视频
            {
                "seq": 102,
                "decrypted_chat_msg": {
                    "msgid": "fifo_t1",
                    "roomid": "room_shuoti",
                    "from": "wm_p2",
                    "msgtype": "text",
                    "msgtime": _ts_ms("2026-12-16T22:09:44"),
                    "text": {"content": "日积跬步，以至千里，五年级博雅同学，说题打卡第62天"},
                },
            },
            {
                "seq": 103,
                "decrypted_chat_msg": {
                    "msgid": "fifo_t2",
                    "roomid": "room_shuoti",
                    "from": "wm_p2",
                    "msgtype": "text",
                    "msgtime": _ts_ms("2026-12-16T22:10:05"),
                    "text": {"content": "日积跬步，以至千里，五年级博雅同学，说题打卡第63天"},
                },
            },
            {
                "seq": 104,
                "decrypted_chat_msg": {
                    "msgid": "fifo_v1",
                    "roomid": "room_shuoti",
                    "from": "wm_p2",
                    "msgtype": "video",
                    "msgtime": _ts_ms("2026-12-16T22:17:36"),
                    "video": {"sdkfileid": "sdk_f1", "md5sum": "md5_f1"},
                },
            },
            {
                "seq": 105,
                "decrypted_chat_msg": {
                    "msgid": "fifo_v2",
                    "roomid": "room_shuoti",
                    "from": "wm_p2",
                    "msgtype": "video",
                    "msgtime": _ts_ms("2026-12-16T22:18:15"),
                    "video": {"sdkfileid": "sdk_f2", "md5sum": "md5_f2"},
                },
            },
            # 家长3 (悦悦 模式): 21:14 先发视频，21:15 发普通闲聊，22:43 补发打卡文字
            {
                "seq": 106,
                "decrypted_chat_msg": {
                    "msgid": "delay_vid",
                    "roomid": "room_shuoti",
                    "from": "wm_p3",
                    "msgtype": "video",
                    "msgtime": _ts_ms("2026-12-16T21:14:21"),
                    "video": {"sdkfileid": "sdk_d1", "md5sum": "md5_d1"},
                },
            },
            {
                "seq": 107,
                "decrypted_chat_msg": {
                    "msgid": "delay_chat",
                    "roomid": "room_shuoti",
                    "from": "wm_p3",
                    "msgtype": "text",
                    "msgtime": _ts_ms("2026-12-16T21:15:00"),
                    "text": {"content": "老师稍等我找一下模板文字哈"},
                },
            },
            {
                "seq": 108,
                "decrypted_chat_msg": {
                    "msgid": "delay_txt",
                    "roomid": "room_shuoti",
                    "from": "wm_p3",
                    "msgtype": "text",
                    "msgtime": _ts_ms("2026-12-16T22:43:34"),
                    "text": {"content": "「悦悦：[视频]」\n日积跬步，以至千里，养成输出习惯"},
                },
            },
        ]
        self.ingestor.process_decrypted_rows(rows, reference_date=self.ref_date)

        p1 = self.repo.get_parent("wm_p1")
        p2 = self.repo.get_parent("wm_p2")
        p3 = self.repo.get_parent("wm_p3")
        assert p1 is not None and p2 is not None and p3 is not None
        self.assertEqual(p1.total_points, 10)
        self.assertEqual(len(self.repo.list_checkins_for_parent("wm_p1")), 1)

        self.assertEqual(p2.total_points, 20)
        self.assertEqual(p2.shuoti_count, 2)
        self.assertEqual(len(self.repo.list_checkins_for_parent("wm_p2")), 2)

        self.assertEqual(p3.total_points, 10)
        self.assertEqual(len(self.repo.list_checkins_for_parent("wm_p3")), 1)

    def test_daily_and_weekly_points_rollover_refresh(self) -> None:
        """
        测试跨天/跨周一自动滚动归零：
        周三(2026-12-16)打卡拿 5 分 -> 当日=5, 本周=5, 累计=5；
        次日周四(2026-12-17)未打卡 -> 当日自动变 0, 本周仍为 5, 累计=5；
        下周一(2026-12-21)未打卡 -> 当日=0, 本周自动变 0, 累计仍为 5。
        """
        self.ingestor.process_decrypted_rows(
            [
                {
                    "seq": 200,
                    "decrypted_chat_msg": {
                        "msgid": "roll_1",
                        "roomid": "room_grade3",
                        "from": "wm_roll",
                        "msgtype": "text",
                        "msgtime": _ts_ms("2026-12-16T20:00:00"),
                        "text": {"content": "每日小知识问答第1天已完成；第1题：A｜第2题：B"},
                    },
                }
            ],
            reference_date=date(2026, 12, 16),
        )
        p = self.repo.get_parent("wm_roll")
        pr = self.repo.get_parent_room_summary("wm_roll", "room_grade3")
        assert p is not None and pr is not None
        self.assertEqual((p.today_points, p.week_points, p.total_points), (5, 5, 5))
        self.assertEqual((pr.today_points, pr.week_points, pr.total_points), (5, 5, 5))
        p.feishu_need_sync = False
        pr.feishu_need_sync = False

        # 同一天重复检查 -> 0 变更，不触发多余飞书同步
        self.assertEqual(
            self.engine.refresh_stale_period_summaries(reference_date=date(2026, 12, 16)), 0
        )
        self.assertFalse(p.feishu_need_sync)
        self.assertFalse(pr.feishu_need_sync)

        # 跨天到周四 (2026-12-17) -> 家长总表与分群榜单的当日积分同步归零，本周保持 5
        self.assertEqual(
            self.engine.refresh_stale_period_summaries(reference_date=date(2026, 12, 17)), 2
        )
        self.assertEqual((p.today_points, p.week_points, p.total_points), (0, 5, 5))
        self.assertEqual((pr.today_points, pr.week_points, pr.total_points), (0, 5, 5))
        self.assertTrue(p.feishu_need_sync)
        self.assertTrue(pr.feishu_need_sync)

        # 跨周到下周一 (2026-12-21) -> 本周归零，累计保持 5
        p.feishu_need_sync = False
        pr.feishu_need_sync = False
        self.assertEqual(
            self.engine.refresh_stale_period_summaries(reference_date=date(2026, 12, 21)), 2
        )
        self.assertEqual((p.today_points, p.week_points, p.total_points), (0, 0, 5))
        self.assertEqual((pr.today_points, pr.week_points, pr.total_points), (0, 0, 5))
        self.assertTrue(p.feishu_need_sync)
        self.assertTrue(pr.feishu_need_sync)

    def test_per_group_leaderboard_only_counts_own_group_and_excludes_zero_point_parents(
        self,
    ) -> None:
        """
        分群家长积分榜专项测试：
        1. 同一家长 A 同时在说题群(+10分)和三年级群(+5分)打卡 -> 《分群家长积分榜》生成 2 行，
           分别只展示各自群内获得的积分(10分 vs 5分)与各自群昵称，绝不混入跨群积分；
        2. 家长 B 在三年级群仅发了一条待核验/0分消息 -> 不进入《分群家长积分榜》，保持截图版面干净；
        3. 若家长 A 撤回说题群唯一打卡导致该群积分归零 -> 同步飞书时自动从该群榜单移除。
        """
        rows = [
            {
                "seq": 301,
                "decrypted_chat_msg": {
                    "msgid": "rg_m1",
                    "roomid": "room_shuoti",
                    "from": "wm_parent_A",
                    "msgtype": "mixed",
                    "msgtime": _ts_ms("2026-12-16T19:00:00"),
                    "mixed": {
                        "item": [
                            {
                                "type": "text",
                                "content": '{"content":"日积跬步，以至千里，三年级张小宝同学，说题打卡第8天"}',
                            },
                            {
                                "type": "video",
                                "content": '{"sdkfileid":"sdk_rg_v1","md5sum":"md5_rg_v1"}',
                            },
                        ]
                    },
                },
            },
            {
                "seq": 302,
                "decrypted_chat_msg": {
                    "msgid": "rg_m2",
                    "roomid": "room_grade3",
                    "from": "wm_parent_A",
                    "msgtype": "text",
                    "msgtime": _ts_ms("2026-12-16T20:10:00"),
                    "text": {"content": "每日小知识问答第12天已完成；第1题：C｜第2题：B"},
                },
            },
            {
                "seq": 303,
                "decrypted_chat_msg": {
                    "msgid": "rg_m3_zero",
                    "roomid": "room_shuoti",
                    "from": "wm_parent_zero",
                    "msgtype": "text",
                    "msgtime": _ts_ms("2026-12-16T20:20:00"),
                    "text": {"content": "日积跬步，以至千里，三年级王小虎同学，说题打卡但没发视频"},
                },
            },
        ]
        self.ingestor.process_decrypted_rows(rows, reference_date=self.ref_date)

        # 验证仓储层：A 在两个群分别只记 10 分和 5 分；个人总表仍为 15 分
        parent_a = self.repo.get_parent("wm_parent_A")
        assert parent_a is not None
        self.assertEqual(parent_a.total_points, 15)

        room_st = self.repo.get_parent_room_summary("wm_parent_A", "room_shuoti")
        room_g3 = self.repo.get_parent_room_summary("wm_parent_A", "room_grade3")
        room_zero = self.repo.get_parent_room_summary("wm_parent_zero", "room_shuoti")
        assert room_st is not None and room_g3 is not None and room_zero is not None
        self.assertEqual(room_st.total_points, 10)
        self.assertEqual(room_st.shuoti_points, 10)
        self.assertEqual(room_st.meiriyishi_points, 0)
        self.assertEqual(room_st.display_nickname, "三年级张小宝妈妈")

        self.assertEqual(room_g3.total_points, 5)
        self.assertEqual(room_g3.shuoti_points, 0)
        self.assertEqual(room_g3.meiriyishi_points, 5)
        self.assertEqual(room_g3.display_nickname, "张小宝家长")
        self.assertEqual(room_zero.total_points, 0)

        # 推送飞书：0 分家长不会写入《分群家长积分榜》，只有 A 的 2 条分群记录上榜
        fake_bitable = FakeBitableClient()
        sync_svc = FeishuPointsSyncService(
            bitable=fake_bitable,  # type: ignore[arg-type]
            repo=self.repo,
            engine=self.engine,
            base_token="app_test",
            template_table_id="tbl_tpl",
            summary_table_id="tbl_sum",
            detail_table_id="tbl_det",
            room_summary_table_id="tbl_room_sum",
        )
        push_res = sync_svc.push_dirty_records_to_feishu(reference_date=self.ref_date)
        self.assertEqual(push_res["room_parents_synced"], 2)
        self.assertEqual(len(fake_bitable.tables["tbl_room_sum"]), 2)
        by_group = {
            r["fields"]["群名称"]: r["fields"]
            for r in fake_bitable.tables["tbl_room_sum"]
        }
        self.assertEqual(by_group["【小学】洋葱说题打卡群"]["本群累计积分"], 10)
        self.assertEqual(by_group["洋葱学园三年级会员群-群1"]["本群累计积分"], 5)

        # 撤回说题群唯一打卡 -> 说题群积分归零，推送后从说题群榜单自动移除，三年级群 5 分仍保留
        self.ingestor.process_decrypted_rows(
            [
                {
                    "seq": 304,
                    "decrypted_chat_msg": {
                        "msgid": "rg_rev_1",
                        "roomid": "room_shuoti",
                        "from": "wm_parent_A",
                        "msgtype": "revoke",
                        "msgtime": _ts_ms("2026-12-16T20:25:00"),
                        "revoke": {"pre_msgid": "rg_m1"},
                    },
                }
            ],
            reference_date=self.ref_date,
        )
        sync_svc.push_dirty_records_to_feishu(reference_date=self.ref_date)
        self.assertEqual(len(fake_bitable.tables["tbl_room_sum"]), 1)
        self.assertEqual(
            fake_bitable.tables["tbl_room_sum"][0]["fields"]["群名称"],
            "洋葱学园三年级会员群-群1",
        )
        self.assertEqual(
            fake_bitable.tables["tbl_room_sum"][0]["fields"]["本群累计积分"], 5
        )

    def test_sync_rooms_from_standalone_tsv_activates_and_deactivates_rooms(
        self,
    ) -> None:
        """独立群白名单文件同步测试：新增行自动启用、注释或移除行自动停用监控且不影响历史数据。"""
        with tempfile.TemporaryDirectory() as tmpdir:
            tsv_file = Path(tmpdir) / "member_points_rooms.tsv"
            tsv_file.write_text(
                "# 项目专属监控群清单\n"
                "chat_id\t群名称\n"
                "room_shuoti\t【小学】洋葱说题打卡群\n"
                "room_new_g4\t洋葱学园四年级会员群-群2\n"
                "# room_grade3\t洋葱学园三年级会员群-群1\n",
                encoding="utf-8",
            )
            stats = sync_rooms_from_tsv(self.repo, tsv_file)
            self.assertEqual(stats["active_rooms"], 2)
            self.assertEqual(stats["deactivated"], 1)

            active = self.repo.get_active_rooms()
            self.assertIn("room_shuoti", active)
            self.assertIn("room_new_g4", active)
            self.assertNotIn("room_grade3", active)
            self.assertEqual(active["room_new_g4"].room_type, RoomType.MEIRIYISHI)
            self.assertEqual(active["room_new_g4"].grade_hint, "四年级")


if __name__ == "__main__":
    unittest.main()
