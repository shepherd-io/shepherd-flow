# 可编辑工作流、完成模式与归档

> 项目：Shepherd · 类型：设计 · 状态：proposed（2026-11-28）
> 前置阅读：[工作项状态与角色](work-item-status-and-roles.md)、[流程引擎](flow-engine.md)、[对外接口与状态完整性](api-and-state-integrity.md)

状态不是内核里的一组固定字符串，而是工作流定义的一部分。需求、Bug、任务各自绑定工作流；工作流可以按项目编辑，但已创建的工作项必须固定在某个版本上，不能随编辑静默漂移。

---

## 一、要解决的四个问题

1. **需求与 Bug 是两个流程**：当前八个状态看起来一样，但它们是两份定义，不是一份共享枚举。以后可以分别增删状态、改迁移、改权限。
2. **状态可编辑**：状态名称、顺序、颜色、迁移、所需角色、是否需要验收人都应由工作流定义提供，代码不能把 `open`、`done` 写死成唯一路径。
3. **个人模式与协作模式不同**：个人模式没有独立验收人，需要人类确认完成；协作模式由独立验收人验收。归档不应是两套割裂的状态，而是完成后的统一生命周期结果。
4. **任务也有基本状态**：未开始、已分配、进行中、已解决；任务不独立验收，但任务状态不能被压扁成 Issue 的一个字段。

---

## 二、工作流定义模型

### 2.1 四张表

- `workflow_defs`：工作流的稳定身份。
  - `workflow_id`、`scope`（system/project）、`project_id`、`workflow_key`、`name`。
  - `subject_kind`：`issue` 或 `task`。
  - `issue_type`：`story`、`bug` 或空（仅任务）。
  - `owner_uid`、`created_at_ms`、`updated_at_ms`。
- `workflow_versions`：不可变发布版本。
  - `workflow_version_id`、`workflow_id`、`version`、`state`（draft/active/retired）。
  - `digest`、`published_at_ms`、`published_by`。
  - `completion_policy`：`project_default`、`independent`、`human_confirm`；项目模式提供默认，工作流可以收窄。
  - `task_workflow_version_id`：本 Issue 工作流使用的任务工作流版本。
- `workflow_states`：某个版本里的状态。
  - `workflow_version_id`、`state_key`、`display_name`。
  - `category`：`not_started`、`active`、`waiting`、`terminal`。
  - `responsibility_role`：`owner`、`assigner`、`assignee`、`verifier`、`none`、`project_role:maintainer`。
  - `requires_assignee`、`requires_verifier`、`is_initial`、`is_terminal`、`archive_on_enter`。
  - `sort_order`、`color`、`description`。
- `workflow_transitions`：某个版本里允许的动作。
  - `workflow_version_id`、`transition_key`、`from_state`、`to_state`。
  - `action_key`：`assign`、`start`、`resolve`、`accept`、`reopen`、`refuse`、`close`、`cancel`、`archive`。
  - `allowed_roles`：`reporter`、`creator`、`assigner`、`assignee`、`verifier`、`owner`、`project_role:maintainer`、`human`、`human_owner`。
  - `requires_reason`、`requires_evidence`、`requires_all_tasks_resolved`。
  - `label`、`sort_order`。

### 2.2 状态不是枚举，是数据

- `issues.status` 存 `state_key`，不是数据库 `CHECK` 枚举。
- `issues.workflow_version_id` 指向创建时绑定的版本。
- 读接口同时返回 `status`、`status_name`、`workflow_id`、`workflow_version`、`available_actions`。
- 当前负责人不再用 `if status == "resolved"` 推导，而是读 `workflow_states.responsibility_role`。
- 允许的动作不再用固定映射，而是查 `workflow_transitions` + 当前主体角色。

这条是结构底线：**状态名可以改，代码里不能出现第二份状态语义**。

### 2.3 需求与 Bug 分开

- `story-default` 和 `bug-default` 是两个 `workflow_defs`，各自有版本。
- 初始种子可以完全一样，但它们是两份数据；以后需求加「待评审」、Bug 加「待复现」，互不影响。
- `issues.type` 仍表示语义类型；`workflow_defs.issue_type` 只做兼容校验，不决定状态机。
- 创建 Issue 时按 `type + project` 选择默认 active 工作流；也可以显式指定 `workflow_id`。

