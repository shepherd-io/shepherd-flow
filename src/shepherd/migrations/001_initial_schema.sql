-- 001: sessions + messages (from Phase 0 registry)
PRAGMA journal_mode=WAL;
PRAGMA synchronous=NORMAL;
PRAGMA foreign_keys=ON;

CREATE TABLE IF NOT EXISTS sessions (
    id              TEXT PRIMARY KEY,
    profile_id      TEXT NOT NULL,
    user_id         TEXT,
    platform        TEXT DEFAULT 'feishu',
    mode            TEXT DEFAULT 'daily',
    title           TEXT,
    message_count   INTEGER DEFAULT 0,
    token_count     INTEGER DEFAULT 0,
    compression_count INTEGER DEFAULT 0,
    created_at      TEXT DEFAULT (datetime('now', 'localtime')),
    updated_at      TEXT DEFAULT (datetime('now', 'localtime')),
    ended_at        TEXT
);

CREATE INDEX IF NOT EXISTS idx_sessions_user ON sessions(user_id, profile_id);
CREATE INDEX IF NOT EXISTS idx_sessions_updated ON sessions(updated_at);

CREATE TABLE IF NOT EXISTS messages (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id      TEXT NOT NULL REFERENCES sessions(id),
    role            TEXT NOT NULL,
    content         TEXT NOT NULL,
    tool_call_id    TEXT,
    tool_name       TEXT,
    token_count     INTEGER,
    turn_number     INTEGER,
    is_compressed   INTEGER DEFAULT 0,
    compression_id  TEXT,
    created_at      TEXT DEFAULT (datetime('now', 'localtime'))
);

CREATE INDEX IF NOT EXISTS idx_messages_session ON messages(session_id, turn_number);
CREATE INDEX IF NOT EXISTS idx_messages_compressed ON messages(session_id, is_compressed);
