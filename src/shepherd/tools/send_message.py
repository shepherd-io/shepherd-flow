"""Send a message to a Feishu chat or Flute agent.

Unified messaging tool — use target prefix to route:
  feishu:chat_id → Feishu
  flute:agent_id  → Flute (牧笛)

**飞书出站统一走投递层**（docs/design/gateway.md §8.1 ①）：``feishu:`` 目标的出站不再
裸调 ``shepherd.feishu.send_message`` —— 那条路径**绕过**网关的投递层
（``gateway.delivery.DeliveryEngine``），于是同一次来回收到的两条消息形态不一：
工具直发的那条**无署名、不进 ``system_message_log``**（连带破坏「人类引用
系统消息 ⇒ 打标」的一致性）。现在工具的飞书出站经**网关注入的出站出口**
（:func:`set_delivery_sink`）走**同一条**路径 ⇒ 署名 / 登记 / 形态 / 回落
四项与网关出口完全一致。

未注入（CLI / 定时进程 / 单测）⇒ 回落原有直发路径，行为逐字不变
⇒ 新增层**可摘除**。

**回合级出站记录（GitHub #358）**：人类飞书回合里，``send_message`` 成功发到某个
chat ⇒ 该 chat 记入本回合的集合（:func:`note_round_feishu_outbound`）；网关投递
final assistant text 之前查这份记录（:func:`round_feishu_outbound_sent`），已发过
就**抑制 final 文本投递**（同一 chat 不再连发两条近似回复）。记录随回合边界清空
（:func:`note_round_inbound` 换新对象 / :func:`end_round` 清空），只在本回合生效。
"""

from __future__ import annotations

from .tool_policy import CLASS_DISPATCH, RISK_RISKY_WRITE, declare

import contextvars
import json
import os
import time
import urllib.request
import urllib.error
from typing import Any, Awaitable, Callable, Optional

from shepherd import flute_target
from shepherd._feishu_bridge import bridge_to_feishu
from shepherd.origin import get_origin

# ── 飞书出站统一出口（网关注入）· Injected Feishu egress sink ──────────────
# 注入方 = 网关零层接线（``gateway/run_feishu.py``）—— 那里才有适配器、
# 投递引擎与出站身份寄存器。工具自己**不造**第二条出站路径（否则必漏）。
_delivery_sink: Optional[Callable[[str, str], Awaitable[Any]]] = None

#: 原有「feishu 模块不可用」文案的错误主体（**逐字保持**，见 ``_feishu_out``）
_NO_FEISHU_MODULE = "feishu module not available"


def set_delivery_sink(sink: Optional[Callable[[str, str], Awaitable[Any]]]) -> None:
    """接线 / 摘除「工具飞书出站走投递层」· Wire (or unwire) the shared egress.

    Args:
        sink: 异步可调用 ``sink(chat_id, text) -> list[SendResult]``
            （网关侧传 ``gateway/run_feishu.py`` 的投递入口；``kind`` 由网关
            侧决定 —— 工具**不认识**投递层的常量，只认识「出口」）。
            ``None`` ⇒ 摘除接线，回落原有直发路径。
    """
    global _delivery_sink
    _delivery_sink = sink


def delivery_sink() -> Optional[Callable[[str, str], Awaitable[Any]]]:
    """当前飞书出站出口（未接线 ⇒ ``None``）· Current egress sink, if wired."""
    return _delivery_sink


async def _feishu_send_id(chat_id: str, content: str) -> tuple[str, str]:
    """飞书出站**唯一出口** · The single Feishu egress path of this tool.

    已接线 ⇒ 走投递层（署名 / 登记 / 形态 / 回落四项与网关出口完全一致）；
    未接线 ⇒ 原有直发路径（逐字不变）。

    Returns:
        ``(message_id, error)`` —— ``message_id`` 非空即成功。
    """
    sink = _delivery_sink
    if sink is not None:
        try:
            results = await sink(chat_id, content)
        except Exception as exc:  # noqa: BLE001 - 出站失败按「发送失败」回话
            return "", str(exc)
        for result in results or []:
            if getattr(result, "success", False):
                msg_id = getattr(result, "message_id", "") or ""
                if msg_id:
                    # 成功出站 ⇒ 记入本回合记录（GitHub #358：final 文本据此抑制重复
                    # 投递）。记的是**已解析的真实目标** chat_id，不是 target 字符串。
                    note_round_feishu_outbound(chat_id)
                return msg_id, ""
        error = next(
            (getattr(r, "error", "") for r in (results or []) if getattr(r, "error", "")),
            "",
        )
        return "", str(error or "delivery failed")

    try:
        from ..feishu import FeishuError, send_message as _feishu_send
    except ImportError:
        return "", "feishu module not available"
    try:
        result = await _feishu_send(chat_id, content)
    except FeishuError as exc:
        return "", str(exc)
    except Exception as exc:
        return "", str(exc)
    msg_id = str(result.get("data", {}).get("message_id", "unknown"))
    if msg_id:
        note_round_feishu_outbound(chat_id)
    return msg_id, ""


async def _feishu_out(chat_id: str, content: str) -> str:
    """``_feishu_send_id`` 的**工具回话**形态（与改动前**逐字**一致）。

    三条原有文案：成功 ``Message sent successfully. message_id=…``、
    模块不可用 ``Error: feishu module not available``（只有这一条不带
    ``Error sending message:`` 前缀 —— 保持原样，别顺手统一）。
    """
    msg_id, error = await _feishu_send_id(chat_id, content)
    if msg_id:
        return f"Message sent successfully. message_id={msg_id}"
    if error == _NO_FEISHU_MODULE:
        return f"Error: {_NO_FEISHU_MODULE}"
    return f"Error sending message: {error}"


# v4.1: Track pending query replies across adapter↔tool boundary.
# When adapter receives a query from agent X, it adds X here.
# When _send_flute sees a query reply to X, it forces answer.
#
# 🔴 生命周期（F5 · 卡片 t_xxxxxxxx）：本标记**只在答案真的写出后**清除
#    （:func:`clear_pending_query` ← ``flute_closure.mark_written``）。
#    此前在 `query → answer` 强制转换时立即 discard —— 而那条路产出的 `answer`
#    是**收尾**，紧接着的闭合型闸必然拒绝 ⇒ 每次都是「先清标记、后拒绝」，
#    破了本模块「拒绝时一行状态都不改」的纪律。
_pending_query_reply: set[str] = set()

# v4.1: Track story_id from inbound tasks for auto-inheritance in replies.
# Adapter populates: {sender_agent_id → story_id}. _send_flute checks + injects.
#
# ── Story 锚点生命周期（本卡缺陷 1 · 解耦）─────────────────────────────
# 锚点 = 「这条对端此刻的**脉络**」，回复时自动带上，让对端不必从正文猜。
# 🔴 它**不是**「本轮消息的闭合状态」—— 此前两条被焊在同一张表上：
#    入站 `deliver`/`done`（终态）⇒ `pop(sender)` ⇒ **对端一交付，本方下一次
#    派单就丢锚点**（P0 把回话改成 `deliver` 之后必然显形）。
# 解耦后的清理规则（只有两条，**单条消息的类型闭合一概不清**）：
#   ① **Story 生命周期** —— Story 归档 / 关闭 ⇒ :func:`forget_story_anchor`
#      （由 ``flow.db.archive_story`` 这一**唯一归档出口**调用）
#   ② **TTL** —— 读时判定（:func:`story_anchor`），配置
#      ``flow.story.anchor_ttl_seconds``（默认值只在 ``config_loader.DEFAULT_CONFIG``）
_pending_story_id: dict[str, str] = {}

#: 锚点**置位时刻**（``time.monotonic()``）—— 与 ``_pending_story_id`` 同键，供 TTL 判定。
#: 没有戳的条目（老路径 / 测试直接写 ``_pending_story_id``）视为「刚置位」，不误伤。
_pending_story_id_at: dict[str, float] = {}

#: TTL 配置项的点分路径（默认值只在 ``config_loader.DEFAULT_CONFIG`` 里写一份）
CONFIG_STORY_ANCHOR_TTL = "flow.story.anchor_ttl_seconds"

