#!/usr/bin/env bash
# 将 wecom-video-sync-feishu（07:00）与 wecom-video-sync-feishu-am（09:05）安装到 /etc/systemd/system（需 root）
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
UNIT_DIR="${ROOT}/deploy/systemd"
DAILY=wecom-video-sync-feishu
AM=wecom-video-sync-feishu-am

if [[ "${1:-}" == "--print-only" ]]; then
  echo "===== ${DAILY}.service ====="
  sed "s|@INSTALL_ROOT@|${ROOT}|g" "${UNIT_DIR}/${DAILY}.service.in"
  echo
  echo "===== ${AM}.service ====="
  sed "s|@INSTALL_ROOT@|${ROOT}|g" "${UNIT_DIR}/${AM}.service.in"
  exit 0
fi

if [[ "$(id -u)" -ne 0 ]]; then
  echo "请使用 root 执行，例如: sudo $0" >&2
  exit 1
fi

install -d -m 0755 "${ROOT}/logs"
touch "${ROOT}/logs/wecom_video_sync.log"
chmod 0644 "${ROOT}/logs/wecom_video_sync.log"
chmod 0755 "${ROOT}/scripts/wecom_video_sync_daily.sh"
chmod 0755 "${ROOT}/scripts/wecom_video_sync_morning.sh"

install_unit() {
  local name="$1"
  install -m 0644 "${UNIT_DIR}/${name}.timer" "/etc/systemd/system/${name}.timer"
  sed "s|@INSTALL_ROOT@|${ROOT}|g" "${UNIT_DIR}/${name}.service.in" >"/etc/systemd/system/${name}.service"
  chmod 0644 "/etc/systemd/system/${name}.service"
}

install_unit "${DAILY}"
install_unit "${AM}"

systemctl daemon-reload
systemctl enable --now "${DAILY}.timer"
systemctl enable --now "${AM}.timer"

echo "已安装 /etc/systemd/system/${DAILY}.{service,timer}"
echo "已安装 /etc/systemd/system/${AM}.{service,timer}"
echo "定时器已 enable --now；下一次触发见:"
systemctl list-timers "${DAILY}.timer" "${AM}.timer" --no-pager || true
echo "日志: journalctl -u ${DAILY}.service -n 120 --no-pager"
echo "     journalctl -u ${AM}.service -n 120 --no-pager"
echo "     ${ROOT}/logs/wecom_video_sync.log"
echo "自检:"
echo "  ./scripts/verify_video_sync_sched.sh"
echo "试跑上午任务:"
echo "  systemctl start ${AM}.service && journalctl -u ${AM}.service -n 80 --no-pager"
