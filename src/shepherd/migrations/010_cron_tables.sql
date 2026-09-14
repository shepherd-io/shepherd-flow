-- 010: cron — scheduled job system for periodic agent tasks
CREATE TABLE IF NOT EXISTS cron_jobs (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    schedule TEXT NOT NULL,
    job_type TEXT NOT NULL,
    profile TEXT,
    skills TEXT,
    prompt TEXT,
    status TEXT NOT NULL DEFAULT 'active',
    next_run_at TEXT,
    last_run_at TEXT,
    last_result TEXT,
    run_count INTEGER DEFAULT 0,
    max_runs INTEGER,
    timeout_seconds INTEGER DEFAULT 600,
    created_at TEXT DEFAULT (datetime('now', 'localtime')),
    updated_at TEXT DEFAULT (datetime('now', 'localtime'))
);

CREATE TABLE IF NOT EXISTS cron_run_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id TEXT NOT NULL REFERENCES cron_jobs(id),
    status TEXT NOT NULL,
    started_at TEXT DEFAULT (datetime('now', 'localtime')),
    completed_at TEXT,
    duration_ms INTEGER,
    error TEXT,
    output TEXT,
    -- 轮次触发方式（v1.7 §二②）：scheduled（定时到达）| manual（人工触发）。
    -- 一轮 = 一次执行；时间只是一种触发方式，排查时要知道这轮是谁触发的。
    -- 老库由 cron/storage.py::ensure_schema() 幂等补列（历史轮次回填 scheduled）。
    trigger_kind TEXT NOT NULL DEFAULT 'scheduled'
);

CREATE INDEX IF NOT EXISTS idx_cj_status ON cron_jobs(status);
CREATE INDEX IF NOT EXISTS idx_cj_next_run ON cron_jobs(next_run_at);
CREATE INDEX IF NOT EXISTS idx_crl_job ON cron_run_log(job_id);
