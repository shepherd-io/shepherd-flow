"""0.6.0 · #419：项目 × 全局自定义 Issue 角色的启用选择 · Per-project role selection.

角色**定义**仍是全局的（``workflow_roles``）；项目只保存「启用哪些全局自定义角色」
的选择（``project_role_selections`` 头行 + ``project_role_selection_items`` 明细）。
本模块是这份选择的**唯一读真源**：所有读面（项目角色读面 / Issue workflow 读面 /
写路径的可用性校验 / 策略迁移的角色交集）都调这里，不各自拼 SQL。

口径（与 issue #419 逐条对应）：

1. **默认兼容**：没有选择头行 = 全部自定义角色可用（存量 / 新项目同一口径）；
   头行 ``mode='all'`` 也等于全部可用（显式恢复全量）；头行 ``mode='selected'``
   时只有 items 里的自定义角色可用（items 为空 = 显式一个都不用）。
2. **内置角色始终可用**：内置 5 角色不参与选择、也不允许出现在 items 里。
3. **选择是过滤器，不是授权**：可用角色 = 内置 ∪ (自定义 ∩ 已选) 再交业务线适用
   （``business_line_key`` 为空 = 通用；非空 = 只对该业务线生效）。选择绝不放大
   带业务线角色的作用域，也不改 ``ROLE_ORDER`` / ``project_members``。
4. **不读选择表做权限判定**：权限仍归 ``authz`` / 项目角色；这里只回答「这个角色
   在这个项目（这个业务线）里是不是可用角色」。
"""

from __future__ import annotations

import sqlite3
from typing import Any

from . import _sqlite_guard as guard

# ── 稳定标识 ────────────────────────────────────────────────────────────────

#: 未启用选择（缺头行）与显式恢复全量共用同一取值。
MODE_ALL = "all"
#: 显式 allow-list：只启用 items 里的自定义角色。
MODE_SELECTED = "selected"
SELECTION_MODES: tuple[str, ...] = (MODE_ALL, MODE_SELECTED)

#: 不可用原因（读面 / 拒绝细节共用的稳定串）。
REASON_NOT_SELECTED = "not_selected"
REASON_BUSINESS_LINE_MISMATCH = "business_line_mismatch"
REASON_UNKNOWN_ROLE = "unknown_role"

#: 稳定拒绝码（与 ``flow.commands`` / ``api.errors`` 里的同名串一致）。
#: 409 ``role_in_use``：移除的角色在项目里仍有未删除 Issue 的 ``issue_roles`` 引用。
CODE_ROLE_IN_USE = "role_in_use"
#: 409 ``role_not_selected_in_project``：分配 / 应用未选中（或业务线不适用）的角色。
CODE_ROLE_NOT_SELECTED_IN_PROJECT = "role_not_selected_in_project"

#: ``issue_roles`` 证据的 issue id 上限（拒绝细节里只留可定位的一段）。
IN_USE_EVIDENCE_LIMIT = 20


# ── 基础读取 ────────────────────────────────────────────────────────────────


def tables_present(conn: sqlite3.Connection | None) -> bool:
    """选择存储是否就绪（老库缺表 ⇒ 按「未启用选择」= 全量可用降级）。"""
    return guard.has_table(conn, "project_role_selections") and guard.has_table(
        conn, "project_role_selection_items"
    )


def _builtin_role_keys() -> tuple[str, ...]:
    """内置角色 key（老库缺 ``workflow_roles`` 表时的兜底；真源是 062 seed）。"""
    from . import status_policy  # 局部 import：status_policy 在模块级 import 本模块

    return (
        status_policy.ROLE_HANDLER,
        status_policy.ROLE_REVIEWER,
        status_policy.ROLE_QA,
        status_policy.ROLE_PM,
        status_policy.ROLE_ISSUE_OWNER,
    )


def role_rows(conn: sqlite3.Connection | None) -> list[dict[str, Any]]:
    """角色目录全量（不含已软删行；缺表 ⇒ 内置 5 个）。

    排序与 ``workflow_config.list_roles`` 一致（内置在前，再按 rowid）。
    """
    if conn is None or not guard.has_table(conn, "workflow_roles"):
        return [
            {
                "key": key,
                "label": key,
                "builtin": True,
                "business_line_key": "",
                "revision": 1,
            }
            for key in _builtin_role_keys()
        ]
    rows = conn.execute(
        "SELECT key, label, builtin, business_line_key, revision FROM workflow_roles"
        " WHERE deleted_at_ms IS NULL ORDER BY builtin DESC, rowid"
    ).fetchall()
    return [
        {
            "key": str(row[0] or "").strip(),
            "label": str(row[1] or ""),
            "builtin": bool(row[2]),
            "business_line_key": str(row[3] or "").strip(),
            "revision": int(row[4] or 0),
        }
        for row in rows
        if str(row[0] or "").strip()
    ]


