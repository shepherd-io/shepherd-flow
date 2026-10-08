-- 016: 会话血缘 — root_session_id（主会话锚）+ parent_session_id（直接父）+ end_reason（封存原因）
--       + story_session_bindings（story↔会话绑定持久化，1:N）
-- Session lineage: root_session_id (anchor) + parent_session_id (direct parent) + end_reason
--                + story_session_bindings (persistent story↔session binding, 1:N)
-- Design: docs/design/session-and-memory.md

-- === 1. sessions 新增 3 个字段 ===

ALTER TABLE sessions ADD COLUMN root_session_id TEXT;
-- 主会话 ID：整条血缘的锚点。新 root 创建时 root = 自身；
-- 所有子会话（无论隔多少代）都指向同一 root → 中间断链也能靠 root 找回全部子孙。
-- Anchor of the lineage. A new root is its own root; every descendant
-- (however many generations deep) points at the same root → survives broken chains.

ALTER TABLE sessions ADD COLUMN parent_session_id TEXT;
-- 直接父会话 ID：仅用于还原完整链（可选）。NULL = 无父（root 或孤立）。
-- Direct parent session id: optional, for reconstructing the full chain.
-- NULL = no parent (root or orphan).

ALTER TABLE sessions ADD COLUMN end_reason TEXT;
-- 封存原因：NULL(未封存/旧数据) | 'ttl' | 'token' | 'manual_new' | 'story_switch' | 'model_suggested'
-- 下次 get_or_create 读最近封存会话的 end_reason 决定 root 归属：
--   ttl/token/NULL → 继承 root（自然延续）
--   manual_new/story_switch/model_suggested → 开新 root（主动割裂）
-- Sealing reason, read on next get_or_create to decide root ownership:
--   ttl/token/NULL → inherit root (natural continuation)
--   manual_new/story_switch/model_suggested → new root (explicit break)

CREATE INDEX IF NOT EXISTS idx_sessions_root ON sessions(root_session_id);
CREATE INDEX IF NOT EXISTS idx_sessions_parent ON sessions(parent_session_id);

-- === 2. story_session_bindings: story↔会话绑定持久化（1:N） ===
-- 现状：绑定关系纯内存（chat_id:user_id → story_id），gateway 重启即丢。
-- 目标：story 多对话可查证（跨对话流协作 + 同对话流续聊）、跨体系（flute）可关联。
-- Previously bindings were in-memory only (chat_id:user_id → story_id) and lost on
-- restart. This table makes multi-conversation stories queryable and enables
-- cross-framework association via flute.
CREATE TABLE IF NOT EXISTS story_session_bindings (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    story_id        TEXT NOT NULL,           -- flow story id（story 权威源 · canonical source)
    session_id      TEXT NOT NULL,           -- runtime sessions.id（Shepherd 内部会话）
    profile_id      TEXT DEFAULT '',         -- 处理该 story 的 profile
    user_id         TEXT DEFAULT '',         -- 绑定发起人
    chat_id         TEXT DEFAULT '',         -- chat 维度（DM 或群）
    scope           TEXT NOT NULL DEFAULT 'internal',
    -- scope: 'internal' Shepherd 内部会话 | 'flute' 跨体系协作（经 flute conversation 关联）
    flute_conv_id   TEXT DEFAULT '',         -- 外部协作时 flute conversation id
    bound_at        TEXT DEFAULT (datetime('now', 'localtime')),
    unbound_at      TEXT,                    -- 解绑时间（/new、story 切换、story archived）
    UNIQUE(story_id, session_id, scope)
);
CREATE INDEX IF NOT EXISTS idx_sb_story ON story_session_bindings(story_id, unbound_at);
CREATE INDEX IF NOT EXISTS idx_sb_session ON story_session_bindings(session_id);
CREATE INDEX IF NOT EXISTS idx_sb_flute ON story_session_bindings(flute_conv_id);

-- === 3. 存量数据回填：现存所有会话 root = 自身（它们都是各自血缘的起点） ===
-- Backfill: every existing session becomes its own root (they are the start
-- of their own lineage). MigrationRunner 逐语句执行（语句边界按 sqlite3.complete_statement
-- 判定）；幂等由 IS NULL 保证。
UPDATE sessions SET root_session_id = id WHERE root_session_id IS NULL;
