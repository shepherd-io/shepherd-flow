"""AgentRouter — dual-mode message-to-agent routing.

Routes inbound messages to the correct agent profile(s):
- Shared mode: one Gateway serves multiple Profiles
- Standalone mode: one Gateway per Profile, with idempotent dedup

Design: docs/design/gateway.md
Design: docs/design/message-reliability.md
"""

from __future__ import annotations

import logging
import sqlite3
from typing import Optional

from shepherd.gateway.adapter_base import InboundMessage

logger = logging.getLogger(__name__)


class AgentRouter:
    """Dual-mode message router.

    **Shared mode** (``mode='shared'``):
    Routes group-chat messages by @-mentions, DM messages by
    user-to-profile bindings.

    **Standalone mode** (``mode='standalone'``):
    Always routes to the bound profile, with message-level idempotency
    to prevent duplicate processing when multiple standalone Gateways
    receive the same group-chat event.

    Args:
        mode: ``'shared'`` or ``'standalone'``.
        bound_profile: Required for standalone mode — the profile
            this Gateway serves.
        db_path: Path to the SQLite database for idempotency tracking
            and user bindings. Default: ``~/.shepherd/data/memory.db``.
        profile_names: List of known profile names (used to validate
            routing targets).
        default_profile: Fallback profile when no binding matches
            (shared mode only).
    """

    def __init__(
        self,
        mode: str = "shared",
        *,
        bound_profile: Optional[str] = None,
        db_path: str = "~/.shepherd/data/memory.db",
        profile_names: Optional[list[str]] = None,
        default_profile: str = "",
    ):
        import os
        self.mode = mode
        self.bound_profile = bound_profile
        self.db_path = os.path.expanduser(db_path)
        self._profile_names: list[str] = profile_names or []
        self.default_profile = default_profile

        # Ensure idempotency table exists
        self._init_db()

    # ── public API ───────────────────────────────────

    async def route(self, msg: InboundMessage) -> list[str]:
        """Route *msg* to one or more profile names.

        Args:
            msg: The canonical inbound message.

        Returns:
            A list of profile names (may be empty if no route matches).
        """
        if self.mode == "standalone":
            return await self._route_standalone(msg)

        return await self._route_shared(msg)

    def register_profile(self, name: str) -> None:
        """Add a profile name to the known profiles list."""
        if name not in self._profile_names:
            self._profile_names.append(name)

    async def set_binding(self, user_id: str, profile_name: str) -> None:
        """Bind a platform user to an agent profile (shared mode only).

        Args:
            user_id: 统一用户键（新身份体系下是 16 位 uid；旧部署历史行可能是
                ``open_id`` —— 路由侧双读兼容，见 :meth:`_route_shared`）。
            profile_name: Agent profile name.
        """
        import sqlite3
        conn = self._get_conn()
        with conn:
            conn.execute(
                """INSERT OR REPLACE INTO user_bindings
                   (user_id, profile_name) VALUES (?, ?)""",
                (user_id, profile_name),
            )
            conn.commit()

    async def get_binding(self, user_id: str) -> Optional[str]:
        """Look up the profile binding for a user.

        Args:
            user_id: Platform user identifier.

        Returns:
            The bound profile name, or ``None`` if no binding exists.
        """
        conn = self._get_conn()
        with conn:
            row = conn.execute(
                "SELECT profile_name FROM user_bindings WHERE user_id = ?",
                (user_id,),
            ).fetchone()
        return row["profile_name"] if row else None

    # ── routing logic ────────────────────────────────

    async def _route_shared(self, msg: InboundMessage) -> list[str]:
        """Shared-mode routing.

        Group chats: use @-mentions (map mention user_ids to profiles
        via bindings).
        Direct messages: look up the sender's binding.
        """
        # Group chat with @-mentions — route to each mentioned profile
        if msg.chat_type == "group" and msg.mentions:
            profiles: list[str] = []
            for mention_id in msg.mentions:
                binding = await self.get_binding(mention_id)
                if binding and binding in self._profile_names:
                    profiles.append(binding)
            if profiles:
                # Deduplicate while preserving order
                seen: set[str] = set()
                result: list[str] = []
                for p in profiles:
                    if p not in seen:
                        seen.add(p)
                        result.append(p)
                return result

        # DM or group chat without relevant mentions — use user binding
        binding = await self.get_binding(msg.user_id)
        if binding and binding in self._profile_names:
            return [binding]

        # 双读期 · Dual-read window：历史绑定按旧键（飞书 ``open_id``）存 ——
        # 统一身份后 ``msg.user_id`` 是 uid，命中不到就按 ``identity_aliases``
        # 再查一次（**只读**：写路径只写 uid，见 ``docs/design/unified-uid.md`` §八）。
        # 不补这一条会把老部署的 DM 绑定全部静默降级成 default_profile（错路由）。
        for alias in getattr(msg, "identity_aliases", ()) or ():
            if not alias or alias == msg.user_id:
                continue
            binding = await self.get_binding(alias)
            if binding and binding in self._profile_names:
                return [binding]

        # Fallback to default profile
        if self.default_profile:
            return [self.default_profile]

        return []

    async def _route_standalone(self, msg: InboundMessage) -> list[str]:
        """Standalone-mode routing with idempotency.

        Deduplicates messages by ``platform_message_id`` so that
        multiple standalone Gateways receiving the same group-chat
        event only process it once each.

        Returns the bound profile if this is a new message, or an
        empty list if this message was already processed.
        """
        if not self.bound_profile:
            return []

        # Idempotency check: have we seen this platform message?
        dedup_key = msg.message_id
        if self._is_duplicate(dedup_key):
            logger.debug("AgentRouter: duplicate message %s — skipping", dedup_key)
            return []

        # Mark as seen
        self._mark_processed(dedup_key, msg.chat_id)
        return [self.bound_profile]

    # ── idempotency ──────────────────────────────────

    def _is_duplicate(self, platform_message_id: str) -> bool:
        """Check if a platform message has already been processed."""
        conn = self._get_conn()
        with conn:
            row = conn.execute(
                """SELECT COUNT(*) as cnt FROM idempotency_keys
                   WHERE platform_message_id = ?""",
                (platform_message_id,),
            ).fetchone()
        return row["cnt"] > 0

    def _mark_processed(self, platform_message_id: str, chat_id: str) -> None:
        """Record that a platform message has been processed."""
        conn = self._get_conn()
        with conn:
            conn.execute(
                """INSERT INTO idempotency_keys
                   (platform_message_id, chat_id) VALUES (?, ?)""",
                (platform_message_id, chat_id),
            )
            conn.commit()

    # ── DB helpers ───────────────────────────────────

    def _init_db(self) -> None:
        """Ensure routing and idempotency tables exist."""
        conn = self._get_conn()
        with conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS user_bindings (
                    user_id TEXT PRIMARY KEY,
                    profile_name TEXT NOT NULL
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS idempotency_keys (
                    platform_message_id TEXT PRIMARY KEY,
                    chat_id TEXT NOT NULL,
                    created_at TEXT DEFAULT (datetime('now'))
                )
            """)
            conn.commit()

    def _get_conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn
