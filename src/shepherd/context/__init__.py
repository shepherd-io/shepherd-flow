"""Context management — Builder, Budget, Compressor, Injector, SkillIndex,

Design: docs/design/session-and-memory.md
GroupAware."""

from .budget import TokenBudget, BudgetSnapshot
from .compressor import ContextCompressor, CompressionResult
from .injector import MemoryInjector
from .builder import ContextBuilder, AgentContext
from .skill_index import SkillIndexBuilder, SkillIndexEntry
from .group_aware import GroupAwareInjector
from .window import (
    CompressionPolicy,
    WindowResolution,
    compression_policy,
    effective_threshold,
    resolve_context_window,
    trigger_tokens,
)

__all__ = [
    "TokenBudget",
    "BudgetSnapshot",
    "ContextCompressor",
    "CompressionResult",
    "MemoryInjector",
    "ContextBuilder",
    "AgentContext",
    "SkillIndexBuilder",
    "SkillIndexEntry",
    "GroupAwareInjector",
    "CompressionPolicy",
    "WindowResolution",
    "compression_policy",
    "effective_threshold",
    "resolve_context_window",
    "trigger_tokens",
]
