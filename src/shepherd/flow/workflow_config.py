"""0.6.0 · #407 M1c：全局工作流配置目录（状态 / 角色 / 策略 / 预设 / 项目绑定）。

本模块是**只读目录 + 写入前校验**的唯一实现：全局状态目录、Issue 角色目录、角色
预设、状态迁移策略、项目策略绑定的读取投影与形状校验都在这里；写事务与事件编排
在 :mod:`shepherd.flow.commands` 的 ``*_workflow_*`` 命令里。

设计依据：0.6.0 设计《可编辑的状态、角色与迁移策略》§2–§6。

口径（与设计逐条对应）：

* 内置状态 8 个（含 0.8.2 · #540 的 `assigned`）/ 内置角色 5 个：`不可删除`、`不可改 key`；自定义状态只允许
  ``category`` ∈ ``todo`` / ``in_progress``（不得自定义终态，``done`` 是唯一完成终态）。
* 非法配置一律 ``invalid_workflow_config``（400，写侧 fail closed，不落库）；
  读侧坏策略由 :func:`shepherd.flow.status_policy.load_policy` 抛
  ``workflow_config_invalid``（409）——「没有配置行」才等于内置默认。
* 项目绑定只做**选择**（``issue_type × business_line_key → policy_key``），不复制
  策略正文。优先级：exact(type, bl) > (type, ``*``) > (``*``, bl) > (``*``, ``*``)
  > 内置默认 ``default``。
* 角色预设按 ``(business_line_key, role_key)`` 唯一；预设人员必须是项目成员
  （最低 developer）。
"""

from __future__ import annotations

import os
import re
import sqlite3
from typing import Any

from . import _sqlite_guard as guard
from . import role_selection, status_policy

# ── 稳定标识 ────────────────────────────────────────────────────────────────

#: 内置状态（062 seed 的 7 个 + 073 的 `assigned` = 8 个；不可删除、不可改 key）。
BUILTIN_STATUS_KEYS: tuple[str, ...] = (
    "open",
    "assigned",
    "in_progress",
    "resolved",
    "reviewed",
    "accepted",
    "reopen",
    "done",
)

#: 内置角色（迁移 062 seed 的 5 个；不可删除、不可改 key）。
BUILTIN_ROLE_KEYS: tuple[str, ...] = (
    status_policy.ROLE_HANDLER,
    status_policy.ROLE_REVIEWER,
    status_policy.ROLE_QA,
    status_policy.ROLE_PM,
    status_policy.ROLE_ISSUE_OWNER,
)

#: 自定义状态允许的 category（``done`` 只留给内置终态）。
CUSTOM_STATUS_CATEGORIES: tuple[str, ...] = ("todo", "in_progress")

#: 项目绑定的通配符（``*`` 只作为「未指定」时的确定性回落）。
WILDCARD = "*"

#: 合法 issue type（与 ``create_issue`` 同一口径）。
VALID_ISSUE_TYPES: tuple[str, ...] = ("story", "bug")

#: 稳定错误码（与 ``api/errors.py`` / 契约 Error.code enum 同串）。
CODE_INVALID_WORKFLOW_CONFIG = "invalid_workflow_config"
CODE_WORKFLOW_NOT_FOUND = "workflow_not_found"

#: 角色 key / 状态 key / 策略 key：小写字母开头，字母数字下划线，2–40 字符。
_KEY_RE = re.compile(r"^[a-z][a-z0-9_]{1,39}$")
#: 迁移 key：小写字母或下划线开头，字母数字下划线，2–64 字符。
_TRANSITION_KEY_RE = re.compile(r"^[a-z][a-z0-9_]{1,63}$")

LABEL_MAX = 80


class ConfigError(Exception):
    """全局配置校验失败（写侧 fail closed：``invalid_workflow_config``）。"""

    def __init__(self, reason: str, message: str = "", **detail: Any) -> None:
        super().__init__(message or reason)
        self.reason = reason
        self.detail: dict[str, Any] = dict(detail)


def _text(row: Any, name: str) -> str:
    try:
        return str(row[name] or "").strip()
    except (IndexError, KeyError, TypeError):
        return ""


def _int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


# ── 投影 ────────────────────────────────────────────────────────────────────


def status_view(row: Any) -> dict[str, Any]:
    return {
        "key": _text(row, "key"),
        "label": _text(row, "label"),
        "category": _text(row, "category"),
        "semantic": _text(row, "semantic"),
        "builtin": bool(_int(row["builtin"] if "builtin" in _keys(row) else 0)),
        "revision": _int(row["revision"] if "revision" in _keys(row) else 0),
    }


def role_view(row: Any) -> dict[str, Any]:
    return {
        "key": _text(row, "key"),
        "label": _text(row, "label"),
        "builtin": bool(_int(row["builtin"] if "builtin" in _keys(row) else 0)),
        "business_line_key": _text(row, "business_line_key"),
        "revision": _int(row["revision"] if "revision" in _keys(row) else 0),
    }


def preset_view(row: Any) -> dict[str, Any]:
    return {
        "business_line_key": _text(row, "business_line_key"),
        "role_key": _text(row, "role_key"),
        "assignee_uid": _text(row, "assignee_uid"),
        "assigned_by": _text(row, "assigned_by"),
        "assigned_at_ms": _int(row["assigned_at_ms"] if "assigned_at_ms" in _keys(row) else 0),
        "revision": _int(row["revision"] if "revision" in _keys(row) else 0),
    }


def transition_view(row: Any, allowed_roles: list[str] | tuple[str, ...]) -> dict[str, Any]:
    return {
        "transition_key": _text(row, "transition_key"),
        "from_status": _text(row, "from_status"),
        "to_status": _text(row, "to_status"),
        "effect": _text(row, "effect"),
        "allow_any_developer": bool(_int(row["allow_any_developer"])),
        "require_reason": bool(_int(row["require_reason"])),
        "allowed_roles": list(allowed_roles),
    }


def _keys(row: Any) -> set[str]:
    try:
        return set(row.keys())
    except AttributeError:
        return set()


def tables_present(conn: sqlite3.Connection | None) -> bool:
    """配置表是否齐（老库缺表 ⇒ 读面按「无配置行 = 内置默认」降级）。"""
    return all(
        guard.has_table(conn, name)
        for name in (
            "workflow_statuses",
            "workflow_roles",
            "workflow_role_presets",
            "workflow_policies",
            "workflow_transitions",
            "workflow_transition_roles",
            "project_workflow_bindings",
        )
    )


# ── 目录读取（GET /v1/workflow 的真源）─────────────────────────────────────


def _builtin_statuses() -> list[dict[str, Any]]:
    seeds = (
        ("open", "Open", "todo", "open"),
        ("assigned", "Assigned", "todo", "assigned"),
        ("in_progress", "In progress", "in_progress", "in_progress"),
        ("resolved", "Resolved", "in_progress", "resolved"),
        ("reviewed", "Reviewed", "in_progress", "reviewed"),
        ("accepted", "Accepted", "in_progress", "accepted"),
        ("reopen", "Reopen", "todo", "reopen"),
        ("done", "Done", "done", "done"),
    )
    return [
        {
            "key": key,
            "label": label,
            "category": category,
            "semantic": semantic,
            "builtin": True,
            "revision": 1,
        }
        for key, label, category, semantic in seeds
    ]