### 2.4 任务工作流

- `task-default` 是独立的工作流定义，由 Issue 工作流版本的 `task_workflow_version_id` 引用。
- 任务不单独选择流程；它继承所属 Issue 的工作流版本，避免同一需求下任务状态语义分叉。
- 任务工作流同样有状态和迁移，但不允许配置 `verifier` 角色，也不允许 `accept` 动作。

### 2.5 与流程模板的关系

- 流程模板定义 Phase / Task 结构和检查点；工作流定义状态、迁移、角色和完成策略。两者分开，不合并成一份 Markdown。
- Issue 创建时同时固定两件事：`issue_flow_bindings.flow_version` / `flow_digest`（阶段结构）和 `issues.workflow_version_id`（状态机）。
- 改流程模板不改状态机；改工作流不改 Phase 结构。两者各自版本化。
- 一个流程模板可以兼容多个工作流版本，但必须同 `subject_kind` 和 `issue_type`；不兼容时创建直接拒绝。

---

## 三、编辑与版本

### 3.1 草稿 / 发布

- 内置工作流只读；项目可以从内置工作流 fork 出自定义工作流，fork 产生新的 `workflow_id`，不污染基线。
- 编辑只改 `draft` 版本；`active` 版本不可变。
- 发布生成新的 `version` 和 `digest`；新工作项使用新版本。
- 已创建工作项固定在原 `workflow_version_id`，不会因为编辑而改变可用动作。
- 需要让在途工作项换版本时，走显式迁移：给出旧状态到新状态的映射，逐条确认，写审计；不做后台批量静默迁移。

### 3.2 可编辑与不可编辑

- 可编辑：显示名、描述、颜色、排序、迁移标签、允许角色、原因/证据要求。
- 不可编辑（已发布版本）：`state_key`、`transition_key`、状态类别。
- 删除状态：只有没有任何工作项引用、且没有迁移引用时才允许；否则只能标记 retired，不能物理删除。
- 修改 `state_key`：等价于新增状态 + 迁移映射，不能原地改名。

### 3.3 为什么必须固定版本

动态流程最大的风险不是编辑本身，而是「同一个 Issue 昨天按旧状态合法，今天按新状态非法」。固定版本让每条工作项在创建时就知道自己按哪一版走，审计和复盘才有基准。这和现有 `issue_flow_bindings.flow_version` / `flow_digest` 是同一思路。

---

## 四、完成模式：个人 vs 协作

### 4.1 项目级模式

`projects.operating_mode`：

- `solo`：个人使用；没有独立验收人；完成需要人类确认。
- `team`：协作使用；完成需要独立验收人。

工作流版本的 `completion_policy` 可以收窄，但不能放宽项目模式：

- `project_default`：跟随项目 `operating_mode`。
- 项目 `solo` + `project_default`：人类确认即可。
- 项目 `solo` + `independent`：仍要求独立验收人；没有验收人就不能完成。
- 项目 `team` + `project_default`：默认路径，验收人必须独立。
- 项目 `team` 不允许选择 `human_confirm`；如果确需例外，必须走单独的人工审批和显式记录，不能只改一个配置值。
- 同一个工作流最多一个 `active` 版本；发布新版本时旧 active 自动转 `retired`，已绑定 Issue 继续可读。

### 4.2 个人模式

- `verifier` 可以为空；`resolved -> done` 由人类主体确认，不要求独立验收。
- 个人模式下 `responsibility_role=verifier` 不实例化独立验收人，投影为 `human_owner`；由 `completion_policy` 决定完成动作。
- 确认人必须是人类，不接受智能体代确认；确认人建议为 Issue owner，Issue owner 本身是智能体时回落到项目的人类 owner。
- 智能体只能把工作项推进到 `resolved`，然后等待人类确认。
- 确认后进入 `done`，同时写 `archived_at`；`done` 即完成归档。
- 拒绝处理走 `refused -> closed`，同样由人类确认；`closed` 也写 `archived_at`。
- 如果个人项目也想保留独立验收，把 `completion_policy` 设为 `independent` 即可，不需要另一套流程。

