"""事件自动化 · 规则模型常量与完整校验（0.7.0 · #432 M0）。

真源：`docs/design/event-automation.md` §5.1（字段）/ §5.2（规则校验）/ §9.1（run 字段）。

本模块是 M0 规则校验的**唯一入口**：

- :func:`validate_rule_input` —— 创建 / 修改规则的完整校验（trigger → condition →
  actions → 0.6 引用），失败一律抛 :class:`~shepherd.flow.automation_errors.AutomationRuleError`
  （code ``automation_rule_invalid`` + 稳定 ``reason``），不落库（§5.2）。
- :func:`validate_trigger` / :func:`validate_condition`（委托
  :mod:`shepherd.flow.automation_condition`）/ :func:`validate_actions`（委托
  :mod:`shepherd.flow.automation_actions`）可单独调用，便于 M1 写侧给出精确字段错误。
- M0 **不写 API / CLI / runner**：没有任何写库函数。这里只给纯函数 + 表名 / 字段名
  常量 + 存储序列化（确定性 JSON），M1 的写命令按这些函数校验后自行落库。

校验口径（§5.2 逐条）：

1. ``trigger.events``：非空数组、1–20 项；格式与订阅 event_types 一致（字母数字 +
   ``_ . - :`` 与 glob ``* ?``）；精确事件必须已登记在 v1 事件目录；glob 必须至少
   匹配一个目录事件；去重保序。
2. ``condition``：结构化谓词树；只允许 ``all`` / ``any`` / ``not`` 与叶子
   ``{"path","op","value"}``；深度 ≤5、节点 ≤50；未知字段拒绝；空对象 ``{}`` = true。
3. ``actions``：非空数组、1–10 项；类型属于闭集；参数闭集字段、未知字段拒绝；
   总序列化大小 ≤32KB。
4. 引用校验：状态 / 角色存在且未删除、版本属于本项目且未归档、成员资格、自定义字段
   已启用 —— 走可注入的 :class:`~shepherd.flow.automation_refs.ReferenceChecker`
   （M0 不传 ⇒ 只做静态形状校验；M1 传 :class:`ProjectReferenceChecker`）。
5. ``enabled`` 0→1 时清 ``disabled_reason`` / ``consecutive_failures`` 并刷新
   ``start_after_event_id``、写 ``automation.rule_*`` 审计事件 —— 这些是 **M1 写命令**
   的事务内动作，M0 只把字段 / 事件名定死在常量里（见下）。
"""

from __future__ import annotations

import re
import secrets
import sqlite3
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from shepherd.flow.automation_actions import validate_actions
from shepherd.flow.automation_condition import validate_condition
from shepherd.flow.automation_errors import AutomationRuleError, dumps_canonical, loads_json
from shepherd.flow.automation_events import (
    EVENT_ACTIONS,
    matching_event_types,
)
from shepherd.flow.automation_refs import ReferenceChecker, validate_references
from shepherd.flow.subscriptions import EVENT_TYPE_MAX_LEN

# ── 表名 / 固定键（067 迁移的契约名）────────────────────────────────────
TABLE_RULES = "automation_rules"
TABLE_RUNS = "automation_runs"
TABLE_RUNNER_STATE = "automation_runner_state"
TABLE_RUNNER_LEASE = "automation_runner_lease"

#: Runner 游标行主键（embedded / standalone 共用同一行）。
RUNNER_NAME = "automation"
#: Runner 单活租约名（embedded / standalone 共用同一租约，§3.4）。
RUNNER_LEASE_NAME = "automation"

# ── id 形状（§5.1 / §9.1：服务端生成）──────────────────────────────────
RULE_ID_PREFIX = "rule_"
RUN_ID_PREFIX = "run_"
_ID_HEX_BYTES = 8  # token_hex(8) = 16 位 hex
RULE_ID_RE = re.compile(r"^rule_[0-9a-f]{16}$")
RUN_ID_RE = re.compile(r"^run_[0-9a-f]{16}$")

# ── 字段上限（§5.1）────────────────────────────────────────────────────
NAME_MAX_LEN = 120
DESCRIPTION_MAX_LEN = 500

# ── Trigger 上限（§5.1 / §5.2）─────────────────────────────────────────
TRIGGER_EVENTS_MIN = 1
TRIGGER_EVENTS_MAX = 20

