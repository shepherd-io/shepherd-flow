"""0.7.0 · #432 M2 / M3 · 自动化动作执行器与分发注册表。

真源：``docs/design/event-automation.md`` §7（动作闭集 / 执行顺序 / 失败语义）与
``docs/design/event-automation-v1.md`` §7.1（v1 核心三动作）/ §7.2（M3 三动作）。

结构
----

- **注册表**：``ACTION_HANDLERS``（动作类型 → 处理函数）。M2 登记 v1 的核心三动作
  （``set_target_version`` / ``assign`` / ``transition``）；M3 登记另外三个
  （``append_task`` / ``notify`` / ``archive``）—— runner / 审计 / 幂等 / 事务边界
  一行没改，这就是「给 M3 留好的接口」。
- **分发**：:func:`execute_action` 拿动作对象 → 查处理函数 → 用**自动化主体凭据**
  （``automation:<rule_id>``，带执行授权快照）调用**现有命令层**。绝不直接写表
  （``notify`` 例外：它只写内核事件账本 ``domain_events`` 一条 ``automation.notify_requested``，
  不碰业务表、不做网络发送）。
- **计划**（dry-run / 失败预判）：:func:`plan_action` 只读评估「这个动作现在执行会不会
  成功、会被哪道门挡住」，不执行、不写库、不动游标。

失败语义（§7.3）
---------------

任一动作失败 ⇒ 抛 :class:`ActionError`（稳定 ``code`` + ``message`` + 细节），runner
回滚整笔事务并写一条 ``failed`` run。动作按声明顺序执行，前一步成功下一步才跑。

``transition`` 的两道门
-----------------------

1. **effect 门禁**（本模块）：按目标 Issue 的 ``workflow_policy_key`` 快照解析当前状态到
   ``to_status`` 的唯一迁移边；``effect`` 不在 ``start`` / ``normal`` / ``resolve`` ⇒
   ``automation_effect_forbidden``（403）。**不回落**项目当前 binding，也不直接写
   ``issues.status``。
2. **命令层授权**（``commands._verify`` → ``automation_principal``）：非门禁 effect
   （``start`` / ``normal`` / ``resolve``）由被启用规则的独立 grant 在
   ``task:update_status`` 一级通过（等价维护者档，**不查策略矩阵的 ``allowed_roles`` /
   ``allow_any_developer``**；自动化不继承项目 / Issue 角色）。门禁类 effect 在命令层对应
   ``issue:gate_decide``，不在自动化的允许动作表内 —— 即使第一道门被绕过，第二道也过不去。

M3 三动作的边界（§7.2）
----------------------

- ``append_task``：调 ``flow.commands.append_task``（角色 / 预设 / 自动 reopen / 终态拒绝
  原样生效）。``description`` 落 ``flow_tasks.metadata.description``。
- ``notify``：只写 ``automation.notify_requested`` 事件（账本 only）；接收人运行时再核
  一次「仍是本项目有效成员」，不是 ⇒ ``automation_notify_invalid``（整笔回滚）。因为不调
  命令层，授权核对（规则仍启用 / revision 一致 / 动作已声明 / 项目一致）由本模块显式调用
  :func:`automation_principal.verify` 完成。
- ``archive``：调 ``flow.commands.archive``（归档守卫 / 完成条件 / 门禁原样生效）。自动化
  不是人类 ⇒ 只有 ``done`` 的 Issue 能自动归档；其它状态被
  ``human_authorization_required`` 拒（§7.2「仍受归档守卫和完成条件约束」）。
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from typing import Any, Callable, Mapping

from shepherd.flow import automation_actions as action_model
from shepherd.flow import automation_context as context_model
from shepherd.flow import automation_errors as auto_errors
from shepherd.flow import automation_principal as principal_model
from shepherd.flow import automation_rules as rule_model
from shepherd.flow import events as flow_events
from shepherd.flow import field_selection
from shepherd.flow import lifecycle_actions as flow_lifecycle
from shepherd.flow import status_policy
from shepherd.flow import task_lifecycle as task_lifecycle_store

#: 自动化动作特有的稳定码（``automation_*`` 族；都进 ``_HTTP_STATUS`` 403/409）。
CODE_AUTOMATION_RESOURCE_UNRESOLVED = "automation_resource_unresolved"
CODE_AUTOMATION_TRANSITION_UNAVAILABLE = "automation_transition_unavailable"
CODE_AUTOMATION_TRANSITION_AMBIGUOUS = "automation_transition_ambiguous"
CODE_AUTOMATION_ACTION_UNSUPPORTED = "automation_action_unsupported"
CODE_AUTOMATION_ACTION_FAILED = "automation_action_failed"
#: ``notify`` 动作自身校验失败（``details.reason`` 指明具体哪一条：接收人非成员 / 太长 /
#: 空数组 / 账本不可用）。只在 run log 里出现（动作不经过 HTTP）。
CODE_AUTOMATION_NOTIFY_INVALID = "automation_notify_invalid"

#: 项目成员表（``notify`` 接收人运行时核对用）。
TABLE_MEMBERS = "project_members"

#: v1 允许自动执行的 transition effect（与 ``automation_actions.ALLOWED_TRANSITION_EFFECTS`` 同源）。
ALLOWED_TRANSITION_EFFECTS: frozenset[str] = action_model.ALLOWED_TRANSITION_EFFECTS

#: effect → 内核命令入口（``transition_issue`` 的 actionKey）。非门禁 effect 的固定目标状态
#: 由 ``status_policy.EFFECT_TARGET_STATUS`` 给出：命令层那条路径写的就是这个状态。
_EFFECT_COMMAND_ACTION: dict[str, str] = {
    status_policy.EFFECT_START: "start",
    status_policy.EFFECT_RESOLVE: "resolve",
}


class ActionError(RuntimeError):
    """一个动作失败（稳定 ``code`` + 可读 message + 结构化细节）。"""

    def __init__(self, code: str, message: str = "", **details: Any) -> None:
        super().__init__(message or code)
        self.code = str(code or CODE_AUTOMATION_ACTION_FAILED)
        self.message = str(message or code)
        self.details = dict(details)

    def to_dict(self) -> dict[str, Any]:
        return {"code": self.code, "message": self.message, "details": dict(self.details)}


@dataclass(frozen=True)
class ActionContext:
    """一次动作执行所需的全部上下文（一个 run 内共享同一个连接与事务）。"""

    conn: sqlite3.Connection
    project_id: str
    rule_id: str
    rule_revision: int
    run_id: str
    event: Mapping[str, Any]
    issue_id: str
    task_id: str
    now_ms: int
    #: 触发动作的动作序号（幂等键 ``automation:<run_id>:<index>`` 用）。
    action_index: int = 0


ActionHandler = Callable[[ActionContext, Mapping[str, Any]], dict[str, Any]]

#: 动作类型 → 处理函数（M3 直接在这里登记）。顺序即登记顺序。
ACTION_HANDLERS: dict[str, ActionHandler] = {}


def register_action(action_type: str, handler: ActionHandler) -> None:
    """登记一个动作处理函数（M3 扩展点；重复登记是代码 bug ⇒ 立即抛）。"""
    key = str(action_type or "").strip()
    if key not in action_model.ACTION_TYPES:
        raise ValueError(f"unknown automation action type: {action_type!r}")
    if key in ACTION_HANDLERS:
        raise ValueError(f"automation action already registered: {key}")
    ACTION_HANDLERS[key] = handler


def handler_for(action_type: str) -> ActionHandler | None:
    return ACTION_HANDLERS.get(str(action_type or "").strip())


def registered_actions() -> tuple[str, ...]:
    return tuple(ACTION_HANDLERS)


def _require_issue(ctx: ActionContext, action_type: str) -> str:
    if not ctx.issue_id:
        raise ActionError(
            CODE_AUTOMATION_RESOURCE_UNRESOLVED,
            f"动作 {action_type} 需要事件指向一个 Issue（resource_type="
            f"{ctx.event.get('resource_type')!r} resource_id={ctx.event.get('resource_id')!r}）",
            action_type=action_type,
            resource_type=str(ctx.event.get("resource_type") or ""),
            resource_id=str(ctx.event.get("resource_id") or ""),
        )
    return ctx.issue_id


def _idempotency_key(ctx: ActionContext) -> str:
    """§7.3：每个动作的幂等键 ``automation:<run_id>:<action_index>``（重放复用同一把）。"""
    return f"automation:{ctx.run_id}:{int(ctx.action_index)}"


def _issue_status(conn: sqlite3.Connection, issue_id: str) -> str | None:
    """只读取 Issue 当前状态（不存在 / 缺表 ⇒ ``None``；不抛）。"""
    row = context_model.read_issue_row(conn, issue_id)
    if row is None:
        return None
    try:
        return str(row["status"] or "").strip().lower()
    except (KeyError, IndexError, TypeError):
        return ""


def _credential(ctx: ActionContext, action_type: str) -> Any:
    return principal_model.credential_for(
        ctx.rule_id,
        rule_revision=ctx.rule_revision,
        action_type=action_type,
        action_index=int(ctx.action_index),
    )


def _command_failure(result: Any, action_type: str) -> ActionError:
    """把命令层的 ``CommandResult`` 失败翻成 :class:`ActionError`（码与细节原样带出）。"""
    data = result.data if isinstance(result.data, dict) else {}
    message = str(data.get("message") or data.get("reason") or result.code or action_type)
    details: dict[str, Any] = {}
    for key in (
        "reason",
        "failed_level",
        "field",
        "field_key",
        "policy_key",
        "transition_key",
        "issue_id",
        "status",
        "current_revision",
    ):
        if key in data and data[key] not in (None, ""):
            details[key] = data[key]
    details.setdefault("http_status", int(result.http_status or 0))
    return ActionError(result.code or CODE_AUTOMATION_ACTION_FAILED, message, **details)


def _result_summary(result: Any) -> dict[str, Any]:
    data = result.data if isinstance(result.data, dict) else {}
    return {
        "revision": int(result.revision or 0) if result.revision is not None else None,
        "changed": bool(data.get("changed")) if "changed" in data else None,
        "http_status": int(result.http_status or 0),
    }


# ── v1 核心三动作 ─────────────────────────────────────────────────────────


def _run_set_target_version(ctx: ActionContext, action: Mapping[str, Any]) -> dict[str, Any]:
    """``set_target_version``：调 ``flow.commands.set_target_version``（不直接写表）。"""
    from shepherd.flow import commands as flow_commands

    issue_id = _require_issue(ctx, action_model.ACTION_SET_TARGET_VERSION)
    version_id = str(action.get("version_id") or "").strip()
    result = flow_commands.set_target_version(
        _credential(ctx, action_model.ACTION_SET_TARGET_VERSION),
        issue_id=issue_id,
        version_id=version_id,
        idempotency_key=_idempotency_key(ctx),
        conn=ctx.conn,
        now_ms=ctx.now_ms,
    )
    if not result.ok:
        raise _command_failure(result, action_model.ACTION_SET_TARGET_VERSION)
    return {
        "type": action_model.ACTION_SET_TARGET_VERSION,
        "ok": True,
        "issue_id": issue_id,
        "version_id": version_id,
        **_result_summary(result),
    }


def _run_assign(ctx: ActionContext, action: Mapping[str, Any]) -> dict[str, Any]:
    """``assign``：调 ``flow.commands.assign_issue``（不碰状态，v1 不允许撤销）。"""
    from shepherd.flow import commands as flow_commands

    issue_id = _require_issue(ctx, action_model.ACTION_ASSIGN)
    assignee_uid = str(action.get("assignee_uid") or "").strip()
    result = flow_commands.assign_issue(
        _credential(ctx, action_model.ACTION_ASSIGN),
        issue_id=issue_id,
        assignee_uid=assignee_uid,
        reason="automation rule",
        idempotency_key=_idempotency_key(ctx),
        conn=ctx.conn,
        now_ms=ctx.now_ms,
    )
    if not result.ok:
        raise _command_failure(result, action_model.ACTION_ASSIGN)
    data = result.data if isinstance(result.data, dict) else {}
    return {
        "type": action_model.ACTION_ASSIGN,
        "ok": True,
        "issue_id": issue_id,
        "assignee_uid": str(data.get("assignee") or assignee_uid),
        **_result_summary(result),
    }


def resolve_transition_edge(
    conn: sqlite3.Connection, issue_id: str, to_status: str
) -> status_policy.Transition:
    """按目标 Issue 的**策略快照**解析「当前状态 → ``to_status``」的唯一迁移边（§7.1 / §12）。

    - 目标 Issue 不存在 ⇒ ``automation_resource_unresolved``；
    - 策略坏配置（``PolicyError``）⇒ ``workflow_config_invalid``（fail closed，不回落默认）；
    - 没有这条边 ⇒ ``automation_transition_unavailable``；
    - 多条边 ⇒ ``automation_transition_ambiguous``（不猜第一条）；
    - effect 不在 ``start`` / ``normal`` / ``resolve`` ⇒ ``automation_effect_forbidden``（403）。
    """
    row = context_model.read_issue_row(conn, issue_id)
    if row is None:
        raise ActionError(
            CODE_AUTOMATION_RESOURCE_UNRESOLVED,
            f"Issue 不存在：{issue_id}",
            issue_id=issue_id,
        )
    current_status = str(row["status"] or "").strip().lower()
    target = str(to_status or "").strip().lower()
    try:
        policy = status_policy.load_policy_for_row(conn, row)
    except status_policy.PolicyError as exc:
        raise ActionError(exc.code, str(exc), policy_error=dict(exc.detail)) from exc
    candidates = [
        transition
        for transition in policy.transitions
        if transition.from_status == current_status and transition.to_status == target
    ]
    if not candidates:
        raise ActionError(
            CODE_AUTOMATION_TRANSITION_UNAVAILABLE,
            f"策略 {policy.policy_key} 在状态 {current_status or '-'} 上到 {target or '-'} 没有迁移边",
            issue_id=issue_id,
            policy_key=policy.policy_key,
            from_status=current_status,
            to_status=target,
        )
    if len(candidates) > 1:
        raise ActionError(
            CODE_AUTOMATION_TRANSITION_AMBIGUOUS,
            f"策略 {policy.policy_key} 在 {current_status}→{target} 上有多条迁移边",
            issue_id=issue_id,
            policy_key=policy.policy_key,
            from_status=current_status,
            to_status=target,
            candidates=[item.transition_key for item in candidates],
        )
    transition = candidates[0]
    if transition.effect not in ALLOWED_TRANSITION_EFFECTS:
        raise ActionError(
            auto_errors.CODE_AUTOMATION_EFFECT_FORBIDDEN,
            f"effect={transition.effect} 不允许自动化执行（v1 只允许 start / normal / resolve）",
            issue_id=issue_id,
            policy_key=policy.policy_key,
            transition_key=transition.transition_key,
            effect=transition.effect,
            from_status=current_status,
            to_status=target,
            http_status=403,
        )
    fixed_target = status_policy.EFFECT_TARGET_STATUS.get(transition.effect)
    if fixed_target and fixed_target != target:
        raise ActionError(
            CODE_AUTOMATION_TRANSITION_UNAVAILABLE,
            f"effect={transition.effect} 的内核命令只写目标状态 {fixed_target}，与 {target} 不符",
            issue_id=issue_id,
            policy_key=policy.policy_key,
            transition_key=transition.transition_key,
            effect=transition.effect,
            to_status=target,
        )
    return transition


def _run_transition(ctx: ActionContext, action: Mapping[str, Any]) -> dict[str, Any]:
    """``transition``：effect 门禁 → 现有命令层入口（``transition_issue`` / ``normal_transition``）。"""
    from shepherd.flow import commands as flow_commands

    issue_id = _require_issue(ctx, action_model.ACTION_TRANSITION)
    to_status = str(action.get("to_status") or "").strip().lower()
    reason = str(action.get("reason") or "").strip()
    transition = resolve_transition_edge(ctx.conn, issue_id, to_status)
    credential = _credential(ctx, action_model.ACTION_TRANSITION)
    common: dict[str, Any] = {
        "issue_id": issue_id,
        "reason": reason,
        "idempotency_key": _idempotency_key(ctx),
        "conn": ctx.conn,
        "now_ms": ctx.now_ms,
    }
    command_action = _EFFECT_COMMAND_ACTION.get(transition.effect)
    if command_action is not None:
        result = flow_commands.transition_issue(
            credential, action=command_action, **common
        )
    else:
        # effect=normal ⇒ 自定义迁移入口（按稳定 transition_key）
        result = flow_commands.normal_transition(
            credential, transition_key=transition.transition_key, **common
        )
    if not result.ok:
        raise _command_failure(result, action_model.ACTION_TRANSITION)
    data = result.data if isinstance(result.data, dict) else {}
    return {
        "type": action_model.ACTION_TRANSITION,
        "ok": True,
        "issue_id": issue_id,
        "to_status": str(data.get("status") or to_status),
        "transition_key": transition.transition_key,
        "effect": transition.effect,
        "policy_key": transition.policy_key,
        **_result_summary(result),
    }


register_action(action_model.ACTION_SET_TARGET_VERSION, _run_set_target_version)
register_action(action_model.ACTION_ASSIGN, _run_assign)
register_action(action_model.ACTION_TRANSITION, _run_transition)


# ── M3 三动作：append_task / notify / archive ─────────────────────────────


def _run_append_task(ctx: ActionContext, action: Mapping[str, Any]) -> dict[str, Any]:
    """``append_task``：调 ``flow.commands.append_task``（角色 / 预设 / 终态拒绝原样生效）。"""
    from shepherd.flow import commands as flow_commands

    issue_id = _require_issue(ctx, action_model.ACTION_APPEND_TASK)
    title = str(action.get("title") or "").strip()
    description = str(action.get("description") or "").strip()
    role_key = str(action.get("role_key") or "").strip()
    assignee_uid = str(action.get("assignee_uid") or "").strip()
    result = flow_commands.append_task(
        _credential(ctx, action_model.ACTION_APPEND_TASK),
        issue_id=issue_id,
        title=title,
        description=description,
        role_key=role_key,
        # 自动化规则的参数名是 ``assignee_uid``，命令层的叫 ``assignee``（同一件事）
        assignee=assignee_uid,
        idempotency_key=_idempotency_key(ctx),
        conn=ctx.conn,
        now_ms=ctx.now_ms,
    )
    if not result.ok:
        raise _command_failure(result, action_model.ACTION_APPEND_TASK)
    data = result.data if isinstance(result.data, dict) else {}
    summary: dict[str, Any] = {
        "type": action_model.ACTION_APPEND_TASK,
        "ok": True,
        "issue_id": issue_id,
        "task_id": str(data.get("task_id") or ""),
        "task_key": str(data.get("task_key") or ""),
        "phase_id": str(data.get("phase_id") or ""),
        "title": str(data.get("title") or title),
        "status": str(data.get("status") or ""),
        "assignee": str(data.get("assignee") or ""),
        "role_key": str(data.get("role_key") or ""),
        "issue_status": str(data.get("issue_status") or ""),
        "reopened": bool(data.get("reopened")),
        "authz_action": str(data.get("authz_action") or ""),
        **_result_summary(result),
    }
    if description:
        summary["description"] = description
    return summary


def _notify_fail(reason: str, message: str, **details: Any) -> ActionError:
    return ActionError(
        CODE_AUTOMATION_NOTIFY_INVALID, message, reason=reason, **details
    )


def _project_member_roles(conn: sqlite3.Connection, project_id: str) -> dict[str, str]:
    """项目**有效**成员 uid → 项目角色（``revoked_at_ms IS NULL``；读失败 ⇒ ``{}``，fail closed）。"""
    pid = str(project_id or "").strip()
    if not pid:
        return {}
    try:
        rows = conn.execute(
            f"SELECT uid, role FROM {TABLE_MEMBERS}"
            " WHERE project_id = ? AND revoked_at_ms IS NULL",
            (pid,),
        ).fetchall()
    except sqlite3.Error:
        return {}
    out: dict[str, str] = {}
    for row in rows:
        uid = str(row[0] or "").strip()
        if uid:
            out[uid] = str(row[1] or "").strip()
    return out


def _notify_recipients(action: Mapping[str, Any]) -> list[str]:
    raw = action.get("recipient_uids")
    if not isinstance(raw, (list, tuple)):
        raise _notify_fail("recipient_uids_not_array", "recipient_uids 必须是 uid 数组")
    out: list[str] = []
    for item in raw:
        uid = str(item or "").strip()
        if not uid:
            raise _notify_fail("recipient_uid_empty", "recipient_uids 不能含空 uid")
        if uid not in out:
            out.append(uid)
    if len(out) < action_model.NOTIFY_RECIPIENTS_MIN:
        raise _notify_fail(
            "recipient_uids_too_few",
            f"recipient_uids 至少 {action_model.NOTIFY_RECIPIENTS_MIN} 项",
        )
    if len(out) > action_model.NOTIFY_RECIPIENTS_MAX:
        raise _notify_fail(
            "recipient_uids_too_many",
            f"recipient_uids 最多 {action_model.NOTIFY_RECIPIENTS_MAX} 项",
            max_items=action_model.NOTIFY_RECIPIENTS_MAX,
            actual_items=len(out),
        )
    return out


def _notify_text(action: Mapping[str, Any], field: str, limit: int) -> str:
    value = str(action.get(field) or "").strip()
    if not value:
        raise _notify_fail(f"{field}_required", f"notify.{field} 必填")
    if len(value) > limit:
        raise _notify_fail(
            f"{field}_too_long",
            f"notify.{field} 超过 {limit} 字符",
            field=field,
            max_length=limit,
            actual_length=len(value),
        )
    return value


def _run_notify(ctx: ActionContext, action: Mapping[str, Any]) -> dict[str, Any]:
    """``notify``：只写一条内核 ``automation.notify_requested`` 事件（**不做任何网络发送**）。

    边界（设计 §7.2）：

    - 账本 only：只 ``INSERT`` 一条 ``domain_events``，不碰业务表、不调平台 / 桥 / 网络；
    - 接收人运行时再核一次「仍是本项目有效成员」（配置校验之后可能被吊销）—— 不是 ⇒
      整笔回滚（``automation_notify_invalid`` / ``reason=recipient_not_member``）；
    - 幂等键 ``automation:<run_id>:<index>`` 写进事件行：同一 run / 动作重放不会多一条；
    - 事件 actor 是 ``automation:<rule_id>``（runner 不处理该前缀的事件 ⇒ 不会级联触发规则）；
    - 本动作**不调命令层**，所以授权核对（规则仍启用 / revision 一致 / 动作已声明 / 项目
      一致）在这里显式调 :func:`automation_principal.verify` 复核一次。
    """
    principal = principal_model.verify(
        _credential(ctx, action_model.ACTION_NOTIFY),
        ctx.conn,
        now_ms=ctx.now_ms,
        project_id=ctx.project_id,
        action="",
    )
    if not principal.verified:
        denial = principal_model.denial_details(principal)
        # ``denial_details`` 带着给 ``CommandResult.data`` 用的 ``message`` 键；``ActionError``
        # 的 message 是位置参数，所以先取出来、剩下的当 details（不炸 TypeError）。
        denial_message = str(denial.pop("message", "") or "automation principal denied")
        raise ActionError(
            principal_model.CODE_AUTOMATION_PRINCIPAL_DENIED,
            denial_message,
            **denial,
        )
    recipients = _notify_recipients(action)
    title = _notify_text(action, "title", action_model.NOTIFY_TITLE_MAX_LEN)
    message = _notify_text(action, "message", action_model.NOTIFY_MESSAGE_MAX_LEN)
    members = _project_member_roles(ctx.conn, ctx.project_id)
    missing = [uid for uid in recipients if uid not in members]
    if missing:
        raise _notify_fail(
            "recipient_not_member",
            f"通知接收人不是本项目有效成员：{', '.join(missing)}",
            recipient_uids=missing,
            project_id=ctx.project_id,
        )
    idempotency_key = _idempotency_key(ctx)
    event_id = flow_events.append(
        flow_events.DomainEvent(
            action=rule_model.ACTION_NOTIFY_REQUESTED,
            resource_type=str(ctx.event.get("resource_type") or "issue"),
            resource_id=str(
                ctx.event.get("resource_id") or ctx.issue_id or ctx.task_id or ctx.rule_id
            ),
            actor_uid=principal_model.principal_uid(ctx.rule_id),
            actor_agent="automation",
            project_id=ctx.project_id,
            idempotency_key=idempotency_key,
            payload={
                "rule_id": ctx.rule_id,
                "rule_revision": int(ctx.rule_revision),
                "run_id": ctx.run_id,
                "action_index": int(ctx.action_index),
                "source_event_id": int(ctx.event.get("event_id") or 0),
                "source_event_action": str(ctx.event.get("event_type") or ""),
                "issue_id": ctx.issue_id,
                "task_id": ctx.task_id,
                "recipient_uids": recipients,
                "title": title,
                "message": message,
                # 明确写死：这一条只是「请求」，投递由桥 / 订阅消费者负责（内核不发消息）
                "delivery": "ledger_only",
            },
            occurred_at_ms=int(ctx.now_ms),
        ),
        conn=ctx.conn,
    )
    if event_id is None:
        raise _notify_fail(
            "notify_event_unavailable",
            "事件账本不可用（domain_events 缺表或写失败），通知请求未登记",
        )
    return {
        "type": action_model.ACTION_NOTIFY,
        "ok": True,
        "event_id": int(event_id),
        "event_action": rule_model.ACTION_NOTIFY_REQUESTED,
        "recipient_uids": recipients,
        "title": title,
        "delivery": "ledger_only",
        "idempotency_key": idempotency_key,
    }


def _run_archive(ctx: ActionContext, action: Mapping[str, Any]) -> dict[str, Any]:
    """``archive``：调 ``flow.commands.archive``（归档守卫 / 完成条件 / 门禁原样生效）。

    自动化不是人类 ⇒ ``flow_lifecycle.archive_issue`` 只对 ``done`` 自动归档；其它状态被
    ``human_authorization_required`` 拒（提前归档要人类授权，智能体不能自己收口）。
    """
    from shepherd.flow import commands as flow_commands

    issue_id = _require_issue(ctx, action_model.ACTION_ARCHIVE)
    reason = str(action.get("reason") or "").strip()
    result = flow_commands.archive(
        _credential(ctx, action_model.ACTION_ARCHIVE),
        story_id=issue_id,
        reason=reason,
        idempotency_key=_idempotency_key(ctx),
        conn=ctx.conn,
        now_ms=ctx.now_ms,
    )
    if not result.ok:
        raise _command_failure(result, action_model.ACTION_ARCHIVE)
    data = result.data if isinstance(result.data, dict) else {}
    return {
        "type": action_model.ACTION_ARCHIVE,
        "ok": True,
        "issue_id": issue_id,
        "status": str(data.get("status") or flow_lifecycle.STATUS_ARCHIVED),
        "archived_from_status": str(data.get("archived_from_status") or ""),
        "archive_reason": str(data.get("archive_reason") or ""),
        "archived_by": str(data.get("archived_by") or ""),
        "legacy_archived": bool(data.get("legacy_archived")),
        "auto": bool(data.get("auto")),
        "completion_ready": bool(data.get("completion_ready")),
        **_result_summary(result),
    }


register_action(action_model.ACTION_APPEND_TASK, _run_append_task)
register_action(action_model.ACTION_NOTIFY, _run_notify)
register_action(action_model.ACTION_ARCHIVE, _run_archive)


# ── 0.7.1 · #260 M4b：set_custom_field ────────────────────────────────────


def _custom_field_landing(
    event: Mapping[str, Any], *, issue_id: str, task_id: str
) -> tuple[str, str]:
    """触发事件 ⇒ ``set_custom_field`` 落点 ``(entity_type, entity_id)``（§8.4）。

    落点由**触发事件的资源类型**决定：``task`` ⇒ Task；Issue 侧（``issue`` / ``story``）⇒
    Issue。其余资源类型（``delivery`` / ``version`` / ``project`` / 未知）推不出唯一落点 ⇒
    fail closed（``automation_resource_unresolved``），不猜一个「随便哪个实体」。
    """
    resource_type = str(event.get("resource_type") or "").strip().lower()
    resource_id = str(event.get("resource_id") or "").strip()
    if resource_type == "task":
        if task_id:
            return "task", task_id
    elif resource_type in ("issue", "story"):
        if issue_id:
            return "issue", issue_id
    else:
        raise ActionError(
            CODE_AUTOMATION_RESOURCE_UNRESOLVED,
            f"set_custom_field 无法从事件资源类型推导落点：resource_type="
            f"{resource_type or '-'}（只有 issue / task 侧事件支持）",
            resource_type=resource_type,
            resource_id=resource_id,
        )
    raise ActionError(
        CODE_AUTOMATION_RESOURCE_UNRESOLVED,
        f"set_custom_field 的落点实体不存在（resource_type={resource_type!r} "
        f"resource_id={resource_id!r}）",
        resource_type=resource_type,
        resource_id=resource_id,
    )


def _run_set_custom_field(ctx: ActionContext, action: Mapping[str, Any]) -> dict[str, Any]:
    """``set_custom_field``：按落点实体调 ``set_issue_custom_field`` / ``set_task_custom_field``。

    - 落点由 ``ctx.event['resource_type']`` 推导（``task`` ⇒ Task；Issue 侧 ⇒ Issue）；
    - 只走命令层（不直接写 ``field_values`` / ``field_events`` / ``domain_events``）：命令层在
      同一事务内再判一次字段可用性（未归档 + ``applies_to`` 覆盖落点 + 项目已选择）与值的
      类型 / 枚举 / ``validation_json``；任何一项不满足 ⇒ 动作失败、整笔回滚（不部分写）；
    - ``value: null`` ⇒ 清除（删行 + ``clear`` 值事件 + 领域事件 ``cleared=true``）；
    - 写值 ``source='automation'``，actor 是 ``automation:<rule_id>`` ⇒ 事件不级联触发规则。
    """
    from shepherd.flow import commands as flow_commands

    entity_type, entity_id = _custom_field_landing(
        ctx.event, issue_id=ctx.issue_id, task_id=ctx.task_id
    )
    field_key = str(action.get("field_key") or "").strip()
    value = action.get("value")
    credential = _credential(ctx, action_model.ACTION_SET_CUSTOM_FIELD)
    common: dict[str, Any] = {
        "field_key": field_key,
        "value": value,
        "idempotency_key": _idempotency_key(ctx),
        "conn": ctx.conn,
        "now_ms": ctx.now_ms,
    }
    if entity_type == "task":
        result = flow_commands.set_task_custom_field(credential, task_id=entity_id, **common)
    else:
        result = flow_commands.set_issue_custom_field(credential, issue_id=entity_id, **common)
    if not result.ok:
        raise _command_failure(result, action_model.ACTION_SET_CUSTOM_FIELD)
    data = result.data if isinstance(result.data, dict) else {}
    entry = (data.get("fields") or {}).get(field_key)
    entry = entry if isinstance(entry, dict) else {}
    return {
        "type": action_model.ACTION_SET_CUSTOM_FIELD,
        "ok": True,
        "entity_type": entity_type,
        "entity_id": entity_id,
        "field_key": field_key,
        "cleared": value is None,
        "value": entry.get("value"),
        "value_revision": int(entry.get("revision") or 0),
        "source": "automation",
        **_result_summary(result),
    }


register_action(action_model.ACTION_SET_CUSTOM_FIELD, _run_set_custom_field)


# ── 分发接口 ─────────────────────────────────────────────────────────────


def execute_action(ctx: ActionContext, action: Mapping[str, Any]) -> dict[str, Any]:
    """执行一个动作对象（``{"type": ..., ...params}``）；失败抛 :class:`ActionError`。

    M3 的新动作只要登记进 :data:`ACTION_HANDLERS` 即可被 runner 调用 —— 事务、幂等键、
    审计主体、run log 形状都不变。
    """
    if not isinstance(action, Mapping):
        raise ActionError(
            CODE_AUTOMATION_ACTION_FAILED, "动作对象必须是 JSON 对象"
        )
    action_type = str(action.get("type") or "").strip()
    handler = handler_for(action_type)
    if handler is None:
        raise ActionError(
            CODE_AUTOMATION_ACTION_UNSUPPORTED,
            f"动作类型未开放自动化执行：{action_type or '-'}",
            action_type=action_type,
        )
    return handler(ctx, action)


def plan_action(
    conn: sqlite3.Connection,
    *,
    project_id: str,
    action: Mapping[str, Any],
    issue_id: str,
    event: Mapping[str, Any],
) -> dict[str, Any]:
    """只读预判「这个动作现在执行会不会被挡住」（dry-run 的动作计划，不执行不写库）。

    返回 ``{"index", "type", "params", "executable", "reason"?, "detail"?}``：只做**本地**
    判定（资源解析 + effect 门禁 + 处理函数是否存在），不去调用有副作用的命令层。
    """
    action_type = str(action.get("type") or "").strip()
    plan: dict[str, Any] = {
        "type": action_type,
        "params": {key: value for key, value in action.items() if key != "type"},
        "executable": True,
    }
    handler = handler_for(action_type)
    if handler is None:
        plan["executable"] = False
        plan["reason"] = CODE_AUTOMATION_ACTION_UNSUPPORTED
        plan["detail"] = f"动作类型未开放自动化执行：{action_type or '-'}"
        return plan
    if action_type in (
        action_model.ACTION_SET_TARGET_VERSION,
        action_model.ACTION_ASSIGN,
        action_model.ACTION_TRANSITION,
        action_model.ACTION_APPEND_TASK,
        action_model.ACTION_ARCHIVE,
    ) and not issue_id:
        plan["executable"] = False
        plan["reason"] = CODE_AUTOMATION_RESOURCE_UNRESOLVED
        plan["detail"] = (
            f"事件没有指向 Issue（resource_type={event.get('resource_type')!r} "
            f"resource_id={event.get('resource_id')!r}）"
        )
        return plan
    if action_type == action_model.ACTION_TRANSITION:
        try:
            transition = resolve_transition_edge(
                conn, issue_id, str(action.get("to_status") or "")
            )
        except ActionError as exc:
            plan["executable"] = False
            plan["reason"] = exc.code
            plan["detail"] = exc.message
            plan["details"] = dict(exc.details)
            return plan
        plan["transition"] = {
            "policy_key": transition.policy_key,
            "transition_key": transition.transition_key,
            "effect": transition.effect,
            "from_status": transition.from_status,
            "to_status": transition.to_status,
        }
        return plan
    if action_type == action_model.ACTION_SET_TARGET_VERSION:
        plan["target_issue_id"] = issue_id
        plan["version_id"] = str(action.get("version_id") or "")
        return plan
    if action_type == action_model.ACTION_ASSIGN:
        plan["target_issue_id"] = issue_id
        plan["assignee_uid"] = str(action.get("assignee_uid") or "")
        return plan
    if action_type == action_model.ACTION_APPEND_TASK:
        # 只读预判：Issue 是终态 ⇒ 命令层一定 409 ``issue_terminal``（先说出来，不执行）
        rows = _issue_status(conn, issue_id)
        plan["target_issue_id"] = issue_id
        plan["title"] = str(action.get("title") or "")
        plan["role_key"] = str(action.get("role_key") or "")
        plan["assignee_uid"] = str(action.get("assignee_uid") or "")
        if rows is None:
            plan["executable"] = False
            plan["reason"] = CODE_AUTOMATION_RESOURCE_UNRESOLVED
            plan["detail"] = f"Issue 不存在：{issue_id or '-'}"
            return plan
        plan["issue_status"] = rows
        if not task_lifecycle_store.issue_accepts_appended_task(rows):
            plan["executable"] = False
            plan["reason"] = "issue_terminal"
            plan["detail"] = f"Issue 是终态（{rows}），不能追加 Task"
            return plan
        return plan
    if action_type == action_model.ACTION_NOTIFY:
        recipients = [str(uid) for uid in (action.get("recipient_uids") or [])]
        plan["recipient_uids"] = recipients
        plan["title"] = str(action.get("title") or "")
        plan["event_action"] = rule_model.ACTION_NOTIFY_REQUESTED
        plan["delivery"] = "ledger_only"
        members = _project_member_roles(conn, project_id)
        missing = [uid for uid in recipients if uid not in members]
        if missing:
            plan["executable"] = False
            plan["reason"] = CODE_AUTOMATION_NOTIFY_INVALID
            plan["detail"] = f"通知接收人不是本项目有效成员：{', '.join(missing)}"
            plan["details"] = {"reason": "recipient_not_member", "recipient_uids": missing}
            return plan
        return plan
    if action_type == action_model.ACTION_ARCHIVE:
        # 只读预判：自动化不是人类 ⇒ 只有 ``done``（自动归档）能过归档守卫
        status_now = _issue_status(conn, issue_id)
        plan["target_issue_id"] = issue_id
        plan["reason_text"] = str(action.get("reason") or "")
        if status_now is None:
            plan["executable"] = False
            plan["reason"] = CODE_AUTOMATION_RESOURCE_UNRESOLVED
            plan["detail"] = f"Issue 不存在：{issue_id or '-'}"
            return plan
        plan["issue_status"] = status_now
        if status_now not in (
            flow_lifecycle.STATUS_ARCHIVED,
            *flow_lifecycle.AUTO_ARCHIVE_STATUSES,
        ):
            plan["executable"] = False
            plan["reason"] = flow_lifecycle.CODE_HUMAN_AUTHORIZATION_REQUIRED
            plan["detail"] = (
                f"Issue 状态 {status_now} 提前归档需要人类授权（自动化只能自动归档 done）"
            )
            return plan
        return plan
    if action_type == action_model.ACTION_SET_CUSTOM_FIELD:
        # 只读预判：落点（触发事件资源类型）+ 字段可用性（未归档 / applies_to / 项目选择）
        resolved_issue, resolved_task = context_model.resolve_resource(conn, event)
        plan["field_key"] = str(action.get("field_key") or "").strip()
        plan["cleared"] = action.get("value") is None
        try:
            entity_type, entity_id = _custom_field_landing(
                event,
                issue_id=issue_id or resolved_issue,
                task_id=str(resolved_task or ""),
            )
        except ActionError as exc:
            plan["executable"] = False
            plan["reason"] = exc.code
            plan["detail"] = exc.message
            plan["details"] = dict(exc.details)
            return plan
        plan["entity_type"] = entity_type
        plan["target_id"] = entity_id
        field_key = str(action.get("field_key") or "").strip()
        reason = field_selection.reference_reason(
            conn, project_id, field_key, entity_type
        )
        if reason:
            plan["executable"] = False
            plan["reason"] = (
                "unknown_field"
                if reason == field_selection.REASON_UNKNOWN_FIELD
                else "field_not_selected_in_project"
            )
            plan["detail"] = (
                f"字段 {field_key!r} 在项目 {project_id} 的 {entity_type} 落点不可用（{reason}）"
            )
            plan["details"] = {
                "reason": reason,
                "field_key": field_key,
                "entity_type": entity_type,
            }
            return plan
        return plan
    plan["project_id"] = project_id
    return plan


__all__ = [
    "ACTION_HANDLERS",
    "ALLOWED_TRANSITION_EFFECTS",
    "ActionContext",
    "ActionError",
    "ActionHandler",
    "CODE_AUTOMATION_ACTION_FAILED",
    "CODE_AUTOMATION_ACTION_UNSUPPORTED",
    "CODE_AUTOMATION_NOTIFY_INVALID",
    "CODE_AUTOMATION_RESOURCE_UNRESOLVED",
    "CODE_AUTOMATION_TRANSITION_AMBIGUOUS",
    "CODE_AUTOMATION_TRANSITION_UNAVAILABLE",
    "execute_action",
    "handler_for",
    "plan_action",
    "register_action",
    "registered_actions",
    "resolve_transition_edge",
]
