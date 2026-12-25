-- 065: task_key 受审计改号通道（#326）
-- Audited task_key re-key · guard-gated exception to the immutability trigger
--
-- 对应设计：docs/design/work-item-status-and-roles.md §8.8（受审计改号通道）
--           docs/contracts/api-v1.yaml（POST /v1/tasks/{taskId}/task-key）
-- 对应代码：src/shepherd/flow/commands.py（rekey_task）
--           src/shepherd/flow/task_keys.py（validate_task_key_value）
--           src/shepherd/flow/db.py（运行时自愈副本 + 守卫表 / 触发器同构）
--           src/shepherd/api/app.py（POST /v1/tasks/{taskId}/task-key）
--
-- requires-table: flow_tasks
--
-- 为什么需要：
--   * 052 的 ``trg_task_key_immutable`` 把「值 → 另一个值」与「值 → NULL」一律拦住，
--     于是写错号 / 与仓库手工编号撞号时**没有任何受支持的修法** —— 只能删 Task 重建，
--     连带丢掉 claim / progress / delivery / 依赖与历史。
--   * 本迁移不削弱触发器，而是给它开一个**显式、原子、可审计**的例外口：守卫表
--     ``task_key_rekey_guard`` 里存在该 task 的行时才放行 UPDATE。改号命令在**同一个
--     事务**里 INSERT 守卫 → UPDATE ``task_key`` → DELETE 守卫 → 写
--     ``task.task_key_changed`` 事件，任何一步失败整笔回滚（守卫行不留残渣）。
--   * 直接 ``UPDATE flow_tasks SET task_key = …`` 仍被触发器拦（任务上没有守卫行）；
--     ``UPDATE … SET task_key = NULL`` 即使有守卫行也被拦（本版不支持清空为 NULL）。
--
-- 口径：
--   * ``task_key_rekey_guard`` 是**瞬时**表：正常状态下恒为空。残留行 = 白名单常开
--     （不可变失效）⇒ 由 ``rekey_task`` 同事务消费 + 测试断言成功 / 失败 / 回滚后皆空。
--   * 触发器仍是唯一兜底；权限、格式、唯一性校验都在命令层与 API 层，不靠触发器。
--   * ``UPDATE task_key`` 外的一律不改（不新增列 / 索引）：``task_key`` 的唯一性仍由
--     052 的 ``idx_ft_task_key(project_id, task_key) WHERE task_key IS NOT NULL`` 兜底。
--
-- 与 runtime.db 的关系：本迁移属于 flow.db 载体（``flow_tasks`` 是 flow 业务表）。
-- 生产 flow.db 不跑 MigrationRunner，运行时由 flow/db.py::ensure_schema() 自愈：
-- ``ensure_task_key_rekey_schema`` 建守卫表 + 按 sqlite_master 现状重建触发器
-- （只在缺表 / 旧谓词时写）。本文件是同一件事的可审阅契约与 repair 基线 ——
-- **改一处要改两处**（表结构与触发器 SQL 逐字一致）。
-- 旧库兼容：``CREATE TABLE IF NOT EXISTS`` + ``DROP TRIGGER IF EXISTS`` 后无条件
-- ``CREATE TRIGGER``（不许用 IF NOT EXISTS：否则旧谓词会静默留着）。

CREATE TABLE IF NOT EXISTS task_key_rekey_guard (
    task_id       TEXT PRIMARY KEY,
    actor_uid     TEXT NOT NULL DEFAULT '',
    reason        TEXT NOT NULL DEFAULT '',
    created_at_ms INTEGER NOT NULL DEFAULT 0
);

DROP TRIGGER IF EXISTS trg_task_key_immutable;
CREATE TRIGGER trg_task_key_immutable
BEFORE UPDATE OF task_key ON flow_tasks
WHEN (OLD.task_key IS NOT NULL AND NEW.task_key IS NULL)
   OR (OLD.task_key IS NOT NULL AND NEW.task_key IS NOT OLD.task_key
       AND NOT EXISTS (SELECT 1 FROM task_key_rekey_guard WHERE task_id = OLD.id))
BEGIN
    SELECT RAISE(ABORT, 'task_key_immutable');
END;
