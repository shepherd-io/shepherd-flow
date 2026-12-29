# 术语表（唯一真源）

本文件定义对外/对内统一使用的名词。**代码、契约、文档、CLI 输出必须以此为准**；
同义词只允许出现在「旧名 → 新名」映射里。

## 一句话模型

> **Issue（工作项）** 是容器，`type` 决定它是需求还是缺陷；**Task（任务）** 是执行单元，
> 承载领取与交付；**Phase（阶段）** 是任务的排序分组；联调验收在 Flow Gate，Issue 级 Review / QA
> 是生命周期层的顺序门禁（0.4.0），最终完成确认在 Issue 生命周期。

## 层级

```text
Project（项目）
└── Issue（工作项，type = story | bug）
    ├── Phase（阶段，可 0..n；bug 默认 1 个）
    │   └── Task（任务，至少 1 个）
    │       ├── Claim（领取 / 租约）
    │       └── Delivery（交付）
    ├── Flow Gate（联调验收，可选，按 Flow 绑定）
    ├── Issue Gate（Review / QA 顺序门禁，0.4.0）
    └── parent_issue_id（可选，bug → 所属需求）
```

## 核心名词

- **Issue（工作项）** —— 泛称容器。不暗示是需求还是缺陷。
  - 对外路径：`/v1/issues`；字段：`issue_id`、`issue_key`
  - 禁止把它叫 Ticket / Card / Case
- **Issue type（工作项类型）** —— `story` | `bug`
  - `story`（需求）：新增或变更的能力
  - `bug`（缺陷）：已有需求没做好的部分
  - 预留但不实现：`chore`（杂务）、`spike`（调研）
- **Task（任务）** —— 执行单元，**不是 Issue 类型**
  - 有独立的领取、交付；不单独验收；一个 Issue 至少一个 Task
  - 不等同于 Jira 的 Task 类型（那是 backlog 项）
- **Phase（阶段）** —— 任务的排序与分组，**不是状态**
- **Project（项目）** —— 授权与可见性边界。`issues.project_id` 是**唯一真相**，
  没有额外的绑定表（旧 `legacy_story_project_bindings` 已退役删除）；已编号的 Issue **不能换项目**（编号前缀含项目 KEY）
