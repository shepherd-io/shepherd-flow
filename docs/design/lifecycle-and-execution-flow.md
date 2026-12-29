# 生命周期与执行 Flow

> 项目：Shepherd · 类型：设计 · 状态：proposed（2026-11-28 第三次修正；2026-12-20 增补 0.4.0 设计基线：Issue 级 Review / QA 门禁、PR 位置、门禁开关）
> 前置阅读：[流程引擎](flow-engine.md)、[工作项状态与角色](work-item-status-and-roles.md)、[对外接口与状态完整性](api-and-state-integrity.md)

## 一、先给结论

Flow 技能记录的是「一件事该怎么做」，不是「这件事现在在哪、谁负责、什么时候算完成」。

按这个定义，必须把两个维度分开：

- **Lifecycle（生命周期）**：Issue / Task 的状态、迁移、角色、完成确认与联调验收的边界。
- **Execution Flow（执行 Flow）**：一件事分几个阶段、每个阶段做什么、检查点是什么、怎么拆成任务。

上一轮把状态机塞进 Flow 版本，仍然把这两件事绑在一起。更准确的模型是：

> **Lifecycle 管「在哪、谁负责、何时完成」；Flow 管「怎么做、怎么拆」。**
> Flow 可以生成或指导 Phase / Task 结构，但 Phase / Task 一旦生成，就有自己的生命周期。

这样「可成长的 Flow」和「Issue 状态机」不再争夺同一个版本时钟：Flow 可以快速演化，生命周期可以稳定治理，两者在绑定点组合。

---

## 二、第一性原理

### 2.1 六个基本对象

- **Work（Issue）**：一件具体的、有身份和范围的事。它是实例，不是规则。
- **Phase（阶段）**：Issue 的执行阶段，是工作结构的一层。
- **Task（任务）**：Phase 下可分配、可执行的单元，有自己的四态生命周期。
- **Flow（执行流程）**：一类工作「怎么做」的可复用方法；包含步骤、检查点、工具、输入输出，可能包含拆解建议。
- **Lifecycle（生命周期）**：Issue / Task 的状态机；包含状态、迁移、责任角色、完成确认规则、Issue 级 Review / QA 顺序门禁（0.4.0），以及联调验收与完成确认的边界。
- **Growth（成长）**：Flow 或 Lifecycle 随执行证据发生版本变化。成长发生在规则层，不发生在已经存在的实例上。

### 2.2 两个问题，不能混答

- **生命周期问题**：这件事现在在哪？谁负责？允许做什么？谁有权做联调验收、谁做完成确认？完成后是否归档？
- **执行 Flow 问题**：这件事应该怎么做？分几步？每步的检查点是什么？哪些步骤要拆成可分配的任务？

一个问题不需要另一个问题的答案才能成立：

- 同一个 `coding-flow` 可以服务于 Story，也可以服务于 Bug；生命周期不同，做法可以相同。
- 同一个 Story 生命周期可以先用 `coding-flow`，返工时改用 `bug-fix-flow`；状态语义不变。
- 同一个 Flow 可以在 Issue 级作为主 Flow 生成阶段树，也可以在 Phase / Task 级作为 Sub Flow（子 Flow）使用。

### 2.3 五条推论

1. **Flow 不是状态机。** Flow 的步骤是方法步骤，不是业务状态；步骤完成不等于 Issue 进入 `done`。
2. **Lifecycle 不是方法。** 生命周期只回答位置、责任和完成规则，不规定用 TDD 还是先复现。
3. **Flow 可以生成工作结构，但结构有自己的生命周期。** Flow 步骤可以生成 Phase 或 Task；生成后的 Phase / Task 按生命周期推进，不按 Flow 步骤名推进。
4. **Flow 可以嵌套。** 主 Flow 拆 Issue 的初始阶段；某个阶段或任务可以再绑定一个 Sub Flow（子 Flow）；每个绑定独立固定版本。
5. **完成确认属于生命周期，联调验收属于 Flow。** Flow 的联调 Gate 通过，不等于 Issue `done`；完成确认才是 `accepted -> done` / `reopen` 的生命周期迁移（门禁全部未生效时也可从 `resolved` / `reviewed` 确认）。Issue 级 Review / QA 顺序门禁也属于生命周期层，不属于 Flow 通用角色。

### 2.4 因此

- 一个 Issue 有**一个生命周期版本**，**进入执行后恰好一个 active 主 Flow**，可以有**多个 Sub Flow**。
- 主 Flow 负责提出初始 Phase / Task 切分；Sub Flow 负责某个 Phase / Task 的做法。
- Flow 的版本和 Lifecycle 的版本各自独立；在途实例分别固定。
- 跨版本统计要同时记录 Flow 版本和 Lifecycle 版本，不能把两者混成一个维度。
- Issue 级 Review / QA 门禁是**生命周期层**的顺序门禁；Flow 层只保留任务执行、自测、局部/模块检查与 `integration_acceptance` 联调 Gate，不定义通用 Reviewer / QA 角色（0.4.0 设计基线）。

---

## 三、模型

### 3.1 生命周期

- `lifecycle_defs`：`story`、`bug` 两个生命周期家族。
- `lifecycle_versions`：不可变版本，包含 `digest`、`published_by`、`published_at_ms`。
- `lifecycle_states`：`state_key`、`display_name`、`category`、`responsibility_role`、`is_initial`、`is_terminal`、`archive_on_enter`。
- `lifecycle_transitions`：`transition_key`、`from_state`、`to_state`、`action_key`、`allowed_roles`、`requires_reason`、`requires_evidence`、`requires_all_tasks_resolved`、`guard_key`。
- `issues.lifecycle_version_id`：创建时固定；编辑生命周期只影响新 Issue。
- `issues.completion_policy`：创建时把 `project_default` 解析为 `independent` 或 `human_confirm` 并快照；项目模式后续变化不影响在途 Issue。
- Task 生命周期单独定义，默认四态：`open`、`assigned`、`in_progress`、`resolved`；Task 没有独立验收。
- Issue 默认状态序列十个（0.4.0 设计基线）：`open -> assigned -> in_progress -> resolved -> reviewed -> accepted -> done`，保留 `reopen` / `refused` / `closed`；`resolved` = 执行完成待 Review，`reviewed` = Review pass 待 QA，`accepted` = QA pass 待 Verifier 完成确认。
- `issues.reviewer_uid` / `issues.qa_uid` 是 Issue 级显式角色槽位（不进入 `ROLE_ORDER`，不建通用 `issue_roles` 表）；门禁结论表 `issue_gate_results`（`review` / `qa`，只追加）绑定交付快照，返工后旧 `pass` 失效。

