"""
企业微信 **HTTPS 辅助接口**（非会话存档 C SDK）。

## 在视频同步中的用途（`video_feishu_sync.run_video_feishu_sync`）

C SDK 只提供密文拉取与解密；以下信息常需本模块补全：

| 能力 | 典型方法 | 说明 |
|------|----------|------|
| 群显示名 | `resolve_room_display_name` | 内部群 `msgaudit/groupchat/get`，外部群 `externalcontact/groupchat/get` |
| 发送者展示名 | `resolve_sender_display_name`、外部群成员映射 | 与解密体 `from` 对应 |
| 发送者过滤 | `probe_sender_identity` | internal / external / unknown，供「仅客户」等策略 |
| 外部群判定 | `probe_external_groupchat` | `only_external_group_chat` 时使用 |

## Token

- 默认：`WECOM_MSGAUDIT_SECRET` 对应 access_token（存档相关接口）
- 客户联系类接口：若配置 `WECOM_APP_SECRET`，优先用自建应用 token（避免 48002）

**注意**：批量聊天记录明文走 `finance_sdk.WeWorkFinanceSDK.get_chat_data`，不在此模块。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import requests

from wecom_msgaudit.access_token import AccessTokenProvider
from wecom_msgaudit.retry import retry_call

_BASE = "https://qyapi.weixin.qq.com"


@dataclass(frozen=True)
class ExternalGroupMemberProfile:
    """外部客户群成员：群昵称与微信名（groupchat/get need_name=1）。"""

    group_nickname: str = ""
    wx_name: str = ""

    def in_group_primary(self) -> str:
        """与企微群聊气泡旁主展示一致：有群昵称用群昵称，否则用 name。"""
        return self.group_nickname or self.wx_name

    def feishu_sender(self, *, append_wx_when_differ: bool = True) -> str:
        """写入飞书「发送人」列；群昵称与微信名不同时可一并标注便于区分。"""
        primary = self.in_group_primary()
        if not primary:
            return ""
        if (
            append_wx_when_differ
            and self.group_nickname
            and self.wx_name
            and self.group_nickname != self.wx_name
        ):
            return f"{self.group_nickname}（微信：{self.wx_name}）"
        return primary


class MsgauditHttpClient:
    """
    企微会话存档场景的 HTTP 客户端。

    ``customer_token_provider`` 非空时，``externalcontact/*`` 等接口优先用自建应用 secret 换 token。
    """

    def __init__(
        self,
        token_provider: AccessTokenProvider,
        customer_token_provider: AccessTokenProvider | None = None,
    ) -> None:
        self._tokens = token_provider
        self._customer_tokens = customer_token_provider

    def _pick_token(self, *, use_customer_api: bool) -> str:
        if use_customer_api and self._customer_tokens is not None:
            return self._customer_tokens.get()
        return self._tokens.get()

    def _get_json_any(
        self,
        path: str,
        query: dict[str, Any],
        *,
        use_customer_api: bool = False,
    ) -> dict[str, Any]:
        """GET 并解析 JSON，不因 errcode 非 0 抛错（用于探测成员/客户身份）。"""
        def do() -> dict[str, Any]:
            token = self._pick_token(use_customer_api=use_customer_api)
            q = {"access_token": token, **query}
            r = requests.get(f"{_BASE}{path}", params=q, timeout=60)
            r.raise_for_status()
            return r.json()

        return retry_call(do, label=f"wecom GET {path}")

    def _get(
        self,
        path: str,
        query: dict[str, Any],
        *,
        use_customer_api: bool = False,
    ) -> dict[str, Any]:
        data = self._get_json_any(path, query, use_customer_api=use_customer_api)
        if data.get("errcode", 0) != 0:
            raise RuntimeError(
                f"API {path} 失败 errcode={data.get('errcode')} errmsg={data.get('errmsg')}"
            )
        return data

    def probe_sender_identity(self, from_id: str) -> str:
        """
        判断会话存档解密体 from 的发送者类型（用于过滤本校老师等内部账号）。
        - internal：`user/get` 成功（通讯录成员）
        - external：`user/get` 失败且 `externalcontact/get` 成功（客户联系外部联系人）
        - unknown：两者均失败（无权限、非客户 id、或上下游等特殊 id）

        勿用「wm/wo 前缀」推断：例如 `woc...` 以 `wo` 开头但并非简单的「外部」语义，且易误判。
        """
        uid = (from_id or "").strip()
        if not uid:
            return "unknown"
        u = self._get_json_any("/cgi-bin/user/get", {"userid": uid})
        if u.get("errcode", 0) == 0:
            return "internal"
        ex = self._get_json_any(
            "/cgi-bin/externalcontact/get",
            {"external_userid": uid},
            use_customer_api=True,
        )
        if ex.get("errcode", 0) == 0:
            return "external"
        return "unknown"

    def resolve_sender_display_name(self, from_id: str) -> str:
        """
        会话存档解密体 `from` → 通讯录或客户联系中的**展示姓名**（与探针 identity 相同的判定顺序，不按 wm/wo 前缀分支）。
        先 `user/get`，再 `externalcontact/get`。
        """
        uid = (from_id or "").strip()
        if not uid:
            return ""
        u = self._get_json_any("/cgi-bin/user/get", {"userid": uid})
        if u.get("errcode", 0) == 0:
            return str(u.get("name") or u.get("alias") or "").strip()
        ex = self._get_json_any(
            "/cgi-bin/externalcontact/get",
            {"external_userid": uid},
            use_customer_api=True,
        )
        if ex.get("errcode", 0) == 0:
            ec = ex.get("external_contact")
            if isinstance(ec, dict):
                n = str(ec.get("name") or "").strip()
                if n:
                    return n
            return str(ex.get("name") or "").strip()
        return ""

    def _post_json_any(
        self,
        path: str,
        json_body: dict[str, Any] | None = None,
        *,
        use_customer_api: bool = False,
    ) -> dict[str, Any]:
        def do() -> dict[str, Any]:
            token = self._pick_token(use_customer_api=use_customer_api)
            r = requests.post(
                f"{_BASE}{path}",
                params={"access_token": token},
                json=json_body or {},
                timeout=60,
            )
            r.raise_for_status()
            return r.json()

        return retry_call(do, label=f"wecom POST {path}")

    def resolve_room_display_name(self, roomid: str, *, try_external_group: bool = True) -> str:
        """
        由会话存档的 `roomid` 尽量解析**群聊显示名**。
        1) 内部群：`msgaudit/groupchat/get` → `roomname`
        2) 外部群：若开启 `try_external_group`，再调 `externalcontact/groupchat/get`
           （`chat_id` 使用会话存档中的同一 `roomid`）
        若均失败则返回空串（由调用方决定保留解密体里已有群名）。
        """
        rid = (roomid or "").strip()
        if not rid:
            return ""
        d1 = self._post_json_any(
            "/cgi-bin/msgaudit/groupchat/get",
            {"roomid": rid},
        )
        if d1.get("errcode", 0) == 0:
            return str(d1.get("roomname") or "").strip()
        if not try_external_group:
            return ""
        d2 = self._post_json_any(
            "/cgi-bin/externalcontact/groupchat/get",
            {"chat_id": rid, "need_name": 0},
            use_customer_api=True,
        )
        if d2.get("errcode", 0) == 0:
            gc = d2.get("group_chat")
            if isinstance(gc, dict):
                return str(gc.get("name") or "").strip()
        return ""

    def get_external_group_member_profiles(self, chat_id: str) -> dict[str, ExternalGroupMemberProfile]:
        """
        外部客户群成员资料（userid / external_userid → 群昵称 / 微信名）。
        文档：externalcontact/groupchat/get（need_name=1）
        """
        rid = (chat_id or "").strip()
        if not rid:
            return {}
        d = self._post_json_any(
            "/cgi-bin/externalcontact/groupchat/get",
            {"chat_id": rid, "need_name": 1},
            use_customer_api=True,
        )
        if d.get("errcode", 0) != 0:
            return {}
        gc = d.get("group_chat")
        if not isinstance(gc, dict):
            return {}
        members = gc.get("member_list") or []
        out: dict[str, ExternalGroupMemberProfile] = {}
        for m in members:
            if not isinstance(m, dict):
                continue
            uid = str(m.get("userid") or "").strip()
            if not uid:
                continue
            group_nick = str(m.get("group_nickname") or "").strip()
            wx_name = str(m.get("name") or "").strip()
            if group_nick or wx_name:
                out[uid] = ExternalGroupMemberProfile(group_nickname=group_nick, wx_name=wx_name)
        return out

    def get_external_group_member_display_map(self, chat_id: str) -> dict[str, str]:
        """兼容：仅返回群内主展示名（群昵称优先，否则微信名）。"""
        return {
            uid: p.in_group_primary()
            for uid, p in self.get_external_group_member_profiles(chat_id).items()
            if p.in_group_primary()
        }

    def probe_external_groupchat(self, roomid: str) -> bool:
        """
        判定 roomid 是否可被「外部群详情」接口识别。
        仅用于筛选「外部群」范围，不抛错。
        """
        rid = (roomid or "").strip()
        if not rid:
            return False
        d = self._post_json_any(
            "/cgi-bin/externalcontact/groupchat/get",
            {"chat_id": rid, "need_name": 0},
            use_customer_api=True,
        )
        return d.get("errcode", 0) == 0

    def _post(
        self,
        path: str,
        json_body: dict[str, Any] | None = None,
        *,
        use_customer_api: bool = False,
    ) -> dict[str, Any]:
        def do() -> dict[str, Any]:
            token = self._pick_token(use_customer_api=use_customer_api)
            url = f"{_BASE}{path}"
            r = requests.post(
                url,
                params={"access_token": token},
                json=json_body or {},
                timeout=60,
            )
            r.raise_for_status()
            data: dict[str, Any] = r.json()
            if data.get("errcode", 0) != 0:
                raise RuntimeError(
                    f"API {path} 失败 errcode={data.get('errcode')} errmsg={data.get('errmsg')}"
                )
            return data

        return retry_call(do, label=f"wecom POST {path}")

    def get_permit_user_list(self, type_: int | None = None) -> dict[str, Any]:
        """
        获取会话存档开启成员列表。
        文档：https://developer.work.weixin.qq.com/document/path/91614 （以当前官网为准）
        """
        body: dict[str, Any] = {}
        if type_ is not None:
            body["type"] = type_
        return self._post("/cgi-bin/msgaudit/get_permit_user_list", body)

    def get_robot_info(self, robot_id: str) -> dict[str, Any]:
        """
        通过 robot_id 获取机器人名称与创建者。
        文档：https://developer.work.weixin.qq.com/document/path/91774 （同页「获取机器人信息」）
        """
        return self._get("/cgi-bin/msgaudit/get_robot_info", {"robot_id": robot_id})

    def get_groupchat(self, roomid: str) -> dict[str, Any]:
        """
        获取会话内容存档内部群信息（含 roomname）。
        仅支持内部群；外部群等会返回非 0 errcode。
        文档：https://developer.work.weixin.qq.com/document/path/92951
        """
        return self._post("/cgi-bin/msgaudit/groupchat/get", {"roomid": roomid})

    def user_get(self, userid: str) -> dict[str, Any]:
        """
        读取通讯录成员（name 等），用于把会话里的 from 从 userid 转成姓名。
        文档：https://developer.work.weixin.qq.com/document/path/90196
        """
        return self._get("/cgi-bin/user/get", {"userid": userid})

    def externalcontact_get(self, external_userid: str) -> dict[str, Any]:
        """
        获取客户详情（外部联系人 name 等；`external_userid` 形态以企业内数据为准）。
        需应用具备客户联系权限；文档见开发者中心「获取客户详情」。
        """
        return self._get(
            "/cgi-bin/externalcontact/get",
            {"external_userid": external_userid},
            use_customer_api=True,
        )
