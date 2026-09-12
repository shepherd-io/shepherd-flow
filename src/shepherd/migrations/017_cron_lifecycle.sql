-- 017: cron 任务生命周期 — 控制态与运行态分离 + 多实例租约排他
--
-- 背景：010 把「是否应被调度」（控制态）与「此刻是否在执行」（运行态）
-- 混用同一个 status 字段。进程在执行中被终止时状态永久停在 running，
-- 而调度查询只挑 active，于是该任务永久静默死亡且无告警。
--
-- 本迁移：
--   1) running_since —— 运行态单独记录（执行结束清空，超时由调度周期清理僵尸占位）
--   2) fail_count / last_error —— 连续失败计数与最近一次失败原因（达阈值自动暂停）
--   3) command —— 纯脚本执行体（§二 2.1（一））的命令行
--   4) cron_lease —— 多实例（多 profile 网关）数据库租约：任一时刻只有持有者运行调度循环
--
-- 与 runtime.db 的关系：本文件是「新鲜安装与测试」的权威 schema；
-- 生产 runtime.db 由 CronScheduler.ensure_schema() 自愈补齐（见 cron/scheduler.py）。

ALTER TABLE cron_jobs ADD COLUMN running_since TEXT;
ALTER TABLE cron_jobs ADD COLUMN fail_count INTEGER DEFAULT 0;
ALTER TABLE cron_jobs ADD COLUMN last_error TEXT;
ALTER TABLE cron_jobs ADD COLUMN command TEXT;

CREATE TABLE IF NOT EXISTS cron_lease (
    name        TEXT PRIMARY KEY,
    owner       TEXT NOT NULL,
    expires_at  REAL NOT NULL,
    updated_at  TEXT DEFAULT (datetime('now', 'localtime'))
);
