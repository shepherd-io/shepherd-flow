-- 030: 群话题会话键 = `profile × project × topic` + 消息发言人
-- Group-topic session key gains the project domain; messages carry their sender.
--
-- carrier-db: runtime
--
-- 载体 · Carrier: 本文件的 DDL 全挂在**运行时库**（`runtime.db`）的 `sessions` /
-- `messages` / 会话绑定表上，不属于 `memory.db`（迁移账本库）也不属于 `flow.db`。
-- 跑错库不是「无事可做」而是**事故**（会在错库建表），故 `MigrationRunner` 对已知的
-- 其他载体库整文件跳过 + WARN（见 docs/ADR.md 2026-11-26 条）。Runtime carrier only.
--
-- 背景 · Why:
--   1. **群话题是多人共享的一段对话**。旧键 `(profile, user, chat, topic)` 把同一个
--      话题按人拆成 N 段会话 ⇒ A 说的 B 看不见，群里「同一个话题」事实上不连续。
--      项目（`project_groups`，029）给了可界定的命名空间 ⇒ 新键
--      `(profile, project, topic)`：谁在说话改由**消息级**的发起人字段回答。
--      未绑定项目 ⇒ 没有项目域 ⇒ 回落现有键（per-user），行为与接线前逐字一致。
--   2. **旧会话可读不可续**。升级前按人拆开的话题会话不删：封存时写
--      `end_reason='scope_change'`（只置 `ended_at`，消息一条不动），历史照样能读，
--      但解析路径不再命中它们。
--   3. **话题只属于一个群**。会话键里没有 `chat_id`（chat 由 `topic_chat_binding`
--      反查）；同一个 `topic_id` 出现在两个群里 = 两边争用同一段会话 ⇒ 串群。
--      故 `topic_chat_binding` 做一致性校验（网关侧不一致即拒绝 + 告警）。
--
-- 列语义 · Columns:
--   · `messages.sender_id`    —— 平台侧发言人 id（飞书 `open_id`；与 `human:<open_id>` 同源）
--   · `messages.sender_name`  —— 显示名（平台给才填；空串 = 只知道 id）
--   · `messages.sender_type`  —— `user` / `bot` / `app`（飞书语义）
--   · `sessions.project_id`   —— 项目域（`flow.db.projects.id`；跨库外键做不到，
--                                存在性由应用层校验）。老行 `''` = 无项目域，不回填
--   · `sessions.generation`   —— 同一作用域下第几段会话（旧行默认 1）。封存只置
--                                `ended_at`，世代让「这是第几段」可查
--   · `sessions.chat_id`      —— 027 已有；本文件不重复添加（迁移器会按列存在性跳过）
--
-- 运行时自愈 · Runtime self-heal: `runtime.db` 不在启动时跑 `MigrationRunner`；
-- `SessionManager`（`gateway/core.py`）在 `_ensure_binding_table` 里幂等补列 / 建表，
-- 与本文逐字同构（`tests/test_session_key.py` 用 PRAGMA 逐列比对两边的形状）。
-- 本文件是可审阅契约与 repair 基线（`MigrationRunner(runtime.db,
-- migrations_dir="src/shepherd/migrations-runtime").run_all()` 可重放，幂等）。
--
-- Design: docs/design/session-and-memory.md §2.1.2

-- === 1. 消息发言人（共享会话只能靠它认人）===
ALTER TABLE messages ADD COLUMN sender_id TEXT NOT NULL DEFAULT '';
ALTER TABLE messages ADD COLUMN sender_name TEXT NOT NULL DEFAULT '';
ALTER TABLE messages ADD COLUMN sender_type TEXT NOT NULL DEFAULT '';

-- === 2. 会话的项目域与世代 ===
-- ⚠️ `sessions.topic_id` 从没有迁移文件建过（群聊止损那一版只走网关自愈路径
-- ``_ensure_session_scope_columns``）。本文件的下一条索引要用它 ⇒ 先幂等补列：
-- 迁移器对 ``ADD COLUMN`` 按列存在性跳过，生产库（网关已跑过）这里无事可做，
-- 纯 SQL 重放库则补齐形状。**这条不改变任何既有取值**（老行默认 ''）。
ALTER TABLE sessions ADD COLUMN topic_id TEXT DEFAULT '';
ALTER TABLE sessions ADD COLUMN project_id TEXT DEFAULT '';
ALTER TABLE sessions ADD COLUMN generation INTEGER NOT NULL DEFAULT 1;

CREATE INDEX IF NOT EXISTS idx_sessions_project_scope
    ON sessions(profile_id, project_id, topic_id, updated_at);

-- === 3. 群话题 × 项目（共享会话绑定）===
CREATE TABLE IF NOT EXISTS session_shared_bindings (
    profile_id TEXT NOT NULL DEFAULT '',
    project_id TEXT NOT NULL,
    chat_id    TEXT NOT NULL DEFAULT '',
    topic_id   TEXT NOT NULL,
    session_id TEXT NOT NULL,
    updated_at TEXT NOT NULL DEFAULT (datetime('now','localtime')),
    PRIMARY KEY (profile_id, project_id, topic_id)
);

-- === 4. 话题 → 群 的唯一归属（一致性校验）===
CREATE TABLE IF NOT EXISTS topic_chat_binding (
    topic_id TEXT PRIMARY KEY,
    chat_id  TEXT NOT NULL,
    bound_at TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);
