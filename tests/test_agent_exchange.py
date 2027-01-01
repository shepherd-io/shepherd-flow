"""绑定前 bootstrap 最小权限路径 + 绑定后短票换取 + 撤销回收（#93b 验收）。

真源：``docs/design/agent-enrollment.md``、``docs/contracts/api-v1.yaml``。

覆盖：
- enrollment → bootstrap 提交归属申请 POST → bootstrap 读取申请 GET → owner confirm
  → bootstrap exchange 得短票；bootstrap 成功兑换后被消费；
- 普通业务凭据 exchange 仅在 ``authz_revision == binding.effective_credential_revision``
  时可用（0.9.1 · B1 起是**凭据纪元**，不再是授权 CAS 的 ``revision``）；
  改授权不影响长期票；撤销 / 换绑抬纪元后旧票 exchange / 业务调用均 ``authz_stale``；
- bootstrap 不能调普通业务端点 / grants / confirm / 绑定读出（401 audience_mismatch）；
- 撤销绑定回收未过期 enrollment bootstrap 凭据（「撤销 → 重新绑定」后旧 bootstrap
  不能再兑换）；confirm 不回收 bootstrap；
- 无授权时业务调用被拒（grant_missing）；disabled 身份拒绝；
- 现有 portal exchange 仍只允许 human；并发 bootstrap 兑换只有一个赢家、不产生额外身份。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import sqlite3
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import pytest
from _api_world import AUDIENCE, World

from shepherd import agent_enrollment, identity_lookup
from shepherd.api import db as api_db
from shepherd.flow import credentials
from shepherd.identity_store import IdentityStore

ISSUER = "workbench"
TENANT = "acme"
SUB = "agent-93b"
SECRET = "enrollment-secret-93b"
ENROLL_PATH = "/v1/agent-enrollments"
EXCHANGE_PATH = "/v1/auth/agent-exchange"
PORTAL_EXCHANGE_PATH = "/v1/auth/exchange"


# ── fixtures / helpers ────────────────────────────────────────────────


@pytest.fixture
def world(tmp_path):
    w = World(tmp_path / "world")
    try:
        yield w
    finally:
        w.close()


@pytest.fixture
def env(world, tmp_path, monkeypatch):
    identity_path = tmp_path / "identity" / "identity.db"
    identity_path.parent.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(identity_path))
    monkeypatch.setenv("SHEPHERD_FLOW_DB_PATH", world.db_path)
    monkeypatch.setenv(identity_lookup.ISSUERS_ENV, json.dumps({ISSUER: [TENANT]}))
    monkeypatch.setenv(
        agent_enrollment.SECRETS_ENV, json.dumps({f"{ISSUER}:{TENANT}": [SECRET]})
    )
    agent_enrollment.reset_replay_cache()
    with IdentityStore(str(identity_path)):
        pass
    yield str(identity_path)
    agent_enrollment.reset_replay_cache()


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def make_assertion(*, sub: str = SUB) -> str:
    moment = int(time.time())
    body = {
        "iss": ISSUER,
        "tenant": TENANT,
        "sub": sub,
        "iat": moment,
        "exp": moment + 60,
        "jti": uuid.uuid4().hex,
    }
    header = {"alg": "HS256", "typ": "JWT"}
    header_seg = _b64(json.dumps(header, separators=(",", ":"), sort_keys=True).encode())
    payload_seg = _b64(json.dumps(body, separators=(",", ":"), sort_keys=True).encode())
    signing_input = f"{header_seg}.{payload_seg}".encode("ascii")
    signature = hmac.new(SECRET.encode(), signing_input, hashlib.sha256).digest()
    return f"{header_seg}.{payload_seg}.{_b64(signature)}"


def call(
    world: World,
    method: str,
    target: str,
    *,
    token: str | None = None,
    body: Any = None,
    headers: dict[str, str] | None = None,
):
    merged = dict(headers or {})
    if token is not None:
        merged["Authorization"] = f"Bearer {token}"
    if body is None:
        payload = b""
    else:
        payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
        merged.setdefault("Content-Type", "application/json")
    return world.app.handle(method, target, merged, payload)


def enroll(world: World, *, sub: str = SUB) -> tuple[str, str]:
    response = world.app.handle(
        "POST",
        ENROLL_PATH,
        {agent_enrollment.ASSERTION_HEADER: make_assertion(sub=sub)},
        b"",
    )
    assert response.status == 200, response.payload
    return response.payload["uid"], response.payload["enrollment"]["token"]


def make_owner(world: World, *, handle: str = "owner-93b") -> tuple[str, str]:
    with IdentityStore() as store:
        ident = store.create_identity("human", handle=handle, display_name="Owner")
    world.add_account(ident.uid, kind="human")
    token = world.mint(ident.uid, kind="human", label="owner")
    return ident.uid, token


def post_request(
    world: World,
    token: str,
    agent_uid: str,
    owner_uid: str,
    *,
    key: str = "idem-93b-0001",
):
    return call(
        world,
        "POST",
        f"/v1/agents/{agent_uid}/ownership-requests",
        token=token,
        body={"target_owner_uid": owner_uid},
        headers={"Idempotency-Key": key},
    )


def confirm(world: World, request_id: str, owner_token: str):
    return call(
        world,
        "POST",
        f"/v1/agent-ownership/requests/{request_id}/confirm",
        token=owner_token,
        body={},
    )


def exchange(world: World, token: str, body: Any = None):
    return call(world, "POST", EXCHANGE_PATH, token=token, body=body)


def _confirmed_agent(world: World) -> tuple[str, str, str, str]:
    """跑完 enrollment → request → confirm，返回 ``(uid, owner_uid, bootstrap, owner_token)``。"""
    uid, bootstrap = enroll(world)
    owner_uid, owner_token = make_owner(world)
    created = post_request(world, bootstrap, uid, owner_uid)
    assert created.status == 202, created.payload
    confirmed = confirm(world, created.payload["request_id"], owner_token)
    assert confirmed.status == 200, confirmed.payload
    return uid, owner_uid, bootstrap, owner_token


def _key_row(world: World, token: str) -> sqlite3.Row | None:
    conn = sqlite3.connect(world.db_path)
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute(
            "SELECT * FROM agent_keys WHERE key_hash = ?",
            (credentials.hash_api_key(token),),
        ).fetchone()
    finally:
        conn.close()


def _keys_of(world: World, uid: str) -> list[dict[str, Any]]:
    conn = sqlite3.connect(world.db_path)
    conn.row_factory = sqlite3.Row
    try:
        return credentials.list_keys(conn, uid)
    finally:
        conn.close()


def _identity_count(identity_db: str) -> int:
    conn = sqlite3.connect(identity_db)
    try:
        return int(conn.execute("SELECT COUNT(*) FROM identities").fetchone()[0])
    finally:
        conn.close()


# ── 1. bootstrap 申请 / 查询 → confirm → exchange 全流程 ──────────────


def test_bootstrap_full_flow_consumes_bootstrap_and_returns_short_ticket(world, env):
    uid, bootstrap = enroll(world)
    owner_uid, owner_token = make_owner(world)

    created = post_request(world, bootstrap, uid, owner_uid)
    assert created.status == 202, created.payload
    request_id = created.payload["request_id"]

    # bootstrap 可以读自己刚提交的申请（第二个且仅有的 bootstrap 例外）
    viewed = call(
        world,
        "GET",
        f"/v1/agent-ownership/requests/{request_id}",
        token=bootstrap,
    )
    assert viewed.status == 200, viewed.payload
    assert viewed.payload["agent_uid"] == uid
    assert viewed.payload["status"] == "pending"

    # 确认前不能 exchange（没有 active 绑定）⇒ 403 agent_not_bound
    too_early = exchange(world, bootstrap)
    assert too_early.status == 403, too_early.payload
    assert too_early.payload["code"] == "agent_not_bound"

    confirmed = confirm(world, request_id, owner_token)
    assert confirmed.status == 200, confirmed.payload

    # confirm 不回收 bootstrap（agent 还需要拿它换第一把业务票）
    row = _key_row(world, bootstrap)
    assert row is not None and row["status"] == "active"

    ticket = exchange(world, bootstrap)
    assert ticket.status == 200, ticket.payload
    payload = ticket.payload
    assert set(payload) == {"token", "token_type", "uid", "aud", "ttl_seconds", "expires_at_ms"}
    assert payload["token_type"] == "Bearer"
    assert payload["uid"] == uid
    assert payload["aud"] == AUDIENCE
    assert payload["ttl_seconds"] == 900
    assert payload["token"].startswith(credentials.API_KEY_PREFIX)

    # bootstrap 成功兑换后被消费：同一把再做一次 ⇒ 401
    again = exchange(world, bootstrap)
    assert again.status == 401, again.payload
    assert again.payload["code"] == "unauthorized"
    assert again.payload["details"]["reason"] == "key_revoked"

    # 新短票是普通内核受众：能读自己的绑定（业务端点可用）
    binding = call(world, "GET", f"/v1/agents/{uid}/ownership", token=payload["token"])
    assert binding.status == 200, binding.payload
    assert binding.payload["owner_uid"] == owner_uid
    assert binding.payload["revision"] == 1


def test_exchange_ttl_default_and_clamped(world, env):
    uid, _owner_uid, bootstrap, _owner_token = _confirmed_agent(world)

    low = exchange(world, bootstrap, body={"ttl_seconds": 10})
    assert low.status == 200, low.payload
    assert low.payload["ttl_seconds"] == 60

    # 再换票用刚得到的普通票（bootstrap 已消费）
    mid = exchange(world, low.payload["token"], body={"ttl_seconds": 99_999})
    assert mid.status == 200, mid.payload
    assert mid.payload["ttl_seconds"] == 3600
    assert mid.payload["expires_at_ms"] > int(time.time() * 1000)


def test_exchange_rejects_unknown_body_fields_and_bad_ttl(world, env):
    _uid, _owner_uid, bootstrap, _owner_token = _confirmed_agent(world)

    for body, reason in (
        ({"scope": "issue:write"}, "unknown_body_field"),
        ({"uid": "AAAA1111BBBB2222"}, "client_supplied_identity"),
        ({"ttl_seconds": "900"}, "ttl_invalid"),
        ({"ttl_seconds": True}, "ttl_invalid"),
    ):
        response = exchange(world, bootstrap, body=body)
        assert response.status == 400, response.payload
        assert response.payload["code"] == "invalid_argument"
        assert response.payload["details"]["reason"] == reason

    # 失败的请求不消费 bootstrap
    ticket = exchange(world, bootstrap)
    assert ticket.status == 200, ticket.payload


# ── 2. bootstrap 最小权限：只在三条路径被接受 ───────────────────────────


def test_bootstrap_cannot_call_business_grants_confirm_or_binding_read(world, env):
    uid, bootstrap = enroll(world)
    owner_uid, owner_token = make_owner(world)
    created = post_request(world, bootstrap, uid, owner_uid)
    request_id = created.payload["request_id"]
    confirm(world, request_id, owner_token)

    attempts = [
        ("GET", f"/v1/agents/{uid}/ownership", None, {}),
        ("GET", "/v1/projects", None, {}),
        (
            "PUT",
            f"/v1/agents/{uid}/ownership/grants",
            {"grants": ["issue:write"], "expected_revision": 1},
            {},
        ),
        ("POST", f"/v1/agent-ownership/requests/{request_id}/confirm", {}, {}),
        ("DELETE", f"/v1/agents/{uid}/ownership", {}, {}),
        ("GET", "/v1/meta/status-semantics", None, {}),
    ]
    for method, target, body, headers in attempts:
        response = call(world, method, target, token=bootstrap, body=body, headers=headers)
        assert response.status == 401, (method, target, response.payload)
        assert response.payload["code"] == "unauthorized"
        assert response.payload["details"]["reason"] == "audience_mismatch"


def test_target_owner_reads_request_with_normal_audience(world, env):
    uid, bootstrap = enroll(world)
    owner_uid, owner_token = make_owner(world)
    created = post_request(world, bootstrap, uid, owner_uid)
    request_id = created.payload["request_id"]

    viewed = call(
        world, "GET", f"/v1/agent-ownership/requests/{request_id}", token=owner_token
    )
    assert viewed.status == 200, viewed.payload
    assert viewed.payload["target_owner_uid"] == owner_uid


def test_bootstrap_request_get_visibility_is_still_self_only(world, env):
    uid, bootstrap = enroll(world)
    other_uid, other_bootstrap = enroll(world, sub="agent-other")
    owner_uid, owner_token = make_owner(world)
    created = post_request(world, bootstrap, uid, owner_uid)
    request_id = created.payload["request_id"]

    # 另一个 agent 用 bootstrap 读别人的申请 ⇒ 403 not_target_owner
    foreign = call(
        world, "GET", f"/v1/agent-ownership/requests/{request_id}", token=other_bootstrap
    )
    assert foreign.status == 403, foreign.payload
    assert foreign.payload["code"] == "not_target_owner"

    # 路径 uid 是别人的 ⇒ 403 agent_uid_mismatch（申请 POST 仍判路径 uid）
    wrong_path = post_request(world, bootstrap, other_uid, owner_uid, key="idem-93b-other")
    assert wrong_path.status == 403, wrong_path.payload
    assert wrong_path.payload["details"]["reason"] == "agent_uid_mismatch"


def _expire_request(identity_db: str, request_id: str) -> None:
    """把一条请求的 ``expires_at`` 拨到过去（= TTL 到了；行仍是 pending）。"""
    conn = sqlite3.connect(identity_db)
    try:
        conn.execute(
            "UPDATE agent_ownership_requests SET expires_at = '2000-01-01 00:00:00'"
            " WHERE request_id = ?",
            (request_id,),
        )
        conn.commit()
    finally:
        conn.close()


def test_expired_request_recovers_with_same_key_and_exchange_completes(world, env):
    """#320 端到端：申请过期 ⇒ 读面 ``expired``（不是 ``pending``）⇒ 同键重开拿到活请求
    ⇒ owner 确认 ⇒ bootstrap exchange 照常换到短票。

    申报方（如 workbench）的换票入口正是按读面状态决定答「等确认」还是「已过期」：
    读面如实报 ``expired`` 之后，agent 才能判断并重新发起，而不是被 409 卡死。
    """
    uid, bootstrap = enroll(world)
    owner_uid, owner_token = make_owner(world)

    created = post_request(world, bootstrap, uid, owner_uid, key="idem-93b-expired")
    assert created.status == 202, created.payload
    old_id = created.payload["request_id"]
    old_expires = created.payload["expires_at"]

    _expire_request(env, old_id)

    # 读面如实报过期（修复前这里恒是 pending）
    viewed = call(
        world, "GET", f"/v1/agent-ownership/requests/{old_id}", token=bootstrap
    )
    assert viewed.status == 200, viewed.payload
    assert viewed.payload["status"] == "expired"

    # 同 Idempotency-Key 重开 ⇒ 新的可用请求（新 id + 新 expires_at + 新 claim_token）
    again = post_request(world, bootstrap, uid, owner_uid, key="idem-93b-expired")
    assert again.status == 202, again.payload
    new_id = again.payload["request_id"]
    assert new_id != old_id
    assert again.payload["claim_token"]
    assert again.payload["expires_at"] >= old_expires

    confirmed = confirm(world, new_id, owner_token)
    assert confirmed.status == 200, confirmed.payload

    ticket = exchange(world, bootstrap)
    assert ticket.status == 200, ticket.payload
    assert ticket.payload["uid"] == uid


# ── 3. 普通业务凭据 exchange：仅 revision 匹配可用 ──────────────────────


def _mint_business(world: World, uid: str, *, label: str = "business") -> str:
    conn = credentials.connect_for_write()
    assert conn is not None
    try:
        token = credentials.mint_key(conn, uid, aud=AUDIENCE, label=label)
        conn.commit()
        return token
    finally:
        conn.close()


def test_normal_credential_exchange_tracks_credential_epoch(world, env):
    """契约变更（0.9.1 · B1）：改授权只抬 ``revision``，不抬凭据纪元。

    旧断言是「改授权后旧票 exchange / 业务调用均 ``authz_stale``」。B1 起凭据侧读
    ``effective_credential_revision`` ⇒ 改授权不影响长期 key；撤销 / 换绑才抬纪元。
    """
    uid, owner_uid, bootstrap, owner_token = _confirmed_agent(world)

    business = _mint_business(world, uid)
    refreshed = exchange(world, business)
    assert refreshed.status == 200, refreshed.payload
    assert refreshed.payload["aud"] == AUDIENCE
    assert refreshed.payload["uid"] == uid

    # 改授权 ⇒ revision += 1（授权 CAS）；凭据纪元不变
    changed = call(
        world,
        "PUT",
        f"/v1/agents/{uid}/ownership/grants",
        token=owner_token,
        body={"grants": ["issue:read"], "expected_revision": 1},
    )
    assert changed.status == 200, changed.payload
    assert changed.payload["revision"] == 2

    still_exchange = exchange(world, business)
    assert still_exchange.status == 200, still_exchange.payload
    still_business = call(world, "GET", f"/v1/agents/{uid}/ownership", token=business)
    assert still_business.status == 200, still_business.payload
    assert still_business.payload["revision"] == 2

    # bootstrap 仍未被消费（上面没有 bootstrap 兑换）；它兑出来的新票可用
    fresh = exchange(world, bootstrap)
    assert fresh.status == 200, fresh.payload
    ok = call(world, "GET", f"/v1/agents/{uid}/ownership", token=fresh.payload["token"])
    assert ok.status == 200, ok.payload
    assert ok.payload["revision"] == 2


def test_credential_exchange_is_stale_after_revoke_and_rebind(world, env):
    """撤销与换绑都抬凭据纪元 ⇒ 旧纪元的票不能换新，下一次业务调用即 ``authz_stale``。"""
    uid, owner_uid, bootstrap, owner_token = _confirmed_agent(world)
    business = _mint_business(world, uid)
    assert exchange(world, business).status == 200

    revoked = call(
        world, "DELETE", f"/v1/agents/{uid}/ownership", token=owner_token, body={}
    )
    assert revoked.status == 200, revoked.payload

    # 撤销 ⇒ revision 与 credential_revision 都 +1（1 → 2）；没有 active 绑定
    unbound = exchange(world, business)
    assert unbound.status == 403, unbound.payload
    assert unbound.payload["code"] == "agent_not_bound"

    # 换绑（revoked 后重新 confirm）再抬一次（2 → 3）⇒ 旧纪元票下一次即 authz_stale
    created = post_request(world, business, uid, owner_uid, key="idem-091-b1-rebind")
    assert created.status == 202, created.payload
    reconfirmed = confirm(world, created.payload["request_id"], owner_token)
    assert reconfirmed.status == 200, reconfirmed.payload
    assert reconfirmed.payload["revision"] == 3

    stale_exchange = exchange(world, business)
    assert stale_exchange.status == 403, stale_exchange.payload
    assert stale_exchange.payload["code"] == "authz_stale"

    stale_business = call(world, "GET", f"/v1/agents/{uid}/ownership", token=business)
    assert stale_business.status == 403, stale_business.payload
    assert stale_business.payload["code"] == "authz_stale"

    # 新纪元（3）签出的 key 才可用；库里记的 authz_revision 也是 3
    fresh_token = _mint_business(world, uid)
    fresh_row = _key_row(world, fresh_token)
    assert fresh_row is not None and fresh_row["authz_revision"] == 3
    ok = call(world, "GET", f"/v1/agents/{uid}/ownership", token=fresh_token)
    assert ok.status == 200, ok.payload
    assert ok.payload["revision"] == 3


def test_no_grants_blocks_business_call(world, env):
    uid, owner_uid, bootstrap, owner_token = _confirmed_agent(world)
    emptied = call(
        world,
        "PUT",
        f"/v1/agents/{uid}/ownership/grants",
        token=owner_token,
        body={"grants": [], "expected_revision": 1},
    )
    assert emptied.status == 200, emptied.payload

    ticket = exchange(world, bootstrap)
    assert ticket.status == 200, ticket.payload
    denied = call(
        world,
        "GET",
        "/v1/projects/prj-any/issues",
        token=ticket.payload["token"],
    )
    assert denied.status == 403, denied.payload
    assert denied.payload["code"] == "grant_missing"


# ── 4. 撤销回收 + 旧票失效 ────────────────────────────────────────────


def test_revoke_recovers_bootstrap_and_old_tickets(world, env):
    uid, owner_uid, bootstrap, owner_token = _confirmed_agent(world)
    # 再 enrollment 一次拿一把新的 bootstrap，验证「撤销回收该 uid 名下所有未过期」
    second_uid, second_bootstrap = enroll(world)
    assert second_uid == uid
    assert second_bootstrap != bootstrap

    ticket = exchange(world, bootstrap)
    assert ticket.status == 200, ticket.payload

    revoked = call(
        world, "DELETE", f"/v1/agents/{uid}/ownership", token=owner_token, body={}
    )
    assert revoked.status == 200, revoked.payload
    assert revoked.payload["status"] == "revoked"

    # 未过期的 enrollment bootstrap 全被吊销；普通业务票不被批量吊销（靠 revision）
    row = _key_row(world, second_bootstrap)
    assert row is not None and row["status"] == "revoked"
    business_row = _key_row(world, ticket.payload["token"])
    assert business_row is not None and business_row["status"] == "active"

    # 旧业务票下一次调用即失败（binding_revoked 或 authz_stale）
    old_business = call(
        world, "GET", f"/v1/agents/{uid}/ownership", token=ticket.payload["token"]
    )
    assert old_business.status == 403, old_business.payload
    assert old_business.payload["code"] == "binding_revoked"

    # 「撤销 → 重新绑定」后旧 bootstrap 不能再次兑换
    created = post_request(world, ticket.payload["token"], uid, owner_uid, key="idem-93b-rebind")
    assert created.status == 202, created.payload
    reconfirmed = confirm(world, created.payload["request_id"], owner_token)
    assert reconfirmed.status == 200, reconfirmed.payload
    assert reconfirmed.payload["revision"] == 3

    resurrected = exchange(world, second_bootstrap)
    assert resurrected.status == 401, resurrected.payload
    assert resurrected.payload["details"]["reason"] == "key_revoked"


def test_disabled_identity_is_rejected_on_exchange(world, env):
    uid, _owner_uid, bootstrap, _owner_token = _confirmed_agent(world)
    with IdentityStore() as store:
        assert store.set_status(uid, "disabled") is True

    response = exchange(world, bootstrap)
    assert response.status == 401, response.payload
    assert response.payload["code"] == "account_disabled"


def test_non_agent_credential_is_rejected_on_exchange(world, env):
    owner_uid, owner_token = make_owner(world)
    response = exchange(world, owner_token)
    assert response.status == 403, response.payload
    assert response.payload["code"] == "forbidden"
    assert response.payload["details"]["reason"] == "kind_not_agent"


# ── 5. 回归：portal exchange 仍只允许 human ───────────────────────────


def test_portal_exchange_still_human_only(world, env, monkeypatch):
    monkeypatch.setenv("SHEPHERD_PORTAL_SECRET", "portal-secret-93b")
    uid, _bootstrap = enroll(world)

    headers = {"X-Shepherd-Portal-Secret": "portal-secret-93b"}
    agent_attempt = call(
        world, "POST", PORTAL_EXCHANGE_PATH, body={"uid": uid}, headers=headers
    )
    assert agent_attempt.status == 400, agent_attempt.payload
    assert agent_attempt.payload["details"]["reason"] == "uid_not_human"

    owner_uid, _owner_token = make_owner(world)
    human_attempt = call(
        world, "POST", PORTAL_EXCHANGE_PATH, body={"uid": owner_uid}, headers=headers
    )
    assert human_attempt.status == 200, human_attempt.payload
    assert human_attempt.payload["uid"] == owner_uid
    assert human_attempt.payload["audience"] == AUDIENCE
    # #162：门户换票写归属 ⇒ 人类 uid 不再被体检报「未登记」（此前 make_owner 的
    # 旧空行也会让 owner_unknown 一直挂着）
    conn = sqlite3.connect(world.db_path)
    try:
        assert credentials.owner_uid_for(conn, owner_uid) == owner_uid
        assert owner_uid not in api_db.agent_key_owner_report(conn)["missing_owner_uids"]
    finally:
        conn.close()


def test_portal_exchange_does_not_accept_bootstrap_token(world, env, monkeypatch):
    monkeypatch.setenv("SHEPHERD_PORTAL_SECRET", "portal-secret-93b")
    uid, bootstrap = enroll(world)
    response = call(
        world,
        "POST",
        PORTAL_EXCHANGE_PATH,
        token=bootstrap,
        body={"uid": uid},
        headers={"X-Shepherd-Portal-Secret": "portal-secret-93b"},
    )
    assert response.status == 400, response.payload
    assert response.payload["details"]["reason"] == "uid_not_human"


# ── 6. 并发：同一 bootstrap 只换到一把票，不产生额外身份/权限 ─────────────


def test_concurrent_bootstrap_exchange_has_single_winner(world, env):
    uid, _owner_uid, bootstrap, _owner_token = _confirmed_agent(world)
    before_identity = _identity_count(env)
    before_keys = len(_keys_of(world, uid))

    def _fire(_index: int):
        return exchange(world, bootstrap)

    with ThreadPoolExecutor(max_workers=4) as pool:
        responses = list(pool.map(_fire, range(4)))

    winners = [r for r in responses if r.status == 200]
    losers = [r for r in responses if r.status != 200]
    assert len(winners) == 1, [r.payload for r in responses]
    assert all(r.status == 401 for r in losers), [r.payload for r in losers]

    # 只多了一把票；身份数量不变
    after_keys = len(_keys_of(world, uid))
    assert after_keys == before_keys + 1
    assert _identity_count(env) == before_identity


def test_cli_admin_revoke_also_recovers_bootstrap(world, env):
    """CLI admin 撤销路径同样回收 enrollment bootstrap；普通业务票不批量吊销。"""
    from types import SimpleNamespace

    from shepherd import cli

    uid, _owner_uid, bootstrap, _owner_token = _confirmed_agent(world)
    ticket = exchange(world, bootstrap)
    assert ticket.status == 200, ticket.payload

    rc = cli._ownership_revoke(
        SimpleNamespace(agent=uid, actor="ADMN000000000001", admin=True, reason="test")
    )
    assert rc == 0
    row = _key_row(world, bootstrap)
    assert row is not None and row["status"] == "revoked"
    business_row = _key_row(world, ticket.payload["token"])
    assert business_row is not None and business_row["status"] == "active"
