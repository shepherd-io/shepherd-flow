"""story_flow — 需求流程推进工具（单工具四动作）· The story_flow tool (four actions).

合并史 · Merge history: ``story_progress`` + ``story_advance`` + ``story_complete``
三工具合并为 ``story_flow``（依据 docs/design/tool-system.md §3.4 判据 4：同一对象
（Story 的生命周期推进）、同风险、动作数 ≤ 8 ⇒ 合）。**旧名不保留别名**。

为什么与 ``story`` 分开（而不是合成一个）：
  「需求本身」（建立 / 查看 / 绑定 / 归属）与「推动需求前进」（开始 / 汇报 / 推进 / 完成）
  是两个概念（§3.4 判据 5）；且 9 个非审批动作 > 8（判据 4 的动作数上限）。

Actions:
  - start    — 把 Issue 从待办推进到执行态（不要求 active 主 Flow）
  - progress — 汇报 Task 进度（落 progress_log，后续推进 / 完成时被核验）
  - advance  — 当前 Phase 全部 Task 完成 ⇒ 申请推进到下一 Phase
  - complete — 申请完成 Story（L3 硬拦截：无痕迹的完成不算完成）
"""

from __future__ import annotations

from .tool_policy import CLASS_DISPATCH, CLASS_EXECUTE, RISK_RISKY_WRITE, declare
from .issue import ACTING_AS_DEFAULT

import json
import logging
from typing import Any

from ..flow import completion as _completion
from ..flow.db import (
    check_phase_done,
    check_phase_has_progress_logs,
    check_story_complete,
    ensure_schema,
    get_phase_tasks,
    get_issue,
    get_story_phases,
    get_task,
    refresh_phase_statuses,
    write_progress_log,
)
from ..flow.gate import GateBlocked as _GateBlocked
# 工作区临时区闸门（完成前必须逐项处置 scratch · 设计 workspace-scratch-lifecycle）
from ..workspace import gate as _scratch_gate

logger = logging.getLogger(__name__)

#: 动作集合 · The four actions.
STORY_FLOW_ACTIONS: tuple[str, ...] = ("start", "progress", "advance", "complete")


# ── action=start ────────────────────────────────────────────────────
async def start_handler(story_id: str, acting_as: str = ACTING_AS_DEFAULT) -> str:
    """把 Issue 从待办推进到执行态（``open -> in_progress``）。

    与 ``advance`` 的所有权闸一致：开始执行是调度动作，只随 Story 所有权。
    Flow 不是「开始」的前置条件：没有主 Flow 也可以表示「已开始」。

    Args:
        story_id: Story ID 或 ``KEY-123``
        acting_as: ``self``（默认）| ``owner`` —— 身份维度（#398）。``owner`` 时整条
            ``start`` 转交命令层 ``flow.commands.start``（同一条命令、同一个授权 /
            项目角色 / owner 天花板判据、同一套审计）；被拒不回落 self。
    """
    from .issue import normalize_acting_as

    dimension, acting_as_error = normalize_acting_as(
        acting_as, action="start", supported=STORY_FLOW_ACTIONS,
    )
    if acting_as_error:
        return acting_as_error

    try:
        ensure_schema()
    except Exception:
        pass

    try:
        story = get_issue(story_id)
    except KeyError as exc:
        return json.dumps(
            {"error": str(exc.args[0]) if exc.args else f"Story not found: {story_id}"},
            ensure_ascii=False,
        )
    story_id = str(getattr(story, "id", "") or story_id)

    refusal = _owner_gate(story_id)
    if refusal is not None:
        return refusal

    if dimension == "owner":
        return _start_as_owner(story_id)

    from ..flow import db as _db
    from ..flow import lifecycle_actions as _lifecycle

    try:
        with _db._connect() as conn:
            started = _lifecycle.start_issue(
                conn,
                story_id,
                actor_uid=_PROFILE or "agent",
                actor_kind="agent",
                surface="tools.story_flow.start",
            )
            conn.commit()
    except _lifecycle.LifecycleError as exc:
        return json.dumps(
            {
                "rejected": True,
                "error": exc.code,
                "reason": str(exc),
                "detail": exc.detail,
            },
            ensure_ascii=False,
        )

    return json.dumps(
        {
            "started": True,
            "story_id": story_id,
            "status": started.get("status", "in_progress"),
            "previous_status": started.get("previous_status", ""),
            "revision": started.get("revision", 0),
            "primary_flow": started.get("primary_flow"),
            "message": "▶️ 已开始执行 · now in progress",
        },
        ensure_ascii=False,
    )


