"""配置校验器 — 手写校验规则，零第三方依赖（只用标准库 + 本仓库的目录 / 方言层）。

校验规则覆盖：必填字段、格式、一致性、条件必填、安全警告。
全量收集错误，一次性展示。
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass

from .config_loader import DEFAULT_MAX_TURNS
from .providers.endpoint_checks import CODE_AZURE_UNSUPPORTED, endpoint_warnings
from .providers.model_catalog import CATALOG
from .providers.provider_dialect import (
    BASE_URL_ENV_VAR,
    DialectError,
    infer_api_style,
    normalize_base_url,
    resolve_api_style,
    resolve_base_url,
)


# ── 数据结构 ──

@dataclass
class ValidationError:
    """校验错误。"""
    path: str           # 字段路径，如 "model.default"
    code: str           # 错误码，如 "MISSING_REQUIRED"
    message: str        # 人类可读的描述
    severity: str       # "error" | "warning"


# ── 常量 ──

#: 内置 provider 名单 —— **唯一真源 = 模型目录**（``providers/model_catalog.py``）。
#: 以前这里是硬编码的 4 个字面量，与目录漂移（目录有 doubao / moonshot / qwen，
#: 校验器不认）⇒ 自家内置名反而过不了校验（设计 docs/design/provider-endpoint.md D7）。
BUILTIN_PROVIDERS: frozenset[str] = frozenset(entry.id for entry in CATALOG)

#: 兼容旧名：历史调用方 / 第三方脚本可能 ``from ... import KNOWN_PROVIDERS``。
#: 语义已收敛为「内置名单」，与配置声明的键的并集见 :func:`known_providers`。
KNOWN_PROVIDERS = set(BUILTIN_PROVIDERS)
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

def validate_config(
    config: dict,
    registry=None,
    environ: Mapping[str, str] | None = None,
) -> list[ValidationError]:
    """校验合并后的配置。

    参数:
        config: 合并后的完整配置 dict
        registry: 注册表实例（可选，用于检查 ID 唯一性等）
        environ: 端点判据读的环境（默认 ``os.environ``）—— 生效端点 = env > yaml，
            注入一份固定映射可让用例与调用者的 shell 环境解耦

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

    # 模型端点（生效端点：格式 + 明文过网 / 缺版本段 / Azure 形态）· Model endpoint.
    errors.extend(_check_model_endpoint(config, environ))

    # 安全警告
    errors.extend(_check_security_warnings(config))

    # L4 环境变量覆盖（未命中 / 类型不符 / 别名碰撞）· Env overrides (D2)
    errors.extend(_check_env_overrides(environ))

    return errors


def _check_env_overrides(
    environ: Mapping[str, str] | None = None,
) -> list[ValidationError]:
    """``SHEPHERD_OVERRIDE_*`` 覆盖的诊断（设计评审 D2）· Env-override findings.

    severity 一律 ``error``：``SHEPHERD_OVERRIDE_`` 前缀是**显式意图声明**，
    静默丢弃是最坏的失败模式。loader 在应用时会抛 ``EnvOverrideError``（启动失败）；
    本函数让 ``profile validate`` 在不启动网关的前提下也能看见同样的问题。
    """
    from .config_loader import env_override_issues

    return [
        ValidationError(
            path=issue.variable,
            code=issue.code,
            message=issue.message,
            severity=issue.severity,
        )
        for issue in env_override_issues(environ)
    ]


def known_providers(config: dict) -> set[str]:
    """合法 provider 名 = ``config["providers"]`` 已声明的键 ∪ 内置名单（D7）。

    为什么要「∪ 」而不是二选一：内置名必须永远合法（自家目录里的名字不能反过来
    被校验器拒），而**自定义名**（``local-vllm`` 之类）只要在 ``providers`` 段声明过
    或配了 ``model.base_url`` 就是部署者有意为之，不该被名字挡住。
    """
    declared = set(((config or {}).get("providers") or {}).keys())
    return set(BUILTIN_PROVIDERS) | declared


