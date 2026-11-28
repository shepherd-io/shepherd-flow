# 工作项角色、状态与个人队列

> 面向读者：内核贡献者、API 实现者、工作台客户端开发者
> 前置阅读：[术语表](glossary.md)、[对外接口与状态完整性](api-and-state-integrity.md)、[流程引擎](flow-engine.md)

工作项的角色回答「谁和这件事有关」，状态回答「事情走到哪一步」，当前负责人是二者组合出来的**派生视图**。个人工作台不应该靠项目列表和详情页拼装，而应该直接读这个派生视图。

---

## 一、边界

### 1.1 工作项与任务

- **Issue（工作项）** 是对外容器，`type` 为 `story` 或 `bug`。
- **Task（任务）** 是执行单元，挂在 Phase 下，有独立的领取、执行和完成状态。
- **Acceptance（验收）不是独立任务**。验收是工作项从 `resolved` 到 `done` 的状态迁移，是一次判定；交付记录和验收记录只是这次判定的证据，不进入个人队列的任务列表。

这条边界解决一个常见错位：把「待验收」做成一条 acceptance task，会让同一个工作项在执行队列和验收队列里各出现一次，且验收任务本身还要被领取、分配、完成，形成第二套状态机。对外模型只保留工作项状态和验收人角色。

### 1.2 两个角色层

- **项目角色**：`reporter`、`developer`、`maintainer`、`owner`。它是项目级能力，回答「这个人能不能建、能不能派、能不能管项目」。
- **工作项角色**：`reporter`、`creator`、`assigner`、`assignee`、`verifier`。它是单条工作项上的身份，回答「这条单子是谁报的、谁建的、谁派的、谁做、谁验」。
- **任务角色**：只有 `assignee`。任务不重复定义报告人、创建人、验收人；这些从所属 Issue 继承。

项目角色不是工作项角色。一个人可以是项目 `developer`，但在某条 Issue 上不是 `assignee`；一个人可以是项目 `maintainer`，但不能验收自己交付的工作项。

---

## 二、工作项角色

- **Reporter（报告人）**：发现问题或提出需求的人。可以是人，也可以是代用户录入的智能体。创建后不可变。
- **Creator（创建人）**：实际写入这条工作项的人。创建人与报告人可以不同，例如智能体代用户建单，报告人是用户，创建人是智能体。创建后不可变。
- **Assigner（分配人）**：最近一次分配动作的执行者。可以是人，也可以是被授权的智能体。分配人随分配动作变化，历史写入角色事件。
- **Assignee（经办人）**：当前执行责任人。同一时刻只有一个；为空表示未分配。
- **Verifier（验收人）**：最终验收责任人。同一时刻只有一个；必须独立于经办人，不能由经办人自己最终验收。
- **Owner（派发权归属）**：沿用现有 `issues.owner` 的语义，表示这条工作项由谁负责派发和收口。它不是项目 `owner`，也不是经办人。未分配时，当前负责人优先指向它。

「当前负责人」不是第六种角色，而是由状态和上述角色算出来的：

- 未分配：派发权归属人；没有指定时，回落到项目里有分配能力的人。
- 已分配、进行中：经办人。
- 已解决：验收人。
- 已完成、已归档：没有当前负责人。

---

## 三、状态机

目标状态：

- `open`：待开始。还没有经办人。
- `assigned`：已分配。有经办人，但还没开始。
- `in_progress`：进行中。经办人已开始执行。
- `resolved`：已解决。执行完成、自测通过，等待验收。
- `done`：已完成。验收通过。
- `archived`：已归档。终态，只读。

迁移规则：

- `open -> assigned`：分配经办人；写入 `assigner`、`assignee`、`assigned_at`。分配人必须有分配能力。
- `assigned -> in_progress`：经办人开始执行。
- `assigned -> open`：撤回分配或经办人拒绝；保留角色事件。
- `in_progress -> resolved`：所有 Task 完成，且留下自测/交付证据；必须指定验收人，且验收人通过独立性检查。
- `resolved -> done`：验收人通过。写入 `verified_at`，当前负责人变为空。
- `resolved -> in_progress`：验收退回。经办人继续处理，验收人保留或重新指定。
- 任意非终态 -> `archived`：走归档门禁；不能绕过既有门禁直接改状态。
- `done -> archived`：走归档门禁。