# ── action=progress ────────────────────────────────────────────────
async def progress_handler(
    story_id: str,
    task_id: str,
    status: str,
    summary: str = "",
    completed_items: list[str] | None = None,
    current_item: str = "",
    blockers: list[str] | None = None,
    artifacts: list[str] | None = None,
    estimated_remaining_minutes: int = 0,
    acting_as: str = ACTING_AS_DEFAULT,
) -> str:
    """汇报 Task 进度 · Report task progress.

    LLM 调用此工具告诉系统「我做到了哪一步」。
    系统记录日志并返回检查点状态。

    Args:
        story_id: Story ID（需求单 ID）
        task_id: Task ID（当前任务 ID）
        status: 'in_progress'（开始/进行中）或 'done'（已完成）
        summary: 一句话进度描述（≤200 字符）
        completed_items: 本次完成的子项列表
        current_item: 当前正在做的子项
        blockers: 阻塞项列表（非空时 Task 自动标 Blocked）
        artifacts: 产出物路径列表
        estimated_remaining_minutes: 预计剩余时间（分钟）
        acting_as: ``self``（默认）| ``owner`` —— 身份维度（#398）：``owner`` 时先过
            ``verified_subject(action='task:update_status')``（授权查 ``:owner`` 列 /
            ``owner:delegate`` 开关、项目角色按 owner 算），落库时 ``on_behalf`` 记 owner

    Returns:
        JSON: ProgressReport {report_id, checkpoint_status, warnings}
    """
    from .issue import normalize_acting_as

    dimension, acting_as_error = normalize_acting_as(
        acting_as, action="progress", supported=STORY_FLOW_ACTIONS,
    )
    if acting_as_error:
        return acting_as_error

    try:
        ensure_schema()
    except Exception:
        pass

    # Validate status
    if status not in ("in_progress", "done"):
        return json.dumps({
            "error": f"Invalid status: '{status}'. Must be 'in_progress' or 'done'.",
        })

    # Validate task exists
    try:
        task = get_task(task_id)
    except KeyError:
        return json.dumps({
            "error": f"Task not found: {task_id}",
            "hint": "Use story(action='create') to create Story/Phase/Task first.",
        })

    # Validate task belongs to story（story_id 可能是 KEY-123 ⇒ 先换成规范内部 id）
    try:
        from ..flow.db import get_issue_opt as _get_issue_opt

        _story = _get_issue_opt(story_id)
        if _story is not None:
            story_id = str(getattr(_story, "id", "") or story_id)
    except Exception:  # noqa: BLE001 - 解析不了就按原值比对（既有行为）
        pass
    if task.story_id != story_id:
        return json.dumps({
            "error": f"Task {task_id} does not belong to story {story_id}",
            "task_story": task.story_id,
        })

    # Truncate summary
    if len(summary) > 200:
        summary = summary[:197] + "..."

    # ── 身份维度（#398）：owner ⇒ 先过命令层同一道门（授权 / 项目角色 / owner 天花板）
    actor_owner_uid = ""
    if dimension == "owner":
        credential, owner_error = _owner_credential("汇报进度")
        if owner_error:
            return owner_error
        _subject, owner_error = _owner_authorized(
            credential, action="task:update_status", story_id=story_id,
        )
        if owner_error:
            return owner_error
        actor_owner_uid = _owner_on_behalf(credential)

    # Write progress log
    try:
        report = write_progress_log(
            story_id=story_id,
            task_id=task_id,
            status=status,
            summary=summary,
            completed_items=completed_items or [],
            current_item=current_item,
            blockers=blockers or [],
            artifacts=artifacts or [],
            estimated_remaining_minutes=estimated_remaining_minutes,
            # 0.4.2 · #311：完成事件用汇报者作 actor（没身份时由命令层落 system）。
            actor_uid=_PROFILE or "agent",
            actor_kind="agent",
            # #398：acting_as=owner ⇒ 事件列 on_behalf 记责任主体（self 时为空串）。
            actor_owner_uid=actor_owner_uid,
        )
    except Exception as e:
        return json.dumps({"error": f"Failed to write progress: {e}"})

    # Build response — re-query task status AFTER update to get fresh state
    try:
        task_after = get_task(task_id)
    except KeyError:
        task_after = task

    result: dict[str, Any] = {
        "report_id": report.report_id,
        "task_id": report.task_id,
        "status": report.status,
        "checkpoint_status": report.checkpoint_status,
        "task_current_status": task_after.status,  # ← 更新后状态，不是更新前
    }

    # 0.4.2 · #311：完成路径的自动收口结果（与验收响应同名，只在真正走到收口时出现；
    # 既有字段一个不改 ⇒ 老调用方兼容）。
    if report.auto_resolved or report.auto_resolve_skipped:
        result["auto_resolved"] = bool(report.auto_resolved)
        result["auto_resolve_skipped"] = report.auto_resolve_skipped

    if report.warnings:
        result["warnings"] = report.warnings

    if report.checkpoint_status == "idempotent_merge":
        result["note"] = "Duplicate report (same content within 60s) — merged with existing."

    if blockers:
        result["blocked"] = True
        result["blockers"] = blockers

    return json.dumps(result, ensure_ascii=False)


# ── Tool definitions ──────────────────────────────────


# ── action=advance/complete ────────────────────────────────────────────────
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

# ── 会话焦点释放回调（#305 根因修复 · 由 Gateway 注入）──────────────────────
# resolve 成功（``complete_handler`` → ``completion.resolve_issue``）后自动解绑
# **当前会话焦点**，不再依赖 ``story_archive`` 释放焦点（已交付 Story 不再走归档）。
# 与 ``story_archive.set_archive_callbacks`` 同一注入模式：
#   get_fn() -> Optional[str]    读当前会话焦点 Story id
#   unbind_fn() -> Optional[str] 解绑当前会话焦点（仅当前会话 / 当前经办人）
# 只解绑「焦点 == 该 Story」的那一条；不碰别人的焦点、不改 Story 状态。
_focus_get_fn = None  # type: ignore
_focus_unbind_fn = None  # type: ignore

# ── 验收授权（完成 = resolved → 人类验收 → done）──────────────
# 与 story_archive 同一套审批引擎/适配器；由 Gateway 注入。
ACTION_COMPLETE = "story.complete"
#: 验收授权卡 TTL：72 小时（259200s），与 ``flow.phase_approval.PHASE_APPROVAL_TTL_SECONDS``
#: 默认同档 —— 验收是「等人类有空再看」的异步确认，600s 过短（issue #309）。
#: 超时只把审批记录标 ``timeout``（**不是**拒绝，也**不是**完成）：Story 仍是 ``resolved``
#: （待验收可见），人类可用 ``/验收`` 重新开卡。
ACCEPTANCE_CARD_TTL_SECONDS: int = 72 * 60 * 60
_approval_engine = None  # type: ignore
_approval_adapter = None  # type: ignore
_chat_id: str = ""
_agent_profile: str = ""


def set_approval_deps(engine, adapter) -> None:
    """注入验收授权依赖 · Inject approval engine + adapter."""
    global _approval_engine, _approval_adapter
    _approval_engine = engine
    _approval_adapter = adapter


def set_approval_context(chat_id: str, agent_profile: str) -> None:
    """设置验收授权卡的会话上下文 · Set approval card target chat."""
    global _chat_id, _agent_profile
    _chat_id = chat_id
    _agent_profile = agent_profile


def _human_confirmer(story) -> str:
    """这条 Story 的人类验收人：显式 verifier → user_id → 人类 owner。"""
    from ..flow import subjects

    for raw in (
        getattr(story, "verifier_uid", ""),
        getattr(story, "user_id", ""),
        getattr(story, "owner", ""),
    ):
        uid = str(raw or "").strip()
        if not uid:
            continue
        try:
            account = subjects.resolve_account(uid)
        except Exception:  # noqa: BLE001 - 身份账本不可用 ⇒ 不猜
            continue
        if account is not None and str(account.kind or "").strip().lower() == "human":
            return uid
    return ""


async def request_acceptance_card(
    story_id: str,
    *,
    story=None,
) -> dict[str, Any]:
    """为 ``resolved`` 需求发**验收授权卡**（只发卡，不阻塞）.

    人类说「验收」/ 工具执行完成都走这里。卡片回调由
    :func:`apply_acceptance_decision` 落 ``done`` / ``reopen``。

    Returns:
        ``{"outcome": sent|pending|already_done|not_resolved|no_channel|
        no_confirmer|failed, ...}``
    """
    if _approval_engine is None or _approval_adapter is None or not (_chat_id or "").strip():
        return {"outcome": "no_channel", "story_id": story_id}

    if story is None:
        try:
            from ..flow.db import get_issue_opt

            story = get_issue_opt(story_id)
        except Exception as exc:  # noqa: BLE001 - 查库失败按不可用处理
            return {"outcome": "failed", "story_id": story_id, "error": str(exc)}
    if story is None:
        return {"outcome": "failed", "story_id": story_id, "error": "story_not_found"}

    status = str(getattr(story, "status", "") or "").strip().lower()
    if status == "done":
        return {"outcome": "already_done", "story_id": story_id}
    if status != "resolved":
        return {
            "outcome": "not_resolved",
            "story_id": story_id,
            "status": status,
        }

    confirmer = _human_confirmer(story)
    if not confirmer:
        return {"outcome": "no_confirmer", "story_id": story_id}

    target = f"Story {story_id}"
    try:
        if _approval_engine.has_pending(ACTION_COMPLETE, target):
            return {"outcome": "pending", "story_id": story_id}
    except Exception:  # noqa: BLE001 - 探测失败不阻断，库侧仍有约束
        pass

    try:
        req = await _approval_engine.open_request(
            ACTION_COMPLETE,
            target,
            risk_level="P1",
            requester=_agent_profile or "agent:unknown",
            chat_id=_chat_id,
            context={
                "story_id": story_id,
                "story_title": getattr(story, "title", ""),
                "flow": getattr(story, "flow", "") or "",
                "confirmer": confirmer,
            },
            timeout=ACCEPTANCE_CARD_TTL_SECONDS,
            adapter=_approval_adapter,
        )
    except Exception as exc:  # noqa: BLE001 - 发送失败不让调用方炸掉
        return {"outcome": "failed", "story_id": story_id, "error": str(exc)}

    if req.is_pending():
        return {
            "outcome": "sent",
            "story_id": story_id,
            "approval_id": req.id,
            "confirmer": confirmer,
        }
    return {
        "outcome": "failed",
        "story_id": story_id,
        "approval_id": req.id,
        "error": req.status,
    }


