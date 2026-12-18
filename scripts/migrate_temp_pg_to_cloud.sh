#!/usr/bin/env bash
# ============================================================================
# 临时 PostgreSQL -> 云端 RDS PostgreSQL 一键全量同步与校验脚本
# 用法（在部署临时库的服务器上执行）：
#   export CLOUD_DATABASE_URL="postgresql://user:pass@cloud-rds-host:5432/member_points?sslmode=require"
#   bash scripts/migrate_temp_pg_to_cloud.sh
# ============================================================================
set -euo pipefail

TEMP_ENV_FILE="${TEMP_ENV_FILE:-/data/vonjan/program/member_points_pg/connection.env}"
DUMP_DIR="${DUMP_DIR:-/data/vonjan/program/member_points_pg/backups}"

if [[ ! -f "$TEMP_ENV_FILE" ]]; then
  echo "ERROR: 未找到临时库连接配置文件: $TEMP_ENV_FILE" >&2
  exit 1
fi

if [[ -z "${CLOUD_DATABASE_URL:-}" ]]; then
  echo "ERROR: 请先设置环境变量 CLOUD_DATABASE_URL (目标云端 PG 连接串)" >&2
  exit 1
fi

# shellcheck disable=SC1090
source "$TEMP_ENV_FILE"
SRC_URL="$DATABASE_URL"

mkdir -p "$DUMP_DIR"
chmod 700 "$DUMP_DIR"
STAMP="$(date +%Y%m%d_%H%M%S)"
DUMP_FILE="$DUMP_DIR/member_points_${STAMP}.dump"

echo "[1/4] 测试云端目标数据库连通性..."
psql "$CLOUD_DATABASE_URL" -c "SELECT version();" >/dev/null

echo "[2/4] 从本机临时 PostgreSQL 导出一致性快照 -> $DUMP_FILE ..."
pg_dump "$SRC_URL" \
  --format=custom \
  --no-owner \
  --no-privileges \
  --file="$DUMP_FILE"

echo "[3/4] 恢复表结构与全量数据到云端 PostgreSQL..."
pg_restore \
  --dbname="$CLOUD_DATABASE_URL" \
  --clean \
  --if-exists \
  --no-owner \
  --no-privileges \
  "$DUMP_FILE"

echo "[4/4] 校验临时库与云端库核心表行数一致性..."
TABLES=(sync_cursors wecom_rooms live_sessions activity_templates parents live_watch_records raw_messages checkin_records point_audit_logs)
MISMATCH=0
for tbl in "${TABLES[@]}"; do
  SRC_CNT="$(psql "$SRC_URL" -t -A -c "SELECT COUNT(*) FROM ${tbl};")"
  DST_CNT="$(psql "$CLOUD_DATABASE_URL" -t -A -c "SELECT COUNT(*) FROM ${tbl};")"
  printf "  %-22s 临时库=%-8s 云端库=%-8s\n" "$tbl" "$SRC_CNT" "$DST_CNT"
  if [[ "$SRC_CNT" != "$DST_CNT" ]]; then
    MISMATCH=1
  fi
done

if [[ "$MISMATCH" -ne 0 ]]; then
  echo "WARNING: 存在行数不一致（请确认迁移期间是否未暂停定时写入任务）！" >&2
  exit 2
fi

echo "SUCCESS: 全量数据已完整同步至云端 PostgreSQL！现在只需将项目 .env 中的 DATABASE_URL 切换为云端地址并重启同步任务即可。"
