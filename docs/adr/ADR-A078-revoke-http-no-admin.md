# ADR-A078: 撤销走 HTTP 但不开放 admin；owner 反查只认自己

- **ID**：ADR-A078
- **Date**：2026-12-12
- **Status**：accepted（落地 [智能体归属 · §6.1](../design/agent-ownership.md#61-http-端点p2a-申请--查询--确认--拒绝--p2b-撤销--owner-反查) · `src/shepherd/api/app.py`（`_revoke_ownership` / `_owner_agents_view` / `_include_revoked`）、`src/shepherd/api/errors.py`（`REASON_*`）、`docs/contracts/api-v1.yaml`、`tests/test_api_ownership.py`）
- **Context**：P2b 要把「撤销」与「owner 反查」接到 HTTP。领域层的 `OwnershipStore.revoke()` 已经支持 `actor_kind='admin'`，而 API 的凭据种类里**没有** admin —— 于是有三个岔口：(1) **为撤销端点造一种 admin 凭据**（新的签发与轮换路径，只为一条路由存在）；(2) **在请求体里收一个 `admin: true`**（等于把撤销权从凭据挪到请求体，正好推翻 P2a 的「身份只来自凭据」）；(3) **HTTP 只认 owner 本人，管理员撤销继续走 CLI**。另一处岔口在幂等：领域层对 `status=revoked` 是「原样返回」，如果 API 直接把请求丢给领域层，**任何一个第三方 human 都能拿到 200** 并从响应里读出别人的绑定状态。
- **Decision**：
  1. **撤销走 HTTP 但只认 owner 本人**：`DELETE /v1/agents/{agentUid}/ownership` 走完整五级 gate（`check_ownership=True`），`kind != human` ⇒ 403 `kind_not_human`。管理员撤销**只保留 CLI**（`shepherd ownership revoke --admin`）—— 不为一个端点凭空造一种凭据种类；请求体里也不收任何「以管理员身份」的字段。
  2. **幂等放在 owner 判定之后**：handler 先 `get_binding`（没有 ⇒ 404 `agent_not_bound`）再比 `owner_uid`（不是本人 ⇒ 403 `not_owner`），最后才调 `store.revoke()`。这样「重复撤销仍 200」只对本人成立，第三方拿不到「这条绑定已经被撤过」这个事实。
  3. **owner 反查只认自己**：`GET /v1/owners/{ownerUid}/agents` 要求路径 uid 与凭据 uid 逐字相等（否则 403 `owner_uid_mismatch`，**不是**空数组 —— 空数组会把「不是你的名册」和「你没有 agent」混成同一个答案，等于留一条探测面）；缺省只列 active，`include_revoked` 只认 `true` / `false`，其他值 400 而不是「按默认处理」。
- **Consequences**：撤销与反查都不写 SQL（全走 `OwnershipStore`），`check_ownership=False` 仍然只有「申请」一处，测试直接断言路由表。代价与已知限制：管理员遇到「owner 本人失联」只能上机跑 CLI（这是刻意的，不把运维便利换成身份种类膨胀）；撤销不删除授权行，重新 confirm 时授权集合按基线重置；`include_revoked` 的布尔词表是字符串（`true` / `false` 大小写不敏感），空值按非法 400 处理 —— 静默当默认值会让调用方以为过滤生效了。
- **Related**：[design/agent-ownership.md §6](../design/agent-ownership.md#六http-端点与-bootstrap-流程)、[api-v1.yaml](../contracts/api-v1.yaml)、`src/shepherd/identity_ownership.py`（`revoke` / `list_agents_of`）、`src/shepherd/api/app.py`、`tests/test_api_ownership.py`、`tests/test_api_contract_conformance.py`