def _builtin_roles() -> list[dict[str, Any]]:
    labels = {
        "handler": "Handler",
        "reviewer": "Reviewer",
        "qa": "QA",
        "pm": "PM",
        "issue_owner": "Issue owner",
    }
    return [
        {
            "key": key,
            "label": labels.get(key, key),
            "builtin": True,
            "business_line_key": "",
            "revision": 1,
        }
        for key in BUILTIN_ROLE_KEYS
    ]


def _builtin_policy_view() -> dict[str, Any]:
    policy = status_policy._builtin_policy()  # noqa: SLF001 - 同包内的内置默认真源
    return {
        "policy_key": policy.policy_key,
        "name": policy.name,
        "initial_status": policy.initial_status,
        "builtin": True,
        "revision": policy.revision,
        "transitions": [t.to_dict() for t in policy.transitions],
        "gate_deciders": {
            gate: {"mode": policy.decider_mode(gate)} for gate in GATE_DECIDER_KEYS
        },
    }


def list_statuses(conn: sqlite3.Connection | None) -> list[dict[str, Any]]:
    """状态目录（不含已软删行；缺表 ⇒ 内置 8 个）。"""
    if not guard.has_table(conn, "workflow_statuses"):
        return _builtin_statuses()
    rows = conn.execute(
        "SELECT key, label, category, semantic, builtin, revision FROM workflow_statuses"
        " WHERE deleted_at_ms IS NULL ORDER BY builtin DESC, rowid"
    ).fetchall()
    return [status_view(row) for row in rows]


def list_roles(conn: sqlite3.Connection | None) -> list[dict[str, Any]]:
    """角色目录（不含已软删行；缺表 ⇒ 内置 5 个）。"""
    if not guard.has_table(conn, "workflow_roles"):
        return _builtin_roles()
    rows = conn.execute(
        "SELECT key, label, builtin, business_line_key, revision FROM workflow_roles"
        " WHERE deleted_at_ms IS NULL ORDER BY builtin DESC, rowid"
    ).fetchall()
    return [role_view(row) for row in rows]


def list_presets(conn: sqlite3.Connection | None) -> list[dict[str, Any]]:
    """角色预设（按业务线 → 角色排序）。"""
    if not guard.has_table(conn, "workflow_role_presets"):
        return []
    rows = conn.execute(
        "SELECT business_line_key, role_key, assignee_uid, assigned_by, assigned_at_ms,"
        " revision FROM workflow_role_presets ORDER BY business_line_key, role_key"
    ).fetchall()
    return [preset_view(row) for row in rows]


def policy_view(conn: sqlite3.Connection | None, policy_row: Any) -> dict[str, Any]:
    """一份策略的完整投影（含迁移边 / 角色矩阵 / 门禁判定人模式；读原始行，不做 fail closed 校验）。"""
    policy_key = _text(policy_row, "policy_key")
    transitions: list[dict[str, Any]] = []
    if guard.has_table(conn, "workflow_transitions"):
        rows = conn.execute(
            "SELECT transition_key, from_status, to_status, effect, allow_any_developer,"
            " require_reason FROM workflow_transitions WHERE policy_key = ? ORDER BY rowid",
            (policy_key,),
        ).fetchall()
        links: dict[str, list[str]] = {}
        if guard.has_table(conn, "workflow_transition_roles"):
            for link in conn.execute(
                "SELECT transition_key, role_key FROM workflow_transition_roles"
                " WHERE policy_key = ? ORDER BY rowid",
                (policy_key,),
            ).fetchall():
                links.setdefault(str(link[0] or ""), []).append(str(link[1] or ""))
        for row in rows:
            transitions.append(
                transition_view(row, links.get(_text(row, "transition_key"), []))
            )
    return {
        "policy_key": policy_key,
        "name": _text(policy_row, "name"),
        "initial_status": _text(policy_row, "initial_status") or "open",
        "builtin": bool(_int(policy_row["builtin"] if "builtin" in _keys(policy_row) else 0)),
        "revision": _int(policy_row["revision"] if "revision" in _keys(policy_row) else 0),
        "transitions": transitions,
        "gate_deciders": gate_deciders_for_row(policy_row),
    }


def list_policies(conn: sqlite3.Connection | None) -> list[dict[str, Any]]:
    """策略目录（内置默认在前；缺表 ⇒ 只有内置默认策略）。"""
    if not guard.has_table(conn, "workflow_policies"):
        return [_builtin_policy_view()]
    rows = conn.execute(
        "SELECT * FROM workflow_policies ORDER BY builtin DESC, rowid"
    ).fetchall()
    return [policy_view(conn, row) for row in rows]


def catalog(conn: sqlite3.Connection | None) -> dict[str, Any]:
    """全局配置读面：状态目录 + 角色目录 + 角色预设 + 策略目录（含内置标记）。"""
    return {
        "statuses": list_statuses(conn),
        "roles": list_roles(conn),
        "role_presets": list_presets(conn),
        "policies": list_policies(conn),
    }


# ── 项目策略绑定 / 解析 ─────────────────────────────────────────────────────


def binding_view(row: Any) -> dict[str, Any]:
    return {
        "project_id": _text(row, "project_id"),
        "issue_type": _text(row, "issue_type") or WILDCARD,
        "business_line_key": _text(row, "business_line_key") or WILDCARD,
        "policy_key": _text(row, "policy_key"),
        "bound_by": _text(row, "bound_by"),
        "bound_at_ms": _int(row["bound_at_ms"] if "bound_at_ms" in _keys(row) else 0),
        "revision": _int(row["revision"] if "revision" in _keys(row) else 0),
    }


def list_bindings(conn: sqlite3.Connection | None, project_id: str) -> list[dict[str, Any]]:
    """某项目的策略绑定清单（按 issue_type → business_line_key 排序）。"""
    if not guard.has_table(conn, "project_workflow_bindings"):
        return []
    rows = conn.execute(
        "SELECT project_id, issue_type, business_line_key, policy_key, bound_by,"
        " bound_at_ms, revision FROM project_workflow_bindings WHERE project_id = ?"
        " ORDER BY issue_type, business_line_key",
        (str(project_id or ""),),
    ).fetchall()
    return [binding_view(row) for row in rows]


def read_binding(
    conn: sqlite3.Connection | None, project_id: str, issue_type: str, business_line_key: str
) -> dict[str, Any] | None:
    """单条绑定行（没有 ⇒ ``None``）。"""
    if not guard.has_table(conn, "project_workflow_bindings"):
        return None
    row = conn.execute(
        "SELECT project_id, issue_type, business_line_key, policy_key, bound_by,"
        " bound_at_ms, revision FROM project_workflow_bindings"
        " WHERE project_id = ? AND issue_type = ? AND business_line_key = ?",
        (str(project_id or ""), str(issue_type or WILDCARD), str(business_line_key or WILDCARD)),
    ).fetchone()
    return binding_view(row) if row is not None else None


def binding_priority(issue_type: str, business_line_key: str) -> list[tuple[str, str]]:
    """解析优先级（exact exact > type×* > *×bl > *×*；去重、保序）。"""
    type_s = str(issue_type or "").strip().lower() or WILDCARD
    bl_s = str(business_line_key or "").strip()
    pairs: list[tuple[str, str]] = []
    candidates: list[tuple[str, str]] = []
    if bl_s:
        candidates.append((type_s, bl_s))
    candidates.append((type_s, WILDCARD))
    if bl_s:
        candidates.append((WILDCARD, bl_s))
    candidates.append((WILDCARD, WILDCARD))
    for pair in candidates:
        if pair not in pairs:
            pairs.append(pair)
    return pairs