- **Owner（所有者）** —— 派发权与验收独立性判据；**不等于 Assignee**
- **Reporter（报告人）** —— 发现问题或提出需求的人；可以是人，也可以是代用户录入的智能体。创建后不可变
- **Creator（创建人）** —— 实际写入工作项的人；可以与报告人不同。创建后不可变
- **Assigner（分配人）** —— 最近一次分配动作的执行者；随分配动作变化，历史写入角色事件
- **Assignee（经办人）** —— 当前执行责任人；同一时刻只有一个，为空表示未分配
- **Verifier（完成确认人）** —— 协作模式下的最终完成确认责任人；必须独立于经办人。个人模式没有独立完成确认人，由人类 Issue owner 确认
- **Integrator（联调验收人）** —— Flow 角色，不是生命周期角色；负责联调验收 Gate 的 `pass` / `rework`，不能直接写 Issue `done`
- **Reviewer（评审人）** —— Issue 级 Review 门禁的判定人，槽位 `issues.reviewer_uid`（0.4.0 设计基线）；不是 Flow `assignee_role`，不进入 `ROLE_ORDER`，不是通用 `issue_roles`；只判 Review 的 `pass` / `rework`，不能写 `done`
- **QA（质量门禁人）** —— Issue 级 QA 门禁的判定人，槽位 `issues.qa_uid`（0.4.0 设计基线）；排在 Review 之后，只判 QA 的 `pass` / `rework`，不能写 `done`
- **Issue Gate（Issue 级门禁）** —— 生命周期层的顺序门禁 `review -> qa`（0.4.0 设计基线）；`pass` 分别进入 `reviewed` / `accepted`，`rework` 进 `reopen`；结论只追加、绑定交付快照，返工后旧 `pass` 失效。区别于 Flow Gate（联调验收）
- **First Owner（第一责任人）** —— 首个领取该 Issue 任意 Task 的人；记录 `first_owner_uid` / `first_owner_at_ms`，不可变（0.4.0 设计基线）；Issue 无 `assignee` 时自动设 `assignee`，转交不改第一责任人；不阻断其他 Task claim、不改变 Issue 状态（0.8.2 · #540 起同一 claim 事务里的 Issue 状态投影另算，见[工作项状态与角色](work-item-status-and-roles.md) §8.16）、不进 `ROLE_ORDER`、不授予权限
- **PR（集成 PR）** —— Issue 级集成产物，不是 Task / Flow 步骤 / 门禁状态（0.4.0 设计基线）；`resolved` 时 ready，Review 通过后合并，QA 验证合并后的集成产物 / staging；默认一个 Issue 一个集成 PR，可多 PR
- **Gate switch（门禁开关）** —— 项目级 `review_required` / `qa_required`（默认关闭）+ Issue 级 `inherit` / `require` / `skip`（默认 `inherit`）（0.4.0 设计基线）；有效值以 Issue 覆盖优先；已通过 / 已跳过的门禁不回溯，跳过不进状态
- **Current responsible（当前负责人）** —— 由状态与角色派生的只读投影，不是第六种角色；`resolved` / `reviewed` / `accepted` 分别投影到下一道生效门禁的判定人（Reviewer / QA）或 Verifier
- **Lifecycle definition（生命周期定义）** —— 一组状态、迁移、角色与完成策略的版本化定义；需求、Bug 各自绑定，不再共用全局状态枚举
- **Lifecycle version（生命周期版本）** —— 已发布、不可变的状态机快照；Issue 创建时固定版本，编辑只影响新 Issue
- **Execution Flow（执行 Flow）** —— 「一件事怎么做」的可复用方法，包含步骤、检查点、工具与拆解建议；可以绑定在 Issue、Phase 或 Task 上，不定义 Issue 状态
- **Primary Flow（主 Flow）** —— 每个 Issue 最多一个 active 主 Flow，进入执行时必须恰好有一个；作用域固定为 `issue`；负责生成 Issue 的初始 Phase / Task 切分，是执行阶段划分的唯一来源
- **Sub Flow（子 Flow）** —— 绑定在 Phase / Task 上的补充方法，0..n；只负责该作用域内部的做法，不改变 Issue 生命周期，也不改变主 Flow 已切好的阶段边界
- **Flow binding（Flow 绑定）** —— 把某个 Flow 版本绑定到 issue / phase / task 作用域，独立固定版本；必须有 `binding_role=primary|sub`，不能平铺
- **Integration acceptance（联调验收）** —— Flow 里的执行门禁，检查多个 Task / 多个角色的产出能否协同工作；可以 `pass` / `rework`，不改变 Issue 状态，不是独立 Task
- **Completion confirmation（完成确认）** —— Issue 从 `accepted`（门禁全部未生效时也可从 `resolved` / `reviewed`）到 `done`（通过）或 `reopen`（打回）的生命周期迁移；最终收口，不是联调验收，也不是 Issue 级 Review / QA 门禁
- **Operating mode（运行模式）** —— `solo` 个人模式 / `team` 协作模式；决定完成守则由人类确认还是独立完成确认人执行
- **Archive（归档）** —— 生命周期标记 `archived_at`，不是业务状态；**归档永远是显式动作**（`story_archive` / 人工提前归档），进入 `done` 不自动写（`done ≠ archived`）
- **Delivery（交付）** —— 一次不可变的交付快照（artifacts / env / commands + 摘要）
- **Acceptance（验收）** —— 广义词，必须带限定：`Integration acceptance`（Flow Gate）、Issue 级 Review / QA 门禁（Issue Gate）或 `Completion confirmation`（Lifecycle）。不再用裸词表示单一动作
- **Claim / Lease / Fence（领取 / 租约 / 栅栏）** —— 执行权与防并发
- **Gate（门禁）** —— 阻断检查；`Flow Gate` 是联调验收门禁，`Issue Gate` 是 Issue 级 Review / QA 顺序门禁（0.4.0），`release gate` 是发布/完成门禁，三者不是同一个东西

