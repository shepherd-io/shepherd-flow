# ADR-A081: 授权级进入运行时 gate（`acting_as` + owner 天花板）

- **ID**：ADR-A081
- **Date**：2026-12-13
- **Status**：accepted（落地 [智能体归属 · §八](../design/agent-ownership.md#八运行时判定核验链从五级变六级28-p1b--51-p5a) · `src/shepherd/flow/grant_policy.py`、`src/shepherd/flow/subjects.py`（`_check_grant` / `_check_project` 的 `owner_ceiling`）、`src/shepherd/api/auth.py`（`X-Shepherd-Acting-As`）、`src/shepherd/api/errors.py`、`src/shepherd/identity_ownership.py`（`backfill_default_grants`）、`tests/test_grant_policy.py`、`tests/test_subjects_ownership_gate.py`）
- **Context**：授权表（`agent_permission_grants`）在 P0–P3 里只被写、不被读 —— 智能体能做什么完全由项目角色决定，「授权清单」形同备注。P5a 要把它变成运行时判据，于是有三个岔口：(1) **授权取代项目 ACL**（只查授权表，角色不再判）—— 授权是资源域级的，一旦取代 ACL 就等于把「这个项目让不让你做」抹平；(2) **两个判据都要过，且不设 owner 天花板** —— 那么 owner 把自己做不了的事授权给分身，就多出一条绕过 owner 自身角色的提权面；(3) **两个判据都要过，同时叠加 owner 角色上限**。
- **Decision**：走 (3)，并把两处边界写死：
  1. **授权是天花板，不是 ACL 替代品**：`grant` 级排在 `project_authorized` 之前（先证明「你有这项授权」，再证明「这个项目让你做」），两级都过才算通过。动作 → 作用域的映射收在 `grant_policy.ACTION_GRANT_SCOPE`，**必须对 `authz.ACTION_MIN_ROLE` 穷尽**（`None` = 永不授予智能体，是显式裁定而非漏写），穷尽性由测试直接比对键集合保证。
  2. **`self` 模式也施加 owner 天花板，但只在 owner 于目标项目里有成员行时生效**：owner 不是成员 ⇒ 没有可施加的上限（智能体的项目权限来自项目管理员把它拉进项目，不是 owner 转移的）。一律拒会把「只加智能体、不加 owner」的既有部署在升级当天全部打成 403，并把责任指向一个可能无权加自己进项目的人。
  3. **身份维度 `X-Shepherd-Acting-As: self|owner` 只给智能体凭据用，且只来自 header**：`self` ⇒ 项目角色按智能体算但 owner 也须够；`owner` ⇒ 项目角色按 owner 算、任务责任仍按智能体算。人类 / app 声明 `owner` ⇒ 400 `acting_as_not_supported`（把「这个人是谁」变成请求参数的入口）；取值非法 ⇒ 400 `invalid_acting_as`（不默默当 self）。
  4. **拒绝码分两档**（都 403）：`grant_missing`（下一步找 owner 授权）与 `owner_forbidden_role`（下一步找 owner 提角色）。合并会把责任指错人。
  5. **存量绑定回填是显式运维动作**：`shepherd ownership backfill-grants [--apply]` 只给「active 绑定、零授权」的智能体补 `DEFAULT_SELF_GRANTS`，不推断 owner 组授权、不动 revision（抬版本会让所有在跑凭据立刻 `authz_stale`）；`legacy_unbound` 凭据继续放行并留痕，不替它回填。
- **Consequences**：授权从「记账」变成「生效」，配置错误会以 403 的形式立刻暴露（而不是静默放行）。代价：新增一处必须与 `ACTION_MIN_ROLE` 同步维护的映射表（靠穷尽性测试兜底）；`grant` 级每次受保护调用多一次授权表读（随 uid 走索引，量级同归属读）；「owner 不是项目成员 ⇒ 不设上限」是一条刻意的宽松边界，集成方若要求 owner 强制成为成员，应在项目成员管理入口做（P5b），不要在 gate 里加第二套判据。P5b 的授权管理 HTTP 端点尚未开放，当前改授权仍走 CLI / `OwnershipStore.set_grants`。
- **Related**：[design/agent-ownership.md §八](../design/agent-ownership.md#八运行时判定核验链从五级变六级28-p1b--51-p5a)、[api-v1.yaml](../contracts/api-v1.yaml)、`src/shepherd/flow/grant_policy.py`、`src/shepherd/flow/subjects.py`、`src/shepherd/api/auth.py`、`src/shepherd/api/errors.py`、`src/shepherd/identity_ownership.py`、`tests/test_grant_policy.py`
