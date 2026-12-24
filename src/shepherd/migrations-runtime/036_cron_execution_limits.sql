-- 036: 执行额度与续期批准记录 —— cron 执行上限的 human-approved 续期（#120）
-- Execution limits and renewal grants: human-approved extensions / persistent schedules.
--
-- carrier-db: runtime
--
-- requires-table: cron_jobs
--
-- 载体 · Carrier: 本文件的 DDL 只挂在**运行时库**（`runtime.db`）的 cron 表上，
-- 不属于 `memory.db`（迁移账本库）也不属于 `flow.db`。Runtime carrier only.
--
-- 背景 · Why:
--   bounded 是默认（create 必给 max_runs）。运营需要「可预测地继续已批准的工作，
--   而不是重建任务」：持久排班 / 追加 max_runs 必须**人类批准**，带批准记录
--   （审批 ID / 审批人 / 理由 / review 日期 / 撤销）。
--   - `cron_jobs.base_max_runs`      创建时的 bounded 上限（撤销时据此重算）
--   - `cron_jobs.stop_reason`        停止原因：max_runs_exhausted / grant_revoked
--   - `cron_jobs.exhaustion_notified_at`  耗尽前通知已发（只提醒一次）
--   - `cron_grants`                 一次续期 = 一行批准记录（幂等键 job_id + request_id）
--
-- 运行时自愈 · Runtime self-heal: `runtime.db` 不在启动时跑 `MigrationRunner`；
-- `cron/storage.py::ensure_schema()`（`_CRON_GRANTS_DDL` + `_ADDED_JOB_COLUMNS`
-- + `base_max_runs` 回填）是同一份 schema 的运行时副本（幂等建表 / 补列 / 回填）。
-- 本文件是可审阅契约与 repair 基线（可重放，幂等）。
--
-- Design: docs/design/scheduling.md §9.1

ALTER TABLE cron_jobs ADD COLUMN base_max_runs INTEGER;
ALTER TABLE cron_jobs ADD COLUMN stop_reason TEXT;
ALTER TABLE cron_jobs ADD COLUMN exhaustion_notified_at TEXT;

UPDATE cron_jobs SET base_max_runs = max_runs
 WHERE base_max_runs IS NULL AND max_runs IS NOT NULL;

CREATE TABLE IF NOT EXISTS cron_grants (
    id                TEXT PRIMARY KEY,
    job_id            TEXT NOT NULL,
    request_id        TEXT NOT NULL,
    kind              TEXT NOT NULL,                 -- extend | persistent
    approval_action   TEXT NOT NULL DEFAULT 'cron.renew',
    approval_id       TEXT NOT NULL DEFAULT '',
    previous_max_runs INTEGER,
    added_runs        INTEGER,
    new_max_runs      INTEGER,
    review_days       INTEGER,
    review_at         TEXT,
    requested_by      TEXT NOT NULL DEFAULT '',
    requested_reason  TEXT NOT NULL DEFAULT '',
    approved_by       TEXT NOT NULL DEFAULT '',
    approved_by_name  TEXT NOT NULL DEFAULT '',
    approved_at       TEXT,
    status            TEXT NOT NULL DEFAULT 'pending',  -- pending|active|denied|timeout|revoked
    revoked_at        TEXT,
    revoked_by        TEXT,
    revoke_reason     TEXT,
    created_at        TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
    updated_at        TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
    UNIQUE (job_id, request_id)
);

CREATE INDEX IF NOT EXISTS idx_cg_job ON cron_grants(job_id);
CREATE INDEX IF NOT EXISTS idx_cg_approval ON cron_grants(approval_id);
