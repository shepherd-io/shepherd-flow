# 事件自动化（Event Automation）· 0.7.0

一句话定位：项目级「事件 → 条件 → 动作」声明式自动化 —— 规则是 0.6 workflow 配置的
**上层消费者**，不新造事件总线、不改既有状态 / 角色 / 迁移语义。

> 面向读者：维护 Flow 命令层、API 与事件消费的开发者 · 前置阅读：
> [生命周期与执行 Flow](lifecycle-and-execution-flow.md)、
> [默认生命周期：状态、角色与迁移](work-item-status-and-roles.md)、
> [迁移支持基线](migration-baseline.md)

> **0.7.1 增补（#260 自定义字段 v3：全局定义 + 项目选择 · M4a / M4b 已落地）**：`issue.custom_fields.<key>` 与 `task.custom_fields.<key>` 不再恒缺失（改由**全局** `field_defs` + `field_values` 按 `applies_to` 分实体投影，并叠加**本项目字段选择**）；`issue.custom_field_changed` / `task.custom_field_changed` 事件已登记并可触发规则（payload 带 `source`），`set_custom_field` 动作（M4b）已可保存与执行；`automation_refs` 已覆盖两种条件前缀与动作参数的扫描；refs / doctor F6 已切到全局 `field_defs`，并同时校验 `applies_to` 与**项目是否选择**该字段（`custom_field_enabled(project_id, key, entity_type)`）；**全局字段归档跨全部项目扫规则**，项目选择收窄**不**自动禁规则（`unavailable_references` / doctor 点名 + 运行期 fail-closed）；identity 属性（§九）**不进** trigger 目录。真源见 [自定义字段（v3）](custom-fields.md) §八；本文对应处以「0.7.1」标注。0.7.0 现网行为以 §一 的落地状态为准。

## 一、范围与落地状态

| 阶段 | 内容 | 状态 |
|---|---|---|
| M0 | 数据模型（迁移 067）+ 事件目录 + 规则校验 + 条件求值纯模块 | 已落地 |
| M1 | 规则**配置面**：6 个 API 端点（清单 / 详情 / 创建 / 修改 / 软删 + 事件目录）、授权与 `workflow:manage`、`Idempotency-Key` + `If-Match` 乐观锁、`start_after_event_id` 激活边界、审计事件 | 已落地（**仅配置面**，无 runner / 无执行） |
| M2 | runner（event-driven / standalone）+ run log + 租约与游标 + 配置 CLI（`shepherd automation ...`） | 已落地（runner 核心 + v1 三动作 + dry-run + CLI） |
| M3 | 六个动作的执行（含门禁类 effect 拦截与限流） | 已落地（v1 动作闭集齐 + 0.6 删除路径引用冲突） |
| M4 | 运维与可观测：doctor F6 自动化体检、`shepherd automation status` 体检段、验收测试与试点规则 | 已落地 |

M0 的交付物是**零行为变化**：迁移只加 4 张空表，没有任何调用方读它们；不 seed、
不回填、不改任何既有表。

**M1 的范围红线（只做配置面）**：

- 只落**规则的读 / 写 / 启停 / 软删**与**事件目录**（§十一）。**不含 runner、
  不含条件求值执行、不含动作执行** —— 配好的规则当前没有任何进程消费
  （`automation_runs` 仍是空表），条件 DSL 与动作闭集仍只有 M0 的纯模块与校验。
- **M1 不含 CLI**。配置 CLI（`shepherd automation list|create|update|enable|disable|delete`）
  与 M2 的 `shepherd automation` CLI（dry-run / run / run-once）共用**同一套**
  入口语法，在 M2 一并交付；M1 不起第二套命令语法，也没有只读 CLI 兜底。
- 不改 `workflow_*` 表与迁移 067 的列形态；规则不写 `workflow_roles` / `issue_roles`。

**M2 已落地（runner 核心 + 核心三动作 + dry-run + CLI）**：

- **runner 核心**（`flow/automation_runner.py`）：单活 DB 租约 `automation_runner_lease`
  （lease 名 `automation`）＋ `automation_runner_state` 游标（按 `domain_events.id`
  升序 batch；首次启动从当前 `max(domain_events.id)` 起步，不重放历史）；规则
  `start_after_event_id` 边界。`embedded`（网关内嵌守护线程，`deployment.automation.*`，
  默认 `enabled=true` / `mode=embedded`）与 `standalone`（`shepherd automation run`）
  共用同一核心与同一租约 —— 同时跑也只有一个在动。
- **单规则单事务**：动作执行 + `succeeded` run 同事务提交；任一动作失败整笔回滚并
  在事务外另写一条 `failed` run（v1 不自动重试）；唯一 `(rule_id, event_id)`；失败
  不拖垮同事件的其他规则。
- **防循环 / 限流 / 自动停用**：`actor_uid` 以 `automation:` 开头的事件跳过；单规则
  60/min、项目 300/min 命中 ⇒ 写 `failed` run（`error_code=automation_rate_limited`）
  且不计失败数；连续失败 5 次自动停用（`disabled_reason=too_many_failures`）并写
  `automation.rule_disabled` 审计事件，成功清零失败计数（§十）。
- **自动化主体 `automation:<rule_id>`**（`flow/automation_principal.py`）：命令层独立
  授权分支；不是项目成员、不继承 `workflow_roles` / `issue_roles`、不冒充 human/owner
  （`project_role` 恒空）。判据 = 规则存在且启用 + revision 与凭据快照一致 + 动作在
  规则 `actions` 声明里 + 项目一致 + 命令动作在窄表内（`issue:set_target_version` /
  `issue:assign` / `task:update_status` / `issue:update`）；无 grant 的同前缀凭据一律
  拒（`automation_principal_denied`，fail closed）。**规则启用本身就是授权来源**：
  被启用规则声明的非门禁迁移（`start` / `normal` / `resolve`）按独立 grant 在
  `task:update_status` 一级通过，不查策略矩阵的 `allowed_roles` / `allow_any_developer`
  （见 §3.3）；门禁类 effect 仍被 `automation_effect_forbidden` 拒绝（见 §12）。
- **v1 核心三动作**（`flow/automation_exec.py`）：`set_target_version` / `assign` /
  `transition`。动作走现有命令层（传外部 `conn`，同事务），不直接写表；`transition`
  仅允许 `start` / `normal` / `resolve` effect（门禁类 effect ⇒
  `automation_effect_forbidden`），按目标 Issue 的 `workflow_policy_key` 快照解析迁移
  边，不回落项目当前 binding。M3 扩展点：`register_action` / `ACTION_HANDLERS`。
- **dry-run**：`GET /v1/projects/{projectId}/automation-rules/{ruleId}/dry-run` 与
  `shepherd automation dry-run` —— 只评估、返回匹配与动作计划，不写 run、不动游标、
  不执行动作。
- **CLI**：`shepherd automation list|show|create|update|enable|disable|delete|dry-run|run|run-once|status`
  统一入口（配置写路径走命令层，审计与 revision 同 API）。

