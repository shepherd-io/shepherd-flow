"""Phase 5 Module 4: ContradictionDetector.

Cross-facet contradiction detection: finds cases where the same user
presents different/contradictory traits across different agent profiles.

Example:
    Profile engine-sheep records: user_tone = "formal"
    Profile <agent-profile> records: user_tone = "casual"
    → Contradiction detected. Recommendation: upgrade to shared layer.

Usage::

    detector = ContradictionDetector(backend)
    contradictions = await detector.detect_cross_facet(user_id="ou_xxx")
    for c in contradictions:
        print(f"Contradiction: {c.trait_key} = {c.value_a} vs {c.value_b}")
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Optional, TYPE_CHECKING

if TYPE_CHECKING:
    from ..memory_backend import MemoryBackend

logger = logging.getLogger(__name__)


# ═══════════════════════════════════════════════
# Data Models
# ═══════════════════════════════════════════════

@dataclass
class Contradiction:
    """A cross-facet contradiction for a single trait."""

    trait_key: str
    profile_a: str
    value_a: str
    profile_b: str
    value_b: str
    recommendation: str = "upgrade_to_shared"  # 'upgrade_to_shared' | 'flag_contradiction'

    @property
    def key(self) -> str:
        """Unique key for deduplication."""
        parts = sorted([
            f"{self.profile_a}:{self.value_a}",
            f"{self.profile_b}:{self.value_b}",
        ])
        return f"{self.trait_key}|{parts[0]}|{parts[1]}"


# ═══════════════════════════════════════════════
# ContradictionDetector
# ═══════════════════════════════════════════════

class ContradictionDetector:
    """Detect contradictions across agent facets for the same user.

    Queries user_profiles (or memories with agent_profile scope) to find
    cases where different profiles recorded conflicting values for the
    same trait_key.
    """

    def __init__(self, backend: "MemoryBackend"):
        self.backend = backend

    async def detect_cross_facet(
        self,
        user_id: str,
        *,
        trait_prefix: Optional[str] = None,
    ) -> list[Contradiction]:
        """Detect cross-facet contradictions for a user.

        Args:
            user_id: The user's ID (e.g., feishu open_id).
            trait_prefix: Optional filter — only check traits with this prefix.

        Returns:
            List of detected contradictions.
        """
        contradictions: list[Contradiction] = []

        # Query all user-scoped active memories, grouped by predicate
        with self.backend._connect() as conn:
            where = "WHERE user_id = ? AND scope = 'user' AND status = 'active'"
            params: tuple = (user_id,)
            if trait_prefix:
                where += " AND predicate LIKE ?"
                params = (user_id, f"{trait_prefix}%")

            rows = conn.execute(
                f"""SELECT predicate, object, agent_profile
                    FROM memories
                    {where}
                    ORDER BY predicate, agent_profile""",
                params,
            ).fetchall()

        # Group by predicate, then check for cross-profile disagreements
        grouped: dict[str, list[tuple[str, str]]] = {}
        for row in rows:
            pred = row["predicate"]
            obj = row["object"]
            profile = row["agent_profile"]
            if pred not in grouped:
                grouped[pred] = []
            grouped[pred].append((profile, obj))

        for pred, entries in grouped.items():
            # Compare each pair of different profiles
            for i in range(len(entries)):
                for j in range(i + 1, len(entries)):
                    prof_a, val_a = entries[i]
                    prof_b, val_b = entries[j]

                    # Only flag if different profiles AND different values
                    if prof_a != prof_b and val_a != val_b:
                        contradictions.append(Contradiction(
                            trait_key=pred,
                            profile_a=prof_a,
                            value_a=val_a,
                            profile_b=prof_b,
                            value_b=val_b,
                            recommendation="upgrade_to_shared",
                        ))
                        logger.debug(
                            "Cross-facet contradiction: %s: %s=%r vs %s=%r",
                            pred, prof_a, val_a, prof_b, val_b,
                        )

        return self._deduplicate(contradictions)

    @staticmethod
    def _deduplicate(contradictions: list[Contradiction]) -> list[Contradiction]:
        """Remove duplicate contradictions (same trait + same profile pair)."""
        seen: set[str] = set()
        unique: list[Contradiction] = []
        for c in contradictions:
            if c.key not in seen:
                seen.add(c.key)
                unique.append(c)
        return unique

    async def detect_same_facet(
        self,
        user_id: str,
        agent_profile: str,
    ) -> list[Contradiction]:
        """Detect contradictions within a single agent's facet.

        A same-facet contradiction occurs when the same agent profile
        has recorded two different values for the same trait key.
        This is rarer but signals the agent's own inconsistency.

        Args:
            user_id: The user's ID.
            agent_profile: The specific agent profile to check.

        Returns:
            List of contradictions found within this facet.
        """
        contradictions: list[Contradiction] = []

        with self.backend._connect() as conn:
            rows = conn.execute(
                """SELECT predicate, object
                   FROM memories
                   WHERE user_id = ? AND agent_profile = ?
                     AND scope = 'user' AND status = 'active'
                   ORDER BY predicate, updated_at DESC""",
                (user_id, agent_profile),
            ).fetchall()

        # Group by predicate, flag if >1 distinct values
        by_pred: dict[str, list[str]] = {}
        for row in rows:
            pred = row["predicate"]
            obj = row["object"]
            if pred not in by_pred:
                by_pred[pred] = []
            if obj not in by_pred[pred]:
                by_pred[pred].append(obj)

        for pred, values in by_pred.items():
            if len(values) >= 2:
                contradictions.append(Contradiction(
                    trait_key=pred,
                    profile_a=agent_profile,
                    value_a=values[0],
                    profile_b=agent_profile,
                    value_b=values[1],
                    recommendation="flag_contradiction",
                ))

        return contradictions
