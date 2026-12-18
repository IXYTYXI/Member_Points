#!/usr/bin/env python3
"""
联调入口：
  - HTTP：验证 Secret、拉取开启存档成员列表
  - fetch-chat / fetch-media：Linux C SDK（GetChatData / GetMediaData，见文档 91774）
  - robot-info：HTTPS 辅助接口 get_robot_info
  - feishu-smoke / feishu-create-doc：飞书文档侧先行联调
  - feishu-bitable-*：通过飞书应用操作多维表格（Bitable）
  - feishu-bitable-create-table：在当前多维表格下新建一张数据表（sheet），输出 table_id
  - feishu-bitable-setup-video-fields：在表中创建视频同步所需列（缺则补）
  - feishu-bitable-video-sync-env：拉取当前表字段并输出 FEISHU_COL_* 建议（已自建列名时用）
  - feishu-bitable-clear-all-records：清空当前数据表全部记录（需二次确认参数）
  - sync-videos-feishu：按时间窗同步视频消息到飞书多维表格（见 cron 示例；--only-group-chat、--filter-room-id、--filter-room-ids、--window-*、--max-videos 等）
  - test-alert：自检邮件告警通道（打印脱敏 ALERT_* 配置并发一封测试邮件）

说明见 wecom_msgaudit/chatdata_c_sdk.md、wecom_msgaudit/finance_sdk.py
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

from wecom_msgaudit.access_token import AccessTokenProvider
from wecom_msgaudit.config import FeishuBitableConfig, FeishuConfig, WecomMsgauditConfig
from wecom_msgaudit.feishu_bitable_client import FeishuBitableClient
from wecom_msgaudit.feishu_docs_client import FeishuDocsClient
from wecom_msgaudit.feishu_token import FeishuTenantTokenProvider
from wecom_msgaudit.finance_sdk import WeWorkFinanceSDK
from wecom_msgaudit.http_client import MsgauditHttpClient
from wecom_msgaudit.feishu_column_hints import print_video_sync_env_hints
from wecom_msgaudit.video_feishu_sync import (
    ensure_bitable_fields_for_video_sync,
    run_video_feishu_sync,
)


def main() -> int:
    parser = argparse.ArgumentParser(description="企业微信会话内容存档")
    parser.add_argument(
        "command",
        choices=[
            "smoke",
            "permit-users",
            "fetch-chat",
            "robot-info",
            "fetch-media",
            "feishu-smoke",
            "feishu-create-doc",
            "feishu-bitable-smoke",
            "feishu-bitable-create-table",
            "feishu-bitable-fields",
            "feishu-bitable-list-records",
            "feishu-bitable-add-record",
            "feishu-bitable-setup-video-fields",
            "feishu-bitable-video-sync-env",
            "feishu-bitable-clear-all-records",
            "sync-videos-feishu",
            "test-alert",
        ],
        help="企业微信：smoke / permit-users / robot-info / fetch-chat / fetch-media；"
        "飞书：feishu-smoke / feishu-create-doc / feishu-bitable-*（含 feishu-bitable-create-table）；sync-videos-feishu",
    )
    parser.add_argument(
        "--type",
        type=int,
        default=None,
        help="get_permit_user_list 的 type（办公版/服务版等，见官方文档，可省略）",
    )
    parser.add_argument(
        "--seq",
        type=int,
        default=0,
        help="fetch-chat：起始 seq，首次用 0（见官方文档 GetChatData）",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=20,
        help="fetch-chat：单次拉取条数，最大 1000，默认 20 便于试跑",
    )
    parser.add_argument(
        "--robot-id",
        type=str,
        default=None,
        help="robot-info：机器人 robot_id（wb 开头等，见文档 91774）",
    )
    parser.add_argument(
        "--sdkfileid",
        type=str,
        default=None,
        help="fetch-media：消息体内的 sdkfileid",
    )
    parser.add_argument(
        "-o",
        "--output",
        type=str,
        default=None,
        help="fetch-media：媒体文件写入路径",
    )
    parser.add_argument(
        "--doc-title",
        type=str,
        default="企业微信会话存档同步草稿",
        help="feishu-create-doc：新建文档标题",
    )
    parser.add_argument(
        "--doc-folder-token",
        type=str,
        default=None,
        help="feishu-create-doc：指定文档所在文件夹 token（可选）",
    )
    parser.add_argument(
        "--bitable-app-token",
        type=str,
        default=None,
        help="feishu-bitable-*：多维表格 app_token（可选，默认读 FEISHU_BITABLE_APP_TOKEN）",
    )
    parser.add_argument(
        "--bitable-table-id",
        type=str,
        default=None,
        help="feishu-bitable-*：数据表 table_id（可选，默认读 FEISHU_BITABLE_TABLE_ID）",
    )
    parser.add_argument(
        "--bitable-new-table-name",
        type=str,
        default=None,
        help="feishu-bitable-create-table：新建数据表（sheet）的显示名称（1～100 字符，勿含 / \\ ? * : [ ]）",
    )
    parser.add_argument(
        "--record-fields-json",
        type=str,
        default=None,
        help='feishu-bitable-add-record：记录字段 JSON，如 \'{"会话ID":"abc","消息类型":"text"}\'',
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="sync-videos-feishu：只打印时间窗与候选视频，不写飞书、不更新 seq 状态；"
        "feishu-bitable-setup-video-fields：只打印将创建的字段，不调 API",
    )
    parser.add_argument(
        "--state-file",
        type=str,
        default=None,
        help="sync-videos-feishu：seq 状态文件（默认当前目录 .wecom_video_sync_state.json 或 WECOM_VIDEO_SYNC_STATE）",
    )
    parser.add_argument(
        "--max-batches",
        type=int,
        default=200,
        help="sync-videos-feishu：GetChatData 最大批次数（每批最多 1000 条密文）",
    )
    parser.add_argument(
        "--sync-start-seq",
        type=int,
        default=None,
        help="sync-videos-feishu：本次拉取起始 seq（覆盖状态文件 last_seq），用于从存档尾部试扫；也可用环境变量 WECOM_VIDEO_SYNC_START_SEQ",
    )
    parser.add_argument(
        "--max-videos",
        type=int,
        default=None,
        help="sync-videos-feishu：本批最多写入飞书的条数（同窗内其余条不会随 seq 自动补写，勿长期依赖）",
    )
    parser.add_argument(
        "--print-bitable-fields",
        action="store_true",
        help="sync-videos-feishu：打印将写入多维表格的字段（与代码 create_record 一致）；"
        "配合 --dry-run 时仅输出 bitable_fields_preview、不写飞书",
    )
    parser.add_argument(
        "--window-start",
        type=str,
        default=None,
        help="sync-videos-feishu：自定义时间窗开始（ISO，无时区按上海）；须与 --window-end 同用，优先级高于环境变量",
    )
    parser.add_argument(
        "--window-end",
        type=str,
        default=None,
        help="sync-videos-feishu：自定义时间窗结束（ISO）；须与 --window-start 同用",
    )
    parser.add_argument(
        "--filter-room-id",
        type=str,
        default=None,
        help="sync-videos-feishu：仅同步该群 roomid（与解密 JSON 中 roomid 一致）；也可用环境变量 WECOM_VIDEO_SYNC_ROOM_ID",
    )
    parser.add_argument(
        "--filter-room-ids",
        type=str,
        default=None,
        help="sync-videos-feishu：逗号分隔多个 roomid 白名单；优先级高于单群 --filter-room-id；也可用 WECOM_VIDEO_SYNC_ROOM_IDS",
    )
    parser.add_argument(
        "--only-group-chat",
        action="store_true",
        help="sync-videos-feishu：仅同步群聊（解密 JSON 中有 roomid），跳过私聊/单聊视频；也可用 WECOM_VIDEO_SYNC_ONLY_GROUP_CHAT=1",
    )
    parser.add_argument(
        "--only-external-group-chat",
        action="store_true",
        help="sync-videos-feishu：仅同步 externalcontact/groupchat/get 可识别的外部群；"
        "也可用 WECOM_VIDEO_SYNC_ONLY_EXTERNAL_GROUP_CHAT=1",
    )
    parser.add_argument(
        "--no-save-state",
        action="store_true",
        help="sync-videos-feishu：本次运行不更新 seq 状态文件（开发/测试防止推进游标）；"
        "也可用 WECOM_VIDEO_SYNC_NO_SAVE_STATE=1",
    )
    parser.add_argument(
        "--strict-state-update",
        action="store_true",
        help="sync-videos-feishu：严格状态更新：写入失败或 --max-videos 截断时不推进 seq；"
        "也可用 WECOM_VIDEO_SYNC_STRICT_STATE_UPDATE=1（默认开启）",
    )
    parser.add_argument(
        "--no-strict-state-update",
        action="store_true",
        help="sync-videos-feishu：关闭严格状态更新，保持历史行为（写入有失败也推进 seq）",
    )
    parser.add_argument(
        "--confirm-delete-all-records",
        action="store_true",
        help="feishu-bitable-clear-all-records：确认物理删除当前 table_id 下全部记录（不可恢复）",
    )
    args = parser.parse_args()

    # ------------------------------------------------------------------
    # test-alert：自检邮件告警通道（打印脱敏配置，尝试发一封测试邮件）
    # 改完 .env 的 ALERT_* 后用它一键验证，无需制造真实失败。
    # ------------------------------------------------------------------
    if args.command == "test-alert":
        from wecom_msgaudit.alert_email import EmailAlertConfig, send_email_alert

        cfg = EmailAlertConfig.from_env()
        ok, reason = cfg.is_sendable()
        print(
            json.dumps(
                {
                    "alert_config": {
                        "enabled": cfg.enabled,
                        "host": cfg.host,
                        "port": cfg.port,
                        "security": cfg.security,
                        "user": cfg.user,
                        "sender": cfg.sender,
                        "recipients": list(cfg.recipients),
                        "password_set": bool(cfg.password),  # 仅指示是否已配置，不回显
                        "sendable": ok,
                        "reason": reason,
                    }
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        if not ok:
            print(
                f"邮件告警不可用（{reason}）。请检查 .env 的 ALERT_* 配置（见 .env.example）。",
                file=sys.stderr,
            )
            return 1
        sent = send_email_alert(
            "测试告警（test-alert 自检）",
            "这是 `python main.py test-alert` 发出的测试邮件。\n\n"
            "如你收到，说明【企业微信视频同步】的失败告警邮件通道配置正确，"
            "日后任务出现写入失败 / 死信放弃 / 顶层崩溃时会自动通知到此地址。\n\n"
            "—— 本邮件由自检命令发送，无需回复。",
        )
        if not sent:
            print("测试邮件发送失败，请查看上方 stderr 的 alert_email 诊断。", file=sys.stderr)
            return 1
        print("测试邮件已发送，请到收件箱确认。")
        return 0

    # ------------------------------------------------------------------
    # sync-videos-feishu：生产定时任务入口（见 scripts/wecom_video_sync_daily.sh）
    # 解析 CLI/环境变量 → 组装飞书表与过滤开关 → 委托 video_feishu_sync.run_video_feishu_sync
    # ------------------------------------------------------------------
    if args.command == "sync-videos-feishu":
        try:
            fcfg = FeishuConfig.from_env()
            btcfg = FeishuBitableConfig.from_env()
            wcfg = WecomMsgauditConfig.from_env()
        except ValueError as e:
            print(e, file=sys.stderr)
            return 1
        app_token = (args.bitable_app_token or btcfg.app_token or "").strip()
        table_id = (args.bitable_table_id or btcfg.table_id or "").strip()
        if not app_token or not table_id:
            print(
                "请通过 --bitable-app-token / --bitable-table-id 或环境变量 "
                "FEISHU_BITABLE_APP_TOKEN、FEISHU_BITABLE_TABLE_ID 配置多维表格",
                file=sys.stderr,
            )
            return 1
        st = Path(args.state_file) if args.state_file else None
        ws, we = args.window_start, args.window_end
        if (ws is None) ^ (we is None):
            print(
                "sync-videos-feishu：--window-start 与 --window-end 须同时提供或同时省略",
                file=sys.stderr,
            )
            return 1
        only_gc = bool(args.only_group_chat) or (
            os.environ.get("WECOM_VIDEO_SYNC_ONLY_GROUP_CHAT", "").strip().lower() in ("1", "true", "yes")
        )
        only_external_gc = bool(args.only_external_group_chat) or (
            os.environ.get("WECOM_VIDEO_SYNC_ONLY_EXTERNAL_GROUP_CHAT", "").strip().lower()
            in ("1", "true", "yes")
        )
        no_save_state = bool(args.no_save_state) or (
            os.environ.get("WECOM_VIDEO_SYNC_NO_SAVE_STATE", "").strip().lower() in ("1", "true", "yes")
        )
        strict_from_env = os.environ.get("WECOM_VIDEO_SYNC_STRICT_STATE_UPDATE", "").strip().lower()
        strict_state_update = True if not strict_from_env else strict_from_env in ("1", "true", "yes")
        if args.strict_state_update:
            strict_state_update = True
        if args.no_strict_state_update:
            strict_state_update = False
        try:
            return run_video_feishu_sync(
                dry_run=bool(args.dry_run),
                state_path=st,
                max_batches=max(1, int(args.max_batches)),
                bitable_app_token=app_token,
                bitable_table_id=table_id,
                feishu_app_id=fcfg.app_id,
                feishu_app_secret=fcfg.app_secret,
                wecom_cfg=wcfg,
                start_seq_override=args.sync_start_seq,
                max_videos=args.max_videos,
                print_bitable_fields=bool(args.print_bitable_fields),
                window_start_iso=ws,
                window_end_iso=we,
                filter_room_id=args.filter_room_id,
                filter_room_ids_csv=args.filter_room_ids,
                only_group_chat=only_gc,
                only_external_group_chat=only_external_gc,
                no_save_state=no_save_state,
                strict_state_update=strict_state_update,
            )
        except Exception as e:
            # 顶层未捕获异常（如 SDK Init 失败、整轮崩溃）：无条件发邮件告警，再以非 0 退出。
            # dry-run 不写表也可能崩，但崩了仍值得知道，故不区分。
            import traceback

            from wecom_msgaudit.alert_email import send_email_alert

            send_email_alert(
                "同步任务异常中断（顶层崩溃）",
                "企业微信视频同步任务因未捕获异常中断：\n\n"
                f"{type(e).__name__}: {e}\n\n{traceback.format_exc()}",
            )
            print(f"sync-videos-feishu 异常中断: {e}", file=sys.stderr)
            return 1

    if args.command.startswith("feishu-"):
        try:
            fcfg = FeishuConfig.from_env()
        except ValueError as e:
            print(e, file=sys.stderr)
            return 1

        f_tokens = FeishuTenantTokenProvider(fcfg.app_id, fcfg.app_secret)
        token = f_tokens.get()
        print("tenant_access_token 获取成功（前 16 字符）:", token[:16] + "...")
        if args.command == "feishu-smoke":
            return 0

        if args.command == "feishu-create-doc":
            folder_token = args.doc_folder_token or fcfg.docs_folder_token
            client = FeishuDocsClient(f_tokens)
            data = client.create_docx(args.doc_title, folder_token=folder_token)
            doc = data.get("data", {}).get("document", {})
            doc_id = doc.get("document_id", "")
            if doc_id:
                print(f"文档创建成功：{doc_id}")
                print(f"可访问链接（按你的飞书域名替换 sample）: https://sample.feishu.cn/docx/{doc_id}")
            print(json.dumps(data, ensure_ascii=False, indent=2))
            return 0

        bcfg = FeishuBitableConfig.from_env()
        app_token = (args.bitable_app_token or bcfg.app_token or "").strip()
        if not app_token:
            print(
                "请通过 --bitable-app-token 或 FEISHU_BITABLE_APP_TOKEN 提供多维表格 app_token",
                file=sys.stderr,
            )
            return 1

        bitable = FeishuBitableClient(f_tokens)
        if args.command == "feishu-bitable-smoke":
            data = bitable.list_tables(app_token, page_size=20)
            print(json.dumps(data, ensure_ascii=False, indent=2))
            return 0

        if args.command == "feishu-bitable-create-table":
            tname = (args.bitable_new_table_name or "").strip()
            if not tname:
                print(
                    "feishu-bitable-create-table 需要 --bitable-new-table-name，例如："
                    '--bitable-new-table-name "视频同步 2026-05-07~05-09"',
                    file=sys.stderr,
                )
                return 1
            try:
                raw = bitable.create_table(app_token, name=tname)
            except Exception as e:
                print(str(e), file=sys.stderr)
                return 1
            inner = raw.get("data") or {}
            new_id = str(inner.get("table_id", "") or "").strip()
            print(
                json.dumps(
                    {
                        "ok": True,
                        "table_id": new_id or None,
                        "table_name": tname,
                        "next_steps": [
                            f"python main.py feishu-bitable-setup-video-fields --bitable-table-id {new_id}",
                            "再将 FEISHU_BITABLE_TABLE_ID 设为该 table_id，或每次 sync 时传 --bitable-table-id",
                        ],
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
            if new_id:
                print(f"\n新建成功，table_id（请写入 .env 的 FEISHU_BITABLE_TABLE_ID）：{new_id}\n", file=sys.stderr)
            print(json.dumps(raw, ensure_ascii=False, indent=2))
            return 0

        table_id = (args.bitable_table_id or bcfg.table_id or "").strip()
        if not table_id:
            print(
                "请通过 --bitable-table-id 或 FEISHU_BITABLE_TABLE_ID 提供数据表 table_id",
                file=sys.stderr,
            )
            return 1

        if args.command == "feishu-bitable-fields":
            data = bitable.list_fields(app_token, table_id, page_size=100)
            print(json.dumps(data, ensure_ascii=False, indent=2))
            return 0

        if args.command == "feishu-bitable-setup-video-fields":
            return ensure_bitable_fields_for_video_sync(
                bitable, app_token, table_id, dry_run=bool(args.dry_run)
            )

        if args.command == "feishu-bitable-video-sync-env":
            items = bitable.list_all_field_items(app_token, table_id)
            print_video_sync_env_hints(items)
            return 0

        if args.command == "feishu-bitable-list-records":
            data = bitable.list_records(app_token, table_id, page_size=min(args.limit, 500))
            print(json.dumps(data, ensure_ascii=False, indent=2))
            return 0

        if args.command == "feishu-bitable-clear-all-records":
            if not args.confirm_delete_all_records:
                summary = bitable.delete_all_records(app_token, table_id, dry_run=True)
                print(json.dumps(summary, ensure_ascii=False, indent=2))
                print(
                    "以上为预览。若确认清空该数据表全部记录（不可恢复），请追加："
                    "--confirm-delete-all-records",
                    file=sys.stderr,
                )
                return 0
            summary = bitable.delete_all_records(app_token, table_id, dry_run=False)
            print(json.dumps(summary, ensure_ascii=False, indent=2))
            return 0

        if not args.record_fields_json:
            print("feishu-bitable-add-record 需要 --record-fields-json", file=sys.stderr)
            return 1
        try:
            fields: dict[str, Any] = json.loads(args.record_fields_json)
            if not isinstance(fields, dict):
                raise ValueError("record-fields-json 需为 JSON 对象")
        except (json.JSONDecodeError, ValueError) as e:
            print(f"--record-fields-json 解析失败: {e}", file=sys.stderr)
            return 1
        data = bitable.create_record(app_token, table_id, fields)
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return 0

    try:
        cfg = WecomMsgauditConfig.from_env()
    except ValueError as e:
        print(e, file=sys.stderr)
        return 1

    if args.command == "fetch-chat":
        try:
            with WeWorkFinanceSDK(cfg.corp_id, cfg.msgaudit_secret) as sdk:
                rows = sdk.get_chat_data(args.seq, min(args.limit, 1000))
        except OSError as e:
            print(e, file=sys.stderr)
            return 1
        except Exception as e:
            print(e, file=sys.stderr)
            return 1
        print(json.dumps(rows, ensure_ascii=False, indent=2))
        return 0

    if args.command == "fetch-media":
        if not args.sdkfileid or not args.output:
            print("fetch-media 需要 --sdkfileid 与 -o/--output", file=sys.stderr)
            return 1
        try:
            with WeWorkFinanceSDK(cfg.corp_id, cfg.msgaudit_secret) as sdk:
                blob = sdk.get_media_data(args.sdkfileid)
        except OSError as e:
            print(e, file=sys.stderr)
            return 1
        except Exception as e:
            print(e, file=sys.stderr)
            return 1
        with open(args.output, "wb") as f:
            f.write(blob)
        print(f"已写入 {args.output}，共 {len(blob)} 字节")
        return 0

    tokens = AccessTokenProvider(cfg.corp_id, cfg.msgaudit_secret)
    token = tokens.get()
    print("access_token 获取成功（前 16 字符）:", token[:16] + "...")

    if args.command == "smoke":
        return 0

    client = MsgauditHttpClient(tokens)

    if args.command == "robot-info":
        if not args.robot_id:
            print("robot-info 需要 --robot-id", file=sys.stderr)
            return 1
        data = client.get_robot_info(args.robot_id)
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return 0

    data = client.get_permit_user_list(type_=args.type)
    print(json.dumps(data, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
