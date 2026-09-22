"""story_advance + story_complete tools — Story 门禁验证工具.

story_advance: LLM 完成当前 Phase 所有 Task 后申请推进到下一 Phase。
story_complete: LLM 申请完成 Story — 系统强制执行 L3 门禁检查。
Knock: story_advance 成功后自动通知下游 Agent（v1.1 multi-agent knock）

Design: Flow Story 工具重命名
"""

from __future__ import annotations

import json
import logging
from typing import Any, Optional

from ..flow.db import (
    ensure_schema,
    get_story,
    get_story_phases,
    get_phase_tasks,
    check_phase_done,
    check_phase_has_progress_logs,
    check_story_complete,
    refresh_phase_statuses,
    update_story_status,
)

logger = logging.getLogger(__name__)

# ── Profile injection (set by Gateway during init) ──
_PROFILE: str = ""

# ── Advance notification callback (set by Gateway during init) ──
# 推进状态通知回调（story_delete 的 set_approval_deps 同模式，由 run_feishu 注入）。
# send_notify_fn(story_id, kind, data):
#   kind: 'advanced' | 'advance_rejected' | 'completed'
#   data: {'phase_num', 'phase_title'} (advanced，next_phase 存在时)
#         {'all_done': True}            (advanced，全部阶段完成时)
#         {'reason'}                    (advance_rejected)
#         {}                            (completed)
_send_notify_fn = None  # type: ignore


def set_profile(profile: str) -> None:
    """Set the current agent profile for knock sender identification."""
    global _PROFILE
    _PROFILE = profile


def set_advance_callbacks(send_notify_fn) -> None:
    """注入推进状态通知回调 · Inject advance notification callback from Gateway.

    story_advance 成功/拒绝 + story_complete 成功后框架层异步通知用户
    （不依赖 agent 自觉，参考 run_feishu._notify_story_auto_created 模式）。

    Args:
        send_notify_fn: Callable[[str, str, dict], None] — (story_id, kind, data)。
    """
    global _send_notify_fn
    _send_notify_fn = send_notify_fn


def _owner_gate(story_id: str) -> Optional[str]:
    """所有权闸（P0 · 设计 §L2.5）· Ownership gate for advance / complete.

    「推进」在 §L2.5 的调度定义里（派发 / 拆解 / **推进**）⇒ 只有**所有者**可以做，
    且**分身一律不做**。两条判据都由 ``flow.story_owner.may_dispatch`` 承担 ——
    这里只负责把结果翻成工具回话（同一个形状，模型不用学两套）。

    Returns:
        拒绝时的 JSON 回话；放行 ⇒ ``None``。
    """
    from ..flow import story_owner as owner_model

    judge = owner_model.may_dispatch(story_id)
    if judge.allowed:
        return None
    return owner_model.refusal_payload(judge, hint=(
        "推进 / 完成属于调度动作，只随 Story 所有权（且分身不做调度）。"
        "分身请用 feedback / deliver 把结果交回派发者 · "
        "Advancing a Story is a dispatch action; only the owner (a host) may do it."
    ))


def _notify(kind: str, story_id: str, data: dict | None = None) -> None:
    """Fire-and-forget advance status notification via injected callback.

    回调失败只记日志，绝不阻断工具执行（通知是附加行为，不是门禁）。
    """
    if _send_notify_fn is None:
        return
    try:
        _send_notify_fn(story_id, kind, data or {})
    except Exception as exc:
        logger.warning("Advance notify failed (kind=%s, story=%s): %s", kind, story_id, exc)


# ── story_advance ──────────────────────────────────────

