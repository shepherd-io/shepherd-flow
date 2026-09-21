"""刻印引擎：Gate 闸门 — 决定刻不刻、刻什么。"""

from __future__ import annotations

import json
import logging
import re
import sys
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable, Optional

from ..memory_backend import MemoryBackend, MemoryRecord
from .prefilter import ImprintPrefilter, PrefilterDecision

logger = logging.getLogger(__name__)

#: 置信度闸门 —— **唯一真源**：同一个数值同时写进 LLM prompt 与代码过滤，
#: 两处不可能再漂移（prompt 说 0.7、代码却按 0.5 拦 ⇒ 永远拦不到 ⇒ filtered 恒 0）。
#: Confidence gate — single source of truth: the same constant feeds both the
#: extraction prompt and the code-side filter so the two can never drift apart.
MIN_CONFIDENCE = 0.7

# ── LLM 提取 Prompt ───────────────────────────

GATE_SYSTEM_PROMPT = f"""你是一个记忆提取器。从以下对话中提取关于用户的事实、偏好和模式。

规则：
1. 只提取明确陈述或强暗示的信息。不要推测。
2. 每条记忆格式：predicate | object | category | confidence
3. category 只能是：fact（事实）、preference（偏好）、lesson（教训）、pattern（模式）
4. confidence 0.0-1.0，低于 {MIN_CONFIDENCE:g} 的不要输出。
5. 只提取真的有用的——宁缺毋滥。没有任何值得记住的，就输出"无"。
6. 避免提取：
   - 一次性/临时的信息
   - 闲聊内容
   - 对 Agent 没有帮助的信息
   - 你已经知道的信息（重复）
   - **用户让你做的事（任务指令）** — 那是 Story 的职责
   - 操作行为（如"检查状态""清理数据"） — 不是偏好
   - 区分"用户是什么样的人"和"用户让你做了什么" — 只记前者"""


@dataclass
class GateCandidate:
    """一条候选记忆（提取过程中）。"""

    predicate: str
    object: str
    category: str      # fact | preference | lesson | pattern
    confidence: float
    source: str = "stated"


@dataclass
class GateResult:
    """一次 Gate 提取的完整结果。"""

    session_id: str
    candidates: list[GateCandidate]
    stored: int = 0          # 实际写入数
    duplicates: int = 0      # 去重跳过数
    #: **被拦掉的条数** = 低置信度拦掉 + 格式不合法丢弃（真实反映，不再恒 0）
    #: Blocked candidates = low-confidence + malformed (the real number).
    filtered: int = 0
    error: Optional[str] = None
    # ── 规则前置筛（零 LLM 门）· Rule pre-filter ──
    skipped: bool = False                     # 被前置筛跳过 ⇒ 未调 LLM
    skip_reason: str = ""                     # 跳过原因（含命中项与得分，双语）
    prefilter_layer: str = ""                 # layer0 / layer1 / floor / disabled
    prefilter_score: int = 0                  # 打分明细
    prefilter_matched: tuple[str, ...] = ()   # 命中项，如 ("A.memory_directive",)
    # ── 拦掉的明细（可观测）· Blocked breakdown ──
    low_confidence: int = 0                   # 低置信度被拦掉条数
    malformed: int = 0                        # 解析不合法被丢弃条数
    truncated: int = 0                        # 被 max_candidates 截断条数