def apply_acceptance_decision(req, decision: str) -> dict[str, Any]:
    """验收授权卡决策落地 · Apply a ``story.complete`` card decision.

    由网关卡片回调调用（不是审批引擎自己会做的事）：批准 ⇒
    ``verify(pass)`` ⇒ ``done``；拒绝 ⇒ ``verify(reopen)`` ⇒ ``reopen``。

    **只落库并回传结果信号，不投递任何消息**：这次确认真的把 Issue 推进到
    ``done`` 时结果里带 ``notify_done=True`` + ``done_notify``（story_id /
    chat_id / confirmer），由调用方（网关后台执行路径）在 approval resolve
    成功之后再发完成提示 —— 卡片回调线程只做解析/校验/调度，不许阻塞式发送。
    """
    if getattr(req, "action", "") != ACTION_COMPLETE:
        return {"ok": False, "outcome": "not_acceptance", "code": "invalid_action"}

    ctx_fn = getattr(req, "context_dict", None)
    ctx = ctx_fn() if callable(ctx_fn) else {}
    story_id = str((ctx or {}).get("story_id") or "").strip()
    confirmer = str((ctx or {}).get("confirmer") or "").strip()
    if not story_id or not confirmer:
        return {
            "ok": False,
            "outcome": "failed",
            "code": "invalid_context",
            "message": "验收卡缺少 story_id / confirmer",
        }

    if decision not in ("approve", "reject"):
        return {"ok": False, "outcome": "failed", "code": "invalid_decision"}

    approved = decision == "approve"
    result = _verify_after_approval(
        story_id,
        confirmer,
        decision="pass" if approved else "reopen",
        reason="" if approved else "验收未通过，退回整改（授权卡）",
    )
    data = getattr(result, "data", None)
    data = data if isinstance(data, dict) else {}
    # 完成提示信号：只在这次确认**真的**把 Issue 推进到 done 时置真（changed=True）；
    # 幂等重放（changed=False）与打回（reopen）一律为假 —— 每个 Issue 只发一次。
    # 这里只回传信号，不发送（投递由网关后台路径在 resolve 成功之后做）。
    notify_done = (
        approved
        and bool(result.ok)
        and data.get("changed") is True
        and str(data.get("status") or "") == "done"
    )
    done_notify = (
        {
            "story_id": story_id,
            "chat_id": str(getattr(req, "chat_id", "") or ""),
            "confirmer": confirmer,
        }
        if notify_done
        else None
    )
    return {
        "ok": bool(result.ok),
        "outcome": "approved" if approved and result.ok else "reworked" if result.ok else "failed",
        "code": result.code,
        "message": str(data.get("message") or ""),
        "story_id": story_id,
        "notify_done": notify_done,
        "done_notify": done_notify,
    }


def _verify_after_approval(
    story_id: str,
    confirmer: str,
    *,
    decision: str = "pass",
    reason: str = "",
):
    """授权通过/打回后，以人类确认人身份执行命令层 verify。"""
    from ..flow import commands as flow_commands
    from ..flow import subjects

    return flow_commands.verify(
        subjects.Credential(uid=confirmer, verified=True),
        story_id=story_id,
        decision=decision,
        reason=reason,
    )


def set_profile(profile: str) -> None:
    """Set the current agent profile for knock sender identification."""
    global _PROFILE
    _PROFILE = profile


def set_advance_callbacks(send_notify_fn) -> None:
    """注入推进状态通知回调 · Inject advance notification callback from Gateway.

    story_flow 的 advance 成功/拒绝 + complete 成功后框架层异步通知用户
    （不依赖 agent 自觉，参考 run_feishu._notify_story_auto_created 模式）。

    Args:
        send_notify_fn: Callable[[str, str, dict], None] — (issue_id, kind, data)。
    """
    global _send_notify_fn
    _send_notify_fn = send_notify_fn


def set_resolve_callbacks(unbind_fn, get_fn=None) -> None:
    """注入「resolve 成功 ⇒ 释放当前会话焦点」回调 · Inject focus-release callbacks.

    与 ``story_archive.set_archive_callbacks`` 同一注入模式（由 Gateway 注入；
    未注入 ⇒ 解绑这一步自然跳过，工具照常工作）。

    Args:
        unbind_fn: Callable[[], Optional[str]] — 解绑**当前会话**焦点（只解绑当前会话 /
            当前经办人的绑定，不碰别人）。
        get_fn: Callable[[], Optional[str]] — 读**当前会话**焦点 Story id。
    """
    global _focus_unbind_fn, _focus_get_fn
    _focus_unbind_fn = unbind_fn
    _focus_get_fn = get_fn


def _release_focus_after_resolve(story_id: str) -> bool:
    """resolve 成功后释放当前会话焦点 · Release the session focus after resolve.

    #305 根因修复：已交付（``resolved``）不再走 ``story_archive`` 释放焦点 —— 这一
    步必须由 resolve 自己完成，否则会话焦点一直挂着「等待验收」横幅、持续注入提示。

    只解绑**当前会话且 story 匹配**的那条绑定：焦点是别的 Story / 没注入回调 /
    回调抛错 ⇒ 不动（解绑失败不阻断完成，完成本身已落库）。
    """
    if _focus_get_fn is None or _focus_unbind_fn is None:
        return False
    try:
        current = _focus_get_fn()
    except Exception as exc:  # noqa: BLE001 - 焦点读失败不得影响完成
        logger.warning("Focus read failed after resolve (story=%s): %s", story_id, exc)
        return False
    if str(current or "") != story_id:
        return False
    try:
        _focus_unbind_fn()
    except Exception as exc:  # noqa: BLE001 - 解绑失败不得影响完成
        logger.warning("Focus unbind failed after resolve (story=%s): %s", story_id, exc)
        return False
    return True


