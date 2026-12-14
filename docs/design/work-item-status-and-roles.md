# 工作项状态与角色

> 面向读者：内核贡献者、API 实现者、工作台客户端开发者
> 前置阅读：[术语表](glossary.md)、[对外接口与状态完整性](api-and-state-integrity.md)、[流程引擎](flow-engine.md)、[生命周期与执行 Flow](lifecycle-and-execution-flow.md)

> 状态：proposed（2026-11-28）。本文的八个状态是默认生命周期版本的一个状态 schema，不是全局固定枚举；需求、Bug 是两个生命周期家族，任务状态属于 Task 生命周期，具体定义与版本规则见 [生命周期与执行 Flow](lifecycle-and-execution-flow.md)。

状态是工作项唯一的分类。内核只提供基础状态、角色和迁移规则；「我的待办」「待完成确认」这类视图由使用方按状态和角色自行组合，内核不再定义个人队列分类。

---

## 一、边界

### 1.1 工作项与任务

- **Issue（工作项）** 是对外容器，`type` 为 `story` 或 `bug`。
- **Task（任务）** 是执行单元，挂在 Phase 下，有独立的领取、执行和完成状态。
- **Integration acceptance（联调验收）** 是 Flow 里的执行门禁，不是独立任务。它检查多个 Task / 多个角色的产出能否协同工作；可以 `pass` 或 `rework`，不改变 Issue 状态。
- **Completion confirmation（完成确认）** 是工作项从 `resolved` 到 `done` 或 `reopen` 的生命周期迁移，是一次最终判定；交付记录、联调验收结论和完成确认记录都是证据，不进入任务列表。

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

**Flow 角色不是生命周期角色。** 联调验收人（Integrator）、原画、模型、动作、特效、策划、程序、UI、QA 等，都是 Flow 步骤的 `assignee_role`，不是 Issue 生命周期角色。Integrator 可以 `pass` / `rework` 联调 Gate，但不能把 Issue 写成 `done`；最终完成确认只属于 Verifier / 人类 owner。

---

## 三、状态

以下八个状态是 `story-default` 和 `bug-default` 两个生命周期家族的默认状态 schema。两份定义目前内容相同，但分别版本化、分别编辑；需求以后可以加「待评审」，Bug 可以加「待复现」，互不影响。

### 3.0 状态来自生命周期版本

- `issues.status` 存状态的 `state_key`，状态的中文名、顺序、颜色、责任角色都从 `lifecycle_states` 读取。
- 允许的动作从 `lifecycle_transitions` 读取，不在代码里写 `if status == "resolved"`。
- 当前负责人从 `lifecycle_states.responsibility_role` 派生，不按状态名硬编码。
- 已创建的工作项固定在其 `lifecycle_version_id`；编辑生命周期不会改变在途工作项的可用动作。

### 3.0.1 主 Flow 与子 Flow

- 每个进入执行的 Issue **恰好一个** active 主 Flow：`binding_role=primary`、`scope_kind=issue`。主 Flow 负责生成初始 Phase / Task 切分，是执行阶段划分的唯一来源。
- 一个 Issue 可以有 0..n 个 Sub Flow：`binding_role=sub`、`scope_kind=phase|task`；只负责该阶段/任务内部的做法，不改变 Issue 生命周期，也不改变主 Flow 已切好的阶段边界。
- 每个 Phase / Task 作用域最多一个 active Sub Flow；不要用多个 Sub Flow 抢同一个作用域。
- 业务线只提供候选集与默认值，最终必须收敛到一个主 Flow；`flow-selector` 多命中时由人选择，不自动并绑多个主 Flow。
- 允许先创建未绑定主 Flow 的裸 Issue，但它只能停留在 `open`；进入 `assigned` / `in_progress` 前必须绑定主 Flow，否则返回 `primary_flow_required`。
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
  - 离开：所有必需 Task `resolved`、所有必需联调 Gate `pass` 后，提交完成确认进入 `resolved`；判定无需处理进入 `refused`。
- **`resolved` 已解决（待完成确认）**：执行完成、联调验收通过，等待完成确认。
  - 当前负责人：完成确认人（Verifier）。
  - 进入：从 `in_progress` 提交解决；必须满足所有 Task 已解决、联调 Gate 已通过；协作模式还必须指定独立完成确认人。
  - 离开：完成确认通过进入 `done`；完成确认发现问题进入 `reopen`。
- **`done` 已完成**：完成确认通过。
  - 当前负责人：无。
  - 进入：从 `resolved` 完成确认通过。
  - 离开：终态。后续发现回归时新建工作项，或另行走特批重开；本版本不提供 `done -> reopen` 的常规路径。
