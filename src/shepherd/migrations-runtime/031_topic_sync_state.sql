-- 031: 话题增量同步 —— 游标（topic_sync_state）+ 群成员姓名缓存（chat_members_cache）
-- Topic incremental sync: per-topic cursor + group-member name cache.
--
-- carrier-db: runtime
--
-- 载体 · Carrier: 本文件的 DDL 全挂在**运行时库**（`runtime.db`），不属于
-- `memory.db`（迁移账本库）也不属于 `flow.db`。跑错库不是「无事可做」而是**事故**
-- （会在错库建表），故 `MigrationRunner` 对已知的其他载体库整文件跳过 + WARN
-- （见 docs/ADR.md 2026-11-26 条）。Runtime carrier only.
--
-- 背景 · Why:
--   群话题里只有 @ 本 bot 的消息会进入处理，话题里其他消息智能体看不见 ⇒
--   `gateway/topic_sync.py` 在 lane 入口把话题历史补进会话。补两样东西：
--   ① 游标 —— 上次同步到哪条（增量边界只认消息 id，thread 容器不支持时间过滤）；
--   ② 姓名缓存 —— 飞书消息体**通常不回发言人姓名**，历史里只有 open_id；
--      不缓存就只能显示一串 id。
--
-- 列语义 · Columns:
--   `topic_sync_state`
--     · topic_id        —— 话题 id（飞书 `omt_…`，来自消息体原生 `thread_id`）主键
--     · chat_id         —— 话题所属群（缓存与排障用；话题只属于一个群）
--     · last_message_id —— 已同步到的最新消息 id（增量倒序翻页的停止点；
--                          空串 = 还没有边界 ⇒ 下次仍按「首次回填」预算跑）
--     · last_sync_at    —— 上次同步时刻（本地时间，与 runtime.db 其他表同口径）
--     · truncated       —— 上次是否**因页数预算用尽**而没拉全更早消息
--                          （上下文必须据此标注「更早消息未纳入」，不能假装完整）
--   `chat_members_cache`
--     · chat_id / open_id —— 主键：缓存按群隔离（同一个人在不同群显示名可能不同）
--     · name              —— 显示名（接口返回值 / 入站事件带来；没有就留空，不猜）
--     · updated_at        —— 上次改名时刻（姓名没变的重复写入不刷新它）
--
-- 运行时自愈 · Runtime self-heal: `runtime.db` 不在启动时跑 `MigrationRunner`；
-- `gateway/topic_sync.py::SCHEMA_SQL` 是同一份 DDL 的运行时副本（写入路径自愈）。
-- 两处逐字一致由 `tests/test_topic_sync.py` 守护。本文件是可审阅契约与 repair
-- 基线（`MigrationRunner(runtime.db, migrations_dir="src/shepherd/migrations-runtime").run_all()`
-- 可重放，幂等）。
--
-- Design: docs/design/topic-sync.md

CREATE TABLE IF NOT EXISTS topic_sync_state (
    topic_id        TEXT PRIMARY KEY,
    chat_id         TEXT NOT NULL DEFAULT '',
    last_message_id TEXT NOT NULL DEFAULT '',
    last_sync_at    TEXT NOT NULL DEFAULT (datetime('now','localtime')),
    truncated       INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS chat_members_cache (
    chat_id    TEXT NOT NULL,
    open_id    TEXT NOT NULL,
    name       TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL DEFAULT (datetime('now','localtime')),
    PRIMARY KEY (chat_id, open_id)
);
