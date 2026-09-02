"""Tests for the skill discoverer module."""

from __future__ import annotations

import tempfile
from pathlib import Path

import pytest

from shepherd.skills.discoverer import (
    DiscoveryReport, DiscoverySource, DuplicateLevel,
    SkillAdapter, SkillCandidate, SkillDiscoverer,
    SkillDuplicationDetector, SkillFormat, SkillFormatDetector,
    SourceType, scan_local_profiles,
)
from shepherd.skills.loader import Skill, SkillLoader


@pytest.fixture
def detector():
    return SkillFormatDetector()


@pytest.fixture
def adapter():
    return SkillAdapter()


def _make_skill_dir(parent, name, description="A test skill"):
    skill_dir = parent / name
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: {description}\nshepherd_category: knowledge\n---\n\n# {name}\n\nBody content for {name}.\n",
        encoding="utf-8",
    )
    return skill_dir


class TestFormatDetector:
    def test_standard_format(self, detector):
        content = """---
name: code-review
description: Systematic code review workflow.
---

# Code Review
Use this when reviewing code changes.
"""
        c = SkillCandidate(raw_name="code-review", raw_content=content)
        assert detector.detect(c) == SkillFormat.STANDARD

    def test_missing_frontmatter(self, detector):
        content = """# My Debugging Skill
This is a skill about debugging Python applications.
"""
        c = SkillCandidate(raw_name="my-debugging-skill", raw_content=content)
        assert detector.detect(c) == SkillFormat.ADAPTABLE

    def test_invalid_name(self, detector):
        content = """---
name: My_Skill
description: A skill with bad naming.
---
# My Skill
Content here.
"""
        c = SkillCandidate(raw_name="My_Skill", raw_content=content)
        assert detector.detect(c) == SkillFormat.ADAPTABLE

    def test_empty_content(self, detector):
        c = SkillCandidate(raw_name="empty", raw_content="")
        assert detector.detect(c) == SkillFormat.UNUSABLE

    def test_missing_description(self, detector):
        content = """---
name: some-skill
---
# Some Skill
Content body here that is long enough for detection.
"""
        c = SkillCandidate(raw_name="some-skill", raw_content=content)
        assert detector.detect(c) == SkillFormat.ADAPTABLE


class TestSkillAdapter:
    def test_normalize_underscore_name(self, adapter):
        c = SkillCandidate(raw_name="My_Skill", raw_content="""---
name: My_Skill
description: A test skill with underscore name.
---
# My Skill
Some body content here.
""")
        adapter.adapt(c, source_url="test://local")
        assert c.adapted_name == "my-skill"

    def test_generate_missing_frontmatter(self, adapter):
        c = SkillCandidate(raw_name="debugging-guide", raw_content="""# Debugging Guide
This is a comprehensive guide to debugging Python applications.
""")
        adapter.adapt(c, source_url="test://local")
        assert c.adapted_frontmatter["name"] == "debugging-guide"
        assert len(c.adapted_frontmatter["description"]) >= 10

    def test_strip_triggers(self, adapter):
        c = SkillCandidate(raw_name="test-skill", raw_content="""---
name: test-skill
description: A test skill.
---
# Test Skill
## Triggers
- debug
## Instructions
Here is the actual content.
""")
        adapter.adapt(c, source_url="test://local")
        assert "Triggers" not in c.adapted_body

    def test_preserve_license(self, adapter):
        c = SkillCandidate(raw_name="licensed-skill", raw_content="""---
name: licensed-skill
description: A skill with license.
license: MIT
compatibility: Requires Python >= 3.10
---
# Licensed
Some body.
""")
        adapter.adapt(c, source_url="test://local")
        assert c.adapted_frontmatter["license"] == "MIT"

    def test_adapted_creates_skill_object(self, adapter):
        c = SkillCandidate(raw_name="test-skill", raw_content="""---
name: test-skill
description: A test skill.
---
# Test
Body content here.
""")
        adapter.adapt(c, source_url="test://local")
        assert c.skill is not None
        assert c.skill.name == "test-skill"


class TestDuplicationDetector:
    @pytest.mark.asyncio
    async def test_exact_name_match(self):
        detector = SkillDuplicationDetector()
        c = SkillCandidate(raw_name="code-review", adapted_name="code-review")
        existing = [Skill(name="code-review", description="Old", location=Path("."))]
        report = await detector.check(c, existing)
        assert report.duplicate is True
        assert report.level == DuplicateLevel.EXACT

    @pytest.mark.asyncio
    async def test_no_duplicate(self):
        detector = SkillDuplicationDetector()
        c = SkillCandidate(raw_name="debugging", adapted_name="debugging")
        existing = [Skill(name="code-review", description="Review", location=Path("."))]
        report = await detector.check(c, existing)
        assert report.duplicate is False

    @pytest.mark.asyncio
    async def test_semantic_similarity(self):
        detector = SkillDuplicationDetector(threshold=0.8)
        async def mock_llm(desc1, desc2):
            return 0.85
        c = SkillCandidate(
            raw_name="systematic-debug", adapted_name="systematic-debug",
            adapted_frontmatter={"description": "A systematic debugging approach"},
        )
        existing = [Skill(name="debugging-workflow", description="Debugging workflow", location=Path("."))]
        report = await detector.check(c, existing, llm_evaluate=mock_llm)
        assert report.duplicate is True


class TestLocalProfileScanning:
    def test_scan_empty_dir(self):
        with tempfile.TemporaryDirectory() as d:
            assert scan_local_profiles(d) == []

    def test_scan_single_skill(self):
        with tempfile.TemporaryDirectory() as d:
            base = Path(d)
            _make_skill_dir(base, "test-skill", "A test skill")
            candidates = scan_local_profiles(str(base))
            assert len(candidates) == 1


class TestSkillDiscoverer:
    @pytest.mark.asyncio
    async def test_scan_local_source(self):
        with tempfile.TemporaryDirectory() as d:
            base = Path(d)
            _make_skill_dir(base, "discover-alpha", "First skill")
            _make_skill_dir(base, "discover-beta", "Second skill")
            loader = SkillLoader(str(base))
            loader.discover()
            discoverer = SkillDiscoverer(loader)
            source = DiscoverySource(name="test", source_type=SourceType.LOCAL_PROFILE, local_path=str(base))
            report = await discoverer.scan_source(source)
            assert report.total_found >= 2

    @pytest.mark.asyncio
    async def test_duplicate_detection(self):
        with tempfile.TemporaryDirectory() as d:
            base = Path(d)
            _make_skill_dir(base, "dup-skill", "Test")
            loader = SkillLoader(str(base))
            loader.discover()
            discoverer = SkillDiscoverer(loader)
            source = DiscoverySource(name="test", source_type=SourceType.LOCAL_PROFILE, local_path=str(base))
            report = await discoverer.scan_source(source)
            dup = report.duplication_reports.get("dup-skill")
            if dup:
                assert dup.duplicate is True


class TestDiscoveryReport:
    def test_empty(self):
        report = DiscoveryReport(source_name="test", source_url="test://")
        assert "test" in report.summary()

    def test_with_candidates(self):
        report = DiscoveryReport(
            source_name="test", source_url="url", total_found=2, standard=1, adaptable=1,
            candidates=[SkillCandidate(raw_name="a", format=SkillFormat.STANDARD)],
        )
        assert "test" in report.summary()

    def test_with_errors(self):
        report = DiscoveryReport(source_name="err", errors=["Timeout"])
        assert "Timeout" in report.summary()
