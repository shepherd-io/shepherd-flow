"""0.7.1 · #260 M3 · 自定义字段**值层**（读投影 / 写权限判据 / 历史）。

真源：``docs/design/custom-fields.md`` §6.3（字段值权限）/ §6.4（读可见性）/
§7.3（值 API）/ §7.4（读模型）/ §8.1（值事件）。

为什么单独一层：值读投影要在**四个读面**用同一份可见性口径（Issue 详情、列表
``include=fields``、``GET .../fields``、history），写路径也要在**四个写入口**用
同一份可写口径（``PATCH .../fields``、``DELETE .../fields/{key}``、``create_issue``、
``append_task``）。各写一遍迟早出现「写得进读不出」或「读得到写不进」。

本模块**只读**：不写 ``field_values`` / ``field_events`` / ``domain_events`` ——
那些写动作全在 :mod:`shepherd.flow.commands`（写命令的事务边界在那里）。
"""

from __future__ import annotations

import sqlite3
from typing import Any

from shepherd.flow import _sqlite_guard as guard
from shepherd.flow import custom_fields as cf
from shepherd.flow import field_selection

#: 单次批量写字段上限（§6.5）。
VALUE_BATCH_LIMIT = 50

#: ``PATCH .../fields`` 的 body 字段闭集。
FIELD_VALUE_BODY_FIELDS: tuple[str, ...] = ("values", "expected_revisions")

#: 项目内**无条件可写**值字段的角色（§6.3：项目 maintainer / owner）。
FIELD_ADMIN_ROLES: tuple[str, ...] = ("owner", "maintainer")

#: 升级后按「项目管理员」口径读 ``visibility=managers`` 的角色集合。
MANAGER_ROLES: tuple[str, ...] = FIELD_ADMIN_ROLES

#: 写成 ``source='api'`` 的主体种类（集成 principal：应用型主体）。
#: 人类 / 智能体交互写值 = ``manual``（§3.4：人类交互写值 manual、其他 API 集成路径 api）。
INTEGRATION_KINDS: tuple[str, ...] = ("app",)


def tables_present(conn: sqlite3.Connection | None) -> bool:
    """值层两张表是否在位（老库 / 迁移未跑 ⇒ 读面按「没有值」投影，不炸）。"""
    return guard.has_table(conn, "field_values") and guard.has_table(conn, "field_events")


# ── 写权限判据（§6.3 · §6.4）───────────────────────────────────────────────


def editable_roles(field_def: Any) -> tuple[str, ...]:
    """``editable_roles_json`` ⇒ 项目角色闭集（坏 JSON ⇒ 缺省集，fail-closed 到默认）。"""
    raw = field_def["editable_roles_json"] if field_def is not None else None
    parsed = guard.loads(raw, None)
    if not isinstance(parsed, list):
        return tuple(cf.DEFAULT_EDITABLE_ROLES)
    roles = tuple(str(item or "").strip().lower() for item in parsed if str(item or "").strip())
    return roles or tuple(cf.DEFAULT_EDITABLE_ROLES)


def can_edit(field_def: Any, project_role: str, *, owns_entity: bool) -> bool:
    """该主体能不能写这个字段的值（§6.3）。

    - 项目 ``maintainer`` / ``owner``：无条件可写；
    - 否则必须是「对该实体有责任关系」（Issue owner/assignee、Task assignee）**且**
      项目角色在 ``editable_roles_json`` 内；
    - ``reporter`` 默认不在 ``editable_roles_json``（缺省集）⇒ 不可写。

    ``editable_roles_json`` 只按 ``project_members`` 的**项目角色**收窄，不混用 0.6
    Issue 角色（``workflow_roles``）。
    """
    role = str(project_role or "").strip().lower()
    if role in FIELD_ADMIN_ROLES:
        return True
    if not role or not owns_entity:
        return False
    return role in editable_roles(field_def)


def field_visible(field_def: Any, project_role: str) -> bool:
    """读可见性（§6.4）：``managers`` 仅 maintainer / owner；``project`` 成员可读。

    ``identity`` 字段的 ``public`` 不走这里（§9.2 另有口径）。未知取值 fail-closed。
    """
    visibility = str(field_def["visibility"] or "").strip().lower()
    role = str(project_role or "").strip().lower()
    if visibility == "managers":
        return role in MANAGER_ROLES
    if visibility in ("project", "public"):
        return bool(role)
    return False


