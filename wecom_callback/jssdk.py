"""企业微信网页 JS-SDK 签名（corp / agent jsapi_ticket）。"""

from __future__ import annotations

import hashlib
import os
import secrets
import threading
import time
from typing import Any, Literal

import requests

from wecom_msgaudit.access_token import AccessTokenProvider
from wecom_msgaudit.retry import retry_call

_CORP_TICKET_URL = "https://qyapi.weixin.qq.com/cgi-bin/get_jsapi_ticket"
_AGENT_TICKET_URL = "https://qyapi.weixin.qq.com/cgi-bin/ticket/get"


class JsapiTicketProvider:
    def __init__(self, token_provider: AccessTokenProvider, ticket_type: Literal["corp", "agent"]) -> None:
        self._token_provider = token_provider
        self._ticket_type = ticket_type
        self._lock = threading.Lock()
        self._ticket: str | None = None
        self._expires_at: float = 0.0

    def get(self) -> str:
        with self._lock:
            now = time.time()
            if self._ticket and now < self._expires_at - 180:
                return self._ticket

            token = self._token_provider.get()

            def _fetch() -> dict[str, Any]:
                if self._ticket_type == "corp":
                    r = requests.get(_CORP_TICKET_URL, params={"access_token": token}, timeout=30)
                else:
                    r = requests.get(
                        _AGENT_TICKET_URL,
                        params={"access_token": token, "type": "agent_config"},
                        timeout=30,
                    )
                r.raise_for_status()
                return r.json()

            label = f"wecom jsapi_ticket {self._ticket_type}"
            data: dict[str, Any] = retry_call(_fetch, label=label)
            if data.get("errcode", 0) != 0:
                raise RuntimeError(
                    f"{label} 失败 errcode={data.get('errcode')} errmsg={data.get('errmsg')}"
                )
            ticket = data.get("ticket")
            if not ticket:
                raise RuntimeError(f"{label} 响应缺少 ticket")
            self._ticket = str(ticket)
            self._expires_at = now + int(data.get("expires_in", 7200))
            return self._ticket


_token_provider: AccessTokenProvider | None = None
_corp_ticket_provider: JsapiTicketProvider | None = None
_agent_ticket_provider: JsapiTicketProvider | None = None
_init_lock = threading.Lock()


def _env(key: str, *fallbacks: str) -> str:
    for k in (key, *fallbacks):
        v = os.environ.get(k, "").strip()
        if v:
            return v
    return ""


def _ensure_providers() -> tuple[AccessTokenProvider, JsapiTicketProvider, JsapiTicketProvider]:
    """
    JS-SDK 签名需要两套 ticket：
      - corp ticket：用任意应用的 access_token 即可
      - agent ticket：必须用目标应用自身的 access_token

    环境变量优先级：
      WECOM_JSSDK_APP_SECRET  >  WECOM_APP_SECRET   （agent 签名专用 secret）
      WECOM_JSSDK_AGENT_ID    >  WECOM_AGENT_ID / WECOM_AgentId
    """
    global _token_provider, _corp_ticket_provider, _agent_ticket_provider
    with _init_lock:
        if _token_provider is None:
            corp_id = _env("WECOM_CORP_ID")
            jssdk_secret = _env("WECOM_JSSDK_APP_SECRET", "WECOM_APP_SECRET")
            if not corp_id or not jssdk_secret:
                raise RuntimeError(
                    "请设置 WECOM_CORP_ID 和 WECOM_JSSDK_APP_SECRET（或 WECOM_APP_SECRET）"
                )
            _token_provider = AccessTokenProvider(corp_id, jssdk_secret)
            _corp_ticket_provider = JsapiTicketProvider(_token_provider, "corp")
            _agent_ticket_provider = JsapiTicketProvider(_token_provider, "agent")
        assert _corp_ticket_provider is not None and _agent_ticket_provider is not None
        return _token_provider, _corp_ticket_provider, _agent_ticket_provider


def get_bootstrap() -> dict[str, Any]:
    corp_id = _env("WECOM_CORP_ID")
    agent_id = _env("WECOM_JSSDK_AGENT_ID", "WECOM_AGENT_ID", "WECOM_AgentId")
    if not corp_id or not agent_id:
        raise RuntimeError(
            "请设置 WECOM_CORP_ID 和 WECOM_JSSDK_AGENT_ID（或 WECOM_AGENT_ID）"
        )
    return {"corpId": corp_id, "agentId": int(agent_id)}


def build_signature(ticket: str, url: str) -> dict[str, Any]:
    nonce_str = secrets.token_hex(8)
    timestamp = int(time.time())
    plain = f"jsapi_ticket={ticket}&noncestr={nonce_str}&timestamp={timestamp}&url={url}"
    signature = hashlib.sha1(plain.encode("utf-8")).hexdigest()
    return {"timestamp": timestamp, "nonceStr": nonce_str, "signature": signature}


def sign_url(url: str, kind: Literal["corp", "agent"]) -> dict[str, Any]:
    url = url.strip()
    if not url:
        raise ValueError("url 不能为空")
    _, corp_tickets, agent_tickets = _ensure_providers()
    ticket_provider = corp_tickets if kind == "corp" else agent_tickets
    ticket = ticket_provider.get()
    return build_signature(ticket, url)
