"""remember(action='forget') 与 add 归一化替换的契约测试 · #536 M2.

覆盖 docs/design/memory-write-channel.md §3.1 / §3.4 与
docs/design/memory-retrieval-governance.md §3.4.2 的必测项：

1. forget 只归档**自己**的 active 行（scope='agent' 与归属本 profile 的 scope='user'），
   跨 profile 的同名 predicate 行不受影响
2. 只归档、不物理删除（行仍在库里，status='archived'）；返回值含归档条数与 id 列表
3. 幂等：重复调用归档 0 条、ids=[]
4. 归一化命中：大小写 / 空白变体同样是同一条，落库原文不改写
5. forget 不需要 content，也不看 confidence（越界 confidence 不拦 forget）
6. add 归一化替换：变体 predicate 也归档旧条并写新条（对 agent / user 两条 scope 都生效）
7. schema / policy 同步：action enum == policy actions，required 不再含 content，
   两个动作都是安全写（不触发审批），防漂移守卫无违规

用真实 ``ImprintBackend`` + 临时库；路径一律走 ``paths.get_memory_db_path()``
（经 ``SHEPHERD_DB_PATH`` 钉到临时目录），**不碰生产实例**。
"""

from __future__ import annotations

import sqlite3

import pytest

from shepherd.memory_backend import ImprintBackend, MemoryRecord, norm
from shepherd.paths import get_memory_db_path
from shepherd.tools import tool_policy as TP
from shepherd.tools.remember import (
    REMEMBER_TOOL_DEF_TEMPLATE,
    create_remember_tool,
)
from shepherd.tools.tool_policy import CLASS_EXECUTE, RISK_SAFE_WRITE

AGENT_A = "agent-a"
AGENT_B = "agent-b"
PREDICATE = "deploy_target"
CONTENT = "staging 走 k8s，生产走裸机 —— 别搞反"
USER = "ou_user_1"


# ── fixtures ────────────────────────────────────


@pytest.fixture
def memory_db(tmp_path, monkeypatch) -> str:
    """临时 ``memory.db`` 路径，钉在 ``SHEPHERD_DB_PATH`` 上。"""
    path = str(tmp_path / "memory.db")
    monkeypatch.setenv("SHEPHERD_DB_PATH", path)
    return path


@pytest.fixture
def backend(memory_db) -> ImprintBackend:
    """真实 ImprintBackend，库路径走统一出口。"""
    return ImprintBackend(db_path=get_memory_db_path())


def _handler_of(backend, agent_profile: str):
    return create_remember_tool(lambda: backend, agent_profile)["handler"]


def _raw_rows(memory_db: str, where: str = "1=1", args: tuple = ()) -> list[sqlite3.Row]:
    with sqlite3.connect(memory_db) as conn:
        conn.row_factory = sqlite3.Row
        return conn.execute(
            f"SELECT * FROM memories WHERE {where} ORDER BY id", args,
        ).fetchall()


async def _seed(
    backend: ImprintBackend,
    *,
    predicate: str = PREDICATE,
    agent_profile: str = AGENT_A,
    scope: str = "agent",
    object_text: str = CONTENT,
    user_id: str | None = None,
    confidence: float = 0.9,
) -> int:
    """直接落一条 active 行（绕开 remember，用来摆多行 / 跨 profile / user scope 的局面）。"""
    record = MemoryRecord(
        scope=scope,
        user_id=user_id,
        agent_profile=agent_profile,
        source="agent",
        category="lesson",
        tier="long_term",
        predicate=predicate,
        object=object_text,
        confidence=confidence,
    )
    return await backend.store(record)


# ── 1. forget 归档自己的 active 行，返回条数与 id ────────────


async def test_forget_archives_own_active_rows_and_returns_ids(backend, memory_db):
    old_id = await _seed(backend, object_text="旧结论")
    handler = _handler_of(backend, AGENT_A)

    out = await handler("forget", PREDICATE)

    assert "已归档 1 条" in out, out
    assert f"ids=[{old_id}]" in out, out

    rows = _raw_rows(memory_db, "1=1")
    assert len(rows) == 1, "只归档不物理删除：行必须还在库里"
    assert rows[0]["id"] == old_id
    assert rows[0]["status"] == "archived"

    # 归档后本 profile 的 active 里不再有它
    assert await backend.find_active_by_agent_predicate(PREDICATE, AGENT_A) == []


