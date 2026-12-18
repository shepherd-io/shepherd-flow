-- 050: agent_runs.source_job_id 查询索引（cron 执行 → run 反查）
-- Index on agent_runs(source_job_id, created_at_ms) for cron run lookups.
--
-- requires-table: agent_runs
--
-- 0.3.1 S3 · Cron ↔ agent_runs 链接：cron 执行按任务反查最近 run 的索引。
-- 只加索引，不改 `agent_runs` 列、不新增列：cron 执行按 `source_job_id` 反查
-- 该任务最近的 run（含 `created_at_ms` 排序）走这条复合索引。
--
-- 运行时自愈：生产 flow.db 不跑 MigrationRunner，同一句索引也写在
-- `flow/db.py::ensure_schema()` 的 agent_runs DDL 里（**改一处要改两处**）。
-- 幂等性：CREATE INDEX IF NOT EXISTS；重复执行不报错。
-- 旧库兼容：`-- requires-table: agent_runs` 让缺该表的库整文件跳过并照记账本。

CREATE INDEX IF NOT EXISTS idx_ar_source_job
    ON agent_runs(source_job_id, created_at_ms);
