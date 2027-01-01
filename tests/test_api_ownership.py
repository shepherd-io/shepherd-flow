"""#28 P2a · 归属 API：申请 / 查询 / 确认 / 拒绝（五个端点）。

判据分三层，逐层收窄：

1. **bootstrap 例外只开在「申请」** —— 未绑定的 agent 用**同一把凭据**能申请，
   但读自己的绑定仍是 404 `agent_not_bound`。这条是整张卡的核心：例外只要漏到
   第二个端点，`check_ownership=False` 就成了一条通用旁路。
2. **身份只来自凭据** —— 请求体里的 `approved_by` / `owner_uid` 出现即 400；
   路径 uid 与凭据 uid 不一致 ⇒ 403；非 agent 凭据申请 ⇒ 403；确认 / 拒绝只认人类。
3. **错误映射与投影** —— 每个失败都有稳定 `code`（`details.reason` 同名），
   message 里没有 uid / token；请求与绑定的读出里**没有** `token_hash`。

uid 用真的 16 位 Crockford Base32（领域层 `_uid()` 会校验形状，短名直接
`invalid_uid`）—— 这不是测试洁癖：申请端点的入参就是这些 uid。
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any

import pytest
from _api_world import World

from shepherd import identity_ownership as ownership
from shepherd.api import app as app_module
from shepherd.api import errors

#: 主体（16 位 Crockford Base32：0-9 与 A-Z 去掉 I L O U）。
AGENT = "AGENTA0000000001"
OTHER_AGENT = "AGENTB0000000001"
THIRD_AGENT = "AGENTC0000000001"
FOURTH_AGENT = "AGENTD0000000001"
APP = "APPAAA0000000001"
OWNER = "MASTER0000000001"
OTHER_HUMAN = "RANGER0000000001"
DORMANT_HUMAN = "DORMNT0000000001"
GHOST = "GHSTYA0000000001"

#: 请求列表读端点的契约标识（#321）。
OPERATIONS_321 = frozenset({"GET /v1/owners/{ownerUid}/ownership-requests"})

#: 五个端点的契约标识（与 ``api-v1.yaml`` 逐字一致）。
OPERATIONS = frozenset(
    {
        "POST /v1/agents/{agentUid}/ownership-requests",
        "GET /v1/agents/{agentUid}/ownership",
        "GET /v1/agent-ownership/requests/{requestId}",
        "POST /v1/agent-ownership/requests/{requestId}/confirm",
        "POST /v1/agent-ownership/requests/{requestId}/reject",
    }
)

#: #28 P2b 的两个端点（撤销 + owner 反查）。单列一份是为了让「本批新增了什么」
#: 在测试里也是一条可断言的事实，而不是散在文件名里。
OPERATIONS_P2B = frozenset(
    {
        "DELETE /v1/agents/{agentUid}/ownership",
        "GET /v1/owners/{ownerUid}/agents",
    }
)

#: #51 P5b 的端点（owner 自管授权）。同样单列 —— 本批新增的只有这一条。
OPERATIONS_P5B = frozenset({"PUT /v1/agents/{agentUid}/ownership/grants"})

#: 共享项目的 id（owner 天花板用例造数用）。
PROJECT = "prj-grants-0001"
PROJECT_2 = "prj-grants-0002"

_LEDGER_TABLES = (
    "agent_ownership",
    "agent_ownership_requests",
    "agent_permission_grants",
    "agent_ownership_events",
)


# ── 夹具 ──────────────────────────────────────────────────────────────────


@pytest.fixture()
def world(tmp_path):
    _reset_ledger()
    w = World(tmp_path)
    try:
        yield w
    finally:
        w.close()
        _reset_ledger()


def _reset_ledger() -> None:
    """清掉本文件用到的 uid 在**身份账本**里的归属行。

    身份账本是**会话级**的（``conftest`` 把 ``SHEPHERD_IDENTITY_DB`` 钉在一个临时
    文件上），不清理就会让「上一次用例确认过的绑定」变成下一次的 ``ownership_exists``。
    """
    from shepherd.identity_store import get_identity_db_path
    from shepherd.flow import _sqlite_guard as guard

    conn = sqlite3.connect(get_identity_db_path())
    try:
        for table in _LEDGER_TABLES:
            if not guard.has_table(conn, table):
                continue
            conn.execute(
                f"DELETE FROM {table} WHERE agent_uid IN (?, ?, ?, ?)",
                (AGENT, OTHER_AGENT, THIRD_AGENT, FOURTH_AGENT),
            )
        if "display_name" in guard.table_columns(conn, "identities"):
            conn.execute(
                "UPDATE identities SET display_name = '' WHERE uid IN (?, ?, ?, ?)",
                (AGENT, OTHER_AGENT, THIRD_AGENT, FOURTH_AGENT),
            )
        conn.commit()
    finally:
        conn.close()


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


def _agent_token(world: World, uid: str = AGENT, *, owner: str = OWNER) -> str:
    """铸一把**已绑定**的 agent 凭据（``mint_key`` 只肯给有绑定的智能体签）。"""
    world.add_account(owner, kind="human")
    return world.mint(uid, kind="agent", binding_owner=owner)


def _unbound_agent_token(world: World, uid: str = AGENT, *, owner: str = OWNER) -> str:
    """铸完凭据再把绑定删掉 ⇒「有凭据、未绑定」，正是申请端点的服务对象。"""
    token = _agent_token(world, uid, owner=owner)
    world.drop_binding(uid)
    return token


def _human_token(world: World, uid: str = OWNER) -> str:
    world.add_account(uid, kind="human")
    return world.mint(uid, kind="human")


def _request(
    world: World,
    token: str,
    *,
    agent_uid: str = AGENT,
    owner_uid: str = OWNER,
    key: str = "idem-ownership-0001",
    body: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
):
    merged = {"Idempotency-Key": key} if key else {}
    merged.update(headers or {})
    return _call(
        world,
        "POST",
        f"/v1/agents/{agent_uid}/ownership-requests",
        token=token,
        body={"target_owner_uid": owner_uid} if body is None else body,
        headers=merged,
    )


def _envelope(response) -> dict[str, Any]:
    assert response.payload is not None, "错误必须有信封"
    return dict(response.payload)


# ── 1. 申请：202 + claim token + 幂等重放 ─────────────────────────────────


def test_request_returns_202_with_claim_token_once(world: World) -> None:
    token = _unbound_agent_token(world)

    first = _request(world, token)
    assert first.status == 202, first.payload
    payload = first.payload or {}
    assert payload["request_id"], payload
    assert len(payload["claim_token"]) > 20, "claim token 是明文，只在这一次出现"
    assert payload["expires_at"]

    replay = _request(world, token)
    assert replay.status == 202, replay.payload
    assert replay.payload["request_id"] == payload["request_id"], "同键必须回到同一条请求"
    assert replay.payload["claim_token"] == "", "重放不重发 token（库里只有哈希）"

    # 库里只有哈希：明文一个字节都不许落
    with ownership.OwnershipStore() as store:
        row = store.get_request(payload["request_id"])
    assert row is not None
    assert row.token_hash and payload["claim_token"] not in row.token_hash
    assert row.target_owner_uid == OWNER


def test_request_without_idempotency_key_is_400(world: World) -> None:
    token = _unbound_agent_token(world)

    response = _request(world, token, key="")
    assert response.status == 400, response.payload
    assert response.payload["code"] == errors.CODE_IDEMPOTENCY_KEY_REQUIRED
    assert response.payload["details"]["reason"] == "idempotency_key_required"


def test_request_rejects_client_supplied_identity_fields(world: World) -> None:
    """``approved_by`` / ``owner_uid`` 这类字段出现即 400 —— 身份只能来自凭据。"""
    token = _unbound_agent_token(world)

    for extra in ({"approved_by": OWNER}, {"owner_uid": OWNER}, {"actor_uid": OWNER}):
        body = {"target_owner_uid": OWNER, **extra}
        response = _request(world, token, body=body)
        assert response.status == 400, response.payload
        assert response.payload["code"] == errors.CODE_INVALID_ARGUMENT
        assert response.payload["details"]["reason"] == "unknown_body_field"


# ── 2. bootstrap 例外只开在申请端点 ───────────────────────────────────────


def test_unbound_agent_requests_but_other_endpoints_still_gate(world: World) -> None:
    """同一把凭据：申请 202，读绑定 404 ``agent_not_bound``。

    这条用例就是「例外只开一个口」的证据。少了前半句是死锁（未绑定进不来），
    少了后半句是旁路（关掉的归属级顺手把别的端点也放了）。
    """
    token = _unbound_agent_token(world)

    created = _request(world, token)
    assert created.status == 202, created.payload

    binding = _call(world, "GET", f"/v1/agents/{AGENT}/ownership", token=token)
    assert binding.status == 404, binding.payload
    assert binding.payload["code"] == errors.CODE_AGENT_NOT_BOUND

    confirm = _call(
        world,
        "POST",
        f"/v1/agent-ownership/requests/{created.payload['request_id']}/confirm",
        token=token,
        body={},
    )
    # 走完整 gate 的写端点：agent 凭据在这里先被 kind 判据拦住（403），不是 202/200
    assert confirm.status == 403, confirm.payload


def test_request_path_uid_must_equal_credential_uid(world: World) -> None:
    token = _unbound_agent_token(world)

    response = _request(world, token, agent_uid=OTHER_AGENT)
    assert response.status == 403, response.payload
    assert response.payload["code"] == errors.CODE_FORBIDDEN
    assert response.payload["details"]["reason"] == "agent_uid_mismatch"


def test_human_credential_cannot_request(world: World) -> None:
    token = _human_token(world)

    response = _request(world, token)
    assert response.status == 403, response.payload
    assert response.payload["code"] == errors.CODE_FORBIDDEN
    assert response.payload["details"]["reason"] == "kind_not_agent"


# ── 3. 目标 owner 必须是活着的人类 ────────────────────────────────────────


def test_target_owner_must_be_active_human(world: World) -> None:
    token = _unbound_agent_token(world)
    # 另一个智能体（kind=agent，有绑定所以能铸凭据）
    _agent_token(world, OTHER_AGENT)
    world.add_account(DORMANT_HUMAN, kind="human", status="disabled")
    world.add_account("EMPTYA0000000001", kind="human", status="")

    not_human = _request(world, token, owner_uid=OTHER_AGENT)
    assert not_human.status == 400, not_human.payload
    assert not_human.payload["code"] == errors.CODE_INVALID_TARGET_OWNER
    assert not_human.payload["details"]["reason"] == "target_owner_not_human"

    inactive = _request(world, token, owner_uid=DORMANT_HUMAN)
    assert inactive.status == 400, inactive.payload
    assert inactive.payload["details"]["reason"] == "target_owner_inactive"

    # 空状态不是 active：不能靠「没有状态字段」混过「活着」判据。
    unknown_status = _request(world, token, owner_uid="EMPTYA0000000001")
    assert unknown_status.status == 400, unknown_status.payload
    assert unknown_status.payload["details"]["reason"] == "target_owner_inactive"

    unknown = _request(world, token, owner_uid=GHOST)
    assert unknown.status == 404, unknown.payload
    assert unknown.payload["code"] == errors.CODE_INVALID_TARGET_OWNER
    assert unknown.payload["details"]["reason"] == "target_owner_not_found"


def test_request_twice_for_bound_agent_is_conflict(world: World) -> None:
    """已有 active 绑定 ⇒ 409（换绑要先 revoke，属 P2b）。"""
    token = _agent_token(world)

    response = _request(world, token)
    assert response.status == 409, response.payload
    assert response.payload["code"] == "ownership_exists"


# ── 4. 确认 ───────────────────────────────────────────────────────────────


def test_owner_confirms_and_gets_default_seven_grants(world: World) -> None:
    agent_token = _unbound_agent_token(world)
    owner_token = _human_token(world)
    created = _request(world, agent_token)

    response = _call(
        world,
        "POST",
        f"/v1/agent-ownership/requests/{created.payload['request_id']}/confirm",
        token=owner_token,
        body={},
    )
    assert response.status == 200, response.payload
    payload = response.payload
    assert payload["agent_uid"] == AGENT
    assert payload["owner_uid"] == OWNER
    assert payload["status"] == "active"
    assert payload["revision"] == 1
    scopes = {grant["scope"] for grant in payload["grants"]}
    assert scopes == set(ownership.DEFAULT_SELF_GRANTS), "确认即落 self 七项"
    assert all(grant["acting_as"] == "self" for grant in payload["grants"])

    # 同一把 agent 凭据现在能读自己的绑定了（绑定已存在）
    binding = _call(world, "GET", f"/v1/agents/{AGENT}/ownership", token=agent_token)
    assert binding.status == 200, binding.payload
    assert binding.payload["revision"] == 1


def test_confirm_honours_initial_grants(world: World) -> None:
    agent_token = _unbound_agent_token(world)
    owner_token = _human_token(world)
    created = _request(world, agent_token)
    # #51 P5b：``initial_grants`` 里**超出默认基线**的部分要过 owner 天花板 ——
    # ``issue:write:owner`` 要 reporter 档，所以先造一个双方共享的项目。
    _shared_project(world, owner_role="reporter")

    response = _call(
        world,
        "POST",
        f"/v1/agent-ownership/requests/{created.payload['request_id']}/confirm",
        token=owner_token,
        body={"initial_grants": ["issue:write:owner"]},
    )
    assert response.status == 200, response.payload
    grants = {grant["scope"]: grant["acting_as"] for grant in response.payload["grants"]}
    assert grants["issue:write:owner"] == "owner"
    assert len(response.payload["grants"]) == len(ownership.DEFAULT_SELF_GRANTS) + 1


def test_confirm_unknown_scope_is_400(world: World) -> None:
    agent_token = _unbound_agent_token(world)
    owner_token = _human_token(world)
    created = _request(world, agent_token)

    response = _call(
        world,
        "POST",
        f"/v1/agent-ownership/requests/{created.payload['request_id']}/confirm",
        token=owner_token,
        body={"initial_grants": ["admin:everything"]},
    )
    assert response.status == 400, response.payload
    assert response.payload["code"] == errors.CODE_INVALID_ARGUMENT
    assert response.payload["details"]["reason"] == "scope_not_grantable"


def test_confirm_by_non_target_human_is_403(world: World) -> None:
    agent_token = _unbound_agent_token(world)
    other_token = _human_token(world, OTHER_HUMAN)
    created = _request(world, agent_token)

    response = _call(
        world,
        "POST",
        f"/v1/agent-ownership/requests/{created.payload['request_id']}/confirm",
        token=other_token,
        body={},
    )
    assert response.status == 403, response.payload
    assert response.payload["code"] == "not_target_owner"


def test_confirm_by_agent_credential_is_403(world: World) -> None:
    agent_token = _unbound_agent_token(world)
    other_agent_token = _agent_token(world, OTHER_AGENT)
    created = _request(world, agent_token)

    response = _call(
        world,
        "POST",
        f"/v1/agent-ownership/requests/{created.payload['request_id']}/confirm",
        token=other_agent_token,
        body={},
    )
    assert response.status == 403, response.payload
    assert response.payload["code"] == errors.CODE_FORBIDDEN
    assert response.payload["details"]["reason"] == "kind_not_human"


def test_confirm_expired_request_is_410(world: World) -> None:
    _unbound_agent_token(world)  # 先铸凭据（未绑定），再直接造一条已过期的请求
    owner_token = _human_token(world)
    with ownership.OwnershipStore() as store:
        request_id, _token = store.request_binding(
            AGENT, OWNER, idempotency_key="idem-expired-0001", ttl_seconds=0
        )

    response = _call(
        world,
        "POST",
        f"/v1/agent-ownership/requests/{request_id}/confirm",
        token=owner_token,
        body={},
    )
    assert response.status == 410, response.payload
    assert response.payload["code"] == "request_expired"


def test_get_request_derives_expired_without_writing(world: World) -> None:
    """#320：过期的 ``pending`` 读面如实报 ``expired`` —— 且读本身不改库、不落事件。"""
    agent_token = _unbound_agent_token(world)
    owner_token = _human_token(world)
    with ownership.OwnershipStore() as store:
        request_id, _token = store.request_binding(
            AGENT, OWNER, idempotency_key="idem-expired-read-0001", ttl_seconds=0
        )

    target = f"/v1/agent-ownership/requests/{request_id}"
    as_agent = _call(world, "GET", target, token=agent_token)
    assert as_agent.status == 200, as_agent.payload
    assert as_agent.payload["status"] == "expired"
    assert as_agent.payload["decided_at"] == "", "读面派生不落账"

    as_owner = _call(world, "GET", target, token=owner_token)
    assert as_owner.status == 200, as_owner.payload
    assert as_owner.payload["status"] == "expired"

    # 读没写：库里仍是 pending、没有第二条事件（落账只发生在写路径）
    with ownership.OwnershipStore() as store:
        row = store.get_request(request_id)
        actions = [event["action"] for event in store.list_events(AGENT)]
    assert row is not None
    assert row.status == "pending"
    assert actions == ["request"]