历史数据里已经存在的 `done` 不强制回填验收人；它们是迁移前完成的记录，读取时标记 `legacy_done`，不参与新的验收校验。新写入必须走完整迁移。

### 3.1 自测与最终验收

- 经办人可以自测，自测结果作为 `resolved` 的证据之一。
- 最终验收只能由验收人做；经办人不能把自己从 `resolved` 推到 `done`。
- 独立性判据沿用 owner 级：验收人 uid 不同于经办人 uid，且两者 `owner_uid` 不同。这样同一个人开两个智能体互相验收仍然会被拒绝。
- 验收人未指定时，`resolved` 迁移直接拒绝，错误码 `verifier_required`；不允许「先 resolved，再找人验」造成无人负责的中间态。

### 3.2 一个 bug 的完整走查

- 刚报：`open`，没有经办人。当前负责人是派发权归属人；没有指定时是项目里有分配能力的角色。对这个人来说，它出现在 `todo`，`next_action = assign`。
- 分配：`assigned`，经办人是开发，分配人记录为执行分配的人。当前负责人变成经办人。
- 开始：`in_progress`，经办人开始执行。当前负责人仍是经办人。
- 解决：开发完成并自测通过，进入 `resolved`。必须指定验收人，且验收人不能是经办人本人或同一 owner 的另一个智能体。当前负责人变成验收人；对验收人来说，它出现在 `review`，`next_action = verify`。
- 验收通过：`done`，当前负责人为空。
- 验收退回：`resolved -> in_progress`，当前负责人回到经办人；验收人和状态历史保留。

这个走查里没有「验收任务」这一层：验收是 `resolved` 状态和 `verifier` 角色，验收记录只是证据。

---

## 四、当前负责人的派生

当前负责人是一个只读投影，不落独立表。返回形状固定为三种：

- `{"kind": "user", "uid": "...", "role": "assignee"}`：有明确的人。
- `{"kind": "role", "role": "maintainer"}`：没有人被指定，责任落在一个能力角色上。
- `{"kind": "none"}`：终态，无人负责。

派生规则：

- `open` 且 `owner` 非空：`user`，role 为 `owner`。
- `open` 且 `owner` 为空：`role`，角色为项目里有分配能力的角色；通常是 `maintainer`，项目只有 owner 时回落到 `owner`。
- `assigned`、`in_progress`：`user`，role 为 `assignee`。
- `resolved`：`user`，role 为 `verifier`；没有验收人属于非法状态，应被迁移拦截，读取时按 `role` 回落到验收能力角色并标记 `degraded`。
- `done`、`archived`：`none`。

`kind=role` 不返回具体候选人列表，避免把项目成员名单泄露给普通读者；队列查询只对具备该能力的主体返回条目。

---

## 五、个人工作项队列

### 5.1 接口

`GET /v1/me/work-items`

参数：

- `queue`：`todo`、`active`、`review`、`decision`、`delegated`；不传返回全部。
- `project_id`：可选。
- `cursor`、`limit`：沿用现有 keyset 分页，默认 20，最大 100。

响应：

- `items`：工作项数组。
- `counts`：五个队列的计数；不受分页影响。
- `next_cursor`：没有更多时为 null。

单条至少包含：

- `queue`、`kind`：本版 `kind` 固定为 `issue`；审批条目为 `approval`，阻塞输入为 `blocked_run`。
- `issue_id`、`issue_key`、`project_id`、`title`、`status`、`type`。
- `roles`：报告人、创建人、分配人、经办人、验收人、派发权归属。
- `current_responsible`：上面的三态投影。
- `next_action`：`assign`、`start`、`continue`、`verify`、`decide`、`provide_input`、`follow_up`。
- `updated_at_ms`、`due_at_ms`、`link`。

### 5.2 队列判据

所有队列都要求：Issue 未删除、未归档；主体仍是项目有效成员；只返回主体有读权限的项目。

