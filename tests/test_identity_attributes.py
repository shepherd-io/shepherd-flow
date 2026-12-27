"""0.7.1 · #442 M6 · identity 全局属性（读 / 写 / 可见性 / source / 事件）。

真源：``docs/design/custom-fields.md`` §9（§9.2 可见性矩阵 / §9.3 写权与 ``source``
推导 / §9.4 覆盖 · 清除 · 冲突 / §9.5 API / §9.6 事件 / §9.8 验收清单）。
"""

from __future__ import annotations

import json
import sqlite3
from itertools import count
from typing import Any

import pytest
from _api_world import World

from shepherd.flow import identity_attributes as ia
from shepherd.identity_store import IdentityStore, get_identity_db_path

AGENT = "AGENTA0000000001"
AGENT2 = "AGENTB0000000001"
OWNER = "MASTER0000000001"
OWNER2 = "MASTER0000000002"
OTHER = "RANGER0000000001"
HUMAN = "PERSNA0000000001"
APP = "APPAAA0000000001"
APP2 = "APPBBB0000000001"
UNKNOWN = "GHSTYA0000000001"
PRJ = "prj-ia"
PRJ2 = "prj-ia2"

_SEQ = count(1)


@pytest.fixture(autouse=True)
def identity_db(tmp_path, monkeypatch):
    """每个用例一个独立身份账本（绝不落进真实 ``~/.shepherd``）。"""
    path = tmp_path / "identity" / "identity.db"
    path.parent.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(path))
    with IdentityStore(str(path)):
        pass
    return str(path)


@pytest.fixture
def world(tmp_path):
    w = World(tmp_path / "world")
    try:
        yield w
    finally:
        w.close()


# ── helpers ───────────────────────────────────────────────────────────


def _call(
    world: World,
    method: str,
    target: str,
    *,
    token: str | None = None,
    body: dict[str, Any] | None = None,
    rev: int | None = None,
    key: str | None = None,
    headers: dict[str, str] | None = None,
):
    merged: dict[str, str] = {}
    if token is not None:
        merged["Authorization"] = f"Bearer {token}"
    if rev is not None:
        merged["If-Match"] = f'"rev={rev}"'
    if key is not None:
        merged["Idempotency-Key"] = key
    merged.update(headers or {})
    payload = b"" if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
    if payload:
        merged["Content-Type"] = "application/json"
    return world.app.handle(method, target, merged, payload)


def _raw(world: World, sql: str, params: tuple[Any, ...] = ()) -> list[sqlite3.Row]:
    conn = sqlite3.connect(world.db_path)
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute(sql, params).fetchall()
    finally:
        conn.close()


def _ensure_identity(uid: str, kind: str) -> None:
    with IdentityStore() as store:
        if store.get_identity(uid) is None:
            store.create_identity(kind, uid=uid)
        elif str(store.get_identity(uid).kind).lower() != kind:
            conn = sqlite3.connect(get_identity_db_path())
            try:
                conn.execute("UPDATE identities SET kind = ? WHERE uid = ?", (kind, uid))
                conn.commit()
            finally:
                conn.close()


def _set_scopes(uid: str, scopes: tuple[str, ...]) -> None:
    with IdentityStore() as store:
        if store.get_identity(uid) is None:
            store.upsert_app(uid, scopes=scopes)
        else:
            conn = sqlite3.connect(get_identity_db_path())
            try:
                row = conn.execute(
                    "SELECT 1 FROM app_profiles WHERE uid = ?", (uid,)
                ).fetchone()
                if row is None:
                    conn.execute(
                        "INSERT INTO app_profiles(uid, owner_uid, scopes, builtin,"
                        " created_at, updated_at) VALUES (?, '', ?, 1, '2026-01-01', '2026-01-01')",
                        (uid, ",".join(scopes)),
                    )
                else:
                    conn.execute(
                        "UPDATE app_profiles SET scopes = ? WHERE uid = ?",
                        (",".join(scopes), uid),
                    )
                conn.commit()
            finally:
                conn.close()


def _seed(world: World) -> dict[str, str]:
    """项目 + 人类（owner / reporter / outsider）+ 两个 app + 两个 agent 身份。"""
    world.add_project(PRJ, name="身份属性项目", project_key="IA")
    world.add_project(PRJ2, name="另一个项目", project_key="IA2")
    tokens = {
        "owner": world.mint(OWNER, kind="human", label="ia-owner"),
        "other": world.mint(OTHER, kind="human", label="ia-other"),
        "human": world.mint(HUMAN, kind="human", label="ia-human"),
        "agent": world.mint(AGENT, kind="agent", binding_owner=OWNER, label="ia-agent"),
        "agent_owner_other": world.mint(
            AGENT2, kind="agent", binding_owner=OWNER2, label="ia-agent2"
        ),
        "app": world.mint(APP, kind="app", label="ia-app"),
        "app2": world.mint(APP2, kind="app", label="ia-app2"),
    }
    world.add_member(OWNER, "owner", project_id=PRJ)
    world.add_member(OTHER, "reporter", project_id=PRJ)
    _ensure_identity(OWNER, "human")
    _ensure_identity(OWNER2, "human")
    _ensure_identity(OTHER, "human")
    _ensure_identity(HUMAN, "human")
    _ensure_identity(AGENT, "agent")
    _ensure_identity(AGENT2, "agent")
    _ensure_identity(APP, "app")
    _ensure_identity(APP2, "app")
    return tokens


def _create_field(
    world: World,
    tokens: dict[str, str],
    *,
    key: str,
    visibility: str = "project",
    value_type: str = "string",
    applies_to: str = "identity",
    required_at: str = "none",
    enum_options: list[dict[str, Any]] | None = None,
    token: str | None = None,
):
    body: dict[str, Any] = {
        "key": key,
        "label": f"label-{key}",
        "value_type": value_type,
        "applies_to": applies_to,
        "required_at": required_at,
        "visibility": visibility,
        "reason": "test field",
    }
    if enum_options is not None:
        body["enum_options"] = enum_options
    return _call(
        world,
        "POST",
        "/v1/custom-fields",
        token=token or tokens["owner"],
        body=body,
        rev=0,
        key=f"ia-create-{next(_SEQ)}",
    )


