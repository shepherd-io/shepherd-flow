"""0.7.1 · #260 M5 · 自定义字段的**列表过滤 / 排序 / 游标 scope**。

真源：``docs/design/custom-fields.md`` §4.1（操作符闭集）/ §4.2（列表过滤）/
§4.3（排序）/ §4.4（游标 scope）/ §6.3–§6.4（可用性与可见性）/ §12（侧信道）。

本模块是列表读面（Issue 列表）消费自定义字段的**单一入口**：

- 过滤参数解析：``field.<key>``（等值）与后缀操作符 ``.ne`` / ``.in`` /
  ``.contains`` / ``.exists`` / ``.gt`` / ``.gte`` / ``.lt`` / ``.lte``；
  多条之间 **AND**。
- 操作符闭集**复用** :data:`shepherd.flow.automation_condition.CUSTOM_FIELD_OPERATORS`
  （与 0.7 条件 DSL 同词表，不造第二套比较语义）；值规范化**复用**
  :func:`shepherd.flow.custom_fields.canonical_filter_value`（与写入侧同一编码函数）。
- 可用性判据**复用** :func:`shepherd.flow.field_values.usable_field`：先判可见性
  （``visibility=managers`` 对非管理者按 ``unknown_field`` / 不存在），再判已归档 /
  ``applies_to`` 错配 / 项目未选（统一 400 ``field_not_selected_in_project``）。
  不可见与不存在对外响应一致 —— 过滤 / 排序 / ``exists`` 都不得泄漏存在性。
- SQL 走 ``LEFT JOIN field_values`` + 类型化列（``value_num`` / ``value_text``），
  ``multi_enum`` 走 JSON1 ``json_each(value_json)``（不预建第二套真源）；缺失值语义与
  条件 DSL 一致（``ne`` 对缺失为 false；不存在只能 ``exists=false`` 表达）。
- 排序只接受 ``integer`` / ``number`` / ``date`` / ``datetime``，单排序键，
  缺失值 ``NULLS LAST``，次键固定 ``id``。
- 游标 scope 指纹（规范化过滤指纹 / 排序指纹）也是这里算的（§4.4）：任何过滤 / 排序
  变化都让旧 cursor 失效（不串页）。

本模块**只做解析 / 校验 / SQL 片段生成**：不执行查询、不写库、不 import
``shepherd.api``（错误用 :class:`FieldQueryError` 带稳定 ``code`` / ``details``，
接口层映射成 :class:`shepherd.api.errors.ApiError`）。

Design: docs/design/custom-fields.md
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import sqlite3
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from shepherd.flow import automation_condition as condition_dsl
from shepherd.flow import custom_fields as cf
from shepherd.flow import field_values as field_value_store

# ── 参数语法 ────────────────────────────────────────────────────────────────

#: 过滤参数前缀：``field.<key>`` / ``field.<key>.<op>``。
FILTER_PREFIX = "field."
#: 排序参数名：``sort=field.<key>`` / ``sort=-field.<key>``。
SORT_PARAM = "sort"

#: 允许的值类型 → 索引列（§3.2：``value_num`` 数值 / 时间，``value_text`` 文本族）。
_NUMERIC_TYPES: tuple[str, ...] = ("integer", "number", "bool", "date", "datetime")
_TEXT_TYPES: tuple[str, ...] = ("string", "text", "enum", "url", "user")
_STRING_SUBSTRING_TYPES: tuple[str, ...] = ("string", "text", "url")

#: 可排序的 ``value_type``（§4.3：单排序键，仅数值 / 日期 / 时间）。
SORTABLE_TYPES: tuple[str, ...] = ("integer", "number", "date", "datetime")

#: 操作符集合：复用条件 DSL 闭集（同词表，不造第二套）。
OPERATORS: tuple[str, ...] = condition_dsl.OPERATORS
OP_EQ = condition_dsl.OP_EQ
OP_NE = condition_dsl.OP_NE
OP_IN = condition_dsl.OP_IN
OP_CONTAINS = condition_dsl.OP_CONTAINS
OP_EXISTS = condition_dsl.OP_EXISTS
_COMPARE_SYMBOLS: dict[str, str] = {
    condition_dsl.OP_GT: ">",
    condition_dsl.OP_GTE: ">=",
    condition_dsl.OP_LT: "<",
    condition_dsl.OP_LTE: "<=",
}

#: 上限：单次列表查询的字段过滤条件数 / 单个 ``in``（或 ``multi_enum contains``）的项数。
MAX_FIELD_FILTERS = 32
MAX_FILTER_LIST_ITEMS = 50

# ── 稳定原因串（进 ``details.reason``；契约登记）────────────────────────────

REASON_UNKNOWN_OPERATOR = "unknown_field_operator"
REASON_INVALID_FIELD_KEY = "invalid_field_key"
REASON_REPEATED_PARAMETER = "repeated_parameter"
REASON_OPERATOR_NOT_ALLOWED = "custom_field_operator_not_allowed"
REASON_INVALID_SORT = "invalid_sort"
REASON_COMPOSITE_SORT = "composite_sort_not_supported"
REASON_TYPE_NOT_SORTABLE = "field_type_not_sortable"
REASON_TOO_MANY_FILTERS = "too_many_field_filters"
REASON_TOO_MANY_VALUES = "too_many_field_filter_values"
REASON_EMPTY_VALUE = "field_filter_value_empty"
REASON_FIELD_ARCHIVED = "field_archived"

#: 错误码（与 ``shepherd.api.errors`` / ``custom_fields`` 同串）。
CODE_INVALID_ARGUMENT = "invalid_argument"
CODE_UNKNOWN_FIELD = cf.UNKNOWN_FIELD
CODE_FIELD_NOT_SELECTED_IN_PROJECT = cf.FIELD_NOT_SELECTED_IN_PROJECT
CODE_FIELD_TYPE_MISMATCH = cf.FIELD_TYPE_MISMATCH
CODE_FIELD_VALUE_NOT_ALLOWED = cf.FIELD_VALUE_NOT_ALLOWED
CODE_INVALID_FIELD_DEFINITION = cf.INVALID_FIELD_DEFINITION

_SORT_RE = re.compile(r"^(?P<prefix>-?)field\.(?P<key>[^,]+)$")
_INT_RE = re.compile(r"^[+-]?[0-9]+$")


class FieldQueryError(ValueError):
    """列表字段过滤 / 排序的稳定机读错误（接口层映射 400 ``code`` + ``details``）。

    ``details`` 恒带 ``reason``；按错误面另带 ``param`` / ``field_key`` /
    ``value_type`` / ``op`` / ``allowed_ops`` 等定位信息。
    """

    def __init__(self, code: str, message: str, **details: Any) -> None:
        super().__init__(message or code)
        self.code = code
        self.message = message or code
        self.details = {k: v for k, v in details.items() if v is not None}


# ── 规范化结构 ──────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class FieldCondition:
    """一个规范化后的过滤条件（AND 的一项）。

    ``value`` 是**已规范化**的类型化值（与 ``field_values`` 索引列同型）：

    - ``eq`` / ``ne`` / ``in`` / ``gt`` / ``gte`` / ``lt`` / ``lte``：索引列值
      （数值 / 时间毫秒 / ``value_text`` 原串；``in`` 是列表）；
    - ``exists``：布尔；
    - ``contains``：字符串族为子串；``multi_enum`` 为选项 label 列表（全部包含）。
    """

    field_key: str
    field_id: str
    value_type: str
    op: str
    value: Any
    param: str = ""

    def fingerprint(self) -> str:
        """规范化指纹片段（参数顺序无关；值已是规范化后的索引值）。"""
        return json.dumps(
            {"key": self.field_key, "op": self.op, "value": self.value},
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )


@dataclass(frozen=True)
class FieldSort:
    """排序键（单键）：``sort=field.<key>``（升序）/ ``sort=-field.<key>``（降序）。"""

    field_key: str
    field_id: str
    value_type: str
    descending: bool
    column: str = "value_num"

    def fingerprint(self) -> str:
        return f"{self.field_key}:{self.column}:{'desc' if self.descending else 'asc'}"


@dataclass(frozen=True)
class FieldQueryPlan:
    """一次列表查询的字段面计划（SQL 片段 + 游标指纹）。

    - ``joins`` / ``where``：``(sql, params)`` 序列；JOIN 片段要拼在 FROM 主表之后，
      WHERE 片段以 ``AND (<sql>)`` 拼进既有 WHERE。**参数顺序**：先全部 ``join_params``，
      再原本的 WHERE 参数（项目 / 成员 / 既有过滤），再 ``where_params``，最后 keyset。
    """

    conditions: tuple[FieldCondition, ...]
    sort: FieldSort | None
    joins: tuple[tuple[str, tuple[Any, ...]], ...]
    where: tuple[tuple[str, tuple[Any, ...]], ...]
    select_columns: tuple[str, ...]
    order_by: str
    filter_fingerprint: str
    sort_fingerprint: str
    entity_alias: str = "s"
    sort_alias: str = ""

    @property
    def active(self) -> bool:
        """是否带自定义字段过滤或排序（否 ⇒ 既有 SQL / 游标 scope 一字不改）。"""
        return bool(self.conditions or self.sort)

    @property
    def join_params(self) -> tuple[Any, ...]:
        out: list[Any] = []
        for _sql, params in self.joins:
            out.extend(params)
        return tuple(out)

    @property
    def where_params(self) -> tuple[Any, ...]:
        out: list[Any] = []
        for _sql, params in self.where:
            out.extend(params)
        return tuple(out)


# ── 错误工厂 ────────────────────────────────────────────────────────────────


def _invalid(reason: str, message: str, **details: Any) -> FieldQueryError:
    return FieldQueryError(CODE_INVALID_ARGUMENT, message, reason=reason, **details)


def _unusable(code: str, reason: str, message: str, **details: Any) -> FieldQueryError:
    return FieldQueryError(code, message, reason=reason, **details)


# ── 参数语法解析 ────────────────────────────────────────────────────────────


def _split_filter_param(param: str) -> tuple[str, str]:
    """``field.<key>[.<op>]`` → ``(key, op)``；未知后缀 / 非法 key 一律稳定 400。

    不吞未知后缀：``field.x.like`` 直接拒（不静默当等值）；key 形态与写入侧同源
    （:func:`custom_fields.is_valid_field_key`）。
    """
    raw = param[len(FILTER_PREFIX) :] if param.startswith(FILTER_PREFIX) else param
    key_part, op = raw, OP_EQ
    if "." in raw:
        key_part, _sep, suffix = raw.rpartition(".")
        if suffix not in OPERATORS:
            raise _invalid(
                REASON_UNKNOWN_OPERATOR,
                f"{param}: 未知的字段过滤操作符 {suffix!r}（允许：{', '.join(OPERATORS)}）",
                param=param,
                op=suffix,
                allowed_ops=list(OPERATORS),
            )
        op = suffix
    if not cf.is_valid_field_key(key_part):
        raise _invalid(
            REASON_INVALID_FIELD_KEY,
            f"{param}: 字段 key 形态非法（要求 ^[a-z][a-z0-9_]{{1,39}}$）",
            param=param,
            field_key=key_part,
        )
    return key_part, op


def _resolve_usable(
    conn: sqlite3.Connection | None,
    *,
    project_id: str,
    entity_type: str,
    project_role: str,
    key: str,
    param: str,
) -> sqlite3.Row:
    """字段在「项目 + 落点实体 + 调用者」这一面能不能用于过滤 / 排序。

    判据与值写面**同源**（:func:`field_values.usable_field`）：不可见 / 不存在 ⇒
    400 ``unknown_field``（同码，无侧信道）；可见但归档 / ``applies_to`` 错配 /
    项目未选 ⇒ 400 ``field_not_selected_in_project`` + ``details.reason``。
    """
    row, reason = field_value_store.usable_field(
        conn,
        project_id=project_id,
        entity_type=entity_type,
        project_role=project_role,
        key=key,
    )
    if row is not None:
        return row
    if reason == "unknown_field":
        raise _unusable(
            CODE_UNKNOWN_FIELD,
            "unknown_field",
            f"{param}: 自定义字段不存在或对调用者不可见",
            field_key=key,
            param=param,
        )
    raise _unusable(
        CODE_FIELD_NOT_SELECTED_IN_PROJECT,
        reason,
        f"{param}: 自定义字段在项目 {project_id} 的 {entity_type} 列表上不可用（{reason}）",
        field_key=key,
        param=param,
    )


def _require_allowed_op(
    value_type: str, op: str, *, key: str, param: str
) -> None:
    """操作符必须在该 ``value_type`` 的闭集内（复用条件 DSL 词表）。"""
    allowed = condition_dsl.CUSTOM_FIELD_OPERATORS.get(value_type)
    if allowed is None or op in allowed:
        if allowed is not None:
            return
        raise _invalid(
            REASON_OPERATOR_NOT_ALLOWED,
            f"{param}: 字段 {key!r} 的 value_type {value_type!r} 不在闭集内",
            param=param,
            field_key=key,
            op=op,
            value_type=value_type,
        )
    raise _invalid(
        REASON_OPERATOR_NOT_ALLOWED,
        f"{param}: 字段 {key!r}（{value_type}）不接受操作符 {op!r}"
        f"（允许：{', '.join(sorted(allowed))}）",
        param=param,
        field_key=key,
        op=op,
        value_type=value_type,
        allowed_ops=sorted(allowed),
    )


# ── 值解析（查询串 → 类型化字面量 → 规范化索引值）────────────────────────


def _type_mismatch(field_key: str, value_type: str, param: str, message: str) -> FieldQueryError:
    return FieldQueryError(
        CODE_FIELD_TYPE_MISMATCH,
        message,
        reason=CODE_FIELD_TYPE_MISMATCH,
        field_key=field_key,
        value_type=value_type,
        param=param,
    )


def _parse_scalar(
    field_key: str, value_type: str, raw: str, *, param: str
) -> Any:
    """查询串里的单个原始值 → 该 ``value_type`` 的字面量（严格，不做隐式转换）。"""
    if value_type in _TEXT_TYPES:
        return raw
    if value_type == "integer":
        text = raw.strip()
        if not _INT_RE.match(text):
            raise _type_mismatch(
                field_key, value_type, param, f"{param}: integer 只接受整数字符串（收到 {raw!r}）"
            )
        return int(text)
    if value_type == "number":
        text = raw.strip()
        try:
            num = float(text)
        except ValueError as exc:
            raise _type_mismatch(
                field_key, value_type, param, f"{param}: number 只接受数字（收到 {raw!r}）"
            ) from exc
        if not math.isfinite(num):
            raise FieldQueryError(
                CODE_FIELD_VALUE_NOT_ALLOWED,
                f"{param}: number 必须是有限数（不收 NaN / Infinity）",
                reason=CODE_FIELD_VALUE_NOT_ALLOWED,
                field_key=field_key,
                value_type=value_type,
                param=param,
            )
        return num
    if value_type == "bool":
        text = raw.strip()
        if text == "true":
            return True
        if text == "false":
            return False
        raise _type_mismatch(
            field_key, value_type, param, f"{param}: bool 只接受 true / false（收到 {raw!r}）"
        )
    if value_type in ("date", "datetime"):
        return raw.strip()
    return raw


def _canonical_value(
    field_def: sqlite3.Row,
    field_key: str,
    value_type: str,
    literal: Any,
    *,
    param: str,
    op: str,
) -> Any:
    """字面量 → 索引列值（与写入侧同一编码函数 ``canonical_filter_value``）。"""
    try:
        return cf.canonical_filter_value(field_def, literal)
    except cf.CustomFieldError as exc:
        raise FieldQueryError(
            exc.code,
            str(exc),
            reason=exc.code,
            field_key=field_key,
            value_type=value_type,
            param=param,
            op=op,
        ) from exc


def _split_list(values: Sequence[str]) -> list[str]:
    """``in`` / ``multi_enum contains`` 的列表值：逗号分隔**或**重复参数，两者可混写。"""
    items: list[str] = []
    for value in values:
        items.extend(str(value).split(","))
    return items


def _check_list_size(items: list[str], *, key: str, param: str) -> None:
    if len(items) > MAX_FILTER_LIST_ITEMS:
        raise _invalid(
            REASON_TOO_MANY_VALUES,
            f"{param}: 列表值最多 {MAX_FILTER_LIST_ITEMS} 项（收到 {len(items)} 项）",
            param=param,
            field_key=key,
            max_items=MAX_FILTER_LIST_ITEMS,
            count=len(items),
        )


def _exists_value(raw: str, *, key: str, param: str) -> bool:
    text = raw.strip()
    if text == "true":
        return True
    if text == "false":
        return False
    raise _type_mismatch(key, "exists", param, f"{param}: exists 只接受 true / false（收到 {raw!r}）")


def _parse_condition(
    field_def: sqlite3.Row, *, key: str, value_type: str, op: str, param: str, values: Sequence[str]
) -> FieldCondition:
    """把一个参数（可能重复出现）解析成规范化条件。"""
    items = [str(item) for item in values]
    if not items:
        items = [""]

    if op == OP_EXISTS:
        if len(items) > 1:
            raise _invalid(
                REASON_REPEATED_PARAMETER,
                f"{param}: exists 不接受重复参数",
                param=param,
                field_key=key,
            )
        value = _exists_value(items[0], key=key, param=param)
        return FieldCondition(key, str(field_def["field_id"]), value_type, op, value, param)

    if op == OP_IN:
        raw_items = _split_list(items)
        if not raw_items:
            raise _invalid(
                REASON_EMPTY_VALUE,
                f"{param}: in 需要至少一个值",
                param=param,
                field_key=key,
            )
        _check_list_size(raw_items, key=key, param=param)
        canonical: list[Any] = []
        for index, raw in enumerate(raw_items):
            if raw == "" and value_type in _TEXT_TYPES:
                raise _invalid(
                    REASON_EMPTY_VALUE,
                    f"{param}: in 的第 {index} 项为空",
                    param=param,
                    field_key=key,
                )
            literal = _parse_scalar(key, value_type, raw, param=param)
            canonical.append(
                _canonical_value(field_def, key, value_type, literal, param=param, op=op)
            )
        return FieldCondition(key, str(field_def["field_id"]), value_type, op, canonical, param)

    if op == OP_CONTAINS and value_type == "multi_enum":
        raw_items = _split_list(items)
        if not raw_items:
            raise _invalid(
                REASON_EMPTY_VALUE,
                f"{param}: contains 需要至少一个选项",
                param=param,
                field_key=key,
            )
        _check_list_size(raw_items, key=key, param=param)
        labels: list[str] = []
        for raw in raw_items:
            if raw == "":
                raise _invalid(
                    REASON_EMPTY_VALUE,
                    f"{param}: contains 含空选项",
                    param=param,
                    field_key=key,
                )
            # 每个选项按 label 走同一编码入口（枚举外 / 空串被拒）；比对值仍是 label 本身
            _canonical_value(field_def, key, value_type, [raw], param=param, op=op)
            if raw not in labels:
                labels.append(raw)
        return FieldCondition(key, str(field_def["field_id"]), value_type, op, labels, param)

    # 其余操作符：单值
    if len(items) > 1:
        raise _invalid(
            REASON_REPEATED_PARAMETER,
            f"{param}: {op} 不接受重复参数（列表用 .in= 或 .contains=）",
            param=param,
            field_key=key,
        )
    raw = items[0]
    if value_type in _STRING_SUBSTRING_TYPES and op == OP_CONTAINS:
        # 子串断言：不要求子串本身是合法字段值（可短于 min_length），也不做类型转换
        return FieldCondition(
            key, str(field_def["field_id"]), value_type, op, raw, param
        )
    literal = _parse_scalar(key, value_type, raw, param=param)
    canonical = _canonical_value(field_def, key, value_type, literal, param=param, op=op)
    return FieldCondition(key, str(field_def["field_id"]), value_type, op, canonical, param)


def parse_filters(
    conn: sqlite3.Connection | None,
    *,
    project_id: str,
    entity_type: str,
    project_role: str,
    query: Mapping[str, Sequence[str]],
) -> tuple[FieldCondition, ...]:
    """解析列表 query 里的全部 ``field.*`` 参数（AND）。无该前缀 ⇒ 空元组。"""
    params = [name for name in query if str(name).startswith(FILTER_PREFIX)]
    if not params:
        return ()
    if len(params) > MAX_FIELD_FILTERS:
        raise _invalid(
            REASON_TOO_MANY_FILTERS,
            f"字段过滤条件最多 {MAX_FIELD_FILTERS} 条（收到 {len(params)} 条）",
            max_filters=MAX_FIELD_FILTERS,
            count=len(params),
        )
    conditions: list[FieldCondition] = []
    for param in params:
        key, op = _split_filter_param(param)
        field_def = _resolve_usable(
            conn,
            project_id=project_id,
            entity_type=entity_type,
            project_role=project_role,
            key=key,
            param=param,
        )
        value_type = str(field_def["value_type"] or "")
        _require_allowed_op(value_type, op, key=key, param=param)
        conditions.append(
            _parse_condition(
                field_def,
                key=key,
                value_type=value_type,
                op=op,
                param=param,
                values=query.get(param) or (),
            )
        )
    return tuple(conditions)


def parse_sort(
    conn: sqlite3.Connection | None,
    *,
    project_id: str,
    entity_type: str,
    project_role: str,
    raw_sort: str | None,
) -> FieldSort | None:
    """解析 ``sort=field.<key>`` / ``sort=-field.<key>``（单排序键）。

    - 空 ⇒ ``None``（不排序，走既有顺序）；
    - 逗号 / 重复 ``sort`` 参数 ⇒ 400 ``invalid_argument``（``composite_sort_not_supported``
      / ``repeated_parameter``）；
    - 形态不是 ``±field.<key>`` ⇒ 400 ``invalid_argument``（``invalid_sort``）；
    - 不可排序类型 ⇒ 400 ``invalid_argument``（``field_type_not_sortable``）；
    - 字段不存在 / 不可见 ⇒ 400 ``unknown_field``；可见但未选 / 归档 / 错配 ⇒
      400 ``field_not_selected_in_project``（与过滤同口径）。
    """
    text = str(raw_sort or "").strip()
    if not text:
        return None
    if "," in text:
        raise _invalid(
            REASON_COMPOSITE_SORT,
            "sort 只支持单排序键（不支持复合排序）",
            param=SORT_PARAM,
            sort=text,
        )
    match = _SORT_RE.match(text)
    if match is None:
        raise _invalid(
            REASON_INVALID_SORT,
            f"sort 形态非法：{text!r}（要求 field.<key> 或 -field.<key>）",
            param=SORT_PARAM,
            sort=text,
        )
    key = match.group("key")
    if not cf.is_valid_field_key(key):
        raise _invalid(
            REASON_INVALID_FIELD_KEY,
            f"sort: 字段 key 形态非法（要求 ^[a-z][a-z0-9_]{{1,39}}$）",
            param=SORT_PARAM,
            field_key=key,
        )
    field_def = _resolve_usable(
        conn,
        project_id=project_id,
        entity_type=entity_type,
        project_role=project_role,
        key=key,
        param=SORT_PARAM,
    )
    value_type = str(field_def["value_type"] or "")
    if value_type not in SORTABLE_TYPES:
        raise _invalid(
            REASON_TYPE_NOT_SORTABLE,
            f"sort: 字段 {key!r}（{value_type}）不可排序（仅 {', '.join(SORTABLE_TYPES)}）",
            param=SORT_PARAM,
            field_key=key,
            value_type=value_type,
            allowed_types=list(SORTABLE_TYPES),
        )
    return FieldSort(
        field_key=key,
        field_id=str(field_def["field_id"]),
        value_type=value_type,
        descending=match.group("prefix") == "-",
        column=_index_column(value_type),
    )


def parse_sort_param(raw_values: Sequence[str] | None) -> str | None:
    """``sort`` 参数取值：重复参数 ⇒ 400 ``invalid_argument``（多排序键不支持）。"""
    values = [str(item) for item in (raw_values or ())]
    if not values:
        return None
    if len(values) > 1:
        raise _invalid(
            REASON_REPEATED_PARAMETER,
            "sort 只接受一个排序键（多个 sort 参数不支持）",
            param=SORT_PARAM,
        )
    return values[0]


# ── SQL 片段 ────────────────────────────────────────────────────────────────


def _index_column(value_type: str) -> str:
    """类型 → 类型化索引列（§3.2）；未知类型缺省 ``value_text``（写入侧已保证闭集）。"""
    if value_type in _NUMERIC_TYPES:
        return "value_num"
    return "value_text"


def _condition_sql(cond: FieldCondition, alias: str) -> tuple[str, tuple[Any, ...]]:
    """一个条件的 WHERE 片段（`LEFT JOIN` 出来的 ``alias`` 上的谓词）。"""
    if cond.op == OP_EXISTS:
        if cond.value:
            return f"{alias}.entity_id IS NOT NULL", ()
        return f"{alias}.entity_id IS NULL", ()
    column = f"{alias}.{_index_column(cond.value_type)}"
    if cond.op == OP_EQ:
        return f"{column} = ?", (cond.value,)
    if cond.op == OP_NE:
        # 缺失值不满足任何正向断言：没有行（NULL）时 ne 为 false（§4.1）
        return f"{column} IS NOT NULL AND {column} <> ?", (cond.value,)
    if cond.op == OP_IN:
        marks = ", ".join("?" for _ in cond.value)
        return f"{column} IN ({marks})", tuple(cond.value)
    if cond.op in _COMPARE_SYMBOLS:
        return f"{column} {_COMPARE_SYMBOLS[cond.op]} ?", (cond.value,)
    if cond.op == OP_CONTAINS:
        if cond.value_type == "multi_enum":
            parts: list[str] = []
            params: list[Any] = []
            for item in cond.value:
                parts.append(
                    f"EXISTS (SELECT 1 FROM json_each("
                    f"CASE WHEN json_valid({alias}.value_json) THEN {alias}.value_json"
                    f" ELSE '[]' END) je WHERE je.value = ?)"
                )
                params.append(item)
            return " AND ".join(parts), tuple(params)
        return f"instr({alias}.value_text, ?) > 0", (cond.value,)
    # 不可达：操作符闭集已校验
    raise _invalid(
        REASON_UNKNOWN_OPERATOR, f"不支持的操作符：{cond.op}", op=cond.op, field_key=cond.field_key
    )


def filter_fingerprint(conditions: Sequence[FieldCondition]) -> str:
    """规范化过滤指纹（参数顺序无关；空 ⇒ 空串）。"""
    if not conditions:
        return ""
    parts = sorted(cond.fingerprint() for cond in conditions)
    digest = hashlib.sha256("\n".join(parts).encode("utf-8")).hexdigest()
    return digest[:24]


def build_plan(
    conn: sqlite3.Connection | None,
    *,
    project_id: str,
    entity_type: str,
    project_role: str,
    query: Mapping[str, Sequence[str]] | None = None,
    entity_alias: str = "s",
) -> FieldQueryPlan:
    """解析 query 里的字段过滤 / 排序并生成 SQL 片段（不执行查询）。

    ``query`` 是解析后的 query 字典（``{name: [values...]}``）；只消费
    ``field.*`` 与 ``sort``，其它参数由调用方处理。
    """
    raw_query: Mapping[str, Sequence[str]] = query or {}
    conditions = parse_filters(
        conn,
        project_id=project_id,
        entity_type=entity_type,
        project_role=project_role,
        query=raw_query,
    )
    sort = parse_sort(
        conn,
        project_id=project_id,
        entity_type=entity_type,
        project_role=project_role,
        raw_sort=parse_sort_param(raw_query.get(SORT_PARAM)),
    )
    joins: list[tuple[str, tuple[Any, ...]]] = []
    where: list[tuple[str, tuple[Any, ...]]] = []
    select_columns: list[str] = []
    order_by = ""
    sort_alias = ""

    for index, cond in enumerate(conditions):
        alias = f"cf_f{index}"
        joins.append(
            (
                f"LEFT JOIN field_values {alias}"
                f" ON {alias}.entity_type = ? AND {alias}.entity_id = {entity_alias}.id"
                f" AND {alias}.field_id = ?",
                (entity_type, cond.field_id),
            )
        )
        sql, params = _condition_sql(cond, alias)
        where.append((sql, params))

    if sort is not None:
        sort_alias = "cf_s"
        joins.append(
            (
                f"LEFT JOIN field_values {sort_alias}"
                f" ON {sort_alias}.entity_type = ? AND {sort_alias}.entity_id = {entity_alias}.id"
                f" AND {sort_alias}.field_id = ?",
                (entity_type, sort.field_id),
            )
        )
        column = f"{sort_alias}.{sort.column}"
        select_columns.append(f"{column} AS __cf_sort_value")
        direction = "DESC" if sort.descending else "ASC"
        # 缺失值统一排最后（NULLS LAST）；次键固定 id（升序）
        order_by = (
            f"({column} IS NULL) ASC, {column} {direction}, {entity_alias}.id ASC"
        )

    return FieldQueryPlan(
        conditions=conditions,
        sort=sort,
        joins=tuple(joins),
        where=tuple(where),
        select_columns=tuple(select_columns),
        order_by=order_by,
        filter_fingerprint=filter_fingerprint(conditions),
        sort_fingerprint=sort.fingerprint() if sort is not None else "",
        entity_alias=entity_alias,
        sort_alias=sort_alias,
    )


def sort_keyset_sql(
    sort: FieldSort,
    after: Sequence[Any],
    *,
    sort_alias: str = "cf_s",
    entity_alias: str = "s",
) -> tuple[str, tuple[Any, ...]]:
    """字段排序的 keyset 谓词：游标存 ``(has_value, sort_value, id)``（§4.4）。

    ``after`` 是上一页最后一行的游标键：``[present(0/1), value|None, id]``。
    排序口径：有值行先（``present=1``），按 ``sort_value`` 升 / 降，同值按 ``id`` 升序；
    缺值行统一在尾部（``present=0``），同样按 ``id`` 升序。

    - 游标落在有值段（``present=1``）：下一页 = 同段更靠后的行 **或** 整段缺值行；
    - 游标落在缺值段（``present=0``）：下一页 = 缺值段里 ``id`` 更大的行。
    """
    column = f"{sort_alias}.{sort.column}"
    tail_id = str(after[2] if len(after) > 2 else "")
    present = int(after[0] or 0) if after else 0
    if not present:
        return f"({column} IS NULL AND {entity_alias}.id > ?)", (tail_id,)
    value = after[1]
    compare = "<" if sort.descending else ">"
    sql = (
        f"(({column} IS NOT NULL AND ({column} {compare} ?"
        f" OR ({column} = ? AND {entity_alias}.id > ?)))"
        f" OR {column} IS NULL)"
    )
    return sql, (value, value, tail_id)


def sort_key_of_row(row: sqlite3.Row, *, sort: FieldSort | None) -> tuple[Any, ...]:
    """行 → 下一页游标键（字段排序是 ``(present, value, id)``）。"""
    if sort is None:
        return (row["updated_at"], row["id"])
    value = row["__cf_sort_value"] if "__cf_sort_value" in row.keys() else None
    return (0 if value is None else 1, value, str(row["id"] or ""))


__all__ = [
    "CODE_FIELD_NOT_SELECTED_IN_PROJECT",
    "CODE_FIELD_TYPE_MISMATCH",
    "CODE_FIELD_VALUE_NOT_ALLOWED",
    "CODE_INVALID_ARGUMENT",
    "CODE_UNKNOWN_FIELD",
    "FILTER_PREFIX",
    "MAX_FIELD_FILTERS",
    "MAX_FILTER_LIST_ITEMS",
    "OPERATORS",
    "REASON_COMPOSITE_SORT",
    "REASON_EMPTY_VALUE",
    "REASON_FIELD_ARCHIVED",
    "REASON_INVALID_FIELD_KEY",
    "REASON_INVALID_SORT",
    "REASON_OPERATOR_NOT_ALLOWED",
    "REASON_REPEATED_PARAMETER",
    "REASON_TOO_MANY_FILTERS",
    "REASON_TOO_MANY_VALUES",
    "REASON_TYPE_NOT_SORTABLE",
    "REASON_UNKNOWN_OPERATOR",
    "SORTABLE_TYPES",
    "SORT_PARAM",
    "FieldCondition",
    "FieldQueryError",
    "FieldQueryPlan",
    "FieldSort",
    "build_plan",
    "filter_fingerprint",
    "parse_filters",
    "parse_sort",
    "parse_sort_param",
    "sort_key_of_row",
    "sort_keyset_sql",
]
