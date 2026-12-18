#!/usr/bin/env bash
# 安装定时任务后自检：.venv、import、日脚本路径、timer 状态
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"
FAIL=0

check() {
  if "$@"; then
    echo "[ok] $*"
  else
    echo "[FAIL] $*" >&2
    FAIL=1
  fi
}

check test -x "${ROOT}/.venv/bin/python"
check "${ROOT}/.venv/bin/python" -c "from dotenv import load_dotenv; from wecom_msgaudit.config import WecomMsgauditConfig"
check test -x "${ROOT}/scripts/wecom_video_sync_daily.sh"
check test -x "${ROOT}/scripts/wecom_video_sync_morning.sh"
check test -f "${ROOT}/.env"

if systemctl is-enabled wecom-video-sync-feishu.timer &>/dev/null; then
  echo "[ok] daily timer enabled (07:00)"
else
  echo "[FAIL] daily timer not enabled" >&2
  FAIL=1
fi

if systemctl is-enabled wecom-video-sync-feishu-am.timer &>/dev/null; then
  echo "[ok] morning timer enabled (09:05)"
else
  echo "[FAIL] morning timer not enabled" >&2
  FAIL=1
fi

systemctl list-timers wecom-video-sync-feishu.timer wecom-video-sync-feishu-am.timer --no-pager 2>/dev/null | head -10 || true

if grep -q 'wecom_video_sync_daily.sh' /etc/systemd/system/wecom-video-sync-feishu.service 2>/dev/null; then
  echo "[ok] systemd ExecStart points to wecom_video_sync_daily.sh"
else
  echo "[warn] /etc/systemd/system/wecom-video-sync-feishu.service 未指向日脚本，请 sudo ./scripts/install-wecom-video-sync-systemd.sh" >&2
  FAIL=1
fi

if grep -q 'wecom_video_sync_morning.sh' /etc/systemd/system/wecom-video-sync-feishu-am.service 2>/dev/null; then
  echo "[ok] systemd ExecStart points to wecom_video_sync_morning.sh"
else
  echo "[warn] /etc/systemd/system/wecom-video-sync-feishu-am.service 未指向上午脚本，请 sudo ./scripts/install-wecom-video-sync-systemd.sh" >&2
  FAIL=1
fi

exit "${FAIL}"
