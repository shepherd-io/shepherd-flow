"""Phase 5: 学习闭环 — 单元测试.

Coverage:
- ConflictDetector + Resolver: 10 tests
- SkillAutoCreator: 10 tests
- CuratorReflector: 10 tests
- ContradictionDetector: 8 tests
"""

from __future__ import annotations

import asyncio
import os
import sqlite3
import tempfile
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from shepherd.memory_backend import ImprintBackend, MemoryRecord
from shepherd.learning.conflict_detector import (
    ConflictDetector, ConflictResolver, Conflict, Resolution,
)
from shepherd.learning.skill_autocreator import (
    SkillAutoCreator, SkillCandidate, TrajectorySession,
)
from shepherd.learning.curator_reflector import (
    CuratorReflector, ReflectionReport, SkillEvaluation, DuplicateGroup,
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
    """ImprintBackend with Phase 5 schema."""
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
