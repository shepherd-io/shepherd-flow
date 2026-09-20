"""出站身份标注 · Outbound sender identity —— 系统层固定前缀 ``{本体名}·{N}号``.

问题（用户裁定）· Why:

  分身发的消息与**本体**发的消息，人类**第一时间分辨不出来**。今天唯一的
  「牧羊人…」出现在**模型自己的正文里** ⇒ 会漏、会变、不可靠。

  ⇒ 身份必须由**系统层固定生成**：不依赖模型自觉，不交给翻译层。
     身份是**事实**（这一条是几号在说），不是**文案** ⇒ **不进 ``locales``**。

格式 · Format:

  ``{本体名}·{N}号`` —— 复用 C1 的**唯一命名入口**
  :func:`shepherd.flow.avatar.avatar_name`（``·`` = U+00B7）。
  **本体永远无号**：本体发消息 ⇒ 不加任何前缀（设计
  ``design-host-avatar-identity-v2.0`` §「本体身份与号数」附录 C）。

放在哪 · Placement:

  **正文首行自成一行**，正文原样跟在后面::

      牧羊人·6号
      # 需求单已归档
      - story-a1b2c3d4

  为什么**自成一行**而不是拼在首行：正文是 Markdown（框架事件是 post+md），
  拼在首行会把 ``# 标题`` / ``- 列表`` / ``| 表格`` 挤出行首 ⇒ **块级结构失效**
  （那才是「破坏卡片结构」）。自成一行对**三种 kind**用同一条规则，且
  正文**逐字不变**（只在前面多一行）。

谁来置位 · Who sets it:

  号数的**唯一产生地**是 ``gateway/core.py::_wake_avatar_incarnation``
  （系统调度入站 → :func:`shepherd.flow.avatar_wake.wake`）。因此：

  - **置位**：该函数在真的具现出号数（``WakeResult.incarnated``）时调用
    :func:`set_avatar`。
  - **复位**：每条入站**开始时**复位（:func:`clear`）—— 人类通道 ⇒ 无号，
    系统通道没真的具现（``deferred`` / ``disabled`` / ``refused``）⇒ 也无号；
    **唤醒段结束**（``GatewayCore._deliver_avatar_incarnation``）再复位一次。
  - **唤醒段之后才投的那条**（牧笛回包在 ``gateway.process`` 返回之后才发）：
    身份随成果一起交回（``result["outbound_identity"]``），由调用方**显式**传给
    投递层（``sender=``）—— 不靠「寄存器里还剩着」这种时序侥幸。

为什么是**进程级**寄存器（而不是按会话/目标分派）:

  A1「**单上下文单线程**」是本仓的公理：一个网关进程 = 一个本体，**同时只处理
  一条入站** ⇒ 「当前身份」是进程级事实。⚠️ 也**不能**用 ``threading.local``：
  牧笛腿的 ``_on_flute_message`` 用 ``_run_async`` **另起线程**跑
  ``gateway.process``，线程局部变量在那里必然丢。

失败语义 · Fail-open:

  **展示层绝不因为身份失败而失败**：名/号解析不出来 ⇒ 原样返回正文（只记日志）。
  「查不到」是可发现的缺失，不是静默的错误值。

Design: ``design-host-avatar-identity-v2.0``（本体身份与号数 · 附录 C）
"""

from __future__ import annotations

import logging
import threading
from typing import Any

logger = logging.getLogger(__name__)

#: 「**没传**身份」哨兵 —— 区别于**显式**声明「本条无身份」（本体 / 非具现）。
#: 显式传 ``""`` ⇒ 一定不加前缀；不传（默认）⇒ 取当前寄存器。
USE_CURRENT: Any = object()


def build_identity(agent: str, number: int) -> str:
    """``{本体名}·{N}号`` · Build the identity label.

    本体名经既有 :func:`~shepherd.flow.avatar.display_name` 解析
    （``profile_registry.name`` → 回退 agent id）；命名形态只此一条生成路径
    （:func:`~shepherd.flow.avatar.avatar_name`）。

    Args:
        agent: 本体 agent（profile id，如 ``muyangren``）
        number: 号数 N（≥ 1）；``0`` / 负数 / 非法类型 ⇒ **没有具现** ⇒ 空串

    Returns:
        身份标签；解析不出来 ⇒ ``""``（调用方据此判「加不加前缀」）。

    🔴 **永不抛错**：称呼查不到不该让消息发不出去。
    """
    agent = (agent or "").strip() if isinstance(agent, str) else ""
    if not agent:
        return ""
    if isinstance(number, bool) or not isinstance(number, int):
        return ""
    if number < 1:
        return ""
    try:
        from shepherd.flow import avatar as _avatar

        return _avatar.avatar_name(_avatar.display_name(agent), number)
    except Exception as exc:  # noqa: BLE001 - 展示层不该因称呼失败（失败即不加）
        logger.warning(
            "outbound_identity: cannot build identity for agent=%r number=%r: %s",
            agent, number, exc,
        )
        return ""


# ── 当前身份寄存器 · Current-identity register ────────────────────────
# 只有一个值（A1 单上下文单线程）：要么「某号分身」，要么「本体」（空串）。
_current: str = ""
_lock = threading.Lock()


def set_avatar(agent: str, number: int) -> str:
    """置位「当前出站身份」为 ``{本体名}·{N}号`` · Set the acting incarnation.

    Returns:
        生效的身份标签；构建不出来 ⇒ 空串（同时把寄存器置空 —— **绝不留半成品**）。
    """
    global _current
    identity = build_identity(agent, number)
    with _lock:
        _current = identity
    return identity


def clear() -> None:
    """复位为**本体**（无号）· Reset to the host (no number)."""
    global _current
    with _lock:
        _current = ""


def current() -> str:
    """当前出站身份（空串 = 本体 / 未具现）· Current identity label."""
    with _lock:
        return _current


def stamp(content: str, identity: Any = USE_CURRENT) -> str:
    """给一条出站正文**加身份前缀**（唯一加前缀的地方）· Stamp an outbound body.

    Args:
        content: 原始正文（**逐字保留**）
        identity: ``USE_CURRENT``（默认）⇒ 取当前寄存器；显式字符串 ⇒ 用这一条
            （``""`` = 明确「本条无身份」= 不加前缀）。

    Returns:
        带前缀的正文；无身份 / 正文为空 ⇒ 原样返回。

    幂等：正文开头**已经是**这个身份 ⇒ 不再加（模型模仿导致的双前缀由这里兜底，
    与 ``✅`` 前缀注入同理）。
    """
    if not content:
        return content
    name = current() if identity is USE_CURRENT else (identity or "")
    if not name:
        return content
    if (content or "").lstrip().startswith(name):
        return content
    return f"{name}\n{content}"
