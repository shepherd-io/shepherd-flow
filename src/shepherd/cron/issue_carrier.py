"""Story 载体 — 定时任务作为 Story 的定时触发器。

对应 ``docs/design/scheduling.md`` §2.3（Story 在两个智能体参与模式中的作用）+ §五 5.2（编排声明）。

三件事：

1. **定位/复用 Story 实例**（不是每次新建）—— 由任务声明的绑定模式决定：

   - ``singleton`` 单例：长期运营复用同一条 Story（binding_key 恒定）
   - ``per_run``   每次新建：每次执行产生一条新 Story（binding_key = 运行标记）
   - ``window``    窗口期：按周期滚动（binding_key = 窗口键，如 ``week:2026-W37``）

2. **执行前加载 Story 的当前阶段与技能** —— 智能体介入时能明确三件事：
   当前处于哪个阶段 / 遇到意外如何规避（前因与既往结论）/ 失败为何可分析。

3. **执行后把结论与进展写回 Story** —— 阶段任务 + 进度日志（§2.3）；下一次执行
   （或下一次接手的智能体）能读到上一次的结论，失败可依据历史被分析。写回的这条
   「执行记录」= **一轮**，且带**触发方式**（``scheduled`` 定时到达 / ``manual`` 人工触发，
   ``v1.7 §二②``）—— 轮次不由时间定义，时间只是一种触发方式。

设计取舍（与设计文档的偏差见任务评论）：

- Story 的阶段来自 **Flow 模板**，因此「声明 Story 绑定」必须同时声明 Flow
  （绑定模式非 none 而 flow 为空 → 创建任务时即报错，不入库）。
- 未声明 binding 的既有任务默认 ``none``，行为与第二批完全一致（向后兼容）。
- 写回落在 Story 的**当前阶段**下一条「执行记录」任务 + 进度日志；不调用
  ``refresh_phase_statuses``，避免定时任务替智能体推进阶段（推进仍由 story_flow 的 advance
  的检查点把关）。

Design: docs/design/scheduling.md
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from .storage import (
    CronError,
    TRIGGER_MANUAL,
    TRIGGER_SCHEDULED,
    _fmt,
    _now,
    _tx,
    ensure_schema,
    get_story_binding,
    normalize_trigger_kind,
    put_story_binding,
    touch_story_binding,
)

logger = logging.getLogger("shepherd.cron.issue_carrier")

# Story 绑定模式（§2.3）：none 不建 Story（默认，向后兼容）
STORY_BINDING_MODES = ("none", "singleton", "per_run", "window")

#: **循环 Story** 的绑定模式（``v1.3 §六 缺口 2``）——
#: 长存复用（同一条 Story 承载多轮），因此**不随单次交付归档**。
#: 归档规则（``flow/db.py::auto_archive_reason``）据此区分「一次性」与「循环」——
#: 判据是「创建归属 × 绑定模式」两个维度，单看创建归属不够。
RECURRING_BINDING_MODES: tuple[str, ...] = ("singleton", "window")

# 窗口期粒度（binding=window 时必填）
WINDOW_GRAINS = ("day", "week", "month")

# 智能体上下文里注入的既往结论条数（§十五：Story 会增长，装载需有节制）
CONTEXT_LOG_LIMIT = 5

# 执行记录任务标题前缀（人工排查时一眼可辨）
#: **定时**触发的轮次（既定字面量，向后兼容）
RUN_TASK_PREFIX = "⏱ 定时执行 · cron run"

#: **人工**触发的轮次（``cron run-once`` / 修好失败后的重跑，v1.7 §二②③）。
#: 不能复用「定时执行」字面量：标题是人排查时的第一入口，把手动重跑标成定时，
#: 等于记录了一个**与事实相反**的结论 —— 这正是「记录触发方式」要避免的事。
RUN_TASK_PREFIX_MANUAL = "⏱ 手动执行 · cron run"

#: 触发方式 → 执行记录任务标题前缀（**扩展位**：新增触发方式时在此补一行）
RUN_TASK_PREFIXES: dict[str, str] = {
    TRIGGER_SCHEDULED: RUN_TASK_PREFIX,
    TRIGGER_MANUAL: RUN_TASK_PREFIX_MANUAL,
}

#: 触发方式 → 写回进度日志时的人类可读标签
TRIGGER_LABELS: dict[str, str] = {
    TRIGGER_SCHEDULED: "定时任务 · scheduled",
    TRIGGER_MANUAL: "定时任务 · manual",
}

# Story 标题前缀（明确「这条 Story 由哪条定时任务承载」）
TITLE_PREFIX = "[cron:{job_id}] "

# Story 正文（完整需求）截断长度
CONTENT_LIMIT = 1200
# 注入上下文的正文截断长度
CONTEXT_CONTENT_LIMIT = 400

# 写回 Story 的结论长度上限。必须显著大于「投递消息」用的 300 —— 接力（§五）的
# 结论是分步累积的，截得太短会把后几步的结论丢掉，Story 就失去「跨执行延续」的意义
# （§2.3）。仍设上限是因为 Story 会随执行增长，写回不能无限膨胀（§十五）。
WRITEBACK_SUMMARY_LIMIT = 1500


class StoryUnavailable(RuntimeError):
    """Story 载体不可用（flow 库不可读 / Story 记录缺失）—— 明确失败，不静默降级。"""


@dataclass
class StoryBinding:
    """一次执行所使用的 Story 实例（定位或新建的结果）。"""

    job_id: str
    story_id: str
    mode: str
    binding_key: str
    window_key: str | None = None
    created: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "story_id": self.story_id,
            "mode": self.mode,
            "binding_key": self.binding_key,
            "window_key": self.window_key,
            "created": self.created,
        }


# ── 绑定模式声明校验（任务定义时）────────────────────────────

def validate_story_declaration(
    *,
    participation: str,
    flow: str | None,
    story_binding: str | None,
    story_window: str | None,
) -> tuple[str | None, str, str | None]:
    """校验 Story 触发声明（§2.3 由任务声明绑定模式），返回规范化后的三元组。

    Raises:
        CronError: 声明不自洽 —— 创建/修改任务时即拦下，不入库。

    规则：

    - 纯脚本任务不建 Story（§十二「纯脚本任务不建 Story」）→ 不得声明 flow / binding
    - 绑定模式非 none 必须同时声明 flow（阶段来自模板，没有模板就没有阶段可载）
    - binding=window 必须声明粒度；非 window 不得声明粒度
    - flow 必须能解析出阶段模板（否则 Story 无阶段可载，智能体无法阶段感知）
    """
    mode = (participation or "script").strip()
    flow_name = (flow or "").strip() or None
    binding = (story_binding or "").strip() or None
    window = (story_window or "").strip().lower() or None

    if mode not in ("hybrid", "agent"):
        if flow_name or binding:
            raise CronError(
                "纯脚本任务不建 Story · script jobs declare neither flow nor story binding"
            )
        return None, "none", None

    if binding is not None and binding not in STORY_BINDING_MODES:
        raise CronError(
            f"未知 Story 绑定模式 · unknown story binding: {binding!r} "
            f"(valid: {', '.join(STORY_BINDING_MODES)})"
        )

    if flow_name:
        if binding == "none":
            raise CronError(
                "声明了 Flow 模板却不要 Story 承载 · flow requires a story binding "
                "(Story 的阶段性来自 Flow 模板)"
            )
        binding = binding or "singleton"  # flow 即启用 Story 载体，默认单例复用
    else:
        if binding and binding != "none":
            raise CronError(
                f"Story 绑定 {binding!r} 必须同时声明 Flow 模板 · story binding requires "
                "--flow（阶段来自模板，Story 才能被智能体接续）"
            )

    if binding in (None, "none"):
        if window:
            raise CronError("未启用 Story 载体，不得声明窗口期 · story-window without binding")
        return None, "none", None

    if binding == "window":
        if not window:
            raise CronError("窗口期绑定必须声明粒度 · story-window is required for binding=window")
        if window not in WINDOW_GRAINS:
            raise CronError(
                f"未知窗口期粒度 · unknown story-window: {window!r} "
                f"(valid: {', '.join(WINDOW_GRAINS)})"
            )
    elif window:
        raise CronError("窗口期粒度仅适用于绑定模式 window · story-window is window-only")

    # Flow 模板必须能解析出阶段（否则 Story 立不起来「当前阶段」）
    from ..flow.templates import resolve_flow_phases

    phases = resolve_flow_phases(flow_name)
    if not phases:
        raise CronError(
            f"未知 Flow 模板（无阶段模板）· unknown flow template: {flow_name!r} — "
            "Story 没有阶段可载，智能体无法阶段感知"
        )
    return flow_name, binding, window


# ── 窗口键 ────────────────────────────────────────────────

def window_key(grain: str, now: datetime | None = None) -> str:
    """窗口期键 · Window key —— 同一窗口内的多次执行复用同一条 Story。"""
    g = (grain or "").strip().lower()
    ts = now or _now()
    if g == "day":
        return f"day:{ts.strftime('%Y-%m-%d')}"
    if g == "week":
        iso_year, iso_week, _ = ts.isocalendar()
        return f"week:{iso_year}-W{iso_week:02d}"
    if g == "month":
        return f"month:{ts.strftime('%Y-%m')}"
    raise CronError(f"未知窗口期粒度 · unknown story-window: {grain!r}")


def binding_key(
    job_or_mode: dict[str, Any] | str,
    *,
    run_marker: str = "",
    now: datetime | None = None,
) -> str | None:
    """由绑定模式派生绑定键（定位 Story 实例的唯一坐标）。"""
    if isinstance(job_or_mode, str):
        mode, window = job_or_mode, None
    else:
        mode = str(job_or_mode.get("story_binding") or "none")
        window = job_or_mode.get("story_window")
    if mode == "singleton":
        return ""
    if mode == "per_run":
        return run_marker or f"run:{_fmt(now or _now())}"
    if mode == "window":
        return window_key(str(window or ""), now)
    return None


# ── 轮次触发方式（v1.7 §二②）──────────────────────────────
# 「**轮次不由时间定义 —— 时间只是一种触发方式**」：一轮 = 一次唤醒 = 一次执行，
# 无论成功与失败都算一轮。触发方式只是这一轮的属性，记录它是为了让排查时能分辨
# 「这次是定时的，还是我手动跑的」（失败后修好再手动跑一次 = 该任务的又一轮）。

def run_task_prefix(trigger_kind: str = TRIGGER_SCHEDULED) -> str:
    """轮次触发方式 → 执行记录任务标题前缀。

    Raises:
        CronError: 未知触发方式（**不静默套用定时口径** —— 记错比不记更坏）。
    """
    kind = normalize_trigger_kind(trigger_kind)
    return RUN_TASK_PREFIXES[kind]


def trigger_kind_of_title(title: str) -> str | None:
    """从执行记录任务标题反解触发方式 —— 「可查」的那一半。

    轮次记录落在 Story 上（执行记录任务 + 进度日志）之后，不看运行日志也能分辨
    某轮是定时还是手动。查不出来 → ``None``（不是载体写的轮次记录，不瞎猜）。
    """
    text = str(title or "")
    for kind, prefix in RUN_TASK_PREFIXES.items():
        if text.startswith(prefix):
            return kind
    return None


# ── 定位 / 复用 Story 实例 ─────────────────────────────────

def resolve_story(
    job: dict[str, Any],
    *,
    run_marker: str = "",
    now: datetime | None = None,
) -> StoryBinding | None:
    """定位或新建本次执行使用的 Story 实例（§2.3：不是每次新建）。

    Returns:
        StoryBinding；任务未启用 Story 载体（binding=none）时返回 None。

    Raises:
        StoryUnavailable: flow 库不可读 / Story 写入失败 —— 明确失败，不静默跳过。
    """
    mode = str(job.get("story_binding") or "none").strip() or "none"
    if mode == "none":
        return None

    job_id = str(job.get("id") or "")
    key = binding_key(job, run_marker=run_marker, now=now)
    if key is None:
        raise StoryUnavailable(f"无法派生绑定键 · cannot derive binding key: mode={mode!r}")
    wk = key if mode == "window" else None

    existing = get_story_binding(job_id, key)
    if existing:
        story_id = str(existing["issue_id"])
        if issue_exists(story_id):
            touch_story_binding(job_id, key)
            logger.info("Cron job %s 复用 Story %s (mode=%s)", job_id, story_id, mode)
            return StoryBinding(job_id, story_id, mode, key, wk, created=False)
        # Story 被删除 / 归档清理 → 同名键重新创建（记录仍在，只是实例换了）
        logger.warning(
            "Cron job %s 绑定的 Story %s 已不存在 → 重新创建 · story gone, recreating",
            job_id, story_id,
        )

    story_id = create_carrier_story(job, window_key_value=wk)
    put_story_binding(job_id, key, story_id, mode=mode, window_key=wk)
    logger.info("Cron job %s 新建 Story %s (mode=%s, key=%s)", job_id, story_id, mode, key or "-")
    return StoryBinding(job_id, story_id, mode, key, wk, created=True)


def issue_exists(story_id: str) -> bool:
    from ..flow import db as flow_db

    try:
        flow_db.ensure_schema()
        return flow_db.get_issue_opt(story_id) is not None
    except Exception as exc:  # noqa: BLE001 - flow 库不可读 → 明确失败
        raise StoryUnavailable(f"Story 库不可读 · flow db unavailable: {exc}") from exc


def is_recurring_story(story_id: str) -> bool | None:
    """这条 Story 是不是「**循环 Story**」· Is this a recurring story?（D4 归档规则的输入）

    循环 Story = 绑定模式 ∈ :data:`RECURRING_BINDING_MODES`（``singleton`` / ``window``）——
    它**长存复用**（365 天 = 一条 Story + 365 条轮次，``v1.7 §二``），
    因此**不随单次交付归档**；按轮归档会把「跨执行延续」的载体本身毁掉。

    为什么由**载体**回答这个问题：绑定模式是**这里**的概念（``cron_story_bindings``），
    ``flow`` 层不该知道 cron 的绑定词汇 —— 归档规则只问「是不是循环」这一个是/否。

    Args:
        story_id: 要判定的 Story

    Returns:
        ``True``  —— 是循环 Story（**不归档**）
        ``False`` —— 绑定记录在册且是一次性（``per_run``）
        ``None``  —— **查无绑定记录**（这条 Story 不来自定时载体，或绑定已被清理）
                     ⇒ 调用方按「判不出来」处理（保守不动，见 ``flow.db.auto_archive_reason``）

    Raises:
        CronError / sqlite3 异常: runtime.db 不可读 —— **不吞**：
            读库失败与「查无记录」是两件事（前者要留痕，后者是正常状态），
            由调用方（``flow/avatar_wake.py``）决定「判不出来就不归档」并记日志。
    """
    sid = (story_id or "").strip()
    if not sid:
        return None
    ensure_schema()
    with _tx() as conn:
        rows = conn.execute(
            "SELECT mode FROM cron_story_bindings WHERE issue_id = ?", (sid,)
        ).fetchall()
    modes = {str(r["mode"] or "").strip() for r in rows}
    if not modes:
        return None
    # 任一绑定是循环模式 ⇒ 这条 Story 会被复用（多个 job 共绑同一 Story 时取最保守）
    return bool(modes & set(RECURRING_BINDING_MODES))


def _carrier_reply_channel(job: dict[str, Any]) -> tuple[str, str]:
    """任务的投递目标 → ``(reply_channel, source_ref)``（统一触发源的回程字段）。

    - 显式目标（``feishu:oc_x`` / ``flute:agent``）→ 通道 + 目标串，可直接回投
    - ``home`` / ``origin`` → 通道=feishu（实际会话在**执行时**才解析：归属主频道 /
      创建会话），source_ref 留空 —— 目标不允许在此处瞎猜（猜错 = 发到错误的人）。

    Returns:
        (reply_channel, source_ref)
    """
    declared = str(job.get("delivery_target") or "home").strip()
    if ":" in declared:
        platform, _ident = declared.split(":", 1)
        return (platform.strip().lower() or "feishu"), declared
    return "feishu", ""


def create_carrier_story(job: dict[str, Any], *, window_key_value: str | None = None) -> str:
    """为任务创建承载 Story（标题带任务标识 + 窗口键，阶段来自 Flow 模板）。

    **统一触发源**：改走 ``trigger_issue`` —— 来源（cron / job_id）与回程通道随
    Story 落库，终态交付时才知道该回给谁；flow 绑定仍按任务的 ``flow`` 字段显式指定
    （绑定模式行为不变：singleton / per_run / window 由调用方解析后传 story_id 复用）。
    """
    from ..flow import trigger as story_trigger

    job_id = str(job.get("id") or "")
    name = str(job.get("name") or job_id)
    title = TITLE_PREFIX.format(job_id=job_id) + name
    if window_key_value:
        title += f" · {window_key_value.split(':', 1)[-1]}"

    content = _story_content(job)
    assignee = _first_assignee(job) or str(job.get("owner") or "")
    reply_channel, source_ref = _carrier_reply_channel(job)
    flow_name = str(job.get("flow") or "").strip()

    try:
        result = story_trigger.trigger_issue(story_trigger.IssueTrigger(
            source_type=story_trigger.SOURCE_CRON,
            title=title,
            content=content,
            assignee=assignee,
            source_ref=source_ref,
            reply_channel=reply_channel,
            flow=flow_name,
            # 来源口径（R4/B3）：job 的 flow 是**操作者经 CLI 显式配置**的
            # （``shepherd cron create --flow …``）⇒ 这才是 `explicit`（人类显式指定）。
            # 不传的话会被按「机械来源（scanner）」落库，等于否定了人的决定。
            flow_source=story_trigger.BIND_SOURCE_EXPLICIT,
            # ── 创建归属（v1.3「归属决定归档」）──────────────────────────
            # **机械写入**：定时路径的创建者就是定时器本身 —— 由载体显式给出，
            # 既不依赖 job 配置，也不靠人记得传（触发器的同类兜底见
            # ``trigger.resolve_creator_incarnation``）。
            # ⚠️ 定时器此刻**没有具现编号**（自造执行现场正是 D1 要治的病）；
            #    接上唤醒入口后，这一行改为传该入口返回的具现编号
            #    （``avatar.incarnation_ref(agent, number)``）。
            created_by_incarnation=story_trigger.CREATOR_TIMER,
        ))
    except StoryUnavailable:
        raise
    except Exception as exc:  # noqa: BLE001 - 建 Story / 建阶段失败 → 明确失败
        raise StoryUnavailable(f"Story 创建失败 · cannot create story: {exc}") from exc
    return result.story_id


def _story_content(job: dict[str, Any]) -> str:
    """Story 正文 = 任务的持久说明（前因），供后续接手者理解来龙去脉。"""
    lines = [
        f"由定时任务承载 · Cron-carried story",
        f"- 任务 · Job: {job.get('id')} {job.get('name')}",
        f"- 归属智能体 · Owner: {job.get('owner')}",
        f"- Flow 模板 · Flow: {job.get('flow')}",
        f"- 绑定模式 · Binding: {job.get('story_binding')}"
        + (f"（{job.get('story_window')}）" if job.get("story_window") else ""),
    ]
    if job.get("skills"):
        lines.append(f"- 技能集 · Skills: {job.get('skills')}")
    if job.get("agent_segment"):
        lines.append(f"- 智能体接管环节 · Agent segment: {job.get('agent_segment')}")
    if job.get("prompt"):
        lines.append("")
        lines.append("任务说明 · Task brief:")
        lines.append(str(job.get("prompt"))[:CONTENT_LIMIT])
    return "\n".join(lines)


def _first_assignee(job: dict[str, Any]) -> str:
    """静态编排时用第一步的承接者作为 Story 的 assignee（首个接手的人）。"""
    try:
        steps = json.loads(str(job.get("steps") or "[]"))
    except Exception:  # noqa: BLE001 - 声明非法时由校验层拦截，这里只做兜底
        return ""
    if isinstance(steps, list) and steps and isinstance(steps[0], dict):
        return str(steps[0].get("assignee") or "")
    return ""


# ── 执行前：Story 上下文注入（§2.3 三件事）──────────────────

def build_story_context(
    job: dict[str, Any],
    binding: StoryBinding,
    *,
    log_limit: int = CONTEXT_LOG_LIMIT,
) -> str:
    """构造注入智能体的 Story 上下文 —— 当前阶段 / 前因与既往结论 / 失败依据。"""
    from ..flow import db as flow_db

    story_id = binding.story_id
    try:
        flow_db.ensure_schema()
        story = flow_db.get_issue(story_id)
        phases = flow_db.get_story_phases(story_id)
        current = flow_db.current_phase(story_id)
        logs = flow_db.recent_progress_logs(story_id, limit=log_limit)
    except Exception as exc:  # noqa: BLE001 - 读不到就明确失败（不注入半截上下文）
        raise StoryUnavailable(f"Story 上下文不可读 · cannot read story context: {exc}") from exc

    lines = [
        "【📋 Story 载体 · Story carrier】（§2.3 控制面 —— 阶段感知 / 意外规避 / 失败可分析）",
        f"- story_id: {story_id} · {story.title}",
        f"- 状态 · Status: {story.status} · 绑定模式 · Binding: {binding.mode}"
        + (f"（{binding.window_key}）" if binding.window_key else ""),
        "",
        "## 1. 当前阶段 · Current phase",
    ]
    if phases:
        lines.append("阶段进度 · Phases:")
        for p in phases:
            mark = " ← 当前阶段 · current" if current and p.id == current.id else ""
            lines.append(f"  {p.sequence}. [{p.status}] {p.title}{mark}")
        if current:
            lines.append(
                f"从这里继续 · Resume at: **{current.title}**（不要重新推断「我该做什么」，"
                "阶段就是答案）"
            )
        else:
            lines.append("所有阶段均已完成 —— 本次执行为补充/复盘/维护，勿擅自重开阶段。")
    else:
        lines.append("（该 Story 暂无阶段 —— 按任务说明执行，结论仍会写回本 Story）")

    lines.append("")
    lines.append("## 2. 前因与既往结论 · Prior context & conclusions")
    if story.content:
        content = story.content.strip()
        lines.append(f"需求/任务说明 · Brief: {content[:CONTEXT_CONTENT_LIMIT]}")
    if logs:
        for row in logs:
            blockers = _blockers_text(row.get("blockers"))
            line = f"- [{row.get('created_at')}] {row.get('status')} · {row.get('summary') or '-'}"
            if blockers:
                line += f"（阻塞 · blockers: {blockers}）"
            lines.append(line)
    else:
        lines.append("- （首次执行，无既往结论 · no prior conclusions）")

    lines.append("")
    lines.append("## 3. 失败依据 · Failure basis（失败为何可分析）")
    fail_count = int(job.get("fail_count") or 0)
    lines.append(f"- 连续失败计数 · fail_count: {fail_count}")
    last_error = job.get("last_error")
    if last_error:
        lines.append(f"- 上次失败原因 · last error: {str(last_error)[:300]}")
    history = recent_failures(job)
    for row in history:
        lines.append(f"- [{row.get('started_at')}] {row.get('status')} · {row.get('error') or '-'}")
    if not history and not last_error:
        lines.append("- （无失败历史 · no recorded failures）")
    lines.append(
        "- 判断指引 · How to judge: 失败属于上述哪个阶段 / 此前是否发生过（见既往结论）/"
        "重试、调整还是暂停，都要能回答——这是 Story 存在的理由。"
    )
    return "\n".join(lines)


def recent_failures(job: dict[str, Any], *, limit: int = 3) -> list[dict[str, Any]]:
    """读取该任务最近的失败运行记录（失败依据的一部分）。"""
    import sqlite3

    from .storage import _get_db_path

    job_id = str(job.get("id") or "")
    if not job_id:
        return []
    try:
        conn = sqlite3.connect(_get_db_path(), timeout=10)
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            """SELECT status, started_at, completed_at, error FROM cron_run_log
               WHERE job_id = ? AND status NOT IN ('ok', 'skipped')
               ORDER BY id DESC LIMIT ?""",
            (job_id, int(limit)),
        ).fetchall()
        conn.close()
    except sqlite3.Error as exc:  # pragma: no cover - 读日志失败不影响执行
        logger.warning("读取失败历史失败 · cannot read run log: %s", exc)
        return []
    return [dict(r) for r in rows]


def _blockers_text(raw: Any) -> str:
    if not raw:
        return ""
    try:
        parsed = json.loads(raw) if isinstance(raw, str) else raw
    except Exception:  # noqa: BLE001
        return str(raw)[:200]
    if isinstance(parsed, list):
        return "；".join(str(x) for x in parsed)[:200]
    return str(parsed)[:200]


# ── 执行后：结论与进展写回 Story ─────────────────────────────

def write_back(
    job: dict[str, Any],
    binding: StoryBinding,
    *,
    status: str,
    summary: str,
    blockers: list[str] | None = None,
    artifacts: list[str] | None = None,
    run_marker: str = "",
    trigger_kind: str = TRIGGER_SCHEDULED,
) -> dict[str, Any]:
    """把本次执行的结论与进展写回 Story（§2.3）—— 一条「执行记录」任务 = 一次执行 = **一轮**。

    落在**当前阶段**下一条「执行记录」任务 + 进度日志：

    - 成功 → 任务 done，进度日志 status=done
    - 失败 → 任务 in_progress + 阻塞项（失败依据，供下一次执行与人工分析）
    - **触发方式**（v1.7 §二②）：``trigger_kind`` 落进任务标题前缀与进度日志抬头，
      于是这一轮的「轮次标识 / 触发方式 / 起止 / 结果」四项齐备、事后可查。
      缺省 ``scheduled``（定时是默认触发方式）；人工触发由调用方显式传 ``manual``。

    Args:
        trigger_kind: ``scheduled``（定时到达）| ``manual``（人工触发）。
            未知取值 → :class:`CronError`（不静默归一到 scheduled）

    Returns:
        {channel, story_id, phase_id, task_id, report_id, status, trigger_kind}
    """
    from ..flow import db as flow_db

    # 触发方式先校验：未知取值**在写任何东西之前**就明确失败（不留半截记录）
    kind = normalize_trigger_kind(trigger_kind)

    story_id = binding.story_id
    ok = status == "ok"
    phase = None
    try:
        flow_db.ensure_schema()
        phase = flow_db.current_phase(story_id) or _last_phase(story_id)
        if phase is None:
            raise StoryUnavailable(
                f"Story {story_id} 没有阶段，无法写回 · story has no phase to write back to"
            )
        task = flow_db.create_task(
            phase_id=phase.id,
            story_id=story_id,
            title=f"{run_task_prefix(kind)} · {run_marker or _fmt(_now())}",
            assignee=str(job.get("owner") or ""),
        )
        report = flow_db.write_progress_log(
            story_id=story_id,
            task_id=task.id,
            status="done" if ok else "in_progress",
            summary=_writeback_summary(status, summary, trigger_kind=kind),
            blockers=list(blockers or []) if not ok else [],
            artifacts=list(artifacts or []),
        )
    except StoryUnavailable:
        raise
    except Exception as exc:  # noqa: BLE001 - 写回失败 → 明确报出，不静默
        raise StoryUnavailable(f"写回 Story 失败 · write-back failed: {exc}") from exc

    return {
        "channel": "progress_log",
        "story_id": story_id,
        "phase_id": phase.id,
        "phase_title": phase.title,
        "task_id": task.id,
        "report_id": report.report_id,
        "status": "done" if ok else "in_progress",
        "trigger_kind": kind,
    }


def _last_phase(story_id: str):
    from ..flow import db as flow_db

    phases = flow_db.get_story_phases(story_id)
    return phases[-1] if phases else None


def _writeback_summary(
    status: str,
    summary: str,
    *,
    trigger_kind: str = TRIGGER_SCHEDULED,
) -> str:
    """写回 Story 的结论文本（§2.3）。

    与「投递消息」不同，写回是给**下一次执行 / 下一个接手的智能体**读的：接力（§五）
    的分步结论必须完整留下，否则 Story 的「既往结论」只剩第一步，失败就无法依据历史
    被分析。超上限时**显式标注截断**，而不是静默丢弃尾部的步骤结论。

    抬头带**触发方式**（v1.7 §二②）：既有的 ``[定时任务 ok]`` 分辨不出这轮是定时还是
    人工重跑，排查时会看错。
    """
    label = TRIGGER_LABELS[normalize_trigger_kind(trigger_kind)]
    head = f"[{label} {status}] "
    body = str(summary or "").strip()
    room = WRITEBACK_SUMMARY_LIMIT - len(head)
    if len(body) > room:
        marker = " …（结论过长已截断 · truncated）"
        body = body[: max(room - len(marker), 0)] + marker
    return (head + body) or head.strip()


# ── 轮次记录读取（v1.7 §二）────────────────────────────────

def round_records(story_id: str, *, log_limit: int = 200) -> list[dict[str, Any]]:
    """读这条 Story 下的**轮次记录** —— 轮次标识 / 触发方式 / 结果（Story 侧那份）。

    轮次记录 = 定时载体每执行一次写回的那条「执行记录」任务 + 它的进度日志
    （一次执行 = 一轮，无论成功与失败）。「循环 Story 长存、下面挂多条轮次记录，
    365 天 = 一条 Story + 365 条轮次」正是 v1.7 §二 的记录形态。

    ⚠️ **起止的权威口径在运行日志**：Story 侧只记「这一轮的结论何时落库」
    （``recorded_at``）与状态；轮的真正起止（``started_at`` / ``completed_at`` /
    ``duration_ms``）在 ``cron_run_log`` —— 用 :func:`storage.list_run_records` 读。
    两处都带 ``trigger_kind``，因此「这轮是定时的还是人手动跑的」处处对得上。

    Args:
        story_id: 要读的 Story
        log_limit: 进度日志扫描上限（按时间取最近的 N 条再与任务对齐）

    Returns:
        按写入顺序排列的轮次记录列表，每项：

        - ``round`` —— 轮次标识（执行记录任务标题尾段 = 运行标记；无标记时取任务 id）
        - ``trigger_kind`` —— 触发方式（``scheduled`` / ``manual``）
        - ``recorded_at`` —— 这一轮结论的落库时刻
        - ``status`` / ``summary`` / ``blockers`` —— 结果（失败时 blockers 是失败依据）

    非载体写的任务（智能体自己的任务）**不进**列表 —— 不是轮次记录就不冒充轮次记录。
    """
    from ..flow import db as flow_db

    flow_db.ensure_schema()
    logs_by_task: dict[str, dict[str, Any]] = {}
    for row in flow_db.recent_progress_logs(story_id, limit=log_limit):
        logs_by_task.setdefault(str(row.get("task_id") or ""), row)

    records: list[dict[str, Any]] = []
    for phase in flow_db.get_story_phases(story_id):
        for task in flow_db.get_phase_tasks(phase.id):
            kind = trigger_kind_of_title(task.title)
            if kind is None:
                continue
            log = logs_by_task.get(task.id, {})
            marker = str(task.title).split("·")[-1].strip()
            records.append(
                {
                    "round": marker or task.id,
                    "task_id": task.id,
                    "phase_id": phase.id,
                    "trigger_kind": kind,
                    "recorded_at": log.get("created_at") or "",
                    "status": task.status,
                    "summary": log.get("summary") or "",
                    "blockers": _blockers_text(log.get("blockers")),
                }
            )
    return records


# ── 结果摘要（供运行日志与唤醒消息）────────────────────────

def summarize_result(
    result: dict[str, Any], *, limit: int = 300, flatten: bool = True
) -> str:
    """把执行结果压成一句人类可读的结论（写回 Story 与投递共用）。

    Args:
        limit: 截断上限。写回 Story 时用 :data:`WRITEBACK_SUMMARY_LIMIT`（分步结论
            要完整留下），投递消息仍用短上限。
        flatten: 是否把换行压成空格。投递消息要单行；写回 Story 保留分层结构，
            让下一次执行读得清「哪一步得到什么结论」。
    """
    text = result.get("response") or result.get("reason") or result.get("stdout") or ""
    text = str(text).strip()
    if flatten:
        text = text.replace("\n", " ")
    return text[:limit] or "(无输出 · no output)"


def artifacts_of(result: dict[str, Any]) -> list[str]:
    """从结果中提取产出物路径（交接物 / 步骤产物）。"""
    found: list[str] = []
    for key in ("handoff", "path"):
        value = result.get(key)
        if value:
            found.append(str(value))
    for step in result.get("steps") or []:
        for key in ("artifacts", "handoff"):
            value = step.get(key) if isinstance(step, dict) else None
            if value:
                found.extend([str(v) for v in value] if isinstance(value, list) else [str(value)])
    return found


def bindings_json(binding: StoryBinding) -> str:
    return json.dumps(binding.to_dict(), ensure_ascii=False)


# 兼容别名（deprecated）
story_exists = issue_exists
