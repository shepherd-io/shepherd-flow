"""story_progress tool — LLM 进度报告工具 · Progress Reporting Tool.

LLM 在每个 Task 开始时/更新时调用此工具汇报进度。
这是 Flow 引擎的核心：LLM 主动汇报 → 系统事后验证。

Design: Flow Story 工具重命名
"""

from __future__ import annotations

import json
from typing import Any

from ..flow.db import (
    write_progress_log,
    get_task,
    update_task_status,
    ensure_schema,
)


async def handler(
    story_id: str,
    task_id: str,
    status: str,
    summary: str = "",
    completed_items: list[str] | None = None,
    current_item: str = "",
    blockers: list[str] | None = None,
    artifacts: list[str] | None = None,
    estimated_remaining_minutes: int = 0,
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

    Returns:
        JSON: ProgressReport {report_id, checkpoint_status, warnings}
    """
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
            "hint": "Use story_create to create Story/Phase/Task first.",
        })

    # Validate task belongs to story
    if task.story_id != story_id:
        return json.dumps({
            "error": f"Task {task_id} does not belong to story {story_id}",
            "task_story": task.story_id,
        })

    # Truncate summary
    if len(summary) > 200:
        summary = summary[:197] + "..."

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
        )
    except Exception as e:
        return json.dumps({"error": f"Failed to write progress: {e}"})

    # Build response — re-query task status AFTER update to get fresh state
    try:
        task_after = get_task(task_id)
    except KeyError:
        task_after = task

    result = {
        "report_id": report.report_id,
        "task_id": report.task_id,
        "status": report.status,
        "checkpoint_status": report.checkpoint_status,
        "task_current_status": task_after.status,  # ← 更新后状态，不是更新前
    }

    if report.warnings:
        result["warnings"] = report.warnings

    if report.checkpoint_status == "idempotent_merge":
        result["note"] = "Duplicate report (same content within 60s) — merged with existing."

    if blockers:
        result["blocked"] = True
        result["blockers"] = blockers

    return json.dumps(result, ensure_ascii=False)


# ── Tool definitions ──────────────────────────────────

STORY_PROGRESS_TOOL_DEF: dict[str, Any] = {
    "name": "story_progress",
    "description": (
        "汇报 Task 进度 · Report task progress.\\n"
        "在开始一个 Task 时调用（status='in_progress'），"
        "在 Task 完成时调用（status='done'）。\\n"
        "如果被阻塞，在 blockers 中列出阻塞原因。\\n"
        "系统会记录到 progress_log 并在 story_advance/story_complete 时验证。"
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "story_id": {
                "type": "string",
                "description": "Story ID（需求单 ID，如 story-a1b2c3d4）",
            },
            "task_id": {
                "type": "string",
                "description": "Task ID（当前任务 ID，如 task-a1b2c3d4）",
            },
            "status": {
                "type": "string",
                "enum": ["in_progress", "done"],
                "description": "in_progress（开始/进行中）或 done（已完成）",
            },
            "summary": {
                "type": "string",
                "description": "一句话描述当前进度，≤200 字符",
            },
            "completed_items": {
                "type": "array",
                "items": {"type": "string"},
                "description": "本次完成的子项列表",
            },
            "current_item": {
                "type": "string",
                "description": "当前正在做的子项名称",
            },
            "blockers": {
                "type": "array",
                "items": {"type": "string"},
                "description": "阻塞项列表。非空时 Task 自动标记为 Blocked",
            },
            "artifacts": {
                "type": "array",
                "items": {"type": "string"},
                "description": "产出物文件路径列表",
            },
            "estimated_remaining_minutes": {
                "type": "integer",
                "description": "预计剩余时间（分钟）",
                "minimum": 0,
            },
        },
        "required": ["story_id", "task_id", "status"],
    },
    "handler": handler,
}


