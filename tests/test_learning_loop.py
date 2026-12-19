"""学习闭环 — 单元测试.

Coverage:
- ConflictDetector + Resolver: 10 tests
- SkillAutoCreator: 10 tests
- CuratorReflector: 10 tests
- ContradictionDetector: 8 tests
"""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import tempfile
import time
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from shepherd.gateway import learning_task as lt
from shepherd.gateway import review_insight_inbox as ri
from shepherd.gateway import business_line_task as blt
from shepherd.flow.business_line import BusinessLineHit
from shepherd.learning import business_line_analyzer as AN
from shepherd.learning import curator_reflector as cr
from shepherd.memory_backend import ImprintBackend, MemoryRecord
from shepherd.learning.conflict_detector import (
    ConflictDetector, ConflictResolver, Conflict, Resolution,
)
from shepherd.learning.skill_autocreator import (
    SkillAutoCreator, SkillCandidate, TrajectorySession,
)
from shepherd.learning.curator_reflector import (
    CuratorReflector, ReflectionReport, SessionPattern, SkillEvaluation, DuplicateGroup,
)
from shepherd.learning.contradiction_detector import (
    ContradictionDetector, Contradiction,
)


# ═══════════════════════════════════════════════
# Shared Fixtures
# ═══════════════════════════════════════════════