#: 读配置失败时的兜底 TTL（秒）—— 「配置自己坏掉」不该把锚点**静默**清空
#: （那是另一种静默失败）；宁可留一个保守的存活期。
STORY_ANCHOR_TTL_FALLBACK_SECONDS = 7 * 24 * 3600


def anchor_ttl_seconds() -> float:
    """生效的锚点 TTL（秒）· Effective anchor TTL（现读，不缓存）.

    读取失败 / 值非法 ⇒ 回落 :data:`STORY_ANCHOR_TTL_FALLBACK_SECONDS`
    （读失败不得让功能静默失效）。
    """
    try:
        from shepherd.config_loader import load_config_value

        value = float(load_config_value(CONFIG_STORY_ANCHOR_TTL))
    except Exception:  # noqa: BLE001 - 配置层异常不拖垮发消息
        return float(STORY_ANCHOR_TTL_FALLBACK_SECONDS)
    return value if value > 0 else float(STORY_ANCHOR_TTL_FALLBACK_SECONDS)


def _read_anchor(
    table: dict, table_at: dict, key: Any, *, now: Optional[float] = None, label: str = ""
) -> str:
    """TTL 感知地读**一个**锚点槽（过期 ⇒ 清掉并留一行日志）· TTL-aware slot read.

    读口只有这里（``story_anchor`` 的两个维度共用）⇒ TTL 判定只有一处，
    不会出现「一边过期一边没过期」。
    """
    anchor = table.get(key, "")
    if not anchor:
        return ""
    stamped = table_at.get(key)
    if stamped is None:
        return anchor
    current = time.monotonic() if now is None else float(now)
    if current - stamped <= anchor_ttl_seconds():
        return anchor
    table.pop(key, None)
    table_at.pop(key, None)
    print(
        f"[flute] story 锚点已过期（TTL={anchor_ttl_seconds():.0f}s）"
        f"⇒ 丢弃 {label}={key} story={anchor}",
        flush=True,
    )
    return ""


def note_story_anchor(
    target: str, story_id: str, *, conversation_id: str = "", now: Optional[float] = None
) -> None:
    """置位一条 Story 锚点（适配器写入；工具侧只读）· Record a story anchor.

    🔴 F7：**同时**写两份（与 Hermes v4.7 §② 同形）—— 按会话索引（首选）＋
    按对端（会话未知时的兜底）。会话号形状不认识 ⇒ 只写兜底那份。

    Args:
        target: 对端标识（``agent_id`` / ``display_name`` / ``dm:…``）。
        story_id: 信封里的 ``story_id``（空 ⇒ 不置位，**不覆盖**既有锚点）。
        conversation_id: 信封里的 ``conversation_id``（空 / 形状不认 ⇒ 只记兜底）。
        now: 注入时钟（测试用；缺省 ``time.monotonic()``）。

    🔴 **单条消息的类型闭合**（``deliver`` / ``done`` 入站）**不得**调用任何清理 ——
       闭合是「这一轮对话结束」，锚点是「这条脉络」，两回事。
    """
    target = (target or "").strip()
    story_id = (story_id or "").strip()
    if not target or not story_id:
        return
    agent_id = _self_agent_id()
    key = flute_target.canonical_target(target, self_agent_id=agent_id)
    if not key:
        return
    stamp = time.monotonic() if now is None else float(now)
    _pending_story_id[key] = story_id
    _pending_story_id_at[key] = stamp
    conv_key = flute_target.conversation_key(target, conversation_id, self_agent_id=agent_id)
    if conv_key:
        _pending_story_id_by_conv[conv_key] = story_id
        _pending_story_id_by_conv_at[conv_key] = stamp


def story_anchor(
    target: str, *, conversation_id: str = "", now: Optional[float] = None
) -> str:
    """读一条 Story 锚点（**过 TTL 即丢弃**）· Read a story anchor（TTL-aware）.

    唯一读口：发消息自动继承（``_send_flute``）与 flute 适配器出站都走这里
    ⇒ TTL 判定只有一处，不会出现「一边过期一边没过期」。

    🔴 F7（会话维度）：会话已知（显式给 / 本回合入站所属）⇒ **只认本会话的锚点**
    —— 同一对端另一路会话的脉络**不得**被继承（那正是「锚点串路」）。会话未知
    ⇒ 按对端的兜底表（旧行为，不回归）。

    Args:
        target: 对端标识（``agent_id`` / ``display_name`` / ``dm:…``）。
        conversation_id: 显式会话（空 ⇒ 认本回合入站所属会话，再空 ⇒ 兜底表）。
        now: 注入时钟（测试用；缺省 ``time.monotonic()``）。

    Returns:
        锚点 ``story_id``；没有 / 已过期 ⇒ 空串（过期条目顺带清掉并留一行日志）。
    """
    target = (target or "").strip()
    if not target:
        return ""
    agent_id = _self_agent_id()
    conv = str(conversation_id or "").strip() or round_conversation_for(target)
    conv_key = flute_target.conversation_key(target, conv, self_agent_id=agent_id)
    if conv_key:
        return _read_anchor(
            _pending_story_id_by_conv, _pending_story_id_by_conv_at, conv_key,
            now=now, label="conv",
        )
    key = flute_target.canonical_target(target, self_agent_id=agent_id)
    if not key:
        return ""
    return _read_anchor(_pending_story_id, _pending_story_id_at, key, now=now, label="target")


def forget_story_anchor(story_id: str, *, reason: str = "") -> int:
    """按 **Story 生命周期**清理锚点（归档 / 关闭时调用）· Lifecycle cleanup.

    与 :func:`story_anchor` 的 TTL 是**两条互补的清理路径**：TTL 兜「没人来清理」，
    本函数兜「Story 已经了结，不该再被后续派单继承」。

    🔴 F7：**两个维度一起清**（按会话的索引 ＋ 按对端的兜底）—— 只清一份会留下
    「Story 已归档、锚点还在」，后续派单照样继承它。

    Args:
        story_id: 已了结的 Story。
        reason: 只进日志（如 ``archived``）。

    Returns:
        被清掉的锚点条数（两个维度合计）。
    """
    story_id = (story_id or "").strip()
    if not story_id:
        return 0
    dropped = [key for key, value in _pending_story_id.items() if value == story_id]
    for key in dropped:
        _pending_story_id.pop(key, None)
        _pending_story_id_at.pop(key, None)
    dropped_conv = [key for key, value in _pending_story_id_by_conv.items() if value == story_id]
    for key in dropped_conv:
        _pending_story_id_by_conv.pop(key, None)
        _pending_story_id_by_conv_at.pop(key, None)
    if dropped or dropped_conv:
        print(
            f"[flute] story 锚点随 Story 生命周期清理 story={story_id} "
            f"({reason or 'lifecycle'}) target={','.join(sorted(dropped))} "
            f"conv={len(dropped_conv)}",
            flush=True,
        )
    return len(dropped) + len(dropped_conv)

# v4.1: Track conversation_id — {target_agent_id → current conversation_id}.
# The A2A state machine authority now lives in Flute service (single source).
# This dict is populated by flute_adapter on inbound (records the sender's
# conversation_id) and by _send_flute on outbound task/query (generates new).
#
# 🔴 F7（卡片 t_xxxxxxxx）：此前注自陈「single-mapping — one active conversation
#    per target (v4.0 assumption)」—— **这个假设是错的**：同一对端可以同时跑多路
#    会话，第二路入站会把第一路覆盖掉 ⇒ 收尾 / 回投落到**最后写入**的那个会话
#    （错配）。修法与 Hermes v4.7 已修形态同形（见下面「会话维度」段）：
#    会话已知 ⇒ 按会话查（索引表）；本表**降为「会话未知时的兜底」**。
_conversation_by_target: dict[str, str] = {}

#: 必须带 `story_id` 的类型（缺 ⇒ 状态机不认）· Types requiring a story context
_STORY_REQUIRED_TYPES: tuple[str, ...] = ("task", "feedback", "reply", "done")

#: 必须落在**已有会话**里的类型（缺 `conversation_id` ⇒ 对端状态机会拒）
#: · Types that only exist **inside** a conversation
_CONVERSATION_REQUIRED_TYPES: tuple[str, ...] = (
    "feedback", "reply", "deliver", "done", "answer",
)

