"""story_approval tool — B 类审批（人类决策）通道 · Class-B approval channel.

判据（一句话）· Criterion: **这件事能不能等。**
  - **不能等**（秒级 / 危险动作，如 ``story_delete`` / ``cron remove``）→ **A 类**：
    工具审批 ``approval/engine.py``（同步挂起 + ``APPROVAL_TTL_SECONDS = 600``）——
    本工具**不参与** A 类，也不改变它的行为。
  - **能等**（小时 / 天级 / 人类决策，如「Phase 2 PRD 请放行」）→ **B 类**：本工具 +
    ``flow/phase_approval.py``（持久对象 + 事件；**发完就返回，不挂 600 秒**）。

四个动作 · Actions:
  - ``request`` · 分身请求人类放行 → 落 pending（+ 阶段 ``awaiting_approval``）→ 写共享记忆信号
    → **本轮结束、释放会话**（挂起 = 一条记录，不是一个活着的进程）
  - ``decide``  · 本体 / 人类侧批复 → 写 decided + 游标信号 + ``knock``（加速）
  - ``resume``  · **任一会话下次运行**读回 approved → 消费（幂等，只消费一次）→ 恢复执行
  - ``list``    · 查看审批记录

设计依据 · Design:
  设计文档「本体身份与号数」§六 + 决策记录 v2.2
"""

from __future__ import annotations

from .tool_policy import CLASS_EXECUTE, RISK_RISKY_WRITE, declare

import json
import os
from typing import Any

from ..flow.db import ensure_schema, get_issue_opt
from ..flow.phase_approval import (
    ACTION_PHASE_GATE,
    PHASE_APPROVAL_TTL_SECONDS,
    consume_phase_approval,
    decide_phase_approval,
    list_phase_approvals,
    request_phase_approval,
    resumable_approvals,
)
from ..locales import LocaleManager

_locales = LocaleManager()  # 默认 env SHEPHERD_LANGUAGE → en；Gateway 用 set_locale 对齐

VALID_ACTIONS = ("request", "decide", "resume", "list")


def set_locale(lang: str) -> None:
    """设置语言 · Set locale (Gateway 调用，与 reporter locale 对齐)."""
    global _locales
    _locales = LocaleManager(lang)


def _t(key: str, **kwargs: Any) -> str:
    return _locales.t(key, **kwargs)


def _dumps(obj: dict) -> str:
    return json.dumps(obj, ensure_ascii=False)


def _current_profile() -> str:
    """当前身份 · Current agent profile（本体与分身穿同一个 profile）. """
    return os.environ.get("SHEPHERD_PROFILE", "") or ""


async def handler(
    action: str = "list",
    story_id: str = "",
    phase_id: str = "",
    approval_id: str = "",
    decision: str = "",
    reason: str = "",
    decided_by: str = "",
    agent: str = "",
) -> str:
    """B 类审批统一入口 · Class-B approval entry point.

    Returns:
        JSON（工具返回，用户可见 → 走 locales 双语基准）
    """
    action = (action or "").strip().lower()
    if action not in VALID_ACTIONS:
        return _dumps({
            "error": _t("story.approval_action_invalid", action=action or "(empty)",
                        valid="/".join(VALID_ACTIONS))
        })

    try:
        ensure_schema()
    except Exception:
        pass

    # ── request · 分身请求人类放行（不阻塞）· non-blocking ──
    if action == "request":
        if not story_id:
            return _dumps({"error": _t("story.approval_story_required")})
        story = get_issue_opt(story_id)
        if story is None:
            from ..flow import db as flow_db

            detail = flow_db.issue_ref_missing_detail(story_id, flow_db.ISSUE_REF_NOT_FOUND)
            return _dumps({"error": _t("story.not_found", story_id=detail)})
        # 统一解析：story_id 可以是内部 id 或 KEY-123 ⇒ 之后一律用规范内部 id。
        story_id = str(getattr(story, "id", "") or story_id)

        me = agent or _current_profile()
        approval = request_phase_approval(
            story_id,
            phase_id or "",
            action=ACTION_PHASE_GATE,
            requested_by=f"agent:{me}" if me else "agent:unknown",
            target_agent=me,       # 应决策方 = 本身份（本体侧任一具现可读到信号）
            resume_agent=me,       # 批复后 knock 回本身份（加速）
            reason=reason,
            payload={
                "story_id": story_id,
                "story_title": getattr(story, "title", ""),
                "phase": phase_id or "",
                "action": ACTION_PHASE_GATE,
                "reason": reason,
            },
            ttl=PHASE_APPROVAL_TTL_SECONDS,
        )
        return _dumps({
            "status": "pending",
            "approval_id": approval.approval_id,
            "story_id": approval.story_id,
            "phase": approval.phase,
            "ttl_seconds": approval.ttl,
            "expires_at": approval.expires_at(),
            "blocking": False,
            "message": _t("story.approval_requested", story_id=approval.story_id,
                          phase=approval.phase or "-", approval_id=approval.approval_id),
            "hint": _t("story.approval_request_hint"),
        })

    # ── decide · 本体 / 人类侧批复（批复是一等事件）──
    if action == "decide":
        if not approval_id:
            return _dumps({"error": _t("story.approval_id_required")})
        if not decision:
            return _dumps({"error": _t("story.approval_decision_required",
                                       valid="/".join(("approve", "reject")))})
        updated = decide_phase_approval(approval_id, decision, decided_by or "")
        if updated is None:
            existing = _find_any(approval_id)
            if existing is None:
                return _dumps({"error": _t("story.approval_not_found", approval_id=approval_id)})
            return _dumps({
                "status": existing.status,
                "approval_id": existing.approval_id,
                "message": _t("story.approval_already_decided",
                              approval_id=approval_id, status=existing.status),
                "approval": existing.to_dict(),
            })
        return _dumps({
            "status": updated.status,
            "approval_id": updated.approval_id,
            "story_id": updated.story_id,
            "phase": updated.phase,
            "message": _t("story.approval_decided", approval_id=updated.approval_id,
                          status=updated.status),
            "approval": updated.to_dict(),
        })

    # ── resume · 任一具现读回 approved → 消费（幂等）→ 恢复执行 ──
    if action == "resume":
        pending = resumable_approvals(agent or "", limit=20)
        if approval_id:
            pending = [a for a in pending if a.approval_id == approval_id]
        if not pending:
            return _dumps({
                "resumed": 0,
                "message": _t("story.approval_nothing_to_resume"),
            })
        resumed: list[dict] = []
        for approval in pending:
            # 幂等：同一 approval 只消费一次（并发下只有一个调用者拿到记录）
            consumed = consume_phase_approval(approval.approval_id, consumed_by=agent or _current_profile())
            if consumed is None:
                continue
            resumed.append({
                "approval_id": consumed.approval_id,
                "story_id": consumed.story_id,
                "phase": consumed.phase,
                "payload": consumed.payload_dict(),
                "message": _t("story.approval_resumed", story_id=consumed.story_id,
                              phase=consumed.phase or "-", approval_id=consumed.approval_id),
            })
        return _dumps({
            "resumed": len(resumed),
            "items": resumed,
            "message": _t("story.approval_resumed_count", count=len(resumed)),
        })

    # ── list · 查看审批记录 ──
    if story_id:
        try:
            _story = get_issue_opt(story_id)
            if _story is not None:
                story_id = str(getattr(_story, "id", "") or story_id)
        except Exception:  # noqa: BLE001 - 解析不了按原值过滤（既有行为）
            pass
    records = list_phase_approvals(story_id=story_id, limit=20)
    if not records:
        return _dumps({"count": 0, "message": _t("story.approval_list_empty")})
    return _dumps({
        "count": len(records),
        "items": [r.to_dict() for r in records],
    })


