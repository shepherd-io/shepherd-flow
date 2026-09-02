"""story_archive tool — 归档/恢复 Story · Archive/Reopen Story.

Story 生命周期（design-story-lifecycle-v1.0）：done ≠ archived。
- done     = 流程状态（目标达成），仍可对话（补充/复盘/微调）——焦点保持
- archived = 生命周期状态（话题终结），显式用户动作，归档后可 reopen

归档动作：标记 `archived` + 解绑会话焦点 + 记录归档时间。
恢复动作：`archived → in_progress`（清除归档时间），配合 /continue 或直接绑定会话。

会话绑定回调由 Gateway 注入（与 story_bind 同模式）：
set_archive_callbacks(bind_fn, unbind_fn, get_fn)
set_bind_context(chat_id, user_id)
"""

from __future__ import annotations

import json
from typing import Any, Callable, Optional

from ..flow.db import (
    ensure_schema,
    get_story_opt,
    archive_story,
    reopen_story,
)
from ..locales import LocaleManager

# ── Gateway 注入 · Injected by Gateway at init ──
_bind_fn: Optional[Callable[[str], None]] = None
_unbind_fn: Optional[Callable[[], Optional[str]]] = None
_get_fn: Optional[Callable[[], Optional[str]]] = None
_chat_id: str = ""
_user_id: str = ""
_locales = LocaleManager()   # 默认 env SHEPHERD_LANGUAGE → en；Gateway 用 set_locale 对齐


def set_archive_callbacks(
    bind_fn: Callable[[str], None],
    unbind_fn: Callable[[], Optional[str]],
    get_fn: Optional[Callable[[], Optional[str]]] = None,
) -> None:
    """注入会话绑定回调 · Inject session binding callbacks from Gateway."""
    global _bind_fn, _unbind_fn, _get_fn
    _bind_fn = bind_fn
    _unbind_fn = unbind_fn
    _get_fn = get_fn


def set_bind_context(chat_id: str, user_id: str) -> None:
    """设置当前会话上下文 · Set current session context for bindings."""
    global _chat_id, _user_id
    _chat_id = chat_id
    _user_id = user_id


def set_locale(lang: str) -> None:
    """设置语言 · Set locale (Gateway 调用，与 reporter locale 对齐)."""
    global _locales
    _locales = LocaleManager(lang)


async def handler(story_id: str = "", action: str = "archive") -> str:
    """归档/恢复 Story · Archive or reopen a Story.

    Args:
        story_id: Story ID（空 = 当前会话焦点 Story）
        action: 'archive'（归档）或 'reopen'（恢复，archived → in_progress）

    Returns:
        JSON: 归档/恢复结果
    """
    try:
        ensure_schema()
    except Exception:
        pass

    action = action.lower().strip()
    if action not in ("archive", "reopen"):
        return json.dumps({
            "error": f"Unknown action: '{action}'. Must be 'archive' or 'reopen'.",
        }, ensure_ascii=False)

    # ── 解析 story_id：显式指定或当前焦点 ──
    if not story_id:
        if _get_fn is not None:
            story_id = _get_fn() or ""
        if not story_id:
            return json.dumps({
                "error": _locales.t("story.no_focus"),
                "hint": "Pass story_id explicitly or bind a Story to this session first.",
            }, ensure_ascii=False)

    # ── 验证 Story 存在 · Validate Story exists ──
    story = get_story_opt(story_id)
    if story is None:
        return json.dumps(
            {"error": _locales.t("story.not_found", story_id=story_id)},
            ensure_ascii=False,
        )

    if action == "archive":
        if story.status == "archived":
            return json.dumps({
                "status": "already_archived",
                "story_id": story_id,
                "archived_at": story.archived_at or "",
                "message": _locales.t("story.archived_already"),
            }, ensure_ascii=False)
        archived = archive_story(story_id)
        if not archived:
            return json.dumps({
                "status": "not_found",
                "story_id": story_id,
                "message": _locales.t("story.already_gone"),
            }, ensure_ascii=False)
        # 解绑会话焦点（若当前焦点就是该 Story）· Unbind if it is the current focus
        unbound = False
        if _get_fn is not None:
            current = _get_fn() or ""
            if current == story_id and _unbind_fn is not None:
                try:
                    _unbind_fn()
                    unbound = True
                except Exception:
                    pass
        fresh = get_story_opt(story_id)
        return json.dumps({
            "status": "archived",
            "story_id": story_id,
            "story_title": story.title,
            "archived_at": fresh.archived_at if fresh else "",
            "focus_unbound": unbound,
            "message": _locales.t("story.archived"),
            "hint": "Reopen anytime with /continue <story_id> or story_archive(action='reopen').",
        }, ensure_ascii=False)

    # action == "reopen"
    if story.status != "archived":
        return json.dumps({
            "error": _locales.t("story.reopen_not_archived", story_id=story_id, status=story.status),
            "story_id": story_id,
            "status": story.status,
        }, ensure_ascii=False)
    reopened = reopen_story(story_id)
    if not reopened:
        return json.dumps({
            "error": _locales.t("story.reopen_failed", story_id=story_id),
            "story_id": story_id,
        }, ensure_ascii=False)
    # 恢复后重新绑定会话焦点 · Re-bind session focus on reopen
    bound = False
    if _bind_fn is not None:
        try:
            _bind_fn(story_id)
            bound = True
        except Exception:
            pass
    fresh = get_story_opt(story_id)
    return json.dumps({
        "status": "reopened",
        "story_id": story_id,
        "story_title": story.title,
        "new_status": fresh.status if fresh else "in_progress",
        "focus_bound": bound,
        "message": _locales.t("story.reopened"),
    }, ensure_ascii=False)


STORY_ARCHIVE_TOOL_DEF: dict[str, Any] = {
    "name": "story_archive",
    "description": (
        "归档/恢复 Story · Archive or reopen a Story.\\n"
        "归档（action='archive'）：标记 archived + 解绑会话焦点 + 记录归档时间 —— "
        "话题真正终结时用，done 之后仍可继续对话（补充/复盘），只有归档才结束话题。\\n"
        "恢复（action='reopen'）：archived → in_progress，重新绑定会话焦点。\\n"
        "story_id 缺省时取当前会话焦点 Story。"
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "story_id": {
                "type": "string",
                "description": "Story ID（空 = 当前会话焦点 Story）",
            },
            "action": {
                "type": "string",
                "enum": ["archive", "reopen"],
                "description": "操作：archive（归档，默认）或 reopen（恢复）",
                "default": "archive",
            },
        },
        "required": [],
    },
    "handler": handler,
}
