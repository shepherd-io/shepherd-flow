# 生命周期与执行 Flow

> 项目：Shepherd · 类型：设计 · 状态：proposed（2026-11-28 第三次修正）
> 前置阅读：[流程引擎](flow-engine.md)、[工作项状态与角色](work-item-status-and-roles.md)、[对外接口与状态完整性](api-and-state-integrity.md)

## 一、先给结论

Flow 技能记录的是「一件事该怎么做」，不是「这件事现在在哪、谁负责、什么时候算完成」。

按这个定义，必须把两个维度分开：

- **Lifecycle（生命周期）**：Issue / Task 的状态、迁移、角色、完成与验收。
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
- **Lifecycle（生命周期）**：Issue / Task 的状态机；包含状态、迁移、责任角色、完成与验收规则。
- **Growth（成长）**：Flow 或 Lifecycle 随执行证据发生版本变化。成长发生在规则层，不发生在已经存在的实例上。

### 2.2 两个问题，不能混答

- **生命周期问题**：这件事现在在哪？谁负责？允许做什么？谁有权验收？完成后是否归档？
- **执行 Flow 问题**：这件事应该怎么做？分几步？每步的检查点是什么？哪些步骤要拆成可分配的任务？

一个问题不需要另一个问题的答案才能成立：

- 同一个 `coding-flow` 可以服务于 Story，也可以服务于 Bug；生命周期不同，做法可以相同。
- 同一个 Story 生命周期可以先用 `coding-flow`，返工时改用 `bug-fix-flow`；状态语义不变。
- 同一个 Flow 可以在 Issue 级用来生成阶段树，也可以在 Phase / Task 级作为子流程使用。

### 2.3 五条推论

1. **Flow 不是状态机。** Flow 的步骤是方法步骤，不是业务状态；步骤完成不等于 Issue 进入 `done`。
2. **Lifecycle 不是方法。** 生命周期只回答位置、责任和完成规则，不规定用 TDD 还是先复现。
3. **Flow 可以生成工作结构，但结构有自己的生命周期。** Flow 步骤可以生成 Phase 或 Task；生成后的 Phase / Task 按生命周期推进，不按 Flow 步骤名推进。
4. **Flow 可以嵌套。** 顶层 Flow 可以拆 Issue 的阶段；某个阶段或任务可以再绑定一个子 Flow；每个绑定独立固定版本。
5. **验收属于生命周期，Flow 只提供证据。** Flow 的检查点通过，不等于验收通过；验收是 `resolved -> done` 或 `resolved -> reopen` 的生命周期迁移。

### 2.4 因此

- 一个 Issue 有**一个生命周期版本**，可以有**多个 Flow 绑定**。
- 顶层 Flow 负责提出初始 Phase / Task 拆解；子 Flow 负责某个 Phase / Task 的做法。
- Flow 的版本和 Lifecycle 的版本各自独立；在途实例分别固定。
- 跨版本统计要同时记录 Flow 版本和 Lifecycle 版本，不能把两者混成一个维度。

---

## 三、模型

### 3.1 生命周期

- `lifecycle_defs`：`story`、`bug` 两个生命周期家族。
- `lifecycle_versions`：不可变版本，包含 `digest`、`published_by`、`published_at_ms`。
- `lifecycle_states`：`state_key`、`display_name`、`category`、`responsibility_role`、`is_initial`、`is_terminal`、`archive_on_enter`。
- `lifecycle_transitions`：`transition_key`、`from_state`、`to_state`、`action_key`、`allowed_roles`、`requires_reason`、`requires_evidence`、`requires_all_tasks_resolved`、`guard_key`。
- `issues.lifecycle_version_id`：创建时固定；编辑生命周期只影响新 Issue。
- `issues.completion_policy`：创建时把 `project_default` 解析为 `independent` 或 `human_confirm` 并快照；项目模式后续变化不影响在途 Issue。
- Task 生命周期单独定义，默认四态：`open`、`assigned`、`in_progress`、`resolved`；Task 没有验收人和验收动作。

状态、迁移、责任角色、完成策略都属于这一层，不属于任何 Flow。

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
  - `depends_on`、`assignee_role`、`checkpoint`、`tools`、`inputs`、`outputs`、`estimated_duration`。
