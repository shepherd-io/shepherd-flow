"""审批/富形态卡片的**话题回复**行为 · Rich card topic routing.

P2 验收点：飞书富形态出口（``FeishuAdapter.send_rich``）在有话题锚点时走
``reply_message(..., reply_in_thread=True)``；话题回复失败 ⇒ 回落普通发送，
不丢卡片。
"""

from __future__ import annotations

import pytest

from src.shepherd.gateway.adapter_base import SendResult
from src.shepherd.gateway.feishu_adapter import FeishuAdapter
from src.shepherd.message_form import RichForm


def _adapter() -> FeishuAdapter:
    return FeishuAdapter(app_id="cli_test", app_secret="secret_test")


@pytest.mark.asyncio
async def test_send_rich_replies_into_topic() -> None:
    adapter = _adapter()
    calls: list[tuple] = []

    async def fake_reply(message_id, content, msg_type="text", **kwargs):
        calls.append(("reply", message_id, msg_type, kwargs))
        return SendResult(success=True, message_id="om_new")

    async def fake_send(target, content, msg_type="text", **kwargs):
        calls.append(("send", target, msg_type))
        return SendResult(success=True, message_id="om_main")

    adapter.reply_message = fake_reply  # type: ignore[method-assign]
    adapter.send_message = fake_send  # type: ignore[method-assign]

    result = await adapter.send_rich(
        "oc_group", RichForm(title="审批", body="请确认"), reply_to="om_root"
    )

    assert result.success is True
    assert result.message_id == "om_new"
    assert calls and calls[0][0] == "reply"
    assert calls[0][1] == "om_root"
    assert calls[0][2] == "interactive"
    assert calls[0][3].get("reply_in_thread") is True


@pytest.mark.asyncio
async def test_send_rich_falls_back_to_mainline_when_topic_fails() -> None:
    adapter = _adapter()
    calls: list[tuple] = []

    async def fake_reply(message_id, content, msg_type="text", **kwargs):
        calls.append(("reply", message_id))
        return SendResult(success=False, error="thread_not_found")

    async def fake_send(target, content, msg_type="text", **kwargs):
        calls.append(("send", target))
        return SendResult(success=True, message_id="om_main")

    adapter.reply_message = fake_reply  # type: ignore[method-assign]
    adapter.send_message = fake_send  # type: ignore[method-assign]

    result = await adapter.send_rich(
        "oc_group", RichForm(title="审批", body="请确认"), reply_to="om_root"
    )

    assert result.success is True
    assert result.message_id == "om_main"
    assert calls == [("reply", "om_root"), ("send", "oc_group")]
