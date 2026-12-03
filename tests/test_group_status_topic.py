"""群聊状态行：策略门禁 + 话题锚点（P0 回归）.

2026-11-30 群聊实测问题：最终结论进了话题，工具组消息却落在群主线。
根因不是投递层，而是状态层的独立出站路径：

- ``FeishuStatusReporter.emit('tool')`` 只读 ``show_tools``，不读
  ``chat_policy.group.show_tool_progress``；
- ``_send_line()`` 只读 ``card_topic``，不读 ``group_topic``。

本文件锁住两条行为：
1. 群聊策略关 ⇒ 状态层一条工具行都不发（即使 ``show_tools=True``）；
2. 群聊策略开 + 有话题锚点 ⇒ 工具行走 ``reply_text_sync(anchor)``，不落主线。
"""

from __future__ import annotations

import threading

import pytest

from shepherd.gateway import card_topic, chat_policy, group_topic
from shepherd.gateway.adapter_base import SendResult
from shepherd.gateway.status import FeishuStatusReporter

CHAT = "oc_group_demo"
TOPIC = "om_topic_root"


@pytest.fixture(autouse=True)
def _pin_txt_tool_display(monkeypatch):
    """断言 txt 路径的逐条消息；默认已改为 cot（2026-12），必须显式钉住。"""
    import shepherd.gateway.feishu_cot as fc

    monkeypatch.setattr(fc, "mode", lambda *a, **k: "txt")


class _RecordingAdapter:
    """记录「主线发送」与「话题回复」两条路径。"""

    edit_max_per_message = 20

    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []
        self.replies: list[tuple[str, str, bool]] = []

    def send_text_sync(self, target: str, text: str, **kwargs) -> SendResult:
        self.sent.append((target, text))
        return SendResult(success=True, message_id=f"om_plain_{len(self.sent)}")

    def reply_text_sync(
        self, message_id: str, text: str, *, reply_in_thread: bool = True, **kwargs
    ) -> SendResult:
        self.replies.append((message_id, text, reply_in_thread))
        return SendResult(success=True, message_id=f"om_thread_{len(self.replies)}")

    def edit_message(self, message_id: str, text: str, *, msg_type: str = "text") -> bool:
        return True


@pytest.fixture(autouse=True)
def _isolated_policy() -> None:
    """每个用例独立：策略 / 群登记 / 两个锚点都从零开始。"""

    chat_policy.reset()
    group_topic.reset()
    card_topic.clear()
    yield
    chat_policy.reset()
    group_topic.reset()
    card_topic.clear()


def _reporter(adapter: _RecordingAdapter) -> FeishuStatusReporter:
    return FeishuStatusReporter("zh", adapter=adapter, chat_id=CHAT)


def test_group_tool_progress_silent_even_when_show_tools_true() -> None:
    """群策略关 ⇒ 状态层不得发工具行（show_tools 默认 True 也不行）。"""

    chat_policy.configure({"group": {"show_tool_progress": False}})
    group_topic.note_group_chat(CHAT)
    adapter = _RecordingAdapter()
    reporter = _reporter(adapter)
    assert reporter.show_tools is True

    with group_topic.anchor(TOPIC):
        reporter.tool_called("terminal", {"cmd": "ls"})
        reporter.flush_tool_group()

    assert adapter.sent == [], "群聊策略关，不得落群主线"
    assert adapter.replies == [], "群聊策略关，也不得开工具组话题消息"


def test_group_tool_progress_goes_to_group_topic_when_enabled() -> None:
    """群策略开 + 群话题锚点 ⇒ 工具行走话题回复，不落主线。"""

    chat_policy.configure({"group": {"show_tool_progress": True}})
    group_topic.note_group_chat(CHAT)
    adapter = _RecordingAdapter()
    reporter = _reporter(adapter)

    with group_topic.anchor(TOPIC):
        reporter.tool_called("terminal", {"cmd": "ls"})
        reporter.flush_tool_group()

    assert adapter.sent == [], "有话题锚点就不该同时发主线"
    assert len(adapter.replies) == 1
    assert adapter.replies[0][0] == TOPIC
    assert adapter.replies[0][2] is True


def test_group_tool_progress_uses_topic_not_card_topic() -> None:
    """只有群锚点、没有卡片锚点 ⇒ 仍应进群话题（P0 的核心漏点）。"""

    chat_policy.configure({"group": {"show_tool_progress": True}})
    group_topic.note_group_chat(CHAT)
    adapter = _RecordingAdapter()
    reporter = _reporter(adapter)

    with group_topic.anchor(TOPIC):
        assert card_topic.current() == ""
        reporter.tool_called("terminal", {"cmd": "pwd"})
        reporter.flush_tool_group()

    assert [r[0] for r in adapter.replies] == [TOPIC]
    assert adapter.sent == []


def test_two_concurrent_topics_do_not_share_group_state() -> None:
    """两个话题并发 ⇒ 各自开自己的组消息，不得把 B 的行续写到 A。"""

    chat_policy.configure({"group": {"show_tool_progress": True}})
    group_topic.note_group_chat(CHAT)
    adapter = _RecordingAdapter()
    reporter = _reporter(adapter)
    topic_a, topic_b = "om_topic_a", "om_topic_b"
    barrier = threading.Barrier(2)

    def _run(topic: str, line: str) -> None:
        with group_topic.anchor(topic):
            reporter.set_chat_id(CHAT)
            barrier.wait(timeout=5)
            reporter.tool_called("terminal", {"cmd": line})
            reporter.flush_tool_group()

    threads = [
        threading.Thread(target=_run, args=(topic_a, "cmd-a")),
        threading.Thread(target=_run, args=(topic_b, "cmd-b")),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5)

    assert len(adapter.replies) == 2, "两个话题应各有一个组消息"
    assert {r[0] for r in adapter.replies} == {topic_a, topic_b}
    assert adapter.sent == [], "有话题时不得落主线"


def test_dm_tool_progress_stays_on_mainline() -> None:
    """私聊不受群策略影响：照旧走主线（接线前行为）。"""

    adapter = _RecordingAdapter()
    reporter = FeishuStatusReporter("zh", adapter=adapter, chat_id="ou_dm")

    reporter.tool_called("terminal", {"cmd": "ls"})
    reporter.flush_tool_group()

    assert len(adapter.sent) == 1
    assert adapter.sent[0][0] == "ou_dm"
    assert adapter.replies == []
