-- 067: 0.7.0 / #432 M0 · 事件自动化基础层（automation foundation）
-- Event automation foundation: rules, terminal run log, runner state + lease
--
-- 对应设计：docs/design/event-automation.md（事件触发条件执行 · 详细设计 v1）
--           §5.1 automation_rules / §9.1 automation_runs / §3.4 runner 游标与租约
--           §11.1 GET/POST /v1/projects/{projectId}/automation-rules 及事件目录
-- 对应代码：src/shepherd/flow/db.py（RUNTIME_REQUIRED_TABLES / _ensure_state_integrity_schema
--           与迁移逐字同构）
--           src/shepherd/flow/automation_events.py（事件目录 / 信封）
--           src/shepherd/flow/automation_actions.py（动作闭集）
--           src/shepherd/flow/automation_rules.py（规则校验）
--           src/shepherd/flow/automation_condition.py（条件求值）
--           src/shepherd/flow/automation_refs.py（0.6 静态引用校验）
--
-- requires-table: projects
--
-- 为什么需要：
--   * #432 的 M0 先把**数据模型**落地：项目级声明式规则、append-only 终态 run log、
--     runner 游标与单活租约。本迁移只建表 + 索引：不写 API / CLI / runner / 动作执行
--     （它们属于 M1 / M2），不 seed、不回填 —— 空表 = 没有规则 = 0.6 行为零变化。
--   * 规则是 0.6 workflow 配置的**上层消费者**：不进 workflow_* 表、不新增 workflow
--     状态 / 迁移 / Issue 角色，也不把 automation 写进 workflow_roles。本迁移不碰任何
--     既有表（无 ALTER TABLE）。
--
-- 口径：
--   * ``automation_rules``：id 为 ``rule_<hex>``（服务端生成）；``project_id`` 同项目内
--     隔离（外键 → projects ON DELETE CASCADE：规则随项目删除，与项目级配置同寿命）。
--     ``enabled`` 0/1（默认 1）；``rule_revision`` 每次成功修改 +1（首次 1）；
--     ``trigger_json`` / ``condition_json`` / ``actions_json`` 存规范化 JSON；
--     ``start_after_event_id`` 是规则激活边界（防止对创建前的历史事件补跑）；
--     ``disabled_reason`` / ``consecutive_failures`` 供自动停用；``deleted_at_ms`` 软删除。
--   * ``automation_runs``：append-only 终态 run log（不更新、不删除）；唯一
--     ``(rule_id, event_id)`` —— 同一规则对同一事件最多一条终态 run，失败也占位
--     （v1 不自动重试）。``rule_name`` 是快照（规则改名 / 软删后 run 记录自解释）；
--     ``actions_json`` 存本次动作计划与逐动作结果。**不给 project_id / rule_id 加外键**：
--     run 历史必须比规则 / 项目活得更久（审计保留）。
--   * ``automation_runner_state``：runner 游标与可观测字段（一行，``runner_name='automation'``）。
--   * ``automation_runner_lease``：单活租约（``lease_name='automation'``；embedded 与
--     standalone 共用同一个租约名，靠数据库写锁串行化）。语义同 cron_lease，时间用毫秒。
--   * 无 CHECK 之外的触发器：没有 trigger；没有为 automation 改任何 workflow_* 表。
--
-- 幂等 / 升级窗口安全：
--   * 建表 / 索引一律 IF NOT EXISTS；本迁移不 seed、不回填、不改存量行。
--   * 🔴 生产 flow.db 不跑 MigrationRunner：运行时由 ``flow/db.py::ensure_schema()`` 自愈
--     （表走 RUNTIME_REQUIRED_TABLES + 同构 DDL）。本文件是同一件事的可审阅契约与
--     repair 基线 —— **改一处要改两处**（DDL 与 db.py 逐字一致）。

-- ── 项目级自动化规则 ──────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS automation_rules (
  id                    TEXT PRIMARY KEY,
  project_id            TEXT NOT NULL,
  name                  TEXT NOT NULL DEFAULT '',
  description           TEXT NOT NULL DEFAULT '',
  enabled               INTEGER NOT NULL DEFAULT 1,
  rule_revision         INTEGER NOT NULL DEFAULT 1,
  trigger_json          TEXT NOT NULL DEFAULT '{}',
  condition_json        TEXT NOT NULL DEFAULT '{}',
  actions_json          TEXT NOT NULL DEFAULT '[]',
  start_after_event_id  INTEGER NOT NULL DEFAULT 0,
  disabled_reason       TEXT NOT NULL DEFAULT '',
  consecutive_failures  INTEGER NOT NULL DEFAULT 0,
  created_by            TEXT NOT NULL DEFAULT '',
  created_at_ms         INTEGER NOT NULL DEFAULT 0,
  updated_by            TEXT NOT NULL DEFAULT '',
  updated_at_ms         INTEGER NOT NULL DEFAULT 0,
  deleted_at_ms         INTEGER,
  FOREIGN KEY (project_id) REFERENCES projects(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_automation_rules_project
  ON automation_rules(project_id, created_at_ms, id);

-- ── 终态 run log（append-only；唯一 (rule_id, event_id)）────────────────
CREATE TABLE IF NOT EXISTS automation_runs (
  id                 TEXT PRIMARY KEY,
  project_id         TEXT NOT NULL DEFAULT '',
  rule_id            TEXT NOT NULL,
  rule_revision      INTEGER NOT NULL DEFAULT 0,
  rule_name          TEXT NOT NULL DEFAULT '',
  event_id           INTEGER NOT NULL,
  event_action       TEXT NOT NULL DEFAULT '',
  trigger_actor_uid  TEXT NOT NULL DEFAULT '',
  resource_type      TEXT NOT NULL DEFAULT '',
  resource_id        TEXT NOT NULL DEFAULT '',
  issue_id           TEXT NOT NULL DEFAULT '',
  status             TEXT NOT NULL CHECK (status IN ('succeeded', 'failed')),
  actions_json       TEXT NOT NULL DEFAULT '[]',
  error_code         TEXT NOT NULL DEFAULT '',
  error_message      TEXT NOT NULL DEFAULT '',
  started_at_ms      INTEGER NOT NULL DEFAULT 0,
  finished_at_ms     INTEGER NOT NULL DEFAULT 0,
  duration_ms        INTEGER NOT NULL DEFAULT 0,
  UNIQUE (rule_id, event_id)
);

CREATE INDEX IF NOT EXISTS idx_automation_runs_project
  ON automation_runs(project_id, event_id);

-- ── Runner 游标与可观测字段（一行：runner_name='automation'）─────────────
CREATE TABLE IF NOT EXISTS automation_runner_state (
  runner_name      TEXT PRIMARY KEY,
  last_event_id    INTEGER NOT NULL DEFAULT 0,
  last_tick_at_ms  INTEGER NOT NULL DEFAULT 0,
  last_error       TEXT NOT NULL DEFAULT '',
  updated_at_ms    INTEGER NOT NULL DEFAULT 0
);

-- ── Runner 单活租约（lease_name='automation'；embedded / standalone 共用）──
CREATE TABLE IF NOT EXISTS automation_runner_lease (
  lease_name     TEXT PRIMARY KEY,
  owner          TEXT NOT NULL DEFAULT '',
  expires_at_ms  INTEGER NOT NULL DEFAULT 0,
  acquired_at_ms INTEGER NOT NULL DEFAULT 0,
  renewed_at_ms  INTEGER NOT NULL DEFAULT 0
);
