"""上下文压缩引擎 — LLM 摘要 + 关联感知增强 (Phase 1 Batch 2)。

Batch 1 压缩是盲目的一一将前 N 轮对话全部丢给 LLM 压缩。
Batch 2 关联感知压缩：
- 计算最近 3 轮与最新消息的关联度
- 关联度高的轮次 → 保留详细内容
- 关联度低的轮次 → 压缩为一句话摘要
- 3 轮之外的 → 全部压缩为摘要
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any, Optional

COMPRESSION_SYSTEM_PROMPT = """将以下对话压缩为结构化摘要。保留：
1. 关键决策和结论
2. 用户表达的偏好和需求
3. 重要的技术细节（代码片段保留关键部分）
4. 未解决的问题

丢弃：
1. 寒暄和闲聊
2. 重复确认的内容
3. 已经完成的中间步骤细节"""

RELEVANCE_SYSTEM_PROMPT = """评估以下对话片段与最新消息的关联度。

对话片段：
{turn_messages}

最新消息：{latest_message}

只输出一个 0.0-1.0 的数值，不要任何解释。"""


def _is_tool_result_msg(msg: dict[str, Any]) -> bool:
    """判断一条消息是否为 tool 结果。

    防御将来「tool 链落库」或「A2A 消息进历史」时，role=user 但 content
    含 tool_result block 的消息不应被当作新一轮的起点。
    """
    content = msg.get("content", "")
    if isinstance(content, list):
        return any(
            isinstance(b, dict) and b.get("type") == "tool_result"
            for b in content
        )
    return False


@dataclass
class CompressionResult:
    """一次压缩的产出。"""

    compression_id: str                          # 压缩批次 ID
    turn_range: str                               # 如 "1-5"
    original_tokens: int
    compressed_tokens: int
    compression_ratio: float
    summary: str                                  # LLM 生成的摘要
    original_message_ids: list[int] = field(default_factory=list)


class ContextCompressor:
    """压缩引擎——将旧对话轮次交给 LLM 生成摘要。

    Usage::

        comp = ContextCompressor(llm_callable)
        result = await comp.compress(
            messages_to_compress,
            session_id="s_xxx",
            turn_range=(1, 5),
        )
    """

    def __init__(
        self,
        llm_callable,              # async fn(messages, system) → str
        protected_recent_turns: int = 5,
        target_ratio: float = 0.20,
    ):
        self._llm = llm_callable
        self.protected_recent_turns = protected_recent_turns
        self.target_ratio = target_ratio

        import uuid
        self._uuid = uuid  # 用于生成 compression_id

    async def compress(
        self,
        messages: list[dict[str, Any]],
        *,
        session_id: str = "",
        turn_range: tuple[int, int] | None = None,
        message_ids: list[int] | None = None,
    ) -> CompressionResult:
        """压缩对话消息列表（不含最近 protected_recent_turns 轮）。

        *messages* — 完整的 messages 列表（含 role + content）。
        ``turn_range`` 可在调用方计算好后传入。
        """
        # 按 turn 切分（每个 user/assistant 对计为一轮）
        turns = self._split_by_turns(messages)

        if len(turns) <= self.protected_recent_turns:
            # 无需压缩：对话还不够长
            return CompressionResult(
                compression_id=f"cmp_{self._uuid.uuid4().hex[:12]}",
                turn_range=f"1-{len(turns)}",
                original_tokens=0,
                compressed_tokens=0,
                compression_ratio=1.0,
                summary="(too short to compress)",
                original_message_ids=message_ids or [],
            )

        # 待压缩的轮次 = 排除最近 N 轮
        to_compress = turns[:-self.protected_recent_turns]
        protected = turns[-self.protected_recent_turns:]

        # 构建压缩文本
        original_text = self._turns_to_text(to_compress)
        original_tokens = max(1, len(original_text) // 4)

        # 调用 LLM 压缩
        summary = await self._call_llm_compress(original_text)
        compressed_tokens = max(1, len(summary) // 4)

        # 计算 turn_range
        if turn_range is None:
            first = 1
            last = first + len(to_compress) - 1
            turn_range_str = f"{first}-{last}"
        else:
            turn_range_str = f"{turn_range[0]}-{turn_range[1]}"

        return CompressionResult(
            compression_id=f"cmp_{self._uuid.uuid4().hex[:12]}",
            turn_range=turn_range_str,
            original_tokens=original_tokens,
            compressed_tokens=compressed_tokens,
            compression_ratio=round(compressed_tokens / original_tokens, 3),
            summary=summary,
            original_message_ids=message_ids or [],
        )

    # ── 内部 ──────────────────────────────────────

    def _split_by_turns(
        self, messages: list[dict[str, Any]]
    ) -> list[list[dict[str, Any]]]:
        """将 messages 按 turn 切分。每次 user 消息开始新 turn。

        tool 结果（role=user 且 content 含 tool_result block）不算新轮，
        归入当前轮——防御将来 tool 链落库 / A2A 消息进历史。
        """
        turns: list[list[dict[str, Any]]] = []
        current: list[dict[str, Any]] = []
        for msg in messages:
            role = msg.get("role", "")
            if role == "user" and current and not _is_tool_result_msg(msg):
                turns.append(current)
                current = []
            current.append(msg)
        if current:
            turns.append(current)
        return turns

    @staticmethod
    def _turns_to_text(turns: list[list[dict[str, Any]]]) -> str:
        """将多个 turn 拼接为纯文本。"""
        lines: list[str] = []
        for i, turn in enumerate(turns):
            lines.append(f"# Turn {i + 1}")
            for msg in turn:
                role = msg.get("role", "unknown")
                content = msg.get("content", "")
                if isinstance(content, list):
                    content = " ".join(
                        b.get("text", "") for b in content
                        if isinstance(b, dict) and b.get("type") == "text"
                    )
                lines.append(f"[{role}] {str(content)[:2000]}")
        return "\n".join(lines)

    async def _call_llm_compress(self, text: str) -> str:
        """调用 LLM 生成压缩摘要。"""
        prompt = f"对话：\n{text}\n\n输出压缩后的摘要（用 Markdown 格式）："
        result = await self._llm(
            [{"role": "user", "content": prompt}],
            system=COMPRESSION_SYSTEM_PROMPT,
        )
        return result if isinstance(result, str) else str(result)

    # ── Batch 2: 关联感知压缩 ───────────────────

    async def compress_with_relevance(
        self,
        messages: list[dict[str, Any]],
        latest_message: str,
        session_id: str = "",
        relevance_window: int = 3,
        relevance_threshold: float = 0.6,
    ) -> CompressionResult:
        """关联感知压缩（Phase 1 Batch 2）。

        1. 将消息按轮次（turn）分组
        2. 对最近 relevance_window 轮，评估与 latest_message 的关联度
        3. 关联度 ≥ threshold → 保留详细
           关联度 < threshold → 压缩为摘要
           window 之外 → 全部压缩为摘要
        4. 拼接结果
        """
        turns = self._split_by_turns(messages)

        if len(turns) <= self.protected_recent_turns:
            return CompressionResult(
                compression_id=f"cmp_{self._uuid.uuid4().hex[:12]}",
                turn_range=f"1-{len(turns)}",
                original_tokens=len(str(messages)) // 4,
                compressed_tokens=0,
                compression_ratio=1.0,
                summary="(too short to compress)",
            )

        # 保护最近 N 轮不动
        protected = turns[-self.protected_recent_turns:]
        candidate_turns = turns[:-self.protected_recent_turns]

        if not candidate_turns:
            return CompressionResult(
                compression_id=f"cmp_{self._uuid.uuid4().hex[:12]}",
                turn_range=f"1-{len(turns)}",
                original_tokens=len(str(messages)) // 4,
                compressed_tokens=0,
                compression_ratio=1.0,
                summary="(no turns to compress)",
            )

        # 对最近的 relevance_window 轮做关联度评估
        window_turns = candidate_turns[-relevance_window:] if len(candidate_turns) >= relevance_window else candidate_turns
        older_turns = candidate_turns[:-relevance_window] if len(candidate_turns) > relevance_window else []

        summary_parts: list[str] = []

        # 评估窗口内每轮的关联度
        for i, turn in enumerate(window_turns):
            turn_text = self._turns_to_text([turn])
            relevance = await self._assess_relevance(turn_text, latest_message)

            if relevance >= relevance_threshold:
                # 保留详细
                summary_parts.append(
                    f"[关联度 {relevance:.1f}] " + self._turns_to_text([turn])[:500]
                )
            else:
                # 压缩为简短摘要
                compressed = await self._call_llm_compress(
                    self._turns_to_text([turn])
                )
                summary_parts.append(
                    f"[关联度 {relevance:.1f}, 压缩] {compressed[:200]}"
                )

        # 老轮次全部压缩
        if older_turns:
            old_text = self._turns_to_text(older_turns)
            old_compressed = await self._call_llm_compress(old_text)
            summary_parts.insert(0, f"[早期对话] {old_compressed[:300]}")

        summary = "\n".join(summary_parts)

        original_text_len = sum(
            len(self._turns_to_text([t])) for t in (older_turns + window_turns)
        )

        return CompressionResult(
            compression_id=f"cmp_{self._uuid.uuid4().hex[:12]}",
            turn_range=f"1-{len(candidate_turns)}",
            original_tokens=max(1, original_text_len // 4),
            compressed_tokens=max(1, len(summary) // 4),
            compression_ratio=round(
                max(1, len(summary) // 4) / max(1, original_text_len // 4), 3
            ),
            summary=summary,
        )

    async def _assess_relevance(
        self,
        turn_messages: str,
        latest_message: str,
    ) -> float:
        """LLM 判断关联度（0.0-1.0）。

        Prompt 极简——只输出一个数字。
        """
        try:
            result = await self._llm(
                [{"role": "user", "content": RELEVANCE_SYSTEM_PROMPT.format(
                    turn_messages=turn_messages[:2000],
                    latest_message=latest_message[:500],
                )}],
                system="你是对话关联度分析师。只输出一个 0.0-1.0 的数字。",
            )
            text = result if isinstance(result, str) else str(result)
            # 提取数字
            match = re.search(r'(\d+\.?\d*)', text)
            if match:
                return max(0.0, min(1.0, float(match.group(1))))
        except Exception:
            pass
        return 0.0
