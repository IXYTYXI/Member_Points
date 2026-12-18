"""
视频同步纯函数、死信重试上限、告警触发逻辑的单元测试（不联网）。

运行：.venv/bin/python -m unittest discover -s tests -t .
"""

import os
import unittest
from datetime import datetime
from unittest.mock import patch
from zoneinfo import ZoneInfo

import wecom_msgaudit.video_feishu_sync as vfs
from wecom_msgaudit.video_feishu_sync import (
    VideoSyncFieldNames,
    _drain_pending_media,
    _msgtime_to_ms,
    _parse_room_ids_csv,
    resolve_sync_window_ms,
    window_yesterday_2330_to_today_2330_ms,
)

TZ = ZoneInfo("Asia/Shanghai")


class TestMsgtimeToMs(unittest.TestCase):
    def test_seconds_promoted_to_ms(self):
        self.assertEqual(_msgtime_to_ms(1_700_000_000), 1_700_000_000_000)

    def test_already_ms_kept(self):
        self.assertEqual(_msgtime_to_ms(1_700_000_000_000), 1_700_000_000_000)

    def test_numeric_string(self):
        self.assertEqual(_msgtime_to_ms("1700000000000"), 1_700_000_000_000)

    def test_invalid_inputs_return_none(self):
        for bad in (None, "abc", 0, -5, ""):
            self.assertIsNone(_msgtime_to_ms(bad), msg=f"{bad!r} 应为 None")


class TestParseRoomIdsCsv(unittest.TestCase):
    def test_comma_and_newline(self):
        self.assertEqual(_parse_room_ids_csv("a, b ,c\nd"), frozenset({"a", "b", "c", "d"}))

    def test_blank(self):
        self.assertEqual(_parse_room_ids_csv("   "), frozenset())
        self.assertEqual(_parse_room_ids_csv(""), frozenset())


class TestWindow(unittest.TestCase):
    def test_default_2330_window_daytime(self):
        # 白天 10:00 试跑：右界仍是「今天 23:30」，左界「昨天 23:30」
        now = datetime(2026, 6, 11, 10, 0, tzinfo=TZ)
        a, b = window_yesterday_2330_to_today_2330_ms(now)
        self.assertEqual(datetime.fromtimestamp(a / 1000, TZ), datetime(2026, 6, 10, 23, 30, tzinfo=TZ))
        self.assertEqual(datetime.fromtimestamp(b / 1000, TZ), datetime(2026, 6, 11, 23, 30, tzinfo=TZ))

    def test_custom_iso_window(self):
        a, b, mode = resolve_sync_window_ms(
            window_start_iso="2026-05-01T00:00:00", window_end_iso="2026-05-02T00:00:00"
        )
        self.assertEqual(mode, "custom_iso")
        self.assertLess(a, b)

    def test_custom_window_auto_swaps_when_reversed(self):
        a, b, _ = resolve_sync_window_ms(
            window_start_iso="2026-05-02T00:00:00", window_end_iso="2026-05-01T00:00:00"
        )
        self.assertLess(a, b)  # 起止反了应自动交换


class _FailingSDK:
    """get_media_data 永远失败，模拟永久网络错误。"""

    def get_media_data(self, *a, **k):
        raise RuntimeError("GetMediaData 失败 [10001]")


class _NoopBitable:
    def record_exists_with_text_field_is(self, *a, **k):
        return False


