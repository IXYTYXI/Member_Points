#!/usr/bin/env bash
# =============================================================================
# 在指定时刻（Asia/Shanghai）触发一次视频同步，用于验证定时/systemd 是否正常。
#
# 用法：
#   ./scripts/one_shot_run_at.sh 1018              # 到点直接跑日脚本（等同手动日同步）
#   ./scripts/one_shot_run_at.sh 1018 --systemd   # 到点 systemctl start（与生产 timer 一致）
#
# 日志：logs/one_shot_run_at.log（脚本内 tee）；业务日志仍在 logs/wecom_video_sync.log
#
# 注意：须在项目根目录执行，或使用绝对路径；nohup 后建议 sleep 1 再 tail，避免文件尚未创建
# =============================================================================
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"
export TZ="${WECOM_VIDEO_SYNC_SCHED_TZ:-Asia/Shanghai}"

LOG="${ROOT}/logs/one_shot_run_at.log"
mkdir -p "${ROOT}/logs"
# 立即创建日志文件，避免 nohup 重定向与 tail -f 的竞态
: >>"$LOG"

log() {
  echo "$(date -Iseconds) $*" | tee -a "$LOG"
}

usage() {
  echo "usage: $0 HHMM|HH:MM [--systemd]" >&2
  exit 1
}

[[ $# -ge 1 ]] || usage
RAW="$1"
USE_SYSTEMD=0
[[ "${2:-}" == "--systemd" ]] && USE_SYSTEMD=1

# 支持 1018 或 10:18
if [[ "$RAW" =~ ^([0-9]{1,2}):([0-9]{2})$ ]]; then
  H="${BASH_REMATCH[1]}"
  M="${BASH_REMATCH[2]}"
elif [[ "$RAW" =~ ^([0-9]{2})([0-9]{2})$ ]]; then
  H="${BASH_REMATCH[1]}"
  M="${BASH_REMATCH[2]}"
else
  usage
fi

H_PADDED="$(printf '%02d' "$((10#$H))")"
M_PADDED="$(printf '%02d' "$((10#$M))")"
TARGET_ISO="$(date +%Y-%m-%d)T${H_PADDED}:${M_PADDED}:00"
TARGET_EPOCH="$(date -d "$TARGET_ISO" +%s)"
NOW_EPOCH="$(date +%s)"
DELAY=$((TARGET_EPOCH - NOW_EPOCH))

log "one_shot_run_at started args=$* target=${TARGET_ISO}"

if [[ "$DELAY" -gt 0 ]]; then
  log "sleep ${DELAY}s until ${TARGET_ISO}"
  sleep "$DELAY"
else
  log "target ${TARGET_ISO} passed, run now"
fi

if [[ "$USE_SYSTEMD" -eq 1 ]]; then
  log "systemctl start wecom-video-sync-feishu.service"
  systemctl start wecom-video-sync-feishu.service
  journalctl -u wecom-video-sync-feishu.service -n 40 --no-pager | tee -a "$LOG"
else
  log "exec wecom_video_sync_daily.sh"
  exec "${ROOT}/scripts/wecom_video_sync_daily.sh"
fi
