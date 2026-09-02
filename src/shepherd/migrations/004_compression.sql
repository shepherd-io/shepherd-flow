-- 004: compression_archives
CREATE TABLE IF NOT EXISTS compression_archives (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id      TEXT NOT NULL REFERENCES sessions(id),
    compression_id  TEXT NOT NULL,
    turn_range      TEXT NOT NULL,
    original_tokens INTEGER,
    compressed_tokens INTEGER,
    compression_ratio REAL,
    summary         TEXT NOT NULL,
    original_message_ids TEXT,
    created_at      TEXT DEFAULT (datetime('now', 'localtime'))
);

CREATE INDEX IF NOT EXISTS idx_ca_session ON compression_archives(session_id, compression_id);
