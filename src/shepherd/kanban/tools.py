"""Kanban tools — Agent-facing tool implementations.

These are registered into the ToolRegistry so Agent profiles can call them.
Each function returns a dict with the tool definition (name, description, input_schema, handler).
"""

from __future__ import annotations

import json
import time
from datetime import datetime
from typing import Any

from . import data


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

    result = {
        "completed": task_id,
        "summary": summary,
        "promoted_children": promoted,
    }
    return json.dumps(result, indent=2, ensure_ascii=False)


# ── kanban_block ──────────────────────────────────────────────

async def kanban_block(task_id: str, reason: str) -> str:
    """Block a task (needs human input to continue)."""
    try:
        data.get_task(task_id)
    except KeyError as e:
        return json.dumps({"error": str(e)})

    data.update_task_status(task_id, "blocked")
    comment = data.add_comment(task_id, "system", f"BLOCKED: {reason}")
    return json.dumps({"blocked": task_id, "comment_id": comment["id"], "reason": reason})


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
