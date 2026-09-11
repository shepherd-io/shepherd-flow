"""Kanban Dispatcher — scans ready tasks and spawns Worker processes.

Phase 6 M5: Status semantics shifted to requirement-delivery perspective.
The dispatcher handles cross-engine dispatch (kanban as cross-engine contract).
Engine-internal Agent coordination goes through shared perception (signals/memory).

Status semantics (code layer, fields preserved):
  open → assigned → in_progress → delivered → accepted
  (blocked / rework / rejected retained for exceptions)

Dispatcher no longer enforces "single Profile single Worker" — that was
engine-internal scheduling logic. Cross-engine dispatch handles all
ready tasks without mutual exclusion.

Runs within the Gateway process. Every N seconds:
1. Scans kanban_tasks WHERE status='ready' ORDER BY priority DESC
2. Spawns subprocess: shepherd worker --task-id <id>
"""

from __future__ import annotations

import asyncio
import logging
import os
import subprocess
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

from . import data

logger = logging.getLogger("shepherd.dispatcher")

# Default: stale after 4 hours without heartbeat
STALE_TIMEOUT_HOURS = 4
# Default scan interval: 10 seconds
DEFAULT_SCAN_INTERVAL = 10


class Dispatcher:
    """Kanban task dispatcher — scans and spawns workers.

    Cross-engine dispatch only. Engine-internal agents coordinate via
    shared perception (context_signals / shared_memory), not kanban.
    """

    def __init__(
        self,
        scan_interval: int = DEFAULT_SCAN_INTERVAL,
        stale_timeout_hours: int = STALE_TIMEOUT_HOURS,
    ):
        self.scan_interval = scan_interval
        self.stale_timeout = timedelta(hours=stale_timeout_hours)
        self._running_tasks: dict[str, subprocess.Popen] = {}

    async def run(self) -> None:
        """Main dispatch loop. Call from asyncio event loop."""
        logger.info(
            "Dispatcher started (scan=%ds, stale_timeout=%dh, mode=cross-engine)",
            self.scan_interval,
            STALE_TIMEOUT_HOURS,
        )
        while True:
            try:
                await self._scan_and_dispatch()
                self._reap_finished_workers()
                await self._check_stale_workers()
            except Exception:
                logger.exception("Dispatcher scan error")
            await asyncio.sleep(self.scan_interval)

    async def _scan_and_dispatch(self) -> None:
        """Scan ready tasks and spawn workers.

        Cross-engine dispatch: handles all ready tasks without
        per-assignee mutual exclusion. Engine-internal coordination
        goes through shared perception, not kanban.
        """
        try:
            ready_tasks = data.list_tasks(status="ready", limit=100)
        except Exception:
            logger.exception("Failed to list ready tasks")
            return

        for task in ready_tasks:
            # Spawn worker for each ready task (no per-assignee cap)
            await self._spawn_worker(task)

    async def _spawn_worker(self, task: data.KanbanTask) -> None:
        """Spawn a worker subprocess for the given task."""
        try:
            data.update_task_status(
                task.id,
                "running",
                started_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                run_count=task.run_count + 1,
            )
        except Exception:
            logger.exception("Failed to update task status for %s", task.id)
            return

        try:
            # 开发任务（kanban worker）→ SHEPHERD_FLOW_MODE=development：
            # SelfGuard 允许改框架代码但需 code.modify P0 审批（docs/security/self-guard.md）
            worker_env = dict(os.environ)
            worker_env["SHEPHERD_FLOW_MODE"] = "development"
            proc = subprocess.Popen(
                [sys.executable, "-m", "shepherd.cli", "worker", "--task-id", task.id],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                env=worker_env,
            )
            self._running_tasks[task.id] = proc
            logger.info("Spawned worker for %s (pid=%d)", task.id, proc.pid)
        except Exception:
            logger.exception("Failed to spawn worker for %s", task.id)
            # Rollback status
            try:
                data.update_task_status(task.id, "ready")
            except Exception:
                pass

    def _reap_finished_workers(self) -> None:
        """Reap exited worker processes."""
        finished = []
        for task_id, proc in self._running_tasks.items():
            if proc.poll() is not None:
                finished.append(task_id)
        for task_id in finished:
            del self._running_tasks[task_id]
            logger.info("Worker for %s exited", task_id)

    async def _check_stale_workers(self) -> None:
        """Reclaim tasks where the worker hasn't heartbeated in STALE_TIMEOUT_HOURS."""
        cutoff = (datetime.now() - self.stale_timeout).strftime("%Y-%m-%d %H:%M:%S")
        try:
            # Direct query for stale running tasks
            from .data import _connect

            with _connect() as conn:
                stale_rows = conn.execute(
                    """SELECT id, run_count, max_attempts FROM kanban_tasks
                       WHERE status = 'running'
                       AND (last_heartbeat IS NULL OR last_heartbeat < ?)""",
                    (cutoff,),
                ).fetchall()

            for row in stale_rows:
                task_id = row["id"]
                run_count = row["run_count"]
                max_attempts = row["max_attempts"]

                if run_count < max_attempts:
                    data.update_task_status(task_id, "ready")
                    data.add_comment(
                        task_id, "dispatcher",
                        f"RECLAIMED: no heartbeat for {STALE_TIMEOUT_HOURS}h "
                        f"(run {run_count}/{max_attempts})"
                    )
                    logger.info("Reclaimed stale task %s → ready", task_id)
                else:
                    data.update_task_status(task_id, "blocked")
                    data.add_comment(
                        task_id, "dispatcher",
                        f"BLOCKED: max attempts ({max_attempts}) exhausted after timeout"
                    )
                    logger.warning("Max attempts for %s → blocked", task_id)

                # Clean up zombie process reference
                self._running_tasks.pop(task_id, None)
        except Exception:
            logger.exception("Stale worker check error")
