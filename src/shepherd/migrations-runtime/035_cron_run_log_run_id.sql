-- 035: cron_run_log.run_id —— cron 执行 ↔ agent_runs 的 1:1 链接（可空，兼容旧行）
-- Link a cron execution round to its agent_runs row (nullable for legacy rows).
--
-- carrier-db: runtime
-- requires-table: cron_run_log
--
-- 载体 · Carrier: 本文件的 DDL 挂**运行时库**（`runtime.db`）的 `cron_run_log`，
-- 不属于 `memory.db`（迁移账本库）也不属于 `flow.db`。跑错库不是「无事可做」而是
-- 事故，故文件头声明载体：`MigrationRunner` 对已知的其他载体库整文件跳过 + WARN
-- （见 docs/ADR.md 2026-11-26 条）。Runtime carrier only.
--
-- 背景 · Why:
--   0.3.1 S3 把 cron 的一次执行实例挂到 `agent_runs`（flow.db）上。两边 1:1 的
--   链接键记在运行侧：`cron_run_log.run_id`。旧轮次没有 run ⇒ 列可空、旧行保持
--   NULL；唯一部分索引 `idx_crl_run` 保证同一 run 不会出现两条日志，而多个 NULL
--   互不冲突（部分索引只约束 `run_id IS NOT NULL`）。
--
-- 列语义 · Columns:
--   · run_id —— `agent_runs.run_id`（flow.db）；NULL = 0.3.1 之前的旧轮次或
--              尚未接入 run 生命周期的执行
--
-- 运行时自愈 · Runtime self-heal: `runtime.db` 不在启动时跑 `MigrationRunner`；
-- `cron/storage.py::_CRON_RUN_LOG_DDL` + `ensure_schema()` 是同一份 schema 的运行时
-- 副本（幂等补列 + 建索引）。本文件是可审阅契约与 repair 基线
-- （`MigrationRunner(runtime.db, migrations_dir="src/shepherd/migrations-runtime").run_all()`
-- 可重放，幂等）。
--
-- Design: docs/design/agent-branches.md（0.3.1 S3 扩展）

ALTER TABLE cron_run_log ADD COLUMN run_id TEXT;

CREATE UNIQUE INDEX IF NOT EXISTS idx_crl_run
    ON cron_run_log(run_id)
    WHERE run_id IS NOT NULL;
