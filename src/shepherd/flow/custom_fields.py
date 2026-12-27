"""自定义字段（custom fields）· 类型 / 编码 / 校验核心（0.7.1 · #260 M1）.

单一入口 :func:`validate_and_encode` 把「字段定义 + 原始值」编码成数据库落盘三元组
``(value_json, value_num, value_text)``；:func:`decode` 把 ``value_json`` 读回
python 值（只校验形状，不重跑约束）；:func:`canonical_filter_value` 把过滤输入
规范化成**类型化索引值**（与写入侧同一编码函数，避免过滤 / 排序与落盘两套口径）。

11 种值类型（``field_defs.value_type`` 闭集）::

    string | text | integer | number | bool | date | datetime | enum | multi_enum | user | url

编码 / 类型化索引口径（docs/design/custom-fields.md §3.1 / §3.2，已钉死）：

- ``value_json`` 是**稳定编码真源**（字符串 JSON 字符串、数字 JSON 数值、数组规范
  JSON 无空白且保持输入顺序）。
- ``value_num``：``integer`` / ``number`` → 数值；``bool`` → 0/1；``date`` →
  **该日 UTC 00:00 的 epoch 毫秒**；``datetime`` → **UTC epoch 毫秒**（毫秒精度，
  亚毫秒截断）。两者一律毫秒整数，不存 ISO 串、不取整数日序。
- ``value_text``：``string`` / ``text`` / ``enum`` / ``url`` / ``user`` → 原串；
  ``multi_enum`` → 与 ``value_json`` 相同的规范 JSON 串（去重、保持输入顺序）。
- ``enum`` / ``multi_enum`` 的 ``enum_json`` 是**选项对象数组**
  ``[{"id", "label", "disabled", "order"}, ...]``（:func:`resolve_enum_options` 唯一解析入口）；
  值仍按 ``label`` 存 / 比（本版不做 option id 化）。``disabled=true`` 的选项**不再接受
  新写入**（``field_value_not_allowed``），**存量值仍可读 / decode / 过滤**
  （:func:`canonical_filter_value` 走 ``include_disabled=True``）。
- 空值 = 清除（不存 ``null`` 行）；本模块只做「有值」的编码 / 解码，不碰数据库。

本模块**不做** API / 权限 / 选择读写命令（M2 / M3 / M6）；错误码常量与
:class:`CustomFieldError` 的异常形态先在这里定死，M2 / M6 再映射 HTTP 状态码。

Design: docs/design/custom-fields.md
"""

from __future__ import annotations

import json
import math
import re
import secrets
from collections.abc import Mapping
from datetime import UTC, datetime
from datetime import date as _date
from typing import Any
from urllib.parse import urlsplit

# ── 闭集常量 ──────────────────────────────────────────────────────────────

#: ``field_defs.value_type`` 十一值闭集 · Closed set of value types.
VALUE_TYPES: tuple[str, ...] = (
    "string",
    "text",
    "integer",
    "number",
    "bool",
    "date",
    "datetime",
    "enum",
    "multi_enum",
    "user",
    "url",
)

#: ``field_defs.applies_to`` 四值闭集（``both`` = Issue + Task；``identity`` 仅 #442）。
APPLIES_TO_VALUES: tuple[str, ...] = ("issue", "task", "both", "identity")

#: ``field_defs.required_at`` 五值闭集（绑定迁移 effect，不绑定内置状态名）。
REQUIRED_AT_VALUES: tuple[str, ...] = ("none", "create", "start", "resolve", "confirm")

#: ``field_defs.visibility`` 三值闭集（``public`` 仅 identity 字段可用）。
VISIBILITY_VALUES: tuple[str, ...] = ("project", "managers", "public")

#: ``field_values.entity_type`` 三值闭集（值层 + 事件层；事件层另有 ``field`` = 定义事件）。
ENTITY_TYPES: tuple[str, ...] = ("issue", "task", "identity")

#: ``field_values.source`` / ``field_events.source`` 四值闭集。
FIELD_SOURCES: tuple[str, ...] = ("manual", "automation", "api", "idp-sync")
DEFAULT_SOURCE = "manual"

#: 按实体类型可用的 ``source``（§3.4：issue/task 不接受 ``idp-sync``；
#: identity 不接受 ``automation``）。
ENTITY_SOURCE_ALLOWED: dict[str, tuple[str, ...]] = {
    "issue": ("manual", "automation", "api"),
    "task": ("manual", "automation", "api"),
    "identity": ("manual", "idp-sync", "api"),
}

#: ``field_defs.key`` 形态：小写字母开头，小写字母 / 数字 / 下划线，2~40 字符。
FIELD_KEY_RE = re.compile(r"^[a-z][a-z0-9_]{1,39}$")

#: ``field_defs.editable_roles_json`` 缺省值（项目成员角色；identity 忽略）。
DEFAULT_EDITABLE_ROLES: tuple[str, ...] = ("owner", "maintainer", "developer")
DEFAULT_EDITABLE_ROLES_JSON = json.dumps(list(DEFAULT_EDITABLE_ROLES), separators=(",", ":"))

#: 文本类默认最大长度（可被 ``validation_json.max_length`` 覆盖）。
DEFAULT_MAX_LENGTH: dict[str, int] = {"string": 500, "text": 20000, "url": 2000}
#: ``user`` uid 的硬上限（无 ``max_length`` 覆盖项）。
USER_MAX_LENGTH = 200

# ── 稳定错误码（机读；M2 / M6 映射 HTTP）──────────────────────────────────

