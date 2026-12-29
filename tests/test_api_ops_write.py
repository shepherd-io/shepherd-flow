"""写侧批次 E · 改派 / 幂等结果查询 的 HTTP 契约测试。

真源：``docs/contracts/api-v1.yaml`` 的两小节（``/v1/tasks/{taskId}/reassign``、
``/v1/operations/{key}``）。

五条硬判据（本批验收要求，逐条落地）：

1. **改派 = 换人 + 交出继承基点** —— 200 只回 ``{inherited, base_ref, handoff_commit}``；
   任务 ``assignee`` 真的换了、``revision`` 真的 +1、事件里也记了。
2. **继承基点的来源是钩子放行的提交** —— 取该任务最后一条 ``pushed_commits``；
   ``author_mismatch=1`` 的行不当基点；无可用 commit ⇒ ``inherited=False`` 且
   两字段为空串（空串 = 沿用任务原基线，内核不编一个分支名）。
3. **active claim 挡改派** —— 409 ``already_claimed``，一个字节都不写；
   已过期的租约先落 ``expired`` 再放行（与 claim 同一口径）。
4. **幂等结果查询只读账本** —— 200 回「当时那次的 status_code + 响应体」，
   副作用条数不变；未知键 / 别人的键 / 已过 TTL ⇒ 404；未写回 ⇒ 409
   ``idempotency_in_progress``。
5. **权限** —— 改派要 maintainer；developer 打到这里与「项目不可见」同一形状（404）。

机器约束（卡片）：定向测试，不起 gateway、不跑全量。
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
DEVELOPER = "uid-dev"
DEVELOPER2 = "uid-dev-2"


@pytest.fixture()
def world(tmp_path, monkeypatch):
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(tmp_path / "absent-identity.db"))
    w = World(tmp_path)
    try:
        yield w
    finally:
        w.close()


# ── 造数 ──────────────────────────────────────────────────────────────────


def _project(world: World) -> None:
    world.add_project(PRJ)
    # 0.6.0 · #408：本文件「过租 claim 先落 expired 再改派」的用例断言的是懒清理旧语义
    # （现为显式 opt-in 的 claim_lease_expiry='lazy'）；默认 off 见 tests/test_claim_lease_expiry.py
    world._conn.execute("UPDATE projects SET claim_lease_expiry = 'lazy' WHERE id = ?", (PRJ,))
    world._conn.commit()
    world.add_story(STORY, PRJ)
    world.add_phase(PHASE, STORY)
    world.add_task(TASK, phase_id=PHASE, story_id=STORY)
    # 改派目标必须真在账上（``accounts`` 有一行）；造数时一并备好。
    _token(world, DEVELOPER2, role="developer")


def _token(world: World, uid: str, *, role: str) -> str:
    token = world.mint(uid, label=uid)
    world.add_member(uid, role, project_id=PRJ)
    return token


def _now_ms() -> int:
    return int(time.time() * 1000)


def _add_pushed_commit(
    world: World,
    *,
    ref: str,
    sha: str,
    accepted_at_ms: int | None = None,
    author_mismatch: int = 0,
    fence: int = 1,
    task_id: str = TASK,
) -> None:
    """直接写 ``pushed_commits``（后台钩子的产物，没有 HTTP 入口可造）。"""
    conn = world.writer()
    try:
        conn.execute(
            "INSERT INTO pushed_commits (run_id, task_id, ref, commit_sha, parent_sha,"
            " author_name, author_email, pusher_uid, pusher_gitlab, fence,"
            " accepted_at_ms, hook_version, author_mismatch)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                "run-1",
                task_id,
                ref,
                sha,
                "",
                "someone",
                "someone@example.invalid",
                DEVELOPER,
                "git-user",
                fence,
                int(accepted_at_ms if accepted_at_ms is not None else _now_ms()),
                "v1",
                author_mismatch,
            ),
        )
        conn.commit()
    finally:
        conn.close()


def _insert_idempotency_row(
    world: World,
    *,
    key: str,
    uid: str,
    status_code: int,
    response: Any = None,
    expires_at_ms: int | None = None,
    body_hash: str = "0" * 64,
) -> None:
    now = _now_ms()
    conn = world.writer()
    try:
        conn.execute(
            "INSERT INTO idempotency_keys (key, subject_uid, method, path, body_hash,"
            " status_code, response_json, created_at_ms, expires_at_ms)"
            " VALUES (?,?,?,?,?,?,?,?,?)",
            (
                key,
                uid,
                "COMMAND",
                "flow.commands.claim",
                body_hash,
                status_code,
                json.dumps(response) if response is not None else "",
                now,
                int(expires_at_ms if expires_at_ms is not None else now + 3_600_000),
            ),
        )
        conn.commit()
    finally:
        conn.close()


# ── 请求 / 读库 ───────────────────────────────────────────────────────────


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


def _reassign(
    world: World,
    token: str,
    *,
    to_uid: str = DEVELOPER2,
    reason: str = "handoff",
    key: str = "idem-reassign-01",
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


def _claim(world: World, token: str, *, task_id: str = TASK):
    return _call(
        world,
        "POST",
        f"/v1/tasks/{task_id}/claims",
        token=token,
        body={"lease_seconds": 120},
        headers={"Idempotency-Key": f"idem-claim-{task_id}"},
    )


def _release(world: World, token: str, claim_id: str, *, reason: str = "released"):
    return _call(
        world,
        "DELETE",
        f"/v1/claims/{claim_id}",
        token=token,
        body={"reason": reason},
        headers={"Idempotency-Key": f"idem-release-{claim_id}"},
    )


# ── ① 改派：200 形状 / 换人 / revision / 事件 ─────────────────────────────


def test_reassign_switches_assignee_and_reports_the_three_facts(world: World):
    _project(world)
    maintainer = _token(world, MAINTAINER, role="maintainer")
    before = int(_one(world, "SELECT revision FROM flow_tasks WHERE id = ?", (TASK,))["revision"])

    response = _reassign(world, maintainer)

    assert response.status == 200, response.payload
    assert set(response.payload) == {
        "inherited", "base_ref", "handoff_commit", "previous_workspace_id"
    }
    assert response.payload == {
        "inherited": False, "base_ref": "", "handoff_commit": "", "previous_workspace_id": ""
    }

    task = _one(world, "SELECT assignee, revision FROM flow_tasks WHERE id = ?", (TASK,))
    assert task["assignee"] == DEVELOPER2
    assert int(task["revision"]) == before + 1

    event = _one(
        world,
        "SELECT action, payload_json FROM domain_events WHERE action = 'task.reassigned'",
    )
    payload = json.loads(event["payload_json"])
    assert payload["to_uid"] == DEVELOPER2
    assert payload["inherited"] is False


def test_reassign_is_idempotent_on_the_same_key(world: World):
    """同键重放只换一次人：第二次回放同一响应，revision 不再 +1。"""
    _project(world)
    maintainer = _token(world, MAINTAINER, role="maintainer")

    first = _reassign(world, maintainer)
    assert first.status == 200, first.payload
    revision = _one(world, "SELECT revision FROM flow_tasks WHERE id = ?", (TASK,))["revision"]

    again = _reassign(world, maintainer)
    assert again.status == 200, again.payload
    assert again.payload == first.payload
    assert _one(world, "SELECT revision FROM flow_tasks WHERE id = ?", (TASK,))["revision"] == revision
    assert _count(world, "SELECT COUNT(*) FROM domain_events WHERE action = 'task.reassigned'") == 1


# ── ② 继承基点：最后一条钩子放行的提交 ────────────────────────────────────


def test_reassign_inherits_the_last_released_commit(world: World):
    _project(world)
    maintainer = _token(world, MAINTAINER, role="maintainer")
    now = _now_ms()
    _add_pushed_commit(
        world, ref="refs/heads/task/old", sha="a" * 40, accepted_at_ms=now - 2000, fence=1
    )
    _add_pushed_commit(
        world, ref="refs/heads/task/newer", sha="b" * 40, accepted_at_ms=now - 1000, fence=2
    )

    response = _reassign(world, maintainer)

    assert response.status == 200, response.payload
    assert response.payload["inherited"] is True
    assert response.payload["base_ref"] == "refs/heads/task/newer"
    assert response.payload["handoff_commit"] == "b" * 40


def test_reassign_ignores_commits_with_author_mismatch(world: World):
    """``author_mismatch=1`` 的行虽然在表里，却说不清是谁的产出 ⇒ 不当继承基点。"""
    _project(world)
    maintainer = _token(world, MAINTAINER, role="maintainer")
    now = _now_ms()
    _add_pushed_commit(
        world, ref="refs/heads/task/clean", sha="c" * 40, accepted_at_ms=now - 2000
    )
    _add_pushed_commit(
        world,
        ref="refs/heads/task/suspect",
        sha="d" * 40,
        accepted_at_ms=now - 1000,
        author_mismatch=1,
    )

    response = _reassign(world, maintainer)

    assert response.status == 200, response.payload
    assert response.payload["base_ref"] == "refs/heads/task/clean"
    assert response.payload["handoff_commit"] == "c" * 40


def test_reassign_writes_the_handoff_point_on_the_previous_claim(world: World):
    """继承基点落到**上一条**领取行的 ``handoff_commit``（列注释即此用途）。"""
    _project(world)
    maintainer = _token(world, MAINTAINER, role="maintainer")
    developer = _token(world, DEVELOPER, role="developer")
    claim = _claim(world, developer)
    assert claim.status == 201, claim.payload
    # reason=reassigned 是**管理员收回**（判 task:reassign，maintainer），不是领取者自己放手；
    # 领取者自己放手是 reason=released。这里要的是「上一条领取行已退出 active」这个前提。
    released = _release(world, maintainer, claim.payload["claim_id"], reason="reassigned")
    assert released.status == 200, released.payload
    _add_pushed_commit(world, ref="refs/heads/task/work", sha="e" * 40)

    response = _reassign(world, maintainer)

    assert response.status == 200, response.payload
    row = _one(
        world,
        "SELECT handoff_commit FROM task_claims WHERE claim_id = ?",
        (claim.payload["claim_id"],),
    )
    assert row["handoff_commit"] == "e" * 40


# ── ③ active claim 挡改派；过期租约不挡 ───────────────────────────────────


def test_reassign_is_rejected_while_a_claim_is_active(world: World):
    _project(world)
    maintainer = _token(world, MAINTAINER, role="maintainer")
    developer = _token(world, DEVELOPER, role="developer")
    claim = _claim(world, developer)
    assert claim.status == 201, claim.payload
    before = _one(world, "SELECT assignee, revision FROM flow_tasks WHERE id = ?", (TASK,))

    response = _reassign(world, maintainer)

    assert response.status == 409, response.payload
    assert response.payload["code"] == "already_claimed"
    assert response.payload["details"]["claim_id"] == claim.payload["claim_id"]
    after = _one(world, "SELECT assignee, revision FROM flow_tasks WHERE id = ?", (TASK,))
    assert (after["assignee"], after["revision"]) == (before["assignee"], before["revision"])
    assert _count(world, "SELECT COUNT(*) FROM domain_events WHERE action = 'task.reassigned'") == 0


def test_reassign_expires_a_stale_lease_instead_of_blocking(world: World):
    """已过期的租约先落 ``expired``（与 claim 同一口径），不挡改派。"""
    _project(world)
    maintainer = _token(world, MAINTAINER, role="maintainer")
    developer = _token(world, DEVELOPER, role="developer")
    claim = _claim(world, developer)
    assert claim.status == 201, claim.payload
    conn = world.writer()
    try:
        conn.execute(
            "UPDATE task_claims SET lease_expires_at_ms = ? WHERE claim_id = ?",
            (_now_ms() - 60_000, claim.payload["claim_id"]),
        )
        conn.commit()
    finally:
        conn.close()

    response = _reassign(world, maintainer)

    assert response.status == 200, response.payload
    expiring = _one(
        world, "SELECT state, release_reason FROM task_claims WHERE claim_id = ?",
        (claim.payload["claim_id"],),
    )
    assert (expiring["state"], expiring["release_reason"]) == ("expired", "expired")


# ── ④ 入参与权限 ──────────────────────────────────────────────────────────


def test_reassign_requires_maintainer(world: World):
    """成员但角色不足 ⇒ **403 forbidden_role**（不是 404 —— 他知道项目存在）。

    404 只保护「项目存不存在」这条信息；调用方本来就是该项目成员，再回 404 只会
    让他以为打错了 task id。非成员的情形是另一条用例（404 project_not_found，
    见 ``test_api_write_denial_audit.py``），两条一起构成契约里 403 / 404 的分界。
    """
    _project(world)
    developer = _token(world, DEVELOPER, role="developer")
    response = _reassign(world, developer)

    assert response.status == 403, response.payload
    assert response.payload["code"] == "forbidden_role"
    assert response.payload["details"]["failed_level"] == "project_authorized"


def test_reassign_validates_body_and_targets(world: World):
    _project(world)
    maintainer = _token(world, MAINTAINER, role="maintainer")

    missing = _call(
        world,
        "POST",
        f"/v1/tasks/{TASK}/reassign",
        token=maintainer,
        body={"reason": "handoff"},
        headers={"Idempotency-Key": "idem-reassign-bad-1"},
    )
    assert missing.status == 400, missing.payload
    assert missing.payload["details"]["reason"] == "to_uid_required"

    ghost = _reassign(world, maintainer, to_uid="uid-ghost", key="idem-reassign-bad-2")
    assert ghost.status == 400, ghost.payload
    assert ghost.payload["code"] == "invalid_argument"

    unknown_task = _reassign(world, maintainer, key="idem-reassign-bad-3", task_id="task-ghost")
    assert unknown_task.status == 404, unknown_task.payload
    assert unknown_task.payload["code"] == "task_not_found"


# ── ⑤ 幂等结果查询：只读、按主体、TTL 与进行中 ────────────────────────────


def test_operation_lookup_returns_the_recorded_response_without_side_effects(world: World):
    _project(world)
    developer = _token(world, DEVELOPER, role="developer")
    claim = _claim(world, developer)
    assert claim.status == 201, claim.payload
    claims_before = _count(world, "SELECT COUNT(*) FROM task_claims WHERE task_id = ?", (TASK,))
    events_before = _count(world, "SELECT COUNT(*) FROM domain_events")

    response = _call(
        world, "GET", "/v1/operations/idem-claim-task-1", token=developer
    )

    assert response.status == 200, response.payload
    assert set(response.payload) == {"status_code", "response"}
    assert response.payload["status_code"] == 201
    assert response.payload["response"]["claim_id"] == claim.payload["claim_id"]
    assert response.payload["response"]["fence"] == claim.payload["fence"]
    # 绝不重放副作用
    assert _count(world, "SELECT COUNT(*) FROM task_claims WHERE task_id = ?", (TASK,)) == claims_before
    assert _count(world, "SELECT COUNT(*) FROM domain_events") == events_before


def test_operation_lookup_is_scoped_to_the_caller(world: World):
    """别人的键对本次调用方等于不存在（幂等表按 ``(key, subject_uid)`` 划作用域）。"""
    _project(world)
    developer = _token(world, DEVELOPER, role="developer")
    # 只铸凭据、不入项目成员：查自己的操作结果不需要任何项目角色（幂等账按主体划作用域）。
    other = world.mint(DEVELOPER2, label=DEVELOPER2)
    assert _claim(world, developer).status == 201
    _insert_idempotency_row(
        world,
        key="idem-private-key",
        uid=DEVELOPER,
        status_code=201,
        response={"ok": True, "data": {"secret": "x"}},
    )

    # 同一个键：本人查得到（否则「404」可能只是「端点坏了」的巧合）
    mine = _call(world, "GET", "/v1/operations/idem-private-key", token=developer)
    assert mine.status == 200, mine.payload
    assert mine.payload["response"] == {"secret": "x"}

    response = _call(world, "GET", "/v1/operations/idem-private-key", token=other)

    assert response.status == 404, response.payload
    assert response.payload["code"] == "operation_not_found"


def test_operation_lookup_unknown_or_expired_key_is_404(world: World):
    _project(world)
    developer = _token(world, DEVELOPER, role="developer")

    unknown = _call(world, "GET", "/v1/operations/never-used-key", token=developer)
    assert unknown.status == 404, unknown.payload
    assert unknown.payload["code"] == "operation_not_found"

    _insert_idempotency_row(
        world,
        key="idem-expired-key",
        uid=DEVELOPER,
        status_code=200,
        response={"ok": True, "data": {}},
        expires_at_ms=_now_ms() - 1_000,
    )
    expired = _call(world, "GET", "/v1/operations/idem-expired-key", token=developer)
    assert expired.status == 404, expired.payload
    assert expired.payload["code"] == "operation_not_found"


def test_operation_lookup_in_progress_is_409(world: World):
    """账已登记、结果未写回 ⇒ 409（不拿 ``status_code=0`` 冒充「当时那次响应」）。"""
    _project(world)
    developer = _token(world, DEVELOPER, role="developer")
    _insert_idempotency_row(world, key="idem-running-key", uid=DEVELOPER, status_code=0)

    response = _call(world, "GET", "/v1/operations/idem-running-key", token=developer)

    assert response.status == 409, response.payload
    assert response.payload["code"] == "idempotency_in_progress"


def test_operation_lookup_requires_a_credential(world: World):
    _project(world)
    response = _call(world, "GET", "/v1/operations/whatever-key")
    assert response.status == 401, response.payload
    assert response.payload["code"] == "unauthorized"


# ── ⑥ 四态跟随 assignee（#539）：open → assigned / assigned → open ──────────


def test_reassign_moves_an_open_task_to_assigned(world: World):
    """``open`` 无主 + reassign 到人 ⇒ ``status='assigned'``（不再停在 ``open``）。"""
    _project(world)
    maintainer = _token(world, MAINTAINER, role="maintainer")
    before = _one(world, "SELECT status, assignee FROM flow_tasks WHERE id = ?", (TASK,))
    assert (before["status"], before["assignee"]) == ("open", "")

    response = _reassign(world, maintainer)

    assert response.status == 200, response.payload
    task = _one(world, "SELECT status, assignee FROM flow_tasks WHERE id = ?", (TASK,))
    assert (task["status"], task["assignee"]) == ("assigned", DEVELOPER2)


def test_withdrawing_a_task_resets_assigned_back_to_open(world: World):
    """``to_uid=""`` 撤回 ⇒ ``assignee=''`` 且 ``assigned`` 回 ``open``（回到可领取）。"""
    _project(world)
    maintainer = _token(world, MAINTAINER, role="maintainer")
    assigned = _reassign(world, maintainer)
    assert assigned.status == 200, assigned.payload
    assert (
        _one(world, "SELECT status FROM flow_tasks WHERE id = ?", (TASK,))["status"]
        == "assigned"
    )

    withdrawn = _reassign(world, maintainer, to_uid="", reason="withdraw", key="idem-withdraw-01")

    assert withdrawn.status == 200, withdrawn.payload
    task = _one(world, "SELECT status, assignee FROM flow_tasks WHERE id = ?", (TASK,))
    assert (task["status"], task["assignee"]) == ("open", "")


@pytest.mark.parametrize("status", ["in_progress", "resolved"])
def test_reassign_does_not_move_non_open_states(world: World, status: str):
    """``in_progress`` / 终态只换人，状态原样 —— 状态机仍归 claim / release / verdict 推。"""
    _project(world)
    maintainer = _token(world, MAINTAINER, role="maintainer")
    conn = world.writer()
    try:
        conn.execute(
            "UPDATE flow_tasks SET status = ?, assignee = ? WHERE id = ?",
            (status, DEVELOPER, TASK),
        )
        conn.commit()
    finally:
        conn.close()

    response = _reassign(world, maintainer)

    assert response.status == 200, response.payload
    task = _one(world, "SELECT status, assignee FROM flow_tasks WHERE id = ?", (TASK,))
    assert (task["status"], task["assignee"]) == (status, DEVELOPER2)


def test_status_correction_accepts_assigned_as_target(world: World):
    """0.8.2 · #540（§5.1 17）：状态纠错的有效目录含新内置状态 `assigned` ⇒ 200。

    契约变更：0.8.1 及之前 `target_status='assigned'` 是 400 `invalid_status`（内置 7 态
    不含它）；迁移 073 后 `valid_status_catalog` 含 `assigned`，读面同步可见。
    """
    _project(world)
    maintainer = _token(world, MAINTAINER, role="maintainer")

    response = _call(
        world,
        "POST",
        f"/v1/issues/{STORY}/status-corrections",
        token=maintainer,
        body={"target_status": "assigned", "reason": "补登记：任务已指派未开工"},
    )

    assert response.status == 200, response.payload
    assert response.payload["status"] == "assigned"
    assert response.payload["previous_status"] == "open"
    assert response.payload["changed"] is True
    read = _call(world, "GET", f"/v1/issues/{STORY}", token=maintainer)
    assert read.status == 200, read.payload
    assert read.payload["status"] == "assigned"
