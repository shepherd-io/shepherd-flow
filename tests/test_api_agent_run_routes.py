"""0.3.0 · S2a —— Route 选型 HTTP 契约测试（目录 / preview / create 落库）。

真源：``docs/contracts/api-v1.yaml``（``GET /v1/agent-run-routes``、
``POST /v1/agent-runs/preview``、``POST /v1/agent-runs`` 的 route 字段）。

覆盖：
1. ``GET /v1/agent-run-routes``：只暴露 route_id / name / description；owner 隔离。
2. ``POST /v1/agent-runs/preview``：只解析不落库（run / event 行数不变）；拒绝码
   fail closed（未知 / 未授权 / 不可用 / 模型不在 allowlist / 权限越权）。
3. create 落库 ``route_snapshot``（可被 detail 读回）；子 run 继承父快照；ad-hoc
   覆盖只能收窄；冻结后改配置不影响已创建 run。
4. 拒绝路径**不落半条 run**（create 失败时 agent_runs 行数不变）。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from _api_world import World

from shepherd.flow import agent_run_routes as routes


@pytest.fixture()
def world(tmp_path, monkeypatch):
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(tmp_path / "absent-identity.db"))
    w = World(tmp_path)
    try:
        yield w
    finally:
        w.close()


def _human(world: World, uid: str) -> str:
    return world.mint(uid, kind="human", label=f"key-{uid}")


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
    merged.setdefault("Content-Type", "application/json")
    raw = b"" if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
    return world.app.handle(method, target, merged, raw)


def _write_route(world: World, profile_id: str, **fields: Any) -> Path:
    root = world.root / "profiles" / profile_id
    root.mkdir(parents=True, exist_ok=True)
    base = {
        "name": "alice-reviewer",
        "description": "alice 的审阅分身",
        "permissions": ["read"],
        "llm_provider": "deepseek",
        "llm_model": "deepseek-flash",
        "allowed_models": ["deepseek-flash", "deepseek-v4-pro"],
        "owner_uid": "u-alice",
    }
    base.update(fields)
    lines = []
    for key, value in base.items():
        if isinstance(value, list):
            rendered = "[" + ", ".join(f'"{v}"' for v in value) + "]"
        elif isinstance(value, bool):
            rendered = "true" if value else "false"
        elif isinstance(value, int):
            rendered = str(value)
        else:
            rendered = f'"{value}"'
        lines.append(f"{key}: {rendered}")
    path = root / "route.yaml"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _count(world: World, table: str) -> int:
    conn = world.writer()
    try:
        row = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()
        return int(row[0])
    finally:
        conn.close()


def _preview(world: World, token: str, **body: Any):
    return _call(world, "POST", "/v1/agent-runs/preview", token=token, body=body)


# ── 1. 目录只读 API ─────────────────────────────────────────────────────────


def test_route_catalog_lists_builtin_without_leaking_internals(world: World) -> None:
    token = _human(world, "u1")
    response = world.get("/v1/agent-run-routes", token=token)
    assert response.status == 200, response.payload
    items = response.payload["items"]
    assert items
    by_id = {item["route_id"]: item for item in items}
    assert "builtin:executor" in by_id
    assert "builtin:reviewer" in by_id
    for item in items:
        assert set(item) == {"route_id", "name", "description"}
        assert "deepseek" not in json.dumps(item)
        assert "permissions" not in json.dumps(item)


def test_route_catalog_requires_authentication(world: World) -> None:
    response = world.get("/v1/agent-run-routes")
    assert response.status == 401


def test_route_catalog_owner_isolated_for_profile_routes(world: World) -> None:
    _write_route(world, "alice", owner_uid="u-alice")
    alice = _human(world, "u-alice")
    bob = _human(world, "u-bob")

    alice_items = world.get("/v1/agent-run-routes", token=alice).payload["items"]
    bob_items = world.get("/v1/agent-run-routes", token=bob).payload["items"]
    assert any(i["route_id"] == "profile:alice" for i in alice_items)
    assert not any(i["route_id"] == "profile:alice" for i in bob_items)


def test_route_catalog_rejects_unknown_query_param(world: World) -> None:
    token = _human(world, "u1")
    response = world.get("/v1/agent-run-routes?uid=u1", token=token)
    assert response.status == 400
    assert response.payload["code"] == "invalid_argument"


# ── 2. preview：只解析不落库 ────────────────────────────────────────────────


def test_preview_resolves_route_without_writing_anything(world: World) -> None:
    token = _human(world, "u1")
    before_runs = _count(world, "agent_runs")
    before_events = _count(world, "agent_events")
    before_domain = _count(world, "domain_events")

    response = _preview(world, token, route_id="builtin:reviewer")
    assert response.status == 200, response.payload
    body = response.payload
    assert body["route_id"] == "builtin:reviewer"
    assert body["route_kind"] == "builtin"
    assert body["llm_provider"] == "deepseek"
    assert body["llm_model"] == "deepseek-flash"
    assert body["route_snapshot"]["permissions"] == ["read"]
    assert routes.verify_snapshot(body["route_snapshot"]) is True
    assert body["overrides"] == {}

    assert _count(world, "agent_runs") == before_runs, "preview 不得落 run"
    assert _count(world, "agent_events") == before_events, "preview 不得写事件"
    assert _count(world, "domain_events") == before_domain, "preview 不得写审计事件"


def test_preview_fail_closed_codes(world: World) -> None:
    _write_route(world, "alice", owner_uid="u-alice")
    _write_route(
        world,
        "broken",
        owner_uid="u-alice",
        llm_model="deepseek-v4-pro",
        allowed_models=["deepseek-flash"],
    )
    alice = _human(world, "u-alice")
    bob = _human(world, "u-bob")

    unknown = _preview(world, bob, route_id="builtin:ghost")
    assert unknown.status == 404
    assert unknown.payload["code"] == "route_not_found"

    unauthorized = _preview(world, bob, route_id="profile:alice")
    assert unauthorized.status == 403
    assert unauthorized.payload["code"] == "route_not_authorized"

    unavailable = _preview(world, alice, route_id="profile:broken")
    assert unavailable.status == 409
    assert unavailable.payload["code"] == "route_unavailable"

    model = _preview(
        world, alice, route_id="builtin:reviewer", overrides={"llm_model": "deepseek-v4-pro"}
    )
    assert model.status == 403
    assert model.payload["code"] == "model_not_allowed"

    escalation = _preview(
        world, alice, route_id="builtin:reviewer", overrides={"permissions": ["write"]}
    )
    assert escalation.status == 403
    assert escalation.payload["code"] == "permission_escalation"


def test_preview_rejects_unknown_body_field(world: World) -> None:
    token = _human(world, "u1")
    response = _preview(world, token, route_id="builtin:reviewer", uid="spoof")
    assert response.status == 400
    assert response.payload["code"] == "invalid_argument"
    assert response.payload["details"]["reason"] == "unknown_body_field"


def test_preview_rejects_non_object_overrides(world: World) -> None:
    token = _human(world, "u1")
    response = _preview(world, token, route_id="builtin:reviewer", overrides=["read"])
    assert response.status == 400
    assert response.payload["code"] == "invalid_argument"


# ── 3. create 落库 route 快照 ───────────────────────────────────────────────


def test_create_persists_route_snapshot_and_llm_fields(world: World) -> None:
    token = _human(world, "u1")
    response = _call(
        world,
        "POST",
        "/v1/agent-runs",
        token=token,
        body={
            "request_id": "req-route-1",
            "route_id": "builtin:executor",
            "overrides": {"llm_model": "deepseek-v4-pro"},
        },
    )
    assert response.status == 201, response.payload
    run = response.payload
    assert run["route_id"] == "builtin:executor"
    assert run["route_kind"] == "builtin"
    assert run["llm_provider"] == "deepseek"
    assert run["llm_model"] == "deepseek-v4-pro"
    assert run["overrides"] == {"llm_model": "deepseek-v4-pro"}
    snapshot = run["route_snapshot"]
    assert snapshot["permissions"] == ["exec", "read", "write"]
    assert snapshot["llm_model"] == "deepseek-v4-pro"
    assert routes.verify_snapshot(snapshot) is True

    detail = world.get(f"/v1/agent-runs/{run['run_id']}", token=token)
    assert detail.status == 200
    assert detail.payload["run"]["route_snapshot"] == snapshot
    assert detail.payload["run"]["llm_model"] == "deepseek-v4-pro"


def test_create_rejects_bad_route_without_writing_a_run(world: World) -> None:
    token = _human(world, "u1")
    before = _count(world, "agent_runs")
    response = _call(
        world,
        "POST",
        "/v1/agent-runs",
        token=token,
        body={"request_id": "req-bad-route", "route_id": "builtin:ghost"},
    )
    assert response.status == 404
    assert response.payload["code"] == "route_not_found"
    assert _count(world, "agent_runs") == before, "拒绝的 create 不得留下半条 run"


def test_create_rejects_model_outside_allowlist(world: World) -> None:
    token = _human(world, "u1")
    response = _call(
        world,
        "POST",
        "/v1/agent-runs",
        token=token,
        body={
            "request_id": "req-model-bad",
            "route_id": "builtin:reviewer",
            "overrides": {"llm_model": "deepseek-v4-pro"},
        },
    )
    assert response.status == 403
    assert response.payload["code"] == "model_not_allowed"


def test_child_inherits_parent_snapshot_and_cannot_exceed_ceiling(world: World) -> None:
    token = _human(world, "u1")
    parent = _call(
        world,
        "POST",
        "/v1/agent-runs",
        token=token,
        body={"request_id": "req-parent", "route_id": "builtin:reviewer"},
    )
    assert parent.status == 201, parent.payload
    parent_run = parent.payload

    child = _call(
        world,
        "POST",
        "/v1/agent-runs",
        token=token,
        body={"request_id": "req-child", "parent_run_id": parent_run["run_id"]},
    )
    assert child.status == 201, child.payload
    child_run = child.payload
    assert child_run["root_run_id"] == parent_run["root_run_id"]
    assert child_run["depth"] == 1
    assert child_run["route_id"] == parent_run["route_id"]
    assert child_run["route_kind"] == "builtin"
    assert child_run["llm_model"] == "deepseek-flash"
    assert child_run["route_snapshot"]["permissions"] == ["read"]
    assert child_run["route_snapshot"]["inherited_from"] == parent_run["run_id"]
    assert routes.verify_snapshot(child_run["route_snapshot"]) is True

    # 子想扩张权限（executor 带 write/exec）⇒ 403 permission_escalation，不落 run。
    before = _count(world, "agent_runs")
    escalation = _call(
        world,
        "POST",
        "/v1/agent-runs",
        token=token,
        body={
            "request_id": "req-child-esc",
            "parent_run_id": parent_run["run_id"],
            "route_id": "builtin:executor",
        },
    )
    assert escalation.status == 403
    assert escalation.payload["code"] == "permission_escalation"
    assert _count(world, "agent_runs") == before

    # 子想选更贵模型（researcher 的 v4-pro）⇒ 403 model_not_allowed。
    pricier = _call(
        world,
        "POST",
        "/v1/agent-runs",
        token=token,
        body={
            "request_id": "req-child-model",
            "parent_run_id": parent_run["run_id"],
            "route_id": "builtin:researcher",
        },
    )
    assert pricier.status == 403
    assert pricier.payload["code"] == "model_not_allowed"
    assert _count(world, "agent_runs") == before


def test_child_narrowing_override_is_allowed(world: World) -> None:
    token = _human(world, "u1")
    parent = _call(
        world,
        "POST",
        "/v1/agent-runs",
        token=token,
        body={"request_id": "req-p2", "route_id": "builtin:executor"},
    ).payload
    child = _call(
        world,
        "POST",
        "/v1/agent-runs",
        token=token,
        body={
            "request_id": "req-c2",
            "parent_run_id": parent["run_id"],
            "overrides": {"permissions": ["read"], "llm_model": "deepseek-v4-pro"},
        },
    )
    assert child.status == 201, child.payload
    run = child.payload
    assert run["llm_model"] == "deepseek-v4-pro"
    assert run["route_snapshot"]["permissions"] == ["read"]
    assert run["overrides"] == {"permissions": ["read"], "llm_model": "deepseek-v4-pro"}


def test_frozen_snapshot_survives_config_change(world: World) -> None:
    alice = _human(world, "u-alice")
    path = _write_route(
        world,
        "alice",
        owner_uid="u-alice",
        llm_model="deepseek-flash",
        allowed_models=["deepseek-flash", "deepseek-v4-pro"],
    )
    parent = _call(
        world,
        "POST",
        "/v1/agent-runs",
        token=alice,
        body={"request_id": "req-frozen", "route_id": "profile:alice"},
    )
    assert parent.status == 201, parent.payload
    parent_run = parent.payload
    assert parent_run["llm_model"] == "deepseek-flash"
    assert parent_run["route_kind"] == "profile"
    original_snapshot = parent_run["route_snapshot"]

    # 改配置：默认模型切到 v4-pro
    path.write_text(
        path.read_text(encoding="utf-8")
        .replace('llm_model: "deepseek-flash"', 'llm_model: "deepseek-v4-pro"'),
        encoding="utf-8",
    )
    # 已创建 run 的快照逐字不变
    detail = world.get(f"/v1/agent-runs/{parent_run['run_id']}", token=alice)
    assert detail.status == 200
    assert detail.payload["run"]["route_snapshot"] == original_snapshot
    assert detail.payload["run"]["llm_model"] == "deepseek-flash"

    # 子 run 继承父快照（旧模型），配置变更不影响已冻结的基线
    child = _call(
        world,
        "POST",
        "/v1/agent-runs",
        token=alice,
        body={"request_id": "req-frozen-child", "parent_run_id": parent_run["run_id"]},
    )
    assert child.status == 201, child.payload
    assert child.payload["llm_model"] == "deepseek-flash"


def test_preview_and_create_agree_on_same_inputs(world: World) -> None:
    token = _human(world, "u1")
    body = {
        "route_id": "builtin:executor",
        "overrides": {"permissions": ["read"], "llm_model": "deepseek-v4-pro"},
    }
    preview = _preview(world, token, **body)
    assert preview.status == 200, preview.payload
    created = _call(
        world, "POST", "/v1/agent-runs", token=token, body={"request_id": "req-agree", **body}
    )
    assert created.status == 201, created.payload
    for key in ("route_id", "route_kind", "llm_provider", "llm_model"):
        assert preview.payload[key] == created.payload[key]
    assert preview.payload["route_snapshot"]["permissions"] == created.payload["route_snapshot"]["permissions"]
    assert preview.payload["overrides"] == created.payload["overrides"]
