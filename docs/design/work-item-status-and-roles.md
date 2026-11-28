# 工作项状态与角色

> 面向读者：内核贡献者、API 实现者、工作台客户端开发者
> 前置阅读：[术语表](glossary.md)、[对外接口与状态完整性](api-and-state-integrity.md)、[流程引擎](flow-engine.md)

状态是工作项唯一的分类。内核只提供基础状态、角色和迁移规则；「我的待办」「我的验收」这类视图由使用方按状态和角色自行组合，内核不再定义个人队列分类。

---

## 一、边界

### 1.1 工作项与任务

- **Issue（工作项）** 是对外容器，`type` 为 `story` 或 `bug`。
- **Task（任务）** 是执行单元，挂在 Phase 下，有独立的领取、执行和完成状态。
- **Acceptance（验收）不是独立任务**。验收是工作项从 `resolved` 到 `done` 或 `reopen` 的状态迁移，是一次判定；交付记录和验收记录只是证据，不进入任务列表。

### 1.2 任务不单独验收

- 子任务暂不安排单独验收。
- Task 由 Task 经办人直接交付；Task 完成只表示执行完成，不等于验收通过。
- Issue 的经办人是这条工作项的总负责人；多 Task 时，Task 经办人对各自任务负责，Issue 经办人对整体交付负责。
- 最终验收只发生在 Issue 级，验收人是 Issue 的角色。

---

## 二、角色

- **Reporter（报告人）**：发现问题或提出需求的人。可以是人，也可以是代用户录入的智能体。创建后不可变。
- **Creator（创建人）**：实际写入这条工作项的人。创建人与报告人可以不同。创建后不可变。
- **Assigner（分配人）**：最近一次分配动作的执行者。可以是人，也可以是被授权的智能体。随分配动作变化，历史写入角色事件。
- **Assignee（经办人）**：当前执行责任人，也是这条工作项的总负责人。同一时刻只有一个；为空表示未分配。
- **Verifier（验收人）**：最终验收责任人。同一时刻只有一个；必须独立于经办人，不能由经办人自己最终验收。
- **Owner（派发权归属）**：沿用现有 `issues.owner` 的语义，表示这条工作项由谁负责派发和收口。它不是项目 `owner`，也不是经办人。

「当前负责人」不是第六种角色，而是由状态和上述角色算出来的只读投影。

---

## 三、状态

工作项统一使用以下八个业务状态；`story` 和 `bug` 先共用同一套状态。

- **`open` 待开始**：刚创建，还没有经办人。
  - 当前负责人：派发权归属人；没有指定时，是有分配能力的项目角色。
  - 进入：创建工作项，或从 `assigned` 撤回分配。
  - 离开：分配为 `assigned`。重复/无效工作项也先分配，再由经办人拒绝、验收人确认关闭，不绕过 `refused`。
- **`assigned` 已分配**：有经办人，但还没开始。
  - 当前负责人：经办人。
  - 进入：从 `open` 分配经办人。
  - 离开：经办人开始进入 `in_progress`；撤回分配回到 `open`；经办人判定无需处理时进入 `refused`。
- **`in_progress` 进行中**：经办人已开始处理。
  - 当前负责人：经办人。
  - 进入：从 `assigned` 或 `reopen` 开始。
  - 离开：完成并自测通过进入 `resolved`；判定无需处理进入 `refused`。
- **`resolved` 已解决**：执行完成、自测通过，等待验收。
  - 当前负责人：验收人。
  - 进入：从 `in_progress` 提交解决；必须指定验收人，且验收人通过独立性检查。
  - 离开：验收通过进入 `done`；验收发现问题进入 `reopen`。
- **`done` 已验收**：验收通过。
  - 当前负责人：无。
  - 进入：从 `resolved` 验收通过。
  - 离开：终态。后续发现回归时新建工作项，或另行走特批重开；本版本不提供 `done -> reopen` 的常规路径。
- **`reopen` 重新打开**：验收发现问题，打回经办人。
  - 当前负责人：经办人。
  - 进入：从 `resolved` 验收不通过；或从 `refused` 验收人不同意拒绝结论。
  - 离开：经办人重新开始进入 `in_progress`。
- **`refused` 已拒绝**：经办人执行后判定不需要处理、不是问题或无法复现，等待验收人确认。
  - 当前负责人：验收人。
  - 进入：从 `assigned` 或 `in_progress` 由经办人提交拒绝；必须填写拒绝原因，并指定验收人。
  - 离开：验收人确认拒绝成立进入 `closed`；验收人不同意进入 `reopen`。
- **`closed` 已关闭**：拒绝结论被确认，确认确实不需要处理。
  - 当前负责人：无。
  - 进入：从 `refused` 由验收人确认。
  - 离开：终态。

### 3.1 现有 `archived`

现有实现里的 `archived` 是系统归档态，不是业务工作流状态。目标模型不再把它作为可选业务状态：已验收用 `done`，拒绝并确认用 `closed`；需要从列表隐藏的历史数据，用归档标记或查询过滤表达，不混进状态选择器。

