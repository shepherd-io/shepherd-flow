"""需求生命周期卡片 · Story lifecycle cards —— **意图层**（平台无关）。

为什么 · Why:

    「创建需求 / 归档需求 / 恢复需求」这三件事，过去是框架事件文本
    （``post`` + ``md`` 一大段四要素）。用户裁定：**改成卡片**，正文只留事实
    （名称 / 编号 / 流程 / 状态 / 下一步），底部一行 ``操作人 · 操作时间``。
    ——依据：生命周期通知改卡片（内部已归档）

    🔴 本模块只产出 :class:`~shepherd.message_form.RichForm`（**意图**）：
    卡片 JSON / ``interactive`` / ``msg_type`` 一律**不出现**在这里 ——
    「是不是卡片」由飞书适配器决定（见 ``tests/test_outbound_form_ownership.py``）。
    「发得出去吗、发不出去回落什么」也不在这里：出口是
    ``run_feishu._deliver_story_card``，回落由调用方负责（消息绝不丢）。

三个事件（事实，不是文案）:

    - :data:`EVENT_CREATED` —— 创建（头部 ``info`` ⇒ 蓝）
    - :data:`EVENT_ARCHIVED` —— 归档（头部 ``ok`` ⇒ 绿）
    - :data:`EVENT_RESTORED` —— 恢复（头部 ``warning`` ⇒ 橙）
    - :data:`EVENT_DONE` —— 验收通过（``done``）后的完成提示（头部 ``ok`` ⇒ 绿；
      **非审批**通知，不自动归档）

文案走 ``locales``（``story.card.*``）：卡片里每一个字都是**用户可见**的，
不在代码里硬编码双语 —— 与 ``approval/adapters.build_approval_intent`` 同一纪律。

去重 · Dedup:

    「同一条事件只发一次」：进程内 LRU（键 ``chat + story + event``，窗口
    :data:`DEDUP_WINDOW_SEC` = 5 分钟，带锁）。自动创建与工具创建可能同时触发，
    没有这道闸就会双发。测试用 :func:`reset_dedup` 清空。

Design: docs/design/gateway.md（出站分层 · 唯一投递层）
"""

from __future__ import annotations

import threading
import time
from datetime import datetime
from typing import Any

from ..locales import LocaleManager
from ..message_form import KIND_NOTICE, RichForm
from .issue_display import issue_key

# ── 事件名（**事实**取值，不是文案）· Event names ─────────────────────────
#: 需求已创建
EVENT_CREATED = "created"
#: 需求已归档
EVENT_ARCHIVED = "archived"
#: 需求已恢复（reopen）
EVENT_RESTORED = "restored"
#: 验收通过（``done``）后的完成提示 —— **非审批**通知（去重键用；不打开 approval）
EVENT_DONE = "done"

#: 操作人哨兵 —— 自动创建（文案走 ``story.card.operator_auto``，不硬编码）
OPERATOR_AUTO = "auto"

#: 归档前状态的语义取值 ⇒ 文案 key（``archived_from_status`` 是库里的原值）
_ARCHIVED_FROM_KEYS: dict[str, str] = {
    "open": "story.card.status_open",
    "assigned": "story.card.status_in_progress",
    "in_progress": "story.card.status_in_progress",
    "resolved": "story.card.status_resolved",
    "done": "story.card.status_done",
}

# ══════════════════════════════════════════════════════════════════════
# 文案拼装（全部走 locales）
# ══════════════════════════════════════════════════════════════════════


def _when(now: Any) -> str:
    """操作时间的显示形态 ``YYYY-MM-DD HH:MM`` · Normalize the operation time.

    用**通知发出时刻**（调用方不传 ⇒ ``now()``），不读库里的
    ``archived_at`` / ``resolved_at`` —— 补发通知不该显示旧时间（设计 §四）。
    已格式化的字符串原样透传（测试 / 外部集成用）。
    """
    if now is None:
        now = datetime.now()
    if hasattr(now, "strftime"):
        return now.strftime("%Y-%m-%d %H:%M")
    return str(now).strip()