### 4.3 协作模式

- `resolved -> done` 必须由 `verifier` 执行，且通过 uid + owner 级独立性检查。
- `refused -> closed` 同样由 `verifier` 确认。
- `done` 和 `closed` 都是终态，进入时写 `archived_at`；不再额外要求一次「归档」动作。
- 现有 `archived` 状态不再作为业务状态；它是历史兼容态。

---

## 五、归档模型

### 5.1 归档是生命周期标记，不是状态

- `issues.archived_at`：进入终态时自动写；手工归档也写。
- `issues.archive_reason`、`archived_by`：记录谁、为什么。
- `workflow_states.archive_on_enter`：该状态是否自动归档。
- 默认列表过滤 `archived_at IS NULL`；需要历史时显式 `include_archived=true`。

这样「已验收」和「已关闭」仍然是两个不同的终态，归档只是它们共同的生命周期结果；不会出现 `done` 之后还要再点一次「归档」才能从默认列表消失。

### 5.2 三种归档路径

- **终态自动归档**：`done` / `closed` 进入时写 `archived_at`。个人模式和协作模式一致。
- **人工提前归档**：未到终态但确认不再处理，走门禁 + 原因，写 `archived_at`，状态不变；默认列表隐藏，历史仍可读。
- **历史迁移归档**：现有 `status='archived'` 的行回填 `archived_at`，标记 `legacy_archived`；不强行猜它是 `done` 还是 `closed`。

### 5.3 与门禁的关系

现有门禁触发器挂在 `issues.status` 变成 `done` / `archived` 上。归档改成 `archived_at` 后，触发器不能只改列名：

- `done` / `closed` 的完成门禁仍按终态迁移判定；
- 人工提前归档的门禁改为按 `archive` 动作判定；
- 自动归档不再二次要求 archive token，否则「验收通过」会被归档门禁再拦一次。

这一块必须在实现时单独迁移，不能只加一个 `archived_at` 列就结束。

---

## 六、任务状态

### 6.1 任务的核心四态

- `open` 未开始：没有经办人。
- `assigned` 已分配：有经办人，尚未开始。
- `in_progress` 进行中：经办人已开始。
- `resolved` 已解决：执行完成、交付物已提交；这是任务的业务终态，不是验收通过。

任务没有 `verifier`，也没有 `accept` 动作。任务 `resolved` 不等待任务级验收；它等待所属 Issue 的验收。

### 6.2 兼容 `done`

现有 `flow_tasks.status='done'` 是任务级验收写入的结果。目标模型不再由任务验收写 `done`：

- 新任务工作流可以只定义四态，`resolved` 即业务终态。
- 历史 `done` 保留为 `legacy_done`，读取正常，不再产生新写入。
- 如果实现上需要「已收口」这个系统态，可保留 `done`，但只能由父 Issue 进入 `done` / `closed` 时由系统统一置位，不能由任务验收单独置位。

### 6.3 任务迁移

- `open -> assigned`：分配经办人。
- `assigned -> in_progress`：开始。
- `assigned -> open`：撤回或拒绝接单。
- `in_progress -> resolved`：提交交付物。
- `resolved -> in_progress`：父 Issue 被 `reopen`，任务重新打开。
- 任务不允许 `resolve -> done` 由验收人触发；没有任务级验收。

### 6.4 父 Issue 的收口

- Issue 进入 `resolved` 前，所有 Task 必须 `resolved`（或历史 `done`）。
- Issue 验收通过后，Task 不再单独改状态；需要展示「已收口」时，由读模型按父 Issue 终态派生。
- Issue 被 `reopen` 时，相关 Task 从 `resolved` 回到 `in_progress`，并写事件。

### 6.5 交付证据

- Task `resolved` 可以关联 `delivery_manifests` 作为执行证据，但不再产生任务级 `acceptance_tasks` 结论。
- Issue 级验收消费相关 Task 的交付证据，写 Issue 的验收结论。
- 现有 `acceptance_tasks` 若保留，只作为历史证据/审计；新流程不再用任务验收结果推进 Task 状态。

