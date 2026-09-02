"""刻印引擎：容量管理 — 硬上限 + 溢出归档策略。"""

from __future__ import annotations

from ..memory_backend import MemoryBackend


class CapacityManager:
    """容量管理器——当记忆达到硬上限时归档低价值记录。

    Usage::

        mgr = CapacityManager(backend)
        archived = await mgr.check_and_evict(user_id="ou_xxx", scope="user")
        if archived:
            log.info(f"Archived {archived} low-confidence memories")
    """

    def __init__(
        self,
        backend: MemoryBackend,
        user_max: int = 100,
        agent_max: int = 50,
        overflow_fraction: float = 0.2,
    ):
        self.backend = backend
        self.user_max = user_max
        self.agent_max = agent_max
        self.overflow_fraction = overflow_fraction

    async def check_and_evict(
        self,
        user_id: str | None = None,
        scope: str = "user",
    ) -> int:
        """检查容量，超过阈值时归档低价值记忆。返回归档数量。

        只在 active 记忆数达到 90% 上限时才触发，一次归档 overflow_fraction 比例。
        """
        max_limit = self.user_max if scope == "user" else self.agent_max

        stats = await self.backend.stats(user_id)
        current = stats.active_count

        if current < int(max_limit * 0.9):
            return 0

        to_archive = int(max_limit * self.overflow_fraction)
        return await self.backend.archive_lowest_confidence(
            user_id=user_id,
            scope=scope,
            limit=to_archive,
        )

    def get_limit(self, scope: str = "user") -> int:
        """返回指定 scope 的上限。"""
        return self.user_max if scope == "user" else self.agent_max
