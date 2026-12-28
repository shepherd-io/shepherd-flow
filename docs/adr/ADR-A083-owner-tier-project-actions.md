# ADR-A083: owner-tier 项目动作分档（归档 / 越闸 / 项目设置 → maintainer）

- **ID**：ADR-A083
- **Date**：2026-12-15
- **Status**：accepted（落地 `src/shepherd/flow/authz.py`（`ACTION_MIN_ROLE`）、`src/shepherd/flow/grant_policy.py`（`ACTION_GRANT_SCOPE` / `ACTION_OWNER_GRANT_SCOPE` / `SCOPE_MIN_ROLE`）、`docs/contracts/api-v1.yaml`、`docs/api/接入指南.md`、`docs/design/api-and-state-integrity.md`、`tests/test_flow_authz.py`、`tests/test_grant_policy.py`、`tests/test_grant_ceiling.py`）
- **Context**：维护项目的智能体只有 `maintainer`（或平台管理员）角色时，连单字段可逆的项目配置都改不了，只能升级到 `owner` —— 那会连 `project:delete` / `project:member_manage` 一起给出去。备选：(1) 保持 owner 档、仅靠审批卡（#110b）；(2) 把可逆 / 有审计的动作降到 maintainer，破坏性与授权性动作仍锁 owner。
- **Decision**：`project:update`、`issue:archive`（含 `story:archive` 别名）、`issue:override_gate`（含 `story:override_gate` 别名）最低角色 owner → maintainer；`issue:delete`、`project:delete`、`project:member_manage` 保持 owner。同步授权映射：`issue:override_gate` 由 `None` 改为 `task:manage`（与验收 / 联调 Gate 同域），`project:write` / `issue:archive` 的 `SCOPE_MIN_ROLE` 降为 maintainer（无剩余 owner 档作用域）。本卡不做审批授权（#110b）与 platform-admin 路径（#110c）。
- **Consequences**：maintainer 可直接改 `operating_mode` / `display_name`、归档与越闸（仍有事件留痕；未完成目标的归档仍走人类授权）；developer 及以下仍 `403 forbidden_role`。升级后此前冻结在 owner 档的写面开放给 maintainer，破坏性动作边界不变。
- **Related**：[design/api-and-state-integrity.md](../design/api-and-state-integrity.md)（§4/§5）、[contracts/api-v1.yaml](../contracts/api-v1.yaml)、[api/接入指南.md](../api/接入指南.md)、`src/shepherd/flow/authz.py`、`src/shepherd/flow/grant_policy.py`
