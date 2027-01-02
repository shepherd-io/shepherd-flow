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

from .comparator import normalize_content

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
    """单条消息的粗估 token（与 TokenBudget 唯一估算器同源，见 GitHub #615）.

    ``ensure_ascii=False``：中文消息不再转义成 uXXXX（那会把每字抬到约 1.5 token，
    尾部预算被高估）；序列化失败退回同一估算器，不再养 ``len // 4`` 副本。
    """
    try:
        from .budget import TokenBudget
    except Exception:  # noqa: BLE001 - 估算失败不能挡压缩
        return 1
    try:
        serialized = json.dumps(
            msg,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        )
    except Exception:  # noqa: BLE001 - 估算失败不能挡压缩
        serialized = str(msg)
    return TokenBudget.estimate_tokens(serialized)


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
    """一次压缩的产出（0.9.2 起带回合内动作账本的守恒计数）。"""

    compression_id: str                          # 压缩批次 ID
    turn_range: str                               # 如 "1-5"
    original_tokens: int
    compressed_tokens: int
    compression_ratio: float
    summary: str                                  # LLM 生成的摘要（仅历史轮次）
    original_message_ids: list[int] = field(default_factory=list)
    #: 本批次被裁掉的**回合内** tool_use 数量（0.9.2 · #582）。
    #: checker 的 ``in_turn_tool_accounting`` 用它做守恒校验（M2）。
    dropped_tool_calls: int = 0
    #: 实际写入动作账本的条目数量（与被裁调用一一对应；去重后仍覆盖旧条目）。
    accounted_tool_calls: int = 0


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


# ══════════════════════════════════════════════════════════════════════
# 回合内动作账本 · Current-turn action ledger（0.9.2 · #582）
# ══════════════════════════════════════════════════════════════════════
#
# 为什么需要它：#582 的现场是「单个用户回合里 86 次工具调用，压缩后只剩 6 对，
# 模型忘了自己刚做过什么，甚至误报有两个并发执行流」。病因是**当前回合的工具
# 轮次也被当成早期对话**交给文本摘要器 —— 而 :meth:`ContextCompressor._turns_to_text`
# 按 ADR-A089 只取 ``content`` 文本，工具为主的一轮摘要接近空、还被打上
# ``[早期对话]`` 标签。
#
# 0.9.2 的二分：**历史轮次**继续走 LLM 文本摘要（行为不变）；**当前用户回合**里
# 被裁掉的工具轮次改走这份**确定性**动作账本 —— 一行一次调用（序号 / 工具名 /
# 关键参数摘要 / ok-error-missing / 短结果摘要），注入 system 提示尾段的独立区块。
# 它不喂给摘要模型，也不与「历史摘要」正文混在一起（否则模型仍会把当前动作
# 当成旧会话）。

#: 动作账本区块的标题（system 提示尾段的独立区块）。
ACTION_LEDGER_HEADER = "## 本轮已执行动作 · Current-turn action ledger\n"

#: 动作账本的开场白 —— 明说「不是早期对话」。
ACTION_LEDGER_INTRO = (
    "以下动作在本轮内已经执行，是压缩后保留的动作记录，不是早期对话：\n"
)

#: 单个参数字段的截断长度（约 200 字符）· Per-field args cap.
LEDGER_FIELD_MAX_CHARS = 200
#: 短结果摘要的截断长度（约 160 字符）· Result summary cap.
LEDGER_RESULT_MAX_CHARS = 160
#: 单行账本的长度上限（约 400 字符）· Per-line cap.
LEDGER_LINE_MAX_CHARS = 400
#: 脱敏占位符 · Placeholder substituted for redacted values.
LEDGER_REDACTED = "<redacted>"

#: 框架合成「执行失败」串的前缀 —— 与 ``core/loop.py::_tool_result_status``
#: 同一判据（唯一真源在 loop，这里只用同一字面量做状态归类）。
TOOL_ERROR_TEXT_PREFIX = "Error executing tool "

#: 参数 key 命中即脱敏（归一成小写 + 下划线后做子串匹配）。
LEDGER_SENSITIVE_KEY_HINTS = (
    "token", "secret", "password", "passwd", "authorization",
    "cookie", "api_key", "apikey", "credential",
)