def test_get_request_keeps_pending_for_a_live_request(world: World) -> None:
    agent_token = _unbound_agent_token(world)
    created = _request(world, agent_token)

    response = _call(
        world,
        "GET",
        f"/v1/agent-ownership/requests/{created.payload['request_id']}",
        token=agent_token,
    )
    assert response.status == 200, response.payload
    assert response.payload["status"] == "pending"


def test_rerequest_after_expiry_with_same_key_returns_a_live_request(world: World) -> None:
    """#320：过期后同 ``Idempotency-Key`` 再申请 ⇒ 202 新的活请求，旧请求读作 expired。

    「死请求」的两个出口都在这一条里：读面（expired 而不是 pending）与写面
    （不再回放死请求）；确认新请求后流程照常走通。
    """
    agent_token = _unbound_agent_token(world)
    owner_token = _human_token(world)
    with ownership.OwnershipStore() as store:
        old_id, _old_token = store.request_binding(
            AGENT, OWNER, idempotency_key="idem-ownership-0001", ttl_seconds=0
        )
        old = store.get_request(old_id)

    assert old is not None
    created = _request(world, agent_token)  # 同 helper 缺省键 "idem-ownership-0001"
    assert created.status == 202, created.payload
    payload = created.payload or {}
    assert payload["request_id"] != old_id, "过期请求不能原样回放"
    assert len(payload["claim_token"]) > 20, "新请求要给新 claim_token"
    assert payload["expires_at"] > old.expires_at

    old_view = _call(
        world, "GET", f"/v1/agent-ownership/requests/{old_id}", token=agent_token
    )
    assert old_view.status == 200, old_view.payload
    assert old_view.payload["status"] == "expired"

    confirmed = _call(
        world,
        "POST",
        f"/v1/agent-ownership/requests/{payload['request_id']}/confirm",
        token=owner_token,
        body={},
    )
    assert confirmed.status == 200, confirmed.payload
    assert confirmed.payload["status"] == "active"