def _check_model_endpoint(
    config: dict,
    environ: Mapping[str, str] | None = None,
) -> list[ValidationError]:
    """**生效端点**的格式校验（D5）+ 三条形态判据（明文 http / 缺版本段 / Azure）。

    判的是生效端点而不是 ``model.base_url`` —— 安装器向导把端点写进
    ``profile.env`` 的 ``SHEPHERD_BASE_URL``（env 优先级最高），只看 YAML 会让
    这条路径**完全绕过**明文告警（设计 ``docs/design/provider-endpoint.md`` §十）。

    级别：格式错误 / Azure 形态 = ``error``（``profile validate`` 会拦住），
    其余两条 = ``warning``（**绝不阻断** —— 内网明文 http 与「版本段由对端容错」
    都是合法部署形态，升级成 error 会让存量部署起不来）。

    判据本身在 :mod:`shepherd.providers.endpoint_checks`（运行时同一份）。
    """
    errors: list[ValidationError] = []
    model = config.get("model", {}) or {}
    env = os.environ if environ is None else environ
    providers = config.get("providers") or {}

    raw = resolve_base_url(model, providers, env)
    if not str(raw or "").strip():
        return errors

    # 生效来源决定报错路径：env 命中 ⇒ 告警指向 SHEPHERD_BASE_URL（照 YAML 找会白找）。
    env_value = str(env.get(BASE_URL_ENV_VAR) or "").strip()
    from_env = bool(env_value) and str(raw).strip() == env_value
    path = BASE_URL_ENV_VAR if from_env else "model.base_url"

    normalised, url_error = normalize_base_url(raw)
    if url_error:
        errors.append(ValidationError(
            path=path,
            code="FORMAT_INVALID",
            message=url_error,
            severity="error",
        ))
        return errors

    # 方言：显式优先，启发式兜底。非法显式值不在这里抛 —— 校验器的职责是
    # **收集**问题，`DialectError` 留给运行时（`LLM.from_merged_config`）报。
    try:
        api_style = resolve_api_style(model, providers, normalised, env)
    except DialectError:
        api_style = infer_api_style(normalised)

    for code, message in endpoint_warnings(normalised, api_style):
        errors.append(ValidationError(
            path=path,
            code=code,
            message=message,
            severity="error" if code == CODE_AZURE_UNSUPPORTED else "warning",
        ))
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

    # model.provider —— 合法名 = 配置已声明的键 ∪ 内置名单（D7）；
    # 未知名但配了 base_url ⇒ 放行 + 一条「非内置」提示（自定义端点是有意为之）。
    provider = model.get("provider", "")
    if provider:
        known = known_providers(config)
        if provider not in known:
            providers_cfg = config.get("providers") or {}
            provider_entry = providers_cfg.get(provider) or {}
            configured_base = model.get("base_url") or provider_entry.get("base_url")
            if configured_base:
                errors.append(ValidationError(
                    path="model.provider",
                    code="NOT_BUILTIN",
                    message=(
                        f"\"{provider}\" 不是内置 provider —— 已配 base_url，按自定义端点处理"
                        f"（内置名单: {', '.join(sorted(BUILTIN_PROVIDERS))}）"
                    ),
                    severity="warning",
                ))
            else:
                errors.append(ValidationError(
                    path="model.provider",
                    code="VALUE_INVALID",
                    message=(
                        f"\"{provider}\" 不是已知的 provider。可选: "
                        f"{', '.join(sorted(known))}"
                        "（自定义端点请同时填 model.base_url）"
                    ),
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

    # runtime.tool_loop_guardrails（工具空转守卫阈值，见 core/tool_loop_guard.py）
    guard = runtime.get("tool_loop_guardrails")
    if guard is not None:
        if not isinstance(guard, dict):
            errors.append(ValidationError(
                path="runtime.tool_loop_guardrails",
                code="TYPE_INVALID",
                message="必须是对象（键见 docs/design/core-loop.md §十）",
                severity="error",
            ))
        else:
            remind = guard.get("remind_at")
            if remind is not None and (
                not isinstance(remind, list)
                or not remind
                or any(
                    not isinstance(v, int) or isinstance(v, bool) or v < 2
                    for v in remind
                )
            ):
                errors.append(ValidationError(
                    path="runtime.tool_loop_guardrails.remind_at",
                    code="VALUE_INVALID",
                    message="必须是 ≥2 的整数列表，例如 [3, 5]",
                    severity="error",
                ))
            for key in (
                "block_after_consecutive",
                "block_after_total",
                "halt_after_consecutive",
                "halt_after_total",
            ):
                value = guard.get(key)
                if value is not None and (
                    not isinstance(value, int) or isinstance(value, bool) or value < 2
                ):
                    errors.append(ValidationError(
                        path=f"runtime.tool_loop_guardrails.{key}",
                        code="VALUE_INVALID",
                        message=f"必须是 ≥2 的整数，当前值: {value}",
                        severity="error",
                    ))
            preview = guard.get("args_preview_chars")
            if preview is not None and (
                not isinstance(preview, int) or isinstance(preview, bool)
                or not 50 <= preview <= 4000
            ):
                errors.append(ValidationError(
                    path="runtime.tool_loop_guardrails.args_preview_chars",
                    code="VALUE_INVALID",
                    message=f"必须在 50-4000 之间，当前值: {preview}",
                    severity="error",
                ))
            bc, hc = guard.get("block_after_consecutive"), guard.get("halt_after_consecutive")
            bt, ht = guard.get("block_after_total"), guard.get("halt_after_total")
            if isinstance(bc, int) and isinstance(hc, int) and bc >= hc:
                errors.append(ValidationError(
                    path="runtime.tool_loop_guardrails",
                    code="VALUE_INVALID",
                    message="block_after_consecutive 必须小于 halt_after_consecutive",
                    severity="error",
                ))
            if isinstance(bt, int) and isinstance(ht, int) and bt >= ht:
                errors.append(ValidationError(
                    path="runtime.tool_loop_guardrails",
                    code="VALUE_INVALID",
                    message="block_after_total 必须小于 halt_after_total",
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
