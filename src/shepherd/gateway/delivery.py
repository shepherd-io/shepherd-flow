"""DeliveryEngine — message delivery with retry and segmentation.

Wraps platform adapters' send_message with exponential backoff retry
and automatic long-message segmentation.

**消息形态分层**（设计：``design-message-visual-tiers-v1.0`` §二/§三/§四）：
出站消息按 ``kind`` 分三层，**形态由 kind 决定**（调用方不自己选 ``msg_type``）：

- ``framework_event`` —— 系统决策导致的持久对象变更（建/绑/推进/归档 Story…）
  ⇒ ``post`` + ``md``（高辨识）
- ``tool_progress``   —— 运行中的过程信息（📁 项目: / 💻 终端: / ⏳ 处理中…）
  ⇒ ``text``（**不升级**：过程信息做醒目 = 噪音²，反而淹没事件）
- ``response``        —— Agent 回复 ⇒ 按内容自动（``detect_markdown``）

判据：**「它改变了系统的持久状态吗？」** 是 ⇒ 框架事件 ｜ 否 ⇒ 工具进度。
（短暂但重要、且**要求用户回应**的提示 —— 如审批卡/确认反问 —— 按框架事件处理。）

**系统消息打标**（docs/design/gateway.md §8.1 ①）：本投递层是「网关 → 人类」的唯一出口 ⇒
出站成功后把 ``message_id``（+ chat_id）登记进 ``system_message_log``。
飞书回复事件只给 ``parent_id``：登记表是判断「人类引用的那条消息是不是系统消息」的
唯一依据（人类消息是入站，不经本层 ⇒ 天然不会被登记）。

**出站身份前缀**（docs/design/gateway.md §8.1 ①）：本层同时是**唯一**给出站消息加
``{本体名}·{N}号`` 的地方（分身有号、本体无号）—— 见
:mod:`shepherd.gateway.outbound_identity`。加前缀**不改变**正文（自成一行），
也不参与 ``kind`` ⇒ ``msg_type`` 的形态判定。

**非本体消息卡片化**（设计 §L2.9 · P2.6）：``kind`` 之外再加一个**正交**维度
``source``（谁发的 —— **事实**）:

- ``source`` 是**非本体**（分身 / 系统 / 其他智能体）且开关开 ⇒ 形态升为
  **卡片**（``msg_type='card'``，「邮件投递」样式：有来源 / 有标题 / 有边界），
  ⇒ 人类**一眼能分辨这不是本体发的**。
- ``source`` 是**本体**（或未声明且无署名）⇒ **逐字保持现状**（不卡片化）——
  把本体的话也做成卡片，「卡片 = 非本体」这个判据当场失效。
- 判据拿不准 / 开关关 / 拿不到渲染文案 / 适配器不支持卡片 ⇒ **回落**到
  ``kind`` 决定的老形态（「形态问题」绝不等于「消息丢了」）。

**话题回复**（设计 §L2.9 ②）：本体的回复可挂在**某条卡片的话题**下
（``reply_to=``；默认取 :mod:`shepherd.gateway.card_topic` 的当前锚点）
⇒ 不污染主线会话。未声明锚点 / 适配器不支持 / 平台拒绝 ⇒ 回落普通投递。

**卡片发送留痕**（用户裁定 · 「但凡卡片发送也留痕，待排查」）：**本层是卡片的唯一出口**
⇒ 每张卡片出站都打**一行** ``[card] …``（类型 / 卡片 id / 目标 / 话题 / 来源署名 /
正文指纹 / 结果）—— 见 :mod:`shepherd.gateway.card_trace`。**只加日志**
（形态、话题行为、投递路径逐字不变）；失败与回落同样留痕（含原因）；
重试只记最终结果一次（不刷屏）。

**工具调用摘要**（设计 §八 补正 · P2.7）：**进话题的本体回复不得只有最后结论**
⇒ 追加一段由框架从审计链收束出来的「工具调用摘要」
（:mod:`shepherd.gateway.tool_digest`）—— 人类不看过程就无法判断结论的可信度。
仅此一类消息追加（主线消息 / 卡片 / 框架事件 / 工具进度**逐字不变**）；
追加后形态**重新按内容判定**（Markdown 列表不该跟着 ``text`` 发出去）。

Design: docs/design/gateway.md, design-message-visual-tiers-v1.0,
        design-host-avatar-identity-v2.0, 设计 §L2.9（非本体消息卡片化）,
        docs/design/story-authority.md §八（工具调用摘要）
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import re as _re
from typing import Any, Callable, Optional

from shepherd.gateway import card_topic
from shepherd.gateway import card_trace
from shepherd.gateway import group_topic
from shepherd.gateway import issue_display
from shepherd.gateway import non_self_card
from shepherd.gateway import outbound_identity
from shepherd.gateway import tool_digest
from shepherd.gateway.adapter_base import PlatformAdapter, SendResult

logger = logging.getLogger(__name__)

# Feishu text message practical length limit (characters).
MAX_MSG_LEN = 15000

# ── 消息形态分层 · Message visual tiers ────────────────────────────────
#: 框架事件（系统决策产生的持久对象变更）⇒ post + md
KIND_FRAMEWORK_EVENT = "framework_event"
#: 工具进度（运行中的过程信息）⇒ text（保持轻量，不升级形态）
KIND_TOOL_PROGRESS = "tool_progress"
#: Agent 回复 ⇒ 按内容自动（同上，现状已正确，不变）
KIND_RESPONSE = "response"

#: 合法 kind 集合（审计/校验用）· The three declared tiers.
MSG_KINDS = (KIND_FRAMEWORK_EVENT, KIND_TOOL_PROGRESS, KIND_RESPONSE)

#: kind → 固定形态（框架事件 / 工具进度各一种；回复按内容自动 ⇒ 不在表内）
_KIND_FIXED_MSG_TYPE = {
    KIND_FRAMEWORK_EVENT: "markdown",   # Feishu post+md
    KIND_TOOL_PROGRESS: "text",
}

# ── Markdown detection (Hermes-style) ──
# Auto-select msg_type "markdown" (post+md) vs "text" based on content.
# 形态判定属**投递层**职责：从 gateway/core.py 平移至此（正则与行为逐字不变）。

_MD_HINT = _re.compile(
    r"(^#{1,6}\s)|(^\s*[-*]\s)|(^\s*\d+\.\s)|(^\s*---+\s*$)|(```)|(`[^`\n]+`)"
    r"|(\*\*[^*\n].+?\*\*)|(~~[^~\n].+?~~)|(<u>.+?</u>)"
    r"|(\*[^*\n]+\*)|(\[[^\]]+\]\([^)]+\))|(^>\s)"
    # Markdown table: header row + separator row (Feishu post+md supports this as of 2026-06)
    r"|(^\|.*\|\n\|[-|: ]+\|)",
    _re.MULTILINE,
)


def detect_markdown(text: str) -> str:
    """Return ``"markdown"`` if *text* contains Markdown syntax, else ``"text"``.

    Hermes-style: match any of ~15 Markdown patterns — headings, lists,
    code fences, links, bold/italic/strikethrough, blockquotes.
    """
    return "markdown" if _MD_HINT.search(text) else "text"


#: 旧名兼容（原 ``shepherd.gateway.core._detect_markdown`` 的调用方仍可用）
_detect_markdown = detect_markdown


def resolve_msg_type(kind: str, content: str = "") -> str:
    """``kind`` ⇒ 出站形态（**调用方不自己选 msg_type**）· Kind → message type.

    - ``framework_event`` → ``"markdown"``（飞书 post + md）
    - ``tool_progress``   → ``"text"``（灰字轻量，不升级）
    - ``response``        → 按内容自动（:func:`detect_markdown`，现状不变）

    未知 kind 按 ``response`` 处理（并告警），绝不因形态问题丢消息。
    """
    if kind in _KIND_FIXED_MSG_TYPE:
        return _KIND_FIXED_MSG_TYPE[kind]
    if kind != KIND_RESPONSE:
        logger.warning("DeliveryEngine: unknown kind=%r → fallback to response", kind)
    return detect_markdown(content)



# ── 能力探测 · Capability probes ──────────────────────────────────────
# 形态升级（卡片 / 话题回复）都是**可选能力**：适配器有没有、平台收不收，
# 都不能由投递层「假设有」。探测是**纯函数**（便于单测），拿不准 ⇒ 按「不支持」
# ⇒ 走回落链 ⇒ **消息照发**（形态退化，内容不丢）。

def _accepts_param(fn: Any, name: str) -> bool:
    """*fn* 是否接受关键字参数 *name*（含 ``**kwargs``）· Does fn accept the kwarg?

    判不出来（非函数 / 取不到签名）⇒ ``False``（保守：按不支持处理 ⇒ 回落旧路径）。
    """
    if not callable(fn):
        return False
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):  # 内建 / C 扩展 / 签名不可读
        return False
    if name in params:
        return True
    return any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())


#: 飞书「该消息不支持以话题形式回复」的错误码（230071 群不支持 / 230072 已聚合）
_THREAD_UNSUPPORTED_CODES = ("230071", "230072")
_THREAD_UNSUPPORTED_HINT = "reply in thread"


def _thread_capable(adapter: Any) -> bool:
    """适配器**是否支持话题回复**（与 ``_send_once`` 的能力探测同一判据）

    · Does the adapter support threaded replies?

    留痕用（「这条卡片是否带话题锚点出站」）—— 判据与投递路径**同一处**，
    免得日志说的与实际做的不是一回事。纯函数，不产生副作用。
    """
    reply_fn = getattr(adapter, "reply_message", None)
    return callable(reply_fn) and _accepts_param(reply_fn, "reply_in_thread")


def _thread_unsupported(result: SendResult) -> bool:
    """这次失败是不是「平台不支持话题回复」（⇒ 该退一步回引用回复）· Thread rejected?

    只认**明确的**错误码 / 提示：其它失败（网络 / 权限 / 内容非法）**不**降级成
    引用回复 —— 那会把一个真问题伪装成「已经处理了」。
    """
    err = str(getattr(result, "error", "") or "")
    if any(code in err for code in _THREAD_UNSUPPORTED_CODES):
        return True
    return _THREAD_UNSUPPORTED_HINT in err.lower()


class DeliveryEngine:
    """Message delivery engine with retry and segmentation.

    Wraps a platform adapter's ``send_message`` with:
    - Exponential backoff on ``RateLimitError`` and ``NetworkError``
    - Automatic segmentation of messages exceeding *max_len*
    - Optional emoji reaction after text delivery

    Usage::

        engine = DeliveryEngine()
        result = await engine.deliver(adapter, "oc_chat_id", "Hello!")

    ``kind`` 决定形态（推荐每次显式声明）::

        await engine.deliver(adapter, chat, text, kind=KIND_FRAMEWORK_EVENT)
    """

    def __init__(
        self,
        max_len: int = MAX_MSG_LEN,
        max_retries: int = 3,
        audit_fn: Optional[Callable[[str, str, str], None]] = None,
        *,
        agent: str = "",
        translator: Optional[Callable[..., str]] = None,
        on_delivered: Optional[Callable[[str, str], None]] = None,
    ):
        self.max_len = max_len
        self.max_retries = max_retries
        #: 可选审计落点 ``audit_fn(kind, target, content)`` —— 由调用方注入
        #: （网关侧注入懒建 sink；不注入则只落 logger）。审计失败**绝不影响投递**。
        self.audit_fn = audit_fn
        #: 开关灰度用的 profile（空 = 实例层）· Profile for per-agent flags.
        self.agent = (agent or "").strip()
        #: 卡片文案渲染函数（``LocaleManager.t`` 同形）—— **由网关注入**：
        #: 拿不到 ⇒ 不卡片化（回落接线前形态），绝不硬编码文案在代码里。
        self.translator: Optional[Callable[..., str]] = translator
        #: 出站**事实**回传钩子 ``on_delivered(kind, target)`` —— 由调用方注入。
        #: 语义 = 「某条消息已按 ``kind`` 投出」这一**事实**（本层不解释它的用途：
        #: 状态层据此把工具组封组 —— 「聊天里出现了一条独立消息」就是中断事件）。
        #: 钩子异常**一律吞掉**：分组是体验增强，不得成为投递通路的新故障点。
        self.on_delivered: Optional[Callable[[str, str], None]] = on_delivered

    def configure(
        self,
        *,
        agent: Optional[str] = None,
        translator: Optional[Callable[..., str]] = None,
        on_delivered: Optional[Callable[[str, str], None]] = None,
    ) -> None:
        """启动接线：注入 profile 与渲染函数 · Wire profile + translator.

        ``None`` = 「本次不改这一项」；显式传值才覆盖（与 ``sender`` 哨兵同一纪律：
        不靠「传了个空值」表达「没传」）。
        """
        if agent is not None:
            self.agent = (agent or "").strip()
        if translator is not None:
            self.translator = translator
        if on_delivered is not None:
            self.on_delivered = on_delivered

    async def deliver(
        self,
        adapter: PlatformAdapter,
        target: str,
        content: str,
        msg_type: "Optional[str]" = None,
        *,
        kind: str = KIND_RESPONSE,
        sender: "Optional[str]" = None,
        source: "Optional[str]" = None,
        title: str = "",
        reply_to: "Optional[str]" = None,
        card_kind: str = "",
        platform_payload: Optional[dict] = None,
    ) -> list[SendResult]:
        """Deliver a message to *target* via *adapter*.

        Splits long messages into segments and sends each with retry.

        Args:
            adapter: The platform adapter to use.
            target: Chat or user identifier.
            content: Message text.
            kind: 消息分层 —— ``framework_event`` / ``tool_progress`` / ``response``。
                **形态由 kind 决定**（调用方不自己选 msg_type）：
                框架事件 ⇒ post+md ｜ 工具进度 ⇒ text ｜ 回复 ⇒ 按内容自动。
            msg_type: 旧参数，**仅兼容**（显式给出时优先 —— 供审批卡等
                非三类形态使用）；新调用方一律用 ``kind``。显式给出 ⇒
                **跳过卡片化**（调用方已经表了态，本层不覆盖它）。
            sender: **出站身份**（``{本体名}·{N}号``）—— ``None``（默认）⇒ 取
                当前身份寄存器（唤醒段内的出站消息）；传字符串 ⇒ 用这一条
                （唤醒段**之后**才投的那条，如牧笛回包；``""`` = 本条无身份）。
                详见 :mod:`shepherd.gateway.outbound_identity`。
            source: **谁发的**（``self`` / ``avatar`` / ``system`` / ``other_agent``
                —— 见 :mod:`shepherd.gateway.non_self_card`）。``None``（默认）⇒
                按署名推断（有号 = 分身；无号 = 本体）⇒ **本体消息逐字不变**。
                非本体 + 开关开 ⇒ 形态升为卡片。
            title: 卡片标题（「邮件投递」要**有标题**；非卡片形态不使用）
            reply_to: **话题锚点**（卡片 ``message_id``）—— 本条作为该卡片的
                **话题回复**发出（不污染主线会话）。``None``（默认）⇒ 取
                :mod:`shepherd.gateway.card_topic` 的当前锚点（本轮本体在回
                哪张卡片）；``""`` ⇒ 明确「不进话题」。平台不支持 / 发送失败
                ⇒ **回落**普通投递（绝不丢消息）。
            card_kind: **卡片类型的「事实」**（``non_self``（默认）/ ``report`` /
                ``channel`` / ``approval`` …）。调用方知道得更多（如汇报卡片）⇒
                传进来：① 卡片构造器据此选**抬头 / 类型 / 脚注**（kind 专用键优先，
                回落现状 —— 见 :func:`shepherd.gateway.non_self_card.build_card`）；
                ② 留痕首字段就是它（日志里一眼分清「这是哪一类卡片」）。
                它**不是**形态判据（是否升卡片仍由 ``source`` 决定），也**不是**
                模型自报 —— 只从 :data:`card_trace.KIND_*` 取值。
            platform_payload: **平台协议事实**（**可选**，透传）—— 投递归属的**声明
                路径**用它把「类型 / 幂等键 / 会话」交给适配器（本层不解释内容，只透传：
                适配器不支持该参数 ⇒ **不传**，本层行为逐字不变）。给了它 ⇒
                **跳过卡片化**（与显式 ``msg_type`` 同理：调用方已经表过态）。

        Returns:
            A list of ``SendResult``, one per segment sent.
        """
        # ── 过程面出口 · The tool-progress lane（**必须先于任何形态判定**）────────
        # 适配器**声明**了 ``report_tool_progress`` ⇒ 这条通道归它：进度只进事件账本
        # （人看得到、A2A 对端收不到），本层**一条消息都不发** —— 不进
        # ``send_message``、不推 seq、不记投递台账、不封工具组、不碰卡片/话题。
        # 声明即拥有：返回值只影响它自己的成败判断，**不回落**到消息面
        # （回落就等于把过程漏进对话，这正是本卡要修的漏点）。
        # 没声明的适配器 ⇒ 旧行为逐字不变（别的平台不受影响）。
        if kind == KIND_TOOL_PROGRESS and await self._report_tool_progress(
            adapter, target, content
        ):
            return []
        if platform_payload is not None:
            # 声明路径：类型由**声明**决定（投递归属 §3.1：「只读声明，不读入站类型」）
            # ⇒ 本层不做形态判定，也不升级形态（卡片化会覆盖成 `card`，把协议类型吃掉）。
            msg_type = msg_type if msg_type is not None else (
                platform_payload.get("msg_type") or "text"
            )
            kind = KIND_RESPONSE
        # ── 框架事件标识显示（用户裁定 2026-11-30）──────────────────────
        # 最终出站文本去掉「（框架事件）」后缀；`需求 Xx` / `BUG Xx` 本身
        # 就是判别标记。配置了 Issue 详情页模板时，标识渲染为链接。
        # 只改**人类收到的文本**：审计 / 状态层留痕仍是模板原文。
        if kind == KIND_FRAMEWORK_EVENT:
            content = issue_display.format_framework_event(content, agent=self.agent)
        effective_msg_type = (
            msg_type if msg_type is not None else resolve_msg_type(kind, content)
        )
        #: 卡片 / 话题不可用时的**回落形态**（= ``kind`` 决定的那个，**先算好**）：
        #: 形态升级失败时回到它 ⇒ 「接线前长什么样，回落就长什么样」。
        fallback_msg_type = effective_msg_type
        # 🔴 出站身份前缀 —— **本投递层是唯一加前缀的地方**（设计
        #    design-host-avatar-identity-v2.0 §「本体无号、分身有号」）。
        #    顺序：① 形态判定**按原始正文**先做完（前缀不参与形态判定 ⇒ 与改动前
        #    逐字一致）；② 前缀后加 ⇒ 审计 / 系统消息登记 / 分段看到的都是
        #    **人类真正收到的那一份**（引用回填才不会指到一份不存在的原文）。
        #    正文本身**逐字不变**：前缀自成一行（见 outbound_identity.stamp）。
        #    ⚠️ ``sender=None`` ⇒ **取当前寄存器**（不是「无身份」）：None 是
        #    「调用方没表态」，而 ``""`` 才是「本条确实无身份（本体）」。
        byline = outbound_identity.current() if sender is None else (sender or "")
        # ── ① 非本体消息 ⇒ 卡片（形态仍由**本层**决定，调用方只传事实）──
        #    ⚠️ 显式 ``msg_type`` ⇒ 不卡片化（见 docstring）；构造不出来（开关关 /
        #    未知来源 / 拿不到渲染文案）⇒ 回落 kind 形态。
        card_template: "Optional[dict[str, Any]]" = None
        #: 留痕用（**不影响形态**）：被判为**非本体**的来源 + 「本该是卡片却没构造出」
        #: 的原因。空来源 ⇒ 本条**不是**卡片路径 ⇒ 不打留痕（本体消息逐字不变）。
        card_source = ""
        card_skip_reason = ""
        if msg_type is None and non_self_card.enabled(self.agent):
            _source = non_self_card.resolve_source(source, byline=byline)
            if non_self_card.is_non_self(_source):
                card_source = _source
                card_template = non_self_card.build_card(
                    source=_source,
                    byline=byline,
                    title=title,
                    body=content,
                    kind=card_kind,
                    t=self.translator,
                )
                if card_template is not None:
                    effective_msg_type = non_self_card.CARD_MSG_TYPE
                else:
                    # 非本体 ⇒ **本该**是卡片；构造不出来只能回落 ⇒ 留痕时说明原因
                    card_skip_reason = "no_template"
        # ── ② 话题回复 ⇒ **分身唤醒那一轮的全部出站**挂在卡片下（不污染主线）──
        #    判据是**锚点是否存在**，不是消息种类：锚点 = 「这一轮是本体在回分身那张
        #    卡片」（人类消息不置锚点）。所以结论与过程（框架事件 / 工具进度）
        #    **一并**进话题 —— 只把结论藏进话题、把过程留在主线，等于过程与人类
        #    会话混在一起，正是要避免的那件事。
        #    人类对话：锚点为空 ⇒ 走这里的分支也不置位 ⇒ **逐字保持现状**。
        if reply_to is None:
            # 锚点存在 ⇒ 本轮是**分身唤醒的本体**（人类消息不置锚点）⇒ 这一轮出站
            # **整体**进话题：既有结论，也有过程（工具行 / 框架事件）。
            # 用户裁定 2026-09-27：飞书话题**不是**会话切割方案、只是显示模式，
            # 所以人类对话保持原样（锚点为空 ⇒ 逐字不变）；分身场景才是要区隔的
            # —— 结论既然塞进话题，过程也必须跟着进去，否则过程会与人类会话混在一起。
            reply_to = (
                card_topic.current()
                if non_self_card.topic_reply_enabled(self.agent)
                else ""
            )
            # ── 群聊话题锚点（**第二顺位**）──────────────────────────────
            # 群聊回复一律进「本条入站所在话题」（网关在管线入口按群聊置位，私聊
            # 恒为空）⇒ 群里多个话题各自成线，主群里只有「一句提问 + 一条话题回
            # 复」，不刷屏。
            # 顺位遵循「先卡片话题、后群话题」：分身唤醒回合的锚点更具体，优先。
            # 平台不支持话题 / 发失败 ⇒ 仍由 `_send_once` 回落（230071/230072 →
            # 普通引用回复 → 普通投递），**消息绝不丢**。
            if not reply_to:
                reply_to = group_topic.current_anchor()
        # ── ②.5 工具调用摘要 ⇒ 话题回复**不得只有最后结论**（P2.7 · 设计 §八 补正）──
        #    只对**进话题的本体回复**追加（``reply_to`` 非空且不是卡片本身）：
        #    · 卡片 / 主线消息 / 框架事件 / 工具进度 ⇒ **一个字都不动**（接线前形态）
        #    · 摘要是**末尾补充**（结论与 ``✅`` 完成前缀仍在最前面，逐字不变）
        #    · 追加改变了正文 ⇒ 形态**重新按内容判定**（摘要是 Markdown 列表，
        #      跟着 ``text`` 发出去会露出反引号 —— 形态本就该跟着内容走）
        #    · 摘要层坏掉 ⇒ 原正文照发（绝不因补充说明丢消息）
        #    ⚠️ 与 ② 的**区别**：② 的话题**投递**按锚点对所有 kind 生效（分身唤醒
        #    整轮进话题，含过程）；这里摘要的**追加**仍只对结论（`KIND_RESPONSE`）
        #    —— 过程已经以工具行实时进话题了，再给每条框架事件拖一个摘要尾巴只是噪声。
        if reply_to and card_template is None and kind == KIND_RESPONSE:
            _plain = content
            content = tool_digest.apply(content, agent=self.agent)
            if content != _plain:
                effective_msg_type = resolve_msg_type(kind, content)
        content = outbound_identity.stamp(content, byline)
        self._note_kind(kind, effective_msg_type, target, content)

        segments = self._segment(content)
        results: list[SendResult] = []

        for i, segment in enumerate(segments):
            # Add continuation marker for multi-segment messages
            seg_text = segment
            if len(segments) > 1:
                if i > 0:
                    seg_text = f"(续) {segment}"
                if i < len(segments) - 1:
                    seg_text = f"{segment}\n(未完待续...)"

            result = await self._send_with_retry(
                adapter, target, seg_text, effective_msg_type,
                card_template=card_template,
                reply_to=reply_to,
                fallback_msg_type=fallback_msg_type,
                platform_payload=platform_payload,
            )
            results.append(result)

            if not result.success:
                logger.warning(
                    "DeliveryEngine: failed to deliver segment %d/%d: %s",
                    i + 1, len(segments), result.error,
                )

        self._note_card_send(
            adapter, target, results,
            card_kind=card_kind,
            source=card_source,
            byline=byline,
            body=content,
            anchor=reply_to or "",
            fallback_form=fallback_msg_type,
            card_built=card_template is not None,
            skip_reason=card_skip_reason,
        )
        self._note_system_message(adapter, target, kind, content, results)
        self._notify_delivered(kind, target)
        return results

    async def _report_tool_progress(
        self, adapter: PlatformAdapter, target: str, content: str
    ) -> bool:
        """工具进度交给适配器上报（``True`` = 本层不得再发消息）· Out-of-band handoff.

        语义与 Hermes 侧 ``gateway/run_turn_runner.py::_report_tool_progress`` 同形：
        **适配器声明了就交出去**。差别只有一处 —— 那边回落进 ``progress_queue``
        （本身也是一条过程通道）；本仓投递层没有过程通道，回落只能是**消息**，
        所以这里**不回落**：上报失败静默（debug 日志），宁可少一条进度，
        也绝不把过程漏进消息面。

        参数：``target`` 是收件目标（原样交给适配器，由它自己解析会话号）；
        ``content`` 是成品进度行（适配器负责归一化成 ``{tool,state,summary,turn_id}``）。
        """
        report = getattr(adapter, "report_tool_progress", None)
        if not callable(report):
            return False        # 没有这个过程通道 ⇒ 保留旧行为（别的平台不受影响）
        try:
            result = report(content, chat_id=target)
            if inspect.isawaitable(result):
                result = await result
        except Exception:
            # 进度是旁路：异常绝不外抛（不得影响正式回复），也不回落到消息面。
            logger.debug(
                "DeliveryEngine: tool-progress handoff failed (target=%s)",
                target, exc_info=True,
            )
            return True
        if result is not True:
            logger.debug(
                "DeliveryEngine: tool-progress not recorded (target=%s, result=%r)",
                target, result,
            )
        return True

    def _notify_delivered(self, kind: str, target: str) -> None:
        """回传出站**事实**（钩子异常静默）· Report "a message was delivered".

        钩子由网关按需注入（状态层据此把工具组封组：聊天里出现一条独立消息 =
        那个工具组该分段了）。**投递已完成**才回传 —— 语义是「用户看得见了」，
        不是「我们尝试过」。钩子炸了 ⇒ 静默（分组不得反噬投递）。
        """
        hook = self.on_delivered
        if hook is None:
            return
        try:
            hook(kind, target)
        except Exception:
            logger.warning("DeliveryEngine: on_delivered hook failed", exc_info=True)

    def _note_card_send(
        self,
        adapter: PlatformAdapter,
        target: str,
        results: list[SendResult],
        *,
        card_kind: str,
        source: str,
        byline: str,
        body: str,
        anchor: str,
        fallback_form: str,
        card_built: bool,
        skip_reason: str = "",
    ) -> None:
        """卡片发送留痕（**每张卡片一行**；失败也留痕）· One trace line per card.

        只在**本条确实走了卡片路径**时调用：来源被判为**非本体**（卡片模板已构造出 /
        本该构造出却没构造出）。本体消息、开关关闭 ⇒ 本层不产卡片 ⇒ **不打留痕**
        （＝「接线前长什么样，日志就长什么样」）。

        一条留痕 = 一张卡片：分段出站 ⇒ 每段一张（各有自己的 ``card=<id>``）；
        **重试只在最终结果上留一行**（不因每次尝试刷屏）。

        - ``result=ok``：以卡片形态发出
        - ``result=fallback``：**未按卡片形态**发出（适配器不支持卡片 ⇒ 回落普通
          消息 —— 消息**不丢**；原因是 ``adapter_no_card`` / ``no_template``）
        - ``result=fail``：发出失败（含原因 —— 绝不静默）

        旁路语义：留痕自身任何失败都不得影响投递。
        """
        try:
            if not source and not card_built:
                # 本条**不是**卡片路径（本体消息 / 卡片化开关关闭）⇒ **零留痕**
                # （「接线前长什么样，日志就长什么样」）。
                return
            kind = (card_kind or "").strip() or card_trace.KIND_NON_SELF
            common = {
                "kind": kind,
                "target": target,
                "source": source,
                "byline": byline,
                "body": body,
                # 话题：**真的**带锚点出站才算（适配器不支持话题 ⇒ 回落主线）
                "topic": bool(anchor) and _thread_capable(adapter),
                "agent": self.agent,
            }
            if not card_built:
                card_trace.note(
                    card_id="", result=card_trace.RESULT_FALLBACK,
                    reason=skip_reason or "no_template", form=fallback_form,
                    **common,
                )
                return
            card_ok = _accepts_param(
                getattr(adapter, "send_message", None), "card_template"
            )
            if card_ok:
                for result in results or []:
                    if getattr(result, "success", False) and getattr(
                        result, "message_id", ""
                    ):
                        card_trace.note(
                            card_id=str(result.message_id),
                            result=card_trace.RESULT_OK,
                            form=non_self_card.CARD_MSG_TYPE,
                            **common,
                        )
                    elif not getattr(result, "success", False):
                        card_trace.note(
                            card_id="", result=card_trace.RESULT_FAIL,
                            reason=str(getattr(result, "error", "") or "unknown"),
                            form=non_self_card.CARD_MSG_TYPE,
                            **common,
                        )
                return
            # 适配器不支持卡片 ⇒ 本条**未以卡片形态**出站（回落；消息照发）
            card_trace.note(
                card_id="", result=card_trace.RESULT_FALLBACK,
                reason="adapter_no_card", form=fallback_form or "text",
                **common,
            )
            if results and not any(getattr(r, "success", False) for r in results):
                # 回落形态也发失败 ⇒ **消息没送到**，必须留痕（含原因）
                first = results[0]
                card_trace.note(
                    card_id="", result=card_trace.RESULT_FAIL,
                    reason=str(getattr(first, "error", "") or "unknown"),
                    form=fallback_form or "text",
                    **common,
                )
        except Exception as exc:  # noqa: BLE001 - 留痕是旁路，绝不拖垮投递
            logger.debug("DeliveryEngine: card trace failed: %s", exc)

    def _note_system_message(
        self,
        adapter: PlatformAdapter,
        target: str,
        kind: str,
        content: str,
        results: list[SendResult],
    ) -> None:
        """① 系统消息打标：出站成功后登记 ``message_id``（+ chat_id）。

        「网关发给人类的消息」= 经本投递层发出的消息 ⇒ 登记它。人类消息是**入站**，
        不经投递层，天然不会被登记。登记后，入站若 ``parent_id`` 命中这条 ⇒ 说明是
        **人类显式引用系统消息** ⇒ 走带角色标记的引用注入（见 docs/design/gateway.md §8.1）。

        ② **对外登记归本体**（docs/design/story-authority.md §八）：登记表同时记
        ``owner``（归属 · 路由用 = **本体**）与 ``by``（署名 = ``本体名·N号``）——
        两者**分列**，因为署名拿不到回复、归属才拿得到。

        旁路语义：平台非飞书（无 ``parent_id`` 概念）/ 无 message_id / 写库失败
        ⇒ 什么都**不做**，绝不影响投递主链路。
        """
        try:
            platform = ""
            try:
                platform = adapter.platform_name() or ""
            except Exception:
                platform = ""
            if platform != "feishu":
                return
            ids = [
                r.message_id
                for r in results
                if getattr(r, "success", False) and getattr(r, "message_id", "")
            ]
            if not ids:
                return
            from shepherd.gateway.system_message_log import record_outbound

            # 归属 = 本体（**永远**，见 outbound_identity）｜署名 = {本体名}·N号
            # ⚠️ 两者独立取值：署名取不到（名字解析失败）时归属**照样**登记 ——
            #    「号数查不到」不该让这条消息变成**无主**的。
            # 🔴 **开关（硬约束）**：``flow.avatar.handoff_enabled=false`` ⇒ 归属/署名
            #    两列留空 ⇒ 登记**回到接线前**的形态（关掉新增层 = 与接线前逐字一致）。
            owner = by = ""
            try:
                from shepherd.flow import avatar_handoff as _handoff_mod

                if _handoff_mod.enabled(outbound_identity.owner()):
                    owner, by = outbound_identity.owner(), outbound_identity.by()
            except Exception:  # noqa: BLE001 - 取不到开关按「关」登记，绝不影响投递
                owner = by = ""
            record_outbound(
                target, ids, kind=kind, text=content or "",
                owner=owner, by=by,
            )
        except Exception as exc:  # noqa: BLE001 - 登记是旁路，绝不影响投递
            logger.debug("DeliveryEngine: system-message tagging failed: %s", exc)

    def _note_kind(
        self, kind: str, msg_type: str, target: str, content: str
    ) -> None:
        """``kind`` 落审计/日志（失败静默）· Record the tier decision.

        设计 §四：``kind`` **可审计**（规范靠参数可执行，不靠人记）。
        ``audit_fn`` 由调用方注入（网关侧是懒建审计器）；未注入时只落
        ``logger.info``。任何失败都不得影响投递本身。
        """
        logger.info(
            "DeliveryEngine: kind=%s → msg_type=%s target=%s chars=%d",
            kind, msg_type, target, len(content or ""),
        )
        if self.audit_fn is None:
            return
        try:
            self.audit_fn(kind, target, content or "")
        except Exception as exc:  # noqa: BLE001 - 审计绝不影响投递
            logger.debug("DeliveryEngine: audit hook failed: %s", exc)

    async def _send_with_retry(
        self,
        adapter: PlatformAdapter,
        target: str,
        content: str,
        msg_type: str = "text",
        *,
        card_template: "Optional[dict[str, Any]]" = None,
        reply_to: str = "",
        fallback_msg_type: str = "",
        platform_payload: Optional[dict] = None,
    ) -> SendResult:
        """Send with exponential backoff.

        Retries on network errors (httpx.HTTPError) and general exceptions.
        Does not retry on application-level errors (code != 0).

        Args:
            adapter: The platform adapter.
            target: Recipient identifier.
            content: Message body.
            msg_type: Feishu message type（可能是 ``card`` —— 见 ``card_template``）。
            card_template: 卡片 JSON（``msg_type='card'`` 时必传；适配器不支持 ⇒ 回落）。
            reply_to: 话题锚点（卡片 ``message_id``；空 ⇒ 普通投递）。
            fallback_msg_type: 卡片/话题不可用时的**回落形态**（= ``kind`` 决定的那个）。

        Returns:
            ``SendResult`` indicating success or final failure.
        """
        last_error: Optional[str] = None

        for attempt in range(self.max_retries):
            try:
                result = await self._send_once(
                    adapter, target, content, msg_type,
                    card_template=card_template,
                    reply_to=reply_to,
                    fallback_msg_type=fallback_msg_type,
                    platform_payload=platform_payload,
                )
                if result.success:
                    return result
                # Application-level error — don't retry
                return result
            except Exception as exc:
                last_error = str(exc)
                if attempt < self.max_retries - 1:
                    delay = 2 ** attempt  # 1s, 2s, 4s
                    logger.debug(
                        "DeliveryEngine: retry %d/%d after %.1fs: %s",
                        attempt + 1, self.max_retries, delay, last_error,
                    )
                    await asyncio.sleep(delay)

        return SendResult(
            success=False,
            error=f"Max retries ({self.max_retries}) exhausted: {last_error}",
        )

    async def _send_once(
        self,
        adapter: PlatformAdapter,
        target: str,
        content: str,
        msg_type: str,
        *,
        card_template: "Optional[dict[str, Any]]" = None,
        reply_to: str = "",
        fallback_msg_type: str = "",
        platform_payload: Optional[dict] = None,
    ) -> SendResult:
        """单次发送（含**能力回落**）· One attempt, with capability fallbacks.

        回落链（铁律：**绝不因形态问题丢消息** · never lose a message over form）:

          ① 话题回复：适配器支持 ``reply_message`` ⇒ 以话题形式回在该卡片下；
             平台不支持话题（如群未开话题/已聚合消息）⇒ **退一步**改成普通引用
             回复（**仍在该卡片底下** ⇒ 主线照样干净）；连引用回复也不行
             ⇒ 普通投递（人类仍看得见，只是回到主线形态）。
          ② 卡片：适配器支持 ``card_template`` ⇒ 卡片；不支持 ⇒ 回落
             ``fallback_msg_type``（= ``kind`` 决定的形态）。
          ③ 都没有 ⇒ 逐字走旧路径（``adapter.send_message(target, content, msg_type)``）
             —— **接线前行为不变**。
        """
        card_ok = card_template is not None and _accepts_param(
            getattr(adapter, "send_message", None), "card_template"
        )
        if card_template is not None and not card_ok:
            logger.warning(
                "DeliveryEngine: 适配器不支持卡片 ⇒ 回落形态 %s（消息不丢）",
                fallback_msg_type or resolve_msg_type(KIND_RESPONSE, content),
            )

        reply_fn = getattr(adapter, "reply_message", None)
        if reply_to and callable(reply_fn) and _accepts_param(reply_fn, "reply_in_thread"):
            kwargs: dict[str, Any] = {"reply_in_thread": True}
            if card_ok:
                kwargs["card_template"] = card_template
            first = await reply_fn(reply_to, content, msg_type, **kwargs)
            if first.success or not _thread_unsupported(first):
                return first
            # 平台不支持话题 ⇒ 退一步：普通引用回复（**仍在该卡片底下**）
            logger.info(
                "DeliveryEngine: 平台拒绝话题回复（%s）⇒ 改用普通引用回复",
                first.error,
            )
            kwargs["reply_in_thread"] = False
            return await reply_fn(reply_to, content, msg_type, **kwargs)

        effective = msg_type if card_ok or card_template is None else (
            fallback_msg_type or resolve_msg_type(KIND_RESPONSE, content)
        )
        # 平台协议事实（**声明路径**）：适配器**接受**这个参数才透传 ——
        # 不支持 ⇒ 不传（回落逐字旧路径，绝不因「参数不认识」把消息发失败）。
        # 用 ``getattr`` 取出口：适配器家族签名各异（卡片 / 协议事实都是可选能力），
        # 能力探测已由 ``_accepts_param`` 做完，这里不再写死基类签名。
        if platform_payload is not None and _accepts_param(
            getattr(adapter, "send_message", None), "platform_payload"
        ):
            send_msg = getattr(adapter, "send_message")
            if card_ok:
                return await send_msg(
                    target, content, effective,
                    card_template=card_template, platform_payload=platform_payload,
                )
            return await send_msg(
                target, content, effective, platform_payload=platform_payload
            )
        if card_ok:
            return await adapter.send_message(
                target, content, effective, card_template=card_template
            )
        return await adapter.send_message(target, content, effective)

    # ── segmentation ─────────────────────────────────

    def _segment(self, content: str) -> list[str]:
        """Split *content* into segments no longer than *max_len*.

        Splits on paragraph boundaries (double newline) when possible,
        falls back to sentence boundaries (period + space), then to
        hard character splits.

        Args:
            content: The full message text.

        Returns:
            A list of segment strings.
        """
        if len(content) <= self.max_len:
            return [content]

        segments: list[str] = []
        remaining = content

        while len(remaining) > self.max_len:
            # Try paragraph boundary
            split_at = self._find_split(remaining, "\n\n")
            if split_at <= 0:
                # Try sentence boundary
                split_at = self._find_split(remaining, ". ")
            if split_at <= 0:
                split_at = self.max_len

            segments.append(remaining[:split_at].rstrip())
            remaining = remaining[split_at:].lstrip()

        if remaining:
            segments.append(remaining)

        return segments

    @staticmethod
    def _find_split(text: str, delimiter: str, max_len: int = MAX_MSG_LEN) -> int:
        """Find the last occurrence of *delimiter* before *max_len*.

        Returns:
            The split position (character index after delimiter), or 0
            if no suitable boundary is found.
        """
        search_region = text[:max_len]
        pos = search_region.rfind(delimiter)
        if pos > max_len // 2:
            return pos + len(delimiter)
        return 0