**M4 已落地（运维 / 可观测 / 验收）**：

- **读侧盘点 `flow/automation_doctor.py::automation_inventory(path, config=...)`** ——
  doctor F6 与 `shepherd automation status` 的**唯一真源**（只读，不改库、不修配置；
  详见 §13）。缺表（067 未迁移）判 `absent` 且视为 OK。
- **`scripts/install.sh doctor` F6 事件自动化**：对 `flow.db` 逐项点名坏规则 / 配置
  问题（`ok` / `warn` 两态，WARN 不挡主通道，退出码仍 0）。
- **`shepherd automation status` 增加体检段**：除游标 / 租约 / run 计数外，再报
  `规则总数 / 启用 / 自动停用`、`游标落后`、`运行模式（deployment.automation）`、
  `inventory` 状态与 `problems`。
- **配置体检 `automation_config_view(config)`**：`deployment.automation.*` 类型 / 取值 /
  未知键 + `standalone` 却没有任何 runner 持租约 ⇒ 点名（非法 `mode` 的生效后果是网关
  按 `embedded` 跑，不报错）。
- **验收测试与试点规则**：`tests/test_automation_acceptance.py` 按 §14 十项逐条跑，
  另含三条试点规则端到端（新 Issue 自动 target version；Task claimed 后 Issue start；
  Issue resolved 后 append_task + notify）。

**0.7.1 增补（#260 自定义字段 v3 · M4a / M4b 已落地）**：

**状态（M4a · M4b 已落地，2026-12-27）**：条件投影、值事件目录 / 触发、refs / 规则保存 / doctor F6
切新表、全局字段归档跨项目冲突、选择收窄读面提示均已上线（`automation_context` / `automation_events` /
`automation_condition` / `automation_refs` / `automation_doctor` / `field_selection`）。
**M4b 已落地**：`set_custom_field` 动作的保存 / 执行（`automation_actions` 第 7 项、`automation_refs`
落点实体推导 + literal 校验、`automation_exec._run_set_custom_field` / `plan_action`）、自动化命令层
`set_issue_custom_field` / `set_task_custom_field`（`commands.py`）、`automation_principal`
窄白名单（`issue:set_custom_field` / `task:set_custom_field`）—— 口径见下方「写入动作」与 §7.1。

- **条件投影落地（selection-aware）**：`issue.custom_fields.<key>` 与 `task.custom_fields.<key>` 由**全局** `field_defs` + `field_values` + 项目选择读并 decode，按 `applies_to` 分实体（issue 投影只含 `applies_to` 覆盖 `issue` 的字段，task 投影只含覆盖 `task` 的字段），且**只投影本项目已选择的字段**；缺失 / 归档 / **未选择** / 读失败 fail-closed；`visibility=managers` 运行时按缺失（投影按普通成员 `developer` 口径读，见 `automation_context.RUNTIME_FIELD_ROLE`）。0.7.0 现网 issue 侧恒为空映射（无取值存储）、`task_projection()` 尚无 `custom_fields` 键，详见
  [自定义字段（v3）](custom-fields.md) §8.3。
- **值事件**：`issue.custom_field_changed` / `task.custom_field_changed` 已登记进事件目录并可触发规则（§4.1）；定义 / 选择事件仍不进目录。
- **写入动作**：动作闭集第 7 项 `set_custom_field`（§7.1，M4b 已落地）；写值只走命令层 `set_issue_custom_field` / `set_task_custom_field`，保存期与运行期都按「触发事件落点 + `applies_to` + 本项目已选择」校验；人类值 API 语义不变。
- **引用校验 / 删除冲突切新表**：`automation_refs` 的 `custom_field_enabled(project_id, key, entity_type=...)` 与 doctor F6
  改读全局 `field_defs`（只认 `archived_at_ms IS NULL`），且同时校验 `applies_to` 与**项目选择**
  （另提供 `custom_field_definition` / `custom_field_reference_reason`）；归档被引用字段 ⇒
  `409 automation_reference_conflict`（§5.3），扫描**跨全部项目**。
- **选择收窄**：项目选择收窄不自动禁规则 —— 读面 `GET /v1/projects/{projectId}/fields` 的
  `unavailable_references` 与 doctor 点名，运行期该引用 fail-closed（与 0.6 角色选择同口径）。

## 二、第一性原理与边界

- **事件不另造**：事件类型就是 `domain_events.action`。目录只是「哪些 action 可以
  作为 trigger」的白名单，以及 payload 公开字段说明。
- **规则是消费者**：规则不进 `workflow_*` 表，不新增状态 / 角色 / 迁移边，不把
  `automation` 写进 `workflow_roles`。
- **不发明事件**：目录里每条 action 都对应代码里真实写入 `domain_events` 的一处；
  Issue 创建事件的真实 action 是 `story.created`（兼容期保留的旧名），
  `issue.created` 从未被写入 —— 写 `issue.created` 的规则在配置校验时被拒。
- **声明式、无模板变量**：动作参数是静态配置值，不接受 `{{event.payload.x}}`
  这类插值，动作之间不共享临时返回值。
- **fail-closed**：条件求值遇到缺失路径 / 类型错误 / 投影缺失一律 `false`；
  配置校验遇到未知字段 / 未知事件 / 未知路径一律拒绝。

## 三、运行模型（M1 / M2 落地；M0 只定契约）

### 3.1 触发匹配

规则的 `trigger.events` 复用订阅（`src/shepherd/flow/subscriptions.py`）的 glob
语义：`*` 任意长度、`?` 单字符、大小写不敏感、去重保序；「精确事件 + glob」混用。
glob 必须至少命中一个已登记事件；精确名必须已登记。

### 3.2 求值流程

1. 读 `domain_events` 新行（事件 id > 规则 `start_after_event_id`，> runner 游标）。
2. action 命中规则的 `trigger.events` ⇒ 继续；否则跳过。
3. 读 issue / task / project 当前投影，按条件树求值（`evaluate`）；`{}` = 恒真。
4. 条件为真 ⇒ 按 `actions` 数组顺序执行动作；任何一步失败 ⇒ 整条 run 记为
   `failed`，不再执行后续动作。

### 3.3 动作执行

执行通过既有命令层入口完成（与人类调用同一套命令层校验与事务边界）；自动化执行主体为
`automation:<rule_id>`，不是项目成员、不继承项目 / Issue 角色（`project_role` 恒空），
也不能扩大任何权限 —— 只做规则声明、项目管理员已启用的那件事。

**授权口径（M2 定稿）**：被启用规则声明的**非门禁迁移**（`start` / `normal` /
`resolve`）以**规则启用本身作为独立 grant** 执行 —— 命令层的 `task:update_status` 一级
由自动化主体的独立分支通过（等价维护者档），**不再查策略矩阵的 `allowed_roles` /
`allow_any_developer`**（自动化不是 Issue 角色，没有 `issue_roles` 可匹配）。门禁类
effect（`review_pass` / `qa_pass` / `confirm` / `reopen`）在 `automation_exec` 的 effect
门禁被拒（`automation_effect_forbidden`），命令层也不授权 `issue:gate_decide`（第二道门）。