FIELD_TYPE_MISMATCH = "field_type_mismatch"
FIELD_VALUE_NOT_ALLOWED = "field_value_not_allowed"
FIELD_REQUIRED = "field_required"
FIELD_READONLY = "field_readonly"
FIELD_KEY_IMMUTABLE = "field_key_immutable"
FIELD_TYPE_LOCKED = "field_type_locked"
FIELD_ENTITIES_IN_USE = "field_entities_in_use"
FIELD_IN_USE = "field_in_use"
FIELD_NOT_SELECTED_IN_PROJECT = "field_not_selected_in_project"
FIELD_NOT_PROJECT_SELECTABLE = "field_not_project_selectable"
UNKNOWN_FIELD = "unknown_field"
ATTRIBUTE_SOURCE_CONFLICT = "attribute_source_conflict"
#: #442 · identity 属性 ``source`` 覆盖优先级（数值越大越权威；§9.4）：
#: ``idp-sync(3) > manual(2) > api(1)``。低源写高源 ⇒ 409 ``attribute_source_conflict``。
ATTRIBUTE_SOURCE_PRIORITY: dict[str, int] = {"idp-sync": 3, "manual": 2, "api": 1}
AUTOMATION_REFERENCE_CONFLICT = "automation_reference_conflict"
INVALID_CUSTOM_FIELD_CONFIG = "invalid_custom_field_config"

#: 定义本身坏掉（未知类型 / 坏 JSON 配置）：不是值的问题，是配置 bug。
INVALID_FIELD_DEFINITION = "invalid_field_definition"
#: 活跃字段 ``label`` 全局唯一冲突（库级部分唯一索引
#: ``idx_field_defs_label_active``；M1 只定义常量 + 迁移，M2 API 映射 409）。
FIELD_LABEL_CONFLICT = "field_label_conflict"
#: 枚举选项被已有值引用（删除或改名）⇒ 409 ``field_option_in_use``（M2 · §2.1 / §6.1）。
FIELD_OPTION_IN_USE = "field_option_in_use"
#: ``validation_json`` 修改会让存量值非法 ⇒ 409 ``field_value_in_use``（M2 · §2.1）。
FIELD_VALUE_IN_USE = "field_value_in_use"
#: 全局必填字段（或扩到更多实体）会立刻影响 ``mode='all'`` 项目 ⇒ 409
#: ``all_projects_impact_requires_ack``，必须显式 ``acknowledge_all_projects: true``。
ALL_PROJECTS_IMPACT_REQUIRES_ACK = "all_projects_impact_requires_ack"
#: legacy ``project_field_defs.enum_json`` 迁移出的选项 id 形态：``opt_<8 hex>``。
ENUM_OPTION_ID_FORMAT = "opt_{:08x}"

#: ``enum_json`` 选项对象的固定键（未知键不落库 · 未知键不进入规范化结果）。
ENUM_OPTION_KEYS: tuple[str, ...] = ("id", "label", "disabled", "order")
#: ``source`` 不在四值闭集 / 与该实体类型不兼容（M1 本地常量；M2 映射 400）。
FIELD_SOURCE_NOT_ALLOWED = "field_source_not_allowed"
#: legacy ``project_field_defs`` 同 key 语义冲突（fail-closed；升级停止）。
CUSTOM_FIELDS_V1_LEGACY_CONFLICT = "custom_fields_v1_legacy_conflict"

# ── 异常形态 ──────────────────────────────────────────────────────────────


class CustomFieldError(ValueError):
    """自定义字段的稳定机读错误.

    ``code``：稳定错误码（上面常量之一）；``message``：人读说明；``details``：
    结构化上下文（如 ``field_key`` / ``value_type`` / ``limit``），HTTP 层直接
    放进错误信封的 ``details``。
    """

    def __init__(self, code: str, message: str = "", **details: Any) -> None:
        self.code = code
        self.message = message or code
        self.details = {k: v for k, v in details.items() if v is not None}
        super().__init__(f"{code}: {self.message}" if message else code)

    def to_dict(self) -> dict[str, Any]:
        """错误信封形态（``code`` / ``message`` / ``details``）。"""
        return {"code": self.code, "message": self.message, "details": dict(self.details)}


class CustomFieldLegacyConflict(CustomFieldError):
    """legacy ``project_field_defs`` 同 key 语义冲突（fail-closed）.

    ``conflicts``：``{key: [project_id, ...]}``（按 key 排序的冲突清单）。
    升级必须停止，由管理员先清理旧表；不自动改名、不静默选一个、不丢行。
    """

    def __init__(self, conflicts: Mapping[str, list[str]]) -> None:
        self.conflicts: dict[str, list[str]] = {
            str(k): sorted({str(p) for p in v}) for k, v in sorted(conflicts.items())
        }
        self.conflict_keys: list[str] = sorted(self.conflicts)
        self.projects: list[str] = sorted(
            {p for projects in self.conflicts.values() for p in projects}
        )
        summary = ", ".join(
            f"{key} (projects: {', '.join(projects)})"
            for key, projects in self.conflicts.items()
        )
        super().__init__(
            CUSTOM_FIELDS_V1_LEGACY_CONFLICT,
            f"legacy project_field_defs conflict: {summary}",
            keys=self.conflict_keys,
            projects=self.projects,
            conflicts=self.conflicts,
        )


# ── 字段定义读取助手 ──────────────────────────────────────────────────────

_UNSET = object()


def _field_attr(field_def: Any, name: str, default: Any = None) -> Any:
    """从 dict / Mapping / sqlite3.Row / 对象取字段定义属性（缺键 ⇒ default）。"""
    if isinstance(field_def, Mapping):
        return field_def.get(name, default)
    try:
        return field_def[name]
    except (KeyError, IndexError, TypeError):
        return getattr(field_def, name, default)


def _require_value_type(field_def: Any) -> str:
    """取 ``value_type``（允许直接传类型名字符串）；未知 / 缺失 ⇒ 配置错。"""
    if isinstance(field_def, str):
        value_type = field_def
    else:
        value_type = _field_attr(field_def, "value_type", _UNSET)
        if value_type is _UNSET or value_type is None:
            raise CustomFieldError(
                INVALID_FIELD_DEFINITION, "field_def 缺少 value_type"
            )
    value_type = str(value_type)
    if value_type not in VALUE_TYPES:
        raise CustomFieldError(
            INVALID_FIELD_DEFINITION,
            f"unknown value_type: {value_type}",
            value_type=value_type,
        )
    return value_type