迁移时保留现有 `archived` 行，读取时标记为 `legacy_archived`；是否把它们映射到 `done` 或 `closed` 由单独的数据清理决定，不在状态机迁移里自动改。

### 3.2 状态迁移

允许的迁移：

- `open -> assigned`：分配经办人。
- `assigned -> in_progress`：经办人开始。
- `assigned -> open`：撤回分配或经办人拒绝接单。
- `assigned -> refused`：经办人判定无需处理。
- `in_progress -> resolved`：提交解决。
- `in_progress -> refused`：经办人判定无需处理。
- `resolved -> done`：验收通过。
- `resolved -> reopen`：验收发现问题。
- `reopen -> in_progress`：经办人重新开始。
- `refused -> closed`：验收人确认拒绝成立。
- `refused -> reopen`：验收人不同意拒绝结论。

不允许的迁移：

- `done -> reopen` 常规路径。回归应新建工作项，避免已完成记录被反复改写。
- `closed -> *`。关闭是终态；需要重新处理时新建工作项，并引用原工作项。
- 跳过 `resolved` 直接从 `in_progress` 到 `done`。
- 跳过 `refused` 直接从 `in_progress` 到 `closed`。
- 由经办人自己把 `resolved` 推到 `done`，或自己把 `refused` 推到 `closed`。

### 3.3 一个 bug 的完整走查

- 刚报：`open` 待开始，没有经办人；当前负责人是派发权归属人，没有指定时是分配能力角色。
- 分配：`assigned` 已分配，经办人是开发；当前负责人变成经办人。
- 开始：`in_progress` 进行中；当前负责人仍是经办人。
- 解决：开发完成并自测通过，`resolved` 已解决；必须指定验收人，当前负责人变成验收人。
- 验收通过：`done` 已验收；当前负责人为空。
- 验收打回：`reopen` 重新打开；当前负责人回到经办人。
- 开发认为不是问题：`refused` 已拒绝；当前负责人变成验收人。
- 验收人确认不需要处理：`closed` 已关闭；当前负责人为空。
- 验收人不同意拒绝：`reopen` 重新打开；当前负责人回到经办人。

---

## 四、当前负责人

当前负责人是只读投影，不落独立表。返回形状固定为三种：

- `{"kind": "user", "uid": "...", "role": "assignee"}`：有明确的人。
- `{"kind": "role", "role": "maintainer"}`：没有人被指定，责任落在一个能力角色上。
- `{"kind": "none"}`：终态，无人负责。

派生规则：

- `open` 且 `owner` 非空：`user`，role 为 `owner`。
- `open` 且 `owner` 为空：`role`，角色为有分配能力的项目角色。
- `assigned`、`in_progress`、`reopen`：`user`，role 为 `assignee`。
- `resolved`、`refused`：`user`，role 为 `verifier`。
- `done`、`closed`：`none`。
- 历史 `archived`：`none`，标记 `legacy_archived`。

`kind=role` 不返回具体候选人列表，避免泄露项目成员名单。

---

## 五、读取面

内核不提供个人队列分类，也不提供 `/v1/me/work-items`。使用方按基础状态和角色自行组合视图。

提供：

- `GET /v1/issues/{issueId}`：返回 `status`、`roles`、`current_responsible`、`available_actions`。
- `GET /v1/projects/{projectId}/issues`：支持 `status`、`assignee_uid`、`verifier_uid` 过滤。
- `GET /v1/issues/{issueId}/events`：状态和角色变更历史。

不提供：

- 待办、待验收、已委派等语义队列。
- 队列计数、个人工作台聚合。
- 跨项目的个人视图。

这些由使用方组合；内核只保证状态、角色和过滤条件稳定。

---

## 六、写接口

写接口显式表达迁移，不用通用 `PATCH status`：

- `POST /v1/issues/{issueId}/assignments`：分配或改派，body 为 `assignee_uid`、`reason`。
- `POST /v1/issues/{issueId}/start`：经办人开始。
- `POST /v1/issues/{issueId}/resolve`：提交解决，body 可带交付/自测证据和 `verifier_uid`。
- `POST /v1/issues/{issueId}/verify`：验收，body 为 `decision`（`pass` 或 `reopen`）、`evidence`、`reason`。
- `POST /v1/issues/{issueId}/refuse`：经办人拒绝处理，body 为 `reason`、`verifier_uid`。
- `POST /v1/issues/{issueId}/close`：验收人确认拒绝，body 为 `reason`。
- `POST /v1/issues/{issueId}/reopen`：验收人打回，或验收人不同意拒绝，body 为 `reason`。

这些是目标契约；实现时按现有命令服务、幂等键和版本号约定落地，不在本文直接改 `api-v1.yaml`。

---

## 七、权限与错误码

分配能力：

- 项目 `owner`、`maintainer`。
- 或 Issue 的 `owner`（派发权归属人）。
- 或被显式授权的分配智能体。

执行能力：

- Issue 的 `assignee` 可以开始、提交解决、拒绝处理。
- Task 的 `assignee` 可以执行和交付自己的任务，但不能做 Issue 级最终验收。

验收能力：

