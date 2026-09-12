"""FluteAdapter — 牧笛平台适配器 · Flute Post Platform Adapter  v3.1

Implements ``PlatformAdapter`` for Flute Post (牧笛):
- WebSocket v3.0 via /ws?token=xxx (receives DM + channel messages)
- HTTP POST for outbound messages (channel + point-to-point)
- Self-message filtering (skip messages sent by this agent)
- Token-based authentication (auto-generate)
- v3.1: Built-in Feishu bridge (fire-and-forget lark-cli)
- v3.0: SSE → WebSocket migration, SSE code removed

Design: docs/contracts/a2a-contract.md
"""

from __future__ import annotations

import asyncio
import json
import os
import time
from typing import Any

import aiohttp

from ..paths import get_flute_db_path

try:
    import websockets as _ws_lib
except ImportError:
    _ws_lib = None

from shepherd.gateway.adapter_base import (
    InboundMessage,
    PlatformAdapter,
    PlatformUser,
    SendResult,
)
from shepherd._feishu_bridge import bridge_to_feishu

# ── A2A v4.1 入站类型口径（接收方）────────────────────────────────
# request = 提出需求（由接收方纳入其调度，不需要 story_id）
# deliver = done 的新名字（迁移期两者等价，走同一处理）
_INBOUND_TYPES = (
    "task", "request", "feedback", "reply", "deliver", "done", "query", "answer", "chat",
)
# 触发智能体的类型（answer/chat 只做记录或静默）
_AGENT_TYPES = ("task", "request", "feedback", "reply", "deliver", "done", "query")
# 携带 story_id 需继承的类型
_STORY_CARRYING_TYPES = ("task", "request", "feedback", "reply", "deliver", "done")
# 闭合类型：清掉本目标的 Story 绑定
_TERMINAL_TYPES = ("deliver", "done")


