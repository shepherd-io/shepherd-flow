# ADR-A048: 状态机并入 Flow 版本，取消独立 Workflow 聚合

- **ID**：ADR-A048
- **Date**：2026-11-28

> 术语说明：本条中的 `Workflow` 是当时对被否决的独立状态机聚合的称呼；现行术语不再使用 `Workflow`，统一为 `Lifecycle`（状态机）与 `Execution Flow`（执行方法）。

- **Status**：superseded（两者独立建模）
- **Superseded by**：ADR-A049
- **Context**：内核既支持个人使用，也支持牧笛团队协作。个人模式没有独立验收人，完成需要人类确认；协作模式有独立验收人。需求与 Bug 目前状态相同，但它们是两个流程，后续会分别调整；状态若写死成全局枚举，流程编辑就会变成改代码。最初的方案是另建 `workflow_defs` / `workflow_versions`，但第一性原理分析发现这会与「可成长的 Flow」形成两个过程定义、两个版本时钟、两个发布入口和两个成长回路：`issue_flow_bindings` 已固定阶段模板版本，再加 `workflow_version_id` 会让同一个 Issue 可能按两套版本各走各的。备选：① 继续共用一套全局状态；② 独立 Workflow 聚合；③ 状态机作为 Flow 版本的一个面，随 Flow 版本原子发布。① 无法分化，② 会制造版本漂移，③ 才能同时满足分化、编辑、审计和单一成长闭环。
- **Decision**：把状态机并入 Flow 版本。`flow_defs` 表示流程家族（story/bug 两个 Issue 家族，另有 procedure 一类非 Issue Flow；`flow-selector` 只是选择器，不进入 Flow），`flow_versions` 同时包含阶段/任务结构、Issue/Task 状态 schema、迁移、守卫和完成策略；`flow_version_states` / `flow_version_transitions` 是版本子表，不是独立聚合。Issue 只固定一个 `flow_version_id`，Task 继承该版本，不再有独立的任务工作流版本。现有 15 个 Flow 分为 9 个 Issue Flow、5 个 Procedure Flow、1 个 Meta 选择器；`ops-check` 是 business line 装配，不是 Flow 家族。只有 story/bug 两族 Issue 状态 schema，Procedure Flow 不拥有 Issue 状态。创建 Issue 时把 `completion_policy` 解析为 `independent` 或 `human_confirm` 并快照到 Issue；项目 `operating_mode` 默认 `solo`，可改 `team`，但不动态改变在途 Issue。`done` / `closed` 进入终态即归档，取消独立 `archived` 业务状态；历史 `archived` 先标 `legacy_archived`，按证据映射，不静默算 `done`。
- **Consequences**：`Issue.status` 不再是全局枚举，API 需返回 Flow 版本元数据与 `available_actions`；当前负责人、迁移权限、完成守则由 Flow 版本数据驱动；Flow 编辑必须版本化，在途工作项不静默漂移；状态 schema 与阶段模板一起校验、一起算 digest；归档门禁从 status 触发器迁移到终态/人工收口两条路径；任务级验收写入需停止，改由 Issue 验收统一收口；跨版本指标必须按语义类别和 transition key 统计。
- **Related**：[design/lifecycle-and-execution-flow.md](../design/lifecycle-and-execution-flow.md)、[design/work-item-status-and-roles.md](../design/work-item-status-and-roles.md)、[design/flow-engine.md](../design/flow-engine.md)、[design/api-and-state-integrity.md](../design/api-and-state-integrity.md)
