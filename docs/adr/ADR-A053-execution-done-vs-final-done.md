# ADR-A053: 执行完成与最终完成分离；联调 Gate 结论用只追加账本

- **ID**：ADR-A053
- **Date**：2026-11-29
- **Status**：accepted
- **Context**：Task 原先只有 `done` 一个终态，「这一步做完了」与「多角色产出联调通过」混在同一个值里：验收一通过就写 `done`，阶段推导、依赖解锁、Issue 完成都读同一个字段，于是「谁在什么时候判定联调通过」查不出来，返工也只能回写状态、没有历史。备选：① 在 `flow_tasks` 上加 `integration_passed` 布尔列；② 让 Gate 结论覆盖写一行（`UNIQUE(binding_id, gate_key)` + `UPSERT`）；③ 新增只追加表 `flow_gate_results`，同一 `(binding_id, gate_key)` 以**最新一行**为有效结论。① 只能表达「通过了」、表达不了「谁判的、为什么、返工到哪」；② 「最新结论」会被覆盖，返工回路失去审计；③ 才同时满足可审计与可查询，代价是读侧要取最新一行（索引 `(issue_id, binding_id, gate_key, created_at_ms)`）。
- **Decision**：
  1. Task 四态 `open / assigned / in_progress / resolved`；`resolved` 只表示执行完成。旧值 `done` 迁移为 `legacy_done` 并继续算完成（`phase_graph.TASK_COMPLETE_STATES` 是唯一来源，`db.TASK_COMPLETE_STATUSES` 跟随）。
  2. 没有 `done` 写入路径：旧调用方传 `done` 一律归一化为 `resolved`；`resolved -> done` 的最终完成确认属后续生命周期，本阶段不实现。
  3. `flow_gate_results` 只追加：应用层只 `INSERT`，库层两只触发器拒 `UPDATE` / `DELETE`；两边各自独立成立，互不假设。
  4. `in_progress -> resolved` 守卫：Task 全完成 + 所有声明的联调 Gate 最新结论为 `pass`。Flow 未声明 Gate ⇒ 空真放行，但读模型如实给 `gate_mode='none'` / `gates=[]`，**不伪造 pass**。
  5. `rework` 只重开目标 Task、让下游重新阻塞，Issue 仍 `in_progress`；拒绝码按「客户端下一步不同」拆成 `tasks_not_resolved` / `integration_gate_required` / `integration_gate_failed`，与 `not_integrator`（角色不足）分开。
- **Consequences**：读侧必须区分「无 Gate」（空真）与「Gate 已通过」，否则会把没验过的当通过；老库没有该表时按「无 Gate」处理（不猜、不伪造）。Gate 判定权限沿用 `issue:gate_decide` = maintainer（Flow 上的 Integrator），与验收同档。内嵌 schema 与 `migrations/038_flow_gate_results.sql` 是同一份契约的两处，改一处要改两处。
- **Related**：[生命周期与执行流](../design/lifecycle-and-execution-flow.md) §3.5 / §八、[flow 引擎](../design/flow-engine.md)、[API 契约](../contracts/api-v1.yaml)、`src/shepherd/flow/gate_results.py`、`src/shepherd/flow/db.py`、`src/shepherd/flow/phase_graph.py`