@pytest.fixture
def tmp_db_path():
    """Create a temporary SQLite database with memories table."""
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)

    conn = sqlite3.connect(path)
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS memories (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            scope           TEXT NOT NULL,
            user_id         TEXT,
            agent_profile   TEXT NOT NULL,
            category        TEXT NOT NULL,
            predicate       TEXT NOT NULL,
            object          TEXT NOT NULL,
            confidence      REAL DEFAULT 0.5,
            source          TEXT NOT NULL,
            evidence_count  INTEGER DEFAULT 1,
            status          TEXT DEFAULT 'active',
            contradiction_flag INTEGER DEFAULT 0,
            superseded_by   INTEGER REFERENCES memories(id),
            last_accessed   TEXT,
            tier            TEXT DEFAULT 'short_term',
            decay_started_at TEXT,
            decay_stopped_at TEXT,
            confirmed_by_user INTEGER DEFAULT 0,
            confirmed_at    TEXT,
            is_shared       INTEGER DEFAULT 0,
            challenged      INTEGER DEFAULT 0,
            created_at      TEXT DEFAULT (datetime('now', 'localtime')),
            updated_at      TEXT DEFAULT (datetime('now', 'localtime'))
        );
        CREATE INDEX IF NOT EXISTS idx_memories_user
            ON memories(user_id, scope, status);
        CREATE INDEX IF NOT EXISTS idx_memories_predicate
            ON memories(predicate, object);
        CREATE INDEX IF NOT EXISTS idx_memories_profile
            ON memories(agent_profile);

        CREATE TABLE IF NOT EXISTS learning_events (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            event_type    TEXT NOT NULL,
            profile_id    TEXT,
            summary_json  TEXT,
            created_at    TEXT DEFAULT (datetime('now', 'localtime'))
        );
    """)
    conn.commit()
    conn.close()

    yield path

    if os.path.exists(path):
        os.unlink(path)


@pytest.fixture
def backend(tmp_db_path):
    """ImprintBackend with learning-loop schema."""
    be = ImprintBackend(tmp_db_path)
    return be


@pytest.fixture
def sample_record_factory(backend):
    """Async factory to create and store a memory record."""
    async def _make(**kwargs):
        defaults = dict(
            scope="user", user_id="ou_test", agent_profile="agent-a",
            category="fact", predicate="prefers_language", object="Python",
            confidence=0.9, source="stated",
        )
        defaults.update(kwargs)
        record = MemoryRecord(**defaults)
        rid = await backend.store(record)
        record.id = rid
        return record
    return _make


# ═══════════════════════════════════════════════════
# ConflictDetector + Resolver (10 tests)
# ═══════════════════════════════════════════════════

class TestConflictDetector:

    @pytest.mark.asyncio
    async def test_no_conflict_when_no_existing(self, backend):
        """1. No conflict when no existing records with same predicate."""
        detector = ConflictDetector(backend)
        new_records = [
            MemoryRecord(
                scope="user", user_id="ou_test", agent_profile="agent-a",
                category="fact", predicate="prefers_color", object="Blue",
                confidence=0.8, source="stated",
            )
        ]
        conflicts = await detector.detect(new_records, user_id="ou_test")
        assert len(conflicts) == 0

    @pytest.mark.asyncio
    async def test_no_conflict_when_same_object(self, backend, sample_record_factory):
        """2. No conflict when new record has same object as existing."""
        await sample_record_factory(predicate="prefers_language", object="Python")
        detector = ConflictDetector(backend)
        new_records = [
            MemoryRecord(
                scope="user", user_id="ou_test", agent_profile="agent-a",
                category="fact", predicate="prefers_language", object="Python",
                confidence=0.7, source="observed",
            )
        ]
        conflicts = await detector.detect(new_records, user_id="ou_test")
        assert len(conflicts) == 0

    @pytest.mark.asyncio
    async def test_detect_simple_conflict(self, backend, sample_record_factory):
        """3. Detect conflict when same predicate, different object."""
        old = await sample_record_factory(
            predicate="prefers_language", object="Python", confidence=0.9,
        )
        detector = ConflictDetector(backend)
        new_records = [
            MemoryRecord(
                scope="user", user_id="ou_test", agent_profile="agent-a",
                category="fact", predicate="prefers_language", object="Rust",
                confidence=0.7, source="stated",
            )
        ]
        conflicts = await detector.detect(new_records, user_id="ou_test")
        assert len(conflicts) == 1
        c = conflicts[0]
        assert c.predicate == "prefers_language"
        assert c.old.object == "Python"
        assert c.new.object == "Rust"

    @pytest.mark.asyncio
    async def test_ignores_archived_memories(self, backend, sample_record_factory):
        """4. Archived memories are not considered for conflict detection."""
        old = await sample_record_factory(
            predicate="prefers_language", object="Python", confidence=0.9,
        )
        await backend.archive(old.id)
        detector = ConflictDetector(backend)
        new_records = [
            MemoryRecord(
                scope="user", user_id="ou_test", agent_profile="agent-a",
                category="fact", predicate="prefers_language", object="Rust",
                confidence=0.7, source="stated",
            )
        ]
        conflicts = await detector.detect(new_records, user_id="ou_test")
        assert len(conflicts) == 0  # Archived → not considered

    @pytest.mark.asyncio
    async def test_detect_multiple_conflicts(self, backend, sample_record_factory):
        """5. Detects multiple conflicts across different predicates."""
        await sample_record_factory(
            predicate="prefers_language", object="Python", confidence=0.9,
        )
        await sample_record_factory(
            predicate="works_at", object="CompanyA", confidence=0.8,
        )
        detector = ConflictDetector(backend)
        new_records = [
            MemoryRecord(
                scope="user", user_id="ou_test", agent_profile="agent-a",
                category="fact", predicate="prefers_language", object="Rust",
                confidence=0.7, source="stated",
            ),
            MemoryRecord(
                scope="user", user_id="ou_test", agent_profile="agent-a",
                category="fact", predicate="works_at", object="CompanyB",
                confidence=0.6, source="stated",
            ),
        ]
        conflicts = await detector.detect(new_records, user_id="ou_test")
        assert len(conflicts) == 2

    @pytest.mark.asyncio
    async def test_confidence_gap_property(self, backend, sample_record_factory):
        """6. confidence_gap is computed correctly."""
        old = await sample_record_factory(
            predicate="prefers_language", object="Python", confidence=0.9,
        )
        detector = ConflictDetector(backend)
        new_records = [
            MemoryRecord(
                scope="user", user_id="ou_test", agent_profile="agent-a",
                category="fact", predicate="prefers_language", object="Rust",
                confidence=0.5, source="stated",
            )
        ]
        conflicts = await detector.detect(new_records, user_id="ou_test")
        assert len(conflicts) == 1
        assert conflicts[0].confidence_gap == pytest.approx(0.4)


class TestConflictResolver:

    @pytest.mark.asyncio
    async def test_high_confidence_margin_wins(self, backend, sample_record_factory):
        """7. Rule 1: confidence gap > 0.3 → higher confidence wins."""
        old = await sample_record_factory(
            predicate="prefers_language", object="Python", confidence=0.9,
        )
        new = MemoryRecord(
            scope="user", user_id="ou_test", agent_profile="agent-a",
            category="fact", predicate="prefers_language", object="Rust",
            confidence=0.5, source="stated",
        )
        c = Conflict(predicate="prefers_language", old=old, new=new)
        resolver = ConflictResolver(backend)
        resolution = resolver.resolve(c)
        assert resolution.action == "replace"
        assert resolution.winner is old  # Old has higher confidence
        assert resolution.reason.startswith("confidence_margin")

    @pytest.mark.asyncio
    async def test_new_source_reliable_wins(self, backend, sample_record_factory):
        """8. Rule 2: new source more reliable → new wins (when gap <= 0.3)."""
        old = await sample_record_factory(
            predicate="prefers_language", object="Python",
            confidence=0.7, source="deduced",
        )
        new = MemoryRecord(
            scope="user", user_id="ou_test", agent_profile="agent-a",
            category="fact", predicate="prefers_language", object="Rust",
            confidence=0.75, source="stated",  # stated > deduced
        )
        c = Conflict(predicate="prefers_language", old=old, new=new)
        resolver = ConflictResolver(backend)
        resolution = resolver.resolve(c)
        assert resolution.action == "replace"
        assert resolution.winner is new  # New has better source
        assert "source_reliability" in resolution.reason

    @pytest.mark.asyncio
    async def test_keep_old_with_insufficient_evidence(self, backend, sample_record_factory):
        """9. Rule 3: insufficient evidence → keep old, flag contradiction."""
        old = await sample_record_factory(
            predicate="prefers_language", object="Python",
            confidence=0.7, source="stated",
        )
        new = MemoryRecord(
            scope="user", user_id="ou_test", agent_profile="agent-a",
            category="fact", predicate="prefers_language", object="Rust",
            confidence=0.65, source="stated",  # Same source rank, small gap
        )
        c = Conflict(predicate="prefers_language", old=old, new=new)
        resolver = ConflictResolver(backend)
        resolution = resolver.resolve(c)
        assert resolution.action == "keep_old"
        assert resolution.flag_contradiction is True
        assert resolution.reason == "insufficient_evidence"

    @pytest.mark.asyncio
    async def test_resolution_apply_replace(self, backend, sample_record_factory):
        """10. Resolution.apply() archives loser and sets superseded_by."""
        old = await sample_record_factory(
            predicate="prefers_language", object="Python", confidence=0.9,
        )
        new_id = await backend.store(MemoryRecord(
            scope="user", user_id="ou_test", agent_profile="agent-a",
            category="fact", predicate="prefers_language", object="Rust",
            confidence=0.5, source="stated",
        ))
        c = Conflict(predicate="prefers_language", old=old, new=MemoryRecord(
            scope="user", user_id="ou_test", agent_profile="agent-a",
            category="fact", predicate="prefers_language", object="Rust",
            confidence=0.5, source="stated", id=new_id,
        ))
        resolver = ConflictResolver(backend)
        resolution = resolver.resolve(c)
        assert resolution.action == "replace"
        # Old has higher confidence (0.9 > 0.5), so old WINS, new is LOSER
        await resolution.apply(backend)

        # Verify new (loser) is archived
        all_records = await backend.export(user_id="ou_test")
        new_archived = [r for r in all_records if r.id == new_id]
        assert len(new_archived) == 0  # Loser archived, excluded from active export


# ═══════════════════════════════════════════════════
# SkillAutoCreator (10 tests)
# ═══════════════════════════════════════════════════

class MockTrajectoryDB:
    """Mock trajectory DB returning pre-configured sessions."""
    def __init__(self, sessions: list[TrajectorySession]):
        self.sessions = sessions

    async def get_recent(self, limit: int = 50) -> list[TrajectorySession]:
        return self.sessions[:limit]


class TestSkillAutoCreator:

    def make_session(self, session_id: str, tools: list[str], summary: str = "") -> TrajectorySession:
        return TrajectorySession(
            session_id=session_id,
            profile_id="agent-a",
            tools_used=tools,
            context_summary=summary,
        )

    @pytest.mark.asyncio
    async def test_no_candidates_below_threshold(self):
        """1. No candidates when tool combo appears < threshold times."""
        db = MockTrajectoryDB([
            self.make_session("s1", ["tool_a", "tool_b"]),
            self.make_session("s2", ["tool_c", "tool_d"]),
        ])
        creator = SkillAutoCreator(db, pattern_threshold=3)
        candidates = await creator.scan(limit=10)
        assert len(candidates) == 0

    @pytest.mark.asyncio
    async def test_candidate_when_threshold_met(self):
        """2. Candidate generated when tool combo appears >= threshold times."""
        db = MockTrajectoryDB([
            self.make_session("s1", ["tool_a", "tool_b"]),
            self.make_session("s2", ["tool_a", "tool_b"]),
            self.make_session("s3", ["tool_a", "tool_b"]),
        ])
        creator = SkillAutoCreator(db, pattern_threshold=3)
        candidates = await creator.scan(limit=10)
        assert len(candidates) == 1
        assert candidates[0].session_count == 3

    @pytest.mark.asyncio
    async def test_single_tool_ignored(self):
        """3. Single-tool sessions are not considered patterns."""
        db = MockTrajectoryDB([
            self.make_session("s1", ["terminal"]),
            self.make_session("s2", ["terminal"]),
            self.make_session("s3", ["terminal"]),
        ])
        creator = SkillAutoCreator(db, pattern_threshold=3)
        candidates = await creator.scan(limit=10)
        assert len(candidates) == 0  # Single tool → not a pattern

    @pytest.mark.asyncio
    async def test_tool_order_irrelevant(self):
        """4. Tool combination matching is order-independent."""
        db = MockTrajectoryDB([
            self.make_session("s1", ["tool_a", "tool_b", "tool_c"]),
            self.make_session("s2", ["tool_c", "tool_b", "tool_a"]),
            self.make_session("s3", ["tool_b", "tool_a", "tool_c"]),
        ])
        creator = SkillAutoCreator(db, pattern_threshold=3)
        candidates = await creator.scan(limit=10)
        assert len(candidates) == 1
        assert set(candidates[0].tools) == {"tool_a", "tool_b", "tool_c"}

    @pytest.mark.asyncio
    async def test_candidates_sorted_by_frequency(self):
        """5. Candidates sorted by session_count descending."""
        db = MockTrajectoryDB([
            self.make_session("s1", ["a", "b"]),
            self.make_session("s2", ["a", "b"]),
            self.make_session("s3", ["a", "b"]),
            self.make_session("s4", ["a", "b"]),
            self.make_session("s5", ["x", "y"]),
            self.make_session("s6", ["x", "y"]),
            self.make_session("s7", ["x", "y"]),
        ])
        creator = SkillAutoCreator(db, pattern_threshold=3)
        candidates = await creator.scan(limit=10)
        assert len(candidates) == 2
        assert candidates[0].session_count >= candidates[1].session_count
        assert candidates[0].session_count == 4

    @pytest.mark.asyncio
    async def test_template_generation_without_llm(self, tmp_path):
        """6. Template generation works without LLM."""
        db = MockTrajectoryDB([])
        creator = SkillAutoCreator(db, output_dir=str(tmp_path))
        candidate = SkillCandidate(
            name="test-workflow",
            tools=["tool_a", "tool_b"],
            session_count=3,
        )
        content = creator._generate_template(candidate)
        assert "---" in content
        assert "name: test-workflow" in content
        assert "generated" in content

    @pytest.mark.asyncio
    async def test_write_skill_creates_correct_structure(self, tmp_path):
        """7. write_skill creates <name>/SKILL.md."""
        db = MockTrajectoryDB([])
        creator = SkillAutoCreator(db, output_dir=str(tmp_path))
        path = await creator.write_skill("my-skill", "---\nname: my-skill\n---\n# Test")
        assert path.exists()
        assert path.name == "SKILL.md"
        assert path.parent.name == "my-skill"

    @pytest.mark.asyncio
    async def test_derive_skill_name(self):
        """8. Skill name derivation produces lowercase hyphenated names."""
        db = MockTrajectoryDB([])
        creator = SkillAutoCreator(db)
        name = creator._derive_skill_name(["Terminal", "web_extract"])
        assert name == "terminal-web-extract-workflow"
        assert name == name.lower()

    @pytest.mark.asyncio
    async def test_skill_frontmatter_agentskills_io_format(self, tmp_path):
        """9. Generated skill follows agentskills.io format (v2.5 alignment)."""
        db = MockTrajectoryDB([])
        creator = SkillAutoCreator(db, output_dir=str(tmp_path))
        candidate = SkillCandidate(
            name="code-review",
            tools=["terminal", "read_file"],
            session_count=3,
        )
        content = creator._generate_template(candidate)
        # Check required agentskills.io fields
        assert "name: code-review" in content
        assert "description:" in content
        assert "shepherd_category:" in content
        assert "source_type: generated" in content
        # Verify no deprecated fields (standalone, at line start)
        import re
        assert not re.search(r'^type:\s', content, re.MULTILINE)
        assert not re.search(r'^triggers:', content, re.MULTILINE)
        assert not re.search(r'^version:', content, re.MULTILINE)
        assert not re.search(r'^scope:', content, re.MULTILINE)

    @pytest.mark.asyncio
    async def test_limit_controls_scan_range(self):
        """10. limit parameter controls how many sessions are scanned."""
        sessions = [
            self.make_session(f"s{i}", ["a", "b"])
            for i in range(20)
        ]
        db = MockTrajectoryDB(sessions)
        creator = SkillAutoCreator(db, pattern_threshold=3)

        # With limit=5, only 5 sessions scanned (still >= threshold of 3)
        candidates = await creator.scan(limit=5)
        assert len(candidates) == 1
        assert candidates[0].session_count == 5  # Only 5 sessions within limit


# ═══════════════════════════════════════════════════
# CuratorReflector (10 tests)
# ═══════════════════════════════════════════════════

class TestCuratorReflector:

    @pytest.fixture
    def temp_skills_dir(self, tmp_path):
        """Create a temporary skills directory with sample skills."""
        skills = tmp_path / "skills"
        skills.mkdir()

        # Create a generated skill
        s1 = skills / "test-skill"
        s1.mkdir()
        (s1 / "SKILL.md").write_text("""---