async def story_advance_handler(story_id: str) -> str:
    """申请推进阶段 · Request phase advancement.

    LLM 完成当前 Phase 所有 Task 后调用。
    系统检查：
    1. 当前 Phase 所有 Task 是否 status='done'
    2. 每个 Task 是否有有效的 progress_log 记录
    通过 → 当前 Phase → Done，下一 Phase → In Progress
    不通过 → 返回拒绝 + 缺失项列表

    Args:
        story_id: Story ID

    Returns:
        JSON: {advanced, from_phase, to_phase, ...} or {rejected, reason, missing}
    """
    try:
        ensure_schema()
    except Exception:
        pass

    # Validate story exists
    try:
        story = get_story(story_id)
    except KeyError:
        return json.dumps({"error": f"Story not found: {story_id}"})

    # ── 🚫 所有权闸（P0 · 设计 §L2.5）：**推进 = 调度** ──────────────────
    # 「推进」在 §L2.5 的调度定义里（派发 / 拆解 / **推进**）⇒ 只有所有者可以做。
    refusal = _owner_gate(story_id)
    if refusal is not None:
        return refusal

    # Save phase states BEFORE refresh to detect which phase just completed
    phases_before = get_story_phases(story_id)
    if not phases_before:
        return json.dumps({"error": f"Story {story_id} has no phases", "hint": "Create phases first"})

    # Refresh phase statuses first
    refresh_phase_statuses(story_id)

    # Get fresh phase states
    phases = get_story_phases(story_id)

    # Find current phase: the one that the agent was working on
    current_idx = None
    for i, phase in enumerate(phases_before):
        if phase.status != "done":
            current_idx = i
            break

    if current_idx is None:
        return json.dumps({
            "advanced": False,
            "reason": "All phases are already done",
            "hint": "Use story_complete to finish the story",
            "story_status": story.status,
        })

    current_phase = phases[current_idx]

    # Check 1: all tasks done
    all_done, missing = check_phase_done(current_phase.id)
    if not all_done:
        from ..flow.db import get_task
        missing_details = []
        for tid in missing:
            try:
                t = get_task(tid)
                missing_details.append(f"Task '{t.title}' ({tid}) — status: {t.status}")
            except KeyError:
                missing_details.append(f"Task {tid} — not found")
        reason = f"Phase '{current_phase.title}' ({current_phase.id}) has incomplete tasks"
        _notify("advance_rejected", story_id, {"reason": reason})
        return json.dumps({
            "rejected": True,
            "reason": reason,
            "phase_status": current_phase.status,
            "missing_tasks": missing_details,
            "hint": "Mark all tasks as done (via story_progress) before advancing",
        }, ensure_ascii=False)

    # Check 2: all tasks have progress logs
    all_logged, missing_logs = check_phase_has_progress_logs(current_phase.id)
    if not all_logged:
        from ..flow.db import get_task
        missing_details = []
        for tid in missing_logs:
            try:
                t = get_task(tid)
                missing_details.append(f"Task '{t.title}' ({tid}) — no progress logs")
            except KeyError:
                missing_details.append(f"Task {tid} — no progress logs")
        reason = f"Phase '{current_phase.title}' has tasks without progress logs"
        _notify("advance_rejected", story_id, {"reason": reason})
        return json.dumps({
            "rejected": True,
            "reason": reason,
            "missing_progress_logs": missing_details,
            "hint": "Call story_progress for each task before advancing",
        }, ensure_ascii=False)

    # All checks passed → advance
    from ..flow.db import _connect

    with _connect() as conn:
        conn.execute(
            "UPDATE flow_phases SET status = 'done' WHERE id = ?",
            (current_phase.id,),
        )

        next_idx = current_idx + 1
        next_phase = None
        if next_idx < len(phases):
            next_phase = phases[next_idx]
            conn.execute(
                "UPDATE flow_phases SET status = 'in_progress' WHERE id = ?",
                (next_phase.id,),
            )

        if story.status in ("open", "assigned"):
            conn.execute(
                "UPDATE flow_stories SET status = 'in_progress', updated_at = datetime('now', 'localtime') WHERE id = ?",
                (story_id,),
            )

        conn.commit()

    # ── Knock: notify downstream agents ──────────────────
    knock_results: list[str] = []
    if next_phase:
        try:
            knock_results = _send_knocks(
                story_id=story_id,
                next_phase=next_phase,
                source_agent=_PROFILE,
            )
        except Exception as exc:
            logger.warning("Knock failed for story=%s phase=%s: %s", story_id, next_phase.id, exc)

    result = {
        "advanced": True,
        "from_phase": {
            "id": current_phase.id,
            "title": current_phase.title,
            "new_status": "done",
        },
    }

    if next_phase:
        result["to_phase"] = {
            "id": next_phase.id,
            "title": next_phase.title,
            "new_status": "in_progress",
        }
        result["remaining_phases"] = len(phases) - next_idx - 1
        if knock_results:
            result["knocks_sent"] = knock_results
        # 推进状态通知：用户知道当前在 Phase 几（框架层发送，不依赖 agent 自觉）
        _notify("advanced", story_id, {
            "phase_num": next_phase.sequence,
            "phase_title": next_phase.title,
        })
    else:
        result["all_phases_done"] = True
        result["hint"] = "All phases are done. Use story_complete to finish the story."
        _notify("advanced", story_id, {"all_done": True})

    return json.dumps(result, ensure_ascii=False)


# ── Knock helpers ──────────────────────────────────────

