#!/usr/bin/env bash
# ============================================================================
# 临时 PostgreSQL (Docker PG 17) -> 云端 RDS PostgreSQL (兼容 PG 12~17) 一键全量同步与校验脚本
# 用法（在部署临时库的服务器上执行）：
#   export CLOUD_DATABASE_URL="postgresql://user:pass@cloud-rds-host:5432/dbname"
#   bash scripts/migrate_temp_pg_to_cloud.sh
# ============================================================================
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
SCHEMA_SQL="${SCHEMA_SQL:-$PROJECT_ROOT/sql/001_init_member_points.sql}"
TEMP_ENV_FILE="${TEMP_ENV_FILE:-/data/vonjan/program/member_points_pg/connection.env}"
TEMP_PG_CONTAINER="${TEMP_PG_CONTAINER:-member-points-pg}"
DUMP_DIR="${DUMP_DIR:-/data/vonjan/program/member_points_pg/backups}"

if [[ ! -f "$TEMP_ENV_FILE" ]]; then
  echo "ERROR: 未找到临时库连接配置文件: $TEMP_ENV_FILE" >&2
  exit 1
fi

if [[ ! -f "$SCHEMA_SQL" ]]; then
  echo "ERROR: 未找到建表 SQL 文件: $SCHEMA_SQL" >&2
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
DATA_SQL_FILE="$DUMP_DIR/member_points_data_${STAMP}.sql"

TABLES=(
  sync_cursors
  wecom_rooms
  live_sessions
  activity_templates
  parents
  parent_room_points
  live_watch_records
  raw_messages
  checkin_records
  point_audit_logs
)

echo "[1/5] 测试云端目标数据库连通性..."
psql "$CLOUD_DATABASE_URL" -v ON_ERROR_STOP=1 -c "SELECT current_database(), current_user, version();" >/dev/null

echo "[2/5] 在云端数据库初始化幂等表结构、索引与触发器 ($SCHEMA_SQL)..."
psql "$CLOUD_DATABASE_URL" -v ON_ERROR_STOP=1 -f "$SCHEMA_SQL" >/dev/null

echo "[3/5] 从本机临时 PostgreSQL 导出全量一致性数据快照 -> $DATA_SQL_FILE ..."
TABLE_ARGS=()
for tbl in "${TABLES[@]}"; do
  TABLE_ARGS+=(--table="public.${tbl}")
done

if docker ps --format '{{.Names}}' | grep -qx "$TEMP_PG_CONTAINER"; then
  # 容器内自带 PG 17 pg_dump，规避宿主机低版本 pg_dump 无法导出 PG 17 的限制，并剔除 PG 17 新增 GUC 以兼容云端 PG 12+
  CONTAINER_SRC_URL="${SRC_URL/@127.0.0.1:15432\//@127.0.0.1:5432/}"
  docker exec "$TEMP_PG_CONTAINER" pg_dump "$CONTAINER_SRC_URL" \
    --data-only \
    --no-owner \
    --no-privileges \
    "${TABLE_ARGS[@]}" \
    | grep -v '^SET transaction_timeout' \
    | grep -v '^SET idle_in_transaction_session_timeout' \
    > "$DATA_SQL_FILE"
else
  pg_dump "$SRC_URL" \
    --data-only \
    --no-owner \
    --no-privileges \
    "${TABLE_ARGS[@]}" \
    | grep -v '^SET transaction_timeout' \
    > "$DATA_SQL_FILE"
fi
chmod 600 "$DATA_SQL_FILE"

echo "[4/5] 单事务原子导入全量数据至云端 PostgreSQL 并对齐自增序列..."
{
  echo "TRUNCATE TABLE public.point_audit_logs, public.checkin_records, public.raw_messages, public.live_watch_records, public.parent_room_points, public.parents, public.activity_templates, public.live_sessions, public.wecom_rooms, public.sync_cursors RESTART IDENTITY CASCADE;"
  cat "$DATA_SQL_FILE"
  echo "SET search_path TO public;"
  for seq_tbl in live_sessions activity_templates live_watch_records checkin_records point_audit_logs; do
    echo "SELECT pg_catalog.setval(pg_catalog.pg_get_serial_sequence('public.${seq_tbl}', 'id'), COALESCE((SELECT MAX(id) FROM public.${seq_tbl}), 1), (SELECT MAX(id) IS NOT NULL FROM public.${seq_tbl}));"
  done
} | psql "$CLOUD_DATABASE_URL" --single-transaction -v ON_ERROR_STOP=1 >/dev/null

echo "[5/5] 逐表校验临时库与云端库行数及核心积分汇总一致性..."
MISMATCH=0
for tbl in "${TABLES[@]}"; do
  SRC_CNT="$(psql "$SRC_URL" -t -A -c "SELECT COUNT(*) FROM ${tbl};")"
  DST_CNT="$(psql "$CLOUD_DATABASE_URL" -t -A -c "SELECT COUNT(*) FROM ${tbl};")"
  printf "  %-22s 临时库=%-8s 云端库=%-8s\n" "$tbl" "$SRC_CNT" "$DST_CNT"
  if [[ "$SRC_CNT" != "$DST_CNT" ]]; then
    MISMATCH=1
  fi
done

SRC_SUM="$(psql "$SRC_URL" -t -A -c "SELECT COALESCE(SUM(total_points),0) FROM parents;")"
DST_SUM="$(psql "$CLOUD_DATABASE_URL" -t -A -c "SELECT COALESCE(SUM(total_points),0) FROM parents;")"
SRC_SEQ="$(psql "$SRC_URL" -t -A -c "SELECT seq_value FROM sync_cursors WHERE cursor_name='wecom_member_points_seq';")"
DST_SEQ="$(psql "$CLOUD_DATABASE_URL" -t -A -c "SELECT seq_value FROM sync_cursors WHERE cursor_name='wecom_member_points_seq';")"
printf "  %-22s 临时库=%-8s 云端库=%-8s\n" "sum(total_points)" "$SRC_SUM" "$DST_SUM"
printf "  %-22s 临时库=%-8s 云端库=%-8s\n" "wecom_seq_cursor" "$SRC_SEQ" "$DST_SEQ"

if [[ "$SRC_SUM" != "$DST_SUM" || "$SRC_SEQ" != "$DST_SEQ" ]]; then
  MISMATCH=1
fi

if [[ "$MISMATCH" -ne 0 ]]; then
  echo "ERROR: 存在数据不一致（请检查迁移期间是否未暂停定时写入任务）！" >&2
  exit 2
fi

echo "SUCCESS: 全量 10 张表数据、游标与自增序列已 100% 一致同步至云端 PostgreSQL！"
