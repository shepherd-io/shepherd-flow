"""Provider package — registry, adapters, and cache monitoring.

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
]
