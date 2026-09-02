"""Phase 5-2: SkillAutoCreator 测试.

10 tests:
- scan: empty, below threshold, exactly threshold, mixed patterns, single tool ignored
- generate: produces agentskills.io format frontmatter, LLM fallback template
- write: creates SKILL.md in correct directory
- edge: order independence, sort by frequency
"""

import os
import tempfile

import pytest

from src.shepherd.learning.skill_autocreator import (
    SkillAutoCreator,
    SkillCandidate,
    TrajectorySession,
    TrajectoryStore,
)


# ═══════════════════════════════════════════════════════
# In-memory trajectory store for testing
# ═══════════════════════════════════════════════════════

class InMemoryTrajectoryStore(TrajectoryStore):
    """Simple in-memory store for testing."""

    def __init__(self, sessions: list[TrajectorySession] | None = None):
        self._sessions = sessions or []

    async def get_recent(self, limit: int = 50) -> list[TrajectorySession]:
        return self._sessions[-limit:]

    async def record(self, session_id: str, tools_used: list[str], profile_id: str = ""):
        self._sessions.append(TrajectorySession(
            session_id=session_id,
            tools_used=tools_used,
            profile_id=profile_id,
        ))


# ═══════════════════════════════════════════════════════
# Helpers
# ═══════════════════════════════════════════════════════

def _session(sid: str, tools: list[str]) -> TrajectorySession:
    return TrajectorySession(session_id=sid, tools_used=tools, profile_id="agent-a")


# ═══════════════════════════════════════════════════════
# Scan tests
# ═══════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_scan_empty_store():
    """Empty trajectory store → no candidates."""
    store = InMemoryTrajectoryStore([])
    creator = SkillAutoCreator(store, output_dir="", pattern_threshold=3)
    candidates = await creator.scan()
    assert candidates == []


@pytest.mark.asyncio
async def test_scan_below_threshold():
    """Tool combination used only 2 times (threshold=3) → no candidate."""
    store = InMemoryTrajectoryStore([
        _session("s1", ["terminal", "read_file"]),
        _session("s2", ["terminal", "read_file"]),
    ])
    creator = SkillAutoCreator(store, output_dir="", pattern_threshold=3)
    candidates = await creator.scan()
    assert candidates == []


@pytest.mark.asyncio
async def test_scan_exactly_threshold():
    """Tool combination used exactly 3 times → detected."""
    store = InMemoryTrajectoryStore([
        _session("s1", ["terminal", "read_file"]),
        _session("s2", ["terminal", "read_file"]),
        _session("s3", ["terminal", "read_file"]),
    ])
    creator = SkillAutoCreator(store, output_dir="", pattern_threshold=3)
    candidates = await creator.scan()
    assert len(candidates) == 1
    assert candidates[0].session_count == 3
    assert set(candidates[0].tools) == {"terminal", "read_file"}


@pytest.mark.asyncio
async def test_scan_multiple_patterns():
    """Multiple independent patterns detected."""
    store = InMemoryTrajectoryStore([
        _session("s1", ["terminal", "read_file"]),
        _session("s2", ["terminal", "read_file"]),
        _session("s3", ["terminal", "read_file"]),
        _session("s4", ["web_extract", "write_file"]),
        _session("s5", ["web_extract", "write_file"]),
        _session("s6", ["web_extract", "write_file"]),
    ])
    creator = SkillAutoCreator(store, output_dir="", pattern_threshold=3)
    candidates = await creator.scan()
    assert len(candidates) == 2


@pytest.mark.asyncio
async def test_scan_single_tool_ignored():
    """Single-tool sessions are ignored (need at least 2 tools)."""
    store = InMemoryTrajectoryStore([
        _session("s1", ["terminal"]),
        _session("s2", ["terminal"]),
        _session("s3", ["terminal"]),
    ])
    creator = SkillAutoCreator(store, output_dir="", pattern_threshold=3)
    candidates = await creator.scan()
    assert candidates == []


@pytest.mark.asyncio
async def test_scan_order_independent():
    """Tool combination is order-independent: (A,B) == (B,A)."""
    store = InMemoryTrajectoryStore([
        _session("s1", ["terminal", "read_file"]),
        _session("s2", ["read_file", "terminal"]),
        _session("s3", ["terminal", "read_file"]),
    ])
    creator = SkillAutoCreator(store, output_dir="", pattern_threshold=3)
    candidates = await creator.scan()
    assert len(candidates) == 1
    assert candidates[0].session_count == 3


@pytest.mark.asyncio
async def test_scan_sort_most_frequent_first():
    """Candidates are sorted by frequency (most → least)."""
    store = InMemoryTrajectoryStore([
        _session("s1", ["a", "b"]),
        _session("s2", ["a", "b"]),
        _session("s3", ["a", "b"]),
        _session("s4", ["a", "b"]),
        _session("s5", ["x", "y"]),
        _session("s6", ["x", "y"]),
        _session("s7", ["x", "y"]),
    ])
    creator = SkillAutoCreator(store, output_dir="", pattern_threshold=3)
    candidates = await creator.scan()
    assert len(candidates) == 2
    assert candidates[0].session_count == 4  # (a,b)
    assert candidates[1].session_count == 3  # (x,y)


# ═══════════════════════════════════════════════════════
# Generate tests
# ═══════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_generate_skill_template_fallback():
    """Without LLM, generate_skill uses template fallback."""
    store = InMemoryTrajectoryStore([
        _session("s1", ["terminal", "read_file"]),
        _session("s2", ["terminal", "read_file"]),
        _session("s3", ["terminal", "read_file"]),
    ])
    creator = SkillAutoCreator(store, output_dir="", pattern_threshold=3)
    candidates = await creator.scan()
    assert len(candidates) == 1

    result = await creator.generate_skill(candidates[0])
    # Template fallback should produce valid frontmatter
    assert "name:" in result
    assert "description:" in result
    assert "source_type: generated" in result
    assert "# " in result
    assert "## 何时使用" in result


# ═══════════════════════════════════════════════════════
# Write tests
# ═══════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_write_skill_creates_correct_structure():
    """write_skill creates <name>/SKILL.md directory structure."""
    with tempfile.TemporaryDirectory() as tmpdir:
        creator = SkillAutoCreator(
            InMemoryTrajectoryStore([]),
            output_dir=tmpdir,
        )
        path = await creator.write_skill(
            "code-review",
            "---\nname: code-review\ndescription: test\n---\n# Test",
        )
        assert path.exists()
        assert path.name == "SKILL.md"
        assert path.parent.name == "code-review"
        content = path.read_text()
        assert "name: code-review" in content