状态、迁移、责任角色、完成策略，以及 Issue 级 Review / QA 门禁与门禁开关都属于这一层，不属于任何 Flow。

### 3.2 执行 Flow

- `flow_defs`：流程身份。
  - `flow_id`、`flow_key`、`name`、`scope`（system/project）、`project_id`。
  - `bootstrap_capability`：`issue`、`phase`、`task`、`any`；表示这个 Flow 通常从哪一层开始使用，是能力提示，不是硬类型。
- `flow_versions`：不可变版本。
  - `flow_version_id`、`flow_id`、`version`、`state`（draft/active/retired）、`digest`。
  - `steps_json` 或 `flow_version_steps` 子表。
  - `published_by`、`published_at_ms`。
- `flow_version_steps`：Flow 的步骤定义。
  - `step_key`、`parent_step_key`、`sort_order`、`step_kind`。
  - `step_kind`：`phase`（生成阶段）、`task`（生成任务）、`checkpoint`（质量门禁，不生成状态）、`activity`（执行动作，不单独建任务）。
  - `gate_kind`：当 `step_kind=checkpoint` 时区分 `review`（步骤内的局部/模块检查，可作为返工回路）和 `integration_acceptance`（联调验收门禁）。**Flow 的 `gate_kind=review` 与 Issue 级 Review 门禁同名不同层**：前者只看本步骤/本模块，后者看整个 Issue 的交付，只能由 Lifecycle 层判定。
  - `depends_on`、`rework_to`、`parallel_group`、`join_policy`、`assignee_role`、`checkpoint`、`gate_policy`、`tools`、`inputs`、`outputs`、`task_templates`、`estimated_duration`。
  - `depends_on` 只表达初始执行的偏序，必须无环；`rework_to` 表达返工回路，允许有环，但不参与初始解锁。
  - `task_templates` 允许一个阶段预置多个任务（如模型阶段的高模、低模、UV、烘焙、贴图），实例化后可增删。
- Flow 不包含 `issue_state_schema`、`completion_policy`、完成确认角色；这些属于 Lifecycle。联调验收人（Integrator）是 Flow 角色，不是完成确认人。Issue 级 Review / QA 门禁也不属于 Flow：Flow 层只保留**任务执行、自测、局部/模块检查、`integration_acceptance` 联调 Gate**；`reviewer_uid` / `qa_uid` 是 Issue 级显式槽位，不在 Flow 步骤的 `assignee_role` 里（0.4.0 设计基线）。

### 3.3 绑定：唯一主 Flow + 子 Flow

`flow_bindings` 把某个 Flow 版本绑定到某个作用域。绑定必须区分主次，不能平铺。

- 字段：`binding_id`、`issue_id`、`binding_role`（`primary` / `sub`）、`scope_kind`（`issue` / `phase` / `task`）、`scope_id`、`flow_version_id`、`flow_digest`、`state`（`active` / `superseded`）、`origin`（`native` / `legacy` / `migrated`）、`bound_by`、`reason`、`created_at_ms`、`superseded_at_ms`。
- **Primary Flow（主 Flow）**：
  - 每个 Issue 最多一个 active 主 Flow；进入 `assigned` / `in_progress` 时必须恰好有一个。`binding_role=primary` 且 `scope_kind=issue`。
  - 主 Flow 负责生成 Issue 的初始 Phase / Task 切分；它是执行阶段划分的唯一来源。
  - 主 Flow 必须具备 `bootstrap_capability=issue` 或 `any`；只能在 Phase / Task 级使用的 Flow 不能当主 Flow。
  - 数据库用部分唯一索引兜底：`(issue_id) WHERE binding_role='primary' AND state='active'`。
- **Sub Flow（子 Flow）**：
  - `binding_role=sub`，作用域只能是 `phase` 或 `task`。
  - 子 Flow 只负责该阶段/任务内部的做法，可以生成子任务、检查点或联调 Gate；不能改变 Issue 生命周期，也不能改变主 Flow 已经切好的阶段边界。
  - 每个 Phase / Task 作用域最多一个 active 子 Flow；需要多段方法时，在一个子 Flow 内编排，不由多个子 Flow 抢同一作用域。
- 主 Flow 的 `step_kind=phase` 生成 Phase；`step_kind=task` 生成 Task；`checkpoint` 成为 Phase 的检查点；`activity` 只作为执行说明，不生成结构。
- 版本固定：每个绑定固定自己的 `flow_version_id` / `flow_digest`；Flow 编辑不影响在途绑定。
- 业务线只提供候选集与默认值，最终必须收敛到一个主 Flow；`flow-selector` 多命中时由人选择，不自动并绑多个主 Flow。
- 新建 Issue 时通常原子绑定主 Flow；允许先建裸 Issue（未绑定），但在绑定主 Flow 前不能进入 `assigned` 或 `in_progress`。
- 更换主 Flow 必须显式迁移：新增主 Flow 绑定，旧绑定标 `superseded`；未开始执行时可以直接切换，已开始执行时必须带阶段/任务迁移方案。不得原地改历史绑定。
- 子 Flow 可以独立新增或替换，不因主 Flow 版本变化而自动漂移；主 Flow 变更也不自动重绑子 Flow。

错误码：`primary_flow_required`、`primary_flow_conflict`、`primary_flow_scope_invalid`、`sub_flow_scope_invalid`、`sub_flow_conflict`、`flow_binding_superseded`。

### 3.4 工作结构

- `issues` 是工作项；`flow_phases` / `flow_tasks` 是实例结构。
- Phase 状态由三部分组成：Phase 下 Task 集合、Phase 间依赖/汇合、检查点结果；不单独定义一套可编辑状态机。
- Phase 级别的 `awaiting_approval` 是审批态，不是业务状态；审批通过后回到 `in_progress`，不能由任务完成自动冲掉。
- Task 使用自己的四态生命周期；`blocked` 由未满足的依赖推导，不新增第五个状态。
- Flow 的 `step_kind` 决定生成什么结构，不决定状态名。
- 同一步骤可以在不同 Flow 里是 Phase 或 Task；以 `step_kind` 为准，不以步骤标题为准。

### 3.5 验收分层（局部检查 + 联调验收 + Issue 级门禁 + 完成确认）

完成判定不是单一动作，按层级分为五层（第 3 / 4 层为 0.4.0 设计基线）：

