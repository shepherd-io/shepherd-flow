"""网页通道 · 适配器与帧总线单测。

只测纯逻辑（不起真实 HTTP）；HTTP 端到端由 ``scripts/smoke_web.py`` 覆盖。
"""

from __future__ import annotations

import asyncio

from shepherd.plugins.platforms.web.adapter import WebAdapter, WebBus, _session_of


def _run(coro):
    return asyncio.run(coro)


def test_session_of_strips_prefix():
    assert _session_of("web:abc") == "abc"
    assert _session_of("abc") == "abc"
    assert _session_of("") == "default"


def test_extract_message_maps_to_web_chat():
    adapter = WebAdapter()
    msg = _run(adapter.extract_message({"content": "你好", "session": "s1"}))
    assert msg.platform == "web"
    assert msg.chat_id == "web:s1"
    assert msg.chat_type == "dm"
    assert msg.content == "你好"
    assert msg.content_type == "text"


def test_verify_request_rejects_blank():
    adapter = WebAdapter()
    assert _run(adapter.verify_request({"content": "hi"})) is True
    assert _run(adapter.verify_request({"content": "   "})) is False


def test_send_text_reaches_subscriber():
    bus = WebBus()
    loop = asyncio.new_event_loop()
    try:
        q, history = bus.subscribe("s1", loop)
        assert history == []
        adapter = WebAdapter(bus)
        _run(adapter.send_text("web:s1", "回复正文"))
        frame = loop.run_until_complete(asyncio.wait_for(q.get(), timeout=1))
        assert frame["type"] == "message"
        assert frame["text"] == "回复正文"
    finally:
        loop.close()


def test_replay_history_on_late_subscribe():
    bus = WebBus()
    bus.publish("s2", {"type": "message", "text": "早到的帧"})

    async def _sub():
        loop = asyncio.get_running_loop()
        q, history = bus.subscribe("s2", loop)
        return history

    history = _run(_sub())
    assert len(history) == 1
    assert history[0]["text"] == "早到的帧"


def test_unsubscribe_stops_delivery():
    bus = WebBus()
    loop = asyncio.new_event_loop()
    try:
        q, _ = bus.subscribe("s3", loop)
        bus.unsubscribe("s3", q)
        assert bus.subscriber_count("s3") == 0
        bus.publish("s3", {"type": "message", "text": "不该收到"})
        assert q.empty()
    finally:
        loop.close()


def test_reaction_is_honestly_unsupported():
    adapter = WebAdapter()
    result = _run(adapter.send_reaction("m1", "OK"))
    assert result.success is False
    assert "reaction" in (result.error or "")


def test_processing_hooks_emit_typing():
    bus = WebBus()
    loop = asyncio.new_event_loop()
    try:
        q, _ = bus.subscribe("s4", loop)
        adapter = WebAdapter(bus)
        msg = _run(adapter.extract_message({"content": "x", "session": "s4"}))
        _run(adapter.on_processing_start(msg))
        frame = loop.run_until_complete(asyncio.wait_for(q.get(), timeout=1))
        assert frame == {"type": "typing", "state": "start"}
    finally:
        loop.close()
