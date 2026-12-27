"""#442 · Identity attributes（全局属性）—— 可见性 / 写权 / source / 读写的唯一判据.

真源：``docs/design/custom-fields.md`` §九（§9.2 可见性矩阵 / §9.3 写权与 ``source`` 推导 /
§9.4 覆盖 · 清除 · 冲突矩阵）。

本模块**不碰 HTTP / 命令事务 / 幂等**：

- 读面裁剪：:func:`visible_identity_fields` / :func:`read_attributes` /
  :func:`attribute_value_maps`（一次定义读 + 一次取值读 + 至多一次共享项目读，不 N+1）；
- 判据：:func:`is_identity_owner`（本人 / active owner —— 与 #386 昵称写权同一口径）、
  :func:`scope_source`（``app_profiles.scopes`` ⇒ ``idp-sync`` / ``api``）；
- 写面：:func:`write_attributes`（字段可用性 → ``expected_revisions`` → source 优先级 →
  整批 ``validate_and_encode`` → 落行）；失败抛 :class:`AttributeWriteError`，事件写由命令层
  在同一事务里补（``field_events`` / ``domain_events``）。
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from shepherd.flow import _sqlite_guard as guard
from shepherd.flow import custom_fields as cf
from shepherd.flow import field_selection

# ── 闭集常量 · #442 §9.3.3 ────────────────────────────────────────────────

#: 集成 scope：允许 ``source='api'``（app 主体）。
SCOPE_WRITE = "identity:attributes:write"
#: 集成 scope：允许 ``source='idp-sync'``（app 主体；同时持有时优先）。
SCOPE_SYNC = "identity:attributes:sync"
#: 集成 scope：允许读**全局身份目录** ``GET /v1/identities``（0.7.3 · #425；只读，
#: 不是写权 —— :func:`scope_source` 不认它）。
SCOPE_DIRECTORY = "identity:directory:read"
#: identity 属性相关的 app scope 闭集（精确匹配，大小写敏感）。
IDENTITY_APP_SCOPES: tuple[str, ...] = (SCOPE_WRITE, SCOPE_SYNC, SCOPE_DIRECTORY)

# ── 稳定错误码 / reason（对外与 §9.5.3 同码；reason 只作细分）──────────────

CODE_FIELD_READONLY = cf.FIELD_READONLY
CODE_UNKNOWN_FIELD = cf.UNKNOWN_FIELD
CODE_VERSION_CONFLICT = "version_conflict"
CODE_ATTRIBUTE_SOURCE_CONFLICT = cf.ATTRIBUTE_SOURCE_CONFLICT

REASON_IDENTITY_ATTRIBUTE_FORBIDDEN = "identity_attribute_forbidden"
REASON_IDENTITY_ATTRIBUTES_SCOPE_REQUIRED = "identity_attributes_scope_required"
#: 全局身份目录 ``GET /v1/identities`` 的拒绝细分（0.7.3 · #425）：人类 / agent /
#: 无 scope 的 app / 缺 ``app_profiles`` 表一律同码（不区分「你是不是 app」）。
REASON_IDENTITY_DIRECTORY_SCOPE_REQUIRED = "identity_directory_scope_required"
REASON_UNKNOWN_FIELD = "custom_field_not_found"
REASON_FIELD_ARCHIVED = "field_archived"
REASON_APPLIES_TO_MISMATCH = "applies_to_mismatch"
REASON_VERSION_CONFLICT = "version_conflict"
REASON_ATTRIBUTE_SOURCE_CONFLICT = "attribute_source_conflict"

VISIBILITY_PUBLIC = "public"
VISIBILITY_PROJECT = "project"
VISIBILITY_MANAGERS = "managers"

#: ``field_values.entity_type``（identity 落点）。
ENTITY_TYPE = "identity"

_UNDECODABLE = object()


@dataclass(frozen=True)
class AttributeChange:
    """一个真正发生变化的 key（命令层据此写 ``field_events`` / ``domain_events``）。"""

    action: str  # "set" | "clear"
    key: str
    field_id: str
    value_type: str
    old_value: Any
    new_value: Any
    old_value_json: str
    new_value_json: str
    revision: int
    cleared: bool


class AttributeWriteError(Exception):
    """identity 属性写入的稳定失败（命令层映射成 ``CommandResult``）。"""

    def __init__(
        self,
        code: str,
        message: str = "",
        *,
        http_status: int = 400,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message or code)
        self.code = str(code)
        self.message = message or self.code
        self.http_status = int(http_status)
        self.details = dict(details or {})


# ── 小工具 ────────────────────────────────────────────────────────────────


def _text(value: Any) -> str:
    return str(value or "").strip()


def _decode_or_none(field_def: Any, value_json: str) -> Any:
    if not value_json:
        return _UNDECODABLE
    try:
        return cf.decode(field_def, value_json)
    except cf.CustomFieldError:
        return _UNDECODABLE
    except Exception:  # noqa: BLE001 - 坏值按不可读（不因回显失败 500）
        return _UNDECODABLE


# ── app scopes · §9.3.3 ────────────────────────────────────────────────────


def parse_scopes(raw: Any) -> frozenset[str]:
    """``app_profiles.scopes`` 文本 ⇒ scope 集合（逗号分隔 / strip / 去空 / 精确匹配）。"""
    if isinstance(raw, str):
        parts: list[Any] = raw.split(",")
    elif isinstance(raw, (list, tuple, set, frozenset)):
        parts = list(raw)
    else:
        return frozenset()
    out: set[str] = set()
    for part in parts:
        text = _text(part)
        if text:
            out.add(text)
    return frozenset(out)


def scope_source(raw: Any) -> str:
    """scope 集合 ⇒ 允许的 ``source``（``idp-sync`` 优先；空 ⇒ 无写权）。"""
    scopes = parse_scopes(raw)
    if SCOPE_SYNC in scopes:
        return "idp-sync"
    if SCOPE_WRITE in scopes:
        return "api"
    return ""


def app_scopes(conn: sqlite3.Connection | None, uid: str) -> frozenset[str]:
    """读 ``app_profiles.scopes``（缺表 / 缺行 / 坏数据 ⇒ 空集，fail closed）。"""
    target = _text(uid)
    if conn is None or not target:
        return frozenset()
    if not guard.has_table(conn, "app_profiles"):
        return frozenset()
    try:
        row = conn.execute(
            "SELECT scopes FROM app_profiles WHERE uid = ?", (target,)
        ).fetchone()
    except sqlite3.Error:
        return frozenset()
    if row is None:
        return frozenset()
    try:
        raw = row["scopes"]
    except (IndexError, KeyError):
        raw = row[0] if len(row) else ""
    return parse_scopes(raw)


# ── owner 关系 · §9.2.1（#386 昵称写权同一口径的 helper）────────────────────


def _binding_facts(binding: Any) -> tuple[str, str]:
    if binding is None:
        return "", ""
    if isinstance(binding, Mapping):
        return _text(binding.get("status")), _text(binding.get("owner_uid"))
    return _text(getattr(binding, "status", "")), _text(getattr(binding, "owner_uid", ""))


def is_identity_owner(
    caller_uid: Any,
    target_uid: Any,
    *,
    caller_kind: Any = "",
    target_kind: Any = "",
    binding: Any = None,
) -> bool:
    """「目标身份的 owner」唯一判据（§9.2.1 / #386 昵称写权同一口径）：

    - 本人（``caller == target``，含 human / agent / app）恒真；
    - 否则调用者必须是 human（``caller_kind`` 给了且不是 human ⇒ 只认本人通道），
      目标必须是 ``kind='agent'`` 且 ``agent_ownership`` 行 ``status='active'``
      且 ``owner_uid == caller``；
    - app / human 目标没有 owner 通道（``app_profiles.owner_uid`` 不参与）。
    """
    caller = _text(caller_uid)
    target = _text(target_uid)
    if not caller or not target:
        return False
    if caller == target:
        return True
    kind = _text(caller_kind).lower()
    if kind and kind != "human":
        return False
    if _text(target_kind).lower() != "agent":
        return False
    status, owner = _binding_facts(binding)
    return status.lower() == "active" and bool(owner) and owner == caller


def derive_write_source(
    *,
    caller_uid: Any,
    caller_kind: Any,
    target_uid: Any,
    target_kind: Any = "",
    binding: Any = None,
    raw_scopes: Any = "",
) -> tuple[str, str]:
    """写权 × ``source`` 推导（§9.3.2 唯一真源）⇒ ``(source, deny_reason)``。

    - app：``scope`` 推导 ``idp-sync`` / ``api``（两者都有 ⇒ ``idp-sync``）；
      无 / 坏数据 ⇒ 空 source + ``identity_attributes_scope_required``；
    - human / agent：本人或目标 agent 的 active owner ⇒ ``manual``；
      其余一律空 source + ``identity_attribute_forbidden``；
    - 项目角色 / ``editable_roles_json`` / ``app_profiles.owner_uid`` 不参与。
    """
    kind = _text(caller_kind).lower()
    caller = _text(caller_uid)
    target = _text(target_uid)
    if not caller or not target:
        return "", REASON_IDENTITY_ATTRIBUTE_FORBIDDEN
    if kind == "app":
        src = scope_source(raw_scopes)
        if src:
            return src, ""
        return "", REASON_IDENTITY_ATTRIBUTES_SCOPE_REQUIRED
    if kind not in ("human", "agent"):
        return "", REASON_IDENTITY_ATTRIBUTE_FORBIDDEN
    if is_identity_owner(
        caller, target, caller_kind=kind, target_kind=target_kind, binding=binding
    ):
        return "manual", ""
    return "", REASON_IDENTITY_ATTRIBUTE_FORBIDDEN


# ── 可见性 · §9.2 ──────────────────────────────────────────────────────────


def _visibility_of(row: Any) -> str:
    keys = row.keys() if hasattr(row, "keys") else ()
    raw = row["visibility"] if "visibility" in keys else ""
    value = _text(raw).lower()
    return value or VISIBILITY_PROJECT


def _shared_project_members(
    conn: sqlite3.Connection | None, caller_uid: Any, target_uids: Iterable[str]
) -> set[str]:
    """双方都是 active 成员的共享项目里的目标 uid（批量单查，§9.2.2 第二条 SQL）。"""
    caller = _text(caller_uid)
    targets = [_text(u) for u in target_uids if _text(u)]
    if conn is None or not caller or not targets:
        return set()
    if not guard.has_table(conn, "project_members"):
        return set()
    marks = ",".join("?" for _ in targets)
    try:
        rows = conn.execute(
            "SELECT DISTINCT other.uid FROM project_members AS other"
            " WHERE other.revoked_at_ms IS NULL"
            f"   AND other.uid IN ({marks})"
            "   AND other.project_id IN ("
            "       SELECT project_id FROM project_members"
            "        WHERE uid = ? AND revoked_at_ms IS NULL)",
            (*targets, caller),
        ).fetchall()
    except sqlite3.Error:
        return set()
    out: set[str] = set()
    for row in rows:
        try:
            out.add(_text(row[0]))
        except (IndexError, sqlite3.Error):
            continue
    return out


def last_seen_visible(
    *,
    caller_uid: Any,
    target_uid: Any,
    caller_kind: Any = "",
    target_kind: Any = "",
    target_status: Any = "active",
    binding: Any = None,
    flow_conn: sqlite3.Connection | None = None,
    shared_project: bool | None = None,
    has_directory_scope: bool = False,
    is_platform_admin: bool = False,
) -> bool:
    """``last_seen_at`` 的可见判据（0.7.3 · #425，§6.4.4）——「给值」返回 ``True``。

    以下任一成立 ⇒ 可见（否则 ``None`` 投影）：

    - 本人 / 目标是 agent 且调用者是它的 active owner —— 复用 :func:`is_identity_owner`
      （与 #386 昵称写权同一口径）；
    - 调用者持 ``identity:directory:read``（全局目录的消费者）；
    - 调用者与目标共享至少一个 active 项目 —— :func:`_shared_project_members` 同一条
      SQL（批量调用方可先算好传入 ``shared_project``，避免 N+1）；
    - 进程内 platform-admin（CLI 读；HTTP 没有这个通道）。

    **停用身份 ⇒ 不可见**（``target_status != 'active'``，与 §9.2「目标停用按缺失」
    同口径）。本 helper 只决定「交不交出值」，不参与任何授权判定。
    """
    caller = _text(caller_uid)
    target = _text(target_uid)
    if not caller or not target:
        return False
    if _text(target_status).lower() != "active":
        return False
    if is_platform_admin or has_directory_scope:
        return True
    if is_identity_owner(
        caller,
        target,
        caller_kind=caller_kind,
        target_kind=target_kind,
        binding=binding,
    ):
        return True
    if shared_project is not None:
        return bool(shared_project)
    if flow_conn is None:
        return False
    return target in _shared_project_members(flow_conn, caller, [target])


def visible_identity_fields(
    conn: sqlite3.Connection | None,
    *,
    caller_uid: Any,
    target_uid: Any,
    is_manager: bool,
) -> list[sqlite3.Row]:
    """对 ``target_uid`` 可见的 identity 活跃定义（按 ``key`` 升序）。"""
    if conn is None or not guard.has_table(conn, "field_defs"):
        return []
    try:
        defs = field_selection.field_def_rows(conn, applies_to=(ENTITY_TYPE,))
    except sqlite3.Error:
        return []
    if not defs:
        return []
    caller = _text(caller_uid)
    target = _text(target_uid)
    shared: set[str] | None = None
    visible: list[sqlite3.Row] = []
    for row in defs:
        visibility = _visibility_of(row)
        if visibility == VISIBILITY_PUBLIC:
            allowed = True
        elif visibility == VISIBILITY_MANAGERS:
            allowed = bool(is_manager)
        elif visibility == VISIBILITY_PROJECT:
            allowed = False
            if caller and target:
                if shared is None:
                    shared = _shared_project_members(conn, caller, [target])
                allowed = target in shared
        else:
            allowed = False
        if allowed:
            visible.append(row)
    return visible


def _values_by_field(
    conn: sqlite3.Connection, target: str
) -> dict[str, sqlite3.Row]:
    if not guard.has_table(conn, "field_values"):
        return {}
    try:
        rows = conn.execute(
            "SELECT field_id, value_json, revision, source, updated_at_ms"
            " FROM field_values WHERE entity_type = ? AND entity_id = ?",
            (ENTITY_TYPE, target),
        ).fetchall()
    except sqlite3.Error:
        return {}
    return {_text(row["field_id"]): row for row in rows}


def read_attributes(
    conn: sqlite3.Connection | None,
    *,
    caller_uid: Any,
    target_uid: Any,
    is_manager: bool = False,
) -> dict[str, dict[str, Any]]:
    """``GET /v1/identities/{uid}/attributes`` 的 ``attributes`` 字典（有值才出现）。"""
    target = _text(target_uid)
    if conn is None or not target:
        return {}
    visible = visible_identity_fields(
        conn, caller_uid=caller_uid, target_uid=target, is_manager=is_manager
    )
    if not visible:
        return {}
    by_field = {_text(row["field_id"]): row for row in visible}
    rows = _values_by_field(conn, target)
    out: dict[str, dict[str, Any]] = {}
    for field_id, row in rows.items():
        field_def = by_field.get(field_id)
        if field_def is None:
            continue
        decoded = _decode_or_none(field_def, _text(row["value_json"]))
        if decoded is _UNDECODABLE:
            continue
        key = _text(field_def["key"])
        out[key] = {
            "value": decoded,
            "revision": int(row["revision"] or 0),
            "value_type": _text(field_def["value_type"]),
            "source": _text(row["source"]),
            "updated_at_ms": int(row["updated_at_ms"] or 0),
        }
    return {key: out[key] for key in sorted(out)}


def attribute_value_maps(
    conn: sqlite3.Connection | None,
    *,
    caller_uid: Any,
    target_uids: Iterable[str],
    manager_uids: Iterable[str] | None = None,
) -> dict[str, dict[str, Any]]:
    """投影用：``{uid: {key: value}}``（只值，不带元数据；批量不 N+1）。

    取数次数：``field_defs`` 1 次 + ``field_values`` 1 次 + 共享项目 1 次
    （仅当存在 ``project`` 档可见字段且调用者非空）—— 与 uid 数量无关。
    """
    targets: list[str] = []
    seen: set[str] = set()
    for raw in target_uids:
        text = _text(raw)
        if text and text not in seen:
            seen.add(text)
            targets.append(text)
    out: dict[str, dict[str, Any]] = {uid: {} for uid in targets}
    if not targets or conn is None:
        return out
    if not guard.has_table(conn, "field_defs") or not guard.has_table(
        conn, "field_values"
    ):
        return out
    try:
        defs = field_selection.field_def_rows(conn, applies_to=(ENTITY_TYPE,))
    except sqlite3.Error:
        return out
    if not defs:
        return out
    caller = _text(caller_uid)
    managers = {_text(u) for u in (manager_uids or ()) if _text(u)}
    has_project_def = any(_visibility_of(d) == VISIBILITY_PROJECT for d in defs)
    shared = (
        _shared_project_members(conn, caller, targets)
        if (has_project_def and caller)
        else set()
    )
    visible: dict[str, dict[str, sqlite3.Row]] = {}
    for target in targets:
        is_manager = target == caller or target in managers
        allowed: dict[str, sqlite3.Row] = {}
        for field_def in defs:
            visibility = _visibility_of(field_def)
            if visibility == VISIBILITY_PUBLIC:
                ok = True
            elif visibility == VISIBILITY_MANAGERS:
                ok = is_manager
            elif visibility == VISIBILITY_PROJECT:
                ok = target in shared
            else:
                ok = False
            if ok:
                allowed[_text(field_def["field_id"])] = field_def
        visible[target] = allowed
    marks = ",".join("?" for _ in targets)
    try:
        rows = conn.execute(
            "SELECT field_id, entity_id, value_json FROM field_values"
            f" WHERE entity_type = ? AND entity_id IN ({marks})",
            (ENTITY_TYPE, *targets),
        ).fetchall()
    except sqlite3.Error:
        return out
    for row in rows:
        target = _text(row["entity_id"])
        field_def = visible.get(target, {}).get(_text(row["field_id"]))
        if field_def is None:
            continue
        decoded = _decode_or_none(field_def, _text(row["value_json"]))
        if decoded is _UNDECODABLE:
            continue
        out[target][_text(field_def["key"])] = decoded
    for target in targets:
        out[target] = {key: out[target][key] for key in sorted(out[target])}
    return out


# ── 字段判定 · §9.3.6 ──────────────────────────────────────────────────────


def resolve_attribute_field(
    conn: sqlite3.Connection | None, key: Any
) -> tuple[sqlite3.Row | None, str]:
    """属性词表里的活跃 identity 定义；失败返回 ``(None, reason)``（对外同码 ``unknown_field``）。"""
    key_s = _text(key)
    if conn is None or not key_s or not guard.has_table(conn, "field_defs"):
        return None, REASON_UNKNOWN_FIELD
    try:
        row = conn.execute(
            "SELECT * FROM field_defs WHERE key = ? AND archived_at_ms IS NULL",
            (key_s,),
        ).fetchone()
        if row is not None:
            if _text(row["applies_to"]) != ENTITY_TYPE:
                return None, REASON_APPLIES_TO_MISMATCH
            return row, ""
        archived = conn.execute(
            "SELECT 1 FROM field_defs WHERE key = ? AND archived_at_ms IS NOT NULL",
            (key_s,),
        ).fetchone()
    except sqlite3.Error:
        return None, REASON_UNKNOWN_FIELD
    if archived is not None:
        return None, REASON_FIELD_ARCHIVED
    return None, REASON_UNKNOWN_FIELD


# ── 写面 · §9.4 ────────────────────────────────────────────────────────────


def write_attributes(
    conn: sqlite3.Connection,
    *,
    target_uid: str,
    attributes: Mapping[str, Any],
    expected_revisions: Mapping[str, int] | None = None,
    source: str = "manual",
    override: bool = False,
    now_ms: int = 0,
    updated_by: str = "",
) -> tuple[dict[str, dict[str, Any]], bool, list[AttributeChange]]:
    """校验并落 ``field_values``（不写事件 —— 调用方在同一事务里补）。

    顺序（§9.4.4 第 7–11 步，每步失败整批零写入）：
    字段可用性（400 ``unknown_field``）→ ``expected_revisions``（409 ``version_conflict``）
    → source 优先级（409 ``attribute_source_conflict``）→ 整批 ``validate_and_encode``（400）
    → 写入（``(value_json, source)`` 与当前行相同 ⇒ no-op）。

    返回 ``(attributes_out, changed_any, changes)``；``attributes_out[key]`` 是
    ``{"value", "revision", "changed"}``（键集 == 请求键集，按 key 升序）。
    """
    target = _text(target_uid)
    expected = dict(expected_revisions or {})
    keys = sorted(str(key) for key in attributes)
    values = {str(key): attributes[key] for key in keys}

    resolved: dict[str, sqlite3.Row] = {}
    for key in keys:
        field_def, reason = resolve_attribute_field(conn, key)
        if field_def is None:
            raise AttributeWriteError(
                CODE_UNKNOWN_FIELD,
                f"identity 属性字段不存在或不可用：{key}",
                http_status=400,
                details={"reason": reason, "field_key": key},
            )
        resolved[key] = field_def

    existing = _values_by_field(conn, target)

    # 7. expected_revisions（当前 revision：无行 = 0）
    for key in sorted(expected):
        field_id = _text(resolved[key]["field_id"])
        row = existing.get(field_id)
        current = int(row["revision"] or 0) if row is not None else 0
        want = int(expected[key])
        if current != want:
            raise AttributeWriteError(
                CODE_VERSION_CONFLICT,
                f"字段 {key} 的值版本 {want} != {current}",
                http_status=409,
                details={
                    "reason": REASON_VERSION_CONFLICT,
                    "field_key": key,
                    "expected_revision": want,
                    "current_revision": current,
                },
            )

    # 8. source 优先级（低源写高源 ⇒ 409；值相同也拒；override 跳过这两列）
    priorities = cf.ATTRIBUTE_SOURCE_PRIORITY
    attempted = _text(source)
    attempted_rank = int(priorities.get(attempted, 0))
    if not override:
        for key in keys:
            field_id = _text(resolved[key]["field_id"])
            row = existing.get(field_id)
            if row is None:
                continue
            current_source = _text(row["source"])
            current_rank = int(priorities.get(current_source, 0))
            if attempted_rank < current_rank:
                raise AttributeWriteError(
                    CODE_ATTRIBUTE_SOURCE_CONFLICT,
                    f"当前 source {current_source} 优先于 {attempted}：{key}",
                    http_status=409,
                    details={
                        "reason": REASON_ATTRIBUTE_SOURCE_CONFLICT,
                        "field_key": key,
                        "current_source": current_source,
                        "attempted_source": attempted,
                        "action": "clear" if values[key] is None else "set",
                    },
                )

    # 9. 类型 / 约束校验（整批先跑完；任一失败一行不写）
    encoded: dict[str, tuple[str, int | float | None, str | None]] = {}
    for key in keys:
        value = values[key]
        if value is None:
            continue
        field_def = resolved[key]
        try:
            encoded[key] = cf.validate_and_encode(field_def, value)
        except cf.CustomFieldError as exc:
            details = dict(exc.details or {})
            details.setdefault("field_key", key)
            details.setdefault("reason", str(details.get("reason") or exc.code))
            raise AttributeWriteError(
                exc.code, str(exc), http_status=400, details=details
            ) from exc

    # 10. 写入（整批原子 ⇒ 到这里所有校验都过了；失败由命令层事务回滚兜底）
    out: dict[str, dict[str, Any]] = {}
    changes: list[AttributeChange] = []
    changed_any = False
    for key in keys:
        field_def = resolved[key]
        field_id = _text(field_def["field_id"])
        value_type = _text(field_def["value_type"])
        raw_value = values[key]
        row = existing.get(field_id)
        old_json = _text(row["value_json"]) if row is not None else ""
        old_revision = int(row["revision"] or 0) if row is not None else 0
        if raw_value is None:
            # 清除：无行 ⇒ no-op；有行 ⇒ 删行 + revision 记旧 + 1（行已删，当前 revision 归 0）
            if row is None:
                out[key] = {"value": None, "revision": 0, "changed": False}
                continue
            new_revision = old_revision + 1
            conn.execute(
                "DELETE FROM field_values"
                " WHERE field_id = ? AND entity_type = ? AND entity_id = ?",
                (field_id, ENTITY_TYPE, target),
            )
            changes.append(
                AttributeChange(
                    action="clear",
                    key=key,
                    field_id=field_id,
                    value_type=value_type,
                    old_value=_decode_or_none(field_def, old_json)
                    if old_json
                    else None,
                    new_value=None,
                    old_value_json=old_json,
                    new_value_json="",
                    revision=new_revision,
                    cleared=True,
                )
            )
            out[key] = {"value": None, "revision": new_revision, "changed": True}
            changed_any = True
            continue
        value_json, value_num, value_text = encoded[key]
        new_value = cf.decode(field_def, value_json)
        if row is not None:
            same_value = old_json == value_json
            same_source = _text(row["source"]) == attempted
            if same_value and same_source:
                out[key] = {
                    "value": new_value,
                    "revision": old_revision,
                    "changed": False,
                }
                continue
            new_revision = old_revision + 1
            conn.execute(
                "UPDATE field_values SET value_json = ?, value_num = ?, value_text = ?,"
                " source = ?, revision = ?, updated_by = ?, updated_at_ms = ?"
                " WHERE field_id = ? AND entity_type = ? AND entity_id = ?",
                (
                    value_json,
                    value_num,
                    value_text,
                    attempted,
                    new_revision,
                    _text(updated_by),
                    int(now_ms or 0),
                    field_id,
                    ENTITY_TYPE,
                    target,
                ),
            )
        else:
            new_revision = 1
            conn.execute(
                "INSERT INTO field_values"
                " (field_id, entity_type, entity_id, value_json, value_num, value_text,"
                "  source, revision, updated_by, updated_at_ms)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    field_id,
                    ENTITY_TYPE,
                    target,
                    value_json,
                    value_num,
                    value_text,
                    attempted,
                    new_revision,
                    _text(updated_by),
                    int(now_ms or 0),
                ),
            )
        changes.append(
            AttributeChange(
                action="set",
                key=key,
                field_id=field_id,
                value_type=value_type,
                old_value=_decode_or_none(field_def, old_json) if old_json else None,
                new_value=new_value,
                old_value_json=old_json,
                new_value_json=value_json,
                revision=new_revision,
                cleared=False,
            )
        )
        out[key] = {"value": new_value, "revision": new_revision, "changed": True}
        changed_any = True
    return out, changed_any, changes


__all__ = [
    "AttributeChange",
    "AttributeWriteError",
    "CODE_ATTRIBUTE_SOURCE_CONFLICT",
    "CODE_FIELD_READONLY",
    "CODE_UNKNOWN_FIELD",
    "CODE_VERSION_CONFLICT",
    "ENTITY_TYPE",
    "IDENTITY_APP_SCOPES",
    "REASON_APPLIES_TO_MISMATCH",
    "REASON_ATTRIBUTE_SOURCE_CONFLICT",
    "REASON_FIELD_ARCHIVED",
    "REASON_IDENTITY_ATTRIBUTES_SCOPE_REQUIRED",
    "REASON_IDENTITY_ATTRIBUTE_FORBIDDEN",
    "REASON_UNKNOWN_FIELD",
    "REASON_VERSION_CONFLICT",
    "SCOPE_SYNC",
    "SCOPE_WRITE",
    "app_scopes",
    "attribute_value_maps",
    "derive_write_source",
    "is_identity_owner",
    "parse_scopes",
    "read_attributes",
    "resolve_attribute_field",
    "scope_source",
    "visible_identity_fields",
    "write_attributes",
]
