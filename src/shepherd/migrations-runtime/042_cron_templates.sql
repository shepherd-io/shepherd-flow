-- 042: 可移植 cron 模板 —— 提案表 + 应用记录表（#124）
-- Portable cron templates: proposals (batch-distributed, not yet adopted) and
-- application records (what this install actually adopted).
--
-- carrier-db: runtime
--
-- requires-table: cron_jobs
--
-- 载体 · Carrier: 本文件的 DDL 只挂在**运行时库**（`runtime.db`）的 cron 表上，
-- 不属于 `memory.db`（迁移账本库）也不属于 `flow.db`。Runtime carrier only.
--
-- 背景 · Why:
--   跨安装 / 跨 profile 迁移周期任务需要两件独立的事：
--   ① 批量分发**提案**（只登记「建议接管」，不建任务、不触发调度）；
--   ② 本机显式**接管**（adopt）后的应用记录（(= 模板, 修订, 归属) 唯一键，
--      支撑幂等 / 孤儿检测 / 新修订冲突）。
--   提案与任务彻底分表：adopt 之前 `cron_jobs` 一行都不多。
--
-- 表 · Tables:
--   · cron_template_proposals   —— 提案（`proposed` / `adopted`），
--      唯一 `(batch_id, template_id, revision, recipient_owner)`；
--      重发同一 bundle 同 batch ⇒ 幂等不增行；索引 `idx_ctp_owner`。
--   · cron_template_applications —— 本机接管记录（`pending` / `active` /
--      `orphaned` / `superseded`），唯一 `(template_id, revision, owner)`；
--      索引 `idx_cta_owner`、`idx_cta_job`。
--
-- 约束 · Constraints:
--   · 两处唯一键都在表级 `UNIQUE (...)` —— 幂等由数据库约束兜底，不靠先查后写。
--   · `cron_template_applications.job_id` 可空只为 `pending` 占位（创建失败即删行）。
--
-- 运行时自愈 · Runtime self-heal: `runtime.db` 启动不跑 `MigrationRunner`；
-- `cron/storage.py::ensure_schema()`（`_CRON_TEMPLATE_PROPOSALS_DDL` /
-- `_CRON_TEMPLATE_APPLICATIONS_DDL` + `_CRON_INDEXES`）是同一份 schema 的
-- 运行时副本（幂等）。本文件是可审阅契约与 repair 基线（可重放，幂等）。
--
-- 旧数据兼容 · Legacy: 纯增量（两张新表 + 三个索引）；无 ALTER、无 UPDATE、
-- 无回填、无 CHECK。老 runtime.db 首次使用补出两张空表 ⇒ 既有行为零变化。

CREATE TABLE IF NOT EXISTS cron_template_proposals (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id         TEXT NOT NULL,
    template_id      TEXT NOT NULL,
    revision         TEXT NOT NULL,
    definition_json  TEXT NOT NULL,
    recipient_owner  TEXT NOT NULL,
    status           TEXT NOT NULL DEFAULT 'proposed',
    proposed_by      TEXT NOT NULL DEFAULT '',
    proposed_at      TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
    resolved_at      TEXT,
    resolved_job_id  TEXT,
    note             TEXT,
    UNIQUE (batch_id, template_id, revision, recipient_owner)
);

CREATE TABLE IF NOT EXISTS cron_template_applications (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    template_id      TEXT NOT NULL,
    revision         TEXT NOT NULL,
    owner            TEXT NOT NULL,
    job_id           TEXT,
    status           TEXT NOT NULL,
    applied_by       TEXT NOT NULL DEFAULT '',
    applied_at       TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
    source_batch_id  TEXT,
    UNIQUE (template_id, revision, owner)
);

CREATE INDEX IF NOT EXISTS idx_ctp_owner ON cron_template_proposals(recipient_owner, status, id);
CREATE INDEX IF NOT EXISTS idx_cta_owner ON cron_template_applications(owner, status);
CREATE INDEX IF NOT EXISTS idx_cta_job ON cron_template_applications(job_id);
