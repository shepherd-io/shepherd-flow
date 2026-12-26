"""事件自动化 · 稳定错误码与校验异常（0.7.0 · #432 M0）。

真源：`docs/design/event-automation.md` §5.2 / §5.3 / §7.1 / §10 / §11.3。

口径：

- **配置错误统一 400 ``automation_rule_invalid``**，``details.reason`` 是稳定机读码
  （见各校验模块里抛出的 reason 字面量），``details.field`` 指向出错字段路径。
  与订阅（``flow/subscriptions.py``）同一风格：错误码是稳定枚举，reason 说明具体
  哪一条规则没过，调用方不必解析 message 文本。
- 运行时错误码（M2 执行引擎使用）先在这里登记，避免同一概念出现两个名字：
  ``automation_effect_forbidden``（门禁类 effect 禁自动执行，§7.1）、
  ``automation_reference_conflict``（删除自定义状态/角色命中规则引用，§5.3）、
  ``automation_rate_limited``（限流，§10）。
- 本模块**不导入 api 层**（``api/errors.py`` 在 M1 接线时镜像这里的常量；两边同一串）。
"""

from __future__ import annotations

import json
import math
from collections.abc import Mapping
from typing import Any

#: 规则配置校验失败（400）。
CODE_AUTOMATION_RULE_INVALID = "automation_rule_invalid"
#: 规则不存在 / 已删除（404；M1 API 使用）。
CODE_AUTOMATION_RULE_NOT_FOUND = "automation_rule_not_found"
#: 自动化不得执行门禁类 effect（403，§7.1）。
CODE_AUTOMATION_EFFECT_FORBIDDEN = "automation_effect_forbidden"
#: 删除自定义状态 / 角色命中自动化规则引用（409，§5.3）。
CODE_AUTOMATION_REFERENCE_CONFLICT = "automation_reference_conflict"
#: 单规则 / 单项目限流（run log 里的 ``error_code``，§10）。
CODE_AUTOMATION_RATE_LIMITED = "automation_rate_limited"


class AutomationRuleError(ValueError):
    """自动化规则配置校验失败（稳定 code + reason + 字段路径）。"""

    def __init__(
        self,
        reason: str,
        message: str = "",
        *,
        code: str = CODE_AUTOMATION_RULE_INVALID,
        field: str = "",
        **detail: Any,
    ) -> None:
        self.code = code
        self.reason = str(reason or "")
        self.message = message or self.reason
        self.field = str(field or "")
        self.detail: dict[str, Any] = {}
        if self.reason:
            self.detail["reason"] = self.reason
        if self.field:
            self.detail["field"] = self.field
        self.detail.update(detail)
        super().__init__(self.message)

    def to_detail(self) -> dict[str, Any]:
        """``details`` 载荷（不含 message；message 另走错误信封顶层）。"""
        return dict(self.detail)


def dumps_canonical(value: Any) -> str:
    """确定性 JSON 序列化（键序固定、紧凑分隔符）—— 存库与大小上限判据用。"""
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def loads_json(text: Any, default: Any = None) -> Any:
    """读侧 JSON 解析（坏值 / 非文本 ⇒ ``default``，读面不抛 500）。"""
    if not isinstance(text, str) or not text.strip():
        return default
    try:
        return json.loads(text)
    except (TypeError, ValueError):
        return default


def is_scalar(value: Any) -> bool:
    """条件值允许的标量：字符串 / 布尔 / 有限数字（``None`` 不算标量）。"""
    if value is None:
        return False
    if isinstance(value, bool):
        return True
    if isinstance(value, (int, float)):
        return math.isfinite(value)
    return isinstance(value, str)


def scalar_of(value: Mapping[str, Any] | Any, key: str, default: Any = None) -> Any:
    """映射安全取值（非映射 ⇒ default）。"""
    if isinstance(value, Mapping):
        return value.get(key, default)
    return default


__all__ = [
    "CODE_AUTOMATION_EFFECT_FORBIDDEN",
    "CODE_AUTOMATION_RATE_LIMITED",
    "CODE_AUTOMATION_REFERENCE_CONFLICT",
    "CODE_AUTOMATION_RULE_INVALID",
    "CODE_AUTOMATION_RULE_NOT_FOUND",
    "AutomationRuleError",
    "dumps_canonical",
    "is_scalar",
    "loads_json",
    "scalar_of",
]
