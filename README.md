# 周老师铁粉积分系统（Member_Points）& 企业微信会话内容存档同步

本项目在企业微信会话内容存档（Linux C SDK）基础上，基于 **PostgreSQL + 飞书多维表格（Base）双向同步** 实现跨群家长打卡识别、去重计分与人工复核审计闭环。

## 积分系统核心能力（`member_points/`）

- **跨群唯一身份合并**：基于企微外部联系人唯一 ID 跨群归户，自动沉淀微信昵称历史、学生姓名与年级，按官方群成员类型精准过滤内部老师/助教账号。
- **动态模板与连续汉字匹配**：支持在飞书《打卡模板与规则配置表》动态调整四类活动（说题打卡、每日一识、直播分享、直播心得）模板、关键词与连续相同汉字数阈值。
- **同日 FIFO 图文视频配对**：兼容微信群大视频延迟上传、客户端时间戳倒挂、先连发多条文字再连传多个视频等真实场景；说题打卡直接按解密元数据统计不同视频个数，免除大视频下载与上传开销。
- **机器初判与运营人工复核物理隔离**：飞书《积分明细表》与《家长积分汇总表》自动建立双向关联；机器回写绝不覆盖人工复核列，人工改判自动捕获飞书修改人并追加写入 PostgreSQL `point_audit_logs` 不可变审计表，实时重算当日/本周/累计总积分。
- **分群家长积分榜（直接截图发榜）**：同步维护 `parent_room_points` 与飞书《分群家长积分榜》，同一家长若在多个群打卡会在对应群下分别出现，严格只统计该家长在**本群获得**的积分并优先展示其本群昵称，仅保留本群有积分的活跃家长。

### 积分系统常用命令

```bash
# 1. 初始化 PostgreSQL 表结构（sql/001_init_member_points.sql）、默认模板及本项目专属群清单
python3 -m member_points init-db --import-rooms-tsv config/member_points_rooms.tsv

# 2. 在目标飞书多维表格一键建齐 4 张核心业务表（含《分群家长积分榜》）及双向关联列
python3 -m member_points setup-feishu --base-token <FEISHU_BASE_TOKEN>

# 3. 执行增量同步闭环（拉取飞书模板 -> 拉取企微存档入库计分 -> 捕获飞书人工改判 -> 批量推送汇总、分群榜与明细）
python3 -m member_points run-sync

# 4. 修改模板或计分规则后，基于 PostgreSQL 已归档消息重算积分，保留人工复核及审计历史
python3 -m member_points reprocess-raw

# 5. 基于现有打卡明细回填分群家长积分汇总表
python3 -m member_points backfill-room-points

# 6. 运行全套单元测试
python3 -m unittest discover -s tests -v

# 7. 在 Linux 服务器安装并启用每 10 分钟自动同步 systemd 定时器
sudo bash scripts/install_member_points_systemd.sh
```

`run-sync` 会优先补算数据库中尚未完成的原始消息。`reprocess-raw` 保留既有积分明细、家长档案及飞书记录映射，更新机器识别和积分汇总；人工结论和历史审计记录仍可追溯。

直播分享与直播心得自动计分须同时有符合模板的文字和图片截图。`run-sync` 清空归属日期距今超过 14 天的飞书截图附件字段，保留原始消息、积分明细与复核记录；历史补录和重算也不会重新上传已过期的截图。

> 临时 PostgreSQL 实例迁移至云端 RDS PostgreSQL 时，可使用 `scripts/migrate_temp_pg_to_cloud.sh` 一键完成一致性导出、恢复与逐表行数校验。

---

## 基础能力：企业微信会话内容存档 → 飞书多维表格

