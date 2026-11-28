# Flow 版本、状态机与归档

> 项目：Shepherd · 类型：设计 · 状态：proposed（2026-11-28）
> 前置阅读：[流程引擎](flow-engine.md)、[工作项状态与角色](work-item-status-and-roles.md)、[对外接口与状态完整性](api-and-state-integrity.md)

## 一、先给结论

**有冲突。** 冲突不在“状态可编辑”，而在把状态机另立成一个可以独立发布、独立成长的 `Workflow` 实体。

牧羊人的 Flow 已经是可成长的过程资产：模板可以 fork、改进、版本化，Issue 绑定某一版后不随模板漂移。现在如果再加一套独立的 `workflow_defs` / `workflow_versions`，就会出现两个过程定义、两个版本时钟、两个发布入口、两个成长回路。它们可以在某一天各自都“正确”，合在一起却不一致。

正确的收敛方式不是放弃可编辑状态，而是把**状态机作为 Flow 版本的一个面**：一个 Flow 版本同时包含阶段/任务结构和 Issue / Task 的状态 schema，原子发布、原子绑定、原子审计。这样状态可编辑仍然是成长能力的一部分，不是 Flow 之外的第二个系统。

---

## 二、第一性原理

### 2.1 四个基本对象

- **Work（Issue）**：一件具体的、有身份和范围的事。它是实例，不是规则。
- **Flow（过程）**：一类事应该怎么被推进的可复用规则。它是规则，不是实例。
- **State（状态）**：Work 在某个 Flow 版本里的位置。离开 Flow 版本，状态名没有意义。
- **Growth（成长）**：Flow 规则随执行证据发生版本变化。成长发生在规则层，不发生在已经存在的实例上。

### 2.2 三条推论

1. **状态是 Flow 的函数，不是全局字典。** `resolved` 在 A 流程里表示“等待验收”，在 B 流程里可能表示“等待复现”。把状态抽成全局表，等于把“位置”从“地图”里抽走。
2. **步骤图与状态机是同一个过程的两个投影。** 步骤回答“下一步做什么”，状态回答“现在在哪、允许做什么”。它们必须一起版本化，否则新步骤可以没有对应状态，新状态也可以没有入口/出口。
3. **成长的最小单位是完整流程版本，不是单个状态行。** 只改一个状态、不改步骤和守卫，得到的不是成长，是漂移。

### 2.3 因此

- 一个 Issue 只应绑定**一个** Flow 版本。
- 一个 Flow 版本应同时包含：阶段/任务结构、Issue 状态 schema、Task 状态 schema、迁移与守卫、完成策略。
- 状态 key 可以增删，但只能在 Flow 版本级别发布；已发布版本不可变。
- 跨版本统计不能用原始 state key，必须用语义类别和 transition key。

---

## 三、当前设计里的具体冲突

### 3.1 两个版本时钟

现有 `issue_flow_bindings` 已经固定 `flow_version` / `flow_digest`；如果再引入 `issues.workflow_version_id`，同一个 Issue 就有两个独立版本指针。

后果：Flow 模板升级到 V2、状态机还停在 V1，或者反过来。Issue 可能“状态已完成”但阶段检查点没过，也可能“阶段已过”但状态没有出口。

### 3.2 两套成长回路

Flow 的成长来自执行反馈：模板 fork、改进、版本化。独立 Workflow 也会有自己的编辑、发布、反馈。两套回路各自优化，最终没有人对“整个流程是否自洽”负责。

### 3.3 触发与绑定脱节

Flow Enforcer 触发的是 Flow 技能。如果 Workflow 是另一个实体，触发 Flow 时并不会自动选中匹配的状态机；创建 Issue 时还要再选一次 Workflow，两个选择可能不兼容。

### 3.4 阶段/任务守卫无法表达

Flow 模板有检查点、阶段完成条件、任务依赖。独立 Workflow 的迁移如果不知道这些守卫，就会出现“状态允许完成，但阶段检查点未过”。最终只能把流程判断复制到两处。

### 3.5 个人/协作模式会被项目设置动态改变

`projects.operating_mode` 是可变的。如果 Flow 版本里只写 `project_default`，在途 Issue 的完成守则会随项目设置变化而改变，违反“Issue 固定版本”的原则。

修正：创建 Issue 时把**有效完成策略**解析成具体值，快照到 Issue 上；项目模式后续变化不影响在途 Issue。

### 3.6 任务状态会变成第三套版本

