"""智能体归属绑定 · 数据与领域层单测（shepherd-flow#28 · P0）

真源：``docs/design/agent-ownership.md``

覆盖卡片 §交付.3 的七条验收，外加数据层的三条不变量：

1. 请求幂等 —— 同 ``idempotency_key`` 返回**同一** request（token 不重发）
2. 库里只有 token 哈希 —— 明文既不落表，也不出现在库文件字节里
3. 过期拒绝 —— 惰性过期，且「为什么没成」进审计
4. 非目标 owner confirm 拒绝
5. 重复 confirm 幂等 —— 不写第二遍事件、不动 revision
6. revoke 后 revision 递增 —— 旧 revision 的凭据判据失效
7. grants 完整替换 + 事件条数
8. 任何状态变更都写事件（追加表，只增不改）
9. 授权清单边界 —— 未知 / 永不授予 / acting_as 不符 三类都拒
10. 表在老库上可重复初始化（同一 ``_ensure_schema`` 入口）

纪律：身份库一律在 ``tmp_path``（``SHEPHERD_IDENTITY_DB``），绝不碰 ``$SHEPHERD_HOME``
里的生产库；所有 uid / token 都是假值。
"""

from __future__ import annotations

import os

import pytest

from shepherd.identity_ownership import (
    CODE_ACTING_AS_MISMATCH,
    CODE_AGENT_NOT_BOUND,
    CODE_ALREADY_DECIDED,
    CODE_INVALID_TARGET_OWNER,
    CODE_INVALID_UID,
    CODE_NOT_OWNER,
    CODE_NOT_TARGET_OWNER,
    CODE_OWNERSHIP_EXISTS,
    CODE_REQUEST_EXPIRED,
    CODE_SCOPE_NOT_GRANTABLE,
    CODE_UNKNOWN_SCOPE,
    DEFAULT_SELF_GRANTS,
    OwnershipError,
    OwnershipStore,
    hash_token,
)
from shepherd.identity_store import IdentityStore

AGENT = "AGENT00000000001"
AGENT2 = "AGENT00000000002"
OWNER = "PERSN00000000001"
OTHER = "SECND00000000001"
KEEPER = "KEEPER0000000001"  # platform-admin（只有撤销 / 改授权权，不能建绑定）

TABLES = (
    "agent_ownership",
    "agent_ownership_requests",
    "agent_ownership_events",
    "agent_permission_grants",
)


# ── 夹具 ────────────────────────────────────────────────────────────


@pytest.fixture(autouse=True)
def identity_db(tmp_path, monkeypatch):
    """每个用例一个独立身份库（构造期解析路径，不在导入期）。"""
    path = tmp_path / "identity" / "identity.db"
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(path))
    return path


@pytest.fixture()
def ledger() -> IdentityStore:
    store = IdentityStore()
    store.create_identity("agent", uid=AGENT, handle="agent-one")
    store.create_identity("agent", uid=AGENT2, handle="agent-two")
    store.create_identity("human", uid=OWNER, handle="owner-one")
    store.create_identity("human", uid=OTHER, handle="owner-two")
    store.create_identity("human", uid=KEEPER, handle="keeper")
    yield store
    store.close()


@pytest.fixture()
def owned(ledger) -> OwnershipStore:
    with OwnershipStore(ledger) as store:
        yield store


def _bind(store: OwnershipStore, *, key: str = "k-1", agent: str = AGENT, owner: str = OWNER):
    """申请 + 确认，返回 ``(request_id, token, binding)``。"""
    request_id, token = store.request_binding(agent, owner, idempotency_key=key)
    return request_id, token, store.confirm(request_id, owner)


def _actions(store: OwnershipStore, agent: str = AGENT) -> list[str]:
    return [event["action"] for event in store.list_events(agent)]


def _grants(store: OwnershipStore, agent: str = AGENT) -> set[tuple[str, str]]:
    return {(grant.scope, grant.acting_as) for grant in store.list_grants(agent)}


def _credential_usable(binding, authz_revision: int) -> bool:
    """P1 gate 的判据（这里只复刻归属那一级）：绑定有效 ∧ revision 未过期。"""
    return bool(binding and binding.status == "active" and binding.revision == authz_revision)