def test_confirm_unknown_request_is_404(world: World) -> None:
    owner_token = _human_token(world)

    response = _call(
        world,
        "POST",
        "/v1/agent-ownership/requests/deadbeefdeadbeef/confirm",
        token=owner_token,
        body={},
    )
    assert response.status == 404, response.payload
    assert response.payload["code"] == "request_not_found"


def test_repeated_confirm_is_idempotent(world: World) -> None:
    agent_token = _unbound_agent_token(world)
    owner_token = _human_token(world)
    created = _request(world, agent_token)
    target = f"/v1/agent-ownership/requests/{created.payload['request_id']}/confirm"

    first = _call(world, "POST", target, token=owner_token, body={})
    assert first.status == 200, first.payload
    again = _call(world, "POST", target, token=owner_token, body={})
    assert again.status == 200, again.payload
    assert again.payload["revision"] == first.payload["revision"], "重复确认不动 revision"


# ── 5. 拒绝 ───────────────────────────────────────────────────────────────


def test_reject_then_repeat_is_idempotent(world: World) -> None:
    agent_token = _unbound_agent_token(world)
    owner_token = _human_token(world)
    created = _request(world, agent_token)
    target = f"/v1/agent-ownership/requests/{created.payload['request_id']}/reject"

    first = _call(world, "POST", target, token=owner_token)
    assert first.status == 200, first.payload
    assert first.payload["status"] == "rejected"
    assert first.payload["decided_by"] == OWNER

    again = _call(world, "POST", target, token=owner_token)
    assert again.status == 200, again.payload
    assert again.payload["status"] == "rejected"

    # 拒绝之后再确认 ⇒ 终态不可再确认（409）
    confirm = _call(
        world,
        "POST",
        f"/v1/agent-ownership/requests/{created.payload['request_id']}/confirm",
        token=owner_token,
        body={},
    )
    assert confirm.status == 409, confirm.payload
    assert confirm.payload["code"] == "already_decided"


def test_reject_by_non_target_human_is_403(world: World) -> None:
    agent_token = _unbound_agent_token(world)
    other_token = _human_token(world, OTHER_HUMAN)
    created = _request(world, agent_token)

    response = _call(
        world,
        "POST",
        f"/v1/agent-ownership/requests/{created.payload['request_id']}/reject",
        token=other_token,
    )
    assert response.status == 403, response.payload
    assert response.payload["code"] == "not_target_owner"


# ── 6. 读请求 / 读绑定 ────────────────────────────────────────────────────


def _confirmed_request(world: World) -> tuple[str, str, str]:
    """跑完 request → confirm，返回 ``(request_id, agent_token, owner_token)``。"""
    agent_token = _unbound_agent_token(world)
    owner_token = _human_token(world)
    created = _request(world, agent_token)
    request_id = created.payload["request_id"]
    confirmed = _call(
        world,
        "POST",
        f"/v1/agent-ownership/requests/{request_id}/confirm",
        token=owner_token,
        body={},
    )
    assert confirmed.status == 200, confirmed.payload
    return request_id, agent_token, owner_token


def test_request_readable_by_agent_and_owner_only(world: World) -> None:
    request_id, agent_token, owner_token = _confirmed_request(world)
    target = f"/v1/agent-ownership/requests/{request_id}"

    as_agent = _call(world, "GET", target, token=agent_token)
    assert as_agent.status == 200, as_agent.payload
    assert as_agent.payload["status"] == "confirmed"
    assert as_agent.payload["agent_uid"] == AGENT

    as_owner = _call(world, "GET", target, token=owner_token)
    assert as_owner.status == 200, as_owner.payload

    third = _human_token(world, OTHER_HUMAN)
    as_third = _call(world, "GET", target, token=third)
    assert as_third.status == 403, as_third.payload
    assert as_third.payload["code"] == "not_target_owner"


def test_request_projection_has_no_token_hash(world: World) -> None:
    """⚠️ 契约变更（#321）：请求投影补 ``display_name``（agent 的 identities.display_name）。

    既有的「不含 token_hash / claim_token」判据逐字保留；新增字段是唯一变化。
    """
    request_id, agent_token, _owner_token = _confirmed_request(world)

    response = _call(
        world, "GET", f"/v1/agent-ownership/requests/{request_id}", token=agent_token
    )
    assert response.status == 200, response.payload
    assert "token_hash" not in response.payload
    assert "claim_token" not in response.payload
    assert set(response.payload) == {
        "request_id",
        "agent_uid",
        "display_name",
        "target_owner_uid",
        "status",
        "revision",
        "created_at",
        "expires_at",
        "decided_at",
        "decided_by",
    }
    assert response.payload["display_name"] == ""


def test_binding_readable_by_agent_and_owner_only(world: World) -> None:
    _request_id, agent_token, owner_token = _confirmed_request(world)
    target = f"/v1/agents/{AGENT}/ownership"

    as_agent = _call(world, "GET", target, token=agent_token)
    assert as_agent.status == 200, as_agent.payload
    assert as_agent.payload["owner_uid"] == OWNER

    as_owner = _call(world, "GET", target, token=owner_token)
    assert as_owner.status == 200, as_owner.payload

    third_human = _human_token(world, OTHER_HUMAN)
    as_third = _call(world, "GET", target, token=third_human)
    assert as_third.status == 403, as_third.payload
    assert as_third.payload["code"] == "not_owner"

    other_agent_token = _agent_token(world, OTHER_AGENT)
    as_other_agent = _call(world, "GET", target, token=other_agent_token)
    assert as_other_agent.status == 403, as_other_agent.payload
    assert as_other_agent.payload["code"] == errors.CODE_FORBIDDEN
    assert as_other_agent.payload["details"]["reason"] == "agent_uid_mismatch"


def test_binding_read_for_unbound_agent_is_404_even_for_human(world: World) -> None:
    owner_token = _human_token(world)

    response = _call(world, "GET", f"/v1/agents/{AGENT}/ownership", token=owner_token)
    assert response.status == 404, response.payload
    assert response.payload["code"] == errors.CODE_AGENT_NOT_BOUND


# ── 7. 错误信封与投影纪律 ─────────────────────────────────────────────────


def test_error_envelopes_carry_stable_codes_and_no_identity(world: World) -> None:
    """``details.reason`` 是稳定码；message 里不出现 uid / token 片段。"""
    agent_token = _unbound_agent_token(world)
    owner_token = _human_token(world)
    created = _request(world, agent_token)
    target = f"/v1/agent-ownership/requests/{created.payload['request_id']}/confirm"

    wrong_person = _call(world, "POST", target, token=_human_token(world, OTHER_HUMAN), body={})
    missing = _call(
        world, "POST", "/v1/agent-ownership/requests/feedfacefeedface/reject", token=owner_token
    )
    seen = [wrong_person, missing]
    for response in seen:
        envelope = _envelope(response)
        assert envelope["code"] in errors.ENVELOPE_CODES
        assert envelope["details"]["reason"], "每个失败都必须说明是哪一种拒绝"
        assert response.headers["X-Request-Id"] == envelope["request_id"]
        for needle in (AGENT, OWNER, OTHER_HUMAN, created.payload["claim_token"]):
            assert needle not in envelope["message"], f"message 泄露了身份事实：{needle}"
            assert needle not in response.headers.get("X-Request-Id", "")


def test_ownership_operations_are_contract_declared_and_routed() -> None:
    """契约 conformance：P2a 五条 + P2b 两条 + P5b 一条全在 ``api-v1.yaml``，且没有未声明的路由。"""
    declared = app_module.contract_operations()
    for group in (OPERATIONS, OPERATIONS_P2B, OPERATIONS_P5B, OPERATIONS_321):
        assert group <= declared, sorted(group - declared)
        assert group <= app_module.served_operations()
        assert group <= app_module.routed_operations()
        assert group.isdisjoint(app_module.pending_operations())
    assert app_module.served_operations() - declared == frozenset(
        {"GET /openapi.json", "GET /v1/meta/status-semantics"}
    )


def test_only_the_request_endpoint_skips_the_ownership_level() -> None:
    """路由表就是「例外只有一处」的证据（不是注释，是数据结构）。"""
    skipping = {
        spec.key for spec in app_module._WRITE_ROUTES if not spec.check_ownership  # noqa: SLF001
    }
    assert skipping == {"POST /v1/agents/{agentUid}/ownership-requests"}


# ── 8. 撤销归属（#28 P2b）────────────────────────────────────────────────


def _revoke(world: World, token: str, *, agent_uid: str = AGENT, body: Any = None, target: str = ""):
    return _call(
        world,
        "DELETE",
        target or f"/v1/agents/{agent_uid}/ownership",
        token=token,
        body=body,
    )


def _confirmed_binding(world: World) -> tuple[str, str, int]:
    """跑完 request → confirm，返回 ``(agent_token, owner_token, revision)``。"""
    _request_id, agent_token, owner_token = _confirmed_request(world)
    read = _call(world, "GET", f"/v1/agents/{AGENT}/ownership", token=agent_token)
    assert read.status == 200, read.payload
    return agent_token, owner_token, int(read.payload["revision"])


def _shared_project(
    world: World,
    *,
    owner_role: str,
    project_id: str = PROJECT,
    agent_role: str = "reporter",
) -> str:
    """造一个 **owner 与 agent 都是有效成员** 的项目（= 授权天花板里的「共享项目」）。

    🔴 关掉夹具的「按角色补授权」：本组用例验的就是授权集合本身，夹具顺手补一批
    会让「集合没变」这条断言失去意义。human / app 本来也不会被补。
    """
    world.grant_scopes_for_role = False
    world.add_project(project_id)
    world.add_member(OWNER, owner_role, project_id=project_id)
    world.add_member(AGENT, agent_role, project_id=project_id)
    return project_id


