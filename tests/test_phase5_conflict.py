"""Phase 5-1: ConflictDetector + ConflictResolver 测试.

10 tests:
- detect: no conflicts, exact match, same predicate diff object, multi records
- resolve: confidence margin wins, source reliability wins, keep_old default
- apply: replace archives loser, keep_old flags contradiction
- edge: empty input, mixed conflicts
"""

import asyncio
import os
import sqlite3
import tempfile

import pytest

from src.shepherd.learning.conflict_detector import (
    ConflictDetector,
    ConflictResolver,
    Conflict,
    Resolution,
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


# ═══════════════════════════════════════════════════════
# Fixture
# ═══════════════════════════════════════════════════════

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
# ConflictDetector tests
# ═══════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_detect_no_conflicts_empty_db(backend):
    """New records against an empty DB → no conflicts."""
    detector = ConflictDetector(backend)
    records = [_record(predicate="lang", object="Python")]
    conflicts = await detector.detect(records, user_id="ou_test")
    assert conflicts == []


@pytest.mark.asyncio
async def test_detect_no_conflicts_exact_match(backend):
    """Same predicate + same object → no conflict."""
    await backend.store(_record(predicate="lang", object="Python", confidence=0.9))
    detector = ConflictDetector(backend)
    records = [_record(predicate="lang", object="Python", confidence=0.7)]
    conflicts = await detector.detect(records, user_id="ou_test")
    assert conflicts == []


@pytest.mark.asyncio
async def test_detect_conflict_same_pred_diff_obj(backend):
    """Same predicate, different object → conflict."""
    await backend.store(_record(predicate="lang", object="Python", confidence=0.9))
    detector = ConflictDetector(backend)
    new_records = [_record(predicate="lang", object="Rust", confidence=0.7)]
    conflicts = await detector.detect(new_records, user_id="ou_test")
    assert len(conflicts) == 1
    assert conflicts[0].predicate == "lang"
    assert conflicts[0].old.object == "Python"
    assert conflicts[0].new.object == "Rust"


@pytest.mark.asyncio
async def test_detect_multiple_conflicts(backend):
    """Multiple conflicting predicates in one batch."""
    await backend.store(_record(predicate="lang", object="Python", confidence=0.9))
    await backend.store(_record(predicate="editor", object="vim", confidence=0.8))
    detector = ConflictDetector(backend)
    new_records = [
        _record(predicate="lang", object="Rust", confidence=0.7),
        _record(predicate="editor", object="pycharm", confidence=0.6),
    ]
    conflicts = await detector.detect(new_records, user_id="ou_test")
    assert len(conflicts) == 2


@pytest.mark.asyncio
async def test_detect_empty_input(backend):
    """Empty input → empty output."""
    detector = ConflictDetector(backend)
    conflicts = await detector.detect([], user_id="ou_test")
    assert conflicts == []


# ═══════════════════════════════════════════════════════
# ConflictResolver tests
# ═══════════════════════════════════════════════════════

def test_resolve_confidence_margin_wins():
    """Rule 1: confidence gap > 0.3 → higher confidence wins."""
    resolver = ConflictResolver()
    old = _record(predicate="lang", object="Python", confidence=0.9)
    new = _record(predicate="lang", object="Rust", confidence=0.5)
    conflict = Conflict(predicate="lang", old=old, new=new)
    resolution = resolver.resolve(conflict)
    assert resolution.action == "replace"
    assert resolution.winner.object == "Python"


def test_resolve_source_reliability():
    """Rule 2: new source more reliable → replace."""
    resolver = ConflictResolver()
    old = _record(predicate="lang", object="Python", confidence=0.7, source="deduced")
    new = _record(predicate="lang", object="Rust", confidence=0.7, source="stated")
    conflict = Conflict(predicate="lang", old=old, new=new)
    resolution = resolver.resolve(conflict)
    assert resolution.action == "replace"
    assert resolution.winner.object == "Rust"
    assert "source_reliability" in resolution.reason


def test_resolve_keep_old_default():
    """Rule 3: insufficient evidence → keep old, flag contradiction."""
    resolver = ConflictResolver()
    old = _record(predicate="lang", object="Python", confidence=0.7, source="stated")
    new = _record(predicate="lang", object="Rust", confidence=0.6, source="observed")
    conflict = Conflict(predicate="lang", old=old, new=new)
    resolution = resolver.resolve(conflict)
    assert resolution.action == "keep_old"
    assert resolution.flag_contradiction is True
    assert resolution.reason == "insufficient_evidence"


# ═══════════════════════════════════════════════════════
# Apply tests (Resolution.apply)
# ═══════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_apply_replace_archives_loser(backend):
    """replace action archives the loser record."""
    old_id = await backend.store(_record(predicate="lang", object="Python"))
    new_id = await backend.store(_record(predicate="lang", object="Rust"))

    resolution = Resolution(
        action="replace",
        winner=_record(predicate="lang", object="Python", id=old_id),
        loser_id=new_id,
        reason="test",
    )

    await resolution.apply(backend)

    # new_id should now be archived
    all_memories = await backend.export("ou_test")
    for m in all_memories:
        if m.id == new_id:
            assert m.status == "archived"
        elif m.id == old_id:
            assert m.status == "active"


@pytest.mark.asyncio
async def test_apply_keep_old_flags_contradiction(backend):
    """keep_old + flag_contradiction sets the flag on loser."""
    new_id = await backend.store(_record(predicate="lang", object="Rust"))

    resolution = Resolution(
        action="keep_old",
        winner=_record(predicate="lang", object="Python", id=100),
        loser_id=new_id,
        reason="insufficient_evidence",
        flag_contradiction=True,
    )

    await resolution.apply(backend)

    # Verify contradiction_flag was set on loser
    with backend._connect() as conn:
        row = conn.execute(
            "SELECT contradiction_flag FROM memories WHERE id = ?", (new_id,)
        ).fetchone()
        assert row is not None
        assert row["contradiction_flag"] == 1
