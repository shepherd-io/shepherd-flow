"""remember 工具契约测试 · remember tool contract.

覆盖设计文档 docs/design/memory-write-channel.md §3 的**必测**七条：

1. add 成功：返回值含 id + predicate；内容可读回
2. 落库字段逐项断言（scope / tier / source / agent_profile / decay_stopped_at / is_shared）
3. 幂等：二次 add ⇒ 旧条 archived、新条 active、active 计数 == 1、返回值标明「替换」
4. confidence 越界（1.5 / -0.1）⇒ 拒绝且**不落库**
5. content 超 500 ⇒ 截断 + 返回值说明
6. 后端为 None ⇒ 明确错误文字、不抛异常
7. 跨实例隔离：A 写的条，用 agent_profile='B' 取不到

用真实 ``ImprintBackend`` + 临时库；路径一律走 ``paths.get_memory_db_path()``
（经 ``SHEPHERD_DB_PATH`` 钉到临时目录），**不手拼** ``~/.shepherd``。
"""

from __future__ import annotations

import sqlite3

import pytest

from shepherd.memory_backend import ImprintBackend
from shepherd.paths import get_memory_db_path
from shepherd.tools.remember import CONTENT_LIMIT, create_remember_tool

AGENT_A = "agent-a"
AGENT_B = "agent-b"
PREDICATE = "deploy_target"
CONTENT = "staging 走 k8s，生产走裸机 —— 别搞反"


# ── fixtures ────────────────────────────────────

@pytest.fixture
def memory_db(tmp_path, monkeypatch) -> str:
    """临时 ``memory.db`` 路径，钉在 ``SHEPHERD_DB_PATH`` 上。

    被测代码（以及测试的自校验）都经 ``paths.get_memory_db_path()`` 取路径 ⇒
    这里设的环境变量就是它们该落的库，绝不碰生产实例。
    """
    path = str(tmp_path / "memory.db")
    monkeypatch.setenv("SHEPHERD_DB_PATH", path)
    return path


@pytest.fixture
def backend(memory_db) -> ImprintBackend:
    """真实 ImprintBackend，库路径走统一出口。"""
    return ImprintBackend(db_path=get_memory_db_path())


def _handler_of(backend, agent_profile: str):
    return create_remember_tool(lambda: backend, agent_profile)["handler"]


def _raw_rows(memory_db: str, where: str, args: tuple = ()) -> list[sqlite3.Row]:
    with sqlite3.connect(memory_db) as conn:
        conn.row_factory = sqlite3.Row
        return conn.execute(
            f"SELECT * FROM memories WHERE {where}", args,
        ).fetchall()


def _active_count(memory_db: str, predicate: str, agent_profile: str) -> int:
    rows = _raw_rows(
        memory_db,
        "predicate = ? AND agent_profile = ? AND status = 'active'",
        (predicate, agent_profile),
    )
    return len(rows)


# ── 1. add 成功 ─────────────────────────────────

async def test_add_success_returns_id_and_reads_back(backend, memory_db):
    handler = _handler_of(backend, AGENT_A)

    out = await handler("add", PREDICATE, CONTENT)

    assert "已新增" in out, out
    assert PREDICATE in out, out
    assert "id=" in out, out

    rows = _raw_rows(memory_db, "predicate = ? AND agent_profile = ?", (PREDICATE, AGENT_A))
    assert len(rows) == 1
    assert f"id={rows[0]['id']}" in out, "返回值里的 id 应与落库行一致"

    # 内容可读回（经 backend 抽象，不绕开）
    got = await backend.retrieve_by_tier(None, "long_term", agent_profile=AGENT_A)
    assert [r.object for r in got] == [CONTENT]


# ── 2. 落库字段逐项断言 ─────────────────────────