当前能力：**HTTP 联调**（`access_token`、`get_permit_user_list`、`get_robot_info`）；**会话明文与媒体**按[官方文档 91774](https://developer.work.weixin.qq.com/document/path/91774)使用 **Linux C SDK**（`GetChatData` / `DecryptData` / `GetMediaData`，见 `wecom_msgaudit/chatdata_c_sdk.md`）；**端到端**：`sync-videos-feishu` 按时间窗把会话中的 **video** 同步到飞书多维表格（含附件上传与 `seq` 状态持久化）。

## 全流程跑通（存档解密 → 飞书多维表格 · 视频）

下列顺序在 **Linux 服务器**、已 `source .venv/bin/activate`、且 `.env` 就绪的前提下执行。与仅跑 `smoke`（换 `access_token`）不是同一条链路。

**前置（缺一不可）**

- 管理后台：会话内容存档已开通；**可信 IP**、**消息加密 RSA** 已配置；本机有对应 **PEM 私钥**。
- `.env`：`WECOM_CORP_ID`、`WECOM_MSGAUDIT_SECRET`、`WECOM_FINANCE_SDK_SO`、`WECOM_RSA_PRIVATE_KEY_PATH`；飞书 `FEISHU_APP_ID`、`FEISHU_APP_SECRET`；目标表 `FEISHU_BITABLE_APP_TOKEN`、`FEISHU_BITABLE_TABLE_ID`（或全程用命令行 `--bitable-app-token` / `--bitable-table-id`）。若需同步用户以**文件形式**发送的 mp4 等，请设置 **`WECOM_VIDEO_SYNC_FILE_VIDEO_EXTS`**（见 `.env.example`）。
- 飞书应用：对目标多维表格有访问权限；权限含多维表格读写/记录创建等（见下文「注意」）。

**推荐命令顺序**

```bash
# 1) 企微：HTTP + 存档成员（smoke 仅验证 Secret，不验证 C SDK）
python main.py smoke
python main.py permit-users

# 2) 企微：C SDK 拉密文并解密（全流程硬门槛）
python main.py fetch-chat --seq 0 --limit 20

# 可选：从解密 JSON 中取 video 的 sdkfileid，验证 GetMediaData
# python main.py fetch-media --sdkfileid '...' -o /tmp/media.bin

# 3) 飞书：Token + 表 + 视频同步所需列（缺则创建）
python main.py feishu-smoke
python main.py feishu-bitable-smoke
python main.py feishu-bitable-setup-video-fields
# 仅预览将创建的列：python main.py feishu-bitable-setup-video-fields --dry-run

# 4) 端到端：先 dry-run（不写表、不更新 seq），再正式跑
python main.py sync-videos-feishu --dry-run
TZ=Asia/Shanghai python main.py sync-videos-feishu
```

**判定「跑通」**

- `fetch-chat` 输出中含 `decrypted_chat_msg`；`sync-videos-feishu` 非 `--dry-run` 执行后，多维表格在时间窗内有 **video** 时出现新行且附件列有内容（时间窗内无视频则可能 0 条新增，属正常）。

**为何 `rows_scanned` 很大而 `videos_in_window` 很小？**

- `rows_scanned` 是按 **seq 游标** 从 `start_seq` 一直扫到接口无更多数据为止的**总密文条数**，消息可能跨很多天。
- `videos_in_window` 只统计 **`msgtime` 落在「昨日 23:30～今日 23:30」（上海）闭区间内**，且 **`msgtype=video`**（以及配置了 `WECOM_VIDEO_SYNC_FILE_VIDEO_EXTS` 时的 **`msgtype=file`** 视频扩展名）的条数。因此两者数量级差很大通常是**预期行为**，不是少扫了。
- 每次跑完会多打一行 JSON：`window_msgtype_counts`，可看时间窗内各 `msgtype` 条数（若 `file` 很多而 `video` 很少，多半是用户用**文件形式发 mp4**，需在 `.env` 设置 `WECOM_VIDEO_SYNC_FILE_VIDEO_EXTS=mp4,mov,m4v` 等后再跑）。
- **同一时段、同一任务重复执行**：默认开启按企微 `msgid` 与多维表格「记录 id」列去重（`WECOM_VIDEO_SYNC_DEDUP_BY_MSGID`，飞书 `records/search`）；已存在则跳过写入与媒体下载。关闭：`WECOM_VIDEO_SYNC_DEDUP_BY_MSGID=0`。
- **私聊 vs 群聊**：存档里单聊视频通常 **无 `roomid`**；只要 **`--only-group-chat`**（或 `WECOM_VIDEO_SYNC_ONLY_GROUP_CHAT=1`）即可不写私聊，只保留群聊。只关心某一个群时再加 **`--filter-room-id`**。
- **仅外部群（腾讯定义）**：加 **`--only-external-group-chat`**（或 `WECOM_VIDEO_SYNC_ONLY_EXTERNAL_GROUP_CHAT=1`）后，仅保留 `externalcontact/groupchat/get` 可识别的外部群消息。
- **群名手工兜底**：可在 `WECOM_ROOM_NAME_MAP_FILE` 指向的文件维护 `roomid<TAB>群名`，当接口无法反查群名时使用该映射（模板：`config/room_name_map.example.tsv` → 本地复制为 `config/room_name_map.tsv`，后者已 `.gitignore`）。
- **发送人手工兜底**：可在 `WECOM_SENDER_NAME_MAP_FILE` 指向的文件维护 `sender_id<TAB>昵称`，当解密体与接口都拿不到稳定名称时使用该映射（模板：`config/sender_name_map.example.tsv` → 本地复制为 `config/sender_name_map.tsv`）。
- **`--max-videos` 陷阱**：一次任务里若加了 `--max-videos N`，只会写入前 N 条，但 **seq 游标仍会推进到本次扫描末尾**，时间窗内**剩余未写入的视频不会自动补写**。需要去掉 `--max-videos` 并从较早 **`--sync-start-seq`** 或新 **state 文件** 重扫同一段时间才能补全（已写入的仍会因去重跳过）。
- **seq 状态**默认写入项目目录 `.wecom_video_sync_state.json`；生产建议在 `.env` 设置 `WECOM_VIDEO_SYNC_STATE` 为绝对路径，避免 `cron` 工作目录不一致。更多调试环境变量见 `.env.example`（如 `WECOM_VIDEO_SYNC_DEBUG`、`--sync-start-seq` / `WECOM_VIDEO_SYNC_START_SEQ`）。
- **开发防漏数**：测试阶段建议加 `--no-save-state`（或 `WECOM_VIDEO_SYNC_NO_SAVE_STATE=1`）避免试跑推进游标；若要推进，默认开启严格模式（`WECOM_VIDEO_SYNC_STRICT_STATE_UPDATE=1`），当写入失败或 `--max-videos` 截断时不会更新 seq。

**与「接收事件服务器」的关系**

回调 URL（`run_callback_server.sh` + `nginx`）用于企微后台「接收事件」联调，与 **`sync-videos-feishu` 拉存档** 可并行部署，但不是同一套命令；全流程以 **C SDK 拉数 + `sync-videos-feishu`** 为主链路。

**在 Cursor / 本地 Agent 里代跑外网命令失败时**

若出现对 `qyapi.weixin.qq.com` 的代理 **CONNECT 403** 或 DNS 失败，多半是执行环境注入了 `HTTP_PROXY`/`HTTPS_PROXY`（如指向 `127.0.0.1`），与你在 **SSH 到服务器后的终端** 不一致。**以服务器上 SSH 会话的执行结果为准**；必要时在该环境中 `unset` 上述代理，或对 `qyapi.weixin.qq.com`、`open.feishu.cn` 等配置 `NO_PROXY`。

## 推送到 GitHub

在 GitHub 新建空仓库：`https://github.com/IXYTYXI/get_qiwei_message`（不要勾选自动添加 README，避免首次推送冲突）。

在本机项目根目录执行：

```bash
chmod +x scripts/push_to_github.sh
./scripts/push_to_github.sh
```

或手动：

```bash
git init -b main
git add -A
git commit -m "Initial commit: WeCom msgaudit HTTP client skeleton"
git remote add origin https://github.com/IXYTYXI/get_qiwei_message.git
git push -u origin main
```

服务器上：

```bash
git clone https://github.com/IXYTYXI/get_qiwei_message.git
cd get_qiwei_message
python3 -m venv .venv && source .venv/bin/activate && pip install -r requirements.txt
```

## 测试

纯逻辑单元测试（不联网、不依赖企微/飞书凭据，SMTP 用 mock）位于 `tests/`，覆盖邮件告警配置解析与发送、死信重试上限与放弃、失败告警触发矩阵、时间窗与 msgtime 归一化等：

```bash
.venv/bin/python -m unittest discover -s tests -t .
```

验证邮件告警通道是否配置正确（读取 `.env` 的 `ALERT_*`，发一封测试邮件到收件人）：

```bash
python main.py test-alert
```

## 环境

- Python 3.10+
- Linux 服务器（与后续 C SDK 架构一致，如 x86_64 或 arm64）

## 配置

```bash
cd /path/to/get_qiwei_message
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
# 编辑 .env 填入 WECOM_CORP_ID、WECOM_MSGAUDIT_SECRET
# 使用 conda 的 program 环境时：conda activate program && pip install -r requirements.txt
```

会话内容存档后台「接收事件服务器」URL 示例：`https://api.lab.yc345.tv/wechat`（与后台 Token、EncodingAESKey 一致的环境变量见 `.env.example`）。

```bash
# 项目根 .env 中配置 WECOM_CALLBACK_TOKEN、WECOM_CALLBACK_ENCODING_AES_KEY、WECOM_CORP_ID
.venv/bin/python scripts/check_callback_env.py
chmod +x scripts/run_callback_server.sh scripts/install_callback_systemd.sh
./scripts/run_callback_server.sh
# 或安装为 systemd（需 root，会 restart 服务）：
# sudo ./scripts/install_callback_systemd.sh
# sudo ./scripts/install_callback_systemd.sh --dry-run   # 仅打印生成的 unit 内容
# nginx（api.lab）：推荐拆文件布局见 deploy/nginx-api-lab/（common-ssl + locations.d）；上线后 sudo nginx -t && sudo nginx -s reload
# 企业微信后台填 URL: https://api.lab.yc345.tv/wechat
```

如果企业微信会话存档暂未开通，可先填写飞书配置，单独联调文档侧：

```bash
# 飞书自建应用凭证
FEISHU_APP_ID=cli_xxx
FEISHU_APP_SECRET=xxx

# 可选：文档默认创建目录（文件夹 token）
# FEISHU_DOCS_FOLDER_TOKEN=fldcxxxxxxxx

# 可选：多维表格默认 app_token/table_id（也可在命令行传）
# FEISHU_BITABLE_APP_TOKEN=appxxxxxxxx
# FEISHU_BITABLE_TABLE_ID=tblxxxxxxxx
```

## 联调命令

```bash
# 仅验证 Secret：能换到 access_token
python main.py smoke

# 验证会话存档权限：拉取「开启存档成员」列表（需已购买并开通）
python main.py permit-users
# python main.py permit-users --type 1

# 文档 91774 同页：按 robot_id 查机器人名称与创建者（HTTPS）
python main.py robot-info --robot-id wbxxxxxxxxxxxxxxxxxxxxxxxx

# Linux：解压官方 C SDK 后设置 WECOM_FINANCE_SDK_SO、私钥 PEM 路径，再拉取并解密会话
python main.py fetch-chat --seq 0 --limit 20

# 将解密消息里的 sdkfileid 对应媒体拉取到本地文件
python main.py fetch-media --sdkfileid '...' -o /tmp/media.bin

# 仅验证飞书 tenant_access_token（不依赖企业微信）
python main.py feishu-smoke

# 创建飞书新版文档（docx），用于先行打通飞书侧
python main.py feishu-create-doc --doc-title "会话存档同步草稿"
# 或指定目录（优先级高于 .env 的 FEISHU_DOCS_FOLDER_TOKEN）
# python main.py feishu-create-doc --doc-title "会话存档同步草稿" --doc-folder-token fldcxxxxxxxx

# 列出多维表格的数据表（验证 app_token 与权限）
python main.py feishu-bitable-smoke --bitable-app-token appxxxxxxxx
# 或先在 .env 设置 FEISHU_BITABLE_APP_TOKEN 后直接执行：
# python main.py feishu-bitable-smoke

# 在同一多维表格下新建一张数据表（sheet），终端会打印 table_id，供 FEISHU_BITABLE_TABLE_ID 或 --bitable-table-id
# python main.py feishu-bitable-create-table --bitable-new-table-name "视频同步 2026-05-07~05-09"

# 列出某个数据表字段
python main.py feishu-bitable-fields --bitable-app-token appxxxxxxxx --bitable-table-id tblxxxxxxxx

# 列出记录（复用 --limit，最大 500）
python main.py feishu-bitable-list-records --bitable-app-token appxxxxxxxx --bitable-table-id tblxxxxxxxx --limit 20

# 新增记录（字段 JSON 需符合目标列类型）
python main.py feishu-bitable-add-record \
  --bitable-app-token appxxxxxxxx \
  --bitable-table-id tblxxxxxxxx \
  --record-fields-json '{"会话ID":"msg_001","消息类型":"text","内容":"联调写入"}'

# 看「视频同步」将要写入飞书的字段（与 create_record 一致，不写库、不推进 seq）：
# python main.py sync-videos-feishu --dry-run --print-bitable-fields
# 只实际写入 1 条到多维表格（慎用，同窗其余条需再去掉 --max-videos 全量补写）：
# python main.py sync-videos-feishu --max-videos 1

`sync-videos-feishu` 写入多维表格时（默认列名，可用 `FEISHU_COL_*` 覆盖）：

| 列名（默认） | 含义与来源 |
| --- | --- |
| 发送时间 | 解密消息 `msgtime`，ISO 8601（上海时区） |
| 发送人 | 解密体昵称优先；否则 `user/get` 或 `externalcontact/get` 补全 |
| 发送者id | 解密体 `from`；列名默认「发送者id」。表无此列时可在 `.env` 写 `FEISHU_COL_SENDER_ID=`（空值）跳过写入，或先跑 `feishu-bitable-setup-video-fields` 建列 |
| 记录id | 企微 `msgid` |
| 群聊id / 群聊名称 | 解密体 `roomid` / 群名；群名可经 `groupchat/get` 补（内部群） |
| 视频文件 | 附件列：`GetMediaData` 拉取后上传得到的 `file_token` |
| 备注 | 可选列 `FEISHU_COL_NOTE`：上传失败等说明 |

**首列「文本」改为「序号」**（推荐）：飞书多维表格里若首列是默认的「文本」主字段、程序又未写入该列，首列会一直是空的。可在表中新增 **自动编号**（界面常显示为「序号」一类字段），再把它设为 **首列/标题字段**，或删除、停用原来的「文本」列（具体操作以飞书当前文档为准，例如 [多维表格字段说明](https://open.feishu.cn/document/ukTMukTMukTM/uUDN04SN0QjL1QDN/bitable/overview)）。**自动编号由飞书生成分配，`sync-videos-feishu` 不会在请求里传这一列**，与现有写入字段互不冲突。

# 为「视频同步」自动创建/补齐多维表格列（字段名与 .env 中 FEISHU_COL_* 一致，见 .env.example）
python main.py feishu-bitable-setup-video-fields
# python main.py feishu-bitable-setup-video-fields --dry-run

# 清空当前数据表全部记录：先预览条数，确认后再加 --confirm-delete-all-records（不可恢复）
python main.py feishu-bitable-clear-all-records
# python main.py feishu-bitable-clear-all-records --confirm-delete-all-records

# 按时间窗同步视频消息到多维表格（先 --dry-run；正式跑建议固定 TZ）
python main.py sync-videos-feishu --dry-run
# TZ=Asia/Shanghai python main.py sync-videos-feishu
# 指定时间窗 + 仅某群（与解密 JSON 的 roomid 一致）+ 列含「发送者 id」见 .env.example（WECOM_VIDEO_SYNC_WINDOW_*、WECOM_VIDEO_SYNC_ROOM_ID、FEISHU_COL_SENDER_ID）
# python main.py sync-videos-feishu --dry-run --window-start '2026-05-01T00:00:00' --window-end '2026-05-07T23:59:59' --filter-room-id 'wrxxxx'
# 可选：--state-file /path/to/state.json、--max-batches 200、--sync-start-seq N（见 main.py --help）
```

> 注意：调用多维表格 API 前，请在飞书应用权限里至少开启 `bitable:app`（或更细粒度的 `base:table:read` / `base:record:create` 等），并确保该应用对目标多维表格有访问权限。若需解析客户昵称，`sync-videos-feishu` 可能调用 `externalcontact/get`，请为应用开通对应客户联系权限（见 `wecom_msgaudit/video_feishu_sync.py` 顶部说明）。

## 存档与 C SDK（管理后台）

1. 在管理后台配置 **可信 IP**、**消息加密 RSA 公钥**，并保管好 **私钥**。
2. 下载官方 **C SDK**，解压后在 `.env` 配置 `WECOM_FINANCE_SDK_SO` 与 `WECOM_RSA_PRIVATE_KEY_PATH`。
3. 业务侧由 `fetch-chat` / `fetch-media` 与 `sync-videos-feishu` 消费解密后的 JSON（如 `msgtype: video`）。

## 定时任务示例

```cron
# 每日固定时刻同步视频到飞书（示例 23:30；需与 sync 时间窗一致，建议 TZ=Asia/Shanghai）
30 23 * * * cd /path/to/get_qiwei_message && set -a && . ./.env && set +a && \
  TZ=Asia/Shanghai .venv/bin/python main.py sync-videos-feishu >>/var/log/wecom_video_sync.log 2>&1
```

（仅监控存档成员列表时可保留 `permit-users` 任务；**seq 游标**由 `sync-videos-feishu` 写入 `WECOM_VIDEO_SYNC_STATE` 或默认 `.wecom_video_sync_state.json`。）

### systemd：每日 07:00（上海）同步「昨天 07:00～今天 07:00」

需求：**每天上午 07:00（Asia/Shanghai）** 拉取 **昨天 07:00 至今天 07:00** 闭区间内的视频，写入当前 `.env` 指向的飞书表；**会更新 seq 状态**（勿加 `--no-save-state`）。

**推荐（自动填本机仓库路径）**：在项目根目录执行

```bash
sudo ./scripts/install-wecom-video-sync-systemd.sh
sudo systemctl enable --now wecom-video-sync-feishu.timer
systemctl list-timers wecom-video-sync-feishu.timer
sudo systemctl start wecom-video-sync-feishu.service
journalctl -u wecom-video-sync-feishu.service -n 80 --no-pager
```

安装脚本会根据当前仓库路径生成 `/etc/systemd/system/wecom-video-sync-feishu.service`（由 `deploy/systemd/wecom-video-sync-feishu.service.in` 替换 `@INSTALL_ROOT@`）。

**手动安装**：若路径固定为 `/data/vonjan/program/wechat_qiye/get_qiwei_message`，也可直接 `sudo cp deploy/systemd/wecom-video-sync-feishu.{service,timer} /etc/systemd/system/` 后 `systemctl daemon-reload`、`enable --now` timer。

**定时说明**：`timer` 使用 **`OnCalendar=*-*-* 23:00:00 UTC`**（中国无夏令时，等价于上海 **当日 07:00**），避免旧版 systemd 不支持 `OnCalendar` 里写 `Asia/Shanghai`。业务时间窗由 `scripts/wecom_video_sync_daily.sh` 计算（默认 **07:00**，可用 `WECOM_VIDEO_SYNC_SCHED_HOUR` 覆盖）。

**边界说明**：闭区间 `[昨天 07:00, 今天 07:00]` 与次日任务在「今天 07:00」整点可能重叠一条消息；默认 **`msgid` 去重**可避免飞书重复行。
