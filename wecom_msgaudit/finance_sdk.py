"""
企业微信会话内容存档 **C SDK** 的 Python 封装（ctypes）。

## 在视频同步链路中的位置

``video_feishu_sync.run_video_feishu_sync`` → ``WeWorkFinanceSDK``：

1. ``get_chat_data(seq, limit)``：拉一批密文聊天记录（官方上限 1000 条/次）
2. 对每条调用 ``decrypt_chat_msg``：RSA 解 random_key + SDK DecryptData → JSON 明文
3. 写入阶段对候选视频调用 ``get_media_data(sdkfileid)``：分片下载二进制

## 内存与生命周期（必读）

- ``GetChatData`` / ``DecryptData`` 使用 ``NewSlice`` 分配输出，**必须** ``FreeSlice``
- ``GetMediaData`` 使用 ``NewMediaData``，**必须** ``FreeMediaData``
- 顺序与官方 C 示例一致，勿对栈上结构体调用 Free*

## 环境变量

- ``WECOM_FINANCE_SDK_SO``：``.so`` 绝对路径（解压腾讯 tar 后）
- ``WECOM_RSA_PRIVATE_KEY_PATH_V{n}``：与后台 ``publickey_ver`` 对应的 PEM 私钥
- ``WECOM_SDK_PROXY`` / ``WECOM_SDK_PROXY_PASSWD``：可选代理（传给 C 接口）
- ``WECOM_SDK_MEDIA_TIMEOUT``：``GetMediaData`` 单片超时秒数，默认 60。过短时大视频会被 SDK 报成 10002（数据解析失败）

结构体定义以腾讯 ``libWeWorkFinanceSdk_C.h`` 为准。
"""

from __future__ import annotations

import base64
import json
import os
from ctypes import (
    CDLL,
    POINTER,
    Structure,
    c_char_p,
    c_int,
    c_ulong,
    c_ulonglong,
    c_void_p,
    create_string_buffer,
    string_at,
)
from typing import Any, Optional

from Crypto import Random
from Crypto.Cipher import PKCS1_v1_5
from Crypto.Hash import SHA
from Crypto.PublicKey import RSA

from wecom_msgaudit.exceptions import (
    FinanceSDKDecryptError,
    FinanceSDKGetChatDataError,
    FinanceSDKGetMediaError,
    FinanceSDKInitError,
)
from wecom_msgaudit.retry import retry_call


def _proxy_passwd_for_c() -> tuple[c_char_p | None, c_char_p | None]:
    """与官方文档一致：GetChatData / GetMediaData 可选 socks5/http 代理及账号密码。"""
    px = os.environ.get("WECOM_SDK_PROXY", "").strip()
    pw = os.environ.get("WECOM_SDK_PROXY_PASSWD", "").strip()
    return (
        c_char_p(px.encode("utf-8")) if px else None,
        c_char_p(pw.encode("utf-8")) if pw else None,
    )


class Slice(Structure):
    _fields_ = [("buf", c_void_p), ("len", c_int)]


class MediaData(Structure):
    _fields_ = [
        ("outindexbuf", c_void_p),
        ("out_len", c_int),
        ("data", c_void_p),
        ("data_len", c_int),
        ("is_finish", c_int),
    ]


def _load_private_keys_from_env() -> list[str | None]:
    """按版本 1..3 读取 PEM 文件路径；未配置则为 None。"""
    keys: list[str | None] = []
    for i in range(1, 4):
        p = os.environ.get(f"WECOM_RSA_PRIVATE_KEY_PATH_V{i}", "").strip()
        if not p:
            p = os.environ.get("WECOM_RSA_PRIVATE_KEY_PATH", "").strip() if i == 1 else ""
        if p and os.path.isfile(p):
            with open(p, encoding="utf-8") as f:
                keys.append(f.read())
        else:
            keys.append(None)
    return keys