如果 Task 有独立的 `task_workflow_version_id`，Issue、Task、Flow 模板就是三个版本时钟。任务属于 Issue，任务状态 schema 应该随 Issue 的 Flow 版本一起固定。

### 3.7 历史归档会污染成长数据

当前生产库里 `archived` 是主要终态：119 条归档，其中 49 条所有任务完成、65 条部分完成、5 条没有任务。它既包含真正完成的，也包含清理、废弃、测试单。

如果把 `archived` 一律映射成 `done`，成长统计会把“没做完就归档”的记录算成“验收通过”。这不是迁移问题，是数据语义问题。

---

## 四、修正后的模型：一个 Flow 版本

### 4.1 聚合根

- `flow_defs`：流程家族身份。
  - `flow_id`、`flow_key`、`name`、`scope`（system/project）、`project_id`、`issue_type`（story/bug/any）。
- `flow_versions`：不可变发布版本，也是唯一发布单位。
  - `flow_version_id`、`flow_id`、`version`、`state`（draft/active/retired）、`digest`。
  - `phase_template_json`：阶段/任务结构。
  - `issue_state_schema_json`、`task_state_schema_json`：两份状态 schema。
  - `completion_policy`：`project_default`、`independent`、`human_confirm`。
  - `published_by`、`published_at_ms`。
- `flow_version_states`：某个 Flow 版本里的状态，按 `subject_kind` 区分 issue/task。
  - `flow_version_id`、`subject_kind`、`state_key`、`display_name`。
  - `category`：`not_started`、`active`、`waiting`、`terminal`。
  - `responsibility_role`：`owner`、`assigner`、`assignee`、`verifier`、`none`、`project_role:maintainer`、`human_owner`。
  - `is_initial`、`is_terminal`、`archive_on_enter`、`requires_assignee`、`requires_verifier`。
- `flow_version_transitions`：某个 Flow 版本里的迁移，同样按 `subject_kind` 区分。
  - `transition_key`、`from_state`、`to_state`、`action_key`。
  - `allowed_roles`、`requires_reason`、`requires_evidence`、`requires_all_tasks_resolved`、`guard_key`。

这些表是 Flow 版本的子表，不是可以独立发布的 `workflow` 聚合。`workflow` 这个词只作为“状态机这一面”的说明，不再作为顶级实体。

### 4.2 绑定

- `issues.flow_version_id` 是唯一当前指针。
- `issue_flow_bindings` 记录绑定历史：每次绑定写 `flow_version_id`、`flow_digest`、`bound_by`、`reason`，不覆盖旧行。
- `issues.completion_policy` 存创建时解析出的有效策略：`independent` 或 `human_confirm`。
- Task 不单独绑定 Flow 版本，继承所属 Issue 的 `flow_version_id`。
- 阶段/任务的创建仍由 `flow_version.phase_template_json` 决定，与状态 schema 同属一个版本。

### 4.3 为什么不是四张独立的 Workflow 表

- 状态 schema 需要和阶段结构一起校验：每个 phase 的完成条件要能映射到某个状态/迁移；每个终态要能解释所有 phase 的去向。
- 发布时要一次算 digest：模板内容 + Issue 状态 + Task 状态 + 迁移 + 完成策略。
- 读接口一次返回完整 Flow 版本，客户端不需要拼两个资源。
- 成长反馈按 Flow 版本聚合，不按独立 Workflow 版本聚合。

---

## 五、需求与 Bug

- `story` 和 `bug` 是两个 `flow_defs`，不是两份全局状态枚举。
- 它们可以从同一个基线 fork，初始状态相同；之后各自版本化。
- `issue_type` 是流程选择条件，不是状态机本身。
- 创建 Issue 时按 `type + project` 选择 active Flow 版本；也允许显式指定兼容的 `flow_id`。
- 修改 story 流程不影响 bug 流程；两者共享的是底层引擎，不是同一份定义。

这解决“两个流程、目前长得一样”的问题：它们现在是两个 Flow 家族，未来可以分别长。

---

## 六、完成模式

### 6.1 项目默认个人

`projects.operating_mode` 默认 `solo`，可显式改为 `team`。

- `solo`：默认 `human_confirm`；Issue owner 是人类时，由 owner 确认完成。
- `team`：默认 `independent`；必须由独立验收人确认。
- `solo` 也可以选择 `independent`；`team` 不允许选择 `human_confirm`。

### 6.2 在途 Issue 快照

创建 Issue 时解析：