def read_selection(conn: sqlite3.Connection | None, project_id: str) -> dict[str, Any]:
    """某项目的选择头行 + 明细。没有头行 ⇒ ``mode='all'``、``explicit=False``、``revision=0``。"""
    pid = str(project_id or "").strip()
    out: dict[str, Any] = {
        "project_id": pid,
        "mode": MODE_ALL,
        "role_keys": [],
        "explicit": False,
        "updated_by": "",
        "updated_at_ms": 0,
        "revision": 0,
    }
    if conn is None or not guard.has_table(conn, "project_role_selections"):
        return out
    row = conn.execute(
        "SELECT selection_mode, updated_by, updated_at_ms, revision"
        " FROM project_role_selections WHERE project_id = ?",
        (pid,),
    ).fetchone()
    if row is None:
        return out
    mode = str(row[0] or "").strip().lower()
    out["mode"] = mode if mode in SELECTION_MODES else MODE_ALL
    out["explicit"] = True
    out["updated_by"] = str(row[1] or "")
    out["updated_at_ms"] = int(row[2] or 0)
    out["revision"] = int(row[3] or 0)
    if out["mode"] == MODE_SELECTED and guard.has_table(conn, "project_role_selection_items"):
        keys = conn.execute(
            "SELECT role_key FROM project_role_selection_items WHERE project_id = ?",
            (pid,),
        ).fetchall()
        out["role_keys"] = sorted(
            {str(item[0] or "").strip() for item in keys if str(item[0] or "").strip()}
        )
    return out


# ── 可用角色（唯一真源）────────────────────────────────────────────────────


def _state_for(
    role: dict[str, Any],
    mode: str,
    selected_keys: set[str],
    business_line_key: str | None,
) -> dict[str, Any]:
    """单个角色在「某项目（某业务线）」的可呈现状态。"""
    entry: dict[str, Any] = {
        "key": role["key"],
        "label": role["label"],
        "builtin": bool(role["builtin"]),
        "business_line_key": role["business_line_key"],
        "selected": False,
        "available": False,
        "reason": "",
    }
    if entry["builtin"]:
        entry["selected"] = True
        entry["available"] = True
        return entry
    selected = mode == MODE_ALL or role["key"] in selected_keys
    entry["selected"] = selected
    if not selected:
        entry["reason"] = REASON_NOT_SELECTED
        return entry
    if (
        business_line_key is not None
        and role["business_line_key"]
        and role["business_line_key"] != str(business_line_key or "").strip()
    ):
        entry["reason"] = REASON_BUSINESS_LINE_MISMATCH
        return entry
    entry["available"] = True
    return entry


def effective_roles(
    conn: sqlite3.Connection | None,
    project_id: str,
    *,
    business_line_key: str | None = None,
) -> list[dict[str, Any]]:
    """项目可用角色清单（角色目录顺序，内置在前）。

    ``business_line_key=None`` 表示「没有具体 Issue 的业务线上下文」（项目级读面）：
    不按业务线裁剪，只按选择裁剪。给了字符串（含空串 = 未分类）则再按业务线适用
    范围求交集：带 ``business_line_key`` 的角色只对同业务线可用。
    """
    selection = read_selection(conn, project_id)
    selected_keys = (
        set(selection["role_keys"]) if selection["mode"] == MODE_SELECTED else set()
    )
    return [
        _state_for(role, selection["mode"], selected_keys, business_line_key)
        for role in role_rows(conn)
    ]


def effective_role_keys(
    conn: sqlite3.Connection | None,
    project_id: str,
    *,
    business_line_key: str | None = None,
) -> set[str]:
    """项目可用角色 key 集合（内置 ∪ (自定义 ∩ 已选) ∩ 业务线适用）。"""
    return {
        entry["key"]
        for entry in effective_roles(
            conn, project_id, business_line_key=business_line_key
        )
        if entry["available"]
    }


def role_state(
    conn: sqlite3.Connection | None,
    project_id: str,
    role_key: str,
    *,
    business_line_key: str | None = None,
) -> dict[str, Any] | None:
    """单个角色的状态；角色不存在 / 已软删 ⇒ ``None``。"""
    key = str(role_key or "").strip()
    if not key:
        return None
    for entry in effective_roles(conn, project_id, business_line_key=business_line_key):
        if entry["key"] == key:
            return entry
    return None


