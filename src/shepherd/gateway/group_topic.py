"""群话题锚点与群聊登记 · Group topic anchor + group-chat registry.

设计背景（群聊止血卡）::

    群聊里**只有直接 @ 本 bot** 的消息才进处理（准入判据见
    :mod:`shepherd.gateway.group_admission`）；处理完的回复**一律进话题**，
    且**每个话题是一段独立会话**（``SessionManager`` 的 topic 维度）。

本模块只承载三件**网关侧事实**（模型改不了，也不需要知道）：

① **群聊登记**（有界 LRU）
    ``_deliver_out`` 靠它判断「这条出站发往的是群」⇒ 工具进度等过程信息在群里
    静默（私聊逐字不变）。用**登记表**而不是「从 chat_id 猜」：飞书 chat_id 前缀
    （``oc_`` / ``ou_``）不是稳定契约，猜错一次的代价是过程信息漏进群。

② **话题锚点**（``contextvars.ContextVar``）
    「本轮回复挂回哪条入站消息的话题」是**本轮的事实**。用 ContextVar 而不是
    模块级变量：群聊按话题分 lane 并行处理，两条 lane 各自一份锚点 ——
    模块级变量会让 A 话题的回复挂进 B 话题（跨话题串线）。

③ **话题标识的唯一判据** :func:`topic_id_from_message`
    群聊 = 线程根（有原生 ``thread_id`` 时取 ``root_id``，否则本条 ``message_id``）；
    私聊 = 空串。

    🔴 **只用原生 ``thread_id`` 判「是否在话题里」** —— 绝不把 ``root_id`` 单独
       当话题：普通「引用回复」也带 ``root_id``（= 被引用的那条），拿它当话题会把
       每一句引用回复都误判成一个新话题（一句一个会话，历史全断）。

失败语义（fail-soft）::

    锚点为空 ⇒ 投递层什么都不做 ⇒ 回复照旧落主线（= 接线前逐字一致）。
    「话题回复失败」也不得丢消息：回落由投递层负责（``delivery._send_once``
    的 230071/230072 降级路径）。
"""

from __future__ import annotations

import contextlib
import contextvars
import logging
import threading
from collections import OrderedDict
from typing import Iterator

logger = logging.getLogger(__name__)

#: 群聊登记表容量上限（进程内有界，防长期运行无界增长）
GROUP_CHAT_MAX = 512

#: chat_id → ``None``（只用键；OrderedDict 即 LRU）
_group_chats: "OrderedDict[str, None]" = OrderedDict()
_group_lock = threading.Lock()

#: 本轮话题锚点（空串 = 不在话题里）· Current inbound message id (topic anchor).
_ANCHOR: contextvars.ContextVar[str] = contextvars.ContextVar(
    "group_topic_anchor", default=""
)


# ── ① 群聊登记 · Group-chat registry ─────────────────────────────────


def note_group_chat(chat_id: str) -> None:
    """登记「这是一个群聊会话」（有界 LRU）· Remember a group chat id.

    只在**入站确实是群聊消息**时调用（``on_msg`` / 管线入口各一次即可，幂等）。
    空 ``chat_id`` ⇒ 不登记（不假造）。
    """
    value = (chat_id or "").strip() if isinstance(chat_id, str) else ""
    if not value:
        return
    with _group_lock:
        _group_chats[value] = None
        _group_chats.move_to_end(value)
        while len(_group_chats) > GROUP_CHAT_MAX:
            _group_chats.popitem(last=False)


def is_group_chat(chat_id: str) -> bool:
    """``chat_id`` 是不是已登记的群聊会话 · Is this a known group chat?"""
    value = (chat_id or "").strip() if isinstance(chat_id, str) else ""
    if not value:
        return False
    with _group_lock:
        return value in _group_chats


def known_group_chats() -> list[str]:
    """已登记群聊（测试 / 排错用；顺序 = LRU 旧→新）· Registered group chats."""
    with _group_lock:
        return list(_group_chats)


# ── ② 话题锚点 · Topic anchor ────────────────────────────────────────


def current_anchor() -> str:
    """当前话题锚点（空串 = 不在话题里）· Current topic anchor message id."""
    return _ANCHOR.get("") or ""


@contextlib.contextmanager
def anchor(message_id: str) -> Iterator[str]:
    """把「本轮回复挂回 ``message_id`` 的话题」置位，退出时**一定**复位。

    为什么必须复位：ContextVar 在**同一线程**里跨消息复用 —— 不复位，下一条
    私聊消息的回复会被挂进上一条群消息的话题（跨会话串线，比「不建话题」更糟）。

    Args:
        message_id: 入站消息 id（群话题 = 该消息所在话题的线程根）。空串 ⇒
            显式表达「本轮不进话题」（覆盖线程里可能残留的上一条锚点）。
    """
    value = (message_id or "").strip() if isinstance(message_id, str) else ""
    token = _ANCHOR.set(value)
    try:
        yield value
    finally:
        _ANCHOR.reset(token)


def bind(message_id: str) -> None:
    """置位锚点（**无**自动复位的场景：调用方自己负责 ``clear``）。

    仅供「一次设置、延后清理」的同步上下文使用；正常处理路径请用
    :func:`anchor` 上下文管理器。
    """
    _ANCHOR.set((message_id or "").strip() if isinstance(message_id, str) else "")


def clear() -> None:
    """清空锚点（``bind`` 的对偶）· Reset the anchor."""
    _ANCHOR.set("")


# ── ③ 话题标识 · Topic id ────────────────────────────────────────────


def topic_id_from_message(message: dict, chat_type: str) -> str:
    """一条飞书消息 → 会话话题标识（唯一判据）· Topic id of one inbound message.

    Args:
        message: 事件里的 ``event.message`` 字典（飞书原始载荷）。
        chat_type: ``event.message.chat_type``（``"group"`` / ``"dm"``）。

    Returns:
        群聊：``thread_id`` 存在时取 ``root_id``（= thread 根消息，**同话题稳定**），
        否则取本条 ``message_id``（本条就是新话题的根）；私聊：``""``。

    为什么群聊要用 ``root_id`` 而不是 ``thread_id`` 本身：飞书 ``thread_id`` 是
    ``omt_…`` 形态的话题句柄，而**首次**开话题的那条消息还没有 ``thread_id``
    （那时只能用 ``message_id`` 当根）。同一个话题于是在两轮里拿到两个不同的值
    ⇒ 会话被判成两段。以「线程根消息 id」为准，两种入站拿到的是**同一个值**。

    ``thread_id`` 为空 ⇒ **不看** ``root_id``（引用回复也带 ``root_id``，那会把
    普通引用误判成话题 —— 见模块 docstring ③）。
    """
    if (chat_type or "").strip() != "group":
        return ""
    msg = message if isinstance(message, dict) else {}
    message_id = str(msg.get("message_id") or "").strip()
    thread_id = str(msg.get("thread_id") or "").strip()
    if not thread_id:
        return message_id
    root_id = str(msg.get("root_id") or "").strip()
    return root_id or message_id


# ── 测试 / 排错辅助 · Test helpers ──────────────────────────────────


def reset() -> None:
    """清空登记表与锚点（测试隔离用）· Reset registry + anchor."""
    with _group_lock:
        _group_chats.clear()
    _ANCHOR.set("")


def describe() -> dict:
    """状态快照（JSON 友好，状态页 / 排错可读）· JSON-friendly snapshot."""
    return {
        "group_chats": len(known_group_chats()),
        "anchor": current_anchor(),
    }
