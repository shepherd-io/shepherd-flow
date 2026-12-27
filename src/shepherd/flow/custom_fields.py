"""自定义字段 · 类型系统与编码核心（0.7.1 · #260 M1）。

真源：`docs/design/custom-fields.md` §3.1（11 种值类型）/ §3.2（编码与类型化索引口径）/
§3.3（校验与错误码）。

本模块是**唯一**的校验 / 编码入口（M1 只做纯函数，不碰库、不做 API / 权限 / 读写命令）：

1. ``validate_and_encode(field_def, value) -> (value_json, value_num, value_text)``
   —— 写侧、批量写、自动化 ``set_custom_field``、迁移共用同一个入口（§3.3）。
   ``value is None`` ⇒ **清除语义**，返回 ``None``（空值 = 删行，不存 NULL 值的行）。
2. ``decode(field_def, value_json)`` —— 读侧：把稳定编码解成当前值。
3. ``canonical_filter_value(field_def, value) -> (column, canonical)`` —— 过滤侧（M5 复用）：
   literal 规范成「类型化索引列 + 可比较值」。
4. 稳定机读码常量 + ``CustomFieldError``（M2 映射 HTTP；``field_required`` 用
   :func:`required_fields_error` 造带 ``details.missing_fields`` 的错误）。

口径（每条都对应 §3.1 / §3.2 原文）：

- **``value_json`` 是唯一真源**，``value_num`` / ``value_text`` 只是类型化索引；
  编码用同一个确定性序列化（``dumps_canonical``：键序固定、紧凑分隔符、数字不转字符串）。
- **类型化索引值**：``integer`` / ``number`` → ``value_num``；``date`` → ``value_num``
  = UTC 00:00 的 epoch 毫秒；``datetime`` → ``value_num`` = UTC epoch 毫秒（毫秒精度，
  亚毫秒截断）；``bool`` → ``value_num`` 0/1；``string`` / ``text`` / ``enum`` / ``url`` /
  ``user`` → ``value_text``；``multi_enum`` → ``value_text`` 存规范 JSON（= ``value_json``）。
- **严格类型**：``bool`` 不接受 1/0；``integer`` 不接受字符串隐式转换（也不接受 float）；
  ``number`` 拒绝 NaN / Infinity；``enum`` / ``multi_enum`` 必须在 ``enum_json`` 内；
  ``url`` 只允许 ``http`` / ``https``；``datetime`` 必须带时区（统一折算 UTC，
  不带时区的裸时间拒绝 —— 歧义不猜）；``date`` 只收 ``YYYY-MM-DD``（非法日历日拒绝）。
- **``number`` 归一化**：``3`` 与 ``3.0`` 是同一语义值 ⇒ 一律编码成 ``3.0``（``value_json``
  稳定、不产生两条记录）；``integer`` 保留整数形态。
- **约束**（``validation_json``，不解释未知键）：``max_length``（``string`` 默认 500 /
  ``text`` 默认 20000 / ``url`` 默认 2000）、``min`` / ``max``（``integer`` / ``number`` /
  ``date`` / ``datetime``）、``pattern``（``string`` / ``text`` / ``url``，整串 ``fullmatch``）。
- 读侧 ``decode`` 只校验**形状**（能否解析成该类型的值），**不重跑约束**：历史值不因
  定义后续收紧（枚举增删、``max_length`` 调小）而读不出来（§5「历史数据不追溯」同口径）。

设计参见: docs/design/custom-fields.md
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Mapping, Sequence
from datetime import date, datetime, timedelta, timezone
from typing import Any
from urllib.parse import urlsplit

from shepherd.flow.automation_errors import dumps_canonical

# ══════════════════════════════════════════════════════════════════════
# 值类型（十一值闭集，§3.1）
# ══════════════════════════════════════════════════════════════════════

VALUE_STRING = "string"
VALUE_TEXT = "text"
VALUE_INTEGER = "integer"
VALUE_NUMBER = "number"
VALUE_BOOL = "bool"
VALUE_DATE = "date"
VALUE_DATETIME = "datetime"
VALUE_ENUM = "enum"
VALUE_MULTI_ENUM = "multi_enum"
VALUE_USER = "user"
VALUE_URL = "url"

#: 十一值闭集（顺序与设计 §3.1 表一致；迁移 068 的 ``value_type`` CHECK 同这一组）。
VALUE_TYPES: tuple[str, ...] = (
    VALUE_STRING,
    VALUE_TEXT,
    VALUE_INTEGER,
    VALUE_NUMBER,
    VALUE_BOOL,
    VALUE_DATE,
    VALUE_DATETIME,
    VALUE_ENUM,
    VALUE_MULTI_ENUM,
    VALUE_USER,
    VALUE_URL,
)

#: 文本类（走 ``value_text``）与数值类（走 ``value_num``）索引列口径（§3.2）。
TEXT_INDEXED_TYPES: tuple[str, ...] = (
    VALUE_STRING,
    VALUE_TEXT,
    VALUE_ENUM,
    VALUE_USER,
    VALUE_URL,
)
NUM_INDEXED_TYPES: tuple[str, ...] = (
    VALUE_INTEGER,
    VALUE_NUMBER,
    VALUE_BOOL,
    VALUE_DATE,
    VALUE_DATETIME,
)
#: 可排序类型（§4.3：只有数值 / 日期时间；单排序键）。
SORTABLE_VALUE_TYPES: tuple[str, ...] = (VALUE_INTEGER, VALUE_NUMBER, VALUE_DATE, VALUE_DATETIME)

#: ``field_values`` 的类型化索引列名（过滤 / 排序走它们，不做字符串比较）。
COLUMN_VALUE_NUM = "value_num"
COLUMN_VALUE_TEXT = "value_text"
COLUMN_VALUE_JSON = "value_json"

#: 每种值类型对应的过滤列（``multi_enum`` 的包含过滤走 JSON1 ``json_each(value_json)``）。
FILTER_COLUMNS: dict[str, str] = {
    VALUE_STRING: COLUMN_VALUE_TEXT,
    VALUE_TEXT: COLUMN_VALUE_TEXT,
    VALUE_INTEGER: COLUMN_VALUE_NUM,
    VALUE_NUMBER: COLUMN_VALUE_NUM,
    VALUE_BOOL: COLUMN_VALUE_NUM,
    VALUE_DATE: COLUMN_VALUE_NUM,
    VALUE_DATETIME: COLUMN_VALUE_NUM,
    VALUE_ENUM: COLUMN_VALUE_TEXT,
    VALUE_MULTI_ENUM: COLUMN_VALUE_JSON,
    VALUE_USER: COLUMN_VALUE_TEXT,
    VALUE_URL: COLUMN_VALUE_TEXT,
}

# ── 长度 / 格式默认值（§3.1；``validation_json.max_length`` 可调）─────────────
DEFAULT_MAX_LENGTH: dict[str, int] = {
    VALUE_STRING: 500,
    VALUE_TEXT: 20000,
    VALUE_URL: 2000,
}

#: ``field_defs.key`` 形态（§2.1 / §6.4）：小写字母开头 + 小写字母 / 数字 / 下划线，2..40。
KEY_PATTERN = re.compile(r"^[a-z][a-z0-9_]{1,39}$")

#: ``date`` 只收 ``YYYY-MM-DD``（``date.fromisoformat`` 在 3.11+ 还接受 ``20261128``）。
_DATE_PATTERN = re.compile(r"^\d{4}-\d{2}-\d{2}$")

#: ``user`` 值形态：非空 uid，字母数字开头，字母数字 + ``_ . : @ -``，≤128（§3.1「只校验格式」）。
USER_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:@\-]{0,127}$")

#: ``url`` 允许的 scheme（§3.1：只允许 http / https）。
URL_SCHEMES: tuple[str, ...] = ("http", "https")

#: SQLite INTEGER 的取值范围（超出即写不进库——在编码期就拒绝，不让 500 冒到写路径）。
_INT64_MIN = -(2**63)
_INT64_MAX = 2**63 - 1

_EPOCH_DATE = date(1970, 1, 1)
_EPOCH_DT = datetime(1970, 1, 1, tzinfo=timezone.utc)
_EPOCH_ORDINAL = _EPOCH_DATE.toordinal()

# ══════════════════════════════════════════════════════════════════════
# 稳定机读码 + 异常形态（§3.3）
# ══════════════════════════════════════════════════════════════════════

#: 字段不存在、已归档，或对调用者不可见（``visibility=managers``）。
CODE_UNKNOWN_FIELD = "unknown_field"
#: 类型不匹配（JSON 类型与 ``value_type`` 不符）。
CODE_FIELD_TYPE_MISMATCH = "field_type_mismatch"
#: 枚举外值或约束不满足（超长 / 越界 / pattern / 非法日期 / 非法 url / NaN / Infinity）。
CODE_FIELD_VALUE_NOT_ALLOWED = "field_value_not_allowed"
#: ``required_at`` 检查点缺失必填字段（``details.missing_fields`` 列出缺失字段 key）。
CODE_FIELD_REQUIRED = "field_required"
#: 当前主体没有写权限。
CODE_FIELD_READONLY = "field_readonly"
#: 试图修改字段 ``key``。
CODE_FIELD_KEY_IMMUTABLE = "field_key_immutable"
#: 字段已有值（存在 ``field_values`` 行），试图改 ``value_type``。
CODE_FIELD_TYPE_LOCKED = "field_type_locked"

#: §3.3 全部稳定机读码（M2 映射 HTTP 时按这一组登记，不另起名字）。
ERROR_CODES: frozenset[str] = frozenset(
    {
        CODE_UNKNOWN_FIELD,
        CODE_FIELD_TYPE_MISMATCH,
        CODE_FIELD_VALUE_NOT_ALLOWED,
        CODE_FIELD_REQUIRED,
        CODE_FIELD_READONLY,
        CODE_FIELD_KEY_IMMUTABLE,
        CODE_FIELD_TYPE_LOCKED,
    }
)


class CustomFieldError(ValueError):
    """自定义字段的稳定机读错误（``code`` ∈ :data:`ERROR_CODES`）。

    ``field_key`` 命中时进 ``details``（批量写回 ``409 version_conflict`` 等场景需要
    定位到具体字段）；其余定位信息走 ``**detail`` 进 ``details``。
    """

    def __init__(
        self,
        code: str,
        message: str = "",
        *,
        field_key: str = "",
        **detail: Any,
    ) -> None:
        self.code = str(code or "")
        self.message = message or self.code
        self.field_key = str(field_key or "")
        self.detail: dict[str, Any] = {}
        if self.field_key:
            self.detail["field_key"] = self.field_key
        self.detail.update(detail)
        super().__init__(self.message)

    def to_detail(self) -> dict[str, Any]:
        """``details`` 载荷（不含 message；message 另走错误信封顶层）。"""
        return dict(self.detail)


class CustomFieldDefinitionError(ValueError):
    """字段**定义本身**不合法（配置错误，不是取值错误）。

    例：``value_type`` 不在十一值闭集、``enum_json`` / ``validation_json`` 不是合法 JSON、
    ``max_length`` 为负、``pattern`` 不是合法正则、``min`` > ``max``。
    写侧（M2 定义 API）在保存定义时挡住这类输入 —— 取值校验不负责造定义。
    """


def required_fields_error(missing_fields: Sequence[str], *, message: str = "") -> CustomFieldError:
    """造 ``400 field_required`` 错误（``details.missing_fields``，§3.3；M3 effect 守卫用）。"""
    keys = [str(k) for k in missing_fields]
    return CustomFieldError(
        CODE_FIELD_REQUIRED,
        message or ("必填字段缺失: " + ", ".join(keys) if keys else "必填字段缺失"),
        missing_fields=keys,
    )


def is_valid_key(key: Any) -> bool:
    """``field_defs.key`` 形态判据（§2.1 / §6.4）。"""
    return isinstance(key, str) and KEY_PATTERN.match(key) is not None


# ══════════════════════════════════════════════════════════════════════
# field_def 读取（接受 dict / sqlite3.Row / 对象）
# ══════════════════════════════════════════════════════════════════════


def _def_get(field_def: Any, name: str, default: Any = None) -> Any:
    """从 ``field_def`` 取一列：``Mapping``（dict）→ 下标（``sqlite3.Row``）→ 属性。"""
    if isinstance(field_def, Mapping):
        return field_def.get(name, default)
    try:
        return field_def[name]
    except (KeyError, IndexError, TypeError):
        return getattr(field_def, name, default)


def _field_key(field_def: Any) -> str:
    return str(_def_get(field_def, "key", "") or "")


def value_type_of(field_def: Any) -> str:
    """``field_def`` 的 ``value_type``（不在十一值闭集 ⇒ 定义错误）。"""
    vt = str(_def_get(field_def, "value_type", "") or "").strip()
    if vt not in VALUE_TYPES:
        raise CustomFieldDefinitionError(f"未知 value_type: {vt!r}")
    return vt


def _validation_of(field_def: Any) -> dict[str, Any]:
    raw = _def_get(field_def, "validation_json", None)
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return {}
    if isinstance(raw, Mapping):
        data: Any = raw
    else:
        try:
            data = json.loads(raw)
        except (TypeError, ValueError) as exc:
            raise CustomFieldDefinitionError(f"validation_json 不是合法 JSON: {exc}") from exc
    if not isinstance(data, Mapping):
        raise CustomFieldDefinitionError("validation_json 必须是 JSON 对象")
    return dict(data)


def _enum_values_of(field_def: Any) -> list[str]:
    raw = _def_get(field_def, "enum_json", None)
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return []
    if isinstance(raw, (list, tuple)):
        data: Any = list(raw)
    else:
        try:
            data = json.loads(raw)
        except (TypeError, ValueError) as exc:
            raise CustomFieldDefinitionError(f"enum_json 不是合法 JSON: {exc}") from exc
    if not isinstance(data, list):
        raise CustomFieldDefinitionError("enum_json 必须是数组")
    out: list[str] = []
    for item in data:
        if not isinstance(item, str):
            raise CustomFieldDefinitionError(f"enum_json 元素必须是字符串，实际 {type(item).__name__}")
        out.append(item)
    return out


def _max_length_of(field_def: Any, value_type: str) -> int | None:
    validation = _validation_of(field_def)
    if "max_length" in validation:
        limit = validation["max_length"]
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 0:
            raise CustomFieldDefinitionError(f"validation_json.max_length 必须是非负整数: {limit!r}")
        return int(limit)
    return DEFAULT_MAX_LENGTH.get(value_type)


def _pattern_of(field_def: Any) -> re.Pattern[str] | None:
    validation = _validation_of(field_def)
    if "pattern" not in validation:
        return None
    pattern = validation["pattern"]
    if not isinstance(pattern, str) or not pattern:
        raise CustomFieldDefinitionError(f"validation_json.pattern 必须是非空字符串: {pattern!r}")
    try:
        return re.compile(pattern)
    except re.error as exc:
        raise CustomFieldDefinitionError(f"validation_json.pattern 不是合法正则: {exc}") from exc


def _bounds_of(field_def: Any) -> tuple[Any, Any]:
    """``validation_json`` 的 ``min`` / ``max`` 原始界（缺省 ``None``）。"""
    validation = _validation_of(field_def)
    low = validation.get("min")
    high = validation.get("max")
    return low, high


# ══════════════════════════════════════════════════════════════════════
# 取值解析原语
# ══════════════════════════════════════════════════════════════════════


def _type_mismatch(key: str, value_type: str, value: Any, expected: str) -> CustomFieldError:
    return CustomFieldError(
        CODE_FIELD_TYPE_MISMATCH,
        f"字段 {key or '<unknown>'} 需要 {value_type}（{expected}），实际 {type(value).__name__}",
        field_key=key,
        value_type=value_type,
        actual_type=type(value).__name__,
    )


def _not_allowed(key: str, value_type: str, reason: str, **detail: Any) -> CustomFieldError:
    return CustomFieldError(
        CODE_FIELD_VALUE_NOT_ALLOWED,
        f"字段 {key or '<unknown>'} 的值不合法（{reason}）",
        field_key=key,
        value_type=value_type,
        reason=reason,
        **detail,
    )


def _date_to_epoch_ms(day: date) -> int:
    """``date`` → UTC 00:00 的 epoch 毫秒（整数日序差 × 86_400_000，无浮点误差）。"""
    return (day.toordinal() - _EPOCH_ORDINAL) * 86_400_000


def _datetime_to_epoch_ms(dt: datetime) -> int:
    """带时区 ``datetime`` → UTC epoch 毫秒（亚毫秒截断，纯整数运算）。"""
    delta = dt.astimezone(timezone.utc) - _EPOCH_DT
    return (delta.days * 86_400 + delta.seconds) * 1000 + delta.microseconds // 1000


def _format_epoch_ms(epoch_ms: int) -> str:
    """UTC epoch 毫秒 → 规范 ISO 8601（``YYYY-MM-DDTHH:MM:SS.mmmZ``）。"""
    dt = _EPOCH_DT + timedelta(milliseconds=epoch_ms)
    return dt.strftime("%Y-%m-%dT%H:%M:%S") + f".{dt.microsecond // 1000:03d}Z"


def _parse_date(key: str, value: str) -> date:
    if _DATE_PATTERN.match(value) is None:
        raise _not_allowed(key, VALUE_DATE, "date_format", expected="YYYY-MM-DD")
    try:
        return date.fromisoformat(value)
    except ValueError as exc:
        raise _not_allowed(key, VALUE_DATE, "date_invalid", detail=str(exc)) from exc


def _parse_datetime_ms(key: str, value: str) -> int:
    text = value.strip()
    if not text:
        raise _not_allowed(key, VALUE_DATETIME, "datetime_empty")
    try:
        dt = datetime.fromisoformat(text)
    except ValueError as exc:
        raise _not_allowed(key, VALUE_DATETIME, "datetime_format", detail=str(exc)) from exc
    if dt.tzinfo is None or dt.utcoffset() is None:
        # 不带时区 = 歧义（§3.1「带时区或统一按 UTC」）⇒ 不猜，拒绝
        raise _not_allowed(key, VALUE_DATETIME, "datetime_timezone_required")
    return _datetime_to_epoch_ms(dt)


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


# ══════════════════════════════════════════════════════════════════════
# 单一入口：validate_and_encode（§3.3）
# ══════════════════════════════════════════════════════════════════════

Encoded = tuple[str, "int | float | None", "str | None"]


def validate_and_encode(field_def: Any, value: Any) -> Encoded | None:
    """校验 + 编码：``(value_json, value_num, value_text)``；``value is None`` ⇒ ``None``（清除）。

    Args:
        field_def: 字段定义（dict / ``sqlite3.Row`` / 带同名属性的对象，至少要有
            ``value_type``，以及 ``key`` / ``enum_json`` / ``validation_json``）。
        value: 调用方给的值（JSON 类型）。**只有** ``None`` 表示清除（``value: null``）。

    Returns:
        ``(value_json, value_num, value_text)``；清除时返回 ``None``（空值 = 删行）。

    Raises:
        CustomFieldError: ``field_type_mismatch`` / ``field_value_not_allowed``。
        CustomFieldDefinitionError: 字段定义自身不合法（不是调用方的错）。
    """
    value_type = value_type_of(field_def)
    key = _field_key(field_def)
    if value is None:
        return None
    if value_type in (VALUE_STRING, VALUE_TEXT, VALUE_URL):
        return _encode_text(field_def, value_type, key, value)
    if value_type == VALUE_INTEGER:
        return _encode_integer(field_def, key, value)
    if value_type == VALUE_NUMBER:
        return _encode_number(field_def, key, value)
    if value_type == VALUE_BOOL:
        return _encode_bool(key, value)
    if value_type == VALUE_DATE:
        return _encode_date(field_def, key, value)
    if value_type == VALUE_DATETIME:
        return _encode_datetime(field_def, key, value)
    if value_type == VALUE_ENUM:
        return _encode_enum(field_def, key, value)
    if value_type == VALUE_MULTI_ENUM:
        return _encode_multi_enum(field_def, key, value)
    if value_type == VALUE_USER:
        return _encode_user(field_def, key, value)
    raise CustomFieldDefinitionError(f"未知 value_type: {value_type!r}")  # pragma: no cover


def _encode_text(field_def: Any, value_type: str, key: str, value: Any) -> Encoded:
    if not isinstance(value, str):
        raise _type_mismatch(key, value_type, value, "JSON 字符串")
    limit = _max_length_of(field_def, value_type)
    if limit is not None and len(value) > limit:
        raise _not_allowed(key, value_type, "max_length", max_length=limit, actual_length=len(value))
    if value_type == VALUE_URL:
        if any(ch.isspace() for ch in value):
            raise _not_allowed(key, value_type, "url_whitespace")
        try:
            parts = urlsplit(value)
        except ValueError as exc:
            raise _not_allowed(key, value_type, "url_invalid", detail=str(exc)) from exc
        if parts.scheme.lower() not in URL_SCHEMES:
            raise _not_allowed(key, value_type, "url_scheme", allowed=list(URL_SCHEMES))
        if not parts.netloc:
            raise _not_allowed(key, value_type, "url_host_required")
    pattern = _pattern_of(field_def)
    if pattern is not None and pattern.fullmatch(value) is None:
        raise _not_allowed(key, value_type, "pattern")
    return dumps_canonical(value), None, value


def _encode_integer(field_def: Any, key: str, value: Any) -> Encoded:
    if isinstance(value, bool) or not isinstance(value, int):
        raise _type_mismatch(key, VALUE_INTEGER, value, "整数，不接受字符串 / 浮点 / 布尔")
    if value < _INT64_MIN or value > _INT64_MAX:
        raise _not_allowed(key, VALUE_INTEGER, "out_of_range")
    low, high = _bounds_of(field_def)
    for bound, label in ((low, "min"), (high, "max")):
        if bound is None:
            continue
        if isinstance(bound, bool) or not isinstance(bound, int):
            raise CustomFieldDefinitionError(f"validation_json.{label} 必须是整数: {bound!r}")
    if low is not None and value < low:
        raise _not_allowed(key, VALUE_INTEGER, "min", min=low)
    if high is not None and value > high:
        raise _not_allowed(key, VALUE_INTEGER, "max", max=high)
    return dumps_canonical(value), value, None


def _encode_number(field_def: Any, key: str, value: Any) -> Encoded:
    if not _is_number(value):
        raise _type_mismatch(key, VALUE_NUMBER, value, "数值，不接受字符串 / 布尔")
    try:
        number = float(value)
    except OverflowError as exc:
        raise _not_allowed(key, VALUE_NUMBER, "out_of_range") from exc
    if not math.isfinite(number):
        # NaN / Infinity / -Infinity：JSON 里没有这三个值（§3.1「有限小数」）
        raise _not_allowed(key, VALUE_NUMBER, "not_finite")
    low, high = _bounds_of(field_def)
    for bound, label in ((low, "min"), (high, "max")):
        if bound is None:
            continue
        if not _is_number(bound) or not math.isfinite(float(bound)):
            raise CustomFieldDefinitionError(f"validation_json.{label} 必须是有限数值: {bound!r}")
    if low is not None and number < float(low):
        raise _not_allowed(key, VALUE_NUMBER, "min", min=float(low))
    if high is not None and number > float(high):
        raise _not_allowed(key, VALUE_NUMBER, "max", max=float(high))
    # 归一化成 float：3 与 3.0 是同一语义值 ⇒ 同一编码（value_json 稳定）
    return dumps_canonical(number), number, None


def _encode_bool(key: str, value: Any) -> Encoded:
    if not isinstance(value, bool):
        # true ≠ 1：数字（含 0/1）与字符串 "true" 一律拒绝
        raise _type_mismatch(key, VALUE_BOOL, value, "JSON 布尔 true / false")
    return dumps_canonical(value), (1 if value else 0), None


def _encode_date(field_def: Any, key: str, value: Any) -> Encoded:
    if not isinstance(value, str):
        raise _type_mismatch(key, VALUE_DATE, value, "YYYY-MM-DD 字符串")
    day = _parse_date(key, value)
    epoch_ms = _date_to_epoch_ms(day)
    low, high = _bounds_of(field_def)
    if low is not None:
        if not isinstance(low, str):
            raise CustomFieldDefinitionError(f"validation_json.min 必须是 YYYY-MM-DD 字符串: {low!r}")
        if epoch_ms < _date_to_epoch_ms(_parse_date(key, low)):
            raise _not_allowed(key, VALUE_DATE, "min", min=low)
    if high is not None:
        if not isinstance(high, str):
            raise CustomFieldDefinitionError(f"validation_json.max 必须是 YYYY-MM-DD 字符串: {high!r}")
        if epoch_ms > _date_to_epoch_ms(_parse_date(key, high)):
            raise _not_allowed(key, VALUE_DATE, "max", max=high)
    return dumps_canonical(day.isoformat()), epoch_ms, None


def _encode_datetime(field_def: Any, key: str, value: Any) -> Encoded:
    if not isinstance(value, str):
        raise _type_mismatch(key, VALUE_DATETIME, value, "ISO 8601 字符串（带时区）")
    epoch_ms = _parse_datetime_ms(key, value)
    low, high = _bounds_of(field_def)
    for bound, label, cmp in ((low, "min", -1), (high, "max", 1)):
        if bound is None:
            continue
        if not isinstance(bound, str):
            raise CustomFieldDefinitionError(f"validation_json.{label} 必须是 ISO 8601 字符串: {bound!r}")
        bound_ms = _parse_datetime_ms(key, bound)
        if (cmp < 0 and epoch_ms < bound_ms) or (cmp > 0 and epoch_ms > bound_ms):
            raise _not_allowed(key, VALUE_DATETIME, label, **{label: bound})
    return dumps_canonical(_format_epoch_ms(epoch_ms)), epoch_ms, None


def _encode_enum(field_def: Any, key: str, value: Any) -> Encoded:
    if not isinstance(value, str):
        raise _type_mismatch(key, VALUE_ENUM, value, "枚举字符串")
    allowed = _enum_values_of(field_def)
    if value not in allowed:
        raise _not_allowed(key, VALUE_ENUM, "enum_not_allowed")
    return dumps_canonical(value), None, value


def _encode_multi_enum(field_def: Any, key: str, value: Any) -> Encoded:
    if not isinstance(value, list):
        raise _type_mismatch(key, VALUE_MULTI_ENUM, value, "枚举数组")
    allowed = set(_enum_values_of(field_def))
    picked: list[str] = []
    for item in value:
        if not isinstance(item, str):
            raise _type_mismatch(key, VALUE_MULTI_ENUM, item, "数组元素必须是字符串")
        if item not in allowed:
            raise _not_allowed(key, VALUE_MULTI_ENUM, "enum_not_allowed")
        if item not in picked:  # 去重，保持首次出现的顺序（§3.2「数组保持输入顺序」）
            picked.append(item)
    encoded = dumps_canonical(picked)
    return encoded, None, encoded


def _encode_user(field_def: Any, key: str, value: Any) -> Encoded:
    if not isinstance(value, str):
        raise _type_mismatch(key, VALUE_USER, value, "uid 字符串")
    if USER_ID_PATTERN.match(value) is None:
        raise _not_allowed(key, VALUE_USER, "user_format")
    limit = _max_length_of(field_def, VALUE_USER)
    if limit is not None and len(value) > limit:
        raise _not_allowed(key, VALUE_USER, "max_length", max_length=limit, actual_length=len(value))
    return dumps_canonical(value), None, value


# ══════════════════════════════════════════════════════════════════════
# 读侧：decode（只验形状，不重跑约束）
# ══════════════════════════════════════════════════════════════════════


def decode(field_def: Any, value_json: Any) -> Any:
    """把稳定编码 ``value_json`` 解成当前值（读投影 / 历史回放 / 条件投影共用）。

    - ``value_json`` 为 ``None``（或空串）⇒ ``None``（无值 / 已清除）。
    - 只校验**形状**（能否解析成该类型的值）；**不重跑**枚举 / 长度 / ``min`` / ``max``
      约束 —— 历史值不因定义后续收紧而读不出来。
    - 形状不符（坏编码）⇒ ``CustomFieldError(field_type_mismatch)``（读侧要兜就自己兜）。
    """
    if value_json is None:
        return None
    if isinstance(value_json, str) and not value_json.strip():
        return None
    value_type = value_type_of(field_def)
    key = _field_key(field_def)
    if not isinstance(value_json, str):
        raise CustomFieldError(
            CODE_FIELD_TYPE_MISMATCH,
            f"字段 {key or '<unknown>'} 的 value_json 不是字符串",
            field_key=key,
            value_type=value_type,
        )
    try:
        data = json.loads(value_json)
    except ValueError as exc:
        raise CustomFieldError(
            CODE_FIELD_TYPE_MISMATCH,
            f"字段 {key or '<unknown>'} 的 value_json 不是合法 JSON",
            field_key=key,
            value_type=value_type,
            detail=str(exc),
        ) from exc

    def bad(expected: str) -> CustomFieldError:
        return CustomFieldError(
            CODE_FIELD_TYPE_MISMATCH,
            f"字段 {key or '<unknown>'} 的编码值不是 {value_type}（{expected}）",
            field_key=key,
            value_type=value_type,
        )

    if value_type == VALUE_INTEGER:
        if isinstance(data, bool) or not isinstance(data, int):
            raise bad("整数")
        return data
    if value_type == VALUE_NUMBER:
        if not _is_number(data):
            raise bad("数值")
        return float(data)
    if value_type == VALUE_BOOL:
        if not isinstance(data, bool):
            raise bad("布尔")
        return data
    if value_type == VALUE_MULTI_ENUM:
        if not isinstance(data, list) or not all(isinstance(item, str) for item in data):
            raise bad("字符串数组")
        return list(data)
    # string / text / date / datetime / enum / user / url：JSON 字符串
    if not isinstance(data, str):
        raise bad("字符串")
    return data


# ══════════════════════════════════════════════════════════════════════
# 过滤侧：canonical_filter_value（M5 复用）
# ══════════════════════════════════════════════════════════════════════


def canonical_filter_value(field_def: Any, value: Any) -> tuple[str, Any]:
    """把过滤 literal 规范成 ``(索引列名, 可比较值)``（§4.1 / §4.2 的取值口径）。

    - 数值 / 日期 / 日期时间 / 布尔 ⇒ ``("value_num", 相对值)``：``date`` / ``datetime``
      给 UTC epoch 毫秒，``bool`` 给 0/1（与写入侧同一编码，比较不留隐式转换）。
    - ``string`` / ``text`` / ``enum`` / ``user`` / ``url`` ⇒ ``("value_text", 字符串)``。
    - ``multi_enum`` ⇒ ``("value_json", 值)``：
      标量 literal ⇒ 单个枚举字符串（「任一命中」）；列表 literal ⇒ 去重去序后的枚举列表
      （「全部包含」）。包含过滤走 JSON1 ``json_each(value_json)``。
    - ``None`` 不是合法 literal（存在性用 ``exists`` 表达）⇒ ``field_value_not_allowed``。
    """
    if value is None:
        raise _not_allowed(
            _field_key(field_def),
            str(_def_get(field_def, "value_type", "") or ""),
            "filter_literal_none",
        )
    value_type = value_type_of(field_def)
    column = FILTER_COLUMNS[value_type]
    if value_type == VALUE_MULTI_ENUM:
        key = _field_key(field_def)
        if isinstance(value, list):
            encoded = validate_and_encode(field_def, value)
            assert encoded is not None  # value is not None ⇒ 必为三元组
            return column, json.loads(encoded[0])
        if not isinstance(value, str):
            raise _type_mismatch(key, VALUE_MULTI_ENUM, value, "枚举字符串或枚举数组")
        if value not in _enum_values_of(field_def):
            raise _not_allowed(key, VALUE_MULTI_ENUM, "enum_not_allowed")
        return column, value
    encoded = validate_and_encode(field_def, value)
    assert encoded is not None  # value is not None ⇒ 必为三元组
    value_json, value_num, value_text = encoded
    if column == COLUMN_VALUE_NUM:
        return column, value_num
    return column, value_text


def is_sortable(field_def: Any) -> bool:
    """该字段能否作为排序键（§4.3：只有 ``integer`` / ``number`` / ``date`` / ``datetime``）。"""
    return value_type_of(field_def) in SORTABLE_VALUE_TYPES


# ══════════════════════════════════════════════════════════════════════
# 定义更新守卫（纯函数；M2 定义 API 接 HTTP）
# ══════════════════════════════════════════════════════════════════════


def check_definition_update(
    field_def: Any,
    *,
    key: Any = None,
    value_type: Any = None,
    has_values: bool = False,
) -> None:
    """字段定义更新的稳定错误码检查（§2.1 文档级约束 / §6.1）。

    - 试图改 ``key`` ⇒ ``field_key_immutable``；
    - 已有 ``field_values`` 行（``has_values=True``）却改 ``value_type`` ⇒ ``field_type_locked``；
    - ``key`` / ``value_type`` 与现值相同 ⇒ 放行（同值更新不算改）。

    ``has_values`` 由调用方按库事实判断（本模块不碰库）；M2 映射成 400 / 409。
    """
    current_key = _field_key(field_def)
    if key is not None and str(key) != current_key:
        raise CustomFieldError(
            CODE_FIELD_KEY_IMMUTABLE,
            f"字段 key 不可变（当前 {current_key!r}）",
            field_key=current_key,
        )
    current_type = value_type_of(field_def)
    if value_type is not None and str(value_type) != current_type:
        if has_values:
            raise CustomFieldError(
                CODE_FIELD_TYPE_LOCKED,
                f"字段已有取值，value_type 不可变（当前 {current_type!r}）",
                field_key=current_key,
                value_type=current_type,
            )