1. **Task completion（任务完成）**：Task 到 `resolved`，交付物提交。只表示这一步做完了。
2. **Flow 内检查与 Integration acceptance（局部检查 + 联调验收）**：Flow 的检查点（`gate_kind=review` 做局部/模块检查，`integration_acceptance` 做联调验收）检查多个 Task / 多个角色的产出能否协同工作。它是 `step_kind=checkpoint` + `gate_kind=...`，可以 `pass` 或 `rework`；不通过时按 `rework_to` 指定返工目标。它不改变 Issue 状态。
3. **Issue-level Review（Issue 级 Review 门禁，0.4.0）**：生命周期层的第一道顺序门禁，判定人是 Issue 槽位 `reviewer_uid`；以所有必需 Task `resolved`、必需联调 Gate `pass` 为前提（即 Issue 已到 `resolved`）。`pass` 使 Issue 进入 `reviewed`，`rework` 使其进入 `reopen`。
4. **Issue-level QA（Issue 级 QA 门禁，0.4.0）**：生命周期层的第二道顺序门禁，判定人是 Issue 槽位 `qa_uid`；以 Review 已通过（或按策略跳过）为前提。`pass` 使 Issue 进入 `accepted`，`rework` 使其进入 `reopen`。
5. **Completion confirmation（完成确认）**：Issue 从 `accepted`（或门禁全部未生效时的 `resolved` / `reviewed`）到 `done`（通过）或 `reopen`（打回）的生命周期迁移。它才是最终收口，由 Verifier 或人类 Issue owner 执行。

对应关系：

- `resolved` 的含义是：**执行完成、联调验收通过，等待 Review 门禁（或其后的 QA / 完成确认）**。
- `reviewed` 的含义是：**Issue 级 Review 通过，等待 QA 门禁**。
- `accepted` 的含义是：**Issue 级 QA 通过，等待完成确认**。
- `in_progress -> resolved` 的守卫：所有必需 Task `resolved`，所有必需的联调验收 Gate 已 `pass`；没有 Gate 的 Flow 视为空真。Gate 声明取绑定时刻快照，快照判不出来（模板缺失 / 解析失败 / 版本不可反查）⇒ 阻断，不回落成空真。
- 联调验收失败时，Issue 仍是 `in_progress`；目标任务 `reopen`，下游任务重新阻塞。
- Issue 级 Review / QA 不通过时：Issue `reopen` 回到 `in_progress`，按返工边重新执行并联调；重过联调后重新按 Review → QA 顺序过门。
- 完成确认失败时，Issue `reopen` 回到 `in_progress`，按返工边重新执行并联调。
- 联调验收人（Integrator）是 Flow 角色，不是 Lifecycle 角色；Flow 的局部检查/联调结论不能替代 Issue 级 `reviewed` / `accepted`。
- Reviewer / QA 是 Issue 级门禁角色（显式槽位 `reviewer_uid` / `qa_uid`），属于 Lifecycle 层，不是 Flow `assignee_role`，不进入 `ROLE_ORDER`，不写 `done`。
- 完成确认人（Verifier）是 Lifecycle 角色；协作模式必须独立于经办人，个人模式投影为**人类提出者 / 人类 Issue owner**（agent 不能验收）。
- 多个检查点（主美评审、策划配置确认、QA 回归）都可以是 Flow Gate；最终只有一个 Lifecycle 迁移。
- **事后门禁判定（late verdict，0.8.3 · #434）**：`resolved -> reviewed` / `reviewed -> accepted` 仍是门禁写状态的唯一路径；`done` 之后要「现在」对冻结快照做一次真实判定，走专用端点 `POST /v1/issues/{issueId}/gates/{gateKey}/late-verdicts`，只追加一条 `verdict_origin='late'` 的 `pass` 结论（不改状态 / 快照 / 时间戳）。它是显式的事后判定 —— 不是「当时已过门」，不解除版本发布守卫（见 [工作项状态与角色](work-item-status-and-roles.md) §8.18）。

Flow 不能直接写 `done`，也不能把 `resolved` 当成 `done`；Lifecycle 不能替 Flow 做联调判断，只能要求“联调 Gate 已通过”这一证据。

**实现现状（036 阶段 4 + 上线前补口 + 验收卡）**：第 2 层与 `in_progress -> resolved` 守卫已落地（`flow_gate_results` 只追加结论、`gate_mode=none` 空真放行、`integration_gate_required` / `integration_gate_failed` / `not_integrator` / `rework_target_required` 四个错误码可达）；返工只 `reopen` 目标 Task 并让下游重新阻塞，Issue 仍 `in_progress`。**第 1 层的两个老入口也已收口**（上线前补口）：工具层 `story_flow(action='complete')` 与命令层 `flow.commands.complete` 都走 `flow.completion.resolve_issue`，守卫通过后写 `resolved`，**不再有任何路径新写 `done`**（调用方仍传 `done` 只当动作名，落点一样是 `resolved`）。完成确认层（`resolved -> done` 完成确认 / `reopen` 打回；0.4.0 门禁生效时从 `accepted` 确认）已由 `flow.lifecycle_actions.confirm_done` / `reopen_resolved` 落地；执行完成后发**验收授权卡**（`story.complete`），人类确认才 `done`，打回回 `in_progress`；`/验收` 是人类显式兜底命令。**0.4.0 已落地**：Issue 级 Review / QA 门禁、`reviewed` / `accepted` 状态、`reviewer_uid` / `qa_uid` 槽位（迁移 `054_issue_review_qa_gates.sql`）与项目级 / Issue 级门禁开关（迁移 `055_project_gate_switches.sql`）；两道门禁默认关闭，缺省路径仍是 `resolved -> done`。

### 3.6 PR 位置：Issue 级集成产物（0.4.0 设计基线）

- **归属**：PR 是 Issue 级集成产物，**不是** Task、不是 Flow 步骤、也不是门禁状态；不建 Task 级 PR 状态字段，PR 引用作为证据挂在交付 / 门禁结论上（`snapshot_ref` / `evidence`）。
- **默认一 Issue 一个集成 PR**：代码类默认一个 Issue 对应一个集成 PR；也允许一对多（多仓库、拆分变更），但多 PR 仍以 Issue 为整体单位做 Review / QA。
- **默认流水线**：
  1. `in_progress`：可开 draft PR；Task 内自测与 Flow 局部/模块检查照常进行；PR 不是 Review 的起点。
  2. `resolved`：所有必需 Task `resolved` + 必需联调 Gate `pass`；集成 PR 进入 ready（非 draft），登记到 Issue 交付证据。
  3. Review：Reviewer 审查 PR diff + 证据 + 集成产物快照；`pass` ⇒ `reviewed`。
  4. 合并：Review 通过后用 rebase 合并 PR（保持线性历史，不产生 merge commit；合并后按需复验）；Issue 保持 `reviewed`。
  5. QA：QA 在**合并后的集成产物 / staging** 上验证；`pass` ⇒ `accepted`。
  6. Verifier 完成确认 ⇒ `done`。
  7. QA 失败 / Review 失败 / Verifier 打回 ⇒ `reopen` → `in_progress`；修 PR 后重新从 Review 开始，旧 `pass` 失效。