def source_for_subject(subject: Any) -> str:
    """主体 ⇒ 值 ``source``（§3.4）：应用型主体（集成 principal）写 ``api``，其余 ``manual``。"""
    kind = str(getattr(subject, "kind", "") or "").strip().lower()
    return "api" if kind in INTEGRATION_KINDS else cf.DEFAULT_SOURCE


# ── 字段解析（值写面的「可用性」判据）───────────────────────────────────────


def field_def_for_key(conn: sqlite3.Connection | None, key: str) -> sqlite3.Row | None:
    """按 ``key`` 找定义行：**活跃优先**；没有活跃行时取最近一条归档行。

    归档行取回来只是为了把「归档了」与「根本没有这个 key」分开报（400
    ``field_not_selected_in_project`` + ``reason='field_archived'`` vs 400
    ``unknown_field``），不参与任何写入。
    """
    key_s = str(key or "").strip()
    if not key_s or conn is None:
        return None
    row = field_selection.active_field_by_key(conn, key_s)
    if row is not None:
        return row
    try:
        return conn.execute(
            "SELECT * FROM field_defs WHERE key = ?"
            " ORDER BY archived_at_ms DESC, field_id DESC LIMIT 1",
            (key_s,),
        ).fetchone()
    except sqlite3.Error:
        return None


def usable_field(
    conn: sqlite3.Connection | None,
    *,
    project_id: str,
    entity_type: str,
    project_role: str,
    key: str,
) -> tuple[sqlite3.Row | None, str]:
    """字段在「项目 + 落点实体 + 调用者」这一面上能不能用。

    返回 ``(row, reason)``；``row is None`` 时 ``reason`` 是稳定原因串：

    - ``unknown_field`` —— 定义不存在（**或**对调用者不可见：``visibility=managers``
      的非管理者一律按不存在处理，防侧信道，§6.4 / §12）；
    - ``field_archived`` / ``applies_to_mismatch`` / ``not_selected`` —— 可见但不可用
      （统一 400 ``field_not_selected_in_project``，§7.3）。
    """
    row = field_def_for_key(conn, key)
    if row is None:
        return None, "unknown_field"
    if not field_visible(row, project_role):
        # 先判可见性：不可见字段与不存在的字段响应一致（不泄漏存在性）。
        return None, "unknown_field"
    if row["archived_at_ms"] is not None:
        return None, "field_archived"
    allowed = field_selection.ENTITY_APPLIES_TO.get(str(entity_type or "").strip())
    if allowed is None or str(row["applies_to"] or "") not in allowed:
        return None, "applies_to_mismatch"
    if not field_selection.field_enabled(conn, project_id, str(row["key"]), entity_type):
        return None, "not_selected"
    return row, ""


# ── 读投影 ────────────────────────────────────────────────────────────────


def visible_value_fields(
    conn: sqlite3.Connection | None,
    project_id: str,
    entity_type: str,
    project_role: str,
) -> list[sqlite3.Row]:
    """本项目已选择 **且** 对调用者可见的字段定义行（按 ``key`` 升序）。"""
    rows = field_selection.enabled_field_rows(conn, project_id, entity_type)
    return [row for row in rows if field_visible(row, project_role)]


def value_rows_for_entities(
    conn: sqlite3.Connection | None,
    entity_type: str,
    entity_ids: list[str],
) -> dict[str, dict[str, sqlite3.Row]]:
    """批量取值行：``{entity_id: {field_id: row}}``（一次查询，不逐行 N+1）。"""
    ids = [str(item or "") for item in entity_ids if str(item or "")]
    if not ids or conn is None or not guard.has_table(conn, "field_values"):
        return {}
    placeholders = ",".join("?" for _ in ids)
    out: dict[str, dict[str, sqlite3.Row]] = {}
    try:
        rows = conn.execute(
            "SELECT field_id, entity_type, entity_id, value_json, revision, source,"
            " updated_at_ms"
            f" FROM field_values WHERE entity_type = ? AND entity_id IN ({placeholders})",
            (str(entity_type or ""), *ids),
        ).fetchall()
    except sqlite3.Error:
        return {}
    for row in rows:
        out.setdefault(str(row["entity_id"]), {})[str(row["field_id"])] = row
    return out


def value_rows_for_entity(
    conn: sqlite3.Connection | None, entity_type: str, entity_id: str
) -> dict[str, sqlite3.Row]:
    return value_rows_for_entities(conn, entity_type, [str(entity_id or "")]).get(
        str(entity_id or ""), {}
    )


