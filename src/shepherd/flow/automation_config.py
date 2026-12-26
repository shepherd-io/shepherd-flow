"""事件自动化 · 规则配置读面（0.7.0 · #432 M1）。

设计：`docs/design/event-automation.md` §5 / §11。

本模块只做**只读**投影（API / CLI 共用），写路径在 :mod:`shepherd.flow.commands`
（``create_automation_rule`` / ``update_automation_rule`` / ``delete_automation_rule``）：

- :func:`list_rules` —— 项目内未删除规则（按 ``created_at_ms, id`` 升序，§3.2 的确定性序）；
- :func:`get_rule` / :func:`read_rule_row` —— 单条规则（软删 / 跨项目 ⇒ ``None``，不泄露存在性）；
- :func:`event_catalog` —— ``GET /v1/automation/event-types`` 的投影，数据源**只有**
  :func:`shepherd.flow.automation_events.catalog`（不手抄第二套动作 / 事件目录）。

两条读侧口径：

1. 缺表（067 之前 / 极简测试库）⇒ 空列表 / ``None``（降级不 500）；
2. 软删的规则在读面一律不可见（``deleted_at_ms IS NULL``）—— 只保留 run 历史（§9.2）。
"""

from __future__ import annotations

import sqlite3
from typing import Any

from shepherd.flow import _sqlite_guard as guard
from shepherd.flow import automation_events, automation_rules

#: 规则读视图的字段（与 :func:`automation_rules.rule_from_row` 一一对应）。
RULE_VIEW_FIELDS: tuple[str, ...] = (
    "id",
    "project_id",
    "name",
    "description",
    "enabled",
    "revision",
    "trigger",
    "condition",
    "actions",
    "start_after_event_id",
    "disabled_reason",
    "consecutive_failures",
    "created_by",
    "created_at_ms",
    "updated_by",
    "updated_at_ms",
    "deleted_at_ms",
)

#: 事件目录条目的字段（与 :meth:`automation_events.EventType.to_dict` 一一对应）。
EVENT_TYPE_FIELDS: tuple[str, ...] = (
    "action",
    "resource_type",
    "description",
    "schema_version",
    "payload_fields",
)


def list_rules(conn: sqlite3.Connection, project_id: str) -> dict[str, Any]:
    """``GET /v1/projects/{projectId}/automation-rules`` —— 项目内未删除规则。

    按 ``(created_at_ms, id)`` 升序（与 runner 处理规则的确定性序同一口径，§3.2）。
    软删的规则不出现（run 历史另行保留）。
    """
    pid = str(project_id or "")
    if not guard.has_table(conn, automation_rules.TABLE_RULES):
        return {"project_id": pid, "items": []}
    rows = conn.execute(
        f"SELECT * FROM {automation_rules.TABLE_RULES}"
        " WHERE project_id = ? AND deleted_at_ms IS NULL"
        " ORDER BY created_at_ms ASC, id ASC",
        (pid,),
    ).fetchall()
    return {
        "project_id": pid,
        "items": [automation_rules.rule_from_row(row) for row in rows],
    }


def read_rule_row(
    conn: sqlite3.Connection, project_id: str, rule_id: str
) -> sqlite3.Row | None:
    """读取项目内**未删除**的规则行（缺表 / 跨项目 / 软删 / 未知 id ⇒ ``None``）。"""
    pid = str(project_id or "")
    rid = str(rule_id or "").strip()
    if not pid or not rid or not guard.has_table(conn, automation_rules.TABLE_RULES):
        return None
    try:
        return conn.execute(
            f"SELECT * FROM {automation_rules.TABLE_RULES}"
            " WHERE id = ? AND project_id = ? AND deleted_at_ms IS NULL",
            (rid, pid),
        ).fetchone()
    except sqlite3.Error:
        return None


def get_rule(
    conn: sqlite3.Connection, project_id: str, rule_id: str
) -> dict[str, Any] | None:
    """``GET /v1/projects/{projectId}/automation-rules/{ruleId}`` —— 单条规则视图。"""
    row = read_rule_row(conn, project_id, rule_id)
    return automation_rules.rule_from_row(row) if row is not None else None


def event_catalog() -> dict[str, Any]:
    """``GET /v1/automation/event-types`` —— 事件目录（唯一数据源 ``catalog()``）。

    每条含 ``action`` / ``resource_type`` / ``description`` / ``schema_version`` /
    ``payload_fields``；``schema_version`` 另在顶层给出，便于客户端一次读全。
    """
    return {
        "schema_version": automation_events.SCHEMA_VERSION,
        "items": automation_events.catalog(),
    }


__all__ = [
    "EVENT_TYPE_FIELDS",
    "RULE_VIEW_FIELDS",
    "event_catalog",
    "get_rule",
    "list_rules",
    "read_rule_row",
]
