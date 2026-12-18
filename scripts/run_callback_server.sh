#!/usr/bin/env bash
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"
export GET_QIWEI_ROOT="$ROOT"

# 优先：当前 shell 已 export 的 WECOM_CALLBACK_BIND_*；否则读项目根 .env；默认 127.0.0.1:50175
if [[ -x "$ROOT/.venv/bin/python" ]]; then
  PY="$ROOT/.venv/bin/python"
else
  PY=python3
fi

if "$PY" -c "import dotenv" 2>/dev/null; then
  IFS=$'\t' read -r HOST PORT < <(
    "$PY" -c "
from pathlib import Path
import os
from dotenv import load_dotenv
root = Path(os.environ['GET_QIWEI_ROOT'])
load_dotenv(root / '.env', override=False)
h = (os.environ.get('WECOM_CALLBACK_BIND_HOST') or '127.0.0.1').strip() or '127.0.0.1'
p = (os.environ.get('WECOM_CALLBACK_BIND_PORT') or '50175').strip() or '50175'
print(h + chr(9) + p)
"
  )
else
  HOST="${WECOM_CALLBACK_BIND_HOST:-127.0.0.1}"
  PORT="${WECOM_CALLBACK_BIND_PORT:-50175}"
fi

# 凭证由 wecom_callback.app 启动时从项目根 .env 加载
exec "$PY" -m uvicorn wecom_callback.app:app --host "$HOST" --port "$PORT"
