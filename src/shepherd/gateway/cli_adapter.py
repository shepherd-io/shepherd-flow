"""CLIAdapter — terminal (CLI) platform adapter.

Implements ``PlatformAdapter`` for stdin/stdout terminal interaction.
No authentication, no networking — the simplest possible adapter.

Design: docs/design/gateway.md
"""

from __future__ import annotations

import os
import time
from typing import Any

from shepherd.gateway.adapter_base import (
    InboundMessage,
    PlatformAdapter,
    PlatformUser,
    SendResult,
)


class CLIAdapter(PlatformAdapter):
    """Terminal-interaction adapter.

    Reads from stdin, writes to stdout.  Perfect for local development
    and testing — no networking, no authentication, no ceremony.

    The adapter is stateless; session management is handled by the
    Gateway's ``SessionManager``.
    """

    def __init__(self):
        pass  # no configuration needed

    # ── ingress ───────────────────────────────────────

    async def verify_request(self, raw: dict) -> bool:
        """Local user — always trusted."""
        return True

    async def extract_message(self, raw: dict) -> InboundMessage:
        """Convert a stdin read into an ``InboundMessage``.

        The ``raw`` dict is expected to contain at least a ``'content'`` key.
        """
        content = raw.get("content", "")
        user_id = os.getenv("USER", "local")
        chat_id = "cli_session"
        session = raw.get("session", "")

        return InboundMessage(
            platform="cli",
            message_id=f"cli-{int(time.time() * 1_000_000)}",
            user_id=user_id,
            chat_id=chat_id if not session else f"{chat_id}:{session}",
            chat_type="dm",
            content=str(content),
            content_type="text",
            timestamp=time.time(),
            raw_payload=raw,
        )

    async def extract_user(self, raw: dict) -> PlatformUser:
        """Return the local OS user as the platform user."""
        return PlatformUser(
            user_id=os.getenv("USER", "local"),
            display_name=os.getenv("USER", "local"),
            platform="cli",
        )

    # ── egress ────────────────────────────────────────

    async def send_message(
        self, target: str, content: str, msg_type: str = "text"
    ) -> SendResult:
        """Print the message to stdout.

        The ``target`` parameter is ignored — all CLI output goes to
        stdout for the current process.
        """
        print(content)
        return SendResult(
            success=True,
            message_id=f"cli-out-{int(time.time() * 1_000_000)}",
        )

    async def send_reaction(self, message_id: str, emoji: str) -> SendResult:
        """No-op — the terminal has no reaction UI."""
        return SendResult(success=False, error="CLI has no reaction UI")

    # ── metadata ──────────────────────────────────────

    def platform_name(self) -> str:
        return "cli"
