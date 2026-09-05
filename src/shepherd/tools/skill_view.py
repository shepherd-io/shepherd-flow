"""skill_view tool — load full content of a specific skill by name.

Companion to skills_list. The agent first calls skills_list to discover
available skills, then skill_view(name='...') to load the full SKILL.md.

Directory search order: L3 (profile-specific) → L2 (shared) → L1 (builtin
+ engine main). Empty / non-existent directories are skipped; the first
layer that contains the skill wins (no more "first isdir breaks" bug).
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from ..paths import resolve_skill_dirs

# 当前 profile（与 gateway 一致）· Current profile (aligned with gateway)
def _current_profile() -> str:
    return os.environ.get("SHEPHERD_PROFILE", "muyangren")


def _skill_search_candidates(profile_id: str) -> list[str]:
    """非空候选技能目录（L3 → L2 → L1 builtin → L1 main）。

    Non-empty candidate skill dirs (L3 → L2 → L1 builtin → L1 main).
    空目录 / 不存在目录直接跳过 · Skip empty or missing directories.
    """
    return [
        d for d in resolve_skill_dirs(profile_id)
        if d and os.path.isdir(d) and any(os.scandir(d))
    ]


async def skill_view_handler(
    name: str = "",
    *,
    _skills_dir_override: str = "",
    **kwargs: Any,
) -> str:
    """Load the full SKILL.md content for a skill.

    Args:
        name: The skill name (must match the skill directory name).
    """
    if not name:
        return "(skill_view) Missing required parameter: name"

    # 显式 override 用于测试 · Explicit override for tests
    if _skills_dir_override:
        candidates = [_skills_dir_override]
    else:
        candidates = _skill_search_candidates(_current_profile())

    skill_md = None
    for directory in candidates:
        if not directory:
            continue
        path = Path(directory).expanduser().resolve()
        if not path.is_dir():
            continue

        # 直接子目录命中 · Direct child dir match
        skill_dir = path / name
        if skill_dir.is_dir():
            candidate_md = skill_dir / "SKILL.md"
            if candidate_md.is_file():
                skill_md = candidate_md
                break

        # 递归搜索嵌套技能 · Recursive search for nested skills
        if skill_md is None:
            for root, dirs, files in os.walk(str(path)):
                if name in dirs:
                    candidate = Path(root) / name / "SKILL.md"
                    if candidate.is_file():
                        skill_md = candidate
                        break
            if skill_md:
                break

    if skill_md is None:
        return f"(skill_view) Skill not found: {name}"

    try:
        content = skill_md.read_text(encoding="utf-8")
    except Exception as e:
        return f"(skill_view) Error reading {skill_md}: {e}"

    # Truncate very long skills to ~8000 chars to avoid blowing context
    if len(content) > 10000:
        content = content[:8000] + "\n\n...(truncated, use read_file for full content)"

    return f"# Skill: {name}\n\n{content}"


# ── tool definition for ToolRegistry ──────────────────

SKILL_VIEW_TOOL_DEF: dict[str, Any] = {
    "name": "skill_view",
    "description": (
        "Load the full content of a specific skill by name. "
        "Use this after skills_list to read a skill's complete instructions. "
        "The name must match a skill directory name (e.g. 'my-skill')."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "name": {
                "type": "string",
                "description": "The skill name to load (matches directory name)",
            },
        },
        "required": ["name"],
    },
    "handler": skill_view_handler,
}