class FluteAdapter(PlatformAdapter):
    """牧笛平台适配器 · Flute Post adapter. v3.1: WebSocket + built-in Feishu bridge."""

    def __init__(
        self,
        endpoint: str = "http://localhost:8765",
        channels: list[str] | None = None,
        agent_id: str = "shepherd:unknown",
        flute_token: str = "",
    ):
        self.endpoint = endpoint.rstrip("/")
        self.channels = channels or []  # v3.2: Public channels removed (Flute v2.2+), point-to-point only
        self.agent_id = agent_id
        self.flute_token = flute_token
        self._session: aiohttp.ClientSession | None = None
        self._ws_task: asyncio.Task | None = None
        self._running = False
        self._callbacks: list = []  # list[(InboundMessage) -> awaitable]
        # v4.1: Track last inbound A2A type for reply enforcement
        # query → answer, done → chat (no reply), task/feedback/reply → inherited
        self._last_inbound_type: str = "chat"
        # v4.1: Auto-inherit story_id from inbound task/feedback/reply/done
        # Maps sender → story_id so replies automatically carry context
        self._story_id_by_sender: dict[str, str] = {}
        # v4.1: Track conversation_id from inbound → {sender: conversation_id}
        # so replies reuse the same conversation (state machine key in Flute).
        self._conversation_by_target: dict[str, str] = {}
        # v2.1: Track origin from inbound → {sender: origin}
        # so replies auto-transmit the origin (return-to-origin closed loop).
        self._origin_by_sender: dict[str, str] = {}
        # v3.0: WebSocket connection statistics
        self._ws_connect_count = 0
        self._ws_last_connected: float = 0.0

    # ── PlatformAdapter interface ──────────────────────

    async def verify_request(self, raw: dict) -> bool:
        """Flute messages from local server are always trusted."""
        return True

    async def extract_message(self, raw: dict) -> InboundMessage:
        """Parse flute WebSocket JSON into a canonical InboundMessage."""
        msg_id = str(raw.get("id", ""))
        channel_id = raw.get("channel_id", "dm")
        sender = raw.get("sender", "unknown")
        content = raw.get("content", "")
        msg_type = raw.get("msg_type", "text")
        created_at = raw.get("created_at", "")

        ts = time.time()
        if created_at:
            try:
                import datetime
                dt = datetime.datetime.strptime(created_at, "%Y-%m-%d %H:%M:%S")
                ts = dt.timestamp()
            except (ValueError, TypeError):
                pass

        return InboundMessage(
            platform="flute",
            message_id=msg_id,
            user_id=sender,
            chat_id=channel_id,
            chat_type="direct" if raw.get("dm") else "group",
            content=content,
            content_type=msg_type,
            raw_payload=raw,
            timestamp=ts,
        )

    async def extract_user(self, raw: dict) -> PlatformUser:
        """Extract sender identity from flute message."""
        sender = raw.get("sender", "unknown")
        display = raw.get("to", sender)
        return PlatformUser(
            user_id=sender,
            display_name=display,
            platform="flute",
            raw=raw,
        )

    async def send_message(
        self, target: str, content: str, msg_type: str = None
    ) -> SendResult:
        """POST message to flute channel or direct to agent."""
        # v4.1: Inherit last inbound type, with query→answer enforcement
        last = self._last_inbound_type or "chat"
        if last == "query":
            msg_type = "answer"
        elif last in _TERMINAL_TYPES:
            msg_type = "chat"
        elif last == "request":
            # request 的回复只能是 feedback / deliver：框架层自动继承时按「交付」闭合
            # （本管线的响应就是这次需求的产出，含失败）；需要继续澄清的一方由 LLM
            # 显式指定 flute_type=feedback。
            msg_type = "deliver"
        else:
            msg_type = last

        # v4.1: Auto-inherit story_id for task/request/feedback/reply/deliver replies
        story_id = ""
        if msg_type in _STORY_CARRYING_TYPES:
            # Resolve target to agent_id for story_id lookup
            resolved = self._resolve_target_for_story(target)
            story_id = self._story_id_by_sender.get(resolved, "")
            if story_id:
                print(f"[flute] Auto-injected story_id={story_id} for reply to {resolved}", flush=True)

        # Determine if target is a channel or display_name/agent_id
        # Channels: bug-reports, task-queue, general, dm:*, etc.
        # Plain name (no : or /) → display_name → /messages/to
        # agent_id with : (e.g. <platform>:<agent-profile>) → /messages/to
        # dm: prefix → channel endpoint
        if target.startswith("dm:") or target in self.channels:
            url = f"{self.endpoint}/api/v1/channels/{target}/messages"
        elif "/" not in target:
            # display_name or agent_id → point-to-point
            url = f"{self.endpoint}/api/v1/messages/to"

        body = {
            "sender": self.agent_id,
            "content": content,
            "msg_type": msg_type,
        }
        if story_id:
            body["story_id"] = story_id
        # v4.1: conversation_id — reuse inbound conv, generate for new task/query.
        # State machine authority lives in Flute; this just carries the key.
        from shepherd.tools.send_message import _get_or_create_conv_id
        conv_resolved = self._resolve_target_for_story(target)
        conversation_id = _get_or_create_conv_id(conv_resolved, msg_type)
        if conversation_id:
            body["conversation_id"] = conversation_id
        # v2.1: Auto-transmit origin (return-to-origin closed loop).
        # Priority: inbound-recorded origin (透传) → current session origin → self-initiated.
        origin = self._origin_by_sender.get(conv_resolved, "")
        if not origin:
            from shepherd.origin import get_origin
            origin = get_origin()
        if not origin:
            origin = f"flute:{self.agent_id}"
        body["origin"] = origin
        if url.endswith("/to"):
            body["from"] = self.agent_id
            body["to"] = target

        try:
            async with aiohttp.ClientSession() as session:
                async with session.post(url, json=body, timeout=aiohttp.ClientTimeout(total=10)) as resp:
                    if resp.status in (200, 201):
                        result = await resp.json()
                        # v3.1 → v3.2: Bridge outbound to own Feishu (shared module)
                        bridge_to_feishu(body, target, msg_type, direction="outbound")
                        return SendResult(
                            success=True,
                            message_id=str(result.get("id", "")),
                        )
                    else:
                        text = await resp.text()
                        return SendResult(success=False, error=f"HTTP {resp.status}: {text[:200]}")
        except Exception as e:
            return SendResult(success=False, error=str(e))

    async def send_reaction(self, message_id: str, emoji: str) -> SendResult:
        """Flute does not support reactions — no-op."""
        return SendResult(success=False, error="Flute protocol does not support reactions")

    def platform_name(self) -> str:
        return "flute"

    # ── Connection lifecycle ───────────────────────────

    def on_message(self, callback):
        """Register callback for inbound messages."""
        self._callbacks.append(callback)

    async def connect(self) -> None:
        """Start persistent WebSocket connection. Idempotent — survives session TTL.

        v3.0: WebSocket-only transport (SSE removed).
        """
        # Auto-generate token if not configured
        if not self.flute_token:
            token = await self._ensure_token()
            if not token:
                print("[flute] WARNING: Cannot obtain flute_token, connect skipped")
                return
            self.flute_token = token

        # Idempotent: don't create duplicate tasks
        if self._ws_task and not self._ws_task.done():
            print(f"[flute] Already running ({self.agent_id}), reusing")
            return

        self._running = True
        print(f"[flute] Using WebSocket transport (v3.0)")
        self._ws_task = asyncio.create_task(self._ws_loop())
        print(f"[flute] Persistent connected: {self.agent_id} → {self.endpoint}")

    async def disconnect(self) -> None:
        """No-op. Persistent connection survives session TTL.
        
        Flute WS is persistent (like Feishu WebSocket). disconnect() is
        called by the gateway on session expiry — we ignore it.
        """
        print(f"[flute] disconnect() called (session TTL) — WS persistent, ignoring")

    async def _ensure_token(self) -> str | None:
        """Generate a flute_token via Flute API if not already configured."""
        try:
            display = self.agent_id.split(":", 1)[-1] if ":" in self.agent_id else self.agent_id
            url = f"{self.endpoint}/api/v1/tokens/generate"
            async with aiohttp.ClientSession() as s:
                async with s.post(url, json={
                    "agent_id": self.agent_id,
                    "display_name": display,
                }, timeout=aiohttp.ClientTimeout(total=10)) as resp:
                    if resp.status == 200:
                        data = await resp.json()
                        token = data.get("token", "")
                        if token:
                            print(f"[flute] Token auto-generated for {self.agent_id}")
                            return token
        except Exception as e:
            print(f"[flute] Token generation failed: {e}")
        return None

    async def _ws_loop(self) -> None:
        """Persistent WebSocket stream loop with auto-reconnect + jitter.
        
        v3.0: WebSocket-only transport (SSE removed).
        """
        import random

        while self._running:
            try:
                await self._connect_ws()
            except asyncio.CancelledError:
                break
            except BaseException as e:
                print(f"[flute] WS fatal: {type(e).__name__}: {e}, reconnecting...")
            except Exception as e:
                print(f"[flute] WS error: {e}, reconnecting...")

            if self._running:
                delay = 3.0 + random.uniform(0, 2.0)
                print(f"[flute] WS reconnecting in {delay:.1f}s (connection #{self._ws_connect_count})...")
                await asyncio.sleep(delay)

    async def _connect_ws(self) -> None:
        """Connect to WebSocket endpoint and process messages.
        
        Derives WS URL from HTTP endpoint: http://host:8765 → ws://host:8766/ws
        """
        # Derive WS endpoint
        ws_endpoint = self.endpoint.replace("http://", "ws://").replace("https://", "wss://")
        if ":" in ws_endpoint.split("//")[-1].split("/")[0]:
            parts = ws_endpoint.split("//", 1)
            host_part = parts[1].split("/", 1)
            host, port_str = host_part[0].rsplit(":", 1)
            ws_port = int(port_str) + 1
            ws_host = f"{host}:{ws_port}"
            path = "/" + host_part[1] if len(host_part) > 1 else ""
            url = f"{parts[0]}//{ws_host}{path}/ws?token={self.flute_token}"
        else:
            url = f"{ws_endpoint}/ws?token={self.flute_token}"

        async with _ws_lib.connect(
            url,
            ping_interval=20,
            ping_timeout=20,
            close_timeout=5,
        ) as ws:
            self._ws_connect_count += 1
            self._ws_last_connected = time.time()
            print(f"[flute] WS stream established: {self.agent_id} (connection #{self._ws_connect_count})")

            async for raw in ws:
                if not self._running:
                    break
                try:
                    data = json.loads(raw)
                except json.JSONDecodeError:
                    continue

                # Handle "connected" event
                if data.get("event") == "connected":
                    inner = data.get("data", data)
                    print(f"[flute] WS confirmed: {inner.get('display_name', inner.get('agent_id'))}")
                    continue

                # Skip own messages
                sender = data.get("sender", "")
                if sender == self.agent_id:
                    continue

                # v2.0: White-list expanded — all types bridge to Feishu,
                # but only task/query/done/feedback/reply trigger Agent. chat/answer → silent.
                # v4.1（第二批）：入站类型白名单 —— request 提出需求；deliver 是 done
                # 的新名字（迁移期两者等价，同一处理）。未知类型**不再静默丢弃**：
                # 记日志后忽略（P0.5 探测结论：静默丢弃会让发送方看到 201 却无反应）。
                msg_type = data.get("type", data.get("msg_type", "chat"))
                self._last_inbound_type = msg_type

                if msg_type not in _INBOUND_TYPES:
                    print(
                        f"[flute] unknown msg_type ignored: {msg_type!r} from {sender}",
                        flush=True,
                    )
                    continue

                # v4.1: Track story_id from inbound for auto-inheritance
                inbound_story = data.get("story_id", "")
                if inbound_story and msg_type in _STORY_CARRYING_TYPES:
                    self._story_id_by_sender[sender] = inbound_story
                    # Also sync to shared state for _send_flute tool path
                    from shepherd.tools.send_message import _pending_story_id
                    _pending_story_id[sender] = inbound_story
                elif msg_type in _TERMINAL_TYPES:
                    self._story_id_by_sender.pop(sender, None)
                    from shepherd.tools.send_message import _pending_story_id
                    _pending_story_id.pop(sender, None)

                # v4.1: Track conversation_id from inbound (state machine key in Flute).
                # Records the sender's conversation_id so our reply reuses it.
                inbound_conv = data.get("conversation_id", "")
                if inbound_conv:
                    self._conversation_by_target[sender] = inbound_conv
                    from shepherd.tools.send_message import _conversation_by_target
                    _conversation_by_target[sender] = inbound_conv

                # v2.1: Track origin from inbound for auto-transmit (return-to-origin).
                # If the sender's message carries an origin (propagated from upstream),
                # remember it so our reply transmits it back — LLM not involved.
                inbound_origin = data.get("origin", "")
                if inbound_origin:
                    self._origin_by_sender[sender] = inbound_origin

                # v4.1: Track pending query replies for tool-level enforcement
                if msg_type == "query":
                    from shepherd.tools.send_message import _pending_query_reply
                    _pending_query_reply.add(sender)

                # v3.2: Only bridge OUTBOUND (own messages). Inbound messages
                # are the sender's responsibility — their bridge already forwarded.
                # Bridging both sides causes duplicate notifications in Feishu.

                # v4.1: query/answer added — answer doesn't trigger Agent routing
                if msg_type not in _INBOUND_TYPES:
                    continue

                # Only task/request/feedback/reply/deliver/done/query trigger Agent;
                # chat/answer → silent (answer 只做记录)
                if msg_type not in _AGENT_TYPES:
                    continue

                # Dispatch to callbacks
                inbound = await self.extract_message(data)
                for cb in self._callbacks:
                    try:
                        await cb(inbound)
                    except Exception as e:
                        print(f"[flute] Callback error: {e}")

    def _resolve_sender_name(self, sender_id: str) -> str:
        """Resolve sender display name from Flute agents DB.

        Falls back to agent_id suffix if DB query fails.
        """
        try:
            import sqlite3
            db = sqlite3.connect(get_flute_db_path())
            row = db.execute(
                "SELECT display_name FROM flute_agents WHERE agent_id = ?",
                (sender_id,)
            ).fetchone()
            db.close()
            if row and row[0]:
                return row[0]
        except Exception:
            pass
        return sender_id.split(":", 1)[-1]  # fallback: use agent_id suffix

    def _resolve_target_for_story(self, target: str) -> str:
        """Resolve a target to a canonical agent_id for story_id lookup.

        target can be: display_name ("牧羊人"), agent_id ("shepherd:muyangren"),
        or channel_id ("dm:<platform>:<agent-profile>:shepherd:<profile>").
        Returns the agent_id suitable as a key in _story_id_by_sender.
        """
        # DM channel: extract the other agent's id
        if target.startswith("dm:"):
            parts = target.split(":")
            if len(parts) >= 5:
                agent_a = f"{parts[1]}:{parts[2]}"
                agent_b = f"{parts[3]}:{parts[4]}"
                return agent_b if self.agent_id == agent_a else agent_a
        # agent_id format (contains colon)
        if ":" in target and not target.startswith("dm:"):
            return target
        # display_name -> look up in Flute DB
        try:
            import sqlite3
            db = sqlite3.connect(get_flute_db_path())
            row = db.execute(
                "SELECT agent_id FROM flute_agents WHERE display_name = ?",
                (target,)
            ).fetchone()
            db.close()
            if row:
                return row[0]
        except Exception:
            pass
        return target


def create_flute_adapter(
    endpoint: str = "http://localhost:8765",
    channels: list[str] | None = None,
    agent_id: str = "shepherd:unknown",
    flute_token: str = "",
) -> FluteAdapter:
    """Factory function for FluteAdapter (v3.1 WebSocket + Feishu bridge)."""
    return FluteAdapter(
        endpoint=endpoint,
        channels=channels or [],  # v3.2: Public channels removed (Flute v2.2+), point-to-point only
        agent_id=agent_id,
        flute_token=flute_token,
    )