- **策略变体**：若项目要求 QA 在合并前执行，可作为项目策略变体；默认推荐「Review 通过后合并、QA 验证合并后产物」，因为 QA 要验证真正可交付的集成结果。
- **不能替代门禁**：PR 级 review（行评论 / 局部审查）不能替代 Issue 级 `reviewed` 门禁；多 PR 必须整体通过 Review 与 QA。PR 不参与状态迁移守卫，守卫只看 `issue_gate_results` 与 `issues.status`。

### 3.7 Review / QA 开关与动态调整（0.4.0 设计基线）

- **项目级**：`projects.review_required`、`projects.qa_required`（布尔，默认 `false`）；项目管理员（`maintainer` / `owner`）维护；修改写 `project.gate_policy_changed`。
- **Issue 级**：`issues.review_policy`、`issues.qa_policy` ∈ `inherit`（默认）/ `require` / `skip`；由项目管理员修改并带 `reason`；普通经办人不能跳过门禁（403 `forbidden_role`）；修改写 `issue.gate_policy_changed`。
- **有效策略**：Issue 覆盖非 `inherit` 时取覆盖值（`require` ⇒ 生效；`skip` ⇒ 不生效），否则取项目开关（`true` ⇒ 生效；`false` ⇒ 不生效）。有效策略在 Issue 到达各门禁时按当时值判定，不随 Flow 绑定快照固定。
- **动态调整规则**：
  - 已通过的门禁是历史事实，不因后续关闭而撤销；关闭只影响尚未判定的门禁；
  - 尚未判定的门禁遇有效策略为不生效 ⇒ 写 `decision=skipped`（actor、reason、策略来源 `project` / `issue`），**不进入对应 pass 状态**；
  - 状态只表示**最后通过的 Gate**：Review 跳过、QA 生效时 Issue 留在 `resolved` 等 QA，QA `pass` 后直接到 `accepted`；两道都跳过时留在 `resolved`，由 Verifier 确认到 `done`；
  - 已越过的门禁后续再开启不追溯；只对新 Issue 或显式 `reopen` 后生效；
  - 显式事后判定也不是追溯：late verdict 是持判定权的人**现在**做的一次新判定，会令当前快照该门禁的配置层生效（`configured_required`）并改变读面 `required` / `skipped` 投影（`skipped` 行不改写、仍是历史），见 §3.5 与 [工作项状态与角色](work-item-status-and-roles.md) §8.18；
  - 策略变更写 domain event：actor、old/new、reason、effective policy（见 [工作项状态与角色](work-item-status-and-roles.md) §3.5）。

---

## 四、现有 Flow 对照

### 4.1 全部是执行 Flow

现有 `src/shepherd/skills/*/SKILL.md` 里有 15 个声明了 `process_contract.generates_flow` 的 Flow。**它们全部是执行 Flow，不是 Issue 生命周期。**

- 顶层能力较强的 9 个：`coding-flow`、`bug-fix-flow`、`ops-flow`、`test-flow`、`prototype-flow`、`create-agent-flow`、`migrate-agent-flow`、`create-flow`、`architecture-review-flow`。
- 更适合作为 Sub Flow 的 5 个：`code-review-flow`、`create-feishu-doc-flow`、`memory-confirm-flow`、`shared-memory-read-flow`、`shared-memory-write-flow`。
- `flow-selector` 是选择器，不是 Flow 家族。
- `ops-check` 是 business line 装配，引用 `ops-flow` 骨架加环境清单，不是新 Flow。

`process_contract.auto_story` 是**流程候选标记**，不是 Flow 类型，也不是「自动建 Issue」开关：它只说明该 Flow 的关键词命中时进入 hook 候选，由模型结合上下文判断是否真的创建 Issue。一个 `auto_story=false` 的 Flow 也可以在 Phase / Task 级使用；一个 `auto_story=true` 的 Flow 也可以作为 Sub Flow。

### 4.2 逐个对照

**顶层能力较强的 9 个：**

- `coding-flow`：五步（对齐、规划、分解、实现、交接）；可以在 Issue 级作为主 Flow 生成五阶段结构，也可以在“实现”阶段作为 Sub Flow。它不定义 Story 状态。
- `bug-fix-flow`：四步（复现、根因、修复、回归）；是 Bug 的执行方法，不是 Bug 生命周期。Bug 生命周期由 `bug` lifecycle version 定义。
- `ops-flow`：三步（准备、执行、汇报）；可以作为 Issue 级运维流程，也可以作为任务流程。
- `test-flow`：四步（对齐、用例、执行、报告）；可以作为独立测试 Issue 的主 Flow，也可以作为 coding-flow 的验证阶段 Sub Flow。
- `prototype-flow`：三步（脚手架、运行、决策）；适合作为 Issue 级快速验证流程。
- `create-agent-flow`：六步（身份、Profile、soul、飞书、注册、上线）；适合作为 Issue 级智能体创建流程。
- `migrate-agent-flow`：五步（盘点、迁移、调度、切换、验证）；适合作为 Issue 级迁移流程。
- `create-flow`：六步（确认、生成、填充、校验、注册、交付）；是“创建 Flow 的 Issue”的执行方法，使用 story 生命周期。
- `architecture-review-flow`：三步（扫描、深挖、报告）；只读分析，既可作为 Issue 级主 Flow，也可作为 coding-flow 的审查 Sub Flow。

**适合 Sub Flow 的 5 个：**

- `code-review-flow`：四步审查（设计一致性、接口契约、测试覆盖、合规），通常绑定在 coding-flow 的审查阶段。
- `create-feishu-doc-flow`：五步文档创建（确认、预处理、创建、权限、汇报），通常绑定在某个任务或阶段。
- `memory-confirm-flow`：四步记忆确认（查找、确认、晋升、告知），是工具型 Sub Flow。
- `shared-memory-read-flow`：三步共享记忆读取（查询、空结果、汇报），是工具型 Sub Flow。
- `shared-memory-write-flow`：五步共享记忆写入（范围、提取、写入、验证、记录），是工具型 Sub Flow。

**Meta 与 Business Line：**

- `flow-selector`：一步“分析任务 → 绑定 Flow”；是选择策略/命令，不是 Flow 家族，不进入 `flow_defs`。
- `ops-check`：`business_line` 装配，`skeleton: ops-flow`，按 linux/windows 注入 checklist；不是新 Flow。

### 4.3 对照结论

