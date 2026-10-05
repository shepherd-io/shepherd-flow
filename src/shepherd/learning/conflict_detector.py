"""ConflictDetector + ConflictResolver.

Detects contradictory facts in memory and resolves them via confidence
and source-reliability ranking.

Usage::

    from shepherd.memory_backend import ImprintBackend
    from shepherd.learning.conflict_detector import ConflictDetector, ConflictResolver

    backend = ImprintBackend("~/.shepherd/data/memory.db")
    detector = ConflictDetector(backend)
    resolver = ConflictResolver(backend)

    # After Gate extraction:
    conflicts = await detector.detect(new_records, user_id="ou_xxx")

    for conflict in conflicts:
        resolution = resolver.resolve(conflict)
        await resolution.apply(backend)

Design: docs/design/memory-write-channel.md
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from typing import Optional, TYPE_CHECKING

if TYPE_CHECKING:
    from ..memory_backend import MemoryBackend, MemoryRecord

logger = logging.getLogger(__name__)


# ═══════════════════════════════════════════════
# Data Models
# ═══════════════════════════════════════════════

@dataclass
class Conflict:
    """A detected contradiction between an old and new memory record."""

    predicate: str
    old: "MemoryRecord"
    new: "MemoryRecord"

    @property
    def confidence_gap(self) -> float:
        return abs(self.old.confidence - self.new.confidence)


@dataclass
class Resolution:
    """The outcome of resolving a conflict."""

    action: str  # 'replace' | 'keep_old' | 'flag_only'
    winner: "MemoryRecord"
    loser_id: int
    reason: str
    flag_contradiction: bool = False

    async def apply(self, backend: "MemoryBackend") -> None:
        """Execute the resolution against the backend."""
        if self.action == "replace":
            await backend.archive(self.loser_id)
            await backend.set_superseded_by(
                self.loser_id, self.winner.id if self.winner.id else 0
            )
        elif self.flag_contradiction:
            await backend.set_contradiction_flag(self.loser_id)


# ═══════════════════════════════════════════════
# ConflictDetector
# ═══════════════════════════════════════════════

class ConflictDetector:
    """Detect contradictions between new memory records and existing ones.

    A conflict occurs when a new record shares the same `predicate` but
    a different `object` with an existing active record.
    """

    def __init__(self, backend: "MemoryBackend"):
        self.backend = backend

    async def detect(
        self,
        new_records: list["MemoryRecord"],
        user_id: Optional[str] = None,
    ) -> list[Conflict]:
        """Detect conflicts between new records and existing memories.

        Args:
            new_records: Freshly extracted memory candidates.
            user_id: Scope detection to a specific user, or None for agent scope.

        Returns:
            List of conflicts found.
        """
        conflicts: list[Conflict] = []

        for record in new_records:
            existing = await self.backend.search_by_predicate(
                predicate=record.predicate,
                user_id=user_id,
            )

            for old in existing:
                if old.object != record.object and old.status == "active":
                    conflicts.append(
                        Conflict(predicate=record.predicate, old=old, new=record)
                    )
                    logger.debug(
                        "Conflict detected: predicate=%s old=%r new=%r (gap=%.2f)",
                        record.predicate, old.object, record.object,
                        abs(old.confidence - record.confidence),
                    )

        return conflicts


# ═══════════════════════════════════════════════
# ConflictResolver
# ═══════════════════════════════════════════════

class ConflictResolver:
    """Resolve memory conflicts using confidence and source-ranking rules.

    Resolution rules (in order):
    1. Confidence gap > 0.3 → adopt the higher-confidence record.
    2. New source more reliable → adopt the new record.
    3. Otherwise → keep the old record, flag the contradiction.
    """

    # Source reliability ranking (higher = more reliable).
    SOURCE_RANK: dict[str, int] = {
        "stated": 3,
        "observed": 2,
        "deduced": 1,
        "curator": 0,
    }

    CONFLICT_GAP_THRESHOLD: float = 0.3

    def __init__(self, backend: Optional["MemoryBackend"] = None):
        self.backend = backend

    def resolve(self, conflict: Conflict) -> Resolution:
        """Resolve a single conflict.

        Args:
            conflict: The detected conflict to resolve.

        Returns:
            A Resolution describing the action to take.
        """
        old = conflict.old
        new = conflict.new

        # Rule 1: Confidence gap
        gap = abs(old.confidence - new.confidence)
        if gap > self.CONFLICT_GAP_THRESHOLD:
            winner = old if old.confidence > new.confidence else new
            loser = old if winner is new else new
            return Resolution(
                action="replace",
                winner=winner,
                loser_id=loser.id if loser.id else -1,
                reason=f"confidence_margin:{gap:.2f}",
            )

        # Rule 2: Source reliability
        old_rank = self.SOURCE_RANK.get(old.source, 0)
        new_rank = self.SOURCE_RANK.get(new.source, 0)
        if new_rank > old_rank:
            return Resolution(
                action="replace",
                winner=new,
                loser_id=old.id if old.id else -1,
                reason=f"source_reliability:old={old.source}({old_rank})_new={new.source}({new_rank})",
            )

        # Rule 3: Keep old, flag contradiction
        return Resolution(
            action="keep_old",
            winner=old,
            loser_id=new.id if new.id else -1,
            reason="insufficient_evidence",
            flag_contradiction=True,
        )

    async def apply_on_new_record(
        self,
        new_record: "MemoryRecord",
        conflicts: list[Conflict],
    ) -> list[Resolution]:
        """Resolve all conflicts for a new record and apply them.

        Convenience method — calls resolve() on each conflict and apply()
        if a backend is configured.
        """
        resolutions: list[Resolution] = []
        for c in conflicts:
            r = self.resolve(c)
            resolutions.append(r)
            if self.backend:
                await r.apply(self.backend)
        return resolutions
