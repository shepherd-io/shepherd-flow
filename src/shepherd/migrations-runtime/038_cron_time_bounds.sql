-- 038: 任务级时间上限 until —— 授权窗口右端点（#521）
-- Job-level time bound `until`: the right end of the authorised window.
--
-- carrier-db: runtime
--
-- requires-table: cron_jobs, cron_grants
--
-- 载体 · Carrier: 本文件的 DDL 只挂在**运行时库**（`runtime.db`）的 cron 表上，
-- 不属于 `memory.db`（迁移账本库）也不属于 `flow.db`。Runtime carrier only.
--
-- 背景 · Why:
--   上限原本只有「次数」一个维度，而且阈值是模块常量；任务的寿命「跑到 2027-03-31
--   为止」无法表达。本迁移加时间维度（`until`）与批准链的时间侧列：
--   - `cron_jobs.until`       生效上限（归一化服务器本地时间 YYYY-MM-DD HH:MM:SS；
--                             NULL = 不限期 —— 旧任务与旧库的默认状态，**不回填**）
--   - `cron_jobs.base_until`  基线（创建 / update 写；批准被撤销时据此重算）
--   - `cron_grants.previous_until` / `new_until` —— 该批准落地前的值与目标值
--                             （`previous_max_runs` / `new_max_runs` 的时间侧对应物）
--   - `idx_cj_until`          扫除查询（`status='active' AND until < ?`）的索引
--
-- 无 UPDATE / 无回填 / 无 CHECK（值域由代码判定，便于手工修库）。
--
-- 运行时自愈 · Runtime self-heal: `runtime.db` 不在启动时跑 `MigrationRunner`；
-- `cron/storage.py::ensure_schema()`（`_ADDED_JOB_COLUMNS` + `_ADDED_GRANT_COLUMNS`
-- 的 PRAGMA 补列循环 + `_CRON_INDEXES`）是同一份 schema 的运行时副本（幂等）。
-- 本文件是可审阅契约与 repair 基线（可重放，幂等）。
--
-- Design: docs/design/cron-time-bounds.md §二 / §七

ALTER TABLE cron_jobs ADD COLUMN until TEXT;
ALTER TABLE cron_jobs ADD COLUMN base_until TEXT;
ALTER TABLE cron_grants ADD COLUMN previous_until TEXT;
ALTER TABLE cron_grants ADD COLUMN new_until TEXT;

CREATE INDEX IF NOT EXISTS idx_cj_until ON cron_jobs(until);
