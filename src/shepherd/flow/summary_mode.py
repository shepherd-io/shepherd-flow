"""汇总回合 · Summarise turn —— 唤醒本体 ⇒ 只总结、不执行（见 docs/design/story-authority.md）.

卡片 · Card: ``TASK-0007``（P2 · 汇总模式 + 工具集收窄）
         ``TASK-0016``（汇总**回合**生命周期：四条退出路径 + 调度类放行）

── 术语 · Terminology（见 docs/design/story-authority.md）──────────────────────────────

    「汇总**模式**」→「汇总**回合**」（Summarise Turn）

理由：它是**一次性的临时态**，不是**长期身份**。叫「模式」容易**忘记退出**
—— 而「本体被粘在汇总状态里」正是本次回声问题的机制之一；叫「回合」则
**结束时天然要清理**（生命周期：`被唤醒 → 进入汇总回合 → 汇总 → 汇报 → 松手`）。

⚠️ 已经用「模式」命名的**标识符 / 模块名 / locale 键不推翻**（对外行为与既有接线
   逐字不变）；但**注释 / 常量 / 日志文案**一律按语义 = **回合**书写。

## 一、为什么需要它（第一性判据）· Why

设计判据（见 docs/design/story-authority.md）：

    本体被唤醒，是因为**有结果要处理**，而不是因为**有活要干**。

⇒ 本体的职责收敛为三件：**收敛 / 决策 / 对外唯一出口**。
⇒ 🔴 而本次混乱的机制来源恰恰是：**唤醒本体时，它把「信息」当成了「新任务」**
   —— 于是它自己下场执行（「本体抢活」）。

## 二、为什么是**结构性手段**（本模块的核心）· Structural, not prompt-level

设计原文（见 docs/design/story-authority.md）：**「不是叫它别做，而是让它做不了」**。

⇒ 汇总回合内**工具集收窄**（唯一可靠的做法）—— 🔴 **按「动作性质」分，不是一刀切**
（P2.5 修订 A）：**不执行，但可调度**。

    不给：``write_file`` ／ ``terminal`` ／ 改代码 ／ 派发**新**任务 ／ Story 创建
    只给：**读 ＋ 汇报 ＋ 调度**（调度 = 给**已有的、自己拥有的** Story 派活）

🔴 **收窄 = 白名单（fail-closed）**，不是黑名单：没被显式判成「读 / 汇报 / 调度」的
   工具一律**不给**。理由：黑名单只能拦住**已经想到**的那几个动作；新增一个会写盘的
   工具时，黑名单**静默放行**它 —— 那正是「不是真防线，只是提醒」。白名单反过来：
   新工具默认进不来，要进必须**显式分类**（一次有意识的决定）。

🔴 **附加约束要看参数**（光看工具名拦不住 —— 见 docs/design/story-authority.md）：

   · **出站类**（``send_message``）⇒ 判**目标通道**：发给**人类**放行、
     发给**其他智能体**拒（含任意类型，含 ``chat``）—— 见 :func:`allows_outbound`。
     ⚠️ 旧口径（「带上一张自己拥有的 Story 就放行」）放行的正是「发往通信服务」
     那条旁路，**已废**。
   · **调度类**（``story_flow`` 的 advance / complete）⇒ 必须绑定「已有的、
     自己拥有的 Story」（:func:`dispatch_binding`）。

## 二·五、回合必须有**明确的结束时刻** · The turn must end（见 docs/design/story-authority.md）

🔴 没有退出路径 ⇒ 本体**永远待在被限制的状态里**。四条退出路径（全都要实现）：

    ① 🔴 人类开口            ⇒ **立即退出**（第一路径：人类的话永远是新话题）
    ② 🔴 汇报发出            ⇒ 标记「本轮完成」，**不立即退出**（留追问窗口）
    ③ 🟡 超时（默认 5 分钟无新消息，可配）⇒ 退出
    ④ 🟡 Story 归档 / 交付完成 ⇒ 退出

**优先级**：**人类的指令 ＞ 分身的催 ＞ 常规入站**。⇒ 回合开着时收到**催** ⇒
**可调度、不执行**（还是收窄，但调度类放着）；一旦**人类同时开口** ⇒ **人类优先**
（回合立即结束，回到常规身份 —— 人类追问**不受**汇总限制）。

⚠️ 回合态**只影响「本次 run 的可用工具集」**，不产生任何新的对外行为：人类消息 /
   分身回复 / 飞书投递 / 定时结论**逐字不变**（见 docs/design/story-authority.md）。

## 三、判据是**框架载荷**，不是模型自述 · Framework payload, not self-report

「这条入站是不是一次唤醒本体」由**框架**在**产出这条消息时**写在载荷上
（``WAKE_KEY``）—— 与 ``_flute_original`` 同一形态、同一处置位：都是
「这条消息**从哪来**」的进程级事实。模型改不了它（它不在提示词里，也不在工具参数里）。

⇒ 因此本模块**不认识**任何渠道 / 实例 / 绝对路径：判据只看 ``raw_payload`` 里
   有没有那个框架键。

## 四、可开关 / 可摘除 · Toggleable（硬约束）

两个开关**各自独立**（见 docs/design/story-authority.md）：

    ``flow.summary_mode.enabled``       总开关（关 ⇒ 不标记、不注入、不收窄）
    ``flow.summary_mode.narrow_tools``  只关「工具集收窄」而**保留**上下文标记
                                        （软约束与硬约束分开试的对照通道）

🔴 关闭语义 = **完全回到接线前**：``set_policy(None)`` ⇒ ``get_schemas()``
   与 ``execute()`` 逐字回到现状（工具集**逐字相同**）。

## 五、与既有实现的衔接 · Relation to P94 / P0

- ✅ 分身结束回注本体机制（既有）已实现「把结论送回本体」—— **本模块不推翻它**，
  只在**唤醒本体的那一刻**把它切成汇总回合（见 docs/design/story-authority.md）。
- ✅ Story 所有者模型（既有）已实现「非所有者无派发权」—— 本模块是**第二道**：
  即便所有者是本体，本体在**接收者态**也不下场执行（见 docs/design/story-authority.md）。

Design: 见 docs/design/story-authority.md
"""

from __future__ import annotations

import datetime
import logging
import threading
import time
from collections import deque
from typing import Any, Iterable

logger = logging.getLogger(__name__)

# ══════════════════════════════════════════════════════════════════════
# 开关 · Toggles（默认值只写在 ``config_loader.DEFAULT_CONFIG``）
# ══════════════════════════════════════════════════════════════════════

#: 总开关 · Master toggle —— 关 ⇒ 回到接线前（不标记 / 不注入 / 不收窄）
CONFIG_FLAG = "flow.summary_mode.enabled"

#: 工具集收窄开关（**可单独关**）· Toolset narrowing, independently togglable.
#: 关掉它 ⇒ **保留**上下文标记（软约束），但工具集不再收窄（回到现状）。
#: 为什么分成两个开关：「标记」与「收窄」是**两种强度的手段**，出问题时能只退
#: 一半（仍然提醒「只总结不执行」，只是不再物理拦住）—— 退一步而不是全退。
NARROW_FLAG = "flow.summary_mode.narrow_tools"

#: 回合超时（秒）· Turn idle timeout, in seconds（见 docs/design/story-authority.md）
#: 「5 分钟无新消息 ⇒ 退出」—— 🔴 **阈值可配**（数字可以拍，行为不能拍）。
#: ⚠️ 默认值**只写在** ``config_loader.DEFAULT_CONFIG``（单一真源）；本模块只
#: 负责读，另有一个**读取失败时的兜底**（见 :data:`TURN_TIMEOUT_FALLBACK_SECONDS`）。
TURN_TIMEOUT_FLAG = "flow.summary_mode.turn_timeout_seconds"

#: 超时读取失败时的兜底（**不是默认值真源**，只是「读不到时别把回合变成永不过期」）
TURN_TIMEOUT_FALLBACK_SECONDS: float = 300.0

#: 框架载荷键 · Framework payload key（模型改不了 ⇒ 判据不可伪造）
#: 与 ``_flute_original`` 同层：写在**框架产出的**入站载荷里，读方只看它。
WAKE_KEY = "_summary_wake"

#: 载荷里 ``source`` 的取值（目前只有一种：分身结论回注唤醒）
WAKE_SOURCE_HANDOFF = "handoff"


def _flag(path: str, agent: str = "") -> bool:
    """读一个开关（现读不缓存）· Read one flag, never cached.

    读取失败 ⇒ **按默认「开」处理**（与 ``flow.avatar.handoff_enabled`` 同一纪律）：
    开关自己坏掉**不该静默地把功能关掉** —— 那是另一种静默失败。
    """
    try:
        from shepherd.config_loader import load_feature_flag

        return bool(load_feature_flag(path, agent=agent or ""))
    except Exception as exc:  # noqa: BLE001 - 开关读取绝不拖垮消息处理
        logger.warning(
            "汇总回合开关读取失败（%s agent=%s）⇒ 按默认「开」处理: %s",
            path, agent or "-", exc,
        )
        return True


def enabled(agent: str = "") -> bool:
    """汇总回合总开关（配置键 ``flow.summary_mode.enabled``）· Is the summarise turn on?（现读，不缓存）"""
    return _flag(CONFIG_FLAG, agent)


