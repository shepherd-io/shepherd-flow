"""PlatformAdapter — abstract interface for messaging platforms.

Every platform adapter must implement this contract, enabling the Gateway to
treat Feishu, CLI, Telegram, Discord, etc. uniformly through a single
processing pipeline.

Design: docs/design/gateway.md
Design: docs/design/ack-and-status.md
Design: docs/contracts/adapter-contract.md
"""

from __future__ import annotations

import asyncio
import logging
import threading
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Optional

from ..message_form import CONTENT_PLAIN, as_rich_form

logger = logging.getLogger(__name__)


# ── shared dataclasses ────────────────────────────────


# Processing-outcome constants passed to ``on_processing_complete``.
PROCESSING_SUCCESS = "success"
PROCESSING_FAILURE = "failure"
PROCESSING_CANCELLED = "cancelled"


@dataclass
class InboundMessage:
    """Canonical inbound message — platform-agnostic.

    This is what the Gateway pipeline operates on.  Every adapter must
    translate its platform-specific event payload into this shape.
    """

    platform: str
    """Platform identifier: ``'feishu'``, ``'cli'``, etc."""

    message_id: str
    """Globally unique message ID from the platform."""

    user_id: str
    """统一用户标识：有新身份体系时是 16 位 uid；未识别 / 旧渠道回落渠道键。

    Design: ``docs/design/unified-uid.md`` §三.3（会话、记忆、回执一律写 uid）
    """

    chat_id: str
    """Conversation / chat identifier."""

    chat_type: str
    """``'dm'`` for direct messages, ``'group'`` for group chats."""

    content: str
    """Normalised text content."""

    content_type: str = "text"
    """``'text'`` | ``'image'`` | ``'file'`` | ``'post'``."""

    identity_aliases: list[str] = field(default_factory=list)
    """双读期的**旧键**（如飞书 ``open_id``）—— 只用于读历史会话，绝不写。

    新写入只写 :attr:`user_id`（uid）；``SessionManager.get_or_create`` 拿它做
    「按 uid 查不到 ⇒ 再按旧键查」的兼容读取（设计 ``docs/design/unified-uid.md`` §八）。
    """

    mentions: list[str] = field(default_factory=list)
    """List of user IDs mentioned (``@``-tagged) in the message.
    Only populated for group chats."""

    mention_all: bool = False
    """群聊里是否含 ``@所有人``（飞书 ``@_all``）—— 准入判据要用（广播不是找我）。

    ``False``（默认）与接线前逐字一致；只有飞书适配器在群聊里填。
    Design: ``docs/design/gateway.md``（群聊止血 · @ 门禁）
    """

    mention_user_ids: list[str] = field(default_factory=list)
    """被 @ 的 ``user_id`` 列表（与 :attr:`mentions` 的 ``open_id`` 并列）。

    判「有没有 @ 到本 bot」需要三个维度都试（open_id / user_id / 名字）：
    不同应用对同一个人分配的 ``open_id`` 不同，而 bot 自身身份的权威来源
    （``/bot/v3/info``）给的是 ``open_id``；历史载荷里也可能只有 ``user_id``。
    """

    mention_names: list[str] = field(default_factory=list)
    """被 @ 的显示名（最后一道兜底；同名误判的代价远小于「完全不理人」）。"""

    thread_id: str = ""
    """原生话题句柄（飞书 ``omt_…``；空串 = 不在话题里）。

    🔴 只用**原生** ``thread_id`` 判话题，**不**用 ``root_id`` —— 普通「引用回复」
    也带 ``root_id``，拿它当话题会把每一句引用都误判成新话题。
    """

    topic_id: str = ""
    """会话话题标识（群聊 = 线程根 / 本条 message_id；私聊 = 空串）。

    用途：① 会话隔离（不同话题不得共用同一 session）；② 回复落回原话题。
    私聊恒为空 ⇒ ``SessionManager`` 的行为与接线前逐字一致。
    Design: ``docs/design/gateway.md``（群聊止血 · 话题会话）
    """

    reply_to: Optional[str] = None
    """Message ID this message is replying to, if any."""

    reply_to_text: Optional[str] = None
    """Text content of the message being replied to, if fetched."""

    raw_payload: dict = field(default_factory=dict)
    """The raw, unmodified event payload from the platform."""

    suppress_reply: bool = False
    """``True`` = 这条入站消息**进上下文但不要求回话**（判据 B，别与「进不进上下文」混为
    一谈：进上下文一律要，回不回话按类型另判）。

    目前唯一的生产者是 flute 适配器（``answer`` / ``chat``）：整条消息照样交给智能体
    阅读（``query → answer`` 是一次问答的两半，收方看不到就等于问题没被答），但投递侧
    不得自动把本轮的响应回传给对端（对话已闭合 / 通知不参与状态机）。
    其他平台默认 ``False`` ⟹ 行为与既有实现逐字一致。
    """

    timestamp: float = 0.0
    """Unix timestamp of when the message was received/generated."""

    sender_id: str = ""
    """发言人**平台侧 id**（飞书 = ``open_id``；与 ``human:<open_id>`` 同源）.

    与 :attr:`user_id`（跨应用统一的 uid）并列：uid 回答「是谁」，平台 id 回答
    「哪个应用里的哪个账号」—— 展示名 / 审批留痕 / 工具层的身份注入都用后者。
    共享的群话题会话里，模型只能靠这三个 sender 字段分辨「谁说的」
    （迁移 030 的 ``messages.sender_*``）。
    """

    sender_name: str = ""
    """发言人显示名（平台能给才填；空串 = 只知道 id）."""

    sender_type: str = ""
    """发言人类型（飞书语义：``user`` / ``bot`` / ``app``；空串 = 未知）."""