# ── 身份维度 · acting_as=owner（#398）──────────────────────────────────
# 与 ``story`` 工具**共用同一个校验点**（``issue.normalize_acting_as``）与**同一个
# 凭据构造入口**（``subjects.credential_for_profile``）：维度随凭据进同一套六级 gate
# （凭据 → 账号 → 归属 → 授权（``:owner`` 列 / ``owner:delegate`` 开关）→ 项目角色
# （按 owner 算）→ 任务级）。这里**不**跳过任何一级，也不复制「哪些 scope 够格」的表。
#
# 四个动作都走「凭据 → gate」：start / complete 直接转交命令层（``flow.commands.start``
# / ``complete`` —— 同一条命令、同一个判据、同一套审计与幂等）；advance / progress 没有
# 对应命令 ⇒ 用 ``verified_subject(action='task:update_status')`` 判同一道门，并把
# ``on_behalf``（责任主体）随写入递下去。
#
# ⚠️ ``_owner_gate``（Story 所有权 / 分身不得调度）与这里**互相独立**：owner 维度
# 说的是「授权按谁算」，不是「这条 Story 归谁调度」—— 两个门都要过。


def _owner_refusal(code: str, reason: str, **extra: Any) -> str:
    """owner 维度下的拒绝壳（与 ``_owner_gate`` 的回话同族：``refused`` + ``reason``）。"""
    payload: dict[str, Any] = {
        "rejected": True,
        "refused": True,
        "error": code,
        "reason": reason,
        "acting_as": "owner",
    }
    payload.update(extra)
    return json.dumps(payload, ensure_ascii=False)


def _owner_credential(verb: str) -> tuple[Any, str]:
    """``acting_as=owner`` 的凭据 · owner-dimension credential for this tool.

    身份取自本工具既有来源（``_PROFILE``，网关 ``set_profile`` 注入）—— 与留痕 actor
    同一来源，**不取**工具参数；凭据构造走 ``subjects.credential_for_profile(...,
    acting_as='owner')``（与 HTTP ``X-Shepherd-Acting-As: owner`` / ``story`` 工具
    同一个入口）。任一步不成立 ⇒ fail closed（不猜 owner）。

    Returns:
        ``(credential, "")`` 或 ``(None, 拒绝 JSON)``。
    """
    from ..flow import subjects as flow_subjects

    profile = (_PROFILE or "").strip()
    if not profile:
        return None, _owner_refusal(
            "caller_unknown",
            "caller_profile_missing",
            message=(
                f"无法确定调用者身份（{verb}）：acting_as=owner 需要可核对的调用方 "
                "⇒ 不猜、不执行 · caller profile unknown, owner dimension unavailable"
            ),
            hint=(
                "让网关注入 profile（set_profile）或改用默认 acting_as='self' · "
                "use acting_as='self' when the caller profile is not declared."
            ),
        )
    try:
        credential = flow_subjects.credential_for_profile(profile, acting_as="owner")
    except Exception as exc:  # noqa: BLE001 - 身份不可得 ⇒ 不猜
        logger.warning("story_flow(owner): credential unavailable for %s: %s", profile, exc)
        return None, _owner_refusal(
            "identity_unresolved",
            str(exc),
            profile=profile,
            message=f"调用者身份不可解析（profile={profile}）⇒ 不猜、不执行",
        )
    if credential is None or not credential.normalized_uid:
        return None, _owner_refusal(
            "identity_unresolved",
            "identity_unresolved",
            profile=profile,
            message=f"调用者身份不可解析（profile={profile}）⇒ 不猜、不执行",
        )
    return credential, ""


def _owner_authorized(
    credential: Any,
    *,
    action: str,
    story_id: str,
) -> tuple[Any, str]:
    """owner 维度 + 命令层同一个 action ⇒ ``(subject, "")`` / ``(None, 拒绝 JSON)``.

    判据只有 ``subjects.verified_subject``（六级 gate 的唯一入口）：授权查 ``:owner``
    列 / ``owner:delegate`` 开关、项目角色按 **owner** 算、owner 天花板照旧（``owner``
    维度下角色本来就按 owner 判）、永不授予清单仍然生效。被拒不回落 ``self`` 重试。

    只给 advance / progress 用 —— start / complete 直接转交命令层，判据由命令层自己走。
    """
    from ..flow import db as _flow_db
    from ..flow import subjects as flow_subjects

    try:
        conn = _flow_db._connect()
    except Exception as exc:  # noqa: BLE001 - 判不了 ⇒ fail closed
        return None, _owner_refusal(
            "authz_unavailable", str(exc), story_id=story_id, action=action,
        )
    try:
        project = flow_subjects.project_of_story(conn, story_id)
        subject = flow_subjects.verified_subject(
            credential, conn=conn, project_id=project, action=action,
        )
    except Exception as exc:  # noqa: BLE001 - 同上
        logger.warning("story_flow(owner): subject verification failed: %s", exc)
        return None, _owner_refusal(
            "authz_unavailable", str(exc), story_id=story_id, action=action,
        )
    finally:
        try:
            conn.close()
        except Exception:  # noqa: BLE001
            pass
    if not subject.verified:
        failed = subject.failed
        return None, _owner_refusal(
            subject.code or "unauthorized",
            (failed.detail if failed is not None else "主体未通过核验"),
            story_id=story_id,
            action=action,
            failed_level=subject.failed_level,
            checks=[check.to_dict() for check in subject.checks],
            hint=(
                "acting_as=owner 仍然需要有效授权（:owner 作用域或 owner:delegate）、"
                "项目角色与 owner 天花板；被拒不回落 self 重试 · "
                "the owner dimension still needs a valid grant; no silent fallback to self."
            ),
        )
    return subject, ""


def _owner_on_behalf(credential: Any) -> str:
    """留痕用的责任主体 uid（``on_behalf``）· the owner uid recorded on the event."""
    return str(getattr(credential, "owner_uid", "") or "").strip()


def _start_as_owner(story_id: str) -> str:
    """``acting_as=owner`` 的 start · owner-dimension start = the command itself.

    转交命令层 ``flow.commands.start``：授权 / 项目角色 / owner 天花板 / 幂等 / 审计
    全部由那一条命令判，工具层不自己拼第二套（也不会绕过它）。
    """
    from ..flow import commands as flow_commands
    from ..flow import db as _flow_db

    credential, owner_error = _owner_credential("开始执行")
    if owner_error:
        return owner_error
    result = flow_commands.start(credential, story_id=story_id)
    if not result.ok:
        data = dict(result.data or {})
        return _owner_refusal(
            result.code or "rejected",
            str(data.get("message") or result.code or "start rejected"),
            story_id=story_id,
            http_status=result.http_status,
            failed_level=data.get("failed_level", ""),
            checks=data.get("checks"),
            details=data,
            hint=(
                "acting_as=owner 仍然要过命令层的授权 / 项目角色 / owner 天花板；"
                "被拒不回落 self 重试 · the owner dimension still goes through the "
                "command's grant checks; no silent fallback to self."
            ),
        )
    data = dict(result.data or {})
    try:
        primary = _flow_db.get_primary_flow(story_id)
    except Exception:  # noqa: BLE001 - 读取失败不影响「已开始」这一事实
        primary = None
    return json.dumps(
        {
            "started": True,
            "story_id": story_id,
            "status": data.get("status", "in_progress"),
            "previous_status": data.get("previous_status", ""),
            "revision": data.get("revision", 0),
            "changed": data.get("changed", True),
            "primary_flow": primary,
            "acting_as": "owner",
            "on_behalf": _owner_on_behalf(credential),
            "message": "▶️ 已开始执行 · now in progress",
        },
        ensure_ascii=False,
    )