def operator_label(operator: str | None, locale: str | None = None) -> str:
    """操作人显示名（**绝不为空**）· Operator label, never blank.

    - :data:`OPERATOR_AUTO` ⇒ 自动创建
    - 空 / 未给 ⇒ 智能体（回退文案，不能显示空白）
    - 其他 ⇒ 原样（``profile.name``，如「牧羊人」）
    """
    lm = LocaleManager(locale)
    raw = (operator or "").strip()
    if not raw:
        return lm.t("story.card.operator_fallback")
    if raw == OPERATOR_AUTO:
        return lm.t("story.card.operator_auto")
    return raw


def _footer(t: Any, operator: str | None, now: Any, locale: str | None) -> str:
    """底部备注：``操作人：X · 操作时间：YYYY-MM-DD HH:MM`` · Bottom note."""
    return t(
        "story.card.note",
        operator=operator_label(operator, locale),
        when=_when(now),
    )


def _body(t: Any, title: str, story_id: str, *, agent: str = "") -> str:
    """卡片正文：``key 名称`` **横向一行**（key 可带详情页链接）· Horizontal key + name."""
    name = (title or "").strip() or t("story.card.untitled")
    key = issue_key(story_id, agent=agent)
    return f"{key} {name}" if key else name


def archived_status_label(status_before: str, locale: str | None = None) -> str:
    """归档前状态的显示文案（未知 / 缺失 ⇒ 「已归档」）· Label of the prior status."""
    lm = LocaleManager(locale)
    key = _ARCHIVED_FROM_KEYS.get((status_before or "").strip().lower())
    return lm.t(key) if key else lm.t("story.card.status_unknown")


# ══════════════════════════════════════════════════════════════════════
# 三个事件的意图构造 · Intent builders
# ══════════════════════════════════════════════════════════════════════


def created_form(
    *,
    title: str,
    story_id: str,
    flow: str = "",
    phases: int = 0,
    first_phase: str = "",
    operator: str | None = None,
    now: Any = None,
    locale: str | None = None,
    agent: str = "",
) -> RichForm:
    """「需求已创建」（info ⇒ 蓝）· Created card intent.

    正文 = 名称 + 编号；字段只有「执行流程」「下一步」——**不写**来源 / 会话焦点。

    - 未指定 Flow ⇒ 执行流程「自定义」，下一步「沟通推进」（大模型与人类沟通推进；
      不提前教归档）。
    - 指定 Flow ⇒ 执行流程 = Flow 名 + 阶段数，下一步 = 该 Flow 的**第一个阶段**。
    """
    lm = LocaleManager(locale)
    t = lm.t
    flow_text = (
        t("story.card.flow_with_phases", flow=flow, phases=phases)
        if (flow or "").strip()
        else t("story.card.flow_custom")
    )
    if (flow or "").strip():
        next_text = (
            str(first_phase).strip()
            if (first_phase or "").strip()
            else t("story.card.next_flow_fallback")
        )
    else:
        next_text = t("story.card.next_custom")
    return RichForm(
        kind=KIND_NOTICE,
        title=t("story.card.created_title"),
        body=_body(t, title, story_id, agent=agent),
        fields={
            t("story.card.field_flow"): flow_text,
            t("story.card.field_next"): next_text,
        },
        status="info",
        footer=_footer(t, operator, now, locale),
        fields_vertical=True,
    )


def archived_form(
    *,
    title: str,
    story_id: str,
    status_before: str = "",
    operator: str | None = None,
    now: Any = None,
    locale: str | None = None,
    agent: str = "",
) -> RichForm:
    """「需求已归档」（ok ⇒ 绿）· Archived card intent.

    字段 = 「归档前状态」「撤销方式」；归档原因（``auto:done`` 之类）**不进正文**
    —— 那留在日志与审计里。
    """
    lm = LocaleManager(locale)
    t = lm.t
    return RichForm(
        kind=KIND_NOTICE,
        title=t("story.card.archived_title"),
        body=_body(t, title, story_id, agent=agent),
        fields={
            t("story.card.field_status_before"): archived_status_label(status_before, locale),
            t("story.card.field_undo"): t("story.card.undo_archived", story_id=story_id),
        },
        status="ok",
        footer=_footer(t, operator, now, locale),
        fields_vertical=True,
    )


