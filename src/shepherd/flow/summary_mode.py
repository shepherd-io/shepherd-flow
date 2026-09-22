"""汇总模式 · Summary mode —— 唤醒本体 ⇒ 只总结、不执行（设计 §L2）.

卡片 · Card: ``TASK-0007``（P2 · 汇总模式 + 工具集收窄）

## 一、为什么需要它（第一性判据）· Why

设计文档「本体唤醒的意义 & Story 派发权」§二 的最锋利判据：

    本体被唤醒，是因为**有结果要处理**，而不是因为**有活要干**。

⇒ 本体的职责收敛为三件：**收敛 / 决策 / 对外唯一出口**。
⇒ 🔴 而本次混乱的机制来源恰恰是：**唤醒本体时，它把「信息」当成了「新任务」**
   —— 于是它自己下场执行（「本体抢活」）。

## 二、为什么是**结构性手段**（本模块的核心）· Structural, not prompt-level

设计 §L2 原文：**「不是叫它别做，而是让它做不了」**。

⇒ 汇总模式下**工具集收窄**（唯一可靠的做法）：

    不给：``write_file`` ／ ``terminal`` ／ 派发/调度类 ／ Story 创建
    只给：**读 ＋ 汇报**类

🔴 **收窄 = 白名单（fail-closed）**，不是黑名单：没被显式判成「读 / 汇报」的工具
   一律**不给**。理由：黑名单只能拦住**已经想到**的那几个动作；新增一个会写盘的
   工具时，黑名单**静默放行**它 —— 那正是「不是真防线，只是提醒」。白名单反过来：
   新工具默认进不来，要进必须**显式分类**（一次有意识的决定）。

## 三、判据是**框架载荷**，不是模型自述 · Framework payload, not self-report

「这条入站是不是一次唤醒本体」由**框架**在**产出这条消息时**写在载荷上
（``WAKE_KEY``）—— 与 ``_flute_original`` 同一形态、同一处置位：都是
「这条消息**从哪来**」的进程级事实。模型改不了它（它不在提示词里，也不在工具参数里）。

⇒ 因此本模块**不认识**任何渠道 / 实例 / 绝对路径：判据只看 ``raw_payload`` 里
   有没有那个框架键。

## 四、可开关 / 可摘除 · Toggleable（硬约束）

两个开关**各自独立**（设计 §九 第 8 条「三层各自可单独关闭，回落现状」）：

    ``flow.summary_mode.enabled``       总开关（关 ⇒ 不标记、不注入、不收窄）
    ``flow.summary_mode.narrow_tools``  只关「工具集收窄」而**保留**上下文标记
                                        （软约束与硬约束分开试的对照通道）

🔴 关闭语义 = **完全回到接线前**：``set_policy(None)`` ⇒ ``get_schemas()``
   与 ``execute()`` 逐字回到现状（工具集**逐字相同**）。

## 五、与既有实现的衔接 · Relation to P94 / P0

- ✅ P94（分身结束回注本体）已实现「把结论送回本体」—— **本模块不推翻它**，
  只在**唤醒本体的那一刻**把它切成汇总模式（设计 §七）。
- ✅ P0（Story 所有者模型）已实现「非所有者无派发权」—— 本模块是**第二道**：
  即便所有者是本体，本体在**接收者态**也不下场执行（设计 §四「本体要么发起，
  要么接收交付，不在中间插一脚」）。

Design: ``design-avatar-awake-and-story-authority-v1.0``（§L2 / §七 / §九）
"""

from __future__ import annotations

import logging
import threading
from collections import deque
from typing import Any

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
            "汇总模式开关读取失败（%s agent=%s）⇒ 按默认「开」处理: %s",
            path, agent or "-", exc,
        )
        return True


def enabled(agent: str = "") -> bool:
    """汇总模式总开关 · Is summary mode enabled?（现读，不缓存）"""
    return _flag(CONFIG_FLAG, agent)


def narrow_tools_enabled(agent: str = "") -> bool:
    """工具集收窄是否启用 · Is toolset narrowing enabled?（现读，不缓存）

    读取失败 ⇒ 按「开」处理（同 :func:`enabled` 的纪律）。
    """
    return _flag(NARROW_FLAG, agent)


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
    "skill_view",       # 读一个技能的正文
    "skills_list",      # 列技能目录
    "story_list",       # 列 Story
    "story_view",       # 看一条 Story 的详情
    "list_flute_agents",# 看对端名录（只读）
    "project_list",     # 列项目（只读）
})

#: 汇报类 · REPORT —— 产出**信息流**（不是动作流）
#:
#: ``write_signal`` 是「向共享层写**信号**供其它本体感知」⇒ 语义是**信息**
#: （设计 §四「收敛 = 信息流」），不是派发（它不产生 task / 不产生新会话）。
#: 这正是本体在汇总模式下**该做**的事：把收敛到的结论落成可感知的事实。
REPORT_TOOLS: frozenset[str] = frozenset({
    "write_signal",
})