def _definition_json(field_def: Any, column: str, expected: type, empty: Any) -> Any:
    """解析定义里的 JSON 列（``enum_json`` / ``validation_json``）。"""
    raw = _field_attr(field_def, column, None)
    if raw is None or raw == "":
        return expected(empty) if expected is dict else empty
    if isinstance(raw, expected):
        return raw
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError) as exc:
        raise CustomFieldError(
            INVALID_FIELD_DEFINITION, f"invalid {column}: {exc}", column=column
        ) from exc
    if not isinstance(parsed, expected):
        raise CustomFieldError(
            INVALID_FIELD_DEFINITION, f"{column} must be a JSON {expected.__name__}",
            column=column,
        )
    return parsed


def _validation_of(field_def: Any) -> dict[str, Any]:
    """``validation_json`` 字典（未知键不解释，调用方按需取）。"""
    return dict(_definition_json(field_def, "validation_json", dict, {}))


def resolve_enum_options(field_def: Any) -> list[dict[str, Any]]:
    """解析并校验 ``enum_json`` 的**选项对象**数组（唯一的选项解析入口）.

    形状：``[{"id": "...", "label": "...", "disabled": false, "order": 0}, ...]``；
    仅 ``enum`` / ``multi_enum`` 使用，其他类型必须是 ``[]``。

    校验（违规 ⇒ ``invalid_field_definition``）：

    - 每一项必须是对象（旧的字符串数组形态一律拒）；
    - ``id``：非空字符串，同一字段内唯一（选项稳定标识，不随 label 改）；
    - ``label``：字符串，trim 后非空，同一字段内唯一（返回值是 trim 后的 label）；
    - ``disabled``：若给出必须是 bool（缺省 ``false``）；
    - ``order``：若给出必须是非负整数（不得是 bool），同一字段内唯一（缺省 = 数组下标）；
    - 未知键忽略（不落库）。

    返回按 ``order`` 升序的规范化选项列表（只含 :data:`ENUM_OPTION_KEYS` 四个键）。
    """
    value_type = _require_value_type(field_def)
    raw = _definition_json(field_def, "enum_json", list, [])
    if value_type not in ("enum", "multi_enum"):
        if raw:
            raise _err(
                INVALID_FIELD_DEFINITION, field_def,
                f"enum_json is only allowed for enum/multi_enum (got {value_type})",
                column="enum_json", value_type=value_type,
            )
        return []

    options: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    seen_labels: set[str] = set()
    seen_orders: set[int] = set()
    for index, item in enumerate(raw):
        if not isinstance(item, Mapping):
            raise _err(
                INVALID_FIELD_DEFINITION, field_def,
                "enum_json must be an array of option objects (id/label/disabled/order)",
                column="enum_json", index=index, actual=type(item).__name__,
            )
        option_id = item.get("id")
        if not isinstance(option_id, str) or option_id.strip() == "":
            raise _err(
                INVALID_FIELD_DEFINITION, field_def,
                "enum option id must be a non-empty string", column="enum_json", index=index,
            )
        if option_id in seen_ids:
            raise _err(
                INVALID_FIELD_DEFINITION, field_def,
                f"duplicate enum option id: {option_id!r}",
                column="enum_json", index=index, option_id=option_id,
            )
        label = item.get("label")
        if not isinstance(label, str) or label.strip() == "":
            raise _err(
                INVALID_FIELD_DEFINITION, field_def,
                "enum option label must be a non-empty string",
                column="enum_json", index=index, option_id=option_id,
            )
        label = label.strip()
        if label in seen_labels:
            raise _err(
                INVALID_FIELD_DEFINITION, field_def,
                f"duplicate enum option label: {label!r}",
                column="enum_json", index=index, option_id=option_id, label=label,
            )
        disabled = item.get("disabled", False)
        if not isinstance(disabled, bool):
            raise _err(
                INVALID_FIELD_DEFINITION, field_def,
                "enum option disabled must be a boolean",
                column="enum_json", index=index, option_id=option_id,
                actual=type(disabled).__name__,
            )
        order = item["order"] if "order" in item else index
        if isinstance(order, bool) or not isinstance(order, int) or order < 0:
            raise _err(
                INVALID_FIELD_DEFINITION, field_def,
                "enum option order must be a non-negative integer",
                column="enum_json", index=index, option_id=option_id, order=order,
            )
        if order in seen_orders:
            raise _err(
                INVALID_FIELD_DEFINITION, field_def,
                f"duplicate enum option order: {order}",
                column="enum_json", index=index, option_id=option_id, order=order,
            )
        seen_ids.add(option_id)
        seen_labels.add(label)
        seen_orders.add(order)
        options.append({"id": option_id, "label": label, "disabled": disabled, "order": order})
    options.sort(key=lambda option: option["order"])
    return options


def enum_options_by_label(
    field_def: Any, *, include_disabled: bool = False
) -> dict[str, dict[str, Any]]:
    """``label`` → 选项对象（值按 ``label`` 匹配，不是 option id）.

    ``include_disabled=False``（写入侧默认）⇒ 禁用选项不在结果里（新写入被拒）；
    ``include_disabled=True``（读 / 过滤侧）⇒ 包含禁用选项（存量值仍可读、可过滤）。
    """
    return {
        option["label"]: option
        for option in resolve_enum_options(field_def)
        if include_disabled or not option["disabled"]
    }


def legacy_enum_json_to_options(raw: Any) -> str:
    """legacy ``project_field_defs.enum_json``（字符串数组）→ 选项对象数组（JSON 串）.

    M1 迁移专用（068 / ``flow/db.py::_ensure_custom_fields`` 同一口径）：每个字符串按
    数组顺序转 ``{"id": "opt_<8 hex>", "label": <原字符串>, "disabled": false, "order": index}``；
    ``id`` 由下标确定 ⇒ 稳定、字段内唯一。空值 / 非法 JSON / 非数组 ⇒ ``"[]"``。
    """
    if isinstance(raw, str):
        try:
            parsed: Any = json.loads(raw)
        except ValueError:
            parsed = []
    elif isinstance(raw, (list, tuple)):
        parsed = list(raw)
    else:
        parsed = []
    if not isinstance(parsed, list):
        return "[]"
    options = [
        {
            "id": ENUM_OPTION_ID_FORMAT.format(index),
            "label": item if isinstance(item, str) else str(item),
            "disabled": False,
            "order": index,
        }
        for index, item in enumerate(parsed)
    ]
    return _dump(options)


