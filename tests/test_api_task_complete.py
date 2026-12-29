"""Task 自完成 HTTP 契约测试（0.4.5 · #362）。

真源：``docs/contracts/api-v1.yaml`` 的 ``/v1/tasks/{taskId}/complete`` +
任务完成的 10 条验收标准。

逐条落地：

1. assignee 完成自己的 Task ⇒ 200；``resolved`` + ``task.resolved`` 一条 + 最后一条
   时 Issue 自动 ``resolved``（与 progress / 验收路径同一个 ``_maybe_auto_resolve_issue``）；
2. 同一 owner 下另一个 agent（非 assignee）⇒ 403 ``forbidden_role``（同 owner 不构成权限）；
   Issue assignee / 无主 Task 也一样不算；
3. maintainer 可完成任意 Task；非项目成员 ⇒ 404（不泄露项目存在性）；
4. 已 ``resolved`` 再调 ⇒ 200 ``changed=false``，不重复事件、不 bump revision；
5. ``cancelled`` / ``refused`` ⇒ 409 ``task_terminal``；
6. 不存在的 Task ⇒ 404 ``task_not_found``；
7. ``If-Match`` revision 不符 ⇒ 409 ``version_conflict``；**先于**幂等读回：Task 已
   ``resolved`` 且带过期 ``If-Match`` 仍是 409（不是 200 ``changed=false``）；
8. ``auto_resolve_on_last_task`` OFF / 非最后一条 Task / gate 阻塞 ⇒ 对应
   ``auto_resolve_skipped``，Issue 保持 ``in_progress``；
9. 现有 ``create_acceptance`` owner 级独立性（同 owner 分身自验仍 403
   ``self_acceptance_denied``）与交付 / 验收路径不回归；
10. 契约一致性（路由 / 覆盖）由 ``test_api_contract_conformance.py`` 同批断言。
11. 0.8.1 · #506：assignee 兜底通道按 ``ROLE_ORDER`` **层级**判（``>= developer``），
    不再要求「有效角色恰好是 developer」—— maintainer / owner 缺 opt-in
    ``task:manage`` 授权时仍能完成**自己名下**的 Task（``authz_action=task:claim``）；
    非 assignee 的 maintainer / owner 仍被拒（``grant_missing``）；reporter 仍被拒。

定向测试，不跑全量 pytest。
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any

import pytest
from _api_world import World

PRJ = "prj-1"
STORY = "story-1"
PHASE = "phase-1"
TASK = "task-1"

OWNER = "human-h1"
DEV = "uid-dev"           # 该 Task 的 assignee（developer）
SIBLING = "uid-sibling"   # 同一 owner 下的另一个 agent（非 assignee）
MAINT = "uid-maint"       # maintainer
OUTSIDER = "uid-outsider"  # 非项目成员

ARTIFACT = {"kind": "git_commit", "uri": "repo@deadbeef", "sha256": "a" * 64}

_RESPONSE_FIELDS = frozenset(
    {
        "task_id",
        "issue_id",
        "status",
        "previous_status",
        "changed",
        "revision",
        "auto_resolved",
        "auto_resolve_skipped",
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


def _seed(
    world: World,
    *,
    auto_resolve: bool = True,
    assignee: str = DEV,
    task_status: str = "in_progress",
    issue_status: str = "in_progress",
    issue_assignee: str = "",
    with_task: bool = True,
    status: str | None = None,
) -> None:
    world.add_project(PRJ)
    world._conn.execute(
        "UPDATE projects SET auto_resolve_on_last_task = ? WHERE id = ?",
        (1 if auto_resolve else 0, PRJ),
    )
    world._conn.commit()
    world.add_story(STORY, PRJ, status=issue_status)
    if issue_assignee:
        world._conn.execute(
            "UPDATE issues SET assignee = ? WHERE id = ?", (issue_assignee, STORY)
        )
        world._conn.commit()
    world.add_phase(PHASE, STORY)
    if with_task:
        world.add_task(
            TASK,
            phase_id=PHASE,
            story_id=STORY,
            status=task_status,
            assignee=assignee,
        )
    _ = status  # 仅保留可读参数名（历史调用形态）


def _token(
    world: World,
    uid: str,
    *,
    role: str = "developer",
    owner: str = OWNER,
    member: bool = True,
    project: str = PRJ,
) -> str:
    world.bind_agent(uid, owner)
    token = world.mint(uid, label=uid)
    world.add_account(uid, owner_uid=owner)
    if member:
        world.add_member(uid, role, project_id=project)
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


def _complete(
    world: World,
    token: str | None,
    *,
    task_id: str = TASK,
    summary: str | None = "自测通过",
    key: str = "idem-complete-01",
    if_match: str | None = None,
    body: dict[str, Any] | None = None,
):
    headers: dict[str, str] = {}
    if key:
        headers["Idempotency-Key"] = key
    if if_match is not None:
        headers["If-Match"] = if_match
    if body is None:
        body = {"summary": summary} if summary is not None else {}
    return _call(
        world,
        "POST",
        f"/v1/tasks/{task_id}/complete",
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


def _count(world: World, sql: str, params: tuple[Any, ...] = ()) -> int:
    return int(_query(world, sql, params)[0][0])


def _events(world: World, action: str) -> list[sqlite3.Row]:
    return _query(
        world,
        "SELECT actor_uid, actor_agent, resource_type, resource_id, payload_json"
        " FROM domain_events WHERE action = ? ORDER BY id",
        (action,),
    )


# ── ① assignee 自完成 + 事件 + 最后一条自动 resolve Issue ─────────────────


def test_assignee_completes_task_and_last_task_auto_resolves_issue(world: World):
    _seed(world)
    dev = _token(world, DEV)

    response = _complete(world, dev, summary="做完并自测通过")
    assert response.status == 200, response.payload
    payload = response.payload
    assert set(payload) == _RESPONSE_FIELDS
    assert payload["task_id"] == TASK
    assert payload["issue_id"] == STORY
    assert payload["status"] == "resolved"
    assert payload["previous_status"] == "in_progress"
    assert payload["changed"] is True
    assert payload["auto_resolved"] is True
    assert payload["auto_resolve_skipped"] == ""

    row = _one(world, "SELECT status, completed_at, revision FROM flow_tasks WHERE id = ?", (TASK,))
    assert row["status"] == "resolved"
    assert row["completed_at"]
    assert int(row["revision"]) == int(payload["revision"]) >= 1

    issue = _one(world, "SELECT status, resolved_at_ms FROM issues WHERE id = ?", (STORY,))
    assert issue["status"] == "resolved"
    assert int(issue["resolved_at_ms"] or 0) > 0

    task_events = _events(world, "task.resolved")
    assert len(task_events) == 1
    assert task_events[0]["resource_type"] == "task"
    assert task_events[0]["resource_id"] == TASK
    assert task_events[0]["actor_uid"] == DEV
    ev = json.loads(task_events[0]["payload_json"])
    assert ev["issue_id"] == STORY
    assert ev["previous_status"] == "in_progress"
    assert ev["to"] == "resolved"
    assert ev["summary"] == "做完并自测通过"
    assert ev["source"] == "api"
    assert ev["actor"] == DEV
    assert ev["authz_action"] == "task:claim"

    issue_events = _events(world, "issue.resolved")
    assert len(issue_events) == 1
    assert issue_events[0]["actor_uid"] == "system"
    ip = json.loads(issue_events[0]["payload_json"])
    assert ip["reason"] == "auto_resolve_on_last_task"
    assert ip["task_id"] == TASK


def test_complete_by_task_key_resolves_same_task(world: World):
    """taskId 接受内部 id 或 task_key（与 claim 同一解析口径）。"""
    _seed(world)
    world._conn.execute("UPDATE flow_tasks SET task_key = 'T-00-001' WHERE id = ?", (TASK,))
    world._conn.commit()
    dev = _token(world, DEV)
    response = _complete(world, dev, task_id="T-00-001")
    assert response.status == 200, response.payload
    assert response.payload["task_id"] == TASK
    assert _one(world, "SELECT status FROM flow_tasks WHERE id = ?", (TASK,))["status"] == "resolved"


# ── ② 同 owner 非 assignee 403；Issue assignee / 无主 Task 也不算权限 ──────


def test_same_owner_sibling_agent_is_forbidden(world: World):
    _seed(world)
    sibling = _token(world, SIBLING)  # 与 DEV 同一 owner

    response = _complete(world, sibling)
    assert response.status == 403, response.payload
    assert response.payload["code"] == "forbidden_role"
    assert _events(world, "task.resolved") == []
    assert _one(world, "SELECT status FROM flow_tasks WHERE id = ?", (TASK,))["status"] == "in_progress"
    assert _count(world, "SELECT COUNT(*) FROM flow_tasks WHERE id = ?", (TASK,)) == 1
    assert _one(world, "SELECT assignee, revision FROM flow_tasks WHERE id = ?", (TASK,))["assignee"] == DEV


def test_issue_assignee_is_not_task_assignee(world: World):
    """Issue 的 assignee 是另一层的负责人 —— 不能代替 Task assignee 完成它。"""
    _seed(world, assignee="", issue_assignee=SIBLING)
    sibling = _token(world, SIBLING)

    response = _complete(world, sibling)
    assert response.status == 403, response.payload
    assert response.payload["code"] == "forbidden_role"
    assert _events(world, "task.resolved") == []


def test_unowned_task_cannot_be_completed_by_developer(world: World):
    _seed(world, assignee="")
    dev = _token(world, DEV)
    response = _complete(world, dev)
    assert response.status == 403, response.payload
    assert response.payload["code"] == "forbidden_role"
    assert _events(world, "task.resolved") == []


def test_reporter_cannot_complete_even_own_task(world: World):
    _seed(world, assignee="uid-reporter")
    reporter = _token(world, "uid-reporter", role="reporter")
    response = _complete(world, reporter)
    assert response.status == 403, response.payload
    assert response.payload["code"] == "forbidden_role"


# ── ③ maintainer 可完成任意 Task；非项目成员不可 ──────────────────────────


def test_maintainer_can_complete_any_task(world: World):
    _seed(world, assignee=DEV)  # 派给了别人
    maint = _token(world, MAINT, role="maintainer")

    response = _complete(world, maint)
    assert response.status == 200, response.payload
    assert response.payload["status"] == "resolved"
    assert response.payload["changed"] is True
    ev = json.loads(_events(world, "task.resolved")[0]["payload_json"])
    assert ev["authz_action"] == "task:update_status"
    assert ev["actor"] == MAINT


def test_non_member_cannot_complete(world: World):
    _seed(world, assignee=OUTSIDER)
    outsider = _token(world, OUTSIDER, member=False)

    response = _complete(world, outsider)
    assert response.status == 404, response.payload
    assert response.payload["code"] == "project_not_found"
    assert _events(world, "task.resolved") == []
    assert _one(world, "SELECT status FROM flow_tasks WHERE id = ?", (TASK,))["status"] == "in_progress"


# ── ④ 已 resolved 再调：200 changed=false，不重复事件、不 bump revision ────


def test_repeat_complete_is_noop_changed_false_without_duplicate_events(world: World):
    _seed(world)
    dev = _token(world, DEV)

    first = _complete(world, dev, key="idem-complete-01")
    assert first.status == 200, first.payload
    assert first.payload["changed"] is True
    rev_after_first = int(first.payload["revision"])
    assert len(_events(world, "task.resolved")) == 1
    assert len(_events(world, "issue.resolved")) == 1

    # 新 Idempotency-Key（不是重放同一键）再调一次：走到「已 resolved」分支
    second = _complete(world, dev, key="idem-complete-02")
    assert second.status == 200, second.payload
    assert second.payload["changed"] is False
    assert second.payload["status"] == "resolved"
    assert second.payload["previous_status"] == "resolved"
    assert second.payload["revision"] == rev_after_first
    assert second.payload["auto_resolved"] is False

    assert _one(world, "SELECT revision FROM flow_tasks WHERE id = ?", (TASK,))["revision"] == rev_after_first
    assert len(_events(world, "task.resolved")) == 1
    assert len(_events(world, "issue.resolved")) == 1

    # 同 Idempotency-Key 重放 ⇒ 返回原响应（_idem_begin 重放）
    replay = _complete(world, dev, key="idem-complete-01")
    assert replay.status == 200, replay.payload
    assert replay.payload["changed"] is True
    assert replay.payload["revision"] == rev_after_first
    assert len(_events(world, "task.resolved")) == 1


# ── ⑤ 终态：cancelled / refused ⇒ 409 task_terminal ───────────────────────


@pytest.mark.parametrize("terminal", ["cancelled", "refused"])
def test_cancelled_and_refused_tasks_return_409_task_terminal(world: World, terminal: str):
    _seed(world, task_status=terminal, issue_status="in_progress")
    dev = _token(world, DEV)
    maint = _token(world, MAINT, role="maintainer")

    for token in (dev, maint):
        response = _complete(world, token, key=f"idem-{terminal}-{token[:6]}")
        assert response.status == 409, response.payload
        assert response.payload["code"] == "task_terminal"
    assert _events(world, "task.resolved") == []
    assert _one(world, "SELECT status FROM flow_tasks WHERE id = ?", (TASK,))["status"] == terminal
    assert _one(world, "SELECT status FROM issues WHERE id = ?", (STORY,))["status"] == "in_progress"


# ── ⑥ 不存在的 Task ⇒ 404 task_not_found ──────────────────────────────────


def test_unknown_task_returns_404_task_not_found(world: World):
    _seed(world)
    dev = _token(world, DEV)
    response = _complete(world, dev, task_id="task-ghost")
    assert response.status == 404, response.payload
    assert response.payload["code"] == "task_not_found"
    assert _events(world, "task.resolved") == []


# ── ⑦ If-Match revision 不符 ⇒ 409 version_conflict ───────────────────────


def test_if_match_conflict_returns_409_version_conflict(world: World):
    _seed(world)
    dev = _token(world, DEV)
    current = int(_one(world, "SELECT revision FROM flow_tasks WHERE id = ?", (TASK,))["revision"])

    bad = _complete(world, dev, if_match=f'"rev={current + 5}"', key="idem-conflict-01")
    assert bad.status == 409, bad.payload
    assert bad.payload["code"] == "version_conflict"
    assert _one(world, "SELECT status FROM flow_tasks WHERE id = ?", (TASK,))["status"] == "in_progress"
    assert _events(world, "task.resolved") == []

    good = _complete(world, dev, if_match=f'"rev={current}"', key="idem-conflict-02")
    assert good.status == 200, good.payload
    assert good.payload["changed"] is True


def test_resolved_task_with_stale_if_match_still_returns_409_version_conflict(world: World):
    """0.4.5 复审 · If-Match 优先级：Task 已 resolved 且带过期 If-Match ⇒ 409。

    契约：给了 ``If-Match`` 且与当前 revision 不符 ⇒ 409 ``version_conflict``。
    ``resolved`` 的 200 ``changed=false`` 只是**幂等读回**（无 If-Match 或 If-Match
    恰等于当前 revision），不能把过期的前置条件吞成 200。因此 revision 校验必须在
    ``resolved`` 幂等分支之前（``_idem_begin`` 重放之后）。
    """
    _seed(world)
    dev = _token(world, DEV)

    first = _complete(world, dev, key="idem-resolved-01")
    assert first.status == 200, first.payload
    rev = int(first.payload["revision"])
    assert len(_events(world, "task.resolved")) == 1

    stale = _complete(world, dev, if_match=f'"rev={rev - 1}"', key="idem-resolved-02")
    assert stale.status == 409, stale.payload
    assert stale.payload["code"] == "version_conflict"
    assert stale.payload["details"]["current_revision"] == rev
    # 幂等读回没有发生：不重复事件、不 bump revision
    assert len(_events(world, "task.resolved")) == 1
    assert _one(world, "SELECT revision FROM flow_tasks WHERE id = ?", (TASK,))["revision"] == rev

    # 对照：If-Match 命中当前 revision（或无 If-Match）⇒ 仍是 200 changed=false
    same = _complete(world, dev, if_match=f'"rev={rev}"', key="idem-resolved-03")
    assert same.status == 200, same.payload
    assert same.payload["changed"] is False
    assert same.payload["revision"] == rev
    plain = _complete(world, dev, key="idem-resolved-04")
    assert plain.status == 200, plain.payload
    assert plain.payload["changed"] is False
    assert len(_events(world, "task.resolved")) == 1


def test_complete_task_precondition_requires_issues_table():
    """0.4.5 复审 nit：``record_task_resolved`` 会调 ``_maybe_auto_resolve_issue()`` 读
    ``issues``（自动收口最后一条 Task）⇒ ``_REQUIRED_TABLES["complete_task"]`` 必须含
    ``issues``，缺表时走迁移前置错误（显式失败），而不是收口到一半 500。"""
    from shepherd.flow import commands as flow_commands

    required = flow_commands._REQUIRED_TABLES["complete_task"]
    assert "issues" in required and "flow_tasks" in required


def test_complete_validates_transport_shape(world: World):
    """body 白名单 / summary 上限 / Idempotency-Key 必填 / If-Match 形状不合 ⇒ 400。"""
    _seed(world)
    dev = _token(world, DEV)

    unknown = _complete(world, dev, body={"summary": "ok", "status": "resolved"})
    assert unknown.status == 400, unknown.payload
    assert unknown.payload["details"]["reason"] == "unknown_body_field"

    too_long = _complete(world, dev, body={"summary": "字" * 201})
    assert too_long.status == 400, too_long.payload
    assert too_long.payload["details"]["reason"] == "summary_too_long"

    no_key = _complete(world, dev, key="")
    assert no_key.status == 400, no_key.payload
    assert no_key.payload["details"]["reason"] == "idempotency_key_required"

    bad_if_match = _complete(world, dev, if_match="abc")
    assert bad_if_match.status == 400, bad_if_match.payload
    assert bad_if_match.payload["details"]["reason"] == "if_match_invalid"

    assert _one(world, "SELECT status FROM flow_tasks WHERE id = ?", (TASK,))["status"] == "in_progress"


# ── ⑧ auto_resolve 开关 OFF / 非最后一条 / gate 阻塞 ───────────────────────


def test_auto_resolve_switch_off_keeps_issue_in_progress(world: World):
    _seed(world, auto_resolve=False)
    dev = _token(world, DEV)

    response = _complete(world, dev)
    assert response.status == 200, response.payload
    assert response.payload["status"] == "resolved"
    assert response.payload["auto_resolved"] is False
    assert response.payload["auto_resolve_skipped"] == "switch_off"
    assert _one(world, "SELECT status FROM flow_tasks WHERE id = ?", (TASK,))["status"] == "resolved"
    assert _one(world, "SELECT status FROM issues WHERE id = ?", (STORY,))["status"] == "in_progress"
    assert len(_events(world, "task.resolved")) == 1
    assert _events(world, "issue.resolved") == []


def test_non_last_task_does_not_auto_resolve_issue(world: World):
    _seed(world)
    world.add_task("task-2", phase_id=PHASE, story_id=STORY, sequence=2, status="open")
    dev = _token(world, DEV)

    response = _complete(world, dev)
    assert response.status == 200, response.payload
    assert response.payload["auto_resolved"] is False
    assert response.payload["auto_resolve_skipped"] == "tasks_not_resolved"
    assert _one(world, "SELECT status FROM issues WHERE id = ?", (STORY,))["status"] == "in_progress"
    assert _events(world, "issue.resolved") == []


def test_refused_sibling_task_blocks_issue_auto_resolve(world: World):
    """gate 守卫阻塞（refused Task 仍算未完成）⇒ 只记 skipped，Issue 保持原地。"""
    _seed(world)
    world.add_task("task-2", phase_id=PHASE, story_id=STORY, sequence=2, status="refused")
    dev = _token(world, DEV)

    response = _complete(world, dev)
    assert response.status == 200, response.payload
    assert response.payload["status"] == "resolved"
    assert response.payload["auto_resolved"] is False
    assert response.payload["auto_resolve_skipped"] == "tasks_refused"
    assert _one(world, "SELECT status FROM issues WHERE id = ?", (STORY,))["status"] == "in_progress"
    assert _events(world, "issue.resolved") == []


# ── ⑨ 交付 / 验收路径与 owner 级独立性不回归 ───────────────────────────────


def test_delivery_and_acceptance_path_unchanged_and_self_acceptance_still_denied(world: World):
    """complete 不替代交付 / 验收：旧路径照走；同 owner 分身自验仍 403。"""
    _seed(world, auto_resolve=False, assignee="")
    dev = _token(world, DEV)
    twin = _token(world, SIBLING)  # 同 owner 的另一个 agent
    reviewer = _token(world, MAINT, role="maintainer", owner="human-h2")

    claim = _call(
        world, "POST", f"/v1/tasks/{TASK}/claims", token=dev, body={"lease_seconds": 120}
    )
    assert claim.status == 201, claim.payload
    delivery = _call(
        world,
        "POST",
        f"/v1/tasks/{TASK}/deliveries",
        token=dev,
        body={"fence": claim.payload["fence"], "artifacts": [dict(ARTIFACT)]},
    )
    assert delivery.status == 201, delivery.payload
    delivery_id = delivery.payload["delivery_id"]

    denied = _call(
        world,
        "POST",
        f"/v1/deliveries/{delivery_id}/acceptances",
        token=reviewer,
        body={"assignee_uid": SIBLING, "criteria_version": "v1"},
    )
    assert denied.status == 403, denied.payload
    assert denied.payload["code"] == "self_acceptance_denied"
    _ = twin

    acceptance = _call(
        world,
        "POST",
        f"/v1/deliveries/{delivery_id}/acceptances",
        token=reviewer,
        body={"assignee_uid": MAINT, "criteria_version": "v1"},
    )
    assert acceptance.status == 201, acceptance.payload
    verdict = _call(
        world,
        "POST",
        f"/v1/acceptances/{acceptance.payload['acceptance_id']}/verdict",
        token=reviewer,
        body={"verdict": "pass"},
    )
    assert verdict.status == 200, verdict.payload
    assert verdict.payload["task_status"] == "resolved"
    assert _count(world, "SELECT COUNT(*) FROM acceptance_tasks") == 1
    # 验收路径的对外留痕仍是 acceptance.decided（不混入 task.resolved）
    assert _events(world, "task.resolved") == []


# ── ⑩ 0.8.1 · #506：兜底通道按 ROLE_ORDER 层级（>= developer） ────────────


def _default_grant_token(world: World, uid: str, *, role: str) -> str:
    """只持 ``DEFAULT_SELF_GRANTS``（**无** opt-in ``task:manage``）的角色凭据。

    夹具缺省「按角色补全全部 self 作用域」会把 ``task:manage`` 也铺上 —— 那样高档
    通道直接通过，``task:update_status`` 失败后回落到 assignee 通道的那条路径就走不到。
    关掉补全，得到与 ``ownership.confirm`` 同语义的默认授权集合。
    """
    world.grant_scopes_for_role = False
    return _token(world, uid, role=role)


def _grants_of(world: World, uid: str) -> set[str]:
    from shepherd.identity_store import get_identity_db_path

    conn = sqlite3.connect(get_identity_db_path())
    try:
        rows = conn.execute(
            "SELECT scope FROM agent_permission_grants WHERE agent_uid = ?", (uid,)
        ).fetchall()
    finally:
        conn.close()
    return {str(row[0]) for row in rows}


@pytest.mark.parametrize("role", ["maintainer", "owner"])
def test_role_at_or_above_developer_without_task_manage_completes_own_task(
    world: World, role: str
):
    """#506：升角色不该丢权限 —— 缺 opt-in ``task:manage`` 时仍能完成自己名下的 Task。

    ⚠️ 契约变更（0.8.1）：assignee 兜底通道原按「有效角色**恰好**是 developer」的相等
    判断放行；maintainer / owner 缺 ``task:manage`` 时 ``task:update_status`` 报
    ``grant_missing``，回头走 assignee 通道又被相等判断打回 ⇒ 403 ``grant_missing``。
    现在按 ``ROLE_ORDER`` 层级判（``>= developer``）—— 授权条件仍是 ``assignee == 自己``。
    """
    uid = f"uid-{role}-own"
    _seed(world, assignee=uid)
    token = _default_grant_token(world, uid, role=role)
    grants = _grants_of(world, uid)
    assert "task:manage" not in grants, grants  # 高档通道确实是缺授权的那一档
    assert "task:work" in grants and "task:read_own" in grants, grants

    response = _complete(world, token, key=f"idem-own-{role}")
    assert response.status == 200, response.payload
    assert response.payload["status"] == "resolved"
    assert response.payload["changed"] is True
    ev = json.loads(_events(world, "task.resolved")[0]["payload_json"])
    assert ev["authz_action"] == "task:claim"
    assert ev["actor"] == uid


@pytest.mark.parametrize("role", ["maintainer", "owner"])
def test_role_at_or_above_developer_without_task_manage_cannot_complete_others_task(
    world: World, role: str
):
    """层级放宽只对「自己的」Task 生效：非 assignee 仍被拒（403 forbidden_role）。

    失效码从 ``grant_missing``（高档动作缺授权）变成 ``forbidden_role``（assignee 条件
    不过）—— 这是「进了兜底通道但条件不满足」的正常外观，与 ``_verify_role_or_own``
    的回落失败同码。
    """
    _seed(world, assignee=DEV)  # 派给了别人
    uid = f"uid-{role}-other"
    token = _default_grant_token(world, uid, role=role)
    assert "task:manage" not in _grants_of(world, uid)

    response = _complete(world, token, key=f"idem-other-{role}")
    assert response.status == 403, response.payload
    assert response.payload["code"] == "forbidden_role"
    assert _events(world, "task.resolved") == []
    assert _one(world, "SELECT status FROM flow_tasks WHERE id = ?", (TASK,))["status"] == "in_progress"


def test_reporter_with_default_grants_is_still_denied_on_own_task(world: World):
    """不扩大 reporter 权限：即使 assignee 是自己 + 持默认授权，也进不了兜底通道。

    拒绝码是高档动作那条（``grant_missing``，原有口径）：reporter 在兜底动作
    ``task:claim`` 的**角色门槛**（最低 developer）就被拦下，进不到 assignee 条件层。
    """
    uid = "uid-reporter-own"
    _seed(world, assignee=uid)
    token = _default_grant_token(world, uid, role="reporter")
    assert "task:work" in _grants_of(world, uid)

    response = _complete(world, token, key="idem-reporter-own")
    assert response.status == 403, response.payload
    assert response.payload["code"] == "grant_missing"
    assert _events(world, "task.resolved") == []
    assert _one(world, "SELECT status FROM flow_tasks WHERE id = ?", (TASK,))["status"] == "in_progress"
