"""
邮件告警配置与发送的单元测试（不联网；SMTP 用 mock 拦截）。

运行：.venv/bin/python -m unittest discover -s tests -t .
（pytest 也能发现这些 unittest.TestCase。）
"""

import os
import unittest
from unittest.mock import patch

from wecom_msgaudit.alert_email import EmailAlertConfig, send_email_alert


def _clean_env(**overrides: str) -> dict[str, str]:
    """复制当前 env 但清掉全部 ALERT_*，再叠加 overrides，避免真实 .env 污染用例。"""
    base = {k: v for k, v in os.environ.items() if not k.startswith("ALERT_")}
    base.update(overrides)
    return base


class TestEmailAlertConfigFromEnv(unittest.TestCase):
    def test_unconfigured_is_disabled(self):
        with patch.dict(os.environ, _clean_env(), clear=True):
            c = EmailAlertConfig.from_env()
            self.assertFalse(c.enabled)
            self.assertEqual(c.is_sendable(), (False, "disabled"))

    def test_auto_enable_when_host_and_recipients(self):
        with patch.dict(
            os.environ,
            _clean_env(ALERT_SMTP_HOST="smtp.x.com", ALERT_EMAIL_TO="a@b.com", ALERT_SMTP_USER="u@b.com"),
            clear=True,
        ):
            c = EmailAlertConfig.from_env()
            self.assertTrue(c.enabled)
            self.assertEqual(c.is_sendable(), (True, "ok"))

    def test_port_inference_ssl_465(self):
        with patch.dict(
            os.environ,
            _clean_env(ALERT_SMTP_HOST="h", ALERT_EMAIL_TO="a@b", ALERT_SMTP_USER="u", ALERT_SMTP_SECURITY="ssl"),
            clear=True,
        ):
            self.assertEqual(EmailAlertConfig.from_env().port, 465)

    def test_port_inference_starttls_587(self):
        with patch.dict(
            os.environ,
            _clean_env(ALERT_SMTP_HOST="h", ALERT_EMAIL_TO="a@b", ALERT_SMTP_USER="u", ALERT_SMTP_SECURITY="starttls"),
            clear=True,
        ):
            self.assertEqual(EmailAlertConfig.from_env().port, 587)

    def test_explicit_port_overrides_inference(self):
        with patch.dict(
            os.environ,
            _clean_env(ALERT_SMTP_HOST="h", ALERT_EMAIL_TO="a@b", ALERT_SMTP_USER="u", ALERT_SMTP_PORT="2525"),
            clear=True,
        ):
            self.assertEqual(EmailAlertConfig.from_env().port, 2525)

    def test_invalid_security_falls_back_to_ssl(self):
        with patch.dict(
            os.environ,
            _clean_env(ALERT_SMTP_HOST="h", ALERT_EMAIL_TO="a@b", ALERT_SMTP_USER="u", ALERT_SMTP_SECURITY="bogus"),
            clear=True,
        ):
            c = EmailAlertConfig.from_env()
            self.assertEqual(c.security, "ssl")
            self.assertEqual(c.port, 465)

    def test_explicit_disable_overrides_auto(self):
        with patch.dict(
            os.environ,
            _clean_env(ALERT_SMTP_HOST="h", ALERT_EMAIL_TO="a@b", ALERT_EMAIL_ENABLED="0"),
            clear=True,
        ):
            self.assertFalse(EmailAlertConfig.from_env().enabled)

    def test_recipients_parsing_mixed_separators(self):
        with patch.dict(
            os.environ,
            _clean_env(ALERT_SMTP_HOST="h", ALERT_SMTP_USER="u", ALERT_EMAIL_TO=" a@b , c@d ;e@f "),
            clear=True,
        ):
            self.assertEqual(EmailAlertConfig.from_env().recipients, ("a@b", "c@d", "e@f"))

    def test_sender_defaults_to_user(self):
        with patch.dict(
            os.environ,
            _clean_env(ALERT_SMTP_HOST="h", ALERT_SMTP_USER="u@b", ALERT_EMAIL_TO="a@b"),
            clear=True,
        ):
            self.assertEqual(EmailAlertConfig.from_env().sender, "u@b")

    def test_is_sendable_no_recipients(self):
        with patch.dict(
            os.environ,
            _clean_env(ALERT_SMTP_HOST="h", ALERT_SMTP_USER="u", ALERT_EMAIL_ENABLED="1"),
            clear=True,
        ):
            self.assertEqual(EmailAlertConfig.from_env().is_sendable(), (False, "no_recipients"))

    def test_is_sendable_no_sender(self):
        # 有 host + 收件人 + enabled，但既无 user 也无 from → sender 为空
        with patch.dict(
            os.environ,
            _clean_env(ALERT_SMTP_HOST="h", ALERT_EMAIL_TO="a@b", ALERT_EMAIL_ENABLED="1"),
            clear=True,
        ):
            self.assertEqual(EmailAlertConfig.from_env().is_sendable(), (False, "no_sender"))


class TestSendEmailAlert(unittest.TestCase):
    def test_skipped_when_disabled(self):
        with patch.dict(os.environ, _clean_env(), clear=True):
            self.assertFalse(send_email_alert("subj", "body"))

    def test_ssl_success_calls_login_and_send(self):
        env = _clean_env(
            ALERT_SMTP_HOST="h", ALERT_EMAIL_TO="a@b", ALERT_EMAIL_FROM="f@b",
            ALERT_SMTP_USER="u", ALERT_SMTP_PASSWORD="p", ALERT_SMTP_SECURITY="ssl", ALERT_EMAIL_ENABLED="1",
        )
        with patch.dict(os.environ, env, clear=True):
            with patch("wecom_msgaudit.alert_email.smtplib.SMTP_SSL") as m:
                inst = m.return_value.__enter__.return_value
                self.assertTrue(send_email_alert("subj", "body"))
                inst.login.assert_called_once_with("u", "p")
                inst.send_message.assert_called_once()

    def test_starttls_success_calls_starttls(self):
        env = _clean_env(
            ALERT_SMTP_HOST="h", ALERT_EMAIL_TO="a@b", ALERT_EMAIL_FROM="f@b",
            ALERT_SMTP_USER="u", ALERT_SMTP_PASSWORD="p", ALERT_SMTP_SECURITY="starttls", ALERT_EMAIL_ENABLED="1",
        )
        with patch.dict(os.environ, env, clear=True):
            with patch("wecom_msgaudit.alert_email.smtplib.SMTP") as m:
                inst = m.return_value.__enter__.return_value
                self.assertTrue(send_email_alert("subj", "body"))
                inst.starttls.assert_called_once()
                inst.send_message.assert_called_once()

    def test_smtp_exception_returns_false_not_raise(self):
        env = _clean_env(
            ALERT_SMTP_HOST="h", ALERT_EMAIL_TO="a@b", ALERT_EMAIL_FROM="f@b",
            ALERT_SMTP_SECURITY="ssl", ALERT_EMAIL_ENABLED="1",
        )
        with patch.dict(os.environ, env, clear=True):
            with patch("wecom_msgaudit.alert_email.smtplib.SMTP_SSL", side_effect=OSError("boom")):
                self.assertFalse(send_email_alert("subj", "body"))  # 关键：不向上抛


if __name__ == "__main__":
    unittest.main()
