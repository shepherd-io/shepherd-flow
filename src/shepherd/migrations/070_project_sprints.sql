-- 070: 项目 Sprint（时间承诺轴）· project_sprints + issue_sprints + projects.sprint_mode
-- Project sprints · tables, indexes and the per-project opt-in switch
--
-- 对应设计：docs/design/version-and-sprint.md §八（§8.2 数据模型 / §8.3 项目开关）
-- 对应契约：docs/contracts/api-v1.yaml（Sprint / SprintPage / 8 条路由）
-- 对应代码：src/shepherd/flow/sprints.py（读模型与投影）
--           src/shepherd/flow/commands.py（create/update/start/close + set/clear_issue_sprint）
--           src/shepherd/flow/db.py（CREATE TABLE + _RUNTIME_COLUMN_DDL 自愈同构）
--           src/shepherd/api/app.py（8 条路由）
--
-- requires-table: projects
--
-- 为什么需要：
--   * Sprint 回答「这一段时间团队承诺做什么」，与 Version（交付轴）是两个维度，
--     不合并进 ``project_versions``；
--   * 也不在 ``issues`` 上预埋一个永远为空的 ``sprint_id`` 列（同 §1.1 的结论）：
--     成员关系是一张保留历史的关系表（换 Sprint 写 removed_at_ms，不物理删除）。
--
-- 口径：
--   * 只加两张表 + 一个项目设置列 + 三组索引；**不回填、不 seed、不 ALTER issues**。
--   * ``project_sprints``：一个 Sprint（planned / active / closed；同项目最多一个 active，
--     部分唯一索引做并发兜底；同项目 name 唯一）。
--   * ``issue_sprints``：Issue ↔ Sprint 成员关系，**没有 relation 列**（第一版只有
--     「属于这个 Sprint」一种语义）；同一 Issue 最多一条有效（removed_at_ms IS NULL）
--     关系，部分唯一索引兜底；关闭 Sprint 不批量移除成员关系。
--   * ``projects.sprint_mode``：``off``（默认）/ ``on``，显式枚举而非布尔；**无 CHECK**
--     （与 claim_identity / claim_lease_expiry 同纪律：写侧校验、读侧缺列 / 脏值回落 off）。
--     只在 flow/db.py::_RUNTIME_COLUMN_DDL 声明（新鲜库与老库列序一致），本文件同步 ALTER。
--
-- 与 runtime.db 的关系：本迁移属于 flow.db 载体（两张 Sprint 表都是 flow 业务表）。
-- 生产 flow.db 不跑 MigrationRunner，运行时由 flow/db.py::ensure_schema() 自愈：
-- 两表 ``CREATE TABLE IF NOT EXISTS`` + 索引 ``IF NOT EXISTS``；列在 ``_RUNTIME_COLUMN_DDL``
-- 登记（老库先 ``PRAGMA table_info`` 再 ``ALTER``）。本文件是同一件事的可审阅契约与
-- repair 基线 —— 改一处要改两处（逐列一致）。
-- 旧库兼容：ALTER TABLE ADD COLUMN 重复执行会 duplicate column ⇒ 由 MigrationRunner 的
-- 存在性预检与 flow/db.py 的列检查闸门挡住。

CREATE TABLE IF NOT EXISTS project_sprints (
    sprint_id      TEXT PRIMARY KEY,                       -- spr-xxxxxxxx
    project_id     TEXT NOT NULL,
    name           TEXT NOT NULL,                           -- 项目内展示名（同项目唯一）
    goal           TEXT NOT NULL DEFAULT '',                -- 承诺目标（可空）
    state          TEXT NOT NULL DEFAULT 'planned'
                   CHECK (state IN ('planned', 'active', 'closed')),
    starts_at_ms   INTEGER,                                 -- 计划开始（可空）
    ends_at_ms     INTEGER,                                 -- 计划结束（可空）
    sequence       INTEGER NOT NULL DEFAULT 0,              -- 项目内稳定排序
    created_by     TEXT NOT NULL DEFAULT '',
    created_at_ms  INTEGER NOT NULL,
    updated_at_ms  INTEGER NOT NULL,
    revision       INTEGER NOT NULL DEFAULT 0,
    closed_at_ms   INTEGER,                                 -- 关闭事实（可空）
    closed_by      TEXT NOT NULL DEFAULT '',
    close_reason   TEXT NOT NULL DEFAULT '',                -- 强关必填（正常关闭可空）
    CHECK (starts_at_ms IS NULL OR ends_at_ms IS NULL OR ends_at_ms >= starts_at_ms),
    FOREIGN KEY (project_id) REFERENCES projects(id) ON DELETE CASCADE
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_ps_project_name
    ON project_sprints(project_id, name);
-- 同一项目最多一个 active：状态迁移由命令层校验，索引做并发兜底。
CREATE UNIQUE INDEX IF NOT EXISTS idx_ps_one_active
    ON project_sprints(project_id) WHERE state = 'active';
CREATE INDEX IF NOT EXISTS idx_ps_project_order
    ON project_sprints(project_id, state, starts_at_ms, sequence, sprint_id);

CREATE TABLE IF NOT EXISTS issue_sprints (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    issue_id      TEXT NOT NULL,
    sprint_id     TEXT NOT NULL,
    added_at_ms   INTEGER NOT NULL,
    added_by      TEXT NOT NULL DEFAULT '',
    removed_at_ms INTEGER,                                  -- NULL = 当前有效成员
    removed_by    TEXT NOT NULL DEFAULT '',
    FOREIGN KEY (issue_id) REFERENCES issues(id) ON DELETE CASCADE,
    FOREIGN KEY (sprint_id) REFERENCES project_sprints(sprint_id) ON DELETE CASCADE
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_is_one_active
    ON issue_sprints(issue_id) WHERE removed_at_ms IS NULL;
CREATE INDEX IF NOT EXISTS idx_is_sprint_active
    ON issue_sprints(sprint_id, removed_at_ms);
CREATE INDEX IF NOT EXISTS idx_is_issue_history
    ON issue_sprints(issue_id, id);

ALTER TABLE projects ADD COLUMN sprint_mode TEXT NOT NULL DEFAULT 'off';
