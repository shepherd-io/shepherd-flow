-- 039: 项目角色 × 智能体 + 项目知识库元数据（纯增量）
-- Project agent roles · Project knowledge-base metadata
--
-- 对应设计：Obsidian 设计文档《群聊项目归属与话题增量同步》§26.4–26.6
--           《项目归属与知识库 推进方案》C1
-- 对应代码：src/shepherd/flow/project_store.py（角色 CRUD / 解析 / 知识库绑定）
--           src/shepherd/flow/db.py::ensure_schema()（运行时落地，同一份 DDL）
--
-- requires-table: projects
--
-- 为什么需要：
--   * 项目与智能体是**多对多**：同一项目可以有多个智能体各承担不同角色，
--     同一只智能体也可以服务多个项目 —— 单值列（projects.owner_instance）表达不了，
--     且设计已明确「项目不归任何实例所有」，所以角色必须独立成表。
--   * 三角色彼此独立、可同一只也可完全不同：
--       conversation —— 在项目群里接消息、决定是否进入回答
--       answer       —— 真正生成回答（为空 ⇒ 回落 conversation）
--       curator      —— 整理知识库（为空 ⇒ 提交只进不出，停在 proposed）
--   * 知识库是项目自身的属性，一个项目**最多一个**独立仓库 ⇒ 单值 PK 表。
--
-- 口径：
--   * 同一 (project_id, agent_profile, role) 只有一行 ⇒ 重复指派是**更新 priority**，
--     不会长出重复行（PK 兜底）。
--   * priority **数值越大越优先**；同值按 agent_profile 字典序 ⇒ 解析结果稳定。
--   * 角色值域**不给 CHECK**：校验在 flow/project_store.py。理由与
--     projects.operating_mode 同款 —— 老库旁路写入时 CHECK 拿不到，两库口径要一致。
--   * project_kb 没有这一行 = 还没建知识库（读侧 None），repo_path 为空 = 已登记
--     但还没落盘（C7 scaffold 之前）。
--
-- 旧库兼容：CREATE ... IF NOT EXISTS，重跑安全；两张表都是新增，不触碰既有列。
-- 🔴 运行时由 `flow/db.py::ensure_schema()` 自愈（生产 flow.db 不跑 MigrationRunner），
--    本文件是可审阅的契约与 repair 基线；同一份 DDL 在 flow/db.py 里也有一份
--    （**改一处要改两处**，tests/test_flow_schema_selfheal.py 逐字比对）。

CREATE TABLE IF NOT EXISTS project_agent_roles (
  project_id    TEXT NOT NULL,
  agent_profile TEXT NOT NULL,
  role          TEXT NOT NULL,
  priority      INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (project_id, agent_profile, role),
  FOREIGN KEY (project_id) REFERENCES projects(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_par_project_role
  ON project_agent_roles(project_id, role, priority DESC, agent_profile);

CREATE TABLE IF NOT EXISTS project_kb (
  project_id TEXT PRIMARY KEY,
  repo_path  TEXT NOT NULL DEFAULT '',
  git_remote TEXT NOT NULL DEFAULT '',
  vault_name TEXT NOT NULL DEFAULT '',
  status     TEXT NOT NULL DEFAULT 'active',
  created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
  FOREIGN KEY (project_id) REFERENCES projects(id) ON DELETE CASCADE
);