async def test_forget_archives_user_scope_rows_owned_by_this_profile(backend, memory_db):
    """``scope='user'`` 中归属该 profile 的行同样被归档（§3.1）。"""
    user_own = await _seed(backend, scope="user", user_id=USER)
    user_other = await _seed(backend, scope="user", user_id=USER, agent_profile=AGENT_B)
    handler = _handler_of(backend, AGENT_A)

    out = await handler("forget", PREDICATE)

    assert "已归档 1 条" in out, out
    assert f"ids=[{user_own}]" in out, out
    rows = {r["id"]: r for r in _raw_rows(memory_db, "1=1")}
    assert rows[user_own]["status"] == "archived"
    assert rows[user_other]["status"] == "active", "别的 profile 的 user 行不能碰"


async def test_forget_archives_every_matching_row_of_this_profile(backend, memory_db):
    """同一 profile 同 predicate 的多条 active（历史遗留）全部归档，不被 limit=10 截断。"""
    ids = [await _seed(backend, object_text=f"旧结论 {i}") for i in range(12)]
    handler = _handler_of(backend, AGENT_A)

    out = await handler("forget", PREDICATE)

    assert "已归档 12 条" in out, out
    archived = [r for r in _raw_rows(memory_db, "status = 'archived'") if r["id"] in ids]
    assert len(archived) == 12


# ── 2. 跨 profile 隔离 ─────────────────────────────────────


async def test_forget_does_not_cross_profiles(backend, memory_db):
    mine = await _seed(backend, agent_profile=AGENT_A, object_text="A 的经验")
    theirs = await _seed(backend, agent_profile=AGENT_B, object_text="B 的经验")
    other_predicate = await _seed(backend, predicate="other_key")
    handler = _handler_of(backend, AGENT_A)

    out = await handler("forget", PREDICATE)

    assert "已归档 1 条" in out, out
    assert f"ids=[{mine}]" in out, out
    rows = {r["id"]: r for r in _raw_rows(memory_db, "1=1")}
    assert rows[mine]["status"] == "archived"
    assert rows[theirs]["status"] == "active", "forget 不得跨 profile"
    assert rows[other_predicate]["status"] == "active", "别的 predicate 不受影响"

    # B 的 active 计数不变（B 自己的同名为 active）
    assert len(await backend.find_active_by_agent_predicate(PREDICATE, AGENT_B)) == 1


# ── 3. 幂等 ───────────────────────────────────────────────


async def test_forget_is_idempotent_and_reports_zero(backend, memory_db):
    await _seed(backend)
    handler = _handler_of(backend, AGENT_A)

    first = await handler("forget", PREDICATE)
    second = await handler("forget", PREDICATE)

    assert "已归档 1 条" in first, first
    assert "已归档 0 条" in second, second
    assert "ids=[]" in second, second
    assert len(_raw_rows(memory_db, "status = 'active'")) == 0


async def test_forget_with_no_match_is_zero_not_error(backend, memory_db):
    handler = _handler_of(backend, AGENT_A)

    out = await handler("forget", "never_written")

    assert "❌" not in out, out
    assert "已归档 0 条" in out, out
    assert _raw_rows(memory_db, "1=1") == []


# ── 4. 归一化命中，原文不改写 ───────────────────────────────


async def test_forget_matches_normalised_predicate_variants(backend, memory_db):
    stored_predicate = "  Deploy_Target  "
    row_id = await _seed(backend, predicate=stored_predicate)
    handler = _handler_of(backend, AGENT_A)

    out = await handler("forget", "deploy_target")

    assert "已归档 1 条" in out, out
    assert f"ids=[{row_id}]" in out, out
    row = _raw_rows(memory_db, "id = ?", (row_id,))[0]
    assert row["status"] == "archived"
    assert row["predicate"] == stored_predicate, "归一化只用于比较，不改写落库原文"


async def test_forget_matches_whitespace_collapse(backend, memory_db):
    row_id = await _seed(backend, predicate="deploy   target")
    handler = _handler_of(backend, AGENT_A)

    out = await handler("forget", "  Deploy Target ")

    assert "已归档 1 条" in out, out
    assert f"ids=[{row_id}]" in out, out
    assert norm("  Deploy Target ") == norm("deploy   target")


# ── 5. forget 不需要 content / confidence ──────────────────


async def test_forget_needs_no_content_and_ignores_confidence(backend, memory_db):
    row_id = await _seed(backend)
    handler = _handler_of(backend, AGENT_A)

    # 空 content + 越界 confidence：add 会被拒，forget 不看这两个参数
    out = await handler("forget", PREDICATE, "", confidence=2.0)

    assert "已归档 1 条" in out, out
    assert f"ids=[{row_id}]" in out, out


