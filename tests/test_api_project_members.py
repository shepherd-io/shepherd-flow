"""#128 · 项目成员查询、角色变更与撤销的 HTTP API。

覆盖 issue #128 四条执行标准：授权 manager 给绑定 agent 授 reporter（readback 一致、
agent 可建 issue、其他项目不受影响）；未授权 caller 403/404、stale 编辑 409、同
Idempotency-Key 重试不重复事件；撤销后旧凭据受保护调用被拒、其他成员资格保留；
portal 全流程只走 HTTP。另覆盖 last-owner 保护、owner 授予约束（propose/approve +
审批 202 执行一次）、分页与查询可见性、成员事件读回。
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any

import _flow_foundation_db as fx  # noqa: F401  (与其它 API 测试同一引导)
import pytest
from _api_world import World

PRJ = "prj-1"
PRJ2 = "prj-2"
OWNER = "human-owner"
OWNER2 = "human-owner-2"
MAINT = "human-maint"
DEV = "human-dev"
STRANGER = "human-stranger"
AGENT = "agent-1"
AGENT2 = "agent-2"
SUB_AGENT = "agent-sub"


def _call(
    world: World,
    method: str,
    path: str,
    *,
    token: str,
    body: dict[str, Any] | None = None,
    idem: str | None = None,
    if_match: str | None = None,
):
    headers: dict[str, str] = {"Authorization": f"Bearer {token}"}
    payload = b""
    if body is not None:
        headers["Content-Type"] = "application/json"
        payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
    if idem is not None:
        headers["Idempotency-Key"] = idem
    if if_match is not None:
        headers["If-Match"] = if_match
    return world.app.handle(method, path, headers, payload)


def _db(world: World) -> sqlite3.Connection:
    conn = sqlite3.connect(world.db_path)
    conn.row_factory = sqlite3.Row
    return conn


def _member_events(world: World, project_id: str = PRJ) -> list[sqlite3.Row]:
    conn = _db(world)
    try:
        return conn.execute(
            "SELECT * FROM domain_events WHERE resource_type = 'project'"
            " AND resource_id = ? AND action LIKE 'member.%' ORDER BY id",
            (project_id,),
        ).fetchall()
    finally:
        conn.close()


def _member_row(world: World, uid: str, project_id: str = PRJ) -> sqlite3.Row | None:
    conn = _db(world)
    try:
        return conn.execute(
            "SELECT * FROM project_members WHERE project_id = ? AND uid = ?"
            " AND revoked_at_ms IS NULL ORDER BY granted_at_ms DESC LIMIT 1",
            (project_id, uid),
        ).fetchone()
    finally:
        conn.close()


@pytest.fixture()
def world(tmp_path):
    w = World(tmp_path)
    try:
        w.add_project(PRJ, name="member-test", project_key="MEMB")
        w.add_project(PRJ2, name="other-test", project_key="OTHR")
        for pid in (PRJ, PRJ2):
            w.add_member(OWNER, "owner", project_id=pid, granted_at_ms=1_700_000_000_000)
            w.add_member(OWNER2, "owner", project_id=pid, granted_at_ms=1_700_000_000_001)
        w.add_member(MAINT, "maintainer", project_id=PRJ, granted_at_ms=1_700_000_000_002)
        w.add_member(DEV, "developer", project_id=PRJ, granted_at_ms=1_700_000_000_003)
        for uid in (OWNER, OWNER2, MAINT, DEV, STRANGER):
            w.add_account(uid, kind="human", status="active")
        # agent-1 的归属绑定 owner 不是项目 owner（避免撞「不可授给自己的子 agent」）
        w.mint(AGENT, kind="agent", label=AGENT, binding_owner="agent-1-owner")
        w.mint(AGENT2, kind="agent", label=AGENT2, binding_owner="agent-2-owner")
        w.mint(SUB_AGENT, kind="agent", label=SUB_AGENT, binding_owner=OWNER)
        w.add_account(SUB_AGENT, kind="agent", status="active", owner_uid=OWNER)
        yield w
    finally:
        w.close()


def _token(world: World, uid: str, *, kind: str = "human") -> str:
    return world.mint(uid, kind=kind, label=uid)


# ── 1. 授权 manager 给绑定 agent 授 reporter ─────────────────────────────


def test_owner_grants_reporter_to_bound_agent_and_readback_matches(world: World):
    owner_tok = _token(world, OWNER)
    agent_tok = _token(world, AGENT, kind="agent")
    created = _call(
        world,
        "PUT",
        f"/v1/projects/{PRJ}/members/{AGENT}",
        token=owner_tok,
        idem="member-add-agent-1",
        body={"role": "reporter", "reason": "portal 添加绑定 agent", "expected_revision": 0},
    )
    assert created.status == 201, created.payload
    assert created.payload["uid"] == AGENT
    assert created.payload["role"] == "reporter"
    assert created.payload["status"] == "active"
    assert created.payload["granted_by"] == OWNER
    revision = created.payload["revision"]
    assert revision > 0
    assert created.payload["granted_at_ms"] == revision
    assert "issue:create" in created.payload["permitted_actions"]
    assert "project:member_manage" not in created.payload["permitted_actions"]
    assert created.headers.get("ETag") == f'"rev={revision}"'

    # readback：单成员 + 列表一致
    detail = world.get(f"/v1/projects/{PRJ}/members/{AGENT}", token=owner_tok)
    assert detail.status == 200
    assert detail.payload == created.payload
    assert detail.headers.get("ETag") == f'"rev={revision}"'
    listing = world.get(f"/v1/projects/{PRJ}/members", token=owner_tok)
    assert listing.status == 200
    found = [item for item in listing.payload["items"] if item["uid"] == AGENT]
    assert len(found) == 1
    assert found[0]["role"] == "reporter"
    assert found[0]["revision"] == revision

    # agent 自己也可以读回（reporter 的 project:read）
    as_agent = world.get(f"/v1/projects/{PRJ}/members/{AGENT}", token=agent_tok)
    assert as_agent.status == 200
    assert as_agent.payload["role"] == "reporter"

    # 绑定 agent 在 scope 允许时可创建 issue（reporter 档的 issue:create）
    issue = _call(
        world,
        "POST",
        f"/v1/projects/{PRJ}/issues",
        token=agent_tok,
        idem="member-agent-issue-1",
        body={"title": "agent 新建的工作项", "type": "bug"},
    )
    assert issue.status == 201, issue.payload

    # 其他项目不受影响：agent 不是 PRJ2 成员
    other = world.get(f"/v1/projects/{PRJ2}/members", token=owner_tok)
    assert all(item["uid"] != AGENT for item in other.payload["items"])
    assert world.get(f"/v1/projects/{PRJ2}/members/{AGENT}", token=owner_tok).status == 404
    denied = world.get(f"/v1/projects/{PRJ2}/issues", token=agent_tok)
    assert denied.status == 404

    # 事件读回：member.granted
    events = world.get(f"/v1/projects/{PRJ}/members/events", token=owner_tok)
    assert events.status == 200
    granted = [e for e in events.payload["items"] if e["action"] == "member.granted"]
    assert any(
        e["payload"].get("subject_uid") == AGENT
        and e["payload"].get("role") == "reporter"
        and e["payload"].get("reason") == "portal 添加绑定 agent"
        for e in granted
    )


def test_readback_role_change_and_revision_monotonic(world: World):
    owner_tok = _token(world, OWNER)
    first = _call(
        world,
        "PUT",
        f"/v1/projects/{PRJ}/members/{AGENT}",
        token=owner_tok,
        idem="member-add-1",
        body={"role": "reporter", "expected_revision": 0},
    )
    assert first.status == 201
    rev1 = first.payload["revision"]

    changed = _call(
        world,
        "PUT",
        f"/v1/projects/{PRJ}/members/{AGENT}",
        token=owner_tok,
        idem="member-change-1",
        body={"role": "developer", "reason": "晋升", "expected_revision": rev1},
    )
    assert changed.status == 200, changed.payload
    assert changed.payload["role"] == "developer"
    assert changed.payload["revision"] > rev1
    assert changed.headers.get("ETag") == f'"rev={changed.payload["revision"]}"'

    detail = world.get(f"/v1/projects/{PRJ}/members/{AGENT}", token=owner_tok)
    assert detail.payload["role"] == "developer"
    assert detail.payload["revision"] == changed.payload["revision"]


# ── 2. 未授权 caller / stale / 幂等 ──────────────────────────────────────


def test_unauthorized_callers_and_validation(world: World):
    owner_tok = _token(world, OWNER)
    dev_tok = _token(world, DEV)
    stranger_tok = _token(world, STRANGER)
    agent_tok = _token(world, AGENT, kind="agent")

    # 非成员 ⇒ 404（不泄露项目 / 成员存在性）
    hidden = _call(
        world,
        "PUT",
        f"/v1/projects/{PRJ}/members/{AGENT}",
        token=stranger_tok,
        idem="member-stranger-1",
        body={"role": "reporter", "expected_revision": 0},
    )
    assert hidden.status == 404

    # 低于 maintainer ⇒ 403 forbidden_role
    dev = _call(
        world,
        "PUT",
        f"/v1/projects/{PRJ}/members/{AGENT}",
        token=dev_tok,
        idem="member-dev-1",
        body={"role": "reporter", "expected_revision": 0},
    )
    assert dev.status == 403
    assert dev.payload["code"] == "forbidden_role"

    # 智能体（reporter 角色 + 未授权 member_manage 作用域）⇒ 403
    agent_denied = _call(
        world,
        "PUT",
        f"/v1/projects/{PRJ}/members/{AGENT2}",
        token=agent_tok,
        idem="member-agent-denied-1",
        body={"role": "reporter", "expected_revision": 0},
    )
    assert agent_denied.status == 403
    assert agent_denied.payload["code"] in {"forbidden_role", "grant_missing"}

    # 缺 Idempotency-Key ⇒ 400
    no_key = _call(
        world,
        "PUT",
        f"/v1/projects/{PRJ}/members/{AGENT}",
        token=owner_tok,
        body={"role": "reporter", "expected_revision": 0},
    )
    assert no_key.status == 400
    assert no_key.payload["code"] == "idempotency_key_required"

    # 缺条件版本 ⇒ 400
    no_rev = _call(
        world,
        "PUT",
        f"/v1/projects/{PRJ}/members/{AGENT}",
        token=owner_tok,
        idem="member-norev-1",
        body={"role": "reporter"},
    )
    assert no_rev.status == 400
    assert no_rev.payload["code"] == "invalid_argument"
    assert no_rev.payload["details"]["reason"] == "expected_revision_required"

    # 非法角色 ⇒ 400 invalid_role
    bad_role = _call(
        world,
        "PUT",
        f"/v1/projects/{PRJ}/members/{AGENT}",
        token=owner_tok,
        idem="member-badrole-1",
        body={"role": "superuser", "expected_revision": 0},
    )
    assert bad_role.status == 400
    assert bad_role.payload["code"] == "invalid_role"

    # 主体没被改动
    assert world.get(f"/v1/projects/{PRJ}/members/{AGENT}", token=owner_tok).status == 404


def test_stale_edit_conflicts_and_idempotent_retry_writes_one_event(world: World):
    owner_tok = _token(world, OWNER)
    created = _call(
        world,
        "PUT",
        f"/v1/projects/{PRJ}/members/{AGENT}",
        token=owner_tok,
        idem="member-idem-add",
        body={"role": "reporter", "expected_revision": 0},
    )
    assert created.status == 201
    rev = created.payload["revision"]

    # stale 版本 ⇒ 409 revision_conflict（带 current_revision）
    stale = _call(
        world,
        "PUT",
        f"/v1/projects/{PRJ}/members/{AGENT}",
        token=owner_tok,
        idem="member-stale-1",
        body={"role": "developer", "expected_revision": rev + 12345},
    )
    assert stale.status == 409
    assert stale.payload["code"] == "revision_conflict"
    assert stale.payload["details"]["current_revision"] == rev

    # If-Match 同样可用；与 body 版本不一致 ⇒ 400
    mismatch = _call(
        world,
        "PUT",
        f"/v1/projects/{PRJ}/members/{AGENT}",
        token=owner_tok,
        idem="member-mismatch-1",
        if_match=f'"rev={rev}"',
        body={"role": "developer", "expected_revision": rev + 1},
    )
    assert mismatch.status == 400
    assert mismatch.payload["details"]["reason"] == "expected_revision_mismatch"

    # If-Match 单用即可（成功变更）
    changed = _call(
        world,
        "PUT",
        f"/v1/projects/{PRJ}/members/{AGENT}",
        token=owner_tok,
        idem="member-ifmatch-1",
        if_match=f'"rev={rev}"',
        body={"role": "developer", "reason": "升档"},
    )
    assert changed.status == 200, changed.payload
    rev2 = changed.payload["revision"]
    assert changed.payload["role"] == "developer"

    events_before = len(_member_events(world))

    # 同 key + 同 body 重试 ⇒ 回放，不重复事件、不再涨版本
    replay = _call(
        world,
        "PUT",
        f"/v1/projects/{PRJ}/members/{AGENT}",
        token=owner_tok,
        idem="member-ifmatch-1",
        if_match=f'"rev={rev}"',
        body={"role": "developer", "reason": "升档"},
    )
    assert replay.status == 200
    assert replay.payload == changed.payload
    assert len(_member_events(world)) == events_before

    # 同 key + 不同 body ⇒ 409 idempotency_mismatch
    conflict = _call(
        world,
        "PUT",
        f"/v1/projects/{PRJ}/members/{AGENT}",
        token=owner_tok,
        idem="member-ifmatch-1",
        body={"role": "maintainer", "reason": "升档", "expected_revision": rev2},
    )
    assert conflict.status == 409
    assert conflict.payload["code"] == "idempotency_mismatch"

    # 同角色 no-op（新 key）：200、版本不变、不写新事件
    noop = _call(
        world,
        "PUT",
        f"/v1/projects/{PRJ}/members/{AGENT}",
        token=owner_tok,
        idem="member-noop-1",
        body={"role": "developer", "expected_revision": rev2},
    )
    assert noop.status == 200, noop.payload
    assert noop.payload["revision"] == rev2
    assert len(_member_events(world)) == events_before


# ── 3. 撤销成员资格 ──────────────────────────────────────────────────────


def test_revocation_denies_old_credential_keeps_other_memberships(world: World):
    owner_tok = _token(world, OWNER)
    agent_tok = _token(world, AGENT, kind="agent")
    for pid, key in ((PRJ, "rev-add-1"), (PRJ2, "rev-add-2")):
        r = _call(
            world,
            "PUT",
            f"/v1/projects/{pid}/members/{AGENT}",
            token=owner_tok,
            idem=key,
            body={"role": "reporter", "expected_revision": 0},
        )
        assert r.status == 201, r.payload
    # 两个项目都能建 issue
    for pid in (PRJ, PRJ2):
        ok = _call(
            world,
            "POST",
            f"/v1/projects/{pid}/issues",
            token=agent_tok,
            idem=f"rev-issue-{pid}",
            body={"title": "before revoke", "type": "bug"},
        )
        assert ok.status == 201, ok.payload

    rev = world.get(f"/v1/projects/{PRJ}/members/{AGENT}", token=owner_tok).payload["revision"]

    # stale 版本 ⇒ 409，成员还在
    stale = _call(
        world,
        "DELETE",
        f"/v1/projects/{PRJ}/members/{AGENT}",
        token=owner_tok,
        idem="rev-stale-1",
        body={"reason": "remove", "expected_revision": rev + 9},
    )
    assert stale.status == 409
    assert stale.payload["code"] == "revision_conflict"

    deleted = _call(
        world,
        "DELETE",
        f"/v1/projects/{PRJ}/members/{AGENT}",
        token=owner_tok,
        idem="rev-delete-1",
        body={"reason": "离开项目", "expected_revision": rev},
    )
    assert deleted.status == 200, deleted.payload
    assert deleted.payload["deleted"] is True
    assert deleted.payload["status"] == "revoked"
    assert deleted.payload["uid"] == AGENT
    assert deleted.payload["role"] == "reporter"

    # 旧凭据对 PRJ 的受保护调用被拒（读 / 建 issue / 成员列表）
    assert world.get(f"/v1/projects/{PRJ}/issues", token=agent_tok).status == 404
    assert world.get(f"/v1/projects/{PRJ}/members", token=agent_tok).status == 404
    denied_issue = _call(
        world,
        "POST",
        f"/v1/projects/{PRJ}/issues",
        token=agent_tok,
        idem="rev-issue-after",
        body={"title": "after revoke", "type": "bug"},
    )
    assert denied_issue.status == 404

    # 其他项目成员资格保留
    assert world.get(f"/v1/projects/{PRJ2}/members/{AGENT}", token=agent_tok).status == 200
    still = _call(
        world,
        "POST",
        f"/v1/projects/{PRJ2}/issues",
        token=agent_tok,
        idem="rev-issue-prj2",
        body={"title": "other project ok", "type": "bug"},
    )
    assert still.status == 201, still.payload

    # 同 key 重试回放（成员已不存在，仍返回上次 200）
    replay = _call(
        world,
        "DELETE",
        f"/v1/projects/{PRJ}/members/{AGENT}",
        token=owner_tok,
        idem="rev-delete-1",
        body={"reason": "离开项目", "expected_revision": rev},
    )
    assert replay.status == 200
    assert replay.payload == deleted.payload

    # 不存在 / 已撤销 ⇒ 404 member_not_found
    missing = _call(
        world,
        "DELETE",
        f"/v1/projects/{PRJ}/members/{AGENT}",
        token=owner_tok,
        idem="rev-delete-again",
        body={"reason": "again", "expected_revision": rev},
    )
    assert missing.status == 404
    assert missing.payload["code"] == "member_not_found"
    assert world.get(f"/v1/projects/{PRJ}/members/{AGENT}", token=owner_tok).status == 404

    # 撤销事件带 reason / revoked_by
    events = world.get(f"/v1/projects/{PRJ}/members/events", token=owner_tok).payload["items"]
    revoked = [e for e in events if e["action"] == "member.revoked"]
    assert len(revoked) == 1
    assert revoked[0]["payload"]["subject_uid"] == AGENT
    assert revoked[0]["payload"]["reason"] == "离开项目"


def test_cannot_revoke_last_owner(world: World):
    owner_tok = _token(world, OWNER)
    # 先把第二个 owner 从 PRJ 撤掉 → 只剩 OWNER
    rev2 = world.get(f"/v1/projects/{PRJ}/members/{OWNER2}", token=owner_tok).payload["revision"]
    r = _call(
        world,
        "DELETE",
        f"/v1/projects/{PRJ}/members/{OWNER2}",
        token=owner_tok,
        idem="owner-remove-second",
        body={"reason": "合并 owner", "expected_revision": rev2},
    )
    assert r.status == 200, r.payload

    rev_owner = world.get(f"/v1/projects/{PRJ}/members/{OWNER}", token=owner_tok).payload["revision"]
    last = _call(
        world,
        "DELETE",
        f"/v1/projects/{PRJ}/members/{OWNER}",
        token=owner_tok,
        idem="owner-remove-last",
        body={"reason": "试图撤销最后一个 owner", "expected_revision": rev_owner},
    )
    assert last.status == 409
    assert last.payload["code"] == "last_owner"
    assert world.get(f"/v1/projects/{PRJ}/members/{OWNER}", token=owner_tok).status == 200


# ── 4. 审批 202 → 批准执行一次；owner 授予约束 ──────────────────────────


def test_maintainer_requests_membership_change_and_owner_approves_once(world: World):
    maint_tok = _token(world, MAINT)
    owner_tok = _token(world, OWNER)
    raised = _call(
        world,
        "PUT",
        f"/v1/projects/{PRJ}/members/{AGENT}",
        token=maint_tok,
        idem="maint-raise-1",
        body={"role": "reporter", "reason": "maintainer 提名", "expected_revision": 0},
    )
    assert raised.status == 202, raised.payload
    approval_id = raised.payload["approval_id"]
    assert raised.payload["action"] == "project:member_manage"
    assert raised.payload["status"] == "pending"
    assert raised.payload["project_id"] == PRJ
    # 202 无业务副作用：成员未变、无成员事件
    assert world.get(f"/v1/projects/{PRJ}/members/{AGENT}", token=owner_tok).status == 404
    assert _member_events(world) == []

    decided = _call(
        world,
        "POST",
        f"/v1/projects/{PRJ}/approval-requests/{approval_id}/decision",
        token=owner_tok,
        body={"decision": "approve", "reason": "同意"},
    )
    assert decided.status == 200, decided.payload
    assert decided.payload["status"] == "approved"

    member = world.get(f"/v1/projects/{PRJ}/members/{AGENT}", token=owner_tok)
    assert member.status == 200
    assert member.payload["role"] == "reporter"

    events = _member_events(world)
    granted = [e for e in events if e["action"] == "member.granted"]
    assert len(granted) == 1
    payload = json.loads(granted[0]["payload_json"])
    assert payload["subject_uid"] == AGENT
    assert payload["requested_by"] == MAINT
    assert payload["approved_by"] == OWNER
    assert payload["approval_id"] == approval_id

    # 重复批准 = 幂等 200，不重复执行
    replay = _call(
        world,
        "POST",
        f"/v1/projects/{PRJ}/approval-requests/{approval_id}/decision",
        token=owner_tok,
        body={"decision": "approve", "reason": "同意"},
    )
    assert replay.status == 200
    assert len([e for e in _member_events(world) if e["action"] == "member.granted"]) == 1

    # maintainer 发起撤销 → 202；owner 批准后执行一次
    rev = member.payload["revision"]
    revoked_raise = _call(
        world,
        "DELETE",
        f"/v1/projects/{PRJ}/members/{AGENT}",
        token=maint_tok,
        idem="maint-raise-del-1",
        body={"reason": "移除", "expected_revision": rev},
    )
    assert revoked_raise.status == 202, revoked_raise.payload
    assert world.get(f"/v1/projects/{PRJ}/members/{AGENT}", token=owner_tok).status == 200
    decided2 = _call(
        world,
        "POST",
        f"/v1/projects/{PRJ}/approval-requests/{revoked_raise.payload['approval_id']}/decision",
        token=owner_tok,
        body={"decision": "approve"},
    )
    assert decided2.status == 200, decided2.payload
    assert world.get(f"/v1/projects/{PRJ}/members/{AGENT}", token=owner_tok).status == 404
    revoked_events = [
        e for e in _member_events(world) if e["action"] == "member.revoked"
    ]
    assert len(revoked_events) == 1
    rp = json.loads(revoked_events[0]["payload_json"])
    assert rp["requested_by"] == MAINT
    assert rp["approved_by"] == OWNER


def test_approval_with_stale_revision_fails_without_side_effects(world: World):
    maint_tok = _token(world, MAINT)
    owner_tok = _token(world, OWNER)
    raised = _call(
        world,
        "PUT",
        f"/v1/projects/{PRJ}/members/{AGENT}",
        token=maint_tok,
        idem="maint-raise-stale",
        body={"role": "reporter", "reason": "提名", "expected_revision": 0},
    )
    assert raised.status == 202
    # 审批前 owner 直接先把成员加上（版本线前进）
    direct = _call(
        world,
        "PUT",
        f"/v1/projects/{PRJ}/members/{AGENT}",
        token=owner_tok,
        idem="owner-add-race",
        body={"role": "developer", "expected_revision": 0},
    )
    assert direct.status == 201
    before_events = len(_member_events(world))
    decided = _call(
        world,
        "POST",
        f"/v1/projects/{PRJ}/approval-requests/{raised.payload['approval_id']}/decision",
        token=owner_tok,
        body={"decision": "approve"},
    )
    assert decided.status == 409
    assert decided.payload["code"] == "approval_execution_failed"
    # 原成员角色不变、没有多写事件
    member = world.get(f"/v1/projects/{PRJ}/members/{AGENT}", token=owner_tok)
    assert member.payload["role"] == "developer"
    assert len(_member_events(world)) == before_events


def test_owner_role_grant_goes_through_human_approval_and_propose_approve(world: World):
    owner_tok = _token(world, OWNER)
    owner2_tok = _token(world, OWNER2)
    created = _call(
        world,
        "PUT",
        f"/v1/projects/{PRJ}/members/{AGENT}",
        token=owner_tok,
        idem="owner-seed-agent",
        body={"role": "reporter", "expected_revision": 0},
    )
    assert created.status == 201
    rev = created.payload["revision"]

    # 即使调用者是 owner，授予 owner 角色也必须走人类审批（不静默提权）
    raised = _call(
        world,
        "PUT",
        f"/v1/projects/{PRJ}/members/{AGENT}",
        token=owner_tok,
        idem="owner-grant-owner-1",
        body={"role": "owner", "reason": "共同 owner", "expected_revision": rev},
    )
    assert raised.status == 202, raised.payload
    assert world.get(f"/v1/projects/{PRJ}/members/{AGENT}", token=owner_tok).payload["role"] == "reporter"

    approval_id = raised.payload["approval_id"]
    # 不能自批
    self_decide = _call(
        world,
        "POST",
        f"/v1/projects/{PRJ}/approval-requests/{approval_id}/decision",
        token=owner_tok,
        body={"decision": "approve"},
    )
    assert self_decide.status == 403
    assert self_decide.payload["code"] == "self_approval"

    decided = _call(
        world,
        "POST",
        f"/v1/projects/{PRJ}/approval-requests/{approval_id}/decision",
        token=owner2_tok,
        body={"decision": "approve"},
    )
    assert decided.status == 200, decided.payload
    member = world.get(f"/v1/projects/{PRJ}/members/{AGENT}", token=owner2_tok)
    assert member.status == 200
    assert member.payload["role"] == "owner"

    actions = [e["action"] for e in _member_events(world)]
    assert "member.proposed" in actions
    assert "member.approved" in actions
    approved_change = [
        json.loads(e["payload_json"])
        for e in _member_events(world)
        if e["action"] in ("member.granted", "member.role_changed")
    ][-1]
    assert approved_change.get("approved_by") == OWNER2
    assert approved_change.get("approval_id") == approval_id


def test_self_escalation_and_sub_agent_grants_are_rejected(world: World):
    """自改角色仍 403 self_escalation；**契约变更（#354）**：owner 授给自己拥有的
    智能体（``SUB_AGENT``，归属 OWNER）不再被 ``grant_to_sub_agent`` 拦 ——
    成员写路径经委托位放行（目标归属调用者 + 请求角色 ≤ 调用者角色 + 天花板），
    直接 201。``authz.grant`` / ``authz.propose_grant`` 的默认 ``grant_to_sub_agent``
    语义不变（CLI / 邀请等调用点见 tests/test_flow_authz.py）。
    """
    owner_tok = _token(world, OWNER)
    # 自改角色（owner 改自己）⇒ 403 self_escalation
    own_rev = world.get(f"/v1/projects/{PRJ}/members/{OWNER}", token=owner_tok).payload["revision"]
    self_change = _call(
        world,
        "PUT",
        f"/v1/projects/{PRJ}/members/{OWNER}",
        token=owner_tok,
        idem="self-escalate-1",
        body={"role": "maintainer", "reason": "自改", "expected_revision": own_rev},
    )
    assert self_change.status == 403
    assert self_change.payload["code"] == "self_escalation"

    # #354 · 授给自己拥有的智能体（SUB_AGENT 归属 OWNER）⇒ 委托路径放行 201
    sub_grant = _call(
        world,
        "PUT",
        f"/v1/projects/{PRJ}/members/{SUB_AGENT}",
        token=owner_tok,
        idem="sub-agent-grant-1",
        body={"role": "reporter", "reason": "子 agent", "expected_revision": 0},
    )
    assert sub_grant.status == 201, sub_grant.payload
    assert sub_grant.payload["role"] == "reporter"
    assert sub_grant.payload["granted_by"] == OWNER
    row = _member_row(world, SUB_AGENT)
    assert row is not None and row["role"] == "reporter"


# ── 5. 分页 / 可见性 ─────────────────────────────────────────────────────


def test_member_list_pagination_and_visibility(world: World):
    owner_tok = _token(world, OWNER)
    stranger_tok = _token(world, STRANGER)
    for i in range(5):
        uid = f"agent-page-{i}"
        world.mint(uid, kind="agent", label=uid, binding_owner=f"page-owner-{i}")
        r = _call(
            world,
            "PUT",
            f"/v1/projects/{PRJ}/members/{uid}",
            token=owner_tok,
            idem=f"page-add-{i}",
            body={"role": "reporter", "expected_revision": 0},
        )
        assert r.status == 201, r.payload

    collected: list[str] = []
    cursor: str | None = None
    pages = 0
    while True:
        url = f"/v1/projects/{PRJ}/members?limit=2"
        if cursor:
            url += f"&cursor={cursor}"
        page = world.get(url, token=owner_tok)
        assert page.status == 200, page.payload
        pages += 1
        collected.extend(item["uid"] for item in page.payload["items"])
        cursor = page.payload["next_cursor"]
        if not cursor:
            break
    assert pages >= 3
    assert len(collected) == len(set(collected)) == 9  # 5 agent + 4 seed human
    assert set(collected) == {OWNER, OWNER2, MAINT, DEV, *[f"agent-page-{i}" for i in range(5)]}

    # 跨项目复用游标 ⇒ 400 invalid_cursor
    first = world.get(f"/v1/projects/{PRJ}/members?limit=2", token=owner_tok)
    other = world.get(
        f"/v1/projects/{PRJ2}/members?limit=2&cursor={first.payload['next_cursor']}",
        token=owner_tok,
    )
    assert other.status == 400
    assert other.payload["code"] == "invalid_cursor"

    # 非成员：列表 / 单成员 / 事件 全部 404（不泄露项目成员）
    assert world.get(f"/v1/projects/{PRJ}/members", token=stranger_tok).status == 404
    assert world.get(f"/v1/projects/{PRJ}/members/{OWNER}", token=stranger_tok).status == 404
    assert world.get(f"/v1/projects/{PRJ}/members/events", token=stranger_tok).status == 404
    assert world.get(f"/v1/projects/{PRJ}/members/{AGENT}", token=owner_tok).status == 404


def test_member_events_pagination_and_after_cursor(world: World):
    owner_tok = _token(world, OWNER)
    r = _call(
        world,
        "PUT",
        f"/v1/projects/{PRJ}/members/{AGENT}",
        token=owner_tok,
        idem="evt-add-1",
        body={"role": "reporter", "expected_revision": 0},
    )
    assert r.status == 201
    rev = r.payload["revision"]
    r2 = _call(
        world,
        "PUT",
        f"/v1/projects/{PRJ}/members/{AGENT}",
        token=owner_tok,
        idem="evt-change-1",
        body={"role": "developer", "expected_revision": rev},
    )
    assert r2.status == 200

    page1 = world.get(f"/v1/projects/{PRJ}/members/events?limit=1", token=owner_tok)
    assert page1.status == 200
    assert len(page1.payload["items"]) == 1
    assert page1.payload["next_after"] == page1.payload["items"][0]["id"]
    page2 = world.get(
        f"/v1/projects/{PRJ}/members/events?after={page1.payload['next_after']}",
        token=owner_tok,
    )
    assert page2.status == 200
    assert len(page2.payload["items"]) >= 1
    actions = [page1.payload["items"][0]["action"], *[e["action"] for e in page2.payload["items"]]]
    assert "member.granted" in actions
    assert "member.role_changed" in actions

    bad = world.get(f"/v1/projects/{PRJ}/members/events?after=-1", token=owner_tok)
    assert bad.status == 400


# ── 6. #354 · 成员委托自己的智能体 + 项目角色天花板 ──────────────────────


def _owned_agent(world: World, uid: str, *, owner: str) -> str:
    """建一个归属 ``owner`` 的 agent（账号 + 归属绑定）并返回 uid。"""
    world.mint(uid, kind="agent", label=uid, binding_owner=owner)
    return uid


def _put_member(
    world: World,
    project_id: str,
    target: str,
    role: str,
    *,
    token: str,
    idem: str,
    expected: int,
):
    return _call(
        world,
        "PUT",
        f"/v1/projects/{project_id}/members/{target}",
        token=token,
        idem=idem,
        body={"role": role, "reason": "portal 申请项目角色", "expected_revision": expected},
    )


def test_reporter_and_developer_delegate_own_agent_up_to_their_own_role(world: World):
    """#354 矩阵（reporter / developer 行）：成员给自己拥有的智能体授 ≤ 自身角色 ⇒
    直接执行（201/200）；高于自身角色、他人智能体仍按既有 403 ``forbidden_role`` 路径。
    """
    reporter = "human-reporter"
    world.add_account(reporter, kind="human", status="active")
    world.add_member(reporter, "reporter", project_id=PRJ, granted_at_ms=1_700_000_000_010)
    rep_tok = _token(world, reporter)
    rep_agent = _owned_agent(world, "agent-rep-1", owner=reporter)

    first = _put_member(
        world, PRJ, rep_agent, "reporter", token=rep_tok, idem="rep-own-1", expected=0
    )
    assert first.status == 201, first.payload
    assert first.payload["role"] == "reporter"
    assert first.payload["granted_by"] == reporter
    row = _member_row(world, rep_agent)
    assert row is not None and row["role"] == "reporter"

    # 高于自身角色（developer > reporter）⇒ 既有 403 forbidden_role，成员不变
    higher = _put_member(
        world,
        PRJ,
        rep_agent,
        "developer",
        token=rep_tok,
        idem="rep-own-higher",
        expected=first.payload["revision"],
    )
    assert higher.status == 403
    assert higher.payload["code"] == "forbidden_role"
    row = _member_row(world, rep_agent)
    assert row is not None and row["role"] == "reporter"

    # 他人智能体（归属 DEV）⇒ 既有 403 forbidden_role
    foreign_agent = _owned_agent(world, "agent-of-dev", owner=DEV)
    foreign = _put_member(
        world, PRJ, foreign_agent, "reporter", token=rep_tok, idem="rep-foreign-1", expected=0
    )
    assert foreign.status == 403
    assert foreign.payload["code"] == "forbidden_role"
    assert _member_row(world, foreign_agent) is None

    # developer → 自己的 agent：reporter 201；改 developer 200；maintainer 403
    dev_tok = _token(world, DEV)
    dev_agent = _owned_agent(world, "agent-dev-1", owner=DEV)
    c1 = _put_member(world, PRJ, dev_agent, "reporter", token=dev_tok, idem="dev-own-1", expected=0)
    assert c1.status == 201, c1.payload
    c2 = _put_member(
        world,
        PRJ,
        dev_agent,
        "developer",
        token=dev_tok,
        idem="dev-own-2",
        expected=c1.payload["revision"],
    )
    assert c2.status == 200, c2.payload
    assert c2.payload["role"] == "developer"
    c3 = _put_member(
        world,
        PRJ,
        dev_agent,
        "maintainer",
        token=dev_tok,
        idem="dev-own-3",
        expected=c2.payload["revision"],
    )
    assert c3.status == 403
    assert c3.payload["code"] == "forbidden_role"
    row = _member_row(world, dev_agent)
    assert row is not None and row["role"] == "developer"


def test_maintainer_delegates_own_agent_and_other_agents_keep_approval_path(world: World):
    maint_tok = _token(world, MAINT)
    own_agent = _owned_agent(world, "agent-maint-1", owner=MAINT)
    direct = _put_member(
        world, PRJ, own_agent, "maintainer", token=maint_tok, idem="maint-own-1", expected=0
    )
    assert direct.status == 201, direct.payload
    assert direct.payload["role"] == "maintainer"
    assert direct.payload["granted_by"] == MAINT

    # 他人 agent ⇒ 仍是 202 审批路径（无业务副作用）
    other = _put_member(
        world, PRJ, AGENT, "reporter", token=maint_tok, idem="maint-other-1", expected=0
    )
    assert other.status == 202, other.payload
    assert other.payload["action"] == "project:member_manage"
    assert _member_row(world, AGENT) is None

    # 自己的 agent 但角色高于自身（owner）⇒ 仍走 202 审批路径（不是 403）
    higher = _put_member(
        world,
        PRJ,
        own_agent,
        "owner",
        token=maint_tok,
        idem="maint-own-owner",
        expected=direct.payload["revision"],
    )
    assert higher.status == 202, higher.payload


def test_owner_approval_cannot_break_the_role_ceiling(world: World):
    """天花板在审批执行期同样生效：maintainer 对自己(owner 角色更高)的 agent 申请
    owner 角色 → 202；owner 批准时执行被 403 ``role_exceeds_owner`` 拦住 ⇒ 409
    ``approval_execution_failed``，成员表不变、无成员事件。
    """
    maint_tok = _token(world, MAINT)
    owner_tok = _token(world, OWNER)
    own_agent = _owned_agent(world, "agent-maint-ceil", owner=MAINT)
    raised = _put_member(
        world, PRJ, own_agent, "owner", token=maint_tok, idem="ceil-approve-1", expected=0
    )
    assert raised.status == 202, raised.payload
    decided = _call(
        world,
        "POST",
        f"/v1/projects/{PRJ}/approval-requests/{raised.payload['approval_id']}/decision",
        token=owner_tok,
        body={"decision": "approve"},
    )
    assert decided.status == 409
    assert decided.payload["code"] == "approval_execution_failed"
    assert _member_row(world, own_agent) is None
    assert _member_events(world) == []


def test_role_ceiling_blocks_granting_agent_above_its_human_owner_role(world: World):
    """#354 天花板矩阵：owner 给 agent 授高于其人类 owner 本项目角色的角色 ⇒
    403 ``role_exceeds_owner``（details 含 owner_uid / owner_role / requested_role /
    project_id）；等角色可授；人类 owner 无成员行 ⇒ 不设天花板。
    """
    owner_tok = _token(world, OWNER)
    agent_of_dev = _owned_agent(world, "agent-of-dev-ceil", owner=DEV)

    blocked = _put_member(
        world, PRJ, agent_of_dev, "maintainer", token=owner_tok, idem="ceil-1", expected=0
    )
    assert blocked.status == 403, blocked.payload
    assert blocked.payload["code"] == "role_exceeds_owner"
    details = blocked.payload["details"]
    assert details["owner_uid"] == DEV
    assert details["owner_role"] == "developer"
    assert details["requested_role"] == "maintainer"
    assert details["project_id"] == PRJ
    assert _member_row(world, agent_of_dev) is None

    # agent 的人类 owner 是 reporter 成员：授 developer ⇒ 同上
    reporter = "human-reporter-ceil"
    world.add_account(reporter, kind="human", status="active")
    world.add_member(reporter, "reporter", project_id=PRJ, granted_at_ms=1_700_000_000_020)
    agent_of_rep = _owned_agent(world, "agent-of-rep-ceil", owner=reporter)
    blocked_rep = _put_member(
        world, PRJ, agent_of_rep, "developer", token=owner_tok, idem="ceil-2", expected=0
    )
    assert blocked_rep.status == 403
    assert blocked_rep.payload["code"] == "role_exceeds_owner"
    assert blocked_rep.payload["details"]["owner_role"] == "reporter"
    assert blocked_rep.payload["details"]["requested_role"] == "developer"

    # 等角色（developer）可授
    allowed = _put_member(
        world, PRJ, agent_of_dev, "developer", token=owner_tok, idem="ceil-3", expected=0
    )
    assert allowed.status == 201, allowed.payload
    assert allowed.payload["role"] == "developer"

    # 人类 owner 在本项目没有成员行 ⇒ 不施加天花板
    agent_free = _owned_agent(world, "agent-free-ceil", owner="no-member-owner")
    free = _put_member(
        world, PRJ, agent_free, "maintainer", token=owner_tok, idem="ceil-4", expected=0
    )
    assert free.status == 201, free.payload
    assert free.payload["role"] == "maintainer"


def test_delete_member_path_stays_owner_only(world: World):
    """#354 · DELETE 路径行为不变：委托只开 PUT（成员给自己拥有的智能体授角色），
    DELETE 仍 owner-only / maintainer+ 走 202 —— reporter / developer 一律 403
    ``forbidden_role``。
    """
    reporter = "human-reporter-del"
    world.add_account(reporter, kind="human", status="active")
    world.add_member(reporter, "reporter", project_id=PRJ, granted_at_ms=1_700_000_000_030)
    rep_tok = _token(world, reporter)
    own_agent = _owned_agent(world, "agent-rep-del", owner=reporter)
    added = _put_member(
        world, PRJ, own_agent, "reporter", token=rep_tok, idem="rep-del-add", expected=0
    )
    assert added.status == 201, added.payload
    denied = _call(
        world,
        "DELETE",
        f"/v1/projects/{PRJ}/members/{own_agent}",
        token=rep_tok,
        idem="rep-del-1",
        body={"reason": "移除", "expected_revision": added.payload["revision"]},
    )
    assert denied.status == 403
    assert denied.payload["code"] == "forbidden_role"

    dev_tok = _token(world, DEV)
    dev_agent = _owned_agent(world, "agent-dev-del", owner=DEV)
    d_add = _put_member(
        world, PRJ, dev_agent, "reporter", token=dev_tok, idem="dev-del-add", expected=0
    )
    assert d_add.status == 201, d_add.payload
    d_denied = _call(
        world,
        "DELETE",
        f"/v1/projects/{PRJ}/members/{dev_agent}",
        token=dev_tok,
        idem="dev-del-1",
        body={"reason": "移除", "expected_revision": d_add.payload["revision"]},
    )
    assert d_denied.status == 403
    assert d_denied.payload["code"] == "forbidden_role"

    # owner 仍可撤销（既有路径）
    owner_tok = _token(world, OWNER)
    ok = _call(
        world,
        "DELETE",
        f"/v1/projects/{PRJ}/members/{dev_agent}",
        token=owner_tok,
        idem="owner-del-1",
        body={"reason": "移除", "expected_revision": d_add.payload["revision"]},
    )
    assert ok.status == 200, ok.payload

