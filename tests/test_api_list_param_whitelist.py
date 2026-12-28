"""0.7.2 · 端点级列表参数白名单 + Issue 列表 ``business_line_key`` 过滤回归（HTTP 路由级）。

真源：``docs/contracts/api-v1.yaml``；``docs/design/business-line.md`` §4.4。

背景（回归）：``_paging_params`` 曾把 ``status`` / ``type`` / ``target_version_id`` 放进
**全局**公共白名单 —— 结果两头都错：

- Issue 列表（``GET /v1/projects/{projectId}/issues``）的契约声明了 ``business_line_key``，
  但白名单里没有它 ⇒ 带过滤就 400 ``invalid_argument`` / ``unknown_parameter``；
- 项目列表 / 成员列表的契约只声明 ``cursor`` / ``limit``，却能静默吞下
  ``status`` / ``type`` / ``target_version_id``（静默忽略等于偷偷支持）。

修法：公共层只剩 ``limit`` / ``cursor``，其余参数由端点自己声明。

断言逐条：

1. ``business_line_key`` 命中过滤（只返回匹配项）、空值 = 不过滤；
2. 该过滤进 cursor scope：同过滤下一页可翻、换过滤条件后旧 cursor ⇒ 400 ``invalid_cursor``；
3. 端点未声明的参数一律 400 ``invalid_argument`` / ``unknown_parameter``
   （projects ``?status=x``、members ``?business_line_key=x``、issues ``?foo=bar``）；
4. ``include=fields`` / ``field.*`` / ``sort`` 的既有路由行为不回归；
5. 契约里已声明的 Issue 列表参数（``status`` / ``type`` / ``target_version_id``）照旧可用。
"""

from __future__ import annotations

import json
import sqlite3
from urllib.parse import urlencode

import _flow_foundation_db as fx  # noqa: F401  (与其它 API 测试同一引导)
import pytest
from _api_world import World

PRJ = "prj-wl"
OTHER_PRJ = "prj-wl-other"
OWNER = "uid-wl-owner"
MAINT = "uid-wl-maint"
DEV = "uid-wl-dev"

# 后台业务线定义（``business_line.load_all()``）：包内 L1 只带这一条（ops-check）。
BL_OPS = "ops-check"


@pytest.fixture()
def world(tmp_path, monkeypatch):
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(tmp_path / "absent-identity.db"))
    w = World(tmp_path)
    try:
        w.add_project(PRJ, name="白名单项目", project_key="WLST")
        w.add_project(OTHER_PRJ, name="另一个项目", project_key="WLOT")
        w.add_member(OWNER, "owner", project_id=PRJ)
        w.add_member(MAINT, "maintainer", project_id=PRJ)
        w.add_member(DEV, "developer", project_id=PRJ)
        w.add_member(OWNER, "owner", project_id=OTHER_PRJ)
        for uid, kind in ((OWNER, "human"), (MAINT, "human"), (DEV, "human")):
            w.add_account(uid, kind=kind, status="active")
        yield w
    finally:
        w.close()


def _token(world: World, uid: str) -> str:
    return world.mint(uid, kind="human", label=uid)


def _call(
    world: World,
    method: str,
    target: str,
    *,
    token: str | None = None,
    body: dict | None = None,
    rev: int | None = None,
    key: str | None = None,
):
    headers: dict[str, str] = {}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    if rev is not None:
        headers["If-Match"] = f'"rev={rev}"'
    if key is not None:
        headers["Idempotency-Key"] = key
    payload = b"" if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
    if payload:
        headers["Content-Type"] = "application/json"
    return world.app.handle(method, target, headers, payload)


