# 工作项状态与角色

> 面向读者：内核贡献者、API 实现者、工作台客户端开发者
> 前置阅读：[术语表](glossary.md)、[对外接口与状态完整性](api-and-state-integrity.md)、[流程引擎](flow-engine.md)、[生命周期与执行 Flow](lifecycle-and-execution-flow.md)

> 状态：proposed（2026-11-28；2026-12-20 增补 0.4.0 设计基线；2026-12-21 收口 0.4.0 落地注记；2026-12-27 增补 0.7.1 自定义字段 `required_at` 接点 §3.6）。本文的十个状态是默认生命周期版本的一个状态 schema，不是全局固定枚举；需求、Bug 是两个生命周期家族，任务状态属于 Task 生命周期，具体定义与版本规则见 [生命周期与执行 Flow](lifecycle-and-execution-flow.md)。**0.4.0 设计基线已全部落地**：`reviewed` / `accepted` 与 Issue 级 Review / QA 顺序门禁、`reviewer_uid` / `qa_uid` / `verifier_uid` 槽位（迁移 `054_issue_review_qa_gates.sql`）、项目级与 Issue 级门禁开关（迁移 `055_project_gate_switches.sql`）、First Owner（迁移 `051_issue_first_owner.sql`，见 §2.1）、`own/assignee` 条件层（§七）、Task key 与任务必填（迁移 `052_task_key.sql`，§8.8）、Task 生命周期（迁移 `053_task_lifecycle.sql`，§8.9）与 Issue 业务线分类（迁移 `056_issue_business_line.sql`，见 [业务线](business-line.md) §4.4）。PR 不托管 API：只作为 Issue 级门禁结论 `evidence` 里的 `pr` / `prs` 引用被校验与留痕。**0.6.0 工作流配置模型也已落地**（#407，迁移 `062_workflow_foundation.sql`）：全局状态 / Issue 角色目录、单一迁移策略引擎（`flow/status_policy.py`）与配置 API（`/v1/workflow`、项目绑定、Issue workflow 读面）—— 默认策略与 0.5.4 逐项一致，Task 状态机未改（0.6.0 不开放 Task 状态策略）；Task 角色见 §8.11。各节标注的「实现现状」是有效口径。

状态是工作项唯一的分类。内核只提供基础状态、角色和迁移规则；「我的待办」「待完成确认」这类视图由使用方按状态和角色自行组合，内核不再定义个人队列分类。

---

## 一、边界

### 1.1 工作项与任务

- **Issue（工作项）** 是对外容器，`type` 为 `story` 或 `bug`。
- **Task（任务）** 是执行单元，挂在 Phase 下，有独立的领取、执行和完成状态。
- **Integration acceptance（联调验收）** 是 Flow 里的执行门禁，不是独立任务。它检查多个 Task / 多个角色的产出能否协同工作；可以 `pass` 或 `rework`，不改变 Issue 状态。
- **Completion confirmation（完成确认）** 是工作项从 `accepted`（门禁全部未生效时也可从 `resolved` / `reviewed`）到 `done` 或 `reopen` 的生命周期迁移，是一次最终判定；交付记录、联调验收结论、Issue 级门禁结论和完成确认记录都是证据，不进入任务列表。

### 1.2 任务不设独立验收层

- Task 不设独立验收层。
- Task 由 Task 经办人直接交付；Task `resolved` 只表示执行完成，不等于联调验收通过，更不等于 Issue 完成。
- 联调验收发生在 Flow 的 Gate，不在单个 Task 上；多个 Task 的集成结果由 Integrator 判定。
- Issue 的经办人是这条工作项的总负责人；多 Task 时，Task 经办人对各自任务负责，Issue 经办人对整体交付负责。
- 最终完成确认只发生在 Issue 级，由 Verifier 或人类 Issue owner 执行。

---

## 二、角色

- **Reporter（报告人）**：发现问题或提出需求的人。可以是人，也可以是代用户录入的智能体。创建后不可变。
- **Creator（创建人）**：实际写入这条工作项的人。创建人与报告人可以不同。创建后不可变。
- **Assigner（分配人）**：最近一次分配动作的执行者。可以是人，也可以是被授权的智能体。随分配动作变化，历史写入角色事件。
- **Assignee（经办人）**：当前执行责任人，也是这条工作项的总负责人。同一时刻只有一个；为空表示未分配。
- **Verifier（完成确认人）**：最终完成确认责任人。同一时刻只有一个；协作模式必须独立于经办人，个人模式投影为人类 Issue owner。Verifier 不负责联调验收，联调验收由 Flow 的 Integrator 执行。
- **Owner（派发权归属）**：沿用现有 `issues.owner` 的语义，表示这条工作项由谁负责派发和收口。它不是项目 `owner`，也不是经办人。

「当前负责人」不是第六种角色，而是由状态和上述角色算出来的只读投影。

**Flow 角色不是生命周期角色。** 联调验收人（Integrator）、原画、模型、动作、特效、策划、程序、UI 等，都是 Flow 步骤的 `assignee_role`，不是 Issue 生命周期角色；Flow 步骤里名为 QA 的 `assignee_role` 也只负责该步骤内的局部/模块检查，不是 Issue 级 QA 门禁（见 §2.2）。Integrator 可以 `pass` / `rework` 联调 Gate，但不能把 Issue 写成 `done`；最终完成确认只属于 Verifier / 人类 owner。

### 2.1 First Owner（第一责任人，0.4.0 设计基线）

- **定义**：首个成功领取该 Issue 下任意 Task 的人（人或智能体）成为这条 Issue 的第一责任人。
- **写入时机**：首次 Task claim 成功的同一事务里写入 `first_owner_uid` / `first_owner_at_ms`。两个字段一旦写入**不可变**；后续改派、撤回、返工、再 claim 都不改写。
- **与 Assignee 的关系**：仅当 `issues.assignee` 为空时，自动把 `assignee` 设为 claim 者，并按现有分配路径写 `assigner_uid` / `assigned_at_ms` 与 `assignee` 角色事件；Issue 已有经办人时**不覆盖**。之后转交（reassign）只改 `assignee`，不改第一责任人。
- **不改状态（First Owner 这一投影本身）**：只写 assignee 与第一责任人字段，不直接写 Issue `status`。注意 0.8.2 · #540 起**同一个 claim 事务**里 Issue 状态会按任务聚合投影（`open` / `assigned` ⇒ `in_progress`，§8.16）—— 那是投影写手写的，不要求主 Flow（`require_primary_flow` 只守显式生命周期迁移的旧路径，见 [Flow 绑定主次模型](flow-binding-roles.md) §6.3）。
- **不阻断**：第一责任人与已存在的 `assignee` 都不阻断其他人在同一 Issue 的其它 Task 上 claim；claim 冲突只由 Task 的 claim / 租约语义决定（不因「Issue 已被认领」返回 409）。
- **不是权限角色**：First Owner 不是 `ROLE_ORDER` 角色，不是项目成员角色，也不进入 `issue_role_events` 的 `role` 枚举；不因第一责任人身份自动授予任何权限（能否 start / resolve 仍由角色门槛与 `own/assignee` 条件层判定，见 §七）。
- **读面与事件**：`GET /v1/issues/{issueId}` 投影 `first_owner_uid` / `first_owner_at_ms`；写入时发 `issue.first_owner_set` 事件（含 `first_owner_uid`、`first_owner_at_ms`、触发 claim 的 `task_id`）。

### 2.2 Issue 级门禁角色：Reviewer / QA（0.4.0 设计基线）

- **定位**：Reviewer（评审人）与 QA（质量门禁人）是 **Issue 级顺序门禁**的判定人，属于生命周期层，**不是** Flow 的 `assignee_role`，也不是 `ROLE_ORDER` 里的权限角色。
- **槽位**：第一版只用两个显式槽位 `issues.reviewer_uid` / `issues.qa_uid`，不引入通用 `issue_roles` 表；两个槽位不进入 `ROLE_ORDER`，不授予项目权限。
- **设置**：由项目管理员（`maintainer` / `owner`）设置；写入路径与 `verifier_uid` 同口径（Issue 角色写接口 / `resolve` body 可带），每次变更写 `issue_role_events`（`role=reviewer|qa`）与角色事件。
- **独立性**：门禁生效时，`reviewer_uid` / `qa_uid` 必须与经办人（及其 owner）**不同责任主体**，判据与完成确认的 `acceptance_independence` 相同（owner 级）；违反返回 `self_review` / `self_qa`。Reviewer 与 QA 之间默认不强制互异。
- **边界**：Reviewer 只能 `pass` / `rework` Review 门禁；QA 只能 `pass` / `rework` QA 门禁；两者都不能写 `done`，也不能改 Flow Gate 结论。

---

## 三、状态

以下十个状态是 `story-default` 和 `bug-default` 两个生命周期家族的默认状态 schema。两份定义目前内容相同，但分别版本化、分别编辑；需求以后可以加「待评审」，Bug 可以加「待复现」，互不影响。状态按「已经通过的 Gate」递增：`open -> assigned -> in_progress -> resolved -> reviewed -> accepted -> done`；保留 `reopen` / `refused` / `closed`。`reviewed` / `accepted` 属 0.4.0 已落地状态（迁移 `054_issue_review_qa_gates.sql`）；两道门禁默认关闭，缺省路径仍是 `resolved -> done`。

**实现现状（0.8.2 口径，读代码可核对）**：当前落地的内置状态目录是 **8 态**（`workflow_statuses`，`builtin=1`）—— `open` / `assigned` / `in_progress` / `resolved` / `reviewed` / `accepted` / `reopen` / `done`（`flow/workflow_config.py::BUILTIN_STATUS_KEYS`）。上文十态里的 **`refused` / `closed` 尚未落地**：不在内置目录、不是迁移目标、不在状态纠错目录（当前终态只有 `done`）；`archived` 是历史兼容值，不是状态目录项（§3.1）。默认策略 `default` 有 16 条迁移边（0.8.2 · #540 新增 `start_assigned` / `resolve_assigned` 两条），**没有**人工的 `open -> assigned` 边 —— `assigned` 由任务聚合的投影写手写入（§8.16），语义是「有已指派任务、且没有任何 `in_progress` 任务」（有主、未开工），与 `issues.assignee`（跟进人）无关；投影只在 `open` / `assigned` / `in_progress` 三种状态下生效。

### 3.0 状态来自生命周期版本

- `issues.status` 存状态的 `state_key`，状态的中文名、顺序、颜色、责任角色都从 `lifecycle_states` 读取。
- 允许的动作从 `lifecycle_transitions` 读取，不在代码里写 `if status == "resolved"`。
- 当前负责人从 `lifecycle_states.responsibility_role` 派生，不按状态名硬编码。
- 已创建的工作项固定在其 `lifecycle_version_id`；编辑生命周期不会改变在途工作项的可用动作。

**实现现状（0.8.2）**：`lifecycle_states` / `lifecycle_transitions` / `lifecycle_versions` 表族尚未落地；状态目录实际读 `workflow_statuses`，允许的迁移读 `workflow_transitions` + `workflow_transition_roles`（0.6.0 · #407，`flow/workflow_config.py` / `flow/status_policy.py`）。状态与角色按策略行（`workflow_policy_key`）解析，不按 `lifecycle_version_id`；`issues.lifecycle_version_id` 保留为空串（未版本化，读面如实返回）。

### 3.0.1 主 Flow 与子 Flow

- 每个进入执行的 Issue **恰好一个** active 主 Flow：`binding_role=primary`、`scope_kind=issue`。主 Flow 负责生成初始 Phase / Task 切分，是执行阶段划分的唯一来源。
- 一个 Issue 可以有 0..n 个 Sub Flow：`binding_role=sub`、`scope_kind=phase|task`；只负责该阶段/任务内部的做法，不改变 Issue 生命周期，也不改变主 Flow 已切好的阶段边界。
- 每个 Phase / Task 作用域最多一个 active Sub Flow；不要用多个 Sub Flow 抢同一个作用域。
- 业务线只提供候选集与默认值，最终必须收敛到一个主 Flow；`flow-selector` 多命中时由人选择，不自动并绑多个主 Flow。
- 允许先创建未绑定主 Flow 的裸 Issue，但它只能停留在 `open`；显式生命周期迁移（`start`）进入 `in_progress` 前必须绑定主 Flow，否则返回 `primary_flow_required`。0.8.2 · #540 的任务聚合投影写入 `assigned` / `in_progress` 不走这条守卫（投影不是人迁移，§8.16）。
- 更换主 Flow 必须新增绑定并把旧绑定标 `superseded`；未开始执行时可直接切换，已开始执行时必须带阶段/任务迁移方案，不原地改历史。
- `GET /v1/issues/{issueId}` 的 `flow_bindings` 必须返回 `binding_role`、`scope_kind`、`scope_id`、`state`；读面同时给出 `primary_flow` 投影，避免调用方自己猜主次。

主 Flow 相关错误码：`primary_flow_required`、`primary_flow_conflict`、`primary_flow_scope_invalid`、`sub_flow_scope_invalid`、`sub_flow_conflict`、`flow_binding_superseded`。

- **`open` 待开始**：刚创建，还没有经办人。
  - 当前负责人：派发权归属人；没有指定时，是有分配能力的项目角色。
  - 进入：创建工作项，或从 `assigned` 撤回分配。
  - 离开：分配为 `assigned`。重复/无效工作项也先分配，再由经办人拒绝、完成确认人确认关闭，不绕过 `refused`。
- **`assigned` 已分配**：有经办人，但还没开始。
  - 当前负责人：经办人。
  - 进入：从 `open` 分配经办人。
  - 离开：经办人开始进入 `in_progress`；撤回分配回到 `open`；经办人判定无需处理时进入 `refused`。
- **`in_progress` 进行中**：经办人已开始处理。
  - 当前负责人：经办人。
  - 进入：从 `assigned` 或 `reopen` 开始。
  - 离开：所有必需 Task `resolved`、所有必需联调 Gate `pass` 后，提交解决进入 `resolved`（执行完成，等待 Issue 级门禁或完成确认）；判定无需处理进入 `refused`。
- **`resolved` 已解决（待 Review）**：执行完成（所有必需 Task `resolved`、必需联调 Gate `pass`），Review 门禁尚未判定。
  - 当前负责人：下一道尚未判定且生效的门禁判定人——Review 生效时是 `reviewer_uid`；Review 未生效（关闭/按策略跳过）而 QA 生效时是 `qa_uid`；两道门禁都不生效时是完成确认人（Verifier）。
  - 进入：从 `in_progress` 提交解决；必须满足所有 Task 已解决、联调 Gate 已通过；协作模式还必须指定独立完成确认人；按有效策略要求还必须有 `reviewer_uid` / `qa_uid`（缺失返回 `reviewer_uid_required` / `qa_uid_required`）。
  - 离开：Review 通过进入 `reviewed`；Review 未生效且 QA 通过进入 `accepted`；两道门禁都未生效时完成确认通过进入 `done`；Review 判 `rework`（或两道门禁都未生效时完成确认打回）进入 `reopen`。
- **`reviewed` 已评审（待 QA）**：Issue 级 Review 门禁通过，等待 QA 门禁。
  - 当前负责人：QA 生效时是 `qa_uid`；QA 未生效（关闭/按策略跳过）时是完成确认人（Verifier）。
  - 进入：从 `resolved` 由当前 `reviewer_uid` 判 `pass`。
  - 离开：QA 通过进入 `accepted`；QA 未生效时完成确认通过进入 `done`；QA 判 `rework`（或 QA 未生效时完成确认打回）进入 `reopen`。
- **`accepted` 已验收（待完成确认）**：Issue 级 QA 门禁通过（Review 已通过或按策略跳过），等待 Verifier 完成确认。
  - 当前负责人：完成确认人（Verifier）。
  - 进入：从 `reviewed` 由 `qa_uid` 判 `pass`；或从 `resolved` 在 Review 未生效时由 `qa_uid` 判 `pass`。
  - 离开：完成确认通过进入 `done`；完成确认发现问题进入 `reopen`。
- **`done` 已完成**：完成确认通过。
  - 当前负责人：无。
  - 进入：从 `accepted` 完成确认通过；或门禁全部未生效时从 `resolved` / `reviewed` 完成确认通过。
  - 离开：终态。后续发现回归时新建工作项，或另行走特批重开；本版本不提供 `done -> reopen` 的常规路径。
- **`reopen` 重新打开**：任一门禁判 `rework` 或完成确认不通过，打回经办人。
  - 当前负责人：经办人。
  - 进入：从 `resolved` / `reviewed` / `accepted` 由 Review / QA 判 `rework` 或完成确认不通过（须带原因），或从 `refused` 完成确认人不同意拒绝结论；返工时旧交付快照上的 Issue 级门禁 `pass` 结论全部失效（见 §3.2.1）。
  - 离开：经办人重新开始进入 `in_progress`。
- **`refused` 已拒绝**：经办人执行后判定不需要处理、不是问题或无法复现，等待完成确认人确认。
  - 当前负责人：完成确认人（Verifier）。
  - 进入：从 `assigned` 或 `in_progress` 由经办人提交拒绝；必须填写拒绝原因，并指定完成确认人。
  - 离开：完成确认人确认拒绝成立进入 `closed`；不同意进入 `reopen`。
- **`closed` 已关闭**：拒绝结论被确认，确认确实不需要处理。
  - 当前负责人：无。
  - 进入：从 `refused` 由完成确认人确认。
  - 离开：终态。

### 3.1 现有 `archived` 与归档（`done ≠ archived`）

`archived` 是历史兼容状态，不再作为新生命周期版本的状态。**完成与归档是两件事情**：

- `issues.archived_at`：**只有显式归档**（`story_archive` / 人类提前收口）才写；进入 `done` **不写**（`confirm_done` 显式置回 NULL）。
- `issues.archive_reason`、`archived_by`：记录谁、为什么。
- `lifecycle_states.archive_on_enter`：**设计草案字段，未落地、不引入代码**。实际语义在 `flow.lifecycle_actions.AUTO_ARCHIVE_STATUSES`：只表示「对该状态显式归档时不需要人类二次授权」（当前仅 `done`）；**不表示进入该状态就自动归档**。
- 默认列表过滤 `archived_at IS NULL`；需要历史时显式 `include_archived=true`。

`done`（完成确认通过）**不自动归档**，也不解除话题绑定：验收通过后系统发一条**非审批**的完成提示（`story_card.completed_form`：验收通过 / 已完成 + 下一步归档），由人类显式 `story_archive`（或 `/archive`）收口；solo 模式的 Story 切换守卫另外提供 `archive_and_unbind`。归档仍走 `archive_issue()` 的门禁（非终态提前归档必须人类授权；终态 `done` 显式归档免二次授权，但归档动作本身仍要发生）。

迁移时保留现有 `status='archived'` 行，回填 `archived_at` 并标记 `legacy_archived`；不直接猜它是 `done` 还是 `closed`。当前生产库 119 条归档中，49 条所有任务完成、65 条部分完成、5 条没有任务，必须按证据分批映射。

### 3.2 状态迁移

允许的迁移：

