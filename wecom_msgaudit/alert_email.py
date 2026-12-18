"""
任务失败时通过 SMTP 发送**邮件告警**（运维提醒，非业务数据）。

为何需要：``sync-videos-feishu`` 每天定时跑一次，若出现 ``create_record`` 写入失败、
媒体下载/上传入死信队列、或顶层异常崩溃，过去只能事后翻 ``logs/`` 或 ``journalctl``
才发现，往往次日才察觉漏数。本模块在任务结束（或崩溃）时发一封邮件到 ``ALERT_EMAIL_TO``，
便于当天介入。对应《实现方案》阶段 1「失败告警」。

## 触发方
- ``video_feishu_sync.run_video_feishu_sync``：写入失败 / 死信积压时（受 ``ALERT_EMAIL_ON_FAILURE``）
- ``main.py`` sync 分支：捕获顶层未处理异常时**无条件**发（崩溃即最严重失败）

## 环境变量（均在 .env，缺失则静默禁用、不影响主任务）
- ``ALERT_EMAIL_ENABLED``：``1/0`` 总开关；留空时按「是否配置了 SMTP_HOST 与 TO」自动判断
- ``ALERT_SMTP_HOST`` / ``ALERT_SMTP_PORT``：SMTP 服务器；端口留空时按 security 推断（ssl=465，否则 587）
- ``ALERT_SMTP_USER`` / ``ALERT_SMTP_PASSWORD``：登录账号与密码（多数邮箱用「授权码」而非登录密码）
- ``ALERT_SMTP_SECURITY``：``ssl`` | ``starttls`` | ``none``，默认 ``ssl``
- ``ALERT_EMAIL_FROM``：发件人，默认取 ``ALERT_SMTP_USER``
- ``ALERT_EMAIL_TO``：收件人，逗号分隔（**必填**才会真正发送）
- ``ALERT_EMAIL_SUBJECT_PREFIX``：主题前缀，默认 ``[企微视频同步] ``
- ``ALERT_SMTP_TIMEOUT``：连接超时秒，默认 20

发送成功打 stdout JSON，失败/跳过打 stderr JSON；**任何情况都不抛异常**，不影响退出码。
"""

from __future__ import annotations

import json
import os
import smtplib
import ssl as ssl_mod
import sys
from dataclasses import dataclass
from email.message import EmailMessage
from email.utils import formatdate, make_msgid


def _truthy(name: str, default: bool = False) -> bool:
    v = os.environ.get(name, "").strip().lower()
    if not v:
        return default
    return v in ("1", "true", "yes", "on")


@dataclass(frozen=True)
class EmailAlertConfig:
    """从环境变量解析的 SMTP 告警配置。"""

    host: str
    port: int
    user: str
    password: str
    security: str  # ssl | starttls | none
    sender: str
    recipients: tuple[str, ...]
    subject_prefix: str
    timeout: int
    enabled: bool

    @classmethod
    def from_env(cls) -> EmailAlertConfig:
        host = os.environ.get("ALERT_SMTP_HOST", "").strip()
        security = (os.environ.get("ALERT_SMTP_SECURITY", "ssl").strip().lower() or "ssl")
        if security not in ("ssl", "starttls", "none"):
            security = "ssl"
        default_port = 465 if security == "ssl" else 587
        port_raw = os.environ.get("ALERT_SMTP_PORT", "").strip()
        try:
            port = int(port_raw) if port_raw else default_port
        except ValueError:
            port = default_port
        user = os.environ.get("ALERT_SMTP_USER", "").strip()
        # 密码不 strip：少数授权码可能含特殊字符；但通常无前后空格
        password = os.environ.get("ALERT_SMTP_PASSWORD", "")
        sender = os.environ.get("ALERT_EMAIL_FROM", "").strip() or user
        to_raw = os.environ.get("ALERT_EMAIL_TO", "").strip()
        recipients = tuple(
            x.strip() for x in to_raw.replace(";", ",").split(",") if x.strip()
        )
        subject_prefix = os.environ.get("ALERT_EMAIL_SUBJECT_PREFIX", "[企微视频同步] ")
        timeout_raw = os.environ.get("ALERT_SMTP_TIMEOUT", "").strip()
        try:
            timeout = int(timeout_raw) if timeout_raw else 20
        except ValueError:
            timeout = 20
        enabled_env = os.environ.get("ALERT_EMAIL_ENABLED", "").strip().lower()
        if enabled_env in ("1", "true", "yes", "on"):
            enabled = True
        elif enabled_env in ("0", "false", "no", "off"):
            enabled = False
        else:
            # 未显式设置时：配齐 host + 收件人即视为启用
            enabled = bool(host and recipients)
        return cls(
            host=host,
            port=port,
            user=user,
            password=password,
            security=security,
            sender=sender,
            recipients=recipients,
            subject_prefix=subject_prefix,
            timeout=timeout,
            enabled=enabled,
        )

    def is_sendable(self) -> tuple[bool, str]:
        """返回 (能否发送, 跳过原因)；原因用于 stderr 诊断。"""
        if not self.enabled:
            return False, "disabled"
        if not self.host:
            return False, "no_smtp_host"
        if not self.recipients:
            return False, "no_recipients"
        if not self.sender:
            return False, "no_sender"
        return True, "ok"


def send_email_alert(subject: str, body: str, *, cfg: EmailAlertConfig | None = None) -> bool:
    """
    发送一封纯文本告警邮件。返回是否真正发出。

    配置不完整时静默跳过（打 stderr，返回 False）；SMTP 异常被捕获，绝不向上抛，
    以免「告警本身失败」反而中断主任务。
    """
    cfg = cfg or EmailAlertConfig.from_env()
    ok, reason = cfg.is_sendable()
    if not ok:
        print(
            json.dumps({"alert_email": "skipped", "reason": reason}, ensure_ascii=False),
            file=sys.stderr,
        )
        return False

    msg = EmailMessage()
    msg["Subject"] = f"{cfg.subject_prefix}{subject}"
    msg["From"] = cfg.sender
    msg["To"] = ", ".join(cfg.recipients)
    msg["Date"] = formatdate(localtime=True)
    try:
        msg["Message-ID"] = make_msgid()
    except Exception:
        pass
    msg.set_content(body)

    try:
        if cfg.security == "ssl":
            ctx = ssl_mod.create_default_context()
            with smtplib.SMTP_SSL(cfg.host, cfg.port, timeout=cfg.timeout, context=ctx) as s:
                if cfg.user:
                    s.login(cfg.user, cfg.password)
                s.send_message(msg)
        else:
            with smtplib.SMTP(cfg.host, cfg.port, timeout=cfg.timeout) as s:
                if cfg.security == "starttls":
                    s.starttls(context=ssl_mod.create_default_context())
                if cfg.user:
                    s.login(cfg.user, cfg.password)
                s.send_message(msg)
    except Exception as e:
        print(
            json.dumps(
                {"alert_email": "send_failed", "error": str(e), "to": list(cfg.recipients)},
                ensure_ascii=False,
            ),
            file=sys.stderr,
        )
        return False

    print(
        json.dumps(
            {"alert_email": "sent", "to": list(cfg.recipients), "subject": msg["Subject"]},
            ensure_ascii=False,
        )
    )
    return True
