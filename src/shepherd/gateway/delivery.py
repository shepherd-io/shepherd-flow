"""DeliveryEngine — message delivery with retry and segmentation.

Wraps platform adapters' send_message with exponential backoff retry
and automatic long-message segmentation.

**消息形态分层**（设计：``design-message-visual-tiers-v1.0`` §二/§三/§四）：
出站消息按 ``kind`` 分三层，**形态由 kind 决定**（调用方不自己选 ``msg_type``）：

- ``framework_event`` —— 系统决策导致的持久对象变更（建/绑/推进/归档 Story…）
  ⇒ ``post`` + ``md``（高辨识）
- ``tool_progress``   —— 运行中的过程信息（📁 项目: / 💻 终端: / ⏳ 处理中…）
  ⇒ ``text``（**不升级**：过程信息做醒目 = 噪音²，反而淹没事件）
- ``response``        —— Agent 回复 ⇒ 按内容自动（``detect_markdown``）

判据：**「它改变了系统的持久状态吗？」** 是 ⇒ 框架事件 ｜ 否 ⇒ 工具进度。
（短暂但重要、且**要求用户回应**的提示 —— 如审批卡/确认反问 —— 按框架事件处理。）

**系统消息打标**（卡片 TASK-0020 ①）：本投递层是「网关 → 人类」的唯一出口 ⇒
出站成功后把 ``message_id``（+ chat_id）登记进 ``system_message_log``。
飞书回复事件只给 ``parent_id``：登记表是判断「人类引用的那条消息是不是系统消息」的
唯一依据（人类消息是入站，不经本层 ⇒ 天然不会被登记）。

**出站身份前缀**（卡片 TASK-0019 ①）：本层同时是**唯一**给出站消息加
``{本体名}·{N}号`` 的地方（分身有号、本体无号）—— 见
:mod:`shepherd.gateway.outbound_identity`。加前缀**不改变**正文（自成一行），
也不参与 ``kind`` ⇒ ``msg_type`` 的形态判定。

Design: docs/design/gateway.md, design-message-visual-tiers-v1.0,
        design-host-avatar-identity-v2.0
"""

from __future__ import annotations

import asyncio
import logging
import re as _re
from typing import Callable, Optional

from shepherd.gateway import outbound_identity
from shepherd.gateway.adapter_base import PlatformAdapter, SendResult

logger = logging.getLogger(__name__)

# Feishu text message practical length limit (characters).
MAX_MSG_LEN = 15000

# ── 消息形态分层 · Message visual tiers ────────────────────────────────
#: 框架事件（系统决策产生的持久对象变更）⇒ post + md
KIND_FRAMEWORK_EVENT = "framework_event"
#: 工具进度（运行中的过程信息）⇒ text（保持轻量，不升级形态）
KIND_TOOL_PROGRESS = "tool_progress"
#: Agent 回复 ⇒ 按内容自动（同上，现状已正确，不变）
KIND_RESPONSE = "response"

#: 合法 kind 集合（审计/校验用）· The three declared tiers.
MSG_KINDS = (KIND_FRAMEWORK_EVENT, KIND_TOOL_PROGRESS, KIND_RESPONSE)

#: kind → 固定形态（框架事件 / 工具进度各一种；回复按内容自动 ⇒ 不在表内）
_KIND_FIXED_MSG_TYPE = {
    KIND_FRAMEWORK_EVENT: "markdown",   # Feishu post+md
    KIND_TOOL_PROGRESS: "text",
}

# ── Markdown detection (Hermes-style) ──
# Auto-select msg_type "markdown" (post+md) vs "text" based on content.
# 形态判定属**投递层**职责：从 gateway/core.py 平移至此（正则与行为逐字不变）。