- `open -> assigned`：分配经办人。
- `assigned -> in_progress`：经办人开始。
- `assigned -> open`：撤回分配或经办人拒绝接单。
- `assigned -> refused`：经办人判定无需处理。
- `in_progress -> resolved`：所有必需 Task `resolved`、联调 Gate `pass` 后，提交解决（进入 Issue 级门禁或完成确认）。
- `in_progress -> refused`：经办人判定无需处理。
- `resolved -> reviewed`：Review 门禁生效，且由当前 `reviewer_uid` 判 `pass`。
- `resolved -> accepted`：Review 未生效（关闭或按策略跳过），且由当前 `qa_uid` 判 `pass`。
- `resolved -> done`：Review 与 QA 都未生效，完成确认通过。
- `resolved -> reopen`：Review 判 `rework`（或两道门禁都未生效时完成确认打回）。
- `reviewed -> accepted`：QA 门禁生效，且由当前 `qa_uid` 判 `pass`。
- `reviewed -> done`：QA 未生效（关闭或按策略跳过），完成确认通过。
- `reviewed -> reopen`：QA 判 `rework`（或 QA 未生效时完成确认打回）。
- `accepted -> done`：完成确认通过。
- `accepted -> reopen`：完成确认打回。
- `reopen -> in_progress`：经办人重新开始。
- `refused -> closed`：完成确认人确认拒绝成立。
- `refused -> reopen`：完成确认人不同意拒绝结论。

不允许的迁移：

- `done -> reopen` 常规路径。回归应新建工作项，避免已完成记录被反复改写。
- **任何从 `done` 出发的迁移**（含自定义策略里的 `effect=normal` / `reopen` 边）：`done` 是唯一终态，不得作为迁移源 —— 写侧校验拒（`invalid_workflow_config` / `reason=terminal_from_status`），读侧 fail closed，写路径另有终态守卫（`already_terminal`，409）。
- `closed -> *`。关闭是终态；需要重新处理时新建工作项，并引用原工作项。
- 跳过 `resolved`，从 `in_progress` 直接到 `reviewed` / `accepted` / `done`。
- Review 既未通过也未被跳过，就从 `resolved` 到 `accepted`（`review_not_passed`）。
- 门禁判定人越权：不是当前 `reviewer_uid` / `qa_uid` 却判门禁；完成确认人代替 Reviewer / QA 判门禁。
- 跳过 `refused` 直接从 `in_progress` 到 `closed`。
- 由经办人自己把 `resolved` / `reviewed` / `accepted` 推到 `done`，或自己把 `refused` 推到 `closed`。

事后判定（late verdict）**不是迁移**：`POST /v1/issues/{issueId}/gates/{gateKey}/late-verdicts` 只对已冻结的 `done` 交付快照追加一条 `verdict_origin='late'` 的 `pass` 结论，不改 `status` / `reopen_count` / 快照 / 时间戳 —— 不产生迁移边，也不给 `done` 开出口（§8.18）。

### 3.2.1 返工与门禁失效（0.4.0 设计基线）

- **结论绑定当前交付快照**：Issue 级门禁结论记录 `snapshot_ref`（当前 Issue revision + 集成产物引用：PR 合并提交 / 交付摘要 / staging 标识）。门禁只对写入时声明的快照有效。
- **返工使旧 pass 全部失效**：Review 判 `rework`、QA 判 `rework`、或完成确认打回 ⇒ Issue 进入 `reopen`，`reopen_count + 1`；所有绑定旧快照的 Issue 级门禁 `pass` 结论对当前快照失效（含已通过的 Review）。历史结论保留只读，不再参与门禁判定。
- **重新按顺序过门**：`reopen -> in_progress` 后重新提交 `resolved`（新快照），修复内容必须重新通过 Review（若生效）→ QA（若生效）；不得复用失效 pass 直接推进到下游状态。
- **只追加、不删改**：`issue_gate_results` 只追加；读模型按「当前快照 + 最新有效结论」计算门禁状态。后续同一快照上判定人改判（如 `pass` 改 `rework`）也是追加一行，旧行保留可读。
- **与联调 Gate 的边界**：Flow 的联调 Gate 判 `rework` 时 Issue 仍在 `in_progress`，只 `reopen` 目标 Task，不产生 Issue 级门禁结论，也不进入 `reopen` 状态。

### 3.3 一个 bug 的完整走查

以下按协作模式走查；个人模式没有独立完成确认人，由人类 Issue owner 在完成确认（门禁生效时为 `accepted -> done`，否则 `resolved -> done`）和 `refused -> closed` 处确认。

- 刚报：`open` 待开始，没有经办人；当前负责人是派发权归属人，没有指定时是分配能力角色。
- 分配：`assigned` 已分配，经办人是开发；当前负责人变成经办人。
- 开始：`in_progress` 进行中；当前负责人仍是经办人。
- 解决：开发完成、联调/回归 Gate 通过，`resolved` 已解决；协作模式必须指定完成确认人，当前负责人按有效门禁策略落到 Reviewer / QA / 完成确认人中的第一位。
- Review 通过：`resolved -> reviewed` 已评审；当前负责人变成 QA（QA 未生效时是完成确认人）。
- QA 通过：`reviewed -> accepted` 已验收；当前负责人变成完成确认人。
- 完成确认通过：`done` 已完成；当前负责人为空。**不写 `archived_at`**（`done ≠ archived`）；人类会话收到一条完成提示，下一步由人类显式 `story_archive`。
- Review / QA 判 `rework` 或完成确认打回：`reopen` 重新打开；当前负责人回到经办人；旧快照上的门禁 `pass` 结论失效。
- 门禁全部关闭（默认）时：`resolved` 直接完成确认通过 `done` / 打回 `reopen`，与既有行为一致。
- 开发认为不是问题：`refused` 已拒绝；当前负责人变成完成确认人。
- 完成确认人确认不需要处理：`closed` 已关闭；当前负责人为空。`closed` 状态当前不可达（见 §3.4），同样不自动写 `archived_at`。
- 完成确认人不同意拒绝：`reopen` 重新打开；当前负责人回到经办人。

### 3.4 完成确认与归档守卫（已落地）

实现：`src/shepherd/flow/lifecycle_actions.py`（**唯一**生命周期写入口）+ 命令层
`commands.verify` / `commands.archive`。

- **`resolved -> done`**：只有 `confirm_done` 能写。协作模式（`completion_policy=independent`）
  只认 `issues.verifier_uid`，并要求完成确认人与经办人是**不同责任主体**
  （`authz.acceptance_independence` 的 owner 级判定，同一人开两个分身也不行）；
  个人模式（`human_confirm`，含未快照的历史行）只认**人类** Issue owner，
  owner 不是人类 ⇒ `human_owner_required`，智能体 ⇒ `human_confirmation_required`。
  写 `verifier_uid` / `verified_at_ms` / `verification_evidence`，同人同证据重复确认幂等。
- **`resolved|reviewed|accepted -> reopen`**（打回；0.5.4 · #406 起落点是独立 `reopen` 状态）：必须给原因（`reason_required`），
  `reopen_count + 1`，`resolved_at_ms` 与既有事件一行不改（历史结论）。
- **归档 = 收纳，不代表完成**：`archive_issue` **不写** `done`，只写
  `archived_from_status` / `archive_reason` / `archived_by`。`done` 可显式归档（终态，
  免人类二次授权；但**不会自动发生**）；
  其它状态（含 `resolved`）提前归档**必须人类授权**（`human_authorization_required`），
  原因可选但给了永久留痕。归档前会跑一次与完成相同的就绪判定
  （Task + 联调 Gate）并把结果如实记进事件 —— 它是**说明**，不是完成凭据。
  `closed` 当前**不可达**（无 refuse/close 写入口），0.1.4 起不再进
  `TERMINAL_STATUSES` / `AUTO_ARCHIVE_STATUSES`；`STATUS_CLOSED` 仅作 deprecated 常量保留一版。
- **历史归档行**：`archived_from_status` 为空 ⇒ 读面 `legacy_archived=true`，
  状态原值保留，**不**静默算成 `done`。
- **Issue 级门禁写入（0.4.0 已落地，迁移 054）**：`resolved -> reviewed`、
  `reviewed -> accepted`、`resolved -> accepted` 只能由 Issue 级门禁（当前
  `reviewer_uid` / `qa_uid`）写入，它们都不写 `done`。`confirm_done` 只接受
  `accepted`，或在有效策略下门禁全部未生效时的 `resolved` / `reviewed`。
  门禁被跳过不写状态迁移，只写 `skipped` 记录（见 §3.5）。

相关错误码：`verifier_required` / `not_verifier` / `self_acceptance` /
`human_confirmation_required` / `human_owner_required` / `reason_required` /
`already_terminal` / `invalid_transition` / `human_authorization_required` / `owner_unknown`。

### 3.5 Issue 级门禁开关与动态调整（0.4.0 · 已落地，迁移 055）

两级策略：

- 项目级 `review_required` / `qa_required`：布尔，默认 `false`（关闭）；由项目管理员（`maintainer` / `owner`）维护。
- Issue 级 `review_policy` / `qa_policy`：`inherit`（默认）/ `require` / `skip`；由项目管理员修改，普通经办人不能跳过门禁（403 `forbidden_role`）；`skip` 必须带 `reason`。
- 有效值 `effective(gate)`：Issue 覆盖非 `inherit` 时取覆盖值（`require` ⇒ 生效；`skip` ⇒ 不生效），否则取项目开关（`true` ⇒ 生效；`false` ⇒ 不生效）。

动态调整规则：

1. **已通过 / 已跳过的门禁是历史事实**：不因后续关闭或改动撤销，也不回溯改写结论行。
2. **只影响尚未判定的门禁**：改策略只对还没有写 `pass` / `skipped` 结论的门禁生效。
3. **跳过不进状态**：门禁被跳过时写一条 `decision=skipped`（记录 actor、reason、当时有效策略来源 `project` / `issue`），状态**不**进入对应 pass 状态（`reviewed` / `accepted`），停留在最后一个已通过的 Gate。例如 Review 跳过、QA 生效时，Issue 留在 `resolved` 等 QA，QA `pass` 后直接进 `accepted`；两道都跳过时留在 `resolved`，由 Verifier 确认到 `done`。
4. **不追溯开启**：已越过的门禁后续再开启不追溯；只对新 Issue 或显式 `reopen` 之后的流程生效。
5. **事件留痕**：策略变更写 domain event（actor、old/new、reason、effective policy）：项目级 `project.gate_policy_changed`，Issue 级 `issue.gate_policy_changed`，跳过写 `issue.gate_skipped`。
6. **显式事后判定不是追溯开启（0.8.3 · #434）**：已 `done` 的快照上，持判定权的人可以显式调 late-verdicts 端点补一条 `pass`（`verdict_origin='late'`，`reason` + `evidence` 必填非空）。这是**现在**发生的一次判定，不是「当时已过门」：它会令该门禁的 `configured_required` 生效，并把当前快照的投影从 `decision=skipped` / `required=false` / `skipped=true` 变成 `decision=pass` / `required=true` / `skipped=false`（读面 `late=true` + `late_previous_decision=skipped`）；`skipped` 行**不改写、不删除**，仍是可读历史。它也不解除版本发布守卫。开关打开本身依旧不追溯 —— 只有显式调用才产生新结论（§8.18）。

**门禁判定人模式（0.8.3 · #510）**：本节的 on/off 层（项目开关 + Issue 覆盖）**不变**；判定人不变式（槽位必填 / 独立性）改为随策略配置 —— 落在 `workflow_policies` 的 `gate_deciders`（`review` / `qa` 各一个 `mode`：`independent` 默认 = 今天行为 / `self_ok` = 经办人可当判定人），细则见 §8.17。`self_ok` 只在门禁**生效**时决定怎么判、谁来判，不改变「生效 / 跳过」的判定。

### 3.6 自定义字段 `required_at` 的迁移 effect 接点（0.7.1 · #260 设计基线）

自定义字段的必填时点绑定**迁移 effect**，不绑定内置状态名 —— 因此自定义工作流把状态改名或加中间状态后语义仍成立。字段模型见 [自定义字段（v3）](custom-fields.md) §五。

- **权限口径**：全局字段定义管理复用 `workflow:manage`（全局配置口径，与全局状态 / 角色一致）；项目字段选择 = `workflow:manage` + 项目角色（最低 maintainer / owner，与 §8.13 角色选择同口径）。定义是全局目录，**没有项目内定义 CRUD**（见 [自定义字段（v3）](custom-fields.md) §六）。
- **生效范围**：`required_at` 只对 issue / task 字段、且只对**本项目已选择**的字段生效；`applies_to='identity'` 的字段（#442）强制 `none`，不参与项目选择与 effect 守卫。
- 取值与检查点：`none`（不检查）/ `create`（`create_issue` / `append_task` 事务内）/ `start`（`normal_transition` 中 effect=`start` 的迁移前）/ `resolve`（effect=`resolve` 的迁移前）/ `confirm`（effect=`confirm` 的迁移前，即进入 `done` 之前）。
- 失败：`400 field_required` + `details.missing_fields`，**同事务回滚**；只在创建 / 迁移入口检查，读路径不懒校验。
- **历史不追溯**：新增必填字段不使存量工作项立即非法；legacy `project_field_defs.required=1` 只映射 `required_at='create'`，不追溯历史语义。
- **状态纠错不被阻断**：管理员状态纠错 `POST /v1/issues/{issueId}/status-corrections`（§8.14）**不**被 `required_at` 阻断；审计日志保留纠错原因，可附一条非阻断的 `missing_fields` 记录（只记不拦）。
- 归档与 `reopen` 不做 `required_at` 检查；`reopen` 之后的**新**迁移仍按正常 effect 守卫。
- **只认四种 effect**：`start` / `resolve` / `confirm`（加 `create`）。自定义策略里其它 effect（`normal` / `review_pass` / `qa_pass` / `reopen`）不上报 `required_at` —— 字段要求不能挂在门禁类 effect 上。
- 自动化 `transition`（只允许 `start` / `normal` / `resolve`）走同一 `normal_transition`，因此同样受 `required_at` 守卫：动作无法满足 ⇒ run 记 `failed`，按现有失败回滚。

---

## 四、当前负责人

当前负责人是只读投影，不落独立表。返回形状固定为三种：

- `{"kind": "user", "uid": "...", "role": "assignee"}`：有明确的人。
- `{"kind": "role", "role": "maintainer"}`：没有人被指定，责任落在一个能力角色上。
- `{"kind": "none"}`：终态，无人负责。

派生规则（默认生命周期版本；实际以 `lifecycle_states.responsibility_role` 为准）：

- `open` 且 `owner` 非空：`user`，role 为 `owner`。
- `open` 且 `owner` 为空：`role`，角色为有分配能力的项目角色。
- `assigned`、`in_progress`、`reopen`：`user`，role 为 `assignee`。
- `resolved`：按有效门禁策略落到下一道尚未判定且生效的门禁——Review 生效：`user`，role 为 `reviewer`（`reviewer_uid`）；Review 未生效而 QA 生效：`user`，role 为 `qa`（`qa_uid`）；两道都未生效：`user`，role 为 `verifier`。
- `reviewed`：QA 生效：`user`，role 为 `qa`（`qa_uid`）；QA 未生效：`user`，role 为 `verifier`。
- `accepted`、`refused`：`user`，role 为 `verifier`；这里的 verifier 是完成确认人，不是联调验收人。个人模式下 `verifier` 投影为 `human_owner`，确认人固定为 Issue owner。
- `done`、`closed`：`none`。
- 历史 `archived`：`none`，标记 `legacy_archived`。

门禁槽位为空时不回落成具体人：返回 `{"kind": "role", "role": "reviewer"}` 或 `{"kind": "role", "role": "qa"}`（与未指定 owner 的 `open` 同构；正常路径下 `in_progress -> resolved` 已阻止空槽位）。

`kind=role` 不返回具体候选人列表，避免泄露项目成员名单。

---

## 五、读取面

内核不提供个人队列分类，也不提供 `/v1/me/work-items`。使用方按基础状态和角色自行组合视图。

提供：

- `GET /v1/lifecycles?type=bug&project_id=...`：可用生命周期家族列表。
- `GET /v1/lifecycles/{lifecycleId}/versions/{version}`：状态、迁移、角色、完成策略。
- `GET /v1/issues/{issueId}`：返回 `status`、`status_name`、`lifecycle_version`、`flow_bindings`、`primary_flow`、`archived_at`、`roles`、`current_responsible`、`available_actions`；0.4.0 起追加投影 `first_owner_uid`、`first_owner_at_ms`、`reviewer_uid`、`qa_uid`、`review_policy`、`qa_policy`、`gate_policy`（含每道门禁的有效策略与来源；0.8.3 · #434 起另带 `configured_required` = 配置层是否生效）、`issue_gates`（每道门禁当前快照上的最新有效结论 + 历史摘要；0.8.3 · #434 起另带 `late` / `late_previous_decision` / `missing_verdict` 三个派生字段，见 §8.18）；另追加 `business_line_key` / `business_line_digest`（Issue 侧业务线分类单值 + 绑定时刻定义摘要，见 [业务线](business-line.md) §4.4）。
- `GET /v1/issues/{issueId}/gates/{gateKey}/decisions`：Issue 级门禁结论历史（只追加、倒序）；`gateKey ∈ review | qa`。每项带 `verdict_origin`（`gate` | `late`）与派生 `late` / `late_previous_decision`（0.8.3 · #434）。
- `GET /v1/projects/{projectId}/issues`：支持 `status`、`assignee_uid`、`verifier_uid`、`reviewer_uid`、`qa_uid`、`include_archived` 过滤。
- `GET /v1/issues/{issueId}/events`：状态和角色变更历史。

不提供：

- 待办、待完成确认、已委派等语义队列。
- 队列计数、个人工作台聚合。
- 跨项目的个人视图。

这些由使用方组合；内核只保证状态、角色和过滤条件稳定。

---

## 六、写接口

写接口显式表达迁移，不用通用 `PATCH status`。动态生命周期统一走迁移动作：

