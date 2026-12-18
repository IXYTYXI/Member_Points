import unittest

from wecom_msgaudit.room_message_sync import content_of, record_fields


class TestRoomMessageFields(unittest.TestCase):
    def test_text_kept(self):
        self.assertEqual(content_of("text", " 你好 "), "你好")

    def test_media_gets_label(self):
        self.assertEqual(content_of("video", ""), "[视频]")

    def test_record_uses_milliseconds(self):
        fields = record_fields(
            msgid="m1",
            msgtime_ms=1700000000000,
            room_name="甲群",
            wx_name="张三",
            group_nickname="三年级",
            msgtype="text",
            content="你好",
            sender_id="wm_x",
        )
        self.assertEqual(fields["发送时间"], 1700000000000)
        self.assertEqual(fields["微信名"], "张三")
        self.assertEqual(fields["消息内容"], "你好")


if __name__ == "__main__":
    unittest.main()
