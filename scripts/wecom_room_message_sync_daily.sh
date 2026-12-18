#!/usr/bin/env bash
# 每天 18:00（Asia/Shanghai）把周老师所在群的新消息写入飞书多维表格。
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

export TZ="${WECOM_ROOM_MESSAGE_SYNC_TZ:-Asia/Shanghai}"

if [[ -f .env ]]; then
  set -a
  # shellcheck disable=SC1091
  source ./.env
  set +a
fi

mkdir -p "${ROOT}/logs"
exec > >(tee -a "${ROOT}/logs/wecom_room_message_sync.log") 2>&1

PY="${ROOT}/.venv/bin/python"
export PYTHONUNBUFFERED=1

echo "{\"wecom_room_message_sync_daily\": {\"tz\": \"${TZ}\", \"at\": \"$(date +%Y-%m-%dT%H:%M:%S%z)\"}}"
exec "${PY}" "${ROOT}/scripts/sync_zhou_room_messages.py" --max-batches 80
