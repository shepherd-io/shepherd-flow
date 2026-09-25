"""PlatformAdapter — abstract interface for messaging platforms.

Every platform adapter must implement this contract, enabling the Gateway to
treat Feishu, CLI, Telegram, Discord, etc. uniformly through a single
processing pipeline.

Design: docs/design/gateway.md
Design: docs/design/ack-and-status.md
Design: docs/contracts/adapter-contract.md
"""

from __future__ import annotations

import asyncio
import logging
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Optional

from ..message_form import CONTENT_PLAIN, as_rich_form

logger = logging.getLogger(__name__)


# ── shared dataclasses ────────────────────────────────


# Processing-outcome constants passed to ``on_processing_complete``.
PROCESSING_SUCCESS = "success"
PROCESSING_FAILURE = "failure"
PROCESSING_CANCELLED = "cancelled"


@dataclass
class InboundMessage:
    """Canonical inbound message — platform-agnostic.

    This is what the Gateway pipeline operates on.  Every adapter must
    translate its platform-specific event payload into this shape.
    """

    platform: str
    """Platform identifier: ``'feishu'``, ``'cli'``, etc."""

    message_id: str
    """Globally unique message ID from the platform."""

    user_id: str
    """Unified user identifier (open_id, username, etc.)."""

    chat_id: str
    """Conversation / chat identifier."""

    chat_type: str
    """``'dm'`` for direct messages, ``'group'`` for group chats."""

    content: str
    """Normalised text content."""

    content_type: str = "text"
    """``'text'`` | ``'image'`` | ``'file'`` | ``'post'``."""

    mentions: list[str] = field(default_factory=list)
    """List of user IDs mentioned (``@``-tagged) in the message.
    Only populated for group chats."""

    reply_to: Optional[str] = None
    """Message ID this message is replying to, if any."""

    reply_to_text: Optional[str] = None
    """Text content of the message being replied to, if fetched."""

    raw_payload: dict = field(default_factory=dict)
    """The raw, unmodified event payload from the platform."""

    suppress_reply: bool = False
    """``True`` = 这条入站消息**进上下文但不要求回话**（判据 B，别与「进不进上下文」混为
    一谈：进上下文一律要，回不回话按类型另判）。

    目前唯一的生产者是 flute 适配器（``answer`` / ``chat``）：整条消息照样交给智能体
    阅读（``query → answer`` 是一次问答的两半，收方看不到就等于问题没被答），但投递侧
    不得自动把本轮的响应回传给对端（对话已闭合 / 通知不参与状态机）。
    其他平台默认 ``False`` ⟹ 行为与既有实现逐字一致。
    """

    timestamp: float = 0.0
    """Unix timestamp of when the message was received/generated."""


@dataclass
class PlatformUser:
    """Canonical user representation."""

    user_id: str
    """Stable, platform-scoped user identifier."""

    display_name: str = ""
    """Human-readable display name (may be empty)."""

    platform: str = ""
    """Platform identifier (``'feishu'``, ``'cli'``, etc.)."""

    raw: dict = field(default_factory=dict)
    """Raw platform user payload."""


@dataclass
class SendResult:
    """Result of a ``send_message`` call."""

    success: bool
    message_id: str = ""
    """Platform-assigned message ID on success."""

    error: Optional[str] = None
    """Human-readable error description on failure."""

    raw: dict = field(default_factory=dict)
    """Raw platform response."""


# ── abstract adapter ──────────────────────────────────


