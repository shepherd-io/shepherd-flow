-- 041: 项目工作区模式（纯增量列 + 一次性事实回填）
-- Project workspace mode · integrated (has an engineering checkout) / none (management-only)
--
-- 对应设计：docs/design/glossary.md「项目与工作区（workspace_mode）」
-- 对应代码：src/shepherd/flow/projects.py::create_project / add_path（写入校验 +
--           首次挂路径自动转 integrated）
--           src/shepherd/flow/db.py::_migrate_project_workspace_mode（运行时同一份回填）
--           src/shepherd/api/reads.py::_project_row（读侧投影）
--
-- requires-table: projects, project_paths
--
-- 为什么需要：
--   * 「项目」是**业务范围**，「有没有工程路径」是另一件事。此前建项目**必须**给路径，
--     于是「计划 / 文档 / 讨论」这类没有代码仓库的项目只能靠假路径（或根本建不出来）。
--   * 反过来，若拿「有没有路径」当判据（`paths=[]` ⇒ 异常 / 自动当管理型），
--     语义就会被一次误删路径静默改写 —— 判据必须是**显式列**，不是派生事实。
--
-- 口径：
--   * integrated —— 项目挂了工程路径（既有行为：入口必须给路径）。
--   * none       —— 管理型项目：没有工程，一条路径都没有**不违规**。
--   * 两个方向都不自动：`none` 项目第一次 `add_path()` 才转 `integrated`（同一事务）；
--     把路径全删光**不会**把 `integrated` 改回 `none`（那是显式动作，不是副作用）。
--   * ADD COLUMN 带 DEFAULT 'integrated' 只保证「列在」，**不声称**任何存量项目真有路径
--     —— 事实由下面两条 UPDATE 按 `project_paths` 写入。
--
-- 旧库兼容：ADD COLUMN 重复执行会 duplicate column ⇒ 由 `flow/db.py` 的
--   「先查列再 ALTER」闸门挡住；两条回填 UPDATE 按事实重算（重跑得同值 ⇒ 幂等）。
--   🔴 生产 flow.db 不跑 MigrationRunner：运行时由 `flow/db.py::ensure_schema()` 自愈
--      （列走 `_RUNTIME_COLUMN_DDL`，回填走 `_migrate_project_workspace_mode` 一次性
--      标记）。本文件是同一件事的可审阅契约与 repair 基线 —— **改一处要改两处**。

ALTER TABLE projects ADD COLUMN workspace_mode TEXT NOT NULL DEFAULT 'integrated';

-- 回填 ①：已有 project_paths 行的项目 ⇒ integrated（它确实有工程要挂）
UPDATE projects SET workspace_mode = 'integrated'
 WHERE EXISTS (
   SELECT 1 FROM project_paths pp WHERE pp.project_id = projects.id
 );

-- 回填 ②：一条路径都没有的项目 ⇒ none（管理型项目：没有工程不是错误）
UPDATE projects SET workspace_mode = 'none'
 WHERE NOT EXISTS (
   SELECT 1 FROM project_paths pp WHERE pp.project_id = projects.id
 );