def _send_knocks(
    story_id: str,
    next_phase: Any,
    source_agent: str,
) -> list[str]:
    """Send knock signals to downstream agents of the next phase."""
    if not source_agent:
        logger.debug("Knock skipped: no source agent profile set")
        return []

    tasks = get_phase_tasks(next_phase.id)

    downstream: set[str] = set()
    for task in tasks:
        a = (task.assignee or "").strip()
        if a and a != source_agent:
            downstream.add(a)

    if not downstream:
        logger.debug("Knock: no downstream agents for phase=%s", next_phase.id)
        return []

    from ..memory.shared import SharedMemoryManager
    from ..paths import get_memory_db_path

    db_path = get_memory_db_path()
    mgr = SharedMemoryManager(db_path)

    knocked: list[str] = []
    for agent in downstream:
        try:
            mgr.write(
                scope=f"agent:{agent}",
                predicate="knock",
                object=json.dumps({
                    "type": "knock",
                    "from_agent": source_agent,
                    "event": "phase_ready",
                    "story_id": story_id,
                    "phase_id": next_phase.id,
                    "phase_title": next_phase.title,
                    "reason": f"上游阶段已完成 · Upstream phase done — your Task in '{next_phase.title}' is unlocked",
                }, ensure_ascii=False),
                source_agent=source_agent,
            )
            knocked.append(agent)
            logger.info("Knock sent: %s → %s (story=%s, phase=%s)", source_agent, agent, story_id, next_phase.id)
        except Exception as exc:
            logger.warning("Knock write failed for agent=%s: %s", agent, exc)

    return knocked


# ── story_complete ────────────────────────────────────

async def story_complete_handler(
    story_id: str,
    final_summary: str = "",
) -> str:
    """申请完成 Story · Request story completion (L3 硬拦截).

    这是 Flow 引擎唯一的硬拦截点。系统强制检查：
    1. 所有 Phase 的所有 Task 都 Done
    2. 所有 Task 都有有效的 progress_log 记录
    3. 无未处理 Bug

    不通过 → 硬拒绝（hard reject）
    通过 → Story 状态推进到 Done

    Args:
        story_id: Story ID
        final_summary: 最终总结（可选，≤500 字符）

    Returns:
        JSON: {completed, story_id, status} or {rejected, reason, missing}
    """
    try:
        ensure_schema()
    except Exception:
        pass

    try:
        story = get_story(story_id)
    except KeyError:
        return json.dumps({"error": f"Story not found: {story_id}"})

    # ── 🚫 所有权闸（P0 · 设计 §L2.5）：**完成 = 调度终态** ──────────────
    # 与 advance 同一判据（「推进」的终点）—— 同一件事不能一个单位管一个不管。
    refusal = _owner_gate(story_id)
    if refusal is not None:
        return refusal

    refresh_phase_statuses(story_id)

    # ── L3 硬拦截 ──
    can_complete, reason, missing = check_story_complete(story_id)

    if not can_complete:
        return json.dumps({
            "rejected": True,
            "hard_reject": True,
            "reason": reason,
            "missing_items": missing,
            "hint": (
                "Fix all missing items above, then retry story_complete. "
                "This is a hard gate — no exceptions."
            ),
        }, ensure_ascii=False)

    try:
        update_story_status(story_id, "done")
    except Exception as e:
        return json.dumps({"error": f"Failed to update story status: {e}"})

    if len(final_summary) > 500:
        final_summary = final_summary[:497] + "..."

    # 完成通知：框架层发送（不依赖 agent 自觉）
    _notify("completed", story_id, {})

    return json.dumps({
        "completed": True,
        "story_id": story_id,
        "story_title": story.title,
        "status": "done",
        "final_summary": final_summary or "(no summary provided)",
        "message": "✅ Story 完成 · Story completed successfully",
    }, ensure_ascii=False)


# ── Tool definitions ──────────────────────────────────

STORY_ADVANCE_TOOL_DEF: dict[str, Any] = {
    "name": "story_advance",
    "description": (
        "申请推进到下一阶段 · Request phase advancement.\\n"
        "当完成当前 Phase 的所有 Task 后调用。\\n"
        "系统会检查所有 Task 是否 done + 有 progress_log。\\n"
        "通过 → 当前 Phase → Done，下一 Phase → In Progress。\\n"
        "不通过 → 返回拒绝原因 + 缺失项列表。"
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "story_id": {
                "type": "string",
                "description": "Story ID（需求单 ID）",
            },
        },
        "required": ["story_id"],
    },
    "handler": story_advance_handler,
}

STORY_COMPLETE_TOOL_DEF: dict[str, Any] = {
    "name": "story_complete",
    "description": (
        "申请完成 Story · Request story completion (L3 硬拦截).\\n"
        "所有 Phase 所有 Task 完成后调用。\\n"
        "系统强制检查：所有 Task 有 progress_log + 无未处理 Bug。\\n"
        "不通过 → 硬拒绝（hard reject），必须修复缺失项后重试。"
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "story_id": {
                "type": "string",
                "description": "Story ID（需求单 ID）",
            },
            "final_summary": {
                "type": "string",
                "description": "最终总结，≤500 字符",
            },
        },
        "required": ["story_id"],
    },
    "handler": story_complete_handler,
}


