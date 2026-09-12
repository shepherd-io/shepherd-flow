"""配置校验器 — 手写校验规则，零外部依赖（除 dataclasses）。

校验规则覆盖：必填字段、格式、一致性、条件必填、安全警告。
全量收集错误，一次性展示。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from .config_loader import DEFAULT_MAX_TURNS


# ── 数据结构 ──

@dataclass
class ValidationError:
    """校验错误。"""
    path: str           # 字段路径，如 "model.default"
    code: str           # 错误码，如 "MISSING_REQUIRED"
    message: str        # 人类可读的描述
    severity: str       # "error" | "warning"


# ── 常量 ──

KNOWN_PROVIDERS = {"deepseek", "openai", "anthropic", "google"}
GATEWAY_MODES = {"shared", "standalone"}
ID_PATTERN = re.compile(r"^[a-z][a-z0-9-]*$")
MAX_TURNS_MIN = 1
MAX_TURNS_MAX = 100
# 「轮次过高」告警阈值 = 内置默认值本身 · warn only above the built-in default.
# 默认值不是异常配置，显式高于默认才值得提示 token 风险；阈值必须由默认值推导 ——
# 旧实现固定写 50，默认值 20→60 之后会让所有未显式配置的 Profile 都误报「较高」。
MAX_TURNS_WARN_ABOVE = DEFAULT_MAX_TURNS
GATEWAY_TIMEOUT_MIN = 30
GATEWAY_TIMEOUT_MAX = 3600


# ── 主入口 ──

def validate_config(config: dict, registry=None) -> list[ValidationError]:
    """校验合并后的配置。

    参数:
        config: 合并后的完整配置 dict
        registry: 注册表实例（可选，用于检查 ID 唯一性等）

    返回:
        list[ValidationError]: 空列表 = 通过
    """
    errors: list[ValidationError] = []

    # 必填字段
    errors.extend(_check_required(config))

    # 格式校验
    errors.extend(_check_format(config))

    # 一致性校验
    errors.extend(_check_consistency(config, registry))

    # 条件必填
    errors.extend(_check_conditional(config))

    # 安全警告
    errors.extend(_check_security_warnings(config))

    return errors


# ── 必填字段检查 ──

def _check_required(config: dict) -> list[ValidationError]:
    errors: list[ValidationError] = []

    profile = config.get("profile", {})
    model = config.get("model", {})

    # profile.id
    pid = profile.get("id")
    if not pid or not str(pid).strip():
        errors.append(ValidationError(
            path="profile.id",
            code="MISSING_REQUIRED",
            message="必须提供 Profile ID",
            severity="error",
        ))

    # profile.name
    pname = profile.get("name")
    if not pname or not str(pname).strip():
        errors.append(ValidationError(
            path="profile.name",
            code="MISSING_REQUIRED",
            message="必须提供显示名称",
            severity="error",
        ))

    # model.default
    mdefault = model.get("default")
    if not mdefault or not str(mdefault).strip():
        errors.append(ValidationError(
            path="model.default",
            code="MISSING_REQUIRED",
            message="必须提供默认模型名称",
            severity="error",
        ))

    return errors


# ── 格式校验 ──

def _check_format(config: dict) -> list[ValidationError]:
    errors: list[ValidationError] = []

    profile = config.get("profile", {})
    model = config.get("model", {})
    runtime = config.get("runtime", {})
    deployment = config.get("deployment", {})

    # profile.id 格式
    pid = profile.get("id", "")
    if pid and isinstance(pid, str) and not ID_PATTERN.match(pid):
        suggestion = _suggest_id(pid)
        msg = f"\"{pid}\" 不符合规范，必须使用小写字母开头，仅含小写字母/数字/连字符"
        if suggestion:
            msg += f"\n建议: {suggestion}"
        errors.append(ValidationError(
            path="profile.id",
            code="FORMAT_INVALID",
            message=msg,
            severity="error",
        ))

    # profile.icon
    icon = profile.get("icon", "")
    if icon and isinstance(icon, str):
        if len(icon) > 2 and not (len(icon) == 1 and ord(icon) <= 0xFFFF):
            pass  # 简单检查，允许大多数 emoji
        # 允许空或短字符串

    # model.provider
    provider = model.get("provider", "")
    if provider and provider not in KNOWN_PROVIDERS:
        errors.append(ValidationError(
            path="model.provider",
            code="VALUE_INVALID",
            message=f"\"{provider}\" 不是已知的 provider。可选: {', '.join(sorted(KNOWN_PROVIDERS))}",
            severity="error",
        ))

    # runtime.max_turns
    max_turns = runtime.get("max_turns")
    if max_turns is not None:
        if not isinstance(max_turns, int) or max_turns < MAX_TURNS_MIN or max_turns > MAX_TURNS_MAX:
            errors.append(ValidationError(
                path="runtime.max_turns",
                code="VALUE_INVALID",
                message=f"必须在 {MAX_TURNS_MIN}-{MAX_TURNS_MAX} 之间，当前值: {max_turns}",
                severity="error",
            ))

    # runtime.gateway_timeout
    gw_timeout = runtime.get("gateway_timeout")
    if gw_timeout is not None:
        if not isinstance(gw_timeout, int) or gw_timeout < GATEWAY_TIMEOUT_MIN or gw_timeout > GATEWAY_TIMEOUT_MAX:
            errors.append(ValidationError(
                path="runtime.gateway_timeout",
                code="VALUE_INVALID",
                message=f"必须在 {GATEWAY_TIMEOUT_MIN}-{GATEWAY_TIMEOUT_MAX} 之间，当前值: {gw_timeout}",
                severity="error",
            ))

    # deployment.gateway_mode
    gw_mode = deployment.get("gateway_mode", "")
    if gw_mode and gw_mode not in GATEWAY_MODES:
        errors.append(ValidationError(
            path="deployment.gateway_mode",
            code="VALUE_INVALID",
            message=f"\"{gw_mode}\" 不是有效的网关模式，可选值: {', '.join(sorted(GATEWAY_MODES))}",
            severity="error",
        ))

    return errors


# ── 一致性校验 ──

def _check_consistency(config: dict, registry=None) -> list[ValidationError]:
    errors: list[ValidationError] = []

    # profile.id 必须唯一（如果提供了 registry）
    if registry is not None:
        pid = config.get("profile", {}).get("id", "")
        if pid:
            existing = registry.get(pid)
            if existing and existing.status in ("active", "draft", "suspended"):
                errors.append(ValidationError(
                    path="profile.id",
                    code="DUPLICATE",
                    message=f"Profile '{pid}' 已存在 (状态: {existing.status})",
                    severity="error",
                ))

    return errors


# ── 条件必填 ──

def _check_conditional(config: dict) -> list[ValidationError]:
    errors: list[ValidationError] = []

    deployment = config.get("deployment", {})

    # standalone 模式必须提供平台凭证环境变量
    if deployment.get("gateway_mode") == "standalone":
        platforms = deployment.get("platforms", [])
        has_feishu = "feishu" in platforms
        if has_feishu:
            feishu = deployment.get("feishu", {})
            if not feishu.get("app_id_env") and not feishu.get("app_secret_env"):
                errors.append(ValidationError(
                    path="deployment.feishu",
                    code="MISSING_REQUIRED",
                    message="standalone 模式下必须配置 feishu 凭证的环境变量引用 (app_id_env / app_secret_env)",
                    severity="error",
                ))

    return errors


# ── 安全警告 ──

def _check_security_warnings(config: dict) -> list[ValidationError]:
    errors: list[ValidationError] = []

    security = config.get("security", {})
    runtime = config.get("runtime", {})
    model = config.get("model", {})

    # 审批关闭警告
    if security.get("approval_mode") == "off":
        errors.append(ValidationError(
            path="security.approval_mode",
            code="SECURITY_RISK",
            message="安全审批已关闭，危险工具调用将自动执行",
            severity="warning",
        ))

    # max_turns 高于内置默认告警
    max_turns = runtime.get("max_turns")
    if isinstance(max_turns, int) and max_turns > MAX_TURNS_WARN_ABOVE:
        errors.append(ValidationError(
            path="runtime.max_turns",
            code="RESOURCE_WARNING",
            message=(
                f"单会话最大轮次 ({max_turns}) 高于内置默认 "
                f"({MAX_TURNS_WARN_ABOVE})，可能消耗大量 token"
            ),
            severity="warning",
        ))

    # 未配置 api_key_env 警告
    if not model.get("api_key_env"):
        errors.append(ValidationError(
            path="model.api_key_env",
            code="MISSING_RECOMMENDED",
            message="未配置 API Key 环境变量引用，模型调用将失败",
            severity="warning",
        ))

    return errors


# ── 辅助 ──

def _suggest_id(raw: str) -> str:
    """根据非法 ID 建议合法的版本。"""
    suggestion = raw.lower()
    suggestion = re.sub(r"[^a-z0-9-]", "-", suggestion)
    suggestion = re.sub(r"-+", "-", suggestion)
    suggestion = suggestion.strip("-")
    # 确保小写字母开头
    if suggestion and not suggestion[0].islower():
        suggestion = "p-" + suggestion
    if not suggestion:
        suggestion = "my-profile"
    return suggestion


def format_errors(errors: list[ValidationError]) -> str:
    """格式化错误列表为人类可读的输出。"""
    if not errors:
        return "✓ 配置校验通过"

    err_count = sum(1 for e in errors if e.severity == "error")
    warn_count = sum(1 for e in errors if e.severity == "warning")

    if err_count == 0:
        lines = [f"⚠ 配置校验通过但有 {warn_count} 个警告", ""]
    else:
        lines = [f"✗ 配置校验失败 ({err_count} errors, {warn_count} warnings)", ""]

    # 先输出 error，再 warning
    sorted_errors = sorted(errors, key=lambda e: (0 if e.severity == "error" else 1))

    for err in sorted_errors:
        tag = "ERROR" if err.severity == "error" else "WARNING"
        lines.append(f"[{tag}] {err.path}: {err.code}")
        lines.append(f"  {err.message}")
        lines.append("")

    return "\n".join(lines)