#: 允许的 trigger 事件模式字符：字母数字 + ``_ . - :`` 与 glob ``* ?``
#: （与 ``subscriptions._EVENT_TYPE_PATTERN`` 逐字同源；由测试钉住 parity）。
EVENT_PATTERN_RE = re.compile(r"^[A-Za-z0-9_.\-:*?]+$")

# ── 规则字段（§5.1）────────────────────────────────────────────────────
RULE_FIELDS: tuple[str, ...] = (
    "id",
    "project_id",
    "name",
    "description",
    "enabled",
    "rule_revision",
    "trigger_json",
    "condition_json",
    "actions_json",
    "start_after_event_id",
    "disabled_reason",
    "consecutive_failures",
    "created_by",
    "created_at_ms",
    "updated_by",
    "updated_at_ms",
    "deleted_at_ms",
)
#: 创建 / 修改规则时**请求体**允许的键（服务端生成字段不在其中）。
RULE_INPUT_FIELDS: tuple[str, ...] = (
    "name",
    "description",
    "enabled",
    "trigger",
    "condition",
    "actions",
)

# ── Run 状态（§9.1）────────────────────────────────────────────────────
RUN_STATUS_SUCCEEDED = "succeeded"
RUN_STATUS_FAILED = "failed"
RUN_STATUSES: tuple[str, ...] = (RUN_STATUS_SUCCEEDED, RUN_STATUS_FAILED)

# ── 自动停用（§10）─────────────────────────────────────────────────────
DEFAULT_CONSECUTIVE_FAILURE_LIMIT = 5
DISABLED_REASON_TOO_MANY_FAILURES = "too_many_failures"

# ── 审计事件名（§5.2 / §8.1；M1 写命令写进 domain_events）───────────────
RESOURCE_TYPE_AUTOMATION_RULE = "automation_rule"
ACTION_RULE_CREATED = "automation.rule_created"
ACTION_RULE_UPDATED = "automation.rule_updated"
ACTION_RULE_ENABLED = "automation.rule_enabled"
ACTION_RULE_DISABLED = "automation.rule_disabled"
ACTION_RULE_DELETED = "automation.rule_deleted"
#: ``notify`` 动作产生的内核事件名（§7.2；M3 产生，只写事件账本）。
ACTION_NOTIFY_REQUESTED = "automation.notify_requested"


def _fail(reason: str, message: str, *, field: str, **detail: Any) -> AutomationRuleError:
    return AutomationRuleError(reason, message, field=field, **detail)


# ── id 生成 / 判定 ──────────────────────────────────────────────────────

def new_rule_id() -> str:
    """服务端生成规则 id（``rule_<16 hex>``；不接受外部指定，§5.1）。"""
    return f"{RULE_ID_PREFIX}{secrets.token_hex(_ID_HEX_BYTES)}"


def new_run_id() -> str:
    """服务端生成 run id（``run_<16 hex>``，§9.1）。"""
    return f"{RUN_ID_PREFIX}{secrets.token_hex(_ID_HEX_BYTES)}"


def is_rule_id(value: Any) -> bool:
    return isinstance(value, str) and bool(RULE_ID_RE.match(value))


def is_run_id(value: Any) -> bool:
    return isinstance(value, str) and bool(RUN_ID_RE.match(value))


# ── trigger ─────────────────────────────────────────────────────────────