### 3.4 runner 游标与单活租约

- 游标：`automation_runner_state` 单行（`runner_name='automation'`），
  `last_event_id` 单调前进；`last_tick_at_ms` / `last_error` 用于可观测。
- 租约：`automation_runner_lease` 单行（`lease_name='automation'`），
  `embedded` 与 `standalone` 两种宿主共用同一个租约名，靠数据库写锁串行化，
  保证同一时刻只有一个 runner。
- run log 唯一键 `(rule_id, event_id)` 兼作幂等闸门：同一规则对同一事件最多一条
  终态 run，失败也占位（v1 不自动重试）。

## 四、事件契约

### 4.1 事件目录

实现：`src/shepherd/flow/automation_events.py`（`EVENT_TYPES` / `catalog()`）。
每条条目含 `action`、`resource_type`、`description`、`schema_version`（v1 固定 1）
与 `payload_fields`（名称 / 类型 / 是否必填 / 说明）。覆盖范围：

- Issue：`story.created`、`issue.transitioned`、`issue.assigned`、
  `issue.unassigned`、`issue.role_assigned`、`issue.role_cleared`、
  `issue.target_version_changed`、`issue.parent_changed`、`issue.updated`、`issue.type_changed`、
  `issue.business_line_changed`、`issue.first_owner_set`、`issue.started`、
  `issue.resolved`、`issue.reviewed`、`issue.accepted`、`issue.review_passed`、
  `issue.review_rework`、`issue.qa_passed`、`issue.qa_rework`、`issue.reopened`、
  `issue.done`、`issue.gate_policy_changed`、`story.archived`
- 父工作项（**0.7.3 · #268 已落地**）：`issue.parent_changed` —— `resource_type='issue'`，
  payload `from` / `to`（`to` 必填；清空时为空串）/ `reason` / `actor`；进 trigger 目录，
  但**不新增**条件投影路径（条件照旧只用 `event.*` 与 §4.3 既有路径）。它由
  `PATCH /v1/issues/{issueId}` 的 `parent_issue_id` 变更写入（同义见
  [db-issue-refactor.md](db-issue-refactor.md)「快捷入口与父工作项」）。
- Task：`task.appended`、`task.claimed`、`task.resolved`、`task.cancelled`、
  `task.refused`、`task.dispatched`、`task.reassigned`、`task.declined`、
  `task.updated`、`claim.expired`、`claim.released`、`claim.revoked`
- 交付与验收：`delivery.submitted`、`acceptance.created`、`acceptance.decided`、
  `acceptance.superseded`
- 版本：`version.created`、`version.updated`、`version.started`、
  `version.released`、`version.archived`
- Sprint（**0.7.2 · 迁移 070 已落地**）：`sprint.created`（`name` 必填 / `state` /
  `starts_at_ms` / `ends_at_ms` / `goal`）、`sprint.updated`（`fields` 数组）、
  `sprint.started`（`from` / `to`）、`sprint.closed`（`from` / `to` /
  `open_issue_count` / `forced` / `reason`）—— `resource_type='sprint'`；
  `issue.sprint_changed`（`from` / `to` 必填；清空时 `to` 为空串）——
  `resource_type='issue'`。五条均进 trigger 目录，但**不新增** `issue.sprint` /
  `sprint.*` 条件投影路径（条件只用 `event.*` 与 §4.3 既有路径）；`sprint.*` 事件没有
  Issue 落点，需要落点的动作按既有语义显式失败（`automation_resource_unresolved`），
  不猜 Issue。不新增 Sprint 动作类型，也不借用 `set_custom_field`。
- 项目：`project.operating_mode_changed`、`project.gate_policy_changed`、
  `project.task_settings_changed`、`project.display_name_changed`
- 自定义字段（**0.7.1 · #260 M4a 已落地**）：`issue.custom_field_changed`、
  `task.custom_field_changed` —— 字段值 set / clear 时写入（payload：
  `field_id` / `field_key` / `value_type` / `old_value` / `new_value` /
  `value_revision` / `cleared` / `source` / `request_id`，见 [自定义字段（v3）](custom-fields.md) §8.1）。
  两条事件的 `resource_type` 分别是 `issue` / `task`，对应的条件路径分别是
  `issue.custom_fields.<key>` / `task.custom_fields.<key>`（§4.3）。
  目录 payload 必填字段 `field_id` / `field_key` / `value_revision` / `cleared`；值事件可触发规则，actor 以 `automation:` 开头不级联。
  另：`field.def_created` / `field.def_updated` / `field.def_archived`（全局定义）、
  `field.project_selection_changed`（项目选择审计）与 identity 的
  `identity.attribute_changed` **均不进** trigger 目录（见 [自定义字段（v3）](custom-fields.md) §8.2 / §9.6）。

### 4.2 规范化事件信封

`normalize_event()` 把一条 `domain_events` 行翻成只读信封：
`event_id` / `event_type` / `schema_version` / `occurred_at_ms` / `project_id` /
`actor_uid` / `actor_agent` / `on_behalf` / `resource_type` / `resource_id` /
`before_rev` / `after_rev` / `payload`（深拷贝副本）。未知 action 也照样成信封，
是否可触发由目录判断。

### 4.3 只读资源投影（路径白名单）

条件只能读以下路径（`validate_path` 强制）：

- `event.<信封字段>`（标量）与 `event.payload.<key>`（payload 顶层标量 / 数组）
- `issue.id` / `issue.status` / `issue.issue_type` / `issue.business_line_key` /
  `issue.workflow_policy_key` / `issue.target_version` / `issue.assignee` /
  `issue.owner` / `issue.archived`
- `issue.roles.<role_key>`（该角色当前 uid；不存在 / 空串视为缺失）
- `issue.custom_fields.<key>` —— **0.7.1 · #260 起**由全局 `field_defs` + `field_values`
  + 项目选择读并 decode 成当前值映射（缺失字段不出现），只含 `applies_to` 含 `issue` 的字段
  （`issue` / `both`）**且本项目已选择**的字段。缺失 / 归档 / 未选择 / 读失败一律 fail-closed
  （路径缺失 ⇒ 条件 `false`）。0.7.0 现状：只有字段定义、没有取值存储 ⇒ 该投影恒为空
  映射（`issue_projection()` 里写死 `{}`）。`visibility=managers` 的字段在条件运行时
  按缺失处理（fail-closed，不让普通成员借条件推断取值）。
- `task.id` / `task.issue_id` / `task.status` / `task.role_key` / `task.assignee`
- `task.custom_fields.<key>` —— **0.7.1 · #260 起**，与 `issue.custom_fields.<key>` 同源
  （全局 `field_defs` + `field_values` + 项目选择，`task_projection()["custom_fields"]`），只含
  `applies_to` 含 `task` 的字段（`task` / `both`）**且本项目已选择**的字段。值类型、操作符闭集、缺失语义与
  issue 路径完全一致；缺失 / 归档 / 未选择 / 读失败 fail-closed；`visibility=managers` 同规则。
  实体错配按「字段未启用 / 路径缺失」处理：`applies_to` 不含 `task` 的字段（或未在本项目选择）被
  `task.custom_fields.<key>` 引用 ⇒ 保存期拒绝、运行期 fail-closed。详见
  [自定义字段（v3）](custom-fields.md) §8.3。
