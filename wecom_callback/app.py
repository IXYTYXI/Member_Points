"""
企业微信回调（同一 uvicorn 进程内多路径）：

1) 会话内容存档「接收事件服务器」
   GET/POST /wechat
   凭据：WECOM_CALLBACK_TOKEN、WECOM_CALLBACK_ENCODING_AES_KEY（与后台会话存档一致）

2) 自建应用「接收消息」API 模式（后台 URL：https://api.lab.yc345.tv/wechat/app/callback）
   GET/POST /wechat/app/callback ，另保留 GET/POST /wechat/app 与同逻辑兼容旧配置
   凭据：WECOM_APP_CALLBACK_TOKEN、WECOM_APP_CALLBACK_ENCODING_AES_KEY
   （须与该应用在管理后台单独生成的 Token、EncodingAESKey 一致；ReceiveId 使用企业 corpid）
"""

from __future__ import annotations

import logging
import os
import urllib.parse
from pathlib import Path
from typing import Annotated

from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import PlainTextResponse

from wecom_callback.jssdk import get_bootstrap, sign_url
from wecom_callback.wxbiz_msg_crypt import WXBizMsgCrypt, parse_callback_xml_plain

_env_file = Path(__file__).resolve().parents[1] / ".env"
if _env_file.is_file():
    load_dotenv(_env_file)

