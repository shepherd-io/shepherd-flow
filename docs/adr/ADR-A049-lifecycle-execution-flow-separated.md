# ADR-A049: 生命周期与执行 Flow 分离

- **ID**：ADR-A049
- **Date**：2026-11-28
- **Status**：proposed（待评审）
- **Supersedes**：ADR-A047, ADR-A048
- **Context**：现有 Flow 技能记录的是「一件事怎么做」——步骤、检查点、工具、拆解建议。它不是工作项生命周期。此前把状态机并入 Flow 版本，虽然解决了独立 Workflow 聚合的问题，但仍然把「怎么做」和「在哪、谁负责、何时完成」绑在一起：Flow 一改，状态语义就可能跟着漂；状态机一改，又要重发 Flow。备选：① Flow 包含生命周期；② 生命周期包含 Flow 步骤；③ 生命周期与执行 Flow 分离，Flow 只负责步骤/检查点/拆解，生命周期只负责状态/角色/验收。① 会让方法演化冲击状态契约，② 会让状态机承担执行细节，③ 才能让两者独立成长、在绑定点组合。
- **Decision**：`lifecycle_*` 独立建模，负责 story/bug 的状态、迁移、角色、完成策略和归档；`flow_*` 只负责执行步骤、检查点、工具与拆解建议，不包含 Issue 状态 schema。Issue 固定一个 `lifecycle_version_id`；Flow 通过 `flow_bindings` 绑定到 issue/phase/task 作用域，每个绑定独立固定 `flow_version_id`，并带 `binding_role=primary|sub`。每个进入执行的 Issue 恰好一个 active 主 Flow，Sub Flow 只能挂在 Phase / Task 下。Flow 的 `step_kind=phase/task/checkpoint/activity` 决定生成结构或门禁；步骤完成不等于状态完成。联调验收是 Flow Gate，最终完成确认只由生命周期迁移完成。现有 15 个 Flow 全部注册为执行 Flow，不新增 15 套生命周期；`ops-check` 是 business line，`flow-selector` 是选择器。
- **Consequences**：API 分成 Flow、Lifecycle、Flow binding、状态迁移四类；Flow 和 Lifecycle 各自版本化、各自成长，不再争夺同一个版本时钟；现有 `issue_flow_bindings` 扩为 `flow_bindings`，旧行回填 `binding_role=primary`、`scope_kind=issue`、`origin=legacy`；31 条空版本绑定标 `legacy`，108 条无绑定 Issue 标 `unbound`；Task 保持四态；归档仍在生命周期终态完成。
- **Related**：[design/lifecycle-and-execution-flow.md](../design/lifecycle-and-execution-flow.md)、[design/work-item-status-and-roles.md](../design/work-item-status-and-roles.md)、[design/flow-engine.md](../design/flow-engine.md)、[design/api-and-state-integrity.md](../design/api-and-state-integrity.md)
