"""非本体消息卡片化 · Non-self message cards —— 「邮件投递」样式。

问题（用户裁定）· Why:

  分身消息 / 系统消息 / 其他智能体的消息，与**本体自己发的消息**在同一个会话里
  **长得一模一样** ⇒ 人类第一眼分不清「这是谁在说」；而本体对它们的总结又直接
  落在主线对话里 ⇒ **污染主线会话**。

⇒ 本层只做**加**法，两条规则（各段可单独关 —— 见 §三）:

  ① **非本体**的消息 ⇒ 以**卡片**发送，形态是明确的「邮件投递」样式
     （**有来源 / 有标题 / 有边界**）⇒ 人类**一眼能分辨这不是本体发的**。
  ② **本体自己**的消息 ⇒ **逐字保持现状**（不卡片化）——
     把本体的话也做成卡片，「卡片 = 非本体」这个判据当场失效（反而分不清）。

判据是**事实**，不是文案 · The judgement is a fact:

  「谁发的」与 :mod:`shepherd.gateway.outbound_identity` 的署名**同源**：
  署名非空（``本体名·N号``）= 分身（有号）；无号 = 本体。
  系统消息 / 其他智能体消息由调用方**显式声明**（``source=``）——
  与 ``sender=`` 同一条纪律：**调用方只传事实，形态由投递层决定**。

  与署名同理：本模块的取值**不进** ``locales``（它是事实）；进 ``locales`` 的
  是卡片的**框**（来源 / 类型 / 边界的字样），因为那才是文案。

失败语义 · Fail-open:

  开关读不到 / 拿不到渲染文案（无 ``t``）/ 适配器不支持卡片 ⇒
  **回落到**接线前的形态（``post+md`` 或 ``text``）——
  「形态问题」绝不等于「消息丢了」。判据拿不准时**按本体处理**（= 现状不变）。

Design: 设计 §L2.9（非本体消息卡片化 · **用户已审定**）
        Design: docs/design/gateway.md（出站分层 · 唯一投递层）
"""

from __future__ import annotations

import logging
from typing import Any, Callable, Optional

#: 卡片**类型事实**的词表真源（``non_self`` / ``report`` / ``channel`` / ``approval``）——
#: 本层**只读取**，不另立字面量（设计 §6.1「单一真源」）。无循环依赖：
#: ``card_trace`` 仅依赖 ``security.roles``。
from shepherd.gateway import card_trace

logger = logging.getLogger(__name__)

# ══════════════════════════════════════════════════════════════════════
# 来源 · Source（事实取值，不是文案）
# ══════════════════════════════════════════════════════════════════════

#: 本体自己发的（**唯一**不卡片化的来源）
SOURCE_SELF = "self"
#: 分身（本体派出的执行体 · 有号）
SOURCE_AVATAR = "avatar"
#: 系统消息（框架产出：告警 / 熔断 / 自动建 Story…）
SOURCE_SYSTEM = "system"
#: 其他智能体（笛子对端等）
SOURCE_OTHER_AGENT = "other_agent"

#: 全部合法来源 · All declared sources.
SOURCES = (SOURCE_SELF, SOURCE_AVATAR, SOURCE_SYSTEM, SOURCE_OTHER_AGENT)

#: 非本体来源（**这些才卡片化**）· The non-self subset.
NON_SELF_SOURCES = (SOURCE_AVATAR, SOURCE_SYSTEM, SOURCE_OTHER_AGENT)

#: 出站形态名（与 ``feishu_adapter`` 的 ``msg_type='card'`` 对齐）
CARD_MSG_TYPE = "card"

# ── 配置（默认值**只**写在 config_loader.DEFAULT_CONFIG）────────────────
CONFIG_FLAG = "gateway.non_self_card.enabled"
#: ② 本体对卡片的回复是否**挂回该卡片的话题**（关 ⇒ 回落主线回复）
CONFIG_TOPIC_REPLY = "gateway.non_self_card.topic_reply"
#: ③ 报表是否**排队等人类那一轮跑完**（关 ⇒ 到达即处理，接线前形态）
CONFIG_QUEUE_REPORTS = "gateway.non_self_card.queue_reports"
#: ③ 排队上限（秒）—— 超过即按到达处理（**绝不丢**）
CONFIG_QUEUE_MAX_WAIT = "gateway.non_self_card.queue_max_wait_seconds"

