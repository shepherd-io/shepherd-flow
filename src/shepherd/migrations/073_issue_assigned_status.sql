-- 073: Issue layer `assigned` status — 第 8 个内置状态 + 两条策略边 + 两条角色行 + 回填（0.8.2 · #540）
-- Issue status `assigned`: 8th builtin status, start_assigned / resolve_assigned edges, backfill
--
-- 对应设计：docs/design/issue-assigned-and-request-audit.md §一 / §1.6（0.8.2 · #540）
-- 对应代码：src/shepherd/flow/db.py（_ensure_workflow_foundation 的 seed 同构副本 +
--           _ensure_issue_assigned_status 运行时自愈，schema_flags.issue_assigned_status_v1）
--           src/shepherd/flow/workflow_config.py（BUILTIN_STATUS_KEYS 7 → 8）
--           src/shepherd/flow/status_policy.py（_BUILTIN_DEFAULT_TRANSITIONS 14 → 16）
--           src/shepherd/flow/commands.py（唯一投影写手 _project_issue_status）
--           src/shepherd/api/status_semantics.py（story 字典 + SEMANTICS_VERSION）
--           src/shepherd/flow/lifecycle_vocabulary.py（回落词表）
--
-- requires-table: issues, flow_tasks, workflow_statuses, workflow_transitions, workflow_transition_roles
--
-- 为什么需要：
--   * `assigned` = Issue 下有任务已指派给某人、但没有任何任务处于 in_progress
--     （有主、未开工）。它不是手工迁移态，只能由投影写手写（运维例外：correct_status）。
--   * 默认策略只新增两条「人做的迁移」边：start_assigned（assigned → in_progress, start）
--     与 resolve_assigned（assigned → resolved, resolve），角色同为 handler（与
--     start_open / resolve_open 同档）。**不加 open → assigned 边**（那是投影写入）。
--   * 回填只做 open → assigned（不做 open → in_progress：那是执行态，迁移不猜）；
--     同时修 #539 漏网：create_issue 建带 assignee 的任务时漏写 task.status
--     （落库默认 open），把这类 `open + 有主` 的任务行扶正为 assigned。
--
-- 幂等 / 升级窗口安全：
--   * seed 一律 INSERT OR IGNORE（按主键去重）；回填 UPDATE 带 WHERE status 条件
--     （重跑零变化）。
--   * 回填不发事件（迁移不是一次动作、没有 actor）；只 bump issues.revision + 1，
--     让持 If-Match 的客户端看到变化。
--   * 🔴 生产 flow.db 不跑 MigrationRunner：运行时由 flow/db.py::ensure_schema() 自愈
--     （_ensure_issue_assigned_status，schema_flags 一次性标记；与同族 seed / 回填
--     _WORKFLOW_FOUNDATION_SEED_SQL 逐行同构 —— 改一处要改两处）。
--   * 回滚：旧代码在 assigned 上会 invalid_transition ⇒ 升级说明给回滚 SQL
--     （UPDATE issues SET status = 'open', revision = revision + 1 WHERE status = 'assigned'）
--     + 撤本文件的三类 seed 行。

-- 1) 第 8 个内置状态
INSERT OR IGNORE INTO workflow_statuses (key, label, category, semantic, builtin, revision)
  VALUES ('assigned', 'Assigned', 'todo', 'assigned', 1, 1);

-- 2) 两条边（assigned 的 start / resolve）与两条 handler 角色行
INSERT OR IGNORE INTO workflow_transitions
  (policy_key, transition_key, from_status, to_status, effect, allow_any_developer, require_reason)
  VALUES ('default', 'start_assigned',   'assigned', 'in_progress', 'start',   0, 0),
         ('default', 'resolve_assigned', 'assigned', 'resolved',    'resolve', 0, 0);
INSERT OR IGNORE INTO workflow_transition_roles (policy_key, transition_key, role_key)
  VALUES ('default', 'start_assigned', 'handler'),
         ('default', 'resolve_assigned', 'handler');

-- 3) 回填 · 修 #539 漏网（create_issue 产生的 open + assignee 任务）
UPDATE flow_tasks SET status = 'assigned'
 WHERE status = 'open' AND TRIM(COALESCE(assignee, '')) <> '';

-- 4) 回填 · 只做 open -> assigned（不做 open -> in_progress：那是执行态，迁移不猜）
UPDATE issues SET status = 'assigned', revision = revision + 1,
       updated_at = datetime('now', 'localtime')
 WHERE status = 'open'
   AND id IN (SELECT DISTINCT issue_id FROM flow_tasks WHERE status = 'assigned');