---

## 七、接口变化

### 7.1 读

- `GET /v1/workflows?subject=issue&type=bug&project_id=...`：可用工作流列表。
- `GET /v1/workflows/{workflowId}/versions/{version}`：状态、迁移、角色、完成策略。
- `GET /v1/issues/{issueId}`：增加 `workflow_id`、`workflow_version`、`status_name`、`available_actions`、`archived_at`。
- `GET /v1/meta/status-semantics`：保留旧端点一版，但改为按工作流返回；不再维护全局固定字典。

### 7.2 写

- `POST /v1/workflows`、`POST /v1/workflows/{id}/versions`、`POST .../publish`：工作流编辑。
- `POST /v1/issues/{issueId}/transitions/{actionKey}`：统一迁移入口，body 带 `reason`、`evidence`、`verifier_uid`、`idempotency_key`。
- 不再新增 `PATCH /v1/issues/{id}` 直接改 `status`；状态只能通过迁移动作改变。

### 7.3 契约

- `Issue.status` 从枚举改为字符串；枚举校验交给工作流版本。
- `available_actions` 是权威；客户端不要自己猜「resolved 后一定能 done」。
- 工作流版本响应要带 `digest`，便于客户端缓存和审计。

---

## 八、迁移顺序

1. 建 `workflow_defs` / `workflow_versions` / `workflow_states` / `workflow_transitions`，种子 `story-default`、`bug-default`、`task-default`。
2. 给 `issues` 加 `workflow_version_id`、`archived_at`、`archive_reason`、`archived_by`；给 `projects` 加 `operating_mode`。
3. 现有 Issue 按 `type` 绑定默认工作流版本；历史状态原值保留，映射为 `legacy` 状态。
4. 现有 `status='archived'` 回填 `archived_at`，标 `legacy_archived`；不猜 `done` / `closed`。
5. 任务增加 `assigned` / `resolved`；现有 `open` 且有 `assignee` 的任务回填 `assigned`；历史 `done` 保留为 `legacy_done`，停止任务级验收写入。
6. 读接口先返回 `workflow` 元数据；写接口先接统一迁移入口，再逐步下线直接改状态的路径。
7. 门禁触发器按新终态和归档路径重做；最后再移除 `archived` 业务状态。

---

## 九、验收标准

- 需求与 Bug 各自绑定独立工作流；修改需求状态不影响 Bug。
- 修改工作流不会改变已创建 Issue 的可用动作；新 Issue 才使用新版本。
- 个人模式没有验收人也能完成，但必须有人类确认记录；智能体不能代确认。
- 协作模式没有独立验收人不能完成；自验收被拒绝。
- `done` / `closed` 进入时自动写 `archived_at`；默认列表不再返回已归档项。
- 人工提前归档不改变业务状态，但写 `archived_at` 和原因。
- 任务有 `open/assigned/in_progress/resolved`；任务没有验收人和验收动作。
- Issue `resolved` 前所有 Task 必须 `resolved` 或历史 `done`。
- 工作流状态名、迁移、角色从数据读取；代码里没有第二份状态枚举。
- 旧 `archived`、旧 `done` 数据可读，不被新校验误伤。

---

## 十、待确认

- **个人模式的确认人**：是项目 owner、Issue owner，还是任意人类成员？当前建议是 Issue owner；没有 owner 时回落到项目 owner。
- **个人模式是否保留 `resolved`**：当前建议保留，由人类从 `resolved -> done` 确认；如果希望直接 `in_progress -> done`，通过工作流增加迁移即可。
- **任务 `done`**：当前建议新流程只用四态，历史 `done` 兼容；如果产品需要「已收口」显示，保留系统态 `done`，但不做任务验收。
- **自动归档与门禁**：终态自动归档是否还要过 archive 门禁？当前建议只过完成门禁，自动归档不再二次拦截。
- **默认 operating_mode**：现有项目按 `team` 迁移，新建个人项目默认 `solo`；还是全部默认 `solo` 再显式升级？需要产品决定。