def _owner_gate(story_id: str) -> str | None:
    """所有权闸（P0 · 设计 §L2.5）· Ownership gate for start / advance / complete.

    「推进」在 §L2.5 的调度定义里（派发 / 拆解 / **推进**）⇒ 只有**所有者**可以做，
    且**分身一律不做**。两条判据都由 ``flow.issue_owner.may_dispatch`` 承担 ——
    这里只负责把结果翻成工具回话（同一个形状，模型不用学两套）。

    Returns:
        拒绝时的 JSON 回话；放行 ⇒ ``None``。
    """
    from ..flow import story_owner as owner_model

    judge = owner_model.may_dispatch(story_id)
    if judge.allowed:
        return None
    return owner_model.refusal_payload(judge, hint=(
        "开始 / 推进 / 完成属于调度动作，只随 Story 所有权（且分身不做调度）。"
        "分身请用 feedback / deliver 把结果交回派发者 · "
        "Starting or advancing a Story is a dispatch action; only the owner (a host) may do it."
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


# ── action=advance ────────────────────────────────────

async def advance_handler(story_id: str, acting_as: str = ACTING_AS_DEFAULT) -> str:
    """申请推进阶段 · Request phase advancement.

    LLM 完成当前 Phase 所有 Task 后调用。
    系统检查：
    1. 当前 Phase 所有 Task 是否 status='done'
    2. 每个 Task 是否有有效的 progress_log 记录
    通过 → 当前 Phase → Done，下一 Phase → In Progress
    不通过 → 返回拒绝 + 缺失项列表

    Args:
        story_id: Story ID
        acting_as: ``self``（默认）| ``owner`` —— 身份维度（#398）：``owner`` 时先过
            ``verified_subject(action='task:update_status')``（授权 / 项目角色按 owner 算），
            顺带开始时的留痕 ``on_behalf`` 记 owner；被拒不回落 self

    Returns:
        JSON: {advanced, from_phase, to_phase, ...} or {rejected, reason, missing}
    """
    from .issue import normalize_acting_as

    dimension, acting_as_error = normalize_acting_as(
        acting_as, action="advance", supported=STORY_FLOW_ACTIONS,
    )
    if acting_as_error:
        return acting_as_error

    try:
        ensure_schema()
    except Exception:
        pass

    # Validate story exists
    try:
        story = get_issue(story_id)
    except KeyError as exc:
        return json.dumps(
            {"error": str(exc.args[0]) if exc.args else f"Story not found: {story_id}"},
            ensure_ascii=False,
        )
    # 统一解析：story_id 可以是内部 id 或 KEY-123 ⇒ 后续查询一律用规范内部 id。
    story_id = str(getattr(story, "id", "") or story_id)

    # ── 🚫 所有权闸（P0 · 设计 §L2.5）：**推进 = 调度** ──────────────────
    # 「推进」在 §L2.5 的调度定义里（派发 / 拆解 / **推进**）⇒ 只有所有者可以做。
    refusal = _owner_gate(story_id)
    if refusal is not None:
        return refusal

    # ── 身份维度（#398）：owner ⇒ 过命令层同一道门（授权 / 项目角色 / owner 天花板）
    actor_owner_uid = ""
    if dimension == "owner":
        credential, owner_error = _owner_credential("推进阶段")
        if owner_error:
            return owner_error
        _subject, owner_error = _owner_authorized(
            credential, action="task:update_status", story_id=story_id,
        )
        if owner_error:
            return owner_error
        actor_owner_uid = _owner_on_behalf(credential)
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
            "hint": "Use story_flow(action='complete') to finish the story",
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
            "hint": "Mark all tasks as done (via story_flow(action='progress')) before advancing",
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
            "hint": "Call story_flow(action='progress') for each task before advancing",
        }, ensure_ascii=False)

    # All checks passed → advance
    from ..flow.db import _connect, refresh_phase_statuses_on

    # 推进前的阶段状态：用来识别「这次推进解锁了哪些阶段」（可能是多个）。
    status_before = {phase.id: phase.status for phase in phases}

    # 推进前不再单独要求主 Flow：开始执行由 start_issue 统一写入，
    # Flow 只在阶段结构里起作用。这里只处理阶段与解锁。

    with _connect() as conn:
        conn.execute(
            "UPDATE flow_phases SET status = 'done' WHERE id = ?",
            (current_phase.id,),
        )

        # 🔴 依赖驱动解锁（036 · 阶段 3）：不再硬编码「只点亮 i+1」。
        #    入边（当前阶段）完成的并行分支**同时**解锁；汇合阶段等齐所有入边。
        #    没有边的老 Issue 走 sequence 顺序模式，行为与改造前一致。
        refresh_phase_statuses_on(conn, story_id)

        if story.status in ("open", "assigned", "reopen"):
            from ..flow import lifecycle_actions as _lifecycle

            # 与显式 start 共用同一个写入者：阶段推进只是「顺带开始」，
            # 不再保留第二个写 issues.status 的入口。
            _lifecycle.start_issue(
                conn,
                story_id,
                actor_uid=_PROFILE or "agent",
                actor_kind="agent",
                actor_owner_uid=actor_owner_uid,
                surface="tools.story_flow.advance",
            )

        conn.commit()

    # 本次推进真正解锁的阶段（open/其它 → in_progress），按 sequence 排序。
    phases_after = get_story_phases(story_id)
    unlocked = [
        phase
        for phase in phases_after
        if phase.status == "in_progress" and status_before.get(phase.id) != "in_progress"
    ]
    next_phase = unlocked[0] if unlocked else None
    if next_phase is None:
        # 没有新解锁 ≠ 全做完了：并行图里可能还有别的分支在跑（已是 in_progress）。
        # 取第一个未完成阶段做「当前在哪个阶段」的告知对象；真全完成才会走到 else 分支。
        remaining_open = [phase for phase in phases_after if phase.status != "done"]
        if remaining_open:
            next_phase = remaining_open[0]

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
        # 并行图里这次推进可能一次解锁多个阶段（汇合阶段之外的并行分支）。
        if len(unlocked) > 1:
            result["unlocked_phases"] = [
                {"id": phase.id, "title": phase.title, "sequence": phase.sequence}
                for phase in unlocked
            ]
        result["remaining_phases"] = len(
            [
                phase
                for phase in phases_after
                if phase.status != "done" and phase.id != next_phase.id
            ]
        )
        if knock_results:
            result["knocks_sent"] = knock_results
        # 推进状态通知：用户知道当前在 Phase 几（框架层发送，不依赖 agent 自觉）
        _notify("advanced", story_id, {
            "phase_num": next_phase.sequence,
            "phase_title": next_phase.title,
        })
    else:
        result["all_phases_done"] = True
        result["hint"] = "All phases are done. Use story_flow(action='complete') to finish the story."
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

    from ..memory.knock import EVENT_PHASE_READY, write_knock

    knocked: list[str] = []
    reason = (
        "上游阶段已完成 · Upstream phase done — your Task in "
        f"'{next_phase.title}' is unlocked"
    )
    for agent in downstream:
        try:
            write_knock(
                target=agent,
                event=EVENT_PHASE_READY,
                summary=reason,
                source_agent=source_agent,
                extra={
                    "story_id": story_id,
                    "phase_id": next_phase.id,
                    "phase_title": next_phase.title,
                },
            )
            knocked.append(agent)
            logger.info("Knock sent: %s → %s (story=%s, phase=%s)", source_agent, agent, story_id, next_phase.id)
        except Exception as exc:
            logger.warning("Knock write failed for agent=%s: %s", agent, exc)

    return knocked