- `POST /v1/issues/{issueId}/flow-bindings`：绑定主 Flow 或 Sub Flow；body 必须带 `binding_role`（`primary` / `sub`）、`scope_kind`、`scope_id`、`flow_version_id`、`flow_digest`、`reason`。主 Flow 只能有一个；Sub Flow 只能绑 Phase / Task。
- `POST /v1/issues/{issueId}/flow-bindings/{bindingId}/supersede`：把旧绑定标 `superseded`，用于显式换主 Flow 或替换 Sub Flow；不得原地改版本。
- `POST /v1/issues/{issueId}/flow-bindings/{bindingId}/gates/{gateKey}/decisions`：联调验收 Gate 的 `pass` / `rework`；body 带 `reason`、`evidence`、`rework_targets`、`idempotency_key`。这是 Flow 写接口，不是状态迁移。
- `POST /v1/issues/{issueId}/transitions/{actionKey}`：按当前生命周期版本校验，body 带 `reason`、`evidence`、`verifier_uid`、`idempotency_key`。
- `POST /v1/issues/{issueId}/assignments`：分配或改派。
- `POST /v1/issues/{issueId}/start`：经办人开始。
- `POST /v1/issues/{issueId}/resolve`：提交完成确认，body 可带交付/自测证据、联调 Gate 结论和 `verifier_uid`；守卫要求所有必需 Task 已解决、必需 Gate 已通过。
- `POST /v1/issues/{issueId}/verify`：完成确认，body 为 `decision`（`pass` 或 `reopen`）、`evidence`、`reason`。这是兼容名，语义是完成确认，不是联调验收；个人模式下由人类 owner 执行。
- `POST /v1/issues/{issueId}/refuse`：经办人拒绝处理。
- `POST /v1/issues/{issueId}/close`：确认拒绝或人工关闭。
- `POST /v1/issues/{issueId}/reopen`：完成确认打回或重新打开。
- `POST /v1/issues/{issueId}/review`（0.4.0 · 已落地）：Review 门禁判定，body 为 `decision`（`pass` / `rework`）、`evidence`、`reason`（`rework` 必填）、`idempotency_key`；当前 `reviewer_uid`（0.5.4 起项目 `maintainer` / `owner` 不受责任身份限制，见 §七「责任身份」），要求状态 `resolved`。`pass` ⇒ `reviewed`；`rework` ⇒ `reopen`。
- `POST /v1/issues/{issueId}/qa`（0.4.0 · 已落地）：QA 门禁判定，body 同上；当前 `qa_uid`（0.5.4 起项目 `maintainer` / `owner` 不受责任身份限制），要求状态 `reviewed`，或 `resolved` 且 Review 未生效。`pass` ⇒ `accepted`；`rework` ⇒ `reopen`。
- `PATCH /v1/issues/{issueId}/gate-policy`（0.4.0 · 已落地）：修改 Issue 级 `review_policy` / `qa_policy`（`inherit` / `require` / `skip`），body 带 `reason`；仅项目管理员（`maintainer` / `owner`）；写 `issue.gate_policy_changed`。
- `POST /v1/issues/{issueId}/assignments` 扩展：body 可带 `reviewer_uid` / `qa_uid`（仅项目管理员），与 `verifier_uid` 同口径落槽位并写 `issue_role_events`。
- 项目级 `PATCH /v1/projects/{projectId}` 扩展：可设 `review_required` / `qa_required`（布尔，默认 `false`），仅 `maintainer` / `owner`；写 `project.gate_policy_changed`。
- `POST /v1/issues/{issueId}/gates/{gateKey}/late-verdicts`（0.8.3 · #434 M1 · 已落地）：**事后门禁判定（late verdict）** —— 对已冻结的 `done` 交付快照**现在**做一次真实判定，追加一条 `decision=pass`、`verdict_origin='late'` 的结论行（`created_at_ms=now`；`evidence.late_verdict` 服务端注入审计标记）。只接受 `decision=pass`；`status` 必须 `done` 且未归档；该门禁**配置层**生效（`require`，或 `inherit` + 项目开关开；忽略 skipped 历史覆盖）；`qa` 在 review 当前配置层生效时要求当前快照 review 已 `pass`。`reason` 与 `evidence` **均必填非空**。权限与 `/review` `/qa` 对称（`issue:gate_decide` / `issue:review_own` / `issue:qa_own`、槽位存在性、owner 级独立性、自动化拒）。不改 `status` / `reopen_count` / 快照 / 时间戳，只 `revision + 1`；写 `issue.gate_verdict_backfilled` + 同源结构化日志，**不写** `issue.reviewed` / `issue.accepted` / `issue.done`。详见 §8.18。
- `POST /v1/issues/{issueId}/status-corrections`（0.7.0 · #434 M5 · 已落地）：**管理员状态纠错** —— 任意来源状态（含 `done`、含 `archived`）→ 项目当前有效状态目录里的任意状态。body 必填 `target_status` + `reason`，可选 `evidence`；仅 `maintainer` / `owner`（`issue:correct_status`，与 `issue:gate_decide` 同档），`developer` / `reporter` ⇒ 403，自动化主体 ⇒ 403 `automation_principal_denied`。**不是 `reopen`**：不走迁移矩阵、不复用任何正常迁移入口；`archived` 永不是目标（`invalid_status`）；目标 == 当前 ⇒ 200 `changed=false`。状态真变化 ⇒ `reopen_count + 1`（快照 `cycle:N -> N+1`）、`revision + 1`、只追加 `issue.status_corrected` 事件 + 一条同名结构化应用日志；不写 `issue_gate_results`、不伪造 pass / rework、不动 `resolved_at_ms` / `verified_at_ms`。详见 §8.14。
- `PATCH /v1/tasks/{taskId}` / `PATCH /v1/phases/{phaseId}`（0.5.3 · 已落地）：只改 `title`（body 白名单只认它）；`Idempotency-Key` 与 `If-Match` 必填；同值 ⇒ 200 `changed=false`（不涨版本、不写事件）、有变化 ⇒ `revision+1` + `task.updated` / `phase.updated`。Task 权限 = `task:update_status`（maintainer）或 `task:update_own`（own 条件层）；Phase 权限 = `issue:update`（developer 并集创建者本人）。详见 §8.10。
- `POST /v1/workflow/policies/{policyKey}/clone` 与 `POST /v1/workflow/policies/{policyKey}/rebind-issues`（0.8.2 · #511，已落地）：前者以既有策略（含内置 `default`）为底稿克隆一份新策略；后者把**存量 Issue** 的 `workflow_policy_key` 改绑到目标策略（选择器二选一、`dry_run`、跳过并报告）。绑定变更**仍不自动追溯**已有 Issue —— 重绑是显式动作。详见 §8.15 与 [workflow-policy-clone-rebind.md](workflow-policy-clone-rebind.md)。

旧的具体动作端点可以保留为 `transitions` 的别名；新客户端只依赖 `available_actions`。

实现现状（以上帝视角核对过的差异，以此为准）：

- `POST /v1/issues/{issueId}/flow-bindings` 的 body 只硬性要求 `flow`；`binding_role`
  默认 `primary`，主 Flow 的 `scope_kind` 省略即 `issue`。版本由服务端在**写入那一刻**
  从模板解析并落成绑定行；`flow_version` / `flow_digest` 是可选钉子，给了必须与当前
  一致（不一致 = 409），不再接受客户端自报版本。
- 换绑可以不先调 `supersede`：给 `POST .../flow-bindings` 带 `supersede_binding_id`，
  同一事务里旧行停用、新行落库。
- `transitions` 的 `actionKey` 目前有 `start` / `resolve` / `confirm` / `reopen` 四个，分派到
  `start` / `complete` / `verify` 三个既有命令，没有另写一套判定。0.5.4 起 `open` 上
  多一个 `resolve`（直接收口，守卫照旧），见 §七「责任身份」。
- **`assigned`（0.8.2 · #540）**：不是写接口手动迁移出来的状态（默认策略无 `open -> assigned`
  人工边）；由任务聚合投影写手写入（§8.16），只有 `start_assigned` / `resolve_assigned` 两条
  人迁移边。`POST /v1/issues/{issueId}/status-corrections` 可纠错到 `assigned`（有效目录含它）。
- `GET` 读面的 `available_actions` 是状态级清单（`action` / `to_status` /
  `requires_reason` / `requires_evidence`），不含授权结论。
- **0.4.0 设计基线落地现状（全量已落地）**：`reviewed` / `accepted` 状态与
  Issue 级顺序门禁（`POST /v1/issues/{issueId}/review`、`/qa`、
  `GET /v1/issues/{issueId}/gates/{gateKey}/decisions`）、`reviewer_uid` /
  `qa_uid` / `verifier_uid` 槽位（创建 / `PATCH /v1/issues/{issueId}`，`maintainer`
  档）、`issue_gate_results` 只追加表与 `current_responsible` 投影（迁移 054）；
  First Owner 写入（§2.1，迁移 051）；项目级 / Issue 级门禁开关
  `review_required` / `qa_required` 与 `PATCH /v1/issues/{issueId}/gate-policy`
  （含按策略 `skip` 与跳过留痕，迁移 055）；`own/assignee` 条件层（§七）；
  Task key 与任务必填（§8.8，迁移 052）；Task 生命周期（§8.9，迁移 053）；
  Issue 业务线分类（迁移 056）。PR 只作为门禁结论 `evidence` 里的引用被校验，
  内核不调用 PR 托管 API。

---

## 七、权限与错误码

分配能力：

- 项目 `owner`、`maintainer`。
- 或 Issue 的 `owner`（派发权归属人）。
- 或被显式授权的分配智能体。

执行能力：

- Issue 的 `assignee` 可以开始、提交解决、拒绝处理。
- Task 的 `assignee` 可以执行和交付自己的任务，但不能做 Issue 级完成确认。

联调验收与完成确认能力：

- 联调验收：由当前 Flow Gate 的 Integrator（或 `gate_policy` 指定的审批人）执行；可以 `pass` / `rework`，不能写 Issue `done`。Integrator 可以是人，也可以是智能体；个人模式下默认由人类 owner 担任。
- 完成确认：协作模式：Issue 的 `verifier` 才能确认；必须通过独立性检查：`verifier.uid != assignee.uid`，且 `verifier.owner_uid != assignee.owner_uid`。
- 个人模式：没有独立完成确认人；由 Issue owner（人类）确认 `accepted -> done`（门禁均未生效时 `resolved -> done`）或 `refused -> closed`。Issue owner 是智能体时直接拒绝 `human_owner_required`，不回落到项目 owner 或其他成员。
- 智能体不能代替人类做个人模式完成确认；智能体只能推进到 `resolved`、执行联调 Gate 或提交拒绝。
- 项目 `maintainer` 有完成确认能力，但不能绕过独立性；自己是经办人时仍然拒绝。

Issue 级门禁判定能力（0.4.0 · 已落地）：

- Review 判定：当前 `reviewer_uid` 可以 `pass` / `rework`（否则 `not_reviewer`）；0.5.4 起项目 `maintainer` / `owner` 不受责任身份限制（见下「责任身份」）。
- QA 判定：当前 `qa_uid` 可以 `pass` / `rework`（否则 `not_qa`）；0.5.4 起项目 `maintainer` / `owner` 不受责任身份限制。
- 两者都必须在有效策略下与经办人**不同责任主体**（与 `acceptance_independence` 同判据，owner 级），否则 `self_review` / `self_qa`。
  （0.8.3 · #510：这条不变式改为**策略级**可配 —— `workflow_policies.gate_deciders` 的 `mode`，默认 `independent` 即上面两条；`self_ok` = 槽位为空兜底到经办人并免除同一责任主体拒绝，见 §8.17。身份不可证明 `owner_unknown`、项目角色门槛与上述权限边界不变。）
- 设置 `reviewer_uid` / `qa_uid`、修改项目级或 Issue 级门禁策略、跳过门禁：仅项目管理员（`maintainer` / `owner`）；普通经办人 403 `forbidden_role`；`skip` 必须带 `reason`。
- 完成确认仍只由 Verifier / 人类 Issue owner 执行；Reviewer / QA 不能代确认，门禁 `pass` 不等于 `done`。
- First Owner 不授予任何权限；能否 start / resolve 仍由角色门槛与 `own/assignee` 条件层判定。

`own/assignee` 条件层（0.4.0 · 已实现；`authz.OWN_CONDITION_ACTIONS` / `own_condition` / `may_own`）：

- `authz` 在原有角色门槛之上增加一层很薄的 `own` 条件检查，动作仍是「角色门槛 + 条件」双判；新增 `issue:start_own`、`issue:resolve_own`、`issue:assign_own`（最低角色 `developer`，授权作用域 `task:work`；不进入 `ROLE_ORDER`）。
- 条件口径：`issue:start_own` / `issue:resolve_own` = 当前 Assignee，或持有该 Issue 下任一活跃 Task claim（`task_claims.state='active'` 且租约未过期）；`issue:assign_own` = 当前 Assignee（转交）。
- `maintainer` 及以上原有权限不变；无关的 `developer` 仍 403 `forbidden_role`。
- `POST .../transitions/start`、`resolve` 与 `POST .../assign` 的命令层先走原动作（`task:update_status` / `issue:assign`），只有**有效角色 `>= developer`**（`ROLE_ORDER` 层级，0.8.1 · #506 起由「恰好是 `developer`」的相等判断改为层级比较）时才回落到对应 own 动作 + 条件 —— 缺 opt-in 高档授权（如 `task:manage`）的 `maintainer` / `owner` 因此仍能凭「当前经办人 / 活跃 claim」做自己名下的事，不会因为升角色丢权限；`reporter` 及以下仍进不了 own 通道。回落失败的拒绝码同样是 `forbidden_role`，且在审计 `checks` 里带 `condition=own_or_assignee`。
- 撤销指派（`assignee_uid=""`）仍归 `maintainer`：`issue:assign_own` 只允许转交给项目成员。
- 不绕过任何守卫：start 仍判生命周期迁移，resolve 仍要求 Task 全部 `resolved` + 必需联调 Gate `pass`，archive / done 等动作不接受 own 通道。
- 审计：`issue.started` / `issue.resolved` / `issue.assigned` 事件的 payload 带 `authz_action`，标明这一次是哪条动作授权的（`task:update_status` / `issue:assign` 角色通道，或 `issue:start_own` / `issue:resolve_own` / `issue:assign_own` own 条件通道）。

Issue 状态迁移的**责任身份**判定（0.5.4 · #406，已实现；全局规则，无项目级开关）：

- `open -> in_progress`（start）/ `in_progress -> resolved` / `open -> resolved`（resolve）：`developer` 且是当前 `issues.assignee` 或持该 Issue 下任一活跃 Task claim（沿用 `issue:start_own` / `issue:resolve_own`）；`maintainer` / `owner` 不受责任身份限制。`open` 直接 `resolve` 仍走全部完成守卫（Task 全 `resolved` + 必需联调 Gate `pass`）。
- `resolved -> reviewed`（review）：`developer` 且是当前 `issues.reviewer_uid`（条件动作 `issue:review_own`）；`maintainer` / `owner` 走 `issue:gate_decide`。门禁策略与 `self_review` 不变。
- `reviewed -> accepted`（qa）：`developer` 且是当前 `issues.qa_uid`（条件动作 `issue:qa_own`）；`maintainer` 及以上同 review。`self_qa` 不变。
- `resolved | reviewed | accepted -> done`（confirm）：**先**走原 Verifier / 人类 Issue owner 路径（`issue:confirm_verifier`，逐字不变）；只有原路径因「你不是这条确认链上的人」（`verifier_required` / `not_verifier` / `human_owner_required` / `human_confirmation_required`）拒绝时，才由责任身份分支兜底 —— 项目 `maintainer` / `owner`（`issue:confirm_maintainer`）或 `developer` 且是 `issues.owner`（`issue:confirm_owner`）。兜底分支覆盖门禁顺序（可跳过 `reviewed` / `accepted` 直接 done），不强制 actor 等于 `verifier_uid`（该列按既有值保留，不伪造）；`self_acceptance` / `owner_unknown` 不放宽；`open` / `in_progress` / `reopen` 不能直接 done（`invalid_transition`）。
- 独立性与槽位：门禁判定人槽位仍必须存在（`reviewer_uid_required` / `qa_uid_required`），`maintainer` 旁路判定时 `decided_by` 记实际下判人，不冒用槽位持有人。
- **独立 `reopen` 状态（0.5.4 新增）**：`issues.status='reopen'` 是一个独立持久化状态（与 §3.2.1 既定目标模型一致）。Review / QA `rework`、完成确认打回、`append_task` 自动重开的落点统一是 `reopen`（不再直接落 `in_progress`）；`reopen_count + 1`、旧门禁 `pass` 失效、`resolved_at_ms` 保留等既有语义不变。`reopen` 不能直接 `done`。
  - `reopen -> in_progress`（start）与 `reopen -> resolved`（resolve）：`developer` 且是当前 `issues.assignee` 或持该 Issue 下任一活跃 Task claim（沿用 `issue:start_own` / `issue:resolve_own`）；`maintainer` / `owner` 不受限；`resolve` 仍走完成守卫（Task 全 `resolved` + 必需联调 Gate `pass`）。
  - **打回（reopen）**（同样先原路径、后被「你不是这条确认链上的人」拒绝时兜底）：
    - `resolved -> reopen`：`developer` 且是当前 `issues.reviewer_uid`（`issue:reopen_reviewer`）；`maintainer` / `owner` 不受限（`issue:reopen_maintainer`）；`reason` 仍必填。
    - `reviewed -> reopen`：`developer` 且是当前 `issues.qa_uid`（`issue:reopen_qa`）；`maintainer` / `owner` 不受限；`reason` 仍必填。
    - `accepted -> reopen`：保持现有 Verifier / 人类 Issue owner 路径不变（**不**开放责任身份分支）。
  - 审计：`issue.reopened` 事件的 payload 与回执带 `authz_action`（`issue:confirm_verifier` / `issue:reopen_reviewer` / `issue:reopen_qa` / `issue:reopen_maintainer`）与 `reopened_by`。
- 比较的是**生效身份**（`acting_as` 生效后的 subject uid）；`acting_as` 的授权 / owner 天花板校验仍先走。`refused` / `archive` 不在本次范围。
- 词表：`open` 的 `available_actions` 增加 `resolve`（`lifecycle_vocabulary`）；新增 `reopen` 状态（`start` / `resolve`，无 `confirm`）；`resolved` / `reviewed` / `accepted` 上 `reopen` 动作的目标状态改为 `reopen`；仍不按授权过滤（读面不预判）。
- 审计：门禁判定 200 回执与事件 payload 带 `authz_action`（`issue:gate_decide` / `issue:review_own` / `issue:qa_own`）；完成确认事件带 `authz_action`（`issue:confirm_verifier` / `issue:confirm_owner` / `issue:confirm_maintainer`）与 `confirmed_by`。
- 授权穷尽性：`issue:review_own` / `issue:qa_own` 进 `ACTION_MIN_ROLE`（developer）、`OWN_CONDITION_ACTIONS`、`SLOT_RESPONSIBILITY_ACTIONS`（`issues.reviewer_uid` / `issues.qa_uid`）与 `grant_policy`（`task:work` / `task:work:owner`）。

错误码：

- `invalid_transition`：当前状态不允许该迁移。
- `integration_gate_required`：进入 `resolved` 时缺少必需的联调 Gate 结论。
- `integration_gate_failed`：联调 Gate 未通过，不能进入 `resolved`。
- `not_integrator`：不是当前 Gate 的 Integrator / 审批人。
- `rework_target_required`：联调 Gate 判 `rework` 但没有指定返工目标。
- `verifier_required`：协作模式进入 `resolved` 或 `refused` 时没有完成确认人。
- `self_acceptance`：完成确认人与经办人同一责任主体。
- `human_confirmation_required`：个人模式完成时没有人类确认。
- `not_human`：个人模式确认人不是人类主体。
- `human_owner_required`：个人模式完成时 Issue owner 不是人类，无法确认。
- `not_assignee`：只有经办人能开始、提交解决或拒绝处理。
- `not_verifier`：只有完成确认人能确认拒绝或打回。
- `reason_required`：关闭、拒绝、打回时缺少原因。
- `human_authorization_required`：非终态工作项（含 `resolved`）被提前归档，但没有人类授权 —— 归档是收纳，不等于完成，智能体不能自己收口。
- `owner_unknown`：完成确认时无法解析某一方的责任主体（`owner_uid`），独立性无法证明 ⇒ 按失败**拒绝**，不退化到 `uid` 级比较。
- `already_terminal`：对 `done` 做常规状态迁移（`closed` 当前不可达，已从终态集合移除）。
- `lifecycle_version_retired`：工作项绑定的生命周期版本已停用。
- `primary_flow_required`：Issue 没有 active 主 Flow，显式生命周期迁移不能进入 `assigned` / `in_progress`（0.8.2 · #540 起的任务聚合投影不走这条守卫）。
- `primary_flow_conflict`：Issue 已有 active 主 Flow，又试图再绑一个主 Flow。
- `primary_flow_scope_invalid`：主 Flow 的作用域不是 `issue`，或 Flow 不具备 `bootstrap_capability=issue|any`。
- `sub_flow_scope_invalid`：Sub Flow 绑定到了 `issue` 作用域，或 Flow 不具备 Phase / Task 能力。
- `sub_flow_conflict`：同一个 Phase / Task 作用域已有 active Sub Flow。
- `flow_binding_superseded`：操作的绑定已被新版本取代。
- `task_acceptance_not_supported`：试图对 Task 做独立验收。
- `reviewer_uid_required`：有效 Review 策略需要判定人，但 `reviewer_uid` 为空（`in_progress -> resolved` 时检查）。0.8.3 · #510 起判据为「有效判定人为空」：`self_ok` 且经办人非空 ⇒ 兜底不再报（§8.17）。
- `qa_uid_required`：有效 QA 策略需要判定人，但 `qa_uid` 为空（`in_progress -> resolved` 时检查）；同上。
- `not_reviewer`：操作人不是当前 `reviewer_uid`。
- `not_qa`：操作人不是当前 `qa_uid`。
- `review_not_passed`：QA 判定时 Review 既未 `pass` 也未按策略 `skip`。
- `self_review`：`reviewer_uid` 与经办人同一责任主体（`independent` 下；`self_ok` 下不再出现，结论记 `self_decided=1`）。
- `self_qa`：`qa_uid` 与经办人同一责任主体（同上）。
- `invalid_status`（0.7.0 · #434 M5）：状态纠错的 `target_status` 不在项目当前有效状态目录里（内置 8 个状态，不含 `archived` + 未软删自定义状态；0.8.2 · #540 起含 `assigned`），或试图纠错到 `archived`（`archived` 不是状态目录项、永远不是 target）。`allowed` 列出当前有效目录。
- `field_required`（0.7.1 · #260 设计基线）：`required_at` 检查点上必填自定义字段缺失；`details.missing_fields` 列出缺失 key，同事务回滚（§3.6）。

