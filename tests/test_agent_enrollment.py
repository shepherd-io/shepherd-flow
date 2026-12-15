"""智能体自助注册 · ``POST /v1/agent-enrollments``（#93a 验收）。

真源：``docs/design/agent-enrollment.md``、``docs/contracts/api-v1.yaml``。

覆盖：有效断言建身份 + 映射；重复 / 并发 enrollment 同一 uid；错误签名 / 过期 /
未知 issuer / tenant / TTL 过长 / 形状非法逐项拒绝；请求体身份字段拒绝；disabled /
非 agent / revoked 映射拒绝；handle 冲突 409 且不留孤儿；bootstrap 凭据的
aud / label / owner / revision / TTL；普通 ``mint_key`` 对未绑定 agent 仍拒。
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

import pytest
from _api_world import World

from shepherd import agent_enrollment, identity_lookup
from shepherd.flow import credentials
from shepherd.identity_store import IdentityStore

ISSUER = "workbench"
TENANT = "acme"
OTHER_TENANT = "globex"
SUB = "agent-42"
SECRET = "enrollment-secret-current"
OLD_SECRET = "enrollment-secret-previous"
PATH = "/v1/agent-enrollments"


# ── fixtures / helpers ────────────────────────────────────────────────


@pytest.fixture
def world(tmp_path):
    world = World(tmp_path / "world")
    yield world
    world.close()


@pytest.fixture
def env(world, tmp_path, monkeypatch):
    """独立身份库 + 独立 flow.db（World）+ 登记表 + 密钥表。"""
    identity_path = tmp_path / "identity" / "identity.db"
    identity_path.parent.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(identity_path))
    monkeypatch.setenv("SHEPHERD_FLOW_DB_PATH", world.db_path)
    monkeypatch.setenv(
        identity_lookup.ISSUERS_ENV, json.dumps({ISSUER: [TENANT, OTHER_TENANT]})
    )
    monkeypatch.setenv(
        agent_enrollment.SECRETS_ENV,
        json.dumps({f"{ISSUER}:{TENANT}": [SECRET, OLD_SECRET]}),
    )
    agent_enrollment.reset_replay_cache()
    with IdentityStore(str(identity_path)):
        pass
    yield str(identity_path)
    agent_enrollment.reset_replay_cache()


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def make_assertion(
    *,
    secret: str = SECRET,
    claims: dict | None = None,
    header: dict | None = None,
    now: int | None = None,
) -> str:
    moment = int(now if now is not None else time.time())
    body = {
        "iss": ISSUER,
        "tenant": TENANT,
        "sub": SUB,
        "iat": moment,
        "exp": moment + 60,
        "jti": uuid.uuid4().hex,
    }
    body.update(claims or {})
    hdr = {"alg": "HS256", "typ": "JWT"}
    hdr.update(header or {})
    header_seg = _b64(json.dumps(hdr, separators=(",", ":"), sort_keys=True).encode())
    payload_seg = _b64(json.dumps(body, separators=(",", ":"), sort_keys=True).encode())
    signing_input = f"{header_seg}.{payload_seg}".encode("ascii")
    signature = hmac.new(secret.encode(), signing_input, hashlib.sha256).digest()
    return f"{header_seg}.{payload_seg}.{_b64(signature)}"


def call(
    world: World,
    *,
    assertion: str | None = None,
    body: dict | None = None,
    headers: dict | None = None,
    raw_body: bytes | None = None,
):
    merged = dict(headers or {})
    if assertion is not None:
        merged[agent_enrollment.ASSERTION_HEADER] = assertion
    if raw_body is not None:
        payload = raw_body
    elif body is not None:
        payload = json.dumps(body).encode("utf-8")
        merged.setdefault("Content-Type", "application/json")
    else:
        payload = b""
    return world.app.handle("POST", PATH, merged, payload)


def _identity_rows(identity_db: str) -> list[sqlite3.Row]:
    conn = sqlite3.connect(identity_db)
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute("SELECT * FROM identities ORDER BY created_at, uid").fetchall()
    finally:
        conn.close()


def _binding_rows(identity_db: str) -> list[sqlite3.Row]:
    conn = sqlite3.connect(identity_db)
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute("SELECT * FROM account_bindings ORDER BY channel, external_id").fetchall()
    finally:
        conn.close()


def _seed_identity(
    *,
    kind: str = "agent",
    handle: str | None = None,
    display_name: str = "",
    status: str = "active",
) -> str:
    with IdentityStore() as store:
        ident = store.create_identity(
            kind, handle=handle, display_name=display_name, status=status
        )
        return ident.uid


# ── 1. 有效断言：建身份 + 映射 + bootstrap 凭据 ──────────────────────


def test_valid_assertion_creates_identity_mapping_and_bootstrap_key(world, env):
    response = call(
        world,
        assertion=make_assertion(
            claims={"handle": "agent-42", "display_name": "Enrolled Agent"}
        ),
    )

    assert response.status == 200, response.payload
    payload = response.payload
    assert set(payload) == {"uid", "kind", "status", "enrollment"}
    assert payload["kind"] == "agent"
    assert payload["status"] == "active"
    assert set(payload["enrollment"]) == {"token", "aud", "expires_at_ms"}
    assert payload["enrollment"]["aud"] == credentials.AUDIENCE_OWNERSHIP_BOOTSTRAP
    assert payload["enrollment"]["token"].startswith(credentials.API_KEY_PREFIX)
    assert "secret" not in payload["enrollment"]
    assert SECRET not in json.dumps(payload)

    identities = _identity_rows(env)
    assert len(identities) == 1
    row = identities[0]
    assert row["uid"] == payload["uid"]
    assert row["kind"] == "agent"
    assert row["status"] == "active"
    assert row["handle"] == "agent-42"
    assert row["display_name"] == "Enrolled Agent"
    assert row["framework"] == ISSUER

    bindings = _binding_rows(env)
    assert len(bindings) == 1
    binding = bindings[0]
    assert binding["channel"] == f"{ISSUER}:{TENANT}"
    assert binding["claim"] == "agent"
    assert binding["external_id"] == SUB
    assert binding["uid"] == payload["uid"]
    assert binding["scope"] == "tenant"
    assert binding["revoked_at"] is None

    conn = sqlite3.connect(world.db_path)
    conn.row_factory = sqlite3.Row
    try:
        record = credentials.read_credential(conn, payload["enrollment"]["token"])
        raw_row = conn.execute(
            "SELECT created_at_ms, expires_at_ms FROM agent_keys WHERE key_hash = ?",
            (credentials.hash_api_key(payload["enrollment"]["token"]),),
        ).fetchone()
    finally:
        conn.close()
    assert record is not None
    assert record.uid == payload["uid"]
    assert record.aud == credentials.AUDIENCE_OWNERSHIP_BOOTSTRAP
    assert record.label == "enrollment"
    assert record.owner_uid == ""
    assert record.authz_revision == 0
    assert record.status == "active"
    assert record.expires_at_ms is not None
    assert payload["enrollment"]["expires_at_ms"] == record.expires_at_ms
    assert raw_row["expires_at_ms"] - raw_row["created_at_ms"] == 900 * 1000


def test_public_route_does_not_require_bearer(world, env):
    response = call(world, assertion=make_assertion(), headers={"Authorization": "Bearer junk"})
    assert response.status == 200, response.payload


def test_rotated_secret_also_verifies(world, env):
    response = call(world, assertion=make_assertion(secret=OLD_SECRET))
    assert response.status == 200, response.payload


# ── 2. 重复 / 并发 enrollment 同一 uid ────────────────────────────────


def test_repeated_enrollment_reuses_uid_and_mints_new_bootstrap(world, env):
    first = call(world, assertion=make_assertion())
    second = call(
        world,
        assertion=make_assertion(claims={"handle": "other-handle", "display_name": "ignored"}),
    )

    assert first.status == 200 and second.status == 200
    assert second.payload["uid"] == first.payload["uid"]
    assert second.payload["enrollment"]["token"] != first.payload["enrollment"]["token"]
    assert len(_identity_rows(env)) == 1
    assert len(_binding_rows(env)) == 1

    # 复用路径不改写身份 / 绑定元数据（不移动绑定，也不按断言改 handle）
    identity = _identity_rows(env)[0]
    assert identity["handle"] is None
    assert identity["display_name"] == ""
    binding = _binding_rows(env)[0]
    assert binding["scope"] == "tenant"
    assert binding["claim"] == "agent"


def test_concurrent_enrollment_creates_single_uid_and_mapping(world, env):
    tokens = [make_assertion() for _ in range(4)]

    def _fire(token: str):
        return call(world, assertion=token)

    with ThreadPoolExecutor(max_workers=4) as pool:
        responses = list(pool.map(_fire, tokens))

    assert all(response.status == 200 for response in responses), [
        response.payload for response in responses
    ]
    uids = {response.payload["uid"] for response in responses}
    assert len(uids) == 1
    assert len(_identity_rows(env)) == 1
    assert len(_binding_rows(env)) == 1


# ── 3. 断言逐项拒绝 ───────────────────────────────────────────────────


def test_missing_assertion_header_is_401(world, env):
    response = call(world)
    assert response.status == 401
    assert response.payload["code"] == "unauthorized"
    assert response.payload["details"]["reason"] == "assertion_missing"


def test_bad_signature_is_401(world, env):
    response = call(world, assertion=make_assertion(secret="wrong-secret"))
    assert response.status == 401
    assert response.payload["code"] == "unauthorized"
    assert response.payload["details"]["reason"] == "assertion_signature_invalid"
    assert _identity_rows(env) == []


def test_expired_assertion_is_401(world, env):
    now = int(time.time())
    response = call(
        world, assertion=make_assertion(claims={"iat": now - 300, "exp": now - 200})
    )
    assert response.status == 401
    assert response.payload["code"] == "unauthorized"
    assert response.payload["details"]["reason"] == "assertion_expired"


def test_future_iat_is_401(world, env):
    now = int(time.time())
    response = call(
        world, assertion=make_assertion(claims={"iat": now + 120, "exp": now + 180})
    )
    assert response.status == 401
    assert response.payload["details"]["reason"] == "assertion_not_yet_valid"


def test_ttl_over_limit_is_400(world, env):
    now = int(time.time())
    response = call(world, assertion=make_assertion(claims={"iat": now, "exp": now + 121}))
    assert response.status == 400
    assert response.payload["code"] == "invalid_assertion"
    assert response.payload["details"]["reason"] == "ttl_too_long"


def test_malformed_and_unsupported_alg_are_400(world, env):
    malformed = call(world, assertion="not-a-jwt")
    assert malformed.status == 400
    assert malformed.payload["code"] == "invalid_assertion"
    assert malformed.payload["details"]["reason"] == "assertion_malformed"

    unsupported = call(world, assertion=make_assertion(header={"alg": "RS256"}))
    assert unsupported.status == 400
    assert unsupported.payload["details"]["reason"] == "assertion_alg_unsupported"


def test_missing_required_claim_is_400(world, env):
    token = make_assertion()
    header_seg, payload_seg, _sig_seg = token.split(".")
    payload = json.loads(base64.urlsafe_b64decode(payload_seg + "=="))
    del payload["jti"]
    new_payload_seg = _b64(json.dumps(payload, separators=(",", ":"), sort_keys=True).encode())
    signing_input = f"{header_seg}.{new_payload_seg}".encode("ascii")
    signature = hmac.new(SECRET.encode(), signing_input, hashlib.sha256).digest()
    token = f"{header_seg}.{new_payload_seg}.{_b64(signature)}"

    response = call(world, assertion=token)
    assert response.status == 400
    assert response.payload["code"] == "invalid_assertion"
    assert response.payload["details"]["reason"] == "claim_missing"
    assert response.payload["details"]["claim"] == "jti"


def test_unknown_issuer_is_403(world, env):
    response = call(world, assertion=make_assertion(claims={"iss": "unknown"}))
    assert response.status == 403
    assert response.payload["code"] == "unknown_issuer"


def test_tenant_not_allowed_is_403(world, env):
    response = call(world, assertion=make_assertion(claims={"tenant": "partner-x"}))
    assert response.status == 403
    assert response.payload["code"] == "tenant_not_allowed"


def test_replayed_jti_is_rejected(world, env):
    token = make_assertion()
    first = call(world, assertion=token)
    assert first.status == 200, first.payload

    second = call(world, assertion=token)
    assert second.status == 409
    assert second.payload["code"] == "assertion_replayed"
    assert len(_identity_rows(env)) == 1


def test_unconfigured_secrets_fail_closed(world, env, monkeypatch):
    monkeypatch.delenv(agent_enrollment.SECRETS_ENV, raising=False)
    response = call(world, assertion=make_assertion())
    assert response.status == 503
    assert response.payload["code"] == "enrollment_not_configured"

    monkeypatch.setenv(agent_enrollment.SECRETS_ENV, "{}")
    response = call(world, assertion=make_assertion())
    assert response.status == 503
    assert response.payload["code"] == "enrollment_not_configured"

    # 登记表里有该租户，但该 issuer:tenant 没有配密钥 ⇒ 同样 fail closed
    monkeypatch.setenv(agent_enrollment.SECRETS_ENV, json.dumps({"other:acme": ["s"]}))
    response = call(world, assertion=make_assertion())
    assert response.status == 503
    assert response.payload["code"] == "enrollment_not_configured"


# ── 4. 请求体不接受身份字段 ──────────────────────────────────────────


@pytest.mark.parametrize(
    "body",
    [
        {"uid": "AAAA1111BBBB2222"},
        {"kind": "human"},
        {"owner_uid": "AAAA1111BBBB2222"},
        {"status": "active"},
        {"grants": ["issue:write"]},
    ],
)
def test_body_identity_fields_are_rejected(world, env, body):
    response = call(world, assertion=make_assertion(), body=body)
    assert response.status == 400
    assert response.payload["code"] == "invalid_argument"
    assert response.payload["details"]["reason"] == "client_supplied_identity"
    assert _identity_rows(env) == []
    assert _binding_rows(env) == []


def test_unknown_body_field_is_rejected(world, env):
    response = call(world, assertion=make_assertion(), body={"foo": 1})
    assert response.status == 400
    assert response.payload["details"]["reason"] == "unknown_body_field"
    assert _identity_rows(env) == []


def test_empty_json_object_body_is_accepted(world, env):
    response = call(world, assertion=make_assertion(), body={})
    assert response.status == 200, response.payload


# ── 5. 映射已存在时的显式拒绝 ────────────────────────────────────────


def test_mapping_to_non_agent_identity_is_rejected(world, env):
    human_uid = _seed_identity(kind="human", handle="alice")
    with IdentityStore() as store:
        store.bind(f"{ISSUER}:{TENANT}", "agent", SUB, human_uid, scope="tenant")

    response = call(world, assertion=make_assertion())
    assert response.status == 403
    assert response.payload["code"] == "enrollment_not_agent"
    # 不复活、不改绑、不新建
    assert len(_identity_rows(env)) == 1
    binding = _binding_rows(env)[0]
    assert binding["uid"] == human_uid
    assert binding["revoked_at"] is None


def test_disabled_identity_is_rejected(world, env):
    uid = _seed_identity(kind="agent", status="disabled")
    with IdentityStore() as store:
        store.bind(f"{ISSUER}:{TENANT}", "agent", SUB, uid, scope="tenant")

    response = call(world, assertion=make_assertion())
    assert response.status == 403
    assert response.payload["code"] == "identity_disabled"
    assert len(_identity_rows(env)) == 1


def test_revoked_mapping_is_rejected_and_not_revived(world, env):
    uid = _seed_identity(kind="agent")
    with IdentityStore() as store:
        store.bind(f"{ISSUER}:{TENANT}", "agent", SUB, uid, scope="tenant")
        assert store.unbind(f"{ISSUER}:{TENANT}", "agent", SUB) is True

    response = call(world, assertion=make_assertion())
    assert response.status == 403
    assert response.payload["code"] == "enrollment_mapping_revoked"
    binding = _binding_rows(env)[0]
    assert binding["revoked_at"] is not None
    assert len(_identity_rows(env)) == 1


# ── 6. handle 冲突：409，绝不认领既有 handle，也不留孤儿 ─────────────


def test_handle_conflict_is_409_and_leaves_no_orphan(world, env):
    existing_uid = _seed_identity(kind="human", handle="taken")

    response = call(world, assertion=make_assertion(claims={"handle": "taken"}))
    assert response.status == 409
    assert response.payload["code"] == "enrollment_handle_conflict"

    rows = _identity_rows(env)
    assert len(rows) == 1
    assert rows[0]["uid"] == existing_uid
    assert rows[0]["handle"] == "taken"
    assert _binding_rows(env) == []


def test_handle_conflict_never_merges_existing_identity(world, env):
    existing_uid = _seed_identity(kind="agent", handle="shared-handle")

    response = call(world, assertion=make_assertion(claims={"handle": "shared-handle"}))
    assert response.status == 409
    assert response.payload["code"] == "enrollment_handle_conflict"
    rows = _identity_rows(env)
    assert [row["uid"] for row in rows] == [existing_uid]
    assert _binding_rows(env) == []


# ── 7. bootstrap 凭据：aud / label / rev / owner / TTL ───────────────


def test_bootstrap_token_records_and_ttl_clamps(world, env):
    conn = credentials.connect_for_write()
    assert conn is not None
    try:
        # 默认 TTL 900；下界 60；上界 3600
        token, expires = credentials.mint_enrollment_key(
            conn, "AAAA1111BBBB2222", now_ms=1_000_000
        )
        assert expires == 1_000_000 + 900 * 1000
        token_low, expires_low = credentials.mint_enrollment_key(
            conn, "AAAA1111BBBB2222", ttl_seconds=10, now_ms=1_000_000
        )
        assert expires_low == 1_000_000 + 60 * 1000
        token_high, expires_high = credentials.mint_enrollment_key(
            conn, "AAAA1111BBBB2222", ttl_seconds=99_999, now_ms=1_000_000
        )
        assert expires_high == 1_000_000 + 3600 * 1000
        conn.commit()

        for raw, expected_ttl in ((token, 900), (token_low, 60), (token_high, 3600)):
            record = credentials.read_credential(conn, raw)
            assert record is not None
            assert record.aud == "shepherd-ownership-bootstrap"
            assert record.label == "enrollment"
            assert record.owner_uid == ""
            assert record.authz_revision == 0
            assert record.expires_at_ms == 1_000_000 + expected_ttl * 1000
    finally:
        conn.close()


def test_plain_mint_key_still_refuses_unbound_agent(world, env):
    uid = _seed_identity(kind="agent")
    conn = credentials.connect_for_write()
    assert conn is not None
    try:
        with pytest.raises(Exception) as excinfo:
            credentials.mint_key(conn, uid)
        from shepherd import identity_ownership as ownership

        assert isinstance(excinfo.value, ownership.OwnershipRequired)
    finally:
        conn.rollback()
        conn.close()