#: ``Bearer <credential>`` 形态的值 ⇒ 只留占位符。
_BEARER_RE = re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=:-]{8,}")
#: ``token=…`` / ``Authorization: …`` 形态的赋值 ⇒ 值换成占位符。
_SECRET_ASSIGN_RE = re.compile(
    r"(?i)\b(authorization|cookie|set_cookie|set-cookie|api_key|apikey|api-key"
    r"|access_token|refresh_token|auth_token|token|secret|password|passwd)"
    r"\s*[:=]\s*(\"[^\"]*\"|'[^']*'|[^\s,;\"'&]+)"
)


class ActionLedgerError(ValueError):
    """动作账本构造异常（消息形状异常）· Raised when the ledger cannot be built.

    调用方（``core/loop.py::_InLoopCompressor``）据此**不裁剪**回合内候选、
    保持原 messages 与原账本 —— 绝不静默丢条目后继续。
    """


@dataclass
class ActionLedgerEntry:
    """一条回合内动作账本条目 · One action-ledger line.

    Attributes:
        tool_use_id: 配对键（assistant ``tool_use.id`` == user ``tool_result.tool_use_id``）。
        tool: 工具名。
        args: 关键参数摘要（JSON 紧凑形式、key 排序、单字段约 200 字符）。
        status: ``ok`` / ``error`` / ``missing``（找不到配对结果，不臆造）。
        result: 短结果摘要（首 160 字符、已去换行、已脱敏）。
        seq: 本轮序号（``#1`` 起，提交账本时分配；多次压缩连续编号）。
    """

    tool_use_id: str
    tool: str
    args: str
    status: str
    result: str
    seq: int = 0

    def render(self) -> str:
        """渲染成一行账本（上限约 400 字符，不丢弃条目）· Render one ledger line."""
        tool = _clip_line(_redact_text(self.tool), 80)
        prefix = f"- #{self.seq} {tool} · args="
        middle = f" · {self.status} · "
        room = LEDGER_LINE_MAX_CHARS - len(prefix) - len(middle)
        if room < 40:
            # 工具名/序号极端长 ⇒ 整行截断（条目仍在，只是变短）
            return _clip_line(
                f"{prefix}{self.args}{middle}{self.result}", LEDGER_LINE_MAX_CHARS
            )
        args = _clip_line(
            self.args,
            min(len(self.args), max(LEDGER_FIELD_MAX_CHARS, room // 2), room),
        )
        result = _clip_line(self.result, room - len(args))
        if not result:
            return _clip_line(
                f"{prefix}{args} · {self.status}", LEDGER_LINE_MAX_CHARS
            )
        return f"{prefix}{args}{middle}{result}"


def _clip_line(text: str, limit: int) -> str:
    """按字符上限截断（超长加 ``…``，不静默丢整条）· Clip to *limit* chars."""
    text = "" if text is None else str(text)
    limit = max(0, int(limit))
    if len(text) <= limit:
        return text
    if limit <= 0:
        return ""
    if limit == 1:
        return "…"
    return text[: limit - 1] + "…"


def _is_sensitive_ledger_key(key: Any) -> bool:
    """参数 key 是否敏感（命中敏感词表即脱敏）· Is this arg key sensitive?"""
    normalized = re.sub(r"[^a-z0-9]", "_", str(key or "").lower())
    return any(hint in normalized for hint in LEDGER_SENSITIVE_KEY_HINTS)


def _redact_text(text: Any) -> str:
    """把凭据从文本里抹掉（Bearer / ``token=…`` 形态）· Scrub credentials."""
    out = _BEARER_RE.sub(f"Bearer {LEDGER_REDACTED}", "" if text is None else str(text))
    return _SECRET_ASSIGN_RE.sub(lambda m: f"{m.group(1)}={LEDGER_REDACTED}", out)


def _stringify_ledger_value(value: Any) -> str:
    """把参数值转成字符串（结构化的用 JSON 紧凑形式）· Stringify one arg value."""
    if isinstance(value, str):
        return value
    try:
        return json.dumps(
            value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
            default=str,
        )
    except (TypeError, ValueError):
        return str(value)


def _sanitize_ledger_value(
    value: Any, depth: int = 0, leaf_limit: int = LEDGER_FIELD_MAX_CHARS
) -> Any:
    """递归脱敏 + 叶子截断（保留 JSON 结构，不把嵌套对象拍平成字符串）.

    · 敏感 key（任意层级）⇒ 值换成 ``<redacted>``；
    · 字符串叶子 ⇒ ``_redact_text`` + 截断到 ``leaf_limit``；
    · 数字/布尔/``None`` ⇒ 原样保留（账本是给人看的，``{"limit":5}`` 比
      ``{"limit":"5"}`` 更诚实）；
    · 其余对象 ⇒ 字符串化后再脱敏截断。深度上限防畸形自引用结构。
    """
    if depth > 4:
        return _clip_line(_redact_text(_stringify_ledger_value(value)), leaf_limit)
    if isinstance(value, dict):
        return {
            str(k): (
                LEDGER_REDACTED
                if _is_sensitive_ledger_key(k)
                else _sanitize_ledger_value(v, depth + 1, leaf_limit)
            )
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [_sanitize_ledger_value(v, depth + 1, leaf_limit) for v in value[:50]]
    if isinstance(value, str):
        return _clip_line(_redact_text(value), leaf_limit)
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return _clip_line(_redact_text(_stringify_ledger_value(value)), leaf_limit)


def _summarize_ledger_args(raw: Any) -> str:
    """关键参数摘要：JSON 紧凑、key 排序、整串 ≤ 200 字符、敏感值脱敏.

    超长时**先缩叶子字符串**（反复减半）而不是把 JSON 拦腰截断 —— 账本条目
    因此始终是合法 JSON、key 名不丢；只有 key 极多（连 key 名都放不下）才
    退化成硬截断。
    """
    if raw is None:
        return "{}"
    if not isinstance(raw, dict):
        return _clip_line(
            _redact_text(_stringify_ledger_value(raw)), LEDGER_FIELD_MAX_CHARS
        )
    text = ""
    leaf_limit = LEDGER_FIELD_MAX_CHARS
    for _ in range(8):
        parts: dict[str, Any] = {}
        for key in sorted(raw, key=lambda k: str(k)):
            name = str(key)
            if _is_sensitive_ledger_key(name):
                parts[name] = LEDGER_REDACTED
                continue
            parts[name] = _sanitize_ledger_value(raw[key], leaf_limit=leaf_limit)
        try:
            text = json.dumps(
                parts, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                default=str,
            )
        except (TypeError, ValueError):  # pragma: no cover - 兜底：不因参数形状炸账本
            return _clip_line(_redact_text(str(parts)), LEDGER_FIELD_MAX_CHARS)
        if len(text) <= LEDGER_FIELD_MAX_CHARS or leaf_limit <= 16:
            break
        leaf_limit = max(16, leaf_limit // 2)
    if len(text) > LEDGER_FIELD_MAX_CHARS:  # pragma: no cover - key 极多才走到
        return _clip_line(text, LEDGER_FIELD_MAX_CHARS)
    return text


def _iter_ledger_blocks(msg: dict[str, Any]) -> list[dict[str, Any]]:
    """消息的 content block 列表（与 comparator 的 block 遍历同形）."""
    content = msg.get("content")
    if isinstance(content, list):
        return [b for b in content if isinstance(b, dict)]
    if content is None or isinstance(content, str):
        return []
    raise ActionLedgerError(f"unsupported message content type: {type(content).__name__}")


def _ledger_result_text(block: dict[str, Any]) -> str:
    """tool_result block 的正文（复用 comparator 的模块化取文本）."""
    return normalize_content(block.get("content", ""))


def _ledger_result_status(block: dict[str, Any]) -> str:
    """结果状态：``is_error`` 或框架合成失败前缀 ⇒ error，其余 ok."""
    if block.get("is_error") is True:
        return "error"
    if _ledger_result_text(block).startswith(TOOL_ERROR_TEXT_PREFIX):
        return "error"
    return "ok"


def _ledger_result_summary(block: dict[str, Any] | None) -> str:
    """短结果摘要：去换行、脱敏、截断到 ~160 字符."""
    if block is None:
        return "(no tool_result)"
    text = _redact_text(_ledger_result_text(block))
    text = " ".join(str(text).split())
    return _clip_line(text, LEDGER_RESULT_MAX_CHARS)


def build_action_ledger_entry(
    *,
    tool_use_id: str,
    tool: str,
    raw_input: Any,
    result_block: dict[str, Any] | None = None,
) -> ActionLedgerEntry:
    """构造一条账本条目 · Build one ledger entry (deterministic, no LLM)."""
    return ActionLedgerEntry(
        tool_use_id=str(tool_use_id),
        tool=str(tool or "unknown"),
        args=_summarize_ledger_args(raw_input),
        status="missing" if result_block is None else _ledger_result_status(result_block),
        result=_ledger_result_summary(result_block),
    )


def build_in_turn_action_ledger(
    turns: list[list[dict[str, Any]]],
) -> tuple[list[ActionLedgerEntry], list[str]]:
    """从被裁的回合内轮次提取确定性动作账本 · Deterministic action ledger.

    从 assistant 的 ``tool_use`` 块与 user 的 ``tool_result`` 块按 ``tool_use_id``
    配对，按 ``tool_use`` 的出现顺序（= 执行顺序）排列；找不到配对结果写
    ``missing``（不臆造）。

    Args:
        turns: 被裁掉的回合内轮次（:func:`split_message_turns` 的产物，保持原顺序）。

    Returns:
        ``(entries, dropped_ids)`` —— ``entries`` 尚未分配 ``seq``（提交账本时按
        账本已有条目数续编）；``dropped_ids`` 是被裁的 ``tool_use`` id 列表
        （与 ``entries`` 同序，重复 id 原样保留，供 checker 的守恒计数）。

    Raises:
        ActionLedgerError: 消息形状异常（block 缺 id / 缺 name / content 类型不认识）。
    """
    calls: list[tuple[str, str, Any]] = []      # (id, name, input) 按出现顺序
    seen_calls: set[str] = set()
    results: dict[str, dict[str, Any]] = {}
    for turn in turns or []:
        for msg in turn:
            if not isinstance(msg, dict):
                raise ActionLedgerError(
                    f"message is not a dict: {type(msg).__name__}"
                )
            role = msg.get("role", "")
            for block in _iter_ledger_blocks(msg):
                btype = block.get("type")
                if role == "assistant" and btype == "tool_use":
                    call_id = block.get("id")
                    if not isinstance(call_id, str) or not call_id:
                        raise ActionLedgerError("tool_use block missing id")
                    name = str(block.get("name") or "").strip()
                    if not name:
                        raise ActionLedgerError(
                            f"tool_use block missing name (id={call_id})"
                        )
                    if call_id in seen_calls:
                        # 重复 id：只记一次（与账本按 tool_use_id 去重同一口径）
                        continue
                    seen_calls.add(call_id)
                    calls.append((call_id, name, block.get("input")))
                elif role == "user" and btype == "tool_result":
                    rid = block.get("tool_use_id")
                    if not isinstance(rid, str) or not rid:
                        raise ActionLedgerError("tool_result block missing tool_use_id")
                    results.setdefault(rid, block)

    entries: list[ActionLedgerEntry] = []
    dropped_ids: list[str] = []
    for call_id, name, raw_input in calls:
        dropped_ids.append(call_id)
        entries.append(
            build_action_ledger_entry(
                tool_use_id=call_id,
                tool=name,
                raw_input=raw_input,
                result_block=results.get(call_id),
            )
        )
    return entries, dropped_ids


def render_action_ledger(entries: list[ActionLedgerEntry] | None) -> str:
    """把账本条目渲染成 system 提示尾段的独立区块 · Render the ledger block.

    没有条目 ⇒ 空串（调用方据此**不注入任何新内容**，system 提示与 0.9.1
    逐字一致）。
    """
    items = [e for e in (entries or []) if isinstance(e, ActionLedgerEntry)]
    if not items:
        return ""
    body = "\n".join(e.render() for e in items)
    return f"{ACTION_LEDGER_HEADER}{ACTION_LEDGER_INTRO}{body}"


def make_ledger_batch_result(
    *,
    original_tokens: int,
    compressed_tokens: int,
    dropped_tool_calls: int,
    accounted_tool_calls: int,
) -> CompressionResult:
    """只有回合内候选时（不调 LLM）的批次结果 · Deterministic ledger-only batch.

    ``summary`` 为空是**如实**：这一批没有文本摘要，只有动作账本（账本在
    system 提示的独立区块里）。
    """
    import uuid as _uuid

    original = max(1, int(original_tokens or 0))
    compressed = max(1, int(compressed_tokens or 0))
    return CompressionResult(
        compression_id=f"cmp_{_uuid.uuid4().hex[:12]}",
        turn_range=f"in-turn:{int(dropped_tool_calls)}",
        original_tokens=original,
        compressed_tokens=compressed,
        compression_ratio=round(compressed / original, 3),
        summary="",
        dropped_tool_calls=int(dropped_tool_calls),
        accounted_tool_calls=int(accounted_tool_calls),
    )
