-- 077: 0.9.0 M1 · memory 载体：事实检索 FTS5 + Fact Store 基础结构
-- Memory carrier: fact retrieval (FTS5) and the Fact Store side tables.
--
-- 对应设计：docs/design/memory-retrieval-governance.md §2.5.1（FTS5 与载体迁移）、
--           §3.5（记忆生命周期共用契约）；docs/design/session-and-memory.md §4.9
-- 对应代码：src/shepherd/memory_backend.py（``ImprintBackend._init_db()`` 幂等自愈，
--           列名 / 默认值 / 表形状 / 触发器与本文逐字一致 —— 改一处要改两处）
--
-- carrier-db: memory
-- requires-table: memories
--
-- 幂等 / 升级窗口安全：
--   * ``memories`` 只 ``ADD COLUMN``，三列都带默认值 ⇒ 存量行天然等于默认值，零回填；
--     重复执行由 ``MigrationRunner`` 的存在性预检跳过。
--   * 新增表 / 索引 / 触发器全部 ``IF NOT EXISTS``；本文件不 ``UPDATE`` 任何既有行。
--   * ``memories_fts`` 是 FTS5 虚拟表（``content='memories'``）：新库是空索引，老库里
--     已有存量行 ⇒ 末尾 ``'rebuild'`` 从 ``memories`` 重建一遍（幂等：重复执行只是
--     重新扫表，不产生重复行）。
--   * 与 runtime.db / flow.db 的关系：本文件属于 memory.db（``carrier-db: memory``），
--     跑到别的载体上整文件跳过；目标库还没建出 ``memories`` 时也整文件跳过
--     （``requires-table: memories``）。生产 ``memory.db`` 的账本停在载体基线 015、
--     运行期不回跑 016+ ⇒ 同一份 DDL 由 ``ImprintBackend._init_db()`` 幂等自愈补上。
--   * 实体 / 别名 / 关联表都带 ``agent_profile`` 归属列：实体是 **profile 内的命名空间**，
--     唯一键一律按 ``(agent_profile, …)`` 复合 ⇒ 两个 profile 的同名实体不会被合并成
--     同一行（设计要求：实体表需带 profile 归属列，以防跨 profile 合并）。

-- === 1. memories 新列：检索词 / 反馈信任分 / 过期时间 ===
-- keywords：检索词，空格分隔（显式确认或候选观察转正后的词）
-- trust_score：反馈信任分（0..1，初始 0.5）；与 confidence 原义分离，互不改写
-- expires_at：ISO-8601 过期时间，NULL = 不过期
ALTER TABLE memories ADD COLUMN keywords TEXT NOT NULL DEFAULT '';
ALTER TABLE memories ADD COLUMN trust_score REAL NOT NULL DEFAULT 0.5;
ALTER TABLE memories ADD COLUMN expires_at TEXT;

-- === 2. 实体（profile 内命名空间） ===
CREATE TABLE IF NOT EXISTS memory_entities (
    entity_id       INTEGER PRIMARY KEY AUTOINCREMENT,
    agent_profile   TEXT NOT NULL DEFAULT '',
    canonical_name  TEXT NOT NULL,
    norm_name       TEXT NOT NULL,
    kind            TEXT NOT NULL DEFAULT 'thing',
    created_at      TEXT DEFAULT (datetime('now', 'localtime')),
    updated_at      TEXT DEFAULT (datetime('now', 'localtime'))
);

-- 同一 profile 内一个归一化名只对应一个实体（跨 profile 各自独立，不合并）
CREATE UNIQUE INDEX IF NOT EXISTS idx_me_profile_norm
    ON memory_entities(agent_profile, norm_name);

CREATE TABLE IF NOT EXISTS memory_entity_aliases (
    entity_id     INTEGER NOT NULL,
    alias         TEXT NOT NULL,
    norm_alias    TEXT NOT NULL,
    agent_profile TEXT NOT NULL DEFAULT '',
    created_at    TEXT DEFAULT (datetime('now', 'localtime')),
    PRIMARY KEY (entity_id, norm_alias)
);

-- 别名在 profile 内唯一归属一个 entity（probe 按别名解析时不会命中两个实体）
CREATE UNIQUE INDEX IF NOT EXISTS idx_mea_profile_norm
    ON memory_entity_aliases(agent_profile, norm_alias);

CREATE TABLE IF NOT EXISTS memory_entity_links (
    memory_id INTEGER NOT NULL,
    entity_id INTEGER NOT NULL,
    relation  TEXT NOT NULL DEFAULT 'about',
    PRIMARY KEY (memory_id, entity_id)
);