- `project.id`

**语义约束**：投影是**求值时刻的当前状态**，不是事件发生时的历史快照。需要「事件
当时的值」用 `event.payload.*`（如 `event.payload.to`）；不要拿 `issue.status`
去猜历史状态。

## 五、规则模型与配置校验

### 5.1 `automation_rules` 字段

迁移 `067_automation_foundation.sql`（`src/shepherd/migrations/`）：

- `id`（主键，`rule_<16 hex>`，服务端生成）
- `project_id`（外键 → `projects(id) ON DELETE CASCADE`）
- `name`（≤120）/ `description`（≤500）
- `enabled`（0/1，默认 1）
- `rule_revision`（首次 1，每次成功修改 +1）
- `trigger_json` / `condition_json` / `actions_json`（规范化 JSON）
- `start_after_event_id`（规则激活边界：只处理其后的事件，防历史补跑）
- `disabled_reason` / `consecutive_failures`（自动停用）
- `created_by` / `created_at_ms` / `updated_by` / `updated_at_ms` / `deleted_at_ms`

### 5.2 校验与限制

实现：`src/shepherd/flow/automation_rules.py::validate_rule_input`。失败一律抛
`AutomationRuleError`（code `automation_rule_invalid`，`details.reason` 稳定机读码、
`details.field` 字段路径）：

- `name` 必填、≤120；`description` ≤500；`enabled` 必须布尔；未知顶层字段拒绝。
- `trigger.events`：1–20 项；事件模式字符只允许字母数字与 `_ . - :` 与 glob `* ?`；
  精确事件必须登记在目录；glob 必须至少命中一个目录事件；去重保序。
- `condition`：结构 / 操作符 / 路径白名单；深度 ≤5；节点 ≤50；未知字段拒绝；
  `{}` 或省略 = 恒真。
- `actions`：1–10 项；动作类型属于闭集；参数闭集字段、未知字段拒绝；必填项缺失 /
  类型不符 / 超长 / 非法格式各给独立 reason；`actions_json` 序列化后 ≤32KB；
  `transition.to_status` 不得为 `done`。
- 引用（需 DB，经 `ReferenceChecker` 注入）：状态 / 角色 key 存在且未删除、版本属于
  本项目且未归档、成员资格（`assign` / `append_task` 至少 developer，`notify`
  只要求成员）、自定义字段在本项目启用（**0.7.1 · #260 起**：全局 `field_defs` 未归档
  + `applies_to` 覆盖实体 + **本项目已选择**；0.7.0 现网查 legacy `project_field_defs`）。0.7.1 追加：
  **两种条件路径前缀** `issue.custom_fields.<key>` 与 `task.custom_fields.<key>` 以及
  `set_custom_field` 动作的 `field_key` 都走本项引用校验，并**按实体类型与项目选择**校验字段启用
  （checker 需区分实体：`custom_field_enabled(project_id, key, entity_type=...)` 或等价接口，
  `issue` / `task` 前缀与动作落点各自推导，不能只查 key）—— `issue.custom_fields.<key>`
  只接受 `applies_to` 含 `issue` 且本项目已选择的字段，`task.custom_fields.<key>` 只接受含 `task`
  且本项目已选择的字段，错配 / 未选择按未启用 / 缺失处理；
  操作符 / literal 按字段类型校验（`enum_json` 的**选项对象**按 `label` 匹配 ——
  `disabled=true` 的选项不得作为**新** literal；存量规则里已引用后置禁用选项的 literal
  在运行期仍按原值求值、不自动失效；`validation_json`），失败保持
  `automation_rule_invalid`（`details.reason` 按现有命名扩展）；`visibility=managers`
  的字段要求规则作者可见（规则写面 `workflow:manage` 最低 maintainer / owner 天然可见 ——
  M4a 按隐式满足落地，未另设显式 visibility 检查）。

### 5.3 项目隔离与删除冲突

- 规则、条件引用的状态 / 角色 / 版本 / 成员全部按项目隔离：版本必须属于同一项目，
  成员资格来自 `project_members`，状态 / 角色来自全局目录。
- 0.6 删除自定义状态 / 角色前的冲突扫描已接线（0.7.0 · #432 M3）：
  `automation_refs.find_rule_ids_referencing` 由 M3 的删除命令直接调用 —— 命中 ⇒ `409 automation_reference_conflict`、
  `details.rule_ids` 列出命中的未软删规则、**拒删且不改写规则**（`migrate_to` / `mode=migrate`
  也一样）；读不出引用清单（`sqlite3.Error`）同样 fail closed；软删规则不挡清理；
  缺 067 表时行为与 0.7.0 之前逐字一致。写入前引用校验（`ProjectReferenceChecker`，
  `create` / `update` 都跑）仍是第一道门。编辑路径只改 label / category /
  business_line_key，不改 key，所以不会制造悬空引用。
  已知边界：`delete_version` / 撤销成员目前只有写入前校验（删除后会让版本 / 成员
  引用悬空），没有 409 挡板，留给后续里程碑。
- 状态引用收集范围（`automation_refs.referenced_status_keys`）：条件里 `issue.status` 的
  `eq` / `in` 与 `ne`（标量值 —— `ne triage` 引用着 `triage`，删了它条件语义会静默改变），
  以及动作的 `transition.to_status`。`exists` 不看 value、`contains` 是子串语义，两者都不计入
  （避免误报）。
- **归档全局自定义字段（0.7.1 · #260 M4a 已落地）**：`POST /v1/custom-fields/{fieldId}/archive`
  前用同一套 `automation_refs.find_rule_ids_referencing` 扫描引用，扫描面必须覆盖**两种条件
  前缀**（`issue.custom_fields.<key>` 与 `task.custom_fields.<key>`），以及 `set_custom_field`
  动作的 `field_key` 参数，且**跨全部项目的规则**（定义是全局的，归档影响所有项目）。
  命中未软删规则 ⇒ `409 automation_reference_conflict` + `details.rule_ids`（附 `project_ids`），
  拒归档且不改写规则；软删规则不挡；读不出引用清单同样 fail-closed。扫描按 key 命中
  （不因实体错配 / 未选择 / 规则本身不合法而放过：宁可多拦，不错放）。
- **项目选择收窄不触发 409**：`PUT /v1/projects/{projectId}/fields/selection` 移除仍被本项目
  规则引用的字段时**不阻止**（与 0.6 角色选择一致）：规则不自动改，项目读面
  `unavailable_references` 与 doctor 点名，运行期该引用 fail-closed（§4.3 / §5.2）。
  移除保护 `409 field_in_use` 只看**本项目工作项是否仍有该字段的值**
  （见 [自定义字段（v3）](custom-fields.md) §6.2）。

