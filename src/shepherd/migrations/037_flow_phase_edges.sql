-- 037: 阶段图 —— 阶段之间的显式边（依赖 / 返工 / 移交）
-- Phase graph · explicit edges between phases
--
-- 编号说明：033 / 034 / 035 / 036 分别是 Story.kind、项目级编号、进度完成度、
-- 主次绑定（后者只有运行时落地，未出文件）；本阶段从 037 继续，不占用既有编号。
--
-- 对应设计：docs/design/lifecycle-and-execution-flow.md §3.4 / §五（执行 Flow）
--           docs/design/flow-phase-graph.md（本阶段的落地口径）
-- 对应契约：docs/contracts/api-v1.yaml → components.schemas.PhaseEdge / Phase
-- 对应代码：src/shepherd/flow/phase_graph.py（读写 / 拓扑序 / 状态推导）
--           src/shepherd/flow/commands.py::create_issue（phases[].depends_on）
--           src/shepherd/flow/db.py::refresh_phase_statuses（依赖驱动解锁）
--
-- requires-table: flow_phases
--
-- 为什么需要：`flow_phases` 只有 `sequence`，`refresh_phase_statuses` 只按
-- `i+1` 解锁 —— 表达不了「两个阶段并行」「汇合等齐两个入边」「返工回某一步」。
-- 图必须落在**显式边表**里，不能塞进 JSON：
--   * 成环判定要能沿边遍历；
--   * 返工边是历史事实（谁把哪一步打回），塞 JSON 就无法只增不改地审计。
--
-- 口径：
--   from_phase_id = 前置（先做）· to_phase_id = 后继（等它完成）
--   edge_kind:
--     depends_on —— 初始执行的偏序；**必须无环**（API 侧 `create_issue` 先 DFS 拦截，
--                   成环报 400 invalid_argument；直接调 `record_edge` 则报 flow_phase_cycle）；
--                   只有它参与初始解锁。
--     rework     —— 返工回路；**允许有环**，不参与初始解锁。
--                   方向：from = 返工目标（先改），to = 返工发起处（改完再验收）。
--     handoff    —— 移交；不参与初始解锁，只做链路留痕。
--   created_at_ms 由写入方显式赋值（epoch ms），不依赖列默认值。
--
-- 旧库兼容：没有这张表的 Issue 继续按 `sequence` 顺序推导，
--   不能因为新表为空而「全部解锁」或「全部卡死」——判定口径是
--   `dependency_map()` 为空 ⇒ 顺序模式。
--
-- 幂等性：CREATE TABLE / INDEX IF NOT EXISTS，重跑安全。
-- 🔴 运行时由 `flow/db.py::ensure_schema()` 自愈（生产 flow.db 不跑 MigrationRunner），
--    本文件是可审阅的契约与 repair 基线；同一份 DDL 在 flow/db.py 里也有一份
--    （**改一处要改两处**）。

CREATE TABLE IF NOT EXISTS flow_phase_edges (
  edge_id       TEXT PRIMARY KEY,
  issue_id      TEXT NOT NULL,
  from_phase_id TEXT NOT NULL,
  to_phase_id   TEXT NOT NULL,
  edge_kind     TEXT NOT NULL CHECK (edge_kind IN ('depends_on','rework','handoff')),
  created_at_ms INTEGER NOT NULL,
  UNIQUE (issue_id, from_phase_id, to_phase_id, edge_kind),
  FOREIGN KEY (from_phase_id) REFERENCES flow_phases(id) ON DELETE CASCADE,
  FOREIGN KEY (to_phase_id) REFERENCES flow_phases(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_fpe_issue ON flow_phase_edges(issue_id, edge_kind);
CREATE INDEX IF NOT EXISTS idx_fpe_to ON flow_phase_edges(to_phase_id);

-- flow_phases 的两条「非图」元数据：并行批次声明与汇合口径。
-- 它们不参与解锁判定（解锁只看 depends_on 边），只是为了让人和读模型知道
-- 「这几步是同一批并行」以及「汇合口径是什么」。
ALTER TABLE flow_phases ADD COLUMN parallel_group TEXT NOT NULL DEFAULT '';
ALTER TABLE flow_phases ADD COLUMN join_policy TEXT NOT NULL DEFAULT 'all';