@dataclass
class PlatformUser:
    """Canonical user representation."""

    user_id: str
    """Stable, platform-scoped user identifier."""

    display_name: str = ""
    """Human-readable display name (may be empty)."""

    platform: str = ""
    """Platform identifier (``'feishu'``, ``'cli'``, etc.)."""

    raw: dict = field(default_factory=dict)
    """Raw platform user payload."""


@dataclass
class SendResult:
    """Result of a ``send_message`` call."""

    success: bool
    message_id: str = ""
    """Platform-assigned message ID on success."""

    error: Optional[str] = None
    """Human-readable error description on failure."""

    raw: dict = field(default_factory=dict)
    """Raw platform response."""


# ── abstract adapter ──────────────────────────────────


class PlatformAdapter(ABC):
    """Uniform contract that every messaging-platform adapter fulfills.

    The Gateway calls these methods in a fixed pipeline:
        ① verify_request  → ② extract_message  → ③ extract_user
        … (agent processing) …
        ④ send_message / send_reaction
    """

    # ── ingress ───────────────────────────────────────

    @abstractmethod
    async def verify_request(self, raw: dict) -> bool:
        """Authenticate and validate an inbound request.

        Args:
            raw: The raw event payload as received from the platform.

        Returns:
            ``True`` if the request is authentic and should be processed.
        """

    @abstractmethod
    async def extract_message(self, raw: dict) -> InboundMessage:
        """Parse the raw platform payload into a canonical message.

        Args:
            raw: The raw event payload from the platform.

        Returns:
            A fully-populated ``InboundMessage``.
        """

    @abstractmethod
    async def extract_user(self, raw: dict) -> PlatformUser:
        """Extract the sender's identity from the raw payload.

        Args:
            raw: The raw event payload from the platform.

        Returns:
            A ``PlatformUser`` with at least ``user_id`` populated.
        """

    # ── egress ────────────────────────────────────────

    @abstractmethod
    async def send_message(
        self, target: str, content: str, msg_type: str = "text"
    ) -> SendResult:
        """Send a message to a chat or user.

        Args:
            target: The platform-specific recipient identifier
                (chat_id, user_id, etc.).
            content: The message body.
            msg_type: ``'text'`` | ``'post'`` | ``'interactive'``.

        Returns:
            A ``SendResult`` indicating success/failure and the
            platform-assigned message ID.
        """

    @abstractmethod
    async def send_reaction(self, message_id: str, emoji: str) -> SendResult:
        """Attach an emoji reaction to a previously-sent message.

        Args:
            message_id: The platform message ID to react to.
            emoji: The emoji character(s) to attach.

        Returns:
            ``SendResult`` with the platform reaction ID in
            ``message_id`` on success. Platforms without reaction
            support return ``SendResult(success=False, ...)``.
        """

    # ── 通道协议入口 · Channel-protocol entries（形态由**平台**决定）──────
    # 用户原则（2026-09-25）：「我们所有的往飞书发的途径，**必须是统一的**……
    # **卡片形式也是飞书适配器这边处理的**，所以**卡片本身应该由飞书适配器这边
    # 来处理**。如果是**其他平台**的话，那它的**形式就不一样**，**不一定是卡片**。」
    #
    # ⇒ 上层（审批层 / 网关核心 / 状态层 / knock 轮询 / 通道协议）只说**意图**
    #   （要富形态 / 要文本），**适配器**决定怎么实现：与 ``delivery_channels``
    #   的 ``DeliveryTransport`` 同一套词汇（``send_rich`` / ``send_text``）。
    #   默认实现是**平台无关**的：富形态回落文本（形态退化，消息绝不丢）。

    async def send_text(
        self, target: str, text: str, *, form: str = CONTENT_PLAIN
    ) -> SendResult:
        """文本形态 · Text form — 内容格式 ``form``（``text`` / ``markdown``）。

        ``form`` 是**内容格式**（平台无关），**不是**平台形态名 ——
        平台自己决定怎么渲染（飞书 ``markdown`` ⇒ ``post`` + ``md``）。
        """
        return await self.send_message(target, text, msg_type=form)

    def send_text_sync(
        self, target: str, text: str, *, form: str = CONTENT_PLAIN
    ) -> "SendResult":
        """文本形态（**同步上下文**，如状态上报）· Sync text form.

        在独立线程里自建事件循环 —— 任何上下文（同步回调 / 异步处理器）都可调用
        （与 :meth:`FeishuAdapter.send_message_sync` 同一实现策略）。

        Returns:
            平台的 ``SendResult``（含 ``message_id``）—— **调用方需要消息句柄时
            据此继续编辑**（工具组「一条消息、内容演进」）。
            拿不到（旧实现无返回值 / 平台不返回 id）⇒ 空 ``SendResult``
            ⇒ 调用方按「无句柄」处理（回落逐条发），**不假装成功**。
        """
        import concurrent.futures

        def _run():
            return asyncio.run(self.send_text(target, text, form=form))

        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            result = pool.submit(_run).result(timeout=15)
        return result if isinstance(result, SendResult) else SendResult(success=bool(result))

    # ── 「回复某条消息」原语（**可选能力**）· Reply primitive（capability-probed）──
    # 与 `edit_message` 同一纪律：基类默认**不支持**，子类覆写即启用。
    # 用途：状态层在**分身唤醒回合**把工具行也投进卡片话题（见
    # `docs/design/ack-and-status.md`、`src/shepherd/gateway/card_topic.py`）。

    async def reply_message(
        self,
        message_id: str,
        content: str,
        msg_type: str = "text",
        *,
        card_template: Optional[dict] = None,
        reply_in_thread: bool = True,
    ) -> SendResult:
        """以「回复某条消息」的形态发送 · Reply in a (thread) form.

        基类默认**不支持**（返回失败）—— 调用方据此**回落普通发送**，绝不丢消息。
        """
        return SendResult(success=False, error="reply not supported")

    def reply_text_sync(
        self,
        message_id: str,
        text: str,
        *,
        form: str = CONTENT_PLAIN,
        reply_in_thread: bool = True,
    ) -> "SendResult":
        """「回复某条消息」的**同步**形态 · Sync reply form.

        与 :meth:`send_text_sync` 同一实现策略（独立线程 + 自建事件循环），
        供**状态上报**这类同步上下文把消息投进话题。
        """
        import concurrent.futures

        def _run():
            return asyncio.run(
                self.reply_message(
                    message_id, text, msg_type=form, reply_in_thread=reply_in_thread
                )
            )

        try:
            with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
                result = pool.submit(_run).result(timeout=15)
        except Exception as exc:  # 平台异常不得拖垮调用方（状态上报是旁路）
            return SendResult(success=False, error=f"reply_text_sync failed: {exc}")
        return result if isinstance(result, SendResult) else SendResult(success=bool(result))

    # ── 消息编辑（**可选能力**）· Message editing（capability-probed）───────
    # 设计 docs/design/ack-and-status.md §2.8.2 ②：「编辑能力属于**平台适配器**」，
    # 沿用 §2.2「方法存在即启用」的既有惯例 —— 基类默认**不支持**（返回 ``False``），
    # 子类覆写 ⇒ 状态层走「一条消息、内容演进」；未覆写 ⇒ 逐条发（形态不退化）。
    # 上层只说意图（改这条消息），**平台怎么改是适配器的事**。

    def edit_message(
        self, message_id: str, content: str, *, msg_type: str = "text"
    ) -> bool:
        """编辑既有消息 · Edit an already-sent message.

        Args:
            message_id: 平台消息句柄（发送时返回的那个）。
            content: 编辑后的**完整**内容（不是增量）。
            msg_type: 内容形态（``text`` / ``markdown`` …），须与平台消息类型匹配。

        Returns:
            ``True`` = 已就地编辑；``False`` = 平台不支持或编辑失败
            ⇒ **调用方须降级**（宁可条数回到逐条，也不静默丢内容）。
        """
        return False

    #: 平台对**单条消息**的编辑次数上限（``0`` = 未知 / 无上限）—— **平台事实**，
    #: 由适配器给出；上层的封组判定据此**主动换组**（设计 §2.8.2 ③ 第 7 类封组
    #: 事件）。放在基类是为了让「能力探测」有统一取法（见
    #: :func:`edit_limit_per_message`），**不是**让上层去猜平台数字。
    edit_max_per_message: int = 0

    async def send_rich(self, target: str, form: Any) -> SendResult:
        """富形态 · Rich form（收的是**意图**，不是平台 payload）。

        「上层只说**要富形态**，平台决定**是不是卡片**」——
        默认实现【平台没有富形态】⇒ 降级为**文本**（正文照发，消息绝不丢；
        与 ``DeliveryTransport.supports_rich=False`` 同一语义）。
        有富形态的平台（如飞书）覆盖本方法。
        """
        intent = as_rich_form(form)
        if intent is None:
            text = form if isinstance(form, str) else str(form)
        else:
            text = "\n".join(part for part in (intent.title, intent.body) if part)
        logger.warning(
            "channel has no rich form ⇒ degraded to text (platform=%s)", self.platform_name()
        )
        return await self.send_text(target, text)

    # ── processing-status hooks（平台能力，默认无表现）──
    # Aligns with Hermes `_run_processing_hook` semantics: the orchestrating
    # Gateway calls these when a message starts / finishes agent processing;
    # each adapter decides its own visible behavior (Typing reaction, etc.).
    # Default no-op so flute/cli and future platforms are unaffected.

    async def on_processing_start(self, inbound: InboundMessage) -> None:
        """消息开始处理 · Message processing started.

        Platform adapters may implement this as a typing indicator, a
        reaction acknowledgement, etc. Failures must stay silent — the
        hook must never disturb the main message flow.
        """

    async def on_processing_complete(
        self, inbound: InboundMessage, outcome: str
    ) -> None:
        """消息处理结束 · Message processing finished.

        Args:
            inbound: The message that was processed.
            outcome: ``PROCESSING_SUCCESS`` | ``PROCESSING_FAILURE`` |
                ``PROCESSING_CANCELLED``.
        """

    # ── metadata ──────────────────────────────────────

    @abstractmethod
    def platform_name(self) -> str:
        """Return the canonical platform identifier.

        Used by the Gateway for routing and logging.
        """

    # ── 生命周期 · Lifecycle（**可选能力**，默认不接管）────────────────────
    # 谁驱动连接循环？**适配器自己**。握手 / 重连退避 / 看门狗 / 断连处置都在
    # 适配器内部，宿主（网关）只做两件事：把 ``run()`` 跑起来、需要停时调
    # ``stop()`` —— **不碰**适配器的任何私有状态（``adapter._running`` 一类）。
    #
    # 与本节其余「可选能力」同一纪律（``docs/contracts/adapter-contract.md`` §十三）：
    # 一律**默认实现**、不往必备集合里加抽象方法 —— 连接不由自己驱动的适配器
    # （飞书 / CLI：连接归各自的宿主）零改动可用，不会被一次打死。
    # 契约全文见 ``docs/contracts/adapter-contract.md``「生命周期契约」一节。

    async def run(self) -> None:
        """跑适配器**自带**的连接循环（默认：本平台没有长连接 ⇒ 立即返回）。

        覆写者须自带重连 / 握手 / 看门狗；``run()`` 返回即视为「连接循环已
        结束」—— 宿主不需要、也不应该知道适配器内部是怎么连的（不读私有成员、
        不替它编排连接前步骤）。被取消（``Task.cancel()``）必须**干净退出**：
        不留悬挂任务、不再重连。

        **默认实现 = 过渡退路**：未覆写本方法的旧子类（连接由各自的宿主驱动 ——
        飞书的长连接在网关持有的 SDK 客户端里、CLI 没有长连接）**零改动可用**。
        它们仍可由网关**原有路径**驱动，本方法默认立即返回、无任何副作用；
        已覆写者（自带循环的平台，如牧笛）才由 ``run_adapter_in_thread`` 接手。
        两种形态**可长期共存**，是否迁移由各平台自定 —— 这正是本能力落在「可选
        钩子」而非「必备方法」的原因（见 ``docs/contracts/adapter-contract.md``
        §4.2 / §十三）。
        """

    async def stop(self) -> None:
        """请求停止 :meth:`run`（默认：无长连接可停 ⇒ 空操作）。

        契约：宿主**只**通过本方法表达停止意图，**不得**直接写适配器状态
        （``adapter._running = False`` 这类）。停止是**请求** —— 适配器在下一个
        检查点退出，``run()`` 返回即停止完成。

        **默认实现 = 过渡退路**：未覆写本方法的旧子类零影响 —— 宿主若仍走原有
        停机路径（进程退出 / 自行关闭连接），本方法默认空操作、可重复调用、
        不抛异常，也不会干扰既有停机流程。
        """

    def stats(self) -> dict:
        """适配器运行状态快照（状态页 / 看门狗可读）· Adapter runtime stats.

        默认只报「平台 + 未运行」；有连接循环的适配器覆写为真实字段。
        返回值必须是 **JSON 可序列化**的值（不得塞集合 / 对象 / 连接句柄）。
        """
        return {"platform": self.platform_name(), "running": False, "connected": False}


