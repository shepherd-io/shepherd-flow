"""记忆注入器 — 三层记忆模型：按 tier 检索并组装为 system prompt 块。

四段注入优先级
  短期 top-{short_term} → 衰减 top-{decay} → 共享长期 top-{shared_long_term}
  → 自有长期 top-{own_long_term}

每个上限来自 ``config_loader.DEFAULT_CONFIG["memory"]["injection"]``（经
:mod:`.injection_config` 解析），本模块不硬编码任何数量。超过上限时该段块尾
追加一行 ``另有 N 条未注入``（N = 总量 − 已注入条数，精确值）。

Design: docs/design/memory-write-channel.md §5.1

Usage:
    injector = MemoryInjector(backend)
    block = await injector.build_injection(user_id, agent_profile)
"""

from __future__ import annotations

import sys
from datetime import datetime
from typing import Optional

from ..memory_backend import MEMORY_ORDER_BY, MemoryBackend, MemoryRecord
from .injection_config import MemoryInjectionLimits, resolve_injection_limits
from .signal_payload import unwrap_signal_object


class MemoryInjector:
    """三层记忆注入器。

    优先级（设计 v1.2 §二.4 + §四）：
    1. 短期记忆（recent 加权最高，带时间戳）
    2. 衰减记忆（中优先级）
    3. 共享长期记忆（is_shared=1，稳定锚点）
    4. 自有长期记忆（agent-profile 限定）
    """

    def __init__(
        self,
        backend: MemoryBackend,
        limits: MemoryInjectionLimits | None = None,
    ):
        self.backend = backend
        # 无显式参数 ⇒ 从默认配置（DEFAULT_CONFIG）解析，不另写一份数字。
        self.limits = limits if limits is not None else resolve_injection_limits()

    #: 四段的固定注入顺序（与 ``build_injection`` 的块顺序一一对应）.
    _SEGMENTS: tuple[str, ...] = ("short", "decay", "shared_long", "own_long")

    async def _collect_segments(
        self,
        user_id: Optional[str],
        agent_profile: str,
    ) -> dict[str, tuple[list[MemoryRecord], int]]:
        """四段检索 + 计数的**唯一实现**（``build_injection`` 与 ``resident_ids`` 共用）.

        Returns ``{段名: (本次注入的行, 该段总量)}``。
        """
        limits = self.limits

        # ── 1. 短期记忆 ──
        # agent_profile 必传：不传会落到后端的 `elif user_id:` 分支，SQL 里
        # scope='agent' 没有实例限定 ⇒ 别人的短期记忆混进本实例的注入块。
        short = await self.backend.retrieve_by_tier(
            user_id, "short_term", agent_profile=agent_profile,
            limit=limits.short_term,
        )
        short_total = await self.backend.count_by_tier(
            user_id, "short_term", agent_profile=agent_profile,
        )
        # ── 2. 衰减记忆 ──
        # 同短期段：衰减记忆也是「自有经验」，必须按 agent_profile 收窄。
        decay = await self.backend.retrieve_by_tier(
            user_id, "decay", agent_profile=agent_profile,
            limit=limits.decay,
        )
        decay_total = await self.backend.count_by_tier(
            user_id, "decay", agent_profile=agent_profile,
        )
        # ── 3. 共享长期记忆 (is_shared=1) ──
        shared_long = await self._retrieve_shared_long(
            user_id, limit=limits.shared_long_term,
        )
        shared_total = await self._count_shared_long(user_id)
        # ── 4. 自有长期记忆 ──
        own_long = await self.backend.retrieve_by_tier(
            user_id, "long_term", agent_profile=agent_profile,
            limit=limits.own_long_term,
        )
        own_total = await self.backend.count_by_tier(
            user_id, "long_term", agent_profile=agent_profile,
        )
        return {
            "short": (short, short_total),
            "decay": (decay, decay_total),
            "shared_long": (shared_long, shared_total),
            "own_long": (own_long, own_total),
        }

    async def resident_ids(
        self,
        user_id: Optional[str],
        agent_profile: str,
    ) -> set[int]:
        """常驻注入块**会出现的** memory id 集（0.9.0 M5 去重用）.

        与 ``build_injection`` 共用 :meth:`_collect_segments`（同一查询条件、同一上限）
        —— 不按文本猜、也不另抄一份 WHERE。逐轮预取拿它剔除「已经在常驻块里」的事实。
        """
        segments = await self._collect_segments(user_id, agent_profile)
        ids: set[int] = set()
        for records, _total in segments.values():
            for record in records:
                record_id = getattr(record, "id", None)
                if record_id is not None:
                    ids.add(int(record_id))
        return ids

    async def build_injection(
        self,
        user_id: Optional[str],
        agent_profile: str,
    ) -> str:
        """构建三层记忆注入块（Markdown 格式）。

        Returns 空字符串当没有任何记忆可注入时。
        """
        titles = {
            "short": ("📝 短期记忆 · Short-term", True),
            "decay": ("⏳ 衰减记忆 · Decay", False),
            "shared_long": ("🔗 共享长期记忆 · Shared Long-term", False),
            "own_long": ("💎 自有长期记忆 · Own Long-term", False),
        }
        segments = await self._collect_segments(user_id, agent_profile)
        parts: list[str] = []
        total_count = 0
        for key in self._SEGMENTS:
            records, total = segments[key]
            if not records:
                continue
            title, with_ts = titles[key]
            parts.append(self._format_tier_block(
                title, records, with_ts=with_ts,
                hidden=max(0, total - len(records)),
            ))
            total_count += len(records)

        if total_count > 0:
            print(
                f"[injector] 🧠 三层记忆注入: "
                f"short={len(segments['short'][0])}/{segments['short'][1]} "
                f"decay={len(segments['decay'][0])}/{segments['decay'][1]} "
                f"shared_long={len(segments['shared_long'][0])}/{segments['shared_long'][1]} "
                f"own_long={len(segments['own_long'][0])}/{segments['own_long'][1]}",
                file=sys.stderr, flush=True,
            )

        return "\n\n".join(parts) if parts else ""

    # ── 共享长期记忆查询 ──────────────────────────

    @staticmethod
    def _shared_long_filter(user_id: Optional[str]) -> tuple[str, tuple]:
        """共享长期记忆的**唯一**过滤条件（查询与计数共用）."""
        if user_id:
            return (
                """WHERE tier = 'long_term' AND is_shared = 1
                     AND status = 'active'
                     AND (user_id = ? OR scope = 'agent')""",
                (user_id,),
            )
        return (
            """WHERE tier = 'long_term' AND is_shared = 1
                 AND status = 'active'""",
            (),
        )

    async def _retrieve_shared_long(
        self, user_id: Optional[str], limit: int = 5,
    ) -> list[MemoryRecord]:
        """查询 is_shared=1 且 tier='long_term' 的记忆。"""
        import sqlite3
        # Use backend's db_path directly (not expanduser which inherits HOME)
        db_path = self.backend.db_path
        where, params = self._shared_long_filter(user_id)
        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        try:
            rows = conn.execute(
                f"""SELECT * FROM memories
                    {where}
                    ORDER BY {MEMORY_ORDER_BY}
                    LIMIT ?""",
                (*params, limit),
            ).fetchall()
        finally:
            conn.close()

        from ..memory_backend import ImprintBackend
        return [ImprintBackend._row_to_record(r) for r in rows]

    async def _count_shared_long(self, user_id: Optional[str]) -> int:
        """统计共享长期记忆 active 总量（与查询同一过滤条件）。"""
        import sqlite3
        db_path = self.backend.db_path
        where, params = self._shared_long_filter(user_id)
        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        try:
            row = conn.execute(
                f"SELECT COUNT(*) AS n FROM memories {where}", params,
            ).fetchone()
        finally:
            conn.close()
        return int(row["n"]) if row else 0

    # ── 格式化 ────────────────────────────────────

    @staticmethod
    def _format_tier_block(
        title: str,
        memories: list[MemoryRecord],
        with_ts: bool = False,
        hidden: int = 0,
    ) -> str:
        """格式化一个 tier 的记忆块。

        ``hidden`` > 0 时块尾追加一行 ``另有 N 条未注入``（截断可见，
        docs/design/memory-write-channel.md §5.1）。
        """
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
            lines.append(
                f"- **{m.predicate}**: {unwrap_signal_object(m.object)} "
                f"(置信度 {m.confidence:.1f}){ts_suffix}"
            )
        if hidden > 0:
            # 截断指针行：只追加一句出口（旧句保持不动；hidden == 0 时块字节不变）。
            # docs/design/memory-retrieval-governance.md §2.4.2 / §7.2 M1b
            lines.append(
                f"另有 {hidden} 条未注入 → 用 memory_search(query=…) 检索"
            )
        return "\n".join(lines)
