"""0.7.0 · #432 M2 / M3 · 自动化执行主体 ``automation:<rule_id>`` 的命令层识别与授权。

真源：``docs/design/event-automation.md`` §3.3 / §8 与 ``docs/design/event-automation-v1.md``
§8.2。本模块只做一件事：**让命令层认得出自动化主体，并按规则授权**。

为什么需要它
------------

命令层（``flow/commands.py::_verify``）是每一个写动作的唯一核验入口。自动化 runner 执行
动作时带着的凭据是服务主体 ``automation:<rule_id>`` —— 它**不是**人类、不是智能体、不是
Issue 角色，也不在 ``project_members`` / ``workflow_roles`` / ``issue_roles`` 里。若走
``subjects.verified_subject``，第二级（账号在账上）就会把它拒掉（fail closed，正确）。

所以自动化走一条**独立的授权分支**，判据只有设计 §8.2 列的那几条：

1. 规则仍存在、未软删、``enabled=1``；
2. ``rule_revision`` 与凭据里的快照一致（规则在两次读之间被改过 ⇒ 拒，不拿旧动作打新规则）；
3. 这次要执行的动作类型在规则声明的 ``actions`` 数组里（且位置对得上）；
4. 目标 Issue 属于规则所在项目（``project_id`` 一致）；
5. 命令层的 authz 动作在**该自动化动作的允许集合**内（窄表 ``ALLOWED_COMMAND_ACTIONS``：
   六个 v1 动作各有自己那一档，绝不放宽到 ``issue:gate_decide`` 这类门禁动作）。

🔴 **不是 maintainer/owner 旁路**：自动化拿不到 ``project_role``（``project_role`` 恒为空串），
不继承项目角色，也不继承 Issue 角色（``issue_roles`` 的 ``handler`` / ``reviewer`` / …）。

🔴 **规则启用本身就是授权来源**：命令层核对通过后，``start`` / ``resolve`` /
``normal_transition`` 走的都是 ``task:update_status`` 这一级（等价维护者档）—— 因此**被启用
规则声明的非门禁迁移不查策略矩阵的 ``allowed_roles`` / ``allow_any_developer``**（自动化
不是 Issue 角色，没有角色可匹配；项目管理员启用规则就是这次授权）。门禁类 effect
（``review_pass`` / ``qa_pass`` / ``confirm`` / ``reopen``）在命令层对应
``issue:gate_decide``，不在自动化允许集合内，而且 ``automation_exec`` 的 effect 门禁会先
一步拒绝（``automation_effect_forbidden``）—— 两道门都在（设计 §3.3 / §12）。

🔴 **不能冒充 human/owner**：任何**没有** ``automation_grant`` 却以 ``automation:`` 开头的
uid（例如有人把智能体 id 起成 ``automation:rule_x``）一律拒（``grant_missing``），不回落
普通主体判定 —— 前缀是保留命名空间，不猜。
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from typing import Any

from shepherd.flow import _sqlite_guard as guard
from shepherd.flow import automation_actions as action_model
from shepherd.flow import automation_events as event_model
from shepherd.flow import automation_rules as rule_model
from shepherd.flow import subjects

#: 自动化主体前缀（与事件侧防级联判据同源：``automation_events.ACTOR_PREFIX``）。
ACTOR_PREFIX = event_model.ACTOR_PREFIX

#: 命令层稳定拒绝码（403）：自动化主体不满足授权判据。
CODE_AUTOMATION_PRINCIPAL_DENIED = "automation_principal_denied"

#: 授权判定失败时的机读 reason（``details.reason``）。
REASON_GRANT_MISSING = "grant_missing"
REASON_UID_INVALID = "principal_uid_invalid"
REASON_RULE_MISSING = "rule_missing"
REASON_RULE_DELETED = "rule_deleted"
REASON_RULE_DISABLED = "rule_disabled"
REASON_RULE_REVISION_MISMATCH = "rule_revision_mismatch"
REASON_PROJECT_MISMATCH = "project_mismatch"
REASON_ACTION_NOT_DECLARED = "action_not_declared"
REASON_ACTION_NOT_ALLOWED = "action_not_allowed"
REASON_CORRUPT_RULE = "rule_corrupt"

#: 自动化动作类型 → 命令层允许它调用的 authz 动作名（**六个动作全部登记**，M2 三动作 +
#: M3 三动作）。
#:
#: 🔴 这是一张**窄表**：自动化不能调 ``issue:gate_decide``（Review / QA / confirm / reopen）、
#: 不能调 ``workflow:manage``、不能调 ``project:update``。``transition`` 只列了迁移需要的
#: 两个动作（``task:update_status`` = start / resolve / 自定义迁移的门槛；``issue:update``
#: 是自定义迁移的回落通道），两者都在 ``normal_transition`` / ``start`` / ``complete`` 内部
#: 的既有判定面里，自动化拿不到任何额外通道。
#:
#: 三个 M3 动作的口径：
#:
#: - ``append_task``：``task:update_status``（``commands.append_task`` 的 role 档；角色预设
#:   与「每次追加都重新解析角色 / 成员」的既有判定原样跑，自动化不跳过任何一道）。
#: - ``notify``：**空集合** —— 该动作不调任何命令层入口，只写一条 ``automation.*`` 内核事件
#:   （事件账本，不是业务表）。空集合 = 任何命令动作都不授权；类型本身已登记（可执行）。
#: - ``archive``：``story:archive`` / ``issue:archive``（同一权限的新旧两个名字，见
#:   ``grant_policy``）—— 归档守卫（非 ``done`` 提前归档要人类授权）与完成条件在命令层原样生效，
#:   自动化只能归档 ``done`` 的 Issue。
#: - ``set_custom_field``（0.7.1 · #260 M4b）：``issue:set_custom_field`` /
#:   ``task:set_custom_field``（命令层 ``set_issue_custom_field`` / ``set_task_custom_field``，
#:   由 runner 按触发事件资源类型二选一）—— 这两个名字**不是**人类 authz 动作
#:   （不在 ``authz.ACTION_MIN_ROLE`` 里），人类 / 智能体凭据走到这里会被 ``_verify`` 的
#:   普通分支按 ``unknown_action`` 拒（fail closed）；自动化写字段的判据是「规则动作授权 +
#:   类型校验 + 字段活跃性 + 项目已选择」，字段的 ``editable_roles_json``（人类角色收窄）
#:   **不套用**于自动化（设计 §8.4）。
ALLOWED_COMMAND_ACTIONS: dict[str, frozenset[str]] = {
    action_model.ACTION_SET_TARGET_VERSION: frozenset({"issue:set_target_version"}),
    action_model.ACTION_ASSIGN: frozenset({"issue:assign"}),
    action_model.ACTION_TRANSITION: frozenset({"task:update_status", "issue:update"}),
    action_model.ACTION_APPEND_TASK: frozenset({"task:update_status"}),
    action_model.ACTION_NOTIFY: frozenset(),
    action_model.ACTION_ARCHIVE: frozenset({"story:archive", "issue:archive"}),
    action_model.ACTION_SET_CUSTOM_FIELD: frozenset(
        {"issue:set_custom_field", "task:set_custom_field"}
    ),
}

#: runner 允许执行的动作类型（v1 闭集六个 + 0.7.1 ``set_custom_field``）。**不在**这张表里
#: 的动作类型在命令层一律拒绝（``automation_principal_denied`` / ``reason=action_not_allowed``），
#: fail closed。
EXECUTABLE_ACTIONS: frozenset[str] = frozenset(ALLOWED_COMMAND_ACTIONS)


@dataclass(frozen=True)
class AutomationGrant:
    """一次自动化动作的**执行授权快照**（随凭据走，不外泄、不可由调用方伪造）。

    - ``rule_id``：规则 id（``automation:<rule_id>`` 的后半截）；
    - ``rule_revision``：runner 读到的那一版（命令层比对库里的当前值，不等 ⇒ 拒）；
    - ``action_type`` / ``action_index``：这次要执行的是规则 ``actions`` 数组里的哪一项
      （命令层核对规则声明的动作，防止「拿着规则 A 的凭据做规则里没写的事」）。
    """

    rule_id: str
    rule_revision: int
    action_type: str
    action_index: int = 0


def is_automation_uid(uid: Any) -> bool:
    """``uid`` 是否落在自动化主体命名空间（``automation:`` 前缀）。"""
    return str(uid or "").startswith(ACTOR_PREFIX)


def rule_id_of(uid: Any) -> str:
    """从 ``automation:<rule_id>`` 取规则 id；不是该形态 ⇒ 空串。"""
    text = str(uid or "")
    if not text.startswith(ACTOR_PREFIX):
        return ""
    return text[len(ACTOR_PREFIX):].strip()


def principal_uid(rule_id: str) -> str:
    """规则 id ⇒ 自动化主体 uid（``automation:<rule_id>``）。"""
    return f"{ACTOR_PREFIX}{str(rule_id or '').strip()}"


def credential_for(
    rule_id: str,
    *,
    rule_revision: int,
    action_type: str,
    action_index: int = 0,
) -> subjects.Credential:
    """构造**自动化主体凭据**（只有 runner 能拿到它 —— 它是代码内的直接构造，不经 HTTP）。

    凭据的 ``uid`` 是 ``automation:<rule_id>``；它不带 ``owner_uid`` / ``authz_revision`` /
    ``acting_as``，因此任何依赖归属或项目角色的判定都不会因为它而放宽。
    """
    grant = AutomationGrant(
        rule_id=str(rule_id or "").strip(),
        rule_revision=int(rule_revision or 0),
        action_type=str(action_type or "").strip(),
        action_index=int(action_index or 0),
    )
    return subjects.Credential(
        uid=principal_uid(grant.rule_id),
        key_label="automation",
        device_label="automation-runner",
        verified=True,
        automation_grant=grant,
    )


def is_automation_credential(credential: Any) -> bool:
    """凭据是否属于自动化主体命名空间（**无论**它有没有合法 grant）。"""
    if credential is None:
        return False
    uid = getattr(credential, "normalized_uid", None)
    return is_automation_uid(uid)


def _deny(
    uid: str,
    *,
    project_id: str,
    reason: str,
    detail: str,
    level: str = subjects.LEVEL_ACCOUNT_ACTIVE,
) -> subjects.Subject:
    check = subjects.Check(
        level,
        False,
        CODE_AUTOMATION_PRINCIPAL_DENIED,
        detail,
        {"reason": reason, "principal": uid},
    )
    return subjects.Subject(
        uid=uid,
        kind="automation",
        handle="automation",
        project_id=project_id,
        checks=(check,),
    )


def _load_rule(conn: sqlite3.Connection, rule_id: str) -> Any:
    if not rule_id or not guard.has_table(conn, rule_model.TABLE_RULES):
        return None
    try:
        return conn.execute(
            f"SELECT * FROM {rule_model.TABLE_RULES} WHERE id = ?", (rule_id,)
        ).fetchone()
    except sqlite3.Error:
        return None


def verify(
    credential: Any,
    conn: sqlite3.Connection | None,
    *,
    now_ms: int,
    project_id: str = "",
    action: str = "",
) -> subjects.Subject:
    """命令层对自动化主体的唯一授权判定（``commands._verify`` 的分支入口）。

    逐级 fail closed；每一级失败都返回 ``automation_principal_denied``（403）+ 机读 reason。
    通过时返回一个 ``verified`` 的 :class:`subjects.Subject`：

    - ``kind='automation'`` / ``handle='automation'``；
    - ``project_role`` 恒为**空串**（自动化不是项目成员，不冒充任何角色）；
    - ``owner_uid=''``、``acting_as='self'``、``actor_uid=''``（审计主体就是它自己，
      不伪造 ``on_behalf``）。
    """
    uid = str(getattr(credential, "normalized_uid", "") or "")
    grant = getattr(credential, "automation_grant", None)
    if not isinstance(grant, AutomationGrant):
        return _deny(
            uid,
            project_id=project_id,
            reason=REASON_GRANT_MISSING,
            detail="automation 主体没有执行授权（grant 缺失；该前缀保留给自动化 runner）",
            level=subjects.LEVEL_AUTHENTICATED,
        )
    if not getattr(credential, "verified", False):
        return _deny(
            uid,
            project_id=project_id,
            reason=REASON_UID_INVALID,
            detail="automation 凭据未标记为已构造（fail closed）",
            level=subjects.LEVEL_AUTHENTICATED,
        )
    rule_id = str(grant.rule_id or "").strip()
    if uid != principal_uid(rule_id) or not rule_model.is_rule_id(rule_id):
        return _deny(
            uid,
            project_id=project_id,
            reason=REASON_UID_INVALID,
            detail=f"automation 主体 uid 与规则授权不一致：uid={uid or '-'} rule_id={rule_id or '-'}",
            level=subjects.LEVEL_AUTHENTICATED,
        )
    # 第 2 级（对应 subjects 的「账号在账上且 active」）—— 规则是自动化主体的「账号」：
    # 必须存在、未软删、enabled=1、revision 与快照一致。
    row = _load_rule(conn, rule_id) if conn is not None else None
    if row is None:
        return _deny(
            uid,
            project_id=project_id,
            reason=REASON_RULE_MISSING,
            detail=f"自动化规则不存在：{rule_id}",
        )
    if rule_model._cell(row, "deleted_at_ms") is not None:
        return _deny(
            uid,
            project_id=project_id,
            reason=REASON_RULE_DELETED,
            detail=f"自动化规则已软删：{rule_id}",
        )
    if not int(rule_model._cell(row, "enabled", 0) or 0):
        return _deny(
            uid,
            project_id=project_id,
            reason=REASON_RULE_DISABLED,
            detail=f"自动化规则已停用：{rule_id}",
        )
    current_revision = int(rule_model._cell(row, "rule_revision", 0) or 0)
    if current_revision != int(grant.rule_revision or 0):
        return _deny(
            uid,
            project_id=project_id,
            reason=REASON_RULE_REVISION_MISMATCH,
            detail=(
                f"规则版本已变化：grant={grant.rule_revision} current={current_revision}"
            ),
        )

    rule_project = str(rule_model._cell(row, "project_id", "") or "")
    if not project_id or project_id != rule_project:
        return _deny(
            uid,
            project_id=project_id,
            reason=REASON_PROJECT_MISMATCH,
            detail=(
                f"目标项目与规则所属项目不一致：project={project_id or '-'} "
                f"rule_project={rule_project or '-'}"
            ),
            level=subjects.LEVEL_PROJECT_AUTHORIZED,
        )

    # 第 3 级（对应 subjects 的「项目授权」）：动作**在规则声明里**，且命令层动作在窄表内。
    actions = rule_model.loads_actions(rule_model._cell(row, "actions_json", "[]"))
    declared = (
        actions[grant.action_index]
        if 0 <= grant.action_index < len(actions)
        else None
    )
    if not isinstance(declared, dict) or str(declared.get("type") or "") != grant.action_type:
        return _deny(
            uid,
            project_id=project_id,
            reason=REASON_ACTION_NOT_DECLARED,
            detail=(
                f"动作不在规则的 actions 声明里：index={grant.action_index} "
                f"type={grant.action_type or '-'}"
            ),
            level=subjects.LEVEL_PROJECT_AUTHORIZED,
        )
    if grant.action_type not in ALLOWED_COMMAND_ACTIONS:
        return _deny(
            uid,
            project_id=project_id,
            reason=REASON_ACTION_NOT_ALLOWED,
            detail=f"该动作类型尚未开放自动化执行：{grant.action_type or '-'}",
            level=subjects.LEVEL_PROJECT_AUTHORIZED,
        )
    # 🔴 fail closed 的两个方向都要卡，不能只靠调用点「记得传 action」：
    #
    # - 有允许集合的动作（``assign`` / ``transition`` / ``append_task`` / ``archive`` /
    #   ``set_target_version``）⇒ ``command_action`` 必须**非空**且命中集合。调用方把
    #   ``action`` 传空（``_verify(credential, conn, now_ms=now)`` 的默认值 ``""``）时，
    #   凭据不能因此放行任何命令入口 —— 空 action 不等于「绕过窄表」。
    # - 空集合的动作（只有 ``notify``，它不调任何命令层入口）⇒ ``command_action`` 必须
    #   **为空**；一旦传了命令动作就拒（空集合本身就一个都不允许，显式写出来是为了读得清楚）。
    allowed = ALLOWED_COMMAND_ACTIONS[grant.action_type]
    command_action = str(action or "").strip()
    if allowed:
        if not command_action or command_action not in allowed:
            return _deny(
                uid,
                project_id=project_id,
                reason=REASON_ACTION_NOT_ALLOWED,
                detail=(
                    f"自动化动作 {grant.action_type} 不允许调用命令动作 "
                    f"{command_action or '-'}"
                ),
                level=subjects.LEVEL_PROJECT_AUTHORIZED,
            )
    elif command_action:
        return _deny(
            uid,
            project_id=project_id,
            reason=REASON_ACTION_NOT_ALLOWED,
            detail=(
                f"自动化动作 {grant.action_type} 不允许调用命令动作 {command_action}"
            ),
            level=subjects.LEVEL_PROJECT_AUTHORIZED,
        )

    ok_check = subjects.Check(
        subjects.LEVEL_PROJECT_AUTHORIZED,
        True,
        "",
        f"automation action={grant.action_type} command_action={command_action or '-'} "
        f"rule={rule_id} rev={current_revision}",
    )
    return subjects.Subject(
        uid=uid,
        kind="automation",
        handle="automation",
        project_id=project_id,
        project_role="",
        authz_revision=0,
        legacy_unbound=False,
        acting_as="self",
        actor_uid="",
        checks=(ok_check,),
    )


def denial_details(subject: subjects.Subject) -> dict[str, Any]:
    """把一次拒绝投影成 ``CommandResult.data`` 用的 details（含机读 reason）。"""
    failed = subject.failed
    reason = ""
    detail = ""
    if failed is not None:
        detail = failed.detail
        reason = str((failed.details or {}).get("reason") or "")
    return {
        "reason": reason or subject.code or CODE_AUTOMATION_PRINCIPAL_DENIED,
        "message": detail,
        "principal": subject.uid,
    }


__all__ = [
    "ACTOR_PREFIX",
    "ALLOWED_COMMAND_ACTIONS",
    "AutomationGrant",
    "CODE_AUTOMATION_PRINCIPAL_DENIED",
    "EXECUTABLE_ACTIONS",
    "credential_for",
    "denial_details",
    "is_automation_credential",
    "is_automation_uid",
    "principal_uid",
    "rule_id_of",
    "verify",
]
