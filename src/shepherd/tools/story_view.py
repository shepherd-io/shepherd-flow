"""story_view tool — 查看 Story 详情 · View Story Detail."""

from __future__ import annotations

import json
from typing import Any

from ..flow.db import (
    ensure_schema,
    get_story,
    get_story_phases,
    get_phase_tasks,
)


async def handler(story_id: str) -> str:
    """查看 Story 详情 · View Story detail with Phases and Tasks.

    Args:
        story_id: Story ID

    Returns:
        JSON: Story 详情含 Phases + Tasks
    """
    try:
        ensure_schema()
    except Exception:
        pass

    try:
        story = get_story(story_id)
    except KeyError:
        return json.dumps({"error": f"Story not found: {story_id}"})

    phases = get_story_phases(story_id)

    phase_list = []
    for p in phases:
        tasks = get_phase_tasks(p.id)
        task_list = []
        for t in tasks:
            task_list.append({
                "id": t.id,
                "title": t.title,
                "status": t.status,
                "assignee": t.assignee or "",
                "sequence": t.sequence,
            })
        phase_list.append({
            "id": p.id,
            "title": p.title,
            "status": p.status,
            "sequence": p.sequence,
            "tasks": task_list,
        })

    return json.dumps({
        "id": story.id,
        "title": story.title,
        "content": story.content or "",
        "status": story.status,
        "assignee": story.assignee or "",
        "user_id": story.user_id or "",
        "created_at": story.created_at,
        "updated_at": story.updated_at,
        "phases": phase_list,
    }, ensure_ascii=False)


STORY_VIEW_TOOL_DEF: dict[str, Any] = {
    "name": "story_view",
    "description": (
        "查看 Story 详情 · View Story with Phases and Tasks.\\n"
        "返回 Story 信息 + 所有 Phase + 每个 Phase 的 Task 列表。"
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
    "handler": handler,
}