def _seed_issues(world: World, token: str) -> dict[str, str]:
    """三条 Issue：两条 ops-check、一条未分类（全部按 HTTP 写入）。"""
    out: dict[str, str] = {}
    for name, title, line in (
        ("ops-a", "运维检查 A", BL_OPS),
        ("ops-b", "运维检查 B", BL_OPS),
        ("none", "未分类", None),
    ):
        body: dict = {"title": title, "type": "story"}
        if line is not None:
            body["business_line_key"] = line
        response = _call(
            world, "POST", f"/v1/projects/{PRJ}/issues", token=token, body=body,
            key=f"wl-issue-{name}",
        )
        assert response.status == 201, response.payload
        out[name] = response.payload["issue_id"]
    return out


def _list(world: World, token: str, params: list[tuple[str, str]] | None = None,
          *, path_project: str = PRJ):
    query = urlencode(params or [], doseq=True)
    target = f"/v1/projects/{path_project}/issues" + (f"?{query}" if query else "")
    return _call(world, "GET", target, token=token)


def _ids(response) -> list[str]:
    assert response.status == 200, response.payload
    return [item["id"] for item in response.payload["items"]]


def _error(response) -> tuple[str, dict]:
    assert response.status == 400, response.payload
    return response.payload["code"], response.payload.get("details", {})


# ── 1. business_line_key：命中过滤 / 空值不过滤 ────────────────────────────


def test_business_line_key_filters_issue_list_at_route_level(world: World):
    token = _token(world, OWNER)
    issues = _seed_issues(world, token)

    all_ids = _ids(_list(world, token))
    assert len(all_ids) == 3
    ops_ids = _ids(_list(world, token, [("business_line_key", BL_OPS)]))
    assert set(ops_ids) == {issues["ops-a"], issues["ops-b"]}
    # 未分类那条不在 ops-check 里（过滤是真过滤，不是整表照抄）
    assert issues["none"] not in ops_ids


def test_empty_business_line_key_means_no_filter(world: World):
    token = _token(world, OWNER)
    issues = _seed_issues(world, token)

    assert set(_ids(_list(world, token, [("business_line_key", "")]))) == set(issues.values())


def test_business_line_filter_combines_with_status_and_type(world: World):
    token = _token(world, OWNER)
    issues = _seed_issues(world, token)

    # ops-check 的两条都是 story / open
    hit = _ids(
        _list(
            world, token,
            [("business_line_key", BL_OPS), ("status", "open"), ("type", "story")],
        )
    )
    assert set(hit) == {issues["ops-a"], issues["ops-b"]}
    miss = _ids(
        _list(world, token, [("business_line_key", BL_OPS), ("type", "bug")])
    )
    assert miss == []


# ── 2. 过滤进 cursor scope：同过滤可翻页，换过滤条件旧 cursor 400 ─────────────


def test_business_line_filter_paginates_within_same_filter(world: World):
    token = _token(world, OWNER)
    issues = _seed_issues(world, token)

    first = _list(world, token, [("business_line_key", BL_OPS), ("limit", "1")])
    assert first.status == 200, first.payload
    page1 = [item["id"] for item in first.payload["items"]]
    assert len(page1) == 1 and page1[0] in {issues["ops-a"], issues["ops-b"]}
    cursor = first.payload.get("next_cursor")
    assert cursor, first.payload

    second = _list(
        world, token, [("business_line_key", BL_OPS), ("limit", "1"), ("cursor", cursor)]
    )
    page2 = [item["id"] for item in second.payload["items"]]
    assert second.status == 200, second.payload
    assert len(page2) == 1 and page2[0] != page1[0]
    assert set(page1 + page2) == {issues["ops-a"], issues["ops-b"]}


def test_cursor_from_business_line_filter_is_rejected_for_other_filter(world: World):
    token = _token(world, OWNER)
    _seed_issues(world, token)

    first = _list(world, token, [("business_line_key", BL_OPS), ("limit", "1")])
    assert first.status == 200, first.payload
    cursor = first.payload["next_cursor"]

    for params in (
        [("cursor", cursor)],  # 去掉 business_line_key（空值 = 不过滤，scope 不同）
        [("business_line_key", ""), ("cursor", cursor)],
        [("business_line_key", BL_OPS), ("status", "open"), ("cursor", cursor)],
    ):
        code, details = _error(_list(world, token, params))
        assert code == "invalid_cursor", details