# ── 建表 ────────────────────────────────────────────────────────────


def test_schema_created_on_first_start(owned, identity_db):
    names = {
        row["name"]
        for row in owned.store.connection.execute(
            "SELECT name FROM sqlite_master WHERE type IN ('table', 'index')"
        )
    }
    for table in TABLES:
        assert table in names
    assert "idx_agent_ownership_owner" in names
    assert "idx_aor_idem" in names
    assert os.path.exists(identity_db)


def test_schema_reinit_is_idempotent_on_existing_db(owned, identity_db):
    """老库（已有身份表）重复执行建表入口：不报错、不丢已有行。"""
    _, _, binding = _bind(owned)
    owned.store.close()

    reopened = IdentityStore()  # 同一个库，_ensure_schema 再跑一遍
    again = OwnershipStore(reopened)
    try:
        assert again.get_binding(AGENT) == binding
        assert _grants(again) == {(scope, "self") for scope in DEFAULT_SELF_GRANTS}
    finally:
        again.close()


# ── 1. 请求幂等 ─────────────────────────────────────────────────────


def test_request_is_idempotent_by_key(owned):
    first_id, first_token = owned.request_binding(AGENT, OWNER, idempotency_key="k-1")
    second_id, second_token = owned.request_binding(AGENT, OWNER, idempotency_key="k-1")

    assert first_id == second_id
    assert first_token  # 首次返回明文
    assert second_token == ""  # 重放不重发 token（库里只有哈希，发不出来）

    rows = owned.store.connection.execute(
        "SELECT COUNT(*) AS n FROM agent_ownership_requests WHERE agent_uid = ?", (AGENT,)
    ).fetchone()
    assert rows["n"] == 1
    assert _actions(owned) == ["request"]  # 重放不写第二条事件


def test_request_without_key_creates_distinct_requests(owned):
    first, _ = owned.request_binding(AGENT, OWNER, idempotency_key="")
    second, _ = owned.request_binding(AGENT, OWNER, idempotency_key="")
    assert first != second


def test_request_refused_when_already_bound(owned):
    _bind(owned)
    with pytest.raises(OwnershipError) as excinfo:
        owned.request_binding(AGENT, OTHER, idempotency_key="k-2")
    assert excinfo.value.code == CODE_OWNERSHIP_EXISTS


def test_request_refuses_self_ownership(owned):
    with pytest.raises(OwnershipError) as excinfo:
        owned.request_binding(AGENT, AGENT, idempotency_key="k-1")
    assert excinfo.value.code == CODE_INVALID_TARGET_OWNER


def test_request_rejects_malformed_uid(owned):
    with pytest.raises(OwnershipError) as excinfo:
        owned.request_binding("not-a-uid", OWNER, idempotency_key="k-1")
    assert excinfo.value.code == CODE_INVALID_UID


# ── 2. token 只落哈希 ───────────────────────────────────────────────


def test_only_token_hash_is_persisted(owned, identity_db):
    request_id, token = owned.request_binding(AGENT, OWNER, idempotency_key="k-1")
    owned.confirm(request_id, OWNER, initial_grants=["file:write:owner"])

    stored = owned.get_request(request_id)
    assert stored.token_hash == hash_token(token)
    assert stored.token_hash != token

    # 逐表逐列扫：任何文本列都不许出现明文
    connection = owned.store.connection
    for table in TABLES:
        # 表名来自本模块常量，不是外部输入
        for row in connection.execute(f"SELECT * FROM {table}"):
            for value in row:
                if isinstance(value, (str, bytes)):
                    assert token not in value

    # 库文件与 WAL 的原始字节同样不许含明文（防止「表里没有、页里留着」）
    for suffix in ("", "-wal", "-shm"):
        candidate = str(identity_db) + suffix
        if not os.path.exists(candidate):
            continue
        with open(candidate, "rb") as handle:
            assert token.encode("utf-8") not in handle.read()


# ── 3. 过期拒绝 ─────────────────────────────────────────────────────


