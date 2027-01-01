"""0.9.1 · #593 · M3 · owner key 端点：铸造（``POST .../keys``）与重置（``.../keys/rotate``）。

契约：``docs/contracts/api-v1.yaml`` · 设计：``docs/design/agent-ownership.md``（ADR-A112 随 M4）。

覆盖（设计 §8.3）：

1. ``POST /v1/agents/{agentUid}/keys``：owner 201、``expires_at_ms == null``、返回的 key
   可用于 ``/v1/*``；库里只有 hash（明文不落库 / 不写日志 / 不进事件）；第二把 key 是
   **追加**（旧 key 仍可用）；``Cache-Control: no-store``。
2. 非 human 本人（agent / app / 人类带 ``agent:<uid>``）⇒ 403 ``kind_not_human``；
   无凭据 ⇒ 401；非 owner ⇒ 403 ``not_owner``；无 active 绑定 ⇒ 404 ``agent_not_bound``；
   disabled agent ⇒ 403 ``account_disabled``；body 形状（label / ttl_seconds / owner_uid）
   ⇒ 400。
3. 竞态：owner 检查之后被撤销 / 换绑 ⇒ ``mint_key`` 拒绝（404 / 403），不签出别人的 key。
4. ``POST .../keys/rotate``：**不传旧 key**；先铸两把 + 可选 bootstrap 再 rotate ⇒ 旧 key
   全部失效（含 bootstrap 不能 exchange）、新 key 可用；uid / owner / grants / ``revision``
   不变、``credential_revision += 1``；无 active key 时也成功；连续 rotate 只有最后一
   把有效；flow 失败后旧 key 不可用且重试可恢复；disabled / 非 owner / 无绑定同上一套码；
   body 带 ``key`` / ``token`` / ``old_key`` ⇒ 400 ``unknown_body_field``。
5. 契约账本：两个操作在 contract / served / routed / implemented，总数 203；路由不被遮蔽。
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
from typing import Any

import pytest
import yaml
from _api_world import World

from shepherd import identity_ownership as ownership
from shepherd import identity_provisioning
from shepherd.api import app as app_module
from shepherd.api import errors
from shepherd.flow import credentials
from shepherd.identity_store import IdentityStore

OWNER = "MASTER0000000001"
OTHER = "MASTER0000000002"
AGENT = "AGENTA0000000001"
APP = "APPAAA0000000001"
KEYS = f"/v1/agents/{AGENT}/keys"
ROTATE = f"{KEYS}/rotate"
OPERATIONS = ("POST /v1/agents/{agentUid}/keys", "POST /v1/agents/{agentUid}/keys/rotate")
ACTING_AS = "X-Shepherd-Acting-As"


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


def _owner_token(world: World) -> str:
    """建一个 active human owner（账本 + 账号 + 凭据）并返回它的 bearer 凭据。"""
    with IdentityStore() as ledger:
        ledger.create_identity("human", uid=OWNER, display_name="所有者")
    world.add_account(OWNER, kind="human")
    return world.mint(OWNER, kind="human", label="owner-key")


def _ready_world(world: World) -> str:
    """owner + 已绑定 agent（active 绑定、默认 self 七项）→ 返回 owner 凭据。"""
    token = _owner_token(world)
    world.bind_agent(AGENT, OWNER)
    world.add_account(AGENT, kind="agent")
    return token


def _key_rows(world: World, uid: str = AGENT) -> list[dict[str, Any]]:
    rows = world._conn.execute(
        "SELECT key_hash, label, owner_uid, aud, status, expires_at_ms, revoked_at_ms,"
        " authz_revision FROM agent_keys WHERE uid = ? ORDER BY created_at_ms, key_hash",
        (uid,),
    ).fetchall()
    return [dict(row) for row in rows]


def _sqlite_text(path: str) -> str:
    """把整个 sqlite 库的每一行拼成一段文本（查「明文有没有落库 / 进审计」）。"""
    if not path or not os.path.exists(path):
        return ""
    conn = sqlite3.connect(path)
    try:
        tables = [
            row[0]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        ]
        chunks: list[str] = []
        for table in tables:
            try:
                rows = conn.execute(f"SELECT * FROM {table}").fetchall()
            except sqlite3.Error:
                continue
            for row in rows:
                chunks.append(" ".join(str(value) for value in row))
        return "\n".join(chunks)
    finally:
        conn.close()


def _assert_agent_key_usable(world: World, key: str, uid: str = AGENT) -> None:
    """返回的 key 必须真的能过 ``/v1/*`` 认证（不是只形状对）。"""
    response = _call(world, "GET", f"/v1/identities/{uid}", token=key)
    assert response.status == 200, response.payload
    assert response.payload["uid"] == uid


def _assert_key_rejected(world: World, key: str, uid: str = AGENT) -> None:
    """旧 key 下一次业务请求必须被拒（401 key_revoked 或 403 authz_stale，都 fail closed）。"""
    response = _call(world, "GET", f"/v1/identities/{uid}", token=key)
    assert response.status in {401, 403}, response.payload
    assert response.payload["code"] in {
        errors.CODE_UNAUTHORIZED,
        errors.CODE_FORBIDDEN,
        errors.CODE_AUTHZ_STALE,
        errors.CODE_AGENT_NOT_BOUND,
    }, response.payload
    reason = str((response.payload.get("details") or {}).get("reason", ""))
    if response.payload["code"] == errors.CODE_AUTHZ_STALE:
        return  # 纪元过期：details.reason 形状由 authz 层决定，code 已足够
    assert reason in {
        "key_revoked",
        "authz_stale",
        "token_expired",
        "agent_not_bound",
        "binding_revoked",
    }, response.payload


# ── 1. 铸造：成功路径 ──────────────────────────────────────────────────────


def test_owner_mints_long_lived_key_201_and_only_hash_is_stored(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    token = _ready_world(world)
    caplog.set_level(logging.DEBUG)

    response = _call(world, "POST", KEYS, token=token, body={"label": "  workbench  "})

    assert response.status == 201, response.payload
    payload = dict(response.payload or {})
    assert set(payload) == {"key", "expires_at_ms"}
    assert payload["expires_at_ms"] is None, "长期 kernel key：不过期 ⇒ expires_at_ms 为 null"
    assert response.headers["Cache-Control"] == "no-store"
    key = payload["key"]
    assert key.startswith(credentials.API_KEY_PREFIX)
    assert key != token

    # 返回的 key 真的可用（过 /v1/* 认证 + 归属六级 gate）
    _assert_agent_key_usable(world, key)

    rows = _key_rows(world)
    assert len(rows) == 1
    row = rows[0]
    assert row["key_hash"] == credentials.hash_api_key(key), "库里只落 hash（真源 hash_api_key）"
    assert row["label"] == "workbench", "label 先 trim 再落库"
    assert row["owner_uid"] == OWNER
    assert row["aud"] == "shepherd-kernel-api-test", "aud 由服务端按配置受众给"
    assert row["status"] == "active"
    assert row["expires_at_ms"] is None
    assert row["revoked_at_ms"] is None
    assert row["authz_revision"] == 1, "签发时记下当前凭据纪元"

    # 明文不落库 / 不进事件 / 不进审计 / 不进日志
    assert key not in _sqlite_text(world.db_path), "明文不得写进 flow.db 任何一行"
    assert key not in _sqlite_text(world.audit_path), "明文不得进审计账"
    assert key not in caplog.text, "明文不得写日志"
    with ownership.OwnershipStore() as store:
        events = store.list_events(AGENT)
        grants = store.list_grants(AGENT)
    assert events == [], "key 层面的操作不写归属事件"
    assert {(g.scope, g.acting_as) for g in grants} == {
        (scope, "self") for scope in ownership.DEFAULT_SELF_GRANTS
    }


def test_mint_without_body_uses_empty_label(world: World) -> None:
    token = _ready_world(world)

    response = _call(world, "POST", KEYS, token=token)

    assert response.status == 201, response.payload
    assert _key_rows(world)[0]["label"] == ""


def test_label_length_boundary(world: World) -> None:
    token = _ready_world(world)

    too_long = _call(world, "POST", KEYS, token=token, body={"label": "x" * 129})
    assert too_long.status == 400, too_long.payload
    assert too_long.payload["details"]["reason"] == "label_too_long"
    assert too_long.payload["details"]["field"] == "label"
    assert _key_rows(world) == [], "被拒请求零写入"

    ok = _call(world, "POST", KEYS, token=token, body={"label": "y" * 128})
    assert ok.status == 201, ok.payload
    assert len(_key_rows(world)[0]["label"]) == 128


def test_second_mint_is_additive_and_old_key_keeps_working(world: World) -> None:
    """追加语义：多次铸造各得一把，旧的**不会**被撤销（想全作废走 rotate）。"""
    token = _ready_world(world)

    first = _call(world, "POST", KEYS, token=token, body={"label": "laptop"})
    second = _call(world, "POST", KEYS, token=token, body={"label": "server"})

    assert first.status == 201 and second.status == 201
    old_key, new_key = first.payload["key"], second.payload["key"]
    assert old_key != new_key
    _assert_agent_key_usable(world, old_key)
    _assert_agent_key_usable(world, new_key)
    rows = _key_rows(world)
    assert len(rows) == 2
    assert {row["status"] for row in rows} == {"active"}
    assert {row["label"] for row in rows} == {"laptop", "server"}


# ── 2. 判据顺序：身份资格 / 归属 / 目标主体 ────────────────────────────────


def test_non_human_callers_are_403_kind_not_human(world: World) -> None:
    owner = _ready_world(world)
    world.add_account(APP, kind="app")
    app_token = world.mint(APP, kind="app", label="app-key")
    agent_token = world.mint(AGENT, kind="agent", label="agent-key", binding_owner=OWNER)
    before = _key_rows(world)

    cases = (
        (agent_token, None),
        (app_token, None),
        (owner, {ACTING_AS: f"agent:{AGENT}"}),
    )
    for target in (KEYS, ROTATE):
        for bearer, headers in cases:
            response = _call(world, "POST", target, token=bearer, body={}, headers=headers)
            assert response.status == 403, (target, response.payload)
            assert response.payload["code"] == errors.CODE_FORBIDDEN
            assert response.payload["details"]["reason"] == "kind_not_human"

        missing = _call(world, "POST", target, body={})
        assert missing.status == 401, missing.payload
        assert missing.payload["code"] == errors.CODE_UNAUTHORIZED

    assert _key_rows(world) == before, "被拒请求不得留下任何新 key"


def test_non_owner_human_is_403_not_owner(world: World) -> None:
    _ready_world(world)
    other = _owner_token_with(world, OTHER)

    for target in (KEYS, ROTATE):
        response = _call(world, "POST", target, token=other, body={})
        assert response.status == 403, response.payload
        assert response.payload["code"] == errors.CODE_NOT_OWNER
        assert response.payload["details"]["reason"] == "not_owner"

    assert _key_rows(world) == []


def _owner_token_with(world: World, uid: str) -> str:
    with IdentityStore() as ledger:
        ledger.create_identity("human", uid=uid, display_name="别人")
    world.add_account(uid, kind="human")
    return world.mint(uid, kind="human", label=f"key-{uid}")


def test_missing_or_revoked_binding_is_404_agent_not_bound(world: World) -> None:
    token = _ready_world(world)
    with ownership.OwnershipStore() as store:
        store.revoke(AGENT, OWNER, "human", reason="test")

    for target in (KEYS, ROTATE):
        revoked = _call(world, "POST", target, token=token, body={})
        assert revoked.status == 404, revoked.payload
        assert revoked.payload["code"] == errors.CODE_AGENT_NOT_BOUND

    # 账本里压根没有这条绑定 / 形状不合格的路径参数 ⇒ 同一个 404（不区分，避免探测）
    for path in ("/v1/agents/ANOTHER000000001/keys", "/v1/agents/not-a-uid/keys"):
        missing = _call(world, "POST", path, token=token, body={})
        assert missing.status == 404, missing.payload
        assert missing.payload["code"] == errors.CODE_AGENT_NOT_BOUND

    assert _key_rows(world) == []


def test_disabled_agent_is_403_account_disabled(world: World) -> None:
    token = _ready_world(world)
    with IdentityStore() as ledger:
        assert ledger.set_status(AGENT, "disabled") is True

    for target in (KEYS, ROTATE):
        response = _call(world, "POST", target, token=token, body={})
        assert response.status == 403, response.payload
        assert response.payload["code"] == errors.CODE_ACCOUNT_DISABLED

    assert _key_rows(world) == []


def test_non_agent_target_is_404_agent_not_bound(world: World) -> None:
    """绑定在、owner 是本人，但目标主体不是 agent ⇒ 404 ``agent_not_bound``。"""
    token = _ready_world(world)
    world.bind_agent(OTHER, OWNER)  # 用人类 uid 造一条绑定 + 账本行（kind=agent 是夹具默认值）
    with IdentityStore() as ledger:
        conn = ledger.connection
        conn.execute("UPDATE identities SET kind = 'human' WHERE uid = ?", (OTHER,))
        conn.commit()

    response = _call(world, "POST", f"/v1/agents/{OTHER}/keys", token=token, body={})

    assert response.status == 404, response.payload
    assert response.payload["code"] == errors.CODE_AGENT_NOT_BOUND


# ── 3. 请求体形状（严格白名单）──────────────────────────────────────────────


@pytest.mark.parametrize(
    ("body", "reason", "field"),
    [
        ({"label": 123}, "label_not_string", "label"),
        ({"label": None}, "label_not_string", "label"),
        ({"label": ["x"]}, "label_not_string", "label"),
        ({"label": True}, "label_not_string", "label"),
    ],
)
def test_label_type_errors_are_400(
    world: World, body: dict[str, Any], reason: str, field: str
) -> None:
    token = _ready_world(world)
    for target in (KEYS, ROTATE):
        response = _call(world, "POST", target, token=token, body=body)
        assert response.status == 400, response.payload
        assert response.payload["code"] == errors.CODE_INVALID_ARGUMENT
        assert response.payload["details"]["reason"] == reason
        assert response.payload["details"]["field"] == field
    assert _key_rows(world) == []


@pytest.mark.parametrize(
    "extra",
    [
        {"ttl_seconds": 3600},
        {"ttl_seconds": None},
        {"owner_uid": OWNER},
        {"aud": "shepherd-kernel-api"},
        {"expires_at_ms": 0},
        {"key": "shepk_whatever"},
        {"token": "shepk_whatever"},
        {"old_key": "shepk_whatever"},
    ],
)
def test_unknown_body_fields_are_400_and_write_nothing(
    world: World, extra: dict[str, Any]
) -> None:
    token = _ready_world(world)
    for target in (KEYS, ROTATE):
        response = _call(world, "POST", target, token=token, body={"label": "x", **extra})
        assert response.status == 400, response.payload
        assert response.payload["code"] == errors.CODE_INVALID_ARGUMENT
        assert response.payload["details"]["reason"] == "unknown_body_field"
        assert response.payload["details"]["field"] == next(iter(extra))
    assert _key_rows(world) == []


# ── 4. 竞态：owner 检查之后被撤销 / 换绑 ─────────────────────────────────────


def test_rebind_after_owner_check_is_rejected_and_mints_nothing(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """owner 检查通过后被换绑 ⇒ ``mint_key`` 拒绝（403 ``not_owner``），不签出别人的 key。"""
    token = _ready_world(world)
    real = app_module.ApiApp._require_key_owner_agent

    def _rebind_after_check(self, agent_uid: str, who: Any) -> str:
        uid = real(self, agent_uid, who)
        world.bind_agent(AGENT, OTHER, revision=2)
        return uid

    monkeypatch.setattr(app_module.ApiApp, "_require_key_owner_agent", _rebind_after_check)

    response = _call(world, "POST", KEYS, token=token, body={})

    assert response.status == 403, response.payload
    assert response.payload["code"] == errors.CODE_NOT_OWNER
    assert _key_rows(world) == [], "不得签出属于别人的 key"


def test_revoke_after_owner_check_is_rejected_and_mints_nothing(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    token = _ready_world(world)
    real = app_module.ApiApp._require_key_owner_agent

    def _revoke_after_check(self, agent_uid: str, who: Any) -> str:
        uid = real(self, agent_uid, who)
        with ownership.OwnershipStore() as store:
            store.revoke(AGENT, OWNER, "human", reason="race")
        return uid

    monkeypatch.setattr(app_module.ApiApp, "_require_key_owner_agent", _revoke_after_check)

    response = _call(world, "POST", KEYS, token=token, body={})

    assert response.status == 404, response.payload
    assert response.payload["code"] == errors.CODE_AGENT_NOT_BOUND
    assert _key_rows(world) == []


def test_service_flow_db_unavailable_is_500(tmp_path) -> None:
    """服务层：flow.db 不存在 ⇒ ``FlowDbUnavailable``；HTTP 层映射 500 ``flow_db_unavailable``。"""
    with pytest.raises(identity_provisioning.FlowDbUnavailable):
        identity_provisioning.mint_agent_key(
            AGENT,
            owner_uid=OWNER,
            label="",
            flow_db_path=str(tmp_path / "missing.db"),
        )


def test_handler_maps_flow_db_unavailable_to_500(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    token = _ready_world(world)

    def _boom(*args: Any, **kwargs: Any) -> str:
        raise identity_provisioning.FlowDbUnavailable("flow.db missing")

    monkeypatch.setattr(identity_provisioning, "mint_agent_key", _boom)

    response = _call(world, "POST", KEYS, token=token, body={})

    assert response.status == 500, response.payload
    assert response.payload["code"] == errors.CODE_INTERNAL_ERROR
    assert response.payload["details"]["reason"] == "flow_db_unavailable"


# ── 5. rotate：owner 重置（lost-key reset）──────────────────────────────────


def test_rotate_without_old_key_revokes_every_active_key_and_mints_a_new_one(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    token = _ready_world(world)
    caplog.set_level(logging.DEBUG)

    first = _call(world, "POST", KEYS, token=token, body={"label": "laptop"})
    second = _call(world, "POST", KEYS, token=token, body={"label": "server"})
    assert first.status == 201 and second.status == 201
    old_keys = [first.payload["key"], second.payload["key"]]

    # 可选 bootstrap 凭据（enrollment）也必须被作废（不能再去 exchange）
    conn = credentials.connect_for_write(world.db_path)
    assert conn is not None
    try:
        bootstrap, _expires = credentials.mint_enrollment_key(conn, AGENT)
        conn.commit()
    finally:
        conn.close()

    with ownership.OwnershipStore() as store:
        before_binding = store.get_binding(AGENT)
        before_grants = store.list_grants(AGENT)
        before_events = store.list_events(AGENT)
    assert before_binding is not None
    assert before_binding.revision == 1 and before_binding.credential_revision == 1

    # 不传旧 key：请求体空
    rotated = _call(world, "POST", ROTATE, token=token, body={"label": "after-reset"})

    assert rotated.status == 200, rotated.payload
    assert rotated.headers["Cache-Control"] == "no-store"
    new_key = rotated.payload["key"]
    assert rotated.payload["expires_at_ms"] is None
    assert new_key not in old_keys

    # 旧 key 全部失效（含 bootstrap）；新 key 可用
    for old in old_keys:
        _assert_key_rejected(world, old)
    _assert_key_rejected(world, bootstrap)
    _assert_agent_key_usable(world, new_key)

    # bootstrap 不能再 exchange 成业务票
    exchanged = _call(
        world,
        "POST",
        "/v1/auth/agent-exchange",
        token=bootstrap,
        body={"ttl_seconds": 900},
    )
    assert exchanged.status in {401, 403}, exchanged.payload

    # uid / owner / grants / revision 不变；credential_revision += 1；不写归属事件
    with ownership.OwnershipStore() as store:
        after_binding = store.get_binding(AGENT)
        after_grants = store.list_grants(AGENT)
        after_events = store.list_events(AGENT)
    assert after_binding is not None
    assert after_binding.agent_uid == AGENT
    assert after_binding.owner_uid == OWNER
    assert after_binding.status == "active"
    assert after_binding.revision == 1, "owner 手动重置不是归属变更：revision 不变"
    assert after_binding.credential_revision == 2, "凭据纪元 +1"
    assert after_grants == before_grants, "授权集合原样保留"
    assert after_events == before_events, "key 操作不写归属事件"

    # 库里：旧行置 revoked（不删行留审计），新行 active；明文不落库 / 不写日志
    rows = _key_rows(world)
    assert len(rows) == 4, "两把长期 + 一把 bootstrap + 一把新 key"
    active = [row for row in rows if row["status"] == "active"]
    assert len(active) == 1
    assert active[0]["label"] == "after-reset"
    assert active[0]["key_hash"] == credentials.hash_api_key(new_key)
    assert active[0]["authz_revision"] == 2, "新 key 记的是新纪元"
    revoked = [row for row in rows if row["status"] == "revoked"]
    assert len(revoked) == 3
    assert all(row["revoked_at_ms"] is not None for row in revoked)
    assert new_key not in _sqlite_text(world.db_path)
    assert new_key not in _sqlite_text(world.audit_path)
    assert new_key not in caplog.text


def test_rotate_with_no_active_keys_still_succeeds(world: World) -> None:
    """一把 active key 都没有（丢了 / 全被撤）也必须能重置 —— 否则 owner 被锁死。"""
    token = _ready_world(world)
    assert _key_rows(world) == []

    response = _call(world, "POST", ROTATE, token=token)

    assert response.status == 200, response.payload
    _assert_agent_key_usable(world, response.payload["key"])
    with ownership.OwnershipStore() as store:
        binding = store.get_binding(AGENT)
    assert binding is not None and binding.credential_revision == 2


def test_consecutive_rotates_leave_only_the_last_key_valid(world: World) -> None:
    token = _ready_world(world)

    first = _call(world, "POST", ROTATE, token=token)
    second = _call(world, "POST", ROTATE, token=token)

    assert first.status == 200 and second.status == 200
    _assert_key_rejected(world, first.payload["key"])
    _assert_agent_key_usable(world, second.payload["key"])
    with ownership.OwnershipStore() as store:
        binding = store.get_binding(AGENT)
    assert binding is not None and binding.credential_revision == 3, "每次 rotate 抬一版纪元"


def test_rotate_recovers_after_flow_failure(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """flow 写失败：旧 key 已经不可用（纪元先抬了）；重试即可恢复，不会留下可用的旧 key。"""
    token = _ready_world(world)
    minted = _call(world, "POST", KEYS, token=token, body={"label": "laptop"})
    assert minted.status == 201
    old_key = minted.payload["key"]

    real_mint = credentials.mint_key

    def _boom(*args: Any, **kwargs: Any) -> str:
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(credentials, "mint_key", _boom)

    failed = _call(world, "POST", ROTATE, token=token)

    assert failed.status == 500, failed.payload
    _assert_key_rejected(world, old_key)
    rows = _key_rows(world)
    assert len(rows) == 1 and rows[0]["status"] == "active", "flow 事务回滚：旧 key 行恢复"
    assert rows[0]["key_hash"] == credentials.hash_api_key(old_key)
    with ownership.OwnershipStore() as store:
        after_fail = store.get_binding(AGENT)
    assert after_fail is not None and after_fail.credential_revision == 2, (
        "纪元已提交（旧 key 仍不可用）"
    )

    monkeypatch.setattr(credentials, "mint_key", real_mint)

    retried = _call(world, "POST", ROTATE, token=token)

    assert retried.status == 200, retried.payload
    _assert_key_rejected(world, old_key)
    _assert_agent_key_usable(world, retried.payload["key"])
    with ownership.OwnershipStore() as store:
        after_retry = store.get_binding(AGENT)
    assert after_retry is not None and after_retry.credential_revision == 3


def test_rotate_rejects_disabled_agent_and_old_key_material(world: World) -> None:
    token = _ready_world(world)
    minted = _call(world, "POST", KEYS, token=token, body={"label": "laptop"})
    old_key = minted.payload["key"]

    carried = _call(world, "POST", ROTATE, token=token, body={"old_key": old_key})
    assert carried.status == 400, carried.payload
    assert carried.payload["details"]["reason"] == "unknown_body_field"
    assert carried.payload["details"]["field"] == "old_key"
    _assert_agent_key_usable(world, old_key)

    with IdentityStore() as ledger:
        assert ledger.set_status(AGENT, "disabled") is True
    disabled = _call(world, "POST", ROTATE, token=token)
    assert disabled.status == 403, disabled.payload
    assert disabled.payload["code"] == errors.CODE_ACCOUNT_DISABLED


# ── 6. 契约账本与路由不被遮蔽 ───────────────────────────────────────────────


def test_contract_ledger_records_agent_key_operations() -> None:
    operations = app_module.contract_operations()
    for operation in OPERATIONS:
        assert operation in operations
        assert operation in app_module.served_operations()
        assert operation in app_module.routed_operations()
        assert operation in app_module.implemented_write_operations()
        assert operation not in app_module.pending_operations()
    assert len(operations) == 203

    document = yaml.safe_load(app_module.contract_path().read_text(encoding="utf-8"))
    paths = document["paths"]
    schemas = document["components"]["schemas"]

    mint_spec = paths["/v1/agents/{agentUid}/keys"]["post"]
    rotate_spec = paths["/v1/agents/{agentUid}/keys/rotate"]["post"]
    for spec, ok in ((mint_spec, "201"), (rotate_spec, "200")):
        assert spec["tags"] == ["ownership"]
        ref = spec["requestBody"]["content"]["application/json"]["schema"]["$ref"]
        assert ref.endswith("/CreateAgentKeyRequest")
        assert spec["requestBody"]["required"] is False
        ok_ref = spec["responses"][ok]["content"]["application/json"]["schema"]["$ref"]
        assert ok_ref.endswith("/AgentKeySecret")
        for status in ("400", "401", "403", "404", "500"):
            assert status in spec["responses"]
    assert "409" in rotate_spec["responses"]

    request_schema = schemas["CreateAgentKeyRequest"]
    assert request_schema["additionalProperties"] is False
    assert set(request_schema["properties"]) == {"label"}
    assert "required" not in request_schema, "请求体整体可省略"

    secret = schemas["AgentKeySecret"]
    assert secret["additionalProperties"] is False
    assert set(secret["required"]) == {"key", "expires_at_ms"}
    assert secret["properties"]["expires_at_ms"]["type"] == ["integer", "null"]


def test_key_routes_are_not_shadowed(world: World) -> None:
    """``/keys`` 与 ``/keys/rotate`` 互不遮蔽，也不被 ownership 读路由吞掉。"""
    token = _ready_world(world)

    minted = _call(world, "POST", KEYS, token=token, body={"label": "a"})
    assert minted.status == 201, minted.payload
    rotated = _call(world, "POST", ROTATE, token=token, body={"label": "b"})
    assert rotated.status == 200, rotated.payload

    # 同路径的其它方法仍是 405（路由在表里，只是方法不对）
    wrong = _call(world, "GET", KEYS, token=token)
    assert wrong.status == 405, wrong.payload

    # 归属读面照旧（不被 key 路由遮蔽）
    binding = _call(world, "GET", f"/v1/agents/{AGENT}/ownership", token=token)
    assert binding.status == 200, binding.payload
    assert binding.payload["revision"] == 1
