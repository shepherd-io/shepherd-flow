"""内核事件订阅策略 · Kernel-side event subscription policy（0.5.0 · #317 4B）.

真源：

- ``docs/design/api-and-state-integrity.md`` §10.2（订阅定义）
- ``docs/contracts/api-v1.yaml``（``Subscription`` / ``/v1/projects/{projectId}/subscriptions*``）
- ``src/shepherd/migrations/059_event_subscriptions.sql``（表契约）

边界（D3 / D4）：内核**只存订阅策略** —— 谁订阅、订阅哪些事件、过滤条件、
``mode``（``notify`` / ``wake``）、``state``（``active`` / ``paused``）、``epoch``。
投递游标 / 已发记录 / 通道目标都在 notify 桥（4C 的 ``notify.db``），这里一律不存。

模式语义与 4A 项目事件流读面（``flow/events.py``）同源：``*`` 任意串、``?`` 单字符、
其余按字面；SQL LIKE 的 ASCII 大小写不敏感也一并沿用（详见 :func:`pattern_matches`）。
"""

from __future__ import annotations

import json
import re
import sqlite3
from typing import Any, Mapping, Sequence

#: 订阅模式（创建后不可变）。
MODE_NOTIFY = "notify"
MODE_WAKE = "wake"
MODES: tuple[str, ...] = (MODE_NOTIFY, MODE_WAKE)
DEFAULT_MODE = MODE_NOTIFY

#: 订阅状态。
STATE_ACTIVE = "active"
STATE_PAUSED = "paused"
STATES: tuple[str, ...] = (STATE_ACTIVE, STATE_PAUSED)

#: 初始 epoch（只有 reset-cursor 才 +1）。
INITIAL_EPOCH = 1

#: 对外投影的字段（响应只给策略字段；桥的游标 / 目标不在这里，也永远不进内核库）。
SUBSCRIPTION_FIELDS: tuple[str, ...] = (
    "id",
    "project_id",
    "subscriber_uid",
    "event_types",
    "filters",
    "mode",
    "state",
    "epoch",
    "created_by",
    "created_at_ms",
    "updated_at_ms",
)

#: 事件审计的资源类型（``domain_events.resource_type``）。
RESOURCE_TYPE = "subscription"

#: 事件名（写命令审计流水）。
ACTION_CREATED = "subscription.created"
ACTION_UPDATED = "subscription.updated"
ACTION_PAUSED = "subscription.paused"
ACTION_RESUMED = "subscription.resumed"
ACTION_CURSOR_RESET = "subscription.cursor_reset"
ACTION_DELETED = "subscription.deleted"

# ── 校验限制（设计 §1 / §2；超限一律 400，不静默丢弃）──────────────────────
EVENT_TYPE_MAX_ITEMS = 50
EVENT_TYPE_MAX_LEN = 128
FILTER_RESOURCE_TYPES_MAX_ITEMS = 20
FILTER_PAYLOAD_MAX_KEYS = 20
FILTER_KEY_MAX_LEN = 64
FILTER_STRING_MAX_LEN = 256

#: 允许的 event_type 模式字符：字母数字 + ``_ . - :`` 与 glob ``* ?``。
#: 不含空白 / 控制字符 / 通配 SQL 语法 —— 模式始终是绑定参数值，不拼 SQL。
_EVENT_TYPE_PATTERN = re.compile(r"^[A-Za-z0-9_.\-:*?]+$")

#: 稳定错误码（值域与 ``api/errors.py`` / 契约 enum 一一对应）。
CODE_SUBSCRIPTION_NOT_FOUND = "subscription_not_found"
CODE_SUBSCRIPTION_MODE_IMMUTABLE = "subscription_mode_immutable"
CODE_SUBSCRIPTION_ACCESS_DENIED = "subscription_access_denied"
CODE_WAKE_OWNER_REQUIRED = "wake_owner_required"
CODE_WAKE_REQUIRES_AGENT = "wake_requires_agent"
CODE_INVALID_EVENT_TYPES = "invalid_event_types"
CODE_INVALID_FILTERS = "invalid_filters"