- **`reopen` 重新打开**：完成确认发现问题，打回经办人。
  - 当前负责人：经办人。
  - 进入：从 `resolved` 完成确认不通过；或从 `refused` 完成确认人不同意拒绝结论。
  - 离开：经办人重新开始进入 `in_progress`。
- **`refused` 已拒绝**：经办人执行后判定不需要处理、不是问题或无法复现，等待完成确认人确认。
  - 当前负责人：完成确认人（Verifier）。
  - 进入：从 `assigned` 或 `in_progress` 由经办人提交拒绝；必须填写拒绝原因，并指定完成确认人。
  - 离开：完成确认人确认拒绝成立进入 `closed`；不同意进入 `reopen`。
- **`closed` 已关闭**：拒绝结论被确认，确认确实不需要处理。
  - 当前负责人：无。
  - 进入：从 `refused` 由完成确认人确认。
  - 离开：终态。

### 3.1 现有 `archived` 与归档

`archived` 是历史兼容状态，不再作为新生命周期版本的状态。目标模型把归档拆成终态的时间标记：

- `issues.archived_at`：进入终态时自动写；人工提前收口也写。
- `issues.archive_reason`、`archived_by`：记录谁、为什么。
- `lifecycle_states.archive_on_enter`：该状态是否自动归档。
- 默认列表过滤 `archived_at IS NULL`；需要历史时显式 `include_archived=true`。

协作模式下，`done`（完成确认通过）和 `closed`（拒绝确认）进入时自动归档；个人模式下，Issue owner（人类）确认 `done` / `closed` 时自动归档。终态自动归档不再二次要求 archive token；人工提前收口仍走门禁。

迁移时保留现有 `status='archived'` 行，回填 `archived_at` 并标记 `legacy_archived`；不直接猜它是 `done` 还是 `closed`。当前生产库 119 条归档中，49 条所有任务完成、65 条部分完成、5 条没有任务，必须按证据分批映射。

### 3.2 状态迁移

允许的迁移：

- `open -> assigned`：分配经办人。
- `assigned -> in_progress`：经办人开始。
- `assigned -> open`：撤回分配或经办人拒绝接单。
- `assigned -> refused`：经办人判定无需处理。
- `in_progress -> resolved`：所有必需 Task `resolved`、联调 Gate `pass` 后，提交完成确认。
- `in_progress -> refused`：经办人判定无需处理。
- `resolved -> done`：完成确认通过。
- `resolved -> reopen`：完成确认发现问题。
- `reopen -> in_progress`：经办人重新开始。
- `refused -> closed`：完成确认人确认拒绝成立。
- `refused -> reopen`：完成确认人不同意拒绝结论。

不允许的迁移：

- `done -> reopen` 常规路径。回归应新建工作项，避免已完成记录被反复改写。
- `closed -> *`。关闭是终态；需要重新处理时新建工作项，并引用原工作项。
- 跳过 `resolved` 直接从 `in_progress` 到 `done`。
- 跳过 `refused` 直接从 `in_progress` 到 `closed`。
- 由经办人自己把 `resolved` 推到 `done`，或自己把 `refused` 推到 `closed`。

### 3.3 一个 bug 的完整走查

以下按协作模式走查；个人模式没有独立完成确认人，由人类 Issue owner 在 `resolved -> done` 和 `refused -> closed` 处确认。

- 刚报：`open` 待开始，没有经办人；当前负责人是派发权归属人，没有指定时是分配能力角色。
- 分配：`assigned` 已分配，经办人是开发；当前负责人变成经办人。
- 开始：`in_progress` 进行中；当前负责人仍是经办人。
- 解决：开发完成、联调/回归 Gate 通过，`resolved` 已解决；协作模式必须指定完成确认人，当前负责人变成完成确认人。
- 完成确认通过：`done` 已完成；当前负责人为空，同时写 `archived_at`。
- 完成确认打回：`reopen` 重新打开；当前负责人回到经办人。
- 开发认为不是问题：`refused` 已拒绝；当前负责人变成完成确认人。
- 完成确认人确认不需要处理：`closed` 已关闭；当前负责人为空，同时写 `archived_at`。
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
- **`resolved -> in_progress`**（打回）：必须给原因（`reason_required`），
  `reopen_count + 1`，`resolved_at_ms` 与既有事件一行不改（历史结论）。
- **归档 = 收纳，不代表完成**：`archive_issue` **不写** `done`，只写
  `archived_from_status` / `archive_reason` / `archived_by`。`done` 可自动归档；
  其它状态（含 `resolved`）提前归档**必须人类授权**（`human_authorization_required`），
  原因可选但给了永久留痕。归档前会跑一次与完成相同的就绪判定
  （Task + 联调 Gate）并把结果如实记进事件 —— 它是**说明**，不是完成凭据。
  `closed` 当前**不可达**（无 refuse/close 写入口），0.1.4 起不再进
  `TERMINAL_STATUSES` / `AUTO_ARCHIVE_STATUSES`；`STATUS_CLOSED` 仅作 deprecated 常量保留一版。