logging.basicConfig(
    level=os.environ.get("WECOM_CALLBACK_LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
logger = logging.getLogger("wecom_callback")


def _load_crypt_session() -> WXBizMsgCrypt:
    token = os.environ.get("WECOM_CALLBACK_TOKEN", "").strip()
    aes_key = os.environ.get("WECOM_CALLBACK_ENCODING_AES_KEY", "").strip()
    corp_id = os.environ.get("WECOM_CORP_ID", "").strip()
    if not token or not aes_key or not corp_id:
        raise RuntimeError(
            "请设置环境变量 WECOM_CALLBACK_TOKEN、WECOM_CALLBACK_ENCODING_AES_KEY、WECOM_CORP_ID（可用 .env）"
        )
    return WXBizMsgCrypt(token=token, encoding_aes_key=aes_key, receive_id=corp_id)


def _load_crypt_agent_app() -> WXBizMsgCrypt:
    """自建应用接收消息；Token/AESKey 与会话存档那套互相独立。"""
    token = os.environ.get("WECOM_APP_CALLBACK_TOKEN", "").strip()
    aes_key = os.environ.get("WECOM_APP_CALLBACK_ENCODING_AES_KEY", "").strip()
    corp_id = os.environ.get("WECOM_CORP_ID", "").strip()
    if not token or not aes_key or not corp_id:
        raise RuntimeError(
            "请设置 WECOM_APP_CALLBACK_TOKEN、WECOM_APP_CALLBACK_ENCODING_AES_KEY、WECOM_CORP_ID"
        )
    return WXBizMsgCrypt(token=token, encoding_aes_key=aes_key, receive_id=corp_id)


app = FastAPI(
    title="WeCom callback",
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)


@app.get("/healthz", response_class=PlainTextResponse)
async def healthz() -> str:
    """供 nginx/upstream 与健康检查探测。"""
    return "ok"


@app.get("/api/jssdk/bootstrap")
async def jssdk_bootstrap() -> dict[str, object]:
    """网页 JS-SDK 初始化：返回 corpId / agentId（不含密钥）。"""
    try:
        return get_bootstrap()
    except RuntimeError as e:
        raise HTTPException(status_code=503, detail=str(e)) from e


@app.get("/api/jssdk/sign")
async def jssdk_sign(
    url: Annotated[str, Query(description="当前页面 URL（不含 # 及后面部分）")],
    kind: Annotated[str, Query(description="corp 或 agent")] = "agent",
) -> dict[str, object]:
    """生成 ww.register 所需的 JS-SDK 签名。"""
    if kind not in ("corp", "agent"):
        raise HTTPException(status_code=400, detail="kind 必须为 corp 或 agent")
    try:
        return sign_url(url, kind)  # type: ignore[arg-type]
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except RuntimeError as e:
        raise HTTPException(status_code=503, detail=str(e)) from e


@app.get("/wechat")
async def wechat_verify(
    msg_signature: Annotated[str, Query()],
    timestamp: Annotated[str, Query()],
    nonce: Annotated[str, Query()],
    echostr: Annotated[str, Query()],
) -> Response:
    """企业微信保存回调配置时的 URL 校验。"""
    echostr = urllib.parse.unquote(echostr)
    try:
        crypt = _load_crypt_session()
        plain = crypt.verify_url(msg_signature, timestamp, nonce, echostr)
    except Exception as e:
        logger.warning("URL 校验失败: %s", e)
        return PlainTextResponse("verify fail", status_code=403)
    logger.info("URL 校验成功")
    return PlainTextResponse(plain, media_type="text/plain; charset=utf-8")


@app.post("/wechat")
async def wechat_event(
    request: Request,
    msg_signature: Annotated[str, Query()],
    timestamp: Annotated[str, Query()],
    nonce: Annotated[str, Query()],
) -> PlainTextResponse:
    """事件推送：解密 XML 后记录日志，并返回 success（明文）。"""
    body = (await request.body()).decode("utf-8", errors="replace")
    try:
        crypt = _load_crypt_session()
        plain_xml = crypt.decrypt_msg(msg_signature, timestamp, nonce, body)
        fields = parse_callback_xml_plain(plain_xml)
        logger.info("事件推送解密成功: %s", fields)
    except Exception as e:
        logger.exception("事件处理失败: %s", e)
        return PlainTextResponse("fail", status_code=500)
    return PlainTextResponse("success", media_type="text/plain; charset=utf-8")


async def _wechat_agent_app_verify(
    msg_signature: str,
    timestamp: str,
    nonce: str,
    echostr: str,
    *,
    log_path: str,
) -> Response:
    echostr = urllib.parse.unquote(echostr)
    try:
        crypt = _load_crypt_agent_app()
        plain = crypt.verify_url(msg_signature, timestamp, nonce, echostr)
    except RuntimeError as e:
        logger.warning("自建应用回调未配置: %s", e)
        return PlainTextResponse("app callback not configured", status_code=503)
    except Exception as e:
        logger.warning("自建应用 URL 校验失败: %s", e)
        return PlainTextResponse("verify fail", status_code=403)
    logger.info("自建应用 URL 校验成功 (%s)", log_path)
    return PlainTextResponse(plain, media_type="text/plain; charset=utf-8")


async def _wechat_agent_app_event(
    request: Request,
    msg_signature: str,
    timestamp: str,
    nonce: str,
) -> PlainTextResponse:
    body = (await request.body()).decode("utf-8", errors="replace")
    try:
        crypt = _load_crypt_agent_app()
        plain_xml = crypt.decrypt_msg(msg_signature, timestamp, nonce, body)
        fields = parse_callback_xml_plain(plain_xml)
        logger.info("自建应用推送解密成功: %s", fields)
    except RuntimeError as e:
        logger.warning("自建应用回调未配置: %s", e)
        return PlainTextResponse("app callback not configured", status_code=503)
    except Exception as e:
        logger.exception("自建应用事件处理失败: %s", e)
        return PlainTextResponse("fail", status_code=500)
    return PlainTextResponse("success", media_type="text/plain; charset=utf-8")


@app.get("/wechat/app/callback")
async def wechat_agent_callback_verify(
    msg_signature: Annotated[str, Query()],
    timestamp: Annotated[str, Query()],
    nonce: Annotated[str, Query()],
    echostr: Annotated[str, Query()],
) -> Response:
    """自建应用「接收消息」URL 校验（推荐路径）。"""
    return await _wechat_agent_app_verify(
        msg_signature,
        timestamp,
        nonce,
        echostr,
        log_path="/wechat/app/callback",
    )


@app.post("/wechat/app/callback")
async def wechat_agent_callback_event(
    request: Request,
    msg_signature: Annotated[str, Query()],
    timestamp: Annotated[str, Query()],
    nonce: Annotated[str, Query()],
) -> PlainTextResponse:
    """自建应用事件/消息推送（推荐路径）。"""
    return await _wechat_agent_app_event(request, msg_signature, timestamp, nonce)


@app.get("/wechat/app")
async def wechat_app_verify(
    msg_signature: Annotated[str, Query()],
    timestamp: Annotated[str, Query()],
    nonce: Annotated[str, Query()],
    echostr: Annotated[str, Query()],
) -> Response:
    """兼容旧路径，与 /wechat/app/callback 相同逻辑。"""
    return await _wechat_agent_app_verify(
        msg_signature,
        timestamp,
        nonce,
        echostr,
        log_path="/wechat/app",
    )


@app.post("/wechat/app")
async def wechat_app_event(
    request: Request,
    msg_signature: Annotated[str, Query()],
    timestamp: Annotated[str, Query()],
    nonce: Annotated[str, Query()],
) -> PlainTextResponse:
    """兼容旧路径。"""
    return await _wechat_agent_app_event(request, msg_signature, timestamp, nonce)
