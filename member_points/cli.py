"""
周老师铁粉积分系统 CLI 编排入口。

用法示例：
  # 1) 初始化 PostgreSQL 表结构、默认模板及本项目专属群清单
  python -m member_points init-db --import-rooms-tsv config/member_points_rooms.tsv

  # 2) 在飞书多维表格中自动创建 3 张核心业务表及双向关联字段
  python -m member_points setup-feishu --base-token <FEISHU_BASE_TOKEN>

  # 3) 执行完整增量闭环（拉飞书模板 -> 拉企微消息入库计分 -> 捕获飞书人工改判 -> 推送飞书汇总与明细）
  python -m member_points run-sync
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from member_points.bootstrap import (
    import_rooms_from_tsv,
    seed_default_templates_if_empty,
    sync_rooms_from_tsv,
)
from member_points.config import MemberPointsConfig
from member_points.engine import PointsEngine
from member_points.feishu_sync import FeishuPointsSyncService
from member_points.ingestor import (
    ArchiveIngestor,
    LocalMediaArchiver,
    WecomGroupDirectory,
)
from member_points.repository import PostgresPointsRepository
from wecom_msgaudit.access_token import AccessTokenProvider
from wecom_msgaudit.config import FeishuConfig, WecomMsgauditConfig
from wecom_msgaudit.feishu_bitable_client import FeishuBitableClient
from wecom_msgaudit.feishu_token import FeishuTenantTokenProvider
from wecom_msgaudit.finance_sdk import WeWorkFinanceSDK
from wecom_msgaudit.http_client import MsgauditHttpClient


def _project_root() -> Path:
    return Path(__file__).resolve().parent.parent


def cmd_init_db(args: argparse.Namespace) -> int:
    cfg = MemberPointsConfig.from_env(require_db=True)
    repo = PostgresPointsRepository(cfg.database_url)
    try:
        sql_path = Path(args.sql_file) if args.sql_file else (_project_root() / "sql" / "001_init_member_points.sql")
        repo.apply_schema_file(sql_path)
        seeded = seed_default_templates_if_empty(repo)
        rooms_imported = 0
        rooms_path = Path(args.import_rooms_tsv) if args.import_rooms_tsv else cfg.rooms_file
        if rooms_path and rooms_path.is_file():
            rooms_imported = import_rooms_from_tsv(repo, rooms_path)
        print(
            json.dumps(
                {
                    "ok": True,
                    "schema_applied": str(sql_path),
                    "templates_seeded": seeded,
                    "rooms_imported": rooms_imported,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0
    finally:
        repo.close()


def cmd_setup_feishu(args: argparse.Namespace) -> int:
    mp_cfg = MemberPointsConfig.from_env(require_db=False)
    base_token = (args.base_token or mp_cfg.feishu_base_token or "").strip()
    if not base_token:
        raise ValueError("请通过 --base-token 或环境变量 FEISHU_POINTS_BASE_TOKEN 指定目标飞书多维表格 Token")

    feishu_cfg = FeishuConfig.from_env()
    bitable = FeishuBitableClient(FeishuTenantTokenProvider(feishu_cfg.app_id, feishu_cfg.app_secret))
    # 建表动作无需操作本地 PG，使用占位 repository 即可
    from member_points.repository import InMemoryPointsRepository

    mem_repo = InMemoryPointsRepository()
    sync_svc = FeishuPointsSyncService(
        bitable=bitable,
        repo=mem_repo,
        engine=PointsEngine(mem_repo),
        base_token=base_token,
        template_table_id=mp_cfg.feishu_template_table_id,
        summary_table_id=mp_cfg.feishu_summary_table_id,
        detail_table_id=mp_cfg.feishu_detail_table_id,
        room_summary_table_id=mp_cfg.feishu_room_summary_table_id,
    )
    tids = sync_svc.setup_tables_and_fields()
    seeded_feishu = sync_svc.seed_templates_to_feishu_if_empty()
    print(
        json.dumps(
            {
                "ok": True,
                "base_token": base_token,
                "templates_seeded_to_feishu": seeded_feishu,
                **tids,
                "env_snippet": (
                    f"FEISHU_POINTS_BASE_TOKEN={base_token}\n"
                    f"FEISHU_POINTS_TEMPLATE_TABLE_ID={tids['template_table_id']}\n"
                    f"FEISHU_POINTS_SUMMARY_TABLE_ID={tids['summary_table_id']}\n"
                    f"FEISHU_POINTS_DETAIL_TABLE_ID={tids['detail_table_id']}\n"
                    f"FEISHU_POINTS_ROOM_SUMMARY_TABLE_ID={tids['room_summary_table_id']}"
                ),
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


def cmd_run_sync(args: argparse.Namespace) -> int:
    from datetime import datetime
    from zoneinfo import ZoneInfo

    today_sh = datetime.now(ZoneInfo("Asia/Shanghai")).date()
    mp_cfg = MemberPointsConfig.from_env(require_db=True)
    repo = PostgresPointsRepository(mp_cfg.database_url)
    try:
        seed_default_templates_if_empty(repo)
        engine = PointsEngine(repo)
        summary: dict[str, Any] = {
            "ok": True,
            "dry_run": bool(args.dry_run),
            "reference_date": today_sh.isoformat(),
        }
        if not args.dry_run and mp_cfg.rooms_file and mp_cfg.rooms_file.is_file():
            summary["rooms_file_sync"] = sync_rooms_from_tsv(repo, mp_cfg.rooms_file)

        feishu_svc: FeishuPointsSyncService | None = None
        if not args.skip_feishu and mp_cfg.feishu_base_token:
            feishu_cfg = FeishuConfig.from_env()
            bitable = FeishuBitableClient(FeishuTenantTokenProvider(feishu_cfg.app_id, feishu_cfg.app_secret))
            feishu_svc = FeishuPointsSyncService(
                bitable=bitable,
                repo=repo,
                engine=engine,
                base_token=mp_cfg.feishu_base_token,
                template_table_id=mp_cfg.feishu_template_table_id,
                summary_table_id=mp_cfg.feishu_summary_table_id,
                detail_table_id=mp_cfg.feishu_detail_table_id,
                room_summary_table_id=mp_cfg.feishu_room_summary_table_id,
                archiver=LocalMediaArchiver(mp_cfg.media_archive_dir),
            )
            if not args.dry_run:
                summary["templates_pulled"] = feishu_svc.pull_templates_from_feishu()

        if not args.skip_wecom:
            import os

            wecom_cfg = WecomMsgauditConfig.from_env()
            app_sec = os.environ.get("WECOM_APP_SECRET", "").strip()
            cust_tok = (
                AccessTokenProvider(wecom_cfg.corp_id, app_sec) if app_sec else None
            )
            http = MsgauditHttpClient(
                AccessTokenProvider(wecom_cfg.corp_id, wecom_cfg.msgaudit_secret),
                customer_token_provider=cust_tok,
            )
            skip_ids = {
                x.strip()
                for x in os.environ.get("WECOM_VIDEO_SYNC_SKIP_SENDER_IDS", "").split(",")
                if x.strip()
            }
            raw_sufs = os.environ.get("WECOM_VIDEO_SYNC_SKIP_SENDER_SUFFIXES", "").strip()
            sufs = (
                tuple(x.strip().lower() for x in raw_sufs.split(",") if x.strip())
                if raw_sufs
                else ("laos", "laoshi", "zhushou")
            )
            directory = WecomGroupDirectory(
                http,
                staff_tsv_path=_project_root() / "docs" / "所有人员清单.tsv",
                skip_sender_ids=skip_ids,
                skip_sender_suffixes=sufs,
            )

            with WeWorkFinanceSDK(wecom_cfg.corp_id, wecom_cfg.msgaudit_secret) as sdk:
                archiver = LocalMediaArchiver(
                    mp_cfg.media_archive_dir,
                    downloader=sdk.get_media_data,
                )
                if feishu_svc is not None:
                    feishu_svc.archiver = archiver
                ingestor = ArchiveIngestor(
                    repo=repo,
                    engine=engine,
                    archiver=archiver,
                    resolve_sender=directory.resolve_sender,
                    is_internal_sender=directory.is_internal,
                    merge_window_seconds=mp_cfg.merge_window_seconds,
                )
                summary["wecom_ingest"] = ingestor.ingest_sdk_batches(
                    sdk,
                    start_seq=args.start_seq,
                    max_batches=args.max_batches,
                    dry_run=args.dry_run,
                    reference_date=today_sh,
                )
                if not args.dry_run:
                    summary["expired_media_cleaned"] = archiver.cleanup_expired_media(
                        today=today_sh
                    )

        if not args.dry_run:
            summary["period_rollover_refreshed"] = (
                engine.refresh_stale_period_summaries(reference_date=today_sh)
            )

        if feishu_svc is not None and not args.dry_run:
            summary.update(
                feishu_svc.poll_detail_records_from_feishu(reference_date=today_sh)
            )
            summary["feishu_push"] = feishu_svc.push_dirty_records_to_feishu(
                batch_limit=args.push_limit,
                reference_date=today_sh,
            )

        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0
    finally:
        repo.close()


def cmd_reprocess_raw(args: argparse.Namespace) -> int:
    """
    当运营修改了打卡模板或计分规则后，无需重新从企微 C SDK 下载视频，
    直接基于 PostgreSQL 已归档的 raw_messages 重算机器初判和汇总积分，保留人工复核及历史明细。
    """
    from member_points.reprocess import reprocess_raw

    mp_cfg = MemberPointsConfig.from_env(require_db=True)
    repo = PostgresPointsRepository(mp_cfg.database_url)
    try:
        result = reprocess_raw(
            repo,
            merge_window_seconds=mp_cfg.merge_window_seconds,
            reset_templates=args.reset_templates,
        )
        print(json.dumps({"ok": True, **result}, ensure_ascii=False, indent=2))
        return 0
    finally:
        repo.close()


def cmd_backfill_room_points(args: argparse.Namespace) -> int:
    """基于现有 checkin_records 回填 parent_room_points 分群积分汇总表（不改动家长总表与明细表同步状态）。"""
    from datetime import datetime
    from zoneinfo import ZoneInfo

    today_sh = datetime.now(ZoneInfo("Asia/Shanghai")).date()
    mp_cfg = MemberPointsConfig.from_env(require_db=True)
    repo = PostgresPointsRepository(mp_cfg.database_url)
    try:
        repo.apply_schema_file(_project_root() / "sql" / "001_init_member_points.sql")
        engine = PointsEngine(repo)
        stats = engine.backfill_parent_room_summaries(reference_date=today_sh)
        print(json.dumps({"ok": True, "reference_date": today_sh.isoformat(), **stats}, ensure_ascii=False, indent=2))
        return 0
    finally:
        repo.close()


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="周老师铁粉积分系统核心命令")
    sub = p.add_subparsers(dest="subcommand", required=True)

    p_init = sub.add_parser("init-db", help="初始化 PostgreSQL 表结构、默认模板及群清单")
    p_init.add_argument("--sql-file", type=str, default=None, help="自定义 SQL 文件路径")
    p_init.add_argument(
        "--import-rooms-tsv",
        type=str,
        default=None,
        help="导入项目专属群白名单 TSV 文件（默认读取 MEMBER_POINTS_ROOMS_FILE 或 config/member_points_rooms.tsv）",
    )

    p_fs = sub.add_parser("setup-feishu", help="在飞书多维表格一键创建 3 张核心表与双向关联列")
    p_fs.add_argument("--base-token", type=str, default=None, help="目标飞书多维表格 app_token")

    p_sync = sub.add_parser("run-sync", help="运行完整增量同步与积分计算闭环")
    p_sync.add_argument("--start-seq", type=int, default=None, help="覆盖企微起始 seq")
    p_sync.add_argument("--max-batches", type=int, default=200, help="单次最多拉取批次数")
    p_sync.add_argument("--push-limit", type=int, default=300, help="单次推送飞书最大记录数")
    p_sync.add_argument("--skip-wecom", action="store_true", help="跳过企微消息拉取（仅跑飞书复核与推送）")
    p_sync.add_argument("--skip-feishu", action="store_true", help="跳过飞书同步（仅拉取企微落 PG 计算）")
    p_sync.add_argument("--dry-run", action="store_true", help="试跑不写库不推飞书")

    p_rep = sub.add_parser("reprocess-raw", help="按最新模板规则基于 PG 已归档消息重算积分")
    p_rep.add_argument(
        "--reset-templates",
        action="store_true",
        help="重置模板表为最新默认种子模板后再重算",
    )

    sub.add_parser("backfill-room-points", help="回填分群家长积分汇总表 parent_room_points")

    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.subcommand == "init-db":
        return cmd_init_db(args)
    if args.subcommand == "setup-feishu":
        return cmd_setup_feishu(args)
    if args.subcommand == "run-sync":
        return cmd_run_sync(args)
    if args.subcommand == "reprocess-raw":
        return cmd_reprocess_raw(args)
    if args.subcommand == "backfill-room-points":
        return cmd_backfill_room_points(args)
    raise ValueError(f"未知子命令: {args.subcommand}")
