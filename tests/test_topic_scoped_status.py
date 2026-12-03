"""状态行的话题隔离 —— 分身唤醒 ⇒ 过程也进话题；人类对话 ⇒ 逐字不变。

用户裁定 2026-09-27：

    飞书话题**不是**会话切割方案，只是一种**显示模式** ⇒ 与人类的对话保持原样不变。
    但分身开启的消息，本意就是要区隔消息的方案 ⇒ 结论既然塞在话题里，
    它的过程也应该塞在话题里，避免跟人类的会话混在一起。

所以判据是**锚点是否存在**（= 本轮是不是本体在回分身那张卡片），不是消息种类：

- 锚点已置位（分身唤醒）⇒ 工具行投进卡片话题，主线保持安静
- 锚点为空（人类对话）⇒ 逐字走主线，**行为不变**
- 话题回复失败 ⇒ **回落主线**（状态上报失败不得丢内容）
"""

from __future__ import annotations

import pytest

from shepherd.gateway import card_topic
from shepherd.gateway.adapter_base import SendResult
from shepherd.gateway.status import FeishuStatusReporter

CHAT = "oc_test"
TOPIC = "om_card_1"


@pytest.fixture(autouse=True)
def _pin_txt_tool_display(monkeypatch):
    """断言 txt 路径的逐条消息；默认已改为 cot（2026-12），必须显式钉住。"""
    import shepherd.gateway.feishu_cot as fc

    monkeypatch.setattr(fc, "mode", lambda *a, **k: "txt")


class _StubAdapter:
    """记录两条出站路径：普通发送 / 话题回复。"""

    def __init__(self, topic_ok: bool = True):
        self.topic_ok = topic_ok
        self.sent: list[str] = []
        self.replies: list[tuple[str, str]] = []

    def send_text_sync(self, target: str, text: str, **kw) -> SendResult:
        self.sent.append(text)
        return SendResult(success=True, message_id=f"om_plain_{len(self.sent)}")

    def reply_text_sync(self, message_id: str, text: str, **kw) -> SendResult:
        self.replies.append((message_id, text))
        if not self.topic_ok:
            return SendResult(success=False, error="thread unsupported")
        return SendResult(success=True, message_id=f"om_thread_{len(self.replies)}")


@pytest.fixture(autouse=True)
def _clean_anchor():
    """进程级寄存器，逐条用例前后清干净（不串味）。"""
    card_topic.clear()
    yield
    card_topic.clear()


def _reporter(adapter) -> FeishuStatusReporter:
    return FeishuStatusReporter("zh", adapter=adapter, chat_id=CHAT)


def test_tool_line_goes_into_topic_when_anchored():
    """分身唤醒 ⇒ 工具行也进话题（不只结论）—— 本卡主判据。"""
    adapter = _StubAdapter()
    card_topic.bind(TOPIC, CHAT)

    assert _reporter(adapter)._send_line("💻 终端: ls") == "om_thread_1"
    assert adapter.replies == [(TOPIC, "💻 终端: ls")]
    assert adapter.sent == [], "进了话题就**不该**再往主线发一条"


def test_tool_line_stays_in_main_line_without_anchor():
    """人类对话（无锚点）⇒ 逐字走主线，行为不变。"""
    adapter = _StubAdapter()

    assert _reporter(adapter)._send_line("💻 终端: ls") == "om_plain_1"
    assert adapter.replies == []
    assert adapter.sent == ["💻 终端: ls"]


def test_topic_failure_falls_back_to_main_line():
    """话题回复没成 ⇒ 回落主线 —— 状态上报失败**绝不丢内容**。"""
    adapter = _StubAdapter(topic_ok=False)
    card_topic.bind(TOPIC, CHAT)

    assert _reporter(adapter)._send_line("💻 终端: ls") == "om_plain_1"
    assert adapter.replies == [(TOPIC, "💻 终端: ls")], "应**先试**话题"
    assert adapter.sent == ["💻 终端: ls"], "试失败必须回落主线"


def test_adapter_without_reply_primitive_is_unaffected():
    """适配器没有话题回复原语 ⇒ 照旧走主线（不因接线而丢消息）。"""

    class _PlainOnly:
        def __init__(self):
            self.sent: list[str] = []

        def send_text_sync(self, target: str, text: str, **kw) -> SendResult:
            self.sent.append(text)
            return SendResult(success=True, message_id="om_x")

    adapter = _PlainOnly()
    card_topic.bind(TOPIC, CHAT)

    assert _reporter(adapter)._send_line("x") == "om_x"
    assert adapter.sent == ["x"]


def test_tool_group_and_emit_share_the_same_outbound_point():
    """工具组开组 / emit 都经同一出口 ⇒ 锚点在场时**整轮**都进话题。"""
    adapter = _StubAdapter()
    reporter = _reporter(adapter)
    card_topic.bind(TOPIC, CHAT)

    reporter.tool_called("terminal", {"cmd": "ls"})
    reporter.tool_done("terminal", {"cmd": "ls"}, elapsed_ms=12)
    reporter.flush_tool_group()

    assert adapter.replies, "工具行应进话题"
    assert all(mid == TOPIC for mid, _ in adapter.replies)
    assert adapter.sent == []
