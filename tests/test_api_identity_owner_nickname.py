"""#397 · 身份投影补 ``owner_nickname``（owner 标签一次读拼齐）。

真源：``docs/contracts/api-v1.yaml``（``IdentityProjection``）、
``docs/design/agent-ownership.md`` §六.1、``docs/design/access-and-membership.md`` §三、
``docs/design/unified-uid.md`` §4.1、``docs/ADR.md``（#397）。

验收面：

1. ``GET /v1/identities/{uid}`` 与 ``POST /v1/identities/resolve`` 共用投影，每项恒带
   ``owner_nickname``：``kind == "agent"`` 且有 **active** 归属绑定 ⇒ owner 的
   ``identities.nickname``；无 active owner / revoked / unbound / 人类 / app /
   不存在 ⇒ ``""``，键恒定存在（含 ``exists:false`` 最小投影）。
2. ``owner_display_name`` 语义不变（仍是 owner 的 ``identities.display_name``）；
   两者可同时非空且互不覆盖 —— 客户端一次读即可拼 ``<owner_nickname>的<nickname>``。
3. 老库缺 ``nickname`` 列：只读路由读回空串，不建列、不 ALTER；写侧自愈后
   ``owner_nickname`` 立刻有值。
4. ``identity_ownership.identity_names_of()`` 一条 ``SELECT`` 同时取两列；
   ``display_names_of()`` 调用契约 / 返回形状不变（委托同一实现）。
5. 批量 resolve **无 N+1**：一次请求里 owner 名只查一条 SQL，查询总数不随
   agent / owner 数量增长（1 个 agent 1 个 owner vs 6 个 agent 2 个 owner 相同）。
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any

import pytest
from _api_world import World

from shepherd import identity_ownership as ownership
from shepherd import identity_store as id_store
from shepherd.identity_store import IdentityStore, get_identity_db_path

#: 主体（16 位 Crockford Base32：0-9 与 A-Z 去掉 I L O U）。
AGENT = "AGENTA0000000001"
AGENT2 = "AGENTB0000000001"
OWNER = "MASTER0000000001"
OWNER2 = "MASTER0000000002"
OTHER_HUMAN = "RANGER0000000001"
HUMAN = "PERSNA0000000001"
APP = "APPAAA0000000001"
UNKNOWN = "GHSTYA0000000001"

RESOLVE = "/v1/identities/resolve"

#: 投影里恒定的键（exists:true 的完整形状）。
FULL_PROJECTION_KEYS = {
    "exists",
    "uid",
    "kind",
    "status",
    "handle",
    "display_name",
    "nickname",
    "bindings",
    "owner_uid",
    "owner_display_name",
    "owner_nickname",
    # 0.7.1 · #442 M6：投影恒带 attributes（只值，不带元数据）
    "attributes",
    # 0.7.3 · #425：投影恒带 last_seen_at_ms（null = 未知或不可见）
    "last_seen_at_ms",
}
#: ``exists:false`` 最小投影的键（形状恒定）。
MINIMAL_PROJECTION_KEYS = {
    "exists",
    "uid",
    "status",
    "bindings",
    "owner_uid",
    "owner_display_name",
    "owner_nickname",
    "nickname",
    "attributes",
    "last_seen_at_ms",
}


# ── fixtures ──────────────────────────────────────────────────────────


@pytest.fixture(autouse=True)
def identity_db(tmp_path, monkeypatch):
    """每个用例一个独立身份账本（绝不落进真实 ``~/.shepherd``）。"""
    path = tmp_path / "identity" / "identity.db"
    path.parent.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(path))
    with IdentityStore(str(path)):
        pass  # 建表：账本必须先存在
    return str(path)


@pytest.fixture
def world(tmp_path):
    w = World(tmp_path / "world")
    try:
        yield w
    finally:
        w.close()


# ── helpers ───────────────────────────────────────────────────────────


def _human_token(world: World, uid: str = OTHER_HUMAN) -> str:
    return world.mint(uid, kind="human")


def _agent_token(world: World, uid: str = AGENT, *, owner: str = OWNER) -> str:
    """铸一把已绑定（active）的 agent 凭据 —— 夹具会补一条 active 归属绑定。"""
    return world.mint(uid, kind="agent", binding_owner=owner)


def _set_display_name(uid: str, name: str) -> None:
    conn = sqlite3.connect(get_identity_db_path())
    try:
        conn.execute("UPDATE identities SET display_name = ? WHERE uid = ?", (name, uid))
        conn.commit()
    finally:
        conn.close()


def _set_nickname(uid: str, value: str) -> None:
    """直接写 ``identities.nickname``（不经 PATCH；本文件测读面，不重复测写路径）。"""
    conn = sqlite3.connect(get_identity_db_path())
    try:
        conn.execute("UPDATE identities SET nickname = ? WHERE uid = ?", (value, uid))
        conn.commit()
    finally:
        conn.close()


def _columns() -> set[str]:
    conn = sqlite3.connect(get_identity_db_path())
    try:
        return {str(row[1]) for row in conn.execute("PRAGMA table_info(identities)")}
    finally:
        conn.close()


def _ensure_identity(uid: str, kind: str, display_name: str = "") -> None:
    with IdentityStore() as store:
        if store.get_identity(uid) is None:
            store.create_identity(kind, uid=uid, display_name=display_name)


def _insert_ownership(uid: str, owner: str, *, status: str = "active", revision: int = 1) -> None:
    conn = sqlite3.connect(get_identity_db_path())
    try:
        conn.execute(
            "INSERT OR REPLACE INTO agent_ownership"
            " (agent_uid, owner_uid, status, revision, created_at, confirmed_at,"
            "  revoked_at, updated_at)"
            " VALUES (?, ?, ?, ?, ?, ?, '', ?)",
            (
                uid,
                owner,
                status,
                revision,
                "2026-01-01 00:00:00",
                "2026-01-01 00:00:00",
                "2026-01-01 00:00:00",
            ),
        )
        conn.commit()
    finally:
        conn.close()


def _detail(world: World, uid: str, token: str):
    return world.get(f"/v1/identities/{uid}", token=token)


def _resolve(world: World, token: str, uids: list[str]):
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {token}",
    }
    return world.app.handle(
        "POST",
        RESOLVE,
        headers,
        json.dumps({"uids": uids}, ensure_ascii=False).encode("utf-8"),
    )


def _patch(world: World, uid: str, token: str, *, body: Any):
    headers = {"Content-Type": "application/json", "Authorization": f"Bearer {token}"}
    return world.app.handle(
        "PATCH",
        f"/v1/identities/{uid}",
        headers,
        json.dumps(body, ensure_ascii=False).encode("utf-8"),
    )


# ── 1. GET /v1/identities/{uid}：owner_nickname ─────────────────────────


def test_active_agent_projects_owner_nickname_alongside_owner_display_name(world: World):
    """有 nickname 的 owner：两个字段同时投影，语义互不覆盖。"""
    _agent_token(world, AGENT, owner=OWNER)
    _set_display_name(AGENT, "Agent Display")
    _set_nickname(AGENT, "Agent Nick")
    _set_display_name(OWNER, "Owner Display")
    _set_nickname(OWNER, "Owner Nick")
    caller = _human_token(world, OTHER_HUMAN)

    response = _detail(world, AGENT, caller)

    assert response.status == 200, response.payload
    payload = response.payload
    assert payload["owner_uid"] == OWNER
    # owner_display_name 语义不变：仍是 identities.display_name，不是 nickname
    assert payload["owner_display_name"] == "Owner Display"
    # owner_nickname 来自 owner 的 identities.nickname
    assert payload["owner_nickname"] == "Owner Nick"
    assert payload["owner_nickname"] not in (OWNER, "Owner Display")
    # 身份自身的 nickname 不回归
    assert payload["nickname"] == "Agent Nick"
    assert payload["display_name"] == "Agent Display"
    assert set(payload) == FULL_PROJECTION_KEYS


def test_one_read_is_enough_to_compose_the_owner_prefixed_agent_label(world: World):
    """#397 的原始诉求：一次读就能拼 ``<owner nickname>的<agent nickname>``。"""
    _agent_token(world, AGENT, owner=OWNER)
    _set_nickname(AGENT, "木星")
    _set_display_name(OWNER, "Owner Display")
    _set_nickname(OWNER, "木木")
    caller = _human_token(world, OTHER_HUMAN)

    payload = _detail(world, AGENT, caller).payload

    assert f"{payload['owner_nickname']}的{payload['nickname']}" == "木木的木星"
    # 不得需要第二次 GET：owner 的两个展示名字段都在同一份投影里
    assert payload["owner_nickname"] and payload["owner_display_name"]