- Flow 不包含 `issue_state_schema`、`completion_policy`、验收角色；这些属于 Lifecycle。

### 3.3 绑定

- `flow_bindings`：把某个 Flow 版本绑定到某个作用域。
  - `binding_id`、`issue_id`、`scope_kind`（`issue` / `phase` / `task`）、`scope_id`。
  - `flow_version_id`、`flow_digest`、`bound_by`、`reason`、`created_at_ms`。
- 一个 Issue 可以有：
  - 一个顶层 `scope_kind=issue` 绑定，用来生成初始 Phase / Task 树；
  - 多个 `scope_kind=phase` 或 `scope_kind=task` 绑定，用来指导具体阶段或任务。
- 顶层 Flow 的 `step_kind=phase` 生成 Phase；`step_kind=task` 生成 Task；`checkpoint` 成为 Phase 的检查点；`activity` 只作为执行说明，不生成结构。
- 子 Flow 的步骤在绑定的 Phase / Task 内生效；它可以生成子任务，但不改变 Issue 状态。
- 版本固定：每个绑定固定自己的 `flow_version_id` / `flow_digest`；Flow 编辑不影响在途绑定。
- 需要换 Flow 时新增绑定或显式迁移，不原地改历史。

### 3.4 工作结构

- `issues` 是工作项；`flow_phases` / `flow_tasks` 是实例结构。
- Phase 状态由 Phase 下 Task 集合和检查点推导，不单独定义一套可编辑状态机。
- Task 使用自己的四态生命周期；Task 状态变化不影响 Issue 状态，除非通过生命周期守卫。
- Flow 的 `step_kind` 决定生成什么结构，不决定状态名。
- 同一步骤可以在不同 Flow 里是 Phase 或 Task；以 `step_kind` 为准，不以步骤标题为准。

### 3.5 验收

- 验收是 Issue 生命周期迁移：`resolved -> done` 或 `resolved -> reopen`。
- Flow 提供检查点、交付证据、测试结果；Flow 不能直接写 `done`，也不能定义验收人。
- 个人模式由 Issue owner（人类）确认；协作模式由独立验收人确认。
- `done` / `closed` 进入终态即归档；没有独立 `archived` 业务状态。

---

## 四、现有 Flow 对照

### 4.1 全部是执行 Flow

现有 `src/shepherd/skills/*/SKILL.md` 里有 15 个声明了 `process_contract.generates_flow` 的 Flow。**它们全部是执行 Flow，不是 Issue 生命周期。**

- 顶层能力较强的 9 个：`coding-flow`、`bug-fix-flow`、`ops-flow`、`test-flow`、`prototype-flow`、`create-agent-flow`、`migrate-agent-flow`、`create-flow`、`architecture-review-flow`。
- 更适合作为子流程的 5 个：`code-review-flow`、`create-feishu-doc-flow`、`memory-confirm-flow`、`shared-memory-read-flow`、`shared-memory-write-flow`。
- `flow-selector` 是选择器，不是 Flow 家族。
- `ops-check` 是 business line 装配，引用 `ops-flow` 骨架加环境清单，不是新 Flow。

`process_contract.auto_story` 是**触发策略**，不是 Flow 类型：它只说明唯一命中时是否自动建 Issue。一个 `auto_story=false` 的 Flow 也可以在 Phase / Task 级使用；一个 `auto_story=true` 的 Flow 也可以作为子流程。

### 4.2 逐个对照

**顶层能力较强的 9 个：**

