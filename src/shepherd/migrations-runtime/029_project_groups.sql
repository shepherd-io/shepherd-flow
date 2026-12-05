-- 029: 群 → 项目绑定 —— project_groups（chat_id 主键，一群一项目）
-- Group → project binding: one chat, one project (v1); chat_id is the key.
--
-- carrier-db: runtime
--
-- 载体 · Carrier: 本文件的 DDL 挂**运行时库**（`runtime.db`）的 `project_groups`，
-- 不属于 `memory.db`（迁移账本库）也不属于 `flow.db`。跑错库不是「无事可做」而是
-- 事故（会在错库建表），故文件头声明载体：`MigrationRunner` 对已知的其他载体库
-- 整文件跳过 + WARN（见 docs/ADR.md 2026-11-26 条）。Runtime carrier only.
--
-- 背景 · Why: 会话与记忆回答「谁在哪儿说话」，回答不了「这个群在为哪个项目干活」。
-- 项目是数据隔离的命名空间（项目删档 / 权限 / 统计），归属必须落库、可解析
-- （`chat_id → project_id`）、可审计（`bound_by` + `bound_at`）。
-- A session says who spoke where; only this table says what the group works for.
--
-- 列语义 · Columns:
--   · chat_id    —— 飞书群 id（PK ⇒ 一群一项目；多项目将来改联合唯一，读口径不变）
--   · project_id —— 指向 `flow.db.projects.id`。**跨库外键做不到**，项目存在性由
--                   应用层校验（工具拒绝绑定不存在的项目），不在 DDL 里造假外键。
--   · bound_by   —— 操作人（`human:<open_id>`）。NOT NULL：**不允许匿名绑定**，
--                   审计要能回答「谁绑的」。
--   · bound_at   —— 绑定时刻（本地时间，与 runtime.db 其他表同口径）。
--   · note       —— 人类原话摘要 / 备注（可选，空串）。
--
-- 写入侧 · Write path: `gateway/project_binding.py`（bind / unbind / resolve）。
-- 运行时自愈：runtime.db 不在启动时跑 MigrationRunner，`project_binding.SCHEMA_SQL`
-- 是同一份 DDL 的运行时副本；两处逐字一致由 `tests/test_project_binding.py` 守护。
-- 本文件是可审阅契约与 repair 基线（`MigrationRunner(runtime.db,
-- migrations_dir="src/shepherd/migrations-runtime").run_all()` 可重放，幂等）。
--
-- Design: docs/design/project-binding.md

CREATE TABLE IF NOT EXISTS project_groups (
    chat_id    TEXT PRIMARY KEY,
    project_id TEXT NOT NULL,
    bound_by   TEXT NOT NULL,
    bound_at   TEXT NOT NULL DEFAULT (datetime('now','localtime')),
    note       TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_project_groups_project
    ON project_groups(project_id);