def _field(world: World, tokens: dict[str, str], **kwargs: Any) -> dict[str, Any]:
    response = _create_field(world, tokens, **kwargs)
    assert response.status == 201, response.payload
    return response.payload["field"]


def _get_attrs(world: World, uid: str, token: str | None, query: str = ""):
    return world.get(f"/v1/identities/{uid}/attributes{query}", token=token)


def _put(
    world: World,
    uid: str,
    token: str | None,
    attributes: Any,
    *,
    expected_revisions: Any = None,
    override: Any = None,
    reason: Any = None,
    key: str | None = None,
):
    body: dict[str, Any] = {"attributes": attributes}
    if expected_revisions is not None:
        body["expected_revisions"] = expected_revisions
    if override is not None:
        body["override"] = override
    if reason is not None:
        body["reason"] = reason
    return _call(
        world,
        "PUT",
        f"/v1/identities/{uid}/attributes",
        token=token,
        body=body,
        key=key if key is not None else f"ia-put-{next(_SEQ)}",
    )


def _events(world: World) -> list[sqlite3.Row]:
    return _raw(
        world,
        "SELECT action, resource_type, resource_id, actor_uid, project_id, payload_json"
        " FROM domain_events WHERE action = ? ORDER BY id",
        ("identity.attribute_changed",),
    )


def _payloads(world: World) -> list[dict[str, Any]]:
    return [json.loads(row["payload_json"] or "{}") for row in _events(world)]


# ── 1. 定义与边界 ─────────────────────────────────────────────────────


def test_identity_field_public_visibility_allowed_and_required_at_must_be_none(world):
    tokens = _seed(world)
    ok = _create_field(world, tokens, key="pub_name", visibility="public")
    assert ok.status == 201, ok.payload
    assert ok.payload["field"]["applies_to"] == "identity"
    assert ok.payload["field"]["visibility"] == "public"

    bad_required = _create_field(
        world, tokens, key="bad_required", visibility="public", required_at="create"
    )
    assert bad_required.status == 400, bad_required.payload
    assert bad_required.payload["code"] == "invalid_field_definition"

    issue_public = _create_field(
        world, tokens, key="issue_pub", applies_to="issue", visibility="public"
    )
    assert issue_public.status == 400, issue_public.payload
    assert issue_public.payload["code"] == "invalid_field_definition"


def test_identity_field_is_not_project_selectable_and_not_listed_in_project_fields(world):
    tokens = _seed(world)
    _field(world, tokens, key="pub_only", visibility="public")

    sel = _call(
        world,
        "PUT",
        f"/v1/projects/{PRJ}/fields/selection",
        token=tokens["owner"],
        body={"mode": "selected", "field_keys": ["pub_only"], "reason": "x"},
        rev=0,
        key=f"ia-sel-{next(_SEQ)}",
    )
    assert sel.status == 400, sel.payload
    assert sel.payload["code"] == "field_not_project_selectable"

    listing = world.get(f"/v1/projects/{PRJ}/fields", token=tokens["owner"])
    assert listing.status == 200, listing.payload
    keys = [f.get("key") for f in (listing.payload.get("fields") or [])]
    assert "pub_only" not in keys


# ── 2. 可见性 ─────────────────────────────────────────────────────────


def test_public_attribute_is_readable_by_any_authenticated_user(world):
    tokens = _seed(world)
    field = _field(world, tokens, key="pub_title", visibility="public")
    put = _put(world, OTHER, tokens["other"], {"pub_title": "hello"})
    assert put.status == 200, put.payload
    assert put.payload["attributes"]["pub_title"]["value"] == "hello"
    assert put.payload["attributes"]["pub_title"]["revision"] == 1

    unauth = _get_attrs(world, OTHER, None)
    assert unauth.status == 401, unauth.payload

    got = _get_attrs(world, OTHER, tokens["human"])
    assert got.status == 200, got.payload
    assert got.payload["uid"] == OTHER
    assert got.payload["attributes"]["pub_title"]["value"] == "hello"
    assert got.payload["attributes"]["pub_title"]["source"] == "manual"

    detail = world.get(f"/v1/identities/{OTHER}", token=tokens["human"])
    assert detail.status == 200, detail.payload
    assert detail.payload["attributes"] == {"pub_title": "hello"}

    resolved = _call(
        world, "POST", "/v1/identities/resolve", token=tokens["human"],
        body={"uids": [OTHER]},
    )
    assert resolved.status == 200, resolved.payload
    assert resolved.payload["identities"][0]["attributes"] == {"pub_title": "hello"}


def test_project_visibility_requires_shared_active_project_and_role_is_irrelevant(world):
    tokens = _seed(world)
    _field(world, tokens, key="proj_note", visibility="project")
    put = _put(world, OTHER, tokens["other"], {"proj_note": "shared"})
    assert put.status == 200, put.payload

    # OWNER 与 OTHER 都在 PRJ 里（role 不同：owner vs reporter）⇒ 可读
    seen = _get_attrs(world, OTHER, tokens["owner"])
    assert seen.status == 200, seen.payload
    assert seen.payload["attributes"]["proj_note"]["value"] == "shared"

    # HUMAN 无共享项目 ⇒ 缺失
    hidden = _get_attrs(world, OTHER, tokens["human"])
    assert hidden.status == 200, hidden.payload
    assert hidden.payload["attributes"] == {}

    # 撤销 OTHER 在 PRJ 的成员资格 ⇒ 连项目 owner 也读不到
    conn = sqlite3.connect(world.db_path)
    try:
        conn.execute(
            "UPDATE project_members SET revoked_at_ms = 1 WHERE project_id = ? AND uid = ?",
            (PRJ, OTHER),
        )
        conn.commit()
    finally:
        conn.close()
    after = _get_attrs(world, OTHER, tokens["owner"])
    assert after.status == 200, after.payload
    assert after.payload["attributes"] == {}