name: test-skill
description: A test skill
metadata:
  shepherd_category: capability
  source_type: generated
---
# Test Skill
""")

        # Create an imported skill
        s2 = skills / "external-skill"
        s2.mkdir()
        (s2 / "SKILL.md").write_text("""---
name: external-skill
description: An imported skill
metadata:
  shepherd_category: knowledge
  source_type: imported
---
# External Skill
""")

        return str(skills)

    @pytest.mark.asyncio
    async def test_reflect_returns_report(self, backend, temp_skills_dir):
        """1. reflect() returns a complete ReflectionReport."""
        reflector = CuratorReflector(backend, temp_skills_dir, "agent-a")
        report = await reflector.reflect()
        assert isinstance(report, ReflectionReport)
        assert report.profile_id == "agent-a"
        assert report.period != ""

    @pytest.mark.asyncio
    async def test_evaluate_skills_counts_usage(self, backend, temp_skills_dir):
        """2. _evaluate_skills finds and evaluates all skills."""
        reflector = CuratorReflector(backend, temp_skills_dir, "agent-a")
        evals = await reflector._evaluate_skills()
        assert len(evals) == 2
        skill_names = {e.skill_name for e in evals}
        assert "test-skill" in skill_names
        assert "external-skill" in skill_names

    @pytest.mark.asyncio
    async def test_source_type_distribution(self, backend, temp_skills_dir):
        """3. source_type distribution is computed correctly."""
        reflector = CuratorReflector(backend, temp_skills_dir, "agent-a")
        evals = await reflector._evaluate_skills()
        dist = reflector._compute_source_distribution(evals)
        assert dist["generated"] == 1
        assert dist["imported"] == 1

    @pytest.mark.asyncio
    async def test_detect_duplicates(self, backend, tmp_path):
        """4. Duplicate detection finds similar-named skills."""
        skills = tmp_path / "skills2"
        skills.mkdir()

        for name in ["code-review", "code-review-v2", "lark-guide"]:
            sd = skills / name
            sd.mkdir()
            (sd / "SKILL.md").write_text(f"---\nname: {name}\n---\n# {name}")

        reflector = CuratorReflector(backend, str(skills), "agent-a")
        evals = [
            SkillEvaluation(skill_name="code-review"),
            SkillEvaluation(skill_name="code-review-v2"),
            SkillEvaluation(skill_name="lark-guide"),
        ]
        duplicates = await reflector._detect_duplicates(evals)
        assert len(duplicates) == 1  # code-review and code-review-v2 overlap
        assert "code-review" in duplicates[0].skills
        assert "code-review-v2" in duplicates[0].skills

    @pytest.mark.asyncio
    async def test_no_false_duplicates(self, backend, tmp_path):
        """5. Distinct skill names are not flagged as duplicates."""
        skills = tmp_path / "skills3"
        skills.mkdir()

        for name in ["terminal-helper", "web-extractor", "code-formatter"]:
            sd = skills / name
            sd.mkdir()
            (sd / "SKILL.md").write_text(f"---\nname: {name}\n---\n# {name}")

        reflector = CuratorReflector(backend, str(skills), "agent-a")
        evals = [
            SkillEvaluation(skill_name="terminal-helper"),
            SkillEvaluation(skill_name="web-extractor"),
            SkillEvaluation(skill_name="code-formatter"),
        ]
        duplicates = await reflector._detect_duplicates(evals)
        assert len(duplicates) == 0

    @pytest.mark.asyncio
    async def test_external_skills_activity(self, backend, temp_skills_dir):
        """6. External skills activity is tracked."""
        reflector = CuratorReflector(backend, temp_skills_dir, "agent-a")
        activity = await reflector._check_external_activity()
        assert len(activity) >= 1
        external = [a for a in activity if a["name"] == "external-skill"]
        assert len(external) == 1
        assert external[0]["source_type"] == "imported"

    @pytest.mark.asyncio
    async def test_count_contradictions(self, backend, sample_record_factory):
        """7. Contradiction count is accurate."""
        await sample_record_factory(
            predicate="test_trait", object="A", contradiction_flag=True,
        )
        await sample_record_factory(
            predicate="test_trait", object="B", contradiction_flag=True,
        )
        await sample_record_factory(
            predicate="clean_trait", object="C", contradiction_flag=False,
        )

        reflector = CuratorReflector(backend, "/nonexistent", "agent-a")
        count = await reflector._count_contradictions()
        assert count == 2

    @pytest.mark.asyncio
    async def test_mark_stale(self, backend, sample_record_factory):
        """8. Stale items are archived."""
        await sample_record_factory(
            predicate="old_trait", object="value",
            last_accessed="2020-01-01T00:00:00",
        )
        await sample_record_factory(
            predicate="recent_trait", object="value2",
        )

        reflector = CuratorReflector(backend, "/nonexistent", "agent-a")
        marked = await reflector._mark_stale()
        assert marked == 1  # Only the old one

    @pytest.mark.asyncio
    async def test_report_to_markdown(self, backend, temp_skills_dir):
        """9. Report renders to Markdown correctly."""
        reflector = CuratorReflector(backend, temp_skills_dir, "agent-a")
        report = await reflector.reflect()
        md = report.to_markdown()
        assert "## Curator 周报" in md
        assert "### 技能有效性" in md
        assert "### 记忆矛盾" in md

    @pytest.mark.asyncio
    async def test_generate_suggestions(self, backend, temp_skills_dir):
        """10. Suggestions are generated based on report findings."""
        reflector = CuratorReflector(backend, temp_skills_dir, "agent-a")
        report = await reflector.reflect()

        # Manually add conditions that trigger suggestions
        report.skill_evaluations = [
            SkillEvaluation(skill_name="idle-skill", recommendation="idle"),
        ]
        report.contradictions_detected = 3
        report.duplicate_groups = [DuplicateGroup(
            skills=["a", "b"], overlap_reason="test",
        )]

        suggestions = await reflector._generate_suggestions(report)
        assert len(suggestions) >= 3
        # Check for idle skill suggestion
        assert any("idle-skill" in s for s in suggestions)
        # Check for contradiction suggestion
        assert any("3" in s and "矛盾" in s for s in suggestions)
        # Check for duplicate suggestion
        assert any("重复" in s for s in suggestions)

    @pytest.mark.asyncio
    async def test_current_week(self):
        """11. _current_week returns valid ISO week string."""
        week = CuratorReflector._current_week()
        assert "-W" in week
        parts = week.split("-W")
        assert len(parts) == 2
        assert 1 <= int(parts[1]) <= 53


# ═══════════════════════════════════════════════════
# ContradictionDetector (8 tests)
# ═══════════════════════════════════════════════════

class TestContradictionDetector:

    @pytest.fixture
    async def populated_backend(self, backend):
        """Backend with cross-facet contradictions seeded."""
        await backend.store(MemoryRecord(
            scope="user", user_id="ou_test", agent_profile="engine-sheep",
            category="fact", predicate="user_tone", object="formal",
            confidence=0.8, source="observed",
        ))
        await backend.store(MemoryRecord(
            scope="user", user_id="ou_test", agent_profile="agent-b",
            category="fact", predicate="user_tone", object="casual",
            confidence=0.7, source="observed",
        ))
        await backend.store(MemoryRecord(
            scope="user", user_id="ou_test", agent_profile="engine-sheep",
            category="fact", predicate="prefers_language", object="Python",
            confidence=0.9, source="stated",
        ))
        await backend.store(MemoryRecord(
            scope="user", user_id="ou_test", agent_profile="agent-b",
            category="fact", predicate="prefers_language", object="Python",
            confidence=0.8, source="stated",
        ))
        return backend

    @pytest.mark.asyncio
    async def test_detect_cross_facet_contradiction(self, populated_backend):
        """1. Cross-facet contradiction detected."""
        detector = ContradictionDetector(populated_backend)
        contradictions = await detector.detect_cross_facet("ou_test")
        assert len(contradictions) >= 1

        # Find the user_tone contradiction
        tone_contradictions = [
            c for c in contradictions if c.trait_key == "user_tone"
        ]
        assert len(tone_contradictions) == 1
        c = tone_contradictions[0]
        assert c.value_a != c.value_b
        assert c.recommendation == "upgrade_to_shared"

    @pytest.mark.asyncio
    async def test_no_contradiction_when_same_value(self, populated_backend):
        """2. No contradiction when same trait has same value across profiles."""
        detector = ContradictionDetector(populated_backend)
        contradictions = await detector.detect_cross_facet("ou_test")

        # prefers_language = Python in both profiles → not a contradiction
        lang_contradictions = [
            c for c in contradictions if c.trait_key == "prefers_language"
        ]
        assert len(lang_contradictions) == 0

    @pytest.mark.asyncio
    async def test_empty_for_nonexistent_user(self, backend):
        """3. Returns empty list for nonexistent user."""
        detector = ContradictionDetector(backend)
        contradictions = await detector.detect_cross_facet("nonexistent_user")
        assert len(contradictions) == 0

    @pytest.mark.asyncio
    async def test_deduplication(self, populated_backend):
        """4. Duplicate contradictions are removed."""
        # Add another record that would create a duplicate
        await populated_backend.store(MemoryRecord(
            scope="user", user_id="ou_test", agent_profile="engine-sheep",
            category="fact", predicate="user_tone", object="formal",
            confidence=0.7, source="deduced",
        ))

        detector = ContradictionDetector(populated_backend)
        contradictions = await detector.detect_cross_facet("ou_test")
        tone_contradictions = [
            c for c in contradictions if c.trait_key == "user_tone"
        ]
        assert len(tone_contradictions) == 1  # Deduplicated

    @pytest.mark.asyncio
    async def test_trait_prefix_filter(self, populated_backend):
        """5. trait_prefix filters which traits are checked."""
        detector = ContradictionDetector(populated_backend)
        contradictions = await detector.detect_cross_facet(
            "ou_test", trait_prefix="user_"
        )
        # Only user_tone should be checked
        trait_keys = {c.trait_key for c in contradictions}
        assert "user_tone" in trait_keys
        assert "prefers_language" not in trait_keys

    @pytest.mark.asyncio
    async def test_detect_same_facet_contradiction(self, backend):
        """6. Same-facet contradiction detected."""
        # Store two conflicting values under same profile
        await backend.store(MemoryRecord(
            scope="user", user_id="ou_test", agent_profile="engine-sheep",
            category="fact", predicate="skill_level", object="beginner",
            confidence=0.8, source="stated",
        ))
        await backend.store(MemoryRecord(
            scope="user", user_id="ou_test", agent_profile="engine-sheep",
            category="fact", predicate="skill_level", object="expert",
            confidence=0.7, source="observed",
        ))

        detector = ContradictionDetector(backend)
        contradictions = await detector.detect_same_facet(
            "ou_test", "engine-sheep",
        )
        assert len(contradictions) == 1
        c = contradictions[0]
        assert c.trait_key == "skill_level"
        assert c.recommendation == "flag_contradiction"

    @pytest.mark.asyncio
    async def test_no_same_facet_contradiction_when_consistent(self, backend):
        """7. No same-facet contradiction when values are consistent."""
        await backend.store(MemoryRecord(
            scope="user", user_id="ou_test", agent_profile="engine-sheep",
            category="fact", predicate="skill_level", object="expert",
            confidence=0.8, source="stated",
        ))
        await backend.store(MemoryRecord(
            scope="user", user_id="ou_test", agent_profile="engine-sheep",
            category="fact", predicate="skill_level", object="expert",
            confidence=0.9, source="observed",
        ))

        detector = ContradictionDetector(backend)
        contradictions = await detector.detect_same_facet(
            "ou_test", "engine-sheep",
        )
        assert len(contradictions) == 0  # Same value, no contradiction

    @pytest.mark.asyncio
    async def test_contradiction_key_uniqueness(self):
        """8. Contradiction.key is unique for identical parameter sets."""
        c1 = Contradiction(
            trait_key="trait",
            profile_a="a", value_a="1",
            profile_b="b", value_b="2",
        )
        c2 = Contradiction(
            trait_key="trait",
            profile_a="a", value_a="1",
            profile_b="b", value_b="2",
        )
        c3 = Contradiction(
            trait_key="trait",
            profile_a="b", value_a="2",  # Flipped order
            profile_b="a", value_b="1",
        )
        assert c1.key == c2.key  # Same
        assert c1.key == c3.key  # Order-independent


# ═══════════════════════════════════════════════════
# 复盘结果留痕 · Review outcome trace
# ═══════════════════════════════════════════════════
# 判据（docs/design/scheduling.md §1.3 一致性检查第 2 条）：
# **每次执行都落一次可查的留痕（成功 / 失败 / 跳过 / 被取消都算），
# 且至少有一处人类可读**。
#
# 在此之前 tick 只记 ``{"interval_hours": 6}`` —— 既没扫了几条会话、有没有见解、
# 为什么没发，于是「**正常静默**（没见解）」与「**故障**（有见解但没送出去）」
# 在外部完全无法区分：两者都表现为「什么都没发」。
#
# 三态各一次：``skipped``（跳过原因）/ ``no-insight``（无见解）/ ``insight``
# （有见解 N 条且已回注），外加 ``not-delivered``（有见解但没送出去 —— 故障态）。

INTERVAL_HOURS = lt.LEARNING_INTERVAL_HOURS
NEW_SESSION_THRESHOLD = lt.NEW_SESSION_THRESHOLD


def _fmt(dt) -> str:
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def _make_runtime_db(path: str) -> str:
    """最小 runtime.db：sessions / messages / cron_run_log（与生产同路径）。

    ⚠️ 那一行 ``cron_run_log.sys-curator`` 是**旧 cron 回路的遗迹**（生产里它停在
    2026-09-27）—— 新回路的会话窗口取**持久化复盘时钟**（``learning_events``，
    见 ``_seed_due_clock``），这一行刻意留着当反证：窗口若还从它取就会数错。
    """
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE sessions (
            id            TEXT PRIMARY KEY,
            profile_id    TEXT,
            created_at    TEXT,
            message_count INTEGER DEFAULT 0
        );
        CREATE TABLE messages (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id  TEXT,
            role        TEXT,
            content     TEXT,
            turn_number INTEGER,
            created_at  TEXT DEFAULT (datetime('now', 'localtime'))
        );
        CREATE TABLE cron_run_log (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            job_id       TEXT,
            status       TEXT,
            started_at   TEXT,
            completed_at TEXT
        );
        """
    )
    past = _fmt(datetime.now() - timedelta(days=7))  # 旧 cron 回路的遗迹（非窗口起点）
    conn.execute(
        "INSERT INTO cron_run_log(job_id, status, started_at, completed_at)"
        " VALUES ('sys-curator', 'ok', ?, ?)",
        (past, past),
    )
    conn.commit()
    conn.close()
    return path