def split_transition_roles(
    conn: sqlite3.Connection | None,
    project_id: str,
    business_line_key: str | None,
    roles: tuple[str, ...] | list[str],
) -> tuple[list[str], list[dict[str, str]]]:
    """迁移的 ``allowed_roles`` 与项目可用角色 / 业务线适用范围取交集。

    Returns:
        ``(effective, unavailable)`` —— ``effective`` 保持原顺序；``unavailable``
        是 ``{"role_key", "reason"}`` 列表（不在目录里 ⇒ ``unknown_role``）。
    """
    entries = {
        entry["key"]: entry
        for entry in effective_roles(
            conn, project_id, business_line_key=business_line_key
        )
    }
    effective: list[str] = []
    unavailable: list[dict[str, str]] = []
    for raw in roles:
        key = str(raw or "").strip()
        if not key:
            continue
        entry = entries.get(key)
        if entry is not None and entry["available"]:
            if key not in effective:
                effective.append(key)
            continue
        unavailable.append(
            {
                "role_key": key,
                "reason": entry["reason"] if entry is not None else REASON_UNKNOWN_ROLE,
            }
        )
    return effective, unavailable


# ── 不可用引用（读面显式暴露）──────────────────────────────────────────────


def unavailable_references(
    conn: sqlite3.Connection | None,
    project_id: str,
    *,
    business_line_key: str | None = None,
    issue_id: str = "",
    policy_key: str = "",
) -> list[dict[str, Any]]:
    """项目（或单 Issue）里引用了**不可用角色**的引用清单（只读、确定性排序）。

    三类来源：

    - ``policy_transition``：策略迁移边的 ``allowed_roles``（项目绑定的策略，
      或给了 ``policy_key`` 时只看那一份）；
    - ``role_preset``：角色预设（给了业务线上下文时只看该业务线 + 通用预设；
      项目级读面不按业务线裁剪——预设是全局对象）；
    - ``issue_role``：Issue 上的 ``issue_roles`` 分配（``issue_id`` 给了就只看
      那一条，否则看本项目所有未删除 Issue）。
    """
    if conn is None:
        return []
    entries = {
        entry["key"]: entry
        for entry in effective_roles(
            conn, project_id, business_line_key=business_line_key
        )
    }
    pid = str(project_id or "").strip()

    def _reason(role_key: str) -> str:
        entry = entries.get(role_key)
        return entry["reason"] if entry is not None else REASON_UNKNOWN_ROLE

    out: list[dict[str, Any]] = []

    # 1) 策略迁移边
    if guard.has_table(conn, "workflow_transition_roles"):
        policy_keys: set[str] = set()
        if policy_key:
            policy_keys.add(str(policy_key))
        elif guard.has_table(conn, "project_workflow_bindings"):
            for row in conn.execute(
                "SELECT DISTINCT policy_key FROM project_workflow_bindings"
                " WHERE project_id = ?",
                (pid,),
            ).fetchall():
                if str(row[0] or "").strip():
                    policy_keys.add(str(row[0]).strip())
        for pk in sorted(policy_keys):
            rows = conn.execute(
                "SELECT transition_key, role_key FROM workflow_transition_roles"
                " WHERE policy_key = ? ORDER BY transition_key, role_key",
                (pk,),
            ).fetchall()
            for transition_key, role_key in rows:
                rk = str(role_key or "").strip()
                if not rk:
                    continue
                entry = entries.get(rk)
                if entry is not None and entry["available"]:
                    continue
                out.append(
                    {
                        "kind": "policy_transition",
                        "policy_key": pk,
                        "transition_key": str(transition_key or ""),
                        "role_key": rk,
                        "reason": _reason(rk),
                    }
                )

    # 2) 角色预设
    if guard.has_table(conn, "workflow_role_presets"):
        if business_line_key is None:
            rows = conn.execute(
                "SELECT business_line_key, role_key, assignee_uid FROM workflow_role_presets"
                " ORDER BY business_line_key, role_key"
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT business_line_key, role_key, assignee_uid FROM workflow_role_presets"
                " WHERE business_line_key IN (?, '') ORDER BY business_line_key, role_key",
                (str(business_line_key or "").strip(),),
            ).fetchall()
        for bl_key, role_key, uid in rows:
            rk = str(role_key or "").strip()
            if not rk:
                continue
            entry = entries.get(rk)
            if entry is not None and entry["available"]:
                continue
            out.append(
                {
                    "kind": "role_preset",
                    "business_line_key": str(bl_key or ""),
                    "role_key": rk,
                    "assignee_uid": str(uid or ""),
                    "reason": _reason(rk),
                }
            )

    # 3) Issue 角色分配
    if guard.has_table(conn, "issue_roles"):
        if issue_id:
            rows = conn.execute(
                "SELECT issue_id, role_key, assignee_uid FROM issue_roles"
                " WHERE issue_id = ? ORDER BY role_key",
                (str(issue_id),),
            ).fetchall()
        elif guard.has_table(conn, "issues"):
            soft = "deleted_at_ms" in guard.table_columns(conn, "issues")
            rows = conn.execute(
                "SELECT ir.issue_id, ir.role_key, ir.assignee_uid FROM issue_roles ir"
                " JOIN issues i ON i.id = ir.issue_id"
                " WHERE i.project_id = ?"
                + (" AND i.deleted_at_ms IS NULL" if soft else "")
                + " ORDER BY ir.issue_id, ir.role_key",
                (pid,),
            ).fetchall()
        else:
            rows = []
        for iid, role_key, uid in rows:
            rk = str(role_key or "").strip()
            if not rk:
                continue
            entry = entries.get(rk)
            if entry is not None and entry["available"]:
                continue
            out.append(
                {
                    "kind": "issue_role",
                    "issue_id": str(iid or ""),
                    "role_key": rk,
                    "assignee_uid": str(uid or ""),
                    "reason": _reason(rk),
                }
            )
    return out


