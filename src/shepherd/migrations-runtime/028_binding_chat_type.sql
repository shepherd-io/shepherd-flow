-- 028: 粘性绑定主键补语境维度 —— session_bindings 主键
--      (profile_id, user_id) → (profile_id, user_id, chat_type)
-- Binding key gains the context dimension: group vs. DM never share a session.
--
-- carrier-db: runtime
--
-- 载体 · Carrier: 本文件重建的是**运行时库**（`runtime.db`）的 `session_bindings`。
-- 在 flow.db / memory.db 上执行不是「无事可做」而是**事故**（会在错库建表），
-- 故文件头声明载体，`MigrationRunner` 对已知的其他载体库整文件跳过 + WARN
-- （见 docs/ADR.md 2026-11-26 条）。Runtime carrier only; skipped on other carriers.
--
-- 背景 · Why: 绑定的目的只有一条 —— **跨通道**连续（飞书 ↔ 网页 ↔ 桌面），
-- 不是跨**语境**连续。私聊和群聊是不同受众；把群聊上下文粘进一对一私聊是
-- 隐私问题，比丢粘性严重得多。chat_type 恰好是「跨通道稳定、跨语境不同」的
-- 那一维；chat_id 不能进主键（同一个人飞书 DM 与网页会话 chat_id 不同，
-- 进主键就杀掉跨通道连续性）。
-- Bindings exist for cross-CHANNEL continuity, not cross-CONTEXT continuity.
-- chat_type is stable across channels and differs between contexts — chat_id is not.
--
-- 老结构无法 ALTER 主键 ⇒ 重建。存量行**一律作废**：写它们的时候没有语境维度，
-- 归属哪个语境无从判断，回填 'dm' 等于把「串号」固化成「合法的串号」。
-- Legacy rows are dropped: they were written without a context dimension, so any
-- backfill would freeze wrong data. The gateway self-heal path
-- (``SessionManager._ensure_binding_table``) performs the same rebuild for DBs
-- that skipped this migration file, and logs how many rows were invalidated.
--
-- Design: docs/design/session-and-memory.md

DROP TABLE IF EXISTS session_bindings;

CREATE TABLE session_bindings (
    profile_id TEXT NOT NULL DEFAULT '',
    user_id    TEXT NOT NULL,
    chat_type  TEXT NOT NULL DEFAULT 'dm',
    session_id TEXT NOT NULL,
    updated_at TEXT NOT NULL DEFAULT (datetime('now','localtime')),
    PRIMARY KEY (profile_id, user_id, chat_type)
);
