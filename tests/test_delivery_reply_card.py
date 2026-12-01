"""终态卡片的话题回复 · Terminal card reply routing.

生命周期卡（resolved / done）必须和审批卡一样落进话题；这条用例只盯通道层：
``ChannelDelivery`` 收到 ``form`` + ``reply_to`` 时，必须走 ``send_rich_reply``，
而不是普通发送。交付层的目标匹配（只对锚点所属会话回复）由
``flow.delivery.deliver`` 负责，另有测试覆盖。
"""

from __future__ import annotations

import asyncio

from shepherd.gateway.delivery_channels import ChannelDelivery
from shepherd.message_form import RichForm


class _ReplyTransport:
    platform = "feishu"
    supports_rich = True

    def __init__(self) -> None:
        self.replies: list[tuple[str, str, str]] = []
        self.plain: list[tuple[str, object]] = []

    async def send_rich_reply(self, ident, form, reply_to):  # noqa: ANN001
        self.replies.append((ident, reply_to, form.title))
        return {"data": {"message_id": "om_reply"}}

    async def send_rich(self, ident, form):  # noqa: ANN001
        self.plain.append((ident, form))
        return {"data": {"message_id": "om_plain"}}

    async def send_text(self, ident, text):  # noqa: ANN001
        raise AssertionError("rich path must not fall back to text")


def test_channel_delivery_uses_form_and_reply_anchor():
    transport = _ReplyTransport()
    hub = ChannelDelivery(transport_factory=lambda _target: transport)
    form = RichForm(title="✅ 执行完成 · 等待确认", body="`story-x` 测试")

    result = asyncio.run(
        hub.deliver(
            "feishu:oc_chat",
            title="ignored",
            markdown="ignored",
            form=form,
            reply_to="om_anchor",
        )
    )

    assert result.ok and result.form == "card"
    assert transport.plain == []
    assert transport.replies == [("oc_chat", "om_anchor", "✅ 执行完成 · 等待确认")]
