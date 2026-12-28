# ADR-A093: 项目级 claim 身份策略：agent 默认 / owner 代领（#378）

- **ID**：ADR-A093
- **Date**：2026-12-23
- **Status**：accepted（落地 [api-and-state-integrity](../design/api-and-state-integrity.md) §6.4、[agent-ownership](../design/agent-ownership.md) §十二、[api-v1.yaml](../contracts/api-v1.yaml)、`src/shepherd/flow/claim_identity.py`、`src/shepherd/flow/commands.py`、`src/shepherd/api/app.py`、`src/shepherd/api/reads.py`、迁移 `060_claim_identity.sql`、`tests/test_claim_identity.py`）
- **Context**：0.5.1 第 3 步（#378）。智能体的任务责任单位默认是领取它的智能体凭据 uid；但有些部署里责任单位应是 owner 本人（人），一个 owner 下多个智能体应视为同一责任单位。备选：(1) 全局切换 —— 否决：不同项目责任口径可不同，且会破坏默认行为；(2) owner 模式下限制「只能由领取者本人完成」—— 否决：会降低效率，违背 D3（同一 owner 任意 active 智能体权限等价）；(3) 用 `X-Shepherd-Acting-As: owner` 顺带改变任务责任 —— 否决：违反 ADR 2026-12-13（该头只影响项目角色 / 授权）。
- **Decision**：
  1. **项目级设置** `projects.claim_identity`：`agent`（默认，旧行为逐字不变）/ `owner`；经 `PATCH /v1/projects/{projectId}/task-settings` 写入（maintainer · `project:update`），事件复用 `project.task_settings_changed`；迁移 060。
  2. **owner 模式**：`claim()` gate 4 接受 `assignee in (subject.uid, subject.owner_uid)`；owner 取自核验后的 `Subject.owner_uid`（active binding），legacy / 未绑定 fail closed（`owner_unknown`）；`claim.uid` 仍是智能体凭据 uid（租约 / fence / 接管 / `start_run` gate 3 不变），`task_claims.on_behalf_uid` 记 owner 快照；`flow_tasks.assignee` 与 `issues.first_owner_uid`（含自动指派）写 owner uid。
  3. **同 owner 可代完成**：`complete_task` developer fallback 在 owner 模式下接受 `assignee == own.owner_uid`（同一 owner 任意 active 绑定智能体），保留 `assignee == own.uid`；agent 模式行为不变（sibling 仍不算）。
  4. **读面**：`Claim.on_behalf_uid` 与 `TaskExecutionClaim.on_behalf_uid` 投影；事件 `on_behalf` 已有 owner，不新增字段。
  5. **切换语义**：不改写存量 Task 的 `assignee`；已有 active claim 保持 fence 身份，新 claim 按新策略；`owner -> agent` 后已写为 owner 的 Task 需改派或先切回 `owner`。
  6. **边界**：`X-Shepherd-Acting-As: owner` 只影响项目角色 / 授权，不改变任务责任。
- **Consequences**：默认 `agent` 模式零行为变化；owner 模式让看板显示人、同 owner 任意 active 智能体可代领 / 代完成，代价是切换 `owner -> agent` 时需要改派存量 owner-assigned Task（已在文档写明），legacy / 未绑定智能体在 owner 模式 fail closed（不回退自述 owner）。
- **Related**：[api-and-state-integrity](../design/api-and-state-integrity.md)、[agent-ownership](../design/agent-ownership.md)、[api-v1.yaml](../contracts/api-v1.yaml)、`src/shepherd/flow/claim_identity.py`