CREATE INDEX IF NOT EXISTS idx_mel_entity ON memory_entity_links(entity_id);

-- === 3. 事实之间的关系边（Fact Store 的 related 与 #538 的 lineage 共用） ===
CREATE TABLE IF NOT EXISTS memory_links (
    child_id   INTEGER NOT NULL,
    parent_id  INTEGER NOT NULL,
    relation   TEXT NOT NULL CHECK (
        relation IN ('derived_from', 'supersedes', 'contradicts', 'relates_to')
    ),
    created_at TEXT DEFAULT (datetime('now', 'localtime')),
    PRIMARY KEY (child_id, parent_id, relation)
);

CREATE INDEX IF NOT EXISTS idx_ml_parent ON memory_links(parent_id);

-- === 4. 反馈（每次反馈留一行；trust_score 由同一事务更新） ===
CREATE TABLE IF NOT EXISTS memory_feedback (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    memory_id     INTEGER NOT NULL,
    actor_profile TEXT NOT NULL DEFAULT '',
    actor_kind    TEXT NOT NULL DEFAULT '',
    helpful       INTEGER NOT NULL DEFAULT 0,
    reason        TEXT NOT NULL DEFAULT '',
    created_at    TEXT DEFAULT (datetime('now', 'localtime'))
);

CREATE INDEX IF NOT EXISTS idx_mfb_memory ON memory_feedback(memory_id);

-- === 5. 关键词观察层（候选未转正不进 memories.keywords，也不进 FTS） ===
CREATE TABLE IF NOT EXISTS memory_keyword_candidates (
    memory_id     INTEGER NOT NULL,
    term          TEXT NOT NULL,
    term_norm     TEXT NOT NULL,
    seen_count    INTEGER NOT NULL DEFAULT 1,
    source        TEXT NOT NULL DEFAULT 'imprint' CHECK (source IN ('imprint', 'explicit')),
    promoted      INTEGER NOT NULL DEFAULT 0,
    first_seen_at TEXT DEFAULT (datetime('now', 'localtime')),
    last_seen_at  TEXT DEFAULT (datetime('now', 'localtime')),
    PRIMARY KEY (memory_id, term_norm)
);

CREATE INDEX IF NOT EXISTS idx_mkc_term ON memory_keyword_candidates(term_norm);

-- === 6. memories_fts：全文检索索引（外部内容表，行号 = memories.id） ===
CREATE VIRTUAL TABLE IF NOT EXISTS memories_fts USING fts5(
    predicate, object, keywords, category, agent_profile,
    content='memories',
    content_rowid='id'
);

-- 触发器：与 memory_archive_fts（015）同款写法，另补 au（UPDATE 先删旧值再插新值，
-- 否则改过的 predicate / object / keywords 会留下陈旧索引项）。
-- au 只随可索引列变化重建：last_accessed / trust_score / confidence 等非索引列的 UPDATE
-- （memory_search 的使用计量、decay、feedback）不再触发 FTS delete+insert。
CREATE TRIGGER IF NOT EXISTS memories_ai AFTER INSERT ON memories BEGIN
    INSERT INTO memories_fts(rowid, predicate, object, keywords, category, agent_profile)
    VALUES (new.id, new.predicate, new.object, new.keywords, new.category, new.agent_profile);
END;

CREATE TRIGGER IF NOT EXISTS memories_ad AFTER DELETE ON memories BEGIN
    INSERT INTO memories_fts(memories_fts, rowid, predicate, object, keywords, category, agent_profile)
    VALUES ('delete', old.id, old.predicate, old.object, old.keywords, old.category, old.agent_profile);
END;

CREATE TRIGGER IF NOT EXISTS memories_au AFTER UPDATE OF predicate, object, keywords, category, agent_profile ON memories BEGIN
    INSERT INTO memories_fts(memories_fts, rowid, predicate, object, keywords, category, agent_profile)
    VALUES ('delete', old.id, old.predicate, old.object, old.keywords, old.category, old.agent_profile);
    INSERT INTO memories_fts(rowid, predicate, object, keywords, category, agent_profile)
    VALUES (new.id, new.predicate, new.object, new.keywords, new.category, new.agent_profile);
END;

-- 老库（账本停在载体基线 015）里的存量行此刻还没有索引项 ⇒ 重建一遍（幂等）
INSERT INTO memories_fts(memories_fts) VALUES ('rebuild');
