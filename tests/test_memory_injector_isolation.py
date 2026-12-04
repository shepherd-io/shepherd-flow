"""注入块的实例隔离契约 · injector isolation contract.

Design: docs/design/memory-write-channel.md

背景（修复前的读侧事实）：``MemoryInjector.build_injection`` 在检索
``short_term`` / ``decay`` 时**没有**把 ``agent_profile`` 传给
``retrieve_by_tier``，于是落到后端的 ``elif user_id:`` 分支，SQL 形如
``WHERE tier=? AND status='active' AND (user_id=? OR scope='agent')``
—— ``scope='agent'`` 那一半没有实例限定 ⇒ **任何** profile 写下的
agent 级短期 / 衰减记忆都会被所有 profile 的注入块捞到。

本文件钉住三条契约：

1. ``build_injection(user_id, agent_profile)`` 只呈现 ``agent_profile`` 自己的
   agent 级记忆（与对话用户无关 —— 「自有经验」不随对话对象变化）。
2. 长期记忆段（``is_shared=1``）**仍然**跨实例共享，不受本次收窄影响。
3. 收窄后**自己的记忆照样可见**：注入条数变少是「不再混入别人的」，
   不是「什么都不注入了」。

用真实 ``ImprintBackend`` + 临时库；不碰生产实例。
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from shepherd.context.injector import MemoryInjector
from shepherd.memory_backend import ImprintBackend, MemoryRecord

AGENT_A = "agent-alpha"
AGENT_B = "agent-beta"
USER = "ou_shared_user"

INJECTOR_SRC = (
    Path(__file__).resolve().parents[1] / "src" / "shepherd" / "context" / "injector.py"
)


# ── fixtures ────────────────────────────────────


@pytest.fixture
def backend(tmp_path) -> ImprintBackend:
    """真实后端，库文件落在 pytest 的临时目录里。"""
    return ImprintBackend(str(tmp_path / "memory.db"))


def _agent_record(agent_profile: str, predicate: str, obj: str, tier: str) -> MemoryRecord:
    """``scope='agent'`` 的记录：user_id 必须为 NULL（写入通道的契约）。"""
    return MemoryRecord(
        scope="agent",
        user_id=None,
        agent_profile=agent_profile,
        category="lesson",
        predicate=predicate,
        object=obj,
        confidence=0.9,
        source="observed",
        tier=tier,
    )


@pytest.fixture
async def seeded(backend):
    """两个实例各写一条短期 + 一条衰减，predicate 互不重叠（便于逐条断言）。"""
    await backend.store(_agent_record(AGENT_A, "alpha_short_only", "A 的短期经验", "short_term"))
    await backend.store(_agent_record(AGENT_B, "beta_short_only", "B 的短期经验", "short_term"))
    await backend.store(_agent_record(AGENT_A, "alpha_decay_only", "A 的衰减经验", "decay"))
    await backend.store(_agent_record(AGENT_B, "beta_decay_only", "B 的衰减经验", "decay"))
    return backend


# ── 行为契约 ────────────────────────────────────


class TestShortTermIsolation:
    @pytest.mark.asyncio
    async def test_own_short_term_visible_and_others_hidden(self, seeded):
        """有对话用户时：A 的块里有 A 的短期记忆，且没有 B 的。"""
        block = await MemoryInjector(seeded).build_injection(USER, AGENT_A)

        assert "alpha_short_only" in block
        assert "beta_short_only" not in block

    @pytest.mark.asyncio
    async def test_isolation_holds_without_user_id(self, seeded):
        """user_id 为 None（纯实例场景）同样只认自己的记忆。"""
        block = await MemoryInjector(seeded).build_injection(None, AGENT_A)

        assert "alpha_short_only" in block
        assert "beta_short_only" not in block

    @pytest.mark.asyncio
    async def test_both_profiles_see_their_own(self, seeded):
        """对称性：B 的块里有 B 的、没有 A 的 —— 不是只对某一个实例生效。"""
        injector = MemoryInjector(seeded)
        block_a = await injector.build_injection(USER, AGENT_A)
        block_b = await injector.build_injection(USER, AGENT_B)

        assert "alpha_short_only" in block_a and "beta_short_only" not in block_a
        assert "beta_short_only" in block_b and "alpha_short_only" not in block_b


class TestDecayIsolation:
    @pytest.mark.asyncio
    async def test_decay_also_profile_scoped(self, seeded):
        """衰减段与短期段同一条契约（两处调用都得带 agent_profile）。"""
        block = await MemoryInjector(seeded).build_injection(USER, AGENT_A)

        assert "alpha_decay_only" in block
        assert "beta_decay_only" not in block


class TestSharedLongTermUnchanged:
    @pytest.mark.asyncio
    async def test_shared_long_term_still_cross_profile(self, backend):
        """共享长期记忆是**故意**跨实例的：B 写的 is_shared 条目 A 也要看见。"""
        shared = _agent_record(AGENT_B, "shared_pitfall", "共享的坑", "long_term")
        shared.is_shared = True
        await backend.store(shared)
        # 再加一条 A 自己的非共享长期，确认两个长期段互不吞并
        await backend.store(_agent_record(AGENT_A, "alpha_own_long", "A 的长期经验", "long_term"))

        block = await MemoryInjector(backend).build_injection(USER, AGENT_A)

        assert "🔗 共享长期记忆" in block and "shared_pitfall" in block
        assert "💎 自有长期记忆" in block and "alpha_own_long" in block


class TestInjectionStaysNonEmpty:
    @pytest.mark.asyncio
    async def test_own_memories_are_not_dropped(self, seeded):
        """收窄不能把自己也收没了：A 的两条自有经验都在块里。"""
        block = await MemoryInjector(seeded).build_injection(USER, AGENT_A)

        injected = [ln for ln in block.splitlines() if ln.startswith("- ")]
        assert len(injected) == 2, block
        assert "alpha_short_only" in block and "alpha_decay_only" in block


# ── 结构守卫：防止那两行被改回去 ────────────────


def _retrieve_calls(func: ast.AST) -> list[ast.Call]:
    return [
        node
        for node in ast.walk(func)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "retrieve_by_tier"
    ]


def test_every_tier_retrieval_in_build_injection_passes_agent_profile():
    """``build_injection`` 里每一处 ``retrieve_by_tier`` 都必须带 ``agent_profile``.

    「函数存在 / 参数有默认值」挡不住回归 —— 漏传时后端会静默走
    ``(user_id=? OR scope='agent')`` 分支。这里直接盯调用点。
    """
    tree = ast.parse(INJECTOR_SRC.read_text(encoding="utf-8"))
    build = next(
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "build_injection"
    )

    calls = _retrieve_calls(build)
    assert len(calls) >= 3, f"build_injection 里应有三段 tier 检索，实际 {len(calls)} 处"
    missing = [
        call.lineno
        for call in calls
        if "agent_profile" not in {kw.arg for kw in call.keywords}
    ]
    assert missing == [], f"injector.py 第 {missing} 行的 retrieve_by_tier 漏传 agent_profile"