#: 回落到内置默认 —— **必须与 DEFAULT_CONFIG 一致**（单一真源在那边；这里的
#: 字面量只在「配置读取整个坏掉」时兜底，不是第二条真源）。
_FALLBACK_QUEUE_MAX_WAIT = 900

#: 来源 ⇒ 卡片「类型」一行用的文案键 · Source ⇒ locale key for the kind line.
_KIND_KEYS = {
    SOURCE_AVATAR: "card.non_self_kind_avatar",
    SOURCE_SYSTEM: "card.non_self_kind_system",
    SOURCE_OTHER_AGENT: "card.non_self_kind_agent",
}

# ── 卡片**类型事实** ⇒ 框文案键（kind 专用键优先，回落现状）───────────────
# 「哪一类卡片」是**事实**（:data:`card_trace.KIND_*`，由调用方显式声明）；
# 这里只把它映射到**框的字样**（抬头 / 类型标签 / 脚注）—— 取值本身**不进**
# ``locales``（与 ``source`` 同一纪律：事实不翻译，框才翻译）。
# 未登记 / 未声明 / 未知取值 ⇒ 查不到键 ⇒ 回落 ``non_self`` 现状（零回归）。
#: 类型事实 ⇒ 抬头文案键（回落 ``card.non_self_header``）
_KIND_HEADER_KEYS = {
    card_trace.KIND_REPORT: "card.non_self_header_report",
}
#: 类型事实 ⇒ 「类型」标签文案键（回落 :data:`_KIND_KEYS` 的 source 标签）
_KIND_LABEL_KEYS = {
    card_trace.KIND_REPORT: "card.non_self_kind_report",
}
#: 类型事实 ⇒ 脚注文案键（回落 ``card.non_self_boundary``）
_KIND_BOUNDARY_KEYS = {
    card_trace.KIND_REPORT: "card.non_self_boundary_report",
}

#: 来源 ⇒ 卡片头部配色 · Source → card header colour（**结构**在飞书侧渲染：
#: :data:`shepherd.gateway.feishu_card.SOURCE_HEADER_TEMPLATES`；这里只留**兼容别名**）
from shepherd.gateway.feishu_card import (  # noqa: E402 - 兼容别名（既有调用点）
    SOURCE_HEADER_TEMPLATES as _HEADER_TEMPLATES,
)


# ══════════════════════════════════════════════════════════════════════
# 开关 · Toggle（硬约束：新增层必须能**单独**关掉 ⇒ 回落普通消息）
# ══════════════════════════════════════════════════════════════════════

def enabled(agent: str = "") -> bool:
    """卡片化是否启用 · Is the non-self card layer enabled?（现读，不缓存）

    关掉 ⇒ 行为 = **接线前**：非本体消息照旧走 ``post+md`` / ``text``，
    本体消息本来就逐字不变。

    Args:
        agent: 空 = 实例层（全局默认）；非空 = 实例层 + 该 Profile 覆盖
            ⇒ **可按本体灰度**（一只羊出问题只关它这一只）。

    Returns:
        生效的布尔值。读取失败 ⇒ ``True``（默认开是单一真源；
        「开关自己坏掉」不该静默地把功能关掉 —— 那是另一种静默失败）。
    """
    try:
        from shepherd.config_loader import load_feature_flag

        return bool(load_feature_flag(CONFIG_FLAG, agent=agent or ""))
    except Exception as exc:  # noqa: BLE001 - 开关读取绝不拖垮投递
        logger.warning(
            "非本体消息卡片化开关读取失败（%s agent=%s）⇒ 按默认「开」处理: %s",
            CONFIG_FLAG, agent or "-", exc,
        )
        return True


