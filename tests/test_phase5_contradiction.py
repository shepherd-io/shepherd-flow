"""Phase 5-4: ContradictionDetector 测试.

8 tests:
- cross_facet: basic detection, no contradictions, multi-predicate
- edge: empty DB, single profile, non-conflicting profiles
- isolation: different user, archived records
"""

import asyncio
import os
import tempfile

import pytest

from src.shepherd.learning.contradiction_detector import (
    ContradictionDetector,
    Contradiction,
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


# ═══════════════════════════════════════════════════════
# Cross-facet detection
# ═══════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_detect_empty_db(backend):
    """Empty DB → no contradictions."""
    detector = ContradictionDetector(backend)
    contradictions = await detector.detect_cross_facet("ou_test")
    assert contradictions == []


@pytest.mark.asyncio
async def test_detect_single_profile_no_conflict(backend):
    """Memories from a single profile → no contradictions."""
    await backend.store(_record(predicate="lang", object="Python", agent_profile="agent-a"))
    await backend.store(_record(predicate="lang", object="Python", agent_profile="agent-a"))
    detector = ContradictionDetector(backend)
    contradictions = await detector.detect_cross_facet("ou_test")
    assert contradictions == []


@pytest.mark.asyncio
async def test_detect_cross_facet_basic(backend):
    """Different profiles, same predicate, different values → contradiction."""
    await backend.store(_record(predicate="lang", object="Python", agent_profile="agent-a"))
    await backend.store(_record(predicate="lang", object="Rust", agent_profile="agent-b"))
    detector = ContradictionDetector(backend)
    contradictions = await detector.detect_cross_facet("ou_test")
    assert len(contradictions) == 1
    c = contradictions[0]
    assert c.trait_key == "lang"
    assert {c.value_a, c.value_b} == {"Python", "Rust"}
    assert {c.profile_a, c.profile_b} == {"agent-a", "agent-b"}


@pytest.mark.asyncio
async def test_detect_cross_facet_same_value(backend):
    """Same value across profiles = not a contradiction."""
    await backend.store(_record(predicate="lang", object="Python", agent_profile="agent-a"))
    await backend.store(_record(predicate="lang", object="Python", agent_profile="agent-b"))
    detector = ContradictionDetector(backend)
    contradictions = await detector.detect_cross_facet("ou_test")
    assert contradictions == []


@pytest.mark.asyncio
async def test_detect_multi_predicate_contradictions(backend):
    """Multiple predicates with contradictions across profiles."""
    await backend.store(_record(predicate="lang", object="Python", agent_profile="agent-a"))
    await backend.store(_record(predicate="lang", object="Rust", agent_profile="agent-b"))
    await backend.store(_record(predicate="editor", object="vim", agent_profile="agent-a"))
    await backend.store(_record(predicate="editor", object="pycharm", agent_profile="agent-b"))
    detector = ContradictionDetector(backend)
    contradictions = await detector.detect_cross_facet("ou_test")
    assert len(contradictions) == 2


@pytest.mark.asyncio
async def test_detect_different_user_isolation(backend):
    """Contradictions from other user_id don't leak."""
    await backend.store(_record(predicate="lang", object="Python", agent_profile="agent-a", user_id="ou_other"))
    await backend.store(_record(predicate="lang", object="Rust", agent_profile="agent-b", user_id="ou_other"))
    detector = ContradictionDetector(backend)
    contradictions = await detector.detect_cross_facet("ou_test")
    assert contradictions == []


@pytest.mark.asyncio
async def test_detect_ignores_non_active(backend):
    """Archived memories are ignored."""
    old_id = await backend.store(_record(predicate="lang", object="Python", agent_profile="agent-a"))
    await backend.archive(old_id)
    await backend.store(_record(predicate="lang", object="Rust", agent_profile="agent-b"))
    detector = ContradictionDetector(backend)
    contradictions = await detector.detect_cross_facet("ou_test")
    assert contradictions == []


@pytest.mark.asyncio
async def test_detect_same_facet(backend):
    """Same-facet detection finds internal inconsistencies."""
    await backend.store(_record(predicate="lang", object="Python", agent_profile="agent-a"))
    await backend.store(_record(predicate="lang", object="Rust", agent_profile="agent-a"))
    detector = ContradictionDetector(backend)
    contradictions = await detector.detect_same_facet("ou_test", "agent-a")
    assert len(contradictions) == 1
    assert contradictions[0].recommendation == "flag_contradiction"