# ── action=complete ───────────────────────────────────

async def complete_handler(
    story_id: str,
    final_summary: str = "",
    acting_as: str = ACTING_AS_DEFAULT,
) -> str:
    """申请完成 Story · Request story completion (L3 硬拦截).

    这是 Flow 引擎唯一的硬拦截点。系统强制检查：
    1. 所有 Phase 的所有 Task 都 Done
    2. 所有 Task 都有有效的 progress_log 记录
    3. 无未处理 Bug
    4. 旧发布门禁 + 036 联调验收守卫（``flow.completion.resolve_issue``）

    🚪 **落点是 ``resolved``，不是 ``done``**（036 上线前补口）：执行完成 = ``resolved``
    （Task 全完成 + 必需联调 Gate 全 `pass`）；``done`` 只由**人类验收**产生 ——
    本函数在 resolved 后发「✅ 执行完成 · 等待验收」授权卡，人类点「确认验收」才 done，
    点「打回整改」则回到 reopen（0.5.4 · #406 起是独立状态）。无授权通道 / 无人类验收人时保持 resolved，
    由人类用 ``/验收`` 兜底。
    本处理函数与命令层 ``flow.commands.complete`` **共用同一个完成服务**
    （``flow.completion.resolve_issue``）—— 这里不再自己调 ``update_story_status``、
    也不再自己写一套完成判定。

    Args:
        story_id: Story ID
        final_summary: 最终总结（可选，≤500 字符）
        acting_as: ``self``（默认）| ``owner`` —— 身份维度（#398）：``owner`` 时收口
            转交命令层 ``flow.commands.complete``（同一条命令、同一个授权 / 项目角色 /
            owner 天花板判据、同一套审计）；被拒不回落 self

    Returns:
        JSON: {completed, story_id, status: resolved, note} or {rejected|blocked, ...}
    """
    from .issue import normalize_acting_as

    dimension, acting_as_error = normalize_acting_as(
        acting_as, action="complete", supported=STORY_FLOW_ACTIONS,
    )
    if acting_as_error:
        return acting_as_error

    try:
        ensure_schema()
    except Exception:
        pass

    try:
        story = get_issue(story_id)
    except KeyError as exc:
        return json.dumps(
            {"error": str(exc.args[0]) if exc.args else f"Story not found: {story_id}"},
            ensure_ascii=False,
        )
    # 统一解析：story_id 可以是内部 id 或 KEY-123 ⇒ 后续查询一律用规范内部 id。
    story_id = str(getattr(story, "id", "") or story_id)

    # ── 🚫 所有权闸（P0 · 设计 §L2.5）：**完成 = 调度终态** ──────────────
    # 与 advance 同一判据（「推进」的终点）—— 同一件事不能一个单位管一个不管。
    refusal = _owner_gate(story_id)
    if refusal is not None:
        return refusal

    # ── 身份维度（#398）：owner ⇒ 收口转交命令层（凭据带 acting_as=owner）
    credential = None
    if dimension == "owner":
        credential, owner_error = _owner_credential("完成")
        if owner_error:
            return owner_error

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
                "Fix all missing items above, then retry story_flow(action='complete'). "
                "This is a hard gate — no exceptions."
            ),
        }, ensure_ascii=False)

    # ── 🧹 临时区闸门（工作区生命周期 · 设计 workspace-scratch-lifecycle §3）──────
    # 「完成」前必须逐项处置本智能体 / 本需求单留在 scratch 里的文件；
    # 否则拒绝**静默**完成（漏整理一次就漏一次，提示词挡不住）。
    # 三道：promote（进知识库）/ discard（进隔离区）/ defer（带到期时间与理由）。
    try:
        _scratch_gate.require_settled(story_id=story_id, agent=_PROFILE)
    except _scratch_gate.ScratchGateError as scratch_blocked:
        _bounded = scratch_blocked.report
        return json.dumps(
            {
                "completed": False,
                "blocked": True,
                "error": _scratch_gate.CODE_SCRATCH_NOT_SETTLED,
                "story_id": story_id,
                "story_title": story.title,
                "unhandled": _bounded.get("unhandled") or [],
                "unhandled_total": scratch_blocked.unhandled_total,
                "truncated": bool(_bounded.get("truncated")),
                "max_listed": _bounded.get("max_listed", _scratch_gate.MAX_LISTED),
                "hint": _scratch_gate.hint_text(),
            },
            ensure_ascii=False,
        )

    if credential is not None:
        # ── acting_as=owner（#398）：收口走命令层 ``flow.commands.complete`` ——
        #    与 ``_completion.resolve_issue`` 同一个完成服务 + 命令层的授权 / 项目
        #    角色 / owner 天花板 / 幂等 / 审计（on_behalf=owner）。被拒不回落 self。
        from ..flow import commands as flow_commands

        result = flow_commands.complete(credential, story_id=story_id)
        if not result.ok:
            data = dict(result.data or {})
            code = result.code or "rejected"
            if code == "gate_blocked":
                return json.dumps({
                    "completed": False,
                    "blocked": True,
                    "error": "gate_blocked",
                    "story_id": story_id,
                    "story_title": story.title,
                    "blocker_codes": list(data.get("blocker_codes") or []),
                    "blockers": list(data.get("blockers") or []),
                    "can_override": bool(data.get("can_override", False)),
                    "acting_as": "owner",
                    "hint": (
                        "A human can handle this explicitly (archive with a recorded reason). "
                        "AI cannot override the gate."
                    ),
                }, ensure_ascii=False)
            return json.dumps({
                "completed": False,
                "blocked": True,
                "rejected": True,
                "refused": True,
                "error": code,
                "story_id": story_id,
                "story_title": story.title,
                "failed_level": data.get("failed_level", ""),
                "checks": data.get("checks"),
                "detail": data,
                "acting_as": "owner",
                "hint": (
                    "acting_as=owner 仍然要过命令层的授权 / 项目角色 / owner 天花板与完成"
                    "守卫；被拒不回落 self 重试 · the owner dimension still goes through "
                    "the command's grant checks and completion guards; no fallback to self."
                ),
            }, ensure_ascii=False)
        resolved = dict(result.data or {})
    else:
        try:
            resolved = _completion.resolve_issue(
                story_id, surface="tools.story_flow.complete"
            )
        except _GateBlocked as blocked:
            # 🚪 门禁（**阻断态**）：已完成但门禁不通过（missing_evidence / open_bug / …）。
            # 智能体路径**不给覆盖口子** —— 覆盖是人类的动作（飞书 /archive <id> <原因>）。
            gate_result = blocked.result
            return json.dumps({
                "completed": False,
                "blocked": True,
                "error": "gate_blocked",
                "story_id": story_id,
                "story_title": story.title,
                "blocker_codes": list(gate_result.codes),
                "blockers": [b.to_dict() for b in gate_result.blockers],
                "can_override": bool(gate_result.can_override),
                "hint": (
                    "A human can handle this explicitly (archive with a recorded reason). "
                    "AI cannot override the gate."
                ),
            }, ensure_ascii=False)
        except _completion.CompletionError as e:
            # 完成服务的前置条件不成立（story_not_found / issue_archived / version_conflict）
            return json.dumps({
                "completed": False,
                "blocked": True,
                "error": e.code,
                "story_id": story_id,
                "detail": e.detail,
                "hint": (
                    "Re-read the issue before completing; an archived issue must be reopened "
                    "first. No AI override."
                ),
            }, ensure_ascii=False)
        except Exception as e:
            # 036 阶段 4：进 ``resolved`` 被守卫拒绝（Task 未全完成 / 联调 Gate 未过）。
            # 结构化返回，不把「执行没做完」伪装成「系统出错」——智能体的下一步不同。
            blocked_code = getattr(e, "code", "")
            if isinstance(blocked_code, str) and blocked_code in (
                "tasks_not_resolved",
                "integration_gate_required",
                "integration_gate_failed",
                "flow_binding_unresolved",
            ):
                return json.dumps({
                    "completed": False,
                    "blocked": True,
                    "error": blocked_code,
                    "story_id": story_id,
                    "detail": getattr(e, "detail", {}) or {},
                    "hint": (
                        "The bound flow version's gate declarations cannot be resolved "
                        "(template missing / unparsable / digest drift); fail-closed. "
                        "Fix the template or rebind the primary flow. No AI override."
                        if blocked_code == "flow_binding_unresolved"
                        else "Execution is not finished yet. Resolve every task, then get the "
                        "flow's integration gate decided (pass) before resolving the issue. "
                        "No AI override."
                    ),
                }, ensure_ascii=False)
            return json.dumps({"error": f"Failed to update story status: {e}"})

    if len(final_summary) > 500:
        final_summary = final_summary[:497] + "..."

    # #305 根因修复：resolve 成功 ⇒ 自动解绑**当前会话焦点**（仅当焦点就是该 Story）。
    # 不再依赖 story_archive 释放焦点 —— 已交付（resolved）现在不走归档，它直接回报
    # 交接待办；焦点若留在这里，会话会一直注入「等待验收」横幅。
    focus_unbound = _release_focus_after_resolve(story_id)

    # 执行完成 → 人类验收授权卡（只发卡，不阻塞；决策由卡片回调落地）
    #    注意：不要复用完成前的 story 对象（它的 status 还是 in_progress），
    #    让 request_acceptance_card 从库里重新读 resolved 的那一行。
    card = await request_acceptance_card(story_id)
    outcome = str(card.get("outcome") or "")
    if outcome in ("sent", "pending"):
        # 交付侧不再发「执行完成」生命周期卡：验收授权卡本身就是唯一入口。
        # 保留 `_notify` 回调给其他事件，但 completed 不再触发框架交付卡。
        hint = (
            "验收授权卡已发，请在卡片上点「确认验收」或「打回整改」。"
            if outcome == "sent"
            else "该需求已有待决策的验收卡，请直接在卡片上操作。"
        )
        return json.dumps({
            "completed": True,
            "story_id": story_id,
            "story_title": story.title,
            "status": resolved.get("status", _completion.STATUS_RESOLVED),
            "gate_mode": resolved.get("gate_mode"),
            "note": resolved.get("note") or _completion.RESOLVED_NOTE,
            "final_summary": final_summary or "(no summary provided)",
            "awaiting_acceptance": True,
            "approval": outcome,
            "approval_id": card.get("approval_id", ""),
            "focus_unbound": focus_unbound,
            "message": (
                "✅ 执行完成（resolved），等待验收 · "
                "Execution complete (resolved), awaiting acceptance"
            ),
            "hint": hint,
        }, ensure_ascii=False)

    # 没有授权通道 / 没有验收人 / 发送失败：保持 resolved，不再发交付侧卡片；
    # 工具返回 hint，由当前智能体在回复里告知人类用 `/验收` 兜底。
    hint = (
        "审批通道不可用，请人类回复 /验收 <story_id> 打开验收卡。"
        if outcome == "no_channel"
        else "未绑定人类验收人；请先补 user_id，或由人类执行 /验收 <story_id>。"
        if outcome == "no_confirmer"
        else "验收卡发送失败；请由人类执行 /验收 <story_id> 重试。"
    )
    return json.dumps({
        "completed": True,
        "story_id": story_id,
        "story_title": story.title,
        "status": resolved.get("status", _completion.STATUS_RESOLVED),
        "gate_mode": resolved.get("gate_mode"),
        "note": resolved.get("note") or _completion.RESOLVED_NOTE,
        "final_summary": final_summary or "(no summary provided)",
        "awaiting_acceptance": True,
        "approval": outcome or "unavailable",
        "focus_unbound": focus_unbound,
        "message": (
            "✅ 执行完成（resolved），等待验收 · "
            "Execution complete (resolved), awaiting acceptance"
        ),
        "hint": hint,
    }, ensure_ascii=False)