---

## 八、数据模型

### 8.1 `issues` 增量列

- `lifecycle_version_id TEXT NOT NULL DEFAULT ''`：创建时绑定的生命周期版本；状态、角色和完成策略都在这一版里。
- `completion_policy TEXT NOT NULL DEFAULT ''`：创建时解析出的有效完成策略，`independent` 或 `human_confirm`；不存 `project_default`。
- Flow 绑定不放在 `issues` 行上；它通过 `flow_bindings` 按 issue/phase/task 作用域绑定，独立固定版本。
- `archived_at`：归档生命周期（复用现有列）；新增 `archive_reason TEXT NOT NULL DEFAULT ''`、`archived_by TEXT NOT NULL DEFAULT ''`。
- `reporter_uid TEXT NOT NULL DEFAULT ''`
- `creator_uid TEXT NOT NULL DEFAULT ''`
- `assigner_uid TEXT NOT NULL DEFAULT ''`
- `verifier_uid TEXT NOT NULL DEFAULT ''`
- `reviewer_uid TEXT NOT NULL DEFAULT ''`：Issue 级 Review 门禁判定人槽位（0.4.0，迁移 054）。
- `qa_uid TEXT NOT NULL DEFAULT ''`：Issue 级 QA 门禁判定人槽位（0.4.0，迁移 054）。
- `review_policy TEXT NOT NULL DEFAULT 'inherit'`：Issue 级 Review 门禁策略（`inherit` / `require` / `skip`，0.4.0，迁移 054）。
- `qa_policy TEXT NOT NULL DEFAULT 'inherit'`：Issue 级 QA 门禁策略（`inherit` / `require` / `skip`，0.4.0，迁移 054）。
- `first_owner_uid TEXT NOT NULL DEFAULT ''`、`first_owner_at_ms INTEGER NOT NULL DEFAULT 0`：第一责任人（首个领取该 Issue 任意 Task 的人）；写入即不可变（0.4.0）。
- `business_line_key TEXT NOT NULL DEFAULT ''`、`business_line_digest TEXT NOT NULL DEFAULT ''`：Issue 侧业务线分类（单值；定义跨项目复用，按 key 引用）+ 绑定时刻的定义摘要快照（只算一次、不追溯；0.4.0 · #267，迁移 056；见 [业务线](business-line.md) §4.4）。
- `assigned_at_ms INTEGER NOT NULL DEFAULT 0`：assign 路径写入；读面投影该列。
- `resolved_at_ms INTEGER NOT NULL DEFAULT 0`：`in_progress -> resolved` 的写入者在状态写入的同一条 UPDATE 写当前毫秒时间戳；重复 resolve 不重写，reopen 不清除（历史是历史）。
- `verified_at_ms INTEGER NOT NULL DEFAULT 0`
- `refused_at_ms INTEGER NOT NULL DEFAULT 0`：保留列但**不写**（`refused` 状态当前不可达）。
- `closed_at_ms INTEGER NOT NULL DEFAULT 0`：保留列但**不写**（`closed` 状态当前不可达）。
- `reopen_count INTEGER NOT NULL DEFAULT 0`
- `archived_from_status TEXT NOT NULL DEFAULT ''`：归档**那一刻**的原始状态。空 = 历史归档行（读面标 `legacy_archived`），不猜是 `done` 还是 `closed`。
- `verification_evidence TEXT NOT NULL DEFAULT ''`：完成确认的**证据引用**（引用 / 摘要文本，不是附件仓库；空 = 确认时未附证据）。

保留：

- `assignee` 是当前经办人的兼容投影。
- `owner` 是派发权归属。
- `status` 继续存状态 `state_key`；不再是全局枚举。

`projects` 增量列：

- `operating_mode TEXT NOT NULL DEFAULT 'solo'`：`solo` 个人模式 / `team` 协作模式。
- 按你的决定，所有项目默认 `solo`，可逐项目显式改为 `team`；不用成员数量自动推断。现有项目迁移时也先统一为 `solo`，避免历史数据被误判为协作流程。
- `review_required INTEGER NOT NULL DEFAULT 0`：项目级 Review 门禁开关（0.4.0，迁移 055；默认关闭，`maintainer` / `owner` 维护）。
- `qa_required INTEGER NOT NULL DEFAULT 0`：项目级 QA 门禁开关（0.4.0，迁移 055；默认关闭，`maintainer` / `owner` 维护）。

### 8.2 Flow 绑定

`flow_bindings`（主次显式，不能平铺）：

- `binding_id`、`issue_id`、`binding_role`（`primary` / `sub`）、`scope_kind`（`issue` / `phase` / `task`）、`scope_id`。
- `flow_version_id`、`flow_digest`、`state`（`active` / `superseded`）、`origin`（`native` / `legacy` / `migrated`）。
- `bound_by`、`reason`、`created_at_ms`、`superseded_at_ms`。
- 部分唯一索引：`(issue_id) WHERE binding_role='primary' AND state='active'`，保证每个 Issue 最多一个 active 主 Flow。
- 部分唯一索引：`(scope_kind, scope_id) WHERE binding_role='sub' AND state='active'`，保证每个 Phase / Task 最多一个 active Sub Flow。
- 约束：`primary` 必须 `scope_kind='issue'`；`sub` 必须 `scope_kind in ('phase','task')`。
- 约束：所有 `flow_phases` / `flow_tasks` 必须能追溯到生成它的 `binding_id`；手工新增的实例也要写 `origin='manual'` 的生成记录或为空，不能伪造 Flow 版本。

### 8.3 事件

`issue_role_events` 只追加：

- `event_id`、`issue_id`、`role`（reporter/creator/assigner/assignee/verifier/owner；0.4.0 起加 reviewer/qa 两个 Issue 级门禁槽位）。
- `from_uid`、`to_uid`、`actor_uid`、`action`（create/assign/reassign/unassign/resolve/verify/refuse/close/reopen/backfill；0.4.0 起加 set_gate_decider/change_gate_policy）。
- `reason`、`created_at_ms`。

状态迁移继续写 `domain_events`，`resource_type = issue`，`action` 使用 `issue.assigned`、`issue.started`、`issue.resolved`、`issue.done`、`issue.reopened`、`issue.refused`、`issue.closed` 等稳定名字。0.4.0 设计基线追加：

- 状态进入事件：`issue.reviewed`（`resolved -> reviewed`）、`issue.accepted`（`-> accepted`）。
- 门禁判定事件：`issue.review_passed`、`issue.review_rework`、`issue.qa_passed`、`issue.qa_rework`、`issue.gate_skipped`（payload 带 `gate_key`、`decision`、`decided_by`、`snapshot_ref`、`reason`）。
- 管理员状态纠错事件（0.7.0 · #434 M5）：`issue.status_corrected` —— 每次有效纠错只追加一条，payload 带 `from_status` / `to_status` / `reason` / `evidence_ref` / `corrected_by` / `authz_action` / `previous_revision` / `revision` / `reopen_count_before` / `reopen_count_after` / `snapshot_before` / `snapshot_after` / `correction`（见 §8.14）。它不是自动化触发目录里的条目。
- 策略与归属事件：`issue.gate_policy_changed`、`project.gate_policy_changed`（actor、old/new、reason、effective policy）、`issue.first_owner_set`（`first_owner_uid`、`first_owner_at_ms`、`task_id`）。

**事件名迁移（0.1.4）**：`in_progress -> resolved`（`flow.commands.complete`）的正式事件名是
`issue.resolved`，payload 保持 `status="resolved"` + `gate_mode` / `gates`。兼容期（0.1.x）
同一次 resolve **同时发一条** deprecated alias 事件 `story.completed`：payload 同语义并附
`alias_of="issue.resolved"` 与 `deprecated=true`；两条事件共用同一 before/after revision
（revision 只 +1）。**0.2 删除 alias**（常量 `ACTION_STORY_COMPLETED_DEPRECATED` 同步移除）；
`issue.done` 不改名，`story.created` / `story.archived` 不在本次迁移范围。

### 8.4 Flow Gate

`flow_gate_results`（只追加，不可改）：

- `gate_result_id`、`issue_id`、`binding_id`、`phase_id`、`gate_key`、`gate_kind`。
- `decision`：`pass` / `rework`。
- `decided_by`、`reason`、`evidence_json`、`rework_targets_json`、`created_at_ms`。
- 同一 `binding_id + gate_key` 的每条结论都是一次历史；读模型取最新一条有效结论。
- `gate_kind=integration_acceptance` 的 `pass` 是 `in_progress -> resolved` 的必要证据；`rework` 只能触发返工，不能推进 Issue。
- 不在 `issues` 上新增 `integration_gate_passed` 布尔列；状态守卫读 Gate 结果，避免第二真相。

声明来源与判定口径（实现约束）：

- Gate 声明集合在**绑定那一刻**从模板 `process_contract.gates` 取一次，落 `issue_flow_bindings.flow_gates_json`（`{"status", "gates"}`）；读侧此后不再按 Flow 名读磁盘模板。
- 版本锚是绑定行的 `flow_version` / `flow_digest`；`flow_version_id` 等 `flow_versions` 表落地后再接，现状仍为空串。没有声明快照的老行按 `flow_digest` 反查，摘要不一致即判不出来。
- 声明判不出来（模板缺失 / frontmatter 坏 / 有版本事实但摘要与磁盘不符）⇒ `in_progress -> resolved` 以 `flow_binding_unresolved` 阻断；只有「模板在、明确没声明 Gate」才是空真放行。
- 判定只读 active 绑定；`superseded` 绑定的历史结论不参与。没有版本事实的历史绑定标 `unversioned`，不用今天的模板回填；其上已记录的结论仍算已知 Gate。

### 8.5 Task

- `flow_tasks.assignee` 保留，表示任务执行人。
- Task 不新增 `verifier_uid`，也不设独立验收状态。
- Task 核心状态（0.4.0 · #284 扩为六态）：`open`、`assigned`、`in_progress`、`resolved`、
  `cancelled`（需求不要了 / 范围移除，终态）、`refused`（与架构设计冲突 / 拒绝做，终态）。
- Task `resolved` 表示执行完成、交付物已提交，不等于联调验收通过，也不等于 Issue 完成确认通过。
- Task `resolved` 可以关联 `delivery_manifests` 作为执行证据；不再产生任务级 `acceptance_tasks` 结论。
- 历史 `done` 保留为 `legacy_done`；新流程不再由任务级验收写 `done`。
- Issue 进入 `resolved` 的前置条件：所有 Task `resolved` 或历史 `done`，所有必需联调 Gate `pass`，且有自测/交付证据。
- Issue 完成确认通过后，Task 不再单独改状态；需要展示「已收口」时由读模型按父 Issue 终态派生。
- Issue 被 `reopen` 时，相关 Task 从 `resolved` 回到 `in_progress`。
- Issue 的经办人是总负责人；多 Task 时，Issue 经办人负责整体交付和提交完成确认。

### 8.6 迁移

- 只加列、加事件表、加索引，不删除现有状态值。
- `open` 且有 `assignee` 的历史行不自动改写；doctor 报告不一致，由数据清理决定。
- 历史 `done` 不回填 `verifier_uid`；标记 `legacy_done`，不参与新完成确认校验，也不能走新的 `verify` 接口。
- 历史 `archived` 保留，标记 `legacy_archived`；有完整任务/交付证据的再映射 `done`，没有证据的留待人工分类，不静默算完成。**现状（036 阶段 5 对账）**：`legacy_archived` 标记**尚未落地** —— 生产副本演练里 119 条 `archived` 原值保留，读侧不当 `done`；这条留给后续阶段。
- Task 的 `open` 且有 `assignee` 的历史行回填 `assigned`；历史 `done` 标记 `legacy_done`，不再由任务验收写入。
- `flow_gate_results` 新表只追加；历史 Issue 没有 Gate 记录的，按“该 Flow 无 Gate”空真处理，不伪造 `pass`。
- 现有 `issue_flow_bindings` 的 31 条 legacy 行回填 `binding_role='primary'`、`scope_kind='issue'`、`state='active'`、`origin='legacy'`；`flow_version_id` / `flow_digest` 保持空，读面标记为 unversioned，不伪造版本。这些行也没有 Gate 声明快照，判定时不回读今天的模板。
- 108 条没有 Flow 绑定的历史 Issue 保持 `unbound`；只能读，不能凭历史状态直接进入新的 `in_progress`，需要先补主 Flow 或人工处理。
- 主 Flow 唯一索引在迁移后创建；若同一 Issue 出现多条候选，先人工消歧，不自动选一条。
- 历史角色只在信息明确时回填；不明确就留空。
- 迁移幂等；`ensure_schema()` 与迁移器建同样结构；doctor 增加列和表检查。

**实现进度（036 阶段 1–5 + 上线前补口 + 037 基座 + 0.1.4 完成确认）**：绑定主次模型（阶段 1–3.5）、阶段图与任务依赖（阶段 3）、联调 Gate + `in_progress -> resolved` 守卫 + Task 四态（阶段 4）均已落地并在生产库副本上演练通过（计数不变、幂等、源库未写，见 [生命周期与执行 Flow](lifecycle-and-execution-flow.md) §7.1）。**上线前补口**：老的 `complete`（工具层与命令层两条入口）已统一收口到 `flow.completion.resolve_issue`，落点是 `resolved`，不再有路径新写 `done`。**037 基座**：§8.1 的增量列已随 `ensure_schema()` 幂等补列上线（老库 `ALTER TABLE`、历史行留空）；`create_issue` 在**同一事务**里读项目 `operating_mode` 并解析一次完成策略写入 `completion_policy`（`solo` ⇒ `human_confirm`、`team` ⇒ `independent`，不存 `project_default`），读模型返回 `lifecycle_version` / `completion_policy` / `verifier_uid` / 归档留痕。**已执行（0.1.4 起）**：`resolved -> done/reopen` 完成确认（`flow.lifecycle_actions.confirm_done` / `reopen_resolved`；`verifier_required` / `self_acceptance` / `human_confirmation_required` 等错误码可达，见 §3.4）、归档守卫与 `legacy_archived` 读取标记（§3.4）。**仍未落地**：`lifecycle_*` 表族与其迁移引擎（因此 `lifecycle_version_id` 现状是空串 = 未版本化）—— 状态 schema 目前来自代码内的默认生命周期版本，不来自版本化表。**0.5.0（#310）**：验收通过进入 `done` 后发一条非审批完成提示（`story_card.completed_form`），`done ≠ archived` —— 不自动归档，归档仍是显式 `story_archive`。

### 8.7 Issue 级门禁（0.4.0 · 已落地，#247 / #261 / #262 / #263，迁移 054）

`issue_gate_results`（只追加，应用层只 INSERT，库层触发器拒绝 UPDATE/DELETE）：

- `gate_result_id`、`issue_id`、`gate_key`（`review` | `qa`）。
- `decision`：`pass` | `rework` | `skipped`。
- `decided_by`、`reason`、`evidence_json`、`snapshot_ref`、`created_at_ms`。
- `skipped` 只由策略跳过写入：记录 actor、reason 与当时有效策略来源（`project` / `issue`）。
- 同一 `issue_id + gate_key` 的每条结论都是一次历史；读模型取当前快照上的最新有效结论。
- 结论绑定 `snapshot_ref`（Issue revision + 集成产物引用：PR 合并提交 / 交付摘要 / staging 标识）；快照变化即旧 `pass` 失效（不删行，只不再参与判定）。
- 不建通用 `issue_roles` 表：Reviewer / QA 只用 `issues.reviewer_uid` / `issues.qa_uid` 两个显式槽位。
- `issues.status` 仍是门禁进度的唯一对外事实（`resolved` / `reviewed` / `accepted`）；不新增 `in_review` / `in_qa` 等待态。
- 与 `flow_gate_results` 的关系：后者是 Flow 层（联调验收，按 `binding_id + gate_key`）；`issue_gate_results` 是生命周期层（Issue 级 `review` / `qa`），两者不合并、不互相代替。

**落地形态（迁移 `054_issue_review_qa_gates.sql`）**：`issues` 增 `reviewer_uid` / `qa_uid`（`TEXT NOT NULL DEFAULT ''`）与 `review_policy` / `qa_policy`（`TEXT NOT NULL DEFAULT 'inherit'`，无 CHECK，合法值由 `flow/issue_gates.py` 写侧校验、读侧兜底为 `inherit`）；新表 `issue_gate_results` + 索引 `idx_igr_lookup(issue_id, gate_key, created_at_ms)` + 两只拒 UPDATE/DELETE 的只追加触发器；`snapshot_ref` 取 `cycle:<reopen_count>`（返工 / 重开让快照前进 ⇒ 旧 `pass` 自动失效，行不删）。`flow/db.py` 的运行时自愈（`_RUNTIME_COLUMN_DDL` / `RUNTIME_REQUIRED_TABLES` + 同构 DDL）与迁移逐列一致（**改一处要改两处**）。

**审计快照（0.8.3 · #510 · 迁移 074 加列）**：`issue_gate_results` 增 `decider_source`（`slot` | `assignee_fallback`，默认 `slot`）/ `decider_mode`（`independent` | `self_ok`，默认 `independent`）/ `self_decided`（0/1，默认 0）—— 结论行是 append-only 的历史真源，判定当时的模式 / 来源 / 是否同一责任主体随结论一起落库；老行按显式槽位 + `independent` 解释（零回填）。写入与读面透传（`append_result` / `results_for` / 门禁事件 payload）随 M2 落地，详见 §8.17。

**provenance（0.8.3 · #434 · 迁移 075 加列）**：`issue_gate_results` 增 `verdict_origin`（`gate` | `late`，`NOT NULL DEFAULT 'gate'`）—— 正常门禁判定与 `record_skips` 写 `gate`；`done` 之后经 late-verdicts 端点补记的 `pass` 写 `late`。raw consumer 用 `WHERE decision='pass' AND verdict_origin='gate'` 即可过滤补记（不必解析 `evidence_json`）；老行缺列读回 `gate`（fail closed，绝不当成 late）。读面派生 `late` / `late_previous_decision` 只认这一列，详见 §8.18。

---

### 8.8 Task 标识（`task_key`）与任务必填（0.4.0 · 已落地，#246 + #283）

**task_key** —— Task 的项目内可读编号，**建 Task 时在同一事务分配**（无延迟发号、无
「按需补号」），编号一经写入不可变：

- `flow_tasks.task_key TEXT NULL` + `flow_tasks.project_id TEXT NOT NULL DEFAULT ''`；
  部分唯一索引 `idx_ft_task_key ON flow_tasks(project_id, task_key) WHERE task_key IS NOT NULL`
  （NULL = 未发号：`task_key_mode=off` 或存量行，互不冲突）。
- 序列账本 `project_task_seq(project_id PRIMARY KEY, next_value INTEGER)`（`next_value`
  = 下一条将发出的号）；与 Task INSERT 同事务 ⇒ 失败整笔回滚不占号；每项目独立。