# ── 🚫 闭合型**不可直发**（投递归属 · 设计 §3.3）────────────────────────
# 真源 = ``shepherd.flute_closure.DIRECT_SEND_TYPES``（本模块不抄第二份）。
# 闭合型 = 收尾 ⇒ 只能**声明**（``declare_closure``），由框架在回合边界写出一次。
# 为什么在**工具层**拦：模型能伸手的只有工具；拦在这里 = 「不要重复交付」从
# 服务端事后裁决前移为**客户端结构保证**。

#: 对端最近一次入站的**类型**（``{sender → msg_type}``）—— 由 flute 适配器在入站时
#: 写入，与 `_pending_story_id` / `_conversation_by_target` **同一形态**。
#: 用途：判「对端是不是在等我们回一条协议消息」⇒ 见 `_a2a_intermediate_refusal`。
#: 🔴 F7：**会话已知时不当首选** —— 同一对端的第二路入站会覆盖第一路
#:    （于是判据看的是「另一路在等什么」）。读口见 :func:`inbound_type_for`。
_inbound_type_by_sender: dict[str, str] = {}

#: 入站类型 ⇒ 本轮**该回**的协议类型（A2A 状态机）。
#: 不在表里（``chat`` / ``answer``）⇒ 对端**不欠**回话 ⇒ 闸不开。
_REQUIRED_REPLY_TYPES: dict[str, tuple[str, ...]] = {
    "task": ("deliver", "done", "feedback"),
    "request": ("deliver", "done", "feedback"),
    "feedback": ("reply",),
    "reply": ("deliver", "done", "feedback"),
}


# ══════════════════════════════════════════════════════════════════════
# 会话维度 · The conversation dimension（F7 · 照 Hermes v4.7 已修形态）
# ══════════════════════════════════════════════════════════════════════
# 病（已核实）：宿主侧的状态表**只按对端**记 ⇒ 同一对端跑第二路会话时，第二路
# 覆盖第一路 ⇒ 「收尾 / 回投落到最后写入的那个会话」（错配风险）。
#
# 修法三条腿（与 Hermes v4.7 逐条同形）：
#   ① **会话键带 conversation_id** —— 本仓的「会话键」= 一个**回合**（网关处理
#      一条入站消息的那一段，串行不重叠）。回合开始处把「本轮入站属于哪个会话」
#      置位（:func:`note_round_inbound`，由 ``flute_closure.begin_round`` 调），
#      于是出站不必去猜「活跃会话」，而是**知道本回合在答哪一路**。
#   ② **按会话建索引** —— `(规范对端键, 会话号) → 值`（story 锚点 / 入站类型 /
#      会话号 / 欠答案）。旧的按对端表**保留为兜底**（会话未知时才用）。
#   ③ **回投 / 收尾校验归属** —— 已有对应物（``_a2a_intermediate_refusal`` 与
#      终态入站不回投），它们现在按**本会话**的入站类型判，而不是「最后一条入站」。
#
# 键空间只有一处实现（``flute_target``：``state_key`` / ``conversation_key`` / 
# ``looks_like_conversation_id``）—— 本模块不另造第二套。

#: 本回合正在处理的入站的**对端**（规范键）/ 它所属的**会话**（``conv-…``）/ 它
#: 是**哪一类回合**。一个回合 = 一条入站消息 ⇒ 三个值成对置位、成对清空
#: （见 :func:`note_round_inbound`）。
#:
#: 🔴 **``contextvars``，不是进程级全局**（归属校验）：
#:    人类回合跑在 ``msg-worker`` 线程、牧笛回合跑在 ``flute-poll`` 线程，两者各自
#:    ``_run_async`` 起执行线程 ⇒ **同一进程内两条通道可以并发**（实测：两条回调
#:    分属不同线程，互不等待）。回合归属若记在进程级全局，并发的那条通道会把它
#:    覆盖掉 ⇒ 「本轮在答哪一路 / 是牧笛还是人类」张冠李戴（收尾落到别人的会话上、
#:    或把人类回合的声明当成牧笛回合的声明写出去）。⇒ 与
#:    ``security/self_guard.set_session`` 同一处置：值随线程 / 任务传播
#:    （``run_feishu._run_async`` 的 ``copy_context()`` 完成跨线程交接），
#:    回合之间、通道之间互不串号。
_round_peer: contextvars.ContextVar[str] = contextvars.ContextVar(
    "shepherd_flute_round_peer", default=""
)
_round_conversation: contextvars.ContextVar[str] = contextvars.ContextVar(
    "shepherd_flute_round_conversation", default=""
)
#: 本回合的**类型**（投递归属 · 声明制）· Kind of the current round.
#:
#:   ``"flute"``（= ``flute_closure.ROUND_FLUTE``）—— 牧笛入站开启的回合：
#:       回合边界有**收尾写者**（``run_feishu._on_flute_message`` 的回合结算）
#:   ``"human"``（= ``flute_closure.ROUND_HUMAN``）—— 人类（或其它非牧笛入站，
#:       含时钟驱动的定时 / 执行体回合）开启的回合：**没有写者**，回合末文本就是回答
#:       ⇒ 收尾声明在本回合无处可写（工具层**本地拒绝**）
#:   ``""``      —— **判不出**（没有回合标记：不经回合边界的直接调用 / 单测）：
#:       口径照真源 clause ``CA`` 的「判不出时不挡、但必须留痕」—— 放行 ＋ 留痕
#:
#: 唯一置位者 = ``flute_closure.begin_round``（牧笛回合）/ ``begin_human_round``
#: （其余一切回合，由网关管线与执行内核在回合边界调）；唯一清除者 =
#: ``flute_closure.finalize_round`` → :func:`end_round`。
_round_origin: contextvars.ContextVar[str] = contextvars.ContextVar(
    "shepherd_flute_round_origin", default=""
)

#: 本回合「已成功出站」的飞书会话集合（回合级 outbound 记录 · GitHub #358）·
#: Feishu chats already delivered in the current round.
#:
#: 治的病：人类飞书回合里，模型既调 ``send_message`` 成功发到当前 chat、又产出
#: final assistant text ⇒ 同一 chat 连发两条近似回复（两次生成，不是重试）。
#: final 文本投递前查这份记录：该 chat 本轮已发过 ⇒ **抑制 final 文本投递**
#: （``gateway/core.py::_process_for_profile`` ⑥ Deliver）。
#:
#: 🔴 值是**可变 set 对象**，不是「换一个 frozenset 绑到 ContextVar」：
#:    工具在 agent loop 的并行工具组里跑在 ``asyncio.create_task`` 的**子上下文**
#:    （``core/loop.py``）—— 子上下文里 ``ContextVar.set`` 的绑定**不回流**父上下文，
#:    但对**同一个 set 对象**的 ``add`` 两边都看得见（上下文复制共享对象引用）。
#:    ⇒ 回合边界建对象（:func:`note_round_inbound`），工具 ``add``，final 投递前查。
#: 🔴 只在 human 回合记录（:func:`note_round_feishu_outbound` 判 ``round_origin``）——
#:    牧笛回合的回话抑制归 ``suppress_reply`` / ``declare_closure``，那份语义不动。
_round_outbound_chats: contextvars.ContextVar[Optional[set]] = contextvars.ContextVar(
    "shepherd_round_outbound_chats", default=None
)

#: story 锚点 · 按**会话**索引（``(规范对端键, 会话号) → story_id``）—— 首选；
#: `_pending_story_id` 是会话未知时的兜底。
_pending_story_id_by_conv: dict[tuple[str, str], str] = {}
_pending_story_id_by_conv_at: dict[tuple[str, str], float] = {}

#: 入站类型 · 按**会话**索引（``(规范对端键, 会话号) → msg_type``）—— 首选。
_inbound_type_by_conv: dict[tuple[str, str], str] = {}

#: 「欠答案」（``query`` 已入站、还没真的写出 ``answer``）· 按**会话**索引 —— 首选。
_pending_query_reply_by_conv: set[tuple[str, str]] = set()


def _self_agent_id() -> str:
    """本方 agent_id（uid，或存量回落 ``shepherd:<profile>``）· Own agent id.

    身份**只有一处出口**（:func:`shepherd.identity.agent_id`）—— 本模块不再自己拼，
    否则「注册成 A、发消息自称 B」会在这条腿上重现（真源 §七.1）。
    """
    from .. import identity

    return identity.agent_id()