def test_managers_visibility_self_and_active_owner_only(world):
    tokens = _seed(world)
    _field(world, tokens, key="mgr_only", visibility="managers")
    put = _put(world, AGENT, tokens["agent"], {"mgr_only": "secret"})
    assert put.status == 200, put.payload

    # 本人可读
    self_read = _get_attrs(world, AGENT, tokens["agent"])
    assert self_read.payload["attributes"]["mgr_only"]["value"] == "secret"
    # active owner 可读
    owner_read = _get_attrs(world, AGENT, tokens["owner"])
    assert owner_read.payload["attributes"]["mgr_only"]["value"] == "secret"
    # 其他人（含项目 owner）不可读
    stranger = _get_attrs(world, AGENT, tokens["other"])
    assert stranger.payload["attributes"] == {}
    # 投影同样裁剪
    detail = world.get(f"/v1/identities/{AGENT}", token=tokens["other"])
    assert detail.payload["attributes"] == {}
    detail_owner = world.get(f"/v1/identities/{AGENT}", token=tokens["owner"])
    assert detail_owner.payload["attributes"] == {"mgr_only": "secret"}

    # owner 关系被撤销 ⇒ 不可读
    world.bind_agent(AGENT, OWNER, status="revoked", revision=2)
    revoked = _get_attrs(world, AGENT, tokens["owner"])
    assert revoked.payload["attributes"] == {}


def test_unknown_and_malformed_uid_return_empty_attributes(world):
    tokens = _seed(world)
    _field(world, tokens, key="pub_x", visibility="public")
    for uid in (UNKNOWN, "not-a-valid-uid"):
        got = _get_attrs(world, uid, tokens["human"])
        assert got.status == 200, got.payload
        assert got.payload["attributes"] == {}
        detail = world.get(f"/v1/identities/{uid}", token=tokens["human"])
        assert detail.payload["exists"] is False
        assert detail.payload["attributes"] == {}


# ── 3. 写权与 source ──────────────────────────────────────────────────


def test_write_source_manual_for_self_agent_and_owner(world):
    tokens = _seed(world)
    _field(world, tokens, key="a_self", visibility="public")

    # 本人 human
    human_put = _put(world, HUMAN, tokens["human"], {"a_self": "h"})
    assert human_put.status == 200, human_put.payload
    # agent 本人
    agent_put = _put(world, AGENT, tokens["agent"], {"a_self": "a"})
    assert agent_put.status == 200, agent_put.payload
    # active owner 写自己的 agent ⇒ manual
    owner_put = _put(world, AGENT, tokens["owner"], {"a_self": "o"})
    assert owner_put.status == 200, owner_put.payload
    assert owner_put.payload["attributes"]["a_self"]["revision"] == 2

    rows = _raw(
        world,
        "SELECT entity_id, source, revision FROM field_values"
        " WHERE entity_type = 'identity' ORDER BY entity_id",
    )
    assert [(r["entity_id"], r["source"]) for r in rows] == [
        (AGENT, "manual"),
        (HUMAN, "manual"),
    ]


def test_unrelated_human_and_project_owner_denied_with_field_readonly(world):
    tokens = _seed(world)
    _field(world, tokens, key="a_deny", visibility="public")
    # OWNER 是项目 owner，但不是 HUMAN 的 owner ⇒ 403
    denied = _put(world, HUMAN, tokens["owner"], {"a_deny": "x"})
    assert denied.status == 403, denied.payload
    assert denied.payload["code"] == "field_readonly"
    assert denied.payload["details"]["reason"] == "identity_attribute_forbidden"

    # agent 写别人的身份（acting_as=self）⇒ 403
    agent_denied = _put(world, HUMAN, tokens["agent"], {"a_deny": "x"})
    assert agent_denied.status == 403, agent_denied.payload
    assert agent_denied.payload["code"] == "field_readonly"


def test_app_scope_source_matrix(world):
    tokens = _seed(world)
    _field(world, tokens, key="a_app", visibility="public")

    # 无 scope ⇒ 403
    none = _put(world, HUMAN, tokens["app"], {"a_app": "x"})
    assert none.status == 403, none.payload
    assert none.payload["code"] == "field_readonly"
    assert none.payload["details"]["reason"] == "identity_attributes_scope_required"

    # 只有 write ⇒ api
    _set_scopes(APP, (ia.SCOPE_WRITE,))
    as_api = _put(world, HUMAN, tokens["app"], {"a_app": "v1"})
    assert as_api.status == 200, as_api.payload
    row = _raw(
        world, "SELECT source FROM field_values WHERE entity_type='identity' AND entity_id=?",
        (HUMAN,),
    )[0]
    assert row["source"] == "api"

    # 加 sync ⇒ idp-sync 优先
    _set_scopes(APP, (ia.SCOPE_WRITE, ia.SCOPE_SYNC))
    as_sync = _put(world, HUMAN, tokens["app"], {"a_app": "v2"})
    assert as_sync.status == 200, as_sync.payload
    row = _raw(
        world, "SELECT source FROM field_values WHERE entity_type='identity' AND entity_id=?",
        (HUMAN,),
    )[0]
    assert row["source"] == "idp-sync"


def test_app_can_write_managers_field_but_cannot_read_it(world):
    tokens = _seed(world)
    _field(world, tokens, key="a_mgr", visibility="managers")
    _set_scopes(APP, (ia.SCOPE_WRITE,))

    wrote = _put(world, HUMAN, tokens["app"], {"a_mgr": "secret"})
    assert wrote.status == 200, wrote.payload
    # 写面不判可见性 ⇒ 写得进；读面裁掉 ⇒ 读不出
    read = _get_attrs(world, HUMAN, tokens["app"])
    assert read.status == 200, read.payload
    assert read.payload["attributes"] == {}


# ── 4. 字段判定与类型 ─────────────────────────────────────────────────


def test_unknown_field_and_non_identity_field_are_unknown_field(world):
    tokens = _seed(world)
    _create_field(world, tokens, key="issue_key_only", applies_to="issue")
    for key in ("does_not_exist", "issue_key_only"):
        resp = _put(world, HUMAN, tokens["human"], {key: "x"})
        assert resp.status == 400, (key, resp.payload)
        assert resp.payload["code"] == "unknown_field"
        assert resp.payload["details"]["field_key"] == key


