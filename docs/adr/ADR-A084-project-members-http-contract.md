# ADR-A084: 项目成员管理走 HTTP 契约（复用 granted_at_ms 作 revision，不新增表）

- **ID**：ADR-A084
- **Date**：2026-12-16
- **Status**：accepted（落地 `src/shepherd/api/app.py`、`src/shepherd/api/reads.py`、`src/shepherd/api/errors.py`、`src/shepherd/flow/commands.py`、`src/shepherd/flow/authz.py`、`src/shepherd/approval/project_actions.py`、`docs/contracts/api-v1.yaml`、`docs/design/access-and-membership.md`、`docs/design/api-and-state-integrity.md`、`tests/test_api_project_members.py`）
- **Context**：门户需要查询项目成员、变更角色、撤销成员与读回授权事件，但 v0.2.0 只有 CLI 与库函数。备选：(1) 新增成员 revision 列 + 迁移；(2) 复用活跃成员行 `granted_at_ms` 作为成员投影的 `revision` 并把 upsert 改成单调递增；(3) 给智能体新增可授予的 member_manage 作用域。
- **Decision**：新增五个 HTTP 操作（列表/单成员/成员事件/角色变更/撤销），写路径统一 `project:member_manage`：owner 直通，maintainer+ 非 owner 复用 #110b 项目级审批（202，批准后在同一事务执行一次），owner 角色授予必须带人类审批上下文走既有 `propose_grant` + `approve_grant`。成员 `revision` 复用 `granted_at_ms` 并在 `_guarded_upsert_membership` 保证单调递增；撤销标 `revoked_at_ms`。成员变更写现有 `domain_events`（`member.*`），读回复用事件流。
- **Consequences**：零 schema 变更 / 零迁移；`granted_at_ms` 从此带版本语义（同毫秒也 +1）；`project:member_manage` 仍对智能体永不授予（成员写操作由人类凭据或人类审批执行）。成员事件读回是新接口，但复用现有事件账本与形状。已知限制：202 审批发起本身不按 `Idempotency-Key` 去重（沿用 #110b 现有行为）。
- **Related**：[access-and-membership](../design/access-and-membership.md) §八、[api-and-state-integrity](../design/api-and-state-integrity.md) §五/§十二、[api-v1.yaml](../contracts/api-v1.yaml)
