"""
飞书多维表格（Bitable）Open API 封装。

## 在视频同步中的用途（阶段 C）

``video_feishu_sync`` 写入每条视频时依次调用：

1. ``upload_bitable_media``：企微 ``sdkfileid`` 下载的二进制 → ``file_token``
2. ``record_exists_with_text_field_is``：按「记录id」列（msgid）去重
3. ``create_record``：写入发送时间、发送人、群名、附件列等

大文件（> FEISHU_MEDIA_UPLOAD_ALL_MAX_BYTES，默认 20MB）走分片上传三步。
"""

from __future__ import annotations

import os
from typing import Any

import requests

from wecom_msgaudit.feishu_token import FeishuTenantTokenProvider
from wecom_msgaudit.retry import retry_call

_BASE = "https://open.feishu.cn/open-apis"

_feishu_http = requests.Session()
_feishu_http.trust_env = False


class FeishuBitableClient:
    """
    飞书多维表格最小客户端；鉴权由 ``FeishuTenantTokenProvider`` 提供 tenant_access_token。

    列名与业务字段的映射在 ``video_feishu_sync.VideoSyncFieldNames``（环境变量 FEISHU_COL_*）。
    """

    def __init__(self, token_provider: FeishuTenantTokenProvider) -> None:
        self._tokens = token_provider

    def _get(self, path: str, query: dict[str, Any] | None = None) -> dict[str, Any]:
        def do() -> dict[str, Any]:
            token = self._tokens.get()
            r = _feishu_http.get(
                f"{_BASE}{path}",
                headers={"Authorization": f"Bearer {token}"},
                params=query or {},
                timeout=60,
            )
            r.raise_for_status()
            data: dict[str, Any] = r.json()
            if data.get("code", -1) != 0:
                raise RuntimeError(
                    f"API {path} 失败 code={data.get('code')} msg={data.get('msg')}"
                )
            return data

        return retry_call(do, label=f"feishu GET {path}")

    def _post(self, path: str, json_body: dict[str, Any]) -> dict[str, Any]:
        def do() -> dict[str, Any]:
            token = self._tokens.get()
            r = _feishu_http.post(
                f"{_BASE}{path}",
                headers={
                    "Authorization": f"Bearer {token}",
                    "Content-Type": "application/json; charset=utf-8",
                },
                json=json_body,
                timeout=60,
            )
            r.raise_for_status()
            data: dict[str, Any] = r.json()
            if data.get("code", -1) != 0:
                raise RuntimeError(
                    f"API {path} 失败 code={data.get('code')} msg={data.get('msg')}"
                )
            return data

        return retry_call(do, label=f"feishu POST {path}")

    def _put(self, path: str, json_body: dict[str, Any]) -> dict[str, Any]:
        def do() -> dict[str, Any]:
            token = self._tokens.get()
            r = _feishu_http.put(
                f"{_BASE}{path}",
                headers={
                    "Authorization": f"Bearer {token}",
                    "Content-Type": "application/json; charset=utf-8",
                },
                json=json_body,
                timeout=60,
            )
            r.raise_for_status()
            data: dict[str, Any] = r.json()
            if data.get("code", -1) != 0:
                raise RuntimeError(
                    f"API {path} 失败 code={data.get('code')} msg={data.get('msg')}"
                )
            return data

        return retry_call(do, label=f"feishu PUT {path}")

    def update_record(
        self,
        app_token: str,
        table_id: str,
        record_id: str,
        fields: dict[str, Any],
    ) -> dict[str, Any]:
        """更新一行记录；``fields`` 的 key 为字段名称（与 create_record 一致）。"""
        return self._put(
            f"/bitable/v1/apps/{app_token}/tables/{table_id}/records/{record_id}",
            {"fields": fields},
        )

    def _medias_upload_part(self, upload_id: str, seq: int, chunk: bytes) -> None:
        """分片上传单块（multipart/form-data），见 medias/upload_part。"""

        def do() -> None:
            token = self._tokens.get()
            url = f"{_BASE}/drive/v1/medias/upload_part"
            files: list[tuple[str, tuple[str | None, Any, str | None]]] = [
                ("upload_id", (None, upload_id, None)),
                ("seq", (None, str(seq), None)),
                ("size", (None, str(len(chunk)), None)),
                ("file", ("part.bin", chunk, "application/octet-stream")),
            ]
            r = _feishu_http.post(
                url,
                headers={"Authorization": f"Bearer {token}"},
                files=files,
                timeout=300,
            )
            r.raise_for_status()
            data: dict[str, Any] = r.json()
            if data.get("code", -1) != 0:
                raise RuntimeError(
                    f"API upload_part 失败 seq={seq} code={data.get('code')} msg={data.get('msg')}"
                )

        retry_call(do, label=f"feishu upload_part seq={seq}")

    def upload_bitable_file(self, app_token: str, file_name: str, content: bytes) -> str:
        """
        将二进制上传到多维表格挂载点（upload_all，parent_type=bitable_file）。
        单请求上限约 20MB；更大文件请用 upload_bitable_media。
        """
        def do() -> dict[str, Any]:
            token = self._tokens.get()
            url = f"{_BASE}/drive/v1/medias/upload_all"
            files: list[tuple[str, tuple[str | None, Any, str | None]]] = [
                ("file_name", (None, file_name, None)),
                ("parent_type", (None, "bitable_file", None)),
                ("parent_node", (None, app_token, None)),
                ("size", (None, str(len(content)), None)),
                ("file", (file_name, content, "application/octet-stream")),
            ]
            r = _feishu_http.post(
                url,
                headers={"Authorization": f"Bearer {token}"},
                files=files,
                timeout=120,
            )
            r.raise_for_status()
            data: dict[str, Any] = r.json()
            if data.get("code", -1) != 0:
                raise RuntimeError(
                    f"API upload_all 失败 code={data.get('code')} msg={data.get('msg')}"
                )
            return data

        data = retry_call(do, label="feishu upload_all")
        inner = data.get("data") or {}
        ft = inner.get("file_token")
        if not ft:
            raise RuntimeError(f"upload_all 未返回 file_token: {data!r}")
        return str(ft)

    def upload_bitable_media(self, app_token: str, file_name: str, content: bytes) -> str:
        """
        上传到多维表格附件：小文件走 upload_all；超过阈值则 medias 分片
       （upload_prepare → upload_part × N → upload_finish）。
        阈值默认 20MB，可用环境变量 FEISHU_MEDIA_UPLOAD_ALL_MAX_BYTES 覆盖（字节）。
        """
        max_all = int(os.environ.get("FEISHU_MEDIA_UPLOAD_ALL_MAX_BYTES", str(20 * 1024 * 1024)))
        if len(content) <= max_all:
            return self.upload_bitable_file(app_token, file_name, content)

        n = len(content)
        prep = self._post(
            "/drive/v1/medias/upload_prepare",
            {
                "file_name": file_name,
                "parent_type": "bitable_file",
                "parent_node": app_token,
                "size": n,
            },
        )
        inner = prep.get("data") or {}
        upload_id = str(inner.get("upload_id", "")).strip()
        block_size = int(inner.get("block_size") or 4 * 1024 * 1024)
        block_num = int(inner.get("block_num") or 0)
        if not upload_id or block_size <= 0 or block_num <= 0:
            raise RuntimeError(f"upload_prepare 返回异常: {prep!r}")

        offset = 0
        for seq in range(block_num):
            chunk = content[offset : offset + block_size]
            if not chunk:
                raise RuntimeError(f"分片 {seq} 为空，offset={offset} size={n}")
            self._medias_upload_part(upload_id, seq, chunk)
            offset += len(chunk)
        if offset != n:
            raise RuntimeError(
                f"分片总长度 {offset} 与文件大小 {n} 不一致（block_num={block_num} block_size={block_size}）"
            )

        fin = self._post(
            "/drive/v1/medias/upload_finish",
            {"upload_id": upload_id, "block_num": block_num},
        )
        fin_inner = fin.get("data") or {}
        ft = fin_inner.get("file_token")
        if not ft:
            raise RuntimeError(f"upload_finish 未返回 file_token: {fin!r}")
        return str(ft)

    def list_tables(self, app_token: str, page_size: int = 20) -> dict[str, Any]:
        return self._get(
            f"/bitable/v1/apps/{app_token}/tables",
            {"page_size": min(max(page_size, 1), 100)},
        )

    def create_table(self, app_token: str, *, name: str) -> dict[str, Any]:
        """
        在同一多维表格（app）下新增一张数据表（sheet）。
        不传 fields 时创建仅含系统索引列的空表，再用 feishu-bitable-setup-video-fields 补列。
        """
        nm = name.strip()
        if not nm:
            raise ValueError("数据表名称不能为空")
        return self._post(
            f"/bitable/v1/apps/{app_token}/tables",
            {"table": {"name": nm}},
        )

    def list_fields(
        self,
        app_token: str,
        table_id: str,
        page_size: int = 100,
        page_token: str | None = None,
    ) -> dict[str, Any]:
        q: dict[str, Any] = {"page_size": min(max(page_size, 1), 100)}
        if page_token:
            q["page_token"] = page_token
        return self._get(
            f"/bitable/v1/apps/{app_token}/tables/{table_id}/fields",
            q,
        )

    def list_all_field_items(self, app_token: str, table_id: str) -> list[dict[str, Any]]:
        """分页拉取数据表全部字段定义（与 list_fields 单项结构一致）。"""
        out: list[dict[str, Any]] = []
        page_token: str | None = None
        while True:
            raw = self.list_fields(app_token, table_id, page_size=100, page_token=page_token)
            data = raw.get("data") or {}
            for it in data.get("items") or []:
                out.append(it)
            if not data.get("has_more"):
                break
            page_token = data.get("page_token")
            if not page_token:
                break
        return out

    def create_text_field(self, app_token: str, table_id: str, field_name: str) -> dict[str, Any]:
        """新增文本字段（type=1）。参考 bitable 新增字段 API。"""
        return self._post(
            f"/bitable/v1/apps/{app_token}/tables/{table_id}/fields",
            {"field_name": field_name, "type": 1, "ui_type": "Text"},
        )

    def create_datetime_field(self, app_token: str, table_id: str, field_name: str) -> dict[str, Any]:
        """新增日期字段（type=5），写入时使用毫秒时间戳。"""
        return self._post(
            f"/bitable/v1/apps/{app_token}/tables/{table_id}/fields",
            {
                "field_name": field_name,
                "type": 5,
                "ui_type": "DateTime",
                "property": {"date_formatter": "yyyy/MM/dd HH:mm", "auto_fill": False},
            },
        )

    def batch_create_records(
        self, app_token: str, table_id: str, records: list[dict[str, Any]]
    ) -> dict[str, Any]:
        """批量新增记录，单次最多 500 条。每项为 ``{"fields": {...}}``。"""
        if not records:
            return {"code": 0, "msg": "success", "data": {"records": []}}
        if len(records) > 500:
            raise ValueError("batch_create_records 单次最多 500 条")
        return self._post(
            f"/bitable/v1/apps/{app_token}/tables/{table_id}/records/batch_create",
            {"records": records},
        )

    def batch_update_records(
        self, app_token: str, table_id: str, records: list[dict[str, Any]]
    ) -> dict[str, Any]:
        """批量更新记录，单次最多 500 条。每项为 ``{"record_id": "rec...", "fields": {...}}``。"""
        if not records:
            return {"code": 0, "msg": "success", "data": {"records": []}}
        if len(records) > 500:
            raise ValueError("batch_update_records 单次最多 500 条")
        return self._post(
            f"/bitable/v1/apps/{app_token}/tables/{table_id}/records/batch_update",
            {"records": records},
        )

    def create_attachment_field(self, app_token: str, table_id: str, field_name: str) -> dict[str, Any]:
        """新增附件字段（type=17），用于视频等文件。"""
        return self._post(
            f"/bitable/v1/apps/{app_token}/tables/{table_id}/fields",
            {"field_name": field_name, "type": 17, "ui_type": "Attachment", "property": None},
        )

    def list_records(
        self,
        app_token: str,
        table_id: str,
        page_size: int = 20,
        page_token: str | None = None,
    ) -> dict[str, Any]:
        q: dict[str, Any] = {"page_size": min(max(page_size, 1), 500)}
        if page_token:
            q["page_token"] = page_token
        return self._get(
            f"/bitable/v1/apps/{app_token}/tables/{table_id}/records",
            q,
        )

    def search_records(
        self,
        app_token: str,
        table_id: str,
        body: dict[str, Any],
        *,
        page_size: int = 20,
        page_token: str | None = None,
    ) -> dict[str, Any]:
        """POST records/search，page_size / page_token 走查询参数（与官方文档一致）。"""
        params: dict[str, Any] = {"page_size": min(max(page_size, 1), 500)}
        if page_token:
            params["page_token"] = page_token

        def do() -> dict[str, Any]:
            token = self._tokens.get()
            r = _feishu_http.post(
                f"{_BASE}/bitable/v1/apps/{app_token}/tables/{table_id}/records/search",
                headers={
                    "Authorization": f"Bearer {token}",
                    "Content-Type": "application/json; charset=utf-8",
                },
                params=params,
                json=body,
                timeout=60,
            )
            r.raise_for_status()
            data: dict[str, Any] = r.json()
            if data.get("code", -1) != 0:
                raise RuntimeError(
                    f"API records/search 失败 code={data.get('code')} msg={data.get('msg')}"
                )
            return data

        return retry_call(do, label="feishu records/search")

    def record_exists_with_text_field_is(
        self,
        app_token: str,
        table_id: str,
        field_display_name: str,
        value: str,
    ) -> bool:
        """
        是否存在「字段名称」为 field_display_name 的文本列取值等于 value 的记录（operator=is）。
        用于按企微 msgid 与「记录id」列去重；依赖飞书 base:record:retrieve 等搜索权限。
        """
        if not value.strip():
            return False
        resp = self.search_records(
            app_token,
            table_id,
            {
                "filter": {
                    "conjunction": "and",
                    "conditions": [
                        {
                            "field_name": field_display_name,
                            "operator": "is",
                            "value": [value],
                        }
                    ],
                },
                "automatic_fields": False,
            },
            page_size=1,
        )
        inner = resp.get("data") or {}
        items = inner.get("items") or []
        return len(items) > 0

    def batch_delete_records(self, app_token: str, table_id: str, record_ids: list[str]) -> dict[str, Any]:
        """批量删除记录，单次最多 500 条 record_id。"""
        if len(record_ids) > 500:
            raise ValueError("batch_delete_records 单次最多 500 条")
        if not record_ids:
            return {"code": 0, "msg": "success", "data": {}}
        return self._post(
            f"/bitable/v1/apps/{app_token}/tables/{table_id}/records/batch_delete",
            {"records": record_ids},
        )

    def delete_all_records(self, app_token: str, table_id: str, *, dry_run: bool = False) -> dict[str, Any]:
        """
        清空数据表内全部记录。dry_run=True 时只统计条数不删除。
        """
        if dry_run:
            total = 0
            page_token: str | None = None
            while True:
                raw = self.list_records(app_token, table_id, page_size=500, page_token=page_token)
                data = raw.get("data") or {}
                items = data.get("items") or []
                total += len(items)
                if not data.get("has_more"):
                    break
                page_token = data.get("page_token")
                if not page_token:
                    break
            return {"record_count": total, "dry_run": True}

        deleted = 0
        while True:
            raw = self.list_records(app_token, table_id, page_size=500)
            data = raw.get("data") or {}
            items = data.get("items") or []
            ids = [str(it["record_id"]) for it in items if it.get("record_id")]
            if not ids:
                break
            for i in range(0, len(ids), 500):
                chunk = ids[i : i + 500]
                self.batch_delete_records(app_token, table_id, chunk)
                deleted += len(chunk)
        return {"deleted_count": deleted, "dry_run": False}

    def create_record(
        self, app_token: str, table_id: str, fields: dict[str, Any]
    ) -> dict[str, Any]:
        """
        新增一行记录。``fields`` 的 key 为**字段名称**（非 field_id），与多维表格 UI 列名一致。

        视频列值为 ``[{"file_token": "..."}]``（先 upload 再写入）。
        """
        return self._post(
            f"/bitable/v1/apps/{app_token}/tables/{table_id}/records",
            {"fields": fields},
        )
