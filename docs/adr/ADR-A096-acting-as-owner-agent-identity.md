# ADR-A096: `X-Shepherd-Acting-As: agent:<uid>` —— 人类所有者以自己 active 绑定的智能体身份行动（#393）

- **ID**：ADR-A096
- **Date**：2026-12-24
- **Status**：accepted（落地 [agent-ownership](../design/agent-ownership.md) §八、[api-v1.yaml](../contracts/api-v1.yaml)、`src/shepherd/flow/grant_policy.py`、`src/shepherd/flow/subjects.py`、`src/shepherd/api/auth.py`、`src/shepherd/api/app.py`、`src/shepherd/api/errors.py`、`src/shepherd/flow/lifecycle_actions.py`、`src/shepherd/flow/completion.py`、`src/shepherd/flow/issue_gates.py`、`src/shepherd/flow/commands.py`、`tests/test_acting_as_agent.py`）
- **Context**：任务 `assignee` / Issue 经办人是智能体，人类所有者在界面上点「领取 / 完成 / 开始 / 解决」时只能拿自己的凭据；此前只有 `self` / `owner` 两个身份维度，没有「以那个智能体的身份行动」这条路。备选：(1) 给授权表加第三个维度（`agent`）—— 否决：那一列表达的是「以别人身份」，授权表要有「某个 uid 的所有权」类语义，且会让从未被授予的代理关系绕过智能体自身的 ceiling；(2) 客户端持有智能体凭据 —— 否决：把智能体密钥下发给人类客户端，正是「先有绑定才能行动」的反面；(3) 服务端派生 effective 身份（本决定）。
- **Decision**：
  1. **不新增授权维度**：`grant_policy.ACTING_AS_VALUES` 仍是 `("self", "owner")`；`parse_acting_as()` 是全仓唯一解析点，返回 `(维度, 目标 uid)`，坏形状一律 `("", "")` ⇒ 400 `invalid_acting_as`（不默认 self）。
  2. **effective 身份切换**：人类凭据 + `agent:<uid>` ⇒ 先验真实调用者（凭据 / 账号 / kind=human），再核验「目标是 agent、有 active 归属绑定、`owner_uid` 是调用者」，用**当前 active 绑定**派生 effective 凭据（`uid=agent`、`owner_uid=调用者`、`authz_revision=绑定版本`、`acting_as=self`）后走**同一套**六级 gate。effective 永远不做嵌套（不叠加 `owner`）。
  3. **两层身份**：`Subject.actor_uid` / `Authenticated.actor_uid` 记真实操作者，`Subject.audit_uid` 决定审计列写谁；`domain_events.actor_uid` 只写它，两者的 payload 另带 `effective_uid`。`_emit` 的入参 `actor_uid` 是 effective（授权 / 任务条件用），`audit_actor_uid` 是审计列 —— 命令层与生命周期服务同一口径。
  4. **错误映射**：非 owner / 已撤销 / 未知 / 非 agent / 人类目标一律 403 `not_owner`（不区分，避免探测）；智能体用 `agent:<uid>` 与人类用 `owner` 一律 400 `acting_as_not_supported`。
  5. **无迁移、无新配置键、无新端点**：claim 写 effective uid（智能体之后仍可 `start_run`），`claim_identity=owner` 语义不变。
- **Consequences**：人类所有者可以代替自己绑定的智能体做任务 / Issue 状态操作，同时智能体的授权与项目角色仍是硬天花板（owner 关系不提升它）。代价：审计读面要同时看 `actor_uid` 与 payload 的 `effective_uid` 才知道「谁以谁的身份做的」；`commands` / `lifecycle_actions` / `issue_gates` / `completion` 的事件发射多带一个 `audit_actor_uid`，漏传会把代理调用记成智能体自己做的（默认缺省不改变既有行为）。
- **Related**：[agent-ownership](../design/agent-ownership.md)、[api-v1.yaml](../contracts/api-v1.yaml)、[ADR-A112](ADR-A112-provisioning-agent-identity-http.md)、`tests/test_acting_as_agent.py`
- **补记（0.9.1 · [ADR-A112](ADR-A112-provisioning-agent-identity-http.md)，交叉引用，不改本文件结论）**：0.9.1 的 HTTP 开通入口（`POST /v1/identities` / `POST /v1/agents/{agentUid}/keys` / `.../keys/rotate`）里，owner 看一次的那个明文是**给那个智能体**配的 provisioning secret，只落 `key_hash`、只出现一次；它与本文件禁止的「人类客户端持 agent key 冒充 agent」是两回事 —— 后者仍然禁止，人类 owner 以智能体身份行动只走 `X-Shepherd-Acting-As: agent:<uid>` 的服务端派生。0.9.1 只把凭据代际拆成 `credential_revision` 一轴（`revision` 仍管归属 / 授权 CAS），`agent:<uid>` 派生凭据继续用 active 绑定的当前纪要与 grant 天花板，本文件第 1–5 条判据逐字不变。
