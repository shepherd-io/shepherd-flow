"""生命周期公开接口：Flow 绑定 / 停用 / 生命周期迁移（HTTP 层定向测试）。

覆盖：绑定时刻固定版本、主次与作用域唯一性、换绑 = 新行 + 旧行 superseded（含回滚）、
停用与重复停用、越权与成员过滤、幂等重放、resolve/confirm/reopen 三条迁移与
``available_actions`` 投影一致。
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any

import _flow_foundation_db as fx  # noqa: F401  (保持与其它 API 测试同一引导)
import pytest
from _api_world import World

from shepherd.flow import templates

PRJ = "prj-1"
STORY = "story-1"
PHASE = "phase-1"
OWNER = "human-1"
MAINTAINER = "uid-m"
DEVELOPER = "uid-d"

PLAIN_SKILL = """---
name: plain-flow
description: 没有声明联调 Gate 的 Flow
process_contract:
  generates_flow:
    version: "2.0"
---
<!-- PROCESS_STEPS_BEGIN -->
### Step 1: Phase 1 — build
- **动作**：build
<!-- PROCESS_STEPS_END -->
"""

GATED_SKILL = """---
name: gated-flow
description: 声明一个联调 Gate
process_contract:
  generates_flow:
    version: "1.0"
  gates:
    - integration-acceptance