def resolve_binding_row(
    conn: sqlite3.Connection | None,
    project_id: str,
    issue_type: str,
    business_line_key: str,
) -> dict[str, Any] | None:
    """按优先级选出**胜出的那一行绑定**（没有匹配 ⇒ ``None``）。

    优先级与判定唯一真源：``exact×exact > exact×* > *×exact > *×*``；空
    ``policy_key`` 的行不算命中（继续往下一档找，与旧实现逐字同义）。返回
    :func:`binding_view` 形状的整行 —— 绑定漂移块要靠它比对 ``(issue_type,
    business_line_key, policy_key)``，只回 ``policy_key`` 会把「哪一行胜出」丢掉。
    """
    if not guard.has_table(conn, "project_workflow_bindings"):
        return None
    assert conn is not None  # noqa: S101 - has_table 为真蕴含连接可用
    for type_key, bl_key in binding_priority(issue_type, business_line_key):
        row = conn.execute(
            "SELECT project_id, issue_type, business_line_key, policy_key, bound_by,"
            " bound_at_ms, revision FROM project_workflow_bindings"
            " WHERE project_id = ? AND issue_type = ? AND business_line_key = ?",
            (str(project_id or ""), type_key, bl_key),
        ).fetchone()
        if row is None:
            continue
        view = binding_view(row)
        if view["policy_key"]:
            return view
    return None


def resolve_policy_key(
    conn: sqlite3.Connection | None,
    project_id: str,
    issue_type: str,
    business_line_key: str,
) -> str:
    """按 ``issue_type × business_line_key`` 选全局策略；没有匹配 ⇒ 内置 ``default``。"""
    row = resolve_binding_row(conn, project_id, issue_type, business_line_key)
    if row is None:
        return status_policy.DEFAULT_POLICY_KEY
    return str(row["policy_key"] or "").strip() or status_policy.DEFAULT_POLICY_KEY


def binding_drift(
    conn: sqlite3.Connection | None,
    project_id: str,
    binding_row: dict[str, Any] | None,
) -> dict[str, Any]:
    """绑定漂移块 ``existing_issues`` —— **派生快照，不落库**。

    回答「这条绑定改完之后，本项目还有多少存量 Issue 留在别的 key 上」：
    对项目里**非归档** Issue 逐条按 :func:`binding_priority` 的四档候选解析胜出行，
    「胜出行 == 本行 ``(issue_type, business_line_key, policy_key)``」的计进 ``matched``；
    其中 ``workflow_policy_key`` 已等于本行 ``policy_key`` 的计进 ``on_policy``，其余
    计进 ``on_other_policy``；``by_policy`` 按 ``count`` 降序、``policy_key`` 升序。

    随 Issue 的状态 / 策略变化而变，不是账本；``on_other_policy > 0`` 就是
    「绑定是 forward-only」的可观测证据（重绑是显式动作，见重绑命令）。
    """
    blank: dict[str, Any] = {
        "matched": 0,
        "on_policy": 0,
        "on_other_policy": 0,
        "by_policy": [],
    }
    if binding_row is None or not guard.has_table(conn, "issues"):
        return blank
    assert conn is not None  # noqa: S101 - has_table 为真蕴含连接可用
    columns = set(guard.table_columns(conn, "issues") or ())
    if "workflow_policy_key" not in columns:
        return blank
    type_s = str(binding_row.get("issue_type") or WILDCARD).strip() or WILDCARD
    bl_s = str(binding_row.get("business_line_key") or WILDCARD).strip() or WILDCARD
    policy_s = str(binding_row.get("policy_key") or "").strip()
    has_archived_at = "archived_at" in columns
    fields = ["id", "type", "business_line_key", "workflow_policy_key", "status"]
    if has_archived_at:
        fields.append("archived_at")
    table: dict[tuple[str, str], str] = {}
    if guard.has_table(conn, "project_workflow_bindings"):
        for row in conn.execute(
            "SELECT issue_type, business_line_key, policy_key FROM project_workflow_bindings"
            " WHERE project_id = ?",
            (str(project_id or ""),),
        ).fetchall():
            key = str(row[2] or "").strip()
            if key:
                table[
                    (
                        str(row[0] or WILDCARD).strip() or WILDCARD,
                        str(row[1] or WILDCARD).strip() or WILDCARD,
                    )
                ] = key
    matched = on_policy = 0
    counts: dict[str, int] = {}
    rows = conn.execute(
        f"SELECT {', '.join(fields)} FROM issues WHERE project_id = ?",  # noqa: S608
        (str(project_id or ""),),
    ).fetchall()
    for row in rows:
        if has_archived_at and str(row["archived_at"] or "").strip():
            continue
        if str(row["status"] or "").strip().lower() == "archived":
            continue
        issue_type = str(row["type"] or "").strip().lower() or WILDCARD
        bl_value = str(row["business_line_key"] or "").strip()
        winner: tuple[str, str] | None = None
        for candidate in binding_priority(issue_type, bl_value):
            if candidate in table:
                winner = candidate
                break
        if winner != (type_s, bl_s):
            continue
        matched += 1
        current = (
            str(row["workflow_policy_key"] or "").strip()
            or status_policy.DEFAULT_POLICY_KEY
        )
        if current == policy_s:
            on_policy += 1
        counts[current] = counts.get(current, 0) + 1
    return {
        "matched": matched,
        "on_policy": on_policy,
        "on_other_policy": matched - on_policy,
        "by_policy": [
            {"policy_key": key, "count": count}
            for key, count in sorted(counts.items(), key=lambda item: (-item[1], item[0]))
        ],
    }


# ── Issue 角色 / 预设 ───────────────────────────────────────────────────────


def list_issue_roles(conn: sqlite3.Connection | None, issue_id: str) -> list[dict[str, Any]]:
    """某 Issue 的角色分配（按角色目录顺序：内置在前）。"""
    if not guard.has_table(conn, "issue_roles"):
        return []
    rows = conn.execute(
        "SELECT ir.role_key, ir.assignee_uid, ir.source, ir.assigned_by, ir.assigned_at_ms"
        " FROM issue_roles ir LEFT JOIN workflow_roles r ON r.key = ir.role_key"
        " WHERE ir.issue_id = ?"
        " ORDER BY COALESCE(r.builtin, 0) DESC, ir.role_key",
        (str(issue_id or ""),),
    ).fetchall()
    return [
        {
            "role_key": str(row[0] or ""),
            "assignee_uid": str(row[1] or ""),
            "source": str(row[2] or ""),
            "assigned_by": str(row[3] or ""),
            "assigned_at_ms": _int(row[4]),
        }
        for row in rows
        if str(row[0] or "").strip() and str(row[1] or "").strip()
    ]


def role_exists(conn: sqlite3.Connection | None, role_key: str) -> bool:
    """角色存在且未软删（老库缺表 ⇒ 只认内置角色）。"""
    key = str(role_key or "").strip()
    if not key:
        return False
    if not guard.has_table(conn, "workflow_roles"):
        return key in BUILTIN_ROLE_KEYS
    row = conn.execute(
        "SELECT 1 FROM workflow_roles WHERE key = ? AND deleted_at_ms IS NULL", (key,)
    ).fetchone()
    return row is not None