## 六、条件 DSL

实现：`src/shepherd/flow/automation_condition.py`。

### 6.1 语法

- 组合节点：`{"all": [...]}` / `{"any": [...]}` / `{"not": <节点或单元素数组>}`；
  每个节点必须有且只有一个组合键或叶子结构；`all` / `any` 的数组非空。
- 叶子：`{"path": "...", "op": "...", "value": ...}`。
- 操作符闭集：`eq` / `ne` / `in` / `contains` / `exists` / `gt` / `gte` / `lt` / `lte`。
  没有正则、没有 `eval`、没有函数调用。
- 值边界：字符串 ≤512；`in` / 列表型 `contains` ≤20 项；`exists` 的值必须布尔；
  `gt` / `gte` / `lt` / `lte` 只接受数字或字符串（ISO 时间字符串）。

### 6.2 求值语义（纯函数，fail-closed）

- 缺失路径 / 投影不可用 ⇒ `false`；`ne` 对缺失路径也为 `false`（缺失不满足任何
  正向断言），「不存在」只能用 `exists: false` 表达。
- 同类型严格比较：数字与字符串不隐式转换；`bool` 与数字不混（`true` ≠ `1`）。
- `contains`：字符串 ⇒ 子串；数组 ⇒ 元素严格相等命中（值可为标量或标量数组）。
- 任何运行期异常 ⇒ `false`，`evaluate_with_reason` 返回原因码。
- 投影缺失（例如事件没有 issue 投影时评估 `issue.*`）⇒ 该路径视为缺失。

## 七、动作闭集

实现：`src/shepherd/flow/automation_actions.py`（`ACTION_SPECS` / `action_specs()`）。
新增动作类型必须改代码 + 契约 + 测试 + 文档，不能通过配置动态注册。

### 7.1 六个 v1 动作（0.7.0）+ 0.7.1 新增 `set_custom_field`

- `set_target_version`：`{version_id}` —— 设置事件对应 Issue 的 target version
  （本项目、未归档）。
- `assign`：`{assignee_uid}` —— 指派 Issue 经办人（项目有效成员、至少 developer；
  v1 不允许撤销）。
- `transition`：`{to_status, reason}` —— 发起一次生命周期迁移；只允许
  `start` / `normal` / `resolve` 类 effect；门禁类 effect 在运行时被拒
  （code `automation_effect_forbidden`）；不得指向 `done`。
- `append_task`：`{title, description?, role_key?, assignee_uid?}` —— 追加一个 Task。
- `notify`：`{recipient_uids, title, message}` —— 见 7.2。
- `archive`：`{reason}` —— 归档 Issue（仍受归档守卫与完成条件约束）。
- **`set_custom_field`（0.7.1 · #260 M4b，已落地）**：`{field_key, value}` —— 写事件
  对应 Issue / Task 的自定义字段值；`value: null` 表示**清除**（不另设
  `clear_custom_field`）。参数闭集：`field_key` 必填（形态同字段 key：`^[a-z][a-z0-9_]{1,39}$`，
  `is_valid_field_key` 同源）、`value` 必填但**可空**（`ParamSpec.nullable` / `type="any"`，
  体积上限沿用 `actions_too_large` 的 32KB 口径）；未知键 / 缺键 / 空 key / 超长 / 形态不合法
  在动作校验期拒（`unknown_action_field` / `missing_action_field` / `action_field_empty` /
  `action_field_too_long` / `action_field_invalid`）。保存时校验字段全局存在 / 未归档 /
  类型可接受，按落点实体类型校验 `applies_to`（写到 Task 须含 `task`，写到 Issue 须含 `issue`），
  且**本项目已选择该字段**；落点由 `automation_refs.action_entity_type(trigger)` 从**触发事件
  资源类型**推导（全 `issue` ⇒ `issue`、全 `task` ⇒ `task`；混合 / 未登记 ⇒ 空，按「任一可选
  实体 + 已选」查）；不可用 ⇒ `automation_rule_invalid`（`details.reason=custom_field_not_enabled`）。
  非空 `value` 走 `automation_condition.validate_custom_field_literal` 同一入口
  （`multi_enum` 先判整体数组再按 `OP_CONTAINS` 逐项校验；类型 / enum 停用选项 / `validation_json`
  / `datetime` 规范 UTC；reason 仍是 `custom_field_value_type_mismatch` /
  `custom_field_value_not_allowed` / `custom_field_literal_not_canonical`）；`value: null` 不校验
  字面量。运行期**再次**校验（字段可能已变更 / 归档 / 被改 `applies_to` / 被移出选择 ⇒ 命令层
  `field_not_selected_in_project` / `unknown_field` / `field_value_*` 拒，runner 记动作与 run
  失败、零写入）；
  走命令层 `set_issue_custom_field` / `set_task_custom_field`（runner 按落点二选一），不直接写表；
  同一事务写值 + 值事件 + 领域事件，`value: null` ⇒ 删行 + `clear` 值事件 + 领域事件
  `cleared=true` / `new_value=null`；写值 `source='automation'`、`actor_uid=automation:<rule_id>`。
  `automation_principal.ALLOWED_COMMAND_ACTIONS` 加窄白名单
  `issue:set_custom_field` / `task:set_custom_field`；不新增权限档，自动化主体按规则
  启用授权，不继承项目角色，字段的 `editable_roles_json`（人类角色收窄）**不套用**于
  自动化（`visibility` 同样不挡）；人类 / 智能体凭据调这两个命令名不在
  `authz.ACTION_MIN_ROLE` ⇒ `unknown_action` fail closed。执行后产生
  `issue.custom_field_changed` / `task.custom_field_changed`（§4.1），
  `actor` 以 `automation:` 开头 ⇒ runner 不级联触发（§7.3 防环）。详见
  [自定义字段（v3）](custom-fields.md) §8.4。

### 7.2 `notify`

产生一条内核事件 `automation.notify_requested`（只写事件账本，不做网络发送）：
`recipient_uids` 1–20 个项目成员；`title` ≤200；`message` ≤2000。真正的投递由通知桥
按事件白名单决定（见 [notify-bridge.md](notify-bridge.md)）。

### 7.3 执行顺序与失败语义

- 按 `actions` 数组顺序执行，不并行；动作之间不共享临时返回值。
- 动作失败 ⇒ 记 `error_code` / `error_message`，run 终态 `failed`，后续动作不执行。
- 自动化执行主体 `automation:<rule_id>` 产生的事件**不再触发规则**（防级联）。

## 八、审计事件（M1）

规则写操作写 `domain_events`：`resource_type='automation_rule'`，action 为
`automation.rule_created` / `automation.rule_updated` / `automation.rule_enabled` /
`automation.rule_disabled` / `automation.rule_deleted`（常量登记在
`automation_rules.py`）。

## 九、执行与 run log

### 9.1 `automation_runs` 字段

append-only 终态 run log（不更新、不删除）：

