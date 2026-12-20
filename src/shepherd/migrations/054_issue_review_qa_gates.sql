-- 054: Issue 级 Review / QA 门禁（reviewed / accepted 状态 + 角色槽位 + 只追加结论表）
-- Issue-level Review / QA gates · reviewer_uid / qa_uid slots + append-only issue_gate_results
--
-- 对应设计：docs/design/work-item-status-and-roles.md §2.2 / §3.2.1 / §8.7
--           docs/contracts/api-v1.yaml（LifecycleTransition / IssueDetail）
-- 对应代码：src/shepherd/flow/issue_gates.py（门禁策略 / 快照 / 结论存储）
--           src/shepherd/flow/lifecycle_actions.py（reviewed / accepted 状态迁移）
--           src/shepherd/flow/commands.py（transitions/review|qa 判定命令）
--           src/shepherd/api/reads.py（reviewer_uid / qa_uid / current_responsible / issue_gates）
--
-- requires-table: issues
--
-- 为什么需要：
--   * 0.4.0 生命周期新增两个状态 reviewed / accepted：resolved -> reviewed
--     （Review 门禁 pass）-> accepted（QA 门禁 pass）-> done（完成确认）。状态值是
--     ``issues.status`` 文本里的数据，**不是** schema（该列无 CHECK）⇒ 本迁移不为状态
--     加任何约束，历史 Issue 的既有状态原样可读。
--   * Reviewer / QA 用**两个显式槽位** ``issues.reviewer_uid`` / ``issues.qa_uid``，
--     不引入通用 ``issue_roles`` 表（设计 §2.2）；两者不进 ROLE_ORDER、不授予权限。
--   * Issue 级门禁结论**只追加**：``issue_gate_results`` 一行一次判定
--     （pass / rework / skipped），库层两只触发器拒 UPDATE / DELETE；读模型取
--     「当前交付快照上的最新结论」。结论绑定 ``snapshot_ref``（交付轮次 =
--     ``reopen_count``）：返工 / 重开让快照前进 ⇒ 旧 pass 自动失效，不删行。
--
-- 口径：
--   * ``review_policy`` / ``qa_policy`` 默认 ``inherit``（跟随项目开关）。合法值
--     inherit / require / skip 由 flow/issue_gates.py 写侧校验、读侧兜底为 inherit。
--     🔴 不带 CHECK（与 operating_mode / task_required 同纪律：ALTER TABLE 只补列、
--        不重跑表级约束）。
--   * 存量行 reviewer_uid / qa_uid 为空串 = 尚未指定（读面不猜、不回填）。
--   * 存量历史状态（open / in_progress / resolved / done / archived / 无人认领的
--     refused / closed）**全部原样保留**：`archived` 仍是历史兼容值，读面标
--     legacy_archived；不因新增两个状态改写任何历史行。
--
-- 旧库兼容：ADD COLUMN 重复执行会 duplicate column ⇒ 由 flow/db.py 的「先查列再
--   ALTER」闸门（``_RUNTIME_COLUMN_DDL``）与 MigrationRunner 的存在性预检挡住。
--   🔴 生产 flow.db 不跑 MigrationRunner：运行时由 ``flow/db.py::ensure_schema()`` 自愈
--      （列走 ``_RUNTIME_COLUMN_DDL``、表走 ``RUNTIME_REQUIRED_TABLES`` + 同构 DDL）。
--      本文件是同一件事的可审阅契约与 repair 基线 —— **改一处要改两处**。

ALTER TABLE issues ADD COLUMN reviewer_uid TEXT NOT NULL DEFAULT '';
ALTER TABLE issues ADD COLUMN qa_uid TEXT NOT NULL DEFAULT '';
ALTER TABLE issues ADD COLUMN review_policy TEXT NOT NULL DEFAULT 'inherit';
ALTER TABLE issues ADD COLUMN qa_policy TEXT NOT NULL DEFAULT 'inherit';

CREATE TABLE IF NOT EXISTS issue_gate_results (
  gate_result_id    TEXT PRIMARY KEY,
  issue_id          TEXT NOT NULL,
  gate_key          TEXT NOT NULL CHECK (gate_key IN ('review','qa')),
  decision          TEXT NOT NULL CHECK (decision IN ('pass','rework','skipped')),
  decided_by        TEXT NOT NULL DEFAULT '',
  reason            TEXT NOT NULL DEFAULT '',
  evidence_json     TEXT NOT NULL DEFAULT '{}',
  snapshot_ref      TEXT NOT NULL DEFAULT '',
  created_at_ms     INTEGER NOT NULL,
  FOREIGN KEY (issue_id) REFERENCES issues(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_igr_lookup
  ON issue_gate_results(issue_id, gate_key, created_at_ms);

CREATE TRIGGER IF NOT EXISTS trg_igr_append_only_update
BEFORE UPDATE ON issue_gate_results
BEGIN
  SELECT RAISE(ABORT, 'issue_gate_results is append-only');
END;

CREATE TRIGGER IF NOT EXISTS trg_igr_append_only_delete
BEFORE DELETE ON issue_gate_results
BEGIN
  SELECT RAISE(ABORT, 'issue_gate_results is append-only');
END;
