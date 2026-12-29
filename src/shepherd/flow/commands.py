"""命令服务 —— **单一事务边界**上的写命令（批 2）。

依据（唯一权威）：

- ``docs/design/api-and-state-integrity.md`` §3.2（唯一写入口）/ §6（领取与租约）/
  §7（Run 与接管）/ §8（交付与验收）/ §10（审计与幂等）
- ``docs/contracts/api-v1.yaml``（路径、参数、错误码枚举）
- ``docs/contracts/state-integrity-schema.sql``（表结构；本模块**不建表**）

## 为什么必须先有这一层

同一个事实若有两个写入口，原子性就无处安放 —— 不可能在 HTTP 层做跨语句事务。
因此本模块是**判定与写入的唯一事务边界**：接口层（批 3）只做认证、参数校验与调用，
**不允许**出现任何 ``INSERT`` / ``UPDATE`` / ``DELETE`` 字面量。

## 七条业务命令

``create_issue`` / ``dispatch`` / ``claim`` / ``submit_delivery`` / ``accept`` /
``complete`` / ``archive``。另加契约要求、但不是第 8/9 条业务命令的入口：

- ``release_claim`` —— ``DELETE /v1/claims/{claimId}``（释放 / 撤回）
- ``revoke_claims`` —— 撤权配套（账号停用后在途领取一律标 ``revoked``）
- ``reassign`` —— ``POST /v1/tasks/{taskId}/reassign``（改派 + 交出继承基点；
  ``to_uid=""`` = 撤回成无主）
- ``decline`` —— ``POST /v1/tasks/{taskId}/decline``（被派人拒绝，任务回到无主）
- ``start_run`` —— ``POST /v1/claims/{claimId}/runs``（登记一次执行；只写 ``runs``）

## 三条不可让步的纪律

1. **每条命令一个 ``BEGIN IMMEDIATE`` 事务**，判定读与写入在同一事务内。
   ``deferred`` 不可用：升级写锁时才拿锁，判定上下文已经过期（设计 §6.2）。
2. **唯一性落在索引上**，不靠应用层自觉：同一任务同时只能一条 ``active`` 领取
   （``idx_tc_active``）；并发输家由 ``IntegrityError`` 兜底成 ``already_claimed``。
3. **每条成功命令写一条 ``domain_events``**（只增账本，``events.append`` 不 commit）。

## 幂等

写操作接受 ``idempotency_key``：作用域 ``(subject_uid, method, path, key)``，
``method="COMMAND"`` / ``path="flow.commands.<name>"``。冲突返回**可区分**的结果：
``idempotency_mismatch`` / ``idempotency_in_progress``；命中已完成的同一请求直接回放
上次响应（``replayed=True``），**不再产生副作用**。

## 冲突码（客户端按 code 分支，不按 message）

``already_claimed`` / ``stale_fence`` / ``version_conflict`` / ``dependency_unmet``
（设计 §6.2 四类，互不替代）+ ``no_active_claim`` / ``lease_expired`` /
``acceptance_closed`` / ``delivery_superseded`` / ``gate_blocked`` /
``self_acceptance_denied`` / ``owner_unknown``。

## 边界

- 不推送、不启门禁（``gate_policy`` 保持空表；``complete`` 只**问**一次，关闭态直接放行）
- 不建表、不改 schema：缺迁移（023/024）时**显式失败**（``internal_error`` + 原因），
  绝不静默降级成「看起来成功了」
- 时间一律服务端 ``now_ms``；客户端时间不参与任何判定（设计 §7.1）
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from typing import Any, Callable, Iterator

from shepherd import identity_ownership as ownership
from shepherd.flow import _sqlite_guard as guard
from shepherd.flow import agent_branch_env, agent_branch_lifecycle, agent_branch_workspace
from shepherd.flow import agent_branch_intervention
from shepherd.flow import agent_branch_acceptance
from shepherd.flow import agent_branch_merge
from shepherd.flow import agent_branch_discard
from shepherd.flow import agent_run_context, agent_run_handoff, agent_run_lifecycle, agent_run_messages, agent_run_routes
from shepherd.flow import agent_wake_inbox
from shepherd.flow import authz, events, gate, gate_results, idempotency, subjects
from shepherd.flow import automation_config
from shepherd.flow import automation_errors
from shepherd.flow import automation_principal
from shepherd.flow import automation_refs
from shepherd.flow import automation_rules as automation_rule_model
from shepherd.flow import business_line as business_line_store
from shepherd.flow import claim_identity as claim_identity_store
from shepherd.flow import claim_lease_expiry as claim_lease_store
from shepherd.flow import grant_policy
from shepherd.flow import issue_gates
from shepherd.flow import completion as flow_completion
from shepherd.flow import custom_fields as custom_fields_core
from shepherd.flow import db as flow_db
from shepherd.flow import field_selection
from shepherd.flow import field_values
from shepherd.flow import identity_attributes as identity_attrs
from shepherd.flow import issues as issue_store
from shepherd.flow import lifecycle_policy
from shepherd.flow import lifecycle_actions as flow_lifecycle
from shepherd.flow import lifecycle_vocabulary as lifecycle_vocab
from shepherd.flow import phase_graph
from shepherd.flow import projects as project_store
from shepherd.flow import role_selection
from shepherd.flow import sprints as sprint_store
from shepherd.flow import status_policy
from shepherd.flow import story_switch
from shepherd.flow import subscriptions as subscription_policy
from shepherd.flow import task_keys as task_key_store
from shepherd.flow import task_lifecycle as task_lifecycle_store
from shepherd.flow import task_roles
from shepherd.flow import versions as version_store
from shepherd.flow import workflow_config

# ── 稳定错误码（批 1 的 authz/subjects 已有的码直接复用，不另起名字）──

CODE_INVALID_ARGUMENT = "invalid_argument"
CODE_STORY_NOT_FOUND = "story_not_found"
CODE_TASK_NOT_FOUND = "task_not_found"
#: Phase 不存在（0.5.3 · #401，PATCH /v1/phases/{phaseId}）。
#: 码的真源在 ``flow/phase_graph.py``（`flow_phase_not_found`），这里复用同一个串，
#: 不给同一件事起第二个名字。
CODE_PHASE_NOT_FOUND = phase_graph.CODE_PHASE_NOT_FOUND

#: 全局配置写动作（最低 maintainer；``authz.ACTION_MIN_ROLE`` 有登记）。
WORKFLOW_ACTION_MANAGE = "workflow:manage"

#: 稳定错误码（真源在 ``flow.workflow_config``；命令层原样透传）。
CODE_INVALID_WORKFLOW_CONFIG = workflow_config.CODE_INVALID_WORKFLOW_CONFIG
CODE_WORKFLOW_NOT_FOUND = workflow_config.CODE_WORKFLOW_NOT_FOUND
#: 0.6.0 · #419 · 项目角色选择：移除的角色在项目内仍有未删除 Issue 引用 ⇒ 409。
CODE_ROLE_IN_USE = role_selection.CODE_ROLE_IN_USE
#: 0.6.0 · #419 · 分配 / 应用了未选中（或业务线不适用）的角色 ⇒ 409。
CODE_ROLE_NOT_SELECTED_IN_PROJECT = role_selection.CODE_ROLE_NOT_SELECTED_IN_PROJECT
#: 0.7.0 · #432 M1 · 事件自动化规则配置（码的真源在 ``flow/automation_errors.py``）
CODE_AUTOMATION_RULE_INVALID = automation_errors.CODE_AUTOMATION_RULE_INVALID
CODE_AUTOMATION_RULE_NOT_FOUND = automation_errors.CODE_AUTOMATION_RULE_NOT_FOUND
#: 0.7.0 · #432 M3 · 删自定义状态 / 角色命中自动化规则引用（409，冲突族；真源同上游）
CODE_AUTOMATION_REFERENCE_CONFLICT = automation_errors.CODE_AUTOMATION_REFERENCE_CONFLICT
#: 0.7.1 · #260 M2 · 自定义字段（码的真源在 ``flow/custom_fields.py`` / ``flow/field_selection.py``）
CODE_INVALID_CUSTOM_FIELD_CONFIG = custom_fields_core.INVALID_CUSTOM_FIELD_CONFIG
CODE_INVALID_FIELD_DEFINITION = custom_fields_core.INVALID_FIELD_DEFINITION
CODE_FIELD_LABEL_CONFLICT = custom_fields_core.FIELD_LABEL_CONFLICT
CODE_FIELD_OPTION_IN_USE = custom_fields_core.FIELD_OPTION_IN_USE
CODE_FIELD_VALUE_IN_USE = custom_fields_core.FIELD_VALUE_IN_USE
CODE_ALL_PROJECTS_IMPACT_REQUIRES_ACK = custom_fields_core.ALL_PROJECTS_IMPACT_REQUIRES_ACK
CODE_FIELD_KEY_IMMUTABLE = custom_fields_core.FIELD_KEY_IMMUTABLE
CODE_FIELD_TYPE_LOCKED = custom_fields_core.FIELD_TYPE_LOCKED
CODE_FIELD_ENTITIES_IN_USE = custom_fields_core.FIELD_ENTITIES_IN_USE
CODE_FIELD_IN_USE = custom_fields_core.FIELD_IN_USE
CODE_FIELD_NOT_PROJECT_SELECTABLE = custom_fields_core.FIELD_NOT_PROJECT_SELECTABLE
CODE_UNKNOWN_FIELD = custom_fields_core.UNKNOWN_FIELD
#: 0.7.1 · #260 M3 · 自定义字段**值**面（码真源同在 ``flow/custom_fields.py``）
CODE_FIELD_NOT_SELECTED_IN_PROJECT = custom_fields_core.FIELD_NOT_SELECTED_IN_PROJECT
CODE_FIELD_REQUIRED = custom_fields_core.FIELD_REQUIRED
CODE_FIELD_READONLY = custom_fields_core.FIELD_READONLY
CODE_FIELD_TYPE_MISMATCH = custom_fields_core.FIELD_TYPE_MISMATCH
CODE_FIELD_VALUE_NOT_ALLOWED = custom_fields_core.FIELD_VALUE_NOT_ALLOWED
#: 0.7.1 · #442 · identity 全局属性（M6）：码真源同 ``flow/custom_fields.py`` /
#: ``flow/identity_attributes.py`` / ``flow/owner_claim.py``。
CODE_ATTRIBUTE_SOURCE_CONFLICT = custom_fields_core.ATTRIBUTE_SOURCE_CONFLICT
CODE_IDENTITY_NOT_FOUND = "identity_not_found"
CODE_PLATFORM_ADMIN_REQUIRED = "platform_admin_required"
CODE_OPERATOR_IDENTITY_UNRESOLVED = "operator_identity_unresolved"
CODE_REASON_REQUIRED = "reason_required"
#: ``identity.attribute_changed``（**不进** 0.7.1 automation trigger 目录，§9.6）。
ACTION_IDENTITY_ATTRIBUTE_CHANGED = "identity.attribute_changed"
#: ``identity.app_scope_changed``（同上；§9.3.3）。
ACTION_IDENTITY_APP_SCOPE_CHANGED = "identity.app_scope_changed"
#: ``identity.link_created`` / ``identity.link_revoked``（0.8.0 · #405 · M3；审批人规范
#: 身份设计 §4.6）。**不进** automation trigger 目录（不是可订阅业务事件）。
ACTION_IDENTITY_LINK_CREATED = "identity.link_created"
ACTION_IDENTITY_LINK_REVOKED = "identity.link_revoked"
IDENTITY_LINK_AUDIT_ACTIONS: tuple[str, ...] = (
    ACTION_IDENTITY_LINK_CREATED,
    ACTION_IDENTITY_LINK_REVOKED,
)
#: ``PUT /v1/identities/{uid}/attributes`` 的 body 闭集（§9.5.2）。
IDENTITY_ATTRIBUTE_BODY_FIELDS: tuple[str, ...] = (
    "attributes",
    "expected_revisions",
    "override",
    "reason",
)
IDENTITY_ATTRIBUTE_REASON_MAX = 500
#: 0.7.1 · #260 M4 · 自定义字段值变更领域事件（与 ``automation_events.EVENT_TYPES`` 目录
#: 逐字一致：值事件可触发规则；这里用字面量常量，避免 f-string 拼名让目录/源码对不上）
ACTION_ISSUE_CUSTOM_FIELD_CHANGED = "issue.custom_field_changed"
ACTION_TASK_CUSTOM_FIELD_CHANGED = "task.custom_field_changed"
#: ``entity_type``（写入点只会是 issue / task）⇒ 值变更事件的 action 名。
_FIELD_VALUE_EVENT_ACTIONS: dict[str, str] = {
    "issue": ACTION_ISSUE_CUSTOM_FIELD_CHANGED,
    "task": ACTION_TASK_CUSTOM_FIELD_CHANGED,
}
#: 0.7.1 · #260 M2 · 全局活跃字段定义上限 / 单次 selection 的 field_keys 上限（§6.5）
CUSTOM_FIELD_LIMIT = 200
SELECTION_FIELD_KEYS_LIMIT = 200
CODE_DELIVERY_NOT_FOUND = "delivery_not_found"
CODE_ACCEPTANCE_NOT_FOUND = "acceptance_not_found"
CODE_PROJECT_NOT_FOUND = "project_not_found"
CODE_VERSION_NOT_FOUND = "version_not_found"
CODE_VERSION_ARCHIVED = "version_archived"
CODE_VERSION_STATE_CONFLICT = "version_state_conflict"
CODE_VERSION_HAS_OPEN_ISSUES = "version_has_open_issues"
#: 064 · 版本发布被守卫拦下：目标 Issue 未全部 done，或完成门禁未解决（响应带阻塞详情）。
CODE_VERSION_RELEASE_BLOCKED = "version_release_blocked"
#: 0.7.2 · 迁移 070 · Sprint（§8.5 错误码）：与 Version 同一档，码名换成 sprint_*。
CODE_SPRINT_NOT_FOUND = "sprint_not_found"
#: 项目未启用 Sprint（``projects.sprint_mode='off'``）的写命令 ⇒ 403（读面不分叉）。
CODE_SPRINT_DISABLED = "sprint_disabled"
#: ``closed`` Sprint 只读（update / start / PUT 指向它）。
CODE_SPRINT_CLOSED = "sprint_closed"
#: start 时项目已有 active Sprint（details.current_sprint_id）/ 并发撞唯一索引。
CODE_SPRINT_STATE_CONFLICT = "sprint_state_conflict"
#: 关闭守卫：有效成员里还有未完成 Issue（details.open_issue_count）；强关需 force+reason。
CODE_SPRINT_HAS_OPEN_ISSUES = "sprint_has_open_issues"
#: ``If-Match`` / ``revision`` 不符（details.current_revision）。
CODE_SPRINT_CONFLICT = "sprint_conflict"
#: 批量删除 Issue（项目清理的前置步骤）：显式 ID 集合与 `all=true` 的快照计数不一致。
CODE_ISSUE_BATCH_COUNT_MISMATCH = "issue_batch_count_mismatch"
#: 物理删除会被拒绝：该 Issue 已有未被顶替的交付证据（只能归档/软删）。
CODE_TASK_HAS_DELIVERY = "task_has_delivery"
#: 删项目前置条件：项目内仍有未删除 Issue（先批量删 Issue）。
CODE_PROJECT_NOT_EMPTY = "project_not_empty"
CODE_ALREADY_CLAIMED = "already_claimed"
CODE_NO_ACTIVE_CLAIM = "no_active_claim"
CODE_STALE_FENCE = "stale_fence"
CODE_LEASE_EXPIRED = "lease_expired"
CODE_DEPENDENCY_UNMET = "dependency_unmet"
CODE_VERSION_CONFLICT = "version_conflict"
CODE_SELF_ACCEPTANCE_DENIED = "self_acceptance_denied"
CODE_OWNER_UNKNOWN = "owner_unknown"
CODE_GATE_BLOCKED = "gate_blocked"
#: 036 上线前补口 · 完成收口：已归档的 Issue 不能直接完成（先 reopen）
CODE_ISSUE_ARCHIVED = "issue_archived"
#: 0.4.0 · #284 · Task 生命周期：终态 Task（``cancelled`` / ``refused``）不可再 claim、
#: 不可被交付验收改回 ``resolved``；对终态做状态推进同样是这一个码（409）。
CODE_TASK_TERMINAL = "task_terminal"
#: 0.6.0 · #411 · 跨 Issue 移动 Task：跨项目不在 v1 支持范围（task_key 按项目发号）。
CODE_CROSS_PROJECT_MOVE_UNSUPPORTED = "cross_project_move_unsupported"
#: 0.6.0 · #411 · 有活跃 claim 的 Task 不能移动（先显式 release / 转派）。
CODE_TASK_HAS_ACTIVE_CLAIM = "task_has_active_claim"
#: 0.6.0 · #411 · 移动会产生跨 Issue 依赖（除非显式 drop_dependencies）。
CODE_TASK_HAS_DEPENDENCIES = "task_has_dependencies"
CODE_TASK_KEY_INVALID = "task_key_invalid"
#: 0.6.0 · #326 · 受审计改号：新 task_key 已被别的 Task 占用（项目内或遗留命名空间）⇒ 409。
CODE_TASK_KEY_CONFLICT = "task_key_conflict"
#: 0.4.0 · #284 · 终态 Issue（``done`` / ``closed`` / ``archived``）不能追加 Task
#: （提示新建 Issue 并引用原 Issue）。
CODE_ISSUE_TERMINAL = "issue_terminal"
CODE_ACCEPTANCE_CLOSED = "acceptance_closed"
#: 被顶替交付（设计 §8「不可变交付 / 结论不可覆盖」）：这张交付已被同一任务的
#: **新版本交付**取代。与 ``acceptance_closed`` 同一 409 但**不是**同一件事 ——
#: ``acceptance_closed`` 说的是「这张验收已有结论 / 已被同交付的新验收取代」（动作：
#: 别再判了）；这里说的是「验收还没结论，但它挂着的交付已经作废」（动作：对**最新
#: 交付**新建验收）。客户端按 code 分支，合并会让第一种情形被误导成第二种。
CODE_DELIVERY_SUPERSEDED = "delivery_superseded"
#: 交付已进入待验收：写权冻结，同一租约不能再替换（必须先退回整改）
CODE_DELIVERY_FROZEN = "delivery_frozen"
#: 上一次同内容交付已被判退回：内容没变不许再送审（否则等于反复冲验收）
CODE_NO_CHANGE_SINCE_REJECTION = "no_change_since_rejection"
CODE_IDEMPOTENCY_MISMATCH = "idempotency_mismatch"
CODE_IDEMPOTENCY_IN_PROGRESS = "idempotency_in_progress"
#: 接管前置检查（设计 ``docs/design/takeover.md``）：租约过期 ≠ 旧进程停了。
#: 旧 run 的心跳还在静默窗口内时，服务端**没有证据**说它已停 ⇒ 拒绝改派，
#: 逼调用方先 ``stop-confirm`` 或等窗口过去。不是「任务仍被领取」的那一档
#: （``already_claimed`` 只判未过期的 active 租约），所以单独立码。
CODE_TAKEOVER_UNCONFIRMED = "takeover_unconfirmed"
#: 036 阶段 4 · 联调 Gate（码取自 ``flow.gate_results``，命令层不另起名字）
CODE_NOT_INTEGRATOR = "not_integrator"
CODE_REWORK_TARGET_REQUIRED = "rework_target_required"
CODE_INTEGRATION_GATE_REQUIRED = "integration_gate_required"
CODE_INTEGRATION_GATE_FAILED = "integration_gate_failed"
#: 绑定时的 Gate 声明反查不出来（模板缺失 / 解析失败 / 版本不可反查）⇒ 判不了，不放行
CODE_GATE_UNRESOLVED = "flow_binding_unresolved"
CODE_FLOW_GATE_INVALID = "flow_gate_invalid"
CODE_FLOW_BINDING_NOT_FOUND = "flow_binding_not_found"
#: 要绑定的 Flow 没有模板可固定（模板缺失 / 读不出来）⇒ 404，不落一条无版本的绑定。
CODE_FLOW_TEMPLATE_NOT_FOUND = "flow_template_not_found"
#: 调用方指定要固定的版本与当前模板不一致（版本已过期）⇒ 409，不偷偷换版本。
CODE_FLOW_VERSION_MISMATCH = "flow_version_mismatch"
CODE_INTERNAL_ERROR = "internal_error"

# 0.3.0 · S2f · Story 解绑 / 归档切换守卫（码取自 ``flow.story_switch``）
CODE_STORY_BINDING_OWNED_BY_SESSION = story_switch.CODE_STORY_BINDING_OWNED_BY_SESSION
CODE_STORY_NOT_RESOLVED = story_switch.CODE_STORY_NOT_RESOLVED
CODE_STORY_BINDING_NOT_FOUND = story_switch.CODE_STORY_BINDING_NOT_FOUND
CODE_CONFIRM_ARCHIVE_REQUIRED = story_switch.CODE_CONFIRM_ARCHIVE_REQUIRED
# #128 · 项目成员管理（角色变更 / 撤销 / 查询）
CODE_MEMBER_NOT_FOUND = "member_not_found"
CODE_INVALID_ROLE = authz.CODE_INVALID_ROLE
CODE_LAST_OWNER = authz.CODE_LAST_OWNER
CODE_SELF_ESCALATION = authz.CODE_SELF_ESCALATION
CODE_GRANT_TO_SUB_AGENT = authz.CODE_GRANT_TO_SUB_AGENT
CODE_PENDING_HUMAN_APPROVAL = authz.CODE_PENDING_HUMAN_APPROVAL
CODE_SELF_APPROVAL = "self_approval"
#: #354 · 项目角色天花板：给 agent subject 请求的项目角色高于其人类 owner 在本项目的角色
CODE_ROLE_EXCEEDS_OWNER = authz.CODE_ROLE_EXCEEDS_OWNER
#: 0.5.0 · #317 4B · 内核事件订阅（值域由 flow/subscriptions.py 定义，不另起名字）
CODE_SUBSCRIPTION_NOT_FOUND = subscription_policy.CODE_SUBSCRIPTION_NOT_FOUND
CODE_SUBSCRIPTION_MODE_IMMUTABLE = subscription_policy.CODE_SUBSCRIPTION_MODE_IMMUTABLE
CODE_SUBSCRIPTION_ACCESS_DENIED = subscription_policy.CODE_SUBSCRIPTION_ACCESS_DENIED
CODE_WAKE_OWNER_REQUIRED = subscription_policy.CODE_WAKE_OWNER_REQUIRED
CODE_WAKE_REQUIRES_AGENT = subscription_policy.CODE_WAKE_REQUIRES_AGENT
CODE_INVALID_EVENT_TYPES = subscription_policy.CODE_INVALID_EVENT_TYPES
CODE_INVALID_FILTERS = subscription_policy.CODE_INVALID_FILTERS

#: 命令名 → 幂等作用域的 path（改名字等于换作用域，老键自然失效）
_IDEM_PATH = {
    "create_issue": "flow.commands.create_issue",
    # 0.6.0 · #407 M1c · 全局工作流配置（状态 / 角色 / 策略 / 预设 / 项目绑定）
    "create_workflow_status": "flow.commands.create_workflow_status",
    "update_workflow_status": "flow.commands.update_workflow_status",
    "delete_workflow_status": "flow.commands.delete_workflow_status",
    "create_workflow_role": "flow.commands.create_workflow_role",
    "update_workflow_role": "flow.commands.update_workflow_role",
    "delete_workflow_role": "flow.commands.delete_workflow_role",
    "create_workflow_policy": "flow.commands.create_workflow_policy",
    "clone_workflow_policy": "flow.commands.clone_workflow_policy",
    "update_workflow_policy": "flow.commands.update_workflow_policy",
    "set_workflow_role_preset": "flow.commands.set_workflow_role_preset",
    "set_project_workflow_binding": "flow.commands.set_project_workflow_binding",
    # 0.6.0 · #419 · 项目自定义角色启用选择
    "set_project_role_selection": "flow.commands.set_project_role_selection",
    # 0.7.1 · #260 M2 · 自定义字段（全局定义 CRUD / 归档 / 项目字段选择）
    "create_custom_field": "flow.commands.create_custom_field",
    "update_custom_field": "flow.commands.update_custom_field",
    "archive_custom_field": "flow.commands.archive_custom_field",
    "set_project_field_selection": "flow.commands.set_project_field_selection",
    # 0.7.1 · #260 M3 · 自定义字段值（Issue / Task 值写面）
    "set_custom_field_values": "flow.commands.set_custom_field_values",
    "clear_custom_field_value": "flow.commands.clear_custom_field_value",
    # 0.7.1 · #442 · identity 全局属性（M6）
    "set_identity_attributes": "flow.commands.set_identity_attributes",
    # 0.7.1 · #260 M4b · 自动化主体写自定义字段值（按落点实体二选一）
    "set_issue_custom_field": "flow.commands.set_issue_custom_field",
    "set_task_custom_field": "flow.commands.set_task_custom_field",
    # 0.7.0 · #432 M1 · 事件自动化规则配置（创建 / 修改 / 软删）
    "create_automation_rule": "flow.commands.create_automation_rule",
    "update_automation_rule": "flow.commands.update_automation_rule",
    "delete_automation_rule": "flow.commands.delete_automation_rule",
    "normal_transition": "flow.commands.normal_transition",
    # 0.7.0 · #434 M5 · 管理员状态纠错（maintainer+；任意来源 → 有效目录内任意状态）
    "correct_issue_status": "flow.commands.correct_issue_status",
    # Issue 内容 / 类型编辑（#43 + #47）：改 title / content / type
    "update_issue": "flow.commands.update_issue",
    "update_project": "flow.commands.update_project",
    # 052（0.4.0 · #246/#283）：项目级 Task 编号设置（task_key_mode / task_required / ...）
    "update_task_settings": "flow.commands.update_task_settings",
    # 042：项目显示名（改的是 display_name，不是稳定键 name）
    "set_project_display_name": "flow.commands.set_project_display_name",
    "create_version": "flow.commands.create_version",
    "update_version": "flow.commands.update_version",
    "start_version": "flow.commands.start_version",
    "archive_version": "flow.commands.archive_version",
    "set_target_version": "flow.commands.set_target_version",
    "clear_target_version": "flow.commands.clear_target_version",
    # 0.7.2 · 迁移 070 · 项目 Sprint（建 / 改 / 启动 / 关闭 + Issue 归属）
    "create_sprint": "flow.commands.create_sprint",
    "update_sprint": "flow.commands.update_sprint",
    "start_sprint": "flow.commands.start_sprint",
    "close_sprint": "flow.commands.close_sprint",
    "set_issue_sprint": "flow.commands.set_issue_sprint",
    "clear_issue_sprint": "flow.commands.clear_issue_sprint",
    "batch_delete_issues": "flow.commands.batch_delete_issues",
    "delete_project": "flow.commands.delete_project",
    # 0.5.0 · #317 4B · 内核事件订阅（创建 / 更新 / 暂停 / 恢复 / 重置游标 / 删除）
    "create_subscription": "flow.commands.create_subscription",
    "update_subscription": "flow.commands.update_subscription",
    "pause_subscription": "flow.commands.pause_subscription",
    "resume_subscription": "flow.commands.resume_subscription",
    "reset_subscription_cursor": "flow.commands.reset_subscription_cursor",
    "delete_subscription": "flow.commands.delete_subscription",
    # #128：项目成员（PUT 添加/改角色、DELETE 撤销）
    "put_project_member": "flow.commands.put_project_member",
    "delete_project_member": "flow.commands.delete_project_member",
    "dispatch": "flow.commands.dispatch",
    "assign_issue": "flow.commands.assign_issue",
    "reassign": "flow.commands.reassign",
    "decline": "flow.commands.decline",
    "claim": "flow.commands.claim",
    # 0.4.0 · #284 · Task 生命周期（追加 / 取消 / 拒绝）
    "append_task": "flow.commands.append_task",
    "cancel_task": "flow.commands.cancel_task",
    "refuse_task": "flow.commands.refuse_task",
    # 0.5.3 · #401 · Task / Phase 标题编辑
    "update_task_title": "flow.commands.update_task_title",
    "update_phase_title": "flow.commands.update_phase_title",
    # 0.6.0 · #411 · Task 同项目跨 Issue 移动
    "move_task": "flow.commands.move_task",
    "rekey_task": "flow.commands.rekey_task",
    # 0.4.5 · #362 · assignee 自完成（HTTP / MCP 入口）
    "complete_task": "flow.commands.complete_task",
    "submit_delivery": "flow.commands.submit_delivery",
    "create_acceptance": "flow.commands.create_acceptance",
    "record_verdict": "flow.commands.record_verdict",
    "record_gate_decision": "flow.commands.record_gate_decision",
    "bind_flow": "flow.commands.bind_flow",
    "supersede_binding": "flow.commands.supersede_binding",
    "accept": "flow.commands.accept",
    "complete": "flow.commands.complete",
    "verify": "flow.commands.verify",
    "archive": "flow.commands.archive",
    "release_claim": "flow.commands.release_claim",
    "start_run": "flow.commands.start_run",
    "heartbeat": "flow.commands.heartbeat",
    "block_run": "flow.commands.block_run",
    "request_stop": "flow.commands.request_stop",
    "confirm_stop": "flow.commands.confirm_stop",
    # 0.3.0 · S1a · agent run 生命周期
    "create_agent_run": "flow.commands.create_agent_run",
    "claim_agent_run": "flow.commands.claim_agent_run",
    "heartbeat_agent_run": "flow.commands.heartbeat_agent_run",
    "finish_agent_run": "flow.commands.finish_agent_run",
    "cancel_agent_run": "flow.commands.cancel_agent_run",
    # 0.3.0 · S1b · checkpoint / effect / reconcile / pause / resume
    "create_agent_checkpoint": "flow.commands.create_agent_checkpoint",
    "verify_agent_checkpoint": "flow.commands.verify_agent_checkpoint",
    "invalidate_agent_checkpoint": "flow.commands.invalidate_agent_checkpoint",
    "record_agent_effect": "flow.commands.record_agent_effect",
    "resolve_agent_effect": "flow.commands.resolve_agent_effect",
    "reconcile_agent_effect": "flow.commands.reconcile_agent_effect",
    "pause_agent_run": "flow.commands.pause_agent_run",
    "resume_agent_run": "flow.commands.resume_agent_run",
    # 0.3.0 · S2b1 · context manifest（write-once attach）
    "attach_agent_run_context": "flow.commands.attach_agent_run_context",
    # 0.3.0 · S2b2 · branch + worktree + file_scope
    "create_agent_branch": "flow.commands.create_agent_branch",
    # 0.3.0 · S2b3 · env recipe verify / cleanup
    "verify_agent_branch_env": "flow.commands.verify_agent_branch_env",
    "cleanup_agent_branch_env": "flow.commands.cleanup_agent_branch_env",
    # 0.3.0 · F1 · env re-baseline（推进冻结指纹到当前 worktree head）
    "rebaseline_agent_branch_env": "flow.commands.rebaseline_agent_branch_env",
    # 0.3.0 · S2c2 · run 指令消息 + 分支干预
    "create_agent_message": "flow.commands.create_agent_message",
    "ack_agent_messages": "flow.commands.ack_agent_messages",
    "send_agent_branch_message": "flow.commands.send_agent_branch_message",
    "pause_agent_branch": "flow.commands.pause_agent_branch",
    "resume_agent_branch": "flow.commands.resume_agent_branch",
    "cancel_agent_branch": "flow.commands.cancel_agent_branch",
    # 0.3.0 · S2d1 · 结构化 handoff manifest 提交
    "submit_agent_handoff": "flow.commands.submit_agent_handoff",
    # 0.3.0 · S2d2 · 验收任务 / 复核结论 / 返工
    "create_agent_branch_acceptance": "flow.commands.create_agent_branch_acceptance",
    "review_agent_branch": "flow.commands.review_agent_branch",
    "rework_agent_branch": "flow.commands.rework_agent_branch",
    # 0.3.0 · S2e1 · rebase 合回
    "merge_agent_branch": "flow.commands.merge_agent_branch",
    # 0.3.0 · S2e2 · 分支放弃 + worktree / integration 清理
    "discard_agent_branch": "flow.commands.discard_agent_branch",
    # 0.3.0 · S2f · Story 解绑 / 归档切换守卫
    "request_story_switch": "flow.commands.request_story_switch",
    "decide_story_switch": "flow.commands.decide_story_switch",
}

#: 每条命令**至少**需要哪些表（缺 = 迁移没装，显式失败，不静默绕过）
_REQUIRED_TABLES = {
    "create_issue": ("project_members", "domain_events"),
    # 0.6.0 · #407 M1c · 全局工作流配置（表由 062 建）
    "create_workflow_status": ("workflow_statuses", "domain_events"),
    "update_workflow_status": ("workflow_statuses", "domain_events"),
    "delete_workflow_status": (
        "workflow_statuses",
        "workflow_policies",
        "workflow_transitions",
        "workflow_transition_roles",
        "issues",
        "domain_events",
    ),
    "create_workflow_role": ("workflow_roles", "domain_events"),
    "update_workflow_role": ("workflow_roles", "domain_events"),
    "delete_workflow_role": (
        "workflow_roles",
        "workflow_transitions",
        "workflow_transition_roles",
        "workflow_role_presets",
        "issue_roles",
        "domain_events",
    ),
    "create_workflow_policy": (
        "workflow_policies",
        "workflow_statuses",
        "workflow_roles",
        "workflow_transitions",
        "workflow_transition_roles",
        "domain_events",
    ),
    "clone_workflow_policy": (
        "workflow_policies",
        "workflow_statuses",
        "workflow_roles",
        "workflow_transitions",
        "workflow_transition_roles",
        "domain_events",
    ),
    "update_workflow_policy": (
        "workflow_policies",
        "workflow_statuses",
        "workflow_roles",
        "workflow_transitions",
        "workflow_transition_roles",
        "domain_events",
    ),
    "set_workflow_role_preset": (
        "workflow_role_presets",
        "workflow_roles",
        "project_members",
        "domain_events",
    ),
    "set_project_workflow_binding": (
        "project_workflow_bindings",
        "workflow_policies",
        "projects",
        "project_members",
        "domain_events",
    ),
    "normal_transition": (
        "issues",
        "workflow_policies",
        "workflow_transitions",
        "workflow_statuses",
        "project_members",
        "domain_events",
    ),
    # 0.7.0 · #434 M5 · Issue 状态纠错：不改表 / 不新增迁移；状态目录表可缺（回落内置 7 个）
    "correct_issue_status": ("issues", "project_members", "domain_events"),
    # 0.4.0（054）· Issue 级 Review / QA 门禁判定：结论表必须已迁出
    "gate_decision": ("issues", "project_members", "issue_gate_results"),
    # Issue 编辑：读 / 写 ``issues`` 本体 + 项目角色判定 + 审计流水
    "update_issue": ("issues", "project_members", "domain_events"),
    "update_project": ("projects", "project_members"),
    "update_task_settings": ("projects", "project_members", "domain_events"),
    "create_version": ("projects", "project_members", "project_versions", "domain_events"),
    "update_version": ("projects", "project_members", "project_versions", "domain_events"),
    "start_version": ("projects", "project_members", "project_versions", "domain_events"),
    "archive_version": ("projects", "project_members", "project_versions", "domain_events"),
    "set_target_version": (
        "projects",
        "project_members",
        "project_versions",
        "issue_versions",
        "domain_events",
    ),
    "clear_target_version": (
        "projects",
        "project_members",
        "project_versions",
        "issue_versions",
        "domain_events",
    ),
    # 0.7.2 · 迁移 070 · 项目 Sprint（时间承诺轴；表由 070 建）
    "create_sprint": ("projects", "project_members", "project_sprints", "domain_events"),
    "update_sprint": ("projects", "project_members", "project_sprints", "domain_events"),
    "start_sprint": ("projects", "project_members", "project_sprints", "domain_events"),
    "close_sprint": ("projects", "project_members", "project_sprints", "domain_events"),
    "set_issue_sprint": (
        "projects",
        "project_members",
        "project_sprints",
        "issue_sprints",
        "domain_events",
    ),
    "clear_issue_sprint": (
        "projects",
        "project_members",
        "project_sprints",
        "issue_sprints",
        "domain_events",
    ),
    "batch_delete_issues": ("projects", "project_members", "issues", "domain_events"),
    "delete_project": ("projects", "project_members", "issues", "domain_events"),
    # 0.5.0 · #317 4B · 内核事件订阅定义（表由 059 建；只存策略，不存投递游标）
    "create_subscription": ("project_members", "domain_events", "event_subscriptions"),
    # 0.7.1 · #260 M2 · 自定义字段（表由 068 建）
    "create_custom_field": ("field_defs", "field_events", "domain_events"),
    "update_custom_field": ("field_defs", "field_events", "domain_events"),
    "archive_custom_field": (
        "field_defs",
        "field_events",
        "project_field_selections",
        "project_field_selection_items",
        "domain_events",
    ),
    "set_project_field_selection": (
        "field_defs",
        "project_field_selections",
        "project_field_selection_items",
        "project_members",
        "domain_events",
    ),
    # 0.7.1 · #260 M3 · 自定义字段值（表由 068 建）
    "set_custom_field_values": (
        "field_defs",
        "field_values",
        "field_events",
        "project_field_selections",
        "project_members",
        "domain_events",
    ),
    "clear_custom_field_value": (
        "field_defs",
        "field_values",
        "field_events",
        "project_field_selections",
        "project_members",
        "domain_events",
    ),
    # 0.7.1 · #442 · identity 全局属性（表由 068 建；不参与项目选择 ⇒ 不要求 selection 表）
    "set_identity_attributes": (
        "field_defs",
        "field_values",
        "field_events",
        "domain_events",
    ),
    # 0.7.1 · #260 M4b · 自动化主体写值（规则是它的授权来源 ⇒ automation_rules 必在；
    # 自动化不继承项目角色 ⇒ 不要求 project_members）
    "set_issue_custom_field": (
        "field_defs",
        "field_values",
        "field_events",
        "project_field_selections",
        "domain_events",
        "automation_rules",
    ),
    "set_task_custom_field": (
        "field_defs",
        "field_values",
        "field_events",
        "project_field_selections",
        "domain_events",
        "automation_rules",
    ),
    # 0.7.0 · #432 M1 · 事件自动化规则配置（表由 067 建）
    "create_automation_rule": ("automation_rules", "domain_events"),
    "update_automation_rule": ("automation_rules", "domain_events"),
    "delete_automation_rule": ("automation_rules", "domain_events"),
    "update_subscription": ("project_members", "domain_events", "event_subscriptions"),
    "pause_subscription": ("project_members", "domain_events", "event_subscriptions"),
    "resume_subscription": ("project_members", "domain_events", "event_subscriptions"),
    "reset_subscription_cursor": ("project_members", "domain_events", "event_subscriptions"),
    "delete_subscription": ("project_members", "domain_events", "event_subscriptions"),
    "put_project_member": (
        "projects",
        "project_members",
        "pending_grants",
        "domain_events",
    ),
    "delete_project_member": ("projects", "project_members", "domain_events"),
    "dispatch": ("project_members", "domain_events"),
    "assign_issue": ("issues", "project_members", "domain_events"),
    "reassign": ("project_members", "task_claims", "domain_events"),
    "decline": ("project_members", "task_claims", "domain_events"),
    "claim": ("project_members", "task_claims", "domain_events"),
    # 0.4.0 · #284 · Task 生命周期（追加 / 取消 / 拒绝）
    "append_task": ("project_members", "issues", "flow_phases", "domain_events"),
    "cancel_task": ("project_members", "task_claims", "domain_events"),
    "refuse_task": ("project_members", "task_claims", "domain_events"),
    # 0.5.3 · #401 · 标题编辑：Task 写 flow_tasks（+ 审计）；Phase 读 issues 判权 + 写 flow_phases
    "update_task_title": ("project_members", "flow_tasks", "domain_events"),
    "update_phase_title": ("project_members", "issues", "flow_phases", "domain_events"),
    # 0.6.0 · #411 · 跨 Issue 移动 Task：改归属 + 目标 Issue 可能重开（issues）+ 事件
    "move_task": (
        "project_members",
        "issues",
        "flow_tasks",
        "flow_phases",
        "domain_events",
    ),
    # 0.6.0 · #326 · 受审计改号：写守卫行（task_key_rekey_guard）+ flow_tasks + 事件
    "rekey_task": (
        "project_members",
        "flow_tasks",
        "task_key_rekey_guard",
        "domain_events",
    ),
    # 0.4.5 · #362 · assignee 自完成（HTTP / MCP 入口）：写 flow_tasks + 事件；
    # `record_task_resolved` 会调 `_maybe_auto_resolve_issue()` 读 `issues`（自动收口
    # 最后一条 Task）⇒ 缺表时报迁移前置错误，而不是运行到收口才 500。
    "complete_task": ("project_members", "issues", "flow_tasks", "domain_events"),
    "submit_delivery": ("project_members", "task_claims", "delivery_manifests", "domain_events"),
    "create_acceptance": (
        "project_members",
        "delivery_manifests",
        "acceptance_tasks",
        "domain_events",
    ),
    "record_verdict": (
        "project_members",
        "delivery_manifests",
        "acceptance_tasks",
        "domain_events",
    ),
    "record_gate_decision": ("project_members", "flow_gate_results", "domain_events"),
    "bind_flow": ("project_members", "issue_flow_bindings", "domain_events"),
    "supersede_binding": ("project_members", "issue_flow_bindings", "domain_events"),
    "accept": ("project_members", "delivery_manifests", "acceptance_tasks", "domain_events"),
    "complete": ("project_members", "domain_events"),
    "verify": ("project_members", "domain_events"),
    "archive": ("project_members", "domain_events"),
    # 0.3.0 · S2f · Story 解绑 / 归档切换守卫
    "story_switch": ("project_members", "issues", "flow_tasks", "domain_events"),
    "release_claim": ("project_members", "task_claims", "domain_events"),
    "start_run": ("project_members", "task_claims", "runs", "domain_events"),
    "heartbeat": ("project_members", "task_claims", "runs", "domain_events"),
    "block_run": ("project_members", "task_claims", "runs", "domain_events"),
    "request_stop": ("project_members", "task_claims", "runs", "domain_events"),
    "confirm_stop": ("project_members", "task_claims", "runs", "domain_events"),
    # 0.3.0 · S1a · agent run 生命周期（044 表）
    # 0.3.0 · S2b2 · branch + worktree + file_scope
    "create_agent_branch": (
        "projects",
        "project_paths",
        "project_members",
        "agent_branches",
        "agent_events",
        "domain_events",
    ),
    "create_agent_run": ("agent_runs", "agent_events", "domain_events"),
    "preview_agent_run": ("agent_runs",),
    # 0.3.0 · S2b3 · env recipe verify / cleanup（只动 agent_branches 的 env 列）
    "verify_agent_branch_env": ("agent_branches", "domain_events"),
    "cleanup_agent_branch_env": ("agent_branches", "domain_events"),
    "rebaseline_agent_branch_env": (
        "agent_branches",
        "agent_runs",
        "agent_events",
        "domain_events",
    ),
    "claim_agent_run": ("agent_runs", "agent_attempts", "agent_events", "domain_events"),
    "heartbeat_agent_run": ("agent_runs", "agent_attempts", "domain_events"),
    "finish_agent_run": ("agent_runs", "agent_attempts", "agent_events", "domain_events"),
    "cancel_agent_run": ("agent_runs", "agent_attempts", "agent_events", "domain_events"),
    # 0.3.0 · S1b · checkpoint / effect / reconcile / pause / resume
    "create_agent_checkpoint": (
        "agent_runs",
        "agent_checkpoints",
        "agent_events",
        "domain_events",
    ),
    "verify_agent_checkpoint": (
        "agent_runs",
        "agent_checkpoints",
        "agent_events",
        "domain_events",
    ),
    "invalidate_agent_checkpoint": (
        "agent_runs",
        "agent_checkpoints",
        "agent_events",
        "domain_events",
    ),
    "record_agent_effect": ("agent_runs", "agent_effects", "agent_events", "domain_events"),
    "resolve_agent_effect": ("agent_runs", "agent_effects", "agent_events", "domain_events"),
    "reconcile_agent_effect": (
        "agent_runs",
        "agent_effects",
        "agent_events",
        "domain_events",
    ),
    "pause_agent_run": ("agent_runs", "agent_events", "domain_events"),
    "resume_agent_run": (
        "agent_runs",
        "agent_attempts",
        "agent_checkpoints",
        "agent_effects",
        "agent_events",
        "domain_events",
    ),
    # 0.3.0 · S2b1 · context manifest（preview 只读；attach write-once）
    "preview_agent_run_context": ("agent_runs",),
    "attach_agent_run_context": ("agent_runs", "agent_events", "domain_events"),
    # 0.3.0 · S2c1 · progress / wake inbox
    "record_agent_progress": ("agent_runs", "agent_attempts", "agent_events"),
    "ack_agent_wake_inbox": ("agent_runs", "agent_wake_inbox"),
    # 0.3.0 · S2c2 · run 指令消息 / 分支干预
    "create_agent_message": (
        "agent_runs",
        "agent_run_messages",
        "agent_events",
        "domain_events",
    ),
    # 0.3.0 · S2d1 · 结构化 handoff manifest
    "submit_agent_handoff": (
        "agent_runs",
        "delivery_manifests",
        "agent_events",
        "domain_events",
    ),
    # 0.3.0 · S2d2 · 验收任务 / 复核结论 / 返工
    "create_agent_branch_acceptance": (
        "agent_branches",
        "agent_runs",
        "delivery_manifests",
        "acceptance_tasks",
        "agent_events",
        "domain_events",
    ),
    "review_agent_branch": (
        "agent_branches",
        "agent_runs",
        "delivery_manifests",
        "acceptance_tasks",
        "agent_events",
        "domain_events",
    ),
    "rework_agent_branch": (
        "agent_branches",
        "agent_runs",
        "agent_events",
        "domain_events",
    ),
    # 0.3.0 · S2e1 · rebase 合回（merge record + 验收绑定 + 分支终态）
    "merge_agent_branch": (
        "agent_branches",
        "agent_runs",
        "delivery_manifests",
        "acceptance_tasks",
        "agent_branch_merges",
        "agent_events",
        "domain_events",
    ),
    # 0.3.0 · S2e2 · 分支放弃（级联取消 run + 清理 worktree / integration）
    "discard_agent_branch": (
        "agent_branches",
        "agent_runs",
        "acceptance_tasks",
        "agent_events",
        "domain_events",
    ),
    "ack_agent_messages": (
        "agent_runs",
        "agent_run_messages",
        "agent_attempts",
        "agent_events",
        "domain_events",
    ),
    "send_agent_branch_message": (
        "agent_branches",
        "agent_runs",
        "agent_run_messages",
        "agent_events",
        "domain_events",
    ),
    "pause_agent_branch": (
        "agent_branches",
        "agent_runs",
        "agent_events",
        "domain_events",
    ),
    "resume_agent_branch": (
        "agent_branches",
        "agent_runs",
        "agent_attempts",
        "agent_checkpoints",
        "agent_effects",
        "agent_events",
        "agent_run_messages",
        "domain_events",
    ),
    "cancel_agent_branch": (
        "agent_branches",
        "agent_runs",
        "agent_attempts",
        "agent_events",
        "domain_events",
    ),
}

#: 交付物至少要有一种可复核的内容哈希（设计 §8.1）
_HASH_KEYS = ("sha256", "lfs_oid")

_HTTP_STATUS: dict[str, int] = {
    CODE_INVALID_ARGUMENT: 400,
    subjects.CODE_UNAUTHORIZED: 401,
    subjects.CODE_TOKEN_EXPIRED: 401,
    subjects.CODE_ACCOUNT_DISABLED: 401,
    subjects.CODE_FORBIDDEN_PROJECT: 403,
    subjects.CODE_FORBIDDEN_ROLE: 403,
    subjects.CODE_NOT_TASK_RESPONSIBLE: 403,
    subjects.CODE_NOT_TASK_ASSIGNEE: 403,
    subjects.CODE_UNKNOWN_ACTION: 400,
    subjects.CODE_AUTHZ_UNAVAILABLE: 503,
    # #28 P1b · 归属级（只对 kind=agent 生效）：一律 403。
    # 命令结果自带 http_status，接口层的 ``_command_error`` 用同一套码表分支，
    # 两边口径必须一致（CLI / 其它消费方也读这个值）。
    subjects.CODE_AGENT_NOT_BOUND: 403,
    subjects.CODE_BINDING_REVOKED: 403,
    subjects.CODE_AUTHZ_STALE: 403,
    subjects.CODE_OWNER_MISMATCH: 403,
    subjects.CODE_OWNER_INACTIVE: 403,
    # #51 P5a · 授权级（同样只对 kind=agent 生效）：没授这项作用域 / owner 的角色不够。
    # 两个码都是 403（调用方身份已确定，拒的是「这项动作」），与归属级同一档。
    subjects.CODE_GRANT_MISSING: 403,
    subjects.CODE_OWNER_FORBIDDEN_ROLE: 403,
    # #51 P5a · 身份维度（``X-Shepherd-Acting-As``）的两类参数错：400。
    # 它们不是「权限不够」，是「请求形状不对」—— 客户端该改请求，不是换凭据。
    subjects.CODE_INVALID_ACTING_AS: 400,
    subjects.CODE_ACTING_AS_NOT_SUPPORTED: 400,
    # #28 P3 · 归属写路径的条件更新（CAS）失败 ⇒ 409（与接口层同一档：不是 403
    # 「人不对」，也不是 400「参数不对」，而是「你读到的那一版已经不在了」）。
    # 码的真源同样是 ``identity_ownership``，这里只登记状态码，不另写字面量。
    ownership.CODE_REVISION_CONFLICT: 409,
    CODE_STORY_NOT_FOUND: 404,
    CODE_TASK_NOT_FOUND: 404,
    CODE_PHASE_NOT_FOUND: 404,
    CODE_DELIVERY_NOT_FOUND: 404,
    CODE_ACCEPTANCE_NOT_FOUND: 404,
    CODE_PROJECT_NOT_FOUND: 404,
    CODE_VERSION_NOT_FOUND: 404,
    CODE_VERSION_ARCHIVED: 409,
    CODE_VERSION_STATE_CONFLICT: 409,
    CODE_VERSION_HAS_OPEN_ISSUES: 409,
    CODE_VERSION_RELEASE_BLOCKED: 409,
    # 0.7.2 · 迁移 070 · Sprint（404 / 403 开关 / 409 冲突族）
    CODE_SPRINT_NOT_FOUND: 404,
    CODE_SPRINT_DISABLED: 403,
    CODE_SPRINT_CLOSED: 409,
    CODE_SPRINT_STATE_CONFLICT: 409,
    CODE_SPRINT_HAS_OPEN_ISSUES: 409,
    CODE_SPRINT_CONFLICT: 409,
    CODE_ISSUE_BATCH_COUNT_MISMATCH: 409,
    CODE_TASK_HAS_DELIVERY: 409,
    CODE_CROSS_PROJECT_MOVE_UNSUPPORTED: 409,
    CODE_TASK_HAS_ACTIVE_CLAIM: 409,
    CODE_TASK_HAS_DEPENDENCIES: 409,
    CODE_TASK_KEY_CONFLICT: 409,
    CODE_PROJECT_NOT_EMPTY: 409,
    CODE_MEMBER_NOT_FOUND: 404,
    CODE_INVALID_ROLE: 400,
    CODE_LAST_OWNER: 409,
    CODE_SELF_ESCALATION: 403,
    CODE_GRANT_TO_SUB_AGENT: 403,
    CODE_PENDING_HUMAN_APPROVAL: 409,
    CODE_SELF_APPROVAL: 403,
    CODE_ROLE_EXCEEDS_OWNER: 403,
    # 0.5.0 · #317 4B · 内核事件订阅（404 不存在 / 400 校验与不可变 / 403 权限边界）
    CODE_SUBSCRIPTION_NOT_FOUND: 404,
    CODE_SUBSCRIPTION_MODE_IMMUTABLE: 400,
    CODE_SUBSCRIPTION_ACCESS_DENIED: 403,
    CODE_WAKE_OWNER_REQUIRED: 403,
    CODE_WAKE_REQUIRES_AGENT: 400,
    CODE_INVALID_EVENT_TYPES: 400,
    CODE_INVALID_FILTERS: 400,
    # #149 · 成员/身份标识解析失败：#141 的 resolver 码（400 一档 —— 标识本身解析不了）
    subjects.CODE_IDENTITY_UNKNOWN: 400,
    subjects.CODE_IDENTITY_AMBIGUOUS: 400,
    subjects.CODE_IDENTITY_DISABLED: 400,
    subjects.CODE_IDENTITY_RESOLUTION_FAILED: 400,
    CODE_ALREADY_CLAIMED: 409,
    CODE_NO_ACTIVE_CLAIM: 409,
    CODE_STALE_FENCE: 409,
    CODE_LEASE_EXPIRED: 409,
    CODE_DEPENDENCY_UNMET: 409,
    CODE_VERSION_CONFLICT: 409,
    # 0.6.0 · #407 M1c · 全局工作流配置
    CODE_INVALID_WORKFLOW_CONFIG: 400,
    CODE_WORKFLOW_NOT_FOUND: 404,
    # 0.6.0 · #419 · 项目角色选择（冲突族）
    CODE_ROLE_IN_USE: 409,
    CODE_ROLE_NOT_SELECTED_IN_PROJECT: 409,
    # 0.7.0 · #432 M1 · 事件自动化规则配置（校验失败 400 / 不存在 404）
    CODE_AUTOMATION_RULE_INVALID: 400,
    CODE_AUTOMATION_RULE_NOT_FOUND: 404,
    # 0.7.0 · #432 M3 · 删自定义状态 / 角色命中自动化规则引用（冲突族 409）
    CODE_AUTOMATION_REFERENCE_CONFLICT: 409,
    # 0.7.1 · #260 M2 · 自定义字段（定义 / 项目选择 / 治理）
    CODE_INVALID_CUSTOM_FIELD_CONFIG: 400,
    CODE_INVALID_FIELD_DEFINITION: 400,
    CODE_UNKNOWN_FIELD: 400,
    CODE_FIELD_NOT_PROJECT_SELECTABLE: 400,
    CODE_FIELD_LABEL_CONFLICT: 409,
    CODE_FIELD_OPTION_IN_USE: 409,
    CODE_FIELD_VALUE_IN_USE: 409,
    CODE_ALL_PROJECTS_IMPACT_REQUIRES_ACK: 409,
    CODE_FIELD_KEY_IMMUTABLE: 409,
    CODE_FIELD_TYPE_LOCKED: 409,
    CODE_FIELD_ENTITIES_IN_USE: 409,
    CODE_FIELD_IN_USE: 409,
    # 0.7.1 · #260 M3 · 自定义字段值（400 校验 / 403 字段只读 / 409 版本冲突）
    CODE_FIELD_NOT_SELECTED_IN_PROJECT: 400,
    CODE_FIELD_REQUIRED: 400,
    CODE_FIELD_TYPE_MISMATCH: 400,
    CODE_FIELD_VALUE_NOT_ALLOWED: 400,
    CODE_FIELD_READONLY: 403,
    # 0.7.1 · #442 · identity 全局属性（M6）
    CODE_ATTRIBUTE_SOURCE_CONFLICT: 409,
    CODE_IDENTITY_NOT_FOUND: 404,
    CODE_PLATFORM_ADMIN_REQUIRED: 403,
    CODE_OPERATOR_IDENTITY_UNRESOLVED: 403,
    CODE_REASON_REQUIRED: 400,
    # 0.7.0 · #432 M2 · 自动化执行：门禁类 effect 拒绝 / 自动化主体授权拒绝
    automation_errors.CODE_AUTOMATION_EFFECT_FORBIDDEN: 403,
    automation_principal.CODE_AUTOMATION_PRINCIPAL_DENIED: 403,
    CODE_SELF_ACCEPTANCE_DENIED: 403,
    CODE_OWNER_UNKNOWN: 403,
    CODE_GATE_BLOCKED: 409,
    CODE_ISSUE_ARCHIVED: 409,
    # 0.4.0 · #284 · Task 生命周期（终态 Task / 终态 Issue 追加）
    CODE_TASK_TERMINAL: 409,
    CODE_ISSUE_TERMINAL: 409,
    CODE_ACCEPTANCE_CLOSED: 409,
    CODE_DELIVERY_SUPERSEDED: 409,
    CODE_DELIVERY_FROZEN: 409,
    CODE_NO_CHANGE_SINCE_REJECTION: 409,
    CODE_IDEMPOTENCY_MISMATCH: 409,
    CODE_IDEMPOTENCY_IN_PROGRESS: 409,
    CODE_TAKEOVER_UNCONFIRMED: 409,
    # 036 阶段 4 · 联调 Gate
    CODE_NOT_INTEGRATOR: 403,
    CODE_REWORK_TARGET_REQUIRED: 400,
    CODE_INTEGRATION_GATE_REQUIRED: 409,
    CODE_INTEGRATION_GATE_FAILED: 409,
    # 0.4.0 · #284 · Task 生命周期守卫（码取自 ``flow.gate_results``）
    "tasks_refused": 409,
    "tasks_all_cancelled": 409,
    "tasks_not_resolved": 409,
    CODE_GATE_UNRESOLVED: 409,
    CODE_FLOW_GATE_INVALID: 400,
    CODE_FLOW_BINDING_NOT_FOUND: 404,
    CODE_FLOW_TEMPLATE_NOT_FOUND: 404,
    CODE_FLOW_VERSION_MISMATCH: 409,
    # 037 卡 2 · 完成确认 / 打回 / 归档守卫（码取自 ``flow.lifecycle_actions``）
    flow_lifecycle.CODE_VERIFIER_REQUIRED: 409,
    flow_lifecycle.CODE_NOT_VERIFIER: 403,
    flow_lifecycle.CODE_SELF_ACCEPTANCE: 403,
    flow_lifecycle.CODE_HUMAN_CONFIRMATION_REQUIRED: 403,
    flow_lifecycle.CODE_HUMAN_OWNER_REQUIRED: 409,
    flow_lifecycle.CODE_REASON_REQUIRED: 400,
    flow_lifecycle.CODE_ALREADY_TERMINAL: 409,
    flow_lifecycle.CODE_INVALID_TRANSITION: 409,
    flow_lifecycle.CODE_HUMAN_AUTHORIZATION_REQUIRED: 403,
    # 036 绑定主次模型（码取自 ``flow.db.ERR_*``，命令层不另起名字）
    flow_db.ERR_PRIMARY_FLOW_REQUIRED: 409,
    flow_db.ERR_PRIMARY_FLOW_CONFLICT: 409,
    flow_db.ERR_PRIMARY_FLOW_SCOPE_INVALID: 400,
    flow_db.ERR_SUB_FLOW_SCOPE_INVALID: 400,
    flow_db.ERR_SUB_FLOW_CONFLICT: 409,
    flow_db.ERR_FLOW_BINDING_SUPERSEDED: 409,
    # 0.3.0 · S1a · agent run 生命周期（码取自 ``flow.agent_run_lifecycle``）
    agent_run_lifecycle.CODE_RUN_NOT_FOUND: 404,
    agent_run_lifecycle.CODE_STALE_ATTEMPT: 409,
    agent_run_lifecycle.CODE_PROVIDER_UNSUPPORTED: 400,
    agent_run_lifecycle.CODE_CHECKPOINT_NOT_FOUND: 404,
    agent_run_lifecycle.CODE_CHECKPOINT_NOT_VERIFIED: 409,
    agent_run_lifecycle.CODE_NO_VERIFIED_CHECKPOINT: 409,
    agent_run_lifecycle.CODE_EFFECT_NOT_FOUND: 404,
    agent_run_lifecycle.CODE_EFFECT_ALREADY_CONFIRMED: 409,
    agent_run_lifecycle.CODE_EFFECT_UNKNOWN_REQUIRES_RECONCILE: 409,
    agent_run_lifecycle.CODE_UNKNOWN_EFFECT: 409,
    # 0.3.0 · S2a · route 选型（码取自 ``flow.agent_run_routes``，经 lifecycle 转发）
    agent_run_lifecycle.CODE_ROUTE_NOT_FOUND: 404,
    agent_run_lifecycle.CODE_ROUTE_NOT_AUTHORIZED: 403,
    agent_run_lifecycle.CODE_ROUTE_UNAVAILABLE: 409,
    agent_run_lifecycle.CODE_MODEL_NOT_ALLOWED: 403,
    agent_run_lifecycle.CODE_PERMISSION_ESCALATION: 403,
    # 0.3.0 · S2b1 · context manifest（码取自 ``flow.agent_run_context``，经 lifecycle 转发）
    agent_run_lifecycle.CODE_CONTEXT_FORK_REQUIRES_PARENT: 400,
    agent_run_lifecycle.CODE_CONTEXT_CUT_INDEX_OUT_OF_RANGE: 400,
    agent_run_lifecycle.CODE_CONTEXT_CUT_INDEX_MISMATCH: 400,
    agent_run_lifecycle.CODE_CONTEXT_SECRET_DETECTED: 400,
    agent_run_lifecycle.CODE_CONTEXT_PATH_TRAVERSAL: 400,
    agent_run_lifecycle.CODE_CONTEXT_MANIFEST_TAMPERED: 409,
    agent_run_lifecycle.CODE_CONTEXT_MANIFEST_IMMUTABLE: 409,
    # 0.3.0 · S2b2 · branch + worktree + file_scope（码取自 ``flow.agent_branch_workspace``）
    agent_branch_lifecycle.CODE_AGENT_BRANCH_NOT_FOUND: 404,
    agent_branch_workspace.CODE_FILE_SCOPE_INVALID: 400,
    agent_branch_workspace.CODE_FILE_SCOPE_ABSOLUTE_PATH: 400,
    agent_branch_workspace.CODE_FILE_SCOPE_TRAVERSAL: 400,
    agent_branch_workspace.CODE_FILE_SCOPE_SYMLINK_ESCAPE: 400,
    agent_branch_workspace.CODE_FILE_SCOPE_CONFLICT: 409,
    agent_branch_workspace.CODE_GIT_WORKTREE_UNSUPPORTED: 409,
    agent_branch_workspace.CODE_WORKSPACE_MODE_NOT_ENGINEERING: 400,
    agent_branch_workspace.CODE_NOT_GIT_REPOSITORY: 400,
    agent_branch_workspace.CODE_BASE_COMMIT_INVALID: 400,
    agent_branch_workspace.CODE_SNAPSHOT_FAILED: 409,
    agent_branch_workspace.CODE_WORKSPACE_FAILED: 409,
    # 0.3.0 · S2b3 · env recipe / fingerprint（码取自 ``flow.agent_branch_env``）
    agent_branch_env.CODE_ENV_RECIPE_NOT_FOUND: 400,
    agent_branch_env.CODE_ENV_RECIPE_INVALID: 400,
    agent_branch_env.CODE_ENV_NOT_VERIFIED: 409,
    agent_branch_env.CODE_ENV_FAILED: 409,
    agent_branch_env.CODE_ENV_DRIFT: 409,
    agent_branch_env.CODE_ENV_FINGERPRINT_FAILED: 409,
    # 0.3.0 · F1 · env re-baseline（权限 403 / 状态不适用 409）
    agent_branch_env.CODE_ENV_REBASELINE_NOT_ALLOWED: 403,
    agent_branch_env.CODE_ENV_REBASELINE_NOT_APPLICABLE: 409,
    # 0.3.0 · S2c1 · progress 摘要命中密钥模式
    agent_run_lifecycle.CODE_PROGRESS_SECRET_DETECTED: 400,
    # 0.3.0 · S2c2 · 消息队列 + 分支干预（404 码复用 agent_run_not_found / agent_branch_not_found）
    agent_run_messages.CODE_RUN_NOT_ACTIVE: 409,
    agent_run_messages.CODE_MESSAGE_SECRET_DETECTED: 400,
    agent_run_messages.CODE_MESSAGE_NOT_DELIVERED: 409,
    agent_branch_intervention.CODE_BRANCH_NOT_ACTIVE: 409,
    agent_branch_intervention.CODE_BRANCH_NO_ACTIVE_RUN: 409,
    # 0.3.0 · S2d1 · 结构化 handoff manifest
    agent_run_handoff.CODE_MANIFEST_INVALID: 400,
    agent_run_handoff.CODE_SECRET_DETECTED: 400,
    agent_run_handoff.CODE_RUN_NOT_SUCCEEDED: 409,
    agent_run_handoff.CODE_NOT_CURRENT_RUN: 409,
    agent_run_handoff.CODE_COMMIT_MISMATCH: 409,
    agent_run_handoff.CODE_HEAD_COMMIT_MISMATCH: 409,
    agent_run_handoff.CODE_PATCH_DIGEST_MISMATCH: 409,
    # 0.3.0 · S2d2 · 验收任务 / 复核结论 / 返工
    agent_branch_acceptance.CODE_ACCEPTANCE_NOT_FOUND: 404,
    agent_branch_acceptance.CODE_ACCEPTANCE_CLOSED: 409,
    agent_branch_acceptance.CODE_ACCEPTANCE_ALREADY_OPEN: 409,
    agent_branch_acceptance.CODE_ACCEPTANCE_STALE: 409,
    agent_branch_acceptance.CODE_SELF_ACCEPTANCE_FORBIDDEN: 403,
    agent_branch_acceptance.CODE_NOT_ACCEPTANCE_ASSIGNEE: 403,
    agent_branch_acceptance.CODE_HANDOFF_MISSING: 409,
    agent_branch_acceptance.CODE_REWORK_NOT_ALLOWED: 409,
    agent_branch_acceptance.CODE_BRANCH_NOT_ACTIVE: 409,
    # 0.3.0 · S2e1 · rebase 合回
    agent_branch_merge.CODE_ACCEPTANCE_REQUIRED: 409,
    agent_branch_merge.CODE_MERGE_NOT_ALLOWED: 403,
    agent_branch_merge.CODE_MERGE_CONFLICT: 409,
    agent_branch_merge.CODE_MERGE_FAILED: 409,
    agent_branch_merge.CODE_REVALIDATION_REQUIRED: 409,
    # 0.3.0 · S2e2 · 分支放弃
    agent_branch_discard.CODE_BRANCH_ALREADY_MERGED: 409,
    agent_branch_discard.CODE_DISCARD_NOT_ALLOWED: 403,
    agent_branch_discard.CODE_WORKTREE_CLEANUP_FAILED: 409,
    # 0.3.0 · S2f · Story 解绑 / 归档切换守卫
    story_switch.CODE_STORY_BINDING_OWNED_BY_SESSION: 403,
    story_switch.CODE_STORY_NOT_RESOLVED: 409,
    story_switch.CODE_STORY_BINDING_NOT_FOUND: 404,
    story_switch.CODE_CONFIRM_ARCHIVE_REQUIRED: 400,
    # 0.4.0 · 054 · Issue 级 Review / QA 门禁（设计 §七：越权 / 自评 = 403；缺判定人 / 跳序 = 409）
    flow_lifecycle.CODE_NOT_REVIEWER: 403,
    flow_lifecycle.CODE_NOT_QA: 403,
    flow_lifecycle.CODE_SELF_REVIEW: 403,
    flow_lifecycle.CODE_SELF_QA: 403,
    flow_lifecycle.CODE_REVIEWER_UID_REQUIRED: 409,
    flow_lifecycle.CODE_QA_UID_REQUIRED: 409,
    flow_lifecycle.CODE_REVIEW_NOT_PASSED: 409,
    # 0.7.0 · #434 M5 · Issue 状态纠错（maintainer+）：目标状态不在有效状态目录 ⇒ 400
    flow_lifecycle.CODE_INVALID_STATUS: 400,
    # 0.6.0 · #407 M1b · 状态迁移策略引擎
    status_policy.CODE_FORBIDDEN_ROLE: 403,
    status_policy.CODE_WORKFLOW_CONFIG_INVALID: 409,
    CODE_INTERNAL_ERROR: 500,
}


def http_status_for(code: str) -> int:
    """稳定错误码 → HTTP 状态（接口层直接用，不再各自映射）。"""
    return _HTTP_STATUS.get(str(code or ""), 400 if code else 200)


class _Unavailable(RuntimeError):
    """库打不开（**不是**「查不到」）—— 由命令翻译成 ``internal_error``。"""


@dataclass(frozen=True)
class CommandResult:
    """命令的统一返回形状。接口层把它翻译成响应信封，不要自己拼。"""

    ok: bool
    code: str = ""
    http_status: int = 200
    data: dict[str, Any] = field(default_factory=dict)
    revision: int | None = None
    replayed: bool = False

    def __bool__(self) -> bool:  # 允许 `if result:`
        return self.ok

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "code": self.code,
            "http_status": self.http_status,
            "revision": self.revision,
            "replayed": self.replayed,
            "data": self.data,
        }


class _Rollback(Exception):
    """命令内部信号：把当前写事务**整笔回滚**，并把 ``result`` 原样作为命令结果。

    为什么需要它：``with _transaction(...)`` 是上下文管理器，块内 ``return`` 会走
    正常退出分支（COMMIT）。在**已经写了一些行之后**才发现要拒绝的路径（如
    ``create_issue`` 的 ``required_at='create'`` 守卫）不能 ``return`` —— 那会把半
    成品留在库里。抛这个信号让 :func:`_transaction` 的 ``except BaseException``
    分支执行 ROLLBACK，再由命令入口的 ``except _Rollback`` 把结果取回来。
    """

    def __init__(self, result: CommandResult) -> None:
        super().__init__(result.code)
        self.result = result


def _fail(code: str, message: str = "", **extra: Any) -> CommandResult:
    payload: dict[str, Any] = {"message": message or code}
    payload.update(extra)
    return CommandResult(False, code, http_status_for(code), payload)


def _from_subject(subject: subjects.Subject) -> CommandResult:
    """把主体核验的失败**原样**转成命令结果（带上是哪一级失败的）。

    ``project_id`` 也带回来：接口层把项目级拒绝落审计时要这一格（按项目聚合拒绝
    事件），而失败路径不再有机会查库 —— 主体核验时已经知道它了，不带就是白丢。
    解不出（任务没绑项目 / 第一级就拒）时是空串，接口层保持空串，不猜。
    """
    failed = subject.failed
    code = subject.code or subjects.CODE_UNAUTHORIZED
    extra: dict[str, Any] = {}
    if failed is not None and isinstance(failed.details, dict) and failed.details.get("reason"):
        # 自动化主体的拒绝带机读 reason（``automation_principal_denied`` + reason=...）——
        # 原样带到结果里，runner 写进 run log / 失败原因，不靠解析 message。
        extra["reason"] = str(failed.details["reason"])
    return _fail(
        code,
        failed.detail if failed is not None else "主体未通过核验",
        failed_level=subject.failed_level,
        project_id=subject.project_id,
        checks=[check.to_dict() for check in subject.checks],
        **extra,
    )


# ── 连接 / 事务 ───────────────────────────────────────────────────────────

def _db_path(path: str | None = None) -> str | None:
    """flow.db 路径：显式 → 已加载的 ``flow.db.DB_PATH``（测试会改它）→ 框架出口。"""
    if path:
        return str(path)
    module = flow_db
    candidate = getattr(module, "DB_PATH", None) or getattr(module, "FLOW_DB_PATH", None)
    if candidate:
        return str(candidate)
    return guard.flow_db_path()


def _connect(path: str | None = None) -> sqlite3.Connection:
    """打开**已存在**的 flow.db（``mode=rw``，绝不建库），``isolation_level=None``。

    ``isolation_level=None`` 是为了能手写 ``BEGIN IMMEDIATE``；``busy_timeout`` 给足，
    并发领取得排队而不是立刻 ``database is locked``。
    """
    resolved = _db_path(path)
    if not resolved or not os.path.exists(resolved):
        raise _Unavailable(f"flow.db 不存在或不可用：{resolved or '-'}")
    conn = sqlite3.connect(
        f"file:{resolved}?mode=rw",
        uri=True,
        timeout=15.0,
        isolation_level=None,
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=15000")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


@contextmanager
def _transaction(
    conn: sqlite3.Connection | None, *, path: str | None = None
) -> Iterator[sqlite3.Connection]:
    """``BEGIN IMMEDIATE`` 事务（判定与写入在同一事务内）。

    外部传入连接时：**它不能在事务中**（在事务中说明调用方自己管边界，那就由它提交；
    这里只补一个 ``BEGIN IMMEDIATE`` 并把提交也留给它 —— 见各命令的 ``conn`` 文档）。
    自己开的连接自己开事务、自己提交、自己关闭。
    """
    owned = conn is None
    working = conn
    if owned:
        working = _connect(path)
    assert working is not None  # noqa: S101 - 上一行要么给出连接要么抛 _Unavailable
    started = False
    try:
        if not working.in_transaction:
            working.execute("BEGIN IMMEDIATE")
            started = True
        yield working
    except BaseException:
        if started:
            try:
                working.execute("ROLLBACK")
            except sqlite3.Error:
                pass
        raise
    else:
        if started:
            working.execute("COMMIT")
    finally:
        if owned:
            try:
                working.close()
            except sqlite3.Error:
                pass


def _now(now_ms: int | None = None) -> int:
    return int(now_ms if now_ms is not None else guard.now_ms())


# ── 小工具 ────────────────────────────────────────────────────────────────

def _precondition(conn: sqlite3.Connection, command: str) -> CommandResult | None:
    """迁移前置检查：缺表 / 缺列 ⇒ 显式失败（不静默绕过）。"""
    missing = [name for name in _REQUIRED_TABLES.get(command, ()) if not guard.has_table(conn, name)]
    if missing:
        return _fail(
            CODE_INTERNAL_ERROR,
            f"迁移未应用（缺表 {','.join(missing)}）—— 命令服务要求 023/024 已装",
            missing_tables=missing,
        )
    if "revision" not in guard.table_columns(conn, "issues"):
        return _fail(CODE_INTERNAL_ERROR, "issues.revision 不存在（迁移 023 未装）")
    if "revision" not in guard.table_columns(conn, "flow_tasks"):
        return _fail(CODE_INTERNAL_ERROR, "flow_tasks.revision 不存在（迁移 023 未装）")
    return None


def _read_task(conn: sqlite3.Connection, task_id: str) -> sqlite3.Row | None:
    """按内部 id **或**可读编号 ``task_key`` 读 Task（0.4.0 · #246/#283）。

    唯一 choke point：claim / delivery / reassign / decline / dispatch 等调用都从这里取行，
    所以「按 ``T-00-091`` 调任务接口」只在这一处实现。

    * 精确 id 优先（``task-...`` 不会与 ``T-00-001`` 形状重合，但先按 id 查更省事）；
    * 否则按 ``task_key`` 解析；**跨项目撞号**（两个项目都没改前缀，同为 ``T-00-001``）时
      解析不唯一 ⇒ 返回 ``None``（fail closed：宁可 404，也不错改别人项目的任务）；
    * 老库缺 ``task_key`` 列 ⇒ 与「查无」同口径返回 ``None``（不报 500）。
    """
    ref = str(task_id)
    try:
        row = conn.execute("SELECT * FROM flow_tasks WHERE id = ?", (ref,)).fetchone()
        if row is not None:
            return row
        rows = conn.execute(
            "SELECT * FROM flow_tasks WHERE task_key = ? ORDER BY id LIMIT 2", (ref,)
        ).fetchall()
    except sqlite3.Error:
        return None
    return rows[0] if len(rows) == 1 else None


def _task_key_value(row: sqlite3.Row | None) -> str:
    """从 flow_tasks 行取 ``task_key``；缺列 / NULL ⇒ 空串。"""
    if row is None:
        return ""
    keys = row.keys()
    return str(row["task_key"] or "") if "task_key" in keys else ""


def _read_story_ref(
    conn: sqlite3.Connection, story_id: str
) -> tuple[sqlite3.Row | None, str]:
    """读一行 Issue + 解析结果 —— 内部 id 或 ``issue_key`` 都接受（见 ``db.resolve_issue_ref``）。

    返回 ``(row, outcome)``：``outcome`` 区分「按 id 命中 / 按 issue_key 命中 /
    issue_key 歧义 / 都没命中」，供 not-found 文案说清按哪种引用没找到。
    """
    try:
        return flow_db.resolve_issue_ref(conn, str(story_id or ""))
    except sqlite3.Error:
        return None, flow_db.ISSUE_REF_NOT_FOUND


def _read_story(conn: sqlite3.Connection, story_id: str) -> sqlite3.Row | None:
    row, _outcome = _read_story_ref(conn, story_id)
    return row


def _story_not_found_text(story_id: str, outcome: str) -> str:
    """``CODE_STORY_NOT_FOUND`` 的共用文案后缀（保留既有 ``story=…`` 形状）。"""
    return flow_db.issue_ref_missing_detail(story_id, outcome)


def _revision_of(row: sqlite3.Row | None) -> int:
    if row is None:
        return 0
    try:
        return int(row["revision"] or 0)
    except (IndexError, KeyError, TypeError):
        return 0


def _project_exists(conn: sqlite3.Connection, project_id: str) -> bool:
    try:
        row = conn.execute("SELECT 1 FROM projects WHERE id = ?", (str(project_id),)).fetchone()
        return row is not None
    except sqlite3.Error:
        return False


def _project_operating_mode(conn: sqlite3.Connection, project_id: str) -> str:
    """项目运行模式（``solo`` / ``team``）；读不出来一律空串（= 解析成保守策略）。

    老库可能还没有 ``projects.operating_mode``（补列尚未跑到）⇒ 按缺列组装成空串，
    与 ``api/reads.py`` 的读侧兜底同一口径：**读面不因补列时序报错**，也不猜模式。
    这里**只读**，不替 ``ensure_schema()`` 做迁移。
    """
    columns = guard.table_columns(conn, "projects")
    mode_expr = "operating_mode" if "operating_mode" in columns else "'' AS operating_mode"
    try:
        row = conn.execute(
            f"SELECT {mode_expr} FROM projects WHERE id = ?", (str(project_id),)
        ).fetchone()
    except sqlite3.Error:
        return ""
    if row is None:
        return ""
    return str(row["operating_mode"] or "").strip()


def _project_task_required(conn: sqlite3.Connection, project_id: str) -> bool:
    """项目开关 ``task_required``（默认 ON）：新 Issue 必须至少一个 Task。

    缺列 / 读不出来 ⇒ ``True``（fail closed：默认口径就是 ON）。
    """
    columns = guard.table_columns(conn, "projects")
    expr = "task_required" if "task_required" in columns else "1 AS task_required"
    try:
        row = conn.execute(
            f"SELECT {expr} FROM projects WHERE id = ?", (str(project_id),)
        ).fetchone()
    except sqlite3.Error:
        return True
    if row is None:
        return True
    return bool(int(row["task_required"] or 0))


def _next_fence(conn: sqlite3.Connection, task_id: str) -> int:
    """``fence = COALESCE(MAX(fence),0)+1``（per task 单调，永不复用）。"""
    row = conn.execute(
        "SELECT COALESCE(MAX(fence), 0) FROM task_claims WHERE task_id = ?", (str(task_id),)
    ).fetchone()
    return int(row[0] or 0) + 1


def _pending_dependencies(conn: sqlite3.Connection, task_id: str) -> list[str]:
    """未完成的依赖（表不存在 ⇒ 空：老库没有依赖边这个概念，不阻断）。

    判定口径只有一份：``phase_graph.unmet_task_dependencies``（读面 ``blocked``
    与这里的「能不能领取」用同一个函数，不会出现「读面说 blocked、claim 放行」）。
    """
    return flow_db.phase_graph.unmet_task_dependencies(conn, task_id)


def _verify(
    credential: subjects.Credential | None,
    conn: sqlite3.Connection,
    *,
    now_ms: int,
    project_id: str = "",
    action: str = "",
    task_id: str = "",
    owner_resolver: Any = None,
    account: subjects.Account | None = None,
) -> subjects.Subject:
    """命令层的**唯一**核验入口（与接口层同一套判定）。

    🔴 ``credential`` 原样传下去，**不在这里重建**：它带着 ``acting_as``（本次身份维度，
    #51 P5a）、``owner_uid``（归属）与 ``authz_revision``（绑定版本）——缺一样，判定
    就会在错误的级别上拒绝（丢了 acting_as 会把 owner 模式悄悄降级成 self 模式，
    那正是提权方向）。

    0.7.0 · #432 M2：``automation:`` 前缀的凭据走**独立授权分支**
    （:func:`shepherd.flow.automation_principal.verify`）—— 自动化不是项目成员、不继承
    任何角色，判据是「规则存在且启用 + revision 一致 + 动作在规则声明里 + 项目一致 +
    命令动作在窄表内」。没有 grant 的 ``automation:`` 凭据一律拒（不回落普通主体判定）。
    """
    if automation_principal.is_automation_credential(credential):
        return automation_principal.verify(
            credential,
            conn,
            now_ms=now_ms,
            project_id=project_id,
            action=action,
        )
    return subjects.verified_subject(
        credential,
        conn=conn,
        project_id=project_id,
        action=action,
        task_id=task_id,
        now_ms=now_ms,
        owner_resolver=owner_resolver,
        account=account,
    )


#: 角色通道失败后**允许**回落到 own/assignee 条件层的失败码。
#: 三者说的是同一件事的三种外观 —— 「高档动作（``task:update_status`` /
#: ``issue:assign``）你不够格」：
#:   * ``forbidden_role`` —— 项目角色不到 maintainer；
#:   * ``grant_missing`` —— 智能体没有高档动作的授权作用域（默认 developer
#:     只有 ``task:work``，没有 ``task:manage``）；
#:   * ``owner_forbidden_role`` —— owner 天花板按高档动作校验不足（按 own 档重新判）。
#: 凭据 / 账号 / 归属 / 非成员（``forbidden_project``）这类失败**不**回落：
#: 那是「你是谁」的问题，不是「你够不够格做这个动作」的问题。
_OWN_FALLBACK_CODES: frozenset[str] = frozenset(
    {
        subjects.CODE_FORBIDDEN_ROLE,
        subjects.CODE_GRANT_MISSING,
        subjects.CODE_OWNER_FORBIDDEN_ROLE,
    }
)


def _effective_uid(subject: subjects.Subject) -> str:
    """生效身份 uid（0.5.4 · #406）：``acting_as=owner`` 用归属人，否则用自己。

    责任身份（assignee / reviewer_uid / qa_uid / owner）比的就是这个值 ——
    与 :func:`_verify_role_or_own` 里判 own 条件用的是同一个口径。
    """
    if subject.acting_as == grant_policy.ACTING_AS_OWNER and subject.owner_uid:
        return subject.owner_uid
    return subject.uid


def _apply_policy_condition(
    conn: sqlite3.Connection,
    own: subjects.Subject,
    own_action: str,
    *,
    issue_id: str,
    condition_uid: str,
    effect: str,
    to_status: str,
    now_ms: int,
) -> tuple[subjects.Subject, str]:
    """developer 通道的 Issue 角色条件（0.6.0 · #407 M1b）：**只问策略引擎**。

    默认矩阵下逐项等于 0.5.4 的 ``authz.own_condition``：``handler``（assignee /
    活跃 claim）→ start / resolve；``reviewer``（reviewer_uid）→ review；``qa``
    （qa_uid）→ qa。自定义策略下的角色 OR 匹配（``issue_roles`` 优先）与
    ``allow_any_developer`` 在这里生效；坏配置 ⇒ ``workflow_config_invalid``（fail
    closed，不回落旧条件层）。
    """
    try:
        row = conn.execute("SELECT * FROM issues WHERE id = ?", (issue_id,)).fetchone()
    except sqlite3.Error:
        row = None
    if row is None:
        # 行不存在：这之后的 404 才是它的拒绝；这里不假造「角色不匹配」。
        return own, own_action
    try:
        decision = status_policy.decide_developer(
            conn,
            row,
            effect=effect,
            to_status=to_status,
            effective_uid=condition_uid,
            project_role="developer",
            now_ms=now_ms,
            union_on_missing=True,
        )
    except status_policy.PolicyError as exc:
        denied = replace(
            own,
            checks=own.checks
            + (
                subjects.Check(
                    subjects.LEVEL_PROJECT_AUTHORIZED,
                    False,
                    exc.code,
                    str(exc) or "workflow policy config invalid",
                    # 可定位：`condition` 指明失败的是 Issue 角色条件层，
                    # `policy_error` 保留策略校验细节（fail closed，不回落旧条件）。
                    {
                        "action": own_action,
                        "condition": "issue_role",
                        "policy_condition": "issue_role",
                        "policy_error": exc.detail,
                    },
                ),
            ),
        )
        return denied, ""
    if decision.allowed:
        return own, decision.authz_action or own_action
    denied = replace(
        own,
        checks=own.checks
        + (
            subjects.Check(
                subjects.LEVEL_PROJECT_AUTHORIZED,
                False,
                decision.code or subjects.CODE_FORBIDDEN_ROLE,
                decision.message or f"action={own_action} 的 Issue 角色条件不满足",
                # 拒绝审计细节与 0.5.4 兼容：`condition` 仍是 own_or_assignee
                # （消费方按它检索拒绝理由）；策略层的细分信息另挂在
                # policy_condition / decision.detail（policy_key / transition_key /
                # allowed_roles / role_key 等）。
                {
                    **decision.detail,
                    "action": own_action,
                    "condition": "own_or_assignee",
                    "policy_condition": "issue_role",
                    **({"role_key": decision.role_key} if decision.role_key else {}),
                },
            ),
        ),
    )
    return denied, ""


def _verify_role_or_own(
    credential: subjects.Credential | None,
    conn: sqlite3.Connection,
    *,
    now_ms: int,
    project_id: str,
    issue_id: str,
    role_action: str,
    own_action: str,
    account: subjects.Account | None = None,
    task_id: str = "",
    policy_effect: str = "",
    policy_to_status: str = "",
) -> tuple[subjects.Subject, str]:
    """角色门槛优先；角色不足时回落到 own/assignee 条件层（#265）。

    原动作（``task:update_status`` / ``issue:assign``）的判定**逐字不变**：
    通过就按原路径放行（maintainer 及以上权限、owner 天花板、授权都不动）。
    只有失败是「高档动作你不够格」（见 ``_OWN_FALLBACK_CODES``）时才走回落：
    ``own_action`` 再验一次主体（凭据 / 账号 / 归属 / 授权 / 角色 ``>= developer``），
    通过后由 :func:`shepherd.flow.authz.own_condition` 判业务条件（当前经办人或
    活跃 Task claim）。条件不过 ⇒ 拒，拒绝码仍是 ``forbidden_role``（403）。

    Returns:
        ``(subject, authz_action)`` —— 放行时 ``authz_action`` 标明是哪条动作
        授权的（写进审计 payload）；拒绝时 ``subject.verified`` 为 False，
        ``authz_action`` 为空串。
    """
    subject = _verify(
        credential, conn, now_ms=now_ms, project_id=project_id, action=role_action,
        account=account,
    )
    if subject.verified:
        return subject, role_action
    if subject.code not in _OWN_FALLBACK_CODES:
        return subject, ""
    own = _verify(
        credential, conn, now_ms=now_ms, project_id=project_id, action=own_action,
        account=account,
    )
    if not own.verified:
        return subject, ""
    # 0.8.1 · #506：按 ``ROLE_ORDER`` **层级**判（``>= developer``），不再要求「有效
    # 角色恰好是 developer」。原相等判断让「升角色」变成「丢权限」：maintainer /
    # owner 缺 opt-in 的 ``task:manage`` 授权时报 ``grant_missing``，本该在 own 通道
    # 里凭「当前经办人 / 活跃 claim」放行，却被原样打回。reporter（低于 developer）
    # 仍不得使用 own 通道 —— 不扩大权限。
    # ``own.project_role`` 是实际用于授权的那个身份的角色：``self`` ⇒ 智能体自己的，
    # ``owner`` ⇒ owner 的。
    if authz.ROLE_ORDER.get(str(own.project_role or ""), 0) < authz.ROLE_ORDER["developer"]:
        return subject, ""
    # 条件按**本次实际授权的那个身份**判：``self`` ⇒ 智能体自己；``owner`` ⇒
    # 它的责任主体（owner 模式下经办人 / claim 落在人身上，不落在智能体上）。
    condition_uid = own.uid
    if own.acting_as == grant_policy.ACTING_AS_OWNER and own.owner_uid:
        condition_uid = own.owner_uid
    if policy_effect:
        # 0.6.0 · #407 M1b：状态迁移的 Issue 角色条件改由**策略引擎**判（唯一判定面）；
        # 非状态迁移（assign / 标题 / append_task / cancel）仍走 authz.own_condition。
        return _apply_policy_condition(
            conn,
            own,
            own_action,
            issue_id=issue_id,
            condition_uid=condition_uid,
            effect=policy_effect,
            to_status=policy_to_status,
            now_ms=now_ms,
        )
    decision = authz.own_condition(
        condition_uid, project_id, own_action, issue_id=issue_id, conn=conn,
        now_ms=now_ms, task_id=task_id,
    )
    if not decision.allowed:
        denied = replace(
            own,
            checks=own.checks
            + (
                subjects.Check(
                    subjects.LEVEL_PROJECT_AUTHORIZED,
                    False,
                    decision.code,
                    f"action={own_action} condition denied: {decision.detail}",
                    {"action": own_action, "condition": "own_or_assignee"},
                ),
            ),
        )
        return denied, ""
    return own, own_action


def _emit(
    conn: sqlite3.Connection,
    action: str,
    resource_type: str,
    resource_id: str,
    *,
    subject: subjects.Subject,
    project_id: str = "",
    before_rev: int | None = None,
    after_rev: int | None = None,
    fence: int | None = None,
    payload: dict[str, Any] | None = None,
    request_id: str = "",
    idempotency_key: str = "",
    now_ms: int = 0,
) -> int | None:
    """成功命令的审计流水（``domain_events`` 只增；表缺失 ⇒ ``None``，不抛）。

    ``actor_uid`` 写 :attr:`Subject.audit_uid`（**真实操作者**，0.5.3 · #393）：人类
    所有者带 ``agent:<uid>`` 时 effective 身份是智能体、真实操作者是人，审计列永远记
    人；此时 payload 另带 ``effective_uid``，从一条事件就能还原「谁实际做的、以谁身份」。
    """
    body = dict(payload or {})
    if subject.delegated:
        body.setdefault("effective_uid", subject.uid)
    return events.append(
        events.DomainEvent(
            action=action,
            resource_type=resource_type,
            resource_id=resource_id,
            actor_uid=subject.audit_uid,
            actor_agent=subject.handle or subject.kind,
            on_behalf=subject.owner_uid,
            project_id=project_id,
            before_rev=before_rev,
            after_rev=after_rev,
            fence=fence,
            request_id=request_id,
            idempotency_key=idempotency_key,
            payload=body,
            occurred_at_ms=now_ms,
        ),
        conn=conn,
    )


def _idem_begin(
    conn: sqlite3.Connection,
    credential: subjects.Credential | None,
    command: str,
    body: dict[str, Any],
    key: str,
) -> tuple[str, CommandResult | None]:
    """幂等登记。返回 ``(要回写的 key, 立即返回的结果)``。

    - ``("", None)``：没有幂等键 / 表缺失（降级）⇒ 照常执行
    - ``(key, None)``：首次请求 ⇒ 执行完必须 :func:`_idem_finish`
    - ``(key, CommandResult)``：重放 / 冲突 ⇒ 直接返回，**不再写业务表**
    """
    key_s = str(key or "").strip()
    if not key_s:
        return "", None
    uid = credential.normalized_uid if isinstance(credential, subjects.Credential) else ""
    outcome = idempotency.begin(
        key_s,
        uid,
        "COMMAND",
        _IDEM_PATH.get(command, f"flow.commands.{command}"),
        idempotency.hash_body(body),
        conn=conn,
    )
    if outcome.proceed():
        return key_s, None
    if outcome.replayable():
        stored = outcome.response if isinstance(outcome.response, dict) else {}
        inner = stored.get("data")
        data = dict(inner) if isinstance(inner, dict) else dict(stored)
        status = int(outcome.status_code or stored.get("http_status") or 200)
        revision = stored.get("revision", data.get("revision"))
        return key_s, CommandResult(
            True,
            "",
            status,
            data,
            revision=revision if isinstance(revision, int) else None,
            replayed=True,
        )
    if outcome.degraded:
        # 幂等表缺失：不假装做过，也不阻断（接口层会在 023 装上后立刻恢复）
        return "", None
    return key_s, CommandResult(False, outcome.code, outcome.http_status, {"message": outcome.code})


def _idem_finish(
    conn: sqlite3.Connection,
    credential: subjects.Credential | None,
    key: str,
    result: CommandResult,
) -> None:
    if not key or not result.ok:
        return
    uid = credential.normalized_uid if isinstance(credential, subjects.Credential) else ""
    idempotency.finish(key, result.http_status or 200, result.to_dict(), subject_uid=uid, conn=conn)


def _idem_guard(
    conn: sqlite3.Connection,
    credential: subjects.Credential | None,
    command: str,
    body: dict[str, Any],
    key: str,
) -> tuple[str, CommandResult | None, Callable[[CommandResult], CommandResult]]:
    """幂等登记 + 「失败即释放占位」闭包 ⇒ ``(idem_key, early_result, fail)``。

    - 首次请求：``(key, None, fail)``。之后任一校验失败都写 ``return fail(结果)`` ——
      ``fail`` 先 :func:`_idem_abort` 删掉 ``status_code=0`` 占位再原样返回结果，客户端
      用同一个 key 重试会重新得到同样的判定（而不是 ``idempotency_in_progress``）；
    - 重放 / 冲突：``(key, CommandResult, fail)`` —— 调用方 ``if early is not None:
      return early`` 直接收工，不再写业务表；此时 ``fail`` 是恒等函数（不会被调用）。

    ``idem_key`` 仍与 :func:`_idem_finish` 配对（成功落库后回写响应）。
    """
    idem, early = _idem_begin(conn, credential, command, body, key)
    if early is not None:
        return idem, early, lambda result: result

    def fail(result: CommandResult) -> CommandResult:
        _idem_abort(conn, credential, idem)
        return result

    return idem, None, fail


# ══════════════════════════════════════════════════════════════════════════
# ① create_issue
# ══════════════════════════════════════════════════════════════════════════

_MAX_PHASES = 50
_MAX_TASKS_PER_PHASE = 200

#: Issue 标题长度上限（**字符**，``strip()`` 之后计数）。
#: ``create_issue`` 与 :func:`update_issue` 必须**同一口径** —— 两处各写一个数字，
#: 迟早出现「创建能过、编辑不能过」（或反之），而这种差异只会表现为用户投诉。
#: 常量本身住在 :mod:`shepherd.flow.issues`（Issue 领域词汇），工具 / 触发源同源引用。
TITLE_MAX = issue_store.TITLE_MAX

#: 当前支持的汇合口径：``all`` = 全部入边完成才解锁。
#: （``any``/``quorum`` 留给后续；**不静默接受**不认识的取值。）
_SUPPORTED_JOIN_POLICIES = ("all",)


def _ref_list(raw: Any) -> list[str]:
    """``depends_on`` 入参 ⇒ 字符串数组（单值也接受；非数组由调用方报错）。"""
    if raw is None:
        return []
    if isinstance(raw, (str, int)):
        raw = [raw]
    if not isinstance(raw, list):
        return [str(raw).strip()]
    return [str(item).strip() for item in raw if str(item if item is not None else "").strip()]


def _has_cycle(node_count: int, prerequisites: list[list[int]]) -> bool:
    """``prerequisites[i]`` 是 i 的前置集合；返回是否存在环（DFS 三色）。"""
    color = [0] * node_count  # 0 未访问 / 1 在栈上 / 2 完成

    def visit(node: int) -> bool:
        color[node] = 1
        for prev in prerequisites[node]:
            if color[prev] == 1:
                return True
            if color[prev] == 0 and visit(prev):
                return True
        color[node] = 2
        return False

    return any(color[node] == 0 and visit(node) for node in range(node_count))


def _normalize_phases(raw: Any) -> tuple[list[dict[str, Any]], str]:
    """校验并规整「一次建 Issue + Phase/Task」的嵌套入参.

    返回 ``(规整后的 phases, 错误文案)``；错误文案非空时 phases 不可用。
    只接受对象数组，避免把任意 JSON 塞进数据库。

    036 · 阶段 3 起多认四个阶段字段（老调用零影响）:

    - ``key`` —— 阶段引用名（不填 = 位置序号）
    - ``depends_on`` —— 前置阶段（key / 序号 / 标题；**必须无环**，只表达初始偏序）
    - ``parallel_group`` —— 并行批次（展示用，**不参与解锁**）
    - ``join_policy`` —— 汇合口径（当前只有 ``all``）

    任务级依赖写在 ``tasks[].depends_on``（``tasks`` 也接受 ``task_templates`` 别名）：
    裸引用 = 同阶段内的 key / 序号 / 标题；``<阶段>.<任务>`` = 跨阶段引用。
    """
    if raw is None:
        return [], ""
    if not isinstance(raw, list):
        return [], "phases 必须是数组"
    if len(raw) > _MAX_PHASES:
        return [], f"phases 最多 {_MAX_PHASES} 个"
    out: list[dict[str, Any]] = []
    seen_keys: set[str] = set()
    for index, item in enumerate(raw, start=1):
        if not isinstance(item, dict):
            return [], f"phases[{index}] 必须是对象"
        title = str(item.get("title") or "").strip()
        if not title:
            return [], f"phases[{index}].title 必填"
        key = str(item.get("key") or "").strip()
        if key:
            if key in seen_keys:
                return [], f"phases[{index}].key 重复：{key}"
            seen_keys.add(key)
        join_policy = str(item.get("join_policy") or "all").strip().lower() or "all"
        if join_policy not in _SUPPORTED_JOIN_POLICIES:
            return [], (
                f"phases[{index}].join_policy 目前只支持 "
                f"{'/'.join(_SUPPORTED_JOIN_POLICIES)}"
            )
        raw_deps = item.get("depends_on")
        if raw_deps is not None and not isinstance(raw_deps, (list, str, int)):
            return [], f"phases[{index}].depends_on 必须是数组"
        tasks_raw = item.get("tasks")
        if tasks_raw is None:
            tasks_raw = item.get("task_templates") or []
        if not isinstance(tasks_raw, list):
            return [], f"phases[{index}].tasks 必须是数组"
        if len(tasks_raw) > _MAX_TASKS_PER_PHASE:
            return [], f"phases[{index}].tasks 最多 {_MAX_TASKS_PER_PHASE} 个"
        tasks: list[dict[str, Any]] = []
        seen_task_keys: set[str] = set()
        for task_index, task in enumerate(tasks_raw, start=1):
            if not isinstance(task, dict):
                return [], f"phases[{index}].tasks[{task_index}] 必须是对象"
            task_title = str(task.get("title") or "").strip()
            if not task_title:
                return [], f"phases[{index}].tasks[{task_index}].title 必填"
            task_key = str(task.get("key") or "").strip()
            if task_key:
                if task_key in seen_task_keys:
                    return [], f"phases[{index}].tasks[{task_index}].key 重复：{task_key}"
                seen_task_keys.add(task_key)
            task_deps = task.get("depends_on")
            if task_deps is not None and not isinstance(task_deps, (list, str, int)):
                return [], f"phases[{index}].tasks[{task_index}].depends_on 必须是数组"
            tasks.append(
                {
                    "key": task_key,
                    "title": task_title,
                    "assignee": str(task.get("assignee") or "").strip(),
                    # 0.6.0 · #407 M2：Task 角色（可选的显式指定；缺省走 flow 声明 / handler）
                    "role_key": str(task.get("role_key") or "").strip(),
                    "_depends_on": _ref_list(task_deps),
                }
            )
        out.append(
            {
                "key": key,
                "title": title,
                "parallel_group": str(item.get("parallel_group") or "").strip(),
                "join_policy": join_policy,
                "tasks": tasks,
                "_depends_on": _ref_list(raw_deps),
            }
        )

    # ── 阶段引用解析（key 优先，其次位置序号，最后标题）──────────────────
    phase_refs: dict[str, int] = {}
    for pos, phase in enumerate(out):
        if phase["key"]:
            phase_refs[phase["key"]] = pos
    for pos in range(len(out)):
        phase_refs.setdefault(str(pos + 1), pos)
    for pos, phase in enumerate(out):
        phase_refs.setdefault(phase["title"], pos)

    for pos, phase in enumerate(out):
        deps: list[int] = []
        for ref in phase.pop("_depends_on"):
            target = phase_refs.get(ref)
            if target is None:
                return [], f"phases[{pos + 1}].depends_on 引用未知阶段：{ref}"
            if target == pos:
                return [], f"phases[{pos + 1}].depends_on 不能依赖自己"
            if target not in deps:
                deps.append(target)
        phase["depends_on_index"] = deps

    if _has_cycle(len(out), [phase["depends_on_index"] for phase in out]):
        return [], "phases.depends_on 成环（初始偏序必须无环；返工用 rework_to，不走 depends_on）"

    # ── 任务引用解析（裸引用 = 同阶段；``<阶段>.<任务>`` = 跨阶段）──────────
    task_refs: list[dict[str, int]] = []
    for phase in out:
        refs: dict[str, int] = {}
        for tpos, task in enumerate(phase["tasks"]):
            if task["key"]:
                refs[task["key"]] = tpos
        for tpos in range(len(phase["tasks"])):
            refs.setdefault(str(tpos + 1), tpos)
        for tpos, task in enumerate(phase["tasks"]):
            refs.setdefault(task["title"], tpos)
        task_refs.append(refs)

    for pos, phase in enumerate(out):
        for tpos, task in enumerate(phase["tasks"]):
            task_deps: list[list[int]] = []
            for ref in task.pop("_depends_on"):
                if "." in ref:
                    phase_ref, _, task_ref = ref.partition(".")
                    target_phase = phase_refs.get(phase_ref.strip())
                    if target_phase is None:
                        return [], (
                            f"phases[{pos + 1}].tasks[{tpos + 1}].depends_on "
                            f"引用未知阶段：{phase_ref.strip()}"
                        )
                    target_task = task_refs[target_phase].get(task_ref.strip())
                else:
                    target_phase = pos
                    target_task = task_refs[pos].get(ref)
                if target_task is None:
                    return [], (
                        f"phases[{pos + 1}].tasks[{tpos + 1}].depends_on 引用未知任务：{ref}"
                    )
                if [target_phase, target_task] == [pos, tpos]:
                    return [], f"phases[{pos + 1}].tasks[{tpos + 1}].depends_on 不能依赖自己"
                if [target_phase, target_task] not in task_deps:
                    task_deps.append([target_phase, target_task])
            task["depends_on_index"] = task_deps
    return out, ""


#: 0.7.3 · #268：父工作项重挂 —— 祖先链回溯的步数上限（脏数据也不会把请求挂死）。
_PARENT_CHAIN_MAX_HOPS = 64


def _resolve_parent_issue(
    conn: sqlite3.Connection,
    parent_ref: str,
    *,
    project_id: str,
    self_id: str = "",
) -> tuple[str, CommandResult | None]:
    """``parent_issue_id`` 入参的**唯一**校验点（创建与改挂共用同一段判据；0.7.3 · #268）。

    返回 ``(规范化的父项内部 id, 失败结果)``；失败结果非空时调用方直接 ``return`` 它。

    ``self_id`` 空 = 创建路径（新单还没有 id）；非空 = 编辑路径，额外把「明显非法关系」
    挡在这里：

    1. 引用不存在 / 已软删 ⇒ 400 ``invalid_argument``（``reason=parent_issue_id_not_found``）
       —— 文案与创建逐字一致（``issue_ref_missing_detail``）；
    2. 父项不属于同一个项目 ⇒ 400（``parent_issue_id_other_project``）；
    3. 父项就是自己 ⇒ 400（``parent_issue_id_self``）；
    4. 父项的祖先链回到自己 ⇒ 400（``parent_issue_id_cycle``）—— 现有模型只有
       ``issues.parent_issue_id`` 一列（没有子表、没有树约束），环一旦写进去祖先链
       就是死循环；回溯带 ``seen`` 与步数上限，脏环只当「不是祖先」，不挂死请求。

    创建路径为什么没有第 3 / 4 条：新单还没有 id，``parent_issue_id`` 只能指向已存在的
    别人 —— 同一条判据在编辑路径才需要（#268 之前没有改挂出口，所以也没有这个需求）。
    """
    row, outcome = flow_db.resolve_issue_ref(conn, parent_ref, alive_only=True)
    if row is None:
        return "", _fail(
            CODE_INVALID_ARGUMENT,
            "parent_issue_id 不存在：" + flow_db.issue_ref_missing_detail(parent_ref, outcome),
            field="parent_issue_id",
            reason="parent_issue_id_not_found",
        )
    if str(row["project_id"] or "") != project_id:
        return "", _fail(
            CODE_INVALID_ARGUMENT,
            "parent_issue_id 必须属于同一项目",
            field="parent_issue_id",
            reason="parent_issue_id_other_project",
        )
    parent_id = str(row["id"] or "")
    if not self_id:
        return parent_id, None
    if parent_id == self_id:
        return "", _fail(
            CODE_INVALID_ARGUMENT,
            "parent_issue_id 不能指向 Issue 自己",
            field="parent_issue_id",
            reason="parent_issue_id_self",
        )
    seen: set[str] = {self_id, parent_id}
    cursor_id = parent_id
    hops = 0
    while hops < _PARENT_CHAIN_MAX_HOPS:
        ancestor = conn.execute(
            "SELECT parent_issue_id FROM issues WHERE id = ?", (cursor_id,)
        ).fetchone()
        if ancestor is None:
            break
        next_id = str(ancestor["parent_issue_id"] or "").strip()
        if next_id == self_id:
            return "", _fail(
                CODE_INVALID_ARGUMENT,
                f"parent_issue_id 会形成环：{parent_id} 是当前 Issue 的后代（祖先链回到自己）",
                field="parent_issue_id",
                reason="parent_issue_id_cycle",
            )
        if not next_id or next_id in seen:
            # 到顶层，或撞上存量脏环（不在本次编辑的责任内）⇒ 本次写法不成环。
            break
        seen.add(next_id)
        cursor_id = next_id
        hops += 1
    return parent_id, None


def create_issue(
    credential: subjects.Credential | None,
    *,
    project_id: str,
    title: str,
    content: str = "",
    assignee: str = "",
    story_owner: str = "",
    flow: str = "",
    source_type: str = "",
    source_ref: str = "",
    type: str = "story",
    parent_issue_id: str = "",
    phases: Any = None,
    verifier_uid: str = "",
    reviewer_uid: str = "",
    qa_uid: str = "",
    business_line_key: str = "",
    roles: Any = None,
    custom_fields: Any = None,
    request_id: str = "",
    idempotency_key: str = "",
    conn: sqlite3.Connection | None = None,
    path: str | None = None,
    now_ms: int | None = None,
) -> CommandResult:
    """建 Issue 并绑项目（``issue:create`` = reporter）。

    项目必填。可选 ``parent_issue_id`` 挂父工作项（同项目）；可选 ``phases``
    在同一事务内建好 Phase/Task，任一步失败整笔回滚。

    ``verifier_uid`` / ``reviewer_uid`` / ``qa_uid``（0.4.0 · #261）：创建时
    顺手落 Issue 级责任槽位（完成确认人 / Review 判定人 / QA 判定人）。三者
    空串 = 暂不指定；给了就要求调用方是项目管理员（``maintainer`` 及以上，
    与 ``issue:assign`` 同一档），且目标必须是本项目成员。

    ``business_line_key``（0.4.0 · 卡 8 / #267）：Issue 的业务线分类（**单值**）。
    定义仍跨项目复用（仓库 YAML 分层，按 key 引用，定义上不加 project_id）⇒ 这里只
    校验「key 已定义」（未知 key ⇒ 400 ``invalid_argument`` / ``details.reason=
    unknown_business_line``，不静默当未分类）并落 ``business_line_key`` + 绑定那一刻的
    ``business_line_digest``（定义摘要快照，审计用）。

    🔴 骨架**只做默认**：显式 ``flow`` 优先；没给 ``flow`` 而给了业务线 ⇒ 用该业务线的
    ``skeleton``（流程技能名）当默认 flow（``flow_source`` 仍如实记机械来源）。最终落到
    Issue 的主 Flow 绑定快照才是**实例** —— 业务线定义事后怎么改都不追溯这条 Issue。
    """
    title_s = str(title or "").strip()
    project_s = str(project_id or "").strip()
    if not project_s or not title_s:
        return _fail(CODE_INVALID_ARGUMENT, "project_id 与 title 必填")
    # 长度上限与 PATCH **同一口径**（``TITLE_MAX``）：两个入口各写一个数字，
    # 迟早出现「建得进、改不进」。超限不截断（静默吞掉用户的字比报错更坏）。
    if len(title_s) > TITLE_MAX:
        return _fail(
            CODE_INVALID_ARGUMENT,
            f"title 超过 {TITLE_MAX} 字符（收到 {len(title_s)}）",
            reason="title_too_long",
            max_length=TITLE_MAX,
        )
    type_s = str(type or "story").strip().lower()
    if type_s not in ("story", "bug"):
        return _fail(CODE_INVALID_ARGUMENT, "type 只能是 story 或 bug")
    parent_s = str(parent_issue_id or "").strip()
    verifier_s = str(verifier_uid or "").strip()
    reviewer_s = str(reviewer_uid or "").strip()
    qa_s = str(qa_uid or "").strip()
    phase_specs, phase_error = _normalize_phases(phases)
    if phase_error:
        return _fail(CODE_INVALID_ARGUMENT, phase_error)
    # 0.4.0 · 卡 8 / #267：业务线分类 —— 只认**已定义**的 key（定义跨项目复用，仓库 YAML
    # 分层）；未知 key 显式 400，不静默当「未分类」（静默丢信息比报错更坏）。
    branch_key = str(business_line_key or "").strip()
    branch_digest = ""
    branch_line = None
    if branch_key:
        try:
            branch_line = business_line_store.load_definition(branch_key)
        except business_line_store.BusinessLineError as exc:
            return _fail(
                CODE_INVALID_ARGUMENT,
                str(exc),
                reason="unknown_business_line",
                field="business_line_key",
            )
        branch_digest = business_line_store.definition_digest(branch_line)
    now = _now(now_ms)
    flow_s = str(flow or "").strip() or (branch_line.skeleton if branch_line else "")
    #: 兼容投影的取值：有 flow ⇒ ``bound``（与 trigger/工具层同一口径），否则留空。
    flow_status_s = "bound" if flow_s else ""
    body = {
        "project_id": project_s,
        "title": title_s,
        "content": content,
        "assignee": assignee,
        "story_owner": story_owner,
        "flow": flow_s,
        "type": type_s,
        "parent_issue_id": parent_s,
        "phases": phase_specs,
        "verifier_uid": verifier_s,
        "reviewer_uid": reviewer_s,
        "qa_uid": qa_s,
        "business_line_key": branch_key,
        "roles": roles,
        # 0.7.1 · #260 M3：自定义字段初始值（同一事务；进幂等摘要，改值等于不同请求）
        "custom_fields": custom_fields,
    }
    # 事务里**不做**迁移（补列/回填自成事务）⇒ 先按**本次要写的那个库**自愈
    # （``path`` 可能是 App 显式指定的库，不是模块默认库）。
    # 037：``completion_policy`` 也是这类列 —— 传不传 flow 都要写它，所以自愈
    # **不以 flow 为条件**（老库上否则会炸 no such column）。
    flow_db.ensure_schema(path)
    try:
        with _transaction(conn, path=path) as conn:
            broken = _precondition(conn, "create_issue")
            if broken is not None:
                return broken
            subject = _verify(credential, conn, now_ms=now, project_id=project_s, action="issue:create")
            if not subject.verified:
                return _from_subject(subject)
            if not _project_exists(conn, project_s):
                return _fail(CODE_PROJECT_NOT_FOUND, f"project={project_s}")
            # 0.6.0 · #407 M1c：显式 Issue 角色（``roles`` 映射）优先于角色预设；
            # 只认现存角色，人员必须是本项目成员（最低 developer）。
            explicit_roles: dict[str, str] = {}
            if roles is not None:
                if not isinstance(roles, dict):
                    return _fail(
                        CODE_INVALID_WORKFLOW_CONFIG,
                        "roles 必须是 {role_key: uid} 对象",
                        reason="invalid_roles",
                    )
                for raw_role, raw_uid in roles.items():
                    role_key = str(raw_role or "").strip().lower()
                    if not workflow_config.role_exists(conn, role_key):
                        return _fail(
                            CODE_INVALID_WORKFLOW_CONFIG,
                            f"未知角色：{role_key!r}",
                            reason="unknown_role",
                            role_key=role_key,
                        )
                    # 0.6.0 · #419：项目选择 / 业务线适用范围过滤 —— 未选中的角色不得新分配。
                    state = role_selection.role_state(
                        conn, project_s, role_key, business_line_key=branch_key
                    )
                    if state is None or not state["available"]:
                        reason = (
                            state["reason"]
                            if state is not None
                            else role_selection.REASON_UNKNOWN_ROLE
                        )
                        return _fail(
                            CODE_ROLE_NOT_SELECTED_IN_PROJECT,
                            f"角色 {role_key!r} 在项目 {project_s} 不可用（{reason}）",
                            reason=reason,
                            project_id=project_s,
                            role_key=role_key,
                            business_line_key=branch_key,
                        )
                    target_uid_raw = str(raw_uid or "").strip()
                    if not target_uid_raw:
                        continue  # 空值 = 不指定（交给预设兜底）
                    resolution = subjects.resolve_identity(target_uid_raw, conn=conn)
                    if not resolution.ok:
                        return _fail(
                            resolution.code,
                            resolution.detail or f"无法解析角色人员：{target_uid_raw}",
                            role_key=role_key,
                        )
                    if authz.role_of(resolution.uid, project_s, conn=conn) is None:
                        return _fail(
                            CODE_INVALID_WORKFLOW_CONFIG,
                            f"角色人员不是项目成员：{resolution.uid}",
                            reason="role_member_required",
                            role_key=role_key,
                        )
                    explicit_roles[role_key] = resolution.uid
            # 0.6.0 · #407 M1c：策略解析（issue_type × business_line_key → 全局策略；
            # 没有绑定 ⇒ 内置 default）。解析结果落在 Issue 上，之后分类变化**不**
            # 静默换策略（换策略要显式 rebind）。
            policy_key_s = _resolve_issue_policy_key(conn, project_s, type_s, branch_key)
            # 0.4.0 · #261：Issue 级责任槽位（完成确认人 / 门禁判定人）在创建时
            # 也能落库。权限与 ``issue:assign`` 同档（maintainer），目标必须是成员。
            role_targets: dict[str, str] = {}
            if verifier_s or reviewer_s or qa_s:
                if not authz.has_role(subject.uid, project_s, "maintainer", conn=conn):
                    return _fail(
                        subjects.CODE_FORBIDDEN_ROLE,
                        "设置完成确认人 / 门禁判定人需要项目管理员（maintainer / owner）",
                        failed_level=subjects.LEVEL_PROJECT_AUTHORIZED,
                        project_id=project_s,
                    )
                for field, raw in (
                    ("verifier_uid", verifier_s),
                    ("reviewer_uid", reviewer_s),
                    ("qa_uid", qa_s),
                ):
                    if not raw:
                        continue
                    resolution = subjects.resolve_identity(raw, conn=conn)
                    if not resolution.ok:
                        return _fail(
                            resolution.code,
                            resolution.detail or f"无法解析责任槽位身份：{raw}",
                            field=field,
                        )
                    if authz.role_of(resolution.uid, project_s, conn=conn) is None:
                        return _fail(
                            CODE_INVALID_ARGUMENT,
                            f"目标不是项目成员：{resolution.uid}（先 grant 再指定）",
                            field=field,
                            project_id=project_s,
                        )
                    role_targets[field] = resolution.uid
            # 🔴 完成策略快照与 Issue **同一事务**读同一行项目：判定读与写入不能跨
            #    事务（提交后模式被人 PATCH 走，就会落出一个「快照 ≠ 创建时事实」的行）。
            operating_mode_s = _project_operating_mode(conn, project_s)
            completion_policy_s = lifecycle_policy.resolve_completion_policy(operating_mode_s)
            # 052（0.4.0 · #246/#283）task_required（默认 ON）：新 Issue 至少要有一个 Task。
            # 存量零 Task Issue 不追溯（这里只拦新建）；「补齐」走后续追加 Task 的入口。
            if _project_task_required(conn, project_s) and not any(
                phase["tasks"] for phase in phase_specs
            ):
                return _fail(
                    CODE_INVALID_ARGUMENT,
                    "该项目要求新 Issue 至少包含一个 Task（task_required）：请用 phases 提供 Phase/Task",
                    reason="task_required",
                )
            key, early = _idem_begin(conn, credential, "create_issue", body, idempotency_key)
            if early is not None:
                return early

            # 0.6.0 · #407 M2：Task 角色（显式 > flow 模板 > handler）+ 角色预设带入
            # assignee（显式 assignee 优先；预设人员非成员 ⇒ 失败）。**在写任何业务行
            # 之前**把全部 Task 解析完：失败就干净返回 400，不留半成品 Issue。
            task_assignments: dict[tuple[int, int], tuple[str, str]] = {}
            for p_index, phase in enumerate(phase_specs, start=1):
                for t_index, task in enumerate(phase["tasks"], start=1):
                    try:
                        task_assignments[(p_index, t_index)] = task_roles.resolve_task_assignment(
                            conn,
                            project_s,
                            explicit_role_key=task.get("role_key", ""),
                            explicit_assignee=task["assignee"] or str(assignee or ""),
                            flow_name=flow_s,
                            business_line_key=branch_key,
                        )
                    except task_roles.TaskRoleError as exc:
                        return _fail(exc.code, exc.message, **exc.detail)

            if parent_s:
                parent_id, parent_error = _resolve_parent_issue(
                    conn, parent_s, project_id=project_s
                )
                if parent_error is not None:
                    return parent_error
                parent_s = parent_id

            story_id = f"story-{uuid.uuid4().hex[:8]}"
            owner_s = str(story_owner or "").strip() or subject.uid
            conn.execute(
                "INSERT INTO issues "
                "(id, title, content, status, assignee, user_id, source_type, source_ref,"
                " created_by_incarnation, owner, reply_channel, flow, flow_status,"
                " created_at, updated_at, revision, project_id, type, parent_issue_id,"
                " completion_policy, verifier_uid, reviewer_uid, qa_uid,"
                " business_line_key, business_line_digest) "
                "VALUES (?, ?, ?, 'open', ?, ?, ?, ?, '', ?, 'api', ?, ?,"
                " datetime('now', 'localtime'), datetime('now', 'localtime'), 0, ?, ?, ?, ?, ?, ?, ?,"
                " ?, ?)",
                (
                    story_id,
                    title_s,
                    str(content or ""),
                    str(assignee or ""),
                    subject.uid,
                    str(source_type or ""),
                    str(source_ref or ""),
                    owner_s,
                    flow_s,
                    flow_status_s,
                    project_s,
                    type_s,
                    parent_s,
                    completion_policy_s,
                    role_targets.get("verifier_uid", ""),
                    role_targets.get("reviewer_uid", ""),
                    role_targets.get("qa_uid", ""),
                    branch_key,
                    branch_digest,
                ),
            )
            issue_key = issue_store.assign_issue_key(conn, story_id, project_s)

            # 0.6.0 · #407 M1b：Issue 角色双写（``issue_roles`` 是读面优先源，旧列保留）
            status_policy.sync_created_issue_roles(
                conn,
                story_id,
                assignee=str(assignee or ""),
                owner=owner_s,
                reviewer=role_targets.get("reviewer_uid", ""),
                qa=role_targets.get("qa_uid", ""),
                assigned_by=subject.uid,
                assigned_at_ms=now,
            )
            if "workflow_policy_key" in guard.table_columns(conn, "issues"):
                conn.execute(
                    "UPDATE issues SET workflow_policy_key = ? WHERE id = ?",
                    (policy_key_s, story_id),
                )
            applied_roles: dict[str, str] = {}
            if guard.has_table(conn, "workflow_role_presets"):
                applied_roles = _apply_issue_role_presets(
                    conn,
                    story_id,
                    project_s,
                    policy_key=policy_key_s,
                    business_line_key=branch_key,
                    explicit=explicit_roles,
                    assigned_by=subject.uid,
                    now_ms=now,
                )

            # 🔴 主绑定与 Issue **同一事务**（036 · 阶段 2）：传了 flow 就必须恰好一条
            # ``primary`` 绑定。任一步失败 ⇒ 整笔 ROLLBACK（_transaction 负责），
            # 绝不留下「有 issues.flow 但没有主绑定」的半成品。
            primary_binding: dict[str, Any] | None = None
            if flow_s:
                # 骨架只做**默认**：显式给了 flow ⇒ 那条就是「创建时显式指定」；没给而
                # 用业务线 skeleton 当默认时，来源如实写「业务线骨架默认」（别冒充人类指定）。
                flow_reason = (
                    "Issue 创建时显式指定流程 · flow given at issue creation"
                    if str(flow or "").strip()
                    else f"业务线 {branch_key} 骨架作为默认流程 · business-line skeleton default"
                )
                primary_binding = flow_db.record_flow_binding(
                    story_id,
                    flow_s,
                    bound_by=subject.uid or "",
                    reason=flow_reason,
                    source="api",
                    binding_role=flow_db.FLOW_BINDING_PRIMARY,
                    scope_kind=flow_db.FLOW_BINDING_SCOPE_ISSUE,
                    scope_id=story_id,
                    origin=flow_db.FLOW_BINDING_ORIGIN_NATIVE,
                    conn=conn,
                )

            phase_results: list[dict[str, Any]] = []
            task_results: list[dict[str, Any]] = []
            phase_ids: list[str] = []
            #: ``(phase 下标, task 下标) → task_id``：任务级依赖的解析结果（先建后连）。
            task_ids: dict[tuple[int, int], str] = {}
            #: 同上，指向返回体里的 task 行（依赖落地后回填 ``depends_on``）。
            task_rows: dict[tuple[int, int], dict[str, Any]] = {}
            for phase_index, phase in enumerate(phase_specs, start=1):
                phase_id = f"phase-{uuid.uuid4().hex[:8]}"
                conn.execute(
                    "INSERT INTO flow_phases"
                    " (id, issue_id, title, sequence, parallel_group, join_policy) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        phase_id,
                        story_id,
                        phase["title"],
                        phase_index,
                        phase["parallel_group"],
                        phase["join_policy"],
                    ),
                )
                phase_ids.append(phase_id)
                phase_tasks: list[dict[str, Any]] = []
                for task_index, task in enumerate(phase["tasks"], start=1):
                    task_id = f"task-{uuid.uuid4().hex[:8]}"
                    # 0.6.0 · #407 M2：角色 + 负责人（显式 assignee > 角色预设）已在校验阶段解析好
                    task_role_key, task_assignee = task_assignments[(phase_index, task_index)]
                    # 052（0.4.0 · #246/#283）：建 Task 的同事务取号（失败随整笔回滚不占号）；
                    # 项目 task_key_mode=off 时只不发号（不建 sequence 行），仍照常建 Task。
                    task_key = task_key_store.allocate_task_key(conn, project_s)
                    conn.execute(
                        "INSERT INTO flow_tasks "
                        "(id, phase_id, issue_id, title, sequence, assignee, task_key, project_id,"
                        " role_key) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (
                            task_id,
                            phase_id,
                            story_id,
                            task["title"],
                            task_index,
                            task_assignee,
                            task_key or None,
                            project_s,
                            task_role_key,
                        ),
                    )
                    task_ids[(phase_index - 1, task_index - 1)] = task_id
                    task_row = {
                        "task_id": task_id,
                        "id": task_id,
                        "phase_id": phase_id,
                        "title": task["title"],
                        "sequence": task_index,
                        "status": "open",
                        "assignee": task_assignee,
                        "role_key": task_role_key,
                        "task_key": task_key,
                        "depends_on": [],
                    }
                    task_results.append(task_row)
                    task_rows[(phase_index - 1, task_index - 1)] = task_row
                    phase_tasks.append(task_row)
                phase_results.append(
                    {
                        "phase_id": phase_id,
                        "id": phase_id,
                        "title": phase["title"],
                        "sequence": phase_index,
                        "status": "open",
                        "parallel_group": phase["parallel_group"],
                        "join_policy": phase["join_policy"],
                        "depends_on": [phase_ids[i] for i in phase["depends_on_index"]],
                        "tasks": phase_tasks,
                    }
                )

            # ── 阶段图落库（036 · 阶段 3）：先建结构，再连边 ──────────────
            # 结构建完才写边：边表两端都有外键，先写边会拿不到 phase id。
            # 校验已在 ``_normalize_phases`` 里做完（引用/自环/成环），这里只落库。
            for phase_index, phase in enumerate(phase_specs):
                for source_index in phase["depends_on_index"]:
                    flow_db.phase_graph.record_edge(
                        conn,
                        story_id,
                        phase_ids[source_index],
                        phase_ids[phase_index],
                        edge_kind=flow_db.phase_graph.EDGE_DEPENDS_ON,
                        now_ms=now,
                    )
                for task_index, task in enumerate(phase["tasks"]):
                    dep_ids = [
                        task_ids[(tp, tt)] for tp, tt in task["depends_on_index"]
                    ]
                    if not dep_ids:
                        continue
                    task_rows[(phase_index, task_index)]["depends_on"] = dep_ids
                    flow_db.phase_graph.record_task_dependencies(
                        conn, task_ids[(phase_index, task_index)], dep_ids, now_ms=now
                    )

            _emit(
                conn,
                "story.created",
                "issue",
                story_id,
                subject=subject,
                project_id=project_s,
                after_rev=0,
                payload={
                    "title": title_s,
                    "flow": str(flow or ""),
                    "parent_issue_id": parent_s,
                    # 0.4.0 · 卡 8 / #267：业务线分类（空串 = 未分类，照写 —— 事件里「有没有
                    # 归类」本身就是审计事实，不靠缺键去猜）
                    "business_line_key": branch_key,
                },
                request_id=request_id,
                idempotency_key=idempotency_key,
                now_ms=now,
            )
            for slot in ("verifier_uid", "reviewer_uid", "qa_uid"):
                slot_uid = role_targets.get(slot, "")
                if not slot_uid:
                    continue
                _emit(
                    conn,
                    "issue.role_assigned",
                    "issue",
                    story_id,
                    subject=subject,
                    project_id=project_s,
                    after_rev=0,
                    payload={
                        "role": slot[: -len("_uid")],
                        "from_uid": "",
                        "to_uid": slot_uid,
                        "actor": subject.uid,
                    },
                    request_id=request_id,
                    idempotency_key=idempotency_key,
                    now_ms=now,
                )
            # 0.7.1 · #260 M3 · 自定义字段：显式 ``custom_fields`` + 默认值 + ``required_at=create``
            # 守卫，全部在**同一事务**（失败整笔回滚、不留半成品 Issue）。
            created_fields, field_error = _create_field_values(
                conn,
                subject=subject,
                entity={
                    "entity_type": "issue",
                    "id": story_id,
                    "project_id": project_s,
                    "owner": owner_s,
                    "assignee": str(assignee or ""),
                },
                custom_fields=custom_fields,
                now=now,
                request_id=request_id,
                idempotency_key=idempotency_key,
            )
            if field_error is not None:
                _idem_abort(conn, credential, key)
                # 已写入 Issue 行 ⇒ 必须抛 _Rollback 走事务回滚（return 会 COMMIT）。
                raise _Rollback(field_error)
            result = CommandResult(
                True,
                "",
                201,
                {
                    "issue_id": story_id,
                    "story_id": story_id,  # 兼容旧字段（deprecated）
                    "issue_key": issue_key,
                    "project_id": project_s,
                    "title": title_s,
                    # 与写入一致地回显正文（#251：写进去的 content 必须读得出来）。
                    # 取的是真正落库的那个值 ``str(content or "")``，不是入参原样。
                    "content": str(content or ""),
                    "status": "open",
                    "story_owner": owner_s,
                    "type": type_s,
                    "parent_issue_id": parent_s,
                    "flow": flow_s,
                    "flow_status": flow_status_s,
                    # 037：创建时解析出的完成策略快照（之后不随项目模式变化）
                    "completion_policy": completion_policy_s,
                    # 0.4.0 · #261：完成确认人 / 门禁判定人槽位（空串 = 未指定）
                    "verifier_uid": role_targets.get("verifier_uid", ""),
                    "reviewer_uid": role_targets.get("reviewer_uid", ""),
                    "qa_uid": role_targets.get("qa_uid", ""),
                    # 0.4.0 · 卡 8 / #267：业务线分类 + 绑定时刻定义摘要（空串 = 未分类）
                    "business_line_key": branch_key,
                    "business_line_digest": branch_digest,
                    # 0.6.0 · #407 M1c：创建时解析出的工作流策略 + 落库的 Issue 角色
                    "workflow_policy_key": policy_key_s,
                    "roles": applied_roles,
                    "primary_flow": (
                        {
                            "binding_id": primary_binding.get("binding_id"),
                            "flow": primary_binding.get("flow"),
                            "binding_role": primary_binding.get("binding_role"),
                            "scope_kind": primary_binding.get("scope_kind"),
                            "scope_id": primary_binding.get("scope_id"),
                            "state": primary_binding.get("state"),
                            "origin": primary_binding.get("origin"),
                        }
                        if primary_binding
                        else None
                    ),
                    "phases": phase_results,
                    "tasks": task_results,
                    "fields": created_fields,
                    "revision": 0,
                },
                revision=0,
            )
            _idem_finish(conn, credential, key, result)
            # 文件 IO **不进事务**：项目家等 with 退出（COMMIT）之后才落盘（见下）
            created = result
    except flow_db.FlowBindingError as exc:
        # 绑定模型拒绝（作用域非法 / 唯一性冲突）：事务已 ROLLBACK，Issue 未落库。
        return _fail(exc.code, str(exc), **exc.detail)
    except _Rollback as exc:
        # 已写入业务行后的拒绝（``required_at`` 守卫等）：事务已 ROLLBACK，结果照带。
        return exc.result
    except flow_db.FlowPhaseGraphError as exc:
        # 阶段图拒绝（引用非法 / depends_on 成环）：整笔回滚，不留半个阶段树。
        return _fail(exc.code, str(exc), **exc.detail)
    except issue_store.ProjectKeyMissing as exc:
        # 存量项目没有 KEY：不允许在编号时静默补 PRJ；整笔回滚，要求先补 KEY。
        return _fail(CODE_INVALID_ARGUMENT, str(exc))
    except _Unavailable as exc:
        return _fail(CODE_INTERNAL_ERROR, str(exc))
    except sqlite3.IntegrityError as exc:
        return _fail(CODE_INVALID_ARGUMENT, f"约束冲突：{exc}")

    # 事务已提交（with 正常退出即 COMMIT）：**项目第一次建 issue = 首次使用** ⇒ 惰性落
    # 项目家（``projects/<id>/project.yaml``）。文件 IO 在事务之外；失败只在数据层记
    # warning，**不影响**已经建好的 Issue，下次建 issue / 挂路径自动重试。
    # 外部传入 ``conn`` 时提交由调用方负责 —— 项目本身早已存在，故落盘不依赖本笔提交。
    project_store.ensure_project_home(project_s)
    return created


# ══════════════════════════════════════════════════════════════════════════
# ①b update_project（项目运行模式：solo / team）
# ══════════════════════════════════════════════════════════════════════════

#: 项目运行模式的合法值（与 ``flow/projects.py::VALID_OPERATING_MODES`` 同一判据）。
#: 命令层独立写一份是为了不把「数据层模块」拖进写事务 —— 两处都必须改。
OPERATING_MODES: tuple[str, ...] = ("solo", "team")


def update_project(
    credential: subjects.Credential | None,
    *,
    project_id: str,
    operating_mode: str | None = None,
    review_required: bool | None = None,
    qa_required: bool | None = None,
    reason: str = "",
    request_id: str = "",
    idempotency_key: str = "",
    conn: sqlite3.Connection | None = None,
    path: str | None = None,
    now_ms: int | None = None,
) -> CommandResult:
    """改项目运行模式 + 项目级 Review / QA 门禁开关（``PATCH /v1/projects/{projectId}``）。

    权限 ``project:update`` = maintainer / owner（#110）。只写三件事：

    * ``projects.operating_mode``（``solo`` / ``team``，0.3.0 起）；
    * ``projects.review_required`` / ``projects.qa_required``（0.4.0 · 卡 7 门禁开关，
      布尔，默认 ``false`` = 关闭）。

    不写 name / description（那些仍走数据层 ``flow.projects.update_project``），也不消费
    模式语义。至少给一个字段；未给的字段不动；全部同值 ⇒ 200 且不写事件。

    判定顺序（顺序即判据）：

    1. 值不合法 ⇒ 400 ``invalid_argument``（``reason=invalid_operating_mode`` /
       ``invalid_gate_switch``）—— 在鉴权**之前**做形状校验。
    2. 凭据 / 账号不合法 ⇒ 401；项目不可见 / 不存在 / 非成员 ⇒ 404（``project_hidden``）。
    3. 是成员但角色不足 maintainer ⇒ 403 ``forbidden_role``。
    4. 值未变 ⇒ 200，**不写事件、不动库**（幂等读回）。

    门禁开关变更写 ``project.gate_policy_changed``（actor、old/new、reason、effective
    policy）；已通过 / 已跳过的门禁是历史事实，后续打开不追溯（对在途尚未通过的门禁生效）。
    """
    if operating_mode is None and review_required is None and qa_required is None:
        return _fail(
            CODE_INVALID_ARGUMENT,
            "至少要给一个项目设置字段（operating_mode / review_required / qa_required）",
            reason="no_project_update_fields",
        )
    mode_s: str | None = None
    if operating_mode is not None:
        mode_s = str(operating_mode or "").strip()
        if mode_s not in OPERATING_MODES:
            return _fail(
                CODE_INVALID_ARGUMENT,
                f"operating_mode 只能是 {' / '.join(OPERATING_MODES)}",
                reason="invalid_operating_mode",
            )
    switch_updates: dict[str, int] = {}
    for field, raw in (
        ("review_required", review_required),
        ("qa_required", qa_required),
    ):
        if raw is None:
            continue
        if not isinstance(raw, bool):
            return _fail(
                CODE_INVALID_ARGUMENT,
                f"{field} 只能是布尔 true / false",
                reason="invalid_gate_switch",
                field=field,
            )
        switch_updates[field] = 1 if raw else 0
    reason_s = str(reason or "").strip()
    project_s = str(project_id or "").strip()
    if not project_s:
        return _fail(CODE_INVALID_ARGUMENT, "project_id 必填", reason="project_id_required")
    now = _now(now_ms)
    body = {
        "project_id": project_s,
        "operating_mode": mode_s,
        **switch_updates,
        "reason": reason_s,
    }
    try:
        # 老库补列：启动侧 ensure_schema 已跑过就是空操作；API 单独起在旧库上时
        # 由这里自愈（与 create_issue 传 flow 时同一手法，绝不手写 ALTER）。
        flow_db.ensure_schema(path)
        with _transaction(conn, path=path) as work:
            broken = _precondition(work, "update_project")
            if broken is not None:
                return broken
            subject = _verify(
                credential, work, now_ms=now, project_id=project_s, action="project:update"
            )
            if not subject.verified:
                return _from_subject(subject)
            row = work.execute(
                "SELECT id, name, project_key, created_at, operating_mode, display_name,"
                " review_required, qa_required"
                " FROM projects WHERE id = ?",
                (project_s,),
            ).fetchone()
            if row is None:
                # _verify 的项目级判定已经把「不存在」并进 404，这里只是兜底
                return _fail(CODE_PROJECT_NOT_FOUND, f"project={project_s}")
            key, early = _idem_begin(work, credential, "update_project", body, idempotency_key)
            if early is not None:
                return early

            before = str(row["operating_mode"] or "").strip() or "solo"
            mode_changed = mode_s is not None and before != mode_s
            assignments: list[str] = []
            params: list[Any] = []
            if mode_changed:
                assignments.append("operating_mode = ?")
                params.append(mode_s)
            switch_changes: dict[str, tuple[bool, bool]] = {}
            for field, new_value in switch_updates.items():
                old_value = bool(int(row[field] or 0))
                if old_value != bool(new_value):
                    switch_changes[field] = (old_value, bool(new_value))
                    assignments.append(f"{field} = ?")
                    params.append(new_value)
            changed = mode_changed or bool(switch_changes)
            if changed:
                work.execute(
                    f"UPDATE projects SET {', '.join(assignments)} WHERE id = ?",
                    (*params, project_s),
                )
            if mode_changed:
                _emit(
                    work,
                    "project.operating_mode_changed",
                    "project",
                    project_s,
                    subject=subject,
                    project_id=project_s,
                    payload={"from": before, "to": mode_s},
                    request_id=request_id,
                    idempotency_key=idempotency_key,
                    now_ms=now,
                )
            for field, (old_value, new_value) in switch_changes.items():
                gate_key = "review" if field == "review_required" else "qa"
                _emit(
                    work,
                    "project.gate_policy_changed",
                    "project",
                    project_s,
                    subject=subject,
                    project_id=project_s,
                    payload={
                        "gate_key": gate_key,
                        "from": old_value,
                        "to": new_value,
                        "reason": reason_s,
                        "actor": subject.uid,
                        # 项目开关即 inherit Issue 的有效值（Issue 级 require / skip 覆盖它）
                        "effective": {"required": new_value, "source": "project"},
                    },
                    request_id=request_id,
                    idempotency_key=idempotency_key,
                    now_ms=now,
                )
            final_mode = mode_s if mode_changed else before
            final_review = switch_updates.get(
                "review_required", 1 if bool(int(row["review_required"] or 0)) else 0
            )
            final_qa = switch_updates.get(
                "qa_required", 1 if bool(int(row["qa_required"] or 0)) else 0
            )
            result = CommandResult(
                True,
                "",
                200,
                {
                    "id": project_s,
                    "name": str(row["name"] or ""),
                    "project_key": str(row["project_key"] or ""),
                    "operating_mode": final_mode,
                    "review_required": bool(final_review),
                    "qa_required": bool(final_qa),
                    "role": subject.project_role,
                    # 042：与 GET /v1/projects、POST …/rename 同一投影（显示名一起回）
                    "display_name": str(row["display_name"] or ""),
                    # 原值透传：接口层负责换算成 created_at_ms（读写同一口径）
                    "created_at": str(row["created_at"] or ""),
                    "changed": changed,
                },
            )
            _idem_finish(work, credential, key, result)
            return result
    except _Unavailable as exc:
        return _fail(CODE_INTERNAL_ERROR, str(exc))
    except sqlite3.IntegrityError as exc:
        # 新建库的 CHECK 兜底（老库没有 CHECK，靠上面的值校验）
        return _fail(
            CODE_INVALID_ARGUMENT,
            f"约束冲突：{exc}",
            reason="invalid_operating_mode",
        )


# ══════════════════════════════════════════════════════════════════════════
# ①b³ update_task_settings（Task 标识与必填开关，0.4.0 · #246/#283）
# ══════════════════════════════════════════════════════════════════════════

#: 项目级 Task 设置的字段（PATCH /v1/projects/{projectId}/task-settings 的 body 白名单）。
TASK_SETTINGS_FIELDS: tuple[str, ...] = (
    "task_key_mode",
    "task_key_prefix",
    "task_key_padding",
    "task_key_batch_segment",
    "task_required",
    # 0.4.0 · #284：最后一个 Task 收口时自动 in_progress -> resolved（默认 ON）
    "auto_resolve_on_last_task",
    # 0.5.1 · #378：项目级 claim 身份策略（agent 默认 / owner 代领）
    "claim_identity",
    # 0.6.0 · #408：项目级 claim 租约过期开关（off 默认 / lazy 懒清理）
    "claim_lease_expiry",
    # 0.7.2 · 迁移 070 · 项目 Sprint 开关（off 默认 / on 显式 opt-in；§8.3）
    "sprint_mode",
)


def update_task_settings(
    credential: subjects.Credential | None,
    *,
    project_id: str,
    task_key_mode: str | None = None,
    task_key_prefix: str | None = None,
    task_key_padding: int | None = None,
    task_key_batch_segment: bool | None = None,
    task_required: bool | None = None,
    auto_resolve_on_last_task: bool | None = None,
    claim_identity: str | None = None,
    claim_lease_expiry: str | None = None,
    sprint_mode: str | None = None,
    request_id: str = "",
    idempotency_key: str = "",
    conn: sqlite3.Connection | None = None,
    path: str | None = None,
    now_ms: int | None = None,
) -> CommandResult:
    """改项目级 Task 编号 / 必填 / 自动收口 / claim 身份 / 租约过期 / Sprint 开关设置（``PATCH /v1/projects/{projectId}/task-settings``）。

    只写这八列：``task_key_mode``（``auto`` 默认 / ``off``）、``task_key_prefix``（默认 ``T``）、
    ``task_key_padding``（默认 3；批次段开启时 1–6，关闭时 0–6）、
    ``task_key_batch_segment``（默认 ON · 057 · #359：关闭 ⇒ 无批次段
    ``{prefix}-{seq}``）、``task_required``（默认 ON）、
    ``auto_resolve_on_last_task``（默认 ON，0.4.0 · #284）、
    ``claim_identity``（``agent`` 默认 / ``owner`` 代领，0.5.1 · #378）、
    ``claim_lease_expiry``（``off`` 默认 / ``lazy`` 懒清理，0.6.0 · #408）。权限
    ``project:update`` (= maintainer)。至少给一个字段；未给的字段不动；全部同值 ⇒ 200
    且不写事件。切换 ``claim_identity`` 不改写存量 Task 的 ``assignee``：已有 active
    claim 的 fence 身份不变，新 claim 按新策略；``owner -> agent`` 后已写为 owner 的
    Task 需 maintainer 改派或先切回 ``owner``（见 docs/design/agent-ownership.md）。

    ``claim_lease_expiry=off``（默认）：claim 不因 ``lease_expires_at_ms`` 到期被任何
    命令隐式转 ``expired``（释放只走显式 ``release_claim`` / ``revoke_claims``；
    ``claim`` / ``reassign`` / ``decline`` 遇到它仍 409 ``already_claimed``），读面
    ``effective_state`` 恒等于存储的 ``state``；``lazy``：保留 0.6.0 之前的懒清理
    行为，仅显式 opt-in 的项目启用。切换不改写存量 active 行（不把已过租的行落
    expired，也不复活 expired 行）。

    ``task_key_mode=off`` 只表示「不发号、不建 sequence 行」，**不影响建 Task**；
    ``task_required`` 只约束**新建** Issue，存量零 Task Issue 照常可读（不追溯失败）。
    ``auto_resolve_on_last_task`` 只决定「最后一个 Task 收口时是否由系统触发 Issue
    收口」；触发仍要过 ``require_resolution_ready()`` 守卫（被 gate 阻塞则保持
    ``in_progress``）。

    组合校验：``task_key_batch_segment=true`` 时 ``task_key_padding`` 必须 1–6
    （0 非法）；切回开启而当前 padding=0 ⇒ 400 并提示先把 padding 改回 1–6
    （同一请求同时设置 padding 也可以）。
    """
    project_s = str(project_id or "").strip()
    if not project_s:
        return _fail(CODE_INVALID_ARGUMENT, "project_id 必填", reason="project_id_required")
    updates: dict[str, Any] = {}
    try:
        if task_key_mode is not None:
            updates["task_key_mode"] = task_key_store.normalize_task_key_mode(task_key_mode)
        if task_key_prefix is not None:
            updates["task_key_prefix"] = task_key_store.normalize_task_key_prefix(task_key_prefix)
        if task_key_padding is not None:
            # 批次段关闭时 0 合法 ⇒ 先按 0..6 做形状校验，组合约束（开启时 1..6）
            # 在事务内按「生效后的 batch_segment」再判（见 validate_task_key_format_combo）。
            updates["task_key_padding"] = task_key_store.normalize_task_key_padding(
                task_key_padding, batch_segment=False
            )
        if task_key_batch_segment is not None:
            updates["task_key_batch_segment"] = (
                1
                if task_key_store.normalize_task_key_batch_segment(task_key_batch_segment)
                else 0
            )
        if task_required is not None:
            updates["task_required"] = (
                1 if task_key_store.normalize_task_required(task_required) else 0
            )
        if auto_resolve_on_last_task is not None:
            updates["auto_resolve_on_last_task"] = (
                1
                if task_lifecycle_store.normalize_auto_resolve_on_last_task(
                    auto_resolve_on_last_task
                )
                else 0
            )
        if claim_identity is not None:
            updates["claim_identity"] = claim_identity_store.normalize_claim_identity(
                claim_identity
            )
        if claim_lease_expiry is not None:
            updates["claim_lease_expiry"] = claim_lease_store.normalize_claim_lease_expiry(
                claim_lease_expiry
            )
        if sprint_mode is not None:
            updates["sprint_mode"] = sprint_store.normalize_sprint_mode(sprint_mode)
    except task_key_store.TaskKeyError as exc:
        return _fail(CODE_INVALID_ARGUMENT, str(exc), reason="invalid_task_settings")
    except task_lifecycle_store.TaskLifecycleError as exc:
        return _fail(CODE_INVALID_ARGUMENT, str(exc), reason="invalid_task_settings")
    except claim_identity_store.ClaimIdentityError as exc:
        return _fail(CODE_INVALID_ARGUMENT, str(exc), reason="invalid_task_settings")
    except claim_lease_store.ClaimLeaseExpiryError as exc:
        return _fail(CODE_INVALID_ARGUMENT, str(exc), reason="invalid_task_settings")
    except sprint_store.SprintModeError as exc:
        return _fail(CODE_INVALID_ARGUMENT, str(exc), reason="invalid_task_settings")
    if not updates:
        return _fail(
            CODE_INVALID_ARGUMENT,
            "至少要给一个 Task 设置字段（task_key_mode / task_key_prefix / "
            "task_key_padding / task_key_batch_segment / task_required / "
            "auto_resolve_on_last_task / claim_identity / claim_lease_expiry / "
            "sprint_mode）",
            reason="no_task_settings",
        )
    now = _now(now_ms)
    body = {"project_id": project_s, **updates}
    try:
        flow_db.ensure_schema(path)
        with _transaction(conn, path=path) as work:
            broken = _precondition(work, "update_task_settings")
            if broken is not None:
                return broken
            subject = _verify(
                credential, work, now_ms=now, project_id=project_s, action="project:update"
            )
            if not subject.verified:
                return _from_subject(subject)
            row = work.execute(
                "SELECT id, name, project_key, created_at, display_name,"
                " task_key_mode, task_key_prefix, task_key_padding, task_key_batch_segment,"
                " task_required, auto_resolve_on_last_task, claim_identity, claim_lease_expiry,"
                " sprint_mode"
                " FROM projects WHERE id = ?",
                (project_s,),
            ).fetchone()
            if row is None:
                return _fail(CODE_PROJECT_NOT_FOUND, f"project={project_s}")
            current_batch_segment = task_key_store.task_key_batch_segment_of(row)
            current_padding = task_key_store.task_key_padding_of(
                row, batch_segment=current_batch_segment
            )
            effective_batch_segment = bool(
                updates.get(
                    "task_key_batch_segment", 1 if current_batch_segment else 0
                )
            )
            effective_padding = int(updates.get("task_key_padding", current_padding))
            try:
                task_key_store.validate_task_key_format_combo(
                    effective_batch_segment, effective_padding
                )
            except task_key_store.TaskKeyError as exc:
                return _fail(
                    CODE_INVALID_ARGUMENT,
                    str(exc),
                    reason="invalid_task_settings",
                    hint=str(exc),
                )
            key, early = _idem_begin(
                work, credential, "update_task_settings", body, idempotency_key
            )
            if early is not None:
                return early

            before: dict[str, Any] = {
                "task_key_mode": task_key_store.task_key_mode_of(row),
                "task_key_prefix": task_key_store.task_key_prefix_of(row),
                "task_key_padding": current_padding,
                "task_key_batch_segment": 1 if current_batch_segment else 0,
                "task_required": 1 if task_key_store.task_required_of(row) else 0,
                "auto_resolve_on_last_task": (
                    1 if task_lifecycle_store.auto_resolve_on_last_task_of(row) else 0
                ),
                "claim_identity": claim_identity_store.claim_identity_of(row),
                "claim_lease_expiry": claim_lease_store.claim_lease_expiry_of(row),
                "sprint_mode": sprint_store.sprint_mode_of(row),
            }
            changed_fields = [name for name, value in updates.items() if before[name] != value]
            changed = bool(changed_fields)
            if changed:
                sets = ", ".join(f"{name} = ?" for name in changed_fields)
                work.execute(
                    f"UPDATE projects SET {sets} WHERE id = ?",
                    (*[updates[name] for name in changed_fields], project_s),
                )
                _emit(
                    work,
                    "project.task_settings_changed",
                    "project",
                    project_s,
                    subject=subject,
                    project_id=project_s,
                    payload={
                        "from": {name: before[name] for name in changed_fields},
                        "to": {name: updates[name] for name in changed_fields},
                    },
                    request_id=request_id,
                    idempotency_key=idempotency_key,
                    now_ms=now,
                )
            after = dict(before)
            after.update(updates)
            result = CommandResult(
                True,
                "",
                200,
                {
                    "id": project_s,
                    "name": str(row["name"] or ""),
                    "project_key": str(row["project_key"] or ""),
                    "display_name": str(row["display_name"] or ""),
                    "role": subject.project_role,
                    "task_key_mode": after["task_key_mode"],
                    "task_key_prefix": after["task_key_prefix"],
                    "task_key_padding": int(after["task_key_padding"]),
                    "task_key_batch_segment": bool(int(after["task_key_batch_segment"])),
                    "task_required": bool(int(after["task_required"])),
                    "auto_resolve_on_last_task": bool(int(after["auto_resolve_on_last_task"])),
                    "claim_identity": str(after["claim_identity"]),
                    "claim_lease_expiry": str(after["claim_lease_expiry"]),
                    "sprint_mode": str(after["sprint_mode"]),
                    "changed": changed,
                    "created_at": str(row["created_at"] or ""),
                },
            )
            _idem_finish(work, credential, key, result)
            return result
    except _Unavailable as exc:
        return _fail(CODE_INTERNAL_ERROR, str(exc))
    except sqlite3.IntegrityError as exc:
        return _fail(CODE_INVALID_ARGUMENT, f"约束冲突：{exc}", reason="invalid_task_settings")


# ══════════════════════════════════════════════════════════════════════════
# ①b² set_project_display_name（显示名：可变 / 不唯一 / 不参与路由）
# ══════════════════════════════════════════════════════════════════════════

#: 显示名长度上限（**字符**，strip 之后计数）。
#: 与 ``flow/projects.py::DISPLAY_NAME_MAX`` 同一判据 —— 命令层独立写一份是既有
#: 纪律（不把「数据层模块」拖进写事务），**两处都必须改**。
DISPLAY_NAME_MAX = 80


def set_project_display_name(
    credential: subjects.Credential | None,
    *,
    project_id: str,
    display_name: str,
    reason: str = "",
    request_id: str = "",
    idempotency_key: str = "",
    conn: sqlite3.Connection | None = None,
    path: str | None = None,
    now_ms: int | None = None,
    account: subjects.Account | None = None,
) -> CommandResult:
    """改项目**显示名**（``POST /v1/projects/{projectId}/rename``，``project:update`` = maintainer）。

    🔴 **改的是 ``display_name``，不是 ``name``**（042 · ADR「项目显示名与稳定键分离」）:

    - ``name`` 是**稳定引用键**（Story 按名引用、全局唯一）—— 本命令**没有**改它的
      形参，也不接受「顺手也改 name」；API 层收到 ``name`` 字段直接 422
      ``name_immutable``。
    - ``display_name`` 可变、**不唯一**、**不参与查找/路由**。

    ``display_name=""``（strip 之后）是**清除**：显示侧回落到 ``name``。这是明确定义
    的动作，不是「没填」——「没填」由接口层挡成 400 ``display_name_required``。

    判定顺序（顺序即判据）：

    1. 形状不合法（非字符串 / strip 后超过 :data:`DISPLAY_NAME_MAX` 个字符）⇒
       400 ``invalid_argument`` —— 在鉴权**之前**做形状校验：写错的值不该先换来
       一条拒绝审计。
    2. 凭据/账号不合法 ⇒ 401；项目不可见 / 不存在 / 非成员 ⇒ 404
       （``_verify`` 第 3 级 fail closed，对外统一 ``project_hidden``）。
    3. 是成员但角色不足 maintainer ⇒ 403 ``forbidden_role``（不降级成 404）。
    4. 值未变（含「本来就是空串、又传空串」）⇒ 200 ``changed=false``，
       **不写库、不写事件**（幂等读回）。
    5. 真变了 ⇒ UPDATE + ``project.display_name_changed`` 事件
       （payload 含 ``old_display_name`` / ``new_display_name`` / ``actor`` / ``reason``）。

    本命令**不碰** ``name`` / ``project_key`` / ``operating_mode`` / 成员 / 路径 ——
    只写 ``projects.display_name`` 这一列。
    """
    if not isinstance(display_name, str):
        return _fail(
            CODE_INVALID_ARGUMENT,
            "display_name 必须是字符串（空串=清除显示名）",
            reason="display_name_not_string",
        )
    clean = display_name.strip()
    if len(clean) > DISPLAY_NAME_MAX:
        return _fail(
            CODE_INVALID_ARGUMENT,
            f"display_name 最多 {DISPLAY_NAME_MAX} 个字符（strip 之后）",
            reason="display_name_too_long",
            max_length=DISPLAY_NAME_MAX,
            length=len(clean),
        )
    project_s = str(project_id or "").strip()
    if not project_s:
        return _fail(CODE_INVALID_ARGUMENT, "project_id 必填", reason="project_id_required")
    reason_s = str(reason or "").strip()
    now = _now(now_ms)
    body = {"project_id": project_s, "display_name": clean, "reason": reason_s}
    try:
        # 老库补列：启动侧 ensure_schema 已跑过就是空操作；API 单独起在旧库上时
        # 由这里自愈（与 update_project 同一手法，绝不手写 ALTER）。
        flow_db.ensure_schema(path)
        with _transaction(conn, path=path) as work:
            broken = _precondition(work, "set_project_display_name")
            if broken is not None:
                return broken
            subject = _verify(
                credential,
                work,
                now_ms=now,
                project_id=project_s,
                action="project:update",
                account=account,
            )
            if not subject.verified:
                return _from_subject(subject)
            # 读侧兜底：老库若仍缺列（ensure_schema 失败过），按空串读，不 500
            columns = guard.table_columns(work, "projects")
            display_expr = (
                "display_name" if "display_name" in columns else "'' AS display_name"
            )
            row = work.execute(
                "SELECT id, name, project_key, created_at, operating_mode,"
                f" {display_expr} FROM projects WHERE id = ?",
                (project_s,),
            ).fetchone()
            if row is None:
                # _verify 的项目级判定已经把「不存在」并进 404，这里只是兜底
                return _fail(CODE_PROJECT_NOT_FOUND, f"project={project_s}")
            key, early = _idem_begin(
                work, credential, "set_project_display_name", body, idempotency_key
            )
            if early is not None:
                return early

            before = str(row["display_name"] or "")
            changed = before != clean
            if changed:
                work.execute(
                    "UPDATE projects SET display_name = ? WHERE id = ?", (clean, project_s)
                )
                _emit(
                    work,
                    "project.display_name_changed",
                    "project",
                    project_s,
                    subject=subject,
                    project_id=project_s,
                    payload={
                        "old_display_name": before,
                        "new_display_name": clean,
                        # 事件行本身也有 actor_uid；payload 里再带一份是给
                        # 「只看 payload 的消费方」用的（ADR 口径）
                        "actor": subject.uid,
                        "reason": reason_s,
                    },
                    request_id=request_id,
                    idempotency_key=idempotency_key,
                    now_ms=now,
                )
            result = CommandResult(
                True,
                "",
                200,
                {
                    "id": project_s,
                    "name": str(row["name"] or ""),
                    "display_name": clean,
                    "project_key": str(row["project_key"] or ""),
                    "role": subject.project_role,
                    "operating_mode": str(row["operating_mode"] or "").strip() or "solo",
                    "changed": changed,
                },
            )
            _idem_finish(work, credential, key, result)
            # 清单同步在事务之外（文件 IO 不进事务），见下
            display_changed = changed
            renamed = result
    except _Unavailable as exc:
        return _fail(CODE_INTERNAL_ERROR, str(exc))
    except sqlite3.IntegrityError as exc:
        return _fail(
            CODE_INVALID_ARGUMENT,
            f"约束冲突：{exc}",
            reason="invalid_display_name",
        )

    # 事务已提交：**项目家已存在**时把 ``project.yaml`` 的 ``display_name`` 同步成新值；
    # 项目家不存在 ⇒ 什么都不做（改名不负责把从未用过的项目落盘），下次首次使用时按
    # 当时的 DB 事实生成（幂等，失败只 warning）。
    if display_changed:
        project_store.sync_project_home(project_s)
    return renamed


# ══════════════════════════════════════════════════════════════════════════
# ①c 项目版本（target version）
# ══════════════════════════════════════════════════════════════════════════

#: 版本时间字段的合法边界：None 是「未计划」，整数是 UTC epoch 毫秒。
def _version_ms(value: Any, field: str) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{field} 必须是整数毫秒")
    return int(value)


def _read_project_version(
    conn: sqlite3.Connection, project_id: str, version_id: str
) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM project_versions WHERE project_id = ? AND version_id = ?",
        (str(project_id), str(version_id)),
    ).fetchone()


def _read_issue_ref(conn: sqlite3.Connection, issue_ref: str) -> sqlite3.Row | None:
    row, _outcome = flow_db.resolve_issue_ref(conn, issue_ref, alive_only=True)
    return row


def _version_projection(conn: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
    counts = version_store.counts_for(
        conn, str(row["project_id"]), [str(row["version_id"])]
    )
    return version_store.version_row(
        row, counts.get(str(row["version_id"]))
    )


def _target_projection(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "version_id": str(row["version_id"] or ""),
        "name": str(row["name"] or ""),
        "semantic_version": str(row["semantic_version"] or ""),
        "state": str(row["state"] or version_store.VERSION_STATE_PLANNED),
        "starts_at_ms": int(row["starts_at_ms"]) if row["starts_at_ms"] is not None else None,
        "ends_at_ms": int(row["ends_at_ms"]) if row["ends_at_ms"] is not None else None,
        "released_at_ms": (
            int(row["released_at_ms"]) if row["released_at_ms"] is not None else None
        ),
    }


def _current_target(conn: sqlite3.Connection, issue_id: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT iv.id AS link_id, iv.version_id AS version_id,"
        " v.name AS name, v.semantic_version AS semantic_version, v.state AS state,"
        " v.starts_at_ms AS starts_at_ms, v.ends_at_ms AS ends_at_ms,"
        " v.released_at_ms AS released_at_ms"
        " FROM issue_versions iv"
        " JOIN project_versions v ON v.version_id = iv.version_id"
        " WHERE iv.issue_id = ? AND iv.relation = 'target' AND iv.removed_at_ms IS NULL"
        " LIMIT 1",
        (str(issue_id),),
    ).fetchone()


def create_version(
    credential: subjects.Credential | None,
    *,
    project_id: str,
    name: str,
    semantic_version: str = "",
    description: str = "",
    owner_uid: str = "",
    starts_at_ms: int | None = None,
    ends_at_ms: int | None = None,
    request_id: str = "",
    idempotency_key: str = "",
    conn: sqlite3.Connection | None = None,
    path: str | None = None,
    now_ms: int | None = None,
) -> CommandResult:
    """建项目版本（``POST /v1/projects/{projectId}/versions``，``version:manage``）。

    新版本一律从 ``planned`` 开始：``current`` 必须由显式 ``start`` 产生，
    不在创建时静默抢占「当前版本」。
    """
    project_s = str(project_id or "").strip()
    name_s = str(name or "").strip()
    if not project_s or not name_s:
        return _fail(CODE_INVALID_ARGUMENT, "project_id 与 name 必填")
    try:
        start_ms = _version_ms(starts_at_ms, "starts_at_ms")
        end_ms = _version_ms(ends_at_ms, "ends_at_ms")
    except ValueError as exc:
        return _fail(CODE_INVALID_ARGUMENT, str(exc))
    if start_ms is not None and end_ms is not None and end_ms < start_ms:
        return _fail(
            CODE_INVALID_ARGUMENT,
            "ends_at_ms 不能早于 starts_at_ms",
            reason="invalid_version_window",
        )

    now = _now(now_ms)
    body = {
        "project_id": project_s,
        "name": name_s,
        "semantic_version": str(semantic_version or ""),
        "description": str(description or ""),
        "owner_uid": str(owner_uid or ""),
        "starts_at_ms": start_ms,
        "ends_at_ms": end_ms,
    }
    flow_db.ensure_schema(path)
    try:
        with _transaction(conn, path=path) as work:
            broken = _precondition(work, "create_version")
            if broken is not None:
                return broken
            subject = _verify(
                credential,
                work,
                now_ms=now,
                project_id=project_s,
                action="version:manage",
            )
            if not subject.verified:
                return _from_subject(subject)
            if not _project_exists(work, project_s):
                return _fail(CODE_PROJECT_NOT_FOUND, f"project={project_s}")
            key, early = _idem_begin(work, credential, "create_version", body, idempotency_key)
            if early is not None:
                return early

            version_id = f"ver-{uuid.uuid4().hex[:8]}"
            sequence = int(
                work.execute(
                    "SELECT COALESCE(MAX(sequence), 0) + 1 FROM project_versions"
                    " WHERE project_id = ?",
                    (project_s,),
                ).fetchone()[0]
                or 1
            )
            work.execute(
                "INSERT INTO project_versions"
                " (version_id, project_id, name, semantic_version, state,"
                "  starts_at_ms, ends_at_ms, description, owner_uid, sequence,"
                "  created_by, created_at_ms, updated_at_ms, revision)"
                " VALUES (?, ?, ?, ?, 'planned', ?, ?, ?, ?, ?, ?, ?, ?, 0)",
                (
                    version_id,
                    project_s,
                    name_s,
                    str(semantic_version or ""),
                    start_ms,
                    end_ms,
                    str(description or ""),
                    str(owner_uid or ""),
                    sequence,
                    subject.uid,
                    now,
                    now,
                ),
            )
            _emit(
                work,
                "version.created",
                "version",
                version_id,
                subject=subject,
                project_id=project_s,
                after_rev=0,
                payload={
                    "name": name_s,
                    "semantic_version": str(semantic_version or ""),
                    "state": version_store.VERSION_STATE_PLANNED,
                },
                request_id=request_id,
                idempotency_key=idempotency_key,
                now_ms=now,
            )
            row = _read_project_version(work, project_s, version_id)
            result = CommandResult(
                True,
                "",
                201,
                {"version": _version_projection(work, row), "changed": True},
                revision=0,
            )
            _idem_finish(work, credential, key, result)
            return result
    except sqlite3.IntegrityError as exc:
        return _fail(
            CODE_INVALID_ARGUMENT,
            f"版本约束冲突：{exc}",
            reason="duplicate_version_name",
        )
    except _Unavailable as exc:
        return _fail(CODE_INTERNAL_ERROR, str(exc))


def update_version(
    credential: subjects.Credential | None,
    *,
    project_id: str,
    version_id: str,
    name: str | None = None,
    semantic_version: str | None = None,
    description: str | None = None,
    owner_uid: str | None = None,
    starts_at_ms: int | None = None,
    ends_at_ms: int | None = None,
    clear_starts_at_ms: bool = False,
    clear_ends_at_ms: bool = False,
    expected_revision: int | None = None,
    request_id: str = "",
    idempotency_key: str = "",
    conn: sqlite3.Connection | None = None,
    path: str | None = None,
    now_ms: int | None = None,
) -> CommandResult:
    """改版本的计划字段（``PATCH``，``version:manage``）。

    状态、``archived_at_ms`` 不在这里改：状态只走 ``start`` / ``archive``。
    ``released_at_ms`` / ``released_by`` 也不在这里改：发布必须走
    :func:`release_version`（``POST .../release``）—— 守卫、留痕与审计只能有一个写入口。
    """
    project_s = str(project_id or "").strip()
    version_s = str(version_id or "").strip()
    if not project_s or not version_s:
        return _fail(CODE_INVALID_ARGUMENT, "project_id 与 version_id 必填")
    if name is not None and not str(name).strip():
        return _fail(CODE_INVALID_ARGUMENT, "name 不能为空")
    try:
        start_arg = _version_ms(starts_at_ms, "starts_at_ms")
        end_arg = _version_ms(ends_at_ms, "ends_at_ms")
    except ValueError as exc:
        return _fail(CODE_INVALID_ARGUMENT, str(exc))

    now = _now(now_ms)
    body = {
        "project_id": project_s,
        "version_id": version_s,
        "name": name,
        "semantic_version": semantic_version,
        "description": description,
        "owner_uid": owner_uid,
        "starts_at_ms": start_arg,
        "ends_at_ms": end_arg,
        "clear_starts_at_ms": bool(clear_starts_at_ms),
        "clear_ends_at_ms": bool(clear_ends_at_ms),
    }
    flow_db.ensure_schema(path)
    try:
        with _transaction(conn, path=path) as work:
            broken = _precondition(work, "update_version")
            if broken is not None:
                return broken
            subject = _verify(
                credential,
                work,
                now_ms=now,
                project_id=project_s,
                action="version:manage",
            )
            if not subject.verified:
                return _from_subject(subject)
            row = _read_project_version(work, project_s, version_s)
            if row is None:
                return _fail(CODE_VERSION_NOT_FOUND, f"version={version_s}")
            key, early = _idem_begin(work, credential, "update_version", body, idempotency_key)
            if early is not None:
                return early
            if str(row["state"] or "") == version_store.VERSION_STATE_ARCHIVED:
                return _fail(
                    CODE_VERSION_ARCHIVED,
                    "已归档版本只读",
                    reason="version_archived",
                )

            current_rev = _revision_of(row)
            expected = current_rev if expected_revision is None else int(expected_revision)
            if expected != current_rev:
                return _fail(
                    CODE_VERSION_CONFLICT,
                    f"revision {expected} != {current_rev}",
                    current_revision=current_rev,
                )

            sets: list[str] = []
            params: list[Any] = []
            changed_fields: list[str] = []

            def _set(column: str, value: Any, field: str) -> None:
                if value != row[column]:
                    sets.append(f"{column} = ?")
                    params.append(value)
                    changed_fields.append(field)

            if name is not None:
                _set("name", str(name).strip(), "name")
            if semantic_version is not None:
                _set("semantic_version", str(semantic_version), "semantic_version")
            if description is not None:
                _set("description", str(description), "description")
            if owner_uid is not None:
                _set("owner_uid", str(owner_uid).strip(), "owner_uid")

            new_start = None if clear_starts_at_ms else (
                start_arg if start_arg is not None else row["starts_at_ms"]
            )
            new_end = None if clear_ends_at_ms else (
                end_arg if end_arg is not None else row["ends_at_ms"]
            )
            if new_start is not None and new_end is not None and int(new_end) < int(new_start):
                return _fail(
                    CODE_INVALID_ARGUMENT,
                    "ends_at_ms 不能早于 starts_at_ms",
                    reason="invalid_version_window",
                )
            if clear_starts_at_ms:
                _set("starts_at_ms", None, "starts_at_ms")
            elif start_arg is not None:
                _set("starts_at_ms", start_arg, "starts_at_ms")
            if clear_ends_at_ms:
                _set("ends_at_ms", None, "ends_at_ms")
            elif end_arg is not None:
                _set("ends_at_ms", end_arg, "ends_at_ms")

            if not changed_fields:
                result = CommandResult(
                    True,
                    "",
                    200,
                    {"version": _version_projection(work, row), "changed": False},
                    revision=current_rev,
                )
                _idem_finish(work, credential, key, result)
                return result

            next_rev = current_rev + 1
            work.execute(
                f"UPDATE project_versions SET {', '.join(sets)},"
                " updated_at_ms = ?, revision = ?"
                " WHERE project_id = ? AND version_id = ?",
                (*params, now, next_rev, project_s, version_s),
            )
            _emit(
                work,
                "version.updated",
                "version",
                version_s,
                subject=subject,
                project_id=project_s,
                before_rev=current_rev,
                after_rev=next_rev,
                payload={"fields": changed_fields},
                request_id=request_id,
                idempotency_key=idempotency_key,
                now_ms=now,
            )
            updated = _read_project_version(work, project_s, version_s)
            result = CommandResult(
                True,
                "",
                200,
                {"version": _version_projection(work, updated), "changed": True},
                revision=next_rev,
            )
            _idem_finish(work, credential, key, result)
            return result
    except sqlite3.IntegrityError as exc:
        return _fail(
            CODE_INVALID_ARGUMENT,
            f"版本约束冲突：{exc}",
            reason="duplicate_version_name",
        )
    except _Unavailable as exc:
        return _fail(CODE_INTERNAL_ERROR, str(exc))


def start_version(
    credential: subjects.Credential | None,
    *,
    project_id: str,
    version_id: str,
    expected_revision: int | None = None,
    request_id: str = "",
    idempotency_key: str = "",
    conn: sqlite3.Connection | None = None,
    path: str | None = None,
    now_ms: int | None = None,
) -> CommandResult:
    """把版本从 ``planned`` 迁到 ``current``（``POST .../start``）。

    不做时间自动迁移：即使到了 ``starts_at_ms``，也必须有人显式启动。
    同一项目最多一个 ``current``；已经有一个当前版本时返回 409。
    """
    project_s = str(project_id or "").strip()
    version_s = str(version_id or "").strip()
    if not project_s or not version_s:
        return _fail(CODE_INVALID_ARGUMENT, "project_id 与 version_id 必填")
    now = _now(now_ms)
    body = {"project_id": project_s, "version_id": version_s}
    flow_db.ensure_schema(path)
    try:
        with _transaction(conn, path=path) as work:
            broken = _precondition(work, "start_version")
            if broken is not None:
                return broken
            subject = _verify(
                credential,
                work,
                now_ms=now,
                project_id=project_s,
                action="version:manage",
            )
            if not subject.verified:
                return _from_subject(subject)
            row = _read_project_version(work, project_s, version_s)
            if row is None:
                return _fail(CODE_VERSION_NOT_FOUND, f"version={version_s}")
            key, early = _idem_begin(work, credential, "start_version", body, idempotency_key)
            if early is not None:
                return early
            state = str(row["state"] or "")
            if state == version_store.VERSION_STATE_ARCHIVED:
                return _fail(
                    CODE_VERSION_ARCHIVED,
                    "已归档版本不能启动",
                    reason="version_archived",
                )
            current_rev = _revision_of(row)
            expected = current_rev if expected_revision is None else int(expected_revision)
            if expected != current_rev:
                return _fail(
                    CODE_VERSION_CONFLICT,
                    f"revision {expected} != {current_rev}",
                    current_revision=current_rev,
                )
            if state == version_store.VERSION_STATE_CURRENT:
                result = CommandResult(
                    True,
                    "",
                    200,
                    {"version": _version_projection(work, row), "changed": False},
                    revision=current_rev,
                )
                _idem_finish(work, credential, key, result)
                return result

            current = work.execute(
                "SELECT version_id FROM project_versions"
                " WHERE project_id = ? AND state = 'current' LIMIT 1",
                (project_s,),
            ).fetchone()
            if current is not None and str(current["version_id"]) != version_s:
                return _fail(
                    CODE_VERSION_STATE_CONFLICT,
                    "项目已有当前版本；请先归档它",
                    reason="current_exists",
                    current_version_id=str(current["version_id"]),
                )

            next_rev = current_rev + 1
            work.execute(
                "UPDATE project_versions SET state = 'current', updated_at_ms = ?,"
                " revision = ? WHERE project_id = ? AND version_id = ?",
                (now, next_rev, project_s, version_s),
            )
            _emit(
                work,
                "version.started",
                "version",
                version_s,
                subject=subject,
                project_id=project_s,
                before_rev=current_rev,
                after_rev=next_rev,
                payload={"from": state, "to": version_store.VERSION_STATE_CURRENT},
                request_id=request_id,
                idempotency_key=idempotency_key,
                now_ms=now,
            )
            updated = _read_project_version(work, project_s, version_s)
            result = CommandResult(
                True,
                "",
                200,
                {"version": _version_projection(work, updated), "changed": True},
                revision=next_rev,
            )
            _idem_finish(work, credential, key, result)
            return result
    except sqlite3.IntegrityError as exc:
        return _fail(
            CODE_VERSION_STATE_CONFLICT,
            f"当前版本唯一约束冲突：{exc}",
            reason="current_exists",
        )
    except _Unavailable as exc:
        return _fail(CODE_INTERNAL_ERROR, str(exc))


def archive_version(
    credential: subjects.Credential | None,
    *,
    project_id: str,
    version_id: str,
    force: bool = False,
    reason: str = "",
    expected_revision: int | None = None,
    request_id: str = "",
    idempotency_key: str = "",
    conn: sqlite3.Connection | None = None,
    path: str | None = None,
    now_ms: int | None = None,
) -> CommandResult:
    """归档版本（``POST .../archive``）。

    默认要求该版本没有未完成的 target Issue；``force=True`` 才允许带原因
    强行归档。强归档的原因与当时计数都会写进事件和 ``archive_reason``。
    """
    project_s = str(project_id or "").strip()
    version_s = str(version_id or "").strip()
    reason_s = str(reason or "").strip()
    if not project_s or not version_s:
        return _fail(CODE_INVALID_ARGUMENT, "project_id 与 version_id 必填")
    if force and not reason_s:
        return _fail(
            CODE_INVALID_ARGUMENT,
            "强制归档必须填写 reason",
            reason="archive_reason_required",
        )
    now = _now(now_ms)
    body = {"project_id": project_s, "version_id": version_s, "force": bool(force)}
    flow_db.ensure_schema(path)
    try:
        with _transaction(conn, path=path) as work:
            broken = _precondition(work, "archive_version")
            if broken is not None:
                return broken
            subject = _verify(
                credential,
                work,
                now_ms=now,
                project_id=project_s,
                action="version:manage",
            )
            if not subject.verified:
                return _from_subject(subject)
            row = _read_project_version(work, project_s, version_s)
            if row is None:
                return _fail(CODE_VERSION_NOT_FOUND, f"version={version_s}")
            key, early = _idem_begin(work, credential, "archive_version", body, idempotency_key)
            if early is not None:
                return early
            current_rev = _revision_of(row)
            expected = current_rev if expected_revision is None else int(expected_revision)
            if expected != current_rev:
                return _fail(
                    CODE_VERSION_CONFLICT,
                    f"revision {expected} != {current_rev}",
                    current_revision=current_rev,
                )
            if str(row["state"] or "") == version_store.VERSION_STATE_ARCHIVED:
                result = CommandResult(
                    True,
                    "",
                    200,
                    {"version": _version_projection(work, row), "changed": False},
                    revision=current_rev,
                )
                _idem_finish(work, credential, key, result)
                return result

            open_count = int(
                work.execute(
                    "SELECT COUNT(*) FROM issue_versions iv"
                    " JOIN issues s ON s.id = iv.issue_id"
                    " WHERE iv.version_id = ? AND iv.relation = 'target'"
                    "   AND iv.removed_at_ms IS NULL"
                    "   AND s.deleted_at_ms IS NULL"
                    "   AND s.status NOT IN ('done', 'archived')",
                    (version_s,),
                ).fetchone()[0]
                or 0
            )
            if open_count and not force:
                return _fail(
                    CODE_VERSION_HAS_OPEN_ISSUES,
                    "版本还有未完成的 target Issue",
                    open_issue_count=open_count,
                )

            next_rev = current_rev + 1
            work.execute(
                "UPDATE project_versions SET state = 'archived', archived_at_ms = ?,"
                " archive_reason = ?, updated_at_ms = ?, revision = ?"
                " WHERE project_id = ? AND version_id = ?",
                (now, reason_s, now, next_rev, project_s, version_s),
            )
            _emit(
                work,
                "version.archived",
                "version",
                version_s,
                subject=subject,
                project_id=project_s,
                before_rev=current_rev,
                after_rev=next_rev,
                payload={
                    "from": str(row["state"] or ""),
                    "to": version_store.VERSION_STATE_ARCHIVED,
                    "open_issue_count": open_count,
                    "forced": bool(force),
                    "reason": reason_s,
                },
                request_id=request_id,
                idempotency_key=idempotency_key,
                now_ms=now,
            )
            updated = _read_project_version(work, project_s, version_s)
            result = CommandResult(
                True,
                "",
                200,
                {"version": _version_projection(work, updated), "changed": True},
                revision=next_rev,
            )
            _idem_finish(work, credential, key, result)
            return result
    except _Unavailable as exc:
        return _fail(CODE_INTERNAL_ERROR, str(exc))


#: 版本发布阻塞码：目标 Issue 未全部完成（仅 status=done 算完成）。完成门禁自身
#: 的阻塞码（``unfinished_task`` / ``pending_human_approval`` 等）直接沿用 ``gate``。
_RELEASE_BLOCKER_NOT_DONE = "target_issue_not_done"


def _version_target_issues(
    conn: sqlite3.Connection, project_id: str, version_id: str
) -> list[sqlite3.Row]:
    """版本当前有效的 target Issue（未移除 / 未删除 / 同项目），按 id 稳定排序。"""
    return conn.execute(
        "SELECT s.id AS issue_id, s.issue_key AS issue_key, s.title AS title,"
        " s.status AS status"
        " FROM issue_versions iv JOIN issues s ON s.id = iv.issue_id"
        " WHERE iv.version_id = ? AND iv.relation = 'target'"
        "   AND iv.removed_at_ms IS NULL"
        "   AND s.project_id = ? AND s.deleted_at_ms IS NULL"
        " ORDER BY s.id",
        (str(version_id), str(project_id)),
    ).fetchall()


def _release_blockers(
    conn: sqlite3.Connection, target_rows: list[sqlite3.Row], now_ms: int
) -> list[dict[str, Any]]:
    """版本发布守卫：目标 Issue 全部 ``done`` + 无未解决的完成门禁。

    已归档的 target Issue 不参与（与 ``progress.total`` 口径一致：归档单列）。
    完成门禁按 ``gate.release_gate(action='complete')`` 逐个 Issue 求值 ——
    ``issue_token=False``（判闸不签一次性凭证，避免留下未兑现的 token）。
    返回**全部**阻塞项（不是遇到第一条就停），每项带 ``code`` / ``detail`` /
    ``items`` / ``refs``；完成门禁类另带 ``issue_id``。
    """
    blockers: list[dict[str, Any]] = []
    scope = [
        row
        for row in target_rows
        if str(row["status"] or "").strip().lower() != version_store.VERSION_STATE_ARCHIVED
    ]
    unfinished = [
        row for row in scope if str(row["status"] or "").strip().lower() != "done"
    ]
    if unfinished:
        blockers.append(
            {
                "code": _RELEASE_BLOCKER_NOT_DONE,
                "detail": f"{len(unfinished)} 个目标 Issue 未完成（status 必须为 done）",
                "items": [
                    f"{row['issue_id']} — {str(row['status'] or '')}" for row in unfinished
                ],
                "refs": [str(row["issue_id"]) for row in unfinished],
            }
        )
    for row in scope:
        issue_id = str(row["issue_id"])
        result = gate.release_gate(
            issue_id,
            gate.ACTION_COMPLETE,
            conn=conn,
            issue_token=False,
            now_ms=now_ms,
        )
        if result.ok:
            continue
        for blocker in result.blockers:
            blockers.append(
                {
                    "code": blocker.code,
                    "issue_id": issue_id,
                    "detail": blocker.detail,
                    "items": list(blocker.items),
                    "refs": list(blocker.refs),
                }
            )
    return blockers


def _release_blocker_codes(blockers: list[dict[str, Any]]) -> list[str]:
    """阻塞码去重且保序（客户端按 codes 分支，不用扫 details）。"""
    return list(dict.fromkeys(str(item.get("code") or "") for item in blockers))


def release_version(
    credential: subjects.Credential | None,
    *,
    project_id: str,
    version_id: str,
    force: bool = False,
    reason: str = "",
    expected_revision: int | None = None,
    request_id: str = "",
    idempotency_key: str = "",
    conn: sqlite3.Connection | None = None,
    path: str | None = None,
    now_ms: int | None = None,
) -> CommandResult:
    """发布版本（``POST .../release``，``version:manage``）。

    守卫（不满足 ⇒ ``version_release_blocked`` + 可识别的阻塞详情）：

    - 目标 Issue 全部 ``done``（已归档的不计，口径同 ``progress.total``）；
    - 目标 Issue 无未解决的完成门禁（``gate.release_gate(action='complete')``）。

    ``force=True`` 只在同时给出非空 ``reason`` 时允许，并记录 ``release_forced_by``
    / ``release_reason``。**不改版本状态**（``state`` 不动）；只写 ``released_at_ms``
    / ``released_by`` / 目标 Issue 快照与审计事件 ``version.released``。
    已发布版本重复 release ⇒ 200 ``changed=False``（保留首次时间与操作者，幂等）。
    """
    project_s = str(project_id or "").strip()
    version_s = str(version_id or "").strip()
    reason_s = str(reason or "").strip()
    if not project_s or not version_s:
        return _fail(CODE_INVALID_ARGUMENT, "project_id 与 version_id 必填")
    if force and not reason_s:
        return _fail(
            CODE_INVALID_ARGUMENT,
            "强制发布必须填写 reason",
            reason="release_reason_required",
        )
    now = _now(now_ms)
    body = {
        "project_id": project_s,
        "version_id": version_s,
        "force": bool(force),
        "reason": reason_s,
    }
    flow_db.ensure_schema(path)
    try:
        with _transaction(conn, path=path) as work:
            broken = _precondition(work, "release_version")
            if broken is not None:
                return broken
            subject = _verify(
                credential,
                work,
                now_ms=now,
                project_id=project_s,
                action="version:manage",
            )
            if not subject.verified:
                return _from_subject(subject)
            row = _read_project_version(work, project_s, version_s)
            if row is None:
                return _fail(CODE_VERSION_NOT_FOUND, f"version={version_s}")
            key, early = _idem_begin(work, credential, "release_version", body, idempotency_key)
            if early is not None:
                return early
            if str(row["state"] or "") == version_store.VERSION_STATE_ARCHIVED:
                return _fail(
                    CODE_VERSION_ARCHIVED,
                    "已归档版本不能发布",
                    reason="version_archived",
                )
            current_rev = _revision_of(row)
            expected = current_rev if expected_revision is None else int(expected_revision)
            if expected != current_rev:
                return _fail(
                    CODE_VERSION_CONFLICT,
                    f"revision {expected} != {current_rev}",
                    current_revision=current_rev,
                )
            # 已发布 ⇒ 幂等读回首次事实（不覆盖 released_at_ms / released_by，不重复写事件）。
            if row["released_at_ms"] is not None:
                result = CommandResult(
                    True,
                    "",
                    200,
                    {"version": _version_projection(work, row), "changed": False},
                    revision=current_rev,
                )
                _idem_finish(work, credential, key, result)
                return result

            target_rows = _version_target_issues(work, project_s, version_s)
            blockers = _release_blockers(work, target_rows, now)
            blocker_codes = _release_blocker_codes(blockers)
            if blockers and not force:
                return _fail(
                    CODE_VERSION_RELEASE_BLOCKED,
                    "版本发布被守卫拦下",
                    blocker_codes=blocker_codes,
                    blockers=blockers,
                )

            counts = version_store.counts_for(work, project_s, [version_s]).get(
                version_s
            ) or version_store.empty_counts()
            snapshot = {
                "captured_at_ms": now,
                "version_id": version_s,
                "project_id": project_s,
                "counts": counts,
                "progress": version_store.progress_of(counts),
                "issues": [
                    {
                        "issue_id": str(item["issue_id"]),
                        "issue_key": str(item["issue_key"] or ""),
                        "title": str(item["title"] or ""),
                        "status": str(item["status"] or ""),
                    }
                    for item in target_rows
                ],
                "blockers": blockers,
            }
            forced = bool(force)
            forced_by = subject.uid if forced else ""
            forced_reason = reason_s if forced else ""
            next_rev = current_rev + 1
            work.execute(
                "UPDATE project_versions SET released_at_ms = ?, released_by = ?,"
                " release_forced_by = ?, release_reason = ?, release_snapshot_json = ?,"
                " updated_at_ms = ?, revision = ?"
                " WHERE project_id = ? AND version_id = ?",
                (
                    now,
                    subject.uid,
                    forced_by,
                    forced_reason,
                    guard.dumps(snapshot),
                    now,
                    next_rev,
                    project_s,
                    version_s,
                ),
            )
            _emit(
                work,
                "version.released",
                "version",
                version_s,
                subject=subject,
                project_id=project_s,
                before_rev=current_rev,
                after_rev=next_rev,
                payload={
                    "released_at_ms": now,
                    "released_by": subject.uid,
                    "forced": forced,
                    "forced_by": forced_by,
                    "reason": forced_reason,
                    "blocker_codes": blocker_codes,
                    "blockers": blockers,
                    "target_issues": snapshot["issues"],
                    "counts": counts,
                    "progress": snapshot["progress"],
                },
                request_id=request_id,
                idempotency_key=idempotency_key,
                now_ms=now,
            )
            updated = _read_project_version(work, project_s, version_s)
            result = CommandResult(
                True,
                "",
                200,
                {"version": _version_projection(work, updated), "changed": True},
                revision=next_rev,
            )
            _idem_finish(work, credential, key, result)
            return result
    except _Unavailable as exc:
        return _fail(CODE_INTERNAL_ERROR, str(exc))


def set_target_version(
    credential: subjects.Credential | None,
    *,
    issue_id: str,
    version_id: str,
    request_id: str = "",
    idempotency_key: str = "",
    conn: sqlite3.Connection | None = None,
    path: str | None = None,
    now_ms: int | None = None,
) -> CommandResult:
    """设置 Issue 的目标版本（``PUT /v1/issues/{issueId}/target-version``）。

    换版本保留历史：旧关联写 ``removed_at_ms``，新关联新增一行。版本必须与
    Issue 同项目；已归档版本不能作为新目标。
    """
    issue_ref = str(issue_id or "").strip()
    version_s = str(version_id or "").strip()
    if not issue_ref or not version_s:
        return _fail(CODE_INVALID_ARGUMENT, "issue_id 与 version_id 必填")
    now = _now(now_ms)
    body = {"issue_id": issue_ref, "version_id": version_s}
    flow_db.ensure_schema(path)
    try:
        with _transaction(conn, path=path) as work:
            broken = _precondition(work, "set_target_version")
            if broken is not None:
                return broken
            issue = _read_issue_ref(work, issue_ref)
            if issue is None:
                return _fail(CODE_STORY_NOT_FOUND, f"issue={issue_ref}")
            project_s = str(issue["project_id"] or "")
            subject = _verify(
                credential,
                work,
                now_ms=now,
                project_id=project_s,
                action="issue:set_target_version",
            )
            if not subject.verified:
                return _from_subject(subject)
            if str(issue["status"] or "") == "archived":
                return _fail(CODE_ISSUE_ARCHIVED, "已归档 Issue 不能改目标版本")
            version = _read_project_version(work, project_s, version_s)
            if version is None:
                return _fail(CODE_VERSION_NOT_FOUND, f"version={version_s}")
            if str(version["state"] or "") == version_store.VERSION_STATE_ARCHIVED:
                return _fail(
                    CODE_VERSION_ARCHIVED,
                    "已归档版本不能作为目标版本",
                    reason="version_archived",
                )
            key, early = _idem_begin(work, credential, "set_target_version", body, idempotency_key)
            if early is not None:
                return early

            current = _current_target(work, str(issue["id"]))
            if current is not None and str(current["version_id"]) == version_s:
                result = CommandResult(
                    True,
                    "",
                    200,
                    {
                        "issue_id": str(issue["id"]),
                        "target_version": _target_projection(current),
                        "changed": False,
                    },
                    revision=0,
                )
                _idem_finish(work, credential, key, result)
                return result

            old_version_id = str(current["version_id"]) if current is not None else ""
            if current is not None:
                work.execute(
                    "UPDATE issue_versions SET removed_at_ms = ?, removed_by = ?"
                    " WHERE id = ?",
                    (now, subject.uid, int(current["link_id"])),
                )
            work.execute(
                "INSERT INTO issue_versions"
                " (issue_id, version_id, relation, added_at_ms, added_by)"
                " VALUES (?, ?, 'target', ?, ?)",
                (str(issue["id"]), version_s, now, subject.uid),
            )
            _emit(
                work,
                "issue.target_version_changed",
                "issue",
                str(issue["id"]),
                subject=subject,
                project_id=project_s,
                payload={"from": old_version_id, "to": version_s},
                request_id=request_id,
                idempotency_key=idempotency_key,
                now_ms=now,
            )
            result = CommandResult(
                True,
                "",
                200,
                {
                    "issue_id": str(issue["id"]),
                    "target_version": _target_projection(version),
                    "changed": True,
                },
                revision=0,
            )
            _idem_finish(work, credential, key, result)
            return result
    except sqlite3.IntegrityError as exc:
        return _fail(
            CODE_VERSION_STATE_CONFLICT,
            f"目标版本约束冲突：{exc}",
            reason="target_already_set",
        )
    except _Unavailable as exc:
        return _fail(CODE_INTERNAL_ERROR, str(exc))


def clear_target_version(
    credential: subjects.Credential | None,
    *,
    issue_id: str,
    request_id: str = "",
    idempotency_key: str = "",
    conn: sqlite3.Connection | None = None,
    path: str | None = None,
    now_ms: int | None = None,
) -> CommandResult:
    """清空 Issue 的目标版本（``DELETE /v1/issues/{issueId}/target-version``）。"""
    issue_ref = str(issue_id or "").strip()
    if not issue_ref:
        return _fail(CODE_INVALID_ARGUMENT, "issue_id 必填")
    now = _now(now_ms)
    body = {"issue_id": issue_ref}
    flow_db.ensure_schema(path)
    try:
        with _transaction(conn, path=path) as work:
            broken = _precondition(work, "clear_target_version")
            if broken is not None:
                return broken
            issue = _read_issue_ref(work, issue_ref)
            if issue is None:
                return _fail(CODE_STORY_NOT_FOUND, f"issue={issue_ref}")
            project_s = str(issue["project_id"] or "")
            subject = _verify(
                credential,
                work,
                now_ms=now,
                project_id=project_s,
                action="issue:set_target_version",
            )
            if not subject.verified:
                return _from_subject(subject)
            if str(issue["status"] or "") == "archived":
                return _fail(CODE_ISSUE_ARCHIVED, "已归档 Issue 不能改目标版本")
            key, early = _idem_begin(work, credential, "clear_target_version", body, idempotency_key)
            if early is not None:
                return early
            current = _current_target(work, str(issue["id"]))
            if current is None:
                result = CommandResult(
                    True,
                    "",
                    200,
                    {"issue_id": str(issue["id"]), "target_version": None, "changed": False},
                    revision=0,
                )
                _idem_finish(work, credential, key, result)
                return result
            work.execute(
                "UPDATE issue_versions SET removed_at_ms = ?, removed_by = ?"
                " WHERE id = ?",
                (now, subject.uid, int(current["link_id"])),
            )
            _emit(
                work,
                "issue.target_version_changed",
                "issue",
                str(issue["id"]),
                subject=subject,
                project_id=project_s,
                payload={"from": str(current["version_id"]), "to": ""},
                request_id=request_id,
                idempotency_key=idempotency_key,
                now_ms=now,
            )
            result = CommandResult(
                True,
                "",
                200,
                {"issue_id": str(issue["id"]), "target_version": None, "changed": True},
                revision=0,
            )
            _idem_finish(work, credential, key, result)
            return result
    except _Unavailable as exc:
        return _fail(CODE_INTERNAL_ERROR, str(exc))


# ══════════════════════════════════════════════════════════════════════════
# ①c project sprints（0.7.2 · 迁移 070 · §八：时间承诺轴，与 Version 交付轴分开）
# ══════════════════════════════════════════════════════════════════════════

#: 换 Sprint / 清空 Sprint 时写事件的名字（与 automation 目录逐字一致）。
ACTION_ISSUE_SPRINT_CHANGED = "issue.sprint_changed"


def _read_sprint(
    conn: sqlite3.Connection, project_id: str, sprint_id: str
) -> sqlite3.Row | None:
    """``project_sprints`` 单行（**按项目限定**：别的项目的 Sprint 查不到 ⇒ 404）。"""
    return conn.execute(
        "SELECT * FROM project_sprints WHERE project_id = ? AND sprint_id = ?",
        (str(project_id), str(sprint_id)),
    ).fetchone()


def _sprint_projection(conn: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
    """Sprint 行 + 实时计数 → 对外投影（列表与详情同一份）。"""
    counts = sprint_store.counts_for(
        conn, str(row["project_id"]), [str(row["sprint_id"])]
    )
    return sprint_store.sprint_row(row, counts.get(str(row["sprint_id"])))


def _sprint_summary(row: sqlite3.Row) -> dict[str, Any]:
    """Issue 响应里的 Sprint 摘要（与详情投影同源，字段子集）。"""
    return {
        "sprint_id": str(row["sprint_id"] or ""),
        "name": str(row["name"] or ""),
        "state": str(row["state"] or sprint_store.SPRINT_STATE_PLANNED),
        "starts_at_ms": int(row["starts_at_ms"]) if row["starts_at_ms"] is not None else None,
        "ends_at_ms": int(row["ends_at_ms"]) if row["ends_at_ms"] is not None else None,
        "goal": str(row["goal"] or ""),
    }


def _current_issue_sprint(conn: sqlite3.Connection, issue_id: str) -> sqlite3.Row | None:
    """Issue 当前有效的 Sprint 成员关系（``removed_at_ms IS NULL`` 至多一条）。"""
    return conn.execute(
        "SELECT isp.id AS link_id, sp.sprint_id AS sprint_id, sp.name AS name,"
        " sp.state AS state, sp.starts_at_ms AS starts_at_ms,"
        " sp.ends_at_ms AS ends_at_ms, sp.goal AS goal"
        " FROM issue_sprints isp"
        " JOIN project_sprints sp ON sp.sprint_id = isp.sprint_id"
        " WHERE isp.issue_id = ? AND isp.removed_at_ms IS NULL"
        " LIMIT 1",
        (str(issue_id),),
    ).fetchone()


def _sprint_writes_disabled(conn: sqlite3.Connection, project_id: str) -> CommandResult | None:
    """项目开关 ``off`` ⇒ 403 ``sprint_disabled``（读面不分叉，只有写命令被拦）。

    判定顺序纪律（§8.5）：调用点必须先做完成员 / 角色核验（404 / 403
    ``forbidden_role``）再调本函数 —— 不让非成员借错误码探测开关状态。
    """
    if sprint_store.project_sprint_mode(conn, project_id) == sprint_store.SPRINT_MODE_ON:
        return None
    return _fail(
        CODE_SPRINT_DISABLED,
        "项目未启用 Sprint（projects.sprint_mode=off）",
        reason="sprint_disabled",
    )


def create_sprint(
    credential: subjects.Credential | None,
    *,
    project_id: str,
    name: str,
    goal: str = "",
    starts_at_ms: int | None = None,
    ends_at_ms: int | None = None,
    request_id: str = "",
    idempotency_key: str = "",
    conn: sqlite3.Connection | None = None,
    path: str | None = None,
    now_ms: int | None = None,
) -> CommandResult:
    """建项目 Sprint（``POST /v1/projects/{projectId}/sprints``，``sprint:manage``）。

    一律从 ``planned`` 开始（``active`` 只能由显式 ``start`` 产生）。
    同项目重名 ⇒ 400 ``invalid_argument`` + ``details.reason=duplicate_sprint_name``
    （部分唯一索引兜底并发）；时间窗 ``ends_at_ms >= starts_at_ms``，违反 ⇒ 400
    ``invalid_sprint_window``。项目开关 ``off`` ⇒ 403 ``sprint_disabled``。
    """
    project_s = str(project_id or "").strip()
    name_s = str(name or "").strip()
    goal_s = str(goal or "")
    if not project_s or not name_s:
        return _fail(CODE_INVALID_ARGUMENT, "project_id 与 name 必填")
    try:
        start_ms = _version_ms(starts_at_ms, "starts_at_ms")
        end_ms = _version_ms(ends_at_ms, "ends_at_ms")
    except ValueError as exc:
        return _fail(CODE_INVALID_ARGUMENT, str(exc))
    if start_ms is not None and end_ms is not None and end_ms < start_ms:
        return _fail(
            CODE_INVALID_ARGUMENT,
            "ends_at_ms 不能早于 starts_at_ms",
            reason="invalid_sprint_window",
        )

    now = _now(now_ms)
    body = {
        "project_id": project_s,
        "name": name_s,
        "goal": goal_s,
        "starts_at_ms": start_ms,
        "ends_at_ms": end_ms,
    }
    flow_db.ensure_schema(path)
    try:
        with _transaction(conn, path=path) as work:
            broken = _precondition(work, "create_sprint")
            if broken is not None:
                return broken
            subject = _verify(
                credential,
                work,
                now_ms=now,
                project_id=project_s,
                action="sprint:manage",
            )
            if not subject.verified:
                return _from_subject(subject)
            if not _project_exists(work, project_s):
                return _fail(CODE_PROJECT_NOT_FOUND, f"project={project_s}")
            disabled = _sprint_writes_disabled(work, project_s)
            if disabled is not None:
                return disabled
            key, early = _idem_begin(work, credential, "create_sprint", body, idempotency_key)
            if early is not None:
                return early
            if work.execute(
                "SELECT 1 FROM project_sprints WHERE project_id = ? AND name = ?",
                (project_s, name_s),
            ).fetchone() is not None:
                return _fail(
                    CODE_INVALID_ARGUMENT,
                    f"同名 Sprint 已存在：{name_s}",
                    reason="duplicate_sprint_name",
                )

            sprint_id = f"spr-{uuid.uuid4().hex[:8]}"
            sequence = int(
                work.execute(
                    "SELECT COALESCE(MAX(sequence), 0) + 1 FROM project_sprints"
                    " WHERE project_id = ?",
                    (project_s,),
                ).fetchone()[0]
                or 1
            )
            work.execute(
                "INSERT INTO project_sprints"
                " (sprint_id, project_id, name, goal, state, starts_at_ms, ends_at_ms,"
                "  sequence, created_by, created_at_ms, updated_at_ms, revision)"
                " VALUES (?, ?, ?, ?, 'planned', ?, ?, ?, ?, ?, ?, 0)",
                (
                    sprint_id,
                    project_s,
                    name_s,
                    goal_s,
                    start_ms,
                    end_ms,
                    sequence,
                    subject.uid,
                    now,
                    now,
                ),
            )
            _emit(
                work,
                "sprint.created",
                "sprint",
                sprint_id,
                subject=subject,
                project_id=project_s,
                after_rev=0,
                payload={
                    "name": name_s,
                    "state": sprint_store.SPRINT_STATE_PLANNED,
                    "starts_at_ms": start_ms,
                    "ends_at_ms": end_ms,
                    "goal": goal_s,
                },
                request_id=request_id,
                idempotency_key=idempotency_key,
                now_ms=now,
            )
            row = _read_sprint(work, project_s, sprint_id)
            result = CommandResult(
                True,
                "",
                201,
                {"sprint": _sprint_projection(work, row), "changed": True},
                revision=0,
            )
            _idem_finish(work, credential, key, result)
            return result
    except sqlite3.IntegrityError as exc:
        return _fail(
            CODE_INVALID_ARGUMENT,
            f"Sprint 约束冲突：{exc}",
            reason="duplicate_sprint_name",
        )
    except _Unavailable as exc:
        return _fail(CODE_INTERNAL_ERROR, str(exc))


def update_sprint(
    credential: subjects.Credential | None,
    *,
    project_id: str,
    sprint_id: str,
    name: str | None = None,
    goal: str | None = None,
    starts_at_ms: int | None = None,
    ends_at_ms: int | None = None,
    clear_starts_at_ms: bool = False,
    clear_ends_at_ms: bool = False,
    expected_revision: int | None = None,
    request_id: str = "",
    idempotency_key: str = "",
    conn: sqlite3.Connection | None = None,
    path: str | None = None,
    now_ms: int | None = None,
) -> CommandResult:
    """改 Sprint 的计划字段（``PATCH .../sprints/{sprintId}``，``sprint:manage``）。

    只改 ``name`` / ``goal`` / 时间窗（清空走 ``clear_starts_at_ms`` /
    ``clear_ends_at_ms``，同一请求同时给值又给 clear ⇒ 400）。状态与
    ``closed_at_ms`` / ``closed_by`` / ``close_reason`` 不在这里改：状态只走
    ``start`` / ``close``；``closed`` 的 Sprint 只读 ⇒ 409 ``sprint_closed``。
    """
    project_s = str(project_id or "").strip()
    sprint_s = str(sprint_id or "").strip()
    if not project_s or not sprint_s:
        return _fail(CODE_INVALID_ARGUMENT, "project_id 与 sprint_id 必填")
    if name is not None and not str(name).strip():
        return _fail(CODE_INVALID_ARGUMENT, "name 不能为空")
    if clear_starts_at_ms and starts_at_ms is not None:
        return _fail(
            CODE_INVALID_ARGUMENT,
            "starts_at_ms 与 clear_starts_at_ms 不能同时给出",
            reason="sprint_window_conflict",
        )
    if clear_ends_at_ms and ends_at_ms is not None:
        return _fail(
            CODE_INVALID_ARGUMENT,
            "ends_at_ms 与 clear_ends_at_ms 不能同时给出",
            reason="sprint_window_conflict",
        )
    try:
        start_arg = _version_ms(starts_at_ms, "starts_at_ms")
        end_arg = _version_ms(ends_at_ms, "ends_at_ms")
    except ValueError as exc:
        return _fail(CODE_INVALID_ARGUMENT, str(exc))

    now = _now(now_ms)
    body = {
        "project_id": project_s,
        "sprint_id": sprint_s,
        "name": name,
        "goal": goal,
        "starts_at_ms": start_arg,
        "ends_at_ms": end_arg,
        "clear_starts_at_ms": bool(clear_starts_at_ms),
        "clear_ends_at_ms": bool(clear_ends_at_ms),
    }
    flow_db.ensure_schema(path)
    try:
        with _transaction(conn, path=path) as work:
            broken = _precondition(work, "update_sprint")
            if broken is not None:
                return broken
            subject = _verify(
                credential,
                work,
                now_ms=now,
                project_id=project_s,
                action="sprint:manage",
            )
            if not subject.verified:
                return _from_subject(subject)
            row = _read_sprint(work, project_s, sprint_s)
            if row is None:
                return _fail(CODE_SPRINT_NOT_FOUND, f"sprint={sprint_s}")
            disabled = _sprint_writes_disabled(work, project_s)
            if disabled is not None:
                return disabled
            key, early = _idem_begin(work, credential, "update_sprint", body, idempotency_key)
            if early is not None:
                return early
            if str(row["state"] or "") == sprint_store.SPRINT_STATE_CLOSED:
                return _fail(
                    CODE_SPRINT_CLOSED,
                    "已关闭 Sprint 只读",
                    reason="sprint_closed",
                )

            current_rev = _revision_of(row)
            expected = current_rev if expected_revision is None else int(expected_revision)
            if expected != current_rev:
                return _fail(
                    CODE_SPRINT_CONFLICT,
                    f"revision {expected} != {current_rev}",
                    current_revision=current_rev,
                )

            sets: list[str] = []
            params: list[Any] = []
            changed_fields: list[str] = []

            def _set(column: str, value: Any, field: str) -> None:
                if value != row[column]:
                    sets.append(f"{column} = ?")
                    params.append(value)
                    changed_fields.append(field)

            if name is not None:
                _set("name", str(name).strip(), "name")
            if goal is not None:
                _set("goal", str(goal), "goal")

            new_start = None if clear_starts_at_ms else (
                start_arg if start_arg is not None else row["starts_at_ms"]
            )
            new_end = None if clear_ends_at_ms else (
                end_arg if end_arg is not None else row["ends_at_ms"]
            )
            if new_start is not None and new_end is not None and int(new_end) < int(new_start):
                return _fail(
                    CODE_INVALID_ARGUMENT,
                    "ends_at_ms 不能早于 starts_at_ms",
                    reason="invalid_sprint_window",
                )
            if clear_starts_at_ms:
                _set("starts_at_ms", None, "starts_at_ms")
            elif start_arg is not None:
                _set("starts_at_ms", start_arg, "starts_at_ms")
            if clear_ends_at_ms:
                _set("ends_at_ms", None, "ends_at_ms")
            elif end_arg is not None:
                _set("ends_at_ms", end_arg, "ends_at_ms")

            if not changed_fields:
                result = CommandResult(
                    True,
                    "",
                    200,
                    {"sprint": _sprint_projection(work, row), "changed": False},
                    revision=current_rev,
                )
                _idem_finish(work, credential, key, result)
                return result

            next_rev = current_rev + 1
            work.execute(
                f"UPDATE project_sprints SET {', '.join(sets)},"
                " updated_at_ms = ?, revision = ?"
                " WHERE project_id = ? AND sprint_id = ?",
                (*params, now, next_rev, project_s, sprint_s),
            )
            _emit(
                work,
                "sprint.updated",
                "sprint",
                sprint_s,
                subject=subject,
                project_id=project_s,
                before_rev=current_rev,
                after_rev=next_rev,
                payload={"fields": changed_fields},
                request_id=request_id,
                idempotency_key=idempotency_key,
                now_ms=now,
            )
            updated = _read_sprint(work, project_s, sprint_s)
            result = CommandResult(
                True,
                "",
                200,
                {"sprint": _sprint_projection(work, updated), "changed": True},
                revision=next_rev,
            )
            _idem_finish(work, credential, key, result)
            return result
    except sqlite3.IntegrityError as exc:
        return _fail(
            CODE_INVALID_ARGUMENT,
            f"Sprint 约束冲突：{exc}",
            reason="duplicate_sprint_name",
        )
    except _Unavailable as exc:
        return _fail(CODE_INTERNAL_ERROR, str(exc))


def start_sprint(
    credential: subjects.Credential | None,
    *,
    project_id: str,
    sprint_id: str,
    expected_revision: int | None = None,
    request_id: str = "",
    idempotency_key: str = "",
    conn: sqlite3.Connection | None = None,
    path: str | None = None,
    now_ms: int | None = None,
) -> CommandResult:
    """把 Sprint 从 ``planned`` 迁到 ``active``（``POST .../start``）。

    不做时间自动迁移（到了 ``starts_at_ms`` 也要有人显式启动）。同项目最多一个
    ``active``：已有别的 active ⇒ 409 ``sprint_state_conflict`` +
    ``details.current_sprint_id``；并发两个 start 由 ``idx_ps_one_active`` 兜底，
    失败方拿同一个 409。已经 active ⇒ 200 ``changed=false``（幂等，不写事件）。
    """
    project_s = str(project_id or "").strip()
    sprint_s = str(sprint_id or "").strip()
    if not project_s or not sprint_s:
        return _fail(CODE_INVALID_ARGUMENT, "project_id 与 sprint_id 必填")
    now = _now(now_ms)
    body = {"project_id": project_s, "sprint_id": sprint_s}
    flow_db.ensure_schema(path)
    try:
        with _transaction(conn, path=path) as work:
            broken = _precondition(work, "start_sprint")
            if broken is not None:
                return broken
            subject = _verify(
                credential,
                work,
                now_ms=now,
                project_id=project_s,
                action="sprint:manage",
            )
            if not subject.verified:
                return _from_subject(subject)
            row = _read_sprint(work, project_s, sprint_s)
            if row is None:
                return _fail(CODE_SPRINT_NOT_FOUND, f"sprint={sprint_s}")
            disabled = _sprint_writes_disabled(work, project_s)
            if disabled is not None:
                return disabled
            key, early = _idem_begin(work, credential, "start_sprint", body, idempotency_key)
            if early is not None:
                return early
            state = str(row["state"] or "")
            if state == sprint_store.SPRINT_STATE_CLOSED:
                return _fail(
                    CODE_SPRINT_CLOSED,
                    "已关闭 Sprint 不能启动",
                    reason="sprint_closed",
                )
            current_rev = _revision_of(row)
            expected = current_rev if expected_revision is None else int(expected_revision)
            if expected != current_rev:
                return _fail(
                    CODE_SPRINT_CONFLICT,
                    f"revision {expected} != {current_rev}",
                    current_revision=current_rev,
                )
            if state == sprint_store.SPRINT_STATE_ACTIVE:
                result = CommandResult(
                    True,
                    "",
                    200,
                    {"sprint": _sprint_projection(work, row), "changed": False},
                    revision=current_rev,
                )
                _idem_finish(work, credential, key, result)
                return result

            active = work.execute(
                "SELECT sprint_id FROM project_sprints"
                " WHERE project_id = ? AND state = 'active' LIMIT 1",
                (project_s,),
            ).fetchone()
            if active is not None and str(active["sprint_id"]) != sprint_s:
                return _fail(
                    CODE_SPRINT_STATE_CONFLICT,
                    "项目已有进行中的 Sprint；请先关闭它",
                    reason="active_exists",
                    current_sprint_id=str(active["sprint_id"]),
                )

            next_rev = current_rev + 1
            work.execute(
                "UPDATE project_sprints SET state = 'active', updated_at_ms = ?,"
                " revision = ? WHERE project_id = ? AND sprint_id = ?",
                (now, next_rev, project_s, sprint_s),
            )
            _emit(
                work,
                "sprint.started",
                "sprint",
                sprint_s,
                subject=subject,
                project_id=project_s,
                before_rev=current_rev,
                after_rev=next_rev,
                payload={"from": state, "to": sprint_store.SPRINT_STATE_ACTIVE},
                request_id=request_id,
                idempotency_key=idempotency_key,
                now_ms=now,
            )
            updated = _read_sprint(work, project_s, sprint_s)
            result = CommandResult(
                True,
                "",
                200,
                {"sprint": _sprint_projection(work, updated), "changed": True},
                revision=next_rev,
            )
            _idem_finish(work, credential, key, result)
            return result
    except sqlite3.IntegrityError as exc:
        return _fail(
            CODE_SPRINT_STATE_CONFLICT,
            f"进行中 Sprint 唯一约束冲突：{exc}",
            reason="active_exists",
        )
    except _Unavailable as exc:
        return _fail(CODE_INTERNAL_ERROR, str(exc))


def close_sprint(
    credential: subjects.Credential | None,
    *,
    project_id: str,
    sprint_id: str,
    force: bool = False,
    reason: str = "",
    expected_revision: int | None = None,
    request_id: str = "",
    idempotency_key: str = "",
    conn: sqlite3.Connection | None = None,
    path: str | None = None,
    now_ms: int | None = None,
) -> CommandResult:
    """关闭 Sprint（``POST .../close``，``sprint:manage``）。

    允许 ``planned → closed`` 与 ``active → closed``；已经 closed ⇒ 200
    ``changed=false``（保留首次 ``closed_at_ms`` / ``closed_by``）。守卫与 Version
    归档同口径：有效成员里还有未完成 Issue（``status NOT IN ('done','archived')``
    且未软删）⇒ 409 ``sprint_has_open_issues``；``force=true`` 必须同时给非空
    ``reason``（否则 400 ``close_reason_required``）。**关闭不批量移除成员关系**
    （``issue_sprints.removed_at_ms`` 保持 ``NULL``）。
    """
    project_s = str(project_id or "").strip()
    sprint_s = str(sprint_id or "").strip()
    reason_s = str(reason or "").strip()
    if not project_s or not sprint_s:
        return _fail(CODE_INVALID_ARGUMENT, "project_id 与 sprint_id 必填")
    if force and not reason_s:
        return _fail(
            CODE_INVALID_ARGUMENT,
            "强制关闭必须填写 reason",
            reason="close_reason_required",
        )
    now = _now(now_ms)
    body = {"project_id": project_s, "sprint_id": sprint_s, "force": bool(force)}
    flow_db.ensure_schema(path)
    try:
        with _transaction(conn, path=path) as work:
            broken = _precondition(work, "close_sprint")
            if broken is not None:
                return broken
            subject = _verify(
                credential,
                work,
                now_ms=now,
                project_id=project_s,
                action="sprint:manage",
            )
            if not subject.verified:
                return _from_subject(subject)
            row = _read_sprint(work, project_s, sprint_s)
            if row is None:
                return _fail(CODE_SPRINT_NOT_FOUND, f"sprint={sprint_s}")
            disabled = _sprint_writes_disabled(work, project_s)
            if disabled is not None:
                return disabled
            key, early = _idem_begin(work, credential, "close_sprint", body, idempotency_key)
            if early is not None:
                return early
            current_rev = _revision_of(row)
            expected = current_rev if expected_revision is None else int(expected_revision)
            if expected != current_rev:
                return _fail(
                    CODE_SPRINT_CONFLICT,
                    f"revision {expected} != {current_rev}",
                    current_revision=current_rev,
                )
            if str(row["state"] or "") == sprint_store.SPRINT_STATE_CLOSED:
                result = CommandResult(
                    True,
                    "",
                    200,
                    {"sprint": _sprint_projection(work, row), "changed": False},
                    revision=current_rev,
                )
                _idem_finish(work, credential, key, result)
                return result

            open_count = int(
                work.execute(
                    "SELECT COUNT(*) FROM issue_sprints isp"
                    " JOIN issues s ON s.id = isp.issue_id"
                    " WHERE isp.sprint_id = ? AND isp.removed_at_ms IS NULL"
                    "   AND s.deleted_at_ms IS NULL"
                    "   AND s.status NOT IN ('done', 'archived')",
                    (sprint_s,),
                ).fetchone()[0]
                or 0
            )
            if open_count and not force:
                return _fail(
                    CODE_SPRINT_HAS_OPEN_ISSUES,
                    "Sprint 还有未完成的成员 Issue",
                    open_issue_count=open_count,
                )

            next_rev = current_rev + 1
            work.execute(
                "UPDATE project_sprints SET state = 'closed', closed_at_ms = ?,"
                " closed_by = ?, close_reason = ?, updated_at_ms = ?, revision = ?"
                " WHERE project_id = ? AND sprint_id = ?",
                (now, subject.uid, reason_s, now, next_rev, project_s, sprint_s),
            )
            _emit(
                work,
                "sprint.closed",
                "sprint",
                sprint_s,
                subject=subject,
                project_id=project_s,
                before_rev=current_rev,
                after_rev=next_rev,
                payload={
                    "from": str(row["state"] or ""),
                    "to": sprint_store.SPRINT_STATE_CLOSED,
                    "open_issue_count": open_count,
                    "forced": bool(force),
                    "reason": reason_s,
                },
                request_id=request_id,
                idempotency_key=idempotency_key,
                now_ms=now,
            )
            updated = _read_sprint(work, project_s, sprint_s)
            result = CommandResult(
                True,
                "",
                200,
                {"sprint": _sprint_projection(work, updated), "changed": True},
                revision=next_rev,
            )
            _idem_finish(work, credential, key, result)
            return result
    except _Unavailable as exc:
        return _fail(CODE_INTERNAL_ERROR, str(exc))


def set_issue_sprint(
    credential: subjects.Credential | None,
    *,
    issue_id: str,
    sprint_id: str,
    request_id: str = "",
    idempotency_key: str = "",
    conn: sqlite3.Connection | None = None,
    path: str | None = None,
    now_ms: int | None = None,
) -> CommandResult:
    """设置 Issue 的 Sprint（``PUT /v1/issues/{issueId}/sprint``，``issue:set_sprint``）。

    按 **Issue 所属项目**查 Sprint（别的项目的 / 不存在 ⇒ 404 ``sprint_not_found``，
    不泄露存在性）；已 closed ⇒ 409 ``sprint_closed``；Issue 已归档 ⇒ 409
    ``issue_archived``；项目开关 ``off`` ⇒ 403 ``sprint_disabled``。已经是当前
    Sprint ⇒ 200 ``changed=false``（不写新行、不写事件）；换 Sprint 时旧行写
    ``removed_at_ms`` / ``removed_by`` + 新增一行 + 事件 ``issue.sprint_changed``。
    """
    issue_ref = str(issue_id or "").strip()
    sprint_s = str(sprint_id or "").strip()
    if not issue_ref or not sprint_s:
        return _fail(CODE_INVALID_ARGUMENT, "issue_id 与 sprint_id 必填")
    now = _now(now_ms)
    body = {"issue_id": issue_ref, "sprint_id": sprint_s}
    flow_db.ensure_schema(path)
    try:
        with _transaction(conn, path=path) as work:
            broken = _precondition(work, "set_issue_sprint")
            if broken is not None:
                return broken
            issue = _read_issue_ref(work, issue_ref)
            if issue is None:
                return _fail(CODE_STORY_NOT_FOUND, f"issue={issue_ref}")
            project_s = str(issue["project_id"] or "")
            subject = _verify(
                credential,
                work,
                now_ms=now,
                project_id=project_s,
                action="issue:set_sprint",
            )
            if not subject.verified:
                return _from_subject(subject)
            if str(issue["status"] or "") == "archived":
                return _fail(CODE_ISSUE_ARCHIVED, "已归档 Issue 不能改 Sprint")
            sprint = _read_sprint(work, project_s, sprint_s)
            if sprint is None:
                return _fail(CODE_SPRINT_NOT_FOUND, f"sprint={sprint_s}")
            if str(sprint["state"] or "") == sprint_store.SPRINT_STATE_CLOSED:
                return _fail(
                    CODE_SPRINT_CLOSED,
                    "已关闭 Sprint 不能作为归属目标",
                    reason="sprint_closed",
                )
            disabled = _sprint_writes_disabled(work, project_s)
            if disabled is not None:
                return disabled
            key, early = _idem_begin(work, credential, "set_issue_sprint", body, idempotency_key)
            if early is not None:
                return early

            current = _current_issue_sprint(work, str(issue["id"]))
            if current is not None and str(current["sprint_id"]) == sprint_s:
                result = CommandResult(
                    True,
                    "",
                    200,
                    {
                        "issue_id": str(issue["id"]),
                        "sprint": _sprint_summary(current),
                        "changed": False,
                    },
                    revision=0,
                )
                _idem_finish(work, credential, key, result)
                return result

            old_sprint_id = str(current["sprint_id"]) if current is not None else ""
            if current is not None:
                work.execute(
                    "UPDATE issue_sprints SET removed_at_ms = ?, removed_by = ?"
                    " WHERE id = ?",
                    (now, subject.uid, int(current["link_id"])),
                )
            work.execute(
                "INSERT INTO issue_sprints"
                " (issue_id, sprint_id, added_at_ms, added_by)"
                " VALUES (?, ?, ?, ?)",
                (str(issue["id"]), sprint_s, now, subject.uid),
            )
            _emit(
                work,
                ACTION_ISSUE_SPRINT_CHANGED,
                "issue",
                str(issue["id"]),
                subject=subject,
                project_id=project_s,
                payload={"from": old_sprint_id, "to": sprint_s},
                request_id=request_id,
                idempotency_key=idempotency_key,
                now_ms=now,
            )
            result = CommandResult(
                True,
                "",
                200,
                {
                    "issue_id": str(issue["id"]),
                    "sprint": _sprint_summary(sprint),
                    "changed": True,
                },
                revision=0,
            )
            _idem_finish(work, credential, key, result)
            return result
    except sqlite3.IntegrityError as exc:
        return _fail(
            CODE_SPRINT_STATE_CONFLICT,
            f"Sprint 成员关系约束冲突：{exc}",
            reason="sprint_link_conflict",
        )
    except _Unavailable as exc:
        return _fail(CODE_INTERNAL_ERROR, str(exc))


def clear_issue_sprint(
    credential: subjects.Credential | None,
    *,
    issue_id: str,
    request_id: str = "",
    idempotency_key: str = "",
    conn: sqlite3.Connection | None = None,
    path: str | None = None,
    now_ms: int | None = None,
) -> CommandResult:
    """清空 Issue 的 Sprint（``DELETE /v1/issues/{issueId}/sprint``）。

    没有有效成员 ⇒ 200 ``changed=false``；否则写 ``removed_at_ms`` / ``removed_by``
    并写事件 ``issue.sprint_changed``（``to`` 为空串）。已关闭 Sprint 的成员关系
    仍可清空（清的是 Issue 的当前归属）。项目开关 ``off`` ⇒ 403 ``sprint_disabled``。
    """
    issue_ref = str(issue_id or "").strip()
    if not issue_ref:
        return _fail(CODE_INVALID_ARGUMENT, "issue_id 必填")
    now = _now(now_ms)
    body = {"issue_id": issue_ref}
    flow_db.ensure_schema(path)
    try:
        with _transaction(conn, path=path) as work:
            broken = _precondition(work, "clear_issue_sprint")
            if broken is not None:
                return broken
            issue = _read_issue_ref(work, issue_ref)
            if issue is None:
                return _fail(CODE_STORY_NOT_FOUND, f"issue={issue_ref}")
            project_s = str(issue["project_id"] or "")
            subject = _verify(
                credential,
                work,
                now_ms=now,
                project_id=project_s,
                action="issue:set_sprint",
            )
            if not subject.verified:
                return _from_subject(subject)
            if str(issue["status"] or "") == "archived":
                return _fail(CODE_ISSUE_ARCHIVED, "已归档 Issue 不能改 Sprint")
            disabled = _sprint_writes_disabled(work, project_s)
            if disabled is not None:
                return disabled
            key, early = _idem_begin(work, credential, "clear_issue_sprint", body, idempotency_key)
            if early is not None:
                return early
            current = _current_issue_sprint(work, str(issue["id"]))
            if current is None:
                result = CommandResult(
                    True,
                    "",
                    200,
                    {"issue_id": str(issue["id"]), "sprint": None, "changed": False},
                    revision=0,
                )
                _idem_finish(work, credential, key, result)
                return result
            work.execute(
                "UPDATE issue_sprints SET removed_at_ms = ?, removed_by = ?"
                " WHERE id = ?",
                (now, subject.uid, int(current["link_id"])),
            )
            _emit(
                work,
                ACTION_ISSUE_SPRINT_CHANGED,
                "issue",
                str(issue["id"]),
                subject=subject,
                project_id=project_s,
                payload={"from": str(current["sprint_id"]), "to": ""},
                request_id=request_id,
                idempotency_key=idempotency_key,
                now_ms=now,
            )
            result = CommandResult(
                True,
                "",
                200,
                {"issue_id": str(issue["id"]), "sprint": None, "changed": True},
                revision=0,
            )
            _idem_finish(work, credential, key, result)
            return result
    except _Unavailable as exc:
        return _fail(CODE_INTERNAL_ERROR, str(exc))


# ══════════════════════════════════════════════════════════════════════════
# ② dispatch（派发 / 改派）
# ══════════════════════════════════════════════════════════════════════════

#: 一批最多删多少条（显式 ID 模式）。超过就让客户端分批，避免一条请求里塞进
#: 上千个占位符，也避免把「误传整个项目」变成一次不可控的长事务。
_MAX_BATCH_DELETE_ISSUES = 200


def _issue_active_count(conn: sqlite3.Connection, project_id: str) -> int:
    """项目内**未软删** Issue 数（与读面 ``deleted_at_ms IS NULL`` 同口径）。"""
    soft = "deleted_at_ms" in guard.table_columns(conn, "issues")
    where = " WHERE project_id = ?" + (" AND deleted_at_ms IS NULL" if soft else "")
    row = conn.execute("SELECT COUNT(*) FROM issues" + where, (project_id,)).fetchone()
    return int(row[0] or 0) if row is not None else 0


def _purge_issue_rows(conn: sqlite3.Connection, issue_id: str) -> None:
    """物理删除一条 Issue 及其直接附属行（与 ``db.delete_issue`` 的老库路径一致）。

    ``issue_versions`` / ``issue_phase_approvals`` 在现行 schema 里有
    ``ON DELETE CASCADE``；这里仍显式删一遍，避免依赖连接上的
    ``PRAGMA foreign_keys`` 是否被调用方打开。
    """
    for table in ("flow_progress_log", "flow_bugs"):
        if guard.has_table(conn, table):
            conn.execute(f"DELETE FROM {table} WHERE issue_id = ?", (issue_id,))
    for table in ("flow_tasks", "flow_phases"):
        if guard.has_table(conn, table):
            conn.execute(f"DELETE FROM {table} WHERE issue_id = ?", (issue_id,))
    if guard.has_table(conn, "issue_versions"):
        conn.execute("DELETE FROM issue_versions WHERE issue_id = ?", (issue_id,))
    if guard.has_table(conn, "gate_tokens"):
        conn.execute("DELETE FROM gate_tokens WHERE issue_id = ?", (issue_id,))
    if guard.has_table(conn, "issue_phase_approvals"):
        conn.execute("DELETE FROM issue_phase_approvals WHERE issue_id = ?", (issue_id,))
    if guard.has_table(conn, "issue_approvals"):
        conn.execute("DELETE FROM issue_approvals WHERE issue_id = ?", (issue_id,))
    conn.execute("DELETE FROM issues WHERE id = ?", (issue_id,))


def batch_delete_issues(
    credential: subjects.Credential | None,
    *,
    project_id: str,
    issue_ids: list[str] | None = None,
    all_issues: bool = False,
    expected_count: int | None = None,
    reason: str = "",
    request_id: str = "",
    idempotency_key: str = "",
    conn: sqlite3.Connection | None = None,
    path: str | None = None,
    now_ms: int | None = None,
    approval_meta: dict[str, Any] | None = None,
) -> CommandResult:
    """批量删除项目内 Issue（``POST /v1/projects/{projectId}/issues/batch-delete``）。

    这是「删项目」前的清理步骤，语义刻意保守：

    - 只允许 owner（``issue:delete``），且必须给 ``reason``；
    - 两种模式互斥：显式 ``issue_ids``（最多 200 条）或 ``all_issues=True``；
    - ``all_issues`` 必须带 ``expected_count``，与事务内看到的未软删 Issue 数
      精确相等才执行 —— 防止在「列清单」和「清空」之间有人新建 Issue；
    - 与单条删除同一套语义：项目已开闸 ⇒ 软删（保留审计与交付证据）；
      未开闸 ⇒ 物理删除，但任一条有未被顶替的交付证据就整批拒绝，
      **不做部分删除**；
    - 显式模式里不存在 / 不属于本项目 / 已软删的 ID 记为 ``skipped``，
      不报错（重试友好）；不泄露另一项目的存在性。
    """
    project_s = str(project_id or "").strip()
    reason_s = str(reason or "").strip()
    all_flag = bool(all_issues)
    if not project_s:
        return _fail(CODE_INVALID_ARGUMENT, "project_id 必填", reason="project_id_required")
    if not reason_s:
        return _fail(CODE_INVALID_ARGUMENT, "reason 必填", reason="reason_required")
    if all_flag and issue_ids:
        return _fail(
            CODE_INVALID_ARGUMENT,
            "issue_ids 与 all_issues 只能二选一",
            reason="issue_ids_and_all_conflict",
        )
    if not all_flag and not issue_ids:
        return _fail(
            CODE_INVALID_ARGUMENT,
            "必须提供 issue_ids，或 all_issues=true",
            reason="issue_ids_required",
        )
    if issue_ids is not None and not isinstance(issue_ids, list):
        return _fail(CODE_INVALID_ARGUMENT, "issue_ids 必须是数组", reason="issue_ids_not_array")
    ids: list[str] = []
    seen: set[str] = set()
    for raw in issue_ids or []:
        sid = str(raw or "").strip()
        if not sid or sid in seen:
            continue
        seen.add(sid)
        ids.append(sid)
    if len(ids) > _MAX_BATCH_DELETE_ISSUES:
        return _fail(
            CODE_INVALID_ARGUMENT,
            f"一批最多 {_MAX_BATCH_DELETE_ISSUES} 条 Issue，请分批调用",
            reason="issue_ids_too_many",
            max_count=_MAX_BATCH_DELETE_ISSUES,
        )
    if not all_flag and not ids:
        return _fail(
            CODE_INVALID_ARGUMENT,
            "issue_ids 去重后为空",
            reason="issue_ids_required",
        )
    if all_flag and (
        expected_count is None
        or isinstance(expected_count, bool)
        or not isinstance(expected_count, int)
        or expected_count < 0
    ):
        return _fail(
            CODE_INVALID_ARGUMENT,
            "all_issues=true 时必须提供非负整数 expected_count",
            reason="expected_count_required",
        )
    now = _now(now_ms)
    body = {
        "project_id": project_s,
        "issue_ids": sorted(ids),
        "all_issues": all_flag,
        "expected_count": expected_count,
        "reason": reason_s,
    }
    try:
        if conn is None:
            flow_db.ensure_schema(path)
        with _transaction(conn, path=path) as work:
            broken = _precondition(work, "batch_delete_issues")
            if broken is not None:
                return broken
            subject = _verify(
                credential,
                work,
                now_ms=now,
                project_id=project_s,
                action="issue:delete",
            )
            if not subject.verified:
                return _from_subject(subject)
            project_row = work.execute(
                "SELECT id FROM projects WHERE id = ?", (project_s,)
            ).fetchone()
            if project_row is None:
                return _fail(CODE_PROJECT_NOT_FOUND, f"project={project_s}")
            key, early = _idem_begin(
                work, credential, "batch_delete_issues", body, idempotency_key
            )
            if early is not None:
                return early

            has_soft = "deleted_at_ms" in guard.table_columns(work, "issues")
            skipped: list[dict[str, str]] = []
            selected: list[str] = []
            if all_flag:
                where = " WHERE project_id = ?" + (
                    " AND deleted_at_ms IS NULL" if has_soft else ""
                )
                rows = work.execute(
                    "SELECT id FROM issues" + where + " ORDER BY id", (project_s,)
                ).fetchall()
                actual_count = len(rows)
                if int(expected_count or 0) != actual_count:
                    return _fail(
                        CODE_ISSUE_BATCH_COUNT_MISMATCH,
                        "Issue 数量与 expected_count 不一致，请重新读取后再删",
                        expected_count=int(expected_count or 0),
                        actual_count=actual_count,
                    )
                selected = [str(row["id"]) for row in rows]
            else:
                placeholders = ",".join("?" for _ in ids)
                soft_col = ", deleted_at_ms" if has_soft else ""
                rows = work.execute(
                    f"SELECT id, project_id{soft_col} FROM issues WHERE id IN ({placeholders})",
                    tuple(ids),
                ).fetchall()
                by_id = {str(row["id"]): row for row in rows}
                for sid in ids:
                    row = by_id.get(sid)
                    if row is None or str(row["project_id"] or "") != project_s:
                        skipped.append({"issue_id": sid, "reason": "not_found"})
                        continue
                    if has_soft and int(row["deleted_at_ms"] or 0):
                        skipped.append({"issue_id": sid, "reason": "already_deleted"})
                        continue
                    selected.append(sid)

            if not selected:
                result = CommandResult(
                    True,
                    "",
                    200,
                    {
                        "project_id": project_s,
                        "deleted": [],
                        "deleted_count": 0,
                        "skipped": skipped,
                        "remaining_count": _issue_active_count(work, project_s),
                    },
                )
                _idem_finish(work, credential, key, result)
                return result

            # 与单条 delete_issue 同一判据：开闸项目软删；未开闸项目物理删除，
            # 但有交付证据就拒绝（整批拒绝，不做「删一半」）。
            gated = bool(has_soft and gate.policy_enabled(project_s, conn=work))
            if not gated:
                evidence = [
                    sid for sid in selected if flow_db._story_has_delivery(work, sid)
                ]
                if evidence:
                    return _fail(
                        CODE_TASK_HAS_DELIVERY,
                        "所选 Issue 中存在未被顶替的交付证据，不能物理删除",
                        issue_ids=evidence,
                        hint="改用归档，或先把项目开闸后再软删",
                    )
                for sid in selected:
                    _purge_issue_rows(work, sid)
            else:
                for sid in selected:
                    work.execute(
                        "UPDATE issues SET deleted_at_ms = ?, status = 'deleted',"
                        " updated_at = datetime('now', 'localtime')"
                        " WHERE id = ? AND deleted_at_ms IS NULL",
                        (now, sid),
                    )

            remaining = _issue_active_count(work, project_s)
            event_payload = {
                "issue_ids": selected,
                "deleted_count": len(selected),
                "skipped": skipped,
                "all_issues": all_flag,
                "expected_count": expected_count,
                "remaining_count": remaining,
                "purged": not gated,
                "reason": reason_s,
            }
            if approval_meta:
                event_payload.update(approval_meta)
            _emit(
                work,
                "issue.batch_deleted",
                "project",
                project_s,
                subject=subject,
                project_id=project_s,
                payload=event_payload,
                request_id=request_id,
                idempotency_key=idempotency_key,
                now_ms=now,
            )
            result = CommandResult(
                True,
                "",
                200,
                {
                    "project_id": project_s,
                    "deleted": selected,
                    "deleted_count": len(selected),
                    "skipped": skipped,
                    "remaining_count": remaining,
                },
            )
            _idem_finish(work, credential, key, result)
            return result
    except _Unavailable as exc:
        return _fail(CODE_INTERNAL_ERROR, str(exc))


def delete_project(
    credential: subjects.Credential | None,
    *,
    project_id: str,
    reason: str = "",
    request_id: str = "",
    idempotency_key: str = "",
    conn: sqlite3.Connection | None = None,
    path: str | None = None,
    now_ms: int | None = None,
    approval_meta: dict[str, Any] | None = None,
) -> CommandResult:
    """删除项目（``DELETE /v1/projects/{projectId}``，owner）。

    ``project_key`` 创建后不可改（数据库触发器兜底），所以建错只能删掉重建。
    删除前置条件是**没有未删除的 Issue**；已软删的 Issue 允许存在，并在删项目时
    一并物理清理，避免留下指向已删除项目的孤儿行。

    清理范围（按依赖顺序）：

    - Issue 及其直接附属行（任务 / 阶段 / 审批 / 版本关系 / 进度）；
    - 项目版本、成员、路径、字段定义、待审批授予、Gate 策略、编号序列；
    - 最后删 ``projects`` 行。

    审计 ``domain_events`` 不删；``project.deleted`` 事件保留项目 id、计数和原因。
    """
    project_s = str(project_id or "").strip()
    reason_s = str(reason or "").strip()
    if not project_s:
        return _fail(CODE_INVALID_ARGUMENT, "project_id 必填", reason="project_id_required")
    if not reason_s:
        return _fail(CODE_INVALID_ARGUMENT, "reason 必填", reason="reason_required")
    now = _now(now_ms)
    body = {"project_id": project_s, "reason": reason_s}
    try:
        if conn is None:
            flow_db.ensure_schema(path)
        with _transaction(conn, path=path) as work:
            broken = _precondition(work, "delete_project")
            if broken is not None:
                return broken
            subject = _verify(
                credential,
                work,
                now_ms=now,
                project_id=project_s,
                action="project:delete",
            )
            if not subject.verified:
                return _from_subject(subject)
            row = work.execute(
                "SELECT id, name, project_key FROM projects WHERE id = ?", (project_s,)
            ).fetchone()
            if row is None:
                return _fail(CODE_PROJECT_NOT_FOUND, f"project={project_s}")

            active_issues = _issue_active_count(work, project_s)
            if active_issues:
                return _fail(
                    CODE_PROJECT_NOT_EMPTY,
                    "项目内仍有未删除的 Issue，请先批量删除",
                    project_id=project_s,
                    issue_count=active_issues,
                    hint="POST /v1/projects/{projectId}/issues/batch-delete",
                )
            key, early = _idem_begin(work, credential, "delete_project", body, idempotency_key)
            if early is not None:
                return early

            total_issues = int(
                work.execute(
                    "SELECT COUNT(*) FROM issues WHERE project_id = ?", (project_s,)
                ).fetchone()[0]
                or 0
            )
            version_count = 0
            if guard.has_table(work, "project_versions"):
                version_count = int(
                    work.execute(
                        "SELECT COUNT(*) FROM project_versions WHERE project_id = ?",
                        (project_s,),
                    ).fetchone()[0]
                    or 0
                )
            member_count = int(
                work.execute(
                    "SELECT COUNT(*) FROM project_members WHERE project_id = ?",
                    (project_s,),
                ).fetchone()[0]
                or 0
            )

            # 先清 Issue 及其附属行。已软删的 Issue 也在这里物理清理，避免
            # ``issues.project_id`` 没有外键而留下孤儿行。
            issue_rows = work.execute(
                "SELECT id FROM issues WHERE project_id = ?", (project_s,)
            ).fetchall()
            # 0.7.1 · #260 M1：自定义字段值随项目清理 —— issue / task 的 ``field_values``
            # 属于项目数据（按本项目的 issue / task 实体 id 清；``field_defs`` 是全局词表，
            # **不删**；``identity`` 值不随项目删）。``field_events`` 是 append-only 审计
            # 历史（触发器拒 DELETE），与 ``domain_events`` 同口径**故意保留**。
            if guard.has_table(work, "field_values") and issue_rows:
                issue_ids = [str(r["id"]) for r in issue_rows]
                holders = ",".join("?" for _ in issue_ids)
                work.execute(
                    f"DELETE FROM field_values WHERE entity_type = 'issue'"
                    f" AND entity_id IN ({holders})",
                    issue_ids,
                )
                work.execute(
                    f"DELETE FROM field_values WHERE entity_type = 'task'"
                    f" AND entity_id IN (SELECT id FROM flow_tasks WHERE issue_id IN ({holders}))",
                    issue_ids,
                )
            for issue_row in issue_rows:
                _purge_issue_rows(work, str(issue_row["id"]))
            for table in (
                "project_versions",
                "project_issue_seq",
                "gate_policy",
                "project_paths",
                "pending_grants",
                "project_field_defs",
                # 0.7.1 · #260 M1：项目字段选择（明细先于头行；FK ON DELETE CASCADE 也兜一层）
                "project_field_selection_items",
                "project_field_selections",
                # 0.5.0 · #317 4B：项目删除时一并清理订阅定义（避免孤儿行；事件账本保留）
                "event_subscriptions",
                "project_members",
            ):
                if guard.has_table(work, table):
                    work.execute(f"DELETE FROM {table} WHERE project_id = ?", (project_s,))
            work.execute("DELETE FROM projects WHERE id = ?", (project_s,))

            delete_payload = {
                "name": str(row["name"] or ""),
                "project_key": str(row["project_key"] or ""),
                "deleted_issue_count": total_issues,
                "deleted_version_count": version_count,
                "deleted_member_count": member_count,
                "reason": reason_s,
            }
            if approval_meta:
                delete_payload.update(approval_meta)
            _emit(
                work,
                "project.deleted",
                "project",
                project_s,
                subject=subject,
                project_id=project_s,
                payload=delete_payload,
                request_id=request_id,
                idempotency_key=idempotency_key,
                now_ms=now,
            )
            result = CommandResult(
                True,
                "",
                200,
                {
                    "project_id": project_s,
                    "deleted": True,
                    "deleted_issue_count": total_issues,
                    "deleted_version_count": version_count,
                    "deleted_member_count": member_count,
                    "remaining_issue_count": 0,
                },
            )
            _idem_finish(work, credential, key, result)
            return result
    except _Unavailable as exc:
        return _fail(CODE_INTERNAL_ERROR, str(exc))


# ══════════════════════════════════════════════════════════════════════════
# 0.5.0 · #317 4B · 内核事件订阅（event_subscriptions）
# ══════════════════════════════════════════════════════════════════════════

#: 命令层「未给」哨兵（PATCH 需要区分「没传这个字段」与「显式传了 null」）。
_UNSET: Any = object()


def _subscription_id() -> str:
    """新订阅 id：``sub_`` + 16 位十六进制（内核生成，不接受外部指定）。"""
    return "sub_" + uuid.uuid4().hex[:16]


def _subscription_payload(row: sqlite3.Row) -> dict[str, Any]:
    return subscription_policy.row_to_subscription(row)


def _subscription_not_found(subscription_id: str) -> CommandResult:
    return _fail(CODE_SUBSCRIPTION_NOT_FOUND, f"subscription={subscription_id}")


def _authorize_subscription(
    conn: sqlite3.Connection,
    credential: subjects.Credential | None,
    subject: subjects.Subject,
    *,
    project_id: str,
    subscriber_uid: str,
    mode: str,
    now_ms: int,
) -> CommandResult | None:
    """订阅写操作的权限判定（创建 / 修改 / 暂停 / 恢复 / 重置 / 删除共用）。

    调用方已完成 actor 的项目成员校验（``issue:read``，至少 reporter）。本函数判：

    1. 订户必须是项目有效成员（否则 403 ``subscription_access_denied``）—— 不向无权
       读项目的订户投递事件 / 唤醒；
    2. ``mode=wake``：人类订户直接 400 ``wake_requires_agent``（不降级 notify）；
       取不到 owner / owner 非 active human / actor 不是 owner ⇒ 403
       ``wake_owner_required``（**不**降级 notify；maintainer 也不能代管）；
    3. ``mode=notify``：actor == subscriber（自己建）放行；否则需 maintainer /
       owner（复用 ``project:update`` 的既有校验，不新增角色档）。
    """
    if authz.role_of(subscriber_uid, project_id, conn=conn) is None:
        return _fail(
            CODE_SUBSCRIPTION_ACCESS_DENIED,
            "订户不是该项目的有效成员",
            reason="subscriber_not_member",
            project_id=project_id,
            subscriber_uid=subscriber_uid,
        )
    if mode == subscription_policy.MODE_WAKE:
        account = subjects.resolve_account(subscriber_uid, conn=conn)
        if account is not None and str(account.kind or "").strip().lower() == "human":
            return _fail(
                CODE_WAKE_REQUIRES_AGENT,
                "人类订户没有本体宿主（host），不支持 mode=wake",
                reason="human_subscriber",
                subscriber_uid=subscriber_uid,
            )
        owner_uid = authz.owner_uid_of(subscriber_uid, conn=conn)
        if not owner_uid:
            return _fail(
                CODE_WAKE_OWNER_REQUIRED,
                "订户没有登记 owner，不能开 / 管 wake 订阅",
                reason="owner_unknown",
                subscriber_uid=subscriber_uid,
            )
        if authz._is_human(conn, owner_uid) is not True:
            return _fail(
                CODE_WAKE_OWNER_REQUIRED,
                "订户的 owner 不是 active human，不能开 / 管 wake 订阅",
                reason="owner_not_human",
                subscriber_uid=subscriber_uid,
            )
        if subject.uid != owner_uid:
            return _fail(
                CODE_WAKE_OWNER_REQUIRED,
                "wake 订阅只能由订户的人类 owner 创建 / 管理（maintainer 也不能代管）",
                reason="actor_not_owner",
                subscriber_uid=subscriber_uid,
            )
        return None
    # notify：actor == subscriber 自己建；否则 maintainer / owner 代建
    if subject.uid != subscriber_uid:
        manager = _verify(
            credential, conn, now_ms=now_ms, project_id=project_id, action="project:update"
        )
        if not manager.verified:
            return _from_subject(manager)
    return None


def _emit_subscription_event(
    conn: sqlite3.Connection,
    action: str,
    sub: dict[str, Any],
    *,
    subject: subjects.Subject,
    project_id: str,
    now_ms: int,
    request_id: str = "",
    idempotency_key: str = "",
    extra: dict[str, Any] | None = None,
) -> int | None:
    """订阅审计事件：``resource_type='subscription'`` / ``resource_id=<sub id>``。

    payload 恒带 ``subscriber_uid / mode / state / epoch``；创建 / 更新再带
    ``event_types / filters``；``cursor_reset`` 额外带 ``after_event_id``。
    """
    payload: dict[str, Any] = {
        "subscriber_uid": sub["subscriber_uid"],
        "mode": sub["mode"],
        "state": sub["state"],
        "epoch": sub["epoch"],
    }
    if action in (subscription_policy.ACTION_CREATED, subscription_policy.ACTION_UPDATED):
        payload["event_types"] = list(sub["event_types"])
        payload["filters"] = dict(sub["filters"])
    if extra:
        payload.update(extra)
    return _emit(
        conn,
        action,
        subscription_policy.RESOURCE_TYPE,
        sub["id"],
        subject=subject,
        project_id=project_id,
        payload=payload,
        request_id=request_id,
        idempotency_key=idempotency_key,
        now_ms=now_ms,
    )


def _project_event_head(conn: sqlite3.Connection, project_id: str) -> int:
    """该项目 ``domain_events`` 当前的最大 id（无表 / 无行 ⇒ 0）。

    reset-cursor 的 ``after_event_id`` 用它：桥拿到新 epoch 后从该水位之后再开始，
    不重放全部历史（避免唤醒风暴）。
    """
    if not guard.has_table(conn, "domain_events"):
        return 0
    try:
        row = conn.execute(
            "SELECT COALESCE(MAX(id), 0) FROM domain_events WHERE project_id = ?",
            (project_id,),
        ).fetchone()
    except sqlite3.Error:
        return 0
    return int(row[0] or 0) if row is not None else 0


def _load_subscription_for_write(
    conn: sqlite3.Connection,
    credential: subjects.Credential | None,
    subject: subjects.Subject,
    *,
    project_id: str,
    subscription_id: str,
    now_ms: int,
) -> tuple[dict[str, Any] | None, CommandResult | None]:
    """读订阅行 + 判权限（不存在的订阅与别的项目的订阅同口径 404）。"""
    row = conn.execute(
        "SELECT * FROM event_subscriptions WHERE id = ? AND project_id = ?",
        (subscription_id, project_id),
    ).fetchone()
    if row is None:
        return None, _subscription_not_found(subscription_id)
    sub = _subscription_payload(row)
    denied = _authorize_subscription(
        conn,
        credential,
        subject,
        project_id=project_id,
        subscriber_uid=sub["subscriber_uid"],
        mode=sub["mode"],
        now_ms=now_ms,
    )
    if denied is not None:
        return None, denied
    return sub, None


def _subscription_ids(project_id: Any, subscription_id: Any) -> tuple[str, str, CommandResult | None]:
    project_s = str(project_id or "").strip()
    if not project_s:
        return "", "", _fail(CODE_INVALID_ARGUMENT, "project_id 必填", reason="project_id_required")
    sid = str(subscription_id or "").strip() if isinstance(subscription_id, str) else ""
    if not sid:
        return project_s, "", _fail(
            CODE_INVALID_ARGUMENT, "subscription_id 必填", reason="subscription_id_required"
        )
    return project_s, sid, None


def create_subscription(
    credential: subjects.Credential | None,
    *,
    project_id: str,
    subscriber_uid: str = "",
    event_types: Any = None,
    filters: Any = _UNSET,
    mode: Any = None,
    request_id: str = "",
    idempotency_key: str = "",
    conn: sqlite3.Connection | None = None,
    path: str | None = None,
    now_ms: int | None = None,
) -> CommandResult:
    """建一条事件订阅（``POST /v1/projects/{projectId}/subscriptions``）。

    判定顺序（顺序即判据）：形状 / 值校验（``invalid_event_types`` /
    ``invalid_filters`` / ``invalid_argument``）⇒ actor 项目可见性（非成员 /
    不存在 ⇒ 404，与既有项目写同口径）⇒ 订阅权限（见
    :func:`_authorize_subscription`）⇒ 幂等登记 ⇒ 落库 + 写
    ``subscription.created`` 事件。

    ``state='active'``、``epoch=1``、``created_by=actor uid``；``mode`` /
    ``subscriber_uid`` / ``project_id`` 创建后不可变。
    """
    project_s = str(project_id or "").strip()
    if not project_s:
        return _fail(CODE_INVALID_ARGUMENT, "project_id 必填", reason="project_id_required")
    if mode is None:
        mode_s = subscription_policy.DEFAULT_MODE
    elif isinstance(mode, str) and mode.strip().lower() in subscription_policy.MODES:
        mode_s = mode.strip().lower()
    else:
        return _fail(
            CODE_INVALID_ARGUMENT,
            f"mode 只能是 {' / '.join(subscription_policy.MODES)}",
            reason="invalid_subscription_mode",
        )
    subscriber_s = subscriber_uid.strip() if isinstance(subscriber_uid, str) else ""
    if not subscriber_s:
        return _fail(
            CODE_INVALID_ARGUMENT, "subscriber_uid 必填", reason="subscriber_uid_required"
        )
    try:
        event_types_list = subscription_policy.normalize_event_types(event_types)
        filters_dict = subscription_policy.normalize_filters(
            {} if filters is _UNSET else filters
        )
    except subscription_policy.SubscriptionValidationError as exc:
        return _fail(exc.code, exc.message, reason=exc.reason)
    now = _now(now_ms)
    body = {
        "project_id": project_s,
        "subscriber_uid": subscriber_s,
        "event_types": event_types_list,
        "filters": filters_dict,
        "mode": mode_s,
    }
    try:
        if conn is None:
            flow_db.ensure_schema(path)
        with _transaction(conn, path=path) as work:
            broken = _precondition(work, "create_subscription")
            if broken is not None:
                return broken
            subject = _verify(
                credential, work, now_ms=now, project_id=project_s, action="project:read"
            )
            if not subject.verified:
                return _from_subject(subject)
            denied = _authorize_subscription(
                work,
                credential,
                subject,
                project_id=project_s,
                subscriber_uid=subscriber_s,
                mode=mode_s,
                now_ms=now,
            )
            if denied is not None:
                return denied
            key, early = _idem_begin(work, credential, "create_subscription", body, idempotency_key)
            if early is not None:
                return early
            sub_id = _subscription_id()
            work.execute(
                "INSERT INTO event_subscriptions"
                " (id, project_id, subscriber_uid, event_types, filters_json, mode, state,"
                "  epoch, created_by, created_at_ms, updated_at_ms)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    sub_id,
                    project_s,
                    subscriber_s,
                    subscription_policy.dumps_event_types(event_types_list),
                    subscription_policy.dumps_filters(filters_dict),
                    mode_s,
                    subscription_policy.STATE_ACTIVE,
                    subscription_policy.INITIAL_EPOCH,
                    subject.uid,
                    now,
                    now,
                ),
            )
            row = work.execute(
                "SELECT * FROM event_subscriptions WHERE id = ?", (sub_id,)
            ).fetchone()
            data = _subscription_payload(row)
            _emit_subscription_event(
                work,
                subscription_policy.ACTION_CREATED,
                data,
                subject=subject,
                project_id=project_s,
                now_ms=now,
                request_id=request_id,
                idempotency_key=idempotency_key,
            )
            result = CommandResult(True, "", 201, data)
            _idem_finish(work, credential, key, result)
            return result
    except _Unavailable as exc:
        return _fail(CODE_INTERNAL_ERROR, str(exc))
    except sqlite3.IntegrityError as exc:
        return _fail(CODE_INVALID_ARGUMENT, f"约束冲突：{exc}", reason="constraint_violation")


def update_subscription(
    credential: subjects.Credential | None,
    *,
    project_id: str,
    subscription_id: str,
    event_types: Any = _UNSET,
    filters: Any = _UNSET,
    request_id: str = "",
    idempotency_key: str = "",
    conn: sqlite3.Connection | None = None,
    path: str | None = None,
    now_ms: int | None = None,
) -> CommandResult:
    """改订阅的 ``event_types`` / ``filters``（``PATCH .../subscriptions/{id}``）。

    只允许改这两个字段且至少给一个；``mode`` / ``subscriber_uid`` /
    ``project_id`` 创建后不可变（API 层把不可变字段拒成 400）。权限同创建；
    写 ``subscription.updated`` 事件（payload 带 ``event_types`` / ``filters``）。
    """
    project_s, sid, bad = _subscription_ids(project_id, subscription_id)
    if bad is not None:
        return bad
    if event_types is _UNSET and filters is _UNSET:
        return _fail(
            CODE_INVALID_ARGUMENT,
            "至少要给一个可改字段（event_types / filters）",
            reason="no_update_fields",
        )
    try:
        new_types = (
            None
            if event_types is _UNSET
            else subscription_policy.normalize_event_types(event_types)
        )
        new_filters = (
            None if filters is _UNSET else subscription_policy.normalize_filters(filters)
        )
    except subscription_policy.SubscriptionValidationError as exc:
        return _fail(exc.code, exc.message, reason=exc.reason)
    now = _now(now_ms)
    body = {
        "project_id": project_s,
        "subscription_id": sid,
        "event_types": new_types,
        "filters": new_filters,
    }
    try:
        if conn is None:
            flow_db.ensure_schema(path)
        with _transaction(conn, path=path) as work:
            broken = _precondition(work, "update_subscription")
            if broken is not None:
                return broken
            subject = _verify(
                credential, work, now_ms=now, project_id=project_s, action="project:read"
            )
            if not subject.verified:
                return _from_subject(subject)
            sub, denied = _load_subscription_for_write(
                work,
                credential,
                subject,
                project_id=project_s,
                subscription_id=sid,
                now_ms=now,
            )
            if denied is not None:
                return denied
            assert sub is not None
            key, early = _idem_begin(work, credential, "update_subscription", body, idempotency_key)
            if early is not None:
                return early
            final_types = sub["event_types"] if new_types is None else new_types
            final_filters = sub["filters"] if new_filters is None else new_filters
            work.execute(
                "UPDATE event_subscriptions"
                " SET event_types = ?, filters_json = ?, updated_at_ms = ?"
                " WHERE id = ? AND project_id = ?",
                (
                    subscription_policy.dumps_event_types(final_types),
                    subscription_policy.dumps_filters(final_filters),
                    now,
                    sid,
                    project_s,
                ),
            )
            row = work.execute(
                "SELECT * FROM event_subscriptions WHERE id = ?", (sid,)
            ).fetchone()
            data = _subscription_payload(row)
            _emit_subscription_event(
                work,
                subscription_policy.ACTION_UPDATED,
                data,
                subject=subject,
                project_id=project_s,
                now_ms=now,
                request_id=request_id,
                idempotency_key=idempotency_key,
            )
            result = CommandResult(True, "", 200, data)
            _idem_finish(work, credential, key, result)
            return result
    except _Unavailable as exc:
        return _fail(CODE_INTERNAL_ERROR, str(exc))


def _set_subscription_state(
    credential: subjects.Credential | None,
    *,
    project_id: str,
    subscription_id: str,
    target_state: str,
    action: str,
    command: str,
    request_id: str,
    idempotency_key: str,
    conn: sqlite3.Connection | None,
    path: str | None,
    now_ms: int | None,
) -> CommandResult:
    """pause / resume 共用的状态切换：幂等（已处于目标状态 ⇒ 200 不写事件）."""
    project_s, sid, bad = _subscription_ids(project_id, subscription_id)
    if bad is not None:
        return bad
    now = _now(now_ms)
    body = {"project_id": project_s, "subscription_id": sid, "state": target_state}
    try:
        if conn is None:
            flow_db.ensure_schema(path)
        with _transaction(conn, path=path) as work:
            broken = _precondition(work, command)
            if broken is not None:
                return broken
            subject = _verify(
                credential, work, now_ms=now, project_id=project_s, action="project:read"
            )
            if not subject.verified:
                return _from_subject(subject)
            sub, denied = _load_subscription_for_write(
                work,
                credential,
                subject,
                project_id=project_s,
                subscription_id=sid,
                now_ms=now,
            )
            if denied is not None:
                return denied
            assert sub is not None
            key, early = _idem_begin(work, credential, command, body, idempotency_key)
            if early is not None:
                return early
            if sub["state"] != target_state:
                work.execute(
                    "UPDATE event_subscriptions SET state = ?, updated_at_ms = ?"
                    " WHERE id = ? AND project_id = ?",
                    (target_state, now, sid, project_s),
                )
                row = work.execute(
                    "SELECT * FROM event_subscriptions WHERE id = ?", (sid,)
                ).fetchone()
                sub = _subscription_payload(row)
                _emit_subscription_event(
                    work,
                    action,
                    sub,
                    subject=subject,
                    project_id=project_s,
                    now_ms=now,
                    request_id=request_id,
                    idempotency_key=idempotency_key,
                )
            result = CommandResult(True, "", 200, sub)
            _idem_finish(work, credential, key, result)
            return result
    except _Unavailable as exc:
        return _fail(CODE_INTERNAL_ERROR, str(exc))


def pause_subscription(
    credential: subjects.Credential | None,
    *,
    project_id: str,
    subscription_id: str,
    request_id: str = "",
    idempotency_key: str = "",
    conn: sqlite3.Connection | None = None,
    path: str | None = None,
    now_ms: int | None = None,
) -> CommandResult:
    """暂停订阅：``active → paused``，写 ``subscription.paused``；权限同创建。

    已 ``paused`` 时幂等返回 200（不写事件、不动 ``updated_at_ms``）：定义与 epoch
    保留，桥按状态停止投递，恢复后从原游标继续。
    """
    return _set_subscription_state(
        credential,
        project_id=project_id,
        subscription_id=subscription_id,
        target_state=subscription_policy.STATE_PAUSED,
        action=subscription_policy.ACTION_PAUSED,
        command="pause_subscription",
        request_id=request_id,
        idempotency_key=idempotency_key,
        conn=conn,
        path=path,
        now_ms=now_ms,
    )


def resume_subscription(
    credential: subjects.Credential | None,
    *,
    project_id: str,
    subscription_id: str,
    request_id: str = "",
    idempotency_key: str = "",
    conn: sqlite3.Connection | None = None,
    path: str | None = None,
    now_ms: int | None = None,
) -> CommandResult:
    """恢复订阅：``paused → active``，写 ``subscription.resumed``；权限同创建。

    **不重置游标 / epoch**（重置是独立的 ``reset_subscription_cursor``）。
    已 ``active`` 时幂等返回 200（不写事件）。
    """
    return _set_subscription_state(
        credential,
        project_id=project_id,
        subscription_id=subscription_id,
        target_state=subscription_policy.STATE_ACTIVE,
        action=subscription_policy.ACTION_RESUMED,
        command="resume_subscription",
        request_id=request_id,
        idempotency_key=idempotency_key,
        conn=conn,
        path=path,
        now_ms=now_ms,
    )


def reset_subscription_cursor(
    credential: subjects.Credential | None,
    *,
    project_id: str,
    subscription_id: str,
    request_id: str = "",
    idempotency_key: str = "",
    conn: sqlite3.Connection | None = None,
    path: str | None = None,
    now_ms: int | None = None,
) -> CommandResult:
    """重置订阅游标：``epoch += 1``，写 ``subscription.cursor_reset``。

    payload 额外带 ``after_event_id`` = 重置时该项目 ``domain_events`` 的最大 id
    （**写本事件之前**的水位）。桥看到 epoch 变化即视旧游标失效，从该水位之后开始
    —— 不重放全部历史（避免唤醒风暴）。权限同创建；状态不变（atomic: 不改 state）。
    """
    project_s, sid, bad = _subscription_ids(project_id, subscription_id)
    if bad is not None:
        return bad
    now = _now(now_ms)
    body = {"project_id": project_s, "subscription_id": sid}
    try:
        if conn is None:
            flow_db.ensure_schema(path)
        with _transaction(conn, path=path) as work:
            broken = _precondition(work, "reset_subscription_cursor")
            if broken is not None:
                return broken
            subject = _verify(
                credential, work, now_ms=now, project_id=project_s, action="project:read"
            )
            if not subject.verified:
                return _from_subject(subject)
            sub, denied = _load_subscription_for_write(
                work,
                credential,
                subject,
                project_id=project_s,
                subscription_id=sid,
                now_ms=now,
            )
            if denied is not None:
                return denied
            assert sub is not None
            key, early = _idem_begin(
                work, credential, "reset_subscription_cursor", body, idempotency_key
            )
            if early is not None:
                return early
            after_event_id = _project_event_head(work, project_s)
            new_epoch = int(sub["epoch"] or 0) + 1
            work.execute(
                "UPDATE event_subscriptions SET epoch = ?, updated_at_ms = ?"
                " WHERE id = ? AND project_id = ?",
                (new_epoch, now, sid, project_s),
            )
            row = work.execute(
                "SELECT * FROM event_subscriptions WHERE id = ?", (sid,)
            ).fetchone()
            data = _subscription_payload(row)
            _emit_subscription_event(
                work,
                subscription_policy.ACTION_CURSOR_RESET,
                data,
                subject=subject,
                project_id=project_s,
                now_ms=now,
                request_id=request_id,
                idempotency_key=idempotency_key,
                extra={"after_event_id": after_event_id},
            )
            result = CommandResult(True, "", 200, data)
            _idem_finish(work, credential, key, result)
            return result
    except _Unavailable as exc:
        return _fail(CODE_INTERNAL_ERROR, str(exc))


def delete_subscription(
    credential: subjects.Credential | None,
    *,
    project_id: str,
    subscription_id: str,
    request_id: str = "",
    idempotency_key: str = "",
    conn: sqlite3.Connection | None = None,
    path: str | None = None,
    now_ms: int | None = None,
) -> CommandResult:
    """删除订阅定义（物理删行），写 ``subscription.deleted``；权限同创建。

    事件账本（``domain_events``）**不删**；删后同一 id 再读 / 再操作 ⇒ 404
    ``subscription_not_found``。payload 带删除前的 ``subscriber_uid / mode /
    state / epoch``；桥看到该事件后清理自己的游标 / 已发记录。
    """
    project_s, sid, bad = _subscription_ids(project_id, subscription_id)
    if bad is not None:
        return bad
    now = _now(now_ms)
    body = {"project_id": project_s, "subscription_id": sid}
    try:
        if conn is None:
            flow_db.ensure_schema(path)
        with _transaction(conn, path=path) as work:
            broken = _precondition(work, "delete_subscription")
            if broken is not None:
                return broken
            subject = _verify(
                credential, work, now_ms=now, project_id=project_s, action="project:read"
            )
            if not subject.verified:
                return _from_subject(subject)
            sub, denied = _load_subscription_for_write(
                work,
                credential,
                subject,
                project_id=project_s,
                subscription_id=sid,
                now_ms=now,
            )
            if denied is not None:
                return denied
            assert sub is not None
            key, early = _idem_begin(
                work, credential, "delete_subscription", body, idempotency_key
            )
            if early is not None:
                return early
            work.execute(
                "DELETE FROM event_subscriptions WHERE id = ? AND project_id = ?",
                (sid, project_s),
            )
            _emit_subscription_event(
                work,
                subscription_policy.ACTION_DELETED,
                sub,
                subject=subject,
                project_id=project_s,
                now_ms=now,
                request_id=request_id,
                idempotency_key=idempotency_key,
            )
            result = CommandResult(
                True, "", 200, {"id": sid, "project_id": project_s, "deleted": True}
            )
            _idem_finish(work, credential, key, result)
            return result
    except _Unavailable as exc:
        return _fail(CODE_INTERNAL_ERROR, str(exc))


# ══════════════════════════════════════════════════════════════════════════
# #128 · 项目成员管理（PUT / DELETE /v1/projects/{projectId}/members/{subjectUid}）
# ══════════════════════════════════════════════════════════════════════════

_MEMBER_PROJECTION_FIELDS = (
    "project_id",
    "uid",
    "role",
    "status",
    "revision",
    "granted_by",
    "granted_at_ms",
    "permitted_actions",
)

_AUTHZ_MEMBER_ERRORS: dict[str, str] = {
    authz.CODE_INVALID_ROLE: CODE_INVALID_ROLE,
    authz.CODE_SELF_ESCALATION: CODE_SELF_ESCALATION,
    authz.CODE_GRANT_TO_SUB_AGENT: CODE_GRANT_TO_SUB_AGENT,
    authz.CODE_PENDING_HUMAN_APPROVAL: CODE_PENDING_HUMAN_APPROVAL,
    authz.CODE_ROLE_EXCEEDS_OWNER: CODE_ROLE_EXCEEDS_OWNER,
    authz.CODE_LAST_OWNER: CODE_LAST_OWNER,
    authz.CODE_FORBIDDEN_ROLE: subjects.CODE_FORBIDDEN_ROLE,
    authz.CODE_FORBIDDEN_PROJECT: subjects.CODE_FORBIDDEN_PROJECT,
    authz.CODE_SELF_APPROVAL: CODE_SELF_APPROVAL,
    authz.CODE_INVALID_ARGUMENT: CODE_INVALID_ARGUMENT,
    authz.CODE_GRANT_NOT_FOUND: CODE_INVALID_ARGUMENT,
    authz.CODE_GRANT_CLOSED: CODE_INVALID_ARGUMENT,
    authz.CODE_AUTHZ_UNAVAILABLE: CODE_INTERNAL_ERROR,
    # #149 · 成员标识解析失败：原样透出 resolver 的 distinct 码，不伪装成 member_not_found
    subjects.CODE_IDENTITY_UNKNOWN: subjects.CODE_IDENTITY_UNKNOWN,
    subjects.CODE_IDENTITY_AMBIGUOUS: subjects.CODE_IDENTITY_AMBIGUOUS,
    subjects.CODE_IDENTITY_DISABLED: subjects.CODE_IDENTITY_DISABLED,
    subjects.CODE_IDENTITY_RESOLUTION_FAILED: subjects.CODE_IDENTITY_RESOLUTION_FAILED,
}

_MEMBER_SELECT = "SELECT id, uid, role, granted_by, granted_at_ms FROM project_members"


def _active_member_row(
    conn: sqlite3.Connection, project_id: str, subject_uid: str
) -> sqlite3.Row | None:
    """有效成员行：先精确 uid（快路径），未命中按 canonical UID 回退找 legacy 行。"""
    row = conn.execute(
        _MEMBER_SELECT
        + " WHERE project_id = ? AND uid = ? AND revoked_at_ms IS NULL"
        " ORDER BY granted_at_ms DESC, id DESC LIMIT 1",
        (str(project_id), str(subject_uid)),
    ).fetchone()
    if row is not None:
        return row
    target = authz._canonical_member_uid(str(subject_uid), conn)
    if not target:
        return None
    try:
        rows = conn.execute(
            _MEMBER_SELECT
            + " WHERE project_id = ? AND revoked_at_ms IS NULL"
            " ORDER BY granted_at_ms DESC, id DESC",
            (str(project_id),),
        ).fetchall()
    except Exception:  # noqa: BLE001 - 脏表按无成员（fail closed）
        return None
    for item in rows:
        uid = str(item["uid"] or "").strip()
        if not uid or uid == str(subject_uid):
            continue
        if authz._canonical_member_uid(uid, conn) == target:
            return item
    return None


def _canonicalize_member_row(
    conn: sqlite3.Connection, row: sqlite3.Row, canonical_uid: str
) -> sqlite3.Row:
    """把命中的 legacy active 行原地改成 canonical UID（保留 id / 角色 / 时间戳）。"""
    old_uid = str(row["uid"] or "").strip()
    if not canonical_uid or old_uid == canonical_uid:
        return row
    conn.execute(
        "UPDATE project_members SET uid = ? WHERE id = ?",
        (str(canonical_uid), int(row["id"])),
    )
    reloaded = conn.execute(
        _MEMBER_SELECT + " WHERE id = ?", (int(row["id"]),)
    ).fetchone()
    return reloaded if reloaded is not None else row


def _member_projection(
    project_id: str, row: sqlite3.Row, *, conn: sqlite3.Connection | None = None
) -> dict[str, Any]:
    role = str(row["role"] or "")
    revision = int(row["granted_at_ms"] or 0)
    payload: dict[str, Any] = {
        "project_id": str(project_id),
        "uid": str(row["uid"] or ""),
        "role": role,
        "status": "active",
        "revision": revision,
        "granted_by": str(row["granted_by"] or ""),
        "granted_at_ms": revision,
        "permitted_actions": authz.permitted_actions_for_role(role),
    }
    # #147 · 角色提升时提示所需 / 缺失的全局 self grant scopes（只读，不自动授予）
    payload.update(
        grant_policy.role_scope_hint(str(row["uid"] or ""), role, conn=conn).to_projection()
    )
    return payload


def _authz_error_result(exc: authz.AuthzError) -> CommandResult:
    code = _AUTHZ_MEMBER_ERRORS.get(str(exc.code or ""), CODE_INTERNAL_ERROR)
    if code == CODE_INTERNAL_ERROR:
        return _fail(code, f"authz:{exc.code}:{exc.message}")
    return _fail(code, exc.message, authz_code=str(exc.code or ""))


def _idem_abort(
    conn: sqlite3.Connection,
    credential: subjects.Credential | None,
    key: str,
) -> None:
    """撤销一次刚登记的幂等占位（校验失败 / 无业务变更时）。

    ``_idem_begin`` 已把 ``status_code=0`` 的占位写进同一事务；若不删掉，失败后
    事务照常提交，客户端用同一个 key 重试会看到 ``idempotency_in_progress`` 而不是
    重新得到同样的判定。只在占位行存在且尚未完成时删除。
    """
    if not key:
        return
    uid = credential.normalized_uid if isinstance(credential, subjects.Credential) else ""
    try:
        conn.execute(
            "DELETE FROM idempotency_keys WHERE key = ? AND subject_uid = ? AND status_code = 0",
            (str(key), uid),
        )
    except sqlite3.Error:
        pass


def _member_expected_revision(value: Any) -> int | None:
    if value is None or isinstance(value, bool) or not isinstance(value, int):
        return None
    if value < 0:
        return None
    return value


def _member_owns_agent_at_role(
    conn: sqlite3.Connection,
    *,
    actor_uid: str,
    project_id: str,
    subject_uid: str,
    role: str,
) -> bool:
    """#354 · 调用者能否以「给自己拥有的智能体授该项目角色」的身份写这条成员行。

    两条同时成立才算：

    1. 目标是 ``actor_uid`` **拥有**的智能体（``authz.owns_agent``：归属关系，不是
       子 agent 边；查不到归属 ⇒ 否，fail closed）；
    2. 请求角色等级 ≤ 调用者在本项目的角色等级（调用者必须是有效成员）。

    ``False`` ⇒ 调用方沿用既有路径（``forbidden_role`` / 审批 / ``grant_to_sub_agent``）。
    注意本函数**不判天花板** —— 目标 agent 的人类 owner 在本项目的上限由
    :func:`authz.role_exceeds_owner` 单独判，两条互不替代。
    """
    rank = authz.ROLE_ORDER.get(str(role or "").strip().lower())
    actor_role = authz.role_of(str(actor_uid or ""), str(project_id or ""), conn=conn)
    if rank is None or actor_role is None:
        return False
    if rank > authz.ROLE_ORDER.get(actor_role, 0):
        return False
    return authz.owns_agent(actor_uid, subject_uid, conn=conn)


def put_project_member(
    credential: subjects.Credential | None,
    *,
    project_id: str,
    subject_uid: str,
    role: str,
    reason: str = "",
    expected_revision: Any = None,
    request_id: str = "",
    idempotency_key: str = "",
    conn: sqlite3.Connection | None = None,
    path: str | None = None,
    now_ms: int | None = None,
    approval_meta: dict[str, Any] | None = None,
) -> CommandResult:
    """添加项目成员或变更角色（``PUT /v1/projects/{projectId}/members/{subjectUid}``）。

    - 权限：``project:member_manage``（owner 档）。owner 直接执行；低于 owner 的
      成员由接口层映射成 202 审批（#110b）；非成员由主体核验返回 404。
    - #354 · **委托自己拥有的智能体**：成员（reporter 及以上）给自己拥有的智能体
      PUT 成员行时，请求角色不超过调用者在项目里的角色 ⇒ 放行（直接写，不走审批）；
      他人智能体 / 更高角色仍按既有方式拒绝或走审批。
    - #354 · **项目角色天花板**：对任何 agent subject，请求角色不得高于其人类 owner
      （``authz.owner_uid_of``）在本项目里的角色 —— 越界 ⇒ 403 ``role_exceeds_owner``
      （details: ``owner_uid`` / ``owner_role`` / ``requested_role`` / ``project_id``）。
      人类 owner 在本项目没有有效成员行 ⇒ 不施加天花板（与既有 owner ceiling 同一
      边界）。
    - 并发：``expected_revision`` 必须等于当前有效成员行的 ``revision``
      （= ``granted_at_ms``）；新成员为 0。不一致 ⇒ 409 ``revision_conflict``。
    - 同角色重复设置是幂等 no-op（200，不写事件）。
    - ``owner`` 角色**不**走 :func:`authz.grant`（它固定拒绝）而是必须带
      ``approval_meta``（人类审批已发生）时走 :func:`authz.propose_grant` +
      :func:`authz.approve_grant` —— 不静默绕过 owner 授予规则。
    - 审计：成员变更事件写 ``member.granted`` / ``member.role_changed``；
      带 reason 与审批字段（requested_by / approved_by / approval_id）。
    """
    project_s = str(project_id or "").strip()
    subject_s = str(subject_uid or "").strip()
    role_s = str(role or "").strip().lower()
    reason_s = str(reason or "").strip()
    if not project_s:
        return _fail(CODE_INVALID_ARGUMENT, "project_id 必填", reason="project_id_required")
    if not subject_s:
        return _fail(CODE_INVALID_ARGUMENT, "subject_uid 必填", reason="subject_uid_required")
    if role_s not in authz.ROLE_ORDER:
        return _fail(CODE_INVALID_ROLE, f"unknown role={role!r}", role=str(role or ""))
    expected = _member_expected_revision(expected_revision)
    if expected is None:
        return _fail(
            CODE_INVALID_ARGUMENT,
            "expected_revision 必填且必须是非负整数",
            reason="expected_revision_required",
        )
    now = _now(now_ms)
    try:
        if conn is None:
            flow_db.ensure_schema(path)
        with _transaction(conn, path=path) as work:
            broken = _precondition(work, "put_project_member")
            if broken is not None:
                return broken
            subject = _verify(
                credential,
                work,
                now_ms=now,
                project_id=project_s,
                action="project:member_manage",
            )
            if not subject.verified:
                # #354 · 成员给自己拥有的智能体授项目角色：主体核验在项目级停在
                # ``forbidden_role``（``project:member_manage`` 是 owner 档）。这里不
                # 立即拒绝，而是延后到目标身份解析之后用「归属 + 角色等级」判一次
                # （委托路径）；其余未通过情形原样返回主体核验结论。
                if not (
                    subject.failed_level == subjects.LEVEL_PROJECT_AUTHORIZED
                    and subject.code == subjects.CODE_FORBIDDEN_ROLE
                ):
                    return _from_subject(subject)
            # #149：目标是「身份标识」（profile id / legacy human: / 别名 / uid）
            # ⇒ 在校验、幂等 body、成员查找、事件之前归一到 canonical UID。
            resolution = subjects.resolve_member_identity(subject_s, conn=work)
            if not resolution.ok:
                if not subject.verified:
                    # 未过主体核验的目标解析失败不改变既有拒绝（不泄露目标是否存在）。
                    return _from_subject(subject)
                return _fail(
                    resolution.code,
                    resolution.detail or f"无法解析成员身份：{subject_s}",
                    subject_uid_input=subject_s,
                    resolution_status=resolution.status,
                )
            actor_uid = (
                credential.normalized_uid if isinstance(credential, subjects.Credential) else ""
            )
            if not subject.verified and not _member_owns_agent_at_role(
                work,
                actor_uid=actor_uid,
                project_id=project_s,
                subject_uid=resolution.uid,
                role=role_s,
            ):
                return _from_subject(subject)
            subject_s = resolution.uid
            # #354 · 项目角色天花板：任何 agent subject 的请求角色不得高于其人类 owner
            # 在本项目的角色（人类 owner 无有效成员行 ⇒ 不设上限，与既有 owner ceiling
            # 同一边界）。放在权限放行之后 —— 无权调用者拿到的仍是原有 403 / 202 语义。
            ceiling = authz.role_exceeds_owner(project_s, subject_s, role_s, conn=work)
            if ceiling is not None:
                return _fail(
                    CODE_ROLE_EXCEEDS_OWNER,
                    f"请求角色 {role_s} 高于智能体人类 owner 在本项目的角色"
                    f" {ceiling['owner_role']}",
                    reason=CODE_ROLE_EXCEEDS_OWNER,
                    **ceiling,
                )
            body = {
                "project_id": project_s,
                "subject_uid": subject_s,
                "role": role_s,
                "reason": reason_s,
                "expected_revision": expected,
            }
            key, early = _idem_begin(work, credential, "put_project_member", body, idempotency_key)
            if early is not None:
                return early

            def fail(result: CommandResult) -> CommandResult:
                _idem_abort(work, credential, key)
                return result

            row = _active_member_row(work, project_s, subject_s)
            current_rev = int(row["granted_at_ms"] or 0) if row is not None else 0
            if expected != current_rev:
                return fail(
                    _fail(
                        ownership.CODE_REVISION_CONFLICT,
                        f"成员版本已变化：expected={expected} current={current_rev}",
                        current_revision=current_rev,
                        expected_revision=expected,
                    )
                )
            if row is not None and str(row["role"] or "") == role_s:
                # legacy active 行命中同一角色：原地 canonical 化（保留 id / 时间戳），
                # 语义上是幂等 no-op（不抬 revision、不写事件）。
                row = _canonicalize_member_row(work, row, subject_s)
                data = _member_projection(project_s, row, conn=work)
                result = CommandResult(True, "", 200, data, revision=current_rev)
                _idem_finish(work, credential, key, result)
                return result

            meta = dict(approval_meta or {})
            event_extra: dict[str, Any] = {"reason": reason_s}
            if meta:
                for name in ("approval_id", "requested_by", "approved_by"):
                    if meta.get(name):
                        event_extra[name] = str(meta[name])
            # #354 · 委托位：调用者（或审批链里的提议者）是目标 agent 的人类 owner
            # 且请求角色 ≤ 其本项目角色 ⇒ 允许越过 ``grant_to_sub_agent`` 子 agent 护栏。
            # 子 agent 护栏防的是「owner 把子 agent 抬到任意角色」；这条路径的角色还被
            # 天花板（上面）与角色等级（_member_owns_agent_at_role）双重约束。
            try:
                if role_s == "owner":
                    if not meta:
                        return fail(
                            _fail(
                                CODE_PENDING_HUMAN_APPROVAL,
                                "owner 授予需人类审批（propose_grant + approve_grant）",
                                subject_uid=subject_s,
                                role="owner",
                            )
                        )
                    requested_by = str(meta.get("requested_by") or actor_uid)
                    approved_by = str(meta.get("approved_by") or actor_uid)
                    proposer_delegates_own_agent = _member_owns_agent_at_role(
                        work,
                        actor_uid=requested_by,
                        project_id=project_s,
                        subject_uid=subject_s,
                        role="owner",
                    )
                    grant_id = authz.propose_grant(
                        project_s,
                        subject_s,
                        "owner",
                        proposed_by=requested_by,
                        reason=reason_s,
                        conn=work,
                        allow_own_agent=proposer_delegates_own_agent,
                    )
                    authz.approve_grant(
                        grant_id,
                        approved_by=approved_by,
                        conn=work,
                        event_extra=event_extra,
                    )
                else:
                    actor_delegates_own_agent = _member_owns_agent_at_role(
                        work,
                        actor_uid=actor_uid,
                        project_id=project_s,
                        subject_uid=subject_s,
                        role=role_s,
                    )
                    authz.grant(
                        project_s,
                        subject_s,
                        role_s,
                        granted_by=actor_uid,
                        conn=work,
                        event_extra=event_extra,
                        allow_own_agent=actor_delegates_own_agent,
                    )
            except authz.AuthzError as exc:
                return fail(_authz_error_result(exc))

            new_row = _active_member_row(work, project_s, subject_s)
            if new_row is None:  # 理论上不会发生：写成功却读不到
                return fail(_fail(CODE_INTERNAL_ERROR, "member write not visible"))
            data = _member_projection(project_s, new_row, conn=work)
            revision = int(data["revision"])
            created = row is None
            result = CommandResult(True, "", 201 if created else 200, data, revision=revision)
            _idem_finish(work, credential, key, result)
            return result
    except _Unavailable as exc:
        return _fail(CODE_INTERNAL_ERROR, str(exc))


def delete_project_member(
    credential: subjects.Credential | None,
    *,
    project_id: str,
    subject_uid: str,
    reason: str = "",
    expected_revision: Any = None,
    request_id: str = "",
    idempotency_key: str = "",
    conn: sqlite3.Connection | None = None,
    path: str | None = None,
    now_ms: int | None = None,
    approval_meta: dict[str, Any] | None = None,
) -> CommandResult:
    """撤销项目成员资格（``DELETE /v1/projects/{projectId}/members/{subjectUid}``）。

    - 不能撤销最后一个 owner（``last_owner`` 409）。
    - 条件版本：``expected_revision`` 必须等于当前有效成员行的 revision；
      不存在 ⇒ 404 ``member_not_found``。
    - 撤销后旧凭据的项目级调用在主体核验里因不再是成员而被拒（无需额外黑名单）。
    """
    project_s = str(project_id or "").strip()
    subject_s = str(subject_uid or "").strip()
    reason_s = str(reason or "").strip()
    if not project_s:
        return _fail(CODE_INVALID_ARGUMENT, "project_id 必填", reason="project_id_required")
    if not subject_s:
        return _fail(CODE_INVALID_ARGUMENT, "subject_uid 必填", reason="subject_uid_required")
    if not reason_s:
        return _fail(CODE_INVALID_ARGUMENT, "reason 必填", reason="reason_required")
    expected = _member_expected_revision(expected_revision)
    if expected is None:
        return _fail(
            CODE_INVALID_ARGUMENT,
            "expected_revision 必填且必须是非负整数",
            reason="expected_revision_required",
        )
    now = _now(now_ms)
    try:
        if conn is None:
            flow_db.ensure_schema(path)
        with _transaction(conn, path=path) as work:
            broken = _precondition(work, "delete_project_member")
            if broken is not None:
                return broken
            subject = _verify(
                credential,
                work,
                now_ms=now,
                project_id=project_s,
                action="project:member_manage",
            )
            if not subject.verified:
                return _from_subject(subject)
            # #149：目标先归一到 canonical UID（在校验、幂等 body、成员查找、事件之前）
            resolution = subjects.resolve_member_identity(subject_s, conn=work)
            if not resolution.ok:
                return _fail(
                    resolution.code,
                    resolution.detail or f"无法解析成员身份：{subject_s}",
                    subject_uid_input=subject_s,
                    resolution_status=resolution.status,
                )
            subject_s = resolution.uid
            body = {
                "project_id": project_s,
                "subject_uid": subject_s,
                "reason": reason_s,
                "expected_revision": expected,
            }
            key, early = _idem_begin(
                work, credential, "delete_project_member", body, idempotency_key
            )
            if early is not None:
                return early

            def fail(result: CommandResult) -> CommandResult:
                _idem_abort(work, credential, key)
                return result

            row = _active_member_row(work, project_s, subject_s)
            if row is None:
                return fail(_fail(CODE_MEMBER_NOT_FOUND, f"uid={subject_s} 不是当前成员"))
            current_rev = int(row["granted_at_ms"] or 0)
            if expected != current_rev:
                return fail(
                    _fail(
                        ownership.CODE_REVISION_CONFLICT,
                        f"成员版本已变化：expected={expected} current={current_rev}",
                        current_revision=current_rev,
                        expected_revision=expected,
                    )
                )
            actor_uid = credential.normalized_uid if isinstance(credential, subjects.Credential) else ""
            meta = dict(approval_meta or {})
            event_extra: dict[str, Any] = {"reason": reason_s}
            if meta:
                for name in ("approval_id", "requested_by", "approved_by"):
                    if meta.get(name):
                        event_extra[name] = str(meta[name])
            try:
                revoked = authz.revoke_member(
                    project_s,
                    subject_s,
                    revoked_by=actor_uid,
                    conn=work,
                    event_extra=event_extra,
                )
            except authz.AuthzError as exc:
                return fail(_authz_error_result(exc))
            if not revoked:
                return fail(_fail(CODE_MEMBER_NOT_FOUND, f"uid={subject_s} 不是当前成员"))
            data = {
                "project_id": project_s,
                "uid": subject_s,
                "role": str(row["role"] or ""),
                "status": "revoked",
                "deleted": True,
                "revision": current_rev,
                "revoked_by": actor_uid,
                "reason": reason_s,
            }
            result = CommandResult(True, "", 200, data, revision=current_rev)
            _idem_finish(work, credential, key, result)
            return result
    except _Unavailable as exc:
        return _fail(CODE_INTERNAL_ERROR, str(exc))


def _status_after_assignee(task_status: object, assignee: object) -> str:
    """按 Task 四态规则推导「设置 / 清空 ``assignee`` 之后」的状态。

    规则与一次性迁移 ``_migrate_task_four_state``（``open`` + 有主 ⇒ ``assigned``）
    以及 ``create_task``（建任务时就按有无 assignee 落 ``assigned`` / ``open``）同源：

    - ``open`` + 有主 ⇒ ``assigned``：有主未开工 = 已分配；
    - ``assigned`` + 无主 ⇒ ``open``：撤回 / 拒绝后回到可领取；
    - ``in_progress`` / ``resolved`` / 终态一律原样返回 —— 改派只换人，不越权推状态机。
    """
    current = str(task_status or "").strip()
    has_owner = bool(str(assignee or "").strip())
    lowered = current.lower()
    if lowered == "open" and has_owner:
        return "assigned"
    if lowered == "assigned" and not has_owner:
        return "open"
    return current


def dispatch(
    credential: subjects.Credential | None,
    *,
    task_id: str,
    to_uid: str,
    note: str = "",
    expected_revision: int | None = None,
    request_id: str = "",
    idempotency_key: str = "",
    conn: sqlite3.Connection | None = None,
    path: str | None = None,
    now_ms: int | None = None,
) -> CommandResult:
    """把任务派给 ``to_uid``（``task:dispatch`` = maintainer）。

    ``open`` 且有主的任务落 ``assigned``（有主未开工 = 已分配，与 ``create_task`` 同源，
    见 :func:`_status_after_assignee`）；``in_progress`` / 终态不动。同一个人再派一次
    且状态已一致 ⇒ 200 ``changed=false``（不涨 revision、不写事件）；旧数据里
    ``open + assignee`` 的不一致行在这一次里被顺手扶正成 ``assigned``。
    """
    task_s = str(task_id or "").strip()
    target = str(to_uid or "").strip()
    if not task_s or not target:
        return _fail(CODE_INVALID_ARGUMENT, "task_id 与 to_uid 必填")
    now = _now(now_ms)
    try:
        with _transaction(conn, path=path) as conn:
            broken = _precondition(conn, "dispatch")
            if broken is not None:
                return broken
            task = _read_task(conn, task_s)
            if task is None:
                return _fail(CODE_TASK_NOT_FOUND, f"task={task_s}")
            # 入参可能是可读编号 task_key（T-00-091）⇒ 后面一律用行里的规范 id
            task_s = str(task["id"] or task_s)
            project = subjects.project_of_story(conn, str(task["issue_id"] or ""))
            subject = _verify(
                credential, conn, now_ms=now, project_id=project, action="task:dispatch"
            )
            if not subject.verified:
                return _from_subject(subject)
            if subjects.resolve_account(target, conn=conn) is None:
                return _fail(CODE_INVALID_ARGUMENT, f"目标账号不在账上：{target}")

            key, early = _idem_begin(
                conn,
                credential,
                "dispatch",
                {"task_id": task_s, "to_uid": target, "note": note},
                idempotency_key,
            )
            if early is not None:
                return early

            current = _revision_of(task)
            expected = current if expected_revision is None else int(expected_revision)
            if expected != current:
                return _fail(
                    CODE_VERSION_CONFLICT,
                    f"revision {expected} != {current}",
                    current_revision=current,
                )
            # 四态规则：open + 有主 ⇒ assigned（与 create_task / 迁移同源）；其余状态原样。
            next_status = _status_after_assignee(task["status"], target)
            if (
                str(task["assignee"] or "").strip() == target
                and next_status == str(task["status"] or "").strip()
            ):
                result = CommandResult(
                    True,
                    "",
                    200,
                    {"task_id": task_s, "assignee": target, "revision": current, "changed": False},
                    revision=current,
                )
                _idem_finish(conn, credential, key, result)
                return result

            updated = conn.execute(
                "UPDATE flow_tasks SET assignee = ?, status = ?, revision = revision + 1 "
                "WHERE id = ? AND revision = ?",
                (target, next_status, task_s, current),
            )
            if int(updated.rowcount or 0) == 0:
                return _fail(CODE_VERSION_CONFLICT, "任务在判定后被改动", current_revision=current)
            _emit(
                conn,
                "task.dispatched",
                "task",
                task_s,
                subject=subject,
                project_id=project,
                before_rev=current,
                after_rev=current + 1,
                payload={"to_uid": target, "from_uid": str(task["assignee"] or ""), "note": note},
                request_id=request_id,
                idempotency_key=idempotency_key,
                now_ms=now,
            )
            result = CommandResult(
                True,
                "",
                200,
                {"task_id": task_s, "assignee": target, "revision": current + 1, "changed": True},
                revision=current + 1,
            )
            _idem_finish(conn, credential, key, result)
            return result
    except _Unavailable as exc:
        return _fail(CODE_INTERNAL_ERROR, str(exc))


# ══════════════════════════════════════════════════════════════════════════
# ②c assign（需求 / 缺陷的负责人 —— 内核里唯一写 ``issues.assignee`` 的入口）
# ══════════════════════════════════════════════════════════════════════════

def assign_issue(
    credential: subjects.Credential | None,
    *,
    issue_id: str,
    assignee_uid: str = "",
    reason: str = "",
    expected_revision: int | None = None,
    request_id: str = "",
    idempotency_key: str = "",
    conn: sqlite3.Connection | None = None,
    path: str | None = None,
    now_ms: int | None = None,
    account: subjects.Account | None = None,
) -> CommandResult:
    """把需求 / 缺陷指派给 ``assignee_uid``（``issue:assign`` = maintainer）。

    🔴 为什么必须有这条命令：``issues`` 自 037 起就有 ``assignee`` /
    ``assigner_uid`` / ``assigned_at_ms`` 三列，读面也一直在返回 ``assignee``，
    但**全仓没有任何写入口** —— 三列是死的，只有 ``flow_tasks.assignee`` 能被
    ``dispatch`` / ``reassign`` 写。结果就是「需求有负责人」这件事只能写在标题里，
    内核答不出「这条归谁」。

    ``assignee_uid=""`` 是**撤销指派**（不是「没填」）：缺字段由接口层挡成 400，
    空串是一个明确定义的动作 —— 清空行上的 assignee、把 ``assigned_at_ms`` 归零，
    但**保留** ``assigner_uid``（谁撤的）与事件（撤过这件事本身要留痕）。

    与 ``owner`` 的区别：``owner`` 是**派发权**（谁能把它派出去，单值、只能由人类
    转让）；``assignee`` 是**当前干活的人**（可以换、可以是分身、可以空着）。
    两者互不覆盖 —— 本命令绝不碰 ``issues.owner``。

    不改 ``status``：指派只换人，状态机仍归生命周期动作推（``open + assignee``
    在读面派生为 ``assigned``，见 :func:`flow.db.status_semantics`）。
    """
    issue_s = str(issue_id or "").strip()
    target = str(assignee_uid or "").strip()
    reason_s = str(reason or "").strip()
    if not issue_s:
        return _fail(CODE_INVALID_ARGUMENT, "issue_id 必填")
    now = _now(now_ms)
    body = {"issue_id": issue_s, "assignee_uid": target, "reason": reason_s}
    try:
        with _transaction(conn, path=path) as conn:
            broken = _precondition(conn, "assign_issue")
            if broken is not None:
                return broken
            story, outcome = _read_story_ref(conn, issue_s)
            if story is None:
                return _fail(
                    CODE_STORY_NOT_FOUND,
                    f"issue={_story_not_found_text(issue_s, outcome)}",
                )
            issue_s = str(story["id"] or issue_s)
            project = subjects.project_of_story(conn, issue_s)
            if not project:
                # 🔴 fail closed：没有项目 ⇒ 第 3 级角色判定整级被跳过，
                #    「任何调用者都能指派」不是宽松，是**控制失效**。
                #    指派是调度动作，宁可拒绝并说清补什么，也不默认放行。
                return _fail(
                    CODE_INVALID_ARGUMENT,
                    "Issue 未挂项目：无法按项目角色判定指派权（先补 project_id）",
                    issue_id=issue_s,
                )
            subject, authz_action = _verify_role_or_own(
                credential,
                conn,
                now_ms=now,
                project_id=project,
                issue_id=str(story["id"] or issue_s),
                role_action="issue:assign",
                own_action="issue:assign_own",
                account=account,
            )
            if not subject.verified:
                return _from_subject(subject)
            if authz_action == "issue:assign_own" and not target:
                # 转交才归当前经办人；撤销指派（空 assignee_uid）仍是 maintainer 的调度动作。
                return _fail(
                    subjects.CODE_FORBIDDEN_ROLE,
                    "issue:assign_own 只允许转交经办人；撤销指派需 maintainer",
                    failed_level=subjects.LEVEL_PROJECT_AUTHORIZED,
                    project_id=project,
                    issue_id=issue_s,
                )
            # 撤回不指定新人 ⇒ 不校验目标；换人才校验目标。
            # #141：目标是「身份标识」（profile id / legacy human: / 别名 / uid）
            # ⇒ 先解析成 canonical UID 再落库、再比成员；解析不了单独成码，
            #   与「解析到了但不是本项目成员」可区分。
            if target:
                resolution = subjects.resolve_identity(target, conn=conn)
                if not resolution.ok:
                    return _fail(
                        resolution.code,
                        resolution.detail or f"无法解析负责人身份：{target}",
                        project_id=project,
                        assignee_input=target,
                        resolution_status=resolution.status,
                    )
                target = resolution.uid
            # 判据 = **本项目成员**（项目角色是唯一控制面）：不在成员表上的 uid
            # 拿不到项目上下文，指派过去等于制造「看不见这条单的人」。
            if target and authz.role_of(target, project, conn=conn) is None:
                return _fail(
                    CODE_INVALID_ARGUMENT,
                    f"目标不是项目成员：{target}（先 grant 再指派）",
                    project_id=project,
                )

            key, early = _idem_begin(conn, credential, "assign_issue", body, idempotency_key)
            if early is not None:
                return early

            current = _revision_of(story)
            expected = current if expected_revision is None else int(expected_revision)
            if expected != current:
                return _fail(
                    CODE_VERSION_CONFLICT,
                    f"revision {expected} != {current}",
                    current_revision=current,
                )
            previous = str(story["assignee"] or "").strip()
            if previous == target:
                result = CommandResult(
                    True,
                    "",
                    200,
                    {
                        "issue_id": issue_s,
                        "assignee": target,
                        "previous_assignee": previous,
                        "revision": current,
                        "changed": False,
                    },
                    revision=current,
                )
                _idem_finish(conn, credential, key, result)
                return result

            updated = conn.execute(
                "UPDATE issues SET assignee = ?, assigner_uid = ?, assigned_at_ms = ?, "
                "revision = revision + 1 WHERE id = ? AND revision = ?",
                (target, str(getattr(subject, "uid", "") or ""), now if target else 0,
                 issue_s, current),
            )
            if int(updated.rowcount or 0) == 0:
                return _fail(CODE_VERSION_CONFLICT, "Issue 在判定后被改动", current_revision=current)
            # 0.6.0 · #407 M1b：handler 角色双写（空 target ⇒ 清角色行）
            status_policy.set_role(
                conn,
                issue_s,
                status_policy.ROLE_HANDLER,
                target,
                source="explicit",
                assigned_by=str(getattr(subject, "uid", "") or ""),
                assigned_at_ms=now if target else 0,
            )
            _emit(
                conn,
                "issue.assigned" if target else "issue.unassigned",
                "issue",
                issue_s,
                subject=subject,
                project_id=project,
                before_rev=current,
                after_rev=current + 1,
                payload={
                    "from_uid": previous,
                    "to_uid": target,
                    "reason": reason_s,
                    "authz_action": authz_action,
                },
                request_id=request_id,
                idempotency_key=idempotency_key,
                now_ms=now,
            )
            result = CommandResult(
                True,
                "",
                200,
                {
                    "issue_id": issue_s,
                    "assignee": target,
                    "previous_assignee": previous,
                    "revision": current + 1,
                    "changed": True,
                },
                revision=current + 1,
            )
            _idem_finish(conn, credential, key, result)
            return result
    except _Unavailable as exc:
        return _fail(CODE_INTERNAL_ERROR, str(exc))


# ══════════════════════════════════════════════════════════════════════════
# ①c update_issue（Issue 内容 / 类型编辑 —— #43 + #47）
# ══════════════════════════════════════════════════════════════════════════


#: 0.6.0 · #407 M1b：Issue 责任槽位列 → ``workflow_roles.key``（双写映射；没有对应
#: 内置角色的字段（``verifier_uid``）不在表内 ⇒ ``set_role`` 忽略）。
_WORKFLOW_ROLE_BY_SLOT_FIELD: dict[str, str] = {
    "reviewer_uid": status_policy.ROLE_REVIEWER,
    "qa_uid": status_policy.ROLE_QA,
}


def update_issue(
    credential: subjects.Credential | None,
    *,
    issue_id: str,
    title: str | None = None,
    content: str | None = None,
    type: str | None = None,
    parent_issue_id: str | None = None,
    verifier_uid: str | None = None,
    reviewer_uid: str | None = None,
    qa_uid: str | None = None,
    business_line_key: str | None = None,
    reason: str = "",
    expected_revision: int | None = None,
    request_id: str = "",
    idempotency_key: str = "",
    conn: sqlite3.Connection | None = None,
    path: str | None = None,
    now_ms: int | None = None,
    account: subjects.Account | None = None,
) -> CommandResult:
    """编辑 Issue 的 ``title`` / ``content`` / ``type``（``issue:update`` = developer）。

    🔴 为什么必须有这条命令（#43）：``issues.title`` / ``content`` 自建单起就**只写一次**
    —— 写错了只能删了重建，而删了会丢编号（``KEY-12``）、丢 ``domain_events``、丢
    Flow 绑定与项目上下文。编辑是「改一个字」的动作，不该等价于「换一张单」。

    🔴 为什么 ``type`` 也在这里（#47）：工具 / API 都能在创建时传 ``type`` 之后，
    「传错了改不了」就成了新的窗户纸 —— 两个单同批交付，不留「能传错但改不了」的窗口。

    🔴 为什么 ``parent_issue_id`` 也在这里（0.7.3 · #268）：``create_issue`` 早就收它，
    但改不了 ⇒ 挂错父项只能删了重建（丢编号 / 丢事件 / 丢绑定）。``None`` = 不改；
    ``""`` = **清回顶层**；非空 = 挂到该父项（与创建同一套校验：存在、未软删、同项目，
    见 :func:`_resolve_parent_issue`；另加编辑路径才有的自引用 / 成环判据）。

    判定顺序（顺序即判据）：

    1. 形状（**鉴权之前**）：空 ``title`` / 超 200 字符 / 非法 ``type`` ⇒ 400
       ``invalid_argument``（``details.reason`` 分别 ``title_required`` /
       ``title_too_long`` / ``invalid_type``）。写错的值不该先换来一条拒绝审计。
    2. Issue 不存在 / 已软删（``deleted_at_ms`` 非空）⇒ 404 ``story_not_found``
       —— 「软删」与「不存在」同一口径，不泄露它曾经存在。
    3. 没挂项目 ⇒ 400（fail closed：没有项目就没有第 3 级角色判定，不能默认放行）。
    4. 非成员 / 角色不足 developer ⇒ 404 / 403（``_verify`` 的老规矩）。
       **例外（并集，2026-12-13 补充裁定）**：``issues.user_id == 调用者`` 时
       「角色 ≥ developer」这一级不判 —— reporter 能改**自己创建**的 Issue，
       改别人的仍需 developer。凭据 / 账号 / 归属 / 授权四级照旧，不免。
    5. ``type`` **真的变了**却没给 ``reason`` ⇒ 400 ``reason_required``
       （改判是审计事件，必须回答「为什么」）。
    5b. ``parent_issue_id`` 非空 ⇒ :func:`_resolve_parent_issue`（存在 / 未软删 / 同项目，
       以及编辑路径才判的自引用 / 成环）⇒ 400 ``invalid_argument`` + 各自 ``reason``
       —— 与创建同一段判据（判据在**鉴权之后**跑：父项存在性不向无权者泄露）。
    6. 同值 ⇒ 200 ``changed=false``：不涨 ``revision``、不写 ``updated_at``、不写事件。
    7. 有变化 ⇒ 条件更新（``WHERE revision = 读到的版本``）``revision+1``；
       读后被别人改过（``rowcount == 0`` 或 ``expected_revision`` 不符）⇒ 409
       ``version_conflict`` —— 不静默覆盖别人的改动。

    审计（同一 PATCH 可产生多条，按 ``revision`` / ``request_id`` 关联）：
    ``type`` 变更写 ``issue.type_changed``（from / to / reason / actor），
    ``title`` / ``content`` 变更写 ``issue.updated``（fields_changed / old / new / reason），
    ``parent_issue_id`` 变更写 ``issue.parent_changed``（from / to / reason / actor）。

    ``None`` = **字段缺省 ⇒ 不改**。显式 ``null`` 在接口层就被拒成 400：
    「没提这个字段」与「把它清空」是两件事，``null`` 只表达前者的歧义，服务端不接受。
    """
    issue_s = str(issue_id or "").strip()
    if not issue_s:
        return _fail(CODE_INVALID_ARGUMENT, "issue_id 必填", reason="issue_id_required")

    title_s: str | None = None
    if title is not None:
        title_s = str(title).strip()
        if not title_s:
            return _fail(
                CODE_INVALID_ARGUMENT, "title 不能为空（空串不是「不改」，是不合法）",
                reason="title_required",
            )
        if len(title_s) > TITLE_MAX:
            return _fail(
                CODE_INVALID_ARGUMENT,
                f"title 超过 {TITLE_MAX} 字符（收到 {len(title_s)}）",
                reason="title_too_long",
                max_length=TITLE_MAX,
            )

    content_s: str | None = None
    if content is not None:
        if not isinstance(content, str):
            return _fail(CODE_INVALID_ARGUMENT, "content 必须是字符串", reason="content_not_string")
        content_s = content

    type_s: str | None = None
    if type is not None:
        # 🔴 显式空串**不是**「不改」，也**不是** story（#43 follow-up）：
        #    ``normalize_type("")`` 会返回 ``story``，对一条 bug 调
        #    ``PATCH {"type": ""}`` 就等于**静默改判**成需求 —— 违反「非法 type 400，
        #    不静默落 story」。空串在这里明确拒绝，再把非空值交给同一套归一
        #    （非法 ⇒ 400，**不静默降级**）。
        if not str(type).strip():
            return _fail(
                CODE_INVALID_ARGUMENT,
                "type 不能为空串（空串既不是「不改」，也不是 story）",
                reason="invalid_type",
            )
        try:
            type_s = issue_store.normalize_type(type)
        except ValueError as exc:
            return _fail(CODE_INVALID_ARGUMENT, str(exc), reason="invalid_type")

    reason_s = str(reason or "").strip()
    now = _now(now_ms)
    # 幂等指纹只描述「本次请求要什么」：缺省与显式空串必须可区分（``None`` ≠ ``""``），
    # 否则「清空 content」与「不改 content」会共用同一把幂等键的指纹。
    body = {
        "issue_id": issue_s,
        "title": title_s,
        "content": content_s,
        "type": type_s,
        "parent_issue_id": (
            str(parent_issue_id).strip() if parent_issue_id is not None else None
        ),
        "verifier_uid": str(verifier_uid).strip() if verifier_uid is not None else None,
        "reviewer_uid": str(reviewer_uid).strip() if reviewer_uid is not None else None,
        "qa_uid": str(qa_uid).strip() if qa_uid is not None else None,
        "business_line_key": str(business_line_key).strip() if business_line_key is not None else None,
        "reason": reason_s,
    }
    try:
        # 老库补列：与 create_issue / update_project 同一手法（绝不手写 ALTER）。
        flow_db.ensure_schema(path)
        with _transaction(conn, path=path) as work:
            broken = _precondition(work, "update_issue")
            if broken is not None:
                return broken
            # 🔴 软删显式过滤（026）：``deleted_at_ms`` 非空 ⇒ 与「不存在」同义。
            #    ``_alive_filter`` 是读侧 / 删除路径共用的那一个判据（列未装 ⇒ 空串，
            #    老库上本来就没有软删行）。
            row, outcome = flow_db.resolve_issue_ref(work, issue_s, alive_only=True)
            if row is None:
                return _fail(
                    CODE_STORY_NOT_FOUND,
                    f"issue={flow_db.issue_ref_missing_detail(issue_s, outcome)}",
                )
            internal_id = str(row["id"] or "")
            project = subjects.project_of_story(work, internal_id)
            if not project:
                # 与 assign_issue 同一条纪律：没有项目 ⇒ 角色判定整级被跳过 ⇒ 拒绝。
                return _fail(
                    CODE_INVALID_ARGUMENT,
                    "Issue 未挂项目：无法按项目角色判定编辑权（先补 project_id）",
                    issue_id=internal_id,
                )
            # 🔴 编辑权 = **创建者本人** OR 项目角色 ≥ developer（2026-12-13 补充裁定）。
            #    并集只放宽第 5 级（角色）：凭据 / 账号 / 归属 / 授权四级照旧判，
            #    失败档也照旧 —— 创建者身份**不能**免掉「凭据过期」或「归属被撤」。
            #    为什么创建者这一条要单独存在：reporter 写错了自己建的这条单，
            #    不该为了改一个字去找 maintainer，更不该删了重建。
            subject = _verify(
                credential, work, now_ms=now, project_id=project,
                action="issue:update", account=account,
            )
            creator = str(row["user_id"] or "")
            # ``acting_as=owner`` 时代理的是别人 ⇒ 不算「本人所写」
            is_creator = bool(
                creator
                and creator == subject.uid
                and isinstance(credential, subjects.Credential)
                and creator == credential.normalized_uid
            )
            if (
                not subject.verified
                and is_creator
                and subject.code == subjects.CODE_FORBIDDEN_ROLE
            ):
                # 只作废角色那一级：project_id 传空 ⇒ 第 5 级不评估（未评估 ≠ 通过），
                # 授权与归属仍逐级判，通过后才放行。
                subject = _verify(
                    credential, work, now_ms=now, project_id="",
                    action="issue:update", account=account,
                )
            if not subject.verified:
                # 🔴 非成员 / 项目不存在 ⇒ 对外与「这条单不存在」**同一口径**
                #    （404 ``story_not_found``），与 ``GET /v1/issues/{id}``
                #    （``reads.get_issue`` 的可见性过滤 + ``_deny_story``）逐字一致：
                #    同一资源的作用域内「看不见」就该长得像「没有」。真实原因由
                #    ``_fail`` 带 ``failed_level`` 交给接口层落审计。
                if subject.code in (
                    subjects.CODE_FORBIDDEN_PROJECT,
                    CODE_PROJECT_NOT_FOUND,
                ):
                    return _fail(
                        CODE_STORY_NOT_FOUND,
                        f"issue={issue_s}",
                        failed_level=subject.failed_level,
                    )
                return _from_subject(subject)
            key, early = _idem_begin(work, credential, "update_issue", body, idempotency_key)
            if early is not None:
                return early

            # 0.4.0 · #261：Issue 级责任槽位（verifier_uid / reviewer_uid / qa_uid）。
            # ``None`` = 不改；``""`` = 清空；非空 = 设成该 uid（须是项目成员）。
            # 权限与 ``issue:assign`` 同档（maintainer）—— 编辑正文是 developer 的事，
            # 指定责任人是调度动作。
            role_slots = {
                "verifier_uid": verifier_uid,
                "reviewer_uid": reviewer_uid,
                "qa_uid": qa_uid,
            }
            role_updates: dict[str, str] = {}
            if any(value is not None for value in role_slots.values()):
                if not authz.has_role(subject.uid, project, "maintainer", conn=work):
                    return _fail(
                        subjects.CODE_FORBIDDEN_ROLE,
                        "设置完成确认人 / 门禁判定人需要项目管理员（maintainer / owner）",
                        failed_level=subjects.LEVEL_PROJECT_AUTHORIZED,
                        project_id=project,
                    )
                for field, raw in role_slots.items():
                    if raw is None:
                        continue
                    target = str(raw).strip()
                    if target:
                        resolution = subjects.resolve_identity(target, conn=work)
                        if not resolution.ok:
                            return _fail(
                                resolution.code,
                                resolution.detail or f"无法解析责任槽位身份：{target}",
                                field=field,
                            )
                        if authz.role_of(resolution.uid, project, conn=work) is None:
                            return _fail(
                                CODE_INVALID_ARGUMENT,
                                f"目标不是项目成员：{resolution.uid}（先 grant 再指定）",
                                field=field,
                                project_id=project,
                            )
                        target = resolution.uid
                    role_updates[field] = target

            # 0.4.0 · 卡 8 / #267：业务线分类（单值）。``None`` = 不改；``""`` = 清回未分类；
            # 非空 = 设成该业务线（须已定义，未知 ⇒ 400 unknown_business_line）+ 现算摘要。
            # 🔴 只改分类：**不**动 flow 绑定（组装后的实例是主 Flow 快照，不被追溯改写）。
            branch_change: tuple[str, str, str] | None = None
            if business_line_key is not None:
                before_branch = str(row["business_line_key"] or "").strip()
                target_branch = str(business_line_key).strip()
                target_digest = ""
                if target_branch:
                    try:
                        target_line = business_line_store.load_definition(target_branch)
                    except business_line_store.BusinessLineError as exc:
                        return _fail(
                            CODE_INVALID_ARGUMENT, str(exc),
                            reason="unknown_business_line", field="business_line_key",
                        )
                    target_digest = business_line_store.definition_digest(target_line)
                if target_branch != before_branch:
                    branch_change = (before_branch, target_branch, target_digest)

            # 0.7.3 · #268：重挂父工作项。``None`` = 不改；``""`` = 清回顶层；非空 = 挂到
            # 该父项（与 ``create_issue`` 同一套校验：存在 / 未软删 / 同项目 + 不许自引用
            # 或成环 —— 都收在 :func:`_resolve_parent_issue` 里，不在这里复制第二份判据）。
            parent_change: tuple[str, str] | None = None
            if parent_issue_id is not None:
                before_parent = str(row["parent_issue_id"] or "").strip()
                target_parent = str(parent_issue_id).strip()
                if target_parent:
                    target_parent, parent_error = _resolve_parent_issue(
                        work, target_parent, project_id=project, self_id=internal_id
                    )
                    if parent_error is not None:
                        return parent_error
                if target_parent != before_parent:
                    parent_change = (before_parent, target_parent)

            current = _revision_of(row)
            expected = current if expected_revision is None else int(expected_revision)
            if expected != current:
                return _fail(
                    CODE_VERSION_CONFLICT,
                    f"revision {expected} != {current}",
                    current_revision=current,
                )

            old_title = str(row["title"] or "")
            old_content = str(row["content"] or "")
            old_type = str(row["type"] or "").strip().lower() or issue_store.ISSUE_TYPE_STORY
            new_title = old_title if title_s is None else title_s
            new_content = old_content if content_s is None else content_s
            new_type = old_type if type_s is None else type_s

            fields_changed = [
                name
                for name, before, after in (
                    ("title", old_title, new_title),
                    ("content", old_content, new_content),
                )
                if before != after
            ]
            type_changed = new_type != old_type
            role_changes: dict[str, tuple[str, str]] = {}
            for field, target in role_updates.items():
                before_role = str(row[field] or "").strip()
                if before_role != target:
                    role_changes[field] = (before_role, target)
            if type_changed and not reason_s:
                # 改判要能回答「为什么」—— 审计与读面都靠这句解释前后矛盾的历史。
                return _fail(
                    flow_lifecycle.CODE_REASON_REQUIRED,
                    "改 type 必须给出 reason（为什么改判）",
                    issue_id=internal_id,
                )

            if (
                not fields_changed
                and not type_changed
                and not role_changes
                and branch_change is None
                and parent_change is None
            ):
                # 同值 no-op：200 + changed=false。不涨 revision、不动 updated_at、不写事件。
                result = CommandResult(
                    True,
                    "",
                    200,
                    {
                        "issue_id": internal_id,
                        "issue_key": str(row["issue_key"] or ""),
                        "title": old_title,
                        "content": old_content,
                        "type": old_type,
                        # 0.7.3 · #268：父工作项回显（同值 no-op 也给当前值）
                        "parent_issue_id": str(row["parent_issue_id"] or "").strip(),
                        "verifier_uid": str(row["verifier_uid"] or "").strip(),
                        "reviewer_uid": str(row["reviewer_uid"] or "").strip(),
                        "qa_uid": str(row["qa_uid"] or "").strip(),
                        # 0.4.0 · 卡 8 / #267：业务线分类回显（同值 no-op 也给当前值）
                        "business_line_key": str(row["business_line_key"] or "").strip(),
                        "business_line_digest": str(row["business_line_digest"] or "").strip(),
                        "revision": current,
                        "changed": False,
                    },
                    revision=current,
                )
                _idem_finish(work, credential, key, result)
                return result

            role_set_sql = ""
            role_params: list[Any] = []
            for field, (_before, target) in role_changes.items():
                role_set_sql += f", {field} = ?"
                role_params.append(target)
            branch_set_sql = ""
            branch_params: list[Any] = []
            if branch_change is not None:
                branch_set_sql = ", business_line_key = ?, business_line_digest = ?"
                branch_params = [branch_change[1], branch_change[2]]
            parent_set_sql = ""
            parent_params: list[Any] = []
            if parent_change is not None:
                parent_set_sql = ", parent_issue_id = ?"
                parent_params = [parent_change[1]]
            updated = work.execute(
                "UPDATE issues SET title = ?, content = ?, type = ?"
                + role_set_sql
                + branch_set_sql
                + parent_set_sql
                + ", revision = revision + 1, updated_at = datetime('now', 'localtime') "
                "WHERE id = ? AND revision = ?",
                (
                    new_title,
                    new_content,
                    new_type,
                    *role_params,
                    *branch_params,
                    *parent_params,
                    internal_id,
                    current,
                ),
            )
            if int(updated.rowcount or 0) == 0:
                return _fail(
                    CODE_VERSION_CONFLICT, "Issue 在判定后被改动", current_revision=current
                )

            # 0.6.0 · #407 M1b：责任槽位 → ``issue_roles`` 双写（reviewer_uid / qa_uid 是
            # ``workflow_roles`` 的内置角色；``verifier_uid`` 不是角色，set_role 自行跳过）
            for field, (_before, target) in role_changes.items():
                status_policy.set_role(
                    work,
                    internal_id,
                    _WORKFLOW_ROLE_BY_SLOT_FIELD.get(field, ""),
                    target,
                    source="explicit",
                    assigned_by=subject.uid,
                    assigned_at_ms=now,
                )

            if type_changed:
                _emit(
                    work,
                    "issue.type_changed",
                    "issue",
                    internal_id,
                    subject=subject,
                    project_id=project,
                    before_rev=current,
                    after_rev=current + 1,
                    payload={
                        "from": old_type,
                        "to": new_type,
                        "reason": reason_s,
                        "actor": subject.uid,
                    },
                    request_id=request_id,
                    idempotency_key=idempotency_key,
                    now_ms=now,
                )
            if fields_changed:
                _emit(
                    work,
                    "issue.updated",
                    "issue",
                    internal_id,
                    subject=subject,
                    project_id=project,
                    before_rev=current,
                    after_rev=current + 1,
                    payload={
                        "fields_changed": fields_changed,
                        "old": {"title": old_title, "content": old_content},
                        "new": {"title": new_title, "content": new_content},
                        "reason": reason_s,
                    },
                    request_id=request_id,
                    idempotency_key=idempotency_key,
                    now_ms=now,
                )
            for field, (before_role, target) in role_changes.items():
                _emit(
                    work,
                    "issue.role_assigned" if target else "issue.role_cleared",
                    "issue",
                    internal_id,
                    subject=subject,
                    project_id=project,
                    before_rev=current,
                    after_rev=current + 1,
                    payload={
                        "role": field[: -len("_uid")],
                        "from_uid": before_role,
                        "to_uid": target,
                        "reason": reason_s,
                        "actor": subject.uid,
                    },
                    request_id=request_id,
                    idempotency_key=idempotency_key,
                    now_ms=now,
                )
            if branch_change is not None:
                _emit(
                    work,
                    "issue.business_line_changed",
                    "issue",
                    internal_id,
                    subject=subject,
                    project_id=project,
                    before_rev=current,
                    after_rev=current + 1,
                    payload={
                        "from": branch_change[0],
                        "to": branch_change[1],
                        "digest": branch_change[2],
                        "reason": reason_s,
                        "actor": subject.uid,
                    },
                    request_id=request_id,
                    idempotency_key=idempotency_key,
                    now_ms=now,
                )
            if parent_change is not None:
                # 0.7.3 · #268：重挂 / 清空父工作项 —— old→new 与既有 ``issue.sprint_changed``
                # / ``issue.target_version_changed`` 同族（清空时 ``to`` 为空串）。
                _emit(
                    work,
                    "issue.parent_changed",
                    "issue",
                    internal_id,
                    subject=subject,
                    project_id=project,
                    before_rev=current,
                    after_rev=current + 1,
                    payload={
                        "from": parent_change[0],
                        "to": parent_change[1],
                        "reason": reason_s,
                        "actor": subject.uid,
                    },
                    request_id=request_id,
                    idempotency_key=idempotency_key,
                    now_ms=now,
                )
            result = CommandResult(
                True,
                "",
                200,
                {
                    "issue_id": internal_id,
                    "issue_key": str(row["issue_key"] or ""),
                    "title": new_title,
                    "content": new_content,
                    "type": new_type,
                    # 0.7.3 · #268：父工作项回显（未改动的字段返回当前值）
                    "parent_issue_id": (
                        parent_change[1]
                        if parent_change is not None
                        else str(row["parent_issue_id"] or "").strip()
                    ),
                    # 0.4.0 · #261：责任槽位回显（未改动的字段返回当前值）
                    "verifier_uid": role_updates.get(
                        "verifier_uid", str(row["verifier_uid"] or "").strip()
                    ),
                    "reviewer_uid": role_updates.get(
                        "reviewer_uid", str(row["reviewer_uid"] or "").strip()
                    ),
                    "qa_uid": role_updates.get("qa_uid", str(row["qa_uid"] or "").strip()),
                    # 0.4.0 · 卡 8 / #267：业务线分类回显（未改动的字段返回当前值）
                    "business_line_key": (
                        branch_change[1]
                        if branch_change is not None
                        else str(row["business_line_key"] or "").strip()
                    ),
                    "business_line_digest": (
                        branch_change[2]
                        if branch_change is not None
                        else str(row["business_line_digest"] or "").strip()
                    ),
                    "revision": current + 1,
                    "changed": True,
                },
                revision=current + 1,
            )
            _idem_finish(work, credential, key, result)
            return result
    except _Unavailable as exc:
        return _fail(CODE_INTERNAL_ERROR, str(exc))
    except sqlite3.IntegrityError as exc:
        return _fail(CODE_INVALID_ARGUMENT, f"约束冲突：{exc}")


# ══════════════════════════════════════════════════════════════════════════
# ①e Task / Phase 标题编辑（0.5.3 · #401）
# ══════════════════════════════════════════════════════════════════════════
#
# 为什么必须有（#401）：Task / Phase 的 ``title`` 是**写一次**的 —— 写错了只有两条
# 路：重建 Task（烧掉一个 task_key、留下一条 cancelled 行、断掉 claim / run /
# delivery 的引用）或者直接 ``UPDATE flow.db``（绕过版本、角色与审计）。Issue 的
# ``title`` / ``content`` 在 #43 就修掉了（:func:`update_issue`），这一层是它的
# Task / Phase 对偶。

#: Task / Phase 标题编辑的 body 白名单（**只认** ``title``；未知字段 400）
TITLE_UPDATE_BODY_FIELDS: tuple[str, ...] = ("title",)

#: Task 标题编辑的「维护者」角色动作（作用域 ``task:manage``）。
#: 与 #284 的 cancel / refuse 走**同一个**角色动作 —— 不新开权限档，也不新增
#: 第二个维护者动作名（多一个动作名就多一条要显式授给存量智能体的债）。
TASK_TITLE_ROLE_ACTION = "task:update_status"
#: Task 标题编辑的 own 条件动作（developer 档；作用域 ``task:work``）。
#: 条件 = 该 Task 的 assignee / Issue 当前经办人 / 活跃 claim 持有者。
TASK_TITLE_OWN_ACTION = "task:update_own"

#: 审计事件名（与 ``task.appended`` / ``task.cancelled`` / ``task.resolved`` 同族）
ACTION_TASK_UPDATED = "task.updated"
ACTION_PHASE_UPDATED = "phase.updated"


def _normalize_title_arg(title: Any) -> tuple[str, CommandResult | None]:
    """标题参数归一 + 形状校验（与 :func:`update_issue` **同一口径**）。

    返回 ``(title_s, error)``：``error`` 非空 ⇒ 立刻返回它（400，鉴权之前）。
    空串 / 只有空白 ⇒ ``title_required``；超 ``TITLE_MAX`` ⇒ ``title_too_long``；
    非字符串 ⇒ ``title_not_string``（不 ``str()`` 硬转：那会把 42 静默改成 "42"）。
    """
    if not isinstance(title, str):
        return "", _fail(CODE_INVALID_ARGUMENT, "title 必须是字符串", reason="title_not_string")
    title_s = title.strip()
    if not title_s:
        return "", _fail(
            CODE_INVALID_ARGUMENT,
            "title 不能为空（空串不是「不改」，是不合法）",
            reason="title_required",
        )
    if len(title_s) > TITLE_MAX:
        return "", _fail(
            CODE_INVALID_ARGUMENT,
            f"title 超过 {TITLE_MAX} 字符（收到 {len(title_s)}）",
            reason="title_too_long",
            max_length=TITLE_MAX,
        )
    return title_s, None


def update_task_title(
    credential: subjects.Credential | None,
    *,
    task_id: str,
    title: str,
    expected_revision: int | None = None,
    source: str = "api",
    request_id: str = "",
    idempotency_key: str = "",
    conn: sqlite3.Connection | None = None,
    path: str | None = None,
    now_ms: int | None = None,
    account: subjects.Account | None = None,
) -> CommandResult:
    """改一个 Task 的 ``title``（``PATCH /v1/tasks/{taskId}``）。

    判定顺序（顺序即判据）：

    1. 形状（**鉴权之前**）：``task_id`` 必填 / ``title`` 非空且 ≤ ``TITLE_MAX``
       ⇒ 否则 400（``task_id_required`` / ``title_required`` / ``title_too_long`` /
       ``title_not_string``）。写错的值不该先换来一条拒绝审计。
    2. Task 不存在 ⇒ 404 ``task_not_found``（入参可以是内部 id 或 ``task_key``）。
    3. Issue 未挂项目 ⇒ 400（fail closed：没有项目就没有项目级角色判定）。
    4. 权限 = **维护者档**（``task:update_status`` / 作用域 ``task:manage``）
       **或** own 条件层（``task:update_own`` / 作用域 ``task:work`` + 条件：
       该 Task 的当前 assignee、Issue 当前经办人、活跃 claim 持有者）。
       条件不过 ⇒ 403 ``forbidden_role``（对外与「角色不够」同形）。
    5. 版本：``expected_revision``（``If-Match``）与当前不符 ⇒ 409
       ``version_conflict`` —— 不静默覆盖别人的改动。
    6. 同值 ⇒ 200 ``changed=false``：不涨 ``revision``、不写事件。
    7. 有变化 ⇒ ``UPDATE ... SET title = ?, revision = revision + 1 WHERE id = ?
       AND revision = ?``（被抢跑 ⇒ 409）+ 一条 ``task.updated``（同事务）。

    只改 ``title``：``status``（有自己的迁移）、``assignee``（``reassign``）、
    ``task_key``（#326 永久不可变）都不在这里动。
    """
    task_ref = str(task_id or "").strip()
    if not task_ref:
        return _fail(CODE_INVALID_ARGUMENT, "task_id 必填", reason="task_id_required")
    title_s, title_error = _normalize_title_arg(title)
    if title_error is not None:
        return title_error
    source_s = str(source or "").strip() or "api"
    now = _now(now_ms)
    body = {"task_id": task_ref, "title": title_s}
    try:
        # 老库补列：与 update_issue / create_issue 同一手法（绝不手写 ALTER）。
        flow_db.ensure_schema(path)
        with _transaction(conn, path=path) as work:
            broken = _precondition(work, "update_task_title")
            if broken is not None:
                return broken
            task = _read_task(work, task_ref)
            if task is None:
                return _fail(CODE_TASK_NOT_FOUND, f"task={task_ref}")
            task_s = str(task["id"] or task_ref)
            issue_s = str(task["issue_id"] or "")
            project = subjects.project_of_story(work, issue_s)
            if not project:
                return _fail(
                    CODE_INVALID_ARGUMENT,
                    "Task 所属 Issue 未挂项目：无法按项目角色判定编辑权（先补 project_id）",
                    task_id=task_s,
                )
            subject, authz_action = _verify_role_or_own(
                credential,
                work,
                now_ms=now,
                project_id=project,
                issue_id=issue_s,
                role_action=TASK_TITLE_ROLE_ACTION,
                own_action=TASK_TITLE_OWN_ACTION,
                account=account,
                task_id=task_s,
            )
            if not subject.verified:
                return _from_subject(subject)
            key, early = _idem_begin(work, credential, "update_task_title", body, idempotency_key)
            if early is not None:
                return early

            current = _revision_of(task)
            expected = current if expected_revision is None else int(expected_revision)
            if expected != current:
                return _fail(
                    CODE_VERSION_CONFLICT,
                    f"revision {expected} != {current}",
                    current_revision=current,
                )
            old_title = str(task["title"] or "")
            if title_s == old_title:
                # 同值 no-op：200 + changed=false。不涨 revision、不写事件。
                result = CommandResult(
                    True,
                    "",
                    200,
                    {
                        "task_id": task_s,
                        "issue_id": issue_s,
                        "title": old_title,
                        "revision": current,
                        "changed": False,
                        "authz_action": authz_action,
                    },
                    revision=current,
                )
                _idem_finish(work, credential, key, result)
                return result

            updated = work.execute(
                "UPDATE flow_tasks SET title = ?, revision = revision + 1"
                " WHERE id = ? AND revision = ?",
                (title_s, task_s, current),
            )
            if int(updated.rowcount or 0) == 0:
                return _fail(
                    CODE_VERSION_CONFLICT, "Task 在判定后被改动", current_revision=current
                )
            _emit(
                work,
                ACTION_TASK_UPDATED,
                "task",
                task_s,
                subject=subject,
                project_id=project,
                before_rev=current,
                after_rev=current + 1,
                payload={
                    "task_id": task_s,
                    "issue_id": issue_s,
                    "old_title": old_title,
                    "new_title": title_s,
                    "actor_uid": subject.uid,
                    "source": source_s,
                    "authz_action": authz_action,
                },
                request_id=request_id,
                idempotency_key=idempotency_key,
                now_ms=now,
            )
            result = CommandResult(
                True,
                "",
                200,
                {
                    "task_id": task_s,
                    "issue_id": issue_s,
                    "title": title_s,
                    "revision": current + 1,
                    "changed": True,
                    "authz_action": authz_action,
                },
                revision=current + 1,
            )
            _idem_finish(work, credential, key, result)
            return result
    except _Unavailable as exc:
        return _fail(CODE_INTERNAL_ERROR, str(exc))


def update_phase_title(
    credential: subjects.Credential | None,
    *,
    phase_id: str,
    title: str,
    expected_revision: int | None = None,
    source: str = "api",
    request_id: str = "",
    idempotency_key: str = "",
    conn: sqlite3.Connection | None = None,
    path: str | None = None,
    now_ms: int | None = None,
    account: subjects.Account | None = None,
) -> CommandResult:
    """改一个 Phase 的 ``title``（``PATCH /v1/phases/{phaseId}``）。

    与 :func:`update_task_title` 对称，两处差别是**刻意的**：

    * **权限走 Issue 内容编辑同域**（``issue:update`` = developer + 创建者本人那条
      并集，与 :func:`update_issue` 逐字同判）—— Phase 是 Issue 的骨架，能改 Issue
      的标题 / 正文的人就能改它的阶段名；不为它新开一个角色档，也不把「改阶段名」
      降级成 task:work（那会让领了某个 Task 的人改写整张阶段图的名字）。
    * **版本列是新的**（061）：``flow_phases.revision``，默认 1，同样「同值不涨、
      有变化 +1、stale ⇒ 409」。

    判定顺序：形状（鉴权前）⇒ Phase 不存在 / 所属 Issue 不可见（软删 ⇒ 同 404）
    ⇒ Issue 未挂项目 400 ⇒ 权限（404 ``story_not_found`` / 403 ``forbidden_role``）
    ⇒ 版本 ⇒ 同值 no-op ⇒ 更新 + 一条 ``phase.updated``（同事务）。
    """
    phase_s = str(phase_id or "").strip()
    if not phase_s:
        return _fail(CODE_INVALID_ARGUMENT, "phase_id 必填", reason="phase_id_required")
    title_s, title_error = _normalize_title_arg(title)
    if title_error is not None:
        return title_error
    source_s = str(source or "").strip() or "api"
    now = _now(now_ms)
    body = {"phase_id": phase_s, "title": title_s}
    try:
        # 老库补列（061）：flow_phases.revision —— 与 update_issue 同一手法。
        flow_db.ensure_schema(path)
        with _transaction(conn, path=path) as work:
            broken = _precondition(work, "update_phase_title")
            if broken is not None:
                return broken
            phase = work.execute(
                "SELECT * FROM flow_phases WHERE id = ?", (phase_s,)
            ).fetchone()
            if phase is None:
                return _fail(CODE_PHASE_NOT_FOUND, f"phase={phase_s}")
            # 所属 Issue：与读面同一口径（软删 ≡ 不存在）。
            row, outcome = flow_db.resolve_issue_ref(
                work, str(phase["issue_id"] or ""), alive_only=True
            )
            if row is None:
                return _fail(
                    CODE_STORY_NOT_FOUND,
                    f"issue={flow_db.issue_ref_missing_detail(str(phase['issue_id'] or ''), outcome)}",
                )
            internal_id = str(row["id"] or "")
            project = subjects.project_of_story(work, internal_id)
            if not project:
                return _fail(
                    CODE_INVALID_ARGUMENT,
                    "Phase 所属 Issue 未挂项目：无法按项目角色判定编辑权（先补 project_id）",
                    issue_id=internal_id,
                )
            # 权限与 update_issue **逐字同判**：角色 ≥ developer（``issue:update``）
            # 并集「创建者本人」（reporter 能改自己建的那条 Issue 的阶段名）。
            subject = _verify(
                credential, work, now_ms=now, project_id=project,
                action="issue:update", account=account,
            )
            creator = str(row["user_id"] or "")
            is_creator = bool(
                creator
                and creator == subject.uid
                and isinstance(credential, subjects.Credential)
                and creator == credential.normalized_uid
            )
            if (
                not subject.verified
                and is_creator
                and subject.code == subjects.CODE_FORBIDDEN_ROLE
            ):
                subject = _verify(
                    credential, work, now_ms=now, project_id="",
                    action="issue:update", account=account,
                )
            if not subject.verified:
                if subject.code in (
                    subjects.CODE_FORBIDDEN_PROJECT,
                    CODE_PROJECT_NOT_FOUND,
                ):
                    return _fail(
                        CODE_STORY_NOT_FOUND,
                        f"issue={internal_id}",
                        failed_level=subject.failed_level,
                    )
                return _from_subject(subject)
            key, early = _idem_begin(work, credential, "update_phase_title", body, idempotency_key)
            if early is not None:
                return early

            current = _revision_of(phase)
            expected = current if expected_revision is None else int(expected_revision)
            if expected != current:
                return _fail(
                    CODE_VERSION_CONFLICT,
                    f"revision {expected} != {current}",
                    current_revision=current,
                )
            old_title = str(phase["title"] or "")
            if title_s == old_title:
                result = CommandResult(
                    True,
                    "",
                    200,
                    {
                        "phase_id": phase_s,
                        "issue_id": internal_id,
                        "title": old_title,
                        "revision": current,
                        "changed": False,
                    },
                    revision=current,
                )
                _idem_finish(work, credential, key, result)
                return result

            updated = work.execute(
                "UPDATE flow_phases SET title = ?, revision = revision + 1"
                " WHERE id = ? AND revision = ?",
                (title_s, phase_s, current),
            )
            if int(updated.rowcount or 0) == 0:
                return _fail(
                    CODE_VERSION_CONFLICT, "Phase 在判定后被改动", current_revision=current
                )
            _emit(
                work,
                ACTION_PHASE_UPDATED,
                "phase",
                phase_s,
                subject=subject,
                project_id=project,
                before_rev=current,
                after_rev=current + 1,
                payload={
                    "phase_id": phase_s,
                    "issue_id": internal_id,
                    "old_title": old_title,
                    "new_title": title_s,
                    "actor_uid": subject.uid,
                    "source": source_s,
                    "authz_action": "issue:update",
                },
                request_id=request_id,
                idempotency_key=idempotency_key,
                now_ms=now,
            )
            result = CommandResult(
                True,
                "",
                200,
                {
                    "phase_id": phase_s,
                    "issue_id": internal_id,
                    "title": title_s,
                    "revision": current + 1,
                    "changed": True,
                },
                revision=current + 1,
            )
            _idem_finish(work, credential, key, result)
            return result
    except _Unavailable as exc:
        return _fail(CODE_INTERNAL_ERROR, str(exc))


# ══════════════════════════════════════════════════════════════════════════
# ①d Issue 级门禁策略覆盖（PATCH /v1/issues/{issueId}/gate-policy，0.4.0 · 卡 7）
# ══════════════════════════════════════════════════════════════════════════

#: Issue 门禁策略字段（review_policy / qa_policy）+ 必填 reason（审计）。
ISSUE_GATE_POLICY_FIELDS: tuple[str, ...] = ("review_policy", "qa_policy", "reason")


def update_issue_gate_policy(
    credential: subjects.Credential | None,
    *,
    issue_id: str,
    review_policy: str | None = None,
    qa_policy: str | None = None,
    reason: str = "",
    request_id: str = "",
    idempotency_key: str = "",
    conn: sqlite3.Connection | None = None,
    path: str | None = None,
    now_ms: int | None = None,
) -> CommandResult:
    """改 Issue 级门禁覆盖（``PATCH /v1/issues/{issueId}/gate-policy``，0.4.0 · 卡 7）。

    ``review_policy`` / ``qa_policy`` ∈ ``inherit`` / ``require`` / ``skip``（默认
    ``inherit``）。**仅项目管理员**（maintainer / owner）可改 —— 普通经办人不能跳过
    门禁（403 ``forbidden_role``，复用 ``issue:gate_decide`` 维护者档）；``reason`` 必填。

    判定顺序（顺序即判据）：

    1. 形状：至少给一个策略字段；取值非法 / 空 reason ⇒ 400（在鉴权前，不换拒绝审计）。
    2. 凭据 / 账号 / 归属；非成员 / 项目不存在 ⇒ 404 ``story_not_found``（不区分）。
    3. 角色不足 maintainer ⇒ 403 ``forbidden_role``。
    4. 同值 no-op ⇒ 200 ``changed=false``，不写库、不写事件。
    5. 变更 ⇒ 落列 + ``revision+1`` + 每道变化的门禁写一条 ``issue.gate_policy_changed``
       （actor、gate_key、from/to、reason、effective = 新策略按项目开关解析出的有效值）。
    6. 变更后对**此刻正处在待判位置**且已不生效的门禁补记 ``skipped``（``only_at_position``）：
       已经通过 / 已经跳过的门禁是历史事实，不回溯；后续把开关打开只对尚未通过的门禁
       与新 Issue / 显式 reopen 之后的快照生效。
    """
    issue_s = str(issue_id or "").strip()
    if not issue_s:
        return _fail(CODE_INVALID_ARGUMENT, "issue_id 必填", reason="issue_id_required")
    if review_policy is None and qa_policy is None:
        return _fail(
            CODE_INVALID_ARGUMENT,
            "至少要给一个门禁策略字段（review_policy / qa_policy）",
            reason="no_gate_policy",
        )
    normalized: dict[str, str] = {}
    for field, raw in (("review_policy", review_policy), ("qa_policy", qa_policy)):
        if raw is None:
            continue
        if not isinstance(raw, str):
            return _fail(
                CODE_INVALID_ARGUMENT,
                f"{field} 只能是 {' / '.join(issue_gates.POLICIES)}",
                reason="invalid_gate_policy",
                field=field,
            )
        try:
            normalized[field] = issue_gates.normalize_policy(raw)
        except issue_gates.IssueGateError as exc:
            return _fail(
                CODE_INVALID_ARGUMENT, str(exc), reason="invalid_gate_policy", field=field
            )
    reason_s = str(reason or "").strip()
    if not reason_s:
        return _fail(
            flow_lifecycle.CODE_REASON_REQUIRED,
            "改门禁策略必须给出 reason（为什么跳过 / 要求这道门）",
            issue_id=issue_s,
        )
    now = _now(now_ms)
    body = {"issue_id": issue_s, **normalized, "reason": reason_s}
    try:
        flow_db.ensure_schema(path)
        with _transaction(conn, path=path) as work:
            broken = _precondition(work, "update_issue_gate_policy")
            if broken is not None:
                return broken
            row, outcome = flow_db.resolve_issue_ref(work, issue_s, alive_only=True)
            if row is None:
                return _fail(
                    CODE_STORY_NOT_FOUND,
                    f"issue={flow_db.issue_ref_missing_detail(issue_s, outcome)}",
                )
            internal_id = str(row["id"] or "")
            project = subjects.project_of_story(work, internal_id)
            if not project:
                return _fail(
                    CODE_INVALID_ARGUMENT,
                    "Issue 未挂项目：无法按项目角色判定门禁策略编辑权（先补 project_id）",
                    issue_id=internal_id,
                )
            # 门禁策略 = 调度 / 放行档：复用 issue:gate_decide（maintainer / owner）。
            subject = _verify(
                credential, work, now_ms=now, project_id=project, action="issue:gate_decide"
            )
            if not subject.verified:
                if subject.code in (
                    subjects.CODE_FORBIDDEN_PROJECT,
                    CODE_PROJECT_NOT_FOUND,
                ):
                    return _fail(
                        CODE_STORY_NOT_FOUND,
                        f"issue={issue_s}",
                        failed_level=subject.failed_level,
                    )
                return _from_subject(subject)
            key, early = _idem_begin(
                work, credential, "update_issue_gate_policy", body, idempotency_key
            )
            if early is not None:
                return early

            current = _revision_of(row)
            old_policies = {
                "review_policy": issue_gates.policy_of(row, issue_gates.GATE_REVIEW),
                "qa_policy": issue_gates.policy_of(row, issue_gates.GATE_QA),
            }
            new_policies = dict(old_policies)
            new_policies.update(normalized)
            policy_changes: dict[str, tuple[str, str]] = {
                field: (old_policies[field], new_policies[field])
                for field in normalized
                if old_policies[field] != new_policies[field]
            }
            if not policy_changes:
                projection = issue_gates.gate_projection(work, internal_id, row)
                result = CommandResult(
                    True,
                    "",
                    200,
                    {
                        "issue_id": internal_id,
                        "issue_key": str(row["issue_key"] or ""),
                        "status": str(row["status"] or ""),
                        "review_policy": new_policies["review_policy"],
                        "qa_policy": new_policies["qa_policy"],
                        "gate_policy": projection["gate_policy"],
                        "changed": False,
                        "revision": current,
                    },
                    revision=current,
                )
                _idem_finish(work, credential, key, result)
                return result

            updated = work.execute(
                "UPDATE issues SET review_policy = ?, qa_policy = ?,"
                " revision = revision + 1, updated_at = datetime('now', 'localtime')"
                " WHERE id = ? AND revision = ?",
                (new_policies["review_policy"], new_policies["qa_policy"], internal_id, current),
            )
            if int(updated.rowcount or 0) == 0:
                return _fail(
                    CODE_VERSION_CONFLICT, "Issue 在判定后被改动", current_revision=current
                )

            for field, (old_value, new_value) in policy_changes.items():
                gate_key = "review" if field == "review_policy" else "qa"
                switch_on = issue_gates.project_switch_on(work, project, gate_key)
                if new_value == issue_gates.POLICY_INHERIT:
                    effective = {"required": switch_on, "source": "project"}
                else:
                    effective = {
                        "required": new_value == issue_gates.POLICY_REQUIRE,
                        "source": "issue",
                    }
                _emit(
                    work,
                    "issue.gate_policy_changed",
                    "issue",
                    internal_id,
                    subject=subject,
                    project_id=project,
                    before_rev=current,
                    after_rev=current + 1,
                    payload={
                        "gate_key": gate_key,
                        "from": old_value,
                        "to": new_value,
                        "reason": reason_s,
                        "actor": subject.uid,
                        "effective": effective,
                        "project_switch": switch_on,
                    },
                    request_id=request_id,
                    idempotency_key=idempotency_key,
                    now_ms=now,
                )

            fresh = work.execute(
                "SELECT * FROM issues WHERE id = ?", (internal_id,)
            ).fetchone()
            # 跳过留痕：只记此刻正处在待判位置的门禁（已通过 / 已跳过的历史事实不改写）。
            issue_gates.record_skips(
                work,
                internal_id,
                fresh,
                actor_uid=subject.uid,
                audit_actor_uid=subject.audit_uid,
                actor_kind=subject.kind,
                actor_owner_uid=subject.owner_uid,
                reason=reason_s,
                now_ms=now,
                before_rev=current + 1,
                after_rev=current + 1,
                only_at_position=True,
            )
            projection = issue_gates.gate_projection(
                work, internal_id, fresh if fresh is not None else row
            )
            result = CommandResult(
                True,
                "",
                200,
                {
                    "issue_id": internal_id,
                    "issue_key": str(row["issue_key"] or ""),
                    "status": str(row["status"] or ""),
                    "review_policy": new_policies["review_policy"],
                    "qa_policy": new_policies["qa_policy"],
                    "gate_policy": projection["gate_policy"],
                    "changed": True,
                    "revision": current + 1,
                },
                revision=current + 1,
            )
            _idem_finish(work, credential, key, result)
            return result
    except _Unavailable as exc:
        return _fail(CODE_INTERNAL_ERROR, str(exc))
    except sqlite3.IntegrityError as exc:
        return _fail(CODE_INVALID_ARGUMENT, f"约束冲突：{exc}")


#: 改派响应的三个事实（契约 ``/v1/tasks/{taskId}/reassign`` 的 200 schema）。
_REASSIGN_FIELDS = ("inherited", "base_ref", "handoff_commit")


def _last_released_commit(conn: sqlite3.Connection, task_id: str) -> sqlite3.Row | None:
    """该任务**最后一条被钩子放行**的提交（``pushed_commits`` 只收放行记录）。

    只认 ``author_mismatch = 0``：作者与推送账号不一致的行虽然在表里（钩子放行
    但打了标记），却不能当继承基点 —— 继承的是「这个人产出的代码」，作者对不上
    的提交说不清是谁的产出。

    表缺失 / 读失败 ⇒ ``None``（老库没装后台钩子，改派照常可用，只是没有可继承
    的 commit）。
    """
    columns = guard.table_columns(conn, "pushed_commits")
    if not {"ref", "commit_sha"} <= columns:
        return None
    where = " WHERE task_id = ?"
    params: list[Any] = [str(task_id)]
    if "author_mismatch" in columns:
        where += " AND author_mismatch = 0"
    try:
        return conn.execute(
            "SELECT ref, commit_sha, fence, accepted_at_ms FROM pushed_commits"
            f"{where} ORDER BY accepted_at_ms DESC, id DESC LIMIT 1",
            tuple(params),
        ).fetchone()
    except sqlite3.Error:
        return None


def reassign(
    credential: subjects.Credential | None,
    *,
    task_id: str,
    to_uid: str,
    reason: str = "",
    request_id: str = "",
    idempotency_key: str = "",
    conn: sqlite3.Connection | None = None,
    path: str | None = None,
    now_ms: int | None = None,
) -> CommandResult:
    """改派（``POST /v1/tasks/{taskId}/reassign``，``task:reassign`` = maintainer）。

    与 :func:`dispatch` 的差别只有一件事，但它是本质差别：改派**同时回答新接单者
    从哪个 commit 起步**。撤权 / 换人之后，旧人已经推上来的成果要能被继承
    （继承的是 commit，不是 claim、不是交付记录、更不是验收结论）。

    ``to_uid=""`` 是**撤回**（收回成无主，不指定新人）：同样要求无 active 领取，
    继承基点逻辑一字不改 —— 它记的是「这条任务上一个人干到哪」，与下一个是谁无关。
    空串与「缺字段」不同：缺字段仍是 400，空串是一个明确定义的动作。

    三道判据：

    1. **任务仍有未过期的 active 领取 ⇒ 409 ``already_claimed``** —— 先按
       ``DELETE /v1/claims/{claimId}``（``reason=reassigned``）收回，再改派。
       已经过期的租约由本命令先落成 ``expired``（与 :func:`claim` 同一口径），
       不挡改派。
    2. ``base_ref`` / ``handoff_commit`` 取**最后一条被钩子放行**的
       ``pushed_commits``（见 :func:`_last_released_commit`）。
    3. 无可用 commit ⇒ ``inherited=False``，两字段都是空串。空串的语义是
       **「沿用任务原基线」** —— 内核不保存仓库基线分支名，所以不编一个出来。

    🔴 **接管前置检查**（第四道，见 ``docs/design/takeover.md``）：租约过期只说明
    「租约不再权威」，不说明「旧进程停了」。旧 run 还没进终止态、且最近一次心跳
    距 ``now`` 不到 :func:`takeover_silence_ms`（默认 300000ms，env
    ``SHEPHERD_TAKEOVER_SILENCE_MS`` 可覆盖）⇒ 409 ``takeover_unconfirmed``
    （``details`` 带 ``run_id`` / ``silent_for_ms`` / ``silence_window_ms`` /
    ``hint``）。静默超窗 ⇒ 放行，并在 ``task.reassigned`` 的 payload 里记
    ``takeover_silent_for_ms`` —— 那是「我们凭什么认为它停了」的唯一证据。
    已 ``stop-confirm`` 的 run 是终止态 ⇒ 不进这一步，直接放行。
    没有 run、或 run 已结束 ⇒ 不拦（与加这道检查之前的行为一致）。

    响应里带 ``previous_workspace_id``（上一条 run 申报的工作区标识，空串 = 未申报）：
    新执行者据此判断要不要换目录 —— 服务端**不**替他分配工作区（规则②：一人一
    worktree 是执行侧的纪律，平台只把事实传下去）。

    继承基点的落点是**上一条领取行**的 ``handoff_commit``（该列的用途就是
    「撤权/改派时的继承基点」）；一条历史领取行都没有时，只体现在事件与响应里。

    不改 ``in_progress`` / 终态：改派只换人，任务状态机仍归 claim / release / verdict 推；
    只有四态规则里的那一对机械转换跟着 assignee 走（见 :func:`_status_after_assignee`）——
    ``open`` 且被派到人 ⇒ ``assigned``（有主未开工 = 已分配），``to_uid=""`` 撤回时
    ``assigned`` 回 ``open``（回到可领取）。两者都是既有规则，不引入新状态或新权限。
    """
    task_s = str(task_id or "").strip()
    target = str(to_uid or "").strip()
    reason_s = str(reason or "").strip()
    if not task_s:
        return _fail(CODE_INVALID_ARGUMENT, "task_id 必填")
    # 空串不是「没填」：它是撤回成无主。缺字段由接口层挡成 400（契约 required 仍在）。
    withdrawn = not target
    now = _now(now_ms)
    body = {"task_id": task_s, "to_uid": target, "reason": reason_s}
    try:
        with _transaction(conn, path=path) as conn:
            broken = _precondition(conn, "reassign")
            if broken is not None:
                return broken
            task = _read_task(conn, task_s)
            if task is None:
                return _fail(CODE_TASK_NOT_FOUND, f"task={task_s}")
            # 入参可能是可读编号 task_key（T-00-091）⇒ 后面一律用行里的规范 id
            task_s = str(task["id"] or task_s)
            project = subjects.project_of_story(conn, str(task["issue_id"] or ""))
            subject = _verify(
                credential, conn, now_ms=now, project_id=project, action="task:reassign"
            )
            if not subject.verified:
                return _from_subject(subject)
            # 撤回（to_uid=""）不指定新人 ⇒ 不去账上找这个「账号」；换人才校验目标存在。
            if not withdrawn and subjects.resolve_account(target, conn=conn) is None:
                return _fail(CODE_INVALID_ARGUMENT, "目标账号不在账上", to_uid=target)

            key, early = _idem_begin(conn, credential, "reassign", body, idempotency_key)
            if early is not None:
                return early

            # 过期租约先落终态：state='active' 的旧行不该把改派挡成 409。
            expired = _expire_claims(conn, task_s, now=now, subject=subject, project=project)
            if expired:
                task = _read_task(conn, task_s) or task

            held = subjects.active_claim(conn, task_s, now_ms=now)
            if held is not None:
                return _fail(
                    CODE_ALREADY_CLAIMED,
                    f"任务仍有有效领取 uid={held['uid']} fence={held['fence']}；先 release 再改派",
                    claim_id=str(held["claim_id"]),
                    holder_uid=str(held["uid"]),
                    fence=int(held["fence"] or 0),
                )

            # ── 接管前置检查（docs/design/takeover.md 规则①）─────────────────
            # 租约刚过期 ≠ 旧进程停了：旧 run 若还在窗口内报过活，服务端就没有证据
            # 说它已经停 —— 此时换人，两个人会同时动同一份工作区。宁可让调用方先
            # stop-confirm（或等窗口过去），也不假装我们能杀进程（§7.3 能力边界）。
            window = takeover_silence_ms()
            live_run = _live_run_of_task(conn, task_s)
            takeover_silent_for_ms: int | None = None
            if live_run is not None:
                silent_for = max(0, now - int(live_run["heartbeat_at_ms"] or 0))
                if silent_for < window:
                    return _fail(
                        CODE_TAKEOVER_UNCONFIRMED,
                        f"旧执行者 run={live_run['run_id']} 的心跳只静默 {silent_for}ms"
                        f"（窗口 {window}ms）：没证据说它已停，不能接管",
                        run_id=str(live_run["run_id"]),
                        silent_for_ms=silent_for,
                        silence_window_ms=window,
                        hint="先 stop-confirm 或等静默窗口",
                    )
                # 静默超窗口 ⇒ 允许接管，但把「我们凭什么认为它停了」记进事件。
                takeover_silent_for_ms = silent_for

            previous = str(task["assignee"] or "").strip()
            previous_workspace_id = _last_run_workspace_id(conn, task_s)
            handoff = _last_released_commit(conn, task_s)
            if handoff is None:
                inherited = False
                base_ref = ""
                handoff_commit = ""
                handoff_fence: int | None = None
            else:
                inherited = True
                handoff_commit = str(handoff["commit_sha"] or "").strip()
                # 没有 ref 的脏行退化成用 commit 本身当基点，仍然可用。
                base_ref = str(handoff["ref"] or "").strip() or handoff_commit
                handoff_fence = int(handoff["fence"] or 0) if "fence" in handoff.keys() else None

            current = _revision_of(task)
            next_status = _status_after_assignee(task["status"], target)
            updated = conn.execute(
                "UPDATE flow_tasks SET assignee = ?, status = ?, revision = revision + 1 "
                "WHERE id = ? AND revision = ?",
                (target, next_status, task_s, current),
            )
            if int(updated.rowcount or 0) == 0:
                return _fail(CODE_VERSION_CONFLICT, "任务在判定后被改动", current_revision=current)

            # 继承基点写到上一条领取行（历史行不删、只补这一格）。
            if inherited:
                conn.execute(
                    "UPDATE task_claims SET handoff_commit = ? WHERE claim_id = ("
                    "SELECT claim_id FROM task_claims WHERE task_id = ? "
                    "ORDER BY fence DESC, created_at_ms DESC LIMIT 1)",
                    (handoff_commit, task_s),
                )

            _emit(
                conn,
                "task.reassigned",
                "task",
                task_s,
                subject=subject,
                project_id=project,
                before_rev=current,
                after_rev=current + 1,
                fence=handoff_fence,
                payload={
                    "from_uid": previous,
                    "to_uid": target,
                    "reason": reason_s,
                    "withdrawn": withdrawn,
                    "inherited": inherited,
                    "base_ref": base_ref,
                    "handoff_commit": handoff_commit,
                    "expired_claims": [str(item["claim_id"]) for item in expired],
                    "previous_workspace_id": previous_workspace_id,
                    # 只在「有一条没终止的旧 run 被判定为静默超窗」时出现：
                    # 0 也是有意义的值（窗口配成 0 的紧急接管）。
                    **(
                        {"takeover_silent_for_ms": takeover_silent_for_ms}
                        if takeover_silent_for_ms is not None
                        else {}
                    ),
                },
                request_id=request_id,
                idempotency_key=idempotency_key,
                now_ms=now,
            )
            result = CommandResult(
                True,
                "",
                200,
                {
                    "task_id": task_s,
                    "assignee": target,
                    "inherited": inherited,
                    "base_ref": base_ref,
                    "handoff_commit": handoff_commit,
                    "previous_workspace_id": previous_workspace_id,
                    "revision": current + 1,
                },
                revision=current + 1,
            )
            _idem_finish(conn, credential, key, result)
            return result
    except _Unavailable as exc:
        return _fail(CODE_INTERNAL_ERROR, str(exc))


# ══════════════════════════════════════════════════════════════════════════
# ②c decline（被派人拒绝 —— 任务回到无主可领取）
# ══════════════════════════════════════════════════════════════════════════


def decline(
    credential: subjects.Credential | None,
    *,
    task_id: str,
    reason: str = "",
    request_id: str = "",
    idempotency_key: str = "",
    conn: sqlite3.Connection | None = None,
    path: str | None = None,
    now_ms: int | None = None,
) -> CommandResult:
    """拒绝指派（``POST /v1/tasks/{taskId}/decline``）。

    指派三态里的第三态：``dispatch``（派）→ ``claim``（接）→ ``decline``（拒）。
    拒绝**只有一个身份判据**：你就是 ``flow_tasks.assignee`` 本人。
    Story 的 ``owner``、项目角色、持没持租约都不能代替这个身份 ——
    「谁能代表被派人」若有两个答案，拒绝就变成了越权清空派单的口子。

    判定顺序（顺序即判据）：

    1. 任务不存在 ⇒ 404 ``task_not_found``；凭据/账号不合法 ⇒ 401。
    2. 不是当前 ``assignee`` ⇒ 403 ``not_task_assignee``（任务已无主也是这个码：
       空 assignee 与「派给了别人」对外一样处理，不额外泄露「现在没人」）。
    3. 仍有未过期的 active 领取 ⇒ 409 ``already_claimed`` —— 先 ``DELETE
       /v1/claims/{claimId}`` 放开，再拒绝（与改派同一口径）。
       已经过期的租约由本命令先落成 ``expired``，不挡拒绝。

    效果：``assignee=''``、``revision + 1``、写一条 ``task.declined``
    （payload 带 ``reason`` / ``from_uid`` / ``expired_claims``）。
    **不删任何历史**：claim 行、交付、验收、事件全部留在账上 ——
    拒绝只改「现在归谁」，不改「曾经发生过什么」。
    ``status`` 只在四态规则要求时跟着走：``assigned`` ⇒ ``open``（回到可领取，见
    :func:`_status_after_assignee`）；``in_progress`` / 终态不动（状态机仍归
    claim / release / verdict 推）。
    """
    task_s = str(task_id or "").strip()
    reason_s = str(reason or "").strip()
    if not task_s:
        return _fail(CODE_INVALID_ARGUMENT, "task_id 必填")
    now = _now(now_ms)
    body = {"task_id": task_s, "reason": reason_s}
    try:
        with _transaction(conn, path=path) as conn:
            broken = _precondition(conn, "decline")
            if broken is not None:
                return broken
            task = _read_task(conn, task_s)
            if task is None:
                return _fail(CODE_TASK_NOT_FOUND, f"task={task_s}")
            # 入参可能是可读编号 task_key（T-00-091）⇒ 后面一律用行里的规范 id
            task_s = str(task["id"] or task_s)
            project = subjects.project_of_story(conn, str(task["issue_id"] or ""))
            # 只判身份与账号两级（action 留空 = 不判项目角色）：
            # 「是不是项目成员」不能代替「是不是被派人」，反之亦然。
            subject = _verify(credential, conn, now_ms=now)
            if not subject.verified:
                return _from_subject(subject)

            # 幂等登记放在身份判定**之前**：同一个键的重放必须能拿回上次的 200，
            # 而不能因为「任务已经被拒成无主」翻成 403（重试的客户端会误判成越权）。
            key, early = _idem_begin(conn, credential, "decline", body, idempotency_key)
            if early is not None:
                return early

            current_assignee = str(task["assignee"] or "").strip()
            if not current_assignee or current_assignee != subject.uid:
                return _fail(
                    subjects.CODE_NOT_TASK_ASSIGNEE,
                    f"任务当前 assignee={current_assignee or '(空)'}，不是 {subject.uid}",
                    assignee=current_assignee,
                )

            # 过期租约先落终态（与 claim / reassign 同一口径），不挡拒绝。
            expired = _expire_claims(conn, task_s, now=now, subject=subject, project=project)
            if expired:
                task = _read_task(conn, task_s) or task

            held = subjects.active_claim(conn, task_s, now_ms=now)
            if held is not None:
                return _fail(
                    CODE_ALREADY_CLAIMED,
                    f"任务仍有有效领取 uid={held['uid']} fence={held['fence']}；先 release 再拒绝",
                    claim_id=str(held["claim_id"]),
                    holder_uid=str(held["uid"]),
                    fence=int(held["fence"] or 0),
                )

            current = _revision_of(task)
            next_status = _status_after_assignee(task["status"], "")
            updated = conn.execute(
                "UPDATE flow_tasks SET assignee = '', status = ?, revision = revision + 1 "
                "WHERE id = ? AND revision = ?",
                (next_status, task_s, current),
            )
            if int(updated.rowcount or 0) == 0:
                return _fail(CODE_VERSION_CONFLICT, "任务在判定后被改动", current_revision=current)

            _emit(
                conn,
                "task.declined",
                "task",
                task_s,
                subject=subject,
                project_id=project,
                before_rev=current,
                after_rev=current + 1,
                payload={
                    "reason": reason_s,
                    "from_uid": current_assignee,
                    "expired_claims": [str(item["claim_id"]) for item in expired],
                },
                request_id=request_id,
                idempotency_key=idempotency_key,
                now_ms=now,
            )
            result = CommandResult(
                True,
                "",
                200,
                {"task_id": task_s, "assignee": "", "revision": current + 1},
                revision=current + 1,
            )
            _idem_finish(conn, credential, key, result)
            return result
    except _Unavailable as exc:
        return _fail(CODE_INTERNAL_ERROR, str(exc))


# ══════════════════════════════════════════════════════════════════════════
# ③ claim（原子领取）
# ══════════════════════════════════════════════════════════════════════════

def _record_first_owner(
    conn: sqlite3.Connection,
    *,
    issue_id: str,
    subject: subjects.Subject,
    project_id: str,
    task_id: str,
    now_ms: int,
    request_id: str = "",
    idempotency_key: str = "",
    responsible_uid: str = "",
) -> dict[str, Any] | None:
    """首次 Task claim 的 Issue 级投影：写 First Owner（+ 无经办人时补 assignee）。

    在 ``claim`` 的**同一事务**里调用（0.4.0 · #285 · 设计 §2.1）。三条硬口径：

    * **只写一次（不可变）**：``issues.first_owner_uid`` 已有值 ⇒ 直接返回
      ``None`` 什么都不写 —— 转交 / 撤回 / 返工 / 再 claim 都不改写；
    * **无 assignee 才补 assignee**：写 ``assignee`` / ``assigner_uid`` /
      ``assigned_at_ms``（与 ``assign_issue`` 同一组列）并补发
      ``issue.assigned``；Issue 已有经办人时**不覆盖**，只记 first_owner；
    * **不改 status**：不隐式 ``open -> in_progress`` —— 进入执行仍走显式
      生命周期动作与主 Flow 守卫（裸写会绕过 ``primary_flow_required``）。

    ``responsible_uid``（0.5.1 · #378）：任务责任单位 —— ``claim_identity=owner``
    时是 owner uid（责任主体），缺省 / 空串 = ``subject.uid``（agent 模式 = 旧行为）。
    first_owner 与自动指派的 ``assignee`` / ``assigner_uid`` 都写这个 uid。

    事件：``issue.first_owner_set``（payload 带 ``first_owner_uid`` /
    ``first_owner_at_ms`` / ``task_id``）；自动设定经办人时另发
    ``issue.assigned``（``authz_action`` = ``task:claim``、``source`` =
    ``first_claim``）。两条事件共用同一次 revision 递增（+1）。

    读写都不猜：老库缺列（``ensure_schema`` 补列之前）⇒ 返回 ``None``，不写。
    """
    story = _read_story(conn, issue_id)
    if story is None:
        return None
    issue_id = str(story["id"] or issue_id)
    columns = guard.table_columns(conn, "issues")
    if "first_owner_uid" not in columns:
        return None
    if str(story["first_owner_uid"] or "").strip():
        return None
    owner_subject = str(responsible_uid or "").strip() or subject.uid
    current = _revision_of(story)
    previous_assignee = str(story["assignee"] or "").strip()
    auto_assigned = not previous_assignee
    assignments = ["first_owner_uid = ?", "first_owner_at_ms = ?"]
    params: list[Any] = [owner_subject, int(now_ms)]
    if auto_assigned:
        assignments.extend(["assignee = ?", "assigner_uid = ?", "assigned_at_ms = ?"])
        params.extend([owner_subject, owner_subject, int(now_ms)])
    assignments.append("revision = revision + 1")
    updated = conn.execute(
        "UPDATE issues SET " + ", ".join(assignments)
        + " WHERE id = ? AND revision = ? AND COALESCE(first_owner_uid, '') = ''",
        (*params, issue_id, current),
    )
    if int(updated.rowcount or 0) == 0:
        return None
    after_rev = current + 1
    _emit(
        conn,
        "issue.first_owner_set",
        "issue",
        issue_id,
        subject=subject,
        project_id=project_id,
        before_rev=current,
        after_rev=after_rev,
        payload={
            "first_owner_uid": owner_subject,
            "first_owner_at_ms": int(now_ms),
            "task_id": task_id,
        },
        request_id=request_id,
        idempotency_key=idempotency_key,
        now_ms=now_ms,
    )
    if auto_assigned:
        _emit(
            conn,
            "issue.assigned",
            "issue",
            issue_id,
            subject=subject,
            project_id=project_id,
            before_rev=current,
            after_rev=after_rev,
            payload={
                "from_uid": "",
                "to_uid": owner_subject,
                "reason": "",
                "authz_action": "task:claim",
                "source": "first_claim",
                "task_id": task_id,
            },
            request_id=request_id,
            idempotency_key=idempotency_key,
            now_ms=now_ms,
        )
    return {
        "first_owner_uid": owner_subject,
        "first_owner_at_ms": int(now_ms),
        "assignee_assigned": auto_assigned,
        "previous_assignee": previous_assignee,
        "revision": after_rev,
    }


# ══════════════════════════════════════════════════════════════════════════
# ⑥b Task 生命周期（0.4.0 · #284）：追加 / 取消 / 拒绝 + 自动收口
# ══════════════════════════════════════════════════════════════════════════

ACTION_TASK_APPENDED = "task.appended"
ACTION_TASK_CANCELLED = "task.cancelled"
ACTION_TASK_REFUSED = "task.refused"
#: 0.4.2 · #311：progress 路径把 Task 写成 ``resolved`` 的完成事件。
#: 命名与 ``task.claimed`` / ``task.appended`` / ``task.cancelled`` / ``task.refused``
#: 同一族（``task.<动作>``），不是另一套；验收路径的对外留痕仍是 ``acceptance.decided``。
ACTION_TASK_RESOLVED = "task.resolved"
#: 0.6.0 · #411 · 同项目跨 Issue 移动 Task（保留 task_key / role_key / assignee）。
ACTION_TASK_MOVED = "task.moved"

#: ``move_task`` 的 body 允许的键（接口层白名单用同一份；``expected_revision`` 走
#: ``If-Match`` 头或 body，同 ``PUT /v1/projects/{projectId}/members/{uid}`` 口径）。
MOVE_TASK_BODY_FIELDS: tuple[str, ...] = (
    "issue_id",
    "phase_id",
    "reason",
    "drop_dependencies",
)

#: ``move_task`` 的 ``reason`` 长度上限（契约 ``TaskMoveInput.reason.maxLength``）。
TASK_MOVE_REASON_MAX = 500
#: 命名与 ``task.appended`` / ``task.resolved`` 同族（``task.<动作>``）。
ACTION_TASK_KEY_CHANGED = "task.task_key_changed"

#: ``rekey_task`` 的 body 允许的键（接口层白名单用同一份）。
REKEY_TASK_BODY_FIELDS: tuple[str, ...] = ("task_key", "reason")

#: ``rekey_task`` 的 ``reason`` 长度上限（契约 ``TaskKeyRekeyInput.reason.maxLength``）。
TASK_REKEY_REASON_MAX = 500

#: 系统 actor（自动收口写的事件：不是任何凭据持有者做的决定）
SYSTEM_SUBJECT = subjects.Subject(uid="system", kind="system", handle="auto_resolve_on_last_task")

#: ``append_task`` 的 body 允许的键（接口层白名单用同一份）
APPEND_TASK_BODY_FIELDS: tuple[str, ...] = (
    "title",
    "phase",
    "assignee",
    "role_key",
    "depends_on",
    # 0.7.1 · #260 M3：追加 Task 时可带自定义字段初始值
    "custom_fields",
)

#: ``cancel_task`` / ``refuse_task`` 的 body 允许的键
TASK_STOP_BODY_FIELDS: tuple[str, ...] = ("reason", "evidence")


def _task_stop_reason_error() -> CommandResult:
    return _fail(
        flow_lifecycle.CODE_REASON_REQUIRED,
        "取消 / 拒绝 Task 必须给 reason",
        reason="reason_required",
    )


def _resolve_phase_for_append(
    conn: sqlite3.Connection,
    *,
    issue_id: str,
    phase_ref: str,
) -> tuple[str, str]:
    """解析 / 建出追加 Task 的阶段。返回 ``(phase_id, error)``；成功时 error 为空串。

    - 给了 ``phase``：按 id 或标题在**该 Issue 内**找（找不到 ⇒ 400 ``phase_not_found``）；
    - 没给：复用名为 ``Execution`` 的阶段；没有就新建一个（序列 = MAX+1），
      口径见 §8.9「无 phase 时创建默认 Execution 阶段」。
    """
    ref = str(phase_ref or "").strip()
    if ref:
        row = conn.execute(
            "SELECT id FROM flow_phases WHERE issue_id = ? AND (id = ? OR title = ?)"
            " ORDER BY sequence LIMIT 1",
            (issue_id, ref, ref),
        ).fetchone()
        if row is None:
            return "", f"phase 不在该 Issue 下：{ref}"
        return str(row["id"]), ""
    row = conn.execute(
        "SELECT id FROM flow_phases WHERE issue_id = ? AND title = ? ORDER BY sequence LIMIT 1",
        (issue_id, task_lifecycle_store.DEFAULT_EXECUTION_PHASE_TITLE),
    ).fetchone()
    if row is not None:
        return str(row["id"]), ""
    phase_id = f"phase-{uuid.uuid4().hex[:8]}"
    seq = conn.execute(
        "SELECT COALESCE(MAX(sequence), 0) + 1 FROM flow_phases WHERE issue_id = ?",
        (issue_id,),
    ).fetchone()[0]
    conn.execute(
        "INSERT INTO flow_phases (id, issue_id, title, sequence, parallel_group, join_policy)"
        " VALUES (?, ?, ?, ?, '', 'all')",
        (phase_id, issue_id, task_lifecycle_store.DEFAULT_EXECUTION_PHASE_TITLE, int(seq or 1)),
    )
    return phase_id, ""


def append_task(
    credential: subjects.Credential | None,
    *,
    issue_id: str,
    title: str,
    description: str = "",
    phase: str = "",
    assignee: str = "",
    role_key: str = "",
    depends_on: list[str] | str | None = None,
    custom_fields: Any = None,
    request_id: str = "",
    idempotency_key: str = "",
    conn: sqlite3.Connection | None = None,
    path: str | None = None,
    now_ms: int | None = None,
) -> CommandResult:
    """给已有的非终态 Issue 追加一个 Task（``POST /v1/issues/{issueId}/tasks``）。

    口径（§8.9 · #284）：

    - 权限：``task:update_status``（maintainer）**或** own 条件
      （``issue:append_task_own``：当前 Issue Assignee 或持有活跃 Task claim 的人）。
    - 只有非终态 Issue 可追加：``done`` / ``closed`` / ``archived`` ⇒ 409
      ``issue_terminal``（提示新建 Issue 并引用原 Issue）。
    - ``resolved`` / ``reviewed`` / ``accepted`` 追加 ⇒ **同一事务**自动回 ``in_progress``
      （``reopen_count + 1``、``revision + 1``，
      **保留**历史 ``resolved_at_ms``），事件 ``issue.reopened`` + ``reason="task_appended"``。
    - Task 编号走 §8.8 的 ``allocate_task_key``（同事务取号，失败不占号）。
    - 卡 6（``reviewed`` / ``accepted``）已落地（054）：这两个状态上追加同样回
      ``in_progress`` 并让交付快照前进（旧快照上的 Review / QA ``pass`` 失效）。

    0.6.0 · #407 M2（Task 角色与预设，§9）：

    - ``role_key``：显式传入 > Issue 主 Flow 模板声明（``process_contract.task_role``）
      > ``handler``；未知角色 ⇒ 400 ``invalid_workflow_config``（``reason=unknown_role``）。
    - ``assignee``：显式传入优先；否则按 ``(Issue 业务线, role_key)`` 的预设带入
      （业务线优先于通用 ``''``）；预设人员已不是项目成员 ⇒ 400
      ``invalid_workflow_config``（``reason=preset_member_required``），不落非成员负责人。
    - Task 状态机与经办人操作语义**不变**（不开放 Task 状态策略）。

    0.7.0 · #432 M3（``description`` 可选参数，自动化 ``append_task`` 动作用）：

    - ``description`` ≤ 2000 字符；落 ``flow_tasks.metadata`` 的 ``description`` 键
      （``flow_tasks`` 没有独立正文列，``metadata`` 是既有的扩展 JSON，任务读面本来就投影它）。
      HTTP 面（``POST /v1/issues/{issueId}/tasks``）不开这个字段 —— 只有命令层 / 自动化动作能传。
    """
    issue_ref = str(issue_id or "").strip()
    issue_s = issue_ref
    title_s = str(title or "").strip()
    description_s = str(description or "").strip()
    if not issue_ref:
        return _fail(CODE_INVALID_ARGUMENT, "issue_id 必填", reason="issue_id_required")
    if not title_s:
        return _fail(CODE_INVALID_ARGUMENT, "title 必填", reason="title_required")
    if len(title_s) > 200:
        return _fail(
            CODE_INVALID_ARGUMENT, "title 超过 200 字符上限", reason="title_too_long", max_length=200
        )
    if len(description_s) > 2000:
        return _fail(
            CODE_INVALID_ARGUMENT,
            "description 超过 2000 字符上限",
            reason="description_too_long",
            max_length=2000,
        )
    deps_in = depends_on
    if isinstance(deps_in, str):
        deps_in = [deps_in] if deps_in.strip() else []
    deps_refs = [str(item).strip() for item in (deps_in or []) if str(item).strip()]
    assignee_s = str(assignee or "").strip()
    role_key_s = str(role_key or "").strip()
    phase_ref = str(phase or "").strip()
    body = {
        "issue_id": issue_ref,
        "title": title_s,
        "phase": phase_ref,
        "assignee": assignee_s,
        "role_key": role_key_s,
        "depends_on": deps_refs,
    }
    # 幂等体只在真有 description 时多这一格 —— 老调用方（HTTP 面不传 description）的
    # 幂等哈希逐字不变，重放不会因为多了一个空字段被判成「同键不同体」。
    if description_s:
        body["description"] = description_s
    # 0.7.1 · #260 M3：同 append_task 口径 —— 只在真给了 custom_fields 时才进幂等摘要。
    if custom_fields is not None:
        body["custom_fields"] = custom_fields
    now = _now(now_ms)
    try:
        with _transaction(conn, path=path) as work:
            broken = _precondition(work, "append_task")
            if broken is not None:
                return broken
            issue_row, issue_outcome = flow_db.resolve_issue_ref(
                work, issue_ref, alive_only=True
            )
            if issue_row is None:
                return _fail(
                    CODE_STORY_NOT_FOUND,
                    f"issue={flow_db.issue_ref_missing_detail(issue_ref, issue_outcome)}",
                )
            issue_s = str(issue_row["id"] or issue_ref)
            project = str(issue_row["project_id"] or "")
            if not project:
                project = subjects.project_of_story(work, issue_s)
            subject, authz_action = _verify_role_or_own(
                credential,
                work,
                now_ms=now,
                project_id=project,
                issue_id=issue_s,
                role_action="task:update_status",
                own_action="issue:append_task_own",
            )
            if not subject.verified:
                return _from_subject(subject)
            key, early = _idem_begin(work, credential, "append_task", body, idempotency_key)
            if early is not None:
                return early

            status_now = str(issue_row["status"] or "").strip().lower()
            if not task_lifecycle_store.issue_accepts_appended_task(status_now):
                return _fail(
                    CODE_ISSUE_TERMINAL,
                    f"Issue 是终态（{status_now}），不能追加 Task：请新建 Issue 并引用原 Issue",
                    status=status_now,
                    reason="issue_terminal",
                    hint="create_new_issue_with_ref",
                )

            # 0.6.0 · #407 M2：Task 角色（显式 > Issue 主 Flow 模板 > handler）+ 角色预设带入
            # assignee（显式 assignee 优先）。放在建阶段 / 建 Task 之前：失败 ⇒ 400 且
            # 不留半截 phase / task（预设人员非成员 ⇒ preset_member_required）。
            issue_keys = set(issue_row.keys())
            try:
                task_role_key, task_assignee = task_roles.resolve_task_assignment(
                    work,
                    project,
                    explicit_role_key=role_key_s,
                    explicit_assignee=assignee_s,
                    flow_name=(
                        str(issue_row["flow"] or "") if "flow" in issue_keys else ""
                    ),
                    business_line_key=(
                        str(issue_row["business_line_key"] or "")
                        if "business_line_key" in issue_keys
                        else ""
                    ),
                )
            except task_roles.TaskRoleError as exc:
                return _fail(exc.code, exc.message, **exc.detail)

            phase_id, phase_error = _resolve_phase_for_append(
                work, issue_id=issue_s, phase_ref=phase_ref
            )
            if phase_error:
                return _fail(CODE_INVALID_ARGUMENT, phase_error, reason="phase_not_found")

            dep_ids: list[str] = []
            for ref in deps_refs:
                dep = _read_task(work, ref)
                if dep is None or str(dep["issue_id"] or "") != issue_s:
                    return _fail(
                        CODE_INVALID_ARGUMENT,
                        f"depends_on 引用未知任务（或不在本 Issue）：{ref}",
                        reason="depends_on_unknown",
                        unknown=ref,
                    )
                if str(dep["id"]) not in dep_ids:
                    dep_ids.append(str(dep["id"]))

            task_id = f"task-{uuid.uuid4().hex[:8]}"
            sequence = int(
                work.execute(
                    "SELECT COALESCE(MAX(sequence), 0) + 1 FROM flow_tasks WHERE phase_id = ?",
                    (phase_id,),
                ).fetchone()[0]
                or 1
            )
            task_status = "assigned" if task_assignee else "open"
            # 052（0.4.0 · #246/#283）：同事务取号（失败随整笔回滚不占号）
            task_key = task_key_store.allocate_task_key(work, project)
            work.execute(
                "INSERT INTO flow_tasks"
                " (id, phase_id, issue_id, title, sequence, status, assignee, task_key,"
                "  project_id, role_key)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    task_id,
                    phase_id,
                    issue_s,
                    title_s,
                    sequence,
                    task_status,
                    task_assignee,
                    task_key or None,
                    project,
                    task_role_key,
                ),
            )
            # 0.7.0 · #432 M3：可选 description 落 ``flow_tasks.metadata``（扩展 JSON；任务读面
            # 本就投影它）。只在给了 description 时才写 —— 不传的调用方 metadata 仍是 ''{}''。
            if description_s and "metadata" in flow_db.table_columns(work, "flow_tasks"):
                work.execute(
                    "UPDATE flow_tasks SET metadata = ? WHERE id = ?",
                    (guard.dumps({"description": description_s}), task_id),
                )
            if dep_ids:
                flow_db.phase_graph.record_task_dependencies(work, task_id, dep_ids, now_ms=now)

            issue_rev = _revision_of(issue_row)
            reopened = status_now in flow_lifecycle.PRE_TERMINAL_STATUSES
            after_rev: int | None = None
            if reopened:
                # 自动重开：同事务 <resolved|reviewed|accepted> -> reopen（0.5.4 · #406 起
                # 是**独立**的 ``reopen`` 状态，不再直接落 ``in_progress``）。**保留**
                # resolved_at_ms（历史事实不改写）；reopen_count + 1；revision + 1。
                # 0.4.0（054 · 卡 6）：``reviewed`` / ``accepted`` 同样自动重开；
                # `reopen_count + 1` 让交付快照前进 ⇒ 旧快照上的 review/qa pass 全部失效
                # （不删结论行，只是不再参与判定）。
                work.execute(
                    "UPDATE issues SET status = 'reopen',"
                    " reopen_count = reopen_count + 1, revision = revision + 1,"
                    " updated_at = datetime('now', 'localtime')"
                    " WHERE id = ? AND status = ?",
                    (issue_s, status_now),
                )
                after_rev = issue_rev + 1
                _emit(
                    work,
                    flow_lifecycle.ACTION_REOPENED,
                    "issue",
                    issue_s,
                    subject=subject,
                    project_id=project,
                    before_rev=issue_rev,
                    after_rev=after_rev,
                    payload={
                        "reason": "task_appended",
                        "from": status_now,
                        "to": flow_lifecycle.STATUS_REOPEN,
                        "task_id": task_id,
                        "task_key": task_key,
                        "gates_invalidated": status_now
                        in (flow_lifecycle.STATUS_REVIEWED, flow_lifecycle.STATUS_ACCEPTED),
                    },
                    request_id=request_id,
                    idempotency_key=idempotency_key,
                    now_ms=now,
                )

            _emit(
                work,
                ACTION_TASK_APPENDED,
                "task",
                task_id,
                subject=subject,
                project_id=project,
                before_rev=0,
                after_rev=0,
                payload={
                    "issue_id": issue_s,
                    "task_id": task_id,
                    "task_key": task_key,
                    "phase_id": phase_id,
                    "title": title_s,
                    "assignee": task_assignee,
                    "role_key": task_role_key,
                    "depends_on": dep_ids,
                    "issue_status_before": status_now,
                    "issue_reopened": reopened,
                    "authz_action": authz_action,
                    # 0.7.0 · #432 M3：只在给了 description 时才多这一格（老事件逐字不变）
                    **({"description": description_s} if description_s else {}),
                },
                request_id=request_id,
                idempotency_key=idempotency_key,
                now_ms=now,
            )
            # 0.7.1 · #260 M3 · 自定义字段：显式 ``custom_fields`` + 默认值 + ``required_at=create``
            # 守卫，全在同一事务（失败整笔回滚，Task 不落库）。
            task_fields, field_error = _create_field_values(
                work,
                subject=subject,
                entity={
                    "entity_type": "task",
                    "id": task_id,
                    "project_id": project,
                    "owner": "",
                    "assignee": str(task_assignee or ""),
                },
                custom_fields=custom_fields,
                now=now,
                request_id=request_id,
                idempotency_key=idempotency_key,
            )
            if field_error is not None:
                _idem_abort(work, credential, key)
                # 已写入 Task 行 ⇒ 抛 _Rollback 走事务回滚（return 会 COMMIT）。
                raise _Rollback(field_error)
            result = CommandResult(
                True,
                "",
                201,
                {
                    "issue_id": issue_s,
                    "task_id": task_id,
                    "id": task_id,
                    "task_key": task_key,
                    "phase_id": phase_id,
                    "title": title_s,
                    "sequence": sequence,
                    "status": task_status,
                    "assignee": task_assignee,
                    "role_key": task_role_key,
                    "depends_on": dep_ids,
                    "fields": task_fields,
                    "issue_status": (
                        flow_lifecycle.STATUS_REOPEN if reopened else status_now
                    ),
                    "reopened": reopened,
                    "authz_action": authz_action,
                    "revision": after_rev if after_rev is not None else issue_rev,
                    # 0.7.0 · #432 M3（同样只在给了 description 时；HTTP 响应字段白名单不含它）
                    **({"description": description_s} if description_s else {}),
                },
                revision=after_rev if after_rev is not None else issue_rev,
            )
            _idem_finish(work, credential, key, result)
            return result
    except _Rollback as exc:
        # 已写入 Task 行后的拒绝（``required_at='create'`` 守卫）：事务已 ROLLBACK。
        return exc.result
    except _Unavailable as exc:
        return _fail(CODE_INTERNAL_ERROR, str(exc))


def move_task(
    credential: subjects.Credential | None,
    *,
    task_id: str,
    issue_id: str,
    phase_id: str = "",
    reason: str = "",
    drop_dependencies: bool = False,
    expected_revision: int | None = None,
    request_id: str = "",
    idempotency_key: str = "",
    conn: sqlite3.Connection | None = None,
    path: str | None = None,
    now_ms: int | None = None,
) -> CommandResult:
    """同项目内把 Task 改挂到另一个 Issue / Phase（``POST /v1/tasks/{taskId}/move``）。

    0.6.0 · #411（设计：docs/design/work-item-status-and-roles.md §8.12）：

    - **权限**：``task:reassign``（maintainer 档；不新增权限档、不加 own 变体）。
    - **同项目 only（v1）**：目标 Issue 的项目必须与 Task 当前项目一致，
      否则 409 ``cross_project_move_unsupported``（``task_key`` 按项目发号且不可变）。
    - **目标 Issue**：``done`` / ``closed`` / ``archived`` ⇒ 409 ``issue_terminal``；
      ``resolved`` / ``reviewed`` / ``accepted`` ⇒ 同事务重开为 ``reopen``
      （``reopen_count + 1``、``revision + 1``、事件 ``issue.reopened``
      ``reason="task_moved"``），与 ``append_task`` 同一口径。
    - **目标 Phase**：复用 ``_resolve_phase_for_append``（id 或标题在目标 Issue 内解析；
      缺省复用 / 建默认 ``Execution``）；不属于目标 Issue ⇒ 400 ``phase_not_found``。
    - **保留 Task 身份**：``task_key`` / ``role_key`` / ``assignee`` / ``title`` /
      ``status`` 一律不动；**不**走角色预设代入（不重放目标业务线的预设）。
    - **拒绝**：活跃 claim（共享谓词：``subjects.active_claim``，含 ``claim_lease_expiry``
      开关）⇒ 409 ``task_has_active_claim``；任何交付 / 验收 / 完成记录 ⇒ 409
      ``task_has_delivery``；会产生跨 Issue 依赖 ⇒ 409 ``task_has_dependencies``
      （显式 ``drop_dependencies=true`` 时只删跨 Issue 的边并在事件里留痕）。
    - **一致性**：同事务更新 ``flow_progress_log.issue_id``；``agent_branches.issue_id``
      是来源快照，不改；源 Issue 状态 / revision 不变（移走最后一个 Task 也不自动收口）。
    - **幂等 / 版本**：``Idempotency-Key`` 走 ``_idem_begin``；``expected_revision``
      与当前不符 ⇒ 409 ``version_conflict``；同值（同 Issue 同 Phase）⇒ 200
      ``changed=false``（不涨 revision、不写事件）。
    """
    task_ref = str(task_id or "").strip()
    target_ref = str(issue_id or "").strip()
    if not task_ref:
        return _fail(CODE_INVALID_ARGUMENT, "task_id 必填", reason="task_id_required")
    if not target_ref:
        return _fail(CODE_INVALID_ARGUMENT, "issue_id 必填", reason="issue_id_required")
    phase_ref = str(phase_id or "").strip()
    reason_s = str(reason or "").strip()
    if len(reason_s) > TASK_MOVE_REASON_MAX:
        return _fail(
            CODE_INVALID_ARGUMENT,
            f"reason 超过 {TASK_MOVE_REASON_MAX} 字符（收到 {len(reason_s)}）",
            reason="reason_too_long",
            max_length=TASK_MOVE_REASON_MAX,
        )
    drop = bool(drop_dependencies)
    now = _now(now_ms)
    try:
        flow_db.ensure_schema(path)
        with _transaction(conn, path=path) as work:
            broken = _precondition(work, "move_task")
            if broken is not None:
                return broken
            task = _read_task(work, task_ref)
            if task is None:
                return _fail(CODE_TASK_NOT_FOUND, f"task={task_ref}")
            task_s = str(task["id"])
            from_issue_id = str(task["issue_id"] or "")
            from_phase_id = str(task["phase_id"] or "")
            from_sequence = int(task["sequence"] or 0)
            task_keys = set(task.keys())
            project = subjects.project_of_story(work, from_issue_id)
            if not project:
                return _fail(
                    CODE_INVALID_ARGUMENT,
                    "Task 所属 Issue 未挂项目：无法按项目角色判定移动权",
                    task_id=task_s,
                )
            subject = _verify(
                credential, work, now_ms=now, project_id=project, action="task:reassign"
            )
            if not subject.verified:
                return _from_subject(subject)

            target_row, target_outcome = flow_db.resolve_issue_ref(
                work, target_ref, alive_only=True
            )
            if target_row is None:
                return _fail(
                    CODE_STORY_NOT_FOUND,
                    "issue="
                    + flow_db.issue_ref_missing_detail(target_ref, target_outcome),
                )
            to_issue_id = str(target_row["id"] or "")
            to_project = str(target_row["project_id"] or "") or subjects.project_of_story(
                work, to_issue_id
            )
            if to_project != project:
                return _fail(
                    CODE_CROSS_PROJECT_MOVE_UNSUPPORTED,
                    "v1 只支持同项目内的 Task 移动（跨项目需重新发号 task_key）",
                    from_project_id=project,
                    to_project_id=to_project,
                )

            body = {
                "task_id": task_ref,
                "issue_id": to_issue_id,
                "phase_id": phase_ref,
                "reason": reason_s,
                "drop_dependencies": drop,
            }
            key, early = _idem_begin(work, credential, "move_task", body, idempotency_key)
            if early is not None:
                return early

            current_rev = _revision_of(task)
            expected = current_rev if expected_revision is None else int(expected_revision)
            if expected != current_rev:
                return _fail(
                    CODE_VERSION_CONFLICT,
                    f"revision {expected} != {current_rev}",
                    current_revision=current_rev,
                )

            status_now = str(target_row["status"] or "").strip().lower()
            if not task_lifecycle_store.issue_accepts_appended_task(status_now):
                return _fail(
                    CODE_ISSUE_TERMINAL,
                    f"目标 Issue 是终态（{status_now}），不能接收移动的 Task",
                    status=status_now,
                    reason="issue_terminal",
                    to_issue_id=to_issue_id,
                )

            to_phase_id, phase_error = _resolve_phase_for_append(
                work, issue_id=to_issue_id, phase_ref=phase_ref
            )
            if phase_error:
                return _fail(CODE_INVALID_ARGUMENT, phase_error, reason="phase_not_found")

            # 活跃 claim（共享谓词：含 claim_lease_expiry 开关，不写裸租约判定）
            claim_row = subjects.active_claim(work, task_s, now_ms=now)
            if claim_row is not None:
                return _fail(
                    CODE_TASK_HAS_ACTIVE_CLAIM,
                    "Task 上还有活跃 claim：先显式 release / 转派再移动",
                    claim_id=str(claim_row["claim_id"]),
                    uid=str(claim_row["uid"] or ""),
                )

            # 交付 / 验收 / 完成记录：搬过去等于把验收历史挂到没做过的 Issue 上
            delivery_ids: list[str] = []
            if guard.has_table(work, "delivery_manifests"):
                delivery_ids = [
                    str(row["delivery_id"])
                    for row in work.execute(
                        "SELECT delivery_id FROM delivery_manifests WHERE task_id = ?"
                        " ORDER BY delivery_id",
                        (task_s,),
                    ).fetchall()
                ]
            verified = (
                str(task["verified_delivery_id"] or "")
                if "verified_delivery_id" in task_keys
                else ""
            )
            completed_at = task["completed_at"] if "completed_at" in task_keys else None
            if delivery_ids or verified or completed_at:
                return _fail(
                    CODE_TASK_HAS_DELIVERY,
                    "Task 已有交付 / 验收 / 完成记录：不能移动到别的 Issue",
                    delivery_ids=delivery_ids,
                    verified_delivery_id=verified,
                    completed_at=completed_at,
                )

            # 跨 Issue 依赖：移动后两端不在同一个 Issue 的边
            cross_out: list[str] = []
            cross_in: list[str] = []
            if guard.has_table(work, "task_dependencies"):
                cross_out = [
                    str(row[0])
                    for row in work.execute(
                        "SELECT d.depends_on FROM task_dependencies d"
                        " JOIN flow_tasks t ON t.id = d.depends_on"
                        " WHERE d.task_id = ? AND t.issue_id != ? ORDER BY d.depends_on",
                        (task_s, to_issue_id),
                    ).fetchall()
                ]
                cross_in = [
                    str(row[0])
                    for row in work.execute(
                        "SELECT d.task_id FROM task_dependencies d"
                        " JOIN flow_tasks t ON t.id = d.task_id"
                        " WHERE d.depends_on = ? AND t.issue_id != ? ORDER BY d.task_id",
                        (task_s, to_issue_id),
                    ).fetchall()
                ]
            if (cross_out or cross_in) and not drop:
                return _fail(
                    CODE_TASK_HAS_DEPENDENCIES,
                    "移动会产生跨 Issue 依赖：显式 drop_dependencies=true 或先清依赖",
                    depends_on=cross_out,
                    depended_by=cross_in,
                )

            if to_issue_id == from_issue_id and to_phase_id == from_phase_id:
                # 同值 no-op：不涨 revision、不写事件。
                result = CommandResult(
                    True,
                    "",
                    200,
                    {
                        "task_id": task_s,
                        "issue_id": to_issue_id,
                        "phase_id": to_phase_id,
                        "sequence": from_sequence,
                        "previous_issue_id": from_issue_id,
                        "previous_phase_id": from_phase_id,
                        "previous_sequence": from_sequence,
                        "changed": False,
                        "revision": current_rev,
                    },
                    revision=current_rev,
                )
                _idem_finish(work, credential, key, result)
                return result

            to_sequence = int(
                work.execute(
                    "SELECT COALESCE(MAX(sequence), 0) + 1 FROM flow_tasks WHERE phase_id = ?",
                    (to_phase_id,),
                ).fetchone()[0]
                or 1
            )
            updated = work.execute(
                "UPDATE flow_tasks SET issue_id = ?, phase_id = ?, sequence = ?,"
                " project_id = ?, revision = revision + 1"
                " WHERE id = ? AND revision = ?",
                (to_issue_id, to_phase_id, to_sequence, to_project, task_s, current_rev),
            )
            if int(updated.rowcount or 0) == 0:
                return _fail(
                    CODE_VERSION_CONFLICT, "Task 在判定后被改动", current_revision=current_rev
                )

            # flow_progress_log.issue_id 是 denormalized copy（读面按 issue 查）⇒ 同事务改
            progress_rows = 0
            if guard.has_table(work, "flow_progress_log"):
                cur = work.execute(
                    "UPDATE flow_progress_log SET issue_id = ?"
                    " WHERE task_id = ? AND issue_id != ?",
                    (to_issue_id, task_s, to_issue_id),
                )
                progress_rows = int(cur.rowcount or 0)

            dropped = {"depends_on": cross_out, "depended_by": cross_in}
            if drop and (cross_out or cross_in):
                if cross_out:
                    marks = ",".join("?" for _ in cross_out)
                    work.execute(
                        f"DELETE FROM task_dependencies WHERE task_id = ?"
                        f" AND depends_on IN ({marks})",
                        (task_s, *cross_out),
                    )
                if cross_in:
                    marks = ",".join("?" for _ in cross_in)
                    work.execute(
                        f"DELETE FROM task_dependencies WHERE depends_on = ?"
                        f" AND task_id IN ({marks})",
                        (task_s, *cross_in),
                    )

            # 目标 Issue 处于 pre-terminal（resolved / reviewed / accepted）⇒ 同事务重开
            issue_rev = _revision_of(target_row)
            reopened = status_now in flow_lifecycle.PRE_TERMINAL_STATUSES
            if reopened:
                work.execute(
                    "UPDATE issues SET status = ?, reopen_count = reopen_count + 1,"
                    " revision = revision + 1, updated_at = datetime('now', 'localtime')"
                    " WHERE id = ? AND status = ?",
                    (flow_lifecycle.STATUS_REOPEN, to_issue_id, status_now),
                )
                _emit(
                    work,
                    flow_lifecycle.ACTION_REOPENED,
                    "issue",
                    to_issue_id,
                    subject=subject,
                    project_id=to_project,
                    before_rev=issue_rev,
                    after_rev=issue_rev + 1,
                    payload={
                        "reason": "task_moved",
                        "from": status_now,
                        "to": flow_lifecycle.STATUS_REOPEN,
                        "task_id": task_s,
                        "task_key": _task_key_value(task),
                        "from_issue_id": from_issue_id,
                        "gates_invalidated": status_now
                        in (flow_lifecycle.STATUS_REVIEWED, flow_lifecycle.STATUS_ACCEPTED),
                    },
                    request_id=request_id,
                    idempotency_key=idempotency_key,
                    now_ms=now,
                )

            task_role_key = (
                str(task["role_key"] or "")
                if "role_key" in task_keys
                else task_roles.TASK_DEFAULT_ROLE_KEY
            )
            _emit(
                work,
                ACTION_TASK_MOVED,
                "task",
                task_s,
                subject=subject,
                project_id=to_project,
                before_rev=current_rev,
                after_rev=current_rev + 1,
                payload={
                    "task_id": task_s,
                    "task_key": _task_key_value(task),
                    "from_issue_id": from_issue_id,
                    "to_issue_id": to_issue_id,
                    "from_phase_id": from_phase_id,
                    "to_phase_id": to_phase_id,
                    "previous_sequence": from_sequence,
                    "sequence": to_sequence,
                    "reason": reason_s,
                    "role_key": task_role_key,
                    "assignee": str(task["assignee"] or ""),
                    "dropped_dependencies": dropped,
                    "progress_rows_rehomed": progress_rows,
                    "target_issue_reopened": reopened,
                    "target_issue_status_before": status_now,
                    "revision": current_rev + 1,
                    "authz_action": "task:reassign",
                },
                request_id=request_id,
                idempotency_key=idempotency_key,
                now_ms=now,
            )
            result = CommandResult(
                True,
                "",
                200,
                {
                    "task_id": task_s,
                    "issue_id": to_issue_id,
                    "phase_id": to_phase_id,
                    "sequence": to_sequence,
                    "previous_issue_id": from_issue_id,
                    "previous_phase_id": from_phase_id,
                    "previous_sequence": from_sequence,
                    "changed": True,
                    "revision": current_rev + 1,
                },
                revision=current_rev + 1,
            )
            _idem_finish(work, credential, key, result)
            return result
    except _Unavailable as exc:
        return _fail(CODE_INTERNAL_ERROR, str(exc))


def _stop_task(
    credential: subjects.Credential | None,
    *,
    task_id: str,
    target_status: str,
    own_action: str,
    action: str,
    reason: str,
    evidence: Any = None,
    request_id: str = "",
    idempotency_key: str = "",
    conn: sqlite3.Connection | None = None,
    path: str | None = None,
    now_ms: int | None = None,
) -> CommandResult:
    """``cancel_task`` / ``refuse_task`` 的共同实现（终态写入 + 撤销活跃 claim + 事件）。"""
    task_ref = str(task_id or "").strip()
    if not task_ref:
        return _fail(CODE_INVALID_ARGUMENT, "task_id 必填", reason="task_id_required")
    reason_s = str(reason or "").strip()
    if not reason_s:
        return _task_stop_reason_error()
    evidence_d = dict(evidence or {}) if isinstance(evidence, dict) else {}
    body = {"task_id": task_ref, "target": target_status, "reason": reason_s}
    now = _now(now_ms)
    try:
        with _transaction(conn, path=path) as work:
            broken = _precondition(work, "cancel_task")
            if broken is not None:
                return broken
            task = _read_task(work, task_ref)
            if task is None:
                return _fail(CODE_TASK_NOT_FOUND, f"task={task_ref}")
            task_s = str(task["id"])
            issue_s = str(task["issue_id"] or "")
            project = subjects.project_of_story(work, issue_s)
            subject, authz_action = _verify_role_or_own(
                credential,
                work,
                now_ms=now,
                project_id=project,
                issue_id=issue_s,
                role_action="task:update_status",
                own_action=own_action,
            )
            if not subject.verified:
                return _from_subject(subject)
            key, early = _idem_begin(work, credential, "cancel_task", body, idempotency_key)
            if early is not None:
                return early

            previous = str(task["status"] or "").strip().lower()
            current_rev = _revision_of(task)
            if previous in flow_db.TASK_TERMINAL_STATUSES or previous == "resolved":
                return _fail(
                    CODE_TASK_TERMINAL,
                    f"Task 状态是 {previous}：终态 / 已 resolved 不能再改状态",
                    task_id=task_s,
                    status=previous,
                )
            updated = work.execute(
                "UPDATE flow_tasks SET status = ?, revision = revision + 1"
                " WHERE id = ? AND status = ?",
                (target_status, task_s, previous),
            )
            if int(updated.rowcount or 0) == 0:
                return _fail(CODE_VERSION_CONFLICT, "任务在判定后被改动", current_revision=current_rev)

            # 撤销活跃 claim：终态任务不该再被「持有 claim」的人当成自己的活。
            revoked = [
                str(row["claim_id"])
                for row in work.execute(
                    "SELECT claim_id FROM task_claims WHERE task_id = ? AND state = 'active'",
                    (task_s,),
                ).fetchall()
            ]
            if revoked:
                placeholders = ",".join("?" for _ in revoked)
                work.execute(
                    f"UPDATE task_claims SET state = 'revoked', released_at_ms = ?,"
                    f" release_reason = ? WHERE claim_id IN ({placeholders})",
                    (now, f"task_{target_status}", *revoked),
                )

            payload: dict[str, Any] = {
                "task_id": task_s,
                "issue_id": issue_s,
                "reason": reason_s,
                "previous_status": previous,
                "from": previous,
                "to": target_status,
                "revoked_claims": revoked,
                "authz_action": authz_action,
            }
            if evidence_d:
                payload["evidence"] = evidence_d
            _emit(
                work,
                action,
                "task",
                task_s,
                subject=subject,
                project_id=project,
                before_rev=current_rev,
                after_rev=current_rev + 1,
                payload=payload,
                request_id=request_id,
                idempotency_key=idempotency_key,
                now_ms=now,
            )
            result = CommandResult(
                True,
                "",
                200,
                {
                    "task_id": task_s,
                    "issue_id": issue_s,
                    "status": target_status,
                    "previous_status": previous,
                    "reason": reason_s,
                    "revoked_claims": revoked,
                    "authz_action": authz_action,
                    "revision": current_rev + 1,
                },
                revision=current_rev + 1,
            )
            _idem_finish(work, credential, key, result)
            return result
    except _Unavailable as exc:
        return _fail(CODE_INTERNAL_ERROR, str(exc))


def cancel_task(
    credential: subjects.Credential | None,
    *,
    task_id: str,
    reason: str = "",
    request_id: str = "",
    idempotency_key: str = "",
    conn: sqlite3.Connection | None = None,
    path: str | None = None,
    now_ms: int | None = None,
) -> CommandResult:
    """取消 Task（``POST /v1/tasks/{taskId}/cancel``）：需求不要了 / 范围移除。

    终态；``reason`` 必填；从 ``pending_tasks`` 与 auto-resolve 计算里排除（但不改变
    「Task 覆盖」事实：全部 Task 都取消仍不能自动 resolve，见
    ``gate_results.require_resolution_ready`` 的 ``tasks_all_cancelled``）。
    """
    return _stop_task(
        credential,
        task_id=task_id,
        target_status=task_lifecycle_store.TASK_STATUS_CANCELLED,
        own_action="task:cancel_own",
        action=ACTION_TASK_CANCELLED,
        reason=reason,
        request_id=request_id,
        idempotency_key=idempotency_key,
        conn=conn,
        path=path,
        now_ms=now_ms,
    )


def refuse_task(
    credential: subjects.Credential | None,
    *,
    task_id: str,
    reason: str = "",
    evidence: dict[str, Any] | None = None,
    request_id: str = "",
    idempotency_key: str = "",
    conn: sqlite3.Connection | None = None,
    path: str | None = None,
    now_ms: int | None = None,
) -> CommandResult:
    """拒绝做这个 Task（``POST /v1/tasks/{taskId}/refuse``）：与架构设计冲突 / 拒绝做。

    终态；``reason`` 必填（``evidence`` 可选，落事件 payload）；**不算完成** ——
    阻塞 Issue resolve（``tasks_refused``），需维护者 / 负责人改范围、替换任务或拒绝 Issue。
    """
    return _stop_task(
        credential,
        task_id=task_id,
        target_status=task_lifecycle_store.TASK_STATUS_REFUSED,
        own_action="task:refuse_own",
        action=ACTION_TASK_REFUSED,
        reason=reason,
        evidence=evidence,
        request_id=request_id,
        idempotency_key=idempotency_key,
        conn=conn,
        path=path,
        now_ms=now_ms,
    )


# ══════════════════════════════════════════════════════════════════════════
# ⑥c task_key 受审计改号（0.6.0 · #326）
# ══════════════════════════════════════════════════════════════════════════


def _apply_rekey_task_row(
    work: sqlite3.Connection,
    *,
    task_s: str,
    issue_s: str,
    project: str,
    old_key: str,
    new_key: str,
    current_rev: int,
    reason_s: str,
    subject: subjects.Subject,
    now: int,
    request_id: str = "",
    idempotency_key: str = "",
) -> tuple[int | None, CommandResult | None]:
    """受守卫改号的核心：INSERT 守卫行 → UPDATE → 消费守卫行 → 写事件。

    单条改号（:func:`rekey_task`）与批量回填（:func:`backfill_task_keys`）**共用
    这一段**：守卫表 ``task_key_rekey_guard`` 在同事务 INSERT / DELETE，
    ``trg_task_key_immutable`` 只在守卫行存在时放行，事件恒为
    ``task.task_key_changed``（带 reason）。调用方负责鉴权、格式 / 冲突校验以及
    事务边界 —— 本函数失败时返回 ``(None, failure)`` 且**不回滚**外层事务
    （失败时已把守卫行删掉；批量调用方必须回滚整笔，绝不能留下半截改号）。
    """
    # 守卫行：同事务 INSERT → UPDATE → DELETE（残留 = 白名单常开）。
    work.execute(
        "INSERT INTO task_key_rekey_guard (task_id, actor_uid, reason, created_at_ms)"
        " VALUES (?, ?, ?, ?)"
        " ON CONFLICT(task_id) DO UPDATE SET actor_uid = excluded.actor_uid,"
        " reason = excluded.reason, created_at_ms = excluded.created_at_ms",
        (task_s, subject.audit_uid, reason_s, now),
    )
    try:
        updated = work.execute(
            "UPDATE flow_tasks SET task_key = ?, project_id = ?,"
            " revision = revision + 1 WHERE id = ? AND revision = ?",
            (new_key, project, task_s, current_rev),
        )
    except sqlite3.IntegrityError as exc:
        work.execute("DELETE FROM task_key_rekey_guard WHERE task_id = ?", (task_s,))
        if "task_key_immutable" in str(exc):
            # 守卫行没生效（不应发生；触发器仍是最后一道）⇒ 不是冲突，是内部错
            return None, _fail(
                CODE_INTERNAL_ERROR,
                f"不可变触发器拒绝了受审计改号（守卫行未生效）：{exc}",
            )
        return None, _fail(
            CODE_TASK_KEY_CONFLICT,
            f"task_key 已被占用：{new_key}",
            task_key=new_key,
        )
    if int(updated.rowcount or 0) == 0:
        work.execute("DELETE FROM task_key_rekey_guard WHERE task_id = ?", (task_s,))
        return None, _fail(
            CODE_VERSION_CONFLICT, "Task 在判定后被改动", current_revision=current_rev
        )
    consumed = work.execute(
        "DELETE FROM task_key_rekey_guard WHERE task_id = ?", (task_s,)
    )
    if int(consumed.rowcount or 0) != 1:
        # 守卫行没能被消费 ⇒ 整笔回滚（绝不提交一个「守卫表留行」的状态）
        raise _Unavailable("改号守卫行未能原子消费（守卫表状态异常）")

    new_rev = current_rev + 1
    _emit(
        work,
        ACTION_TASK_KEY_CHANGED,
        "task",
        task_s,
        subject=subject,
        project_id=project,
        before_rev=current_rev,
        after_rev=new_rev,
        payload={
            "task_id": task_s,
            "issue_id": issue_s,
            "old_task_key": old_key,
            "new_task_key": new_key,
            "actor_uid": subject.audit_uid,
            "reason": reason_s,
            "revision": new_rev,
            "changed_at_ms": now,
            "authz_action": "task:reassign",
        },
        request_id=request_id,
        idempotency_key=idempotency_key,
        now_ms=now,
    )
    return new_rev, None


def rekey_task(
    credential: subjects.Credential | None,
    *,
    task_id: str,
    task_key: str,
    reason: str,
    expected_revision: int | None = None,
    request_id: str = "",
    idempotency_key: str = "",
    conn: sqlite3.Connection | None = None,
    path: str | None = None,
    now_ms: int | None = None,
) -> CommandResult:
    """给既有 Task 改 ``task_key``（``POST /v1/tasks/{taskId}/task-key``）。

    0.6.0 · #326（设计：docs/design/work-item-status-and-roles.md §8.8）：

    - **权限**：``task:reassign``（maintainer 档；不新增权限档、不加 own 变体）。
    - **只走受审计通道**：052 的 ``trg_task_key_immutable`` 照旧拦住直接
      ``UPDATE flow_tasks SET task_key = …``；本命令在**同一个事务**里
      INSERT 守卫行 ``task_key_rekey_guard`` → UPDATE ``task_key`` →
      DELETE 守卫行 → 写 ``task.task_key_changed`` 事件。任何一步失败整笔回滚
      （守卫行不留残渣，否则等于白名单常开）。
    - **格式**：按项目编号设置（prefix / padding / batch_segment）校验，与
      ``format_task_key`` 同源（``flow/task_keys.py::validate_task_key_value``）；
      空 / 清空为 NULL ⇒ 400 ``task_key_invalid``（本版**不支持**清空为 NULL）。
    - **唯一**：项目内 + 遗留 ``project_id=''`` 命名空间都算占用 ⇒ 409
      ``task_key_conflict``（并发撞号由 ``idx_ft_task_key`` 兜底，同样映射 409）。
    - **幂等 / 版本**：``Idempotency-Key`` 走 ``_idem_begin``；``expected_revision``
      与当前不符 ⇒ 409 ``version_conflict``；目标 key == 当前 key ⇒ 200
      ``changed=false``（不涨 revision、不写事件）。
    - **不改别的**：Task id / status / assignee / 活跃 claim / 依赖 / 历史一律不动；
      ``revision`` +1（乐观锁 CAS ``WHERE id = ? AND revision = ?``）；``project_id``
      同步成 Issue 归属项目（唯一索引的命名空间）。
    """
    task_ref = str(task_id or "").strip()
    if not task_ref:
        return _fail(CODE_INVALID_ARGUMENT, "task_id 必填", reason="task_id_required")
    reason_s = str(reason or "").strip()
    if not reason_s:
        return _fail(
            flow_lifecycle.CODE_REASON_REQUIRED,
            "task_key 改号必须给 reason",
            reason="reason_required",
        )
    if len(reason_s) > TASK_REKEY_REASON_MAX:
        return _fail(
            CODE_INVALID_ARGUMENT,
            f"reason 超过 {TASK_REKEY_REASON_MAX} 字符（收到 {len(reason_s)}）",
            reason="reason_too_long",
            max_length=TASK_REKEY_REASON_MAX,
        )
    # 不 strip：task_key 是外部寻址键，带空白 / 换行的值必须原样被格式校验拒掉
    # （「看着像 T-00-001 的脏串」不能被悄悄规范成另一个号）。
    new_key_raw = str(task_key) if task_key is not None else ""
    now = _now(now_ms)
    try:
        flow_db.ensure_schema(path)
        with _transaction(conn, path=path) as work:
            broken = _precondition(work, "rekey_task")
            if broken is not None:
                return broken
            task = _read_task(work, task_ref)
            if task is None:
                return _fail(CODE_TASK_NOT_FOUND, f"task={task_ref}")
            task_s = str(task["id"])
            issue_s = str(task["issue_id"] or "")
            project = subjects.project_of_story(work, issue_s)
            if not project:
                return _fail(
                    CODE_INVALID_ARGUMENT,
                    "Task 所属 Issue 未挂项目：无法按项目角色判定改号权",
                    task_id=task_s,
                )
            subject = _verify(
                credential, work, now_ms=now, project_id=project, action="task:reassign"
            )
            if not subject.verified:
                return _from_subject(subject)

            body = {"task_id": task_ref, "task_key": new_key_raw, "reason": reason_s}
            key, early = _idem_begin(work, credential, "rekey_task", body, idempotency_key)
            if early is not None:
                return early

            current_rev = _revision_of(task)
            expected = current_rev if expected_revision is None else int(expected_revision)
            if expected != current_rev:
                return _fail(
                    CODE_VERSION_CONFLICT,
                    f"revision {expected} != {current_rev}",
                    current_revision=current_rev,
                )

            old_key = _task_key_value(task)
            settings = task_key_store.project_task_settings(work, project)
            try:
                new_key = task_key_store.validate_task_key_value(new_key_raw, settings)
            except task_key_store.TaskKeyError as exc:
                return _fail(
                    CODE_TASK_KEY_INVALID,
                    str(exc),
                    field="task_key",
                    reason="task_key_invalid",
                    task_key=new_key_raw,
                )

            if new_key == old_key:
                # 同值 no-op：不涨 revision、不写事件（幂等读回）。
                result = CommandResult(
                    True,
                    "",
                    200,
                    {
                        "task_id": task_s,
                        "task_key": old_key,
                        "previous_task_key": old_key,
                        "changed": False,
                        "revision": current_rev,
                    },
                    revision=current_rev,
                )
                _idem_finish(work, credential, key, result)
                return result

            conflicts = task_key_store.find_task_key_conflicts(
                work, project_id=project, task_key=new_key, exclude_task_id=task_s
            )
            if conflicts:
                return _fail(
                    CODE_TASK_KEY_CONFLICT,
                    f"task_key 已被占用：{new_key}",
                    task_key=new_key,
                    conflicts=conflicts,
                )

            # 守卫行 + UPDATE + 消费 + 事件：与批量回填共用同一段核心。
            new_rev, failure = _apply_rekey_task_row(
                work,
                task_s=task_s,
                issue_s=issue_s,
                project=project,
                old_key=old_key,
                new_key=new_key,
                current_rev=current_rev,
                reason_s=reason_s,
                subject=subject,
                now=now,
                request_id=request_id,
                idempotency_key=idempotency_key,
            )
            if failure is not None:
                return failure
            assert new_rev is not None  # noqa: S101 - failure is None ⇒ new_rev 已赋值
            result = CommandResult(
                True,
                "",
                200,
                {
                    "task_id": task_s,
                    "task_key": new_key,
                    "previous_task_key": old_key,
                    "changed": True,
                    "revision": new_rev,
                },
                revision=new_rev,
            )
            _idem_finish(work, credential, key, result)
            return result
    except _Unavailable as exc:
        return _fail(CODE_INTERNAL_ERROR, str(exc))


# ══════════════════════════════════════════════════════════════════════════
# ⑥d task_key 批量回填（0.6.1 · #312）
# ══════════════════════════════════════════════════════════════════════════

#: 批量回填写进 ``task.task_key_changed`` 的统一 ``reason``（审计可检索）。
BACKFILL_TASK_KEYS_REASON = "backfill-task-keys"


class _BackfillAbort(Exception):
    """回填中途失败 ⇒ 抛出让 ``_transaction`` 整笔回滚，并带回失败结果。"""

    def __init__(self, result: CommandResult) -> None:
        super().__init__(result.code)
        self.result = result


def backfill_task_keys(
    credential: subjects.Credential | None,
    *,
    project_id: str,
    from_number: int,
    dry_run: bool = False,
    reason: str = BACKFILL_TASK_KEYS_REASON,
    account: subjects.Account | None = None,
    conn: sqlite3.Connection | None = None,
    path: str | None = None,
    now_ms: int | None = None,
) -> CommandResult:
    """批量给项目的 ``task_key IS NULL`` Task 补号（``shepherd project backfill-task-keys``）。

    0.6.1 · #312（设计：docs/design/work-item-status-and-roles.md §8.8）。复用 #326
    的受审计改号通道（不新增权限档、无 schema 迁移）：

    - **权限**：``task:reassign``（maintainer 档；owner 也可以）—— 只在开跑前判一次。
    - **候选**：所属 Issue 挂在该项目下、且 ``task_key IS NULL`` 的 Task，按创建顺序
      分配（``flow_tasks`` 没有 ``created_at`` 列 ⇒ 用 ``rowid`` = INSERT 顺序作代理，
      ``id`` 作次要排序键保证确定性）。已有 key 的行一律不动、不重号。
    - **格式**：与 ``format_task_key`` / ``validate_task_key_value`` **同源**（项目
      的 prefix / padding / batch_segment；999 进位）；序号从 ``from_number`` 起逐条
      递增 +1。
    - **整批单事务**：先全量预检格式与撞号（项目内 + 遗留 ``project_id=''`` 命名空间
      ⇒ 409 ``task_key_conflict``，带 ``conflicts``，**一行都不写**）；再逐条走
      ``_apply_rekey_task_row``（守卫行 → UPDATE → 消费守卫行 → 写
      ``task.task_key_changed``，``reason=backfill-task-keys``）。任何一步失败整笔回滚
      （不留半截状态，``task_key_rekey_guard`` 最终为空）。
    - **游标联动**：成功后把 ``project_task_seq.next_value`` 抬到
      ``max(当前值, from + n)``（只抬不降）⇒ 后续 ``append_task`` 不会与本次回填撞号。
      整批在同一 ``BEGIN IMMEDIATE`` 事务里 ⇒ 与既有 allocator 串行化（并发写排队，
      不会交错取号）。
    - **dry-run**：同样的鉴权 + 校验 + 冲突预检，只返回将分配的映射，不写库、不动游标。
    - 不改 Task 身份（status / assignee / claim / 依赖 / 历史），``revision`` 逐条 +1
      （与单条改号同一语义）。
    """
    project_s = str(project_id or "").strip()
    if not project_s:
        return _fail(CODE_INVALID_ARGUMENT, "project_id 必填", reason="project_id_required")
    if isinstance(from_number, bool):
        return _fail(CODE_INVALID_ARGUMENT, "--from 必须是 >= 1 的整数", reason="from_invalid")
    try:
        from_n = int(from_number)
    except (TypeError, ValueError):
        return _fail(CODE_INVALID_ARGUMENT, "--from 必须是 >= 1 的整数", reason="from_invalid")
    if from_n < 1:
        return _fail(CODE_INVALID_ARGUMENT, "--from 必须 >= 1", reason="from_invalid")
    reason_s = str(reason or "").strip() or BACKFILL_TASK_KEYS_REASON
    if len(reason_s) > TASK_REKEY_REASON_MAX:
        return _fail(
            CODE_INVALID_ARGUMENT,
            f"reason 超过 {TASK_REKEY_REASON_MAX} 字符（收到 {len(reason_s)}）",
            reason="reason_too_long",
            max_length=TASK_REKEY_REASON_MAX,
        )
    now = _now(now_ms)
    try:
        flow_db.ensure_schema(path)
        with _transaction(conn, path=path) as work:
            broken = _precondition(work, "rekey_task")
            if broken is not None:
                return broken
            if not _project_exists(work, project_s):
                return _fail(CODE_PROJECT_NOT_FOUND, f"project={project_s}")
            subject = _verify(
                credential,
                work,
                now_ms=now,
                project_id=project_s,
                action="task:reassign",
                account=account,
            )
            if not subject.verified:
                return _from_subject(subject)

            settings = task_key_store.project_task_settings(work, project_s)
            rows = work.execute(
                "SELECT t.id, t.task_key, t.issue_id, t.revision"
                " FROM flow_tasks t JOIN issues i ON i.id = t.issue_id"
                " WHERE t.task_key IS NULL AND i.project_id = ?"
                " ORDER BY t.rowid, t.id",
                (project_s,),
            ).fetchall()

            planned: list[tuple[sqlite3.Row, str]] = []
            for offset, row in enumerate(rows):
                candidate = task_key_store.format_task_key(
                    from_n + offset,
                    prefix=str(settings["prefix"]),
                    padding=int(str(settings["padding"])),
                    batch_segment=bool(settings["batch_segment"]),
                )
                try:
                    key = task_key_store.validate_task_key_value(candidate, settings)
                except task_key_store.TaskKeyError as exc:
                    return _fail(
                        CODE_TASK_KEY_INVALID,
                        str(exc),
                        task_id=str(row["id"]),
                        task_key=candidate,
                    )
                planned.append((row, key))

            # 冲突全量预检：任何一条撞号 ⇒ 整批失败（不写任何一行、不动游标）。
            conflicts: list[dict[str, str]] = []
            for row, key in planned:
                for hit in task_key_store.find_task_key_conflicts(
                    work,
                    project_id=project_s,
                    task_key=key,
                    exclude_task_id=str(row["id"]),
                ):
                    conflicts.append(
                        {
                            "task_id": str(row["id"]),
                            "task_key": key,
                            "conflict_task_id": hit["task_id"],
                            "conflict_project_id": hit["project_id"],
                        }
                    )
            if conflicts:
                distinct = len({item["task_key"] for item in conflicts})
                return _fail(
                    CODE_TASK_KEY_CONFLICT,
                    f"回填计划有 {distinct} 个 task_key 已被占用（整体未执行）",
                    conflicts=conflicts,
                )

            current_next = task_key_store.current_next_value(work, project_s)
            final_next = max(current_next, from_n + len(planned)) if planned else current_next

            if dry_run:
                return CommandResult(
                    True,
                    "",
                    200,
                    {
                        "project_id": project_s,
                        "from": from_n,
                        "dry_run": True,
                        "count": len(planned),
                        "changed": 0,
                        "items": [
                            {
                                "task_id": str(row["id"]),
                                "task_key": key,
                                "previous_task_key": "",
                                "revision": _revision_of(row),
                            }
                            for row, key in planned
                        ],
                        "next_value": final_next,
                        "mode": str(settings["mode"]),
                    },
                )

            items: list[dict[str, Any]] = []
            for row, key in planned:
                task_s = str(row["id"])
                new_rev, failure = _apply_rekey_task_row(
                    work,
                    task_s=task_s,
                    issue_s=str(row["issue_id"] or ""),
                    project=project_s,
                    old_key="",
                    new_key=key,
                    current_rev=_revision_of(row),
                    reason_s=reason_s,
                    subject=subject,
                    now=now,
                )
                if failure is not None:
                    raise _BackfillAbort(failure)
                items.append(
                    {
                        "task_id": task_s,
                        "task_key": key,
                        "previous_task_key": "",
                        "revision": new_rev,
                    }
                )

            if planned:
                final_next = task_key_store.raise_next_value_to(work, project_s, final_next)

            return CommandResult(
                True,
                "",
                200,
                {
                    "project_id": project_s,
                    "from": from_n,
                    "dry_run": False,
                    "count": len(planned),
                    "changed": len(planned),
                    "items": items,
                    "next_value": final_next,
                    "mode": str(settings["mode"]),
                },
            )
    except _BackfillAbort as exc:
        return exc.result
    except _Unavailable as exc:
        return _fail(CODE_INTERNAL_ERROR, str(exc))


def _maybe_auto_resolve_issue(
    conn: sqlite3.Connection,
    *,
    issue_id: str,
    task_id: str,
    project: str,
    now: int,
    request_id: str = "",
    idempotency_key: str = "",
) -> dict[str, Any]:
    """0.4.0 · #284：Task 收口后按项目开关自动 ``in_progress -> resolved``。

    判据（缺一即跳过，**不报错**、保持 ``in_progress``）：

    1. Issue 当前是 ``in_progress``（``open``/``assigned``/``resolved``… 都不动）；
    2. 项目开关 ``auto_resolve_on_last_task`` 为 ON（默认 ON）；
    3. ``require_resolution_ready()`` 通过（不发号 / 不绕过 gate：被阻塞就保持 ``in_progress``）。

    触发者不是任何凭据持有者 ⇒ 事件 actor 写 ``system``，payload 带
    ``reason="auto_resolve_on_last_task"``。
    """
    outcome: dict[str, Any] = {"auto_resolved": False, "skipped": "", "status": "", "revision": None}
    row = conn.execute(
        "SELECT id, status, revision FROM issues WHERE id = ?", (str(issue_id),)
    ).fetchone()
    if row is None:
        outcome["skipped"] = "issue_missing"
        return outcome
    status_now = str(row["status"] or "").strip().lower()
    outcome["status"] = status_now
    if status_now != flow_completion.STATUS_IN_PROGRESS:
        outcome["skipped"] = "issue_not_in_progress"
        return outcome
    if not task_lifecycle_store.project_auto_resolves(conn, project):
        outcome["skipped"] = "switch_off"
        return outcome
    current = _revision_of(row)
    try:
        resolved = flow_completion.resolve_issue(
            str(issue_id),
            conn=conn,
            expected_revision=current,
            surface="flow.commands.auto_resolve",
            now_ms=now,
            actor_uid=SYSTEM_SUBJECT.uid,
            actor_kind=SYSTEM_SUBJECT.kind,
        )
    except gate_results.GateDecisionError as exc:
        outcome["skipped"] = exc.code
        return outcome
    except gate.GateBlocked:
        outcome["skipped"] = CODE_GATE_BLOCKED
        return outcome
    except flow_completion.CompletionError as exc:
        outcome["skipped"] = exc.code
        return outcome
    new_rev = int(resolved.get("revision") or current + 1)
    _emit(
        conn,
        ACTION_ISSUE_RESOLVED,
        "issue",
        str(issue_id),
        subject=SYSTEM_SUBJECT,
        project_id=project,
        before_rev=current,
        after_rev=new_rev,
        payload={
            "actor": "system",
            "reason": "auto_resolve_on_last_task",
            "task_id": task_id,
            "gate_mode": resolved.get("gate_mode"),
            "gates": resolved.get("gates", []),
        },
        request_id=request_id,
        idempotency_key=idempotency_key,
        now_ms=now,
    )
    outcome["auto_resolved"] = True
    outcome["status"] = flow_completion.STATUS_RESOLVED
    outcome["revision"] = new_rev
    return outcome


def record_task_resolved(
    conn: sqlite3.Connection | None = None,
    *,
    issue_id: str,
    task_id: str,
    previous_status: str = "",
    previous_revision: int | None = None,
    report_id: str = "",
    summary: str = "",
    actor_uid: str = "",
    actor_kind: str = "",
    actor_audit_uid: str = "",
    actor_owner_uid: str = "",
    source: str = "progress",
    authz_action: str = "",
    request_id: str = "",
    idempotency_key: str = "",
    now_ms: int | None = None,
    path: str | None = None,
) -> dict[str, Any]:
    """progress 路径把 Task 写成 ``resolved`` 的收口（0.4.2 · #311）。

    ``story_flow(action='progress', status='done')`` 走的是数据层
    （``flow.db.write_progress_log``），不进命令层 —— 0.4.0 只把
    ``auto_resolve_on_last_task`` 接在验收路径（``_decide_acceptance`` 的
    ``pass`` 分支），也没有任何 Task 完成事件，于是 progress 完成最后一个
    Task 后 Issue 永远停在 ``in_progress``、watcher 也看不见这次完成。

    本函数是 progress 路径的**唯一收口入口**（写 ``resolved`` + 事件 + 自动收口
    同一事务）：

    1. Task 写成 ``resolved``（``completed_at`` + ``revision + 1``）；
    2. 写一条 ``task.resolved`` 领域事件（``resource_type="task"``；
       payload 带 ``previous_status`` / ``report_id`` / ``summary`` /
       ``source="progress"``），watcher / 通知可观察；
    3. 调与验收路径**同一个** :func:`_maybe_auto_resolve_issue`：Issue 仍是
       ``in_progress`` + 项目开关 ``auto_resolve_on_last_task`` ON +
       ``require_resolution_ready()`` 通过 ⇒ 系统 actor 触发 ``in_progress ->
       resolved``（事件 ``issue.resolved`` / ``reason="auto_resolve_on_last_task"``）。
       任一条件不满足只记 ``auto_resolve_skipped``，Issue 保持原地。
       开关 OFF / 非最后一个 Task / 已被验收路径收口过（Issue 已非
       ``in_progress``）都不会重复触发。

    幂等：调用方（``write_progress_log``）只在「Task 此前不是完成态」时才调用；
    本函数不重复判定「之前是否已 resolved」（``previous_status`` 是给事件留痕的）。

    0.4.5 · #362：``source`` 由调用方给（缺省 ``"progress"``，HTTP / MCP 的
    :func:`complete_task` 传 ``"api"``）—— 同一个收口入口，事件里留下是哪条入口
    写的完成，旧调用逐字兼容。
    """
    task_s = str(task_id or "").strip()
    issue_s = str(issue_id or "").strip()
    actor = str(actor_uid or "").strip()
    source_s = str(source or "").strip() or "progress"
    kind = str(actor_kind or "").strip() or ("agent" if actor else "system")
    subject = subjects.Subject(
        uid=actor or "system",
        kind=kind,
        handle=kind,
        # #393：真实操作者（代理调用时是 human；非代理时为空 ⇒ 审计列回落 uid）。
        actor_uid=str(actor_audit_uid or "").strip(),
        # #398：责任主体（``acting_as=owner`` 时是 owner 的 uid）—— 事件列
        # ``on_behalf`` 取它；空串 = 未登记（既有调用逐字不变）。
        owner_uid=str(actor_owner_uid or "").strip(),
    )
    now = _now(now_ms)
    outcome: dict[str, Any] = {
        "task_id": task_s,
        "issue_id": issue_s,
        "auto_resolved": False,
        "auto_resolve_skipped": "",
        "revision": None,
    }
    with _transaction(conn, path=path) as work:
        row = work.execute(
            "SELECT * FROM flow_tasks WHERE id = ?", (task_s,)
        ).fetchone()
        if row is None:
            outcome["auto_resolve_skipped"] = "task_missing"
            return outcome
        keys = row.keys()
        before_rev = (
            int(previous_revision)
            if previous_revision is not None
            else (int(row["revision"] or 0) if "revision" in keys else 0)
        )
        prev = str(previous_status or "").strip().lower() or (
            str(row["status"] or "").strip().lower() if "status" in keys else ""
        )
        issue_s = issue_s or str(row["issue_id"] or "")
        has_revision = "revision" in guard.table_columns(work, "flow_tasks")
        work.execute(
            "UPDATE flow_tasks SET status = 'resolved',"
            " completed_at = datetime('now', 'localtime')"
            + (", revision = revision + 1" if has_revision else "")
            + " WHERE id = ?",
            (task_s,),
        )
        project = subjects.project_of_story(work, issue_s)
        payload: dict[str, Any] = {
            "task_id": task_s,
            "issue_id": issue_s,
            "report_id": str(report_id or ""),
            "previous_status": prev,
            "from": prev,
            "to": "resolved",
            "summary": str(summary or ""),
            "actor": actor or "system",
            "source": source_s,
        }
        if str(authz_action or "").strip():
            payload["authz_action"] = str(authz_action).strip()
        _emit(
            work,
            ACTION_TASK_RESOLVED,
            "task",
            task_s,
            subject=subject,
            project_id=project,
            before_rev=before_rev,
            after_rev=before_rev + 1,
            payload=payload,
            request_id=request_id,
            idempotency_key=idempotency_key,
            now_ms=now,
        )
        auto = _maybe_auto_resolve_issue(
            work,
            issue_id=issue_s,
            task_id=task_s,
            project=project,
            now=now,
            request_id=request_id,
            idempotency_key=idempotency_key,
        )
        outcome["auto_resolved"] = bool(auto.get("auto_resolved"))
        outcome["auto_resolve_skipped"] = str(auto.get("skipped") or "")
        outcome["revision"] = before_rev + 1 if has_revision else before_rev
        outcome["previous_status"] = prev
        return outcome


#: ``POST /v1/tasks/{taskId}/complete`` 的 ``summary`` 长度上限（0.4.5 · #362）。
TASK_COMPLETE_SUMMARY_MAX = 200


def _verify_task_complete(
    credential: subjects.Credential | None,
    conn: sqlite3.Connection,
    *,
    now_ms: int,
    project_id: str,
    task: sqlite3.Row,
) -> tuple[subjects.Subject, str]:
    """``complete_task`` 的权限判定：maintainer 任意 Task；developer 只能完成**自己的** Task。

    0.8.1 · #506：回落通道按 ``ROLE_ORDER`` **层级**判（``>= developer``）—— maintainer /
    owner 缺 opt-in 的 ``task:manage`` 授权时，同样可以凭「该 Task 的当前 assignee」
    完成自己的 Task（不再被「恰好 developer」的相等判断打回）；reporter 仍进不来。

    两条通道都先走 :func:`_verify`（凭据 / 账号 / 归属 / 授权 / 项目角色 / owner 天花板），
    不靠字符串比较当权限：

    1. ``task:update_status``（maintainer 档）通过 ⇒ 可以完成任意 Task；
    2. 角色不足（:data:`_OWN_FALLBACK_CODES`）时回落到 ``task:claim``（developer 档、
       授权域 ``task:work``），并要求 ``flow_tasks.assignee == 凭据主体 uid`` ——
       **只认该 Task 的当前 assignee**：

       * Issue 的 assignee 不算（那是另一层的负责人）；
       * agent 模式（默认）下同一个 owner 下的 sibling agent 不算（owner 归属不授予
         「代完成」）；owner 模式（项目 ``claim_identity=owner``，0.5.1 · #378 · D3）
         下责任单位是 owner，接受 ``assignee == own.owner_uid``（同一 owner 任意
         active 绑定智能体都可代完成），同时保留 ``assignee == own.uid``；
       * 无主 Task（``assignee`` 为空）任何 developer 都不能顺手完成 ⇒ 403。

    Returns:
        ``(subject, authz_action)`` —— 放行时 ``authz_action`` 标明是哪条动作授权的；
        拒绝时 ``subject.verified`` 为 False（``task.assignee`` 不是本人时回
        ``forbidden_role``，与设计 §三「两者都不满足 → 403 forbidden_role」一致）。
    """
    role_subject = _verify(
        credential,
        conn,
        now_ms=now_ms,
        project_id=project_id,
        action="task:update_status",
    )
    if role_subject.verified:
        return role_subject, "task:update_status"
    if role_subject.code not in _OWN_FALLBACK_CODES:
        return role_subject, ""
    own = _verify(
        credential, conn, now_ms=now_ms, project_id=project_id, action="task:claim"
    )
    if not own.verified:
        return role_subject, ""
    # 0.8.1 · #506：按 ``ROLE_ORDER`` 层级判（``>= developer``）—— maintainer / owner
    # 缺 opt-in ``task:manage`` 授权时同样走这条 assignee 通道（条件仍是
    # ``assignee == 自己``）；reporter 及以下仍进不来。与 _verify_role_or_own 同口径。
    if authz.ROLE_ORDER.get(str(own.project_role or ""), 0) < authz.ROLE_ORDER["developer"]:
        return role_subject, ""
    assignee = str(task["assignee"] or "").strip()
    allowed = bool(assignee) and assignee == own.uid
    if not allowed and claim_identity_store.project_claim_identity(
        conn, project_id
    ) == claim_identity_store.CLAIM_IDENTITY_OWNER:
        # 0.5.1 · #378 · D3：owner 模式责任单位是 owner 本人 —— 同一 owner 下
        # 任意 active 绑定的智能体都可代完成（保留上面的 assignee == own.uid 通道）。
        owner_uid = str(own.owner_uid or "").strip()
        if (
            own.kind == "agent"
            and owner_uid
            and not own.legacy_unbound
            and assignee == owner_uid
        ):
            allowed = True
    if not allowed:
        denied = replace(
            own,
            checks=own.checks
            + (
                subjects.Check(
                    subjects.LEVEL_PROJECT_AUTHORIZED,
                    False,
                    subjects.CODE_FORBIDDEN_ROLE,
                    f"action=task:claim condition denied: task assignee={assignee or '(空)'}",
                    {"action": "task:claim", "condition": "task_assignee"},
                ),
            ),
        )
        return denied, ""
    return own, "task:claim"


def complete_task(
    credential: subjects.Credential | None,
    *,
    task_id: str,
    summary: str = "",
    expected_revision: int | None = None,
    request_id: str = "",
    idempotency_key: str = "",
    conn: sqlite3.Connection | None = None,
    path: str | None = None,
    now_ms: int | None = None,
) -> CommandResult:
    """Task 自完成（``POST /v1/tasks/{taskId}/complete``，0.4.5 · #362）。

    0.4.4 之前 HTTP 能写 Task ``resolved`` 的只有交付 / 验收路径的 ``verdict
    pass`` 分支（``create_acceptance`` 无条件走 owner 级独立性检查，单 owner 多
    agent 的部署全部被拒）；本地 progress 路径（``record_task_resolved``）存在但
    没有 HTTP / MCP 入口。本命令把那条已有路径开放出来：

    1. 任务不存在（按内部 id 或 ``task_key`` 同一口径解析）⇒ 404 ``task_not_found``；
    2. 权限：maintainer（``task:update_status``）**或** 该 Task 当前 assignee
       （developer 走 ``task:claim`` 授权 + ``task.assignee`` 校验；agent 模式下同
       owner 的 sibling agent 不算；owner 模式下责任单位是 owner，同一 owner 的
       active 智能体都可代完成，见 ``_verify_task_complete``）；两者都不满足 ⇒
       403 ``forbidden_role``；
    3. ``If-Match`` 给了且 revision 不符 ⇒ 409 ``version_conflict`` —— **先于**幂等
       读回判定：Task 已 ``resolved`` 但带过期 ``If-Match`` 仍返回 409，不是 200
       ``changed=false``（契约：给了 ``If-Match`` 且与当前 revision 不符即版本冲突）；
    4. 已是 ``resolved`` ⇒ 200 ``changed=false``（不写事件、不 bump revision）；
    5. ``cancelled`` / ``refused`` ⇒ 409 ``task_terminal``；
    6. 调 :func:`record_task_resolved`（``source="api"``），**同一事务**里写
       ``resolved`` + ``completed_at`` + ``revision + 1``、发 ``task.resolved``
       事件、调与验收路径同一个 :func:`_maybe_auto_resolve_issue`。

    Task 不设独立验收层：``complete`` 只表示执行完成，不要求交付 / 验收，也不改
    交付验收路径；不替代 Issue 级 Review / QA 与 ``resolved -> done`` 完成确认。
    旧 delivery / acceptance 路径仅为可选证据链，不是 Task 验收层。
    """
    task_ref = str(task_id or "").strip()
    summary_s = str(summary or "").strip()
    if not task_ref:
        return _fail(CODE_INVALID_ARGUMENT, "task_id 必填", reason="task_id_required")
    if len(summary_s) > TASK_COMPLETE_SUMMARY_MAX:
        return _fail(
            CODE_INVALID_ARGUMENT,
            f"summary 超过 {TASK_COMPLETE_SUMMARY_MAX} 字符（收到 {len(summary_s)}）",
            reason="summary_too_long",
            max_length=TASK_COMPLETE_SUMMARY_MAX,
        )
    now = _now(now_ms)
    body = {"task_id": task_ref, "summary": summary_s}
    try:
        with _transaction(conn, path=path) as work:
            broken = _precondition(work, "complete_task")
            if broken is not None:
                return broken
            task = _read_task(work, task_ref)
            if task is None:
                return _fail(CODE_TASK_NOT_FOUND, f"task={task_ref}")
            task_s = str(task["id"] or task_ref)
            issue_s = str(task["issue_id"] or "")
            project = subjects.project_of_story(work, issue_s)
            subject, authz_action = _verify_task_complete(
                credential, work, now_ms=now, project_id=project, task=task
            )
            if not subject.verified:
                return _from_subject(subject)

            key, early = _idem_begin(work, credential, "complete_task", body, idempotency_key)
            if early is not None:
                return early

            previous = str(task["status"] or "").strip().lower()
            current = _revision_of(task)
            # If-Match 优先：给了 If-Match 且与当前 revision 不符 ⇒ 409 version_conflict，
            # **即使** Task 已是 resolved —— 版本冲突不能被幂等读回吞成 200 changed=false
            # （0.4.5 · #362 复审；契约：给了 If-Match 且不符即 version_conflict）。
            if expected_revision is not None and int(expected_revision) != current:
                return _fail(
                    CODE_VERSION_CONFLICT,
                    f"revision {int(expected_revision)} != {current}",
                    current_revision=current,
                )
            if previous == "resolved":
                # 幂等重试安全：不重复发事件、不 bump revision（revision 保持原值）
                result = CommandResult(
                    True,
                    "",
                    200,
                    {
                        "task_id": task_s,
                        "issue_id": issue_s,
                        "status": "resolved",
                        "previous_status": "resolved",
                        "changed": False,
                        "revision": current,
                        "auto_resolved": False,
                        "auto_resolve_skipped": "",
                    },
                    revision=current,
                )
                _idem_finish(work, credential, key, result)
                return result
            if previous in flow_db.TASK_TERMINAL_STATUSES:
                return _fail(
                    CODE_TASK_TERMINAL,
                    f"Task 状态是 {previous}（终态），不能完成",
                    task_id=task_s,
                    status=previous,
                )

            completion = record_task_resolved(
                work,
                issue_id=issue_s,
                task_id=task_s,
                previous_status=previous,
                previous_revision=current,
                summary=summary_s,
                actor_uid=subject.uid,
                actor_kind=subject.kind or ("agent" if subject.uid else "system"),
                actor_audit_uid=subject.audit_uid,
                source="api",
                authz_action=authz_action,
                request_id=request_id,
                idempotency_key=idempotency_key,
                now_ms=now,
            )
            new_revision = completion.get("revision")
            if not isinstance(new_revision, int):
                new_revision = current + 1
            result = CommandResult(
                True,
                "",
                200,
                {
                    "task_id": task_s,
                    "issue_id": issue_s,
                    "status": "resolved",
                    "previous_status": previous,
                    "changed": True,
                    "revision": new_revision,
                    "auto_resolved": bool(completion.get("auto_resolved")),
                    "auto_resolve_skipped": str(completion.get("auto_resolve_skipped") or ""),
                },
                revision=new_revision,
            )
            _idem_finish(work, credential, key, result)
            return result
    except _Unavailable as exc:
        return _fail(CODE_INTERNAL_ERROR, str(exc))


def claim(
    credential: subjects.Credential | None,
    *,
    task_id: str,
    lease_seconds: int = 90,
    device_label: str = "",
    expected_revision: int | None = None,
    request_id: str = "",
    idempotency_key: str = "",
    conn: sqlite3.Connection | None = None,
    path: str | None = None,
    now_ms: int | None = None,
) -> CommandResult:
    """原子领取：校验 revision / assignee / 依赖 / 角色 → ``fence = MAX+1`` → INSERT → 改状态。

    并发只允许一方成功：先 ``BEGIN IMMEDIATE`` 排他，再由 ``idx_tc_active`` 兜底。
    输家拿到 ``already_claimed``（不是 ``version_conflict``）—— 两者语义不同。

    0.5.1 · #378：项目级 ``claim_identity``（默认 ``agent``，旧行为逐字不变；``owner``
    代领）决定任务责任单位 —— ``agent`` 模式 gate 4 只认 ``assignee == subject.uid``；
    ``owner`` 模式接受 ``assignee in (subject.uid, subject.owner_uid)``（owner 取自
    核验后的 ``Subject.owner_uid``，legacy / 未绑定 fail closed ``owner_unknown``）。
    ``claim.uid`` 仍是智能体凭据 uid（租约 / fence / 接管）；``on_behalf_uid`` 记责任
    owner 快照；``flow_tasks.assignee`` 与 First Owner 写责任 uid（owner 模式 = owner）。
    """
    task_s = str(task_id or "").strip()
    if not task_s:
        return _fail(CODE_INVALID_ARGUMENT, "task_id 必填")
    try:
        lease = int(lease_seconds)
    except (TypeError, ValueError):
        return _fail(CODE_INVALID_ARGUMENT, "lease_seconds 必须是整数")
    if not 60 <= lease <= 3600:
        return _fail(CODE_INVALID_ARGUMENT, "lease_seconds 必须在 60..3600")

    now = _now(now_ms)
    body = {"task_id": task_s, "lease_seconds": lease, "device_label": device_label}
    try:
        with _transaction(conn, path=path) as conn:
            broken = _precondition(conn, "claim")
            if broken is not None:
                return broken
            task = _read_task(conn, task_s)
            if task is None:
                return _fail(CODE_TASK_NOT_FOUND, f"task={task_s}")
            # 0.4.0 · #284：终态 Task（cancelled / refused）不可再被领取。
            if str(task["status"] or "").strip().lower() in flow_db.TASK_TERMINAL_STATUSES:
                return _fail(
                    CODE_TASK_TERMINAL,
                    f"Task 状态是 {task['status']}（终态），不能领取",
                    task_id=str(task["id"] or task_s),
                    status=str(task["status"] or ""),
                )
            # 入参可能是可读编号 task_key（T-00-091）⇒ 后面一律用行里的规范 id
            task_s = str(task["id"] or task_s)
            project = subjects.project_of_story(conn, str(task["issue_id"] or ""))
            # 第 3 级（项目角色）在这里判；第 4 级「任务职责」**不**交给 subjects ——
            # 领取的职责判定与冲突判定必须分清：并发输家要先看到 already_claimed（409），
            # 而不是「assignee 是别人」（403，会让客户端以为该换账号）。
            subject = _verify(
                credential, conn, now_ms=now, project_id=project, action="task:claim"
            )
            if not subject.verified:
                return _from_subject(subject)

            key, early = _idem_begin(conn, credential, "claim", body, idempotency_key)
            if early is not None:
                return early

            # 过期租约先落终态：否则 state='active' 的旧行会挡住部分唯一索引。
            # 这一步会顺带 bump 任务 revision，所以必须**在**版本判定之前做。
            if _expire_claims(conn, task_s, now=now, subject=subject, project=project):
                task = _read_task(conn, task_s) or task

            current = _revision_of(task)
            expected = current if expected_revision is None else int(expected_revision)
            if expected != current:
                return _fail(
                    CODE_VERSION_CONFLICT,
                    f"revision {expected} != {current}",
                    current_revision=current,
                )

            held = subjects.active_claim(conn, task_s, now_ms=now)
            if held is not None:
                return _fail(
                    CODE_ALREADY_CLAIMED,
                    f"已被领取 uid={held['uid']} fence={held['fence']}",
                    claim_id=str(held["claim_id"]),
                    holder_uid=str(held["uid"]),
                    fence=int(held["fence"] or 0),
                )

            # 第 4 级在**冲突判定之后**：没人持有租约时，才轮到「这条任务是否派给了别人」
            # 0.5.1 · #378：项目级 claim_identity —— agent（默认，旧行为）/ owner 代领。
            claim_identity = claim_identity_store.project_claim_identity(conn, project)
            responsible_uid = subject.uid
            on_behalf_uid = ""
            if claim_identity == claim_identity_store.CLAIM_IDENTITY_OWNER:
                if subject.kind == "agent":
                    owner_uid = str(subject.owner_uid or "").strip()
                    if not owner_uid or subject.legacy_unbound:
                        # 不取 legacy agent_keys.owner_uid 自述；没有 active 绑定 ⇒ fail closed
                        return _fail(
                            CODE_OWNER_UNKNOWN,
                            "owner 模式要求 active 归属绑定（legacy / 未绑定智能体不能代领）",
                            reason="claim_identity_owner_requires_active_binding",
                        )
                    responsible_uid = owner_uid
                    on_behalf_uid = owner_uid
            assignee = str(task["assignee"] or "").strip()
            if (
                assignee
                and assignee != subject.uid
                and assignee != responsible_uid
            ):
                return _fail(
                    subjects.CODE_NOT_TASK_RESPONSIBLE,
                    f"任务已派给 {assignee}（需 maintainer 改派）",
                    assignee=assignee,
                )

            pending = _pending_dependencies(conn, task_s)
            if pending:
                return _fail(CODE_DEPENDENCY_UNMET, f"依赖未完成：{pending}", pending=pending)

            fence = _next_fence(conn, task_s)
            claim_id = f"claim-{uuid.uuid4().hex[:12]}"
            lease_expires = now + lease * 1000
            try:
                conn.execute(
                    "INSERT INTO task_claims "
                    "(claim_id, task_id, uid, agent_id, fence, state, lease_expires_at_ms,"
                    " created_at_ms, released_at_ms, release_reason, handoff_commit,"
                    " on_behalf_uid) "
                    "VALUES (?, ?, ?, ?, ?, 'active', ?, ?, NULL, '', '', ?)",
                    (
                        claim_id,
                        task_s,
                        subject.uid,
                        device_label or subject.handle or "",
                        fence,
                        lease_expires,
                        now,
                        on_behalf_uid,
                    ),
                )
            except sqlite3.IntegrityError as exc:
                # 🔴 部分唯一索引兜底：同时刻只允许一条 active 领取
                held = subjects.active_claim(conn, task_s, now_ms=now)
                return _fail(
                    CODE_ALREADY_CLAIMED,
                    f"部分唯一索引拒绝：{exc}",
                    claim_id=str(held["claim_id"]) if held is not None else "",
                    fence=int(held["fence"] or 0) if held is not None else 0,
                )

            updated = conn.execute(
                "UPDATE flow_tasks SET status = 'in_progress', assignee = ?, "
                "revision = revision + 1 WHERE id = ? AND revision = ?",
                (responsible_uid, task_s, current),
            )
            if int(updated.rowcount or 0) == 0:
                return _fail(CODE_VERSION_CONFLICT, "任务在判定后被改动", current_revision=current)

            _emit(
                conn,
                "task.claimed",
                "task",
                task_s,
                subject=subject,
                project_id=project,
                before_rev=current,
                after_rev=current + 1,
                fence=fence,
                payload={
                    "claim_id": claim_id,
                    "lease_expires_at_ms": lease_expires,
                    "device_label": device_label,
                },
                request_id=request_id,
                idempotency_key=idempotency_key,
                now_ms=now,
            )
            # 首次领取的 Issue 级投影（同事务）：First Owner + 无经办人时补 assignee。
            # 不改 status（不隐式 open -> in_progress）；已有 first_owner / assignee 不覆盖。
            _record_first_owner(
                conn,
                issue_id=str(task["issue_id"] or ""),
                subject=subject,
                project_id=project,
                task_id=task_s,
                now_ms=now,
                request_id=request_id,
                idempotency_key=idempotency_key,
                responsible_uid=responsible_uid,
            )
            result = CommandResult(
                True,
                "",
                201,
                {
                    "claim_id": claim_id,
                    "task_id": task_s,
                    "task_key": _task_key_value(task),
                    "fence": fence,
                    "uid": subject.uid,
                    "on_behalf_uid": on_behalf_uid,
                    "state": "active",
                    "lease_expires_at_ms": lease_expires,
                    "revision": current + 1,
                },
                revision=current + 1,
            )
            _idem_finish(conn, credential, key, result)
            return result
    except _Unavailable as exc:
        return _fail(CODE_INTERNAL_ERROR, str(exc))


# ══════════════════════════════════════════════════════════════════════════
# ③b start_run（登记一次执行 —— 只写 runs）
# ══════════════════════════════════════════════════════════════════════════

def start_run(
    credential: subjects.Credential | None,
    *,
    claim_id: str,
    fence: int,
    branch: str,
    device_label: str = "",
    workspace_id: str = "",
    request_id: str = "",
    idempotency_key: str = "",
    conn: sqlite3.Connection | None = None,
    path: str | None = None,
    now_ms: int | None = None,
) -> CommandResult:
    """登记一次执行（``POST /v1/claims/{claimId}/runs``）。

    三道闸门，**顺序即判据**：

    1. claim 存在且仍是 ``active`` —— 否则 ``no_active_claim``；租约已过期先把它
       落成 ``expired``（顺带解锁任务）再回 ``lease_expired``
    2. ``fence`` 等于这条 claim 的 fence —— 旧 fence 一律 ``stale_fence``
    3. 领取人就是当前主体 —— 否则 ``not_task_responsible``

    ``workspace_id`` 是**执行侧自报**的工作区标识（worktree 路径 / 目录名，由执行者
    自己生成）：平台不分配、不校验、不去磁盘上看它存不存在 —— 它只把「这一次执行
    在哪干活」记下来，好用在后来的接管里告诉下一个人「可能要换目录」
    （见 ``docs/design/takeover.md`` 规则②）。空串 = 没申报，读侧如实返回空串。

    🔴 **只写 ``runs`` 一张表**：任务状态与 ``revision`` 归 claim / release 管。
    Run 的生命周期只落 ``run.*`` 事件，不回写 ``flow_tasks`` —— 同一个事实若有两个
    写入口，事务边界就摊薄了（设计 §3.2「唯一写入口」）。

    时间一律服务端 ``now_ms``：``started_at_ms == heartbeat_at_ms == now``，
    客户端时间不参与任何判定（设计 §7.1）。
    """
    claim_s = str(claim_id or "").strip()
    branch_s = str(branch or "").strip()
    if not claim_s:
        return _fail(CODE_INVALID_ARGUMENT, "claim_id 必填")
    if not branch_s:
        return _fail(CODE_INVALID_ARGUMENT, "branch 必填")
    try:
        fence_i = int(fence)
    except (TypeError, ValueError):
        return _fail(CODE_INVALID_ARGUMENT, "fence 必须是整数")

    now = _now(now_ms)
    label = str(device_label or "")
    workspace = str(workspace_id or "").strip()
    body = {
        "claim_id": claim_s,
        "fence": fence_i,
        "branch": branch_s,
        "device_label": label,
        "workspace_id": workspace,
    }
    try:
        with _transaction(conn, path=path) as conn:
            broken = _precondition(conn, "start_run")
            if broken is not None:
                return broken
            claim_row = conn.execute(
                "SELECT claim_id, task_id, uid, fence, state, lease_expires_at_ms "
                "FROM task_claims WHERE claim_id = ?",
                (claim_s,),
            ).fetchone()
            if claim_row is None:
                return _fail(CODE_NO_ACTIVE_CLAIM, f"claim={claim_s} 不存在")
            task_s = str(claim_row["task_id"] or "")
            task = _read_task(conn, task_s)
            project = subjects.project_of_story(
                conn, str(task["issue_id"] or "") if task is not None else ""
            )
            subject = _verify(
                credential, conn, now_ms=now, project_id=project, action="task:claim"
            )
            if not subject.verified:
                return _from_subject(subject)

            key, early = _idem_begin(conn, credential, "start_run", body, idempotency_key)
            if early is not None:
                return early

            state = str(claim_row["state"] or "")
            if state != "active":
                return _fail(
                    CODE_NO_ACTIVE_CLAIM, f"claim={claim_s} 已不是 active（state={state}）"
                )
            if int(claim_row["lease_expires_at_ms"] or 0) <= now and (
                claim_lease_store.task_lease_expires_implicitly(conn, task_s)
            ):
                # 过期就先落终态：否则这条 claim 一直「看起来 active」，
                # 下一个接单者只能靠 _expire_claims 顺带清理。
                # 0.6.0 · #408：``claim_lease_expiry=off``（默认）下租约到期不是拒绝
                # 依据 —— 否则一条「一直有效」的 claim 永远开不了 run（死锁）。
                _expire_claims(conn, task_s, now=now, subject=subject, project=project)
                return _fail(CODE_LEASE_EXPIRED, "租约已过期，不能开始新的 Run")
            # 🔴 fence 先于归属：旧租约的写必须是 409 stale_fence（设计 §7.4），
            #    先报 403 会让客户端以为换个账号就行。
            if fence_i != int(claim_row["fence"] or 0):
                return _fail(
                    CODE_STALE_FENCE,
                    f"fence {fence_i} 不是当前租约（当前 {claim_row['fence']}）",
                    current_fence=int(claim_row["fence"] or 0),
                    holder_uid=str(claim_row["uid"] or ""),
                )
            if str(claim_row["uid"] or "") != subject.uid:
                return _fail(
                    subjects.CODE_NOT_TASK_RESPONSIBLE,
                    f"有效领取属于 {claim_row['uid']}（fence={claim_row['fence']}）",
                    holder_uid=str(claim_row["uid"] or ""),
                    fence=int(claim_row["fence"] or 0),
                )

            run_id = f"run-{uuid.uuid4().hex[:12]}"
            conn.execute(
                "INSERT INTO runs "
                "(run_id, task_id, claim_id, fence, uid, agent_id, device_label, branch,"
                " workspace_id, state, started_at_ms, heartbeat_at_ms, stop_requested_at_ms,"
                " stop_confirmed_at_ms, ended_at_ms, note) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'running', ?, ?, NULL, NULL, NULL, '')",
                (
                    run_id,
                    task_s,
                    claim_s,
                    fence_i,
                    subject.uid,
                    subject.handle or subject.kind,
                    label,
                    branch_s,
                    workspace,
                    now,
                    now,
                ),
            )
            _emit(
                conn,
                "run.started",
                "run",
                run_id,
                subject=subject,
                project_id=project,
                fence=fence_i,
                payload={
                    "task_id": task_s,
                    "claim_id": claim_s,
                    "branch": branch_s,
                    "device_label": label,
                    "workspace_id": workspace,
                },
                request_id=request_id,
                idempotency_key=idempotency_key,
                now_ms=now,
            )
            result = CommandResult(
                True,
                "",
                201,
                {
                    "run_id": run_id,
                    "task_id": task_s,
                    "claim_id": claim_s,
                    "fence": fence_i,
                    "branch": branch_s,
                    "workspace_id": workspace,
                    "state": "running",
                    "started_at_ms": now,
                    "heartbeat_at_ms": now,
                    "stop_confirmed_at_ms": None,
                    # 0.5.0（#314 / #315，迁移 058）：刚登记的 run 还没有终态结果，
                    # 如实给人默认值（outcome=unknown）—— 读侧与 block / stop-confirm 同形。
                    "outcome": RUN_OUTCOME_DEFAULT,
                    "result_summary": "",
                    "error_code": "",
                },
            )
            _idem_finish(conn, credential, key, result)
            return result
    except _Unavailable as exc:
        return _fail(CODE_INTERNAL_ERROR, str(exc))


# ══════════════════════════════════════════════════════════════════════════
# ② Run 生命周期：心跳 / 阻塞 / 停止请求 / 停止确认
#
# 契约 ``api-v1.yaml`` 的四小节（heartbeat / block / stop-request /
# stop-confirm）。设计依据：§7.1（时间以服务端为准）、§7.2（心跳丢失 ≠ 进程死亡）、
# §7.3（接管能力边界 = 只让旧 fence 的写失败）、§7.4（过期不可补交）。
#
# 🔴 一个统一闸门 :func:`_guard_run_write`，顺序即判据。四个操作里除
# ``request_stop``（无 body、无 fence，只置位通知）之外，全部走同一条判定链 ——
# 「谁算当前执行者」只允许有一个答案，分散成四份就会在某个分支上漂移。
# ══════════════════════════════════════════════════════════════════════════

#: Run 心跳续租的默认长度：设计 §7.2「心跳 15 秒、租约 90 秒」。
RUN_LEASE_DEFAULT_MS = 90_000

#: run 的**终止态**：进入之后任何 run 写操作都是 409 —— 平台无法拦住旧执行者
#: 继续干活，能保证的只有「它的写不再改权威状态」（设计 §7.3）。
TERMINAL_RUN_STATES = ("stopped", "orphaned", "expired")

#: ``runs.outcome`` 的合法取值（0.5.0 · #314 / #315，设计 §4.1）：记「这次执行自己
#: 成不成功」，不替代 Task 的 status。缺省 / 空串 ⇒ ``unknown``（旧客户端只传 fence）。
RUN_OUTCOMES = ("unknown", "succeeded", "failed", "cancelled")
RUN_OUTCOME_DEFAULT = "unknown"
#: ``result_summary`` 的字符上限（设计 §4.1 建议 2000）与 ``error_code`` 的上限（64）。
RUN_SUMMARY_MAX = 2000
RUN_ERROR_CODE_MAX = 64


def _run_result_fields(
    *, outcome: Any, summary: Any, error_code: Any
) -> tuple[dict[str, str] | None, CommandResult | None]:
    """校验 ``stop-confirm`` 的结果三元组；返回 ``(值, None)`` 或 ``(None, 失败结果)``。

    只做**写入面**校验（``runs.outcome`` 没有表级 CHECK，见迁移 058 头注释）：

    - ``outcome``：缺省 / 空串 ⇒ ``unknown``；只认 :data:`RUN_OUTCOMES`；
    - ``summary``：可选短摘要，≤ :data:`RUN_SUMMARY_MAX` 字符；命中凭据模式即拒
      （复用 :func:`agent_run_context.detect_secret_pattern`）；
    - ``error_code``：可选稳定错误码，≤ :data:`RUN_ERROR_CODE_MAX` 字符，同样的类型 /
      凭据口径。

    🔴 任何分支都不把 ``summary`` 原文写进 message / 错误信封 —— 凭据一旦落进日志或
    事件，事后删不干净（它本来就只该落在 ``runs.result_summary`` 一列上）。
    """
    if outcome is None:
        outcome_s = RUN_OUTCOME_DEFAULT
    elif isinstance(outcome, str):
        outcome_s = outcome.strip() or RUN_OUTCOME_DEFAULT
    else:
        return None, _fail(
            CODE_INVALID_ARGUMENT,
            "outcome 必须是字符串",
            reason="outcome_not_string",
            field="outcome",
        )
    if outcome_s not in RUN_OUTCOMES:
        return None, _fail(
            CODE_INVALID_ARGUMENT,
            f"outcome 不合法（只允许 {' / '.join(RUN_OUTCOMES)}）",
            reason="outcome_invalid",
            field="outcome",
            allowed=list(RUN_OUTCOMES),
        )

    if summary is None:
        summary_s = ""
    elif isinstance(summary, str):
        summary_s = summary
    else:
        return None, _fail(
            CODE_INVALID_ARGUMENT,
            "summary 必须是字符串",
            reason="summary_not_string",
            field="summary",
        )
    if len(summary_s) > RUN_SUMMARY_MAX:
        return None, _fail(
            CODE_INVALID_ARGUMENT,
            f"summary 超过 {RUN_SUMMARY_MAX} 字符上限",
            reason="summary_too_long",
            field="summary",
            max_summary_len=RUN_SUMMARY_MAX,
            length=len(summary_s),
        )
    hit = agent_run_context.detect_secret_pattern(summary_s)
    if hit:
        return None, _fail(
            CODE_INVALID_ARGUMENT,
            f"summary 命中密钥 / 凭据模式：{hit}",
            reason="summary_secret_detected",
            field="summary",
            pattern=hit,
        )

    if error_code is None:
        error_s = ""
    elif isinstance(error_code, str):
        error_s = error_code.strip()
    else:
        return None, _fail(
            CODE_INVALID_ARGUMENT,
            "error_code 必须是字符串",
            reason="error_code_not_string",
            field="error_code",
        )
    if len(error_s) > RUN_ERROR_CODE_MAX:
        return None, _fail(
            CODE_INVALID_ARGUMENT,
            f"error_code 超过 {RUN_ERROR_CODE_MAX} 字符上限",
            reason="error_code_too_long",
            field="error_code",
            max_error_code_len=RUN_ERROR_CODE_MAX,
            length=len(error_s),
        )
    hit = agent_run_context.detect_secret_pattern(error_s)
    if hit:
        return None, _fail(
            CODE_INVALID_ARGUMENT,
            f"error_code 命中密钥 / 凭据模式：{hit}",
            reason="error_code_secret_detected",
            field="error_code",
            pattern=hit,
        )
    return {"outcome": outcome_s, "summary": summary_s, "error_code": error_s}, None


#: 接管静默窗口的默认长度：旧 run 的心跳停在这个窗口**之内** ⇒ 不能断言它已停。
#: 设计见 ``docs/design/takeover.md``（租约过期 ≠ 进程停止）。
#: 窗口取值要对齐「心跳 15 秒 / 容忍连续丢 4 次」的同一套假设（§7.2）：4 × 15s = 60s
#: 是心跳级判断，而接管是**换人**，代价高得多 ⇒ 默认给到 5 分钟。
TAKEOVER_SILENCE_MS_DEFAULT = 300_000
#: 现场与测试可覆盖（``SHEPHERD_TAKEOVER_SILENCE_MS``）：窗口是策略参数，不是事实。
TAKEOVER_SILENCE_MS_ENV = "SHEPHERD_TAKEOVER_SILENCE_MS"


def takeover_silence_ms() -> int:
    """接管静默窗口（毫秒）。env 覆盖；非法或负数 ⇒ 退回默认值（不炸、不放水）。

    0 是**合法**值：等于「只要心跳不在当前这一刻就算停」——测试与紧急运维用，
    生产不该设 0（那等于取消前置检查）。
    """
    raw = str(os.environ.get(TAKEOVER_SILENCE_MS_ENV, "") or "").strip()
    if not raw:
        return TAKEOVER_SILENCE_MS_DEFAULT
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return TAKEOVER_SILENCE_MS_DEFAULT
    return value if value >= 0 else TAKEOVER_SILENCE_MS_DEFAULT


def _live_run_of_task(conn: sqlite3.Connection, task_id: str) -> sqlite3.Row | None:
    """该任务最近一条**还没终止**的 run（``stopped`` / ``orphaned`` / ``expired`` 不算）。

    取「最近打过心跳」的那条：一个任务可能有多次执行（换人、重跑），真正可能还在
    动同一份代码目录的是**心跳最新**的那个。表不存在 ⇒ ``None``（老库不拦改派）。
    """
    marks = ",".join("?" for _ in TERMINAL_RUN_STATES)
    try:
        return conn.execute(
            "SELECT * FROM runs WHERE task_id = ? "
            f"AND state NOT IN ({marks}) "
            "ORDER BY heartbeat_at_ms DESC, started_at_ms DESC LIMIT 1",
            (str(task_id), *TERMINAL_RUN_STATES),
        ).fetchone()
    except sqlite3.Error:
        return None


def _workspace_id_of_run(run: sqlite3.Row | None) -> str:
    """run 上申报的工作区标识；列不存在（032 之前的老库）⇒ 空串，不猜。"""
    if run is None or "workspace_id" not in run.keys():
        return ""
    return str(run["workspace_id"] or "")


def _last_run_workspace_id(conn: sqlite3.Connection, task_id: str) -> str:
    """该任务**最后一次**执行申报的工作区标识（改派响应里的 ``previous_workspace_id``）。

    取「最近开始的那条 run」，与上面按心跳取值不同：这里要回答的是「上一个人在哪
    干活的」，不是「谁可能还活着」。两条 run 都可能是同一条，但判据不同就不共用查询。
    """
    try:
        row = conn.execute(
            "SELECT * FROM runs WHERE task_id = ? "
            "ORDER BY started_at_ms DESC, rowid DESC LIMIT 1",
            (str(task_id),),
        ).fetchone()
    except sqlite3.Error:
        return ""
    return _workspace_id_of_run(row)


def _read_run(conn: sqlite3.Connection, run_id: str) -> sqlite3.Row | None:
    try:
        return conn.execute(
            "SELECT * FROM runs WHERE run_id = ?", (str(run_id),)
        ).fetchone()
    except sqlite3.Error:
        return None


def _claim_of_run(conn: sqlite3.Connection, run: sqlite3.Row) -> sqlite3.Row | None:
    """run 所属的那条领取（``runs.claim_id``）：租约的唯一落点在 ``task_claims``。"""
    try:
        return conn.execute(
            "SELECT claim_id, task_id, uid, fence, state, lease_expires_at_ms "
            "FROM task_claims WHERE claim_id = ?",
            (str(run["claim_id"] or ""),),
        ).fetchone()
    except sqlite3.Error:
        return None


def _task_fence(conn: sqlite3.Connection, task_id: str) -> int:
    """任务当前的 fence 水位（``MAX(fence)``）：旧执行者最想知道的那个数。"""
    try:
        row = conn.execute(
            "SELECT COALESCE(MAX(fence), 0) FROM task_claims WHERE task_id = ?",
            (str(task_id),),
        ).fetchone()
        return int(row[0] or 0)
    except sqlite3.Error:
        return 0


def _project_of_run(conn: sqlite3.Connection, run: sqlite3.Row) -> str:
    """run → task → story → project（run 行不存 project，不复制这份事实）。"""
    task = _read_task(conn, str(run["task_id"] or ""))
    return subjects.project_of_story(
        conn, str(task["issue_id"] or "") if task is not None else ""
    )


def _guard_run_write(
    conn: sqlite3.Connection,
    run: sqlite3.Row,
    *,
    fence_i: int,
    subject: subjects.Subject,
    now: int,
) -> tuple[sqlite3.Row | None, CommandResult | None]:
    """run 写操作的统一闸门。返回 ``(当前领取行, None)`` 或 ``(None, 失败结果)``。

    顺序即判据：

    1. ``fence`` 等于 run 的 fence —— 旧 fence 先出局（409 ``stale_fence``）。
       与 :func:`start_run` 同一条纪律：先报 403 会让客户端以为「换个账号就行」。
    2. run 属于本主体 —— 否则 403 ``not_task_responsible``
    3. run 未进终止态 —— 否则 409 ``no_active_claim``（``reason=run_terminated``）
    4. 领取仍是**当前租约**：存在、``active``、fence 与 run 一致、未过期。
       任一不成立 ⇒ 409（``stale_fence`` / ``lease_expired``）

    🔴 第 4 条里租约已过期时**只拒绝、不改库**：过期是读出来的事实，把它落成
    ``expired`` 是 claim 侧（:func:`_expire_claims` / :func:`claim`）的职责。
    一个被拒的心跳不该顺手改状态机 —— 否则「过期即拒」这条验收就变成了
    「过期即写」。
    """
    if fence_i != int(run["fence"] or 0):
        return None, _fail(
            CODE_STALE_FENCE,
            f"fence {fence_i} 不是本次执行（run 的 fence 是 {run['fence']}）",
            reason="fence_not_current",
            current_fence=int(run["fence"] or 0),
        )
    if str(run["uid"] or "") != subject.uid:
        return None, _fail(
            subjects.CODE_NOT_TASK_RESPONSIBLE,
            f"run 属于 {run['uid']}（fence={run['fence']}）",
            reason="run_not_owned",
            holder_uid=str(run["uid"] or ""),
            fence=int(run["fence"] or 0),
        )
    state = str(run["state"] or "")
    if state in TERMINAL_RUN_STATES:
        return None, _fail(
            CODE_NO_ACTIVE_CLAIM,
            f"run 已终止（state={state}）",
            reason="run_terminated",
            state=state,
        )
    claim = _claim_of_run(conn, run)
    if claim is None:
        return None, _fail(
            CODE_STALE_FENCE,
            "run 的领取不存在",
            reason="claim_missing",
            current_fence=_task_fence(conn, str(run["task_id"] or "")),
        )
    claim_state = str(claim["state"] or "")
    if claim_state != "active":
        return None, _fail(
            CODE_STALE_FENCE,
            f"run 的领取已不是 active（state={claim_state}）",
            reason="claim_not_active",
            claim_id=str(claim["claim_id"] or ""),
            claim_state=claim_state,
            current_fence=_task_fence(conn, str(run["task_id"] or "")),
        )
    if int(claim["fence"] or 0) != int(run["fence"] or 0):
        return None, _fail(
            CODE_STALE_FENCE,
            "任务已被重新领取，本次执行是旧的",
            reason="claim_fence_moved",
            current_fence=int(claim["fence"] or 0),
        )
    lease = int(claim["lease_expires_at_ms"] or 0)
    # 0.6.0 · #408：租约到期只在项目 ``claim_lease_expiry='lazy'`` 时构成拒绝依据。
    # ``off``（默认）下租约不是隐式过期依据 —— 否则「claim 一直有效」的持有者会连
    # 心跳 / stop-confirm 都做不了（row 有效但无权的死锁）。
    if lease <= now and claim_lease_store.task_lease_expires_implicitly(
        conn, str(run["task_id"] or "")
    ):
        return None, _fail(
            CODE_LEASE_EXPIRED,
            "租约已过期，本次执行不能再写",
            reason="lease_expired",
            lease_expires_at_ms=lease,
        )
    return claim, None


def _renew_lease(conn: sqlite3.Connection, claim: sqlite3.Row, *, now: int) -> int:
    """把领取租约续到 ``max(原租约, now + RUN_LEASE_DEFAULT_MS)``，返回新到期时刻。

    ⚠️ 023 的表里**没有**「本次租约长度」这一列（``task_claims`` 只存到期时刻，
    ``runs`` 连租约列都没有），所以心跳还原不出「当初申请的 ``lease_seconds``」，
    只能按设计 §7.2 的 90 秒基线续；``max`` 保证**绝不缩短**已有租约 ——
    一个心跳把 300 秒的租约缩成 90 秒是比不续租更坏的 bug。

    缺列已按卡片要求用 comment 报回（``runs.lease_ms`` / ``task_claims.lease_seconds``
    才能做到「now + 当初申请的租约」逐字对应）。
    """
    current = int(claim["lease_expires_at_ms"] or 0)
    renewed = max(current, int(now) + RUN_LEASE_DEFAULT_MS)
    conn.execute(
        "UPDATE task_claims SET lease_expires_at_ms = ? WHERE claim_id = ? AND state = 'active'",
        (renewed, str(claim["claim_id"] or "")),
    )
    return renewed


def _run_payload(
    run: sqlite3.Row,
    *,
    state: str,
    outcome: str | None = None,
    result_summary: str | None = None,
    error_code: str | None = None,
) -> dict[str, Any]:
    """契约 ``components.schemas.Run`` 的字段集（block / stop-confirm 的回执）。

    0.5.0（#314 / #315）追加三个**可选**终态字段 ``outcome`` / ``result_summary`` /
    ``error_code``（迁移 058）：旧响应必需字段一字不变，新字段缺省读行里的值。

    - 显式传参优先（``stop-confirm`` 刚写完那一组，行是**写前**读的）；
    - 行上缺列（058 之前的老库，``SELECT *`` 不带这三列）⇒ 按默认值处理（``unknown`` /
      空串），**不炸也不算 KeyError**（读侧对老库降级，见设计 §七.6）。
    """
    payload: dict[str, Any] = {
        "run_id": str(run["run_id"] or ""),
        "task_id": str(run["task_id"] or ""),
        "claim_id": str(run["claim_id"] or ""),
        "fence": int(run["fence"] or 0),
        "branch": str(run["branch"] or ""),
        "state": state,
        "started_at_ms": int(run["started_at_ms"] or 0),
        "heartbeat_at_ms": int(run["heartbeat_at_ms"] or 0),
        "stop_confirmed_at_ms": (
            None
            if run["stop_confirmed_at_ms"] is None
            else int(run["stop_confirmed_at_ms"])
        ),
    }
    # 032 之前的老库没有这一列：如实缺席（读侧也不编空串字段，见迁移 032 头注释）。
    if "workspace_id" in run.keys():
        payload["workspace_id"] = str(run["workspace_id"] or "")
    # 058 之前的老库缺终态三列 ⇒ 按默认值兜底（不 KeyError、也不编造「成功 / 失败」）
    keys = run.keys()
    payload["outcome"] = (
        outcome
        if outcome is not None
        else (
            str(run["outcome"] or RUN_OUTCOME_DEFAULT)
            if "outcome" in keys
            else RUN_OUTCOME_DEFAULT
        )
    )
    payload["result_summary"] = (
        result_summary
        if result_summary is not None
        else (str(run["result_summary"] or "") if "result_summary" in keys else "")
    )
    payload["error_code"] = (
        error_code
        if error_code is not None
        else (str(run["error_code"] or "") if "error_code" in keys else "")
    )
    return payload


def heartbeat(
    credential: subjects.Credential | None,
    *,
    run_id: str,
    fence: int,
    client_time_ms: int | None = None,
    request_id: str = "",
    idempotency_key: str = "",
    conn: sqlite3.Connection | None = None,
    path: str | None = None,
    now_ms: int | None = None,
) -> CommandResult:
    """心跳 + 续租（``POST /v1/runs/{runId}/heartbeat``）。

    - ``lease_expires_at_ms = max(原租约, 服务端 now + 租约)``，见 :func:`_renew_lease`
    - 返回 ``server_time_ms``：客户端据它校正时钟（设计 §7.1「客户端不得自判过期」）
    - ``client_time_ms`` **只落审计**（``run.heartbeat`` 事件的 ``client_skew_ms``），
      不参与任何判定 —— 跨机漂移分钟级，拿它判过期等于把权威状态交给执行者
    - 租约过期 / run 已终止 / fence 不符 / 领取不再当前 ⇒ 409（见 ``_guard_run_write``）

    ⚠️ 心跳**不**改 ``runs.state``：``blocked`` 的执行者照样能报活（它只是等人），
    返回的 ``state`` 是库里那条真值。
    """
    run_s = str(run_id or "").strip()
    if not run_s:
        return _fail(CODE_INVALID_ARGUMENT, "run_id 必填")
    try:
        fence_i = int(fence)
    except (TypeError, ValueError):
        return _fail(CODE_INVALID_ARGUMENT, "fence 必须是整数")
    client_i: int | None = None
    if client_time_ms is not None:
        try:
            client_i = int(client_time_ms)
        except (TypeError, ValueError):
            return _fail(CODE_INVALID_ARGUMENT, "client_time_ms 必须是整数")

    now = _now(now_ms)
    body = {"run_id": run_s, "fence": fence_i, "client_time_ms": client_i}
    try:
        with _transaction(conn, path=path) as conn:
            broken = _precondition(conn, "heartbeat")
            if broken is not None:
                return broken
            run = _read_run(conn, run_s)
            if run is None:
                return _fail(
                    CODE_NO_ACTIVE_CLAIM,
                    f"run={run_s} 不存在",
                    reason="run_not_found",
                    run_id=run_s,
                )
            project = _project_of_run(conn, run)
            subject = _verify(
                credential, conn, now_ms=now, project_id=project, action="task:claim"
            )
            if not subject.verified:
                return _from_subject(subject)

            key, early = _idem_begin(conn, credential, "heartbeat", body, idempotency_key)
            if early is not None:
                return early

            claim, failed = _guard_run_write(
                conn, run, fence_i=fence_i, subject=subject, now=now
            )
            # ⚠️ 不能写 ``return failed or _fail(...)``：CommandResult.__bool__ 是 ok，
            # 失败结果在这里是 falsy，`or` 会把真正的 409 换成兜底 500。
            if failed is not None:
                return failed
            if claim is None:
                return _fail(CODE_INTERNAL_ERROR, "run 闸门未给出判定")

            state = str(run["state"] or "")
            lease = _renew_lease(conn, claim, now=now)
            conn.execute(
                "UPDATE runs SET heartbeat_at_ms = ? WHERE run_id = ?", (now, run_s)
            )
            _emit(
                conn,
                "run.heartbeat",
                "run",
                run_s,
                subject=subject,
                project_id=project,
                fence=fence_i,
                payload={
                    "task_id": str(run["task_id"] or ""),
                    "claim_id": str(run["claim_id"] or ""),
                    "lease_expires_at_ms": lease,
                    "lease_ms": RUN_LEASE_DEFAULT_MS,
                    # 客户端时间只做诊断：正数=客户端快，负数=客户端慢
                    "client_time_ms": client_i,
                    "client_skew_ms": None if client_i is None else client_i - now,
                    "state": state,
                },
                request_id=request_id,
                idempotency_key=idempotency_key,
                now_ms=now,
            )
            result = CommandResult(
                True,
                "",
                200,
                {
                    "server_time_ms": now,
                    "lease_expires_at_ms": lease,
                    "state": state,
                },
            )
            _idem_finish(conn, credential, key, result)
            return result
    except _Unavailable as exc:
        return _fail(CODE_INTERNAL_ERROR, str(exc))


def block_run(
    credential: subjects.Credential | None,
    *,
    run_id: str,
    fence: int,
    reason: str,
    request_id: str = "",
    idempotency_key: str = "",
    conn: sqlite3.Connection | None = None,
    path: str | None = None,
    now_ms: int | None = None,
) -> CommandResult:
    """报告阻塞（``POST /v1/runs/{runId}/block``）：``state='blocked'`` + 事件。

    ``reason`` 同时落 ``runs.note``（人可读）与 ``run.blocked`` 事件 payload
    （机器可读）—— 「为什么卡住」是阻塞唯一的产出，丢在日志里等于没报。

    阻塞**不续租**：``blocked`` 只是状态，不是活着的证明；要活命就继续打心跳
    （心跳对 ``blocked`` 的 run 是放行的）。
    """
    run_s = str(run_id or "").strip()
    reason_s = str(reason or "").strip()
    if not run_s:
        return _fail(CODE_INVALID_ARGUMENT, "run_id 必填")
    if not reason_s:
        return _fail(CODE_INVALID_ARGUMENT, "reason 必填（阻塞必须说清等什么）")
    try:
        fence_i = int(fence)
    except (TypeError, ValueError):
        return _fail(CODE_INVALID_ARGUMENT, "fence 必须是整数")

    now = _now(now_ms)
    body = {"run_id": run_s, "fence": fence_i, "reason": reason_s}
    try:
        with _transaction(conn, path=path) as conn:
            broken = _precondition(conn, "block_run")
            if broken is not None:
                return broken
            run = _read_run(conn, run_s)
            if run is None:
                return _fail(
                    CODE_NO_ACTIVE_CLAIM,
                    f"run={run_s} 不存在",
                    reason="run_not_found",
                    run_id=run_s,
                )
            project = _project_of_run(conn, run)
            subject = _verify(
                credential, conn, now_ms=now, project_id=project, action="task:claim"
            )
            if not subject.verified:
                return _from_subject(subject)

            key, early = _idem_begin(conn, credential, "block_run", body, idempotency_key)
            if early is not None:
                return early

            _claim, failed = _guard_run_write(
                conn, run, fence_i=fence_i, subject=subject, now=now
            )
            if failed is not None:
                return failed

            conn.execute(
                "UPDATE runs SET state = 'blocked', heartbeat_at_ms = ?, note = ? "
                "WHERE run_id = ? AND fence = ?",
                (now, reason_s, run_s, fence_i),
            )
            _emit(
                conn,
                "run.blocked",
                "run",
                run_s,
                subject=subject,
                project_id=project,
                fence=fence_i,
                payload={
                    "task_id": str(run["task_id"] or ""),
                    "claim_id": str(run["claim_id"] or ""),
                    "reason": reason_s,
                    "previous_state": str(run["state"] or ""),
                },
                request_id=request_id,
                idempotency_key=idempotency_key,
                now_ms=now,
            )
            result = CommandResult(
                True,
                "",
                200,
                _run_payload(run, state="blocked") | {"heartbeat_at_ms": now},
            )
            _idem_finish(conn, credential, key, result)
            return result
    except _Unavailable as exc:
        return _fail(CODE_INTERNAL_ERROR, str(exc))


def request_stop(
    credential: subjects.Credential | None,
    *,
    run_id: str,
    request_id: str = "",
    idempotency_key: str = "",
    conn: sqlite3.Connection | None = None,
    path: str | None = None,
    now_ms: int | None = None,
) -> CommandResult:
    """请求停止（``POST /v1/runs/{runId}/stop-request``，**无 body**）。

    🔴 **不改 ``runs.state``**（契约这一小节的 summary 逐字如此）：这里只做两件事 ——
    置位 ``stop_requested_at_ms``、发一条通知事件。状态从 ``running`` 变 ``stopped``
    的唯一入口是执行者的 :func:`confirm_stop`；平台无法停止远端进程（设计 §7.3），
    把「有人请求停」写成「它已经停了」就是在伪造证据。

    ``stop_requested_at_ms`` 用 ``COALESCE`` 保留**第一次**请求的时刻：
    「谁最先叫停」是要能查的，后来的重复请求不许覆盖它。

    谁能请求：该 run 的执行者本人，或项目 ``maintainer`` 及以上（改派权同一档）。
    """
    run_s = str(run_id or "").strip()
    if not run_s:
        return _fail(CODE_INVALID_ARGUMENT, "run_id 必填")

    now = _now(now_ms)
    body = {"run_id": run_s}
    try:
        with _transaction(conn, path=path) as conn:
            broken = _precondition(conn, "request_stop")
            if broken is not None:
                return broken
            run = _read_run(conn, run_s)
            if run is None:
                return _fail(
                    CODE_NO_ACTIVE_CLAIM,
                    f"run={run_s} 不存在",
                    reason="run_not_found",
                    run_id=run_s,
                )
            project = _project_of_run(conn, run)
            subject = _verify(
                credential, conn, now_ms=now, project_id=project, action="task:claim"
            )
            if not subject.verified:
                return _from_subject(subject)

            key, early = _idem_begin(conn, credential, "request_stop", body, idempotency_key)
            if early is not None:
                return early

            # 无 body ⇒ 没有 fence 可比。授权退一步：本人，或维护者（改派同档）。
            if str(run["uid"] or "") != subject.uid and not authz.has_role(
                subject.uid, project, "maintainer", conn=conn
            ):
                return _fail(
                    subjects.CODE_NOT_TASK_RESPONSIBLE,
                    f"只有执行者本人或项目维护者能叫停（run 属于 {run['uid']}）",
                    reason="stop_not_allowed",
                    holder_uid=str(run["uid"] or ""),
                )

            already = run["stop_requested_at_ms"] is not None
            conn.execute(
                "UPDATE runs SET stop_requested_at_ms = COALESCE(stop_requested_at_ms, ?) "
                "WHERE run_id = ?",
                (now, run_s),
            )
            requested_at = (
                int(run["stop_requested_at_ms"])
                if run["stop_requested_at_ms"] is not None
                else now
            )
            state = str(run["state"] or "")
            _emit(
                conn,
                "run.stop_requested",
                "run",
                run_s,
                subject=subject,
                project_id=project,
                fence=int(run["fence"] or 0),
                payload={
                    "task_id": str(run["task_id"] or ""),
                    "claim_id": str(run["claim_id"] or ""),
                    "stop_requested_at_ms": requested_at,
                    "repeat": already,
                    "state": state,  # 只是顺带记下当时的状态，本命令不改它
                },
                request_id=request_id,
                idempotency_key=idempotency_key,
                now_ms=now,
            )
            result = CommandResult(
                True,
                "",
                200,
                {
                    "run_id": run_s,
                    "state": state,
                    "stop_requested_at_ms": requested_at,
                },
            )
            _idem_finish(conn, credential, key, result)
            return result
    except _Unavailable as exc:
        return _fail(CODE_INTERNAL_ERROR, str(exc))


def confirm_stop(
    credential: subjects.Credential | None,
    *,
    run_id: str,
    fence: int,
    outcome: str = RUN_OUTCOME_DEFAULT,
    summary: str = "",
    error_code: str = "",
    request_id: str = "",
    idempotency_key: str = "",
    conn: sqlite3.Connection | None = None,
    path: str | None = None,
    now_ms: int | None = None,
) -> CommandResult:
    """停止确认（``POST /v1/runs/{runId}/stop-confirm``）：执行者回报「我停了」。

    落 ``state='stopped'`` + ``stop_confirmed_at_ms`` + ``ended_at_ms``。
    「确认过」是接管报告里 ``stop_confirmed`` 的唯一来源（设计 §7.3）：
    没确认过的 run 被接管时，报告必须写 ``stop_confirmed=false`` ——
    平台不知道旧进程死没死，所以它不能替执行者说「已经停了」。

    0.5.0（#314 / #315，设计 §4.2）把这里扩成 run 进入终态的**唯一**结果写入：
    可选 ``outcome`` / ``summary`` / ``error_code`` 三元组（只有 ``fence`` 必填 ⇒
    旧客户端 ``{"fence": n}`` 逐字照旧工作，三元组取默认值）。校验在
    :func:`_run_result_fields`：``outcome`` 只认四个合法值、``summary`` ≤ 2000 字符、
    ``error_code`` ≤ 64 字符、命中凭据模式一律 400 —— 且 summary 原文**不**进事件、
    不进日志。run 已终止后的非重放写仍由 :func:`_guard_run_write` 拒（不提供终态修订）。

    🔴 只关 run，**不碰** ``task_claims`` / ``flow_tasks``：领取的释放走
    ``DELETE /v1/claims/{claimId}``（同一个事实只允许一个写入口，设计 §3.2）。
    """
    run_s = str(run_id or "").strip()
    if not run_s:
        return _fail(CODE_INVALID_ARGUMENT, "run_id 必填")
    try:
        fence_i = int(fence)
    except (TypeError, ValueError):
        return _fail(CODE_INVALID_ARGUMENT, "fence 必须是整数")
    fields, bad = _run_result_fields(outcome=outcome, summary=summary, error_code=error_code)
    if bad is not None:
        return bad
    assert fields is not None  # _run_result_fields 只有 (值, None) / (None, 失败) 两种返回
    outcome_s = fields["outcome"]
    summary_s = fields["summary"]
    error_s = fields["error_code"]

    now = _now(now_ms)
    # 幂等键的规范化 body **包含**新字段（设计 §4.2）：缺省值也规范进 body ⇒
    # 旧客户端 {"fence": n} 与显式写默认值的新客户端共用同一个摘要（同一次请求）。
    body = {
        "run_id": run_s,
        "fence": fence_i,
        "outcome": outcome_s,
        "summary": summary_s,
        "error_code": error_s,
    }
    try:
        with _transaction(conn, path=path) as conn:
            broken = _precondition(conn, "confirm_stop")
            if broken is not None:
                return broken
            run = _read_run(conn, run_s)
            if run is None:
                return _fail(
                    CODE_NO_ACTIVE_CLAIM,
                    f"run={run_s} 不存在",
                    reason="run_not_found",
                    run_id=run_s,
                )
            project = _project_of_run(conn, run)
            subject = _verify(
                credential, conn, now_ms=now, project_id=project, action="task:claim"
            )
            if not subject.verified:
                return _from_subject(subject)

            key, early = _idem_begin(conn, credential, "confirm_stop", body, idempotency_key)
            if early is not None:
                return early

            _claim, failed = _guard_run_write(
                conn, run, fence_i=fence_i, subject=subject, now=now
            )
            if failed is not None:
                return failed

            conn.execute(
                "UPDATE runs SET state = 'stopped', stop_confirmed_at_ms = ?, "
                "heartbeat_at_ms = ?, ended_at_ms = ?, outcome = ?, result_summary = ?, "
                "error_code = ? WHERE run_id = ? AND fence = ?",
                (now, now, now, outcome_s, summary_s, error_s, run_s, fence_i),
            )
            _emit(
                conn,
                "run.stop_confirmed",
                "run",
                run_s,
                subject=subject,
                project_id=project,
                fence=fence_i,
                payload={
                    "task_id": str(run["task_id"] or ""),
                    "claim_id": str(run["claim_id"] or ""),
                    "stop_requested_at_ms": (
                        None
                        if run["stop_requested_at_ms"] is None
                        else int(run["stop_requested_at_ms"])
                    ),
                    "stop_confirmed_at_ms": now,
                    "previous_state": str(run["state"] or ""),
                    # 0.5.0（#314 / #315，设计 §4.2）：事件带 outcome / error_code，
                    # 🔴 **不带** summary 自由文本（长文本不进事件流与订阅）。
                    "outcome": outcome_s,
                    "error_code": error_s,
                },
                request_id=request_id,
                idempotency_key=idempotency_key,
                now_ms=now,
            )
            result = CommandResult(
                True,
                "",
                200,
                _run_payload(
                    run,
                    state="stopped",
                    outcome=outcome_s,
                    result_summary=summary_s,
                    error_code=error_s,
                )
                | {
                    "heartbeat_at_ms": now,
                    "stop_confirmed_at_ms": now,
                },
            )
            _idem_finish(conn, credential, key, result)
            return result
    except _Unavailable as exc:
        return _fail(CODE_INTERNAL_ERROR, str(exc))


# ══════════════════════════════════════════════════════════════════════════
# ④ submit_delivery（不可变交付）
# ══════════════════════════════════════════════════════════════════════════

def submit_delivery(
    credential: subjects.Credential | None,
    *,
    task_id: str,
    fence: int,
    artifacts: list[dict[str, Any]] | tuple[dict[str, Any], ...],
    env: dict[str, Any] | None = None,
    commands: list[dict[str, Any]] | tuple[dict[str, Any], ...] | None = None,
    note: str = "",
    request_id: str = "",
    idempotency_key: str = "",
    conn: sqlite3.Connection | None = None,
    path: str | None = None,
    now_ms: int | None = None,
) -> CommandResult:
    """提交一份不可变交付。``fence`` 必须等于**当前**有效领取的 fence。

    旧 fence 的写一律 409 ``stale_fence``（设计 §7.4：过期不可补交，不许事后翻案）。
    同内容（``manifest_digest`` 相同）重复提交 ⇒ 返回同一个 ``delivery_id``（不刷版本）。

    这次的交付会顶替同任务在途（``submitted`` / ``accepted``）的旧交付：旧交付标
    ``superseded``，**同时**把旧交付上 ``open`` / ``in_review`` 的验收一并标
    ``superseded``（事件 ``acceptance.superseded``，``reason=delivery_superseded``）。
    两半必须同事务落 —— 只标交付会留下「挂在死交付上的 open 行」，而那条行正是绕过
    ``record_verdict`` 交付态闸门的入口（设计 §8.4）。已判定行（``done`` + ``verdict``）
    不参与取代。
    """
    task_s = str(task_id or "").strip()
    if not task_s:
        return _fail(CODE_INVALID_ARGUMENT, "task_id 必填")
    try:
        fence_i = int(fence)
    except (TypeError, ValueError):
        return _fail(CODE_INVALID_ARGUMENT, "fence 必须是整数")
    items = [dict(item) for item in (artifacts or [])]
    invalid = _invalid_artifacts(items)
    if invalid:
        return _fail(CODE_INVALID_ARGUMENT, invalid)

    now = _now(now_ms)
    env_d = dict(env or {})
    commands_l = [dict(item) for item in (commands or [])]
    body = {
        "task_id": task_s,
        "fence": fence_i,
        "artifacts": items,
        "env": env_d,
        "commands": commands_l,
        "note": note,
    }
    try:
        with _transaction(conn, path=path) as conn:
            broken = _precondition(conn, "submit_delivery")
            if broken is not None:
                return broken
            task = _read_task(conn, task_s)
            if task is None:
                return _fail(CODE_TASK_NOT_FOUND, f"task={task_s}")
            # 入参可能是可读编号 task_key（T-00-091）⇒ 后面一律用行里的规范 id
            task_s = str(task["id"] or task_s)
            project = subjects.project_of_story(conn, str(task["issue_id"] or ""))
            # 只判第 3 级：第 4 级（谁该写这条任务）在下面按**冲突优先**的顺序判 ——
            # 旧 fence 必须先拿到 409 stale_fence（设计 §7.4「过期不可补交」），
            # 否则退化成 403 会让客户端以为换个账号就行。
            subject = _verify(
                credential, conn, now_ms=now, project_id=project, action="delivery:submit"
            )
            if not subject.verified:
                return _from_subject(subject)

            key, early = _idem_begin(conn, credential, "submit_delivery", body, idempotency_key)
            if early is not None:
                return early

            current = _revision_of(task)
            held = subjects.active_claim(conn, task_s, now_ms=now)
            if held is None:
                expired = _expire_claims(
                    conn, task_s, now=now, subject=subject, project=project
                )
                if expired:
                    return _fail(
                        CODE_LEASE_EXPIRED,
                        f"租约已过期（claim={expired[0]['claim_id']}）",
                        expired=expired,
                    )
                return _fail(CODE_NO_ACTIVE_CLAIM, "没有有效领取（先 claim）")
            # 🔴 先判 fence 再判归属：旧租约的写一律 409 stale_fence（设计 §7.4 ——
            #    「过期不可补交」；先报 403 会让客户端以为是权限问题而重试）
            if int(held["fence"] or 0) != fence_i:
                return _fail(
                    CODE_STALE_FENCE,
                    f"fence {fence_i} 不是当前租约（当前 {held['fence']}）",
                    current_fence=int(held["fence"] or 0),
                    holder_uid=str(held["uid"]),
                )
            if str(held["uid"]) != subject.uid:
                return _fail(
                    subjects.CODE_NOT_TASK_RESPONSIBLE,
                    f"有效领取属于 {held['uid']}（fence={held['fence']}）",
                    holder_uid=str(held["uid"]),
                    fence=int(held["fence"] or 0),
                )

            digest = _manifest_digest(items, env_d, commands_l)
            same = conn.execute(
                "SELECT delivery_id, state FROM delivery_manifests "
                "WHERE task_id = ? AND manifest_digest = ? AND state != 'superseded' LIMIT 1",
                (task_s, digest),
            ).fetchone()
            if same is not None and str(same["state"]) in ("rejected", "undecidable", "failed"):
                return _fail(
                    CODE_NO_CHANGE_SINCE_REJECTION,
                    f"本次交付与已被退回的 {same['delivery_id']} 内容完全相同；先改再交",
                    delivery_id=str(same["delivery_id"]),
                    state=str(same["state"]),
                )
            if same is not None:
                result = CommandResult(
                    True,
                    "",
                    201,
                    {
                        "delivery_id": str(same["delivery_id"]),
                        "task_id": task_s,
                        "manifest_digest": digest,
                        "state": str(same["state"]),
                        "revision": current,
                        "deduplicated": True,
                    },
                    revision=current,
                    replayed=True,
                )
                _idem_finish(conn, credential, key, result)
                return result

            # 冻结：**待验收期间就不许再交**（2026-11-27 口径）。
            # 理由：验收可能已开始看某一版，此时再顶替会让「验的是哪一版」无从确定；
            # 冻结到结论落定——pass（done）继续冻结，reject 则解除（delivery 变 rejected）。
            pending = conn.execute(
                "SELECT delivery_id FROM delivery_manifests "
                "WHERE task_id = ? AND state = 'submitted' LIMIT 1",
                (task_s,),
            ).fetchone()
            if pending is not None:
                return _fail(
                    CODE_DELIVERY_FROZEN,
                    "已有交付处于待验收状态，不能再交；请等验收结论，被退回后再提交新版本",
                    task_id=task_s,
                    status="awaiting_acceptance",
                    delivery_id=str(pending["delivery_id"]),
                )
            if str(task["status"] or "") in flow_db.phase_graph.TASK_COMPLETE_STATES:
                return _fail(
                    CODE_DELIVERY_FROZEN,
                    "任务已验收完成，不能再替换交付；如需继续改，请开新任务",
                    task_id=task_s,
                    status="done",
                )

            # 取代语义**两半必须一起落**（P0 状态机缺口）：只标交付不标验收，就会留下
            # 一条挂在已作废交付上的 open 行 —— 那是绕过「被顶替交付不可判」的后门。
            # 先取 id 再 UPDATE：改完 state 就取不回来了。
            superseded_ids = [
                str(row["delivery_id"])
                for row in conn.execute(
                    "SELECT delivery_id FROM delivery_manifests "
                    "WHERE task_id = ? AND state IN ('submitted', 'accepted')",
                    (task_s,),
                ).fetchall()
            ]
            superseded = conn.execute(
                "UPDATE delivery_manifests SET state = 'superseded' "
                "WHERE task_id = ? AND state IN ('submitted', 'accepted')",
                (task_s,),
            ).rowcount
            if int(superseded or 0) > 0:
                conn.execute(
                    "UPDATE flow_tasks SET verified_delivery_id = '', revision = revision + 1 "
                    "WHERE id = ? AND verified_delivery_id != ''",
                    (task_s,),
                )
                # 同一事务内把被顶替交付上**未完成**的验收一并标 superseded：
                # 已判定行（done + verdict）一个字不动，历史结论不改写。
                _supersede_pending_acceptances(
                    conn,
                    delivery_ids=superseded_ids,
                    task_id=task_s,
                    subject=subject,
                    project=project,
                    reason="delivery_superseded",
                    now=now,
                    request_id=request_id,
                    idempotency_key=idempotency_key,
                )

            delivery_id = f"dlv-{uuid.uuid4().hex[:12]}"
            evidence_level = "verified" if all(_artifact_hashed(item) for item in items) else "declared"
            conn.execute(
                "INSERT INTO delivery_manifests "
                "(delivery_id, task_id, run_id, claim_id, fence, artifacts_json, env_json,"
                " commands_json, manifest_digest, evidence_level, submitted_by_uid,"
                " submitted_at_ms, state) "
                "VALUES (?, ?, '', ?, ?, ?, ?, ?, ?, ?, ?, ?, 'submitted')",
                (
                    delivery_id,
                    task_s,
                    str(held["claim_id"]),
                    fence_i,
                    guard.dumps(items),
                    guard.dumps(env_d),
                    guard.dumps(commands_l),
                    digest,
                    evidence_level,
                    subject.uid,
                    now,
                ),
            )
            _emit(
                conn,
                "delivery.submitted",
                "delivery",
                delivery_id,
                subject=subject,
                project_id=project,
                after_rev=current,
                fence=fence_i,
                payload={
                    "task_id": task_s,
                    "manifest_digest": digest,
                    "evidence_level": evidence_level,
                    "artifacts": len(items),
                    "note": note,
                },
                request_id=request_id,
                idempotency_key=idempotency_key,
                now_ms=now,
            )
            result = CommandResult(
                True,
                "",
                201,
                {
                    "delivery_id": delivery_id,
                    "task_id": task_s,
                    "fence": fence_i,
                    "manifest_digest": digest,
                    "evidence_level": evidence_level,
                    "state": "submitted",
                    "revision": current,
                },
                revision=current,
            )
            _idem_finish(conn, credential, key, result)
            return result
    except _Unavailable as exc:
        return _fail(CODE_INTERNAL_ERROR, str(exc))


def _invalid_artifacts(items: list[dict[str, Any]]) -> str:
    """交付物校验：开放集合（kind 不枚举），但结构必须完整。"""
    if not items:
        return "artifacts 至少一条"
    for index, item in enumerate(items):
        if not str(item.get("kind") or "").strip():
            return f"artifacts[{index}].kind 必填"
        if not str(item.get("uri") or "").strip():
            return f"artifacts[{index}].uri 必填"
    if not any(_artifact_hashed(item) for item in items):
        return "至少一条 artifact 必须有 sha256（或 lfs_oid）"
    return ""


def _artifact_hashed(item: dict[str, Any]) -> bool:
    return any(str(item.get(key) or "").strip() for key in _HASH_KEYS)


def _manifest_digest(
    artifacts: list[dict[str, Any]],
    env: dict[str, Any],
    commands: list[dict[str, Any]],
) -> str:
    """规范化摘要：验收绑定它，不绑定某一种交付物类型（设计 §8.1）。"""
    return idempotency.hash_body(
        {"artifacts": artifacts, "env": env, "commands": commands}
    )


def _expire_claims(
    conn: sqlite3.Connection,
    task_id: str,
    *,
    now: int,
    subject: subjects.Subject | None = None,
    project: str = "",
) -> list[dict[str, Any]]:
    """把该任务**已过租期**的 active 领取标 ``expired`` 并解锁任务。

    「过期」是**服务端**按 ``lease_expires_at_ms`` 判的（设计 §7.1/§7.4）：
    客户端时钟、执行体是否还连着都不参与。解锁后 fence 继续单调（下一个是 MAX+1），
    所以旧持有者拿着旧 fence 写一律 409 ``stale_fence``。

    🔴 0.6.0 · #408：只有项目 ``claim_lease_expiry='lazy'`` 才走这条懒清理。
    ``off``（默认）⇒ **什么都不做**（不写 ``task_claims``、不改
    ``flow_tasks.status`` / ``assignee`` / ``revision``、不发 ``claim.expired``）：
    claim 只由显式 ``release_claim`` / ``revoke_claims`` 释放（``claim`` / ``reassign`` /
    ``decline`` 遇到它仍 409 ``already_claimed``）。判据与读面 / ``subjects.active_claim`` 同源
    （``flow/claim_lease_expiry.py`` 按 task → issue → project 读模式）。
    """
    if not claim_lease_store.task_lease_expires_implicitly(conn, str(task_id)):
        return []
    rows = conn.execute(
        "SELECT claim_id, uid, fence FROM task_claims "
        "WHERE task_id = ? AND state = 'active' AND lease_expires_at_ms <= ?",
        (str(task_id), int(now)),
    ).fetchall()
    expired: list[dict[str, Any]] = []
    for row in rows:
        conn.execute(
            "UPDATE task_claims SET state = 'expired', released_at_ms = ?, "
            "release_reason = 'expired' WHERE claim_id = ? AND state = 'active'",
            (now, str(row["claim_id"])),
        )
        expired.append(
            {
                "claim_id": str(row["claim_id"]),
                "uid": str(row["uid"]),
                "fence": int(row["fence"] or 0),
            }
        )
        # 领取人自己声明过的 assignee 随租约一起释放（任务回到可领取状态）；
        # 由 maintainer 显式派发的任务（assignee 与之不同）保持不动。
        conn.execute(
            "UPDATE flow_tasks SET status = CASE WHEN status = 'in_progress' THEN 'open' "
            "ELSE status END, assignee = CASE WHEN assignee = ? THEN '' ELSE assignee END, "
            "revision = revision + 1 WHERE id = ?",
            (str(row["uid"]), str(task_id)),
        )
        if subject is not None:
            _emit(
                conn,
                "claim.expired",
                "task",
                str(task_id),
                subject=subject,
                project_id=project,
                fence=int(row["fence"] or 0),
                payload={"claim_id": str(row["claim_id"]), "expired_uid": str(row["uid"])},
                now_ms=now,
            )
    return expired


# ══════════════════════════════════════════════════════════════════════════
# ⑤ 验收（两步：create_acceptance / record_verdict；一次成型：accept）
# ══════════════════════════════════════════════════════════════════════════

_VERDICTS = ("pass", "reject", "undecidable")
#: 结论 → ``delivery_manifests.state``（CHECK 约束用的是过去分词；``reject`` ≠ ``rejected``）
_VERDICT_STATE = {
    "pass": "accepted",
    "reject": "rejected",
    "undecidable": "undecidable",
}
#: 验收的「未完成」态：``idx_at_open`` 只对这组状态生效（同一交付至多一条 open）。
_ACCEPTANCE_PENDING_STATES = ("open", "in_review")
#: 被同一交付的下一次验收顶替掉的终态。023 的 CHECK 里没有这个值 —— 由 029 迁移补上
#: （``flow/db.py::ensure_schema`` 与 ``docs/contracts/state-integrity-schema.sql`` 同步）。
_ACCEPTANCE_SUPERSEDED = "superseded"
#: 交付侧的同一个字面量（``delivery_manifests.state``，CHECK 里本来就有这个值）。
#: 两处都用它表达「被新版本替代」，所以不各写一个字符串常量再去同步。
_DELIVERY_SUPERSEDED = "superseded"


def _supersede_pending_acceptances(
    conn: sqlite3.Connection,
    *,
    delivery_ids: list[str],
    task_id: str,
    subject: subjects.Subject,
    project: str,
    reason: str,
    now: int,
    request_id: str,
    idempotency_key: str,
) -> list[str]:
    """把**被顶替交付**上未完成的验收标 ``superseded``（不删行、不动已判定行）。

    「交付被新版本替代」与「这张验收随之作废」是同一件事的两半：只标交付不标验收，
    库里就留下一条挂在已作废交付上的 ``open`` 行 —— 它既是 ``idx_at_open`` 的残留，
    也是「用旧交付的验收把旧交付扶正」的潜在入口（P0 状态机缺口）。

    只碰 ``open`` / ``in_review``：``done`` + ``verdict`` 是历史结论，一行都不改写
    （设计 §8「结论不可覆盖」）。返回被标掉的 ``acceptance_id``（按 id 升序）。
    """
    ids = [str(item) for item in delivery_ids if str(item or "").strip()]
    if not ids:
        return []
    # ``submit_delivery`` 的前置检查只要交付表（老库可以没有验收表）：缺表就没事可做，
    # 不在这里把一条本该成功的交付打成 500。
    if not guard.has_table(conn, "acceptance_tasks"):
        return []
    delivery_ph = ",".join("?" for _ in ids)
    pending_ph = ",".join("?" for _ in _ACCEPTANCE_PENDING_STATES)
    rows = conn.execute(
        f"SELECT acceptance_id, delivery_id, assignee_uid, state FROM acceptance_tasks "
        f"WHERE delivery_id IN ({delivery_ph}) AND state IN ({pending_ph}) "
        f"ORDER BY acceptance_id",
        (*ids, *_ACCEPTANCE_PENDING_STATES),
    ).fetchall()
    moved: list[str] = []
    for row in rows:
        acceptance_id = str(row["acceptance_id"])
        # 应用层以 ``state IN (pending)`` 作更新前置：并发下别人已经判掉的行不改
        updated = conn.execute(
            f"UPDATE acceptance_tasks SET state = ? WHERE acceptance_id = ? "
            f"AND state IN ({pending_ph})",
            (_ACCEPTANCE_SUPERSEDED, acceptance_id, *_ACCEPTANCE_PENDING_STATES),
        ).rowcount
        if int(updated or 0) != 1:
            continue
        moved.append(acceptance_id)
        _emit(
            conn,
            "acceptance.superseded",
            "delivery",
            str(row["delivery_id"]),
            subject=subject,
            project_id=project,
            payload={
                "acceptance_id": acceptance_id,
                "task_id": task_id,
                "assignee_uid": str(row["assignee_uid"] or ""),
                "previous_state": str(row["state"] or ""),
                # 与 ``_open_acceptance`` 的取代区分开：那边是「同一交付的下一次验收」，
                # 这边是「这张交付本身被新版本取代」
                "reason": reason,
            },
            request_id=request_id,
            idempotency_key=idempotency_key,
            now_ms=now,
        )
    return moved


def _delivery_context(
    conn: sqlite3.Connection, delivery_id: str
) -> tuple[sqlite3.Row | None, sqlite3.Row | None, str]:
    """交付行 + 所属任务 + 项目（两步验收共用的取数前置）。"""
    delivery = conn.execute(
        "SELECT delivery_id, task_id, state, submitted_by_uid, manifest_digest "
        "FROM delivery_manifests WHERE delivery_id = ?",
        (str(delivery_id),),
    ).fetchone()
    if delivery is None:
        return None, None, ""
    task = _read_task(conn, str(delivery["task_id"] or ""))
    story_s = str(task["issue_id"] or "") if task is not None else ""
    return delivery, task, subjects.project_of_story(conn, story_s)


def _acceptance_row(conn: sqlite3.Connection, acceptance_id: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT acceptance_id, delivery_id, criteria_version, assignee_uid, state,"
        " verdict, self_review, evidence_json, created_at_ms, decided_at_ms "
        "FROM acceptance_tasks WHERE acceptance_id = ?",
        (str(acceptance_id),),
    ).fetchone()


def _acceptance_independence(
    conn: sqlite3.Connection,
    delivery: sqlite3.Row,
    acceptor_uid: str,
    acceptor_owner: str,
) -> tuple[str, authz.Decision]:
    """验收独立性判据（**沿用** :func:`authz.acceptance_independence`，不另造口径）。

    ``acceptor_owner`` 由调用方给：已验主体自带归属（``subject.owner_uid``）时直接用它，
    不为「再查一次库」造第二个口径；只有「指定别人来验收」的场景才用
    :func:`authz.owner_uid_of` 取归属（查不到 ⇒ 空串 ⇒ fail closed ``owner_unknown``）。

    返回 ``(交付人 uid, 判定)``；判定只表达「能不能由这个人验收这份交付」。
    """
    submitter_uid = str(delivery["submitted_by_uid"] or "")
    submitter_owner = authz.owner_uid_of(submitter_uid, conn=conn)
    decision = authz.acceptance_independence(
        subjects.AuthzSubject(submitter_uid, submitter_owner),
        subjects.AuthzSubject(acceptor_uid, acceptor_owner),
    )
    return submitter_uid, decision


def _open_acceptance(
    conn: sqlite3.Connection,
    *,
    delivery: sqlite3.Row,
    project: str,
    subject: subjects.Subject,
    acceptor_uid: str,
    acceptor_owner: str,
    criteria_version: str,
    evidence: dict[str, Any],
    now: int,
    request_id: str,
    idempotency_key: str,
    emit_created: bool,
) -> tuple[CommandResult | None, str, list[str]]:
    """在当前事务内建一条 **open** 验收（不建事务 / 不做幂等 / 不验凭据）。

    返回 ``(未通过的结果, acceptance_id, 被顶替的旧 acceptance_id)``：成功时结果位是
    ``None``（注意 ``CommandResult.__bool__`` 是 ``ok``，所以调用方必须判 ``is not None``）。

    **取代语义**（设计裁定 2026-11-25）：同一交付**再建**验收时，先把旧的未完成行标
    ``superseded``（并写一条事件），再插新行 —— ``idx_at_open`` 因此既不删，也不会把
    第二次验收永久锁死在 409 上。「至多一条 open」仍由索引兜底。
    """
    delivery_s = str(delivery["delivery_id"])
    task_s = str(delivery["task_id"] or "")
    submitter_uid, independence = _acceptance_independence(
        conn, delivery, acceptor_uid, acceptor_owner
    )
    if not independence.allowed:
        if independence.code == CODE_OWNER_UNKNOWN:
            # 归属没登记：**说明怎么补**，但不把对方 uid / 令牌材料写进信封 ——
            # 「谁缺归属」是运维事实，走审计与日志，不向调用方泄露他人身份。
            return (
                _fail(
                    CODE_OWNER_UNKNOWN,
                    "令牌未登记归属（owner_uid 不可得）：请先用 "
                    "`python -m shepherd.flow.credentials mint/rotate --owner-uid` "
                    "登记交付人与验收人的责任主体",
                ),
                "",
                [],
            )
        return (
            _fail(
                independence.code or CODE_SELF_ACCEPTANCE_DENIED,
                independence.detail or "验收独立性不成立",
                submitter_uid=submitter_uid,
            ),
            "",
            [],
        )

    if str(delivery["state"] or "") == _DELIVERY_SUPERSEDED:
        return _fail(CODE_ACCEPTANCE_CLOSED, "该交付已被顶替（新的交付替代它）"), "", []
    decided = conn.execute(
        "SELECT acceptance_id, verdict FROM acceptance_tasks "
        "WHERE delivery_id = ? AND state = 'done' LIMIT 1",
        (delivery_s,),
    ).fetchone()
    if decided is not None:
        return (
            _fail(
                CODE_ACCEPTANCE_CLOSED,
                "该交付已有结论（结论不可覆盖：要再验须新建交付）",
                acceptance_id=str(decided["acceptance_id"]),
                verdict=str(decided["verdict"] or ""),
            ),
            "",
            [],
        )

    placeholders = ",".join("?" for _ in _ACCEPTANCE_PENDING_STATES)
    superseded: list[str] = []
    stale = conn.execute(
        f"SELECT acceptance_id, assignee_uid, state FROM acceptance_tasks "
        f"WHERE delivery_id = ? AND state IN ({placeholders})",
        (delivery_s, *_ACCEPTANCE_PENDING_STATES),
    ).fetchall()
    for row in stale:
        old_id = str(row["acceptance_id"])
        conn.execute(
            f"UPDATE acceptance_tasks SET state = ? WHERE acceptance_id = ? "
            f"AND state IN ({placeholders})",
            (_ACCEPTANCE_SUPERSEDED, old_id, *_ACCEPTANCE_PENDING_STATES),
        )
        superseded.append(old_id)
        _emit(
            conn,
            "acceptance.superseded",
            "delivery",
            delivery_s,
            subject=subject,
            project_id=project,
            payload={
                "acceptance_id": old_id,
                "task_id": task_s,
                "assignee_uid": str(row["assignee_uid"] or ""),
                "previous_state": str(row["state"] or ""),
            },
            request_id=request_id,
            idempotency_key=idempotency_key,
            now_ms=now,
        )

    acceptance_id = f"acc-{uuid.uuid4().hex[:12]}"
    conn.execute(
        "INSERT INTO acceptance_tasks "
        "(acceptance_id, delivery_id, criteria_version, assignee_uid, state, verdict,"
        " self_review, evidence_json, created_at_ms, decided_at_ms) "
        "VALUES (?, ?, ?, ?, 'open', NULL, 0, ?, ?, NULL)",
        (
            acceptance_id,
            delivery_s,
            str(criteria_version or "default"),
            str(acceptor_uid),
            guard.dumps(evidence),
            now,
        ),
    )
    if emit_created:
        _emit(
            conn,
            "acceptance.created",
            "delivery",
            delivery_s,
            subject=subject,
            project_id=project,
            payload={
                "acceptance_id": acceptance_id,
                "task_id": task_s,
                "criteria_version": str(criteria_version or "default"),
                "assignee_uid": str(acceptor_uid),
                "submitted_by_uid": submitter_uid,
                "superseded": superseded,
            },
            request_id=request_id,
            idempotency_key=idempotency_key,
            now_ms=now,
        )
    # 建验收不动任务状态（revision 只在落结论时 +1）
    return None, acceptance_id, superseded


def _decide_acceptance(
    conn: sqlite3.Connection,
    *,
    acceptance: sqlite3.Row,
    delivery: sqlite3.Row,
    task: sqlite3.Row | None,
    project: str,
    subject: subjects.Subject,
    verdict: str,
    note: str,
    evidence: dict[str, Any],
    now: int,
    request_id: str,
    idempotency_key: str,
) -> CommandResult:
    """在当前事务内落结论（不建事务 / 不做幂等 / 不验凭据）。

    🔴 **两道闸，互不假设**：应用层用 ``verdict IS NULL`` 作为更新前置（更新不到就是
    409，靠 ``rowcount`` 说话）；库层 ``trg_verdict_immutable`` 拦住任何「改已判定值」的
    直接 UPDATE。应用层不因为「反正是触发器管」而省掉检查，触发器也不假设应用层先查过。
    """
    acceptance_id = str(acceptance["acceptance_id"])
    delivery_s = str(acceptance["delivery_id"] or delivery["delivery_id"])
    task_s = str(delivery["task_id"] or "")
    criteria_version = str(acceptance["criteria_version"] or "default")
    submitter_uid = str(delivery["submitted_by_uid"] or "")
    current = _revision_of(task)

    stored = guard.loads(acceptance["evidence_json"], {}) or {}
    merged: dict[str, Any] = dict(stored) if isinstance(stored, dict) else {}
    merged.update(dict(evidence or {}))

    # 0.4.0 · #284：终态 Task（cancelled / refused）不能被交付验收「判回 resolved」——
    # 终态是终态，要返工请追加 / 新建 Task。判 pass 之前就拒（一行都不写）。
    if verdict == "pass" and task is not None and (
        str(task["status"] or "").strip().lower() in flow_db.TASK_TERMINAL_STATUSES
    ):
        return _fail(
            CODE_TASK_TERMINAL,
            f"Task 状态是 {task['status']}（终态），不能判通过",
            task_id=task_s,
            status=str(task["status"] or ""),
        )

    updated = conn.execute(
        "UPDATE acceptance_tasks SET state = 'done', verdict = ?, evidence_json = ?,"
        " decided_at_ms = ? WHERE acceptance_id = ? AND verdict IS NULL",
        (verdict, guard.dumps(merged), now, acceptance_id),
    ).rowcount
    if int(updated or 0) != 1:
        return _fail(
            CODE_ACCEPTANCE_CLOSED,
            "该验收已有结论（结论不可覆盖：要再验须新建验收）",
            acceptance_id=acceptance_id,
        )

    if verdict == "pass":
        conn.execute(
            "UPDATE delivery_manifests SET state = 'accepted' WHERE delivery_id = ?",
            (delivery_s,),
        )
        # 同一条取代语义的另一半：这里的 pass 会把同任务其它在途交付标 superseded，
        # 那些交付上若还挂着未完成的验收，也必须一起作废（否则同样是「挂在死交付上
        # 的 open 行」）。已判定行不碰。
        stale_delivery_ids = [
            str(row["delivery_id"])
            for row in conn.execute(
                "SELECT delivery_id FROM delivery_manifests "
                "WHERE task_id = ? AND delivery_id != ? AND state IN ('submitted', 'accepted')",
                (task_s, delivery_s),
            ).fetchall()
        ]
        conn.execute(
            "UPDATE delivery_manifests SET state = 'superseded' "
            "WHERE task_id = ? AND delivery_id != ? AND state IN ('submitted', 'accepted')",
            (task_s, delivery_s),
        )
        _supersede_pending_acceptances(
            conn,
            delivery_ids=stale_delivery_ids,
            task_id=task_s,
            subject=subject,
            project=project,
            reason="delivery_superseded",
            now=now,
            request_id=request_id,
            idempotency_key=idempotency_key,
        )
        conn.execute(
            # 036 阶段 4：交付验收通过 = **执行完成**（``resolved``），不是最终完成。
            #   最终完成确认（``resolved -> done``）属生命周期，不在本命令里。
            "UPDATE flow_tasks SET status = 'resolved', verified_delivery_id = ?, "
            "completed_at = datetime('now', 'localtime'), revision = revision + 1 "
            "WHERE id = ?",
            (delivery_s, task_s),
        )
    else:
        conn.execute(
            "UPDATE delivery_manifests SET state = ? WHERE delivery_id = ?",
            (_VERDICT_STATE[verdict], delivery_s),
        )
        conn.execute(
            "UPDATE flow_tasks SET verified_delivery_id = '', revision = revision + 1 "
            "WHERE id = ?",
            (task_s,),
        )

    _emit(
        conn,
        "acceptance.decided",
        "delivery",
        delivery_s,
        subject=subject,
        project_id=project,
        before_rev=current,
        after_rev=current + 1,
        payload={
            "acceptance_id": acceptance_id,
            "task_id": task_s,
            "verdict": verdict,
            "criteria_version": criteria_version,
            "note": note,
            "submitter_uid": submitter_uid,
        },
        request_id=request_id,
        idempotency_key=idempotency_key,
        now_ms=now,
    )
    # 0.4.0 · #284：Task 收口之后，按项目开关自动把 Issue 推到 resolved。
    # 只在 pass 分支做（reject / undecidable 不改任务状态）；不做不报错 ——
    # 被 gate 阻塞 / 开关 OFF / Issue 不是 in_progress ⇒ 保持现状，不影响本次结论。
    auto_resolve: dict[str, Any] = {"auto_resolved": False, "skipped": "verdict_not_pass"}
    if verdict == "pass":
        auto_resolve = _maybe_auto_resolve_issue(
            conn,
            issue_id=str((task["issue_id"] if task is not None else "") or ""),
            task_id=task_s,
            project=project,
            now=now,
            request_id=request_id,
            idempotency_key=idempotency_key,
        )
    return CommandResult(
        True,
        "",
        200,
        {
            "acceptance_id": acceptance_id,
            "delivery_id": delivery_s,
            "task_id": task_s,
            "verdict": verdict,
            "state": "done",
            "criteria_version": criteria_version,
            "task_status": "resolved"
            if verdict == "pass"
            else str((task["status"] if task is not None else "") or ""),
            "verified_delivery_id": delivery_s if verdict == "pass" else "",
            "auto_resolved": bool(auto_resolve.get("auto_resolved")),
            "auto_resolve_skipped": str(auto_resolve.get("skipped") or ""),
            "revision": current + 1,
        },
        revision=current + 1,
    )


def create_acceptance(
    credential: subjects.Credential | None,
    *,
    delivery_id: str,
    assignee_uid: str,
    criteria_version: str = "default",
    evidence: dict[str, Any] | None = None,
    note: str = "",
    request_id: str = "",
    idempotency_key: str = "",
    conn: sqlite3.Connection | None = None,
    path: str | None = None,
    now_ms: int | None = None,
) -> CommandResult:
    """建一条 **open** 验收（``verdict`` 为空，等 :func:`record_verdict` 落结论）。

    ``acceptance:accept`` = maintainer：建验收是「把验收派给谁」，不是判定本身。

    ``assignee_uid`` 是**接单人**，独立性判据拿它和交付人比（owner 级）。不拿「谁调用了
    这个接口」比 —— 否则同 owner 的分身可以互相派活、再由自己那一侧判定，等于自己验
    自己（设计 §8.2）。接单人归属取不到 ⇒ ``owner_unknown``（fail closed）。

    同一交付再建一次：旧的未完成行标 ``superseded`` 后插入新行（不报 409）。
    """
    delivery_s = str(delivery_id or "").strip()
    assignee_s = str(assignee_uid or "").strip()
    if not delivery_s:
        return _fail(CODE_INVALID_ARGUMENT, "delivery_id 必填")
    if not assignee_s:
        return _fail(CODE_INVALID_ARGUMENT, "assignee_uid 必填")
    criteria_s = str(criteria_version or "").strip() or "default"
    evidence_d = dict(evidence or {})
    body = {
        "delivery_id": delivery_s,
        "assignee_uid": assignee_s,
        "criteria_version": criteria_s,
        "note": note,
    }
    now = _now(now_ms)
    try:
        with _transaction(conn, path=path) as conn:
            broken = _precondition(conn, "create_acceptance")
            if broken is not None:
                return broken
            delivery, task, project = _delivery_context(conn, delivery_s)
            if delivery is None:
                return _fail(CODE_DELIVERY_NOT_FOUND, f"delivery={delivery_s}")
            subject = _verify(
                credential, conn, now_ms=now, project_id=project, action="acceptance:accept"
            )
            if not subject.verified:
                return _from_subject(subject)
            key, early = _idem_begin(conn, credential, "create_acceptance", body, idempotency_key)
            if early is not None:
                return early

            failed, acceptance_id, superseded = _open_acceptance(
                conn,
                delivery=delivery,
                project=project,
                subject=subject,
                acceptor_uid=assignee_s,
                # 「派给别人」⇒ 归属只能从账号账本取；取不到就是 owner_unknown
                acceptor_owner=authz.owner_uid_of(assignee_s, conn=conn),
                criteria_version=criteria_s,
                evidence=evidence_d,
                now=now,
                request_id=request_id,
                idempotency_key=idempotency_key,
                emit_created=True,
            )
            if failed is not None:
                return failed

            current = _revision_of(task)
            result = CommandResult(
                True,
                "",
                201,
                {
                    "acceptance_id": acceptance_id,
                    "delivery_id": delivery_s,
                    "task_id": str(delivery["task_id"] or ""),
                    "criteria_version": criteria_s,
                    "assignee_uid": assignee_s,
                    "state": "open",
                    "verdict": None,
                    "self_review": False,
                    "superseded": superseded,
                    "revision": current,
                },
                revision=current,
            )
            _idem_finish(conn, credential, key, result)
            return result
    except _Unavailable as exc:
        return _fail(CODE_INTERNAL_ERROR, str(exc))


def record_verdict(
    credential: subjects.Credential | None,
    *,
    acceptance_id: str,
    verdict: str,
    note: str = "",
    evidence: dict[str, Any] | None = None,
    request_id: str = "",
    idempotency_key: str = "",
    conn: sqlite3.Connection | None = None,
    path: str | None = None,
    now_ms: int | None = None,
) -> CommandResult:
    """给一条 open 验收落结论（``acceptance:verdict`` = maintainer）。

    四条判据：

    1. **接单身份** —— 只有 ``assignee_uid`` 本人能落结论，别人 ⇒ 403
       ``not_task_responsible``（``reason=not_acceptance_assignee``）。
    2. **未判定过** —— ``verdict`` 非空 ⇒ 409 ``acceptance_closed``。
    3. **交付还在** —— 交付已被同任务的新版本顶替 ⇒ 409 ``delivery_superseded``，
       **一行都不写**（交付态 / 任务态 / 事件 / 验收行全不碰）。没有这道闸，更早建好的
       ``open`` 行就是绕过「被顶替交付不可验」的后门：判 ``pass`` 能把旧交付扶正。
    4. **不可变** —— 应用层以 ``verdict IS NULL`` 为更新前置，库层
       ``trg_verdict_immutable`` 兜底；两边都不假设对方一定生效。
    """
    acceptance_s = str(acceptance_id or "").strip()
    verdict_s = str(verdict or "").strip().lower()
    if not acceptance_s:
        return _fail(CODE_INVALID_ARGUMENT, "acceptance_id 必填")
    if verdict_s not in _VERDICTS:
        return _fail(CODE_INVALID_ARGUMENT, f"verdict 必须是 {'/'.join(_VERDICTS)}")

    now = _now(now_ms)
    evidence_d = dict(evidence or {})
    body = {"acceptance_id": acceptance_s, "verdict": verdict_s, "note": note}
    try:
        with _transaction(conn, path=path) as conn:
            broken = _precondition(conn, "record_verdict")
            if broken is not None:
                return broken
            acceptance = _acceptance_row(conn, acceptance_s)
            if acceptance is None:
                return _fail(CODE_ACCEPTANCE_NOT_FOUND, f"acceptance={acceptance_s}")
            delivery, task, project = _delivery_context(
                conn, str(acceptance["delivery_id"] or "")
            )
            if delivery is None:
                return _fail(
                    CODE_DELIVERY_NOT_FOUND,
                    f"delivery={acceptance['delivery_id']}（验收挂在一份不存在的交付上）",
                )
            subject = _verify(
                credential, conn, now_ms=now, project_id=project, action="acceptance:verdict"
            )
            if not subject.verified:
                return _from_subject(subject)
            key, early = _idem_begin(conn, credential, "record_verdict", body, idempotency_key)
            if early is not None:
                return early

            if str(acceptance["assignee_uid"] or "") != subject.uid:
                return _fail(
                    subjects.CODE_NOT_TASK_RESPONSIBLE,
                    "不是本验收的接单人",
                    reason="not_acceptance_assignee",
                    acceptance_id=acceptance_s,
                )
            if acceptance["verdict"] is not None or str(acceptance["state"] or "") == "done":
                return _fail(
                    CODE_ACCEPTANCE_CLOSED,
                    "该验收已有结论（结论不可覆盖：要再验须新建验收）",
                    acceptance_id=acceptance_s,
                    verdict=str(acceptance["verdict"] or ""),
                )
            # 🔴 被顶替交付上的验收**不许落结论**（P0 状态机缺口）：建验收时挡了
            #    superseded 交付，但更早建好的 open 行曾是绕过闸门的后门 —— 判 pass 能把
            #    旧交付扶正、把新交付打成 superseded、任务标 done 且 verified_delivery_id
            #    指回旧版本。这里在**写下任何一行**之前读交付态并拒绝（交付态 / 任务态 /
            #    事件一律不写，连 acceptance 行都不碰）。
            #    顺序：先判「已有结论」（不可变），再判「交付被顶替」（还没结论，但挂了
            #    死交付）—— 前者客户端不该再动这张验收，后者该去对最新交付新建验收。
            if str(delivery["state"] or "") == _DELIVERY_SUPERSEDED:
                return _fail(
                    CODE_DELIVERY_SUPERSEDED,
                    "该交付已被顶替（新的交付替代它）：请对最新交付新建验收",
                    acceptance_id=acceptance_s,
                    delivery_id=str(delivery["delivery_id"] or ""),
                    delivery_state=_DELIVERY_SUPERSEDED,
                    task_id=str(delivery["task_id"] or ""),
                    hint="对最新交付新建验收（旧交付的结论不可补写）",
                )
            if str(acceptance["state"] or "") not in _ACCEPTANCE_PENDING_STATES:
                return _fail(
                    CODE_ACCEPTANCE_CLOSED,
                    f"验收状态是 {acceptance['state']}，不能落结论",
                    acceptance_id=acceptance_s,
                    state=str(acceptance["state"] or ""),
                )

            decided = _decide_acceptance(
                conn,
                acceptance=acceptance,
                delivery=delivery,
                task=task,
                project=project,
                subject=subject,
                verdict=verdict_s,
                note=note,
                evidence=evidence_d,
                now=now,
                request_id=request_id,
                idempotency_key=idempotency_key,
            )
            _idem_finish(conn, credential, key, decided)
            return decided
    except _Unavailable as exc:
        return _fail(CODE_INTERNAL_ERROR, str(exc))


def record_gate_decision(
    credential: subjects.Credential | None,
    *,
    issue_id: str,
    binding_id: int,
    gate_key: str,
    decision: str,
    gate_kind: str = "",
    phase_id: str = "",
    reason: str = "",
    evidence: dict[str, Any] | None = None,
    rework_targets: list[str] | None = None,
    request_id: str = "",
    idempotency_key: str = "",
    conn: sqlite3.Connection | None = None,
    path: str | None = None,
    now_ms: int | None = None,
) -> CommandResult:
    """落一条**联调 Gate** 结论（``POST .../gates/{gateKey}/decisions``）。

    三条判据（与 ``flow.gate_results`` 同一口径，不在这里另写一套）：

    1. **Integrator 才能判** —— ``issue:gate_decide`` = maintainer（Flow 角色上的
       Integrator，不是完成确认人）。角色不足 ⇒ 403 ``not_integrator``。
       非 Integrator 的拒绝单独立码：客户端要能区分「你不够格」与「你路径写错了」。
    2. **``rework`` 必须带返工目标** —— 否则 400 ``rework_target_required``；
       目标不存在 ⇒ 400 ``invalid_argument``（走阶段图同一条判定）。
    3. **只追加** —— 历史不可覆盖；返工时只重开目标 Task、让下游重新阻塞，
       **Issue 仍是 ``in_progress``**（不改生命周期）。

    ``pass`` 只表示联调通过，**不写 Issue ``done``**：最终完成确认是生命周期的事。
    """
    issue_s = str(issue_id or "").strip()
    key_s = str(gate_key or "").strip()
    decision_s = str(decision or "").strip().lower()
    if not issue_s:
        return _fail(CODE_INVALID_ARGUMENT, "issue_id 必填")
    if not key_s:
        return _fail(CODE_INVALID_ARGUMENT, "gate_key 必填")
    if decision_s not in ("pass", "rework"):
        return _fail(CODE_INVALID_ARGUMENT, "decision 必须是 pass/rework")
    targets = [str(item).strip() for item in (rework_targets or []) if str(item).strip()]
    if decision_s == "rework" and not targets:
        return _fail(
            CODE_REWORK_TARGET_REQUIRED,
            "rework 必须带返工目标（任务或阶段 id）",
            gate_key=key_s,
        )
    try:
        binding_pk = int(binding_id)
    except (TypeError, ValueError):
        return _fail(CODE_INVALID_ARGUMENT, f"binding_id 必须是整数：{binding_id!r}")

    from shepherd.flow import gate_results as flow_gate_results

    now = _now(now_ms)
    evidence_d = dict(evidence or {})
    body = {
        "issue_id": issue_s,
        "binding_id": binding_pk,
        "gate_key": key_s,
        "decision": decision_s,
        "reason": reason,
    }
    try:
        with _transaction(conn, path=path) as conn:
            broken = _precondition(conn, "record_gate_decision")
            if broken is not None:
                return broken
            story, outcome = _read_story_ref(conn, issue_s)
            if story is None:
                return _fail(
                    CODE_STORY_NOT_FOUND,
                    f"story={_story_not_found_text(issue_s, outcome)}",
                )
            issue_s = str(story["id"] or issue_s)
            project = subjects.project_of_story(conn, issue_s)
            subject = _verify(
                credential, conn, now_ms=now, project_id=project, action="issue:gate_decide"
            )
            if not subject.verified:
                if subject.code == subjects.CODE_FORBIDDEN_ROLE:
                    # 角色不足 = 不是 Integrator（不是「路径写错了」）：单独立码。
                    return _fail(
                        CODE_NOT_INTEGRATOR,
                        "只有 Integrator（维护者及以上）可以落联调 Gate 结论",
                        requested_action="issue:gate_decide",
                        required_role="maintainer",
                        failed_level=subject.failed_level,
                        project_id=project,
                    )
                return _from_subject(subject)

            key, early = _idem_begin(
                conn, credential, "record_gate_decision", body, idempotency_key
            )
            if early is not None:
                return early

            try:
                binding = flow_gate_results.get_binding(conn, issue_s, binding_pk)
                item = flow_gate_results.record_decision(
                    conn,
                    issue_id=issue_s,
                    binding_id=binding_pk,
                    gate_key=key_s,
                    decision=decision_s,
                    decided_by=subject.uid,
                    gate_kind=gate_kind or flow_gate_results.GATE_KIND_INTEGRATION,
                    phase_id=phase_id,
                    reason=reason,
                    evidence=evidence_d,
                    rework_targets=targets,
                    now_ms=now,
                )
            except gate_results.GateDecisionError as exc:
                return _fail(exc.code, str(exc), **exc.detail)

            rework: dict[str, Any] = {}
            if item["decision"] == flow_gate_results.DECISION_REWORK:
                try:
                    rework = flow_db.phase_graph.apply_rework(
                        conn,
                        issue_s,
                        item["rework_targets"],
                        source_phase_id=item["phase_id"],
                        now_ms=now,
                    )
                except flow_db.phase_graph.FlowPhaseGraphError as exc:
                    return _fail(CODE_INVALID_ARGUMENT, str(exc), code_detail=exc.code, **exc.detail)

            _emit(
                conn,
                "flow_gate.decided",
                "issue",
                issue_s,
                subject=subject,
                project_id=project,
                payload={
                    "gate_result_id": item["gate_result_id"],
                    "binding_id": binding_pk,
                    "binding_flow": binding["flow"],
                    "gate_key": key_s,
                    "gate_kind": item["gate_kind"],
                    "decision": item["decision"],
                    "rework_targets": item["rework_targets"],
                    "reopened_tasks": list(rework.get("reopened_tasks") or []),
                },
                request_id=request_id,
                idempotency_key=idempotency_key,
                now_ms=now,
            )
            current = _revision_of(story)
            result = CommandResult(
                True,
                "",
                201,
                {
                    "gate_result_id": item["gate_result_id"],
                    "issue_id": issue_s,
                    "binding_id": binding_pk,
                    "gate_key": key_s,
                    "gate_kind": item["gate_kind"],
                    "decision": item["decision"],
                    "decided_by": item["decided_by"],
                    "rework_targets": item["rework_targets"],
                    "reopened_tasks": list(rework.get("reopened_tasks") or []),
                    "rework_edges": list(rework.get("rework_edges") or []),
                    "issue_status": str(story["status"] or ""),
                    "revision": current,
                },
                revision=current,
            )
            _idem_finish(conn, credential, key, result)
            return result
    except _Unavailable as exc:
        return _fail(CODE_INTERNAL_ERROR, str(exc))


def accept(
    credential: subjects.Credential | None,
    *,
    delivery_id: str,
    verdict: str = "pass",
    criteria_version: str = "default",
    evidence: dict[str, Any] | None = None,
    note: str = "",
    request_id: str = "",
    idempotency_key: str = "",
    conn: sqlite3.Connection | None = None,
    path: str | None = None,
    now_ms: int | None = None,
) -> CommandResult:
    """一次成型：建验收 + 落结论，**同一个事务**（``acceptance:accept`` = maintainer）。

    拆分的两步形态是 :func:`create_acceptance` / :func:`record_verdict`；这里保留组合是
    为了「一句话验收」的既有调用方（CLI / 测试）。**行为逐字不变**：

    - 只写一条 ``acceptance.decided``（中间态没有对外存在过，就不造 ``acceptance.created``）；
    - 返回同一份 data（含 ``task_status`` / ``verified_delivery_id`` / ``revision``）；
    - 幂等作用域仍是 ``flow.commands.accept``，老键照旧可重放。

    取代语义与两步形态共用同一段实现（旧 open 行先标 ``superseded``）。独立验收判据在
    **owner 级**（设计 §8.2）：``owner_uid`` 任一方不可得 ⇒ ``owner_unknown``（fail closed）。
    """
    delivery_s = str(delivery_id or "").strip()
    verdict_s = str(verdict or "").strip().lower()
    if not delivery_s:
        return _fail(CODE_INVALID_ARGUMENT, "delivery_id 必填")
    if verdict_s not in _VERDICTS:
        return _fail(CODE_INVALID_ARGUMENT, f"verdict 必须是 {'/'.join(_VERDICTS)}")

    now = _now(now_ms)
    evidence_d = dict(evidence or {})
    criteria_s = str(criteria_version or "default")
    body = {
        "delivery_id": delivery_s,
        "verdict": verdict_s,
        "criteria_version": criteria_s,
        "note": note,
    }
    try:
        with _transaction(conn, path=path) as conn:
            broken = _precondition(conn, "accept")
            if broken is not None:
                return broken
            delivery, task, project = _delivery_context(conn, delivery_s)
            if delivery is None:
                return _fail(CODE_DELIVERY_NOT_FOUND, f"delivery={delivery_s}")
            subject = _verify(
                credential, conn, now_ms=now, project_id=project, action="acceptance:accept"
            )
            if not subject.verified:
                return _from_subject(subject)

            key, early = _idem_begin(conn, credential, "accept", body, idempotency_key)
            if early is not None:
                return early

            failed, acceptance_id, _superseded = _open_acceptance(
                conn,
                delivery=delivery,
                project=project,
                subject=subject,
                acceptor_uid=subject.uid,
                acceptor_owner=subject.owner_uid,
                criteria_version=criteria_s,
                evidence=evidence_d,
                now=now,
                request_id=request_id,
                idempotency_key=idempotency_key,
                emit_created=False,
            )
            if failed is not None:
                return failed
            acceptance = _acceptance_row(conn, acceptance_id)
            if acceptance is None:  # pragma: no cover - 同一事务里刚插进去的行不会消失
                return _fail(CODE_INTERNAL_ERROR, "验收行写入后读不回来")

            result = _decide_acceptance(
                conn,
                acceptance=acceptance,
                delivery=delivery,
                task=task,
                project=project,
                subject=subject,
                verdict=verdict_s,
                note=note,
                evidence=evidence_d,
                now=now,
                request_id=request_id,
                idempotency_key=idempotency_key,
            )
            _idem_finish(conn, credential, key, result)
            return result
    except _Unavailable as exc:
        return _fail(CODE_INTERNAL_ERROR, str(exc))


# ══════════════════════════════════════════════════════════════════════════
# ⑤½ start（Issue 开始执行）—— open -> in_progress
# ══════════════════════════════════════════════════════════════════════════

def start(
    credential: subjects.Credential | None,
    *,
    story_id: str,
    expected_revision: int | None = None,
    request_id: str = "",
    idempotency_key: str = "",
    conn: sqlite3.Connection | None = None,
    path: str | None = None,
    now_ms: int | None = None,
) -> CommandResult:
    """把 Issue 从 ``open`` 推进到 ``in_progress``。

    权限与完成一致：``task:update_status``（maintainer）。开始执行不要求主 Flow：
    「已开始」是执行事实，Flow 是后续阶段推进的结构（用户 2026-12-13 裁定）。
    """
    story_s = str(story_id or "").strip()
    if not story_s:
        return _fail(CODE_INVALID_ARGUMENT, "story_id 必填")
    now = _now(now_ms)
    try:
        with _transaction(conn, path=path) as conn:
            broken = _precondition(conn, "start")
            if broken is not None:
                return broken
            story, outcome = _read_story_ref(conn, story_s)
            if story is None:
                return _fail(
                    CODE_STORY_NOT_FOUND,
                    f"story={_story_not_found_text(story_s, outcome)}",
                )
            story_s = str(story["id"] or story_s)
            project = subjects.project_of_story(conn, story_s)
            subject, authz_action = _verify_role_or_own(
                credential,
                conn,
                now_ms=now,
                project_id=project,
                issue_id=story_s,
                role_action="task:update_status",
                own_action="issue:start_own",
                # 0.6.0 · #407 M1b：developer 通道的 Issue 角色条件走策略引擎（start 迁移）
                policy_effect=status_policy.EFFECT_START,
                policy_to_status="in_progress",
            )
            if not subject.verified:
                return _from_subject(subject)

            key, early = _idem_begin(
                conn, credential, "start", {"story_id": story_s}, idempotency_key
            )
            if early is not None:
                return early

            current = _revision_of(story)
            expected = current if expected_revision is None else int(expected_revision)
            if expected != current:
                return _fail(
                    CODE_VERSION_CONFLICT,
                    f"revision {expected} != {current}",
                    current_revision=current,
                )

            # start 的目标态已经是事实：与 resolve 的幂等口径一致，重复开始不是
            # 409，而是 200 + changed=false（不写库、不写事件）。
            if str(story["status"] or "").strip().lower() == "in_progress":
                result = CommandResult(
                    True,
                    "",
                    200,
                    {
                        "story_id": story_s,
                        "issue_id": story_s,
                        "status": "in_progress",
                        "previous_status": "in_progress",
                        "revision": current,
                        "changed": False,
                        "action": "start",
                    },
                    revision=current,
                )
                _idem_finish(conn, credential, key, result)
                return result

            # 0.7.1 · #260 M3 · ``required_at='start'`` 守卫（§5）：effect 应用前；
            # 只对已选字段；失败的占位键释放，重试得到同一判定。
            guard_error = _required_fields_guard(
                conn,
                entity_type="issue",
                entity_id=story_s,
                project_id=project,
                effect="start",
            )
            if guard_error is not None:
                _idem_abort(conn, credential, key)
                return guard_error
            try:
                started = flow_lifecycle.start_issue(
                    conn,
                    story_s,
                    actor_uid=subject.uid,
                    actor_audit_uid=subject.audit_uid,
                    actor_owner_uid=str(getattr(subject, "owner_uid", "") or ""),
                    actor_kind=str(getattr(subject, "kind", "") or ""),
                    expected_revision=current,
                    surface="flow.commands.start",
                    authz_action=authz_action,
                    now_ms=now,
                )
            except flow_lifecycle.LifecycleError as exc:
                return _fail(exc.code, str(exc), **exc.detail)
            except flow_db.FlowBindingError as exc:
                return _fail(exc.code, str(exc), **exc.detail)

            new_revision = int(started.get("revision") or current + 1)
            result = CommandResult(
                True,
                "",
                200,
                {
                    "story_id": story_s,
                    "issue_id": story_s,
                    "status": started.get("status", "in_progress"),
                    "previous_status": started.get("previous_status", ""),
                    "revision": new_revision,
                    "changed": True,
                    "action": "start",
                },
                revision=new_revision,
            )
            _idem_finish(conn, credential, key, result)
            return result
    except _Unavailable as exc:
        return _fail(CODE_INTERNAL_ERROR, str(exc))


# ══════════════════════════════════════════════════════════════════════════
# ⑥ complete（Story 完成判定）
# ══════════════════════════════════════════════════════════════════════════

#: resolve 的正式事件名（0.1.4 正名）：落点状态是 ``resolved``。
ACTION_ISSUE_RESOLVED = "issue.resolved"
#: .. deprecated:: 0.1.4
#:     ``story.completed`` 旧名与落点状态 ``resolved`` 不一致（真正 done 的事件叫
#:     ``issue.done``）。兼容期（0.1.x）每次 resolve 仍随发一条 alias 事件，
#:     payload 带 ``alias_of="issue.resolved"`` + ``deprecated=True``；**0.2 删除**。
ACTION_STORY_COMPLETED_DEPRECATED = "story.completed"


def complete(
    credential: subjects.Credential | None,
    *,
    story_id: str,
    expected_revision: int | None = None,
    request_id: str = "",
    idempotency_key: str = "",
    conn: sqlite3.Connection | None = None,
    path: str | None = None,
    now_ms: int | None = None,
) -> CommandResult:
    """把 Story 收口到 ``resolved``（``task:update_status`` = maintainer）。

    🚪 **旧 ``complete`` 不再写 ``done``**（036 上线前补口）：落点是 ``resolved``，
    并且必须过 ``flow.completion.resolve_issue`` 的两道守卫 ——
    ``require_resolution_ready``（Task 全完成 + 必需联调 Gate 全 ``pass``）
    + 旧发布门禁（:func:`gate.release_gate`，``gate_policy`` 空表 ⇒ 关闭态第一时间放行）。
    顺序是「先判后签」：被拒的完成不签发一次性 token。
    两条入口（本命令 / 工具层 ``story_flow(action='complete')``）**共用这一个服务**，
    命令层不再自己拼 SQL、也不再自己写一套完成判定。
    ``done`` 只由后续生命周期完成确认产生（本阶段未落地）。
    """
    story_s = str(story_id or "").strip()
    if not story_s:
        return _fail(CODE_INVALID_ARGUMENT, "story_id 必填")
    now = _now(now_ms)
    try:
        with _transaction(conn, path=path) as conn:
            broken = _precondition(conn, "complete")
            if broken is not None:
                return broken
            story, outcome = _read_story_ref(conn, story_s)
            if story is None:
                return _fail(
                    CODE_STORY_NOT_FOUND,
                    f"story={_story_not_found_text(story_s, outcome)}",
                )
            story_s = str(story["id"] or story_s)
            project = subjects.project_of_story(conn, story_s)
            subject, authz_action = _verify_role_or_own(
                credential,
                conn,
                now_ms=now,
                project_id=project,
                issue_id=story_s,
                role_action="task:update_status",
                own_action="issue:resolve_own",
                # 0.6.0 · #407 M1b：developer 通道的 Issue 角色条件走策略引擎（resolve 迁移）
                policy_effect=status_policy.EFFECT_RESOLVE,
                policy_to_status="resolved",
            )
            if not subject.verified:
                return _from_subject(subject)

            key, early = _idem_begin(
                conn, credential, "complete", {"story_id": story_s}, idempotency_key
            )
            if early is not None:
                return early

            current = _revision_of(story)
            expected = current if expected_revision is None else int(expected_revision)
            if expected != current:
                return _fail(
                    CODE_VERSION_CONFLICT,
                    f"revision {expected} != {current}",
                    current_revision=current,
                )
            if str(story["status"] or "").strip().lower() in ("resolved", "done"):
                status_now = str(story["status"] or "").strip().lower()
                result = CommandResult(
                    True,
                    "",
                    200,
                    {
                        "story_id": story_s,
                        "status": status_now,
                        "revision": current,
                        "changed": False,
                        "note": (
                            flow_completion.RESOLVED_NOTE
                            if status_now == flow_completion.STATUS_RESOLVED
                            else ""
                        ),
                    },
                    revision=current,
                )
                _idem_finish(conn, credential, key, result)
                return result

            # 0.7.1 · #260 M3 · ``required_at='resolve'`` 守卫（§5）：effect 应用前。
            guard_error = _required_fields_guard(
                conn,
                entity_type="issue",
                entity_id=story_s,
                project_id=project,
                effect="resolve",
            )
            if guard_error is not None:
                _idem_abort(conn, credential, key)
                return guard_error
            # 🚪 完成收口（036 上线前补口）：守卫 + 唯一写入 ``resolved`` 都在
            #    ``flow.completion`` 里 —— 与工具层同一服务，命令层不写 SQL。
            try:
                resolved = flow_completion.resolve_issue(
                    story_s,
                    conn=conn,
                    expected_revision=current,
                    surface="flow.commands.complete",
                    now_ms=now,
                    actor_uid=subject.uid,
                    actor_kind=subject.kind,
                    actor_owner_uid=subject.owner_uid,
                    audit_actor_uid=subject.audit_uid,
                )
            except gate.GateBlocked as blocked:
                gate_result = blocked.result
                return _fail(
                    CODE_GATE_BLOCKED,
                    "完成被门禁拦下",
                    blockers=[blocker.to_dict() for blocker in gate_result.blockers],
                    blocker_codes=list(gate_result.codes),
                )
            except gate_results.GateDecisionError as exc:
                return _fail(exc.code, str(exc), **exc.detail)
            except flow_completion.CompletionError as exc:
                return _fail(exc.code, str(exc), **exc.detail)

            new_revision = int(resolved.get("revision") or current + 1)
            payload = {
                "status": flow_completion.STATUS_RESOLVED,
                "gate_mode": resolved.get("gate_mode"),
                "gates": resolved.get("gates", []),
                "authz_action": authz_action,
            }
            # 正名事件：落点状态是 resolved，事件名就是 `issue.resolved`。
            _emit(
                conn,
                ACTION_ISSUE_RESOLVED,
                "issue",
                story_s,
                subject=subject,
                project_id=project,
                before_rev=current,
                after_rev=new_revision,
                payload=payload,
                request_id=request_id,
                idempotency_key=idempotency_key,
                now_ms=now,
            )
            # 兼容期（0.1.x）：同一次 resolve 同时发一条 deprecated alias 事件
            # `story.completed`，payload 同语义 + alias_of / deprecated。
            # 两条事件共用同一 before/after revision（revision 只 bump 一次）；0.2 删除。
            _emit(
                conn,
                ACTION_STORY_COMPLETED_DEPRECATED,
                "issue",
                story_s,
                subject=subject,
                project_id=project,
                before_rev=current,
                after_rev=new_revision,
                payload={
                    **payload,
                    "alias_of": ACTION_ISSUE_RESOLVED,
                    "deprecated": True,
                },
                request_id=request_id,
                idempotency_key=idempotency_key,
                now_ms=now,
            )
            result = CommandResult(
                True,
                "",
                200,
                {
                    "story_id": story_s,
                    "status": flow_completion.STATUS_RESOLVED,
                    "revision": new_revision,
                    "changed": True,
                    "gate_mode": resolved.get("gate_mode"),
                    "gates": resolved.get("gates", []),
                    "note": flow_completion.RESOLVED_NOTE,
                },
                revision=new_revision,
            )
            _idem_finish(conn, credential, key, result)
            return result
    except _Unavailable as exc:
        return _fail(CODE_INTERNAL_ERROR, str(exc))


# ══════════════════════════════════════════════════════════════════════════
# ⑦ verify（完成确认 / 打回）—— ``resolved -> done`` / ``resolved -> reopen``
# ══════════════════════════════════════════════════════════════════════════

#: 完成确认的两个决定（设计 §6 ``POST /v1/issues/{id}/verify`` 的 body）。
_VERIFY_DECISIONS: tuple[str, ...] = ("pass", "reopen")


def verify(
    credential: subjects.Credential | None,
    *,
    story_id: str,
    decision: str = "pass",
    reason: str = "",
    evidence: Any = None,
    verifier_uid: str = "",
    expected_revision: int | None = None,
    request_id: str = "",
    idempotency_key: str = "",
    conn: sqlite3.Connection | None = None,
    path: str | None = None,
    now_ms: int | None = None,
) -> CommandResult:
    """完成确认（``decision='pass'``）/ 打回（``decision='reopen'``）。

    🚪 **``done`` 的唯一入口**：这是 ``resolved -> done`` 的命令层写入口，
    判定与写入都在 :mod:`shepherd.flow.lifecycle_actions`（本函数不写 SQL）：

    - ``pass`` ⇒ ``confirm_done``：协作模式只认 ``verifier_uid`` 且过 owner 级
      独立性；个人模式只认**人类** Issue owner。
    - ``reopen`` ⇒ ``reopen_resolved``：必须给原因，落点 ``reopen``（0.5.4 · #406）。

    权限面（0.5.4 · #406）：项目成员即可**发起**（``issue:read``）；「你是不是责任
    身份」由生命周期服务判 —— maintainer / owner 角色不受限，developer 只在是
    ``issues.owner``（需求所有者）时凭责任身份确认，其余主体仍走原 Verifier /
    人类 owner 路径。命令层不另造一套。
    """
    story_s = str(story_id or "").strip()
    if not story_s:
        return _fail(CODE_INVALID_ARGUMENT, "story_id 必填")
    verdict = str(decision or "").strip().lower()
    if verdict not in _VERIFY_DECISIONS:
        return _fail(
            CODE_INVALID_ARGUMENT,
            f"decision 只能是 {list(_VERIFY_DECISIONS)}",
            decision=decision,
        )
    now = _now(now_ms)
    try:
        with _transaction(conn, path=path) as conn:
            broken = _precondition(conn, "verify")
            if broken is not None:
                return broken
            story, outcome = _read_story_ref(conn, story_s)
            if story is None:
                return _fail(
                    CODE_STORY_NOT_FOUND,
                    f"story={_story_not_found_text(story_s, outcome)}",
                )
            story_s = str(story["id"] or story_s)
            project = subjects.project_of_story(conn, story_s)
            subject = _verify(
                credential,
                conn,
                now_ms=now,
                project_id=project,
                action="issue:read" if project else "",
            )
            if not subject.verified:
                return _from_subject(subject)

            key, early = _idem_begin(
                conn,
                credential,
                "verify",
                {
                    "story_id": story_s,
                    "decision": verdict,
                    "reason": str(reason or ""),
                    "evidence": evidence,
                    "verifier_uid": str(verifier_uid or ""),
                },
                idempotency_key,
            )
            if early is not None:
                return early

            current = _revision_of(story)
            expected = current if expected_revision is None else int(expected_revision)
            if expected != current:
                return _fail(
                    CODE_VERSION_CONFLICT,
                    f"revision {expected} != {current}",
                    current_revision=current,
                )

            # ``verifier_uid`` 只是一句声明：**不能替别人确认**。真正的确认人身份
            # 来自凭据主体与 ``issues.verifier_uid`` 的比对（服务层判定）。
            claimed = str(verifier_uid or "").strip()
            if claimed and claimed != subject.uid:
                return _fail(
                    flow_lifecycle.CODE_NOT_VERIFIER,
                    "不能代替别人做完成确认（verifier_uid 与调用主体不一致）",
                    verifier_uid=claimed,
                    actor_uid=subject.uid,
                )

            # 0.7.1 · #260 M3 · ``required_at='confirm'`` 守卫（§5）：只在 ``decision='pass'``
            # （进入 ``done`` 的 effect=confirm）前检查；``reopen`` 不检查。
            if verdict == "pass":
                guard_error = _required_fields_guard(
                    conn,
                    entity_type="issue",
                    entity_id=story_s,
                    project_id=project,
                    effect="confirm",
                )
                if guard_error is not None:
                    _idem_abort(conn, credential, key)
                    return guard_error
            try:
                if verdict == "pass":
                    data = flow_lifecycle.confirm_done(
                        conn,
                        story_s,
                        actor_uid=subject.uid,
                        actor_owner_uid=subject.owner_uid,
                        actor_kind=subject.kind,
                        actor_audit_uid=subject.audit_uid,
                        project_role=subject.project_role,
                        effective_uid=_effective_uid(subject),
                        evidence=evidence,
                        expected_revision=current,
                        now_ms=now,
                    )
                else:
                    data = flow_lifecycle.reopen_resolved(
                        conn,
                        story_s,
                        actor_uid=subject.uid,
                        actor_owner_uid=subject.owner_uid,
                        actor_kind=subject.kind,
                        actor_audit_uid=subject.audit_uid,
                        project_role=subject.project_role,
                        effective_uid=_effective_uid(subject),
                        reason=reason,
                        evidence=evidence,
                        expected_revision=current,
                        now_ms=now,
                    )
            except flow_lifecycle.LifecycleError as exc:
                return _fail(exc.code, str(exc), **exc.detail)

            data = dict(data)
            data["decision"] = verdict
            data["request_id"] = request_id
            result = CommandResult(
                True,
                "",
                200,
                data,
                revision=int(data.get("revision") or current),
            )
            _idem_finish(conn, credential, key, result)
            return result
    except _Unavailable as exc:
        return _fail(CODE_INTERNAL_ERROR, str(exc))


# ══════════════════════════════════════════════════════════════════════════
# ⑦a 0.7.0 · #434 M5 · 管理员状态纠错（maintainer+ 任意状态 → 有效目录内任意状态）
# ══════════════════════════════════════════════════════════════════════════

def correct_issue_status(
    credential: subjects.Credential | None,
    *,
    issue_id: str,
    target_status: str,
    reason: str = "",
    evidence: Any = None,
    expected_revision: int | None = None,
    request_id: str = "",
    idempotency_key: str = "",
    conn: sqlite3.Connection | None = None,
    path: str | None = None,
    now_ms: int | None = None,
) -> CommandResult:
    """Issue 状态纠错（``POST /v1/issues/{issueId}/status-corrections``）。

    判定与写入都在 :func:`shepherd.flow.lifecycle_actions.correct_status`
    （本函数不写 SQL）：纠错**不是** ``reopen``，不按迁移矩阵走、不复用任何正常
    迁移入口，它是唯一新增的管理员覆盖入口。

    权限面：项目 ``maintainer`` 及以上（``issue:correct_status``；``owner`` 同样放行），
    ``reporter`` / ``developer`` ⇒ 403（``forbidden_role`` / ``grant_missing``）；
    自动化主体 ⇒ 拒（自动化窄表 ``ALLOWED_COMMAND_ACTIONS`` 里没有这个动作，
    ``automation_principal_denied``）。``reason`` 必填（缺 ⇒ 400 ``reason_required``）；
    ``target_status`` 不在当前有效状态目录 ⇒ 400 ``invalid_status``。
    """
    issue_s = str(issue_id or "").strip()
    if not issue_s:
        return _fail(CODE_INVALID_ARGUMENT, "issue_id 必填")
    target_s = str(target_status or "").strip().lower()
    if not target_s:
        return _fail(CODE_INVALID_ARGUMENT, "target_status 必填", field="target_status")
    reason_s = str(reason or "").strip()
    now = _now(now_ms)
    try:
        with _transaction(conn, path=path) as work:
            broken = _precondition(work, "correct_issue_status")
            if broken is not None:
                return broken
            story, outcome = _read_story_ref(work, issue_s)
            if story is None:
                return _fail(
                    CODE_STORY_NOT_FOUND,
                    f"issue={_story_not_found_text(issue_s, outcome)}",
                )
            story_s = str(story["id"] or issue_s)
            project = subjects.project_of_story(work, story_s)
            # 纠错只开给 maintainer 及以上（含 owner）；自动化主体走 automation_principal
            # 分支，窄表里没有 ``issue:correct_status`` ⇒ 一律拒（403）。
            subject = _verify(
                credential,
                work,
                now_ms=now,
                project_id=project,
                action=flow_lifecycle.AUTHZ_CORRECT_STATUS,
            )
            if not subject.verified:
                return _from_subject(subject)

            idem, early = _idem_begin(
                work,
                credential,
                "correct_issue_status",
                {
                    "issue_id": story_s,
                    "target_status": target_s,
                    "reason": reason_s,
                    "evidence": evidence,
                },
                idempotency_key,
            )
            if early is not None:
                return early

            current = _revision_of(story)
            expected = current if expected_revision is None else int(expected_revision)
            if expected != current:
                return _fail(
                    CODE_VERSION_CONFLICT,
                    f"revision {expected} != {current}",
                    current_revision=current,
                )

            try:
                data = flow_lifecycle.correct_status(
                    work,
                    story_s,
                    target_status=target_s,
                    reason=reason_s,
                    actor_uid=subject.uid,
                    actor_owner_uid=subject.owner_uid,
                    actor_kind=subject.kind,
                    actor_audit_uid=subject.audit_uid,
                    project_role=subject.project_role,
                    effective_uid=_effective_uid(subject),
                    evidence=evidence,
                    expected_revision=current,
                    authz_action=flow_lifecycle.AUTHZ_CORRECT_STATUS,
                    now_ms=now,
                )
            except flow_lifecycle.LifecycleError as exc:
                return _fail(exc.code, str(exc), **exc.detail)

            data = dict(data)
            data["issue_id"] = story_s
            data["story_id"] = story_s
            data["request_id"] = request_id
            result = CommandResult(
                True,
                "",
                200,
                data,
                revision=int(data.get("revision") or current),
            )
            _idem_finish(work, credential, idem, result)
            return result
    except _Unavailable as exc:
        return _fail(CODE_INTERNAL_ERROR, str(exc))


# ══════════════════════════════════════════════════════════════════════════
# ⑦b 0.4.0 · Issue 级 Review / QA 门禁判定（``review`` / ``qa``）
# ══════════════════════════════════════════════════════════════════════════

def gate_decision(
    credential: subjects.Credential | None,
    *,
    story_id: str,
    gate_key: str,
    decision: str = "pass",
    reason: str = "",
    evidence: Any = None,
    expected_revision: int | None = None,
    request_id: str = "",
    idempotency_key: str = "",
    conn: sqlite3.Connection | None = None,
    path: str | None = None,
    now_ms: int | None = None,
) -> CommandResult:
    """Issue 级门禁判定（``review`` / ``qa``）：``pass`` ⇒ ``reviewed`` / ``accepted``。

    判定与写入都在 :mod:`shepherd.flow.lifecycle_actions`（:func:`gate_decision`），
    本函数只负责鉴权、版本校验、幂等账本与事务边界 —— 与 :func:`verify` 同一形状。

    权限面（0.5.4 · #406）：maintainer 及以上走 ``issue:gate_decide``，不受责任身份
    限制；developer 走责任槽位条件动作（``issue:review_own`` / ``issue:qa_own``，
    当前 ``issues.reviewer_uid`` / ``issues.qa_uid`` 必须是我）。槽位比对、独立性
    （``self_review`` / ``self_qa``）与门禁策略仍由生命周期服务判，命令层不另造一套。
    """
    story_s = str(story_id or "").strip()
    if not story_s:
        return _fail(CODE_INVALID_ARGUMENT, "story_id 必填")
    key = str(gate_key or "").strip().lower()
    if key not in ("review", "qa"):
        return _fail(
            CODE_INVALID_ARGUMENT,
            f"gate_key 只能是 review / qa，收到 {gate_key!r}",
            gate_key=gate_key,
        )
    verdict = str(decision or "").strip().lower()
    if verdict not in _GATE_DECISIONS:
        return _fail(
            CODE_INVALID_ARGUMENT,
            f"decision 只能是 {list(_GATE_DECISIONS)}",
            decision=decision,
        )
    now = _now(now_ms)
    try:
        with _transaction(conn, path=path) as conn:
            broken = _precondition(conn, "gate_decision")
            if broken is not None:
                return broken
            story, outcome = _read_story_ref(conn, story_s)
            if story is None:
                return _fail(
                    CODE_STORY_NOT_FOUND,
                    f"story={_story_not_found_text(story_s, outcome)}",
                )
            story_s = str(story["id"] or story_s)
            project = subjects.project_of_story(conn, story_s)
            if project:
                # 0.5.4 · #406：maintainer 及以上走 issue:gate_decide（不受责任身份限制）；
                # developer 回落到责任槽位条件动作（当前 reviewer_uid / qa_uid 必须是我）。
                subject, authz_action = _verify_role_or_own(
                    credential,
                    conn,
                    now_ms=now,
                    project_id=project,
                    issue_id=story_s,
                    role_action="issue:gate_decide",
                    own_action=f"issue:{key}_own",
                    # 0.6.0 · #407 M1b：门禁角色条件走策略引擎（review_pass / qa_pass）
                    policy_effect=(
                        status_policy.EFFECT_REVIEW_PASS
                        if key == "review"
                        else status_policy.EFFECT_QA_PASS
                    ),
                    policy_to_status="reviewed" if key == "review" else "accepted",
                )
            else:
                subject, authz_action = _verify(
                    credential,
                    conn,
                    now_ms=now,
                    project_id=project,
                    action="issue:read",
                ), "issue:gate_decide"
            if not subject.verified:
                return _from_subject(subject)

            idem, early = _idem_begin(
                conn,
                credential,
                f"gate_decision:{key}",
                {
                    "story_id": story_s,
                    "gate_key": key,
                    "decision": verdict,
                    "reason": str(reason or ""),
                    "evidence": evidence,
                },
                idempotency_key,
            )
            if early is not None:
                return early

            current = _revision_of(story)
            expected = current if expected_revision is None else int(expected_revision)
            if expected != current:
                return _fail(
                    CODE_VERSION_CONFLICT,
                    f"revision {expected} != {current}",
                    current_revision=current,
                )

            try:
                data = flow_lifecycle.gate_decision(
                    conn,
                    story_s,
                    gate_key=key,
                    decision=verdict,
                    actor_uid=subject.uid,
                    actor_owner_uid=subject.owner_uid,
                    actor_kind=subject.kind,
                    actor_audit_uid=subject.audit_uid,
                    project_role=subject.project_role,
                    effective_uid=_effective_uid(subject),
                    authz_action=authz_action,
                    reason=reason,
                    evidence=evidence,
                    expected_revision=current,
                    now_ms=now,
                )
            except flow_lifecycle.LifecycleError as exc:
                return _fail(exc.code, str(exc), **exc.detail)

            data = dict(data)
            data["decision"] = verdict
            data["gate_key"] = key
            data["request_id"] = request_id
            result = CommandResult(
                True,
                "",
                200,
                data,
                revision=int(data.get("revision") or current),
            )
            _idem_finish(conn, credential, idem, result)
            return result
    except _Unavailable as exc:
        return _fail(CODE_INTERNAL_ERROR, str(exc))


_GATE_DECISIONS: tuple[str, ...] = ("pass", "rework")


# ══════════════════════════════════════════════════════════════════════════
# ⑧ archive（Story 归档 —— 收纳，不代表完成）
# ══════════════════════════════════════════════════════════════════════════

def archive(
    credential: subjects.Credential | None,
    *,
    story_id: str,
    reason: str = "",
    expected_revision: int | None = None,
    request_id: str = "",
    idempotency_key: str = "",
    actor_run_id: str = "",
    branch_id: str = "",
    conn: sqlite3.Connection | None = None,
    path: str | None = None,
    now_ms: int | None = None,
) -> CommandResult:
    """归档 Story（有项目 ⇒ ``story:archive`` = maintainer，见 #110）。

    写实现走 :func:`shepherd.flow.lifecycle_actions.archive_issue`（它再落到
    ``flow.db.archive_story`` —— **唯一公开归档写入者**，旧发布门禁在那里问一次），
    本命令只负责鉴权、版本校验与审计流水。

    🔴 037 卡 2 起「归档 = 收纳，不代表完成」：
    ``done``（唯一终态）可自动归档；**其它状态提前归档必须人类授权**
    （``human_authorization_required``；原因可选，给了就永久留痕），且归档**不写**
    ``done``，只记录 ``archived_from_status`` / ``archive_reason`` / ``archived_by``。
    没有项目归属的老 Story 只判前两级 —— 它们不在项目角色体系里，强行要求项目角色
    会让存量数据无法归档。
    """
    story_s = str(story_id or "").strip()
    if not story_s:
        return _fail(CODE_INVALID_ARGUMENT, "story_id 必填")
    now = _now(now_ms)
    try:
        with _transaction(conn, path=path) as conn:
            broken = _precondition(conn, "archive")
            if broken is not None:
                return broken
            story, outcome = _read_story_ref(conn, story_s)
            if story is None:
                return _fail(
                    CODE_STORY_NOT_FOUND,
                    f"story={_story_not_found_text(story_s, outcome)}",
                )
            story_s = str(story["id"] or story_s)
            project = subjects.project_of_story(conn, story_s)
            # 0.7.0 · #432 M3：自动化主体（``automation:<rule_id>``）走**单级**核验 ——
            # 它的授权判据绑定规则所属项目（``project_id`` 一致），没有「无项目」这一档：
            # 无项目归属的存量 Story 用自动化凭据归档一律拒（``project_mismatch``，fail closed）。
            # 普通主体的两级判定（先验身份，再按项目验 ``story:archive``）**逐字不变**。
            is_automation = automation_principal.is_automation_credential(credential)
            if is_automation:
                subject = _verify(
                    credential, conn, now_ms=now, project_id=project, action="story:archive"
                )
                if not subject.verified:
                    return _from_subject(subject)
            else:
                subject = _verify(credential, conn, now_ms=now)
                if not subject.verified:
                    return _from_subject(subject)
            # 0.3.0 · S2f：子 run / 分支上下文禁止 session 级归档
            try:
                story_switch.assert_session_level_context(
                    conn, actor_run_id=actor_run_id, branch_id=branch_id
                )
            except story_switch.StorySwitchError as exc:
                return _fail(exc.code, exc.message, **exc.details)
            if project and not is_automation:
                subject = _verify(
                    credential,
                    conn,
                    now_ms=now,
                    project_id=project,
                    action="story:archive",
                )
                if not subject.verified:
                    return _from_subject(subject)

            key, early = _idem_begin(
                conn, credential, "archive", {"story_id": story_s, "reason": reason}, idempotency_key
            )
            if early is not None:
                return early

            current = _revision_of(story)
            expected = current if expected_revision is None else int(expected_revision)
            if expected != current:
                return _fail(
                    CODE_VERSION_CONFLICT,
                    f"revision {expected} != {current}",
                    current_revision=current,
                )
            already = str(story["status"] or "").strip().lower() == "archived"
            # 归授权人：凭据主体是不是人类（个人模式的「人类授权」就落在这里）。
            actor_is_human = (
                str(subject.kind or "").strip().lower() == "human"
                or flow_lifecycle.is_human_uid(subject.uid, conn=conn)
            )
            try:
                archived = flow_lifecycle.archive_issue(
                    story_s,
                    conn=conn,
                    actor_uid=subject.uid,
                    actor_kind=subject.kind,
                    actor_audit_uid=subject.audit_uid,
                    reason=str(reason or ""),
                    human_authorized=actor_is_human,
                    # 事件由命令层统一写（带凭据主体 / 幂等键），服务层不重复记一笔
                    emit_event=False,
                    surface="flow.commands.archive",
                    now_ms=now,
                )
            except flow_lifecycle.LifecycleError as exc:
                return _fail(exc.code, str(exc), **exc.detail)
            except gate.GateBlocked as blocked:
                return _fail(
                    CODE_GATE_BLOCKED,
                    "归档被门禁拦下",
                    blockers=[b.to_dict() for b in blocked.result.blockers],
                    blocker_codes=list(blocked.result.codes),
                )
            if not archived.get("changed"):
                # 已经归档 ⇒ 幂等返回：不 bump revision、不重复记 ``story.archived``
                result = CommandResult(
                    True,
                    "",
                    200,
                    {
                        "story_id": story_s,
                        "status": "archived",
                        "revision": current,
                        "changed": False,
                        "archived_from_status": str(
                            archived.get("archived_from_status") or ""
                        ),
                        "archive_reason": str(archived.get("archive_reason") or ""),
                        "archived_by": str(archived.get("archived_by") or ""),
                        "legacy_archived": bool(archived.get("legacy_archived")),
                        "auto": bool(archived.get("auto")),
                        "completion_ready": bool(archived.get("completion_ready")),
                    },
                    revision=current,
                )
                _idem_finish(conn, credential, key, result)
                return result
            conn.execute(
                "UPDATE issues SET revision = revision + 1 WHERE id = ?", (story_s,)
            )
            from_status = str(archived.get("archived_from_status") or "")
            _emit(
                conn,
                "story.archived",
                "issue",
                story_s,
                subject=subject,
                project_id=project,
                before_rev=current,
                after_rev=current + 1,
                payload={
                    "reason": str(reason or ""),
                    "already_archived": already,
                    # 归档 = 收纳，不代表完成；原始状态与完成就绪度如实留痕
                    "archived_from_status": from_status,
                    "auto": bool(archived.get("auto")),
                    "human_authorized": actor_is_human,
                    "completion_ready": bool(archived.get("completion_ready")),
                },
                request_id=request_id,
                idempotency_key=idempotency_key,
                now_ms=now,
            )
            result = CommandResult(
                True,
                "",
                200,
                {
                    "story_id": story_s,
                    "status": "archived",
                    "revision": current + 1,
                    "changed": bool(archived.get("changed")),
                    "archived_from_status": from_status,
                    "archive_reason": str(archived.get("archive_reason") or ""),
                    "archived_by": str(archived.get("archived_by") or ""),
                    "legacy_archived": bool(archived.get("legacy_archived")),
                    "completion_ready": bool(archived.get("completion_ready")),
                    "auto": bool(archived.get("auto")),
                },
                revision=current + 1,
            )
            _idem_finish(conn, credential, key, result)
        # 🔴 事务已提交后才清锚点：回滚时锚点必须还在（否则已归档判断会「半生效」）
        flow_db.forget_story_anchors(story_s)
        return result
    except _Unavailable as exc:
        return _fail(CODE_INTERNAL_ERROR, str(exc))


# ══════════════════════════════════════════════════════════════════════════
# 辅助入口（契约要求，不是第 8/9 条业务命令）
# ══════════════════════════════════════════════════════════════════════════

_RELEASE_REASONS = ("released", "revoked", "expired", "reassigned")

#: 契约 ``Release.reason`` → ``task_claims.state``。
#: 023 的 ``state`` CHECK 只有 ``active/released/expired/revoked/revoked_no_artifact``
#: —— **没有 reassigned**：改派在库里等于「这条领取被收回」（历史行不可删），
#: 所以落 ``revoked``，真实理由留在 ``claim.released`` 事件的 payload 与响应体的
#: ``reason`` 里。硬把 ``reassigned`` 塞进 ``state`` 会被 CHECK 拒绝成 500。
_RELEASE_STATE = {
    "released": "released",
    "revoked": "revoked",
    "expired": "expired",
    "reassigned": "revoked",
}


def release_claim(
    credential: subjects.Credential | None,
    *,
    claim_id: str,
    reason: str = "released",
    fence: int | None = None,
    note: str = "",
    request_id: str = "",
    idempotency_key: str = "",
    conn: sqlite3.Connection | None = None,
    path: str | None = None,
    now_ms: int | None = None,
) -> CommandResult:
    """释放 / 撤回一条领取（``DELETE /v1/claims/{claimId}``）。

    - ``released``：领取者自己放手 ⇒ 判任务职责（``task:claim``）
    - ``revoked`` / ``reassigned``：管理员收回 ⇒ 判项目角色（``task:reassign``）

    撤权**不删账号、不删 claim 行**：只把状态置为终态，历史可审计。
    """
    claim_s = str(claim_id or "").strip()
    reason_s = str(reason or "").strip().lower()
    if not claim_s:
        return _fail(CODE_INVALID_ARGUMENT, "claim_id 必填")
    if reason_s not in _RELEASE_REASONS:
        return _fail(CODE_INVALID_ARGUMENT, f"reason 必须是 {'/'.join(_RELEASE_REASONS)}")
    now = _now(now_ms)
    try:
        with _transaction(conn, path=path) as conn:
            broken = _precondition(conn, "release_claim")
            if broken is not None:
                return broken
            row = conn.execute(
                "SELECT claim_id, task_id, uid, fence, state FROM task_claims WHERE claim_id = ?",
                (claim_s,),
            ).fetchone()
            if row is None:
                return _fail(CODE_NO_ACTIVE_CLAIM, f"claim={claim_s} 不存在")
            if str(row["state"] or "") != "active":
                return _fail(
                    CODE_NO_ACTIVE_CLAIM, f"claim={claim_s} 已不是 active（state={row['state']}）"
                )
            task_s = str(row["task_id"] or "")
            task = _read_task(conn, task_s)
            project = subjects.project_of_story(
                conn, str(task["issue_id"] or "") if task is not None else ""
            )
            admin_release = reason_s in ("revoked", "reassigned")
            subject = _verify(
                credential,
                conn,
                now_ms=now,
                project_id=project,
                action="task:reassign" if admin_release else "task:claim",
                task_id="" if admin_release else task_s,
            )
            if not subject.verified:
                return _from_subject(subject)

            key, early = _idem_begin(
                conn,
                credential,
                "release_claim",
                {"claim_id": claim_s, "reason": reason_s, "note": note},
                idempotency_key,
            )
            if early is not None:
                return early
            if fence is not None and int(fence) != int(row["fence"] or 0):
                return _fail(
                    CODE_STALE_FENCE,
                    f"fence {fence} != {row['fence']}",
                    current_fence=int(row["fence"] or 0),
                )

            conn.execute(
                "UPDATE task_claims SET state = ?, released_at_ms = ?, release_reason = ? "
                "WHERE claim_id = ? AND state = 'active'",
                (_RELEASE_STATE[reason_s], now, str(note or ""), claim_s),
            )
            conn.execute(
                "UPDATE flow_tasks SET status = CASE WHEN status = 'in_progress' THEN 'open' "
                "ELSE status END, assignee = CASE WHEN assignee = ? THEN '' ELSE assignee END, "
                "revision = revision + 1 WHERE id = ?",
                (str(row["uid"] or ""), task_s),
            )
            _emit(
                conn,
                "claim.released",
                "task",
                task_s,
                subject=subject,
                project_id=project,
                fence=int(row["fence"] or 0),
                payload={
                    "claim_id": claim_s,
                    "reason": reason_s,
                    "holder_uid": str(row["uid"] or ""),
                    "note": str(note or ""),
                },
                request_id=request_id,
                idempotency_key=idempotency_key,
                now_ms=now,
            )
            result = CommandResult(
                True,
                "",
                200,
                {
                    "claim_id": claim_s,
                    "task_id": task_s,
                    "reason": reason_s,
                    "state": _RELEASE_STATE[reason_s],
                },
            )
            _idem_finish(conn, credential, key, result)
            return result
    except _Unavailable as exc:
        return _fail(CODE_INTERNAL_ERROR, str(exc))


def revoke_claims(
    uid: str,
    *,
    actor_uid: str = "",
    note: str = "",
    conn: sqlite3.Connection | None = None,
    path: str | None = None,
    now_ms: int | None = None,
) -> CommandResult:
    """撤权配套：把某人名下**在途**领取全部标 ``revoked``（账号本身不动）。

    账号状态由身份层（``IdentityStore.set_status``）负责 —— 这里**只**处理
    「已有租约立刻失效」，与设计 §4.4「账号级撤权」配套。**不删账号、不删 claim 行**：
    历史仍可审计，新接单者继承的是 commit（不是 claim、不是交付记录）。
    """
    target = str(uid or "").strip()
    if not target:
        return _fail(CODE_INVALID_ARGUMENT, "uid 必填")
    now = _now(now_ms)
    try:
        with _transaction(conn, path=path) as conn:
            if not guard.has_table(conn, "task_claims"):
                return _fail(CODE_INTERNAL_ERROR, "task_claims 不存在（迁移 023 未装）")
            rows = conn.execute(
                "SELECT claim_id, task_id, fence FROM task_claims "
                "WHERE uid = ? AND state = 'active'",
                (target,),
            ).fetchall()
            revoked: list[dict[str, Any]] = []
            for row in rows:
                conn.execute(
                    "UPDATE task_claims SET state = 'revoked', released_at_ms = ?, "
                    "release_reason = ? WHERE claim_id = ? AND state = 'active'",
                    (now, str(note or "account revoked"), str(row["claim_id"])),
                )
                conn.execute(
                    "UPDATE flow_tasks SET status = CASE WHEN status = 'in_progress' "
                    "THEN 'open' ELSE status END, assignee = CASE WHEN assignee = ? THEN '' "
                    "ELSE assignee END, revision = revision + 1 WHERE id = ?",
                    (target, str(row["task_id"])),
                )
                _emit(
                    conn,
                    "claim.revoked",
                    "task",
                    str(row["task_id"]),
                    subject=subjects.Subject(uid=str(actor_uid or target), handle="ops"),
                    fence=int(row["fence"] or 0),
                    payload={
                        "claim_id": str(row["claim_id"]),
                        "holder_uid": target,
                        "note": str(note or ""),
                    },
                    now_ms=now,
                )
                revoked.append(
                    {"claim_id": str(row["claim_id"]), "task_id": str(row["task_id"])}
                )
            return CommandResult(
                True,
                "",
                200,
                {"uid": target, "revoked": revoked, "count": len(revoked)},
            )
    except _Unavailable as exc:
        return _fail(CODE_INTERNAL_ERROR, str(exc))


# ══════════════════════════════════════════════════════════════════════════
# ⑨ Flow 绑定：bind / supersede（换绑 = 新增一行 + 旧行 superseded）
# ══════════════════════════════════════════════════════════════════════════

#: 绑定写入需要的列（缺列 ⇒ 迁移没装，显式失败而不是写半套）。
_BINDING_REQUIRED_COLUMNS: frozenset[str] = frozenset(
    {"binding_role", "scope_kind", "scope_id", "state", "origin", "flow_gates_json"}
)


def _binding_columns_ready(conn: sqlite3.Connection) -> bool:
    """绑定表是否已带上主次 / 作用域 / 状态 / 声明快照列。"""
    return _BINDING_REQUIRED_COLUMNS <= guard.table_columns(conn, "issue_flow_bindings")


def _binding_payload(row: dict[str, Any]) -> dict[str, Any]:
    """绑定行 ⇒ 对外形状（快照列原样给出，读侧不换算）。"""
    return {
        "binding_id": int(row.get("binding_id") or 0),
        "issue_id": str(row.get("issue_id") or ""),
        "flow": str(row.get("flow") or ""),
        "binding_role": str(row.get("binding_role") or ""),
        "scope_kind": str(row.get("scope_kind") or ""),
        "scope_id": str(row.get("scope_id") or ""),
        "state": str(row.get("state") or ""),
        "origin": str(row.get("origin") or ""),
        "flow_version": str(row.get("flow_version") or ""),
        "flow_digest": str(row.get("flow_digest") or ""),
        "bound_by": str(row.get("bound_by") or ""),
        "reason": str(row.get("reason") or ""),
        "source": str(row.get("source") or ""),
        "superseded_at_ms": row.get("superseded_at_ms"),
    }


def _projection_to_primary(conn: sqlite3.Connection, issue_id: str, flow: str) -> None:
    """``issues.flow`` 兼容投影对齐到新主 Flow（真源仍是绑定行）。"""
    conn.execute(
        "UPDATE issues SET flow = ?, flow_status = 'bound',"
        " updated_at = datetime('now', 'localtime') WHERE id = ?",
        (flow, issue_id),
    )


def bind_flow(
    credential: subjects.Credential | None,
    *,
    issue_id: str,
    flow: str,
    binding_role: str = "primary",
    scope_kind: str = "",
    scope_id: str = "",
    flow_version: str = "",
    flow_digest: str = "",
    reason: str = "",
    supersede_binding_id: int | None = None,
    request_id: str = "",
    idempotency_key: str = "",
    conn: sqlite3.Connection | None = None,
    path: str | None = None,
    now_ms: int | None = None,
) -> CommandResult:
    """绑定主 / 子 Flow，并在绑定时刻固定版本（``POST .../flow-bindings``）。

    ``supersede_binding_id`` 是**换绑**：同一事务里旧行标 ``superseded``、新行落库；
    任一步失败整体回滚，旧行不会因为新行没写成而消失。
    """
    flow_s = str(flow or "").strip().lower()
    role = str(binding_role or "").strip().lower() or flow_db.FLOW_BINDING_PRIMARY
    if not flow_s:
        return _fail(CODE_INVALID_ARGUMENT, "flow 必填")
    if role not in flow_db.FLOW_BINDING_ROLES:
        return _fail(CODE_INVALID_ARGUMENT, f"binding_role 只能是 {list(flow_db.FLOW_BINDING_ROLES)}")
    if supersede_binding_id is not None:
        try:
            supersede_binding_id = int(supersede_binding_id)
        except (TypeError, ValueError):
            return _fail(CODE_INVALID_ARGUMENT, f"supersede_binding_id 必须是整数：{supersede_binding_id!r}")

    from . import templates

    snap_version, snap_digest = templates.resolve_template_snapshot(flow_s)
    if not snap_digest:
        return _fail(
            CODE_FLOW_TEMPLATE_NOT_FOUND,
            f"Flow {flow_s} 没有可固定的模板（模板缺失或读不出来）",
            flow=flow_s,
        )
    gates_snapshot = templates.resolve_flow_gates_snapshot(flow_s)
    if gates_snapshot.get("status") != templates.GATES_STATUS_OK:
        return _fail(
            CODE_GATE_UNRESOLVED,
            f"Flow {flow_s} 的 Gate 声明判不出来（{gates_snapshot.get('status')}）",
            flow=flow_s,
            status=gates_snapshot.get("status"),
        )
    wanted_version = str(flow_version or "").strip()
    wanted_digest = str(flow_digest or "").strip()
    if (wanted_version and wanted_version != snap_version) or (
        wanted_digest and wanted_digest != snap_digest
    ):
        return _fail(
            CODE_FLOW_VERSION_MISMATCH,
            "要固定的版本与当前模板不一致（版本已过期）",
            flow=flow_s,
            requested_version=wanted_version,
            requested_digest=wanted_digest,
            current_version=snap_version,
            current_digest=snap_digest,
        )

    now = _now(now_ms)
    body = {
        "issue_id": str(issue_id or "").strip(),
        "flow": flow_s,
        "binding_role": role,
        "scope_kind": str(scope_kind or "").strip().lower(),
        "scope_id": str(scope_id or "").strip(),
        "flow_version": snap_version,
        "flow_digest": snap_digest,
        "supersede_binding_id": supersede_binding_id,
    }
    try:
        with _transaction(conn, path=path) as conn:
            broken = _precondition(conn, "bind_flow")
            if broken is not None:
                return broken
            if not _binding_columns_ready(conn):
                return _fail(CODE_INTERNAL_ERROR, "issue_flow_bindings 缺少绑定模型列（迁移未装）")
            issue_s = str(body["issue_id"] or "").strip()
            story, outcome = _read_story_ref(conn, issue_s)
            if story is None:
                return _fail(
                    CODE_STORY_NOT_FOUND,
                    f"story={_story_not_found_text(issue_s, outcome)}",
                )
            issue_s = str(story["id"] or issue_s)
            project = subjects.project_of_story(conn, issue_s)
            subject = _verify(credential, conn, now_ms=now, project_id=project, action="issue:bind_flow")
            if not subject.verified:
                return _from_subject(subject)

            key, early = _idem_begin(conn, credential, "bind_flow", body, idempotency_key)
            if early is not None:
                return early

            if supersede_binding_id is not None:
                target = conn.execute(
                    "SELECT id, issue_id, state FROM issue_flow_bindings WHERE id = ?",
                    (supersede_binding_id,),
                ).fetchone()
                if target is None or str(target["issue_id"] or "") != issue_s:
                    return _fail(
                        CODE_FLOW_BINDING_NOT_FOUND,
                        f"Issue {issue_s} 没有绑定#{supersede_binding_id}",
                        binding_id=supersede_binding_id,
                    )
                if str(target["state"] or "") == flow_db.FLOW_BINDING_SUPERSEDED:
                    return _fail(
                        flow_db.ERR_FLOW_BINDING_SUPERSEDED,
                        f"绑定#{supersede_binding_id} 已停用",
                        binding_id=supersede_binding_id,
                    )
                flow_db.supersede_flow_binding(binding_id=supersede_binding_id, conn=conn, now_ms=now)

            row = flow_db.record_flow_binding(
                issue_s,
                flow_s,
                bound_by=subject.uid or "",
                reason=str(reason or ""),
                source="api",
                flow_version=snap_version,
                flow_digest=snap_digest,
                flow_gates_json=_json_text(gates_snapshot),
                binding_role=role,
                scope_kind=body["scope_kind"] or None,
                scope_id=body["scope_id"] or None,
                origin=flow_db.FLOW_BINDING_ORIGIN_NATIVE,
                conn=conn,
            )
            if role == flow_db.FLOW_BINDING_PRIMARY:
                _projection_to_primary(conn, issue_s, flow_s)

            payload = _binding_payload(row)
            payload["superseded_binding_id"] = supersede_binding_id
            _emit(
                conn,
                "issue.flow_bound",
                "issue",
                issue_s,
                subject=subject,
                project_id=project,
                payload={
                    "binding_id": payload["binding_id"],
                    "flow": flow_s,
                    "binding_role": role,
                    "scope_kind": payload["scope_kind"],
                    "scope_id": payload["scope_id"],
                    "flow_version": snap_version,
                    "flow_digest": snap_digest,
                    "superseded_binding_id": supersede_binding_id,
                },
                request_id=request_id,
                idempotency_key=idempotency_key,
                now_ms=now,
            )
            result = CommandResult(True, "", 201, payload, revision=_revision_of(story))
            _idem_finish(conn, credential, key, result)
            return result
    except flow_db.FlowBindingError as exc:
        return _fail(exc.code, str(exc), **exc.detail)
    except _Unavailable as exc:
        return _fail(CODE_INTERNAL_ERROR, str(exc))


def supersede_binding(
    credential: subjects.Credential | None,
    *,
    issue_id: str,
    binding_id: int,
    reason: str = "",
    request_id: str = "",
    idempotency_key: str = "",
    conn: sqlite3.Connection | None = None,
    path: str | None = None,
    now_ms: int | None = None,
) -> CommandResult:
    """停用一条绑定：``state='superseded'``，行上的版本与快照一个字都不改。"""
    try:
        binding_pk = int(binding_id)
    except (TypeError, ValueError):
        return _fail(CODE_INVALID_ARGUMENT, f"binding_id 必须是整数：{binding_id!r}")
    now = _now(now_ms)
    body = {"issue_id": str(issue_id or "").strip(), "binding_id": binding_pk}
    try:
        with _transaction(conn, path=path) as conn:
            broken = _precondition(conn, "supersede_binding")
            if broken is not None:
                return broken
            if not _binding_columns_ready(conn):
                return _fail(CODE_INTERNAL_ERROR, "issue_flow_bindings 缺少绑定模型列（迁移未装）")
            issue_s = str(body["issue_id"] or "").strip()
            story, outcome = _read_story_ref(conn, issue_s)
            if story is None:
                return _fail(
                    CODE_STORY_NOT_FOUND,
                    f"story={_story_not_found_text(issue_s, outcome)}",
                )
            issue_s = str(story["id"] or issue_s)
            project = subjects.project_of_story(conn, issue_s)
            subject = _verify(credential, conn, now_ms=now, project_id=project, action="issue:bind_flow")
            if not subject.verified:
                return _from_subject(subject)

            key, early = _idem_begin(conn, credential, "supersede_binding", body, idempotency_key)
            if early is not None:
                return early

            target = conn.execute(
                "SELECT id, issue_id, flow, binding_role, state FROM issue_flow_bindings WHERE id = ?",
                (binding_pk,),
            ).fetchone()
            if target is None or str(target["issue_id"] or "") != issue_s:
                return _fail(
                    CODE_FLOW_BINDING_NOT_FOUND,
                    f"Issue {issue_s} 没有绑定#{binding_pk}",
                    binding_id=binding_pk,
                )
            row = flow_db.supersede_flow_binding(binding_id=binding_pk, conn=conn, now_ms=now)

            remaining = flow_db.get_primary_flow(issue_s, conn=conn)
            if str(target["binding_role"] or "") == flow_db.FLOW_BINDING_PRIMARY and remaining is None:
                # 投影对齐：没有 active 主 Flow 了，兼容列不能再声称有。
                conn.execute(
                    "UPDATE issues SET flow = '', flow_status = 'unbound',"
                    " updated_at = datetime('now', 'localtime') WHERE id = ?",
                    (issue_s,),
                )

            payload = _binding_payload(row)
            _emit(
                conn,
                "issue.flow_binding_superseded",
                "issue",
                issue_s,
                subject=subject,
                project_id=project,
                payload={
                    "binding_id": binding_pk,
                    "flow": payload["flow"],
                    "reason": str(reason or ""),
                    "primary_flow_left": remaining is not None,
                },
                request_id=request_id,
                idempotency_key=idempotency_key,
                now_ms=now,
            )
            result = CommandResult(True, "", 200, payload, revision=_revision_of(story))
            _idem_finish(conn, credential, key, result)
            return result
    except flow_db.FlowBindingError as exc:
        return _fail(exc.code, str(exc), **exc.detail)
    except KeyError as exc:
        return _fail(CODE_FLOW_BINDING_NOT_FOUND, str(exc), binding_id=binding_pk)
    except _Unavailable as exc:
        return _fail(CODE_INTERNAL_ERROR, str(exc))


def transition_issue(
    credential: subjects.Credential | None,
    *,
    issue_id: str,
    action: str,
    reason: str = "",
    evidence: Any = None,
    verifier_uid: str = "",
    decision: str = "",
    expected_revision: int | None = None,
    request_id: str = "",
    idempotency_key: str = "",
    conn: sqlite3.Connection | None = None,
    path: str | None = None,
    now_ms: int | None = None,
) -> CommandResult:
    """生命周期迁移的唯一入口：按 ``actionKey`` 分派到 ``complete`` / ``verify`` / 门禁判定。"""
    act = str(action or "").strip().lower()
    if not lifecycle_vocab.is_known_action(act):
        # 0.6.0 · #407 M1c：词表外的 actionKey 允许是**自定义迁移**的稳定
        # ``transition_key``（``effect=normal``，读面 ``actions_for_row`` 与
        # ``GET /v1/issues/{id}/workflow`` 会把它们列出来）。不是任何策略里的
        # 迁移 key ⇒ 仍然 400（``reason=unknown_transition`` + 可用动作清单）。
        return normal_transition(
            credential,
            issue_id=issue_id,
            transition_key=act,
            reason=reason,
            expected_revision=expected_revision,
            request_id=request_id,
            idempotency_key=idempotency_key,
            conn=conn,
            path=path,
            now_ms=now_ms,
        )
    common = {
        "story_id": issue_id,
        "expected_revision": expected_revision,
        "request_id": request_id,
        "idempotency_key": idempotency_key,
        "conn": conn,
        "path": path,
        "now_ms": now_ms,
    }
    if act == lifecycle_vocab.ACTION_START:
        result = start(credential, **common)
    elif act == lifecycle_vocab.ACTION_RESOLVE:
        result = complete(credential, **common)
    elif act in (lifecycle_vocab.ACTION_REVIEW, lifecycle_vocab.ACTION_QA):
        # 0.4.0（054）：Issue 级门禁判定（``review`` / ``qa``）—— 设计 §3.2.1。
        # ``decision`` 缺省 ``pass``；``rework`` 走专用端点 ``POST .../review`` | ``.../qa``。
        result = gate_decision(
            credential,
            gate_key=act,
            decision=str(decision or "").strip().lower() or "pass",
            reason=reason,
            evidence=evidence,
            **common,
        )
    else:
        result = verify(
            credential,
            decision="pass" if act == lifecycle_vocab.ACTION_CONFIRM else "reopen",
            reason=reason,
            evidence=evidence,
            verifier_uid=verifier_uid,
            **common,
        )
    if not result.ok:
        return result
    data = dict(result.data)
    data["action"] = act
    data.setdefault("issue_id", str(issue_id or ""))
    return CommandResult(
        True, "", result.http_status, data, revision=result.revision, replayed=result.replayed
    )


def _json_text(value: Any) -> str:
    """Gate 声明快照 ⇒ 落库文本（排序稳定：同一模板永远同一串）。"""
    import json

    return json.dumps(value, ensure_ascii=False, sort_keys=True)


# ══════════════════════════════════════════════════════════════════════════
# ⑧ 0.3.0 · S1a · agent run 生命周期（create / claim / heartbeat / finish / cancel）
#
# 事务边界仍在本模块：每条命令一个 ``BEGIN IMMEDIATE``；状态机判定与事件编排在
# ``flow/agent_run_lifecycle.py``（repository 之上的一层），本层只做
# 凭据核验 → 幂等账本 → 委派 → 领域事件 → ``CommandResult``。
# 🔴 业务失败在事务**内**捕获后返回 → 惰性过期等已发生的写随事务提交（设计 §18.2）。
# ══════════════════════════════════════════════════════════════════════════


def create_agent_run(
    credential: subjects.Credential | None,
    *,
    project_id: str = "",
    parent_run_id: str = "",
    owner_profile: str = "",
    role: str = "executor",
    run_request_id: str = "",
    provider: str = "native",
    route_id: str = "",
    overrides: dict[str, Any] | None = None,
    context: dict[str, Any] | None = None,
    branch_id: str = "",
    catalog: agent_run_routes.RouteCatalog | None = None,
    request_id: str = "",
    idempotency_key: str = "",
    conn: sqlite3.Connection | None = None,
    path: str | None = None,
    now_ms: int | None = None,
) -> CommandResult:
    """创建 manual run（``POST /v1/agent-runs``）。

    - ``kind=manual`` / ``trigger_kind=manual``，初始 ``queued``；
    - 同 owner 同 ``request_id`` 重复创建 ⇒ 返回**同一 run**（200，``replayed`` 语义
      由 ``created=False`` 体现）；不写新行、不重复写事件；
    - provider capability 在写入前判定：非 ``native`` ⇒ 400 ``provider_unsupported``；
    - 0.3.0 S2a：``route_id`` / ``overrides`` 在写入前解析并冻结 ``route_snapshot_json``；
      chain 失败（未知 / 未授权 / 不可用 / 模型不在 allowlist / 权限越权）⇒ 在写库之前
      返回稳定错误码（fail closed），不留下半条 run。
    - 0.3.0 S2b1：``context`` 在写入前解析并冻结 ``context_manifest_json``（默认
      ``spawn`` fresh；``fork`` 只从父 run 的 verified checkpoint 前缀截取）；
      校验失败同样在建 run 之前拒绝。
    """
    now = _now(now_ms)
    if context is not None and not isinstance(context, dict):
        return _fail(CODE_INVALID_ARGUMENT, "context_not_object", field="context")
    body = {
        "project_id": str(project_id or ""),
        "parent_run_id": str(parent_run_id or ""),
        "owner_profile": str(owner_profile or ""),
        "role": str(role or "executor"),
        "request_id": str(run_request_id or ""),
        "provider": str(provider or "native"),
        "route_id": str(route_id or ""),
        "overrides": dict(overrides or {}),
        "context": dict(context or {}),
        "branch_id": str(branch_id or ""),
    }
    try:
        with _transaction(conn, path=path) as conn:
            broken = _precondition(conn, "create_agent_run")
            if broken is not None:
                return broken
            subject = _verify(credential, conn, now_ms=now)
            if not subject.verified:
                return _from_subject(subject)
            key, early = _idem_begin(conn, credential, "create_agent_run", body, idempotency_key)
            if early is not None:
                return early
            try:
                outcome = agent_run_lifecycle.create_run(
                    conn,
                    viewer_uid=subject.uid,
                    viewer_owner_uid=subject.owner_uid,
                    project_id=body["project_id"] or None,
                    parent_run_id=body["parent_run_id"] or None,
                    owner_profile=body["owner_profile"],
                    role=body["role"],
                    request_id=body["request_id"],
                    provider=body["provider"],
                    route_id=body["route_id"],
                    overrides=body["overrides"],
                    context=body["context"],
                    branch_id=body["branch_id"],
                    catalog=catalog,
                    now_ms=now,
                )
            except agent_run_lifecycle.LifecycleError as exc:
                return _fail(exc.code, exc.message, **exc.details)
            run = dict(outcome["run"])
            created = bool(outcome["created"])
            if created:
                _emit(
                    conn,
                    "agent_run.created",
                    "agent_run",
                    str(run["run_id"]),
                    subject=subject,
                    project_id=str(run.get("project_id") or ""),
                    payload={
                        "kind": run["kind"],
                        "trigger_kind": run["trigger_kind"],
                        "parent_run_id": run.get("parent_run_id"),
                        "request_id": body["request_id"],
                        "branch_id": run.get("branch_id"),
                        "route_id": run.get("route_id", ""),
                        "route_kind": run.get("route_kind", ""),
                        "llm_model": run.get("llm_model", ""),
                        "context_mode": run.get("context_mode", ""),
                        "context_manifest_digest": str(
                            (run.get("context_manifest") or {}).get("digest") or ""
                        ),
                    },
                    request_id=request_id,
                    idempotency_key=idempotency_key,
                    now_ms=now,
                )
            result = CommandResult(True, "", 201 if created else 200, run)
            _idem_finish(conn, credential, key, result)
            return result
    except _Unavailable as exc:
        return _fail(CODE_INTERNAL_ERROR, str(exc))


def create_agent_branch(
    credential: subjects.Credential | None,
    *,
    project_id: str = "",
    name: str = "",
    file_scope: Any = None,
    base_commit: str = "",
    base_checkpoint_id: str = "",
    base_context_digest: str = "",
    base_preset_id: str = "",
    preset_generation: int = 0,
    coordination_mode: str = "",
    profile_id: str = "",
    created_by_run_id: str = "",
    issue_id: str = "",
    task_id: str = "",
    env_recipe_ref: str = "",
    request_id: str = "",
    idempotency_key: str = "",
    conn: sqlite3.Connection | None = None,
    path: str | None = None,
    now_ms: int | None = None,
    recipes_path: str | None = None,
) -> CommandResult:
    """创建工程分支（``POST /v1/agent-branches``）。

    0.3.0 · S2b2：解析项目工程仓库 → 探测 worktree 能力（不支持 fail closed：
    ``git_worktree_unsupported``）→ 归一化 ``file_scope`` → 临时 index 生成
    ``snapshot_commit``（不改源 index / 工作区）→ 建独立 worktree → 落分支行。
    任何拒绝都在写库之前（不留下半条分支 / 悬空 worktree）。
    0.3.0 · S2b3：``env_recipe_ref`` 只查服务端声明目录（未知 / 非法 ⇒ fail
    closed），创建时写 env 指纹；有 recipe ⇒ ``env_state=pending``，无 ⇒ ``baseline``。
    """
    now = _now(now_ms)
    if file_scope is not None and not isinstance(file_scope, (list, tuple)):
        return _fail(CODE_INVALID_ARGUMENT, "file_scope_not_array", field="file_scope")
    body = {
        "project_id": str(project_id or ""),
        "name": str(name or ""),
        "file_scope": [str(item) for item in (file_scope or [])],
        "base_commit": str(base_commit or ""),
        "base_checkpoint_id": str(base_checkpoint_id or ""),
        "base_context_digest": str(base_context_digest or ""),
        "base_preset_id": str(base_preset_id or ""),
        "preset_generation": int(preset_generation or 0),
        "coordination_mode": str(coordination_mode or ""),
        "profile_id": str(profile_id or ""),
        "created_by_run_id": str(created_by_run_id or ""),
        "issue_id": str(issue_id or ""),
        "task_id": str(task_id or ""),
        "env_recipe_ref": str(env_recipe_ref or ""),
    }
    try:
        with _transaction(conn, path=path) as conn:
            broken = _precondition(conn, "create_agent_branch")
            if broken is not None:
                return broken
            subject = _verify(
                credential,
                conn,
                now_ms=now,
                project_id=body["project_id"],
                action="agent_branch:create",
            )
            if not subject.verified:
                return _from_subject(subject)
            key, early = _idem_begin(
                conn, credential, "create_agent_branch", body, idempotency_key
            )
            if early is not None:
                if early.ok and early.replayed and early.http_status == 201:
                    return CommandResult(
                        True, "", 200, early.data, revision=early.revision, replayed=True
                    )
                return early
            try:
                branch = agent_branch_lifecycle.create_branch(
                    conn,
                    viewer_uid=subject.uid,
                    project_id=body["project_id"],
                    name=body["name"],
                    file_scope=file_scope,
                    base_commit=body["base_commit"],
                    base_checkpoint_id=body["base_checkpoint_id"],
                    base_context_digest=body["base_context_digest"],
                    base_preset_id=body["base_preset_id"],
                    preset_generation=body["preset_generation"],
                    coordination_mode=body["coordination_mode"],
                    profile_id=body["profile_id"],
                    created_by_run_id=body["created_by_run_id"],
                    issue_id=body["issue_id"],
                    task_id=body["task_id"],
                    env_recipe_ref=body["env_recipe_ref"],
                    recipes_path=recipes_path,
                    now_ms=now,
                )
            except agent_branch_lifecycle.BranchError as exc:
                return _fail(exc.code, exc.message, **exc.details)
            _emit(
                conn,
                "agent_branch.created",
                "agent_branch",
                str(branch["branch_id"]),
                subject=subject,
                project_id=body["project_id"],
                payload={
                    "branch_id": branch["branch_id"],
                    "project_id": branch.get("project_id"),
                    "base_commit": branch.get("base_commit", ""),
                    "base_snapshot_commit": branch.get("base_snapshot_commit", ""),
                    "head_commit": branch.get("head_commit", ""),
                    "file_scope": list(branch.get("file_scope") or []),
                    "workspace_ref": branch.get("workspace_ref", ""),
                    "acceptance_state": branch.get("acceptance_state", ""),
                    "env_recipe_ref": branch.get("env_recipe_ref", ""),
                    "env_state": branch.get("env_state", ""),
                    "env_fingerprint_digest": str(
                        (branch.get("env_fingerprint") or {}).get("digest") or ""
                    ),
                },
                request_id=request_id,
                idempotency_key=idempotency_key,
                now_ms=now,
            )
            result = CommandResult(True, "", 201, dict(branch))
            _idem_finish(conn, credential, key, result)
            return result
    except _Unavailable as exc:
        return _fail(CODE_INTERNAL_ERROR, str(exc))


def _branch_env_subject(
    conn: sqlite3.Connection,
    credential: subjects.Credential | None,
    *,
    branch_id: str,
    now: int,
) -> tuple[subjects.Subject | None, dict[str, Any] | None, CommandResult | None]:
    """env:verify / env:cleanup 共用的主体 + owner 隔离 + 项目级鉴权。

    返回 ``(subject, branch, failure_result)``：``failure_result`` 非 None ⇒ 直接返回它。
    """
    subject = _verify(credential, conn, now_ms=now)
    if not subject.verified:
        return None, None, _from_subject(subject)
    branch = agent_branch_env.find_visible_branch(conn, branch_id, subject.uid)
    if branch is None:
        return None, None, _fail(
            agent_branch_env.CODE_AGENT_BRANCH_NOT_FOUND,
            f"branch={branch_id} 不存在或不可见",
            branch_id=branch_id,
        )
    project_id = str(branch.get("project_id") or "")
    if project_id:
        scoped = _verify(
            credential,
            conn,
            now_ms=now,
            project_id=project_id,
            action="agent_branch:env",
        )
        if not scoped.verified:
            return None, None, _from_subject(scoped)
    return subject, branch, None


def verify_agent_branch_env(
    credential: subjects.Credential | None,
    *,
    branch_id: str,
    request_id: str = "",
    idempotency_key: str = "",
    conn: sqlite3.Connection | None = None,
    path: str | None = None,
    now_ms: int | None = None,
    recipes_path: str | None = None,
) -> CommandResult:
    """环境验证 / 重算指纹（``POST /v1/agent-branches/{branchId}/env:verify``）。

    0.3.0 · S2b3：重算指纹（不一致 ⇒ ``drift``）；无 recipe ⇒ 确认 ``baseline``；
    有 recipe ⇒ 重跑 ``prepare`` + ``verify``（成功 ``verified``，非零 / 超时
    ``failed``）。响应只给状态与摘要（**不含** argv / 子进程环境 / 原始输出）。
    """
    branch_s = str(branch_id or "").strip()
    if not branch_s:
        return _fail(CODE_INVALID_ARGUMENT, "branch_id_required", field="branch_id")
    now = _now(now_ms)
    body = {"branch_id": branch_s}
    try:
        with _transaction(conn, path=path) as conn:
            broken = _precondition(conn, "verify_agent_branch_env")
            if broken is not None:
                return broken
            key, early = _idem_begin(
                conn, credential, "verify_agent_branch_env", body, idempotency_key
            )
            if early is not None:
                return early
            subject, branch, failure = _branch_env_subject(
                conn, credential, branch_id=branch_s, now=now
            )
            if failure is not None:
                return failure
            assert subject is not None and branch is not None  # noqa: S101
            project_id = str(branch.get("project_id") or "")
            try:
                outcome = agent_branch_env.verify_branch_env(
                    conn,
                    viewer_uid=subject.uid,
                    branch_id=branch_s,
                    now_ms=now,
                    recipes_path=recipes_path,
                )
            except agent_branch_env.EnvError as exc:
                return _fail(exc.code, exc.message, **exc.details)
            _emit(
                conn,
                "agent_branch.env_verified",
                "agent_branch",
                branch_s,
                subject=subject,
                project_id=project_id,
                payload={
                    "branch_id": branch_s,
                    "env_state": outcome.get("env_state", ""),
                    "env_recipe_ref": outcome.get("env_recipe_ref", ""),
                    "fingerprint_digest": outcome.get("fingerprint_digest", ""),
                    "fingerprint_matches": bool(outcome.get("fingerprint_matches")),
                    "summary": outcome.get("summary", ""),
                },
                request_id=request_id,
                idempotency_key=idempotency_key,
                now_ms=now,
            )
            result = CommandResult(True, "", 200, dict(outcome))
            _idem_finish(conn, credential, key, result)
            return result
    except _Unavailable as exc:
        return _fail(CODE_INTERNAL_ERROR, str(exc))


def cleanup_agent_branch_env(
    credential: subjects.Credential | None,
    *,
    branch_id: str,
    request_id: str = "",
    idempotency_key: str = "",
    conn: sqlite3.Connection | None = None,
    path: str | None = None,
    now_ms: int | None = None,
    recipes_path: str | None = None,
) -> CommandResult:
    """环境清理（``POST /v1/agent-branches/{branchId}/env:cleanup``）。

    0.3.0 · S2b3：执行 recipe ``cleanup`` argv；**绝不删除 worktree**（由后续
    discard 流程处理）。失败 / 超时也记录（``env_state=failed`` + 审计事件）。
    """
    branch_s = str(branch_id or "").strip()
    if not branch_s:
        return _fail(CODE_INVALID_ARGUMENT, "branch_id_required", field="branch_id")
    now = _now(now_ms)
    body = {"branch_id": branch_s}
    try:
        with _transaction(conn, path=path) as conn:
            broken = _precondition(conn, "cleanup_agent_branch_env")
            if broken is not None:
                return broken
            key, early = _idem_begin(
                conn, credential, "cleanup_agent_branch_env", body, idempotency_key
            )
            if early is not None:
                return early
            subject, branch, failure = _branch_env_subject(
                conn, credential, branch_id=branch_s, now=now
            )
            if failure is not None:
                return failure
            assert subject is not None and branch is not None  # noqa: S101
            project_id = str(branch.get("project_id") or "")
            try:
                outcome = agent_branch_env.cleanup_branch_env(
                    conn,
                    viewer_uid=subject.uid,
                    branch_id=branch_s,
                    now_ms=now,
                    recipes_path=recipes_path,
                )
            except agent_branch_env.EnvError as exc:
                return _fail(exc.code, exc.message, **exc.details)
            _emit(
                conn,
                "agent_branch.env_cleanup",
                "agent_branch",
                branch_s,
                subject=subject,
                project_id=project_id,
                payload={
                    "branch_id": branch_s,
                    "env_state": outcome.get("env_state", ""),
                    "cleanup_status": outcome.get("cleanup_status", ""),
                    "summary": outcome.get("summary", ""),
                    "worktree_removed": False,
                },
                request_id=request_id,
                idempotency_key=idempotency_key,
                now_ms=now,
            )
            result = CommandResult(True, "", 200, dict(outcome))
            _idem_finish(conn, credential, key, result)
            return result
    except _Unavailable as exc:
        return _fail(CODE_INTERNAL_ERROR, str(exc))


def rebaseline_agent_branch_env(
    credential: subjects.Credential | None,
    *,
    branch_id: str,
    actor_run_id: str = "",
    reason: str = "",
    request_id: str = "",
    idempotency_key: str = "",
    conn: sqlite3.Connection | None = None,
    path: str | None = None,
    now_ms: int | None = None,
    recipes_path: str | None = None,
) -> CommandResult:
    """环境基线推进（``POST /v1/agent-branches/{branchId}/env:rebaseline``）。

    0.3.0 · F1 · #208：分支提交推进 worktree ``head_commit`` 后冻结指纹必然 drift；
    本命令按当前 head 重算指纹并持久化（有 recipe ⇒ 跑 ``prepare`` → ``verify``，
    成功 ``verified``；无 recipe ⇒ baseline 校验后 ``baseline``）。**失败 fail
    closed**：不写回、不降级。仅 owner / 父 run / 授权控制器可调用（producer run
    与任意 child run 403 ``env_rebaseline_not_allowed``），且仅
    ``changes_requested`` / ``conflicted`` 分支可调用（409
    ``env_rebaseline_not_applicable``）。
    """
    branch_s = str(branch_id or "").strip()
    if not branch_s:
        return _fail(CODE_INVALID_ARGUMENT, "branch_id_required", field="branch_id")
    now = _now(now_ms)
    body = {
        "branch_id": branch_s,
        "actor_run_id": str(actor_run_id or ""),
        "reason": str(reason or ""),
    }
    try:
        with _transaction(conn, path=path) as conn:
            broken = _precondition(conn, "rebaseline_agent_branch_env")
            if broken is not None:
                return broken
            key, early = _idem_begin(
                conn, credential, "rebaseline_agent_branch_env", body, idempotency_key
            )
            if early is not None:
                return early
            subject, branch, failure = _branch_env_subject(
                conn, credential, branch_id=branch_s, now=now
            )
            if failure is not None:
                return failure
            assert subject is not None and branch is not None  # noqa: S101
            project_id = str(branch.get("project_id") or "")
            try:
                outcome = agent_branch_env.rebaseline_branch_env(
                    conn,
                    viewer_uid=subject.uid,
                    branch_id=branch_s,
                    now_ms=now,
                    recipes_path=recipes_path,
                    actor_run_id=body["actor_run_id"],
                    reason=body["reason"],
                    request_id=request_id,
                )
            except agent_branch_env.EnvError as exc:
                return _fail(exc.code, exc.message, **exc.details)
            _emit(
                conn,
                "agent_branch.env_rebaselined",
                "agent_branch",
                branch_s,
                subject=subject,
                project_id=project_id,
                payload={
                    "branch_id": branch_s,
                    "env_state": outcome.get("env_state", ""),
                    "previous_env_state": outcome.get("previous_env_state", ""),
                    "env_recipe_ref": outcome.get("env_recipe_ref", ""),
                    "fingerprint_digest": outcome.get("fingerprint_digest", ""),
                    "head_commit": outcome.get("head_commit", ""),
                    "summary": outcome.get("summary", ""),
                    "actor_run_id": body["actor_run_id"],
                    "reason": body["reason"],
                },
                request_id=request_id,
                idempotency_key=idempotency_key,
                now_ms=now,
            )
            result = CommandResult(True, "", 200, dict(outcome))
            _idem_finish(conn, credential, key, result)
            return result
    except _Unavailable as exc:
        return _fail(CODE_INTERNAL_ERROR, str(exc))


def preview_agent_run(
    credential: subjects.Credential | None,
    *,
    parent_run_id: str = "",
    owner_profile: str = "",
    route_id: str = "",
    overrides: dict[str, Any] | None = None,
    catalog: agent_run_routes.RouteCatalog | None = None,
    conn: sqlite3.Connection | None = None,
    path: str | None = None,
    now_ms: int | None = None,
) -> CommandResult:
    """route 解析预览（``POST /v1/agent-runs/preview``）—— **只解析不落库**。

    与 :func:`create_agent_run` 共用 ``agent_run_lifecycle.preview_run``（同一个
    ``resolve_route`` 判据），因此「预览通过 ⇔ 同样入参创建也会通过」；
    **不开写事务、不写 run / 事件 / 幂等账本**（没有副作用）。
    """
    now = _now(now_ms)
    try:
        if conn is not None:
            return _preview_on(
                conn,
                credential,
                now=now,
                parent_run_id=parent_run_id,
                owner_profile=owner_profile,
                route_id=route_id,
                overrides=overrides,
                catalog=catalog,
            )
        work = _connect(path)
        try:
            return _preview_on(
                work,
                credential,
                now=now,
                parent_run_id=parent_run_id,
                owner_profile=owner_profile,
                route_id=route_id,
                overrides=overrides,
                catalog=catalog,
            )
        finally:
            work.close()
    except _Unavailable as exc:
        return _fail(CODE_INTERNAL_ERROR, str(exc))


def _preview_on(
    conn: sqlite3.Connection,
    credential: subjects.Credential | None,
    *,
    now: int,
    parent_run_id: str,
    owner_profile: str,
    route_id: str,
    overrides: dict[str, Any] | None,
    catalog: agent_run_routes.RouteCatalog | None,
) -> CommandResult:
    broken = _precondition(conn, "preview_agent_run")
    if broken is not None:
        return broken
    subject = _verify(credential, conn, now_ms=now)
    if not subject.verified:
        return _from_subject(subject)
    try:
        preview = agent_run_lifecycle.preview_run(
            conn,
            viewer_uid=subject.uid,
            viewer_owner_uid=subject.owner_uid,
            parent_run_id=parent_run_id or None,
            owner_profile=owner_profile,
            route_id=route_id,
            overrides=overrides,
            catalog=catalog,
            now_ms=now,
        )
    except agent_run_lifecycle.LifecycleError as exc:
        return _fail(exc.code, exc.message, **exc.details)
    return CommandResult(True, "", 200, preview)


def preview_agent_run_context(
    credential: subjects.Credential | None,
    *,
    parent_run_id: str = "",
    context: dict[str, Any] | None = None,
    conn: sqlite3.Connection | None = None,
    path: str | None = None,
    now_ms: int | None = None,
) -> CommandResult:
    """context manifest 解析预览（``POST /v1/agent-runs/context-manifest:preview``）—— **只解析不落库**。

    与 create / attach 共用同一个 ``agent_run_context.resolve_context`` 判据；
    不开写事务、不写 run / 事件 / 幂等账本（没有副作用）。父 run 必须可见（owner 隔离）。
    """
    now = _now(now_ms)
    if context is not None and not isinstance(context, dict):
        return _fail(CODE_INVALID_ARGUMENT, "context_not_object", field="context")
    try:
        if conn is not None:
            return _preview_context_on(
                conn, credential, now=now, parent_run_id=parent_run_id, context=context
            )
        work = _connect(path)
        try:
            return _preview_context_on(
                work, credential, now=now, parent_run_id=parent_run_id, context=context
            )
        finally:
            work.close()
    except _Unavailable as exc:
        return _fail(CODE_INTERNAL_ERROR, str(exc))


def _preview_context_on(
    conn: sqlite3.Connection,
    credential: subjects.Credential | None,
    *,
    now: int,
    parent_run_id: str,
    context: dict[str, Any] | None,
) -> CommandResult:
    broken = _precondition(conn, "preview_agent_run_context")
    if broken is not None:
        return broken
    subject = _verify(credential, conn, now_ms=now)
    if not subject.verified:
        return _from_subject(subject)
    try:
        preview = agent_run_lifecycle.preview_context(
            conn,
            viewer_uid=subject.uid,
            parent_run_id=parent_run_id or None,
            context=context,
        )
    except agent_run_lifecycle.LifecycleError as exc:
        return _fail(exc.code, exc.message, **exc.details)
    return CommandResult(True, "", 200, preview)


def attach_agent_run_context(
    credential: subjects.Credential | None,
    *,
    run_id: str,
    context: dict[str, Any] | None = None,
    request_id: str = "",
    idempotency_key: str = "",
    conn: sqlite3.Connection | None = None,
    path: str | None = None,
    now_ms: int | None = None,
) -> CommandResult:
    """把 context manifest 附着到尚无 manifest 的 run（``POST /v1/agent-runs/{runId}/context-manifest``）。

    **write-once**：已有 ``context_mode`` / manifest ⇒ 409 ``context_manifest_immutable``；
    解析校验与 create 完全相同（fork 只从 verified checkpoint 前缀截取）。
    """
    run_s = str(run_id or "").strip()
    if not run_s:
        return _fail(CODE_INVALID_ARGUMENT, "run_id_required")
    if context is not None and not isinstance(context, dict):
        return _fail(CODE_INVALID_ARGUMENT, "context_not_object", field="context")
    now = _now(now_ms)
    body = {"run_id": run_s, "context": dict(context or {})}
    try:
        with _transaction(conn, path=path) as conn:
            broken = _precondition(conn, "attach_agent_run_context")
            if broken is not None:
                return broken
            subject = _verify(credential, conn, now_ms=now)
            if not subject.verified:
                return _from_subject(subject)
            key, early = _idem_begin(
                conn, credential, "attach_agent_run_context", body, idempotency_key
            )
            if early is not None:
                return early
            try:
                outcome = agent_run_lifecycle.attach_context(
                    conn,
                    viewer_uid=subject.uid,
                    run_id=run_s,
                    context=body["context"],
                    now_ms=now,
                )
            except agent_run_lifecycle.LifecycleError as exc:
                return _fail(exc.code, exc.message, **exc.details)
            run = dict(outcome["run"])
            _emit(
                conn,
                "agent_run.context_attached",
                "agent_run",
                run_s,
                subject=subject,
                project_id=str(run.get("project_id") or ""),
                payload={
                    "context_mode": str(run.get("context_mode") or ""),
                    "context_manifest_digest": str(
                        (run.get("context_manifest") or {}).get("digest") or ""
                    ),
                },
                request_id=request_id,
                idempotency_key=idempotency_key,
                now_ms=now,
            )
            result = CommandResult(True, "", 200, run)
            _idem_finish(conn, credential, key, result)
            return result
    except _Unavailable as exc:
        return _fail(CODE_INTERNAL_ERROR, str(exc))


def claim_agent_run(
    credential: subjects.Credential | None,
    *,
    run_id: str,
    worker_id: str,
    provider: str = "native",
    request_id: str = "",
    idempotency_key: str = "",
    conn: sqlite3.Connection | None = None,
    path: str | None = None,
    now_ms: int | None = None,
    recipes_path: str | None = None,
) -> CommandResult:
    """worker 领取 run（``POST /v1/agent-runs/{runId}/claim``）。

    CAS + 唯一 active attempt：两个 worker 抢同一 run 只有一个成功（200）；
    另一个 409 ``already_claimed``。租约过期 ⇒ 旧 attempt 落 ``stale``、run 转
    ``interrupted``，随后本次 claim 以 ``reclaim`` 建新 attempt（``attempt_no`` +1）。
    """
    run_s = str(run_id or "").strip()
    if not run_s:
        return _fail(CODE_INVALID_ARGUMENT, "run_id_required")
    worker_s = str(worker_id or "").strip()
    if not worker_s:
        return _fail(CODE_INVALID_ARGUMENT, "worker_id_required")
    now = _now(now_ms)
    body = {"run_id": run_s, "worker_id": worker_s, "provider": str(provider or "native")}
    try:
        with _transaction(conn, path=path) as conn:
            broken = _precondition(conn, "claim_agent_run")
            if broken is not None:
                return broken
            subject = _verify(credential, conn, now_ms=now)
            if not subject.verified:
                return _from_subject(subject)
            key, early = _idem_begin(conn, credential, "claim_agent_run", body, idempotency_key)
            if early is not None:
                return early
            try:
                outcome = agent_run_lifecycle.claim_run(
                    conn,
                    viewer_uid=subject.uid,
                    run_id=run_s,
                    worker_id=worker_s,
                    provider=body["provider"],
                    now_ms=now,
                    recipes_path=recipes_path,
                )
            except agent_run_lifecycle.LifecycleError as exc:
                return _fail(exc.code, exc.message, **exc.details)
            run = dict(outcome["run"])
            attempt = dict(outcome["attempt"])
            _emit(
                conn,
                "agent_run.claimed",
                "agent_run",
                run_s,
                subject=subject,
                project_id=str(run.get("project_id") or ""),
                payload={
                    "attempt_id": attempt["attempt_id"],
                    "attempt_no": attempt["attempt_no"],
                    "worker_id": worker_s,
                },
                request_id=request_id,
                idempotency_key=idempotency_key,
                now_ms=now,
            )
            result = CommandResult(True, "", 200, {"run": run, "attempt": attempt})
            _idem_finish(conn, credential, key, result)
            return result
    except _Unavailable as exc:
        return _fail(CODE_INTERNAL_ERROR, str(exc))


def heartbeat_agent_run(
    credential: subjects.Credential | None,
    *,
    run_id: str,
    attempt_id: str,
    request_id: str = "",
    idempotency_key: str = "",
    conn: sqlite3.Connection | None = None,
    path: str | None = None,
    now_ms: int | None = None,
) -> CommandResult:
    """worker 报活 + 续租（``POST /v1/agent-runs/{runId}/heartbeat``）。

    旧 attempt / 租约过期 / 非当前 active ⇒ 409 ``stale_attempt``（过期者顺手落
    ``stale`` + run ``interrupted``）。
    """
    run_s = str(run_id or "").strip()
    attempt_s = str(attempt_id or "").strip()
    if not run_s:
        return _fail(CODE_INVALID_ARGUMENT, "run_id_required")
    if not attempt_s:
        return _fail(CODE_INVALID_ARGUMENT, "attempt_id_required")
    now = _now(now_ms)
    body = {"run_id": run_s, "attempt_id": attempt_s}
    try:
        with _transaction(conn, path=path) as conn:
            broken = _precondition(conn, "heartbeat_agent_run")
            if broken is not None:
                return broken
            subject = _verify(credential, conn, now_ms=now)
            if not subject.verified:
                return _from_subject(subject)
            key, early = _idem_begin(conn, credential, "heartbeat_agent_run", body, idempotency_key)
            if early is not None:
                return early
            try:
                outcome = agent_run_lifecycle.heartbeat_run(
                    conn,
                    viewer_uid=subject.uid,
                    run_id=run_s,
                    attempt_id=attempt_s,
                    now_ms=now,
                )
            except agent_run_lifecycle.LifecycleError as exc:
                return _fail(exc.code, exc.message, **exc.details)
            run = dict(outcome["run"])
            attempt = dict(outcome["attempt"])
            _emit(
                conn,
                "agent_run.heartbeat",
                "agent_run",
                run_s,
                subject=subject,
                project_id=str(run.get("project_id") or ""),
                payload={
                    "attempt_id": attempt["attempt_id"],
                    "lease_expires_at_ms": outcome["lease_expires_at_ms"],
                },
                request_id=request_id,
                idempotency_key=idempotency_key,
                now_ms=now,
            )
            result = CommandResult(
                True,
                "",
                200,
                {
                    "run_id": run["run_id"],
                    "attempt_id": attempt["attempt_id"],
                    "server_time_ms": int(outcome["server_time_ms"]),
                    "lease_expires_at_ms": int(outcome["lease_expires_at_ms"]),
                    "status": run["status"],
                },
            )
            _idem_finish(conn, credential, key, result)
            return result
    except _Unavailable as exc:
        return _fail(CODE_INTERNAL_ERROR, str(exc))


def finish_agent_run(
    credential: subjects.Credential | None,
    *,
    run_id: str,
    attempt_id: str,
    status: str,
    waiting_reason: str = "",
    error_code: str = "",
    error_summary: str = "",
    request_id: str = "",
    idempotency_key: str = "",
    conn: sqlite3.Connection | None = None,
    path: str | None = None,
    now_ms: int | None = None,
) -> CommandResult:
    """worker 写 attempt 结果（``POST /v1/agent-runs/{runId}/attempts/{attemptId}/finish``）。

    ``status`` ∈ ``succeeded`` / ``failed`` / ``interrupted`` / ``waiting``。
    终态不可被旧 attempt 覆盖：旧 attempt / 过期租约一律 409 ``stale_attempt``。
    """
    run_s = str(run_id or "").strip()
    attempt_s = str(attempt_id or "").strip()
    if not run_s:
        return _fail(CODE_INVALID_ARGUMENT, "run_id_required")
    if not attempt_s:
        return _fail(CODE_INVALID_ARGUMENT, "attempt_id_required")
    status_s = str(status or "").strip()
    if not status_s:
        return _fail(CODE_INVALID_ARGUMENT, "status_required")
    now = _now(now_ms)
    body = {
        "run_id": run_s,
        "attempt_id": attempt_s,
        "status": status_s,
        "waiting_reason": str(waiting_reason or ""),
        "error_code": str(error_code or ""),
        "error_summary": str(error_summary or ""),
    }
    try:
        with _transaction(conn, path=path) as conn:
            broken = _precondition(conn, "finish_agent_run")
            if broken is not None:
                return broken
            subject = _verify(credential, conn, now_ms=now)
            if not subject.verified:
                return _from_subject(subject)
            key, early = _idem_begin(conn, credential, "finish_agent_run", body, idempotency_key)
            if early is not None:
                return early
            try:
                outcome = agent_run_lifecycle.finish_attempt(
                    conn,
                    viewer_uid=subject.uid,
                    run_id=run_s,
                    attempt_id=attempt_s,
                    status=status_s,
                    waiting_reason=body["waiting_reason"],
                    error_code=body["error_code"],
                    error_summary=body["error_summary"],
                    now_ms=now,
                )
            except agent_run_lifecycle.LifecycleError as exc:
                return _fail(exc.code, exc.message, **exc.details)
            run = dict(outcome["run"])
            attempt = dict(outcome["attempt"])
            _emit(
                conn,
                "agent_run.finished",
                "agent_run",
                run_s,
                subject=subject,
                project_id=str(run.get("project_id") or ""),
                payload={
                    "attempt_id": attempt["attempt_id"],
                    "attempt_no": attempt["attempt_no"],
                    "status": status_s,
                    "waiting_reason": body["waiting_reason"],
                },
                request_id=request_id,
                idempotency_key=idempotency_key,
                now_ms=now,
            )
            result = CommandResult(True, "", 200, {"run": run, "attempt": attempt})
            _idem_finish(conn, credential, key, result)
            return result
    except _Unavailable as exc:
        return _fail(CODE_INTERNAL_ERROR, str(exc))


def cancel_agent_run(
    credential: subjects.Credential | None,
    *,
    run_id: str,
    cascade: bool = True,
    reason: str = "",
    request_id: str = "",
    idempotency_key: str = "",
    conn: sqlite3.Connection | None = None,
    path: str | None = None,
    now_ms: int | None = None,
) -> CommandResult:
    """取消 run（``POST /v1/agent-runs/{runId}/cancel``）；默认级联子树。

    终态不可再改：已终态的 run 只追加 ``run.cancel_ignored`` 事件（可审计），
    状态与 version 不变。取消 active attempt，写 ``run.cancelled`` 事件。
    """
    run_s = str(run_id or "").strip()
    if not run_s:
        return _fail(CODE_INVALID_ARGUMENT, "run_id_required")
    now = _now(now_ms)
    body = {"run_id": run_s, "cascade": bool(cascade), "reason": str(reason or "")}
    try:
        with _transaction(conn, path=path) as conn:
            broken = _precondition(conn, "cancel_agent_run")
            if broken is not None:
                return broken
            subject = _verify(credential, conn, now_ms=now)
            if not subject.verified:
                return _from_subject(subject)
            key, early = _idem_begin(conn, credential, "cancel_agent_run", body, idempotency_key)
            if early is not None:
                return early
            try:
                outcome = agent_run_lifecycle.cancel_run(
                    conn,
                    viewer_uid=subject.uid,
                    run_id=run_s,
                    cascade=bool(cascade),
                    reason=body["reason"],
                    now_ms=now,
                )
            except agent_run_lifecycle.LifecycleError as exc:
                return _fail(exc.code, exc.message, **exc.details)
            _emit(
                conn,
                "agent_run.cancelled",
                "agent_run",
                run_s,
                subject=subject,
                payload={
                    "cancelled_run_ids": list(outcome["cancelled_run_ids"]),
                    "unchanged_run_ids": list(outcome["unchanged_run_ids"]),
                    "cascade": bool(cascade),
                    "reason": body["reason"],
                },
                request_id=request_id,
                idempotency_key=idempotency_key,
                now_ms=now,
            )
            result = CommandResult(
                True,
                "",
                200,
                {
                    "run_id": outcome["run_id"],
                    "status": outcome["status"],
                    "cancelled_run_ids": list(outcome["cancelled_run_ids"]),
                    "unchanged_run_ids": list(outcome["unchanged_run_ids"]),
                },
            )
            _idem_finish(conn, credential, key, result)
            return result
    except _Unavailable as exc:
        return _fail(CODE_INTERNAL_ERROR, str(exc))


# ══════════════════════════════════════════════════════════════════════════
# ⑨ 0.3.0 · S1b · checkpoint / effect / reconcile / pause / resume
# ══════════════════════════════════════════════════════════════════════════


def create_agent_checkpoint(
    credential: subjects.Credential | None,
    *,
    run_id: str,
    kind: str = "step",
    step_key: str = "",
    state: dict[str, Any] | None = None,
    state_ref: str = "",
    state_digest: str = "",
    definition_digest: str = "",
    checkpoint_idempotency_key: str = "",
    attempt_id: str = "",
    request_id: str = "",
    idempotency_key: str = "",
    conn: sqlite3.Connection | None = None,
    path: str | None = None,
    now_ms: int | None = None,
) -> CommandResult:
    """落 checkpoint（``POST /v1/agent-runs/{runId}/checkpoints``）。"""
    run_s = str(run_id or "").strip()
    if not run_s:
        return _fail(CODE_INVALID_ARGUMENT, "run_id_required")
    now = _now(now_ms)
    body = {
        "run_id": run_s,
        "kind": str(kind or "step"),
        "step_key": str(step_key or ""),
        "state": dict(state or {}),
        "state_ref": str(state_ref or ""),
        "state_digest": str(state_digest or ""),
        "definition_digest": str(definition_digest or ""),
        "checkpoint_idempotency_key": str(checkpoint_idempotency_key or ""),
        "attempt_id": str(attempt_id or ""),
    }
    try:
        with _transaction(conn, path=path) as conn:
            broken = _precondition(conn, "create_agent_checkpoint")
            if broken is not None:
                return broken
            subject = _verify(credential, conn, now_ms=now)
            if not subject.verified:
                return _from_subject(subject)
            key, early = _idem_begin(
                conn, credential, "create_agent_checkpoint", body, idempotency_key
            )
            if early is not None:
                return early
            try:
                outcome = agent_run_lifecycle.create_checkpoint(
                    conn,
                    viewer_uid=subject.uid,
                    run_id=run_s,
                    kind=body["kind"],
                    step_key=body["step_key"],
                    state=body["state"],
                    state_ref=body["state_ref"],
                    state_digest=body["state_digest"],
                    definition_digest=body["definition_digest"],
                    idempotency_key=body["checkpoint_idempotency_key"],
                    attempt_id=body["attempt_id"],
                    now_ms=now,
                )
            except agent_run_lifecycle.LifecycleError as exc:
                return _fail(exc.code, exc.message, **exc.details)
            checkpoint = dict(outcome["checkpoint"])
            run = dict(outcome["run"])
            created = bool(outcome["created"])
            if created:
                _emit(
                    conn,
                    "agent_checkpoint.created",
                    "agent_run",
                    run_s,
                    subject=subject,
                    project_id=str(run.get("project_id") or ""),
                    payload={
                        "checkpoint_id": checkpoint["checkpoint_id"],
                        "seq": checkpoint["seq"],
                        "kind": checkpoint["kind"],
                        "paused": bool(outcome["paused"]),
                    },
                    request_id=request_id,
                    idempotency_key=idempotency_key,
                    now_ms=now,
                )
            result = CommandResult(
                True,
                "",
                201 if created else 200,
                {
                    "checkpoint": checkpoint,
                    "run": run,
                    "created": created,
                    "paused": bool(outcome["paused"]),
                    "messages": list(outcome.get("messages") or []),
                },
            )
            _idem_finish(conn, credential, key, result)
            return result
    except _Unavailable as exc:
        return _fail(CODE_INTERNAL_ERROR, str(exc))


def verify_agent_checkpoint(
    credential: subjects.Credential | None,
    *,
    run_id: str,
    checkpoint_id: str,
    request_id: str = "",
    idempotency_key: str = "",
    conn: sqlite3.Connection | None = None,
    path: str | None = None,
    now_ms: int | None = None,
) -> CommandResult:
    """校验 checkpoint（``POST .../checkpoints/{checkpointId}/verify``）。"""
    run_s = str(run_id or "").strip()
    cp_s = str(checkpoint_id or "").strip()
    if not run_s:
        return _fail(CODE_INVALID_ARGUMENT, "run_id_required")
    if not cp_s:
        return _fail(CODE_INVALID_ARGUMENT, "checkpoint_id_required")
    now = _now(now_ms)
    body = {"run_id": run_s, "checkpoint_id": cp_s}
    try:
        with _transaction(conn, path=path) as conn:
            broken = _precondition(conn, "verify_agent_checkpoint")
            if broken is not None:
                return broken
            subject = _verify(credential, conn, now_ms=now)
            if not subject.verified:
                return _from_subject(subject)
            key, early = _idem_begin(
                conn, credential, "verify_agent_checkpoint", body, idempotency_key
            )
            if early is not None:
                return early
            try:
                outcome = agent_run_lifecycle.verify_checkpoint(
                    conn,
                    viewer_uid=subject.uid,
                    run_id=run_s,
                    checkpoint_id=cp_s,
                    now_ms=now,
                )
            except agent_run_lifecycle.LifecycleError as exc:
                return _fail(exc.code, exc.message, **exc.details)
            checkpoint = dict(outcome["checkpoint"])
            run = dict(outcome["run"])
            verified = bool(outcome["verified"])
            if verified:
                _emit(
                    conn,
                    "agent_checkpoint.verified",
                    "agent_run",
                    run_s,
                    subject=subject,
                    project_id=str(run.get("project_id") or ""),
                    payload={"checkpoint_id": cp_s, "seq": checkpoint["seq"]},
                    request_id=request_id,
                    idempotency_key=idempotency_key,
                    now_ms=now,
                )
            result = CommandResult(
                True,
                "",
                200,
                {"checkpoint": checkpoint, "run": run, "verified": verified},
            )
            _idem_finish(conn, credential, key, result)
            return result
    except _Unavailable as exc:
        return _fail(CODE_INTERNAL_ERROR, str(exc))


def invalidate_agent_checkpoint(
    credential: subjects.Credential | None,
    *,
    run_id: str,
    checkpoint_id: str,
    reason: str = "",
    request_id: str = "",
    idempotency_key: str = "",
    conn: sqlite3.Connection | None = None,
    path: str | None = None,
    now_ms: int | None = None,
) -> CommandResult:
    """标记 checkpoint 无效（``POST .../checkpoints/{checkpointId}/invalidate``）。"""
    run_s = str(run_id or "").strip()
    cp_s = str(checkpoint_id or "").strip()
    if not run_s:
        return _fail(CODE_INVALID_ARGUMENT, "run_id_required")
    if not cp_s:
        return _fail(CODE_INVALID_ARGUMENT, "checkpoint_id_required")
    now = _now(now_ms)
    body = {"run_id": run_s, "checkpoint_id": cp_s, "reason": str(reason or "")}
    try:
        with _transaction(conn, path=path) as conn:
            broken = _precondition(conn, "invalidate_agent_checkpoint")
            if broken is not None:
                return broken
            subject = _verify(credential, conn, now_ms=now)
            if not subject.verified:
                return _from_subject(subject)
            key, early = _idem_begin(
                conn, credential, "invalidate_agent_checkpoint", body, idempotency_key
            )
            if early is not None:
                return early
            try:
                outcome = agent_run_lifecycle.invalidate_checkpoint(
                    conn,
                    viewer_uid=subject.uid,
                    run_id=run_s,
                    checkpoint_id=cp_s,
                    reason=body["reason"],
                    now_ms=now,
                )
            except agent_run_lifecycle.LifecycleError as exc:
                return _fail(exc.code, exc.message, **exc.details)
            checkpoint = dict(outcome["checkpoint"])
            run = dict(outcome["run"])
            _emit(
                conn,
                "agent_checkpoint.invalidated",
                "agent_run",
                run_s,
                subject=subject,
                project_id=str(run.get("project_id") or ""),
                payload={"checkpoint_id": cp_s, "reason": body["reason"]},
                request_id=request_id,
                idempotency_key=idempotency_key,
                now_ms=now,
            )
            result = CommandResult(
                True, "", 200, {"checkpoint": checkpoint, "run": run}
            )
            _idem_finish(conn, credential, key, result)
            return result
    except _Unavailable as exc:
        return _fail(CODE_INTERNAL_ERROR, str(exc))


def record_agent_effect(
    credential: subjects.Credential | None,
    *,
    run_id: str,
    effect_key: str,
    kind: str = "",
    target_ref: str = "",
    checkpoint_id: str = "",
    step_key: str = "",
    effect_idempotency_key: str = "",
    request_id: str = "",
    idempotency_key: str = "",
    conn: sqlite3.Connection | None = None,
    path: str | None = None,
    now_ms: int | None = None,
) -> CommandResult:
    """登记 effect intent（``POST /v1/agent-runs/{runId}/effects``）。"""
    run_s = str(run_id or "").strip()
    if not run_s:
        return _fail(CODE_INVALID_ARGUMENT, "run_id_required")
    now = _now(now_ms)
    body = {
        "run_id": run_s,
        "effect_key": str(effect_key or ""),
        "kind": str(kind or ""),
        "target_ref": str(target_ref or ""),
        "checkpoint_id": str(checkpoint_id or ""),
        "step_key": str(step_key or ""),
        "effect_idempotency_key": str(effect_idempotency_key or ""),
    }
    try:
        with _transaction(conn, path=path) as conn:
            broken = _precondition(conn, "record_agent_effect")
            if broken is not None:
                return broken
            subject = _verify(credential, conn, now_ms=now)
            if not subject.verified:
                return _from_subject(subject)
            key, early = _idem_begin(
                conn, credential, "record_agent_effect", body, idempotency_key
            )
            if early is not None:
                return early
            try:
                outcome = agent_run_lifecycle.record_effect_intent(
                    conn,
                    viewer_uid=subject.uid,
                    run_id=run_s,
                    effect_key=body["effect_key"],
                    kind=body["kind"],
                    target_ref=body["target_ref"],
                    checkpoint_id=body["checkpoint_id"] or None,
                    step_key=body["step_key"],
                    idempotency_key=body["effect_idempotency_key"],
                    now_ms=now,
                )
            except agent_run_lifecycle.LifecycleError as exc:
                return _fail(exc.code, exc.message, **exc.details)
            effect = dict(outcome["effect"])
            created = bool(outcome["created"])
            if created:
                _emit(
                    conn,
                    "agent_effect.intent",
                    "agent_run",
                    run_s,
                    subject=subject,
                    payload={
                        "effect_id": effect["effect_id"],
                        "effect_key": effect["effect_key"],
                        "kind": effect.get("kind", ""),
                    },
                    request_id=request_id,
                    idempotency_key=idempotency_key,
                    now_ms=now,
                )
            result = CommandResult(
                True,
                "",
                201 if created else 200,
                {
                    "effect": effect,
                    "created": created,
                    "retryable": bool(outcome["retryable"]),
                    "requires_reconcile": bool(outcome["requires_reconcile"]),
                },
            )
            _idem_finish(conn, credential, key, result)
            return result
    except _Unavailable as exc:
        return _fail(CODE_INTERNAL_ERROR, str(exc))


def resolve_agent_effect(
    credential: subjects.Credential | None,
    *,
    run_id: str,
    effect_key: str,
    status: str,
    evidence_ref: str = "",
    checkpoint_id: str = "",
    request_id: str = "",
    idempotency_key: str = "",
    conn: sqlite3.Connection | None = None,
    path: str | None = None,
    now_ms: int | None = None,
) -> CommandResult:
    """落 effect 结果（``POST .../effects/{effectKey}/resolve``）。"""
    run_s = str(run_id or "").strip()
    eff_s = str(effect_key or "").strip()
    if not run_s:
        return _fail(CODE_INVALID_ARGUMENT, "run_id_required")
    if not eff_s:
        return _fail(CODE_INVALID_ARGUMENT, "effect_key_required")
    now = _now(now_ms)
    body = {
        "run_id": run_s,
        "effect_key": eff_s,
        "status": str(status or ""),
        "evidence_ref": str(evidence_ref or ""),
        "checkpoint_id": str(checkpoint_id or ""),
    }
    try:
        with _transaction(conn, path=path) as conn:
            broken = _precondition(conn, "resolve_agent_effect")
            if broken is not None:
                return broken
            subject = _verify(credential, conn, now_ms=now)
            if not subject.verified:
                return _from_subject(subject)
            key, early = _idem_begin(
                conn, credential, "resolve_agent_effect", body, idempotency_key
            )
            if early is not None:
                return early
            try:
                outcome = agent_run_lifecycle.resolve_effect(
                    conn,
                    viewer_uid=subject.uid,
                    run_id=run_s,
                    effect_key=eff_s,
                    status=body["status"],
                    evidence_ref=body["evidence_ref"],
                    checkpoint_id=body["checkpoint_id"] or None,
                    now_ms=now,
                )
            except agent_run_lifecycle.LifecycleError as exc:
                return _fail(exc.code, exc.message, **exc.details)
            effect = dict(outcome["effect"])
            _emit(
                conn,
                "agent_effect.resolved",
                "agent_run",
                run_s,
                subject=subject,
                payload={
                    "effect_key": eff_s,
                    "status": effect["status"],
                    "previous_status": outcome["previous_status"],
                },
                request_id=request_id,
                idempotency_key=idempotency_key,
                now_ms=now,
            )
            result = CommandResult(
                True,
                "",
                200,
                {"effect": effect, "previous_status": outcome["previous_status"]},
            )
            _idem_finish(conn, credential, key, result)
            return result
    except _Unavailable as exc:
        return _fail(CODE_INTERNAL_ERROR, str(exc))


def reconcile_agent_effect(
    credential: subjects.Credential | None,
    *,
    run_id: str,
    effect_key: str,
    status: str,
    evidence_ref: str = "",
    checkpoint_id: str = "",
    request_id: str = "",
    idempotency_key: str = "",
    conn: sqlite3.Connection | None = None,
    path: str | None = None,
    now_ms: int | None = None,
) -> CommandResult:
    """显式对账 unknown effect（``POST .../effects/{effectKey}/reconcile``）。"""
    run_s = str(run_id or "").strip()
    eff_s = str(effect_key or "").strip()
    if not run_s:
        return _fail(CODE_INVALID_ARGUMENT, "run_id_required")
    if not eff_s:
        return _fail(CODE_INVALID_ARGUMENT, "effect_key_required")
    now = _now(now_ms)
    body = {
        "run_id": run_s,
        "effect_key": eff_s,
        "status": str(status or ""),
        "evidence_ref": str(evidence_ref or ""),
        "checkpoint_id": str(checkpoint_id or ""),
    }
    try:
        with _transaction(conn, path=path) as conn:
            broken = _precondition(conn, "reconcile_agent_effect")
            if broken is not None:
                return broken
            subject = _verify(credential, conn, now_ms=now)
            if not subject.verified:
                return _from_subject(subject)
            key, early = _idem_begin(
                conn, credential, "reconcile_agent_effect", body, idempotency_key
            )
            if early is not None:
                return early
            try:
                outcome = agent_run_lifecycle.reconcile_effect(
                    conn,
                    viewer_uid=subject.uid,
                    run_id=run_s,
                    effect_key=eff_s,
                    status=body["status"],
                    evidence_ref=body["evidence_ref"],
                    checkpoint_id=body["checkpoint_id"] or None,
                    now_ms=now,
                )
            except agent_run_lifecycle.LifecycleError as exc:
                return _fail(exc.code, exc.message, **exc.details)
            effect = dict(outcome["effect"])
            _emit(
                conn,
                "agent_effect.reconciled",
                "agent_run",
                run_s,
                subject=subject,
                payload={"effect_key": eff_s, "status": effect["status"]},
                request_id=request_id,
                idempotency_key=idempotency_key,
                now_ms=now,
            )
            result = CommandResult(
                True, "", 200, {"effect": effect, "previous_status": "unknown"}
            )
            _idem_finish(conn, credential, key, result)
            return result
    except _Unavailable as exc:
        return _fail(CODE_INTERNAL_ERROR, str(exc))


def pause_agent_run(
    credential: subjects.Credential | None,
    *,
    run_id: str,
    reason: str = "",
    request_id: str = "",
    idempotency_key: str = "",
    conn: sqlite3.Connection | None = None,
    path: str | None = None,
    now_ms: int | None = None,
) -> CommandResult:
    """请求暂停 run（``POST /v1/agent-runs/{runId}/pause``；下一个 checkpoint 生效）。"""
    run_s = str(run_id or "").strip()
    if not run_s:
        return _fail(CODE_INVALID_ARGUMENT, "run_id_required")
    now = _now(now_ms)
    body = {"run_id": run_s, "reason": str(reason or "")}
    try:
        with _transaction(conn, path=path) as conn:
            broken = _precondition(conn, "pause_agent_run")
            if broken is not None:
                return broken
            subject = _verify(credential, conn, now_ms=now)
            if not subject.verified:
                return _from_subject(subject)
            key, early = _idem_begin(conn, credential, "pause_agent_run", body, idempotency_key)
            if early is not None:
                return early
            try:
                outcome = agent_run_lifecycle.pause_run(
                    conn,
                    viewer_uid=subject.uid,
                    run_id=run_s,
                    reason=body["reason"],
                    now_ms=now,
                )
            except agent_run_lifecycle.LifecycleError as exc:
                return _fail(exc.code, exc.message, **exc.details)
            run = dict(outcome["run"])
            newly_paused = bool(outcome["newly_paused"])
            if newly_paused:
                _emit(
                    conn,
                    "agent_run.pause_requested",
                    "agent_run",
                    run_s,
                    subject=subject,
                    project_id=str(run.get("project_id") or ""),
                    payload={"paused_at_ms": run.get("paused_at_ms"), "reason": body["reason"]},
                    request_id=request_id,
                    idempotency_key=idempotency_key,
                    now_ms=now,
                )
            result = CommandResult(
                True, "", 200, {"run": run, "newly_paused": newly_paused}
            )
            _idem_finish(conn, credential, key, result)
            return result
    except _Unavailable as exc:
        return _fail(CODE_INTERNAL_ERROR, str(exc))


def resume_agent_run(
    credential: subjects.Credential | None,
    *,
    run_id: str,
    checkpoint_id: str = "",
    worker_id: str = "",
    resume_request_id: str = "",
    authorization_ref: str = "",
    provider: str = "native",
    request_id: str = "",
    idempotency_key: str = "",
    conn: sqlite3.Connection | None = None,
    path: str | None = None,
    now_ms: int | None = None,
    recipes_path: str | None = None,
) -> CommandResult:
    """从 verified checkpoint 恢复（``POST /v1/agent-runs/{runId}/resume``）。"""
    run_s = str(run_id or "").strip()
    if not run_s:
        return _fail(CODE_INVALID_ARGUMENT, "run_id_required")
    now = _now(now_ms)
    body = {
        "run_id": run_s,
        "checkpoint_id": str(checkpoint_id or ""),
        "worker_id": str(worker_id or ""),
        "resume_request_id": str(resume_request_id or ""),
        "authorization_ref": str(authorization_ref or ""),
        "provider": str(provider or "native"),
    }
    try:
        with _transaction(conn, path=path) as conn:
            broken = _precondition(conn, "resume_agent_run")
            if broken is not None:
                return broken
            subject = _verify(credential, conn, now_ms=now)
            if not subject.verified:
                return _from_subject(subject)
            key, early = _idem_begin(conn, credential, "resume_agent_run", body, idempotency_key)
            if early is not None:
                return early
            try:
                outcome = agent_run_lifecycle.resume_run(
                    conn,
                    viewer_uid=subject.uid,
                    run_id=run_s,
                    checkpoint_id=body["checkpoint_id"],
                    worker_id=body["worker_id"],
                    resume_request_id=body["resume_request_id"] or request_id,
                    authorization_ref=body["authorization_ref"],
                    provider=body["provider"],
                    now_ms=now,
                    recipes_path=recipes_path,
                )
            except agent_run_lifecycle.LifecycleError as exc:
                return _fail(exc.code, exc.message, **exc.details)
            run = dict(outcome["run"])
            attempt = dict(outcome["attempt"])
            checkpoint = dict(outcome["checkpoint"])
            _emit(
                conn,
                "agent_run.resumed",
                "agent_run",
                run_s,
                subject=subject,
                project_id=str(run.get("project_id") or ""),
                payload={
                    "attempt_id": attempt["attempt_id"],
                    "attempt_no": attempt["attempt_no"],
                    "checkpoint_id": checkpoint["checkpoint_id"],
                    "resume_request_id": body["resume_request_id"] or request_id,
                },
                request_id=request_id,
                idempotency_key=idempotency_key,
                now_ms=now,
            )
            result = CommandResult(
                True,
                "",
                200,
                {
                    "run": run,
                    "attempt": attempt,
                    "checkpoint": checkpoint,
                    "messages": list(outcome.get("messages") or []),
                },
            )
            _idem_finish(conn, credential, key, result)
            return result
    except _Unavailable as exc:
        return _fail(CODE_INTERNAL_ERROR, str(exc))


def record_agent_progress(
    credential: subjects.Credential | None,
    *,
    run_id: str,
    attempt_id: str,
    step: str = "",
    summary: str = "",
    percent: Any = None,
    request_id: str = "",
    idempotency_key: str = "",
    conn: sqlite3.Connection | None = None,
    path: str | None = None,
    now_ms: int | None = None,
) -> CommandResult:
    """worker 在步骤边界写进度（``POST /v1/agent-runs/{runId}/progress``）。

    append-only 写 ``agent_events`` (``run.progress``)；只允许当前 active attempt 写
    （旧 / 过期 attempt ⇒ 409 ``stale_attempt``）；**不**把进度写回 ``run.status``；
    摘要截断、命中密钥模式 ⇒ 400 ``progress_secret_detected``。
    """
    run_s = str(run_id or "").strip()
    attempt_s = str(attempt_id or "").strip()
    if not run_s:
        return _fail(CODE_INVALID_ARGUMENT, "run_id_required", field="run_id")
    if not attempt_s:
        return _fail(CODE_INVALID_ARGUMENT, "attempt_id_required", field="attempt_id")
    now = _now(now_ms)
    body = {
        "run_id": run_s,
        "attempt_id": attempt_s,
        "step": "" if step is None else str(step),
        "summary": "" if summary is None else str(summary),
        "percent": percent,
    }
    try:
        with _transaction(conn, path=path) as conn:
            broken = _precondition(conn, "record_agent_progress")
            if broken is not None:
                return broken
            subject = _verify(credential, conn, now_ms=now)
            if not subject.verified:
                return _from_subject(subject)
            key, early = _idem_begin(
                conn, credential, "record_agent_progress", body, idempotency_key
            )
            if early is not None:
                return early
            try:
                outcome = agent_run_lifecycle.record_progress(
                    conn,
                    viewer_uid=subject.uid,
                    run_id=run_s,
                    attempt_id=attempt_s,
                    step=step,
                    summary=summary,
                    percent=percent,
                    now_ms=now,
                )
            except agent_run_lifecycle.LifecycleError as exc:
                return _fail(exc.code, exc.message, **exc.details)
            event = dict(outcome["event"])
            _emit(
                conn,
                "agent_run.progress",
                "agent_run",
                run_s,
                subject=subject,
                payload={
                    "step": outcome["step"],
                    "percent": outcome["percent"],
                    "truncated": bool(outcome["truncated"]),
                    "event_id": str(event.get("event_id") or ""),
                },
                request_id=request_id,
                idempotency_key=idempotency_key,
                now_ms=now,
            )
            result = CommandResult(
                True,
                "",
                201,
                {
                    "event": event,
                    "run_id": run_s,
                    "step": outcome["step"],
                    "percent": outcome["percent"],
                    "summary": outcome["summary"],
                    "truncated": bool(outcome["truncated"]),
                },
            )
            _idem_finish(conn, credential, key, result)
            return result
    except _Unavailable as exc:
        return _fail(CODE_INTERNAL_ERROR, str(exc))


def ack_agent_wake_inbox(
    credential: subjects.Credential | None,
    *,
    run_id: str,
    wake_id: str = "",
    wake_ids: Any = None,
    ack_all: bool = False,
    request_id: str = "",
    idempotency_key: str = "",
    conn: sqlite3.Connection | None = None,
    path: str | None = None,
    now_ms: int | None = None,
) -> CommandResult:
    """ack 父 run 的 wake inbox（``POST /v1/agent-runs/{runId}/wake-inbox:ack``）。

    按 ``wake_id`` / ``wake_ids`` 或 ``all=true`` 全部 ack；只允许 run owner
    （owner_uid 或 created_by_uid）操作，跨 owner ⇒ 404 ``agent_run_not_found``。
    幂等：已 ack 的保留首次时间；只作用于本 run 名下的收件箱行。
    """
    run_s = str(run_id or "").strip()
    if not run_s:
        return _fail(CODE_INVALID_ARGUMENT, "run_id_required", field="run_id")
    ids: list[str] = []
    single = str(wake_id or "").strip()
    if single:
        ids.append(single)
    if wake_ids is not None:
        if isinstance(wake_ids, (str, bytes)) or not isinstance(wake_ids, (list, tuple)):
            return _fail(CODE_INVALID_ARGUMENT, "wake_ids_not_array", field="wake_ids")
        for item in wake_ids:
            text = str(item or "").strip()
            if not text:
                return _fail(CODE_INVALID_ARGUMENT, "wake_id_invalid", field="wake_ids")
            ids.append(text)
    all_flag = bool(ack_all)
    if not all_flag and not ids:
        return _fail(
            CODE_INVALID_ARGUMENT, "wake_id_or_all_required", field="wake_ids"
        )
    now = _now(now_ms)
    body = {"run_id": run_s, "wake_ids": sorted(set(ids)), "all": all_flag}
    try:
        with _transaction(conn, path=path) as conn:
            broken = _precondition(conn, "ack_agent_wake_inbox")
            if broken is not None:
                return broken
            subject = _verify(credential, conn, now_ms=now)
            if not subject.verified:
                return _from_subject(subject)
            key, early = _idem_begin(
                conn, credential, "ack_agent_wake_inbox", body, idempotency_key
            )
            if early is not None:
                return early
            run = agent_wake_inbox.visible_run(conn, run_s, subject.uid)
            if run is None:
                return _fail(
                    agent_run_lifecycle.CODE_RUN_NOT_FOUND,
                    f"agent_run_not_found:{run_s}",
                )
            outcome = agent_wake_inbox.ack(
                conn,
                run_s,
                wake_ids=ids,
                ack_all=all_flag,
                now_ms=now,
            )
            _emit(
                conn,
                "agent_run.wake_inbox_acked",
                "agent_run",
                run_s,
                subject=subject,
                project_id=str(run.get("project_id") or ""),
                payload={
                    "acked": len(outcome["acked_wake_ids"]),
                    "already_acked": len(outcome["already_acked_wake_ids"]),
                    "all": all_flag,
                },
                request_id=request_id,
                idempotency_key=idempotency_key,
                now_ms=now,
            )
            result = CommandResult(
                True,
                "",
                200,
                {
                    "run_id": run_s,
                    "acked_wake_ids": outcome["acked_wake_ids"],
                    "already_acked_wake_ids": outcome["already_acked_wake_ids"],
                    "missing_wake_ids": outcome["missing_wake_ids"],
                    "pending_count": outcome["pending_count"],
                },
            )
            _idem_finish(conn, credential, key, result)
            return result
    except _Unavailable as exc:
        return _fail(CODE_INTERNAL_ERROR, str(exc))


def create_agent_message(
    credential: subjects.Credential | None,
    *,
    run_id: str,
    body: Any = "",
    kind: str = "instruction",
    message_request_id: str = "",
    request_id: str = "",
    idempotency_key: str = "",
    conn: sqlite3.Connection | None = None,
    path: str | None = None,
    now_ms: int | None = None,
) -> CommandResult:
    """给 run 入队一条指令消息（``POST /v1/agent-runs/{runId}/messages``）。

    0.3.0 · S2c2：只入队（``status=queued``），**不**即时投递 —— 由 checkpoint 边界或
    resume 响应交给 worker。仅 run owner / 父 run owner 可发（其余 404
    ``agent_run_not_found``）；终态 run ⇒ 409 ``run_not_active``；空白 / 超长 / 命中密钥
    模式的 body ⇒ 400（不落库）；``request_id`` 同 run 幂等（``created=false`` 原行）。
    """
    run_s = str(run_id or "").strip()
    if not run_s:
        return _fail(CODE_INVALID_ARGUMENT, "run_id_required", field="run_id")
    if not isinstance(body, str):
        return _fail(CODE_INVALID_ARGUMENT, "message_body_not_string", field="body")
    kind_s = str(kind or "instruction").strip() or "instruction"
    msg_rid = str(message_request_id or "").strip()
    now = _now(now_ms)
    idem_body = {
        "run_id": run_s,
        "body": body,
        "kind": kind_s,
        "message_request_id": msg_rid,
    }
    try:
        with _transaction(conn, path=path) as conn:
            broken = _precondition(conn, "create_agent_message")
            if broken is not None:
                return broken
            subject = _verify(credential, conn, now_ms=now)
            if not subject.verified:
                return _from_subject(subject)
            key, early = _idem_begin(
                conn, credential, "create_agent_message", idem_body, idempotency_key
            )
            if early is not None:
                return early
            try:
                outcome = agent_run_messages.create_message(
                    conn,
                    viewer_uid=subject.uid,
                    run_id=run_s,
                    body=body,
                    kind=kind_s,
                    request_id=msg_rid,
                    now_ms=now,
                )
            except agent_run_messages.MessageError as exc:
                return _fail(exc.code, exc.message, **exc.details)
            message = dict(outcome["message"])
            created = bool(outcome["created"])
            if created:
                run = agent_run_messages.require_visible_run(conn, run_s, subject.uid)
                _emit(
                    conn,
                    "agent_run.message_queued",
                    "agent_run",
                    run_s,
                    subject=subject,
                    project_id=str(run.get("project_id") or ""),
                    payload={
                        "message_id": message["message_id"],
                        "kind": message["kind"],
                        "request_id": msg_rid,
                    },
                    request_id=request_id,
                    idempotency_key=idempotency_key,
                    now_ms=now,
                )
            result = CommandResult(
                True,
                "",
                201 if created else 200,
                {
                    "message": message,
                    "message_id": message["message_id"],
                    "status": message["status"],
                    "created": created,
                },
            )
            _idem_finish(conn, credential, key, result)
            return result
    except _Unavailable as exc:
        return _fail(CODE_INTERNAL_ERROR, str(exc))


def ack_agent_messages(
    credential: subjects.Credential | None,
    *,
    run_id: str,
    attempt_id: str = "",
    message_id: str = "",
    message_ids: Any = None,
    ack_all: bool = False,
    request_id: str = "",
    idempotency_key: str = "",
    conn: sqlite3.Connection | None = None,
    path: str | None = None,
    now_ms: int | None = None,
) -> CommandResult:
    """当前 active attempt ack 已投递消息（``POST /v1/agent-runs/{runId}/messages:ack``）。

    0.3.0 · S2c2：attempt 必须是 run 当前 active 且未过期（否则 409 ``stale_attempt``）；
    只能 ack ``delivered`` 的消息（``queued`` ⇒ 409 ``message_not_delivered``）；重复 ack
    幂等（保留首次 ``acked_at_ms``）；跨 run id 回报 ``missing_message_ids``。
    """
    run_s = str(run_id or "").strip()
    if not run_s:
        return _fail(CODE_INVALID_ARGUMENT, "run_id_required", field="run_id")
    ids: list[str] = []
    single = str(message_id or "").strip()
    if single:
        ids.append(single)
    if message_ids is not None:
        if isinstance(message_ids, (str, bytes)) or not isinstance(message_ids, (list, tuple)):
            return _fail(CODE_INVALID_ARGUMENT, "message_ids_not_array", field="message_ids")
        for item in message_ids:
            text = str(item or "").strip()
            if not text:
                return _fail(CODE_INVALID_ARGUMENT, "message_id_invalid", field="message_ids")
            ids.append(text)
    all_flag = bool(ack_all)
    if not all_flag and not ids:
        return _fail(CODE_INVALID_ARGUMENT, "message_id_or_all_required", field="message_ids")
    attempt_s = str(attempt_id or "").strip()
    now = _now(now_ms)
    idem_body = {
        "run_id": run_s,
        "attempt_id": attempt_s,
        "message_ids": sorted(set(ids)),
        "all": all_flag,
    }
    try:
        with _transaction(conn, path=path) as conn:
            broken = _precondition(conn, "ack_agent_messages")
            if broken is not None:
                return broken
            subject = _verify(credential, conn, now_ms=now)
            if not subject.verified:
                return _from_subject(subject)
            key, early = _idem_begin(
                conn, credential, "ack_agent_messages", idem_body, idempotency_key
            )
            if early is not None:
                return early
            try:
                outcome = agent_run_messages.ack_messages(
                    conn,
                    viewer_uid=subject.uid,
                    run_id=run_s,
                    attempt_id=attempt_s,
                    message_ids=ids,
                    ack_all=all_flag,
                    now_ms=now,
                )
            except (agent_run_messages.MessageError, agent_run_lifecycle.LifecycleError) as exc:
                return _fail(exc.code, exc.message, **exc.details)
            run = agent_run_messages.require_visible_run(conn, run_s, subject.uid)
            _emit(
                conn,
                "agent_run.messages_acked",
                "agent_run",
                run_s,
                subject=subject,
                project_id=str(run.get("project_id") or ""),
                payload={
                    "acked": len(outcome["acked_message_ids"]),
                    "already_acked": len(outcome["already_acked_message_ids"]),
                    "attempt_id": attempt_s,
                },
                request_id=request_id,
                idempotency_key=idempotency_key,
                now_ms=now,
            )
            result = CommandResult(
                True,
                "",
                200,
                {
                    "run_id": run_s,
                    "acked_message_ids": outcome["acked_message_ids"],
                    "already_acked_message_ids": outcome["already_acked_message_ids"],
                    "missing_message_ids": outcome["missing_message_ids"],
                    "counts": outcome["counts"],
                    "pending_count": outcome["pending_count"],
                },
            )
            _idem_finish(conn, credential, key, result)
            return result
    except _Unavailable as exc:
        return _fail(CODE_INTERNAL_ERROR, str(exc))


def submit_agent_handoff(
    credential: subjects.Credential | None,
    *,
    run_id: str,
    manifest: Any = None,
    request_id: str = "",
    idempotency_key: str = "",
    conn: sqlite3.Connection | None = None,
    path: str | None = None,
    now_ms: int | None = None,
) -> CommandResult:
    """提交结构化 handoff manifest（``POST /v1/agent-runs/{runId}/handoff``）。

    0.3.0 · S2d1：manifest schema 校验（非 Markdown / 非完整对话 / 无密钥模式）、
    工程分支 commit / patch_digest / env_fingerprint / unknown effect 核对；
    仅有效 handoff 把 branch ``open`` 置 ``submitted``；按
    ``(agent_run_id, manifest_digest)`` 幂等（重放返回原行 ``created=false``）。
    """
    run_s = str(run_id or "").strip()
    if not run_s:
        return _fail(CODE_INVALID_ARGUMENT, "run_id_required", field="run_id")
    raw_manifest = manifest if isinstance(
        manifest, (dict, list, str, int, float, bool, type(None))
    ) else str(manifest)
    now = _now(now_ms)
    idem_body = {"run_id": run_s, "manifest": raw_manifest}
    try:
        with _transaction(conn, path=path) as conn:
            broken = _precondition(conn, "submit_agent_handoff")
            if broken is not None:
                return broken
            subject = _verify(credential, conn, now_ms=now)
            if not subject.verified:
                return _from_subject(subject)
            key, early = _idem_begin(
                conn, credential, "submit_agent_handoff", idem_body, idempotency_key
            )
            if early is not None:
                return early
            try:
                outcome = agent_run_handoff.submit_handoff(
                    conn,
                    viewer_uid=subject.uid,
                    run_id=run_s,
                    manifest=manifest,
                    now_ms=now,
                )
            except agent_run_handoff.HandoffError as exc:
                return _fail(exc.code, exc.message, **exc.details)
            handoff = dict(outcome["handoff"])
            run = dict(outcome["run"])
            created = bool(outcome["created"])
            if created:
                _emit(
                    conn,
                    "agent_run.handoff_submitted",
                    "agent_run",
                    run_s,
                    subject=subject,
                    project_id=str(run.get("project_id") or ""),
                    payload={
                        "delivery_id": handoff.get("delivery_id", ""),
                        "manifest_digest": outcome["manifest_digest"],
                        "branch_id": handoff.get("branch_id"),
                        "branch_state": outcome.get("branch_state"),
                        "acceptance_state": outcome.get("acceptance_state"),
                        "head_commit": handoff.get("head_commit", ""),
                        "patch_digest": handoff.get("patch_digest", ""),
                    },
                    request_id=request_id,
                    idempotency_key=idempotency_key,
                    now_ms=now,
                )
            result = CommandResult(
                True,
                "",
                201 if created else 200,
                {
                    "run_id": run_s,
                    "handoff": handoff,
                    "manifest_digest": outcome["manifest_digest"],
                    "created": created,
                    "branch_state": outcome.get("branch_state"),
                    "acceptance_state": outcome.get("acceptance_state"),
                },
            )
            _idem_finish(conn, credential, key, result)
            return result
    except _Unavailable as exc:
        return _fail(CODE_INTERNAL_ERROR, str(exc))


def create_agent_branch_acceptance(
    credential: subjects.Credential | None,
    *,
    branch_id: str,
    assignee_kind: str = "",
    assignee_ref: str = "",
    criteria_version: str = "",
    grant: Any = None,
    request_id: str = "",
    idempotency_key: str = "",
    conn: sqlite3.Connection | None = None,
    path: str | None = None,
    now_ms: int | None = None,
) -> CommandResult:
    """新建验收任务（``POST /v1/agent-branches/{branchId}/acceptance-tasks``）。

    0.3.0 · S2d2：branch 必须 ``submitted`` 且存在有效 handoff；owner 隔离；禁止把
    producer run 设为 assignee（``self_acceptance_forbidden``）；同一 delivery 只允许
    一个 ``open`` / ``in_review`` 任务。写 ``acceptance_tasks`` + ``agent_events``
    （``acceptance.created``）。
    """
    branch_s = str(branch_id or "").strip()
    if not branch_s:
        return _fail(CODE_INVALID_ARGUMENT, "branch_id_required", field="branch_id")
    now = _now(now_ms)
    body = {
        "branch_id": branch_s,
        "assignee_kind": str(assignee_kind or ""),
        "assignee_ref": str(assignee_ref or ""),
        "criteria_version": str(criteria_version or ""),
        "grant_json": dict(grant) if isinstance(grant, dict) else {},
    }
    try:
        with _transaction(conn, path=path) as conn:
            broken = _precondition(conn, "create_agent_branch_acceptance")
            if broken is not None:
                return broken
            subject = _verify(credential, conn, now_ms=now)
            if not subject.verified:
                return _from_subject(subject)
            key, early = _idem_begin(
                conn, credential, "create_agent_branch_acceptance", body, idempotency_key
            )
            if early is not None:
                return early
            try:
                outcome = agent_branch_acceptance.create_acceptance_task(
                    conn,
                    viewer_uid=subject.uid,
                    branch_id=branch_s,
                    assignee_kind=body["assignee_kind"],
                    assignee_ref=body["assignee_ref"],
                    criteria_version=body["criteria_version"],
                    grant=grant,
                    now_ms=now,
                )
            except agent_branch_acceptance.AcceptanceError as exc:
                return _fail(exc.code, exc.message, **exc.details)
            branch = dict(outcome["branch"])
            acceptance = dict(outcome["acceptance"])
            _emit(
                conn,
                "agent_branch.acceptance_task_created",
                "agent_branch",
                branch_s,
                subject=subject,
                project_id=str(branch.get("project_id") or ""),
                payload={
                    "branch_id": branch_s,
                    "acceptance_id": acceptance.get("acceptance_id", ""),
                    "delivery_id": acceptance.get("delivery_id", ""),
                    "assignee_kind": acceptance.get("assignee_kind", ""),
                    "assignee_ref": acceptance.get("assignee_ref", ""),
                    "criteria_version": acceptance.get("criteria_version", ""),
                    "branch_state": branch.get("state", ""),
                    "acceptance_state": branch.get("acceptance_state", ""),
                },
                request_id=request_id,
                idempotency_key=idempotency_key,
                now_ms=now,
            )
            result = CommandResult(
                True,
                "",
                201,
                {
                    "branch_id": branch_s,
                    "acceptance": acceptance,
                    "branch_state": branch.get("state", ""),
                    "acceptance_state": branch.get("acceptance_state", ""),
                },
            )
            _idem_finish(conn, credential, key, result)
            return result
    except _Unavailable as exc:
        return _fail(CODE_INTERNAL_ERROR, str(exc))


def review_agent_branch(
    credential: subjects.Credential | None,
    *,
    branch_id: str,
    acceptance_id: str = "",
    verdict: str = "",
    reasons: Any = None,
    evidence: Any = None,
    reviewer_run_id: str = "",
    request_id: str = "",
    idempotency_key: str = "",
    conn: sqlite3.Connection | None = None,
    path: str | None = None,
    now_ms: int | None = None,
) -> CommandResult:
    """提交复核结论（``POST /v1/agent-branches/{branchId}/review``）。

    0.3.0 · S2d2：仅 acceptance assignee 或 solo 分支 owner 可提交；producer run 永远
    拒绝 ``self_acceptance_forbidden``；复核时校验 handoff head / patch_digest 仍是
    当前值（否则 ``acceptance_stale``）；已 decided 同 verdict 幂等返回，不同 verdict
    409 ``acceptance_closed``。pass / reject / undecidable 分别推进分支与任务状态。
    """
    branch_s = str(branch_id or "").strip()
    if not branch_s:
        return _fail(CODE_INVALID_ARGUMENT, "branch_id_required", field="branch_id")
    now = _now(now_ms)
    body = {
        "branch_id": branch_s,
        "acceptance_id": str(acceptance_id or ""),
        "verdict": str(verdict or ""),
        "reasons": reasons if isinstance(reasons, (str, list)) else None,
        "evidence_json": dict(evidence) if isinstance(evidence, dict) else {},
        "reviewer_run_id": str(reviewer_run_id or ""),
    }
    try:
        with _transaction(conn, path=path) as conn:
            broken = _precondition(conn, "review_agent_branch")
            if broken is not None:
                return broken
            subject = _verify(credential, conn, now_ms=now)
            if not subject.verified:
                return _from_subject(subject)
            key, early = _idem_begin(conn, credential, "review_agent_branch", body, idempotency_key)
            if early is not None:
                return early
            try:
                outcome = agent_branch_acceptance.record_review(
                    conn,
                    viewer_uid=subject.uid,
                    branch_id=branch_s,
                    acceptance_id=body["acceptance_id"],
                    verdict=body["verdict"],
                    reasons=reasons,
                    evidence=evidence,
                    reviewer_run_id=body["reviewer_run_id"],
                    now_ms=now,
                )
            except agent_branch_acceptance.AcceptanceError as exc:
                return _fail(exc.code, exc.message, **exc.details)
            branch = dict(outcome["branch"])
            acceptance = dict(outcome["acceptance"])
            deduplicated = bool(outcome.get("deduplicated"))
            if not deduplicated:
                _emit(
                    conn,
                    "agent_branch.review_decided",
                    "agent_branch",
                    branch_s,
                    subject=subject,
                    project_id=str(branch.get("project_id") or ""),
                    payload={
                        "branch_id": branch_s,
                        "acceptance_id": acceptance.get("acceptance_id", ""),
                        "delivery_id": acceptance.get("delivery_id", ""),
                        "verdict": body["verdict"],
                        "reviewer_run_id": body["reviewer_run_id"],
                        "branch_state": branch.get("state", ""),
                        "acceptance_state": branch.get("acceptance_state", ""),
                        "accepted_head_commit": branch.get("accepted_head_commit", ""),
                        "accepted_patch_digest": branch.get("accepted_patch_digest", ""),
                    },
                    request_id=request_id,
                    idempotency_key=idempotency_key,
                    now_ms=now,
                )
            result = CommandResult(
                True,
                "",
                200,
                {
                    "branch_id": branch_s,
                    "acceptance_id": acceptance.get("acceptance_id", body["acceptance_id"]),
                    "acceptance": acceptance,
                    "verdict": acceptance.get("verdict"),
                    "deduplicated": deduplicated,
                    "branch_state": branch.get("state", ""),
                    "acceptance_state": branch.get("acceptance_state", ""),
                    "accepted_head_commit": branch.get("accepted_head_commit", ""),
                    "accepted_patch_digest": branch.get("accepted_patch_digest", ""),
                    # 0.3.1 · L3：accepted 后 candidate delta 的入队结果
                    # （enqueued / skipped / failed；入队失败不回滚验收）。
                    "candidate_delta": dict(outcome.get("candidate_delta") or {}),
                },
                replayed=deduplicated,
            )
            _idem_finish(conn, credential, key, result)
            return result
    except _Unavailable as exc:
        return _fail(CODE_INTERNAL_ERROR, str(exc))


def rework_agent_branch(
    credential: subjects.Credential | None,
    *,
    branch_id: str,
    reason: str = "",
    rework_request_id: str = "",
    request_id: str = "",
    idempotency_key: str = "",
    conn: sqlite3.Connection | None = None,
    path: str | None = None,
    now_ms: int | None = None,
    recipes_path: str | None = None,
) -> CommandResult:
    """返工：同一 branch 起新 executor run（``POST /v1/agent-branches/{branchId}/rework``）。

    0.3.0 · S2d2：仅 ``changes_requested`` 可返工；复用 run 创建语义（``branch_id``
    不变，``parent_run_id`` 指向上一次 run / branch 当前 run；旧 run / handoff /
    acceptance 保留）；重复 ``request_id`` 幂等返回同一 run。

    0.3.0 · F1 · #208：建新 run 前自动 rebaseline（按当前 worktree head 重算指纹；
    有 recipe ⇒ ``prepare`` → ``verify``）；失败 ⇒ 409 ``env_drift`` 且不创建 run /
    不改分支指纹；成功后新 run 的 claim 必须通过。
    """
    branch_s = str(branch_id or "").strip()
    if not branch_s:
        return _fail(CODE_INVALID_ARGUMENT, "branch_id_required", field="branch_id")
    now = _now(now_ms)
    body = {
        "branch_id": branch_s,
        "reason": str(reason or ""),
        "request_id": str(rework_request_id or ""),
    }
    try:
        with _transaction(conn, path=path) as conn:
            broken = _precondition(conn, "rework_agent_branch")
            if broken is not None:
                return broken
            subject = _verify(credential, conn, now_ms=now)
            if not subject.verified:
                return _from_subject(subject)
            key, early = _idem_begin(conn, credential, "rework_agent_branch", body, idempotency_key)
            if early is not None:
                return early
            try:
                outcome = agent_branch_acceptance.request_rework(
                    conn,
                    viewer_uid=subject.uid,
                    viewer_owner_uid=subject.owner_uid,
                    branch_id=branch_s,
                    reason=body["reason"],
                    rework_request_id=body["request_id"] or request_id,
                    now_ms=now,
                    recipes_path=recipes_path,
                )
            except agent_branch_acceptance.AcceptanceError as exc:
                return _fail(exc.code, exc.message, **exc.details)
            branch = dict(outcome["branch"])
            run = dict(outcome["run"])
            created = bool(outcome["created"])
            env_rebaseline = outcome.get("env_rebaseline")
            if created:
                if isinstance(env_rebaseline, dict):
                    _emit(
                        conn,
                        "agent_branch.env_rebaselined",
                        "agent_branch",
                        branch_s,
                        subject=subject,
                        project_id=str(branch.get("project_id") or ""),
                        payload={
                            "branch_id": branch_s,
                            "run_id": run.get("run_id", ""),
                            "env_state": env_rebaseline.get("env_state", ""),
                            "previous_env_state": env_rebaseline.get(
                                "previous_env_state", ""
                            ),
                            "env_recipe_ref": env_rebaseline.get(
                                "env_recipe_ref", ""
                            ),
                            "fingerprint_digest": env_rebaseline.get(
                                "fingerprint_digest", ""
                            ),
                            "head_commit": env_rebaseline.get("head_commit", ""),
                            "summary": env_rebaseline.get("summary", ""),
                            "reason": body["reason"],
                            "request_id": body["request_id"],
                        },
                        request_id=request_id,
                        idempotency_key=idempotency_key,
                        now_ms=now,
                    )
                _emit(
                    conn,
                    "agent_branch.rework_requested",
                    "agent_branch",
                    branch_s,
                    subject=subject,
                    project_id=str(branch.get("project_id") or ""),
                    payload={
                        "branch_id": branch_s,
                        "run_id": run.get("run_id", ""),
                        "parent_run_id": run.get("parent_run_id"),
                        "reason": body["reason"],
                        "request_id": body["request_id"],
                    },
                    request_id=request_id,
                    idempotency_key=idempotency_key,
                    now_ms=now,
                )
            result = CommandResult(
                True,
                "",
                201 if created else 200,
                {
                    "branch_id": branch_s,
                    "run_id": run.get("run_id", ""),
                    "run": run,
                    "created": created,
                    "parent_run_id": run.get("parent_run_id"),
                    "branch_state": branch.get("state", ""),
                    "env_state": branch.get("env_state", ""),
                    "env_rebaselined": bool(created),
                },
            )
            _idem_finish(conn, credential, key, result)
            return result
    except _Unavailable as exc:
        return _fail(CODE_INTERNAL_ERROR, str(exc))


def merge_agent_branch(
    credential: subjects.Credential | None,
    *,
    branch_id: str,
    acceptance_id: str = "",
    merge_request_id: str = "",
    actor_run_id: str = "",
    verify_commands: Any = None,
    verify_evidence: Any = None,
    verify_timeout_seconds: Any = None,
    request_id: str = "",
    idempotency_key: str = "",
    conn: sqlite3.Connection | None = None,
    path: str | None = None,
    now_ms: int | None = None,
    workspace_root: str | None = None,
    recipes_path: str | None = None,
) -> CommandResult:
    """rebase 合回（``POST /v1/agent-branches/{branchId}/merge``）。

    0.3.0 · S2e1：分支必须 ``accepted`` + acceptance task ``pass`` +
    ``accepted_head_commit`` / ``accepted_patch_digest`` 与当前 handoff 一致
    （否则 ``acceptance_required`` / ``acceptance_stale``）；producer run 一律 403
    ``merge_not_allowed``（父 run / 被授权 merger run / 分支 owner 可合并）；固定
    ``snapshot_commit..head_commit`` 范围在 integration worktree 里 rebase（无 merge
    commit）；目标分支 fast-forward；冲突 / 失败 / 复核未通过一律中止且目标 SHA 不变，
    写 ``agent_branch_merges`` + ``agent_events``。同一 request_id / 重复 merge 幂等。
    """
    branch_s = str(branch_id or "").strip()
    if not branch_s:
        return _fail(CODE_INVALID_ARGUMENT, "branch_id_required", field="branch_id")
    now = _now(now_ms)
    commands_raw = verify_commands if isinstance(verify_commands, (list, tuple)) else verify_commands
    body: dict[str, Any] = {
        "branch_id": branch_s,
        "acceptance_id": str(acceptance_id or ""),
        "request_id": str(merge_request_id or ""),
        "actor_run_id": str(actor_run_id or ""),
        "verify_commands": commands_raw if isinstance(commands_raw, (list, tuple)) else None,
        "verify_evidence": dict(verify_evidence) if isinstance(verify_evidence, dict) else {},
        "verify_timeout_seconds": verify_timeout_seconds,
    }
    try:
        with _transaction(conn, path=path) as conn:
            broken = _precondition(conn, "merge_agent_branch")
            if broken is not None:
                return broken
            subject = _verify(credential, conn, now_ms=now)
            if not subject.verified:
                return _from_subject(subject)
            key, early = _idem_begin(conn, credential, "merge_agent_branch", body, idempotency_key)
            if early is not None:
                return early
            try:
                outcome = agent_branch_merge.merge_branch(
                    conn,
                    viewer_uid=subject.uid,
                    branch_id=branch_s,
                    acceptance_id=str(acceptance_id or ""),
                    request_id=str(merge_request_id or ""),
                    actor_run_id=str(actor_run_id or ""),
                    verify_commands=verify_commands,
                    verify_evidence=verify_evidence,
                    verify_timeout_seconds=verify_timeout_seconds,
                    workspace_root=workspace_root,
                    recipes_path=recipes_path,
                    now_ms=now,
                )
            except agent_branch_merge.MergeError as exc:
                return _fail(exc.code, exc.message, **dict(exc.details or {}))
            branch = dict(outcome["branch"])
            merge = dict(outcome["merge"])
            deduplicated = bool(outcome.get("deduplicated"))
            if not deduplicated:
                _emit(
                    conn,
                    "agent_branch.merged",
                    "agent_branch",
                    branch_s,
                    subject=subject,
                    project_id=str(branch.get("project_id") or ""),
                    payload={
                        "branch_id": branch_s,
                        "merge_id": merge.get("merge_id", ""),
                        "status": merge.get("status", ""),
                        "target_ref": merge.get("target_ref", ""),
                        "target_old_commit": merge.get("target_old_commit", ""),
                        "target_new_commit": merge.get("target_new_commit", ""),
                        "pre_rebase_head": merge.get("pre_rebase_head", ""),
                        "rebased_head": merge.get("rebased_head", ""),
                        "post_rebase_verify_ref": merge.get("post_rebase_verify_ref", ""),
                        "acceptance_id": merge.get("acceptance_id", ""),
                        "actor_run_id": str(actor_run_id or ""),
                        "request_id": str(merge_request_id or ""),
                        "branch_state": branch.get("state", ""),
                    },
                    request_id=request_id,
                    idempotency_key=idempotency_key,
                    now_ms=now,
                )
            result = CommandResult(
                True,
                "",
                200,
                {
                    "branch_id": branch_s,
                    "merge_id": merge.get("merge_id", ""),
                    "status": merge.get("status", ""),
                    "merge": merge,
                    "deduplicated": deduplicated,
                    "branch_state": branch.get("state", ""),
                    "target_ref": merge.get("target_ref", ""),
                    "target_old_commit": merge.get("target_old_commit", ""),
                    "target_new_commit": merge.get("target_new_commit", ""),
                    "rebased_head": merge.get("rebased_head", ""),
                    "post_rebase_verify_ref": merge.get("post_rebase_verify_ref", ""),
                },
                replayed=deduplicated,
            )
            _idem_finish(conn, credential, key, result)
            return result
    except _Unavailable as exc:
        return _fail(CODE_INTERNAL_ERROR, str(exc))


def discard_agent_branch(
    credential: subjects.Credential | None,
    *,
    branch_id: str,
    reason: str = "",
    discard_request_id: str = "",
    actor_run_id: str = "",
    request_id: str = "",
    idempotency_key: str = "",
    conn: sqlite3.Connection | None = None,
    path: str | None = None,
    now_ms: int | None = None,
    workspace_root: str | None = None,
    recipes_path: str | None = None,
) -> CommandResult:
    """分支放弃（``POST /v1/agent-branches/{branchId}/discard``）。

    0.3.0 · S2e2：owner 隔离（不可见 / 不存在 ⇒ 404 ``agent_branch_not_found``）；
    已 ``merged`` 不可 discard（409 ``branch_already_merged``）；producer run 不能放弃
    已验收分支（403 ``discard_not_allowed``，父 run / 授权控制器 / 人类 owner 放行）；
    env cleanup → integration 残留 → ``git worktree remove --force``（失败 fail closed
    409 ``worktree_cleanup_failed``，分支状态不变）→ 分支 ``state=discarded`` + 活动 run
    级联取消；保留 branch / run / handoff / acceptance / merge 证据与 git ref。同一请求
    重复调用（已 ``discarded``）幂等返回同一结果（``deduplicated=true``）。
    """
    branch_s = str(branch_id or "").strip()
    if not branch_s:
        return _fail(CODE_INVALID_ARGUMENT, "branch_id_required", field="branch_id")
    now = _now(now_ms)
    body: dict[str, Any] = {
        "branch_id": branch_s,
        "reason": str(reason or ""),
        "request_id": str(discard_request_id or ""),
        "actor_run_id": str(actor_run_id or ""),
    }
    try:
        with _transaction(conn, path=path) as conn:
            broken = _precondition(conn, "discard_agent_branch")
            if broken is not None:
                return broken
            subject = _verify(credential, conn, now_ms=now)
            if not subject.verified:
                return _from_subject(subject)
            key, early = _idem_begin(conn, credential, "discard_agent_branch", body, idempotency_key)
            if early is not None:
                return early
            try:
                outcome = agent_branch_discard.discard_branch(
                    conn,
                    viewer_uid=subject.uid,
                    branch_id=branch_s,
                    reason=str(reason or ""),
                    request_id=str(discard_request_id or ""),
                    actor_run_id=str(actor_run_id or ""),
                    workspace_root=workspace_root,
                    recipes_path=recipes_path,
                    now_ms=now,
                )
            except agent_branch_discard.DiscardError as exc:
                return _fail(exc.code, exc.message, **dict(exc.details or {}))
            branch = dict(outcome["branch"])
            record = dict(outcome.get("discard") or {})
            deduplicated = bool(outcome.get("deduplicated"))
            if not deduplicated:
                _emit(
                    conn,
                    agent_branch_discard.ACTION_BRANCH_DISCARDED,
                    "agent_branch",
                    branch_s,
                    subject=subject,
                    project_id=str(branch.get("project_id") or ""),
                    payload={
                        "branch_id": branch_s,
                        "branch_state": str(branch.get("state") or ""),
                        "reason": str(record.get("reason") or ""),
                        "event_id": str(record.get("event_id") or ""),
                        "actor_run_id": str(actor_run_id or ""),
                        "request_id": str(discard_request_id or ""),
                        "cancelled_run_ids": list(record.get("cancelled_run_ids") or []),
                        "unchanged_run_ids": list(record.get("unchanged_run_ids") or []),
                        "discard": record,
                    },
                    request_id=request_id,
                    idempotency_key=idempotency_key,
                    now_ms=now,
                )
            result = CommandResult(
                True,
                "",
                200,
                {
                    "branch_id": branch_s,
                    "branch": branch,
                    "branch_state": str(branch.get("state") or ""),
                    "discarded": bool(outcome.get("discarded")),
                    "deduplicated": deduplicated,
                    "discard": record,
                    "event_id": str(record.get("event_id") or ""),
                    "reason": str(record.get("reason") or ""),
                    "worktree": dict(record.get("worktree") or {}),
                    "worktree_status": str(outcome.get("worktree_status") or ""),
                    "worktree_removed": bool(outcome.get("worktree_removed")),
                    "env_cleanup": dict(record.get("env_cleanup") or {}),
                    "integration_cleanup": dict(record.get("integration_cleanup") or {}),
                    "cancelled_run_ids": list(record.get("cancelled_run_ids") or []),
                    "unchanged_run_ids": list(record.get("unchanged_run_ids") or []),
                },
                replayed=deduplicated,
            )
            _idem_finish(conn, credential, key, result)
            return result
    except _Unavailable as exc:
        return _fail(CODE_INTERNAL_ERROR, str(exc))


def send_agent_branch_message(
    credential: subjects.Credential | None,
    *,
    branch_id: str,
    body: Any = "",
    kind: str = "instruction",
    message_request_id: str = "",
    request_id: str = "",
    idempotency_key: str = "",
    conn: sqlite3.Connection | None = None,
    path: str | None = None,
    now_ms: int | None = None,
) -> CommandResult:
    """分支消息（``POST /v1/agent-branches/{branchId}/messages``）—— 转投当前 run 的队列。

    0.3.0 · S2c2：分支不存在 / 不可见 ⇒ 404 ``agent_branch_not_found``；分支已终态 ⇒
    409 ``branch_not_active``；没有可操作 run ⇒ 409 ``branch_no_active_run``；分支 owner
    也可作为发送方（body 语义与 ``create_agent_message`` 完全一致）。
    """
    branch_s = str(branch_id or "").strip()
    if not branch_s:
        return _fail(CODE_INVALID_ARGUMENT, "branch_id_required", field="branch_id")
    if not isinstance(body, str):
        return _fail(CODE_INVALID_ARGUMENT, "message_body_not_string", field="body")
    kind_s = str(kind or "instruction").strip() or "instruction"
    msg_rid = str(message_request_id or "").strip()
    now = _now(now_ms)
    idem_body = {
        "branch_id": branch_s,
        "body": body,
        "kind": kind_s,
        "message_request_id": msg_rid,
    }
    try:
        with _transaction(conn, path=path) as conn:
            broken = _precondition(conn, "send_agent_branch_message")
            if broken is not None:
                return broken
            subject = _verify(credential, conn, now_ms=now)
            if not subject.verified:
                return _from_subject(subject)
            key, early = _idem_begin(
                conn, credential, "send_agent_branch_message", idem_body, idempotency_key
            )
            if early is not None:
                return early
            try:
                branch, run = agent_branch_intervention.resolve_operable_run(
                    conn, viewer_uid=subject.uid, branch_id=branch_s
                )
            except agent_branch_intervention.BranchInterventionError as exc:
                return _fail(exc.code, exc.message, **exc.details)
            try:
                outcome = agent_run_messages.create_message(
                    conn,
                    viewer_uid=subject.uid,
                    run_id=str(run["run_id"]),
                    body=body,
                    kind=kind_s,
                    request_id=msg_rid,
                    branch_owner_uid=str(branch.get("created_by_uid") or ""),
                    now_ms=now,
                )
            except agent_run_messages.MessageError as exc:
                return _fail(exc.code, exc.message, **exc.details)
            message = dict(outcome["message"])
            created = bool(outcome["created"])
            run_id_s = str(run["run_id"])
            if created:
                _emit(
                    conn,
                    "agent_branch.message_queued",
                    "agent_branch",
                    branch_s,
                    subject=subject,
                    project_id=str(branch.get("project_id") or ""),
                    payload={
                        "message_id": message["message_id"],
                        "run_id": run_id_s,
                        "kind": message["kind"],
                        "request_id": msg_rid,
                    },
                    request_id=request_id,
                    idempotency_key=idempotency_key,
                    now_ms=now,
                )
            result = CommandResult(
                True,
                "",
                201 if created else 200,
                {
                    "branch_id": branch_s,
                    "run_id": run_id_s,
                    "message": message,
                    "message_id": message["message_id"],
                    "status": message["status"],
                    "created": created,
                },
            )
            _idem_finish(conn, credential, key, result)
            return result
    except _Unavailable as exc:
        return _fail(CODE_INTERNAL_ERROR, str(exc))


def pause_agent_branch(
    credential: subjects.Credential | None,
    *,
    branch_id: str,
    reason: str = "",
    request_id: str = "",
    idempotency_key: str = "",
    conn: sqlite3.Connection | None = None,
    path: str | None = None,
    now_ms: int | None = None,
) -> CommandResult:
    """分支 pause（``POST /v1/agent-branches/{branchId}/pause``）—— 对当前 run 请求

    暂停（checkpoint 边界生效、不级联）。复述 S1b 的 run 语义：终态 run ⇒ 409
    ``already_terminal``；不可 pause 状态 ⇒ 409 ``invalid_transition``。
    """
    branch_s = str(branch_id or "").strip()
    if not branch_s:
        return _fail(CODE_INVALID_ARGUMENT, "branch_id_required", field="branch_id")
    now = _now(now_ms)
    body = {"branch_id": branch_s, "reason": str(reason or "")}
    try:
        with _transaction(conn, path=path) as conn:
            broken = _precondition(conn, "pause_agent_branch")
            if broken is not None:
                return broken
            subject = _verify(credential, conn, now_ms=now)
            if not subject.verified:
                return _from_subject(subject)
            key, early = _idem_begin(
                conn, credential, "pause_agent_branch", body, idempotency_key
            )
            if early is not None:
                return early
            try:
                outcome = agent_branch_intervention.pause_branch(
                    conn,
                    viewer_uid=subject.uid,
                    branch_id=branch_s,
                    reason=body["reason"],
                    now_ms=now,
                )
            except (
                agent_branch_intervention.BranchInterventionError,
                agent_run_lifecycle.LifecycleError,
            ) as exc:
                return _fail(exc.code, exc.message, **exc.details)
            branch = agent_branch_intervention.resolve_branch(
                conn, viewer_uid=subject.uid, branch_id=branch_s
            )
            run = dict(outcome["run"])
            if bool(outcome["newly_paused"]):
                _emit(
                    conn,
                    "agent_branch.pause_requested",
                    "agent_branch",
                    branch_s,
                    subject=subject,
                    project_id=str(branch.get("project_id") or ""),
                    payload={
                        "run_id": str(run.get("run_id") or ""),
                        "paused_at_ms": run.get("paused_at_ms"),
                        "reason": body["reason"],
                    },
                    request_id=request_id,
                    idempotency_key=idempotency_key,
                    now_ms=now,
                )
            result = CommandResult(
                True,
                "",
                200,
                {
                    "branch_id": branch_s,
                    "run": run,
                    "newly_paused": bool(outcome["newly_paused"]),
                    "affected_run_ids": list(outcome["affected_run_ids"]),
                },
            )
            _idem_finish(conn, credential, key, result)
            return result
    except _Unavailable as exc:
        return _fail(CODE_INTERNAL_ERROR, str(exc))


def resume_agent_branch(
    credential: subjects.Credential | None,
    *,
    branch_id: str,
    checkpoint_id: str = "",
    worker_id: str = "",
    resume_request_id: str = "",
    authorization_ref: str = "",
    provider: str = "native",
    request_id: str = "",
    idempotency_key: str = "",
    conn: sqlite3.Connection | None = None,
    path: str | None = None,
    now_ms: int | None = None,
    recipes_path: str | None = None,
) -> CommandResult:
    """分支 resume（``POST /v1/agent-branches/{branchId}/resume``）—— 从当前 run 的

    verified checkpoint 起新 attempt（不级联）；响应返回该 run 待投递的消息。
    """
    branch_s = str(branch_id or "").strip()
    if not branch_s:
        return _fail(CODE_INVALID_ARGUMENT, "branch_id_required", field="branch_id")
    now = _now(now_ms)
    body = {
        "branch_id": branch_s,
        "checkpoint_id": str(checkpoint_id or ""),
        "worker_id": str(worker_id or ""),
        "resume_request_id": str(resume_request_id or ""),
        "authorization_ref": str(authorization_ref or ""),
        "provider": str(provider or "native"),
    }
    try:
        with _transaction(conn, path=path) as conn:
            broken = _precondition(conn, "resume_agent_branch")
            if broken is not None:
                return broken
            subject = _verify(credential, conn, now_ms=now)
            if not subject.verified:
                return _from_subject(subject)
            key, early = _idem_begin(
                conn, credential, "resume_agent_branch", body, idempotency_key
            )
            if early is not None:
                return early
            try:
                outcome = agent_branch_intervention.resume_branch(
                    conn,
                    viewer_uid=subject.uid,
                    branch_id=branch_s,
                    checkpoint_id=body["checkpoint_id"],
                    worker_id=body["worker_id"],
                    resume_request_id=body["resume_request_id"] or request_id,
                    authorization_ref=body["authorization_ref"],
                    provider=body["provider"],
                    now_ms=now,
                    recipes_path=recipes_path,
                )
            except (
                agent_branch_intervention.BranchInterventionError,
                agent_run_lifecycle.LifecycleError,
            ) as exc:
                return _fail(exc.code, exc.message, **exc.details)
            branch = agent_branch_intervention.resolve_branch(
                conn, viewer_uid=subject.uid, branch_id=branch_s
            )
            run = dict(outcome["run"])
            attempt = dict(outcome["attempt"])
            checkpoint = dict(outcome["checkpoint"])
            messages = list(outcome.get("messages") or [])
            _emit(
                conn,
                "agent_branch.resumed",
                "agent_branch",
                branch_s,
                subject=subject,
                project_id=str(branch.get("project_id") or ""),
                payload={
                    "run_id": str(run.get("run_id") or ""),
                    "attempt_id": attempt.get("attempt_id"),
                    "attempt_no": attempt.get("attempt_no"),
                    "checkpoint_id": checkpoint.get("checkpoint_id"),
                    "delivered_messages": len(messages),
                },
                request_id=request_id,
                idempotency_key=idempotency_key,
                now_ms=now,
            )
            result = CommandResult(
                True,
                "",
                200,
                {
                    "branch_id": branch_s,
                    "run": run,
                    "attempt": attempt,
                    "checkpoint": checkpoint,
                    "messages": messages,
                },
            )
            _idem_finish(conn, credential, key, result)
            return result
    except _Unavailable as exc:
        return _fail(CODE_INTERNAL_ERROR, str(exc))


def cancel_agent_branch(
    credential: subjects.Credential | None,
    *,
    branch_id: str,
    cascade: bool = True,
    reason: str = "",
    request_id: str = "",
    idempotency_key: str = "",
    conn: sqlite3.Connection | None = None,
    path: str | None = None,
    now_ms: int | None = None,
) -> CommandResult:
    """分支 cancel（``POST /v1/agent-branches/{branchId}/cancel``）—— 取消当前 run

    （默认级联 ``parent_run_id`` 子树；``cascade=false`` 只管 root）。返回 run 状态
    与影响范围（``cancelled_run_ids`` / ``unchanged_run_ids``）。
    """
    branch_s = str(branch_id or "").strip()
    if not branch_s:
        return _fail(CODE_INVALID_ARGUMENT, "branch_id_required", field="branch_id")
    cascade_flag = bool(cascade)
    now = _now(now_ms)
    body = {"branch_id": branch_s, "cascade": cascade_flag, "reason": str(reason or "")}
    try:
        with _transaction(conn, path=path) as conn:
            broken = _precondition(conn, "cancel_agent_branch")
            if broken is not None:
                return broken
            subject = _verify(credential, conn, now_ms=now)
            if not subject.verified:
                return _from_subject(subject)
            key, early = _idem_begin(
                conn, credential, "cancel_agent_branch", body, idempotency_key
            )
            if early is not None:
                return early
            try:
                outcome = agent_branch_intervention.cancel_branch(
                    conn,
                    viewer_uid=subject.uid,
                    branch_id=branch_s,
                    cascade=cascade_flag,
                    reason=body["reason"],
                    now_ms=now,
                )
            except (
                agent_branch_intervention.BranchInterventionError,
                agent_run_lifecycle.LifecycleError,
            ) as exc:
                return _fail(exc.code, exc.message, **exc.details)
            branch = agent_branch_intervention.resolve_branch(
                conn, viewer_uid=subject.uid, branch_id=branch_s
            )
            _emit(
                conn,
                "agent_branch.cancelled",
                "agent_branch",
                branch_s,
                subject=subject,
                project_id=str(branch.get("project_id") or ""),
                payload={
                    "run_id": outcome["run_id"],
                    "status": outcome["status"],
                    "cascade": cascade_flag,
                    "cancelled": len(outcome["cancelled_run_ids"]),
                    "unchanged": len(outcome["unchanged_run_ids"]),
                },
                request_id=request_id,
                idempotency_key=idempotency_key,
                now_ms=now,
            )
            result = CommandResult(
                True,
                "",
                200,
                {
                    "branch_id": branch_s,
                    "run": dict(outcome["run"]),
                    "run_id": outcome["run_id"],
                    "status": outcome["status"],
                    "cancelled_run_ids": list(outcome["cancelled_run_ids"]),
                    "unchanged_run_ids": list(outcome["unchanged_run_ids"]),
                },
            )
            _idem_finish(conn, credential, key, result)
            return result
    except _Unavailable as exc:
        return _fail(CODE_INTERNAL_ERROR, str(exc))


# ══════════════════════════════════════════════════════════════════════════
# 0.3.0 · S2f · Story 解绑 / 归档切换守卫
# ══════════════════════════════════════════════════════════════════════════


def _story_switch_subject(
    credential: subjects.Credential | None,
    conn: sqlite3.Connection,
    *,
    now: int,
    project_id: str,
    action: str,
    actor_run_id: str,
    branch_id: str,
) -> tuple[subjects.Subject | None, CommandResult | None]:
    """身份核验 → 子 run/分支上下文守卫 → 项目角色核验（顺序是判据）。"""
    subject = _verify(credential, conn, now_ms=now)
    if not subject.verified:
        return None, _from_subject(subject)
    try:
        story_switch.assert_session_level_context(
            conn, actor_run_id=actor_run_id, branch_id=branch_id
        )
    except story_switch.StorySwitchError as exc:
        return None, _fail(exc.code, exc.message, **exc.details)
    if project_id:
        subject = _verify(
            credential,
            conn,
            now_ms=now,
            project_id=project_id,
            action=action,
        )
        if not subject.verified:
            return None, _from_subject(subject)
    return subject, None


def _story_switch_binding_state(
    store: story_switch.BindingStore, story_id: str, session_id: str
) -> tuple[list[dict[str, Any]], bool, str]:
    rows = store.list_bindings(story_id, session_id) if store.table_present else []
    active = [row for row in rows if not row.get("unbound_at")]
    unbound_at = store.latest_unbound_at(story_id, session_id) if store.table_present else ""
    return rows, bool(active), unbound_at


def request_story_switch(
    credential: subjects.Credential | None,
    *,
    story_id: str,
    session_id: str,
    reason: str = "",
    actor_run_id: str = "",
    branch_id: str = "",
    request_id: str = "",
    idempotency_key: str = "",
    runtime_path: str | None = None,
    conn: sqlite3.Connection | None = None,
    path: str | None = None,
    now_ms: int | None = None,
) -> CommandResult:
    """``story.request_switch(session_id, story_id)`` —— 切换守卫（0.3.0 S2f）。

    - 解析 Story/Session（沿用 ``story_session_bindings`` 与 ``issue_id ↔ story_id``
      映射；``agent_branches.issue_id`` 只是来源引用，不拥有 binding）；
    - **resolved 判定 fail safe**：返回 ``resolved`` / ``blockers`` / ``options``；
    - ``coordination_mode=team``：直接解绑（写 ``unbound_at``）+ ``story.unbound``
      事件（actor / reason / mode），**不归档**；有活跃分支也允许；
    - ``coordination_mode=solo``：**不写业务库**，只返回给 UI：
      未解决 ``options = [continue, unbind_only]``；
      已解决 ``options = [archive_and_unbind, reject, unbind_only]``。
    """
    story_s = str(story_id or "").strip()
    session_s = str(session_id or "").strip()
    reason_s = str(reason or "").strip()
    if not story_s:
        return _fail(CODE_INVALID_ARGUMENT, "story_id 必填", field="story_id")
    if not session_s:
        return _fail(CODE_INVALID_ARGUMENT, "session_id 必填", field="session_id")
    now = _now(now_ms)
    store: story_switch.BindingStore | None = None
    pending: CommandResult | None = None
    try:
        with _transaction(conn, path=path) as c:
            broken = _precondition(c, "story_switch")
            if broken is not None:
                return broken
            story, outcome = _read_story_ref(c, story_s)
            if story is None:
                return _fail(
                    CODE_STORY_NOT_FOUND,
                    f"story={_story_not_found_text(story_s, outcome)}",
                    story_id=story_s,
                )
            story_s = str(story["id"] or story_s)
            project = subjects.project_of_story(c, story_s)
            subject, failure = _story_switch_subject(
                credential,
                c,
                now=now,
                project_id=project,
                action="issue:read",
                actor_run_id=actor_run_id,
                branch_id=branch_id,
            )
            if failure is not None:
                return failure
            assert subject is not None  # noqa: S101 - failure 已覆盖
            key, early = _idem_begin(
                c,
                credential,
                "request_story_switch",
                {
                    "story_id": story_s,
                    "session_id": session_s,
                    "reason": reason_s,
                    "actor_run_id": str(actor_run_id or ""),
                    "branch_id": str(branch_id or ""),
                },
                idempotency_key,
            )
            if early is not None:
                return early

            store = story_switch.BindingStore.open(c, runtime_path)
            rows, binding_active, unbound_at = _story_switch_binding_state(
                store, story_s, session_s
            )
            if not rows:
                return _fail(
                    story_switch.CODE_STORY_BINDING_NOT_FOUND,
                    "story / session 绑定不存在",
                    story_id=story_s,
                    session_id=session_s,
                )

            mode = story_switch.coordination_mode(c, project)
            resolved, blockers = story_switch.evaluate_resolved(c, story_s, now_ms=now)
            options = story_switch.options_for(resolved)
            default_option = story_switch.default_option_for(resolved)

            if mode == "team":
                changed = False
                deduplicated = not binding_active
                if binding_active:
                    updated = store.unbind_active(story_s, session_s)
                    changed = updated > 0
                    deduplicated = not changed
                rows_after, active_after, unbound_at = _story_switch_binding_state(
                    store, story_s, session_s
                )
                if changed:
                    _emit(
                        c,
                        "story.unbound",
                        "issue",
                        story_s,
                        subject=subject,
                        project_id=project,
                        before_rev=None,
                        after_rev=None,
                        payload={
                            "story_id": story_s,
                            "session_id": session_s,
                            "actor_uid": subject.uid,
                            "actor_kind": subject.kind,
                            "reason": reason_s or "story_switch",
                            "coordination_mode": mode,
                            "mode": mode,
                            "choice": "switch",
                            "human_authorized": str(subject.kind or "").lower() == "human"
                            or flow_lifecycle.is_human_uid(subject.uid, conn=c),
                            "unbound_at": unbound_at,
                        },
                        request_id=request_id,
                        idempotency_key=idempotency_key,
                        now_ms=now,
                    )
                pending = CommandResult(
                    True,
                    "",
                    200,
                    {
                        "story_id": story_s,
                        "session_id": session_s,
                        "coordination_mode": mode,
                        "resolved": resolved,
                        "blockers": blockers,
                        "options": [],
                        "default_option": "",
                        "changed": changed,
                        "unbound": not active_after,
                        "deduplicated": deduplicated,
                        "binding_active": active_after,
                        "unbound_at": unbound_at,
                        "reason": reason_s,
                        "actor_uid": subject.uid,
                        "actor_kind": subject.kind,
                    },
                    revision=_revision_of(story),
                )
                _idem_finish(c, credential, key, pending)
            else:
                # solo：不写业务库，返回给 UI 让人类显式决策
                pending = CommandResult(
                    True,
                    "",
                    200,
                    {
                        "story_id": story_s,
                        "session_id": session_s,
                        "coordination_mode": mode,
                        "resolved": resolved,
                        "blockers": blockers,
                        "options": options,
                        "default_option": default_option,
                        "changed": False,
                        "unbound": not binding_active,
                        "deduplicated": False,
                        "binding_active": binding_active,
                        "unbound_at": unbound_at,
                        "reason": reason_s,
                        "actor_uid": subject.uid,
                        "actor_kind": subject.kind,
                    },
                    revision=_revision_of(story),
                )
                _idem_finish(c, credential, key, pending)
        if store is not None:
            store.commit()
        assert pending is not None  # noqa: S101
        return pending
    except _Unavailable as exc:
        if store is not None:
            store.rollback()
        return _fail(CODE_INTERNAL_ERROR, str(exc))
    except sqlite3.Error as exc:
        if store is not None:
            store.rollback()
        return _fail(CODE_INTERNAL_ERROR, str(exc))
    finally:
        if store is not None:
            if pending is None:
                store.rollback()
            store.close()


def decide_story_switch(
    credential: subjects.Credential | None,
    *,
    story_id: str,
    session_id: str,
    choice: str,
    reason: str = "",
    confirm_archive: bool = False,
    actor_run_id: str = "",
    branch_id: str = "",
    request_id: str = "",
    idempotency_key: str = "",
    runtime_path: str | None = None,
    conn: sqlite3.Connection | None = None,
    path: str | None = None,
    now_ms: int | None = None,
) -> CommandResult:
    """Solo 切换决策（``POST /v1/stories/{storyId}/switch-decision``）。

    - ``archive_and_unbind``：仅已解决可用；归档走既有 ``archive_issue`` 语义
      （**不写 done**）；非 ``done``/``closed`` 必须人类授权 + reason + 二次确认；
      同时写 ``unbound_at`` 与 ``story.archived`` / ``story.unbound`` 事件；
    - ``unbind_only``：只写 ``unbound_at`` + ``story.unbound``，Story 状态不变、
      不取消任何子分支/子 run；
    - ``reject`` / ``continue``：不变更；重复决策幂等（``deduplicated=true``）。
    """
    story_s = str(story_id or "").strip()
    session_s = str(session_id or "").strip()
    choice_s = str(choice or "").strip().lower()
    reason_s = str(reason or "").strip()
    if not story_s:
        return _fail(CODE_INVALID_ARGUMENT, "story_id 必填", field="story_id")
    if not session_s:
        return _fail(CODE_INVALID_ARGUMENT, "session_id 必填", field="session_id")
    if choice_s not in story_switch.ALL_OPTIONS:
        return _fail(
            CODE_INVALID_ARGUMENT,
            "choice 不合法",
            field="choice",
            allowed_options=list(story_switch.ALL_OPTIONS),
        )
    now = _now(now_ms)
    store: story_switch.BindingStore | None = None
    pending: CommandResult | None = None
    try:
        with _transaction(conn, path=path) as c:
            broken = _precondition(c, "story_switch")
            if broken is not None:
                return broken
            story, outcome = _read_story_ref(c, story_s)
            if story is None:
                return _fail(
                    CODE_STORY_NOT_FOUND,
                    f"story={_story_not_found_text(story_s, outcome)}",
                    story_id=story_s,
                )
            story_s = str(story["id"] or story_s)
            project = subjects.project_of_story(c, story_s)
            action = (
                "issue:archive"
                if choice_s == story_switch.OPT_ARCHIVE_AND_UNBIND
                else "issue:read"
            )
            subject, failure = _story_switch_subject(
                credential,
                c,
                now=now,
                project_id=project,
                action=action,
                actor_run_id=actor_run_id,
                branch_id=branch_id,
            )
            if failure is not None:
                return failure
            assert subject is not None  # noqa: S101

            mode = story_switch.coordination_mode(c, project)
            if mode != "solo":
                return _fail(
                    CODE_INVALID_ARGUMENT,
                    "team 模式切换直接解绑，不使用 switch-decision",
                    reason="team_mode_no_decision",
                    coordination_mode=mode,
                )

            store = story_switch.BindingStore.open(c, runtime_path)
            rows, binding_active, unbound_at = _story_switch_binding_state(
                store, story_s, session_s
            )
            if not rows:
                return _fail(
                    story_switch.CODE_STORY_BINDING_NOT_FOUND,
                    "story / session 绑定不存在",
                    story_id=story_s,
                    session_id=session_s,
                )

            resolved, blockers = story_switch.evaluate_resolved(c, story_s, now_ms=now)
            options = story_switch.options_for(resolved)
            if choice_s == story_switch.OPT_ARCHIVE_AND_UNBIND and not resolved:
                return _fail(
                    story_switch.CODE_STORY_NOT_RESOLVED,
                    "Story 尚未解决，不能归档",
                    story_id=story_s,
                    session_id=session_s,
                    blockers=blockers,
                    options=options,
                )
            if choice_s not in options:
                return _fail(
                    CODE_INVALID_ARGUMENT,
                    "choice 不在当前可选项中",
                    field="choice",
                    reason="option_not_allowed",
                    options=options,
                    blockers=blockers,
                )

            status0 = str(story["status"] or "").strip().lower()
            actor_is_human = (
                str(subject.kind or "").strip().lower() == "human"
                or flow_lifecycle.is_human_uid(subject.uid, conn=c)
            )
            needs_human = status0 not in story_switch.DONE_STATUSES
            if choice_s == story_switch.OPT_ARCHIVE_AND_UNBIND and status0 != "archived":
                if needs_human:
                    if not actor_is_human:
                        return _fail(
                            flow_lifecycle.CODE_HUMAN_AUTHORIZATION_REQUIRED,
                            "非终态归档需要人类显式授权（智能体不能自己收口）",
                            status=status0,
                        )
                    if not reason_s:
                        return _fail(
                            flow_lifecycle.CODE_REASON_REQUIRED,
                            "归档原因必填",
                            field="reason",
                        )
                    if confirm_archive is not True:
                        return _fail(
                            story_switch.CODE_CONFIRM_ARCHIVE_REQUIRED,
                            "归档需要二次确认（confirm_archive=true）",
                            field="confirm_archive",
                        )

            key, early = _idem_begin(
                c,
                credential,
                "decide_story_switch",
                {
                    "story_id": story_s,
                    "session_id": session_s,
                    "choice": choice_s,
                    "reason": reason_s,
                    "confirm_archive": bool(confirm_archive),
                },
                idempotency_key,
            )
            if early is not None:
                return early

            current = _revision_of(story)
            final_rev = current
            final_status = str(story["status"] or "")
            changed = False
            archived_changed = False
            unbound_changed = False
            archived_info: dict[str, Any] = {}

            if choice_s == story_switch.OPT_ARCHIVE_AND_UNBIND:
                if status0 == "archived":
                    archived_info = {
                        "archived_from_status": str(story["archived_from_status"] or "")
                        if "archived_from_status" in story.keys()
                        else "",
                        "archive_reason": str(story["archive_reason"] or "")
                        if "archive_reason" in story.keys()
                        else "",
                        "archived_by": str(story["archived_by"] or "")
                        if "archived_by" in story.keys()
                        else "",
                        "legacy_archived": False,
                        "auto": False,
                        "completion_ready": False,
                    }
                else:
                    try:
                        archived = flow_lifecycle.archive_issue(
                            story_s,
                            conn=c,
                            actor_uid=subject.uid,
                            actor_kind=subject.kind,
                            actor_audit_uid=subject.audit_uid,
                            reason=reason_s,
                            human_authorized=actor_is_human,
                            emit_event=False,
                            surface="flow.commands.story_switch_decision",
                            now_ms=now,
                        )
                    except flow_lifecycle.LifecycleError as exc:
                        return _fail(exc.code, str(exc), **exc.detail)
                    except gate.GateBlocked as blocked:
                        return _fail(
                            CODE_GATE_BLOCKED,
                            "归档被门禁拦下",
                            blockers=[b.to_dict() for b in blocked.result.blockers],
                            blocker_codes=list(blocked.result.codes),
                        )
                    archived_info = archived
                    archived_changed = bool(archived.get("changed"))
                    if archived_changed:
                        c.execute(
                            "UPDATE issues SET revision = revision + 1 WHERE id = ?",
                            (story_s,),
                        )
                        final_rev = current + 1
                        final_status = "archived"
                        from_status = str(archived.get("archived_from_status") or "")
                        _emit(
                            c,
                            "story.archived",
                            "issue",
                            story_s,
                            subject=subject,
                            project_id=project,
                            before_rev=current,
                            after_rev=current + 1,
                            payload={
                                "reason": reason_s,
                                "already_archived": False,
                                "archived_from_status": from_status,
                                "auto": bool(archived.get("auto")),
                                "human_authorized": actor_is_human,
                                "completion_ready": bool(
                                    archived.get("completion_ready")
                                ),
                                "coordination_mode": mode,
                                "mode": mode,
                                "session_id": session_s,
                                "choice": choice_s,
                                "confirm_archive": bool(confirm_archive),
                                "actor_uid": subject.uid,
                                "actor_kind": subject.kind,
                            },
                            request_id=request_id,
                            idempotency_key=idempotency_key,
                            now_ms=now,
                        )
                if binding_active:
                    updated = store.unbind_active(story_s, session_s)
                    unbound_changed = updated > 0
                if unbound_changed:
                    _, _, unbound_at = _story_switch_binding_state(
                        store, story_s, session_s
                    )
                    _emit(
                        c,
                        "story.unbound",
                        "issue",
                        story_s,
                        subject=subject,
                        project_id=project,
                        before_rev=current,
                        after_rev=final_rev,
                        payload={
                            "story_id": story_s,
                            "session_id": session_s,
                            "actor_uid": subject.uid,
                            "actor_kind": subject.kind,
                            "reason": reason_s or "archive_and_unbind",
                            "coordination_mode": mode,
                            "mode": mode,
                            "choice": choice_s,
                            "human_authorized": actor_is_human,
                            "unbound_at": unbound_at,
                        },
                        request_id=request_id,
                        idempotency_key=idempotency_key,
                        now_ms=now,
                    )
                changed = archived_changed or unbound_changed

            elif choice_s == story_switch.OPT_UNBIND_ONLY:
                if binding_active:
                    updated = store.unbind_active(story_s, session_s)
                    unbound_changed = updated > 0
                    if unbound_changed:
                        _, _, unbound_at = _story_switch_binding_state(
                            store, story_s, session_s
                        )
                        _emit(
                            c,
                            "story.unbound",
                            "issue",
                            story_s,
                            subject=subject,
                            project_id=project,
                            before_rev=current,
                            after_rev=current,
                            payload={
                                "story_id": story_s,
                                "session_id": session_s,
                                "actor_uid": subject.uid,
                                "actor_kind": subject.kind,
                                "reason": reason_s or "unbind_only",
                                "coordination_mode": mode,
                                "mode": mode,
                                "choice": choice_s,
                                "human_authorized": actor_is_human,
                                "unbound_at": unbound_at,
                            },
                            request_id=request_id,
                            idempotency_key=idempotency_key,
                            now_ms=now,
                        )
                changed = unbound_changed

            # reject / continue：不变更任何状态
            _, active_after, unbound_at = _story_switch_binding_state(
                store, story_s, session_s
            )
            archived_flag = final_status.strip().lower() == "archived"
            deduplicated = not changed
            pending = CommandResult(
                True,
                "",
                200,
                {
                    "story_id": story_s,
                    "session_id": session_s,
                    "coordination_mode": mode,
                    "choice": choice_s,
                    "resolved": resolved,
                    "blockers": blockers,
                    "options": options,
                    "changed": changed,
                    "unbound": not active_after,
                    "archived": archived_flag,
                    "deduplicated": deduplicated,
                    "binding_active": active_after,
                    "unbound_at": unbound_at,
                    "reason": reason_s,
                    "actor_uid": subject.uid,
                    "actor_kind": subject.kind,
                    "human_authorized": actor_is_human,
                    "story_status": final_status,
                    "status": final_status,
                    "archived_from_status": str(
                        archived_info.get("archived_from_status") or ""
                    ),
                    "archive_reason": str(
                        archived_info.get("archive_reason") or ""
                    ),
                    "archived_by": str(archived_info.get("archived_by") or ""),
                    "legacy_archived": bool(archived_info.get("legacy_archived")),
                    "auto": bool(archived_info.get("auto")),
                    "completion_ready": bool(
                        archived_info.get("completion_ready")
                    ),
                    "revision": final_rev,
                },
                revision=final_rev,
            )
            _idem_finish(c, credential, key, pending)
        if store is not None:
            store.commit()
        assert pending is not None  # noqa: S101
        return pending
    except (_Unavailable, sqlite3.Error) as exc:
        if store is not None:
            store.rollback()
        return _fail(CODE_INTERNAL_ERROR, str(exc))
    finally:
        if store is not None:
            try:
                if pending is None:
                    store.rollback()
            finally:
                store.close()


# ══════════════════════════════════════════════════════════════════════════
# ⑪ 0.6.0 · #407 M1c · 全局工作流配置（状态 / 角色 / 策略 / 预设 / 项目绑定）
# ══════════════════════════════════════════════════════════════════════════
# 依据：0.6.0 设计《可编辑的状态、角色与迁移策略》§2–§8。
#
# 口径（每条都在代码里落成一个判据，不靠文档记性）：
#
#   * **谁能改**：有效项目角色 maintainer / owner（含智能体），动作
#     ``workflow:manage``（最低 maintainer，不新增权限档）。全局目录类写入
#     （不带 ``project_id``）要求「在任意一个项目里够 maintainer / owner」；
#     项目绑定类写入按该项目的 gate 判（``acting_as`` 生效身份 + owner 天花板
#     原样生效）。
#   * **必带参数**：``reason``（缺 ⇒ 400 ``reason_required``）与 ``If-Match``
#     revision（乐观锁；``expected_revision`` 与当前不符 ⇒ 409 ``version_conflict``）。
#   * **失败关闭**：校验失败一律 400 ``invalid_workflow_config``（不落库）。
#   * **同值重放**：``changed=false``，不涨 revision、不写事件。
#   * **内置不可删**：7 个内置状态 / 5 个内置角色 / 内置 ``default`` 策略。



def _workflow_config_fail(exc: workflow_config.ConfigError) -> CommandResult:
    """配置校验失败 ⇒ 400 ``invalid_workflow_config`` + ``details.reason``。"""
    return _fail(CODE_INVALID_WORKFLOW_CONFIG, str(exc), reason=exc.reason, **exc.detail)


def _require_reason(reason: str) -> tuple[str, CommandResult | None]:
    text = str(reason or "").strip()
    if not text:
        return "", _fail(
            flow_lifecycle.CODE_REASON_REQUIRED,
            "全局配置写入必须给出 reason",
            reason="reason_required",
        )
    return text, None


def _expected_revision_or(
    expected_revision: int | None, current: int
) -> tuple[int, CommandResult | None]:
    """乐观锁：``None`` ⇒ 用当前 revision（与既有命令同一口径）；不符 ⇒ 409。"""
    expected = current if expected_revision is None else int(expected_revision)
    if expected != current:
        return expected, _fail(
            CODE_VERSION_CONFLICT,
            f"revision {expected} != {current}",
            current_revision=current,
        )
    return expected, None


def _verify_workflow_manage(
    credential: subjects.Credential | None,
    conn: sqlite3.Connection,
    *,
    now_ms: int,
    project_id: str = "",
) -> tuple[subjects.Subject | None, CommandResult | None]:
    """全局配置写权限：有效项目角色 ``maintainer`` / ``owner``（**含智能体**）。

    - 给了 ``project_id``（项目绑定类写操作）：走与项目内动作同一条 gate
      （``workflow:manage``，最低 maintainer）；``acting_as`` 的生效身份与 owner
      天花板原样生效 —— 不新增权限档，也不放宽一次实际调用。
    - 没给（全局目录类写操作）：在**调用者是成员**的项目里逐个试同一条 gate。
      任意一个项目里够 maintainer / owner 即可改全局配置；一个都不够 ⇒ 403
      ``forbidden_role``（成员身份成立但角色不足）。一个项目都不是成员 ⇒ 先跑
      账号级核验把真实拒因报出来（未认证 / 账号停用 / 未绑定 / 缺授权）。
    """
    if project_id:
        subject = _verify(
            credential,
            conn,
            now_ms=now_ms,
            project_id=project_id,
            action=WORKFLOW_ACTION_MANAGE,
        )
        if subject.verified:
            return subject, None
        return None, _from_subject(subject)

    #: 候选项目：生效身份（智能体自己 / 被代理的 owner）在成员表里的非撤销行。
    uids: list[str] = []
    if isinstance(credential, subjects.Credential):
        for value in (credential.normalized_uid, str(credential.owner_uid or "")):
            text = str(value or "").strip()
            if text and text not in uids:
                uids.append(text)
    candidates: list[tuple[int, str]] = []
    if uids and guard.has_table(conn, "project_members"):
        marks = ",".join("?" for _ in uids)
        rows = conn.execute(
            "SELECT project_id, role FROM project_members"
            f" WHERE uid IN ({marks}) AND revoked_at_ms IS NULL",
            tuple(uids),
        ).fetchall()
        for row in rows:
            pid = str(row[0] or "").strip()
            if not pid:
                continue
            rank = authz.ROLE_ORDER.get(str(row[1] or "").strip().lower(), 0)
            candidates.append((rank, pid))
    # 角色高的先试：owner 项目里也能过，但先试权限高的少一次判定。
    candidates.sort(key=lambda item: (-item[0], item[1]))
    denied: CommandResult | None = None
    for _rank, pid in candidates:
        subject = _verify(
            credential,
            conn,
            now_ms=now_ms,
            project_id=pid,
            action=WORKFLOW_ACTION_MANAGE,
        )
        if subject.verified:
            return subject, None
        if denied is None:
            denied = _from_subject(subject)
    if denied is not None:
        return None, denied
    subject = _verify(credential, conn, now_ms=now_ms, action=WORKFLOW_ACTION_MANAGE)
    if not subject.verified:
        return None, _from_subject(subject)
    return None, _fail(
        subjects.CODE_FORBIDDEN_ROLE,
        "全局工作流配置需要至少一个项目的 maintainer / owner 角色",
        failed_level=subjects.LEVEL_PROJECT_AUTHORIZED,
    )


def _workflow_event(
    conn: sqlite3.Connection,
    action: str,
    resource_type: str,
    resource_id: str,
    *,
    subject: subjects.Subject,
    operation: str,
    before: dict[str, Any] | None,
    after: dict[str, Any] | None,
    revision: int,
    reason: str,
    project_id: str = "",
    extra: dict[str, Any] | None = None,
    request_id: str = "",
    idempotency_key: str = "",
    now_ms: int = 0,
) -> int | None:
    """配置变更审计事件：``before / after / revision / actor / effective`` 恒在。"""
    payload: dict[str, Any] = {
        "operation": operation,
        "before": before,
        "after": after,
        "revision": revision,
        "reason": reason,
        "actor": subject.uid,
    }
    if extra:
        payload.update(extra)
    return _emit(
        conn,
        action,
        resource_type,
        resource_id,
        subject=subject,
        project_id=project_id,
        before_rev=revision - 1 if revision > 0 else None,
        after_rev=revision,
        payload=payload,
        request_id=request_id,
        idempotency_key=idempotency_key,
        now_ms=now_ms,
    )


# ── 状态目录：新增 / 修改 / 删除 ────────────────────────────────────────────


# ── 0.7.0 · #432 M3 · 0.6 删除路径的自动化引用完整性（设计 §5.3 / §12.2）───────


def _automation_reference_conflict(
    conn: sqlite3.Connection,
    *,
    status_key: str = "",
    role_key: str = "",
) -> CommandResult | None:
    """删自定义状态 / 角色前的自动化引用扫描：命中 ⇒ 409 ``automation_reference_conflict``。

    规则把状态 key（``condition`` 的 ``issue.status`` / ``transition.to_status``）与角色 key
    （``condition`` 的 ``issue.roles.<key>`` / ``append_task.role_key``）当**逻辑引用**用；
    删掉被引用的状态 / 角色就会留下悬空引用 —— 这里 fail closed：**拒删**、把引用它的
    未软删规则 id 列进 ``details.rule_ids``，**不自动改写规则**（怎么改是人的决定）。

    - 缺表（067 未装）⇒ ``find_rule_ids_referencing`` 返回 ``[]`` ⇒ 与 0.7.0 之前逐字一致；
    - 只算未软删规则（软删的规则不再生效，不该挡住清理）；
    - 与 0.6 自己的引用检查（内置不可删 / 初始状态被引用 / 角色被策略引用）各管一摊：
      本检查在那些之后、任何写入之前跑。
    """
    try:
        rule_ids = automation_refs.find_rule_ids_referencing(
            conn, status_key=str(status_key or ""), role_key=str(role_key or "")
        )
    except sqlite3.Error as exc:  # 读不出引用清单 ⇒ 同样 fail closed（宁可拒删）
        return _fail(
            CODE_AUTOMATION_REFERENCE_CONFLICT,
            f"自动化规则引用扫描失败，拒绝删除；先修库或重试：{exc}",
            reason="automation_reference_scan_failed",
            status_key=str(status_key or ""),
            role_key=str(role_key or ""),
        )
    if not rule_ids:
        return None
    target = f"status={status_key}" if status_key else f"role={role_key}"
    return _fail(
        CODE_AUTOMATION_REFERENCE_CONFLICT,
        f"{target} 仍被 {len(rule_ids)} 条自动化规则引用：{', '.join(rule_ids)}"
        "（先改规则再去掉引用，系统不自动改写规则）",
        reason="automation_reference_conflict",
        status_key=str(status_key or ""),
        role_key=str(role_key or ""),
        rule_ids=list(rule_ids),
        referenced_by=list(rule_ids),
    )


def create_workflow_status(
    credential: subjects.Credential | None,
    *,
    key: str,
    label: str,
    category: str,
    reason: str = "",
    expected_revision: int | None = None,
    request_id: str = "",
    idempotency_key: str = "",
    conn: sqlite3.Connection | None = None,
    path: str | None = None,
    now_ms: int | None = None,
) -> CommandResult:
    """新增自定义中间状态（201；``If-Match: rev=0``）。"""
    reason_s, broken_reason = _require_reason(reason)
    if broken_reason is not None:
        return broken_reason
    if expected_revision is not None and int(expected_revision) != 0:
        return _fail(
            CODE_VERSION_CONFLICT,
            f"新建状态必须用 If-Match: rev=0（收到 rev={expected_revision}）",
            current_revision=0,
        )
    try:
        key_s = workflow_config.validate_status_key(key)
        if key_s in workflow_config.BUILTIN_STATUS_KEYS:
            raise workflow_config.ConfigError(
                "builtin_status_immutable",
                f"内置状态不可重建（保留 key）：{key_s}",
                key=key_s,
            )
        label_s = workflow_config.validate_label(label)
        category_s = workflow_config.validate_status_category(category)
    except workflow_config.ConfigError as exc:
        return _workflow_config_fail(exc)
    body = {"key": key_s, "label": label_s, "category": category_s, "reason": reason_s}
    now = _now(now_ms)
    try:
        with _transaction(conn, path=path) as work:
            broken = _precondition(work, "create_workflow_status")
            if broken is not None:
                return broken
            subject, denied = _verify_workflow_manage(credential, work, now_ms=now)
            if denied is not None:
                return denied
            idem, early = _idem_begin(
                work, credential, "create_workflow_status", body, idempotency_key
            )
            if early is not None:
                return early
            existing = workflow_config.record_stat(work, "workflow_statuses", "key", key_s)
            if existing is not None:
                return _fail(
                    CODE_VERSION_CONFLICT,
                    f"状态 key 已存在：{key_s}",
                    current_revision=_revision_of(existing),
                    reason="duplicate_key",
                    key=key_s,
                )
            work.execute(
                "INSERT INTO workflow_statuses"
                " (key, label, category, semantic, builtin, revision)"
                " VALUES (?, ?, ?, '', 0, 1)",
                (key_s, label_s, category_s),
            )
            after = {
                "key": key_s,
                "label": label_s,
                "category": category_s,
                "semantic": "",
                "builtin": False,
                "revision": 1,
            }
            _workflow_event(
                work,
                "workflow.status_changed",
                "workflow_status",
                key_s,
                subject=subject,
                operation="create",
                before=None,
                after=after,
                revision=1,
                reason=reason_s,
                request_id=request_id,
                idempotency_key=idempotency_key,
                now_ms=now,
            )
            result = CommandResult(
                True, "", 201, {"status": after, "revision": 1, "changed": True}, revision=1
            )
            _idem_finish(work, credential, idem, result)
            return result
    except _Unavailable as exc:
        return _fail(CODE_INTERNAL_ERROR, str(exc))
    except sqlite3.IntegrityError as exc:
        return _fail(
            CODE_INVALID_WORKFLOW_CONFIG, f"写入被存储层拒绝：{exc}", reason="integrity_error"
        )


def update_workflow_status(
    credential: subjects.Credential | None,
    *,
    key: str,
    label: str | None = None,
    category: str | None = None,
    reason: str = "",
    expected_revision: int | None = None,
    request_id: str = "",
    idempotency_key: str = "",
    conn: sqlite3.Connection | None = None,
    path: str | None = None,
    now_ms: int | None = None,
) -> CommandResult:
    """改状态 label / category（内置状态不可改 key、不可改 category）。"""
    reason_s, broken_reason = _require_reason(reason)
    if broken_reason is not None:
        return broken_reason
    key_s = str(key or "").strip().lower()
    body = {
        "key": key_s,
        "label": label,
        "category": category,
        "reason": reason_s,
    }
    now = _now(now_ms)
    try:
        with _transaction(conn, path=path) as work:
            broken = _precondition(work, "update_workflow_status")
            if broken is not None:
                return broken
            subject, denied = _verify_workflow_manage(credential, work, now_ms=now)
            if denied is not None:
                return denied
            row = workflow_config.record_stat(work, "workflow_statuses", "key", key_s)
            if row is None or row["deleted_at_ms"] is not None:
                return _fail(
                    CODE_WORKFLOW_NOT_FOUND, f"状态不存在或已删除：{key_s}", key=key_s
                )
            idem, early = _idem_begin(
                work, credential, "update_workflow_status", body, idempotency_key
            )
            if early is not None:
                return early
            current = _revision_of(row)
            _expected, conflict = _expected_revision_or(expected_revision, current)
            if conflict is not None:
                return conflict
            before = workflow_config.status_view(row)
            try:
                new_label = (
                    before["label"] if label is None else workflow_config.validate_label(label)
                )
                if category is None:
                    new_category = before["category"]
                else:
                    new_category = workflow_config.validate_status_category(category)
                    if before["builtin"] and new_category != before["category"]:
                        raise workflow_config.ConfigError(
                            "builtin_status_immutable",
                            f"内置状态的 category 不可改：{key_s}",
                            key=key_s,
                        )
            except workflow_config.ConfigError as exc:
                return _workflow_config_fail(exc)
            if new_label == before["label"] and new_category == before["category"]:
                result = CommandResult(
                    True,
                    "",
                    200,
                    {"status": before, "revision": current, "changed": False},
                    revision=current,
                )
                _idem_finish(work, credential, idem, result)
                return result
            new_revision = current + 1
            work.execute(
                "UPDATE workflow_statuses SET label = ?, category = ?, revision = ?"
                " WHERE key = ? AND revision = ?",
                (new_label, new_category, new_revision, key_s, current),
            )
            after = dict(before)
            after["label"] = new_label
            after["category"] = new_category
            after["revision"] = new_revision
            _workflow_event(
                work,
                "workflow.status_changed",
                "workflow_status",
                key_s,
                subject=subject,
                operation="update",
                before=before,
                after=after,
                revision=new_revision,
                reason=reason_s,
                request_id=request_id,
                idempotency_key=idempotency_key,
                now_ms=now,
            )
            result = CommandResult(
                True,
                "",
                200,
                {"status": after, "revision": new_revision, "changed": True},
                revision=new_revision,
            )
            _idem_finish(work, credential, idem, result)
            return result
    except _Unavailable as exc:
        return _fail(CODE_INTERNAL_ERROR, str(exc))


def delete_workflow_status(
    credential: subjects.Credential | None,
    *,
    key: str,
    migrate_to: str,
    reason: str = "",
    expected_revision: int | None = None,
    request_id: str = "",
    idempotency_key: str = "",
    conn: sqlite3.Connection | None = None,
    path: str | None = None,
    now_ms: int | None = None,
) -> CommandResult:
    """删自定义状态：必须 ``migrate_to``（非 ``done`` 的现存状态）。

    同一事务内三件事：存量 Issue 的 ``status`` 迁到 ``migrate_to``（每个 Issue 一条
    ``issue.status_migrated`` 事件，带 reason / from / to / 配置操作人）、从所有策略
    移除引用该状态的迁移边（受影响策略 revision 递增）、状态软删（revision 递增）。
    """
    reason_s, broken_reason = _require_reason(reason)
    if broken_reason is not None:
        return broken_reason
    key_s = str(key or "").strip().lower()
    target_raw = str(migrate_to or "").strip().lower()
    if not target_raw:
        return _fail(
            CODE_INVALID_WORKFLOW_CONFIG,
            "删除状态必须给出 migrate_to（存量 Issue 迁去哪）",
            reason="migrate_to_required",
        )
    if target_raw == key_s:
        return _fail(
            CODE_INVALID_WORKFLOW_CONFIG,
            "migrate_to 不能是被删除的状态自己",
            reason="migrate_to_self",
            migrate_to=target_raw,
        )
    body = {"key": key_s, "migrate_to": target_raw, "reason": reason_s}
    now = _now(now_ms)
    try:
        with _transaction(conn, path=path) as work:
            broken = _precondition(work, "delete_workflow_status")
            if broken is not None:
                return broken
            subject, denied = _verify_workflow_manage(credential, work, now_ms=now)
            if denied is not None:
                return denied
            row = workflow_config.record_stat(work, "workflow_statuses", "key", key_s)
            if row is None or row["deleted_at_ms"] is not None:
                return _fail(
                    CODE_WORKFLOW_NOT_FOUND, f"状态不存在或已删除：{key_s}", key=key_s
                )
            if bool(row["builtin"]):
                return _fail(
                    CODE_INVALID_WORKFLOW_CONFIG,
                    f"内置状态不可删除：{key_s}",
                    reason="builtin_status_immutable",
                    key=key_s,
                )
            # 0.7.0 · #432 M3：被自动化规则引用的状态不能删（409，列出 rule_id；不改写规则）
            conflict = _automation_reference_conflict(work, status_key=key_s)
            if conflict is not None:
                return conflict
            idem, early = _idem_begin(
                work, credential, "delete_workflow_status", body, idempotency_key
            )
            if early is not None:
                return early
            current = _revision_of(row)
            _expected, conflict = _expected_revision_or(expected_revision, current)
            if conflict is not None:
                return conflict
            target = workflow_config.status_exists(work, target_raw)
            if target is None:
                return _fail(
                    CODE_INVALID_WORKFLOW_CONFIG,
                    f"migrate_to 指向的状态不存在或已删除：{target_raw}",
                    reason="unknown_migrate_to_status",
                    migrate_to=target_raw,
                )
            if target["category"] == "done":
                return _fail(
                    CODE_INVALID_WORKFLOW_CONFIG,
                    "migrate_to 不能是 done（唯一完成终态只能经完成确认进入）",
                    reason="migrate_to_done",
                    migrate_to=target_raw,
                )
            # 受影响策略：把引用该状态的边删掉之后还必须是合法策略（fail closed 先算
            # 再写 —— 写了一半才发现策略不可达就晚了）。
            affected: list[tuple[dict[str, Any], list[dict[str, Any]]]] = []
            policy_rows = work.execute(
                "SELECT DISTINCT policy_key FROM workflow_transitions"
                " WHERE from_status = ? OR to_status = ?",
                (key_s, key_s),
            ).fetchall()
            for pr in policy_rows:
                policy_key = str(pr[0] or "").strip()
                policy_row = workflow_config.record_stat(
                    work, "workflow_policies", "policy_key", policy_key
                )
                if policy_row is None:
                    continue
                view = workflow_config.policy_view(work, policy_row)
                if view["initial_status"] == key_s:
                    return _fail(
                        CODE_INVALID_WORKFLOW_CONFIG,
                        f"状态被策略 {policy_key} 用作 initial_status，不能直接删"
                        "（先改策略的初始状态）",
                        reason="status_initial_status_reference",
                        key=key_s,
                        policy_key=policy_key,
                    )
                remaining = [
                    t
                    for t in view["transitions"]
                    if t["from_status"] != key_s and t["to_status"] != key_s
                ]
                try:
                    if not remaining:
                        raise workflow_config.ConfigError(
                            "policy_transitions_required",
                            f"删除状态 {key_s} 会让策略 {policy_key} 没有任何迁移边",
                            policy_key=policy_key,
                        )
                    workflow_config.validate_reachability(view["initial_status"], remaining)
                except workflow_config.ConfigError as exc:
                    return _workflow_config_fail(exc)
                affected.append((view, remaining))

            before = workflow_config.status_view(row)
            # 1) 存量 Issue 迁移（逐个留事件）
            issue_rows = work.execute(
                "SELECT id, status, revision, project_id FROM issues WHERE status = ?",
                (key_s,),
            ).fetchall()
            migrated_issues = 0
            for issue in issue_rows:
                issue_id = str(issue["id"] or "")
                issue_revision = _revision_of(issue)
                updated = work.execute(
                    "UPDATE issues SET status = ?, revision = ?,"
                    " updated_at = datetime('now', 'localtime')"
                    " WHERE id = ? AND revision = ?",
                    (target_raw, issue_revision + 1, issue_id, issue_revision),
                )
                if int(updated.rowcount or 0) == 0:
                    return _fail(
                        CODE_VERSION_CONFLICT,
                        "Issue 在迁移过程中被改动",
                        current_revision=issue_revision,
                        issue_id=issue_id,
                    )
                migrated_issues += 1
                _emit(
                    work,
                    "issue.status_migrated",
                    "issue",
                    issue_id,
                    subject=subject,
                    project_id=str(issue["project_id"] or ""),
                    before_rev=issue_revision,
                    after_rev=issue_revision + 1,
                    payload={
                        "from": key_s,
                        "to": target_raw,
                        "reason": reason_s,
                        "actor": subject.uid,
                        "config_operation": "workflow.status_deleted",
                    },
                    request_id=request_id,
                    idempotency_key=idempotency_key,
                    now_ms=now,
                )
            # 2) 从策略里摘掉引用该状态的迁移边（受影响策略 revision +1）
            affected_policies: list[str] = []
            for view, remaining in affected:
                policy_key = view["policy_key"]
                work.execute(
                    "DELETE FROM workflow_transition_roles WHERE policy_key = ?",
                    (policy_key,),
                )
                work.execute(
                    "DELETE FROM workflow_transitions WHERE policy_key = ?", (policy_key,)
                )
                for transition in remaining:
                    work.execute(
                        "INSERT INTO workflow_transitions"
                        " (policy_key, transition_key, from_status, to_status, effect,"
                        " allow_any_developer, require_reason)"
                        " VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (
                            policy_key,
                            transition["transition_key"],
                            transition["from_status"],
                            transition["to_status"],
                            transition["effect"],
                            1 if transition["allow_any_developer"] else 0,
                            1 if transition["require_reason"] else 0,
                        ),
                    )
                    for role_key in transition["allowed_roles"]:
                        work.execute(
                            "INSERT INTO workflow_transition_roles"
                            " (policy_key, transition_key, role_key) VALUES (?, ?, ?)",
                            (policy_key, transition["transition_key"], role_key),
                        )
                policy_revision = int(view["revision"]) + 1
                work.execute(
                    "UPDATE workflow_policies SET revision = ? WHERE policy_key = ?",
                    (policy_revision, policy_key),
                )
                after_policy = dict(view)
                after_policy["transitions"] = remaining
                after_policy["revision"] = policy_revision
                _workflow_event(
                    work,
                    "workflow.policy_changed",
                    "workflow_policy",
                    policy_key,
                    subject=subject,
                    operation="transitions_pruned",
                    before=view,
                    after=after_policy,
                    revision=policy_revision,
                    reason=reason_s,
                    extra={"removed_status": key_s},
                    request_id=request_id,
                    idempotency_key=idempotency_key,
                    now_ms=now,
                )
                affected_policies.append(policy_key)
            # 3) 状态软删
            new_revision = current + 1
            work.execute(
                "UPDATE workflow_statuses SET deleted_at_ms = ?, revision = ?"
                " WHERE key = ? AND revision = ?",
                (now, new_revision, key_s, current),
            )
            after = dict(before)
            after["revision"] = new_revision
            _workflow_event(
                work,
                "workflow.status_changed",
                "workflow_status",
                key_s,
                subject=subject,
                operation="delete",
                before=before,
                after=after,
                revision=new_revision,
                reason=reason_s,
                extra={"migrate_to": target_raw, "migrated_issues": migrated_issues},
                request_id=request_id,
                idempotency_key=idempotency_key,
                now_ms=now,
            )
            result = CommandResult(
                True,
                "",
                200,
                {
                    "deleted": key_s,
                    "migrate_to": target_raw,
                    "migrated_issues": migrated_issues,
                    "affected_policies": affected_policies,
                    "revision": new_revision,
                    "changed": True,
                },
                revision=new_revision,
            )
            _idem_finish(work, credential, idem, result)
            return result
    except _Unavailable as exc:
        return _fail(CODE_INTERNAL_ERROR, str(exc))


# ── 角色目录：新增 / 修改 / 删除 ────────────────────────────────────────────


def create_workflow_role(
    credential: subjects.Credential | None,
    *,
    key: str,
    label: str,
    business_line_key: str = "",
    reason: str = "",
    expected_revision: int | None = None,
    request_id: str = "",
    idempotency_key: str = "",
    conn: sqlite3.Connection | None = None,
    path: str | None = None,
    now_ms: int | None = None,
) -> CommandResult:
    """新增自定义 Issue 角色（201；``If-Match: rev=0``）。"""
    reason_s, broken_reason = _require_reason(reason)
    if broken_reason is not None:
        return broken_reason
    if expected_revision is not None and int(expected_revision) != 0:
        return _fail(
            CODE_VERSION_CONFLICT,
            f"新建角色必须用 If-Match: rev=0（收到 rev={expected_revision}）",
            current_revision=0,
        )
    try:
        key_s = workflow_config.validate_role_key(key)
        if key_s in workflow_config.BUILTIN_ROLE_KEYS:
            raise workflow_config.ConfigError(
                "builtin_role_immutable", f"内置角色不可重建（保留 key）：{key_s}", key=key_s
            )
        label_s = workflow_config.validate_label(label)
        bl_s = workflow_config.validate_business_line_ref(
            business_line_key, allow_wildcard=False
        )
    except workflow_config.ConfigError as exc:
        return _workflow_config_fail(exc)
    body = {"key": key_s, "label": label_s, "business_line_key": bl_s, "reason": reason_s}
    now = _now(now_ms)
    try:
        with _transaction(conn, path=path) as work:
            broken = _precondition(work, "create_workflow_role")
            if broken is not None:
                return broken
            subject, denied = _verify_workflow_manage(credential, work, now_ms=now)
            if denied is not None:
                return denied
            idem, early = _idem_begin(
                work, credential, "create_workflow_role", body, idempotency_key
            )
            if early is not None:
                return early
            existing = workflow_config.record_stat(work, "workflow_roles", "key", key_s)
            if existing is not None:
                return _fail(
                    CODE_VERSION_CONFLICT,
                    f"角色 key 已存在：{key_s}",
                    current_revision=_revision_of(existing),
                    reason="duplicate_key",
                    key=key_s,
                )
            work.execute(
                "INSERT INTO workflow_roles"
                " (key, label, builtin, business_line_key, revision) VALUES (?, ?, 0, ?, 1)",
                (key_s, label_s, bl_s),
            )
            after = {
                "key": key_s,
                "label": label_s,
                "builtin": False,
                "business_line_key": bl_s,
                "revision": 1,
            }
            _workflow_event(
                work,
                "workflow.role_changed",
                "workflow_role",
                key_s,
                subject=subject,
                operation="create",
                before=None,
                after=after,
                revision=1,
                reason=reason_s,
                request_id=request_id,
                idempotency_key=idempotency_key,
                now_ms=now,
            )
            result = CommandResult(
                True, "", 201, {"role": after, "revision": 1, "changed": True}, revision=1
            )
            _idem_finish(work, credential, idem, result)
            return result
    except _Unavailable as exc:
        return _fail(CODE_INTERNAL_ERROR, str(exc))
    except sqlite3.IntegrityError as exc:
        return _fail(
            CODE_INVALID_WORKFLOW_CONFIG, f"写入被存储层拒绝：{exc}", reason="integrity_error"
        )


def update_workflow_role(
    credential: subjects.Credential | None,
    *,
    key: str,
    label: str | None = None,
    business_line_key: str | None = None,
    reason: str = "",
    expected_revision: int | None = None,
    request_id: str = "",
    idempotency_key: str = "",
    conn: sqlite3.Connection | None = None,
    path: str | None = None,
    now_ms: int | None = None,
) -> CommandResult:
    """改角色 label / business_line_key（内置角色只可改 label）。"""
    reason_s, broken_reason = _require_reason(reason)
    if broken_reason is not None:
        return broken_reason
    key_s = str(key or "").strip().lower()
    body = {
        "key": key_s,
        "label": label,
        "business_line_key": business_line_key,
        "reason": reason_s,
    }
    now = _now(now_ms)
    try:
        with _transaction(conn, path=path) as work:
            broken = _precondition(work, "update_workflow_role")
            if broken is not None:
                return broken
            subject, denied = _verify_workflow_manage(credential, work, now_ms=now)
            if denied is not None:
                return denied
            row = workflow_config.record_stat(work, "workflow_roles", "key", key_s)
            if row is None or row["deleted_at_ms"] is not None:
                return _fail(
                    CODE_WORKFLOW_NOT_FOUND, f"角色不存在或已删除：{key_s}", key=key_s
                )
            idem, early = _idem_begin(
                work, credential, "update_workflow_role", body, idempotency_key
            )
            if early is not None:
                return early
            current = _revision_of(row)
            _expected, conflict = _expected_revision_or(expected_revision, current)
            if conflict is not None:
                return conflict
            before = workflow_config.role_view(row)
            try:
                new_label = (
                    before["label"] if label is None else workflow_config.validate_label(label)
                )
                if business_line_key is None:
                    new_bl = before["business_line_key"]
                else:
                    new_bl = workflow_config.validate_business_line_ref(
                        business_line_key, allow_wildcard=False
                    )
                    if before["builtin"] and new_bl != before["business_line_key"]:
                        raise workflow_config.ConfigError(
                            "builtin_role_immutable",
                            f"内置角色的 business_line_key 不可改：{key_s}",
                            key=key_s,
                        )
            except workflow_config.ConfigError as exc:
                return _workflow_config_fail(exc)
            if new_label == before["label"] and new_bl == before["business_line_key"]:
                result = CommandResult(
                    True,
                    "",
                    200,
                    {"role": before, "revision": current, "changed": False},
                    revision=current,
                )
                _idem_finish(work, credential, idem, result)
                return result
            new_revision = current + 1
            work.execute(
                "UPDATE workflow_roles SET label = ?, business_line_key = ?, revision = ?"
                " WHERE key = ? AND revision = ?",
                (new_label, new_bl, new_revision, key_s, current),
            )
            after = dict(before)
            after["label"] = new_label
            after["business_line_key"] = new_bl
            after["revision"] = new_revision
            _workflow_event(
                work,
                "workflow.role_changed",
                "workflow_role",
                key_s,
                subject=subject,
                operation="update",
                before=before,
                after=after,
                revision=new_revision,
                reason=reason_s,
                request_id=request_id,
                idempotency_key=idempotency_key,
                now_ms=now,
            )
            result = CommandResult(
                True,
                "",
                200,
                {"role": after, "revision": new_revision, "changed": True},
                revision=new_revision,
            )
            _idem_finish(work, credential, idem, result)
            return result
    except _Unavailable as exc:
        return _fail(CODE_INTERNAL_ERROR, str(exc))


def delete_workflow_role(
    credential: subjects.Credential | None,
    *,
    key: str,
    mode: str = "",
    migrate_to_role: str = "",
    reason: str = "",
    expected_revision: int | None = None,
    request_id: str = "",
    idempotency_key: str = "",
    conn: sqlite3.Connection | None = None,
    path: str | None = None,
    now_ms: int | None = None,
) -> CommandResult:
    """删自定义角色：``mode`` ∈ ``unassign`` / ``migrate``（``migrate`` 要 ``migrate_to_role``）。

    - 内置 5 角色不可删（400 ``builtin_role_immutable``）。
    - 角色被策略引用（``workflow_transition_roles``）：``migrate`` 把引用改写到目标
      角色（受影响策略 revision 递增）；``unassign`` 直接拒绝（禁止悬空策略引用）。
    - Issue 角色分配（``issue_roles``）：``unassign`` 删行；``migrate`` 改写到目标角色
      （该 Issue 已有目标角色行时合并成一行并删源行）。
    - 该角色的预设一并删除，不留悬空预设。
    """
    reason_s, broken_reason = _require_reason(reason)
    if broken_reason is not None:
        return broken_reason
    key_s = str(key or "").strip().lower()
    mode_s = str(mode or "").strip().lower()
    target_s = str(migrate_to_role or "").strip().lower()
    body = {
        "key": key_s,
        "mode": mode_s,
        "migrate_to_role": target_s,
        "reason": reason_s,
    }
    now = _now(now_ms)
    try:
        with _transaction(conn, path=path) as work:
            broken = _precondition(work, "delete_workflow_role")
            if broken is not None:
                return broken
            subject, denied = _verify_workflow_manage(credential, work, now_ms=now)
            if denied is not None:
                return denied
            row = workflow_config.record_stat(work, "workflow_roles", "key", key_s)
            if row is None or row["deleted_at_ms"] is not None:
                return _fail(
                    CODE_WORKFLOW_NOT_FOUND, f"角色不存在或已删除：{key_s}", key=key_s
                )
            if bool(row["builtin"]):
                return _fail(
                    CODE_INVALID_WORKFLOW_CONFIG,
                    f"内置角色不可删除：{key_s}",
                    reason="builtin_role_immutable",
                    key=key_s,
                )
            # 0.7.0 · #432 M3：被自动化规则引用的角色不能删（409，列出 rule_id；即使
            # ``mode=migrate`` 也不改写规则 —— 规则引用是逻辑 key，悬空就是悬空）
            conflict = _automation_reference_conflict(work, role_key=key_s)
            if conflict is not None:
                return conflict
            idem, early = _idem_begin(
                work, credential, "delete_workflow_role", body, idempotency_key
            )
            if early is not None:
                return early
            current = _revision_of(row)
            _expected, conflict = _expected_revision_or(expected_revision, current)
            if conflict is not None:
                return conflict
            if mode_s not in ("", "unassign", "migrate"):
                return _fail(
                    CODE_INVALID_WORKFLOW_CONFIG,
                    "mode 只能是 unassign 或 migrate",
                    reason="invalid_delete_mode",
                    mode=mode_s,
                )
            policy_refs = work.execute(
                "SELECT DISTINCT policy_key, transition_key FROM workflow_transition_roles"
                " WHERE role_key = ?",
                (key_s,),
            ).fetchall()
            issue_refs = work.execute(
                "SELECT issue_id, assignee_uid FROM issue_roles WHERE role_key = ?",
                (key_s,),
            ).fetchall()
            preset_count = 0
            if guard.has_table(work, "workflow_role_presets"):
                preset_count = int(
                    work.execute(
                        "SELECT COUNT(*) FROM workflow_role_presets WHERE role_key = ?",
                        (key_s,),
                    ).fetchone()[0]
                )
            if not mode_s:
                if policy_refs or issue_refs or preset_count:
                    return _fail(
                        CODE_INVALID_WORKFLOW_CONFIG,
                        "角色仍在使用：请给出 unassign 或 migrate + migrate_to_role",
                        reason="role_in_use",
                        key=key_s,
                        policy_references=len(policy_refs),
                        issue_assignments=len(issue_refs),
                        preset_count=preset_count,
                    )
                mode_s = "unassign"
            if mode_s == "migrate":
                if not target_s:
                    return _fail(
                        CODE_INVALID_WORKFLOW_CONFIG,
                        "mode=migrate 必须给出 migrate_to_role",
                        reason="migrate_to_role_required",
                    )
                if target_s == key_s:
                    return _fail(
                        CODE_INVALID_WORKFLOW_CONFIG,
                        "migrate_to_role 不能是被删除的角色自己",
                        reason="migrate_to_self",
                        migrate_to_role=target_s,
                    )
                if not workflow_config.role_exists(work, target_s):
                    return _fail(
                        CODE_INVALID_WORKFLOW_CONFIG,
                        f"migrate_to_role 指向的角色不存在或已删除：{target_s}",
                        reason="unknown_migrate_to_role",
                        migrate_to_role=target_s,
                    )
            elif policy_refs:
                return _fail(
                    CODE_INVALID_WORKFLOW_CONFIG,
                    f"角色 {key_s} 仍被 {len(policy_refs)} 条策略迁移引用："
                    "先改策略，或用 mode=migrate + migrate_to_role 改写引用",
                    reason="role_referenced_by_policy",
                    key=key_s,
                    policy_references=len(policy_refs),
                )

            before = workflow_config.role_view(row)
            policy_revisions: list[str] = []
            if mode_s == "migrate" and policy_refs:
                touched = sorted({str(r[0] or "") for r in policy_refs})
                for policy_key in touched:
                    policy_row = workflow_config.record_stat(
                        work, "workflow_policies", "policy_key", policy_key
                    )
                    if policy_row is None:
                        continue
                    policy_before = workflow_config.policy_view(work, policy_row)
                    work.execute(
                        "DELETE FROM workflow_transition_roles"
                        " WHERE policy_key = ? AND role_key = ?",
                        (policy_key, key_s),
                    )
                    for link in policy_refs:
                        if str(link[0] or "") != policy_key:
                            continue
                        work.execute(
                            "INSERT OR IGNORE INTO workflow_transition_roles"
                            " (policy_key, transition_key, role_key) VALUES (?, ?, ?)",
                            (policy_key, str(link[1] or ""), target_s),
                        )
                    policy_revision = int(policy_before["revision"]) + 1
                    work.execute(
                        "UPDATE workflow_policies SET revision = ? WHERE policy_key = ?",
                        (policy_revision, policy_key),
                    )
                    policy_after = workflow_config.policy_view(work, policy_row)
                    policy_after["revision"] = policy_revision
                    _workflow_event(
                        work,
                        "workflow.policy_changed",
                        "workflow_policy",
                        policy_key,
                        subject=subject,
                        operation="role_renamed",
                        before=policy_before,
                        after=policy_after,
                        revision=policy_revision,
                        reason=reason_s,
                        extra={"from_role": key_s, "to_role": target_s},
                        request_id=request_id,
                        idempotency_key=idempotency_key,
                        now_ms=now,
                    )
                    policy_revisions.append(policy_key)

            migrated_issues = 0
            if issue_refs:
                for ref in issue_refs:
                    issue_id = str(ref[0] or "")
                    if mode_s == "unassign":
                        work.execute(
                            "DELETE FROM issue_roles WHERE issue_id = ? AND role_key = ?",
                            (issue_id, key_s),
                        )
                    else:
                        clash = work.execute(
                            "SELECT 1 FROM issue_roles WHERE issue_id = ? AND role_key = ?",
                            (issue_id, target_s),
                        ).fetchone()
                        if clash is not None:
                            work.execute(
                                "DELETE FROM issue_roles WHERE issue_id = ? AND role_key = ?",
                                (issue_id, key_s),
                            )
                        else:
                            work.execute(
                                "UPDATE issue_roles SET role_key = ?, source = 'migrated'"
                                " WHERE issue_id = ? AND role_key = ?",
                                (target_s, issue_id, key_s),
                            )
                    migrated_issues += 1
                    _emit(
                        work,
                        "issue.role_migrated" if mode_s == "migrate" else "issue.role_cleared",
                        "issue",
                        issue_id,
                        subject=subject,
                        project_id=str(
                            subjects.project_of_story(work, issue_id) or ""
                        ),
                        payload={
                            "role": key_s,
                            "to_role": target_s if mode_s == "migrate" else "",
                            "reason": reason_s,
                            "actor": subject.uid,
                            "config_operation": "workflow.role_deleted",
                        },
                        request_id=request_id,
                        idempotency_key=idempotency_key,
                        now_ms=now,
                    )
            if preset_count:
                work.execute(
                    "DELETE FROM workflow_role_presets WHERE role_key = ?", (key_s,)
                )
            # 0.6.0 · #419：退役角色在同一事务清理所有项目的选择明细（软删不吃 FK 级联，
            # 不显式清理就会留下悬挂选择）；每个受影响项目写一条选择变更审计。
            selection_before: list[tuple[str, dict[str, Any]]] = []
            if guard.has_table(work, "project_role_selection_items"):
                for sel_row in work.execute(
                    "SELECT DISTINCT project_id FROM project_role_selection_items"
                    " WHERE role_key = ? ORDER BY project_id",
                    (key_s,),
                ).fetchall():
                    sel_pid = str(sel_row[0] or "").strip()
                    if sel_pid:
                        selection_before.append(
                            (sel_pid, role_selection.read_selection(work, sel_pid))
                        )
                if selection_before:
                    work.execute(
                        "DELETE FROM project_role_selection_items WHERE role_key = ?",
                        (key_s,),
                    )
            removed_role_selections = len(selection_before)
            new_revision = current + 1
            work.execute(
                "UPDATE workflow_roles SET deleted_at_ms = ?, revision = ?"
                " WHERE key = ? AND revision = ?",
                (now, new_revision, key_s, current),
            )
            after = dict(before)
            after["revision"] = new_revision
            _workflow_event(
                work,
                "workflow.role_changed",
                "workflow_role",
                key_s,
                subject=subject,
                operation="delete",
                before=before,
                after=after,
                revision=new_revision,
                reason=reason_s,
                extra={
                    "mode": mode_s,
                    "migrate_to_role": target_s,
                    "migrated_issues": migrated_issues,
                    "removed_presets": preset_count,
                    "affected_policies": policy_revisions,
                    "removed_role_selections": removed_role_selections,
                    "affected_projects": [pid for pid, _ in selection_before],
                },
                request_id=request_id,
                idempotency_key=idempotency_key,
                now_ms=now,
            )
            # 0.6.0 · #419 · 每个受影响项目一条选择变更审计（before/after 角色集合）；
            # 选择头行 revision 同步 +1（内容变了 ⇒ 乐观锁要能看见）。
            for sel_pid, before_sel in selection_before:
                sel_revision = int(before_sel.get("revision") or 0) + 1
                work.execute(
                    "UPDATE project_role_selections SET revision = ?, updated_by = ?,"
                    " updated_at_ms = ? WHERE project_id = ?",
                    (sel_revision, subject.uid, now, sel_pid),
                )
                _workflow_event(
                    work,
                    "workflow.project_role_selection_changed",
                    "project_role_selection",
                    sel_pid,
                    subject=subject,
                    operation="role_deleted_cleanup",
                    before=before_sel,
                    after=role_selection.read_selection(work, sel_pid),
                    revision=sel_revision,
                    reason=reason_s,
                    project_id=sel_pid,
                    extra={"deleted_role": key_s},
                    request_id=request_id,
                    idempotency_key=idempotency_key,
                    now_ms=now,
                )
            result = CommandResult(
                True,
                "",
                200,
                {
                    "deleted": key_s,
                    "mode": mode_s,
                    "migrate_to_role": target_s,
                    "migrated_issues": migrated_issues,
                    "removed_presets": preset_count,
                    "affected_policies": policy_revisions,
                    "removed_role_selections": removed_role_selections,
                    "affected_projects": [pid for pid, _ in selection_before],
                    "revision": new_revision,
                    "changed": True,
                },
                revision=new_revision,
            )
            _idem_finish(work, credential, idem, result)
            return result
    except _Unavailable as exc:
        return _fail(CODE_INTERNAL_ERROR, str(exc))


# ── 策略：新增 / 修改 ───────────────────────────────────────────────────────


def _validate_policy_payload(
    conn: sqlite3.Connection,
    *,
    name: Any,
    initial_status: Any,
    transitions: Any,
) -> dict[str, Any]:
    """策略正文校验（fail closed）：名称 / 初始状态 / 迁移边 / 可达性。"""
    name_s = workflow_config.validate_label(name, field="name")
    initial_s = workflow_config.validate_initial_status(conn, initial_status)
    edges = workflow_config.validate_transitions(conn, transitions)
    workflow_config.validate_reachability(initial_s, edges)
    return {"name": name_s, "initial_status": initial_s, "transitions": edges}


def _write_policy_transitions(
    conn: sqlite3.Connection, policy_key: str, transitions: list[dict[str, Any]]
) -> None:
    conn.execute("DELETE FROM workflow_transition_roles WHERE policy_key = ?", (policy_key,))
    conn.execute("DELETE FROM workflow_transitions WHERE policy_key = ?", (policy_key,))
    for transition in transitions:
        conn.execute(
            "INSERT INTO workflow_transitions"
            " (policy_key, transition_key, from_status, to_status, effect,"
            " allow_any_developer, require_reason) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                policy_key,
                transition["transition_key"],
                transition["from_status"],
                transition["to_status"],
                transition["effect"],
                1 if transition["allow_any_developer"] else 0,
                1 if transition["require_reason"] else 0,
            ),
        )
        for role_key in transition["allowed_roles"]:
            conn.execute(
                "INSERT INTO workflow_transition_roles"
                " (policy_key, transition_key, role_key) VALUES (?, ?, ?)",
                (policy_key, transition["transition_key"], role_key),
            )


def create_workflow_policy(
    credential: subjects.Credential | None,
    *,
    policy_key: str,
    name: str,
    transitions: Any,
    initial_status: str = "open",
    reason: str = "",
    expected_revision: int | None = None,
    request_id: str = "",
    idempotency_key: str = "",
    conn: sqlite3.Connection | None = None,
    path: str | None = None,
    now_ms: int | None = None,
) -> CommandResult:
    """新增全局策略（201；``If-Match: rev=0``）。内置 ``default`` 不可重建。"""
    reason_s, broken_reason = _require_reason(reason)
    if broken_reason is not None:
        return broken_reason
    if expected_revision is not None and int(expected_revision) != 0:
        return _fail(
            CODE_VERSION_CONFLICT,
            f"新建策略必须用 If-Match: rev=0（收到 rev={expected_revision}）",
            current_revision=0,
        )
    try:
        key_s = workflow_config.validate_policy_key(policy_key)
        if key_s == status_policy.DEFAULT_POLICY_KEY:
            raise workflow_config.ConfigError(
                "builtin_policy_immutable",
                f"内置策略 key 保留，不可重建：{key_s}",
                policy_key=key_s,
            )
    except workflow_config.ConfigError as exc:
        return _workflow_config_fail(exc)
    body = {
        "policy_key": key_s,
        "name": name,
        "initial_status": initial_status,
        "transitions": transitions,
        "reason": reason_s,
    }
    now = _now(now_ms)
    try:
        with _transaction(conn, path=path) as work:
            broken = _precondition(work, "create_workflow_policy")
            if broken is not None:
                return broken
            subject, denied = _verify_workflow_manage(credential, work, now_ms=now)
            if denied is not None:
                return denied
            idem, early = _idem_begin(
                work, credential, "create_workflow_policy", body, idempotency_key
            )
            if early is not None:
                return early
            existing = workflow_config.record_stat(
                work, "workflow_policies", "policy_key", key_s
            )
            if existing is not None:
                return _fail(
                    CODE_VERSION_CONFLICT,
                    f"策略 key 已存在：{key_s}",
                    current_revision=_revision_of(existing),
                    reason="duplicate_key",
                    policy_key=key_s,
                )
            try:
                normalized = _validate_policy_payload(
                    work, name=name, initial_status=initial_status, transitions=transitions
                )
            except workflow_config.ConfigError as exc:
                return _workflow_config_fail(exc)
            work.execute(
                "INSERT INTO workflow_policies"
                " (policy_key, name, initial_status, builtin, revision) VALUES (?, ?, ?, 0, 1)",
                (key_s, normalized["name"], normalized["initial_status"]),
            )
            _write_policy_transitions(work, key_s, normalized["transitions"])
            after = {
                "policy_key": key_s,
                "name": normalized["name"],
                "initial_status": normalized["initial_status"],
                "builtin": False,
                "revision": 1,
                "transitions": normalized["transitions"],
            }
            _workflow_event(
                work,
                "workflow.policy_changed",
                "workflow_policy",
                key_s,
                subject=subject,
                operation="create",
                before=None,
                after=after,
                revision=1,
                reason=reason_s,
                request_id=request_id,
                idempotency_key=idempotency_key,
                now_ms=now,
            )
            result = CommandResult(
                True, "", 201, {"policy": after, "revision": 1, "changed": True}, revision=1
            )
            _idem_finish(work, credential, idem, result)
            return result
    except _Unavailable as exc:
        return _fail(CODE_INTERNAL_ERROR, str(exc))
    except sqlite3.IntegrityError as exc:
        return _fail(
            CODE_INVALID_WORKFLOW_CONFIG, f"写入被存储层拒绝：{exc}", reason="integrity_error"
        )


def clone_workflow_policy(
    credential: subjects.Credential | None,
    *,
    source_policy_key: str,
    policy_key: str,
    name: str,
    reason: str = "",
    expected_revision: int | None = None,
    request_id: str = "",
    idempotency_key: str = "",
    conn: sqlite3.Connection | None = None,
    path: str | None = None,
    now_ms: int | None = None,
) -> CommandResult:
    """克隆一份全局策略成新策略（201；``If-Match: rev=0``；源含内置 ``default``）。

    忠实拷贝源策略当前的 ``initial_status`` 与全部迁移边（``transition_key`` /
    角色矩阵逐字照抄），新行 ``builtin=0`` / ``revision=1``；不拷绑定 / Issue /
    角色预设，源策略一字不改（连源 ``revision`` 都不动）。拷贝前用同一支
    :func:`_validate_policy_payload` 复核源 —— 坏源 400，不洗成干净新行。
    """
    reason_s, broken_reason = _require_reason(reason)
    if broken_reason is not None:
        return broken_reason
    if expected_revision is not None and int(expected_revision) != 0:
        return _fail(
            CODE_VERSION_CONFLICT,
            f"克隆新建策略必须用 If-Match: rev=0（收到 rev={expected_revision}）",
            current_revision=0,
        )
    try:
        # 新 key 必须**原样**就是小写形态（不静默 lowercase 后放行同名冲突）。
        key_s = workflow_config.validate_policy_key(policy_key, enforce_lowercase=True)
        if key_s == status_policy.DEFAULT_POLICY_KEY:
            raise workflow_config.ConfigError(
                "builtin_policy_immutable",
                f"内置策略 key 保留，不可作为新策略 key：{key_s}",
                policy_key=key_s,
            )
    except workflow_config.ConfigError as exc:
        return _workflow_config_fail(exc)
    source_s = str(source_policy_key or "").strip()
    body = {
        "policy_key": key_s,
        "name": name,
        "reason": reason_s,
        "source_policy_key": source_s,
    }
    now = _now(now_ms)
    try:
        with _transaction(conn, path=path) as work:
            broken = _precondition(work, "clone_workflow_policy")
            if broken is not None:
                return broken
            subject, denied = _verify_workflow_manage(credential, work, now_ms=now)
            if denied is not None:
                return denied
            idem, early, fail = _idem_guard(
                work, credential, "clone_workflow_policy", body, idempotency_key
            )
            if early is not None:
                return early
            source_row = workflow_config.record_stat(
                work, "workflow_policies", "policy_key", source_s
            )
            if source_row is None:
                return fail(
                    _fail(
                        CODE_WORKFLOW_NOT_FOUND,
                        f"源策略不存在：{source_s}",
                        policy_key=source_s,
                    )
                )
            existing = workflow_config.record_stat(
                work, "workflow_policies", "policy_key", key_s
            )
            if existing is not None:
                return fail(
                    _fail(
                        CODE_VERSION_CONFLICT,
                        f"策略 key 已存在：{key_s}",
                        current_revision=_revision_of(existing),
                        reason="duplicate_key",
                        policy_key=key_s,
                    )
                )
            source = workflow_config.policy_view(work, source_row)
            source_revision = int(source.get("revision") or 0)
            try:
                normalized = _validate_policy_payload(
                    work,
                    name=name,
                    initial_status=source["initial_status"],
                    transitions=source["transitions"],
                )
            except workflow_config.ConfigError as exc:
                if exc.reason in ("label_required", "label_too_long"):
                    # 新 name 自己不合法（调用方给错），不是源策略的问题。
                    return fail(_workflow_config_fail(exc))
                return fail(
                    _fail(
                        CODE_INVALID_WORKFLOW_CONFIG,
                        f"源策略校验失败：{exc}",
                        reason=exc.reason,
                        source_policy_key=source_s,
                        **exc.detail,
                    )
                )
            work.execute(
                "INSERT INTO workflow_policies"
                " (policy_key, name, initial_status, builtin, revision) VALUES (?, ?, ?, 0, 1)",
                (key_s, normalized["name"], normalized["initial_status"]),
            )
            _write_policy_transitions(work, key_s, normalized["transitions"])
            after = {
                "policy_key": key_s,
                "name": normalized["name"],
                "initial_status": normalized["initial_status"],
                "builtin": False,
                "revision": 1,
                "transitions": normalized["transitions"],
            }
            _workflow_event(
                work,
                "workflow.policy_changed",
                "workflow_policy",
                key_s,
                subject=subject,
                operation="clone",
                before=None,
                after=after,
                revision=1,
                reason=reason_s,
                extra={
                    "cloned_from": source_s,
                    "cloned_from_revision": source_revision,
                },
                request_id=request_id,
                idempotency_key=idempotency_key,
                now_ms=now,
            )
            result = CommandResult(
                True,
                "",
                201,
                {
                    "policy": after,
                    "revision": 1,
                    "changed": True,
                    "cloned_from": source_s,
                    "cloned_from_revision": source_revision,
                },
                revision=1,
            )
            _idem_finish(work, credential, idem, result)
            return result
    except _Unavailable as exc:
        return _fail(CODE_INTERNAL_ERROR, str(exc))
    except sqlite3.IntegrityError as exc:
        return _fail(
            CODE_INVALID_WORKFLOW_CONFIG, f"写入被存储层拒绝：{exc}", reason="integrity_error"
        )


def update_workflow_policy(
    credential: subjects.Credential | None,
    *,
    policy_key: str,
    name: str | None = None,
    initial_status: str | None = None,
    transitions: Any = None,
    reason: str = "",
    expected_revision: int | None = None,
    request_id: str = "",
    idempotency_key: str = "",
    conn: sqlite3.Connection | None = None,
    path: str | None = None,
    now_ms: int | None = None,
) -> CommandResult:
    """改策略（name / initial_status / transitions 整表替换）。内置策略只读（400）。"""
    reason_s, broken_reason = _require_reason(reason)
    if broken_reason is not None:
        return broken_reason
    key_s = str(policy_key or "").strip().lower()
    body = {
        "policy_key": key_s,
        "name": name,
        "initial_status": initial_status,
        "transitions": transitions,
        "reason": reason_s,
    }
    now = _now(now_ms)
    try:
        with _transaction(conn, path=path) as work:
            broken = _precondition(work, "update_workflow_policy")
            if broken is not None:
                return broken
            subject, denied = _verify_workflow_manage(credential, work, now_ms=now)
            if denied is not None:
                return denied
            row = workflow_config.record_stat(work, "workflow_policies", "policy_key", key_s)
            if row is None:
                return _fail(
                    CODE_WORKFLOW_NOT_FOUND, f"策略不存在：{key_s}", policy_key=key_s
                )
            if bool(row["builtin"]) or key_s == status_policy.DEFAULT_POLICY_KEY:
                return _fail(
                    CODE_INVALID_WORKFLOW_CONFIG,
                    f"内置策略只读（不可编辑）：{key_s}",
                    reason="builtin_policy_immutable",
                    policy_key=key_s,
                )
            idem, early = _idem_begin(
                work, credential, "update_workflow_policy", body, idempotency_key
            )
            if early is not None:
                return early
            current = _revision_of(row)
            _expected, conflict = _expected_revision_or(expected_revision, current)
            if conflict is not None:
                return conflict
            before = workflow_config.policy_view(work, row)
            try:
                normalized = _validate_policy_payload(
                    work,
                    name=before["name"] if name is None else name,
                    initial_status=(
                        before["initial_status"] if initial_status is None else initial_status
                    ),
                    transitions=(
                        before["transitions"] if transitions is None else transitions
                    ),
                )
            except workflow_config.ConfigError as exc:
                return _workflow_config_fail(exc)
            if (
                normalized["name"] == before["name"]
                and normalized["initial_status"] == before["initial_status"]
                and normalized["transitions"] == before["transitions"]
            ):
                result = CommandResult(
                    True,
                    "",
                    200,
                    {"policy": before, "revision": current, "changed": False},
                    revision=current,
                )
                _idem_finish(work, credential, idem, result)
                return result
            new_revision = current + 1
            work.execute(
                "UPDATE workflow_policies SET name = ?, initial_status = ?, revision = ?"
                " WHERE policy_key = ? AND revision = ?",
                (
                    normalized["name"],
                    normalized["initial_status"],
                    new_revision,
                    key_s,
                    current,
                ),
            )
            _write_policy_transitions(work, key_s, normalized["transitions"])
            after = {
                "policy_key": key_s,
                "name": normalized["name"],
                "initial_status": normalized["initial_status"],
                "builtin": False,
                "revision": new_revision,
                "transitions": normalized["transitions"],
            }
            _workflow_event(
                work,
                "workflow.policy_changed",
                "workflow_policy",
                key_s,
                subject=subject,
                operation="update",
                before=before,
                after=after,
                revision=new_revision,
                reason=reason_s,
                request_id=request_id,
                idempotency_key=idempotency_key,
                now_ms=now,
            )
            result = CommandResult(
                True,
                "",
                200,
                {"policy": after, "revision": new_revision, "changed": True},
                revision=new_revision,
            )
            _idem_finish(work, credential, idem, result)
            return result
    except _Unavailable as exc:
        return _fail(CODE_INTERNAL_ERROR, str(exc))


# ── 角色预设 / 项目策略绑定 ─────────────────────────────────────────────────


def set_workflow_role_preset(
    credential: subjects.Credential | None,
    *,
    business_line_key: str,
    role_key: str,
    assignee_uid: str,
    reason: str = "",
    expected_revision: int | None = None,
    request_id: str = "",
    idempotency_key: str = "",
    conn: sqlite3.Connection | None = None,
    path: str | None = None,
    now_ms: int | None = None,
) -> CommandResult:
    """配 ``(business_line_key, role_key)`` 的预设人员（PUT，upsert）。

    预设人员必须是**项目成员（最低 developer）**：非成员 ⇒ 400
    ``invalid_workflow_config``（reason=``preset_member_required``），不静默留空。
    """
    reason_s, broken_reason = _require_reason(reason)
    if broken_reason is not None:
        return broken_reason
    role_s = str(role_key or "").strip().lower()
    uid_s = str(assignee_uid or "").strip()
    try:
        bl_s = workflow_config.validate_business_line_ref(
            business_line_key, allow_wildcard=False
        )
    except workflow_config.ConfigError as exc:
        return _workflow_config_fail(exc)
    if not uid_s:
        return _fail(
            CODE_INVALID_WORKFLOW_CONFIG,
            "assignee_uid 必填",
            reason="preset_member_required",
            role_key=role_s,
        )
    body = {
        "business_line_key": bl_s,
        "role_key": role_s,
        "assignee_uid": uid_s,
        "reason": reason_s,
    }
    now = _now(now_ms)
    try:
        with _transaction(conn, path=path) as work:
            broken = _precondition(work, "set_workflow_role_preset")
            if broken is not None:
                return broken
            subject, denied = _verify_workflow_manage(credential, work, now_ms=now)
            if denied is not None:
                return denied
            if not workflow_config.role_exists(work, role_s):
                return _fail(
                    CODE_WORKFLOW_NOT_FOUND,
                    f"角色不存在或已删除：{role_s}",
                    role_key=role_s,
                )
            idem, early = _idem_begin(
                work, credential, "set_workflow_role_preset", body, idempotency_key
            )
            if early is not None:
                return early
            resolution = subjects.resolve_identity(uid_s, conn=work)
            if not resolution.ok:
                return _fail(
                    CODE_INVALID_WORKFLOW_CONFIG,
                    resolution.detail or f"无法解析预设人员：{uid_s}",
                    reason="preset_member_required",
                    role_key=role_s,
                    assignee_uid=uid_s,
                )
            target_uid = resolution.uid
            member_rank = 0
            for row in work.execute(
                "SELECT role FROM project_members WHERE uid = ? AND revoked_at_ms IS NULL",
                (target_uid,),
            ).fetchall():
                member_rank = max(
                    member_rank, authz.ROLE_ORDER.get(str(row[0] or "").strip().lower(), 0)
                )
            if member_rank < authz.ROLE_ORDER["developer"]:
                return _fail(
                    CODE_INVALID_WORKFLOW_CONFIG,
                    f"预设人员必须是项目成员且至少 developer：{target_uid}",
                    reason="preset_member_required",
                    role_key=role_s,
                    assignee_uid=target_uid,
                )
            existing = work.execute(
                "SELECT business_line_key, role_key, assignee_uid, assigned_by,"
                " assigned_at_ms, revision FROM workflow_role_presets"
                " WHERE business_line_key = ? AND role_key = ?",
                (bl_s, role_s),
            ).fetchone()
            current = _revision_of(existing) if existing is not None else 0
            _expected, conflict = _expected_revision_or(expected_revision, current)
            if conflict is not None:
                return conflict
            before = workflow_config.preset_view(existing) if existing is not None else None
            if before is not None and before["assignee_uid"] == target_uid:
                result = CommandResult(
                    True,
                    "",
                    200,
                    {"role_preset": before, "revision": current, "changed": False},
                    revision=current,
                )
                _idem_finish(work, credential, idem, result)
                return result
            new_revision = current + 1
            work.execute(
                "INSERT INTO workflow_role_presets"
                " (business_line_key, role_key, assignee_uid, assigned_by, assigned_at_ms,"
                " revision) VALUES (?, ?, ?, ?, ?, ?)"
                " ON CONFLICT(business_line_key, role_key) DO UPDATE SET"
                " assignee_uid = excluded.assignee_uid,"
                " assigned_by = excluded.assigned_by,"
                " assigned_at_ms = excluded.assigned_at_ms,"
                " revision = excluded.revision",
                (bl_s, role_s, target_uid, subject.uid, now, new_revision),
            )
            after = {
                "business_line_key": bl_s,
                "role_key": role_s,
                "assignee_uid": target_uid,
                "assigned_by": subject.uid,
                "assigned_at_ms": now,
                "revision": new_revision,
            }
            _workflow_event(
                work,
                "workflow.role_preset_changed",
                "workflow_role_preset",
                f"{bl_s}:{role_s}",
                subject=subject,
                operation="upsert",
                before=before,
                after=after,
                revision=new_revision,
                reason=reason_s,
                request_id=request_id,
                idempotency_key=idempotency_key,
                now_ms=now,
            )
            result = CommandResult(
                True,
                "",
                200,
                {"role_preset": after, "revision": new_revision, "changed": True},
                revision=new_revision,
            )
            _idem_finish(work, credential, idem, result)
            return result
    except _Unavailable as exc:
        return _fail(CODE_INTERNAL_ERROR, str(exc))


def set_project_workflow_binding(
    credential: subjects.Credential | None,
    *,
    project_id: str,
    issue_type: str,
    business_line_key: str,
    policy_key: str,
    reason: str = "",
    expected_revision: int | None = None,
    request_id: str = "",
    idempotency_key: str = "",
    conn: sqlite3.Connection | None = None,
    path: str | None = None,
    now_ms: int | None = None,
) -> CommandResult:
    """项目策略绑定（PUT，upsert）：``issue_type × business_line_key → policy_key``。

    只**选择**全局策略，不复制策略正文；``issue_type`` / ``business_line_key`` 可写
    ``*``（未指定时的确定性回落）。绑定变更不追溯已有 Issue（创建时已把
    ``workflow_policy_key`` 落在 Issue 上）。
    """
    reason_s, broken_reason = _require_reason(reason)
    if broken_reason is not None:
        return broken_reason
    project_s = str(project_id or "").strip()
    if not project_s:
        return _fail(CODE_INVALID_ARGUMENT, "project_id 必填")
    try:
        type_s = workflow_config.validate_issue_type(issue_type)
        bl_s = workflow_config.validate_business_line_ref(business_line_key, allow_wildcard=True)
    except workflow_config.ConfigError as exc:
        return _workflow_config_fail(exc)
    policy_s = str(policy_key or "").strip().lower()
    if not policy_s:
        return _fail(
            CODE_INVALID_WORKFLOW_CONFIG,
            "policy_key 必填",
            reason="unknown_policy",
        )
    body = {
        "project_id": project_s,
        "issue_type": type_s,
        "business_line_key": bl_s,
        "policy_key": policy_s,
        "reason": reason_s,
    }
    now = _now(now_ms)
    try:
        with _transaction(conn, path=path) as work:
            broken = _precondition(work, "set_project_workflow_binding")
            if broken is not None:
                return broken
            subject, denied = _verify_workflow_manage(
                credential, work, now_ms=now, project_id=project_s
            )
            if denied is not None:
                return denied
            policy_row = workflow_config.record_stat(
                work, "workflow_policies", "policy_key", policy_s
            )
            if policy_row is None:
                return _fail(
                    CODE_INVALID_WORKFLOW_CONFIG,
                    f"policy_key 不存在：{policy_s}",
                    reason="unknown_policy",
                    policy_key=policy_s,
                )
            idem, early = _idem_begin(
                work, credential, "set_project_workflow_binding", body, idempotency_key
            )
            if early is not None:
                return early
            existing = workflow_config.read_binding(work, project_s, type_s, bl_s)
            current = int(existing["revision"]) if existing is not None else 0
            _expected, conflict = _expected_revision_or(expected_revision, current)
            if conflict is not None:
                return conflict
            if existing is not None and existing["policy_key"] == policy_s:
                result = CommandResult(
                    True,
                    "",
                    200,
                    {"binding": existing, "revision": current, "changed": False},
                    revision=current,
                )
                _idem_finish(work, credential, idem, result)
                return result
            new_revision = current + 1
            work.execute(
                "INSERT INTO project_workflow_bindings"
                " (project_id, issue_type, business_line_key, policy_key, bound_by,"
                " bound_at_ms, revision) VALUES (?, ?, ?, ?, ?, ?, ?)"
                " ON CONFLICT(project_id, issue_type, business_line_key) DO UPDATE SET"
                " policy_key = excluded.policy_key, bound_by = excluded.bound_by,"
                " bound_at_ms = excluded.bound_at_ms, revision = excluded.revision",
                (project_s, type_s, bl_s, policy_s, subject.uid, now, new_revision),
            )
            after = {
                "project_id": project_s,
                "issue_type": type_s,
                "business_line_key": bl_s,
                "policy_key": policy_s,
                "bound_by": subject.uid,
                "bound_at_ms": now,
                "revision": new_revision,
            }
            _workflow_event(
                work,
                "workflow.binding_changed",
                "project_workflow_binding",
                f"{project_s}:{type_s}:{bl_s}",
                subject=subject,
                operation="upsert",
                before=existing,
                after=after,
                revision=new_revision,
                reason=reason_s,
                project_id=project_s,
                request_id=request_id,
                idempotency_key=idempotency_key,
                now_ms=now,
            )
            result = CommandResult(
                True,
                "",
                200,
                {"binding": after, "revision": new_revision, "changed": True},
                revision=new_revision,
            )
            _idem_finish(work, credential, idem, result)
            return result
    except _Unavailable as exc:
        return _fail(CODE_INTERNAL_ERROR, str(exc))


# ── 项目 × 自定义角色启用选择（0.6.0 · #419）──────────────────────────────────


def set_project_role_selection(
    credential: subjects.Credential | None,
    *,
    project_id: str,
    mode: str,
    role_keys: Any = None,
    reason: str = "",
    expected_revision: int | None = None,
    request_id: str = "",
    idempotency_key: str = "",
    conn: sqlite3.Connection | None = None,
    path: str | None = None,
    now_ms: int | None = None,
) -> CommandResult:
    """项目启用哪些全局自定义 Issue 角色（``PUT /v1/projects/{id}/workflow-roles/selection``）。

    口径（#419 / 设计边界 §「#419 的设计边界」逐条对应）：

    - ``mode='all'`` = 显式恢复全量（缺头行也等价于全量，升级默认兼容）；
      ``mode='selected'`` = 只启用 ``role_keys`` 里的自定义角色（空列表 = 一个都不用）。
    - 内置角色不参与选择（传入 ⇒ 400 ``builtin_role_not_selectable``）；key 必须存在
      且未软删（否则 400 ``unknown_role``）。
    - **选择不拒绝引用者**：策略 / 预设仍可引用未选中角色（读面 ``unavailable_references``
      暴露）；但**移除一个项目内仍有未删除 Issue 在用的角色** ⇒ 409 ``role_in_use``
      （带 issue 证据），避免责任静默消失。
    - 权限：``workflow:manage``（``project_id`` 维度，最低 maintainer）；reason /
      ``If-Match`` / ``Idempotency-Key`` / 审计事件与全局配置写入同一套。
    """
    reason_s, broken_reason = _require_reason(reason)
    if broken_reason is not None:
        return broken_reason
    project_s = str(project_id or "").strip()
    if not project_s:
        return _fail(CODE_INVALID_ARGUMENT, "project_id 必填")
    mode_s = str(mode or "").strip().lower()
    if mode_s not in role_selection.SELECTION_MODES:
        return _fail(
            CODE_INVALID_WORKFLOW_CONFIG,
            "mode 只能是 all 或 selected",
            reason="invalid_selection_mode",
            mode=str(mode or ""),
        )
    raw_keys = role_keys if role_keys is not None else []
    if not isinstance(raw_keys, (list, tuple)):
        return _fail(
            CODE_INVALID_WORKFLOW_CONFIG,
            "role_keys 必须是角色 key 数组",
            reason="invalid_role_keys",
        )
    keys: list[str] = []
    for raw in raw_keys:
        try:
            key_s = workflow_config.validate_role_key(raw, field="role_keys")
        except workflow_config.ConfigError as exc:
            return _workflow_config_fail(exc)
        if key_s not in keys:
            keys.append(key_s)
    keys.sort()
    if mode_s == role_selection.MODE_ALL and keys:
        return _fail(
            CODE_INVALID_WORKFLOW_CONFIG,
            "mode=all 时不能同时给出 role_keys（恢复全量不需要列举）",
            reason="role_keys_not_allowed_with_mode_all",
            role_keys=keys,
        )
    body = {
        "project_id": project_s,
        "mode": mode_s,
        "role_keys": keys,
        "reason": reason_s,
    }
    now = _now(now_ms)
    try:
        with _transaction(conn, path=path) as work:
            broken = _precondition(work, "set_project_role_selection")
            if broken is not None:
                return broken
            subject, denied = _verify_workflow_manage(
                credential, work, now_ms=now, project_id=project_s
            )
            if denied is not None:
                return denied
            # 每个 key 必须是现存（未软删）的**自定义**角色。
            for key_s in keys:
                entry = role_selection.role_state(work, project_s, key_s)
                if entry is None:
                    return _fail(
                        CODE_INVALID_WORKFLOW_CONFIG,
                        f"角色不存在或已删除：{key_s}",
                        reason="unknown_role",
                        role_key=key_s,
                    )
                if entry["builtin"]:
                    return _fail(
                        CODE_INVALID_WORKFLOW_CONFIG,
                        f"内置角色不可选择（永远可用）：{key_s}",
                        reason="builtin_role_not_selectable",
                        role_key=key_s,
                    )
            idem, early = _idem_begin(
                work, credential, "set_project_role_selection", body, idempotency_key
            )
            if early is not None:
                return early
            before = role_selection.read_selection(work, project_s)
            current = int(before["revision"])
            _expected, conflict = _expected_revision_or(expected_revision, current)
            if conflict is not None:
                return conflict
            if before["mode"] == mode_s and list(before["role_keys"]) == keys:
                result = CommandResult(
                    True,
                    "",
                    200,
                    {"selection": before, "revision": current, "changed": False},
                    revision=current,
                )
                _idem_finish(work, credential, idem, result)
                return result
            custom_rows = [
                row for row in role_selection.role_rows(work) if not row["builtin"]
            ]
            before_available = role_selection.effective_role_keys(work, project_s)
            before_custom = {row["key"] for row in custom_rows if row["key"] in before_available}
            after_custom = (
                {row["key"] for row in custom_rows}
                if mode_s == role_selection.MODE_ALL
                else set(keys)
            )
            removed = sorted(before_custom - after_custom)
            added = sorted(after_custom - before_custom)
            if removed:
                in_use = role_selection.issue_roles_in_use(work, project_s, removed)
                if in_use:
                    return _fail(
                        CODE_ROLE_IN_USE,
                        "移除的角色在项目内仍有未删除 Issue 在使用：先迁移或取消分配"
                        "（"
                        + ", ".join(
                            f"{item['role_key']}×{item['count']}" for item in in_use
                        )
                        + "）",
                        reason="role_in_use",
                        project_id=project_s,
                        role_keys=removed,
                        in_use=in_use,
                    )
            new_revision = current + 1
            work.execute(
                "INSERT INTO project_role_selections"
                " (project_id, selection_mode, updated_by, updated_at_ms, revision)"
                " VALUES (?, ?, ?, ?, ?)"
                " ON CONFLICT(project_id) DO UPDATE SET"
                " selection_mode = excluded.selection_mode,"
                " updated_by = excluded.updated_by,"
                " updated_at_ms = excluded.updated_at_ms,"
                " revision = excluded.revision",
                (project_s, mode_s, subject.uid, now, new_revision),
            )
            work.execute(
                "DELETE FROM project_role_selection_items WHERE project_id = ?",
                (project_s,),
            )
            if mode_s == role_selection.MODE_SELECTED:
                for key_s in keys:
                    work.execute(
                        "INSERT INTO project_role_selection_items"
                        " (project_id, role_key, selected_by, selected_at_ms)"
                        " VALUES (?, ?, ?, ?)",
                        (project_s, key_s, subject.uid, now),
                    )
            after = role_selection.read_selection(work, project_s)
            _workflow_event(
                work,
                "workflow.project_role_selection_changed",
                "project_role_selection",
                project_s,
                subject=subject,
                operation="set_selection",
                before=before,
                after=after,
                revision=new_revision,
                reason=reason_s,
                project_id=project_s,
                extra={
                    "mode": mode_s,
                    "role_keys": keys,
                    "added_role_keys": added,
                    "removed_role_keys": removed,
                },
                request_id=request_id,
                idempotency_key=idempotency_key,
                now_ms=now,
            )
            result = CommandResult(
                True,
                "",
                200,
                {"selection": after, "revision": new_revision, "changed": True},
                revision=new_revision,
            )
            _idem_finish(work, credential, idem, result)
            return result
    except _Unavailable as exc:
        return _fail(CODE_INTERNAL_ERROR, str(exc))


# ── 自定义迁移入口（``effect=normal``）──────────────────────────────────────


def normal_transition(
    credential: subjects.Credential | None,
    *,
    issue_id: str,
    transition_key: str,
    reason: str = "",
    expected_revision: int | None = None,
    request_id: str = "",
    idempotency_key: str = "",
    conn: sqlite3.Connection | None = None,
    path: str | None = None,
    now_ms: int | None = None,
) -> CommandResult:
    """按稳定 ``transition_key`` 执行**自定义**迁移（``POST /v1/issues/{id}/transitions/{key}``）。

    词表里的 7 个内置 action（``start`` / ``resolve`` / …）继续走
    :func:`transition_issue`（各自的完成守卫 / Review / QA / confirm / reopen 门禁）；
    这里只接 ``effect=normal`` 的自定义迁移 —— 它们没有内置语义，因此不套任何门禁，
    但**权限**仍按策略矩阵判（``status_policy.evaluate_transition``：maintainer /
    owner 永久旁路、Issue 角色 OR 匹配、``allow_any_developer``）。
    0.6.1 · #436：终态（``done``）上的自定义迁移同样被终态守卫拒
    （``already_terminal``，409）—— 判在策略查找之前，早于任何写入。
    """
    issue_s = str(issue_id or "").strip()
    key_s = str(transition_key or "").strip()
    if not issue_s:
        return _fail(CODE_INVALID_ARGUMENT, "issue_id 必填")
    if not key_s:
        return _fail(CODE_INVALID_ARGUMENT, "transition_key 必填")
    reason_s = str(reason or "").strip()
    now = _now(now_ms)
    try:
        with _transaction(conn, path=path) as work:
            broken = _precondition(work, "normal_transition")
            if broken is not None:
                return broken
            story, outcome = _read_story_ref(work, issue_s)
            if story is None:
                return _fail(
                    CODE_STORY_NOT_FOUND,
                    f"issue={_story_not_found_text(issue_s, outcome)}",
                )
            story_s = str(story["id"] or issue_s)
            project = subjects.project_of_story(work, story_s)
            # 0.6.1 · #436：终态守卫 —— `done` 是唯一终态，任何常规迁移（含自定义
            # effect=normal 边）都不得把 Issue 移出终态（设计《工作项状态与角色》§3.2）。
            # 先于策略查找判：存量坏策略（手工改库塞进来的 from_status=done 边）也
            # 改不了答案；返回早于任何写入（无 revision / 事件 / 幂等记录残留）。
            try:
                flow_lifecycle._guard_not_terminal(story, action=key_s)
            except flow_lifecycle.LifecycleError as exc:
                return _fail(exc.code, str(exc), **exc.detail)
            try:
                transition = status_policy.transition_by_key(work, story, key_s)
            except status_policy.PolicyError as exc:
                # 策略坏配置（读侧 fail closed，0.6.1 · #436 起含终态出边）⇒ 409
                # workflow_config_invalid，不回落更宽松的默认、不写任何行。
                return _fail(exc.code, str(exc), **exc.detail)
            if transition is None or transition.effect != status_policy.EFFECT_NORMAL:
                current_status = str(story["status"] or "").strip().lower()
                available = [
                    item["action"]
                    for item in status_policy.actions_for_row(work, story)
                    if item.get("effect") == status_policy.EFFECT_NORMAL
                ]
                return _fail(
                    CODE_INVALID_ARGUMENT,
                    f"未登记的自定义迁移：{key_s!r}（当前状态 {current_status or '-'}）",
                    reason="unknown_transition",
                    actual_status=current_status,
                    allowed=list(lifecycle_vocab.ALL_ACTIONS) + available,
                )
            # 权限：先试维护者档（永久旁路），不够再按策略角色矩阵判 developer 通道。
            subject = _verify(
                credential,
                work,
                now_ms=now,
                project_id=project,
                action="task:update_status",
            )
            if not subject.verified:
                dev = _verify(
                    credential,
                    work,
                    now_ms=now,
                    project_id=project,
                    action="issue:update",
                )
                if not dev.verified:
                    return _from_subject(subject)
                decision = status_policy.evaluate_transition(
                    work,
                    story,
                    transition,
                    effective_uid=dev.uid,
                    project_role=str(authz.role_of(dev.uid, project, conn=work) or ""),
                    now_ms=now,
                )
                if not decision.allowed:
                    # 0.6.0 · #419：把判定细节里的稳定拒绝原因带出来（如
                    # reason=allowed_roles_unavailable / effective_allowed_roles /
                    # unavailable_roles）—— 策略矩阵被项目选择过滤为空时不静默降级。
                    decision_detail = dict(decision.detail or {})
                    extra: dict[str, Any] = {
                        "failed_level": subjects.LEVEL_PROJECT_AUTHORIZED,
                        "project_id": project,
                        "policy_key": transition.policy_key,
                        "transition_key": transition.transition_key,
                        "allowed_roles": list(transition.roles),
                        "allow_any_developer": transition.allow_any_developer,
                    }
                    for key in (
                        "reason",
                        "effective_allowed_roles",
                        "unavailable_roles",
                    ):
                        if key in decision_detail:
                            extra[key] = decision_detail[key]
                    return _fail(subjects.CODE_FORBIDDEN_ROLE, decision.message, **extra)
                subject = dev
            idem, early = _idem_begin(
                work,
                credential,
                "normal_transition",
                {"issue_id": story_s, "transition_key": key_s, "reason": reason_s},
                idempotency_key,
            )
            if early is not None:
                return early
            current = _revision_of(story)
            _expected, conflict = _expected_revision_or(expected_revision, current)
            if conflict is not None:
                return conflict
            current_status = str(story["status"] or "").strip().lower()
            if current_status != transition.from_status:
                return _fail(
                    flow_lifecycle.CODE_INVALID_TRANSITION,
                    f"当前状态 {current_status} 不能走迁移 {transition.transition_key}"
                    f"（要求 from_status={transition.from_status}）",
                    actual_status=current_status,
                    transition_key=transition.transition_key,
                    from_status=transition.from_status,
                    to_status=transition.to_status,
                )
            if transition.require_reason and not reason_s:
                return _fail(
                    flow_lifecycle.CODE_REASON_REQUIRED,
                    f"迁移 {transition.transition_key} 要求给出 reason",
                    transition_key=transition.transition_key,
                )
            new_revision = current + 1
            updated = work.execute(
                "UPDATE issues SET status = ?, revision = ?,"
                " updated_at = datetime('now', 'localtime')"
                " WHERE id = ? AND revision = ?",
                (transition.to_status, new_revision, story_s, current),
            )
            if int(updated.rowcount or 0) == 0:
                return _fail(
                    CODE_VERSION_CONFLICT, "Issue 在判定后被改动", current_revision=current
                )
            _emit(
                work,
                "issue.transitioned",
                "issue",
                story_s,
                subject=subject,
                project_id=project,
                before_rev=current,
                after_rev=new_revision,
                payload={
                    "from": current_status,
                    "to": transition.to_status,
                    "transition_key": transition.transition_key,
                    "effect": transition.effect,
                    "policy_key": transition.policy_key,
                    "reason": reason_s,
                    "actor": subject.uid,
                    "action": transition.transition_key,
                },
                request_id=request_id,
                idempotency_key=idempotency_key,
                now_ms=now,
            )
            result = CommandResult(
                True,
                "",
                200,
                {
                    "story_id": story_s,
                    "issue_id": story_s,
                    "status": transition.to_status,
                    "previous_status": current_status,
                    "transition_key": transition.transition_key,
                    "revision": new_revision,
                    "changed": True,
                    "action": transition.transition_key,
                },
                revision=new_revision,
            )
            _idem_finish(work, credential, idem, result)
            return result
    except _Unavailable as exc:
        return _fail(CODE_INTERNAL_ERROR, str(exc))


# ── Issue 创建：策略解析 + 角色预设自动填充 ─────────────────────────────────


def _resolve_issue_policy_key(
    conn: sqlite3.Connection, project_id: str, issue_type: str, business_line_key: str
) -> str:
    """创建 Issue 时解析策略：``issue_type × business_line_key`` 绑定 → 内置默认。"""
    try:
        return workflow_config.resolve_policy_key(
            conn, project_id, issue_type, business_line_key
        )
    except sqlite3.Error:
        return status_policy.DEFAULT_POLICY_KEY


def _apply_issue_role_presets(
    conn: sqlite3.Connection,
    issue_id: str,
    project_id: str,
    *,
    policy_key: str,
    business_line_key: str,
    explicit: dict[str, str],
    assigned_by: str,
    now_ms: int,
) -> dict[str, str]:
    """角色预设自动填充（显式优先，预设兜底）。

    填充范围：策略里出现的角色 ∪ 该业务线配了预设的角色。优先级
    ``(business_line_key, role)`` 优先于通用 ``("", role)``。预设人员已不是项目
    成员（最低 developer）时**跳过**（不把 Issue 创建打挂，也不写一个非成员）。
    返回实际写入的 ``role_key → assignee_uid``。
    """
    written: dict[str, str] = {}
    if not guard.has_table(conn, "workflow_role_presets"):
        return written
    roles: list[str] = []
    try:
        policy = status_policy.load_policy(conn, policy_key)
        roles.extend(sorted({role for t in policy.transitions for role in t.roles}))
    except status_policy.PolicyError:
        pass
    presets: dict[str, str] = {}
    for row in conn.execute(
        "SELECT role_key, business_line_key, assignee_uid FROM workflow_role_presets"
        " WHERE business_line_key IN (?, '') ORDER BY business_line_key DESC",
        (str(business_line_key or ""),),
    ).fetchall():
        role_key = str(row[0] or "").strip()
        uid = str(row[2] or "").strip()
        if role_key and uid and role_key not in presets:
            presets[role_key] = uid
    for role_key in list(presets):
        if role_key not in roles:
            roles.append(role_key)
    # 0.6.0 · #419：未选中（或业务线不适用）角色的预设**不自动填充**；
    # 显式 roles 映射已在上游校验过可用性，这里只裁预设兜底这一路。
    available = role_selection.effective_role_keys(
        conn, project_id, business_line_key=str(business_line_key or "")
    )
    explicit_keys = {str(k or "").strip().lower() for k in explicit}
    roles = [
        role_key
        for role_key in roles
        if role_key in available or role_key in explicit_keys
    ]
    for role_key in roles:
        explicit_uid = str(explicit.get(role_key) or "").strip()
        uid = explicit_uid or str(presets.get(role_key) or "").strip()
        if not uid:
            continue
        if not explicit_uid and authz.role_of(uid, project_id, conn=conn) is None:
            continue
        status_policy.set_role(
            conn,
            issue_id,
            role_key,
            uid,
            source="explicit" if explicit_uid else "preset",
            assigned_by=assigned_by,
            assigned_at_ms=now_ms,
        )
        # 双写旧列（0.6.0 · 设计 §4.3：写入路径双写角色表与旧列，直到旧列废弃）
        column = _ROLE_LEGACY_SLOT.get(role_key)
        if column:
            conn.execute(
                f"UPDATE issues SET {column} = ? WHERE id = ?",  # noqa: S608 - 列名是内部常量
                (uid, issue_id),
            )
        written[role_key] = uid
    return written


#: Issue 角色 → 旧列（写 Issue 角色时的双写映射；读面仍是 ``issue_roles`` 优先）。
_ROLE_LEGACY_SLOT: dict[str, str] = {
    status_policy.ROLE_HANDLER: "assignee",
    status_policy.ROLE_REVIEWER: "reviewer_uid",
    status_policy.ROLE_QA: "qa_uid",
    status_policy.ROLE_ISSUE_OWNER: "owner",
}


# ── 事件自动化规则配置（0.7.0 · #432 M1）───────────────────────────────────

#: 规则输入字段（创建 / 修改请求体允许的键；与 ``automation_rules.RULE_INPUT_FIELDS``
#: 同源 —— 两处各写一份就会「校验拒绝的字段 API 却允许传」）。
AUTOMATION_RULE_INPUT_FIELDS = automation_rule_model.RULE_INPUT_FIELDS


def _automation_rule_fail(exc: automation_errors.AutomationRuleError) -> CommandResult:
    """规则配置校验失败 ⇒ ``automation_rule_invalid``（400）+ 结构化 detail。

    ``details.reason`` 是稳定机读码、``details.field`` 是字段路径（§5.2 / §11.3）——
    原样从 :class:`AutomationRuleError` 带出，调用方不必解析 message。
    """
    return _fail(
        exc.code or CODE_AUTOMATION_RULE_INVALID, exc.message, **exc.to_detail()
    )


def _automation_rule_event(
    conn: sqlite3.Connection,
    action: str,
    rule_id: str,
    *,
    subject: subjects.Subject,
    operation: str,
    before: dict[str, Any] | None,
    after: dict[str, Any] | None,
    revision: int,
    project_id: str,
    extra: dict[str, Any] | None = None,
    request_id: str = "",
    idempotency_key: str = "",
    now_ms: int = 0,
) -> int | None:
    """自动化规则配置审计事件（设计 §8）：``automation.rule_*`` / ``automation_rule``。

    payload 恒含 ``operation`` / ``before`` / ``after`` / ``revision`` / ``actor``；
    操作者身份走 :func:`_emit` 的 subject / acting_as 机制（``actor_uid`` 记真实
    操作者，代理调用另带 ``effective_uid``）。
    """
    payload: dict[str, Any] = {
        "operation": operation,
        "before": before,
        "after": after,
        "revision": revision,
        "actor": subject.uid,
    }
    if extra:
        payload.update(extra)
    return _emit(
        conn,
        action,
        automation_rule_model.RESOURCE_TYPE_AUTOMATION_RULE,
        rule_id,
        subject=subject,
        project_id=project_id,
        before_rev=revision - 1 if revision > 0 else None,
        after_rev=revision,
        payload=payload,
        request_id=request_id,
        idempotency_key=idempotency_key,
        now_ms=now_ms,
    )


def _automation_rule_changed_fields(
    current: dict[str, Any], validated: automation_rule_model.ValidatedRule
) -> list[str]:
    """规则**内容**字段里哪些真的变了（``name`` / ``description`` / ``trigger`` /
    ``condition`` / ``actions``）。

    比的是**规范化序列化**（与落库同一口径）：字段顺序不同但语义相同的条件 /
    动作不算变化 ⇒ 同值 PATCH 走 ``changed=false``，不涨 revision、不写事件。
    """
    changed: list[str] = []
    if str(current.get("name") or "") != validated.name:
        changed.append("name")
    if str(current.get("description") or "") != validated.description:
        changed.append("description")
    if automation_rule_model.dumps_trigger(
        current.get("trigger") or {}
    ) != automation_rule_model.dumps_trigger(validated.trigger):
        changed.append("trigger")
    if automation_rule_model.dumps_condition(
        current.get("condition") or {}
    ) != automation_rule_model.dumps_condition(validated.condition):
        changed.append("condition")
    if automation_rule_model.dumps_actions(
        current.get("actions") or []
    ) != automation_rule_model.dumps_actions(validated.actions):
        changed.append("actions")
    return changed


def create_automation_rule(
    credential: subjects.Credential | None,
    *,
    project_id: str,
    payload: Any,
    expected_revision: int | None = None,
    request_id: str = "",
    idempotency_key: str = "",
    conn: sqlite3.Connection | None = None,
    path: str | None = None,
    now_ms: int | None = None,
) -> CommandResult:
    """创建项目级自动化规则（``POST /v1/projects/{projectId}/automation-rules``，201）。

    口径（设计 §5.1 / §5.2 / §11.3）：

    - **权限**：``workflow:manage``（最低 maintainer / owner，含持该角色的智能体，
      ``acting_as`` 与 owner 天花板原样生效；非成员 404 / developer 403）；
    - **校验**：``automation_rules.validate_rule_input``（trigger / condition / actions
      + :class:`ProjectReferenceChecker` 的 0.6 引用校验，一次跑全），失败 400
      ``automation_rule_invalid`` + ``details.reason`` / ``details.field``，**不落库**；
    - **revision**：新建即 ``revision=1``；``If-Match`` 必须是 ``rev=0``
      （给别的值 ⇒ 409 ``version_conflict``）；
    - **启用边界**：``start_after_event_id = max(domain_events.id)``（§5.1：不对创建前
      的历史事件补跑）；
    - **审计**：``automation.rule_created``（``resource_type=automation_rule``；
      payload before/after/revision/actor）；
    - **幂等**：同一 ``Idempotency-Key`` 重放直接回放首次响应，不新建第二条规则。
    """
    project_s = str(project_id or "").strip()
    if not project_s:
        return _fail(CODE_INVALID_ARGUMENT, "project_id 必填")
    if expected_revision is not None and int(expected_revision) != 0:
        return _fail(
            CODE_VERSION_CONFLICT,
            f"新建规则必须用 If-Match: rev=0（收到 rev={expected_revision}）",
            current_revision=0,
        )
    now = _now(now_ms)
    try:
        with _transaction(conn, path=path) as work:
            broken = _precondition(work, "create_automation_rule")
            if broken is not None:
                return broken
            subject, denied = _verify_workflow_manage(
                credential, work, now_ms=now, project_id=project_s
            )
            if denied is not None:
                return denied
            idem, early = _idem_begin(
                work,
                credential,
                "create_automation_rule",
                {"project_id": project_s, "payload": payload},
                idempotency_key,
            )
            if early is not None:
                return early
            try:
                validated = automation_rule_model.validate_rule_input(
                    payload,
                    checker=automation_refs.ProjectReferenceChecker(work, project_s),
                )
            except automation_errors.AutomationRuleError as exc:
                return _automation_rule_fail(exc)
            trigger_json, condition_json, actions_json = (
                automation_rule_model.dumps_rule_components(validated)
            )
            rule_id = automation_rule_model.new_rule_id()
            start_after = automation_rule_model.activate_cursor(work)
            work.execute(
                "INSERT INTO automation_rules (id, project_id, name, description, enabled,"
                " rule_revision, trigger_json, condition_json, actions_json,"
                " start_after_event_id, disabled_reason, consecutive_failures, created_by,"
                " created_at_ms, updated_by, updated_at_ms, deleted_at_ms)"
                " VALUES (?, ?, ?, ?, ?, 1, ?, ?, ?, ?, '', 0, ?, ?, ?, ?, NULL)",
                (
                    rule_id,
                    project_s,
                    validated.name,
                    validated.description,
                    1 if validated.enabled else 0,
                    trigger_json,
                    condition_json,
                    actions_json,
                    start_after,
                    subject.uid,
                    now,
                    subject.uid,
                    now,
                ),
            )
            after = automation_config.get_rule(work, project_s, rule_id) or {}
            _automation_rule_event(
                work,
                automation_rule_model.ACTION_RULE_CREATED,
                rule_id,
                subject=subject,
                operation="create",
                before=None,
                after=after,
                revision=1,
                project_id=project_s,
                extra={"start_after_event_id": start_after},
                request_id=request_id,
                idempotency_key=idempotency_key,
                now_ms=now,
            )
            result = CommandResult(
                True,
                "",
                201,
                {"rule": after, "revision": 1, "changed": True},
                revision=1,
            )
            _idem_finish(work, credential, idem, result)
            return result
    except _Unavailable as exc:
        return _fail(CODE_INTERNAL_ERROR, str(exc))
    except sqlite3.Error as exc:
        return _fail(CODE_INTERNAL_ERROR, f"规则写入被存储层拒绝：{exc}")


def update_automation_rule(
    credential: subjects.Credential | None,
    *,
    project_id: str,
    rule_id: str,
    payload: Any,
    expected_revision: int | None = None,
    request_id: str = "",
    idempotency_key: str = "",
    conn: sqlite3.Connection | None = None,
    path: str | None = None,
    now_ms: int | None = None,
) -> CommandResult:
    """修改 / 启停项目级自动化规则（``PATCH .../automation-rules/{ruleId}``）。

    - body 是 :data:`RULE_INPUT_FIELDS` 的子集（未知字段 ⇒ 400 ``unknown_field``）；
      语义是**整体重新校验**（``merge_rule_patch``：把补丁叠到当前规则上重跑
      trigger / condition / actions + 0.6 引用校验），不是局部放过；
    - **revision 乐观锁**：``If-Match: "rev=N"`` 必须等于当前 ``rule_revision``，
      否则 409 ``version_conflict``；不存在 / 已软删 ⇒ 404 ``automation_rule_not_found``；
    - **同值**（内容与 ``enabled`` 都没变）⇒ 200 ``changed=false``，不涨 revision、
      不写事件；
    - **启用（0→1）**：清空 ``disabled_reason`` / ``consecutive_failures`` 并刷新
      ``start_after_event_id = max(domain_events.id)``；**内容修改**（name / description /
      trigger / condition / actions 任一变化）也刷新边界 —— 避免改完规则追溯旧事件；
      1→0（停用）只改 ``enabled``，不动边界；
    - **审计**：内容变化写 ``automation.rule_updated``；0→1 写 ``automation.rule_enabled``；
      1→0 写 ``automation.rule_disabled``（内容与启停同时变 ⇒ 两条事件同一 revision，
      先 updated 再 enabled / disabled）。
    """
    project_s = str(project_id or "").strip()
    rule_s = str(rule_id or "").strip()
    if not project_s:
        return _fail(CODE_INVALID_ARGUMENT, "project_id 必填")
    if not rule_s:
        return _fail(CODE_INVALID_ARGUMENT, "rule_id 必填")
    now = _now(now_ms)
    try:
        with _transaction(conn, path=path) as work:
            broken = _precondition(work, "update_automation_rule")
            if broken is not None:
                return broken
            subject, denied = _verify_workflow_manage(
                credential, work, now_ms=now, project_id=project_s
            )
            if denied is not None:
                return denied
            current = automation_config.get_rule(work, project_s, rule_s)
            if current is None:
                return _fail(
                    CODE_AUTOMATION_RULE_NOT_FOUND,
                    f"自动化规则不存在或已删除：{rule_s}",
                    rule_id=rule_s,
                )
            # 幂等在版本检查**之前**：重放同一把键必须回放首次的 200，而不是被
            # 自己刚涨过的 revision 判成 409 version_conflict。
            idem, early = _idem_begin(
                work,
                credential,
                "update_automation_rule",
                {"project_id": project_s, "rule_id": rule_s, "payload": payload},
                idempotency_key,
            )
            if early is not None:
                return early
            try:
                validated = automation_rule_model.merge_rule_patch(
                    current,
                    payload,
                    checker=automation_refs.ProjectReferenceChecker(work, project_s),
                )
            except automation_errors.AutomationRuleError as exc:
                return _automation_rule_fail(exc)
            current_revision = int(current["revision"])
            _expected, conflict = _expected_revision_or(expected_revision, current_revision)
            if conflict is not None:
                return conflict
            changed_fields = _automation_rule_changed_fields(current, validated)
            enabling = automation_rule_model.is_enable_transition(
                bool(current["enabled"]), validated.enabled
            )
            disabling = bool(current["enabled"]) and not validated.enabled
            if not changed_fields and not enabling and not disabling:
                result = CommandResult(
                    True,
                    "",
                    200,
                    {"rule": current, "revision": current_revision, "changed": False},
                    revision=current_revision,
                )
                _idem_finish(work, credential, idem, result)
                return result
            new_revision = current_revision + 1
            start_after = int(current["start_after_event_id"])
            if changed_fields or enabling:
                # 内容修改或重新启用都刷新激活边界：新边界之后的事件才触发（§5.1）。
                start_after = automation_rule_model.activate_cursor(work)
            disabled_reason = str(current["disabled_reason"])
            consecutive = int(current["consecutive_failures"])
            if enabling:
                disabled_reason = ""
                consecutive = 0
            trigger_json, condition_json, actions_json = (
                automation_rule_model.dumps_rule_components(validated)
            )
            cursor = work.execute(
                "UPDATE automation_rules SET name = ?, description = ?, enabled = ?,"
                " rule_revision = ?, trigger_json = ?, condition_json = ?, actions_json = ?,"
                " start_after_event_id = ?, disabled_reason = ?, consecutive_failures = ?,"
                " updated_by = ?, updated_at_ms = ?"
                " WHERE id = ? AND project_id = ? AND rule_revision = ?"
                " AND deleted_at_ms IS NULL",
                (
                    validated.name,
                    validated.description,
                    1 if validated.enabled else 0,
                    new_revision,
                    trigger_json,
                    condition_json,
                    actions_json,
                    start_after,
                    disabled_reason,
                    consecutive,
                    subject.uid,
                    now,
                    rule_s,
                    project_s,
                    current_revision,
                ),
            )
            if int(cursor.rowcount or 0) != 1:
                return _fail(
                    CODE_VERSION_CONFLICT,
                    f"revision {current_revision} 已被其他写入推进",
                    current_revision=current_revision,
                )
            after = automation_config.get_rule(work, project_s, rule_s) or {}
            if changed_fields:
                _automation_rule_event(
                    work,
                    automation_rule_model.ACTION_RULE_UPDATED,
                    rule_s,
                    subject=subject,
                    operation="update",
                    before=current,
                    after=after,
                    revision=new_revision,
                    project_id=project_s,
                    extra={"changed_fields": changed_fields},
                    request_id=request_id,
                    idempotency_key=idempotency_key,
                    now_ms=now,
                )
            if enabling:
                _automation_rule_event(
                    work,
                    automation_rule_model.ACTION_RULE_ENABLED,
                    rule_s,
                    subject=subject,
                    operation="enable",
                    before=current,
                    after=after,
                    revision=new_revision,
                    project_id=project_s,
                    extra={
                        "changed_fields": ["enabled"],
                        "start_after_event_id": start_after,
                    },
                    request_id=request_id,
                    idempotency_key=idempotency_key,
                    now_ms=now,
                )
            elif disabling:
                _automation_rule_event(
                    work,
                    automation_rule_model.ACTION_RULE_DISABLED,
                    rule_s,
                    subject=subject,
                    operation="disable",
                    before=current,
                    after=after,
                    revision=new_revision,
                    project_id=project_s,
                    extra={"changed_fields": ["enabled"]},
                    request_id=request_id,
                    idempotency_key=idempotency_key,
                    now_ms=now,
                )
            result = CommandResult(
                True,
                "",
                200,
                {"rule": after, "revision": new_revision, "changed": True},
                revision=new_revision,
            )
            _idem_finish(work, credential, idem, result)
            return result
    except _Unavailable as exc:
        return _fail(CODE_INTERNAL_ERROR, str(exc))
    except sqlite3.Error as exc:
        return _fail(CODE_INTERNAL_ERROR, f"规则写入被存储层拒绝：{exc}")


def delete_automation_rule(
    credential: subjects.Credential | None,
    *,
    project_id: str,
    rule_id: str,
    expected_revision: int | None = None,
    request_id: str = "",
    idempotency_key: str = "",
    conn: sqlite3.Connection | None = None,
    path: str | None = None,
    now_ms: int | None = None,
) -> CommandResult:
    """软删除项目级自动化规则（``DELETE .../automation-rules/{ruleId}``）。

    - 写 ``deleted_at_ms`` + ``rule_revision + 1``（**不物理删行**）；**不碰
      ``automation_runs``** —— run 历史比规则活得久（§9.2）；
    - 不存在 / 已软删 ⇒ 404 ``automation_rule_not_found``（删除后不可恢复启用）；
    - ``If-Match`` 必须是当前 revision（否则 409 ``version_conflict``）；
    - 审计：``automation.rule_deleted``（before=删除前视图，after 带 ``deleted_at_ms``）。
    """
    project_s = str(project_id or "").strip()
    rule_s = str(rule_id or "").strip()
    if not project_s:
        return _fail(CODE_INVALID_ARGUMENT, "project_id 必填")
    if not rule_s:
        return _fail(CODE_INVALID_ARGUMENT, "rule_id 必填")
    now = _now(now_ms)
    try:
        with _transaction(conn, path=path) as work:
            broken = _precondition(work, "delete_automation_rule")
            if broken is not None:
                return broken
            subject, denied = _verify_workflow_manage(
                credential, work, now_ms=now, project_id=project_s
            )
            if denied is not None:
                return denied
            current = automation_config.get_rule(work, project_s, rule_s)
            if current is None:
                return _fail(
                    CODE_AUTOMATION_RULE_NOT_FOUND,
                    f"自动化规则不存在或已删除：{rule_s}",
                    rule_id=rule_s,
                )
            idem, early = _idem_begin(
                work,
                credential,
                "delete_automation_rule",
                {"project_id": project_s, "rule_id": rule_s},
                idempotency_key,
            )
            if early is not None:
                return early
            current_revision = int(current["revision"])
            _expected, conflict = _expected_revision_or(expected_revision, current_revision)
            if conflict is not None:
                return conflict
            new_revision = current_revision + 1
            cursor = work.execute(
                "UPDATE automation_rules SET deleted_at_ms = ?, rule_revision = ?,"
                " updated_by = ?, updated_at_ms = ?"
                " WHERE id = ? AND project_id = ? AND rule_revision = ?"
                " AND deleted_at_ms IS NULL",
                (now, new_revision, subject.uid, now, rule_s, project_s, current_revision),
            )
            if int(cursor.rowcount or 0) != 1:
                return _fail(
                    CODE_VERSION_CONFLICT,
                    f"revision {current_revision} 已被其他写入推进",
                    current_revision=current_revision,
                )
            row_after = work.execute(
                "SELECT * FROM automation_rules WHERE id = ? AND project_id = ?",
                (rule_s, project_s),
            ).fetchone()
            after = automation_rule_model.rule_from_row(row_after) if row_after else None
            _automation_rule_event(
                work,
                automation_rule_model.ACTION_RULE_DELETED,
                rule_s,
                subject=subject,
                operation="delete",
                before=current,
                after=after,
                revision=new_revision,
                project_id=project_s,
                request_id=request_id,
                idempotency_key=idempotency_key,
                now_ms=now,
            )
            result = CommandResult(
                True,
                "",
                200,
                {
                    "rule_id": rule_s,
                    "deleted_at_ms": now,
                    "revision": new_revision,
                    "changed": True,
                },
                revision=new_revision,
            )
            _idem_finish(work, credential, idem, result)
            return result
    except _Unavailable as exc:
        return _fail(CODE_INTERNAL_ERROR, str(exc))
    except sqlite3.Error as exc:
        return _fail(CODE_INTERNAL_ERROR, f"规则删除被存储层拒绝：{exc}")


# ══════════════════════════════════════════════════════════════════════════
# 0.7.1 · #260 M2 · 自定义字段：全局定义 API / 项目字段选择 API / 治理
# ══════════════════════════════════════════════════════════════════════════
#
# 真源：``docs/design/custom-fields.md`` §6（权限与写纪律）/ §7（API 面）/ §2
# （数据模型）。与 0.6 全局配置面同一套写纪律：
#
#   * 定义管理 / 项目选择都走 ``workflow:manage``（不新增权限档）；
#   * 写要求 ``Idempotency-Key`` + ``If-Match``（新建 ``rev=0``）；同值 200
#     ``changed=false`` 不涨 revision、不写事件；不符 409 ``version_conflict``；
#   * 定义写 ``field_events``（append-only；``entity_type='field'`` /
#     ``entity_id=field_id``）+ ``domain_events`` ``field.def_*``；
#     项目选择写 ``domain_events`` ``field.project_selection_changed``（**不写**
#     ``field_events``）；
#   * 失败关闭：读不出引用清单（归档前自动化规则扫描）⇒ 409，不静默放行。

#: ``POST /v1/custom-fields`` / ``PATCH /v1/custom-fields/{fieldId}`` 的 body 字段闭集。
FIELD_DEFINITION_BODY_FIELDS: tuple[str, ...] = (
    "key",
    "label",
    "description",
    "value_type",
    "applies_to",
    "required_at",
    "visibility",
    "editable_roles_json",
    "default_json",
    "validation_json",
    "enum_options",
    "reason",
    "acknowledge_all_projects",
)

#: ``PUT /v1/projects/{projectId}/fields/selection`` 的 body 字段闭集。
FIELD_SELECTION_BODY_FIELDS: tuple[str, ...] = ("mode", "field_keys", "reason")


def _fail_status(code: str, http_status: int, message: str = "", **extra: Any) -> CommandResult:
    """显式状态码的失败结果（同一个码在不同面可有不同状态：``unknown_field`` 定义面 404）。"""
    payload: dict[str, Any] = {"message": message or code}
    payload.update(extra)
    return CommandResult(False, code, int(http_status), payload)


def _field_config_fail(reason: str, message: str, **details: Any) -> CommandResult:
    """定义 / 选择校验失败 ⇒ 400 ``invalid_custom_field_config`` + ``details.reason``。"""
    return _fail(CODE_INVALID_CUSTOM_FIELD_CONFIG, message, reason=reason, **details)


def _custom_field_error_result(exc: custom_fields_core.CustomFieldError) -> CommandResult:
    """``CustomFieldError`` ⇒ 命令结果（``invalid_field_definition`` 等 M1 码原样透传）。"""
    payload = dict(exc.details or {})
    payload.setdefault("reason", str(payload.get("column") or exc.code))
    return _fail(exc.code, str(exc), **payload)


def _custom_field_of_row(row: Any) -> dict[str, Any] | None:
    if row is None:
        return None
    return custom_fields_core.definition_view(row)


def _json_text_column(
    value: Any,
    *,
    column: str,
    kind: type,
    default: str,
    reason: str,
) -> str:
    """JSON 列入参规范化（接受 JSON 串或已解析的 dict / list；``None`` / 空串 ⇒ 默认值）。"""
    if value is None:
        return default
    if isinstance(value, str):
        text = value.strip()
        if text == "":
            return default
        try:
            parsed: Any = json.loads(text)
        except ValueError as exc:
            raise custom_fields_core.CustomFieldError(
                CODE_INVALID_CUSTOM_FIELD_CONFIG,
                f"{column} must be valid JSON: {exc}",
                reason=reason,
                column=column,
            ) from exc
    elif isinstance(value, kind):
        parsed = value
    else:
        raise custom_fields_core.CustomFieldError(
            CODE_INVALID_CUSTOM_FIELD_CONFIG,
            f"{column} must be a JSON {kind.__name__}",
            reason=reason,
            column=column,
        )
    if not isinstance(parsed, kind):
        raise custom_fields_core.CustomFieldError(
            CODE_INVALID_CUSTOM_FIELD_CONFIG,
            f"{column} must be a JSON {kind.__name__}",
            reason=reason,
            column=column,
        )
    return json.dumps(parsed, ensure_ascii=False, separators=(",", ":"))


def _editable_roles_text(value: Any) -> str:
    """``editable_roles_json``：项目成员角色数组（``owner|maintainer|developer|reporter``）。"""
    text = _json_text_column(
        value,
        column="editable_roles_json",
        kind=list,
        default=custom_fields_core.DEFAULT_EDITABLE_ROLES_JSON,
        reason="invalid_editable_roles",
    )
    roles = json.loads(text)
    allowed = {"owner", "maintainer", "developer", "reporter"}
    for item in roles:
        if not isinstance(item, str) or item not in allowed:
            raise custom_fields_core.CustomFieldError(
                CODE_INVALID_CUSTOM_FIELD_CONFIG,
                f"editable_roles_json 只能包含项目成员角色：{sorted(allowed)}",
                reason="invalid_editable_roles",
                column="editable_roles_json",
                value=str(item),
            )
    # 去重 + 稳定排序（owner > maintainer > developer > reporter 的既定顺序）
    ordered = [role for role in ("owner", "maintainer", "developer", "reporter") if role in roles]
    return json.dumps(ordered, ensure_ascii=False, separators=(",", ":"))


def _validation_json_text(value: Any) -> str:
    """``validation_json``：JSON 对象；已知键做轻校验（未知键不解释、原样保留）。"""
    text = _json_text_column(
        value,
        column="validation_json",
        kind=dict,
        default="{}",
        reason="invalid_validation_json",
    )
    parsed = json.loads(text)
    if "max_length" in parsed:
        limit = parsed["max_length"]
        if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0:
            raise custom_fields_core.CustomFieldError(
                CODE_INVALID_CUSTOM_FIELD_CONFIG,
                "validation_json.max_length must be a positive integer",
                reason="invalid_validation_json",
                column="validation_json",
            )
    for name in ("min", "max"):
        if name in parsed:
            bound = parsed[name]
            if isinstance(bound, bool) or not isinstance(bound, (int, float)):
                raise custom_fields_core.CustomFieldError(
                    CODE_INVALID_CUSTOM_FIELD_CONFIG,
                    f"validation_json.{name} must be a number",
                    reason="invalid_validation_json",
                    column="validation_json",
                )
    if "pattern" in parsed:
        pattern = parsed["pattern"]
        if not isinstance(pattern, str):
            raise custom_fields_core.CustomFieldError(
                CODE_INVALID_CUSTOM_FIELD_CONFIG,
                "validation_json.pattern must be a string",
                reason="invalid_validation_json",
                column="validation_json",
            )
        try:
            re.compile(pattern)
        except re.error as exc:
            raise custom_fields_core.CustomFieldError(
                CODE_INVALID_CUSTOM_FIELD_CONFIG,
                f"validation_json.pattern is not a valid regex: {exc}",
                reason="invalid_validation_json",
                column="validation_json",
            ) from exc
    return text


def _default_json_text(value: Any) -> str:
    """``default_json``：空串 = 无默认值；否则必须是合法 JSON（类型校验在调用方）。"""
    if value is None:
        return ""
    if isinstance(value, str):
        text = value.strip()
        if text == "":
            return ""
        try:
            parsed: Any = json.loads(text)
        except ValueError as exc:
            raise custom_fields_core.CustomFieldError(
                CODE_INVALID_CUSTOM_FIELD_CONFIG,
                f"default_json must be valid JSON: {exc}",
                reason="invalid_default_value",
                column="default_json",
            ) from exc
    else:
        parsed = value
    return json.dumps(parsed, ensure_ascii=False, separators=(",", ":"))


def _assemble_field_definition(
    *,
    key: Any,
    label: Any,
    description: Any,
    value_type: Any,
    applies_to: Any,
    required_at: Any,
    visibility: Any,
    editable_roles_json: str,
    default_json: str,
    validation_json: str,
    enum_options: list[dict[str, Any]],
) -> dict[str, Any]:
    """组装并校验一个字段定义（create / update 共用；不含 DB 依赖）。"""
    value_type_s = str(value_type or "").strip()
    if value_type_s not in custom_fields_core.VALUE_TYPES:
        raise custom_fields_core.CustomFieldError(
            CODE_INVALID_CUSTOM_FIELD_CONFIG,
            f"unknown value_type: {value_type_s!r}",
            reason="invalid_value_type",
            value_type=value_type_s,
        )
    applies_s = str(applies_to or "").strip()
    if applies_s not in custom_fields_core.APPLIES_TO_VALUES:
        raise custom_fields_core.CustomFieldError(
            CODE_INVALID_CUSTOM_FIELD_CONFIG,
            f"unknown applies_to: {applies_s!r}",
            reason="invalid_applies_to",
            applies_to=applies_s,
        )
    required_s = str(required_at or "none").strip()
    if required_s not in custom_fields_core.REQUIRED_AT_VALUES:
        raise custom_fields_core.CustomFieldError(
            CODE_INVALID_CUSTOM_FIELD_CONFIG,
            f"unknown required_at: {required_s!r}",
            reason="invalid_required_at",
            required_at=required_s,
        )
    visibility_s = str(visibility or "project").strip()
    if visibility_s not in custom_fields_core.VISIBILITY_VALUES:
        raise custom_fields_core.CustomFieldError(
            CODE_INVALID_CUSTOM_FIELD_CONFIG,
            f"unknown visibility: {visibility_s!r}",
            reason="invalid_visibility",
            visibility=visibility_s,
        )
    label_s = str(label or "").strip()
    if not label_s:
        raise custom_fields_core.CustomFieldError(
            CODE_INVALID_CUSTOM_FIELD_CONFIG,
            "label 不能为空",
            reason="invalid_field_label",
        )
    probe: dict[str, Any] = {
        "key": str(key or "").strip(),
        "label": label_s,
        "description": str(description or ""),
        "value_type": value_type_s,
        "applies_to": applies_s,
        "required_at": required_s,
        "visibility": visibility_s,
        "editable_roles_json": editable_roles_json,
        "default_json": default_json,
        "validation_json": validation_json,
        "enum_json": json.dumps(enum_options, ensure_ascii=False, separators=(",", ":")),
    }
    # M1 唯一不变量入口（identity required_at / public 可见性 / enum 选项形状）
    custom_fields_core.validate_definition_invariants(probe)
    if default_json != "":
        try:
            value = json.loads(default_json)
            custom_fields_core.validate_and_encode(probe, value)
        except custom_fields_core.CustomFieldError as exc:
            raise custom_fields_core.CustomFieldError(
                CODE_INVALID_CUSTOM_FIELD_CONFIG,
                f"default 值不符合字段类型 / 校验：{exc}",
                reason="invalid_default_value",
                detail_reason=exc.code,
            ) from exc
        except ValueError as exc:
            raise custom_fields_core.CustomFieldError(
                CODE_INVALID_CUSTOM_FIELD_CONFIG,
                f"default_json 不是合法 JSON：{exc}",
                reason="invalid_default_value",
            ) from exc
    return probe


def _definition_columns(definition: dict[str, Any]) -> dict[str, Any]:
    """定义 dict ⇒ ``field_defs`` 的可写列（不含 id / created_* / archived_at_ms）。"""
    return {
        "key": str(definition["key"]),
        "label": str(definition["label"]),
        "description": str(definition.get("description") or ""),
        "value_type": str(definition["value_type"]),
        "applies_to": str(definition["applies_to"]),
        "required_at": str(definition["required_at"]),
        "default_json": str(definition.get("default_json") or ""),
        "validation_json": str(definition.get("validation_json") or "{}"),
        "enum_json": str(definition.get("enum_json") or "[]"),
        "visibility": str(definition["visibility"]),
        "editable_roles_json": str(definition["editable_roles_json"]),
    }


def _label_conflict_row(
    conn: sqlite3.Connection, label: str, *, exclude_field_id: str = ""
) -> sqlite3.Row | None:
    """活跃定义间 label 全局唯一（与库级索引同一口径：``lower(trim(label))``）。"""
    return conn.execute(
        "SELECT field_id, key FROM field_defs"
        " WHERE archived_at_ms IS NULL"
        " AND lower(trim(label)) = lower(trim(?)) AND field_id <> ?",
        (label, str(exclude_field_id or "")),
    ).fetchone()


def _label_conflict_result(
    row: sqlite3.Row, label: str, *, requested_key: str = ""
) -> CommandResult:
    """409 ``field_label_conflict``：只带冲突字段的标识，不泄露其它内容。"""
    details: dict[str, Any] = {
        "reason": "field_label_conflict",
        "label": str(label),
        "conflicting_field_id": str(row["field_id"] or ""),
        "conflicting_field_key": str(row["key"] or ""),
    }
    if requested_key:
        details["field_key"] = requested_key
    return _fail(
        CODE_FIELD_LABEL_CONFLICT,
        f"label 已被另一活跃字段占用：{label!r}（活跃 label 全局唯一，大小写 / 首尾空白视为同一个）",
        **details,
    )


def _field_event_append(
    conn: sqlite3.Connection,
    *,
    field_id: str,
    action: str,
    entity_type: str,
    entity_id: str,
    old_value_json: str = "",
    new_value_json: str = "",
    subject: subjects.Subject,
    request_id: str = "",
    now_ms: int = 0,
    source: str = "api",
) -> None:
    """``field_events`` 追加（append-only；定义事件 ``entity_type='field'``）。

    ``source``：定义 / 选择事件恒 ``api``（配置面），**值事件**按 §3.4 传
    ``manual`` / ``automation`` / ``api``（四值闭集）。
    """
    if not guard.has_table(conn, "field_events"):
        return
    conn.execute(
        "INSERT INTO field_events"
        " (field_id, entity_type, entity_id, action, old_value_json, new_value_json,"
        "  source, actor_uid, actor_kind, request_id, created_at_ms)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            field_id,
            entity_type,
            entity_id,
            action,
            old_value_json,
            new_value_json,
            str(source or "api"),
            subject.uid,
            subject.kind or "",
            request_id,
            now_ms,
        ),
    )


def _field_def_relation(conn: sqlite3.Connection, field_id: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM field_defs WHERE field_id = ?", (str(field_id or ""),)
    ).fetchone()


def _active_field_def_row(
    conn: sqlite3.Connection, field_id: str
) -> tuple[sqlite3.Row | None, CommandResult | None]:
    """读取**活跃**字段定义行：不存在 / 已归档 ⇒ ``(None, 404 失败结果)``。

    update / archive 共用的存在性守卫（同码 ``unknown_field``，定义面 404）。
    """
    row = _field_def_relation(conn, field_id)
    if row is None:
        return None, _fail_status(
            CODE_UNKNOWN_FIELD,
            404,
            f"自定义字段不存在：{field_id}",
            reason="custom_field_not_found",
            field_id=field_id,
        )
    if row["archived_at_ms"] is not None:
        return None, _fail_status(
            CODE_UNKNOWN_FIELD,
            404,
            f"自定义字段已归档：{field_id}",
            reason="field_archived",
            field_id=field_id,
            field_key=str(row["key"] or ""),
        )
    return row, None


def _field_values_rows(conn: sqlite3.Connection, field_id: str) -> list[sqlite3.Row]:
    if not guard.has_table(conn, "field_values"):
        return []
    return list(
        conn.execute(
            "SELECT entity_type, entity_id, value_json, value_text FROM field_values"
            " WHERE field_id = ? ORDER BY entity_type, entity_id",
            (str(field_id or ""),),
        ).fetchall()
    )


def _enum_label_usage(
    rows: list[sqlite3.Row], value_type: str, label: str
) -> list[str]:
    """存量值里引用了该 label 的 entity id 列表（enum 比 ``value_text``，multi_enum 比数组）。"""
    hits: list[str] = []
    for row in rows:
        if value_type == "enum":
            if str(row["value_text"] or "") == label:
                hits.append(str(row["entity_id"] or ""))
            continue
        try:
            values = json.loads(str(row["value_json"] or "[]"))
        except ValueError:
            continue
        if isinstance(values, list) and label in values:
            hits.append(str(row["entity_id"] or ""))
    return hits


def _all_projects_ack_result(
    projects: list[dict[str, str]], *, field_key: str, required_at: str
) -> CommandResult:
    return _fail(
        CODE_ALL_PROJECTS_IMPACT_REQUIRES_ACK,
        f"全局必填字段会立刻作用于 {len(projects)} 个 mode=all 项目；"
        "请显式 acknowledge_all_projects=true 后再写",
        reason="all_projects_impact_requires_ack",
        field_key=field_key,
        required_at=required_at,
        projects=projects,
    )


def _required_at_scope(definition: dict[str, Any]) -> set[str]:
    """该定义在哪些实体类型上「会产生必填影响」（identity 不进）。"""
    applies_to = str(definition.get("applies_to") or "")
    if applies_to == "issue":
        return {"issue"}
    if applies_to == "task":
        return {"task"}
    if applies_to == "both":
        return {"issue", "task"}
    return set()


def _covered_entities(applies_to: str) -> set[str]:
    if applies_to == "issue":
        return {"issue"}
    if applies_to == "task":
        return {"task"}
    if applies_to == "both":
        return {"issue", "task"}
    if applies_to == "identity":
        return {"identity"}
    return set()


# ── 全局定义：新增 ────────────────────────────────────────────────────────────


def create_custom_field(
    credential: subjects.Credential | None,
    *,
    key: str = "",
    label: str = "",
    description: str = "",
    value_type: str = "",
    applies_to: str = "issue",
    required_at: str = "none",
    visibility: str = "project",
    editable_roles_json: Any = None,
    default_json: Any = None,
    validation_json: Any = None,
    enum_options: Any = None,
    acknowledge_all_projects: bool = False,
    reason: str = "",
    expected_revision: int | None = None,
    request_id: str = "",
    idempotency_key: str = "",
    conn: sqlite3.Connection | None = None,
    path: str | None = None,
    now_ms: int | None = None,
) -> CommandResult:
    """``POST /v1/custom-fields`` —— 新增全局字段定义（201，``If-Match: rev=0``）。

    ``acknowledge_all_projects`` 必须是 JSON 布尔（缺省 ``false``；出现非布尔值 ⇒
    400 ``invalid_argument``，不把 ``"false"`` 这类字符串当真）；幂等登记在权限与
    body 形状校验之后、可变状态检查（重复 key / label / 上限 / 影响预警）之前。
    """
    reason_s, broken_reason = _require_reason(reason)
    if broken_reason is not None:
        return broken_reason
    if not isinstance(acknowledge_all_projects, bool):
        return _fail(
            CODE_INVALID_ARGUMENT,
            "acknowledge_all_projects 必须是 JSON 布尔（true / false）",
            field="acknowledge_all_projects",
            reason="acknowledge_all_projects_not_boolean",
        )
    if expected_revision is not None and int(expected_revision) != 0:
        return _fail(
            CODE_VERSION_CONFLICT,
            f"新建字段必须用 If-Match: rev=0（收到 rev={expected_revision}）",
            current_revision=0,
        )
    key_s = str(key or "").strip()
    if not custom_fields_core.is_valid_field_key(key_s):
        return _field_config_fail(
            "invalid_field_key",
            "key 形态必须是 ^[a-z][a-z0-9_]{1,39}$",
            field_key=key_s,
        )
    try:
        roles_text = _editable_roles_text(editable_roles_json)
        default_text = _default_json_text(default_json)
        validation_text = _validation_json_text(validation_json)
        options = custom_fields_core.build_enum_options(
            enum_options, value_type=str(value_type or "").strip(), existing=None
        )
        definition = _assemble_field_definition(
            key=key_s,
            label=label,
            description=description,
            value_type=value_type,
            applies_to=applies_to,
            required_at=required_at,
            visibility=visibility,
            editable_roles_json=roles_text,
            default_json=default_text,
            validation_json=validation_text,
            enum_options=options,
        )
    except custom_fields_core.CustomFieldError as exc:
        return _custom_field_error_result(exc)
    columns = _definition_columns(definition)
    body = {
        "key": key_s,
        "label": columns["label"],
        "description": columns["description"],
        "value_type": columns["value_type"],
        "applies_to": columns["applies_to"],
        "required_at": columns["required_at"],
        "visibility": columns["visibility"],
        "editable_roles_json": columns["editable_roles_json"],
        "default_json": columns["default_json"],
        "validation_json": columns["validation_json"],
        "enum_json": columns["enum_json"],
        "reason": reason_s,
    }
    now = _now(now_ms)
    try:
        with _transaction(conn, path=path) as work:
            broken = _precondition(work, "create_custom_field")
            if broken is not None:
                return broken
            subject, denied = _verify_workflow_manage(credential, work, now_ms=now)
            if denied is not None:
                return denied
            idem, early, fail = _idem_guard(
                work, credential, "create_custom_field", body, idempotency_key
            )
            if early is not None:
                return early

            duplicate = work.execute(
                "SELECT field_id, revision FROM field_defs"
                " WHERE key = ? AND archived_at_ms IS NULL",
                (key_s,),
            ).fetchone()
            if duplicate is not None:
                return fail(
                    _fail(
                        CODE_VERSION_CONFLICT,
                        f"字段 key 已存在（活跃 key 全局唯一）：{key_s}",
                        reason="duplicate_key",
                        field_key=key_s,
                        current_revision=int(duplicate["revision"] or 0),
                    )
                )
            conflict_row = _label_conflict_row(work, columns["label"])
            if conflict_row is not None:
                return fail(
                    _label_conflict_result(conflict_row, columns["label"], requested_key=key_s)
                )
            active_count = int(
                work.execute(
                    "SELECT COUNT(*) FROM field_defs WHERE archived_at_ms IS NULL"
                ).fetchone()[0]
                or 0
            )
            if active_count >= CUSTOM_FIELD_LIMIT:
                return fail(
                    _field_config_fail(
                        "field_limit_exceeded",
                        f"活跃字段定义上限 {CUSTOM_FIELD_LIMIT} 已满；先归档不用的字段",
                        limit=CUSTOM_FIELD_LIMIT,
                        active_count=active_count,
                    )
                )
            if columns["required_at"] != "none" and columns["applies_to"] != "identity":
                all_projects = field_selection.all_mode_projects(work)
                if all_projects and not acknowledge_all_projects:
                    return fail(
                        _all_projects_ack_result(
                            all_projects,
                            field_key=key_s,
                            required_at=columns["required_at"],
                        )
                    )
            field_id = custom_fields_core.new_field_id()
            try:
                work.execute(
                    "INSERT INTO field_defs"
                    " (field_id, key, label, description, value_type, applies_to,"
                    "  required_at, default_json, validation_json, enum_json, visibility,"
                    "  editable_roles_json, archived_at_ms, created_by, created_at_ms,"
                    "  updated_by, updated_at_ms, revision)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?, ?, 1)",
                    (
                        field_id,
                        key_s,
                        columns["label"],
                        columns["description"],
                        columns["value_type"],
                        columns["applies_to"],
                        columns["required_at"],
                        columns["default_json"],
                        columns["validation_json"],
                        columns["enum_json"],
                        columns["visibility"],
                        columns["editable_roles_json"],
                        subject.uid,
                        now,
                        subject.uid,
                        now,
                    ),
                )
            except sqlite3.IntegrityError as exc:
                text = str(exc)
                if "idx_field_defs_label_active" in text or "label" in text:
                    row = _label_conflict_row(work, columns["label"])
                    if row is not None:
                        return fail(
                            _label_conflict_result(
                                row, columns["label"], requested_key=key_s
                            )
                        )
                    return fail(
                        _fail(
                            CODE_FIELD_LABEL_CONFLICT,
                            f"label 已被另一活跃字段占用：{columns['label']!r}",
                            reason="field_label_conflict",
                            label=columns["label"],
                            field_key=key_s,
                        )
                    )
                return fail(
                    _fail(
                        CODE_VERSION_CONFLICT,
                        f"写入被存储层拒绝（key 可能已存在）：{exc}",
                        reason="duplicate_key",
                        field_key=key_s,
                        current_revision=0,
                    )
                )
            row_after = _field_def_relation(work, field_id)
            view = custom_fields_core.definition_view(row_after)
            snapshot = custom_fields_core.definition_snapshot(row_after)
            _field_event_append(
                work,
                field_id=field_id,
                action="def_create",
                entity_type="field",
                entity_id=field_id,
                old_value_json="",
                new_value_json=snapshot,
                subject=subject,
                request_id=request_id,
                now_ms=now,
            )
            _emit(
                work,
                "field.def_created",
                "field",
                field_id,
                subject=subject,
                after_rev=1,
                payload={
                    "operation": "create",
                    "before": None,
                    "after": view,
                    "revision": 1,
                    "reason": reason_s,
                    "actor": subject.uid,
                },
                request_id=request_id,
                idempotency_key=idempotency_key,
                now_ms=now,
            )
            result = CommandResult(
                True, "", 201, {"field": view, "revision": 1, "changed": True}, revision=1
            )
            _idem_finish(work, credential, idem, result)
            return result
    except _Unavailable as exc:
        return _fail(CODE_INTERNAL_ERROR, str(exc))


# ── 全局定义：修改 ────────────────────────────────────────────────────────────


def update_custom_field(
    credential: subjects.Credential | None,
    *,
    field_id: str = "",
    key: str | None = None,
    label: str | None = None,
    description: str | None = None,
    value_type: str | None = None,
    applies_to: str | None = None,
    required_at: str | None = None,
    visibility: str | None = None,
    editable_roles_json: Any = None,
    default_json: Any = None,
    validation_json: Any = None,
    enum_options: Any = None,
    acknowledge_all_projects: bool = False,
    reason: str = "",
    expected_revision: int | None = None,
    request_id: str = "",
    idempotency_key: str = "",
    conn: sqlite3.Connection | None = None,
    path: str | None = None,
    now_ms: int | None = None,
) -> CommandResult:
    """``PATCH /v1/custom-fields/{fieldId}`` —— 改全局字段定义（同值 200 ``changed=false``）。

    不可变 / 冲突口径（§2.1 / §6.1）：
    ``key`` 不可变（409 ``field_key_immutable``）；有值锁 ``value_type``（409
    ``field_type_locked``）；``applies_to`` 不得让已有选择 / 值失效（409
    ``field_entities_in_use``）；enum 选项删除 / 改名为已被值引用的 label ⇒ 409
    ``field_option_in_use``；``validation_json`` 使存量值非法 ⇒ 409
    ``field_value_in_use``；label 冲突 ⇒ 409 ``field_label_conflict``。
    """
    field_s = str(field_id or "").strip()
    if not field_s:
        return _fail(CODE_INVALID_ARGUMENT, "field_id 必填")
    reason_s, broken_reason = _require_reason(reason)
    if broken_reason is not None:
        return broken_reason
    if not isinstance(acknowledge_all_projects, bool):
        return _fail(
            CODE_INVALID_ARGUMENT,
            "acknowledge_all_projects 必须是 JSON 布尔（true / false）",
            field="acknowledge_all_projects",
            reason="acknowledge_all_projects_not_boolean",
        )
    body: dict[str, Any] = {
        "field_id": field_s,
        "key": key,
        "label": label,
        "description": description,
        "value_type": value_type,
        "applies_to": applies_to,
        "required_at": required_at,
        "visibility": visibility,
        "editable_roles_json": editable_roles_json,
        "default_json": default_json,
        "validation_json": validation_json,
        "enum_options": enum_options,
        "reason": reason_s,
    }
    now = _now(now_ms)
    try:
        with _transaction(conn, path=path) as work:
            broken = _precondition(work, "update_custom_field")
            if broken is not None:
                return broken
            subject, denied = _verify_workflow_manage(credential, work, now_ms=now)
            if denied is not None:
                return denied
            idem, early, fail = _idem_guard(
                work, credential, "update_custom_field", body, idempotency_key
            )
            if early is not None:
                return early

            row, missing = _active_field_def_row(work, field_s)
            if missing is not None:
                return fail(missing)
            assert row is not None  # 只有 (行, None) / (None, 失败) 两种返回
            current = custom_fields_core.definition_view(row)
            current_revision = int(current["revision"] or 0)
            _expected, conflict = _expected_revision_or(expected_revision, current_revision)
            if conflict is not None:
                return fail(conflict)

            current_key = str(current["key"])
            # key 不可变（同值允许，视为 no-op）
            if key is not None:
                requested_key = str(key or "").strip()
                if requested_key != current_key:
                    return fail(
                        _fail(
                            CODE_FIELD_KEY_IMMUTABLE,
                            f"字段 key 创建后不可变：当前 {current_key!r}，请求 {requested_key!r}",
                            reason="field_key_immutable",
                            field_key=current_key,
                            requested_key=requested_key,
                        )
                    )
            current_type = str(current["value_type"] or "")
            new_type = current_type if value_type is None else str(value_type or "").strip()
            if new_type != current_type:
                values = _field_values_rows(work, field_s)
                if values:
                    return fail(
                        _fail(
                            CODE_FIELD_TYPE_LOCKED,
                            f"字段已有 {len(values)} 条值，value_type 已锁（{current_type}）；"
                            "要改类型请新建字段并迁移取值",
                            reason="field_type_locked",
                            field_key=current_key,
                            current_value_type=current_type,
                            requested_value_type=new_type,
                            values_count=len(values),
                        )
                    )
            current_applies = str(current["applies_to"] or "")
            new_applies = current_applies if applies_to is None else str(applies_to or "").strip()
            if new_applies != current_applies:
                removed_entities = sorted(
                    _covered_entities(current_applies) - _covered_entities(new_applies)
                )
                if removed_entities:
                    evidence = _applies_to_removal_evidence(work, field_s, removed_entities)
                    if evidence is not None:
                        return fail(
                            _fail(
                                CODE_FIELD_ENTITIES_IN_USE,
                                "applies_to 修改会让已有选择或值失效："
                                + ", ".join(removed_entities),
                                reason="field_entities_in_use",
                                field_key=current_key,
                                entities=removed_entities,
                                **evidence,
                            )
                        )
            new_required = (
                str(current["required_at"] or "none")
                if required_at is None
                else str(required_at or "none").strip()
            )
            if new_applies == "identity":
                new_required = "none"
            new_visibility = (
                str(current["visibility"] or "project")
                if visibility is None
                else str(visibility or "project").strip()
            )
            if new_applies != "identity" and new_visibility == "public":
                # 从 identity 切回 issue/task 且没显式给新 visibility ⇒ 回落默认 project
                if visibility is None:
                    new_visibility = "project"
                else:
                    return fail(
                        _field_config_fail(
                            "invalid_visibility",
                            "visibility='public' 仅 identity 字段可用",
                            visibility=new_visibility,
                            applies_to=new_applies,
                        )
                    )
            new_description = (
                str(current["description"] or "")
                if description is None
                else str(description or "")
            )
            try:
                new_roles_text = (
                    str(current["editable_roles_json"])
                    if editable_roles_json is None
                    else _editable_roles_text(editable_roles_json)
                )
                new_validation_text = (
                    str(current["validation_json"] or "{}")
                    if validation_json is None
                    else _validation_json_text(validation_json)
                )
                new_default_text = (
                    str(current["default_json"] or "")
                    if default_json is None
                    else _default_json_text(default_json)
                )
                new_label = (
                    str(current["label"])
                    if label is None
                    else str(label or "").strip()
                )
                if not new_label:
                    raise custom_fields_core.CustomFieldError(
                        CODE_INVALID_CUSTOM_FIELD_CONFIG,
                        "label 不能为空",
                        reason="invalid_field_label",
                    )
                current_options = custom_fields_core.resolve_enum_options(row) if current_type in (
                    "enum",
                    "multi_enum",
                ) else []
                if enum_options is None:
                    if new_type == current_type:
                        new_options = list(current_options)
                    else:
                        new_options = []
                else:
                    new_options = custom_fields_core.build_enum_options(
                        enum_options,
                        value_type=new_type,
                        existing=current_options if new_type == current_type and current_options else None,
                    )
                definition = _assemble_field_definition(
                    key=current_key,
                    label=new_label,
                    description=new_description,
                    value_type=new_type,
                    applies_to=new_applies,
                    required_at=new_required,
                    visibility=new_visibility,
                    editable_roles_json=new_roles_text,
                    default_json=new_default_text,
                    validation_json=new_validation_text,
                    enum_options=new_options,
                )
            except custom_fields_core.CustomFieldError as exc:
                return fail(_custom_field_error_result(exc))
            columns = _definition_columns(definition)

            # enum 选项：删除 / 改名被已有值引用的 label ⇒ 409 field_option_in_use
            if new_type in ("enum", "multi_enum"):
                old_by_id = {option["id"]: option["label"] for option in current_options}
                new_by_id = {option["id"]: option["label"] for option in new_options}
                removed_labels: list[tuple[str, str, str]] = []
                for option_id, old_label in old_by_id.items():
                    if option_id not in new_by_id:
                        removed_labels.append((option_id, old_label, "removed"))
                    elif new_by_id[option_id] != old_label:
                        removed_labels.append((option_id, old_label, "renamed"))
                if removed_labels:
                    value_rows = _field_values_rows(work, field_s)
                    for option_id, old_label, change in removed_labels:
                        hits = _enum_label_usage(value_rows, new_type, old_label)
                        if hits:
                            return fail(
                                _fail(
                                    CODE_FIELD_OPTION_IN_USE,
                                    f"枚举选项 {old_label!r} 仍被 {len(hits)} 条存量值引用："
                                    f"不能{'删除' if change == 'removed' else '改名'}（可先迁移值或禁用它）",
                                    reason="field_option_in_use",
                                    field_key=current_key,
                                    option_id=option_id,
                                    option_label=old_label,
                                    change=change,
                                    count=len(hits),
                                    entity_ids=hits[: field_selection.IN_USE_EVIDENCE_LIMIT],
                                    truncated=len(hits) > field_selection.IN_USE_EVIDENCE_LIMIT,
                                )
                            )
            # validation_json 收紧不得让存量值非法 ⇒ 409 field_value_in_use
            if columns["validation_json"] != str(current["validation_json"] or "{}"):
                bad = _values_invalid_under(work, field_s, definition)
                if bad:
                    return fail(
                        _fail(
                            CODE_FIELD_VALUE_IN_USE,
                            f"validation_json 修改会让 {len(bad)} 条存量值非法，拒绝保存",
                            reason="validation_in_use",
                            field_key=current_key,
                            invalid_count=len(bad),
                            entity_ids=bad[: field_selection.IN_USE_EVIDENCE_LIMIT],
                            truncated=len(bad) > field_selection.IN_USE_EVIDENCE_LIMIT,
                        )
                    )

            # 同值 ⇒ 200 changed=false（不涨 revision、不写事件）
            same = (
                columns["label"] == current["label"]
                and columns["description"] == current["description"]
                and columns["value_type"] == current["value_type"]
                and columns["applies_to"] == current["applies_to"]
                and columns["required_at"] == current["required_at"]
                and columns["visibility"] == current["visibility"]
                and columns["editable_roles_json"] == current["editable_roles_json"]
                and columns["default_json"] == current["default_json"]
                and columns["validation_json"] == current["validation_json"]
                and columns["enum_json"] == json.dumps(
                    current_options, ensure_ascii=False, separators=(",", ":")
                )
            )
            if same:
                result = CommandResult(
                    True,
                    "",
                    200,
                    {"field": current, "revision": current_revision, "changed": False},
                    revision=current_revision,
                )
                _idem_finish(work, credential, idem, result)
                return result

            # 全局必填字段「新建 / 扩到更多实体」影响 mode=all 项目 ⇒ 需显式 ack
            before_scope = _required_at_scope(current) if current["required_at"] != "none" else set()
            after_scope = (
                _required_at_scope(columns)
                if columns["required_at"] != "none" and columns["applies_to"] != "identity"
                else set()
            )
            needs_ack = bool(after_scope) and (
                columns["required_at"] != current["required_at"]
                or bool(after_scope - before_scope)
            )
            if needs_ack:
                all_projects = field_selection.all_mode_projects(work)
                if all_projects and not acknowledge_all_projects:
                    return fail(
                        _all_projects_ack_result(
                            all_projects,
                            field_key=current_key,
                            required_at=columns["required_at"],
                        )
                    )

            conflict_row = _label_conflict_row(work, columns["label"], exclude_field_id=field_s)
            if conflict_row is not None:
                return fail(
                    _label_conflict_result(
                        conflict_row, columns["label"], requested_key=current_key
                    )
                )
            new_revision = current_revision + 1
            try:
                cursor = work.execute(
                    "UPDATE field_defs SET label = ?, description = ?, value_type = ?,"
                    " applies_to = ?, required_at = ?, default_json = ?, validation_json = ?,"
                    " enum_json = ?, visibility = ?, editable_roles_json = ?,"
                    " updated_by = ?, updated_at_ms = ?, revision = ?"
                    " WHERE field_id = ? AND revision = ? AND archived_at_ms IS NULL",
                    (
                        columns["label"],
                        columns["description"],
                        columns["value_type"],
                        columns["applies_to"],
                        columns["required_at"],
                        columns["default_json"],
                        columns["validation_json"],
                        columns["enum_json"],
                        columns["visibility"],
                        columns["editable_roles_json"],
                        subject.uid,
                        now,
                        new_revision,
                        field_s,
                        current_revision,
                    ),
                )
            except sqlite3.IntegrityError as exc:
                text = str(exc)
                if "idx_field_defs_label_active" in text or "label" in text:
                    row2 = _label_conflict_row(work, columns["label"], exclude_field_id=field_s)
                    if row2 is not None:
                        return fail(
                            _label_conflict_result(
                                row2, columns["label"], requested_key=current_key
                            )
                        )
                    return fail(
                        _fail(
                            CODE_FIELD_LABEL_CONFLICT,
                            f"label 已被另一活跃字段占用：{columns['label']!r}",
                            reason="field_label_conflict",
                            label=columns["label"],
                            field_key=current_key,
                        )
                    )
                raise
            if int(cursor.rowcount or 0) != 1:
                return fail(
                    _fail(
                        CODE_VERSION_CONFLICT,
                        f"revision {current_revision} 已被其他写入推进",
                        current_revision=current_revision,
                    )
                )
            row_after = _field_def_relation(work, field_s)
            view = custom_fields_core.definition_view(row_after)
            _field_event_append(
                work,
                field_id=field_s,
                action="def_update",
                entity_type="field",
                entity_id=field_s,
                old_value_json=custom_fields_core.definition_snapshot(row),
                new_value_json=custom_fields_core.definition_snapshot(row_after),
                subject=subject,
                request_id=request_id,
                now_ms=now,
            )
            _emit(
                work,
                "field.def_updated",
                "field",
                field_s,
                subject=subject,
                before_rev=current_revision,
                after_rev=new_revision,
                payload={
                    "operation": "update",
                    "before": current,
                    "after": view,
                    "revision": new_revision,
                    "reason": reason_s,
                    "actor": subject.uid,
                },
                request_id=request_id,
                idempotency_key=idempotency_key,
                now_ms=now,
            )
            result = CommandResult(
                True,
                "",
                200,
                {"field": view, "revision": new_revision, "changed": True},
                revision=new_revision,
            )
            _idem_finish(work, credential, idem, result)
            return result
    except _Unavailable as exc:
        return _fail(CODE_INTERNAL_ERROR, str(exc))


def _applies_to_removal_evidence(
    conn: sqlite3.Connection, field_id: str, removed_entities: list[str]
) -> dict[str, Any] | None:
    """``applies_to`` 移除的实体类型上是否还有选择 / 值（有 ⇒ 返回证据，无 ⇒ None）。"""
    values_counts: dict[str, int] = {}
    for entity in removed_entities:
        if not guard.has_table(conn, "field_values"):
            break
        row = conn.execute(
            "SELECT COUNT(*) FROM field_values WHERE field_id = ? AND entity_type = ?",
            (field_id, entity),
        ).fetchone()
        count = int(row[0] or 0) if row is not None else 0
        if count:
            values_counts[entity] = count
    selected_projects = 0
    if any(entity in ("issue", "task") for entity in removed_entities):
        if guard.has_table(conn, "project_field_selection_items"):
            row = conn.execute(
                "SELECT COUNT(DISTINCT project_id) FROM project_field_selection_items"
                " WHERE field_id = ?",
                (field_id,),
            ).fetchone()
            selected_projects = int(row[0] or 0) if row is not None else 0
    all_projects = 0
    if any(entity in ("issue", "task") for entity in removed_entities):
        all_projects = len(field_selection.all_mode_projects(conn))
    if not values_counts and not selected_projects and not all_projects:
        return None
    return {
        "values_count": values_counts,
        "selected_projects": selected_projects,
        "all_projects": all_projects,
    }


def _values_invalid_under(
    conn: sqlite3.Connection, field_id: str, definition: dict[str, Any]
) -> list[str]:
    """现有值在新定义（validation / enum / 类型）下不合法的 entity id 列表。"""
    bad: list[str] = []
    for row in _field_values_rows(conn, field_id):
        try:
            value = custom_fields_core.decode(definition, str(row["value_json"] or ""))
            custom_fields_core.validate_and_encode(definition, value, include_disabled=True)
        except custom_fields_core.CustomFieldError:
            bad.append(str(row["entity_id"] or ""))
    return bad


# ── 全局定义：归档 ────────────────────────────────────────────────────────────


def archive_custom_field(
    credential: subjects.Credential | None,
    *,
    field_id: str = "",
    reason: str = "",
    expected_revision: int | None = None,
    request_id: str = "",
    idempotency_key: str = "",
    conn: sqlite3.Connection | None = None,
    path: str | None = None,
    now_ms: int | None = None,
) -> CommandResult:
    """``POST /v1/custom-fields/{fieldId}/archive`` —— 归档全局字段（不硬删）。

    幂等登记在权限与 body 形状校验之后、可变状态检查（已归档 / revision）之前：
    首次归档成功后再用同一 ``Idempotency-Key`` 重放 ⇒ 返回首次的 200 结果（原
    ``affected_projects`` / ``revision``），不重复递增 selection revision、不新增事件。

    1. 跨**全部项目**扫描未软删 automation 规则（条件双前缀 + 动作 ``field_key``）：
       命中 ⇒ 409 ``automation_reference_conflict`` + ``details.rule_ids`` /
       ``details.project_ids``；软删规则不挡；读不出引用清单（数据库错误 / 规则
       JSON 损坏或形状非法）fail-closed ⇒ 409 同码 +
       ``reason='automation_reference_scan_failed'``；
    2. 置 ``archived_at_ms``；受影响项目 = 有该字段选择明细的项目 ∪ 所有 ``mode=all``
       项目 —— 清理明细、递增 selection revision、逐项目写
       ``field.project_selection_changed``（all 项目 ``mode='all'`` /
       ``removed=[key]``，``affected_projects`` 含它们）；
    3. 保留 ``field_values`` / ``field_events``；活跃读面不再返回；不硬删定义。
    """
    field_s = str(field_id or "").strip()
    if not field_s:
        return _fail(CODE_INVALID_ARGUMENT, "field_id 必填")
    reason_s, broken_reason = _require_reason(reason)
    if broken_reason is not None:
        return broken_reason
    body = {"field_id": field_s, "reason": reason_s}
    now = _now(now_ms)
    try:
        with _transaction(conn, path=path) as work:
            broken = _precondition(work, "archive_custom_field")
            if broken is not None:
                return broken
            subject, denied = _verify_workflow_manage(credential, work, now_ms=now)
            if denied is not None:
                return denied
            idem, early, fail = _idem_guard(
                work, credential, "archive_custom_field", body, idempotency_key
            )
            if early is not None:
                return early

            row, missing = _active_field_def_row(work, field_s)
            if missing is not None:
                return fail(missing)
            assert row is not None  # 只有 (行, None) / (None, 失败) 两种返回
            key_s = str(row["key"] or "")
            current_revision = int(row["revision"] or 0)
            _expected, conflict = _expected_revision_or(expected_revision, current_revision)
            if conflict is not None:
                return fail(conflict)
            # 跨全部项目扫描未软删 automation 规则引用（命中即 409；读失败 / 坏 JSON fail-closed）
            try:
                refs = automation_refs.find_field_rule_references(work, key_s)
            except (sqlite3.Error, automation_refs.FieldReferenceScanError) as exc:
                return fail(
                    _fail(
                        CODE_AUTOMATION_REFERENCE_CONFLICT,
                        f"自动化规则引用扫描失败，拒绝归档：{exc}",
                        reason="automation_reference_scan_failed",
                        field_key=key_s,
                    )
                )
            if refs:
                rule_ids = sorted({item["rule_id"] for item in refs})
                project_ids = sorted({item["project_id"] for item in refs if item["project_id"]})
                return fail(
                    _fail(
                        CODE_AUTOMATION_REFERENCE_CONFLICT,
                        f"字段 {key_s} 仍被 {len(rule_ids)} 条自动化规则引用：{', '.join(rule_ids)}"
                        "（先改规则再去掉引用，系统不自动改写规则）",
                        reason="automation_reference_conflict",
                        field_key=key_s,
                        rule_ids=rule_ids,
                        project_ids=project_ids,
                        references=refs,
                    )
                )
            # 先置 archived_at_ms（revision CAS）—— 之后读到的选择投影里该字段已离开活跃可选集
            new_revision = current_revision + 1
            cursor = work.execute(
                "UPDATE field_defs SET archived_at_ms = ?, updated_by = ?,"
                " updated_at_ms = ?, revision = ?"
                " WHERE field_id = ? AND revision = ? AND archived_at_ms IS NULL",
                (now, subject.uid, now, new_revision, field_s, current_revision),
            )
            if int(cursor.rowcount or 0) != 1:
                return fail(
                    _fail(
                        CODE_VERSION_CONFLICT,
                        f"revision {current_revision} 已被其他写入推进",
                        current_revision=current_revision,
                    )
                )
            row_after = _field_def_relation(work, field_s)
            view = custom_fields_core.definition_view(row_after)
            # 受影响项目 = 有该字段选择明细的项目 ∪ 所有 mode=all 项目（all 无明细，
            # 但字段从可选集消失同样改变它们的启用面 ⇒ revision 也要递增并写审计）
            affected_project_ids: set[str] = set()
            if guard.has_table(work, "project_field_selection_items"):
                project_rows = work.execute(
                    "SELECT DISTINCT project_id FROM project_field_selection_items"
                    " WHERE field_id = ? ORDER BY project_id ASC",
                    (field_s,),
                ).fetchall()
                for item in project_rows:
                    pid = str(item[0] or "")
                    if pid:
                        affected_project_ids.add(pid)
            for item in field_selection.all_mode_projects(work):
                pid = str(item.get("project_id") or "")
                if pid:
                    affected_project_ids.add(pid)
            affected: list[dict[str, Any]] = []
            for pid in sorted(affected_project_ids):
                before_sel = field_selection.read_selection(work, pid)
                work.execute(
                    "DELETE FROM project_field_selection_items"
                    " WHERE project_id = ? AND field_id = ?",
                    (pid, field_s),
                )
                new_sel_revision = int(before_sel["revision"] or 0) + 1
                work.execute(
                    "UPDATE project_field_selections SET revision = ?,"
                    " updated_by = ?, updated_at_ms = ? WHERE project_id = ?",
                    (new_sel_revision, subject.uid, now, pid),
                )
                after_sel = field_selection.read_selection(work, pid)
                _emit(
                    work,
                    "field.project_selection_changed",
                    "project",
                    pid,
                    subject=subject,
                    project_id=pid,
                    before_rev=int(before_sel["revision"] or 0),
                    after_rev=new_sel_revision,
                    payload={
                        "project_id": pid,
                        "before": before_sel,
                        "after": after_sel,
                        "revision": new_sel_revision,
                        "added": [],
                        "removed": [key_s],
                        "mode": before_sel["mode"],
                        "reason": reason_s or "field_archived",
                        "actor": subject.uid,
                        "authz_action": WORKFLOW_ACTION_MANAGE,
                    },
                    request_id=request_id,
                    idempotency_key=idempotency_key,
                    now_ms=now,
                )
                affected.append({"project_id": pid, "revision": new_sel_revision})
            _field_event_append(
                work,
                field_id=field_s,
                action="def_archive",
                entity_type="field",
                entity_id=field_s,
                old_value_json=custom_fields_core.definition_snapshot(row),
                new_value_json=custom_fields_core.definition_snapshot(row_after),
                subject=subject,
                request_id=request_id,
                now_ms=now,
            )
            _emit(
                work,
                "field.def_archived",
                "field",
                field_s,
                subject=subject,
                before_rev=current_revision,
                after_rev=new_revision,
                payload={
                    "operation": "archive",
                    "before": custom_fields_core.definition_view(row),
                    "after": view,
                    "revision": new_revision,
                    "reason": reason_s,
                    "actor": subject.uid,
                    "cleared_projects": affected,
                },
                request_id=request_id,
                idempotency_key=idempotency_key,
                now_ms=now,
            )
            result = CommandResult(
                True,
                "",
                200,
                {
                    "field": view,
                    "affected_projects": affected,
                    "revision": new_revision,
                    "changed": True,
                },
                revision=new_revision,
            )
            _idem_finish(work, credential, idem, result)
            return result
    except _Unavailable as exc:
        return _fail(CODE_INTERNAL_ERROR, str(exc))


# ── 项目字段选择 ──────────────────────────────────────────────────────────────


def set_project_field_selection(
    credential: subjects.Credential | None,
    *,
    project_id: str,
    mode: str,
    field_keys: Any = None,
    reason: str = "",
    expected_revision: int | None = None,
    request_id: str = "",
    idempotency_key: str = "",
    conn: sqlite3.Connection | None = None,
    path: str | None = None,
    now_ms: int | None = None,
) -> CommandResult:
    """``PUT /v1/projects/{projectId}/fields/selection`` —— 项目启用哪些全局字段。

    口径（§6.2 / §7.2）：

    - ``mode='all'`` = 显式全量（当前及未来匹配 ``applies_to`` 的未归档字段）；
      ``mode='selected'`` = 只启用 ``field_keys``（空数组 = 一个都不用）；
    - 权限 ``workflow:manage`` + ``project_id``（最低 maintainer / owner，含智能体）；
      非成员 404 ``project_not_found``，developer / reporter 403 ``forbidden_role``；
    - ``reason`` / ``Idempotency-Key`` / ``If-Match`` 必填；同值 200 ``changed=false``；
    - 校验（统一 400 ``invalid_custom_field_config`` + ``details.reason``）：``mode``
      非法 ``invalid_selection_mode``、``all`` 带 ``field_keys``
      ``field_keys_not_allowed_with_mode_all``、未知 / 已归档 ``unknown_field``；
      ``applies_to='identity'`` 字段 ⇒ 独立 400 ``field_not_project_selectable``；
    - 移除保护：移除（或 ``all→selected`` 未保留）的字段在本项目 Issue / Task 上仍有
      ``field_values`` ⇒ 409 ``field_in_use``（``field_key`` / ``count`` / 样例
      ``entity_ids`` / ``truncated``）；identity 值不计入；
    - 变更写 ``field.project_selection_changed``（**不写** ``field_events``），
      不自动改规则；``mode='all'`` 时响应带 ``impact.field_count``。
    """
    reason_s, broken_reason = _require_reason(reason)
    if broken_reason is not None:
        return broken_reason
    project_s = str(project_id or "").strip()
    if not project_s:
        return _fail(CODE_INVALID_ARGUMENT, "project_id 必填")
    mode_s = str(mode or "").strip().lower()
    if mode_s not in field_selection.SELECTION_MODES:
        return _field_config_fail(
            "invalid_selection_mode",
            "mode 只能是 all 或 selected",
            mode=str(mode or ""),
        )
    raw_keys = field_keys if field_keys is not None else []
    if not isinstance(raw_keys, (list, tuple)):
        return _field_config_fail("invalid_field_keys", "field_keys 必须是字段 key 数组")
    keys: list[str] = []
    for raw in raw_keys:
        if not isinstance(raw, str):
            return _field_config_fail(
                "invalid_field_keys", "field_keys 必须全部是字符串", value=str(raw)
            )
        key_s = raw.strip()
        if key_s and key_s not in keys:
            keys.append(key_s)
    keys.sort()
    if len(keys) > SELECTION_FIELD_KEYS_LIMIT:
        return _field_config_fail(
            "too_many_field_keys",
            f"field_keys 上限 {SELECTION_FIELD_KEYS_LIMIT}",
            limit=SELECTION_FIELD_KEYS_LIMIT,
            count=len(keys),
        )
    if mode_s == field_selection.MODE_ALL and keys:
        return _field_config_fail(
            "field_keys_not_allowed_with_mode_all",
            "mode=all 时不能同时给出 field_keys（恢复全量不需要列举）",
            field_keys=keys,
        )
    body = {
        "project_id": project_s,
        "mode": mode_s,
        "field_keys": keys,
        "reason": reason_s,
    }
    now = _now(now_ms)
    try:
        with _transaction(conn, path=path) as work:
            broken = _precondition(work, "set_project_field_selection")
            if broken is not None:
                return broken
            subject, denied = _verify_workflow_manage(
                credential, work, now_ms=now, project_id=project_s
            )
            if denied is not None:
                return denied
            idem, early, fail = _idem_guard(
                work, credential, "set_project_field_selection", body, idempotency_key
            )
            if early is not None:
                return early

            for key_s in keys:
                row = field_selection.active_field_by_key(work, key_s)
                if row is None:
                    return fail(
                        _field_config_fail(
                            "unknown_field",
                            f"字段不存在或已归档：{key_s}",
                            field_key=key_s,
                        )
                    )
                if str(row["applies_to"] or "") == "identity":
                    return fail(
                        _fail(
                            CODE_FIELD_NOT_PROJECT_SELECTABLE,
                            f"identity 字段不可被项目选择：{key_s}",
                            reason="field_not_project_selectable",
                            field_key=key_s,
                        )
                    )
            before = field_selection.read_selection(work, project_s)
            current = int(before["revision"])
            _expected, conflict = _expected_revision_or(expected_revision, current)
            if conflict is not None:
                return fail(conflict)
            active_keys = [
                str(row["key"] or "")
                for row in field_selection.field_def_rows(
                    work, applies_to=list(field_selection.SELECTABLE_APPLIES_TO)
                )
            ]
            before_keys = set(active_keys) if before["mode"] == field_selection.MODE_ALL else set(
                before["field_keys"]
            )
            same = before["mode"] == mode_s and (
                mode_s == field_selection.MODE_ALL or list(before["field_keys"]) == keys
            )
            if same:
                result = CommandResult(
                    True,
                    "",
                    200,
                    {
                        "selection": before,
                        "revision": current,
                        "changed": False,
                        "impact": {
                            "field_count": len(active_keys) if mode_s == field_selection.MODE_ALL else len(keys)
                        },
                    },
                    revision=current,
                )
                _idem_finish(work, credential, idem, result)
                return result
            after_keys = (
                set(active_keys)
                if mode_s == field_selection.MODE_ALL
                else set(keys)
            )
            added = sorted(after_keys - before_keys)
            removed = sorted(before_keys - after_keys)
            if removed:
                in_use = field_selection.fields_in_use(work, project_s, removed)
                if in_use:
                    first = in_use[0]
                    return fail(
                        _fail(
                            CODE_FIELD_IN_USE,
                            f"移除的字段在本项目 Issue / Task 上仍有值：{first['field_key']}×{first['count']}"
                            "（先清除值或归档字段）",
                            reason="field_in_use",
                            field_key=first["field_key"],
                            count=first["count"],
                            entity_ids=first["entity_ids"],
                            truncated=first["truncated"],
                            in_use=in_use,
                        )
                    )
            new_revision = current + 1
            work.execute(
                "INSERT INTO project_field_selections"
                " (project_id, selection_mode, updated_by, updated_at_ms, revision)"
                " VALUES (?, ?, ?, ?, ?)"
                " ON CONFLICT(project_id) DO UPDATE SET"
                " selection_mode = excluded.selection_mode,"
                " updated_by = excluded.updated_by,"
                " updated_at_ms = excluded.updated_at_ms,"
                " revision = excluded.revision",
                (project_s, mode_s, subject.uid, now, new_revision),
            )
            work.execute(
                "DELETE FROM project_field_selection_items WHERE project_id = ?",
                (project_s,),
            )
            if mode_s == field_selection.MODE_SELECTED:
                for key_s in keys:
                    row = work.execute(
                        "SELECT field_id FROM field_defs WHERE key = ? AND archived_at_ms IS NULL",
                        (key_s,),
                    ).fetchone()
                    if row is None:
                        continue
                    work.execute(
                        "INSERT INTO project_field_selection_items"
                        " (project_id, field_id, selected_by, selected_at_ms)"
                        " VALUES (?, ?, ?, ?)",
                        (project_s, str(row[0]), subject.uid, now),
                    )
            after = field_selection.read_selection(work, project_s)
            _emit(
                work,
                "field.project_selection_changed",
                "project",
                project_s,
                subject=subject,
                project_id=project_s,
                before_rev=current,
                after_rev=new_revision,
                payload={
                    "project_id": project_s,
                    "before": before,
                    "after": after,
                    "revision": new_revision,
                    "added": added,
                    "removed": removed,
                    "mode": mode_s,
                    "reason": reason_s,
                    "actor": subject.uid,
                    "authz_action": WORKFLOW_ACTION_MANAGE,
                },
                request_id=request_id,
                idempotency_key=idempotency_key,
                now_ms=now,
            )
            result = CommandResult(
                True,
                "",
                200,
                {
                    "selection": after,
                    "revision": new_revision,
                    "changed": True,
                    "impact": {
                        "field_count": len(active_keys)
                        if mode_s == field_selection.MODE_ALL
                        else len(keys)
                    },
                },
                revision=new_revision,
            )
            _idem_finish(work, credential, idem, result)
            return result
    except _Unavailable as exc:
        return _fail(CODE_INTERNAL_ERROR, str(exc))


#: 值落点实体类型闭集（值层 + 值事件；``identity`` 属 M6 / #442，不在本卡）。
_VALUE_ENTITY_TYPES: tuple[str, ...] = ("issue", "task")


def _field_value_fail(
    code: str,
    http_status: int,
    message: str,
    *,
    reason: str = "",
    field_key: str = "",
    **extra: Any,
) -> CommandResult:
    """自定义字段值面的失败结果（同一码在不同面可有不同细节）。"""
    details: dict[str, Any] = {}
    if reason:
        details["reason"] = reason
    if field_key:
        details["field_key"] = field_key
    details.update(extra)
    return _fail_status(code, http_status, message, **details)


def _value_entity_ref(
    conn: sqlite3.Connection, entity_type: str, entity_id: str
) -> tuple[dict[str, Any] | None, CommandResult | None]:
    """读值落点实体（Issue / Task）：``{entity_type, id, project_id, owner, assignee}``。

    不存在 / 已软删 ⇒ 404（Issue ``story_not_found``、Task ``task_not_found``）；
    与读面同一口径（软删 ≡ 不存在）。
    """
    ref = str(entity_id or "").strip()
    if entity_type == "issue":
        if not ref:
            return None, _fail(CODE_INVALID_ARGUMENT, "issue_id 必填")
        row, outcome = flow_db.resolve_issue_ref(conn, ref, alive_only=True)
        if row is None:
            return None, _fail(
                CODE_STORY_NOT_FOUND, f"issue={_story_not_found_text(ref, outcome)}"
            )
        columns = set(row.keys())
        project_id = str(row["project_id"] or "") if "project_id" in columns else ""
        if not project_id:
            project_id = subjects.project_of_story(conn, str(row["id"]))
        return (
            {
                "entity_type": "issue",
                "id": str(row["id"]),
                "project_id": project_id,
                "owner": str(row["owner"] or "") if "owner" in columns else "",
                "assignee": str(row["assignee"] or "") if "assignee" in columns else "",
            },
            None,
        )
    if entity_type == "task":
        if not ref:
            return None, _fail(CODE_INVALID_ARGUMENT, "task_id 必填")
        row = _read_task(conn, ref)
        if row is None:
            return None, _fail(
                CODE_TASK_NOT_FOUND,
                f"task={ref} (no task matches this internal id or task_key)",
            )
        columns = set(row.keys())
        project_id = str(row["project_id"] or "") if "project_id" in columns else ""
        if not project_id:
            issue_id = str(row["issue_id"] or "") if "issue_id" in columns else ""
            project_id = subjects.project_of_story(conn, issue_id) if issue_id else ""
        return (
            {
                "entity_type": "task",
                "id": str(row["id"]),
                "project_id": project_id,
                "owner": "",
                "assignee": str(row["assignee"] or "") if "assignee" in columns else "",
            },
            None,
        )
    return None, _fail(
        CODE_INVALID_ARGUMENT, f"unsupported entity_type: {entity_type!r}"
    )


def _entity_owns(entity: dict[str, Any], uid: str) -> bool:
    """主体对实体有没有「责任关系」（§6.3 的 own/assignee 通道）。

    Issue：``owner`` / ``assignee``；Task：``assignee``（不含 Issue 经办人 —— 设计
    §6.3 对 Task 只列了 Task assignee）。
    """
    actor = str(uid or "").strip()
    if not actor:
        return False
    if entity.get("entity_type") == "issue":
        return actor in (
            str(entity.get("owner") or "").strip(),
            str(entity.get("assignee") or "").strip(),
        )
    return actor == str(entity.get("assignee") or "").strip()


def _resolve_value_fields(
    conn: sqlite3.Connection,
    *,
    entity: dict[str, Any],
    project_role: str,
    keys: list[str],
) -> tuple[list[tuple[str, sqlite3.Row]], CommandResult | None]:
    """把 ``key`` 列表解析成可用字段定义行（顺序同入参；任一不可用 ⇒ 整笔失败）。"""
    resolved: list[tuple[str, sqlite3.Row]] = []
    for key in keys:
        row, reason = field_values.usable_field(
            conn,
            project_id=str(entity.get("project_id") or ""),
            entity_type=str(entity.get("entity_type") or ""),
            project_role=project_role,
            key=key,
        )
        if row is None:
            if reason == "unknown_field":
                # 不存在 **或** 对调用者不可见（``visibility=managers``）：响应同形。
                return [], _field_value_fail(
                    CODE_UNKNOWN_FIELD,
                    400,
                    f"未知字段：{key}",
                    reason="unknown_field",
                    field_key=key,
                )
            return [], _field_value_fail(
                CODE_FIELD_NOT_SELECTED_IN_PROJECT,
                400,
                f"字段在本项目不可用：{key}（{reason}）",
                reason=reason,
                field_key=key,
            )
        resolved.append((key, row))
    return resolved, None


def _encode_field_value(
    field_def: sqlite3.Row, value: Any
) -> tuple[str, int | float | None, str | None, CommandResult | None]:
    """``validate_and_encode`` 唯一入口 ⇒ ``(value_json, value_num, value_text, error)``。"""
    try:
        value_json, value_num, value_text = custom_fields_core.validate_and_encode(
            field_def, value
        )
    except custom_fields_core.CustomFieldError as exc:
        payload = dict(exc.details or {})
        payload.setdefault("field_key", str(field_def["key"] or ""))
        return "", None, None, _fail_status(exc.code, 400, str(exc), **payload)
    return value_json, value_num, value_text, None


def _store_field_values(
    conn: sqlite3.Connection,
    *,
    subject: subjects.Subject,
    entity: dict[str, Any],
    items: list[tuple[str, sqlite3.Row, Any]],
    source: str,
    now: int,
    request_id: str,
    idempotency_key: str,
) -> tuple[dict[str, dict[str, Any]], bool, CommandResult | None]:
    """逐字段写值 + 值事件 + 领域事件（同一事务）。

    返回 ``(fields, changed, error)``：``fields`` 是 ``{key: {"value", "revision",
    "changed"}}``；同值写入按无变化处理（不涨 revision、不写任何事件）。

    🔴 **批量原子性**：先把**整批** ``validate_and_encode`` 跑完（纯计算、不碰库），
    任一 key 失败立即返回 —— 调用方拿到 ``error`` 走 ``fail(...)`` 正常退出
    ``with _transaction`` ⇒ 会被 COMMIT，所以**不能**依赖回滚，只能靠「校验全部
    通过之后才进写库循环」来保证失败的那一批**一行都不落**（旧实现在循环里逐 key
    编码+写，第 1 个 key 合法、第 2 个 key 类型错时会留下第 1 个 key 的值 / revision /
    事件）。
    """
    entity_type = str(entity["entity_type"])
    entity_id = str(entity["id"])
    project_id = str(entity.get("project_id") or "")
    action_name = _FIELD_VALUE_EVENT_ACTIONS.get(entity_type) or f"{entity_type}.custom_field_changed"
    out: dict[str, dict[str, Any]] = {}
    changed_any = False
    ordered = sorted(items, key=lambda item: item[0])
    encoded: list[tuple[str, sqlite3.Row, str, int | float | None, str | None]] = []
    for key, field_def, raw_value in ordered:
        value_json, value_num, value_text, err = _encode_field_value(field_def, raw_value)
        if err is not None:
            return {}, False, err
        encoded.append((key, field_def, value_json, value_num, value_text))
    for key, field_def, value_json, value_num, value_text in encoded:
        field_id = str(field_def["field_id"])
        old_row = conn.execute(
            "SELECT value_json, revision FROM field_values"
            " WHERE field_id = ? AND entity_type = ? AND entity_id = ?",
            (field_id, entity_type, entity_id),
        ).fetchone()
        old_json = str(old_row["value_json"] or "") if old_row is not None else ""
        old_revision = int(old_row["revision"] or 0) if old_row is not None else 0
        if old_row is not None and old_json == value_json:
            out[key] = {
                "value": _safe_decode(field_def, value_json),
                "revision": old_revision,
                "changed": False,
            }
            continue
        new_revision = old_revision + 1
        if old_row is None:
            conn.execute(
                "INSERT INTO field_values"
                " (field_id, entity_type, entity_id, value_json, value_num, value_text,"
                "  source, revision, updated_by, updated_at_ms)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    field_id,
                    entity_type,
                    entity_id,
                    value_json,
                    value_num,
                    value_text,
                    source,
                    new_revision,
                    subject.uid,
                    now,
                ),
            )
        else:
            conn.execute(
                "UPDATE field_values SET value_json = ?, value_num = ?, value_text = ?,"
                " source = ?, revision = ?, updated_by = ?, updated_at_ms = ?"
                " WHERE field_id = ? AND entity_type = ? AND entity_id = ?",
                (
                    value_json,
                    value_num,
                    value_text,
                    source,
                    new_revision,
                    subject.uid,
                    now,
                    field_id,
                    entity_type,
                    entity_id,
                ),
            )
        _field_event_append(
            conn,
            field_id=field_id,
            action="set",
            entity_type=entity_type,
            entity_id=entity_id,
            old_value_json=old_json,
            new_value_json=value_json,
            subject=subject,
            request_id=request_id,
            now_ms=now,
            source=source,
        )
        old_value = _safe_decode(field_def, old_json) if old_json else None
        new_value = _safe_decode(field_def, value_json)
        _emit(
            conn,
            action_name,
            entity_type,
            entity_id,
            subject=subject,
            project_id=project_id,
            payload={
                "field_id": field_id,
                "field_key": key,
                "value_type": str(field_def["value_type"] or ""),
                "old_value": old_value,
                "new_value": new_value,
                "value_revision": new_revision,
                "cleared": False,
                "source": source,
                "request_id": request_id,
            },
            request_id=request_id,
            idempotency_key=idempotency_key,
            now_ms=now,
        )
        out[key] = {"value": new_value, "revision": new_revision, "changed": True}
        changed_any = True
    return out, changed_any, None


def _safe_decode(field_def: Any, value_json: str) -> Any:
    """解码已落库的值（形状校验；坏值 ⇒ ``None``，不让写面因回显失败 500）。"""
    if not value_json:
        return None
    try:
        return custom_fields_core.decode(field_def, value_json)
    except custom_fields_core.CustomFieldError:
        return None
    except Exception:  # pragma: no cover - 防御
        return None


def _missing_required_keys(
    conn: sqlite3.Connection,
    *,
    entity_type: str,
    entity_id: str,
    project_id: str,
    effect: str,
) -> list[str]:
    """本项目已选、``required_at == effect`` 且该实体**没有值**的字段 key（升序）。

    判据在 :func:`shepherd.flow.field_values.missing_required`（值服务唯一入口）；
    这里保留薄封装只是为了贴住历史调用点。
    """
    return field_values.missing_required(
        conn,
        entity_type=entity_type,
        entity_id=entity_id,
        project_id=project_id,
        effect=effect,
    )


def _required_fields_guard(
    conn: sqlite3.Connection,
    *,
    entity_type: str,
    entity_id: str,
    project_id: str,
    effect: str,
) -> CommandResult | None:
    """``required_at`` 守卫（§5）：只对**已选**字段、只对 ``create|start|resolve|confirm``。

    历史数据不追溯：只在对应的创建 / 迁移入口调用，读路径不做懒校验。
    """
    if not field_values.tables_present(conn) or not project_id:
        return None
    missing = _missing_required_keys(
        conn,
        entity_type=entity_type,
        entity_id=entity_id,
        project_id=project_id,
        effect=effect,
    )
    if not missing:
        return None
    return _field_value_fail(
        CODE_FIELD_REQUIRED,
        400,
        f"必填自定义字段未填：{', '.join(missing)}",
        reason="field_required",
        effect=effect,
        entity_type=entity_type,
        missing_fields=missing,
    )


def _normalize_value_batch(
    values: Any, expected_revisions: Any = None
) -> tuple[dict[str, Any] | None, dict[str, int], CommandResult | None]:
    """``PATCH .../fields`` 的 body 形状校验（先于一切可变状态检查）。"""
    if not isinstance(values, dict):
        return None, {}, _fail(
            CODE_INVALID_ARGUMENT, "values 必须是对象（{field_key: value}）", field="values"
        )
    if not values:
        return None, {}, _fail(
            CODE_INVALID_ARGUMENT, "values 不能为空", field="values", reason="values_required"
        )
    cleaned: dict[str, Any] = {}
    for key, value in values.items():
        key_s = str(key or "").strip()
        if not key_s:
            return None, {}, _fail(CODE_INVALID_ARGUMENT, "values 的 key 不能为空", field="values")
        if value is None:
            # ``value=null`` 不在 PATCH 中清除（清除走 ``DELETE .../fields/{key}``）。
            return None, {}, _field_value_fail(
                CODE_FIELD_VALUE_NOT_ALLOWED,
                400,
                f"PATCH 不能用 null 清除字段：{key_s}（用 DELETE .../fields/{{key}}）",
                reason="null_value",
                field_key=key_s,
            )
        cleaned[key_s] = value
    if len(cleaned) > field_values.VALUE_BATCH_LIMIT:
        return None, {}, _fail(
            CODE_INVALID_ARGUMENT,
            f"单次批量写字段上限 {field_values.VALUE_BATCH_LIMIT}",
            field="values",
            reason="too_many_values",
            limit=field_values.VALUE_BATCH_LIMIT,
            count=len(cleaned),
        )
    expected: dict[str, int] = {}
    if expected_revisions is not None:
        if not isinstance(expected_revisions, dict):
            return None, {}, _fail(
                CODE_INVALID_ARGUMENT,
                "expected_revisions 必须是对象（{field_key: revision}）",
                field="expected_revisions",
            )
        for key, raw in expected_revisions.items():
            key_s = str(key or "").strip()
            if key_s not in cleaned:
                return None, {}, _fail(
                    CODE_INVALID_ARGUMENT,
                    f"expected_revisions 的 key 不在 values 内：{key_s}",
                    field="expected_revisions",
                    reason="expected_revisions_key_not_in_values",
                    field_key=key_s,
                )
            if isinstance(raw, bool) or not isinstance(raw, int) or raw < 0:
                return None, {}, _fail(
                    CODE_INVALID_ARGUMENT,
                    "expected_revisions 的值必须是非负整数",
                    field="expected_revisions",
                    reason="invalid_expected_revision",
                    field_key=key_s,
                )
            expected[key_s] = int(raw)
    return cleaned, expected, None


def _value_write_source(subject: subjects.Subject) -> str:
    """值写入的 ``source``（§3.4 / §6.3）—— 自动化主体由调用方显式给。"""
    return field_values.source_for_subject(subject)


def _value_write_bootstrap(
    work: sqlite3.Connection,
    *,
    credential: subjects.Credential | None,
    command: str,
    entity_type: str,
    entity_id: str,
    now: int,
    body_extra: dict[str, Any],
    idempotency_key: str,
) -> tuple[tuple[dict[str, Any], str, Any, Any, Any] | None, CommandResult | None]:
    """值写命令（PATCH / DELETE）的公共前段：可用性 → 实体归属 → 鉴权 → 幂等登记。

    顺序定死（§7.5）：幂等登记**先于**任何可变状态检查（字段可用性 / 权限 /
    ``expected_revisions`` / 行存在性），这样首次成功后用同一 ``Idempotency-Key``
    重放会拿到首次结果而不是 409 / 400。返回 ``(ctx, error)``；``ctx`` 是
    ``(entity, project_id, subject, idem, fail)``。

    🔴 鉴权动作必须是**写类动作**：``issue:comment`` —— 智能体的 grant scope 是
    ``issue:write``（owner 维度为 ``issue:write:owner``），同时最低项目角色仍是
    ``reporter``。为什么不是 ``issue:read``：grant 只查「读」作用域时，持
    ``issue:read:owner`` 的智能体在 ``acting_as=owner`` 下会过得了这一关，而
    ``field_values.can_edit`` 见 ``project_role in ('owner','maintainer')`` 直接放行
    ⇒ 只读 grant 也能写字段。为什么不是 ``issue:update``：它的最低角色是
    ``developer``，会把 ``editable_roles_json`` 里显式给了 ``reporter`` 的人类/
    非管理者一刀切拒掉（违反 editable_roles 可配口径）。issue / task 两条值写路径
    共用本函数。
    """
    broken = _precondition(work, command)
    if broken is not None:
        return None, broken
    entity, entity_error = _value_entity_ref(work, entity_type, entity_id)
    if entity_error is not None:
        return None, entity_error
    assert entity is not None
    project_id = str(entity.get("project_id") or "")
    subject = _verify(
        credential, work, now_ms=now, project_id=project_id, action="issue:comment"
    )
    if not subject.verified:
        return None, _from_subject(subject)
    body = {"entity_type": entity_type, "entity_id": str(entity["id"]), **body_extra}
    idem, early, fail = _idem_guard(work, credential, command, body, idempotency_key)
    if early is not None:
        return None, early
    return (entity, project_id, subject, idem, fail), None


def set_custom_field_values(
    credential: subjects.Credential | None,
    *,
    entity_type: str = "issue",
    entity_id: str = "",
    values: Any = None,
    expected_revisions: Any = None,
    request_id: str = "",
    idempotency_key: str = "",
    conn: sqlite3.Connection | None = None,
    path: str | None = None,
    now_ms: int | None = None,
) -> CommandResult:
    """``PATCH /v1/issues/{issueId}/fields`` / ``PATCH /v1/tasks/{taskId}/fields``。

    body：``{values: {key: value}, expected_revisions?: {key: N}}``。

    - 原子批量：任一字段校验失败 / 权限不足 / ``expected_revisions`` 冲突 ⇒ 整笔回滚；
    - 同值写入 ⇒ 200 ``changed=false``（不涨 revision、不写事件）；
    - 幂等登记在**认证 + body 形状**之后、**可变状态检查**之前（§7.5）：重放返回首次
      结果，不重复写 ``field_events`` / ``domain_events``；失败释放占位键。
    """
    entity_kind = str(entity_type or "").strip().lower()
    if entity_kind not in _VALUE_ENTITY_TYPES:
        return _fail(CODE_INVALID_ARGUMENT, f"unsupported entity_type: {entity_type!r}")
    cleaned, expected, shape_error = _normalize_value_batch(values, expected_revisions)
    if shape_error is not None:
        return shape_error
    keys = sorted(cleaned or {})
    now = _now(now_ms)
    try:
        with _transaction(conn, path=path) as work:
            ctx, gate_error = _value_write_bootstrap(
                work,
                credential=credential,
                command="set_custom_field_values",
                entity_type=entity_kind,
                entity_id=str(entity_id or ""),
                now=now,
                body_extra={"values": cleaned, "expected_revisions": expected},
                idempotency_key=idempotency_key,
            )
            if gate_error is not None:
                return gate_error
            assert ctx is not None
            entity, project_id, subject, idem, fail = ctx
            resolved, resolve_error = _resolve_value_fields(
                work,
                entity=entity,
                project_role=subject.project_role,
                keys=keys,
            )
            if resolve_error is not None:
                return fail(resolve_error)
            project_role = str(subject.project_role or "")
            owns = _entity_owns(entity, subject.uid)
            items: list[tuple[str, sqlite3.Row, Any]] = []
            for key, field_def in resolved:
                if not field_values.can_edit(field_def, project_role, owns_entity=owns):
                    return fail(
                        _field_value_fail(
                            CODE_FIELD_READONLY,
                            403,
                            f"当前主体无权写字段：{key}",
                            reason="field_readonly",
                            field_key=key,
                        )
                    )
                items.append((key, field_def, cleaned[key]))
            # ``expected_revisions``：缺省视作 0（无值）；冲突 ⇒ 409，整笔不写。
            by_key = {key: field_def for key, field_def, _value in items}
            for key in sorted(expected):
                field_id = str(by_key[key]["field_id"])
                row = work.execute(
                    "SELECT revision FROM field_values"
                    " WHERE field_id = ? AND entity_type = ? AND entity_id = ?",
                    (field_id, entity_kind, str(entity["id"])),
                ).fetchone()
                current_revision = int(row["revision"] or 0) if row is not None else 0
                if current_revision != expected[key]:
                    return fail(
                        _field_value_fail(
                            CODE_VERSION_CONFLICT,
                            409,
                            f"字段 {key} 的值版本 {expected[key]} != {current_revision}",
                            reason="version_conflict",
                            field_key=key,
                            expected_revision=expected[key],
                            current_revision=current_revision,
                        )
                    )
            fields_out, changed, store_error = _store_field_values(
                work,
                subject=subject,
                entity=entity,
                items=items,
                source=_value_write_source(subject),
                now=now,
                request_id=request_id,
                idempotency_key=idempotency_key,
            )
            if store_error is not None:
                return fail(store_error)
            result = CommandResult(
                True,
                "",
                200,
                {"fields": fields_out, "changed": changed},
                revision=None,
            )
            _idem_finish(work, credential, idem, result)
            return result
    except _Unavailable as exc:
        return _fail(CODE_INTERNAL_ERROR, str(exc))


def _clear_field_value_rows(
    work: sqlite3.Connection,
    *,
    field_def: sqlite3.Row,
    key_s: str,
    entity: dict[str, Any],
    project_id: str,
    subject: subjects.Subject,
    source: str,
    request_id: str,
    idempotency_key: str,
    now: int,
) -> dict[str, Any]:
    """删值行 + ``clear`` 值事件 + 领域事件（同一事务；clear 两个入口共用）。

    调用方：人类值 API ``DELETE .../fields/{key}``（:func:`clear_custom_field_value`）与
    自动化 ``set_custom_field`` 的 ``value=null`` 分支（:func:`_set_automation_custom_field`）。
    返回该字段的结果条目 ``{value, revision, changed}``；本来没有值 ⇒ ``changed=False``
    （不写任何事件，revision 归 0 口径；§6.3 的加一歧义）。
    """
    entity_kind = str(entity["entity_type"])
    entity_id = str(entity["id"])
    field_id = str(field_def["field_id"])
    row = work.execute(
        "SELECT value_json, revision FROM field_values"
        " WHERE field_id = ? AND entity_type = ? AND entity_id = ?",
        (field_id, entity_kind, entity_id),
    ).fetchone()
    if row is None:
        return {"value": None, "revision": 0, "changed": False}
    old_json = str(row["value_json"] or "")
    new_revision = int(row["revision"] or 0) + 1
    work.execute(
        "DELETE FROM field_values WHERE field_id = ? AND entity_type = ? AND entity_id = ?",
        (field_id, entity_kind, entity_id),
    )
    _field_event_append(
        work,
        field_id=field_id,
        action="clear",
        entity_type=entity_kind,
        entity_id=entity_id,
        old_value_json=old_json,
        new_value_json="",
        subject=subject,
        request_id=request_id,
        now_ms=now,
        source=source,
    )
    _emit(
        work,
        _FIELD_VALUE_EVENT_ACTIONS.get(entity_kind)
        or f"{entity_kind}.custom_field_changed",
        entity_kind,
        entity_id,
        subject=subject,
        project_id=project_id,
        payload={
            "field_id": field_id,
            "field_key": key_s,
            "value_type": str(field_def["value_type"] or ""),
            "old_value": _safe_decode(field_def, old_json) if old_json else None,
            "new_value": None,
            "value_revision": new_revision,
            "cleared": True,
            "source": source,
            "request_id": request_id,
        },
        request_id=request_id,
        idempotency_key=idempotency_key,
        now_ms=now,
    )
    return {"value": None, "revision": new_revision, "changed": True}


def clear_custom_field_value(
    credential: subjects.Credential | None,
    *,
    entity_type: str = "issue",
    entity_id: str = "",
    field_key: str = "",
    request_id: str = "",
    idempotency_key: str = "",
    conn: sqlite3.Connection | None = None,
    path: str | None = None,
    now_ms: int | None = None,
) -> CommandResult:
    """``DELETE /v1/issues/{issueId}/fields/{key}`` / Task 同 —— 清除一个字段值。

    写 ``field_events``（``action='clear'``）与领域事件（``cleared=true``、
    ``new_value=null``）；``field_values`` 行被删除 ⇒ 之后 ``current revision``
    重新从 0 起算（§6.3 的加一歧义在此定死：clear 的 ``value_revision`` 只记在
    事件与响应里）。本来没有值 ⇒ 200 ``changed=false``（不写事件、不涨 revision）。
    """
    entity_kind = str(entity_type or "").strip().lower()
    if entity_kind not in _VALUE_ENTITY_TYPES:
        return _fail(CODE_INVALID_ARGUMENT, f"unsupported entity_type: {entity_type!r}")
    key_s = str(field_key or "").strip()
    if not key_s:
        return _fail(CODE_INVALID_ARGUMENT, "field key 必填", field="key")
    now = _now(now_ms)
    try:
        with _transaction(conn, path=path) as work:
            ctx, gate_error = _value_write_bootstrap(
                work,
                credential=credential,
                command="clear_custom_field_value",
                entity_type=entity_kind,
                entity_id=str(entity_id or ""),
                now=now,
                body_extra={"field_key": key_s},
                idempotency_key=idempotency_key,
            )
            if gate_error is not None:
                return gate_error
            assert ctx is not None
            entity, project_id, subject, idem, fail = ctx
            resolved, resolve_error = _resolve_value_fields(
                work,
                entity=entity,
                project_role=subject.project_role,
                keys=[key_s],
            )
            if resolve_error is not None:
                return fail(resolve_error)
            if not resolved:
                return fail(_fail(CODE_UNKNOWN_FIELD, f"未知字段：{key_s}", field_key=key_s))
            field_def = resolved[0][1]
            if not field_values.can_edit(
                field_def,
                str(subject.project_role or ""),
                owns_entity=_entity_owns(entity, subject.uid),
            ):
                return fail(
                    _field_value_fail(
                        CODE_FIELD_READONLY,
                        403,
                        f"当前主体无权写字段：{key_s}",
                        reason="field_readonly",
                        field_key=key_s,
                    )
                )
            entry = _clear_field_value_rows(
                work,
                field_def=field_def,
                key_s=key_s,
                entity=entity,
                project_id=project_id,
                subject=subject,
                source=_value_write_source(subject),
                request_id=request_id,
                idempotency_key=idempotency_key,
                now=now,
            )
            result = CommandResult(
                True,
                "",
                200,
                {"fields": {key_s: entry}, "changed": bool(entry["changed"])},
                revision=None,
            )
            _idem_finish(work, credential, idem, result)
            return result
    except _Unavailable as exc:
        return _fail(CODE_INTERNAL_ERROR, str(exc))


#: 自动化主体写自定义字段值的 ``source``（§3.4；issue / task 可用，identity 不接受）。
_AUTOMATION_VALUE_SOURCE = "automation"


def _resolve_automation_field(
    conn: sqlite3.Connection,
    *,
    project_id: str,
    entity_type: str,
    key: str,
) -> tuple[sqlite3.Row | None, CommandResult | None]:
    """自动化写字段的可用性判据（§8.4）：「全局未归档 + ``applies_to`` 覆盖落点 + 本项目已选择」。

    🔴 与人类值 API 的 :func:`field_values.usable_field` 差一件事：**不判可见性**
    （``visibility=managers`` 也不挡自动化）。自动化主体不是项目成员、不继承项目角色，
    设计 §8.4 定的判据只有「规则动作授权 + 类型校验 + 字段活跃性 + 项目已选择」；
    ``editable_roles_json`` / ``visibility`` 是**人类成员**口径，不套用于自动化。
    判据本身与 :func:`field_selection.reference_reason` 同源（fail-closed：读失败 ⇒
    按未知字段）。
    """
    reason = field_selection.reference_reason(conn, project_id, key, entity_type)
    if not reason:
        row = field_selection.active_field_by_key(conn, key)
        if row is not None:
            return row, None
        reason = field_selection.REASON_UNKNOWN_FIELD
    if reason == field_selection.REASON_UNKNOWN_FIELD:
        return None, _field_value_fail(
            CODE_UNKNOWN_FIELD,
            400,
            f"未知字段：{key}",
            reason=reason,
            field_key=key,
        )
    return None, _field_value_fail(
        CODE_FIELD_NOT_SELECTED_IN_PROJECT,
        400,
        f"字段在本项目不可用：{key}（{reason}）",
        reason=reason,
        field_key=key,
    )


def _set_automation_custom_field(
    credential: subjects.Credential | None,
    *,
    command: str,
    entity_type: str,
    entity_id: str,
    field_key: str,
    value: Any,
    request_id: str,
    idempotency_key: str,
    conn: sqlite3.Connection | None,
    path: str | None,
    now_ms: int | None,
) -> CommandResult:
    """``set_issue_custom_field`` / ``set_task_custom_field`` 的共用实现（0.7.1 · #260 M4b）。"""
    key_s = str(field_key or "").strip()
    if not key_s:
        return _fail(CODE_INVALID_ARGUMENT, "field_key 必填", field="field_key")
    now = _now(now_ms)
    try:
        with _transaction(conn, path=path) as work:
            broken = _precondition(work, command)
            if broken is not None:
                return broken
            entity, entity_error = _value_entity_ref(work, entity_type, entity_id)
            if entity_error is not None:
                return entity_error
            assert entity is not None
            project_id = str(entity.get("project_id") or "")
            # 自动化凭据走 automation_principal.verify（窄白名单）；人类 / 智能体凭据走到
            # 普通分支会因为 ``issue:set_custom_field`` 不在 authz.ACTION_MIN_ROLE 里被
            # ``unknown_action`` 拒（fail closed）—— 人类值 API 的 editable_roles 收窄不受影响。
            subject = _verify(
                credential,
                work,
                now_ms=now,
                project_id=project_id,
                action=f"{entity_type}:set_custom_field",
            )
            if not subject.verified:
                return _from_subject(subject)
            body = {
                "entity_type": entity_type,
                "entity_id": str(entity["id"]),
                "field_key": key_s,
                "value": value,
            }
            idem, early, fail = _idem_guard(work, credential, command, body, idempotency_key)
            if early is not None:
                return early
            field_def, field_error = _resolve_automation_field(
                work, project_id=project_id, entity_type=entity_type, key=key_s
            )
            if field_error is not None:
                return fail(field_error)
            assert field_def is not None
            if value is None:
                entry = _clear_field_value_rows(
                    work,
                    field_def=field_def,
                    key_s=key_s,
                    entity=entity,
                    project_id=project_id,
                    subject=subject,
                    source=_AUTOMATION_VALUE_SOURCE,
                    request_id=request_id,
                    idempotency_key=idempotency_key,
                    now=now,
                )
                fields_out: dict[str, dict[str, Any]] = {key_s: entry}
                changed = bool(entry["changed"])
            else:
                fields_out, changed, store_error = _store_field_values(
                    work,
                    subject=subject,
                    entity=entity,
                    items=[(key_s, field_def, value)],
                    source=_AUTOMATION_VALUE_SOURCE,
                    now=now,
                    request_id=request_id,
                    idempotency_key=idempotency_key,
                )
                if store_error is not None:
                    return fail(store_error)
            result = CommandResult(
                True,
                "",
                200,
                {"fields": fields_out, "changed": changed},
                revision=None,
            )
            _idem_finish(work, credential, idem, result)
            return result
    except _Unavailable as exc:
        return _fail(CODE_INTERNAL_ERROR, str(exc))


def set_issue_custom_field(
    credential: subjects.Credential | None,
    *,
    issue_id: str = "",
    field_key: str = "",
    value: Any = None,
    request_id: str = "",
    idempotency_key: str = "",
    conn: sqlite3.Connection | None = None,
    path: str | None = None,
    now_ms: int | None = None,
) -> CommandResult:
    """``issue:set_custom_field`` —— 自动化主体对 Issue 写（或清除）一个自定义字段值（§8.4）。

    - 只服务自动化主体（``automation:<rule_id>`` 凭据 + grant）。人类 / 智能体走
      :func:`set_custom_field_values` / :func:`clear_custom_field_value`
      （``editable_roles_json`` 收窄照旧；本命令名不在 ``authz.ACTION_MIN_ROLE`` 里 ⇒ 人类
      凭据走到 :func:`_verify` 的普通分支按 ``unknown_action`` 拒，fail closed）。
    - 校验 / 写入全部复用值层同源实现（:func:`_store_field_values` /
      :func:`_clear_field_value_rows`），不直接写 ``field_values`` / ``field_events`` /
      ``domain_events``；``value=None`` 走清除（删行 + ``clear`` 事件 + 领域事件
      ``cleared=true``），非空走 set；``source='automation'``；actor 是
      ``automation:<rule_id>``（事件侧防环，不级联触发新规则）。
    - 可用性在写事务内**再判一次**（字段未归档 + ``applies_to`` 覆盖落点 + 本项目已选择）
      —— 规则保存之后字段可能被归档 / 移出选择 / 改 ``applies_to``。
    - 幂等键来自 runner 的 run / action 边界（``automation:<run_id>:<index>``）；同事务写值 +
      值事件 + 领域事件，失败整笔回滚不留半成品。
    """
    return _set_automation_custom_field(
        credential,
        command="set_issue_custom_field",
        entity_type="issue",
        entity_id=issue_id,
        field_key=field_key,
        value=value,
        request_id=request_id,
        idempotency_key=idempotency_key,
        conn=conn,
        path=path,
        now_ms=now_ms,
    )


def set_task_custom_field(
    credential: subjects.Credential | None,
    *,
    task_id: str = "",
    field_key: str = "",
    value: Any = None,
    request_id: str = "",
    idempotency_key: str = "",
    conn: sqlite3.Connection | None = None,
    path: str | None = None,
    now_ms: int | None = None,
) -> CommandResult:
    """``task:set_custom_field`` —— 自动化主体对 Task 写（或清除）一个自定义字段值（§8.4）。

    与 :func:`set_issue_custom_field` 同一实现（共用 :func:`_set_automation_custom_field`）；
    仅落点实体不同：字段的 ``applies_to`` 必须覆盖 ``task`` 且本项目已选择。
    """
    return _set_automation_custom_field(
        credential,
        command="set_task_custom_field",
        entity_type="task",
        entity_id=task_id,
        field_key=field_key,
        value=value,
        request_id=request_id,
        idempotency_key=idempotency_key,
        conn=conn,
        path=path,
        now_ms=now_ms,
    )


def _create_field_values(
    conn: sqlite3.Connection,
    *,
    subject: subjects.Subject,
    entity: dict[str, Any],
    custom_fields: Any,
    now: int,
    request_id: str,
    idempotency_key: str,
) -> tuple[dict[str, Any], CommandResult | None]:
    """创建入口（``create_issue`` / ``append_task``）的字段值处理（同一事务）。

    1. 显式 ``custom_fields``（可缺省 / ``None``）：形状校验 → 权限 → 校验编码 → 写值；
    2. 已选字段带 ``default_json`` 且本次没给 ⇒ 落默认值（默认值是定义期决定，
       不受 ``editable_roles_json`` 收窄）；
    3. ``required_at == 'create'`` 且仍无值 ⇒ 400 ``field_required``（整笔回滚）。

    返回 ``(fields, error)``；``fields`` 是 ``{key: 解码后的值}``（读模型同形）。
    """
    if not field_values.tables_present(conn):
        if custom_fields in (None, {}, []):
            return {}, None
        return {}, _fail(
            CODE_INVALID_ARGUMENT,
            "自定义字段表未迁移（068），不能用 custom_fields",
            field="custom_fields",
        )
    project_id = str(entity.get("project_id") or "")
    entity_kind = str(entity.get("entity_type") or "")
    entity_id = str(entity.get("id") or "")
    explicit: dict[str, Any] = {}
    if custom_fields is not None:
        if not isinstance(custom_fields, dict):
            return {}, _fail(
                CODE_INVALID_ARGUMENT,
                "custom_fields 必须是对象（{field_key: value}）",
                field="custom_fields",
            )
        for key, value in custom_fields.items():
            key_s = str(key or "").strip()
            if not key_s:
                return {}, _fail(
                    CODE_INVALID_ARGUMENT, "custom_fields 的 key 不能为空", field="custom_fields"
                )
            if value is None:
                return {}, _field_value_fail(
                    CODE_FIELD_VALUE_NOT_ALLOWED,
                    400,
                    f"创建时不能把字段写成 null：{key_s}",
                    reason="null_value",
                    field_key=key_s,
                )
            explicit[key_s] = value
        if len(explicit) > field_values.VALUE_BATCH_LIMIT:
            return {}, _fail(
                CODE_INVALID_ARGUMENT,
                f"单次批量写字段上限 {field_values.VALUE_BATCH_LIMIT}",
                field="custom_fields",
                reason="too_many_values",
                limit=field_values.VALUE_BATCH_LIMIT,
                count=len(explicit),
            )
    project_role = str(subject.project_role or "")
    items: list[tuple[str, sqlite3.Row, Any]] = []
    if explicit:
        resolved, resolve_error = _resolve_value_fields(
            conn,
            entity=entity,
            project_role=project_role,
            keys=sorted(explicit),
        )
        if resolve_error is not None:
            return {}, resolve_error
        for key, field_def in resolved:
            # 创建者对该实体有写权限（与创建动作同档）⇒ 走 ``owns_entity=True``。
            if not field_values.can_edit(field_def, project_role, owns_entity=True):
                return {}, _field_value_fail(
                    CODE_FIELD_READONLY,
                    403,
                    f"当前主体无权写字段：{key}",
                    reason="field_readonly",
                    field_key=key,
                )
            items.append((key, field_def, explicit[key]))
    # 默认值：已选字段带 ``default_json`` 且本次没给 ⇒ 自动落值（写同一条 set 事件）。
    for field_row in field_selection.enabled_field_rows(conn, project_id, entity_kind):
        key = str(field_row["key"] or "")
        if key in explicit:
            continue
        default_raw = str(field_row["default_json"] or "").strip()
        if not default_raw:
            continue
        try:
            default_value = json.loads(default_raw)
        except ValueError:
            continue  # 定义坏了（M1 校验已拦）—— 创建路径不因历史坏定义失败
        items.append((key, field_row, default_value))
    if items:
        _fields, _changed, store_error = _store_field_values(
            conn,
            subject=subject,
            entity=entity,
            items=items,
            source=_value_write_source(subject),
            now=now,
            request_id=request_id,
            idempotency_key=idempotency_key,
        )
        if store_error is not None:
            return {}, store_error
    guard_error = _required_fields_guard(
        conn,
        entity_type=entity_kind,
        entity_id=entity_id,
        project_id=project_id,
        effect="create",
    )
    if guard_error is not None:
        return {}, guard_error
    return (
        field_values.value_map_for_entity(
            conn,
            entity_type=entity_kind,
            entity_id=entity_id,
            project_id=project_id,
            project_role=project_role,
        ),
        None,
    )


def require_workflow_manage(
    credential: subjects.Credential | None,
    *,
    conn: sqlite3.Connection | None = None,
    now_ms: int | None = None,
) -> CommandResult:
    """只读入口的 ``workflow:manage`` 判定（``GET /v1/custom-fields/{fieldId}/usage``）。

    与全局配置写共用 :func:`_verify_workflow_manage`（任意一个成员项目里够
    maintainer / owner；``acting_as`` 与 owner 天花板原样生效）。
    """
    now = _now(now_ms)
    if conn is None:
        return _fail(CODE_INTERNAL_ERROR, "flow_db_unavailable")
    subject, denied = _verify_workflow_manage(credential, conn, now_ms=now)
    if denied is not None:
        return denied
    return CommandResult(True, "", 200, {"uid": subject.uid})


# ── 0.7.1 · #442 M6 · identity 全局属性（读面的可见性裁剪在 flow/identity_attributes.py）──


def _normalize_identity_attribute_batch(
    attributes: Any,
    expected_revisions: Any,
    override: Any,
    reason: Any,
) -> tuple[dict[str, Any] | None, dict[str, int], bool, str, CommandResult | None]:
    """``PUT /v1/identities/{uid}/attributes`` 的 body 形状（§9.4.4 第 2 步）。

    纯计算、不碰库：``attributes`` 非空对象 / 1..50 key / key 形态合法 → ``override``
    布尔 → ``reason`` 规则 → ``expected_revisions`` 形状。任一失败整批零写入。
    """
    if attributes is None:
        return None, {}, False, "", _fail(
            CODE_INVALID_ARGUMENT,
            "attributes 必填（{field_key: value}）",
            field="attributes",
            reason="attributes_required",
        )
    if not isinstance(attributes, dict):
        return None, {}, False, "", _fail(
            CODE_INVALID_ARGUMENT,
            "attributes 必须是对象（{field_key: value}）",
            field="attributes",
            reason="attributes_not_object",
        )
    if not attributes:
        return None, {}, False, "", _fail(
            CODE_INVALID_ARGUMENT,
            "attributes 不能为空",
            field="attributes",
            reason="attributes_required",
        )
    cleaned: dict[str, Any] = {}
    for raw_key, value in attributes.items():
        key_s = str(raw_key or "").strip() if isinstance(raw_key, str) else ""
        if not isinstance(raw_key, str) or not custom_fields_core.is_valid_field_key(key_s):
            return None, {}, False, "", _fail(
                CODE_INVALID_ARGUMENT,
                f"字段 key 形态非法：{raw_key!r}",
                field="attributes",
                reason="invalid_field_key",
                field_key=key_s,
            )
        cleaned[key_s] = value
    if len(cleaned) > field_values.VALUE_BATCH_LIMIT:
        return None, {}, False, "", _fail(
            CODE_INVALID_ARGUMENT,
            f"单次批量写属性上限 {field_values.VALUE_BATCH_LIMIT}",
            field="attributes",
            reason="too_many_attributes",
            limit=field_values.VALUE_BATCH_LIMIT,
            count=len(cleaned),
        )

    override_flag = False if override is None else override
    if not isinstance(override_flag, bool):
        return None, {}, False, "", _fail(
            CODE_INVALID_ARGUMENT,
            "override 必须是布尔值",
            field="override",
            reason="override_not_boolean",
        )

    reason_raw = "" if reason is None else reason
    if not isinstance(reason_raw, str):
        return None, {}, False, "", _fail(
            CODE_INVALID_ARGUMENT,
            "reason 必须是字符串",
            field="reason",
            reason="reason_not_string",
        )
    reason_text = reason_raw.strip()
    if not override_flag and reason_text:
        return None, {}, False, "", _fail(
            CODE_INVALID_ARGUMENT,
            "override=false 时不允许给 reason（override 只在进程内 CLI 入口）",
            field="reason",
            reason="reason_without_override",
        )
    if len(reason_text) > IDENTITY_ATTRIBUTE_REASON_MAX:
        return None, {}, False, "", _fail(
            CODE_INVALID_ARGUMENT,
            f"reason 不得超过 {IDENTITY_ATTRIBUTE_REASON_MAX} 字符",
            field="reason",
            reason="reason_too_long",
            max_length=IDENTITY_ATTRIBUTE_REASON_MAX,
        )

    expected: dict[str, int] = {}
    if expected_revisions is not None:
        if not isinstance(expected_revisions, dict):
            return None, {}, False, "", _fail(
                CODE_INVALID_ARGUMENT,
                "expected_revisions 必须是对象（{field_key: revision}）",
                field="expected_revisions",
                reason="expected_revisions_not_object",
            )
        for raw_key, raw in expected_revisions.items():
            key_s = str(raw_key or "").strip() if isinstance(raw_key, str) else ""
            if key_s not in cleaned:
                return None, {}, False, "", _fail(
                    CODE_INVALID_ARGUMENT,
                    f"expected_revisions 的 key 不在 attributes 内：{key_s}",
                    field="expected_revisions",
                    reason="expected_revisions_key_not_in_values",
                    field_key=key_s,
                )
            if isinstance(raw, bool) or not isinstance(raw, int) or raw < 0:
                return None, {}, False, "", _fail(
                    CODE_INVALID_ARGUMENT,
                    "expected_revisions 的值必须是非负整数",
                    field="expected_revisions",
                    reason="invalid_expected_revision",
                    field_key=key_s,
                )
            expected[key_s] = int(raw)
    return cleaned, expected, override_flag, reason_text, None


#: CLI 管理员 override 入口写进 ``domain_events.payload_json`` 的证明字段（§9.6）。
IDENTITY_OVERRIDE_OPERATOR_FIELDS: tuple[str, ...] = (
    "operator_profile",
    "operator_unit",
    "operator_proven",
    "operator_proof",
)


def set_identity_attributes(
    credential: subjects.Credential | None,
    *,
    uid: str = "",
    attributes: Any = None,
    expected_revisions: Any = None,
    override: bool = False,
    reason: str = "",
    request_id: str = "",
    idempotency_key: str = "",
    operator: dict[str, Any] | None = None,
    conn: sqlite3.Connection | None = None,
    path: str | None = None,
    now_ms: int | None = None,
) -> CommandResult:
    """``PUT /v1/identities/{uid}/attributes`` / ``shepherd identity attribute set``。

    单一写命令（HTTP handler 与 CLI 共用）；顺序与原子性按 §9.4.4：

    传输层（调用方校验）→ body 形状 → 幂等登记 → 目标身份存在（404
    ``identity_not_found``）→ 写权 / ``source`` 推导（403 ``field_readonly``）→
    字段可用性（400 ``unknown_field``）→ ``expected_revisions``（409
    ``version_conflict``）→ source 优先级（409 ``attribute_source_conflict``）→
    整批 ``validate_and_encode``（400）→ 写入 → 幂等 finish。

    ``override`` 只给**进程内** CLI 入口（HTTP handler 恒传 ``False``，且
    ``override: true`` 在 handler 层一律 403 ``platform_admin_required``）；
    ``operator`` 是 CLI 证明出来的操作者字段（写进 override 的领域事件 payload）。
    """
    cleaned, expected, override_flag, reason_text, shape_error = (
        _normalize_identity_attribute_batch(attributes, expected_revisions, override, reason)
    )
    if shape_error is not None:
        return shape_error
    if cleaned is None:  # pragma: no cover - 形状校验通过后必有 dict
        return _fail(CODE_INVALID_ARGUMENT, "attributes 形状非法")
    now = _now(now_ms)
    try:
        with _transaction(conn, path=path) as work:
            broken = _precondition(work, "set_identity_attributes")
            if broken is not None:
                return broken
            subject = _verify(credential, work, now_ms=now)
            if not subject.verified:
                return _from_subject(subject)
            uid_raw = str(uid or "").strip()
            idem, early, fail = _idem_guard(
                work,
                credential,
                "set_identity_attributes",
                {
                    "uid": uid_raw,
                    "attributes": cleaned,
                    "expected_revisions": expected,
                    "override": override_flag,
                    "reason": reason_text,
                },
                idempotency_key,
            )
            if early is not None:
                return early

            from shepherd import identity as identity_mod
            from shepherd import identity_ownership as id_ownership
            from shepherd import identity_store as id_store

            try:
                normalized = identity_mod.normalize_uid(uid_raw)
            except identity_mod.IdentityError:
                return fail(
                    _fail_status(
                        CODE_IDENTITY_NOT_FOUND,
                        404,
                        f"身份不存在：{uid_raw}",
                        reason=CODE_IDENTITY_NOT_FOUND,
                    )
                )

            ledger = id_store.open_ledger_readonly()
            try:
                found = id_store.read_identities(ledger, [normalized]) if ledger else {}
                ident = found.get(normalized)
                binding = None
                raw_scopes: Any = ""
                if ident is not None and ledger is not None:
                    if str(ident.kind or "").lower() == "agent":
                        binding = id_ownership.load_binding(ledger, normalized)
                    if str(subject.kind or "").lower() == "app":
                        raw_scopes = identity_attrs.app_scopes(ledger, subject.uid)
            finally:
                if ledger is not None:
                    guard.close_quietly(ledger)

            if ident is None or str(ident.status or "").lower() != "active":
                return fail(
                    _fail_status(
                        CODE_IDENTITY_NOT_FOUND,
                        404,
                        f"身份不存在或未启用：{uid_raw}",
                        reason=CODE_IDENTITY_NOT_FOUND,
                    )
                )

            # 写权 × source 推导（§9.3.2）：override 入口恒 manual（CLI 已证明管理员）
            if override_flag:
                source = "manual"
            else:
                source, deny_reason = identity_attrs.derive_write_source(
                    caller_uid=subject.uid,
                    caller_kind=subject.kind,
                    target_uid=normalized,
                    target_kind=ident.kind,
                    binding=binding,
                    raw_scopes=raw_scopes,
                )
                if not source:
                    return fail(
                        _field_value_fail(
                            CODE_FIELD_READONLY,
                            403,
                            f"当前主体无权写该身份的属性：{normalized}",
                            reason=deny_reason,
                        )
                    )

            try:
                attributes_out, changed, changes = identity_attrs.write_attributes(
                    work,
                    target_uid=normalized,
                    attributes=cleaned,
                    expected_revisions=expected,
                    source=source,
                    override=override_flag,
                    now_ms=now,
                    updated_by=subject.uid,
                )
            except identity_attrs.AttributeWriteError as exc:
                details = dict(exc.details or {})
                return fail(
                    _fail_status(
                        exc.code, int(exc.http_status or 400), str(exc.message or exc.code),
                        **details,
                    )
                )

            for change in changes:
                _field_event_append(
                    work,
                    field_id=change.field_id,
                    action=change.action,
                    entity_type=identity_attrs.ENTITY_TYPE,
                    entity_id=normalized,
                    old_value_json=change.old_value_json,
                    new_value_json=change.new_value_json,
                    subject=subject,
                    request_id=request_id,
                    now_ms=now,
                    source=source,
                )
                payload: dict[str, Any] = {
                    "field_id": change.field_id,
                    "field_key": change.key,
                    "value_type": change.value_type,
                    "old_value": change.old_value,
                    "new_value": change.new_value,
                    "value_revision": change.revision,
                    "cleared": bool(change.cleared),
                    "source": source,
                    "request_id": request_id,
                    "override": bool(override_flag),
                    "reason": reason_text,
                }
                if override_flag and operator:
                    for field_name in IDENTITY_OVERRIDE_OPERATOR_FIELDS:
                        payload[field_name] = operator.get(field_name)
                _emit(
                    work,
                    ACTION_IDENTITY_ATTRIBUTE_CHANGED,
                    "identity",
                    normalized,
                    subject=subject,
                    project_id="",
                    payload=payload,
                    request_id=request_id,
                    idempotency_key=idempotency_key,
                    now_ms=now,
                )

            result = CommandResult(
                True,
                "",
                200,
                {"attributes": attributes_out, "changed": bool(changed)},
                revision=None,
            )
            _idem_finish(work, credential, idem, result)
            return result
    except _Unavailable as exc:
        return _fail(CODE_INTERNAL_ERROR, str(exc))


def emit_identity_link_event(
    action: str,
    *,
    alias_uid: str,
    canonical_uid: str,
    link_id: str,
    reason: str,
    actor_uid: str,
    operator_profile: str = "",
    operator_proven: bool = False,
    operator_proof: str = "",
    conn: sqlite3.Connection | None = None,
    now_ms: int | None = None,
) -> int | None:
    """``identity.link_created`` / ``identity.link_revoked`` 审计事件（0.8.0 · #405 · M3）。

    真源：``docs/design/approval-identity.md`` §4.6。落点与 ``identity.app_scope_changed``
    相同：走本模块 ``_emit`` → ``domain_events``（``resource_type='identity'`` /
    ``resource_id=alias_uid`` / ``project_id=''`` / ``actor_uid`` = 操作者规范 uid）；
    payload：``alias_uid`` / ``canonical_uid`` / ``link_id`` / ``reason`` /
    ``operator_profile`` / ``operator_proven`` / ``operator_proof``。

    返回事件 id；**写不进去返回 ``None``**（不抛）—— 调用方必须回滚 identity.db 那一笔：
    不留无痕链接。事件在独立 flow.db 连接里提交（跨库无分布式事务；顺序由调用方保证）。
    """
    if action not in IDENTITY_LINK_AUDIT_ACTIONS:
        raise ValueError(f"unknown identity link audit action: {action!r}")
    now = int(guard.now_ms() if now_ms is None else now_ms)
    actor = str(actor_uid or "").strip()
    subject = subjects.Subject(
        uid=actor, kind="human", handle=str(operator_profile or "")
    )
    payload: dict[str, Any] = {
        "alias_uid": str(alias_uid or ""),
        "canonical_uid": str(canonical_uid or ""),
        "link_id": str(link_id or ""),
        "reason": str(reason or ""),
        "operator_profile": str(operator_profile or ""),
        "operator_proven": bool(operator_proven),
        "operator_proof": str(operator_proof or ""),
    }
    owned = conn is None
    work = flow_db._connect() if owned else conn
    try:
        event_id = _emit(
            work,
            action,
            "identity",
            str(alias_uid or ""),
            subject=subject,
            project_id="",
            payload=payload,
            now_ms=now,
        )
        if owned:
            work.commit()
        return event_id
    except Exception:  # noqa: BLE001 - 「写不进去」统一用 None 表达（调用方回滚）
        return None
    finally:
        if owned:
            guard.close_quietly(work)


def set_identity_app_scopes(
    credential: subjects.Credential | None,
    *,
    uid: str = "",
    scopes: Any = None,
    operator: dict[str, Any] | None = None,
    request_id: str = "",
    conn: sqlite3.Connection | None = None,
    path: str | None = None,
    now_ms: int | None = None,
) -> CommandResult:
    """``shepherd identity app-scope set``（#442 · M6，§9.3.3 运营入口）。

    写 ``app_profiles.scopes``（identity.db）+ 审计事件 ``identity.app_scope_changed``
    （``resource_type='identity'`` / ``resource_id=<app uid>``、payload：``before`` /
    ``after`` / ``actor`` + operator 证明字段）。scope 闭集 = ``IDENTITY_APP_SCOPES``；
    ``--scopes ""`` ⇒ 收回（空集）。目标必须是 active ``kind='app'`` 且已有
    ``app_profiles`` 行（不建 app、不猜）。
    """
    now = _now(now_ms)
    target = str(uid or "").strip()
    if not target:
        return _fail_status(
            CODE_INVALID_ARGUMENT, 400, "app uid 必填", reason="invalid_argument"
        )
    parsed = sorted(identity_attrs.parse_scopes(scopes))
    for scope in parsed:
        if scope not in identity_attrs.IDENTITY_APP_SCOPES:
            return _fail_status(
                CODE_INVALID_ARGUMENT,
                400,
                f"未知 scope：{scope}",
                reason="unknown_scope",
                scope=scope,
                allowed=list(identity_attrs.IDENTITY_APP_SCOPES),
            )
    from shepherd import identity as identity_mod
    from shepherd import identity_store as id_store

    try:
        normalized = identity_mod.normalize_uid(target)
    except identity_mod.IdentityError:
        return _fail_status(
            CODE_IDENTITY_NOT_FOUND,
            404,
            f"身份不存在：{target}",
            reason=CODE_IDENTITY_NOT_FOUND,
        )
    try:
        with _transaction(conn, path=path) as work:
            subject = _verify(credential, work, now_ms=now)
            if not subject.verified:
                return _from_subject(subject)
            ledger = id_store.open_ledger_readonly()
            try:
                found = id_store.read_identities(ledger, [normalized]) if ledger else {}
                ident = found.get(normalized)
                before = identity_attrs.app_scopes(ledger, normalized)
                has_profile = False
                if ledger is not None and guard.has_table(ledger, "app_profiles"):
                    try:
                        has_profile = (
                            ledger.execute(
                                "SELECT 1 FROM app_profiles WHERE uid = ?", (normalized,)
                            ).fetchone()
                            is not None
                        )
                    except sqlite3.Error:
                        has_profile = False
            finally:
                if ledger is not None:
                    guard.close_quietly(ledger)
            if ident is None or str(ident.status or "").lower() != "active":
                return _fail_status(
                    CODE_IDENTITY_NOT_FOUND,
                    404,
                    f"身份不存在或未启用：{normalized}",
                    reason=CODE_IDENTITY_NOT_FOUND,
                )
            if str(ident.kind or "").lower() != "app":
                return _fail_status(
                    CODE_INVALID_ARGUMENT,
                    400,
                    f"目标不是 app 身份：{normalized}",
                    reason="not_app_identity",
                )
            if not has_profile:
                return _fail_status(
                    CODE_INVALID_ARGUMENT,
                    400,
                    f"app 没有 app_profiles 行（不建 app）：{normalized}",
                    reason="app_profile_missing",
                )
            store = id_store.IdentityStore()
            try:
                store.connection.execute(
                    "UPDATE app_profiles SET scopes = ?, updated_at = ? WHERE uid = ?",
                    (",".join(parsed), id_store._now(), normalized),
                )
                store.connection.commit()
            finally:
                store.close()
            payload: dict[str, Any] = {
                "before": sorted(before),
                "after": parsed,
                "actor": subject.uid,
            }
            if operator:
                for field_name in IDENTITY_OVERRIDE_OPERATOR_FIELDS:
                    payload[field_name] = operator.get(field_name)
            _emit(
                work,
                ACTION_IDENTITY_APP_SCOPE_CHANGED,
                "identity",
                normalized,
                subject=subject,
                project_id="",
                payload=payload,
                request_id=request_id,
                now_ms=now,
            )
            return CommandResult(
                True,
                "",
                200,
                {"uid": normalized, "scopes": parsed, "before": sorted(before)},
            )
    except _Unavailable as exc:
        return _fail(CODE_INTERNAL_ERROR, str(exc))


__all__ = [
    "CODE_AUTOMATION_RULE_INVALID",
    "CODE_AUTOMATION_RULE_NOT_FOUND",
    "AUTOMATION_RULE_INPUT_FIELDS",
    "CODE_INVALID_WORKFLOW_CONFIG",
    "CODE_WORKFLOW_NOT_FOUND",
    "WORKFLOW_ACTION_MANAGE",
    "create_automation_rule",
    "clone_workflow_policy",
    "create_workflow_policy",
    "create_workflow_role",
    "create_workflow_status",
    "delete_automation_rule",
    "delete_workflow_role",
    "delete_workflow_status",
    "normal_transition",
    "set_project_role_selection",
    "set_project_workflow_binding",
    "set_workflow_role_preset",
    "update_automation_rule",
    "update_workflow_policy",
    "update_workflow_role",
    "update_workflow_status",
    "CODE_ACCEPTANCE_CLOSED",
    "CODE_ACCEPTANCE_NOT_FOUND",
    "CODE_ALREADY_CLAIMED",
    "CODE_DELIVERY_NOT_FOUND",
    "CODE_DEPENDENCY_UNMET",
    "CODE_FLOW_BINDING_NOT_FOUND",
    "CODE_FLOW_GATE_INVALID",
    "CODE_FLOW_TEMPLATE_NOT_FOUND",
    "CODE_FLOW_VERSION_MISMATCH",
    "CODE_GATE_BLOCKED",
    "CODE_GATE_UNRESOLVED",
    "CODE_IDEMPOTENCY_MISMATCH",
    "CODE_INTERNAL_ERROR",
    "CODE_INVALID_ARGUMENT",
    "CODE_LEASE_EXPIRED",
    "CODE_NO_ACTIVE_CLAIM",
    "CODE_OWNER_UNKNOWN",
    "CODE_PROJECT_NOT_FOUND",
    "CODE_SELF_ACCEPTANCE_DENIED",
    "CODE_STALE_FENCE",
    "CODE_STORY_NOT_FOUND",
    "CODE_STORY_BINDING_NOT_FOUND",
    "CODE_STORY_BINDING_OWNED_BY_SESSION",
    "CODE_STORY_NOT_RESOLVED",
    "CODE_CONFIRM_ARCHIVE_REQUIRED",
    "CODE_TASK_NOT_FOUND",
    "CODE_VERSION_CONFLICT",
    "CommandResult",
    "accept",
    "ack_agent_wake_inbox",
    "archive",
    "archive_custom_field",
    "create_custom_field",
    "attach_agent_run_context",
    "bind_flow",
    "claim",
    "complete",
    "create_acceptance",
    "create_issue",
    "decide_story_switch",
    "decline",
    "dispatch",
    "http_status_for",
    "preview_agent_run_context",
    "reassign",
    "record_gate_decision",
    "record_verdict",
    "require_workflow_manage",
    "release_claim",
    "request_story_switch",
    "revoke_claims",
    "start",
    "start_run",
    "submit_agent_handoff",
    "create_agent_branch_acceptance",
    "review_agent_branch",
    "rework_agent_branch",
    "submit_delivery",
    "set_project_field_selection",
    "supersede_binding",
    "transition_issue",
    "update_custom_field",
    "update_issue",
    "update_phase_title",
    "update_task_title",
    # 0.7.1 · #442 M6 · identity 全局属性
    "ACTION_IDENTITY_APP_SCOPE_CHANGED",
    "ACTION_IDENTITY_ATTRIBUTE_CHANGED",
    "IDENTITY_ATTRIBUTE_BODY_FIELDS",
    "set_identity_app_scopes",
    "set_identity_attributes",
    # 0.8.0 · #405 M3 · 显式身份链接审计事件
    "ACTION_IDENTITY_LINK_CREATED",
    "ACTION_IDENTITY_LINK_REVOKED",
    "IDENTITY_LINK_AUDIT_ACTIONS",
    "emit_identity_link_event",
    # 0.7.2 · 迁移 070 · 项目 Sprint
    "ACTION_ISSUE_SPRINT_CHANGED",
    "CODE_SPRINT_CLOSED",
    "CODE_SPRINT_CONFLICT",
    "CODE_SPRINT_DISABLED",
    "CODE_SPRINT_HAS_OPEN_ISSUES",
    "CODE_SPRINT_NOT_FOUND",
    "CODE_SPRINT_STATE_CONFLICT",
    "clear_issue_sprint",
    "close_sprint",
    "create_sprint",
    "set_issue_sprint",
    "start_sprint",
    "update_sprint",
]


#: 术语升级（Issue = 旧 Story）：对外用 ``create_issue``，旧名保留一版
create_story = create_issue  # 兼容别名（deprecated）
