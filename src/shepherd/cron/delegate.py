"""Delegate — synchronous task delegation from parent to child Agent.

Usage:
    result = await delegate_task(
        title="Sub-task name",
        assignee="<agent-profile>",
        body="Design the layout for page X",
        parent_task_id="t_abc123",
        timeout_seconds=600,
    )
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Any

from shepherd.kanban import data

logger = logging.getLogger("shepherd.delegate")

# Defaults
DEFAULT_POLL_INTERVAL = 5  # seconds
DEFAULT_TIMEOUT = 3600     # 1 hour


class DelegationError(Exception):
    """Base exception for delegation failures."""
    pass


class DelegationTimeout(DelegationError):
    """Child task did not complete within timeout."""
    pass


class DelegationBlocked(DelegationError):
    """Child task was blocked (needs human input)."""

    def __init__(self, task_id: str, reason: str = ""):
        self.task_id = task_id
        self.reason = reason
        super().__init__(f"Task {task_id} blocked: {reason}")


@dataclass
class DelegateResult:
    """Result of a delegated task."""
    task_id: str
    summary: str | None
    metadata: str | None
    status: str


async def delegate_task(
    title: str,
    assignee: str,
    body: str,
    parent_task_id: str | None = None,
    timeout_seconds: float = DEFAULT_TIMEOUT,
    poll_interval: float = DEFAULT_POLL_INTERVAL,
) -> DelegateResult:
    """Create a child kanban task and wait for its completion.

    Args:
        title: Task title
        assignee: Profile ID to execute the task
        body: Task instructions
        parent_task_id: Optional parent task (creates dependency link)
        timeout_seconds: Max seconds to wait for completion
        poll_interval: Seconds between status checks

    Returns:
        DelegateResult with task_id, summary, metadata, status

    Raises:
        DelegationTimeout: Child did not complete within timeout
        DelegationBlocked: Child was blocked
    """
    parents = [parent_task_id] if parent_task_id else None

    child_task = data.create_task(
        title=title,
        assignee=assignee,
        body=body,
        status="ready",
        parents=parents,
        created_by="delegate",
    )

    logger.info("Delegate: created child task %s → %s", child_task.id, assignee)

    # Poll until done, blocked, or timeout
    elapsed = 0
    while elapsed < timeout_seconds:
        await asyncio.sleep(poll_interval)
        elapsed += poll_interval

        try:
            task = data.get_task(child_task.id)
        except KeyError:
            raise DelegationError(f"Child task {child_task.id} disappeared")

        if task.status == "done":
            return DelegateResult(
                task_id=task.id,
                summary=task.summary,
                metadata=task.metadata,
                status="done",
            )

        if task.status == "blocked":
            # Get the last comment for the block reason
            reason = ""
            if task.comments:
                reason = task.comments[-1].get("body", "")
            raise DelegationBlocked(task.id, reason)

    raise DelegationTimeout(
        f"Child task {child_task.id} did not complete within {timeout_seconds}s "
        f"(status: {task.status if 'task' in locals() else 'unknown'})"
    )