def _events_of(agent_uid: str) -> list[dict[str, Any]]:
    with ownership.OwnershipStore() as store:
        return store.list_events(agent_uid)


def test_owner_revokes_binding_and_revision_increments(world: World) -> None:
    """owner 本人撤销 ⇒ 200 ``status=revoked`` 且 ``revision`` 递增 1。"""
    _, owner_token, before_revision = _confirmed_binding(world)

    response = _revoke(world, owner_token, body={"reason": "交给别人"})

    assert response.status == 200, response.payload
    payload = response.payload
    assert payload["agent_uid"] == AGENT
    assert payload["owner_uid"] == OWNER
    assert payload["status"] == "revoked"
    assert payload["revision"] == before_revision + 1
    # 读出口纪律：绑定投影里没有凭据材料
    assert "token_hash" not in payload and "claim_token" not in payload
    assert set(payload) == {
        "agent_uid",
        "owner_uid",
        "status",
        "revision",
        "created_at",
        "confirmed_at",
        "grants",
        # #395：默认授权开关的当前状态（与 grants 同一份事实的投影）
        "default_authorization_enabled",
    }
    # 审计轨迹：request → confirm → revoke（理由落在事件上）
    events = _events_of(AGENT)
    assert [event["action"] for event in events] == ["request", "confirm", "revoke"]
    assert events[-1]["actor_kind"] == "human"
    assert events[-1]["reason"] == "交给别人"


def test_repeated_revoke_is_idempotent(world: World) -> None:
    """已 revoked 再撤 ⇒ 仍 200、``revision`` 不变、不写第二条 revoke 事件。"""
    _agent_token, owner_token, before_revision = _confirmed_binding(world)

    first = _revoke(world, owner_token)
    assert first.status == 200, first.payload
    again = _revoke(world, owner_token)

    assert again.status == 200, again.payload
    assert again.payload["revision"] == first.payload["revision"] == before_revision + 1
    revokes = [e for e in _events_of(AGENT) if e["action"] == "revoke"]
    assert len(revokes) == 1, "幂等撤销不能再写一条事件"


def test_revoke_by_third_party_human_is_403_not_owner(world: World) -> None:
    """第三方 human ⇒ 403 ``not_owner``，且绑定**没被动过**（revision 不变）。"""
    _agent_token, _owner_token, before_revision = _confirmed_binding(world)
    third = _human_token(world, OTHER_HUMAN)

    response = _revoke(world, third)

    assert response.status == 403, response.payload
    assert response.payload["code"] == errors.CODE_NOT_OWNER
    assert response.payload["details"]["reason"] == "not_owner"
    with ownership.OwnershipStore() as store:
        binding = store.get_binding(AGENT)
    assert binding is not None and binding.status == "active"
    assert binding.revision == before_revision


def test_revoke_by_agent_credential_is_403_kind_not_human(world: World) -> None:
    """智能体不能撤自己的绑定（HTTP 只认人类凭据；管理员撤销走 CLI）。"""
    agent_token, _owner_token, _revision = _confirmed_binding(world)

    response = _revoke(world, agent_token)

    assert response.status == 403, response.payload
    assert response.payload["code"] == errors.CODE_FORBIDDEN
    assert response.payload["details"]["reason"] == "kind_not_human"


def test_revoke_unbound_agent_is_404(world: World) -> None:
    """路径 agent 没有绑定 ⇒ 404 ``agent_not_bound``（资源不存在，不是「无权」）。"""
    owner_token = _human_token(world)

    response = _revoke(world, owner_token, agent_uid=GHOST)

    assert response.status == 404, response.payload
    assert response.payload["code"] == errors.CODE_AGENT_NOT_BOUND


def test_revoke_body_is_reason_only_and_must_be_a_string(world: World) -> None:
    """请求体只认 ``reason``（字符串，空串合法）；别的一律 400。"""
    _agent_token, owner_token, _revision = _confirmed_binding(world)

    extra = _revoke(world, owner_token, body={"reason": "x", "actor_uid": OWNER})
    assert extra.status == 400, extra.payload
    assert extra.payload["code"] == errors.CODE_INVALID_ARGUMENT
    assert extra.payload["details"]["reason"] == "unknown_body_field"
    assert extra.payload["details"]["field"] == "actor_uid"

    not_string = _revoke(world, owner_token, body={"reason": 5})
    assert not_string.status == 400, not_string.payload
    assert not_string.payload["details"]["reason"] == "reason_not_string"

    # 空串合法：不给理由 / 理由为空是同一件事
    empty = _revoke(world, owner_token, body={"reason": ""})
    assert empty.status == 200, empty.payload
    assert empty.payload["status"] == "revoked"


def test_old_credential_is_refused_after_revoke(world: World) -> None:
    """撤销后同一把旧凭据的下一次业务请求 ⇒ 403 ``binding_revoked``（P1b 现有顺序）。"""
    agent_token, owner_token, _revision = _confirmed_binding(world)

    assert _revoke(world, owner_token).status == 200

    response = world.get("/v1/projects", token=agent_token)
    assert response.status == 403, response.payload
    assert response.payload["code"] == errors.CODE_BINDING_REVOKED


# ── 9. owner 反查（#28 P2b）───────────────────────────────────────────────


def _owner_agents(world: World, token: str, *, owner_uid: str = OWNER, query: str = ""):
    target = f"/v1/owners/{owner_uid}/agents"
    return _call(world, "GET", f"{target}{query}", token=token)


def test_owner_agents_lists_active_by_default_and_filters_revoked(world: World) -> None:
    """缺省只列 active；``include_revoked=true`` 才把 revoked 一起带回来。"""
    _, owner_token, _revision = _confirmed_binding(world)
    other_agent_token = _agent_token(world, OTHER_AGENT)  # 第二个 agent，owner 同为 OWNER

    default = _owner_agents(world, owner_token)
    assert default.status == 200, default.payload
    assert default.payload["owner_uid"] == OWNER
    assert {item["agent_uid"] for item in default.payload["agents"]} == {AGENT, OTHER_AGENT}
    # 排序沿用领域层 ``created_at, agent_uid``
    keys = [(item["created_at"], item["agent_uid"]) for item in default.payload["agents"]]
    assert keys == sorted(keys)
    # 读出里没有凭据材料
    assert "token_hash" not in json.dumps(default.payload)

    assert _revoke(world, owner_token).status == 200

    still_active = _owner_agents(world, owner_token)
    assert still_active.status == 200, still_active.payload
    assert [item["agent_uid"] for item in still_active.payload["agents"]] == [OTHER_AGENT]

    with_revoked = _owner_agents(world, owner_token, query="?include_revoked=true")
    assert with_revoked.status == 200, with_revoked.payload
    statuses = {item["agent_uid"]: item["status"] for item in with_revoked.payload["agents"]}
    assert statuses == {AGENT: "revoked", OTHER_AGENT: "active"}

    # 大小写不敏感
    upper = _owner_agents(world, owner_token, query="?include_revoked=TRUE")
    assert upper.status == 200, upper.payload
    assert len(upper.payload["agents"]) == 2

    # agent 凭据（还有效的那一把）拿不到「名下的智能体」：
    # 撤销后的调用方在 gate 那一层就已被 ``binding_revoked`` 拦住，走不到 kind 判据，
    # 所以这条要用另一只仍 active 的 agent 来钉。
    as_agent = _owner_agents(world, other_agent_token)
    assert as_agent.status == 403, as_agent.payload
    assert as_agent.payload["details"]["reason"] == "kind_not_human"


def test_owner_agents_empty_result_is_200_with_empty_array(world: World) -> None:
    """名下没有绑定 ⇒ 200 + ``[]``（不是 404：这个人存在，只是还没带 agent）。"""
    owner_token = _human_token(world)

    response = _owner_agents(world, owner_token)

    assert response.status == 200, response.payload
    assert response.payload == {"owner_uid": OWNER, "agents": []}


def test_owner_agents_rejects_another_persons_uid(world: World) -> None:
    """路径 owner 与凭据 uid 不一致 ⇒ 403 ``owner_uid_mismatch``（不是空结果）。"""
    _confirmed_binding(world)
    third = _human_token(world, OTHER_HUMAN)

    response = _owner_agents(world, third)

    assert response.status == 403, response.payload
    assert response.payload["code"] == errors.CODE_FORBIDDEN
    assert response.payload["details"]["reason"] == errors.REASON_OWNER_UID_MISMATCH


def test_owner_agents_rejects_invalid_include_revoked(world: World) -> None:
    """只认 ``true`` / ``false``；其他值（含空串）⇒ 400 ``invalid_include_revoked``。"""
    owner_token = _human_token(world)

    for query in ("?include_revoked=yes", "?include_revoked=", "?include_revoked=1"):
        response = _owner_agents(world, owner_token, query=query)
        assert response.status == 400, (query, response.payload)
        assert response.payload["code"] == errors.CODE_INVALID_ARGUMENT
        reason = response.payload["details"]["reason"]
        assert reason == errors.REASON_INVALID_INCLUDE_REVOKED, query

    unknown = _owner_agents(world, owner_token, query="?limit=5")
    assert unknown.status == 400, unknown.payload
    assert unknown.payload["details"]["reason"] == "unknown_parameter"