- 15 个 Flow 不是 15 套生命周期；生命周期只有 story / bug 两族。
- 9 个可作主 Flow 的执行 Flow 可以生成 Issue 的阶段/任务树，但生成后仍按 Issue 生命周期推进。
- 5 个 Sub Flow 不拥有 Issue 状态；它们可以拥有自己的步骤进度，但最终只提供检查点和证据。
- `bug-fix-flow` 与 `bug` 生命周期是**组合关系**，不是同一个东西。
- 现有 `issue_flow_bindings` 是一 Issue 一 Flow 的绑定；新模型需要允许一个 Issue 有多个绑定，按 `binding_role` 区分主 Flow 和 Sub Flow，按 `scope_kind` 区分作用域。
- 生产库 31 条绑定全部是空版本/空摘要的 legacy 行，108 条 Issue 没有 flow；迁移必须保留 `legacy` / `unbound`。

### 4.4 与现有版本快照的关系

现有 `issue_flow_bindings` 已经在绑定行上固定 `flow_version` / `flow_digest`；`flow-engine.md` 明确说“不为版本另建表”。新设计应扩展它，而不是另造一个版本指针：

- 第一版保留 SKILL.md 为权威源，在 `process_contract` 增加 `steps` 的结构化声明；解析后把步骤/检查点摘要与 `flow_version` / `flow_digest` 一起写入绑定行。
- 需要多作用域时，把 `issue_flow_bindings` 扩成 `flow_bindings`：增加 `scope_kind`、`scope_id`，旧行回填 `scope_kind=issue`。
- 如果未来做可视化编辑，再引入 `flow_versions` 作为发布注册表；绑定只保留一个权威指针，另一个只做审计快照，不能两个都可写。
- 不要给 Flow 加 `issue_state_schema`；那会让 Flow 重新变成生命周期。

### 4.5 需求样例：3D 角色与玩法系统

先给结论：这两个需求都走 `story` 生命周期，差异全部在 Execution Flow。**阶段不是生命周期状态，返工也不是 Issue 状态。**

#### A. 3D 角色资源开发

**生命周期：**

- Issue 创建后进入 `open`；分配后 `assigned`；开始制作后 `in_progress`。
- 原画、模型、动作、特效、策划配置这些生产阶段全部在 `in_progress` 之内；阶段推进不改变 Issue 状态。
- 生产任务完成、联调验收通过后，经办人把 Issue 迁移到 `resolved`，表示“执行完成、等待 Issue 级门禁或人类验收”。
- 完成确认发生在 `resolved` 之后（0.4.0 门禁生效时先过 Issue 级 Review → QA，到 `accepted` 再确认）：通过后 `done`；打回 `reopen`，回到 `in_progress`。

**执行 Flow：`3d-character-resource-flow`**

阶段图：

- `原画设计` → `模型制作`
- `模型制作` → `动作制作`
- `模型制作` → `特效制作`（与动作制作并行）
- `动作制作` + `特效制作` → `策划配置`
- `策划配置` → `联调验收`（执行阶段 + Gate：检查多角色产出能否协同工作）

返工边：

- `策划配置` → `动作制作` / `特效制作`：配置时发现动作或特效不匹配。
- 完成确认打回（Lifecycle `reopen`）→ 原画设计 / 模型制作 / 动作制作 / 特效制作 / 策划配置：具体目标由打回原因选择；Flow 的 `rework_to` 只声明允许的回归目标。
- `动作制作` ↔ `特效制作`：联调时互相调整。

任务模板：

- 原画设计：三视图、比例、配色、风格确认。
- 模型制作：高模、低模、UV、烘焙、贴图、骨骼。
- 动作制作：idle、run、attack、hit、death、与特效联调。
- 特效制作：技能特效、受击特效、环境特效、与动作联调。
- 策划配置：角色表、技能表、资源表、动画状态机。
- 联调验收：完整性、表现、性能、配置正确性。

角色：

- Flow 定义 `assignee_role`：原画、模型、动作、特效、策划、联调验收。
- Lifecycle 定义责任角色：经办人、完成确认人、Issue owner。
- “原画师”不是生命周期角色；“联调验收人”也不是完成确认人。

这个例子里最关键的一点：

> `联调验收` 是 Flow 的执行门禁，不是 Issue 状态。
> 联调验收通过后，Issue 进入 `resolved`；0.4.0 门禁生效时先过 Issue 级 Review / QA 到 `accepted`；最终由人类 owner 或独立完成确认人确认到 `done` / 打回 `reopen`。

#### B. 玩法系统功能开发

**生命周期：** 同样是 `story`，不新增状态。生产任务完成、联调验收通过后进入 `resolved`；完成确认通过 `done`，打回 `reopen`。

**执行 Flow：`gameplay-feature-flow`**

阶段图：

- `功能开发` 与 `界面制作` 并行（默认并行；如果界面依赖功能协议，可加依赖边）
- `功能开发` + `界面制作` → `策划配置`
- `策划配置` → `联调验收`（执行阶段 + Gate：检查功能、界面、配置能否协同工作）

返工边：

- `策划配置` → `功能开发` / `界面制作`：配置时发现功能或界面缺参数。
- 完成确认打回（Lifecycle `reopen`）→ 功能开发 / 界面制作 / 策划配置：具体目标由打回原因选择。

任务模板：

- 功能开发：服务端逻辑、客户端逻辑、协议、单元测试、联调。
- 界面制作：布局、交互、动效、多分辨率适配。
- 策划配置：数值表、开关、掉落、活动配置。
- 联调验收：功能验收、回归、性能、配置检查。

角色：

- 程序、UI、策划、QA、联调验收人。
- 这些是 Flow 的 `assignee_role`，不是 Lifecycle 的状态角色。

#### C. 两个例子的共同规律

1. **阶段图不是状态机。** 阶段图表达“先做什么、什么可以并行、什么要汇合”；状态机表达“这件事现在在哪、谁负责、能不能完成”。
2. **返工是边，不是状态。** `depends_on` 只描述初始执行的偏序，必须无环；`rework_to` 描述返工回路，允许有环，但不参与初始解锁。
3. **Phase 状态是推导出来的。** 由任务集合、阶段依赖/汇合、检查点结果共同推导；`awaiting_approval` 是审批态，不是业务状态。
4. **Task 的 `blocked` 是推导态。** 依赖未满足就是 blocked，不新增第五个任务状态。
5. **联调验收可以有多个检查点，但只有一个生命周期迁移。** 主美评审、策划配置确认、QA 回归都可以是 Flow 里的检查点/审批任务；最终完成确认（0.4.0 门禁生效时在 Issue 级 Review / QA 之后）仍由 Lifecycle 的完成确认人执行。
6. **如果两个需求的“允许迁移/责任角色/终态语义”真的不同，才需要生命周期变体。** 仅阶段不同，不需要新生命周期；这两个例子都不需要。

