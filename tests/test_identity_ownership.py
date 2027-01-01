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
import threading
from typing import Any

import pytest

import shepherd.identity_ownership as ownership_module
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
    CODE_REVISION_CONFLICT,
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
    """P1 gate 的判据（这里只复刻归属那一级）：绑定有效 ∧ 凭据纪元未过期。

    0.9.1 · B1 起凭据侧比对 ``effective_credential_revision``（凭据纪元），
    不是授权 CAS 的 ``revision`` —— 改授权不再让长期凭据失效。
    """
    return bool(
        binding
        and binding.status == "active"
        and binding.effective_credential_revision == authz_revision
    )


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


# ── 3b. #320 读面派生过期 + 同键重发 ────────────────────────────────


def test_expired_request_projects_as_expired_without_writing(owned):
    """读面派生：过期的 ``pending`` 如实报 ``expired``，但读本身不改库、不落事件。"""
    request_id, _ = owned.request_binding(AGENT, OWNER, idempotency_key="k-1", ttl_seconds=0)

    stored = owned.get_request(request_id)
    assert stored.status == "pending", "落库仍是 pending（过期是惰性的，没有定时任务）"
    assert stored.effective_status() == "expired", "读出该报 expired（与 confirm 同一判据）"
    assert stored.decided_at == ""
    assert _actions(owned) == ["request"], "读不能顺手写 expire 事件"


def test_live_request_still_projects_as_pending(owned):
    request_id, _ = owned.request_binding(AGENT, OWNER, idempotency_key="k-1")
    assert owned.get_request(request_id).effective_status() == "pending"


def test_rerequest_after_expiry_mints_a_new_request(owned):
    """同键重发遇过期请求：不重放死请求 —— 旧请求落终态并让键，新请求全新签发。"""
    old_id, old_token = owned.request_binding(AGENT, OWNER, idempotency_key="k-1", ttl_seconds=0)
    old = owned.get_request(old_id)

    new_id, new_token = owned.request_binding(AGENT, OWNER, idempotency_key="k-1")

    assert new_id != old_id, "过期请求不能原样回放（死请求）"
    assert new_token and new_token != old_token, "新请求要给新 claim_token"
    fresh = owned.get_request(new_id)
    assert fresh.status == "pending"
    assert fresh.expires_at > old.expires_at
    assert fresh.token_hash == hash_token(new_token)
    assert fresh.idempotency_key == "k-1"

    # 旧请求：状态落成 expired、留 expire 事件、原键加后缀留痕（让出唯一索引）
    retired = owned.get_request(old_id)
    assert retired.status == "expired"
    assert retired.decided_at
    assert retired.idempotency_key.endswith(f"#expired-{old_id[:8]}")
    assert _actions(owned) == ["request", "expire", "request"]
    expire_event = owned.list_events(AGENT)[1]
    assert expire_event["action"] == "expire"
    assert f"expires_at={old.expires_at}" in expire_event["reason"]
    assert f"superseded_by={new_id}" in expire_event["reason"]

    # 后续流程走得通：owner 确认新请求 ⇒ active 绑定
    binding = owned.confirm(new_id, OWNER)
    assert (binding.status, binding.revision) == ("active", 1)


def test_rerequest_after_materialised_expiry_also_mints_a_new_request(owned):
    """已经被 confirm 落成 ``expired`` 的请求同样要重签，不能再回放它。"""
    old_id, _ = owned.request_binding(AGENT, OWNER, idempotency_key="k-1", ttl_seconds=0)
    with pytest.raises(OwnershipError) as excinfo:
        owned.confirm(old_id, OWNER)
    assert excinfo.value.code == CODE_REQUEST_EXPIRED

    new_id, token = owned.request_binding(AGENT, OWNER, idempotency_key="k-1")

    assert new_id != old_id and token
    assert _actions(owned) == ["request", "expire", "request"]


def test_rerequest_with_a_key_of_a_rejected_request_replays_it(owned):
    """未过期的重放语义不变：同 id、不重发 token（rejected 也是既有重放语义）。"""
    request_id, _ = owned.request_binding(AGENT, OWNER, idempotency_key="k-1")
    owned.reject(request_id, OWNER)

    again_id, again_token = owned.request_binding(AGENT, OWNER, idempotency_key="k-1")

    assert again_id == request_id
    assert again_token == ""
    assert _actions(owned) == ["request", "reject"]


def test_concurrent_rerequests_after_expiry_mint_exactly_one_new_request(owned):
    """并发同键重发：``BEGIN IMMEDIATE`` 串行化 ⇒ 只签一条新请求，另一个读到重放。"""
    old_id, _ = owned.request_binding(AGENT, OWNER, idempotency_key="k-1", ttl_seconds=0)

    def job():
        with OwnershipStore() as store:
            return store.request_binding(AGENT, OWNER, idempotency_key="k-1")

    results = _run_in_threads(job, job)

    assert [kind for kind, _ in results] == ["ok", "ok"], results
    ids = {payload[0] for _, payload in results}
    assert len(ids) == 1, f"同键只能签一条新请求：{results}"
    assert ids.pop() != old_id
    tokens = sorted(payload[1] for _, payload in results)
    assert tokens.count("") == 1, f"一个赢家拿到明文，另一个是重放：{results}"
    assert _actions(owned) == ["request", "expire", "request"]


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