def validate_trigger(raw: Any) -> dict[str, Any]:
    """校验 ``trigger``：``{"events": [...]}``（1–20 个已登记事件 / 命中目录的 glob）。"""
    if not isinstance(raw, Mapping):
        raise _fail("trigger_not_object", "trigger 必须是对象", field="trigger")
    unknown = sorted(set(raw) - {"events"})
    if unknown:
        raise _fail(
            "unknown_trigger_field",
            f"trigger 出现未知字段：{unknown[0]}",
            field=f"trigger.{unknown[0]}",
        )
    if "events" not in raw:
        raise _fail("trigger_events_missing", "trigger 缺少 events", field="trigger.events")
    events = raw["events"]
    if not isinstance(events, (list, tuple)):
        raise _fail(
            "trigger_events_not_array",
            "trigger.events 必须是字符串数组",
            field="trigger.events",
        )
    if not events:
        raise _fail("trigger_events_empty", "trigger.events 不能为空", field="trigger.events")
    if len(events) > TRIGGER_EVENTS_MAX:
        raise _fail(
            "trigger_events_too_many",
            f"trigger.events 最多 {TRIGGER_EVENTS_MAX} 项",
            field="trigger.events",
            max_items=TRIGGER_EVENTS_MAX,
        )
    ordered: list[str] = []
    seen: set[str] = set()
    for index, item in enumerate(events):
        field = f"trigger.events[{index}]"
        if not isinstance(item, str):
            raise _fail("trigger_event_not_string", f"{field} 必须是字符串", field=field)
        text = item.strip()
        if not text:
            raise _fail("trigger_event_empty", f"{field} 不能为空串", field=field)
        if len(text) > EVENT_TYPE_MAX_LEN:
            raise _fail(
                "trigger_event_too_long",
                f"{field} 超过 {EVENT_TYPE_MAX_LEN} 字符",
                field=field,
                max_length=EVENT_TYPE_MAX_LEN,
            )
        if not EVENT_PATTERN_RE.match(text):
            raise _fail(
                "trigger_event_invalid_pattern",
                f"{field} 含不允许的字符（只允许字母数字 _ . - : 与 * ?）",
                field=field,
                pattern=text,
            )
        if "*" in text or "?" in text:
            if not matching_event_types(text):
                raise _fail(
                    "trigger_pattern_no_match",
                    f"{field} 的 glob 模式未匹配任何已登记事件：{text}",
                    field=field,
                    pattern=text,
                )
        elif text not in EVENT_ACTIONS:
            raise _fail(
                "trigger_event_unknown",
                f"{field} 事件未登记在 v1 事件目录：{text}",
                field=field,
                action=text,
            )
        if text not in seen:
            seen.add(text)
            ordered.append(text)
    return {"events": ordered}


# ── 规则整体校验 ────────────────────────────────────────────────────────

@dataclass(frozen=True)
class ValidatedRule:
    """校验并规范化后的规则输入（**不是**完整的行：服务端生成字段由 M1 写侧补）。"""

    name: str
    description: str
    enabled: bool
    trigger: dict[str, Any]
    condition: dict[str, Any]
    actions: list[dict[str, Any]]

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "enabled": self.enabled,
            "trigger": self.trigger,
            "condition": self.condition,
            "actions": self.actions,
        }


def validate_rule_input(
    raw: Any,
    *,
    checker: ReferenceChecker | None = None,
) -> ValidatedRule:
    """校验创建 / 修改规则的请求体（§5.2）。未知顶层字段拒绝；不落库。"""
    if not isinstance(raw, Mapping):
        raise _fail("rule_not_object", "规则请求体必须是对象", field="")
    unknown = sorted(set(raw) - set(RULE_INPUT_FIELDS))
    if unknown:
        raise _fail(
            "unknown_field",
            f"规则出现未知字段：{unknown[0]}",
            field=str(unknown[0]),
        )

    if "name" not in raw or raw["name"] is None:
        raise _fail("name_required", "name 必填", field="name")
    name_raw = raw["name"]
    if not isinstance(name_raw, str):
        raise _fail("name_not_string", "name 必须是字符串", field="name")
    name = name_raw.strip()
    if not name:
        raise _fail("name_required", "name 不能为空", field="name")
    if len(name) > NAME_MAX_LEN:
        raise _fail(
            "name_too_long",
            f"name 超过 {NAME_MAX_LEN} 字符",
            field="name",
            max_length=NAME_MAX_LEN,
        )

    description_raw = raw.get("description", "")
    if description_raw is None:
        description_raw = ""
    if not isinstance(description_raw, str):
        raise _fail("description_not_string", "description 必须是字符串", field="description")
    description = description_raw.strip()
    if len(description) > DESCRIPTION_MAX_LEN:
        raise _fail(
            "description_too_long",
            f"description 超过 {DESCRIPTION_MAX_LEN} 字符",
            field="description",
            max_length=DESCRIPTION_MAX_LEN,
        )

    enabled_raw = raw.get("enabled", True)
    if not isinstance(enabled_raw, bool):
        raise _fail("enabled_not_boolean", "enabled 必须是布尔值", field="enabled")

    if "trigger" not in raw or raw["trigger"] is None:
        raise _fail("trigger_required", "trigger 必填", field="trigger")
    trigger = validate_trigger(raw["trigger"])

    condition = validate_condition(raw.get("condition"))

    if "actions" not in raw or raw["actions"] is None:
        raise _fail("actions_required", "actions 必填", field="actions")
    actions = validate_actions(raw["actions"])

    validate_references(condition, actions, checker, trigger=trigger)

    return ValidatedRule(
        name=name,
        description=description,
        enabled=bool(enabled_raw),
        trigger=trigger,
        condition=condition,
        actions=actions,
    )