def _add_sessions(path: str, count: int, *, prefix: str = "s",
                  profile_id: str = "agent-a") -> None:
    conn = sqlite3.connect(path)
    for i in range(count):
        conn.execute(
            "INSERT INTO sessions(id, profile_id, created_at) VALUES (?, ?, ?)",
            (f"{prefix}-{i}", profile_id, _fmt(datetime.now())),
        )
    conn.commit()
    conn.close()


def _seed_due_clock(path: str, profile_id: str = "agent-a") -> None:
    """写一条「上一轮复盘」的时钟记录：距上次已过一个周期 ⇒ 不命中节流。"""
    conn = sqlite3.connect(path)
    conn.execute(
        """CREATE TABLE IF NOT EXISTS learning_events (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            event_type    TEXT NOT NULL,
            profile_id    TEXT,
            summary_json  TEXT,
            created_at    TEXT DEFAULT (datetime('now', 'localtime'))
        )"""
    )
    conn.execute(
        "INSERT INTO learning_events(event_type, profile_id, summary_json, created_at)"
        " VALUES (?, ?, '', ?)",
        (
            lt.REVIEW_CLOCK_EVENT,
            profile_id,
            _fmt(datetime.now() - timedelta(hours=INTERVAL_HOURS, minutes=1)),
        ),
    )
    conn.commit()
    conn.close()