class MemoryGate:
    """刻印引擎入口——从会话中提取用户记忆。

    Usage::

        gate = MemoryGate(llm_callable, backend)
        result = await gate.extract(
            session_id="s_xxx",
            messages=session_messages,
            profile_id="<agent-profile>",
            user_id="ou_xxx",
        )

    规则前置筛 · Rule pre-filter
    --------------------------
    调 LLM 之前先过一道**零 LLM 的规则门**（``memory/prefilter.py``）：
    规则只回答「这次值不值得调 LLM」，提取什么仍由 LLM 决定。
    ``prefilter_enabled=False`` ⇒ 完全不调用该层（逐字回落「每次都抽」）。
    """

    def __init__(
        self,
        llm_callable: Callable,  # async fn(messages, system) → str
        backend: MemoryBackend,
        *,
        max_candidates: int = 5,
        min_confidence: float = MIN_CONFIDENCE,
        pattern_threshold: int = 3,
        prefilter: Optional[ImprintPrefilter] = None,
        prefilter_enabled: bool = True,
    ):
        self._llm = llm_callable
        self.backend = backend
        self.max_candidates = max_candidates
        self.min_confidence = min_confidence
        self.pattern_threshold = pattern_threshold
        # 规则前置筛：不给就建一个默认（开）；prefilter_enabled=False 则不调用
        self.prefilter = prefilter if prefilter is not None else ImprintPrefilter()
        self.prefilter_enabled = bool(prefilter_enabled)

    @classmethod
    def from_profile_config(
        cls,
        llm_callable: Callable,
        backend: MemoryBackend,
        config: Optional[dict[str, Any]] = None,
        **overrides: Any,
    ) -> "MemoryGate":
        """从 profile 配置构造 · Build from profile config.

        读 ``memory.prefilter.*``（``enabled`` / ``threshold`` / ``floor_every`` /
        ``cooldown_seconds`` / ``min_turns``）。``memory.prefilter.enabled: false``
        ⇒ 规则筛单独关掉，回落「每次都抽」（逐字回到原行为）。
        """
        opts = (((config or {}).get("memory") or {}).get("prefilter") or {})
        enabled = bool(opts.get("enabled", True))
        return cls(
            llm_callable,
            backend,
            prefilter=ImprintPrefilter.from_options(opts),
            prefilter_enabled=enabled,
            **overrides,
        )

    # ── 可观测 · Observability ──────────────────────────

    def prefilter_stats(self) -> dict[str, Any]:
        """前置规则筛的真实指标（含**拦截数**）· Real prefilter metrics."""
        if self.prefilter is None:
            return {"enabled": False, "evaluated": 0, "passed": 0, "skipped": 0}
        data = self.prefilter.stats()
        data["enabled"] = bool(self.prefilter_enabled and self.prefilter.enabled)
        return data

    def recent_prefilter_decisions(self, limit: int = 20) -> list[dict[str, Any]]:
        """最近若干次「跳过 / 进入」的原因 · Recent skip/pass reasons."""
        if self.prefilter is None:
            return []
        return self.prefilter.recent_decisions(limit)

    async def extract(
        self,
        session_id: str,
        messages: list[dict[str, Any]],
        profile_id: str,
        user_id: str,
    ) -> GateResult:
        """从会话 messages 中提取候选记忆。

        流程：
        0. **规则前置筛**（零 LLM）：不过门 ⇒ 直接返回，不调 LLM
        1. 加载会话消息（跳过 system/tool）
        2. 调用 LLM 提取三元组
        3. 过滤低置信度（被拦掉的条数如实记入 filtered）
        4. 去重（数据库已有 + 本次候选）
        5. 通过 backend 写入
        6. 限制 max_candidates（**限流**，不是质量闸门 —— 被截断的条数记入 truncated）
        """
        result = GateResult(session_id=session_id, candidates=[])

        # 过滤 system/tool 消息
        human_messages = [
            m for m in messages
            if m.get("role") in ("user", "assistant")
        ]
        if len(human_messages) < 2:
            result.error = "insufficient messages (< 2 user/assistant turns)"
            return result

        # 0. 规则前置筛（零 LLM，纯 Python）——「规则是门，LLM 是筛」
        if self.prefilter_enabled and self.prefilter is not None:
            decision: PrefilterDecision = self.prefilter.evaluate(
                session_id=session_id, messages=messages,
            )
            result.prefilter_layer = decision.layer
            result.prefilter_score = decision.score
            result.prefilter_matched = decision.matched
            if not decision.passed:
                result.skipped = True
                result.skip_reason = f"{decision.reason} · {decision.reason_en}"
                logger.info(
                    "MemoryGate: prefilter skipped session %s — %s",
                    session_id, result.skip_reason,
                )
                return result

        # 1. 构建对话文本
        dialogue_text = self._format_dialogue(human_messages)

        # 2. 调用 LLM 提取
        try:
            raw = await self._llm(
                [{"role": "user", "content": f"对话：\n{dialogue_text}\n\n输出格式（每行一条）：\npredicate | object | category | confidence"}],
                system=GATE_SYSTEM_PROMPT,
            )
            # LLM may return dict or string; normalize to string
            if isinstance(raw, dict):
                raw = raw.get("content", "")
            elif not isinstance(raw, str):
                raw = str(raw)
        except Exception as exc:
            logger.warning("Gate LLM call failed: %s", exc)
            result.error = f"LLM call failed: {exc}"
            return result

        # 3. 解析 LLM 输出（不合法行也计数 —— 它们同样是「被拦掉的」）
        candidates, malformed = self._parse_response_with_drops(raw)
        result.candidates = candidates
        result.malformed = malformed

        # 4. 过滤低置信度
        before_filter = len(candidates)
        candidates = [c for c in candidates if c.confidence >= self.min_confidence]
        result.low_confidence = before_filter - len(candidates)
        # filtered = 真正被拦掉的条数（低置信 + 格式不合法）
        result.filtered = result.low_confidence + result.malformed

        # 5. 去重 + 写入
        kept = candidates[: self.max_candidates]
        result.truncated = max(0, len(candidates) - len(kept))
        stored = 0
        dupes = 0
        for c in kept:
            # 精确重复检查：分别搜索 predicate 和 object
            pred_matches = await self.backend.search(
                c.predicate, user_id=user_id, limit=5
            )
            is_duplicate = any(
                e.predicate == c.predicate and e.object == c.object
                for e in pred_matches
            )
            if is_duplicate:
                # 递增 evidence_count
                await self.backend.update_evidence(
                    predicate=c.predicate,
                    object=c.object,
                    user_id=user_id,
                )
                dupes += 1
                continue

            # 新记录写入
            record = MemoryRecord(
                scope="user",
                user_id=user_id,
                agent_profile=profile_id,
                category=c.category,
                predicate=c.predicate,
                object=c.object,
                confidence=c.confidence,
                source=c.source,
            )
            await self.backend.store(record)
            stored += 1

        result.stored = stored
        result.duplicates = dupes

        # 状态输出：记忆提取结果（filtered/truncated 均为真实计数）
        if candidates or result.filtered or result.truncated:
            print(
                f"[memory] 💾 提取 {len(candidates)} 条候选记忆 → "
                f"写入 {stored}, 重复 {dupes}, 过滤 {result.filtered} "
                f"（低置信 {result.low_confidence} + 格式 {result.malformed}）"
                f", 截断 {result.truncated}",
                file=sys.stderr, flush=True,
            )

        return result

    # ── D3: 流程执行记忆提取 · Process execution memory extraction ──

    async def extract_process(
        self,
        process_name: str,
        process_version: str,
        step_results: dict[str, Any],
        profile_id: str,
        user_id: str,
    ) -> GateResult:
        """从流程执行结果中提取记忆（Skill↔Flow 双向打通）。

        流程执行完成后调用，将关键步骤结果和教训提取为记忆：
        - 流程完成 → 记录为 pattern 类记忆
        - 步骤失败 → 记录为 lesson 类记忆
        - 检查点结果 → 记录为 fact 类记忆

        Args:
            process_name: 流程模板名称
            process_version: 模板版本
            step_results: {step_id: StepResult} 各步骤结果
            profile_id: 执行 Agent 的 profile ID
            user_id: 用户 ID

        Returns:
            GateResult with stored/duplicates/filtered counts.
        """
        result = GateResult(session_id=f"process:{process_name}", candidates=[])

        candidates: list[GateCandidate] = []

        # 从步骤结果中提取记忆
        for step_id, step_result in step_results.items():
            if not isinstance(step_result, dict):
                continue

            ok = step_result.get("ok", True)
            output = step_result.get("output", {})

            if ok and output:
                # 成功步骤 → 记录为 fact
                for key, val in output.items():
                    if isinstance(val, (str, int, float, bool)) and str(val):
                        candidates.append(GateCandidate(
                            predicate=f"{process_name}.{step_id}.{key}",
                            object=str(val)[:500],
                            category="fact",
                            confidence=0.8,
                            source="process_execution",
                        ))

            if not ok:
                # 失败步骤 → 记录为 lesson
                error_msg = step_result.get("error", "")
                if error_msg:
                    candidates.append(GateCandidate(
                        predicate=f"{process_name}.{step_id}.error",
                        object=error_msg[:500],
                        category="lesson",
                        confidence=0.7,
                        source="process_execution",
                    ))

        # 整体完成 → 记录 pattern
        if all(
            isinstance(r, dict) and r.get("ok", False)
            for r in step_results.values()
        ):
            candidates.append(GateCandidate(
                predicate=f"{process_name}.completed",
                object=f"流程 {process_name} v{process_version} 成功完成",
                category="pattern",
                confidence=0.9,
                source="process_execution",
            ))

        if not candidates:
            return result

        result.candidates = candidates

        # 写入记忆（去重检查）
        stored = 0
        dupes = 0
        for c in candidates:
            pred_matches = await self.backend.search(
                c.predicate, user_id=user_id, limit=3
            )
            is_duplicate = any(
                e.predicate == c.predicate and e.object == c.object
                for e in pred_matches
            )
            if is_duplicate:
                await self.backend.update_evidence(
                    predicate=c.predicate,
                    object=c.object,
                    user_id=user_id,
                )
                dupes += 1
                continue

            record = MemoryRecord(
                scope="user",
                user_id=user_id,
                agent_profile=profile_id,
                category=c.category,
                predicate=c.predicate,
                object=c.object,
                confidence=c.confidence,
                source=c.source,
                tier="short_term",
                decay_started_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            )
            # 流程记忆标记为共享
            record.is_shared = True
            await self.backend.store(record)
            stored += 1

        result.stored = stored
        result.duplicates = dupes

        if candidates:
            print(
                f"[memory:process] 从流程 '{process_name}' 提取 {len(candidates)} 条 → "
                f"写入 {stored}, 重复 {dupes}",
                file=sys.stderr, flush=True,
            )

        return result

    # ── 解析 ──────────────────────────────────────

    @staticmethod
    def _parse_response_with_drops(text: str) -> tuple[list[GateCandidate], int]:
        """解析行式输出，并**如实报出被丢弃的行数** · Parse, and report dropped lines.

        Returns:
            ``(candidates, dropped)`` —— ``dropped`` = 格式不合法而被拦掉的行数
            （不足 4 段 / 置信度非数 / 类别非法 / 置信度越界）。它们同样是
            「被拦掉的条数」，只是拦在解析而不是阈值上。
        """
        candidates: list[GateCandidate] = []
        dropped = 0
        valid_categories = {"fact", "preference", "lesson", "pattern"}

        for line in text.strip().split("\n"):
            line = line.strip()
            if not line:
                continue

            # 支持 | 分隔
            parts = [p.strip() for p in line.split("|")]
            if len(parts) < 4:
                dropped += 1
                continue

            try:
                predicate, obj, category, conf_str = parts[0], parts[1], parts[2], parts[3]
                confidence = float(conf_str)
            except (ValueError, IndexError):
                dropped += 1
                continue

            if category not in valid_categories:
                dropped += 1
                continue
            if not (0.0 <= confidence <= 1.0):
                dropped += 1
                continue

            candidates.append(GateCandidate(
                predicate=predicate,
                object=obj,
                category=category,
                confidence=confidence,
            ))

        return candidates, dropped

    @staticmethod
    def _parse_response(text: str) -> list[GateCandidate]:
        """解析 LLM 返回的行式输出：predicate | object | category | confidence"""
        candidates, _dropped = MemoryGate._parse_response_with_drops(text)
        return candidates

    # ── 格式化 ────────────────────────────────────

    @staticmethod
    def _format_dialogue(messages: list[dict[str, Any]]) -> str:
        """将对话消息列表格式化为文本。"""
        lines: list[str] = []
        for msg in messages:
            role = msg.get("role", "unknown")
            content = msg.get("content", "")
            if isinstance(content, list):
                # Anthropic content blocks
                text_parts = []
                for b in content:
                    if isinstance(b, dict):
                        if b.get("type") == "text":
                            text_parts.append(b.get("text", ""))
                        elif b.get("type") == "tool_use":
                            text_parts.append(
                                f"[调用工具 {b.get('name', '?')}]"
                            )
                content = " ".join(text_parts)
            lines.append(f"[{role}] {str(content)[:2000]}")
        return "\n".join(lines)