def _src_def(field_def: Any) -> dict[str, Any]:
    """错误上下文用的字段标识（``field_key`` / ``value_type``）。"""
    out: dict[str, Any] = {}
    if not isinstance(field_def, str):
        key = _field_attr(field_def, "key", None)
        if key:
            out["field_key"] = str(key)
    return out


def _err(code: str, field_def: Any, message: str, **details: Any) -> CustomFieldError:
    payload: dict[str, Any] = _src_def(field_def)
    if not isinstance(field_def, str):
        payload.setdefault("value_type", _field_attr(field_def, "value_type", None))
    payload.update(details)
    return CustomFieldError(code, message, **payload)


# ── 编码助手 ──────────────────────────────────────────────────────────────

_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_DATE_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})$")
#: datetime 必须是 extended ISO 8601 且**带时区**（``Z`` 或 ``±HH:MM``）。
_DATETIME_RE = re.compile(
    r"^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2})(?::(\d{2})(?:\.(\d+))?)?"
    r"(Z|[+-]\d{2}:\d{2})$"
)


def _to_epoch_ms(dt: datetime) -> int:
    """UTC datetime → epoch 毫秒（毫秒精度，亚毫秒截断）。"""
    utc = dt.astimezone(UTC)
    delta = utc - _EPOCH
    return (delta.days * 86400 + delta.seconds) * 1000 + delta.microseconds // 1000


def _dump(value: Any) -> str:
    """稳定 JSON 编码（不转义非 ASCII；无空白分隔）。"""
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _parse_date_str(value: Any, field_def: Any) -> _date:
    """严格 ``YYYY-MM-DD`` → date（形态错 / 非法日历日都拒）。"""
    if not isinstance(value, str):
        raise _err(FIELD_TYPE_MISMATCH, field_def, "date 必须是字符串 YYYY-MM-DD", actual=type(value).__name__)
    m = _DATE_RE.match(value)
    if not m:
        raise _err(FIELD_VALUE_NOT_ALLOWED, field_def, f"not a YYYY-MM-DD date: {value!r}", value=value)
    try:
        return _date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except ValueError as exc:
        raise _err(FIELD_VALUE_NOT_ALLOWED, field_def, f"invalid calendar date: {value!r}", value=value) from exc


def _parse_datetime_str(value: Any, field_def: Any) -> datetime:
    """严格 ISO 8601（带时区）→ UTC datetime；裸时间 / 非该形态一律拒。"""
    if not isinstance(value, str):
        raise _err(
            FIELD_TYPE_MISMATCH, field_def, "datetime 必须是带时区的 ISO 8601 字符串",
            actual=type(value).__name__,
        )
    m = _DATETIME_RE.match(value)
    if not m:
        raise _err(
            FIELD_VALUE_NOT_ALLOWED, field_def,
            f"datetime must be ISO 8601 with timezone (Z or ±HH:MM): {value!r}", value=value,
        )
    tz_raw = m.group(8)
    if tz_raw != "Z":
        hh, mm = int(tz_raw[1:3]), int(tz_raw[4:6])
        if hh > 23 or mm > 59:
            raise _err(FIELD_VALUE_NOT_ALLOWED, field_def, f"invalid timezone offset: {tz_raw}", value=value)
    normalized = value[:-1] + "+00:00" if value.endswith("Z") else value
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise _err(FIELD_VALUE_NOT_ALLOWED, field_def, f"invalid datetime: {value!r}", value=value) from exc
    if parsed.tzinfo is None:  # 理论上被 regex 挡住；显式兜底（歧义不猜）
        raise _err(FIELD_VALUE_NOT_ALLOWED, field_def, "datetime must carry a timezone", value=value)
    return parsed.astimezone(UTC)


def _forbid_whitespace(value: str) -> bool:
    return any(ch.isspace() for ch in value)


def _check_max_length(field_def: Any, value: str, value_type: str, validation: dict[str, Any]) -> None:
    limit = validation.get("max_length")
    if isinstance(limit, bool) or not isinstance(limit, int) or limit < 0:
        limit = DEFAULT_MAX_LENGTH[value_type]
    if len(value) > limit:
        raise _err(
            FIELD_VALUE_NOT_ALLOWED, field_def,
            f"{value_type} length {len(value)} exceeds max_length {limit}",
            length=len(value), max_length=limit,
        )


def _check_pattern(field_def: Any, value: str, validation: dict[str, Any]) -> None:
    pattern = validation.get("pattern")
    if not isinstance(pattern, str) or pattern == "":
        return
    try:
        compiled = re.compile(pattern)
    except re.error as exc:
        raise _err(INVALID_FIELD_DEFINITION, field_def, f"invalid pattern: {exc}") from exc
    if compiled.fullmatch(value) is None:
        raise _err(
            FIELD_VALUE_NOT_ALLOWED, field_def, "value does not match pattern",
            pattern=pattern,
        )


def _check_numeric_range(
    field_def: Any, value: float, validation: dict[str, Any]
) -> None:
    low = validation.get("min")
    high = validation.get("max")
    if isinstance(low, (int, float)) and not isinstance(low, bool) and value < low:
        raise _err(FIELD_VALUE_NOT_ALLOWED, field_def, f"value {value} < min {low}", min=low, value=value)
    if isinstance(high, (int, float)) and not isinstance(high, bool) and value > high:
        raise _err(FIELD_VALUE_NOT_ALLOWED, field_def, f"value {value} > max {high}", max=high, value=value)


# ── 单一入口：validate_and_encode ─────────────────────────────────────────


