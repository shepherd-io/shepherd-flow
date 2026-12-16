"""Kanban Worker — executes assigned tasks with heartbeat support.

Usage:
    shepherd worker --task-id <id>

The Worker:
1. Loads the task from kanban_tasks
2. Sets up heartbeat (periodic kanban_heartbeat calls)
3. Executes the Agent loop with task.body as prompt
4. On success: kanban_complete with summary
5. On failure: kanban_block with reason
"""

from __future__ import annotations

import asyncio
import logging
import sys
import traceback
from datetime import datetime
from pathlib import Path
from typing import Any

from . import data

logger = logging.getLogger("shepherd.worker")

# Default heartbeat interval: 5 minutes
DEFAULT_HEARTBEAT_INTERVAL = 300


class Worker:
    """Task worker that executes a kanban task."""

    def __init__(
        self,
        task_id: str,
        heartbeat_interval: int = DEFAULT_HEARTBEAT_INTERVAL,
    ):
        self.task_id = task_id
        self.heartbeat_interval = heartbeat_interval
        self._heartbeat_task: asyncio.Task | None = None
        self._stop_heartbeat = asyncio.Event()

    async def run(self, agent_loop_fn=None) -> str:
        """Execute the task. Returns summary string.

        If agent_loop_fn is provided, it's called with (prompt, profile) and
        expected to return the agent's response text.
        """
        # Load task
        try:
            task = data.get_task(self.task_id)
        except KeyError:
            logger.error("Task not found: %s", self.task_id)
            return "TASK_NOT_FOUND"

        if task.status != "running":
            # Dispatcher should have set it to running, but check
            data.update_task_status(self.task_id, "running",
                                    started_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"))

        logger.info("Worker started for %s: %s", self.task_id, task.title)

        # Start heartbeat loop
        self._start_heartbeat()

        try:
            if agent_loop_fn and task.body:
                # Execute agent loop
                result = await agent_loop_fn(task.body, task.assignee)
                summary = result[:1000] if result else "Task completed"
            else:
                summary = f"Worker executed task: {task.title}"

            # ── 🧹 临时区闸门（完成前必须逐项处置 scratch）──────────────────
            # 不静默完成：有未处置文件 ⇒ 直接 blocked（**不重试** —— 重试只会
            # 烧掉预算再撞同一面墙），并把清单与三种处置写进 comment 让人/模型接手。
            from ..workspace import gate as _scratch_gate

            try:
                _scratch_gate.require_settled(
                    task_id=self.task_id, agent=task.assignee or ""
                )
            except _scratch_gate.ScratchGateError as scratch_blocked:
                data.update_task_status(self.task_id, "blocked")
                paths = scratch_blocked.paths[:20]
                more = scratch_blocked.unhandled_total - len(paths)
                message = (
                    f"SCRATCH_NOT_SETTLED: {scratch_blocked.unhandled_total} file(s) still "
                    f"need a disposition: {', '.join(paths)}"
                    + (f" …and {more} more." if more > 0 else "")
                    + f"\n{_scratch_gate.hint_text()}"
                )
                data.add_comment(self.task_id, "worker", message)
                logger.warning("Worker blocked on scratch gate: %s", self.task_id)
                return message

            # Complete the task
            data.update_task_status(
                self.task_id, "done",
                completed_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                summary=summary,
            )

            # Promote children whose parents are all done
            promoted = data.check_and_promote_children(self.task_id)
            if promoted:
                logger.info("Promoted children: %s", promoted)

            logger.info("Worker completed %s", self.task_id)
            return summary

        except Exception as exc:
            tb = traceback.format_exc()
            logger.exception("Worker failed for %s", self.task_id)

            task = data.get_task(self.task_id)
            if task.run_count < task.max_attempts:
                # Retry
                data.update_task_status(self.task_id, "ready")
                data.add_comment(
                    self.task_id, "worker",
                    f"FAILED (attempt {task.run_count}/{task.max_attempts}): {exc}\n{tb[:500]}"
                )
                return f"RETRYING: {exc}"
            else:
                # Max attempts exhausted — block
                data.update_task_status(self.task_id, "blocked")
                data.add_comment(
                    self.task_id, "worker",
                    f"BLOCKED after {task.max_attempts} attempts: {exc}\n{tb[:500]}"
                )
                # 终态交付（统一入口）：blocked = 请求输入，必须携带「我需要什么」投递出去
                try:
                    from .tools import _deliver_task_terminal

                    await _deliver_task_terminal(
                        task,
                        final_status="blocked",
                        summary=(
                            f"看板任务连续 {task.max_attempts} 次执行失败，已阻塞、需要输入 · "
                            f"blocked after {task.max_attempts} attempts: {task.title}"
                        ),
                        detail=f"{type(exc).__name__}: {exc}",
                    )
                except Exception:  # noqa: BLE001 - 交付失败不得掩盖阻塞状态
                    logger.exception("看板阻塞交付失败 · block delivery failed")
                return f"BLOCKED: {exc}"

        finally:
            self._stop_heartbeat.set()
            if self._heartbeat_task:
                self._heartbeat_task.cancel()

    def _start_heartbeat(self) -> None:
        """Start the background heartbeat loop."""
        async def _heartbeat_loop():
            while not self._stop_heartbeat.is_set():
                try:
                    data.update_task_status(
                        self.task_id, "running",
                        last_heartbeat=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                    )
                except Exception:
                    logger.exception("Heartbeat failed for %s", self.task_id)
                try:
                    await asyncio.wait_for(
                        self._stop_heartbeat.wait(),
                        timeout=self.heartbeat_interval,
                    )
                    break  # stop event set
                except asyncio.TimeoutError:
                    continue  # heartbeat interval elapsed, loop again

        self._heartbeat_task = asyncio.create_task(_heartbeat_loop())


# ── CLI entry ─────────────────────────────────────────────────

def main():
    """CLI entry for `shepherd worker --task-id <id>`."""
    import argparse

    parser = argparse.ArgumentParser(description="Kanban Worker")
    parser.add_argument("worker", nargs="?")
    parser.add_argument("--task-id", required=True, help="Task ID to execute")
    args = parser.parse_args()

    worker = Worker(task_id=args.task_id)

    async def _run():
        summary = await worker.run()
        print(f"Worker result: {summary}")

    asyncio.run(_run())


if __name__ == "__main__":
    main()
