"""DeliveryEngine — message delivery with retry and segmentation.

Wraps platform adapters' send_message with exponential backoff retry
and automatic long-message segmentation.

Design: docs/design/gateway.md
"""

from __future__ import annotations

import asyncio
import logging
from typing import Optional

from shepherd.gateway.adapter_base import PlatformAdapter, SendResult

logger = logging.getLogger(__name__)

# Feishu text message practical length limit (characters).
MAX_MSG_LEN = 15000


class DeliveryEngine:
    """Message delivery engine with retry and segmentation.

    Wraps a platform adapter's ``send_message`` with:
    - Exponential backoff on ``RateLimitError`` and ``NetworkError``
    - Automatic segmentation of messages exceeding *max_len*
    - Optional emoji reaction after text delivery

    Usage::

        engine = DeliveryEngine()
        result = await engine.deliver(adapter, "oc_chat_id", "Hello!")
    """

    def __init__(self, max_len: int = MAX_MSG_LEN, max_retries: int = 3):
        self.max_len = max_len
        self.max_retries = max_retries

    async def deliver(
        self,
        adapter: PlatformAdapter,
        target: str,
        content: str,
        msg_type: str = "text",
    ) -> list[SendResult]:
        """Deliver a message to *target* via *adapter*.

        Splits long messages into segments and sends each with retry.

        Args:
            adapter: The platform adapter to use.
            target: Chat or user identifier.
            content: Message text.
            msg_type: ``'text'`` or ``'post'``.

        Returns:
            A list of ``SendResult``, one per segment sent.
        """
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
                adapter, target, seg_text, msg_type
            )
            results.append(result)

            if not result.success:
                logger.warning(
                    "DeliveryEngine: failed to deliver segment %d/%d: %s",
                    i + 1, len(segments), result.error,
                )

        return results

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