def note_round_inbound(
    peer: str, conversation_id: str = "", *, origin: str = ""
) -> None:
    """置位**本回合**的入站归属（对端 ＋ 会话 ＋ 回合类型）· Bind the round's inbound.

    位置 = 回合开始（``flute_closure.begin_round`` / ``begin_human_round``，网关与
    执行内核在开工**之前**调）。与回合级状态同一生命周期：**每个回合开始时重新置位**
    ⇒ 上一轮崩在半路留下的归属绝不会被本轮当成自己的（判据同 ``begin_round`` 的注释）。

    🔴 这就是 Hermes v4.7 §①「会话键带 conversation_id」在本仓的落点：出站侧
    由此**知道**本回合在答哪一路会话，而不必从「最后一条入站」里猜 —— 后者正是
    「收尾落到最后写入者」的成因。

    Args:
        peer: 入站的发送方（``agent_id`` / ``display_name`` / ``dm:…``）。
        conversation_id: 入站携带的会话号（非 ``conv-…`` 形状 ⇒ 视作未知）。
        origin: 本回合的**类型**（``flute_closure.ROUND_FLUTE`` / ``ROUND_HUMAN``）；
            缺省空串 = **判不出**（不经回合边界的直接调用）。回合类型**不由本函数
            推断** —— 对端为空 ≠ 人类回合（牧笛帧缺 sender 时对端也是空的，但那条
            回合仍由牧笛边界开启）；由**回合边界**（唯一知道自己是哪条通道的地方）
            如实传入，判据处只读、不猜。
    """
    peer_key, conv = flute_target.state_key(peer, conversation_id, self_agent_id=_self_agent_id())
    _round_peer.set(peer_key)
    _round_conversation.set(conv)
    _round_origin.set(str(origin or "").strip())
    # 回合级出站记录：新回合一律换**新对象** ⇒ 上一回合的记录绝不会被本轮当成自己的
    # （GitHub #358；工具在子上下文里 add 的就是这个对象）。
    _round_outbound_chats.set(set())


def end_round() -> None:
    """清掉本回合的入站归属（回合结束）· Clear the round's inbound attribution."""
    _round_peer.set("")
    _round_conversation.set("")
    _round_origin.set("")
    _round_outbound_chats.set(None)


def round_origin() -> str:
    """本回合的**类型**（``flute`` / ``human`` / 空 = 判不出）· The round's kind.

    🔴 这是「本回合有没有收尾写者」的**唯一读口**（``flute_closure`` 的声明闸读它，
    不另存一份）—— 读到的是**本线程 / 本任务**上下文的那个值，不是别的回合的值。
    """
    return _round_origin.get() or ""


def note_round_feishu_outbound(chat_id: str) -> bool:
    """记「本回合已成功出站到这个飞书会话」（GitHub #358）· Record an egress.

    写点 = 飞书出站**唯一出口** :func:`_feishu_send_id`，且**只在发送成功后**
    （``message_id`` 非空）—— 发送失败**不记** ⇒ final 文本照常投递，不静默吞掉失败。

    只在 **human 回合**记：牧笛回合的回话抑制是 ``suppress_reply`` /
    ``declare_closure`` 那一套，本记录不碰它，也不改它的语义。

    Args:
        chat_id: **真实出站目标** —— ``_feishu_send_id`` 拿到的那个已解析好的
            chat id（``origin`` / ``home`` / ``feishu:`` 前缀都已剥好）；不是拿
            ``target`` 字符串猜的（投递结果 ``SendResult`` 里也没有 chat id 字段）。

    Returns:
        ``True`` —— 已记入本回合记录；``False`` —— 没记（非 human 回合 /
        没有回合边界 / chat_id 为空）。
    """
    chat = str(chat_id or "").strip()
    if not chat:
        return False
    from shepherd import flute_closure

    if round_origin() != flute_closure.ROUND_HUMAN:
        return False
    chats = _round_outbound_chats.get()
    if chats is None:
        return False  # 没有回合边界（直接调用 / 单测）⇒ 不记
    chats.add(chat)
    return True


def round_feishu_outbound_sent(chat_id: str) -> bool:
    """本回合 final 文本是否该被抑制 · Suppress the duplicate final text?

    唯一读口 = ``gateway/core.py::_process_for_profile`` 的 ⑥ Deliver（final 文本
    投递前）。判据 = 该 chat 本回合已由 ``send_message`` 成功发过。

    只在 human 回合成立；判不出 / 牧笛回合 / 没有记录 / 不同 chat ⇒ ``False``
    （照常投递 final 文本）。
    """
    chat = str(chat_id or "").strip()
    if not chat:
        return False
    from shepherd import flute_closure

    if round_origin() != flute_closure.ROUND_HUMAN:
        return False
    chats = _round_outbound_chats.get()
    return bool(chats and chat in chats)



def round_conversation_for(peer: str) -> str:
    """本回合**正在答的对端**是否就是 *peer*；是 ⇒ 返回本回合的会话号，否则空串。

    判据 = 规范键相等（不拿原始写法比 —— 见 ``flute_target`` 文档头）。
    """
    peer_key = flute_target.canonical_target(peer, self_agent_id=_self_agent_id())
    round_peer = _round_peer.get()
    if peer_key and peer_key == round_peer:
        return _round_conversation.get()
    return ""


def round_conversation() -> str:
    """本回合的会话号（判不出 / 非牧笛回合 ⇒ 空串）· Current round's conversation id.

    🔴 **归属校验用**：并发的另一条通道**不会**把自己的会话
    写进本上下文 —— 读到的是本回合的那一个。
    """
    return _round_conversation.get() or ""


def active_conversation(target: str, *, conversation_id: str = "") -> str:
    """该目标的**活跃会话**（出站用）· Active conversation for an egress.

    优先级（与 Hermes v4.7 §①/§② 同序）：

      ① 显式给的那一个（``conversation_id``）—— 调用方知道自己在哪一路（声明 / 回投）
      ② **本回合入站所属会话**（对端一致时）—— 「一个 A2A 会话 = 一个回合」
      ③ 按对端的兜底表（``_conversation_by_target``）—— **会话未知时**才用

    ⚠️ 本函数是「活跃会话」的**唯一读口**：``flute_closure.conversation_for`` 与
    本模块取会话处都走它（不各写一份 —— 两份必然发散）。

    Args:
        target: 对端标识（``agent_id`` / ``display_name`` / ``dm:…`` / 原始 target）。
        conversation_id: 显式会话（空 ⇒ 走 ②③）。

    Returns:
        会话号；三档都取不到 ⇒ 空串（由服务端判，**不发明会话**）。
    """
    explicit = str(conversation_id or "").strip()
    if explicit:
        return explicit
    peer_key = flute_target.canonical_target(target, self_agent_id=_self_agent_id())
    if not peer_key:
        return ""
    round_conv = round_conversation_for(peer_key)
    if round_conv:
        return round_conv
    return _conversation_by_target.get(peer_key, "")


def inbound_type_for(target: str) -> str:
    """该目标**在本会话**最近一条入站的类型 · Last inbound type, conversation-scoped.

    优先级（同上）：① 本回合入站会话下的索引 ② 按对端兜底表（别名匹配）。
    会话未知 ⇒ 兜底 ⇒ 行为与 F7 之前逐字一致（不回归）。

    Args:
        target: 对端标识。

    Returns:
        入站类型（``task`` / ``request`` / ``feedback`` / …）；没有 ⇒ 空串。
    """
    peer_key = flute_target.canonical_target(target, self_agent_id=_self_agent_id())
    if not peer_key:
        return ""
    round_conv = round_conversation_for(peer_key)
    if round_conv:
        typed = _inbound_type_by_conv.get((peer_key, round_conv), "")
        if typed:
            return typed
        # ⚠️ 会话已知但本会话没有记录 ⇒ **不读按对端的兜底**（那是别的会话的类型，
        #    拿它判「对端欠不欠回话」正是错配）。空串 = 判不出 ⇒ 闸不开（少拦不误拦）。
        return ""
    target_aliases = _peer_aliases(target)
    return next(
        (
            msg_type
            for sender, msg_type in _inbound_type_by_sender.items()
            if _peer_aliases(sender) & target_aliases
        ),
        "",
    )