def test_owner_nickname_is_empty_when_owner_has_no_nickname(world: World):
    """owner 未设置 nickname ⇒ ``""``；``owner_display_name`` 照旧有值（客户端回落）。"""
    _agent_token(world, AGENT, owner=OWNER)
    _set_display_name(OWNER, "Owner Display")
    _set_nickname(OWNER, "")
    caller = _human_token(world, OTHER_HUMAN)

    payload = _detail(world, AGENT, caller).payload

    assert payload["owner_uid"] == OWNER
    assert payload["owner_nickname"] == ""
    assert payload["owner_display_name"] == "Owner Display"


def test_owner_nickname_only_when_owner_row_is_missing(world: World):
    """owner 在身份账本里查不到行（归属行指向幽灵 owner）⇒ 两个字段都空串，不伪造。"""
    _agent_token(world, AGENT, owner=OWNER)
    conn = sqlite3.connect(get_identity_db_path())
    try:
        conn.execute("DELETE FROM identities WHERE uid = ?", (OWNER,))
        conn.commit()
    finally:
        conn.close()
    caller = _human_token(world, OTHER_HUMAN)

    payload = _detail(world, AGENT, caller).payload

    assert payload["owner_uid"] == OWNER
    assert payload["owner_display_name"] == ""
    assert payload["owner_nickname"] == ""
    assert set(payload) == FULL_PROJECTION_KEYS