---
<!-- PROCESS_STEPS_BEGIN -->
### Step 1: Phase 1 — build
- **动作**：build
<!-- PROCESS_STEPS_END -->
"""


def _write_skill(root, name: str, text: str) -> None:
    target = root / name
    target.mkdir(parents=True, exist_ok=True)
    (target / "SKILL.md").write_text(text, encoding="utf-8")


@pytest.fixture()
def world(tmp_path, monkeypatch):
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(tmp_path / "absent-identity.db"))
    skills = tmp_path / "skills"
    _write_skill(skills, "plain-flow", PLAIN_SKILL)
    _write_skill(skills, "gated-flow", GATED_SKILL)
    monkeypatch.setattr(templates, "FLOW_SKILL_DIRS", [str(skills)])

    w = World(tmp_path)
    try:
        w.add_project(PRJ)
        w.add_story(STORY, PRJ)
        w.add_phase(PHASE, STORY)
        w.add_member(MAINTAINER, "maintainer", project_id=PRJ)
        w.add_member(DEVELOPER, "developer", project_id=PRJ)
        w.add_member(OWNER, "owner", project_id=PRJ)
        w.add_account(OWNER, kind="human")
        yield w
    finally:
        w.close()


def _token(world: World, uid: str, *, kind: str = "agent") -> str:
    token = world.mint(uid, label=uid)
    world.add_account(uid, kind=kind)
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


def _rows(world: World, sql: str, params: tuple[Any, ...] = ()) -> list[sqlite3.Row]:
    conn = sqlite3.connect(world.db_path)
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute(sql, params).fetchall()
    finally:
        conn.close()


def _bindings(world: World) -> list[sqlite3.Row]:
    return _rows(
        world,
        "SELECT * FROM issue_flow_bindings WHERE issue_id = ? ORDER BY id",
        (STORY,),
    )


def _bind(world: World, token: str, **body: Any):
    payload = {"flow": "plain-flow"}
    payload.update(body)
    return _call(world, "POST", f"/v1/issues/{STORY}/flow-bindings", token=token, body=payload)


def _set_issue(world: World, **fields: Any) -> None:
    sets = ", ".join(f"{name} = ?" for name in fields)
    conn = sqlite3.connect(world.db_path)
    try:
        conn.execute(
            f"UPDATE issues SET {sets} WHERE id = ?", (*fields.values(), STORY)
        )
        conn.commit()
    finally:
        conn.close()


# ── Flow 绑定 ─────────────────────────────────────────────────────────────

def test_bind_primary_pins_version_at_bind_time(world: World):
    token = _token(world, MAINTAINER)
    response = _bind(world, token)

    assert response.status == 201, response.payload
    payload = response.payload or {}
    assert payload["binding_role"] == "primary"
    assert payload["scope_kind"] == "issue"
    assert payload["scope_id"] == STORY
    assert payload["state"] == "active"
    assert payload["origin"] == "native"
    assert payload["flow_version"] == "2.0"
    assert len(payload["flow_digest"]) == 64

    row = _bindings(world)[0]
    assert row["flow_version"] == "2.0"
    assert row["flow_digest"] == payload["flow_digest"]
    gates = json.loads(row["flow_gates_json"])
    assert gates == {"status": "ok", "gates": []}
    assert (
        _rows(world, "SELECT flow FROM issues WHERE id = ?", (STORY,))[0]["flow"]
        == "plain-flow"
    )


def test_second_primary_conflicts_without_writing(world: World):
    token = _token(world, MAINTAINER)
    assert _bind(world, token).status == 201

    clash = _bind(world, token, flow="gated-flow")
    assert clash.status == 409, clash.payload
    assert clash.payload["code"] == "primary_flow_conflict"
    assert len(_bindings(world)) == 1


def test_sub_flow_scope_rules(world: World):
    token = _token(world, MAINTAINER)

    ok = _bind(world, token, binding_role="sub", scope_kind="phase", scope_id=PHASE)
    assert ok.status == 201, ok.payload
    assert ok.payload["scope_kind"] == "phase"

    dup = _bind(world, token, binding_role="sub", scope_kind="phase", scope_id=PHASE)
    assert dup.status == 409, dup.payload
    assert dup.payload["code"] == "sub_flow_conflict"

    at_issue = _bind(world, token, binding_role="sub", scope_kind="issue")
    assert at_issue.status == 400, at_issue.payload
    assert at_issue.payload["code"] == "sub_flow_scope_invalid"

    primary_phase = _bind(world, token, scope_kind="phase", scope_id=PHASE)
    assert primary_phase.status == 400, primary_phase.payload
    assert primary_phase.payload["code"] == "primary_flow_scope_invalid"


def test_version_pin_and_template_errors(world: World):
    token = _token(world, MAINTAINER)

    stale = _bind(world, token, flow_version="9.9")
    assert stale.status == 409, stale.payload
    assert stale.payload["code"] == "flow_version_mismatch"

    missing = _bind(world, token, flow="no-such-flow")
    assert missing.status == 404, missing.payload
    assert missing.payload["code"] == "flow_template_not_found"

    assert _bindings(world) == []


def test_replace_writes_new_row_and_supersedes_old(world: World):
    token = _token(world, MAINTAINER)
    first = _bind(world, token)
    assert first.status == 201, first.payload
    old_id = first.payload["binding_id"]

    replaced = _bind(
        world, token, flow="gated-flow", supersede_binding_id=old_id, reason="换流程"
    )
    assert replaced.status == 201, replaced.payload
    assert replaced.payload["superseded_binding_id"] == old_id

    rows = _bindings(world)
    assert len(rows) == 2
    assert rows[0]["state"] == "superseded"
    assert rows[0]["superseded_at_ms"] is not None
    assert rows[0]["flow"] == "plain-flow"
    assert rows[0]["flow_version"] == "2.0"
    assert rows[1]["state"] == "active"
    assert rows[1]["flow"] == "gated-flow"

    detail = _call(world, "GET", f"/v1/issues/{STORY}", token=token)
    assert detail.status == 200, detail.payload
    assert detail.payload["primary_flow"]["binding_id"] == rows[1]["id"]
    assert detail.payload["primary_flow"]["flow"] == "gated-flow"
    assert [item["state"] for item in detail.payload["flow_bindings"]] == [
        "superseded",
        "active",
    ]


def test_failed_replace_keeps_old_binding_active(world: World):
    token = _token(world, MAINTAINER)
    old_id = _bind(world, token).payload["binding_id"]

    failed = _bind(world, token, flow="no-such-flow", supersede_binding_id=old_id)
    assert failed.status == 404, failed.payload
    rows = _bindings(world)
    assert len(rows) == 1
    assert rows[0]["state"] == "active"


def test_supersede_endpoint_and_repeat(world: World):
    token = _token(world, MAINTAINER)
    binding_id = _bind(world, token).payload["binding_id"]

    stopped = _call(
        world, "POST", f"/v1/issues/{STORY}/flow-bindings/{binding_id}/supersede", token=token
    )
    assert stopped.status == 200, stopped.payload
    assert stopped.payload["state"] == "superseded"

    again = _call(
        world, "POST", f"/v1/issues/{STORY}/flow-bindings/{binding_id}/supersede", token=token
    )
    assert again.status == 409, again.payload
    assert again.payload["code"] == "flow_binding_superseded"

    unknown = _call(
        world, "POST", f"/v1/issues/{STORY}/flow-bindings/9999/supersede", token=token
    )
    assert unknown.status == 404, unknown.payload
    assert unknown.payload["code"] == "flow_binding_not_found"

    detail = _call(world, "GET", f"/v1/issues/{STORY}", token=token)
    assert detail.payload["primary_flow"] is None
    assert detail.payload["flow"] == ""


def test_supersede_rejects_binding_of_another_issue(world: World):
    token = _token(world, MAINTAINER)
    world.add_story("story-2", PRJ)
    conn = sqlite3.connect(world.db_path)
    try:
        cursor = conn.execute(
            "INSERT INTO issue_flow_bindings"
            " (issue_id, flow, bound_by, reason, source, binding_role, scope_kind,"
            "  scope_id, state, origin)"
            " VALUES ('story-2', 'plain-flow', 'test', '', 'test', 'primary', 'issue',"
            "  'story-2', 'active', 'native')"
        )
        conn.commit()
        other_id = cursor.lastrowid
    finally:
        conn.close()

    response = _call(
        world,
        "POST",
        f"/v1/issues/{STORY}/flow-bindings/{other_id}/supersede",
        token=token,
    )
    assert response.status == 404, response.payload
    assert response.payload["code"] == "flow_binding_not_found"


def test_bind_requires_auth_and_role(world: World):
    anonymous = _bind(world, "", )
    assert anonymous.status == 401, anonymous.payload

    dev = _bind(world, _token(world, DEVELOPER))
    assert dev.status == 403, dev.payload
    assert dev.payload["code"] == "forbidden_role"

    outsider = _bind(world, _token(world, "uid-outside"))
    assert outsider.status == 404, outsider.payload
    assert outsider.payload["code"] == "project_not_found"
    assert _bindings(world) == []


def test_bind_is_idempotent_on_replay(world: World):
    token = _token(world, MAINTAINER)
    headers = {"Idempotency-Key": "idem-bind-1"}

    first = _call(
        world,
        "POST",
        f"/v1/issues/{STORY}/flow-bindings",
        token=token,
        body={"flow": "plain-flow"},
        headers=headers,
    )
    second = _call(
        world,
        "POST",
        f"/v1/issues/{STORY}/flow-bindings",
        token=token,
        body={"flow": "plain-flow"},
        headers=headers,
    )
    assert first.status == 201, first.payload
    assert second.status == 201, second.payload
    assert second.payload["binding_id"] == first.payload["binding_id"]
    assert len(_bindings(world)) == 1


# ── 生命周期迁移 ───────────────────────────────────────────────────────────

def _transition(world: World, token: str, action: str, **body: Any):
    return _call(
        world, "POST", f"/v1/issues/{STORY}/transitions/{action}", token=token, body=body
    )


def test_available_actions_follow_status(world: World):
    token = _token(world, MAINTAINER)

    def actions() -> list[str]:
        detail = _call(world, "GET", f"/v1/issues/{STORY}", token=token)
        return [item["action"] for item in detail.payload["available_actions"]]

    # 0.5.4 · #406：open 直接收口（direct resolve）进词表。
    assert actions() == ["start", "resolve"]
    # ⚠️ 契约变更（0.8.2 · #540）：assigned 成为第 8 个内置状态并带上
    # start_assigned / resolve_assigned 两条 handler 迁移边 ⇒ 不再是空词表。
    _set_issue(world, status="assigned")
    assert actions() == ["start", "resolve"]
    _set_issue(world, status="reopen")
    # 0.5.4 · #406：独立 reopen 状态 —— 可 start（回 in_progress）或直接 resolve。
    assert actions() == ["start", "resolve"]
    _set_issue(world, status="in_progress")
    assert actions() == ["resolve"]
    _set_issue(world, status="resolved")
    # 054（0.4.0）：词表是**状态级**清单 —— resolved 上同时挂 review / qa（门禁开关决定
    # 写路径能不能判，读面不预判，设计 §六）。
    assert actions() == ["review", "qa", "confirm", "reopen"]
    _set_issue(world, status="reviewed")
    assert actions() == ["qa", "confirm", "reopen"]
    _set_issue(world, status="accepted")
    assert actions() == ["confirm", "reopen"]
    _set_issue(world, status="done")
    assert actions() == []


def test_start_without_primary_flow_lands_in_progress(world: World):
    maintainer = _token(world, MAINTAINER)

    started = _transition(world, maintainer, "start")
    assert started.status == 200, started.payload
    assert started.payload["status"] == "in_progress"
    assert started.payload["previous_status"] == "open"
    assert started.payload["action"] == "start"

    row = _rows(world, "SELECT status, revision FROM issues WHERE id = ?", (STORY,))[0]
    assert row["status"] == "in_progress"
    detail = _call(world, "GET", f"/v1/issues/{STORY}", token=maintainer)
    assert [item["action"] for item in detail.payload["available_actions"]] == ["resolve"]


def test_start_is_idempotent_when_already_in_progress(world: World):
    maintainer = _token(world, MAINTAINER)
    assert _bind(world, maintainer).status == 201
    first = _transition(world, maintainer, "start")
    assert first.status == 200, first.payload
    revision = _rows(world, "SELECT revision FROM issues WHERE id = ?", (STORY,))[0]["revision"]

    again = _transition(world, maintainer, "start")
    assert again.status == 200, again.payload
    assert again.payload["changed"] is False
    assert again.payload["status"] == "in_progress"
    assert _rows(world, "SELECT revision FROM issues WHERE id = ?", (STORY,))[0]["revision"] == revision
    assert _rows(
        world, "SELECT COUNT(*) AS n FROM domain_events WHERE action = 'issue.started'"
    )[0]["n"] == 1


def test_start_requires_maintainer_role(world: World):
    developer = _token(world, DEVELOPER)
    response = _transition(world, developer, "start")
    assert response.status == 403, response.payload
    assert response.payload["code"] == "forbidden_role"
    row = _rows(world, "SELECT status FROM issues WHERE id = ?", (STORY,))[0]
    assert row["status"] == "open"


def test_resolve_from_open_is_allowed(world: World):
    """0.5.4 · #406：open 可以直接收口到 resolved（完成守卫照旧）。"""
    maintainer = _token(world, MAINTAINER)
    before = _rows(world, "SELECT status, revision FROM issues WHERE id = ?", (STORY,))[0]

    response = _transition(world, maintainer, "resolve")
    assert response.status == 200, response.payload
    assert response.payload["status"] == "resolved"
    after = _rows(world, "SELECT status, revision FROM issues WHERE id = ?", (STORY,))[0]
    assert after["status"] == "resolved"
    assert after["revision"] == before["revision"] + 1