def _get_or_create_conv_id(target: str, msg_type: str) -> str:
    """Return the conversation_id to send with this message.

    task/query/request open a new conversation → generate a fresh id (发起方生成).
    feedback/reply/done/deliver/answer reuse the active conversation for this target
    （F7：**本回合**的会话优先，会话未知才回落按对端的兜底表 —— 见
    :func:`active_conversation`）。
    chat → empty string (no conversation_id, bypasses state machine).
    """
    if msg_type == "chat":
        return ""
    if msg_type in ("task", "query", "request"):
        conv_id = flute_target.new_conversation_id()
        _conversation_by_target[target] = conv_id
        return conv_id
    return active_conversation(target)


def clear_pending_query(target: str, *, conversation_id: str = "") -> bool:
    """清「欠答案」标记 —— **只在答案真的写出之后**调用 · Clear the pending-query mark.

    F5（卡片 t_xxxxxxxx）：``query`` 的欠答标记此前在 ``query → answer`` 强制转换
    时**立即 discard**，而紧接着的闭合型闸**必然**拒绝（``answer`` 是收尾）⇒ 这条
    路径每次都是「先清标记、后拒绝」，破了本模块其他闸门严守的纪律
    （拒绝时一行状态都不改，见 :func:`_send_flute` 的三处注释）。

    现在唯一清除点是**真的写出**：收尾写出成功 ⇒ ``flute_closure.mark_written``
    调本函数。被拒 ⇒ 标记仍在（可见面不撒谎）。

    🔴 F7：标记按**会话**记（同一对端两路 ``query`` 各欠各的答案）。给 ``conversation_id``
    ⇒ 只清那一路；不给（会话未知）⇒ 清该对端的**全部**待答槽（旧行为，兜底）。

    Args:
        target: 对端标识（``agent_id`` / ``display_name`` / ``dm:…`` / 原始 target）
            —— 与出站侧一致，先折成规范键（:func:`flute_target.canonical_target`）。
        conversation_id: 写出的那条收尾所属会话（空 ⇒ 该对端全部槽位）。

    Returns:
        ``True`` = 真的清掉一条；``False`` = 本来就不在等（或键为空）。
    """
    key = flute_target.canonical_target(target, self_agent_id=_self_agent_id())
    if not key:
        return False
    conv = str(conversation_id or "").strip()
    if flute_target.looks_like_conversation_id(conv):
        # 会话已知 ⇒ **只清这一路**（两路各欠各的答案，不许互相撤下）。
        cleared = (key, conv) in _pending_query_reply_by_conv
        _pending_query_reply_by_conv.discard((key, conv))
        # 按对端的兜底槽 = 「该对端还有没有**别的**路在等答案」；没了才撤
        # （兜底槽若留着一条已答完的欠账，会话未知的读侧就会误判「还欠」）。
        if not any(k[0] == key for k in _pending_query_reply_by_conv):
            _pending_query_reply.discard(key)
        return cleared
    # 会话未知 ⇒ 只能按对端解（旧行为）：该对端**全部**待答槽一起撤。
    for k in [k for k in _pending_query_reply_by_conv if k[0] == key]:
        _pending_query_reply_by_conv.discard(k)
    if key not in _pending_query_reply:
        return False
    _pending_query_reply.discard(key)
    return True


def query_awaiting_answer(target: str) -> bool:
    """对端**在本会话**提过 ``query`` 且答案还没写出（「欠答案」）· Pending query in this session.

    F7：会话已知 ⇒ **只认本会话的待答槽** —— 同一对端的**另一路**欠账不该把本条
    类型强制改成 ``answer``（那会让这一路收到一个没人问过的答复）。会话未知
    ⇒ 按对端的兜底槽（旧行为，不回归）。

    Args:
        target: 对端标识（``agent_id`` / ``display_name`` / ``dm:…`` / 原始 target）。

    Returns:
        本会话（或会话未知时的该对端）欠着一条答案 ⇒ ``True``。
    """
    peer_key = flute_target.canonical_target(target, self_agent_id=_self_agent_id())
    if not peer_key:
        return False
    round_conv = round_conversation_for(peer_key)
    if round_conv:
        return (peer_key, round_conv) in _pending_query_reply_by_conv
    return peer_key in _pending_query_reply


# ── F6 · 同因连续拒绝的重试刹车（**回合级**）────────────────────────────
# 证据：`issue_owner_log` id 195–199 —— 同一被拒动作在 **12 秒内重试 5 次**
#（同一 Story、同一 actor），理由全是「分身无派发权」。拒绝文案已写「判据是身份
# 不是参数」，模型仍换着写法重试。
# 判据（机械可保证）：**同一条拒绝因由**在**本回合内连续**出现 ⇒ 第 2 次起附上
# 更强指引（明说重试 / 改参数不会改变结果）。
# 🔴 作用域 = **一个回合**：计数器由回合边界清零（``flute_closure.begin_round``
#    调 :func:`reset_refusal_streaks`）—— **不留长期状态、不跨回合记账**。
_refusal_streak: dict[str, int] = {}


def reset_refusal_streaks() -> None:
    """回合边界清零「同因连续拒绝」计数（作用域 = 一个回合）· Round-scoped reset."""
    _refusal_streak.clear()


def _streak(cause: str) -> int:
    """记一次「同因拒绝」并返回本回合的**连续**次数（1 = 本回合首次）。"""
    key = (cause or "").strip() or "refused"
    count = _refusal_streak.get(key, 0) + 1
    _refusal_streak[key] = count
    return count


def _refusal(cause: str, text: str) -> str:
    """本模块**本地拒绝**的统一出口：第 2 次同因起附更强指引（F6）。

    「同因」= 拒绝的**判据因由**（``closure`` / ``story_missing`` /
    ``authority.create`` / ``authority.dispatch`` / ``intermediate`` /
    ``conversation_missing``）—— 与具体参数无关，所以「换个参数 / 换个 target
    写法再试」同样被计数。

    首次同因拒绝 ⇒ **原样返回**（现有文案逐字不变 ⇒ 不回归）。
    """
    count = _streak(cause)
    if count < 2:
        return text
    return (
        f"{text}\n🔁 本回合同一原因已连续被拒 {count} 次 —— **判据是身份与契约，"
        "不是参数**：重试、改 target 写法、改类型都不会改变结果。"
        "请停止这一类尝试 —— 要么按上面的正确姿势做，要么交回派活方 / 本体。"
    )


_SYSTEM_PATTERNS = [
    "⚠️ Gateway shutting down",
    "⚠️ Gateway restarting",
    "⚠️ Gateway",
    "⚠️ 收到 — 网关关闭",
    "Gateway shutting down —",
]

def _is_system_message(content: str) -> bool:
    """Check if message looks like a system notification, not A2A.

    Returns True if this should NOT be sent via Flute.
    """
    for pattern in _SYSTEM_PATTERNS:
        if pattern in content:
            return True
    return False


def _peer_aliases(value: str) -> set[str]:
    """把对端标识归一成**可比较的别名集**（agent_id ↔ 显示名 ↔ ``dm:`` 形态）.

    ``shepherd:peer-x`` / ``dm:shepherd:peer-x`` / ``peer-x`` 是**同一个对端**的
    三种写法。判据要比得上，否则闸会"看人下菜"漏掉一半。
    """
    raw = (value or "").strip()
    for prefix in ("dm:", "flute:"):
        raw = raw.removeprefix(prefix)
    aliases = {raw} if raw else set()
    if ":" in raw:
        aliases.add(raw.split(":", 1)[1])
    return {a for a in aliases if a}


