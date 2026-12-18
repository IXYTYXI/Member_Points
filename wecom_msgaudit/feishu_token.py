from __future__ import annotations

import threading
import time
from typing import Any

import requests

from wecom_msgaudit.retry import retry_call

_TOKEN_URL = "https://open.feishu.cn/open-apis/auth/v3/tenant_access_token/internal"

# 忽略 HTTP_PROXY / ALL_PROXY 等（如 Cursor 注入的本地代理），直连 open.feishu.cn
_feishu_http = requests.Session()
_feishu_http.trust_env = False


class FeishuTenantTokenProvider:
    """
    使用飞书自建应用 app_id/app_secret 获取 tenant_access_token。
    """

    def __init__(self, app_id: str, app_secret: str) -> None:
        self._app_id = app_id
        self._app_secret = app_secret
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
                r = _feishu_http.post(
                    _TOKEN_URL,
                    json={"app_id": self._app_id, "app_secret": self._app_secret},
                    timeout=30,
                )
                r.raise_for_status()
                return r.json()

            data: dict[str, Any] = retry_call(_fetch, label="feishu tenant_access_token")
            if data.get("code", -1) != 0:
                raise RuntimeError(
                    f"tenant_access_token 获取失败 code={data.get('code')} msg={data.get('msg')}"
                )
            token = str(data["tenant_access_token"])
            expires_in = int(data.get("expire", 7200))
            self._token = token
            self._expires_at = now + expires_in
            return token
