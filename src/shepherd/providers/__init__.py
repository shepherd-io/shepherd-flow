"""Provider package — registry, adapters, dialects, and cache monitoring.

Re-exports from submodules for backward compatibility:
  from shepherd.providers import Provider, ProviderRegistry

🔴 **惰性再导出（PEP 562）—— 别再改回 eager。**

    ``adapters`` 顶层 ``import httpx``。本文件曾 eager 导入它，于是**任何**对包内
    子模块的 import 都先执行本文件、顺手把 ``httpx`` 拉进 ``sys.modules``：
    ``import shepherd.providers.model_catalog``（窗口解析 → 配置校验 → 启动播报的
    远亲依赖）就在没有 httpx 的解释器上直接 ``ModuleNotFoundError``。2026-12-03 的
    ``ExecStartPost`` 事故正是这条链（见 docs/design/configuration.md §7.2）。
    现在：名字在**首次访问**时才导入对应子模块；对外契约（``__all__`` / ``dir()`` /
    ``from shepherd.providers import X``）一个不少。

Design: docs/contracts/adapter-contract.md
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from shepherd._lazy import lazy_getattr

#: 名字 → 提供它的子模块。子模块名自身也登记（`pkg.adapters` 属性访问与 eager 时代一致）。
_EXPORTS: dict[str, str] = {}


def _register(module: str, *names: str) -> None:
    for name in names:
        _EXPORTS[name] = module


_register("shepherd.providers._registry", "Provider", "ProviderRegistry")
_register(
    "shepherd.providers.adapters",
    "ProviderAdapter",
    "DeepSeekAdapter",
    "OpenAIAdapter",
    "AnthropicAdapter",
    "GenericAdapter",
    "get_adapter",
)
_register("shepherd.providers.cache_monitor", "CacheMetrics", "CacheMonitor")
_register(
    "shepherd.providers.provider_dialect",
    # 厂商方言（参数名 / 截断词汇 / 思考形态 · 契约 §7.2）
    "ProviderDialect",
    "DialectError",
    "DIALECTS",
    "ANTHROPIC_DIALECT",
    "OPENAI_CHAT_DIALECT",
    "OPENAI_COMPLETION_DIALECT",
    "OPENAI_RESPONSES_DIALECT",
    "GEMINI_DIALECT",
    "FINISH_LENGTH",
    "FINISH_STOP",
    "FINISH_TOOL_CALLS",
    "FINISH_VOCABULARY",
    "REASONING_FIELDS",
    "REASONING_BLOCK_TYPES",
    "REASONING_BLOCK_KEYS",
    "normalise_finish_reason",
    "resolve_dialect",
    "uses_max_completion_tokens",
    "validate_api_style_for_model",
    # 思考强度（reasoning_effort · 模型族判定与厂商映射唯一真源）
    "REASONING_EFFORT_VALUES",
    "MODEL_FAMILY_GPT6",
    "MODEL_FAMILY_DEEPSEEK_V41",
    "REASONING_REPLAY_FAMILIES",
    "detect_model_family",
    "requires_reasoning_history_preserved",
    # 模型端点（base URL · 设计 docs/design/provider-endpoint.md）
    "BASE_URL_ENV_VAR",
    "API_STYLE_ENV_VAR",
    "API_STYLES",
    "FULL_ENDPOINT_SUFFIXES",
    "normalize_base_url",
    "infer_api_style",
    "resolve_base_url",
    "resolve_api_style",
)
# 子模块名：`from shepherd.providers import model_catalog` 仍可用；登记后
# `shepherd.providers.adapters` 这类**属性访问**也不会因为「还没人 import 过」而消失。
_register("shepherd.providers._registry", "_registry")
_register("shepherd.providers.adapters", "adapters")
_register("shepherd.providers.cache_monitor", "cache_monitor")
_register("shepherd.providers.provider_dialect", "provider_dialect")
_register("shepherd.providers.model_catalog", "model_catalog")

__getattr__ = lazy_getattr(__name__, _EXPORTS)

__all__ = [
    "Provider",
    "ProviderRegistry",
    "ProviderAdapter",
    "DeepSeekAdapter",
    "OpenAIAdapter",
    "AnthropicAdapter",
    "GenericAdapter",
    "get_adapter",
    "CacheMetrics",
    "CacheMonitor",
    # 厂商方言（参数名 / 截断词汇 / 思考形态 · 契约 §7.2）
    "ProviderDialect",
    "DialectError",
    "DIALECTS",
    "ANTHROPIC_DIALECT",
    "OPENAI_CHAT_DIALECT",
    "OPENAI_COMPLETION_DIALECT",
    "OPENAI_RESPONSES_DIALECT",
    "GEMINI_DIALECT",
    "FINISH_LENGTH",
    "FINISH_STOP",
    "FINISH_TOOL_CALLS",
    "FINISH_VOCABULARY",
    "REASONING_FIELDS",
    "REASONING_BLOCK_TYPES",
    "REASONING_BLOCK_KEYS",
    "normalise_finish_reason",
    "resolve_dialect",
    "uses_max_completion_tokens",
    "validate_api_style_for_model",
    # 思考强度（reasoning_effort · 模型族判定与厂商映射唯一真源）
    "REASONING_EFFORT_VALUES",
    "MODEL_FAMILY_GPT6",
    "MODEL_FAMILY_DEEPSEEK_V41",
    "REASONING_REPLAY_FAMILIES",
    "detect_model_family",
    "requires_reasoning_history_preserved",
    # 模型端点（base URL · 设计 docs/design/provider-endpoint.md）
    "BASE_URL_ENV_VAR",
    "API_STYLE_ENV_VAR",
    "API_STYLES",
    "FULL_ENDPOINT_SUFFIXES",
    "normalize_base_url",
    "infer_api_style",
    "resolve_base_url",
    "resolve_api_style",
]

if TYPE_CHECKING:  # pragma: no cover - 只给类型检查器 / IDE，运行期不导入
    from shepherd.providers._registry import Provider, ProviderRegistry
    from shepherd.providers.adapters import (
        AnthropicAdapter,
        DeepSeekAdapter,
        GenericAdapter,
        OpenAIAdapter,
        ProviderAdapter,
        get_adapter,
    )
    from shepherd.providers.cache_monitor import CacheMetrics, CacheMonitor
    from shepherd.providers.provider_dialect import (
        ANTHROPIC_DIALECT,
        API_STYLE_ENV_VAR,
        API_STYLES,
        BASE_URL_ENV_VAR,
        DIALECTS,
        FINISH_LENGTH,
        FINISH_STOP,
        FINISH_TOOL_CALLS,
        FINISH_VOCABULARY,
        FULL_ENDPOINT_SUFFIXES,
        GEMINI_DIALECT,
        MODEL_FAMILY_DEEPSEEK_V41,
        MODEL_FAMILY_GPT6,
        OPENAI_CHAT_DIALECT,
        OPENAI_COMPLETION_DIALECT,
        OPENAI_RESPONSES_DIALECT,
        REASONING_BLOCK_KEYS,
        REASONING_BLOCK_TYPES,
        REASONING_EFFORT_VALUES,
        REASONING_FIELDS,
        REASONING_REPLAY_FAMILIES,
        DialectError,
        ProviderDialect,
        detect_model_family,
        infer_api_style,
        normalise_finish_reason,
        normalize_base_url,
        requires_reasoning_history_preserved,
        resolve_api_style,
        resolve_base_url,
        resolve_dialect,
        uses_max_completion_tokens,
        validate_api_style_for_model,
    )
