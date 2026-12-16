"""Kanban tools — Agent-facing tool implementations.

These are registered into the ToolRegistry so Agent profiles can call them.
Each function returns a dict with the tool definition (name, description, input_schema, handler).
"""

from __future__ import annotations

import json
import logging
import time
from datetime import datetime
from typing import Any

from . import data

logger = logging.getLogger("shepherd.kanban.tools")


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


# ── helpers ───────────────────────────────────────────────────

def _task_to_dict(task: data.KanbanTask) -> dict[str, Any]:
    """Convert a KanbanTask to a JSON-safe dict for Agent consumption."""
    return {
        "id": task.id,
        "title": task.title,
        "body": task.body,
        "assignee": task.assignee,
        "status": task.status,
        "priority": task.priority,
        "workspace_kind": task.workspace_kind,
        "workspace_path": task.workspace_path,
        "created_by": task.created_by,
        "created_at": task.created_at,
        "started_at": task.started_at,
        "completed_at": task.completed_at,
        "run_count": task.run_count,
        "max_attempts": task.max_attempts,
        "last_heartbeat": task.last_heartbeat,
        "parents": task.parents,
        "children": task.children,
        "comments": task.comments,
        "summary": task.summary,
        "metadata": task.metadata,
    }


# ── 终态交付（统一入口 · 看板任务）─────────────────────────────
# blocked 不是「等待」，是「请求输入」：进入 blocked 必须携带「我需要什么」投递出去，
# 否则就是「卡住但不说话」—— 创建方永远不知道要给你什么。


def _kanban_targets(task: data.KanbanTask) -> list[str]:
    """看板任务的交付目标：创建方 + 承接方（去重）。

    ``created_by`` 是「谁交办的」，阻塞时最需要知道的人；``assignee`` 是承接方
    （多智能体协作时它也要知道任务停了）。
    """
    from ..flow import delivery as hub

    targets: list[str] = []
    for who in (task.created_by or "", task.assignee or ""):
        for t in hub.resolve_targets(assignee=who):
            if t not in targets:
                targets.append(t)
    return targets


async def _deliver_task_terminal(
    task: data.KanbanTask,
    *,
    final_status: str,
    summary: str,
    detail: str = "",
) -> dict[str, Any]:
    """看板任务进入终态 → 走统一交付入口 ``deliver()``（不自己发消息）。"""
    from ..flow import delivery as hub

    d = hub.Delivery(
        subject_type=hub.SUBJECT_TASK,
        subject_id=task.id,
        subject_title=task.title,
        final_status=final_status,
        summary=summary,
        detail=detail,
        pointer=f"kanban_show {task.id}",
        targets=_kanban_targets(task),
    )
    try:
        outcome = await hub.deliver(d)
    except Exception as exc:  # noqa: BLE001 - 交付通道异常不得吞掉任务状态变更
        logger.warning("看板终态交付失败 · kanban delivery failed: %s", exc)
        return {"delivered": False, "error": str(exc)[:300], "targets": d.targets}
    return outcome.as_dict()


# ── kanban_show ───────────────────────────────────────────────

async def kanban_show(task_id: str) -> str:
    """Show full details of a kanban task."""
    try:
        task = data.get_task(task_id)
        return json.dumps(_task_to_dict(task), indent=2, ensure_ascii=False)
    except KeyError as e:
        return json.dumps({"error": str(e)})


# ── kanban_list ───────────────────────────────────────────────

async def kanban_list(
    assignee: str | None = None,
    status: str | None = None,
    limit: int = 50,
) -> str:
    """List kanban tasks, optionally filtered."""
    tasks = data.list_tasks(assignee=assignee, status=status, limit=limit)
    result = {
        "count": len(tasks),
        "tasks": [_task_to_dict(t) for t in tasks],
    }
    return json.dumps(result, indent=2, ensure_ascii=False)


# ── kanban_create ─────────────────────────────────────────────

async def kanban_create(
    title: str,
    assignee: str,
    body: str | None = None,
    status: str = "ready",
    priority: int = 0,
    parents: list[str] | None = None,
    created_by: str | None = None,
    story_id: str | None = None,
) -> str:
    """Create a new kanban task."""
    # Prepend story_id to body for traceability
    if story_id and body:
        body = f"[story_id: {story_id}]\n{body}"
    elif story_id:
        body = f"[story_id: {story_id}]"
    task = data.create_task(
        title=title,
        assignee=assignee,
        body=body,
        status=status,
        priority=priority,
        parents=parents,
        created_by=created_by,
    )
    return json.dumps({"created": task.id, "title": task.title, "assignee": task.assignee})


# ── kanban_complete ───────────────────────────────────────────

