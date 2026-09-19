"""PlatformAdapter — abstract interface for messaging platforms.

Every platform adapter must implement this contract, enabling the Gateway to
treat Feishu, CLI, Telegram, Discord, etc. uniformly through a single
processing pipeline.

Design: docs/design/gateway.md
Design: docs/design/ack-and-status.md
Design: docs/contracts/adapter-contract.md
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Optional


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
