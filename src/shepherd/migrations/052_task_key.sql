-- 052: Task 标识（flow_tasks.task_key）与项目级 Task 序列（project_task_seq）
-- Task key · kernel-issued human-readable Task number, allocated per project at INSERT
--
-- 对应设计：docs/design/work-item-status-and-roles.md §8.8
--           docs/contracts/api-v1.yaml（Task.task_key / project task settings）
-- 对应代码：src/shepherd/flow/task_keys.py（取号 / 格式化 / 读侧兜底）
--           src/shepherd/flow/db.py（运行时自愈副本 + create_task 分配）
--           src/shepherd/flow/commands.py（create_issue phases 分配 + _read_task id-or-key）
--
-- requires-table: flow_tasks, projects
--
-- 为什么需要：
--   * Task 原本只有不透明的 ``task-<uuid8>``，文件名 / 分支名 / commit subject 写不进去；
--     仓库只能自己编一套号，与 kernel 的无从对账。
--   * ``task_key`` = 项目内可读编号：默认 ``T-00-001``，999 进位 ``T-00-999`` → ``T-01-001``；
--     由 ``project_task_seq`` 按项目序列分配，**建 Task 时同事务落库**（失败不占号）。
--   * 格式受约束（项目级 prefix / padding 设置），**没有**自由文本 external_task_key。
--   * 编号一经写入不可改（触发器 ``trg_task_key_immutable``）。
--
-- 口径：
--   * ``flow_tasks.task_key TEXT NULL`` —— 存量行保持 NULL（不追溯回填），解析回落到 id。
--   * ``flow_tasks.project_id`` —— 建 Task 时从所属 Issue 复制；唯一索引按 (project_id, task_key)，
--     部分索引只约束已发号的行（``WHERE task_key IS NOT NULL``）。
--   * ``project_task_seq.next_value`` = **下一条将发出的号**（1 起始）；存量手工编号项目由
--     一次性 seed 命令显式指定（``project seed-task-seq --next-value N``）。
--   * 项目设置（``projects``）：``task_key_mode`` 默认 ``auto``（``off`` 不发号、不建 sequence 行，
--     但仍可建 Task）；``task_key_prefix`` 默认 ``T``；``task_key_padding`` 默认 3；
--     ``task_required`` 默认 1（新 Issue 至少要有一个 Task；存量零 Task Issue 允许 legacy 读取）。
--   * 值域校验在应用层（``task_keys.normalize_*``）与读侧兜底（``*_of``）—— 与
--     ``projects.operating_mode`` 同一纪律：老库 ALTER 补列不重跑表级 CHECK。
--
-- 旧库兼容：ADD COLUMN 重复执行会 duplicate column ⇒ 由 ``flow/db.py`` 的
--   「先查列再 ALTER」闸门（``_RUNTIME_COLUMN_DDL``）与 MigrationRunner 的存在性预检挡住。
--   🔴 生产 flow.db 不跑 MigrationRunner：运行时由 ``flow/db.py::ensure_schema()`` 自愈
--      （列走 ``_RUNTIME_COLUMN_DDL``，表 / 索引 / 触发器走 ``_ensure_state_integrity_schema``）。
--      本文件是同一件事的可审阅契约与 repair 基线 —— **改一处要改两处**。

ALTER TABLE flow_tasks ADD COLUMN task_key TEXT;
ALTER TABLE flow_tasks ADD COLUMN project_id TEXT NOT NULL DEFAULT '';
ALTER TABLE projects ADD COLUMN task_key_mode TEXT NOT NULL DEFAULT 'auto';
ALTER TABLE projects ADD COLUMN task_key_prefix TEXT NOT NULL DEFAULT 'T';
ALTER TABLE projects ADD COLUMN task_key_padding INTEGER NOT NULL DEFAULT 3;
ALTER TABLE projects ADD COLUMN task_required INTEGER NOT NULL DEFAULT 1;

CREATE TABLE IF NOT EXISTS project_task_seq (
    project_id  TEXT PRIMARY KEY,
    next_value  INTEGER NOT NULL DEFAULT 1
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_ft_task_key
    ON flow_tasks(project_id, task_key)
    WHERE task_key IS NOT NULL;

CREATE TRIGGER IF NOT EXISTS trg_task_key_immutable
BEFORE UPDATE OF task_key ON flow_tasks
WHEN OLD.task_key IS NOT NULL AND NEW.task_key IS NOT OLD.task_key
BEGIN
    SELECT RAISE(ABORT, 'task_key_immutable');
END;
