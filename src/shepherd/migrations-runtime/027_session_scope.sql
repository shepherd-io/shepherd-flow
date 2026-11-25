-- 027: 会话作用域 — sessions.chat_id + (profile_id, user_id, chat_id) 复合索引
--      + session_bindings 主键由 user_id 改为 (profile_id, user_id)
-- Session scope: sessions.chat_id + 3-column index; bindings keyed per agent.
--
-- carrier-db: runtime
--
-- 载体 · Carrier: 本文件的 DDL 全挂在**运行时库**（`runtime.db`）的 `sessions` /
-- `session_bindings` 上，不属于 `memory.db`（迁移账本库）也不属于 `flow.db`。
-- 跑错库不是「无事可做」而是**事故**：028 的 CREATE TABLE 会把 `session_bindings`
-- 建进 flow.db。故 `MigrationRunner` 按本行判定载体：目标库是另一个**已知载体**
-- （`memory.db` / `flow.db`）⇒ 整文件跳过 + WARN（见 docs/ADR.md 2026-11-26 条）。
-- Runtime carrier only. On another known carrier db the whole file is skipped (WARN).
--
-- 背景 · Why: 飞书入口的身份键从 open_id 改成跨应用统一的 uid 后，所有智能体看到
-- 同一个 user_id ⇒ 只按 user_id 找会话必然串号（新建的智能体读到默认智能体（牧羊人）
-- 的会话）。会话的「同一段对话」必须由三维共同定义：
--     profile_id = 哪个智能体 · user_id = 谁 · chat_id = 哪个对话
-- Because every agent now sees the same uid, a session is only "the same
-- conversation" when agent, user AND chat all match.
--
-- Design: docs/design/session-and-memory.md

-- === 1. sessions 补 chat_id（行为空串 = 旧行没有这个维度，**不回填**）===
-- 旧行没有可靠的 chat 来源（messages 不存 chat_id），猜一个等于把脏数据固化
-- ⇒ 保持 ''，它们不会被三维查询命中（fail-closed，宁可开新会话也不串号）。
-- Legacy rows keep chat_id='' deliberately: guessing the chat would freeze bad
-- data into the schema. They simply never match a scoped lookup.
ALTER TABLE sessions ADD COLUMN chat_id TEXT DEFAULT '';

CREATE INDEX IF NOT EXISTS idx_sessions_scope
    ON sessions(profile_id, user_id, chat_id, updated_at);

-- === 2. session_bindings：联合主键 = 智能体 + 身份 ===
-- ⚠️ 下一代结构见 028：主键再补 chat_type（(profile_id, user_id, chat_type)）——
--    这一版建的表在 028 里会被重建。保留本段只为「按版本顺序重放迁移」可复现。
-- ⚠️ Superseded by 028: the primary key gains chat_type there. Kept for replay.
-- 新鲜安装建的就是新结构。**老库的换表由 gateway 自愈路径完成**
-- （``SessionManager._ensure_binding_table``）—— 它必须记「作废了多少条」的日志，
-- 而 SQL 迁移没有日志出口。老表（user_id PRIMARY KEY）无法 ALTER 主键，只能重建。
-- Fresh installs get the new shape here. Rebuilding an old table (and logging how
-- many bindings were invalidated) happens in the gateway self-heal path, because
-- that path can log; SQL migrations cannot.
CREATE TABLE IF NOT EXISTS session_bindings (
    profile_id TEXT NOT NULL DEFAULT '',
    user_id    TEXT NOT NULL,
    session_id TEXT NOT NULL,
    updated_at TEXT NOT NULL DEFAULT (datetime('now','localtime')),
    PRIMARY KEY (profile_id, user_id)
);

-- === 3. 顺手清理：空 profile 且 0 条消息的残留会话 ===
-- 启动路径（就绪通知 / 系统入站）走「先建会话 → 路由 → 回填 profile」，路由没返回
-- profile 时回填被跳过 ⇒ 每次启动留一行空壳。它们没有被任何人读过，删掉不损失内容。
-- Empty-profile sessions with zero messages are startup residue (created before
-- routing, never backfilled). Nothing was ever written into them.
DELETE FROM sessions
 WHERE profile_id = ''
   AND COALESCE(message_count, 0) = 0
   AND ended_at IS NULL
   AND NOT EXISTS (SELECT 1 FROM messages m WHERE m.session_id = sessions.id);
