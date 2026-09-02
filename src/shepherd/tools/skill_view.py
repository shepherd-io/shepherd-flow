"""skill_view tool — load full content of a specific skill by name.

Companion to skills_list. The agent first calls skills_list to discover
available skills, then skill_view(name='...') to load the full SKILL.md.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from ..paths import get_shepherd_home, get_skills_dir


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

    # Determine skills directory
    directory = _skills_dir_override
    if not directory:
        # Try common locations
        candidates = [
            os.path.join(get_shepherd_home(), "profiles", "default", "skills"),
            get_skills_dir(),
        ]
        for c in candidates:
            if os.path.isdir(c):
                directory = c
                break

    if not directory:
        return "(skill_view) Skills directory not found"

    path = Path(directory).expanduser().resolve()

    # Search for the skill
    skill_md = None
    for skill_dir in path.iterdir():
        if not skill_dir.is_dir():
            continue
        if skill_dir.name == name:
            skill_md = skill_dir / "SKILL.md"
            if skill_md.is_file():
                break
            skill_md = None

    # Also try recursive search for nested skills
    if skill_md is None:
        for root, dirs, files in os.walk(str(path)):
            for d in dirs:
                if d == name:
                    candidate = Path(root) / d / "SKILL.md"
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
