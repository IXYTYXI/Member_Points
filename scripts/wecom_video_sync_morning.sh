#!/usr/bin/env bash
# =============================================================================
# 上午定时同步入口（供 systemd oneshot 调用，也可手动执行）
#
# 调用链：
#   wecom-video-sync-feishu-am.timer (上海 09:05)
#     → wecom-video-sync-feishu-am.service
#     → 本脚本
#     → .venv/bin/python main.py sync-videos-feishu --window-start/--window-end
#     → wecom_msgaudit/video_feishu_sync.run_video_feishu_sync
#
# 时间窗：今天 START_HOUR:00 ～ 今天 END_HOUR:00（Asia/Shanghai，闭区间）
#   默认 START_HOUR=7、END_HOUR=9，与 service Environment 一致
#   目标：09:05 启动，尽量在 10:00 前写完飞书
#
# 日志：stdout/stderr 经 tee 追加到 logs/wecom_video_sync.log；同时可在 journalctl 查看
#
# 注意：本脚本须有可执行权限（chmod +x），否则 systemd ExecStart 会报 203/EXEC
# =============================================================================
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

export TZ="${WECOM_VIDEO_SYNC_SCHED_TZ:-Asia/Shanghai}"

# 加载 .env（企微/飞书密钥、过滤开关、状态文件路径等）
if [[ -f .env ]]; then
  set -a
  # shellcheck disable=SC1091
  source ./.env
  set +a
fi

mkdir -p "${ROOT}/logs"
exec > >(tee -a "${ROOT}/logs/wecom_video_sync.log") 2>&1

START_HOUR="${WECOM_VIDEO_SYNC_MORNING_START_HOUR:-7}"
END_HOUR="${WECOM_VIDEO_SYNC_MORNING_END_HOUR:-9}"
START_PADDED="$(printf '%02d' "${START_HOUR}")"
END_PADDED="$(printf '%02d' "${END_HOUR}")"
START_ISO="$(date +%Y-%m-%dT${START_PADDED}:00:00)"
END_ISO="$(date +%Y-%m-%dT${END_PADDED}:00:00)"

# 生产必须使用项目 .venv，避免 systemd 环境下系统 python 缺 dotenv 等依赖
PY="${PYTHON:-python3}"
if [[ -x "${ROOT}/.venv/bin/python" ]]; then
  PY="${ROOT}/.venv/bin/python"
elif [[ -x "${ROOT}/venv/bin/python" ]]; then
  PY="${ROOT}/venv/bin/python"
fi
export PYTHONUNBUFFERED=1

echo "{\"wecom_video_sync_morning\": {\"tz\": \"${TZ}\", \"start_hour\": ${START_HOUR}, \"end_hour\": ${END_HOUR}, \"window_start\": \"${START_ISO}\", \"window_end\": \"${END_ISO}\"}}"

exec "${PY}" "${ROOT}/main.py" sync-videos-feishu \
  --window-start "${START_ISO}" \
  --window-end "${END_ISO}"