- `coding-flow`：五步（对齐、规划、分解、实现、交接）；可以在 Issue 级生成五阶段结构，也可以在“实现”阶段作为子流程。它不定义 Story 状态。
- `bug-fix-flow`：四步（复现、根因、修复、回归）；是 Bug 的执行方法，不是 Bug 生命周期。Bug 生命周期由 `bug` lifecycle version 定义。
- `ops-flow`：三步（准备、执行、汇报）；可以作为 Issue 级运维流程，也可以作为任务流程。
- `test-flow`：四步（对齐、用例、执行、报告）；可以作为独立测试 Issue 的顶层 Flow，也可以作为 coding-flow 的验证阶段。
- `prototype-flow`：三步（脚手架、运行、决策）；适合作为 Issue 级快速验证流程。
- `create-agent-flow`：六步（身份、Profile、soul、飞书、注册、上线）；适合作为 Issue 级智能体创建流程。
- `migrate-agent-flow`：五步（盘点、迁移、调度、切换、验证）；适合作为 Issue 级迁移流程。
- `create-flow`：六步（确认、生成、填充、校验、注册、交付）；是“创建 Flow 的 Issue”的执行方法，使用 story 生命周期。
- `architecture-review-flow`：三步（扫描、深挖、报告）；只读分析，既可作为 Issue 级分析流程，也可作为 coding-flow 的审查子流程。

**适合子流程的 5 个：**

- `code-review-flow`：四步审查（设计一致性、接口契约、测试覆盖、合规），通常绑定在 coding-flow 的审查阶段。
- `create-feishu-doc-flow`：五步文档创建（确认、预处理、创建、权限、汇报），通常绑定在某个任务或阶段。
- `memory-confirm-flow`：四步记忆确认（查找、确认、晋升、告知），是工具型子流程。
- `shared-memory-read-flow`：三步共享记忆读取（查询、空结果、汇报），是工具型子流程。
- `shared-memory-write-flow`：五步共享记忆写入（范围、提取、写入、验证、记录），是工具型子流程。

**Meta 与 Business Line：**

- `flow-selector`：一步“分析任务 → 绑定 Flow”；是选择策略/命令，不是 Flow 家族，不进入 `flow_defs`。
- `ops-check`：`business_line` 装配，`skeleton: ops-flow`，按 linux/windows 注入 checklist；不是新 Flow。

### 4.3 对照结论

- 15 个 Flow 不是 15 套生命周期；生命周期只有 story / bug 两族。
- 9 个顶层 Flow 可以生成 Issue 的阶段/任务树，但生成后仍按 Issue 生命周期推进。
- 5 个子 Flow 不拥有 Issue 状态；它们可以拥有自己的步骤进度，但最终只提供检查点和证据。
- `bug-fix-flow` 与 `bug` 生命周期是**组合关系**，不是同一个东西。
- 现有 `issue_flow_bindings` 是一 Issue 一 Flow 的绑定；新模型需要允许一个 Issue 有多个绑定，按 `scope_kind` 区分顶层和子流程。
- 生产库 31 条绑定全部是空版本/空摘要的 legacy 行，108 条 Issue 没有 flow；迁移必须保留 `legacy` / `unbound`。

### 4.4 与现有版本快照的关系

现有 `issue_flow_bindings` 已经在绑定行上固定 `flow_version` / `flow_digest`；`flow-engine.md` 明确说“不为版本另建表”。新设计应扩展它，而不是另造一个版本指针：

- 第一版保留 SKILL.md 为权威源，在 `process_contract` 增加 `steps` 的结构化声明；解析后把步骤/检查点摘要与 `flow_version` / `flow_digest` 一起写入绑定行。
- 需要多作用域时，把 `issue_flow_bindings` 扩成 `flow_bindings`：增加 `scope_kind`、`scope_id`，旧行回填 `scope_kind=issue`。
- 如果未来做可视化编辑，再引入 `flow_versions` 作为发布注册表；绑定只保留一个权威指针，另一个只做审计快照，不能两个都可写。
- 不要给 Flow 加 `issue_state_schema`；那会让 Flow 重新变成生命周期。

---

## 五、成长

### 5.1 两条独立的成长线

- **Flow 成长**：改步骤、检查点、拆解方式、工具；发布新 Flow 版本；新绑定使用新版本，在途绑定固定。
- **Lifecycle 成长**：改状态、迁移、角色、完成策略；发布新 Lifecycle 版本；新 Issue 使用新版本，在途 Issue 固定。

两条线可以有各自的反馈回路，但不再争夺同一个版本时钟。

### 5.2 反馈信号

