#!/usr/bin/env bash
# 在「本机终端」执行（当前 Cursor 环境无法完成 git init，需你本地跑一次）
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

if [[ ! -f main.py ]]; then
  echo "请在项目根目录旁执行，或检查路径: $ROOT" >&2
  exit 1
fi

git init -b main
git add -A
git commit -m "Initial commit: WeCom msgaudit HTTP client skeleton" || true
if ! git remote get-url origin &>/dev/null; then
  git remote add origin https://github.com/IXYTYXI/Member_Points.git
fi
git push -u origin main

echo "完成。若远端已有提交且冲突，可先: git pull origin main --rebase 再 push"