async def kanban_complete(
    task_id: str,
    summary: str | None = None,
    metadata: str | None = None,
) -> str:
    """Mark a task as done. Optionally attach summary and metadata for handoff.

    When a task is completed, all child tasks whose parents are now all done
    are automatically promoted from 'todo' to 'ready'.
    """
    try:
        task = data.get_task(task_id)
    except KeyError as e:
        return json.dumps({"error": str(e)})

    # ── 🧹 临时区闸门 · Scratch gate ──────────────────────────────────────
    # 完成前必须逐项处置**该任务**留在 scratch 里的文件（promote / discard /
    # defer）。拒绝静默完成：漏整理一次就漏一次，靠提示词挡不住。
    # Design: docs/design/workspace-scratch-lifecycle.md §3
    from ..workspace import gate as _scratch_gate

    try:
        _scratch_gate.require_settled(task_id=task_id, agent=task.assignee or "")
    except _scratch_gate.ScratchGateError as scratch_blocked:
        _bounded = scratch_blocked.report
        return json.dumps(
            {
                "completed": False,
                "error": scratch_blocked.code,
                "task_id": task_id,
                "unhandled": _bounded.get("unhandled") or [],
                "unhandled_total": scratch_blocked.unhandled_total,
                "truncated": bool(_bounded.get("truncated")),
                "max_listed": _bounded.get("max_listed", _scratch_gate.MAX_LISTED),
                "hint": _scratch_gate.hint_text(),
            },
            ensure_ascii=False,
            indent=2,
        )

    extra: dict[str, Any] = {
        "completed_at": _now(),
    }
    if summary:
        extra["summary"] = summary
    if metadata:
        extra["metadata"] = metadata

    data.update_task_status(task_id, "done", **extra)

    # Promote children whose parents are all done
    promoted = data.check_and_promote_children(task_id)

    # 终态交付（统一入口）：完成也要交付 —— 免得「做完了但没人知道」
    delivery = await _deliver_task_terminal(
        task,
        final_status="completed",
        summary=summary or f"看板任务已完成 · kanban task done: {task.title}",
        detail=str(metadata or ""),
    )

    result = {
        "completed": task_id,
        "summary": summary,
        "promoted_children": promoted,
        "delivery": delivery,
    }
    return json.dumps(result, indent=2, ensure_ascii=False)


# ── kanban_block ──────────────────────────────────────────────

async def kanban_block(task_id: str, reason: str) -> str:
    """Block a task (needs human input to continue).

    **blocked 不是「等待」，是「请求输入」**：必须携带「我需要什么」（reason）
    投递出去，否则请求不送达 = 永远得不到回应 = 永久停滞。
    """
    try:
        task = data.get_task(task_id)
    except KeyError as e:
        return json.dumps({"error": str(e)})

    data.update_task_status(task_id, "blocked")
    comment = data.add_comment(task_id, "system", f"BLOCKED: {reason}")

    delivery = await _deliver_task_terminal(
        task,
        final_status="blocked",
        summary=f"看板任务被阻塞，需要输入 · blocked, needs input: {task.title}",
        detail=f"我需要什么 · Need: {reason}",
    )
    return json.dumps({
        "blocked": task_id,
        "comment_id": comment["id"],
        "reason": reason,
        "delivery": delivery,
    }, ensure_ascii=False)


# ── kanban_comment ────────────────────────────────────────────

async def kanban_comment(task_id: str, author: str, body: str) -> str:
    """Add a comment to a task's comment thread."""
    try:
        data.get_task(task_id)
    except KeyError as e:
        return json.dumps({"error": str(e)})

    comment = data.add_comment(task_id, author, body)
    return json.dumps({"comment": comment})


# ── kanban_heartbeat ──────────────────────────────────────────

async def kanban_heartbeat(task_id: str) -> str:
    """Send a heartbeat for a long-running task to prevent timeout reclamation."""
    try:
        task = data.get_task(task_id)
    except KeyError as e:
        return json.dumps({"error": str(e)})

    data.update_task_status(
        task_id, "running",
        last_heartbeat=_now(),
        heartbeat_count=task.heartbeat_count + 1,
    )
    return json.dumps({"heartbeat": task_id, "count": task.heartbeat_count + 1})


# ── kanban_unblock ────────────────────────────────────────────

async def kanban_unblock(task_id: str, comment: str | None = None) -> str:
    """Unblock a task, returning it to 'ready' status."""
    try:
        task = data.get_task(task_id)
    except KeyError as e:
        return json.dumps({"error": str(e)})

    if task.status != "blocked":
        return json.dumps({"error": f"Task {task_id} is not blocked (status: {task.status})"})

    data.update_task_status(task_id, "ready")
    if comment:
        data.add_comment(task_id, "system", f"UNBLOCKED: {comment}")
    return json.dumps({"unblocked": task_id})