def narrow_tools_enabled(agent: str = "") -> bool:
    """工具集收窄是否启用 · Is toolset narrowing enabled?（现读，不缓存）

    读取失败 ⇒ 按「开」处理（同 :func:`enabled` 的纪律）。
    """
    return _flag(NARROW_FLAG, agent)


def turn_timeout_seconds(agent: str = "") -> float:
    """回合超时（秒）· Turn idle timeout（见 docs/design/story-authority.md）.

    返回 ``> 0`` 的秒数；**读取失败 / 值非法 ⇒ 兜底 300s**：

    - 读不到就让回合**永不过期** = 把「永远待机」这个 bug 请回来（最坏的失败方向）
    - 读到一个非法值（``0`` / 负数 / 非数字）⇒ 同样兜底 + 告警（绝不静默按「永不过期」）
    """
    try:
        from shepherd.config_loader import load_config_value

        raw = load_config_value(TURN_TIMEOUT_FLAG, agent=agent or "")
        value = float(raw)
        if value <= 0:
            raise ValueError(f"must be > 0, got {raw!r}")
        return value
    except Exception as exc:  # noqa: BLE001 - 读不到 ⇒ 兜底（回到 5 分钟）
        logger.warning(
            "汇总回合超时读取失败（%s agent=%s）⇒ 兜底 %ss: %s",
            TURN_TIMEOUT_FLAG, agent or "-", TURN_TIMEOUT_FALLBACK_SECONDS, exc,
        )
        return TURN_TIMEOUT_FALLBACK_SECONDS


# ══════════════════════════════════════════════════════════════════════
# 判据 · The criterion（框架载荷，不是模型自述）
# ══════════════════════════════════════════════════════════════════════

def wake_from_payload(raw: Any) -> dict:
    """本条入站是否是一次「唤醒本体」· Is this inbound a host wake-up?

    判据 = **框架写在载荷上的标记**（``WAKE_KEY``）。写方**只有一处**
    （``gateway/run_feishu.py::_synthetic_handoff_event``，分身结论回注时），
    读方只看载荷 ⇒ 模型、工具参数、提示词都影响不了它。

    Args:
        raw: 入站原始载荷（``InboundMessage.raw_payload`` 或飞书 raw dict）。

    Returns:
        唤醒载荷（含 ``source`` / ``id`` / ``by`` / ``anchor`` 等审计事实）；
        **不是唤醒** ⇒ ``{}``（空 dict = 不是 —— 与 ``_flute_original`` 同款）。
    """
    if not isinstance(raw, dict):
        return {}
    wake = raw.get(WAKE_KEY)
    return wake if isinstance(wake, dict) else {}


def mark_wake(
    raw: dict,
    *,
    source: str = WAKE_SOURCE_HANDOFF,
    wake_id: Any = "",
    by: str = "",
    anchor_kind: str = "",
    anchor: str = "",
) -> dict:
    """在**框架产出的**入站载荷上打「唤醒本体」标记 · Mark a framework-made inbound.

    🔴 **写点唯一**（同「回注调用点唯一」的纪律）：只由框架在**造这条消息**时调用。
    模型侧没有任何通道能写它 —— 否则这个判据就退化成「模型自述」。

    Returns:
        写进载荷的标记 dict（测试与留痕用）。
    """
    mark = {
        "source": source or WAKE_SOURCE_HANDOFF,
        "id": wake_id if wake_id is not None else "",
        "by": str(by or ""),
        "anchor_kind": str(anchor_kind or ""),
        "anchor": str(anchor or ""),
    }
    if isinstance(raw, dict):
        raw[WAKE_KEY] = mark
    return mark


def describe_wake(mark: dict) -> str:
    """唤醒标记的一行摘要（日志 / 留痕用）· One-line summary of a wake mark."""
    if not mark:
        return "-"
    parts = [
        f"source={mark.get('source') or '-'}",
        f"id={mark.get('id') or '-'}",
        f"by={mark.get('by') or '-'}",
        f"anchor={mark.get('anchor_kind') or '-'}:{mark.get('anchor') or '-'}",
    ]
    return " ".join(parts)


# ══════════════════════════════════════════════════════════════════════
# 工具分类 · Tool classification（白名单 · fail-closed allow-list）
# ══════════════════════════════════════════════════════════════════════
#
# 设计原文：**只给：读 ＋ 汇报类**。
# 显式分类是**有意识的决定**：新增工具默认进不来 ⇒ 必须有人来分类它。

#: 读类 · READ —— 只读、不改状态、不对外发起
READ_TOOLS: frozenset[str] = frozenset({
    "read_file",        # 读文件
    "search_files",     # 搜索文件内容 / 名字
    "db_query",         # 只读查询运行库
    "web_search",       # 联网读取（只读）
    "list_flute_agents",# 看对端名录（只读）
    "project_list",     # 列项目（只读）
})

#: 汇报类 · REPORT —— 产出**信息流**（不是动作流）
#:
#: ``write_signal`` 是「向共享层写**信号**供其它本体感知」⇒ 语义是**信息**
#: （见 docs/design/story-authority.md），不是派发（它不产生 task / 不产生新会话）。
#: 这正是本体在汇总回合内**该做**的事：把收敛到的结论落成可感知的事实。
REPORT_TOOLS: frozenset[str] = frozenset({
    "write_signal",
})

#: 调度类 · DISPATCH —— **本体的活**（见 docs/design/story-authority.md）
#:
#:     ✅ 允「调度类」：**给自己拥有的、已存在的 Story 派活** ⇒ 因为这是本体的活
#:
#: 只有三个工具在语义上确凿属于「派活 / 推进」：``send_message``（出站）、
#: ``story_flow`` 的 advance / complete（推进与完成 —— 它们自己的模块口径就是
#: 「Advancing a Story is a dispatch action; only the owner (a host) may do it」，
#: 且各自内部仍过 ``story_owner.may_dispatch``）。
#:
#: 🔴 **调用级判据在 Flute-4 分成两半**（设计 §「对外发送的边界」）：
#:    · ``send_message`` ⇒ 判**目标通道**（:func:`allows_outbound`）：人类放行、
#:      其他智能体拒 —— 「带上一张自己拥有的 Story 就放行」的旧口径**已废**
#:      （它放行的恰好是「发往通信服务」那条旁路）。
#:    · ``story_flow`` 的 advance / complete ⇒ 仍判 :func:`dispatch_binding`
#:      （必须绑定「已有的、自己拥有的 Story」）。
#:
#: ⚠️ **血泪教训（早前修复）**：这里曾写作 ``story_phase`` —— 那是**文件名**，
#:    **不是注册名**（``tools/story_phase.py`` 注册出来的是 ``story_advance`` /
#:    ``story_complete``；两者现已被 §3.4 合并成 ``story_flow`` 一个注册名 ——
#:    同一条规则继续适用：**白名单里的名字必须与注册表逐字对齐**，改名 / 合并
#:    同样是漂移来源）。字面量写错 ⇒ 失败方向是**静默**的：真正该放行的调度
#:    工具被 fail-closed 挡在门外，而拒绝文案又把那个不存在的名字当作「本轮可用」
#:    列给模型（诱导它去调幻觉工具）。⇒ 由 :func:`allowlist_not_registered` 把它
#:    变成**可断言的事实**（测试 / 取证脚本直接调）。
DISPATCH_TOOLS: frozenset[str] = frozenset({
    "send_message",
    # ``story_flow``（advance / complete）**不在**这里 —— §3.4 合并后整条工具进
    # 执行类，见 ``EXECUTION_TOOLS`` 的口径说明；:func:`dispatch_binding`（调用级
    # 判据）保留在位：产品若要放回名字级白名单即可启用。
})

#: 汇总回合允许的工具集（读 ∪ 汇报 ∪ 调度）· The allow-list (fail-closed).
SUMMARY_ALLOWED: frozenset[str] = READ_TOOLS | REPORT_TOOLS | DISPATCH_TOOLS


def allowlist_not_registered(registered: Iterable[str]) -> set[str]:
    """白名单里**根本不是真工具**的名字 · Allow-list names nobody registers.

    🔴 为什么要这个守卫：白名单是**字面量**（人写），工具名来自**注册表**（代码
    注册）。两边一旦漂移，失败方向是**静默的**：

      - 真工具被 fail-closed 挡在门外（**该放行的没放行** —— 设计说「可调度」，
        实际调不动，而且没人会收到告警）
      - 拒绝文案还把那个不存在的名字当「本轮可用」列给模型（诱导它调幻觉工具）

    本卡（TASK-0016）实际踩到过：白名单里写的是 ``story_phase``（**文件名**），
    注册名是 ``story_advance`` / ``story_complete``（两者现已被 §3.4 合并为
    ``story_flow`` —— 同一条漂移规则继续适用）。⇒ 把「漂移」变成**可断言的
    事实**：测试与取证脚本都调它，返回非空即失败。

    Args:
        registered: 真注册表里的工具名（如 ``registry._tools`` / ``get_schemas()``）。

    Returns:
        白名单中**不在** ``registered`` 里的名字集合；空集 = 两边一致。
    """
    known = {str(n) for n in registered}
    return {str(n) for n in SUMMARY_ALLOWED if str(n) not in known}


