"""A2A 协议闸：**类型对齐状态机** + **只发交付**.

两条都来自 `docs/design/story-authority.md` §九（对话收敛与幂等）：

    🔴 协议类型对齐状态机 ⇒ **禁止「被拒再改道」式重试**（改道重发 = 纯浪费）
       · 类型不符 ⇒ **直接失败 ＋ 明确报错**
    🔴 `deliver` / `answer` = 终态 ⇒ 对方不得再回

改前的两个行为都**违反**上面两条，而且**都是静默的**：

1. 缺 `story_id` ⇒ 悄悄把 `task/feedback/reply/done` 改成 `chat`
   ⇒ 对端状态机收到的是 `chat`，会话**不推进**，两边都看不到任何错误
2. 缺 `conversation_id` ⇒ `deliver` 照样发出去，**由对端状态机拒**
   ⇒ 现象是"发送失败"，根因却在本地少了一个前提

再加上 A2A 铁律「只发最终交付，绝不发中间进度」此前**没有闸门**
（实测：一轮交付之后又给对方补了一条「FYI 补充 · 不用回」）。
"""

from __future__ import annotations

import asyncio
import importlib

import pytest

# ⚠️ 必须走 importlib：`shepherd.tools.__init__` 把 `send_message` 这个名字
# **绑定到了工具注册项**（`from .send_message import send_message`），
# 于是 `shepherd.tools.send_message` 这个**属性**是工具定义而不是模块。
sm = importlib.import_module("shepherd.tools.send_message")

PEER = "shepherd:peer-x"
PEER_DISPLAY = "peer-x"
TARGET = PEER + "?"
CHAT = ""

PROTOCOL_TYPES = ("task", "request", "query", "feedback", "reply", "deliver", "done", "answer")


@pytest.fixture(autouse=True)
def _clean_state():
    """工具侧的三张进程级表逐条用例清干净（不串味）。"""
    sm._pending_story_id.clear()
    sm._conversation_by_target.clear()
    sm._inbound_type_by_sender.clear()
    yield
    sm._pending_story_id.clear()
    sm._conversation_by_target.clear()
    sm._inbound_type_by_sender.clear()


def _run(coro):
    return asyncio.run(coro)


# ══════════════════════════════════════════════════════════════════════
# ① 类型对齐状态机：缺前提 ⇒ 直接失败＋明确报错（不静默改道）
# ══════════════════════════════════════════════════════════════════════


@pytest.mark.parametrize("msg_type", ["task", "feedback", "reply"])
def test_type_requiring_story_fails_loudly_without_story(monkeypatch, msg_type):
    """缺 story_id 的 `task/feedback/reply` ⇒ **报错**，不悄悄改成 chat。

    ⚠️ 机制变更（投递归属 §3.3，设计 `docs/design/flute-adapter.md`）：`done` 是
    **闭合型** ⇒ 在更前面就被本地拒绝（直发资格被**结构性**取消），story 闸对它
    不可达。该类型的新契约由紧邻的
    :func:`test_closure_types_are_refused_before_the_story_and_conversation_guards` 钉住。
    """
    monkeypatch.setattr(sm, "get_origin", lambda: "")

    result = _run(sm._send_flute(PEER, "正文", msg_type, ""))

    assert result.startswith("❌"), result
    assert "story_id" in result
    assert "不作静默改道" in result
    print(f"\n[① {msg_type}] {result}")


def test_conversation_bound_type_fails_loudly_without_conversation(monkeypatch):
    """缺 `conversation_id` 的会话内类型 ⇒ **本地报错**，不发一条注定被拒的消息。

    ⚠️ 机制变更（投递归属 §3.3）：原用 `deliver` 钉这条闸；`deliver` 现在在更前面
    就被当作**闭合型**拒绝（不可直发），会话闸对它不可达。改用语义等价、且仍可
    直发的会话内类型 `reply`（同属 ``_CONVERSATION_REQUIRED_TYPES``）。
    """
    monkeypatch.setattr(sm, "get_origin", lambda: "")

    result = _run(sm._send_flute(PEER, "正文", "reply", "story-1"))

    assert result.startswith("❌"), result
    assert "conversation_id" in result
    print(f"\n[① reply 缺会话] {result}")


