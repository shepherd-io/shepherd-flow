"""网页通道 · Web (browser) platform channel.

三层：

- :class:`WebBus` —— 按会话分发的线程安全帧总线（HTTP 线程 ↔ asyncio 线程）
- :class:`WebAdapter` —— 实现 ``PlatformAdapter``，把网关的输出变成 SSE 帧
- ``server.create_app`` —— aiohttp 应用：静态页 + SSE + POST /say

本模块**不认识**任何垂类；垂类的面板由 ``/panel/*`` 静态资源提供。
"""

from __future__ import annotations

import asyncio
import queue
import threading
import time
import uuid
from collections import deque
from typing import Any

from shepherd.gateway.adapter_base import (
    InboundMessage,
    PlatformAdapter,
    PlatformUser,
    SendResult,
)
from shepherd.message_form import CONTENT_PLAIN

#: 每个会话保留多少帧用于断线重放。
REPLAY_LIMIT = 200


class _Sub:
    """一个 SSE 订阅者。"""

    __slots__ = ("q", "loop")

    def __init__(self, q: asyncio.Queue, loop: asyncio.AbstractEventLoop) -> None:
        self.q = q
        self.loop = loop


class WebBus:
    """按会话分发的帧总线。

    为什么不用纯 asyncio：状态上报走 ``send_text_sync``（线程），
    而 SSE 写出在事件循环里 —— 必须 ``call_soon_threadsafe`` 跨线程投递。
    """

    def __init__(self, replay: int = REPLAY_LIMIT) -> None:
        self._subs: dict[str, list[_Sub]] = {}
        self._recent: dict[str, deque[dict]] = {}
        self._replay = replay
        self._lock = threading.Lock()

    def subscribe(
        self, session: str, loop: asyncio.AbstractEventLoop
    ) -> tuple[asyncio.Queue, list[dict]]:
        """订阅一个会话；返回队列与历史帧（用于断线重放）。"""
        q: asyncio.Queue = asyncio.Queue()
        with self._lock:
            self._subs.setdefault(session, []).append(_Sub(q, loop))
            history = list(self._recent.get(session, ()))
        return q, history

    def unsubscribe(self, session: str, q: asyncio.Queue) -> None:
        with self._lock:
            subs = self._subs.get(session, [])
            keep = [s for s in subs if s.q is not q]
            if keep:
                self._subs[session] = keep
            else:
                self._subs.pop(session, None)

    def publish(self, session: str, frame: dict) -> None:
        """投递一帧（任意线程可调）。"""
        with self._lock:
            self._recent.setdefault(session, deque(maxlen=self._replay)).append(frame)
            subs = list(self._subs.get(session, ()))
        for sub in subs:
            try:
                sub.loop.call_soon_threadsafe(sub.q.put_nowait, frame)
            except RuntimeError:
                # 事件循环已关闭（进程收尾）——丢弃这一帧，不抛
                continue

    def subscriber_count(self, session: str) -> int:
        with self._lock:
            return len(self._subs.get(session, ()))


class WebAdapter(PlatformAdapter):
    """浏览器通道适配器。

    入站：``raw = {"content": str, "session": str, "tab": str}``
    出站：一律变成 SSE 帧（``message`` / ``typing`` / ``error``）
    """

    def __init__(self, bus: WebBus | None = None) -> None:
        self.bus = bus or WebBus()

    # ── ingress ───────────────────────────────────────

    async def verify_request(self, raw: dict) -> bool:
        """本机通道：HTTP 层负责令牌校验，这里放行。"""
        return bool(str(raw.get("content", "")).strip())

    async def extract_message(self, raw: dict) -> InboundMessage:
        text = str(raw.get("content", ""))
        session = str(raw.get("session") or "default")
        # 双读期：``user_id`` 是内核 uid；旧键（飞书 open_id / 用户名）只随行给
        # 网关读历史会话用，**不写**（文档 docs/design/unified-uid.md §八）。
        aliases = [str(a) for a in (raw.get("identity_aliases") or ()) if a]
        return InboundMessage(
            platform="web",
            message_id=f"web-{uuid.uuid4().hex[:12]}",
            user_id=str(raw.get("user_id") or "local"),
            identity_aliases=aliases,
            chat_id=f"web:{session}",
            chat_type="dm",
            content=text,
            content_type="text",
            timestamp=time.time(),
            raw_payload=raw,
        )

    async def extract_user(self, raw: dict) -> PlatformUser:
        return PlatformUser(
            user_id=str(raw.get("user_id") or "local"),
            display_name=str(raw.get("display_name") or "本机用户"),
            platform="web",
        )

    # ── egress ────────────────────────────────────────

    async def send_message(
        self, target: str, content: str, msg_type: str = "text"
    ) -> SendResult:
        frame = {
            "type": "message",
            "id": f"web-out-{uuid.uuid4().hex[:12]}",
            "tab": _session_of(target),
            "msg_type": msg_type,
            "text": content,
        }
        self.bus.publish(_session_of(target), frame)
        return SendResult(success=True, message_id=frame["id"])

    async def send_text(
        self, target: str, text: str, *, form: str = CONTENT_PLAIN
    ) -> SendResult:
        frame = {
            "type": "message",
            "id": f"web-out-{uuid.uuid4().hex[:12]}",
            "tab": _session_of(target),
            "form": form,
            "text": text,
        }
        self.bus.publish(_session_of(target), frame)
        return SendResult(success=True, message_id=frame["id"])

    def send_text_sync(
        self, target: str, text: str, *, form: str = CONTENT_PLAIN
    ) -> SendResult:
        """同步上下文（状态上报线程）调用 —— 总线本身线程安全。"""
        frame = {
            "type": "message",
            "id": f"web-out-{uuid.uuid4().hex[:12]}",
            "tab": _session_of(target),
            "form": form,
            "text": text,
        }
        self.bus.publish(_session_of(target), frame)
        return SendResult(success=True, message_id=frame["id"])

    async def send_reaction(self, message_id: str, emoji: str) -> SendResult:
        """网页没有 reaction —— 明确不支持，不假装成功。"""
        return SendResult(success=False, error="web 通道没有 reaction")

    # ── 处理中状态（可选钩子）────────────────────────────

    async def on_processing_start(self, msg: InboundMessage) -> None:
        self.bus.publish(
            _session_of(msg.chat_id), {"type": "typing", "state": "start"}
        )

    async def on_processing_complete(self, msg: InboundMessage, outcome: str) -> None:
        self.bus.publish(
            _session_of(msg.chat_id), {"type": "typing", "state": "complete", "outcome": outcome}
        )

    # ── metadata ──────────────────────────────────────

    def platform_name(self) -> str:
        return "web"


def _session_of(target: str) -> str:
    """``web:abc`` 与 ``abc`` 都归到会话 ``abc``。"""
    target = str(target or "default")
    return target[4:] if target.startswith("web:") else target
