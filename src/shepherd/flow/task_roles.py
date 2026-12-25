"""Task 角色（``flow_tasks.role_key``）与角色预设带入 · Task role + preset (0.6.0 · #407 M2).

Design: docs/design/work-item-status-and-roles.md

真源：0.6.0 设计《可编辑的状态、角色与迁移策略》§9（Task / 子任务扩展）/ §11（验收矩阵）。

口径：

1. **列与默认**：``flow_tasks.role_key``（M1a 迁移 062 已建列 + 回填）默认 ``handler``
   —— 即 0.5.4 的「经办人」。0.6.0 **不改** Task 状态机（不开放 Task 状态策略）。
2. **角色来源优先级**：显式（Task 入参 / ``append_task`` body 的 ``role_key``）
   > flow 模板声明（``SKILL.md`` frontmatter ``process_contract.task_role``，顶层
   ``task_role`` 兜底） > 内置默认 ``handler``。角色必须是 ``workflow_roles`` 目录里的
   （未知 ⇒ ``invalid_workflow_config`` / ``unknown_role``，fail closed）。
3. **预设人员**：``workflow_role_presets`` 按 ``(business_line_key, role_key)`` 唯一；
   该业务线优先，通用（``business_line_key=''``）兜底。**显式 assignee 优先**；预设人员
   已不是项目成员 ⇒ 失败（``preset_member_required``）：不落一个非成员负责人，也不静默
   留空（设计 §11「非成员预设失败」）。
4. **业务线 flow 预留**：当前 flow 模板与业务线定义（``business_line.py``）都还没有 role
   字段 ⇒ 两层都读不出 ⇒ 回落 ``handler``。扩展点已经就位（:func:`flow_task_role_key`）：
   将来模板声明 ``process_contract.task_role`` 即自动生效，**不需要**改 flow schema。
"""

from __future__ import annotations

import sqlite3
from typing import Any

from shepherd.flow import _sqlite_guard as guard
from shepherd.flow import authz, role_selection, templates, workflow_config

#: Task 角色默认值 —— 与迁移 062 的 ``flow_tasks.role_key`` 列默认同一口径（0.5.4 的「经办人」）
TASK_DEFAULT_ROLE_KEY = "handler"


class TaskRoleError(Exception):
    """Task 角色 / 预设解析失败（写侧 fail closed：调用方必须转成 ``_fail`` 而不是忽略）。"""

    def __init__(
        self,
        message: str,
        *,
        reason: str = "",
        code: str = "",
        **detail: Any,
    ) -> None:
        super().__init__(message)
        self.code = code or workflow_config.CODE_INVALID_WORKFLOW_CONFIG
        self.message = message
        self.reason = str(reason or "")
        self.detail: dict[str, Any] = ({"reason": self.reason} if self.reason else {}) | dict(detail)


def flow_task_role_key(flow_name: str | None) -> str:
    """flow 模板声明的 Task 角色（扩展点）：读不出 / 没声明 ⇒ 空串。

    业务线（``business_line.py``）当前没有 role 字段 —— 它决定骨架 flow（``skeleton``），
    所以「业务线的 Task 角色」这条预留路径就是骨架模板的 frontmatter 声明。
    """
    return templates.resolve_flow_task_role_key(flow_name)


def resolve_task_role_key(*, explicit: str = "", flow_name: str | None = "") -> str:
    """Task 角色 key 候选解析（**只排序来源**，不校验目录）：显式 > flow 模板 > ``handler``。"""
    raw = str(explicit or "").strip().lower()
    if raw:
        return raw
    declared = str(flow_task_role_key(flow_name) or "").strip().lower()
    if declared:
        return declared
    return TASK_DEFAULT_ROLE_KEY


def preset_assignee(
    conn: sqlite3.Connection | None, business_line_key: str, role_key: str
) -> str:
    """``(business_line_key, role_key)`` 的预设人员 uid；没有 ⇒ 空串。

    该业务线优先于通用（``business_line_key=''``）；老库缺表 ⇒ 空串（不假装有预设）。
    """
    if conn is None or not guard.has_table(conn, "workflow_role_presets"):
        return ""
    key = str(role_key or "").strip()
    if not key:
        return ""
    line = str(business_line_key or "").strip()
    for candidate in dict.fromkeys((line, "")):
        row = conn.execute(
            "SELECT assignee_uid FROM workflow_role_presets"
            " WHERE business_line_key = ? AND role_key = ?",
            (candidate, key),
        ).fetchone()
        if row is None:
            continue
        uid = str(row[0] or "").strip()
        if uid:
            return uid
    return ""


def resolve_task_assignment(
    conn: sqlite3.Connection,
    project_id: str,
    *,
    explicit_role_key: str = "",
    explicit_assignee: str = "",
    flow_name: str | None = "",
    business_line_key: str = "",
) -> tuple[str, str]:
    """Task 创建 / 追加时的 ``(role_key, assignee)`` 解析；失败抛 :class:`TaskRoleError`。

    ``explicit_assignee`` 是调用方**显式传入**的负责人（Task 入参 / Issue 创建时的
    Issue 级 assignee 兜底）—— 非空即原样使用（不做成员校验：0.5.4 的语义不变），
    预设只在它为空时兜底。返回的 ``assignee`` 可能为空串（= 无主，``open``）。
    """
    try:
        role_key = workflow_config.validate_role_key(
            resolve_task_role_key(explicit=explicit_role_key, flow_name=flow_name),
            field="role_key",
        )
    except workflow_config.ConfigError as exc:
        raise TaskRoleError(
            str(exc), reason="invalid_role_key", role_key=str(explicit_role_key or "")
        ) from exc
    if not workflow_config.role_exists(conn, role_key):
        raise TaskRoleError(
            f"未知 Task 角色：{role_key!r}", reason="unknown_role", role_key=role_key
        )
    # 0.6.0 · #419：项目选择是过滤面 —— 未选中（或业务线不适用）的角色不得新分配。
    line = str(business_line_key or "").strip()
    state = role_selection.role_state(
        conn, str(project_id or "").strip(), role_key, business_line_key=line
    )
    if state is None or not state["available"]:
        reason = state["reason"] if state is not None else role_selection.REASON_UNKNOWN_ROLE
        raise TaskRoleError(
            f"Task 角色 {role_key!r} 在该项目不可用（{reason}）",
            reason=reason,
            code=role_selection.CODE_ROLE_NOT_SELECTED_IN_PROJECT,
            role_key=role_key,
            project_id=str(project_id or "").strip(),
            business_line_key=line,
        )

    assignee = str(explicit_assignee or "").strip()
    if assignee:
        return role_key, assignee

    preset_uid = preset_assignee(conn, business_line_key, role_key)
    if not preset_uid:
        return role_key, ""
    if authz.role_of(preset_uid, project_id, conn=conn) is None:
        raise TaskRoleError(
            f"Task 角色 {role_key!r} 的预设人员不是项目成员：{preset_uid}",
            reason="preset_member_required",
            role_key=role_key,
            business_line_key=str(business_line_key or ""),
        )
    return role_key, preset_uid


__all__ = [
    "TASK_DEFAULT_ROLE_KEY",
    "TaskRoleError",
    "flow_task_role_key",
    "preset_assignee",
    "resolve_task_assignment",
    "resolve_task_role_key",
]
