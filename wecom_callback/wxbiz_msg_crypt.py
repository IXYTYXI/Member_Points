"""
企业微信回调加解密（URL 校验与 POST 密文），与官方「加解密方案」一致。
依赖：pycryptodome（项目 requirements 已包含）。
"""

from __future__ import annotations

import base64
import hashlib
import struct
import xml.etree.ElementTree as ET
from typing import Any

from Crypto.Cipher import AES

def _sha1_signature(token: str, timestamp: str, nonce: str, encrypt: str) -> str:
    parts = sorted([token, timestamp, nonce, encrypt])
    raw = "".join(parts).encode("utf-8")
    return hashlib.sha1(raw).hexdigest()


class WXBizMsgCrypt:
    def __init__(self, token: str, encoding_aes_key: str, receive_id: str) -> None:
        self._token = token
        self._receive_id = receive_id
        key = base64.b64decode(encoding_aes_key + "=")
        if len(key) != 32:
            raise ValueError("EncodingAESKey 解码后应为 32 字节")
        self._aes_key = key
        self._iv = key[:16]

    def verify_url(self, msg_signature: str, timestamp: str, nonce: str, echostr: str) -> str:
        """校验 GET 参数并解密 echostr，返回需作为 HTTP 响应体原样返回的明文。"""
        sig = _sha1_signature(self._token, timestamp, nonce, echostr)
        if sig != msg_signature:
            raise ValueError("msg_signature 校验失败")
        plain = self._decrypt_echostr(echostr)
        return plain

    def decrypt_msg(self, msg_signature: str, timestamp: str, nonce: str, xml_text: str) -> str:
        """解密 POST 中的 Encrypt 节点，返回明文 XML 字符串。"""
        root = ET.fromstring(xml_text)
        encrypt_node = root.find("Encrypt")
        if encrypt_node is None or not encrypt_node.text:
            raise ValueError("POST 体缺少 Encrypt")
        encrypt = encrypt_node.text
        sig = _sha1_signature(self._token, timestamp, nonce, encrypt)
        if sig != msg_signature:
            raise ValueError("msg_signature 校验失败")
        return self._decrypt_cipher_b64(encrypt)

    def _decrypt_echostr(self, echostr_b64: str) -> str:
        return self._decrypt_cipher_b64(echostr_b64)

    def _decrypt_cipher_b64(self, b64: str) -> str:
        raw = base64.b64decode(b64)
        cipher = AES.new(self._aes_key, AES.MODE_CBC, self._iv)
        decrypted = cipher.decrypt(raw)
        pad_len = decrypted[-1]
        if pad_len < 1 or pad_len > 32:
            raise ValueError("无效的 PKCS#7 填充")
        decrypted = decrypted[:-pad_len]
        if len(decrypted) < 20:
            raise ValueError("解密后长度过短")
        msg_len = struct.unpack("!I", decrypted[16:20])[0]
        end = 20 + msg_len
        if end > len(decrypted):
            raise ValueError("消息长度字段异常")
        msg = decrypted[20:end]
        corp = decrypted[end:].decode("utf-8")
        if corp != self._receive_id:
            raise ValueError("解密尾部 CorpId 与配置不一致")
        return msg.decode("utf-8")


def parse_callback_xml_plain(plain_xml: str) -> dict[str, Any]:
    """将解密后的明文 XML 解析为扁平 dict（仅常用字段，未知标签忽略）。"""
    root = ET.fromstring(plain_xml)
    out: dict[str, Any] = {}
    for child in root:
        tag = child.tag.split("}")[-1]
        if child.text is not None:
            out[tag] = child.text
    return out
