from __future__ import annotations

from typing import Any

import requests

from wecom_msgaudit.feishu_token import FeishuTenantTokenProvider

_BASE = "https://open.feishu.cn/open-apis"

_feishu_http = requests.Session()
_feishu_http.trust_env = False


class FeishuDocsClient:
    """
    飞书文档侧最小客户端：
    - create_docx：创建新版文档（docx）。
    """

    def __init__(self, token_provider: FeishuTenantTokenProvider) -> None:
        self._tokens = token_provider

    def _post(self, path: str, json_body: dict[str, Any]) -> dict[str, Any]:
        token = self._tokens.get()
        r = _feishu_http.post(
            f"{_BASE}{path}",
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json; charset=utf-8",
            },
            json=json_body,
            timeout=60,
        )
        r.raise_for_status()
        data: dict[str, Any] = r.json()
        if data.get("code", -1) != 0:
            raise RuntimeError(
                f"API {path} 失败 code={data.get('code')} msg={data.get('msg')}"
            )
        return data

    def create_docx(self, title: str, folder_token: str | None = None) -> dict[str, Any]:
        body: dict[str, Any] = {"title": title}
        if folder_token:
            body["folder_token"] = folder_token
        return self._post("/docx/v1/documents", body)
