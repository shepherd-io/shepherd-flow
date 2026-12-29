"""MemoryCurator tests — tier ladder and decay clock ordering.

Regression for #533: ``run_weekly()`` used to run ``_decay_short_term()`` before
``_promote_short_to_decay()``.  ``apply_decay()`` writes ``decay_started_at = now``,
and the promotion predicate reads ``decay_started_at or created_at`` — so step 2
could never see a >7-day row and ``short_to_decay`` was structurally 0 (decay tier
stayed empty on every live instance).  The promotion pass now runs first.
"""

from __future__ import annotations

import os
import sqlite3
import tempfile
from datetime import datetime, timedelta

import pytest

from shepherd.memory.curator import MemoryCurator
from shepherd.memory_backend import ImprintBackend, MemoryRecord

# Local-time "%Y-%m-%d %H:%M:%S" (the format `_days_since` and the SQL literal clock use).
FMT = "%Y-%m-%d %H:%M:%S"


def _ago(days: int) -> str:
    # Naive local time on purpose: matches `_days_since`'s `datetime.now() - dt` comparison.
    return (datetime.now() - timedelta(days=days)).strftime(FMT)  # noqa: DTZ005


@pytest.fixture
def db_path():
    fd, path = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    yield path
    for suffix in ("", "-wal", "-shm"):
        if os.path.exists(path + suffix):
            os.unlink(path + suffix)


@pytest.fixture
def backend(db_path):
    return ImprintBackend(db_path=db_path)


@pytest.fixture
def curator(backend, db_path):
    return MemoryCurator(backend, db_path=db_path)


async def _seed(
    backend: ImprintBackend,
    *,
    confidence: float = 0.8,
    tier: str = "short_term",
    created_days_ago: int = 8,
    decay_days_ago: int | None = None,
    evidence: int = 1,
    is_shared: bool = False,
) -> int:
    """Insert one user-scope memory and back-date its clocks to simulate elapsed days."""
    rec = MemoryRecord(
        scope="user",
        user_id="ou_curator_test",
        agent_profile="agent-a",
        category="fact",
        predicate="curator_fact",
        object="value",
        confidence=confidence,
        source="stated",
        evidence_count=evidence,
        tier=tier,
        is_shared=is_shared,
    )
    rid = await backend.store(rec)
    conn = sqlite3.connect(backend.db_path)
    try:
        conn.execute(
            "UPDATE memories SET created_at = ?, decay_started_at = ? WHERE id = ?",
            (
                _ago(created_days_ago),
                _ago(decay_days_ago) if decay_days_ago is not None else None,
                rid,
            ),
        )
        conn.commit()
    finally:
        conn.close()
    assert rid is not None
    return rid


def _row(backend: ImprintBackend, rid: int) -> dict:
    conn = sqlite3.connect(backend.db_path)
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute("SELECT * FROM memories WHERE id = ?", (rid,)).fetchone()
    finally:
        conn.close()
    assert row is not None
    return dict(row)