def _a2a_intermediate_refusal(target: str, effective_type: str) -> str:
    """A2A **只发交付**：对端在等协议回复时，不得给对端发中间消息.

    🔴 铁律：**只发最终交付，绝不发中间进度** —— 过程与详细报告走看板／本地，
    对端通道只承载协议消息（否则对端的会话状态机会被中间消息搅乱，
    对端也分不清"这条是在推进会话还是随口同步"）。

    判据三合一，**缺一不拦**（宁可少拦，不可误拦）：

      ① 本轮**会话来源**是对端（``origin`` = ``flute:<peer>``）—— 人类会话不拦
      ② 对端**在本会话**最近一条入站**欠回话**（``task``/``request``/``feedback``/``reply``）
         —— F7：按**会话**读（:func:`inbound_type_for`），不再拿「最后一条入站」
         （同一对端的另一路会话在等什么，与本条无关）
      ③ 本条类型**不是**该回的协议类型（即 ``chat`` / FYI 之类的中间消息）

    只拦"发给那个正等回复的对端"的消息：发给别人、发给人类、对端本来就不欠回话
    ⇒ **一行都不动**。
    """
    origin = str(get_origin() or "").strip()
    if not origin.startswith("flute:"):
        return ""
    peer = origin.split(":", 1)[1]

    target_aliases = _peer_aliases(target)
    if not (_peer_aliases(peer) & target_aliases):
        return ""

    inbound_type = inbound_type_for(target)
    allowed = _REQUIRED_REPLY_TYPES.get(inbound_type)
    if not allowed or effective_type in allowed:
        return ""

    return (
        f"❌ A2A 只发交付：`{peer}` 正等本轮的 `{'/'.join(allowed)}` 回复，"
        f"而不是 `{effective_type}`（中间进度不进对端通道）。"
        "过程与详细报告走看板／本地，对端只承载协议消息。"
    )


def _http_error_excerpt(exc: Any, *, limit: int = 300) -> str:
    """``urllib.error.HTTPError`` 响应体里的「拒绝原文」摘要（出站拒绝原文可见性）。

    牧笛的拒绝信封形如 ``{"error":…, "reason":"…", "code":…}`` —— ``reason`` 就是那句
    **给发送方模型看的话**（docs/protocol.md §6.3「拒绝时必须给出可读原因」）。
    优先取 ``reason`` / ``error`` / ``message`` / ``msg``；取不到结构化字段时回落
    **原始响应体**；再空则回落 ``<empty body>``。

    旧行为：非 404/409 的失败只回 ``牧笛发送失败 (400)`` —— 拒绝原因被丢掉，
    模型/运维看不出「我违反了哪一条」。
    """
    try:
        raw = exc.read()
    except Exception:  # noqa: BLE001 - 响应体读不到
        return "<empty body>"
    if isinstance(raw, (bytes, bytearray)):
        raw = raw.decode("utf-8", "replace")
    detail = str(raw or "").strip()
    try:
        payload = json.loads(detail)
    except Exception:  # noqa: BLE001 - 非 JSON 响应体
        payload = None
    if isinstance(payload, dict):
        for key in ("reason", "error", "message", "msg"):
            value = payload.get(key)
            if value:
                detail = str(value)
                break
    if not detail:
        return "<empty body>"
    return " ".join(detail.split())[:limit]


async def _handler(
    target: str,
    message: str,
    flute_type: str = "chat",
    story_id: str = "",
    chat_id: str = "",
    text: str = "",
) -> str:
    """Send a message. Use target='flute:xxx' for Flute, or target='feishu:xxx' for Feishu.

    For Flute: target='agent_id' or 'display_name', flute_type=chat/task/feedback/reply/done.
    For Feishu: chat_id + text (legacy params also supported).
    target='origin' / 'home' / 'cron' → auto-route to the conversation's origin.
    """
    # ── origin-based auto-routing (return-to-origin closed loop) ──
    if target in ("origin", "home", "cron"):
        return await _send_to_origin(message, flute_type, story_id)

    # ── Flute routing ──
    # agent_id (contains ':') or 'flute:' prefix → Flute; but NOT 'feishu:' prefix.
    if target and (
        target.startswith("flute:")
        or (":" in target and "/" not in target and not target.startswith("feishu:"))
    ):
        if target.startswith("flute:"):
            target = target.split(":", 1)[1]
        return await _send_flute(target, message, flute_type, story_id)

    # ── Feishu routing ──
    if target and target.startswith("feishu:"):
        target = target.split(":", 1)[1]
    if not chat_id:
        chat_id = target
    if not text and not message:
        return "Error: message is required"
    content = message or text

    # 🔴 唯一出口：与网关出站**同一条**投递层路径（docs/design/gateway.md §8.1 ①）。
    return await _feishu_out(chat_id, content)


async def _send_to_origin(message: str, flute_type: str, story_id: str) -> str:
    """Route a message back to the conversation's origin (return-to-origin).

    - feishu:oc_xxx  → send to that Feishu chat.
    - flute:agent_id → send to that agent via Flute.
    - cron           → send to the profile's home_channel (Feishu).
    """
    origin = get_origin()
    if not origin:
        return "Error: 无来源可回 · No origin to route to (origin is empty)."

    if origin.startswith("feishu:"):
        feishu_chat_id = origin.split(":", 1)[1]
        # 回落分支（origin = 飞书会话）同样走**唯一出口**（docs/design/gateway.md §8.1 ①）：
        # 去向不变，只是补上署名 / 登记 / 形态 / 回落四项。
        msg_id, error = await _feishu_send_id(feishu_chat_id, message)
        if msg_id:
            return f"Message sent to origin feishu. message_id={msg_id}"
        return f"Error sending to origin feishu: {error}"

    if origin.startswith("flute:"):
        agent_id = origin.split(":", 1)[1]
        return await _send_flute(agent_id, message, flute_type, story_id)

    if origin == "cron":
        home = _get_home_channel()
        if not home:
            return "Error: cron origin but no home_channel configured."
        msg_id, error = await _feishu_send_id(home, message)
        if msg_id:
            return f"Message sent to home_channel. message_id={msg_id}"
        return f"Error sending to home_channel: {error}"

    return f"Error: unknown origin '{origin}'."


def _get_home_channel() -> str:
    """Read the profile's Feishu home_channel from profile.yaml.

    Resolved through ``paths.get_profile_config_path`` (``$SHEPHERD_HOME``) rather
    than ``~/.shepherd``: under ``owner_env_scope`` ``HOME`` is switched to the
    owner's home directory, so ``expanduser`` would look at a nonexistent path and
    a cron-origin reply would fail with "no home_channel configured" (#302).
    """
    try:
        import yaml

        from ..paths import get_profile_config_path
        profile = os.environ.get("SHEPHERD_PROFILE", "muyangren")
        path = get_profile_config_path(profile)
        with open(path) as f:
            cfg = yaml.safe_load(f) or {}
        return cfg.get("deployment", {}).get("home_channel", {}).get("feishu_chat_id", "")
    except Exception:
        return ""


def _authority_refusal(effective_type: str, story_id: str) -> str:
    """创建权 / 派发权闸（P0 · 设计 §L2.5）· Creation + dispatch gate for Flute egress.

    「开新会话」在牧笛协议里 = 发起 ``task`` / ``request`` / ``query``
    （:func:`_get_or_create_conv_id` 恰恰在这三类上**生成新的 conv id**）。
    ⇒ 这就是回声链的**入口**：每轮开新 conv ⇒ 每轮的分身都是新的 ⇒
      「单会话回合数」永远达不到上限（设计 §L3 关键修正）。

    两条判据（与 ``story`` 的 create 动作同一套，不另立口径）:

      ① **分身无创建权 / 无开新会话权** —— 落成 ``may_create_story()``：
         分身不得开新会话，本体放行（设计 §L2.5 根治点）
      ② **非所有者无派发权** —— 带 ``story_id`` 时按该 Story 的所有者判
         （``task`` / ``request`` 是派发类；``query`` 只受 ① 管）

    🔴 **本闸不做「target == 唤醒方」的字面比对**（F4 口径 · 卡片 t_xxxxxxxx）：
       设计 §2.2 ③「一个智能体只能回派活方」在**硬约束**（§四 四条：所有权 /
       创建权 / 派发权 / 转让）里的**可执行内容只有**「不得开新会话、不得派发」
       —— 正由上面两条判据落地；它的原话是「不能向第三方**发起新任务**」，
       不是「不能向第三方发任何消息」。
       而 flow 侧**没有**「本回合唤醒来方」这一可靠单一真源：唯一近似物
       ``origin`` 是**透传**的（上游人类发起的 A2A 链 ``origin=feishu:*``），
       上级设计 §9.2 已**明令不得用 origin 判身份** ⇒ 拿它做硬判据必然误伤或误放
       ——**半判据比不判更危险**。
       具体到唯一完全不过闸的 ``chat``：对端在等协议回复时已有**独立**判据
       :func:`_a2a_intermediate_refusal` 拦下；本函数不再重复判「target 该是谁」，
       否则关于 target 的口径会变成两条（本仓反复出现的病）。
       ⇒ 口径 = **注释与代码一致**：本函数只判「开新会话 / 派发」，**不判 target**。

    Returns:
        拒绝文案（回话给模型）；放行 ⇒ ``""``。
    """
    from ..flow import story_owner as owner_model

    opens_conversation = effective_type in ("task", "request", "query")
    if opens_conversation:
        judge = owner_model.may_create_story()
        if not judge.allowed:
            return _refusal(
                "authority.create",
                "❌ 分身无创建权 · incarnation may not open a new conversation: "
                f"{judge.reason}",
            )
    if effective_type in ("task", "request"):
        judge = owner_model.may_dispatch(story_id)
        if not judge.allowed:
            return _refusal(
                "authority.dispatch",
                f"❌ 非所有者无派发权 · not the owner: {judge.reason}",
            )
    return ""


