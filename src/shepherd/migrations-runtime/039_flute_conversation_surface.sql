-- 039: 牧笛会话义务状态的持久读模型 —— 当前由谁欠下一步（#307）
-- Durable conversation surface for Flute A2A sessions: who owes the next step.
--
-- carrier-db: runtime
--
-- 载体 · Carrier: 本文件的 DDL 只挂在**运行时库**（`runtime.db`），不属于
-- `memory.db`（迁移账本库）也不属于 `flow.db`。拿它去跑别的已知载体库会被
-- `MigrationRunner` 整文件跳过 + WARN（ADR 2026-11-26）。Runtime carrier only.
--
-- 背景 · Why:
--   `flute_closure` 的 `_awaiting` / `_unclosed` / `_round_open` 都是模块级 dict
--   （进程内），`visible_surface()` 只读内存 ⇒ 进程重启即丢，「该会话还欠一条收尾 /
--   在等对端回话」这件事在重启后看不见（GitHub #307）。
--   迁移 037 的 `flute_closure_outbox` 保存的是**收尾声明**（pending/delivered/
--   abandoned），没有 open / awaiting_feedback 这两个义务状态 —— 不能直接当读面。
--
--   这张表 = 会话义务的**持久读模型**：一行 = 一个会话**当前**由谁欠下一步。
--   状态只由现有 `flute_closure` 状态机写手更新（写穿：内存照旧是热路径，状态迁移
--   同时 upsert / delete 本表），不新增第二套业务语义。状态迁移覆盖 / 删除，不保存
--   历史流水；**不存消息正文**。
--
-- 列语义 · Columns:
--   · profile_id       —— 智能体 profile（共享 runtime.db 时按它隔离）
--   · peer_key         —— 规范对端键（`flute_target.state_key` 第一维）
--   · conversation_id  —— 会话号（状态键第二维；空串 = 按对端兜底槽）
--   · target           —— 寻址用的原始目标（去前缀后；**不参与键**）
--   · state            —— open（回合进行中）/ unclosed（本方欠收尾）/
--                         awaiting_feedback（已发 feedback，等对端 reply）
--   · story_id         —— 脉络锚点（待答时记下的那一个）
--   · reason           —— 状态原因（no-declaration / replay-failed / replay-abandoned /
--                         process-restart）
--   · turn_id          —— 最近一次状态迁移所在的回合（关联 `turn_journal.turn_id`）
--   · since            —— 进入**当前状态**的时间（同状态重复 upsert 不重置）
--   · updated_at       —— 最近一次状态迁移时间（**不是**精确最后消息时间）
--
--   主键 = (profile_id, peer_key, conversation_id)：与 `flute_closure` 的内存状态表
--   同键同语义（键空间只有 `flute_target.state_key` 一份，不在读面另造键）。
--   索引 = (profile_id, state, updated_at)：只读面按 profile 过滤、按最久的义务优先排。
--
-- 运行时自愈 · Runtime self-heal: `runtime.db` 不在启动时跑 `MigrationRunner`；
-- `flute_surface.py::SurfaceStore.ensure_schema()` 执行同一份 DDL
-- （`flute_surface.py::SURFACE_DDL`）；两处逐句一致由
-- `tests/test_flute_conversation_surface.py` 守护。只读 CLI **不建表**（表缺失 ⇒ 明确
-- 报「迁移 039 未应用」，不静默当空）。
--
-- 旧数据兼容 · Legacy: 纯增量建表（IF NOT EXISTS）—— 老 runtime.db 首次写穿时补表，
-- 既有进程内存行为不变；网关启动回灌时残留 `open` 行转 `unclosed`
-- （reason = process-restart）。
--
-- Design: docs/design/flute-adapter.md §3.11

CREATE TABLE IF NOT EXISTS flute_conversation_surface (
    profile_id       TEXT NOT NULL DEFAULT '',
    peer_key         TEXT NOT NULL,
    conversation_id  TEXT NOT NULL DEFAULT '',
    target           TEXT NOT NULL DEFAULT '',
    state            TEXT NOT NULL CHECK (state IN ('open', 'unclosed', 'awaiting_feedback')),
    story_id         TEXT NOT NULL DEFAULT '',
    reason           TEXT NOT NULL DEFAULT '',
    turn_id          TEXT NOT NULL DEFAULT '',
    since            TEXT NOT NULL DEFAULT (datetime('now','localtime')),
    updated_at       TEXT NOT NULL DEFAULT (datetime('now','localtime')),
    PRIMARY KEY (profile_id, peer_key, conversation_id)
);

CREATE INDEX IF NOT EXISTS idx_flute_conversation_surface_state
    ON flute_conversation_surface(profile_id, state, updated_at);