def status_exists(conn: sqlite3.Connection | None, status_key: str) -> dict[str, Any] | None:
    """状态行（存在且未软删）⇒ 投影；否则 ``None``。"""
    key = str(status_key or "").strip()
    if not key or not guard.has_table(conn, "workflow_statuses"):
        return None
    row = conn.execute(
        "SELECT key, label, category, semantic, builtin, revision FROM workflow_statuses"
        " WHERE key = ? AND deleted_at_ms IS NULL",
        (key,),
    ).fetchone()
    return status_view(row) if row is not None else None


def record_stat(
    conn: sqlite3.Connection | None, table: str, key_column: str, key: str
) -> dict[str, Any] | None:
    """通用单行读取（含软删状态）—— 写侧 CAS 与缺失判定用。"""
    if not guard.has_table(conn, table):
        return None
    try:
        row = conn.execute(
            f"SELECT * FROM {table} WHERE {key_column} = ?", (str(key or ""),)  # noqa: S608 - 表名/列名是内部常量
        ).fetchone()
    except sqlite3.Error:
        return None
    return row


def role_presets_of(conn: sqlite3.Connection | None, business_line_key: str) -> dict[str, str]:
    """某业务线的角色预设（``role_key → assignee_uid``；只返回非空预设）。"""
    if not guard.has_table(conn, "workflow_role_presets"):
        return {}
    rows = conn.execute(
        "SELECT role_key, assignee_uid FROM workflow_role_presets"
        " WHERE business_line_key = ? ORDER BY role_key",
        (str(business_line_key or ""),),
    ).fetchall()
    out: dict[str, str] = {}
    for row in rows:
        uid = str(row[1] or "").strip()
        if str(row[0] or "").strip() and uid:
            out[str(row[0]).strip()] = uid
    return out


def policy_role_keys(policy: status_policy.Policy) -> set[str]:
    """该策略用到的全部角色（迁移矩阵里出现的角色并集）。"""
    return {role for transition in policy.transitions for role in transition.roles}


# ── 写入前校验（fail closed：失败 ⇒ ConfigError，不落库）─────────────────────


def validate_status_key(key: Any, *, field: str = "key") -> str:
    value = str(key or "").strip().lower()
    if not value or not _KEY_RE.match(value):
        raise ConfigError(
            "invalid_status_key",
            "状态 key 必须是小写字母开头的 2–40 位字母/数字/下划线",
            field=field,
            value=key,
        )
    return value


def validate_role_key(key: Any, *, field: str = "key") -> str:
    value = str(key or "").strip().lower()
    if not value or not _KEY_RE.match(value):
        raise ConfigError(
            "invalid_role_key",
            "角色 key 必须是小写字母开头的 2–40 位字母/数字/下划线",
            field=field,
            value=key,
        )
    return value


def validate_policy_key(
    key: Any, *, field: str = "policy_key", enforce_lowercase: bool = False
) -> str:
    """策略 key 形态校验。

    ``enforce_lowercase=True``：要求调用方**原样**给出小写形态（不静默
    ``lower()`` 放行「大写 key 被改写成另一个 key」的语义）。
    """
    raw = str(key or "").strip()
    value = raw if enforce_lowercase else raw.lower()
    if not value or not _KEY_RE.match(value):
        raise ConfigError(
            "invalid_policy_key",
            "策略 key 必须是小写字母开头的 2–40 位字母/数字/下划线",
            field=field,
            value=key,
        )
    return value


def validate_transition_key(key: Any) -> str:
    value = str(key or "").strip().lower()
    if not value or not _TRANSITION_KEY_RE.match(value):
        raise ConfigError(
            "invalid_transition_key",
            "迁移 key 必须是小写字母开头的 2–64 位字母/数字/下划线",
            value=key,
        )
    return value


def validate_label(label: Any, *, field: str = "label") -> str:
    value = str(label or "").strip()
    if not value:
        raise ConfigError("label_required", f"{field} 不能为空", field=field)
    if len(value) > LABEL_MAX:
        raise ConfigError(
            "label_too_long",
            f"{field} 超过 {LABEL_MAX} 字符（收到 {len(value)}）",
            field=field,
            max_length=LABEL_MAX,
        )
    return value


def validate_status_category(category: Any) -> str:
    value = str(category or "").strip().lower()
    if value not in CUSTOM_STATUS_CATEGORIES:
        raise ConfigError(
            "invalid_status_category",
            "自定义状态 category 只能是 todo / in_progress（done 保留为唯一完成终态）",
            category=category,
            allowed=list(CUSTOM_STATUS_CATEGORIES),
        )
    return value


def _status_index(conn: sqlite3.Connection | None) -> dict[str, dict[str, Any]]:
    """状态目录全量索引（含已软删行：``deleted`` 标记，校验按它拒绝）。"""
    if not guard.has_table(conn, "workflow_statuses"):
        return {}
    rows = conn.execute(
        "SELECT key, category, semantic, builtin, deleted_at_ms FROM workflow_statuses"
    ).fetchall()
    return {
        str(row[0] or "").strip(): {
            "category": str(row[1] or "").strip().lower(),
            "semantic": str(row[2] or "").strip().lower(),
            "builtin": bool(row[3]),
            "deleted": row[4] is not None,
        }
        for row in rows
    }


def _role_index(conn: sqlite3.Connection | None) -> dict[str, bool]:
    """角色目录索引（``key → deleted``）。"""
    if not guard.has_table(conn, "workflow_roles"):
        return {key: False for key in BUILTIN_ROLE_KEYS}
    rows = conn.execute("SELECT key, deleted_at_ms FROM workflow_roles").fetchall()
    return {str(row[0] or "").strip(): row[1] is not None for row in rows}