async def _send_flute(target: str, message: str, flute_type: str, story_id: str) -> str:
    """Send a Flute message. A2A state machine authority lives in Flute service."""
    if not target or not message:
        return "错误：target 和 message 都是必填参数"

    # 出站身份走**唯一出口**（真源 §七.1）：uid（已注册）或存量回落 ``shepherd:<profile>``。
    from .. import identity as _identity

    agent_id = _identity.agent_id()
    effective_type = flute_type or "chat"

    # ── 🔑 状态键 = **规范键**（投递归属 · 本卡）────────────────────────────
    # 宿主侧的状态表（story 锚点 / 会话表 / 入站类型 / 「待答」面）**全部按
    # agent_id 记**（适配器入站置位）。出站侧若拿**原始 target** 当键，
    # `display_name` / `dm:<频道号>` 这两种写法就会「登记键 ≠ 解铃键」：
    #   · 会话复用失准（出站按显示名建会话，入站按 agent_id 读 ⇒ 读不到）
    #   · `feedback` 留下的「待答」**永不清除**（解铃腿按入站 `sender` 解）
    # 实现只有一处（`shepherd.flute_target`），适配器腿同调它（不各写一份）。
    # ⚠️ 只换**状态键**：寻址（URL / 信封 `to` / 飞书桥接的名字）仍用原始 target
    #    —— 那是对端的真实收件地址。
    state_key = flute_target.canonical_target(target, self_agent_id=agent_id)

    # v4.1: If the last inbound from this target was a query, force answer.
    # 🔴 F5（卡片 t_xxxxxxxx）：**不在这里 discard** —— 这条路的产物是**收尾**
    #    （``answer ∈ DIRECT_SEND_TYPES``），紧接着的闭合型闸**必然**拒绝 ⇒
    #    原先的「先清标记、后拒绝」破了本模块其他闸门严守的纪律
    #    （拒绝时一行状态都不改）。「欠答案」标记改由**真的写出**清除：
    #    收尾写出成功（``flute_closure.mark_written``）→ :func:`clear_pending_query`。
    if effective_type == "query" and query_awaiting_answer(state_key):
        effective_type = "answer"

    # ── 🚫 闭合型不能直发（投递归属 · 设计 §3.3）──────────────────────────
    # 位置在**归一化之后、任何状态改动之前**：
    #   · 归一化之后 ⇒ query→answer 这条旧路也走到本闸（它产出的正是收尾）
    #   · 状态改动之前 ⇒ 拒绝时**一行状态都不改**（不生成 conv、不落锚点）
    # 判据取**真源**（`shepherd.flute_closure`）—— 本模块不抄一份类型清单。
    from shepherd import flute_closure

    if effective_type in flute_closure.DIRECT_SEND_TYPES:
        return _refusal(
            "closure",
            f"❌ 闭合型 `{effective_type}` 不能直发 —— 收尾只能**声明**"
            "（收尾单一写者：框架在回合边界写出一次，重试同键、可对账）。\n"
            f'请改用 `declare_closure(target="{target}", '
            f'closure_type="{"answer" if effective_type == "answer" else "deliver"}", '
            'body="…")`：多次声明以最后一次为准；不声明 ⇒ 本轮不写，'
            "会话留在未闭合可见面（可查、注入下一轮上下文）。",
        )

    # v4.1: Auto-inherit story_id from inbound task context.
    # 口径与适配器侧 `_STORY_CARRYING_TYPES` 对齐（本卡缺陷 1）：`deliver` 是**交付闭合**
    # 的那一条 —— 它必须**带着 story 锚点走**（对端据此把交付绑回同一条脉络），
    # 而「闭合」本身**不再**清锚点（清理见 `story_anchor` / `forget_story_anchor`）。
    if not story_id and effective_type in ("task", "feedback", "reply", "deliver", "done"):
        inherited = story_anchor(state_key)
        if inherited:
            story_id = inherited

    # v4.1: Filter system messages (gateway shutdown, restart, etc.)
    if _is_system_message(message):
        return _refusal(
            "system_message",
            "❌ 此消息为系统通知，不应通过牧笛发送。Flute 仅用于 A2A Agent 通信。",
        )

    # ── 🚫 类型对齐状态机：缺前提就**直接失败**，不做静默改道（设计 §九）──────
    # 🔴 原行为是「缺 story_id ⇒ 悄悄把类型改成 chat」（v3.2 为防子智能体回声）。
    #    代价是**协议类型被静默换掉**：对端状态机收到的是 chat 而不是
    #    feedback/deliver ⇒ 会话不推进，而**两边都看不到任何错误**。
    #    判据（story-authority §九）：协议类型对齐状态机 ⇒ 类型不符
    #    ⇒ **直接失败 ＋ 明确报错**；要不要改道由调用方**显式**决定（它才知道
    #    自己这一条到底是在推进会话、还是单纯发个通道消息）。
    if effective_type in _STORY_REQUIRED_TYPES and not story_id:
        return _refusal(
            "story_missing",
            f"❌ 类型 `{effective_type}` 需要 story_id（缺 ⇒ 状态机不认）。"
            "本条**不作静默改道**：要么补齐 story_id，"
            '要么显式用 flute_type="chat" 发普通通道消息。',
        )

    # ── 🚫 创建权 / 派发权闸（P0 · 设计 §L2.5）──────────────────────────
    # 🔴 位置在**归一化之后、生成 conv id 之前**：
    #    · 归一化之后 ⇒ 被强制降级成 chat 的那条不触发闸（它本来就不开新会话）
    #    · 生成之前   ⇒ 拒绝时**一行状态都不改**（不留下一个已经开出去的 conv）
    refusal = _authority_refusal(effective_type, story_id)
    if refusal:
        return refusal

    # ── 🚫 A2A 只发交付（铁律）────────────────────────────────────────
    # 对端在等协议回复时，中间消息（chat / FYI）不进对端通道 —— 位置同样在
    # **生成 conv id 之前**：拒绝时一行状态都不改。
    mid_refusal = _a2a_intermediate_refusal(state_key, effective_type)
    if mid_refusal:
        return _refusal("intermediate", mid_refusal)

    # v4.1: conversation_id — generated for task/query (发起方), reused for
    # feedback/reply/done/answer. State machine validation happens in Flute.
    conversation_id = ""
    if effective_type != "chat":
        conversation_id = _get_or_create_conv_id(state_key, effective_type)

    # 🔴 会话内类型**不得无会话发出**：缺 conversation_id 时原行为照发，由对端
    #    状态机拒（现象是"发送失败"，根因却在本地少了一个前提）——同样属「改道 /
    #    把根因推给别人」。这里当场说清楚。
    if effective_type in _CONVERSATION_REQUIRED_TYPES and not conversation_id:
        return _refusal(
            "conversation_missing",
            f"❌ 类型 `{effective_type}` 需要**活跃会话**（缺 conversation_id，"
            "对端状态机会拒）。"
            '改用 flute_type="chat"，或由发起方用 task/request 开一轮。',
        )

    # 出站端点解析**只有一处**（``identity.flute_api_base``：#60 之前这里是模块顶层
    # 写死的 ``FLUTE_ENDPOINT``，任何「牧笛不在本机」的部署出站都打回 localhost）。
    # 🔴 必须**现读**（不是在导入期固化），否则运行时改配置 / 测试 monkeypatch 失效。
    flute_base = _identity.flute_api_base()
    if target.startswith("dm:") or target in ("general", "bug-reports", "task-queue"):
        url = f"{flute_base}/channels/{target}/messages"
        body = {"sender": agent_id, "content": message, "msg_type": effective_type}
    else:
        url = f"{flute_base}/messages/to"
        body = {"from": agent_id, "to": target, "content": message, "type": effective_type}

    if story_id:
        body["story_id"] = story_id
    if conversation_id:
        body["conversation_id"] = conversation_id
    # 幂等键（投递归属 §3.4）：出站带**稳定** msg_id —— 由 `会话 ＋ 类型 ＋ 正文`
    # 派生（不含时钟/随机）⇒ 模型重发 / 框架重投都是**同一把键**，服务端同键只处理
    # 一次（不重复落库 / 不重复投递 / 不重复推进状态）⇒ 重投永远安全。
    # 协议侧字段名 = `msg_id`（真源：`spec/protocol.yaml` 的 `idempotency_key`）。
    body["msg_id"] = flute_closure.stable_msg_id(
        conversation_id or target, effective_type, message
    )
    # v2.1: auto-fill origin from current session source (return-to-origin closed loop).
    _origin = get_origin()
    if _origin:
        body["origin"] = _origin

    try:
        # 出站凭据（真源 §七.2「一律带 Authorization」）：有 agent_key 才带，
        # 无 key 的存量部署保持原行为（本机回环兼容路径仍可用）。
        _headers = {"Content-Type": "application/json"}
        _headers.update(_identity.auth_headers())
        req = urllib.request.Request(url, data=json.dumps(body).encode("utf-8"),
                                     method="POST", headers=_headers)
        with urllib.request.urlopen(req, timeout=10) as resp:
            result = json.loads(resp.read())
            msg_id = result.get("message_id", result.get("id", "unknown"))
            # 提问-作答（异步待答形态）：`feedback` 已发出 ⇒ 该会话标「待答」并可见
            # （对端 `reply` 到达时由适配器 clear_awaiting，下一回合继续）。
            # 只在**发送成功后**标 —— 没发出去就不是「在等」。
            # 🔑 键用 `state_key`（规范键）：解铃腿（适配器入站 `clear_awaiting(sender)`）
            # 按 **agent_id** 解 —— 登记键不折叠时，`display_name` / `dm:` 写法下
            # 「待答」永不清除（可见面变噪声，还会把真实欠账减掉）。
            if effective_type == "feedback":
                flute_closure.note_awaiting(
                    state_key, conversation_id=conversation_id, story_id=story_id
                )
            # v3.2: Bridge to Feishu — summary auto-derived from story title by _feishu_bridge
            bridge_body = {"content": message}
            if story_id:
                bridge_body["story_id"] = story_id
            bridge_to_feishu(bridge_body, target, effective_type)
            return f"牧笛消息已发送 · msg_id={msg_id} → {target}"
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return f"目标 '{target}' 未在牧笛注册"
        # 409 → conversation state machine rejection from Flute
        if e.code == 409:
            try:
                err_body = json.loads(e.read())
                reason = err_body.get("reason", "")
            except Exception:
                reason = ""
            return f"❌ 状态机拒绝: {reason}" if reason else f"牧笛状态机拒绝 ({e.code})"
        # 非 404/409 的失败（含 400）→ 同样带回**拒绝原文**（出站拒绝原文可见性）：
        # 旧行为只回 `牧笛发送失败 (400)`，牧笛那句「给发送方模型看的话」被丢掉
        # （docs/protocol.md §6.3：拒绝信息不是错误码，而是给发送方模型看的一句话）。
        return f"牧笛发送失败 ({e.code}): {_http_error_excerpt(e)}"
    except urllib.error.URLError as e:
        return f"牧笛连接失败: {e.reason}"