class PlatformAdapter(ABC):
    """Uniform contract that every messaging-platform adapter fulfills.

    The Gateway calls these methods in a fixed pipeline:
        ① verify_request  → ② extract_message  → ③ extract_user
        … (agent processing) …
        ④ send_message / send_reaction
    """

    # ── ingress ───────────────────────────────────────

    @abstractmethod
    async def verify_request(self, raw: dict) -> bool:
        """Authenticate and validate an inbound request.

        Args:
            raw: The raw event payload as received from the platform.

        Returns:
            ``True`` if the request is authentic and should be processed.
        """

    @abstractmethod
    async def extract_message(self, raw: dict) -> InboundMessage:
        """Parse the raw platform payload into a canonical message.

        Args:
            raw: The raw event payload from the platform.

        Returns:
            A fully-populated ``InboundMessage``.
        """

    @abstractmethod
    async def extract_user(self, raw: dict) -> PlatformUser:
        """Extract the sender's identity from the raw payload.

        Args:
            raw: The raw event payload from the platform.

        Returns:
            A ``PlatformUser`` with at least ``user_id`` populated.
        """

    # ── egress ────────────────────────────────────────

    @abstractmethod
    async def send_message(
        self, target: str, content: str, msg_type: str = "text"
    ) -> SendResult:
        """Send a message to a chat or user.

        Args:
            target: The platform-specific recipient identifier
                (chat_id, user_id, etc.).
            content: The message body.
            msg_type: ``'text'`` | ``'post'`` | ``'interactive'``.

        Returns:
            A ``SendResult`` indicating success/failure and the
            platform-assigned message ID.
        """

    @abstractmethod
    async def send_reaction(self, message_id: str, emoji: str) -> SendResult:
        """Attach an emoji reaction to a previously-sent message.

        Args:
            message_id: The platform message ID to react to.
            emoji: The emoji character(s) to attach.

        Returns:
            ``SendResult`` with the platform reaction ID in
            ``message_id`` on success. Platforms without reaction
            support return ``SendResult(success=False, ...)``.
        """

    # ── 通道协议入口 · Channel-protocol entries（形态由**平台**决定）──────
    # 用户原则（2026-09-25）：「我们所有的往飞书发的途径，**必须是统一的**……
    # **卡片形式也是飞书适配器这边处理的**，所以**卡片本身应该由飞书适配器这边
    # 来处理**。如果是**其他平台**的话，那它的**形式就不一样**，**不一定是卡片**。」
    #
    # ⇒ 上层（审批层 / 网关核心 / 状态层 / knock 轮询 / 通道协议）只说**意图**
    #   （要富形态 / 要文本），**适配器**决定怎么实现：与 ``delivery_channels``
    #   的 ``DeliveryTransport`` 同一套词汇（``send_rich`` / ``send_text``）。
    #   默认实现是**平台无关**的：富形态回落文本（形态退化，消息绝不丢）。

    async def send_text(
        self, target: str, text: str, *, form: str = CONTENT_PLAIN
    ) -> SendResult:
        """文本形态 · Text form — 内容格式 ``form``（``text`` / ``markdown``）。

        ``form`` 是**内容格式**（平台无关），**不是**平台形态名 ——
        平台自己决定怎么渲染（飞书 ``markdown`` ⇒ ``post`` + ``md``）。
        """
        return await self.send_message(target, text, msg_type=form)

    def send_text_sync(
        self, target: str, text: str, *, form: str = CONTENT_PLAIN
    ) -> None:
        """文本形态（**同步上下文**，如状态上报）· Sync text form.

        在独立线程里自建事件循环 —— 任何上下文（同步回调 / 异步处理器）都可调用
        （与 :meth:`FeishuAdapter.send_message_sync` 同一实现策略）。
        """
        import concurrent.futures

        def _run():
            return asyncio.run(self.send_text(target, text, form=form))

        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            pool.submit(_run).result(timeout=15)

    async def send_rich(self, target: str, form: Any) -> SendResult:
        """富形态 · Rich form（收的是**意图**，不是平台 payload）。

        「上层只说**要富形态**，平台决定**是不是卡片**」——
        默认实现【平台没有富形态】⇒ 降级为**文本**（正文照发，消息绝不丢；
        与 ``DeliveryTransport.supports_rich=False`` 同一语义）。
        有富形态的平台（如飞书）覆盖本方法。
        """
        intent = as_rich_form(form)
        if intent is None:
            text = form if isinstance(form, str) else str(form)
        else:
            text = "\n".join(part for part in (intent.title, intent.body) if part)
        logger.warning(
            "channel has no rich form ⇒ degraded to text (platform=%s)", self.platform_name()
        )
        return await self.send_text(target, text)

    # ── processing-status hooks（平台能力，默认无表现）──
    # Aligns with Hermes `_run_processing_hook` semantics: the orchestrating
    # Gateway calls these when a message starts / finishes agent processing;
    # each adapter decides its own visible behavior (Typing reaction, etc.).
    # Default no-op so flute/cli and future platforms are unaffected.

    async def on_processing_start(self, inbound: InboundMessage) -> None:
        """消息开始处理 · Message processing started.

        Platform adapters may implement this as a typing indicator, a
        reaction acknowledgement, etc. Failures must stay silent — the
        hook must never disturb the main message flow.
        """

    async def on_processing_complete(
        self, inbound: InboundMessage, outcome: str
    ) -> None:
        """消息处理结束 · Message processing finished.

        Args:
            inbound: The message that was processed.
            outcome: ``PROCESSING_SUCCESS`` | ``PROCESSING_FAILURE`` |
                ``PROCESSING_CANCELLED``.
        """

    # ── metadata ──────────────────────────────────────

    @abstractmethod
    def platform_name(self) -> str:
        """Return the canonical platform identifier.

        Used by the Gateway for routing and logging.
        """