_MD_HINT = _re.compile(
    r"(^#{1,6}\s)|(^\s*[-*]\s)|(^\s*\d+\.\s)|(^\s*---+\s*$)|(```)|(`[^`\n]+`)"
    r"|(\*\*[^*\n].+?\*\*)|(~~[^~\n].+?~~)|(<u>.+?</u>)"
    r"|(\*[^*\n]+\*)|(\[[^\]]+\]\([^)]+\))|(^>\s)"
    # Markdown table: header row + separator row (Feishu post+md supports this as of 2026-06)
    r"|(^\|.*\|\n\|[-|: ]+\|)",
    _re.MULTILINE,
)


def detect_markdown(text: str) -> str:
    """Return ``"markdown"`` if *text* contains Markdown syntax, else ``"text"``.

    Hermes-style: match any of ~15 Markdown patterns — headings, lists,
    code fences, links, bold/italic/strikethrough, blockquotes.
    """
    return "markdown" if _MD_HINT.search(text) else "text"


#: 旧名兼容（原 ``shepherd.gateway.core._detect_markdown`` 的调用方仍可用）
_detect_markdown = detect_markdown


def resolve_msg_type(kind: str, content: str = "") -> str:
    """``kind`` ⇒ 出站形态（**调用方不自己选 msg_type**）· Kind → message type.

    - ``framework_event`` → ``"markdown"``（飞书 post + md）
    - ``tool_progress``   → ``"text"``（灰字轻量，不升级）
    - ``response``        → 按内容自动（:func:`detect_markdown`，现状不变）

    未知 kind 按 ``response`` 处理（并告警），绝不因形态问题丢消息。
    """
    if kind in _KIND_FIXED_MSG_TYPE:
        return _KIND_FIXED_MSG_TYPE[kind]
    if kind != KIND_RESPONSE:
        logger.warning("DeliveryEngine: unknown kind=%r → fallback to response", kind)
    return detect_markdown(content)