- `solo + project_default` → `human_confirm`
- `team + project_default` → `independent`
- `independent` → `independent`
- `human_confirm` 只在 solo 下有效

把结果写入 `issues.completion_policy`。之后项目从 solo 改为 team，不会改变已创建 Issue 的完成守则；需要变更时走显式迁移。

### 6.3 个人模式

- `verifier` 为空；`resolved -> done` 由 Issue owner 确认。
- 确认人必须是人类；Issue owner 是智能体时，直接拒绝 `human_owner_required`，不回落到其他角色。
- 智能体只能推进到 `resolved` 或提交拒绝，不能代确认。
- 确认后进入 `done`；`done` 即归档。
- 拒绝处理走 `refused -> closed`，由 Issue owner 确认；`closed` 也归档。

### 6.4 协作模式

- `resolved -> done` 必须由 `verifier` 执行，并通过 uid + owner 级独立性检查。
- `refused -> closed` 同样由 `verifier` 确认。
- `done` 和 `closed` 都是终态，进入即归档。
- 不再保留独立的 `archived` 业务状态。

---

## 七、归档

### 7.1 归档是终态的时间标记

- `done` / `closed` 的 `flow_version_states.archive_on_enter = true`。
- 进入终态时写 `archived_at`、`archived_by`、`archive_reason`。
- 默认列表过滤 `archived_at IS NULL`；历史查询显式 `include_archived=true`。
- 成长分析默认**包含**已归档数据，否则只看到在途样本，学到的是偏差。

### 7.2 不再有独立归档状态

- 新 Flow 版本不定义 `archived` 状态。
- `done` 表示验收通过并归档；`closed` 表示拒绝确认并归档。
- 现有 `status='archived'` 是历史兼容态，不是新模型的状态。

### 7.3 历史数据不能一刀切

当前生产数据：

- 119 条 `archived`
- 其中 49 条所有任务完成
- 65 条部分任务完成
- 5 条没有任务

这说明 `archived` 在当时是一个“人工收口桶”，不等于验收通过。建议：

1. 新增只读 `legacy_archived` 状态，保留 `archived_at`，先让历史数据可读。
2. 有完整交付/任务证据的，人工确认后映射到 `done`。
3. 没有完成证据的，映射到 `closed` 或新增 `cancelled`，不能算 `done`。
4. 不做后台静默批量映射；每条映射写审计。

如果产品坚持“所有 archived 直接变 done”，可以做，但成长统计和验收口径会失真；这是一次性数据决策，不是模型决策。

### 7.4 人工提前归档

`done` 即归档后，未完成的工作项不应通过“归档”伪装成完成。人工提前收口应走：

- `cancelled`（新增业务状态）或 `closed`（拒绝确认），并写原因；
- 或仅设置可见性标记，不改状态，但默认列表隐藏，且不计入完成率。

不能把“没做完但不想看到”直接写成 `done`。

---

## 八、任务状态

Task 状态 schema 属于同一个 Flow 版本，不单独发布。

### 8.1 四态

- `open` 未开始：没有经办人。
- `assigned` 已分配：有经办人，尚未开始。
- `in_progress` 进行中：经办人已开始。
- `resolved` 已解决：执行完成、交付物已提交，等待父 Issue 收口。

Task 没有 `verifier`，没有 `accept` 动作，也没有任务级验收结论。

### 8.2 父 Issue 收口

- Issue 进入 `resolved` 前，所有 Task 必须 `resolved` 或历史 `done`。
- Issue 验收通过后，Task 不再单独改状态；需要“已收口”展示时，由父 Issue 终态派生。
- Issue 被 `reopen` 时，相关 Task 从 `resolved` 回到 `in_progress`。
- 历史 `done` 保留为 `legacy_done`；新流程不再写任务级 `done`。

### 8.3 交付证据

- Task `resolved` 可以关联 `delivery_manifests` 作为执行证据。
- Issue 级验收消费这些证据，写 Issue 的验收结论。
- 现有 `acceptance_tasks` 只保留为历史证据/审计；新流程不再用任务验收结果推进 Task 状态。

---

## 九、成长闭环

### 9.1 一个闭环

```
执行事件 → 指标/复盘 → 候选 Flow 版本 → 校验 → 发布 → 新 Issue 使用
```

