-- 062: 0.6.0 / #407 M1a · 全局状态 / 角色 / 迁移策略数据模型（workflow foundation）
-- Workflow foundation: statuses, roles, presets, policies, transitions, bindings, issue_roles
--
-- 对应设计：0.6.0 设计《可编辑的状态、角色与迁移策略》(issue #407)
--           docs/design/work-item-status-and-roles.md（0.5.4 状态机基线）
-- 对应代码：src/shepherd/flow/db.py（RUNTIME_REQUIRED_TABLES / _RUNTIME_COLUMN_DDL /
--           _ensure_workflow_foundation 与迁移同构）
--
-- requires-table: issues, flow_tasks
--
-- 为什么需要：
--   * 0.5.4 把 Issue 状态迁移改成「责任身份」判定，但规则写死、全局一套。
--     0.6.0 M1a 先把**数据模型**落地：全局状态目录、Issue 角色目录、角色预设、
--     状态迁移策略（状态图 + 迁移权限矩阵）、项目策略绑定、Issue 角色分配。
--   * 本迁移**只建表 / 补列 / seed / 回填**：不动运行时判定、不加配置 API
--     （它们属于 M1b / M1c）。无配置行时运行时行为与 0.5.4 逐项相同。
--
-- 口径：
--   * 内置状态固定 7 个（open / in_progress / resolved / reviewed / accepted / reopen / done）：
--     builtin=1、不可删、不可改 key；semantic 与 0.5.4 内核语义同名；category 表示分组
--     （todo / in_progress / done —— 自定义状态只允许 todo / in_progress，不得自定义终态）。
--   * 内置角色固定 5 个（handler / reviewer / qa / pm / issue_owner）：builtin=1、不可删。
--     business_line_key 空串 = 通用角色；非空 = 该业务线专属角色（0.6.0 只允许自定义角色带）。
--   * 内置默认策略 policy_key='default'（builtin=1，只读，不可编辑）：逐项还原 0.5.4，
--     并兼容新增 PM：
--       start    -> handler      resolve -> handler
--       review   -> reviewer     qa      -> qa
--       confirm  -> issue_owner + pm（pm 仅在门禁满足时；issue_owner 保留原跨门禁路径）
--       reopen_resolved -> reviewer / reopen_reviewed -> qa
--       reopen_accepted -> **不配置角色**（固定 Verifier / 人类 Issue owner 原路径，安全边界）
--     所有迁移 allow_any_developer=0（默认关闭）；reopen 类 require_reason=1。
--   * 迁移标识统一为 `<action>_<from_status>`（例：`resolve_reopen` = reopen -> resolved；
--     `reopen_resolved` = resolved -> reopen）。
--   * issues.workflow_policy_key 默认 'default'：创建时解析出的策略 key 落到 Issue 上，
--     存量 Issue 全部回填 'default'（不改变任何 issues.status 既有值）。
--   * flow_tasks.role_key 默认 'handler'：为业务线 flow 预留；存量 Task 全部回填 'handler'。
--   * issue_roles 回填：reviewer_uid -> reviewer、qa_uid -> qa、owner -> issue_owner、
--     assignee -> handler（空值/纯空白不建行）；source='migrated'，assigned_at_ms=0 = 迁移
--     无法还原发生时刻（不伪造时间戳）。兼容双写 / 投影由后续任务处理。
--   * 无 CHECK：枚举合法性由写侧（配置 API，M1c）校验、读侧 fail closed 兜底
--     （与 operating_mode / claim_identity 同纪律：ALTER TABLE 只补列、不重跑表级约束）。
--
-- 幂等 / 升级窗口安全：
--   * ADD COLUMN 由 flow/db.py 的「先查列再 ALTER」（_RUNTIME_COLUMN_DDL）与
--     MigrationRunner 的存在性预检挡住；建表 / 索引一律 IF NOT EXISTS；
--     seed 一律 INSERT OR IGNORE（按主键去重）；回填 UPDATE 带空值条件、回填 INSERT OR IGNORE。
--   * 重复执行本迁移（删掉 schema_version 行的重放 / 运维 repair）不产生重复行、不报错。
--   * 🔴 生产 flow.db 不跑 MigrationRunner：运行时由 ``flow/db.py::ensure_schema()`` 自愈
--     （表走 RUNTIME_REQUIRED_TABLES + 同构 DDL，列走 _RUNTIME_COLUMN_DDL，seed / 回填走
--     _ensure_workflow_foundation + schema_flags 一次性标记）。本文件是同一件事的可审阅
--     契约与 repair 基线 —— **改一处要改两处**。

ALTER TABLE issues ADD COLUMN workflow_policy_key TEXT NOT NULL DEFAULT 'default';
ALTER TABLE flow_tasks ADD COLUMN role_key TEXT NOT NULL DEFAULT 'handler';

-- ── 全局状态目录 · workflow_statuses ──
CREATE TABLE IF NOT EXISTS workflow_statuses (
  key            TEXT PRIMARY KEY,
  label          TEXT NOT NULL DEFAULT '',
  category       TEXT NOT NULL DEFAULT 'todo',
  semantic       TEXT NOT NULL DEFAULT '',
  builtin        INTEGER NOT NULL DEFAULT 0,
  deleted_at_ms  INTEGER,
  revision       INTEGER NOT NULL DEFAULT 1
);

-- ── Issue 角色目录 · workflow_roles ──
CREATE TABLE IF NOT EXISTS workflow_roles (
  key                TEXT PRIMARY KEY,
  label              TEXT NOT NULL DEFAULT '',
  builtin            INTEGER NOT NULL DEFAULT 0,
  business_line_key  TEXT NOT NULL DEFAULT '',
  deleted_at_ms      INTEGER,
  revision           INTEGER NOT NULL DEFAULT 1
);

-- ── 业务线角色预设 · workflow_role_presets（每个 (业务线, 角色) 一个预设人员）──
CREATE TABLE IF NOT EXISTS workflow_role_presets (
  business_line_key  TEXT NOT NULL DEFAULT '',
  role_key           TEXT NOT NULL,
  assignee_uid       TEXT NOT NULL DEFAULT '',
  assigned_by        TEXT NOT NULL DEFAULT '',
  assigned_at_ms     INTEGER NOT NULL DEFAULT 0,
  revision           INTEGER NOT NULL DEFAULT 1,
  PRIMARY KEY (business_line_key, role_key),
  FOREIGN KEY (role_key) REFERENCES workflow_roles(key) ON DELETE CASCADE
);

-- ── 全局迁移策略 · workflow_policies ──
CREATE TABLE IF NOT EXISTS workflow_policies (
  policy_key      TEXT PRIMARY KEY,
  name            TEXT NOT NULL DEFAULT '',
  initial_status  TEXT NOT NULL DEFAULT 'open',
  builtin         INTEGER NOT NULL DEFAULT 0,
  revision        INTEGER NOT NULL DEFAULT 1
);

-- ── 迁移边 · workflow_transitions（状态图 + 权限矩阵的边）──
CREATE TABLE IF NOT EXISTS workflow_transitions (
  policy_key           TEXT NOT NULL,
  transition_key       TEXT NOT NULL,
  from_status          TEXT NOT NULL,
  to_status            TEXT NOT NULL,
  effect               TEXT NOT NULL DEFAULT 'normal',
  allow_any_developer  INTEGER NOT NULL DEFAULT 0,
  require_reason       INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (policy_key, transition_key),
  FOREIGN KEY (policy_key) REFERENCES workflow_policies(policy_key) ON DELETE CASCADE,
  FOREIGN KEY (from_status) REFERENCES workflow_statuses(key),
  FOREIGN KEY (to_status) REFERENCES workflow_statuses(key)
);

-- ── 每条迁移允许的 Issue 角色（OR 语义）· workflow_transition_roles ──
CREATE TABLE IF NOT EXISTS workflow_transition_roles (
  policy_key      TEXT NOT NULL,
  transition_key  TEXT NOT NULL,
  role_key        TEXT NOT NULL,
  PRIMARY KEY (policy_key, transition_key, role_key),
  FOREIGN KEY (policy_key, transition_key)
    REFERENCES workflow_transitions(policy_key, transition_key) ON DELETE CASCADE,
  FOREIGN KEY (role_key) REFERENCES workflow_roles(key)
);

-- ── 项目策略绑定 · project_workflow_bindings（只选择全局策略，不存策略正文）──
-- issue_type / business_line_key 用 '*' 作通配（未指定时的确定性回落）。
CREATE TABLE IF NOT EXISTS project_workflow_bindings (
  project_id         TEXT NOT NULL,
  issue_type         TEXT NOT NULL DEFAULT '*',
  business_line_key  TEXT NOT NULL DEFAULT '*',
  policy_key         TEXT NOT NULL,
  bound_by           TEXT NOT NULL DEFAULT '',
  bound_at_ms        INTEGER NOT NULL DEFAULT 0,
  revision           INTEGER NOT NULL DEFAULT 1,
  PRIMARY KEY (project_id, issue_type, business_line_key),
  FOREIGN KEY (project_id) REFERENCES projects(id) ON DELETE CASCADE,
  FOREIGN KEY (policy_key) REFERENCES workflow_policies(policy_key)
);

-- ── Issue 角色分配 · issue_roles（唯一键 (issue_id, role_key)：0.6.0 单负责人模型）──
CREATE TABLE IF NOT EXISTS issue_roles (
  issue_id        TEXT NOT NULL,
  role_key        TEXT NOT NULL,
  assignee_uid    TEXT NOT NULL DEFAULT '',
  source          TEXT NOT NULL DEFAULT 'explicit',
  assigned_by     TEXT NOT NULL DEFAULT '',
  assigned_at_ms  INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (issue_id, role_key),
  FOREIGN KEY (issue_id) REFERENCES issues(id) ON DELETE CASCADE,
  FOREIGN KEY (role_key) REFERENCES workflow_roles(key)
);

CREATE INDEX IF NOT EXISTS idx_wf_trans_from
  ON workflow_transitions(policy_key, from_status);
CREATE INDEX IF NOT EXISTS idx_issue_roles_role
  ON issue_roles(role_key);
CREATE INDEX IF NOT EXISTS idx_pwb_policy
  ON project_workflow_bindings(policy_key);

-- ── seed · 内置状态（7）──
INSERT OR IGNORE INTO workflow_statuses
  (key, label, category, semantic, builtin, revision) VALUES
  ('open',        'Open',        'todo',        'open',        1, 1),
  ('in_progress', 'In progress', 'in_progress', 'in_progress', 1, 1),
  ('resolved',    'Resolved',    'in_progress', 'resolved',    1, 1),
  ('reviewed',    'Reviewed',    'in_progress', 'reviewed',    1, 1),
  ('accepted',    'Accepted',    'in_progress', 'accepted',    1, 1),
  ('reopen',      'Reopen',      'todo',        'reopen',      1, 1),
  ('done',        'Done',        'done',        'done',        1, 1);

-- ── seed · 内置角色（5）──
INSERT OR IGNORE INTO workflow_roles
  (key, label, builtin, business_line_key, revision) VALUES
  ('handler',     'Handler',     1, '', 1),
  ('reviewer',    'Reviewer',    1, '', 1),
  ('qa',          'QA',          1, '', 1),
  ('pm',          'PM',          1, '', 1),
  ('issue_owner', 'Issue owner', 1, '', 1);

-- ── seed · 内置默认策略（只读）──
INSERT OR IGNORE INTO workflow_policies
  (policy_key, name, initial_status, builtin, revision) VALUES
  ('default', 'Default', 'open', 1, 1);

-- ── seed · 默认迁移矩阵（逐项还原 0.5.4；any_developer 全部 0）──
INSERT OR IGNORE INTO workflow_transitions
  (policy_key, transition_key, from_status, to_status, effect,
   allow_any_developer, require_reason) VALUES
  ('default', 'start_open',            'open',        'in_progress', 'start',       0, 0),
  ('default', 'resolve_open',          'open',        'resolved',    'resolve',     0, 0),
  ('default', 'resolve_in_progress',   'in_progress', 'resolved',    'resolve',     0, 0),
  ('default', 'start_reopen',          'reopen',      'in_progress', 'start',       0, 0),
  ('default', 'resolve_reopen',        'reopen',      'resolved',    'resolve',     0, 0),
  ('default', 'review_resolved',       'resolved',    'reviewed',    'review_pass', 0, 0),
  ('default', 'qa_resolved',           'resolved',    'accepted',    'qa_pass',     0, 0),
  ('default', 'confirm_resolved',      'resolved',    'done',        'confirm',     0, 0),
  ('default', 'reopen_resolved',       'resolved',    'reopen',      'reopen',      0, 1),
  ('default', 'qa_reviewed',           'reviewed',    'accepted',    'qa_pass',     0, 0),
  ('default', 'confirm_reviewed',      'reviewed',    'done',        'confirm',     0, 0),
  ('default', 'reopen_reviewed',       'reviewed',    'reopen',      'reopen',      0, 1),
  ('default', 'confirm_accepted',      'accepted',    'done',        'confirm',     0, 0),
  ('default', 'reopen_accepted',       'accepted',    'reopen',      'reopen',      0, 1);

-- ── seed · 默认迁移权限矩阵（角色 OR 语义）──
-- reopen_accepted 刻意**不配置任何角色**：固定 Verifier / 人类 Issue owner 原路径，
-- 不开放配置（安全边界）。
INSERT OR IGNORE INTO workflow_transition_roles
  (policy_key, transition_key, role_key) VALUES
  ('default', 'start_open',          'handler'),
  ('default', 'resolve_open',        'handler'),
  ('default', 'resolve_in_progress', 'handler'),
  ('default', 'start_reopen',        'handler'),
  ('default', 'resolve_reopen',      'handler'),
  ('default', 'review_resolved',     'reviewer'),
  ('default', 'qa_resolved',         'qa'),
  ('default', 'confirm_resolved',    'issue_owner'),
  ('default', 'confirm_resolved',    'pm'),
  ('default', 'reopen_resolved',     'reviewer'),
  ('default', 'qa_reviewed',         'qa'),
  ('default', 'confirm_reviewed',    'issue_owner'),
  ('default', 'confirm_reviewed',    'pm'),
  ('default', 'reopen_reviewed',     'qa'),
  ('default', 'confirm_accepted',    'issue_owner'),
  ('default', 'confirm_accepted',    'pm');

-- ── 回填 · 存量 Issue / Task ──
UPDATE issues SET workflow_policy_key = 'default'
 WHERE COALESCE(workflow_policy_key, '') = '';

UPDATE flow_tasks SET role_key = 'handler'
 WHERE COALESCE(role_key, '') = '';

-- ── 回填 · issue_roles（空值 / 纯空白不建行；source='migrated'）──
INSERT OR IGNORE INTO issue_roles
  (issue_id, role_key, assignee_uid, source, assigned_by, assigned_at_ms)
SELECT id, 'reviewer', TRIM(reviewer_uid), 'migrated', '', 0
  FROM issues WHERE TRIM(COALESCE(reviewer_uid, '')) != '';

INSERT OR IGNORE INTO issue_roles
  (issue_id, role_key, assignee_uid, source, assigned_by, assigned_at_ms)
SELECT id, 'qa', TRIM(qa_uid), 'migrated', '', 0
  FROM issues WHERE TRIM(COALESCE(qa_uid, '')) != '';

INSERT OR IGNORE INTO issue_roles
  (issue_id, role_key, assignee_uid, source, assigned_by, assigned_at_ms)
SELECT id, 'issue_owner', TRIM(owner), 'migrated', '', 0
  FROM issues WHERE TRIM(COALESCE(owner, '')) != '';

INSERT OR IGNORE INTO issue_roles
  (issue_id, role_key, assignee_uid, source, assigned_by, assigned_at_ms)
SELECT id, 'handler', TRIM(assignee), 'migrated', '', 0
  FROM issues WHERE TRIM(COALESCE(assignee, '')) != '';
