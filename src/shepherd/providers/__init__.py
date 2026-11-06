"""Provider package — registry, adapters, dialects, and cache monitoring.

Re-exports from submodules for backward compatibility:
  from shepherd.providers import Provider, ProviderRegistry

Design: docs/contracts/adapter-contract.md
"""

from shepherd.providers._registry import Provider, ProviderRegistry
from shepherd.providers.adapters import (
    ProviderAdapter,
    DeepSeekAdapter,
    OpenAIAdapter,
    AnthropicAdapter,
    GenericAdapter,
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
    OPENAI_CHAT_DIALECT,
    OPENAI_COMPLETION_DIALECT,
    REASONING_BLOCK_KEYS,
    REASONING_BLOCK_TYPES,
    REASONING_FIELDS,
    DialectError,
    ProviderDialect,
    infer_api_style,
    normalise_finish_reason,
    normalize_base_url,
    resolve_api_style,
    resolve_base_url,
    resolve_dialect,
    uses_max_completion_tokens,
)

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
