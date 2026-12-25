-- 066: 0.6.0 / #419 · 项目 × 全局自定义 Issue 角色的启用选择（project role selection）
-- Per-project enablement selection over the global custom Issue roles
--
-- 对应设计：docs/design/work-item-status-and-roles.md §8.13（项目角色启用选择）
--           docs/contracts/api-v1.yaml（GET /v1/projects/{projectId}/workflow-roles
--                                        PUT /v1/projects/{projectId}/workflow-roles/selection）
-- 对应代码：src/shepherd/flow/role_selection.py（唯一读真源：可用角色 / 不可用引用）
--           src/shepherd/flow/workflow_config.py（项目读面 / Issue workflow 读面）
--           src/shepherd/flow/commands.py（set_project_role_selection / delete_workflow_role）
--           src/shepherd/api/app.py（路由）
--
-- requires-table: projects, workflow_roles
--
-- 为什么需要：
--   * 0.6.0（#407）把 Issue 角色目录做成全局的：内置 5 个 + 可编辑自定义角色（可带
--     business_line_key）。项目之间共享同一份目录，于是一个项目用不到的自定义角色
--     会出现在每个项目的角色读面 / 选择器 / 预设上，噪音越来越大。
--   * 本迁移只加「项目挑选全局自定义角色子集」的**选择存储**：角色定义仍只有
--     ``workflow_roles`` 一份（不在项目层复制词表），项目只保存启用哪些自定义角色。
--     「没有头行」= 未启用选择 = 全部自定义角色可用（升级默认兼容，**不回填**存量项目）。
--
-- 口径：
--   * 头行 ``project_role_selections``：一个项目一行，``selection_mode`` ∈
--     ('all', 'selected')。``all``（或干脆没有行）= 全部自定义角色可用；
--     ``selected`` = 只有明细里的自定义角色可用（**空明细 = 一个自定义角色都不用**）。
--     两种「空」靠头行显式区分，不混为一谈。
--   * 明细 ``project_role_selection_items``：``(project_id, role_key)`` 唯一；内置角色
--     永远可用、不进明细（写侧拒绝，400 ``builtin_role_not_selectable``）。
--   * 选择是**过滤器**不是授权：可用角色 = 内置 ∪ (自定义 ∩ 已选) 再交业务线适用范围；
--     权限判定（``ROLE_ORDER`` / ``authz`` / 策略加载）**完全不读**这两张表。
--   * 只读面 / 写路径校验统一走 ``flow/role_selection.py``（单一真源）；未选中角色在
--     读面标 ``selected=false`` + 原因（``not_selected`` / ``business_line_mismatch``）……
--     已存在的 ``issue_roles`` 分配**保留不清扫**。
--   * 退役清理：``delete_workflow_role`` 在同一事务显式 DELETE 本表的该角色行
--     （角色是软删，FK 的 ON DELETE CASCADE 不会触发），并给每个受影响项目写一条
--     ``workflow.project_role_selection_changed`` 审计；不留悬挂选择。
--   * 无索引之外的对象：不加触发器、不改 ``issue_roles`` / ``workflow_roles`` 列。
--
-- 幂等 / 升级窗口安全：
--   * 建表 / 索引一律 IF NOT EXISTS；本迁移不 seed、不回填（缺行 = 旧行为）。
--   * 🔴 生产 flow.db 不跑 MigrationRunner：运行时由 ``flow/db.py::ensure_schema()`` 自愈
--     （表走 RUNTIME_REQUIRED_TABLES + 同构 DDL）。本文件是同一件事的可审阅契约与
--     repair 基线 —— **改一处要改两处**（DDL 与 db.py 逐字一致）。
--   * 老库（缺这两张表）上读 helper 退化：``tables_present`` 为假 ⇒ 可用角色 = 全部
--     （等价于未启用选择），不因缺表把内置角色也判成不可用。

-- ── 项目角色启用选择 · 头行（一行一项目）──
CREATE TABLE IF NOT EXISTS project_role_selections (
  project_id      TEXT PRIMARY KEY,
  selection_mode  TEXT NOT NULL DEFAULT 'all' CHECK (selection_mode IN ('all', 'selected')),
  updated_by      TEXT NOT NULL DEFAULT '',
  updated_at_ms   INTEGER NOT NULL DEFAULT 0,
  revision        INTEGER NOT NULL DEFAULT 1,
  FOREIGN KEY (project_id) REFERENCES projects(id) ON DELETE CASCADE
);

-- ── 项目角色启用选择 · 明细（只装自定义角色；内置角色永远可用）──
CREATE TABLE IF NOT EXISTS project_role_selection_items (
  project_id      TEXT NOT NULL,
  role_key        TEXT NOT NULL,
  selected_by     TEXT NOT NULL DEFAULT '',
  selected_at_ms  INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (project_id, role_key),
  FOREIGN KEY (project_id) REFERENCES project_role_selections(project_id) ON DELETE CASCADE,
  FOREIGN KEY (role_key) REFERENCES workflow_roles(key) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_prsi_role
  ON project_role_selection_items(role_key);
