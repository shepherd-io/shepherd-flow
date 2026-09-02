"""Tests for Phase 6 M3 — Shared Perception Engine.

Coverage:
- signals.py: 4 signal data classes
- lens.py: PerceptionLens L1→L2→L3→L4 filtering
- perceiver.py: SharedContextPerceiver (requires MemoryBackend mock)
- scheduler.py: PerceptionScheduler trigger management
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock

import pytest

from shepherd.perception.signals import (
    PerceptionSignal,
    SharedMemorySignal,
    ProcessStepSignal,
    NewSkillSignal,
    DeliverableSignal,
    SIGNAL_SHARED_MEMORY,
    SIGNAL_PROCESS_STEP,
    SIGNAL_NEW_SKILL,
    SIGNAL_DELIVERABLE,
)
from shepherd.perception.lens import PerceptionLens
from shepherd.perception.perceiver import SharedContextPerceiver
from shepherd.perception.scheduler import PerceptionScheduler


# ═══════════════════════════════════════════════
# Helpers
# ═══════════════════════════════════════════════

# 动态时间：L4 时效性过滤用真实 datetime.now() 比较，
# 硬编码固定时间会导致时间流逝后所有信号被判为 stale。
NOW = datetime.now(timezone.utc)


def make_lens(profile="agent-a", domains=None):
    if domains is None:
        domains = ["feishu-operations", "api-tooling", "code-review"]
    return PerceptionLens(agent_profile=profile, capability_domains=domains)


def fake_signal(sig_type, source="agent-b", target=None, created=None):
    """Create a minimal signal for testing."""
    sig = SharedMemorySignal(
        type=sig_type,
        source_agent=source,
        created_at=created or NOW,
        target_agent=target,
        predicate="test",
        object="test signal",
    )
    # Override type if needed
    sig.type = sig_type
    return sig


# ═══════════════════════════════════════════════
# signals.py — data classes
# ═══════════════════════════════════════════════

class TestSignalDataClasses:
    """Verify the 4 signal types are instantiable with correct defaults."""

    def test_shared_memory_signal_defaults(self):
        sig = SharedMemorySignal(
            type=SIGNAL_SHARED_MEMORY,
            source_agent="agent-b",
            created_at=NOW,
            predicate="delivered:phase5",
            object="Phase 5 review done",
        )
        assert sig.type == SIGNAL_SHARED_MEMORY
        assert sig.source_agent == "agent-b"
        assert sig.target_agent is None  # broadcast
        assert sig.explicit_target is False
        assert sig.domain_matched is False

    def test_shared_memory_signal_targeted(self):
        sig = SharedMemorySignal(
            type=SIGNAL_SHARED_MEMORY,
            source_agent="agent-b",
            created_at=NOW,
            target_agent="agent-a",
            predicate="task",
            object="Implement this",
        )
        assert sig.target_agent == "agent-a"

    def test_process_step_signal(self):
        sig = ProcessStepSignal(
            type=SIGNAL_PROCESS_STEP,
            source_agent="process-engine",
            created_at=NOW,
            requirement_id="req-1",
            step_number=3,
            description="Implement perception engine",
            assignee="agent-a",
            checkpoint_required=True,
        )
        assert sig.assignee == "agent-a"
        assert sig.checkpoint_required is True
        assert "perception" in sig.text_for_matching().lower()

    def test_new_skill_signal(self):
        sig = NewSkillSignal(
            type=SIGNAL_NEW_SKILL,
            source_agent="agent-b",
            created_at=NOW,
            skill_name="lark-cli-guide",
            description="飞书 CLI 操作指南",
            shepherd_category="knowledge",
            source_type="generated",
            relevant_domains=["feishu-operations"],
        )
        assert sig.relevant_domains == ["feishu-operations"]
        assert "飞书" in sig.text_for_matching()

    def test_deliverable_signal(self):
        sig = DeliverableSignal(
            type=SIGNAL_DELIVERABLE,
            source_agent="agent-b",
            created_at=NOW,
            deliverable_type="design_doc",
            url="https://example.com/doc",
            delivered_by="agent-b",
            review_by="agent-a",
        )
        assert sig.review_by == "agent-a"
        assert sig.deliverable_type == "design_doc"

    def test_text_for_matching(self):
        sig = SharedMemorySignal(
            type=SIGNAL_SHARED_MEMORY,
            source_agent="agent-b",
            created_at=NOW,
            predicate="deploy",
            object="部署飞书 bot 到生产",
        )
        text = sig.text_for_matching()
        assert "deploy" in text
        assert "飞书" in text


# ═══════════════════════════════════════════════
# lens.py — PerceptionLens filtering
# ═══════════════════════════════════════════════

class TestLensL1ExplicitTarget:
    """L1: 显式目标匹配 — 确定性最强的路径."""

    def test_target_agent_matches(self):
        lens = make_lens()
        sig = fake_signal("shared_memory", target="agent-a")
        result = lens._filter_l1([sig])
        assert len(result) == 1
        assert result[0].explicit_target is True

    def test_target_agent_mismatch(self):
        lens = make_lens()
        sig = fake_signal("shared_memory", target="agent-d")
        result = lens._filter_l1([sig])
        assert len(result) == 0  # Dropped — for someone else

    def test_no_target_agent(self):
        lens = make_lens()
        sig = fake_signal("shared_memory", target=None)
        result = lens._filter_l1([sig])
        assert len(result) == 1  # Broadcast — passes through

    def test_process_step_assignee_matches(self):
        lens = make_lens()
        sig = ProcessStepSignal(
            type=SIGNAL_PROCESS_STEP,
            source_agent="engine",
            created_at=NOW,
            assignee="agent-a",
        )
        result = lens._filter_l1([sig])
        assert len(result) == 1
        assert result[0].explicit_target is True

    def test_deliverable_review_by_matches(self):
        lens = make_lens()
        sig = DeliverableSignal(
            type=SIGNAL_DELIVERABLE,
            source_agent="agent-b",
            created_at=NOW,
            review_by="agent-a",
        )
        result = lens._filter_l1([sig])
        assert len(result) == 1
        assert result[0].explicit_target is True

    def test_mixed_signals(self):
        """Mix of broadcast, targeted-to-us, and targeted-to-others."""
        lens = make_lens()
        s1 = fake_signal("shared_memory", target="agent-a")
        s2 = fake_signal("shared_memory", target=None)
        s3 = fake_signal("shared_memory", target="agent-d")
        result = lens._filter_l1([s1, s2, s3])
        assert len(result) == 2  # s1 + s2 pass, s3 dropped
        assert result[0].explicit_target is True   # s1
        assert result[1].explicit_target is False  # s2 (broadcast)


class TestLensL2DomainMatching:
    """L2: 能力领域匹配 — 规则匹配."""

    def test_domain_match_by_keyword(self):
        lens = make_lens(domains=["feishu-operations"])
        sig = SharedMemorySignal(
            type=SIGNAL_SHARED_MEMORY,
            source_agent="agent-b",
            created_at=NOW,
            predicate="task",
            object="创建飞书 bot 应用",
        )
        # Skip L1 → not passed
        passed = lens._filter_l2([sig])
        assert len(passed) == 1
        assert passed[0].domain_matched is True

    def test_domain_no_match(self):
        lens = make_lens(domains=["teaching"])
        sig = SharedMemorySignal(
            type=SIGNAL_SHARED_MEMORY,
            source_agent="agent-b",
            created_at=NOW,
            predicate="task",
            object="部署服务器配置",
        )
        passed = lens._filter_l2([sig])
        assert len(passed) == 1
        assert passed[0].domain_matched is False  # Still returned, not dropped

    def test_new_skill_signal_uses_relevant_domains(self):
        lens = make_lens(domains=["feishu-operations"])
        sig = NewSkillSignal(
            type=SIGNAL_NEW_SKILL,
            source_agent="agent-b",
            created_at=NOW,
            skill_name="some-skill",
            description="something",
            relevant_domains=["feishu-operations"],
        )
        passed = lens._filter_l2([sig])
        assert len(passed) == 1
        assert passed[0].domain_matched is True

    def test_explicit_target_signals_auto_domain_matched(self):
        """Signals that passed L1 get domain_matched=True automatically."""
        lens = make_lens(domains=["teaching"])  # No match
        sig = fake_signal("shared_memory", target="agent-a")
        sig.explicit_target = True  # Simulate L1 pass
        passed = lens._filter_l2([sig])
        assert passed[0].domain_matched is True  # Auto


class TestLensL3Needs:
    """L3: 语义相关性评估 — 判断是否需要 L3."""

    def test_explicit_target_no_l3(self):
        lens = make_lens()
        sig = fake_signal("shared_memory", target="agent-a")
        sig.explicit_target = True
        assert lens.needs_l3(sig) is False

    def test_domain_matched_no_l3(self):
        lens = make_lens()
        sig = fake_signal("shared_memory")
        sig.domain_matched = True
        assert lens.needs_l3(sig) is False

    def test_neither_needs_l3(self):
        lens = make_lens()
        sig = fake_signal("shared_memory")
        assert lens.needs_l3(sig) is True

    def test_get_l3_candidates(self):
        lens = make_lens()
        s1 = fake_signal("shared_memory", target="agent-a")
        s1.explicit_target = True
        s2 = fake_signal("shared_memory")
        s3 = fake_signal("shared_memory")
        s3.domain_matched = True

        candidates = lens.get_l3_candidates([s1, s2, s3])
        assert candidates == [s2]

    @pytest.mark.asyncio
    async def test_evaluate_l3(self):
        lens = make_lens()
        sig = fake_signal("shared_memory")

        async def mock_llm(prompt):
            return "0"  # Index 0 is relevant

        result = await lens.evaluate_l3([sig], mock_llm)
        assert len(result) == 1
        assert result[0] is sig

    @pytest.mark.asyncio
    async def test_evaluate_l3_graceful_degrade(self):
        lens = make_lens()
        sig = fake_signal("shared_memory")

        async def mock_llm(prompt):
            raise RuntimeError("LLM unavailable")

        result = await lens.evaluate_l3([sig], mock_llm)
        assert result == []  # Graceful degradation


class TestLensL4Freshness:
    """L4: 时效性过滤."""

    def test_fresh_signal_passes(self):
        lens = make_lens()
        sig = fake_signal("shared_memory", created=NOW)  # Just now
        result = lens._filter_l4([sig])
        assert len(result) == 1

    def test_recent_signal_passes(self):
        lens = make_lens()
        sig = fake_signal(
            "shared_memory",
            created=NOW - timedelta(hours=23),  # 23h ago
        )
        result = lens._filter_l4([sig])
        assert len(result) == 1

    def test_mid_age_signal_passes(self):
        lens = make_lens()
        sig = fake_signal(
            "shared_memory",
            created=NOW - timedelta(days=3),  # 3 days ago
        )
        result = lens._filter_l4([sig])
        assert len(result) == 1  # Still passes, lower priority

    def test_stale_signal_dropped(self):
        lens = make_lens()
        sig = fake_signal(
            "shared_memory",
            created=NOW - timedelta(days=8),  # > 7 days
        )
        result = lens._filter_l4([sig])
        assert len(result) == 0  # Dropped

    def test_signal_priority(self):
        lens = make_lens()
        sig_fresh = fake_signal("shared_memory", created=NOW)
        sig_mid = fake_signal(
            "shared_memory", created=NOW - timedelta(days=3)
        )
        sig_stale = fake_signal(
            "shared_memory", created=NOW - timedelta(days=8)
        )

        assert lens.signal_priority(sig_fresh) == "high"
        assert lens.signal_priority(sig_mid) == "medium"
        assert lens.signal_priority(sig_stale) == "low"


class TestLensFullPipeline:
    """端到端过滤管道."""

    def test_full_pipeline_target_match(self):
        """Signal with matching target → L1 pass → through."""
        lens = make_lens()
        sig = fake_signal("shared_memory", target="agent-a",
                          created=NOW)
        result = lens.filter([sig])
        assert len(result) == 1
        assert result[0].explicit_target is True
        assert result[0].domain_matched is True

    def test_full_pipeline_irrelevant_dropped_by_l4(self):
        """Irrelevant + stale → dropped by L4."""
        lens = make_lens(domains=["teaching"])  # No feishu match
        sig = fake_signal(
            "shared_memory",
            target=None,
            created=NOW - timedelta(days=8),  # Stale
        )
        # L1: no target → skip. L2: no domain match.
        # But L2 doesn't drop! L4 drops though because >7d.
        result = lens.filter([sig])
        assert len(result) == 0  # Dropped by L4

    def test_full_pipeline_irrelevant_fresh(self):
        """Irrelevant but fresh → passes L1/L2/L4 (L2 doesn't drop)."""
        lens = make_lens(domains=["teaching"])
        sig = fake_signal("shared_memory", target=None, created=NOW)
        result = lens.filter([sig])
        assert len(result) == 1  # L2 keeps it, L4 keeps it
        # But needs L3
        assert lens.needs_l3(result[0]) is True


# ═══════════════════════════════════════════════
# perceiver.py — SharedContextPerceiver
# ═══════════════════════════════════════════════

class TestPerceiver:
    """Test SharedContextPerceiver with mocked MemoryBackend."""

    def make_backend(self, signals=None):
        """Create a mock MemoryBackend that returns the given signals."""
        from shepherd.memory.signal_store import ContextSignal
        backend = AsyncMock()
        if signals is None:
            signals = []
        backend.query_signals = AsyncMock(return_value=signals)
        backend.mark_perceived = AsyncMock()
        return backend

    @pytest.mark.asyncio
    async def test_empty_signals(self):
        backend = self.make_backend([])
        lens = make_lens()
        p = SharedContextPerceiver(backend, lens, "agent-a")
        result = await p.perceive(since=NOW)
        assert result == []

    @pytest.mark.asyncio
    async def test_signals_with_matching_target(self):
        from shepherd.memory.signal_store import ContextSignal
        backend = self.make_backend([
            ContextSignal(
                type=SIGNAL_SHARED_MEMORY,
                source_profile="agent-b",
                target_profile="agent-a",
                summary="Phase 5 review done",
                created_at=NOW.isoformat(),
                id=1,
            ),
        ])
        lens = make_lens()
        p = SharedContextPerceiver(backend, lens, "agent-a")
        result = await p.perceive(since=None, enable_l3=False)
        assert len(result) == 1
        assert result[0].explicit_target is True
        backend.mark_perceived.assert_called_once()

    @pytest.mark.asyncio
    async def test_signals_irrelevant_dropped(self):
        from shepherd.memory.signal_store import ContextSignal
        backend = self.make_backend([
            ContextSignal(
                type=SIGNAL_SHARED_MEMORY,
                source_profile="agent-b",
                target_profile=None,  # broadcast
                summary="英语教学计划 v3",  # Irrelevant to agent-a
                created_at=(NOW - timedelta(days=8)).isoformat(),  # Stale
                id=2,
            ),
        ])
        lens = make_lens(domains=["feishu-operations", "code-review"])
        p = SharedContextPerceiver(backend, lens, "agent-a")
        result = await p.perceive(since=None, enable_l3=False)
        assert len(result) == 0  # Dropped by L4


# ═══════════════════════════════════════════════
# scheduler.py — PerceptionScheduler
# ═══════════════════════════════════════════════

class TestScheduler:
    """Test PerceptionScheduler trigger management and signal routing."""

    def make_perceiver(self, signals=None):
        """Create a mock perceiver."""
        p = AsyncMock()
        p.profile = "agent-a"
        p.perceive = AsyncMock(return_value=signals or [])
        return p

    @pytest.mark.asyncio
    async def test_startup_perception(self):
        perceiver = self.make_perceiver([
            fake_signal(SIGNAL_SHARED_MEMORY, target="agent-a"),
        ])
        scheduler = PerceptionScheduler(perceiver)

        count = await scheduler.on_startup()
        assert count == 1
        assert scheduler.last_perceive_time is not None

    @pytest.mark.asyncio
    async def test_startup_empty(self):
        perceiver = self.make_perceiver([])
        scheduler = PerceptionScheduler(perceiver)

        count = await scheduler.on_startup()
        assert count == 0

    @pytest.mark.asyncio
    async def test_session_idle_trigger(self):
        perceiver = self.make_perceiver([
            fake_signal(SIGNAL_PROCESS_STEP),
        ])
        scheduler = PerceptionScheduler(perceiver, idle_seconds=0)
        scheduler.mark_activity()
        scheduler.mark_idle()

        count = await scheduler.on_session_idle()
        assert count == 1

    @pytest.mark.asyncio
    async def test_session_idle_not_yet(self):
        perceiver = self.make_perceiver()
        scheduler = PerceptionScheduler(perceiver, idle_seconds=999)
        scheduler.mark_idle()  # But only 0 seconds elapsed

        count = await scheduler.on_session_idle()
        assert count == 0  # Not idle long enough

    @pytest.mark.asyncio
    async def test_session_idle_not_marked(self):
        perceiver = self.make_perceiver()
        scheduler = PerceptionScheduler(perceiver)

        count = await scheduler.on_session_idle()
        assert count == 0  # Never marked idle

    @pytest.mark.asyncio
    async def test_activity_resets_idle(self):
        perceiver = self.make_perceiver()
        scheduler = PerceptionScheduler(perceiver, idle_seconds=0)
        scheduler.mark_idle()

        # Activity happens
        scheduler.mark_activity()
        assert scheduler._idle_since is None

        count = await scheduler.on_session_idle()
        assert count == 0

    @pytest.mark.asyncio
    async def test_signal_handler_routing(self):
        handled = []

        async def handler(signals):
            handled.extend(signals)

        sig = fake_signal(SIGNAL_SHARED_MEMORY, target="agent-a")
        perceiver = self.make_perceiver([sig])
        scheduler = PerceptionScheduler(perceiver)
        scheduler.on(SIGNAL_SHARED_MEMORY, handler)

        await scheduler.on_startup()
        assert len(handled) == 1

    @pytest.mark.asyncio
    async def test_multiple_signal_types(self):
        handled_memory = []
        handled_step = []

        async def mem_handler(signals):
            handled_memory.extend(signals)

        async def step_handler(signals):
            handled_step.extend(signals)

        sig1 = fake_signal(SIGNAL_SHARED_MEMORY)
        sig2 = ProcessStepSignal(
            type=SIGNAL_PROCESS_STEP,
            source_agent="engine",
            created_at=NOW,
            description="test",
        )
        perceiver = self.make_perceiver([sig1, sig2])
        scheduler = PerceptionScheduler(perceiver)
        scheduler.on(SIGNAL_SHARED_MEMORY, mem_handler)
        scheduler.on(SIGNAL_PROCESS_STEP, step_handler)

        await scheduler.on_startup()
        assert len(handled_memory) == 1
        assert len(handled_step) == 1

    @pytest.mark.asyncio
    async def test_timer_perception(self):
        """Timer polls and calls handler."""
        handled = []

        async def handler(signals):
            handled.extend(signals)

        sig = fake_signal(SIGNAL_SHARED_MEMORY)
        perceiver = self.make_perceiver([sig])
        scheduler = PerceptionScheduler(perceiver, poll_seconds=0)
        scheduler.on(SIGNAL_SHARED_MEMORY, handler)

        await scheduler.start_timer()
        await asyncio.sleep(0.15)  # Let timer fire once
        await scheduler.stop_timer()

        assert len(handled) >= 1  # Timer fired at least once

    @pytest.mark.asyncio
    async def test_timer_duplicate_start(self):
        perceiver = self.make_perceiver()
        scheduler = PerceptionScheduler(perceiver, poll_seconds=60)
        await scheduler.start_timer()
        await scheduler.start_timer()  # Should warn but not crash
        await scheduler.stop_timer()