- 默认格式（`task_key_batch_segment=true`）`<prefix>-<batch:02>-<seq:0N>`：默认
  `T-00-001`；每批 999 个，999 进位 `T-00-999` → `T-01-001`；prefix / padding 是
  **项目设置**（见下），**没有**自由文本 `external_task_key` 列。
- 0.4.4 · #359（迁移 `057_task_key_batch_segment.sql`）：项目设置
  `task_key_batch_segment`（默认 **ON**）关闭批次段时格式为
  `{prefix}-{seq:0{padding}d}` —— **不计算批次段、不 999 进位**，序号越过 999 继续递增
  （`1000` 就是 `1000`，不折回批次）。例：`prefix=OR` / `padding=3` 时 `1` → `OR-001`、
  `483` → `OR-483`、`1000` → `OR-1000`；`padding=0`（不补零）时 `1` → `OR-1`、
  `483` → `OR-483`、`1000` → `OR-1000`。补零是**最小宽度**，超过宽度不截断。
- 不可变由触发器 `trg_task_key_immutable` 兜底（NULL → 值允许；值 → 别的/清空拒绝）。
- `_read_task()` 按 `id = ? OR task_key = ?` 解析（唯一 choke point：claim / delivery /
  reassign / decline / dispatch 都经由它）；精确 id 优先；**跨项目撞号**（两个项目都没改
  前缀、同为 `T-00-001`）解析不唯一 ⇒ fail closed（404 同口径）。
- 读面/响应暴露 `task_key`：`Task` 读写模型、Issue 详情 `tasks[]`、claim 响应、
  `issue` 工具返回值。
- 存量行保持 NULL，不回填；解析回落内部 `id`。

**项目级设置**（`PATCH /v1/projects/{projectId}/task-settings`，`project:update` =
maintainer；body 白名单六字段，未知字段 400 `unknown_body_field`，无字段 400
`no_task_settings`，同值 200 `changed=false` 不写事件；真变则写
`project.task_settings_changed`，payload 带 `from` / `to`）：

- `task_key_mode`（默认 `auto`）：`auto` 每次建 Task 发号；`off` **只不发号、不建 sequence
  行**，仍可建 Task（`task_key` 为空串）。
- `task_key_prefix`（默认 `T`，1–8 位大写字母/数字）。
- `task_key_padding`（默认 3）：批次段**开启**时 1–6（保持旧规则）；批次段**关闭**时
  0–6（0 = 不补零；3 只补到最小宽度，超过宽度不截断：`1`→`OR-001`、`483`→`OR-483`、
  `1000`→`OR-1000`）。服务端做**组合校验**：开启时 `padding=0` 拒绝；切回开启若当前
  `padding=0` 会提示先把 `task_key_padding` 改回 1–6（同一请求一并设置也可以）；
  `format_task_key()` 直接调用同样校验非法组合（`TaskKeyError`）。
- `task_key_batch_segment`（默认 **ON**，0.4.4 · #359）：`true` 沿旧格式；`false` 去掉
  批次段（见上）。**只影响之后的发号**：历史 `task_key` 不可改、不回填，新旧形态
  共存（同一项目也可能混用 `T-00-091` + `OR-483`）；解析仍走 `_read_task` 的
  `id = ? OR task_key = ?`，不做 re-key。
- `task_required`（默认 **ON**）：新 Issue 必须至少一个 Task（`create_issue` 无 `phases`
  ⇒ 400 `reason=task_required`）；存量零 Task Issue 照常可读（不追溯失败）；项目可置 OFF
  放行。

**迁移 / 自愈**：迁移 `052_task_key.sql` + `057_task_key_batch_segment.sql`；
`flow/db.py::_RUNTIME_COLUMN_DDL` 与
`RUNTIME_REQUIRED_TABLES` 同构补齐（`flow_tasks` 两列 / `projects` 五列 /
`project_task_seq` 表 / 部分唯一索引 / 触发器），老库读侧缺列时走 `flow/task_keys.py`
的 `*_of` 兜底（非法存量值 ⇒ 默认值，不抛；`task_key_batch_segment` 缺列 / 脏值 ⇒
`true` = 旧格式）。

**一次性 seed**：`shepherd project seed-task-seq <项目> --next-value N`（如已有 92 条手工
编号 ⇒ 93；现有行 `task_key` 保持 NULL）；底层
`flow/task_keys.py::seed_project_next_value`。

**受审计改号通道（0.6.0 · #326 · 已落地）** —— 「编号撞了 / 发号发错」不再靠「删 Task 再
重建」（会丢 claim / 交付 / 依赖 / 历史），但**不可变仍然成立**：

- **触发器不拆，加守卫例外**：迁移 `065_task_key_rekey.sql` 新增**瞬时**守卫表
  `task_key_rekey_guard(task_id PK, actor_uid, reason, created_at_ms)`，并**重建**
  `trg_task_key_immutable` —— 值 → 别的值 / 值 → NULL 仍 abort，**除非**该 Task 在守卫表有行。
  守卫表正常恒为空；残行 = 白名单常开（测试断言成功 / 失败 / 回滚后都为空）。
- **一条命令、一个事务**：`POST /v1/tasks/{taskId}/task-key` →
  `flow/commands.py::rekey_task` 在同一事务里 `INSERT` 守卫行 → `UPDATE flow_tasks SET task_key
  = …, revision = revision + 1` → 消费（DELETE）守卫行 → 写 `task.task_key_changed`。任何一步
  失败整笔回滚（守卫行不留残渣）。
- **权限** `task:reassign`（maintainer 档；不新增权限档、不加 own 变体）；`reason` 必填非空；
  `Idempotency-Key` 与 `If-Match`（乐观锁）都必填。
- **格式**按项目编号设置（prefix / padding / batch_segment）校验，与 `format_task_key()`
  同源（`flow/task_keys.py::validate_task_key_value`）：非法 / 空 / 非规范补零 ⇒ 400
  `task_key_invalid`；`NULL → 值`（补号）允许；**不支持清空为 NULL**。
- **唯一性**：项目内 + 遗留 `project_id=''` 命名空间都算占用 ⇒ 409 `task_key_conflict`
  （`details.conflicts`）；并发撞号由 `idx_ft_task_key` 兜底，同样映射 409。同值 ⇒ 200
  `changed=false`（不涨 revision、不写事件）。
- **不改别的**：Task `id` / `status` / `assignee` / 活跃 claim / 依赖 / 交付 / 历史一律不动。
- **寻址漂移**：`_read_task` 按 `id = ? OR task_key = ?` 解析 —— 改号后旧 key 不再指向本 Task；
  调用方需同步更新外部记录（仓库 `AI/TASKS/` 等）。
- **两份触发器副本同改**：`flow/db.py::ensure_task_key_rekey_schema`（运行时自愈）与迁移 065
  必须同构；健康库只读两条 `sqlite_master`、零写。
- **未做（显式后置）**：CLI `shepherd project rekey-task`、`doctor` 守卫表残留自检 —— 见 #326 issue 评审。

**批量回填（0.6.1 · #312 · 已落地）** —— 给「`task_key_mode` 上线之前就存在、`task_key IS NULL`」
的存量 Task 补号；不新增权限档、无 schema 迁移，复用上面那条受守卫的改号通道：

- **命令**：`shepherd project backfill-task-keys <项目> --from N [--dry-run] [--as <uid>]`
  → `flow/commands.py::backfill_task_keys`（`--dry-run` 只打印 `task → task_key` 映射，
  不写库、不动游标）。**只补 `task_key IS NULL` 的行**；已有 key 的行一字不动、不重号。
- **顺序**：按创建顺序分配（`flow_tasks` 没有 `created_at` 列 ⇒ 用 `rowid` = INSERT 顺序
  作代理，`id` 作次键），序号从 `--from N` 起逐条 +1；**999 进位**（`T-00-999` → `T-01-001`）
  与格式校验都走 `format_task_key()` / `validate_task_key_value()`（prefix / padding /
  batch_segment 与项目设置同源）。
- **每项走 `_apply_rekey_task_row`（与 `rekey_task` 同一核心）**：守卫行 INSERT → `UPDATE`
  （`project_id` 归位到本项目的命名空间、`revision + 1`）→ 消费守卫行 → 写
  `task.task_key_changed`（`reason=backfill-task-keys`）；不碰 Task 身份（status / assignee /
  claim / 依赖 / 交付 / 历史）。
- **整批单事务**：先全量预检格式与撞号（项目内 + 遗留 `project_id=''` 命名空间 ⇒ 409
  `task_key_conflict`，带 `conflicts`，一行都不写）；写入阶段任何一项失败整笔回滚
  （先前已改的行回到 NULL、无事件、守卫表为空、游标不动）。
- **游标联动**：成功后 `project_task_seq.next_value` 抬到 `max(当前值, from + n)`（`task_keys.py::
  raise_next_value_to`，只抬不降）⇒ 后续 `append_task` 不会再与回填的号撞号；`task_key_mode=off`
  的项目同样回填（切回 `auto` 时游标已越过回填段）。
- **权限**：`task:reassign`（maintainer 档，owner 也可以）；`--as` 缺省取项目唯一 owner。
- **仍未做**：单条 `shepherd project rekey-task` CLI、HTTP 批量入口（本卡只做 CLI）、
  `doctor` 守卫表残留自检。

### 8.9 Task 生命周期：追加 / 取消 / 拒绝 / 自动收口（0.4.0 · 已落地，#284）

**六态与终态**：`open` / `assigned` / `in_progress` / `resolved` 为工作态（
`TASK_WORK_STATES`，旧入口 `flow_db.update_task_status` 只能写这四态）；0.4.0 新增两个
**终态** `cancelled` 与 `refused`，必须走带 `reason` 的命令入口
（`flow.commands.cancel_task` / `refuse_task`），不能由无理由的「设状态」产生。
终态不可再 claim（`claim` ⇒ 409 `task_terminal`）、不可被交付验收改回 `resolved`
（`_decide_acceptance` 的 `pass` 分支 ⇒ 409 `task_terminal`）。口径常量集中在
`flow/task_lifecycle.py`（`TASK_STOPPED_STATUSES` / `TASK_PENDING_EXCLUDED` /
`ISSUE_APPEND_TERMINAL_STATUSES` / `DEFAULT_EXECUTION_PHASE_TITLE`）。

**重启守**：

- `cancelled` = 需求不要了 / 范围移除 ⇒ **不计未完成**：不进 `pending_tasks`、不进
  auto-resolve 计算。但**不改变「Task 覆盖」的事实**：若该 Issue 有 Task 且**全部**
  都是 `cancelled` ⇒ `require_resolution_ready()` 抛 `tasks_all_cancelled`（不允许自动
  resolve 成成功，须显式关闭 / 拒绝 Issue 或补新 Task）。零 Task 的存量 Issue 不受影响。
- `refused` = 与架构设计冲突 / 拒绝做 ⇒ **不能按完成处理**：仍进 `pending_tasks`，
  `require_resolution_ready()` **先**抛 `tasks_refused`（需维护者 / 负责人改范围、
  替换任务或拒绝 Issue），其次才是 `tasks_not_resolved` / `tasks_all_cancelled` /
  gate 各码。`resolution_projection()` 同步补 `refused_tasks` / `cancelled_tasks` /
  `all_cancelled`。

**追加 Task** —— `POST /v1/issues/{issueId}/tasks`（工具面 `append_task`）：

- body：`title` 必填（≤ 200 字符）；`phase` 可选（按 id 或标题在**该 Issue 内**解析，
  找不到 ⇒ 400 `phase_not_found`；缺省时复用名为 `Execution` 的阶段，没有就新建，
  序列 = MAX+1）；`assignee` 可选（非空 ⇒ 新 Task 直接 `assigned`，否则 `open`）；
  `depends_on` 可选（本 Issue 内的 id / task_key，经 `_read_task` 解析为规范 id，
  未知或跨 Issue ⇒ 400 `depends_on_unknown`）；`Idempotency-Key` 走请求头。
- 权限：`task:update_status`（maintainer）**或** own 条件
  （`issue:append_task_own`：当前 Issue Assignee，或持有该 Issue 下任一活跃 Task claim
  的 holder；developer 档、授权域 `task:work`(+`:owner`)，与 `issue:resolve_own` 同口径）。
- **只有非终态 Issue 可追加**：`done` / `closed` / `archived` ⇒ 409 `issue_terminal`
  （hint：新建 Issue 并引用原 Issue）。`resolved` 可追加，且**同事务**
  `resolved -> reopen` 自动重开：`reopen_count + 1`、`revision + 1`、
  **保留**历史 `resolved_at_ms`（历史事实不改写），事件 `issue.reopened`
  （payload `reason="task_appended"` + 新 task id/key），响应 `reopened=true`。
- Task 编号走 052 的 `allocate_task_key`（同事务取号，失败整笔回滚不占号；
  `task_key_mode=off` ⇒ `task_key=""`）。
- 事件 `task.appended`（payload：`issue_id` / `task_id` / `task_key` / `phase_id` /
  `title` / `assignee` / `depends_on` / `issue_status_before` / `issue_reopened` /
  `authz_action`）。
- **`reviewed` / `accepted` 上追加同样自动重开（054 落地后已接线）**：与 `resolved` 相同
  在同一事务回 `reopen`（`reopen_count + 1`、`revision + 1`）⇒ 交付快照前进、旧快照上的
  Review / QA `pass` 全部失效（不删结论行，见 `commands.append_task` 内注记）；
  `done` / `closed` / `archived` 仍是 409 `issue_terminal`。

**取消 / 拒绝** —— `POST /v1/tasks/{taskId}/cancel` 与 `.../refuse`（工具面
`cancel_task` / `refuse_task`）：

- `reason` 必填（缺 ⇒ 400 `reason_required`）；`refuse` 另有可选 `evidence`（对象，
  落事件 payload）。
- 写入终态 + `revision + 1`；同一事务里把该 Task 上的 active claim 一并撤销
  （`state='revoked'`、`release_reason='task_cancelled'` / `'task_refused'`）。
- 权限：`task:update_status`（maintainer）或 own 条件（`task:cancel_own` /
  `task:refuse_own`，条件同 `issue:append_task_own`）。已 `resolved` 或已是终态的
  Task 再改状态 ⇒ 409 `task_terminal`。
- 事件 `task.cancelled` / `task.refused`（payload：`task_id` / `issue_id` / `reason` /
  `previous_status` / `from` / `to` / `revoked_claims` / `authz_action`，拒绝另带
  `evidence`）。

**指派变化跟随四态（0.8.1 · #539 · 已落地）** —— `reassign` / `dispatch` / `decline`
原先只改「现在归谁」，任务刚派到人仍是 `open`，与 Task 四态规则（`open` + assignee ⇒
`assigned`）和 `create_task()` 矛盾，且当时没有别的路进 `assigned`：

- `reassign` / `dispatch` 给出非空 `to_uid`：`open` ⇒ `assigned`；把同一个人再派一次不再
  是 no-op —— 同时把遗留 `open` + assignee 行治好。
- 撤回（`reassign` 传 `to_uid=""`）与 `decline`：`assigned` ⇒ `open`（回到可领取）。
- `in_progress` / `resolved` / 终态不动（仍由 claim / release / verdict 推）；claim /
  release / verdict 的语义与权限逐字不变。
- 文档 / 契约同步：`docs/api/接入指南.md` §7、`docs/contracts/api-v1.yaml` 的
  `reassign` / `decline` 描述；测试：`tests/test_api_decline_write.py`、
  `tests/test_api_ops_write.py`、`tests/test_flow_commands.py`。

**项目开关 `auto_resolve_on_last_task`**（默认 **ON**；`projects` 列 INTEGER NOT NULL
DEFAULT 1，`task-settings` 第五字段）：

- Task 收口有**三个入口**：交付 / 验收路径（`_decide_acceptance` 的 `pass` 分支，
  仅为**可选证据链**，不是 Task 验收层——Task 从无独立验收层，见 §1.2 / §8.5）、
  进度汇报（`story_flow(action='progress', status='done')` → `flow/db.py::write_progress_log` →
  `flow/commands.py::record_task_resolved`，0.4.2 · #311）与 **HTTP / MCP 自完成**
  （`POST /v1/tasks/{taskId}/complete` / MCP `complete_task`，0.4.5 · #362：
  `flow/commands.py::complete_task` → 同一个 `record_task_resolved`，`source="api"`）。
  三个入口都调**同一个** `_maybe_auto_resolve_issue()`：**当且仅当**① Issue 当前是 `in_progress`；② 项目开关
  ON；③ `require_resolution_ready()` 通过（不绕过 gate）时才由**系统 actor**
  （`Subject(uid="system", kind="system")`）触发 `in_progress -> resolved`，事件
  `issue.resolved` payload 带 `actor="system"` + `reason="auto_resolve_on_last_task"`。
- **HTTP / MCP 自完成**（0.4.5 · #362，`POST /v1/tasks/{taskId}/complete` / `complete_task`）：
  **Task 不设独立验收层**——当前 Task assignee 自测通过后直接把 Task 标 `resolved`；
  `complete` 只表示执行完成（**不**走交付 / 验收，也**不**新增 `acceptance_required`
  开关；`acceptance_independence` 与交付 / 验收路径逐字不变）。
  - 权限：`task:update_status`（maintainer，任意 Task）或该 Task **当前 assignee**
    （角色 `>= developer` 走 `task:claim` 授权 + `task.assignee` 校验；0.8.1 · #506 起
    按 `ROLE_ORDER` 层级判，缺 opt-in `task:manage` 的 `maintainer` / `owner` 仍能完成
    自己名下的 Task，`reporter` 及以下仍被拒）；同 owner 的 sibling agent、
    Issue assignee 都不算权限 ⇒ 403 `forbidden_role`。两条通道都走既有凭据 / 归属 /
    授权 / owner 天花板核验。
  - Task 不存在 ⇒ 404 `task_not_found`；`If-Match: rev=N` 给了且与当前 revision 不符 ⇒
    409 `version_conflict`（**先于**幂等读回判定：Task 已 `resolved` 但带过期 `If-Match`
    也是 409，不是 200 `changed=false`）；已 `resolved` 再调 ⇒ 200 `changed=false`
    （不重复事件、不 bump revision）；`cancelled` / `refused` ⇒ 409 `task_terminal`。
  - 与 progress 路径同事务写 `resolved`（`completed_at` + `revision + 1`）并补发
    `task.resolved`（payload 带 `previous_status` / `summary` / `actor` /
    `source="api"` / `authz_action`）；**自完成不替代 Issue 级 Review / QA 与
    `resolved -> done` 完成确认**。旧 delivery / acceptance 路径仅为**可选证据链**，
    不是 Task 验收层。

- progress 路径在同一个事务里写 `resolved`（`completed_at` + `revision + 1`）并补发
  Task 完成事件 `task.resolved`（`resource_type="task"`；payload：`task_id` /
  `issue_id` / `previous_status` / `from` / `to` / `report_id` / `summary` /
  `source="progress"`，actor = 汇报者 / `system`），watcher 与通知可观察到这次完成。
  该事件只在「Task 此前不是完成态」时发一次（重复 progress 不重复发）；验收路径的
  对外留痕仍是 `acceptance.decided`。
- 被 gate 阻塞（`integration_gate_required` / `tasks_refused` / `tasks_all_cancelled`
  / `tasks_not_resolved` …）⇒ **保持 `in_progress`**，不影响本次验收结论；响应带
  `auto_resolved=false` + `auto_resolve_skipped=<码>`（progress 路径的响应只在真正走到
  收口时补这两个同名字段，既有字段不变）。
