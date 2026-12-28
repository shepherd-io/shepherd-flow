# ADR-A092: owner 归属读面对所有登录用户可见，grant / 申请明细权限不变（#377）

- **ID**：ADR-A092
- **Date**：2026-12-23
- **Status**：accepted（落地 [agent-ownership](../design/agent-ownership.md) §六.1、[access-and-membership](../design/access-and-membership.md) §三、[api-v1.yaml](../contracts/api-v1.yaml)、`src/shepherd/api/app.py`、`src/shepherd/identity_store.py`、`src/shepherd/identity_ownership.py`、`tests/test_api_identity_owner_surface.py`）
- **Context**：0.5.1 第 2 步（#377）。智能体的 owner 是责任关系，但读面上 `GET /v1/identities/{uid}` 只返回身份与绑定，看不到「这是谁负责的」；批量展示（门户列表 / 看板）还得逐个调 owner-only 端点，普通登录用户直接 403。备选：(1) 按项目成员或调用者裁剪 owner 字段 —— 否决：责任关系不是隐私，裁剪后同一智能体在不同调用者眼里归属不同，排障与责任追溯失真；(2) 放开 `GET /v1/agents/{agentUid}/ownership` 与 `GET /v1/owners/{ownerUid}/agents` —— 否决：它们还带 `grants` 与申请明细，是管理面不是归属面；(3) 只改 `GET /v1/identities/{uid}` 而不提供批量 —— 否决：列表场景 N+1，且每次都要过一遍鉴权。
- **Decision**：
  1. **D2 全局可见**：`GET /v1/identities/{uid}` 与新增的 `POST /v1/identities/resolve` 对任意已登录调用者返回 `owner_uid` 与 `owner_display_name`（owner 的 `identities.display_name`），不按项目或调用者裁剪。
  2. **只对 active agent 绑定有值**：`kind == "agent"` 且 `agent_ownership` 为 `active` 时才有值；revoked / unbound / 不存在 / 人类 / app ⇒ 两个字段都是空串，且响应形状始终带这两个字段（含 `exists:false` 最小投影）。数据源是 active `agent_ownership`，**不**回退到 legacy `agent_keys.owner_uid` 自述。
  3. **只读批量解析**：`POST /v1/identities/resolve` 走读侧鉴权（不进写侧审批 / 幂等），请求体只认 `{"uids": [...]}`（非空数组、最多 200 项、每项非空字符串，非法输入 400），重复 uid 去重并保留首次出现顺序，响应数组与去重后顺序逐项对齐、每项与 detail 同形状；不建库、不建身份、不写库。
  4. **管理面权限不变**：`GET /v1/agents/{agentUid}/ownership` 与 `GET /v1/owners/{ownerUid}/agents` 仍是 owner-only（它们还带 `grants` / 申请明细）。
- **Consequences**：归属读面不再有「看不见 owner」的盲区；身份读面的响应新增两个字段（含 `exists:false` 分支），旧客户端忽略未知字段即可兼容。`owner` 成为公开可读事实，但 `grants`、申请材料与写路径的权限边界原样保留。无 schema 迁移，无新增写路径。
- **Related**：[agent-ownership](../design/agent-ownership.md)、[access-and-membership](../design/access-and-membership.md)、[api-v1.yaml](../contracts/api-v1.yaml)、`src/shepherd/api/app.py`、`src/shepherd/identity_ownership.py`
