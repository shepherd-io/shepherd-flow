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
OWNER = "MASTER0000000001"
OTHER_HUMAN = "RANGER0000000001"
DORMANT_HUMAN = "DORMNT0000000001"
GHOST = "GHSTYA0000000001"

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
                f"DELETE FROM {table} WHERE agent_uid IN (?, ?)", (AGENT, OTHER_AGENT)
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
        "target_owner_uid",
        "status",
        "revision",
        "created_at",
        "expires_at",
        "decided_at",
        "decided_by",
    }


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
    """契约 conformance：P2a 五条 + P2b 两条全部在 ``api-v1.yaml``，且没有未声明的路由。"""
    declared = app_module.contract_operations()
    for group in (OPERATIONS, OPERATIONS_P2B):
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
