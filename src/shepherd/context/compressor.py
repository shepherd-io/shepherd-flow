"""上下文压缩引擎 — LLM 摘要 + 关联感知增强。

朴素压缩是盲目的一一将前 N 轮对话全部丢给 LLM 压缩。
关联感知压缩：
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


def split_message_turns(
    messages: list[dict[str, Any]],
) -> list[list[dict[str, Any]]]:
    """把模型消息流按「轮」切分 · Split a model message stream into turns.

    切分规则（GitHub #333：**工具回合也算一轮**）：

    1. ``role == "user"`` 且不是 tool_result 的消息开始新的一轮（普通用户发言 /
       框架提醒）；
    2. tool 结果（role=user + tool_result block）不单独开轮；
    3. ``role == "assistant"`` 且**上一条**是 tool_result ⇒ 开始新的一轮。
       一次工具回合 = ``[assistant(tool_use…) + user(tool_result…)]`` —— 整轮
       切分 ⇒ ``tool_call`` / ``tool_result`` 成对不被拆散。

    没有工具链的消息流（session history：user/assistant 文本消息）切分结果与
    「每条 user 开始一轮」的旧实现逐轮一致。
    """
    turns: list[list[dict[str, Any]]] = []
    current: list[dict[str, Any]] = []
    prev_was_tool_result = False
    for msg in messages:
        role = msg.get("role", "")
        is_tool_result = role == "user" and _is_tool_result_msg(msg)
        starts_new = False
        if role == "user" and current and not is_tool_result:
            starts_new = True
        elif role == "assistant" and prev_was_tool_result:
            # 工具回合的下一轮模型输出 ⇒ 新的一轮起点
            starts_new = True
        if starts_new:
            turns.append(current)
            current = []
        current.append(msg)
        prev_was_tool_result = is_tool_result
    if current:
        turns.append(current)
    return turns


#: 尾部保护 token 预算（对齐 Hermes lean tail；见 #333 讨论）：
#: 尾部按窗口的 2.5% 封顶（10K 下限 / 25K 上限），避免 20 条消息被几个巨型
#: tool_result 撑爆；真正计入 ``protect_last_n`` 条数的是「人类消息 + AI 文本结论」，
#: 工具调用/工具结果正文**不计入**这个下限（与旧版摘要设计一致）。
TAIL_TOKEN_FLOOR = 10_000
TAIL_TOKEN_CAP = 25_000
TAIL_WINDOW_RATIO = 0.025


def tail_token_budget(context_length: int) -> int:
    """尾部保护 token 预算（窗口 2.5%，夹在 10K..25K）."""
    try:
        n = int(context_length or 0)
    except (TypeError, ValueError):
        n = 0
    if n <= 0:
        return TAIL_TOKEN_FLOOR
    return max(TAIL_TOKEN_FLOOR, min(TAIL_TOKEN_CAP, int(n * TAIL_WINDOW_RATIO)))


def _message_estimate_tokens(msg: dict[str, Any]) -> int:
    """单条消息的粗估 token（与 TokenBudget 同一估算器，失败退回字符数/4）."""
    try:
        from .budget import TokenBudget

        return TokenBudget.estimate_tokens(
            json.dumps(msg, ensure_ascii=True, sort_keys=True, default=str)
        )
    except Exception:  # noqa: BLE001 - 估算失败不能挡压缩
        return max(1, len(str(msg)) // 4)


def _is_meaningful_message(msg: dict[str, Any]) -> bool:
    """这条消息是否计入 ``protect_last_n``：人类消息或 AI 文本结论.

    工具调用 / 工具结果正文不计入 —— 旧版压缩设计只按人类消息与 AI 结论评估，
    工具消息在摘要评估里没有多大意义（#333 讨论）。工具轮次仍参与整轮切分与
    token 占用，但不占「保护消息条数」的名额。
    """
    role = msg.get("role")
    if role not in ("user", "assistant"):
        return False
    if role == "user" and _is_tool_result_msg(msg):
        return False
    content = msg.get("content", "")
    if isinstance(content, str):
        return bool(content.strip())
    if isinstance(content, list):
        return any(
            isinstance(b, dict)
            and b.get("type") == "text"
            and str(b.get("text", "")).strip()
            for b in content
        )
    return False


def tail_turn_count(
    messages: list[dict[str, Any]],
    *,
    min_messages: int = 20,
    max_tail_tokens: int = TAIL_TOKEN_CAP,
) -> int:
    """从末尾选整轮，至少覆盖 ``min_messages`` 条人类消息/AI 文本结论且不超预算.

    ``protect_last_n``（配置）的语义是近期**对话消息**条数（旧设计：人类消息 + AI
    输出结论；工具消息没有太大意义，不计入条数）；压缩按整轮裁，所以这里把
    「消息条数下限」换算成「尾部保留轮数」，并加 Hermes 同款尾部 token 封顶：
    尾部优先按 token 预算从后往前保留（整轮保留 ⇒ tool_call/tool_result 不拆），
    预算内尽量满足 ``min_messages`` 条有效对话消息；最后一条消息所在的轮次永远保留。
    """
    turns = split_message_turns(messages)
    if not turns:
        return 0
    try:
        min_messages = max(1, int(min_messages or 1))
    except (TypeError, ValueError):
        min_messages = 1
    try:
        max_tail_tokens = max(1, int(max_tail_tokens or 1))
    except (TypeError, ValueError):
        max_tail_tokens = TAIL_TOKEN_CAP

    kept = 0
    kept_msgs = 0
    kept_turns = 0
    kept_tokens = 0
    for turn in reversed(turns):
        cost = sum(_message_estimate_tokens(m) for m in turn)
        # 最后一条消息所在的轮次永远保留（即使它自己超过预算）。
        if kept > 0 and (
            kept_tokens + cost > max_tail_tokens
            or kept_msgs >= min_messages
            or kept_turns >= min_messages
        ):
            break
        kept += 1
        kept_turns += 1
        kept_msgs += sum(1 for m in turn if _is_meaningful_message(m))
        kept_tokens += cost
    return kept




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
        """将 messages 按 turn 切分（与 :func:`split_message_turns` 同源）。

        user 文本消息 / tool_result 之后的 assistant 消息都开始新的一轮 ——
        长工具回合的 run 里「一轮」= 一次 tool 回合（GitHub #333）。
        """
        return split_message_turns(messages)

    @staticmethod
    def _turns_to_text(turns: list[list[dict[str, Any]]]) -> str:
        """将多个 turn 拼接为纯文本（只取 text，不含工具调用/结果正文）.

        保留旧版压缩设计：摘要按人类消息与 AI 文本结论评估；工具调用/工具结果
        对摘要没有太大意义，只保留角色标记（#333 讨论）。
        """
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
                if str(content).strip():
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

    # ── 关联感知压缩 ───────────────────

    async def compress_with_relevance(
        self,
        messages: list[dict[str, Any]],
        latest_message: str,
        session_id: str = "",
        relevance_window: int = 3,
        relevance_threshold: float = 0.6,
        protected_turns: int | None = None,
    ) -> CompressionResult:
        """关联感知压缩。

        1. 将消息按轮次（turn）分组
        2. 对最近 relevance_window 轮，评估与 latest_message 的关联度
        3. 关联度 ≥ threshold → 保留详细
           关联度 < threshold → 压缩为摘要
           window 之外 → 全部压缩为摘要
        4. 拼接结果

        ``protected_turns``（可选）覆盖构造期的 ``protected_recent_turns``：
        builder 用 :func:`tail_turn_count` 把 ``protect_last_n``（消息条数）换算成
        尾部保留轮数后从这儿传入，避免把「消息」误当「轮次」。
        """
        turns = self._split_by_turns(messages)
        n_protected = (
            max(0, int(protected_turns))
            if protected_turns is not None
            else max(1, int(self.protected_recent_turns))
        )

        if len(turns) <= n_protected:
            return CompressionResult(
                compression_id=f"cmp_{self._uuid.uuid4().hex[:12]}",
                turn_range=f"1-{len(turns)}",
                original_tokens=len(str(messages)) // 4,
                compressed_tokens=0,
                compression_ratio=1.0,
                summary="(too short to compress)",
            )

        # 保护最近 n_protected 轮不动（0 ⇒ 不额外保护，调用方已算好尾部）
        protected = turns[-n_protected:] if n_protected else []
        candidate_turns = turns[:-n_protected] if n_protected else turns

        if not candidate_turns:
            return CompressionResult(
                compression_id=f"cmp_{self._uuid.uuid4().hex[:12]}",
                turn_range=f"1-{len(turns)}",
                original_tokens=len(str(messages)) // 4,
                compressed_tokens=0,
                compression_ratio=1.0,
                summary="(no turns to compress)",
            )

        return await self.compress_turns(
            candidate_turns,
            latest_message,
            relevance_window=relevance_window,
            relevance_threshold=relevance_threshold,
        )

    async def compress_turns(
        self,
        turns: list[list[dict[str, Any]]],
        latest_message: str,
        *,
        relevance_window: int = 3,
        relevance_threshold: float = 0.6,
    ) -> CompressionResult:
        """压缩**调用方给定**的若干轮（关联感知）· Compress the given turns.

        与 :meth:`compress_with_relevance` 同一套内部逻辑（关联度窗口 + LLM 摘要），
        区别只在「压哪几轮」由调用方给定 —— 回合内压缩（core/loop.py，GitHub #333）
        要压的是**被裁掉的那几轮**，而不是「除最后 N 轮之外的全部」。

        摘要只取 text（人类消息 + AI 文本结论）：不把工具消息正文喂给摘要模型。
        """
        # 对最近的 relevance_window 轮做关联度评估
        window_turns = turns[-relevance_window:] if len(turns) >= relevance_window else turns
        older_turns = turns[:-relevance_window] if len(turns) > relevance_window else []

        summary_parts: list[str] = []

        # 评估窗口内每轮的关联度
        for turn in window_turns:
            turn_text = self._turns_to_text([turn])
            relevance = await self._assess_relevance(turn_text, latest_message)

            if relevance >= relevance_threshold:
                # 保留详细
                summary_parts.append(
                    f"[关联度 {relevance:.1f}] " + turn_text[:500]
                )
            else:
                # 压缩为简短摘要
                compressed = await self._call_llm_compress(turn_text)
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
            turn_range=f"1-{len(turns)}",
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