def run_adapter_in_thread(
    adapter: PlatformAdapter, *, name: Optional[str] = None
) -> threading.Thread:
    """在独立守护线程里跑适配器自带的连接循环 · Drive an adapter's own loop.

    宿主（网关）**只需要这一句**：给 ``run()`` 一个线程与它自己的事件循环
    （``asyncio.run(adapter.run())``）。适配器内部怎么连、怎么重连、什么时候停，
    宿主一概不参与 —— 这正是「生命周期驱动权归插件」的落地形态
    （契约见 ``docs/contracts/adapter-contract.md``）。

    线程语义（与网关既有的牧笛接线**逐字一致**）：daemon（进程退出即回收）、
    线程名由调用方给（缺省 ``<platform>-poll``），启动即返回。

    Returns:
        已启动的守护线程。宿主可留引用做排查；**不得**用它去驱动适配器内部
        （那正是本契约要消掉的耦合）。
    """

    def _runner() -> None:
        asyncio.run(adapter.run())

    thread = threading.Thread(
        target=_runner, daemon=True, name=name or f"{adapter.platform_name()}-poll"
    )
    thread.start()
    return thread


# ── 能力探测 · Capability probes（纯函数，便于单测）─────────────────────
# 「方法存在即启用」：上层**不假设**平台有什么能力，探测不到就回落旧路径
# （与 ``delivery._thread_capable`` / ``DeliveryTransport.supports_rich`` 同一纪律）。