- Flow：哪一步最常卡住、哪个检查点总被跳过、任务拆得过粗/过细、阶段周期、返工点。
- Lifecycle：`reopen` / `refused` / `closed` 比例、验收等待、个人/团队完成差异、归档质量。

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
- `GET /v1/issues/{issueId}`：返回 `lifecycle_version`、`status`、`available_actions`、`flow_bindings`、`archived_at`、`completion_policy`。
- `POST /v1/issues/{issueId}/flow-bindings`：按 `scope_kind` / `scope_id` 绑定 Flow 版本。
- `POST /v1/issues/{issueId}/transitions/{actionKey}`：按 Lifecycle 版本校验状态迁移。
- Flow 绑定和状态迁移是两个接口，不能用一个 `PATCH status` 同时表达。

---

## 七、迁移顺序

1. 建 `lifecycle_defs` / `lifecycle_versions` / `lifecycle_states` / `lifecycle_transitions`，种子 `story`、`bug`（初始状态相同，分别版本化）。
2. `issues` 加 `lifecycle_version_id`、`completion_policy`、`archive_reason`、`archived_by`；`projects` 加 `operating_mode DEFAULT 'solo'`。
3. 现有 Issue 按 `type` 绑定默认生命周期版本；旧状态原值保留，历史状态映射为 legacy。
4. 把 `issue_flow_bindings` 扩成 `flow_bindings`：旧行回填 `scope_kind=issue`；空版本/空摘要标 `legacy`；无绑定 Issue 标 `unbound`。
5. 建 `flow_defs` / `flow_versions` / `flow_version_steps`（或在现有 SKILL.md 解析结果上扩展），先把 15 个 Flow 注册为执行 Flow；不要给它们建生命周期。
6. Task 增加 `assigned` / `resolved`；`open+assignee` 回填 `assigned`；历史 `done` 标 `legacy_done`。
7. `archived` 行先标 `legacy_archived`，不直接算 `done`；按证据分批映射。
8. 读接口先返回 lifecycle 与 flow_bindings；写接口接统一迁移入口；最后移除 `archived` 业务状态。

---

## 八、验收标准

- 生命周期与执行 Flow 是两个独立聚合；Flow 版本里没有 Issue 状态 schema，Lifecycle 版本里没有执行步骤。
- 一个 Issue 有一个 `lifecycle_version_id`，可以有多个 `flow_bindings`；每个绑定独立固定版本。
- Flow 的 `step_kind=phase/task/checkpoint/activity` 能正确生成结构或门禁；步骤完成不等于状态完成。
- Flow 不能写 Issue `done`，也不能定义验收人；验收只由 Lifecycle 迁移完成。
- 现有 15 个 Flow 全部注册为执行 Flow；不新增 15 套生命周期。
- `bug-fix-flow` 与 `bug` 生命周期组合使用；`bug-fix-flow` 本身不是生命周期。
- `flow-selector` 不进入 `flow_defs`；`ops-check` 是 business line，不新增 Flow。
- 历史 31 条绑定可读，空版本标 `legacy`；108 条无绑定 Issue 标 `unbound`。
- 个人模式由 Issue owner（人类）确认；协作模式由独立验收人确认。
- `done` / `closed` 进入即归档；历史 `archived` 不被静默算成 `done`。
- Task 四态；无任务级验收。
- 代码里没有第二份状态枚举；状态迁移从 Lifecycle 版本读取，步骤从 Flow 版本读取。

---

## 九、待确认

- 顶层 Flow 生成的 Phase / Task 树，用户是否可以在生成后手工增删改？当前建议允许，但保留 Flow 版本和生成记录。
- 一个 Phase / Task 是否允许绑定多个 Flow？当前建议一个主 Flow 加若干补充 Flow；补充 Flow 不能改状态。
- `step_kind` 的默认映射：`coding-flow` 的五个 Step 是否都生成 Phase，还是“实现”步骤生成 Task？需要按实际使用校准。
- Flow 的结构化声明放在 `process_contract` 里，还是单独 `flow.yaml`？当前建议放在 `process_contract`，保持 SKILL.md 单一权威源。
- 现有 `issue_flow_bindings` 是扩表还是新建 `flow_bindings`？当前建议扩表，旧行回填 `scope_kind=issue`。
