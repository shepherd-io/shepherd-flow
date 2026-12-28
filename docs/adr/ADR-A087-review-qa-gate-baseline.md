# ADR-A087: 0.4.0 设计基线：Issue 级 Review / QA 门禁、门禁开关、First Owner 与 PR 位置

- **ID**：ADR-A087
- **Date**：2026-12-20
- **Status**：accepted（设计基线，尚未实现；落地分卡见 0.4.0 规划。相关文档：[工作项状态与角色](../design/work-item-status-and-roles.md) §2.1 / §2.2 / §3.2.1 / §3.5 / §8.7、[生命周期与执行 Flow](../design/lifecycle-and-execution-flow.md) §3.5–§3.7、[术语表](../design/glossary.md)）
- **Context**：现有设计把 QA / Reviewer 当作 Flow 的 `assignee_role`，把最终验收只放在 `resolved -> done` 的完成确认上，缺少「整体 Review / QA」门禁，也没有第一责任人。0.4.0 团队协作闭环需要补这三块。核对过的冲突与备选：(1) 通用 Review / QA 若留在 Flow 层，作用域只有单个 Task 或阶段，且会与 Issue 级完成确认形成两套角色；(2) 若引入通用 `issue_roles` 表，会造出第三套角色系统并与 `ROLE_ORDER` 权限表打架；(3) 首个 Task claim 若自动 `open -> in_progress`，会绕过主 Flow 守卫，若因「Issue 已被认领」拒绝其他 Task claim，会破坏多 Task 并行；(4) 门禁开关若在运行时不规则回溯，会改写历史结论或让在途 Issue 漂移；(5) PR 若建模为 Task / Flow 状态，会把代码托管细节塞进状态机。
- **Decision**：
  1. **状态机扩为十个状态**：`open -> assigned -> in_progress -> resolved -> reviewed -> accepted -> done`，保留 `reopen` / `refused` / `closed`；`resolved` = 执行完成待 Review，`reviewed` = Review pass 待 QA，`accepted` = QA pass 待 Verifier 完成确认；`done` 仍只由完成确认写入。
  2. **Review / QA 是 Issue 级顺序门禁**，属于生命周期层，不是 Flow 通用角色；Flow 层只保留任务执行、自测、局部/模块检查与 `integration_acceptance` 联调 Gate；Flow 的 `gate_kind=review` 为步骤内局部/模块检查，同名不同层。
  3. **显式槽位** `issues.reviewer_uid` / `issues.qa_uid`，不引入通用 `issue_roles` 表，不进入 `ROLE_ORDER`；门禁结论写 `issue_gate_results`（只追加，`decision=pass|rework|skipped`），绑定交付快照 `snapshot_ref`。
  4. **返工失效**：Review / QA 判 `rework` 或完成确认打回 ⇒ `reopen`，旧快照上的 Issue 级门禁 `pass` 全部失效，重新按顺序过门；历史结论只读保留。
  5. **两级开关**：项目级 `review_required` / `qa_required`（默认关闭）；Issue 级 `review_policy` / `qa_policy` ∈ `inherit|require|skip`（默认 `inherit`）；管理员（maintainer / owner）维护；已通过 / 已跳过的门禁是历史事实不回溯；跳过写 `skipped` 且不进入对应 pass 状态，状态只表示最后通过的 Gate；策略变更写 domain event。
  6. **First Owner**：首个领取该 Issue 任意 Task 的人写入不可变的 `first_owner_uid` / `first_owner_at_ms`；Issue 无 `assignee` 时自动设 `assignee`（已有经办人不覆盖）；转交只改 `assignee`；不改 Issue 状态（不隐式 `open -> in_progress`）、不阻断其他 Task claim；不是 `ROLE_ORDER` 角色，不授予权限。
  7. **PR 位置**：PR 是 Issue 级集成产物，不是 Task / Flow 步骤 / 门禁状态；`resolved` 时 ready，Review 通过后合并，QA 验证合并后的集成产物 / staging；默认一个 Issue 一个集成 PR，可多 PR；PR 级 review 不能替代 Issue 级 `reviewed` 门禁。
- **Consequences**：门禁开启时 `resolved` 不再是完成确认的唯一起点，`done` 只能由 `accepted`（或门禁全部未生效时的 `resolved` / `reviewed`）确认；完成确认卡改在 `accepted` 发出（门禁关闭 / 跳过时行为不变）。`reviewer_uid` / `qa_uid` 缺失时 `in_progress -> resolved` 直接拒绝（`reviewer_uid_required` / `qa_uid_required`），越权返回 `not_reviewer` / `not_qa`，自审返回 `self_review` / `self_qa`。First Owner 只影响 assignee 投影与读面字段，不改变 claim 租约语义与主 Flow 守卫；Permission 仍由角色门槛与后续 `own/assignee` 条件层（`issue:start_own` / `issue:resolve_own` / `issue:assign_own`）决定。本 ADR 仅是文档基线，实现按 0.4.0 规划分卡落地（门禁核心 → 开关与 PR 集成）。
- **Related**：[工作项状态与角色](../design/work-item-status-and-roles.md)、[生命周期与执行 Flow](../design/lifecycle-and-execution-flow.md)、[术语表](../design/glossary.md)、[Flow 绑定主次模型](../design/flow-binding-roles.md) §6.3、[对外接口与状态完整性](../design/api-and-state-integrity.md) §十四
