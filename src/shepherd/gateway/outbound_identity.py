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

── 归属 ≠ 署名（🔴 docs/design/story-authority.md §八 · 对外登记归本体）· Owner vs byline ──

**两件事必须分开**（用户裁定）::

    归属（owner）  谁能收到回复 / 功劳归谁 / 路由与审计用   ⇒ **永远是本体**（无号）
    署名（by）    人类第一眼看到的「谁在说」               ⇒ ``本体名·N号``（或空）

  合在一起（把 ``本体名·N号`` 当身份用）会出两个错：

    ① **路由错** —— 按「发起者」路由的回复会被投给一个**带号的地址**
       （``牧羊人·6号`` 不是任何 agent_id / chat_id）⇒ 回复**悬空**
       （2026-09-20 事故的根因）
    ② **认知错** —— 人类会把分身读成「一个独立主体」，而现在这一层是**事实**

  ⇒ 所以本模块从「一个字符串」升级为**两个寄存器**：:func:`owner` 与 :func:`by`。
    ``stamp()`` 只用 ``by``（展示）；对外**登记**（``system_message_log`` /
    投递层）用 ``owner``（路由）。两者**不互相推导** —— 绝不从署名里
    ``split("·")`` 反解归属（那正是把两件事重新粘回去）。

失败语义 · Fail-open:

  **展示层绝不因为身份失败而失败**：名/号解析不出来 ⇒ 原样返回正文（只记日志）。
  「查不到」是可发现的缺失，不是静默的错误值。

  ⚠️ 但 **归属（owner）不因署名失败而丢失**：名字查不到 ⇒ ``by=""``（不加前缀、
  可发现的缺失），``owner`` 仍是本体 —— 「号数查不到」不该把消息变成**无主**的。

Design: ``design-host-avatar-identity-v2.0``（本体身份与号数 · 附录 C）
        docs/design/gateway.md §8.1（署名前缀）· docs/design/story-authority.md §八（归属归本体）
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
# **两个**值（A1 单上下文单线程），**归属与署名分离**（见模块注释）：
#   ``_host``    —— **本体** agent id（归属 · 路由用）：进程级事实，网关启动即绑定
#   ``_byline``  —— **署名** ``{本体名}·{N}号``（展示用）：空串 = 本体（无号）
# ➕ 第三个：``_channel`` —— **本条入站来自哪条通道**（``human`` | ``system``）。
#   为什么归属 / 署名叫「谁在说」，通道叫「这是谁开的口」：
#     转让类判定（``flow/story_owner``）要区分「人类显式指定」与「智能体自行决定」，
#     而这件事**只有网关知道**（判据 = 入站是否携带唤醒源载荷，见
#     ``gateway/core._inbound_channel``）—— 模型自述不算。
#     ⇒ 由网关置位、由下游只读；模型改不了它。
_host: str = ""
_byline: str = ""
_channel: str = ""
_lock = threading.Lock()


def bind_channel(channel: str) -> str:
    """置位「本条入站的通道」· Bind the channel of the current inbound.

    Args:
        channel: ``human``（飞书 / CLI / mock —— 人类开口）或
            ``system``（牧笛 —— 智能体调度）。空串 = 未知（保守：不当成人类）。

    Returns:
        生效的通道（空串输入 ⇒ 不覆盖已有绑定）。
    """
    global _channel
    value = (channel or "").strip() if isinstance(channel, str) else ""
    if not value:
        with _lock:
            return _channel
    with _lock:
        _channel = value
        return _channel


def channel() -> str:
    """本条入站的通道（``human`` | ``system`` | 空 = 未知）· Inbound channel."""
    with _lock:
        return _channel


def bind_host(agent: str) -> str:
    """绑定本进程的**本体**（归属 · 路由用）· Bind this process's host agent.

    调用点（都是「这条消息属于哪个本体」已知的地方，不是猜的）：

      - 网关启动：``run_feishu`` 知道自己的 ``PROFILE``
      - 每条入站：``GatewayCore._wake_avatar_incarnation`` 收到 ``profile_id``

    语义：**归属从此确定**（``本体名·N号`` 永远不会成为归属）——
    这正是「对外发起者永远是本体」在代码里的落点。

    Args:
        agent: 本体 agent id（profile id，如 ``muyangren``）；空串 ⇒ 不覆盖已有绑定。

    Returns:
        生效的归属（本体 agent id）；未绑定过且本次为空 ⇒ ``""``。
    """
    global _host
    name = (agent or "").strip() if isinstance(agent, str) else ""
    if not name:
        with _lock:
            return _host
    with _lock:
        _host = name
        return _host


def host() -> str:
    """本进程绑定的**本体** agent id（未绑定 ⇒ ``""``）· Bound host agent id."""
    with _lock:
        return _host


def set_avatar(agent: str, number: int) -> str:
    """置位「当前出站身份」为 ``{本体名}·{N}号`` · Set the acting incarnation.

    同时做两件事（**归属与署名一起更新，但含义各自独立**）：

      - 归属 ``_host`` = ``agent``（**本体**，无号）—— 分身是执行手，归属不变
      - 署名 ``_byline`` = ``本体名·N号``（展示）

    Returns:
        生效的**署名**；构建不出来 ⇒ 空串（同时把署名置空 —— **绝不留半成品**）。
    """
    global _byline
    identity = build_identity(agent, number)
    bind_host(agent)
    with _lock:
        _byline = identity
    return identity


def clear() -> None:
    """复位**署名**为「本体」（无号）· Reset the byline to the host (no number).

    🔴 **只清署名，不清归属**：唤醒段结束 ⇒ 后面的消息不是那个号发的，
       但它们**仍然属于同一个本体**。把归属也清掉 = 「消息无主」= 回复又悬空
       （正是本卡要修的病）。
    """
    global _byline
    with _lock:
        _byline = ""


def current() -> str:
    """当前**署名**（空串 = 本体 / 未具现）· Current byline label.

    ⚠️ 这是**展示**值，不是归属 —— 需要「谁能收到回复」请用 :func:`owner`。
    """
    with _lock:
        return _byline


def by() -> str:
    """当前**署名**（``本体名·N号``；空串 = 本体）· Current byline.

    与 :func:`current` 同一件事的**自解释名字**（新调用方用这个）。
    """
    return current()


def owner() -> str:
    """当前**归属**（永远是本体 agent id）· Routing owner — always the host.

    🔴 **绝不返回带号的署名**：``牧羊人·6号`` 不是任何 agent_id / chat_id，
       拿它当归属 ⇒ 回复投不出去。归属只有一种取值：本体 agent id。

    Returns:
        本体 agent id（未绑定 ⇒ ``""`` —— 可发现的缺失，不编造）。
    """
    with _lock:
        return _host


def identity() -> dict[str, str]:
    """结构化身份 ``{"owner": …, "by": …}`` · Structured identity (两种用途分列)."""
    with _lock:
        return {"owner": _host, "by": _byline}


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