def test_resolve_from_assigned_is_allowed(world: World):
    """``assigned`` 可直接收口（完成守卫照旧）。

    ⚠️ 契约变更（0.8.2 · #540）：默认策略新增 ``resolve_assigned``
    （``assigned -> resolved``，effect=resolve，handler）⇒ 与 ``resolve_open`` 对称，
    不再 409 ``invalid_transition``。
    """
    maintainer = _token(world, MAINTAINER)
    _set_issue(world, status="assigned")
    before = _rows(world, "SELECT status, revision FROM issues WHERE id = ?", (STORY,))[0]

    response = _transition(world, maintainer, "resolve")
    assert response.status == 200, response.payload
    assert response.payload["status"] == "resolved"
    after = _rows(world, "SELECT status, revision FROM issues WHERE id = ?", (STORY,))[0]
    assert after["status"] == "resolved"
    assert after["revision"] == before["revision"] + 1


def test_resolve_confirm_reopen_round_trip(world: World):
    maintainer = _token(world, MAINTAINER)
    human = _token(world, OWNER, kind="human")
    _set_issue(world, status="in_progress", owner=OWNER, completion_policy="human_confirm")

    resolved = _transition(world, maintainer, "resolve")
    assert resolved.status == 200, resolved.payload
    assert resolved.payload["status"] == "resolved"
    assert resolved.payload["action"] == "resolve"
    assert resolved.payload["issue_id"] == STORY

    done = _transition(world, human, "confirm", evidence={"commit": "deadbeef"})
    assert done.status == 200, done.payload
    assert done.payload["status"] == "done"
    assert done.payload["policy"] == "human_confirm"
    assert done.payload["verifier_uid"] == OWNER

    row = _rows(world, "SELECT status, verification_evidence FROM issues WHERE id = ?", (STORY,))[0]
    assert row["status"] == "done"
    assert "deadbeef" in row["verification_evidence"]