def test_owner_agents_entries_reuse_the_binding_projection(world: World) -> None:
    """每一项都是 ``OwnershipBinding``（含 grants），不带请求/凭据材料。"""
    _agent_token, owner_token, _revision = _confirmed_binding(world)

    response = _owner_agents(world, owner_token)

    assert response.status == 200, response.payload
    (item,) = response.payload["agents"]
    assert set(item) == {
        "agent_uid",
        "owner_uid",
        "status",
        "revision",
        "created_at",
        "confirmed_at",
        "grants",
        # #395：同一份绑定投影（含默认授权开关状态）
        "default_authorization_enabled",
    }
    assert {grant["scope"] for grant in item["grants"]} == set(ownership.DEFAULT_SELF_GRANTS)


# ── 9. 条件更新冲突（#28 P3）─────────────────────────────────────────────
#
# 领域层在事务内读完现状、写时用「读到的那一版」做条件更新；命中 0 行 ⇒
# ``revision_conflict``。接口层要做的只有一件事：把它翻成 **409**（不是 500，
# 也不是 403 —— 调用方既不是没资格、参数也没错，只是读到的那一版不在了）。
# 制造那一版要靠并发注入（见 ``test_identity_ownership.py``），这里钉映射与
# 「不搬运领域文案」这两条契约。


def test_revoke_revision_conflict_maps_to_409(world: World, monkeypatch) -> None:
    """撤销时的 CAS 失败 ⇒ 409 + 稳定 code，且绑定没被动过。"""
    _agent_token, owner_token, revision = _confirmed_binding(world)

    def conflicted(*_args: Any, **_kwargs: Any):
        raise ownership.OwnershipError(
            ownership.CODE_REVISION_CONFLICT, f"绑定 {AGENT} 被并发改动（内部文案）"
        )

    monkeypatch.setattr(ownership.OwnershipStore, "revoke", conflicted)

    response = _revoke(world, owner_token)

    assert response.status == 409, response.payload
    assert response.payload["code"] == errors.CODE_REVISION_CONFLICT
    assert response.payload["details"]["reason"] == "revision_conflict"
    # 领域文案（含 uid）不搬到响应里
    assert AGENT not in json.dumps(response.payload, ensure_ascii=False)
    assert "内部文案" not in json.dumps(response.payload, ensure_ascii=False)

    with ownership.OwnershipStore() as store:
        binding = store.get_binding(AGENT)
    assert binding is not None
    assert (binding.status, binding.revision) == ("active", revision)


def test_confirm_revision_conflict_maps_to_409(world: World, monkeypatch) -> None:
    """换绑确认时的 CAS 失败同样 409，且请求仍是 pending（不写半截状态）。"""
    agent_token = _unbound_agent_token(world)
    owner_token = _human_token(world)
    created = _request(world, agent_token)
    assert created.status == 202, created.payload
    request_id = created.payload["request_id"]

    def conflicted(*_args: Any, **_kwargs: Any):
        raise ownership.OwnershipError(ownership.CODE_REVISION_CONFLICT, "换绑冲突")

    monkeypatch.setattr(ownership.OwnershipStore, "confirm", conflicted)

    response = _call(
        world,
        "POST",
        f"/v1/agent-ownership/requests/{request_id}/confirm",
        token=owner_token,
        body={},
    )

    assert response.status == 409, response.payload
    assert response.payload["code"] == errors.CODE_REVISION_CONFLICT
    assert response.payload["details"]["reason"] == "revision_conflict"
    with ownership.OwnershipStore() as store:
        assert store.get_request(request_id).status == "pending"


# ── 10. owner 自管授权（#51 P5b · PUT grants + owner 天花板）────────────────
#
# 本组钉五件事：
#
# 1. **只有当前 owner 本人**能改（人类；第三方 ⇒ not_owner；智能体 ⇒ kind_not_human）；
# 2. **丢失更新防护**：``expected_revision`` 必填，给了对不上 ⇒ 409 且账本一个字节没动；
# 3. **PUT 幂等**：同一份清单重复发 ⇒ 200、``revision`` 不变、不写第二条 ``grant`` 事件；
# 4. **owner 天花板**：授不出去的项 ⇒ 403 ``grant_exceeds_owner`` + ``details.scope``；
#    没有共享项目时只允许默认七项；``initial_grants`` 走同一条判据（不再有旁路）；
# 5. 改完授权只抬 ``revision``（授权 CAS），**不抬凭据纪元** ⇒ 旧凭据继续有效，
#    权限集合每请求实时读取（回收立即拒绝、提权立即生效）—— 契约变更见 0.9.1 · B1。


def _put_grants(
    world: World,
    token: str,
    *,
    agent_uid: str = AGENT,
    body: dict[str, Any] | None = None,
):
    return _call(
        world, "PUT", f"/v1/agents/{agent_uid}/ownership/grants", token=token, body=body
    )


def _grants_of(world: World, *, agent_uid: str = AGENT) -> dict[str, str]:
    with ownership.OwnershipStore() as store:
        return {grant.scope: grant.acting_as for grant in store.list_grants(agent_uid)}


def _revision_of(agent_uid: str = AGENT) -> int:
    with ownership.OwnershipStore() as store:
        binding = store.get_binding(agent_uid)
    assert binding is not None
    return int(binding.revision)


def test_owner_replaces_grants_and_sees_new_revision(world: World) -> None:
    _agent_token, owner_token, revision = _confirmed_binding(world)
    _shared_project(world, owner_role="maintainer")

    response = _put_grants(
        world,
        owner_token,
        body={
            "grants": ["issue:read", "task:manage"],
            "expected_revision": revision,
            "reason": "让分身能派活",
        },
    )

    assert response.status == 200, response.payload
    assert response.payload["revision"] == revision + 1
    assert {g["scope"] for g in response.payload["grants"]} == {"issue:read", "task:manage"}
    assert _grants_of(world) == {"issue:read": "self", "task:manage": "self"}
    # 完整替换：确认时的默认七项里没点名的全部消失
    assert "file:write" not in _grants_of(world)
    # 一次 grant 事件，revision 与响应一致，reason 落进审计
    events = _events_of(AGENT)
    assert events[-1]["action"] == "grant"
    assert int(events[-1]["revision"]) == revision + 1
    assert "让分身能派活" in events[-1]["reason"]


def test_grants_put_on_unbound_agent_is_404(world: World) -> None:
    owner_token = _human_token(world)

    response = _put_grants(
        world, owner_token, body={"grants": ["issue:read"], "expected_revision": 1}
    )

    assert response.status == 404, response.payload
    assert response.payload["code"] == errors.CODE_AGENT_NOT_BOUND


def test_grants_put_by_third_party_human_is_403_not_owner(world: World) -> None:
    _agent_token, _owner_token, revision = _confirmed_binding(world)
    stranger = _human_token(world, OTHER_HUMAN)

    response = _put_grants(
        world, stranger, body={"grants": [], "expected_revision": revision}
    )

    assert response.status == 403, response.payload
    assert response.payload["code"] == errors.CODE_NOT_OWNER
    assert _grants_of(world) == {scope: "self" for scope in ownership.DEFAULT_SELF_GRANTS}


def test_grants_put_by_agent_credential_is_403_kind_not_human(world: World) -> None:
    agent_token, _owner_token, revision = _confirmed_binding(world)

    response = _put_grants(
        world, agent_token, body={"grants": [], "expected_revision": revision}
    )

    assert response.status == 403, response.payload
    assert response.payload["code"] == errors.CODE_FORBIDDEN
    assert response.payload["details"]["reason"] == "kind_not_human"


def test_grants_put_body_is_a_strict_whitelist(world: World) -> None:
    _agent_token, owner_token, revision = _confirmed_binding(world)

    def code_and_reason(body: dict[str, Any]) -> tuple[int, str, str]:
        response = _put_grants(world, owner_token, body=body)
        assert response.status == 400, response.payload
        return (
            response.status,
            response.payload["code"],
            response.payload["details"]["reason"],
        )

    # 身份字段出现即拒：谁能改只由凭据决定
    assert code_and_reason(
        {"grants": [], "expected_revision": revision, "actor_uid": AGENT}
    )[2] == "unknown_body_field"
    assert code_and_reason(
        {"grants": [], "expected_revision": revision, "admin": True}
    )[2] == "unknown_body_field"
    # grants 必填；类型必须是字符串数组（空数组合法，见下一条用例）
    assert code_and_reason({"expected_revision": revision})[2] == "grants_required"
    assert code_and_reason(
        {"grants": "issue:read", "expected_revision": revision}
    )[2] == "grants_not_string_list"
    assert code_and_reason(
        {"grants": [1, 2], "expected_revision": revision}
    )[2] == "grants_not_string_list"
    # reason 必须是字符串（空串合法）
    assert code_and_reason(
        {"grants": [], "expected_revision": revision, "reason": 7}
    )[2] == "reason_not_string"


def test_grants_put_requires_an_integer_expected_revision(world: World) -> None:
    _agent_token, owner_token, revision = _confirmed_binding(world)

    for body in (
        {"grants": []},
        {"grants": [], "expected_revision": "1"},
        {"grants": [], "expected_revision": True},
        {"grants": [], "expected_revision": None},
    ):
        response = _put_grants(world, owner_token, body=body)
        assert response.status == 400, response.payload
        assert response.payload["code"] == errors.CODE_EXPECTED_REVISION_REQUIRED

    # 一个字节都没写
    assert _revision_of() == revision