def test_revoked_binding_yields_empty_owner_nickname(world: World):
    _agent_token(world, AGENT, owner=OWNER)
    world.bind_agent(AGENT, OWNER, status="revoked", revision=2)
    _set_display_name(OWNER, "Owner Display")
    _set_nickname(OWNER, "Owner Nick")
    caller = _human_token(world, OTHER_HUMAN)

    payload = _detail(world, AGENT, caller).payload

    assert payload["kind"] == "agent"
    assert payload["owner_uid"] == ""
    assert payload["owner_display_name"] == ""
    assert payload["owner_nickname"] == ""
    assert set(payload) == FULL_PROJECTION_KEYS


def test_unbound_agent_yields_empty_owner_nickname(world: World):
    _agent_token(world, AGENT2, owner=OWNER)
    world.drop_binding(AGENT2)
    _set_display_name(OWNER, "Owner Display")
    _set_nickname(OWNER, "Owner Nick")
    caller = _human_token(world, OTHER_HUMAN)

    payload = _detail(world, AGENT2, caller).payload

    assert payload["exists"] is True
    assert payload["owner_uid"] == ""
    assert payload["owner_display_name"] == ""
    assert payload["owner_nickname"] == ""


def test_human_and_app_identities_yield_empty_owner_nickname(world: World):
    _ensure_identity(HUMAN, "human", "Human Name")
    _ensure_identity(APP, "app", "App Name")
    _ensure_identity(OWNER, "human", "Owner Display")
    _set_nickname(OWNER, "Owner Nick")
    _insert_ownership(HUMAN, OWNER, status="active")  # 误写绑定也不暴露
    caller = _human_token(world, OTHER_HUMAN)

    for uid in (HUMAN, APP):
        payload = _detail(world, uid, caller).payload
        assert payload["kind"] in ("human", "app")
        assert payload["owner_uid"] == ""
        assert payload["owner_display_name"] == ""
        assert payload["owner_nickname"] == ""
        assert set(payload) == FULL_PROJECTION_KEYS