def restored_form(
    *,
    title: str,
    story_id: str,
    new_status: str = "",
    operator: str | None = None,
    now: Any = None,
    locale: str | None = None,
    agent: str = "",
) -> RichForm:
    """「需求已恢复」（warning ⇒ 橙）· Restored card intent.

    恢复后状态：``open`` ⇒ 待办（还没进入执行态），其余 ⇒ 进行中。
    """
    lm = LocaleManager(locale)
    t = lm.t
    reopen_to_open = (new_status or "").strip().lower() == "open"
    return RichForm(
        kind=KIND_NOTICE,
        title=t("story.card.restored_title"),
        body=_body(t, title, story_id, agent=agent),
        fields={
            t("story.card.field_status_after"): t(
                "story.card.status_open" if reopen_to_open else "story.card.status_in_progress"
            ),
            t("story.card.field_next"): t("story.card.next_restored"),
        },
        status="warning",
        footer=_footer(t, operator, now, locale),
        fields_vertical=True,
    )


def phase_advanced_form(
    *,
    title: str,
    story_id: str,
    flow: str = "",
    phase_num: int | str = 0,
    phase_title: str = "",
    next_phase: str = "",
    all_done: bool = False,
    operator: str | None = None,
    now: Any = None,
    locale: str | None = None,
    agent: str = "",
) -> RichForm:
    """「阶段已推进 / 阶段全部完成」（info 蓝 / ok 绿）· Phase advanced card.

    卡片是**关键事件**的载体（用户裁定 2026-12-02）：阶段推进不再发一行文本。
    字段只有「执行流程 / 当前阶段 / 下一步」，竖向排列；正文 key + 名称横向一行。
    """
    lm = LocaleManager(locale)
    t = lm.t
    flow_text = (flow or "").strip() or t("story.card.flow_custom")
    if all_done:
        current = t("story.card.phase_all_done")
        next_text = t("story.card.next_complete")
    else:
        current = t(
            "story.card.phase_current", num=phase_num, title=phase_title or "—"
        )
        next_text = (next_phase or "").strip() or t("story.card.next_continue")
    return RichForm(
        kind=KIND_NOTICE,
        title=t(
            "story.card.phase_all_done_title"
            if all_done
            else "story.card.phase_advanced_title"
        ),
        body=_body(t, title, story_id, agent=agent),
        fields={
            t("story.card.field_flow"): flow_text,
            t("story.card.field_current_phase"): current,
            t("story.card.field_next"): next_text,
        },
        status="ok" if all_done else "info",
        footer=_footer(t, operator, now, locale),
        fields_vertical=True,
    )


def phase_rejected_form(
    *,
    title: str,
    story_id: str,
    flow: str = "",
    reason: str = "",
    operator: str | None = None,
    now: Any = None,
    locale: str | None = None,
    agent: str = "",
) -> RichForm:
    """「阶段推进被拒」（warning 橙）· Phase advance rejected card."""
    lm = LocaleManager(locale)
    t = lm.t
    return RichForm(
        kind=KIND_NOTICE,
        title=t("story.card.phase_rejected_title"),
        body=_body(t, title, story_id, agent=agent),
        fields={
            t("story.card.field_flow"): (flow or "").strip()
            or t("story.card.flow_custom"),
            t("story.card.field_reason"): (reason or "").strip()
            or t("story.card.reason_unknown"),
        },
        status="warning",
        footer=_footer(t, operator, now, locale),
        fields_vertical=True,
    )


# ══════════════════════════════════════════════════════════════════════
# 执行终态 · Execution terminal cards
# ══════════════════════════════════════════════════════════════════════


def resolved_form(
    *,
    title: str,
    story_id: str,
    flow: str = "",
    operator: str | None = None,
    now: Any = None,
    locale: str | None = None,
    agent: str = "",
) -> RichForm:
    """「执行完成 · 等待人类验收」（info 蓝）· Resolved awaiting acceptance.

    执行侧只到 ``resolved``；``done`` 必须由人类验收。卡片把这一步明确写出来，
    并给出人类验收入口（授权卡按钮 / ``/验收``），不让「等验收」变成静默卡住。
    """
    lm = LocaleManager(locale)
    t = lm.t
    return RichForm(
        kind=KIND_NOTICE,
        title=t("story.card.resolved_title"),
        body=_body(t, title, story_id, agent=agent),
        fields={
            t("story.card.field_flow"): (flow or "").strip()
            or t("story.card.flow_custom"),
            t("story.card.field_result"): t("story.card.result_resolved"),
            t("story.card.field_next"): t("story.card.next_confirm_done"),
        },
        status="info",
        footer=_footer(t, operator, now, locale),
        fields_vertical=True,
    )


