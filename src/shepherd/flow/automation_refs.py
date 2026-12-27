"""事件自动化 · 与 0.6 workflow 配置的静态引用校验（0.7.0 · #432 M0）。

真源：`docs/design/event-automation.md` §5.2（引用校验）/ §5.3（项目隔离与删除冲突）/
§12（与 0.6 的衔接点）。

两条边界：

1. **不改 0.6 语义**：这里只**读** ``workflow_statuses`` / ``workflow_roles`` /
   ``project_versions`` / ``project_members`` / 全局 ``field_defs``（0.7.1 · #260 起；
   不再读 legacy ``project_field_defs``）；不写任何 0.6 表、不复制状态图、不新增
   Issue 角色（``automation`` 不进 ``workflow_roles``）。
2. **依赖 DB 的校验留接口**：状态 key / 角色 key 的存在与未删除、版本归属与归档、
   成员资格、自定义字段是否在**本项目 + 该实体类型**上可用（全局未归档 +
   ``applies_to`` 覆盖 + 项目已选择），都要读库 —— 统一走 :class:`ReferenceChecker`
   协议，M0 提供 :class:`ProjectReferenceChecker`（只读 SQLite 实现）与「不传
   checker ⇒ 跳过 DB 检查、只做静态形状校验」两种用法，M1 写 API 时直接传入连接。

删除冲突（§5.3，M1 接线）：0.6 删除自定义状态 / 角色前调用
:func:`find_rule_ids_referencing` 拿到引用它的规则 id 列表，命中即 409
``automation_reference_conflict``（本模块只给查询，**不改** 0.6 的删除命令）。
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Mapping, Sequence
from typing import Any, Protocol

from shepherd.flow import _sqlite_guard as guard
from shepherd.flow import automation_events, field_selection, workflow_config
from shepherd.flow.authz import ROLE_ORDER
from shepherd.flow.automation_actions import (
    ACTION_APPEND_TASK,
    ACTION_ASSIGN,
    ACTION_NOTIFY,
    ACTION_SET_CUSTOM_FIELD,
    ACTION_SET_TARGET_VERSION,
    ACTION_TRANSITION,
)
from shepherd.flow.automation_actions import (
    referenced_role_keys as _action_role_keys,
)
from shepherd.flow.automation_condition import (
    OP_CONTAINS,
    OP_EQ,
    OP_IN,
    OP_NE,
    condition_leaves,
    condition_paths,
    custom_field_key_of_path,
    custom_field_ref_of_path,
    custom_field_value_type,
    role_key_of_path,
    validate_custom_field_literal,
)
from shepherd.flow.automation_errors import (
    CODE_AUTOMATION_REFERENCE_CONFLICT,
    AutomationRuleError,
    is_scalar,
    loads_json,
)

#: 0.6 状态目录（全局）。
TABLE_STATUSES = "workflow_statuses"
#: 0.6 角色目录（全局）。
TABLE_ROLES = "workflow_roles"
#: 项目版本。
TABLE_VERSIONS = "project_versions"
#: 项目成员。
TABLE_MEMBERS = "project_members"
#: 项目自定义字段定义（0.7.1 · #260 M4 起改读**全局**表；legacy ``project_field_defs``
#: 不再参与自动化引用校验）。
TABLE_FIELD_DEFS = "field_defs"
#: 本模块读取的规则表（删除冲突扫描）。
TABLE_RULES = "automation_rules"

#: 0.6 项目角色档位（与 ``project_members.role`` 的 CHECK 同值域）。
MEMBER_ROLES: tuple[str, ...] = ("reporter", "developer", "maintainer", "owner")

#: 版本可被 ``set_target_version`` 选用的状态（未归档）。
VERSION_STATE_ARCHIVED = "archived"


class ReferenceChecker(Protocol):
    """引用校验的 DB 依赖接口（M1 写 API 时传 :class:`ProjectReferenceChecker`）。"""

    project_id: str

    def status_exists(self, key: str) -> bool: ...

    def role_exists(self, key: str) -> bool: ...

    def custom_field_enabled(
        self, project_id: str, key: str, entity_type: str = ""
    ) -> bool: ...

    def custom_field_definition(
        self, project_id: str, key: str, entity_type: str = ""
    ) -> Any | None: ...

    def version_state(self, version_id: str) -> str: ...

    def member_role(self, uid: str) -> str: ...


class ProjectReferenceChecker:
    """只读 SQLite 实现：在 ``conn`` 上核对 ``project_id`` 名下的引用。

    缺表 / 读失败一律 **fail-closed**（返回不存在），不静默放过悬空引用。
    """

    def __init__(self, conn: sqlite3.Connection, project_id: str) -> None:
        self.conn = conn
        self.project_id = str(project_id or "")

    def status_exists(self, key: str) -> bool:
        text = str(key or "").strip()
        if not text:
            return False
        try:
            return workflow_config.status_exists(self.conn, text) is not None
        except sqlite3.Error:
            return False

    def role_exists(self, key: str) -> bool:
        text = str(key or "").strip()
        if not text:
            return False
        try:
            return workflow_config.role_exists(self.conn, text)
        except sqlite3.Error:
            return False

    def custom_field_reference_reason(
        self, project_id: str, key: str, entity_type: str = ""
    ) -> str:
        """字段在该项目 / 实体落点上的不可用原因（空串 = 可用；见 §8.3）。

        判据全部走 :mod:`shepherd.flow.field_selection`（selected = 全局 ``field_defs``
        未归档 + ``applies_to`` 覆盖实体 + 本项目已选择）；legacy ``project_field_defs``
        不再参与。``entity_type`` 空串 ⇒ 不细分落点（只要求是项目可选实体且已选）。
        """
        pid = str(project_id or "").strip() or self.project_id
        text = str(key or "").strip()
        if not text:
            return field_selection.REASON_UNKNOWN_FIELD
        return field_selection.reference_reason(self.conn, pid, text, entity_type)

    def custom_field_definition(
        self, project_id: str, key: str, entity_type: str = ""
    ) -> Any | None:
        """字段在本项目 / 该实体落点**可用** ⇒ 返回定义行；否则 ``None``。"""
        if self.custom_field_reference_reason(project_id, key, entity_type):
            return None
        return field_selection.active_field_by_key(self.conn, str(key or "").strip())

    def custom_field_enabled(
        self, project_id: str, key: str, entity_type: str = ""
    ) -> bool:
        """见 §8.3：① 未归档 ② ``applies_to`` 覆盖 ``entity_type`` ③ 本项目已选择。"""
        return not self.custom_field_reference_reason(project_id, key, entity_type)

    def version_state(self, version_id: str) -> str:
        text = str(version_id or "").strip()
        if not text or not guard.has_table(self.conn, TABLE_VERSIONS):
            return ""
        try:
            row = self.conn.execute(
                f"SELECT state FROM {TABLE_VERSIONS} WHERE project_id = ? AND version_id = ?",
                (self.project_id, text),
            ).fetchone()
        except sqlite3.Error:
            return ""
        return str(row["state"] or "") if row is not None else ""

    def member_role(self, uid: str) -> str:
        text = str(uid or "").strip()
        if not text or not guard.has_table(self.conn, TABLE_MEMBERS):
            return ""
        try:
            row = self.conn.execute(
                f"SELECT role FROM {TABLE_MEMBERS}"
                " WHERE project_id = ? AND uid = ? AND revoked_at_ms IS NULL",
                (self.project_id, text),
            ).fetchone()
        except sqlite3.Error:
            return ""
        return str(row["role"] or "") if row is not None else ""


def _fail(reason: str, message: str, *, field: str, **detail: Any) -> AutomationRuleError:
    return AutomationRuleError(reason, message, field=field, **detail)


def _role_rank(role: str) -> int:
    return int(ROLE_ORDER.get(str(role or "").strip().lower(), 0))


# ── 引用收集（纯函数：条件 + 动作里引用了哪些状态 / 角色 / 自定义字段）──────

def referenced_status_keys(condition: Any, actions: Sequence[Mapping[str, Any]]) -> list[str]:
    """条件（``issue.status`` 的 ``eq`` / ``ne`` / ``in``）与动作（``transition.to_status``）引用到的状态 key。

    ``ne`` 也计入：``{"path": "issue.status", "op": "ne", "value": "triage"}`` 里的
    ``triage`` 是一个**被引用的状态 key** —— 删掉它这条条件就静默改变语义（永远不会再有
    「不是 triage」的反面参照）。只收标量值（``exists`` 不看 value；``contains`` 是子串
    语义，不按状态 key 匹配，避免误报）。
    """
    out: list[str] = []

    def add(value: Any) -> None:
        text = str(value or "").strip()
        if text and text not in out:
            out.append(text)

    def walk(node: Any) -> None:
        if not isinstance(node, Mapping):
            return
        for key in ("all", "any", "not"):
            if key in node:
                operand = node[key]
                items = operand if isinstance(operand, (list, tuple)) else [operand]
                for item in items:
                    walk(item)
                return
        if str(node.get("path") or "") != "issue.status":
            return
        op = str(node.get("op") or "")
        if op == OP_EQ:
            add(node.get("value"))
        elif op == OP_NE and is_scalar(node.get("value")):
            add(node.get("value"))
        elif op == OP_IN and isinstance(node.get("value"), (list, tuple)):
            for item in node["value"]:
                add(item)

    walk(condition)
    for action in actions or ():
        if isinstance(action, Mapping) and action.get("type") == ACTION_TRANSITION:
            add(action.get("to_status"))
    return out


def referenced_role_keys(condition: Any, actions: Sequence[Mapping[str, Any]]) -> list[str]:
    """条件（``issue.roles.<key>`` 路径）与动作（``append_task.role_key``）引用到的角色 key。"""
    out: list[str] = []
    for path in condition_paths(condition):
        key = role_key_of_path(path)
        if key and key not in out:
            out.append(key)
    for key in _action_role_keys(actions):
        if key not in out:
            out.append(key)
    return out


def referenced_custom_field_keys(condition: Any) -> list[str]:
    """条件（``issue`` / ``task.custom_fields.<key>`` 路径）引用到的自定义字段 key（不分实体）。

    要实体类型 / 原始路径用 :func:`referenced_custom_field_refs`（写侧校验与 doctor
    按它逐条点名）。
    """
    out: list[str] = []
    for path in condition_paths(condition):
        key = custom_field_key_of_path(path)
        if key and key not in out:
            out.append(key)
    return out


# ── 0.7.1 · #260 M2：自定义字段引用面（条件双前缀 + 动作 field_key）────────


def referenced_custom_field_refs(
    condition: Any, actions: Sequence[Mapping[str, Any]] = ()
) -> list[dict[str, str]]:
    """条件（双前缀）与动作（``set_custom_field`` 的 ``field_key``）里的字段引用点。

    返回 ``[{"field_key", "surface", "path", "entity_type"}]``：

    - ``surface="condition"``：路径 ``issue.custom_fields.<key>`` 或
      ``task.custom_fields.<key>``（``entity_type`` 是前缀，实体错配由调用方判）；
    - ``surface="action"``：动作对象带非空 ``field_key``（M4 的 ``set_custom_field``；
      落点实体由触发事件决定，这里 ``entity_type=""``）。

    排序稳定（条件在前、按路径；动作在后、按 ``field_key``）；同一 ``(field_key,
    surface, path)`` 去重。
    """
    out: list[dict[str, str]] = []
    seen: set[tuple[str, str, str]] = set()
    for path in condition_paths(condition):
        entity_type, key = custom_field_ref_of_path(path)
        if not key:
            continue
        signature = (key, "condition", path)
        if signature in seen:
            continue
        seen.add(signature)
        out.append(
            {
                "field_key": key,
                "surface": "condition",
                "path": path,
                "entity_type": entity_type,
            }
        )
    for action in actions or ():
        if not isinstance(action, Mapping):
            continue
        key = str(action.get("field_key") or "").strip()
        if not key:
            continue
        signature = (key, "action", "")
        if signature in seen:
            continue
        seen.add(signature)
        out.append(
            {
                "field_key": key,
                "surface": "action",
                "path": str(action.get("type") or ""),
                "entity_type": "",
            }
        )
    return out


class FieldReferenceScanError(RuntimeError):
    """读不出规则里的字段引用清单（规则 JSON 损坏 / 形状非法）—— 归档必须 fail-closed。

    :func:`find_field_rule_references` 只对**未软删**规则抛这个异常：读面（usage）
    可以降级成空清单，但写面（字段归档）必须拒绝，不能因为「读不出来」就放行。
    """

    def __init__(self, rule_id: str, column: str, reason: str = "malformed_json"):
        self.rule_id = str(rule_id or "")
        self.column = str(column or "")
        self.reason = str(reason or "malformed_json")
        super().__init__(
            f"automation rule {self.rule_id or '?'} has invalid {self.column or '?'} "
            f"({self.reason})"
        )


def _rule_json_for_scan(
    text: Any, *, rule_id: str, column: str, expected: type
) -> Any:
    """扫描用严格 JSON 读取：空文本 ⇒ 空值；解析失败 / 形状不对 ⇒ 抛错（fail-closed）。

    与读面的 :func:`loads_json`（坏值 ⇒ 默认值）刻意不同：conflict scan 宁可拒绝，
    也不能把「读不出来的规则」当成「没有引用」。
    """
    if not isinstance(text, str) or not text.strip():
        return expected()
    try:
        parsed = json.loads(text)
    except (TypeError, ValueError) as exc:
        raise FieldReferenceScanError(rule_id, column, "malformed_json") from exc
    if not isinstance(parsed, expected):
        raise FieldReferenceScanError(rule_id, column, "invalid_json_shape")
    return parsed


def find_field_rule_references(
    conn: sqlite3.Connection, field_key: str
) -> list[dict[str, str]]:
    """跨**全部项目**扫描未软删 automation 规则对该字段 key 的引用（M2 归档冲突 / usage）.

    按 key 命中（不因实体错配 / 未选择放过）；软删规则不挡；缺表 ⇒ ``[]``。
    未软删规则的 ``condition_json`` / ``actions_json`` **读不出来**（非空 JSON 解析
    失败、``condition_json`` 不是对象、``actions_json`` 不是数组）⇒ 抛
    :class:`FieldReferenceScanError`（fail-closed：调用方不得把「读不出来」当成
    「没有引用」）。
    """
    text = str(field_key or "").strip()
    if not text or not guard.has_table(conn, TABLE_RULES):
        return []
    rows = conn.execute(
        f"SELECT id, project_id, name, condition_json, actions_json FROM {TABLE_RULES}"
        " WHERE deleted_at_ms IS NULL ORDER BY created_at_ms ASC, id ASC"
    ).fetchall()
    out: list[dict[str, str]] = []
    for row in rows:
        rule_id = str(row["id"] or "")
        condition = _rule_json_for_scan(
            row["condition_json"], rule_id=rule_id, column="condition_json", expected=dict
        )
        actions = _rule_json_for_scan(
            row["actions_json"], rule_id=rule_id, column="actions_json", expected=list
        )
        for ref in referenced_custom_field_refs(condition, actions):
            if ref["field_key"] != text:
                continue
            out.append(
                {
                    "rule_id": str(row["id"] or ""),
                    "project_id": str(row["project_id"] or ""),
                    "rule_name": str(row["name"] or ""),
                    "field_key": text,
                    "surface": ref["surface"],
                    "path": ref["path"],
                    "entity_type": ref["entity_type"],
                }
            )
    return out


# ── 引用校验（DB 依赖，checker 提供）────────────────────────────────────

def action_entity_type(trigger: Any) -> str:
    """``set_custom_field`` 动作的落点实体类型（由触发事件的资源类型决定，§8.4）。

    把 ``trigger.events`` 展开成目录事件，收集其 ``resource_type``：全是 ``issue`` ⇒
    ``"issue"``，全是 ``task`` ⇒ ``"task"``；混合 / 未登记 / ``trigger`` 缺失 ⇒ ``""``
    （不细分落点：只要求字段是项目可选实体且已选）。落点判定与运行期
    ``automation_context.resolve_resource`` 同一前提（事件指向哪个资源）。
    """
    events: list[str] = []
    if isinstance(trigger, Mapping):
        raw = trigger.get("events")
        if isinstance(raw, (list, tuple)):
            events = [str(item) for item in raw if str(item or "").strip()]
    if not events:
        return ""
    kinds = set()
    for action in automation_events.actions_matching(events):
        entry = automation_events.get_event_type(action)
        if entry is not None:
            kinds.add(entry.resource_type)
    if kinds == {automation_events.RESOURCE_TYPE_ISSUE}:
        return "issue"
    if kinds == {automation_events.RESOURCE_TYPE_TASK}:
        return "task"
    return ""


def _require_custom_field(
    checker: ReferenceChecker,
    project_id: str,
    key: str,
    entity_type: str,
    *,
    field: str,
    path: str,
) -> Any:
    """字段必须在「全局未归档 + ``applies_to`` 覆盖实体 + 本项目已选择」；返回定义行。

    失败 reason 沿用 :mod:`shepherd.flow.automation_refs` 既有稳定码
    ``custom_field_not_enabled``（``details`` 追加 ``custom_field_key`` /
    ``entity_type`` / ``path``，不新造宽码）。
    """
    row = checker.custom_field_definition(project_id, key, entity_type)
    if row is None:
        where = entity_type or "issue/task"
        raise _fail(
            "custom_field_not_enabled",
            f"自定义字段 {key!r} 未在本项目 {project_id!r} 的 {where} 落点启用"
            "（未归档 + applies_to + 项目选择缺一不可）",
            field=field,
            custom_field_key=key,
            entity_type=entity_type,
            path=path,
        )
    return row


def _validate_set_custom_field_value(
    field_def: Any, *, value: Any, field: str, path: str
) -> None:
    """``set_custom_field.value`` 非空值的保存期校验（§8.4；复用条件 literal 同一入口）。

    - ``value_type == 'multi_enum'``：整体必须是数组（否则按类型不符拒），逐项按选项校验
      （禁用 / 枚举外的选项同样被拒）；值本身允许空数组（写入侧 ``validate_and_encode`` 同源）；
    - 其它类型：单值 literal 校验（类型 / enum 禁用选项 / ``validation_json`` / ``datetime``
      规范 UTC）。失败 reason 与条件叶子同一族（``custom_field_value_*`` /
      ``custom_field_literal_not_canonical``），code 仍是 ``automation_rule_invalid``。
    """
    value_type = custom_field_value_type(field_def)
    if value_type == "multi_enum" and not isinstance(value, (list, tuple)):
        raise _fail(
            "custom_field_value_type_mismatch",
            f"{field}.value: multi_enum 字段的值必须是数组",
            field=f"{field}.value",
            path=path,
            value_type=value_type,
        )
    validate_custom_field_literal(
        field_def,
        path=path,
        op=OP_CONTAINS if value_type == "multi_enum" else OP_EQ,
        value=value,
        field=field,
    )


def validate_references(
    condition: Any,
    actions: Sequence[Mapping[str, Any]],
    checker: ReferenceChecker | None,
    *,
    trigger: Mapping[str, Any] | None = None,
) -> None:
    """按 checker 核对条件与动作里的 DB 引用；``checker is None`` ⇒ 全部跳过（M0 纯校验）。

    ``trigger`` 只用于推导 ``set_custom_field`` 动作的落点实体类型（§8.4）；不传时按
    「任一可选实体」查字段可用性。
    """
    if checker is None:
        return
    project_id = str(getattr(checker, "project_id", "") or "")

    for key in referenced_role_keys(condition, actions):
        if not checker.role_exists(key):
            in_condition = bool(role_key_of_path(_first_role_path(condition, key)))
            raise _fail(
                "unknown_role",
                f"角色 key {key!r} 不存在或已删除",
                field="condition" if in_condition else "actions",
                role_key=key,
            )
    for leaf in condition_leaves(condition):
        path = str(leaf.get("path") or "")
        entity_type, key = custom_field_ref_of_path(path)
        if not key:
            continue
        field_def = _require_custom_field(
            checker, project_id, key, entity_type, field="condition", path=path
        )
        validate_custom_field_literal(
            field_def,
            path=path,
            op=str(leaf.get("op") or ""),
            value=leaf.get("value"),
            field="condition",
        )

    action_entity = action_entity_type(trigger)
    for index, action in enumerate(actions or ()):
        if not isinstance(action, Mapping):
            continue
        field = f"actions[{index}]"
        # ``set_custom_field`` 的 ``field_key``（M4b）：落点实体来自触发事件
        action_field_key = str(action.get("field_key") or "").strip()
        action_field_def: Any = None
        if action_field_key:
            action_field_def = _require_custom_field(
                checker,
                project_id,
                action_field_key,
                action_entity,
                field=f"{field}.field_key",
                path="",
            )
        action_type = action.get("type")
        if (
            action_type == ACTION_SET_CUSTOM_FIELD
            and action_field_def is not None
            and action.get("value") is not None
        ):
            # ``value: null`` = 清除（合法，不校验 literal）；非空值按字段类型 / 选项 /
            # validation_json / datetime 规范 UTC 走同一入口（M4b，§8.4）。
            _validate_set_custom_field_value(
                action_field_def,
                value=action.get("value"),
                field=field,
                path=f"{field}.value",
            )
        if action_type == ACTION_TRANSITION:
            to_status = str(action.get("to_status") or "")
            if not checker.status_exists(to_status):
                raise _fail(
                    "unknown_status",
                    f"{field}.to_status 状态 {to_status!r} 不存在或已删除",
                    field=f"{field}.to_status",
                    status_key=to_status,
                )
        elif action_type == ACTION_SET_TARGET_VERSION:
            version_id = str(action.get("version_id") or "")
            state = checker.version_state(version_id)
            if not state:
                raise _fail(
                    "unknown_version",
                    f"{field}.version_id 版本 {version_id!r} 不属于本项目或不存在",
                    field=f"{field}.version_id",
                    version_id=version_id,
                )
            if state == VERSION_STATE_ARCHIVED:
                raise _fail(
                    "version_archived",
                    f"{field}.version_id 版本 {version_id!r} 已归档",
                    field=f"{field}.version_id",
                    version_id=version_id,
                )
        elif action_type == ACTION_ASSIGN:
            uid = str(action.get("assignee_uid") or "")
            _require_member(checker, uid, field=f"{field}.assignee_uid", min_role="developer")
        elif action_type == ACTION_APPEND_TASK:
            role_key = str(action.get("role_key") or "")
            if role_key and not checker.role_exists(role_key):
                raise _fail(
                    "role_key_unknown",
                    f"{field}.role_key 角色 {role_key!r} 不存在或已删除",
                    field=f"{field}.role_key",
                    role_key=role_key,
                )
            uid = str(action.get("assignee_uid") or "")
            if uid:
                _require_member(checker, uid, field=f"{field}.assignee_uid", min_role="developer")
        elif action_type == ACTION_NOTIFY:
            recipients = action.get("recipient_uids")
            if isinstance(recipients, (list, tuple)):
                for position, uid in enumerate(recipients):
                    _require_member(
                        checker,
                        str(uid),
                        field=f"{field}.recipient_uids[{position}]",
                        min_role="",
                    )


def _first_role_path(condition: Any, role_key: str) -> str:
    for path in condition_paths(condition):
        if role_key_of_path(path) == role_key:
            return path
    return ""


def _require_member(
    checker: ReferenceChecker,
    uid: str,
    *,
    field: str,
    min_role: str,
) -> None:
    role = checker.member_role(uid)
    if not role:
        raise _fail(
            "member_not_found",
            f"{field} 用户 {uid!r} 不是本项目有效成员",
            field=field,
            uid=uid,
        )
    if min_role and _role_rank(role) < _role_rank(min_role):
        raise _fail(
            "member_role_insufficient",
            f"{field} 用户 {uid!r} 的项目角色 {role!r} 低于 {min_role}",
            field=field,
            uid=uid,
            role=role,
            min_role=min_role,
        )


# ── 删除冲突扫描（§5.3：0.6 删除自定义状态 / 角色前调用）────────────────

def find_rule_ids_referencing(
    conn: sqlite3.Connection,
    *,
    status_key: str = "",
    role_key: str = "",
    field_key: str = "",
) -> list[str]:
    """返回引用指定状态 / 角色 / 自定义字段的**未删除**规则 id 列表（按 ``created_at_ms, id`` 升序）。

    读法：扫 ``automation_rules`` 的 ``condition_json`` / ``actions_json``，用
    :func:`referenced_status_keys` / :func:`referenced_role_keys` /
    :func:`referenced_custom_field_refs` 做结构化匹配（不靠字符串包含，避免误报）。
    缺表（067 之前）⇒ ``[]``。

    ``field_key``：0.7.1 · #260 M2 起覆盖条件双前缀（``issue.custom_fields.<key>`` /
    ``task.custom_fields.<key>``）与动作 ``field_key``（``set_custom_field``），按 key
    命中（不因实体错配 / 未选择放过；宁可多拦，不错放）。

    冲突响应由删除命令 / 全局字段归档命令接线：命中即 409
    ``automation_reference_conflict``，payload 列出 ``rule_ids``；本函数**不改**任何
    规则语义。
    """
    if not guard.has_table(conn, TABLE_RULES):
        return []
    rows = conn.execute(
        f"SELECT id, condition_json, actions_json FROM {TABLE_RULES}"
        " WHERE deleted_at_ms IS NULL ORDER BY created_at_ms ASC, id ASC"
    ).fetchall()
    matched: list[str] = []
    for row in rows:
        condition = loads_json(row["condition_json"], {})
        actions = loads_json(row["actions_json"], [])
        if not isinstance(actions, list):
            actions = []
        hit = False
        if status_key and status_key in referenced_status_keys(condition, actions):
            hit = True
        if role_key and role_key in referenced_role_keys(condition, actions):
            hit = True
        if field_key and field_key in {
            ref["field_key"] for ref in referenced_custom_field_refs(condition, actions)
        }:
            hit = True
        if hit:
            matched.append(str(row["id"]))
    return matched


def reference_conflict_error(
    *,
    status_key: str = "",
    role_key: str = "",
    rule_ids: Sequence[str] = (),
) -> AutomationRuleError:
    """构造 §5.3 的 409 冲突错误对象（M1 删除命令直接用）。"""
    target = f"status={status_key}" if status_key else f"role={role_key}"
    return AutomationRuleError(
        "automation_reference_conflict",
        f"{target} 仍被自动化规则引用：{', '.join(rule_ids)}",
        code=CODE_AUTOMATION_REFERENCE_CONFLICT,
        field="",
        rule_ids=list(rule_ids),
        status_key=str(status_key or ""),
        role_key=str(role_key or ""),
    )


__all__ = [
    "MEMBER_ROLES",
    "VERSION_STATE_ARCHIVED",
    "FieldReferenceScanError",
    "ProjectReferenceChecker",
    "ReferenceChecker",
    "action_entity_type",
    "find_field_rule_references",
    "find_rule_ids_referencing",
    "reference_conflict_error",
    "referenced_custom_field_keys",
    "referenced_custom_field_refs",
    "referenced_role_keys",
    "referenced_status_keys",
    "validate_references",
]