class TestShortToDecay:

    async def test_short_term_past_7_days_enters_decay(self, backend, curator):
        """8-day-old short_term memory with confidence > 0.3 is promoted to decay."""
        rid = await _seed(backend, confidence=0.8, created_days_ago=8)

        report = await curator.run_weekly()

        assert report.errors == []
        assert report.short_to_decay == 1
        assert report.short_decayed == 0
        row = _row(backend, rid)
        assert row["tier"] == "decay"
        # 同轮不得被 ×0.70 衰减（不能是「先衰减、记时钟、再判过期」）
        assert row["confidence"] == pytest.approx(0.8)
        assert row["decay_started_at"] is not None

    async def test_promoted_row_is_not_decayed_again_in_the_same_round(self, backend, curator):
        """Even a 20-day-old short_term row starts its decay clock at promotion time."""
        rid = await _seed(backend, confidence=0.9, created_days_ago=20)

        report = await curator.run_weekly()

        assert report.short_to_decay == 1
        # 晋升后 decay_started_at = 本轮 now ⇒ 本轮 _decay_decay (>14天) 不得命中
        assert report.decay_decayed == 0
        row = _row(backend, rid)
        assert row["tier"] == "decay"
        assert row["confidence"] == pytest.approx(0.9)

    async def test_second_weekly_run_is_idempotent(self, backend, curator):
        """A back-to-back weekly run must not re-promote or re-decay the same row."""
        rid = await _seed(backend, confidence=0.8, created_days_ago=8)

        first = await curator.run_weekly()
        assert first.short_to_decay == 1
        after_first = _row(backend, rid)

        second = await curator.run_weekly()

        assert second.short_to_decay == 0
        assert second.short_decayed == 0
        assert second.decay_decayed == 0
        after_second = _row(backend, rid)
        assert after_second["tier"] == "decay"
        assert after_second["confidence"] == after_first["confidence"]
        assert after_second["decay_started_at"] == after_first["decay_started_at"]

    async def test_short_term_under_7_days_stays_put(self, backend, curator):
        """A 3-day-old short_term row (within the 0-7 day trial) is untouched."""
        rid = await _seed(backend, confidence=0.8, created_days_ago=3)

        report = await curator.run_weekly()

        assert report.short_to_decay == 0
        assert report.short_decayed == 0
        row = _row(backend, rid)
        assert row["tier"] == "short_term"
        assert row["confidence"] == pytest.approx(0.8)
        assert row["decay_started_at"] is None

    async def test_low_confidence_short_term_decays_instead_of_promoting(self, backend, curator):
        """confidence <= 0.3 does not promote; it takes the existing ×0.70 decay path."""
        rid = await _seed(backend, confidence=0.25, created_days_ago=8)

        report = await curator.run_weekly()

        assert report.short_to_decay == 0
        assert report.short_decayed == 1
        row = _row(backend, rid)
        assert row["tier"] == "short_term"
        assert row["confidence"] == pytest.approx(0.175)
        assert row["decay_started_at"] is not None

        # 时钟已重置 ⇒ 紧接着的下一轮不得再衰减一次
        second = await curator.run_weekly()
        assert second.short_decayed == 0
        assert _row(backend, rid)["confidence"] == pytest.approx(0.175)

    async def test_fresh_decay_clock_blocks_promotion(self, backend, curator):
        """A short_term row decayed 2 days ago is not promoted even if created 10 days ago."""
        rid = await _seed(backend, confidence=0.8, created_days_ago=10, decay_days_ago=2)

        report = await curator.run_weekly()

        assert report.short_to_decay == 0
        assert report.short_decayed == 0
        row = _row(backend, rid)
        assert row["tier"] == "short_term"
        assert row["confidence"] == pytest.approx(0.8)


class TestExistingTierBehaviour:

    async def test_decay_rows_still_decay_after_14_days(self, backend, curator):
        """The decay → decay step (>14 days ×0.85) is unchanged by the reorder."""
        rid = await _seed(
            backend, confidence=0.9, tier="decay", created_days_ago=30, decay_days_ago=15,
        )

        report = await curator.run_weekly()

        assert report.short_to_decay == 0
        assert report.decay_decayed == 1
        row = _row(backend, rid)
        assert row["tier"] == "decay"
        assert row["confidence"] == pytest.approx(0.765)
        assert row["decay_started_at"] != _ago(15)

    async def test_long_term_rows_are_never_decayed(self, backend, curator):
        """long_term memories do not decay and are not re-tiered."""
        rid = await _seed(
            backend,
            confidence=0.9,
            tier="long_term",
            created_days_ago=60,
            decay_days_ago=40,
            evidence=9,
            is_shared=True,
        )

        report = await curator.run_weekly()

        assert report.short_to_decay == 0
        assert report.decay_decayed == 0
        assert report.archived_bottom == 0
        row = _row(backend, rid)
        assert row["tier"] == "long_term"
        assert row["confidence"] == pytest.approx(0.9)


class TestOverflowScanIsReadOnly:
    """#535：容量溢出扫描（``retrieve()``）只是「扫到」不是「被使用」—— 不写 last_accessed."""

    async def test_weekly_run_overflow_scan_leaves_last_accessed_null(self, backend, curator):
        ids = [
            await _seed(backend, confidence=0.9, tier="long_term", created_days_ago=120)
            for _ in range(3)
        ]

        report = await curator.run_weekly()

        assert report.errors == []
        rows = [_row(backend, rid) for rid in ids]
        assert [r["last_accessed"] for r in rows] == [None, None, None]