- **历史归档行**：`archived_from_status` 为空 ⇒ 读面 `legacy_archived=true`，
  状态原值保留，**不**静默算成 `done`。

相关错误码：`verifier_required` / `not_verifier` / `self_acceptance` /
`human_confirmation_required` / `human_owner_required` / `reason_required` /
`already_terminal` / `invalid_transition` / `human_authorization_required` / `owner_unknown`。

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
- `resolved`、`refused`：`user`，role 为 `verifier`；这里的 verifier 是完成确认人，不是联调验收人。个人模式下 `verifier` 投影为 `human_owner`，确认人固定为 Issue owner。
- `done`、`closed`：`none`。
- 历史 `archived`：`none`，标记 `legacy_archived`。

`kind=role` 不返回具体候选人列表，避免泄露项目成员名单。

---

## 五、读取面

内核不提供个人队列分类，也不提供 `/v1/me/work-items`。使用方按基础状态和角色自行组合视图。

提供：

- `GET /v1/lifecycles?type=bug&project_id=...`：可用生命周期家族列表。
- `GET /v1/lifecycles/{lifecycleId}/versions/{version}`：状态、迁移、角色、完成策略。
- `GET /v1/issues/{issueId}`：返回 `status`、`status_name`、`lifecycle_version`、`flow_bindings`、`primary_flow`、`archived_at`、`roles`、`current_responsible`、`available_actions`。
- `GET /v1/projects/{projectId}/issues`：支持 `status`、`assignee_uid`、`verifier_uid`、`include_archived` 过滤。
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

旧的具体动作端点可以保留为 `transitions` 的别名；新客户端只依赖 `available_actions`。

实现现状（以上帝视角核对过的差异，以此为准）：

- `POST /v1/issues/{issueId}/flow-bindings` 的 body 只硬性要求 `flow`；`binding_role`
  默认 `primary`，主 Flow 的 `scope_kind` 省略即 `issue`。版本由服务端在**写入那一刻**
  从模板解析并落成绑定行；`flow_version` / `flow_digest` 是可选钉子，给了必须与当前
  一致（不一致 = 409），不再接受客户端自报版本。
- 换绑可以不先调 `supersede`：给 `POST .../flow-bindings` 带 `supersede_binding_id`，
  同一事务里旧行停用、新行落库。
- `transitions` 的 `actionKey` 目前有 `start` / `resolve` / `confirm` / `reopen` 四个，分派到
  `start` / `complete` / `verify` 三个既有命令，没有另写一套判定。
- `GET` 读面的 `available_actions` 是状态级清单（`action` / `to_status` /
  `requires_reason` / `requires_evidence`），不含授权结论。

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
- 个人模式：没有独立完成确认人；由 Issue owner（人类）确认 `resolved -> done` 或 `refused -> closed`。Issue owner 是智能体时直接拒绝 `human_owner_required`，不回落到项目 owner 或其他成员。
- 智能体不能代替人类做个人模式完成确认；智能体只能推进到 `resolved`、执行联调 Gate 或提交拒绝。
- 项目 `maintainer` 有完成确认能力，但不能绕过独立性；自己是经办人时仍然拒绝。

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
- `primary_flow_required`：Issue 没有 active 主 Flow，不能进入 `assigned` / `in_progress`。
- `primary_flow_conflict`：Issue 已有 active 主 Flow，又试图再绑一个主 Flow。
- `primary_flow_scope_invalid`：主 Flow 的作用域不是 `issue`，或 Flow 不具备 `bootstrap_capability=issue|any`。
- `sub_flow_scope_invalid`：Sub Flow 绑定到了 `issue` 作用域，或 Flow 不具备 Phase / Task 能力。
- `sub_flow_conflict`：同一个 Phase / Task 作用域已有 active Sub Flow。
- `flow_binding_superseded`：操作的绑定已被新版本取代。
- `task_acceptance_not_supported`：试图对 Task 做独立验收。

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

- `event_id`、`issue_id`、`role`（reporter/creator/assigner/assignee/verifier/owner）。
- `from_uid`、`to_uid`、`actor_uid`、`action`（create/assign/reassign/unassign/resolve/verify/refuse/close/reopen/backfill）。
- `reason`、`created_at_ms`。

状态迁移继续写 `domain_events`，`resource_type = issue`，`action` 使用 `issue.assigned`、`issue.started`、`issue.resolved`、`issue.done`、`issue.reopened`、`issue.refused`、`issue.closed` 等稳定名字。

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
- Task 核心状态：`open`、`assigned`、`in_progress`、`resolved`。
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

