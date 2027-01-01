"""0.9.0 M8 · lineage 级联与 fact 关系（#538-c）测试。

设计 · Design: docs/design/memory-retrieval-governance.md §3.5 / §7.14

覆盖：
- lineage 边读写：`derived_from` / `supersedes` / `contradicts` / `relates_to` 四类；
  拒绝自环、反向成环（含跨 relation）、跨 profile；幂等；`list_memory_links` 读回；
- 级联：父行因 `expired` / `superseded` 归档 ⇒ 只归档 `category='pattern'` 且全部
  `derived_from` 父行非 active 的子行（reason `parent_expired` / `parent_superseded`）；
  用户经验不级联；多父 / 部分活跃不归档；多跳 + visited 防环；单条失败不阻塞；
  其余归档原因（`decay_bottom` / `capacity_overflow` / `manual`）**不**触发级联；
- 归档不物理删除：`memory_archive` 副本 + `archived_reason`，`memory_links` 边保留；
- 重复执行幂等（第二轮 0 条）；
- `remember` 替换旧条（`supersedes`）→ 触发级联（reason `parent_superseded`）；
- `fact_store related/history` 能读到边（含归档副本 + lineage）。
"""

from __future__ import annotations

import sqlite3
from typing import Any, Optional

import pytest

from shepherd.memory import lineage as lineage_mod
from shepherd.memory.lineage import (
    PARENT_EXPIRED,
    PARENT_SUPERSEDED,
    LineageCascadeResult,
    cascade_from_parent,
    cascade_from_parents,
    child_reason_for,
)
from shepherd.memory_backend import ImprintBackend, MemoryRecord
from shepherd.tools import fact_store as FS
from shepherd.tools.remember import create_remember_tool

AGENT_A = "agent-alpha"
AGENT_B = "agent-beta"


@pytest.fixture
def db_path(tmp_path) -> str:
    return str(tmp_path / "memory.db")


@pytest.fixture
def backend(db_path) -> ImprintBackend:
    return ImprintBackend(db_path=db_path)