def test_type_mismatch_and_enum_not_allowed(world):
    tokens = _seed(world)
    _field(world, tokens, key="num_field", value_type="integer", visibility="public")
    _field(
        world,
        tokens,
        key="enum_field",
        value_type="enum",
        visibility="public",
        enum_options=[{"value": "red", "label": "Red"}, {"value": "blue", "label": "Blue"}],
    )
    mismatch = _put(world, HUMAN, tokens["human"], {"num_field": "not-a-number"})
    assert mismatch.status == 400, mismatch.payload
    assert mismatch.payload["code"] == "field_type_mismatch"

    bad_enum = _put(world, HUMAN, tokens["human"], {"enum_field": "green"})
    assert bad_enum.status == 400, bad_enum.payload
    assert bad_enum.payload["code"] == "field_value_not_allowed"


def test_clear_value_and_clear_absent_is_noop(world):
    tokens = _seed(world)
    _field(world, tokens, key="clr", visibility="public")
    absent = _put(world, HUMAN, tokens["human"], {"clr": None})
    assert absent.status == 200, absent.payload
    assert absent.payload["changed"] is False
    assert absent.payload["attributes"]["clr"] == {"value": None, "revision": 0, "changed": False}
    assert _events(world) == []

    set_resp = _put(world, HUMAN, tokens["human"], {"clr": "v"})
    assert set_resp.payload["attributes"]["clr"]["revision"] == 1
    cleared = _put(world, HUMAN, tokens["human"], {"clr": None})
    assert cleared.status == 200, cleared.payload
    assert cleared.payload["changed"] is True
    assert cleared.payload["attributes"]["clr"]["changed"] is True
    rows = _raw(
        world, "SELECT 1 FROM field_values WHERE entity_type='identity' AND entity_id=?",
        (HUMAN,),
    )
    assert rows == []

    # 清除后当前 revision 归 0 ⇒ 重新 set 从 1 起
    again = _put(world, HUMAN, tokens["human"], {"clr": "v2"})
    assert again.payload["attributes"]["clr"]["revision"] == 1


# ── 5. source 冲突矩阵 ────────────────────────────────────────────────


def _sync_set(world, tokens, uid: str, key: str, value: Any):
    _set_scopes(APP, (ia.SCOPE_SYNC,))
    return _put(world, uid, tokens["app"], {key: value})


def test_low_source_override_is_409_even_with_same_value(world):
    tokens = _seed(world)
    _field(world, tokens, key="prio", visibility="public")
    first = _sync_set(world, tokens, HUMAN, "prio", "v")
    assert first.status == 200, first.payload
    assert first.payload["attributes"]["prio"]["revision"] == 1

    # 同源同值 ⇒ no-op
    same = _sync_set(world, tokens, HUMAN, "prio", "v")
    assert same.status == 200 and same.payload["changed"] is False

    # manual（低源）覆盖 idp-sync：值相同也 409
    conflict = _put(world, HUMAN, tokens["human"], {"prio": "v"})
    assert conflict.status == 409, conflict.payload
    assert conflict.payload["code"] == "attribute_source_conflict"
    assert conflict.payload["details"]["field_key"] == "prio"
    assert conflict.payload["details"]["current_source"] == "idp-sync"
    assert conflict.payload["details"]["attempted_source"] == "manual"
    assert conflict.payload["details"]["action"] == "set"

    # 清除同样受优先级约束
    clear_conflict = _put(world, HUMAN, tokens["human"], {"prio": None})
    assert clear_conflict.status == 409, clear_conflict.payload
    assert clear_conflict.payload["details"]["action"] == "clear"
    # 值未被改动
    row = _raw(
        world, "SELECT source, revision FROM field_values WHERE entity_type='identity' AND entity_id=?",
        (HUMAN,),
    )[0]
    assert (row["source"], row["revision"]) == ("idp-sync", 1)


def test_higher_source_overwrites_lower_and_bumps_revision_even_when_value_equal(world):
    tokens = _seed(world)
    _field(world, tokens, key="hi", visibility="public")
    _set_scopes(APP, (ia.SCOPE_WRITE,))
    api_set = _put(world, HUMAN, tokens["app"], {"hi": "same"})
    assert api_set.status == 200, api_set.payload
    assert api_set.payload["attributes"]["hi"]["revision"] == 1

    manual = _put(world, HUMAN, tokens["human"], {"hi": "same"})
    assert manual.status == 200, manual.payload
    assert manual.payload["changed"] is True
    assert manual.payload["attributes"]["hi"]["revision"] == 2
    row = _raw(
        world, "SELECT source, revision FROM field_values WHERE entity_type='identity' AND entity_id=?",
        (HUMAN,),
    )[0]
    assert (row["source"], row["revision"]) == ("manual", 2)


# ── 6. override / HTTP 边界 ───────────────────────────────────────────


def test_http_override_true_is_403_platform_admin_required(world):
    tokens = _seed(world)
    _field(world, tokens, key="ovr", visibility="public")
    for token in (tokens["human"], tokens["owner"], tokens["app"]):
        resp = _put(world, HUMAN, token, {"ovr": "x"}, override=True, reason="admin")
        assert resp.status == 403, resp.payload
        assert resp.payload["code"] == "platform_admin_required"

    bad_reason = _put(world, HUMAN, tokens["human"], {"ovr": "x"}, override=False, reason="why")
    assert bad_reason.status == 400, bad_reason.payload
    assert bad_reason.payload["details"]["reason"] == "reason_without_override"

    unknown = _call(
        world, "PUT", f"/v1/identities/{HUMAN}/attributes", token=tokens["human"],
        body={"attributes": {"ovr": "x"}, "source": "manual"},
        key=f"ia-unk-{next(_SEQ)}",
    )
    assert unknown.status == 400, unknown.payload
    assert unknown.payload["details"]["field"] == "source"

    missing_key = _call(
        world, "PUT", f"/v1/identities/{HUMAN}/attributes", token=tokens["human"],
        body={"attributes": {"ovr": "x"}},
    )
    assert missing_key.status == 400, missing_key.payload
    assert missing_key.payload["details"]["reason"] == "idempotency_key_required"