def validate_and_encode(
    field_def: Any, value: Any, *, include_disabled: bool = False
) -> tuple[str, int | float | None, str | None]:
    """校验并编码一个字段值 → ``(value_json, value_num, value_text)``.

    这是**唯一入口**（API 写入、批量写入、自动化 ``set_custom_field``、迁移都走它）：
    类型不符 ⇒ ``field_type_mismatch``；约束 / 枚举外值 ⇒ ``field_value_not_allowed``；
    定义自身坏掉 ⇒ ``invalid_field_definition``。成功返回的三元组直接落
    ``field_values`` 对应列（未用的列为 ``None``）。

    ``include_disabled``（仅过滤侧 :func:`canonical_filter_value` 传 ``True``）：
    ``enum`` / ``multi_enum`` 的 ``disabled=true`` 选项仍可命中 —— 禁用只拦**新写入**，
    存量值必须仍可过滤；写入侧保持默认 ``False``。
    """
    value_type = _require_value_type(field_def)
    validation = _validation_of(field_def)

    if value_type in ("string", "text"):
        if not isinstance(value, str):
            raise _err(
                FIELD_TYPE_MISMATCH, field_def,
                f"{value_type} must be a string", actual=type(value).__name__,
            )
        _check_max_length(field_def, value, value_type, validation)
        _check_pattern(field_def, value, validation)
        return _dump(value), None, value

    if value_type == "url":
        return _encode_url(field_def, value, validation)

    if value_type == "user":
        return _encode_user(field_def, value)

    if value_type == "integer":
        return _encode_integer(field_def, value, validation)

    if value_type == "number":
        return _encode_number(field_def, value, validation)

    if value_type == "bool":
        if not isinstance(value, bool):
            raise _err(
                FIELD_TYPE_MISMATCH, field_def, "bool must be true/false", actual=type(value).__name__
            )
        return _dump(value), (1 if value else 0), None

    if value_type == "date":
        return _encode_date(field_def, value, validation)

    if value_type == "datetime":
        return _encode_datetime(field_def, value, validation)

    if value_type == "enum":
        return _encode_enum(field_def, value, include_disabled=include_disabled)

    if value_type == "multi_enum":
        return _encode_multi_enum(field_def, value, include_disabled=include_disabled)

    # 不可达：_require_value_type 已校验闭集
    raise CustomFieldError(INVALID_FIELD_DEFINITION, f"unhandled value_type: {value_type}")


def _encode_url(field_def: Any, value: Any, validation: dict[str, Any]) -> tuple[str, None, str]:
    if not isinstance(value, str):
        raise _err(FIELD_TYPE_MISMATCH, field_def, "url must be a string", actual=type(value).__name__)
    if _forbid_whitespace(value):
        raise _err(FIELD_VALUE_NOT_ALLOWED, field_def, "url must not contain whitespace", value=value)
    _check_max_length(field_def, value, "url", validation)
    _check_pattern(field_def, value, validation)
    try:
        parts = urlsplit(value)
    except ValueError as exc:
        raise _err(FIELD_VALUE_NOT_ALLOWED, field_def, f"invalid url: {exc}", value=value) from exc
    if parts.scheme not in ("http", "https"):
        raise _err(
            FIELD_VALUE_NOT_ALLOWED, field_def,
            "url scheme must be http or https", scheme=parts.scheme, value=value,
        )
    if not parts.netloc:
        raise _err(FIELD_VALUE_NOT_ALLOWED, field_def, "url must include a host", value=value)
    return _dump(value), None, value


def _encode_user(field_def: Any, value: Any) -> tuple[str, None, str]:
    if not isinstance(value, str):
        raise _err(FIELD_TYPE_MISMATCH, field_def, "user must be a uid string", actual=type(value).__name__)
    if value == "" or value.strip() == "":
        raise _err(FIELD_VALUE_NOT_ALLOWED, field_def, "user uid must be non-empty")
    if value != value.strip() or _forbid_whitespace(value) or any(ord(ch) < 32 for ch in value):
        raise _err(FIELD_VALUE_NOT_ALLOWED, field_def, "user uid must not contain whitespace/control chars")
    if len(value) > USER_MAX_LENGTH:
        raise _err(
            FIELD_VALUE_NOT_ALLOWED, field_def,
            f"user uid length {len(value)} exceeds {USER_MAX_LENGTH}", max_length=USER_MAX_LENGTH,
        )
    return _dump(value), None, value


def _encode_integer(field_def: Any, value: Any, validation: dict[str, Any]) -> tuple[str, int, None]:
    if isinstance(value, bool) or not isinstance(value, int):
        raise _err(
            FIELD_TYPE_MISMATCH, field_def,
            "integer must be a JSON integer (no string/float coercion)",
            actual=type(value).__name__,
        )
    _check_numeric_range(field_def, value, validation)
    return _dump(int(value)), int(value), None


def _encode_number(
    field_def: Any, value: Any, validation: dict[str, Any]
) -> tuple[str, float, None]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise _err(
            FIELD_TYPE_MISMATCH, field_def,
            "number must be a JSON number", actual=type(value).__name__,
        )
    try:
        num = float(value)
    except OverflowError as exc:
        raise _err(FIELD_VALUE_NOT_ALLOWED, field_def, "number out of range") from exc
    if not math.isfinite(num):
        raise _err(FIELD_VALUE_NOT_ALLOWED, field_def, "number must be finite (no NaN/Infinity)")
    _check_numeric_range(field_def, num, validation)
    # 3 与 3.0 是同一语义值 ⇒ 一律编码 3.0（value_json 稳定）
    return _dump(num), num, None


def _encode_date(
    field_def: Any, value: Any, validation: dict[str, Any]
) -> tuple[str, int, None]:
    parsed = _parse_date_str(value, field_def)
    low, high = validation.get("min"), validation.get("max")
    if isinstance(low, str) and low:
        low_date = _parse_date_str(low, field_def)
        if parsed < low_date:
            raise _err(FIELD_VALUE_NOT_ALLOWED, field_def, f"date {value} < min {low}", min=low)
    if isinstance(high, str) and high:
        high_date = _parse_date_str(high, field_def)
        if parsed > high_date:
            raise _err(FIELD_VALUE_NOT_ALLOWED, field_def, f"date {value} > max {high}", max=high)
    midnight = datetime(parsed.year, parsed.month, parsed.day, tzinfo=UTC)
    return _dump(parsed.isoformat()), _to_epoch_ms(midnight), None