def merge_rule_patch(
    current: Mapping[str, Any],
    patch: Any,
    *,
    checker: ReferenceChecker | None = None,
) -> ValidatedRule:
    """把 PATCH 补丁叠加到**已规范化的当前规则**上并整体重新校验（M1 写命令用）。

    ``current`` 至少要有 ``name`` / ``description`` / ``enabled`` / ``trigger`` /
    ``condition`` / ``actions``（读侧反序列化后的形状）；``patch`` 只允许
    ``RULE_INPUT_FIELDS`` 的子集。语义：**整体校验**，不局部放过（改 trigger 也让
    condition / actions 重新过一遍）。
    """
    if not isinstance(patch, Mapping):
        raise _fail("rule_not_object", "规则补丁必须是对象", field="")
    unknown = sorted(set(patch) - set(RULE_INPUT_FIELDS))
    if unknown:
        raise _fail("unknown_field", f"规则出现未知字段：{unknown[0]}", field=str(unknown[0]))
    merged: dict[str, Any] = {
        "name": current.get("name", ""),
        "description": current.get("description", ""),
        "enabled": current.get("enabled", True),
        "trigger": current.get("trigger"),
        "condition": current.get("condition"),
        "actions": current.get("actions"),
    }
    merged.update(patch)
    return validate_rule_input(merged, checker=checker)


def is_enable_transition(previous_enabled: bool, next_enabled: bool) -> bool:
    """``enabled`` 是否为 0 → 1（启用边界刷新 + 清空失败计数的触发条件，§5.2）。"""
    return (not bool(previous_enabled)) and bool(next_enabled)


# ── 读侧序列化（API / CLI 共用同一个形状）──────────────────────────────

def _cell(row: Any, name: str, default: Any = None) -> Any:
    """安全取一列（``sqlite3.Row`` / ``Mapping`` 皆可；缺列 ⇒ ``default``）。"""
    if isinstance(row, Mapping):
        return row.get(name, default)
    try:
        return row[name]
    except (KeyError, IndexError):
        return default


def rule_from_row(row: Any) -> dict[str, Any]:
    """``automation_rules`` 行 ⇒ 对外规则视图（§5.1 全字段；M1 API / CLI 共用）。

    - ``revision`` 取 ``rule_revision`` 列 —— 与 0.6 配置读面（``revision``）同一命名，
      客户端把 ``If-Match: "rev=N"`` 与读到的 ``revision`` 直接对齐；
    - ``trigger`` / ``condition`` / ``actions`` 解析回对象；坏 JSON 读侧 fail-safe
      回落空对象 / 空数组（不抛 500 —— 损坏规则由 runner / doctor 报
      ``automation_rule_invalid`` 并跳过，读面只如实投影库里的值）。
    """
    deleted = _cell(row, "deleted_at_ms")
    return {
        "id": str(_cell(row, "id", "") or ""),
        "project_id": str(_cell(row, "project_id", "") or ""),
        "name": str(_cell(row, "name", "") or ""),
        "description": str(_cell(row, "description", "") or ""),
        "enabled": bool(int(_cell(row, "enabled", 0) or 0)),
        "revision": int(_cell(row, "rule_revision", 0) or 0),
        "trigger": loads_trigger(_cell(row, "trigger_json", "")),
        "condition": loads_condition(_cell(row, "condition_json", "")),
        "actions": loads_actions(_cell(row, "actions_json", "")),
        "start_after_event_id": int(_cell(row, "start_after_event_id", 0) or 0),
        "disabled_reason": str(_cell(row, "disabled_reason", "") or ""),
        "consecutive_failures": int(_cell(row, "consecutive_failures", 0) or 0),
        "created_by": str(_cell(row, "created_by", "") or ""),
        "created_at_ms": int(_cell(row, "created_at_ms", 0) or 0),
        "updated_by": str(_cell(row, "updated_by", "") or ""),
        "updated_at_ms": int(_cell(row, "updated_at_ms", 0) or 0),
        "deleted_at_ms": int(deleted) if deleted is not None else None,
    }