### 工作项状态（默认生命周期种子）

> 实现现状（036 阶段 4 + 上线前补口）：Issue 的 `open` / `in_progress` / `resolved` 走
> `db.update_story_status`（`in_progress -> resolved` 带守卫：Task 全完成 + 必需联调 Gate 全 pass）；
> 老的 `complete`（工具层 `story_flow(action='complete')` 与命令层 `flow.commands.complete`）
> 已统一收口到 `flow.completion.resolve_issue`，落点同样是 `resolved`，**不再有新写入 `done` 的路径**；
> `resolved -> done` 的完成确认引擎尚未落地（没有 lifecycle 表族，见
> [生命周期与执行 Flow](lifecycle-and-execution-flow.md) §3.5 / §七）。
> 历史 `archived` 原值保留，未被静默算成 `done`。
> Task 为四态 `open` / `assigned` / `in_progress` / `resolved`，历史 `done` 迁移为
> `legacy_done`（历史保留名，不是第五态，仍读作完成）。
> 需求与 Bug 各自绑定独立生命周期，下面只是两份初始种子当前相同的内容，不是全局枚举。
> **0.4.0 已落地**：Issue 生命周期扩为十个状态（新增 `reviewed` / `accepted`）并加入 Issue 级
> Review / QA 顺序门禁（迁移 `054_issue_review_qa_gates.sql` / `055_project_gate_switches.sql`，两道门禁默认关闭）；完整规则见 [工作项状态与角色](work-item-status-and-roles.md) §三。

- `open` —— 待开始，还没有经办人
- `assigned` —— 已分配，有经办人但尚未开始
- `in_progress` —— 进行中
- `resolved` —— 已解决：执行完成（所有必需 Task resolved + 联调 Gate pass），等待 Issue 级门禁或完成确认；状态按已通过的 Gate 递增，`resolved` 后先过 Review（0.4.0）
- `reviewed` —— 已评审：Issue 级 Review 门禁通过，等待 QA（0.4.0 设计基线）
- `accepted` —— 已验收：Issue 级 QA 门禁通过（Review 已通过或按策略跳过），等待完成确认（0.4.0 设计基线）
- `done` —— 完成确认通过，终态
- `reopen` —— 重新打开：Review / QA 判 `rework` 或完成确认不通过，打回经办人
- `refused` —— 已拒绝，经办人判定无需处理，等待完成确认人确认
- `closed` —— 已关闭，拒绝结论被确认，终态
- `archived` —— 历史兼容状态；新模型用 `archived_at` 表示归档，不作为业务状态

角色、状态迁移与当前负责人的完整规则见 [工作项状态与角色](work-item-status-and-roles.md)。


## 身份与编号（两件事，别混）

**身份** `issue_id` —— 系统内部引用，随机、不透明、稳定。对外暴露也不可枚举。

**编号** `issue_key` —— 人看、人念、贴进 PR 和聊天，形如 `PAY-12`。
项目内递增，跨项目唯一（因为带 KEY 前缀）。

- 内部主键：`story-xxxxxxxx`（稳定，永不变）
- 对外编号：`<项目 KEY>-<序号>`，如 `PAY-12`
  - KEY 在**项目创建时显式提供**（2–6 位大写字母/数字，创建后不可改）；
    不接受「由项目名机械派生」，中文名也不再静默回退 `PRJ`
  - 序号**按项目递增、永不复用**
  - 未绑定项目的历史行：`issue_key` 为空，读面回落到内部 id
