-- 040: 执行 / 产物 / 投递三段独立记录 —— 产物快照 + 按目标尝试 + 对账（#122）
-- Independent records for execution / artifact / delivery: artifact snapshot,
-- per-target delivery attempts and reconciliation.
--
-- carrier-db: runtime
--
-- requires-table: cron_run_log, cron_wake_inbox
--
-- 载体 · Carrier: 本文件的 DDL 只挂在**运行时库**（`runtime.db`）的 cron 表上，
-- 不属于 `memory.db`（迁移账本库）也不属于 `flow.db`。Runtime carrier only.
--
-- 背景 · Why:
--   「执行成功 / 产物已验证 / 通知已送达」是三个独立事实，旧模型只有一张
--   `cron_run_log`：``status=ok`` 既当执行结果又当交付依据，重试交付就会重跑执行。
--   本迁移把它们拆成三段：
--   - `cron_run_log` 只增列：`owner`（归属快照）、`outcome_version`（1 = 新写路径，
--     0 = 旧行/无三阶段语义）、`artifact_status` / `artifact_verified_at`、
--     `delivery_status` / `delivery_error_code` / `delivery_error_summary` /
--     `delivery_updated_at`；
--   - `cron_run_artifacts`：冻结本轮可交付的产物快照（不覆盖、重试只读它）；
--   - `cron_delivery_attempts`：每个目标每一次发送一行（`pending` / `provider_accepted`
--     / `confirmed` / `unknown` / `failed`），带稳定 `dedupe_key` + 对账字段；
--   - `cron_wake_inbox.run_id`：唤醒记录回链本轮 run（可空，旧行 NULL 不伪造）。
--
-- 列语义 · Columns:
--   · cron_run_log.owner                 —— 本轮归属快照（旧行 NULL ⇒ 读侧回退 cron_jobs.owner）
--   · cron_run_log.outcome_version       —— 0 旧行（读成 legacy=true）／1 新写路径
--   · cron_run_log.artifact_status       —— not_applicable / pending / verified / failed
--   · cron_run_log.delivery_status       —— not_applicable / pending / provider_accepted /
--                                           confirmed / unknown / failed / partial
--   · cron_run_artifacts.digest          —— sha256（inline = canonical JSON 快照；file = 文件内容）
--   · cron_run_artifacts.snapshot_json   —— 冻结的交付渲染快照（≤64 KiB）
--   · cron_delivery_attempts.dedupe_key  —— `cron-delivery:<run_id>:<target>`（重试复用同一键）
--   · cron_delivery_attempts.provider_message_id —— 平台返回的消息 id（飞书可确认的上限）
--   · cron_delivery_attempts.reconcile_* —— 人工对账结论（不改写 attempt.status）
--
-- 约束 · Constraints:
--   · UNIQUE(run_id, target, attempt_no) —— 同目标每次重试追加新行，不覆盖旧行
--   · 部分唯一索引 idx_cda_active_dedupe：同一 dedupe_key 同时最多一个活跃 attempt
--     （pending / provider_accepted / confirmed）⇒ 并发双发被数据库挡住
--   · 旧行不 backfill 交付状态：`outcome_version` 默认 0，读侧标 legacy 并固定
--     `not_applicable`，**绝不**从 `status=ok` 推断「已交付」
--
-- 运行时自愈 · Runtime self-heal: `runtime.db` 启动不跑 `MigrationRunner`；
-- `cron/storage.py::ensure_schema()`（`_ADDED_RUN_LOG_COLUMNS` 的 PRAGMA 补列循环 +
-- `_CRON_RUN_ARTIFACTS_DDL` / `_CRON_DELIVERY_ATTEMPTS_DDL` + `_CRON_INDEXES`）是同一份
-- schema 的运行时副本（幂等）。本文件是可审阅契约与 repair 基线（可重放，幂等）。
--
-- 旧数据兼容 · Legacy: 纯增量（加列 / 加表 / 加索引）；无 UPDATE、无回填、无 CHECK。

ALTER TABLE cron_run_log ADD COLUMN owner TEXT;
ALTER TABLE cron_run_log ADD COLUMN outcome_version INTEGER NOT NULL DEFAULT 0;
ALTER TABLE cron_run_log ADD COLUMN artifact_status TEXT NOT NULL DEFAULT 'not_applicable';
ALTER TABLE cron_run_log ADD COLUMN artifact_verified_at TEXT;
ALTER TABLE cron_run_log ADD COLUMN delivery_status TEXT NOT NULL DEFAULT 'not_applicable';
ALTER TABLE cron_run_log ADD COLUMN delivery_error_code TEXT;
ALTER TABLE cron_run_log ADD COLUMN delivery_error_summary TEXT;
ALTER TABLE cron_run_log ADD COLUMN delivery_updated_at TEXT;

CREATE INDEX IF NOT EXISTS idx_crl_owner_id ON cron_run_log(owner, id);

CREATE TABLE IF NOT EXISTS cron_run_artifacts (
    run_id         TEXT PRIMARY KEY,
    job_id         TEXT NOT NULL,
    owner          TEXT NOT NULL DEFAULT '',
    status         TEXT NOT NULL,                    -- pending | verified | failed
    kind           TEXT NOT NULL,                    -- inline | file | none
    ref            TEXT,                             -- inline 文本 / 文件路径（仅 file）
    digest         TEXT,                             -- sha256（canonical JSON 或文件内容）
    size_bytes     INTEGER,
    snapshot_json  TEXT,                             -- 冻结的交付渲染快照（≤64 KiB）
    verified_at    TEXT,
    error_code     TEXT,
    error_summary  TEXT,
    created_at     TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
);

CREATE TABLE IF NOT EXISTS cron_delivery_attempts (
    id                   INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id               TEXT NOT NULL,
    run_id               TEXT NOT NULL,
    owner                TEXT NOT NULL DEFAULT '',
    target               TEXT NOT NULL,
    channel              TEXT NOT NULL DEFAULT '',
    dedupe_key           TEXT NOT NULL,              -- cron-delivery:<run_id>:<target>
    attempt_no           INTEGER NOT NULL,           -- 1 起，同目标递增
    status               TEXT NOT NULL,              -- pending|provider_accepted|confirmed|unknown|failed
    provider_message_id  TEXT,
    error_code           TEXT,
    error_summary        TEXT,
    reconcile_outcome    TEXT,                       -- delivered | not_delivered | unknown
    reconcile_note       TEXT,
    reconciled_by        TEXT,
    reconciled_at        TEXT,
    created_at           TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
    accepted_at          TEXT,
    confirmed_at         TEXT,
    updated_at           TEXT,
    UNIQUE (run_id, target, attempt_no)
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_cda_active_dedupe
    ON cron_delivery_attempts(dedupe_key)
    WHERE status IN ('pending', 'provider_accepted', 'confirmed');

CREATE INDEX IF NOT EXISTS idx_cda_run
    ON cron_delivery_attempts(run_id, target, attempt_no);

CREATE INDEX IF NOT EXISTS idx_cda_job
    ON cron_delivery_attempts(job_id, id);

ALTER TABLE cron_wake_inbox ADD COLUMN run_id TEXT;