def _encode_datetime(
    field_def: Any, value: Any, validation: dict[str, Any]
) -> tuple[str, int, None]:
    parsed = _parse_datetime_str(value, field_def)
    num = _to_epoch_ms(parsed)
    low, high = validation.get("min"), validation.get("max")
    if isinstance(low, str) and low:
        if num < _to_epoch_ms(_parse_datetime_str(low, field_def)):
            raise _err(FIELD_VALUE_NOT_ALLOWED, field_def, f"datetime {value} < min {low}", min=low)
    if isinstance(high, str) and high:
        if num > _to_epoch_ms(_parse_datetime_str(high, field_def)):
            raise _err(FIELD_VALUE_NOT_ALLOWED, field_def, f"datetime {value} > max {high}", max=high)
    ms = parsed.microsecond // 1000
    canonical = parsed.strftime("%Y-%m-%dT%H:%M:%S") + f".{ms:03d}Z"
    return _dump(canonical), num, None


def _encode_enum(
    field_def: Any, value: Any, *, include_disabled: bool = False
) -> tuple[str, None, str]:
    if not isinstance(value, str):
        raise _err(FIELD_TYPE_MISMATCH, field_def, "enum value must be a string", actual=type(value).__name__)
    option = _match_option(field_def, value, include_disabled=include_disabled)
    if option is None:
        raise _err(FIELD_VALUE_NOT_ALLOWED, field_def, "value is not one of the enum options", value=value)
    return _dump(value), None, value


def _encode_multi_enum(
    field_def: Any, value: Any, *, include_disabled: bool = False
) -> tuple[str, None, str]:
    if not isinstance(value, list):
        raise _err(
            FIELD_TYPE_MISMATCH, field_def, "multi_enum value must be an array", actual=type(value).__name__
        )
    seen: set[str] = set()
    items: list[str] = []
    for item in value:
        if not isinstance(item, str):
            raise _err(
                FIELD_TYPE_MISMATCH, field_def,
                "multi_enum items must be strings", actual=type(item).__name__,
            )
        if _match_option(field_def, item, include_disabled=include_disabled) is None:
            raise _err(FIELD_VALUE_NOT_ALLOWED, field_def, "item is not one of the enum options", value=item)
        if item in seen:
            continue
        seen.add(item)
        items.append(item)
    canonical = _dump(items)
    return canonical, None, canonical


def _match_option(field_def: Any, label: str, *, include_disabled: bool) -> dict[str, Any] | None:
    """按 ``label`` 找可用选项；禁用选项在写入侧（``include_disabled=False``）拒.

    ``disabled=true`` 的选项不再接受**新写入**（``field_value_not_allowed``，
    ``details.option_id`` / ``details.disabled`` 指明是哪一项）；过滤侧
    （``include_disabled=True``）仍能命中 —— 存量值不因后置禁用而读 / 过滤失败。
    """
    option = enum_options_by_label(field_def, include_disabled=True).get(label)
    if option is None:
        return None
    if option["disabled"] and not include_disabled:
        raise _err(
            FIELD_VALUE_NOT_ALLOWED, field_def,
            "enum option is disabled; it no longer accepts new values",
            value=label, option_id=option["id"], disabled=True,
        )
    return option


# ── 读侧 decode（只校验形状、不重跑约束）───────────────────────────────────


def decode(field_def: Any, value_json: str) -> Any:
    """把 ``value_json`` 解回 python 值（只校验形状，不重跑枚举 / 长度 / min-max 约束）.

    ``field_def`` 可以是字段定义（含 ``value_type``）或直接是类型名字符串。
    历史值不因定义后续收紧而读不回来（「历史数据不追溯」口径）。形状不符 /
    坏 JSON ⇒ ``field_type_mismatch``。
    """
    value_type = _require_value_type(field_def)
    try:
        parsed = json.loads(value_json)
    except (TypeError, ValueError) as exc:
        raise _err(FIELD_TYPE_MISMATCH, field_def, f"malformed value_json: {exc}") from exc

    if value_type in ("string", "text", "enum", "url", "user"):
        if not isinstance(parsed, str):
            raise _err(FIELD_TYPE_MISMATCH, field_def, f"{value_type} value_json must be a JSON string")
        return parsed
    if value_type == "integer":
        if isinstance(parsed, bool) or not isinstance(parsed, int):
            raise _err(FIELD_TYPE_MISMATCH, field_def, "integer value_json must be a JSON integer")
        return parsed
    if value_type == "number":
        if isinstance(parsed, bool) or not isinstance(parsed, (int, float)):
            raise _err(FIELD_TYPE_MISMATCH, field_def, "number value_json must be a JSON number")
        return float(parsed)
    if value_type == "bool":
        if not isinstance(parsed, bool):
            raise _err(FIELD_TYPE_MISMATCH, field_def, "bool value_json must be a JSON boolean")
        return parsed
    if value_type == "date":
        if not isinstance(parsed, str) or not _DATE_RE.match(parsed):
            raise _err(FIELD_TYPE_MISMATCH, field_def, "date value_json must be a YYYY-MM-DD string")
        return parsed
    if value_type == "datetime":
        if not isinstance(parsed, str) or not _DATETIME_RE.match(parsed):
            raise _err(FIELD_TYPE_MISMATCH, field_def, "datetime value_json must be an ISO 8601 string")
        return parsed
    if value_type == "multi_enum":
        if not isinstance(parsed, list) or not all(isinstance(x, str) for x in parsed):
            raise _err(FIELD_TYPE_MISMATCH, field_def, "multi_enum value_json must be an array of strings")
        return parsed
    raise CustomFieldError(INVALID_FIELD_DEFINITION, f"unhandled value_type: {value_type}")


# ── 过滤侧规范化 ──────────────────────────────────────────────────────────