# ══════════════════════════════════════════════════════════════════════
# 对外发送的边界 · Outbound boundary —— **按「目标通道」分，不按工具名**
# ══════════════════════════════════════════════════════════════════════
#
# 设计原文（见 docs/design/story-authority.md 第六节「对外发送的边界」）：
#
#     ✅ 允许：发往 **home channel**（面向**人类**的汇报）
#     ❌ 禁止：经**通信服务**发往**其他智能体**
#         —— 含**任意消息类型**（task / request / query / feedback / reply /
#            deliver / **chat**）；🔴 **不得因「chat 不参与状态机」而绕过**
#
# ⇒ **判据：看「发给谁」，不看「用哪个工具」。** 同一个发送工具，
#    目标是**人类** ⇒ **放行**；目标是**其他智能体** ⇒ **拒绝**。
#
# ⚠️ **本卡修复的正是「按工具名判定」这个错**（Flute-4）：旧判据把
#    ``send_message`` 整体算作「调度类」，再拿「有没有绑 story_id」当附加约束
#    ⇒ 只要**带上一张合法的、自己拥有的 Story**，**发往通信服务（另一个智能体）
#    也照样放行**。于是「本体被唤醒后仍在与其他智能体通信」这条旁路一直开着。
#    ⇒ 现在只认**目标通道**：Story 绑定与否**不再**决定「能不能发」，
#    只决定「发给人类时报的是哪条 Story 的进展」。
#
# 🔴 **fail-closed**：判不出目标通道（来源探针坏掉 / 目标形态不认识）⇒ **拒**。

#: 通道类别 · Channel kind（``target_channel`` 的取值域）
CHANNEL_HUMAN = "human"    # 面向人类的汇报：human Feishu chat / home channel
CHANNEL_AGENT = "agent"    # 经通信服务（牧笛）发往**其他智能体**
CHANNEL_UNKNOWN = ""       # 判不出来 ⇒ 拒（fail-closed）

#: 目标为「自动回到来源」的别名 · Origin aliases（工具里由 ``_send_to_origin`` 解析）
ORIGIN_ALIASES: frozenset[str] = frozenset({"origin", "home", "cron"})

#: 牧笛**频道**名（无 ``:`` 的网络通道 —— 与工具的路由表同源，见
#: ``tools/send_message._send_flute`` / ``flute_adapter.channels``）
FLUTE_CHANNELS: frozenset[str] = frozenset({
    "general", "bug-reports", "task-queue",
})

#: 出站类工具（**调用级**按目标通道判）· Outbound tools — judged by destination.
OUTBOUND_TOOLS: frozenset[str] = frozenset({"send_message"})

#: 拒绝归因（回话文案按它选键；留痕也按它筛）
REASON_OUTBOUND_PEER = "outbound-peer-channel"        # 目标是**其他智能体**
REASON_OUTBOUND_UNKNOWN = "outbound-unknown-channel"  # 目标通道**判不出来**


def _origin_channel() -> tuple[str, str]:
    """``target='origin'`` 到底回到哪儿 · Where does an origin-bound send land?

    🔴 判据与 :func:`shepherd.tools.send_message._send_to_origin` **同一真源**
    （那里读的是同一个 ``origin``），这里只是**在发之前**先问一句「落点是人类还是对端」。

    返回 ``(channel, detail)``；探针坏掉 / 来源为空 ⇒ :data:`CHANNEL_UNKNOWN`
    （**fail-closed**：判不出来就当作「不是给人类的」）。
    """
    try:
        from shepherd.origin import get_origin

        origin = str(get_origin() or "").strip()
    except Exception as exc:  # noqa: BLE001 - 探针坏掉 ⇒ 判不出来 ⇒ 拒
        logger.warning("汇总回合：来源探针失败（按「不放行」处理）: %s", exc)
        return CHANNEL_UNKNOWN, "origin-probe-failed"
    if origin.startswith("flute:"):
        return CHANNEL_AGENT, origin
    if origin.startswith("feishu:") and origin.split(":", 1)[1].strip():
        return CHANNEL_HUMAN, origin
    if origin == "cron":
        return CHANNEL_HUMAN, origin  # 定时来源 ⇒ 落 home channel（人类看得见）
    return CHANNEL_UNKNOWN, origin or "no-origin"


def target_channel(params: Any) -> tuple[str, str]:
    """这条出站**发给谁** · Who is this outbound addressed to? → ``(channel, detail)``.

    只看**目标通道**，不看工具名、不看消息类型（见 docs/design/story-authority.md 第六节）：

      - ``feishu:<chat_id>`` ⇒ **人类**（飞书会话）
      - ``origin`` / ``home`` / ``cron`` ⇒ 按**来源**判（:func:`_origin_channel`）
      - ``flute:<agent_id>`` / ``dm:…`` / ``<platform>:<agent>`` / 牧笛频道名 ⇒ **其他智能体**
      - 其余（裸名 —— 通道形态判不出来）⇒ :data:`CHANNEL_UNKNOWN`

    ⚠️ **裸名为什么不直接算人类**：工具的路由表里「无 ``:``」会走飞书，但**同一串
       字符也可能是牧笛的 display_name**（每个通道一条路由，判不出「发给谁」）。
       判不出 ⇒ **fail-closed**（拒），拒绝文案会让模型改写成 ``feishu:<chat_id>``
       或 ``origin`` —— 一次说清，不留「猜中的放行」。
    """
    target = ""
    if isinstance(params, dict):
        target = str(params.get("target") or "").strip()
    if not target:
        return CHANNEL_UNKNOWN, "no-target"
    if target.startswith("feishu:"):
        return (CHANNEL_HUMAN, target) if target.split(":", 1)[1].strip() else (
            CHANNEL_UNKNOWN, "empty-feishu-id",
        )
    if target.startswith("flute:"):
        return (CHANNEL_AGENT, target) if target.split(":", 1)[1].strip() else (
            CHANNEL_UNKNOWN, "empty-flute-id",
        )
    if ":" in target and "/" not in target:
        # agent_id（``shepherd:<profile>``）或 ``dm:<…>`` 频道 —— 与工具路由同一判据
        return CHANNEL_AGENT, target
    if target in FLUTE_CHANNELS:
        return CHANNEL_AGENT, target
    if target in ORIGIN_ALIASES:
        return _origin_channel()
    return CHANNEL_UNKNOWN, target


def allows_outbound(params: Any) -> tuple[bool, str]:
    """出站判定的**唯一入口**（按目标通道分）· The outbound rule → ``(ok, reason)``.

    ✅ 人类 ⇒ 放行 ／ ❌ 其他智能体 ⇒ 拒（**含 ``chat``**）／ 判不出来 ⇒ 拒（fail-closed）。
    """
    channel, _detail = target_channel(params)
    if channel == CHANNEL_HUMAN:
        return True, ""
    if channel == CHANNEL_AGENT:
        return False, REASON_OUTBOUND_PEER
    return False, REASON_OUTBOUND_UNKNOWN


#: 执行类（**明确不给**）· Execution tools — deliberately not granted。
#: 只用于「拒绝文案更准确 + 取证可读」：白名单本来就把它们挡在外面（fail-closed），
#: 列出名字是为了让拒绝的归因说得具体（「执行是分身的活」而不是「未知工具」）。
EXECUTION_TOOLS: frozenset[str] = frozenset({
    "write_file",     # 写盘
    "patch",          # 改代码
    "terminal",       # 跑命令
    "skill_manage",   # 改 / 建技能
    # ``skill`` 是**五动作合并工具**（§3.4）：view/list 是读，create/patch/archive
    # 是共享层发布 ⇒ 工具**整体**进执行类（整个工具在汇总回合收窄）。
    # 为什么不做动作级放行：本模块是**名字级 fail-closed 白名单**，让一个含写动作
    # 的工具按名字进白名单，等于把「能不能写」交给调用级钩子兜底 —— 判错的方向是
    # **静默放行一次共享层写**。合并工具的代价是读动作一并失去（保守方向的代价），
    # 汇总回合的工作是「收敛 + 汇报」，不需要读技能。
    # ``skill`` is a merged five-action tool: view/list read, create/patch/archive
    # publish to L2 ⇒ the whole tool is execution-class (narrowed in this turn).
    # Action-level allowance would put a writing tool on the name-level allow-list
    # and let the call hook decide — the wrong direction is a silent L2 write.
    "skill",
    "cron",           # 建定时任务
    "project_create", # 建项目
    # 🔴 §3.4 合并（12 个逐动词需求工具 → story / story_flow）后**整个工具**进执行类 ——
    # 与上面 ``skill`` 同一条口径：本模块是**名字级 fail-closed 白名单**，「一个工具
    # 里既有读又有写」不能让整条工具按名字放行，把「能不能写」交给调用级钩子兜底。
    # 合并的代价（保守方向的代价，有意接受）：
    #   · ``story``      读动作（list / view / owner-view）与写动作（create / bind /
    #                    flow_bind / owner-transfer）**一并**失去；其中 create 本来
    #                    就在排除之列（建新 Story = 开新话题，本体的活也不在本轮）。
    #   · ``story_flow`` 汇报动作（progress，本来就刻意排除）+ 调度动作（advance /
    #                    complete）一并失去 —— 这是**真实的能力收窄**：设计里
    #                    「✅ 允调度类」在汇总回合内不再覆盖「推进 / 完成」。
    #                    要把它拿回来必须让策略接口支持**动作级**判定（另开卡），
    #                    不能靠把含写动作的工具按名字放行。
    # Whole-tool narrowing for both merged story tools, mirroring the ``skill``
    # precedent above: the wrong failure direction would be a silent write.
    "story",
    "story_flow",
    "todo",           # 排自己的活
})