class SubscriptionValidationError(ValueError):
    """订阅字段校验失败（携带稳定错误码与可读 reason）。"""

    def __init__(self, code: str, reason: str, message: str = "") -> None:
        super().__init__(message or reason)
        self.code = code
        self.reason = reason
        self.message = message or reason


# ── event_types ──────────────────────────────────────────────────────────


def normalize_event_types(raw: Any) -> list[str]:
    """校验并规范化 ``event_types``（去重保序）。

    规则（设计 §1）：非空字符串数组；元素是 ``domain_events.action`` 的 glob
    模式（``*`` / ``?`` / 精确值）；每项 ≤128 字符、最多 50 项；去重后保存。
    任何不合规 ⇒ :class:`SubscriptionValidationError`（``invalid_event_types``），
    **不**静默丢项。
    """
    if not isinstance(raw, (list, tuple)):
        raise SubscriptionValidationError(
            CODE_INVALID_EVENT_TYPES, "not_array", "event_types 必须是字符串数组"
        )
    if not raw:
        raise SubscriptionValidationError(
            CODE_INVALID_EVENT_TYPES, "empty_array", "event_types 不能为空"
        )
    if len(raw) > EVENT_TYPE_MAX_ITEMS:
        raise SubscriptionValidationError(
            CODE_INVALID_EVENT_TYPES,
            "too_many_items",
            f"event_types 最多 {EVENT_TYPE_MAX_ITEMS} 项",
        )
    seen: set[str] = set()
    ordered: list[str] = []
    for index, item in enumerate(raw):
        if not isinstance(item, str):
            raise SubscriptionValidationError(
                CODE_INVALID_EVENT_TYPES,
                "item_not_string",
                f"event_types[{index}] 必须是字符串",
            )
        text = item.strip()
        if not text:
            raise SubscriptionValidationError(
                CODE_INVALID_EVENT_TYPES,
                "empty_item",
                f"event_types[{index}] 不能为空串",
            )
        if len(text) > EVENT_TYPE_MAX_LEN:
            raise SubscriptionValidationError(
                CODE_INVALID_EVENT_TYPES,
                "item_too_long",
                f"event_types[{index}] 超过 {EVENT_TYPE_MAX_LEN} 字符",
            )
        if not _EVENT_TYPE_PATTERN.match(text):
            raise SubscriptionValidationError(
                CODE_INVALID_EVENT_TYPES,
                "invalid_pattern",
                f"event_types[{index}] 含不允许的字符（只允许字母数字 _ . - : 与 * ?）",
            )
        if text not in seen:
            seen.add(text)
            ordered.append(text)
    return ordered


# ── filters ──────────────────────────────────────────────────────────────


