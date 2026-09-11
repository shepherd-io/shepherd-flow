"""刻印引擎 — Gate + 容量管理 + 画像 + 三层记忆整理器 + 共享信号层 + v1.2 共享记忆作用域 (Phase 1-6 + 三角-A).

Design: docs/design/session-and-memory.md
"""

from .gate import MemoryGate, GateCandidate, GateResult
from .capacity import CapacityManager
from .profile_builder import ProfileBuilder, ProfileCurator, CuratorResult, ProfileTrait
from .signal_store import ContextSignal
from .shared import SharedMemoryManager, SharedMemory, InvalidScopeError, DuplicateError
from .cursor import UnreadCursor
from .curator import MemoryCurator, CuratorReport

__all__ = [
    "MemoryGate",
    "GateCandidate",
    "GateResult",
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
    "MemoryCurator",
    "CuratorReport",
]
