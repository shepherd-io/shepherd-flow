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
    output TEXT
);

CREATE INDEX IF NOT EXISTS idx_cj_status ON cron_jobs(status);
CREATE INDEX IF NOT EXISTS idx_cj_next_run ON cron_jobs(next_run_at);
CREATE INDEX IF NOT EXISTS idx_crl_job ON cron_run_log(job_id);
