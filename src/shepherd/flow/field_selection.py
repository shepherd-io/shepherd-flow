"""自定义字段 · 项目字段选择（0.7.1 · #260 M2）· Per-project field selection.

字段**定义**是全局目录（``field_defs``，一份词表）；项目只保存「启用哪些全局
Issue / Task 字段」的选择（``project_field_selections`` 头行 +
``project_field_selection_items`` 明细）。本模块是这份选择的**单一读真源**：
项目字段读面、写侧校验、后续 M3 值路径 / M4 投影 / M5 过滤排序都调这里，不各自
拼 SQL。

口径（与 ``docs/design/custom-fields.md`` §2.2 / §7.2 逐条对应）：

1. **默认 opt-in（与角色选择相反）**：没有选择头行 = ``mode='selected'`` + 空明细
   = 一个 Issue / Task 自定义字段都不启用。新建全局字段不会突袭任何 ``selected``
   项目。``selection_mode='all'`` 是**显式**选择：所有当前及未来匹配 ``applies_to``
   的未归档全局字段自动生效。
2. **identity 字段永不参与项目选择**：``applies_to='identity'`` 的字段不出现在
   项目字段视图里，也不在 ``selected_field_ids`` / ``field_enabled`` 的结果里。
3. **选择是过滤器不是授权**：``visibility`` / ``editable_roles_json`` 仍按全局定义
   与项目成员关系判定；这里只回答「这个字段在这个项目里启用了没有」。
4. **选择收窄不改规则**：被自动化规则引用的字段未被选中 / 已归档 / ``applies_to``
   错配时，只在 ``unavailable_references`` 里显式暴露，不自动改规则（运行期
   fail-closed 由 M4 落地）。

Design: docs/design/custom-fields.md
"""

from __future__ import annotations

import sqlite3
from typing import Any

from . import _sqlite_guard as guard
from . import custom_fields as cf

# ── 稳定标识 ────────────────────────────────────────────────────────────────

#: 显式全量：所有当前及未来匹配 applies_to 的未归档全局字段自动生效。
MODE_ALL = "all"
#: 显式 allow-list：只启用 items 里的字段（缺头行也按这一档，但为空）。
MODE_SELECTED = "selected"
SELECTION_MODES: tuple[str, ...] = (MODE_ALL, MODE_SELECTED)

#: 读面 / 拒绝细节共用的稳定原因串。
REASON_NOT_SELECTED = "not_selected"
REASON_UNKNOWN_FIELD = "unknown_field"
REASON_FIELD_ARCHIVED = "field_archived"
REASON_APPLIES_TO_MISMATCH = "applies_to_mismatch"

#: 实体 → 覆盖它的 ``applies_to`` 取值（``both`` = Issue + Task；identity 不参与）。
ENTITY_APPLIES_TO: dict[str, tuple[str, ...]] = {
    "issue": ("issue", "both"),
    "task": ("task", "both"),
}

#: 可被项目选择的 ``applies_to`` 取值（identity 不可选）。
SELECTABLE_APPLIES_TO: tuple[str, ...] = ("issue", "task", "both")

#: ``field_in_use`` 证据的 entity id 上限（拒绝细节里只留可定位的一段）。
IN_USE_EVIDENCE_LIMIT = 20

#: 稳定拒绝码（与 ``shepherd.flow.custom_fields`` 同名常量同串）。
CODE_FIELD_IN_USE = cf.FIELD_IN_USE
CODE_FIELD_NOT_PROJECT_SELECTABLE = cf.FIELD_NOT_PROJECT_SELECTABLE
CODE_UNKNOWN_FIELD = cf.UNKNOWN_FIELD


# ── 基础读取 ────────────────────────────────────────────────────────────────


def tables_present(conn: sqlite3.Connection | None) -> bool:
    """选择存储是否就绪（老库缺表 ⇒ 按「未启用选择」= 空 opt-in 降级）。"""
    return guard.has_table(conn, "field_defs") and guard.has_table(
        conn, "project_field_selections"
    ) and guard.has_table(conn, "project_field_selection_items")