def normalize_filters(raw: Any) -> dict[str, Any]:
    """校验并规范化 ``filters``（初版只有 ``resource_types`` 与 ``payload``）。

    规则（设计 §2）：

    - 顶层只允许 ``resource_types`` / ``payload``；未知键 ⇒ 400；
    - ``resource_types``：字符串数组，≤20 项，每项非空字符串 ≤256 字符；
    - ``payload``：对象，≤20 键，键非空字符串 ≤64 字符，值必须是**顶层标量**
      （字符串 ≤256 字符 / 数字 / 布尔）；``null`` / 数组 / 嵌套对象一律拒；
    - ``{}`` 表示不过滤（``filters_json`` 存 ``{}``）。

    任何不合规 ⇒ :class:`SubscriptionValidationError`（``invalid_filters``）。
    """
    if not isinstance(raw, Mapping):
        raise SubscriptionValidationError(
            CODE_INVALID_FILTERS, "not_object", "filters 必须是对象"
        )
    unknown = sorted(set(raw) - {"resource_types", "payload"})
    if unknown:
        raise SubscriptionValidationError(
            CODE_INVALID_FILTERS,
            "unknown_filter_key",
            f"filters 出现未知键：{unknown[0]}",
        )
    out: dict[str, Any] = {}
    if "resource_types" in raw:
        value = raw["resource_types"]
        if not isinstance(value, (list, tuple)):
            raise SubscriptionValidationError(
                CODE_INVALID_FILTERS,
                "resource_types_not_array",
                "filters.resource_types 必须是字符串数组",
            )
        if not value:
            raise SubscriptionValidationError(
                CODE_INVALID_FILTERS,
                "resource_types_empty",
                "filters.resource_types 不能为空数组（不过滤请省略该键）",
            )
        if len(value) > FILTER_RESOURCE_TYPES_MAX_ITEMS:
            raise SubscriptionValidationError(
                CODE_INVALID_FILTERS,
                "resource_types_too_many",
                f"filters.resource_types 最多 {FILTER_RESOURCE_TYPES_MAX_ITEMS} 项",
            )
        types: list[str] = []
        for index, item in enumerate(value):
            if not isinstance(item, str):
                raise SubscriptionValidationError(
                    CODE_INVALID_FILTERS,
                    "resource_type_not_string",
                    f"filters.resource_types[{index}] 必须是字符串",
                )
            text = item.strip()
            if not text:
                raise SubscriptionValidationError(
                    CODE_INVALID_FILTERS,
                    "resource_type_empty",
                    f"filters.resource_types[{index}] 不能为空串",
                )
            if len(text) > FILTER_STRING_MAX_LEN:
                raise SubscriptionValidationError(
                    CODE_INVALID_FILTERS,
                    "resource_type_too_long",
                    f"filters.resource_types[{index}] 超过 {FILTER_STRING_MAX_LEN} 字符",
                )
            types.append(text)
        out["resource_types"] = types
    if "payload" in raw:
        value = raw["payload"]
        if not isinstance(value, Mapping):
            raise SubscriptionValidationError(
                CODE_INVALID_FILTERS,
                "payload_not_object",
                "filters.payload 必须是对象",
            )
        if len(value) > FILTER_PAYLOAD_MAX_KEYS:
            raise SubscriptionValidationError(
                CODE_INVALID_FILTERS,
                "payload_too_many_keys",
                f"filters.payload 最多 {FILTER_PAYLOAD_MAX_KEYS} 个键",
            )
        payload: dict[str, Any] = {}
        for key, expected in value.items():
            if not isinstance(key, str) or not key.strip():
                raise SubscriptionValidationError(
                    CODE_INVALID_FILTERS,
                    "payload_key_empty",
                    "filters.payload 的键必须是非空字符串",
                )
            if len(key) > FILTER_KEY_MAX_LEN:
                raise SubscriptionValidationError(
                    CODE_INVALID_FILTERS,
                    "payload_key_too_long",
                    f"filters.payload 键超过 {FILTER_KEY_MAX_LEN} 字符",
                )
            if expected is None or isinstance(expected, (list, tuple, dict, set)):
                raise SubscriptionValidationError(
                    CODE_INVALID_FILTERS,
                    "payload_value_not_scalar",
                    f"filters.payload.{key} 只接受顶层标量（字符串 / 数字 / 布尔）",
                )
            if isinstance(expected, str):
                if len(expected) > FILTER_STRING_MAX_LEN:
                    raise SubscriptionValidationError(
                        CODE_INVALID_FILTERS,
                        "payload_value_too_long",
                        f"filters.payload.{key} 超过 {FILTER_STRING_MAX_LEN} 字符",
                    )
            elif isinstance(expected, float) and expected != expected:
                # NaN 不参与「精确相等」匹配，且 JSON 里没有它的位置
                raise SubscriptionValidationError(
                    CODE_INVALID_FILTERS,
                    "payload_value_not_finite",
                    f"filters.payload.{key} 不是有限数字",
                )
            elif not isinstance(expected, (int, float, bool)):
                raise SubscriptionValidationError(
                    CODE_INVALID_FILTERS,
                    "payload_value_not_scalar",
                    f"filters.payload.{key} 只接受顶层标量（字符串 / 数字 / 布尔）",
                )
            payload[key] = expected
        out["payload"] = payload
    return out


