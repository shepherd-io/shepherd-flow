"""外部身份只读解析 · ``GET /v1/identities/lookup``（API 级验收）。

真源：``docs/design/access-and-membership.md`` §三.1（外部身份解析）/
``docs/contracts/api-v1.yaml``（路径、字段、错误码）。

本卡验收（看板卡「外部身份 issuer/tenant/sub 只读解析」）：

1. 已知映射 ⇒ 200 + 有效 uid / kind / status / handle / display_name
2. 未知映射 ⇒ 200 ``status=never_provisioned``（**不是** 4xx，也不是 503）
3. 未知 issuer / 租户不在登记表 / 已停用 / 非人类 / 歧义绑定 ⇒ 各自明确的拒绝码
4. 跨租户**不回落**到第一个匹配
5. 重复调用结果稳定，且**数据库零写入**（账本文件哈希不变、审计表不增行）

纪律：判据是**调用点行为**（HTTP 响应 + 账本现场），不是「函数存在」。
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path

import pytest
from _api_world import World

from shepherd import identity, identity_lookup
from shepherd.identity_store import IdentityStore

#: 与嵌入窗写入方同口径的渠道名（issuer:tenant）。
ISSUER = "workbench"
TENANT = "acme"
OTHER_TENANT = "globex"
SUB = "user-42"
#: 三个合法 uid（16 位 Crockford Base32）。
UID_A = "AAAA1111BBBB2222"
UID_B = "CCCC3333DDDD4444"
UID_AGENT = "EEEE5555FFFF6666"
LOOKUP = "/v1/identities/lookup"


# ── fixtures ──────────────────────────────────────────────────────────


@pytest.fixture(autouse=True)
def identity_db(tmp_path, monkeypatch):
    """每个用例一个独立身份库 + 一份登记表（绝不落进真实 ``~/.shepherd``）。"""
    path = tmp_path / "identity" / "identity.db"
    path.parent.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(path))
    monkeypatch.setenv(
        identity_lookup.ISSUERS_ENV,
        json.dumps({ISSUER: [TENANT, OTHER_TENANT]}),
    )
    with IdentityStore(str(path)):
        pass  # 建表：账本必须先存在（存在性是「读不动 ⇒ 503」的前提）
    return str(path)


@pytest.fixture
def world(tmp_path):
    world = World(tmp_path / "world")
    yield world
    world.close()


@pytest.fixture
def token(world):
    """一把有效的服务凭据（读接口只要求「凭据有效」，与 identity_detail 同级）。"""
    return world.mint("service-lookup-agent")


def provision(
    uid: str,
    *,
    sub: str = SUB,
    tenant: str = TENANT,
    claim: str = "user_id",
    scope: str = "tenant",
    kind: str = "human",
    status: str = "active",
    handle: str = "",
    display_name: str = "",
    issuer: str = ISSUER,
) -> str:
    """在账本里造一条「外部身份 → uid」映射（**写侧**：本接口自己不写）。"""
    with IdentityStore() as store:
        existing = store.get_identity(uid)
        if existing is None:
            store.create_identity(
                kind,
                uid=uid,
                handle=handle or None,
                display_name=display_name or f"name-{uid[-4:]}",
                status=status,
            )
        elif status != existing.status:
            store.set_status(uid, status)
        store.bind(f"{issuer}:{tenant}", claim, sub, uid, scope=scope, created_by="test")
    return uid


def call(world, token, *, issuer=ISSUER, tenant=TENANT, sub=SUB):
    query = f"?issuer={issuer}&tenant={tenant}&sub={sub}"
    return world.get(LOOKUP + query, token=token)


def _table_counts(db_path: str) -> dict[str, int]:
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        return {
            name: int(conn.execute(f"SELECT COUNT(*) FROM {name}").fetchone()[0])
            for name in ("identities", "account_bindings", "identity_unresolved")
        }
    finally:
        conn.close()


def _sha256(path: str) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


# ── 1. 已知映射 ──────────────────────────────────────────────────────


def test_known_mapping_returns_the_provisioned_uid(world, token):
    provision(UID_A, handle="alice", display_name="Alice")

    response = call(world, token)

    assert response.status == 200
    assert response.payload == {
        "issuer": ISSUER,
        "tenant": TENANT,
        "exists": True,
        "status": "active",
        "uid": UID_A,
        "kind": "human",
        "handle": "alice",
        "display_name": "Alice",
    }


def test_sub_is_matched_verbatim_case_sensitive(world, token):
    """``sub`` 是外部系统的**不透明**标识：折大小写就等于把两个人并成一个。"""
    provision(UID_A, sub="User-42")

    assert call(world, token, sub="user-42").payload["exists"] is False
    assert call(world, token, sub="User-42").payload["uid"] == UID_A


# ── 2. 未开通：200 + never_provisioned ───────────────────────────────


def test_unknown_mapping_is_never_provisioned_not_an_error(world, token):
    provision(UID_A, sub="someone-else")

    response = call(world, token)

    assert response.status == 200
    assert response.payload == {
        "issuer": ISSUER,
        "tenant": TENANT,
        "exists": False,
        "status": "never_provisioned",
        "uid": None,
    }


def test_revoked_binding_is_never_provisioned(world, token):
    """解绑 = 换人：旧映射不再指向任何人（也不泄露前任 uid）。"""
    provision(UID_A)
    with IdentityStore() as store:
        assert store.unbind(f"{ISSUER}:{TENANT}", "user_id", SUB) is True

    response = call(world, token)

    assert response.status == 200
    assert response.payload["exists"] is False
    assert response.payload["status"] == "never_provisioned"


def test_app_scoped_binding_cannot_carry_identity(world, token):
    """``app`` / ``local`` 级标识只能承担路由（unified-uid §二）⇒ 不算开通。"""
    provision(UID_A, scope="app")

    response = call(world, token)

    assert response.status == 200
    assert response.payload["status"] == "never_provisioned"


# ── 3. 明确拒绝 ──────────────────────────────────────────────────────


def test_unknown_issuer_is_refused(world, token):
    provision(UID_A)

    response = call(world, token, issuer="unregistered")

    assert response.status == 403
    assert response.payload["code"] == "unknown_issuer"


def test_empty_registry_fails_closed(world, token, monkeypatch):
    """没登记任何 issuer ⇒ 一个都不认（不是「都当未开通」）。"""
    provision(UID_A)
    monkeypatch.delenv(identity_lookup.ISSUERS_ENV, raising=False)

    response = call(world, token)

    assert response.status == 403
    assert response.payload["code"] == "unknown_issuer"


def test_tenant_outside_the_issuer_registry_is_refused(world, token):
    provision(UID_A)

    response = call(world, token, tenant="partner-x")

    assert response.status == 403
    assert response.payload["code"] == "tenant_not_allowed"


def test_cross_tenant_never_falls_back_to_the_first_match(world, token):
    """同一 ``sub`` 在另一个租户里开通 ⇒ 本租户必须答「未开通」，不许串号。"""
    provision(UID_A, tenant=OTHER_TENANT)

    response = call(world, token, tenant=TENANT)

    assert response.status == 200
    assert response.payload["exists"] is False
    assert response.payload["uid"] is None


def test_disabled_identity_is_refused(world, token):
    provision(UID_A, status="disabled")

    response = call(world, token)

    assert response.status == 403
    assert response.payload["code"] == "identity_disabled"


def test_agent_identity_is_not_a_human_answer(world, token):
    provision(UID_AGENT, kind="agent")

    response = call(world, token)

    assert response.status == 403
    assert response.payload["code"] == "identity_not_human"


def test_ambiguous_binding_is_refused(world, token):
    """同一 external_id 挂在两个 claim 下、指向不同 uid ⇒ 歧义（不选第一个）。"""
    provision(UID_A, claim="user_id")
    provision(UID_B, claim="member_id")

    response = call(world, token)

    assert response.status == 409
    assert response.payload["code"] == "ambiguous_binding"


def test_dangling_binding_is_refused(world, token, identity_db):
    """绑定指向账本里不存在的 uid（外键本该挡住）⇒ 数据损坏，明确拒绝。"""
    a_uid = identity.mint_uid()
    conn = sqlite3.connect(identity_db)  # 直连：默认 foreign_keys=OFF
    try:
        conn.execute(
            "INSERT INTO account_bindings"
            " (channel, claim, external_id, uid, scope, label, created_by,"
            "  created_at, updated_at, revoked_at)"
            " VALUES (?, 'user_id', ?, ?, 'tenant', '', 'test', '2026-01-01', '2026-01-01', NULL)",
            (f"{ISSUER}:{TENANT}", SUB, a_uid),
        )
        conn.commit()
    finally:
        conn.close()

    response = call(world, token)

    assert response.status == 409
    assert response.payload["code"] == "identity_binding_dangling"


def test_missing_ledger_is_503_not_never_provisioned(world, tmp_path, monkeypatch):
    """账本读不动 ≠ 没开通：把「基础设施坏了」说成「这个人不该有账号」是最坏的降级。

    调用方刻意用**人类**凭据：``kind=agent`` 会先撞上运行时归属级（账本读不动 ⇒
    没有可用的归属事实 ⇒ ``agent_not_bound``），那就测不到本接口自己的降级语义了。
    本用例的被测对象是 ``GET /v1/identities/lookup`` 的缺失账本分支，不是归属 gate。
    """
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(tmp_path / "absent" / "identity.db"))
    human = world.mint("service-lookup-human", kind="human")

    response = call(world, human)

    assert response.status == 503
    assert response.payload["code"] == "identity_ledger_unavailable"


# ── 4. 鉴权与入参 ────────────────────────────────────────────────────


def test_requires_a_credential(world):
    provision(UID_A)

    response = world.get(f"{LOOKUP}?issuer={ISSUER}&tenant={TENANT}&sub={SUB}")

    assert response.status == 401
    assert response.payload["code"] == "unauthorized"


@pytest.mark.parametrize(
    "query, reason",
    [
        (f"?tenant={TENANT}&sub={SUB}", "issuer_empty"),
        (f"?issuer={ISSUER}&sub={SUB}", "tenant_empty"),
        (f"?issuer={ISSUER}&tenant={TENANT}", "sub_empty"),
        (f"?issuer=https%3A%2F%2Fidp.example.com&tenant={TENANT}&sub={SUB}", "issuer_shape"),
        (f"?issuer={ISSUER}&tenant=Acme%20Inc&sub={SUB}", "tenant_shape"),
    ],
)
def test_malformed_parameters_are_400(world, token, query, reason):
    provision(UID_A, sub=SUB)

    response = world.get(LOOKUP + query, token=token)

    assert response.status == 400
    assert response.payload["code"] == "invalid_argument"
    assert response.payload["details"]["reason"] == reason


def test_client_supplied_identity_is_rejected(world, token):
    """客户端不许自带 uid（「不许自己拼 UID」的可执行版本）。"""
    provision(UID_A)

    response = world.get(
        f"{LOOKUP}?issuer={ISSUER}&tenant={TENANT}&sub={SUB}&uid={UID_B}",
        token=token,
    )

    assert response.status == 400
    assert response.payload["details"]["reason"] == "client_supplied_identity"


def test_unknown_parameter_is_rejected(world, token):
    provision(UID_A)

    response = world.get(f"{LOOKUP}?issuer={ISSUER}&tenant={TENANT}&sub={SUB}&x=1", token=token)

    assert response.status == 400
    assert response.payload["details"]["reason"] == "unknown_parameter"


# ── 5. 只读：重复调用稳定 + 零写入 ───────────────────────────────────


def test_repeated_calls_are_stable_and_write_nothing(world, token, identity_db):
    provision(UID_A, handle="alice", display_name="Alice")
    before_hash = _sha256(identity_db)
    before_counts = _table_counts(identity_db)

    payloads = [call(world, token).payload for _ in range(5)]
    misses = [call(world, token, sub="ghost").payload for _ in range(3)]

    assert all(payload == payloads[0] for payload in payloads)
    assert all(item["status"] == "never_provisioned" for item in misses)
    assert _sha256(identity_db) == before_hash, "只读解析改动了身份账本文件"
    assert _table_counts(identity_db) == before_counts
    # 未开通**不写** identity_unresolved：查一下不该让运维看见一条「未识别入站」
    assert before_counts["identity_unresolved"] == 0
