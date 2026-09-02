-- 002: memories + user_profiles
CREATE TABLE IF NOT EXISTS memories (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    scope           TEXT NOT NULL,
    user_id         TEXT,
    agent_profile   TEXT NOT NULL,
    category        TEXT NOT NULL,
    predicate       TEXT NOT NULL,
    object          TEXT NOT NULL,
    confidence      REAL DEFAULT 0.5,
    source          TEXT NOT NULL,
    evidence_count  INTEGER DEFAULT 1,
    status          TEXT DEFAULT 'active',
    last_accessed   TEXT,
    created_at      TEXT DEFAULT (datetime('now', 'localtime')),
    updated_at      TEXT DEFAULT (datetime('now', 'localtime'))
);

CREATE INDEX IF NOT EXISTS idx_memories_user ON memories(user_id, scope, status);
CREATE INDEX IF NOT EXISTS idx_memories_predicate ON memories(predicate, object);
CREATE INDEX IF NOT EXISTS idx_memories_profile ON memories(agent_profile);

CREATE TABLE IF NOT EXISTS user_profiles (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id         TEXT NOT NULL,
    layer           TEXT NOT NULL,
    agent_profile   TEXT,
    trait_key       TEXT NOT NULL,
    trait_value     TEXT NOT NULL,
    confidence      REAL DEFAULT 0.5,
    evidence_ids    TEXT,
    created_at      TEXT DEFAULT (datetime('now', 'localtime')),
    updated_at      TEXT DEFAULT (datetime('now', 'localtime'))
);

CREATE INDEX IF NOT EXISTS idx_up_user ON user_profiles(user_id, layer);
CREATE UNIQUE INDEX IF NOT EXISTS idx_up_unique
    ON user_profiles(user_id, layer, agent_profile, trait_key)
    WHERE layer = 'agent_facet';

CREATE UNIQUE INDEX IF NOT EXISTS idx_up_shared
    ON user_profiles(user_id, trait_key)
    WHERE layer = 'shared';