# ── 7. expected_revisions / 幂等 / 原子 ──────────────────────────────


def test_expected_revisions_mismatch_is_409_and_writes_nothing(world):
    tokens = _seed(world)
    _field(world, tokens, key="rv1", visibility="public")
    _field(world, tokens, key="rv2", visibility="public")
    _put(world, HUMAN, tokens["human"], {"rv1": "a"})

    stale = _put(
        world, HUMAN, tokens["human"], {"rv1": "b", "rv2": "c"},
        expected_revisions={"rv1": 5},
    )
    assert stale.status == 409, stale.payload
    assert stale.payload["code"] == "version_conflict"
    rows = _raw(
        world,
        "SELECT 1 FROM field_values WHERE entity_type='identity' AND entity_id=?",
        (HUMAN,),
    )
    assert len(rows) == 1

    shape = _put(
        world, HUMAN, tokens["human"], {"rv1": "b"},
        expected_revisions={"rv2": 0},
    )
    assert shape.status == 400, shape.payload
    assert shape.payload["details"]["reason"] == "expected_revisions_key_not_in_values"


def test_idempotency_replay_and_mismatch(world):
    tokens = _seed(world)
    _field(world, tokens, key="idem_a", visibility="public")
    key = "ia-idem-key-0001"
    first = _put(world, HUMAN, tokens["human"], {"idem_a": "v"}, key=key)
    assert first.status == 200, first.payload
    events_after_first = len(_events(world))

    replay = _put(world, HUMAN, tokens["human"], {"idem_a": "v"}, key=key)
    assert replay.status == 200, replay.payload
    assert replay.payload["attributes"]["idem_a"]["revision"] == 1
    assert len(_events(world)) == events_after_first

    mismatch = _put(world, HUMAN, tokens["human"], {"idem_a": "other"}, key=key)
    assert mismatch.status == 409, mismatch.payload
    assert mismatch.payload["code"] == "idempotency_mismatch"


def test_batch_second_key_failure_leaves_first_key_untouched(world):
    tokens = _seed(world)
    _field(world, tokens, key="batch_ok", visibility="public")
    _field(world, tokens, key="batch_num", value_type="integer", visibility="public")
    resp = _put(
        world, HUMAN, tokens["human"], {"batch_ok": "v", "batch_num": "not-int"}
    )
    assert resp.status == 400, resp.payload
    assert resp.payload["code"] == "field_type_mismatch"
    rows = _raw(
        world,
        "SELECT 1 FROM field_values WHERE entity_type='identity' AND entity_id=?",
        (HUMAN,),
    )
    assert rows == []
    assert _events(world) == []


# ── 8. 事件 / 审计 ────────────────────────────────────────────────────


def test_event_payload_and_field_events_rows(world):
    tokens = _seed(world)
    field = _field(world, tokens, key="ev_key", visibility="public")
    resp = _put(world, HUMAN, tokens["human"], {"ev_key": "hello"})
    assert resp.status == 200, resp.payload

    events = _events(world)
    assert len(events) == 1
    row = events[0]
    assert row["resource_type"] == "identity"
    assert row["resource_id"] == HUMAN
    assert row["project_id"] == ""
    payload = json.loads(row["payload_json"])
    assert set(payload) == {
        "field_id",
        "field_key",
        "value_type",
        "old_value",
        "new_value",
        "value_revision",
        "cleared",
        "source",
        "request_id",
        "override",
        "reason",
    }
    assert payload["field_key"] == "ev_key"
    assert payload["new_value"] == "hello"
    assert payload["value_revision"] == 1
    assert payload["cleared"] is False
    assert payload["source"] == "manual"
    assert payload["override"] is False

    field_events = _raw(
        world,
        "SELECT entity_type, entity_id, action, source, actor_uid, request_id"
        " FROM field_events WHERE field_id = ? AND entity_type = 'identity'",
        (field["field_id"],),
    )
    assert len(field_events) == 1
    fe = field_events[0]
    assert fe["entity_type"] == "identity"
    assert fe["entity_id"] == HUMAN
    assert fe["action"] == "set"
    assert fe["source"] == "manual"

    from shepherd.flow import automation_events

    assert "identity.attribute_changed" not in automation_events.EVENT_TYPES


# ── 9. 投影 / resolve ─────────────────────────────────────────────────


def test_resolve_attributes_queries_do_not_grow_with_batch_size(world, monkeypatch):
    tokens = _seed(world)
    _field(world, tokens, key="rq", visibility="public")
    uids = []
    for index in range(4):
        uid = f"PRSN{index:04d}AA000000"
        token = world.mint(uid, kind="human")
        _ensure_identity(uid, "human")
        written = _put(world, uid, token, {"rq": f"v{index}"})
        assert written.status == 200, written.payload
        uids.append(uid)

    first = _call(
        world, "POST", "/v1/identities/resolve", token=tokens["human"],
        body={"uids": uids[:1]},
    )
    assert first.status == 200, first.payload
    assert first.payload["identities"][0]["attributes"] == {"rq": "v0"}

    statements: list[str] = []

    # Count via sqlite trace on the flow connection used by attribute reads.
    from shepherd.api import db as db_access

    real_connect_ro = db_access.connect_readonly

    def traced(path):
        conn, ro = real_connect_ro(path)
        if conn is not None:
            conn.set_trace_callback(statements.append)
        return conn, ro

    monkeypatch.setattr(db_access, "connect_readonly", traced)
    big = _call(
        world, "POST", "/v1/identities/resolve", token=tokens["human"],
        body={"uids": uids},
    )
    assert big.status == 200, big.payload
    assert [item["attributes"] for item in big.payload["identities"]] == [
        {"rq": f"v{index}"} for index in range(4)
    ]
    value_selects = [
        sql for sql in statements
        if "from field_values" in sql.lower()
    ]
    assert len(value_selects) == 1, value_selects


# -- 10. CLI · 管理员 override 与 app scope（进程内证明）-----------------

ADMIN = "ADMNXA0000000001"


