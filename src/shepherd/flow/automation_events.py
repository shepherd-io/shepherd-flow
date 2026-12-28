"""事件自动化 · v1 事件目录与规范化事件信封（0.7.0 · #432 M0）。

真源：

- `docs/design/event-automation.md` §4（事件契约：事件来源 / 信封 / 只读投影 / 目录）
- ``docs/design/migration-baseline.md``（067 迁移）
- ``src/shepherd/flow/events.py``（``domain_events`` 读写：``DomainEvent`` 是唯一事件形状）
- ``src/shepherd/flow/subscriptions.py``（event_types glob 语义：与订阅同源）

边界：

1. **不另造事件总线**：事件类型就是 ``domain_events.action``。目录只是「哪些 action 被
   v1 规则允许用作 trigger」的**白名单**，以及它们 payload 的公开字段说明。
2. **目录里只登记真实存在的事件**：每条都对应命令层/生命周期层的真实写入点
   （``flow/commands.py`` / ``flow/lifecycle_actions.py`` / ``flow/issue_gates.py``），
   不发明事件名。特别地：Issue 创建事件的真实 action 是 **``story.created``**
   （0.6 兼容期保留的旧名，``resource_type='issue'``），代码里没有 ``issue.created``
   —— 规则触发写 ``story.created``，写 ``issue.created`` 在配置校验时会被拒
   （目录未登记），不会「配了永远不触发」。
3. **只读**：本模块不查库、不写库，纯数据 + 纯函数；``normalize_event`` 把一条
   ``domain_events`` 行翻成只读信封（§4.2），不读投影、不做条件求值。
4. 目录不承诺 payload 内部字段兼容（§4.4 边界：只承诺稳定事件名与公开字段）；
   ``schema_version`` v1 固定为 ``1``，未来 payload 破坏性变化时按事件类型递增。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from shepherd.flow.subscriptions import pattern_matches

#: v1 事件信封 / 目录的 schema 版本（§4.2：v1 固定为 1）。
SCHEMA_VERSION = 1

#: 自动化执行主体的 uid 前缀（``automation:<rule_id>``；不是 Issue 角色，不在
#: ``workflow_roles`` 里）。v1 的 runner 不处理该前缀 actor 的事件（防级联）。
ACTOR_PREFIX = "automation:"

#: 事件资源类型（``domain_events.resource_type``）。
RESOURCE_TYPE_ISSUE = "issue"
RESOURCE_TYPE_TASK = "task"
RESOURCE_TYPE_DELIVERY = "delivery"
RESOURCE_TYPE_VERSION = "version"
RESOURCE_TYPE_SPRINT = "sprint"
RESOURCE_TYPE_PROJECT = "project"


@dataclass(frozen=True)
class PayloadField:
    """事件 payload 的一个公开字段（目录用：给编辑器 / 校验器 / 文档）。"""

    name: str
    #: ``string`` / ``integer`` / ``number`` / ``boolean`` / ``array`` / ``object`` / ``any``
    type: str
    required: bool = False
    description: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "type": self.type,
            "required": self.required,
            "description": self.description,
        }


@dataclass(frozen=True)
class EventType:
    """目录中的一个事件类型（= 一个 ``domain_events.action`` 值）。"""

    action: str
    resource_type: str
    description: str
    payload_fields: tuple[PayloadField, ...] = ()
    schema_version: int = SCHEMA_VERSION

    def to_dict(self) -> dict[str, Any]:
        return {
            "action": self.action,
            "resource_type": self.resource_type,
            "description": self.description,
            "schema_version": self.schema_version,
            "payload_fields": [field.to_dict() for field in self.payload_fields],
        }


def _f(name: str, type_: str, *, required: bool = False, desc: str = "") -> PayloadField:
    return PayloadField(name=name, type=type_, required=required, description=desc)


#: 生命周期门禁判定事件共用同一份 payload 形状（review / qa 的 pass / rework）。
_GATE_PAYLOAD: tuple[PayloadField, ...] = (
    _f("gate_key", "string", required=True),
    _f("decision", "string", required=True),
    _f("decided_by", "string"),
    _f("authz_action", "string"),
    _f("snapshot_ref", "string"),
    _f("reason", "string"),
    _f("evidence_ref", "string"),
    _f("gate_result_id", "integer"),
    _f("previous_status", "string"),
    _f("to_status", "string"),
    _f("pr_refs", "array"),
)

#: 自定义字段值事件（``issue.custom_field_changed`` / ``task.custom_field_changed``）共用
#: 同一份 payload 形状（0.7.1 · #260 M4）。写入点：``commands._store_field_values``（set）
#: 与 ``clear_issue_custom_field`` / ``clear_task_custom_field``（clear：``cleared=true`` /
#: ``new_value=null``）。畸形 / 旧事件缺字段时 ``normalize_event`` 照样出信封，条件读到
#: 缺失路径 ⇒ false（与其它事件同口径，不抛 500）。
_CUSTOM_FIELD_CHANGED_PAYLOAD: tuple[PayloadField, ...] = (
    _f("field_id", "string", required=True),
    _f("field_key", "string", required=True),
    _f("value_type", "string"),
    _f("old_value", "any"),
    _f("new_value", "any"),
    _f("value_revision", "integer", required=True),
    _f("cleared", "boolean", required=True),
    _f("source", "string"),
    _f("request_id", "string"),
)

#: Task 终态事件（``task.cancelled`` / ``task.refused``）共用同一份 payload 形状。
_TASK_STOP_PAYLOAD: tuple[PayloadField, ...] = (
    _f("task_id", "string", required=True),
    _f("issue_id", "string", required=True),
    _f("reason", "string"),
    _f("previous_status", "string"),
    _f("from", "string"),
    _f("to", "string"),
    _f("revoked_claims", "array"),
    _f("authz_action", "string"),
)


#: v1 事件目录 —— 只登记代码里真实写入 ``domain_events`` 的 action。
#: 每条的 ``resource_type`` 与 payload 字段都对齐真实写入点（见各条注释）。
EVENT_TYPES: tuple[EventType, ...] = (
    # ── Issue 生命周期（resource_type='issue'）────────────────────────────
    EventType(
        action="story.created",
        resource_type=RESOURCE_TYPE_ISSUE,
        description="Issue 创建（0.6 兼容期保留的旧 action 名；resource_type='issue'）",
        payload_fields=(
            _f("title", "string", required=True),
            _f("flow", "string"),
            _f("parent_issue_id", "string"),
            _f("business_line_key", "string"),
        ),
    ),
    EventType(
        action="issue.transitioned",
        resource_type=RESOURCE_TYPE_ISSUE,
        description="Issue 按 0.6 迁移策略完成一次状态迁移（normal_transition）",
        payload_fields=(
            _f("from", "string", required=True),
            _f("to", "string", required=True),
            _f("transition_key", "string", required=True),
            _f("effect", "string", required=True),
            _f("policy_key", "string", required=True),
            _f("reason", "string"),
            _f("actor", "string"),
            _f("action", "string"),
        ),
    ),
    EventType(
        action="issue.assigned",
        resource_type=RESOURCE_TYPE_ISSUE,
        description="Issue 指派经办人（含首次领取触发的自动补 assignee）",
        payload_fields=(
            _f("from_uid", "string"),
            _f("to_uid", "string", required=True),
            _f("reason", "string"),
            _f("authz_action", "string"),
            _f("source", "string"),
            _f("task_id", "string"),
        ),
    ),
    EventType(
        action="issue.unassigned",
        resource_type=RESOURCE_TYPE_ISSUE,
        description="Issue 取消经办人",
        payload_fields=(
            _f("from_uid", "string"),
            _f("to_uid", "string"),
            _f("reason", "string"),
            _f("authz_action", "string"),
        ),
    ),
    EventType(
        action="issue.role_assigned",
        resource_type=RESOURCE_TYPE_ISSUE,
        description="Issue 责任角色分配（verifier / reviewer / qa / handler 等）",
        payload_fields=(
            _f("role", "string", required=True),
            _f("from_uid", "string"),
            _f("to_uid", "string", required=True),
            _f("actor", "string"),
            _f("reason", "string"),
        ),
    ),
    EventType(
        action="issue.role_cleared",
        resource_type=RESOURCE_TYPE_ISSUE,
        description="Issue 责任角色清空",
        payload_fields=(
            _f("role", "string", required=True),
            _f("from_uid", "string"),
            _f("to_uid", "string"),
            _f("reason", "string"),
            _f("actor", "string"),
        ),
    ),
    EventType(
        action="issue.target_version_changed",
        resource_type=RESOURCE_TYPE_ISSUE,
        description="Issue 目标版本变更（设置或清空）",
        payload_fields=(
            _f("from", "string"),
            _f("to", "string", required=True),
        ),
    ),
    EventType(
        action="issue.sprint_changed",
        resource_type=RESOURCE_TYPE_ISSUE,
        description="Issue 的 Sprint 归属变更（设置或清空）",
        payload_fields=(
            _f("from", "string"),
            _f("to", "string", required=True),
        ),
    ),
    EventType(
        action="issue.parent_changed",
        resource_type=RESOURCE_TYPE_ISSUE,
        description="Issue 的父工作项重挂 / 清空（0.7.3 · #268；清空时 to 为空串）",
        payload_fields=(
            _f("from", "string"),
            _f("to", "string", required=True),
            _f("reason", "string"),
            _f("actor", "string"),
        ),
    ),
    EventType(
        action="issue.updated",
        resource_type=RESOURCE_TYPE_ISSUE,
        description="Issue 内容编辑（标题 / 内容）",
        payload_fields=(
            _f("fields_changed", "array", required=True),
            _f("old", "object"),
            _f("new", "object"),
            _f("reason", "string"),
        ),
    ),
    EventType(
        action="issue.type_changed",
        resource_type=RESOURCE_TYPE_ISSUE,
        description="Issue 类型变更（story / bug / task 等）",
        payload_fields=(
            _f("actor", "string"),
            _f("from", "string", required=True),
            _f("to", "string", required=True),
            _f("reason", "string"),
        ),
    ),
    EventType(
        action="issue.business_line_changed",
        resource_type=RESOURCE_TYPE_ISSUE,
        description="Issue 业务线分类变更",
        payload_fields=(
            _f("from", "string"),
            _f("to", "string"),
            _f("digest", "string"),
            _f("reason", "string"),
            _f("actor", "string"),
        ),
    ),
    EventType(
        action="issue.first_owner_set",
        resource_type=RESOURCE_TYPE_ISSUE,
        description="Issue 首次领取落 First Owner（不可覆盖）",
        payload_fields=(
            _f("first_owner_uid", "string", required=True),
            _f("first_owner_at_ms", "integer", required=True),
            _f("task_id", "string"),
        ),
    ),
    EventType(
        action="issue.started",
        resource_type=RESOURCE_TYPE_ISSUE,
        description="Issue 开始执行（生命周期 start，open/assigned/reopen -> in_progress）",
        payload_fields=(
            _f("previous_status", "string", required=True),
            _f("to_status", "string", required=True),
            _f("primary_flow", "string"),
            _f("primary_binding_id", "integer"),
            _f("authz_action", "string"),
            _f("policy_key", "string"),
            _f("transition_key", "string"),
        ),
    ),
    EventType(
        action="issue.resolved",
        resource_type=RESOURCE_TYPE_ISSUE,
        description="Issue 收口到 resolved（命令层完成或最后一个 Task 自动收口）",
        payload_fields=(
            _f("status", "string"),
            _f("gate_mode", "string"),
            _f("gates", "array"),
            _f("reason", "string"),
            _f("actor", "string"),
            _f("task_id", "string"),
            _f("authz_action", "string"),
        ),
    ),
    EventType(
        action="issue.reviewed",
        resource_type=RESOURCE_TYPE_ISSUE,
        description="Issue 通过 Review 门禁（resolved -> reviewed）",
        payload_fields=_GATE_PAYLOAD,
    ),
    EventType(
        action="issue.accepted",
        resource_type=RESOURCE_TYPE_ISSUE,
        description="Issue 通过 QA 门禁（resolved/reviewed -> accepted）",
        payload_fields=_GATE_PAYLOAD,
    ),
    EventType(
        action="issue.review_passed",
        resource_type=RESOURCE_TYPE_ISSUE,
        description="Review 门禁判定 pass（``flow/issue_gates.py``）",
        payload_fields=_GATE_PAYLOAD,
    ),
    EventType(
        action="issue.review_rework",
        resource_type=RESOURCE_TYPE_ISSUE,
        description="Review 门禁判定 rework（打回）",
        payload_fields=_GATE_PAYLOAD,
    ),
    EventType(
        action="issue.qa_passed",
        resource_type=RESOURCE_TYPE_ISSUE,
        description="QA 门禁判定 pass",
        payload_fields=_GATE_PAYLOAD,
    ),
    EventType(
        action="issue.qa_rework",
        resource_type=RESOURCE_TYPE_ISSUE,
        description="QA 门禁判定 rework（打回）",
        payload_fields=_GATE_PAYLOAD,
    ),
    EventType(
        action="issue.reopened",
        resource_type=RESOURCE_TYPE_ISSUE,
        description="Issue 打回到 reopen",
        payload_fields=(
            _f("previous_status", "string", required=True),
            _f("new_status", "string", required=True),
            _f("policy", "string"),
            _f("authz_action", "string"),
            _f("reopened_by", "string"),
            _f("reason", "string"),
            _f("evidence_ref", "string"),
            _f("reopen_count", "integer"),
            _f("snapshot_before", "string"),
            _f("snapshot_after", "string"),
            _f("gates_invalidated", "boolean"),
        ),
    ),
    EventType(
        action="issue.done",
        resource_type=RESOURCE_TYPE_ISSUE,
        description="Issue 完成确认（-> done）",
        payload_fields=(
            _f("previous_status", "string", required=True),
            _f("policy", "string"),
            _f("verifier_uid", "string"),
            _f("authz_action", "string"),
            _f("confirmed_by", "string"),
            _f("evidence_ref", "string"),
            _f("verified_at_ms", "integer"),
            _f("snapshot_ref", "string"),
        ),
    ),
    EventType(
        action="issue.gate_policy_changed",
        resource_type=RESOURCE_TYPE_ISSUE,
        description="Issue 级 Review / QA 门禁策略覆盖变更",
        payload_fields=(
            _f("gate_key", "string", required=True),
            _f("from", "string"),
            _f("to", "string"),
            _f("actor", "string"),
            _f("config_operation", "string"),
            _f("reason", "string"),
        ),
    ),
    EventType(
        action="story.archived",
        resource_type=RESOURCE_TYPE_ISSUE,
        description="Issue 归档（收纳，不代表完成）",
        payload_fields=(
            _f("reason", "string"),
            _f("already_archived", "boolean"),
            _f("archived_from_status", "string"),
            _f("auto", "boolean"),
            _f("human_authorized", "boolean"),
            _f("completion_ready", "boolean"),
        ),
    ),
    # ── Task 生命周期（resource_type='task'）──────────────────────────────
    EventType(
        action="task.appended",
        resource_type=RESOURCE_TYPE_TASK,
        description="在 Issue 下追加一个 Task",
        payload_fields=(
            _f("task_id", "string", required=True),
            _f("task_key", "string"),
            _f("issue_id", "string", required=True),
            _f("phase_id", "string"),
            _f("title", "string", required=True),
            _f("assignee", "string"),
            _f("role_key", "string"),
            _f("depends_on", "array"),
            _f("issue_status_before", "string"),
            _f("issue_reopened", "boolean"),
            _f("authz_action", "string"),
        ),
    ),
    EventType(
        action="task.claimed",
        resource_type=RESOURCE_TYPE_TASK,
        description="Task 被领取（建立 active claim）",
        payload_fields=(
            _f("claim_id", "string", required=True),
            _f("lease_expires_at_ms", "integer"),
            _f("device_label", "string"),
        ),
    ),
    EventType(
        action="task.resolved",
        resource_type=RESOURCE_TYPE_TASK,
        description="Task 完成（progress / API complete / 验收通过路径）",
        payload_fields=(
            _f("previous_status", "string"),
            _f("from", "string"),
            _f("to", "string"),
            _f("summary", "string"),
            _f("actor", "string"),
            _f("source", "string"),
            _f("authz_action", "string"),
        ),
    ),
    EventType(
        action="task.cancelled",
        resource_type=RESOURCE_TYPE_TASK,
        description="Task 取消（需求不要了 / 范围移除）",
        payload_fields=_TASK_STOP_PAYLOAD,
    ),
    EventType(
        action="task.refused",
        resource_type=RESOURCE_TYPE_TASK,
        description="Task 拒绝（执行者不接受）",
        payload_fields=_TASK_STOP_PAYLOAD,
    ),
    EventType(
        action="task.dispatched",
        resource_type=RESOURCE_TYPE_TASK,
        description="Task 指派给执行者",
        payload_fields=(
            _f("from_uid", "string"),
            _f("to_uid", "string", required=True),
            _f("note", "string"),
        ),
    ),
    EventType(
        action="task.reassigned",
        resource_type=RESOURCE_TYPE_TASK,
        description="Task 改派（可继承 workspace / 撤销旧 claim）",
        payload_fields=(
            _f("from_uid", "string"),
            _f("to_uid", "string", required=True),
            _f("reason", "string"),
            _f("expired_claims", "array"),
            _f("handoff_commit", "string"),
            _f("inherited", "boolean"),
            _f("previous_workspace_id", "string"),
            _f("base_ref", "string"),
            _f("takeover_silent_for_ms", "integer"),
            _f("withdrawn", "array"),
        ),
    ),
    EventType(
        action="task.declined",
        resource_type=RESOURCE_TYPE_TASK,
        description="Task 被派遣对象拒绝",
        payload_fields=(
            _f("from_uid", "string"),
            _f("reason", "string"),
            _f("expired_claims", "array"),
        ),
    ),
    EventType(
        action="task.updated",
        resource_type=RESOURCE_TYPE_TASK,
        description="Task 标题编辑",
        payload_fields=(
            _f("task_id", "string", required=True),
            _f("issue_id", "string", required=True),
            _f("phase_id", "string"),
            _f("old_title", "string"),
            _f("new_title", "string"),
            _f("actor_uid", "string"),
            _f("source", "string"),
            _f("authz_action", "string"),
        ),
    ),
    EventType(
        action="claim.expired",
        resource_type=RESOURCE_TYPE_TASK,
        description="Task claim 租约过期",
        payload_fields=(
            _f("claim_id", "string", required=True),
            _f("expired_uid", "string"),
        ),
    ),
    EventType(
        action="claim.released",
        resource_type=RESOURCE_TYPE_TASK,
        description="Task claim 主动释放",
        payload_fields=(
            _f("claim_id", "string", required=True),
            _f("reason", "string"),
            _f("holder_uid", "string"),
            _f("note", "string"),
        ),
    ),
    EventType(
        action="claim.revoked",
        resource_type=RESOURCE_TYPE_TASK,
        description="Task claim 被撤权（账号撤权配套）",
        payload_fields=(
            _f("claim_id", "string", required=True),
            _f("holder_uid", "string"),
            _f("note", "string"),
        ),
    ),
    # ── 交付与验收（resource_type='delivery'）────────────────────────────
    EventType(
        action="delivery.submitted",
        resource_type=RESOURCE_TYPE_DELIVERY,
        description="Task 交付提交（生成 delivery manifest）",
        payload_fields=(
            _f("task_id", "string", required=True),
            _f("artifacts", "array"),
            _f("evidence_level", "string"),
            _f("manifest_digest", "string"),
            _f("note", "string"),
        ),
    ),
    EventType(
        action="acceptance.created",
        resource_type=RESOURCE_TYPE_DELIVERY,
        description="交付验收单创建",
        payload_fields=(
            _f("acceptance_id", "string", required=True),
            _f("task_id", "string"),
            _f("criteria_version", "string"),
            _f("assignee_uid", "string"),
            _f("submitted_by_uid", "string"),
            _f("superseded", "array"),
        ),
    ),
    EventType(
        action="acceptance.decided",
        resource_type=RESOURCE_TYPE_DELIVERY,
        description="验收结论（pass / fail）",
        payload_fields=(
            _f("acceptance_id", "string", required=True),
            _f("task_id", "string"),
            _f("criteria_version", "string"),
            _f("verdict", "string", required=True),
            _f("note", "string"),
            _f("submitter_uid", "string"),
        ),
    ),
    EventType(
        action="acceptance.superseded",
        resource_type=RESOURCE_TYPE_DELIVERY,
        description="旧验收单被新交付 / 新验收取代",
        payload_fields=(
            _f("acceptance_id", "string", required=True),
            _f("task_id", "string"),
            _f("assignee_uid", "string"),
            _f("previous_state", "string"),
            _f("reason", "string"),
        ),
    ),
    # ── 版本（resource_type='version'）───────────────────────────────────
    EventType(
        action="version.created",
        resource_type=RESOURCE_TYPE_VERSION,
        description="项目版本创建",
        payload_fields=(
            _f("name", "string", required=True),
            _f("semantic_version", "string"),
            _f("state", "string"),
        ),
    ),
    EventType(
        action="version.updated",
        resource_type=RESOURCE_TYPE_VERSION,
        description="项目版本字段更新",
        payload_fields=(_f("fields", "array"),),
    ),
    EventType(
        action="version.started",
        resource_type=RESOURCE_TYPE_VERSION,
        description="项目版本开始（state -> current）",
        payload_fields=(
            _f("from", "string"),
            _f("to", "string"),
        ),
    ),
    EventType(
        action="version.released",
        resource_type=RESOURCE_TYPE_VERSION,
        description="项目版本正式发布",
        payload_fields=(
            _f("counts", "object"),
            _f("target_issues", "array"),
            _f("blockers", "array"),
            _f("blocker_codes", "array"),
            _f("forced", "boolean"),
            _f("forced_by", "string"),
            _f("reason", "string"),
            _f("released_at_ms", "integer"),
            _f("released_by", "string"),
            _f("progress", "object"),
        ),
    ),
    EventType(
        action="version.archived",
        resource_type=RESOURCE_TYPE_VERSION,
        description="项目版本归档",
        payload_fields=(
            _f("from", "string"),
            _f("to", "string"),
            _f("open_issue_count", "integer"),
            _f("forced", "boolean"),
            _f("reason", "string"),
        ),
    ),
    # ── Sprint（resource_type='sprint'；时间承诺轴，与 Version 交付轴不合并）──
    EventType(
        action="sprint.created",
        resource_type=RESOURCE_TYPE_SPRINT,
        description="项目 Sprint 创建（一律从 planned 开始）",
        payload_fields=(
            _f("name", "string", required=True),
            _f("state", "string"),
            _f("starts_at_ms", "integer"),
            _f("ends_at_ms", "integer"),
            _f("goal", "string"),
        ),
    ),
    EventType(
        action="sprint.updated",
        resource_type=RESOURCE_TYPE_SPRINT,
        description="项目 Sprint 计划字段更新",
        payload_fields=(_f("fields", "array"),),
    ),
    EventType(
        action="sprint.started",
        resource_type=RESOURCE_TYPE_SPRINT,
        description="项目 Sprint 开始（state -> active）",
        payload_fields=(
            _f("from", "string"),
            _f("to", "string"),
        ),
    ),
    EventType(
        action="sprint.closed",
        resource_type=RESOURCE_TYPE_SPRINT,
        description="项目 Sprint 关闭（时间窗收口，不是发布 / 归档）",
        payload_fields=(
            _f("from", "string"),
            _f("to", "string"),
            _f("open_issue_count", "integer"),
            _f("forced", "boolean"),
            _f("reason", "string"),
        ),
    ),
    # ── 项目（resource_type='project'）───────────────────────────────────
    EventType(
        action="project.operating_mode_changed",
        resource_type=RESOURCE_TYPE_PROJECT,
        description="项目运行模式变更（solo / team）",
        payload_fields=(
            _f("from", "string"),
            _f("to", "string"),
        ),
    ),
    EventType(
        action="project.gate_policy_changed",
        resource_type=RESOURCE_TYPE_PROJECT,
        description="项目级 Review / QA 门禁开关变更",
        payload_fields=(
            _f("gate_key", "string", required=True),
            _f("from", "any"),
            _f("to", "any"),
            _f("required", "any"),
            _f("source", "string"),
            _f("effective", "any"),
            _f("actor", "string"),
            _f("reason", "string"),
        ),
    ),
    EventType(
        action="project.task_settings_changed",
        resource_type=RESOURCE_TYPE_PROJECT,
        description="项目 Task 设置变更",
        payload_fields=(
            _f("from", "any"),
            _f("to", "any"),
        ),
    ),
    EventType(
        action="project.display_name_changed",
        resource_type=RESOURCE_TYPE_PROJECT,
        description="项目显示名变更",
        payload_fields=(
            _f("actor", "string"),
            _f("old_display_name", "string"),
            _f("new_display_name", "string"),
            _f("reason", "string"),
        ),
    ),
    # ── 自定义字段值事件（0.7.1 · #260 M4）─────────────────────────────────
    # 值事件可触发规则（写入点 commands.py）；下面这些**刻意不登记**，它们仍写
    # domain_events / 审计，但不是规则触发器（custom-fields.md §8.2 / §9.6）：
    #   field.def_created / field.def_updated / field.def_archived
    #   field.project_selection_changed / identity.attribute_changed
    EventType(
        action="issue.custom_field_changed",
        resource_type=RESOURCE_TYPE_ISSUE,
        description="Issue 自定义字段值变更（set / clear，payload 带 source；0.7.1 · #260 M4）",
        payload_fields=_CUSTOM_FIELD_CHANGED_PAYLOAD,
    ),
    EventType(
        action="task.custom_field_changed",
        resource_type=RESOURCE_TYPE_TASK,
        description="Task 自定义字段值变更（set / clear，payload 带 source；0.7.1 · #260 M4）",
        payload_fields=_CUSTOM_FIELD_CHANGED_PAYLOAD,
    ),
)

#: action -> 目录条目（只读索引）。重复登记是代码 bug ⇒ 立即抛，不静默覆盖。
_BY_ACTION: dict[str, EventType] = {}
for _entry in EVENT_TYPES:
    if _entry.action in _BY_ACTION:
        raise RuntimeError(f"duplicate automation event catalog entry: {_entry.action}")
    _BY_ACTION[_entry.action] = _entry

#: 目录里登记的全部 action（规则 trigger 的合法精确值集合）。
EVENT_ACTIONS: frozenset[str] = frozenset(_BY_ACTION)


def list_event_types() -> tuple[EventType, ...]:
    """目录全部条目（按登记顺序；只读）。"""
    return EVENT_TYPES


def get_event_type(action: Any) -> EventType | None:
    """按 action 精确查目录；未登记 / 非字符串 ⇒ ``None``。"""
    if not isinstance(action, str):
        return None
    return _BY_ACTION.get(action.strip())


def is_registered(action: Any) -> bool:
    """action 是否已登记在 v1 事件目录里。"""
    return get_event_type(action) is not None


def catalog() -> list[dict[str, Any]]:
    """目录的对外投影（``GET /v1/automation/event-types`` 的数据源）。"""
    return [entry.to_dict() for entry in EVENT_TYPES]


def matching_event_types(pattern: str) -> list[str]:
    """一条 glob 模式命中目录里的哪些 action（按目录顺序；无命中 ⇒ ``[]``）。

    用于配置校验：§4.1「glob 模式必须至少匹配一个目录事件」—— 拼错的事件名不会
    变成「永不触发的规则」。匹配语义与订阅同源（:func:`subscriptions.pattern_matches`）。
    """
    text = str(pattern or "")
    if not text:
        return []
    return [entry.action for entry in EVENT_TYPES if pattern_matches(text, entry.action)]


def normalize_event(event: Any) -> dict[str, Any]:
    """把一条 ``domain_events`` 行规范化为只读事件信封（§4.2）。

    接受 :class:`shepherd.flow.events.DomainEvent` 或等价 Mapping（``action`` /
    ``resource_type`` / ``resource_id`` / ``payload`` …）。返回形状：

    ``event_id`` / ``event_type`` / ``schema_version`` / ``occurred_at_ms`` /
    ``project_id`` / ``actor_uid`` / ``actor_agent`` / ``on_behalf`` /
    ``resource_type`` / ``resource_id`` / ``before_rev`` / ``after_rev`` /
    ``payload``（深拷贝的只读副本）。

    只做形状归一，不查目录、不读投影、不判条件 —— 未知 action 也照样成信封
    （runner 用 :func:`is_registered` 决定是否可触发；目录外事件不进规则匹配）。
    """
    payload = _event_attr(event, "payload", {})
    if isinstance(payload, Mapping):
        payload = dict(payload)
    elif payload is None:
        payload = {}
    else:
        payload = {"value": payload}
    return {
        "event_id": _int(_event_attr(event, "id", 0)),
        "event_type": str(_event_attr(event, "action", "") or ""),
        "schema_version": SCHEMA_VERSION,
        "occurred_at_ms": _int(_event_attr(event, "occurred_at_ms", 0)),
        "project_id": str(_event_attr(event, "project_id", "") or ""),
        "actor_uid": str(_event_attr(event, "actor_uid", "") or ""),
        "actor_agent": str(_event_attr(event, "actor_agent", "") or ""),
        "on_behalf": str(_event_attr(event, "on_behalf", "") or ""),
        "resource_type": str(_event_attr(event, "resource_type", "") or ""),
        "resource_id": str(_event_attr(event, "resource_id", "") or ""),
        "before_rev": _opt_int(_event_attr(event, "before_rev", None)),
        "after_rev": _opt_int(_event_attr(event, "after_rev", None)),
        "payload": payload,
    }


def is_automation_actor(actor_uid: Any) -> bool:
    """actor_uid 是否自动化执行主体（``automation:<rule_id>``；v1 防级联判据）。"""
    return str(actor_uid or "").startswith(ACTOR_PREFIX)


def _event_attr(event: Any, name: str, default: Any = None) -> Any:
    if isinstance(event, Mapping):
        return event.get(name, default)
    return getattr(event, name, default)


def _int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _opt_int(value: Any) -> int | None:
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def payload_field_names(action: str) -> set[str]:
    """某事件的 payload 公开字段名集合（空集 = 未登记或未声明字段）。"""
    entry = get_event_type(action)
    if entry is None:
        return set()
    return {field.name for field in entry.payload_fields}


def actions_matching(patterns: Sequence[str]) -> list[str]:
    """多条 trigger 模式展开成去重保序的 action 列表（配置校验 / 文档用）。"""
    out: list[str] = []
    seen: set[str] = set()
    for pattern in patterns or ():
        for action in matching_event_types(str(pattern)):
            if action not in seen:
                seen.add(action)
                out.append(action)
    return out


__all__ = [
    "ACTOR_PREFIX",
    "EVENT_ACTIONS",
    "EVENT_TYPES",
    "RESOURCE_TYPE_DELIVERY",
    "RESOURCE_TYPE_ISSUE",
    "RESOURCE_TYPE_PROJECT",
    "RESOURCE_TYPE_SPRINT",
    "RESOURCE_TYPE_TASK",
    "RESOURCE_TYPE_VERSION",
    "SCHEMA_VERSION",
    "EventType",
    "PayloadField",
    "actions_matching",
    "catalog",
    "get_event_type",
    "is_automation_actor",
    "is_registered",
    "list_event_types",
    "matching_event_types",
    "normalize_event",
    "payload_field_names",
]