def _decode(field_def: Any, value_json: str) -> Any:
    """decode 一个值；坏值不炸读面（读面按缺失处理，fail-closed）。"""
    try:
        return cf.decode(field_def, value_json)
    except cf.CustomFieldError:
        return None
    except Exception:  # pragma: no cover - 防御：读面永不因坏 JSON 500
        return None


def value_map_for_entities(
    conn: sqlite3.Connection | None,
    *,
    entity_type: str,
    entity_ids: list[str],
    project_id: str,
    project_role: str,
) -> dict[str, dict[str, Any]]:
    """读模型的 ``fields``：``{entity_id: {key: 解码后的值}}``（§7.4）。

    只含**本项目已选择且对调用者可见**、且有值的字段；调用方没值的实体给 ``{}``。
    """
    ids = [str(item or "") for item in entity_ids if str(item or "")]
    out: dict[str, dict[str, Any]] = {eid: {} for eid in ids}
    if not ids or conn is None or not guard.has_table(conn, "field_values"):
        return out
    fields = visible_value_fields(conn, project_id, entity_type, project_role)
    if not fields:
        return out
    by_entity = value_rows_for_entities(conn, entity_type, ids)
    for entity_id, by_field in by_entity.items():
        bucket = out.setdefault(entity_id, {})
        for field_def in fields:
            row = by_field.get(str(field_def["field_id"]))
            if row is None:
                continue
            bucket[str(field_def["key"])] = _decode(field_def, str(row["value_json"] or ""))
    return out


def value_map_for_entity(
    conn: sqlite3.Connection | None,
    *,
    entity_type: str,
    entity_id: str,
    project_id: str,
    project_role: str,
) -> dict[str, Any]:
    return value_map_for_entities(
        conn,
        entity_type=entity_type,
        entity_ids=[str(entity_id or "")],
        project_id=project_id,
        project_role=project_role,
    ).get(str(entity_id or ""), {})


def values_with_revision(
    conn: sqlite3.Connection | None,
    *,
    entity_type: str,
    entity_id: str,
    project_id: str,
    project_role: str,
) -> dict[str, dict[str, Any]]:
    """``GET .../fields`` 的读面（§7.3 · 0.7.1 · #260 M3）。

    本项目**已选择且对调用者可见**的字段逐个 key（按 key 升序 —— ``enabled_field_rows``
    已按 key 排）：

    - 无值（没有 ``field_values`` 行）：``{value: None, revision: 0, value_type, source: ""}``
      —— 空值**不是** 0 / 空串；
    - 有值：解码后的值、``revision``、``value_type``、``source``、``updated_at_ms``。
    """
    eid = str(entity_id or "")
    out: dict[str, dict[str, Any]] = {}
    if conn is None or not guard.has_table(conn, "field_values"):
        return out
    fields = visible_value_fields(conn, project_id, entity_type, project_role)
    if not fields:
        return out
    by_field = value_rows_for_entity(conn, entity_type, eid)
    for field_def in fields:
        key = str(field_def["key"])
        value_type = str(field_def["value_type"] or "")
        row = by_field.get(str(field_def["field_id"]))
        if row is None:
            out[key] = {
                "value": None,
                "revision": 0,
                "value_type": value_type,
                "source": "",
            }
            continue
        columns = set(row.keys())
        out[key] = {
            "value": _decode(field_def, str(row["value_json"] or "")),
            "revision": int(row["revision"] or 0),
            "value_type": value_type,
            "source": str(row["source"] or "") if "source" in columns else "",
            "updated_at_ms": int(row["updated_at_ms"] or 0)
            if "updated_at_ms" in columns
            else 0,
        }
    return out


# ── 值服务门面（API / ``required_at`` 只经由这些入口）─────────────────────


def _role_of_context(context: Any) -> str:
    """``context`` ⇒ 项目角色：支持 ``None`` / 角色串 / 映射 / 带 ``project_role`` 的对象。"""
    if context is None:
        return ""
    if isinstance(context, str):
        return context
    if isinstance(context, dict):
        return str(context.get("project_role") or "")
    return str(getattr(context, "project_role", "") or "")