@pytest.mark.parametrize("closure_type", ["deliver", "done", "answer"])
def test_closure_types_are_refused_before_the_story_and_conversation_guards(
    monkeypatch, closure_type
):
    """闭合型在**最前面**被拒（投递归属 §3.3）：正确姿势是声明，不是补 story/会话。

    这三条的直发资格已被**结构性**取消 ⇒ 「缺 story_id / conversation_id」对它们
    已是**死路**：把它们钉在 story/会话闸上等于让模型去补一条从结构上走不通的路。
    真源 = ``flute_closure.DIRECT_SEND_TYPES``；闸在归一化之后、任何状态改动之前
    （拒绝时一行状态都不改）。
    """
    monkeypatch.setattr(sm, "get_origin", lambda: "")

    result = _run(sm._send_flute(PEER, "正文", closure_type, ""))

    assert result.startswith("❌"), result
    assert "declare_closure" in result
    print(f"\n[① 闭合型 {closure_type}] {result}")


# ══════════════════════════════════════════════════════════════════════
# ② 只发交付：对端在等协议回复时，中间消息不进对端通道
# ══════════════════════════════════════════════════════════════════════


@pytest.fixture
def peer_awaiting_reply(monkeypatch):
    """本轮会话**来自对端**，且对端刚发来一条欠回话的 `request`。"""
    monkeypatch.setattr(sm, "get_origin", lambda: f"flute:{PEER}")
    sm._inbound_type_by_sender[PEER] = "request"


def test_intermediate_chat_to_awaiting_peer_is_refused(peer_awaiting_reply):
    """对端在等 deliver ⇒ 这条 `chat`（中间进度/FYI）**拒发**（本卡主判据）。"""
    result = _run(sm._send_flute(PEER_DISPLAY, "FYI 补充 · 不用回", "chat", "story-1"))

    assert result.startswith("❌"), result
    assert "只发交付" in result
    print(f"\n[② 中间消息] {result}")


def test_protocol_reply_to_awaiting_peer_is_allowed(peer_awaiting_reply):
    """该回的**协议类型**不受影响（闸只拦中间消息）。"""
    sm._conversation_by_target[PEER] = "conv-1"

    refusal = sm._a2a_intermediate_refusal(PEER_DISPLAY, "deliver")

    assert refusal == "", refusal


def test_peer_not_awaiting_reply_is_unaffected(monkeypatch):
    """对端最近一条入站是 `chat`（不欠回话）⇒ 不拦。"""
    monkeypatch.setattr(sm, "get_origin", lambda: f"flute:{PEER}")
    sm._inbound_type_by_sender[PEER] = "chat"

    assert sm._a2a_intermediate_refusal(PEER_DISPLAY, "chat") == ""


def test_human_session_is_unaffected(monkeypatch):
    """人类会话（来源不是对端）⇒ 一行都不动。"""
    monkeypatch.setattr(sm, "get_origin", lambda: "feishu:oc_human_chat")
    sm._inbound_type_by_sender[PEER] = "request"

    assert sm._a2a_intermediate_refusal(PEER_DISPLAY, "chat") == ""


def test_other_peer_is_unaffected(peer_awaiting_reply):
    """发给**别的**对端 ⇒ 不拦（只拦那个正等回复的对端）。"""
    assert sm._a2a_intermediate_refusal("shepherd:peer-y", "chat") == ""


@pytest.mark.parametrize(
    "target",
    [PEER, PEER_DISPLAY, f"dm:{PEER}", f"flute:{PEER}"],
)
def test_peer_aliases_are_recognized(peer_awaiting_reply, target):
    """`shepherd:peer-x` / `peer-x` / `dm:…` 是**同一个对端**的三种写法。"""
    assert sm._a2a_intermediate_refusal(target, "chat").startswith("❌")