def _conn(db_path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    return conn


def _rows(db_path: str, sql: str, params: tuple = ()) -> list[dict]:
    conn = _conn(db_path)
    try:
        return [dict(r) for r in conn.execute(sql, params).fetchall()]
    finally:
        conn.close()


async def _add(
    backend: ImprintBackend,
    *,
    predicate: str = "deploy.step",
    obj: str = "ok",
    profile: str = AGENT_A,
    category: str = "fact",
    tier: str = "short_term",
    source: str = "stated",
    scope: str = "agent",
    user_id: Optional[str] = None,
    confidence: float = 0.7,
) -> int:
    return await backend.store(MemoryRecord(
        scope=scope,
        user_id=user_id,
        agent_profile=profile,
        category=category,
        predicate=predicate,
        object=obj,
        confidence=confidence,
        source=source,
        tier=tier,
    ))


async def _add_pattern(backend: ImprintBackend, *, profile: str = AGENT_A, root: str = "deploy") -> int:
    """curator pattern 行（category='pattern' · source='curator' · long_term）。"""
    return await _add(
        backend,
        predicate=f"pattern.fact.{root}",
        obj="归纳 · 3 条观测：a；b；c",
        profile=profile,
        category="pattern",
        tier="long_term",
        source="curator",
    )


def _archive_rows(db_path: str, original_id: Optional[int] = None) -> list[dict]:
    if original_id is None:
        return _rows(db_path, "SELECT * FROM memory_archive ORDER BY id")
    return _rows(
        db_path,
        "SELECT * FROM memory_archive WHERE original_id = ? ORDER BY id",
        (original_id,),
    )


# ══════════════════════════════════════════════════════════════════════
# ① lineage 边读写：四类边 / 自环 / 成环 / 跨 profile / 幂等 / 读回
# ══════════════════════════════════════════════════════════════════════


async def test_all_four_relations_are_writable_and_readable(backend, db_path):
    ids = [await _add(backend, predicate=f"p{i}", obj=f"o{i}") for i in range(5)]
    for relation, parent in zip(
        ("derived_from", "supersedes", "contradicts", "relates_to"), ids[1:],
    ):
        assert await backend.add_memory_link(ids[0], parent, relation) is True

    edges = await backend.list_memory_links(ids[0])
    assert sorted(e["relation"] for e in edges) == [
        "contradicts", "derived_from", "relates_to", "supersedes",
    ]
    assert all(e["child_id"] == ids[0] for e in edges)
    assert len(await backend.list_memory_links()) == 4
    # 反向读（以 parent 视角也能读到同一条边）
    assert [e["child_id"] for e in await backend.list_memory_links(ids[1])] == [ids[0]]


async def test_invalid_relation_and_self_link_are_refused(backend):
    a = await _add(backend, predicate="p1", obj="a")
    assert await backend.add_memory_link(a, a, "derived_from") is False, "拒绝自环"
    assert await backend.add_memory_link(a, a, "relates_to") is False, "拒绝自环（任意边类型）"
    other = await _add(backend, predicate="p2", obj="b")
    assert await backend.add_memory_link(a, other, "bogus") is False, "拒绝非法 relation"
    assert await backend.list_memory_links() == []


async def test_reverse_cycle_is_refused_across_relations(backend):
    a = await _add(backend, predicate="p1", obj="a")
    b = await _add(backend, predicate="p2", obj="b")
    c = await _add(backend, predicate="p3", obj="c")
    assert await backend.add_memory_link(a, b, "supersedes") is True
    assert await backend.add_memory_link(b, c, "relates_to") is True
    # 反向成环：c → a 会让 a→b→c→a 成环（跨 relation）
    assert await backend.add_memory_link(c, a, "contradicts") is False
    assert await backend.add_memory_link(b, a, "relates_to") is False
    # 合法的非环边仍可写（d → b；b 尚未指向 d）
    d = await _add(backend, predicate="p4", obj="d")
    assert await backend.add_memory_link(d, b, "contradicts") is True
    assert len(await backend.list_memory_links()) == 3


async def test_link_is_idempotent(backend):
    a = await _add(backend, predicate="p1", obj="a")
    b = await _add(backend, predicate="p2", obj="b")
    assert await backend.add_memory_link(a, b, "derived_from") is True
    assert await backend.add_memory_link(a, b, "derived_from") is True
    assert len(await backend.list_memory_links()) == 1


async def test_cross_profile_link_is_refused(backend, db_path):
    a = await _add(backend, predicate="p1", obj="a", profile=AGENT_A)
    b = await _add(backend, predicate="p2", obj="b", profile=AGENT_B)
    assert await backend.add_memory_link(a, b, "relates_to") is False, "跨 profile 禁止"
    assert await backend.add_memory_link(b, a, "derived_from") is False
    assert await backend.list_memory_links() == []
    # 同 profile 正常
    a2 = await _add(backend, predicate="p3", obj="c", profile=AGENT_A)
    assert await backend.add_memory_link(a2, a, "relates_to") is True
    # 已归档到 memory_archive 的端点仍按归属判定
    await backend.archive_to_external(b, "manual")
    a3 = await _add(backend, predicate="p4", obj="d", profile=AGENT_A)
    assert await backend.add_memory_link(a3, b, "relates_to") is False
    assert len(await backend.list_memory_links()) == 1


async def test_unknown_endpoints_keep_legacy_behaviour(backend):
    """归属不可确认（端点不存在）⇒ 不新增拒绝（历史调用 / 既有单测以裸 id 写边）。"""
    assert await backend.add_memory_link(9001, 9002, "relates_to") is True
    assert len(await backend.list_memory_links()) == 1


# ══════════════════════════════════════════════════════════════════════
# ② expired 级联：pattern 级联 / 用户经验不级联 / 多父 / 幂等
# ══════════════════════════════════════════════════════════════════════


async def test_expired_parent_cascades_pattern_child(backend, db_path):
    obs = await _add(backend, predicate="deploy.step", obj="a")
    pattern = await _add_pattern(backend)
    assert await backend.add_memory_link(pattern, obs, "derived_from") is True

    result = await backend.archive_to_external(obs, "expired")
    assert isinstance(result, LineageCascadeResult)
    assert result.archived == 1 and result.archived_ids == [pattern]
    assert result.errors == []

    # 子行移出 memories，归档副本带 reason=parent_expired（不物理删除）
    assert _rows(db_path, "SELECT id FROM memories WHERE id = ?", (pattern,)) == []
    copies = _archive_rows(db_path, pattern)
    assert [c["archived_reason"] for c in copies] == [PARENT_EXPIRED]
    # 边保留（归档不删边）
    edges = await backend.list_memory_links(pattern)
    assert [(e["child_id"], e["parent_id"], e["relation"]) for e in edges] == [
        (pattern, obs, "derived_from"),
    ]


async def test_user_experience_is_not_cascaded(backend, db_path):
    obs = await _add(backend, predicate="deploy.step", obj="a")
    lesson = await _add(
        backend, predicate="deploy.rule", obj="用户直接写下的经验",
        category="lesson", tier="long_term", source="agent",
    )
    assert await backend.add_memory_link(lesson, obs, "derived_from") is True

    result = await backend.archive_to_external(obs, "expired")
    assert result.archived == 0
    assert result.skipped_non_pattern == 1
    rows = _rows(db_path, "SELECT status FROM memories WHERE id = ?", (lesson,))
    assert rows == [{"status": "active"}], "用户经验（非 pattern）不因父过期自动归档"
    assert _archive_rows(db_path, lesson) == []
    # 边仍保留
    assert len(await backend.list_memory_links(lesson)) == 1


async def test_multi_parent_partial_active_is_not_cascaded(backend, db_path):
    p1 = await _add(backend, predicate="deploy.a", obj="1")
    p2 = await _add(backend, predicate="deploy.b", obj="2")
    pattern = await _add_pattern(backend)
    await backend.add_memory_link(pattern, p1, "derived_from")
    await backend.add_memory_link(pattern, p2, "derived_from")

    first = await backend.archive_to_external(p1, "expired")
    assert first.archived == 0 and first.skipped_active_parents == 1
    assert _rows(db_path, "SELECT status FROM memories WHERE id = ?", (pattern,)) == [
        {"status": "active"},
    ], "还有 active 的 derived_from 父行 ⇒ 不归档"

    second = await backend.archive_to_external(p2, "expired")
    assert second.archived == 1 and second.archived_ids == [pattern]
    assert [c["archived_reason"] for c in _archive_rows(db_path, pattern)] == [PARENT_EXPIRED]


async def test_supersedes_edge_also_triggers_cascade(backend, db_path):
    old = await _add(backend, predicate="deploy.step", obj="旧")
    pattern = await _add_pattern(backend)
    assert await backend.add_memory_link(pattern, old, "supersedes") is True
    result = await backend.archive_to_external(old, "expired")
    assert result.archived == 1 and result.archived_ids == [pattern]


async def test_other_archive_reasons_do_not_cascade(backend, db_path):
    for reason in ("decay_bottom", "capacity_overflow", "manual"):
        obs = await _add(backend, predicate=f"deploy.{reason}", obj="a")
        pattern = await _add_pattern(backend, root=reason)
        await backend.add_memory_link(pattern, obs, "derived_from")
        result = await backend.archive_to_external(obs, reason)
        assert result is None, f"{reason} 不是 lineage 级联的触发原因"
        rows = _rows(db_path, "SELECT status FROM memories WHERE id = ?", (pattern,))
        assert rows == [{"status": "active"}]
        await backend.archive_to_external(pattern, "manual")  # 清场，避免干扰下一个 reason


async def test_cascade_on_still_active_parent_is_refused(backend, db_path):
    obs = await _add(backend, predicate="deploy.step", obj="a")
    pattern = await _add_pattern(backend)
    await backend.add_memory_link(pattern, obs, "derived_from")
    with pytest.raises(ValueError):
        await cascade_from_parent(db_path, obs, parent_reason="expired", backend=backend)
    # 误用被拒 ⇒ 子行原样
    assert _rows(db_path, "SELECT status FROM memories WHERE id = ?", (pattern,)) == [
        {"status": "active"},
    ]


async def test_cascade_repeat_after_archive_is_noop(backend, db_path):
    obs = await _add(backend, predicate="deploy.step", obj="a")
    pattern = await _add_pattern(backend)
    await backend.add_memory_link(pattern, obs, "derived_from")
    await backend.archive_to_external(obs, "expired")

    again = await cascade_from_parent(
        db_path, obs, parent_reason="expired", backend=backend,
    )
    assert again.archived == 0 and again.errors == []
    assert len(_archive_rows(db_path, pattern)) == 1


async def test_multi_hop_cascade_with_visited_guard(backend, db_path):
    obs = await _add(backend, predicate="deploy.step", obj="a")
    p1 = await _add_pattern(backend, root="one")
    p2 = await _add_pattern(backend, root="two")
    await backend.add_memory_link(p1, obs, "derived_from")
    await backend.add_memory_link(p2, p1, "derived_from")

    result = await backend.archive_to_external(obs, "expired")
    assert result.archived == 2
    assert sorted(result.archived_ids) == sorted([p1, p2])
    assert [c["archived_reason"] for c in _archive_rows(db_path, p1)] == [PARENT_EXPIRED]
    assert [c["archived_reason"] for c in _archive_rows(db_path, p2)] == [PARENT_EXPIRED]


async def test_multi_hop_waits_for_all_parents(backend, db_path):
    """菱形多父：子行的最后一个 active 父行被级联归档后，同一次遍历里仍要再评估并归档它。"""
    x = await _add(backend, predicate="deploy.step", obj="a")
    p1 = await _add_pattern(backend, root="one")
    child = await _add_pattern(backend, root="shared")   # id 早于 p2 ⇒ 先被评估
    p2 = await _add_pattern(backend, root="two")
    assert x < p1 < child < p2
    await backend.add_memory_link(p1, x, "derived_from")
    await backend.add_memory_link(p2, p1, "derived_from")
    await backend.add_memory_link(child, p1, "derived_from")
    await backend.add_memory_link(child, p2, "derived_from")

    result = await backend.archive_to_external(x, "expired")
    assert result.archived == 3
    assert sorted(result.archived_ids) == sorted([p1, child, p2])
    assert result.skipped_active_parents == 0
    for cid in (p1, child, p2):
        assert [c["archived_reason"] for c in _archive_rows(db_path, cid)] == [PARENT_EXPIRED]


async def test_hand_written_cycle_does_not_loop(backend, db_path):
    """数据侧成环（绕过 API 直接写 SQL）⇒ visited 兜底，不死循环。"""
    a = await _add_pattern(backend, root="a")
    b = await _add_pattern(backend, root="b")
    conn = _conn(db_path)
    try:
        conn.execute(
            "INSERT INTO memory_links (child_id, parent_id, relation) VALUES (?, ?, 'derived_from')",
            (a, b),
        )
        conn.execute(
            "INSERT INTO memory_links (child_id, parent_id, relation) VALUES (?, ?, 'derived_from')",
            (b, a),
        )
        conn.commit()
    finally:
        conn.close()

    result = await backend.archive_to_external(a, "expired")
    # a 归档后 b 的所有 derived_from 父行（a）非 active ⇒ b 被级联；随后 a 已非 active 不再展开
    assert result.archived == 1 and result.archived_ids == [b]
    assert [c["archived_reason"] for c in _archive_rows(db_path, b)] == [PARENT_EXPIRED]


async def test_single_child_failure_does_not_block_others(backend, db_path, monkeypatch):
    obs = await _add(backend, predicate="deploy.step", obj="a")
    bad = await _add_pattern(backend, root="bad")
    good = await _add_pattern(backend, root="good")
    await backend.add_memory_link(bad, obs, "derived_from")
    await backend.add_memory_link(good, obs, "derived_from")

    real = backend.archive_to_external

    async def flaky(record_id, reason):
        if record_id == bad:
            raise sqlite3.OperationalError("boom")
        return await real(record_id, reason)

    monkeypatch.setattr(backend, "archive_to_external", flaky)
    await real(obs, "manual")  # 父行先归档（manual 不触发级联）
    result = await cascade_from_parent(
        db_path, obs, parent_reason="expired", backend=backend,
    )
    assert result.archived == 1 and result.archived_ids == [good]
    assert len(result.errors) == 1 and f"id={bad}" in result.errors[0]
    # bad 仍 active（失败未归档）
    assert _rows(db_path, "SELECT status FROM memories WHERE id = ?", (bad,)) == [
        {"status": "active"},
    ]


async def test_cascade_error_does_not_break_parent_archive(backend, db_path, monkeypatch):
    """级联整体异常：主归档照常提交，但级联错误**可观测**（不再吞成 ``None``）。

    ⚠️ 契约变更（0.9.3 快修）：旧行为是级联抛异常时 ``archive_to_external`` 返回
    ``None`` —— 与「这条路根本不触发级联（``decay_bottom`` 等）」长得一模一样，
    调用方（``sweep_expired`` / ``remember``）分不清「没级联」和「级联炸了」。
    现在返回带 ``errors`` 的 ``LineageCascadeResult``；「级联失败不阻塞主归档」的
    语义不变（父行照旧已归档、子行原样 active）。
    """
    obs = await _add(backend, predicate="deploy.step", obj="a")
    pattern = await _add_pattern(backend)
    await backend.add_memory_link(pattern, obs, "derived_from")

    async def boom(*a, **kw):
        raise RuntimeError("cascade exploded")

    monkeypatch.setattr(lineage_mod, "cascade_from_parent", boom)
    result = await backend.archive_to_external(obs, "expired")
    assert isinstance(result, LineageCascadeResult), "级联异常必须可观测，不得返回 None"
    assert result.archived == 0 and result.archived_ids == []
    assert len(result.errors) == 1
    assert "cascade expired failed" in result.errors[0]
    assert "cascade exploded" in result.errors[0]
    assert [c["archived_reason"] for c in _archive_rows(db_path, obs)] == ["expired"]
    assert _rows(db_path, "SELECT status FROM memories WHERE id = ?", (pattern,)) == [
        {"status": "active"},
    ]


async def test_cascade_from_parents_handles_multiple_parents(backend, db_path):
    obs1 = await _add(backend, predicate="deploy.a", obj="1")
    obs2 = await _add(backend, predicate="deploy.b", obj="2")
    p1 = await _add_pattern(backend, root="one")
    p2 = await _add_pattern(backend, root="two")
    await backend.add_memory_link(p1, obs1, "derived_from")
    await backend.add_memory_link(p2, obs2, "derived_from")
    await backend.archive_to_external(obs1, "manual")
    await backend.archive_to_external(obs2, "manual")

    # 999999 端点在库里不存在且非 active ⇒ 该父行不报错但不影响合法父行
    result = await cascade_from_parents(
        db_path, [obs1, obs2], parent_reason="expired", backend=backend,
    )
    assert result.archived == 2 and sorted(result.archived_ids) == sorted([p1, p2])


async def test_child_reason_mapping_is_strict(backend):
    assert child_reason_for("expired") == PARENT_EXPIRED
    assert child_reason_for("superseded") == PARENT_SUPERSEDED
    with pytest.raises(ValueError):
        child_reason_for("decay_bottom")


def test_cascade_reason_sets_stay_in_sync():
    """``memory_backend`` 的触发原因集合与 ``memory.lineage.CASCADE_REASON_FOR`` 同源。"""
    from shepherd import memory_backend as mb

    assert set(mb._CASCADE_ARCHIVE_REASONS) == set(lineage_mod.CASCADE_REASON_FOR)


# ══════════════════════════════════════════════════════════════════════
# ③ remember 替换旧条（supersedes）→ 级联 reason=parent_superseded
# ══════════════════════════════════════════════════════════════════════


async def test_remember_supersede_cascades_pattern_child(backend, db_path, monkeypatch):
    monkeypatch.setenv("SHEPHERD_HOME", str(db_path) + "-home")
    old = await _add(
        backend, predicate="deploy_style", obj="用 Helm", category="lesson",
        tier="long_term", source="agent", profile=AGENT_A,
    )
    pattern = await _add_pattern(backend, profile=AGENT_A)
    lesson = await _add(
        backend, predicate="other_lesson", obj="用户经验",
        category="lesson", tier="long_term", source="agent", profile=AGENT_A,
    )
    await backend.add_memory_link(pattern, old, "derived_from")
    await backend.add_memory_link(lesson, old, "derived_from")

    tool = create_remember_tool(lambda: backend, AGENT_A)
    out = await tool["handler"](action="add", predicate="deploy_style", content="用 Argo")

    assert "已替换" in out and "cascade_archived=1" in out
    # pattern 级联归档，reason=parent_superseded
    assert _rows(db_path, "SELECT id FROM memories WHERE id = ?", (pattern,)) == []
    assert [c["archived_reason"] for c in _archive_rows(db_path, pattern)] == [
        PARENT_SUPERSEDED,
    ]
    # 用户经验（非 pattern）仍在
    assert _rows(db_path, "SELECT status FROM memories WHERE id = ?", (lesson,)) == [
        {"status": "active"},
    ]
    # 旧条 status='archived'（原位归档，不删边）+ supersedes 边存在
    assert _rows(db_path, "SELECT status FROM memories WHERE id = ?", (old,)) == [
        {"status": "archived"},
    ]
    rels = {
        e["relation"] for e in await backend.list_memory_links(old)
    }
    assert rels == {"derived_from", "supersedes"}


# ══════════════════════════════════════════════════════════════════════
# ④ fact_store related / history 读得到边
# ══════════════════════════════════════════════════════════════════════


async def _call(tool: dict, **kwargs: Any) -> str:
    return await tool["handler"](**kwargs)


async def test_fact_store_related_and_history_read_lineage(backend, db_path):
    obs = await _add(backend, predicate="deploy.step", obj="a")
    pattern = await _add_pattern(backend)
    await backend.add_memory_link(pattern, obs, "derived_from")
    tool = FS.create_fact_store_tool(lambda: backend, AGENT_A)

    related = await _call(tool, action="related", fact_id=pattern)
    assert f"--derived_from--> parent id={obs}（status=active" in related, related

    # 级联归档后：history 仍能读到归档副本（reason=parent_expired）+ lineage 边
    await backend.archive_to_external(obs, "expired")
    history = await _call(tool, action="history", fact_id=pattern)
    assert "reason=parent_expired" in history, history
    assert "LINEAGE" in history and f"parent id={obs}" in history, history
    assert "已不在 memories" in history
