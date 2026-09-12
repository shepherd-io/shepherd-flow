"""story_create tool — LLM 创建 Story/Phase/Task 结构.

LLM 自行规划工作结构，通过此工具创建：
- Story（需求单）
- Phase（阶段，属于 Story）
- Task（任务，属于 Phase）

Design: Flow 流程引擎优化方案
"""

from __future__ import annotations

import json
from typing import Any

from ..flow.db import (
    ensure_schema,
    create_phase,
    create_task,
    get_story,
    get_phase,
    get_story_phases,
)


async def handler(
    entity: str,
    title: str,
    flow: str = "",
    content: str = "",
    story_id: str = "",
    phase_id: str = "",
    sequence: int = 1,
    assignee: str = "",
) -> str:
    """创建 Story 结构 · Create Story entity (Story/Phase/Task).

    LLM 自行规划工作结构，通过此工具创建。
    必须先创建 Story → Phase → Task，按层级顺序。

    Args:
        entity: 'story' | 'phase' | 'task'
        title: 实体标题。entity='story' 时 = 需求的一句话摘要（建议 ≤50 字），超 50 字自动截断
        content: 完整需求描述（可选，仅 entity='story' 时使用，title/content 分开落库）
        flow: Flow 模板名（如 "coding-flow"），仅 entity="story" 时有效
        story_id: 所属 Story ID（创建 phase/task 时必填）
        phase_id: 所属 Phase ID（创建 task 时必填）
        sequence: 排序序号（默认 1）
        assignee: 任务负责人 Agent profile ID（创建 task 时可选，用于多 Agent 协作 knock）

    Returns:
        JSON: 创建的实体信息
    """
    try:
        ensure_schema()
    except Exception:
        pass

    entity = entity.lower().strip()

    if entity == "story":
        from ..flow import trigger as story_trigger

        # 统一触发源（source_type=agent-tool）：工具调用不引入外部回程通道
        # （reply_channel=none，结果就在同一个会话里）。
        # flow 只能由本工具显式指定 —— 显式为空时不做机械匹配（保持裸 Story 行为，
        # 匹配/绑定由 trigger_story 的人类消息与 cron 路径各自决定）。
        result_trigger = story_trigger.trigger_story(story_trigger.StoryTrigger(
            source_type=story_trigger.SOURCE_AGENT_TOOL,
            title=title,
            content=content,
            source_ref=story_id or "",
            reply_channel="none",
            flow=flow or "",
            flow_matcher=lambda _text: [],
        ))
        s = result_trigger.story
        truncated = bool(s.title != (title or "").strip())

        # ── flow 参数：按 Flow 模板创建 Phase（共用 flow.templates 逻辑，
        #    支持 coding-flow / ops-flow / test-flow 等）──
        created_phases = [
            {"id": p.id, "title": p.title, "sequence": p.sequence, "status": p.status}
            for p in get_story_phases(s.id)
        ] if flow else []

        result: dict[str, Any] = {
            "created": "story",
            "id": s.id,
            "title": s.title,
            "status": s.status,
            "source_type": s.source_type,
            "flow_status": s.flow_status,
        }
        if content:
            result["content"] = s.content
        if truncated:
            result["title_truncated"] = True
            result["hint_title"] = (
                "title 超 50 字已截断为摘要；完整需求应放 content 参数，"
                "title 只保留一句话摘要（建议 ≤50 字）"
            )
        if created_phases:
            result["flow"] = flow
            result["phases_created"] = len(created_phases)
            result["phases"] = created_phases
        result["hint"] = "Now create phases with entity='phase' and this story_id"

        return json.dumps(result, ensure_ascii=False)

    elif entity == "phase":
        if not story_id:
            return json.dumps({"error": "story_id is required when creating a phase"})
        try:
            get_story(story_id)
        except KeyError:
            return json.dumps({"error": f"Story not found: {story_id}"})

        p = create_phase(story_id=story_id, title=title, sequence=sequence)
        return json.dumps({
            "created": "phase",
            "id": p.id,
            "story_id": p.story_id,
            "title": p.title,
            "sequence": p.sequence,
            "status": p.status,
            "hint": "Now create tasks with entity='task' and this phase_id",
        }, ensure_ascii=False)

    elif entity == "task":
        if not story_id:
            return json.dumps({"error": "story_id is required when creating a task"})
        if not phase_id:
            return json.dumps({"error": "phase_id is required when creating a task"})
        try:
            get_phase(phase_id)
        except KeyError:
            return json.dumps({"error": f"Phase not found: {phase_id}"})

        t = create_task(phase_id=phase_id, story_id=story_id, title=title, sequence=sequence, assignee=assignee)
        return json.dumps({
            "created": "task",
            "id": t.id,
            "phase_id": t.phase_id,
            "story_id": t.story_id,
            "title": t.title,
            "assignee": t.assignee or "(unassigned)",
            "sequence": t.sequence,
            "status": t.status,
        }, ensure_ascii=False)

    else:
        return json.dumps({
            "error": f"Unknown entity: '{entity}'. Must be 'story', 'phase', or 'task'.",
        })


STORY_CREATE_TOOL_DEF: dict[str, Any] = {
    "name": "story_create",
    "description": (
        "创建 Story 结构 · Create Story entity (Story/Phase/Task).\\n"
        "必须先创建 Story → Phase → Task，按层级顺序。\\n"
        "entity='story': title = 需求的一句话摘要（建议 ≤50 字，超 50 自动截断），"
        "完整需求描述放 content 参数（可选）；可选 flow 参数自动创建 Phase\\n"
        "entity='phase': 需要 story_id + title\\n"
        "entity='task': 需要 story_id + phase_id + title"
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "entity": {
                "type": "string",
                "enum": ["story", "phase", "task"],
                "description": "实体类型：story → phase → task（按层级创建）",
            },
            "title": {
                "type": "string",
                "description": "实体标题。entity='story' 时 = 需求的一句话摘要（建议 ≤50 字，超 50 自动截断）；完整需求描述放 content",
            },
            "content": {
                "type": "string",
                "description": "完整需求描述（可选，仅 entity='story' 时使用；title/content 分开落库，列表/详情展示时 list 只回 title、view 回 content）",
            },
            "flow": {
                "type": "string",
                "description": "Flow 模板名（如 coding-flow），仅 entity='story' 时使用，自动按模板创建 Phase",
            },
            "story_id": {
                "type": "string",
                "description": "所属 Story ID（创建 phase/task 时必填）",
            },
            "phase_id": {
                "type": "string",
                "description": "所属 Phase ID（创建 task 时必填）",
            },
            "sequence": {
                "type": "integer",
                "description": "排序序号（默认 1）",
                "default": 1,
            },
            "assignee": {
                "type": "string",
                "description": "任务负责 Agent profile ID（仅 entity='task' 时使用，用于多 Agent 协作 knock）",
            },
        },
        "required": ["entity", "title"],
    },
    "handler": handler,
}