def test_cursor_from_unfiltered_list_is_rejected_after_adding_business_line_filter(world: World):
    """反方向同一条规矩：不带分类翻的页，不能在加了分类过滤后接着翻。"""
    token = _token(world, OWNER)
    _seed_issues(world, token)

    first = _list(world, token, [("limit", "1")])
    assert first.status == 200, first.payload
    cursor = first.payload["next_cursor"]
    assert cursor, first.payload

    code, details = _error(
        _list(world, token, [("business_line_key", BL_OPS), ("cursor", cursor)])
    )
    assert code == "invalid_cursor", details


# ── 3. 未声明的参数一律 400（端点级白名单）─────────────────────────────────


def test_projects_list_rejects_params_only_issue_list_declares(world: World):
    token = _token(world, OWNER)
    for name, value in (
        ("status", "open"),
        ("type", "bug"),
        ("target_version_id", "v1"),
        ("business_line_key", BL_OPS),
        ("sprint_id", "spr-1"),
        ("parent_issue_id", "story-1"),
        ("include", "fields"),
        ("sort", "-field.x"),
        ("foo", "bar"),
    ):
        response = _call(world, "GET", f"/v1/projects?{name}={value}", token=token)
        code, details = _error(response)
        assert code == "invalid_argument", details
        assert details["param"] == name
        # 公共层的 limit / cursor 仍是合法参数
    assert _call(world, "GET", "/v1/projects?limit=5", token=token).status == 200


def test_members_list_rejects_issue_list_params(world: World):
    token = _token(world, OWNER)
    for name, value in (
        ("business_line_key", BL_OPS),
        ("sprint_id", "spr-1"),
        ("parent_issue_id", "story-1"),
        ("status", "open"),
        ("type", "bug"),
        ("target_version_id", "v1"),
        ("include", "fields"),
        ("sort", "-field.x"),
    ):
        response = _call(world, "GET", f"/v1/projects/{PRJ}/members?{name}={value}", token=token)
        code, details = _error(response)
        assert code == "invalid_argument", details
        assert details["param"] == name
    assert _call(world, "GET", f"/v1/projects/{PRJ}/members?limit=5", token=token).status == 200


def test_issue_list_still_rejects_undeclared_params(world: World):
    token = _token(world, OWNER)
    _seed_issues(world, token)

    code, details = _error(_list(world, token, [("foo", "bar")]))
    assert code == "invalid_argument"
    assert details["reason"] == "unknown_parameter" and details["param"] == "foo"

    # offset 照旧 offset_not_supported
    code, details = _error(_list(world, token, [("offset", "10")]))
    assert code == "offset_not_supported"


# ── 4. M3 / M5 既有路由行为不回归 ──────────────────────────────────────────


def test_include_fields_still_works_on_issue_list(world: World):
    token = _token(world, OWNER)
    issues = _seed_issues(world, token)

    response = _list(world, token, [("include", "fields")])
    assert response.status == 200, response.payload
    items = {item["id"]: item for item in response.payload["items"]}
    assert set(items) == set(issues.values())
    assert all("fields" in item for item in items.values())

    code, details = _error(_list(world, token, [("include", "bogus")]))
    assert code == "invalid_argument" and details["reason"] == "invalid_include"


def test_field_prefix_and_sort_still_route_to_field_validator(world: World):
    token = _token(world, OWNER)
    _seed_issues(world, token)

    # 未知字段 key ⇒ 字段过滤器的稳定 400（不是 unknown_parameter）
    code, details = _error(_list(world, token, [("field.missing", "x")]))
    assert code in {"unknown_field", "field_not_selected_in_project"}, details

    # sort 仍被接受并由字段层校验（未选字段 ⇒ 稳定 400）
    code, details = _error(_list(world, token, [("sort", "-field.missing")]))
    assert code in {"unknown_field", "field_not_selected_in_project"}, details