def test_grants_put_rejects_out_of_catalog_scopes(world: World) -> None:
    _agent_token, owner_token, revision = _confirmed_binding(world)
    _shared_project(world, owner_role="owner")

    cases = (
        (["chat:read"], "unknown_scope"),
        (["ownership:manage"], "scope_not_grantable"),
        (["admin:anything"], "scope_not_grantable"),
    )
    for grants, reason in cases:
        response = _put_grants(
            world, owner_token, body={"grants": grants, "expected_revision": revision}
        )
        assert response.status == 400, response.payload
        assert response.payload["code"] == errors.CODE_INVALID_ARGUMENT
        assert response.payload["details"]["reason"] == reason

    # 形状错先于天花板：未知作用域不会被当成「越权」403
    assert _revision_of() == revision


def test_grants_put_stale_revision_is_409_without_event_or_bump(world: World) -> None:
    _agent_token, owner_token, revision = _confirmed_binding(world)

    response = _put_grants(
        world, owner_token, body={"grants": [], "expected_revision": revision + 5}
    )

    assert response.status == 409, response.payload
    assert response.payload["code"] == errors.CODE_REVISION_CONFLICT
    assert response.payload["details"]["reason"] == "revision_conflict"
    assert _revision_of() == revision
    assert [event["action"] for event in _events_of(AGENT)] == ["request", "confirm"]


def test_grants_put_is_idempotent_for_the_same_set(world: World) -> None:
    _agent_token, owner_token, revision = _confirmed_binding(world)
    body = {
        "grants": sorted(ownership.DEFAULT_SELF_GRANTS),
        "expected_revision": revision,
    }

    first = _put_grants(world, owner_token, body=body)
    assert first.status == 200, first.payload
    # 与确认时的基线逐条相同 ⇒ 不抬版本、不写第二个事件
    assert first.payload["revision"] == revision
    assert _revision_of() == revision
    assert [event["action"] for event in _events_of(AGENT)] == ["request", "confirm"]

    # 顺序不同、重复项不同也算「同一集合」（按集合比较，不按字面量）
    shuffled = {
        "grants": sorted(ownership.DEFAULT_SELF_GRANTS, reverse=True),
        "expected_revision": revision,
    }
    second = _put_grants(world, owner_token, body=shuffled)
    assert second.status == 200, second.payload
    assert second.payload["revision"] == revision
    assert _revision_of() == revision


def test_grants_put_empty_array_clears_the_set(world: World) -> None:
    _agent_token, owner_token, revision = _confirmed_binding(world)

    response = _put_grants(world, owner_token, body={"grants": [], "expected_revision": revision})

    assert response.status == 200, response.payload
    assert response.payload["grants"] == []
    assert response.payload["revision"] == revision + 1
    assert _grants_of(world) == {}
    assert _events_of(AGENT)[-1]["reason"] == "none"


def test_grants_change_keeps_old_credential_working(world: World) -> None:
    """契约变更（0.9.1 · B1）：改授权只抬 ``revision``，**不抬凭据纪元**。

    旧断言是「改授权后旧凭据下一次业务请求 403 ``authz_stale``」。B1 起
    ``revision`` 只做授权 CAS（``expected_revision``），凭据侧读的是
    ``credential_revision`` ⇒ 长期 key 继续有效，权限集合每请求实时读取：
    回收立即拒绝（``grant_missing``）、加回立即放行（同一把 key、无需重铸）。
    """
    agent_token, owner_token, revision = _confirmed_binding(world)
    _shared_project(world, owner_role="maintainer")
    assert world.get(f"/v1/projects/{PROJECT}/issues", token=agent_token).status == 200

    # 回收全部 self 授权 ⇒ revision + 1、凭据纪元不变
    narrowed = _put_grants(
        world, owner_token, body={"grants": [], "expected_revision": revision}
    )
    assert narrowed.status == 200, narrowed.payload
    assert narrowed.payload["revision"] == revision + 1

    # 凭据仍通过归属级（不是 authz_stale），只是授权集合已清空 ⇒ 403 grant_missing
    denied = world.get(f"/v1/projects/{PROJECT}/issues", token=agent_token)
    assert denied.status == 403, denied.payload
    assert denied.payload["code"] == errors.CODE_GRANT_MISSING

    # 提权（授回 read）⇒ 同一把旧 key 立刻可用（无需重铸）
    widened = _put_grants(
        world,
        owner_token,
        body={
            "grants": ["issue:read", "project:read"],
            "expected_revision": revision + 1,
        },
    )
    assert widened.status == 200, widened.payload
    assert widened.payload["revision"] == revision + 2
    allowed = world.get(f"/v1/projects/{PROJECT}/issues", token=agent_token)
    assert allowed.status == 200, allowed.payload


# ── 10.1 owner 天花板（#51 P5b）────────────────────────────────────────────


def test_ceiling_blocks_reporter_owner_from_granting_task_manage(world: World) -> None:
    """reporter 的 owner 授不出 ``task:manage``（那是 maintainer 档）⇒ 403 + details.scope。"""
    _agent_token, owner_token, revision = _confirmed_binding(world)
    _shared_project(world, owner_role="reporter")

    response = _put_grants(
        world, owner_token, body={"grants": ["task:manage"], "expected_revision": revision}
    )

    assert response.status == 403, response.payload
    assert response.payload["code"] == errors.CODE_GRANT_EXCEEDS_OWNER
    assert response.payload["details"]["scope"] == "task:manage"
    assert response.payload["details"]["reason"] == errors.CODE_GRANT_EXCEEDS_OWNER
    # 越权不入账：集合与 revision 都没动
    assert _grants_of(world) == {scope: "self" for scope in ownership.DEFAULT_SELF_GRANTS}
    assert _revision_of() == revision


def test_ceiling_allows_maintainer_owner_to_grant_task_manage(world: World) -> None:
    _agent_token, owner_token, revision = _confirmed_binding(world)
    _shared_project(world, owner_role="maintainer")

    response = _put_grants(
        world,
        owner_token,
        body={"grants": ["task:manage", "issue:read"], "expected_revision": revision},
    )

    assert response.status == 200, response.payload
    assert {g["scope"] for g in response.payload["grants"]} == {"task:manage", "issue:read"}


def test_ceiling_without_a_shared_project_allows_only_the_default_baseline(
    world: World,
) -> None:
    """没有共享项目 ⇒ 只允许 ``DEFAULT_SELF_GRANTS``（「先确认、再拉进项目」是正常顺序）。"""
    _agent_token, owner_token, revision = _confirmed_binding(world)

    baseline = _put_grants(
        world,
        owner_token,
        body={"grants": sorted(ownership.DEFAULT_SELF_GRANTS), "expected_revision": revision},
    )
    assert baseline.status == 200, baseline.payload

    extra = _put_grants(
        world,
        owner_token,
        body={"grants": ["issue:read", "version:manage"], "expected_revision": revision},
    )
    assert extra.status == 403, extra.payload
    assert extra.payload["code"] == errors.CODE_GRANT_EXCEEDS_OWNER
    assert extra.payload["details"]["scope"] == "version:manage"


def test_ceiling_uses_the_best_shared_project_role(world: World) -> None:
    """多个共享项目取**够格的那个**：P1 里是 reporter 不够，P2 里是 maintainer 就够。"""
    _agent_token, owner_token, revision = _confirmed_binding(world)
    _shared_project(world, owner_role="reporter", project_id=PROJECT)
    _shared_project(world, owner_role="maintainer", project_id=PROJECT_2)

    response = _put_grants(
        world, owner_token, body={"grants": ["task:manage"], "expected_revision": revision}
    )

    assert response.status == 200, response.payload


def test_ceiling_ignores_revoked_memberships(world: World) -> None:
    """成员关系被撤销 ⇒ 不算共享项目（``revoked_at_ms`` 置位即失效）。"""
    _agent_token, owner_token, revision = _confirmed_binding(world)
    # 只造「owner 的成员行已经是撤销态」的项目：双方都在，但 owner 那一侧不算数
    world.grant_scopes_for_role = False
    world.add_project(PROJECT)
    world.add_member(OWNER, "maintainer", project_id=PROJECT, revoked=True)
    world.add_member(AGENT, "reporter", project_id=PROJECT)

    response = _put_grants(
        world, owner_token, body={"grants": ["task:manage"], "expected_revision": revision}
    )

    assert response.status == 403, response.payload
    assert response.payload["code"] == errors.CODE_GRANT_EXCEEDS_OWNER


def test_confirm_initial_grants_cannot_bypass_the_owner_ceiling(world: World) -> None:
    """P5b 关掉的旁路：``initial_grants`` 越出默认基线的部分同样过天花板。"""
    agent_token = _unbound_agent_token(world)
    owner_token = _human_token(world)
    created = _request(world, agent_token)
    _shared_project(world, owner_role="reporter")
    request_id = created.payload["request_id"]

    blocked = _call(
        world,
        "POST",
        f"/v1/agent-ownership/requests/{request_id}/confirm",
        token=owner_token,
        body={"initial_grants": ["task:manage"]},
    )
    assert blocked.status == 403, blocked.payload
    assert blocked.payload["code"] == errors.CODE_GRANT_EXCEEDS_OWNER
    assert blocked.payload["details"]["scope"] == "task:manage"
    # 请求仍是 pending（没有半截写入）
    with ownership.OwnershipStore() as store:
        pending = store.get_request(request_id)
    assert pending is not None and pending.status == "pending"

    # 去掉越权项就能确认：默认七项 + 一个够格的额外项
    ok = _call(
        world,
        "POST",
        f"/v1/agent-ownership/requests/{request_id}/confirm",
        token=owner_token,
        body={"initial_grants": ["issue:write:owner"]},
    )
    assert ok.status == 200, ok.payload
    assert {g["scope"] for g in ok.payload["grants"]} == set(
        ownership.DEFAULT_SELF_GRANTS
    ) | {"issue:write:owner"}