def dumps_filters(filters: Mapping[str, Any]) -> str:
    """规范化 filters 的存储形态（确定性键序，便于逐字比对与索引）。"""
    return json.dumps(dict(filters), ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def loads_filters(text: str) -> dict[str, Any]:
    """从 ``filters_json`` 读回（坏值 / 非对象 ⇒ ``{}``，读侧不 500）。"""
    try:
        value = json.loads(text or "{}")
    except (TypeError, ValueError):
        return {}
    return dict(value) if isinstance(value, dict) else {}


def dumps_event_types(patterns: Sequence[str]) -> str:
    return json.dumps(list(patterns), ensure_ascii=False, separators=(",", ":"))


def loads_event_types(text: str) -> list[str]:
    try:
        value = json.loads(text or "[]")
    except (TypeError, ValueError):
        return []
    if not isinstance(value, list):
        return []
    return [str(item) for item in value if isinstance(item, str)]


# ── 匹配语义（与 4A 读面同源）────────────────────────────────────────────


def _like_to_regex(pattern: str) -> re.Pattern[str]:
    """把 action glob 翻成正则：``*`` → ``.*``、``?`` → ``.``，其余按字面。

    与 ``flow/events.py::_action_like`` 的 SQL LIKE 语义同源（那边是把 ``*`` →
    ``%`` / ``?`` → ``_`` 并转义 ``%`` ``_``）；SQLite 的 ``LIKE`` 对 ASCII 字母
    大小写不敏感，所以这里也带 ``IGNORECASE`` —— 两边不能各说各话。
    """
    parts: list[str] = []
    for char in str(pattern or ""):
        if char == "*":
            parts.append(".*")
        elif char == "?":
            parts.append(".")
        else:
            parts.append(re.escape(char))
    return re.compile("(?is)^" + "".join(parts) + "$")


def pattern_matches(pattern: str, action: str) -> bool:
    """单个 action 是否命中某条 glob 模式（4A 读面同一语义）。"""
    return _like_to_regex(pattern).match(str(action or "")) is not None


def matches_filters(
    *,
    resource_type: str,
    payload: Mapping[str, Any] | None,
    filters: Mapping[str, Any] | None,
) -> bool:
    """事件是否通过 ``filters``（``resource_types`` 与 ``payload`` 取 AND）。

    ``resource_types`` 沿用事件存储的别名兼容：``story`` / ``issue`` 视为同一族。
    ``payload`` 做顶层**精确相等**比较（键缺失即不匹配；不做嵌套 / 正则 / 表达式）。
    这是内核侧给桥（4C）的参考语义，纯函数、不查库。
    """
    if not filters:
        return True
    types = filters.get("resource_types")
    if isinstance(types, (list, tuple)) and types:
        wanted = {str(item) for item in types}
        actual = str(resource_type or "")
        family = {"story", "issue"} if actual in {"story", "issue"} else {actual}
        if not (wanted & family):
            return False
    expected = filters.get("payload")
    if isinstance(expected, Mapping) and expected:
        actual_payload = payload if isinstance(payload, Mapping) else {}
        for key, value in expected.items():
            if key not in actual_payload or actual_payload[key] != value:
                return False
    return True


# ── 表行 → 对外对象 ───────────────────────────────────────────────────────


def row_to_subscription(row: sqlite3.Row | Mapping[str, Any]) -> dict[str, Any]:
    """``event_subscriptions`` 表行 → 契约 ``Subscription`` 对象（**只给策略字段**）。"""
    keys = set(row.keys()) if hasattr(row, "keys") else set(dict(row))
    get: Any
    if isinstance(row, sqlite3.Row):
        get = lambda name, default="": row[name] if name in keys else default  # noqa: E731
    else:
        data = dict(row)
        get = lambda name, default="": data.get(name, default)  # noqa: E731
    filters_text = str(get("filters_json", "{}") or "{}")
    return {
        "id": str(get("id", "") or ""),
        "project_id": str(get("project_id", "") or ""),
        "subscriber_uid": str(get("subscriber_uid", "") or ""),
        "event_types": loads_event_types(str(get("event_types", "[]") or "[]")),
        "filters": loads_filters(filters_text),
        "mode": str(get("mode", "") or "") or DEFAULT_MODE,
        "state": str(get("state", "") or "") or STATE_ACTIVE,
        "epoch": int(get("epoch", INITIAL_EPOCH) or 0),
        "created_by": str(get("created_by", "") or ""),
        "created_at_ms": int(get("created_at_ms", 0) or 0),
        "updated_at_ms": int(get("updated_at_ms", 0) or 0),
    }
