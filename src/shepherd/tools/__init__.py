"""Built-in tools for Shepherd agents.

Design: docs/design/skills.md
Design: docs/design/tool-system.md
"""

from __future__ import annotations

from .read_file import read_file
from .send_message import send_message
from .search_tool import search_files_tool
from .list_dir import list_dir_tool
from .git_tool import git_tool
from .process_tool import process
from .terminal import terminal
from .web_search import web_search
from .write_file import write_file
from .write_signal import (
    write_signal,
    set_backend as write_signal_set_backend,
    require_bound as write_signal_require_bound,
    is_bound as write_signal_is_bound,
)
from .patch_tool import patch_tool
from .todo_tool import todo_tool, reset_store as todo_reset
from .db_query import db_query_tool

# ── Story 工具 · Story tools ──
# ``story``：单工具六动作（create / list / view / bind / flow_bind / owner）——
# §3.4 判据 4 合并（同一对象、同风险、动作数 ≤ 8）。旧六兄弟不留别名。
from .issue import STORY_TOOL_DEF, set_bind_callbacks, set_locale as story_set_locale
# ``story_flow``：单工具四动作（start / progress / advance / complete）——
# 「推动需求前进」与「需求本身」是两个概念（判据 5），故不并进 ``story``。
from .issue_flow import STORY_FLOW_TOOL_DEF, set_advance_callbacks
from .issue_approval import STORY_APPROVAL_TOOL_DEF, set_locale as story_approval_set_locale
from .issue_delete import STORY_DELETE_TOOL_DEF, set_approval_deps, set_delete_context
from .issue_archive import (
    STORY_ARCHIVE_TOOL_DEF,
    set_archive_callbacks,
    set_bind_context as story_archive_set_bind_context,
    set_locale as story_archive_set_locale,
)

from .list_flute_agents import LIST_FLUTE_AGENTS_TOOL_DEF
# ── 收尾声明 · Closure declaration（牧笛投递归属 · 声明制）──────────────
# 模型**只声明**（deliver / answer），框架在**回合边界写出一次**（收尾单一写者）；
# 闭合型经 `send_message` 直发会被本地拒绝。设计：docs/design/flute-adapter.md。
from .declare_closure import DECLARE_CLOSURE_TOOL_DEF
from .cron_tool import CRON_TOOL_DEF, set_locale as cron_set_locale

# ── 子智能体工具面 · Subagent tool face（#231-a：spawn / wait / result / cancel / list）──
# 单一工具五动作：只建 subagent run + 落 run.prompt；不执行（worker 在后续切片）、
# 不建 worktree（worktree_isolation 只记录请求事实）。
from .subagent import SUBAGENT_TOOL_DEF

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
    "read_file", "search_files_tool", "list_dir_tool", "git_tool", "send_message", "terminal", "process",
    "web_search",
    "write_file", "write_signal", "write_signal_set_backend",
    "write_signal_require_bound", "write_signal_is_bound", "patch_tool",
    "todo_tool", "todo_reset", "db_query_tool",
    "STORY_TOOL_DEF", "set_bind_callbacks", "story_set_locale",
    "STORY_FLOW_TOOL_DEF", "set_advance_callbacks",
    "STORY_DELETE_TOOL_DEF", "set_approval_deps", "set_delete_context",
    "STORY_APPROVAL_TOOL_DEF", "story_approval_set_locale",
    "STORY_ARCHIVE_TOOL_DEF", "set_archive_callbacks",
    "story_archive_set_bind_context", "story_archive_set_locale",
    "LIST_FLUTE_AGENTS_TOOL_DEF",
    "DECLARE_CLOSURE_TOOL_DEF",
    "CRON_TOOL_DEF", "cron_set_locale",
    "SUBAGENT_TOOL_DEF",
    "SKILL_TOOL_DEF",
    "PROJECT_CREATE_TOOL_DEF", "PROJECT_LIST_TOOL_DEF",
    "project_set_approval_deps", "set_project_context",
]