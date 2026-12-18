"""
网络瞬时错误的**指数退避重试**工具。

定时任务（``sync-videos-feishu``）每天跑一次，任何一次网络抖动都不应让整轮失败：

- 会话存档 C SDK：``GetChatData`` / ``GetMediaData`` 撞上网络错误会返回 **10001**
  （见日志 ``FinanceSDKGetChatDataError: [10001]``），过去会直接抛出、整轮中断。
- 飞书 Open API：网关偶发 **5xx / 429**（如 ``medias/upload_part`` 的 502 Bad Gateway），
  过去单条被捕获后记录会缺附件、seq 仍推进，等于悄悄丢视频。

本模块只对**瞬时网络类**错误重试，**不重试**鉴权/参数类业务错误（飞书 ``code!=0`` 抛的
``RuntimeError``、企微 ``errcode!=0``、SDK 参数错误 10000、IP 白名单 10009 等），避免无意义空转。

可重试操作必须是**幂等**的：同 ``seq`` / ``sdkfileid`` 拉取、按 msgid 查询等天然幂等；
``create_record`` 重试可能在「网关已落库但响应丢失」时产生重复行，但下游按 msgid 去重可消解，
且重复一行远好过丢一条视频，故一并重试。

环境变量（均可选）：

- ``WECOM_NET_RETRY_ATTEMPTS``：总尝试次数（含首次），默认 4
- ``WECOM_NET_RETRY_BASE_DELAY``：首次退避秒数，默认 1.0（之后指数翻倍）
- ``WECOM_NET_RETRY_MAX_DELAY``：单次退避上限秒数，默认 30.0
- ``WECOM_SDK_RETRY_CODES``：判定为「网络错误、可重试」的 C SDK 错误码，逗号分隔，默认 ``10001``
"""

from __future__ import annotations

import json
import os
import sys
import time
from typing import Callable, TypeVar

import requests

from wecom_msgaudit.exceptions import FinanceSDKError

T = TypeVar("T")

# 飞书/企微网关偶发、可重试的 HTTP 状态码（raise_for_status 抛 HTTPError 时据此判定）
_RETRYABLE_HTTP_STATUS = frozenset({429, 500, 502, 503, 504})


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def _sdk_retry_codes() -> frozenset[int]:
    """可重试的 C SDK 错误码集合；默认仅 10001（网络错误）。"""
    raw = os.environ.get("WECOM_SDK_RETRY_CODES", "").strip()
    if not raw:
        return frozenset({10001})
    out: set[int] = set()
    for p in raw.replace(" ", "").split(","):
        if not p:
            continue
        try:
            out.add(int(p))
        except ValueError:
            continue
    return frozenset(out) or frozenset({10001})


def is_retryable_exception(e: BaseException) -> bool:
    """是否为「瞬时网络错误、值得重试」的异常。"""
    # 会话存档 C SDK：仅网络类 code 才重试（参数错误 10000、IP 白名单 10009 等不重试）
    if isinstance(e, FinanceSDKError):
        return getattr(e, "code", None) in _sdk_retry_codes()
    # requests：HTTP 5xx / 429（飞书 raise_for_status 抛出）
    if isinstance(e, requests.exceptions.HTTPError):
        resp = getattr(e, "response", None)
        return resp is not None and resp.status_code in _RETRYABLE_HTTP_STATUS
    # requests：连接失败 / 超时 / 分块编码中断等网络层错误
    if isinstance(
        e,
        (
            requests.exceptions.ConnectionError,
            requests.exceptions.Timeout,
            requests.exceptions.ChunkedEncodingError,
        ),
    ):
        return True
    return False


def retry_call(
    fn: Callable[[], T],
    *,
    label: str,
    attempts: int | None = None,
    base_delay: float | None = None,
    max_delay: float | None = None,
    retryable: Callable[[BaseException], bool] = is_retryable_exception,
) -> T:
    """
    执行 ``fn()``；命中可重试网络错误时按指数退避重试，最终仍失败则原样抛出最后一次异常。

    ``fn`` 必须幂等（见模块说明）。``label`` 仅用于 stderr 重试日志，便于定位是哪个调用在重试。
    """
    n = max(1, attempts if attempts is not None else _env_int("WECOM_NET_RETRY_ATTEMPTS", 4))
    base = base_delay if base_delay is not None else _env_float("WECOM_NET_RETRY_BASE_DELAY", 1.0)
    cap = max_delay if max_delay is not None else _env_float("WECOM_NET_RETRY_MAX_DELAY", 30.0)

    for i in range(1, n + 1):
        try:
            return fn()
        except Exception as e:  # noqa: BLE001 — 由 retryable 精确判定是否重试，其余原样抛出
            if i >= n or not retryable(e):
                raise
            delay = min(cap, base * (2 ** (i - 1)))
            print(
                json.dumps(
                    {
                        "warn": "net_retry",
                        "label": label,
                        "attempt": i,
                        "max_attempts": n,
                        "sleep_sec": round(delay, 2),
                        "error": str(e),
                    },
                    ensure_ascii=False,
                ),
                file=sys.stderr,
            )
            time.sleep(delay)
    # 循环要么 return 要么 raise，不会到达此处
    raise RuntimeError(f"retry_call 异常退出: {label}")
