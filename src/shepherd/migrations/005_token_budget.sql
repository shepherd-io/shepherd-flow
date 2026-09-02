-- 005: token_budget
CREATE TABLE IF NOT EXISTS token_budget (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id      TEXT NOT NULL REFERENCES sessions(id),
    snapshot_at     TEXT DEFAULT (datetime('now', 'localtime')),
    total_budget    INTEGER,
    system_tokens   INTEGER,
    tool_defs_tokens INTEGER,
    dialogue_tokens INTEGER,
    memory_tokens   INTEGER,
    skill_tokens    INTEGER,
    buffer_tokens   INTEGER,
    compression_triggered INTEGER DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_tb_session ON token_budget(session_id);