def _run_cli(monkeypatch, *argv: str):
    import sys

    import shepherd.cli as cli

    monkeypatch.setattr(sys, "argv", ["shepherd", *argv])
    args = cli._parse_args()
    rc = cli._handle_subcommand(args)
    assert rc is not None, f"子命令没接上 dispatch：{argv!r}"
    return rc


def _prepare_cli(world: World, monkeypatch, tmp_path) -> None:
    """隔离 CLI 环境：flow.db 指到本用例的 world.db，身份库仍走 autouse fixture。"""
    from shepherd.flow import db as flow_db

    (tmp_path / "cli-home").mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("SHEPHERD_HOME", str(tmp_path / "cli-home"))
    monkeypatch.setenv("SHEPHERD_FLOW_DB_PATH", world.db_path)
    monkeypatch.setattr(flow_db, "DB_PATH", world.db_path)
    monkeypatch.setattr(flow_db, "FLOW_DB_PATH", world.db_path)
    world.add_account(ADMIN, kind="human")
    _ensure_identity(ADMIN, "human")


def _patch_operator(
    monkeypatch,
    *,
    uid: str = ADMIN,
    profile: str = "default",
    resolved: bool = True,
    admin: bool = True,
    proven: bool = True,
    role: str = "platform-admin",
):
    from shepherd.flow import subjects
    from shepherd.profile_cli import operator as operator_mod

    kind = "admin" if admin else "human"
    fake = operator_mod.Operator(
        kind=kind,
        profile=profile,
        role=role,
        unit="shepherd-gateway.service" if proven else "",
        proven=proven,
        detail="test operator",
    )
    monkeypatch.setattr(operator_mod, "resolve_operator", lambda *a, **k: fake)
    monkeypatch.setattr(
        subjects,
        "resolve_identity",
        lambda identifier, *, conn=None: subjects.IdentityResolution(
            identifier=str(identifier),
            uid=uid if resolved else "",
            status=subjects.RESOLUTION_OK if resolved else subjects.RESOLUTION_UNKNOWN,
            via="test",
            detail="test",
        ),
    )


def test_cli_attribute_set_requires_proven_admin(world, monkeypatch, capsys, tmp_path):
    tokens = _seed(world)
    _prepare_cli(world, monkeypatch, tmp_path)
    _field(world, tokens, key="cli_a", visibility="public")

    # 非管理员（human 交互档）⇒ 拒（exit 2，platform_admin_required）
    _patch_operator(monkeypatch, admin=False, role="")
    assert _run_cli(
        monkeypatch, "identity", "attribute", "set", HUMAN,
        "--key", "cli_a", "--value", '"v"', "--reason", "admin fix",
    ) == 2
    assert "platform_admin_required" in capsys.readouterr().err

    # 声称 admin 但无 unit 证明 ⇒ 拒
    _patch_operator(monkeypatch, proven=False)
    assert _run_cli(
        monkeypatch, "identity", "attribute", "set", HUMAN,
        "--key", "cli_a", "--value", '"v"', "--reason", "admin fix",
    ) == 2
    assert "platform_admin_required" in capsys.readouterr().err

    # profile → uid 解析不确定 ⇒ fail closed（exit 3）
    _patch_operator(monkeypatch, resolved=False)
    assert _run_cli(
        monkeypatch, "identity", "attribute", "set", HUMAN,
        "--key", "cli_a", "--value", '"v"', "--reason", "admin fix",
    ) == 3
    assert "operator_identity_unresolved" in capsys.readouterr().err


def test_cli_attribute_set_requires_reason(world, monkeypatch, capsys, tmp_path):
    tokens = _seed(world)
    _prepare_cli(world, monkeypatch, tmp_path)
    _field(world, tokens, key="cli_r", visibility="public")

    rc = _run_cli(
        monkeypatch, "identity", "attribute", "set", HUMAN,
        "--key", "cli_r", "--value", '"v"', "--reason", "   ",
    )
    assert rc == 2
    assert "reason_required" in capsys.readouterr().err
    assert _raw(
        world, "SELECT 1 FROM field_values WHERE entity_type='identity' AND entity_id=?",
        (HUMAN,),
    ) == []


def test_cli_attribute_set_overrides_idp_sync_with_audit_proof(
    world, monkeypatch, capsys, tmp_path
):
    tokens = _seed(world)
    _prepare_cli(world, monkeypatch, tmp_path)
    _patch_operator(monkeypatch)
    _field(world, tokens, key="cli_ovr", visibility="public")
    seeded = _sync_set(world, tokens, HUMAN, "cli_ovr", "v1")
    assert seeded.status == 200, seeded.payload

    rc = _run_cli(
        monkeypatch, "identity", "attribute", "set", HUMAN,
        "--key", "cli_ovr", "--value", '"v2"', "--reason", "管理员纠错",
    )
    out = capsys.readouterr().out
    assert rc == 0, out
    assert "override=true" in out
    row = _raw(
        world,
        "SELECT source, revision, value_json FROM field_values"
        " WHERE entity_type='identity' AND entity_id=?",
        (HUMAN,),
    )[0]
    assert row["source"] == "manual"
    assert row["revision"] == 2
    assert json.loads(row["value_json"]) == "v2"

    events = _events(world)
    assert len(events) == 2
    payload = json.loads(events[-1]["payload_json"])
    assert payload["override"] is True
    assert payload["reason"] == "管理员纠错"
    assert payload["source"] == "manual"
    assert payload["new_value"] == "v2"
    assert payload["request_id"].startswith("cli:")
    assert payload["operator_profile"] == "default"
    assert payload["operator_unit"] == "shepherd-gateway.service"
    assert payload["operator_proven"] is True
    assert payload["operator_proof"] == "test operator"

    # 仍校验字段活跃 / 类型 / expected revision
    unknown = _run_cli(
        monkeypatch, "identity", "attribute", "set", HUMAN,
        "--key", "nope_field", "--value", '"x"', "--reason", "x",
    )
    assert unknown == 2
    assert "unknown_field" in capsys.readouterr().err

    _field(world, tokens, key="cli_num", value_type="integer", visibility="public")
    bad_type = _run_cli(
        monkeypatch, "identity", "attribute", "set", HUMAN,
        "--key", "cli_num", "--value", '"not-int"', "--reason", "x",
    )
    assert bad_type == 2
    assert "field_type_mismatch" in capsys.readouterr().err

    stale = _run_cli(
        monkeypatch, "identity", "attribute", "set", HUMAN,
        "--key", "cli_ovr", "--value", '"v3"', "--reason", "x",
        "--expected-revision", "1",
    )
    assert stale == 2
    assert "version_conflict" in capsys.readouterr().err
    assert json.loads(
        _raw(
            world,
            "SELECT value_json FROM field_values WHERE entity_type='identity' AND entity_id=?",
            (HUMAN,),
        )[0]["value_json"]
    ) == "v2"


