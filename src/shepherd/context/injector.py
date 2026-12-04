"""记忆注入器 — 三层记忆模型：按 tier 检索并组装为 system prompt 块。

三层注入优先级
  短期 top-3 → 衰减 top-3 → 共享长期 top-5 → 自有长期 top-N

Design: docs/design/memory-write-channel.md

Usage:
    injector = MemoryInjector(backend)
    block = await injector.build_injection(user_id, agent_profile)
"""

from __future__ import annotations

import sys
from datetime import datetime
from typing import Optional

from ..memory_backend import MemoryBackend, MemoryRecord


class MemoryInjector:
    """三层记忆注入器。

    优先级（设计 v1.2 §二.4 + §四）：
    1. 短期记忆 top-3（recent 加权最高，带时间戳）
    2. 衰减记忆 top-3（中优先级）
    3. 共享长期记忆 top-5（is_shared=1，稳定锚点）
    4. 自有长期记忆 top-3（agent-profile 限定）
    """

    def __init__(
        self,
        backend: MemoryBackend,
    ):
        self.backend = backend

    async def build_injection(
        self,
        user_id: Optional[str],
        agent_profile: str,
    ) -> str:
        """构建三层记忆注入块（Markdown 格式）。

        Returns 空字符串当没有任何记忆可注入时。
        """
        parts: list[str] = []
        total_count = 0

        # ── 1. 短期记忆 top-3 ──
        # agent_profile 必传：不传会落到后端的 `elif user_id:` 分支，SQL 里
        # scope='agent' 没有实例限定 ⇒ 别人的短期记忆混进本实例的注入块。
        short = await self.backend.retrieve_by_tier(
            user_id, "short_term", agent_profile=agent_profile, limit=3,
        )
        if short:
            parts.append(self._format_tier_block("📝 短期记忆 · Short-term", short, with_ts=True))
            total_count += len(short)

        # ── 2. 衰减记忆 top-3 ──
        # 同短期段：衰减记忆也是「自有经验」，必须按 agent_profile 收窄。
        decay = await self.backend.retrieve_by_tier(
            user_id, "decay", agent_profile=agent_profile, limit=3,
        )
        if decay:
            parts.append(self._format_tier_block("⏳ 衰减记忆 · Decay", decay, with_ts=False))
            total_count += len(decay)

        # ── 3. 共享长期记忆 top-5 (is_shared=1) ──
        shared_long = await self._retrieve_shared_long(user_id, limit=5)
        if shared_long:
            parts.append(self._format_tier_block("🔗 共享长期记忆 · Shared Long-term", shared_long, with_ts=False))
            total_count += len(shared_long)

        # ── 4. 自有长期记忆 top-3 ──
        own_long = await self.backend.retrieve_by_tier(
            user_id, "long_term", agent_profile=agent_profile, limit=3,
        )
        if own_long:
            parts.append(self._format_tier_block("💎 自有长期记忆 · Own Long-term", own_long, with_ts=False))
            total_count += len(own_long)

        if total_count > 0:
            print(
                f"[injector] 🧠 三层记忆注入: short={len(short)} decay={len(decay)} "
                f"shared_long={len(shared_long)} own_long={len(own_long)}",
                file=sys.stderr, flush=True,
            )

        return "\n\n".join(parts) if parts else ""

    # ── 共享长期记忆查询 ──────────────────────────

    async def _retrieve_shared_long(
        self, user_id: Optional[str], limit: int = 5,
    ) -> list[MemoryRecord]:
        """查询 is_shared=1 且 tier='long_term' 的记忆。"""
        import sqlite3
        # Use backend's db_path directly (not expanduser which inherits HOME)
        db_path = self.backend.db_path
        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        try:
            if user_id:
                rows = conn.execute(
                    """SELECT * FROM memories
                       WHERE tier = 'long_term' AND is_shared = 1
                         AND status = 'active'
                         AND (user_id = ? OR scope = 'agent')
                       ORDER BY confidence DESC, evidence_count DESC
                       LIMIT ?""",
                    (user_id, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    """SELECT * FROM memories
                       WHERE tier = 'long_term' AND is_shared = 1
                         AND status = 'active'
                       ORDER BY confidence DESC, evidence_count DESC
                       LIMIT ?""",
                    (limit,),
                ).fetchall()
        finally:
            conn.close()

        from ..memory_backend import ImprintBackend
        return [ImprintBackend._row_to_record(r) for r in rows]

    # ── 格式化 ────────────────────────────────────

    @staticmethod
    def _format_tier_block(
        title: str, memories: list[MemoryRecord], with_ts: bool = False,
    ) -> str:
        """格式化一个 tier 的记忆块。"""
        lines = [f"## {title}"]
        for m in memories:
            ts_suffix = ""
            if with_ts and m.created_at:
                try:
                    dt = datetime.strptime(m.created_at[:10], "%Y-%m-%d")
                    days_ago = (datetime.now() - dt).days
                    if days_ago == 0:
                        ts_suffix = " (今天)"
                    elif days_ago == 1:
                        ts_suffix = " (昨天)"
                    else:
                        ts_suffix = f" ({days_ago}天前)"
                except Exception:
                    pass
            lines.append(f"- **{m.predicate}**: {m.object} (置信度 {m.confidence:.1f}){ts_suffix}")
        return "\n".join(lines)
