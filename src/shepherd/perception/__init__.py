"""Phase 6 — Perception layer: shared context perception and capability routing.

Submodules:
- signals:   Signal data classes (SharedMemorySignal, ProcessStepSignal, etc.)
- lens:      PerceptionLens — four-level filtering pipeline (L1→L2→L3→L4)
- perceiver: SharedContextPerceiver — query + filter + mark perceived
- scheduler: PerceptionScheduler — startup/idle/timer trigger management
- capability_matrix: CapabilityMatrix — auto capability derivation + assignee matching

Design: docs/architecture.md
"""

from . import signals, lens, perceiver, scheduler, capability_matrix

from .signals import (
    PerceptionSignal,
    SharedMemorySignal,
    ProcessStepSignal,
    NewSkillSignal,
    DeliverableSignal,
    SIGNAL_SHARED_MEMORY,
    SIGNAL_PROCESS_STEP,
    SIGNAL_NEW_SKILL,
    SIGNAL_DELIVERABLE,
)
from .lens import PerceptionLens
from .perceiver import SharedContextPerceiver
from .scheduler import PerceptionScheduler

__all__ = [
    # Modules
    "signals",
    "lens",
    "perceiver",
    "scheduler",
    "capability_matrix",
    # Signal types
    "PerceptionSignal",
    "SharedMemorySignal",
    "ProcessStepSignal",
    "NewSkillSignal",
    "DeliverableSignal",
    "SIGNAL_SHARED_MEMORY",
    "SIGNAL_PROCESS_STEP",
    "SIGNAL_NEW_SKILL",
    "SIGNAL_DELIVERABLE",
    # Core classes
    "PerceptionLens",
    "SharedContextPerceiver",
    "PerceptionScheduler",
]
