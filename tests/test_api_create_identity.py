"""0.9.1 · #593 · M2 · ``POST /v1/identities`` —— active human 开通 agent 身份。

契约：``docs/contracts/api-v1.yaml`` · 设计：``docs/design/agent-ownership.md``（ADR-A112 随 M4）。

覆盖（设计 §8.2）：

1. active human ⇒ 201：``kind=agent``、uid 内核格式、active 绑定 owner=调用者、
   ``revision=1`` / ``credential_revision=1``、默认 self 七项、一条 ``provision``
   事件；无 Flute / 账号绑定 / 凭据；响应不泄漏 key，且与 ``GET /v1/identities/{uid}``
   同一投影。
2. agent / app / 人类带 ``agent:<uid>`` ⇒ 403 ``kind_not_human``；无凭据 ⇒ 401。
3. body：缺 kind、kind=human、kind 非字符串、未知字段（uid / owner_uid / grants …）、
   display_name / framework 非字符串 / 超长 ⇒ 400 对应 reason；一律零写入。
4. 事务：事件写入失败 ⇒ 500 且 identity / ownership / grants / event 全无残留。
5. 契约账本：``POST /v1/identities`` 在 contract / served / routed / implemented，
   操作总数 201；GET 目录与 ``POST /v1/identities/resolve`` 不被遮蔽。
"""

from __future__ import annotations

import json
import os
import sqlite3
from typing import Any

import pytest
import yaml
from _api_world import World

from shepherd import identity, identity_ownership as ownership
from shepherd.api import app as app_module
from shepherd.api import errors
from shepherd.identity_store import IdentityStore, get_identity_db_path

OWNER = "MASTER0000000001"
AGENT = "AGENTA0000000001"
APP = "APPAAA0000000001"
ROUTE = "/v1/identities"
OPERATION = "POST /v1/identities"
ACTING_AS = "X-Shepherd-Acting-As"

_TABLES = (
    "identities",
    "agent_ownership",
    "agent_permission_grants",
    "agent_ownership_events",
)


@pytest.fixture()
def world(tmp_path, monkeypatch):
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(tmp_path / "identity.db"))
    w = World(tmp_path)
    try:
        yield w
    finally:
        w.close()


def _call(
    world: World,
    method: str,
    target: str,
    *,
    token: str | None = None,
    body: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
):
    merged = dict(headers or {})
    if token is not None:
        merged["Authorization"] = f"Bearer {token}"
    payload = b"" if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
    if payload:
        merged["Content-Type"] = "application/json"
    return world.app.handle(method, target, merged, payload)


def _human_token(world: World, uid: str = OWNER) -> str:
    world.add_account(uid, kind="human")
    return world.mint(uid, kind="human", label=f"key-{uid}")


def _ledger_counts() -> dict[str, int]:
    """身份账本四张表的当前行数（账本 / 表不存在 ⇒ 全 0，绝不建库）。"""
    path = get_identity_db_path()
    if not os.path.exists(path):
        return {table: 0 for table in _TABLES}
    conn = sqlite3.connect(path)
    try:
        counts: dict[str, int] = {}
        for table in _TABLES:
            exists = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)
            ).fetchone()
            counts[table] = (
                conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] if exists else 0
            )
        return counts
    finally:
        conn.close()


def _ledger_uid(world: World, uid: str = OWNER, *, display_name: str = "所有者") -> None:
    with IdentityStore() as ledger:
        ledger.create_identity("human", uid=uid, display_name=display_name)


# ── 1. 成功路径 ────────────────────────────────────────────────────────────