def read_selection(conn: sqlite3.Connection | None, project_id: str) -> dict[str, Any]:
    """某项目的字段选择头行 + 明细。

    没有头行 ⇒ ``mode='selected'``、``field_keys=[]``、``explicit=False``、
    ``revision=0``（默认 opt-in：一个字段都不启用）。
    """
    pid = str(project_id or "").strip()
    out: dict[str, Any] = {
        "project_id": pid,
        "mode": MODE_SELECTED,
        "field_keys": [],
        "explicit": False,
        "updated_by": "",
        "updated_at_ms": 0,
        "revision": 0,
    }
    if conn is None or not guard.has_table(conn, "project_field_selections"):
        return out
    row = conn.execute(
        "SELECT selection_mode, updated_by, updated_at_ms, revision"
        " FROM project_field_selections WHERE project_id = ?",
        (pid,),
    ).fetchone()
    if row is None:
        return out
    mode = str(row[0] or "").strip().lower()
    out["mode"] = mode if mode in SELECTION_MODES else MODE_SELECTED
    out["explicit"] = True
    out["updated_by"] = str(row[1] or "")
    out["updated_at_ms"] = int(row[2] or 0)
    out["revision"] = int(row[3] or 0)
    if out["mode"] == MODE_SELECTED and guard.has_table(
        conn, "project_field_selection_items"
    ):
        rows = conn.execute(
            "SELECT f.key FROM project_field_selection_items it"
            " JOIN field_defs f ON f.field_id = it.field_id"
            " WHERE it.project_id = ?",
            (pid,),
        ).fetchall()
        out["field_keys"] = sorted(
            {str(item[0] or "").strip() for item in rows if str(item[0] or "").strip()}
        )
    return out


def field_def_rows(
    conn: sqlite3.Connection | None,
    *,
    include_archived: bool = False,
    applies_to: tuple[str, ...] | list[str] | None = None,
) -> list[sqlite3.Row]:
    """全局定义行（按 ``key`` 升序，读面确定性）。缺表 ⇒ 空清单。"""
    if conn is None or not guard.has_table(conn, "field_defs"):
        return []
    sql = "SELECT * FROM field_defs WHERE 1=1"
    params: list[Any] = []
    if not include_archived:
        sql += " AND archived_at_ms IS NULL"
    if applies_to:
        marks = ",".join("?" for _ in applies_to)
        sql += f" AND applies_to IN ({marks})"
        params.extend(str(item) for item in applies_to)
    sql += " ORDER BY key ASC"
    try:
        return list(conn.execute(sql, tuple(params)).fetchall())
    except sqlite3.Error:
        return []


def field_def_by_id(conn: sqlite3.Connection | None, field_id: str) -> sqlite3.Row | None:
    """按 ``field_id`` 取定义行（含归档行）。"""
    fid = str(field_id or "").strip()
    if not fid or conn is None or not guard.has_table(conn, "field_defs"):
        return None
    try:
        return conn.execute("SELECT * FROM field_defs WHERE field_id = ?", (fid,)).fetchone()
    except sqlite3.Error:
        return None


def active_field_by_key(conn: sqlite3.Connection | None, key: str) -> sqlite3.Row | None:
    """按 ``key`` 取**未归档**定义行（活跃 key 全局唯一）。"""
    text = str(key or "").strip()
    if not text or conn is None or not guard.has_table(conn, "field_defs"):
        return None
    try:
        return conn.execute(
            "SELECT * FROM field_defs WHERE key = ? AND archived_at_ms IS NULL", (text,)
        ).fetchone()
    except sqlite3.Error:
        return None


# ── 可用字段（唯一真源）────────────────────────────────────────────────────


