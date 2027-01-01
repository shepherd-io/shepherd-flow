# ADR-A080: P4 门户不进入内核交付，归属管理只开放 API

- **ID**：ADR-A080
- **Date**：2026-12-12
- **Status**：accepted（取代 `agent-ownership.md` 中「剩余 P4（门户）」的旧口径）
- **Context**：归属绑定只在**多人协作**场景才有需求；通用 Web 面向个人使用，没有成员、角色、审批与多人权限模型，硬做一套能覆盖各种团队的门户，成本高且必然只覆盖一部分组织形态。内核侧已经具备完整的归属生命周期 API（申请 / 读绑定 / 读请求 / 确认 / 拒绝 / 撤销 / owner 反查），且这些能力与业务 Web 的个人模式无关。
- **Decision**：
  1. **P4 门户不作为内核交付物**：不新增归属管理页面，不把成员/角色/审批 UI 塞进通用 Web。
  2. **内核只维护 API 与 CLI**：多人协作的团队若要自己的门户、成员管理、审批流与通知，由集成方基于 `docs/contracts/api-v1.yaml` 自建；内核不为某个团队的 UI 形状做定制。
  3. **保留运维边界**：第一把凭据的铸造、管理员撤销仍走 CLI（API 没有 admin 凭据种类）；授权编辑当前没有 HTTP 端点，若接入方需要「确认后改授权」，另立契约任务，不混进 P4。**已被 [ADR-A112](ADR-A112-provisioning-agent-identity-http.md)（0.9.1）取代**：第一把凭据的铸造已有 owner HTTP 入口（`POST /v1/identities` + `POST /v1/agents/{agentUid}/keys`，以及无旧 key 的 `.../keys/rotate` 重置）；**管理员撤销仍只有 CLI**（HTTP 没有 admin 凭据种类），授权编辑的 HTTP 端点（`PUT .../ownership/grants` 等）见 [agent-ownership.md](../design/agent-ownership.md) §6.1。
- **Consequences**：少一个长期维护的前端面；内核交付面收敛为「状态机 + 契约 + 审计 + 运行时 gate」。代价是接入方要自己承担登录态、页面、通知与成员模型；内核只保证归属事实、版本线与错误码的稳定。归属 API 的契约测试与快照边界文档就是对接方的最小依据。
- **Related**：[design/agent-ownership.md](../design/agent-ownership.md)、[api-v1.yaml](../contracts/api-v1.yaml)