def test_reopen_requires_reason_and_lands_in_reopen(world: World):
    human = _token(world, OWNER, kind="human")
    _set_issue(world, status="resolved", owner=OWNER, completion_policy="human_confirm")

    no_reason = _transition(world, human, "reopen")
    assert no_reason.status == 400, no_reason.payload
    assert no_reason.payload["code"] == "reason_required"

    reopened = _transition(world, human, "reopen", reason="联调未过")
    assert reopened.status == 200, reopened.payload
    assert reopened.payload["status"] == "reopen"
    assert reopened.payload["reopen_count"] == 1


def test_transition_rejections(world: World):
    maintainer = _token(world, MAINTAINER)
    human = _token(world, OWNER, kind="human")

    unknown = _transition(world, maintainer, "teleport")
    assert unknown.status == 400, unknown.payload
    assert unknown.payload["code"] == "invalid_argument"

    _set_issue(world, status="in_progress", owner=OWNER, completion_policy="human_confirm")
    early = _transition(world, human, "confirm")
    assert early.status == 409, early.payload
    assert early.payload["code"] == "invalid_transition"

    _set_issue(world, status="resolved")
    # 0.5.4 · #406：maintainer 不受责任身份限制 —— human_confirm 也能确认
    # （原路径先判：人类 owner 确认人 ≠ 这个 agent ⇒ human_confirmation_required，
    #  再由 maintainer 责任身份分支兜底，事件里记 authz_action）。
    agent = _transition(world, maintainer, "confirm")
    assert agent.status == 200, agent.payload
    assert agent.payload["status"] == "done"
    assert agent.payload["authz_action"] == "issue:confirm_maintainer"

    # 不在确认链上的 developer：不是 issues.owner（owner 是人类）⇒ 原路径拒绝，403。
    _set_issue(world, status="resolved", owner=OWNER, completion_policy="human_confirm")
    dev = _transition(world, _token(world, DEVELOPER), "confirm")
    assert dev.status == 403, dev.payload
    assert dev.payload["code"] == "human_confirmation_required"