#### D. 当前引擎缺口（只读核对，本轮未改代码）

- ~~`flow_phases` 目前只有 `sequence`；`refresh_phase_statuses` 只按顺序解锁 `i+1`，
  不支持并行分支和汇合。~~ **已落地（036 阶段 3）**：阶段间依赖是
  `flow_phase_edges` 的显式边，`refresh_phase_statuses` 改为依赖驱动。
  见 [阶段图](flow-phase-graph.md)。
- ~~`task_dependencies` 表存在，但代码里没有写入方；`create_issue` 的 `phases` 入参
  只有 `title` / `tasks[].title` / `assignee`，不能声明依赖。~~ **已落地（036 阶段 3）**：
  `phases[].depends_on` / `tasks[].depends_on` 会写边与任务依赖，未满足的依赖
  在读面是 `blocked`、在 `claim` 是 409。
- `flow_tasks` 没有 `flow_binding_id`、`assignee_role`、`step_kind`、`attempt` 等字段，
  嵌套 Flow 生成的任务无法区分来源。
- `record_verdict` 仍会把任务置 `done`，与“任务四态、无任务级验收”冲突，需要迁移时一起处理。
- `phase_approval` 已有 `awaiting_approval`，可以承载美术评审/策划配置确认，但还没有“多个审批人”“驳回后按返工边回到哪”的完整语义。
- ~~建议新增 `flow_version_edges`（`edge_kind=depends_on/rework/handoff`）、Phase 级依赖和 `flow_gate_results`（`gate_kind=integration_acceptance`、`decision=pass/rework`、`rework_targets`），不要只把图塞进 JSON。~~ **阶段依赖部分已落地（036 阶段 3）**：实际表名是实例级的 `flow_phase_edges`（`edge_kind` 同上），`flow_gate_results` 属阶段 4。见 [阶段图](flow-phase-graph.md)。
- ~~当前 `projects` 没有 `operating_mode`~~ **已落地**：`projects.operating_mode`（`solo` 个人 / `team` 协作，默认 `solo`，老库由 `ensure_schema()` 补列）、读面投影与 `PATCH /v1/projects/{projectId}`（maintainer，#110 起；此前为 owner）已上线。**模式语义已开始被消费（037 基座）**：`create_issue` 在同一事务里按项目模式解析一次完成策略并快照到 `issues.completion_policy`（`team` ⇒ `independent`、其余 ⇒ `human_confirm`），在途 Issue 不再随项目模式变化；**策略尚未被执行**（`resolved -> done/reopen` 完成确认、归档守卫仍未落地）。`issues` 已带 `lifecycle_version_id` / `completion_policy` / 角色与时间留痕列，但 `lifecycle_versions` 表族未建 ⇒ `lifecycle_version_id` 现状是空串（未版本化）；`issues.status` 仍是硬编码字符串。
- 当前生产库 139 条 Issue 全部是 `story`，状态只有 `archived` / `done` / `in_progress` / `open`；没有 Bug 生命周期样本，也没有联调验收记录。
- 单人模式没有“人类完成确认”的独立记录；`record_verdict` 仍可能把任务级验收当成完成。

这些缺口不改变上面的模型；它们说明“模型成立”和“引擎能表达”之间还差一层实现。

---

## 五、成长

### 5.1 两条独立的成长线

- **Flow 成长**：改步骤、检查点、拆解方式、工具；发布新 Flow 版本；新绑定使用新版本，在途绑定固定。
- **Lifecycle 成长**：改状态、迁移、角色、完成策略；发布新 Lifecycle 版本；新 Issue 使用新版本，在途 Issue 固定。

两条线可以有各自的反馈回路，但不再争夺同一个版本时钟。

### 5.2 反馈信号

- Flow：哪一步最常卡住、哪个检查点总被跳过、任务拆得过粗/过细、阶段周期、返工点。
- Lifecycle：`reopen` / `refused` / `closed` 比例、Issue 级 Review / QA 返工率与门禁等待、联调验收与完成确认等待、个人/团队完成差异、归档质量。

### 5.3 指标口径

- Flow 版本和 Lifecycle 版本是两个分析维度；不要把不同 Flow 的完成率直接相加。
- 跨版本用状态 `category` 和 `transition_key`，不用原始 `state_key`。
- 归档样本必须纳入分析，否则只看到在途样本。

### 5.4 编辑边界

- Flow 可编辑：步骤、顺序、检查点、工具、拆解建议、标签。
- Lifecycle 可编辑：状态显示名、顺序、颜色、迁移、角色、原因/证据要求、完成策略。
- 已发布版本不可变；`state_key`、`transition_key` 不能原地改名。
- Flow 编辑不能改变 Issue 的可用状态迁移；Lifecycle 编辑不能改变 Flow 的步骤。

---

## 六、接口

- `GET /v1/flows?project_id=...`：可用执行 Flow 列表。
- `GET /v1/flows/{flowId}/versions/{version}`：返回步骤、检查点、工具、digest；不返回 Issue 状态。
- `GET /v1/lifecycles/{type}/versions/{version}`：返回状态、迁移、角色、完成策略；不返回执行步骤。
- `GET /v1/issues/{issueId}`：返回 `lifecycle_version`、`status`、`available_actions`、`flow_bindings`、`primary_flow`、`archived_at`、`completion_policy`。
- `POST /v1/issues/{issueId}/flow-bindings`：body 必须带 `binding_role`（`primary` / `sub`）、`scope_kind`、`scope_id`、`flow_version_id`；主 Flow 只能有一个，Sub Flow 只能绑 Phase / Task。
- `POST /v1/issues/{issueId}/flow-bindings/{bindingId}/supersede`：显式停用旧绑定，换主 Flow 或替换 Sub Flow 时使用。
- `POST /v1/issues/{issueId}/transitions/{actionKey}`：按 Lifecycle 版本校验状态迁移。
- `POST /v1/issues/{issueId}/review` / `POST /v1/issues/{issueId}/qa`：Issue 级门禁判定（0.4.0 设计基线；接口、错误码与事件见 [工作项状态与角色](work-item-status-and-roles.md) §六）。
- `PATCH /v1/issues/{issueId}/gate-policy` 与项目级 `PATCH /v1/projects/{projectId}`：修改 Issue / 项目门禁策略（0.4.0 设计基线）。
- `PATCH /v1/tasks/{taskId}` / `PATCH /v1/phases/{phaseId}`（0.5.3 · 已落地）：只改步骤标题（body 白名单只认 `title`，`If-Match` 乐观锁，同值 no-op），口径见 [工作项状态与角色](work-item-status-and-roles.md) §8.10。
- Flow 绑定和状态迁移是两个接口，不能用一个 `PATCH status` 同时表达。

