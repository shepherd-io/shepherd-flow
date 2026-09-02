-- 009: kanban — task board for agent orchestration
CREATE TABLE IF NOT EXISTS kanban_tasks (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    body TEXT,
    assignee TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'ready',
    priority INTEGER DEFAULT 0,
    tenant TEXT,
    workspace_kind TEXT DEFAULT 'scratch',
    workspace_path TEXT,
    model_override TEXT,
    max_runtime_seconds INTEGER,
    created_by TEXT,
    created_at TEXT DEFAULT (datetime('now', 'localtime')),
    started_at TEXT,
    completed_at TEXT,
    run_count INTEGER DEFAULT 0,
    max_attempts INTEGER DEFAULT 3,
    last_heartbeat TEXT,
    heartbeat_count INTEGER DEFAULT 0,
    summary TEXT,
    metadata TEXT
);

CREATE TABLE IF NOT EXISTS kanban_task_parents (
    parent_id TEXT NOT NULL REFERENCES kanban_tasks(id),
    child_id TEXT NOT NULL REFERENCES kanban_tasks(id),
    PRIMARY KEY (parent_id, child_id)
);

CREATE TABLE IF NOT EXISTS kanban_comments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL REFERENCES kanban_tasks(id),
    author TEXT NOT NULL,
    body TEXT NOT NULL,
    created_at TEXT DEFAULT (datetime('now', 'localtime'))
);

CREATE INDEX IF NOT EXISTS idx_kt_status ON kanban_tasks(status, assignee);
CREATE INDEX IF NOT EXISTS idx_kt_priority ON kanban_tasks(status, priority DESC);
CREATE INDEX IF NOT EXISTS idx_kt_parents ON kanban_task_parents(child_id);
CREATE INDEX IF NOT EXISTS idx_kc_task ON kanban_comments(task_id);