send_message: dict[str, Any] = {
    "name": "send_message",
    # ── 动作级策略（工具 × 动作 · docs/design/tool-system.md §5.2）───────
    # 单动作 · 出站（调度类）：汇总回合**放行但要过调用级判据** ——
    # ① ``outbound_target``：看**发给谁**（人类放行 / 其他智能体拒，
    #    见 docs/design/story-authority.md §「对外发送的边界」）。
    "policy": declare(
        tool="send_message",
        sole={
            "risk": RISK_RISKY_WRITE,
            "summary_turn": True,
            "class": CLASS_DISPATCH,
            "turn_rules": ("outbound_target",),
        },
    ),
    "description": (
        "Send a message. Use target='flute:agent_id' for Flute (牧笛) agents, "
        "or target='feishu:chat_id' for Feishu chats. "
        "For Flute: flute_type=chat (FYI), task (multi-round), query (one-shot ask), feedback (ask a question, wait for reply), reply (answer a feedback). "
        "🚫 收尾（deliver / answer / done）**不能用本工具直发**（本地拒绝）—— "
        "用 `declare_closure` 声明，由框架在回合边界写出一次。"
        "Human Feishu round: your FINAL assistant text is auto-delivered to the "
        "current chat — do NOT call send_message(target='origin') just to repeat that "
        "answer. A successful send_message to the same chat in this round suppresses "
        "the duplicate final-text delivery; calling send_message to that chat AGAIN "
        "still sends another message, so do so only to intentionally replace or "
        "supplement it. "
        "人类飞书回合：final 文本会自动投递到当前会话，不要为了重复同一个回答再调 "
        "send_message(target='origin')；同回合成功发到同一 chat 后，重复的 final 文本"
        "投递会被抑制。对同一 chat 再调一次仍会重复发送，除非有意替换/补充。"
        "🚫 Flute iron rule: ONLY send final results, NEVER send intermediate progress "
        "(e.g. 'I will do X', 'running command Y', 'waiting for results'). "
        "Those are LLM internal monologue — the receiver doesn't need them. "
        "Complete your work FIRST, then send the full report."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "target": {
                "type": "string",
                "description": "Target — 'flute:agent_id' for Flute, 'feishu:chat_id' for Feishu, or chat_id directly. "
                "Use target='origin' (or 'home') to auto-route the message back to wherever the "
                "current conversation started (return-to-origin: human Feishu chat / initiating Flute agent / home_channel). "
                "In a human Feishu round the final assistant text is auto-delivered to the current "
                "chat; a successful send to the same chat suppresses that duplicate final delivery "
                "for this round only (another message to the same chat still sends again).",
            },
            "message": {
                "type": "string",
                "description": "The message content to send.",
            },
            "flute_type": {
                "type": "string",
                "enum": ["chat", "task", "feedback", "reply", "deliver", "request", "query", "answer", "done"],
                "description": (
                    "A2A v4.1 Flute message type (状态机约束):\n"
                    "  task     → 分配任务，开启一轮协作（需要 story_id）\n"
                    "  request  → 提出需求，由接收方纳入其调度（不需要 story_id，开新会话）\n"
                    "  feedback → 有疑问，请求对方回复 (上限3次)；发出后本会话标「待答」\n"
                    "  reply    → 明确回答反馈，对方用 deliver 或 feedback 继续\n"
                    "  query    → 一次性咨询，不需要 story_id，对方用 answer 回复一次\n"
                    "  chat     → FYI/通知，不参与状态机\n"
                    "🚫 收尾（deliver / answer / done）：**不能直发** ⇒ 用 declare_closure 声明\n"
                    "完整状态机：\n"
                    "  新对话+story_id → task ｜ 新对话−story_id → request/query/chat\n"
                    "  request → feedback/deliver ｜ task → feedback/deliver\n"
                    "  feedback → reply ｜ reply → deliver/feedback(≤3)\n"
                    "  query → answer ｜ answer/deliver → 不可回复 ｜ chat → 不触发校验\n"
                    "Default: chat. 🚫 Flute iron rule: ONLY send final deliverables — NEVER send intermediate progress."
                ),
                "default": "chat",
            },
            "story_id": {
                "type": "string",
                "description": "Optional Flute Story ID. Bridge auto-derives summary from story title.",
            },
            "chat_id": {
                "type": "string",
                "description": "Legacy: Feishu chat ID.",
            },
            "text": {
                "type": "string",
                "description": "Legacy: message text for Feishu.",
            },
        },
        "required": ["target", "message"],
    },
    "handler": _handler,
}