# ── Tool definitions ──────────────────────────────────


# ── 工具入口（单 handler · 按 args["action"] 分支）· Single entry point ──────

async def handler(
    action: str,
    story_id: str = "",
    task_id: str = "",
    status: str = "",
    summary: str = "",
    completed_items: list[str] | None = None,
    current_item: str = "",
    blockers: list[str] | None = None,
    artifacts: list[str] | None = None,
    estimated_remaining_minutes: int = 0,
    final_summary: str = "",
    acting_as: str = ACTING_AS_DEFAULT,
) -> str:
    """需求流程推进工具入口 · The single entry point of the ``story_flow`` tool.

    Args:
        action: start | progress | advance | complete
        story_id: Story ID（四个动作都必填）
        task_id: progress —— Task ID
        status: progress —— 'in_progress' | 'done'
        summary: progress —— 一句话进度描述
        completed_items / current_item: progress —— 完成子项 / 当前子项
        blockers: progress —— 阻塞项（非空 ⇒ Task 自动标 Blocked）
        artifacts: progress —— 产出物路径列表
        estimated_remaining_minutes: progress —— 预计剩余时间
        final_summary: complete —— 最终总结（≤500 字符）
        acting_as: ``self``（默认）| ``owner`` —— 身份维度（#398）。四个动作都真的走
            凭据 / 命令层 ⇒ 都支持 ``owner``；非法取值 ⇒ ``invalid_acting_as``（不回落
            self）。各 handler 自己校验（单一校验点，见 ``issue.normalize_acting_as``）。
    """
    act = (action or "").strip().lower()

    if act == "start":
        return await start_handler(story_id=story_id, acting_as=acting_as)
    if act == "progress":
        return await progress_handler(
            story_id=story_id, task_id=task_id, status=status, summary=summary,
            completed_items=completed_items, current_item=current_item,
            blockers=blockers, artifacts=artifacts,
            estimated_remaining_minutes=estimated_remaining_minutes,
            acting_as=acting_as,
        )
    if act == "advance":
        return await advance_handler(story_id=story_id, acting_as=acting_as)
    if act == "complete":
        return await complete_handler(
            story_id=story_id, final_summary=final_summary, acting_as=acting_as,
        )

    if not act:
        return f"[story_flow] ❌ 缺少 action · action is required（{' / '.join(STORY_FLOW_ACTIONS)}）"
    return (
        f"[story_flow] ❌ 无效 action · Invalid action: '{act}'"
        f"（{' / '.join(STORY_FLOW_ACTIONS)}）"
    )


