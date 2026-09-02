"""Token 预算管理 — 128K 分配方案 + 压缩/裁剪决策。"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional


# ── budget snapshot ──────────────────────────

@dataclass
class BudgetSnapshot:
    """Token 预算快照——对应 token_budget 表一行。"""

    session_id: str
    total_budget: int = 128000
    system_tokens: int = 0
    tool_defs_tokens: int = 0
    dialogue_tokens: int = 0
    memory_tokens: int = 0
    skill_tokens: int = 0
    buffer_tokens: int = 0
    compression_triggered: bool = False
    snapshot_at: str = ""

    # Phase 0 supplement — cache metrics (008_cache_metrics.sql)
    cached_tokens: int = 0
    cache_hit_rate: float = 0.0


# ── budget manager ───────────────────────────

class TokenBudget:
    """管理每个会话的 Token 预算，决定何时压缩、能否加载技能、裁剪顺序。

    Usage::

        budget = TokenBudget(context_limit=128000)
        if budget.should_compress(current_usage):
            do_compress()
        if not budget.can_add_skill(current_usage, skill_tokens):
            skip_skill()
    """

    def __init__(
        self,
        context_limit: int = 128000,
        threshold: float = 0.50,
        system_reserve: int = 16000,
    ):
        """*threshold* — 动态区使用率触发压缩的阈值（默认 50%）。"""
        self.context_limit = context_limit
        self.threshold = threshold
        self.system_reserve = system_reserve
        self.dynamic_budget = context_limit - system_reserve

    # ── 判定 ─────────────────────────────────────

    def should_compress(self, current_usage: int) -> bool:
        """当前总用量超过 ``threshold * context_limit`` 时触发压缩。"""
        return current_usage > int(self.threshold * self.context_limit)

    def can_add_skill(self, current_usage: int, skill_tokens: int) -> bool:
        """加载技能后是否仍在 85% 预算内。"""
        return (current_usage + skill_tokens) < int(self.context_limit * 0.85)

    def cutting_priority(self) -> list[str]:
        """返回裁剪优先级（从先到后——越靠前越优先裁剪）。"""
        return [
            "skill_documents",       # ① 不匹配的技能文档
            "retrieved_memories",    # ② 低相关度记忆
            "compressed_history",    # ③ 更早的压缩历史
            "recent_dialogue",       # ④（最后才考虑）最近对话原文
        ]

    # ── token 估算 ───────────────────────────────

    @staticmethod
    def estimate_tokens(text: str) -> int:
        """简易估算：字符数 / 4。英语场景误差 < 10%。"""
        return max(1, len(text) // 4)

    # ── 快照构建 ─────────────────────────────────

    def build_snapshot(
        self,
        session_id: str,
        system_texts: list[str] | None = None,
        tool_defs: list[dict] | None = None,
        dialogue: list[dict] | None = None,
        memory_block: str | None = None,
        skill_texts: list[str] | None = None,
    ) -> BudgetSnapshot:
        """从上下文各部分计算当前快照。"""
        snap = BudgetSnapshot(
            session_id=session_id,
            total_budget=self.context_limit,
        )

        snap.system_tokens = sum(
            self.estimate_tokens(t) for t in (system_texts or [])
        )
        snap.tool_defs_tokens = sum(
            self.estimate_tokens(str(t)) for t in (tool_defs or [])
        )
        snap.dialogue_tokens = sum(
            self.estimate_tokens(str(m.get("content", "")))
            for m in (dialogue or [])
        )
        snap.memory_tokens = self.estimate_tokens(memory_block or "")
        snap.skill_tokens = sum(
            self.estimate_tokens(t) for t in (skill_texts or [])
        )

        used = (
            snap.system_tokens
            + snap.tool_defs_tokens
            + snap.dialogue_tokens
            + snap.memory_tokens
            + snap.skill_tokens
        )
        snap.buffer_tokens = max(0, self.context_limit - used)
        snap.compression_triggered = self.should_compress(used)
        return snap