def selected_field_ids(
    conn: sqlite3.Connection | None, project_id: str, entity_type: str
) -> set[str]:
    """项目在给定实体类型上启用的字段 id 集合（identity 永远为空集）。

    - 无头行 / ``selected``：明细里的字段（且必须未归档并覆盖该实体类型）；
    - ``all``：所有未归档且 ``applies_to`` 覆盖该实体类型的全局字段（含未来新建的）。
    """
    entity = str(entity_type or "").strip()
    allowed = ENTITY_APPLIES_TO.get(entity)
    if allowed is None or conn is None:
        return set()
    selection = read_selection(conn, project_id)
    if selection["mode"] == MODE_ALL:
        return {
            str(row["field_id"])
            for row in field_def_rows(conn, applies_to=allowed)
        }
    if not guard.has_table(conn, "project_field_selection_items"):
        return set()
    rows = conn.execute(
        "SELECT f.field_id, f.applies_to FROM project_field_selection_items it"
        " JOIN field_defs f ON f.field_id = it.field_id"
        " WHERE it.project_id = ? AND f.archived_at_ms IS NULL",
        (str(project_id or "").strip(),),
    ).fetchall()
    return {
        str(row[0])
        for row in rows
        if str(row[1] or "") in allowed
    }


def field_enabled(
    conn: sqlite3.Connection | None,
    project_id: str,
    key: str,
    entity_type: str,
) -> bool:
    """字段 ``key`` 在项目 ``project_id`` 的 ``entity_type`` 落点上是否启用。

    判据依次：全局未归档 + ``applies_to`` 覆盖该实体类型 + 项目已选择（``all`` 或
    明细有行）。identity 字段 / identity 落点恒 ``False``。
    """
    entity = str(entity_type or "").strip()
    allowed = ENTITY_APPLIES_TO.get(entity)
    if allowed is None or conn is None:
        return False
    row = active_field_by_key(conn, key)
    if row is None:
        return False
    if str(row["applies_to"] or "") not in allowed:
        return False
    selection = read_selection(conn, project_id)
    if selection["mode"] == MODE_ALL:
        return True
    if not guard.has_table(conn, "project_field_selection_items"):
        return False
    found = conn.execute(
        "SELECT 1 FROM project_field_selection_items WHERE project_id = ? AND field_id = ?",
        (str(project_id or "").strip(), str(row["field_id"])),
    ).fetchone()
    return found is not None


def selection_revision(conn: sqlite3.Connection | None, project_id: str) -> int:
    """项目字段选择 revision（无头行 ⇒ 0）。"""
    return int(read_selection(conn, project_id)["revision"])


def enabled_field_rows(
    conn: sqlite3.Connection | None, project_id: str, entity_type: str
) -> list[sqlite3.Row]:
    """项目在给定实体类型上启用的未归档字段定义行（按 ``key`` 升序）。"""
    allowed = ENTITY_APPLIES_TO.get(str(entity_type or "").strip())
    if allowed is None:
        return []
    ids = selected_field_ids(conn, project_id, entity_type)
    if not ids:
        return []
    return [
        row
        for row in field_def_rows(conn, applies_to=allowed)
        if str(row["field_id"]) in ids
    ]


# ── 自动规则引用（只暴露，不修改）────────────────────────────────────────


def _rule_field_refs(
    conn: sqlite3.Connection, project_id: str
) -> list[dict[str, str]]:
    """本项目未软删 automation 规则里的字段引用（条件双前缀 + 动作 ``field_key``）。"""
    if conn is None or not guard.has_table(conn, "automation_rules"):
        return []
    from . import automation_refs

    rows = conn.execute(
        "SELECT id, name, condition_json, actions_json FROM automation_rules"
        " WHERE project_id = ? AND deleted_at_ms IS NULL ORDER BY created_at_ms ASC, id ASC",
        (str(project_id or "").strip(),),
    ).fetchall()
    out: list[dict[str, str]] = []
    for row in rows:
        condition = automation_refs.loads_json(row["condition_json"], {})
        actions = automation_refs.loads_json(row["actions_json"], [])
        if not isinstance(actions, list):
            actions = []
        for ref in automation_refs.referenced_custom_field_refs(condition, actions):
            out.append(
                {
                    "rule_id": str(row["id"] or ""),
                    "rule_name": str(row["name"] or ""),
                    "field_key": ref["field_key"],
                    "surface": ref["surface"],
                    "path": ref.get("path", ""),
                    "entity_type": ref.get("entity_type", ""),
                }
            )
    return out


