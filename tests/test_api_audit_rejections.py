"""业务 4xx 拒绝审计的**读面与清理**（0.8.2 · #541）。

设计 · Design: ``docs/design/issue-assigned-and-request-audit.md`` §2.6 / §五 5.2（9–13）。

读面：``GET /v1/projects/{projectId}/audit/rejections``（项目 maintainer / owner，
``audit:read``）；非成员 / 项目不存在 ⇒ 404 不泄露存在性；成员角色不足 ⇒ 403
``forbidden_role``；两者都落 ``read.denied``。行落在独立库 ``api_audit.db`` 的
``api_rejections`` 表（可 TTL / 行上限清理），与 ``domain_events`` 分开。

机器约束：定向测试，不起 gateway、不跑全量。
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any

import pytest
from _api_world import World

from shepherd.api import audit as audit_sink

PRJ = "prj-a"
OTHER_PRJ = "prj-b"
STORY = "story-a"
PHASE = "phase-a1"
TASK = "task-a1"
AUD = "/v1/projects/prj-a/audit/rejections"
OP = "GET /v1/projects/{projectId}/audit/rejections"

NOW = 1_800_000_000_000


@pytest.fixture()
def world(tmp_path, monkeypatch):
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(tmp_path / "absent-identity.db"))
    w = World(tmp_path)
    try:
        yield w
    finally:
        w.close()


def _project(world: World) -> None:
    world.add_project(PRJ)
    world.add_project(OTHER_PRJ)
    world.add_story(STORY, PRJ)
    world.add_phase(PHASE, STORY)
    world.add_task(TASK, phase_id=PHASE, story_id=STORY)


def _mint(world: World, uid: str, *, owner: str, role: str | None = None) -> str:
    token = world.mint(uid, label=uid)
    world.add_account(uid, owner_uid=owner)
    if role is not None:
        world.add_member(uid, role, project_id=PRJ)
    return token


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


def _seed(
    world: World,
    *,
    n: int = 1,
    project_id: str = PRJ,
    code: str = "already_claimed",
    actor_uid: str = "uid-a",
    resource_type: str = "task",
    resource_id: str = TASK,
    request_id: str = "req-seed",
    occurred_at_ms: int = NOW,
) -> None:
    """直接写账本（不经过 HTTP），用于过滤 / 分页 / 清理的确定性断言。"""
    for i in range(n):
        audit_sink.insert_rejection(
            occurred_at_ms=occurred_at_ms + i,
            request_id=f"{request_id}-{i}",
            method="POST",
            endpoint="/v1/tasks/{taskId}/claims",
            operation="claim_task",
            actor_uid=actor_uid,
            actor_agent="agent",
            project_id=project_id,
            resource_type=resource_type,
            resource_id=resource_id,
            response_status=409,
            code=code,
            level="",
            details={"reason": "seed", "expected_revision": 3},
            path=world.audit_path,
        )


def _rows(world: World, table: str = "api_rejections") -> list[dict[str, Any]]:
    conn = sqlite3.connect(world.audit_path)
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute(f"SELECT * FROM {table} ORDER BY id").fetchall()]
    except sqlite3.OperationalError:
        return []
    finally:
        conn.close()


def _events(world: World) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for row in world.audit_events():
        item = dict(row)
        item["payload"] = json.loads(item.get("payload_json") or "{}")
        rows.append(item)
    return rows


# ── ① 权限：maintainer 200 / developer 403 / 非成员 404 / 无凭据 401 ──────

def test_maintainer_reads_and_developer_is_403(world: World) -> None:
    _project(world)
    _seed(world)
    maintainer = _mint(world, "uid-maint", owner="human-h1", role="maintainer")
    developer = _mint(world, "uid-dev", owner="human-h2", role="developer")

    ok = _call(world, "GET", AUD, token=maintainer)
    assert ok.status == 200, ok.payload
    assert len(ok.payload["items"]) == 1, ok.payload
    item = ok.payload["items"][0]
    assert item["code"] == "already_claimed"
    assert item["details"] == {"reason": "seed", "expected_revision": 3}
    assert ok.payload["next_cursor"] is None

    denied = _call(world, "GET", AUD, token=developer)
    assert denied.status == 403, denied.payload
    assert denied.payload["code"] == "forbidden_role", denied.payload
    assert denied.payload["details"]["failed_level"] == "project_authorized"
    # 读侧拒绝落 domain_events（read.denied），**不**进 api_rejections
    events = [e for e in _events(world) if e["action"] == "read.denied"]
    assert len(events) == 1, events
    assert events[0]["project_id"] == PRJ
    assert len(_rows(world)) == 1


def test_outsider_is_404_and_unauth_is_401_without_extra_rows(world: World) -> None:
    _project(world)
    _seed(world)
    outsider = _mint(world, "uid-outsider", owner="human-h3")

    hidden = _call(world, "GET", AUD, token=outsider)
    assert hidden.status == 404, hidden.payload
    assert hidden.payload["code"] == "project_not_found", hidden.payload
    assert hidden.payload["details"] == {"reason": "not_visible"}
    assert [e["action"] for e in _events(world)] == ["read.denied"]

    unauth = _call(world, "GET", AUD, token=None)
    assert unauth.status == 401, unauth.payload
    # 401 没有审计主体：domain_events 与 api_rejections 都不该多行
    assert [e["action"] for e in _events(world)] == ["read.denied"]
    assert len(_rows(world)) == 1


# ── ② 端到端：真实 409 用 X-Request-Id 反查得到 ───────────────────────────

def test_real_409_is_lookup_able_by_request_id(world: World) -> None:
    _project(world)
    dev = _mint(world, "uid-dev", owner="human-h1", role="developer")
    maint = _mint(world, "uid-maint", owner="human-h2", role="maintainer")

    first = _call(
        world, "POST", f"/v1/tasks/{TASK}/claims", token=dev, body={"lease_seconds": 120}
    )
    assert first.status == 201, first.payload
    second = _call(
        world,
        "POST",
        f"/v1/tasks/{TASK}/claims",
        token=dev,
        body={"lease_seconds": 120},
        headers={"X-Request-Id": "req-lookup-409"},
    )
    assert second.status == 409, second.payload

    response = _call(
        world, "GET", f"{AUD}?request_id=req-lookup-409&since=0", token=maint
    )
    assert response.status == 200, response.payload
    items = response.payload["items"]
    assert len(items) == 1, items
    assert items[0]["code"] == "already_claimed"
    assert items[0]["response_status"] == 409
    assert items[0]["project_id"] == PRJ
    assert items[0]["resource_id"] == TASK


# ── ③ 过滤：project / since / until / code / actor_uid / resource / request ─

def test_filters_select_exact_rows(world: World) -> None:
    _project(world)
    maint = _mint(world, "uid-maint", owner="human-h1", role="maintainer")
    _seed(world, n=2, code="already_claimed", actor_uid="uid-1", occurred_at_ms=NOW)
    _seed(world, n=1, code="version_conflict", actor_uid="uid-2", request_id="req-vc", occurred_at_ms=NOW + 10)
    _seed(world, n=1, project_id=OTHER_PRJ, code="already_claimed", occurred_at_ms=NOW + 5)

    def query(qs: str) -> list[dict[str, Any]]:
        base = "" if "since=" in qs else "since=0"
        sep = "&" if base and qs else ""
        response = _call(world, "GET", f"{AUD}?{base}{sep}{qs}", token=maint)
        assert response.status == 200, response.payload
        return response.payload["items"]

    all_rows = query("")
    assert len(all_rows) == 3  # 只要本项目（OTHER_PRJ 的不出现）
    assert all(row["project_id"] == PRJ for row in all_rows)
    # 排序：occurred_at_ms DESC, id DESC
    assert [row["occurred_at_ms"] for row in all_rows] == [NOW + 10, NOW + 1, NOW]

    assert [r["code"] for r in query("code=version_conflict")] == ["version_conflict"]
    assert [r["actor_uid"] for r in query("actor_uid=uid-2")] == ["uid-2"]
    assert [r["request_id"] for r in query("request_id=req-vc-0")] == ["req-vc-0"]
    assert len(query(f"resource_type=task&resource_id={TASK}")) == 3
    assert query("resource_id=task-ghost") == []
    assert len(query(f"until={NOW}")) == 1
    assert len(query(f"since={NOW + 5}")) == 1


def test_bad_query_params_are_400(world: World) -> None:
    _project(world)
    maint = _mint(world, "uid-maint", owner="human-h1", role="maintainer")

    unknown = _call(world, "GET", f"{AUD}?foo=1", token=maint)
    assert unknown.status == 400, unknown.payload
    assert unknown.payload["code"] == "invalid_argument"

    offset = _call(world, "GET", f"{AUD}?offset=5", token=maint)
    assert offset.status == 400, offset.payload
    assert offset.payload["code"] == "offset_not_supported"

    inverted = _call(world, "GET", f"{AUD}?since=100&until=50", token=maint)
    assert inverted.status == 400, inverted.payload
    assert inverted.payload["code"] == "invalid_argument"
    assert inverted.payload["details"]["reason"] == "since_after_until"

    bad_since = _call(world, "GET", f"{AUD}?since=abc", token=maint)
    assert bad_since.status == 400, bad_since.payload


# ── ④ 游标分页稳定、scope 绑定、limit clamp ────────────────────────────────

def test_keyset_pagination_walks_without_gap_or_duplicate(world: World) -> None:
    _project(world)
    maint = _mint(world, "uid-maint", owner="human-h1", role="maintainer")
    _seed(world, n=5, request_id="req-page", occurred_at_ms=NOW)  # 同一毫秒，id 递增

    seen: list[int] = []
    cursor: str | None = None
    pages = 0
    while True:
        url = f"{AUD}?since=0&limit=2"
        if cursor:
            url += f"&cursor={cursor}"
        response = _call(world, "GET", url, token=maint)
        assert response.status == 200, response.payload
        items = response.payload["items"]
        seen.extend(row["id"] for row in items)
        pages += 1
        cursor = response.payload["next_cursor"]
        if not cursor:
            break
    assert pages == 3  # 2 + 2 + 1
    assert len(seen) == 5 and len(set(seen)) == 5
    assert seen == sorted(seen, reverse=True)  # occurred_at_ms DESC, id DESC


def test_cursor_is_bound_to_the_filter_scope(world: World) -> None:
    _project(world)
    maint = _mint(world, "uid-maint", owner="human-h1", role="maintainer")
    _seed(world, n=3, request_id="req-scope", occurred_at_ms=NOW)

    first = _call(world, "GET", f"{AUD}?since=0&limit=1", token=maint)
    assert first.status == 200, first.payload
    cursor = first.payload["next_cursor"]
    assert cursor

    reused = _call(
        world, "GET", f"{AUD}?since=0&limit=1&code=already_claimed&cursor={cursor}", token=maint
    )
    assert reused.status == 400, reused.payload
    assert reused.payload["code"] == "invalid_cursor"

    garbage = _call(world, "GET", f"{AUD}?since=0&cursor=not-a-cursor", token=maint)
    assert garbage.status == 400, garbage.payload
    assert garbage.payload["code"] == "invalid_cursor"


def test_limit_is_clamped_not_rejected(world: World) -> None:
    _project(world)
    maint = _mint(world, "uid-maint", owner="human-h1", role="maintainer")
    _seed(world, n=2, occurred_at_ms=NOW)
    response = _call(world, "GET", f"{AUD}?since=0&limit=9999", token=maint)
    assert response.status == 200, response.payload
    assert len(response.payload["items"]) == 2


def test_missing_audit_db_is_empty_page(world: World) -> None:
    """库 / 表不存在 ⇒ 200 + 空 items（只读读面，不建库）。"""
    _project(world)
    maint = _mint(world, "uid-maint", owner="human-h1", role="maintainer")
    response = _call(world, "GET", AUD, token=maint)
    assert response.status == 200, response.payload
    assert response.payload == {"items": [], "next_cursor": None}


# ── ⑤ prune：TTL + 行上限 + 幂等 ───────────────────────────────────────────

def test_prune_ttl_and_max_rows_is_idempotent(world: World) -> None:
    _project(world)
    now = 10_000 * 86_400_000
    day = 86_400_000
    _seed(world, n=3, request_id="req-old", occurred_at_ms=now - 30 * day)  # 过期
    _seed(world, n=4, request_id="req-new", occurred_at_ms=now - day)  # 近期

    result = audit_sink.prune_rejections(days=14, max_rows=100, path=world.audit_path, now_ms=now)
    assert result["deleted_by_age"] == 3, result
    assert result["deleted_by_rows"] == 0, result
    assert len(_rows(world)) == 4

    capped = audit_sink.prune_rejections(days=14, max_rows=2, path=world.audit_path, now_ms=now)
    assert capped["deleted_by_rows"] == 2, capped
    remaining = _rows(world)
    assert len(remaining) == 2
    # 删的是最旧的两行（id 最小）
    assert [row["request_id"] for row in remaining] == ["req-new-2", "req-new-3"]

    again = audit_sink.prune_rejections(days=14, max_rows=2, path=world.audit_path, now_ms=now)
    assert again == {"deleted_by_age": 0, "deleted_by_rows": 0, "remaining": 2}, again


def test_prune_on_absent_db_is_all_zeros(world: World, tmp_path) -> None:
    result = audit_sink.prune_rejections(path=str(tmp_path / "absent.db"))
    assert result == {"deleted_by_age": 0, "deleted_by_rows": 0, "remaining": 0}
    assert not (tmp_path / "absent.db").exists()


# ── ⑥ 契约：operation 注册 + 权限矩阵 ──────────────────────────────────────

def test_contract_and_role_matrix_register_audit_read() -> None:
    from shepherd.api import app as app_module
    from shepherd.api import reads
    from shepherd.flow import authz, grant_policy

    assert OP in app_module.contract_operations()
    assert OP in app_module.routed_operations()
    assert OP in app_module.served_operations()
    assert OP not in app_module.pending_operations()
    assert reads.ACTION_AUDIT_READ == "audit:read"
    assert authz.ACTION_MIN_ROLE["audit:read"] == "maintainer"
    assert grant_policy.ACTION_GRANT_SCOPE["audit:read"] == "project:read"
    assert grant_policy.SCOPE_MIN_ROLE["project:read"] in ("reporter", "developer")


def test_contract_parameters_match_whitelist() -> None:
    from shepherd.api import app as app_module

    document = app_module.openapi_document()
    spec = document["paths"]["/v1/projects/{projectId}/audit/rejections"]["get"]
    names = set()
    for p in spec["parameters"]:
        if "name" in p:
            names.add(p["name"])
        elif "$ref" in p:
            names.add(p["$ref"].rsplit("/", 1)[-1].lower())  # Cursor → cursor, Limit → limit
    assert names == {
        "projectId",
        "since",
        "until",
        "code",
        "actor_uid",
        "resource_type",
        "resource_id",
        "request_id",
        "cursor",
        "limit",
    }