#: ⚠️ **刻意排除**（名字像汇报、实质是动作流）· Deliberately excluded.
#: ``story_flow`` 的 progress 动作名字是「汇报进度」，但它落 ``progress_log``
#: **并** ``update_task_status`` 改任务状态 ⇒ 语义是**动作流**（改状态），不是信息流。
#: 汇总回合内改被分身执行着的任务状态，正是设计里说的「在中间插一脚」。
#: 它留在白名单之外 ⇒ 收窄（fail-closed 的直接后果，不是特例）。
#: （§3.4 合并后 ``story_progress`` 成了 ``story_flow`` 的一个动作 —— 该动作随
#: 整个工具进执行类，见下面 ``EXECUTION_TOOLS`` 的合并口径说明。）
EXCLUDED_DESPITE_NAME: frozenset[str] = frozenset({"story_flow"})

#: 拒绝理由的一行归因（按工具名 → 类别），用于留痕可读
_CATEGORY_HINTS: dict[str, str] = {
    "write_file": "write-to-disk",
    "patch": "write-to-disk",
    "terminal": "execute-command",
    "send_message": "dispatch-outbound",
    "skill_manage": "write-to-disk",
    # 合并工具的超集归因：读（view/list）与发布（create/patch/archive）同一名字
    "skill": "read-or-publish-skill",
    "cron": "create-scheduled-work",
    "project_create": "create-project",
    "story": "read-or-write-story",     # 六动作合并：读(list/view/owner-view) + 写(create/bind/flow_bind/owner-transfer)
    "story_flow": "report-or-dispatch",  # 三动作合并：改状态(progress) + 调度(advance/complete)
    "todo": "work-planning",
}


def tool_category(name: str) -> str:
    """工具在汇总回合内的类别（读 / 汇报 / 调度 / 执行归因）· Category in this turn.

    取值优先级：读 / 汇报 / 调度（白名单三类）→ **具体归因**（``_CATEGORY_HINTS``，
    如 ``write-to-disk`` —— 比一个笼统的类名更能让模型改道）→ ``execute``
    （执行类但没登记具体归因）→ ``narrowed``（未知 / 新增工具）。

    ⚠️ :data:`EXECUTION_TOOLS` 承担两件事：① **显式登记「执行类」**（守卫断言：
       执行类与白名单**永不相交**）② 无具体归因时的兜底类别名 —— 它**不是**拦截器
       （拦截是白名单的职责，fail-closed）。
    """
    if name in READ_TOOLS:
        return "read"
    if name in REPORT_TOOLS:
        return "report"
    if name in DISPATCH_TOOLS:
        return "dispatch"
    if name in _CATEGORY_HINTS:
        return _CATEGORY_HINTS[name]
    if name in EXECUTION_TOOLS:
        return "execute"
    return "narrowed"


# ══════════════════════════════════════════════════════════════════════
# 留痕 · Durable-ish trail（被拒的动作必须可发现）
# ══════════════════════════════════════════════════════════════════════
#
# 拒绝**绝不能静默**：静默拒绝 = 模型以为做成了（最坏的一类失败）。
# 四个留痕面：
#   ① 返回给模型的拒绝文案（它当轮就知道「这条走不通」）
#   ② 进程日志（stderr，运维可见）
#   ③ 工具审计（``audit.db``，``approved=False``，可筛可回放）
#   ④ 本模块的有界环形记录（测试 / 取证脚本可直接读）

#: 环形记录容量（**有界**：取证不是日志系统，不该无界增长）
_TRAIL_LIMIT = 200
_trail: deque[dict] = deque(maxlen=_TRAIL_LIMIT)
_trail_lock = threading.Lock()


def record_refusal(
    tool_name: str,
    *,
    reason: str = "",
    wake: dict | None = None,
    params: Any = None,
) -> dict:
    """记录一次「汇总回合内被收窄」的工具调用 · Record one narrowed-away call.

    Returns:
        写进环形记录的那一行（调用方可直接打印 / 断言）。
    """
    row = {
        "tool": str(tool_name or ""),
        "category": tool_category(tool_name),
        "reason": str(reason or ""),
        "wake": dict(wake or {}),
        "params_preview": _preview(params),
    }
    with _trail_lock:
        _trail.append(row)
    logger.warning(
        "汇总回合：工具 %s 已收窄（category=%s reason=%s）· summarise turn narrowed "
        "this tool away: %s",
        tool_name, row["category"], row["reason"] or "-", describe_wake(row["wake"]),
    )
    return row


def _preview(value: Any, limit: int = 200) -> str:
    """参数预览（**只留形状，不留内容**：收窄记录不该变成第二份数据副本）."""
    try:
        import json

        text = json.dumps(value, ensure_ascii=False, default=str)
    except Exception:  # noqa: BLE001 - 预览失败绝不拖垮拒绝路径
        text = repr(value)
    return text if len(text) <= limit else text[:limit] + "…"


def refusals() -> list[dict]:
    """本次进程内「被收窄」的记录（环形、有界）· In-process narrowing trail."""
    with _trail_lock:
        return list(_trail)


def clear_refusals() -> None:
    """清空环形记录（测试 / 取证的显式起点）· Clear the in-process trail."""
    with _trail_lock:
        _trail.clear()


# ══════════════════════════════════════════════════════════════════════
# 二·七、回合生命周期 · Turn lifecycle（见 docs/design/story-authority.md）
# ══════════════════════════════════════════════════════════════════════
#
# 「回合」= **一次性的临时态**，不是长期身份。它必须**有明确的结束时刻**：
#
#     被唤醒 → 进入汇总回合 → 汇总 → 汇报 → 松手
#
# 四条退出路径（见 docs/design/story-authority.md）：
#
#   ① 🔴 人类开口             ⇒ **立即退出**（第一路径：人类的话永远是新话题）
#   ② 🔴 汇报发出             ⇒ 标记「本轮完成」，**不立即退出**（留追问窗口）
#   ③ 🟡 超时（无新消息 N 秒）⇒ 退出（默认 5 分钟，**可配**）
#   ④ 🟡 Story 归档 / 交付完成 ⇒ 退出
#
# 🔴 本段**只做状态与判定**：不产生任何新的对外行为（不额外发消息、不改投递分层）。
#    它唯一的对外影响 = 「本次 run 的可用工具集」由「本条入站落在回合的哪一侧」决定。
#
# 为什么状态键是 **agent**（而不是 chat）：回合是**本体这一侧**的临时态 ——
# 「人类开口 ⇒ 退出」里的「人类」就是**这个本体的人类**（不限哪个 chat）；
# 「催」可能来自任何一个对端会话。若按 chat 分桶，催（另一个 chat）就落不进
# 回合里 ⇒ 收窄失效（那正是本条要防的「本体抢活」）。

#: 入站性质 · Inbound kind（回合的进入 / 退出就靠它判）
KIND_WAKE = "wake"     # 框架标记的「唤醒本体」（分身结论回注）
KIND_HUMAN = "human"   # 人类发言 ⇒ 🔴 第一退出路径
KIND_PEER = "peer"     # 另一个智能体的「催」⇒ 回合内：可调度、不执行
KIND_OTHER = "other"   # 认不出来的常规入站（回合内同样按收窄 —— fail-closed 方向）

#: 退出原因 · Exit reasons（**每条退出路径一个**，日志 / 取证按它筛）
EXIT_HUMAN = "human"            # ① 人类开口
EXIT_TIMEOUT = "timeout"        # ③ 超时（无新消息）
EXIT_STORY_FINAL = "story_final"  # ④ Story 归档 / 交付完成
EXIT_DISABLED = "disabled"      # 总开关被关掉（运维兜底）
EXIT_REPLACED = "replaced"      # 新的唤醒到来 ⇒ 旧回合收掉（不叠着开两个）

#: 回合阶段 · Turn phases
PHASE_SUMMARISING = "summarising"  # 进入 ⇒ 正在汇总（受收窄约束）
PHASE_REPORTED = "reported"        # ② 汇报已发出 ⇒ 本轮完成，**留追问窗口**
PHASE_CLOSED = "closed"            # 已松手（常规身份）

#: ② 不是退出原因（它只是阶段推进）—— 放在这里是为了「读代码时不会误当退出」
NOT_AN_EXIT = "reported"

#: 生命周期留痕容量（**有界**：取证不是日志系统）
_LIFECYCLE_LIMIT = 500
_lifecycle: deque[dict] = deque(maxlen=_LIFECYCLE_LIMIT)
_lifecycle_lock = threading.Lock()

#: 进行中的回合（键 = agent；空 agent 用 ``_DEFAULT_TURN_KEY`` 单桶）
_DEFAULT_TURN_KEY = "-"
_turns: dict[str, SummaryTurn] = {}
_turns_lock = threading.RLock()


def _now() -> float:
    """当前单调时刻（可注入）· Monotonic now（injectable for tests）."""
    return time.monotonic()


def _turn_key(agent: str) -> str:
    """回合状态键 · The turn key（= agent；空 ⇒ 单桶）."""
    return str(agent or "").strip() or _DEFAULT_TURN_KEY


def _iso(now: float | None = None) -> str:
    """墙上时间的可读戳（留痕用）· Human-readable wall-clock stamp."""
    try:
        return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    except Exception:  # noqa: BLE001 - 时间戳坏掉不影响判定
        return ""