def _flag(path: str, fallback: bool, *, agent: str = "") -> bool:
    """读一个布尔开关（读取失败 ⇒ 内置兜底 + 告警）· Read a bool switch.

    「开关自己坏掉」**不该静默地**把功能打开或关掉 —— 两种都有害，所以
    读取失败必须**出声**（告警 + 用与 ``DEFAULT_CONFIG`` 一致的兜底值）。
    """
    try:
        from shepherd.config_loader import load_feature_flag

        return bool(load_feature_flag(path, agent=agent or ""))
    except Exception as exc:  # noqa: BLE001 - 开关读取绝不拖垮投递
        logger.warning(
            "开关读取失败（%s agent=%s）⇒ 按兜底 %s 处理: %s",
            path, agent or "-", fallback, exc,
        )
        return fallback


def topic_reply_enabled(agent: str = "") -> bool:
    """② 是否把本体的回复**挂回卡片话题**（默认开）· Topic reply toggle."""
    return _flag(CONFIG_TOPIC_REPLY, True, agent=agent)


def queue_reports_enabled(agent: str = "") -> bool:
    """③ 报表是否**排队等人类那一轮跑完**（默认开）· Report queueing toggle."""
    return _flag(CONFIG_QUEUE_REPORTS, True, agent=agent)


def queue_max_wait_seconds(agent: str = "") -> int:
    """③ 排队上限（秒，默认 900）· Bounded wait for the human turn.

    🔴 **必须有上限**：无限等 = 一条报表可以永远不出现（结论被卡在队列里
       比「打扰一下」更坏）。超过上限 ⇒ **按到达处理**（绝不丢）。
    非法值（非正整数）⇒ 报错，不静默换数（与 ``storm_fuse._number`` 同一纪律）。
    """
    try:
        from shepherd.config_loader import load_config_value

        raw = load_config_value(CONFIG_QUEUE_MAX_WAIT, agent=agent or "")
    except Exception as exc:  # noqa: BLE001 - 配置整个不可用 ⇒ 兜底 + 告警
        logger.warning(
            "排队上限读取失败（%s）⇒ 用兜底 %s: %s",
            CONFIG_QUEUE_MAX_WAIT, _FALLBACK_QUEUE_MAX_WAIT, exc,
        )
        return _FALLBACK_QUEUE_MAX_WAIT
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise ValueError(f"config {CONFIG_QUEUE_MAX_WAIT} must be an int, got {raw!r}")
    if raw <= 0:
        raise ValueError(f"config {CONFIG_QUEUE_MAX_WAIT} must be > 0, got {raw!r}")
    return raw


# ══════════════════════════════════════════════════════════════════════
# 判定 · Source resolution
# ══════════════════════════════════════════════════════════════════════

def is_non_self(source: str) -> bool:
    """是否是**非本体**来源（只有这些卡片化）· Is this a non-self source?

    拿不准（空 / 未知 / 非法类型）⇒ ``False``（**按本体处理** = 现状不变）：
    判据宁可不升级形态，也不把本体自己的话误做成卡片。
    """
    return (source or "") in NON_SELF_SOURCES if isinstance(source, str) else False


def infer_source(byline: str = "") -> str:
    """从**署名**推来源（事实推事实）· Infer the source from the byline.

    署名非空 = ``本体名·N号`` = **分身**（有号）；无号 = **本体**。
    与 ``outbound_identity`` 的「本体无号、分身有号」同源 —— 这里不另立判据。
    """
    return SOURCE_AVATAR if (byline or "").strip() else SOURCE_SELF


def resolve_source(source: Optional[str], *, byline: str = "") -> str:
    """生效来源 = 调用方**显式声明** ＞ 署名推断 ＞ 本体（现状）· Effective source.

    未知的非空声明 ⇒ **告警 + 按本体处理**（不静默升级形态，也不假装认识它）。
    """
    declared = (source or "").strip() if isinstance(source, str) else ""
    if not declared:
        return infer_source(byline)
    if declared in SOURCES:
        return declared
    logger.warning(
        "unknown outbound source=%r ⇒ treated as self（形态回落现状）", declared,
    )
    return infer_source(byline)


# ══════════════════════════════════════════════════════════════════════
# 卡片构造 · Card builder（「邮件投递」：有来源 / 有标题 / 有边界）
# ══════════════════════════════════════════════════════════════════════

