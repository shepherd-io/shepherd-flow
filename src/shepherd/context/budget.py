"""Token 预算管理 — 压缩触发点 / 裁剪顺序 / 快照。

🔴 「触发点」的算子在 :mod:`shepherd.context.window`（唯一实现）：
``(窗口 − 输出预算) × 生效阈值``，带 ``64_000`` 下限与 ``85%`` 封顶。
本模块只**使用**它 —— 以前这里用 ``int(threshold * context_limit)``，漏扣了输出预算，
在「声明了大输出预算」的实例上会算早，而且 128K 这个数字被写进了类型默认值
（换模型就变成沉默的错，设计 §2.3）。
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from .window import effective_threshold, trigger_tokens

#: 未显式给输出预算时的历史默认值 · Legacy default output budget.
DEFAULT_OUTPUT_BUDGET = 4096

#: CJK / 全角字符区（与 Hermes ``estimate_tokens_rough`` 同思路的字符类）：
#: 谚文 Jamo + 音节、CJK 部首与汉字（含扩展 A）、彝文、全角标点与全角形式。
#: CJK 字符在 BPE 里约 1 token/字，不能按「4 字符 = 1 token」折算。
CJK_CHAR_CLASS = (
    r"[\u1100-\u11ff\u2e80-\u9fff\ua960-\ua97f"
    r"\uac00-\ud7af\uf900-\ufaff\uff00-\uffef]"
)
_CJK_RE = re.compile(CJK_CHAR_CLASS)


# ── budget snapshot ──────────────────────────

@dataclass
class BudgetSnapshot:
    """Token 预算快照——对应 token_budget 表一行。"""

    session_id: str
    total_budget: int
    system_tokens: int = 0
    tool_defs_tokens: int = 0
    dialogue_tokens: int = 0
    memory_tokens: int = 0
    skill_tokens: int = 0
    buffer_tokens: int = 0
    compression_triggered: bool = False
    snapshot_at: str = ""

    # Cache metrics supplement (008_cache_metrics.sql)
    cached_tokens: int = 0
    cache_hit_rate: float = 0.0


# ── budget manager ───────────────────────────

class TokenBudget:
    """管理每个会话的 Token 预算，决定何时压缩、能否加载技能、裁剪顺序。

    Usage::

        policy = compression_policy(merged_config)
        budget = TokenBudget(
            context_limit=policy.context_length,
            threshold_tokens=policy.threshold_tokens,
            compression_enabled=policy.enabled,
        )
        if budget.should_compress(current_usage):
            do_compress()

    🔴 ``context_limit`` **必填**：窗口是模型的属性，框架不再替调用方编一个数
    （旧的「128K」默认值已删除，见 CHANGELOG）。
    """

    def __init__(
        self,
        context_limit: int,
        threshold: float = 0.70,
        system_reserve: int = 16000,
        *,
        max_tokens: int = DEFAULT_OUTPUT_BUDGET,
        threshold_tokens: int | None = None,
        compression_enabled: bool = True,
    ):
        """*threshold* — **声明**阈值；生效阈值与触发点由 :mod:`.window` 推导。

        *threshold_tokens* 已给出时直接使用（调用方来自压缩策略，避免二次推导）。
        """
        if context_limit is None or context_limit <= 0:
            raise ValueError("TokenBudget 需要显式的 context_limit（窗口是模型属性）")
        self.context_limit = int(context_limit)
        self.threshold = threshold
        self.system_reserve = system_reserve
        self.compression_enabled = bool(compression_enabled)
        self.max_tokens = int(max_tokens)
        self.effective_threshold = effective_threshold(threshold, self.context_limit)
        self.threshold_tokens = (
            int(threshold_tokens)
            if threshold_tokens is not None
            else trigger_tokens(self.context_limit, self.max_tokens, self.effective_threshold)
        )
        self.dynamic_budget = self.context_limit - system_reserve

    # ── 判定 ─────────────────────────────────────

    def should_compress(self, current_usage: int) -> bool:
        """当前总用量超过**触发点**（已扣输出预算）时触发压缩。

        ``compression_enabled=False`` ⇒ **任何用量都不压缩**（不是「换个阈值」）。
        """
        if not self.compression_enabled:
            return False
        return current_usage > self.threshold_tokens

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
        """CJK 感知的粗估 token —— **全框架唯一估算真源**（GitHub #615）.

        口径（**上界近似**，不是精确 tokenizer；宁可略高估不可低估）：

        - 纯 ASCII 快路径：``max(1, (len + 3) // 4)``（旧的 ``len // 4`` 向上取整）；
          空串仍返回 1。
        - 非 ASCII：CJK 区字符（:data:`CJK_CHAR_CLASS`）每个算 1 token，
          其余部分按 UTF-8 字节数 ``len(stripped.encode("utf-8", "replace"))``
          除以 4 向上取整，总计 ``max(1, dense + ascii_tokens)``。
          ``errors="replace"`` 让孤立代理项不抛异常。

        为什么不再靠 ``ensure_ascii=False`` 一个开关：JSON 转义把中文写成
        ``\\uXXXX``（6 字符）⇒ 每字约 1.5 token，而真实 BPE 约 0.6–1.0 token/字，
        压缩会提前约 1.3× 触发；反过来只关转义、仍按 ``len // 4`` 折算又会低估约
        3×（请求可能越过真实窗口）—— 所以数字符本身，不新增依赖/配置。
        """
        if text.isascii():
            return max(1, (len(text) + 3) // 4)
        stripped = _CJK_RE.sub("", text)
        dense = len(text) - len(stripped)
        ascii_tokens = (len(stripped.encode("utf-8", "replace")) + 3) // 4
        return max(1, dense + ascii_tokens)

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