def _note(event: str, **fields: Any) -> dict:
    """写一条生命周期留痕（有界环形）· Append one lifecycle note.

    与 :func:`record_refusal` 同一纪律：**状态变化必须可发现** ——
    「回合什么时候进去的、什么时候出来的、为什么」是本次要验的核心，
    静默的状态迁移等于没法验收。
    """
    row = {"event": str(event or ""), "at": _iso(), "at_monotonic": _safe_float(), **fields}
    with _lifecycle_lock:
        _lifecycle.append(row)
    return row


def _safe_float() -> float:
    try:
        return float(time.monotonic())
    except Exception:  # noqa: BLE001
        return 0.0


def lifecycle() -> list[dict]:
    """生命周期留痕（进程内、有界）· Lifecycle trail (in-process, bounded)."""
    with _lifecycle_lock:
        return list(_lifecycle)


def clear_lifecycle() -> None:
    """清空生命周期留痕（测试 / 取证的显式起点）· Clear the lifecycle trail."""
    with _lifecycle_lock:
        _lifecycle.clear()


class SummaryTurn:
    """一次汇总回合 · One summarise turn（一次性临时态）.

    字段刻意少而硬：

    - ``wake``：**框架载荷**里的唤醒事实（谁干的活 / 为哪件事）—— 回合的全部归因来源
    - ``phase``：``summarising`` → ``reported`` → ``closed``
    - ``exit_reason``：**为什么松手**（四条退出路径之一）
    - ``touches``：回合内又收到几条入站（催 / 常规）—— 「超时」判据的分母
    """

    __slots__ = (
        "agent", "chat", "wake", "entered_at", "entered_wall",
        "last_activity_at", "phase", "reported_at", "closed_at",
        "exit_reason", "touches",
    )

    def __init__(self, *, agent: str, chat: str, wake: dict, now: float) -> None:
        self.agent = str(agent or "")
        self.chat = str(chat or "")
        self.wake = dict(wake or {})
        self.entered_at = float(now)
        self.entered_wall = _iso()
        self.last_activity_at = float(now)
        self.phase = PHASE_SUMMARISING
        self.reported_at: float | None = None
        self.closed_at: float | None = None
        self.exit_reason = ""
        self.touches = 0

    # ── 判定 ──
    def is_open(self) -> bool:
        """还在回合里（没松手）· Still inside the turn?"""
        return self.closed_at is None and self.phase != PHASE_CLOSED

    def idle_seconds(self, now: float | None = None) -> float:
        """距最后一条消息多久（超时判据）· Seconds since the last message."""
        moment = _now() if now is None else float(now)
        return max(0.0, moment - self.last_activity_at)

    def expired(self, now: float | None = None, *, timeout: float | None = None) -> bool:
        """是否已超时（③）· Has this turn timed out?"""
        limit = turn_timeout_seconds(self.agent) if timeout is None else float(timeout)
        return self.idle_seconds(now) >= limit

    def to_dict(self) -> dict:
        """状态快照（日志 / 取证 / 测试断言）· Snapshot for logs and evidence."""
        return {
            "agent": self.agent,
            "chat": self.chat,
            "phase": self.phase,
            "open": self.is_open(),
            "idle_seconds": round(self.idle_seconds(), 3),
            "touches": self.touches,
            "exit_reason": self.exit_reason,
            "wake": dict(self.wake),
        }


# ── 入站分类（回合的进入 / 退出就靠它）· Inbound classification ─────────────


def chat_from_payload(raw: Any) -> str:
    """入站载荷里的会话 id（留痕用）· Chat id off the inbound payload."""
    if not isinstance(raw, dict):
        return ""
    try:
        ev = raw.get("event") or {}
        msg = ev.get("message") or {}
        return str(msg.get("chat_id") or "")
    except Exception:  # noqa: BLE001 - 认不出 ⇒ 空（不影响判定）
        return ""


def human_sender(raw: Any) -> str:
    """人类发送者（``open_id``）· The human sender's open_id（``""`` = 不是人类发言）.

    ⚠️ **唤醒载荷也算「有 open_id」**（合成入站的 sender 就是人类的那条会话）——
       所以调用方必须先判唤醒（:func:`inbound_kind` 里的顺序即为此）。
    """
    if not isinstance(raw, dict):
        return ""
    try:
        ev = raw.get("event") or {}
        sender = (ev.get("sender") or {}).get("sender_id") or {}
        return str(sender.get("open_id") or sender.get("user_id") or "")
    except Exception:  # noqa: BLE001
        return ""


def inbound_kind(raw: Any, wake: dict | None = None) -> str:
    """本条入站的性质 · What kind of inbound is this?

    判定顺序**不可换**（这是优先级「人类 ＞ 催 ＞ 常规」的落点）：

      1. 有唤醒标记 ⇒ ``wake``（合成入站也带人类 open_id，必须先判它）
      2. 有 ``_flute_original`` 载荷 / ``flute:`` 前缀会话 ⇒ ``peer``（智能体之间）
      3. 有 sender ``open_id`` ⇒ ``human``
      4. 其余 ⇒ ``other``（认不出来）

    Returns:
        :data:`KIND_WAKE` / :data:`KIND_HUMAN` / :data:`KIND_PEER` / :data:`KIND_OTHER`
    """
    if not isinstance(raw, dict):
        return KIND_OTHER
    mark = wake if wake is not None else wake_from_payload(raw)
    if mark:
        return KIND_WAKE
    try:
        if isinstance(raw.get("_flute_original"), dict):
            return KIND_PEER
    except Exception:  # noqa: BLE001 - 载荷畸形 ⇒ 继续往下判（不因畸形丢掉人类判据）
        pass
    chat = chat_from_payload(raw)
    if chat.startswith(_FLUTE_CHAT_PREFIX):
        return KIND_PEER
    if human_sender(raw):
        return KIND_HUMAN
    return KIND_OTHER


#: 牧笛腿桥接进网关时会话 id 的前缀（与 ``gateway.core._FLUTE_CHAT_PREFIX`` 同款）
_FLUTE_CHAT_PREFIX = "flute:"


# ── 回合的进出 · Enter / exit ─────────────────────────────────────────────


def enter_turn(
    *, agent: str = "", wake: dict | None = None, chat: str = "", now: float | None = None,
) -> SummaryTurn | None:
    """进入汇总回合（**被唤醒**时）· Enter the summarise turn.

    - 已经开着 ⇒ 先按 :data:`EXIT_REPLACED` 收掉旧回合（**不叠两个**：叠着就说不清
      「这一轮到底受谁约束」），再开新的
    - 顺手清扫超时回合（③ 的惰性落点之一）
    """
    mark = dict(wake or {})
    if not mark:
        return None
    moment = _now() if now is None else float(now)
    sweep(now=moment)
    key = _turn_key(agent)
    with _turns_lock:
        previous = _turns.get(key)
        if previous is not None and previous.is_open():
            _close_locked(previous, EXIT_REPLACED, moment, "新的唤醒到来 ⇒ 旧回合收掉")
        turn = SummaryTurn(agent=agent, chat=chat, wake=mark, now=moment)
        _turns[key] = turn
    if previous is not None and previous.exit_reason == EXIT_REPLACED:
        # 状态迁移必须可发现：旧回合的**退出**单独留一条（与 enter 分开，便于筛）
        _note(
            "exit", agent=previous.agent, reason=EXIT_REPLACED, phase=PHASE_CLOSED,
            detail="新的唤醒到来 ⇒ 旧回合收掉",
        )
    _note(
        "enter", agent=str(agent or ""), chat=str(chat or ""),
        reason=EXIT_REPLACED if previous is not None else "",
        wake=describe_wake(mark), phase=turn.phase,
    )
    logger.info(
        "汇总回合：进入（agent=%s · %s）· summarise turn entered",
        agent or "-", describe_wake(mark),
    )
    return turn


def active_turn(
    *, agent: str = "", now: float | None = None, sweep_expired: bool = True,
) -> SummaryTurn | None:
    """当前进行中的回合（无 ⇒ ``None``）· The open turn, if any.

    ``sweep_expired`` ⇒ 顺手把超时回合收掉（③ 的另一个惰性落点）：超时**不需要**
    后台线程也能落定 —— 每一次「有人来读回合态」的时刻就是它的检查点。
    """
    moment = _now() if now is None else float(now)
    if sweep_expired:
        sweep(now=moment)
    with _turns_lock:
        turn = _turns.get(_turn_key(agent))
        return turn if (turn is not None and turn.is_open()) else None


def touch(turn: SummaryTurn | None, *, now: float | None = None, what: str = "") -> None:
    """回合内又收到一条入站（**续命**：超时按「无新消息」算）· Keep the turn alive.

    ⚠️ 续命是**刻意**的：「5 分钟**无新消息**」按字面就是「有新消息就不算超时」。
       把「收到催」也当新消息 ⇒ 一直被催就会一直被收窄；这是设计选定的语义
       （判据可配：把阈值调小即收紧）。
    """
    if turn is None or not turn.is_open():
        return
    moment = _now() if now is None else float(now)
    with _turns_lock:
        turn.last_activity_at = moment
        turn.touches += 1
    _note("touch", agent=turn.agent, what=str(what or ""), phase=turn.phase)