def kind_key(source: str) -> str:
    """来源 ⇒ 文案键（未声明来源 ⇒ 空串，调用方跳过该行）· Locale key for the kind."""
    return _KIND_KEYS.get(resolve_source(source), "")


def build_card(
    *,
    source: str,
    byline: str = "",
    title: str = "",
    body: str = "",
    kind: str = "",
    t: Optional[Callable[..., str]] = None,
) -> Optional[dict[str, Any]]:
    """构造「非本体消息」卡片（飞书 interactive）· Build the non-self message card.

    结构（**邮件投递**的骨架）::

        ┌ 📨 非本体消息 · {署名}          ← 有来源（抬头一眼可见）
        │ 来源：{署名}                     ← 来源（明确写出来）
        │ 类型：分身消息 / 系统消息 / …     ← 类型（三种非本体可辨）
        ├ ── 分隔 ──
        │ 标题：{标题}                     ← 有标题（摘要一句）
        │ {正文}                           ← 正文（**逐字不变**）
        ├ ── 分隔 ──
        └ ⚠️ 这不是本体发的消息 —— …        ← 有边界（本体在话题里回）

    Args:
        source: 来源（:data:`SOURCES`；本体 / 未知 ⇒ 返回 ``None`` ⇒ 不卡片化）
        byline: 署名（``本体名·N号``；空 = 未署名，卡片里写「（未署名）」）
        title: 标题（空 ⇒ 不出现标题行）
        body: 正文（**逐字保留**；本体消息本来就不到这里）
        kind: 卡片**类型事实**（:data:`card_trace.KIND_*`：``non_self`` / ``report`` /
            …；空 / 未知 ⇒ **按 non_self 现状**）—— 决定**抬头 / 类型 / 脚注**三者：
            先查 kind 专用文案键，查不到 ⇒ 回落现状（零回归）。
            这是**调用方声明的事实**（与 ``source`` 同一条纪律），**不是**模型自报。
        t: 渲染函数（``LocaleManager.t`` 同形）。``None`` ⇒ 返回 ``None``
            （**回落**接线前形态：拿不到文案就不升级形态）

    Returns:
        飞书交互卡片 dict；不该卡片化 / 拿不到渲染文案 ⇒ ``None``。

    🔴 **结构不在本层**：卡片 JSON（``config`` / ``header`` / ``elements``）由
    **飞书侧**渲染（:func:`shepherd.gateway.feishu_card.build_non_self_card`）——
    本层只给**文案**（走 ``locales``）与**来源 / 类型事实**（用户原则 2026-09-25：
    「卡片形式也是飞书适配器这边处理的」）。其他平台**不一定是卡片**。
    """
    src = resolve_source(source, byline=byline)
    if not is_non_self(src) or t is None:
        return None

    try:
        # 结构（卡片 JSON）在飞书侧 —— 只有文案与来源事实在本层组装
        from shepherd.gateway.feishu_card import build_non_self_card

        decl_kind = kind.strip() if isinstance(kind, str) else ""
        shown_by = (byline or "").strip() or t("card.non_self_from_unknown")
        # 类型标签：**kind 专用键优先**（如 report）⇒ 回落 source 标签（现状）
        kind_label = t(_KIND_LABEL_KEYS.get(decl_kind) or _KIND_KEYS[src])
        return build_non_self_card(
            source=src,
            # 抬头：kind 专用键优先 ⇒ 回落现状
            head_title=t(
                _KIND_HEADER_KEYS.get(decl_kind) or "card.non_self_header",
                by=shown_by,
            ),
            from_line=t("card.non_self_from", by=shown_by),
            kind_line=t("card.non_self_kind", kind=kind_label),
            title_line=(
                t("card.non_self_title", title=title.strip())
                if (title or "").strip()
                else ""
            ),
            body=body,
            # 脚注：kind 专用键优先 ⇒ 回落现状
            boundary_line=t(
                _KIND_BOUNDARY_KEYS.get(decl_kind) or "card.non_self_boundary"
            ),
        )
    except Exception as exc:  # noqa: BLE001 - 构造失败 ⇒ 回落形态，绝不丢消息
        logger.warning(
            "非本体消息卡片构造失败（source=%s）⇒ 回落接线前形态: %s", src, exc,
        )
        return None