def test_cli_attribute_set_clear_and_validation_errors(world, monkeypatch, capsys, tmp_path):
    tokens = _seed(world)
    _prepare_cli(world, monkeypatch, tmp_path)
    _patch_operator(monkeypatch)
    _field(world, tokens, key="cli_clr", visibility="public")
    assert _put(world, HUMAN, tokens["human"], {"cli_clr": "v"}).status == 200

    neither = _run_cli(
        monkeypatch, "identity", "attribute", "set", HUMAN,
        "--key", "cli_clr", "--reason", "x",
    )
    assert neither == 2
    assert "invalid_argument" in capsys.readouterr().err

    both = _run_cli(
        monkeypatch, "identity", "attribute", "set", HUMAN,
        "--key", "cli_clr", "--value", '"v"', "--clear", "--reason", "x",
    )
    assert both == 2
    assert "invalid_argument" in capsys.readouterr().err

    cleared = _run_cli(
        monkeypatch, "identity", "attribute", "set", HUMAN,
        "--key", "cli_clr", "--clear", "--reason", "清掉",
    )
    assert cleared == 0, capsys.readouterr().err
    assert _raw(
        world, "SELECT 1 FROM field_values WHERE entity_type='identity' AND entity_id=?",
        (HUMAN,),
    ) == []


def test_cli_app_scope_set_writes_scopes_and_audits(
    world, monkeypatch, capsys, tmp_path
):
    tokens = _seed(world)
    _prepare_cli(world, monkeypatch, tmp_path)
    _patch_operator(monkeypatch)
    _set_scopes(APP, ())

    rc = _run_cli(
        monkeypatch, "identity", "app-scope", "set", APP,
        "--scopes", f"{ia.SCOPE_SYNC},{ia.SCOPE_WRITE}",
    )
    assert rc == 0, capsys.readouterr().err
    conn = sqlite3.connect(get_identity_db_path())
    conn.row_factory = sqlite3.Row
    try:
        scopes = conn.execute(
            "SELECT scopes FROM app_profiles WHERE uid = ?", (APP,)
        ).fetchone()["scopes"]
    finally:
        conn.close()
    assert set(scopes.split(",")) == {ia.SCOPE_SYNC, ia.SCOPE_WRITE}

    events = _raw(
        world,
        "SELECT action, resource_type, resource_id, payload_json FROM domain_events"
        " WHERE action = ? ORDER BY id",
        ("identity.app_scope_changed",),
    )
    assert len(events) == 1
    assert events[0]["resource_type"] == "identity"
    assert events[0]["resource_id"] == APP
    payload = json.loads(events[0]["payload_json"])
    assert payload["before"] == []
    assert payload["after"] == sorted([ia.SCOPE_SYNC, ia.SCOPE_WRITE])
    assert payload["actor"] == ADMIN
    assert payload["operator_proven"] is True

    unknown_scope = _run_cli(
        monkeypatch, "identity", "app-scope", "set", APP,
        "--scopes", "identity:attributes:admin",
    )
    assert unknown_scope == 2
    assert "scope" in capsys.readouterr().err

    cleared = _run_cli(monkeypatch, "identity", "app-scope", "set", APP, "--scopes", "")
    assert cleared == 0, capsys.readouterr().err
    conn = sqlite3.connect(get_identity_db_path())
    conn.row_factory = sqlite3.Row
    try:
        scopes = conn.execute(
            "SELECT scopes FROM app_profiles WHERE uid = ?", (APP,)
        ).fetchone()["scopes"]
    finally:
        conn.close()
    assert scopes == ""
    # 收回后该 app 写属性 ⇒ 403 field_readonly(scope_required)
    _field(world, tokens, key="cli_any", visibility="public")
    denied = _put(world, HUMAN, tokens["app"], {"cli_any": "x"})
    assert denied.status == 403, denied.payload
    assert denied.payload["details"]["reason"] == "identity_attributes_scope_required"


# -- 11. 事件 / 幂等 / 并发 / 可见性补充（§9.8 场景清单）--------------------


def test_failed_request_does_not_occupy_idempotency_key(world):
    tokens = _seed(world)
    _field(world, tokens, key="idem_fail", visibility="public")
    key = "ia-idem-fail-0001"

    bad = _put(world, HUMAN, tokens["human"], {"missing_key": "x"}, key=key)
    assert bad.status == 400, bad.payload
    assert bad.payload["code"] == "unknown_field"

    good = _put(world, HUMAN, tokens["human"], {"idem_fail": "ok"}, key=key)
    assert good.status == 200, good.payload
    assert good.payload["attributes"]["idem_fail"]["value"] == "ok"
    assert len(_events(world)) == 1


def test_batch_events_sorted_by_key_and_share_request_id(world):
    tokens = _seed(world)
    _field(world, tokens, key="zeta", visibility="public")
    _field(world, tokens, key="alpha", visibility="public")
    _field(world, tokens, key="mid", visibility="public")
    resp = _put(
        world, HUMAN, tokens["human"], {"zeta": "1", "alpha": "2", "mid": "3"}
    )
    assert resp.status == 200, resp.payload
    assert list(resp.payload["attributes"]) == ["alpha", "mid", "zeta"]

    payloads = _payloads(world)
    assert [p["field_key"] for p in payloads] == ["alpha", "mid", "zeta"]
    request_ids = {p["request_id"] for p in payloads}
    assert len(request_ids) == 1 and next(iter(request_ids))

    rows = _raw(
        world,
        "SELECT field_id, action, source, actor_uid, actor_kind, request_id"
        " FROM field_events WHERE entity_type='identity' AND entity_id=? ORDER BY event_id",
        (HUMAN,),
    )
    assert len(rows) == 3
    assert {r["action"] for r in rows} == {"set"}
    assert {r["source"] for r in rows} == {"manual"}
    assert {r["actor_uid"] for r in rows} == {HUMAN}
    assert {r["request_id"] for r in rows} == request_ids