- `id`（主键，`run_<16 hex>`）、`project_id`、`rule_id`、`rule_revision`、
  `rule_name`（快照，改名 / 软删后仍自解释）
- `event_id` / `event_action` / `trigger_actor_uid`
- `resource_type` / `resource_id` / `issue_id`
- `status`（`succeeded` / `failed`）、`actions_json`（动作计划与逐动作结果）
- `error_code` / `error_message`、`started_at_ms` / `finished_at_ms` / `duration_ms`
- 唯一 `(rule_id, event_id)`；**不挂外键** —— run 历史比规则 / 项目活得久。

## 十、限流与自动停用（M2 已落地）

- 单规则 / 单项目限流命中 ⇒ 该次 run 记 `error_code='automation_rate_limited'`。
- 连续失败达到阈值（默认 5）⇒ 规则自动停用，`disabled_reason='too_many_failures'`；
  重新启用（0 → 1）清空 `consecutive_failures` / `disabled_reason` 并刷新
  `start_after_event_id`。

## 十一、API 面（M1 配置面 + M2 dry-run）

实现：`src/shepherd/api/app.py`（路由与头校验）+ `src/shepherd/flow/commands.py`
（`create_automation_rule` / `update_automation_rule` / `delete_automation_rule`）+
`src/shepherd/flow/automation_config.py`（只读投影）+ `src/shepherd/api/errors.py`
（2 个错误码）。契约：`docs/contracts/api-v1.yaml`（6 操作 / 8 schema / 2 错误码）。

> **范围**：只做**配置面** —— 规则的读 / 写 / 启停 / 软删与事件目录。**没有 runner、
> 没有条件求值执行、没有动作执行**（见 §一 的范围红线）；也**没有 CLI**（配置 CLI
> 由 M2 的 `shepherd automation` CLI 一并交付）。M2 在配置面之上加了一条只读
> `dry-run` 端点（与 `shepherd automation dry-run` 同源）与 runner / 三动作 / CLI，见 §一。

### 11.1 六个端点

| 方法与路径 | 用途 | 权限 |
|---|---|---|
| `GET /v1/projects/{projectId}/automation-rules` | 规则清单（未软删，按 `created_at_ms, id` 升序）；`{"project_id", "items"}` | 项目读（`project:read`，成员可读） |
| `POST /v1/projects/{projectId}/automation-rules` | 新建规则（201）；`{"rule", "revision", "changed"}` | `workflow:manage`（最低 maintainer / owner，含智能体） |
| `GET /v1/projects/{projectId}/automation-rules/{ruleId}` | 单条规则详情（规则视图本体） | 项目读（`project:read`） |
| `PATCH /v1/projects/{projectId}/automation-rules/{ruleId}` | 修改 / 启停（200）；同值 ⇒ `changed=false` | `workflow:manage` |
| `DELETE /v1/projects/{projectId}/automation-rules/{ruleId}` | 软删除（200）；`{"rule_id", "deleted_at_ms", "revision"}` | `workflow:manage` |
| `GET /v1/automation/event-types` | 事件目录（可作为 `trigger.events` 的事件 + 动作闭集） | 任意已认证调用者（全局公共目录） |
| `GET /v1/projects/{projectId}/automation-rules/{ruleId}/dry-run` | **M2** 只读预览（`event_id` / `limit`）：返回匹配与动作计划，不写 run、不动游标、不执行动作 | 项目读（`project:read`） |

- **读面可见性**同项目读：非成员 / 项目不存在 ⇒ 404 `project_not_found`（不区分）。
  读面只投影规则本体（`id` / `project_id` / `name` / `description` / `enabled` /
  `revision` / `trigger` / `condition` / `actions` / `start_after_event_id` /
  `disabled_reason` / `consecutive_failures` / 创建与更新信息），**不返回 run 历史**。
  `revision` 取 `rule_revision` 列（与 0.6 配置读面同名）⇒ 读到的值可直接回填
  `If-Match`。
- **写权限**走与 0.6 全局配置同一条 gate（`workflow:manage`，action 复用既有
  `task:manage` 授权范围，不新增权限档）：`acting_as` 的生效身份与 owner 天花板原样
  生效；非成员 404，developer / reporter 403 `forbidden_role`。
- **降级**：缺表（067 未装）⇒ 清单 200 + 空数组、详情 404 `automation_rule_not_found`
  （不 500）。
- 事件目录与配置校验**同源**（`automation_events.catalog()`，经
  `automation_config.event_catalog()`），客户端不需手抄第二套目录。

### 11.2 `Idempotency-Key` / `If-Match` / 边界刷新

- **`Idempotency-Key` 必填**：三个写端点都要（含无请求体的 DELETE）；缺 ⇒ 400
  `invalid_argument`（`details.reason=idempotency_key_required`）。同一把键重放
  直接回放首次响应（含状态码），不新建第二条规则、不重复改写；幂等登记在版本检查
  之前 —— 重放不会被自己刚涨过的 revision 判成 409。
- **`If-Match: "rev=N"` 必填**：缺 ⇒ 400 `invalid_argument`（`reason=if_match_required`），
  不可解析 ⇒ `reason=if_match_invalid`。
  - 新建：必须是 `rev=0`，给别的值 ⇒ 409 `version_conflict`；
  - 修改 / 软删：必须等于当前 `revision`，不符 ⇒ 409 `version_conflict` 且**不落库**。
- **同值 PATCH**（内容与 `enabled` 都没变，按规范化序列化比较）⇒ 200
  `changed=false`，不涨 revision、不写事件。
- **PATCH 语义是整体重新校验**：body 是创建字段（`name` / `description` / `enabled` /
  `trigger` / `condition` / `actions`）的子集，补丁叠到当前规则上**重跑** trigger /
  condition / actions + 0.6 引用校验，不是局部放过。
- **`start_after_event_id` 激活边界刷新**：
  - 新建 ⇒ `max(domain_events.id)`（不对创建前的历史事件补跑）；
  - 内容修改（`name` / `description` / `trigger` / `condition` / `actions` 任一变化）
    或重新启用（`enabled` 0→1）⇒ 刷新为当前 `max(domain_events.id)`；
  - 0→1 同时清空 `disabled_reason` / `consecutive_failures`；
  - 停用（1→0）与同值 PATCH **不动**边界。
- **软删除**：写 `deleted_at_ms` + `revision + 1`，不物理删行、**不碰**
  `automation_runs`（run 历史比规则活得久）；删除后读面一律不可见，不可恢复启用。
- **审计**：每个写操作写一条 `domain_events`（`resource_type=automation_rule`，
  payload 含 `operation` / `before` / `after` / `revision` / `actor`；`automation.rule_created`
  / `updated` / `enabled` / `disabled` / `deleted`，见 §八）。内容与启停同时变 ⇒
  两条事件同一 revision（先 `updated`，再 `enabled` / `disabled`）。
- **校验失败一律不落库**：未知字段 / 未知动作 / 未知事件 / 未知路径 / 悬空引用 ⇒
  400 `automation_rule_invalid`（`details.reason` 机读码、`details.field` 字段路径）。