def _tick_rows(path: str, profile_id: str = "agent-a") -> list:
    """复盘时钟事件行（含被回填的结果）—— 「可查的留痕」那一半。"""
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            "SELECT id, summary_json FROM learning_events"
            " WHERE event_type = ? AND profile_id = ? ORDER BY id",
            (lt.REVIEW_CLOCK_EVENT, profile_id),
        ).fetchall()
    finally:
        conn.close()
    out = []
    for row in rows:
        try:
            detail = json.loads(row["summary_json"] or "{}")
        except Exception:
            detail = {}
        out.append({"id": row["id"], "detail": detail})
    return out


def _stats_only_report() -> ReflectionReport:
    """只有统计行 ⇒ 无实质产出（旧的「定时噪音」形态）。

    ⚠️ 技能评估也要为空：``skill_evaluations`` 非空会计入**见解**那一类
    （🛠️ 技能 N 正常）⇒ 那就不再是「无见解」了。
    """
    return ReflectionReport(
        profile_id="agent-a",
        session_patterns=SessionPattern(total_sessions=3, avg_turns=2.0),
        skill_evaluations=[],
        contradictions_detected=0,
        stale_items=0,
        suggestions=[],
    )


def _insight_report() -> ReflectionReport:
    return ReflectionReport(
        profile_id="agent-a",
        session_patterns=SessionPattern(total_sessions=3, avg_turns=2.0),
        skill_evaluations=[SkillEvaluation(skill_name="skill-a", recommendation="keep")],
        contradictions_detected=2,
        stale_items=1,
        suggestions=["归档闲置技能"],
    )


