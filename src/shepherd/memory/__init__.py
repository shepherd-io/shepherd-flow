"""刻印引擎 — Gate + 容量管理 + 画像 + 三层记忆整理器 + 共享信号层 + 共享记忆作用域.

Design: docs/design/session-and-memory.md
"""

from .gate import MemoryGate, GateCandidate, GateResult
from .prefilter import ImprintPrefilter, PrefilterDecision, PrefilterStats
from .capacity import CapacityManager
from .profile_builder import ProfileBuilder, ProfileCurator, CuratorResult, ProfileTrait
from .signal_store import ContextSignal
from .shared import SharedMemoryManager, SharedMemory, InvalidScopeError, DuplicateError
from .cursor import UnreadCursor, legacy_cursor_key, LEGACY_CURSOR_SUFFIX
from .curator import MemoryCurator, CuratorReport

__all__ = [
    "MemoryGate",
    "GateCandidate",
    "GateResult",
    "ImprintPrefilter",
    "PrefilterDecision",
    "PrefilterStats",
    "CapacityManager",
    "ProfileBuilder",
    "ProfileCurator",
    "CuratorResult",
    "ProfileTrait",
    "ContextSignal",
    "SharedMemoryManager",
    "SharedMemory",
    "InvalidScopeError",
    "DuplicateError",
    "UnreadCursor",
    "legacy_cursor_key",
    "LEGACY_CURSOR_SUFFIX",
    "MemoryCurator",
    "CuratorReport",
]