- **todo（待开发）**：
  - `status = open` 且主体有分配能力（`owner` 是主体，或主体是项目 maintainer/owner）；`next_action = assign`。
  - `status = assigned` 且 `assignee = 主体`；`next_action = start`。
- **active（进行中，可选）**：
  - `status = in_progress` 且 `assignee = 主体`；`next_action = continue`。
  - 加这个队列是为了不让进行中的工作从工作台消失。如果产品坚持四类，可把它并入 `todo` 并用 `status` 区分。
- **review（待验收）**：
  - `status = resolved` 且 `verifier = 主体`；`next_action = verify`。
  - 不再查询 `acceptance_tasks` 作为队列来源。验收记录只用于详情页证据。
- **decision（待人工决策）**：
  - `approval_requests.status = pending` 且 `decider_uid = 主体`，或 `decider_role` 与主体项目角色匹配；`kind = approval`。
  - 主体负责的 Issue 存在最新 `runs.state = blocked` 的 Task；`kind = blocked_run`，`next_action = provide_input`。
- **delegated（已委派）**：
  - `assigner_uid = 主体`，`assignee` 非空且不等于主体，状态为 `assigned`、`in_progress`、`resolved`；`next_action = follow_up`。
  - 方向是「我派出去」，不是「派给我」。派给我的单子在 `todo` 或 `active`。

计数和分页用同一组 CTE 计算，避免「列表 20 条、计数 100」这种不一致。

### 5.3 权限

- 主体只来自 Bearer 凭据，不读 query/body 里的 uid。
- `owner_uid` 只表达归属，不参与鉴权；第一版不用它扩大可见范围。
- 每个条目都做项目成员校验；无权项目按现有 404 约定处理。
- 不在错误信息里回显项目名、标题或成员列表。

---

## 六、数据模型

### 6.1 `issues` 增量列

- `reporter_uid TEXT NOT NULL DEFAULT ''`
- `creator_uid TEXT NOT NULL DEFAULT ''`
- `assigner_uid TEXT NOT NULL DEFAULT ''`
- `verifier_uid TEXT NOT NULL DEFAULT ''`
- `assigned_at_ms INTEGER NOT NULL DEFAULT 0`
- `resolved_at_ms INTEGER NOT NULL DEFAULT 0`
- `verified_at_ms INTEGER NOT NULL DEFAULT 0`

保留现有 `assignee` 与 `owner`：

- `assignee` 是当前经办人的兼容投影，和新角色模型中的经办人保持一致。
- `owner` 是派发权归属，不是项目 owner。
- 命令服务在同一个事务里写 `assignee` 与角色事件；doctor 检查两者是否漂移。

### 6.2 `issue_role_events`

只追加：

- `event_id`、`issue_id`、`role`（reporter/creator/assigner/assignee/verifier/owner）。
- `from_uid`、`to_uid`、`actor_uid`、`action`（create/assign/reassign/unassign/resolve/verify/backfill）。
- `reason`、`created_at_ms`。

报告人、创建人是创建时写入；分配、改派、撤回、验收都写事件。事件不提供删除 API。

### 6.3 状态事件

状态迁移继续写 `domain_events`，`resource_type = issue`，`action` 使用 `issue.assigned`、`issue.started`、`issue.resolved`、`issue.verified`、`issue.reopened` 等稳定名字。不要在角色事件里重复存状态。

### 6.4 Task

- `flow_tasks.assignee` 保留，表示任务执行人。
- Task 不新增 `verifier_uid`；验收是 Issue 级状态。
- Issue 进入 `resolved` 的前置条件由命令服务检查：所有 Task `done`，且有自测/交付证据。
- Task 完成只表示执行完成，不等于 Issue 验收通过。

### 6.5 待决策数据

- `approval_requests` 增加 `project_id`、`decider_uid`、`decider_role`、`expires_at_ms`。
- 历史已结案审批不回填决策人；新写入必须带决策人。
- `runs.state = blocked` 已有，不需要改结构；取每个 Task 最新一条运行。

### 6.6 迁移

