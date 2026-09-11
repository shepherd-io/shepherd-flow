"""Context management — Builder, Budget, Compressor, Injector, SkillIndex,

Design: docs/design/session-and-memory.md
GroupAware (Phase 1 Batch 2)."""

from .budget import TokenBudget, BudgetSnapshot
from .compressor import ContextCompressor, CompressionResult
from .injector import MemoryInjector
from .builder import ContextBuilder, AgentContext
from .skill_index import SkillIndexBuilder, SkillIndexEntry
from .group_aware import GroupAwareInjector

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
]