### 11.3 错误码

- `automation_rule_invalid`（400；`details.reason` 指明具体校验失败、`details.field` 字段路径）
- `automation_rule_not_found`（404；规则不存在 / 已软删 / 属于别的项目，对外不区分）
- `version_conflict`（409；`If-Match` 与当前 revision 不符）
- `forbidden_role`（403；成员身份成立但不足 `workflow:manage`）
- `project_not_found`（404；非成员 / 项目不存在，读写面同口径）
- `automation_effect_forbidden`（403；门禁类 effect 不可自动执行 —— M3 运行时产生）
- `automation_reference_conflict`（409；删除状态 / 角色命中规则引用，`details.rule_ids` 列出命中的未软删规则 —— M3 已接进 0.6 删除命令，见 §5.3；0.7.1 起同样用于**归档被引用的全局自定义字段**，扫描覆盖条件与 `set_custom_field` 动作参数，且**跨全部项目**、`details` 附 `project_ids`）
- `automation_rate_limited`（run log `error_code` —— M3）

## 十二、与 0.6 workflow 配置的衔接

- 状态 / 角色 / 迁移边 / 门禁策略仍由 0.6 的 `workflow_*` 表与
  `src/shepherd/flow/workflow_config.py` 定义；本机制只**读**它们做引用校验。
- 规则的 `transition` 读 0.6 的迁移策略快照（effect 与目标状态按目标 Issue 的
  `workflow_policy_key` 解析，`normal` 边按稳定 `transition_key` 执行），但**授权来源
  是规则启用**而不是策略矩阵的 `allowed_roles`：非门禁 effect（`start` / `normal` /
  `resolve`）由自动化主体独立 grant 在 `task:update_status` 一级通过（见 §3.3），
  自动化不继承任何项目 / Issue 角色，也不改写它们；门禁类 effect 仍被两道门拒绝
  （`automation_effect_forbidden` + 命令层不授权 `issue:gate_decide`）。
- 删除自定义状态 / 角色、删除版本、撤销成员都可能让规则引用悬空：写入前校验 + 删除
  前冲突扫描（5.3）双保险。

## 十三、运维与可观测（M4 已落地）

- **单一真源**：`flow/automation_doctor.py::automation_inventory(path, config=...)` 只读盘点
  `flow.db` + `deployment.automation` 配置，返回
  `{state, problems[], counts{...}, runner{...}, lease{...}, config{...}, checked_at_ms}`
  （`checked_at_ms` = 本次盘点判据所用的 `now`，与 tick 过旧 / 租约过期同一时钟；
  `runner.tick_stale_ms` = 本次生效的 tick 过旧阈值）。
  `state`：`absent`（库 / 自动化表不存在，未启用能力 = OK）/ `ok` / `warn`（有
  `problems`）/ `unavailable`（只读连接打不开）。**只报告，不改库、不修配置**。
- **doctor F6**：`scripts/install.sh doctor` 在 F5 工作流配置之后对 `flow.db` 跑同一份
  盘点，`[OK] F6 事件自动化` / `[WARN] F6 事件自动化`（WARN 不挡主通道，退出码仍 0），
  无框架解释器或读不了 ⇒ WARN「取不到」不静默。
- **`shepherd automation status`**：在游标 / 最近 tick / `last_error` / 租约 / run 计数
  之外，追加 `规则总数 / 启用 / 自动停用`、`游标落后（event 数）`、`运行模式`、
  `体检（inventory）` 与逐条 `problems`；`--json` 里是 `runner` / `lease_holder` /
  `runs` / `config` / `inventory{state, problems, counts}`。
- **盘点项**（判据与 runner 读侧一致，fail-closed）：
  - 规则 JSON 损坏 / 未知 action / 无效 trigger / 无效 condition / 无效 actions ⇒ 该
    规则在 runner 会被跳过 ⇒ 逐条点名 `rule <id>: ...`；
  - 0.6 引用悬空（状态 / 角色 / 版本 / 成员 / 自定义字段 / 低于 developer 的成员）⇒ 逐条
    点名（自定义字段的定义行 **0.7.1 起在全局 `field_defs`（只认 `archived_at_ms IS NULL`）**，
    0.7.0 现网还在 legacy `project_field_defs`；字段归档 / 删除 / **项目未选择**后
    `issue.custom_fields.<key>` / `task.custom_fields.<key>` 取不到 ⇒ 规则静默不触发；
    写侧 `validate_references` 已拦，读侧点名兜底。0.7.1 起按**项目 + 实体类型**判启用：
    `issue.custom_fields.*` 查 `applies_to` 含 `issue` **且本项目已选择**，
    `task.custom_fields.*` 含 `task` **且本项目已选择**，`set_custom_field` 按动作落点查，
    实体错配 / 未选择与归档 / 缺失同口径点名；全局字段归档跨全部项目扫描见 §5.3。
    （M4a 已落地：`automation_doctor._check_rule_references` 逐条点名 `rule <id>: dangling custom field
    <key> [condition (path) / action (type)] — <未选 / 已归档 / applies_to 错配>`，判据走
    `ProjectReferenceChecker.custom_field_reference_reason` → `field_selection.reference_reason`；
    不再读 legacy `project_field_defs`）；
  - `disabled_reason=too_many_failures` 的自动停用规则 ⇒ 点名；
  - 最近 60s 内的 `automation_rate_limited` run ⇒ 点名；
  - runner 游标未初始化 / 落后于 `max(domain_events.id)` / 最近 tick 过旧且仍有启用规则 /
    `last_error` 非空 ⇒ 点名；**tick 过旧阈值 = `max(60s, 2 × poll_interval)`**（默认
    `poll_interval=2` ⇒ 60s 不变；`poll_interval > 30s` 时按 2×poll_interval 放宽，合法
    大间隔配置不再被持续误报「no runner is ticking」）；`standalone` 的「没人消费」判据
    用同一阈值；
  - 读侧查询失败（`automation_runs` / `automation_runner_state` / `automation_runner_lease`
    / `domain_events` 表损坏或查询报错）⇒ 向 `problems` 追加 `runs: <exc>` /
    `runner state: <exc>` / `runner lease: <exc>` / `events: <exc>`，**不吞成「无数据」**
    （返回结构不变、不抛异常，由 `problems` 统一置 `state=warn`）；
  - 租约过期残留（`expires_at_ms <= now`）⇒ 点名（上一个 runner 没正常释放）；
  - `deployment.automation.`* 类型 / 取值错误、未知键（非法 `mode` 会被网关静默按
    `embedded` 跑）、`standalone` 却没人持租约 ⇒ 点名；
  - 四张自动化表只存在一部分（迁移半截）⇒ 点名缺失表。
- **不在盘点范围（只读约束）**：不改规则、不修游标、不删租约、不改 profile 配置、
  不触发 runner；修复路径仍是既有 CLI / API（`shepherd automation show|update|delete`
  与 `deployment.automation.*` 配置）。

## 十四、验证