# ── 13. owner 侧待确认请求列表（#321）──────────────────────────────────────


def _owner_requests(
    world: World, token: str, *, owner_uid: str = OWNER, query: str = ""
):
    target = f"/v1/owners/{owner_uid}/ownership-requests"
    return _call(world, "GET", f"{target}{query}", token=token)


def _identity_db() -> sqlite3.Connection:
    from shepherd.identity_store import get_identity_db_path

    conn = sqlite3.connect(get_identity_db_path())
    conn.row_factory = sqlite3.Row
    return conn


def _set_display_name(uid: str, name: str) -> None:
    conn = _identity_db()
    try:
        conn.execute("UPDATE identities SET display_name = ? WHERE uid = ?", (name, uid))
        conn.commit()
    finally:
        conn.close()


def _set_request_times(
    request_id: str, *, created_at: str | None = None, expires_at: str | None = None
) -> None:
    conn = _identity_db()
    try:
        if created_at is not None:
            conn.execute(
                "UPDATE agent_ownership_requests SET created_at = ? WHERE request_id = ?",
                (created_at, request_id),
            )
        if expires_at is not None:
            conn.execute(
                "UPDATE agent_ownership_requests SET expires_at = ? WHERE request_id = ?",
                (expires_at, request_id),
            )
        conn.commit()
    finally:
        conn.close()


def _stored_request(request_id: str) -> dict[str, Any]:
    conn = _identity_db()
    try:
        row = conn.execute(
            "SELECT * FROM agent_ownership_requests WHERE request_id = ?", (request_id,)
        ).fetchone()
        return dict(row) if row is not None else {}
    finally:
        conn.close()


def _event_actions(agent_uid: str) -> list[str]:
    conn = _identity_db()
    try:
        rows = conn.execute(
            "SELECT action FROM agent_ownership_events WHERE agent_uid = ? ORDER BY event_id",
            (agent_uid,),
        ).fetchall()
        return [str(row["action"]) for row in rows]
    finally:
        conn.close()


def _seed_pending_request(
    world: World, uid: str, *, key: str, owner: str = OWNER
) -> str:
    """铸一把未绑定的 agent 凭据并发起一次归属请求，返回 ``request_id``。"""
    token = _unbound_agent_token(world, uid, owner=owner)
    created = _request(world, token, agent_uid=uid, owner_uid=owner, key=key)
    assert created.status == 202, created.payload
    return str(created.payload["request_id"])


def test_owner_ownership_requests_lists_pending_by_default_sorted(world: World) -> None:
    """缺省只列 pending；排序 created_at DESC, request_id DESC；display_name 有值/缺失。"""
    owner_token = _human_token(world)
    first = _seed_pending_request(world, AGENT, key="idem-321-a")
    second = _seed_pending_request(world, OTHER_AGENT, key="idem-321-b")
    third = _seed_pending_request(world, THIRD_AGENT, key="idem-321-c")
    _set_request_times(first, created_at="2026-12-01 09:00:00")
    _set_request_times(second, created_at="2026-12-02 09:00:00")
    _set_request_times(third, created_at="2026-12-02 09:00:00")  # 同秒 ⇒ 按 id DESC
    _set_display_name(AGENT, "Scout")

    response = _owner_requests(world, owner_token)

    assert response.status == 200, response.payload
    assert response.payload["owner_uid"] == OWNER
    items = response.payload["requests"]
    expected = sorted([second, third], reverse=True) + [first]
    assert [item["request_id"] for item in items] == expected
    assert all(item["status"] == "pending" for item in items)
    names = {item["agent_uid"]: item["display_name"] for item in items}
    assert names == {AGENT: "Scout", OTHER_AGENT: "", THIRD_AGENT: ""}
    assert set(items[0]) == {
        "request_id",
        "agent_uid",
        "display_name",
        "target_owner_uid",
        "status",
        "revision",
        "created_at",
        "expires_at",
        "decided_at",
        "decided_by",
    }
    text = json.dumps(response.payload)
    assert "token_hash" not in text and "claim_token" not in text


def test_owner_ownership_requests_filters_by_derived_status(world: World) -> None:
    """pending / expired / decided / all 四档；过期读面派生且**不写库**。"""
    owner_token = _human_token(world)
    expired_id = _seed_pending_request(world, AGENT, key="idem-321-expired")
    live_id = _seed_pending_request(world, OTHER_AGENT, key="idem-321-live")
    rejected_id = _seed_pending_request(world, THIRD_AGENT, key="idem-321-rejected")
    confirmed_id = _seed_pending_request(world, FOURTH_AGENT, key="idem-321-confirmed")
    _set_request_times(expired_id, expires_at="2000-01-01 00:00:00")

    rejected = _call(
        world,
        "POST",
        f"/v1/agent-ownership/requests/{rejected_id}/reject",
        token=owner_token,
    )
    assert rejected.status == 200, rejected.payload
    confirmed = _call(
        world,
        "POST",
        f"/v1/agent-ownership/requests/{confirmed_id}/confirm",
        token=owner_token,
        body={},
    )
    assert confirmed.status == 200, confirmed.payload

    default = _owner_requests(world, owner_token)
    assert default.status == 200, default.payload
    assert [i["request_id"] for i in default.payload["requests"]] == [live_id]

    pending = _owner_requests(world, owner_token, query="?status=pending")
    assert pending.status == 200, pending.payload
    assert [i["request_id"] for i in pending.payload["requests"]] == [live_id]

    expired = _owner_requests(world, owner_token, query="?status=expired")
    assert expired.status == 200, expired.payload
    (expired_item,) = expired.payload["requests"]
    assert expired_item["request_id"] == expired_id
    assert expired_item["status"] == "expired"
    assert expired_item["decided_at"] == ""
    # 读面只派生、不改库：库里仍是 pending，也没有 expire 事件
    assert _stored_request(expired_id)["status"] == "pending"
    assert _event_actions(AGENT) == ["request"]

    decided = _owner_requests(world, owner_token, query="?status=decided")
    assert decided.status == 200, decided.payload
    assert {i["request_id"]: i["status"] for i in decided.payload["requests"]} == {
        rejected_id: "rejected",
        confirmed_id: "confirmed",
    }

    every = _owner_requests(world, owner_token, query="?status=all")
    assert every.status == 200, every.payload
    items = every.payload["requests"]
    assert {i["request_id"] for i in items} == {
        expired_id,
        live_id,
        rejected_id,
        confirmed_id,
    }
    keys = [(i["created_at"], i["request_id"]) for i in items]
    assert keys == sorted(keys, reverse=True)


def test_owner_ownership_requests_lists_only_requests_targeted_at_the_owner(
    world: World,
) -> None:
    """只列目标为路径 owner 的请求（别人的请求不出现）。"""
    owner_token = _human_token(world)
    other_owner_token = _human_token(world, OTHER_HUMAN)
    mine = _seed_pending_request(world, AGENT, key="idem-321-mine", owner=OWNER)
    theirs = _seed_pending_request(
        world, OTHER_AGENT, key="idem-321-theirs", owner=OTHER_HUMAN
    )

    mine_list = _owner_requests(world, owner_token)
    assert mine_list.status == 200, mine_list.payload
    assert [i["request_id"] for i in mine_list.payload["requests"]] == [mine]

    theirs_list = _owner_requests(world, other_owner_token, owner_uid=OTHER_HUMAN)
    assert theirs_list.status == 200, theirs_list.payload
    assert [i["request_id"] for i in theirs_list.payload["requests"]] == [theirs]


def test_owner_ownership_requests_empty_is_200_with_empty_list(world: World) -> None:
    owner_token = _human_token(world)

    response = _owner_requests(world, owner_token)

    assert response.status == 200, response.payload
    assert response.payload == {"owner_uid": OWNER, "requests": []}


def test_owner_ownership_requests_visibility_is_owner_only(world: World) -> None:
    """其它 owner ⇒ 403 owner_uid_mismatch；agent / app ⇒ 403 kind_not_human。"""
    _seed_pending_request(world, AGENT, key="idem-321-visible")
    other_token = _human_token(world, OTHER_HUMAN)
    agent_token = _agent_token(world, OTHER_AGENT)
    app_token = world.mint(APP, kind="app")

    mismatch = _owner_requests(world, other_token)
    assert mismatch.status == 403, mismatch.payload
    assert mismatch.payload["code"] == errors.CODE_FORBIDDEN
    assert mismatch.payload["details"]["reason"] == errors.REASON_OWNER_UID_MISMATCH

    as_agent = _owner_requests(world, agent_token)
    assert as_agent.status == 403, as_agent.payload
    assert as_agent.payload["code"] == errors.CODE_FORBIDDEN
    assert as_agent.payload["details"]["reason"] == "kind_not_human"

    as_app = _owner_requests(world, app_token)
    assert as_app.status == 403, as_app.payload
    assert as_app.payload["code"] == errors.CODE_FORBIDDEN
    assert as_app.payload["details"]["reason"] == "kind_not_human"


