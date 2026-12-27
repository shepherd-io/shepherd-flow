"""0.7.0 · #432 M2 · 事件投影读取（只读）与条件上下文组装。

真源：``docs/design/event-automation.md`` §4.3（只读资源投影）。

本模块只做**读**：把一条规范化事件信封 + ``issue.*`` / ``task.*`` / ``project.*`` 三类
当前投影组装成 :class:`shepherd.flow.automation_condition.ConditionContext`，并解析
「这条事件指向哪个 Issue / Task」（动作只作用于事件所引用的资源，§7）。

口径（写进文档，避免误读）：

- 投影是**求值时刻的当前状态**，不是事件发生时的历史快照；需要事件当时的值就读
  ``event.payload.*``。
- 任何读失败（缺表 / SQL 错误 / 行不存在）⇒ 该投影为 ``None``（条件里对应路径视为
  缺失，求值为 ``false``）—— fail closed，绝不回落「更宽松的默认」。
- ``issue.custom_fields.<key>`` / ``task.custom_fields.<key>``（0.7.1 · #260 M4）：
  由全局 ``field_defs`` + ``field_values`` + 项目字段选择读并 decode 成当前值映射
  （走 M3 读模型入口 :func:`shepherd.flow.field_values.value_map_for_entity`：一次
  项目选择读 + 一次定义读 + 一次取值读，字段数不放大查询数，不做逐字段 / 逐规则
  叶子查询）。只投影**本项目已选择**且对该实体可见的字段：issue 只含 ``applies_to``
  为 ``issue`` / ``both``，task 只含 ``task`` / ``both``，``identity`` 不投影，
  ``visibility=managers`` 运行时按缺失（按普通成员口径 fail-closed，不让普通成员借
  条件推断取值）。缺失 / 归档 / 未选择 / 读失败一律 fail-closed（路径不出现 ⇒ false）。
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from typing import Any, Mapping

from shepherd.flow import _sqlite_guard as guard
from shepherd.flow import automation_condition as condition_model
from shepherd.flow import field_values, status_policy

TABLE_ISSUES = "issues"
TABLE_TASKS = "flow_tasks"
TABLE_ISSUE_ROLES = "issue_roles"
TABLE_ISSUE_VERSIONS = "issue_versions"
TABLE_DELIVERIES = "delivery_manifests"

#: 运行期条件投影的字段可见性口径：按**普通项目成员**读 ``field_visible``。
#: ``visibility=managers`` 的字段因此恒不出现（fail-closed：条件求值没有「查看者」，
#: 不能让普通成员通过规则 / 事件反推 managers 字段的值）。见 custom-fields.md §8.3。
RUNTIME_FIELD_ROLE = "developer"

#: ``resource_type`` → 该事件直接指向的 Issue / Task 资源族。
_RESOURCE_ISSUE = ("issue", "story")
_RESOURCE_TASK = "task"
_RESOURCE_DELIVERY = "delivery"
_RESOURCE_VERSION = "version"
_RESOURCE_PROJECT = "project"


@dataclass(frozen=True)
class EventContext:
    """一条事件求值所需的全部只读事实（信封 + 投影 + 解析出的资源 id）。"""

    event: Mapping[str, Any]
    condition_context: condition_model.ConditionContext
    issue_id: str = ""
    task_id: str = ""
    issue: Mapping[str, Any] | None = None
    task: Mapping[str, Any] | None = None
    project: Mapping[str, Any] | None = None
    notes: dict[str, Any] = field(default_factory=dict)


def _row(conn: sqlite3.Connection, sql: str, params: tuple[Any, ...]) -> Any:
    try:
        return conn.execute(sql, params).fetchone()
    except sqlite3.Error:
        return None


def read_issue_row(conn: sqlite3.Connection, issue_id: str) -> Any:
    """读 Issue 行（只读；缺表 / 读失败 ⇒ ``None``）。"""
    text = str(issue_id or "").strip()
    if not text or not guard.has_table(conn, TABLE_ISSUES):
        return None
    return _row(conn, f"SELECT * FROM {TABLE_ISSUES} WHERE id = ?", (text,))


def read_task_row(conn: sqlite3.Connection, task_id: str) -> Any:
    """读 Task 行（只读；缺表 / 读失败 ⇒ ``None``）。"""
    text = str(task_id or "").strip()
    if not text or not guard.has_table(conn, TABLE_TASKS):
        return None
    return _row(conn, f"SELECT * FROM {TABLE_TASKS} WHERE id = ?", (text,))


def _cell(row: Any, name: str, default: Any = None) -> Any:
    if row is None:
        return default
    try:
        return row[name]
    except (KeyError, IndexError):
        return default


def _issue_target_version(conn: sqlite3.Connection, issue_id: str) -> str:
    if not guard.has_table(conn, TABLE_ISSUE_VERSIONS):
        return ""
    row = _row(
        conn,
        f"SELECT version_id FROM {TABLE_ISSUE_VERSIONS}"
        " WHERE issue_id = ? AND relation = 'target' AND removed_at_ms IS NULL"
        " ORDER BY added_at_ms DESC, rowid DESC LIMIT 1",
        (str(issue_id or ""),),
    )
    return str(_cell(row, "version_id", "") or "") if row is not None else ""


def _issue_roles(conn: sqlite3.Connection, issue_id: str) -> dict[str, str]:
    if not guard.has_table(conn, TABLE_ISSUE_ROLES):
        return {}
    try:
        rows = conn.execute(
            f"SELECT role_key, assignee_uid FROM {TABLE_ISSUE_ROLES} WHERE issue_id = ?"
            " ORDER BY role_key",
            (str(issue_id or ""),),
        ).fetchall()
    except sqlite3.Error:
        return {}
    out: dict[str, str] = {}
    for row in rows:
        uid = str(_cell(row, "assignee_uid", "") or "").strip()
        if uid:
            out[str(_cell(row, "role_key", "") or "")] = uid
    return out


def _custom_fields_projection(
    conn: sqlite3.Connection, entity_type: str, entity_id: str, project_id: str
) -> dict[str, Any]:
    """``custom_fields`` 投影：``{key: 解码值}``（§4.3 / §8.3）。

    只含本项目已选择、覆盖该实体类型、对该实体可见（非 ``managers``）且有值的字段。
    任何读失败（缺表 / SQL 错 / 选择表损坏）⇒ 空映射（fail-closed，路径不出现）。
    """
    if not project_id:
        return {}
    try:
        return field_values.value_map_for_entity(
            conn,
            entity_type=entity_type,
            entity_id=entity_id,
            project_id=project_id,
            project_role=RUNTIME_FIELD_ROLE,
        )
    except Exception:  # noqa: BLE001 - 读失败一律按缺失（fail closed）
        return {}


def issue_projection(conn: sqlite3.Connection, issue_id: str) -> dict[str, Any] | None:
    """``issue.*`` 只读投影（§4.3 白名单字段）；Issue 不存在 ⇒ ``None``。"""
    row = read_issue_row(conn, issue_id)
    if row is None:
        return None
    key = str(_cell(row, "id", "") or "")
    try:
        policy_key = status_policy.policy_key_of(row)
    except Exception:  # noqa: BLE001 - 策略 key 解析失败当作缺失（fail closed）
        policy_key = ""
    archived_raw = _cell(row, "archived_at")
    return {
        "id": key,
        "status": str(_cell(row, "status", "") or ""),
        "issue_type": str(_cell(row, "type", "") or ""),
        "business_line_key": str(_cell(row, "business_line_key", "") or ""),
        "workflow_policy_key": policy_key,
        "target_version": _issue_target_version(conn, key),
        "assignee": str(_cell(row, "assignee", "") or ""),
        "owner": str(_cell(row, "owner", "") or ""),
        "archived": bool(archived_raw) or str(_cell(row, "status", "") or "") == "archived",
        "roles": _issue_roles(conn, key),
        "custom_fields": _custom_fields_projection(
            conn, "issue", key, str(_cell(row, "project_id", "") or "")
        ),
    }


def task_projection(conn: sqlite3.Connection, task_id: str) -> dict[str, Any] | None:
    """``task.*`` 只读投影；Task 不存在 ⇒ ``None``。"""
    row = read_task_row(conn, task_id)
    if row is None:
        return None
    key = str(_cell(row, "id", "") or "")
    issue_id = str(_cell(row, "issue_id", "") or "")
    issue_row = read_issue_row(conn, issue_id) if issue_id else None
    project_id = str(_cell(issue_row, "project_id", "") or "") if issue_row is not None else ""
    return {
        "id": key,
        "issue_id": issue_id,
        "status": str(_cell(row, "status", "") or ""),
        "role_key": str(_cell(row, "role_key", "") or ""),
        "assignee": str(_cell(row, "assignee", "") or ""),
        "custom_fields": _custom_fields_projection(conn, "task", key, project_id),
    }


def project_projection(conn: sqlite3.Connection, project_id: str) -> dict[str, Any] | None:
    """``project.*`` 只读投影（只给 ``id``；不暴露成员等敏感集合，§4.3）。"""
    text = str(project_id or "").strip()
    if not text:
        return None
    row = _row(conn, "SELECT id FROM projects WHERE id = ?", (text,))
    if row is None:
        return None
    return {"id": str(_cell(row, "id", "") or "")}


def resolve_resource(
    conn: sqlite3.Connection, event: Mapping[str, Any]
) -> tuple[str, str]:
    """事件 ⇒ ``(issue_id, task_id)``（动作只作用于事件引用的资源，§7）。

    - ``resource_type`` 是 ``issue`` / ``story`` ⇒ ``resource_id`` 就是 Issue；
    - ``task`` ⇒ 查 Task 行取 ``issue_id``；
    - ``delivery`` ⇒ 查交付清单的 ``task_id`` 再取 Issue（``agent_run`` 形态没有 Task ⇒ 空）；
    - ``version`` / ``project`` / 未知 ⇒ 没有 Issue / Task（空串）——动作会显式失败
      （``automation_resource_unresolved``），不猜一个「随便哪个 Issue」。
    """
    resource_type = str(event.get("resource_type") or "").strip().lower()
    resource_id = str(event.get("resource_id") or "").strip()
    if not resource_id:
        return "", ""
    if resource_type in _RESOURCE_ISSUE:
        return resource_id, ""
    if resource_type == _RESOURCE_TASK:
        row = read_task_row(conn, resource_id)
        if row is None:
            return "", resource_id
        return str(_cell(row, "issue_id", "") or ""), resource_id
    if resource_type == _RESOURCE_DELIVERY:
        if not guard.has_table(conn, TABLE_DELIVERIES):
            return "", ""
        row = _row(
            conn,
            f"SELECT task_id FROM {TABLE_DELIVERIES} WHERE delivery_id = ?",
            (resource_id,),
        )
        task_id = str(_cell(row, "task_id", "") or "") if row is not None else ""
        if not task_id:
            return "", ""
        task_row = read_task_row(conn, task_id)
        if task_row is None:
            return "", task_id
        return str(_cell(task_row, "issue_id", "") or ""), task_id
    return "", ""


def build_event_context(
    conn: sqlite3.Connection, event: Mapping[str, Any]
) -> EventContext:
    """组装 :class:`EventContext`（信封 + 三类只读投影 + 解析出的资源 id）。"""
    issue_id, task_id = resolve_resource(conn, event)
    for candidate in (issue_id, task_id):
        if candidate and any(ch in str(candidate) for ch in " \t\r\n"):
            # 资源 id 含空白 ⇒ 读不到（也绝不当成 SQL 片段），按缺失处理
            issue_id, task_id = "", ""
            break
    issue = issue_projection(conn, issue_id) if issue_id else None
    task = task_projection(conn, task_id) if task_id else None
    project_id = str(event.get("project_id") or "").strip()
    project = project_projection(conn, project_id) if project_id else None
    context = condition_model.ConditionContext(
        event=dict(event),
        issue=issue,
        task=task,
        project=project,
    )
    return EventContext(
        event=dict(event),
        condition_context=context,
        issue_id=issue_id if issue is not None else "",
        task_id=task_id if task is not None else "",
        issue=issue,
        task=task,
        project=project,
        notes={"declared_issue_id": issue_id, "declared_task_id": task_id},
    )


__all__ = [
    "RUNTIME_FIELD_ROLE",
    "EventContext",
    "build_event_context",
    "issue_projection",
    "project_projection",
    "read_issue_row",
    "read_task_row",
    "resolve_resource",
    "task_projection",
]
