"""story_bind tool — 绑定当前会话到 Story · Bind Session to Story.

通过 Gateway 注入的 bind/unbind 回调操作会话-Story 绑定表。
"""

from __future__ import annotations

import json
from typing import Any

# ── Gateway 注入 · Injected by Gateway at init ──
_bind_fn = None
_unbind_fn = None
_chat_id: str = ""
_user_id: str = ""


def set_bind_callbacks(bind_fn, unbind_fn) -> None:
    """注入会话绑定回调 · Inject session binding callbacks from Gateway."""
    global _bind_fn, _unbind_fn
    _bind_fn = bind_fn
    _unbind_fn = unbind_fn


def set_bind_context(chat_id: str, user_id: str) -> None:
    """设置当前会话上下文 · Set current session context for bindings."""
    global _chat_id, _user_id
    _chat_id = chat_id
    _user_id = user_id


async def handler(
    story_id: str = "",
    action: str = "bind",
) -> str:
    """绑定/解绑会话到 Story · Bind/unbind session to/from Story.

    Args:
        story_id: Story ID（action='unbind' 时可为空）
        action: 'bind'（绑定）或 'unbind'（解绑）

    Returns:
        JSON: 绑定结果
    """
    action = action.lower().strip()

    if action == "unbind":
        if _unbind_fn is None:
            return json.dumps({"error": "story_bind not available — Gateway callbacks not injected"})
        old = _unbind_fn()
        return json.dumps({
            "unbound": True,
            "previous_story_id": old or "(none)",
        })

    # action == "bind"
    if not story_id:
        return json.dumps({"error": "story_id is required for bind action"})

    if _bind_fn is None:
        return json.dumps({"error": "story_bind not available — Gateway callbacks not injected"})

    _bind_fn(story_id)
    return json.dumps({
        "bound": True,
        "story_id": story_id,
        "message": "✅ 会话已绑定到此 Story · Session bound to Story",
    }, ensure_ascii=False)


STORY_BIND_TOOL_DEF: dict[str, Any] = {
    "name": "story_bind",
    "description": (
        "绑定/解绑当前会话到 Story · Bind/unbind session to Story.\\n"
        "action='bind': 绑定到指定 Story（需要 story_id）\\n"
        "action='unbind': 解除绑定"
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "story_id": {
                "type": "string",
                "description": "Story ID（action='bind' 时必填）",
            },
            "action": {
                "type": "string",
                "enum": ["bind", "unbind"],
                "description": "操作：bind（绑定）或 unbind（解绑）",
                "default": "bind",
            },
        },
        "required": [],
    },
    "handler": handler,
}
