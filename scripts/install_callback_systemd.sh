#!/usr/bin/env bash
# 将回调服务注册为 systemd 单元（需 root 写 /etc/systemd/system）。
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
TEMPLATE="$ROOT/deploy/systemd/wecom-callback.service.in"
UNIT_NAME="wecom-callback.service"
UNIT_PATH="/etc/systemd/system/$UNIT_NAME"
DRY_RUN=0

if [[ "${1:-}" == "--dry-run" ]]; then
  DRY_RUN=1
fi

render_unit() {
  sed "s#@INSTALL_ROOT@#${ROOT}#g" "$TEMPLATE"
}

if [[ "$DRY_RUN" -eq 1 ]]; then
  echo "---- $UNIT_NAME (dry-run，未写 systemd、未校验 .env) ----"
  render_unit
  exit 0
fi

if [[ ! -x "$ROOT/.venv/bin/python" ]]; then
  echo "未找到 $ROOT/.venv/bin/python，请先: python3 -m venv .venv && .venv/bin/pip install -r requirements.txt" >&2
  exit 1
fi

if [[ ! -f "$ROOT/.env" ]]; then
  echo "未找到 $ROOT/.env，请先 cp .env.example .env 并填写回调相关变量。" >&2
  exit 1
fi

if ! "$ROOT/.venv/bin/python" "$ROOT/scripts/check_callback_env.py"; then
  exit 1
fi

if [[ "$(id -u)" -ne 0 ]]; then
  echo "请使用 root 执行: sudo $0" >&2
  exit 1
fi

render_unit >"$UNIT_PATH"
chmod 644 "$UNIT_PATH"
systemctl daemon-reload
systemctl enable "$UNIT_NAME"
systemctl restart "$UNIT_NAME"
systemctl --no-pager -l status "$UNIT_NAME" || true
echo "已写入 $UNIT_PATH 并已 enable + restart。查看日志: journalctl -u $UNIT_NAME -f"