def _reference_reason(
    conn: sqlite3.Connection,
    field_key: str,
    entity_type: str,
    selected_keys: set[str],
) -> str:
    """单个引用点在项目里的不可用原因（空串 = 可用）。"""
    if conn is None or not guard.has_table(conn, "field_defs"):
        return REASON_UNKNOWN_FIELD
    row = conn.execute(
        "SELECT field_id, applies_to, archived_at_ms FROM field_defs"
        " WHERE key = ? ORDER BY archived_at_ms IS NULL DESC, rowid DESC LIMIT 1",
        (str(field_key or "").strip(),),
    ).fetchone()
    if row is None:
        return REASON_UNKNOWN_FIELD
    applies_to = str(row[1] or "")
    if row[2] is not None:
        return REASON_FIELD_ARCHIVED
    entity = str(entity_type or "").strip()
    if entity:
        allowed = ENTITY_APPLIES_TO.get(entity, ())
        if applies_to not in allowed:
            return REASON_APPLIES_TO_MISMATCH
    elif applies_to not in SELECTABLE_APPLIES_TO:
        return REASON_APPLIES_TO_MISMATCH
    if field_key not in selected_keys:
        return REASON_NOT_SELECTED
    return ""


def reference_reason(
    conn: sqlite3.Connection | None,
    project_id: str,
    field_key: str,
    entity_type: str = "",
) -> str:
    """单个字段引用点在项目里的不可用原因（空串 = 可用）：未知 / 归档 / 实体错配 / 未选。

    与 :func:`unavailable_references` 同一判据（那边是「本项目全部引用点」的批量读面，
    这里给写侧 checker 与 doctor F6 逐条点名用）。``entity_type`` 为空 ⇒ 只要求
    ``applies_to`` 是项目可选实体（issue / task / both）且已选，不细分落点。
    读失败一律 fail-closed（按未知字段）。
    """
    if conn is None:
        return REASON_UNKNOWN_FIELD
    try:
        selection = read_selection(conn, project_id)
        if selection["mode"] == MODE_ALL:
            selected_keys = {
                str(row["key"] or "")
                for row in field_def_rows(conn, applies_to=SELECTABLE_APPLIES_TO)
            }
        else:
            selected_keys = set(selection["field_keys"])
        return _reference_reason(conn, field_key, entity_type, selected_keys)
    except sqlite3.Error:
        return REASON_UNKNOWN_FIELD


def unavailable_references(
    conn: sqlite3.Connection | None, project_id: str
) -> list[dict[str, str]]:
    """本项目自动化规则引用了**不可用字段**的项（未选择 / 已归档 / applies_to 错配）。

    只暴露、不自动改规则（与 0.6 角色选择的 ``unavailable_references`` 同口径）。
    排序：rule_id → surface → path → field_key（确定性）。
    """
    if conn is None:
        return []
    refs = _rule_field_refs(conn, project_id)
    if not refs:
        return []
    selection = read_selection(conn, project_id)
    rows = field_def_rows(conn, applies_to=SELECTABLE_APPLIES_TO)
    if selection["mode"] == MODE_ALL:
        selected_keys = {str(row["key"] or "") for row in rows}
    else:
        selected_keys = set(selection["field_keys"])
    out: list[dict[str, str]] = []
    for ref in refs:
        reason = _reference_reason(
            conn,
            ref["field_key"],
            ref["entity_type"],
            selected_keys,
        )
        if not reason:
            continue
        out.append(
            {
                "kind": "automation_rule",
                "rule_id": ref["rule_id"],
                "rule_name": ref["rule_name"],
                "field_key": ref["field_key"],
                "surface": ref["surface"],
                "path": ref["path"],
                "entity_type": ref["entity_type"],
                "reason": reason,
            }
        )
    out.sort(key=lambda item: (item["rule_id"], item["surface"], item["path"], item["field_key"]))
    return out