class TestDrainDeadLetterCap(unittest.TestCase):
    def setUp(self):
        self.fn = VideoSyncFieldNames.from_env()

    def _drain(self, attempts: int, max_attempts: int):
        pending = [{"msgid": "m", "sdkfileid": "s", "attempts": attempts}]
        return _drain_pending_media(
            _FailingSDK(), _NoopBitable(), pending,
            app_token="a", table_id="t", fields_name=self.fn,
            dedup_by_msgid=True, max_attempts=max_attempts,
        )

    def test_dropped_when_exceeding_max(self):
        # attempts=10，本轮失败后 11 > 10 → drop
        still, stats, dropped = self._drain(attempts=10, max_attempts=10)
        self.assertEqual(len(still), 0)
        self.assertEqual(len(dropped), 1)
        self.assertEqual(stats["dropped"], 1)
        self.assertEqual(dropped[0]["attempts"], 11)

    def test_retained_when_below_max(self):
        # attempts=3，本轮失败后 4 ≤ 10 → 保留
        still, stats, dropped = self._drain(attempts=3, max_attempts=10)
        self.assertEqual(len(still), 1)
        self.assertEqual(len(dropped), 0)
        self.assertEqual(still[0]["attempts"], 4)
        self.assertEqual(stats["still_failed"], 1)

    def test_empty_pending_noop(self):
        still, stats, dropped = _drain_pending_media(
            _FailingSDK(), _NoopBitable(), [],
            app_token="a", table_id="t", fields_name=self.fn,
            dedup_by_msgid=True, max_attempts=10,
        )
        self.assertEqual((still, dropped), ([], []))
        self.assertEqual(stats["pending_in"], 0)


class TestFailureAlertTrigger(unittest.TestCase):
    """_maybe_send_failure_alert 的触发矩阵：拦截 send_email_alert，只检查是否发、正文内容。"""

    def setUp(self):
        self.sent: list[tuple[str, str]] = []
        self._orig = vfs.send_email_alert
        vfs.send_email_alert = lambda subj, body, **k: (self.sent.append((subj, body)), True)[1]

    def tearDown(self):
        vfs.send_email_alert = self._orig

    def _call(self, **over):
        base = dict(
            write_failed_count=0, media_failed_enqueued=0, pending_total=0,
            pending_drain_stats={}, videos_in_window=0, rows_scanned=0,
            window_sh=("a", "b"), state_file="s", bitable_table_id="t",
            write_errors=None, pending_samples=None, dropped_samples=None,
        )
        base.update(over)
        with patch.dict(os.environ, {"ALERT_EMAIL_ON_FAILURE": "1"}, clear=False):
            vfs._maybe_send_failure_alert(**base)

    def test_no_failure_no_alert(self):
        self._call()
        self.assertEqual(len(self.sent), 0)

    def test_backlog_only_does_not_alert(self):
        # 仅积压（仍在重试），不再每天告警
        self._call(pending_total=7)
        self.assertEqual(len(self.sent), 0)

    def test_write_failure_alerts_with_detail(self):
        self._call(write_failed_count=2, write_errors=[{"msgid": "mw", "seq": 1, "error": "FieldNameNotFound"}])
        self.assertEqual(len(self.sent), 1)
        self.assertIn("FieldNameNotFound", self.sent[0][1])
        self.assertIn("mw", self.sent[0][1])

    def test_media_enqueue_alerts(self):
        self._call(media_failed_enqueued=1)
        self.assertEqual(len(self.sent), 1)

    def test_drop_alerts_with_abandon_section(self):
        self._call(dropped_samples=[{"msgid": "mx", "attempts": 11, "last_error": "perma fail"}])
        self.assertEqual(len(self.sent), 1)
        body = self.sent[0][1]
        self.assertIn("已放弃", body)
        self.assertIn("mx", body)
        self.assertIn("perma fail", body)

    def test_on_failure_off_suppresses_even_drop(self):
        with patch.dict(os.environ, {"ALERT_EMAIL_ON_FAILURE": "0"}, clear=False):
            vfs._maybe_send_failure_alert(
                write_failed_count=5, media_failed_enqueued=0, pending_total=0,
                pending_drain_stats={}, videos_in_window=0, rows_scanned=0,
                window_sh=("a", "b"), state_file="s", bitable_table_id="t",
                dropped_samples=[{"msgid": "m", "attempts": 11, "last_error": "x"}],
            )
        self.assertEqual(len(self.sent), 0)


if __name__ == "__main__":
    unittest.main()
