"""跨 Issue 移动 Task（0.6.0 · #411）—— 命令层 + HTTP 层同一套判据（定向测试）。

钉住的判据（错了会静默改错 / 静默放权 / 静默丢历史的那一类）：

1. 移动成功：``issue_id`` / ``phase_id`` / ``sequence``（目标 Phase MAX+1）改写、
   ``revision + 1``；``task_key`` / ``role_key`` / ``assignee`` / ``title`` / ``status``
   一律不动；源 Issue 按任务聚合重算受管态（0.8.2 · #540：唯一 in_progress 任务移走 ⇒
   ``in_progress -> open``，``revision + 1`` + ``issue.status_projected`` 事件）；事件
   ``task.moved`` 带 from/to issue、from/to phase、previous/新 sequence、reason、
   role_key、assignee、revision。
2. 同项目 only：跨项目 ⇒ 409 ``cross_project_move_unsupported``。
3. 目标 Issue 终态（``done`` / ``closed`` / ``archived``）⇒ 409 ``issue_terminal``；
   ``resolved`` / ``reviewed`` / ``accepted`` ⇒ 同事务重开为 ``reopen``（``reopen_count + 1``、
   ``revision + 1``、事件 ``issue.reopened`` + ``reason=task_moved``）。
4. 活跃 claim ⇒ 409 ``task_has_active_claim``；任何交付 / 验收 / 完成记录 ⇒ 409
   ``task_has_delivery``；会产生跨 Issue 依赖 ⇒ 409 ``task_has_dependencies``
   （``drop_dependencies=true`` 只删跨 Issue 边、同目标 Issue 边保留并在事件留痕）。
5. 权限 = ``task:reassign``（maintainer 档）：developer / reporter ⇒ 403
   ``forbidden_role``；非成员 ⇒ 404（不泄露项目存在性）；未认证 ⇒ 401。
6. ``Idempotency-Key`` 必填；同键重放只落一条 ``task.moved``；``If-Match`` 可选，
   stale ⇒ 409 ``version_conflict``；同 Issue 同 Phase ⇒ 200 ``changed=false``，
   不涨 revision、不写事件。
7. 一致性的 denormalized copy：``flow_progress_log.issue_id`` 同事务改到目标 Issue。
8. 传输层：未知 body 字段 / null / 缺 ``issue_id`` 都是 400，且**先于**业务判定。
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any

import pytest
from _api_world import World

PRJ = "prj-1"
PRJ2 = "prj-2"
SRC = "issue-src"
DST = "issue-dst"
DONE = "issue-done"
RESOLVED = "issue-resolved"
OTHER = "issue-other-prj"

SRC_P1 = "phase-src-1"
SRC_P2 = "phase-src-2"
DST_P = "phase-dst-1"
DONE_P = "phase-done-1"
RESOLVED_P = "phase-resolved-1"
OTHER_P = "phase-other-1"

TASK = "task-1"  # 移动的主角（SRC_P1，assignee=DEV，role_key=reviewer）
TASK2 = "task-2"  # SRC_P1 第二条（依赖关系用）
TASK3 = "task-3"  # SRC_P2（反向依赖用）
DST_TASK = "task-dst-1"  # DST_P 已有 Task（sequence 抢占 → 目标 MAX+1）

OWNER = "human-h1"
MAINT = "uid-maint"
DEV = "uid-dev"
REP = "uid-rep"
OUTSIDER = "uid-outsider"

_RESPONSE_FIELDS = frozenset(
    {
        "task_id",
        "issue_id",
        "phase_id",
        "sequence",
        "previous_issue_id",
        "previous_phase_id",
        "previous_sequence",
        "changed",
        "revision",
    }
)


@pytest.fixture()
def world(tmp_path, monkeypatch):
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(tmp_path / "absent-identity.db"))
    w = World(tmp_path)
    try:
        yield w
    finally:
        w.close()


# ── 造数 / 请求 / 读库 ────────────────────────────────────────────────────


def _token(
    world: World,
    uid: str,
    *,
    role: str = "developer",
    member: bool = True,
    project: str = PRJ,
) -> str:
    world.bind_agent(uid, OWNER)
    token = world.mint(uid, label=uid)
    world.add_account(uid, owner_uid=OWNER)
    if member:
        world.add_member(uid, role, project_id=project)
    return token


def _seed(world: World) -> None:
    world.add_project(PRJ)
    world.add_project(PRJ2)
    for issue_id, project_id, status in (
        (SRC, PRJ, "in_progress"),
        (DST, PRJ, "in_progress"),
        (DONE, PRJ, "done"),
        (RESOLVED, PRJ, "resolved"),
        (OTHER, PRJ2, "in_progress"),
    ):
        world.add_story(issue_id, project_id, status=status)
    for phase_id, issue_id, title, seq in (
        (SRC_P1, SRC, "阶段一", 1),
        (SRC_P2, SRC, "阶段二", 2),
        (DST_P, DST, "Execution", 1),
        (DONE_P, DONE, "Execution", 1),
        (RESOLVED_P, RESOLVED, "Execution", 1),
        (OTHER_P, OTHER, "Execution", 1),
    ):
        world.add_phase(phase_id, issue_id, title=title, sequence=seq)

    conn = world._conn
    conn.execute(
        "INSERT INTO flow_tasks (id, phase_id, issue_id, title, sequence, status, assignee,"
        " role_key, project_id, task_key) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (TASK, SRC_P1, SRC, "要移动的任务", 1, "in_progress", DEV, "reviewer", PRJ, "PRJ-1"),
    )
    conn.execute(
        "INSERT INTO flow_tasks (id, phase_id, issue_id, title, sequence, status, assignee,"
        " role_key, project_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (TASK2, SRC_P1, SRC, "同阶段第二条", 2, "open", "", "handler", PRJ),
    )
    conn.execute(
        "INSERT INTO flow_tasks (id, phase_id, issue_id, title, sequence, status, assignee,"
        " role_key, project_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (TASK3, SRC_P2, SRC, "阶段二的任务", 1, "open", "", "handler", PRJ),
    )
    conn.execute(
        "INSERT INTO flow_tasks (id, phase_id, issue_id, title, sequence, status, assignee,"
        " role_key, project_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (DST_TASK, DST_P, DST, "目标单已有任务", 1, "open", "", "handler", PRJ),
    )
    conn.commit()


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


def _move(
    world: World,
    token: str | None,
    *,
    task_id: str = TASK,
    body: dict[str, Any] | None = None,
    key: str = "idem-move-01",
    if_match: str | None = None,
):
    headers: dict[str, str] = {}
    if key:
        headers["Idempotency-Key"] = key
    if if_match is not None:
        headers["If-Match"] = if_match
    if body is None:
        body = {"issue_id": DST, "phase_id": DST_P, "reason": "建错单了"}
    return _call(
        world,
        "POST",
        f"/v1/tasks/{task_id}/move",
        token=token,
        body=body,
        headers=headers,
    )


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


def _exec(world: World, sql: str, params: tuple[Any, ...] = ()) -> None:
    conn = world.writer()
    try:
        conn.execute(sql, params)
        conn.commit()
    finally:
        conn.close()


def _task(world: World, task_id: str = TASK) -> sqlite3.Row:
    return _one(world, "SELECT * FROM flow_tasks WHERE id = ?", (task_id,))


def _issue(world: World, issue_id: str) -> sqlite3.Row:
    return _one(world, "SELECT * FROM issues WHERE id = ?", (issue_id,))


def _events(world: World, action: str) -> list[sqlite3.Row]:
    return _query(
        world,
        "SELECT actor_uid, resource_type, resource_id, payload_json, before_rev, after_rev"
        " FROM domain_events WHERE action = ? ORDER BY id",
        (action,),
    )


# ── ① 成功移动：字段、事件、身份保留、源 Issue 不动 ─────────────────────────


def test_move_task_to_other_issue_happy_path(world: World):
    _seed(world)
    maint = _token(world, MAINT, role="maintainer")
    src_before = _issue(world, SRC)
    task_before = _task(world)

    response = _move(world, maint, body={"issue_id": DST, "phase_id": DST_P, "reason": "建错单了"})
    assert response.status == 200, response.payload
    payload = response.payload
    assert set(payload) == _RESPONSE_FIELDS
    assert payload["task_id"] == TASK
    assert payload["issue_id"] == DST
    assert payload["phase_id"] == DST_P
    assert payload["sequence"] == 2  # DST_P 已有 sequence=1 ⇒ MAX+1
    assert payload["previous_issue_id"] == SRC
    assert payload["previous_phase_id"] == SRC_P1
    assert payload["previous_sequence"] == 1
    assert payload["changed"] is True
    assert payload["revision"] == int(task_before["revision"]) + 1

    row = _task(world)
    assert row["issue_id"] == DST
    assert row["phase_id"] == DST_P
    assert int(row["sequence"]) == 2
    assert int(row["revision"]) == int(task_before["revision"]) + 1
    # 身份/内容一字不动
    assert row["task_key"] == "PRJ-1"
    assert row["role_key"] == "reviewer"
    assert row["assignee"] == DEV
    assert row["title"] == task_before["title"]
    assert row["status"] == task_before["status"]
    assert row["completed_at"] == task_before["completed_at"]

    # 源 Issue 按聚合同步重算（0.8.2 · #540）：唯一 in_progress 任务移走 ⇒ in_progress → open
    # （源侧 allow_downgrade=True），revision + 1；不凭空改别的列。
    src_after = _issue(world, SRC)
    assert src_after["status"] == "open"
    assert src_before["status"] == "in_progress"
    assert int(src_after["revision"]) == int(src_before["revision"]) + 1
    projected = _query(
        world,
        "SELECT payload_json FROM domain_events WHERE action = 'issue.status_projected'"
        " AND resource_id = ? ORDER BY id DESC LIMIT 1",
        (SRC,),
    )
    assert projected, "源 Issue 的状态重算要留 issue.status_projected 事件"
    projected_payload = json.loads(projected[0]["payload_json"])
    assert projected_payload["trigger"] == "move_task_source"
    assert (projected_payload["from_status"], projected_payload["to_status"]) == (
        "in_progress",
        "open",
    )

    events = _events(world, "task.moved")
    assert len(events) == 1
    event = events[0]
    assert event["resource_type"] == "task"
    assert event["resource_id"] == TASK
    assert int(event["before_rev"]) == int(task_before["revision"])
    assert int(event["after_rev"]) == int(task_before["revision"]) + 1
    data = json.loads(event["payload_json"])
    assert data["from_issue_id"] == SRC
    assert data["to_issue_id"] == DST
    assert data["from_phase_id"] == SRC_P1
    assert data["to_phase_id"] == DST_P
    assert data["previous_sequence"] == 1
    assert data["sequence"] == 2
    assert data["reason"] == "建错单了"
    assert data["task_key"] == "PRJ-1"
    assert data["role_key"] == "reviewer"
    assert data["assignee"] == DEV
    assert data["revision"] == int(task_before["revision"]) + 1
    assert data["authz_action"] == "task:reassign"
    assert data["target_issue_reopened"] is False

    # 同键重放：回原回执、不重复事件
    replay = _move(world, maint, body={"issue_id": DST, "phase_id": DST_P, "reason": "建错单了"})
    assert replay.status == 200, replay.payload
    assert replay.payload == payload
    assert len(_events(world, "task.moved")) == 1
    assert int(_task(world)["revision"]) == int(task_before["revision"]) + 1


# ── ② 默认 Phase（缺省 phase_id）与同 Issue 内换 Phase / 同值 no-op ─────────


def test_move_without_phase_reuses_default_execution_phase(world: World):
    _seed(world)
    maint = _token(world, MAINT, role="maintainer")
    response = _move(world, maint, body={"issue_id": DST})
    assert response.status == 200, response.payload
    assert response.payload["phase_id"] == DST_P  # 目标 Issue 已有 Execution 阶段

    # 目标 Issue 没有任何阶段 ⇒ 新建默认 Execution
    world.add_story("issue-fresh", PRJ, status="in_progress")
    fresh = _move(
        world,
        maint,
        key="idem-move-fresh",
        body={"issue_id": "issue-fresh"},
    )
    assert fresh.status == 200, fresh.payload
    row = _one(world, "SELECT title, issue_id FROM flow_phases WHERE id = ?", (fresh.payload["phase_id"],))
    assert row["title"] == "Execution"
    assert row["issue_id"] == "issue-fresh"


def test_move_phase_within_same_issue_then_noop(world: World):
    _seed(world)
    maint = _token(world, MAINT, role="maintainer")
    moved = _move(
        world,
        maint,
        key="idem-move-phase",
        body={"issue_id": SRC, "phase_id": SRC_P2, "reason": "换阶段"},
    )
    assert moved.status == 200, moved.payload
    assert moved.payload["issue_id"] == SRC
    assert moved.payload["phase_id"] == SRC_P2
    assert moved.payload["previous_phase_id"] == SRC_P1
    assert moved.payload["changed"] is True
    revision = moved.payload["revision"]
    assert len(_events(world, "task.moved")) == 1

    # 同 Issue 同 Phase ⇒ 200 changed=false：不涨 revision、不写事件
    noop = _move(
        world,
        maint,
        key="idem-move-phase-2",
        body={"issue_id": SRC, "phase_id": SRC_P2},
    )
    assert noop.status == 200, noop.payload
    assert noop.payload["changed"] is False
    assert noop.payload["revision"] == revision
    assert noop.payload["previous_issue_id"] == SRC
    assert noop.payload["previous_phase_id"] == SRC_P2
    assert noop.payload["sequence"] == moved.payload["sequence"]
    assert len(_events(world, "task.moved")) == 1
    assert int(_task(world)["revision"]) == revision


# ── ③ 乐观锁 / 权限 ───────────────────────────────────────────────────────


def test_move_if_match_revision(world: World):
    _seed(world)
    maint = _token(world, MAINT, role="maintainer")
    rev = int(_task(world)["revision"])
    stale = _move(world, maint, if_match=f'"rev={rev + 9}"', key="idem-move-stale")
    assert stale.status == 409, stale.payload
    assert stale.payload["code"] == "version_conflict"
    assert _task(world)["issue_id"] == SRC
    assert _events(world, "task.moved") == []

    ok = _move(world, maint, if_match=f'"rev={rev}"', key="idem-move-ok")
    assert ok.status == 200, ok.payload
    assert ok.payload["revision"] == rev + 1


def test_move_requires_maintainer_role(world: World):
    _seed(world)
    dev = _token(world, DEV, role="developer")
    rep = _token(world, REP, role="reporter")
    outsider = _token(world, OUTSIDER, member=False)

    for token in (dev, rep):
        response = _move(world, token, key="idem-move-role")
        assert response.status == 403, response.payload
        assert response.payload["code"] == "forbidden_role"

    response = _move(world, outsider, key="idem-move-out")
    assert response.status == 404, response.payload
    assert response.payload["code"] == "project_not_found"

    assert _task(world)["issue_id"] == SRC
    assert _events(world, "task.moved") == []


# ── ④ 目标 Issue 终态 / pre-terminal 重开 ─────────────────────────────────


def test_move_to_terminal_issue_is_rejected(world: World):
    _seed(world)
    maint = _token(world, MAINT, role="maintainer")
    response = _move(
        world, maint, body={"issue_id": DONE, "phase_id": DONE_P}, key="idem-move-done"
    )
    assert response.status == 409, response.payload
    assert response.payload["code"] == "issue_terminal"
    assert _task(world)["issue_id"] == SRC
    assert _issue(world, DONE)["status"] == "done"
    assert _events(world, "task.moved") == []


def test_move_to_resolved_issue_reopens_it_in_same_transaction(world: World):
    _seed(world)
    maint = _token(world, MAINT, role="maintainer")
    before = _issue(world, RESOLVED)
    assert before["status"] == "resolved"

    response = _move(
        world,
        maint,
        body={"issue_id": RESOLVED, "phase_id": RESOLVED_P, "reason": "归到这个单"},
        key="idem-move-reopen",
    )
    assert response.status == 200, response.payload
    assert response.payload["issue_id"] == RESOLVED

    after = _issue(world, RESOLVED)
    assert after["status"] == "reopen"
    assert int(after["reopen_count"]) == int(before["reopen_count"] or 0) + 1
    assert int(after["revision"]) == int(before["revision"]) + 1

    reopened = _events(world, "issue.reopened")
    assert len(reopened) == 1
    assert reopened[0]["resource_id"] == RESOLVED
    data = json.loads(reopened[0]["payload_json"])
    assert data["reason"] == "task_moved"
    assert data["from"] == "resolved"
    assert data["to"] == "reopen"
    assert data["task_id"] == TASK
    assert data["task_key"] == "PRJ-1"
    assert data["gates_invalidated"] is False

    moved = json.loads(_events(world, "task.moved")[0]["payload_json"])
    assert moved["target_issue_reopened"] is True
    assert moved["target_issue_status_before"] == "resolved"


# ── ⑤ 404 / 400 / 跨项目 ──────────────────────────────────────────────────


def test_move_missing_task_or_target_or_phase(world: World):
    _seed(world)
    maint = _token(world, MAINT, role="maintainer")

    missing_task = _move(world, maint, task_id="task-nope", key="idem-move-m1")
    assert missing_task.status == 404, missing_task.payload
    assert missing_task.payload["code"] == "task_not_found"

    missing_issue = _move(
        world, maint, body={"issue_id": "issue-nope"}, key="idem-move-m2"
    )
    assert missing_issue.status == 404, missing_issue.payload
    assert missing_issue.payload["code"] == "story_not_found"

    bad_phase = _move(
        world,
        maint,
        body={"issue_id": DST, "phase_id": "phase-nope"},
        key="idem-move-m3",
    )
    assert bad_phase.status == 400, bad_phase.payload
    assert bad_phase.payload["code"] == "invalid_argument"
    assert bad_phase.payload["details"]["reason"] == "phase_not_found"

    # 目标 Issue 的合法 Phase 不属于它自己（SRC_P1 挂在 SRC 上）⇒ 也是 phase_not_found
    wrong_phase = _move(
        world,
        maint,
        body={"issue_id": DST, "phase_id": SRC_P1},
        key="idem-move-m4",
    )
    assert wrong_phase.status == 400, wrong_phase.payload
    assert wrong_phase.payload["details"]["reason"] == "phase_not_found"
    assert _task(world)["issue_id"] == SRC


def test_move_across_projects_is_rejected(world: World):
    _seed(world)
    maint = _token(world, MAINT, role="maintainer")
    response = _move(
        world,
        maint,
        body={"issue_id": OTHER, "phase_id": OTHER_P},
        key="idem-move-cross",
    )
    assert response.status == 409, response.payload
    assert response.payload["code"] == "cross_project_move_unsupported"
    assert _task(world)["issue_id"] == SRC
    assert _events(world, "task.moved") == []


# ── ⑥ 活跃 claim / 交付 / 依赖 ─────────────────────────────────────────────


def _add_claim(world: World, claim_id: str = "claim-1", task_id: str = TASK) -> None:
    _exec(
        world,
        "INSERT INTO task_claims (claim_id, task_id, uid, fence, state,"
        " lease_expires_at_ms, created_at_ms) VALUES (?, ?, ?, 1, 'active', ?, ?)",
        (claim_id, task_id, DEV, 4_000_000_000_000, 1_700_000_000_000),
    )


def test_move_blocked_by_active_claim(world: World):
    _seed(world)
    maint = _token(world, MAINT, role="maintainer")
    _add_claim(world)

    blocked = _move(world, maint, key="idem-move-claim")
    assert blocked.status == 409, blocked.payload
    assert blocked.payload["code"] == "task_has_active_claim"
    assert blocked.payload["details"]["claim_id"] == "claim-1"
    assert _task(world)["issue_id"] == SRC

    # 显式释放后可移动（同键重放：被拒的幂等键不留回执，重新发新键）
    _exec(world, "UPDATE task_claims SET state = 'released' WHERE claim_id = 'claim-1'")
    ok = _move(world, maint, key="idem-move-claim-2")
    assert ok.status == 200, ok.payload
    assert _task(world)["issue_id"] == DST


def _add_delivery(world: World, delivery_id: str = "del-1", task_id: str = TASK) -> None:
    _exec(
        world,
        "INSERT INTO delivery_manifests (delivery_id, task_id, artifacts_json,"
        " manifest_digest, submitted_by_uid, submitted_at_ms) VALUES (?, ?, '[]', ?, ?, ?)",
        (delivery_id, task_id, "d" * 64, DEV, 1_700_000_000_000),
    )


def test_move_blocked_by_delivery_evidence(world: World):
    _seed(world)
    maint = _token(world, MAINT, role="maintainer")
    _add_delivery(world)

    blocked = _move(world, maint, key="idem-move-delivery")
    assert blocked.status == 409, blocked.payload
    assert blocked.payload["code"] == "task_has_delivery"
    assert "del-1" in blocked.payload["details"]["delivery_ids"]
    assert _task(world)["issue_id"] == SRC

    _exec(world, "DELETE FROM delivery_manifests WHERE delivery_id = 'del-1'")
    ok = _move(world, maint, key="idem-move-delivery-2")
    assert ok.status == 200, ok.payload


def test_move_blocked_by_completed_at_even_without_delivery(world: World):
    _seed(world)
    maint = _token(world, MAINT, role="maintainer")
    _exec(
        world,
        "UPDATE flow_tasks SET completed_at = '2026-12-01 00:00:00' WHERE id = ?",
        (TASK,),
    )
    blocked = _move(world, maint, key="idem-move-completed")
    assert blocked.status == 409, blocked.payload
    assert blocked.payload["code"] == "task_has_delivery"
    assert blocked.payload["details"]["completed_at"] == "2026-12-01 00:00:00"


def _add_dep(world: World, task_id: str, depends_on: str) -> None:
    _exec(
        world,
        "INSERT INTO task_dependencies (task_id, depends_on, created_at_ms) VALUES (?, ?, ?)",
        (task_id, depends_on, 1_700_000_000_000),
    )


def test_move_dependency_across_issue_blocked_then_dropped_explicitly(world: World):
    _seed(world)
    maint = _token(world, MAINT, role="maintainer")
    # TASK → TASK2（出边，TASK2 在 SRC）；TASK3 → TASK（入边，TASK3 在 SRC）
    # DST_TASK(DST) → TASK（入边，但目标就是 DST ⇒ 移动后仍是同 Issue，要保留）
    _add_dep(world, TASK, TASK2)
    _add_dep(world, TASK3, TASK)
    _add_dep(world, DST_TASK, TASK)

    blocked = _move(world, maint, key="idem-move-dep")
    assert blocked.status == 409, blocked.payload
    assert blocked.payload["code"] == "task_has_dependencies"
    details = blocked.payload["details"]
    assert details["depends_on"] == [TASK2]
    assert details["depended_by"] == [TASK3]
    assert _task(world)["issue_id"] == SRC
    assert _events(world, "task.moved") == []

    dropped = _move(
        world,
        maint,
        body={"issue_id": DST, "phase_id": DST_P, "drop_dependencies": True, "reason": "清依赖后移动"},
        key="idem-move-dep-drop",
    )
    assert dropped.status == 200, dropped.payload
    edges = {
        (row["task_id"], row["depends_on"])
        for row in _query(world, "SELECT task_id, depends_on FROM task_dependencies")
    }
    assert (TASK, TASK2) not in edges
    assert (TASK3, TASK) not in edges
    assert (DST_TASK, TASK) in edges  # 目标 Issue 内的边保留

    data = json.loads(_events(world, "task.moved")[0]["payload_json"])
    assert data["dropped_dependencies"] == {
        "depends_on": [TASK2],
        "depended_by": [TASK3],
    }


# ── ⑦ denormalized copy：flow_progress_log.issue_id ──────────────────────


def test_move_rehomes_progress_log_rows(world: World):
    _seed(world)
    maint = _token(world, MAINT, role="maintainer")
    for report_id, task_id, issue_id in (
        ("rep-1", TASK, SRC),
        ("rep-2", TASK2, SRC),
    ):
        _exec(
            world,
            "INSERT INTO flow_progress_log (report_id, issue_id, task_id, status)"
            " VALUES (?, ?, ?, 'in_progress')",
            (report_id, issue_id, task_id),
        )

    response = _move(world, maint, key="idem-move-progress")
    assert response.status == 200, response.payload
    rows = {
        row["report_id"]: row["issue_id"]
        for row in _query(world, "SELECT report_id, issue_id FROM flow_progress_log")
    }
    assert rows == {"rep-1": DST, "rep-2": SRC}

    data = json.loads(_events(world, "task.moved")[0]["payload_json"])
    assert data["progress_rows_rehomed"] == 1


# ── ⑧ HTTP 传输层判据（先于业务）──────────────────────────────────────────


def test_move_transport_validation(world: World):
    _seed(world)
    maint = _token(world, MAINT, role="maintainer")

    no_key = _move(world, maint, key="")
    assert no_key.status == 400, no_key.payload
    assert no_key.payload["code"] == "invalid_argument"
    assert no_key.payload["details"]["reason"] == "idempotency_key_required"

    extra = _move(
        world, maint, body={"issue_id": DST, "title": "不许改标题"}, key="idem-move-t1"
    )
    assert extra.status == 400, extra.payload
    assert extra.payload["details"]["reason"] == "unknown_body_field"
    assert extra.payload["details"]["field"] == "title"

    null_issue = _move(world, maint, body={"issue_id": None}, key="idem-move-t2")
    assert null_issue.status == 400, null_issue.payload
    assert null_issue.payload["details"]["reason"] == "null_not_allowed"

    missing_issue = _move(world, maint, body={"reason": "无目标"}, key="idem-move-t3")
    assert missing_issue.status == 400, missing_issue.payload
    assert missing_issue.payload["code"] == "invalid_argument"
    assert missing_issue.payload["details"]["reason"] == "issue_id_required"

    long_reason = _move(
        world, maint, body={"issue_id": DST, "reason": "x" * 501}, key="idem-move-t4"
    )
    assert long_reason.status == 400, long_reason.payload
    assert long_reason.payload["details"]["reason"] == "reason_too_long"
    assert long_reason.payload["details"]["max_length"] == 500

    bad_if_match = _move(
        world, maint, body={"issue_id": DST}, key="idem-move-t5", if_match="rev=abc"
    )
    assert bad_if_match.status == 400, bad_if_match.payload
    assert bad_if_match.payload["details"]["reason"] == "if_match_invalid"

    assert _task(world)["issue_id"] == SRC
    assert _events(world, "task.moved") == []
