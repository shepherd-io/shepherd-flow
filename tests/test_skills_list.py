"""Unit tests for skills_list tool."""

from __future__ import annotations

import tempfile
from pathlib import Path

import pytest

from shepherd.tools.skills_list import skills_list_handler, SKILLS_LIST_TOOL_DEF


# ── helpers ─────────────────────────────────────────


def _make_skill_dir(parent: Path, name: str, description: str = "A test skill") -> Path:
    d = parent / name
    d.mkdir()
    md = d / "SKILL.md"
    md.write_text(
        f"---\nname: {name}\ndescription: {description}\n---\n\n"
        f"# {name}\n\nUse when: testing.\n"
    )
    return d


# ── tests ───────────────────────────────────────────


class TestSkillsList:
    @pytest.mark.asyncio
    async def test_empty_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            result = await skills_list_handler(
                skills_dir="unused",
                _skills_dir_override=tmp,
            )
            assert "No SKILL.md files" in result

    @pytest.mark.asyncio
    async def test_single_skill(self):
        with tempfile.TemporaryDirectory() as tmp:
            _make_skill_dir(Path(tmp), "test-skill", "A test skill")
            result = await skills_list_handler(
                skills_dir="unused",
                _skills_dir_override=tmp,
            )
            assert "test-skill" in result
            assert "A test skill" in result
            assert "Triggers" in result

    @pytest.mark.asyncio
    async def test_multiple_skills(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            _make_skill_dir(base, "skill-a", "First skill")
            _make_skill_dir(base, "skill-b", "Second skill")
            result = await skills_list_handler(
                skills_dir="unused",
                _skills_dir_override=tmp,
            )
            assert "skill-a" in result
            assert "skill-b" in result


class TestToolDefinition:
    def test_name(self):
        assert SKILLS_LIST_TOOL_DEF["name"] == "skills_list"

    def test_has_handler(self):
        assert callable(SKILLS_LIST_TOOL_DEF["handler"])

    def test_empty_input_schema(self):
        assert SKILLS_LIST_TOOL_DEF["input_schema"]["required"] == []
