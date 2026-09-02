-- 006: profile_registry (merged from Phase 0 registry.db)
CREATE TABLE IF NOT EXISTS profile_registry (
    id          TEXT PRIMARY KEY,
    name        TEXT NOT NULL,
    icon        TEXT DEFAULT '🐑',
    description TEXT DEFAULT '',
    status      TEXT NOT NULL DEFAULT 'draft',
    inherits    TEXT DEFAULT 'default',
    model       TEXT NOT NULL,
    gateway_mode TEXT DEFAULT 'shared',
    created_at  TEXT DEFAULT (datetime('now', 'localtime')),
    updated_at  TEXT DEFAULT (datetime('now', 'localtime')),
    config_hash TEXT,
    soul_hash   TEXT
);

CREATE INDEX IF NOT EXISTS idx_pr_status ON profile_registry(status);
CREATE INDEX IF NOT EXISTS idx_pr_created ON profile_registry(created_at);
