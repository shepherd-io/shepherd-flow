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
        # winner 必须先落库拿到 id，再 apply（否则 loser 的 superseded_by 会落 0）
        await resolution.apply(backend)

本模块是**唯一的冲突判断实现**：闸门（``memory/gate.py``）写入前的比对直接调用
``ConflictDetector`` / ``ConflictResolver``，不在别处再写第二份「同 predicate 不同 object」
的判断逻辑。比较键走 ``memory_backend.norm``（strip + casefold + 空白折叠）。

Design: docs/design/memory-write-channel.md §6；docs/design/memory-retrieval-governance.md §3.4.2
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from typing import Optional, TYPE_CHECKING

from ..memory_backend import norm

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
    """The outcome of resolving a conflict.

    ``replace`` 与 ``keep_old`` 都**不物理删除** loser：归档 loser（``status='archived'``）
    并写 ``superseded_by=winner.id``。区别只在「谁赢」与「要不要标矛盾」：

    - ``replace``：赢家是置信度更高 / 来源档位更高的一方；``flag_contradiction`` 照写。
    - ``keep_old``：旧条胜（含平票）；``flag_contradiction=True`` 时对新条
      ``contradiction_flag=1``（平票不静默覆写旧事实）。
    """

    action: str  # 'replace' | 'keep_old'
    winner: "MemoryRecord"
    loser_id: int
    reason: str
    flag_contradiction: bool = False

    async def apply(self, backend: "MemoryBackend") -> None:
        """Execute the resolution against the backend.

        顺序铁律：winner 必须已经落库（``winner.id`` 非空）、loser 必须已解析到真实 id。
        否则写出来的 ``superseded_by=0`` / ``loser_id=-1`` 是坏数据（外键悬空）——
        这里直接拒绝，不静默降级。
        """
        if not self.winner.id:
            raise ValueError(
                "Resolution.apply: winner 尚未落库（winner.id 为空）—— 先 store 再 supersede"
            )
        if not self.loser_id or self.loser_id <= 0:
            raise ValueError(
                "Resolution.apply: loser_id 未解析（禁止 loser_id=-1 / superseded_by=0）"
            )
        if self.action not in ("replace", "keep_old"):
            raise ValueError(f"Resolution.apply: 未知 action {self.action!r}")

        await backend.archive(self.loser_id)
        await backend.set_superseded_by(self.loser_id, int(self.winner.id))
        if self.flag_contradiction:
            await backend.set_contradiction_flag(self.loser_id)


# ═══════════════════════════════════════════════
# ConflictDetector
# ═══════════════════════════════════════════════

class ConflictDetector:
    """Detect contradictions between new memory records and existing ones.

    A conflict occurs when a new record shares the same `predicate` (归一化后) but
    a different `object` (归一化后) with an existing active record **in the same
    agent profile**.
    """

    def __init__(self, backend: "MemoryBackend"):
        self.backend = backend

    async def detect(
        self,
        new_records: list["MemoryRecord"],
        user_id: Optional[str] = None,
        agent_profile: Optional[str] = None,
        existing: Optional[list["MemoryRecord"]] = None,
    ) -> list[Conflict]:
        """Detect conflicts between new records and existing memories.

        Args:
            new_records: Freshly extracted memory candidates.
            user_id: Scope detection to a specific user, or None for agent scope.
            agent_profile: 只和同一个 Agent 的 active 行比对（缺省取 ``record.agent_profile``）。
                跨 profile 的分歧不在这里仲裁（只报告，交给 ContradictionDetector）。
            existing: 调用方**预取**的同 scope/user/profile active 行（闸门批量取一次）。
                给定时不再查库，且按归一化键在内存比较 —— 大小写 / 空白变体也能命中。

        Returns:
            List of conflicts found.
        """
        conflicts: list[Conflict] = []

        for record in new_records:
            if existing is None:
                candidates = await self.backend.search_by_predicate(
                    predicate=record.predicate,
                    user_id=user_id,
                    agent_profile=agent_profile or record.agent_profile,
                )
            else:
                candidates = existing

            new_pred = norm(record.predicate)
            new_obj = norm(record.object)

            for old in candidates:
                if old.status != "active":
                    continue
                if norm(old.predicate) != new_pred:
                    continue
                if norm(old.object) != new_obj:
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
    3. Old source more reliable → keep the old record (not a tie, no flag).
    4. Tie (gap ≤ 0.3 and same rank) → keep the old record, flag the contradiction.
    """

    #: 来源可靠性档位（高 = 更可信）。**登记所有写手会写的 source**：
    #: 闸门 ``stated`` / ``process_execution``、``remember`` 的 ``agent``；
    #: ``observed`` / ``inbound`` / ``deduced`` 给「外部输入 / 推断」这类写手预留；``curator`` 最低。
    #: 未登记的取值走 ``source_rank()`` ⇒ warning 一行后按 0（与最低档并列），不静默。
    SOURCE_RANK: dict[str, int] = {
        "stated": 3,
        "agent": 3,
        "observed": 2,
        "inbound": 2,
        "deduced": 1,
        "process_execution": 1,
        "curator": 0,
    }

    CONFLICT_GAP_THRESHOLD: float = 0.3

    def __init__(self, backend: Optional["MemoryBackend"] = None):
        self.backend = backend

    def source_rank(self, source: str) -> int:
        """取来源档位；**未登记来源**打 warning 后按 0 处理（不静默降级）。"""
        if source in self.SOURCE_RANK:
            return self.SOURCE_RANK[source]
        logger.warning(
            "ConflictResolver: 未登记的 memory source %r —— 按 0 档处理；"
            "新增写手请同步登记 SOURCE_RANK（docs/design/memory-write-channel.md §6）",
            source,
        )
        return 0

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

        # Rule 2: Source reliability（未登记来源 warning + 0）
        old_rank = self.source_rank(old.source)
        new_rank = self.source_rank(new.source)
        if new_rank > old_rank:
            return Resolution(
                action="replace",
                winner=new,
                loser_id=old.id if old.id else -1,
                reason=f"source_reliability:old={old.source}({old_rank})_new={new.source}({new_rank})",
            )

        # Rule 3: 旧条来源档位更高 ⇒ 旧条胜（不是平票，不标矛盾）
        if old_rank > new_rank:
            return Resolution(
                action="keep_old",
                winner=old,
                loser_id=new.id if new.id else -1,
                reason=(
                    f"old_source_reliability:old={old.source}({old_rank})"
                    f"_new={new.source}({new_rank})"
                ),
                flag_contradiction=False,
            )

        # Rule 4: 平票（置信度差 ≤ 阈值 且来源档位相同）⇒ 保留旧条并标矛盾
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

        ⚠️ 前提：``new_record.id`` 已落库（新条为 winner 时 ``apply`` 需要它的 id；
        新增条为 loser 时也需要它自己的 id）。未落库就调 ⇒ ``apply`` 直接报错。
        """
        resolutions: list[Resolution] = []
        for c in conflicts:
            r = self.resolve(c)
            resolutions.append(r)
            if self.backend:
                await r.apply(self.backend)
        return resolutions