def mark_reported(
    *, agent: str = "", now: float | None = None, response: str = "",
) -> SummaryTurn | None:
    """② 汇报发出 ⇒ 标记「本轮完成」（**不退出**）· Mark this round reported.

    为什么不退出：**留追问窗口给人类** —— 刚汇报完人类一问就被限制，体验很怪；
    而且「汇报完人还在看」正是最该保持本体身份的时刻。
    """
    moment = _now() if now is None else float(now)
    with _turns_lock:
        turn = _turns.get(_turn_key(agent))
        if turn is None or not turn.is_open():
            return None
        if turn.phase == PHASE_SUMMARISING:
            turn.phase = PHASE_REPORTED
            turn.reported_at = moment
        turn.last_activity_at = moment
        snapshot = turn.to_dict()
    _note(
        "reported", agent=turn.agent, phase=snapshot["phase"],
        chars=len(str(response or "")), note="留追问窗口（不立即退出）",
    )
    logger.info(
        "汇总回合：汇报已发出 ⇒ 本轮完成，留追问窗口（agent=%s · 未退出）· "
        "summarise turn reported (window kept)", agent or "-",
    )
    return turn


def _close_locked(turn: SummaryTurn, reason: str, moment: float, detail: str = "") -> None:
    """（持锁）收掉一个回合 · Close a turn（caller holds the lock）."""
    turn.phase = PHASE_CLOSED
    turn.closed_at = moment
    turn.exit_reason = str(reason or "")
    turn.last_activity_at = moment


def exit_turn(
    *,
    agent: str = "",
    reason: str = "",
    now: float | None = None,
    detail: str = "",
) -> SummaryTurn | None:
    """退出汇总回合（**回到常规身份**）· Exit the summarise turn.

    Returns:
        被收掉的回合（**已经没有回合可收 ⇒ ``None``**：退出是幂等的，
        「人类开口」在回合本来就没开时不该产生任何动作）。
    """
    moment = _now() if now is None else float(now)
    reason = str(reason or "")
    with _turns_lock:
        turn = _turns.get(_turn_key(agent))
        if turn is None or not turn.is_open():
            return None
        _close_locked(turn, reason, moment)
        snapshot = turn.to_dict()
    _note("exit", agent=turn.agent, reason=reason, detail=str(detail or ""), phase=snapshot["phase"])
    logger.info(
        "汇总回合：退出（agent=%s reason=%s detail=%s）⇒ 回到常规身份 · "
        "summarise turn exited", agent or "-", reason or "-", detail or "-",
    )
    return turn


def exit_for_story(
    story_id: str, *, reason: str = EXIT_STORY_FINAL, now: float | None = None,
) -> list[SummaryTurn]:
    """④ Story 归档 / 交付完成 ⇒ 收掉锚在它身上的回合 · Close turns anchored on a story.

    公开钩子：任何**知道 Story 走到终态**的一方都可以喊一声（当前调用方是
    ``GatewayCore`` 的 run 收口 —— 它拿得到唤醒锚点）。
    """
    sid = str(story_id or "").strip()
    if not sid:
        return []
    closed: list[SummaryTurn] = []
    with _turns_lock:
        for turn in list(_turns.values()):
            if not turn.is_open():
                continue
            if str(turn.wake.get("anchor_kind") or "") != "story_id":
                continue
            if str(turn.wake.get("anchor") or "") != sid:
                continue
            _close_locked(
                turn, reason, _now() if now is None else float(now),
                f"锚点 Story {reason}",
            )
            closed.append(turn)
            _note("exit", agent=turn.agent, reason=reason, detail="anchor=story_id",
                  phase=PHASE_CLOSED)
    return closed


def sweep(*, now: float | None = None) -> list[SummaryTurn]:
    """③ 超时清扫：无新消息超过阈值 ⇒ 退出 · Close idle turns past the timeout.

    Returns:
        本次被收掉的回合（``[]`` = 没有超时的）。
    """
    moment = _now() if now is None else float(now)
    closed: list[SummaryTurn] = []
    with _turns_lock:
        for key, turn in list(_turns.items()):
            if not turn.is_open():
                continue
            if not turn.expired(moment):
                continue
            _close_locked(turn, EXIT_TIMEOUT, moment, "无新消息超过阈值")
            closed.append(turn)
            _note(
                "exit", agent=turn.agent, reason=EXIT_TIMEOUT, phase=PHASE_CLOSED,
                detail=f"idle={round(turn.idle_seconds(moment), 1)}s "
                       f"timeout={round(turn_timeout_seconds(turn.agent), 1)}s",
            )
            logger.info(
                "汇总回合：超时退出（agent=%s idle=%.1fs）⇒ 防止「永远待机」· "
                "summarise turn expired", turn.agent or "-", turn.idle_seconds(moment),
            )
    if closed:
        _turn_keys_forget(closed)
    return closed


def _turn_keys_forget(turns: list[SummaryTurn]) -> None:
    """把已收掉的回合从进行中的桶里摘掉（保留在留痕里）· Drop closed turns."""
    with _turns_lock:
        for turn in turns:
            key = _turn_key(turn.agent)
            if _turns.get(key) is turn:
                _turns.pop(key, None)


def open_turns() -> list[SummaryTurn]:
    """当前进行中的回合（测试 / 取证）· Currently open turns."""
    with _turns_lock:
        return [t for t in _turns.values() if t.is_open()]


def reset_turns() -> None:
    """清空回合态与留痕（测试的显式起点）· Reset all turn state（tests）."""
    with _turns_lock:
        _turns.clear()
    clear_lifecycle()


# ── ④ 的判据：Story 是否已归档 / 交付完成 · Is the anchor story final? ──────

#: 「这条 Story 已经终结」的 ``status`` 取值 · Terminal story statuses
TERMINAL_STORY_STATUS: frozenset[str] = frozenset({
    "archived", "done", "completed", "closed", "cancelled", "canceled",
})


def story_is_final(story_id: str) -> bool:
    """Story 是否已归档 / 交付完成 · Has this story reached a final state?

    两条判据（任一成立即终结）：

      ① ``status`` 落在 :data:`TERMINAL_STORY_STATUS`（归档 / 关闭）
      ② **所有 Phase 都 done**（交付完成 —— done ≠ archived，但「活干完了」）

    ⚠️ 查不到 / 读不了 ⇒ ``False``（**不敢说「已终结」**：把一条还在办的 Story 判成
       终结 ⇒ 回合提前松手 ⇒ 该收窄的那一轮不再收窄。方向是保守的）。
    """
    sid = str(story_id or "").strip()
    if not sid:
        return False
    try:
        from . import db as _flow_db

        story = _flow_db.get_story_opt(sid)
        if story is None:
            return False
        if str(getattr(story, "status", "") or "").strip().lower() in TERMINAL_STORY_STATUS:
            return True
        phases = _flow_db.get_story_phases(sid)
        if not phases:
            return False  # 没有阶段簿 ⇒ 不判「交付完成」（不把空壳当完成）
        return all(
            str(getattr(p, "status", "") or "").strip().lower() == "done" for p in phases
        )
    except Exception as exc:  # noqa: BLE001 - 判据层坏掉 ⇒ 按「未终结」处理
        logger.warning("汇总回合：Story 终态判据失败（按未终结处理 story=%s）: %s", sid, exc)
        return False


# ── 调度类的附加约束：绑定「已有的、自己拥有的 Story」· Dispatch binding ─────
#
# 🔴 设计原文（见 docs/design/story-authority.md）：**调度必须绑定「已有的、自己拥有的 Story」** ⇒
#    **不得借机开新 Story / 新会话**。
#
# 为什么必须在**调用级**再判一次（光靠工具名不够）：``send_message`` 不带
# ``story_id`` 时，P0 判据走的是「本体有创建权」那条分支（放行）—— 那正是
# 「借机开新会话」。本层把它拦在**工具执行之前**（结构性，不靠工具自觉）。

#: 拒绝归因（回话文案按它选键；留痕也按它筛）
REASON_DISPATCH_UNBOUND = "dispatch-unbound"          # 没带 story_id
REASON_DISPATCH_UNKNOWN_STORY = "dispatch-unknown-story"  # 带了，但这条 Story 不存在
REASON_DISPATCH_NOT_OWNER = "dispatch-not-owner"      # 存在，但不是自己拥有的


def dispatch_binding(params: Any) -> tuple[bool, str]:
    """调度类调用的附加约束判定 · The extra binding rule for dispatch calls.

    三条判据（缺一不可）：

      ① 带了 ``story_id``（**必须有**：不带 = 想开新会话）
      ② 这条 Story **存在**（已有的 —— 不许凭空造）
      ③ **自己拥有**（``story_owner.may_dispatch``：**同一套判定，不另立口径**）

    ⚠️ ③ 走 :func:`shepherd.flow.story_owner.may_dispatch` 的 **``record=False``** 档：
       本层只是**预检**，真正的门在工具执行时（那里会留痕）—— 预检再记一次会
       在 ``story_owner_log`` 里留下重复行，让「谁试过、被谁挡住」变得说不清。

    Returns:
        ``(ok, reason)``；``ok=False`` 时 ``reason`` 是 :data:`REASON_DISPATCH_*` 之一。
    """
    story_id = ""
    if isinstance(params, dict):
        story_id = str(params.get("story_id") or "").strip()
    if not story_id:
        return False, REASON_DISPATCH_UNBOUND
    try:
        from . import db as _flow_db
        from . import story_owner as _owner_model

        story = _flow_db.get_story_opt(story_id)
        if story is None:
            return False, REASON_DISPATCH_UNKNOWN_STORY
        judge = _owner_model.may_dispatch(story, record=False)
        if not judge.allowed:
            return False, REASON_DISPATCH_NOT_OWNER
        return True, ""
    except Exception as exc:  # noqa: BLE001 - 判据层坏掉 ⇒ 拒（fail-closed）
        logger.warning(
            "汇总回合：调度绑定判定失败（按「不发」处理 story=%s）: %s", story_id, exc,
        )
        return False, REASON_DISPATCH_NOT_OWNER


