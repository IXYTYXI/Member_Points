"""
从环境变量 / ``.env`` 加载联调与视频同步所需的配置 dataclass。

视频同步主链路会用到：

- ``WecomMsgauditConfig``：C SDK Init（corp_id + 会话存档 secret）
- ``FeishuConfig`` + ``FeishuBitableConfig``：飞书应用与目标多维表格

密钥与列名等完整列表见项目根目录 ``.env.example``。
"""

from __future__ import annotations

import os
from dataclasses import dataclass

from dotenv import load_dotenv

load_dotenv()


@dataclass(frozen=True)
class WecomMsgauditConfig:
    """企业微信会话存档：corp_id + 存档专用 secret（非普通应用 secret）。"""

    corp_id: str
    msgaudit_secret: str

    @classmethod
    def from_env(cls) -> WecomMsgauditConfig:
        corp_id = os.environ.get("WECOM_CORP_ID", "").strip()
        secret = os.environ.get("WECOM_MSGAUDIT_SECRET", "").strip()
        if not corp_id or not secret:
            raise ValueError(
                "请设置环境变量 WECOM_CORP_ID 与 WECOM_MSGAUDIT_SECRET，"
                "或复制 .env.example 为 .env 后填写。"
            )
        return cls(corp_id=corp_id, msgaudit_secret=secret)


@dataclass(frozen=True)
class FeishuConfig:
    """飞书自建应用凭证；视频同步用于 tenant_access_token。"""

    app_id: str
    app_secret: str
    docs_folder_token: str | None = None

    @classmethod
    def from_env(cls) -> "FeishuConfig":
        app_id = os.environ.get("FEISHU_APP_ID", "").strip()
        app_secret = os.environ.get("FEISHU_APP_SECRET", "").strip()
        folder_token = os.environ.get("FEISHU_DOCS_FOLDER_TOKEN", "").strip() or None
        if not app_id or not app_secret:
            raise ValueError(
                "请设置环境变量 FEISHU_APP_ID 与 FEISHU_APP_SECRET，"
                "或复制 .env.example 为 .env 后填写。"
            )
        return cls(app_id=app_id, app_secret=app_secret, docs_folder_token=folder_token)


@dataclass(frozen=True)
class FeishuBitableConfig:
    """多维表格定位：app_token（base）+ table_id（数据表）。"""

    app_token: str | None = None
    table_id: str | None = None

    @classmethod
    def from_env(cls) -> "FeishuBitableConfig":
        app_token = os.environ.get("FEISHU_BITABLE_APP_TOKEN", "").strip() or None
        table_id = os.environ.get("FEISHU_BITABLE_TABLE_ID", "").strip() or None
        return cls(app_token=app_token, table_id=table_id)