- 开关 OFF ⇒ 不自动收口（既有项目行为由开关决定，读侧缺列 / 脏值兜底为 ON）。
- 非最后一条 Task 不提前收口；验收路径已自动收口过（Issue 已非 `in_progress`）⇒
  progress 再报 `done` 不会重复发 `issue.resolved`。

**迁移 / 自愈**：迁移 `053_task_lifecycle.sql`（**只**加 `projects.auto_resolve_on_last_task`；
Task 状态是数据不是 schema，`flow_tasks.status` 无 CHECK，不重建表）；
`flow/db.py::_RUNTIME_COLUMN_DDL` 同构补齐（生产 `flow.db` 不跑 MigrationRunner，靠
`ensure_schema()` 自愈）；读侧缺列 / 脏值走 `flow/task_lifecycle.py::*_of` 兜底（默认 ON）。

### 8.10 Task / Phase 标题编辑（0.5.3 · 已落地，#401，迁移 061）

- **端点**：`PATCH /v1/tasks/{taskId}`（`taskId` 接受内部 id 或 `task_key`）、
  `PATCH /v1/phases/{phaseId}`。body 白名单**只认** `title`；未知字段 ⇒ 400
  `unknown_body_field`，缺 ⇒ 400 `title_required`，显式 `null` ⇒ 400 `null_not_allowed`，
  非字符串 ⇒ 400 `title_not_string`，trim 后空 ⇒ `title_required`、> 200 ⇒
  `title_too_long`（带 `max_length=200`）。与 `update_issue` **同一口径**（`TITLE_MAX` 同源）。
- **传输**：`Idempotency-Key` 与 `If-Match`（`"rev=N"`）都必填（缺 ⇒ 400
  `idempotency_key_required` / `if_match_required`，形状不合约 ⇒ `if_match_invalid`）。
  成功 ⇒ 200 + `ETag: "rev=N"`；返回 `{changed, revision, title}`（Task 另带
  `task_id` / `issue_id` / `authz_action`，Phase 带 `phase_id` / `issue_id`）。
- **版本**：Task 用既有 `flow_tasks.revision`（默认 0）；Phase 用 **061** 新增的
  `flow_phases.revision`（默认 1）。同值 ⇒ 200 `changed=false`（不涨版本、不写事件）；
  有变化 ⇒ `UPDATE ... SET title = ?, revision = revision + 1 WHERE id = ? AND revision = ?`
  （被抢跑 ⇒ 409 `version_conflict`）+ 同事务一条 `task.updated` / `phase.updated`
  （payload：`old_title` / `new_title` / `actor_uid` / `source`，Task 另带
  `authz_action`）。`If-Match` 与当前不符 ⇒ 409 `version_conflict`（`current_revision`）。
- **权限**：Task = `task:update_status`（maintainer 档，`task:manage` 作用域）**或**
  `task:update_own`（developer 档，`task:work` 作用域 + own 条件：该 Task 的当前
  `assignee`、Issue 当前经办人、持有该 Issue 下活跃 claim 的 holder）；Phase = `issue:update`
  （developer 并集 Issue 创建者本人，与 `update_issue` 逐字同判）。条件不过 ⇒ 403
  `forbidden_role`；非成员沿用既有 403/404 口径（不泄露项目存在性）。不新开角色档，
  `acting_as=owner` 自然可用。
- **不做**：`status` / `assignee` / `task_key` 不在这里改；不改 `story` / `story_flow`
  工具（`STORY_ACTIONS` 已到 8 个上限）；不加批量改名端点。
- **迁移 / 自愈**：`migrations/061_phase_revision.sql`（`ALTER TABLE flow_phases ADD COLUMN
  revision INTEGER NOT NULL DEFAULT 1`，头部 `-- requires-table: flow_phases`）；
  `flow/db.py::_RUNTIME_COLUMN_DDL` 同构（老库由 `ensure_schema()` 补列，列不写进
  `CREATE TABLE` ⇒ 新老列序一致，照 023 `flow_tasks.revision` 先例）；读面
  `IssueDetail.phases[].revision` 缺列兜底 1。

### 8.11 Task 角色（`flow_tasks.role_key`）与角色预设（0.6.0 · 已落地，#407 M2）

- **列与默认值**：`flow_tasks.role_key` 由迁移 **062**（M1a）建列，`TEXT NOT NULL DEFAULT
  'handler'`；老库 `ensure_schema()` 补列时存量行落 `handler`（`schema_flags`
  `workflow_foundation_v1` 再一次回填空值）。`handler` 就是 0.5.4 的「经办人」。
- **角色来源优先级**：显式（`phases[].tasks[].role_key` / `POST /v1/issues/{issueId}/tasks`
  的 `role_key`） > Issue 主 Flow 模板声明（`SKILL.md` frontmatter
  `process_contract.task_role`，顶层 `task_role` 兜底） > `handler`。角色必须在
  `workflow_roles` 目录里（未软删）；未知 / 形态非法 ⇒ 400 `invalid_workflow_config`
  （`reason=unknown_role` / `invalid_role_key`），整笔创建回滚，不留半成品 Issue / Phase。
- **预设带入 assignee**：`workflow_role_presets` 按 `(business_line_key, role_key)` 唯一
  （0.6.0 M1c 配置面 `PUT /v1/workflow/role-presets/{businessLineKey}/{roleKey}`）；
  Task 创建时按 **Issue 的业务线** + 该 Task 的 `role_key` 查预设，业务线优先于通用
  （`business_line_key=''`）。**显式 `assignee` 优先**（`create_issue` 里显式 Task
  `assignee` 与 Issue 级 `assignee` 兜底都算「显式传入」）。预设人员已不是项目成员 ⇒
  400 `invalid_workflow_config`（`reason=preset_member_required`）—— fail closed，不落
  非成员负责人、也不静默留空。预设带入后新 Task 直接 `assigned`（否则 `open`）。
- **业务线 flow 预留**：当前 Flow 模板与业务线定义（`business_line.py`）都**没有** role
  字段 ⇒ 两层都读不出 ⇒ 回落 `handler`。扩展点已就位：`flow/templates.py::resolve_flow_task_role_key`
  读 `process_contract.task_role`；将来声明即自动生效，**不改** flow schema。业务线只决定
  骨架 flow（`skeleton`），所以「业务线的 Task 角色」这条预留路径就是骨架模板的声明。
- **读面**：`Task.role_key`（`GET /v1/issues/{issueId}`、`/flow`、`POST .../tasks` 的
  `AppendedTask`、`GET /v1/tasks/{taskId}/execution`）。
- **不做**：Task 状态机与经办人操作语义**不变**（`task:update_status` 等判定不动）；
  0.6.0 不开放 Task 状态策略；不改 `flow_tasks` 其它列。

### 8.12 跨 Issue 移动 Task（0.6.0 · 已落地，#411）

- **入口**：`POST /v1/tasks/{taskId}/move`（body：`issue_id` 必填、`phase_id` /
  `reason` / `drop_dependencies` 可选；`Idempotency-Key` 必填、`If-Match` 可选）。
  命令层 `flow.commands.move_task`。**不新增迁移**（改的是行归属，不是 schema）。
- **权限**：`task:reassign`（maintainer 档；不新增权限档，**不加 own 变体** —— 移动
  会影响两个 Issue 的交付语义，只给维护者）。
- **同项目 only（v1）**：目标 Issue 的项目与 Task 当前项目不一致 ⇒ 409
  `cross_project_move_unsupported`（`task_key` 按项目发号且不可变，跨项目要重新发号）。
- **目标 Issue 状态**：`done` / `closed` / `archived` ⇒ 409 `issue_terminal`；
  `resolved` / `reviewed` / `accepted` ⇒ **同一事务**重开为 `reopen`
  （`reopen_count + 1`、`revision + 1`，事件 `issue.reopened` + `reason="task_moved"`，
  `gates_invalidated` 与 `append_task` 同口径）。
- **目标 Phase**：`phase_id` 可选，按 id 或标题在**目标 Issue 内**解析（不属于目标
  Issue ⇒ 400 `invalid_argument` / `details.reason=phase_not_found`）；缺省复用 /
  新建默认 `Execution` 阶段（与 `append_task` 共用 `_resolve_phase_for_append`）。
  移动后在目标 Phase 内的 `sequence = MAX(sequence) + 1`。
- **保留 Task 身份**：`task_key` / `role_key` / `assignee` / `title` / `status` /
  `completed_at` 一律不改；**不**重放目标业务线的角色预设；**不**改 Task 状态机。
- **拒绝（409）**：活跃 claim（共享谓词 `subjects.active_claim`，遵守
  `claim_lease_expiry` 开关）⇒ `task_has_active_claim`；任何交付 / 验收 / 完成记录
  （`delivery_manifests` 任一行、`verified_delivery_id`、`completed_at`）⇒
  `task_has_delivery`；移动会产生跨 Issue 依赖 ⇒ `task_has_dependencies`
  （`drop_dependencies=true` 时只删**跨 Issue** 的依赖边，同目标 Issue 内的边保留，
  被删的边记入事件 `dropped_dependencies`）。
- **一致性**：同事务更新 `flow_progress_log.issue_id`（denormalized copy）；
  `agent_branches.issue_id` 是来源快照，**不改**；源 Issue 的 status / revision 不变
  （移走最后一个 Task 也不自动收口）。
- **事件**：`task.moved`（`from_issue_id` / `to_issue_id` / `from_phase_id` /
  `to_phase_id` / `previous_sequence` / `sequence` / `reason` / `task_key` /
  `role_key` / `assignee` / `dropped_dependencies` / `progress_rows_rehomed` /
  `target_issue_reopened` / `revision` / `authz_action`）。
- **幂等 / 版本 / no-op**：`Idempotency-Key` 同键重放回原回执；`expected_revision`
  不符 ⇒ 409 `version_conflict`；同 Issue 同 Phase ⇒ 200 `changed=false`（不涨
  revision、不写事件）。

### 8.13 项目启用哪些全局自定义 Issue 角色（0.6.0 · 已落地，#419，迁移 066）

- **目录仍是全局的**：角色定义只有 `workflow_roles` 一份；项目**不**新增本地角色词表，
  只保存「启用哪些全局自定义角色」的选择。项目选择是**过滤器**不是授权：可用角色 =
  内置 5 角色 ∪ (自定义角色 ∩ 已选) ∩ 业务线适用范围（`business_line_key=''` 通用；
  非空只对该业务线可用）。不扩大 `business_line_key` 作用域，不改 `ROLE_ORDER` /
  `authz` / `project_members`，不新增权限档。
- **存储（迁移 066）**：`project_role_selections`（头行，一项目一行：`project_id` 主键、
  `selection_mode IN ('all','selected')` 默认 `all`、`updated_by`、`updated_at_ms`、
  `revision` 默认 1）+ `project_role_selection_items`（`(project_id, role_key)` 主键；
  只装自定义角色；`FOREIGN KEY (role_key) REFERENCES workflow_roles(key)`）+ 索引
  `idx_prsi_role`。`flow/db.py::RUNTIME_REQUIRED_TABLES` 与 `_ensure_state_integrity_schema`
  DDL 与迁移同构。**不回填**存量项目。
- **默认兼容**：没有选择头行 = 未启用选择 = 全部全局自定义角色可用（存量 / 新项目同一
  口径）；头行 `mode='all'` = 显式恢复全量；头行 `mode='selected'` = 只有 items 里的
  自定义角色可用（items 为空 = 显式一个都不用）。内置角色始终可用、不参与选择。
- **唯一读真源**：`flow/role_selection.py` —— `effective_roles` / `effective_role_keys` /
  `role_state`（`selected` / `available` / `reason`，reason ∈ `not_selected` /
  `business_line_mismatch` / `unknown_role`）、`split_transition_roles`（策略
  `allowed_roles` ∩ 项目可用角色 ∩ 业务线适用范围）、`unavailable_references`、
  `issue_roles_in_use`、`project_view`。所有读面（`GET /v1/projects/{projectId}/workflow-roles`、
  `GET /v1/issues/{issueId}/workflow`）与写路径校验（Issue 显式 `roles`、Task `role_key`、
  预设填充、策略迁移判定）都调这里，不各自拼 SQL。
- **读面**：
  - `GET /v1/projects/{projectId}/workflow-roles`（可见性同项目读，非成员 / 不存在 ⇒
    404 `project_not_found`）：`selection`（头行；无头行 ⇒ `mode: all` / `explicit: false` /
    `revision: 0`）+ `roles`（按项目过滤并标 `selected` / `available` / `reason`）+
    `unavailable_references`（策略迁移 `allowed_roles` / 角色预设 / Issue 的 `issue_roles`
    里引用了不可用角色的项；`kind` ∈ `policy_transition` / `role_preset` / `issue_role`）。
  - 全局 `GET /v1/workflow` **不变**（仍返回完整全局目录，不按项目选择过滤）。
  - `GET /v1/issues/{issueId}/workflow`：`available_transitions` 每条带 `role_states`
    （每个 allowed_role 的 `selected` / `available` / `reason`）、`effective_allowed_roles`、
    `executable`（有效角色非空 或 `allow_any_developer`）；`roles`（Issue 角色分配）逐项
    带 `selected` / `available` / `reason`；顶层新增 `unavailable_references`。迁移**照常
    显示不隐藏**（与 `available_actions` 同一真源；`available_actions` 不变）。
- **写面**：`PUT /v1/projects/{projectId}/workflow-roles/selection`（body：`mode` ∈
  `all` / `selected`、`role_keys`、`reason`）→ `flow.commands.set_project_role_selection`。
  - 权限：`workflow:manage` + `project_id`（最低 maintainer / owner，含智能体；
    `acting_as` 的生效身份与 owner 天花板原样生效）；非成员 404，developer / reporter
    403 `forbidden_role`。
  - 校验（400 `invalid_workflow_config`）：`mode` 非法（`invalid_selection_mode`）；
    `mode=all` 同时给 `role_keys`（`role_keys_not_allowed_with_mode_all`）；未知 / 已删除
    角色（`unknown_role`）；内置角色出现在 `role_keys`（`builtin_role_not_selectable`）。
  - 移除保护：要移除的自定义角色在本项目内仍有**未删除 Issue** 的 `issue_roles` 分配
    ⇒ 409 `role_in_use`（`details.in_use` 列出 `role_key` / `count` / `issue_ids` /
    `truncated`），要求先迁移或取消分配；不静默丢责任。被策略 / 预设引用**不**阻止收窄
    （读面 `unavailable_references` 显式暴露）。
  - `reason` 必填、`Idempotency-Key` 必填、`If-Match` 必填（首次写入 `rev=0`；不符 ⇒ 409
    `version_conflict`）；同值 ⇒ 200 `changed=false`（不涨 revision、不写事件）；
    变更写 `workflow.project_role_selection_changed`（`operation=set_selection`，
    before / after / revision / actor / reason / mode / role_keys / `added_role_keys` /
    `removed_role_keys`）。
- **策略 / 预设一致性**：全局策略与预设仍可引用未选中角色；有效迁移
  allowed_roles = 策略 allowed_roles ∩ 项目可用角色 ∩ 业务线适用范围。过滤后为空且
  `allow_any_developer=false` ⇒ 该迁移**不可执行**，稳定拒绝 `forbidden_role` +
  `details.reason = allowed_roles_unavailable`（带 `effective_allowed_roles: []` /
  `unavailable_roles`），不自动放宽、不静默忽略；`allow_any_developer=true` 照旧放行任意
  developer。未选中（或业务线不适用）角色的预设**不自动填充**；显式 `roles` 传入未选中
  角色 ⇒ 409 `role_not_selected_in_project`（`reason` 为 `not_selected` /
  `business_line_mismatch`）。Task 角色（`flow_tasks.role_key`）解析同样校验项目可用性
  （未选中 ⇒ 409 `role_not_selected_in_project`）。
- **全局删除**：`DELETE /v1/workflow/roles/{key}`（现有 `unassign` / `migrate` 约束不变）
  在同一事务删除所有项目选择里对该角色的引用、同步递增受影响项目选择头行 `revision`，
  并为每个受影响项目写一条 `workflow.project_role_selection_changed`
  （`operation=role_deleted_cleanup`、`deleted_role`）；`WorkflowRoleDeleteResult` 增加
  `removed_role_selections` / `affected_projects`。不留悬挂选择。
- **不做**：项目本地角色定义、多负责人、权限档、`ROLE_ORDER` 改动、Task 状态机扩展。

### 8.14 管理员状态纠错（0.7.0 · 已落地，#434 M5）

**问题**：状态迁移只往前推（`done` 是唯一终态、不允许任何迁移边），一旦状态记错
（误点确认 / 误判门禁 / 历史数据修正）就没有合法出口 —— 老办法是手工改库，没有审计、
没有权限、没有快照，也绕开了「终态不可常规迁移」的守卫。

**方案**：新增**唯一**的管理员覆盖入口，与 `reopen` 并列但语义完全不同 —— 它是**纠错**，
不是回归流程。**不加迁移、不新增表**（复用 `issues` + `domain_events`）。

- **端点**：`POST /v1/issues/{issueId}/status-corrections`（契约 `IssueStatusCorrection`）。
- **权限**：`issue:correct_status` = `maintainer` 档（与 `issue:gate_decide` 同档；`owner`
  同放行）。**没有** own / developer 条件通道 —— `developer` / `reporter` ⇒ 403
  （`forbidden_role` / `grant_missing`）。**不开放给自动化**：`ALLOWED_COMMAND_ACTIONS`
  （自动化窄表）里没有这个动作 ⇒ 合法自动化凭据也 403（`automation_principal_denied`
  / `reason=action_not_allowed`），伪造的 `automation:` 凭据 ⇒ `grant_missing`。
- **守卫**：`reason` 必填（缺 ⇒ 400 `reason_required`）；`target_status` 必须是项目当前
  有效状态目录里的 key（内置 8 个状态（不含 `archived`，0.8.2 · #540 起含 `assigned`）+
  未软删自定义状态；`deleted_at_ms` 非空的不算）⇒ 否则 400 `invalid_status`（`allowed` 列出当前目录）。`archived` 不是状态
  目录项、永远不是纠错目标 —— 归档 / 出归档走既有 archive / reopen 语义。
- **幂等 / 乐观锁**：目标 == 当前状态 ⇒ 200 `changed=false`：不写库、不写事件、不前进快照、
  不涨 `revision`。否则同一 UPDATE 里 `status = target`、`reopen_count = reopen_count + 1`
  （写谓词带 `AND status = <旧状态>`）、`revision = revision + 1`；`If-Match` 过期 ⇒ 409
  `version_conflict`；`Idempotency-Key` 重放 ⇒ 只落一条事件。
- **快照**：状态真变化 ⇒ 交付快照前进 `cycle:N -> cycle:N+1`。旧 `skipped` / `pass` 结论
  仍留在 `issue_gate_results`（只追加），但它们绑的是旧快照 ⇒ 不套到新状态上；纠错到
  `resolved` 后照常走 Review → QA → 完成确认（新快照是干净的）。
- **不动的东西**：不写 `issue_gate_results`、不伪造 `pass` / `rework`、不自动补
  `reviewer_uid` / `qa_uid` / `verifier_uid`、不改写 Task / Flow / 版本；不清空也不回填
  `resolved_at_ms` / `verified_at_ms`（历史是历史）。离开归档时清 `archived_at`，
  `archived_from_status` / `archive_reason` / `archived_by` 保留。
- **审计**：只追加一条 `domain_events`（`action = issue.status_corrected`，`before_rev` /
  `after_rev` 带版本），payload 固定字段：`from_status` / `to_status` / `reason` /
  `evidence_ref` / `corrected_by` / `authz_action` / `previous_revision` / `revision` /
  `reopen_count_before` / `reopen_count_after` / `snapshot_before` / `snapshot_after` /
  `correction: true`。同时写一条同源结构化应用日志（logger `shepherd.flow.lifecycle_actions`，
  `issue.status_corrected <json>`），供运维检索。