def test_active_human_creates_agent_identity_with_binding_and_default_grants(world: World) -> None:
    _ledger_uid(world)
    token = _human_token(world)

    response = _call(
        world,
        "POST",
        ROUTE,
        token=token,
        body={"kind": "agent", "display_name": "  文档助手  ", "framework": "shepherd"},
    )

    assert response.status == 201, response.payload
    payload = dict(response.payload or {})
    uid = payload["uid"]
    assert identity.normalize_uid(uid) == uid
    assert len(uid) == 16, "uid 必须由内核 mint_uid 铸出（16 位 Crockford Base32）"
    assert payload["exists"] is True
    assert payload["kind"] == "agent"
    assert payload["status"] == "active"
    assert payload["display_name"] == "文档助手", "display_name 先 trim 再落库"
    assert payload["owner_uid"] == OWNER
    assert payload["owner_display_name"] == "所有者"
    assert "key" not in payload, "响应不得含任何 key 字段 / 明文"

    with ownership.OwnershipStore() as store:
        binding = store.get_binding(uid)
        grants = store.list_grants(uid)
        events = store.list_events(uid)
    assert binding is not None
    assert binding.status == "active"
    assert binding.owner_uid == OWNER
    assert binding.revision == 1
    assert binding.credential_revision == 1
    assert binding.effective_credential_revision == 1
    assert binding.revoked_at == ""

    pairs = {(grant.scope, grant.acting_as) for grant in grants}
    assert pairs == {(scope, "self") for scope in ownership.DEFAULT_SELF_GRANTS}
    assert len(grants) == 7
    assert all(grant.granted_by == OWNER for grant in grants)
    assert ("owner:delegate", "owner") not in pairs, "不得加 owner:delegate 默认授权"

    assert len(events) == 1
    event = events[0]
    assert event["action"] == "provision"
    assert event["actor_uid"] == OWNER
    assert event["actor_kind"] == "human"
    assert event["owner_uid"] == OWNER
    assert event["request_id"] == ""
    assert event["revision"] == 1
    assert event["reason"] == ownership._scope_summary(
        ownership.normalize_grants(ownership.DEFAULT_SELF_GRANTS)
    )

    # 身份行落库（framework 不进取景，但必须写进 identities）
    with IdentityStore() as ledger:
        stored = ledger.get_identity(uid)
    assert stored is not None
    assert stored.kind == "agent"
    assert stored.framework == "shepherd"

    # 不建 Flute / account_bindings / 凭据
    conn = sqlite3.connect(get_identity_db_path())
    try:
        assert conn.execute(
            "SELECT COUNT(*) FROM account_bindings WHERE uid = ?", (uid,)
        ).fetchone()[0] == 0
    finally:
        conn.close()
    assert world._conn.execute(
        "SELECT COUNT(*) FROM agent_keys WHERE uid = ?", (uid,)
    ).fetchone()[0] == 0

    # 201 响应与 GET /v1/identities/{uid} 同一投影（不手拼第二形状）
    detail = _call(world, "GET", f"{ROUTE}/{uid}", token=token)
    assert detail.status == 200, detail.payload
    assert detail.payload == payload


def test_provisioning_without_optional_fields_succeeds(world: World) -> None:
    token = _human_token(world)

    response = _call(world, "POST", ROUTE, token=token, body={"kind": "agent"})

    assert response.status == 201, response.payload
    assert response.payload["display_name"] == ""
    uid = response.payload["uid"]
    with ownership.OwnershipStore() as store:
        assert store.get_binding(uid).owner_uid == OWNER


def test_two_posts_without_idempotency_key_create_two_agents(world: World) -> None:
    """不读 Idempotency-Key：重复提交各建一个（设计 R4）。"""
    token = _human_token(world)

    first = _call(world, "POST", ROUTE, token=token, body={"kind": "agent"})
    second = _call(
        world,
        "POST",
        ROUTE,
        token=token,
        body={"kind": "agent"},
        headers={"Idempotency-Key": "same-key"},
    )

    assert first.status == 201 and second.status == 201
    assert first.payload["uid"] != second.payload["uid"]


# ── 2. 非 human 身份 / 未认证 ─────────────────────────────────────────────


def test_agent_app_and_acting_as_human_are_forbidden(world: World) -> None:
    human = _human_token(world)
    agent_token = world.mint(AGENT, kind="agent", binding_owner=OWNER)
    app_token = world.mint(APP, kind="app", label="app-key")
    before = _ledger_counts()

    cases = (
        (agent_token, None),
        (app_token, None),
        (human, {ACTING_AS: f"agent:{AGENT}"}),
    )
    for token, headers in cases:
        response = _call(
            world, "POST", ROUTE, token=token, body={"kind": "agent"}, headers=headers
        )
        assert response.status == 403, response.payload
        assert response.payload["code"] == errors.CODE_FORBIDDEN
        assert response.payload["details"]["reason"] == "kind_not_human"

    missing = _call(world, "POST", ROUTE, body={"kind": "agent"})
    assert missing.status == 401, missing.payload
    assert missing.payload["code"] == errors.CODE_UNAUTHORIZED

    assert _ledger_counts() == before, "被拒请求不得留下任何身份 / 绑定 / 授权 / 事件"


# ── 3. 请求体校验（严格白名单）────────────────────────────────────────────


@pytest.mark.parametrize(
    ("body", "reason", "field"),
    [
        ({}, "kind_required", "kind"),
        ({"display_name": "x"}, "kind_required", "kind"),
        ({"kind": 123}, "kind_not_string", "kind"),
        ({"kind": None}, "kind_not_string", "kind"),
        ({"kind": True}, "kind_not_string", "kind"),
        ({"kind": "human"}, "kind_must_be_agent", "kind"),
        ({"kind": "app"}, "kind_must_be_agent", "kind"),
        ({"kind": "AGENT"}, "kind_must_be_agent", "kind"),
        ({"kind": "agent", "display_name": 1}, "display_name_not_string", "display_name"),
        ({"kind": "agent", "display_name": None}, "display_name_not_string", "display_name"),
        ({"kind": "agent", "framework": 1}, "framework_not_string", "framework"),
        ({"kind": "agent", "framework": ["x"]}, "framework_not_string", "framework"),
    ],
)
def test_body_shape_errors_are_400_with_reason(
    world: World, body: dict[str, Any], reason: str, field: str
) -> None:
    _ledger_uid(world)
    token = _human_token(world)
    before = _ledger_counts()

    response = _call(world, "POST", ROUTE, token=token, body=body)

    assert response.status == 400, response.payload
    assert response.payload["code"] == errors.CODE_INVALID_ARGUMENT
    assert response.payload["details"]["reason"] == reason
    assert response.payload["details"]["field"] == field
    assert _ledger_counts() == before


