-- 018: cron 智能体归属 + 执行体分级 + 结果交付与反应 + 兜底升级
--
-- 背景：010 建了 cron_jobs（profile 列 = 归属），017 补了运行态与租约。
-- 本批（docs/design/scheduling.md §二 / §三 / §十 / §十一）需要：
--   1) 归属审计区分「由谁创建」（created_by）与「以谁的身份执行」（owner）——§三 3.3
--   2) 执行体分级显式声明：参与程度 + 智能体接管环节 + 交接物格式 ——§二 2.2
--   3) 结果投递目标 / 反应策略 / 唤醒频率上限 ——§十 / §十一 11.1
--   4) 达上限后的升级状态（需人工介入、自主通道关闭）——§十一 11.2
--   5) 任务定义变更审计 ——§十一 11.3
--   6) 唤醒收件箱（结果作为一条消息投递给归属智能体）——§十 10.3
--
-- profile → owner 为列重命名（语义同一：归属智能体；命名与设计文档对齐，
-- 不保留别名）。SQLite ≥ 3.25 支持 RENAME COLUMN。
--
-- 与 runtime.db 的关系：本文件是「新鲜安装与测试」的权威 schema；
-- 生产 runtime.db 由 CronScheduler.ensure_schema() 自愈补齐（见 cron/scheduler.py）。

ALTER TABLE cron_jobs RENAME COLUMN profile TO owner;

ALTER TABLE cron_jobs ADD COLUMN created_by TEXT DEFAULT 'system';
ALTER TABLE cron_jobs ADD COLUMN participation TEXT NOT NULL DEFAULT 'script';
ALTER TABLE cron_jobs ADD COLUMN agent_segment TEXT;
ALTER TABLE cron_jobs ADD COLUMN handoff_format TEXT;
ALTER TABLE cron_jobs ADD COLUMN delivery_target TEXT DEFAULT 'home';
ALTER TABLE cron_jobs ADD COLUMN origin TEXT;
ALTER TABLE cron_jobs ADD COLUMN reaction TEXT NOT NULL DEFAULT 'on_failure';
ALTER TABLE cron_jobs ADD COLUMN wake_budget_per_hour INTEGER DEFAULT 6;
ALTER TABLE cron_jobs ADD COLUMN attention_required INTEGER DEFAULT 0;
ALTER TABLE cron_jobs ADD COLUMN retry_closed_at TEXT;

CREATE INDEX IF NOT EXISTS idx_cj_owner ON cron_jobs(owner);

-- 任务定义变更审计（§十一 11.3）：谁改的 / 何时 / 改了什么 / 为什么
CREATE TABLE IF NOT EXISTS cron_job_audit (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id      TEXT NOT NULL,
    changed_at  TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
    changed_by  TEXT NOT NULL,
    field       TEXT NOT NULL,
    old_value   TEXT,
    new_value   TEXT,
    reason      TEXT
);

CREATE INDEX IF NOT EXISTS idx_cja_job ON cron_job_audit(job_id);

-- 唤醒收件箱（§十 10.3）：非正常结果作为一条消息投递给归属智能体
CREATE TABLE IF NOT EXISTS cron_wake_inbox (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id          TEXT NOT NULL,
    owner           TEXT NOT NULL,
    status          TEXT NOT NULL,
    reason          TEXT,
    title           TEXT,
    body            TEXT,
    payload         TEXT,
    form            TEXT,
    degrade_reason  TEXT,
    delivery_target TEXT,
    delivery_error  TEXT,
    escalation      INTEGER DEFAULT 0,
    created_at      TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
    consumed_at     TEXT,
    consumed_by     TEXT
);

CREATE INDEX IF NOT EXISTS idx_cwi_owner ON cron_wake_inbox(owner, consumed_at);
CREATE INDEX IF NOT EXISTS idx_cwi_job ON cron_wake_inbox(job_id);