def canonical_filter_value(field_def: Any, value: Any) -> Any:
    """把过滤输入规范化成**类型化索引值**（与写入侧同一编码函数）.

    返回 ``value_num``（``integer`` / ``number`` / ``bool`` / ``date`` / ``datetime``）
    或 ``value_text``（``string`` / ``text`` / ``enum`` / ``url`` / ``user`` /
    ``multi_enum`` 的规范 JSON 串）—— 过滤 / 排序拿它直接比索引列，不另写一套
    解析（`2026-11-28T10:00:00+08:00` 与 `2026-11-28T02:00:00Z` 得到同一个毫秒值）。
    非法输入抛与写入侧同一 :class:`CustomFieldError`。

    ``enum`` / ``multi_enum`` 走 ``include_disabled=True``：``disabled=true`` 的选项
    仍可过滤（禁用只拦新写入，存量值必须仍可查）。
    """
    value_json, value_num, value_text = validate_and_encode(
        field_def, value, include_disabled=True
    )
    if value_num is not None:
        return value_num
    if value_text is not None:
        return value_text
    return json.loads(value_json)  # pragma: no cover - 11 类型至少落一列索引


# ── source 枚举 / key 形态 ───────────────────────────────────────────────


def validate_source(source: Any, entity_type: str | None = None) -> str:
    """校验 ``field_values.source``（四值闭集 + 按实体类型的可用来源）.

    - issue / task：``manual`` / ``automation`` / ``api``
    - identity：``manual`` / ``idp-sync`` / ``api``
    """
    value = str(source) if source is not None else ""
    if value not in FIELD_SOURCES:
        raise CustomFieldError(
            FIELD_SOURCE_NOT_ALLOWED,
            f"unknown source: {source!r} (allowed: {', '.join(FIELD_SOURCES)})",
            source=value,
        )
    if entity_type is None:
        return value
    entity = str(entity_type)
    allowed = ENTITY_SOURCE_ALLOWED.get(entity)
    if allowed is None:
        raise CustomFieldError(
            FIELD_SOURCE_NOT_ALLOWED, f"unknown entity_type: {entity!r}",
            entity_type=entity, source=value,
        )
    if value not in allowed:
        raise CustomFieldError(
            FIELD_SOURCE_NOT_ALLOWED,
            f"source {value!r} is not allowed for entity_type {entity!r}",
            entity_type=entity, source=value, allowed=list(allowed),
        )
    return value


def is_valid_field_key(key: Any) -> bool:
    """``field_defs.key`` 形态校验（``^[a-z][a-z0-9_]{1,39}$``）。"""
    return isinstance(key, str) and FIELD_KEY_RE.match(key) is not None


def validate_definition_invariants(field_def: Any) -> None:
    """定义层文档级不变量的**纯校验**（写侧 M2 调用；不碰数据库）.

    - ``applies_to='identity'`` ⇒ ``required_at`` 强制 ``none``（无创建 / 迁移 effect）；
    - ``applies_to='identity'`` 才允许 ``visibility='public'``；
    - ``applies_to`` / ``required_at`` / ``visibility`` 必须落在各自闭集；
    - ``enum_json`` 的选项对象数组形态（:func:`resolve_enum_options`：id / label /
      disabled / order 校验；非 enum 类型必须为空）。
    """
    applies_to = str(_field_attr(field_def, "applies_to", "issue") or "issue")
    required_at = str(_field_attr(field_def, "required_at", "none") or "none")
    visibility = str(_field_attr(field_def, "visibility", "project") or "project")
    if applies_to not in APPLIES_TO_VALUES:
        raise _err(INVALID_FIELD_DEFINITION, field_def, f"unknown applies_to: {applies_to}")
    if required_at not in REQUIRED_AT_VALUES:
        raise _err(INVALID_FIELD_DEFINITION, field_def, f"unknown required_at: {required_at}")
    if visibility not in VISIBILITY_VALUES:
        raise _err(INVALID_FIELD_DEFINITION, field_def, f"unknown visibility: {visibility}")
    if applies_to == "identity":
        if required_at != "none":
            raise _err(
                INVALID_FIELD_DEFINITION, field_def,
                "identity fields must use required_at='none'",
                required_at=required_at, reason="invalid_required_at",
            )
    elif visibility == "public":
        raise _err(
            INVALID_FIELD_DEFINITION, field_def,
            "visibility='public' is only allowed for identity fields",
            visibility=visibility, reason="invalid_visibility",
        )
    resolve_enum_options(field_def)


# ── M2：定义 API 辅助（id 生成 / 选项规范化 / 读面视图）────────────────────


def new_field_id() -> str:
    """生成 ``field_defs.field_id``（``fld_<16 hex>``，服务端生成）。"""
    return f"fld_{secrets.token_hex(8)}"


def new_option_id(taken: set[str] | None = None) -> str:
    """生成枚举选项稳定 id（``opt_<8 hex>``），避开已占用的 id。"""
    used = taken or set()
    while True:
        candidate = "opt_" + secrets.token_hex(4)
        if candidate not in used:
            return candidate


