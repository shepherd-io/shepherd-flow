-- 034: 在途回合台账 —— SIGTERM 中断回合的持久化记录（turn_journal）
-- In-flight turn journal: durable record for turns interrupted by shutdown.
--
-- carrier-db: runtime
--
-- 载体 · Carrier: 本文件的 DDL 只挂在**运行时库**（`runtime.db`），不属于
-- `memory.db`（迁移账本库）也不属于 `flow.db`。拿它去跑别的已知载体库会被
-- `MigrationRunner` 整文件跳过 + WARN（ADR 2026-11-26）。Runtime carrier only.
--
-- 背景 · Why:
--   会话消息原先只在回合**正常结束**后由 `GatewayCore._finalize_profile_session()`
--   落库；`run_feishu._shutdown_handler()` 在 SIGTERM 后 3 秒 `os._exit(0)`，
--   没有任何会话状态 flush。回合跑到一半被 SIGTERM 打断 ⇒ 用户消息、工具轨迹、
--   部分回复全部丢失，重启后会话回到上一轮，而外部副作用已经发生（GitHub #172）。
--
--   这张表在回合进行中增量落盘（用户消息 / 工具轨迹摘要 / 部分模型输出 /
--   模型轮次），由 `gateway/turn_journal.py::TurnJournal` 读写；
--   关闭时 flush 为 `interrupted`（含原因），启动时把残留 `in_flight`
--   对账成 `interrupted`，下一回合把摘要作为提示注入上下文（避免重复副作用）。
--
-- 列语义 · Columns:
--   · turn_id           —— 回合 id（uuid hex，主键）
--   · session_id        —— 会话 id（`sessions.id`）
--   · profile_id        —— 智能体 profile
--   · status            —— in_flight / completed / interrupted
--   · interrupt_reason  —— 中断原因（sigterm / process_restart …）
--   · user_content      —— 本轮用户消息（截断）
--   · steer_text        —— 回合中途注入的用户补充（steer）
--   · partial_content   —— 最近一次非空模型输出（部分回复 / 过程叙述）
--   · assistant_content —— 正常完成时的最终回复
--   · tool_trace        —— JSON 数组：已执行工具 [{tool, ok, ms}]
--   · tool_count        —— 已执行工具计数
--   · model_turns       —— 已发生的模型轮次
--   · origin / sender_* —— 入站来源与发言人
--   · started_at / updated_at / ended_at / surfaced_at —— 时序与已注入标记
--
-- 运行时自愈 · Runtime self-heal: `runtime.db` 不在启动时跑 `MigrationRunner`；
-- `gateway/core.py::SessionManager.ensure_schema()` 执行同一份 DDL
-- （`gateway/turn_journal.py::TURN_JOURNAL_DDL` 的运行时副本）；两处逐字一致
-- 由 `tests/test_turn_journal.py` 守护。
--
-- Design: docs/design/message-reliability.md §十三

CREATE TABLE IF NOT EXISTS turn_journal (
    turn_id          TEXT PRIMARY KEY,
    session_id       TEXT NOT NULL,
    profile_id       TEXT NOT NULL DEFAULT '',
    status           TEXT NOT NULL DEFAULT 'in_flight',
    interrupt_reason TEXT NOT NULL DEFAULT '',
    user_content     TEXT NOT NULL DEFAULT '',
    steer_text       TEXT NOT NULL DEFAULT '',
    partial_content  TEXT NOT NULL DEFAULT '',
    assistant_content TEXT NOT NULL DEFAULT '',
    tool_trace       TEXT NOT NULL DEFAULT '[]',
    tool_count       INTEGER NOT NULL DEFAULT 0,
    model_turns      INTEGER NOT NULL DEFAULT 0,
    origin           TEXT NOT NULL DEFAULT '',
    sender_id        TEXT NOT NULL DEFAULT '',
    sender_name      TEXT NOT NULL DEFAULT '',
    sender_type      TEXT NOT NULL DEFAULT '',
    sender_uid       TEXT NOT NULL DEFAULT '',
    started_at       TEXT NOT NULL DEFAULT (datetime('now','localtime')),
    updated_at       TEXT NOT NULL DEFAULT (datetime('now','localtime')),
    ended_at         TEXT,
    surfaced_at      TEXT
);

CREATE INDEX IF NOT EXISTS idx_turn_journal_session ON turn_journal(session_id, status);
CREATE INDEX IF NOT EXISTS idx_turn_journal_status ON turn_journal(status);
