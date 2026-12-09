-- 015: 三层记忆模型 — 短期/衰减/长期 + 外存归档 + 共享标记
-- Tiered memory model: short_term / decay / long_term + archive + is_shared
-- Design: docs/design/session-and-memory.md

-- === 1. ALTER memories: 新增 7 个字段 ===
ALTER TABLE memories ADD COLUMN tier TEXT DEFAULT 'short_term';
-- tier VALUES: 'short_term' | 'decay' | 'long_term'
-- Existing memories default to 'short_term' (backward compatible)

ALTER TABLE memories ADD COLUMN decay_started_at TEXT;
-- NULL = decay not yet started. Set when tier becomes 'decay'

ALTER TABLE memories ADD COLUMN decay_stopped_at TEXT;
-- NULL = still decaying. Set when tier becomes 'long_term' or archived

ALTER TABLE memories ADD COLUMN confirmed_by_user INTEGER DEFAULT 0;
-- 0 = not confirmed, 1 = confirmed by human

ALTER TABLE memories ADD COLUMN confirmed_at TEXT;
-- Timestamp of human confirmation

ALTER TABLE memories ADD COLUMN is_shared INTEGER DEFAULT 0;
-- 0 = agent-private, 1 = cross-agent shared (detected by Gate dedup)

ALTER TABLE memories ADD COLUMN challenged INTEGER DEFAULT 0;
-- 0 = normal, 1 = challenged by contradiction detection

-- === 2. New indexes for tiered queries ===
CREATE INDEX IF NOT EXISTS idx_memories_tier ON memories(tier, status);
CREATE INDEX IF NOT EXISTS idx_memories_shared ON memories(is_shared, tier);
CREATE INDEX IF NOT EXISTS idx_memories_decay ON memories(decay_started_at, tier, confidence);

-- === 3. memory_archive: 外存归档表 + FTS5 全文搜索 ===
CREATE TABLE IF NOT EXISTS memory_archive (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    original_id     INTEGER,                  -- 原 memories.id（可能已删除）
    scope           TEXT NOT NULL,
    user_id         TEXT,
    agent_profile   TEXT NOT NULL,
    category        TEXT NOT NULL,
    predicate       TEXT NOT NULL,
    object          TEXT NOT NULL,
    confidence      REAL,                     -- 归档时的置信度
    source          TEXT NOT NULL,
    evidence_count  INTEGER DEFAULT 1,
    tier            TEXT,                      -- 归档前的层级
    archived_reason TEXT NOT NULL,             -- 'decay_bottom' | 'capacity_overflow' | 'manual'
    is_shared       INTEGER DEFAULT 0,
    archived_at     TEXT DEFAULT (datetime('now', 'localtime')),
    created_at      TEXT                       -- 原始创建时间
);

-- 历史库补列 · Add the column to pre-existing tables.
-- ``memory_archive`` 可能在本迁移之前就存在（旧版 ``ImprintBackend._init_db()`` 建表时
-- 没有 ``archived_at``）；``CREATE TABLE IF NOT EXISTS`` **不会补列**，下面两个
-- ``idx_ma_*`` 索引会直接 ``no such column: archived_at``，整轮迁移连同账本一起中断。
-- 补列**不伪造历史时间**：旧记录这一列保持 ``NULL``（新写入由插入方显式给时间）。
-- ``MigrationRunner`` 对 ``ADD COLUMN`` 做存在性预检 ⇒ 新库（列刚由上面建出）跳过、
-- 老库补列，二次执行幂等。
ALTER TABLE memory_archive ADD COLUMN archived_at TEXT;

-- FTS5 全文搜索索引（独立虚拟表）
CREATE VIRTUAL TABLE IF NOT EXISTS memory_archive_fts USING fts5(
    predicate, object, category, agent_profile,
    content='memory_archive',
    content_rowid='id'
);

-- Triggers to keep FTS5 in sync
CREATE TRIGGER IF NOT EXISTS memory_archive_ai AFTER INSERT ON memory_archive BEGIN
    INSERT INTO memory_archive_fts(rowid, predicate, object, category, agent_profile)
    VALUES (new.id, new.predicate, new.object, new.category, new.agent_profile);
END;

CREATE TRIGGER IF NOT EXISTS memory_archive_ad AFTER DELETE ON memory_archive BEGIN
    INSERT INTO memory_archive_fts(memory_archive_fts, rowid, predicate, object, category, agent_profile)
    VALUES ('delete', old.id, old.predicate, old.object, old.category, old.agent_profile);
END;

-- 索引 · Indexes. ``idx_ma_user`` 在旧版 ``_init_db()`` 里被建在
-- ``(user_id, agent_profile)`` 上 —— 同名不同形时 ``CREATE INDEX IF NOT EXISTS``
-- 会按**名字**静默跳过，索引就永远停在旧形状。先删再按本迁移的形状重建
-- （只是索引重建，不动任何行；重复执行等价）。
DROP INDEX IF EXISTS idx_ma_user;
CREATE INDEX IF NOT EXISTS idx_ma_agent ON memory_archive(agent_profile, archived_at);
CREATE INDEX IF NOT EXISTS idx_ma_user ON memory_archive(user_id, archived_at);