def validate_transitions(
    conn: sqlite3.Connection | None, raw: Any
) -> list[dict[str, Any]]:
    """校验一份策略的迁移边集合（写侧 fail closed；返回归一化后的列表）。

    逐项硬规则（对应设计 §5.1 / §5.3 / §6.3）：

    1. 结构：``transition_key / from_status / to_status / effect / allowed_roles``；
       未知字段 ⇒ 400；``allow_any_developer`` / ``require_reason`` 只认布尔。
    2. 状态引用：``from_status`` / ``to_status`` 存在且未删除；``from_status`` 不得是
       终态（``category='done'``，即 ``done`` —— 上游 0.6.1 · #436）。
    3. effect 合法且与目标状态内核语义绑定（进入 ``done`` 只有 ``confirm``；
       ``normal`` 只能落到**自定义中间态**，不得顶替内置语义）。
    4. ``reopen`` 类 ``require_reason`` 必须为 1；``allow_any_developer`` 默认 0。
    5. 角色引用：``allowed_roles`` 每个角色存在且未删除（禁止悬空）。
    6. 重复：非 ``normal`` 同一 ``(from, effect)`` 不许两条；任何 ``(from, to)`` 不许两条。
    7. 可达性：从 ``initial_status``（调用方另行校验）出发必须有边；这里只保证非空。
    """
    if not isinstance(raw, list) or not raw:
        raise ConfigError(
            "transitions_required",
            "策略至少需要一条迁移边（transitions 非空数组）",
        )
    statuses = _status_index(conn)
    roles = _role_index(conn)
    allowed_fields = {
        "transition_key",
        "from_status",
        "to_status",
        "effect",
        "allowed_roles",
        "allow_any_developer",
        "require_reason",
    }
    out: list[dict[str, Any]] = []
    seen_keys: set[str] = set()
    seen_from_effect: set[tuple[str, str]] = set()
    seen_pairs: set[tuple[str, str]] = set()
    for index, item in enumerate(raw):
        if not isinstance(item, dict):
            raise ConfigError(
                "invalid_transition", f"transitions[{index}] 必须是对象", index=index
            )
        extra = sorted(set(item) - allowed_fields)
        if extra:
            raise ConfigError(
                "unknown_transition_field",
                f"transitions[{index}] 含未知字段：{extra[0]}",
                index=index,
                field=extra[0],
            )
        key = validate_transition_key(item.get("transition_key"))
        if key in seen_keys:
            raise ConfigError(
                "duplicate_transition_key",
                f"迁移 key 重复：{key}",
                transition_key=key,
            )
        seen_keys.add(key)

        from_status = str(item.get("from_status") or "").strip().lower()
        to_status = str(item.get("to_status") or "").strip().lower()
        effect = str(item.get("effect") or "").strip().lower()
        if effect not in status_policy.VALID_EFFECTS:
            raise ConfigError(
                "unknown_effect",
                f"迁移 {key} 的 effect 非法：{effect!r}",
                transition_key=key,
                effect=effect,
                allowed=list(status_policy.VALID_EFFECTS),
            )
        allow_any = item.get("allow_any_developer", False)
        require_reason = item.get("require_reason", False)
        if not isinstance(allow_any, bool):
            raise ConfigError(
                "invalid_allow_any_developer",
                f"迁移 {key} 的 allow_any_developer 只能是布尔",
                transition_key=key,
            )
        if not isinstance(require_reason, bool):
            raise ConfigError(
                "invalid_require_reason",
                f"迁移 {key} 的 require_reason 只能是布尔",
                transition_key=key,
            )

        from_info = statuses.get(from_status)
        if from_info is None or from_info["deleted"]:
            raise ConfigError(
                "unknown_from_status",
                f"迁移 {key} 的 from_status 不存在或已删除：{from_status!r}",
                transition_key=key,
                from_status=from_status,
            )
        # 0.6.1 · #436：终态（category=done，即 done）**不可作为迁移源** —— 所有
        # effect 都拒（设计《工作项状态与角色》§3.2：done 是唯一终态，常规迁移
        # 不得把它改回来）。同一条规则在 status_policy._load_transitions 再判一次。
        if from_info["category"] == status_policy.TERMINAL_STATUS_CATEGORY:
            raise ConfigError(
                "terminal_from_status",
                f"迁移 {key} 的 from_status 是终态：{from_status!r}"
                "（终态不可作为迁移源，回归请新建工作项）",
                transition_key=key,
                from_status=from_status,
                to_status=to_status,
                effect=effect,
            )
        to_info = statuses.get(to_status)
        if to_info is None or to_info["deleted"]:
            raise ConfigError(
                "unknown_to_status",
                f"迁移 {key} 的 to_status 不存在或已删除：{to_status!r}",
                transition_key=key,
                to_status=to_status,
            )

        expected_target = status_policy.EFFECT_TARGET_STATUS.get(effect)
        if expected_target is not None:
            if to_status != expected_target:
                raise ConfigError(
                    "effect_target_mismatch",
                    f"迁移 {key}（effect={effect}）的目标必须是 {expected_target}，收到 {to_status}",
                    transition_key=key,
                    effect=effect,
                    to_status=to_status,
                    expected=expected_target,
                )
        else:
            if to_info["builtin"] or to_status in set(status_policy.EFFECT_TARGET_STATUS.values()):
                raise ConfigError(
                    "normal_target_builtin",
                    f"迁移 {key}（effect=normal）的目标必须是自定义中间状态，收到内置状态 {to_status}",
                    transition_key=key,
                    to_status=to_status,
                )
            if to_info["category"] not in CUSTOM_STATUS_CATEGORIES:
                raise ConfigError(
                    "normal_target_category",
                    f"迁移 {key}（effect=normal）的目标状态 category 非法：{to_info['category']!r}",
                    transition_key=key,
                    to_status=to_status,
                )

        if effect == status_policy.EFFECT_REOPEN and not require_reason:
            raise ConfigError(
                "reopen_require_reason",
                f"迁移 {key}（effect=reopen）的 require_reason 必须为 true",
                transition_key=key,
            )

        if effect != status_policy.EFFECT_NORMAL:
            pair = (from_status, effect)
            if pair in seen_from_effect:
                raise ConfigError(
                    "duplicate_transition",
                    f"在 {from_status} 上有重复的 effect={effect}",
                    from_status=from_status,
                    effect=effect,
                )
            seen_from_effect.add(pair)
        status_pair = (from_status, to_status)
        if status_pair in seen_pairs:
            raise ConfigError(
                "duplicate_transition",
                f"重复的迁移边：{from_status} → {to_status}",
                from_status=from_status,
                to_status=to_status,
            )
        seen_pairs.add(status_pair)

        raw_roles = item.get("allowed_roles", [])
        if not isinstance(raw_roles, list):
            raise ConfigError(
                "invalid_allowed_roles",
                f"迁移 {key} 的 allowed_roles 必须是数组",
                transition_key=key,
            )
        allowed_roles: list[str] = []
        for raw_role in raw_roles:
            role_key = str(raw_role or "").strip()
            if not role_key:
                raise ConfigError(
                    "invalid_allowed_roles",
                    f"迁移 {key} 的 allowed_roles 含空项",
                    transition_key=key,
                )
            if role_key not in roles or roles[role_key]:
                raise ConfigError(
                    "dangling_role",
                    f"迁移 {key} 引用了不存在或已删除的角色：{role_key!r}",
                    transition_key=key,
                    role_key=role_key,
                )
            if role_key not in allowed_roles:
                allowed_roles.append(role_key)

        out.append(
            {
                "transition_key": key,
                "from_status": from_status,
                "to_status": to_status,
                "effect": effect,
                "allow_any_developer": bool(allow_any),
                "require_reason": bool(require_reason),
                "allowed_roles": allowed_roles,
            }
        )
    return out


#: 0.8.3 · #510：门禁判定人模式（与 ``status_policy`` 同值；写侧复用的合法集合）。
GATE_DECIDER_KEYS: tuple[str, ...] = status_policy.DECIDER_GATE_KEYS
VALID_DECIDER_MODES: tuple[str, ...] = status_policy.VALID_DECIDER_MODES

#: 结构错误（不是对象 / 含未知字段）—— 命令层映射为 400 ``invalid_argument``
#: （与克隆 / 重绑 body 闭集的 ``unknown_field`` 同口径），不是 ``invalid_workflow_config``。
GATE_DECIDER_ARGUMENT_REASONS: frozenset[str] = frozenset(
    {"invalid_gate_deciders", "unknown_field"}
)


def default_gate_deciders() -> dict[str, dict[str, str]]:
    """缺省判定人模式：两道门禁都是 ``independent``（= 今天行为）。"""
    return {
        gate: {"mode": status_policy.DECIDER_MODE_INDEPENDENT}
        for gate in GATE_DECIDER_KEYS
    }