**实现现状（生命周期基座 · 公开接口）**：

| 接口 | 状态 | 口径 |
| --- | --- | --- |
| `POST /v1/issues/{issueId}/flow-bindings` | 已落地 | 版本在写入那一刻从模板解析成绑定行的一级事实；`flow_version` / `flow_digest` 给了就必须与当前一致（409 `flow_version_mismatch`）；模板缺失 404 `flow_template_not_found`；声明判不出来 409 `flow_binding_unresolved` |
| `POST /v1/issues/{issueId}/flow-bindings/{bindingId}/supersede` | 已落地 | 只写 `state` + 停用时刻，版本与摘要一个字不改；重复停用 409 `flow_binding_superseded` |
| `POST /v1/issues/{issueId}/flow-bindings/{bindingId}/gates/{gateKey}/decisions` | 已落地（阶段 4） | 只追加结论；`pass` 不写 `done` |
| `POST /v1/issues/{issueId}/transitions/{actionKey}` | 已落地 | `actionKey ∈ start / resolve / confirm / reopen`，分派到既有命令（`start` / `complete` / `verify`），不另写一套判定 |
| `GET /v1/issues/{issueId}` 的 `available_actions` | 已落地 | **状态级**动作清单（含 `to_status` / `requires_reason`）；调用方权限由写入时判，读面不承诺 |
| `GET /v1/flows` · `GET /v1/lifecycles/...` | 未落地 | 等 `flow_defs` / `lifecycle_*` 表族 |

换绑走 `POST .../flow-bindings` 的 `supersede_binding_id`：同一事务里旧行停用、新行落库，
任一步失败整体回滚。绑定行只新增与停用，不原地改。

---

## 七、迁移顺序

1. 建 `lifecycle_defs` / `lifecycle_versions` / `lifecycle_states` / `lifecycle_transitions`，种子 `story`、`bug`（初始状态相同，分别版本化）。**（未落地）**
2. `issues` 加 `lifecycle_version_id`、`completion_policy`、`archive_reason`、`archived_by`。**（已落地：037 基座）** 实现见 `flow/db.py::_RUNTIME_COLUMN_DDL`（老库幂等补列）与 `flow/lifecycle_policy.py`（创建时解析，`solo` ⇒ `human_confirm` / `team` ⇒ `independent`，不存 `project_default`）；读面见 `api/reads.py::_issue_row`。历史行留空 = 未快照，不按当前模式倒推。**未落地**：完成确认（`resolved -> done/reopen`）与归档守卫消费这个快照。
   `projects` 加 `operating_mode DEFAULT 'solo'` ~~**（未落地）**~~ **已落地**：建表带 CHECK（仅新建库）、老库走 `_RUNTIME_COLUMN_DDL` 补列（无 CHECK ⇒ 应用层校验 + 读侧兜底），见 `flow/projects.py` / `api/reads.py::_project_row`。
3. 现有 Issue 按 `type` 绑定默认生命周期版本；旧状态原值保留，历史状态映射为 legacy。**（未落地）**
4. ~~把 `issue_flow_bindings` 扩成 `flow_bindings`~~ **已落地（036 阶段 1）**：表名不变（仍是 `issue_flow_bindings`，扩六列），旧行机械回填 `binding_role='primary'`、`scope_kind='issue'`、`state='active'`、`origin='legacy'`；空版本/空摘要标 `legacy`；无绑定 Issue 标 `unbound`；确认无重复主 Flow 后再建两条部分唯一索引。见 [绑定主次模型](flow-binding-roles.md)。
5. 建 `flow_defs` / `flow_versions` / `flow_version_steps`（或在现有 SKILL.md 解析结果上扩展），先把 15 个 Flow 注册为执行 Flow；不要给它们建生命周期。**（未落地）**
6. ~~Task 增加 `assigned` / `resolved`；`open+assignee` 回填 `assigned`；历史 `done` 标 `legacy_done`。~~ **已落地（036 阶段 4）**：`TASK_STATES` 四态 + `legacy_done` 历史保留名，一次性回填由 `schema_flags.task_four_state_v1` 标记保证只跑一次。
7. `archived` 行先标 `legacy_archived`，不直接算 `done`；按证据分批映射。**（未落地）** 现状：历史 `archived` 原值保留，读侧不当 `done`。
8. 读接口先返回 lifecycle 与 flow_bindings；写接口接统一迁移入口；最后移除 `archived` 业务状态。**（未落地）**

阶段图/任务模板的落地顺序：先建 `flow_version_edges`、`flow_gate_results` 和 Phase 级依赖，再扩 `create_issue` 的 `phases` 入参（依赖、角色、step_kind、task_templates），再改 `refresh_phase_statuses` 为依赖驱动，最后接返工命令；不要先改状态机。**已落地（036 阶段 3 + 阶段 4）**：表名是实例级的 `flow_phase_edges`（不是 `flow_version_edges`）与 `flow_gate_results`。

### 7.1 生产库副本演练（036 阶段 5 · 迁移上线前的对账方式）

`flow.db` 的表由 `ensure_schema()` 幂等自愈，不在启动时跑迁移文件 ⇒ 「这份代码放到生产库上会改什么」必须**在副本上先演练**，不能在唯一的库上试。演练脚本：`scripts/flow-db-migration-rehearsal.py`（只读源 + 只写副本 + 自动对账，退出码即结论）。步骤：

1. 用 SQLite backup API 把生产 `flow.db` 只读复制到临时文件（源连接 `mode=ro`，不取写锁）；
2. 在副本上连跑两次 `ensure_schema(copy_path)`；
3. 对账四组数：`issues` 行数、`flow_tasks` 行数、`issue_flow_bindings` 行数、无绑定 Issue 数；再对账 `issues.status` 分布与「绑定行原有的列内容摘要」；
4. 幂等判据：第二次 `ensure_schema()` 后**逐表行摘要零变化**、行数零变化；
5. 生产库自证未写：演练前后 `flow.db` 的 size / mtime / sha256 必须完全一致。

实测（2026-11-29，代码 036 阶段 4 提交）：

