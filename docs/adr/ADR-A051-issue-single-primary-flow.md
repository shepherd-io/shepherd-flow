# ADR-A051: Issue 必须有唯一主 Flow，Sub Flow 按作用域补充

- **ID**：ADR-A051
- **Date**：2026-11-29
- **Status**：proposed（待评审）
- **Context**：一个 Issue 可以绑定多个 Flow 后，如果所有绑定平级，就无法回答「谁负责切分初始阶段」。实际执行中，阶段边界必须只有一个来源；否则两个 Flow 各生成一套 Phase，任务归属和联调 Gate 都会冲突。备选：① 所有绑定平级，由读模型按时间取第一个；② 允许多个主 Flow，按优先级排序；③ 恰好一个主 Flow，其余只能是 Phase / Task 级 Sub Flow。① 把歧义留给调用方，② 仍然会产生两套阶段树，③ 才能让阶段切分有唯一责任。
- **Decision**：`flow_bindings` 增加 `binding_role=primary|sub`。每个 Issue 最多一个 active 主 Flow，进入执行时必须恰好有一个，作用域必须是 `issue`，且 Flow 必须具备 `bootstrap_capability=issue|any`；主 Flow 是初始 Phase / Task 切分的唯一来源。主 Flow 由业务线候选集收敛，不允许多个并绑。Sub Flow 只能绑定 `phase` 或 `task`，每个作用域最多一个 active Sub Flow，不能改变 Issue 生命周期或主 Flow 已切好的阶段边界。主 Flow 用部分唯一索引兜底；换主 Flow 必须新增绑定并把旧绑定标 `superseded`，已开始执行时必须带迁移方案。未绑定主 Flow 的 Issue 只能停留在 `open`，不能进入 `assigned` / `in_progress`。
- **Consequences**：新增 `primary_flow_required`、`primary_flow_conflict`、`primary_flow_scope_invalid`、`sub_flow_scope_invalid`、`sub_flow_conflict`、`flow_binding_superseded`；读接口返回 `primary_flow` 投影；31 条 legacy 绑定回填 `binding_role=primary`、`scope_kind=issue`、`origin=legacy`；108 条无绑定 Issue 保持 `unbound`，不能凭历史状态直接开始新执行；主 Flow 变更需要审计和迁移，不能原地改历史。
- **Related**：[design/lifecycle-and-execution-flow.md](../design/lifecycle-and-execution-flow.md)、[design/work-item-status-and-roles.md](../design/work-item-status-and-roles.md)、[design/glossary.md](../design/glossary.md)、[design/flow-engine.md](../design/flow-engine.md)
