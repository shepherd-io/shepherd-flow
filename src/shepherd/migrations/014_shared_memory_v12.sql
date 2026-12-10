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

-- 游标是**两元组**（last_read_at, last_read_id），不是一个时间戳：
-- created_at 只有秒级精度，「同一秒写两条」时单值比较会让后写那条被永久跳过
-- （LIMIT 让它再也读不到）。id 是同一秒内的排序键，见
-- src/shepherd/memory/cursor.py 与 docs/design/session-and-memory.md §4.7.1。
--
-- last_read_id 存 TEXT：两个读源的 id 域不同 —— shared_memories.id 是 uuid 文本、
-- memories.id 是自增整数；一个游标行只会存一种来源的 id，因此不会混淆。
--
-- 🔴 本列是**后加**的：生产 memory.db 的账本已过 014，运行期不会再跑本文件 ⇒
--    src/shepherd/memory/cursor.py::UnreadCursor._ensure_keyset_column 负责
--    幂等补列（与 memory_archive.archived_at 的自愈同口径）。本文件是**新装**的
--    契约，改这里必须同步改那里。
CREATE TABLE IF NOT EXISTS memory_cursors (
    agent_profile TEXT PRIMARY KEY,
    last_read_at TIMESTAMP NOT NULL DEFAULT '1970-01-01',
    last_read_id TEXT NOT NULL DEFAULT ''
);