# ── 生命周期证据：项目内仍有值的字段 ──────────────────────────────────────


def fields_in_use(
    conn: sqlite3.Connection | None,
    project_id: str,
    field_keys: list[str] | set[str] | tuple[str, ...],
) -> list[dict[str, Any]]:
    """本项目 Issue / Task 上仍有 ``field_values`` 的指定字段（移除保护证据）。

    Returns:
        ``[{"field_key", "count", "entity_ids": [...], "truncated": bool}]`` —— 按
        field_key 排序；只含真有值的条目。``identity`` 值不计入（全局属性，无项目作用域）。
    """
    keys = sorted({str(k or "").strip() for k in field_keys if str(k or "").strip()})
    if conn is None or not keys or not guard.has_table(conn, "field_values"):
        return []
    pid = str(project_id or "").strip()
    out: list[dict[str, Any]] = []
    for key in keys:
        row = conn.execute(
            "SELECT field_id FROM field_defs WHERE key = ? AND archived_at_ms IS NULL",
            (key,),
        ).fetchone()
        if row is None:
            continue
        field_id = str(row[0])
        ids: list[str] = []
        try:
            issue_rows = conn.execute(
                "SELECT fv.entity_id FROM field_values fv"
                " JOIN issues i ON i.id = fv.entity_id"
                " WHERE fv.field_id = ? AND fv.entity_type = 'issue' AND i.project_id = ?"
                " ORDER BY fv.entity_id",
                (field_id, pid),
            ).fetchall()
            ids.extend(str(item[0]) for item in issue_rows)
            task_rows = conn.execute(
                "SELECT fv.entity_id FROM field_values fv"
                " JOIN flow_tasks t ON t.id = fv.entity_id"
                " JOIN issues i ON i.id = t.issue_id"
                " WHERE fv.field_id = ? AND fv.entity_type = 'task' AND i.project_id = ?"
                " ORDER BY fv.entity_id",
                (field_id, pid),
            ).fetchall()
            ids.extend(str(item[0]) for item in task_rows)
        except sqlite3.Error:
            ids = []
        if not ids:
            continue
        out.append(
            {
                "field_key": key,
                "count": len(ids),
                "entity_ids": ids[:IN_USE_EVIDENCE_LIMIT],
                "truncated": len(ids) > IN_USE_EVIDENCE_LIMIT,
            }
        )
    return out


# ── 治理读面：mode=all 项目 / 选择分布 / 值计数 / usage ────────────────────


def all_mode_projects(conn: sqlite3.Connection | None) -> list[dict[str, str]]:
    """显式 ``mode='all'`` 的项目清单（``[{project_id, name}]``，按 project_id 升序）。"""
    if conn is None or not guard.has_table(conn, "project_field_selections"):
        return []
    sql = (
        "SELECT s.project_id, COALESCE(p.name, '') FROM project_field_selections s"
        " LEFT JOIN projects p ON p.id = s.project_id"
        " WHERE s.selection_mode = 'all' ORDER BY s.project_id ASC"
    )
    if not guard.has_table(conn, "projects"):
        sql = (
            "SELECT s.project_id, '' FROM project_field_selections s"
            " WHERE s.selection_mode = 'all' ORDER BY s.project_id ASC"
        )
    try:
        rows = conn.execute(sql).fetchall()
    except sqlite3.Error:
        return []
    return [{"project_id": str(row[0] or ""), "name": str(row[1] or "")} for row in rows]


