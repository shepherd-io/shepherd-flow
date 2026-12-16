"""注入上限与截断信号 · Injection limits & truncation signal.

Design: docs/design/memory-write-channel.md §5.1（默认上限 8/段 · 块尾「另有 N 条未注入」）

钉住五件事：

1. 默认 ``own_long_term`` = 8（此前硬编码 3）：12 条自有长期 → 注入 8 条 + 精确剩余 4
2. 四段（短期 / 衰减 / 共享长期 / 自有长期）各自都带截断信号，且 N 是**精确剩余条数**
3. 条数**刚好等于**上限时**不出现**「另有 … 条未注入」行（不虚报截断）
4. 配置抬高上限后，注入条数与 N 同步变化（数量来自配置，不是代码字面量）
5. 计数与检索复用同一过滤条件（别人的记忆不计进本实例总量）

用真实 ``ImprintBackend`` + 临时库；不碰生产实例。
"""

from __future__ import annotations

import copy

import pytest

from shepherd.config_loader import DEFAULT_CONFIG, load_profile_config
from shepherd.context.injection_config import resolve_injection_limits
from shepherd.context.injector import MemoryInjector
from shepherd.memory_backend import ImprintBackend, MemoryRecord

AGENT_A = "agent-alpha"
AGENT_B = "agent-beta"
USER = "ou_trunc_user"


# ── fixtures ────────────────────────────────────


@pytest.fixture
def backend(tmp_path) -> ImprintBackend:
    return ImprintBackend(str(tmp_path / "memory.db"))


def _record(
    predicate: str,
    obj: str,
    tier: str,
    *,
    agent: str = AGENT_A,
    shared: bool = False,
    confidence: float = 0.9,
) -> MemoryRecord:
    return MemoryRecord(
        scope="agent",
        user_id=None,
        agent_profile=agent,
        category="fact",
        predicate=predicate,
        object=obj,
        confidence=confidence,
        source="observed",
        tier=tier,
        is_shared=shared,
    )


async def _seed_tier(backend: ImprintBackend, tier: str, count: int, *, shared: bool = False,
                     agent: str = AGENT_A) -> None:
    for i in range(count):
        await backend.store(_record(
            f"{tier}_p{i}", f"{tier}_v{i}", tier, shared=shared, agent=agent,
            confidence=0.9 - i * 0.001,
        ))


def _block_for(block: str, title_fragment: str) -> str:
    """取出某个 tier 的块（从标题行到下一个 ``## `` 之前）。"""
    sections = block.split("\n\n")
    for section in sections:
        if title_fragment in section:
            return section
    return ""


def _bullet_count(section: str) -> int:
    return sum(1 for line in section.splitlines() if line.startswith("- "))


# ── 1. 默认自有长期 = 8 条 ──────────────────────


@pytest.mark.asyncio
async def test_default_own_long_injects_eight_and_reports_exact_remainder(backend):
    await _seed_tier(backend, "long_term", 12)

    block = await MemoryInjector(backend).build_injection(USER, AGENT_A)
    own = _block_for(block, "自有长期记忆")

    assert own, block
    assert _bullet_count(own) == 8
    assert "另有 4 条未注入" in own


# ── 2. 四段各自的截断信号 + 精确 N ──────────────


@pytest.mark.asyncio
async def test_short_term_truncation_reports_exact_remainder(backend):
    await _seed_tier(backend, "short_term", 10)

    block = await MemoryInjector(backend).build_injection(USER, AGENT_A)
    short = _block_for(block, "短期记忆")

    assert _bullet_count(short) == 3
    assert "另有 7 条未注入" in short


@pytest.mark.asyncio
async def test_decay_truncation_reports_exact_remainder(backend):
    await _seed_tier(backend, "decay", 5)

    block = await MemoryInjector(backend).build_injection(USER, AGENT_A)
    decay = _block_for(block, "衰减记忆")

    assert _bullet_count(decay) == 3
    assert "另有 2 条未注入" in decay


