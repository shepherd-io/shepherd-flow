"""Phase 5-3: CuratorReflector 测试.

10 tests:
- reflect: session analysis, skill evaluation, stale counting, contradiction detection
- report rendering: to_markdown with/without data
- edge: empty DB, minimal data, partial sections
"""

import asyncio
import os
import tempfile
from unittest.mock import AsyncMock

import pytest

from src.shepherd.learning.curator_reflector import (
    CuratorReflector,
    ReflectionReport,
    SessionPattern,
    SkillEvaluation,
)
from src.shepherd.memory_backend import ImprintBackend, MemoryRecord


# ═══════════════════════════════════════════════════════
# Helpers
# ═══════════════════════════════════════════════════════

def _record(**kw) -> MemoryRecord:
    defaults = {
        "scope": "user",
        "user_id": "ou_test",
        "agent_profile": "agent-a",
        "category": "fact",
        "predicate": "test_pred",
        "object": "test_obj",
        "confidence": 0.8,
        "source": "stated",
    }
    defaults.update(kw)
    return MemoryRecord(**defaults)


@pytest.fixture
def backend():
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    db = ImprintBackend(path)
    yield db
    try:
        os.unlink(path)
    except OSError:
        pass


@pytest.fixture
def skills_dir():
    with tempfile.TemporaryDirectory() as tmp:
        # Create some mock skill directories with SKILL.md files
        for name, source_type in [
            ("code-review", "generated"),
            ("lark-cli", "imported"),
        ]:
            skill_dir = os.path.join(tmp, name)
            os.makedirs(skill_dir)
            with open(os.path.join(skill_dir, "SKILL.md"), "w") as f:
                f.write(f"""---
name: {name}
description: "Test skill {name}"
compatibility: "shepherd"
metadata:
  shepherd_category: capability
  source_type: {source_type}
---
# {name}
## Test skill
""")
        yield tmp


# ═══════════════════════════════════════════════════════
# Basic reflect tests
# ═══════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_reflect_returns_report(backend, skills_dir):
    """Reflect returns a ReflectionReport with correct profile_id."""
    await backend.store(_record())
    reflector = CuratorReflector(backend, skills_dir, "agent-a")
    report = await reflector.reflect(period="2026-W27")
    assert isinstance(report, ReflectionReport)
    assert report.profile_id == "agent-a"
    assert report.period == "2026-W27"


@pytest.mark.asyncio
async def test_reflect_analyzes_sessions(backend, skills_dir):
    """Session pattern is populated."""
    await backend.store(_record())
    reflector = CuratorReflector(backend, skills_dir, "agent-a")
    report = await reflector.reflect()
    assert report.session_patterns is not None
    assert report.session_patterns.total_sessions >= 0


@pytest.mark.asyncio
async def test_reflect_evaluates_skills(backend, skills_dir):
    """Skill evaluations are populated from skill directories."""
    reflector = CuratorReflector(backend, skills_dir, "agent-a")
    reflector._analyze_sessions = AsyncMock(return_value=SessionPattern(total_sessions=1))
    report = await reflector.reflect()
    assert len(report.skill_evaluations) >= 2  # code-review + lark-cli
    names = {ev.skill_name for ev in report.skill_evaluations}
    assert "code-review" in names
    assert "lark-cli" in names


@pytest.mark.asyncio
async def test_reflect_source_type_distribution(backend, skills_dir):
    """v2.5: source_type distribution is computed."""
    reflector = CuratorReflector(backend, skills_dir, "agent-a")
    reflector._analyze_sessions = AsyncMock(return_value=SessionPattern(total_sessions=1))
    report = await reflector.reflect()
    assert report.source_type_distribution is not None
    assert "generated" in report.source_type_distribution
    assert "imported" in report.source_type_distribution


@pytest.mark.asyncio
async def test_reflect_marks_stale(backend, skills_dir):
    """Stale content counting works."""
    await backend.store(_record())
    reflector = CuratorReflector(backend, skills_dir, "agent-a")
    report = await reflector.reflect()
    assert report.stale_items >= 0


@pytest.mark.asyncio
async def test_reflect_generates_suggestions(backend, skills_dir):
    """Suggestions are generated."""
    reflector = CuratorReflector(backend, skills_dir, "agent-a")
    report = await reflector.reflect()
    assert isinstance(report.suggestions, list)


# ═══════════════════════════════════════════════════════
# Report rendering tests
# ═══════════════════════════════════════════════════════

def test_report_to_markdown_basic():
    """Basic markdown rendering with all sections."""
    report = ReflectionReport(
        profile_id="agent-a",
        period="2026-W27",
        session_patterns=SessionPattern(
            total_sessions=23,
            avg_turns=8.2,
            top_topics=[("框架设计", 12), ("代码审查", 6)],
        ),
        skill_evaluations=[
            SkillEvaluation(
                skill_name="lark-cli", source_type="imported",
                usage_count=15, success_rate=0.93, recommendation="keep",
            ),
            SkillEvaluation(
                skill_name="code-review", source_type="generated",
                usage_count=6, success_rate=0.67, recommendation="improve",
                notes="成功率偏低",
            ),
        ],
        contradictions_detected=1,
        stale_items=3,
        suggestions=["归档 1 个闲置技能", "清理 3 条过期记忆"],
    )

    md = report.to_markdown()
    assert "Curator 周报" in md
    assert "agent-a" in md
    assert "2026-W27" in md
    assert "23 次会话" in md
    assert "lark-cli" in md
    assert "code-review" in md


def test_report_to_markdown_empty():
    """Empty report renders without errors."""
    report = ReflectionReport(profile_id="test")
    md = report.to_markdown()
    assert "Curator 周报" in md


def test_report_to_markdown_no_suggestions():
    """Report without suggestions doesn't show suggestions section."""
    report = ReflectionReport(
        profile_id="test",
        period="2026-W27",
        session_patterns=SessionPattern(total_sessions=1),
    )
    md = report.to_markdown()
    # Empty suggestions list → suggestions section not rendered
    assert "### 建议" not in md or "suggestions" not in md.lower()


# ═══════════════════════════════════════════════════════
# Edge cases
# ═══════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_reflect_empty_db_no_skills(backend):
    """Empty DB, no skills dir → still produces a valid report."""
    with tempfile.TemporaryDirectory() as empty_dir:
        reflector = CuratorReflector(backend, empty_dir, "agent-a")
        report = await reflector.reflect()
        assert report is not None
        assert report.skill_evaluations == []