# ── tool definition for ToolRegistry ────────────────────────────────

STORY_FLOW_TOOL_DEF: dict[str, Any] = {
    "name": "story_flow",
    # ── 动作级策略（工具 × 动作 · docs/design/tool-system.md §5.2）───────
    #    progress ⇒ 改任务状态（**动作流**，名字像汇报）⇒ 汇总回合不给。
    #    advance / complete ⇒ **调度类**（设计 §L2「✅ 允调度类」）⇒ 汇总回合放行，
    #        但必须过调用级判据 ``dispatch_binding``：绑定「已有的、自己拥有的 Story」。
    # 🔴 §3.4 合并以前，这一条做不到：整条工具按名字进执行类 ⇒ 调度一并失去
    #    （验收门实测 31/35）。合并**是安全的**，前提正是这里看得见动作。
    "policy": declare(
        tool="story_flow",
        action_param="action",
        hint="report-or-dispatch",
        actions={
            "start": {"risk": RISK_RISKY_WRITE, "summary_turn": False, "class": CLASS_EXECUTE},
            "progress": {"risk": RISK_RISKY_WRITE, "summary_turn": False, "class": CLASS_EXECUTE},
            "advance": {
                "risk": RISK_RISKY_WRITE, "summary_turn": True, "class": CLASS_DISPATCH,
                "turn_rules": ("dispatch_binding",),
            },
            "complete": {
                "risk": RISK_RISKY_WRITE, "summary_turn": True, "class": CLASS_DISPATCH,
                "turn_rules": ("dispatch_binding",),
            },
        },
    ),
    "description": (
        "推动需求前进 · Drive a Story through its lifecycle (one tool, four actions).\n\n"
        "ACTIONS:\n"
        "- start: 把 Issue 从 open 推进到 in_progress（不要求主 Flow，"
        "只有 Story 所有者可以做）· start working on the Story\n"
        "- progress: 汇报 Task 进度（status='in_progress' 开始 / 'done' 完成；"
        "blockers 非空自动标 Blocked）—— 落 progress_log，推进与完成时被核验 · "
        "report task progress\n"
        "- advance: 当前 Phase 全部 Task 完成后申请推进到下一 Phase"
        "（系统核验 Task 状态 + progress_log；不通过返回缺失项）· advance to the "
        "next phase\n"
        "- complete: 申请完成 Story（L3 硬拦截：所有 Task done + 有 progress_log "
        "+ 无未处理 Bug；不通过硬拒绝）· complete the Story\n\n"
        "推进 / 完成属于**调度动作**：只有 Story 所有者（且必须是本体）可以做。\n\n"
        "IDENTITY DIMENSION:\n"
        "acting_as（可选，缺省 'self'）：'self' 以智能体自己行动；'owner' 代表责任主体"
        "（项目的 owner）行动 —— 凭据带 acting_as=owner 进同一套六级 gate（授权查 :owner "
        "组 / owner:delegate 开关、项目角色按 owner 算、审计 on_behalf=owner）。"
        "四个动作都支持；取值不认识 ⇒ invalid_acting_as（不回落 self）。"
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": list(STORY_FLOW_ACTIONS),
                "description": "操作类型 · Action: start / progress / advance / complete",
            },
            "story_id": {
                "type": "string",
                "description": (
                    "Story ID 或 ``KEY-123``（四个动作都必填；内部 id 优先，"
                    "找不到才按 issue_key 解析）· Story id"
                ),
            },
            "task_id": {
                "type": "string",
                "description": "Task ID（仅 progress）· task id",
            },
            "status": {
                "type": "string",
                "enum": ["in_progress", "done"],
                "description": "progress：in_progress（开始/进行中）或 done（已完成）",
            },
            "summary": {
                "type": "string",
                "description": "progress：一句话描述当前进度（≤200 字符）· progress summary",
            },
            "completed_items": {
                "type": "array",
                "items": {"type": "string"},
                "description": "progress：本次完成的子项列表 · completed items",
            },
            "current_item": {
                "type": "string",
                "description": "progress：当前正在做的子项名称 · current item",
            },
            "blockers": {
                "type": "array",
                "items": {"type": "string"},
                "description": "progress：阻塞项列表（非空 ⇒ Task 自动标 Blocked）",
            },
            "artifacts": {
                "type": "array",
                "items": {"type": "string"},
                "description": "progress：产出物文件路径列表 · artifacts",
            },
            "estimated_remaining_minutes": {
                "type": "integer",
                "description": "progress：预计剩余时间（分钟）· ETA minutes",
                "minimum": 0,
            },
            "final_summary": {
                "type": "string",
                "description": "complete：最终总结（≤500 字符）· final summary",
            },
            "acting_as": {
                "type": "string",
                "enum": ["self", "owner"],
                "description": (
                    "身份维度（#398，可选，缺省 self）：self = 以智能体自己行动；"
                    "owner = 代表责任主体（owner）行动（授权查 :owner 组 / owner:delegate、"
                    "项目角色按 owner 算、审计 on_behalf=owner）。四个动作都支持；"
                    "取值不认识 ⇒ invalid_acting_as（不回落 self）· identity dimension"
                ),
                "default": "self",
            },
        },
        "required": ["action"],
    },
    "handler": handler,
}


def create_story_flow_tool() -> dict[str, Any]:
    """返回 story_flow 工具定义（副本）· Return a copy of the story_flow tool def."""
    return dict(STORY_FLOW_TOOL_DEF)
