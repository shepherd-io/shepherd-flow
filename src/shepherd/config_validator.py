"""配置校验器 — 手写校验规则，零第三方依赖（只用标准库 + 本仓库的目录 / 方言层）。

校验规则覆盖：必填字段、格式、一致性、条件必填、窗口与压缩语义、模型端点、
安全警告、环境变量覆盖、未知键。全量收集错误，一次性展示。
"""

from __future__ import annotations

import difflib
import os
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass

# 私名导入的理由：``_iter_leaves`` 是「dict 叶子遍历」的唯一实现，另抄一份就是下一次漂移
from .config_loader import (
    DEFAULT_MAX_TURNS,
    MAX_PARALLEL_TOOL_CALLS_MAX,
    MAX_PARALLEL_TOOL_CALLS_MIN,
    TOOL_RESULT_MAX_CHARS_MIN,
    _iter_leaves,
)
from .config_schema import CONFIG_SCHEMA, is_exempt
from .context.window import (
    COMPRESSION_TUNING_KEYS,
    DEPRECATED_THRESHOLD_KEY,
    WINDOW_MIN,
    known_window,
    resolve_context_window,
)
from .providers.endpoint_checks import CODE_AZURE_UNSUPPORTED, endpoint_warnings
from .providers.model_catalog import CATALOG
from .providers.provider_dialect import (
    BASE_URL_ENV_VAR,
    DialectError,
    infer_api_style,
    normalize_base_url,
    resolve_api_style,
    resolve_base_url,
    validate_api_style_for_model,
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
# 硬上限（防死循环的闸门本身）· Hard ceiling of the turn gate.
# 100 → 200（2026-12）：默认轮次放宽到 120（config_loader），硬上限必须留出
# 「运维者显式为本机 Profile 抬高预算」的余量 —— 上限若等于默认值，抬预算
# 立刻变成校验错误。超过 120 的取值仍然走 token 成本告警（见下）。
MAX_TURNS_MAX = 200
# 「轮次过高」告警阈值 = 内置默认值本身 · warn only above the built-in default.
# 默认值不是异常配置，显式高于默认才值得提示 token 风险；阈值必须由默认值推导 ——
# 旧实现固定写 50，默认值 20→60 之后会让所有未显式配置的 Profile 都误报「较高」。
MAX_TURNS_WARN_ABOVE = DEFAULT_MAX_TURNS
GATEWAY_TIMEOUT_MIN = 30
GATEWAY_TIMEOUT_MAX = 3600

# ── 未知键扫描 · Unknown-key scan ────────────────────────────
#
# 判据只有两个真源：``CONFIG_SCHEMA``（schema 认得吗）与 ``is_exempt``（豁免命名空间）。
# 为什么必须有这一档：``context_lenght: 524288`` 这种拼写错误以前一路绿灯 ——
# 「validate 通过」只能证明没写坏，不能证明键有效（写了一堆没人读的键，改也白改）。
UNKNOWN_KEY_CODE = "UNKNOWN_KEY"
#: 近似键（疑似拼写错误）单独一个码 —— 它的处置方式和普通未知键不同：
#: 普通未知键是「删掉或补登记」，近似键是「改个名字就对了」，所以文案必须给出建议键名。
TYPO_KEY_CODE = "SUSPECTED_TYPO_KEY"

#: 死键 · Dead config key —— **schema 认、代码没读**（``docs/design/configuration.md``
#: §2.1 的第二档）。判据与 ``profile get`` 的 ``dead`` 字段共用
#: :func:`shepherd.config_consumers.is_dead`：一处判据、两处上屏。
DEAD_CONFIG_CODE = "DEAD_CONFIG"

#: MCP 客户端配置档 · MCP client config issues（``docs/design/mcp-client.md``）.
#: 判据在 ``mcp/config.py::check_mcp_config``（与运行时解析共用同一份 ``_analyse``）：
#: server 名 / transport / 字段类型 / ``${VAR}`` 引用的**字面量凭据**都在那一档报。
MCP_CONFIG_INVALID_CODE = "MCP_CONFIG_INVALID"

#: 记忆注入数量档 · Memory injection limits（``memory.injection.*``）.
#: 值必须是正整数（``bool`` 不算整数）；非法值在这里报 error，解析方
#: （``context/injection_config.py``）也会 raise ValueError —— 不静默吞。
MEMORY_INJECTION_INVALID_CODE = "MEMORY_INJECTION_INVALID"

#: 能力域声明档 · Capability domains（``capabilities.capability_domains``）.
#: 形态非法（非 ``list`` / 含非字符串）报 **warning**、不阻断：读侧
#: （``perception/capability_matrix.py``）跳过坏项、派生索引投影
#: （``profile_index._capability_domains_json``）整列记 ``NULL``。
#: 报出来的目的只是「让人看见那行声明没生效」，不是把整份配置判红。
CAPABILITY_DOMAINS_INVALID_CODE = "CAPABILITY_DOMAINS_INVALID"

#: 模型 API Key 的环境变量引用未设置 / 为空（warning，不阻断）· Unset API-key env.
API_KEY_ENV_UNSET_CODE = "API_KEY_ENV_UNSET"

#: 近似键判据 · Near-miss thresholds。
#: 先按**同父兄弟**比（``model.context_lenght`` ↔ ``model.context_length``），
#: 0.80 就够 —— 同一层里互相像才说明是手滑；再退到**同深度**全表比，阈值抬到
#: 0.86（跨父节点还像，必须更像才算，否则 ``mode`` 会被建议成 ``model`` 这种噪声）。
TYPO_SIBLING_CUTOFF = 0.80
TYPO_GLOBAL_CUTOFF = 0.86

#: 近似键这一档的级别 · Severity of the near-miss tier.
#: 🔴 上线顺序是**先 warning、后 error**：存量实例里还有 schema 未
#: 登记的键（baseline 见交付清单），一上来就 error 会让 ``profile validate`` 与
#: ``profile set`` 的写前校验对存量配置一片红。baseline 清完后的后续卡把这一行改成
#: ``"error"`` 即完成升级 —— 判据与文案都不用再动。
TYPO_SEVERITY = "warning"


# ── 主入口 ──

def validate_config(
    config: dict,
    registry=None,
    environ: Mapping[str, str] | None = None,
    declared_keys: Iterable[str] | None = None,
) -> list[ValidationError]:
    """校验合并后的配置。

    参数:
        config: 合并后的完整配置 dict
        registry: 注册表实例（可选，用于检查 ID 唯一性等）
        environ: 端点判据读的环境（默认 ``os.environ``）—— 生效端点 = env > yaml，
            注入一份固定映射可让用例与调用者的 shell 环境解耦
        declared_keys: **配置文件里真的写了的键**（``origin`` 里非 L0 的路径）。
            两个判据用它：①「``enabled: false`` 与调参键并存」这类**意图冲突**；
            ②未知键扫描补上 origins 记不到的键（值为 null 的写入被 origins 跳过，
            见 :func:`_check_unknown_keys`）。缺省 ``None`` ⇒ 不判冲突，未知键只看合并视图。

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

    # 未知键（schema 不认识 / 疑似拼写错误）· Unknown keys.
    errors.extend(_check_unknown_keys(config, declared_keys))

    # 死键（schema 有、代码没读）· Dead config keys.
    errors.extend(_check_dead_config(declared_keys))
    # 工具可见性三键：冲突 / 别名拆半 / 弃用键（DEPRECATED）
    errors.extend(_check_tool_visibility_lists(config))
    # 能力域声明形态（非 list / 含非字符串 ⇒ warning）
    errors.extend(_check_capability_domains(config))
    errors.extend(_check_deprecated_keys(declared_keys))

    # MCP 客户端配置（server 条目 / transport / 凭据引用）· MCP client config.
    errors.extend(_check_mcp(config))

    # 记忆注入数量（正整数；非法值明确报错）· Memory injection limits.
    errors.extend(_check_memory_injection(config))

    # 模型窗口 / 压缩语义（D8·D9 + 别名降级）· Window & compression semantics.
    errors.extend(_check_window_and_compression(config, declared_keys))

    # 模型端点（生效端点：格式 + 明文过网 / 缺版本段 / Azure 形态）· Model endpoint.
    errors.extend(_check_model_endpoint(config, environ))

    # 安全警告
    errors.extend(_check_security_warnings(config, environ))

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

    # 官方 host 上的 GPT-6.x 配 openai_chat ⇒ 配置期明确报错（Responses 才支持
    # 工具调用）；第三方 relay 不受影响。级别 = error。
    try:
        validate_api_style_for_model(
            str(model.get("default") or ""), normalised, api_style
        )
    except DialectError as exc:
        errors.append(ValidationError(
            path="model.api_style",
            code="API_STYLE_REQUIRES_RESPONSES",
            message=str(exc),
            severity="error",
        ))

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

    # runtime.closeout_turns（预留收尾轮：最后 N 轮不给工具，强制产出文本）
    # 判据是**预留轮必须小于预算**：`closeout_turns >= max_turns` 等价于「整轮都不给
    # 工具」，会把一个本该干活的 run 变成只会说话的空壳 —— 配错要早响，不要等线上。
    closeout_turns = runtime.get("closeout_turns")
    if closeout_turns is not None:
        _bad_type = not isinstance(closeout_turns, int) or isinstance(closeout_turns, bool)
        _turns = max_turns if isinstance(max_turns, int) else DEFAULT_MAX_TURNS
        if _bad_type or closeout_turns < 0 or closeout_turns >= max(_turns, 2):
            errors.append(ValidationError(
                path="runtime.closeout_turns",
                code="VALUE_INVALID",
                message=(
                    f"必须是非负整数且小于 runtime.max_turns（当前 max_turns: {_turns}），"
                    f"当前值: {closeout_turns}"
                ),
                severity="error",
            ))

    # runtime.tool_result_max_chars（单个 tool_result 进入 messages 的字符上限）
    trmc = runtime.get("tool_result_max_chars")
    if trmc is not None:
        _bad_trmc = (
            not isinstance(trmc, int)
            or isinstance(trmc, bool)
            or trmc < TOOL_RESULT_MAX_CHARS_MIN
        )
        if _bad_trmc:
            errors.append(ValidationError(
                path="runtime.tool_result_max_chars",
                code="VALUE_INVALID",
                message=(
                    f"必须是不小于 {TOOL_RESULT_MAX_CHARS_MIN} 的整数，"
                    f"当前值: {trmc}"
                ),
                severity="error",
            ))

    # runtime.max_parallel_tool_calls（并行工具组滚动池上限；1 = 串行）
    mptc = runtime.get("max_parallel_tool_calls")
    if mptc is not None:
        _bad_mptc = (
            not isinstance(mptc, int)
            or isinstance(mptc, bool)
            or mptc < MAX_PARALLEL_TOOL_CALLS_MIN
            or mptc > MAX_PARALLEL_TOOL_CALLS_MAX
        )
        if _bad_mptc:
            errors.append(ValidationError(
                path="runtime.max_parallel_tool_calls",
                code="VALUE_INVALID",
                message=(
                    f"必须在 {MAX_PARALLEL_TOOL_CALLS_MIN}-{MAX_PARALLEL_TOOL_CALLS_MAX} 之间，"
                    f"当前值: {mptc}"
                ),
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


# ── 未知键 · Unknown keys ────────────────────────────────────


def _check_unknown_keys(
    config: dict,
    declared_keys: Iterable[str] | None = None,
) -> list[ValidationError]:
    """schema 不认识的键 · Keys the schema does not know.

    为什么值得一档检查：``validate`` 以前只判「写坏了没有」（必填 / 类型 / 一致性…），
    一个 ``context_lenght: 524288`` 能一路绿灯 —— 而它**既没生效也没报错**，
    是最贵的失败形态（以为调了参，其实调的是一个没人读的名字）。

    判据全部**复用既有真源**，不另造一套：

    - 「schema 认得吗」 ⇒ :data:`CONFIG_SCHEMA` 的键集合（唯一元数据表）
    - 「属不属于豁免命名空间」 ⇒ :func:`is_exempt`（``profile.*`` / ``providers.*`` /
      ``deployment.<platform>.*`` / ``custom.*`` / ``x-*`` / ``mcp.servers.*``
      由 Profile / 平台自管）
    - 「代码里有人读它吗」 ⇒ :func:`shepherd.config_consumers.scan_consumers`
      （与 ``profile get`` 的 ``refs`` 同一份扫描结果，不重复造扫描器）
    - 「像哪个已知键」 ⇒ :mod:`difflib` 的近似匹配

    扫描范围：**整份合并配置的叶子 ∪ ``declared_keys``**。为什么不是只看
    ``declared_keys``：``origins`` 记叶子时**故意跳过值为 null 的覆盖层条目**
    （``_record_layer(skip_none=True)``，因为 yaml 里的 null 不生效、合并时保留基值），
    于是 ``context_lenght: null`` 这种「写了但不生效」的拼错键在 origins 里根本没有记录 ——
    只信它就会漏掉最典型的空值键盘。合并视图里它仍在（基值没有这个键 ⇒ 原样保留），
    所以两边取并集：
    ``DEFAULT_CONFIG`` 的每个叶子都必须有 spec（``tests/test_config_schema.py`` 守），
    于是合并视图里 schema 不认识的叶子只可能来自实例层 / Profile 层（或 L4 覆盖）的文件。
    """
    candidates = {path for path, _value in _iter_leaves(config) if path}
    if declared_keys is not None:
        candidates.update(str(path) for path in declared_keys if path)

    unknown = sorted(
        path for path in candidates if path not in CONFIG_SCHEMA and not is_exempt(path)
    )
    if not unknown:
        return []

    scan = _consumer_scan()
    errors: list[ValidationError] = []
    for path in unknown:
        refs = scan.refs_for(path) if scan is not None else []
        dynamic = scan.is_dynamic(path) if scan is not None else False
        # 有消费者 ⇒ 是**有效键**（改了会生效），只是没登记进 schema ⇒ 绝不建议改名
        suggestion = None if refs else _suggest_known_key(path)
        errors.append(ValidationError(
            path=path,
            code=TYPO_KEY_CODE if suggestion else UNKNOWN_KEY_CODE,
            message=_unknown_key_message(path, refs, dynamic, suggestion),
            severity=TYPO_SEVERITY if suggestion else "warning",
        ))
    return errors


def _check_dead_config(
    declared_keys: Iterable[str] | None = None,
) -> list[ValidationError]:
    """死键：schema 认这个键，本仓代码里却**没有读取点** · Dead config keys.

    为什么必须有这一档：`UNKNOWN_KEY` 管的是「配置里有、schema 没有」，
    `DEAD_CONFIG` 管**反方向** ——「schema 有、代码没读」。少了它，一份
    ``capabilities.toolsets: [file, terminal]`` 的配置会一路绿灯，而运行时不看这个
    键（工具面由 ``capabilities.allowed_tools`` 决定）：人改了「工具的可用范围」，
    什么也没变，也没有任何信号 —— 与拼错键同价的失败形态。

    判据（**只有一处实现**）：:func:`shepherd.config_consumers.is_dead` ——
    ``profile get`` 的 ``dead`` 字段与 ``profile get --all`` 的「死键」段调的是同一个
    函数。这里**不**另立一份清单：schema 里手写 ``dead: true`` 就是第二份真源，
    而它必然先于代码腐坏（ADR 已否决这一形态）。也**不**用 ``reload="never"`` 当判据：
    那是作者声明，读取点才是事实；两者打架时照事实报。

    只看 ``declared_keys``（配置文件里**真的写了**的键）：
    ``DEFAULT_CONFIG`` 里那批死键没有消费者，合并视图里**人人都有** —— 照合并视图报，
    每一份 Profile 的 ``validate`` 都会多出十来条与它无关的警告，红灯一多就没人看了
    （与「registry 卫生不计入退出码」同一条理由）。真正值得喊的是「**你**写了这个键，
    它不生效」。``declared_keys is None`` ⇒ 分不清「人写了」与「L0 默认」⇒ 不判
    （宁可漏，不可谎）。

    级别：``warning``。存量配置里可能有历史遗留的死键，一上来 error 会让
    ``profile validate`` 与 ``set`` 的写前校验对存量配置一片红；``--strict`` 会让
    warning 按失败计，需要收紧时走那条路。
    """
    if declared_keys is None:
        return []
    declared = {str(path) for path in declared_keys if path}
    if not declared:
        return []

    scan = _consumer_scan()
    if scan is None:  # 扫描器跑不起来 ⇒ 不判（未知键那档照报，只是没有消费者信息）
        return []

    from .config_consumers import is_dead

    errors: list[ValidationError] = []
    for path in sorted(declared):
        if path not in CONFIG_SCHEMA:
            continue  # 未知键归 UNKNOWN_KEY 那档，两档不重叠
        if not is_dead(path, scan):
            continue
        errors.append(ValidationError(
            path=path,
            code=DEAD_CONFIG_CODE,
            message=(
                "schema 认这个键，但本仓代码里没有任何读取点 —— 写了不生效，"
                "改了也白改：要么删掉它（别让人以为调了参），要么接线后再写；"
                f"复核用 `shepherd profile get <profile> {path}`（--json 里有 refs）"
            ),
            severity="warning",
        ))
    return errors


def _check_memory_injection(config: dict) -> list[ValidationError]:
    """``memory.injection.*``：每个数量必须是正整数（``bool`` 不算整数）。

    默认值来自 ``DEFAULT_CONFIG``；这里只判「人写进来的值合不合法」。
    只校验**存在**的键 —— 缺键由合并视图（L0 默认）补齐。
    """
    from .context.injection_config import INJECTION_KEYS

    errors: list[ValidationError] = []
    memory = config.get("memory")
    if memory is None:
        return errors
    if not isinstance(memory, Mapping):
        errors.append(ValidationError(
            path="memory",
            code=MEMORY_INJECTION_INVALID_CODE,
            message=f"memory 必须是对象（map），当前值: {memory!r}",
            severity="error",
        ))
        return errors
    injection = memory.get("injection")
    if injection is None:
        return errors
    if not isinstance(injection, Mapping):
        errors.append(ValidationError(
            path="memory.injection",
            code=MEMORY_INJECTION_INVALID_CODE,
            message=f"memory.injection 必须是对象（map），当前值: {injection!r}",
            severity="error",
        ))
        return errors
    for key in INJECTION_KEYS:
        if key not in injection:
            continue
        value = injection[key]
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            errors.append(ValidationError(
                path=f"memory.injection.{key}",
                code=MEMORY_INJECTION_INVALID_CODE,
                message=f"必须是正整数（≥ 1），当前值: {value!r}",
                severity="error",
            ))
    return errors


def _check_mcp(config: dict) -> list[ValidationError]:
    """MCP 客户端配置的静态校验 · Static checks for the ``mcp`` block.

    判据**只有一处**：``mcp/config.py::check_mcp_config``（与 ``parse_mcp_config`` 共用
    ``_analyse``）。这里只负责把它的发现挂进 ``validate`` 的输出，不另抄一份规则。

    为什么需要这一档：``mcp.servers.`` 是豁免命名空间（server 名由 Profile 自定），
    UNKNOWN_KEY 那档不判它；没有本档，写错字段名 / 写错 transport / 把凭据写成
    字面量都会**静默**通过 validate —— 然后在运行时才以「连不上」的形态出现。
    """
    from .mcp.config import check_mcp_config

    return [
        ValidationError(
            path=issue.path,
            code=MCP_CONFIG_INVALID_CODE,
            message=issue.message,
            severity="error",
        )
        for issue in check_mcp_config(config)
    ]


#: 可见性冲突的键路径（报错落在**加法**那一侧：人是在「要打开」时才发现两边都写了）
TOOL_VISIBILITY_CONFLICT_CODE = "TOOL_VISIBILITY_CONFLICT"
#: 别名拆半（``issue_delete`` 禁了、``story_delete`` 没禁 ⇒ 同一个能力还留着一半）
TOOL_ALIAS_SPLIT_CODE = "TOOL_ALIAS_SPLIT"


def _as_name_list(raw: object) -> list[str]:
    """把一个工具名清单读成 ``list[str]``（**只认列表/元组/逗号串**，读不懂 ⇒ 空）.

    形状错误由 ``_check_format`` 那一档负责报（schema 声明是 ``list``）；
    这里宽松读，是为了让「冲突」这条判据不至于因为形状坏掉而连坐。
    """
    if isinstance(raw, str):
        return [part.strip() for part in raw.split(",") if part.strip()]
    if isinstance(raw, (list, tuple, set, frozenset)):
        return [str(n).strip() for n in raw if str(n).strip()]
    return []


def _check_tool_visibility_lists(config: dict) -> list[ValidationError]:
    """工具可见性三键的**一致性** · Consistency of the three visibility keys.

    两条判据：

    ① ``disabled_tools ∩ enabled_tools ≠ ∅`` ⇒ **error**。
       「同一个工具既是禁又是许」没有合理语义：装配期的任何取舍都是替人做决定
       （按禁用处理 = 加法静默失效；按放行处理 = 减法静默失效）。⇒ 让人选一个。

    ② 别名拆半 ⇒ **warning**（``TOOL_ALIAS_SPLIT``）。
       ``issue_delete`` 与 ``story_delete`` 是**同一把刀的两个名字**
       （``tool_policy.TOOL_ALIASES``）。黑名单只看名字，禁一个不禁另一个，
       等于「把刀收起来一半」—— 而且现场看起来完全正常。

    ⚠️ 不在这里判「名字是不是真工具」：校验器拿不到注册表（装配期才知道装了什么），
       那一档由 ``core/loop.py::_apply_tool_visibility`` 现场 warning 出来。
    """
    capabilities = config.get("capabilities")
    if not isinstance(capabilities, dict):
        return []

    errors: list[ValidationError] = []
    disabled = _as_name_list(capabilities.get("disabled_tools"))
    enabled = _as_name_list(capabilities.get("enabled_tools"))

    conflicts = sorted(set(disabled) & set(enabled))
    if conflicts:
        errors.append(ValidationError(
            path="capabilities.enabled_tools",
            code=TOOL_VISIBILITY_CONFLICT_CODE,
            message=(
                f"同一批工具既在 disabled_tools 又在 enabled_tools：{', '.join(conflicts)}。"
                "「既是禁又是许」没有合理语义（装配期只能猜一个方向），"
                "请二者择一：不要它就留在 disabled_tools，要它就留进 enabled_tools"
            ),
            severity="error",
        ))

    # 别名拆半：同一个能力的两个名字只处理了一半（黑名单最容易犯的错）
    if disabled or enabled:
        from .tools.tool_policy import TOOL_ALIASES

        for names, key in ((disabled, "disabled_tools"), (enabled, "enabled_tools")):
            chosen = set(names)
            for alias, base in TOOL_ALIASES.items():
                if (alias in chosen) != (base in chosen):
                    half = alias if alias in chosen else base
                    other = base if alias in chosen else alias
                    errors.append(ValidationError(
                        path=f"capabilities.{key}",
                        code=TOOL_ALIAS_SPLIT_CODE,
                        message=(
                            f"{key} 里只处理了别名的一半：{half} 在名单里，{other} 不在。"
                            f"两者是同一个工具的两个名字（{alias} = {base}），"
                            f"分开写等于同一个能力还留着一半 —— 要么两个都写，要么都不写"
                        ),
                        severity="warning",
                    ))
    return errors


def _check_capability_domains(config: dict) -> list[ValidationError]:
    """``capabilities.capability_domains`` 的形态 · Shape of the declared domains.

    schema 声明的类型是 ``list``；本档多查一项「列表里是不是全是字符串」。

    级别 ``warning`` 是刻意的（设计 docs/design/profile-registry.md §5.4）：
    声明形态坏掉**不阻断**运行 —— 读侧跳过坏项、派生索引该列记 ``NULL``
    （= 无声明）。但也不能一声不响：静默忽略正是「写了不生效」那种最难查的失败。
    """
    capabilities = config.get("capabilities")
    if not isinstance(capabilities, Mapping):
        return []
    if "capability_domains" not in capabilities:
        return []
    raw = capabilities.get("capability_domains")
    if isinstance(raw, list) and all(isinstance(item, str) for item in raw):
        return []

    if not isinstance(raw, list):
        message = (
            "capabilities.capability_domains 必须是字符串列表（list[str]），"
            f"当前值: {raw!r}。不阻断运行：该声明按「无声明」处理"
            "（派生索引该列记 NULL）"
        )
    else:
        bad = [item for item in raw if not isinstance(item, str)]
        message = (
            "capabilities.capability_domains 只能含字符串，当前有非字符串成员: "
            f"{bad!r}。非字符串成员会被忽略，派生索引该列记 NULL"
        )
    return [ValidationError(
        path="capabilities.capability_domains",
        code=CAPABILITY_DOMAINS_INVALID_CODE,
        message=message,
        severity="warning",
    )]


def _check_deprecated_keys(
    declared_keys: Iterable[str] | None = None,
) -> list[ValidationError]:
    """弃用键 · Deprecated keys —— **写了**才报（info）.

    判据只有一个真源：``CONFIG_SCHEMA[path].deprecated``（人工登记的第二份清单必然漂移，
    与 DEAD_CONFIG 同一理由）。

    级别 ``info`` 是刻意的：弃用键**仍然读兼容**，报 error 会把存量配置直接判红；
    但也不能一声不响 —— 那正是 ``capabilities.allowed_tools`` 的病：人以为自己在
    维护工具面，其实那份清单从写下那天起就不再收录新工具。

    文案里带 ``note``（为什么弃用 / 怎么换算），让人当场能把键改对。
    """
    if declared_keys is None:
        return []
    errors: list[ValidationError] = []
    for path in sorted({str(p) for p in declared_keys if p}):
        spec = CONFIG_SCHEMA.get(path)
        if spec is None or not getattr(spec, "deprecated", False):
            continue
        guidance = f" —— {spec.note}" if spec.note else ""
        replacement = (
            f"替换键：{spec.replaced_by}。" if getattr(spec, "replaced_by", None) else ""
        )
        errors.append(ValidationError(
            path=path,
            code="DEPRECATED_KEY",
            message=(
                f"键已弃用（DEPRECATED）：读兼容仍生效，但不要再写新的。{replacement}{guidance}"
            ),
            severity="info",
        ))
    return errors


def _consumer_scan():
    """消费者扫描结果（导入 / 读取失败 ⇒ ``None``，未知键照报，只是不带消费者信息）.

    懒导入：校验器的导入链保持扁平（``config_consumers`` 会走 ``ast`` 扫全包，
    只在真的出现未知键时才付这份代价）。异常只兜「扫描器根本跑不起来」这一档
    —— 逐文件的解析失败由扫描器自己吞掉（见 ``_scan``），不该漏到这里。
    """
    try:
        from .config_consumers import scan_consumers

        return scan_consumers()
    except (ImportError, OSError):  # pragma: no cover - 扫描器跑不起来时降级
        return None


def _suggest_known_key(path: str) -> str | None:
    """给疑似拼错的键找一个最像的 schema 键 · Closest schema key, if any.

    两级判据（顺序有意义）：

    1. **同父兄弟**：``model.context_lenght`` 与 ``model.context_length`` 只差一个
       字母 —— 同一层里互相像，基本就是手滑（阈值 0.80）。
    2. **同深度全表**：父段也拼错了（``modle.context_length``）时，同父比较找不到东西，
       退到全表比；但只有**更像**才算（0.86），否则 ``mode`` 会被建议成 ``model``。
    """
    parent, _sep, leaf = path.rpartition(".")
    siblings = [key for key in CONFIG_SCHEMA if key.rpartition(".")[0] == parent]
    sibling_leaves = [key.rpartition(".")[2] for key in siblings]
    match = difflib.get_close_matches(leaf, sibling_leaves, n=1, cutoff=TYPO_SIBLING_CUTOFF)
    if match:
        return f"{parent}.{match[0]}" if parent else match[0]

    depth = path.count(".")
    pool = [key for key in CONFIG_SCHEMA if key.count(".") == depth]
    match = difflib.get_close_matches(path, pool, n=1, cutoff=TYPO_GLOBAL_CUTOFF)
    return match[0] if match else None


def _unknown_key_message(
    path: str,
    refs: list[str],
    dynamic: bool,
    suggestion: str | None,
) -> str:
    """未知键的文案：**谁认不认它**比「它错了」更有用 · Explain who doesn't know it.

    三支（顺序有意义）：精确读取点 > 动态块 > 真没人读。近似键建议只在
    「没有精确读取点」时给 —— 一个被代码读着的键不是拼写错误，改名才会出事。
    """
    if refs:
        return (
            f"schema 未登记该键，但代码里有 {len(refs)} 处读取点（{refs[0]}）—— "
            "它是有效键（改了会生效），只是没进 CONFIG_SCHEMA 的元数据表；"
            "请补登记，别当拼写错误删掉"
        )
    if dynamic:
        message = "schema 未登记该键；所属块被变量键整体读取，静态扫描无法确认消费者（不据此判死）"
    else:
        message = "schema 未登记该键；本仓代码里没有它的读取点 —— 写了不生效"
    if suggestion:
        message += f"。疑似拼写错误，建议改为 {suggestion}"
    return message


# ── 模型窗口 / 压缩语义 · Window & compression semantics ──────


def _check_window_and_compression(
    config: dict,
    declared_keys: Iterable[str] | None = None,
) -> list[ValidationError]:
    """窗口与压缩的语义校验（设计 §2.3 · 决策 D8/D9）.

    三类判据：

    1. **旧键降级** —— ``model.compress_threshold`` 是只读别名（读兼容），
       `validate` 报 ``DEPRECATED_KEY``（warning）并给出替换命令；不阻断。
    2. **窗口** —— 低于 ``WINDOW_MIN`` ⇒ error；高于**已知**窗口 ⇒
       ``CONTEXT_EXCEEDS_WINDOW`` error（请求必被拒或静默截断：晚失败比早失败贵）；
       模型窗口**未知且未声明** ⇒ 一条 warning（``context_length_verified: true``
       时降为 info 并注明「人工声明」—— 压得掉告警，但要留痕）。
    3. **压缩意图冲突** —— ``enabled: false`` 与 ``threshold`` /
       ``protect_last_n`` **并存**（只算配置文件里真的写了的键）⇒ ``COMPRESSION_CONFLICT``：
       运行时保守地**保持压缩开**（改了不生效比改了生效安全），等人拍。
       （``target_ratio`` 已退役：#616 起不参与本判据。）
    """
    errors: list[ValidationError] = []
    model = config.get("model", {}) or {}
    declared = set(declared_keys) if declared_keys is not None else set()

    # ① 旧键降级
    legacy = model.get("compress_threshold")
    if legacy is not None:
        errors.append(ValidationError(
            path=DEPRECATED_THRESHOLD_KEY,
            code="DEPRECATED_KEY",
            message=(
                f"已弃用（当前值 {legacy}）：读兼容仍然生效，但新真源是 "
                f"context.compression.threshold。替换："
                f"shepherd profile set <profile> context.compression.threshold {legacy}"
                f"，然后从 profile.yaml 删掉本键"
            ),
            severity="warning",
        ))

    # ② 窗口
    verified = model.get("context_length_verified") is True
    declared_length = model.get("context_length")
    if declared_length is not None:
        if not isinstance(declared_length, int) or isinstance(declared_length, bool):
            errors.append(ValidationError(
                path="model.context_length",
                code="TYPE_INVALID",
                message=f"必须是整数（或 null = 未声明），当前值: {declared_length!r}",
                severity="error",
            ))
        elif declared_length < WINDOW_MIN:
            errors.append(ValidationError(
                path="model.context_length",
                code="CONTEXT_BELOW_MINIMUM",
                message=(
                    f"上下文窗口 {declared_length:,} 低于最小可用窗口 {WINDOW_MIN:,}"
                    "（低于它压缩与预算都没有余量，配了也用不了）"
                ),
                severity="error",
            ))
        else:
            known = known_window(str(model.get("default") or ""))
            if known is not None and declared_length > known[0]:
                errors.append(ValidationError(
                    path="model.context_length",
                    code="CONTEXT_EXCEEDS_WINDOW",
                    message=(
                        f"声明的窗口 {declared_length:,} 高于已知窗口 {known[0]:,}"
                        f"（来源 {known[1]}）—— 超出部分请求会被拒或静默截断，"
                        "晚失败比早失败贵；确实如此请改名单/核验标记"
                    ),
                    severity="error",
                ))
    elif known_window(str(model.get("default") or "")) is None:
        resolved = resolve_context_window(config, warn=lambda _msg: None)
        errors.append(ValidationError(
            path="model.context_length",
            code="CONTEXT_WINDOW_UNKNOWN",
            message=(
                f"{resolved.describe()} —— 模型窗口未知且未显式声明，按兜底 "
                f"{resolved.context_length:,} 计；声明它并置 "
                "model.context_length_verified: true 可压掉此提示（人工声明留痕）"
                if not verified
                else (
                    f"人工声明的窗口未写在配置里（verified=true 但未声明 "
                    f"context_length）—— 生效值仍按兜底 {resolved.context_length:,}"
                )
            ),
            severity="info" if verified else "warning",
        ))

    # ③ 压缩意图冲突（只有拿到「写了哪些键」才判 —— 不猜）
    compression = (config.get("context") or {}).get("compression") or {}
    if declared and compression.get("enabled") is False:
        tuning = [key for key in COMPRESSION_TUNING_KEYS if key in declared]
        if tuning:
            message = (
                "enabled: false 与调参键并存（"
                + ", ".join(tuning)
                + "）：运行时**保守地保持压缩开**（否则关掉压缩会静默放大溢出风险），"
                "请二选一 —— 要关就删掉调参键，要调就把 enabled 改成 true"
            )
            if compression.get("preserve_reasoning_history") is True:
                from .providers.provider_dialect import requires_reasoning_history_preserved

                if requires_reasoning_history_preserved(str(model.get("default") or "")):
                    message += (
                        "；但本模型族需要 reasoning replay 且已设 "
                        "context.compression.preserve_reasoning_history: true ⇒ "
                        "运行时仍跳过压缩"
                    )
            errors.append(ValidationError(
                path="context.compression.enabled",
                code="COMPRESSION_CONFLICT",
                message=message,
                severity="warning",
            ))

    return errors


# ── 安全警告 ──

def _check_security_warnings(
    config: dict,
    environ: Mapping[str, str] | None = None,
) -> list[ValidationError]:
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
    key_env = str(model.get("api_key_env") or "").strip()
    if not key_env:
        errors.append(ValidationError(
            path="model.api_key_env",
            code="MISSING_RECOMMENDED",
            message="未配置 API Key 环境变量引用，模型调用将失败",
            severity="warning",
        ))
    else:
        # 引用存在但解析后的环境里没有值（未设置 / 空串）⇒ warning，不阻断：
        # 「引用了哪个变量」和「这个变量当前有没有值」是两件事，缺值只在运行期
        # 调模型时才炸，配置校验期先把缺的变量名说清。
        env = os.environ if environ is None else environ
        if not str(env.get(key_env) or "").strip():
            errors.append(ValidationError(
                path="model.api_key_env",
                code=API_KEY_ENV_UNSET_CODE,
                message=(
                    f"model.api_key_env 指向的环境变量 {key_env} 未设置或为空 —— "
                    f"请在 shared.env / profile.env 或进程环境中设置 {key_env}，"
                    "否则模型调用会失败"
                ),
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
    info_count = sum(1 for e in errors if e.severity == "info")

    suffix = f", {info_count} info" if info_count else ""
    if err_count == 0:
        lines = [f"⚠ 配置校验通过但有 {warn_count} 个警告{suffix}", ""]
    else:
        lines = [f"✗ 配置校验失败 ({err_count} errors, {warn_count} warnings{suffix})", ""]

    # 先输出 error，再 warning，最后 info
    order = {"error": 0, "warning": 1}
    sorted_errors = sorted(errors, key=lambda e: order.get(e.severity, 2))

    for err in sorted_errors:
        tag = {"error": "ERROR", "warning": "WARNING"}.get(err.severity, "INFO")
        lines.append(f"[{tag}] {err.path}: {err.code}")
        lines.append(f"  {err.message}")
        lines.append("")

    return "\n".join(lines)