def test_unknown_and_malformed_uid_minimal_projection_carries_owner_nickname(world: World):
    caller = _human_token(world, OTHER_HUMAN)

    for uid in (UNKNOWN, "not-a-valid-uid"):
        payload = _detail(world, uid, caller).payload
        assert payload["exists"] is False
        assert payload["owner_nickname"] == ""
        assert set(payload) == MINIMAL_PROJECTION_KEYS


# ── 2. POST /v1/identities/resolve：逐项一致 + 恒定形状 ──────────────────


def test_resolve_projects_owner_nickname_and_matches_detail(world: World):
    _agent_token(world, AGENT, owner=OWNER)
    _agent_token(world, AGENT2, owner=OWNER2)
    world.bind_agent(AGENT2, OWNER2, status="revoked", revision=2)
    _set_display_name(AGENT, "Agent Display")
    _set_nickname(AGENT, "Agent Nick")
    _set_display_name(OWNER, "Owner Display")
    _set_nickname(OWNER, "Owner Nick")
    _set_display_name(OWNER2, "Second Owner")
    _set_nickname(OWNER2, "Second Nick")
    _ensure_identity(HUMAN, "human", "Human Name")
    caller = _human_token(world, OTHER_HUMAN)

    response = _resolve(world, caller, [AGENT, AGENT2, HUMAN, UNKNOWN])

    assert response.status == 200, response.payload
    items = response.payload["identities"]
    assert [item["uid"] for item in items] == [AGENT, AGENT2, HUMAN, UNKNOWN]
    # 每项与 detail 逐字段相等（同形状）
    for item in items:
        assert item == _detail(world, item["uid"], caller).payload
    assert items[0]["owner_nickname"] == "Owner Nick"
    assert items[0]["owner_display_name"] == "Owner Display"
    # revoked / human / 不存在 ⇒ 空串，键仍在
    for item in items[1:]:
        assert item["owner_nickname"] == ""
        assert item["owner_display_name"] == ""
    assert set(items[0]) == FULL_PROJECTION_KEYS
    assert set(items[3]) == MINIMAL_PROJECTION_KEYS


def test_clearing_owner_nickname_empties_projection_but_keeps_display_name(world: World):
    """owner 清掉昵称（PATCH ``""``）⇒ ``owner_nickname`` 空串，``owner_display_name`` 不变。"""
    _agent_token(world, AGENT, owner=OWNER)
    _set_display_name(OWNER, "Owner Display")
    owner_token = _human_token(world, OWNER)
    other = _human_token(world, OTHER_HUMAN)

    patched = _patch(world, OWNER, owner_token, body={"nickname": "Owner Nick"})
    assert patched.status == 200, patched.payload
    agent = _detail(world, AGENT, other).payload
    assert agent["owner_nickname"] == "Owner Nick"
    assert agent["owner_display_name"] == "Owner Display"

    cleared = _patch(world, OWNER, owner_token, body={"nickname": ""})
    assert cleared.status == 200, cleared.payload
    agent = _detail(world, AGENT, other).payload
    assert agent["owner_nickname"] == ""
    assert agent["owner_display_name"] == "Owner Display"
    resolved = _resolve(world, other, [AGENT]).payload["identities"][0]
    assert resolved["owner_nickname"] == ""
    assert resolved["owner_display_name"] == "Owner Display"


