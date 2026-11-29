-- 038: 联调验收 Gate 结论（只追加）
-- Integration gate results · append-only decision ledger
--
-- 对应设计：docs/design/lifecycle-and-execution-flow.md §3.5 / §八（验收标准）
-- 对应代码：src/shepherd/flow/gate_results.py（读写 / 必需 Gate 汇总 / resolved 守卫）
--           src/shepherd/flow/commands.py::record_gate_decision（命令服务）
--
-- 为什么需要：把「执行完成」与「最终完成确认」分开。
--   Task 到 `resolved` 只表示这一步做完了；多个 Task / 多个角色的产出能不能协同
--   工作，由 Flow 的联调 Gate 判 `pass` / `rework`；`resolved -> done` 的最终完成
--   确认属生命周期，不在本阶段。
--
-- 口径：
--   * 一行 = 一次判定，**只追加**：同一 (binding_id, gate_key) 读**最新一行**为
--     有效结论；历史不可覆盖（应用层用 INSERT-only，库层两只触发器拒 UPDATE / DELETE）。
--   * decision ∈ pass / rework；`rework` 必须带 rework_targets_json（非空数组）。
--   * gate_kind ∈ integration_acceptance / review：只有前者参与「进 resolved」守卫，
--     普通评审检查点只留痕。
--   * 没有 Gate 声明的 Flow ⇒ 空真放行，但读模型保留 gate_mode='none'，**不伪造 pass**。
--   * created_at_ms 由写入方显式赋值（epoch ms），不依赖列默认值。
--
-- 旧库兼容：没有这张表 ⇒ 一律按「该 Flow 无 Gate」处理（不猜、不伪造）。
--
-- 幂等性：CREATE TABLE / INDEX / TRIGGER IF NOT EXISTS，重跑安全。
-- 🔴 运行时由 `flow/db.py::ensure_schema()` 自愈（生产 flow.db 不跑 MigrationRunner），
--    本文件是可审阅的契约与 repair 基线；同一份 DDL 在 flow/db.py 里也有一份
--    （**改一处要改两处**）。

CREATE TABLE IF NOT EXISTS flow_gate_results (
  gate_result_id      TEXT PRIMARY KEY,
  issue_id            TEXT NOT NULL,
  binding_id          INTEGER NOT NULL,
  phase_id            TEXT NOT NULL DEFAULT '',
  gate_key            TEXT NOT NULL,
  gate_kind           TEXT NOT NULL DEFAULT 'integration_acceptance'
                      CHECK (gate_kind IN ('integration_acceptance','review')),
  decision            TEXT NOT NULL CHECK (decision IN ('pass','rework')),
  decided_by          TEXT NOT NULL DEFAULT '',
  reason              TEXT NOT NULL DEFAULT '',
  evidence_json       TEXT NOT NULL DEFAULT '{}',
  rework_targets_json TEXT NOT NULL DEFAULT '[]',
  created_at_ms       INTEGER NOT NULL,
  FOREIGN KEY (issue_id) REFERENCES issues(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_fgr_lookup
  ON flow_gate_results(issue_id, binding_id, gate_key, created_at_ms);
CREATE INDEX IF NOT EXISTS idx_fgr_binding
  ON flow_gate_results(binding_id, gate_key);

CREATE TRIGGER IF NOT EXISTS trg_fgr_append_only_update
BEFORE UPDATE ON flow_gate_results
BEGIN
  SELECT RAISE(ABORT, 'flow_gate_results is append-only');
END;

CREATE TRIGGER IF NOT EXISTS trg_fgr_append_only_delete
BEFORE DELETE ON flow_gate_results
BEGIN
  SELECT RAISE(ABORT, 'flow_gate_results is append-only');
END;