- **两者都不可变**：`issue_key` / `project_key` 一经分配，改就报错（schema 触发器兜底，
  不依赖调用方自觉）。**项目改名改的是 `projects.display_name`**（显示名），
  稳定引用键 `projects.name` 与 KEY 都**不动** —— 见
  [项目名与稳定键](#项目名与稳定键name--display_name)。
- 三条读路径等价：
  - `GET /v1/issues/PAY-12`（全局，靠 key）
  - `GET /v1/issues/story-xxxxxxxx`（内部 id）
  - `GET /v1/projects/PAY/issues/12`（项目内短路径，和无前缀的 `#{number}` 同构）
- 工具入口同样等价：`story` / `story_flow` / `story_archive` / `story_delete` /
  `story_approval` 的 `story_id` 接受内部 id 或 `issue_key`。解析**只有一处**
  （`flow.db.resolve_issue_ref`）：**内部 id 优先** → 找不到才按 `issue_key`
  （大小写不敏感）→ 同一个 key 命中多行（老库缺唯一索引）⇒ fail closed，不猜；
  not-found 文案会说明按哪种引用没找到。

## 物理表名

- `issues` —— 工作项（原 `flow_stories`）
- `issue_flow_bindings` —— Flow 绑定。**现状（036 阶段 1 落地）**：在旧表上扩列
  （`binding_role` / `scope_kind` / `scope_id` / `state` / `origin` / `superseded_at_ms`），
  旧行机械回填为 `primary` + `issue` + `active` + `legacy`；改名成 `flow_bindings` 是目标名，
  当前**没有**建这张表（读口统一走 `get_primary_flow` / `list_flow_bindings`）。
- `issue_triggers` / `issue_owner_log` / `issue_approvals` / `issue_phase_approvals` / `flow_gate_results`
- `flow_gate_results` —— 联调验收结论，**只追加**（应用层只 INSERT，库层两只触发器拒 UPDATE/DELETE），
  同一 `(binding_id, gate_key)` 取最新行行为有效结论；空表 = 该 Issue 还没有结论，不是「没有 Gate」。
- 旧 `issue_flow_bindings` 部分唯一索引（`idx_ifb_primary_active` / `idx_ifb_sub_scope_active`）
  保证「每个 Issue 最多一个 active 主 Flow、每个作用域最多一个 active Sub Flow」。
- 项目归属不另设表：`issues.project_id` 是唯一真相（旧 `legacy_story_project_bindings` 已退役删除）

旧库由 `ensure_schema()` 里的 `_migrate_issue_table_names()` 一次性改名；
SQLite 自动改写子表外键、索引、触发器引用。

## 项目与工作区（workspace_mode）

「项目」是**业务范围**，「工作区」是**在哪儿干活**——两件事，`projects` 上用**显式列**
表达，不从另一件事派生：

- `projects.workspace_mode` —— `integrated`（默认）/ `none`
  - `integrated`：项目挂了工程路径（`project_paths`）。入口（CLI / `project_create`
    工具）**必须**给路径，「不建空项目」这条铁律对它是成立的。
  - `none`：**管理型项目**——计划 / 文档 / 讨论类项目没有工程，**一条路径都没有不违规**。
    入口**不接受**任何路径（给了就报错，不静默忽略、不自动转模式）。
- **语义不靠路径推断**：`paths=[]` 不是「推导 mode 的输入」，读面只如实返回
  `workspace_mode`。一条 `integrated` 项目即使路径被删光也仍是 `integrated`
  （它在等新路径，不是悄悄变成管理型）。
- **单向自动转换**：`none` 项目**第一次**挂路径（`add_path`，同一事务）⇒ 该路径
  `primary` + mode 转 `integrated`；对 `none` 项目显式要 `secondary` 直接报错
  （先有 primary 才能加 secondary，不猜）。反向（删路径 ⇒ 转回 `none`）**不自动**。
- **老库迁移**：补列默认 `integrated` 只保证「列在」，事实由一次性回填写入 ——
  有 `project_paths` 行的项目 = `integrated`，一条都没有的 = `none`（
  `migrations/041_project_workspace_mode.sql` + 运行时 `_migrate_project_workspace_mode`，
  用 `schema_flags` 标记只跑一次；不在每次读写时重算）。

## 项目名与稳定键（name / display_name）

项目有**两个名字**，一个都不能少，也不能混用（042 · ADR「项目显示名与稳定键分离」）：

- `projects.name` —— **稳定引用键**（`story(action='create', ..., project="shepherd")`
  按名引用，`idx_prj_name` 全局唯一）。它一经创建**永不改**：改了它就等于把所有
  「按名引用这个项目」的历史（Story 创建、工具调用等业务引用）
  换成指向另一个东西。**没有任何入口可以改它** —— 命令层没有形参，API 收到
  `name` 一律 **422** `name_immutable`（`details.use = display_name`），CLI 的
  `project rename --name` 在解析期就报「未知参数」（usage 里带 `--display-name`）。
- `projects.display_name` —— **显示名**（人看的、界面上印的）。
  - **可变**：`POST /v1/projects/{projectId}/rename`（owner，
    `project:update`）或 `shepherd project rename <id|name> --display-name <text>`。
  - **不唯一**：两条项目用同一个显示名是**合法状态**（它不是引用键，没有唯一约束、
    没有索引）。
  - **不参与查找/路由**：`get_project` / `<id|name>` 解析只查 `name`；显示名改了，
    Story 绑定、Issue 编号前缀、成员、路径、历史一概不变。
  - **空串 = 没设** ⇒ 显示侧回落到 `name`（读侧兜底 `Project.label`；
    库里的空串**不会**被回填成 `name` —— 「从没设过」与「设成和 name 一样」
    必须可区分）。
  - 长度 ≤ 80 字符（strip 之后），形状校验在**命令层**；列表/详情投影、API 的
    `GET /v1/projects` 与 `PATCH /v1/projects/{projectId}` 都按同一投影带上它。
- **为什么不是「加个别名表」**：别名表要回答「谁是权威名、别名能不能重复、
  按别名能不能引用」——那必然分叉出第二套引用语义。这里只有**两列**：
  一列永远不动（引用），一列随便改（展示），没有第三种。

## 物理列名

- 含 issue 语义的外键列统一叫 `issue_id`（原 `story_id`），迁移清单共 15 张表，
  **当前存活 14 张** —— `flow_bugs` 已退役（新库不再建表；旧库若仍有该表，列名迁移仍覆盖；
  `legacy_story_project_bindings` 已删表，不再在清单里）：
  `flow_phases` / `flow_tasks` / `flow_progress_log` / `gate_tokens` /
  `avatar_incarnations` / `avatar_queue` / `avatar_handoff` / `avatar_wake_tree` /
  `avatar_wake_refusals` / `issue_approvals` / `issue_phase_approvals` /
  `issue_flow_bindings` / `issue_triggers` / `issue_owner_log`
- 网关侧 `story_session_bindings` 的列同样由 `SessionManager.ensure_schema()` 就地改名。
- 列改名由 `_migrate_issue_column_names()` 完成：幂等，旧列存在且新列不存在才
  `ALTER TABLE ... RENAME COLUMN story_id TO issue_id`。
- **对外兼容**：JSON payload 里的 `story_id` 键仍保留；工具新增 `issue` / `issue_flow` /
  `issue_approval` / `issue_delete` / `issue_archive` 新名，旧 `story*` 名字继续可执行；
  `domain_events.resource_type` 新写入 `issue`，读取同时接受旧的 `story`。

## 兼容层（2026-11-27）

- **工具**：`tool_policy.TOOL_ALIASES` 把 `issue*` 折算到 `story*` 声明；注册表同时暴露两套名字，
  handler 是同一个函数。提示词/技能文档优先写新名。
- **事件**：写入统一用 `resource_type='issue'`；`events.list_after()` / `list_for_resources()`
  对 `story` / `issue` 做双向展开，所以旧调用方按 `story` 过滤仍能读到新事件，反之亦然。
- **不动的**：`domain_events.action`（如 `story.created`）、JSON 的 `story_id` 键、模块旧路径别名。

## 为什么不分表

- 四家（Jira / GitHub / GitLab / Azure DevOps）都是**一张全局 issue 表 + 项目列**，
  没有按项目分表；GitHub 规模最大，对外仍是「全局 id + 仓库内 number」。
- SQLite 单写者，分表拿不到写入并发收益。
- 交付、验收、claim、事件流都挂在 issue 上；分表要么让这些表也按项目翻倍，
  要么放弃外键改软引用。
- 项目是**授权边界**，不是存储边界。真要物理隔离，是「一租户一库」的部署决策。
- 项目级编号用 `project_issue_seq` 解决，不需要靠分表拿自增。

## 为什么类型不进编号

- `type` 会变（bug 排查后可能改成需求），编号不可变；把可变分类编进不可变标识，
  迟早要改 ID 或让 ID 说谎。
- 行业没有先例：Jira 是 `PROJ-123`；GitHub 的 issue 与 PR 甚至**共用同一个编号序列**。
- 展示用徽章：`PAY-12 · Bug`。

## 旧名 → 新名

- Story（作为容器）→ **Issue**
- `story_id` → `issue_id`（响应里保留 `story_id` 一版，deprecated）
- `kind` → `type`
- `requirement`（type 值）→ `story`
- `/v1/stories` → `/v1/issues`（旧路径保留一版，deprecated）
- `Workflow` / 「工作流」→ **Lifecycle**（指状态机）或 **Execution Flow**（指做法），按语义二选一；不再新建 `Workflow` 实体
- `顶层 Flow` → **Primary Flow（主 Flow）**
- `补充 Flow` / 「子流程」→ **Sub Flow（子 Flow）**

## 术语纪律（本次设计）

以下词条给出唯一写法；破折号后是规范定义，句中的「不再写」是禁止写法。

- **Primary Flow（主 Flow）** —— 唯一主 Flow。不再写「顶层 Flow」；如果要描述作用域，写 `issue-scope`。
- **Sub Flow（子 Flow）** —— 阶段/任务级补充 Flow。不再写「补充 Flow」「子流程」。
- **Lifecycle（生命周期）** —— 状态机。不再用 `Workflow` / 「工作流」指代它。
- **Execution Flow（执行 Flow）** —— 做法与拆解。不要只写「流程」；「流程」单独出现时语义不明。
- **Integration acceptance（联调验收）** —— Flow Gate 的验收。不要写裸「验收」。
- **Completion confirmation（完成确认）** —— Lifecycle 的最终迁移。不要写裸「验收」。
- **Flow version（Flow 版本）** 与 **Lifecycle version（生命周期版本）** —— 两个独立版本时钟，不能都叫「流程版本」。
- **`flow_version_id`** 与 **`lifecycle_version_id`** —— 两个不同字段，不能互相代替。
- **`binding_role=primary|sub`** —— 绑定主次；`scope_kind=issue|phase|task` —— 绑定作用域。两者不能混用。

历史文档中的 `Workflow` 只作为「当时被否决的独立状态机聚合」的旧称保留；现行设计不再新增 `Workflow` 实体。

## 禁用词

- **Ticket** —— 客服工单语义，研发流程不用
- **Card** —— 看板工具语义
- **Case** —— CRM 语义
- **Requirement（作为容器）** —— 瀑布语义，且与 Story 重叠
- **Story（作为容器）** —— 只保留为 type 值

## 行业对标

- **Jira**：泛称 Issue；类型 Epic / Story / Task / Sub-task / Bug；Story 下挂 Sub-task
- **GitHub**：泛称 Issue；Issue Types + sub-issues
- **GitLab**：泛称 Issue；另有 Epic / Task / Incident
- **Azure DevOps**：泛称 Work Item；类型 Epic / Feature / User Story / Bug / Task
- **Linear**：泛称 Issue；支持 parent / sub-issue，项目为 Project

共同点：**泛称与类型分离**；层级不超过三层。我们取 Issue 作为泛称：
路径短、生态一致；`Work Item` 只作为文档解释性同义词，不进标识符。