def selected_projects(
    conn: sqlite3.Connection | None, field_id: str
) -> list[dict[str, str]]:
    """显式（``selected``）启用了该字段的项目清单（``[{project_id, name}]``）。"""
    if conn is None or not guard.has_table(conn, "project_field_selection_items"):
        return []
    sql = (
        "SELECT it.project_id, COALESCE(p.name, '')"
        " FROM project_field_selection_items it"
        " LEFT JOIN projects p ON p.id = it.project_id"
        " WHERE it.field_id = ? ORDER BY it.project_id ASC"
    )
    if not guard.has_table(conn, "projects"):
        sql = (
            "SELECT it.project_id, '' FROM project_field_selection_items it"
            " WHERE it.field_id = ? ORDER BY it.project_id ASC"
        )
    try:
        rows = conn.execute(sql, (str(field_id or ""),)).fetchall()
    except sqlite3.Error:
        return []
    return [{"project_id": str(row[0] or ""), "name": str(row[1] or "")} for row in rows]


def values_count(conn: sqlite3.Connection | None, field_id: str) -> dict[str, int]:
    """该字段 ``field_values`` 按 entity_type 分组计数（含 total）。"""
    out = {"issue": 0, "task": 0, "identity": 0, "total": 0}
    if conn is None or not guard.has_table(conn, "field_values"):
        return out
    try:
        rows = conn.execute(
            "SELECT entity_type, COUNT(*) FROM field_values WHERE field_id = ? GROUP BY entity_type",
            (str(field_id or ""),),
        ).fetchall()
    except sqlite3.Error:
        return out
    for entity_type, count in rows:
        name = str(entity_type or "")
        if name in out:
            out[name] = int(count or 0)
        out["total"] += int(count or 0)
    return out


def automation_references(
    conn: sqlite3.Connection | None, field_key: str
) -> dict[str, Any]:
    """跨全部项目扫描未软删 automation 规则对该字段 key 的引用（结构化）。

    读面**不因规则损坏而失败**：``find_field_rule_references`` 对坏规则抛
    ``FieldReferenceScanError``（写面归档必须 fail-closed），这里降级为空清单 ——
    但归档路径直接调 ``find_field_rule_references``，绝不复用这个降级结果。
    """
    out: dict[str, Any] = {"rule_ids": [], "projects": []}
    if conn is None or not guard.has_table(conn, "automation_rules"):
        return out
    from . import automation_refs

    try:
        details = automation_refs.find_field_rule_references(conn, field_key)
    except (automation_refs.FieldReferenceScanError, sqlite3.Error):
        details = []
    rule_ids: list[str] = []
    per_project: dict[str, list[str]] = {}
    for item in details:
        rid = str(item["rule_id"])
        if rid not in rule_ids:
            rule_ids.append(rid)
        pid = str(item.get("project_id") or "")
        bucket = per_project.setdefault(pid, [])
        if rid not in bucket:
            bucket.append(rid)
    names: dict[str, str] = {}
    if guard.has_table(conn, "projects") and per_project:
        marks = ",".join("?" for _ in per_project)
        try:
            for row in conn.execute(
                f"SELECT id, name FROM projects WHERE id IN ({marks})", tuple(per_project)
            ).fetchall():
                names[str(row[0])] = str(row[1] or "")
        except sqlite3.Error:
            names = {}
    out["rule_ids"] = sorted(rule_ids)
    out["projects"] = [
        {"project_id": pid, "name": names.get(pid, ""), "rule_ids": sorted(per_project[pid])}
        for pid in sorted(per_project)
    ]
    return out


# ── 读面投影 ────────────────────────────────────────────────────────────────