def test_expired_request_is_refused_and_marked(owned):
    request_id, _ = owned.request_binding(AGENT, OWNER, idempotency_key="k-1", ttl_seconds=0)

    with pytest.raises(OwnershipError) as excinfo:
        owned.confirm(request_id, OWNER)
    assert excinfo.value.code == CODE_REQUEST_EXPIRED

    stored = owned.get_request(request_id)
    assert stored.status == "expired"
    assert stored.decided_at  # 过期的判定时刻要落账
    assert owned.get_binding(AGENT) is None
    assert _actions(owned) == ["request", "expire"]


def test_expired_request_cannot_be_rejected_either(owned):
    request_id, _ = owned.request_binding(AGENT, OWNER, idempotency_key="k-1", ttl_seconds=0)
    with pytest.raises(OwnershipError) as excinfo:
        owned.reject(request_id, OWNER)
    assert excinfo.value.code == CODE_REQUEST_EXPIRED


# ── 4. 非目标 owner 拒绝 ────────────────────────────────────────────


def test_confirm_requires_target_owner(owned):
    request_id, _ = owned.request_binding(AGENT, OWNER, idempotency_key="k-1")
    with pytest.raises(OwnershipError) as excinfo:
        owned.confirm(request_id, OTHER)
    assert excinfo.value.code == CODE_NOT_TARGET_OWNER

    assert owned.get_binding(AGENT) is None
    assert owned.get_request(request_id).status == "pending"
    assert _actions(owned) == ["request"]


def test_reject_requires_target_owner(owned):
    request_id, _ = owned.request_binding(AGENT, OWNER, idempotency_key="k-1")
    with pytest.raises(OwnershipError) as excinfo:
        owned.reject(request_id, OTHER)
    assert excinfo.value.code == CODE_NOT_TARGET_OWNER
    assert owned.get_request(request_id).status == "pending"


def test_unknown_request_id(owned):
    with pytest.raises(OwnershipError) as excinfo:
        owned.confirm("deadbeef", OWNER)
    assert excinfo.value.code == "request_not_found"


# ── 5. 确认：默认授权 + 幂等 ────────────────────────────────────────


def test_confirm_activates_binding_with_default_self_grants(owned):
    request_id, _, binding = _bind(owned)

    assert binding.status == "active"
    assert binding.owner_uid == OWNER
    assert binding.revision == 1
    assert binding.confirmed_at
    assert _grants(owned) == {(scope, "self") for scope in DEFAULT_SELF_GRANTS}
    assert owned.get_request(request_id).status == "confirmed"
    assert _actions(owned) == ["request", "confirm"]


def test_confirm_is_idempotent(owned):
    request_id, _, first = _bind(owned)
    second = owned.confirm(request_id, OWNER)

    assert second == first  # 原样返回现状
    assert _actions(owned) == ["request", "confirm"]  # 不写第二遍事件
    assert _grants(owned) == {(scope, "self") for scope in DEFAULT_SELF_GRANTS}


def test_confirm_can_carry_initial_owner_grants(owned):
    request_id, _ = owned.request_binding(AGENT, OWNER, idempotency_key="k-1")
    owned.confirm(request_id, OWNER, initial_grants=["issue:read:owner", "file:read"])

    grants = _grants(owned)
    assert ("issue:read:owner", "owner") in grants
    assert ("file:read", "self") in grants
    assert len(grants) == len(DEFAULT_SELF_GRANTS) + 1  # 重复项不新增行


def test_rejected_request_cannot_be_confirmed(owned):
    request_id, _ = owned.request_binding(AGENT, OWNER, idempotency_key="k-1")
    owned.reject(request_id, OWNER)
    with pytest.raises(OwnershipError) as excinfo:
        owned.confirm(request_id, OWNER)
    assert excinfo.value.code == CODE_ALREADY_DECIDED


def test_reject_is_idempotent(owned):
    request_id, _ = owned.request_binding(AGENT, OWNER, idempotency_key="k-1")
    first = owned.reject(request_id, OWNER)
    second = owned.reject(request_id, OWNER)
    assert first.status == second.status == "rejected"
    assert _actions(owned) == ["request", "reject"]