- **不改的东西**：`transitions/reopen` 对 `done` 仍 409 `already_terminal`（#436 守卫原样）；
  不新增迁移文件；`available_actions` 清单不变（纠错是管理员动作，不是状态级可选项）。
- **与自定义字段的关系（0.7.1 · #260）**：状态纠错**不**被自定义字段 `required_at` 阻断（§3.6）；
  `reason` 与 `from_status` / `to_status` 原样留痕，可另附一条非阻断的 `missing_fields`
  记录（只记不拦）。纠错后的新迁移仍按正常 effect 守卫。
- **写入者登记**：`lifecycle_actions.correct_status` 已登记进
  `tests/test_flow_reopen_guard.py::ISSUE_STATUS_WRITERS`（带守卫四条理由）。
- **与 late verdict 的边界（0.8.3 · #434）**：`status-corrections` 是**改状态**
  （`reopen_count + 1`、快照前进，旧结论不套到新状态）；late verdict（§8.18）**不改状态**、
  只对当前 `done` 快照补一条 `verdict_origin='late'` 的 `pass` 结论。两者可级联使用
  （先纠错到 `resolved` 走正常门禁 / 或对 `done` 补记），但绝不互相替代；
  `archived` 不接受 late verdict（历史冻结，要补先纠错出归档）。

### 8.15 策略克隆与存量 Issue 重绑（0.8.2 · #511 设计基线）

**问题**：0.6.0 起策略矩阵是数据（`workflow_policies` / `workflow_transitions`），但只有
「从零写」一条入口，且 `issues.workflow_policy_key` 只在**创建时**被咨询一次 —— 加了 /
改绑定的项目，存量 Issue 永远留在 `default`，没有任何 API / CLI 能改这一列。

**方案**（完整决策与判定表见 [workflow-policy-clone-rebind.md](workflow-policy-clone-rebind.md)）：

- **克隆** `POST /v1/workflow/policies/{policyKey}/clone`（`{policyKey}` = 源，`default`
  合法）：body 只给 `{policy_key, name, reason}`；忠实拷贝 `initial_status` 与全部迁移边
  （含 `allowed_roles` / `allow_any_developer` / `require_reason`，`transition_key` 照抄），
  新行 `builtin=0` / `revision=1`；不拷 `revision`、不拷绑定 / Issue / 角色预设。源用同一支
  `_validate_policy_payload` 复核（坏源 ⇒ 400，不洗坏配置）。`If-Match: rev=0`；重复 key
  ⇒ 409 `version_conflict` / `duplicate_key`；`default` 保留 ⇒ 400 `builtin_policy_immutable`；
  审计复用 `workflow.policy_changed`（`operation="clone"` + `cloned_from` +
  `cloned_from_revision`），不新增 action 名。
- **重绑** `POST /v1/workflow/policies/{policyKey}/rebind-issues`（`{policyKey}` = 目标）：
  选择器二选一 —— `issue_ids`（1..500、不重复、可跨项目）或 `project_id + from_policy_key`
  （+ 可选 `status[]` / `issue_type` / `business_line_key`）；混用 / 缺项 / 空数组 / 超限 ⇒
  400 `invalid_argument`。可迁判据只有一条：**当前状态 ∈ 目标策略可达节点集**（与
  `validate_reachability` 同一支 `reachable_statuses`），不查门禁 / 角色 / assignee。
  `archived` / `already_on_target_policy` / `status_not_in_target_policy` ⇒ **跳过并报告**
  （200，`skipped[]`）；id 不存在 / 权限不足 / 目标策略缺失或坏 / 头或选择器非法 ⇒ **整批
  拒绝、零写入**。整批单事务 + 行级 `revision` CAS；只改 `workflow_policy_key` + `revision`
  + `updated_at`，状态 / 角色 / assignee / 归档列一字不动。`dry_run` 走同一段代码、**不登记
  幂等**。`If-Match` = 目标策略 revision。
- **权限**：克隆沿用全局 `workflow:manage` 口径；重绑**逐项目** `workflow:manage`
  （显式名单跨项目时每个 project 各判一次，任一不足 ⇒ 403、零写入）—— 全局配置的「任意项目
  maintainer」不能用来改别的项目的 Issue。
- **审计**：每被改 Issue 一条 `issue.workflow_policy_changed`（`resource_type=issue`，
  payload 带 `from_policy_key` / `to_policy_key` / `status` / `reason` / `actor`）；不写批级
  事件，按 `request_id` / `idempotency_key` 分组即一批；`applied == 0` / `dry_run` 不写事件。
- **读面**：`GET /v1/issues/{issueId}/workflow` 与 Issue / 项目事件流自动反映新策略；绑定读面
  新增派生**漂移块** `existing_issues{matched, on_policy, on_other_policy, by_policy}`
  （`PUT` 与 `GET /v1/projects/{projectId}/workflow-bindings` 每行同形、不落库），解析唯一
  真源抽出 `workflow_config.resolve_binding_row()`。
- **零迁移、零新配置键、零新依赖**：复用 062 已有的表与 `domain_events` / 幂等表；绑定变更
  **不**自动重绑（重绑是显式动作 + 审计）；旧库缺表走 `_precondition` 结构化失败。
- **与 #510 的边界**：本设计不触碰 gate decider（`require_deciders` / `authorize_decider` /
  `role_assignee`），不在策略 schema 上预留门禁字段；重绑不补 `reviewer_uid` / `qa_uid`、
  不重跑门禁。（0.8.3 起 #510 的 M1 已另行落地 `gate_deciders`：迁移 074，克隆随之逐字
  拷贝该策略字段；重绑判据仍纯结构 —— 见 §8.17 与
  [workflow-policy-clone-rebind.md](workflow-policy-clone-rebind.md) §七「0.8.3 更新」。）
- **落地状态**：已落地（0.8.2）：M1 克隆（`POST …/policies/{policyKey}/clone`、CLI
  `shepherd workflow policy clone`）与 M2 重绑（`POST …/policies/{policyKey}/rebind-issues`、
  CLI `shepherd workflow policy rebind-issues`、绑定漂移块 `existing_issues`）；契约操作数
  `196 → 197 → 198 → 199`，同步点见设计文档 §8.3。

### 8.16 Issue 层 `assigned` 投影（0.8.2 · #540 已落地，迁移 073）

**问题**：Task 层 0.8.1 起有四态（`open` / `assigned` / `in_progress` / `resolved`，见 §8.9），
但 Issue 层 `status` 不随任务动 —— 一个「有已指派任务、没人开工」的 Issue 仍是 `open`，
列表 / 看板读不出「有主未开工」。（设计全文见
[issue-assigned-and-request-audit.md](issue-assigned-and-request-audit.md) §一。）

**状态与策略**：

- 迁移 `073_issue_assigned_status.sql` 把 `assigned` 落为第 8 个内置状态
  （`workflow_statuses`，`builtin=1`、`category='todo'`、`semantic='assigned'`）；
  默认策略 `default` 新增两条**人迁移**边 `start_assigned`（`assigned -> in_progress`，
  `effect=start`）与 `resolve_assigned`（`assigned -> resolved`，`effect=resolve`），
  角色都是 `handler`。**没有** `open -> assigned` 人工边 —— `assigned` 不是人推出来的。
- **唯一写手**：`flow/commands.py::_project_issue_status`（已登记
  `tests/test_flow_reopen_guard.py::ISSUE_STATUS_WRITERS`）。聚合口径
  `in_progress > assigned（assignee 非空）> open`；只对 `open` / `assigned` /
  `in_progress` 生效（`resolved` / `reviewed` / `accepted` / `done` / `reopen` /
  `archived` 一律不动）；`in_progress` 的降级只在「放回待领」类触发
  （`release_claim` / 租约过期 / `revoke` / `cancel_task` / `refuse_task` / `move_task`
  源侧）发生。写库自带 `AND status = ? AND revision = ?` + `revision + 1`，0 行静默返回
  （投影不是用户请求，不抛 409）。
- **触发点**：`create_issue`（生来按聚合直接落 `assigned`）、`append_task`、`reassign`
  （含撤回）、`decline`、`dispatch`、`claim`、`release_claim`、`_expire_claims`、
  `revoke_claims`、`move_task`（源 + 目标各一次）、`cancel_task` / `refuse_task`、
  `record_task_resolved` / `_decide_acceptance`（只对 `open` / `assigned` 重算，
  **不降级** `in_progress`）。
- **不影响**：`issues.assignee`（跟进人）仍由 `assign` / `update_issue` /
  `_record_first_owner` 管，与状态解耦；`_maybe_auto_resolve_issue` 的硬判放宽为
  `in_progress | assigned`。
- **回填（迁移 073）**：`flow_tasks` 的 `open + assignee` 不一致行扶正为 `assigned`；
  Issue 只做 `open -> assigned`（有 assigned 任务的行），不猜 `in_progress`；`revision + 1`；
  重跑幂等。运行时由 `flow/db.py::_ensure_issue_assigned_status()` 自愈（`schema_flags`
  一次性标记，生产 flow.db 不跑 `MigrationRunner`），与迁移同构。
- **事件**：新 action `issue.status_projected`（payload `trigger` / `from_status` /
  `to_status` / `task_id` / `task_key`）；**不进**自动化触发器目录（0.8.2 不扩自动化面），
  但 `project_events` / `*.*` 订阅方会收到。

**读面与契约**：

- `GET /v1/issues/{issueId}` 的 `status` / `available_actions` 直接来自投影值 + 策略表；
  `GET /v1/projects/{projectId}/issues?status=assigned` 走同一 `status_filter` 等值条件，
  `?status=assigned` 只含这些 Issue、`?status=open` 不含它们。
- 状态纠错 `target_status` 的有效目录含 `assigned`（`valid_status_catalog` = 内置 8 + 未软删
  自定义）；`GET /v1/meta/status-semantics` 的 `story` 字典补 `assigned`
  （`已分配（有主，尚未开工）`），`SEMANTICS_VERSION` → `2026-12-29`；
  `GET /v1/workflow` 的内置目录与回落都是 8 态。
- 契约 `docs/contracts/api-v1.yaml`：Issue `status` 字段、Issue 列表 `status` 查询参数与
  相关任务 / 纠错端点描述已同步（无 enum、无新操作、无破坏性变更）。

**验证方式**：`tests/test_flow_commands.py::test_540_*`（投影触发点 / 负向状态）、
`tests/test_workflow_foundation.py`（8 态 / 迁移边 / 语义字典）、
`tests/test_issues_api.py` / `tests/test_api_ops_write.py`（读面过滤与纠错）、
`tests/test_flow_reopen_guard.py`（写手登记 + 反证）。

### 8.17 门禁判定人模式 `gate_deciders`（0.8.3 · #510，M1 配置面 + M2 执行面）

**问题**：门禁判定人不变式（必须显式 `reviewer_uid` / `qa_uid` 槽位、判定人与经办人必须
不同责任主体）是代码常量。小团队单人 / 智能体自评场景没有合法出口，「谁能点」（迁移
角色矩阵，已数据化）与「谁能判」（门禁判定人，写死）被拆成两层。

**方案**：把判定人不变式放进 **workflow policy**（与迁移角色矩阵同一对象），每道门禁
一个**语义字段**（不是两个正交开关）：

- `gate_deciders = {"review": {"mode": ...}, "qa": {"mode": ...}}`，`mode ∈
  {`independent`, `self_ok`}`，**默认 `independent` = 今天的行为**（显式槽位必填 + 责任
  主体必须不同）。
- `self_ok` —— **经办人可当判定人**：槽位为空时判定人兜底到当前 `issues.assignee`，并
  免除「与经办人同一责任主体」的拒绝（显式槽位仍优先；`decided_by` 永远记实际下判人；
  `owner_unknown`（身份不可证明）与项目角色门槛 `>= developer` 不变；`self_ok` 也记录
  `self_decided` 供审计）。
- 传播：`issues.workflow_policy_key` 快照的是 key 不是内容 ⇒ 改策略立刻影响该 key 的
  所有 Issue，只对**尚未判定**的门禁生效；内置 `default` 只读 ⇒ 存量用 #511 的
  clone → PATCH mode → rebind-issues。

**存储（迁移 074，只加列、零回填）**：

- `workflow_policies.review_decider_mode` / `qa_decider_mode`（`TEXT NOT NULL DEFAULT
  'independent'`）；
- `issue_gate_results.decider_source`（`slot` | `assignee_fallback`）/
  `decider_mode`（`independent` | `self_ok`）/ `self_decided`（0/1）—— 门禁结论是
  append-only 的历史真源，判定当时的模式 / 来源 / 是否同一责任主体随结论落库。
- `flow/db.py::_RUNTIME_COLUMN_DDL` 与迁移 074 逐列同序（**改一处要改两处**）。无 CHECK：
  写侧校验、读侧 fail closed。

**API 形状**：`WorkflowPolicy` 读面**恒返回** `gate_deciders`（含内置 `default`）；
`GET /v1/workflow` 的 `policies[]`、`GET /v1/issues/{id}/workflow` 的 `policy` 同形。
`POST /v1/workflow/policies` 可选 `gate_deciders`（缺省 = 全 `independent`；给了则
`review` / `qa` 都必须给）；`PATCH /v1/workflow/policies/{policyKey}` 给了就**整对象
替换**、不给保持现值、同值 200 `changed=false`（revision 不涨、不写事件、无新事件）；
`POST …/{policyKey}/clone` **逐字拷贝源**（0.8.2 #511 的「不拷门禁」口径随本迁移作废 ——
见 [workflow-policy-clone-rebind.md](workflow-policy-clone-rebind.md) §七）。
写侧仍 `workflow:manage`；**不新增权限档、不新增 HTTP 操作、不新增 CLI 动词**。

**写侧校验与错误**（无新增错误码）：

- `gate_deciders` 不是对象 / 含未知字段（例如 `decider_fallback` / `independence`）⇒ 400
  `invalid_argument`（`reason="unknown_field"` 或 `field=...`）；
- 缺 `review` / `qa` ⇒ 400 `invalid_workflow_config` /
  `reason="missing_gate_decider_mode"` + `gate_key`；
- `mode` 不在 `{independent, self_ok}`（含大小写不规范 / `any` / 空串）⇒ 400
  `invalid_workflow_config` / `reason="invalid_decider_mode"` + `gate_key` + `field`；
- 内置 `default` 的 update ⇒ 400 `builtin_policy_immutable`（既有）；策略不存在 ⇒ 404
  `workflow_not_found`（既有）。

**读侧对脏值的态度（两类）**：

- 显式读面 / 策略引擎（`status_policy.load_policy`、`GET /v1/issues/{id}/workflow`）：
  坏 mode ⇒ `PolicyError` / 409 `workflow_config_invalid`（`reason="invalid_decider_mode"`，
  fail closed，不回落更宽松默认）；**缺列 / 缺值**（老库未迁移）⇒ `independent`。
- 纯展示投影 `workflow_config.policy_view` / `gate_deciders_for_row`：缺列 / 脏值一律按
  `independent` 展示（绝不放宽）。

**判定语义（M1 不改判定；下表的执行面由 M2 落地）**：

- 有效判定人单一真源 `effective_decider(conn, row, gate)`：`issue_roles` 对应角色行（非空）
  > 旧列 `issues.reviewer_uid` / `qa_uid`（非空）> （仅 `self_ok`）`issues.assignee` > 空。
  `require_deciders` / `authorize_decider` / `role_assignee` / 读面 `gate_policy` /
  `current_responsible` 全部走它（同时关掉 `decider_of` 只读旧列与 `role_assignee` 优先
  `issue_roles` 的现有分叉）。
- `self_ok` 下 `status_policy.role_assignee("reviewer" | "qa")` 槽位为空时兜底到
  `issues.assignee`，`holds_role` 同步 ⇒ 策略里**所有**引用 `reviewer` / `qa` 的迁移
  （含 `reopen_resolved` / `reopen_reviewed`）对该策略的经办人开放（正式拍板：这是
  Issue 级 reviewer / qa 角色的整体语义，不窄化为「仅门禁 pass」）。
- `independent`（默认）下既有行为、错误码（`reviewer_uid_required` / `qa_uid_required` /
  `self_review` / `self_qa` / `owner_unknown` / `not_reviewer` / `not_qa`）逐字不变。

**兼容与验证**：老库缺列读 `independent`；旧 `issue_gate_results` 行读
`slot` / `independent` / `0`；契约操作数 #510 M1 自身不变（199；#434 M1 之后 200），只扩 schema
（`WorkflowGateDeciderPolicy` / `WorkflowGateDeciders`）。M1 验证：
`tests/test_gate_decider_modes.py`（1–13：缺省 / 显式 / 非法 mode / 缺门禁 / 未知字段 /
PATCH 修订与同值 / 内置只读 / clone 逐字拷贝 / 幂等 body 哈希 / 迁移 074 与老库自愈 /
契约 / 权限 / 脏值 fail closed）+ `tests/test_schema_baseline.py`（latest 74）+
`tests/test_migration_upgrade_window.py`（074 五列）。

**M2 执行面（0.8.3 · #510）**：

- 判定人解析单一真源 `issue_gates.effective_decider(conn, row, gate)` →
  `(uid, source)`：`issue_roles` 显式行（非空）> 旧列 `reviewer_uid` / `qa_uid`（非空）
  > （仅 `self_ok` 且 `assignee` 非空）`assignee` + `assignee_fallback` > `("", "none")`。
  `require_deciders`（空 ⇒ `*_uid_required`，details 带 `decider_mode` /
  `assignee_present`）、`authorize_decider`（返回 `{decider, decider_source,
  decider_mode, self_decided}`）、`gate_plan` / `_projection_from_plan` /
  `batch_gate_projections` / `current_responsible_from` 全部走它；
  `gate_plan[gate]` 与 `IssueDetail.gate_policy[gate]` 每项带
  `decider_uid`（有效）/ `decider_source`（`slot` | `assignee_fallback` | `none`）/
  `decider_mode`；`IssueDetail.reviewer_uid` / `qa_uid` 顶层仍是显式槽位原文。
- `status_policy.role_assignee` / `holds_role`（`reviewer` / `qa`）：显式槽位为空且该
  Issue 所绑策略对应门禁 `self_ok` ⇒ 兜底到 `issues.assignee`（`handler` / `owner` /
  `pm` / 自定义角色不参与；兜底只发生在解析时，不落库）。`evaluate_transition` /
  `decide_developer` 新增关键字参数 `policy=None`（已加载策略透传，不再重复加载；
  签名向后兼容）。策略里所有 `allowed_roles` 含 `reviewer` / `qa` 的迁移（含
  `reopen_resolved` / `reopen_reviewed`）在 `self_ok` 下对该 Issue 的经办人开放。
- `authorize_decider` 的 `self_ok`：跳过 `self_review` / `self_qa` 拒绝，但**显式**
  解析双方 `owner_uid`（`authz.owner_uid_of`，不调 `acceptance_independence`，避免
  「同 uid」在查 owner 前就返回 `SELF_ACCEPTANCE_DENIED` 掩盖 `owner_unknown`）——
  任一方解析不出 ⇒ `owner_unknown`（与 `independent` 同判）；都解析得出 ⇒
  `self_decided = (decider == assignee) or (assignee_owner == decider_owner)`。
  项目角色门槛（`>= developer`）、maintainer 旁路、`decided_by` 记实际下判人、
  完成确认（`verifier`）独立性全部不变。
- 审计三字段：`append_result` 新增关键字 `decider_source` / `decider_mode` /
  `self_decided`（默认 `slot` / `independent` / `0`，老调用点不破）；`_results_item` /
  `results_for` 读回（老行默认值）；门禁判定回执、`issue.review_passed` /
  `issue.review_rework` / `issue.qa_passed` / `issue.qa_rework` 与 `issue.reviewed` /
  `issue.accepted` 事件 payload 带同名字段。
