"""指派三态补齐 · 拒绝（decline）与撤回（reassign ``to_uid=""``）的 HTTP 契约测试。

真源：``docs/contracts/api-v1.yaml`` 的 ``/v1/tasks/{taskId}/decline`` 与
``/v1/tasks/{taskId}/reassign``（``to_uid`` 允许空串）。

五条硬判据（卡片验收要求，逐条落地）：

1. **被派人拒绝 200** —— ``assignee=''``、``revision + 1``、``task.declined`` 事件
   （payload 带 reason），任务回到无主，**他人可 claim**。
2. **非被派人拒绝 403 ``not_task_assignee``** —— 项目角色、Story owner、持租约者
   都不能代替被派人身份；一个字节都不写。
3. **有 active 领取时拒绝 409 ``already_claimed``** —— 先 release 再拒。
4. **``reassign`` 传空串 ⇒ 撤回成无主 + 事件**（继承基点逻辑不变）。
5. **``reassign`` 空串但仍有 claim ⇒ 409**。

另加两条约束断言：拒绝**不删历史**（claim / 事件全留）；缺字段是 400（空串不算缺）。
"""

from __future__ import annotations

import json
import sqlite3
import time
from typing import Any

import pytest
from _api_world import World

PRJ = "prj-1"
STORY = "story-1"
PHASE = "phase-1"
TASK = "task-1"

MAINTAINER = "uid-maint"
ASSIGNEE = "uid-assignee"
OTHER_DEV = "uid-dev-other"
#: ``World.add_story`` 把 Story owner 写成 ``owner-x``（与 assignee 刻意不是同一个人）
STORY_OWNER = "owner-x"


@pytest.fixture()
def world(tmp_path, monkeypatch):
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(tmp_path / "absent-identity.db"))
    w = World(tmp_path)
    try:
        yield w
    finally:
        w.close()


# ── 造数 / 请求 / 读库 ────────────────────────────────────────────────────


def _seed(world: World, *, assignee: str = ASSIGNEE) -> None:
    world.add_project(PRJ)
    # 0.6.0 · #408：本文件既有用例断言的是「过租 claim 先落 expired 再放行拒绝」的旧语义
    # （现为显式 opt-in 的 claim_lease_expiry='lazy'）；默认 off 见 tests/test_claim_lease_expiry.py
    world._conn.execute("UPDATE projects SET claim_lease_expiry = 'lazy' WHERE id = ?", (PRJ,))
    world._conn.commit()
    world.add_story(STORY, PRJ)
    world.add_phase(PHASE, STORY)
    world.add_task(TASK, phase_id=PHASE, story_id=STORY, assignee=assignee)


def _token(world: World, uid: str, *, role: str = "developer") -> str:
    token = world.mint(uid, label=uid)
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


def _query(world: World, sql: str, params: tuple[Any, ...] = ()) -> list[sqlite3.Row]:
    conn = sqlite3.connect(world.db_path)
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute(sql, params).fetchall()
    finally:
        conn.close()


def _one(world: World, sql: str, params: tuple[Any, ...] = ()) -> sqlite3.Row:
    rows = _query(world, sql, params)
    assert rows, f"没有查到行：{sql} {params}"
    return rows[0]


def _count(world: World, sql: str, params: tuple[Any, ...] = ()) -> int:
    return int(_query(world, sql, params)[0][0])


def _decline(
    world: World,
    token: str | None,
    *,
    reason: str = "not-my-area",
    key: str = "idem-decline-01",
    task_id: str = TASK,
):
    return _call(
        world,
        "POST",
        f"/v1/tasks/{task_id}/decline",
        token=token,
        body={"reason": reason},
        headers={"Idempotency-Key": key},
    )


def _reassign(
    world: World,
    token: str,
    *,
    to_uid: str,
    reason: str = "withdraw",
    key: str = "idem-reassign-withdraw-01",
    task_id: str = TASK,
):
    return _call(
        world,
        "POST",
        f"/v1/tasks/{task_id}/reassign",
        token=token,
        body={"to_uid": to_uid, "reason": reason},
        headers={"Idempotency-Key": key},
    )


def _claim(world: World, token: str, *, task_id: str = TASK, key: str | None = None):
    return _call(
        world,
        "POST",
        f"/v1/tasks/{task_id}/claims",
        token=token,
        body={"lease_seconds": 120},
        headers={"Idempotency-Key": key or f"idem-claim-{task_id}"},
    )


# ── ① 被派人拒绝：200 + 退回无主 + 他人可领 ───────────────────────────────