@pytest.mark.asyncio
async def test_shared_long_term_truncation_reports_exact_remainder(backend):
    await _seed_tier(backend, "long_term", 7, shared=True, agent=AGENT_B)
    await _seed_tier(backend, "long_term", 1)  # 自有长期 1 条（不截断）

    block = await MemoryInjector(backend).build_injection(USER, AGENT_A)
    shared = _block_for(block, "共享长期记忆")
    own = _block_for(block, "自有长期记忆")

    assert _bullet_count(shared) == 5
    assert "另有 2 条未注入" in shared
    assert _bullet_count(own) == 1
    assert "未注入" not in own


# ── 3. 刚好等于上限 ⇒ 无截断提示 ────────────────


@pytest.mark.asyncio
async def test_exactly_at_limit_has_no_truncation_line(backend):
    await _seed_tier(backend, "long_term", 8)
    await _seed_tier(backend, "short_term", 3)
    await _seed_tier(backend, "decay", 3)
    # 共享条目挂在另一个实例上：共享长期段跨实例可见，但「自有长期」按 agent_profile 收窄
    await _seed_tier(backend, "long_term", 5, shared=True, agent=AGENT_B)

    block = await MemoryInjector(backend).build_injection(USER, AGENT_A)

    assert _bullet_count(_block_for(block, "自有长期记忆")) == 8
    assert _bullet_count(_block_for(block, "短期记忆")) == 3
    assert _bullet_count(_block_for(block, "衰减记忆")) == 3
    assert _bullet_count(_block_for(block, "共享长期记忆")) == 5
    assert "未注入" not in block


# ── 4. 配置抬高上限 ⇒ 注入条数与 N 同步变化 ─────


@pytest.mark.asyncio
async def test_raising_limit_from_shared_yaml_changes_injected_and_remainder(backend, tmp_path):
    """数量来自 ``memory.injection.*``（shared.yaml 实例层）：上限 10 ⇒ 注入 10 剩 2。"""
    base = tmp_path / "shepherd_home"
    (base / "profiles" / AGENT_A).mkdir(parents=True)
    (base / "shared.yaml").write_text(
        "memory:\n  injection:\n    own_long_term: 10\n", encoding="utf-8",
    )
    (base / "profiles" / AGENT_A / "profile.yaml").write_text("{}\n", encoding="utf-8")

    merged = load_profile_config(AGENT_A, str(base))
    limits = resolve_injection_limits(merged)
    assert limits.own_long_term == 10

    await _seed_tier(backend, "long_term", 12)
    block = await MemoryInjector(backend, limits=limits).build_injection(USER, AGENT_A)
    own = _block_for(block, "自有长期记忆")

    assert _bullet_count(own) == 10
    assert "另有 2 条未注入" in own


@pytest.mark.asyncio
async def test_tighter_limit_than_default_reports_new_remainder(backend):
    raw = copy.deepcopy(DEFAULT_CONFIG)
    raw["memory"]["injection"]["own_long_term"] = 4
    limits = resolve_injection_limits(raw)

    await _seed_tier(backend, "long_term", 12)
    block = await MemoryInjector(backend, limits=limits).build_injection(USER, AGENT_A)
    own = _block_for(block, "自有长期记忆")

    assert _bullet_count(own) == 4
    assert "另有 8 条未注入" in own


# ── 5. 计数复用同一过滤条件（实例隔离）──────────


@pytest.mark.asyncio
async def test_truncation_count_respects_agent_profile_isolation(backend):
    """B 的长期记忆不能计进 A 的总数（否则 N 会虚高）。"""
    await _seed_tier(backend, "long_term", 10, agent=AGENT_A)
    await _seed_tier(backend, "long_term", 10, agent=AGENT_B)

    block = await MemoryInjector(backend).build_injection(USER, AGENT_A)
    own = _block_for(block, "自有长期记忆")

    assert _bullet_count(own) == 8
    assert "另有 2 条未注入" in own
    assert "long_term_v" in own
    assert "agent-beta" not in block