#: 汇总模式允许的工具集（读 ∪ 汇报）· The allow-list (fail-closed).
SUMMARY_ALLOWED: frozenset[str] = READ_TOOLS | REPORT_TOOLS

#: ⚠️ **刻意排除**（名字像汇报、实质是动作流）· Deliberately excluded.
#: ``story_progress`` 名字是「汇报进度」，但它落 ``progress_log`` **并**
#: ``update_task_status`` 改任务状态 ⇒ 语义是**动作流**（改状态），不是信息流。
#: 汇总模式下改被分身执行着的任务状态，正是 §四 说的「在中间插一脚」。
#: 它留在白名单之外 ⇒ 收窄（fail-closed 的直接后果，不是特例）。
EXCLUDED_DESPITE_NAME: frozenset[str] = frozenset({"story_progress"})

#: 拒绝理由的一行归因（按工具名 → 类别），用于留痕可读
_CATEGORY_HINTS: dict[str, str] = {
    "write_file": "write-to-disk",
    "patch": "write-to-disk",
    "terminal": "execute-command",
    "send_message": "dispatch-outbound",
    "skill_publish": "publish-shared-skill",
    "cron": "create-scheduled-work",
    "project_create": "create-project",
    "todo": "work-planning",
}


def tool_category(name: str) -> str:
    """工具在汇总模式下的类别（读 / 汇报 / 收窄）· Category under summary mode."""
    if name in READ_TOOLS:
        return "read"
    if name in REPORT_TOOLS:
        return "report"
    return _CATEGORY_HINTS.get(name, "narrowed")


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
    """记录一次「汇总模式下被收窄」的工具调用 · Record one narrowed-away call.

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
        "汇总模式：工具 %s 已收窄（category=%s reason=%s）· summary mode narrowed "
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
# 工具策略 · Tool policy（交给 ``ToolRegistry.set_policy``）
# ══════════════════════════════════════════════════════════════════════

def allowed(name: str) -> bool:
    """该工具在汇总模式下是否可用（白名单判定）· Is this tool allowed?

    🔴 **fail-closed**：不在白名单里 = 不可用（未知 / 新增工具默认进不来）。
    """
    return str(name or "") in SUMMARY_ALLOWED


class SummaryPolicy:
    """汇总模式工具策略 · The summary-mode tool policy.

    只做两件事：**答「能不能用」**、**给拒绝文案**。``ToolRegistry`` 负责执行
    （过滤 schema + 拦执行 + 落审计），本类**不碰 registry 内部**。
    """

    def __init__(self, *, agent: str = "", wake: dict | None = None) -> None:
        self.agent = agent or ""
        self.wake = dict(wake or {})

    # ── 判定 ──
    def allows(self, name: str) -> bool:
        """白名单判定（fail-closed）· Allow-list decision."""
        return allowed(name)

    # ── 取证 ──
    def on_denied(self, name: str, *, params: Any = None, reason: str = "") -> None:
        """一次收窄落**有界环形记录** · Record one narrowed-away call.

        由 ``ToolRegistry`` 在拒绝路径回调（**可选钩子**：registry 只认
        ``allows`` / ``deny_message``，多出来的这一个不影响其它策略实现）。
        """
        record_refusal(name, reason=reason, wake=self.wake, params=params)

    # ── 文案 ──
    def deny_message(self, name: str) -> str:
        """拒绝文案（回给模型）· The model-facing refusal.

        带三件事：**为什么**（汇总模式）/ **这一条属于哪类动作** / **能用什么**。
        模型据此当轮就能改道成「汇报」，而不是反复重试同一个被拒的工具。
        """
        from shepherd.locales import LocaleManager

        category = tool_category(name)
        available = ", ".join(sorted(SUMMARY_ALLOWED))
        try:
            lm = LocaleManager(_lang())
            return lm.t(
                "tool.summary_mode_denied",
                tool=name, category=category, available=available,
            )
        except Exception as exc:  # noqa: BLE001 - 文案取不到**不得**静默放行
            logger.error(
                "汇总模式拒绝文案取不到（%s）⇒ 用兜底文案（仍然拒绝）: %s", name, exc,
            )
            return (
                f"⛔ Summary mode — '{name}' is not available in this turn "
                f"(category: {category}). Summarise / report only. "
                f"Available: {available}"
            )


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
        logger.warning("汇总模式默认 LocaleManager 初始化失败: %s", exc)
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
        logger.warning("汇总模式 set_locale 失败（lang=%s）: %s", lang, exc)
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
            "汇总模式：收窄已单独关闭（%s=false）⇒ 工具集回到现状，标记保留 · "
            "narrowing disabled, marker kept", NARROW_FLAG,
        )
        return None
    return policy_for(agent=agent, wake=wake)