def read_values(
    conn: sqlite3.Connection | None,
    entity_type: str,
    entity_id: str,
    project_id: str,
    context: Any = None,
) -> dict[str, dict[str, Any]]:
    """``GET /v1/{issues|tasks}/{id}/fields`` 的唯一读入口（§7.3）。"""
    return values_with_revision(
        conn,
        entity_type=str(entity_type or ""),
        entity_id=str(entity_id or ""),
        project_id=str(project_id or ""),
        project_role=_role_of_context(context),
    )


def history(
    conn: sqlite3.Connection | None,
    *,
    entity_type: str,
    entity_id: str,
    field_def: Any,
) -> list[dict[str, Any]]:
    """某实体上某字段的值历史（``set`` / ``clear``，按 ``event_id`` 升序）。"""
    return history_events(
        conn,
        field_id=str(field_def["field_id"]) if field_def is not None else "",
        entity_type=str(entity_type or ""),
        entity_id=str(entity_id or ""),
        field_def=field_def,
    )


def missing_required(
    conn: sqlite3.Connection | None,
    *,
    entity_type: str,
    entity_id: str,
    project_id: str,
    effect: str,
) -> list[str]:
    """``required_at == effect`` 且该实体**没有值**的已选字段 key（升序）。

    ``required_at`` 守卫唯一判据（§5）：只查**已选**字段；``field_values`` 行存在即算有值
    （值本身的合法性在写入时已校验）。
    """
    if conn is None or not project_id or not tables_present(conn):
        return []
    rows = field_selection.enabled_field_rows(conn, project_id, entity_type)
    required = [
        row
        for row in rows
        if str(row["required_at"] or "").strip().lower()
        == str(effect or "").strip().lower()
    ]
    if not required:
        return []
    have = value_rows_for_entity(conn, entity_type, entity_id)
    return sorted(
        str(row["key"]) for row in required if str(row["field_id"]) not in have
    )


def write_values(*args: Any, **kwargs: Any) -> Any:
    """值写入口（``PATCH .../fields``）—— 事务 / 幂等 / 事件在 :mod:`commands`。

    这里只做门面转发：API 层不直接认 ``commands`` 的内部函数名，值面的入口收在这个
    模块里（延迟 import，避免 ``commands`` ↔ ``field_values`` 的循环导入）。
    """
    from shepherd.flow import commands as flow_commands

    return flow_commands.set_custom_field_values(*args, **kwargs)


def clear_value(*args: Any, **kwargs: Any) -> Any:
    """值清除入口（``DELETE .../fields/{key}``）—— 门面转发到 :mod:`commands`。"""
    from shepherd.flow import commands as flow_commands

    return flow_commands.clear_custom_field_value(*args, **kwargs)


# ── 历史（append-only 值事件）──────────────────────────────────────────────


def history_events(
    conn: sqlite3.Connection | None,
    *,
    field_id: str,
    entity_type: str,
    entity_id: str,
    field_def: Any = None,
) -> list[dict[str, Any]]:
    """某实体上某字段的 ``field_events``（只取 ``set`` / ``clear``，按事件顺序）。

    定义事件（``def_*``，``entity_type='field'``）与别的实体天然被 WHERE 挡掉。
    值解码用当前定义（历史值不因定义后续收紧而读不回来，§3.3「历史数据不追溯」）。
    """
    if conn is None or not guard.has_table(conn, "field_events"):
        return []
    try:
        rows = conn.execute(
            "SELECT event_id, action, old_value_json, new_value_json, source,"
            " actor_uid, actor_kind, request_id, created_at_ms"
            " FROM field_events"
            " WHERE field_id = ? AND entity_type = ? AND entity_id = ?"
            "   AND action IN ('set','clear')"
            " ORDER BY event_id ASC",
            (str(field_id or ""), str(entity_type or ""), str(entity_id or "")),
        ).fetchall()
    except sqlite3.Error:
        return []
    events_out: list[dict[str, Any]] = []
    for row in rows:
        old_json = str(row["old_value_json"] or "")
        new_json = str(row["new_value_json"] or "")
        events_out.append(
            {
                "event_id": int(row["event_id"] or 0),
                "action": str(row["action"] or ""),
                "old_value": _decode(field_def, old_json) if old_json else None,
                "new_value": _decode(field_def, new_json) if new_json else None,
                "source": str(row["source"] or ""),
                "actor_uid": str(row["actor_uid"] or ""),
                "actor_kind": str(row["actor_kind"] or ""),
                "request_id": str(row["request_id"] or ""),
                "created_at_ms": int(row["created_at_ms"] or 0),
            }
        )
    return events_out
