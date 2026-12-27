"""事件自动化 · v1 动作闭集与参数 schema（0.7.0 · #432 M0）。

真源：`docs/design/event-automation.md` §7（动作闭集）与 §5.2（配置校验）。

口径：

1. **闭集**：v1 六个动作 —— ``set_target_version`` / ``assign`` / ``transition`` /
   ``append_task`` / ``notify`` / ``archive``；0.7.1 · #260 M4b 加第七个
   ``set_custom_field``（``{field_key, value}``，``value=null`` 清除）。新增动作类型
   必须改代码 + 契约 + 测试 + 文档，不能通过配置动态注册（§7 开头）。
2. **参数是闭集字段**：每个动作只接受自己声明的参数；未知字段一律拒（400
   ``automation_rule_invalid`` / ``unknown_action_field``）。参数只能是静态配置值，
   不接受模板变量（§7.3 动作之间不共享临时返回值）。
3. **本模块只做静态校验与规范化**（形状 / 必填 / 类型 / 长度 / 数量 / 全序列化大小）；
   **不执行任何动作**（执行属于 M2 / M3），也不查库 —— 状态 / 角色 / 版本 / 成员是否
   真实存在由 :mod:`shepherd.flow.automation_refs` 的引用校验补上。
4. ``transition.to_status = done`` 在静态层就拒（§5.2「不得指向 done」）；门禁类
   effect 的拦截是运行时按目标 Issue 的策略解析后判（§7.1 ``automation_effect_forbidden``）。
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from shepherd.flow.automation_errors import AutomationRuleError, dumps_canonical
from shepherd.flow.custom_fields import is_valid_field_key

# ── 动作类型（闭集）─────────────────────────────────────────────────────
ACTION_SET_TARGET_VERSION = "set_target_version"
ACTION_ASSIGN = "assign"
ACTION_TRANSITION = "transition"
ACTION_APPEND_TASK = "append_task"
ACTION_NOTIFY = "notify"
ACTION_ARCHIVE = "archive"
#: 0.7.1 · #260 M4b：写事件落点实体的自定义字段值（``value=null`` 清除）。
ACTION_SET_CUSTOM_FIELD = "set_custom_field"

ACTION_TYPES: tuple[str, ...] = (
    ACTION_SET_TARGET_VERSION,
    ACTION_ASSIGN,
    ACTION_TRANSITION,
    ACTION_APPEND_TASK,
    ACTION_NOTIFY,
    ACTION_ARCHIVE,
    ACTION_SET_CUSTOM_FIELD,
)

#: v1 ``transition`` 允许的 effect（§7.1 / §15.1）：只做非门禁类迁移。
ALLOWED_TRANSITION_EFFECTS: frozenset[str] = frozenset({"start", "normal", "resolve"})
#: v1 禁止自动化进入的终态（§5.2「不得指向 done」）。
FORBIDDEN_TRANSITION_TARGETS: frozenset[str] = frozenset({"done"})

# ── 数量与长度上限（§5.2 / §7.1 / §7.2）────────────────────────────────
ACTIONS_MIN = 1
ACTIONS_MAX = 10
ACTIONS_JSON_MAX_BYTES = 32 * 1024

UID_MAX_LEN = 128
ROLE_KEY_MAX_LEN = 64
STATUS_KEY_MAX_LEN = 64
VERSION_ID_MAX_LEN = 128
ACTION_REASON_MAX_LEN = 512
APPEND_TASK_TITLE_MAX_LEN = 200
APPEND_TASK_DESCRIPTION_MAX_LEN = 2000
NOTIFY_TITLE_MAX_LEN = 200
NOTIFY_MESSAGE_MAX_LEN = 2000
NOTIFY_RECIPIENTS_MIN = 1
NOTIFY_RECIPIENTS_MAX = 20
#: ``field_defs.key`` 形态上限（与 ``custom_fields.FIELD_KEY_RE`` 同源：2~40 字符）。
FIELD_KEY_MAX_LEN = 40

_UID_RE = re.compile(r"^\S+$")
_ROLE_KEY_RE = re.compile(r"^[a-z][a-z0-9_]{1,39}$")
_STATUS_KEY_RE = re.compile(r"^[a-z][a-z0-9_]{1,39}$")


@dataclass(frozen=True)
class ParamSpec:
    """一个动作参数的静态规格（必填 / 类型 / 长度 / 数量 / 可空）。"""

    name: str
    type: str  # "string" | "string_list" | "any"
    required: bool = False
    max_length: int = 0
    min_items: int = 0
    max_items: int = 0
    description: str = ""
    #: 0.7.1 · #260 M4b：``True`` 时显式 ``null`` 是合法值（``set_custom_field.value``：
    #: null 表示清除）。键仍须在场（``required`` 语义 = 必须出现）；非 nullable 参数给
    #: ``null`` 仍按缺失处理（既有口径不变）。
    nullable: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "type": self.type,
            "required": self.required,
            "max_length": self.max_length,
            "min_items": self.min_items,
            "max_items": self.max_items,
            "nullable": self.nullable,
            "description": self.description,
        }


@dataclass(frozen=True)
class ActionSpec:
    """一个动作类型（闭集条目）：说明 + 参数表。"""

    action: str
    description: str
    params: tuple[ParamSpec, ...]

    def param_names(self) -> frozenset[str]:
        return frozenset(param.name for param in self.params)

    def param(self, name: str) -> ParamSpec | None:
        for spec in self.params:
            if spec.name == name:
                return spec
        return None

    def to_dict(self) -> dict[str, Any]:
        return {
            "type": self.action,
            "description": self.description,
            "params": [param.to_dict() for param in self.params],
        }


#: 动作注册表（顺序即登记顺序；配置按 ``actions`` 数组顺序执行，§7.3）。
ACTION_SPECS: tuple[ActionSpec, ...] = (
    ActionSpec(
        action=ACTION_SET_TARGET_VERSION,
        description="把事件对应 Issue 的 target version 设为指定 version_id（本项目、未归档）",
        params=(
            ParamSpec(
                name="version_id",
                type="string",
                required=True,
                max_length=VERSION_ID_MAX_LEN,
                description="项目版本 id（必须属于同一项目且未归档）",
            ),
        ),
    ),
    ActionSpec(
        action=ACTION_ASSIGN,
        description="把事件对应 Issue 指派给 assignee_uid（项目有效成员，至少 developer；v1 不允许撤销）",
        params=(
            ParamSpec(
                name="assignee_uid",
                type="string",
                required=True,
                max_length=UID_MAX_LEN,
                description="项目有效成员 uid",
            ),
        ),
    ),
    ActionSpec(
        action=ACTION_TRANSITION,
        description="按目标状态发起一次生命周期迁移（只允许 start / normal / resolve 类 effect）",
        params=(
            ParamSpec(
                name="to_status",
                type="string",
                required=True,
                max_length=STATUS_KEY_MAX_LEN,
                description="目标状态 key（全局 workflow_statuses 中存在且未删除；不得为 done）",
            ),
            ParamSpec(
                name="reason",
                type="string",
                required=True,
                max_length=ACTION_REASON_MAX_LEN,
                description="迁移原因（必填；写进命令层审计）",
            ),
        ),
    ),
    ActionSpec(
        action=ACTION_APPEND_TASK,
        description="在事件对应 Issue 下追加一个 Task（沿用 append_task 的角色 / 预设逻辑）",
        params=(
            ParamSpec(
                name="title",
                type="string",
                required=True,
                max_length=APPEND_TASK_TITLE_MAX_LEN,
                description="Task 标题",
            ),
            ParamSpec(
                name="description",
                type="string",
                required=False,
                max_length=APPEND_TASK_DESCRIPTION_MAX_LEN,
                description="Task 描述（可选）",
            ),
            ParamSpec(
                name="role_key",
                type="string",
                required=False,
                max_length=ROLE_KEY_MAX_LEN,
                description="Task 角色 key（可选；必须存在于全局角色目录）",
            ),
            ParamSpec(
                name="assignee_uid",
                type="string",
                required=False,
                max_length=UID_MAX_LEN,
                description="Task 经办人 uid（可选；必须为项目成员）",
            ),
        ),
    ),
    ActionSpec(
        action=ACTION_NOTIFY,
        description="产生一条内核 automation.notify_requested 事件（只写事件账本，不做网络发送）",
        params=(
            ParamSpec(
                name="recipient_uids",
                type="string_list",
                required=True,
                min_items=NOTIFY_RECIPIENTS_MIN,
                max_items=NOTIFY_RECIPIENTS_MAX,
                max_length=UID_MAX_LEN,
                description="接收人 uid 列表（1–20 个项目成员）",
            ),
            ParamSpec(
                name="title",
                type="string",
                required=True,
                max_length=NOTIFY_TITLE_MAX_LEN,
                description="通知标题",
            ),
            ParamSpec(
                name="message",
                type="string",
                required=True,
                max_length=NOTIFY_MESSAGE_MAX_LEN,
                description="通知正文（≤2000 字符）",
            ),
        ),
    ),
    ActionSpec(
        action=ACTION_ARCHIVE,
        description="归档事件对应 Issue（仍受归档守卫与完成条件约束）",
        params=(
            ParamSpec(
                name="reason",
                type="string",
                required=True,
                max_length=ACTION_REASON_MAX_LEN,
                description="归档原因（必填）",
            ),
        ),
    ),
    ActionSpec(
        action=ACTION_SET_CUSTOM_FIELD,
        description=(
            "把事件落点实体（Issue / Task，由触发事件资源类型决定）的自定义字段值设为 value"
            "（value=null 清除）；字段须全局未归档 + applies_to 覆盖落点 + 本项目已选择"
        ),
        params=(
            ParamSpec(
                name="field_key",
                type="string",
                required=True,
                max_length=FIELD_KEY_MAX_LEN,
                description="全局字段 key（^[a-z][a-z0-9_]{1,39}$；未归档 + applies_to 覆盖落点 + 本项目已选择）",
            ),
            ParamSpec(
                name="value",
                type="any",
                required=True,
                nullable=True,
                description="字段值（按字段 value_type / enum 选项 / validation_json 校验）；null 表示清除",
            ),
        ),
    ),
)

_BY_TYPE: dict[str, ActionSpec] = {spec.action: spec for spec in ACTION_SPECS}


def get_action_spec(action: Any) -> ActionSpec | None:
    """按动作类型查注册表；未知 / 非字符串 ⇒ ``None``。"""
    if not isinstance(action, str):
        return None
    return _BY_TYPE.get(action)


def action_specs() -> list[dict[str, Any]]:
    """动作闭集的对外投影（文档 / 后续 API 的事件目录附带）。"""
    return [spec.to_dict() for spec in ACTION_SPECS]


def _fail(reason: str, message: str, *, field: str, **detail: Any) -> AutomationRuleError:
    return AutomationRuleError(reason, message, field=field, **detail)


def _check_string(
    value: Any,
    *,
    field: str,
    spec: ParamSpec,
    allow_empty: bool = False,
) -> str:
    if not isinstance(value, str):
        raise _fail("action_field_type_mismatch", f"{field} 必须是字符串", field=field)
    text = value.strip()
    if not text and not allow_empty:
        raise _fail("action_field_empty", f"{field} 不能为空串", field=field)
    if spec.max_length and len(text) > spec.max_length:
        raise _fail(
            "action_field_too_long",
            f"{field} 超过 {spec.max_length} 字符",
            field=field,
            max_length=spec.max_length,
            actual_length=len(text),
        )
    return text


def _check_string_list(
    value: Any,
    *,
    field: str,
    spec: ParamSpec,
    dedupe: bool = True,
) -> list[str]:
    if not isinstance(value, (list, tuple)):
        raise _fail("action_field_type_mismatch", f"{field} 必须是字符串数组", field=field)
    if len(value) < spec.min_items:
        raise _fail(
            "action_field_too_few_items",
            f"{field} 至少 {spec.min_items} 项",
            field=field,
            min_items=spec.min_items,
        )
    if spec.max_items and len(value) > spec.max_items:
        raise _fail(
            "action_field_too_many_items",
            f"{field} 最多 {spec.max_items} 项",
            field=field,
            max_items=spec.max_items,
        )
    out: list[str] = []
    seen: set[str] = set()
    for index, item in enumerate(value):
        if not isinstance(item, str):
            raise _fail(
                "action_field_type_mismatch",
                f"{field}[{index}] 必须是字符串",
                field=f"{field}[{index}]",
            )
        text = item.strip()
        if not text:
            raise _fail(
                "action_field_empty",
                f"{field}[{index}] 不能为空串",
                field=f"{field}[{index}]",
            )
        if spec.max_length and len(text) > spec.max_length:
            raise _fail(
                "action_field_too_long",
                f"{field}[{index}] 超过 {spec.max_length} 字符",
                field=f"{field}[{index}]",
                max_length=spec.max_length,
            )
        if dedupe and text in seen:
            continue
        seen.add(text)
        out.append(text)
    if len(out) < spec.min_items:
        raise _fail(
            "action_field_too_few_items",
            f"{field} 去重后不足 {spec.min_items} 项",
            field=field,
            min_items=spec.min_items,
        )
    return out


def _validate_param(spec: ParamSpec, value: Any, *, field: str) -> Any:
    if spec.type == "any":
        # 0.7.1 · #260 M4b：``set_custom_field.value`` —— 任意 JSON 值；类型 / 枚举 /
        # validation_json 的语义校验在 :mod:`shepherd.flow.automation_refs`（保存期，需要
        # DB 里的字段定义行）。这里只做本模块力所能及的静态形状（体积上限见 validate_actions）。
        return value
    if spec.type == "string":
        text = _check_string(value, field=field, spec=spec)
        if spec.name in ("assignee_uid",) and not _UID_RE.match(text):
            raise _fail("action_field_invalid", f"{field} 不能包含空白", field=field)
        if spec.name == "role_key" and not _ROLE_KEY_RE.match(text):
            raise _fail("action_field_invalid", f"{field} 不是合法角色 key", field=field)
        if spec.name == "to_status" and not _STATUS_KEY_RE.match(text):
            raise _fail("action_field_invalid", f"{field} 不是合法状态 key", field=field)
        if spec.name == "field_key" and not is_valid_field_key(text):
            raise _fail(
                "action_field_invalid",
                f"{field} 不是合法字段 key（^[a-z][a-z0-9_]{{1,39}}$）",
                field=field,
            )
        return text
    return _check_string_list(value, field=field, spec=spec)


def validate_action(raw: Any, *, index: int = 0) -> dict[str, Any]:
    """校验并规范化单个动作（返回 ``{"type": ..., ...params}``，键序 = 参数声明序）。"""
    field = f"actions[{index}]"
    if not isinstance(raw, Mapping):
        raise _fail("action_not_object", f"{field} 必须是对象", field=field)
    action_type = raw.get("type")
    spec = get_action_spec(action_type)
    if spec is None:
        raise _fail(
            "unknown_action",
            f"{field}.type 未知动作类型：{action_type!r}",
            field=f"{field}.type",
            action_type=str(action_type),
        )
    allowed = spec.param_names()
    unknown = sorted(set(raw) - {"type"} - allowed)
    if unknown:
        raise _fail(
            "unknown_action_field",
            f"{field} 出现未知字段：{unknown[0]}",
            field=f"{field}.{unknown[0]}",
        )
    normalized: dict[str, Any] = {"type": spec.action}
    for param in spec.params:
        param_field = f"{field}.{param.name}"
        present = param.name in raw
        value = raw.get(param.name)
        if value is None:
            if param.required and not (present and param.nullable):
                raise _fail(
                    "missing_action_field",
                    f"{field} 缺少必填参数：{param.name}",
                    field=param_field,
                )
            if present and param.nullable:
                # 显式 null 是合法值（``set_custom_field.value``：null = 清除）。
                normalized[param.name] = None
            continue
        normalized[param.name] = _validate_param(param, value, field=param_field)

    # 动作语义的静态约束（不做 DB 检查，那些在 automation_refs）。
    if spec.action == ACTION_TRANSITION:
        to_status = str(normalized.get("to_status") or "")
        if to_status in FORBIDDEN_TRANSITION_TARGETS:
            raise _fail(
                "transition_done_forbidden",
                "v1 禁止自动化把 Issue 迁移到 done",
                field=f"{field}.to_status",
                to_status=to_status,
            )
    return normalized


def validate_actions(raw: Any) -> list[dict[str, Any]]:
    """校验并规范化 ``actions``：非空数组、1–10 项、总序列化大小 ≤32KB。"""
    field = "actions"
    if not isinstance(raw, (list, tuple)):
        raise _fail("actions_not_array", "actions 必须是数组", field=field)
    if not raw:
        raise _fail("actions_empty", "actions 不能为空数组", field=field)
    if len(raw) > ACTIONS_MAX:
        raise _fail(
            "actions_too_many",
            f"actions 最多 {ACTIONS_MAX} 个动作",
            field=field,
            max_items=ACTIONS_MAX,
        )
    out = [validate_action(item, index=index) for index, item in enumerate(raw)]
    size = len(dumps_canonical(out).encode("utf-8"))
    if size > ACTIONS_JSON_MAX_BYTES:
        raise _fail(
            "actions_too_large",
            f"actions 序列化后超过 {ACTIONS_JSON_MAX_BYTES} 字节",
            field=field,
            max_bytes=ACTIONS_JSON_MAX_BYTES,
            actual_bytes=size,
        )
    return out


def referenced_status_keys(actions: Sequence[Mapping[str, Any]]) -> list[str]:
    """动作里引用的状态 key（去重保序；删除自定义状态的冲突检查用，§5.3）。"""
    out: list[str] = []
    for action in actions or ():
        if not isinstance(action, Mapping):
            continue
        if action.get("type") == ACTION_TRANSITION:
            key = str(action.get("to_status") or "").strip()
            if key and key not in out:
                out.append(key)
    return out


def referenced_role_keys(actions: Sequence[Mapping[str, Any]]) -> list[str]:
    """动作里引用的角色 key（``append_task.role_key``；去重保序）。"""
    out: list[str] = []
    for action in actions or ():
        if not isinstance(action, Mapping):
            continue
        key = str(action.get("role_key") or "").strip()
        if action.get("type") == ACTION_APPEND_TASK and key and key not in out:
            out.append(key)
    return out


__all__ = [
    "ACTIONS_JSON_MAX_BYTES",
    "ACTIONS_MAX",
    "ACTIONS_MIN",
    "ACTION_APPEND_TASK",
    "ACTION_ARCHIVE",
    "ACTION_ASSIGN",
    "ACTION_NOTIFY",
    "ACTION_SET_CUSTOM_FIELD",
    "ACTION_SET_TARGET_VERSION",
    "ACTION_SPECS",
    "ACTION_TRANSITION",
    "ACTION_TYPES",
    "ALLOWED_TRANSITION_EFFECTS",
    "FORBIDDEN_TRANSITION_TARGETS",
    "ActionSpec",
    "ParamSpec",
    "action_specs",
    "get_action_spec",
    "referenced_role_keys",
    "referenced_status_keys",
    "validate_action",
    "validate_actions",
]
