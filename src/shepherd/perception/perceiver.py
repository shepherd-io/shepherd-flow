"""Phase 6 M3 — SharedContextPerceiver 共享上下文感知器。

调用 M2 的 query_signals 获取未感知信号，通过 PerceptionLens 过滤，
返回过滤后的信号列表。支持 L3 语义评估（异步，可选）。

Design: docs/design/perception.md
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Callable, Optional

from .signals import PerceptionSignal, ALL_SIGNAL_TYPES
from .lens import PerceptionLens

logger = logging.getLogger(__name__)


class SharedContextPerceiver:
    """共享上下文感知器 — 扫描共享层，过滤出与本 Agent 相关的信号。

    工作流程:
    1. 调用 MemoryBackend.query_signals() 获取未感知信号
    2. 通过 PerceptionLens 四级过滤
    3. (可选) 对 L3 候选执行 LLM 语义评估
    4. 标记已感知 → 返回过滤后信号

    Args:
        backend: MemoryBackend 实例（需实现 write_signal/query_signals/mark_perceived）
        lens: PerceptionLens 实例
        agent_profile: 本 Agent 的 profile_id
        llm_call: 可选的 LLM 调用函数 async (prompt) -> str，用于 L3 语义评估
    """

    def __init__(
        self,
        backend,
        lens: PerceptionLens,
        agent_profile: str,
        llm_call: Optional[Callable] = None,
    ):
        self.backend = backend
        self.lens = lens
        self.profile = agent_profile
        self.llm_call = llm_call

    # ── 主感知方法 ────────────────────────────────

    async def perceive(
        self,
        since: Optional[datetime] = None,
        *,
        enable_l3: bool = True,
    ) -> list[PerceptionSignal]:
        """感知自 since 以来的新信号。

        Args:
            since: 起始时间戳，None = 全量扫描（启动时）
            enable_l3: 是否启用 L3 语义评估（需要 llm_call）

        Returns:
            过滤后的信号列表
        """
        # 1. 查询未感知信号
        since_str = self._since_to_str(since)
        raw_signals = await self.backend.query_signals(
            since=since_str,
            profile=self.profile,
            limit=50,
        )

        if not raw_signals:
            logger.debug("No new signals since %s for profile '%s'",
                         since_str or "epoch", self.profile)
            return []

        # 2. 转换为 PerceptionSignal domain types
        domain_signals = self._convert(raw_signals)

        logger.info("Perceiver got %d raw signals for profile '%s'",
                    len(domain_signals), self.profile)

        # 3. L1/L2/L4 过滤
        filtered = self.lens.filter(domain_signals)

        # 4. L3 语义评估（异步，仅对不确定候选）
        if enable_l3 and self.llm_call:
            l3_candidates = self.lens.get_l3_candidates(filtered)
            if l3_candidates:
                # Remove L3 candidates from filtered, evaluate separately
                filtered = [s for s in filtered if s not in l3_candidates]
                try:
                    l3_passed = await self.lens.evaluate_l3(
                        l3_candidates, self.llm_call,
                    )
                    filtered.extend(l3_passed)
                    logger.info("L3: %d/%d candidates passed",
                                len(l3_passed), len(l3_candidates))
                except Exception as exc:
                    logger.warning("L3 evaluation failed, skipping: %s", exc)
                    # L3 candidates are dropped on failure — safe default

        # 5. 标记已感知（去重）
        await self._mark_perceived(filtered)

        logger.info("Perceiver: %d/%d signals passed all filters for '%s'",
                    len(filtered), len(domain_signals), self.profile)

        return filtered

    # ── 内部方法 ──────────────────────────────────

    @staticmethod
    def _since_to_str(since: Optional[datetime]) -> str:
        """将 datetime 转为 ISO 字符串。None → 远久过去（全量扫描）。"""
        if since is None:
            return "1970-01-01T00:00:00"
        if since.tzinfo is None:
            since = since.replace(tzinfo=timezone.utc)
        return since.isoformat()

    def _convert(self, raw_signals: list) -> list[PerceptionSignal]:
        """将 signal_store.ContextSignal 转换为 PerceptionSignal 子类。

        根据 signal.type 字段选择合适的子类。

        Args:
            raw_signals: signal_store.ContextSignal 实例列表

        Returns:
            PerceptionSignal 子类实例列表
        """
        from .signals import (
            SharedMemorySignal,
            ProcessStepSignal,
            NewSkillSignal,
            DeliverableSignal,
            SIGNAL_SHARED_MEMORY,
            SIGNAL_PROCESS_STEP,
            SIGNAL_NEW_SKILL,
            SIGNAL_DELIVERABLE,
        )

        result: list[PerceptionSignal] = []
        for raw in raw_signals:
            sig_type = getattr(raw, "type", "") or ""

            # Parse created_at
            created_at = self._parse_datetime(getattr(raw, "created_at", ""))

            # Common fields
            source = getattr(raw, "source_profile", "") or ""
            target = getattr(raw, "target_profile", None)

            if sig_type == SIGNAL_SHARED_MEMORY:
                result.append(SharedMemorySignal(
                    type=SIGNAL_SHARED_MEMORY,
                    source_agent=source,
                    created_at=created_at,
                    memory_id=str(getattr(raw, "id", "")),
                    predicate="shared_memory",
                    object=getattr(raw, "summary", ""),
                    target_agent=target,
                    confidence=1.0,
                ))
            elif sig_type == SIGNAL_PROCESS_STEP:
                result.append(ProcessStepSignal(
                    type=SIGNAL_PROCESS_STEP,
                    source_agent=source,
                    created_at=created_at,
                    description=getattr(raw, "summary", ""),
                    assignee=target or "",
                ))
            elif sig_type == SIGNAL_NEW_SKILL:
                result.append(NewSkillSignal(
                    type=SIGNAL_NEW_SKILL,
                    source_agent=source,
                    created_at=created_at,
                    description=getattr(raw, "summary", ""),
                ))
            elif sig_type == SIGNAL_DELIVERABLE:
                result.append(DeliverableSignal(
                    type=SIGNAL_DELIVERABLE,
                    source_agent=source,
                    created_at=created_at,
                    review_by=target or "",
                ))
            else:
                # Unknown signal type — use base type
                logger.debug("Unknown signal type '%s', using base PerceptionSignal", sig_type)
                sig = PerceptionSignal(
                    type=sig_type or "unknown",
                    source_agent=source,
                    created_at=created_at,
                )
                result.append(sig)

        return result

    @staticmethod
    def _parse_datetime(raw: str) -> datetime:
        """解析多种 datetime 格式。"""
        if not raw:
            return datetime(1970, 1, 1, tzinfo=timezone.utc)
        for fmt in [
            "%Y-%m-%dT%H:%M:%S.%f%z",
            "%Y-%m-%dT%H:%M:%S%z",
            "%Y-%m-%dT%H:%M:%S.%f",
            "%Y-%m-%dT%H:%M:%S",
            "%Y-%m-%d %H:%M:%S",
            "%Y-%m-%d",
        ]:
            try:
                dt = datetime.strptime(raw.replace("Z", "+00:00"), fmt)
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                return dt
            except (ValueError, TypeError):
                continue
        return datetime(1970, 1, 1, tzinfo=timezone.utc)

    # ── 标记已感知 ────────────────────────────────

    async def get_perceived_signals(self, limit: int = 5) -> list[PerceptionSignal]:
        """获取最近已感知的共享信号（供 ContextBuilder 注入上下文）。

        查询 perceived_by 已包含当前 Agent 的信号，
        只返回已处理的信号，不返回未感知的原始信号。

        Args:
            limit: 最大信号数量

        Returns:
            PerceptionSignal 列表
        """
        raw = await self.backend.get_perceived_signals(self.profile, limit=limit)
        return self._convert(raw)

    async def _mark_perceived(self, signals: list[PerceptionSignal]) -> None:
        """将所有已过滤信号的 memory_id 标记为已感知。"""
        for sig in signals:
            mid = getattr(sig, "memory_id", None)
            if mid:
                try:
                    await self.backend.mark_perceived(str(mid), self.profile)
                except Exception as exc:
                    logger.warning(
                        "Failed to mark signal %s as perceived: %s", mid, exc,
                    )