def project_view(conn: sqlite3.Connection | None, project_id: str) -> dict[str, Any]:
    """``GET /v1/projects/{projectId}/fields`` 的投影。

    - ``selection``：头行（无头行 ⇒ ``mode='selected'`` / ``explicit=False`` / ``revision=0``）；
    - ``fields``：全局 issue / task / both 未归档字段逐项 ``selected`` / ``available`` /
      ``reason``；``identity`` 字段**不出现**；enum options 按 ``order`` 排好；
    - ``unavailable_references``：本项目自动化规则引用了未选择 / 已归档 /
      ``applies_to`` 错配字段的项（只暴露，不修改）。
    """
    pid = str(project_id or "").strip()
    selection = read_selection(conn, pid)
    rows = field_def_rows(conn, applies_to=SELECTABLE_APPLIES_TO)
    if selection["mode"] == MODE_ALL:
        selected_keys = {str(row["key"] or "") for row in rows}
    else:
        selected_keys = set(selection["field_keys"])
    fields: list[dict[str, Any]] = []
    for row in rows:
        entry = cf.definition_view(row)
        is_selected = str(row["key"] or "") in selected_keys
        entry["selected"] = is_selected
        entry["available"] = is_selected
        entry["reason"] = "" if is_selected else REASON_NOT_SELECTED
        fields.append(entry)
    return {
        "project_id": pid,
        "selection": selection,
        "fields": fields,
        "unavailable_references": unavailable_references(conn, pid),
    }


def definitions_list(
    conn: sqlite3.Connection | None,
    *,
    include_archived: bool = False,
    applies_to: tuple[str, ...] | list[str] | None = None,
) -> dict[str, Any]:
    """``GET /v1/custom-fields`` 的投影：完整全局定义（不按项目过滤）+ revisions。

    ``revisions`` 是 ``{field_id: revision}`` 映射（与每个 definition 里的 ``revision``
    同值；列表读面按全局目录顺序返回）。
    """
    rows = field_def_rows(conn, include_archived=include_archived, applies_to=applies_to)
    definitions = [cf.definition_view(row) for row in rows]
    return {
        "definitions": definitions,
        "revisions": {item["field_id"]: item["revision"] for item in definitions},
    }


def usage_view(conn: sqlite3.Connection | None, field_id: str) -> dict[str, Any] | None:
    """``GET /v1/custom-fields/{fieldId}/usage`` 的投影（归档后仍可查，带 ``archived``）。"""
    row = field_def_by_id(conn, field_id)
    if row is None:
        return None
    fid = str(row["field_id"] or "")
    key = str(row["key"] or "")
    archived = row["archived_at_ms"] is not None
    selectable = str(row["applies_to"] or "") in SELECTABLE_APPLIES_TO
    return {
        "field_id": fid,
        "field_key": key,
        "label": str(row["label"] or ""),
        "applies_to": str(row["applies_to"] or ""),
        "archived": archived,
        "selected_projects": selected_projects(conn, fid) if selectable else [],
        "all_projects": all_mode_projects(conn) if selectable else [],
        "values_count": values_count(conn, fid),
        "automation_references": automation_references(conn, key),
    }


__all__ = [
    "CODE_FIELD_IN_USE",
    "CODE_FIELD_NOT_PROJECT_SELECTABLE",
    "CODE_UNKNOWN_FIELD",
    "ENTITY_APPLIES_TO",
    "IN_USE_EVIDENCE_LIMIT",
    "MODE_ALL",
    "MODE_SELECTED",
    "REASON_APPLIES_TO_MISMATCH",
    "REASON_FIELD_ARCHIVED",
    "REASON_NOT_SELECTED",
    "REASON_UNKNOWN_FIELD",
    "SELECTABLE_APPLIES_TO",
    "SELECTION_MODES",
    "active_field_by_key",
    "all_mode_projects",
    "automation_references",
    "definitions_list",
    "enabled_field_rows",
    "field_def_by_id",
    "field_def_rows",
    "field_enabled",
    "fields_in_use",
    "project_view",
    "read_selection",
    "reference_reason",
    "selected_field_ids",
    "selected_projects",
    "selection_revision",
    "tables_present",
    "unavailable_references",
    "usage_view",
    "values_count",
]