# ── 3. 老库缺 nickname 列：读空串、不 ALTER；写侧自愈后有值 ────────────────


def test_legacy_ledger_without_nickname_column_projects_empty_owner_nickname(world: World):
    _agent_token(world, AGENT, owner=OWNER)
    _set_display_name(OWNER, "Owner Display")
    conn = sqlite3.connect(get_identity_db_path())
    try:
        conn.execute("ALTER TABLE identities DROP COLUMN nickname")
        conn.commit()
    finally:
        conn.close()
    assert "nickname" not in _columns()
    caller = _human_token(world, OTHER_HUMAN)

    detail = _detail(world, AGENT, caller)
    assert detail.status == 200, detail.payload
    assert detail.payload["owner_uid"] == OWNER
    assert detail.payload["owner_display_name"] == "Owner Display"
    assert detail.payload["owner_nickname"] == ""
    assert detail.payload["nickname"] == ""

    resolved = _resolve(world, caller, [AGENT])
    assert resolved.status == 200, resolved.payload
    assert resolved.payload["identities"][0]["owner_nickname"] == ""

    # 只读路由不得 ALTER（老库原样）
    assert "nickname" not in _columns()

    # 写侧自愈：加列后 owner_nickname 立刻有值
    owner_token = _human_token(world, OWNER)
    patched = _patch(world, OWNER, owner_token, body={"nickname": "Healed Nick"})
    assert patched.status == 200, patched.payload
    assert "nickname" in _columns()
    healed = _detail(world, AGENT, caller).payload
    assert healed["owner_nickname"] == "Healed Nick"
    assert healed["owner_display_name"] == "Owner Display"


# ── 4. identity_ownership.identity_names_of：一条查询两列；契约不变 ────────


def test_identity_names_of_returns_both_fields_in_one_select(monkeypatch):
    with IdentityStore() as store:
        store.create_identity("human", uid=OWNER, display_name="Owner Display")
        store.set_nickname(OWNER, "Owner Nick")
        store.create_identity("human", uid=HUMAN, display_name="No Nick")

    statements: list[str] = []
    real_open = ownership.open_identity_db

    def traced(path=None):
        conn = real_open(path)
        if conn is not None:
            conn.set_trace_callback(statements.append)
        return conn

    monkeypatch.setattr(ownership, "open_identity_db", traced)

    names = ownership.identity_names_of([OWNER, HUMAN, UNKNOWN])

    assert names[OWNER] == ownership.IdentityNames(
        display_name="Owner Display", nickname="Owner Nick"
    )
    assert names[HUMAN] == ownership.IdentityNames(display_name="No Nick", nickname="")
    assert UNKNOWN not in names, "查不到的 uid 不在结果里（调用方投影空串）"
    identity_selects = [
        sql for sql in statements if "from identities" in sql.lower()
    ]
    assert len(identity_selects) == 1, identity_selects
    assert "display_name" in identity_selects[0]
    assert "nickname" in identity_selects[0]


def test_display_names_of_contract_is_unchanged(monkeypatch):
    """#321 的调用契约：``dict[str, str]``，只返回 display_name。"""
    with IdentityStore() as store:
        store.create_identity("human", uid=OWNER, display_name="Owner Display")
        store.set_nickname(OWNER, "Owner Nick")
        store.create_identity("human", uid=HUMAN, display_name="")

    result = ownership.display_names_of([OWNER, HUMAN, UNKNOWN])

    assert result == {OWNER: "Owner Display", HUMAN: ""}
    assert all(isinstance(value, str) for value in result.values())
    assert UNKNOWN not in result


def test_identity_names_of_missing_ledger_and_missing_table_are_empty(tmp_path):
    missing = tmp_path / "absent" / "identity.db"
    assert ownership.identity_names_of([OWNER], path=str(missing)) == {}
    assert not missing.exists(), "只读 helper 不得建库"

    empty = tmp_path / "empty.db"
    sqlite3.connect(empty).close()
    assert ownership.identity_names_of([OWNER], path=str(empty)) == {}


