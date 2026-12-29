-- ============================================================================
-- 周老师铁粉积分系统 - PostgreSQL 核心表结构 (v1.0)
-- 兼容版本: PostgreSQL 12+ (兼容临时库 PG 17 及火山引擎等各主流云厂商 RDS PostgreSQL 12~17)
-- 时区约定: 所有 TIMESTAMPTZ 统一以 UTC 存储、Asia/Shanghai 结算自然日 (biz_date)
-- ============================================================================

BEGIN;

-- 通用 updated_at 自动更新触发器函数
CREATE OR REPLACE FUNCTION set_updated_at()
RETURNS TRIGGER AS $$
BEGIN
    NEW.updated_at = NOW();
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

-- ============================================================================
-- 1. 同步游标表 (替代本地 .json 状态文件，云端迁移不丢进度)
-- ============================================================================
CREATE TABLE IF NOT EXISTS sync_cursors (
    cursor_name     TEXT PRIMARY KEY,               -- 如 'wecom_chatdata_seq', 'feishu_audit_poll'
    seq_value       BIGINT NOT NULL DEFAULT 0,      -- 企微会话存档 seq 游标
    cursor_ts       TIMESTAMPTZ,                    -- 时间戳游标（如飞书多维表格最后修改时间轮询）
    extra           JSONB NOT NULL DEFAULT '{}'::jsonb,
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

DROP TRIGGER IF EXISTS trg_sync_cursors_updated_at ON sync_cursors;
CREATE TRIGGER trg_sync_cursors_updated_at
BEFORE UPDATE ON sync_cursors
FOR EACH ROW EXECUTE FUNCTION set_updated_at();

-- ============================================================================
-- 2. 接入微信群配置表
-- ============================================================================
CREATE TABLE IF NOT EXISTS wecom_rooms (
    room_id             TEXT PRIMARY KEY,           -- 企微群 chat_id / roomid (如 wrcJImbgAA...)
    room_name           TEXT NOT NULL DEFAULT '',   -- 群名称
    room_type           TEXT NOT NULL DEFAULT 'general'
                        CHECK (room_type IN ('shuoti', 'meiriyishi', 'general')),
                        -- shuoti: 说题打卡群 | meiriyishi: 每日一识(年级群) | general: 综合/两类皆可
    grade_hint          TEXT NOT NULL DEFAULT '',   -- 群自带年级属性（如 '三年级'，辅助补全家长年级）
    is_active           BOOLEAN NOT NULL DEFAULT TRUE,
    feishu_record_id    TEXT UNIQUE,                -- 对应飞书配置表行 ID（可选）
    extra               JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

DROP TRIGGER IF EXISTS trg_wecom_rooms_updated_at ON wecom_rooms;
CREATE TRIGGER trg_wecom_rooms_updated_at
BEFORE UPDATE ON wecom_rooms
FOR EACH ROW EXECUTE FUNCTION set_updated_at();

-- ============================================================================
-- 3. 直播场次表 & 直播观看时长核验名单表
-- ============================================================================
CREATE TABLE IF NOT EXISTS live_sessions (
    id                  BIGSERIAL PRIMARY KEY,
    session_code        TEXT NOT NULL UNIQUE,       -- 场次唯一编码，如 '2026-12-16-PM19'
    session_title       TEXT NOT NULL,              -- 场次名称
    live_date           DATE NOT NULL,              -- 直播归属日期
    window_start        TIMESTAMPTZ,                -- 允许打卡起始时间
    window_end          TIMESTAMPTZ,                -- 允许打卡截止时间
    min_watch_minutes   INT NOT NULL DEFAULT 30,    -- 有效观看时长门槛（默认 30 分钟）
    is_active           BOOLEAN NOT NULL DEFAULT TRUE,
    feishu_record_id    TEXT UNIQUE,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

DROP TRIGGER IF EXISTS trg_live_sessions_updated_at ON live_sessions;
CREATE TRIGGER trg_live_sessions_updated_at
BEFORE UPDATE ON live_sessions
FOR EACH ROW EXECUTE FUNCTION set_updated_at();

-- ============================================================================
-- 4. 活动模板与匹配规则配置表（同步自飞书多维表格配置页）
-- ============================================================================
CREATE TABLE IF NOT EXISTS activity_templates (
    id                      BIGSERIAL PRIMARY KEY,
    action_type             TEXT NOT NULL
                            CHECK (action_type IN ('shuoti', 'meiriyishi', 'live_share', 'live_review')),
                            -- shuoti: 说题打卡(10分) | meiriyishi: 每日一识(5分)
                            -- live_share: 直播分享(10分) | live_review: 直播心得/笔记/好评(15分)
    title                   TEXT NOT NULL DEFAULT '',
    applicable_room_types   TEXT[] NOT NULL DEFAULT ARRAY['shuoti', 'meiriyishi', 'general'],
    valid_date_start        DATE,                   -- 适用开始日期（NULL 表示不限）
    valid_date_end          DATE,                   -- 适用结束日期（NULL 表示不限）
    episode_tag             TEXT NOT NULL DEFAULT '', -- 期次/第x天标识
    live_session_id         BIGINT REFERENCES live_sessions(id) ON DELETE SET NULL,
    template_text           TEXT NOT NULL,          -- 标准打卡模板原文
    keywords                TEXT[] NOT NULL DEFAULT '{}', -- 辅助关键词（适用于直播心得/好评）
    min_match_chars         INT NOT NULL DEFAULT 5 CHECK (min_match_chars >= 1), -- 连续相同汉字阈值 x
    points_value            INT NOT NULL CHECK (points_value >= 0),              -- 单次有效分值
    dedup_scope             TEXT NOT NULL DEFAULT 'daily'
                            CHECK (dedup_scope IN ('daily', 'live_session', 'per_video', 'per_message')),
                            -- daily: 家长+动作+自然日最多1次
                            -- live_session: 家长+动作+直播场次最多1次
                            -- per_video: 按有效视频个数统计（说题打卡：发几个视频算几次）
                            -- per_message: 每条有效消息单独计分
    require_media           BOOLEAN NOT NULL DEFAULT FALSE, -- 是否强制要求附带图片/视频
    is_active               BOOLEAN NOT NULL DEFAULT TRUE,
    feishu_record_id        TEXT UNIQUE,            -- 飞书多维表格《模板配置表》record_id
    created_at              TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at              TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_activity_templates_lookup
    ON activity_templates (action_type, is_active, valid_date_start, valid_date_end);

DROP TRIGGER IF EXISTS trg_activity_templates_updated_at ON activity_templates;
CREATE TRIGGER trg_activity_templates_updated_at
BEFORE UPDATE ON activity_templates
FOR EACH ROW EXECUTE FUNCTION set_updated_at();

-- ============================================================================
-- 5. 家长主档与积分汇总表（一人一行，对应飞书《家长积分汇总表》）
-- ============================================================================
CREATE TABLE IF NOT EXISTS parents (
    parent_id                   TEXT PRIMARY KEY,   -- 企微跨群唯一 ID (wm... / wo...)
    wx_nickname                 TEXT NOT NULL DEFAULT '',   -- 最新微信昵称（仅用于展示）
    group_nicknames             JSONB NOT NULL DEFAULT '{}'::jsonb, -- {room_id: "群内昵称"}
    nickname_history            TEXT[] NOT NULL DEFAULT '{}',       -- 历史曾用昵称列表
    student_name                TEXT NOT NULL DEFAULT '',   -- 学生姓名
    grade                       TEXT NOT NULL DEFAULT '',   -- 年级
    joined_room_ids             TEXT[] NOT NULL DEFAULT '{}',
    joined_room_names           TEXT[] NOT NULL DEFAULT '{}',

    -- 分项有效次数与累计积分（由重算服务在事务内统一刷新）
    shuoti_count                INT NOT NULL DEFAULT 0,
    shuoti_points               INT NOT NULL DEFAULT 0,
    meiriyishi_count            INT NOT NULL DEFAULT 0,
    meiriyishi_points           INT NOT NULL DEFAULT 0,
    live_share_count            INT NOT NULL DEFAULT 0,
    live_share_points           INT NOT NULL DEFAULT 0,
    live_review_count           INT NOT NULL DEFAULT 0,
    live_review_points          INT NOT NULL DEFAULT 0,

    -- 周期汇总积分（同时维护当日、本周、本月、累计总积分）
    today_points                INT NOT NULL DEFAULT 0,
    week_points                 INT NOT NULL DEFAULT 0,
    month_points                INT NOT NULL DEFAULT 0,
    total_points                INT NOT NULL DEFAULT 0,
    points_source_summary       TEXT NOT NULL DEFAULT '',   -- 可读积分来源汇总文本
    last_checkin_at             TIMESTAMPTZ,

    -- 飞书多维表格《家长积分汇总表》映射（用于双向关联绑定）
    feishu_summary_record_id    TEXT UNIQUE,                -- recXXXXXX
    feishu_need_sync            BOOLEAN NOT NULL DEFAULT TRUE,
    feishu_synced_at            TIMESTAMPTZ,

    created_at                  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at                  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_parents_feishu_sync
    ON parents (feishu_need_sync) WHERE feishu_need_sync = TRUE;
CREATE INDEX IF NOT EXISTS idx_parents_total_points
    ON parents (total_points DESC, month_points DESC);

DROP TRIGGER IF EXISTS trg_parents_updated_at ON parents;
CREATE TRIGGER trg_parents_updated_at
BEFORE UPDATE ON parents
FOR EACH ROW EXECUTE FUNCTION set_updated_at();

-- ============================================================================
-- 5b. 分群家长积分汇总表（一客一群一行，仅统计家长在该群获得的积分，对应飞书《分群家长积分榜》）
-- ============================================================================
CREATE TABLE IF NOT EXISTS parent_room_points (
    parent_id                       TEXT NOT NULL REFERENCES parents(parent_id) ON DELETE CASCADE,
    room_id                         TEXT NOT NULL,
    room_name                       TEXT NOT NULL DEFAULT '',
    display_nickname                TEXT NOT NULL DEFAULT '',
    wx_nickname                     TEXT NOT NULL DEFAULT '',
    student_name                    TEXT NOT NULL DEFAULT '',
    grade                           TEXT NOT NULL DEFAULT '',

    shuoti_count                    INT NOT NULL DEFAULT 0,
    shuoti_points                   INT NOT NULL DEFAULT 0,
    meiriyishi_count                INT NOT NULL DEFAULT 0,
    meiriyishi_points               INT NOT NULL DEFAULT 0,
    live_share_count                INT NOT NULL DEFAULT 0,
    live_share_points               INT NOT NULL DEFAULT 0,
    live_review_count               INT NOT NULL DEFAULT 0,
    live_review_points              INT NOT NULL DEFAULT 0,

    today_points                    INT NOT NULL DEFAULT 0,
    week_points                     INT NOT NULL DEFAULT 0,
    month_points                    INT NOT NULL DEFAULT 0,
    total_points                    INT NOT NULL DEFAULT 0,
    points_source_summary           TEXT NOT NULL DEFAULT '',
    last_checkin_at                 TIMESTAMPTZ,

    feishu_room_summary_record_id   TEXT UNIQUE,
    feishu_need_sync                BOOLEAN NOT NULL DEFAULT TRUE,
    feishu_synced_at                TIMESTAMPTZ,

    created_at                      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at                      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (parent_id, room_id)
);

CREATE INDEX IF NOT EXISTS idx_parent_room_points_feishu_sync
    ON parent_room_points (feishu_need_sync) WHERE feishu_need_sync = TRUE;
CREATE INDEX IF NOT EXISTS idx_parent_room_points_room_rank
    ON parent_room_points (room_id, total_points DESC, week_points DESC);

DROP TRIGGER IF EXISTS trg_parent_room_points_updated_at ON parent_room_points;
CREATE TRIGGER trg_parent_room_points_updated_at
BEFORE UPDATE ON parent_room_points
FOR EACH ROW EXECUTE FUNCTION set_updated_at();

-- 直播观看时长核验明细（依赖 live_sessions 与 parents）
CREATE TABLE IF NOT EXISTS live_watch_records (
    id                  BIGSERIAL PRIMARY KEY,
    live_session_id     BIGINT NOT NULL REFERENCES live_sessions(id) ON DELETE CASCADE,
    parent_id           TEXT NOT NULL REFERENCES parents(parent_id) ON DELETE CASCADE,
    watch_minutes       NUMERIC(8,2) NOT NULL DEFAULT 0,
    is_qualified        BOOLEAN NOT NULL DEFAULT FALSE,
    verify_source       TEXT NOT NULL DEFAULT 'manual'
                        CHECK (verify_source IN ('manual', 'import', 'api')),
    raw_info            JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (live_session_id, parent_id)
);

DROP TRIGGER IF EXISTS trg_live_watch_records_updated_at ON live_watch_records;
CREATE TRIGGER trg_live_watch_records_updated_at
BEFORE UPDATE ON live_watch_records
FOR EACH ROW EXECUTE FUNCTION set_updated_at();

-- ============================================================================
-- 6. 企微会话存档原始消息表（全量留底 + 图片/视频路径索引 + 撤回标记）
-- ============================================================================
CREATE TABLE IF NOT EXISTS raw_messages (
    msgid               TEXT PRIMARY KEY,           -- 企微全局唯一 msgid
    seq                 BIGINT NOT NULL,            -- 会话存档递增 seq
    room_id             TEXT NOT NULL,              -- 群 roomid
    room_name           TEXT NOT NULL DEFAULT '',
    sender_id           TEXT NOT NULL,              -- 发言人 ID (from)
    sender_wx_name      TEXT NOT NULL DEFAULT '',
    sender_group_nick   TEXT NOT NULL DEFAULT '',
    msg_type            TEXT NOT NULL,              -- text, image, video, file, mixed, revoke...
    msg_time            TIMESTAMPTZ NOT NULL,       -- 原始消息精确时间
    biz_date            DATE NOT NULL,              -- Asia/Shanghai 自然日
    text_content        TEXT NOT NULL DEFAULT '',   -- 提取后的纯文本内容
    media_items         JSONB NOT NULL DEFAULT '[]'::jsonb,
                        -- 结构示例: [{"sdkfileid":"...","md5":"...","ext":"jpg","size":12345,
                        --            "archive_path":"2026/12/16/xxx.jpg","oss_url":"...","feishu_file_token":"..."}]
    is_revoked          BOOLEAN NOT NULL DEFAULT FALSE,
    revoked_at          TIMESTAMPTZ,
    revoke_msgid        TEXT,                       -- 触发撤回的那条 revoke 消息 ID
    process_status      TEXT NOT NULL DEFAULT 'pending'
                        CHECK (process_status IN ('pending', 'matched', 'merged_media', 'unmatched', 'ignored')),
    raw_payload         JSONB NOT NULL DEFAULT '{}'::jsonb, -- 完整解密 JSON 原文
    created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_raw_messages_seq ON raw_messages (seq);
CREATE INDEX IF NOT EXISTS idx_raw_messages_window
    ON raw_messages (room_id, sender_id, msg_time);
CREATE INDEX IF NOT EXISTS idx_raw_messages_pending
    ON raw_messages (process_status, seq) WHERE process_status = 'pending';

DROP TRIGGER IF EXISTS trg_raw_messages_updated_at ON raw_messages;
CREATE TRIGGER trg_raw_messages_updated_at
BEFORE UPDATE ON raw_messages
FOR EACH ROW EXECUTE FUNCTION set_updated_at();

-- ============================================================================
-- 7. 积分明细表（核心底表：机器初判列 vs 人工复核列 物理隔离，彻底防覆盖）
-- ============================================================================
CREATE TABLE IF NOT EXISTS checkin_records (
    id                          BIGSERIAL PRIMARY KEY,
    summary_title               TEXT NOT NULL DEFAULT '',   -- 飞书首列可读摘要，如 '12-16 19:20｜三年级1群｜每日一识｜+5分'

    -- 家长信息快照
    parent_id                   TEXT NOT NULL REFERENCES parents(parent_id) ON DELETE RESTRICT,
    display_nickname            TEXT NOT NULL DEFAULT '',
    student_name_snapshot       TEXT NOT NULL DEFAULT '',
    grade_snapshot              TEXT NOT NULL DEFAULT '',

    -- 来源信息
    room_id                     TEXT NOT NULL,
    room_name                   TEXT NOT NULL DEFAULT '',
    biz_date                    DATE NOT NULL,              -- 归属自然日
    live_session_id             BIGINT REFERENCES live_sessions(id) ON DELETE SET NULL,
    msg_time                    TIMESTAMPTZ NOT NULL,

    -- 原始消息与关联媒体（支持同群同人短时间窗“文字+图片/视频”多条合并）
    primary_msgid               TEXT NOT NULL UNIQUE REFERENCES raw_messages(msgid) ON DELETE RESTRICT,
    related_msgids              TEXT[] NOT NULL DEFAULT '{}',
    raw_text                    TEXT NOT NULL DEFAULT '',
    media_attachments           JSONB NOT NULL DEFAULT '[]'::jsonb,

    -- [机器只写列 System-owned]：规则重跑仅更新以下字段，绝不覆盖人工列
    action_type                 TEXT NOT NULL
                                CHECK (action_type IN ('shuoti', 'meiriyishi', 'live_share', 'live_review', 'unknown')),
    activity_title              TEXT NOT NULL DEFAULT '',   -- 所属活动/场次名称（如“12-17期末直播-分享”）
    matched_template_id         BIGINT REFERENCES activity_templates(id) ON DELETE SET NULL,
    matched_template_text       TEXT NOT NULL DEFAULT '',
    matched_substring           TEXT NOT NULL DEFAULT '',   -- 匹配上的连续汉字片段
    matched_char_count          INT NOT NULL DEFAULT 0,     -- 连续相同汉字数
    auto_status                 TEXT NOT NULL
                                CHECK (auto_status IN ('valid', 'duplicate', 'pending_review', 'rejected')),
    auto_points                 INT NOT NULL DEFAULT 0,
    auto_reason                 TEXT NOT NULL DEFAULT '',   -- 未通过/待核验/重复原因说明

    -- [运营操作列 Human-owned]：仅由飞书多维表格人工复核变更触发更新
    manual_status               TEXT NOT NULL DEFAULT 'none'
                                CHECK (manual_status IN ('none', 'approved', 'rejected', 'adjusted')),
                                -- none: 未介入 | approved: 人工判定有效 | rejected: 人工驳回 | adjusted: 人工指定分值
    manual_points               INT,
    manual_reason               TEXT NOT NULL DEFAULT '',
    manual_operator_id          TEXT NOT NULL DEFAULT '',
    manual_operator_name        TEXT NOT NULL DEFAULT '',
    manual_updated_at           TIMESTAMPTZ,
    audit_history_text          TEXT NOT NULL DEFAULT '',   -- 拼接后的完整人工操作历史（回写多维表格只读展示）

    -- [最终生效计分列 Effective State]
    dedup_key                   TEXT,                       -- 去重键，如 'wmXXX|meiriyishi|2026-12-16'
    effective_status            TEXT NOT NULL
                                CHECK (effective_status IN ('valid', 'duplicate', 'pending_review', 'rejected')),
    effective_points            INT NOT NULL DEFAULT 0 CHECK (effective_points >= 0),

    -- 飞书多维表格《积分明细表》同步映射
    feishu_detail_record_id     TEXT UNIQUE,                -- recYYYYYY
    feishu_need_sync            BOOLEAN NOT NULL DEFAULT TRUE,
    feishu_synced_at            TIMESTAMPTZ,

    created_at                  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at                  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- 核心防重安全网：同一去重键在全表最多只能有 1 条最终状态为 'valid' 的生效计分记录
CREATE UNIQUE INDEX IF NOT EXISTS uq_checkin_valid_dedup_key
    ON checkin_records (dedup_key)
    WHERE effective_status = 'valid' AND dedup_key IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_checkin_parent_date
    ON checkin_records (parent_id, biz_date DESC, msg_time DESC);
CREATE INDEX IF NOT EXISTS idx_checkin_feishu_sync
    ON checkin_records (feishu_need_sync) WHERE feishu_need_sync = TRUE;
CREATE INDEX IF NOT EXISTS idx_checkin_effective_status
    ON checkin_records (effective_status, biz_date DESC);

DROP TRIGGER IF EXISTS trg_checkin_records_updated_at ON checkin_records;
CREATE TRIGGER trg_checkin_records_updated_at
BEFORE UPDATE ON checkin_records
FOR EACH ROW EXECUTE FUNCTION set_updated_at();

-- ============================================================================
-- 8. 积分变更审计日志表（只追加不删改 Append-Only，永久保存历次人工与系统操作）
-- ============================================================================
CREATE TABLE IF NOT EXISTS point_audit_logs (
    id                      BIGSERIAL PRIMARY KEY,
    checkin_id              BIGINT NOT NULL REFERENCES checkin_records(id) ON DELETE RESTRICT,
    parent_id               TEXT NOT NULL REFERENCES parents(parent_id) ON DELETE RESTRICT,
    change_source           TEXT NOT NULL
                            CHECK (change_source IN ('feishu_manual', 'wecom_revoke', 'rule_recalc', 'system_init')),
    old_effective_status    TEXT,
    new_effective_status    TEXT NOT NULL,
    old_effective_points    INT,
    new_effective_points    INT NOT NULL,
    old_manual_status       TEXT,
    new_manual_status       TEXT,
    reason                  TEXT NOT NULL DEFAULT '',
    operator_id             TEXT NOT NULL DEFAULT '',
    operator_name           TEXT NOT NULL DEFAULT '',
    extra_diff              JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at              TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_point_audit_logs_checkin
    ON point_audit_logs (checkin_id, created_at ASC);
CREATE INDEX IF NOT EXISTS idx_point_audit_logs_parent
    ON point_audit_logs (parent_id, created_at DESC);

-- 初始化默认游标行与文档已知的 4 类默认活动模板种子（幂等插入）
INSERT INTO sync_cursors (cursor_name, seq_value)
VALUES
    ('wecom_member_points_seq', 0),
    ('feishu_manual_review_poll', 0)
ON CONFLICT (cursor_name) DO NOTHING;

COMMIT;
