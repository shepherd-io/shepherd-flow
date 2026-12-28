# ADR-A050: 联调验收与完成确认分离

- **ID**：ADR-A050
- **Date**：2026-11-28
- **Status**：proposed（待评审）
- **Context**：资源开发和玩法系统开发里，不同阶段由不同角色完成，执行本身需要一个跨任务、跨角色的联调验收门禁。此前只有“Task 完成”和“Issue 验收”两层，导致两个问题：一是把联调验收塞进某个 Task，形成第二套任务验收；二是把联调验收直接当成 Issue `done`，让 Flow 写了生命周期终态。备选：① 验收只做 Issue 生命周期迁移；② 验收做成独立 Task；③ 拆成 Flow 的联调验收 Gate + Lifecycle 的完成确认。① 无法表达执行层的集成质量门禁，② 会制造任务级验收和第二套状态机，③ 才能让执行验收与最终收口各归其位。
- **Decision**：联调验收是 Flow 的 `checkpoint`，`gate_kind=integration_acceptance`；可以 `pass` / `rework`，`rework` 必须指定 `rework_to`，只触发返工，不改变 Issue 状态。`resolved` 的含义是“执行完成、联调验收通过、等待完成确认”；`in_progress -> resolved` 的守卫要求所有必需 Task `resolved` 且所有必需联调 Gate `pass`。`resolved -> done` / `reopen` 是完成确认，由 Verifier 或人类 Issue owner 执行。联调验收人（Integrator）是 Flow 角色；完成确认人（Verifier）是 Lifecycle 角色。个人模式由人类 Issue owner 完成确认；协作模式由独立 Verifier 完成确认。`flow_gate_results` 只追加，不覆盖历史。
- **Consequences**：API 分成 Flow Gate 决策与 Lifecycle 迁移两类；`record_verdict` 不再把任务置 `done`；阶段图需要 `depends_on` / `rework_to` / `gate_policy`；`flow_tasks` 需要 `assignee_role`、`flow_binding_id`；单人模式仍由人类确认，不因“没有第二个人”而跳过；团队模式可以把联调验收交给技术负责人/QA，但最终完成确认仍须独立。
- **Related**：[design/lifecycle-and-execution-flow.md](../design/lifecycle-and-execution-flow.md)、[design/work-item-status-and-roles.md](../design/work-item-status-and-roles.md)、[design/flow-engine.md](../design/flow-engine.md)、[design/api-and-state-integrity.md](../design/api-and-state-integrity.md)、[design/glossary.md](../design/glossary.md)