```bash
python -m pytest tests/test_automation_foundation.py tests/test_automation_events.py -q
python -m pytest tests/test_automation_validation.py tests/test_automation_condition.py -q
python -m pytest tests/test_automation_refs.py -q
python -m pytest tests/test_migration_upgrade_window.py tests/test_schema_baseline.py -q
python3 scripts/flow-db-migration-audit-001.py
# M1（配置面 API）：规则配置 6 端点 + 契约一致性 + 派生的配置事实表
python -m pytest tests/test_automation_rules_api.py tests/test_api_contract_conformance.py -q
python -m pytest tests/test_config_facts_table.py -q
python3 scripts/gen-config-table.py --check
# M2（runner + 三动作 + dry-run + CLI）
python -m pytest tests/test_automation_runner.py tests/test_automation_cli.py -q
# M3（六个动作齐 + 六动作端到端 + 0.6 删除路径引用冲突）
python -m pytest tests/test_automation_m3_actions.py -q
python -m pytest tests/test_automation_reference_conflict.py -q
# M4（doctor F6 + 运维体检 + 验收/试点）
python -m pytest tests/test_automation_doctor.py tests/test_automation_acceptance.py -q
# 0.7.1 · #260 M4a/M4b（自定义字段事件 / 投影 / refs / F6 / set_custom_field）
python -m pytest tests/test_custom_fields_automation.py -q
bash scripts/check-docs.sh && bash scripts/prepush-redline-check.sh
```

- `tests/test_automation_foundation.py` —— 迁移 067 与 `ensure_schema()` DDL 逐字同构、
  幂等、缺表自愈、唯一约束与 CHECK、项目删除级联规则但保留 run、不碰 0.6 表。
- `tests/test_automation_events.py` —— 关键事件已登记、目录 action 都出现在源码里、
  信封字段、glob 与订阅同源。
- `tests/test_automation_validation.py` —— 每个动作 / 每个操作符 / 边界 / 未知字段 /
  未知事件 / 非法 glob / 未知路径 / 缺失值 / 类型不匹配。
- `tests/test_automation_condition.py` —— `all` / `any` / `not`、比较、`in`、
  `contains`、`exists`、fail-closed 与投影语义。
- `tests/test_automation_refs.py` —— 状态 / 角色 / 版本 / 成员 / 自定义字段引用校验、
  删除冲突扫描、只读性；0.7.1 追加：自定义字段引用校验含**全局定义未归档 + `applies_to` 覆盖实体 +
  本项目已选择**（`custom_field_enabled(project_id, key, entity_type)` 或等价接口），
  全局字段归档跨全部项目扫描（`rule_ids` + `project_ids`）。
- `tests/test_automation_rules_api.py`（M1）—— 6 端点：权限（成员可读 / `workflow:manage`
  写 / 非成员 404 / developer 403）、`Idempotency-Key` 重放、`If-Match` 乐观锁（`rev=0`
  新建 / 陈旧 revision 409）、`start_after_event_id` 边界刷新（新建 / 内容修改 / 重新
  启用 / 停用不动）、同值 `changed=false`、软删不可见、审计事件 `automation.rule_*`、
  校验失败不落库、缺表降级。
- `tests/test_api_contract_conformance.py` —— 契约操作账本与已接业务路由的一致性
  （M1 的 6 个操作 / 8 个 schema / 2 个错误码已入账；M2 追加 dry-run 操作与 schema）。
- `tests/test_automation_runner.py`（M2）—— runner 核心：单活租约与过期接管、游标
  首次基线 / 重启续跑、`(rule_id, event_id)` 幂等、单规则单事务整笔回滚、failed run
  不拖垮其他规则、`automation:` 事件跳过（防循环）、限流写 failed run 不执行动作、
  连续 5 次失败自动停用 + 审计事件 + 成功清零、条件在真实投影上求值、dry-run 只读
  与门禁 effect 预报、三动作走命令层（`assign` / `transition` / `set_target_version`）、
  自动化主体授权（无 grant 拒 / revision 不一致 / 未声明动作 / 项目不一致 / 禁用 /
  门禁命令动作拒绝 / 独立 principal 无项目角色）、策略快照解析（项目当前 binding 不
  影响老 Issue 的 `workflow_policy_key`；未知策略 key fail closed）、`deployment.automation`
  embedded / standalone 配置解析；M2-fix 追加：run_id == `automation_runs.id` == 动作幂等键
  前缀（成功 / 失败 run）、单规则异常隔离（RuntimeError 不阻塞同事件其他规则且游标前进）、
  `run_forever` 单轮异常不退出、`normal`（自定义迁移）与 `resolve` 两条成功路径 + 审计
  主体 `automation:<rule_id>`、门禁 effect 仍被拒。
- `tests/test_automation_cli.py`（M2）—— `shepherd automation` 单一入口：配置全生命周期
  走命令层（审计与 revision）、非 owner 拒绝、坏 JSON 退出码 2 不落库、`dry-run` 只读、
  `run-once` 消费事件并生效、`status` 报告游标 / 租约 / run 计数；`--db` 统一（所有子命令
  同一个库：项目解析 / 读面 / 配置写 / dry-run / delete 不串库）。
- `tests/test_automation_rules_api.py`（M2 追加）—— `GET .../{ruleId}/dry-run`：
  返回匹配与动作计划、无副作用（不写 run / 不动游标 / 不改 Issue）、`event_id` /
  `limit` 校验、权限同项目读、404 `automation_rule_not_found`（含事件不存在）。
- `tests/test_automation_m3_actions.py`（M3）—— 六个动作走命令层：`append_task`（角色 /
  预设 / 终态拒绝 / 重开）、`notify`（只写账本、收件人运行时校验）、`archive`（门禁
  守卫）、`transition` 门禁 effect 拒绝、端到端两轮扫描、run log 审计、dry-run 计划。
- `tests/test_automation_reference_conflict.py`（M3）—— 删除被规则引用的状态 / 角色
  ⇒ 409 `automation_reference_conflict` + `rule_ids`，规则 JSON 原样不动；软删规则不
  阻塞清理；缺 067 时行为与 0.7.0 前一致。
- `tests/test_automation_doctor.py`（M4）—— `automation_inventory` / `automation_config_view`：
  新鲜库 `ok`、缺表 `absent` / 半截表 `warn`、规则 JSON 损坏 / 未知 action / 无效 trigger /
  无效 condition、状态 / 角色 / 版本 / 成员引用悬空、自动停用、限流 run、游标未初始化 /
  落后 / tick 过旧、租约过期残留、配置类型与取值错误 / 未知键 / standalone 无 runner；
  只读（不建 `-wal`）；并真跑 `install.sh doctor` 断言 F6 的 OK / WARN 两态。
- `tests/test_automation_acceptance.py`（M4）—— §14 十项逐条在真实命令层 + 真实
  `flow.db` 上跑（触发 / 条件 / 动作与门禁 / 幂等与回滚 / 恢复 / 防循环 / 审计 / 权限 /
  0.6 兼容与删除冲突 / dry-run）+ 三条试点规则端到端。