- 迁移前后 `issues` 139、`flow_tasks` 182、`issue_flow_bindings` 31、无绑定 Issue 108 —— 四个数**全部不变**；
- 只有两条**声明过**的机械改写：`flow_tasks` 156 条 `done -> legacy_done`、9 条 `open+assignee -> assigned`；
- `issue_flow_bindings` 31 行原文不动，四列回填后全部为 `primary` / `issue` / `active` / `legacy`；每 Issue 的 active primary 最大条数 = 1（唯一索引可建）；
- 新表 `flow_phase_edges`、`flow_gate_results` 建成且为空；`schema_flags` 只多一行 `task_four_state_v1`；
- 第二次 `ensure_schema()` 逐表零变化（幂等成立），生产库 sha256 不变（未写）。

⚠️ 生产库**仍是未迁移状态**（副本演练不写源库）。首次以新代码调用任一 `ensure_schema()` 路径（网关 / API / CLI）时才会真正执行上述改写，且不可自动回滚 ⇒ 上线前先做一份库备份。

---

## 八、验收标准

- 生命周期与执行 Flow 是两个独立聚合；Flow 版本里没有 Issue 状态 schema，Lifecycle 版本里没有执行步骤。
- 一个 Issue 有一个 `lifecycle_version_id`，进入执行后恰好一个 active 主 Flow，可以有多个 Sub Flow；每个绑定独立固定版本。
- Flow 的 `step_kind=phase/task/checkpoint/activity` 能正确生成结构或门禁；步骤完成不等于状态完成。
- 阶段图支持并行分支、汇合和显式返工边；不能只按 `sequence` 解锁下一阶段。
- Task 依赖有写入路径；`blocked` 由未满足依赖推导，不是第五个状态。
- 联调验收是 Flow Gate：可以 `pass` / `rework`，不通过时按 `rework_to` 返工；它不能直接写 Issue `done`。
- `in_progress -> resolved` 必须同时满足：所有必需 Task `resolved`，所有必需联调 Gate `pass`。
- `resolved -> done` / `reopen` 是完成确认，由 Verifier 或人类 Issue owner 执行；0.4.0 起中间还有 Issue 级 Review（`resolved -> reviewed`）与 QA（`reviewed -> accepted`）门禁，两者不写 `done`；门禁全部未生效时 `resolved` / `reviewed` 可直接完成确认。
- Issue 级 Review / QA 门禁属于生命周期层，不是 Flow 通用角色；Flow 层只保留任务执行、自测、局部/模块检查与 `integration_acceptance` 联调 Gate；Flow 的 `gate_kind=review` 不能替代 Issue 级 Review。
- Reviewer / QA 用显式槽位 `reviewer_uid` / `qa_uid`，不引入通用 `issue_roles`，不进入 `ROLE_ORDER`；判定人独立于经办人；越权返回 `not_reviewer` / `not_qa`。
- `resolved` / `reviewed` / `accepted` 分别等待 Review / QA / 完成确认；返工后旧快照的 `pass` 失效，重新按顺序过门。
- PR 是 Issue 级集成产物，不是 Task / Flow 步骤 / 门禁状态：`resolved` 时 ready，Review 通过后合并，QA 验证合并后的集成产物 / staging；默认一个 Issue 一个集成 PR，可多 PR；PR 级 review 不能替代 Issue 级门禁。
- 项目级 `review_required` / `qa_required` 默认关闭；Issue 级 `inherit` / `require` / `skip`；已通过 / 已跳过的门禁不回溯；`skip` 记 `skipped` 且不进入对应 pass 状态；状态只表示最后通过的 Gate；策略变更写事件。
- First Owner：首个领取该 Issue 任意 Task 的人写 `first_owner_uid` / `first_owner_at_ms`（不可变）；Issue 无 assignee 时自动写 assignee；改派不改第一责任人；不阻断其他 Task claim；不改 Issue 状态（0.8.2 · #540 起同一 claim 事务里的任务聚合投影另由投影写手写入 `in_progress`，见 [工作项状态与角色](work-item-status-and-roles.md) §8.16）；不是 `ROLE_ORDER` 角色，不授予权限。
- 需求样例中的 `需求验收` 落成 Flow 的联调验收阶段；最终完成确认（0.4.0 门禁生效时在 `accepted` 之后）仍由 Lifecycle 完成。
- Flow 不能写 Issue `done`，也不能定义最终完成确认人；联调验收人只是 Flow 角色。最终完成确认只由 Lifecycle 迁移完成。
- 现有 15 个 Flow 全部注册为执行 Flow；不新增 15 套生命周期。
- `bug-fix-flow` 与 `bug` 生命周期组合使用；`bug-fix-flow` 本身不是生命周期。
- `flow-selector` 不进入 `flow_defs`；`ops-check` 是 business line，不新增 Flow。
- 历史 31 条绑定可读，空版本标 `legacy`；108 条无绑定 Issue 标 `unbound`。
- 个人模式由 Issue owner（人类）确认；协作模式由独立完成确认人确认。
- `done` / `closed` 进入即归档；历史 `archived` 不被静默算成 `done`。
- Task 四态；无任务级验收。
- 代码里没有第二份状态枚举；状态迁移从 Lifecycle 版本读取，步骤从 Flow 版本读取。

---

## 九、待确认

- 主 Flow 生成的 Phase / Task 树，用户是否可以在生成后手工增删改？当前建议允许，但保留 Flow 版本和生成记录。
- 一个 Phase / Task 是否允许绑定多个 Sub Flow？当前建议每个作用域最多一个 active Sub Flow；不要用多个 Sub Flow 抢同一作用域。
- `step_kind` 的默认映射：`coding-flow` 的五个 Step 是否都生成 Phase，还是“实现”步骤生成 Task？需要按实际使用校准。
- Flow 的结构化声明放在 `process_contract` 里，还是单独 `flow.yaml`？当前建议放在 `process_contract`，保持 SKILL.md 单一权威源。
- 现有 `issue_flow_bindings` 是扩表还是新建 `flow_bindings`？当前建议扩表，旧行回填 `binding_role=primary`、`scope_kind=issue`、`origin=legacy`。
- 联调验收的审批策略：单人审批、全员通过、任一人通过？当前建议默认单人 Integrator；需要多角色签字时用 `gate_policy=all_required`，并把每个签字记录为独立证据。
- 联调验收失败时的返工目标：由 Integrator 选择，还是按失败项自动推导？当前建议 Integrator 选择，系统给出 `rework_to` 允许集合和下游影响集。
- 没有定义联调 Gate 的 Flow，`in_progress -> resolved` 是否直接放行？当前建议是空真放行，但必须保留“该 Flow 无 Gate”的可读标记，避免被误认为已完成确认。
- 单人模式完成确认：人类 owner 确认 `done`，是否需要额外的二次确认？当前建议一次显式确认即可，但必须写 `confirmed_by` 和 `confirmed_at_ms`。
