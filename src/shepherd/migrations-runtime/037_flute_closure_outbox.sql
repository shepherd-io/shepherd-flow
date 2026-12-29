-- 037: 牧笛收尾声明的持久 outbox —— 中断回合的收尾补投（#306）
-- Durable outbox for Flute closure declarations: replay interrupted turns on startup.
--
-- carrier-db: runtime
--
-- 载体 · Carrier: 本文件的 DDL 只挂在**运行时库**（`runtime.db`），不属于
-- `memory.db`（迁移账本库）也不属于 `flow.db`。拿它去跑别的已知载体库会被
-- `MigrationRunner` 整文件跳过 + WARN（ADR 2026-11-26）。Runtime carrier only.
--
-- 背景 · Why:
--   `declare_closure` 的声明状态原先只在 `src/shepherd/flute_closure.py` 的模块级
--   dict 里（进程内、回合级）。回合边界（唯一的写者 `write_declared_closures`）
--   还没跑，进程就被 SIGTERM / 硬杀 ⇒ 声明随进程消失、对端永远等不到回执，新进程
--   的可见面也看不到该会话欠着一条收尾（GitHub #306）。
--   `turn_journal`（迁移 034）只记回合本体（用户消息 / 工具轨迹 / 部分输出），
--   没记 closure_type / target / body —— 无法从中恢复要写什么。
--
--   这张表 = 声明的**持久意图**：`declare_closure` 在本回合绑定台账（turn_id /
--   profile / runtime.db）时把**最后一次声明** upsert 进来；回合边界写出成功标
--   `delivered`，失败 `attempts+1`；启动时 `replay_pending_closures` 只对
--   `turn_journal.status = 'interrupted'` 的行，用**同一把** `msg_id`
--   （= stable_msg_id：会话 + 收尾类型 + 正文）幂等补投，服务端同键只处理一次。
--
-- 列语义 · Columns:
--   · profile_id       —— 智能体 profile（共享 runtime.db 时按它隔离）
--   · peer_key         —— 规范对端键（`flute_target.state_key` 第一维）
--   · conversation_id  —— 会话号（状态键第二维；空串 = 按对端兜底槽）
--   · target           —— 寻址用的原始目标（去前缀后）
--   · closure_type     —— deliver / answer（已按别名归一）
--   · body / story_id  —— 声明正文与脉络锚点
--   · msg_id           —— 幂等键（跨重试 / 跨重启稳定）
--   · turn_id          —— 声明所在回合（关联 `turn_journal.turn_id`）
--   · status           —— pending / delivered / abandoned
--   · attempts         —— 写出失败累计次数（达到上限 ⇒ abandoned）
--   · last_error       —— 最近一次写出失败原因（截断）
--   · created_at / updated_at / delivered_at —— 时序
--
--   主键 = (profile_id, peer_key, conversation_id)：与内存声明表同键同语义
--   （同会话最后一次声明为准，后声明覆盖前声明）。
--
-- 运行时自愈 · Runtime self-heal: `runtime.db` 不在启动时跑 `MigrationRunner`；
-- `flute_closure.py::ClosureOutbox.ensure_schema()` 执行同一份 DDL
-- （`flute_closure.py::CLOSURE_OUTBOX_DDL`）；两处逐句一致由
-- `tests/test_flute_closure_durability.py` 守护。
--
-- 旧数据兼容 · Legacy: 纯增量建表（IF NOT EXISTS）—— 老 runtime.db 直接补表，
-- 既有中断回合（无 outbox 行）不被重放，行为不变。
--
-- Design: docs/design/flute-adapter.md §3.10

CREATE TABLE IF NOT EXISTS flute_closure_outbox (
    profile_id       TEXT NOT NULL DEFAULT '',
    peer_key         TEXT NOT NULL,
    conversation_id  TEXT NOT NULL DEFAULT '',
    target           TEXT NOT NULL DEFAULT '',
    closure_type     TEXT NOT NULL DEFAULT 'deliver',
    body             TEXT NOT NULL DEFAULT '',
    story_id         TEXT NOT NULL DEFAULT '',
    msg_id           TEXT NOT NULL DEFAULT '',
    turn_id          TEXT NOT NULL DEFAULT '',
    status           TEXT NOT NULL DEFAULT 'pending',
    attempts         INTEGER NOT NULL DEFAULT 0,
    last_error       TEXT NOT NULL DEFAULT '',
    created_at       TEXT NOT NULL DEFAULT (datetime('now','localtime')),
    updated_at       TEXT NOT NULL DEFAULT (datetime('now','localtime')),
    delivered_at     TEXT,
    PRIMARY KEY (profile_id, peer_key, conversation_id)
);

CREATE INDEX IF NOT EXISTS idx_flute_closure_outbox_status ON flute_closure_outbox(profile_id, status);