def build_enum_options(
    raw: Any,
    *,
    value_type: str,
    existing: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """把客户端提交的 ``enum_options`` 规范成选项对象数组（POST / PATCH 共用）。

    - 客户端提交 ``{label, disabled?, order?}``（``id`` 可省）：缺 ``id`` ⇒ 服务端生成
      ``opt_<8 hex>``（稳定、字段内唯一）；
    - ``existing`` 给定时（PATCH）：客户端**必须**用既有 ``id`` 引用要被改的选项；
      给了未知 ``id`` ⇒ ``invalid_field_definition``（``details.column=enum_json``）；
    - 重复 id / 重复 label / 非法形状由 :func:`resolve_enum_options` 统一校验（M1 口径）；
      未知键丢弃不落库；返回按 ``order`` 升序。
    """
    if raw is None:
        return []
    if not isinstance(raw, (list, tuple)):
        raise CustomFieldError(
            INVALID_FIELD_DEFINITION, "enum_options must be an array", column="enum_json"
        )
    existing_ids = {str(option.get("id")) for option in (existing or [])}
    taken: set[str] = set(existing_ids)
    items: list[dict[str, Any]] = []
    for index, item in enumerate(raw):
        if not isinstance(item, Mapping):
            raise CustomFieldError(
                INVALID_FIELD_DEFINITION,
                f"enum_options[{index}] must be an object",
                column="enum_json",
                index=index,
            )
        label = item.get("label")
        if not isinstance(label, str):
            raise CustomFieldError(
                INVALID_FIELD_DEFINITION,
                f"enum_options[{index}].label must be a string",
                column="enum_json",
                index=index,
            )
        raw_id = item.get("id")
        if raw_id is None or raw_id == "":
            option_id = new_option_id(taken)
            taken.add(option_id)
        else:
            if not isinstance(raw_id, str) or raw_id.strip() == "":
                raise CustomFieldError(
                    INVALID_FIELD_DEFINITION,
                    f"enum_options[{index}].id must be a non-empty string",
                    column="enum_json",
                    index=index,
                )
            option_id = raw_id
            if existing is not None and option_id not in existing_ids:
                raise CustomFieldError(
                    INVALID_FIELD_DEFINITION,
                    f"enum_options[{index}].id unknown: {option_id}",
                    column="enum_json",
                    index=index,
                    option_id=option_id,
                )
            taken.add(option_id)
        option: dict[str, Any] = {"id": option_id, "label": label}
        if "disabled" in item:
            option["disabled"] = item["disabled"]
        if "order" in item:
            option["order"] = item["order"]
        items.append(option)
    probe = {"value_type": value_type, "enum_json": _dump(items)}
    return resolve_enum_options(probe)


def definition_view(field_def: Any) -> dict[str, Any]:
    """字段定义的对外读面视图（GET /v1/custom-fields、项目字段视图共用）。"""
    value_type = str(_field_attr(field_def, "value_type", "") or "")
    try:
        enum_options = resolve_enum_options(field_def)
    except CustomFieldError:
        enum_options = []
    try:
        validation = _validation_of(field_def)
    except CustomFieldError:
        validation = {}
    editable_roles_raw = str(
        _field_attr(field_def, "editable_roles_json", "") or "[]"
    )
    try:
        editable_roles = json.loads(editable_roles_raw)
    except ValueError:
        editable_roles = []
    if not isinstance(editable_roles, list):
        editable_roles = []
    default_raw = str(_field_attr(field_def, "default_json", "") or "")
    default_value: Any = None
    if default_raw != "":
        try:
            default_value = json.loads(default_raw)
        except ValueError:
            default_value = None
    archived_at = _field_attr(field_def, "archived_at_ms", None)
    return {
        "field_id": str(_field_attr(field_def, "field_id", "") or ""),
        "key": str(_field_attr(field_def, "key", "") or ""),
        "label": str(_field_attr(field_def, "label", "") or ""),
        "description": str(_field_attr(field_def, "description", "") or ""),
        "value_type": value_type,
        "applies_to": str(_field_attr(field_def, "applies_to", "") or ""),
        "required_at": str(_field_attr(field_def, "required_at", "") or "none"),
        "visibility": str(_field_attr(field_def, "visibility", "") or ""),
        "editable_roles_json": editable_roles_raw,
        "editable_roles": editable_roles,
        "default_json": default_raw,
        "default": default_value,
        "validation_json": str(_field_attr(field_def, "validation_json", "") or "{}"),
        "validation": validation,
        "enum_options": enum_options,
        "archived_at_ms": int(archived_at) if archived_at is not None else None,
        "archived": archived_at is not None,
        "created_by": str(_field_attr(field_def, "created_by", "") or ""),
        "created_at_ms": int(_field_attr(field_def, "created_at_ms", 0) or 0),
        "updated_by": str(_field_attr(field_def, "updated_by", "") or ""),
        "updated_at_ms": int(_field_attr(field_def, "updated_at_ms", 0) or 0),
        "revision": int(_field_attr(field_def, "revision", 0) or 0),
    }


def definition_snapshot(field_def: Any) -> str:
    """定义快照（``field_events`` 的 ``old_value_json`` / ``new_value_json`` 用）。"""
    return json.dumps(
        definition_view(field_def), ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )


__all__ = [
    "ALL_PROJECTS_IMPACT_REQUIRES_ACK",
    "APPLIES_TO_VALUES",
    "ATTRIBUTE_SOURCE_CONFLICT",
    "AUTOMATION_REFERENCE_CONFLICT",
    "CUSTOM_FIELDS_V1_LEGACY_CONFLICT",
    "DEFAULT_EDITABLE_ROLES_JSON",
    "DEFAULT_MAX_LENGTH",
    "DEFAULT_SOURCE",
    "ENUM_OPTION_ID_FORMAT",
    "ENUM_OPTION_KEYS",
    "ENTITY_SOURCE_ALLOWED",
    "ENTITY_TYPES",
    "FIELD_ENTITIES_IN_USE",
    "FIELD_IN_USE",
    "FIELD_KEY_IMMUTABLE",
    "FIELD_KEY_RE",
    "FIELD_LABEL_CONFLICT",
    "FIELD_NOT_PROJECT_SELECTABLE",
    "FIELD_NOT_SELECTED_IN_PROJECT",
    "FIELD_OPTION_IN_USE",
    "FIELD_READONLY",
    "FIELD_REQUIRED",
    "FIELD_SOURCES",
    "FIELD_SOURCE_NOT_ALLOWED",
    "FIELD_VALUE_IN_USE",
    "FIELD_TYPE_LOCKED",
    "FIELD_TYPE_MISMATCH",
    "FIELD_VALUE_NOT_ALLOWED",
    "INVALID_CUSTOM_FIELD_CONFIG",
    "INVALID_FIELD_DEFINITION",
    "REQUIRED_AT_VALUES",
    "UNKNOWN_FIELD",
    "USER_MAX_LENGTH",
    "VALUE_TYPES",
    "VISIBILITY_VALUES",
    "CustomFieldError",
    "CustomFieldLegacyConflict",
    "build_enum_options",
    "canonical_filter_value",
    "decode",
    "definition_snapshot",
    "definition_view",
    "enum_options_by_label",
    "is_valid_field_key",
    "legacy_enum_json_to_options",
    "new_field_id",
    "new_option_id",
    "resolve_enum_options",
    "validate_and_encode",
    "validate_definition_invariants",
    "validate_source",
]