# ── 存储序列化（确定性 JSON：落库 / 比对 / 大小上限）────────────────────

def dumps_trigger(trigger: Mapping[str, Any]) -> str:
    return dumps_canonical(dict(trigger))


def dumps_condition(condition: Mapping[str, Any]) -> str:
    return dumps_canonical(dict(condition))


def dumps_actions(actions: list[dict[str, Any]]) -> str:
    return dumps_canonical(list(actions))


def dumps_rule_components(rule: ValidatedRule) -> tuple[str, str, str]:
    """``(trigger_json, condition_json, actions_json)`` —— 写侧落库的三列。"""
    return (
        dumps_trigger(rule.trigger),
        dumps_condition(rule.condition),
        dumps_actions(rule.actions),
    )


def loads_trigger(text: Any) -> dict[str, Any]:
    value = loads_json(text, {})
    return value if isinstance(value, dict) else {}


def loads_condition(text: Any) -> dict[str, Any]:
    value = loads_json(text, {})
    return value if isinstance(value, dict) else {}


def loads_actions(text: Any) -> list[dict[str, Any]]:
    value = loads_json(text, [])
    return value if isinstance(value, list) else []


def activate_cursor(conn: sqlite3.Connection) -> int:
    """启用 / 修改规则时写入的 ``start_after_event_id``（当前最大 ``domain_events.id``）。

    M1 写命令在事务内调用（同一个连接）；缺表（023 之前 / 极简测试库）⇒ 0（fail-safe：
    只从新事件开始触发，不重放历史）。不提交事务（调用方的事务内一致，§5.1 / §5.2）。
    """
    from shepherd.flow import _sqlite_guard as guard

    if not guard.has_table(conn, "domain_events"):
        return 0
    row = conn.execute("SELECT MAX(id) FROM domain_events").fetchone()
    return int(row[0] or 0) if row is not None else 0


__all__ = [
    "ACTION_NOTIFY_REQUESTED",
    "ACTION_RULE_CREATED",
    "ACTION_RULE_DELETED",
    "ACTION_RULE_DISABLED",
    "ACTION_RULE_ENABLED",
    "ACTION_RULE_UPDATED",
    "DEFAULT_CONSECUTIVE_FAILURE_LIMIT",
    "DESCRIPTION_MAX_LEN",
    "DISABLED_REASON_TOO_MANY_FAILURES",
    "EVENT_PATTERN_RE",
    "NAME_MAX_LEN",
    "RESOURCE_TYPE_AUTOMATION_RULE",
    "RULE_FIELDS",
    "RULE_ID_PREFIX",
    "RULE_ID_RE",
    "RULE_INPUT_FIELDS",
    "RUNNER_LEASE_NAME",
    "RUNNER_NAME",
    "RUN_ID_PREFIX",
    "RUN_ID_RE",
    "RUN_STATUSES",
    "RUN_STATUS_FAILED",
    "RUN_STATUS_SUCCEEDED",
    "TABLE_RULES",
    "TABLE_RUNNER_LEASE",
    "TABLE_RUNNER_STATE",
    "TABLE_RUNS",
    "TRIGGER_EVENTS_MAX",
    "TRIGGER_EVENTS_MIN",
    "ValidatedRule",
    "activate_cursor",
    "dumps_actions",
    "dumps_condition",
    "dumps_rule_components",
    "dumps_trigger",
    "is_enable_transition",
    "is_rule_id",
    "is_run_id",
    "loads_actions",
    "loads_condition",
    "loads_trigger",
    "merge_rule_patch",
    "new_rule_id",
    "new_run_id",
    "rule_from_row",
    "validate_rule_input",
    "validate_trigger",
]