def test_assignee_declines_and_the_task_becomes_claimable(world: World):
    _seed(world)
    assignee = _token(world, ASSIGNEE)
    other = _token(world, OTHER_DEV)
    before = int(_one(world, "SELECT revision FROM flow_tasks WHERE id = ?", (TASK,))["revision"])

    response = _decline(world, assignee)

    assert response.status == 200, response.payload
    assert set(response.payload) == {"task_id", "assignee", "revision"}
    assert response.payload["assignee"] == ""
    assert int(response.payload["revision"]) == before + 1

    task = _one(world, "SELECT assignee, revision FROM flow_tasks WHERE id = ?", (TASK,))
    assert task["assignee"] == ""
    assert int(task["revision"]) == before + 1

    event = _one(
        world,
        "SELECT action, resource_id, payload_json FROM domain_events"
        " WHERE action = 'task.declined'",
    )
    assert event["resource_id"] == TASK
    payload = json.loads(event["payload_json"])
    assert payload["reason"] == "not-my-area"
    assert payload["from_uid"] == ASSIGNEE

    # 无主之后的「他人可领取」：换个人 claim 成功（claim 响应按契约只回 Claim 字段，
    # 领取人身份从库里核）
    claimed = _claim(world, other)
    assert claimed.status == 201, claimed.payload
    assert _one(world, "SELECT assignee FROM flow_tasks WHERE id = ?", (TASK,))[
        "assignee"
    ] == OTHER_DEV


def test_decline_accepts_an_empty_body(world: World):
    """契约里 requestBody 非必填（reason 可选）：空 body 合法，不是 400 missing_body。"""
    _seed(world)
    assignee = _token(world, ASSIGNEE)

    response = _call(
        world,
        "POST",
        f"/v1/tasks/{TASK}/decline",
        token=assignee,
        headers={"Idempotency-Key": "idem-decline-empty"},
    )

    assert response.status == 200, response.payload
    assert _one(world, "SELECT assignee FROM flow_tasks WHERE id = ?", (TASK,))["assignee"] == ""


def test_decline_is_idempotent_on_the_same_key(world: World):
    _seed(world)
    assignee = _token(world, ASSIGNEE)

    first = _decline(world, assignee)
    assert first.status == 200, first.payload
    revision = _one(world, "SELECT revision FROM flow_tasks WHERE id = ?", (TASK,))["revision"]

    again = _decline(world, assignee)
    assert again.status == 200, again.payload
    assert again.payload == first.payload
    assert (
        _one(world, "SELECT revision FROM flow_tasks WHERE id = ?", (TASK,))["revision"]
        == revision
    )
    assert _count(world, "SELECT COUNT(*) FROM domain_events WHERE action = 'task.declined'") == 1


# ── ② 非被派人：403 not_task_assignee，一个字节都不写 ─────────────────────


def test_other_member_cannot_decline(world: World):
    _seed(world)
    other = _token(world, OTHER_DEV)
    before = _one(world, "SELECT assignee, revision FROM flow_tasks WHERE id = ?", (TASK,))

    response = _decline(world, other)

    assert response.status == 403, response.payload
    assert response.payload["code"] == "not_task_assignee"
    after = _one(world, "SELECT assignee, revision FROM flow_tasks WHERE id = ?", (TASK,))
    assert (after["assignee"], after["revision"]) == (before["assignee"], before["revision"])
    assert _count(world, "SELECT COUNT(*) FROM domain_events WHERE action = 'task.declined'") == 0


def test_story_owner_is_not_the_assignee(world: World):
    """🔴 卡片约束：不许用「创建 Story 的 owner」代替被派人身份。"""
    _seed(world)
    owner = _token(world, STORY_OWNER, role="reporter")

    response = _decline(world, owner)

    assert response.status == 403, response.payload
    assert response.payload["code"] == "not_task_assignee"
    assert _one(world, "SELECT assignee FROM flow_tasks WHERE id = ?", (TASK,))[
        "assignee"
    ] == ASSIGNEE


def test_decline_on_an_unassigned_task_is_not_task_assignee(world: World):
    """任务已经无主时，任何人都不是被派人 ⇒ 同一个 403（不另开「现在没人」的码）。"""
    _seed(world, assignee="")
    developer = _token(world, OTHER_DEV)

    response = _decline(world, developer)

    assert response.status == 403, response.payload
    assert response.payload["code"] == "not_task_assignee"
    assert response.payload["details"]["assignee"] == ""


def test_decline_requires_a_credential(world: World):
    _seed(world)
    response = _decline(world, None)
    assert response.status == 401, response.payload
    assert response.payload["code"] == "unauthorized"


def test_decline_unknown_task_is_404(world: World):
    _seed(world)
    assignee = _token(world, ASSIGNEE)
    response = _decline(world, assignee, task_id="task-ghost")
    assert response.status == 404, response.payload
    assert response.payload["code"] == "task_not_found"


