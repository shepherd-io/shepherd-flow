# ADR-A052: 阶段图用显式边表达，阶段状态是推导出来的

- **ID**：ADR-A052
- **Date**：2026-11-29
- **Status**：accepted
- **Context**：`flow_phases` 只有 `sequence`，`refresh_phase_statuses` 只按 `i+1` 解锁，表达不了并行分支、汇合、返工；`task_dependencies` 表存在但没有写入方。备选：① 在 `flow_phases` 上加 `depends_on_json`/`parallel_with_json`，让排序字段自己表达图；② 复用 `sequence` 加约定（偶数并行、奇数汇合）；③ 新增实例级显式边表 `flow_phase_edges`，`depends_on` 无环参与解锁、`rework` 允许有环不参与解锁。① 成环判定只能整段解析 JSON、返工回路无法只增不改地审计；② 把语义压进整数，读一次就要解释一次；③ 才能让「初始偏序」和「返工回路」各自可查、可校验。
- **Decision**：图的边落 `flow_phase_edges(issue_id, from_phase_id, to_phase_id, edge_kind ∈ {depends_on, rework, handoff}, created_at_ms)`，唯一约束 `(issue, from, to, kind)`；`flow_phases` 只补两条非图元数据 `parallel_group`（展示用）与 `join_policy`（当前只有 `all`）。`create_issue` 的 `phases` 入参接受 `key` / `depends_on` / `parallel_group` / `join_policy` 与任务级 `depends_on`，引用/自环/成环在**事务之外**校验，拒绝时一行不写。`refresh_phase_statuses` 改为拓扑序推导（Task 集合 + 入边完成 + 审批态保护），`blocked` 是读面派生态、不新增第五个任务状态。没有 `depends_on` 边的 Issue 逐字沿用 `sequence` 推导。
- **Consequences**：并行/汇合/返工可以被真实表达并被测试（`tests/test_flow_phase_graph.py`）；返工边是只增的历史事实。代价：多一张表与一次拓扑排序；`join_policy` 只有 `all`，`any`/`quorum` 需要先定义语义；模板声明的依赖写错时只告警不阻断（结构优先于图）。
- **Related**：[阶段图](../design/flow-phase-graph.md)、[生命周期与执行 Flow](../design/lifecycle-and-execution-flow.md)、[对外接口与状态完整性](../design/api-and-state-integrity.md)、`src/shepherd/flow/phase_graph.py`、`src/shepherd/migrations/037_flow_phase_edges.sql`
