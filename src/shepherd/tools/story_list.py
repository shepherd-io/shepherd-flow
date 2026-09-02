"""story_list tool — 列出 Story · List Stories."""

from __future__ import annotations

import json
from typing import Any
from ..flow.db import ensure_schema
from ..flow.db import list_stories


async def handler(
    status: str = "",
    limit: int = 20,
    order_by: str = "updated_at",
    order_dir: str = "desc",
    verbose: bool = False,
) -> str:
    """列出 Story · List Stories.

    Args:
        status: 过滤状态（空=所有，open/in_progress/done/archived）
        limit: 返回数量上限（默认 20）
        order_by: 排序字段（created_at | updated_at，默认 updated_at）
        order_dir: 排序方向（asc | desc，默认 desc；牧羊人要找最老的可传 asc）
        verbose: true=完整 title；false=精简（title 截断 40 字，控上下文）

    Returns:
        JSON: stories 列表（不含 content）+ 总数
    """
    try:
        ensure_schema()
    except Exception:
        pass

    stories, total = list_stories(
        status=status,
        limit=limit,
        order_by=order_by,
        order_dir=order_dir,
    )

    items = []
    for s in stories:
        title = s.title
        truncated = False
        if not verbose and len(title) > 40:
            title = title[:40]
            truncated = True
        items.append({
            "id": s.id,
            "title": title,
            "title_truncated": truncated,
            "status": s.status,
            "created_at": s.created_at,
            "updated_at": s.updated_at,
            "assignee": s.assignee or "",
        })

    result = {
        "count": total,
        "stories": items,
    }
    if total > len(items):
        result["hint"] = f"共 {total} 条，仅显示前 {limit} 条"

    return json.dumps(result, ensure_ascii=False)


STORY_LIST_TOOL_DEF: dict[str, Any] = {
    "name": "story_list",
    "description": (
        "列出 Story · List all Stories.\\n"
        "可选 status 过滤（open/in_progress/done/archived）；\\n"
        "order_by=created_at|updated_at（默认 updated_at），order_dir=asc|desc（默认 desc，"
        "找最老的用 asc）；\\n"
        "verbose=false（默认）精简输出：title 截断 40 字、不含 content（控上下文），"
        "verbose=true 返回完整 title。"
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "status": {
                "type": "string",
                "description": "过滤状态：open / in_progress / done / archived（空=所有）",
            },
            "limit": {
                "type": "integer",
                "description": "返回数量上限（默认 20）",
                "default": 20,
            },
            "order_by": {
                "type": "string",
                "enum": ["created_at", "updated_at"],
                "description": "排序字段（默认 updated_at；找最老的 Story 用 created_at）",
                "default": "updated_at",
            },
            "order_dir": {
                "type": "string",
                "enum": ["asc", "desc"],
                "description": "排序方向（默认 desc；找最老的用 asc）",
                "default": "desc",
            },
            "verbose": {
                "type": "boolean",
                "description": "false（默认）=精简：title 截断 40 字、不含 content；true=完整 title",
                "default": False,
            },
        },
        "required": [],
    },
    "handler": handler,
}
