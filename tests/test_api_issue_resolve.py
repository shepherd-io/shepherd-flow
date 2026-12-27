"""0.7.2 · Issue 按 ID 批量解析读面（消除逐条 ``GET /v1/issues/{issueId}`` 的 N+1）。

真源：``docs/contracts/api-v1.yaml``（``POST /v1/issues/resolve``、
``IssueResolveResult``）+ ``docs/design/api-and-state-integrity.md`` §7.9。

本文件覆盖（定向，不跑全量）：

1. 投影与 ``GET /v1/projects/{projectId}/issues`` 列表**逐项相同**（不含 content，
   默认不带 fields），顺序 / 去重按首次出现；
2. 跨项目混合结果每条带 ``project_id``；非成员项目的 Issue 进 ``missing_ids``；
3. ``missing_ids`` 覆盖不存在 / 不可见 / 无权限 / 已软删，不区分；
4. 校验：空数组 / 缺字段 / 非数组 / 超 200 / 非法项 / 未知字段 / 非法 include /
   未知 query / 畸形 JSON / 未认证；
5. ``include=fields`` 与列表同源（只含已选且对调用者可见、且有值的字段）；
6. N+1 检查：SQL 次数不随条数增长，主查询 ``s.id IN (...)`` 一条带可见性过滤；
7. 只读：请求前后 flow.db 摘要不变；
8. 契约与实现位一致。
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from itertools import count
from typing import Any

import pytest
import yaml
from _api_world import World

from shepherd.api import app as app_module

PRJ = "prj-1"
PRJ2 = "prj-2"
RESOLVE = "/v1/issues/resolve"
MAX = app_module.ISSUE_RESOLVE_MAX

_SEQ = count(1)


@pytest.fixture()
def world(tmp_path, monkeypatch):
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(tmp_path / "absent-identity.db"))
    w = World(tmp_path)
    try:
        yield w
    finally:
        w.close()


def _token(world: World, uid: str = "uid-a", *, role: str = "developer", project_id: str = PRJ) -> str:
    token = world.mint(uid, label="box-a")
    world.add_member(uid, role, project_id=project_id)
    return token


def _post(
    world: World,
    target: str,
    body: Any = None,
    *,
    token: str | None = None,
    raw: bytes | None = None,
    headers: dict[str, str] | None = None,
    method: str = "POST",
):
    merged: dict[str, str] = dict(headers or {})
    if token is not None:
        merged["Authorization"] = f"Bearer {token}"
    if raw is not None:
        payload = raw
    elif body is None:
        payload = b""
    else:
        payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
    if payload and "Content-Type" not in merged:
        merged["Content-Type"] = "application/json"
    return world.app.handle(method, target, merged, payload)


def _resolve(world: World, token: str | None, ids: list[str], *, include: str | None = None):
    body: dict[str, Any] = {"issue_ids": ids}
    if include is not None:
        body["include"] = include
    return _post(world, RESOLVE, body, token=token)


def _raw(world: World, sql: str, params: tuple[Any, ...] = ()) -> list[sqlite3.Row]:
    conn = sqlite3.connect(world.db_path)
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute(sql, params).fetchall()
    finally:
        conn.close()


def _sha256(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


# ── 1. 投影与列表逐项相同 + 顺序 / 去重 ─────────────────────────────────────


def test_resolve_matches_list_projection_and_preserves_first_seen_order(world: World) -> None:
    token = _token(world)
    world.add_story("iss-1", PRJ, title="一", status="open")
    world.add_story("iss-2", PRJ, title="二", status="in_progress")
    world.add_story("iss-3", PRJ, title="三", status="closed")

    response = _resolve(world, token, ["iss-3", "iss-1", "iss-2", "iss-1", "iss-3"])

    assert response.status == 200, response.payload
    payload = response.payload
    assert [item["id"] for item in payload["items"]] == ["iss-3", "iss-1", "iss-2"]
    assert payload["missing_ids"] == []

    listed = world.get(f"/v1/projects/{PRJ}/issues?limit=50", token=token)
    assert listed.status == 200, listed.payload
    by_id = {item["id"]: item for item in listed.payload["items"]}
    for item in payload["items"]:
        assert item == by_id[item["id"]], item["id"]
        assert "content" not in item
        assert "fields" not in item


def test_content_is_never_returned_even_when_present(world: World) -> None:
    token = _token(world)
    world.add_story("iss-1", PRJ)
    conn = sqlite3.connect(world.db_path)
    try:
        conn.execute("UPDATE issues SET content = '长正文' WHERE id = 'iss-1'")
        conn.commit()
    finally:
        conn.close()

    response = _resolve(world, token, ["iss-1"])
    assert response.status == 200, response.payload
    assert "content" not in response.payload["items"][0]

    detail = world.get("/v1/issues/iss-1", token=token)
    assert detail.payload["content"] == "长正文"


# ── 2. 跨项目混合结果 ────────────────────────────────────────────────────────


def test_cross_project_results_carry_project_id(world: World) -> None:
    world.add_project(PRJ)
    world.add_project(PRJ2)
    token = _token(world)
    world.add_member("uid-a", "developer", project_id=PRJ2)
    world.add_story("iss-a", PRJ)
    world.add_story("iss-b", PRJ2)

    response = _resolve(world, token, ["iss-b", "iss-a"])

    assert response.status == 200, response.payload
    assert [(item["id"], item["project_id"]) for item in response.payload["items"]] == [
        ("iss-b", PRJ2),
        ("iss-a", PRJ),
    ]
    assert response.payload["missing_ids"] == []


def test_non_member_project_issue_lands_in_missing_ids(world: World) -> None:
    world.add_project(PRJ)
    world.add_project(PRJ2)
    token = _token(world)
    world.add_story("iss-a", PRJ)
    world.add_story("iss-b", PRJ2)

    response = _resolve(world, token, ["iss-a", "iss-b"])

    assert response.status == 200, response.payload
    assert [item["id"] for item in response.payload["items"]] == ["iss-a"]
    assert response.payload["missing_ids"] == ["iss-b"]


# ── 3. missing_ids：不存在 / 不可见 / 无权限 / 已软删不区分 ──────────────────


def test_missing_ids_cover_ghost_invisible_revoked_and_deleted(world: World) -> None:
    world.add_project(PRJ)
    world.add_project(PRJ2)
    world.add_project("prj-3")
    token = _token(world)
    world.add_story("iss-ok", PRJ)
    world.add_story("iss-deleted", PRJ)
    world.add_story("iss-other", PRJ2)
    world.add_story("iss-revoked", "prj-3")
    world.add_member("uid-a", "developer", project_id="prj-3", revoked=True)
    conn = sqlite3.connect(world.db_path)
    try:
        conn.execute("UPDATE issues SET deleted_at_ms = 1700000000000 WHERE id = 'iss-deleted'")
        conn.commit()
    finally:
        conn.close()

    response = _resolve(
        world,
        token,
        ["iss-ok", "iss-deleted", "iss-other", "iss-ghost", "iss-revoked"],
    )

    assert response.status == 200, response.payload
    assert [item["id"] for item in response.payload["items"]] == ["iss-ok"]
    assert response.payload["missing_ids"] == [
        "iss-deleted",
        "iss-other",
        "iss-ghost",
        "iss-revoked",
    ]


def test_items_and_missing_are_disjoint_and_cover_the_request(world: World) -> None:
    token = _token(world)
    world.add_story("iss-1", PRJ)
    world.add_story("iss-2", PRJ)

    response = _resolve(world, token, ["iss-2", "ghost", "iss-1", "iss-2"])

    assert response.status == 200, response.payload
    items = [item["id"] for item in response.payload["items"]]
    missing = response.payload["missing_ids"]
    assert set(items) & set(missing) == set()
    assert set(items) | set(missing) == {"iss-1", "iss-2", "ghost"}


# ── 4. 校验 ─────────────────────────────────────────────────────────────────


def test_unauthenticated_is_401(world: World) -> None:
    response = _resolve(world, None, ["iss-1"])
    assert response.status == 401, response.payload


def test_validation_rejects_bad_shapes(world: World) -> None:
    token = _token(world)

    empty = _resolve(world, token, [])
    assert empty.status == 400, empty.payload
    assert empty.payload["code"] == "invalid_argument"
    assert empty.payload["details"]["reason"] == "issue_ids_required"

    missing = _post(world, RESOLVE, {}, token=token)
    assert missing.status == 400 and missing.payload["details"]["reason"] == "issue_ids_required"

    not_list = _post(world, RESOLVE, {"issue_ids": "iss-1"}, token=token)
    assert not_list.status == 400
    assert not_list.payload["details"]["reason"] == "issue_ids_required"

    bad_item = _post(world, RESOLVE, {"issue_ids": ["iss-1", 3]}, token=token)
    assert bad_item.status == 400
    assert bad_item.payload["details"]["reason"] == "issue_id_invalid"

    blank_item = _post(world, RESOLVE, {"issue_ids": ["   "]}, token=token)
    assert blank_item.status == 400
    assert blank_item.payload["details"]["reason"] == "issue_id_invalid"

    too_many = _resolve(world, token, [f"iss-{i}" for i in range(MAX + 1)])
    assert too_many.status == 400, too_many.payload
    assert too_many.payload["details"]["reason"] == "issue_ids_too_many"
    assert too_many.payload["details"]["max"] == MAX

    unknown = _post(world, RESOLVE, {"issue_ids": ["iss-1"], "extra": True}, token=token)
    assert unknown.status == 400
    assert unknown.payload["details"] == {"reason": "unknown_body_field", "field": "extra"}

    bad_include = _post(world, RESOLVE, {"issue_ids": ["iss-1"], "include": "content"}, token=token)
    assert bad_include.status == 400
    assert bad_include.payload["details"]["reason"] == "invalid_include"

    not_object = _post(world, RESOLVE, ["iss-1"], token=token)
    assert not_object.status == 400
    assert not_object.payload["details"]["reason"] == "json_body_not_object"

    malformed = _post(world, RESOLVE, raw=b"{not json", token=token)
    assert malformed.status == 400
    assert malformed.payload["details"]["reason"] == "malformed_json_body"

    unknown_query = _post(world, f"{RESOLVE}?limit=1", {"issue_ids": ["iss-1"]}, token=token)
    assert unknown_query.status == 400
    assert unknown_query.payload["details"]["reason"] == "unknown_parameter"


def test_max_boundary_is_accepted_and_deduplicated(world: World) -> None:
    token = _token(world)
    ids = [f"iss-{i}" for i in range(MAX)]
    response = _resolve(world, token, ids)
    assert response.status == 200, response.payload
    assert response.payload["items"] == []
    assert response.payload["missing_ids"] == ids


# ── 5. include=fields 与列表同源（可见性 / 未选择 / 无值）────────────────────


def _create_field(
    world: World,
    token: str,
    *,
    key: str,
    visibility: str = "project",
) -> None:
    response = _post(
        world,
        "/v1/custom-fields",
        {
            "key": key,
            "label": f"label-{key}",
            "value_type": "string",
            "applies_to": "both",
            "required_at": "none",
            "visibility": visibility,
            "reason": "test field",
        },
        token=token,
        headers={
            "If-Match": '"rev=0"',
            "Idempotency-Key": f"resolve-field-{next(_SEQ)}",
        },
    )
    assert response.status == 201, response.payload


def _select_fields(world: World, token: str, keys: list[str]) -> None:
    response = _post(
        world,
        f"/v1/projects/{PRJ}/fields/selection",
        {"mode": "selected", "field_keys": keys, "reason": "enable for test"},
        token=token,
        headers={
            "If-Match": '"rev=0"',
            "Idempotency-Key": f"resolve-sel-{next(_SEQ)}",
        },
        method="PUT",
    )
    assert response.status == 200, response.payload


def test_include_fields_matches_list_visibility_semantics(world: World) -> None:
    world.add_project(PRJ, project_key="RSV")
    tokens = {
        "owner": world.mint("uid-owner", label="owner"),
        "developer": world.mint("uid-dev", label="dev"),
    }
    world.add_member("uid-owner", "owner", project_id=PRJ)
    world.add_member("uid-dev", "developer", project_id=PRJ)
    _create_field(world, tokens["owner"], key="severity")
    _create_field(world, tokens["owner"], key="budget", visibility="managers")
    _create_field(world, tokens["owner"], key="unused")
    _select_fields(world, tokens["owner"], ["severity", "budget", "unused"])
    world.add_story("iss-1", PRJ)

    patched = world.app.handle(
        "PATCH",
        "/v1/issues/iss-1/fields",
        {
            "Authorization": f"Bearer {tokens['owner']}",
            "Content-Type": "application/json",
            "Idempotency-Key": f"resolve-patch-{next(_SEQ)}",
        },
        json.dumps({"values": {"severity": "high", "budget": "42"}}).encode("utf-8"),
    )
    assert patched.status == 200, patched.payload

    # 默认不带 fields（即使项目已选自定义字段）
    plain = _resolve(world, tokens["developer"], ["iss-1"])
    assert plain.status == 200, plain.payload
    assert "fields" not in plain.payload["items"][0]

    # developer：只看到 project 可见且已选、有值的 severity；managers 隐藏 / 未选缺失
    dev = _resolve(world, tokens["developer"], ["iss-1"], include="fields")
    assert dev.status == 200, dev.payload
    assert dev.payload["items"][0]["fields"] == {"severity": "high"}

    # 与列表 include=fields 同源
    listed = world.get(f"/v1/projects/{PRJ}/issues?include=fields", token=tokens["developer"])
    assert listed.status == 200, listed.payload
    assert listed.payload["items"][0]["fields"] == {"severity": "high"}

    owner = _resolve(world, tokens["owner"], ["iss-1"], include="fields")
    assert owner.status == 200, owner.payload
    assert owner.payload["items"][0]["fields"] == {"severity": "high", "budget": "42"}


# ── 6. N+1 检查：查询次数不随条数增长 ────────────────────────────────────────


def test_queries_do_not_grow_with_issue_count(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    token = _token(world)
    world.add_story("iss-one", PRJ)
    big = [f"iss-big-{index}" for index in range(5)]
    for issue_id in big:
        world.add_story(issue_id, PRJ)

    calls: list[str] = []

    class _CountingConn:
        def __init__(self, real: sqlite3.Connection) -> None:
            self._real = real

        def execute(self, sql: str, *args: Any, **kwargs: Any):
            calls.append(str(sql))
            return self._real.execute(sql, *args, **kwargs)

        def __getattr__(self, name: str):
            return getattr(self._real, name)

    real_connect = app_module.db_access.connect_readonly

    def fake_connect(path: str | None):
        conn, readonly = real_connect(path)
        return (_CountingConn(conn) if conn is not None else None), readonly

    monkeypatch.setattr(app_module.db_access, "connect_readonly", fake_connect)

    # 预热（首个请求会填静态内省 / 策略缓存）
    assert _resolve(world, token, ["iss-one"]).status == 200
    assert _resolve(world, token, big).status == 200

    calls.clear()
    one = _resolve(world, token, ["iss-one"])
    assert one.status == 200, one.payload
    one_calls = list(calls)

    calls.clear()
    five = _resolve(world, token, big)
    assert five.status == 200, five.payload
    five_calls = list(calls)

    assert len(one_calls) == len(five_calls), (one_calls, five_calls)

    main_sql = [sql for sql in five_calls if "FROM issues s" in sql]
    assert len(main_sql) == 1, main_sql
    assert "s.id IN (?,?,?,?,?)" in main_sql[0]
    assert "project_members" in main_sql[0]
    assert "iss-big-0" not in main_sql[0]
    # 没有任何「按单条 Issue 查一次」的形状（主查 / 门禁 / 结果 / 账户 全部批量）
    for sql in five_calls:
        assert "s.id = ?" not in sql
        assert "issue_id = ?" not in sql
        assert "uid = ?" not in sql or "pm.uid = ?" in sql or "project_members" in sql

    one_main = [sql for sql in one_calls if "FROM issues s" in sql]
    assert len(one_main) == 1 and "s.id IN (?)" in one_main[0]


# ── 7. 只读：不写库 ─────────────────────────────────────────────────────────


def test_resolve_does_not_change_the_database(world: World) -> None:
    token = _token(world)
    world.add_story("iss-1", PRJ)

    before = _sha256(world.db_path)
    response = _resolve(world, token, ["iss-1", "iss-ghost"])
    after = _sha256(world.db_path)

    assert response.status == 200, response.payload
    assert before == after


# ── 8. 契约与实现位 ─────────────────────────────────────────────────────────


def test_contract_and_implementation_agree_on_the_new_operation() -> None:
    operation = "POST /v1/issues/resolve"
    assert operation in app_module.contract_operations()
    assert operation in app_module.served_operations()
    assert operation in app_module.routed_operations()
    assert operation not in app_module.pending_operations()
    assert operation not in app_module.implemented_write_operations()

    document = yaml.safe_load(app_module.contract_path().read_text(encoding="utf-8"))
    spec = document["paths"][RESOLVE]["post"]
    body = spec["requestBody"]["content"]["application/json"]["schema"]
    assert body["required"] == ["issue_ids"]
    assert set(body["properties"]) == {"issue_ids", "include"}
    assert body["properties"]["issue_ids"]["maxItems"] == MAX
    assert body["properties"]["issue_ids"]["minItems"] == 1
    result = document["components"]["schemas"]["IssueResolveResult"]
    assert set(result["required"]) == {"items", "missing_ids"}
    assert result["properties"]["items"]["items"]["$ref"] == "#/components/schemas/Issue"
