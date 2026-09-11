"""Cron module — scheduled job system and synchronous delegation.

Submodules:
- scheduler: CronScheduler — runs periodic jobs within Gateway
- delegate:  delegate_task() — synchronous parent→child task delegation

Design: docs/architecture.md
"""

from .delegate import (
    DelegationBlocked,
    DelegationError,
    DelegationTimeout,
    DelegateResult,
    delegate_task,
)
from .scheduler import CronScheduler

__all__ = [
    "CronScheduler",
    "delegate_task",
    "DelegateResult",
    "DelegationError",
    "DelegationTimeout",
    "DelegationBlocked",
]
