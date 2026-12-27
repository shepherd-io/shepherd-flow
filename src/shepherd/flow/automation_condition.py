"""事件自动化 · 条件 DSL：结构校验 + 纯函数求值（0.7.0 · #432 M0）。

真源：`docs/design/event-automation.md` §4.3（只读资源投影）/ §6.1（语法）/
§6.2（求值语义）/ §5.2（校验与限制）。

口径（每条都对应 §6.2 的原文）：

1. **条件为空 / ``{}`` ⇒ true**（只按 trigger 触发）。
2. **组合节点**：``all``（全部 true）/ ``any``（任一 true）/ ``not``（子表达式取反）；
   每个节点必须有且只有一个组合键或叶子结构。
3. **叶子**：``{"path", "op", "value"}``；操作符闭集 ``eq / ne / in / contains /
   exists / gt / gte / lt / lte`` —— 没有正则、没有 eval、没有函数调用。
4. **求值是纯函数**：输入 = 规范化事件信封 + issue / task / project 只读投影；
   不查库、不读文件、不调外部。缺失路径、类型错误、投影缺失 ⇒ **false（fail-closed）**。
   ``ne`` 对缺失路径也是 false（缺失不满足任何正向断言）；``exists: false`` 才算
   「不存在」的正向断言。
5. **投影是「评估时的当前状态」**，不是事件发生时的历史快照（§4.3 语义约束）。
   需要事件当时的精确值时用 ``event.payload.*`` —— 本模块不把投影伪装成历史快照。
6. 限制（§5.2）：深度 ≤5、节点 ≤50、路径 ≤128 字符；每节点未知字段拒绝；
   路径必须在白名单命名空间内。
7. 自定义字段路径（0.7.1 · #260 M4）：``issue.custom_fields.<key>`` 与
   ``task.custom_fields.<key>`` 同词表；字段类型相关的操作符闭集与 literal 校验由
   :func:`validate_custom_field_literal` 在**规则保存期**执行（需要字段定义行），
   运行期求值不重跑这些约束（存量规则不自动失效）。
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from shepherd.flow.automation_errors import AutomationRuleError, is_scalar

# ── 限制 ────────────────────────────────────────────────────────────────
MAX_CONDITION_DEPTH = 5
MAX_CONDITION_NODES = 50
MAX_PATH_LEN = 128
MAX_VALUE_STRING_LEN = 512
MAX_VALUE_LIST_ITEMS = 20

#: 组合键（闭集）。
COMBO_ALL = "all"
COMBO_ANY = "any"
COMBO_NOT = "not"
COMBO_KEYS: tuple[str, ...] = (COMBO_ALL, COMBO_ANY, COMBO_NOT)

#: 叶子操作符（闭集）。
OP_EQ = "eq"
OP_NE = "ne"
OP_IN = "in"
OP_CONTAINS = "contains"
OP_EXISTS = "exists"
OP_GT = "gt"
OP_GTE = "gte"
OP_LT = "lt"
OP_LTE = "lte"
OPERATORS: tuple[str, ...] = (OP_EQ, OP_NE, OP_IN, OP_CONTAINS, OP_EXISTS, OP_GT, OP_GTE, OP_LT, OP_LTE)
COMPARE_OPS: frozenset[str] = frozenset({OP_GT, OP_GTE, OP_LT, OP_LTE})

#: 自定义字段条件的操作符闭集（§4.1 / custom-fields.md §8.3）：字段 ``value_type`` →
#: 允许的操作符。字符串族含 ``contains``（子串）；有序族（数字 / 日期 / 时间）含比较型；
#: ``multi_enum`` 只认 ``contains``（标量 = 任一命中，数组 = 全部包含）与 ``exists``。
CUSTOM_FIELD_OPERATORS: dict[str, frozenset[str]] = {
    "string": frozenset({OP_EQ, OP_NE, OP_IN, OP_CONTAINS, OP_EXISTS}),
    "text": frozenset({OP_EQ, OP_NE, OP_IN, OP_CONTAINS, OP_EXISTS}),
    "url": frozenset({OP_EQ, OP_NE, OP_IN, OP_CONTAINS, OP_EXISTS}),
    "integer": frozenset({OP_EQ, OP_NE, OP_IN, OP_EXISTS, OP_GT, OP_GTE, OP_LT, OP_LTE}),
    "number": frozenset({OP_EQ, OP_NE, OP_IN, OP_EXISTS, OP_GT, OP_GTE, OP_LT, OP_LTE}),
    "date": frozenset({OP_EQ, OP_NE, OP_IN, OP_EXISTS, OP_GT, OP_GTE, OP_LT, OP_LTE}),
    "datetime": frozenset({OP_EQ, OP_NE, OP_IN, OP_EXISTS, OP_GT, OP_GTE, OP_LT, OP_LTE}),
    "bool": frozenset({OP_EQ, OP_NE, OP_IN, OP_EXISTS}),
    "enum": frozenset({OP_EQ, OP_NE, OP_IN, OP_EXISTS}),
    "user": frozenset({OP_EQ, OP_NE, OP_IN, OP_EXISTS}),
    "multi_enum": frozenset({OP_CONTAINS, OP_EXISTS}),
}

#: 叶子允许的键（闭集）。
LEAF_KEYS: tuple[str, ...] = ("path", "op", "value")

# ── 路径白名单（§4.3 只读投影）─────────────────────────────────────────
#: ``event.*`` 的标量字段（信封本身）。
EVENT_ENVELOPE_FIELDS: tuple[str, ...] = (
    "event_id",
    "event_type",
    "schema_version",
    "occurred_at_ms",
    "project_id",
    "actor_uid",
    "actor_agent",
    "on_behalf",
    "resource_type",
    "resource_id",
    "before_rev",
    "after_rev",
)
#: ``issue.*`` 的标量字段。
ISSUE_PROJECTION_FIELDS: tuple[str, ...] = (
    "id",
    "status",
    "issue_type",
    "business_line_key",
    "workflow_policy_key",
    "target_version",
    "assignee",
    "owner",
    "archived",
)
#: ``task.*`` 的标量字段。
TASK_PROJECTION_FIELDS: tuple[str, ...] = (
    "id",
    "issue_id",
    "status",
    "role_key",
    "assignee",
)

_PAYLOAD_KEY_RE = re.compile(r"^[A-Za-z0-9_]{1,64}$")
_ROLE_KEY_RE = re.compile(r"^[a-z][a-z0-9_]{1,39}$")
_CUSTOM_FIELD_KEY_RE = re.compile(r"^[A-Za-z0-9_]{1,64}$")


@dataclass(frozen=True)
class ConditionContext:
    """条件求值的只读输入：规范化事件信封 + 三类投影（缺投影 ⇒ 视为缺失）。"""

    event: Mapping[str, Any] = field(default_factory=dict)
    issue: Mapping[str, Any] | None = None
    task: Mapping[str, Any] | None = None
    project: Mapping[str, Any] | None = None


def _fail(reason: str, message: str, *, field: str, **detail: Any) -> AutomationRuleError:
    return AutomationRuleError(reason, message, field=field, **detail)


# ── 路径校验 ────────────────────────────────────────────────────────────

def validate_path(path: Any, *, field: str = "condition.path") -> str:
    """校验条件路径是否落在白名单命名空间；返回去空白后的路径。"""
    if not isinstance(path, str):
        raise _fail("condition_path_not_string", f"{field} 必须是字符串", field=field)
    text = path.strip()
    if not text:
        raise _fail("condition_path_empty", f"{field} 不能为空", field=field)
    if len(text) > MAX_PATH_LEN:
        raise _fail(
            "condition_path_too_long",
            f"{field} 超过 {MAX_PATH_LEN} 字符",
            field=field,
            max_length=MAX_PATH_LEN,
        )
    parts = text.split(".")
    root = parts[0]
    if root == "event":
        if len(parts) == 2 and parts[1] in EVENT_ENVELOPE_FIELDS:
            return text
        if len(parts) == 3 and parts[1] == "payload" and _PAYLOAD_KEY_RE.match(parts[2]):
            return text
    elif root == "issue":
        if len(parts) == 2 and parts[1] in ISSUE_PROJECTION_FIELDS:
            return text
        if len(parts) == 3 and parts[1] == "roles" and _ROLE_KEY_RE.match(parts[2]):
            return text
        if len(parts) == 3 and parts[1] == "custom_fields" and _CUSTOM_FIELD_KEY_RE.match(parts[2]):
            return text
    elif root == "task":
        if len(parts) == 2 and parts[1] in TASK_PROJECTION_FIELDS:
            return text
        if len(parts) == 3 and parts[1] == "custom_fields" and _CUSTOM_FIELD_KEY_RE.match(parts[2]):
            return text
    elif root == "project":
        if len(parts) == 2 and parts[1] == "id":
            return text
    raise _fail(
        "condition_path_not_whitelisted",
        f"{field} 不在允许的路径白名单内：{text}",
        field=field,
        path=text,
    )


def role_key_of_path(path: str) -> str:
    """若路径是 ``issue.roles.<key>`` 则返回 role key，否则空串（引用校验用）。"""
    parts = str(path or "").split(".")
    if len(parts) == 3 and parts[0] == "issue" and parts[1] == "roles":
        return parts[2]
    return ""


def custom_field_ref_of_path(path: str) -> tuple[str, str]:
    """``issue.custom_fields.<key>`` / ``task.custom_fields.<key>`` → ``(entity_type, key)``。

    不是自定义字段路径 ⇒ ``("", "")``。实体类型取自路径前缀（引用校验 / doctor 用），
    实体是否错配由调用方按字段 ``applies_to`` 与项目选择判（§8.3）。
    """
    parts = str(path or "").split(".")
    if (
        len(parts) == 3
        and parts[0] in ("issue", "task")
        and parts[1] == "custom_fields"
        and parts[2]
    ):
        return (parts[0], parts[2])
    return ("", "")


def custom_field_key_of_path(path: str) -> str:
    """若路径是 ``issue.custom_fields.<key>`` / ``task.custom_fields.<key>`` 则返回字段 key，否则空串。"""
    return custom_field_ref_of_path(path)[1]


# ── 值校验 ──────────────────────────────────────────────────────────────

def _check_scalar(value: Any, *, field: str, op: str) -> Any:
    if not is_scalar(value):
        raise _fail(
            "condition_value_not_scalar",
            f"{field} 只接受标量（字符串 / 数字 / 布尔）",
            field=field,
            op=op,
        )
    if isinstance(value, str) and len(value) > MAX_VALUE_STRING_LEN:
        raise _fail(
            "condition_value_too_long",
            f"{field} 超过 {MAX_VALUE_STRING_LEN} 字符",
            field=field,
            max_length=MAX_VALUE_STRING_LEN,
        )
    return value


def _check_scalar_list(value: Any, *, field: str, op: str) -> list[Any]:
    if not isinstance(value, (list, tuple)):
        raise _fail("condition_value_not_array", f"{field} 必须是数组", field=field, op=op)
    if not value:
        raise _fail("condition_value_array_empty", f"{field} 不能为空数组", field=field, op=op)
    if len(value) > MAX_VALUE_LIST_ITEMS:
        raise _fail(
            "condition_value_too_many_items",
            f"{field} 最多 {MAX_VALUE_LIST_ITEMS} 项",
            field=field,
            max_items=MAX_VALUE_LIST_ITEMS,
        )
    out: list[Any] = []
    for index, item in enumerate(value):
        out.append(_check_scalar(item, field=f"{field}[{index}]", op=op))
    return out


def _validate_leaf(raw: Mapping[str, Any], *, field: str) -> dict[str, Any]:
    unknown = sorted(set(raw) - set(LEAF_KEYS))
    if unknown:
        raise _fail(
            "condition_leaf_unknown_field",
            f"{field} 出现未知字段：{unknown[0]}",
            field=f"{field}.{unknown[0]}",
        )
    if "path" not in raw:
        raise _fail("condition_leaf_missing_path", f"{field} 缺少 path", field=f"{field}.path")
    if "op" not in raw:
        raise _fail("condition_leaf_missing_op", f"{field} 缺少 op", field=f"{field}.op")
    path = validate_path(raw["path"], field=f"{field}.path")
    op = raw["op"]
    if not isinstance(op, str) or op not in OPERATORS:
        raise _fail(
            "condition_op_unknown",
            f"{field}.op 未知操作符：{op!r}",
            field=f"{field}.op",
            op=str(op),
        )
    if "value" not in raw or raw["value"] is None:
        raise _fail(
            "condition_leaf_missing_value",
            f"{field} 缺少 value（{op} 需要比较值）",
            field=f"{field}.value",
        )
    value = raw["value"]
    if op == OP_EXISTS:
        if not isinstance(value, bool):
            raise _fail(
                "condition_exists_value_not_boolean",
                f"{field}.value 对 exists 必须是布尔",
                field=f"{field}.value",
            )
        return {"path": path, "op": op, "value": value}
    if op in (OP_EQ, OP_NE):
        return {"path": path, "op": op, "value": _check_scalar(value, field=f"{field}.value", op=op)}
    if op == OP_IN:
        return {
            "path": path,
            "op": op,
            "value": _check_scalar_list(value, field=f"{field}.value", op=op),
        }
    if op == OP_CONTAINS:
        if isinstance(value, str):
            return {"path": path, "op": op, "value": _check_scalar(value, field=f"{field}.value", op=op)}
        return {
            "path": path,
            "op": op,
            "value": _check_scalar_list(value, field=f"{field}.value", op=op),
        }
    # gt / gte / lt / lte：数字或同类型字符串（ISO 时间字符串）
    checked = _check_scalar(value, field=f"{field}.value", op=op)
    if isinstance(checked, bool) or not isinstance(checked, (int, float, str)):
        raise _fail(
            "condition_compare_value_invalid",
            f"{field}.value 只接受数字或字符串（{op}）",
            field=f"{field}.value",
            op=op,
        )
    return {"path": path, "op": op, "value": checked}


def _is_leaf(raw: Mapping[str, Any]) -> bool:
    return any(key in raw for key in LEAF_KEYS)


def _validate_node(raw: Any, *, field: str, depth: int, counter: list[int]) -> dict[str, Any]:
    if not isinstance(raw, Mapping):
        raise _fail("condition_not_object", f"{field} 必须是对象", field=field)
    if depth > MAX_CONDITION_DEPTH:
        raise _fail(
            "condition_depth_exceeded",
            f"条件最大深度 {MAX_CONDITION_DEPTH}（{field} 已到第 {depth} 层）",
            field=field,
            max_depth=MAX_CONDITION_DEPTH,
        )
    counter[0] += 1
    if counter[0] > MAX_CONDITION_NODES:
        raise _fail(
            "condition_nodes_exceeded",
            f"条件最大节点数 {MAX_CONDITION_NODES}",
            field=field,
            max_nodes=MAX_CONDITION_NODES,
        )

    combo_keys = [key for key in COMBO_KEYS if key in raw]
    if combo_keys:
        if len(combo_keys) > 1:
            raise _fail(
                "condition_node_ambiguous",
                f"{field} 同时出现多个组合键：{','.join(combo_keys)}",
                field=field,
            )
        unknown = sorted(set(raw) - set(COMBO_KEYS))
        if unknown:
            raise _fail(
                "condition_unknown_field",
                f"{field} 出现未知字段：{unknown[0]}",
                field=f"{field}.{unknown[0]}",
            )
        key = combo_keys[0]
        operand = raw[key]
        if key == COMBO_NOT:
            if isinstance(operand, Mapping):
                return {key: _validate_node(operand, field=f"{field}.{key}", depth=depth + 1, counter=counter)}
            if isinstance(operand, (list, tuple)) and len(operand) == 1:
                return {
                    key: _validate_node(
                        operand[0], field=f"{field}.{key}[0]", depth=depth + 1, counter=counter
                    )
                }
            raise _fail(
                "condition_not_operand_invalid",
                f"{field}.not 只接受一个条件节点",
                field=f"{field}.{key}",
            )
        if not isinstance(operand, (list, tuple)):
            raise _fail(
                "condition_children_not_array",
                f"{field}.{key} 必须是条件节点数组",
                field=f"{field}.{key}",
            )
        if not operand:
            raise _fail(
                "condition_children_empty",
                f"{field}.{key} 不能为空数组（无条件请用 {{}}）",
                field=f"{field}.{key}",
            )
        return {
            key: [
                _validate_node(item, field=f"{field}.{key}[{index}]", depth=depth + 1, counter=counter)
                for index, item in enumerate(operand)
            ]
        }

    if _is_leaf(raw):
        return _validate_leaf(raw, field=field)

    if not raw:
        raise _fail(
            "condition_node_empty",
            f"{field} 是空对象（根条件为空请用 {{}}）",
            field=field,
        )
    unknown = sorted(raw)
    raise _fail(
        "condition_unknown_field",
        f"{field} 出现未知字段：{unknown[0]}",
        field=f"{field}.{unknown[0]}",
    )


def validate_condition(raw: Any) -> dict[str, Any]:
    """校验并规范化条件树：``{}`` 或 ``None`` ⇒ ``{}``（永远 true）。"""
    if raw is None:
        return {}
    if not isinstance(raw, Mapping):
        raise _fail("condition_not_object", "condition 必须是对象", field="condition")
    if not raw:
        return {}
    counter = [0]
    return _validate_node(raw, field="condition", depth=1, counter=counter)


# ── 自定义字段条件：字段类型相关的操作符闭集 + literal 校验（保存期）──────
# 运行期求值**不**重跑这里的约束：存量规则在字段定义后续收紧（选项禁用 / min-max /
# max_length 变化）后仍按原 literal 求值，不自动失效（custom-fields.md §8.3）。


def _field_column(field_def: Any, name: str, default: Any = None) -> Any:
    """字段定义行（``sqlite3.Row`` / Mapping）取列；缺列 ⇒ ``default``。"""
    if isinstance(field_def, Mapping):
        return field_def.get(name, default)
    try:
        return field_def[name]
    except (KeyError, IndexError, TypeError):
        return default


def custom_field_value_type(field_def: Any) -> str:
    """字段定义行的 ``value_type``（缺列 ⇒ 空串）。

    公开的薄封装：``set_custom_field.value`` 的保存期校验（``automation_refs``）按
    ``value_type`` 选择字面量校验形态（``multi_enum`` 整体数组 vs 其它单值）。
    """
    return str(_field_column(field_def, "value_type", "") or "")


def _literal_detail(exc: Any) -> dict[str, Any]:
    """把 ``CustomFieldError.details`` 摊进 reason 载荷（不覆盖 reason / field）。"""
    out: dict[str, Any] = {"detail_code": str(getattr(exc, "code", "") or "")}
    raw = getattr(exc, "details", None)
    if isinstance(raw, Mapping):
        for name, value in raw.items():
            if name in ("reason", "field", "field_key", "custom_field_key", "value_type", "op", "path"):
                continue
            out["literal" if name == "value" else str(name)] = value
    return out


def _check_custom_field_literal(
    field_def: Any, literal: Any, *, value_type: str, field: str, path: str, op: str
) -> None:
    """一个 literal 过 ``validate_and_encode``（类型 / 枚举选项 / validation_json）。"""
    from shepherd.flow import custom_fields as cf

    key = str(_field_column(field_def, "key", "") or "")
    try:
        value_json, _num, _text = cf.validate_and_encode(field_def, literal)
    except cf.CustomFieldError as exc:
        reason = (
            "custom_field_value_type_mismatch"
            if exc.code == cf.FIELD_TYPE_MISMATCH
            else "custom_field_value_not_allowed"
        )
        raise _fail(
            reason,
            f"{field}: literal 不符合字段 {key!r}（{value_type}）的约束：{exc}",
            field=field,
            path=path,
            op=op,
            custom_field_key=key,
            value_type=value_type,
            **_literal_detail(exc),
        ) from exc
    if value_type == "datetime":
        # 运行期比较的是投影里的**规范 UTC 串**（YYYY-MM-DDTHH:MM:SS.mmmZ）。非规范
        # 时区偏移（+08:00）存下来会「保存成功但永不命中 / 字符串比较语义漂移」⇒
        # 保存期就拒，要求写成规范 UTC（custom-fields.md §8.3）。
        expected = json.dumps(literal, ensure_ascii=False, separators=(",", ":"))
        if value_json != expected:
            raise _fail(
                "custom_field_literal_not_canonical",
                f"{field}: datetime literal 必须是规范 UTC 形态 "
                f"{json.loads(value_json)}（收到 {literal!r}）",
                field=field,
                path=path,
                op=op,
                custom_field_key=key,
                value_type=value_type,
                expected=json.loads(value_json),
            )


def validate_custom_field_literal(
    field_def: Any, *, path: str, op: str, value: Any, field: str
) -> None:
    """按字段类型校验自定义字段条件叶子的操作符闭集与 literal（§4.1 / §8.3）。

    规则保存期由 :func:`shepherd.flow.automation_refs.validate_references` 调用
    （需要 DB 里的字段定义行）。失败一律 :class:`AutomationRuleError`（稳定
    reason，code 仍为 ``automation_rule_invalid``）：

    - ``custom_field_operator_not_allowed``：操作符不在该 ``value_type`` 闭集内；
    - ``custom_field_value_type_mismatch``：literal 类型不符（如整数给字符串）；
    - ``custom_field_value_not_allowed``：枚举外值 / 禁用选项 / ``validation_json`` 不过；
    - ``custom_field_literal_not_canonical``：``datetime`` 非规范 UTC 串。
    """
    value_type = str(_field_column(field_def, "value_type", "") or "")
    key = str(_field_column(field_def, "key", "") or "")
    allowed = CUSTOM_FIELD_OPERATORS.get(value_type)
    if allowed is None:
        raise _fail(
            "custom_field_value_type_unknown",
            f"{field}: 字段 {key!r} 的 value_type {value_type!r} 不在闭集内",
            field=field,
            path=path,
            custom_field_key=key,
            value_type=value_type,
        )
    if op not in allowed:
        raise _fail(
            "custom_field_operator_not_allowed",
            f"{field}: 字段 {key!r}（{value_type}）不接受操作符 {op!r}"
            f"（允许：{', '.join(sorted(allowed))}）",
            field=field,
            path=path,
            op=op,
            custom_field_key=key,
            value_type=value_type,
            allowed_ops=sorted(allowed),
        )
    if op == OP_EXISTS:
        return
    if op in (OP_EQ, OP_NE):
        _check_custom_field_literal(
            field_def, value, value_type=value_type, field=f"{field}.value", path=path, op=op
        )
        return
    if op == OP_IN:
        items = value if isinstance(value, (list, tuple)) else []
        for position, item in enumerate(items):
            _check_custom_field_literal(
                field_def,
                item,
                value_type=value_type,
                field=f"{field}.value[{position}]",
                path=path,
                op=op,
            )
        return
    if op == OP_CONTAINS:
        if value_type == "multi_enum":
            items = value if isinstance(value, (list, tuple)) else [value]
            for position, item in enumerate(items):
                # 单个选项按 label 走同一入口（单元素数组）：禁用 / 枚举外的选项同样被拒
                _check_custom_field_literal(
                    field_def,
                    [item],
                    value_type=value_type,
                    field=f"{field}.value[{position}]",
                    path=path,
                    op=op,
                )
            return
        # string / text / url：子串断言，不要求子串本身是合法字段值（可短于 min_length）
        if not isinstance(value, str):
            raise _fail(
                "custom_field_value_type_mismatch",
                f"{field}.value: {value_type} 的 contains 只接受字符串子串",
                field=f"{field}.value",
                path=path,
                op=op,
                custom_field_key=key,
                value_type=value_type,
            )
        return
    # gt / gte / lt / lte（只有有序族能走到这里；操作符闭集已挡）
    _check_custom_field_literal(
        field_def, value, value_type=value_type, field=f"{field}.value", path=path, op=op
    )


# ── 求值（纯函数，fail-closed）───────────────────────────────────────────

def _resolve(path: str, context: ConditionContext) -> Any:
    """按路径取当前值；缺失 / 投影不可用 ⇒ ``None``（= 不存在）。"""
    parts = path.split(".")
    root = parts[0]
    if root == "event":
        if len(parts) == 2:
            return _get(context.event, parts[1])
        payload = context.event.get("payload") if isinstance(context.event, Mapping) else None
        if isinstance(payload, Mapping):
            return _get(payload, parts[2])
        return None
    if root == "issue":
        if not isinstance(context.issue, Mapping):
            return None
        if len(parts) == 2:
            value = _get(context.issue, parts[1])
            return value
        bucket = context.issue.get(parts[1])
        if not isinstance(bucket, Mapping):
            return None
        value = _get(bucket, parts[2])
        if parts[1] == "roles" and (value is None or value == ""):
            return None
        return value
    if root == "task":
        if not isinstance(context.task, Mapping):
            return None
        if len(parts) == 2:
            return _get(context.task, parts[1])
        # ``task.custom_fields.<key>``（0.7.1 · #260 M4）：与 issue 同形的桶结构
        bucket = context.task.get(parts[1])
        if not isinstance(bucket, Mapping):
            return None
        return _get(bucket, parts[2])
    if root == "project":
        if not isinstance(context.project, Mapping):
            return None
        return _get(context.project, parts[1])
    return None


def _get(mapping: Mapping[str, Any], key: str) -> Any:
    if not isinstance(mapping, Mapping) or key not in mapping:
        return None
    return mapping[key]


def _type_family(value: Any) -> str:
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, (int, float)):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, (list, tuple)):
        return "list"
    if isinstance(value, Mapping):
        return "object"
    return "none"


def _strict_equal(left: Any, right: Any) -> bool:
    """同类型严格相等：数字与字符串不隐式转换；bool 与 number 不混。"""
    if not is_scalar(left) or not is_scalar(right):
        return False
    left_family = _type_family(left)
    right_family = _type_family(right)
    if left_family != right_family:
        return False
    return left == right


def _eval_leaf(leaf: Mapping[str, Any], context: ConditionContext) -> bool:
    path = str(leaf.get("path") or "")
    op = str(leaf.get("op") or "")
    expected = leaf.get("value")
    actual = _resolve(path, context)

    if op == OP_EXISTS:
        present = actual is not None
        return bool(expected) == present
    if actual is None:
        # 缺失路径不满足任何正向断言（§6.2：ne 对缺失也为 false）
        return False
    if op == OP_EQ:
        return _strict_equal(actual, expected)
    if op == OP_NE:
        if _type_family(actual) != _type_family(expected):
            return False
        return not _strict_equal(actual, expected)
    if op == OP_IN:
        if not isinstance(expected, (list, tuple)):
            return False
        return any(_strict_equal(actual, item) for item in expected)
    if op == OP_CONTAINS:
        if isinstance(actual, str):
            return isinstance(expected, str) and expected in actual
        if isinstance(actual, (list, tuple)):
            if isinstance(expected, str):
                return any(_strict_equal(item, expected) for item in actual)
            if isinstance(expected, (list, tuple)):
                return all(
                    any(_strict_equal(item, needle) for item in actual) for needle in expected
                )
            return any(_strict_equal(item, expected) for item in actual)
        return False
    if op in COMPARE_OPS:
        if isinstance(actual, bool) or isinstance(expected, bool):
            return False
        left: Any
        right: Any
        if isinstance(actual, (int, float)) and isinstance(expected, (int, float)) or isinstance(actual, str) and isinstance(expected, str):
            left, right = actual, expected
        else:
            return False
        if op == OP_GT:
            return bool(left > right)
        if op == OP_GTE:
            return bool(left >= right)
        if op == OP_LT:
            return bool(left < right)
        return bool(left <= right)
    return False


def evaluate(condition: Any, context: ConditionContext) -> bool:
    """评估条件树：真 / 假；任何异常 / 类型错误 / 未知结构 ⇒ false（fail-closed）。"""
    try:
        return _evaluate(condition, context)
    except Exception:  # noqa: BLE001 - §6.2：任何运行期错误一律 false
        return False


def evaluate_with_reason(condition: Any, context: ConditionContext) -> tuple[bool, str]:
    """同 :func:`evaluate`，额外返回失败原因（空串 = 正常求值）。"""
    try:
        return _evaluate(condition, context), ""
    except Exception as exc:  # noqa: BLE001
        return False, f"condition_error:{type(exc).__name__}"


def _evaluate(node: Any, context: ConditionContext) -> bool:
    if node is None:
        return True
    if not isinstance(node, Mapping):
        return False
    if not node:
        return True
    if COMBO_ALL in node:
        children = node.get(COMBO_ALL)
        if not isinstance(children, (list, tuple)) or not children:
            return False
        return all(_evaluate(child, context) for child in children)
    if COMBO_ANY in node:
        children = node.get(COMBO_ANY)
        if not isinstance(children, (list, tuple)) or not children:
            return False
        return any(_evaluate(child, context) for child in children)
    if COMBO_NOT in node:
        return not _evaluate(node.get(COMBO_NOT), context)
    if _is_leaf(node):
        return _eval_leaf(node, context)
    return False


def condition_leaves(condition: Any) -> list[dict[str, Any]]:
    """条件树里的全部叶子（按出现顺序，浅拷贝；保存期按字段类型校验用）。"""
    out: list[dict[str, Any]] = []

    def walk(node: Any) -> None:
        if not isinstance(node, Mapping):
            return
        for key in COMBO_KEYS:
            if key in node:
                operand = node[key]
                items = operand if isinstance(operand, (list, tuple)) else [operand]
                for item in items:
                    walk(item)
                return
        if _is_leaf(node):
            out.append(dict(node))

    walk(condition)
    return out


def condition_paths(condition: Any) -> list[str]:
    """条件树里引用的全部路径（按出现顺序；引用校验 / 冲突扫描用）。"""
    return [
        str(leaf["path"])
        for leaf in condition_leaves(condition)
        if isinstance(leaf.get("path"), str)
    ]


__all__ = [
    "COMBO_ALL",
    "COMBO_ANY",
    "COMBO_KEYS",
    "COMBO_NOT",
    "COMPARE_OPS",
    "CUSTOM_FIELD_OPERATORS",
    "EVENT_ENVELOPE_FIELDS",
    "ISSUE_PROJECTION_FIELDS",
    "LEAF_KEYS",
    "MAX_CONDITION_DEPTH",
    "MAX_CONDITION_NODES",
    "MAX_PATH_LEN",
    "MAX_VALUE_LIST_ITEMS",
    "MAX_VALUE_STRING_LEN",
    "OPERATORS",
    "TASK_PROJECTION_FIELDS",
    "ConditionContext",
    "condition_leaves",
    "condition_paths",
    "custom_field_key_of_path",
    "custom_field_ref_of_path",
    "custom_field_value_type",
    "evaluate",
    "evaluate_with_reason",
    "role_key_of_path",
    "validate_condition",
    "validate_custom_field_literal",
    "validate_path",
]