def validate_gate_deciders(raw: Any) -> dict[str, dict[str, str]]:
    """校验策略的 ``gate_deciders``（写侧 fail closed；返回归一化后的对象）。

    规则（设计 §3.3）：

    1. 必须是对象；顶层与每个门禁项都不接受未知字段（例如 ``decider_fallback`` /
       ``independence``）⇒ ``invalid_argument`` / ``unknown_field``。
    2. 两个门禁 ``review`` / ``qa`` **必须都给**（整对象语义，不做静默半合并）⇒
       缺项 ``missing_gate_decider_mode`` + ``gate_key``。
    3. 每个门禁项的 ``mode`` 只能是 ``independent`` / ``self_ok``（大小写严格；``any``、
       空串等一律拒）⇒ ``invalid_decider_mode`` + ``gate_key`` / ``field``。
    """
    if not isinstance(raw, dict):
        raise ConfigError(
            "invalid_gate_deciders",
            "gate_deciders 必须是对象",
            field="gate_deciders",
        )
    unknown = sorted(str(key) for key in raw if str(key) not in GATE_DECIDER_KEYS)
    if unknown:
        raise ConfigError(
            "unknown_field",
            f"gate_deciders 含未知字段：{unknown[0]}",
            field=unknown[0],
        )
    out: dict[str, dict[str, str]] = {}
    for gate in GATE_DECIDER_KEYS:
        item = raw.get(gate)
        if item is None:
            raise ConfigError(
                "missing_gate_decider_mode",
                f"gate_deciders 缺少门禁 {gate} 的 mode",
                gate_key=gate,
                field=f"gate_deciders.{gate}.mode",
            )
        if not isinstance(item, dict):
            raise ConfigError(
                "invalid_gate_deciders",
                f"gate_deciders.{gate} 必须是对象",
                gate_key=gate,
                field=f"gate_deciders.{gate}",
            )
        extra = sorted(str(key) for key in item if str(key) != "mode")
        if extra:
            raise ConfigError(
                "unknown_field",
                f"gate_deciders.{gate} 含未知字段：{extra[0]}",
                gate_key=gate,
                field=extra[0],
            )
        mode = item.get("mode")
        if not isinstance(mode, str) or mode not in VALID_DECIDER_MODES:
            raise ConfigError(
                "invalid_decider_mode",
                f"gate_deciders.{gate}.mode 非法：{mode!r}",
                gate_key=gate,
                field=f"gate_deciders.{gate}.mode",
                allowed=list(VALID_DECIDER_MODES),
            )
        out[gate] = {"mode": mode}
    return out


def gate_deciders_for_row(row: Any) -> dict[str, dict[str, str]]:
    """从策略行容错读 ``gate_deciders``（展示 / 投影用）。

    缺列（老库未迁移）/ 缺值 / 脏值一律回落 ``independent`` —— 展示路径**绝不**
    因脏值放宽；写路径的严格校验在 :func:`validate_gate_deciders` 与
    ``status_policy.load_policy``（fail closed）。
    """
    keys = _keys(row)
    out: dict[str, dict[str, str]] = {}
    for gate in GATE_DECIDER_KEYS:
        column = status_policy.DECIDER_MODE_COLUMNS[gate]
        raw = ""
        if column in keys:
            try:
                raw = str(row[column] or "").strip()
            except (IndexError, KeyError, TypeError):
                raw = ""
        mode = raw if raw in VALID_DECIDER_MODES else status_policy.DECIDER_MODE_INDEPENDENT
        out[gate] = {"mode": mode}
    return out


def validate_initial_status(conn: sqlite3.Connection | None, value: Any) -> str:
    """策略初始状态：必须存在、未删除、且不是终态（``done``）。"""
    status = str(value or "open").strip().lower() or "open"
    info = status_exists(conn, status)
    if info is None:
        raise ConfigError(
            "unknown_initial_status",
            f"initial_status 不存在或已删除：{status!r}",
            initial_status=status,
        )
    if info["category"] == "done":
        raise ConfigError(
            "terminal_initial_status",
            f"initial_status 不能是终态：{status!r}",
            initial_status=status,
        )
    return status


def reachable_statuses(
    initial_status: str, transitions: list[dict[str, Any]] | tuple[Any, ...]
) -> set[str]:
    """从 ``initial_status`` 出发沿 ``from → to`` 做 BFS 得到的节点集（含起点）。

    策略校验（:func:`validate_reachability`）与存量 Issue 重绑的可迁移判据
    （:func:`policy_status_nodes`）**共用这一支实现** —— 判据与校验分家就会漂。
    ``transitions`` 的元素可以是 dict（``from_status`` / ``to_status`` 键），
    也可以是 :class:`shepherd.flow.status_policy.Transition`（同名属性）。
    """
    edges = [
        (
            str(_transition_field(t, "from_status") or "").strip().lower(),
            str(_transition_field(t, "to_status") or "").strip().lower(),
        )
        for t in transitions
    ]
    start = str(initial_status or "").strip().lower()
    # 0.8.2 · #540：投影边（``open → assigned``，由唯一投影写手写入，不是人迁移）也算
    # 可达路径 —— 但**只当策略自身引用了目标状态**时生效（默认策略引用了 ``assigned``
    # 的 start/resolve 两条边；没引用 ``assigned`` 的自定义策略不受影响，也不因此把
    # ``assigned`` 算进它的节点集）。
    known = {start} | {f for f, _ in edges} | {t for _, t in edges}
    for from_status, to_status in status_policy.PROJECTION_EDGES:
        if to_status in known:
            edges.append((from_status, to_status))
    frontier = {start}
    expanded: set[str] = set()
    while frontier:
        current = frontier.pop()
        if current in expanded:
            continue
        expanded.add(current)
        for from_status, to_status in edges:
            if from_status == current and to_status not in expanded:
                frontier.add(to_status)
    return expanded


def _transition_field(transition: Any, name: str) -> Any:
    if isinstance(transition, dict):
        return transition.get(name, "")
    return getattr(transition, name, "")


def policy_status_nodes(policy: status_policy.Policy) -> set[str]:
    """目标策略的**可达节点集**（从 ``policy.initial_status`` 出发的 BFS，含起点）。

    存量 Issue 的可迁移判据唯一一条：``issue.status ∈ policy_status_nodes(target)``。
    目标策略经 ``status_policy.load_policy`` 校验过（引用到的状态都必须可达）⇒
    节点集 = 被引用的状态集 ∪ ``{initial_status}``。
    """
    return reachable_statuses(policy.initial_status, tuple(policy.transitions))


def validate_reachability(initial_status: str, transitions: list[dict[str, Any]]) -> None:
    """从 ``initial_status`` 出发：至少一条边；引用到的状态都必须可达。"""
    if not any(t["from_status"] == initial_status for t in transitions):
        raise ConfigError(
            "workflow_policy_unreachable",
            f"从 initial_status={initial_status} 没有可达路径",
            initial_status=initial_status,
        )
    expanded = reachable_statuses(initial_status, transitions)
    referenced = {t["from_status"] for t in transitions} | {
        t["to_status"] for t in transitions
    }
    unreachable = sorted(referenced - expanded)
    if unreachable:
        raise ConfigError(
            "unreachable_status",
            f"策略里引用了从 initial_status={initial_status} 不可达的状态：{unreachable}",
            initial_status=initial_status,
            unreachable=unreachable,
        )


