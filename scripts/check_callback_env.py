#!/usr/bin/env python3
"""检查回调服务所需 .env 项是否已填写（不打印密钥内容）。"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[1]
load_dotenv(ROOT / ".env")

REQUIRED = (
    "WECOM_CORP_ID",
    "WECOM_CALLBACK_TOKEN",
    "WECOM_CALLBACK_ENCODING_AES_KEY",
)

APP_OPTIONAL = (
    "WECOM_APP_CALLBACK_TOKEN",
    "WECOM_APP_CALLBACK_ENCODING_AES_KEY",
)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--app",
        action="store_true",
        help="额外检查自建应用 /wechat/app 所需的 WECOM_APP_CALLBACK_*",
    )
    args = parser.parse_args()

    missing = [k for k in REQUIRED if not os.environ.get(k, "").strip()]
    if missing:
        print("缺少或未填写:", ", ".join(missing), file=sys.stderr)
        print(f"请编辑 {ROOT / '.env'}（参考 .env.example）", file=sys.stderr)
        return 1
    aes = os.environ.get("WECOM_CALLBACK_ENCODING_AES_KEY", "").strip()
    if len(aes) != 43:
        print(
            "WECOM_CALLBACK_ENCODING_AES_KEY 长度应为 43（企业微信后台生成的 EncodingAESKey）。",
            file=sys.stderr,
        )
        return 1
    print("会话存档回调检查通过:", ", ".join(REQUIRED))

    if args.app:
        app_missing = [k for k in APP_OPTIONAL if not os.environ.get(k, "").strip()]
        if app_missing:
            print("自建应用回调未就绪（缺少）:", ", ".join(app_missing), file=sys.stderr)
            return 1
        aes_app = os.environ.get("WECOM_APP_CALLBACK_ENCODING_AES_KEY", "").strip()
        if len(aes_app) != 43:
            print(
                "WECOM_APP_CALLBACK_ENCODING_AES_KEY 长度应为 43。",
                file=sys.stderr,
            )
            return 1
        print("自建应用回调检查通过:", ", ".join(APP_OPTIONAL))

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