@pytest.fixture
def review_env(tmp_path, monkeypatch):
    """独立 runtime.db + 独立收件箱 + 清空进程内时钟（绝不碰生产数据）。"""
    runtime = _make_runtime_db(str(tmp_path / "runtime.db"))
    monkeypatch.setattr(lt, "RUNTIME_DB_PATH", runtime)
    monkeypatch.setenv(ri.ENV_DB_PATH, str(tmp_path / "inbox.db"))
    lt._LAST_TICK_IN_PROCESS.clear()
    yield runtime
    lt._LAST_TICK_IN_PROCESS.clear()


@pytest.fixture
def spy_curator(monkeypatch):
    """桩复盘器：记录是否真的跑了 + 可换报告。"""
    calls = {"constructed": 0, "reflected": 0}
    holder = {"report": ReflectionReport(profile_id="agent-a")}

    class _SpyCurator:
        def __init__(self, **kwargs):
            calls["constructed"] += 1

        async def reflect(self, **kwargs):
            calls["reflected"] += 1
            return holder["report"]

    monkeypatch.setattr(cr, "CuratorReflector", _SpyCurator)
    return {"calls": calls, "report": holder}


async def _drive_one_cycle(adapter, *, skills_dir, timeout: float = 1.0,
                           profile_id: str = "agent-a") -> None:
    """跑到点、跑完一轮、取消循环。"""
    task = asyncio.create_task(
        lt.run_learning_loop(
            adapter=adapter,
            chat_id="oc_fake_chat",
            backend=MagicMock(spec=[]),  # 无 get_recent ⇒ SkillAutoCreator 跳过
            skills_dir=skills_dir,
            profile_id=profile_id,
            interval_hours=INTERVAL_HOURS,
        )
    )
    await asyncio.sleep(timeout)
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass


def _trace_lines(out: str) -> list:
    return [ln for ln in out.splitlines() if "复盘留痕" in ln]