async def test_add_still_requires_content(backend, memory_db):
    """required 去掉 content 后，``add`` 的空 content 由 handler 单独拦下。"""
    handler = _handler_of(backend, AGENT_A)

    out = await handler("add", PREDICATE, "   ")

    assert "content 不能为空" in out, out
    assert _raw_rows(memory_db, "1=1") == []


async def test_unknown_action_and_empty_predicate_are_rejected(backend, memory_db):
    handler = _handler_of(backend, AGENT_A)

    bad_action = await handler("edit", PREDICATE, CONTENT)
    assert "无效 action" in bad_action, bad_action
    assert "add" in bad_action and "forget" in bad_action, bad_action

    empty_predicate = await handler("forget", "   ")
    assert "predicate 不能为空" in empty_predicate, empty_predicate
    assert _raw_rows(memory_db, "1=1") == []


# ── 6. add 归一化替换 ─────────────────────────────────────


async def test_add_replaces_old_row_on_normalised_variant(backend, memory_db):
    handler = _handler_of(backend, AGENT_A)
    first = await handler("add", PREDICATE, "旧结论")
    assert "已新增" in first, first
    old_id = _raw_rows(memory_db, "status = 'active'")[0]["id"]

    out = await handler("add", "Deploy_Target", "新结论")

    assert "已替换" in out, out
    assert f"旧条 id={old_id}" in out, out
    rows = _raw_rows(memory_db, "1=1")
    assert len(rows) == 2, "旧条留痕（归档，不物理删除）"
    old_row = next(r for r in rows if r["id"] == old_id)
    assert old_row["status"] == "archived"
    assert old_row["predicate"] == PREDICATE, "旧条原文不改写"
    active = [r for r in rows if r["status"] == "active"]
    assert len(active) == 1
    assert active[0]["predicate"] == "Deploy_Target", "新条按调用方原文落库"
    assert active[0]["object"] == "新结论"


async def test_add_replaces_user_scope_row_of_same_profile(backend, memory_db):
    """旧条在 ``scope='user'``（归属本 profile）时同样被归一化命中并归档。"""
    user_row = await _seed(backend, scope="user", user_id=USER, predicate="Deploy_Target")
    handler = _handler_of(backend, AGENT_A)

    out = await handler("add", PREDICATE, "新结论")

    assert "已替换" in out, out
    assert f"旧条 id={user_row}" in out, out
    rows = {r["id"]: r for r in _raw_rows(memory_db, "1=1")}
    assert rows[user_row]["status"] == "archived"
    active = [r for r in rows.values() if r["status"] == "active"]
    assert len(active) == 1 and active[0]["scope"] == "agent"


# ── 7. schema / policy 同步 ────────────────────────────────


def test_schema_enum_and_policy_actions_move_together():
    schema = REMEMBER_TOOL_DEF_TEMPLATE["input_schema"]
    enum = schema["properties"]["action"]["enum"]
    actions = REMEMBER_TOOL_DEF_TEMPLATE["policy"]["actions"]

    assert enum == ["add", "forget"]
    assert set(actions) == set(enum), "schema enum 与 policy actions 必须同增同减"

    assert schema["required"] == ["action", "predicate"], "forget 不需要 content"
    assert "content" in schema["properties"], "content 仍是可选参数（add 必填）"

    for action in ("add", "forget"):
        attrs = actions[action]
        assert attrs["risk"] == RISK_SAFE_WRITE, action
        assert attrs["summary_turn"] is False, action
        assert attrs["class"] == CLASS_EXECUTE, action
        assert attrs["hint"] == "write-memory", action


def test_policy_drift_guard_accepts_the_template():
    """声明与 schema 一致 ⇒ 防漂移守卫对 remember 零违规（条件工具：缺席基座注册表不算违规）。

    守卫的口径是「全部注册表」，这里只喂 remember 一个定义 ⇒ 其它工具的「声明存在但不在
    这份清单里」会照常报出来，所以只取与 remember 有关的违规。
    """
    problems = [p for p in TP.validate([REMEMBER_TOOL_DEF_TEMPLATE]) if "remember" in p]
    assert problems == [], problems


def test_both_actions_need_no_approval():
    """两个动作都是安全写，不触发审批；未声明的动作 fail-closed 要审批。"""
    for action in ("add", "forget"):
        assert TP.approval_required("remember", action) is False, action
        assert TP.declared_risk("remember", action) == RISK_SAFE_WRITE, action
    assert TP.approval_required("remember", "destroy") is True
