"""Built-in tools for Shepherd agents.

Design: docs/design/skills.md
Design: docs/design/tool-system.md
"""

from __future__ import annotations

from .read_file import read_file
from .send_message import send_message
from .search_tool import search_files_tool
from .process_tool import process
from .terminal import terminal
from .web_search import web_search
from .write_file import write_file
from .write_signal import write_signal, set_backend as write_signal_set_backend
from .patch_tool import patch_tool
from .todo_tool import todo_tool, reset_store as todo_reset
from .db_query import db_query_tool

# ── Story 工具 · Story tools ──
from .story_create import STORY_CREATE_TOOL_DEF
from .story_phase import STORY_ADVANCE_TOOL_DEF, STORY_COMPLETE_TOOL_DEF
from .story_progress import STORY_PROGRESS_TOOL_DEF
from .story_list import STORY_LIST_TOOL_DEF
from .story_view import STORY_VIEW_TOOL_DEF
from .story_bind import STORY_BIND_TOOL_DEF, set_bind_callbacks
from .story_flow_bind import STORY_FLOW_BIND_TOOL_DEF, set_locale as story_flow_bind_set_locale
from .story_approval import STORY_APPROVAL_TOOL_DEF, set_locale as story_approval_set_locale
from .story_delete import STORY_DELETE_TOOL_DEF, set_approval_deps, set_delete_context
from .story_archive import (
    STORY_ARCHIVE_TOOL_DEF,
    set_archive_callbacks,
    set_bind_context as story_archive_set_bind_context,
    set_locale as story_archive_set_locale,
)
# ➕ Story 所有者（P0 · 设计 §L2.5）：查看 / 转让
# ⚠️ 文件名 ``story_ownership`` 而不是 ``story_owner``：避免与
#    ``shepherd.flow.story_owner``（判定模块）同名产生的**导入歧义**
#    （同名模块会互相遮蔽 —— 本仓已有「import 到工具 dict 而不是模块」的先例坑）。
from .story_ownership import STORY_OWNER_TOOL_DEF

from .list_flute_agents import LIST_FLUTE_AGENTS_TOOL_DEF
from .cron_tool import CRON_TOOL_DEF, set_locale as cron_set_locale

# ── 技能工具 · Skill tool (§3.4 合并：view / list / create / patch / archive) ──
# 单一工具五动作：读（view/list 无门禁）+ 发布（create/patch/archive 角色门禁）
from .skill import SKILL_TOOL_DEF

# ── 项目入口 · Project entry (§13 裁定 2) ──
# project_create 🔴 审批工具（P0，人类授权）；project_list ✅ 只读
from .project_tool import (
    PROJECT_CREATE_TOOL_DEF,
    PROJECT_LIST_TOOL_DEF,
    set_approval_deps as project_set_approval_deps,
    set_project_context,
)

__all__ = [
    "read_file", "search_files_tool", "send_message", "terminal", "process",
    "web_search",
    "write_file", "write_signal", "write_signal_set_backend", "patch_tool",
    "todo_tool", "todo_reset", "db_query_tool",
    "STORY_CREATE_TOOL_DEF", "STORY_ADVANCE_TOOL_DEF", "STORY_COMPLETE_TOOL_DEF",
    "STORY_PROGRESS_TOOL_DEF", "STORY_LIST_TOOL_DEF", "STORY_VIEW_TOOL_DEF",
    "STORY_BIND_TOOL_DEF", "set_bind_callbacks",
    "STORY_FLOW_BIND_TOOL_DEF", "story_flow_bind_set_locale",
    "STORY_DELETE_TOOL_DEF", "set_approval_deps", "set_delete_context",
    "STORY_APPROVAL_TOOL_DEF", "story_approval_set_locale",
    "STORY_ARCHIVE_TOOL_DEF", "set_archive_callbacks",
    "story_archive_set_bind_context", "story_archive_set_locale",
    "STORY_OWNER_TOOL_DEF",
    "LIST_FLUTE_AGENTS_TOOL_DEF",
    "CRON_TOOL_DEF", "cron_set_locale",
    "SKILL_TOOL_DEF",
    "PROJECT_CREATE_TOOL_DEF", "PROJECT_LIST_TOOL_DEF",
    "project_set_approval_deps", "set_project_context",
]