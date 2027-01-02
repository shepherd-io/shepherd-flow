-- 041: cron 调度策略（误点 misfire / 重叠 overlap / 抖动 jitter）+ 命名资源锁（#123）
-- cron scheduling policies (misfire / overlap / jitter) and named resource locks.
--
-- carrier-db: runtime
--
-- requires-table: cron_jobs, cron_run_log
--
-- 载体 · Carrier: 本文件的 DDL 只挂在**运行时库**（`runtime.db`）的 cron 表上，
-- 不属于 `memory.db`（迁移账本库）也不属于 `flow.db`。Runtime carrier only.
--
-- 背景 · Why:
--   「停机后补跑 / 两次重叠 / 同一时刻一起触发」三件事旧实现只有一种写法：
--   next_run_at 翻过去就补跑一次、占位失败就排到下一个 tick、所有到点任务同一秒起跑。
--   本迁移给 `cron_jobs` 加**策略列**（默认值逐项等于现状），给 `cron_run_log` 加
--   **槽位账**列（一轮漏了几个槽 / 放弃了几个 / 为什么 / 原定槽位），并建
--   `cron_resource_locks` 承载**跨任务命名资源锁**（DB 持令牌 + TTL，重启后仍正确）。
--
-- 列语义 · Columns:
--   · cron_jobs.misfire_policy        —— catch_up_once（默认，= 现状）/ skip
--   · cron_jobs.max_lateness_seconds  —— 迟到容忍窗口（秒，NULL = 不限；1..2592000）
--   · cron_jobs.overlap_policy        —— queue（默认，= 现状）/ skip
--   · cron_jobs.max_jitter_seconds    —— 抖动上限（秒，0..300，默认 0 = 不抖动）
--   · cron_jobs.next_run_jitter_seconds —— 最近一次落 next_run_at 时实际加的抖动偏移
--   · cron_jobs.resource_locks        —— 命名锁数组（JSON 字符串数组，默认 '[]'）
--   · cron_run_log.missed_count       —— 本轮覆盖的槽位数（普通轮 = 1）
--   · cron_run_log.skipped_count      —— 本轮放弃的槽位数（普通轮 = 0）
--   · cron_run_log.skip_reason        —— misfire_catch_up / misfire_skip /
--                                        misfire_window_exceeded / overlap_skip /
--                                        lock_conflict（普通轮 NULL）
--   · cron_run_log.scheduled_for      —— 本轮原定槽位（本地时间；抢占语义下由此对齐）
--
-- 约束 · Constraints:
--   · cron_resource_locks.name 是主键 —— 同一锁名同时只有一个持有者
--   · 索引名用 `idx_crlock_*`（不用 `idx_crl_*`：`idx_crl_job` 已被
--     `cron_run_log(job_id)` 占用，`CREATE INDEX IF NOT EXISTS` 会静默跳过 ⇒ 锁表无索引）
--
-- 运行时自愈 · Runtime self-heal: `runtime.db` 启动不跑 `MigrationRunner`；
-- `cron/storage.py::ensure_schema()`（`_ADDED_JOB_COLUMNS` / `_ADDED_RUN_LOG_COLUMNS`
-- 的 PRAGMA 补列循环 + `_CRON_RESOURCE_LOCKS_DDL` + `_CRON_INDEXES`）是同一份 schema
-- 的运行时副本（幂等）。本文件是可审阅契约与 repair 基线（可重放，幂等）。
--
-- 旧数据兼容 · Legacy: 纯增量（加列 / 加表 / 加索引）；无 UPDATE、无回填、无 CHECK。
-- 默认值逐项等于现状 ⇒ 存量任务行为逐字不变（补跑一次 / 排队 / 零抖动 / 无锁）。

ALTER TABLE cron_jobs ADD COLUMN misfire_policy TEXT NOT NULL DEFAULT 'catch_up_once';
ALTER TABLE cron_jobs ADD COLUMN max_lateness_seconds INTEGER;
ALTER TABLE cron_jobs ADD COLUMN overlap_policy TEXT NOT NULL DEFAULT 'queue';
ALTER TABLE cron_jobs ADD COLUMN max_jitter_seconds INTEGER NOT NULL DEFAULT 0;
ALTER TABLE cron_jobs ADD COLUMN next_run_jitter_seconds INTEGER NOT NULL DEFAULT 0;
ALTER TABLE cron_jobs ADD COLUMN resource_locks TEXT NOT NULL DEFAULT '[]';

ALTER TABLE cron_run_log ADD COLUMN missed_count INTEGER NOT NULL DEFAULT 0;
ALTER TABLE cron_run_log ADD COLUMN skipped_count INTEGER NOT NULL DEFAULT 0;
ALTER TABLE cron_run_log ADD COLUMN skip_reason TEXT;
ALTER TABLE cron_run_log ADD COLUMN scheduled_for TEXT;

CREATE TABLE IF NOT EXISTS cron_resource_locks (
    name           TEXT PRIMARY KEY,
    holder         TEXT NOT NULL,
    holder_run_id  TEXT,
    job_id         TEXT NOT NULL,
    acquired_at    TEXT NOT NULL,
    expires_at     REAL NOT NULL,
    updated_at     TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_crlock_holder ON cron_resource_locks(holder);
CREATE INDEX IF NOT EXISTS idx_crlock_expires ON cron_resource_locks(expires_at);
CREATE INDEX IF NOT EXISTS idx_crlock_job ON cron_resource_locks(job_id);