def _find_any(approval_id: str):
    """按 ID 找记录（含非 pending）· Look up a record of any status."""
    from ..flow.phase_approval import get_phase_approval

    return get_phase_approval(approval_id)


STORY_APPROVAL_TOOL_DEF: dict[str, Any] = {
    "name": "story_approval",
    # ── 动作级策略（工具 × 动作 · docs/design/tool-system.md §5.2）───────
    # B 类审批通道（人类决策）：request / decide / resume / list。
    # 汇总回合一律不给 —— 它登记的 pending 与阶段门是**动作流**，不是收敛。
    "policy": declare(
        tool="story_approval",
        action_param="action",
        hint="phase-gate-approval",
        actions={
            "request": {"risk": RISK_RISKY_WRITE, "summary_turn": False, "class": CLASS_EXECUTE},
            "decide": {"risk": RISK_RISKY_WRITE, "summary_turn": False, "class": CLASS_EXECUTE},
            "resume": {"risk": RISK_RISKY_WRITE, "summary_turn": False, "class": CLASS_EXECUTE},
            "list": {"risk": RISK_RISKY_WRITE, "summary_turn": False, "class": CLASS_EXECUTE},
        },
    ),
    "description": (
        "B 类审批（人类决策）通道 · Class-B approval channel (human decisions).\\n"
        "用于「能等小时/天级」的放行请求（如 Phase 2 PRD / Phase 3 方案请人类确认）——"
        "与「秒级危险动作」的 A 类工具审批（story_delete / cron remove 的 600s 同步挂起）不同。\\n"
        "action=request: 登记 pending + 阶段标 awaiting_approval + 发共享记忆信号，"
        "**立即返回、不阻塞、不挂 600 秒**；本轮可以结束，任务在 Story 上不会丢。\\n"
        "action=decide: 本体/人类侧批复（approve/reject），写 decided + 游标信号 + knock。\\n"
        "action=resume: 任一会话下次运行时读回 approved → 消费（同一 approval 只消费一次）→ 恢复执行。\\n"
        "action=list: 查看审批记录。"
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": list(VALID_ACTIONS),
                "description": "request=申请人类放行 / decide=批复 / resume=恢复执行 / list=查看",
            },
            "story_id": {
                "type": "string",
                "description": (
                    "Story ID 或 ``KEY-123``（request 必填；list 可选过滤；"
                    "统一解析成内部 id）"
                ),
            },
            "phase_id": {
                "type": "string",
                "description": "Phase ID 或阶段标题（request 用；留空 = 整个 Story 级）",
            },
            "approval_id": {
                "type": "string",
                "description": "审批 ID（decide / resume 指定单条时用）",
            },
            "decision": {
                "type": "string",
                "enum": ["approve", "reject"],
                "description": "批复结论（decide 用）",
            },
            "reason": {
                "type": "string",
                "description": "申请理由 / 审批说明（人类可读）",
            },
            "decided_by": {
                "type": "string",
                "description": "决策人标识（decide 用，如 Feishu open_id 或本体 profile）",
            },
            "agent": {
                "type": "string",
                "description": "身份覆盖（默认取 SHEPHERD_PROFILE；resume 时可指定任一具现）",
            },
        },
        "required": ["action"],
    },
    "handler": handler,
}
