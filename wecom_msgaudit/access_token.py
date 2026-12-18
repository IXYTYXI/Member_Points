from __future__ import annotations

import threading
import time
from typing import Any

import requests

from wecom_msgaudit.retry import retry_call

_TOKEN_URL = "https://qyapi.weixin.qq.com/cgi-bin/gettoken"


class AccessTokenProvider:
    """
    使用「会话内容存档」应用的 corpsecret 换取 access_token。
    官方文档与通讯录等应用相同：GET gettoken
    """

    def __init__(self, corp_id: str, corp_secret: str) -> None:
        self._corp_id = corp_id
        self._corp_secret = corp_secret
        self._lock = threading.Lock()
        self._token: str | None = None
        self._expires_at: float = 0.0

    def get(self) -> str:
        with self._lock:
            now = time.time()
            # 提前 3 分钟刷新，避免边界时刻失败
            if self._token and now < self._expires_at - 180:
                return self._token

            def _fetch() -> dict[str, Any]:
                r = requests.get(
                    _TOKEN_URL,
                    params={
                        "corpid": self._corp_id,
                        "corpsecret": self._corp_secret,
                    },
                    timeout=30,
                )
                r.raise_for_status()
                return r.json()

            data: dict[str, Any] = retry_call(_fetch, label="wecom gettoken")
            if data.get("errcode", 0) != 0:
                raise RuntimeError(
                    f"gettoken 失败 errcode={data.get('errcode')} errmsg={data.get('errmsg')}"
                )
            token = data["access_token"]
            expires_in = int(data.get("expires_in", 7200))
            self._token = token
            self._expires_at = now + expires_in
            return token