def has_edit_capability(adapter: Any) -> bool:
    """平台适配器**是否有就地编辑消息的能力** · Can this adapter edit messages?

    判据（设计 docs/design/ack-and-status.md §2.8.2 ②）：
    ``type(adapter).edit_message`` **不是**基类实现 ⇒ 子类覆写过 ⇒ 有编辑能力。

    保守项：取不到该属性（测试替身 / 非标准适配器）⇒ 一律按**不支持**处理
    ⇒ 走逐条发（内容绝不丢；对比「误判为支持」会造成编辑静默失败）。
    """
    fn = getattr(type(adapter), "edit_message", None)
    if fn is None:
        return False
    return fn is not PlatformAdapter.edit_message


def edit_limit_per_message(adapter: Any) -> int:
    """平台**单条消息**的编辑次数上限 · Per-message edit cap（``0`` = 未知/无上限）.

    判据：适配器类属性 ``edit_max_per_message``（平台事实，由适配器给出）。
    取不到 / 非正整数 ⇒ ``0``（未知）⇒ 上层**不做**上限封组（照旧靠编辑失败降级）。

    为什么上限要落在「能力探测」里：达到上限后该消息**永久不可编辑**，
    上层必须**在达到前主动换组**（设计 §2.8.2 ③ 第 7 类封组事件），
    但**不该**把平台数字写进上层 —— 与 :func:`has_edit_capability` 同一纪律。
    """
    raw = getattr(type(adapter), "edit_max_per_message", 0)
    try:
        limit = int(raw)
    except (TypeError, ValueError):
        return 0
    return limit if limit > 0 else 0