**实现进度（036 阶段 1–5 + 上线前补口 + 037 基座）**：绑定主次模型（阶段 1–3.5）、阶段图与任务依赖（阶段 3）、联调 Gate + `in_progress -> resolved` 守卫 + Task 四态（阶段 4）均已落地并在生产库副本上演练通过（计数不变、幂等、源库未写，见 [生命周期与执行 Flow](lifecycle-and-execution-flow.md) §7.1）。**上线前补口**：老的 `complete`（工具层与命令层两条入口）已统一收口到 `flow.completion.resolve_issue`，落点是 `resolved`，不再有路径新写 `done`。**037 基座**：§8.1 的增量列已随 `ensure_schema()` 幂等补列上线（老库 `ALTER TABLE`、历史行留空）；`create_issue` 在**同一事务**里读项目 `operating_mode` 并解析一次完成策略写入 `completion_policy`（`solo` ⇒ `human_confirm`、`team` ⇒ `independent`，不存 `project_default`），读模型返回 `lifecycle_version` / `completion_policy` / `verifier_uid` / 归档留痕。**未落地**：`lifecycle_*` 表族与其迁移引擎（因此 `lifecycle_version_id` 现状是空串 = 未版本化）、`resolved -> done/reopen` 完成确认（`verifier_required` / `self_acceptance` / `human_confirmation_required` 等错误码目前不可达）、归档守卫与 `legacy_archived` 标记 —— 也就是说 **策略只被快照，还没有被执行**。

---

## 九、验收标准

- 需求与 Bug 各自绑定独立生命周期家族；修改需求生命周期不影响 Bug。
- 修改生命周期不会改变已创建 Issue 的可用动作；新 Issue 才使用新版本。
- Flow 绑定按 issue/phase/task 作用域独立固定版本；修改 Flow 不影响在途 Issue 的状态迁移。
- 每个进入执行的 Issue 恰好一个 active 主 Flow；重复绑定返回 `primary_flow_conflict`，缺失时不能进入 `assigned` / `in_progress`。
- 主 Flow 的作用域必须是 `issue`，Sub Flow 的作用域只能是 `phase` / `task`；同一 Phase / Task 最多一个 active Sub Flow。
- 八个默认状态的迁移矩阵完整：允许的能走通，不允许的返回 `invalid_transition`。
- `open` 未分配时当前负责人是派发权归属人；没有指定时是分配能力角色。
- `assigned`、`in_progress`、`reopen` 的当前负责人是经办人。
- `resolved`、`refused` 的当前负责人是完成确认人；个人模式下是人类 Issue owner。
- `resolved` 表示联调验收已通过，不是“已完成”。
- `done`、`closed` 的当前负责人为空，并写入 `archived_at`。
- 协作模式下 `resolved` 和 `refused` 没有完成确认人时拒绝迁移。
- 联调验收 Gate 必须有 `pass` / `rework` 结论；`rework` 必须指定返工目标，且不能推进 Issue。
- `in_progress -> resolved` 必须同时满足所有 Task 已解决、所有必需联调 Gate 已通过。
- `resolved -> done` 只能通过完成确认；联调验收 Gate 不能直接写 `done`。
- 个人模式下没有人类确认时不能完成；智能体不能代确认。
- 经办人不能最终完成确认自己；同一 owner 的两个智能体也不能互相完成确认。
- `done` 和 `closed` 是终态，不能被常规迁移改回。
- 拒绝必须有原因；确认关闭必须有原因；打回必须有原因。
- Task 有 `open/assigned/in_progress/resolved`；Task 不设独立验收层，返回 `task_acceptance_not_supported`。
- Issue `resolved` 前所有 Task 必须 `resolved` 或历史 `done`，且所有必需联调 Gate 已 `pass`。
- Issue 列表按 `status`、`assignee_uid`、`verifier_uid`、`include_archived` 过滤稳定。
- 历史 `done`、`archived` 不被新校验误伤。

---

## 十、待确认

- **历史 `archived` 映射**：当前生产库 119 条，49 条任务全完成、65 条部分完成、5 条无任务。是先只读 `legacy_archived` 等人工分类，还是按任务完成度批量映射？本文建议前者，至少不把部分完成算成 `done`。
- **未完成工作项的人工收口**：`done` 即归档后，未完成项不能靠“归档”伪装完成。是新增 `cancelled` 状态，还是只做可见性归档、不改状态？
- **`done -> reopen`**：本文不提供常规路径；回归应新建工作项并引用原单。如果实际需要特批重开，要定义审计和权限。
- **Task 历史 `done` 的展示**：读模型显示“已收口”还是“已解决”？新流程不再写任务级 `done`。
- **`team` 的 `human_confirm` 例外**：当前设计完全不允许；如果确需例外，必须单独审批并记录，不能只改配置。