def validate_issue_type(value: Any) -> str:
    raw = str(value or "").strip().lower()
    if raw == WILDCARD:
        return WILDCARD
    if raw not in VALID_ISSUE_TYPES:
        raise ConfigError(
            "invalid_issue_type",
            f"issue_type 只能是 {' / '.join(VALID_ISSUE_TYPES)} 或 *（通配）",
            issue_type=value,
        )
    return raw


def validate_business_line_ref(value: Any, *, allow_wildcard: bool = True) -> str:
    """业务线引用：只引用**已定义**的 business_line key（不复制业务线正文）。"""
    raw = str(value or "").strip()
    if not raw:
        return WILDCARD if allow_wildcard else ""
    if raw == WILDCARD:
        if allow_wildcard:
            return WILDCARD
        raise ConfigError(
            "invalid_business_line_key",
            "business_line_key 必填（不接受通配符 *）",
            business_line_key=value,
        )
    from . import business_line as business_line_store

    try:
        business_line_store.load_definition(raw)
    except business_line_store.BusinessLineError as exc:
        raise ConfigError(
            "unknown_business_line",
            str(exc) or f"未定义的业务线：{raw}",
            business_line_key=raw,
        ) from exc
    return raw



# ── 读面：单 Issue 的工作流投影 ─────────────────────────────────────────────


def issue_workflow_view(
    conn: sqlite3.Connection | None, issue_row: Any, *, issue_id: str = ""
) -> dict[str, Any]:
    """``GET /v1/issues/{issueId}/workflow`` 的投影：策略 / 当前状态可用迁移 / Issue 角色。

    策略坏配置 ⇒ :func:`shepherd.flow.status_policy.load_policy` 抛 ``PolicyError``
    （读侧 fail closed：不回落更宽松的默认）；``available_actions`` 与
    ``GET /v1/issues/{issueId}`` 共用 :func:`shepherd.flow.status_policy.actions_for_row`
    这同一真源，读面不会承诺一个写不进去的动作。
    """
    iid = str(issue_id or _text(issue_row, "id"))
    policy_key = status_policy.policy_key_of(issue_row)
    policy = status_policy.load_policy(conn, policy_key)
    current = _text(issue_row, "status").lower()
    project_id = _text(issue_row, "project_id")
    business_line_key = _text(issue_row, "business_line_key")
    # 0.6.0 · #419：项目选择是**过滤器**（不是授权）—— 逐角色标 selected / available / 原因，
    # 迁移照常显示不隐藏（保证与 ``actions_for_row`` 同源），但给出有效角色与可执行性。
    role_states = {
        entry["key"]: entry
        for entry in role_selection.effective_roles(
            conn, project_id, business_line_key=business_line_key
        )
    }

    def _state(role_key: str) -> dict[str, Any]:
        entry = role_states.get(role_key)
        if entry is None:
            return {
                "role_key": role_key,
                "selected": False,
                "available": False,
                "reason": role_selection.REASON_UNKNOWN_ROLE,
            }
        return {
            "role_key": role_key,
            "selected": bool(entry["selected"]),
            "available": bool(entry["available"]),
            "reason": entry["reason"],
        }

    transitions = []
    for t in policy.transitions:
        if t.from_status != current:
            continue
        states = [_state(str(r or "").strip()) for r in t.roles if str(r or "").strip()]
        effective = [s["role_key"] for s in states if s["available"]]
        transitions.append(
            {
                "transition_key": t.transition_key,
                "from_status": t.from_status,
                "to_status": t.to_status,
                "effect": t.effect,
                "allowed_roles": list(t.roles),
                "role_states": states,
                "effective_allowed_roles": effective,
                "executable": bool(effective) or bool(t.allow_any_developer),
                "allow_any_developer": t.allow_any_developer,
                "require_reason": t.require_reason,
            }
        )
    issue_roles = [
        {**item, **_state(item["role_key"])}
        for item in list_issue_roles(conn, iid)
    ]
    return {
        "issue_id": iid,
        "status": current,
        "workflow_policy_key": policy.policy_key,
        "policy": {
            "policy_key": policy.policy_key,
            "name": policy.name,
            "initial_status": policy.initial_status,
            "builtin": policy.builtin,
            "revision": policy.revision,
            "transitions": [t.to_dict() for t in policy.transitions],
            "gate_deciders": {
                gate: {"mode": policy.decider_mode(gate)} for gate in GATE_DECIDER_KEYS
            },
        },
        "available_transitions": transitions,
        "available_actions": status_policy.actions_for_row(conn, issue_row),
        "roles": issue_roles,
        "unavailable_references": role_selection.unavailable_references(
            conn,
            project_id,
            business_line_key=business_line_key,
            issue_id=iid,
            policy_key=policy.policy_key,
        ),
    }


# ── 读面：项目 × 角色选择（0.6.0 · #419）────────────────────────────────────


def project_workflow_roles_view(
    conn: sqlite3.Connection | None, project_id: str
) -> dict[str, Any]:
    """``GET /v1/projects/{projectId}/workflow-roles`` 的投影。

    选择头行 + 按项目过滤后的角色条目（``selected`` / ``available`` / 原因）+
    显式暴露的 ``unavailable_references``；实现在 :mod:`shepherd.flow.role_selection`
    （唯一真源，读面不各自拼 SQL）。
    """
    return role_selection.project_view(conn, project_id)


def effective_roles(
    conn: sqlite3.Connection | None,
    *,
    project_id: str,
    business_line_key: str | None = None,
) -> list[dict[str, Any]]:
    """项目可用角色清单（``workflow_config`` 里的薄入口）。

    可用角色 = 内置 ∪ (自定义 ∩ 项目已选)，给了 ``business_line_key`` 时再交业务线
    适用范围（``business_line_key=''`` 的角色对任何业务线都可用）。这是 #419 的
    **唯一可用角色真源**，实现见 :func:`shepherd.flow.role_selection.effective_roles`。
    """
    return role_selection.effective_roles(
        conn, project_id, business_line_key=business_line_key
    )


# ── doctor 读侧盘点：坏配置告警（``workflow_config_invalid``）─────────────────


def _readonly_connect(path: str) -> sqlite3.Connection:
    """**只读**连接：无 ``-wal`` ⇒ ``immutable=1``（零足迹）；有 ⇒ ``mode=ro``。"""
    uri = f"file:{path}?mode=ro"
    if not os.path.exists(f"{path}-wal"):
        uri += "&immutable=1"
    conn = sqlite3.connect(uri, uri=True, timeout=2.0)
    conn.execute("PRAGMA busy_timeout=2000")
    return conn


