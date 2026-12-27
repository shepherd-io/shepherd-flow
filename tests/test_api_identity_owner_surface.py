"""#377 · 身份读面：agent owner 可见 + 批量解析（API 级验收）。

真源：``docs/contracts/api-v1.yaml``（``/v1/identities/{uid}`` 与
``/v1/identities/resolve``）、``docs/design/agent-ownership.md``、
``docs/design/access-and-membership.md`` §三。

验收面（D2：owner 是责任关系，所有登录用户可读）：

1. ``GET /v1/identities/{uid}``：``kind == "agent"`` 且 ``agent_ownership`` 为
   **active** ⇒ 返回 ``owner_uid`` + ``owner_display_name``（owner 的
   ``identities.display_name``）；revoked / unbound / 未知 / human / app ⇒ 空串；
   响应形状**始终**带这两个字段（含 ``exists:false`` 最小投影）。
2. ``POST /v1/identities/resolve``：顺序 / 去重 / 上限 200 / 非法 body 400；
   每项与 detail 同形状。
3. 只读：不建库、不写库、不走写审批 / 幂等；既有 owner-only 端点权限不变。
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest
from _api_world import World

from shepherd import identity_store
from shepherd.identity_store import IdentityStore, get_identity_db_path

#: 主体（16 位 Crockford Base32：0-9 与 A-Z 去掉 I L O U）。
AGENT = "AGENTA0000000001"
AGENT2 = "AGENTB0000000001"
OWNER = "MASTER0000000001"
OTHER_HUMAN = "RANGER0000000001"
HUMAN = "PERSNA0000000001"
APP = "APPAAA0000000001"
UNKNOWN = "GHSTYA0000000001"

RESOLVE = "/v1/identities/resolve"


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
            (uid, owner, status, revision, "2026-01-01 00:00:00",
             "2026-01-01 00:00:00", "2026-01-01 00:00:00"),
        )
        conn.commit()
    finally:
        conn.close()


def _detail(world: World, uid: str, token: str):
    return world.get(f"/v1/identities/{uid}", token=token)


def _resolve(
    world: World,
    token: str | None,
    *,
    body: Any = None,
    raw_body: bytes | None = None,
):
    headers = {"Content-Type": "application/json"}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    if raw_body is not None:
        payload = raw_body
    else:
        payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
    return world.app.handle("POST", RESOLVE, headers, payload)


def _ledger_counts() -> dict[str, int]:
    conn = sqlite3.connect(get_identity_db_path())
    try:
        return {
            table: int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
            for table in ("identities", "account_bindings", "agent_ownership")
        }
    finally:
        conn.close()


# ── 1. GET /v1/identities/{uid}：owner 字段 ──────────────────────────────


def test_active_agent_exposes_owner_and_owner_display_name(world: World):
    agent_token_owner = _agent_token(world, AGENT, owner=OWNER)
    _set_display_name(AGENT, "Agent Display")
    _set_display_name(OWNER, "Owner Display")
    caller = _human_token(world, OTHER_HUMAN)

    response = _detail(world, AGENT, caller)

    assert response.status == 200, response.payload
    payload = response.payload
    assert payload["exists"] is True
    assert payload["kind"] == "agent"
    assert payload["display_name"] == "Agent Display"
    assert payload["owner_uid"] == OWNER
    # 来源是 owner 的 identities.display_name，不是 uid / handle / agent 自己的名字
    assert payload["owner_display_name"] == "Owner Display"
    assert payload["owner_display_name"] not in (AGENT, OWNER)
    assert "grants" not in payload and "token_hash" not in payload
    del agent_token_owner


def test_owner_display_name_is_empty_when_owner_has_no_name(world: World):
    _agent_token(world, AGENT, owner=OWNER)
    _set_display_name(AGENT, "Agent Only")
    caller = _human_token(world)
    _set_display_name(OWNER, "")

    response = _detail(world, AGENT, caller)

    assert response.status == 200, response.payload
    assert response.payload["owner_uid"] == OWNER
    assert response.payload["owner_display_name"] == ""


def test_revoked_binding_yields_empty_owner_fields(world: World):
    _agent_token(world, AGENT, owner=OWNER)
    world.bind_agent(AGENT, OWNER, status="revoked", revision=2)
    _set_display_name(OWNER, "Owner Display")
    caller = _human_token(world)

    response = _detail(world, AGENT, caller)

    assert response.status == 200, response.payload
    assert response.payload["kind"] == "agent"
    assert response.payload["owner_uid"] == ""
    assert response.payload["owner_display_name"] == ""


def test_unbound_agent_yields_empty_owner_fields_and_no_legacy_fallback(world: World):
    """没有 active agent_ownership ⇒ 空串；legacy ``agent_keys.owner_uid`` 不自述。"""
    _agent_token(world, AGENT2, owner=OWNER)
    world.drop_binding(AGENT2)
    conn = world.writer()
    try:
        # legacy 自述字段仍写着 owner —— 读面不得回退到它
        conn.execute("UPDATE agent_keys SET owner_uid = ? WHERE uid = ?", (OWNER, AGENT2))
        conn.commit()
    finally:
        conn.close()
    _set_display_name(OWNER, "Owner Display")
    caller = _human_token(world)

    response = _detail(world, AGENT2, caller)

    assert response.status == 200, response.payload
    assert response.payload["exists"] is True
    assert response.payload["owner_uid"] == ""
    assert response.payload["owner_display_name"] == ""


def test_human_and_app_identities_yield_empty_owner_fields(world: World):
    _ensure_identity(HUMAN, "human", "Human Name")
    _ensure_identity(APP, "app", "App Name")
    # 即使误写了 active 绑定，kind 不是 agent 也不暴露 owner
    _insert_ownership(HUMAN, OWNER, status="active")
    _set_display_name(OWNER, "Owner Display")
    caller = _human_token(world, OTHER_HUMAN)

    for uid in (HUMAN, APP):
        response = _detail(world, uid, caller)
        assert response.status == 200, response.payload
        assert response.payload["exists"] is True
        assert response.payload["kind"] in ("human", "app")
        assert response.payload["owner_uid"] == ""
        assert response.payload["owner_display_name"] == ""


def test_unknown_and_malformed_uid_minimal_projection_carries_owner_fields(world: World):
    caller = _human_token(world)

    for uid in (UNKNOWN, "not-a-valid-uid"):
        response = _detail(world, uid, caller)
        assert response.status == 200, response.payload
        assert response.payload == {
            "exists": False,
            "uid": uid,
            "status": "never_provisioned",
            "bindings": [],
            "owner_uid": "",
            "owner_display_name": "",
            "owner_nickname": "",
            "nickname": "",
            "attributes": {},
            # 0.7.3 · #425：投影恒带 last_seen_at_ms（最小投影 = null）
            "last_seen_at_ms": None,
        }


# ── 2. POST /v1/identities/resolve ─────────────────────────────────────


def test_resolve_preserves_order_and_dedupes_first_occurrence(world: World):
    _agent_token(world, AGENT, owner=OWNER)
    _set_display_name(OWNER, "Owner Display")
    _ensure_identity(HUMAN, "human", "Human Name")
    _ensure_identity(APP, "app", "App Name")
    caller = _human_token(world)

    requested = [UNKNOWN, AGENT, HUMAN, AGENT, APP, UNKNOWN]
    response = _resolve(world, caller, body={"uids": requested})

    assert response.status == 200, response.payload
    items = response.payload["identities"]
    assert [item["uid"] for item in items] == [UNKNOWN, AGENT, HUMAN, APP]
    # 每项与 GET /v1/identities/{uid} 同形状（逐字段相等）
    for item in items:
        assert item == _detail(world, item["uid"], caller).payload
    assert items[1]["owner_uid"] == OWNER
    assert items[1]["owner_display_name"] == "Owner Display"
    assert items[0]["exists"] is False
    assert items[0]["owner_uid"] == "" and items[0]["owner_display_name"] == ""


def test_resolve_limit_is_200_unique_entries(world: World):
    caller = _human_token(world)
    uids = [f"AG{i:014d}" for i in range(200)]

    ok = _resolve(world, caller, body={"uids": uids})
    assert ok.status == 200, ok.payload
    assert len(ok.payload["identities"]) == 200
    assert [item["uid"] for item in ok.payload["identities"]] == uids

    too_many = _resolve(world, caller, body={"uids": uids + [f"AG{200:014d}"]})
    assert too_many.status == 400, too_many.payload
    assert too_many.payload["code"] == "invalid_argument"
    assert too_many.payload["details"]["reason"] == "uids_too_many"


@pytest.mark.parametrize(
    ("raw_body", "reason"),
    [
        (b"{not-json", "malformed_json_body"),
        (b"[1, 2, 3]", "json_body_not_object"),
        (b"", "malformed_json_body"),
        (b"{}", "uids_required"),
        (b'{"uids": []}', "uids_required"),
        (b'{"uids": "AGENTA0000000001"}', "uids_required"),
        (b'{"uids": [""]}', "uid_invalid"),
        (b'{"uids": ["   "]}', "uid_invalid"),
        (b'{"uids": [123]}', "uid_invalid"),
        (b'{"uids": [null]}', "uid_invalid"),
        (b'{"uids": [["AGENTA0000000001"]]}', "uid_invalid"),
        (b'{"uids": ["AGENTA0000000001"], "owner": "x"}', "unknown_body_field"),
    ],
)
def test_resolve_rejects_invalid_bodies_with_400(world: World, raw_body: bytes, reason: str):
    caller = _human_token(world)

    response = _resolve(world, caller, raw_body=raw_body)

    assert response.status == 400, response.payload
    assert response.payload["code"] == "invalid_argument"
    assert response.payload["details"]["reason"] == reason


def test_resolve_requires_a_valid_credential(world: World):
    response = _resolve(world, None, body={"uids": [AGENT]})
    assert response.status == 401, response.payload
    assert response.payload["code"] == "unauthorized"


# ── 3. D2 全局可见 + 只读 + 既有权限不变 ────────────────────────────────


def test_any_logged_in_caller_can_read_owner_surface(world: World):
    _agent_token(world, AGENT, owner=OWNER)
    _set_display_name(OWNER, "Owner Display")
    other_agent = _agent_token(world, AGENT2, owner=OTHER_HUMAN)
    human = _human_token(world, OTHER_HUMAN)

    for token in (other_agent, human):
        detail = _detail(world, AGENT, token)
        assert detail.status == 200, detail.payload
        assert detail.payload["owner_uid"] == OWNER
        assert detail.payload["owner_display_name"] == "Owner Display"
        resolved = _resolve(world, token, body={"uids": [AGENT]})
        assert resolved.status == 200, resolved.payload
        assert resolved.payload["identities"][0]["owner_uid"] == OWNER


def test_owner_only_endpoints_keep_their_existing_permissions(world: World):
    _agent_token(world, AGENT, owner=OWNER)
    third = _human_token(world, OTHER_HUMAN)

    binding = world.get(f"/v1/agents/{AGENT}/ownership", token=third)
    assert binding.status == 403, binding.payload
    assert binding.payload["code"] == "not_owner"

    roster = world.get(f"/v1/owners/{OWNER}/agents", token=third)
    assert roster.status == 403, roster.payload
    assert roster.payload["code"] == "forbidden"
    assert roster.payload["details"]["reason"] == "owner_uid_mismatch"

    # 同一调用者读身份投影：200（D2），但投影里没有 grants / 请求明细
    detail = _detail(world, AGENT, third)
    assert detail.status == 200, detail.payload
    assert "grants" not in detail.payload
    assert "token_hash" not in detail.payload


def test_resolve_is_read_only_no_ledger_writes(world: World):
    _agent_token(world, AGENT, owner=OWNER)
    _ensure_identity(HUMAN, "human", "Human Name")
    caller = _human_token(world)
    before = _ledger_counts()

    for _ in range(3):
        response = _resolve(world, caller, body={"uids": [AGENT, HUMAN, UNKNOWN]})
        assert response.status == 200, response.payload

    assert _ledger_counts() == before


def test_resolve_never_creates_a_missing_identity_ledger(tmp_path, monkeypatch):
    missing = tmp_path / "absent" / "identity.db"
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(missing))
    world = World(tmp_path / "world")
    try:
        caller = world.mint(HUMAN, kind="human")
        response = _resolve(world, caller, body={"uids": [AGENT, HUMAN]})
        assert response.status == 200, response.payload
        assert response.payload["identities"] == [
            {
                "exists": False,
                "uid": AGENT,
                "status": "never_provisioned",
                "bindings": [],
                "owner_uid": "",
                "owner_display_name": "",
                "owner_nickname": "",
                "nickname": "",
                "attributes": {},
                # 0.7.3 · #425：投影恒带 last_seen_at_ms（最小投影 = null）
                "last_seen_at_ms": None,
            },
            {
                "exists": False,
                "uid": HUMAN,
                "status": "never_provisioned",
                "bindings": [],
                "owner_uid": "",
                "owner_display_name": "",
                "owner_nickname": "",
                "nickname": "",
                "attributes": {},
                # 0.7.3 · #425：投影恒带 last_seen_at_ms（最小投影 = null）
                "last_seen_at_ms": None,
            },
        ]
        detail = _detail(world, AGENT, caller)
        assert detail.status == 200, detail.payload
        assert detail.payload["exists"] is False
        assert not Path(missing).exists(), "只读接口不得建库"
    finally:
        world.close()


def test_resolve_does_not_use_write_idempotency(world: World):
    """只读路由：不需要 Idempotency-Key，也不走写侧审批。"""
    caller = _human_token(world)
    response = _resolve(world, caller, body={"uids": [UNKNOWN]})
    assert response.status == 200, response.payload


# ── 4. 契约与实现位 ──────────────────────────────────────────────────


def test_identity_read_surface_is_contract_declared_and_served():
    from shepherd.api import app as app_module

    op = f"POST {RESOLVE}"
    assert op in app_module.contract_operations()
    assert op in app_module.served_operations()
    assert op in app_module.routed_operations()
    assert op not in app_module.pending_operations()
    # 只读路由，不算「已接命令服务的写操作」
    assert op not in app_module.implemented_write_operations()
    assert app_module.IDENTITY_RESOLVE_MAX == 200
    assert identity_store.get_identity_db_path()  # 导入面可用