# ══════════════════════════════════════════════════════════════════
#  9. 并发 · 条件更新（#28 P3）
# ══════════════════════════════════════════════════════════════════
#
# 这一组验的是三件**互相独立**的事，别混着看：
#
# 1. **并发下的账本自洽**（线程）：``revision`` 只增一次、事件不重复、
#    不会出现「撤销了但旧 revision 还能过 gate」。这部分靠 ``BEGIN IMMEDIATE``
#    串行化写者，输家看到的必然是赢家提交后的现状。
# 2. **CAS 判据本身**（注入）：读到的那一版在写之前变了 ⇒ ``revision_conflict``
#    + 整笔回滚。SQLite 的写锁让这个窗口难以靠线程**稳定**造出来，所以用
#    可复现的注入覆盖同一分支（见 :func:`_inject_competing_update` 的说明）。
# 3. **失败事务不留痕**：冲突之后绑定 / 授权 / 事件仍是冲突前的样子，
#    且**重试能成功** —— 「回滚干净」不是靠读代码相信的，是靠重试验出来的。


def _run_in_threads(*jobs):
    """同时起 N 个线程跑 ``jobs``（``Barrier`` 对齐起点，不用 sleep 猜时序）。

    每个 job 自己开一个 :class:`OwnershipStore`（独立 sqlite 连接）：共用一条连接
    开不出真并发 —— 那只是同一事务里的顺序调用，测不到写锁。
    """
    barrier = threading.Barrier(len(jobs))
    results: list[tuple[str, Any]] = [("missing", None)] * len(jobs)

    def runner(index: int, job) -> None:
        barrier.wait()
        try:
            results[index] = ("ok", job())
        except OwnershipError as exc:  # 领域拒绝是预期结局之一，不是测试失败
            results[index] = ("error", exc.code)
        except BaseException as exc:  # noqa: BLE001 - 其它异常必须显形，不能被吞掉
            results[index] = ("boom", exc)

    threads = [
        threading.Thread(target=runner, args=(index, job), name=f"race-{index}")
        for index, job in enumerate(jobs)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    stuck = [thread.name for thread in threads if thread.is_alive()]
    assert not stuck, f"线程 30s 内没结束（疑似死锁）：{stuck}"
    assert [kind for kind, _ in results].count("boom") == 0, results
    return results


def _revoke_job(actor: str = OWNER, kind: str = "human"):
    def job():
        with OwnershipStore() as store:
            return store.revoke(AGENT, actor, kind)

    return job


def _confirm_job(request_id: str, actor: str, grants=None):
    def job():
        with OwnershipStore() as store:
            return store.confirm(request_id, actor, initial_grants=grants)

    return job


def _grants_job(grants):
    def job():
        with OwnershipStore() as store:
            return store.set_grants(AGENT, OWNER, grants)

    return job


def _inject_competing_update(monkeypatch, *, times: int = 1) -> dict[str, int]:
    """在「事务内读到当前行」之后注入一条竞争 UPDATE，制造 CAS 必失败的那一版。

    为什么**不**靠线程时序：``BEGIN IMMEDIATE`` 会把写者串行化，两个线程几乎总是
    「赢家提交 → 输家读到新现状」，于是输家走的是幂等分支 / ``agent_not_bound``
    —— 那是另一条正确的路径，覆盖不到「读到旧值、写时已变」这个分支。硬要制造它
    就得靠 sleep 卡窗口，那是拿调度器当断言（CI 上必闪）。

    这里改成**可复现的注入**：领域层的 :func:`shepherd.identity_ownership._ownership_row`
    被包一层，第一次读之后立刻在**同一条连接**上把 ``revision`` 推进一格。接着
    那条 CAS 的 ``WHERE ... AND revision = <读到的旧值>`` 必然命中 0 行 —— 判据
    本身（读到的这一版还在不在）被精确命中，与谁先谁后无关。

    Returns:
        计数器：``{"left": n}``，跑完应为 0（证明注入确实发生过）。
    """
    state = {"left": times}
    original = ownership_module._ownership_row

    def racing(conn, agent_uid):
        row = original(conn, agent_uid)
        if state["left"] > 0 and row is not None:
            state["left"] -= 1
            conn.execute(
                "UPDATE agent_ownership SET revision = revision + 1, updated_at = ?"
                " WHERE agent_uid = ?",
                ("2000-01-01 00:00:00", agent_uid),
            )
        return row

    monkeypatch.setattr(ownership_module, "_ownership_row", racing)
    return state


# ── 9.1 两次撤销并发 ────────────────────────────────────────────────


def test_two_concurrent_revokes_write_one_event_and_one_revision(owned):
    """两个撤销同时到：只有一个真的写；``revision`` 只 +1、只有一条 revoke 事件。"""
    _bind(owned)

    results = _run_in_threads(_revoke_job(), _revoke_job())

    for kind, payload in results:
        if kind == "error":
            # 输家要么幂等拿到现状，要么明说「你读到的那一版没了」——不能是别的
            assert payload == CODE_REVISION_CONFLICT
        else:
            assert payload.status == "revoked"

    binding = owned.get_binding(AGENT)
    assert binding is not None
    assert (binding.status, binding.revision) == ("revoked", 2)
    assert _actions(owned) == ["request", "confirm", "revoke"]
    assert [event["revision"] for event in owned.list_events(AGENT)] == [1, 1, 2]


# ── 9.2 确认 vs 撤销 ────────────────────────────────────────────────


def test_confirm_racing_revoke_leaves_one_consistent_state(owned):
    """换绑确认与管理员撤销同时到：最终只能是 active 或 revoked 之一。

    两种结局都合法（谁先提交谁说了算），所以断言的是**共同不变量**：

    - ``revision`` 在事件账本里只增，事件数与结局对得上（不重复、不跳）；
    - 撤销之前签发的凭据（revision 1 / 2）在两种结局下都过不了 gate；
    - 若是「先确认后撤销」，绑已撤 —— 就算版本对齐（3）也不放行。
    """
    _bind(owned, key="k-old", owner=OWNER)  # revision 1
    owned.revoke(AGENT, OWNER)  # revision 2 · revoked
    request_id, _ = owned.request_binding(AGENT, OTHER, idempotency_key="k-new")

    results = _run_in_threads(
        _confirm_job(request_id, OTHER),
        _revoke_job(KEEPER, "admin"),  # 管理员撤谁都可以，不必是当前 owner
    )
    kinds = [kind for kind, _ in results]
    assert "boom" not in kinds
    assert kinds.count("ok") >= 1  # 至少一个动作真的落地

    binding = owned.get_binding(AGENT)
    events = owned.list_events(AGENT)
    actions = [event["action"] for event in events]
    # 只有「改绑定」的三类事件推进版本线（``request`` 事件固定记 revision=1，
    # 它记的是「请求自己那一版」，不参与绑定版本单调性）
    binding_actions = ("confirm", "regrant", "revoke")
    revisions = [e["revision"] for e in events if e["action"] in binding_actions]

    assert binding is not None
    assert binding.owner_uid == OTHER  # 换绑成功之后 owner 就是新的人
    assert revisions == sorted(revisions), "事件账本里的 revision 不许回退"
    assert actions.count("regrant") == 1  # 换绑只发生一次
    assert actions.count("confirm") == 1  # 首次绑定也只发生一次

    assert not _credential_usable(binding, 1)  # 首绑的旧凭据
    assert not _credential_usable(binding, 2)  # 撤销后、换绑前的版本

    if binding.status == "active":
        # 撤销先跑：那时行已是 revoked ⇒ 幂等返回，没写事件
        assert binding.revision == 3
        assert actions.count("revoke") == 1
    else:
        assert binding.status == "revoked"
        assert binding.revision == 4
        assert actions.count("revoke") == 2
        assert actions[-1] == "revoke"
        assert not _credential_usable(binding, 3)  # 撤了就是撤了，版本对齐也不放行


# ── 9.3 改授权 vs 撤销 ──────────────────────────────────────────────


def test_set_grants_racing_revoke_never_grants_a_revoked_row(owned):
    """改授权与撤销同时到：要么授权先落地再被撤，要么直接 ``agent_not_bound``。

    🔴 绝不允许的结局：行已经 revoked，却还被写进了新的授权集合（那意味着
    「撤销之后仍能改授权」，权限会从撤销里漏出去）。
    """
    _bind(owned)  # revision 1
    new_grants = ["issue:read", "task:manage"]

    results = _run_in_threads(_grants_job(new_grants), _revoke_job())
    grants_kind, grants_payload = results[0]
    revoke_kind, revoke_payload = results[1]
    assert revoke_kind == "ok", revoke_payload  # 撤销没别人抢，必然成功

    binding = owned.get_binding(AGENT)
    events = owned.list_events(AGENT)
    actions = [event["action"] for event in events]

    assert binding is not None and binding.status == "revoked"

    if grants_kind == "ok":
        # 改授权赢了：revision 2（授权）→ 3（撤销），授权按新集合落地
        assert binding.revision == 3
        assert _grants(owned) == {(scope, "self") for scope in new_grants}
        revoke_events = [event for event in events if event["action"] == "revoke"]
        grant_events = [event for event in events if event["action"] == "grant"]
        assert len(grant_events) == 1 and len(revoke_events) == 1
        # 授权事件必须**早于**撤销事件 —— 否则就是「撤销后还在写授权」
        assert grant_events[0]["revision"] < revoke_events[0]["revision"]
    else:
        # 撤销赢了：改授权看到的是 revoked 行 ⇒ agent_not_bound，授权表原样
        assert grants_payload == CODE_AGENT_NOT_BOUND
        assert binding.revision == 2
        assert _grants(owned) == {(scope, "self") for scope in DEFAULT_SELF_GRANTS}
        assert "grant" not in actions


# ── 9.4 同一请求两次确认 ────────────────────────────────────────────


def test_concurrent_confirms_of_the_same_request_stay_idempotent(owned):
    """同一请求并发确认两次：幂等 —— 事件不重复、revision 不加第二遍。"""
    request_id, _ = owned.request_binding(AGENT, OWNER, idempotency_key="k-1")

    results = _run_in_threads(
        _confirm_job(request_id, OWNER), _confirm_job(request_id, OWNER)
    )

    assert [kind for kind, _ in results] == ["ok", "ok"], results
    bindings = [payload for _, payload in results]
    assert {binding.revision for binding in bindings} == {1}
    assert {binding.status for binding in bindings} == {"active"}
    assert _actions(owned) == ["request", "confirm"]
    assert _grants(owned) == {(scope, "self") for scope in DEFAULT_SELF_GRANTS}


# ── 9.5 两个不同请求争同一 agent ────────────────────────────────────


def test_two_requests_racing_for_one_agent_never_double_activate(owned):
    """两条请求同时确认：一个 active，另一个 ``ownership_exists``，不能双 active。"""
    request_owner, _ = owned.request_binding(AGENT, OWNER, idempotency_key="k-a")
    request_other, _ = owned.request_binding(AGENT, OTHER, idempotency_key="k-b")

    results = _run_in_threads(
        _confirm_job(request_owner, OWNER), _confirm_job(request_other, OTHER)
    )
    kinds = [kind for kind, _ in results]
    assert kinds.count("ok") == 1, results
    assert [payload for kind, payload in results if kind == "error"] == [
        CODE_OWNERSHIP_EXISTS
    ]

    binding = owned.get_binding(AGENT)
    assert binding is not None
    assert (binding.status, binding.revision) == ("active", 1)
    assert binding.owner_uid in (OWNER, OTHER)
    assert _actions(owned).count("confirm") == 1
    # 输家的请求仍是 pending（没有半截「已确认」状态）
    statuses = sorted(
        owned.get_request(request_id).status
        for request_id in (request_owner, request_other)
    )
    assert statuses == ["confirmed", "pending"]


# ── 9.6 CAS 分支（注入，不靠线程时序）────────────────────────────────


def test_revoke_revision_conflict_rolls_back_and_retry_succeeds(owned, monkeypatch):
    """撤销时「读到的那一版」变了 ⇒ ``revision_conflict``，且一行都没写。"""
    _bind(owned)
    state = _inject_competing_update(monkeypatch)

    with pytest.raises(OwnershipError) as excinfo:
        owned.revoke(AGENT, OWNER)

    assert excinfo.value.code == CODE_REVISION_CONFLICT
    assert state["left"] == 0  # 注入确实发生过（不是「因为没触发所以通过」）
    # 整笔回滚：连注入的那格 revision 都没留下
    binding = owned.get_binding(AGENT)
    assert binding is not None
    assert (binding.status, binding.revision) == ("active", 1)
    assert _actions(owned) == ["request", "confirm"]

    # 冲突重试是安全的：重读之后同样的调用就能过
    retried = owned.revoke(AGENT, OWNER)
    assert (retried.status, retried.revision) == ("revoked", 2)
    assert _actions(owned) == ["request", "confirm", "revoke"]


def test_set_grants_revision_conflict_rolls_back_grants(owned, monkeypatch):
    """改授权冲突 ⇒ 授权表**原样**（不能半笔：换了授权却没过版本）。"""
    _bind(owned)
    _inject_competing_update(monkeypatch)

    with pytest.raises(OwnershipError) as excinfo:
        owned.set_grants(AGENT, OWNER, ["task:manage"])

    assert excinfo.value.code == CODE_REVISION_CONFLICT
    assert owned.get_binding(AGENT).revision == 1
    assert _grants(owned) == {(scope, "self") for scope in DEFAULT_SELF_GRANTS}
    assert _actions(owned) == ["request", "confirm"]

    retried = owned.set_grants(AGENT, OWNER, ["task:manage"])
    assert retried.revision == 2
    assert _grants(owned) == {("task:manage", "self")}


def test_confirm_regrant_revision_conflict_leaves_request_pending(owned, monkeypatch):
    """换绑确认冲突 ⇒ 绑定、授权、请求状态、事件一条都不写。"""
    _bind(owned, key="k-old", owner=OWNER)  # revision 1
    owned.revoke(AGENT, OWNER)  # revision 2 · revoked
    request_id, _ = owned.request_binding(AGENT, OTHER, idempotency_key="k-new")
    grants_before = _grants(owned)

    _inject_competing_update(monkeypatch)
    with pytest.raises(OwnershipError) as excinfo:
        owned.confirm(request_id, OTHER)

    assert excinfo.value.code == CODE_REVISION_CONFLICT
    binding = owned.get_binding(AGENT)
    assert binding is not None
    assert (binding.status, binding.revision) == ("revoked", 2)
    assert binding.owner_uid == OWNER
    assert owned.get_request(request_id).status == "pending"  # 请求没被标成 confirmed
    assert _grants(owned) == grants_before
    # 两次 request（首绑 + 换绑申请）+ confirm + revoke —— 冲突没写第五条
    assert _actions(owned) == ["request", "confirm", "revoke", "request"]

    # 重读后重试就能落地（revision 继续递增）
    rebound = owned.confirm(request_id, OTHER)
    assert (rebound.status, rebound.revision, rebound.owner_uid) == ("active", 3, OTHER)
    assert _actions(owned) == ["request", "confirm", "revoke", "request", "regrant"]


def test_revision_conflict_is_a_registered_stable_code(owned):
    """新码在领域层 ``__all__`` 里（一个码只有一个真源，别的层只引用）。"""
    assert CODE_REVISION_CONFLICT == "revision_conflict"
    assert "CODE_REVISION_CONFLICT" in ownership_module.__all__
    assert ownership_module.CODE_REVISION_CONFLICT == CODE_REVISION_CONFLICT


# ── #51 P5a · 默认授权回填（backfill_default_grants）────────────────────


def _zero_grant_binding(store: OwnershipStore, agent: str = AGENT, owner: str = OWNER):
    """造「有 active 绑定、但零授权」的形态 —— P5a 之前直接写表留下的那种。"""
    _bind(store, key=f"k-{agent}", agent=agent, owner=owner)
    return store.set_grants(agent, owner, [])


def test_backfill_fills_defaults_only_for_zero_grant_agents(owned):
    """有绑定零授权 ⇒ 补默认七项；已有授权 ⇒ 跳过（不覆盖人的决定）。"""
    _zero_grant_binding(owned, AGENT)
    _bind(owned, key="k-2", agent=AGENT2)  # confirm 自带默认七项

    report = owned.backfill_default_grants()

    assert report["dry_run"] is False
    assert report["scanned"] == 2
    assert report["backfilled"] == [AGENT]
    assert report["skipped"] == [AGENT2]
    assert _grants(owned, AGENT) == {(scope, "self") for scope in DEFAULT_SELF_GRANTS}
    assert _actions(owned, AGENT)[-1] == "grant"


def test_backfill_is_idempotent(owned):
    """跑第二遍：没有要补的，不新增行、不再写事件。"""
    _zero_grant_binding(owned)
    first = owned.backfill_default_grants()
    events_after_first = len(owned.list_events(AGENT))
    grants_after_first = _grants(owned)

    second = owned.backfill_default_grants()

    assert first["backfilled"] == [AGENT]
    assert second["backfilled"] == []
    assert second["skipped"] == [AGENT]
    assert _grants(owned) == grants_after_first
    assert len(owned.list_events(AGENT)) == events_after_first


def test_backfill_dry_run_writes_nothing(owned, identity_db):
    """``dry_run`` 只报告要补谁：授权行与事件一条都不多。"""
    _zero_grant_binding(owned)
    before_bytes = identity_db.read_bytes()
    events_before = owned.list_events(AGENT)

    report = owned.backfill_default_grants(dry_run=True)

    assert report["dry_run"] is True
    assert report["backfilled"] == [AGENT]
    assert _grants(owned) == set()
    assert owned.list_events(AGENT) == events_before
    assert identity_db.read_bytes() == before_bytes


def test_backfill_skips_revoked_bindings(owned):
    """``revoked`` 的绑定一行都不动：它的授权基线要靠重新 request+confirm 重建。"""
    _bind(owned)
    owned.revoke(AGENT, OWNER, reason="测试撤销")
    before_grants = _grants(owned)
    before_events = len(owned.list_events(AGENT))

    report = owned.backfill_default_grants()

    assert report["scanned"] == 0
    assert report["backfilled"] == []
    assert _grants(owned) == before_grants
    assert len(owned.list_events(AGENT)) == before_events


def test_backfill_does_not_bump_revision(owned):
    """不动 revision / 凭据纪元：回填不是授权变更，不该让任何在跑的凭据失效。"""
    binding = _zero_grant_binding(owned)
    assert binding.revision == 2  # request(1) → confirm(1) → set_grants([]) 抬到 2
    assert binding.credential_revision == 1  # 改授权只抬 revision，不抬凭据纪元

    owned.backfill_default_grants()

    after = owned.get_binding(AGENT)
    assert after is not None
    assert (after.revision, after.credential_revision) == (2, 1)
    assert _credential_usable(after, 1) is True


def test_backfill_never_adds_owner_scopes(owned):
    """只补 self 七项：「代表 owner 行动」是 owner 的显式决定，回填不代劳。"""
    _zero_grant_binding(owned)

    owned.backfill_default_grants()

    assert _grants(owned) == {(scope, "self") for scope in DEFAULT_SELF_GRANTS}
    assert all(acting == "self" for _scope, acting in _grants(owned))
    assert not any(scope.endswith(":owner") for scope, _acting in _grants(owned))


def test_backfill_keeps_a_deliberate_subset_untouched(owned):
    """「被刻意收窄到一个子集」与「零授权」在库里不一样：前者跳过。"""
    _bind(owned)
    owned.set_grants(AGENT, OWNER, ["issue:read"])

    report = owned.backfill_default_grants()

    assert report["backfilled"] == []
    assert report["skipped"] == [AGENT]
    assert _grants(owned) == {("issue:read", "self")}


def test_backfill_records_the_actor_in_the_event(owned):
    """离线运维可以留下操作人；缺省记 ``system``（与 set_grants 的事件同表）。"""
    _zero_grant_binding(owned)

    owned.backfill_default_grants(actor_uid=KEEPER)

    event = owned.list_events(AGENT)[-1]
    assert (event["action"], event["actor_uid"], event["actor_kind"]) == (
        "grant",
        KEEPER,
        "system",
    )
    assert event["reason"].startswith("backfill:")


# ── #51 P5b · ``expected_revision`` + 幂等 set_grants ─────────────────────
#
# PUT 语义要求两件事同时在领域层成立：
#
# 1. **同一份集合重复发不产生副作用**（不抬 revision、不写事件）；
# 2. **版本前提不成立就什么都不写**（``expected_revision`` 与事务内读到的
#    ``revision`` 不一致 ⇒ ``revision_conflict``，整笔回滚）。
#
# 幂等与版本检查的先后是判据：版本对不上时**连幂等分支都不进** —— 调用方说
# 「我认为版本是 N」，而现状已是 N+1，哪怕集合碰巧相同，它读到的世界也过期了。


def _grants_job_at(grants, revision: int):
    def job():
        with OwnershipStore() as store:
            return store.set_grants(AGENT, OWNER, grants, expected_revision=revision)

    return job


def test_set_grants_with_expected_revision_bumps_once_and_audits_reason(owned):
    _bind(owned)  # revision 1

    binding = owned.set_grants(
        AGENT, OWNER, ["issue:read"], expected_revision=1, reason="收窄到只读"
    )

    assert (binding.status, binding.revision) == ("active", 2)
    assert _grants(owned) == {("issue:read", "self")}
    event = owned.list_events(AGENT)[-1]
    assert event["action"] == "grant"
    assert int(event["revision"]) == 2
    # 摘要在前、理由在后：摘要仍可被脚本按 `self=...` 解析
    assert event["reason"].startswith("self=issue:read")
    assert "收窄到只读" in event["reason"]


def test_set_grants_with_stale_expected_revision_writes_nothing(owned):
    _bind(owned)  # revision 1

    with pytest.raises(OwnershipError) as excinfo:
        owned.set_grants(AGENT, OWNER, ["issue:read"], expected_revision=7)

    assert excinfo.value.code == CODE_REVISION_CONFLICT
    binding = owned.get_binding(AGENT)
    assert binding is not None
    assert (binding.status, binding.revision) == ("active", 1)
    assert _grants(owned) == {(scope, "self") for scope in DEFAULT_SELF_GRANTS}
    assert _actions(owned) == ["request", "confirm"]


def test_stale_expected_revision_beats_the_noop_branch(owned):
    """版本前提不成立时，即使集合一模一样也 409（不是静默 200）。"""
    _bind(owned)

    with pytest.raises(OwnershipError) as excinfo:
        owned.set_grants(
            AGENT, OWNER, list(DEFAULT_SELF_GRANTS), expected_revision=2
        )

    assert excinfo.value.code == CODE_REVISION_CONFLICT
    assert owned.get_binding(AGENT).revision == 1
    assert _actions(owned) == ["request", "confirm"]


def test_set_grants_identical_set_is_a_noop(owned):
    """逐条相同的集合 ⇒ 原样返回现状：不抬 revision、不写第二条 ``grant`` 事件。"""
    _bind(owned)
    owned.set_grants(AGENT, OWNER, ["issue:read", "file:read"])  # revision 2（真的变了）
    events_before = len(owned.list_events(AGENT))

    again = owned.set_grants(
        AGENT, OWNER, ["file:read", "issue:read", "issue:read"], expected_revision=2
    )

    assert again.revision == 2
    assert len(owned.list_events(AGENT)) == events_before
    assert _grants(owned) == {("issue:read", "self"), ("file:read", "self")}


def test_noop_set_grants_keeps_credentials_usable(owned):
    """幂等不改 revision ⇒ 在跑的凭据不该被打成 ``authz_stale``。"""
    _bind(owned)
    binding = owned.get_binding(AGENT)
    assert binding is not None

    owned.set_grants(AGENT, OWNER, list(DEFAULT_SELF_GRANTS), expected_revision=1)

    after = owned.get_binding(AGENT)
    assert after is not None and after.revision == 1
    assert _credential_usable(after, 1) is True


def test_two_concurrent_set_grants_with_the_same_expected_revision_bump_once(owned):
    """两个并发 PUT 都读到 revision 1：只有一个落地，另一个 ``revision_conflict``。"""
    _bind(owned)  # revision 1
    target = ["issue:read", "task:work"]

    results = _run_in_threads(_grants_job_at(target, 1), _grants_job_at(target, 1))

    kinds = [kind for kind, _ in results]
    assert kinds.count("ok") == 1, results
    assert [payload for kind, payload in results if kind == "error"] == [
        CODE_REVISION_CONFLICT
    ]

    binding = owned.get_binding(AGENT)
    assert binding is not None
    assert (binding.status, binding.revision) == ("active", 2)
    assert _grants(owned) == {(scope, "self") for scope in target}
    assert _actions(owned) == ["request", "confirm", "grant"]


def test_set_grants_job_racing_revoke_with_expected_revision_is_safe(owned):
    """带版本的改授权与撤销并发：结局只有「授权先落地再被撤」或 ``agent_not_bound``。"""
    _bind(owned)  # revision 1

    results = _run_in_threads(_grants_job_at(["issue:read"], 1), _revoke_job())
    grants_kind, grants_payload = results[0]
    revoke_kind, _revoke_payload = results[1]
    assert revoke_kind == "ok"

    binding = owned.get_binding(AGENT)
    assert binding is not None and binding.status == "revoked"
    if grants_kind == "ok":
        # 授权赢了 → revision 2（授权）→ 3（撤销）
        assert binding.revision == 3
        assert _grants(owned) == {("issue:read", "self")}
    else:
        # 撤销先提交 ⇒ 改授权撞 ``agent_not_bound`` 或版本冲突，授权表保持基线
        assert grants_payload in {CODE_AGENT_NOT_BOUND, CODE_REVISION_CONFLICT}
        assert binding.revision == 2
        assert _grants(owned) == {(scope, "self") for scope in DEFAULT_SELF_GRANTS}


def test_set_grants_rejects_a_non_integer_expected_revision(owned):
    """领域层不替接口层判形状，但绝不会拿非整数去和 ``revision`` 比较（fail closed）。"""
    _bind(owned)

    with pytest.raises(OwnershipError) as excinfo:
        owned.set_grants(AGENT, OWNER, ["issue:read"], expected_revision="1")

    assert excinfo.value.code == CODE_REVISION_CONFLICT
    assert owned.get_binding(AGENT).revision == 1


# ── #395 · 默认授权开关（``set_default_authorization`` / ``owner:delegate``）───────


def test_delegate_scope_belongs_to_the_owner_dimension():
    """开关型作用域只描述「代表 owner 行动」：维度必须是 ``owner``，否则不可修不可用。"""
    assert ownership_module.OWNER_DELEGATE_SCOPE == "owner:delegate"
    assert ownership_module.scope_acting_as("owner:delegate") == "owner"
    assert "owner:delegate" in ownership_module.GRANTABLE_SCOPES
    assert "owner:delegate" not in ownership_module.NEVER_GRANTABLE_SCOPES
    # 不进默认 self 七项、也不在 self 作用域表里 —— 它永远不会被自动授予
    assert "owner:delegate" not in DEFAULT_SELF_GRANTS
    assert "owner:delegate" not in ownership_module.SELF_SCOPES


def test_default_authorization_off_by_default(owned):
    _, _, _ = _bind(owned)
    grants = owned.list_grants(AGENT)

    assert ownership_module.default_authorization_enabled(grants) is False


def test_enabling_default_authorization_adds_only_the_delegate_row(owned):
    """打开 = 加一行 ``(owner:delegate, owner)``，其余授权一条不动。"""
    _bind(owned)
    before = _grants(owned)

    updated = owned.set_default_authorization(AGENT, OWNER, enabled=True)

    assert updated.revision == 2
    assert _grants(owned) == before | {("owner:delegate", "owner")}
    assert ownership_module.default_authorization_enabled(owned.list_grants(AGENT)) is True


def test_default_authorization_toggle_is_idempotent(owned):
    """状态已经是目标值 ⇒ 原样返回：不抬 revision、不写第二条事件。"""
    _bind(owned)
    owned.set_default_authorization(AGENT, OWNER, enabled=True)
    events_before = len(owned.list_events(AGENT))

    again = owned.set_default_authorization(AGENT, OWNER, enabled=True, expected_revision=2)

    assert again.revision == 2
    assert len(owned.list_events(AGENT)) == events_before
    assert ("owner:delegate", "owner") in _grants(owned)


def test_disabling_default_authorization_removes_only_the_delegate_row(owned):
    """关闭 = **只**删 ``owner:delegate``；self 七项与已有 ``:owner`` 授权原样保留。"""
    _bind(owned)
    owned.set_grants(AGENT, OWNER, list(DEFAULT_SELF_GRANTS) + ["issue:read:owner"])
    owned.set_default_authorization(AGENT, OWNER, enabled=True)
    before = _grants(owned)

    updated = owned.set_default_authorization(AGENT, OWNER, enabled=False)

    assert updated.revision == 4
    assert _grants(owned) == before - {("owner:delegate", "owner")}
    assert ("issue:read:owner", "owner") in _grants(owned)
    assert {(scope, "self") for scope in DEFAULT_SELF_GRANTS} <= _grants(owned)
    assert ownership_module.default_authorization_enabled(owned.list_grants(AGENT)) is False


def test_default_authorization_toggle_writes_one_grant_event(owned):
    """审计：变更写一条 ``grant`` 事件，actor 是切换的人，reason 带开关状态。"""
    _bind(owned)

    owned.set_default_authorization(AGENT, OWNER, enabled=True, reason="长期代管")

    events = owned.list_events(AGENT)
    grant_events = [event for event in events if event["action"] == "grant"]
    assert len(grant_events) == 1
    assert grant_events[0]["actor_uid"] == OWNER
    assert grant_events[0]["actor_kind"] == "human"
    assert "default_authorization=enabled" in grant_events[0]["reason"]
    assert "长期代管" in grant_events[0]["reason"]


def test_default_authorization_requires_an_active_binding(owned):
    with pytest.raises(OwnershipError) as excinfo:
        owned.set_default_authorization(AGENT, OWNER, enabled=True)

    assert excinfo.value.code == CODE_AGENT_NOT_BOUND


def test_default_authorization_requires_the_owner(owned):
    _bind(owned)

    with pytest.raises(OwnershipError) as excinfo:
        owned.set_default_authorization(AGENT, OTHER, enabled=True)

    assert excinfo.value.code == CODE_NOT_OWNER
    assert ("owner:delegate", "owner") not in _grants(owned)


def test_default_authorization_rejects_a_non_boolean_enabled(owned):
    """形状第二道闸（接口层先返 400）：领域层不把 ``"true"`` / ``1`` 当真。"""
    _bind(owned)

    with pytest.raises(OwnershipError) as excinfo:
        owned.set_default_authorization(AGENT, OWNER, enabled="true")  # type: ignore[arg-type]

    assert excinfo.value.code == ownership_module.CODE_INVALID_ENABLED
    assert owned.get_binding(AGENT).revision == 1


def test_default_authorization_respects_expected_revision(owned):
    _bind(owned)
    owned.set_default_authorization(AGENT, OWNER, enabled=True)  # revision 2

    with pytest.raises(OwnershipError) as excinfo:
        owned.set_default_authorization(AGENT, OWNER, enabled=False, expected_revision=1)

    assert excinfo.value.code == CODE_REVISION_CONFLICT
    assert ownership_module.default_authorization_enabled(owned.list_grants(AGENT)) is True


# ── 0.9.1 · #593 · provision_agent（HTTP 开通 · M2）────────────────────────


def test_provision_agent_writes_identity_binding_default_grants_and_event(owned):
    identity_row, binding = owned.provision_agent(
        OWNER, display_name="  文档助手  ", framework="shepherd"
    )

    assert identity_row.kind == "agent"
    assert identity_row.status == "active"
    assert identity_row.display_name == "文档助手"
    assert identity_row.framework == "shepherd"
    assert len(identity_row.uid) == 16

    assert binding.agent_uid == identity_row.uid
    assert binding.owner_uid == OWNER
    assert binding.status == "active"
    assert binding.revision == 1
    assert binding.credential_revision == 1
    assert binding.effective_credential_revision == 1
    assert binding.revoked_at == ""

    grants = owned.list_grants(identity_row.uid)
    assert _grants(owned, identity_row.uid) == {
        (scope, "self") for scope in DEFAULT_SELF_GRANTS
    }
    assert len(grants) == len(DEFAULT_SELF_GRANTS) == 7
    assert all(grant.granted_by == OWNER for grant in grants)
    assert ("owner:delegate", "owner") not in _grants(owned, identity_row.uid)

    events = owned.list_events(identity_row.uid)
    assert len(events) == 1
    event = events[0]
    assert event["action"] == "provision"
    assert event["actor_uid"] == OWNER
    assert event["actor_kind"] == "human"
    assert event["owner_uid"] == OWNER
    assert event["request_id"] == ""
    assert event["revision"] == 1
    assert event["reason"] == ownership_module._scope_summary(
        ownership_module.normalize_grants(DEFAULT_SELF_GRANTS)
    )


def test_provision_agent_rejects_a_malformed_owner_uid(owned):
    with pytest.raises(OwnershipError) as excinfo:
        owned.provision_agent("not-a-uid")

    assert excinfo.value.code == CODE_INVALID_UID


def test_provision_agent_rolls_back_every_table_when_a_step_fails(owned, monkeypatch):
    def _boom(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(ownership_module, "_event", _boom)
    before = {
        table: owned.store.connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
        for table in TABLES
    }
    identities_before = owned.store.connection.execute(
        "SELECT COUNT(*) FROM identities"
    ).fetchone()[0]

    with pytest.raises(RuntimeError):
        owned.provision_agent(OWNER, display_name="失败", framework="shepherd")

    assert owned.store.connection.execute(
        "SELECT COUNT(*) FROM identities"
    ).fetchone()[0] == identities_before
    for table, count in before.items():
        assert owned.store.connection.execute(
            f"SELECT COUNT(*) FROM {table}"
        ).fetchone()[0] == count


def test_provision_agent_is_not_idempotent_two_calls_two_identities(owned):
    first, first_binding = owned.provision_agent(OWNER, display_name="一号")
    second, second_binding = owned.provision_agent(OWNER, display_name="二号")

    assert first.uid != second.uid
    assert first_binding.agent_uid == first.uid
    assert second_binding.agent_uid == second.uid
    assert {b.agent_uid for b in owned.list_agents_of(OWNER)} >= {first.uid, second.uid}
