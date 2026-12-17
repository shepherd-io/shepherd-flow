-- 045: 分支环境配方与指纹（纯增量列 + 状态，无回填）
-- Branch env recipe / fingerprint / env_state · design docs/design/agent-branches.md §11
--
-- 对应代码：
--   src/shepherd/flow/agent_branch_env.py（recipe 目录 / 指纹 / 执行 / 状态机）
--   src/shepherd/flow/agent_branch_lifecycle.py（创建时写指纹与 env_state）
--   src/shepherd/flow/agent_branch_store.py（branch_to_dict / create / update）
--   src/shepherd/flow/agent_run_lifecycle.py（claim / resume 前的 env 闸门）
--   src/shepherd/api/app.py（POST /v1/agent-branches/{branchId}/env:verify|cleanup）
--   src/shepherd/flow/db.py（同一 DDL 的运行时自愈副本）
--
-- requires-table: agent_branches
--
-- 为什么需要：
--   * worktree 只管文件；环境靠 `env_recipe` 的 prepare / verify / cleanup 与
--     `env_fingerprint` 冻结。指纹在分支创建时写入并只读，claim / resume 前重算；
--     不一致即 `env_drift` 并拒绝（设计 §18.4）。
--   * `env_state` 五态：baseline（无 recipe，可 claim）/ pending（有 recipe 未 verify，
--     不可 claim）/ verified / failed / drift。
--
-- 口径：
--   * 存量行默认 `baseline` + 空指纹——045 之前的分支没有 recipe 声明；首次
--     claim / env:verify 时按 baseline 回填指纹（只读语义：回填之后不再改写）。
--   * `env_verified_at_ms` 可空：未验证（或已 drift / failed）时为 NULL。
--   * 不给表级 CHECK（与 041/042 同理：SQLite 的 ADD COLUMN 不重跑表级约束）——
--     合法值由应用层写入前校验、读侧兜底。新建库的 CREATE TABLE 上仍有 CHECK。
--
-- 旧库兼容：ADD COLUMN 重复执行 ⇒ duplicate column，由
--   `flow/db.py::_ensure_state_integrity_schema`（先查列再 ALTER）与
--   `MigrationRunner.apply` 的存在性预检挡住。
--   🔴 生产 flow.db 不跑 MigrationRunner：运行时由 `flow/db.py::ensure_schema()`
--      自愈（列走 `_RUNTIME_COLUMN_DDL`）。本文件是同一件事的可审阅契约与 repair
--      基线 —— **改一处要改两处**。

ALTER TABLE agent_branches ADD COLUMN env_state TEXT NOT NULL DEFAULT 'baseline';
ALTER TABLE agent_branches ADD COLUMN env_fingerprint_json TEXT NOT NULL DEFAULT '{}';
ALTER TABLE agent_branches ADD COLUMN env_verified_at_ms INTEGER;