- 批量读面 `_batch_gate_inputs` 整批 4 条 `IN` SQL（项目开关 / 门禁结论 / 策略模式 /
  `issue_roles` 角色行），按 `policy_key` 缓存模式，不逐行 `load_policy`。
- 脏策略值：判定路径（`decider_mode_for_row` / `decider_modes_for_row`）容错读按
  `independent` 处理（绝不放宽成 `self_ok`）；显式读面（`GET /v1/issues/{id}/workflow`）
  仍 fail closed（409 `workflow_config_invalid`）。
- M2 验证：`tests/test_gate_decider_modes.py`（14–36：默认回归 / `self_ok` 兜底与
  显式槽位 / `owner_unknown` 两模式 / 对称性 / `role_assignee` / `holds_role` /
  迁移外溢面 / 读面 `gate_policy` / `current_responsible` / 批量读面 / 结论历史 /
  skip 路径 / 中途改策略 / min-role 与 maintainer 旁路 / 完成确认边界 / 改派 /
  事务与幂等 / 全量回归）。

### 8.18 done Issue 事后门禁 verdict 补记（0.8.3 · #434：M1 写入面 + M2 读面）

**问题**：`done` 是唯一终态（§3.2），门禁结论的唯一写入口 `gate_decision` 同时绑定
「状态迁移」与「判定」—— `done` 上没有迁移边，所以「现在想对已 done 的交付做一次真实
门禁判定」无处可落。两条既有路径都不对口径：`record_skips` 是策略事实不是判定；
`status-corrections`（§8.14）`reopen_count + 1` 会把快照推走、旧结论失效（那是「重跑」
不是「对原快照补记」）。「开关事后打开不追溯」本身是对的，但缺一条**显式判定**通道。

**拍板（复核修订后）**：

- 新增专用端点 `POST /v1/issues/{issueId}/gates/{gateKey}/late-verdicts`（操作
  `record_late_gate_verdict`，契约操作数 **199 → 200**）。不复用 `/review` `/qa`
  （状态迁移入口），不塞进 `status-corrections`（状态纠错），不开放 `done -> reopen` 边。
- **provenance 是显式列（A'）**：迁移 **075** 给 `issue_gate_results` 增
  `verdict_origin TEXT NOT NULL DEFAULT 'gate'`（合法 `gate | late`；旧行默认 `gate`
  = 真实门禁结论）。`flow/db.py::_RUNTIME_COLUMN_DDL` 逐列同序（改一处要改两处）。
  正常门禁判定与 `record_skips` 保持 `gate`；本端点写 `late`。raw consumer 可以直接
  `WHERE decision='pass' AND verdict_origin='gate'` 过滤补记，不必解析 `evidence_json`。
  `evidence.late_verdict` 仍由服务端注入作审计补充，但**不是** provenance 判定依据
  （客户端自带该键 ⇒ 400 `reason=reserved_evidence_key`）。
- **`reason` 与 `evidence` 均必填非空**（复核 P1）：空口盖章的补记不成立。
  `evidence` 缺 / 空 ⇒ 400 `invalid_argument`（`field=evidence` /
  `reason=evidence_required`）；`reason` 缺 ⇒ 400 `reason_required`。
- **只允许 `decision=pass`**：`rework` 语义是打回执行（`reopen` + 快照前进），
  在 `done` 上落 `rework` 自相矛盾；`skipped` 只由策略跳过写。
- **准入**（全部满足）：`status = done` 且未归档（`archived` 历史冻结 ⇒ 409
  `invalid_transition`，`required_status: ["done"]`）；该门禁**配置层**生效
  （`configured_required`：`require`，或 `inherit` + 项目开关开；**忽略** skipped 历史
  覆盖）；`qa` 在 review 当前配置层生效时要求当前快照 review 已 `pass`（否则 409
  `review_not_passed`）。
- **已有 `skipped` 允许追加 `pass`**：不改写、不删除 skipped 行（append-only 触发器
  保持）；`current_decision` 取当前快照最新一行 ⇒ 读面投影 `decision=pass`
  （`late=true` / `previous_decision=skipped` 的读面派生字段见本节末「读面（M2）」）。
  「开关事后打开
  不追溯」仍成立：只有持判定权的人**显式**提交才产生新结论。
- **权限与 `gate_decision` 对称**：`maintainer` / `owner` 走 `issue:gate_decide`；
  `developer` 仅在是当前判定人槽位时走 `issue:review_own` / `issue:qa_own`（策略引擎
  `decide_developer(union_on_missing=True)` 按 `review_pass` / `qa_pass` 的角色并集判，
  坏策略 fail closed `workflow_config_invalid`）；有效判定人走 `effective_decider`
  （#510 M2，`issue_roles` > 旧列 > `self_ok` 经办人兜底 > 空）；槽位存在性
  （`reviewer_uid_required` / `qa_uid_required`）、owner 级独立性（`self_review` /
  `self_qa` / `owner_unknown`）、`maintainer` 旁路（`decided_by` 记实际下判人）全部
  沿用；自动化主体 403。**零新权限档、零新授权动作、零新错误码**。
- **落库**（同事务）：`revision + 1` CAS（`UPDATE issues SET revision = revision + 1 … WHERE
  id = ? AND revision = ? AND status = 'done'`，0 行 ⇒ 409 `version_conflict`）+
  `append_result(decision=pass, decided_by=decider, verdict_origin='late',
  created_at_ms=now, snapshot_ref=当前快照, evidence=注入 late_verdict 标记, decider_*
  三列同 #510)` + 一条 `issue.gate_verdict_backfilled`。**不**改 `status` /
  `reopen_count` / 快照 / `resolved_at_ms` / `verified_at_ms` / 槽位；
  **不**写 `issue.reviewed` / `issue.accepted` / `issue.done`；不进自动化触发目录。
- **幂等**：`Idempotency-Key` 账本（body 含 issue / gate / decision / reason / evidence）
  + 自然幂等（当前快照最新已 `pass` ⇒ 200 `changed=false`：零写入、零事件、不涨
  revision、返回既有 `gate_result_id`）；`If-Match` / `expected_revision` 冲突 ⇒ 409。
- **不新增 CLI 动词**（与 `review` / `qa` / `gate-policy` 一致：门禁判定只有 HTTP 面）。

**审计事件 `issue.gate_verdict_backfilled`**（`resource_type=issue`）payload 固定字段：
`gate_key` / `decision` / `decided_by` / `authz_action` / `snapshot_ref` / `reason` /
`evidence_ref`（落库 evidence JSON 文本）/ `gate_result_id` / `previous_decision`
（`skipped` | `none`）/ `late_verdict: true` / `status` / `policy`（`{policy, source,
configured_required}`）/ `revision` / `previous_revision` / `decider_source` /
`decider_mode` / `self_decided` / `verdict_origin`；并写一条同源结构化应用日志
`issue.gate_verdict_backfilled {json}`（logger `shepherd.flow.lifecycle_actions`）。

**错误码（全部既有，零新增）**：400 `invalid_argument`（gateKey / decision 非 pass /
未知 body 字段 / evidence 缺或保留键 / PR 引用形状 / 超长）、400 `reason_required`；
403 `forbidden_role` / `not_reviewer` / `not_qa` / `self_review` / `self_qa` /
`owner_unknown` / `automation_principal_denied`；404 `story_not_found`；409
`invalid_transition`（非 done / 已归档 / 门禁配置层未生效）/ `review_not_passed` /
`reviewer_uid_required` / `qa_uid_required` / `version_conflict` /
`workflow_config_invalid`。

**边界**：`release_version` 与归档判据**不读** `issue_gate_results` ⇒ 补记不解除
`version_release_blocked`、不改 `release_snapshot_json`、不影响归档；`#406` 的
`confirm_done` 责任身份分支（`cross_gate`）原样保留；`#436` 终态守卫不变
（`transitions/reopen` 对 `done` 仍 `already_terminal`）；本入口**不写** `issues.status`
⇒ `ISSUE_STATUS_WRITERS` 不新增条目。

**验证（M1）**：`tests/test_gate_late_verdict.py`（S2 缺结论补记 / S1 skipped 上补记 /
开关不追溯回归 / 门禁未生效 / 状态准入 / decision 与 evidence 形状 / 顺序门禁 / 权限
对称 / 槽位与独立性 / 策略矩阵 / 事务与失败零写入 / 幂等与 `If-Match` / #436 终态 /
M5 边界 / #406 cross_gate / #510 `self_ok` 联调 / 版本发布与归档 / 契约与身份目录 200 /
审计载荷与结构化日志）＋ `tests/test_api_identity_directory.py` 与
`tests/test_gate_decider_modes.py` 的契约操作数断言更新为 200；迁移 075 与
`tests/test_schema_baseline.py` / `tests/test_migration_upgrade_window.py` 同步。

**读面（M2 · 0.8.3 · 已落地）** —— 只加派生字段，**无新 DB 列**，既有字段语义一字不变：

- `gate_policy[gate].configured_required`：**配置层**是否生效（`require`，或 `inherit` + 项目
  开关；不看 skipped 历史覆盖）。`required` 仍含覆盖 —— 当前快照已有 `skipped` 时
  `required=false` 而 `configured_required` 仍可 `true`（两者并列，命名自解释）。
- `issue_gates[gate]`：`late`（当前快照最新结论是事后补记 —— **只认 `verdict_origin` 列**，
  不解析 `evidence_json`）/ `late_previous_decision`（补记前该快照上该门禁的结论
  `skipped` | `none` | `""`；非 late 行 / 老行 / 缺标记 ⇒ `""`）/ `missing_verdict`
  （`status=done` 且未归档 + `configured_required` + 当前快照无任何结论 —— 用来发现
  「门禁事后开启但还没人补判」的缺口；`skipped` 算已有结论，所以 S1 补记前不标）。
- `GET /v1/issues/{issueId}/gates/{gateKey}/decisions` 每项：`verdict_origin`（M1）+
  `late` / `late_previous_decision`（M2）；老行缺列 / 缺标记读回 `gate` / `false` / `""`。
- 单条读面（`gate_projection`）与列表批读面（`batch_gate_projections`）**同一投影函数**
  （`_projection_from_plan`）⇒ 两条路径逐字段同值；`_results_item` 一个解析器供决策历史与
  当前结论共用。
- 既有字段 `required / source / policy / skipped / decider_uid / decision / decided_by /
  reason / evidence / history` 语义不变；不加列表过滤参数（筛选由调用方按派生字段做，
  等价 raw 断言：`issue_gate_results WHERE decision='pass' AND verdict_origin='gate'`
  即「不经补记的真实 pass」）。

**验证（M2）**：`tests/test_gate_late_verdict.py` M2 段（读面四格 S1 / S2 · `missing_verdict`
只对 done 未归档 + 配置层生效 + 无结论成立 · 决策历史 `late` / `late_previous_decision` ·
`late` 只认 `verdict_origin` 列（伪造 evidence 标记不算数）· raw SQL 按 `verdict_origin`
过滤 · 列表批读面与单条同值 · 缺 075 列的老库读回 `gate` / `false` · 同键不同体冲突与
失败不占位 · 多门禁顺序与混合历史 · 契约操作数 200 / 请求必填 / 响应 schema / 零新错误码 ·
无新迁移文件 + `_RUNTIME_COLUMN_DDL` 只多 075 那一列 · 重复调用与失败路径不改历史）＋
回归 `test_review_qa_switches.py` / `test_issue_status_correction.py` /
`test_issue_status_responsibility.py` / `test_issue_gates.py` / `test_status_policy.py` /
`test_flow_reopen_guard.py` / `test_api_contract_conformance.py` / `test_flow_commands.py`。

## 九、验收标准

- 需求与 Bug 各自绑定独立生命周期家族；修改需求生命周期不影响 Bug。
- 修改生命周期不会改变已创建 Issue 的可用动作；新 Issue 才使用新版本。
- Flow 绑定按 issue/phase/task 作用域独立固定版本；修改 Flow 不影响在途 Issue 的状态迁移。
- 每个进入执行的 Issue 恰好一个 active 主 Flow；重复绑定返回 `primary_flow_conflict`，缺失时不能进入 `assigned` / `in_progress`。
- 主 Flow 的作用域必须是 `issue`，Sub Flow 的作用域只能是 `phase` / `task`；同一 Phase / Task 最多一个 active Sub Flow。
- 十个默认状态的迁移矩阵完整：允许的能走通，不允许的返回 `invalid_transition`。
- `open` 未分配时当前负责人是派发权归属人；没有指定时是分配能力角色。
- `assigned`、`in_progress`、`reopen` 的当前负责人是经办人。
- `resolved` 的当前负责人是下一道生效门禁的判定人（Review 生效 ⇒ Reviewer；Review 未生效而 QA 生效 ⇒ QA；都未生效 ⇒ 完成确认人）；`reviewed` 的当前负责人是 QA（QA 未生效时是完成确认人）；`accepted`、`refused` 的当前负责人是完成确认人；个人模式下 `verifier` 投影为人类 Issue owner。
- `resolved` 表示联调验收已通过、执行完成，不是“已完成”；`reviewed` 表示 Review 通过、等待 QA；`accepted` 表示 QA 通过、等待完成确认。
- `done`、`closed` 的当前负责人为空，且**不写 `archived_at`**（`done ≠ archived`）。
- 验收通过进入 `done` 时，在人类会话发一条**非审批**的完成提示（`story_card.completed_form`，每个 Issue 一次），不打开 approval、不要求归档授权、不自动归档；归档只由显式 `story_archive` 触发。
- 协作模式下 `resolved` 和 `refused` 没有完成确认人时拒绝迁移；有效策略要求 Review / QA 时缺 `reviewer_uid` / `qa_uid` 返回 `reviewer_uid_required` / `qa_uid_required`。
- 联调验收 Gate 必须有 `pass` / `rework` 结论；`rework` 必须指定返工目标，且不能推进 Issue。
- `in_progress -> resolved` 必须同时满足所有 Task 已解决、所有必需联调 Gate 已通过。
- `resolved -> done` 只能通过完成确认；联调验收 Gate 不能直接写 `done`。
- Review 生效时必须由当前 `reviewer_uid` 判 `pass` 才能进 `reviewed`；QA 生效时必须由当前 `qa_uid` 判 `pass` 才能进 `accepted`；越权判门禁返回 `not_reviewer` / `not_qa`。
- Review / QA 判 `rework`（必须带原因）或完成确认打回 ⇒ `reopen`，旧快照上的门禁 `pass` 结论全部失效；修复后必须重新按 Review → QA 顺序过门。
- 门禁被跳过时写 `decision=skipped`（含 actor / reason），状态不进入对应 pass 状态；已通过 / 已跳过的门禁不因后续关闭而撤销；策略变更只影响尚未判定的门禁。
- 首个领取该 Issue 任意 Task 的人写入 `first_owner_uid` / `first_owner_at_ms`（不可变）；Issue 无 `assignee` 时自动写 `assignee`，已有经办人不覆盖；改派不改第一责任人；不阻断其他 Task claim；First Owner 投影本身不写 Issue 状态（0.8.2 · #540 的 Issue 状态投影由同一 claim 事务里的投影写手负责，§8.16）。
- Reviewer / QA 用显式槽位 `reviewer_uid` / `qa_uid`；不引入通用 `issue_roles`，不进入 `ROLE_ORDER`，不自动授予权限。
- 个人模式下没有人类确认时不能完成；智能体不能代确认。
- 经办人不能最终完成确认自己；同一 owner 的两个智能体也不能互相完成确认。
- `done` 和 `closed` 是终态，不能被常规迁移改回。
- 拒绝必须有原因；确认关闭必须有原因；打回必须有原因。
- Task 有 `open/assigned/in_progress/resolved`；Task 不设独立验收层，返回 `task_acceptance_not_supported`。
- Issue `resolved` 前所有 Task 必须 `resolved` 或历史 `done`，且所有必需联调 Gate 已 `pass`。
- Issue 列表按 `status`、`assignee_uid`、`verifier_uid`、`include_archived` 过滤稳定。
- 历史 `done`、`archived` 不被新校验误伤。
- 管理员（`maintainer` / `owner`）可通过 `POST /v1/issues/{issueId}/status-corrections` 把任意状态（含 `done` / `archived`）纠错到有效状态目录里的任意状态：`reason` 必填、`target_status` 非法 ⇒ `invalid_status`、目标 == 当前 ⇒ `changed=false`、状态真变化 ⇒ `reopen_count + 1` + `revision + 1` + 一条 `issue.status_corrected` 事件（不动门禁结论、不动 `resolved_at_ms` / `verified_at_ms`）；`developer` / `reporter` / 自动化 ⇒ 403；`done` 上 `transitions/reopen` 仍 `already_terminal`。
- 0.7.1 · #260：自定义字段 `required_at` 在 `create` / `start` / `resolve` / `confirm` 四个 effect 点生效（绑定 effect，不绑状态名），失败 `400 field_required` + `details.missing_fields` 且同事务回滚；历史数据不追溯；管理员状态纠错不被阻断；归档 / `reopen` 不做检查，`reopen` 后的新迁移仍按 effect 守卫；其它 effect（`normal` / `review_pass` / `qa_pass` / `reopen`）不上报 `required_at`（§3.6）。
- done Issue 事后门禁判定（0.8.3 · #434，§8.18）：`POST /v1/issues/{issueId}/gates/{gateKey}/late-verdicts` 只对未归档的 `done` 快照补一条 `decision=pass`、`verdict_origin='late'` 的结论行（`reason` 与 `evidence` 必填非空、只接受 `pass`）；门禁配置层生效（`configured_required`，忽略 skipped 覆盖）且 `qa` 在 review 配置层生效时要求当前快照 review 已 `pass`；权限与 `/review` `/qa` 对称；不改状态 / `reopen_count` / 快照 / 时间戳，只 `revision + 1` + 一条 `issue.gate_verdict_backfilled`；读面加法 `gate_policy[gate].configured_required`、`issue_gates[gate].{late, late_previous_decision, missing_verdict}`（单条与列表批读面同值）、决策历史项 `verdict_origin` / `late` / `late_previous_decision`（`late` 只认 `verdict_origin` 列，老行读回 `gate` / `false` / `""`）；已有 `skipped` 可补记但不改写跳过行，开关打开本身不追溯，不是「当时已过门」，不解除版本发布守卫。

---

## 十、待确认

- **历史 `archived` 映射**：当前生产库 119 条，49 条任务全完成、65 条部分完成、5 条无任务。是先只读 `legacy_archived` 等人工分类，还是按任务完成度批量映射？本文建议前者，至少不把部分完成算成 `done`。
- **未完成工作项的人工收口**：`done` 是终态、归档是另一个显式动作（`done ≠ archived`），未完成项不能靠“归档”伪装完成。是新增 `cancelled` 状态，还是只做可见性归档、不改状态？
- **`done -> reopen`**：本文不提供常规路径；回归应新建工作项并引用原单。如果实际需要特批重开，要定义审计和权限。——**已定案（0.7.0 · #434 M5）**：不改常规路径，新增管理员**状态纠错**入口 `POST /v1/issues/{issueId}/status-corrections`（`maintainer` 档 + 强制 `reason` + 只追加 `issue.status_corrected` 审计事件，见 §8.14）；常规 `transitions/reopen` 对 `done` 仍 `already_terminal`。
- **Task 历史 `done` 的展示**：读模型显示“已收口”还是“已解决”？新流程不再写任务级 `done`。
- **`team` 的 `human_confirm` 例外**：当前设计完全不允许；如果确需例外，必须单独审批并记录，不能只改配置。
