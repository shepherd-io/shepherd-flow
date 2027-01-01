"""0.7.3 · #425 · 全局身份目录（``GET /v1/identities``，HTTP 路由级）。

真源：``docs/design/account-identity.md`` §6.3 / §6.4 / §6.6.2、``docs/contracts/api-v1.yaml``
（``/v1/identities`` / ``IdentityDirectoryPage`` / ``IdentityProjection.last_seen_at_ms``）。

断言逐条：

1. **授权唯一判据**（§6.3.1）：``kind='app'`` + ``status='active'`` +
   ``app_profiles.scopes`` 精确含 ``identity:directory:read``；其余（人类 / agent / 无 scope
   的 app / 大小写或前缀变体）**同一** 403 ``forbidden``
   （``details.reason=identity_directory_scope_required``）；无凭据 401；
   app 带 ``acting_as: owner`` ⇒ 400；人类带 ``agent:<uid>`` ⇒ 403（effective 是 agent）。
2. **项目路由不受影响**：无 scope 的项目成员照旧可读项目枚举；有 scope 的非成员读项目
   路由 ⇒ 404 ``project_not_found``。
3. **枚举与分页**：``ORDER BY created_at ASC, uid ASC``；``limit`` 逐页翻完 = 全集不重不漏、
   末页 ``null``；``kind`` / ``status`` 过滤；非法值 400；``project_id`` / ``offset`` 400；
   游标 scope 绑 ``(kind, status, viewer_uid)``，换过滤 / 换调用者 / 跨路由复用 ⇒ 400。
4. **投影**：与 ``GET /v1/identities/{uid}`` 同形状（含 ``last_seen_at_ms``）、不带
   ``project_role``、无 ``exists:false`` 条目；写方法 405 ``read_only``。
5. **契约账本**：``GET /v1/identities`` 进契约 / 实现 / 路由表（195 → 196）。
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any

import pytest
import yaml
from _api_world import World

from shepherd.identity_store import IdentityStore, get_identity_db_path

ROUTE = "/v1/identities"
PROJECT_ROUTE = "/v1/projects/{projectId}/identities"
SCOPE = "identity:directory:read"
PRJ = "prj-dir"

#: 主体（16 位 Crockford Base32：0-9 与 A-Z 去掉 I L O U）。
HUMAN = "PERSNA0000000001"
AGENT = "AGENTA0000000001"
APP = "APPDRA0000000001"  # 持 directory scope
APP2 = "APPDRA0000000002"  # 也持 scope（换调用者用）
APP_NOSCOPE = "APPDNA0000000001"
APP_CASE = "APPDCA0000000001"  # "Identity:Directory:Read"（大小写不容错）
APP_PREFIX = "APPDXA0000000001"  # "identity:directory:read:extra"（前缀不容错）
DISABLED = "PERSNB0000000001"  # human · disabled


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
        w.add_project(PRJ, name="目录项目", project_key="DIR")
        yield w
    finally:
        w.close()


# ── helpers ───────────────────────────────────────────────────────────


def _set_app_scopes(uid: str, scopes: tuple[str, ...]) -> None:
    with IdentityStore() as store:
        store.upsert_app(uid, scopes=scopes)


def _stamp(uid: str, created_at: str) -> None:
    """固定 ``created_at``（排序 / 游标用例的确定性来源）。"""
    conn = sqlite3.connect(get_identity_db_path())
    try:
        conn.execute("UPDATE identities SET created_at = ? WHERE uid = ?", (created_at, uid))
        conn.commit()
    finally:
        conn.close()


def _seed(world: World) -> dict[str, str]:
    tokens = {
        "human": world.mint(HUMAN, kind="human", label="dir-human"),
        "agent": world.mint(AGENT, kind="agent", binding_owner=HUMAN, label="dir-agent"),
        "app": world.mint(APP, kind="app", label="dir-app"),
        "app2": world.mint(APP2, kind="app", label="dir-app2"),
        "nos": world.mint(APP_NOSCOPE, kind="app", label="dir-nos"),
    }
    with IdentityStore() as store:
        for uid, kind, name in (
            (HUMAN, "human", "Hum An"),
            (AGENT, "agent", "Ag Ent"),
            (DISABLED, "human", "Dis Abled"),
        ):
            if store.get_identity(uid) is None:
                store.create_identity(kind, uid=uid, display_name=name)
        store.set_status(DISABLED, "disabled")
    _set_app_scopes(APP, (SCOPE,))
    _set_app_scopes(APP2, (SCOPE,))
    _set_app_scopes(APP_NOSCOPE, ())
    return tokens


def _ids(response) -> list[str]:
    assert response.status == 200, response.payload
    return [item["uid"] for item in response.payload["items"]]


def _call(world: World, method: str, target: str, *, token: str | None = None, headers=None, body=None):
    merged: dict[str, str] = dict(headers or {})
    if token is not None:
        merged["Authorization"] = f"Bearer {token}"
    payload = b"" if body is None else json.dumps(body).encode("utf-8")
    if payload:
        merged["Content-Type"] = "application/json"
    return world.app.handle(method, target, merged, payload)


# ── 1. 授权 ───────────────────────────────────────────────────────────


def test_app_with_directory_scope_can_enumerate_the_whole_ledger(world):
    tokens = _seed(world)
    response = world.get(ROUTE, token=tokens["app"])
    assert response.status == 200, response.payload
    assert set(_ids(response)) == {HUMAN, AGENT, APP, APP2, APP_NOSCOPE, DISABLED}
    assert response.payload["next_cursor"] is None
    for item in response.payload["items"]:
        assert item["exists"] is True, "目录行来自账本本身，不会出现 exists:false"
        assert "project_role" not in item
        assert "last_seen_at_ms" in item
        assert "last_seen_at" not in item


def test_human_agent_and_scope_less_app_get_one_identical_403(world):
    tokens = _seed(world)
    responses = [
        world.get(ROUTE, token=tokens["human"]),
        world.get(ROUTE, token=tokens["agent"]),
        world.get(ROUTE, token=tokens["nos"]),
    ]
    for response in responses:
        assert response.status == 403, response.payload
        assert response.payload["code"] == "forbidden"
        assert response.payload["details"] == {"reason": "identity_directory_scope_required"}
    # 三个主体逐字相同（不泄露「你是不是 app」）
    assert len({r.payload["message"] for r in responses}) == 1
    assert len({json.dumps(r.payload["details"], sort_keys=True) for r in responses}) == 1

    # 无凭据 ⇒ 401（不是 403）
    assert world.get(ROUTE).status == 401


def test_scope_matching_is_exact_case_sensitive_and_not_prefix(world):
    tokens = _seed(world)
    for uid, raw in ((APP_CASE, "Identity:Directory:Read"), (APP_PREFIX, SCOPE + ":extra")):
        tok = world.mint(uid, kind="app", label=f"dir-{uid}")
        _set_app_scopes(uid, (raw,))
        response = world.get(ROUTE, token=tok)
        assert response.status == 403, response.payload
        assert response.payload["details"] == {"reason": "identity_directory_scope_required"}

    # 逗号分隔列表里含该 scope ⇒ 通过（精确包含，不是全等整串）
    combo = world.mint("APPDCM0000000001", kind="app", label="dir-combo")
    _set_app_scopes("APPDCM0000000001", ("identity:attributes:write", SCOPE))
    assert world.get(ROUTE, token=combo).status == 200
    assert tokens["app"]


def test_acting_as_head_does_not_borrow_the_directory_scope(world):
    tokens = _seed(world)
    # app 凭据带 acting_as: owner ⇒ 400（owner 维度只对 agent 凭据有效）
    app_owner = _call(
        world, "GET", ROUTE, token=tokens["app"], headers={"X-Shepherd-Acting-As": "owner"}
    )
    assert app_owner.status == 400, app_owner.payload
    assert app_owner.payload["code"] == "acting_as_not_supported"
    # 人类凭据 acting_as agent:<uid> ⇒ effective 是 agent ⇒ 403（不是 200）
    pretend = _call(
        world,
        "GET",
        ROUTE,
        token=tokens["human"],
        headers={"X-Shepherd-Acting-As": f"agent:{AGENT}"},
    )
    assert pretend.status == 403, pretend.payload
    assert pretend.payload["details"] == {"reason": "identity_directory_scope_required"}


def test_disabled_app_with_scope_is_refused(world):
    tokens = _seed(world)
    with IdentityStore() as store:
        store.set_status(APP, "disabled")
    response = world.get(ROUTE, token=tokens["app"])
    assert response.status == 403, response.payload
    assert response.payload["details"] == {"reason": "identity_directory_scope_required"}


# ── 2. 项目路由不受影响 ────────────────────────────────────────────────


def test_project_route_is_unaffected_by_the_global_scope(world):
    tokens = _seed(world)
    world.add_member(HUMAN, "owner", project_id=PRJ, granted_at_ms=1_700_000_000_000)
    with IdentityStore() as store:
        _ = store

    # 无 scope 的项目成员照旧可读项目枚举
    member = world.get(f"/v1/projects/{PRJ}/identities", token=tokens["human"])
    assert member.status == 200, member.payload
    assert HUMAN in [item["uid"] for item in member.payload["items"]]

    # 有 scope 的非成员读项目路由 ⇒ 照旧 404（全局 scope 不绕项目隔离）
    outsider = world.get(f"/v1/projects/{PRJ}/identities", token=tokens["app"])
    assert outsider.status == 404, outsider.payload
    assert outsider.payload["code"] == "project_not_found"


# ── 3. 枚举 / 分页 / 过滤 / 游标 ───────────────────────────────────────


def test_pagination_is_full_pages_in_created_at_uid_order(world):
    tokens = _seed(world)
    _stamp(AGENT, "2026-01-01 00:00:01")
    _stamp(HUMAN, "2026-01-01 00:00:01")  # 同秒：由 uid 升序补齐
    _stamp(APP, "2026-01-01 00:00:02")
    _stamp(DISABLED, "2026-01-01 00:00:03")
    _stamp(APP2, "2026-01-01 00:00:04")
    _stamp(APP_NOSCOPE, "2026-01-01 00:00:05")

    first = world.get(f"{ROUTE}?limit=2", token=tokens["app"])
    assert _ids(first) == [AGENT, HUMAN]
    assert first.payload["next_cursor"]
    second = world.get(f"{ROUTE}?limit=2&cursor={first.payload['next_cursor']}", token=tokens["app"])
    assert _ids(second) == [APP, DISABLED]
    third = world.get(f"{ROUTE}?limit=2&cursor={second.payload['next_cursor']}", token=tokens["app"])
    assert _ids(third) == [APP2, APP_NOSCOPE]
    assert third.payload["next_cursor"] is None

    # 过滤后没有匹配 ⇒ 空页 + null（不是 404）
    empty = world.get(f"{ROUTE}?kind=agent&status=disabled", token=tokens["app"])
    assert empty.status == 200 and empty.payload["items"] == []
    assert empty.payload["next_cursor"] is None


def test_kind_and_status_filters(world):
    tokens = _seed(world)
    assert set(_ids(world.get(f"{ROUTE}?kind=human", token=tokens["app"]))) == {HUMAN, DISABLED}
    assert _ids(world.get(f"{ROUTE}?kind=agent", token=tokens["app"])) == [AGENT]
    assert set(_ids(world.get(f"{ROUTE}?kind=app", token=tokens["app"]))) == {
        APP,
        APP2,
        APP_NOSCOPE,
    }
    assert _ids(world.get(f"{ROUTE}?status=disabled", token=tokens["app"])) == [DISABLED]
    assert set(_ids(world.get(f"{ROUTE}?kind=human&status=active", token=tokens["app"]))) == {
        HUMAN
    }
    # 空值 = 不过滤
    assert len(_ids(world.get(f"{ROUTE}?kind=&status=", token=tokens["app"]))) == 6


def test_bad_parameters_are_rejected_with_the_shared_codes(world):
    tokens = _seed(world)
    cases = (
        ("kind=weird", ("reason", "invalid_kind")),
        ("status=weird", ("reason", "invalid_status")),
        ("project_id=prj-dir", ("reason", "unknown_parameter")),
        ("kind=human&kind=agent", (None, None)),
    )
    for query, (field, expected) in cases:
        response = world.get(f"{ROUTE}?{query}", token=tokens["app"])
        assert response.status == 400, (query, response.payload)
        if field:
            assert response.payload["details"][field] == expected, (query, response.payload)
    # offset 不是这个路由的参数 ⇒ 400 offset_not_supported
    offset = world.get(f"{ROUTE}?offset=0", token=tokens["app"])
    assert offset.status == 400 and offset.payload["code"] == "offset_not_supported"


def test_cursor_is_bound_to_kind_status_and_viewer(world):
    tokens = _seed(world)
    page = world.get(f"{ROUTE}?limit=1", token=tokens["app"])
    cursor = page.payload["next_cursor"]
    assert cursor

    # 换过滤条件
    switched = world.get(f"{ROUTE}?limit=1&kind=agent&cursor={cursor}", token=tokens["app"])
    assert switched.status == 400 and switched.payload["code"] == "invalid_cursor"
    # 换调用者（同样持 scope 的另一个 app）
    other = world.get(f"{ROUTE}?limit=1&cursor={cursor}", token=tokens["app2"])
    assert other.status == 400 and other.payload["code"] == "invalid_cursor"
    # 跨路由复用（项目枚举的游标）
    world.add_member(HUMAN, "owner", project_id=PRJ, granted_at_ms=1_700_000_000_000)
    world.add_member(AGENT, "reporter", project_id=PRJ, granted_at_ms=1_700_000_000_001)
    project_page = world.get(f"/v1/projects/{PRJ}/identities?limit=1", token=tokens["human"])
    assert project_page.status == 200 and project_page.payload["next_cursor"]
    crossed = world.get(
        f"{ROUTE}?limit=1&cursor={project_page.payload['next_cursor']}", token=tokens["app"]
    )
    assert crossed.status == 400 and crossed.payload["code"] == "invalid_cursor"
    # 篡改串
    tampered = world.get(f"{ROUTE}?limit=1&cursor={cursor[:-2]}xx", token=tokens["app"])
    assert tampered.status == 400 and tampered.payload["code"] == "invalid_cursor"


# ── 4. 投影形状 / 写方法 ───────────────────────────────────────────────


def test_item_shape_equals_the_detail_projection(world):
    tokens = _seed(world)
    listing = world.get(ROUTE, token=tokens["app"])
    assert listing.status == 200
    by_uid = {item["uid"]: item for item in listing.payload["items"]}
    detail = world.get(f"/v1/identities/{AGENT}", token=tokens["app"])
    assert detail.status == 200, detail.payload
    assert by_uid[AGENT] == detail.payload


def test_write_methods_are_405_read_only(world):
    tokens = _seed(world)
    # 0.9.1 · #593 · M2 起 ``POST /v1/identities`` 是已实现的「身份开通」路由，
    # 不再走只读 405；PUT / PATCH / DELETE 仍是只读路由 ⇒ 405 read_only。
    for method in ("PUT", "PATCH", "DELETE"):
        response = _call(world, method, ROUTE, token=tokens["app"], body={})
        assert response.status == 405, (method, response.payload)
        assert response.payload["details"] == {
            "reason": "method_not_allowed",
            "method": method,
            "read_only": True,
        }
    # POST 现在是身份开通端点：app 凭据被 403 kind_not_human 拒（不是 405）
    post = _call(world, "POST", ROUTE, token=tokens["app"], body={"kind": "agent"})
    assert post.status == 403, post.payload
    assert post.payload["details"]["reason"] == "kind_not_human"


def test_lookup_and_detail_routes_are_not_swallowed_by_the_directory(world):
    tokens = _seed(world)
    lookup = world.get("/v1/identities/lookup?issuer=x&tenant=y&subject=z", token=tokens["human"])
    assert lookup.status != 404, lookup.payload
    detail = world.get(f"/v1/identities/{AGENT}", token=tokens["human"])
    assert detail.status == 200 and detail.payload["uid"] == AGENT


# ── 5. 契约账本 ───────────────────────────────────────────────────────


def test_contract_ledger_has_the_directory_operation():
    from shepherd.api import app as app_module

    operation = f"GET {ROUTE}"
    assert operation in app_module.contract_operations()
    assert operation in app_module.served_operations()
    assert operation in app_module.routed_operations()
    assert operation not in app_module.pending_operations()
    assert operation not in app_module.implemented_write_operations()
    # 契约操作总数 196 → 197 → 198 → 199 → 200 → 201 → 203（0.8.2 · #541 拒绝审计读面 +
    # #511 M1/M2 策略克隆与重绑 + 0.8.3 · #434 M1 late-verdicts 端点 + 0.9.1 · #593
    # M2 POST /v1/identities 身份开通 + M3 owner key 铸造 / 重置两个端点）
    assert len(app_module.contract_operations()) == 203

    document = yaml.safe_load(app_module.contract_path().read_text(encoding="utf-8"))
    spec = document["paths"][ROUTE]["get"]
    names = {p.get("name") for p in spec["parameters"] if "name" in p}
    refs = {p["$ref"].rsplit("/", 1)[-1] for p in spec["parameters"] if "$ref" in p}
    assert names == {"kind", "status"}
    assert refs == {"Cursor", "Limit"}
    assert "project_id" not in names

    page = document["components"]["schemas"]["IdentityDirectoryPage"]
    assert page["properties"]["items"]["items"]["$ref"].endswith("/IdentityProjection")
    assert "next_cursor" in page["properties"]
    projection = document["components"]["schemas"]["IdentityProjection"]
    assert "last_seen_at_ms" in projection["properties"]
    assert "last_seen_at_ms" in projection["required"]
    # 0.7.2 的「恒不带 last_seen_at」措辞已翻过来
    project_item = document["components"]["schemas"]["ProjectIdentity"]["allOf"][1]
    assert "恒不带" not in project_item["description"]
