#!/usr/bin/env bash
# 按多个「昨日 09:00～次日 09:00（上海）」闭区间依次执行 sync-videos-feishu，用于验证链路。
#
# 重要：存档按 seq 从前向后扫。要从过去某天窗口抓视频，每条命令都必须能从足够早的 seq 扫到那一天，
#       因此默认每条任务都用 --sync-start-seq 0；否则会沿用状态文件里的 last_seq，历史窗口常为 0 条。
#       这会重复扫存档，较慢；可调 WECOM_BACKFILL_MAX_BATCHES（默认 50000）防止单次无限扫。
#
# 默认三条（与客户口述一致）：2026-05-12..05-13、05-13..05-14、05-14..05-15（均为当日上海 09:00）。
#
# 用法：
#   chmod +x scripts/run_video_sync_backfill_windows.sh
#   sudo systemctl stop wecom-video-sync-feishu.timer   # 避免与定时重叠（可选）
#   ./scripts/run_video_sync_backfill_windows.sh
#   # 或：WECOM_BACKFILL_MAX_BATCHES=80000 ./scripts/run_video_sync_backfill_windows.sh
#
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

export TZ="${WECOM_VIDEO_SYNC_SCHED_TZ:-Asia/Shanghai}"

if [[ -f .env ]]; then
  set -a
  # shellcheck disable=SC1091
  source ./.env
  set +a
fi

PY="${PYTHON:-python3}"
if [[ -x "${ROOT}/.venv/bin/python" ]]; then
  PY="${ROOT}/.venv/bin/python"
elif [[ -x "${ROOT}/venv/bin/python" ]]; then
  PY="${ROOT}/venv/bin/python"
fi
export PYTHONUNBUFFERED=1

MAX_BATCHES="${WECOM_BACKFILL_MAX_BATCHES:-50000}"
# 逗号分隔：window_start|window_end（ISO，无时区按上海）
RAW_WINDOWS="${WECOM_BACKFILL_WINDOWS:-}"
if [[ -z "${RAW_WINDOWS}" ]]; then
  WINDOWS=(
    "2026-05-12T09:00:00|2026-05-13T09:00:00"
    "2026-05-13T09:00:00|2026-05-14T09:00:00"
    "2026-05-14T09:00:00|2026-05-15T09:00:00"
  )
else
  IFS=',' read -ra WINDOWS <<< "${RAW_WINDOWS}"
fi

echo "{\"video_sync_backfill\": {\"tz\": \"${TZ}\", \"max_batches\": ${MAX_BATCHES}, \"window_count\": ${#WINDOWS[@]}}}"

idx=0
for pair in "${WINDOWS[@]}"; do
  idx=$((idx + 1))
  WS="${pair%%|*}"
  WE="${pair##*|}"
  if [[ -z "${WS}" || -z "${WE}" || "${WS}" == "${pair}" ]]; then
    echo "跳过格式错误窗口（应为 start|end）: ${pair}" >&2
    continue
  fi
  echo "{\"video_sync_backfill_step\": {\"i\": ${idx}, \"window_start\": \"${WS}\", \"window_end\": \"${WE}\"}}"
  "${PY}" "${ROOT}/main.py" sync-videos-feishu \
    --sync-start-seq 0 \
    --no-save-state \
    --max-batches "${MAX_BATCHES}" \
    --window-start "${WS}" \
    --window-end "${WE}"
done

echo '{"video_sync_backfill": {"ok": true, "message": "全部窗口已跑完（未写状态文件）"}}'
