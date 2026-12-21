#!/usr/bin/env bash
# 安装并启用周老师铁粉积分系统每 10 分钟自动同步 systemd 定时器
set -euo pipefail

INSTALL_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
mkdir -p "$INSTALL_ROOT/logs"

sed "s|@INSTALL_ROOT@|${INSTALL_ROOT}|g" \
  "$INSTALL_ROOT/deploy/systemd/member-points-sync.service.in" \
  > /etc/systemd/system/member-points-sync.service

cp "$INSTALL_ROOT/deploy/systemd/member-points-sync.timer" \
  /etc/systemd/system/member-points-sync.timer

systemctl daemon-reload
systemctl enable --now member-points-sync.timer
systemctl list-timers member-points-sync.timer --no-pager