# ── 5. 批量 resolve 无 N+1：owner 名一条查询，总数不随数量增长 ────────────


def _trace_ledger_statements(monkeypatch) -> list[str]:
    """记录本次请求里**身份账本**上执行的全部 SQL（两条只读入口都挂 trace）。"""
    statements: list[str] = []
    real_ledger = id_store.open_ledger_readonly
    real_ownership = ownership.open_identity_db

    def traced_ledger(path=None):
        conn = real_ledger(path)
        if conn is not None:
            conn.set_trace_callback(statements.append)
        return conn

    def traced_ownership(path=None):
        conn = real_ownership(path)
        if conn is not None:
            conn.set_trace_callback(statements.append)
        return conn

    monkeypatch.setattr(id_store, "open_ledger_readonly", traced_ledger)
    monkeypatch.setattr(ownership, "open_identity_db", traced_ownership)
    return statements


def _owner_name_selects(statements: list[str]) -> list[str]:
    return [
        sql
        for sql in statements
        if "from identities" in sql.lower() and "nickname" in sql.lower()
    ]


def test_resolve_owner_nickname_costs_one_query_regardless_of_batch_size(
    world: World, monkeypatch
):
    """1 个 agent（1 个 owner）与 6 个 agent（2 个 owner）查询数相同，owner 名只查一条。"""
    # 2 个 owner、6 个 agent（各 3 个，交替绑到两个 owner）
    owners = [OWNER, OWNER2]
    agents: list[str] = []
    for index in range(6):
        uid = f"AGENTA{index:010d}"  # 16 位 Crockford Base32
        _agent_token(world, uid, owner=owners[index % 2])
        _set_nickname(uid, f"Agent Nick {index}")
        agents.append(uid)
    # 身份行要等归属绑定落库后才存在，名字在 mint 之后再设
    for index, owner in enumerate(owners):
        _set_display_name(owner, f"Owner Display {index}")
        _set_nickname(owner, f"Owner Nick {index}")
    caller = _human_token(world, OTHER_HUMAN)

    # 预热：让 schema 缓存填好（第一次请求的 introspection 不计入本次判据）
    warm = _resolve(world, caller, agents)
    assert warm.status == 200, warm.payload

    statements = _trace_ledger_statements(monkeypatch)
    small = _resolve(world, caller, [agents[0]])
    assert small.status == 200, small.payload
    small_statements = list(statements)
    statements.clear()

    large = _resolve(world, caller, agents)
    assert large.status == 200, large.payload
    large_statements = list(statements)

    # 字段一致性：每个 agent 都拿到自己 owner 的昵称
    items = large.payload["identities"]
    assert [item["uid"] for item in items] == agents
    for index, item in enumerate(items):
        assert item["owner_nickname"] == f"Owner Nick {index % 2}"
        assert item["owner_display_name"] == f"Owner Display {index % 2}"
    assert small.payload["identities"][0]["owner_nickname"] == "Owner Nick 0"

    # 机制判据 1：owner 名只用一条 SELECT（不按 agent、不按 owner 循环）
    owner_selects = _owner_name_selects(large_statements)
    assert len(owner_selects) == 1, owner_selects
    # trace 回调给出的是展开参数后的 SQL ⇒ 两个 owner 在同一条 IN 里
    assert OWNER in owner_selects[0] and OWNER2 in owner_selects[0], owner_selects[0]
    assert len(_owner_name_selects(small_statements)) == 1

    # 机制判据 2：账本上的 SQL 总数不随 agent / owner 数量增长（6x agent、2x owner 同数）
    assert len(large_statements) == len(small_statements), (
        f"批量 resolve 出现 N+1：1 agent → {len(small_statements)} 条，"
        f"6 agent / 2 owner → {len(large_statements)} 条\n"
        f"{large_statements}"
    )