class WeWorkFinanceSDK:
    """
    会话存档 SDK 会话句柄封装；建议 ``with WeWorkFinanceSDK(...) as sdk:`` 确保 ``DestroySdk``。

    ``corp_secret`` 须为管理后台「会话内容存档」专用 Secret，非普通应用 Secret。
    """

    def __init__(
        self,
        corp_id: str,
        corp_secret: str,
        private_keys: list[str | None] | None = None,
        *,
        lib_path: str | None = None,
    ) -> None:
        # 加载 .so、绑定 C 函数签名、Init(corpid, secret)、按版本加载 RSA 私钥
        so = (lib_path or os.environ.get("WECOM_FINANCE_SDK_SO", "")).strip()
        if not so or not os.path.isfile(so):
            raise FileNotFoundError(
                "未找到会话存档动态库。请解压官方 tar 后设置环境变量 WECOM_FINANCE_SDK_SO 为 .so 绝对路径"
            )

        self._dll = CDLL(so)
        self._dll.NewSdk.restype = c_void_p
        self._dll.Init.argtypes = [c_void_p, c_char_p, c_char_p]
        self._dll.Init.restype = c_int
        self._dll.GetChatData.argtypes = [
            c_void_p,
            c_ulonglong,
            c_ulong,
            c_char_p,
            c_char_p,
            c_int,
            POINTER(Slice),
        ]
        self._dll.GetChatData.restype = c_int
        self._dll.NewSlice.argtypes = []
        self._dll.NewSlice.restype = POINTER(Slice)
        self._dll.DecryptData.argtypes = [c_char_p, c_char_p, POINTER(Slice)]
        self._dll.DecryptData.restype = c_int
        self._dll.GetMediaData.argtypes = [
            c_void_p,
            c_char_p,
            c_char_p,
            c_char_p,
            c_char_p,
            c_int,
            POINTER(MediaData),
        ]
        self._dll.GetMediaData.restype = c_int
        self._dll.NewMediaData.argtypes = []
        self._dll.NewMediaData.restype = POINTER(MediaData)
        self._dll.FreeMediaData.argtypes = [POINTER(MediaData)]
        self._dll.FreeMediaData.restype = None
        self._dll.FreeSlice.argtypes = [POINTER(Slice)]
        self._dll.FreeSlice.restype = None
        self._dll.DestroySdk.argtypes = [c_void_p]
        self._dll.DestroySdk.restype = None

        self._sdk = self._dll.NewSdk()
        cid = corp_id.encode("utf-8") if isinstance(corp_id, str) else corp_id
        csec = corp_secret.encode("utf-8") if isinstance(corp_secret, str) else corp_secret
        ret = self._dll.Init(c_void_p(self._sdk), c_char_p(cid), c_char_p(csec))
        if ret != 0:
            self._dll.DestroySdk(c_void_p(self._sdk))
            raise FinanceSDKInitError(ret, "Init 失败，请检查 corpid/secret 是否为会话内容存档 Secret")

        self._ciphers: list[Optional[Any]] = []
        pk = private_keys if private_keys is not None else _load_private_keys_from_env()
        for idx, pem in enumerate(pk, start=1):
            if not pem:
                self._ciphers.append(None)
            else:
                self._ciphers.append(PKCS1_v1_5.new(RSA.import_key(pem)))

    def close(self) -> None:
        if getattr(self, "_sdk", None):
            self._dll.DestroySdk(c_void_p(self._sdk))
            self._sdk = None

    def __enter__(self) -> WeWorkFinanceSDK:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    def _cipher_for_ver(self, publickey_ver: int) -> Any:
        if publickey_ver < 1 or publickey_ver > len(self._ciphers):
            raise FinanceSDKDecryptError(-1, f"公钥版本 {publickey_ver} 无对应私钥，请配置 WECOM_RSA_PRIVATE_KEY_PATH_V{publickey_ver}")
        c = self._ciphers[publickey_ver - 1]
        if c is None:
            raise FinanceSDKDecryptError(-1, f"公钥版本 {publickey_ver} 未配置私钥 PEM")
        return c

    def decrypt_chat_msg(
        self,
        publickey_ver: int,
        encrypt_random_key_b64: str,
        encrypt_chat_msg: str,
    ) -> dict[str, Any]:
        """
        解密单条 chatdata 为明文 JSON（msgtype、msgtime、roomid、video.sdkfileid 等）。

        流程：RSA 解密 ``encrypt_random_key`` 得对称密钥 → ``DecryptData`` 解 ``encrypt_chat_msg``。
        使用 ``json.loads(..., strict=False)`` 容忍正文中的未转义控制字符。
        """
        cipher = self._cipher_for_ver(publickey_ver)
        dsize = SHA.digest_size
        sentinel = Random.new().read(15 + dsize)
        enc_key_raw = base64.b64decode(encrypt_random_key_b64)
        decrypted_key = cipher.decrypt(enc_key_raw, sentinel)
        if decrypted_key is sentinel or not decrypted_key:
            raise FinanceSDKDecryptError(-1, "RSA 解密 encrypt_random_key 失败，请核对私钥与后台公钥是否配对")

        key_bytes = decrypted_key if isinstance(decrypted_key, (bytes, bytearray)) else str(decrypted_key).encode()
        msg_bytes = encrypt_chat_msg.encode("utf-8") if isinstance(encrypt_chat_msg, str) else encrypt_chat_msg

        # 官方 C 示例：DecryptData 前必须 NewSlice，结束后 FreeSlice（勿对栈上 Slice 调用 FreeSlice）
        key_buf = create_string_buffer(key_bytes)
        msg_buf = create_string_buffer(msg_bytes)
        out = self._dll.NewSlice()
        if not out:
            raise FinanceSDKDecryptError(-1, "NewSlice 返回空指针")
        try:
            ret = self._dll.DecryptData(key_buf, msg_buf, out)
            if ret != 0:
                raise FinanceSDKDecryptError(ret, "DecryptData 失败")
            if not out.contents.buf or out.contents.len <= 0:
                raise FinanceSDKDecryptError(-1, "DecryptData 返回空 Slice")
            raw = string_at(out.contents.buf, out.contents.len)
            text = raw.decode("utf-8")
            # 解密 JSON 偶发含未转义 ASCII 控制字符（如消息正文里的换行），strict=True 会 JSONDecodeError
            return json.loads(text, strict=False)
        finally:
            self._dll.FreeSlice(out)

    def _get_chat_data_raw(self, seq: int, limit: int, *, timeout_sec: int) -> list[dict[str, Any]]:
        """单次 GetChatData：拉一批密文并校验 errcode，返回原始 chatdata 列表（不解密）。

        网络错误（C 返回码 10001 等）在此抛 ``FinanceSDKGetChatDataError``，由 ``get_chat_data``
        的 ``retry_call`` 按退避重试；本函数无累积状态，重试即重新整批拉取，安全幂等。
        """
        proxy, passwd = _proxy_passwd_for_c()
        chat = self._dll.NewSlice()
        if not chat:
            raise FinanceSDKGetChatDataError(-1, "NewSlice 返回空指针")
        try:
            ret = self._dll.GetChatData(
                c_void_p(self._sdk),
                c_ulonglong(seq),
                c_ulong(limit),
                proxy,
                passwd,
                c_int(timeout_sec),
                chat,
            )
            if ret != 0:
                raise FinanceSDKGetChatDataError(ret, "GetChatData 失败")
            if not chat.contents.buf or chat.contents.len <= 0:
                raise FinanceSDKGetChatDataError(-1, "GetChatData 返回空 Slice")
            payload = json.loads(string_at(chat.contents.buf, chat.contents.len).decode("utf-8"))
        finally:
            self._dll.FreeSlice(chat)

        if payload.get("errcode", 0) != 0:
            raise FinanceSDKGetChatDataError(int(payload.get("errcode", -1)), str(payload.get("errmsg", "")))
        return payload.get("chatdata") or []

    def get_chat_data(self, seq: int, limit: int = 1000, *, timeout_sec: int = 10) -> list[dict[str, Any]]:
        """
        从 ``seq`` 起拉取一批会话记录（升序）。

        返回 list 元素为官方 chatdata 字段 + ``decrypted_chat_msg``（解密成功时）。
        解密 JSON 失败时保留行但不带 ``decrypted_chat_msg``，上游扫描会跳过。

        网络抖动（10001 等）会在拉取阶段自动重试（见 ``wecom_msgaudit.retry``）；解密为本地计算，不重试。
        """
        if limit > 1000:
            raise ValueError("limit 最大 1000")
        chatdata = retry_call(
            lambda: self._get_chat_data_raw(seq, limit, timeout_sec=timeout_sec),
            label=f"GetChatData seq={seq} limit={limit}",
        )
        result: list[dict[str, Any]] = []
        for row in chatdata:
            item = dict(row)
            try:
                item["decrypted_chat_msg"] = self.decrypt_chat_msg(
                    int(row["publickey_ver"]),
                    row["encrypt_random_key"],
                    row["encrypt_chat_msg"],
                )
            except json.JSONDecodeError:
                # 解密串仍非法 JSON 时保留本条以便 seq 统计；不写 decrypted_chat_msg，上游按非 dict 跳过
                pass
            result.append(item)
        return result

    def get_media_data(self, sdkfileid: str, *, timeout_sec: int | None = None) -> bytes:
        """
        按 ``sdkfileid`` 分片下载媒体（视频/文件），循环 ``GetMediaData`` 直至 ``is_finish``。

        ``indexbuf`` 由 SDK 在上一片返回，下一片原样回传；所有分片拼接为完整 bytes。
        网络抖动（10001 等）会整段重新下载并重试（见 ``wecom_msgaudit.retry``）。
        单片超时过短时，大文件的半截响应会被 SDK 报成 10002，因此默认 60 秒。
        """
        if timeout_sec is None:
            raw = os.environ.get("WECOM_SDK_MEDIA_TIMEOUT", "60").strip() or "60"
            try:
                timeout_sec = int(raw)
            except ValueError:
                timeout_sec = 60
        timeout_sec = max(1, timeout_sec)
        sf = sdkfileid.encode("utf-8") if isinstance(sdkfileid, str) else sdkfileid
        return retry_call(
            lambda: self._get_media_data_once(sf, timeout_sec=timeout_sec),
            label="GetMediaData",
        )

    def _get_media_data_once(self, sf: bytes, *, timeout_sec: int) -> bytes:
        """单次完整下载：从首片拉到 ``is_finish``；中途网络失败则整体抛出，由上层重试整段。"""
        chunks: list[bytes] = []
        index_bytes = b""
        proxy, passwd = _proxy_passwd_for_c()

        while True:
            md = self._dll.NewMediaData()
            if not md:
                raise FinanceSDKGetMediaError(-1, "NewMediaData 返回空指针")
            try:
                idx_buf = create_string_buffer(index_bytes) if index_bytes else create_string_buffer(b"")
                ret = self._dll.GetMediaData(
                    c_void_p(self._sdk),
                    idx_buf,
                    c_char_p(sf),
                    proxy,
                    passwd,
                    c_int(timeout_sec),
                    md,
                )
                if ret != 0:
                    raise FinanceSDKGetMediaError(ret, "GetMediaData 失败")

                m = md.contents
                if m.data and m.data_len > 0:
                    chunks.append(string_at(m.data, m.data_len))

                if m.is_finish:
                    break

                if not m.outindexbuf or m.out_len <= 0:
                    raise FinanceSDKGetMediaError(-1, "分片未结束但 outindexbuf 为空")

                index_bytes = bytes(string_at(m.outindexbuf, m.out_len))
            finally:
                self._dll.FreeMediaData(md)

        return b"".join(chunks)
