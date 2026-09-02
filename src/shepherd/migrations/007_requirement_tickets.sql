-- 007: requirement_tickets (Phase 1 Batch 2)
CREATE TABLE IF NOT EXISTS requirement_tickets (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    ticket_id       TEXT NOT NULL UNIQUE,
    title           TEXT NOT NULL,
    profile_id      TEXT NOT NULL,
    chat_id         TEXT,
    user_id         TEXT,
    status          TEXT DEFAULT 'open',
    confidence      REAL DEFAULT 0.0,
    metadata_json   TEXT,
    created_at      TEXT DEFAULT (datetime('now', 'localtime')),
    updated_at      TEXT DEFAULT (datetime('now', 'localtime')),
    closed_at       TEXT
);

CREATE INDEX IF NOT EXISTS idx_rt_chat ON requirement_tickets(chat_id, status);
CREATE INDEX IF NOT EXISTS idx_rt_profile ON requirement_tickets(profile_id, status);
CREATE INDEX IF NOT EXISTS idx_rt_user ON requirement_tickets(user_id, status);
