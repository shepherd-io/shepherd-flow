-- 033: 消息去重台账 —— 已处理完成的消息 ID（seen_message_ids）
-- Message dedup ledger: message ids already processed to completion.
--
-- carrier-db: runtime
--
-- 载体 · Carrier: 本文件的 DDL 只挂在**运行时库**（`runtime.db`），不属于
-- `memory.db`（迁移账本库）也不属于 `flow.db`。拿它去跑别的已知载体库会被
-- `MigrationRunner` 整文件跳过 + WARN（ADR 2026-11-26）。Runtime carrier only.
--
-- 背景 · Why:
--   飞书 WebSocket 在未收到确认时会**重投**同一条消息；去重以「处理完成」为
--   边界（见 docs/design/message-reliability.md §四）。已处理完成的 message_id
--   落在这张表里，网关重启后重新加载 ⇒ 重投不会重复处理，中断的消息也不丢
--   （中断的消息从未写进来）。
--
--   这张表原先**全仓没有 DDL**：`gateway/run_feishu.py` 在模块导入时就
--   `SELECT message_id, platform FROM seen_message_ids`，而当时的运行时建表
--   入口 `SessionManager.ensure_schema()` 不建它 —— 首启即 `no such table`，
--   去重的持久化整层静默失效（只剩内存集合，重启后重投会被重复处理）。
--
-- 列语义 · Columns:
--   · message_id —— 平台消息 id（飞书 `om_…`）
--   · platform   —— 通道名（当前只有 `feishu`）；与 message_id 一起做主键，
--                   不同平台的同名 id 不互相顶掉
--   · seen_at    —— 处理完成的时刻（Unix 秒，REAL）。TTL 清理按它删过期行
--
-- 运行时自愈 · Runtime self-heal: `runtime.db` 不在启动时跑 `MigrationRunner`；
-- `gateway/core.py::SessionManager.ensure_schema()` 是同一份 DDL 的运行时副本
-- （网关启动即幂等建出，早于 `run_feishu` 导入期加载去重状态）。两处逐字一致
-- 由 `tests/test_runtime_seen_message_ids_schema.py` 守护；本文件是可审阅契约与
-- repair 基线（`MigrationRunner(runtime.db, migrations_dir="src/shepherd/migrations-runtime").run_all()`
-- 可重放，幂等）。
--
-- Design: docs/design/message-reliability.md

CREATE TABLE IF NOT EXISTS seen_message_ids (
    message_id  TEXT NOT NULL,
    platform    TEXT NOT NULL DEFAULT 'feishu',
    seen_at     REAL NOT NULL,
    PRIMARY KEY (message_id, platform)
);

CREATE INDEX IF NOT EXISTS idx_seen_at ON seen_message_ids(seen_at);