# ── 生命周期证据：项目内仍在使用某角色的 Issue ──────────────────────────────


def issue_roles_in_use(
    conn: sqlite3.Connection | None,
    project_id: str,
    role_keys: list[str] | set[str] | tuple[str, ...],
) -> list[dict[str, Any]]:
    """本项目**未删除** Issue 的 ``issue_roles`` 里仍在使用的指定角色（证据清单）。

    Returns:
        ``[{"role_key", "count", "issue_ids": [...], "truncated": bool}]`` —— 按
        role_key 排序；只含真有分配的条目。
    """
    keys = sorted({str(k or "").strip() for k in role_keys if str(k or "").strip()})
    if conn is None or not keys or not guard.has_table(conn, "issue_roles"):
        return []
    soft = "deleted_at_ms" in guard.table_columns(conn, "issues")
    marks = ",".join("?" for _ in keys)
    sql = (
        "SELECT ir.role_key, ir.issue_id FROM issue_roles ir"
        " JOIN issues i ON i.id = ir.issue_id"
        " WHERE i.project_id = ?"
        + (" AND i.deleted_at_ms IS NULL" if soft else "")
        + f" AND ir.role_key IN ({marks})"
        + " ORDER BY ir.role_key, ir.issue_id"
    )
    try:
        rows = conn.execute(sql, (str(project_id or "").strip(), *keys)).fetchall()
    except sqlite3.Error:
        return []
    grouped: dict[str, list[str]] = {}
    for role_key, issue_id in rows:
        rk = str(role_key or "").strip()
        iid = str(issue_id or "").strip()
        if rk and iid:
            grouped.setdefault(rk, []).append(iid)
    out: list[dict[str, Any]] = []
    for rk in sorted(grouped):
        ids = grouped[rk]
        out.append(
            {
                "role_key": rk,
                "count": len(ids),
                "issue_ids": ids[:IN_USE_EVIDENCE_LIMIT],
                "truncated": len(ids) > IN_USE_EVIDENCE_LIMIT,
            }
        )
    return out


# ── 读面投影 ────────────────────────────────────────────────────────────────


def project_view(conn: sqlite3.Connection | None, project_id: str) -> dict[str, Any]:
    """``GET /v1/projects/{projectId}/workflow-roles`` 的投影。

    选择本身 + 按项目过滤后的角色条目（含 ``selected`` / ``available`` / 原因）+
    显式暴露的 ``unavailable_references``。
    """
    pid = str(project_id or "").strip()
    return {
        "project_id": pid,
        "selection": read_selection(conn, pid),
        "roles": effective_roles(conn, pid),
        "unavailable_references": unavailable_references(conn, pid),
    }


__all__ = [
    "CODE_ROLE_IN_USE",
    "CODE_ROLE_NOT_SELECTED_IN_PROJECT",
    "IN_USE_EVIDENCE_LIMIT",
    "MODE_ALL",
    "MODE_SELECTED",
    "REASON_BUSINESS_LINE_MISMATCH",
    "REASON_NOT_SELECTED",
    "REASON_UNKNOWN_ROLE",
    "SELECTION_MODES",
    "effective_role_keys",
    "effective_roles",
    "issue_roles_in_use",
    "project_view",
    "read_selection",
    "role_rows",
    "role_state",
    "split_transition_roles",
    "tables_present",
    "unavailable_references",
]
