-- 003: context_blocks + session_injections
CREATE TABLE IF NOT EXISTS context_blocks (
    block_id        TEXT PRIMARY KEY,
    block_type      TEXT NOT NULL,
    block_name      TEXT NOT NULL,
    block_version   INTEGER DEFAULT 1,
    content         TEXT NOT NULL,
    char_count      INTEGER,
    created_at      TEXT DEFAULT (datetime('now', 'localtime'))
);

CREATE INDEX IF NOT EXISTS idx_cb_type_name ON context_blocks(block_type, block_name);

CREATE TABLE IF NOT EXISTS session_injections (
    session_id      TEXT NOT NULL REFERENCES sessions(id),
    block_id        TEXT NOT NULL REFERENCES context_blocks(block_id),
    inject_order    INTEGER,
    PRIMARY KEY (session_id, block_id)
);

CREATE INDEX IF NOT EXISTS idx_si_session ON session_injections(session_id);
