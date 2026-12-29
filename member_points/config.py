"""
周老师铁粉积分系统配置加载。
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()


@dataclass(frozen=True)
class MemberPointsConfig:
    database_url: str
    media_archive_dir: Path
    merge_window_seconds: int = 180
    rooms_file: Path | None = None
    feishu_base_token: str | None = None
    feishu_template_table_id: str | None = None
    feishu_detail_table_id: str | None = None
    feishu_summary_table_id: str | None = None
    feishu_room_summary_table_id: str | None = None

    @classmethod
    def from_env(cls, *, require_db: bool = True) -> "MemberPointsConfig":
        db_url = os.environ.get("DATABASE_URL", "").strip()
        if require_db and not db_url:
            raise ValueError(
                "未配置 DATABASE_URL。请在 .env 中配置 PostgreSQL 连接串"
                "（远端临时库可加载 /data/vonjan/program/member_points_pg/connection.env）。"
            )
        archive_raw = (
            os.environ.get("MEMBER_POINTS_MEDIA_ARCHIVE_DIR", "").strip()
            or "./media_archive"
        )
        merge_win = int(os.environ.get("MEMBER_POINTS_MERGE_WINDOW_SECONDS", "180"))
        rooms_raw = os.environ.get("MEMBER_POINTS_ROOMS_FILE", "").strip()
        if rooms_raw:
            rooms_file: Path | None = Path(rooms_raw).expanduser()
        else:
            default_rooms = Path(__file__).resolve().parent.parent / "config" / "member_points_rooms.tsv"
            rooms_file = default_rooms if default_rooms.is_file() else None
        base_token = (
            os.environ.get("FEISHU_POINTS_BASE_TOKEN", "").strip()
            or os.environ.get("FEISHU_BITABLE_APP_TOKEN", "").strip()
            or None
        )
        return cls(
            database_url=db_url,
            media_archive_dir=Path(archive_raw).expanduser(),
            merge_window_seconds=max(0, merge_win),
            rooms_file=rooms_file,
            feishu_base_token=base_token,
            feishu_template_table_id=os.environ.get("FEISHU_POINTS_TEMPLATE_TABLE_ID", "").strip() or None,
            feishu_detail_table_id=os.environ.get("FEISHU_POINTS_DETAIL_TABLE_ID", "").strip() or None,
            feishu_summary_table_id=os.environ.get("FEISHU_POINTS_SUMMARY_TABLE_ID", "").strip() or None,
            feishu_room_summary_table_id=os.environ.get("FEISHU_POINTS_ROOM_SUMMARY_TABLE_ID", "").strip() or None,
        )
