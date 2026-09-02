-- 014: v1.2 — 共享记忆作用域 + 游标式未读信号
-- Shared memory with scope model + unread cursor mechanism

CREATE TABLE IF NOT EXISTS shared_memories (
    id TEXT PRIMARY KEY,
    scope TEXT NOT NULL CHECK(scope IN ('team', 'user') OR scope LIKE 'agent:%'),
    predicate TEXT NOT NULL,
    object TEXT NOT NULL,
    confidence REAL DEFAULT 0.8,
    source_agent TEXT NOT NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_sm_scope_cursor ON shared_memories(scope, created_at);

CREATE TABLE IF NOT EXISTS memory_cursors (
    agent_profile TEXT PRIMARY KEY,
    last_read_at TIMESTAMP NOT NULL DEFAULT '1970-01-01'
);