- 只加列、加表、加索引，不改现有状态值。
- 历史 `creator_uid` / `reporter_uid` 只在 `user_id` 或创建者信息明确时回填；不明确就留空，读取显示「未记录」，不猜测。
- 历史 `assigner_uid` 留空；已委派队列只展示迁移后产生的明确分配。
- 历史 `done` 不回填 `verifier_uid`；标记 `legacy_done`，不参与新验收校验。
- 迁移幂等；`ensure_schema()` 与迁移器建同样的结构；doctor 增加列和表检查。

---

## 七、权限与错误码

分配能力：

- 项目 `owner`、`maintainer`。
- 或 Issue 的 `owner`（派发权归属人）。
- 或被显式授权的分配智能体。

验收能力：

- Issue 的 `verifier`。
- 验收人必须通过独立性检查：`verifier.uid != assignee.uid`，且 `verifier.owner_uid != assignee.owner_uid`。
- 项目 `maintainer` 有验收能力，但不能绕过独立性；自己是经办人时仍然拒绝。

错误码：

- `invalid_transition`：当前状态不允许该迁移。
- `verifier_required`：进入 `resolved` 时没有验收人。
- `self_acceptance`：验收人与经办人同一责任主体。
- `not_assignee`：只有经办人能开始/提交解决。
- `not_verifier`：只有验收人能落验收结论。
- `already_resolved`：重复提交解决。

---

## 八、接口扩展

除队列外，工作项详情增加：

- `roles`：五类角色 + 派发权归属。
- `current_responsible`：三态投影。
- `available_actions`：当前主体可执行的迁移，例如 `assign`、`start`、`resolve`、`verify`。
- `status_history`：可选，默认不返回；用 `include=history` 显式请求。

写接口建议显式表达迁移，不要用通用 `PATCH status`：

- `POST /v1/issues/{issueId}/assignments`：分配或改派，body 为 `assignee_uid`、`reason`。
- `POST /v1/issues/{issueId}/start`：经办人开始。
- `POST /v1/issues/{issueId}/resolve`：提交解决，body 可带交付/自测证据和 `verifier_uid`。
- `POST /v1/issues/{issueId}/verify`：验收，body 为 `verdict`、`evidence`。
- `POST /v1/issues/{issueId}/reopen`：验收退回或重新打开。

这些是目标契约，不在本文直接改 `api-v1.yaml`；实现时按现有命令服务与幂等约定落地。

---

## 九、验收标准

- 报告人与创建人可以是不同主体；两者创建后不可变。
- 未分配 Issue 的当前负责人是派发权归属人；没有指定时是分配能力角色。
- 分配后当前负责人是经办人；进入 `resolved` 后是验收人；`done` 后为空。
- 经办人不能最终验收自己；同一 owner 的两个智能体也不能互相验收。
- 没有验收人时不能进入 `resolved`。
- 验收退回后回到 `in_progress`，历史角色和状态事件保留。
- 个人队列按主体隔离；成员被撤销后条目立即消失。
- `review` 队列不再以 `acceptance_tasks` 为来源；验收记录只作为证据。
- `delegated` 只包含「我派出、别人负责、未完成」。
- 队列计数与全量条目一致，分页不漂移，换主体复用 cursor 返回 `invalid_cursor`。
- 契约和 conformance 覆盖新增读接口；历史 `done` 不被新校验误伤。

---

## 十、风险与待确认

- **「已委派」方向**：本文按「我派出去」定义。如果产品要的是「别人派给我」，它属于 `todo`/`active`，不需要独立队列。
- **是否保留 `active` 队列**：四类队列会把进行中的工作藏起来；建议保留第五类，或把 `in_progress` 并入 `todo` 并带状态。
- **历史角色缺失**：老数据的报告人、创建人、分配人可能无法可靠回填；宁可显示「未记录」，不要猜测。
- **验收人来源**：如果组织没有固定 QA，需要在项目级配置验收能力角色；不要让经办人「找一个人点通过」。
- **`acceptance_tasks` 的退役节奏**：对外模型先不以它为准；实现中的证据表是否最终删除，取决于交付证据模型是否完全迁移，不能一步切干净。