class TestReviewOutcomeTrace:
    """三态（+ 失败态）各留一次痕：可查的那半（DB 行）+ 可读的那半（一行字）。"""

    @pytest.mark.asyncio
    async def test_skipped_no_sessions_records_the_reason(
        self, review_env, spy_curator, tmp_path, capsys
    ):
        """态一：无新会话 ⇒ 跳过，且**原因**落在留痕里。"""
        _seed_due_clock(review_env)
        adapter = MagicMock()
        adapter.send_message = AsyncMock()

        await _drive_one_cycle(adapter, skills_dir=str(tmp_path))

        assert spy_curator["calls"]["reflected"] == 0       # 没跑
        assert adapter.send_message.await_count == 0        # 也没发

        lines = _trace_lines(capsys.readouterr().out)
        assert len(lines) == 1, lines
        assert "outcome=skipped" in lines[0]
        assert f"reason={lt.TRIGGER_NO_SESSIONS}" in lines[0]

        row = _tick_rows(review_env)[-1]["detail"]
        assert row["outcome"] == lt.OUTCOME_SKIPPED
        assert row["reason"] == lt.TRIGGER_NO_SESSIONS
        assert row["interval_hours"] == INTERVAL_HOURS

    @pytest.mark.asyncio
    async def test_skipped_below_threshold_reuses_the_existing_verdict(
        self, review_env, spy_curator, tmp_path, capsys
    ):
        """跳过原因**复用** decide_review 的取值 —— 不另立一套判据。"""
        _seed_due_clock(review_env)
        _add_sessions(review_env, NEW_SESSION_THRESHOLD - 1, prefix="thin")
        adapter = MagicMock()
        adapter.send_message = AsyncMock()

        await _drive_one_cycle(adapter, skills_dir=str(tmp_path))

        line = _trace_lines(capsys.readouterr().out)[0]
        assert f"reason={lt.TRIGGER_BELOW_THRESHOLD}" in line, line
        row = _tick_rows(review_env)[-1]["detail"]
        assert row["reason"] == lt.TRIGGER_BELOW_THRESHOLD
        assert row["new_sessions"] == NEW_SESSION_THRESHOLD - 1
        assert row["threshold"] == NEW_SESSION_THRESHOLD

    @pytest.mark.asyncio
    async def test_no_insight_state_is_not_confused_with_a_failure(
        self, review_env, spy_curator, tmp_path, capsys
    ):
        """态二：跑了但无实质产出 ⇒ no-insight（按设计沉默，不是故障）。"""
        _seed_due_clock(review_env)
        _add_sessions(review_env, NEW_SESSION_THRESHOLD, prefix="stats")
        spy_curator["report"]["report"] = _stats_only_report()
        adapter = MagicMock()
        adapter.send_message = AsyncMock()

        await _drive_one_cycle(adapter, skills_dir=str(tmp_path))

        assert spy_curator["calls"]["reflected"] == 1       # 真跑了
        assert adapter.send_message.await_count == 0        # 但没发（设计如此）

        line = _trace_lines(capsys.readouterr().out)[0]
        assert "outcome=no-insight" in line, line
        assert lt.OUTCOME_NOT_DELIVERED not in line

        detail = _tick_rows(review_env)[-1]["detail"]
        assert detail["outcome"] == lt.OUTCOME_NO_INSIGHT
        assert detail["insights"] == 0
        assert detail["new_sessions"] == NEW_SESSION_THRESHOLD

    @pytest.mark.asyncio
    async def test_insight_state_records_count_and_inbox_row(
        self, review_env, spy_curator, tmp_path, capsys
    ):
        """态三：有见解 N 条 ⇒ 送出、结论入收件箱，条数与行号都留在痕里。"""
        _seed_due_clock(review_env)
        _add_sessions(review_env, NEW_SESSION_THRESHOLD, prefix="insight")
        spy_curator["report"]["report"] = _insight_report()
        adapter = MagicMock()
        adapter.send_message = AsyncMock()

        await _drive_one_cycle(adapter, skills_dir=str(tmp_path))

        assert adapter.send_message.await_count == 1        # 发出去了

        line = _trace_lines(capsys.readouterr().out)[0]
        assert "outcome=insight" in line, line
        # 见解四条：技能 / 矛盾 / 过时 / 建议（统计行不算见解）
        assert "insights=4" in line, line
        assert "queued=" in line and "queued=(无)" not in line

        detail = _tick_rows(review_env)[-1]["detail"]
        assert detail["outcome"] == lt.OUTCOME_INSIGHT
        assert detail["insights"] == 4
        assert detail["conclusions"] == 3                   # 矛盾 / 过时 / 建议
        queued_id = detail["queued_id"]
        assert isinstance(queued_id, int) and queued_id > 0

        # 「已回注」的物证：收件箱那一行可查，且仍在待回注状态
        inbox = ri.lookup(queued_id)
        assert inbox is not None and inbox["profile_id"] == "agent-a"
        assert inbox["item_count"] == 3 and inbox["consumed_at"] is None
        assert {it["kind"] for it in inbox["items"]} == {
            "contradiction", "stale", "suggestion"
        }

    @pytest.mark.asyncio
    async def test_not_delivered_state_is_the_one_that_looked_silent(
        self, review_env, spy_curator, tmp_path, capsys
    ):
        """有见解但没送出去 ⇒ not-delivered —— 与「无见解」**分得开**。"""
        _seed_due_clock(review_env)
        _add_sessions(review_env, NEW_SESSION_THRESHOLD, prefix="broken")
        spy_curator["report"]["report"] = _insight_report()
        adapter = MagicMock()
        adapter.send_message = AsyncMock(side_effect=RuntimeError("飞书拒收"))

        await _drive_one_cycle(adapter, skills_dir=str(tmp_path))

        line = _trace_lines(capsys.readouterr().out)[0]
        assert "outcome=not-delivered" in line, line
        assert "飞书拒收" in line, line
        # 这就是「故障」与「正常静默」必须能分开的原因
        assert "outcome=no-insight" not in line

        detail = _tick_rows(review_env)[-1]["detail"]
        assert detail["outcome"] == lt.OUTCOME_NOT_DELIVERED
        assert detail["insights"] == 4

    @pytest.mark.asyncio
    async def test_each_round_leaves_exactly_one_row(
        self, review_env, spy_curator, tmp_path
    ):
        """一轮复盘 = 一行留痕：结果是**回填**进那一行，不是再写一行。"""
        _seed_due_clock(review_env)
        adapter = MagicMock()
        adapter.send_message = AsyncMock()

        await _drive_one_cycle(adapter, skills_dir=str(tmp_path))

        rows = _tick_rows(review_env)
        assert len(rows) == 2, [r["detail"] for r in rows]   # 1 = 预置时钟 + 1 = 本轮
        assert rows[-1]["detail"]["outcome"] == lt.OUTCOME_SKIPPED

    def test_outcome_vocabulary_is_complete(self):
        """三态 + 失败态，取值互不相同（查询 / 分流的前提）。"""
        assert set(lt.REVIEW_OUTCOMES) == {
            "skipped", "no-insight", "insight", "not-delivered",
        }
        assert len(set(lt.REVIEW_OUTCOMES)) == 4

    def test_trace_survives_an_unwritable_clock_db(self, monkeypatch, capsys):
        """库不可写时**可见的那一行仍然要打**（只在 DB 里留痕 = 没留痕）。"""
        monkeypatch.setattr(lt, "RUNTIME_DB_PATH", "/nonexistent-dir/runtime.db")
        lt._LAST_TICK_IN_PROCESS.clear()
        row_id = lt.record_review_tick("agent-a", detail={"interval_hours": INTERVAL_HOURS})
        assert row_id is None

        line = lt.trace_review_outcome(
            "agent-a", outcome=lt.OUTCOME_SKIPPED, row_id=row_id,
            reason=lt.TRIGGER_NO_SESSIONS, new_sessions=0,
        )
        assert "outcome=skipped" in line and "复盘留痕" in line
        assert "复盘留痕" in capsys.readouterr().out


