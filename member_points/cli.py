"""
周老师铁粉积分系统 CLI 编排入口。

用法示例：
  # 1) 初始化 PostgreSQL 表结构、默认模板及周老师群清单
  python -m member_points init-db --import-rooms-tsv docs/zhoulaoshi_在群清单.tsv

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
from wecom_msgaudit.keyword_watch import GroupSenderResolver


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
        if args.import_rooms_tsv:
            rooms_imported = import_rooms_from_tsv(repo, Path(args.import_rooms_tsv))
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
                    f"FEISHU_POINTS_DETAIL_TABLE_ID={tids['detail_table_id']}"
                ),
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


def cmd_run_sync(args: argparse.Namespace) -> int:
    mp_cfg = MemberPointsConfig.from_env(require_db=True)
    repo = PostgresPointsRepository(mp_cfg.database_url)
    try:
        seed_default_templates_if_empty(repo)
        engine = PointsEngine(repo)
        summary: dict[str, Any] = {"ok": True, "dry_run": bool(args.dry_run)}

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
                )
                if not args.dry_run:
                    summary["expired_media_cleaned"] = archiver.cleanup_expired_media()

        if feishu_svc is not None and not args.dry_run:
            summary["manual_reviews_applied"] = feishu_svc.poll_manual_reviews_from_feishu()
            summary["feishu_push"] = feishu_svc.push_dirty_records_to_feishu(
                batch_limit=args.push_limit
            )

        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0
    finally:
        repo.close()


def cmd_reprocess_raw(args: argparse.Namespace) -> int:
    """
    当运营修改了打卡模板或计分规则后，无需重新从企微 C SDK 下载视频，
    直接基于 PostgreSQL 已归档的 raw_messages 毫秒级重算积分（保留已存在的人工复核结论）。
    """
    from datetime import timedelta

    mp_cfg = MemberPointsConfig.from_env(require_db=True)
    repo = PostgresPointsRepository(mp_cfg.database_url)
    try:
        conn = repo._get_conn()
        conn.execute(
            "ALTER TABLE checkin_records ADD COLUMN IF NOT EXISTS activity_title TEXT NOT NULL DEFAULT '';"
        )
        conn.execute(
            "ALTER TABLE activity_templates DROP CONSTRAINT IF EXISTS activity_templates_dedup_scope_check;"
        )
        conn.execute(
            "ALTER TABLE activity_templates ADD CONSTRAINT activity_templates_dedup_scope_check "
            "CHECK (dedup_scope IN ('daily', 'live_session', 'per_video', 'per_message'));"
        )
        if args.reset_templates:
            conn.execute("TRUNCATE activity_templates RESTART IDENTITY CASCADE;")
        conn.execute("TRUNCATE point_audit_logs, checkin_records, parents RESTART IDENTITY CASCADE;")

        from member_points.matcher import evaluate_message_against_templates

        seed_default_templates_if_empty(repo)
        engine = PointsEngine(repo)
        rooms = repo.get_active_rooms()
        templates = repo.list_active_templates()
        rows = conn.execute("SELECT * FROM raw_messages ORDER BY seq ASC").fetchall()
        raws = [repo._row_to_raw_message(r) for r in rows]
        win = timedelta(seconds=mp_cfg.merge_window_seconds)

        for msg in raws:
            room = rooms.get(msg.room_id)
            if not room or msg.msg_type == "revoke" or msg.is_revoked:
                continue
            parent, unv = engine.upsert_parent_from_message(msg, room)
            if not unv and not msg.text_content and msg.media_items:
                target = repo.find_unpaired_checkin_same_day(
                    room_id=msg.room_id,
                    parent_id=parent.parent_id,
                    biz_date=msg.biz_date,
                    need_media=True,
                )
                if target is None and win.total_seconds() > 0:
                    target = repo.find_recent_checkin_in_window(
                        room_id=msg.room_id,
                        parent_id=parent.parent_id,
                        window_start=msg.msg_time - win,
                        window_end=msg.msg_time + win,
                    )
                if target is not None:
                    engine.evaluate_and_record_checkin(
                        msg=msg,
                        room=room,
                        parent=parent,
                        identity_unverified=False,
                        extra_media=msg.media_items,
                        related_msgids=[msg.msgid],
                        existing_record=target,
                    )
                    continue

            if not unv and msg.text_content and not msg.media_items:
                waiting_media = repo.find_unpaired_checkin_same_day(
                    room_id=msg.room_id,
                    parent_id=parent.parent_id,
                    biz_date=msg.biz_date,
                    need_media=False,
                )
                if waiting_media is not None:
                    probe = evaluate_message_against_templates(
                        text=msg.text_content,
                        has_media=False,
                        has_video=False,
                        room_type=room.room_type,
                        biz_date=msg.biz_date,
                        templates=templates,
                    )
                    if probe.is_candidate:
                        engine.evaluate_and_record_checkin(
                            msg=msg,
                            room=room,
                            parent=parent,
                            identity_unverified=False,
                            extra_media=[],
                            related_msgids=[msg.msgid],
                            existing_record=waiting_media,
                        )
                        continue

            engine.evaluate_and_record_checkin(
                msg=msg,
                room=room,
                parent=parent,
                identity_unverified=unv,
            )

        scored = conn.execute(
            "SELECT count(*) AS parents_scored, COALESCE(sum(total_points), 0) AS sum_pts "
            "FROM parents WHERE total_points > 0"
        ).fetchone()
        print(
            json.dumps(
                {
                    "ok": True,
                    "replayed_raw_messages": len(raws),
                    "parents_scored": int(scored["parents_scored"]),
                    "total_points_awarded": int(scored["sum_pts"]),
                },
                ensure_ascii=False,
                indent=2,
            )
        )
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
        help="导入群白名单 TSV 文件（如 docs/zhoulaoshi_在群清单.tsv）",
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
    raise ValueError(f"未知子命令: {args.subcommand}")