# ══════════════════════════════════════════════════════════════════════
# 工具策略 · Tool policy（交给 ``ToolRegistry.set_policy``）
# ══════════════════════════════════════════════════════════════════════


def allowed(name: str) -> bool:
    """该工具在汇总回合内是否可用（白名单判定）· Is this tool allowed this turn?

    🔴 **fail-closed**：不在白名单里 = 不可用（未知 / 新增工具默认进不来）。
    """
    return str(name or "") in SUMMARY_ALLOWED


class SummaryPolicy:
    """汇总回合工具策略 · The summarise-turn tool policy.

    只做两件事：**答「能不能用」**、**给拒绝文案**。``ToolRegistry`` 负责执行
    （过滤 schema + 拦执行 + 落审计），本类**不碰 registry 内部**。

    判定分两级（P2.5 修订 A）：

      - :meth:`allows` —— **名字级**：这条工具属于哪类动作（读 / 汇报 / 调度 / 执行）
      - :meth:`check_call` —— **调用级**（可选钩子）：调度类还要看**参数**
        （必须绑定「已有的、自己拥有的 Story」），光看名字拦不住。
    """

    def __init__(self, *, agent: str = "", wake: dict | None = None) -> None:
        self.agent = agent or ""
        self.wake = dict(wake or {})

    # ── 判定 ──
    def allows(self, name: str) -> bool:
        """白名单判定（fail-closed）· Allow-list decision."""
        return allowed(name)

    def check_call(self, name: str, params: Any = None) -> tuple[bool, str]:
        """调用级判定（**可选钩子**）· Call-level check → ``(ok, reason)``.

        两类需要**看参数**才判得出的约束（名字级只能答「这类动作能不能做」）：

          ① **出站类**（``send_message``）⇒ 判**目标通道**：发给**人类**放行、
             发给**其他智能体**拒（含任意类型，含 ``chat``）—— 见
             :func:`allows_outbound` 与 docs/design/story-authority.md 第六节
             「对外发送的边界」。
          ② **调度类**（``story_flow`` 的 advance / complete）⇒ 必须绑定
             「已有的、自己拥有的 Story」（见 docs/design/story-authority.md：
             不得借机开新 Story）。

        ⚠️ 返回 ``(False, reason)`` 时**不在这里**写留痕：``ToolRegistry`` 会把
           ``reason`` 交给 :meth:`on_denied` / :meth:`deny_message` 统一落痕
           （一处落痕 = 一次尝试只留一条记录）。
        """
        if name in OUTBOUND_TOOLS:
            return allows_outbound(params)
        if name not in DISPATCH_TOOLS:
            return True, ""
        return dispatch_binding(params)

    # ── 取证 ──
    def on_denied(self, name: str, *, params: Any = None, reason: str = "") -> None:
        """一次收窄落**有界环形记录** · Record one narrowed-away call.

        由 ``ToolRegistry`` 在拒绝路径回调（**可选钩子**：registry 只认
        ``allows`` / ``deny_message``，多出来的这一个不影响其它策略实现）。
        """
        record_refusal(name, reason=reason, wake=self.wake, params=params)

    # ── 文案 ──
    def deny_message(self, name: str, reason: str = "") -> str:
        """拒绝文案（回给模型）· The model-facing refusal.

        带三件事：**为什么**（汇总回合）/ **这一条属于哪类动作** / **能用什么**。
        模型据此当轮就能改道成「汇报」，而不是反复重试同一个被拒的工具。

        ``reason``（可选）：调度类的附加约束被触发时，用**专用文案**说清
        「该绑哪条 Story、为什么」—— 否则模型只知道「工具不能用」，会反复重试。
        """
        from shepherd.locales import LocaleManager

        category = tool_category(name)
        available = ", ".join(sorted(SUMMARY_ALLOWED))
        key, kwargs = self._denial_key(name, reason, category, available)
        try:
            lm = LocaleManager(_lang())
            return lm.t(key, **kwargs)
        except Exception as exc:  # noqa: BLE001 - 文案取不到**不得**静默放行
            logger.error(
                "汇总回合拒绝文案取不到（%s）⇒ 用兜底文案（仍然拒绝）: %s", name, exc,
            )
            if key != "tool.summary_mode_denied":
                return _DISPATCH_DENIAL_FALLBACK.format(tool=name, **kwargs)
            return (
                f"⛔ Summary mode — '{name}' is not available in this turn "
                f"(category: {category}). Summarise / report only. "
                f"Available: {available}"
            )

    @staticmethod
    def _denial_key(
        name: str, reason: str, category: str, available: str,
    ) -> tuple[str, dict]:
        """按归因选文案键 · Pick the refusal key for this reason."""
        if reason == REASON_OUTBOUND_PEER:
            return "tool.summary_turn_outbound_peer", {"tool": name}
        if reason == REASON_OUTBOUND_UNKNOWN:
            return "tool.summary_turn_outbound_unknown", {"tool": name}
        if reason == REASON_DISPATCH_UNBOUND:
            return "tool.summary_turn_dispatch_unbound", {"tool": name}
        if reason == REASON_DISPATCH_UNKNOWN_STORY:
            return "tool.summary_turn_dispatch_unknown_story", {"tool": name}
        if reason == REASON_DISPATCH_NOT_OWNER:
            return "tool.summary_turn_dispatch_not_owner", {"tool": name}
        return "tool.summary_mode_denied", {
            "tool": name, "category": category, "available": available,
        }


def _lang() -> str:
    """本模块文案语言 · This module's locale（Gateway 经 ``set_locale`` 对齐）."""
    return getattr(_locales, "lang", "") or ""


#: 文案语言解析链：``set_locale()`` 显式设定 → ``SHEPHERD_LANGUAGE`` env → en
#: （与 ``tools/*.py`` 同款）。模块导入即初始化 ⇒ ``t()`` 永不因「还没 set」而炸。


def _default_locales() -> Any:
    """默认 LocaleManager（导入期失败 ⇒ ``None``，此时拒绝走兜底文案）."""
    try:
        from shepherd.locales import LocaleManager

        return LocaleManager()
    except Exception as exc:  # noqa: BLE001 - 文案层坏掉不得让拒绝路径消失
        logger.warning("汇总回合默认 LocaleManager 初始化失败: %s", exc)
        return None


_locales: Any = _default_locales()


def set_locale(lang: str) -> None:
    """设置本模块文案语言 · Set this module's locale.

    与 ``tools/*.py`` 的 ``set_locale`` 同形：Gateway 用 reporter 的语言调用，
    避免网关说中文而拒绝文案说英文（中英混排的另一种形态）。
    """
    global _locales
    try:
        from shepherd.locales import LocaleManager

        _locales = LocaleManager(lang)
    except Exception as exc:  # noqa: BLE001 - 语言设置失败不影响拒绝本身
        logger.warning("汇总回合 set_locale 失败（lang=%s）: %s", lang, exc)
        _locales = None


def policy_for(*, agent: str = "", wake: dict | None = None) -> SummaryPolicy:
    """造一个策略实例 · Build a policy instance."""
    return SummaryPolicy(agent=agent, wake=wake)


def policy_if_active(*, agent: str = "", wake: dict | None = None) -> SummaryPolicy | None:
    """按开关给出「本次 run 该用的策略」，不需要 ⇒ ``None`` · Policy or None.

    🔴 ``None`` 是**接线前**的形态：``ToolRegistry`` 见到 ``None`` 一律
    「不过滤、不拦截」⇒ 工具集与现状**逐字相同**（零回归的落点）。

    判据（缺一不可）：

      ① ``flow.summary_mode.enabled``（总开关）
      ② ``flow.summary_mode.narrow_tools``（收窄可**单独关**）
      ③ **本条入站是唤醒本体**（``wake`` 非空 ⇒ 由载荷判据给出）

    ⚠️ 单看 ① 不够：``narrow_tools=false`` 时**仍然**要注入标记（软约束），
       只有「物理拦住」这一半被关掉 —— 这是刻意的**分档退让**。
    """
    if not wake:
        return None
    if not enabled(agent):
        return None
    if not narrow_tools_enabled(agent):
        logger.info(
            "汇总回合：收窄已单独关闭（%s=false）⇒ 工具集回到现状，标记保留 · "
            "narrowing disabled, marker kept", NARROW_FLAG,
        )
        return None
    return policy_for(agent=agent, wake=wake)


# ══════════════════════════════════════════════════════════════════════
# 被拒不得改道 · No rerouting（见 docs/design/story-authority.md 第六节）
# ══════════════════════════════════════════════════════════════════════
#
# 设计原文：
#
#     投递被对端拒绝（如对话已终态）⇒ **直接失败 ＋ 明确报错**
#     🔴 **不得回落到 home channel** ——
#       那会把「**给其他智能体的消息**」变成「**给人类的消息**」
#       ⇒ ⇒ **污染人类视图**，并让发送方**误以为已送达**而**反复重试**
#
# ⚠️ 实测（2026-09-24 · 见本卡）：投给对端的那一条**被 409 拒**（对话已终态）
#    的同一刻，网关的跨平台回落**把这同一条正文投给了人类**（home channel）——
#    判据与去向被绑在一起太久，于是「对端没收到的消息」照样进了人类视图。
#
# ⇒ 本段的判据：**汇报回合内**，本体的输出只面向**人类**；
#    一条绑在**对端通道**上的正文**不得**因为「本层投不出去」就改道给人类。
#
# 🔴 **只在汇报回合内生效**：非汇报回合的跨平台回落（卡片 TASK-0015 的裁定
#    「人类必须看得见」）**逐字不变** —— 本层是加法，不是替换。
#
# 🔴 **不得静默**：不改道 ⇒ **必须告警**（与 TASK-0015 同一纪律：
#    「静默的没发出去」才是真事故）。