# ═══════════════════════════════════════════════
# Step 2.5 · 业务线分析接进复盘 tick（批次 4）
# ═══════════════════════════════════════════════
# 接入点 = `run_learning_loop` 的一步（CuratorReflector 之后、发消息之前）：
#   · 门控：`analyzer_should_run` —— 默认只对牧羊人生效；
#   · 判据：**自上次分析以来的事件条数**（不是会话数），水位线是它自己的；
#   · 旁路：失败只留痕，绝不阴影响复盘主链路。

BL_AGENT = AN.ANALYZER_AGENT_DEFAULT


def _bl_ts() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z")


def _bl_row(**kw) -> dict:
    row = BusinessLineHit().to_dict()
    row.update(kw)
    return row


def _bl_alias_corpus() -> list:
    """三对「反问 → 用户确认」⇒ 稳定产出一条补别名建议。"""
    rows = []
    for _ in range(3):
        rows.append(_bl_row(
            ts=_bl_ts(), profile="p", chat_id="c1", msg="日常维护", host="linux",
            candidates=[], decision="asked", chosen="", rule_version="v1",
        ))
        rows.append(_bl_row(
            ts=_bl_ts(), profile="p", chat_id="c1", msg="ops-check", host="linux",
            candidates=[{"line": "ops-check", "matched_by": "ops-check",
                         "span": [0, 2], "confidence": "high"}],
            decision="selected", chosen="ops-check", rule_version="v1",
        ))
    return rows


def _write_bl_events(path, rows: list) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        for row in rows:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")


@pytest.fixture
def business_line_env(review_env, tmp_path, monkeypatch):
    """Step 2.5 的隔离：独立 SHEPHERD_HOME（只有内置默认配置）+ 独立事件语料。

    runtime.db 与收件箱**沿用** ``review_env``（复盘与分析共用同一运行库 —— 生产同构），
    所以这里只换配置根与语料路径。
    """
    monkeypatch.setenv("SHEPHERD_HOME", str(tmp_path / "bl-home"))
    monkeypatch.setenv("SHEPHERD_RUNTIME_DB_PATH", review_env)
    events = tmp_path / "bl-events.jsonl"
    monkeypatch.setenv("SHEPHERD_BUSINESS_LINE_EVENTS", str(events))
    return {"events": events, "home": tmp_path / "bl-home"}


def _bl_lines(out: str) -> list:
    return [ln for ln in out.splitlines() if "业务线留痕" in ln]


class TestBusinessLineStep:
    """门控 / 旁路 / 留痕捎带 —— 三件事都在**复盘 tick 的真实路径**上验。"""

    @pytest.mark.asyncio
    async def test_not_designated_profile_does_not_touch_the_corpus(
        self, review_env, business_line_env, spy_curator, tmp_path, capsys
    ):
        """门控：profile 不是指定者 ⇒ 不读语料、不写收件箱、不打留痕、不占行。"""
        _seed_due_clock(review_env)
        _add_sessions(review_env, NEW_SESSION_THRESHOLD, prefix="bl")
        _write_bl_events(business_line_env["events"], _bl_alias_corpus())
        adapter = MagicMock()
        adapter.send_message = AsyncMock()

        await _drive_one_cycle(adapter, skills_dir=str(tmp_path))   # profile = agent-a

        assert spy_curator["calls"]["reflected"] == 1               # 复盘主链路照常
        assert _bl_lines(capsys.readouterr().out) == []
        assert ri.pending_count("agent-a") == 0
        assert blt.analysis_watermark_at("agent-a") is None
        assert "business_line_outcome" not in _tick_rows(review_env)[-1]["detail"]

    @pytest.mark.asyncio
    async def test_designated_profile_analyzes_without_touching_the_review(
        self, review_env, business_line_env, spy_curator, tmp_path, capsys
    ):
        """指定者（牧羊人）⇒ 分析真跑、建议入收件箱、复盘那一侧逐字不变。"""
        _seed_due_clock(review_env, BL_AGENT)
        _add_sessions(review_env, NEW_SESSION_THRESHOLD, prefix="bl",
                      profile_id=BL_AGENT)
        _write_bl_events(business_line_env["events"], _bl_alias_corpus())
        adapter = MagicMock()
        adapter.send_message = AsyncMock()

        await _drive_one_cycle(adapter, skills_dir=str(tmp_path), profile_id=BL_AGENT)

        out = capsys.readouterr().out
        bl = _bl_lines(out)
        assert len(bl) == 1 and "outcome=ran" in bl[0], out
        assert spy_curator["calls"]["reflected"] == 1               # 复盘照样跑
        assert ri.pending_count(BL_AGENT) == 1                      # 建议已入收件箱

        detail = _tick_rows(review_env, BL_AGENT)[-1]["detail"]
        assert detail["outcome"] == lt.OUTCOME_NO_INSIGHT           # 复盘那边无见解
        assert detail["business_line_outcome"] == blt.OUTCOME_RAN   # 分析那边的结果捎带
        assert detail["business_line_suggestions"] >= 1

    @pytest.mark.asyncio
    async def test_analysis_failure_never_breaks_the_review_loop(
        self, review_env, business_line_env, spy_curator, tmp_path, capsys, monkeypatch
    ):
        """旁路：分析抛异常 ⇒ 复盘主链路**照常走完**，且 failed 与静默分得开。"""
        def boom(*_a, **_kw):
            raise RuntimeError("语料炸了")

        monkeypatch.setattr(AN, "analyze", boom)
        _seed_due_clock(review_env, BL_AGENT)
        _add_sessions(review_env, NEW_SESSION_THRESHOLD, prefix="bl",
                      profile_id=BL_AGENT)
        _write_bl_events(business_line_env["events"], _bl_alias_corpus())
        adapter = MagicMock()
        adapter.send_message = AsyncMock()

        await _drive_one_cycle(adapter, skills_dir=str(tmp_path), profile_id=BL_AGENT)

        out = capsys.readouterr().out
        bl = _bl_lines(out)
        assert len(bl) == 1 and "outcome=failed" in bl[0], out
        assert "语料炸了" in bl[0]
        assert "outcome=no-finding" not in bl[0]        # 故障 ≠ 静默
        # 复盘主链路照常：复盘留痕在、复盘器跑了、tick 行结果照写
        assert "复盘留痕" in out
        assert spy_curator["calls"]["reflected"] == 1
        detail = _tick_rows(review_env, BL_AGENT)[-1]["detail"]
        assert detail["outcome"] == lt.OUTCOME_NO_INSIGHT
        assert detail["business_line_outcome"] == blt.OUTCOME_FAILED
        # 失败不推水位线 ⇒ 这批事件留给后面的轮次
        assert blt.analysis_watermark_at(BL_AGENT) is None