- Issue 的 `verifier`。
- 验收人必须通过独立性检查：`verifier.uid != assignee.uid`，且 `verifier.owner_uid != assignee.owner_uid`。
- 项目 `maintainer` 有验收能力，但不能绕过独立性；自己是经办人时仍然拒绝。

错误码：

- `invalid_transition`：当前状态不允许该迁移。
- `verifier_required`：进入 `resolved` 或 `refused` 时没有验收人。
- `self_acceptance`：验收人与经办人同一责任主体。
- `not_assignee`：只有经办人能开始、提交解决或拒绝处理。
- `not_verifier`：只有验收人能验收、确认拒绝或打回。
- `reason_required`：关闭、拒绝、打回时缺少原因。
- `already_terminal`：对 `done` 或 `closed` 做常规状态迁移。
- `task_acceptance_not_supported`：试图对 Task 做独立验收。

---

## 八、数据模型

### 8.1 `issues` 增量列

- `reporter_uid TEXT NOT NULL DEFAULT ''`
- `creator_uid TEXT NOT NULL DEFAULT ''`
- `assigner_uid TEXT NOT NULL DEFAULT ''`
- `verifier_uid TEXT NOT NULL DEFAULT ''`
- `assigned_at_ms INTEGER NOT NULL DEFAULT 0`
- `resolved_at_ms INTEGER NOT NULL DEFAULT 0`
- `verified_at_ms INTEGER NOT NULL DEFAULT 0`
- `refused_at_ms INTEGER NOT NULL DEFAULT 0`
- `closed_at_ms INTEGER NOT NULL DEFAULT 0`
- `reopen_count INTEGER NOT NULL DEFAULT 0`

保留：

- `assignee` 是当前经办人的兼容投影。
- `owner` 是派发权归属。
- `status` 继续存业务状态原值。

### 8.2 事件

`issue_role_events` 只追加：

- `event_id`、`issue_id`、`role`（reporter/creator/assigner/assignee/verifier/owner）。
- `from_uid`、`to_uid`、`actor_uid`、`action`（create/assign/reassign/unassign/resolve/verify/refuse/close/reopen/backfill）。
- `reason`、`created_at_ms`。

状态迁移继续写 `domain_events`，`resource_type = issue`，`action` 使用 `issue.assigned`、`issue.started`、`issue.resolved`、`issue.done`、`issue.reopened`、`issue.refused`、`issue.closed` 等稳定名字。

### 8.3 Task

- `flow_tasks.assignee` 保留，表示任务执行人。
- Task 不新增 `verifier_uid`，也不设独立验收状态。
- Task 状态仍为 `open`、`in_progress`、`done`；Task `done` 表示执行完成，不等于 Issue 验收通过。
- Issue 进入 `resolved` 的前置条件：所有 Task `done`，且有自测/交付证据。
- Issue 的经办人是总负责人；多 Task 时，Issue 经办人负责整体交付和提交验收。

### 8.4 迁移

- 只加列、加事件表、加索引，不删除现有状态值。
- `open` 且有 `assignee` 的历史行不自动改写；doctor 报告不一致，由数据清理决定。
- 历史 `done` 不回填 `verifier_uid`；标记 `legacy_done`，不参与新验收校验，也不能走新的 `verify` 接口。
- 历史 `archived` 保留，标记 `legacy_archived`。
- 历史角色只在信息明确时回填；不明确就留空。
- 迁移幂等；`ensure_schema()` 与迁移器建同样结构；doctor 增加列和表检查。

---

## 九、验收标准

- 八个状态的迁移矩阵完整：允许的能走通，不允许的返回 `invalid_transition`。
- `open` 未分配时当前负责人是派发权归属人；没有指定时是分配能力角色。
- `assigned`、`in_progress`、`reopen` 的当前负责人是经办人。
- `resolved`、`refused` 的当前负责人是验收人。
- `done`、`closed` 的当前负责人为空。
- `resolved` 和 `refused` 没有验收人时拒绝迁移。
- 经办人不能最终验收自己；同一 owner 的两个智能体也不能互相验收。
- `done` 和 `closed` 是终态，不能被常规迁移改回。
- 拒绝必须有原因；确认关闭必须有原因；打回必须有原因。
- Task 不能单独验收，返回 `task_acceptance_not_supported`。
- Issue 列表按 `status`、`assignee_uid`、`verifier_uid` 过滤稳定。
- 历史 `done`、`archived` 不被新校验误伤。

---

## 十、待确认

- **`done` 与 `closed` 的边界**：本文按「验收通过 = done；拒绝确认 = closed」实现；如果已验收项也需要关闭动作，需要再定义 `done -> closed` 的业务含义，不能直接复用拒绝关闭。
- **重复/无效工作项**：本文要求先分配、再由经办人 `refused`、验收人 `closed`，不提供 `open -> closed` 快捷路径；如果产品需要「未分配直接判无效」，应新增独立状态或显式的 `cancel` 动作，不能复用拒绝关闭。
- **`done -> reopen`**：本文不提供常规路径；如果实际需要回归重开，需要定义是新工作项还是特批重开。
- **`archived`**：本文把它保留为系统归档态；如果要求彻底并入 `done`/`closed`，需要单独的数据迁移方案。