def test_owner_ownership_requests_rejects_bad_query(world: World) -> None:
    """未知参数 / 非法 status / 重复参数 / offset 一律 400。"""
    owner_token = _human_token(world)
    cases = [
        ("?status=bogus", errors.CODE_INVALID_ARGUMENT, "invalid_status"),
        ("?status=", errors.CODE_INVALID_ARGUMENT, "invalid_status"),
        ("?status=PENDING", errors.CODE_INVALID_ARGUMENT, "invalid_status"),
        ("?limit=5", errors.CODE_INVALID_ARGUMENT, "unknown_parameter"),
        ("?status=pending&status=all", errors.CODE_INVALID_ARGUMENT, "repeated_parameter"),
        ("?offset=0", errors.CODE_OFFSET_NOT_SUPPORTED, "offset"),
    ]
    for query, code, reason in cases:
        response = _owner_requests(world, owner_token, query=query)
        assert response.status == 400, (query, response.payload)
        assert response.payload["code"] == code, (query, response.payload)
        assert response.payload["details"]["reason"] == reason, (query, response.payload)


def test_requests_of_is_read_only_and_never_creates_the_ledger(tmp_path) -> None:
    """读函数不建库、不建表：账本缺失 ⇒ 空结果且文件仍然不存在。"""
    missing = tmp_path / "absent-identity.db"

    assert ownership.requests_of(OWNER, path=str(missing)) == []
    assert ownership.display_names_of([AGENT], path=str(missing)) == {}
    assert ownership.display_name_of(AGENT, path=str(missing)) == ""
    assert not missing.exists()


# ── 14. 默认授权开关（#395 · PUT ownership/default-authorization）───────────────
#
# 与 §10 同一个判据链（kind → body → 404 → not_owner → 天花板 → 领域层），但只动一行
# grant（``owner:delegate``）：打开 = 加、关闭 = 只删这一行，其余授权原样保留。

DELEGATE = ownership.OWNER_DELEGATE_SCOPE


def _put_default_authorization(
    world: World,
    token: str,
    *,
    agent_uid: str = AGENT,
    body: dict[str, Any] | None = None,
):
    return _call(
        world,
        "PUT",
        f"/v1/agents/{agent_uid}/ownership/default-authorization",
        token=token,
        body=body,
    )


def test_owner_enables_default_authorization_and_reads_it_back(world: World) -> None:
    """owner 打开开关 ⇒ 200 + 绑定投影里 ``default_authorization_enabled=True``，只加一行。"""
    _agent_token, owner_token, revision = _confirmed_binding(world)
    _shared_project(world, owner_role="owner")

    response = _put_default_authorization(world, owner_token, body={"enabled": True})

    assert response.status == 200, response.payload
    payload = response.payload
    assert payload["default_authorization_enabled"] is True
    assert payload["revision"] == revision + 1
    assert _grants_of(world) == {
        **{scope: "self" for scope in ownership.DEFAULT_SELF_GRANTS},
        DELEGATE: "owner",
    }
    # 读面（GET ownership）也露出同一个字段，不只是写回执里给
    read = _call(world, "GET", f"/v1/agents/{AGENT}/ownership", token=owner_token)
    assert read.status == 200, read.payload
    assert read.payload["default_authorization_enabled"] is True

    # 审计：一条 grant 事件，actor 是 owner，reason 说明这是默认授权开关
    events = _events_of(AGENT)
    assert events[-1]["action"] == "grant"
    assert events[-1]["actor_uid"] == OWNER
    assert "default_authorization=enabled" in events[-1]["reason"]


def test_disabling_default_authorization_keeps_every_other_grant(world: World) -> None:
    """关闭 = 只删 ``owner:delegate``：self 七项与已有 ``:owner`` 授权原样留着。"""
    _agent_token, owner_token, revision = _confirmed_binding(world)
    _shared_project(world, owner_role="owner")
    added = _put_grants(
        world,
        owner_token,
        body={
            "grants": sorted(ownership.DEFAULT_SELF_GRANTS) + ["issue:read:owner"],
            "expected_revision": revision,
        },
    )
    assert added.status == 200, added.payload
    enabled = _put_default_authorization(world, owner_token, body={"enabled": True})
    assert enabled.status == 200, enabled.payload

    response = _put_default_authorization(world, owner_token, body={"enabled": False})

    assert response.status == 200, response.payload
    assert response.payload["default_authorization_enabled"] is False
    assert _grants_of(world) == {
        **{scope: "self" for scope in ownership.DEFAULT_SELF_GRANTS},
        "issue:read:owner": "owner",
    }
    assert DELEGATE not in _grants_of(world)


def test_default_authorization_is_idempotent(world: World) -> None:
    """状态已经是目标值 ⇒ 200、``revision`` 不变、不写第二条事件。"""
    _agent_token, owner_token, revision = _confirmed_binding(world)
    _shared_project(world, owner_role="owner")
    first = _put_default_authorization(world, owner_token, body={"enabled": True})
    assert first.status == 200, first.payload
    events_before = len(_events_of(AGENT))

    again = _put_default_authorization(world, owner_token, body={"enabled": True})

    assert again.status == 200, again.payload
    assert again.payload["revision"] == first.payload["revision"] == revision + 1
    assert len(_events_of(AGENT)) == events_before
    # 关两次同样幂等（第二次关闭不再抬版本）
    off = _put_default_authorization(world, owner_token, body={"enabled": False})
    assert off.status == 200, off.payload
    off_again = _put_default_authorization(world, owner_token, body={"enabled": False})
    assert off_again.payload["revision"] == off.payload["revision"]


def test_default_authorization_requires_an_active_binding(world: World) -> None:
    owner_token = _human_token(world)

    response = _put_default_authorization(world, owner_token, body={"enabled": True})

    assert response.status == 404, response.payload
    assert response.payload["code"] == errors.CODE_AGENT_NOT_BOUND


def test_default_authorization_is_owner_only(world: World) -> None:
    """第三方人类 ⇒ 403 ``not_owner``（且开关状态一个字节没变）。"""
    _agent_token, _owner_token, _revision = _confirmed_binding(world)
    stranger = _human_token(world, OTHER_HUMAN)

    response = _put_default_authorization(world, stranger, body={"enabled": True})

    assert response.status == 403, response.payload
    assert response.payload["code"] == errors.CODE_NOT_OWNER
    assert DELEGATE not in _grants_of(world)


def test_default_authorization_rejects_agent_credentials(world: World) -> None:
    """智能体凭据（即使开着开关）也不能自己打开开关：403 ``kind_not_human``。"""
    agent_token, owner_token, _revision = _confirmed_binding(world)
    _shared_project(world, owner_role="owner")

    response = _put_default_authorization(world, agent_token, body={"enabled": True})

    assert response.status == 403, response.payload
    assert response.payload["code"] == errors.CODE_FORBIDDEN
    assert response.payload["details"]["reason"] == "kind_not_human"
    assert DELEGATE not in _grants_of(world)


def test_default_authorization_body_is_a_strict_whitelist(world: World) -> None:
    _agent_token, owner_token, _revision = _confirmed_binding(world)

    def reason_for(body: dict[str, Any]) -> str:
        response = _put_default_authorization(world, owner_token, body=body)
        assert response.status == 400, response.payload
        assert response.payload["code"] == errors.CODE_INVALID_ARGUMENT
        return response.payload["details"]["reason"]

    # 身份字段不许出现在 body 里（谁能开关只由凭据决定）
    assert reason_for({"enabled": True, "actor_uid": OWNER}) == "unknown_body_field"
    assert reason_for({"enabled": True, "owner_uid": OTHER_HUMAN}) == "unknown_body_field"
    # enabled 必填、必须是布尔（0 / 1 / "true" 一律拒：bool 不是「真值」）
    assert reason_for({}) == "enabled_required"
    assert reason_for({"enabled": 1}) == "enabled_not_bool"
    assert reason_for({"enabled": "true"}) == "enabled_not_bool"
    assert reason_for({"enabled": None}) == "enabled_not_bool"
    assert DELEGATE not in _grants_of(world)


def test_default_authorization_respects_the_owner_ceiling(world: World) -> None:
    """没有共享项目 ⇒ 405 一档的天花板照拦：403 ``grant_exceeds_owner`` + ``details.scope``。"""
    _agent_token, owner_token, _revision = _confirmed_binding(world)

    response = _put_default_authorization(world, owner_token, body={"enabled": True})

    assert response.status == 403, response.payload
    assert response.payload["code"] == errors.CODE_GRANT_EXCEEDS_OWNER
    assert response.payload["details"]["scope"] == DELEGATE
    assert DELEGATE not in _grants_of(world)


def test_default_authorization_bumps_revision_but_not_credential_epoch(world: World) -> None:
    """契约变更（0.9.1 · B1）：开关变 = 授权变 ⇒ 只抬 ``revision``，不抬凭据纪元。

    旧断言是「开关变后旧凭据下一次业务请求即 ``authz_stale``」。B1 起关掉开关只是
    回收 ``owner:delegate`` 这项授权（每请求实时读取）⇒ 旧 key 不被判过期；
    它原有的 self 授权照常可用，而被回收的 owner 维度能力立刻拒绝。
    """
    agent_token, owner_token, revision = _confirmed_binding(world)
    _shared_project(world, owner_role="owner")
    assert world.get("/v1/projects", token=agent_token).status == 200

    enabled = _put_default_authorization(world, owner_token, body={"enabled": True})
    assert enabled.status == 200, enabled.payload
    assert enabled.payload["revision"] == revision + 1
    # 凭据纪元不动：开关变更不是撤销 / 换绑
    with ownership.OwnershipStore() as store:
        binding = store.get_binding(AGENT)
    assert binding is not None
    assert binding.revision == revision + 1
    assert binding.credential_revision == revision

    response = world.get("/v1/projects", token=agent_token)
    assert response.status == 200, response.payload