# ── ③ 有 active 领取：409 already_claimed ────────────────────────────────


def test_decline_is_rejected_while_a_claim_is_active(world: World):
    _seed(world)
    assignee = _token(world, ASSIGNEE)
    claim = _claim(world, assignee)
    assert claim.status == 201, claim.payload
    before = _one(world, "SELECT assignee, revision FROM flow_tasks WHERE id = ?", (TASK,))

    response = _decline(world, assignee, key="idem-decline-claimed")

    assert response.status == 409, response.payload
    assert response.payload["code"] == "already_claimed"
    assert response.payload["details"]["claim_id"] == claim.payload["claim_id"]
    after = _one(world, "SELECT assignee, revision FROM flow_tasks WHERE id = ?", (TASK,))
    assert (after["assignee"], after["revision"]) == (before["assignee"], before["revision"])
    assert _count(world, "SELECT COUNT(*) FROM domain_events WHERE action = 'task.declined'") == 0


def test_decline_expires_a_stale_lease_instead_of_blocking(world: World):
    """已过期的租约先落 ``expired``（与 claim / reassign 同一口径），不挡拒绝。"""
    _seed(world)
    assignee = _token(world, ASSIGNEE)
    claim = _claim(world, assignee)
    assert claim.status == 201, claim.payload
    conn = world.writer()
    try:
        conn.execute(
            "UPDATE task_claims SET lease_expires_at_ms = ? WHERE claim_id = ?",
            (int(time.time() * 1000) - 60_000, claim.payload["claim_id"]),
        )
        conn.commit()
    finally:
        conn.close()

    response = _decline(world, assignee, key="idem-decline-stale")

    assert response.status == 200, response.payload
    expiring = _one(
        world,
        "SELECT state, release_reason FROM task_claims WHERE claim_id = ?",
        (claim.payload["claim_id"],),
    )
    assert (expiring["state"], expiring["release_reason"]) == ("expired", "expired")


# ── ④ 拒绝不删历史（claim / 事件全留）────────────────────────────────────


def test_decline_keeps_claim_and_event_history(world: World):
    """拒绝只改「现在归谁」：claim 行与 ``task.claimed`` / ``claim.released`` 全留。"""
    _seed(world)
    assignee = _token(world, ASSIGNEE)
    maintainer = _token(world, MAINTAINER, role="maintainer")
    claim = _claim(world, assignee)
    assert claim.status == 201, claim.payload
    released = _call(
        world,
        "DELETE",
        f"/v1/claims/{claim.payload['claim_id']}",
        token=maintainer,
        body={"reason": "revoked"},
        headers={"Idempotency-Key": "idem-release-revoked"},
    )
    assert released.status == 200, released.payload
    # 收回领取会顺手清掉 assignee（领取者声明过的归属随租约释放）⇒ 重新派回去，
    # 制造「有历史 + 现在又归我」的场景。
    back = _reassign(world, maintainer, to_uid=ASSIGNEE, reason="handoff", key="idem-redispatch-01")
    assert back.status == 200, back.payload

    claims_before = _count(world, "SELECT COUNT(*) FROM task_claims WHERE task_id = ?", (TASK,))
    events_before = _count(world, "SELECT COUNT(*) FROM domain_events")

    response = _decline(world, assignee, key="idem-decline-history")

    assert response.status == 200, response.payload
    assert (
        _count(world, "SELECT COUNT(*) FROM task_claims WHERE task_id = ?", (TASK,))
        == claims_before
    )
    # 只多了一条 task.declined 与一条 issue.status_projected（0.8.2 · #540：任务回到无主
    # open ⇒ Issue 按聚合同步降回 open），原来的 task.claimed / claim.released 一条不少
    assert _count(world, "SELECT COUNT(*) FROM domain_events") == events_before + 2
    assert _count(world, "SELECT COUNT(*) FROM domain_events WHERE action = 'task.declined'") == 1
    projected = _one(
        world,
        "SELECT payload_json FROM domain_events WHERE action = 'issue.status_projected'"
        " ORDER BY id DESC LIMIT 1",
    )
    projected_payload = json.loads(projected["payload_json"])
    assert projected_payload["trigger"] == "decline"
    assert projected_payload["to_status"] == "open"
    assert _count(world, "SELECT COUNT(*) FROM domain_events WHERE action = 'task.claimed'") == 1
    assert (
        _count(world, "SELECT COUNT(*) FROM domain_events WHERE action = 'claim.released'") == 1
    )


# ── ⑤ reassign 传空串 = 撤回成无主 ───────────────────────────────────────