# ── kanban_link ───────────────────────────────────────────────

async def kanban_link(parent_id: str, child_id: str) -> str:
    """Add a parent→child dependency link between tasks."""
    try:
        data.get_task(parent_id)
        data.get_task(child_id)
    except KeyError as e:
        return json.dumps({"error": str(e)})

    data.add_parent_link(parent_id, child_id)
    return json.dumps({"linked": f"{parent_id} → {child_id}"})


# ── tool definitions (for registry) ───────────────────────────

TOOL_DEFINITIONS = [
    {
        "name": "kanban_show",
        "description": "Show full details of a kanban task including parents, children, and comments.",
        "input_schema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string", "description": "Task ID (e.g., t_xxxxxxxx)"},
            },
            "required": ["task_id"],
        },
        "handler": kanban_show,
    },
    {
        "name": "kanban_list",
        "description": "List kanban tasks, optionally filtered by assignee and/or status.",
        "input_schema": {
            "type": "object",
            "properties": {
                "assignee": {"type": "string", "description": "Filter by assignee profile ID"},
                "status": {"type": "string", "description": "Filter by status: triage, todo, ready, running, blocked, done"},
                "limit": {"type": "integer", "description": "Max tasks to return (default 50)"},
            },
            "required": [],
        },
        "handler": kanban_list,
    },
    {
        "name": "kanban_create",
        "description": "Create a new kanban task. The dispatcher will automatically pick up 'ready' tasks. Use story_id to link tasks to Flute stories for traceability.",
        "input_schema": {
            "type": "object",
            "properties": {
                "title": {"type": "string", "description": "Task title"},
                "assignee": {"type": "string", "description": "Profile ID of the assignee"},
                "body": {"type": "string", "description": "Task description / instructions"},
                "status": {"type": "string", "description": "Initial status (default: 'ready')"},
                "priority": {"type": "integer", "description": "Priority (higher = more urgent)"},
                "parents": {"type": "array", "items": {"type": "string"}, "description": "Parent task IDs for dependency tracking"},
                "created_by": {"type": "string", "description": "Who created this task"},
                "story_id": {"type": "string", "description": "Flute story ID for cross-agent traceability. Prepended to body as [story_id: xxx]"},
            },
            "required": ["title", "assignee"],
        },
        "handler": kanban_create,
    },
    {
        "name": "kanban_complete",
        "description": "Mark a task as done. Children whose parents are all done are auto-promoted to 'ready'.",
        "input_schema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string", "description": "Task ID to complete"},
                "summary": {"type": "string", "description": "Summary of what was done (handoff to parent/children)"},
                "metadata": {"type": "string", "description": "JSON metadata for handoff"},
            },
            "required": ["task_id"],
        },
        "handler": kanban_complete,
    },
    {
        "name": "kanban_block",
        "description": "Block a task because it needs human input. Stays blocked until manually unblocked.",
        "input_schema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string", "description": "Task ID to block"},
                "reason": {"type": "string", "description": "Why the task is blocked"},
            },
            "required": ["task_id", "reason"],
        },
        "handler": kanban_block,
    },
    {
        "name": "kanban_comment",
        "description": "Add a comment to a task's comment thread.",
        "input_schema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string", "description": "Task ID"},
                "author": {"type": "string", "description": "Comment author"},
                "body": {"type": "string", "description": "Comment text"},
            },
            "required": ["task_id", "author", "body"],
        },
        "handler": kanban_comment,
    },
    {
        "name": "kanban_heartbeat",
        "description": "Send a heartbeat for a long-running task. Prevents timeout reclamation by the dispatcher.",
        "input_schema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string", "description": "Task ID to heartbeat"},
            },
            "required": ["task_id"],
        },
        "handler": kanban_heartbeat,
    },
    {
        "name": "kanban_unblock",
        "description": "Unblock a blocked task, returning it to 'ready' so the dispatcher picks it up again.",
        "input_schema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string", "description": "Task ID to unblock"},
                "comment": {"type": "string", "description": "Optional comment explaining the unblock"},
            },
            "required": ["task_id"],
        },
        "handler": kanban_unblock,
    },
    {
        "name": "kanban_link",
        "description": "Add a parent→child dependency link between two tasks.",
        "input_schema": {
            "type": "object",
            "properties": {
                "parent_id": {"type": "string", "description": "Parent task ID"},
                "child_id": {"type": "string", "description": "Child task ID"},
            },
            "required": ["parent_id", "child_id"],
        },
        "handler": kanban_link,
    },
]