#: 「不改道」开关（默认值只写在 ``config_loader.DEFAULT_CONFIG``）——
#: 关掉 ⇒ 回到接线前：汇报回合内同样允许回落到 home channel。
REROUTE_FLAG = "flow.summary_mode.block_home_reroute"


def block_home_reroute(agent: str = "") -> bool:
    """汇报回合内是否禁止「把对端消息改道给人类」· Block home reroute?（现读，不缓存）

    读取失败 ⇒ 按默认「开」处理（与 :func:`enabled` 同一纪律：开关坏掉**不得**
    静默地把这条防线关掉）。
    """
    return _flag(REROUTE_FLAG, agent)


def reroute_blocked(agent: str = "") -> bool:
    """此刻是否**正处于汇报回合**（⇒ 投递层不得把对端消息改道给人类）· Blocked now?

    三条判据（缺一不可）：

      ① 总开关 ``flow.summary_mode.enabled``（关 ⇒ 回到接线前）
      ② 不改道开关 ``flow.summary_mode.block_home_reroute``（可单独摘除）
      ③ 该 agent **此刻确有回合开着**（:func:`active_turn`）

    ⚠️ 判据③坏掉 ⇒ 返回 ``True``（**不改道**）：改道是「把给对端的消息投给人类」，
       那是本卡要拦的方向；宁可少投一条给人类（**并且告警**），也不把对端消息
       变成给人类的消息。
    """
    if not enabled(agent):
        return False
    if not block_home_reroute(agent):
        return False
    try:
        return active_turn(agent=agent) is not None
    except Exception as exc:  # noqa: BLE001 - 判不出来 ⇒ 不改道（fail-closed）
        logger.warning("汇总回合：回合态判定失败（按「不改道」处理）: %s", exc)
        return True


def note_reroute_refused(what: str = "", agent: str = "") -> str:
    """留一行「已拒绝改道」的痕（**不静默**）· Leave a trail for a refused reroute.

    Returns:
        写进日志/返回给调用方的那一行（调用方直接打印，测试可直接断言）。
    """
    line = (
        f"⛔ refused home-channel reroute during the summarise turn: {what or '-'} "
        f"(agent={agent or '-'}) · 汇报回合内不改道 —— 对端的消息不得变成给人类的消息"
    )
    logger.warning("%s", line)
    return line


# ══════════════════════════════════════════════════════════════════════
# 网关侧的两个入口 · The two gateway-facing entry points（见 docs/design/story-authority.md）
# ══════════════════════════════════════════════════════════════════════
#
# 为什么把「进入 / 退出」收成**两个函数**（而不是让网关自己拼状态）：
# 四条退出路径的判据散在调用方 ⇒ 迟早有一处漏写（「漏了退出」正是 P2 的病）。
# 这里给出**唯一的入口**：一条入站进来看 :func:`on_inbound`，
# 一次 run 跑完看 :func:`on_run_finished` —— 调用方只负责把事实喂进来。

#: 「催」的判定用到的常量（对端消息 ⇒ 回合内可调度、不执行）
URGE_KINDS: frozenset[str] = frozenset({KIND_PEER, KIND_OTHER})

#: 调度类拒绝文案的兜底（locale 取不到时用；**仍然拒绝**）
_DISPATCH_DENIAL_FALLBACK = (
    "⛔ 汇总回合：`{tool}` 是调度类动作，必须绑定**已有的、自己拥有的 Story**"
    "（带上 `story_id`）—— 不得借机开新 Story / 新会话。"
    "\n⛔ Summarise turn: `{tool}` is a dispatch action and must be bound to an "
    "existing Story you own (pass `story_id`). No new Story / conversation."
)


def on_inbound(
    *, agent: str = "", raw: Any = None, wake: dict | None = None, now: float | None = None,
) -> dict:
    """一条入站到达 ⇒ 定回合的进出，并给出**本次 run 该用的策略载荷** · Route one inbound.

    这是四条退出路径的**总闸**（网关只调它一次）：

    ==================  ==============================================
    入站性质             动作
    ==================  ==============================================
    唤醒（分身回注）      进入 / 刷新回合 ⇒ 收窄
    人类开口（①）         **立即退出** ⇒ 不收窄（人类追问不受限制）
    催 / 常规（回合内）   续命 ⇒ 仍收窄（**可调度、不执行**）
    催 / 常规（回合外）   无事发生 ⇒ 不收窄
    ==================  ==============================================

    Returns:
        判定报告（**也是留痕**）：``kind`` / ``entered`` / ``exit_reason`` /
        ``policy_wake``（**非空 ⇒ 本次 run 收窄**）/ ``turn``（状态快照）/
        ``swept``（顺手清掉的超时回合）。**任何异常 ⇒ 一律 ``policy_wake={}``**
        （回到接线前，绝不因为判据坏掉而把普通消息收窄）。
    """
    moment = _now() if now is None else float(now)
    report: dict = {
        "kind": "", "entered": False, "exit_reason": "", "policy_wake": {},
        "turn": None, "swept": [], "chat": chat_from_payload(raw),
    }
    try:
        swept = sweep(now=moment)
        report["swept"] = [t.to_dict() for t in swept]

        kind = inbound_kind(raw, wake)
        report["kind"] = kind

        if kind == KIND_WAKE:
            mark = dict(wake or wake_from_payload(raw))
            if not enabled(agent):
                report["exit_reason"] = EXIT_DISABLED
                return report
            turn = enter_turn(
                agent=agent, wake=mark, chat=report["chat"], now=moment,
            )
            if turn is not None:
                report["entered"] = True
                report["turn"] = turn.to_dict()
                # 🔴 是否**真收窄**由 :func:`policy_if_active` 定（总开关 / 收窄开关
                #    两档退让都在那里）—— 这里只给「本条是唤醒」这个事实。
                report["policy_wake"] = dict(turn.wake)
            return report

        if kind == KIND_HUMAN:
            # ① **第一退出路径**：人类的话永远是新话题 ⇒ 立刻回到常规身份。
            closed = exit_turn(
                agent=agent, reason=EXIT_HUMAN, now=moment,
                detail="人类开口 ⇒ 立即退出（第一路径）",
            )
            report["exit_reason"] = EXIT_HUMAN if closed is not None else ""
            report["turn"] = closed.to_dict() if closed is not None else None
            # 人类优先 ⇒ **不置策略**：这一轮该执行就执行、该派就派。
            return report

        # 催 / 常规入站：回合开着 ⇒ 续命 + 仍收窄（可调度、不执行）
        turn = active_turn(agent=agent, now=moment)
        if turn is not None:
            touch(turn, now=moment, what=kind)
            report["turn"] = turn.to_dict()
            report["policy_wake"] = dict(turn.wake)
        return report
    except Exception as exc:  # noqa: BLE001 - 判据层坏掉 ⇒ 按常规入站（不收窄）
        logger.warning("汇总回合：入站判定失败（本次按常规入站处理）: %s", exc)
        report["policy_wake"] = {}
        return report


def on_run_finished(
    *, agent: str = "", wake: dict | None = None, response: str = "", now: float | None = None,
) -> dict:
    """一次汇总 run 跑完 ⇒ ② 标记本轮完成 / ④ Story 终态退出 · Close out the run.

    调用点唯一（``GatewayCore`` 的 run 收口），且**只在 ``wake`` 非空时**调用
    （非汇总 run 不碰回合态 ⇒ 零回归）。

    Returns:
        收口报告：``reported``（② 是否标记成功）/ ``exit_reason``（④ 是否退出）/
        ``turn``（状态快照）/ ``story_id``（判过的锚点）。
    """
    moment = _now() if now is None else float(now)
    out: dict = {"reported": False, "exit_reason": "", "turn": None, "story_id": ""}
    if not wake:
        return out
    try:
        # ② 汇报发出 ⇒ 标记「本轮完成」（**不立即退出**：留追问窗口给人类）
        turn = mark_reported(agent=agent, now=moment, response=response)
        out["reported"] = turn is not None

        # ④ Story 归档 / 交付完成 ⇒ 退出（锚点命中才收）
        anchor_kind = str((wake or {}).get("anchor_kind") or "")
        story_id = str((wake or {}).get("anchor") or "")
        out["story_id"] = story_id if anchor_kind == "story_id" else ""
        if anchor_kind == "story_id" and story_is_final(story_id):
            closed = exit_turn(
                agent=agent, reason=EXIT_STORY_FINAL, now=moment,
                detail=f"锚点 Story 已终结（{story_id}）",
            )
            if closed is not None:
                out["exit_reason"] = EXIT_STORY_FINAL
                out["turn"] = closed.to_dict()
                return out

        current = active_turn(agent=agent, now=moment)
        out["turn"] = current.to_dict() if current is not None else None
        return out
    except Exception as exc:  # noqa: BLE001 - 收口层坏掉不得影响 run 的返回值
        logger.warning("汇总回合：run 收口判定失败（回合留待超时退出）: %s", exc)
        return out
