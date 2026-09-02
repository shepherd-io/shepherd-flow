-- 013: Phase 6 — 跨 Agent 感知信号 + 能力矩阵 + 需求日志
--
-- === ALTER memories ===
-- 新增跨 Agent 感知所需字段
-- 幂等性：由 migration_runner 的 schema_version 追踪保证（每文件只执行一次）
-- SQLite 3.35+ 支持 ADD COLUMN IF NOT EXISTS，但此 Python 构建未编译该特性
ALTER TABLE memories ADD COLUMN target_agent TEXT;       -- 记忆的目标 Agent（NULL = 广播）
ALTER TABLE memories ADD COLUMN signal_type TEXT;        -- 信号类型（NULL = 普通记忆）
ALTER TABLE memories ADD COLUMN layer TEXT DEFAULT 'personal';  -- 记忆层级（personal / shared）
ALTER TABLE memories ADD COLUMN perceived_by TEXT;       -- JSON 数组，已感知的 Agent 列表

-- === ALTER profile_registry ===
ALTER TABLE profile_registry ADD COLUMN capability_domains TEXT;  -- 能力领域（JSON 数组）

-- === 新建表：context_signals ===
-- 共享感知信号 — Agent 间可订阅的事件广播
CREATE TABLE IF NOT EXISTS context_signals (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    type            TEXT NOT NULL,           -- 信号类型（e.g. 'task_complete', 'memory_created', 'alert'）
    source_profile  TEXT NOT NULL,           -- 发送方 Agent Profile ID
    target_profile  TEXT,                    -- 目标 Agent（NULL = 广播）
    summary         TEXT NOT NULL,           -- 信号摘要
    payload         TEXT,                    -- JSON 附加数据
    perceived_by    TEXT DEFAULT '[]',       -- JSON 数组，已感知的 Agent 列表
    created_at      TEXT DEFAULT (datetime('now', 'localtime'))
);

CREATE INDEX IF NOT EXISTS idx_cs_type ON context_signals(type, created_at);
CREATE INDEX IF NOT EXISTS idx_cs_target ON context_signals(target_profile, created_at);
CREATE INDEX IF NOT EXISTS idx_cs_source ON context_signals(source_profile, created_at);

-- === 新建表：capability_matrix ===
-- 能力矩阵缓存 — Agent 能力发现与路由
CREATE TABLE IF NOT EXISTS capability_matrix (
    domain      TEXT NOT NULL,               -- 能力领域（e.g. 'code_review', 'design', 'teaching'）
    profile_id  TEXT NOT NULL REFERENCES profile_registry(id),
    confidence  REAL DEFAULT 0.5,            -- 置信度（0.0 ~ 1.0）
    source      TEXT NOT NULL DEFAULT 'manual',  -- 来源（manual / auto_discover / learned）
    PRIMARY KEY (domain, profile_id)
);

CREATE INDEX IF NOT EXISTS idx_cm_domain ON capability_matrix(domain, confidence DESC);

-- === 新建表：requirement_logs ===
-- 需求日志 — 需求提出到交付的完整追踪
CREATE TABLE IF NOT EXISTS requirement_logs (
    id              TEXT PRIMARY KEY,
    title           TEXT NOT NULL,
    requester       TEXT,                    -- 提出者（user_id 或 profile_id）
    assignee_engine TEXT,                    -- 承接引擎（Agent Profile ID）
    status          TEXT DEFAULT 'open',     -- open / in_progress / done / closed
    kanban_card_id  TEXT,                    -- 关联看板卡片 ID
    created_at      TEXT DEFAULT (datetime('now', 'localtime')),
    updated_at      TEXT DEFAULT (datetime('now', 'localtime'))
);

CREATE INDEX IF NOT EXISTS idx_rl_status ON requirement_logs(status);
CREATE INDEX IF NOT EXISTS idx_rl_assignee ON requirement_logs(assignee_engine, status);

-- === 新建表：process_executions ===
-- 流程执行记录 — 追踪 ProcessEngine 执行实例
CREATE TABLE IF NOT EXISTS process_executions (
    id              TEXT PRIMARY KEY,
    profile_id      TEXT NOT NULL,
    template_name   TEXT,                    -- 流程模板名称
    status          TEXT DEFAULT 'running',  -- running / paused / completed / failed
    current_step    TEXT,                    -- 当前执行步骤
    instance_data   TEXT,                    -- JSON 序列化的 ProcessInstance
    error           TEXT,
    started_at      TEXT DEFAULT (datetime('now', 'localtime')),
    completed_at    TEXT,
    requirement_id  TEXT REFERENCES requirement_logs(id)  -- 关联需求（Phase 6 新增）
);

CREATE INDEX IF NOT EXISTS idx_pe_profile ON process_executions(profile_id, status);
CREATE INDEX IF NOT EXISTS idx_pe_requirement ON process_executions(requirement_id);
