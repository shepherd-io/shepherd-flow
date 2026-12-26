"""0.7.0 · #432 M2 · 自动化动作执行器与分发注册表。

真源：``docs/design/event-automation.md`` §7（动作闭集 / 执行顺序 / 失败语义）与
``docs/design/event-automation-v1.md`` §7.1（v1 核心三动作）。

结构
----

- **注册表**：``ACTION_HANDLERS``（动作类型 → 处理函数）。M2 登记 v1 的核心三动作
  （``set_target_version`` / ``assign`` / ``transition``）；M3 的 ``append_task`` /
  ``notify`` / ``archive`` 只需在这里 ``register_action`` 一个处理函数，runner / 审计 /
  幂等 / 事务边界都不用改 —— 这就是「给 M3 留好的接口」。
- **分发**：:func:`execute_action` 拿动作对象 → 查处理函数 → 用**自动化主体凭据**
  （``automation:<rule_id>``，带执行授权快照）调用**现有命令层**。绝不直接写表。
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
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from typing import Any, Callable, Mapping

from shepherd.flow import automation_actions as action_model
from shepherd.flow import automation_context as context_model
from shepherd.flow import automation_errors as auto_errors
from shepherd.flow import automation_principal as principal_model
from shepherd.flow import status_policy

#: 自动化动作特有的稳定码（``automation_*`` 族；都进 ``_HTTP_STATUS`` 403/409）。
CODE_AUTOMATION_RESOURCE_UNRESOLVED = "automation_resource_unresolved"
CODE_AUTOMATION_TRANSITION_UNAVAILABLE = "automation_transition_unavailable"
CODE_AUTOMATION_TRANSITION_AMBIGUOUS = "automation_transition_ambiguous"
CODE_AUTOMATION_ACTION_UNSUPPORTED = "automation_action_unsupported"
CODE_AUTOMATION_ACTION_FAILED = "automation_action_failed"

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
    for key in ("reason", "failed_level", "field", "policy_key", "transition_key", "issue_id"):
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