- 输入：状态迁移、任务完成、返工、拒绝、验收、周期、阻塞。
- 候选版本：同时修改阶段结构、状态 schema、迁移、守卫、完成策略。
- 校验：状态可达性、终态无出口、迁移引用完整、阶段检查点可映射、Task 无验收动作。
- 发布：生成新的 `flow_version_id` 和 digest；旧 active 转 retired。
- 在途：保持绑定；需要迁移时逐条映射并审计。

### 9.2 指标口径

- 原始 `state_key` 只在版本内可比；跨版本用 `category`（not_started/active/waiting/terminal）和 `transition_key`。
- 流程家族（story/bug）和 Flow 版本是分析维度；不要把不同 Flow 的 `done` 直接相加。
- 归档数据必须进入分析样本，否则完成率、返工率都会偏。

### 9.3 编辑边界

- 可编辑：显示名、描述、颜色、排序、迁移标签、允许角色、原因/证据要求、完成策略（受项目模式约束）。
- 不可编辑（已发布）：`state_key`、`transition_key`、状态类别。
- 已发布版本不可变；新增状态/迁移只能进入新版本。
- 删除状态前必须确认没有实例和迁移引用；否则只能 retired。

---

## 十、接口

- `GET /v1/flows?type=bug&project_id=...`：可用 Flow 家族。
- `GET /v1/flows/{flowId}/versions/{version}`：一次返回模板、Issue 状态、Task 状态、迁移、完成策略、digest。
- `GET /v1/issues/{issueId}`：返回 `flow_id`、`flow_version`、`status`、`status_name`、`available_actions`、`archived_at`、`completion_policy`。
- `POST /v1/issues/{issueId}/transitions/{actionKey}`：统一迁移入口，按绑定的 Flow 版本校验。
- `POST /v1/flows/{flowId}/versions` / `publish`：Flow 编辑与发布；不再提供独立 Workflow 发布接口。

契约变化：

- `Issue.status` 从枚举改为字符串；校验交给 Flow 版本。
- `available_actions` 是权威；客户端不猜迁移。
- Flow 版本响应带 `digest`，便于缓存和审计。

---

## 十一、迁移顺序

1. 建 `flow_versions` 及状态/迁移子表；把现有模板快照纳入同一版本。
2. `issues` 加 `flow_version_id`、`completion_policy`、`archive_reason`、`archived_by`；`projects` 加 `operating_mode DEFAULT 'solo'`。
3. 现有 Issue 按 `type` 绑定默认 Flow 版本；旧状态原值保留，历史状态映射为 legacy。
4. `archived` 行先标 `legacy_archived`，不直接算 `done`；按证据分批映射。
5. Task 增加 `assigned` / `resolved`；`open+assignee` 回填 `assigned`；历史 `done` 标 `legacy_done`。
6. 读接口先返回 Flow 元数据；写接口接统一迁移入口。
7. 门禁从 `status='archived'` 迁移到终态/人工收口两条路径。
8. 最后移除 `archived` 业务状态；保留历史只读映射。

---

## 十二、验收标准

- 一个 Issue 只有一个 `flow_version_id`；不存在第二个 workflow 版本指针。
- Flow 版本同时包含阶段结构和 Issue/Task 状态 schema，发布时一次算 digest。
- 修改 Flow 不影响已绑定 Issue 的可用动作；新 Issue 才使用新版本。
- story/bug 是两个 Flow 家族，可分别编辑；互不影响。
- 个人模式由 Issue owner（人类）确认 `done`；智能体不能代确认。
- 协作模式由独立验收人确认；自验收被拒绝。
- `done` / `closed` 进入即归档；没有独立 `archived` 业务状态。
- 历史 `archived` 不被静默算成 `done`；有证据才映射。
- Task 有 `open/assigned/in_progress/resolved`；无任务级验收。
- Issue `resolved` 前所有 Task 必须 `resolved` 或历史 `done`。
- 代码里没有第二份状态枚举；责任角色、迁移、守卫都从 Flow 版本读取。
- 成长指标按 Flow 版本和语义类别统计，归档样本纳入分析。

---

## 十三、待确认

- 历史 119 条 `archived` 的映射策略：只读 `legacy_archived` 等人工分类，还是按任务完成度批量映射？
- 未完成工作项的人工收口：新增 `cancelled` 状态，还是只做可见性归档、不改状态？
- `team` 是否允许任何 `human_confirm` 例外？当前设计不允许，例外需单独审批。
- Task 历史 `done` 在读模型里显示“已收口”还是“已解决”？
- 现有项目默认 `solo` 是否符合预期？当前按你的要求默认个人，可改 team。