class DeliveryEngine:
    """Message delivery engine with retry and segmentation.

    Wraps a platform adapter's ``send_message`` with:
    - Exponential backoff on ``RateLimitError`` and ``NetworkError``
    - Automatic segmentation of messages exceeding *max_len*
    - Optional emoji reaction after text delivery

    Usage::

        engine = DeliveryEngine()
        result = await engine.deliver(adapter, "oc_chat_id", "Hello!")

    ``kind`` 决定形态（推荐每次显式声明）::

        await engine.deliver(adapter, chat, text, kind=KIND_FRAMEWORK_EVENT)
    """

    def __init__(
        self,
        max_len: int = MAX_MSG_LEN,
        max_retries: int = 3,
        audit_fn: Optional[Callable[[str, str, str], None]] = None,
    ):
        self.max_len = max_len
        self.max_retries = max_retries
        #: 可选审计落点 ``audit_fn(kind, target, content)`` —— 由调用方注入
        #: （网关侧注入懒建 sink；不注入则只落 logger）。审计失败**绝不影响投递**。
        self.audit_fn = audit_fn

    async def deliver(
        self,
        adapter: PlatformAdapter,
        target: str,
        content: str,
        msg_type: "Optional[str]" = None,
        *,
        kind: str = KIND_RESPONSE,
        sender: "Optional[str]" = None,
    ) -> list[SendResult]:
        """Deliver a message to *target* via *adapter*.

        Splits long messages into segments and sends each with retry.

        Args:
            adapter: The platform adapter to use.
            target: Chat or user identifier.
            content: Message text.
            kind: 消息分层 —— ``framework_event`` / ``tool_progress`` / ``response``。
                **形态由 kind 决定**（调用方不自己选 msg_type）：
                框架事件 ⇒ post+md ｜ 工具进度 ⇒ text ｜ 回复 ⇒ 按内容自动。
            msg_type: 旧参数，**仅兼容**（显式给出时优先 —— 供审批卡等
                非三类形态使用）；新调用方一律用 ``kind``。
            sender: **出站身份**（``{本体名}·{N}号``）—— ``None``（默认）⇒ 取
                当前身份寄存器（唤醒段内的出站消息）；传字符串 ⇒ 用这一条
                （唤醒段**之后**才投的那条，如牧笛回包；``""`` = 本条无身份）。
                详见 :mod:`shepherd.gateway.outbound_identity`。

        Returns:
            A list of ``SendResult``, one per segment sent.
        """
        effective_msg_type = (
            msg_type if msg_type is not None else resolve_msg_type(kind, content)
        )
        # 🔴 出站身份前缀 —— **本投递层是唯一加前缀的地方**（设计
        #    design-host-avatar-identity-v2.0 §「本体无号、分身有号」）。
        #    顺序：① 形态判定**按原始正文**先做完（前缀不参与形态判定 ⇒ 与改动前
        #    逐字一致）；② 前缀后加 ⇒ 审计 / 系统消息登记 / 分段看到的都是
        #    **人类真正收到的那一份**（引用回填才不会指到一份不存在的原文）。
        #    正文本身**逐字不变**：前缀自成一行（见 outbound_identity.stamp）。
        #    ⚠️ ``sender=None`` ⇒ **取当前寄存器**（不是「无身份」）：None 是
        #    「调用方没表态」，而 ``""`` 才是「本条确实无身份（本体）」。
        content = outbound_identity.stamp(
            content,
            outbound_identity.current() if sender is None else sender,
        )
        self._note_kind(kind, effective_msg_type, target, content)

        segments = self._segment(content)
        results: list[SendResult] = []

        for i, segment in enumerate(segments):
            # Add continuation marker for multi-segment messages
            seg_text = segment
            if len(segments) > 1:
                if i > 0:
                    seg_text = f"(续) {segment}"
                if i < len(segments) - 1:
                    seg_text = f"{segment}\n(未完待续...)"

            result = await self._send_with_retry(
                adapter, target, seg_text, effective_msg_type
            )
            results.append(result)

            if not result.success:
                logger.warning(
                    "DeliveryEngine: failed to deliver segment %d/%d: %s",
                    i + 1, len(segments), result.error,
                )

        self._note_system_message(adapter, target, kind, content, results)
        return results

    def _note_system_message(
        self,
        adapter: PlatformAdapter,
        target: str,
        kind: str,
        content: str,
        results: list[SendResult],
    ) -> None:
        """① 系统消息打标：出站成功后登记 ``message_id``（+ chat_id）。

        「网关发给人类的消息」= 经本投递层发出的消息 ⇒ 登记它。人类消息是**入站**，
        不经投递层，天然不会被登记。登记后，入站若 ``parent_id`` 命中这条 ⇒ 说明是
        **人类显式引用系统消息** ⇒ 走带角色标记的引用注入（见卡片 TASK-0020）。

        ② **对外登记归本体**（卡片 TASK-0011）：登记表同时记
        ``owner``（归属 · 路由用 = **本体**）与 ``by``（署名 = ``本体名·N号``）——
        两者**分列**，因为署名拿不到回复、归属才拿得到。

        旁路语义：平台非飞书（无 ``parent_id`` 概念）/ 无 message_id / 写库失败
        ⇒ 什么都**不做**，绝不影响投递主链路。
        """
        try:
            platform = ""
            try:
                platform = adapter.platform_name() or ""
            except Exception:
                platform = ""
            if platform != "feishu":
                return
            ids = [
                r.message_id
                for r in results
                if getattr(r, "success", False) and getattr(r, "message_id", "")
            ]
            if not ids:
                return
            from shepherd.gateway.system_message_log import record_outbound

            # 归属 = 本体（**永远**，见 outbound_identity）｜署名 = {本体名}·N号
            # ⚠️ 两者独立取值：署名取不到（名字解析失败）时归属**照样**登记 ——
            #    「号数查不到」不该让这条消息变成**无主**的。
            # 🔴 **开关（硬约束）**：``flow.avatar.handoff_enabled=false`` ⇒ 归属/署名
            #    两列留空 ⇒ 登记**回到接线前**的形态（关掉新增层 = 与接线前逐字一致）。
            owner = by = ""
            try:
                from shepherd.flow import avatar_handoff as _handoff_mod

                if _handoff_mod.enabled(outbound_identity.owner()):
                    owner, by = outbound_identity.owner(), outbound_identity.by()
            except Exception:  # noqa: BLE001 - 取不到开关按「关」登记，绝不影响投递
                owner = by = ""
            record_outbound(
                target, ids, kind=kind, text=content or "",
                owner=owner, by=by,
            )
        except Exception as exc:  # noqa: BLE001 - 登记是旁路，绝不影响投递
            logger.debug("DeliveryEngine: system-message tagging failed: %s", exc)

    def _note_kind(
        self, kind: str, msg_type: str, target: str, content: str
    ) -> None:
        """``kind`` 落审计/日志（失败静默）· Record the tier decision.

        设计 §四：``kind`` **可审计**（规范靠参数可执行，不靠人记）。
        ``audit_fn`` 由调用方注入（网关侧是懒建审计器）；未注入时只落
        ``logger.info``。任何失败都不得影响投递本身。
        """
        logger.info(
            "DeliveryEngine: kind=%s → msg_type=%s target=%s chars=%d",
            kind, msg_type, target, len(content or ""),
        )
        if self.audit_fn is None:
            return
        try:
            self.audit_fn(kind, target, content or "")
        except Exception as exc:  # noqa: BLE001 - 审计绝不影响投递
            logger.debug("DeliveryEngine: audit hook failed: %s", exc)

    async def _send_with_retry(
        self,
        adapter: PlatformAdapter,
        target: str,
        content: str,
        msg_type: str = "text",
    ) -> SendResult:
        """Send with exponential backoff.

        Retries on network errors (httpx.HTTPError) and general exceptions.
        Does not retry on application-level errors (code != 0).

        Args:
            adapter: The platform adapter.
            target: Recipient identifier.
            content: Message body.
            msg_type: Feishu message type.

        Returns:
            ``SendResult`` indicating success or final failure.
        """
        last_error: Optional[str] = None

        for attempt in range(self.max_retries):
            try:
                result = await adapter.send_message(target, content, msg_type)
                if result.success:
                    return result
                # Application-level error — don't retry
                return result
            except Exception as exc:
                last_error = str(exc)
                if attempt < self.max_retries - 1:
                    delay = 2 ** attempt  # 1s, 2s, 4s
                    logger.debug(
                        "DeliveryEngine: retry %d/%d after %.1fs: %s",
                        attempt + 1, self.max_retries, delay, last_error,
                    )
                    await asyncio.sleep(delay)

        return SendResult(
            success=False,
            error=f"Max retries ({self.max_retries}) exhausted: {last_error}",
        )

    # ── segmentation ─────────────────────────────────

    def _segment(self, content: str) -> list[str]:
        """Split *content* into segments no longer than *max_len*.

        Splits on paragraph boundaries (double newline) when possible,
        falls back to sentence boundaries (period + space), then to
        hard character splits.

        Args:
            content: The full message text.

        Returns:
            A list of segment strings.
        """
        if len(content) <= self.max_len:
            return [content]

        segments: list[str] = []
        remaining = content

        while len(remaining) > self.max_len:
            # Try paragraph boundary
            split_at = self._find_split(remaining, "\n\n")
            if split_at <= 0:
                # Try sentence boundary
                split_at = self._find_split(remaining, ". ")
            if split_at <= 0:
                split_at = self.max_len

            segments.append(remaining[:split_at].rstrip())
            remaining = remaining[split_at:].lstrip()

        if remaining:
            segments.append(remaining)

        return segments

    @staticmethod
    def _find_split(text: str, delimiter: str, max_len: int = MAX_MSG_LEN) -> int:
        """Find the last occurrence of *delimiter* before *max_len*.

        Returns:
            The split position (character index after delimiter), or 0
            if no suitable boundary is found.
        """
        search_region = text[:max_len]
        pos = search_region.rfind(delimiter)
        if pos > max_len // 2:
            return pos + len(delimiter)
        return 0