def test_display_name_and_framework_length_boundary(world: World) -> None:
    _ledger_uid(world)
    token = _human_token(world)
    before = _ledger_counts()

    for field in ("display_name", "framework"):
        too_long = _call(
            world, "POST", ROUTE, token=token, body={"kind": "agent", field: "x" * 513}
        )
        assert too_long.status == 400, too_long.payload
        assert too_long.payload["details"]["reason"] == f"{field}_too_long"
        assert too_long.payload["details"]["field"] == field

    assert _ledger_counts() == before

    ok = _call(
        world,
        "POST",
        ROUTE,
        token=token,
        body={"kind": "agent", "display_name": "x" * 512, "framework": "y" * 512},
    )
    assert ok.status == 201, ok.payload


@pytest.mark.parametrize(
    "extra",
    [
        {"uid": AGENT},
        {"owner_uid": OWNER},
        {"authz_revision": 1},
        {"status": "active"},
        {"grants": ["issue:read"]},
        {"handle": "agent-x"},
        {"nickname": "小助手"},
    ],
)
def test_unknown_body_fields_are_400_and_write_nothing(
    world: World, extra: dict[str, Any]
) -> None:
    _ledger_uid(world)
    token = _human_token(world)
    before = _ledger_counts()

    response = _call(world, "POST", ROUTE, token=token, body={"kind": "agent", **extra})

    assert response.status == 400, response.payload
    assert response.payload["code"] == errors.CODE_INVALID_ARGUMENT
    assert response.payload["details"]["reason"] == "unknown_body_field"
    assert response.payload["details"]["field"] == next(iter(extra))
    assert _ledger_counts() == before


# ── 4. 事务：失败零残留 ────────────────────────────────────────────────────


def test_provision_failure_rolls_back_and_returns_500(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _ledger_uid(world)
    token = _human_token(world)
    before = _ledger_counts()

    def _boom(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("boom")

    monkeypatch.setattr(ownership, "_event", _boom)

    response = _call(
        world, "POST", ROUTE, token=token, body={"kind": "agent", "display_name": "失败"}
    )

    assert response.status == 500, response.payload
    assert response.payload["code"] == errors.CODE_INTERNAL_ERROR
    assert _ledger_counts() == before, "事件写失败 ⇒ 身份 / 绑定 / 授权 / 事件全回滚"


# ── 5. 契约账本与路由不被遮蔽 ─────────────────────────────────────────────


def test_contract_ledger_records_create_identity_operation() -> None:
    assert OPERATION in app_module.contract_operations()
    assert OPERATION in app_module.served_operations()
    assert OPERATION in app_module.routed_operations()
    assert OPERATION in app_module.implemented_write_operations()
    assert OPERATION not in app_module.pending_operations()
    # 0.9.1 · #593 · M3 新增两个 owner key 端点 ⇒ 201 → 203
    assert len(app_module.contract_operations()) == 203

    document = yaml.safe_load(app_module.contract_path().read_text(encoding="utf-8"))
    assert document["paths"][ROUTE]["get"]["tags"] == ["read"], "GET 目录定义不变"
    spec = document["paths"][ROUTE]["post"]
    assert spec["tags"] == ["ownership"]
    ref = spec["requestBody"]["content"]["application/json"]["schema"]["$ref"]
    assert ref.endswith("/CreateAgentIdentityRequest")
    request_schema = document["components"]["schemas"]["CreateAgentIdentityRequest"]
    assert request_schema["required"] == ["kind"]
    assert request_schema["additionalProperties"] is False
    assert set(request_schema["properties"]) == {"kind", "display_name", "framework"}
    assert request_schema["properties"]["kind"]["enum"] == ["agent"]
    ok_ref = spec["responses"]["201"]["content"]["application/json"]["schema"]["$ref"]
    assert ok_ref.endswith("/IdentityProjection")
    for status in ("400", "401", "403", "500"):
        assert status in spec["responses"]


def test_get_directory_and_resolve_are_not_shadowed(world: World) -> None:
    token = _human_token(world)
    created = _call(world, "POST", ROUTE, token=token, body={"kind": "agent"})
    assert created.status == 201, created.payload
    uid = created.payload["uid"]

    # GET /v1/identities 仍是目录 handler：人类无 app 能力标签 ⇒ 403（不是 405/404）
    directory = _call(world, "GET", ROUTE, token=token)
    assert directory.status == 403, directory.payload
    assert directory.payload["details"]["reason"] == "identity_directory_scope_required"

    # POST /v1/identities/resolve 仍是批量只读解析
    resolved = _call(world, "POST", f"{ROUTE}/resolve", token=token, body={"uids": [uid]})
    assert resolved.status == 200, resolved.payload
    items = resolved.payload["identities"]
    assert len(items) == 1
    assert items[0] == created.payload