def test_field_events_append_only_triggers_block_update_and_delete(world):
    tokens = _seed(world)
    field = _field(world, tokens, key="ao", visibility="public")
    assert _put(world, HUMAN, tokens["human"], {"ao": "v"}).status == 200
    conn = sqlite3.connect(world.db_path)
    try:
        with pytest.raises(sqlite3.DatabaseError):
            conn.execute(
                "UPDATE field_events SET action='clear' WHERE field_id = ?",
                (field["field_id"],),
            )
        with pytest.raises(sqlite3.DatabaseError):
            conn.execute(
                "DELETE FROM field_events WHERE field_id = ?", (field["field_id"],)
            )
    finally:
        conn.close()


def test_identity_event_not_in_project_events_endpoint(world):
    tokens = _seed(world)
    _field(world, tokens, key="proj_ev", visibility="public")
    assert _put(world, HUMAN, tokens["human"], {"proj_ev": "v"}).status == 200
    events = _events(world)
    assert len(events) == 1
    request_id = json.loads(events[0]["payload_json"])["request_id"]

    got = world.get(
        f"/v1/projects/{PRJ}/events?types=identity.attribute_changed",
        token=tokens["owner"],
    )
    assert got.status == 200, got.payload
    items = got.payload.get("items") or []
    assert all(item.get("action") != "identity.attribute_changed" for item in items)
    assert request_id not in json.dumps(got.payload, ensure_ascii=False)


def test_selection_mode_all_does_not_grant_project_visibility(world):
    tokens = _seed(world)
    _field(world, tokens, key="mode_all_note", visibility="project")
    assert _put(world, OTHER, tokens["other"], {"mode_all_note": "shared"}).status == 200

    sel = _call(
        world,
        "PUT",
        f"/v1/projects/{PRJ}/fields/selection",
        token=tokens["owner"],
        body={"mode": "all", "reason": "全量"},
        rev=0,
        key=f"ia-sel-all-{next(_SEQ)}",
    )
    assert sel.status == 200, sel.payload

    # HUMAN 仍不是 PRJ 成员 ⇒ 不因 mode=all 获得可见性
    hidden = _get_attrs(world, OTHER, tokens["human"])
    assert hidden.status == 200, hidden.payload
    assert hidden.payload["attributes"] == {}
    # 共享项目的 OWNER 仍可读
    seen = _get_attrs(world, OTHER, tokens["owner"])
    assert seen.payload["attributes"]["mode_all_note"]["value"] == "shared"


def test_archived_field_is_unknown_field(world):
    tokens = _seed(world)
    field = _field(world, tokens, key="arch_attr", visibility="public")
    archive = _call(
        world,
        "POST",
        f"/v1/custom-fields/{field['field_id']}/archive",
        token=tokens["owner"],
        body={"reason": "不再需要"},
        rev=1,
        key=f"ia-arch-{next(_SEQ)}",
    )
    assert archive.status == 200, archive.payload
    resp = _put(world, HUMAN, tokens["human"], {"arch_attr": "v"})
    assert resp.status == 400, resp.payload
    assert resp.payload["code"] == "unknown_field"
    assert resp.payload["details"]["field_key"] == "arch_attr"


def test_api_source_is_lower_than_manual_and_idp_sync(world):
    tokens = _seed(world)
    _field(world, tokens, key="api_lo", visibility="public")
    assert _put(world, HUMAN, tokens["human"], {"api_lo": "manual-v"}).status == 200

    _set_scopes(APP, (ia.SCOPE_WRITE,))
    denied = _put(world, HUMAN, tokens["app"], {"api_lo": "api-v"})
    assert denied.status == 409, denied.payload
    assert denied.payload["code"] == "attribute_source_conflict"
    assert denied.payload["details"]["current_source"] == "manual"
    assert denied.payload["details"]["attempted_source"] == "api"

    # 低源清除同样 409
    denied_clear = _put(world, HUMAN, tokens["app"], {"api_lo": None})
    assert denied_clear.status == 409, denied_clear.payload
    assert denied_clear.payload["details"]["action"] == "clear"


def test_acting_as_owner_agent_cannot_write_owner_identity(world):
    tokens = _seed(world)
    _field(world, tokens, key="acting", visibility="public")
    resp = _call(
        world,
        "PUT",
        f"/v1/identities/{OWNER}/attributes",
        token=tokens["agent"],
        body={"attributes": {"acting": "x"}},
        key=f"ia-acting-{next(_SEQ)}",
        headers={"X-Shepherd-Acting-As": "owner"},
    )
    assert resp.status == 403, resp.payload
    assert _raw(
        world,
        "SELECT 1 FROM field_values WHERE entity_type='identity' AND entity_id=?",
        (OWNER,),
    ) == []


def test_editable_roles_do_not_restrict_identity_owner_write(world):
    tokens = _seed(world)
    created = _call(
        world,
        "POST",
        "/v1/custom-fields",
        token=tokens["owner"],
        body={
            "key": "roles_ignored",
            "label": "label-roles_ignored",
            "value_type": "string",
            "applies_to": "identity",
            "required_at": "none",
            "visibility": "public",
            "editable_roles_json": ["reporter"],
            "reason": "test field",
        },
        rev=0,
        key=f"ia-create-{next(_SEQ)}",
    )
    assert created.status == 201, created.payload

    written = _put(world, HUMAN, tokens["human"], {"roles_ignored": "mine"})
    assert written.status == 200, written.payload
    assert written.payload["attributes"]["roles_ignored"]["value"] == "mine"