async def test_stored_fields_match_contract(backend, memory_db):
    handler = _handler_of(backend, AGENT_A)

    await handler("add", PREDICATE, CONTENT)

    rows = _raw_rows(memory_db, "predicate = ?", (PREDICATE,))
    assert len(rows) == 1
    row = rows[0]

    assert row["scope"] == "agent"
    assert row["user_id"] is None
    assert row["agent_profile"] == AGENT_A
    assert row["source"] == "agent"
    assert row["category"] == "lesson"
    assert row["tier"] == "long_term"
    assert row["decay_stopped_at"], "decay_stopped_at 必须非空（锁衰减）"
    assert row["is_shared"] == 0
    assert row["predicate"] == PREDICATE
    assert row["object"] == CONTENT
    assert row["confidence"] == pytest.approx(0.9)
    assert row["status"] == "active"


# ── 3. 幂等：二次 add 替换旧条 ──────────────────

async def test_idempotent_replace_archives_old(backend, memory_db):
    handler = _handler_of(backend, AGENT_A)

    out1 = await handler("add", PREDICATE, "旧结论")
    assert "已新增" in out1, out1
    old_id = _raw_rows(memory_db, "status = 'active'", ())[0]["id"]

    out2 = await handler("add", PREDICATE, "新结论")

    assert "已替换" in out2, out2
    assert f"id={old_id}" in out2, "返回值应标明被归档的旧条 id"

    # 旧条 archived、新条 active、active 计数 == 1
    assert _active_count(memory_db, PREDICATE, AGENT_A) == 1
    all_rows = _raw_rows(memory_db, "predicate = ?", (PREDICATE,))
    assert len(all_rows) == 2, "旧条应留痕（归档，不物理删除）"

    old_row = [r for r in all_rows if r["id"] == old_id][0]
    assert old_row["status"] == "archived"

    active = [r for r in all_rows if r["status"] == "active"][0]
    assert active["object"] == "新结论"


# ── 4. confidence 越界 ⇒ 拒绝且不落库 ────────────

@pytest.mark.parametrize("bad", [1.5, -0.1])
async def test_confidence_out_of_range_rejected(backend, memory_db, bad):
    handler = _handler_of(backend, AGENT_A)

    out = await handler("add", PREDICATE, CONTENT, confidence=bad)

    assert "越界" in out, out
    assert _raw_rows(memory_db, "1=1", ()) == [], "拒绝时不得落库"


# ── 5. content 超长 ⇒ 截断 + 返回值说明 ─────────

async def test_content_truncated_with_notice(backend, memory_db):
    handler = _handler_of(backend, AGENT_A)
    long_content = "字" * (CONTENT_LIMIT + 200)

    out = await handler("add", PREDICATE, long_content)

    assert "截断" in out, out
    rows = _raw_rows(memory_db, "predicate = ?", (PREDICATE,))
    assert len(rows[0]["object"]) == CONTENT_LIMIT
    assert rows[0]["object"] == long_content[:CONTENT_LIMIT]


# ── 6. 后端为 None ⇒ 明确错误、不抛异常 ──────────

async def test_backend_none_returns_error_not_raise():
    handler = create_remember_tool(lambda: None, AGENT_A)["handler"]

    out = await handler("add", PREDICATE, CONTENT)  # 不应抛异常

    assert "backend not initialized" in out, out


# ── 7. 跨实例隔离：A 写的条，B 取不到 ────────────

async def test_cross_agent_isolation(backend, memory_db):
    handler_a = _handler_of(backend, AGENT_A)

    await handler_a("add", PREDICATE, "A 自己的经验")

    # B 的视角：同 predicate / 同 tier，但 agent_profile='B' ⇒ 取不到 A 的条
    got_b = await backend.retrieve_by_tier(None, "long_term", agent_profile=AGENT_B)
    assert got_b == []

    # 反向确认：A 自己能看到
    got_a = await backend.retrieve_by_tier(None, "long_term", agent_profile=AGENT_A)
    assert [r.object for r in got_a] == ["A 自己的经验"]

    # B 写自己的同名 predicate ⇒ 与 A 互不影响
    handler_b = _handler_of(backend, AGENT_B)
    await handler_b("add", PREDICATE, "B 自己的经验")
    assert _active_count(memory_db, PREDICATE, AGENT_A) == 1
    assert _active_count(memory_db, PREDICATE, AGENT_B) == 1
