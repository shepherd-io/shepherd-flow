"""story_view tool — 查看 Story 详情 · View Story Detail.

P-Story · 「本次范围」展示（设计 §4.2 P3 · 与 Story 生命周期结合）：
  返回值里带 ``project_scope``（本次范围）—— **已绑定** ⇒ ``project`` / ``paths``
  （``{name, path, role}``）/ ``primary``；**未绑定** ⇒ **明确写出来**
  「未绑定项目（搜索范围 = 未限定）」。可见性是目的：让 agent 和人都知道
  「这次有没有范围约束」（不知道 = 以为有约束 / 以为没有，两种都危险）。

  形状统一取 ``project_context.context_dict``（工具侧唯一解析入口）—— 不为「项目」自造第二种形状。
"""

from __future__ import annotations

import json
from typing import Any

from ..flow.db import (
    ensure_schema,
    get_story,
    get_story_phases,
    get_phase_tasks,
)
from ..flow.project_context import context_dict, resolve_context

#: 未绑定时的**明确**说法（不静默：空范围也必须是可见的一句话）
UNBOUND_NOTE = "未绑定项目（搜索范围 = 未限定）· No project bound (search scope unbounded)"


def _project_scope(story_id: str) -> dict:
    """「本次范围」· This Story's project scope（**永远有话说**，不给空对象）."""
    scope = context_dict(resolve_context(story_id))
    if scope is None:
        return {
            "bound": False,
            "project": None,
            "project_id": None,
            "primary": None,
            "paths": [],
            "note": UNBOUND_NOTE,
        }
    scope["bound"] = True
    return scope


async def handler(story_id: str) -> str:
    """查看 Story 详情 · View Story detail with Phases and Tasks.

    Args:
        story_id: Story ID

    Returns:
        JSON: Story 详情含 Phases + Tasks + ``project_scope``（本次范围）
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
        # 本次范围（已绑定：project/paths/primary；未绑定：明确的一句话）
        "project_scope": _project_scope(story.id),
        "phases": phase_list,
    }, ensure_ascii=False)


STORY_VIEW_TOOL_DEF: dict[str, Any] = {
    "name": "story_view",
    "description": (
        "查看 Story 详情 · View Story with Phases and Tasks.\\n"
        "返回 Story 信息 + 所有 Phase + 每个 Phase 的 Task 列表。\\n"
        "含 project_scope（本次范围）：已绑定项目 ⇒ project / paths / primary；"
        "未绑定 ⇒ 明确标注「未绑定项目（搜索范围 = 未限定）」"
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
