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
import sqlite3

import pytest

from shepherd.config_loader import DEFAULT_CONFIG, load_profile_config
from shepherd.context.budget import TokenBudget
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


# ── 6. 截断指针行（M1b · 0.8.2）─────────────────


@pytest.mark.asyncio
async def test_pointer_line_appears_only_when_truncated(backend):
    """hidden > 0 ⇒ 块尾同时有「另有 N 条未注入」与 memory_search 指针句。"""
    await _seed_tier(backend, "long_term", 12)

    block = await MemoryInjector(backend).build_injection(USER, AGENT_A)
    own = _block_for(block, "自有长期记忆")

    assert "另有 4 条未注入" in own
    assert "memory_search(query=…)" in own
    # 指针句与旧句在同一行：旧 substring 断言继续成立
    assert "另有 4 条未注入 → 用 memory_search(query=…) 检索" in own


@pytest.mark.asyncio
async def test_no_pointer_line_when_not_truncated(backend):
    """hidden == 0（含恰好等于上限）⇒ 不出现指针句，块字节与改动前一致。"""
    await _seed_tier(backend, "long_term", 8)
    await _seed_tier(backend, "short_term", 3)
    await _seed_tier(backend, "decay", 3)
    await _seed_tier(backend, "long_term", 5, shared=True, agent=AGENT_B)

    block = await MemoryInjector(backend).build_injection(USER, AGENT_A)

    assert "memory_search" not in block
    assert "未注入" not in block
    # 逐字节快照：无截断的块就是「标题 + 条目」，没有多出来的行
    own = _block_for(block, "自有长期记忆")
    lines = own.splitlines()
    assert lines[0].startswith("## ")
    assert all(line.startswith("- ") for line in lines[1:])
    assert len(lines) == 9  # 标题 + 8 条


@pytest.mark.asyncio
async def test_injection_block_is_byte_stable_and_does_not_touch(backend):
    """同一会话、记忆集合不变 ⇒ 连续两次 build_injection 逐字节相等；无写库。"""
    await _seed_tier(backend, "short_term", 5)
    await _seed_tier(backend, "long_term", 10)
    injector = MemoryInjector(backend)

    first = await injector.build_injection(USER, AGENT_A)
    second = await injector.build_injection(USER, AGENT_A)

    assert first == second
    assert first
    # 注入不 touch last_accessed（#535 的写手语义：只有显式使用才更新）
    with sqlite3.connect(backend.db_path) as conn:
        touched = conn.execute(
            "SELECT COUNT(*) FROM memories WHERE last_accessed IS NOT NULL"
        ).fetchone()[0]
    assert touched == 0


@pytest.mark.asyncio
async def test_worst_case_injection_block_stays_under_4000_tokens(backend):
    """预算守卫：条数上限 × 500 字符 object 的最坏块 ≤ 4000 tokens（estimate_tokens 口径）。"""
    await _seed_tier(backend, "short_term", 3)
    await _seed_tier(backend, "decay", 3)
    await _seed_tier(backend, "long_term", 5, shared=True, agent=AGENT_B)
    await _seed_tier(backend, "long_term", 8, agent=AGENT_A)
    # 把已写入的 object 全换成 500 字符的「最坏长度」
    with sqlite3.connect(backend.db_path) as conn:
        conn.execute("UPDATE memories SET object = ?", ("w" * 500,))
        conn.commit()

    block = await MemoryInjector(backend).build_injection(USER, AGENT_A)

    assert "另有" not in block  # 恰好等于上限，不截断
    assert len(block.splitlines()) >= 19
    assert TokenBudget.estimate_tokens(block) <= 4000


# ── 6. 排序回退键：last_accessed → updated_at → id（#535）──────────────────


def _own_predicates(block: str) -> list[str]:
    """按出现顺序抽出「自有长期记忆」段里的 predicate."""
    own = _block_for(block, "自有长期记忆")
    return [line.split("**")[1] for line in own.splitlines() if line.startswith("- **")]


@pytest.mark.asyncio
async def test_own_long_order_uses_last_accessed_fallback_and_is_byte_stable(backend):
    """同 confidence/evidence ⇒ ``COALESCE(last_accessed, updated_at) DESC`` 再 ``id DESC``.

    - 回退键：``last_accessed`` 有值就只看它（不看更新的 ``updated_at``）；
      为 NULL 才回退 ``updated_at``；两者相同 ⇒ ``id DESC`` 兜底。
    - 排序**不读 now** ⇒ 连续两次 ``build_injection`` 逐字节相等。
    - 注入是纯读：已写入的 ``last_accessed`` 值不被刷新（含 NULL）。
    """
    old_seen = await backend.store(_record("ord_old_seen", "v1", "long_term", confidence=0.8))
    mid_seen = await backend.store(_record("ord_mid_seen", "v2", "long_term", confidence=0.8))
    never = await backend.store(_record("ord_never", "v3", "long_term", confidence=0.8))
    same = await backend.store(_record("ord_same", "v4", "long_term", confidence=0.8))
    stamps = {
        old_seen: ("2026-12-01 10:00:00", "2026-12-28 10:00:00"),
        mid_seen: ("2026-12-10 10:00:00", "2026-12-02 10:00:00"),
        never: (None, "2026-12-25 10:00:00"),
        same: ("2026-12-10 10:00:00", "2026-12-02 10:00:00"),
    }
    with sqlite3.connect(backend.db_path) as conn:
        for rid, (accessed, updated) in stamps.items():
            conn.execute(
                "UPDATE memories SET last_accessed = ?, updated_at = ? WHERE id = ?",
                (accessed, updated, rid),
            )
        conn.commit()

    injector = MemoryInjector(backend)
    first = await injector.build_injection(USER, AGENT_A)
    second = await injector.build_injection(USER, AGENT_A)

    assert first == second                                     # 逐字节稳定
    assert _own_predicates(first) == [
        "ord_never", "ord_same", "ord_mid_seen", "ord_old_seen",
    ]

    with sqlite3.connect(backend.db_path) as conn:
        after = {
            rid: conn.execute(
                "SELECT last_accessed FROM memories WHERE id = ?", (rid,)
            ).fetchone()[0]
            for rid in stamps
        }
    assert after == {rid: accessed for rid, (accessed, _) in stamps.items()}
