"""skills_list tool — scan the skills directory and return an index summary.

Designed to work with the progressive skill index in ContextBuilder.
Returns name + description + triggers for every discovered skill.
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any


async def skills_list_handler(
    skills_dir: str = "skills",
    *,
    _skills_dir_override: str = "",
    **kwargs: Any,
) -> str:
    """Scan *skills_dir* and return a markdown summary of all skills.

    Each entry includes:
      - name
      - description (first sentence from SKILL.md frontmatter)
      - triggers  (prioritised list of use cases, extracted from description)

    Args:
        skills_dir: Path to the skills directory (default ``"skills"``).
    """
    directory = _skills_dir_override or skills_dir
    path = Path(directory).expanduser().resolve()

    if not path.is_dir():
        return f"(skills_list) Directory not found: {path}"

    entries: list[dict[str, str]] = []
    for skill_dir in sorted(path.iterdir()):
        if not skill_dir.is_dir():
            continue
        skill_md = skill_dir / "SKILL.md"
        if not skill_md.is_file():
            continue

        try:
            name, desc, triggers = _parse_skill_md(skill_md)
        except Exception:
            name = skill_dir.name
            desc = "(parse error)"
            triggers = ""

        entries.append({"name": name, "description": desc, "triggers": triggers})

    if not entries:
        return f"(skills_list) No SKILL.md files found in {path}"

    lines = ["# Skills Index", ""]
    for e in entries:
        lines.append(f"- **{e['name']}**: {e['description']}")
        if e["triggers"]:
            lines.append(f"  Triggers: {e['triggers']}")

    return "\n".join(lines)


def _parse_skill_md(filepath: Path) -> tuple[str, str, str]:
    """Extract name, description, and triggers from a SKILL.md file.

    Returns:
        (name, description, triggers_string)
    """
    text = filepath.read_text(encoding="utf-8")

    # name from frontmatter or directory name
    name_match = re.search(r"^name:\s*(.+)$", text, re.MULTILINE)
    name = name_match.group(1).strip() if name_match else filepath.parent.name

    # description from frontmatter
    desc_match = re.search(r"^description:\s*(.+)$", text, re.MULTILINE)
    description = desc_match.group(1).strip() if desc_match else "(no description)"

    # triggers from "Use when" / "When to use" / "Triggers" sections
    triggers: list[str] = []
    trigger_pattern = re.compile(
        r"(?:Use when|When to use|Triggers)[:\s]*(.+)$",
        re.MULTILINE | re.IGNORECASE,
    )
    for m in trigger_pattern.finditer(text):
        triggers.append(m.group(1).strip())

    return name, description, "; ".join(triggers)


# ── tool definition for ToolRegistry ──────────────────

SKILLS_LIST_TOOL_DEF: dict[str, Any] = {
    "name": "skills_list",
    "description": (
        "Scan the configured skills directory and return a markdown index "
        "of all available skills with name, description, and trigger conditions. "
        "Use this to discover what skills are installed without loading them all."
    ),
    "input_schema": {
        "type": "object",
        "properties": {},
        "required": [],
    },
    "handler": skills_list_handler,
}