# ── 6. revoke：revision 递增 + 旧 revision 失效 ─────────────────────


def test_revoke_bumps_revision_and_stales_old_credential(owned):
    _, _, binding = _bind(owned)
    issued_revision = binding.revision  # 凭据签发时记下的 revision
    assert _credential_usable(binding, issued_revision)

    revoked = owned.revoke(AGENT, OWNER, "human", reason="转手给同事")

    assert revoked.status == "revoked"
    assert revoked.revision == issued_revision + 1  # 只增不减
    assert revoked.revoked_at
    # 旧凭据（记着 issued_revision）下一次请求即失效
    assert not _credential_usable(revoked, issued_revision)
    assert _credential_usable(revoked, revoked.revision) is False  # 绑定已撤销，版本对齐也不放行
    assert _actions(owned) == ["request", "confirm", "revoke"]

    event = owned.list_events(AGENT)[-1]
    assert event["actor_uid"] == OWNER
    assert event["actor_kind"] == "human"
    assert event["revision"] == revoked.revision
    assert event["reason"] == "转手给同事"


def test_revoke_is_idempotent(owned):
    _bind(owned)
    first = owned.revoke(AGENT, OWNER)
    second = owned.revoke(AGENT, OWNER)
    assert first == second
    assert _actions(owned) == ["request", "confirm", "revoke"]  # 不写第二遍事件


def test_revoke_requires_owner_or_admin(owned):
    _bind(owned)

    with pytest.raises(OwnershipError) as excinfo:
        owned.revoke(AGENT, AGENT, "agent")  # 智能体不能撤销自己的绑定
    assert excinfo.value.code == CODE_NOT_OWNER

    with pytest.raises(OwnershipError) as excinfo:
        owned.revoke(AGENT, OTHER, "human")  # 别人也不行
    assert excinfo.value.code == CODE_NOT_OWNER

    assert owned.get_binding(AGENT).status == "active"


def test_admin_can_revoke_with_reason(owned):
    _bind(owned)
    revoked = owned.revoke(AGENT, KEEPER, "admin", reason="管理员处置")

    assert revoked.status == "revoked"
    event = owned.list_events(AGENT)[-1]
    assert event["actor_kind"] == "admin"
    assert event["actor_uid"] == KEEPER
    assert event["reason"] == "管理员处置"


def test_revoke_unbound_agent(owned):
    with pytest.raises(OwnershipError) as excinfo:
        owned.revoke(AGENT, OWNER)
    assert excinfo.value.code == CODE_AGENT_NOT_BOUND


def test_rebind_after_revoke_needs_new_request_and_bumps_again(owned):
    _, _, first = _bind(owned)
    owned.set_grants(AGENT, OWNER, ["file:write:owner"])  # revision 2
    revoked = owned.revoke(AGENT, OWNER)  # revision 3
    assert revoked.revision == 3

    request_id, _ = owned.request_binding(AGENT, OWNER, idempotency_key="k-rebind")
    rebind = owned.confirm(request_id, OWNER)

    assert rebind.status == "active"
    assert rebind.revision == 4
    assert rebind.created_at == first.created_at  # 行身份不变，只是重新激活
    # 换绑后授权重置成基线：上一次给的 owner 组权限不静默继承
    assert _grants(owned) == {(scope, "self") for scope in DEFAULT_SELF_GRANTS}
    assert _actions(owned) == ["request", "confirm", "grant", "revoke", "request", "regrant"]


# ── 7. grants：完整替换 + 事件条数 ─────────────────────────────────


def test_set_grants_replaces_whole_set_and_bumps_revision(owned):
    _bind(owned)
    binding = owned.set_grants(
        AGENT, OWNER, ["issue:read", "task:manage", ("file:read:owner", "owner")]
    )

    assert binding.revision == 2
    assert _grants(owned) == {
        ("issue:read", "self"),
        ("task:manage", "self"),
        ("file:read:owner", "owner"),
    }
    # 完整替换：确认时写入的 7 项里没有出现在新集合中的，全部消失
    assert ("issue:write", "self") not in _grants(owned)
    assert _actions(owned) == ["request", "confirm", "grant"]
    assert owned.list_events(AGENT)[-1]["revision"] == 2