def config_inventory(path: str) -> dict[str, Any]:
    """只读盘点 ``flow.db`` 的全局工作流配置（doctor **F5** 的唯一真源）。

    读侧 fail closed 的告警面：写侧校验拦不住的坏配置（手工改库 / 半截事务 /
    悬空引用 / 终态出边）在这里被逐项点名，doctor 据此报 ``workflow_config_invalid``。

    Returns:
        ``{"state", "problems", "counts"}`` —— ``state`` 取值：
        - ``absent``：库或 workflow 表不存在（未迁移 / 新鲜实例，无配置可查）；
        - ``ok``：每份策略都能通过 :func:`status_policy.load_policy`，预设 / 绑定 /
          角色分配无悬空引用；
        - ``warn``：发现坏配置，``problems`` 是 ``"<种类> <key>: <原因>"`` 行；
        - ``unavailable``：打不开库或读取异常（只读连接失败）。
    """
    report: dict[str, Any] = {
        "state": "absent",
        "problems": [],
        "counts": {"policies": 0, "statuses": 0, "roles": 0, "presets": 0, "bindings": 0},
    }
    if not path or not os.path.exists(path):
        return report
    try:
        conn = _readonly_connect(path)
    except sqlite3.Error as exc:
        report["state"] = "unavailable"
        report["problems"].append(f"flow.db: {exc}")
        return report
    try:
        if not guard.has_table(conn, "workflow_policies"):
            return report  # 未迁移：内置默认即唯一口径
        report["state"] = "ok"
        problems: list[str] = report["problems"]

        try:
            status_rows = conn.execute(
                "SELECT key, category, builtin, deleted_at_ms FROM workflow_statuses"
            ).fetchall()
            role_rows = conn.execute(
                "SELECT key, deleted_at_ms FROM workflow_roles"
            ).fetchall()
        except sqlite3.Error as exc:
            report["state"] = "unavailable"
            problems.append(f"catalog: {exc}")
            return report

        report["counts"]["statuses"] = len(status_rows)
        report["counts"]["roles"] = len(role_rows)
        role_index = {str(r[0] or "").strip(): r[1] is None for r in role_rows}
        status_index = {
            str(r[0] or "").strip(): (str(r[1] or "").strip().lower(), bool(r[2]), r[3] is None)
            for r in status_rows
        }

        # 1) 状态目录：自定义状态不得是终态（category 只许 todo / in_progress）。
        for key, (category, builtin, alive) in status_index.items():
            if not alive:
                continue
            if category not in ("todo", "in_progress", "done"):
                problems.append(f"status {key}: invalid category {category!r}")
            elif category == "done" and not builtin:
                problems.append(f"status {key}: custom status may not be terminal (done)")

        # 2) 策略：每份都走 load_policy（引用 / effect / 可达性 / 重复边全查一遍）。
        try:
            policy_keys = [
                str(r[0] or "").strip()
                for r in conn.execute(
                    "SELECT policy_key FROM workflow_policies ORDER BY policy_key"
                ).fetchall()
            ]
        except sqlite3.Error as exc:
            report["state"] = "unavailable"
            problems.append(f"policies: {exc}")
            return report
        report["counts"]["policies"] = len(policy_keys)
        for policy_key in policy_keys:
            try:
                status_policy.load_policy(conn, policy_key)
            except status_policy.PolicyError as exc:
                reason = str(exc.detail.get("reason") or exc.code or "invalid")
                problems.append(f"policy {policy_key}: {reason}")

        # 2b) 存量「终态出边」（0.6.1 · #436）：终态（category=done，即 done）不得作为
        #     迁移源。写侧已拒绝新建 / 更新这类边；**已在库里的存量边不自动清理**
        #     （属数据修复，交人决定）—— 这里逐条点名并给出查询 / 修法。
        terminal_keys = {
            key
            for key, (category, _builtin, alive) in status_index.items()
            if alive and category == status_policy.TERMINAL_STATUS_CATEGORY
        }
        if terminal_keys and guard.has_table(conn, "workflow_transitions"):
            try:
                edges = conn.execute(
                    "SELECT policy_key, transition_key, from_status, to_status, effect"
                    " FROM workflow_transitions ORDER BY policy_key, transition_key"
                ).fetchall()
            except sqlite3.Error as exc:
                report["state"] = "unavailable"
                problems.append(f"transitions: {exc}")
                return report
            for edge in edges:
                pk = str(edge[0] or "").strip()
                tk = str(edge[1] or "").strip()
                src = str(edge[2] or "").strip().lower()
                if src not in terminal_keys:
                    continue
                problems.append(
                    f"policy {pk} transition {tk}: terminal_from_status"
                    f" (from={src} to={str(edge[3] or '').strip()} "
                    f"effect={str(edge[4] or '').strip()}); {src} is terminal and may"
                    " not be a transition source — drop the edge (re-save the policy"
                    " without it)"
                )

        # 3) 角色预设：引用的业务线角色必须存在且未删除。
        if guard.has_table(conn, "workflow_role_presets"):
            try:
                presets = conn.execute(
                    "SELECT business_line_key, role_key FROM workflow_role_presets"
                ).fetchall()
            except sqlite3.Error as exc:
                report["state"] = "unavailable"
                problems.append(f"presets: {exc}")
                return report
            report["counts"]["presets"] = len(presets)
            for bl_key, role_key in presets:
                rk = str(role_key or "").strip()
                if not role_index.get(rk):
                    problems.append(f"preset {bl_key}/{rk}: unknown role")

        # 4) 项目绑定：policy_key 必须存在（否则创建 Issue 时读侧直接 409）。
        if guard.has_table(conn, "project_workflow_bindings"):
            try:
                bindings = conn.execute(
                    "SELECT project_id, issue_type, business_line_key, policy_key"
                    " FROM project_workflow_bindings"
                ).fetchall()
            except sqlite3.Error as exc:
                report["state"] = "unavailable"
                problems.append(f"bindings: {exc}")
                return report
            report["counts"]["bindings"] = len(bindings)
            known = set(policy_keys)
            for project_id, issue_type, bl_key, policy_key in bindings:
                pk = str(policy_key or "").strip()
                if pk not in known:
                    problems.append(
                        f"binding {project_id}/{issue_type}/{bl_key}: unknown policy {pk}"
                    )

        # 5) Issue 角色分配：不得引用已删/不存在的角色。
        if guard.has_table(conn, "issue_roles"):
            try:
                dangling = conn.execute(
                    "SELECT DISTINCT role_key FROM issue_roles"
                ).fetchall()
            except sqlite3.Error as exc:
                report["state"] = "unavailable"
                problems.append(f"issue_roles: {exc}")
                return report
            for (role_key,) in dangling:
                rk = str(role_key or "").strip()
                if not role_index.get(rk):
                    problems.append(f"issue_roles: unknown role {rk}")

        if problems:
            report["state"] = "warn"
        return report
    finally:
        conn.close()


__all__ = [
    "config_inventory",
    "issue_workflow_view",
    "BUILTIN_ROLE_KEYS",
    "BUILTIN_STATUS_KEYS",
    "CODE_INVALID_WORKFLOW_CONFIG",
    "CODE_WORKFLOW_NOT_FOUND",
    "CUSTOM_STATUS_CATEGORIES",
    "LABEL_MAX",
    "VALID_ISSUE_TYPES",
    "WILDCARD",
    "ConfigError",
    "binding_priority",
    "binding_view",
    "catalog",
    "list_bindings",
    "list_issue_roles",
    "list_policies",
    "list_presets",
    "list_roles",
    "list_statuses",
    "policy_role_keys",
    "policy_view",
    "preset_view",
    "read_binding",
    "record_stat",
    "resolve_policy_key",
    "role_exists",
    "role_presets_of",
    "role_view",
    "status_exists",
    "status_view",
    "tables_present",
    "transition_view",
    "validate_business_line_ref",
    "validate_initial_status",
    "validate_issue_type",
    "validate_label",
    "validate_policy_key",
    "validate_reachability",
    "validate_role_key",
    "validate_status_category",
    "validate_status_key",
    "validate_transition_key",
    "validate_transitions",
]