def completed_form(
    *,
    title: str,
    story_id: str,
    flow: str = "",
    operator: str | None = None,
    now: Any = None,
    locale: str | None = None,
    agent: str = "",
) -> RichForm:
    """「验收通过」（ok 绿）· Done card, after human acceptance."""
    lm = LocaleManager(locale)
    t = lm.t
    return RichForm(
        kind=KIND_NOTICE,
        title=t("story.card.completed_title"),
        body=_body(t, title, story_id, agent=agent),
        fields={
            t("story.card.field_flow"): (flow or "").strip()
            or t("story.card.flow_custom"),
            t("story.card.field_result"): t("story.card.result_done"),
            t("story.card.field_next"): t("story.card.next_archive"),
        },
        status="ok",
        footer=_footer(t, operator, now, locale),
        fields_vertical=True,
    )


# ══════════════════════════════════════════════════════════════════════
# 去重闸（进程内 LRU）· Dedup gate
# ══════════════════════════════════════════════════════════════════════

#: 去重窗口（秒）—— 同一条事件在此窗口内只发一次
DEDUP_WINDOW_SEC = 300.0

#: ``键 ⇒ 上次认领时刻``（进程内；网关重启即忘 —— 通知是即时旁路，不是台账）
_recent: dict[str, float] = {}
_recent_lock = threading.Lock()


def _dedup_key(chat_id: str, story_id: str, event: str) -> str:
    return f"{(chat_id or '').strip()}|{(story_id or '').strip()}|{(event or '').strip()}"


def claim(
    chat_id: str,
    story_id: str,
    event: str,
    *,
    now: float | None = None,
    window: float = DEDUP_WINDOW_SEC,
) -> bool:
    """认领一条事件（**原子**）· Claim an event for delivery.

    Returns:
        ``True`` —— 窗口内第一次（**应当**发出）；
        ``False`` —— 窗口内已发过（调用方跳过，不重复打扰）。
    """
    ts = time.time() if now is None else float(now)
    key = _dedup_key(chat_id, story_id, event)
    with _recent_lock:
        # 清掉过期条目（一条通知最多 5 分钟有效 ⇒ 表不会长成泄漏）
        for stale in [k for k, seen in _recent.items() if ts - seen > window]:
            _recent.pop(stale, None)
        last = _recent.get(key)
        if last is not None and ts - last <= window:
            return False
        _recent[key] = ts
        return True


def reset_dedup() -> None:
    """清空去重表（测试用）· Clear the dedup table (tests)."""
    with _recent_lock:
        _recent.clear()


def release(chat_id: str, story_id: str, event: str) -> None:
    """释放一次未成功的认领（发送失败后可重试）· Release a failed claim.

    ``claim()`` 是**发送前**的原子占位；卡片没发出去时必须放回，否则 5 分钟
    窗口内的重试会被误判成「已发过」而静默跳过。
    """
    key = _dedup_key(chat_id, story_id, event)
    with _recent_lock:
        _recent.pop(key, None)


def dedup_size() -> int:
    """当前去重表条目数（测试 / 排障用）· Number of live dedup entries."""
    with _recent_lock:
        return len(_recent)


__all__ = [
    "DEDUP_WINDOW_SEC",
    "EVENT_ARCHIVED",
    "EVENT_CREATED",
    "EVENT_DONE",
    "EVENT_RESTORED",
    "OPERATOR_AUTO",
    "archived_form",
    "archived_status_label",
    "claim",
    "completed_form",
    "created_form",
    "dedup_size",
    "operator_label",
    "phase_advanced_form",
    "phase_rejected_form",
    "reset_dedup",
    "release",
    "resolved_form",
    "restored_form",
]
