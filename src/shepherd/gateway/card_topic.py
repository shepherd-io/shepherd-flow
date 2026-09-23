"""卡片话题锚点 · Card topic anchor —— 本体的回复**挂回原卡片的话题**里。

设计 §L2.9 第 ② 条（用户裁定）:

    本体对**这类消息**（非本体发的卡片）的回复 / 总结 ⇒
    **在该卡片底下「开话题」回复** ⇒ **不污染主线会话** ✅
    人类可**选择是否展开**看（不强制打扰）✅

为什么是**进程级寄存器**（而不是按参数一路透传）· Why a register:

  「本体这一轮是针对哪张卡片在说话」是**这一轮的事实**，不是某个调用点的局部知识。
  回复正文由核心循环产出 —— 它**不该**知道「本轮卡片 id」这种网关侧事实：那会把
  投递形态的判定重新散回调用方，正是 :mod:`shepherd.gateway.delivery` 要收拢的东西。
  与 :mod:`shepherd.gateway.outbound_identity` 的当前身份**同一形态**：
  **网关置位 → 投递层只读**，模型改不了它。

  A1「单上下文单线程」（一个网关进程同时只处理一条入站）是这里成立的前提 ——
  与出站身份寄存器共用同一个前提，不新造假设。

生命周期 · Lifecycle:

    bind(卡片 message_id)  ← 卡片发出后立刻置位（发消息的返回值里就有 id）
      …本体这一轮（回复 / 总结）…
    clear()                ← 这一轮结束**必须**清（否则下一条人类消息的回复
                              会被误挂进上一张卡片的话题 —— 那是反向污染）

失败语义 · Fail-soft:

  锚点为空 ⇒ 投递层**什么都不做** ⇒ 回复照旧落主线（= **接线前逐字一致**）。
  「话题回复失败」也不得丢消息：回落由投递层负责（见 ``delivery._send_with_retry``）。
"""

from __future__ import annotations

import logging
import threading

logger = logging.getLogger(__name__)

#: 空锚点（= 本轮不在任何卡片的话题里）· Empty anchor.
NO_ANCHOR = ""

_anchor: str = ""
_chat: str = ""
_lock = threading.Lock()


def bind(message_id: str, chat_id: str = "") -> str:
    """置位「本轮挂在**这张卡片**的话题下」· Bind the topic root.

    Args:
        message_id: 卡片的 ``message_id``（飞书返回的 ``om_…``）。
            空串 ⇒ **不置位**（不覆盖已有锚点，也不假造一个 id —— 可发现的缺失）。
        chat_id: 卡片所在会话（审计 / 排错用；投递层只用 ``message_id``）。

    Returns:
        生效的锚点（空串 = 没置位）。
    """
    global _anchor, _chat
    value = (message_id or "").strip() if isinstance(message_id, str) else ""
    if not value:
        return current()
    with _lock:
        _anchor = value
        _chat = (chat_id or "").strip() if isinstance(chat_id, str) else ""
    logger.info("card_topic: bound anchor=%s chat=%s", value, _chat or "-")
    return value


def current() -> str:
    """当前话题锚点（空串 = 不在话题里）· Current topic root message id."""
    with _lock:
        return _anchor


def chat_id() -> str:
    """锚点所在会话（空串 = 未置位）· Chat of the current anchor."""
    with _lock:
        return _chat


def bound() -> bool:
    """本轮是否已挂在某张卡片的话题下 · Is a topic root bound?"""
    return bool(current())


def clear() -> None:
    """清空锚点（**这一轮结束时必须调**）· Reset the anchor.

    🔴 不清的后果是**反向污染**：下一条人类消息的回复会被误挂进上一张卡片的话题里
       —— 那是「不污染主线」的对偶错误，同样得防。
    """
    global _anchor, _chat
    with _lock:
        had = bool(_anchor)
        _anchor = NO_ANCHOR
        _chat = ""
    if had:
        logger.info("card_topic: cleared anchor")