def test_reassign_with_empty_to_uid_withdraws_the_assignment(world: World):
    _seed(world)
    maintainer = _token(world, MAINTAINER, role="maintainer")
    before = int(_one(world, "SELECT revision FROM flow_tasks WHERE id = ?", (TASK,))["revision"])

    response = _reassign(world, maintainer, to_uid="")

    assert response.status == 200, response.payload
    assert set(response.payload) == {
        "inherited",
        "base_ref",
        "handoff_commit",
        "previous_workspace_id",
    }
    assert response.payload["previous_workspace_id"] == ""  # 没有历史 run ⇒ 空串
    task = _one(world, "SELECT assignee, revision FROM flow_tasks WHERE id = ?", (TASK,))
    assert task["assignee"] == ""
    assert int(task["revision"]) == before + 1

    event = _one(
        world,
        "SELECT payload_json FROM domain_events WHERE action = 'task.reassigned'",
    )
    payload = json.loads(event["payload_json"])
    assert payload["from_uid"] == ASSIGNEE
    assert payload["to_uid"] == ""
    assert payload["withdrawn"] is True


def test_withdraw_is_rejected_while_a_claim_is_active(world: World):
    _seed(world)
    maintainer = _token(world, MAINTAINER, role="maintainer")
    assignee = _token(world, ASSIGNEE)
    claim = _claim(world, assignee)
    assert claim.status == 201, claim.payload
    before = _one(world, "SELECT assignee, revision FROM flow_tasks WHERE id = ?", (TASK,))

    response = _reassign(world, maintainer, to_uid="", key="idem-withdraw-claimed")

    assert response.status == 409, response.payload
    assert response.payload["code"] == "already_claimed"
    after = _one(world, "SELECT assignee, revision FROM flow_tasks WHERE id = ?", (TASK,))
    assert (after["assignee"], after["revision"]) == (before["assignee"], before["revision"])
    assert _count(world, "SELECT COUNT(*) FROM domain_events WHERE action = 'task.reassigned'") == 0


def test_reassign_still_requires_the_to_uid_field(world: World):
    """空串是撤回，**缺字段**仍是 400 —— 两者不能混成同一件事。"""
    _seed(world)
    maintainer = _token(world, MAINTAINER, role="maintainer")

    missing = _call(
        world,
        "POST",
        f"/v1/tasks/{TASK}/reassign",
        token=maintainer,
        body={"reason": "withdraw"},
        headers={"Idempotency-Key": "idem-withdraw-missing"},
    )

    assert missing.status == 400, missing.payload
    assert missing.payload["details"]["reason"] == "to_uid_required"
    assert _one(world, "SELECT assignee FROM flow_tasks WHERE id = ?", (TASK,))[
        "assignee"
    ] == ASSIGNEE


# ── ⑥ 四态跟随 assignee（#539）：assigned → open，in_progress 不动 ───────────


def _set_status(world: World, status: str) -> None:
    conn = world.writer()
    try:
        conn.execute("UPDATE flow_tasks SET status = ? WHERE id = ?", (status, TASK))
        conn.commit()
    finally:
        conn.close()


def test_declining_an_assigned_task_returns_it_to_open(world: World):
    """``assigned`` 上被派人拒绝 ⇒ ``assignee=''`` 且 ``status='open'``（回到可领取）。"""
    _seed(world)
    _set_status(world, "assigned")
    assignee = _token(world, ASSIGNEE)

    response = _decline(world, assignee, key="idem-decline-assigned")

    assert response.status == 200, response.payload
    task = _one(world, "SELECT status, assignee FROM flow_tasks WHERE id = ?", (TASK,))
    assert (task["status"], task["assignee"]) == ("open", "")


def test_declining_an_in_progress_task_keeps_the_status(world: World):
    """``in_progress`` 上拒绝只退人、不改状态（状态机仍归 claim / release / verdict 推）。"""
    _seed(world)
    _set_status(world, "in_progress")
    assignee = _token(world, ASSIGNEE)

    response = _decline(world, assignee, key="idem-decline-in-progress")

    assert response.status == 200, response.payload
    task = _one(world, "SELECT status, assignee FROM flow_tasks WHERE id = ?", (TASK,))
    assert (task["status"], task["assignee"]) == ("in_progress", "")


def test_reassign_withdrawal_from_assigned_returns_to_open(world: World):
    """``to_uid=""`` 撤回时 ``assigned`` 回 ``open``（与拒绝同一口径）。"""
    _seed(world)
    _set_status(world, "assigned")
    maintainer = _token(world, MAINTAINER, role="maintainer")

    response = _reassign(world, maintainer, to_uid="", key="idem-withdraw-assigned")

    assert response.status == 200, response.payload
    task = _one(world, "SELECT status, assignee FROM flow_tasks WHERE id = ?", (TASK,))
    assert (task["status"], task["assignee"]) == ("open", "")