def test_set_grants_empty_set_is_allowed_and_audited(owned):
    _bind(owned)
    owned.set_grants(AGENT, OWNER, [])
    assert _grants(owned) == set()
    assert owned.list_events(AGENT)[-1]["action"] == "grant"
    assert owned.list_events(AGENT)[-1]["reason"] == "none"


def test_set_grants_requires_active_binding(owned):
    request_id, _ = owned.request_binding(AGENT, OWNER, idempotency_key="k-1")
    with pytest.raises(OwnershipError) as excinfo:
        owned.set_grants(AGENT, OWNER, ["issue:read"])
    assert excinfo.value.code == CODE_AGENT_NOT_BOUND
    assert owned.get_request(request_id).status == "pending"


def test_set_grants_requires_owner_or_admin(owned):
    _bind(owned)
    with pytest.raises(OwnershipError) as excinfo:
        owned.set_grants(AGENT, OTHER, ["issue:read"])
    assert excinfo.value.code == CODE_NOT_OWNER
    with pytest.raises(OwnershipError) as excinfo:
        owned.set_grants(AGENT, AGENT, ["issue:read"], actor_kind="agent")
    assert excinfo.value.code == CODE_NOT_OWNER


def test_set_grants_rejects_out_of_catalog_scopes(owned):
    _bind(owned)

    with pytest.raises(OwnershipError) as excinfo:
        owned.set_grants(AGENT, OWNER, ["chat:read"])
    assert excinfo.value.code == CODE_UNKNOWN_SCOPE

    with pytest.raises(OwnershipError) as excinfo:
        owned.set_grants(AGENT, OWNER, ["ownership:manage"])
    assert excinfo.value.code == CODE_SCOPE_NOT_GRANTABLE

    with pytest.raises(OwnershipError) as excinfo:
        owned.set_grants(AGENT, OWNER, ["admin:anything"])
    assert excinfo.value.code == CODE_SCOPE_NOT_GRANTABLE

    with pytest.raises(OwnershipError) as excinfo:
        owned.set_grants(AGENT, OWNER, [("issue:read", "owner")])
    assert excinfo.value.code == CODE_ACTING_AS_MISMATCH


def test_has_grant_write_implies_read(owned):
    _bind(owned)
    owned.set_grants(AGENT, OWNER, ["file:write", "issue:read:owner"])

    assert owned.has_grant(AGENT, "file:write")
    assert owned.has_grant(AGENT, "file:read")  # write 隐含 read
    assert not owned.has_grant(AGENT, "file:read", imply_write=False)  # 存储仍分开
    assert owned.has_grant(AGENT, "issue:read:owner", "owner")
    assert not owned.has_grant(AGENT, "issue:write:owner", "owner")
    assert not owned.has_grant(AGENT, "issue:read", "owner")  # self 作用域不能当 owner 用
    assert not owned.has_grant(AGENT, "issue:read", "owner_bogus")
    assert not owned.has_grant(AGENT, "chat:read")
    assert not owned.has_grant(AGENT2, "file:read")


# ── 8. 反查 ─────────────────────────────────────────────────────────


def test_list_agents_of_owner(owned):
    _bind(owned, key="k-1", agent=AGENT, owner=OWNER)
    _bind(owned, key="k-2", agent=AGENT2, owner=OWNER)

    active = owned.list_agents_of(OWNER)
    assert [row.agent_uid for row in active] == [AGENT, AGENT2]
    assert owned.list_agents_of(OTHER) == []

    owned.revoke(AGENT2, OWNER)
    assert [row.agent_uid for row in owned.list_agents_of(OWNER)] == [AGENT]
    assert len(owned.list_agents_of(OWNER, include_revoked=True)) == 2


def test_get_binding_returns_any_status(owned):
    _bind(owned)
    owned.revoke(AGENT, OWNER)
    binding = owned.get_binding(AGENT)
    assert binding is not None and binding.status == "revoked"
    assert owned.get_binding(AGENT2) is None
