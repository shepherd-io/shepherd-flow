"""owner-tier 项目动作的 API 审批授权（#110b）。

覆盖：202 无业务副作用、owner 原路径直通、maintainer 可发起、developer 403、
非成员 404；list/get 可见性；approve 恰好执行一次、重复 approve 幂等、reject
不执行、409/403/404、过期、并发决定、human-only / 无人类 owner 不降级 /
requester 自批拒绝、审计字段与无凭据泄露、执行失败原子回滚。
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from typing import Any

import _flow_foundation_db as fx  # noqa: F401  (与其它 API 测试同一引导)
import pytest
from _api_world import World

from shepherd.approval import project_actions

PRJ = "prj-1"
PRJ_EMPTY = "prj-empty"
OWNER = "human-owner"
MAINTAINER = "uid-maint"
MAINTAINER2 = "uid-maint-2"
DEVELOPER = "uid-dev"
STRANGER = "uid-stranger"


def _token(world: World, uid: str, *, human: bool = True) -> str:
    return world.mint(uid, kind="human" if human else "agent", label=uid)


def _call(
    world: World,
    method: str,
    path: str,
    *,
    token: str,
    body: dict[str, Any] | None = None,
):
    headers = {"Authorization": f"Bearer {token}"}
    payload = b""
    if body is not None:
        headers["Content-Type"] = "application/json"
        payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
    return world.app.handle(method, path, headers, payload)


def _db(world: World) -> sqlite3.Connection:
    conn = sqlite3.connect(world.db_path)
    conn.row_factory = sqlite3.Row
    return conn


def _approvals(world: World, *, action: str | None = None) -> list[sqlite3.Row]:
    conn = _db(world)
    try:
        if action:
            return conn.execute(
                "SELECT * FROM approval_requests WHERE action = ? ORDER BY id",
                (action,),
            ).fetchall()
        return conn.execute(
            "SELECT * FROM approval_requests ORDER BY id"
        ).fetchall()
    finally:
        conn.close()


def _events(world: World, action: str) -> list[sqlite3.Row]:
    conn = _db(world)
    try:
        return conn.execute(
            "SELECT * FROM domain_events WHERE action = ? ORDER BY id", (action,)
        ).fetchall()
    finally:
        conn.close()


def _issue_ids(world: World, project_id: str = PRJ) -> list[str]:
    conn = _db(world)
    try:
        return [
            str(row[0])
            for row in conn.execute(
                "SELECT id FROM issues WHERE project_id = ? ORDER BY id",
                (project_id,),
            ).fetchall()
        ]
    finally:
        conn.close()


def _project_exists(world: World, project_id: str) -> bool:
    conn = _db(world)
    try:
        row = conn.execute(
            "SELECT 1 FROM projects WHERE id = ?", (project_id,)
        ).fetchone()
        return row is not None
    finally:
        conn.close()


@pytest.fixture()
def world(tmp_path):
    w = World(tmp_path)
    try:
        w.add_project(PRJ, name="cleanup-test", project_key="STAR")
        w.add_project(PRJ_EMPTY, name="empty-test", project_key="EMPT")
        w.add_member(OWNER, "owner", project_id=PRJ)
        w.add_member(OWNER, "owner", project_id=PRJ_EMPTY)
        w.add_member(MAINTAINER, "maintainer", project_id=PRJ)
        w.add_member(MAINTAINER, "maintainer", project_id=PRJ_EMPTY)
        w.add_member(MAINTAINER2, "maintainer", project_id=PRJ)
        w.add_member(DEVELOPER, "developer", project_id=PRJ)
        w.add_story("story-1", PRJ, title="one")
        w.add_story("story-2", PRJ, title="two")
        w.add_account(OWNER, kind="human", status="active")
        w.add_account(MAINTAINER, kind="human", status="active")
        w.add_account(MAINTAINER2, kind="human", status="active")
        w.add_account(DEVELOPER, kind="human", status="active")
        yield w
    finally:
        w.close()


def _request_batch_delete(world: World, *, token: str | None = None) -> Any:
    token = token or _token(world, MAINTAINER)
    return _call(
        world,
        "POST",
        f"/v1/projects/{PRJ}/issues/batch-delete",
        token=token,
        body={"all": True, "expected_count": 2, "reason": "清理项目"},
    )


def _request_project_delete(world: World, *, token: str | None = None) -> Any:
    token = token or _token(world, MAINTAINER)
    return _call(
        world,
        "DELETE",
        f"/v1/projects/{PRJ_EMPTY}",
        token=token,
        body={"reason": "重建项目"},
    )


# ── 1. 发起审批：202 且零业务副作用 ────────────────────────────────────


def test_maintainer_project_delete_returns_202_without_side_effects(world: World):
    response = _request_project_delete(world)

    assert response.status == 202, response.payload
    payload = response.payload or {}
    assert payload["approval_id"].startswith("apv-")
    assert payload["status"] == "pending"
    assert payload["action"] == "project:delete"
    assert payload["project_id"] == PRJ_EMPTY
    assert payload["expires_at"]
    assert payload["expires_at_ms"] > int(time.time() * 1000)

    # 项目未被删除，也没有 project.deleted 事件
    assert _project_exists(world, PRJ_EMPTY) is True
    assert _events(world, "project.deleted") == []

    # 审批请求持久化在既有 approval_requests 表（复用表，不新增表）
    rows = _approvals(world, action="project:delete")
    assert len(rows) == 1
    row = rows[0]
    assert row["id"] == payload["approval_id"]
    assert row["status"] == "pending"
    assert row["requester"] == MAINTAINER
    assert row["risk_level"] == "P0"
    assert row["target"]
    ctx = json.loads(row["context"])
    assert ctx["project_id"] == PRJ_EMPTY
    assert ctx["action"] == "project:delete"
    assert ctx["requested_by"] == MAINTAINER
    assert ctx["payload"] == {"reason": "重建项目"}
    assert ctx["diff"]["project"]["before"]["name"] == "empty-test"
    assert ctx["diff"]["project"]["after"] is None
    assert ctx["expires_at_ms"] == payload["expires_at_ms"]


def test_maintainer_batch_delete_returns_202_without_side_effects(world: World):
    response = _request_batch_delete(world)

    assert response.status == 202, response.payload
    payload = response.payload or {}
    assert payload["status"] == "pending"
    assert payload["action"] == "issue:delete"
    assert payload["project_id"] == PRJ

    # Issue 全都还在，也没有 issue.batch_deleted 事件
    assert _issue_ids(world, PRJ) == ["story-1", "story-2"]
    assert _events(world, "issue.batch_deleted") == []

    rows = _approvals(world, action="issue:delete")
    assert len(rows) == 1
    ctx = json.loads(rows[0]["context"])
    assert ctx["payload"]["all"] is True
    assert ctx["payload"]["expected_count"] == 2
    assert ctx["diff"]["issues"]["before"] == ["story-1", "story-2"]
    assert ctx["diff"]["issues"]["after"] == []


def test_idempotency_key_reuses_pending_approval_and_rejects_different_payload(world: World):
    token = _token(world, MAINTAINER)
    body = {"all": True, "expected_count": 2, "reason": "清理项目"}
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
        "Idempotency-Key": "batch-delete-same-key",
    }
    payload = json.dumps(body, ensure_ascii=False).encode("utf-8")

    first = world.app.handle(
        "POST", f"/v1/projects/{PRJ}/issues/batch-delete", headers, payload
    )
    second = world.app.handle(
        "POST", f"/v1/projects/{PRJ}/issues/batch-delete", headers, payload
    )

    assert first.status == 202, first.payload
    assert second.status == 202, second.payload
    assert first.payload["approval_id"] == second.payload["approval_id"]
    rows = _approvals(world, action="issue:delete")
    assert len(rows) == 1
    assert rows[0]["id"] == first.payload["approval_id"]

    # 同一幂等键不允许悄悄换请求体
    changed_headers = dict(headers)
    changed_headers["Idempotency-Key"] = "batch-delete-same-key"
    changed_payload = json.dumps(
        {"all": True, "expected_count": 2, "reason": "另一个理由"},
        ensure_ascii=False,
    ).encode("utf-8")
    conflict = world.app.handle(
        "POST",
        f"/v1/projects/{PRJ}/issues/batch-delete",
        changed_headers,
        changed_payload,
    )
    assert conflict.status == 409, conflict.payload
    assert (conflict.payload or {})["code"] == "idempotency_mismatch"
    assert len(_approvals(world, action="issue:delete")) == 1


def test_owner_direct_path_is_unchanged(world: World):
    owner_token = _token(world, OWNER)
    batch = _request_batch_delete(world, token=owner_token)
    assert batch.status == 200, batch.payload
    assert (batch.payload or {})["deleted_count"] == 2
    assert _approvals(world) == []

    deleted = _request_project_delete(world, token=owner_token)
    assert deleted.status == 200, deleted.payload
    assert (deleted.payload or {})["deleted"] is True
    assert _project_exists(world, PRJ_EMPTY) is False
    assert _approvals(world) == []


def test_developer_still_403_and_non_member_404(world: World):
    dev = _request_batch_delete(world, token=_token(world, DEVELOPER))
    assert dev.status == 403, dev.payload
    assert (dev.payload or {})["code"] == "forbidden_role"
    assert _approvals(world) == []
    assert _issue_ids(world, PRJ) == ["story-1", "story-2"]

    stranger = _request_batch_delete(world, token=_token(world, STRANGER))
    assert stranger.status == 404, stranger.payload
    assert (stranger.payload or {})["code"] == "project_not_found"
    assert _approvals(world) == []


def test_parameter_validation_happens_before_approval(world: World):
    token = _token(world, MAINTAINER)
    missing_reason = _call(
        world,
        "POST",
        f"/v1/projects/{PRJ}/issues/batch-delete",
        token=token,
        body={"all": True, "expected_count": 2},
    )
    assert missing_reason.status == 400, missing_reason.payload

    conflict = _call(
        world,
        "POST",
        f"/v1/projects/{PRJ}/issues/batch-delete",
        token=token,
        body={"issue_ids": ["story-1"], "all": True, "expected_count": 2, "reason": "x"},
    )
    assert conflict.status == 400, conflict.payload

    unknown = _call(
        world,
        "DELETE",
        f"/v1/projects/{PRJ_EMPTY}",
        token=token,
        body={"reason": "x", "bogus": 1},
    )
    assert unknown.status == 400, unknown.payload
    assert _approvals(world) == []
    assert _issue_ids(world, PRJ) == ["story-1", "story-2"]
    assert _project_exists(world, PRJ_EMPTY) is True


# ── 2. list / get 可见性 ───────────────────────────────────────────────


def test_list_and_detail_visibility(world: World):
    owner = _token(world, OWNER)
    maint1 = _token(world, MAINTAINER)
    maint2 = _token(world, MAINTAINER2)
    dev = _token(world, DEVELOPER)

    first = _request_batch_delete(world, token=maint1)
    assert first.status == 202, first.payload
    approval_id = (first.payload or {})["approval_id"]

    # 第二个请求由 maint2 发起（项目里还有 2 条 issue）
    second = _request_batch_delete(world, token=maint2)
    assert second.status == 202, second.payload
    second_id = (second.payload or {})["approval_id"]

    # list: owner 看全部；其他成员只看到自己发起的
    owner_list = _call(
        world, "GET", f"/v1/projects/{PRJ}/approval-requests", token=owner
    )
    assert owner_list.status == 200, owner_list.payload
    assert {item["approval_id"] for item in owner_list.payload["items"]} == {
        approval_id,
        second_id,
    }

    maint1_list = _call(
        world, "GET", f"/v1/projects/{PRJ}/approval-requests", token=maint1
    )
    assert maint1_list.status == 200
    assert [item["approval_id"] for item in maint1_list.payload["items"]] == [
        approval_id
    ]

    maint2_list = _call(
        world, "GET", f"/v1/projects/{PRJ}/approval-requests", token=maint2
    )
    assert [item["approval_id"] for item in maint2_list.payload["items"]] == [
        second_id
    ]

    dev_list = _call(world, "GET", f"/v1/projects/{PRJ}/approval-requests", token=dev)
    assert dev_list.status == 200
    assert dev_list.payload["items"] == []

    # status 过滤 + 非法 status
    filtered = _call(
        world,
        "GET",
        f"/v1/projects/{PRJ}/approval-requests?status=pending",
        token=owner,
    )
    assert filtered.status == 200 and len(filtered.payload["items"]) == 2
    none = _call(
        world,
        "GET",
        f"/v1/projects/{PRJ}/approval-requests?status=rejected",
        token=owner,
    )
    assert none.status == 200 and none.payload["items"] == []
    bad = _call(
        world,
        "GET",
        f"/v1/projects/{PRJ}/approval-requests?status=nope",
        token=owner,
    )
    assert bad.status == 400, bad.payload

    # detail: owner / requester 可见；其他成员 403；非成员 404
    detail_owner = _call(
        world,
        "GET",
        f"/v1/projects/{PRJ}/approval-requests/{approval_id}",
        token=owner,
    )
    assert detail_owner.status == 200, detail_owner.payload
    assert detail_owner.payload["approval_id"] == approval_id

    detail_requester = _call(
        world,
        "GET",
        f"/v1/projects/{PRJ}/approval-requests/{approval_id}",
        token=maint1,
    )
    assert detail_requester.status == 200

    detail_other = _call(
        world,
        "GET",
        f"/v1/projects/{PRJ}/approval-requests/{approval_id}",
        token=maint2,
    )
    assert detail_other.status == 403, detail_other.payload
    assert detail_other.payload["code"] == "forbidden_role"

    detail_dev = _call(
        world,
        "GET",
        f"/v1/projects/{PRJ}/approval-requests/{approval_id}",
        token=dev,
    )
    assert detail_dev.status == 403, detail_dev.payload

    detail_stranger = _call(
        world,
        "GET",
        f"/v1/projects/{PRJ}/approval-requests/{approval_id}",
        token=_token(world, STRANGER),
    )
    assert detail_stranger.status == 404
    assert detail_stranger.payload["code"] == "project_not_found"

    missing = _call(
        world,
        "GET",
        f"/v1/projects/{PRJ}/approval-requests/apv-missing",
        token=owner,
    )
    assert missing.status == 404
    assert missing.payload["code"] == "approval_not_found"

    # 跨项目路径不命中另一项目的审批（即使调用者是另一个项目的成员）
    cross = _call(
        world,
        "GET",
        f"/v1/projects/{PRJ_EMPTY}/approval-requests/{approval_id}",
        token=owner,
    )
    assert cross.status == 404
    assert cross.payload["code"] == "approval_not_found"


# ── 3. 决定：批准 / 拒绝 / 幂等 / 冲突 ─────────────────────────────────


def test_approve_executes_exactly_once_and_writes_audit(world: World):
    maint = _token(world, MAINTAINER)
    owner = _token(world, OWNER)
    created = _request_batch_delete(world, token=maint)
    assert created.status == 202, created.payload
    approval_id = created.payload["approval_id"]

    approved = _call(
        world,
        "POST",
        f"/v1/projects/{PRJ}/approval-requests/{approval_id}/decision",
        token=owner,
        body={"decision": "approve", "reason": "同意清理"},
    )
    assert approved.status == 200, approved.payload
    payload = approved.payload or {}
    assert payload["status"] == "approved"
    assert payload["decision"] == "approve"
    assert payload["decided_by"] == OWNER
    assert payload["decided_by_name"]
    assert payload["resolved_at"]
    assert payload["result"]["deleted_count"] == 2
    assert payload["result"]["remaining_count"] == 0

    # 业务生效且只生效一次
    assert _issue_ids(world, PRJ) == []
    events = _events(world, "issue.batch_deleted")
    assert len(events) == 1
    event_payload = json.loads(events[0]["payload_json"])
    assert event_payload["requested_by"] == MAINTAINER
    assert event_payload["approved_by"] == OWNER
    assert event_payload["approval_id"] == approval_id

    row = _approvals(world, action="issue:delete")[0]
    assert row["status"] == "approved"
    assert row["decided_by"] == OWNER
    assert row["decided_by_name"]
    assert row["resolved_at"]

    # 重复 approve 幂等返回，不重复执行
    repeat = _call(
        world,
        "POST",
        f"/v1/projects/{PRJ}/approval-requests/{approval_id}/decision",
        token=owner,
        body={"decision": "approve"},
    )
    assert repeat.status == 200, repeat.payload
    assert repeat.payload["status"] == "approved"
    assert len(_events(world, "issue.batch_deleted")) == 1

    # 冲突决定 409
    conflict = _call(
        world,
        "POST",
        f"/v1/projects/{PRJ}/approval-requests/{approval_id}/decision",
        token=owner,
        body={"decision": "reject"},
    )
    assert conflict.status == 409, conflict.payload
    assert conflict.payload["code"] == "approval_already_decided"

    # 凭据不进审批记录 / 响应
    for text in (json.dumps(payload, ensure_ascii=False), row["context"], row["decided_by"]):
        assert owner not in text or text == row["decided_by"]
        assert maint not in text or row["requester"] == maint
    assert owner not in row["context"]
    assert maint not in row["context"]


def test_approve_project_delete_executes_once(world: World):
    owner = _token(world, OWNER)
    created = _request_project_delete(world)
    assert created.status == 202, created.payload
    approval_id = created.payload["approval_id"]

    approved = _call(
        world,
        "POST",
        f"/v1/projects/{PRJ_EMPTY}/approval-requests/{approval_id}/decision",
        token=owner,
        body={"decision": "approve"},
    )
    assert approved.status == 200, approved.payload
    assert approved.payload["status"] == "approved"
    assert approved.payload["result"]["deleted"] is True
    assert _project_exists(world, PRJ_EMPTY) is False

    events = _events(world, "project.deleted")
    assert len(events) == 1
    event_payload = json.loads(events[0]["payload_json"])
    assert event_payload["requested_by"] == MAINTAINER
    assert event_payload["approved_by"] == OWNER

    repeat = _call(
        world,
        "POST",
        f"/v1/projects/{PRJ_EMPTY}/approval-requests/{approval_id}/decision",
        token=owner,
        body={"decision": "approve"},
    )
    # 项目已删除，审批行仍可读（approval_requests 不在项目删除清理范围内）
    assert repeat.status == 200, repeat.payload
    assert len(_events(world, "project.deleted")) == 1


def test_reject_does_not_execute_and_is_idempotent(world: World):
    owner = _token(world, OWNER)
    created = _request_batch_delete(world)
    approval_id = created.payload["approval_id"]

    rejected = _call(
        world,
        "POST",
        f"/v1/projects/{PRJ}/approval-requests/{approval_id}/decision",
        token=owner,
        body={"decision": "reject", "reason": "暂不清理"},
    )
    assert rejected.status == 200, rejected.payload
    payload = rejected.payload or {}
    assert payload["status"] == "rejected"
    assert payload["decision"] == "reject"
    assert payload["decided_by"] == OWNER
    assert payload["decision_reason"] == "暂不清理"
    assert "result" not in payload

    # 没有任何业务变更
    assert _issue_ids(world, PRJ) == ["story-1", "story-2"]
    assert _events(world, "issue.batch_deleted") == []
    row = _approvals(world, action="issue:delete")[0]
    assert row["status"] == "rejected"
    assert row["decided_by"] == OWNER

    # 重复 reject 幂等
    again = _call(
        world,
        "POST",
        f"/v1/projects/{PRJ}/approval-requests/{approval_id}/decision",
        token=owner,
        body={"decision": "reject"},
    )
    assert again.status == 200, again.payload
    assert again.payload["status"] == "rejected"

    # 之后再 approve 冲突 409
    late = _call(
        world,
        "POST",
        f"/v1/projects/{PRJ}/approval-requests/{approval_id}/decision",
        token=owner,
        body={"decision": "approve"},
    )
    assert late.status == 409, late.payload
    assert late.payload["code"] == "approval_already_decided"
    assert _issue_ids(world, PRJ) == ["story-1", "story-2"]


# ── 4. 决定权限 / human-only / 自批禁止 ───────────────────────────────


def test_decision_permissions(world: World):
    owner = _token(world, OWNER)
    maint = _token(world, MAINTAINER)
    dev = _token(world, DEVELOPER)
    created = _request_batch_delete(world, token=maint)
    approval_id = created.payload["approval_id"]
    path = f"/v1/projects/{PRJ}/approval-requests/{approval_id}/decision"

    # 非 owner 成员（developer / 另一成员）=> 403 forbidden_role
    for token in (dev, _token(world, MAINTAINER2)):
        denied = _call(world, "POST", path, token=token, body={"decision": "approve"})
        assert denied.status == 403, denied.payload
        assert denied.payload["code"] == "forbidden_role"

    # 非成员 => 404（不泄露项目存在性）
    stranger = _call(
        world,
        "POST",
        path,
        token=_token(world, STRANGER),
        body={"decision": "approve"},
    )
    assert stranger.status == 404
    assert stranger.payload["code"] == "project_not_found"

    # requester 自批显式 403 self_approval
    self_approve = _call(world, "POST", path, token=maint, body={"decision": "approve"})
    assert self_approve.status == 403, self_approve.payload
    assert self_approve.payload["code"] == "self_approval"

    # owner 自己的身份是 human；审批仍 pending，业务未变
    assert _approvals(world, action="issue:delete")[0]["status"] == "pending"
    assert _issue_ids(world, PRJ) == ["story-1", "story-2"]
    assert owner  # token minted


def test_agent_owner_cannot_decide(world: World):
    # 项目同时有 active human owner 与一个 agent owner；agent owner 不能决定
    agent_owner = "agent-owner"
    world.add_member(agent_owner, "owner", project_id=PRJ)
    agent_token = _token(world, agent_owner, human=False)
    owner = _token(world, OWNER)
    maint = _token(world, MAINTAINER)
    created = _request_batch_delete(world, token=maint)
    approval_id = created.payload["approval_id"]
    path = f"/v1/projects/{PRJ}/approval-requests/{approval_id}/decision"

    denied = _call(world, "POST", path, token=agent_token, body={"decision": "approve"})
    assert denied.status == 403, denied.payload
    assert denied.payload["code"] in {"forbidden_role", "approval_decider_unavailable"}
    assert _approvals(world, action="issue:delete")[0]["status"] == "pending"
    assert _issue_ids(world, PRJ) == ["story-1", "story-2"]

    # 人类 owner 仍可批准
    ok = _call(world, "POST", path, token=owner, body={"decision": "approve"})
    assert ok.status == 200, ok.payload
    assert _issue_ids(world, PRJ) == []


def test_no_active_human_owner_does_not_downgrade(world: World):
    # 只有 agent owner 的项目：maintainer 发起审批被拒（稳定错误，不建请求）
    agent_owner = "agent-only-owner"
    world.add_project("prj-agent", name="agent-owned", project_key="AGNT")
    world.add_member(agent_owner, "owner", project_id="prj-agent")
    world.add_member(MAINTAINER, "maintainer", project_id="prj-agent")
    world.add_story("agent-story", "prj-agent")
    maint = _token(world, MAINTAINER)
    world.add_account(agent_owner, kind="agent", status="active")

    response = _call(
        world,
        "POST",
        "/v1/projects/prj-agent/issues/batch-delete",
        token=maint,
        body={"all": True, "expected_count": 1, "reason": "清理"},
    )
    assert response.status == 403, response.payload
    assert response.payload["code"] == "approval_decider_unavailable"
    assert _approvals(world) == []
    assert _issue_ids(world, "prj-agent") == ["agent-story"]

    # 已有 approvals 但项目 owner 变成无 active human：非 requester 成员决定时
    # 返回 approval_decider_unavailable（不降级放行）
    world.add_member(DEVELOPER, "maintainer", project_id=PRJ_EMPTY)
    created = _request_project_delete(world)
    assert created.status == 202, created.payload
    approval_id = created.payload["approval_id"]
    world.add_account(OWNER, kind="human", status="disabled")
    other = _token(world, DEVELOPER)
    decision = _call(
        world,
        "POST",
        f"/v1/projects/{PRJ_EMPTY}/approval-requests/{approval_id}/decision",
        token=other,
        body={"decision": "approve"},
    )
    assert decision.status == 403, decision.payload
    assert decision.payload["code"] == "approval_decider_unavailable"
    assert _project_exists(world, PRJ_EMPTY) is True


# ── 5. 过期 ────────────────────────────────────────────────────────────


def test_expired_request_cannot_be_decided(world: World):
    t0 = int(time.time() * 1000)
    world.app._now = lambda: t0  # type: ignore[method-assign]
    owner = _token(world, OWNER)
    created = _request_batch_delete(world)
    assert created.status == 202, created.payload
    approval_id = created.payload["approval_id"]
    assert created.payload["expires_at_ms"] == t0 + project_actions.APPROVAL_TTL_SECONDS * 1000

    # 超过 TTL
    world.app._now = lambda: t0 + project_actions.APPROVAL_TTL_SECONDS * 1000 + 1  # type: ignore[method-assign]
    path = f"/v1/projects/{PRJ}/approval-requests/{approval_id}/decision"

    expired = _call(world, "POST", path, token=owner, body={"decision": "approve"})
    assert expired.status == 409, expired.payload
    assert expired.payload["code"] == "approval_expired"

    assert _issue_ids(world, PRJ) == ["story-1", "story-2"]
    assert _events(world, "issue.batch_deleted") == []
    row = _approvals(world, action="issue:delete")[0]
    assert row["status"] == "expired"
    assert row["resolved_at"]

    # 已过期状态稳定；再次决定仍是 approval_expired
    again = _call(world, "POST", path, token=owner, body={"decision": "approve"})
    assert again.status == 409, again.payload
    assert again.payload["code"] == "approval_expired"

    # 读侧也投影为 expired（含 status 过滤）
    detail = _call(
        world,
        "GET",
        f"/v1/projects/{PRJ}/approval-requests/{approval_id}",
        token=owner,
    )
    assert detail.status == 200 and detail.payload["status"] == "expired"
    listing = _call(
        world,
        "GET",
        f"/v1/projects/{PRJ}/approval-requests?status=expired",
        token=owner,
    )
    assert [item["approval_id"] for item in listing.payload["items"]] == [approval_id]


# ── 6. 并发决定：恰好执行一次 ──────────────────────────────────────────


def test_concurrent_approve_executes_exactly_once(world: World):
    owner = _token(world, OWNER)
    maint = _token(world, MAINTAINER)
    created = _request_batch_delete(world, token=maint)
    approval_id = created.payload["approval_id"]
    path = f"/v1/projects/{PRJ}/approval-requests/{approval_id}/decision"

    barrier = threading.Barrier(2)
    results: list[Any] = []
    lock = threading.Lock()

    def worker() -> None:
        headers = {
            "Authorization": f"Bearer {owner}",
            "Content-Type": "application/json",
        }
        body = json.dumps({"decision": "approve"}).encode("utf-8")
        barrier.wait()
        response = world.app.handle("POST", path, headers, body)
        with lock:
            results.append(response)

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert len(results) == 2
    statuses = sorted(response.status for response in results)
    assert all(status in (200, 409) for status in statuses), [
        (response.status, response.payload) for response in results
    ]
    assert 200 in statuses

    assert _issue_ids(world, PRJ) == []
    events = _events(world, "issue.batch_deleted")
    assert len(events) == 1
    row = _approvals(world, action="issue:delete")[0]
    assert row["status"] == "approved"


# ── 7. 执行失败：不伪装成功、不留半截业务变更 ─────────────────────────


def test_execution_failure_is_atomic_and_recorded_as_failed(world: World):
    owner = _token(world, OWNER)
    maint = _token(world, MAINTAINER)

    # 非空项目：maintainer 可以发起 project:delete 请求（角色校验在前，目标
    # 前置条件「项目非空」在执行时检查）
    non_empty_created = _call(
        world,
        "DELETE",
        f"/v1/projects/{PRJ}",
        token=maint,
        body={"reason": "删非空项目"},
    )
    assert non_empty_created.status == 202, non_empty_created.payload
    fail_id = non_empty_created.payload["approval_id"]
    result = _call(
        world,
        "POST",
        f"/v1/projects/{PRJ}/approval-requests/{fail_id}/decision",
        token=owner,
        body={"decision": "approve"},
    )
    assert result.status == 409, result.payload
    assert result.payload["code"] == "approval_execution_failed"
    assert result.payload["details"]["cause_code"] == "project_not_empty"
    assert result.payload["details"]["status"] == "failed"

    # 项目与 Issue 原样（没有半截业务变更）
    assert _project_exists(world, PRJ) is True
    assert _issue_ids(world, PRJ) == ["story-1", "story-2"]
    assert _events(world, "project.deleted") == []
    row = [r for r in _approvals(world, action="project:delete") if r["id"] == fail_id][0]
    assert row["status"] == "failed"
    assert row["decision"] == "approve"
    assert row["decided_by"] == OWNER
    ctx = json.loads(row["context"])
    assert ctx["execution_error"]["code"] == "project_not_empty"

    # 重复 approve 稳定返回 execution_failed；冲突 reject 仍是 already_decided
    path = f"/v1/projects/{PRJ}/approval-requests/{fail_id}/decision"
    repeat = _call(world, "POST", path, token=owner, body={"decision": "approve"})
    assert repeat.status == 409
    assert repeat.payload["code"] == "approval_execution_failed"
    conflict = _call(world, "POST", path, token=owner, body={"decision": "reject"})
    assert conflict.status == 409
    assert conflict.payload["code"] == "approval_already_decided"


def test_execution_failure_batch_delete_leaves_no_partial_deletion(world: World):
    owner = _token(world, OWNER)
    maint = _token(world, MAINTAINER)
    created = _request_batch_delete(world, token=maint)
    approval_id = created.payload["approval_id"]

    # 请求创建后有新 Issue ⇒ expected_count 在执行时失配
    world.add_story("story-3", PRJ, title="three")

    result = _call(
        world,
        "POST",
        f"/v1/projects/{PRJ}/approval-requests/{approval_id}/decision",
        token=owner,
        body={"decision": "approve"},
    )
    assert result.status == 409, result.payload
    assert result.payload["code"] == "approval_execution_failed"
    assert result.payload["details"]["cause_code"] == "issue_batch_count_mismatch"

    # 三条 Issue 一条都没删
    assert _issue_ids(world, PRJ) == ["story-1", "story-2", "story-3"]
    assert _events(world, "issue.batch_deleted") == []
    row = _approvals(world, action="issue:delete")[0]
    assert row["status"] == "failed"
