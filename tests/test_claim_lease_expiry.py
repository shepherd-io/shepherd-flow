"""项目级 claim 租约过期开关（0.6.0 · #408 · 迁移 063）测试。

真源：``docs/design/api-and-state-integrity.md``（claim 租约与过期策略 0.6.0 · #408）、
``docs/contracts/api-v1.yaml``（Project / ProjectTaskSettingsInput / ProjectTaskSettingsResult /
TaskExecutionClaim）、``src/shepherd/flow/claim_lease_expiry.py``。

覆盖判据（逐条）：

1. 默认 ``off``：一条过了 ``lease_expires_at_ms`` 的 active claim **不会被**任何无关命令
   （claim / decline / reassign）顺手落成 ``expired`` —— 行仍是 active、任务
   ``status`` / ``assignee`` / ``revision`` 一个字节不改、没有 ``claim.expired`` 事件；
   对手领取 / 拒绝 / 改派一律 409 ``already_claimed``（先显式 release / revoke）；
2. 默认 ``off`` 读面同源：``GET /v1/tasks/{taskId}/execution`` 与 Issue 详情的
   ``tasks[].execution`` 都报 ``effective_state == state``、``lease_expired == false``、
   ``last_failure`` 不出现 ``lease_expired``；
3. 默认 ``off`` 写侧同源：过租 claim 的持有者**仍能**给自己的 run 写（heartbeat 200，
   续租正常），**仍能**开新 run（``start_run`` 201）—— 不会出现「claim 有效但无权写」死锁；
4. ``lazy``（显式 opt-in）：保留旧行为 —— 读面按租约投影 ``expired`` /
   ``lease_expired=true``（不写库）；下一个无关命令（claim / decline / reassign）把过租
   active 行落 ``expired``、解锁任务、写 ``claim.expired``；
5. ``lazy`` 写侧旧行为：过租 claim 的 run 写 409 ``lease_expired``、``start_run`` 409
   ``lease_expired``；
6. PATCH task-settings 写 ``claim_lease_expiry``：maintainer 200 + 事件
   ``project.task_settings_changed``（from/to）、同值 no-op、非法值 400
   ``invalid_task_settings``、developer 403、项目读面暴露；
7. 切换模式**不**改写存量 active 行（不把过租行落 expired、不复活 expired 行）；
8. 迁移 063：列存在 + 老库 ``ensure_schema`` 自愈（DROP COLUMN 后补回、默认 ``off``）；
9. 纯函数：``normalize_claim_lease_expiry`` / ``claim_lease_expiry_of`` 兜底 /
   ``effective_claim_state`` 同源判据。

定向测试：只跑本文件。
"""

from __future__ import annotations

import itertools
import json
import sqlite3
from typing import Any

import pytest
from _api_world import World

PRJ = "prj-1"
STORY = "story-1"
PHASE = "phase-1"
TASK = "task-1"
TASK2 = "task-2"

AGENT_A = "uid-agent-a"
AGENT_B = "uid-agent-b"
MAINT = "uid-maint"

_KEYS = itertools.count(1)


@pytest.fixture()
def world(tmp_path, monkeypatch):
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(tmp_path / "absent-identity.db"))
    w = World(tmp_path)
    try:
        yield w
    finally:
        w.close()


# ── 造数 / 请求 / 读库 ────────────────────────────────────────────────────


def _seed(world: World, *, mode: str = "off") -> None:
    world.add_project(PRJ)
    world._conn.execute(
        "UPDATE projects SET claim_lease_expiry = ?, auto_resolve_on_last_task = 0"
        " WHERE id = ?",
        (mode, PRJ),
    )
    world._conn.commit()
    world.add_story(STORY, PRJ, status="in_progress")
    world.add_phase(PHASE, STORY)
    world.add_task(TASK, phase_id=PHASE, story_id=STORY)


def _token(
    world: World,
    uid: str,
    *,
    role: str = "developer",
    label: str | None = None,
) -> str:
    token = world.mint(uid, label=label or uid)
    world.add_account(uid, owner_uid="human-owner")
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


def _claim(world: World, token: str, *, task_id: str = TASK, lease: int = 120):
    return _call(
        world,
        "POST",
        f"/v1/tasks/{task_id}/claims",
        token=token,
        body={"lease_seconds": lease},
        headers={"Idempotency-Key": f"idem-claim-{next(_KEYS)}"},
    )


def _release(world: World, token: str, claim_id: str):
    return _call(
        world,
        "DELETE",
        f"/v1/claims/{claim_id}",
        token=token,
        body={"reason": "released"},
        headers={"Idempotency-Key": f"idem-release-{next(_KEYS)}"},
    )


def _start_run(world: World, token: str, *, claim_id: str, fence: int):
    return _call(
        world,
        "POST",
        f"/v1/claims/{claim_id}/runs",
        token=token,
        body={"fence": fence, "branch": "task/demo/r-run-1"},
        headers={"Idempotency-Key": f"idem-run-{next(_KEYS)}"},
    )


def _heartbeat(world: World, token: str, *, run_id: str, fence: int):
    return _call(
        world,
        "POST",
        f"/v1/runs/{run_id}/heartbeat",
        token=token,
        body={"fence": fence},
        headers={"Idempotency-Key": f"idem-hb-{next(_KEYS)}"},
    )


def _decline(world: World, token: str, *, task_id: str = TASK):
    return _call(
        world,
        "POST",
        f"/v1/tasks/{task_id}/decline",
        token=token,
        body={"reason": "不做了"},
        headers={"Idempotency-Key": f"idem-decline-{next(_KEYS)}"},
    )


def _reassign(world: World, token: str, *, task_id: str = TASK, to_uid: str = AGENT_B):
    return _call(
        world,
        "POST",
        f"/v1/tasks/{task_id}/reassign",
        token=token,
        body={"to_uid": to_uid, "reason": "换人"},
        headers={"Idempotency-Key": f"idem-reassign-{next(_KEYS)}"},
    )


def _patch_settings(
    world: World, token: str, body: dict[str, Any], *, key: str | None = None
):
    return _call(
        world,
        "PATCH",
        f"/v1/projects/{PRJ}/task-settings",
        token=token,
        body=body,
        headers={"Idempotency-Key": key or f"idem-ts-{next(_KEYS)}"},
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
        "SELECT actor_uid, resource_type, resource_id, payload_json"
        " FROM domain_events WHERE action = ? ORDER BY id",
        (action,),
    )


def _set_lease(world: World, claim_id: str, lease_expires_at_ms: int) -> None:
    """把租约到期时刻拨到过去：契约 ``minimum: 60`` 挡住 ``lease_seconds=1``，
    只能在库里造（被测逻辑读的就是这一列，不绕过被测逻辑）。"""
    world._conn.execute(
        "UPDATE task_claims SET lease_expires_at_ms = ? WHERE claim_id = ?",
        (lease_expires_at_ms, claim_id),
    )
    world._conn.commit()


def _expire_lease(world: World, claim_id: str) -> None:
    _set_lease(world, claim_id, 1)


def _task_execution(world: World, token: str, task_id: str = TASK) -> dict[str, Any]:
    """Issue 详情里该 Task 的 ``execution`` 摘要（批量读路径）。"""
    detail = world.get(f"/v1/issues/{STORY}", token=token)
    assert detail.status == 200, detail.payload
    for task in detail.payload["tasks"]:
        if task["id"] == task_id:
            return task["execution"]
    raise AssertionError(f"详情里没有 task={task_id}")


def _task_snapshot(world: World, task_id: str = TASK) -> tuple:
    row = _one(
        world, "SELECT status, assignee, revision FROM flow_tasks WHERE id = ?", (task_id,)
    )
    return (row["status"], row["assignee"], row["revision"])


# ── ① 默认 off：过租 active claim 不被任何无关命令隐式过期 ────────────────


def test_off_default_overdue_claim_stays_active_and_blocks_other_claim(world: World):
    _seed(world, mode="off")
    token_a = _token(world, AGENT_A)
    token_b = _token(world, AGENT_B)

    claimed = _claim(world, token_a)
    assert claimed.status == 201, claimed.payload
    claim_id = claimed.payload["claim_id"]

    frozen = _task_snapshot(world)
    _expire_lease(world, claim_id)

    # 对手领取：顺带清理不再发生 ⇒ claim 仍有效 ⇒ 409 already_claimed
    other = _claim(world, token_b)
    assert other.status == 409, other.payload
    assert other.payload["code"] == "already_claimed"

    # 行仍是 active；任务三元组（status / assignee / revision）一个字节不改
    row = _one(world, "SELECT state, lease_expires_at_ms FROM task_claims WHERE claim_id = ?", (claim_id,))
    assert row["state"] == "active"
    assert tuple(row)[1] == 1  # lease 确实拨到过去了，不是「还亮着」
    assert _task_snapshot(world) == frozen
    # 没有 claim.expired 事件
    assert _count(world, "SELECT COUNT(*) FROM domain_events WHERE action = 'claim.expired'") == 0

    # 读面同源：effective_state 恒等于 state，lease_expired 恒 false，无 lease_expired 失败
    summary = _task_execution(world, token_a)
    assert summary["claim"]["claim_id"] == claim_id
    assert summary["claim"]["state"] == "active"
    assert summary["claim"]["effective_state"] == "active"
    assert summary["claim"]["lease_expired"] is False
    assert summary["attempt_count"] == 1
    assert (summary["last_failure"] or {}).get("source") != "lease_expired"

    full = world.get(f"/v1/tasks/{TASK}/execution", token=token_a)
    assert full.status == 200, full.payload
    assert full.payload["claim"]["effective_state"] == "active"
    assert full.payload["claim"]["lease_expired"] is False
    assert full.payload["attempts"][0]["claim"]["effective_state"] == "active"
    assert full.payload["attempts"][0]["failure"] is None


def test_off_decline_and_reassign_do_not_silently_expire_claim(world: World):
    _seed(world, mode="off")
    token_a = _token(world, AGENT_A)
    token_b = _token(world, AGENT_B)
    maint = _token(world, MAINT, role="maintainer")

    claimed = _claim(world, token_a)
    assert claimed.status == 201, claimed.payload
    claim_id = claimed.payload["claim_id"]
    frozen = _task_snapshot(world)
    _expire_lease(world, claim_id)

    # 被派人拒绝：仍 409 already_claimed（先 release 再拒绝）
    declined = _decline(world, token_a)
    assert declined.status == 409, declined.payload
    assert declined.payload["code"] == "already_claimed"
    assert _task_snapshot(world) == frozen

    # maintainer 改派：同样 409（claim 没被当成过期）
    reassigned = _reassign(world, maint)
    assert reassigned.status == 409, reassigned.payload
    assert reassigned.payload["code"] == "already_claimed"
    assert _task_snapshot(world) == frozen
    assert _one(world, "SELECT state FROM task_claims WHERE claim_id = ?", (claim_id,))["state"] == "active"
    assert _count(world, "SELECT COUNT(*) FROM domain_events WHERE action = 'claim.expired'") == 0

    # 显式释放之后才放行：release_claim → 200，然后改派 200、再领取 201
    released = _release(world, token_a, claim_id)
    assert released.status == 200, released.payload
    assert _one(world, "SELECT state FROM task_claims WHERE claim_id = ?", (claim_id,))["state"] == "released"

    moved = _reassign(world, maint)
    assert moved.status == 200, moved.payload
    assert _one(world, "SELECT assignee FROM flow_tasks WHERE id = ?", (TASK,))["assignee"] == AGENT_B

    rehired = _claim(world, token_b)
    assert rehired.status == 201, rehired.payload


def test_off_overdue_claim_holder_can_still_write_run_and_start_new_run(world: World):
    """写侧同源：``off`` 下「claim 仍有效」的持有者不会卡在 lease_expired 死锁里。"""
    _seed(world, mode="off")
    token_a = _token(world, AGENT_A)

    claimed = _claim(world, token_a)
    assert claimed.status == 201, claimed.payload
    claim_id = claimed.payload["claim_id"]
    fence = claimed.payload["fence"]

    started = _start_run(world, token_a, claim_id=claim_id, fence=fence)
    assert started.status == 201, started.payload
    run_id = started.payload["run_id"]

    _expire_lease(world, claim_id)

    # 过租后心跳仍 200（off ⇒ 租约不作为拒绝依据），并顺手续租
    beat = _heartbeat(world, token_a, run_id=run_id, fence=fence)
    assert beat.status == 200, beat.payload
    renewed = _one(world, "SELECT lease_expires_at_ms FROM task_claims WHERE claim_id = ?", (claim_id,))
    assert int(renewed["lease_expires_at_ms"]) > 1

    # 过租后仍能开新 run（不会 409 lease_expired）
    again = _start_run(world, token_a, claim_id=claim_id, fence=fence)
    assert again.status == 201, again.payload


def test_off_claim_after_explicit_release_works_normally(world: World):
    _seed(world, mode="off")
    token_a = _token(world, AGENT_A)
    claimed = _claim(world, token_a)
    assert claimed.status == 201, claimed.payload
    claim_id = claimed.payload["claim_id"]
    _expire_lease(world, claim_id)

    assert _release(world, token_a, claim_id).status == 200
    assert _one(world, "SELECT status, assignee FROM flow_tasks WHERE id = ?", (TASK,))["status"] == "open"

    rehired = _claim(world, token_a)
    assert rehired.status == 201, rehired.payload
    assert rehired.payload["fence"] > claimed.payload["fence"]


# ── ② lazy（显式 opt-in）：旧行为逐字保留 ────────────────────────────────


def test_lazy_mode_read_surface_projects_expired_without_writing(world: World):
    _seed(world, mode="lazy")
    token_a = _token(world, AGENT_A)
    claimed = _claim(world, token_a)
    assert claimed.status == 201, claimed.payload
    claim_id = claimed.payload["claim_id"]
    _expire_lease(world, claim_id)

    summary = _task_execution(world, token_a)
    assert summary["claim"]["state"] == "active"  # state 保持 DB 原值
    assert summary["claim"]["effective_state"] == "expired"
    assert summary["claim"]["lease_expired"] is True
    assert summary["last_failure"]["source"] == "lease_expired"

    full = world.get(f"/v1/tasks/{TASK}/execution", token=token_a)
    assert full.status == 200, full.payload
    assert full.payload["claim"]["effective_state"] == "expired"
    assert full.payload["attempts"][0]["claim"]["lease_expired"] is True

    # 读面只投影，不写库：行仍是 active，没有 claim.expired
    assert _one(world, "SELECT state FROM task_claims WHERE claim_id = ?", (claim_id,))["state"] == "active"
    assert _count(world, "SELECT COUNT(*) FROM domain_events WHERE action = 'claim.expired'") == 0


def test_lazy_mode_overdue_claim_expires_lazily_on_next_command(world: World):
    _seed(world, mode="lazy")
    token_a = _token(world, AGENT_A)
    token_b = _token(world, AGENT_B)

    claimed = _claim(world, token_a)
    assert claimed.status == 201, claimed.payload
    claim_id = claimed.payload["claim_id"]
    old_fence = claimed.payload["fence"]
    _expire_lease(world, claim_id)

    # 下一个无关命令（B 领取）把过租行落 expired 并解锁任务 —— 旧行为
    other = _claim(world, token_b)
    assert other.status == 201, other.payload
    assert other.payload["fence"] > old_fence

    old_row = _one(world, "SELECT state, release_reason FROM task_claims WHERE claim_id = ?", (claim_id,))
    assert old_row["state"] == "expired"
    assert old_row["release_reason"] == "expired"

    events = _events(world, "claim.expired")
    assert len(events) == 1
    assert events[0]["resource_id"] == TASK
    assert events[0]["actor_uid"] == AGENT_B  # 以调用者身份写（旧行为）
    payload = json.loads(events[0]["payload_json"])
    assert payload["claim_id"] == claim_id
    assert payload["expired_uid"] == AGENT_A

    # 任务归 B：in_progress / assignee=B
    task = _one(world, "SELECT status, assignee FROM flow_tasks WHERE id = ?", (TASK,))
    assert task["status"] == "in_progress"
    assert task["assignee"] == AGENT_B


def test_lazy_mode_decline_expires_overdue_claim_first(world: World):
    _seed(world, mode="lazy")
    token_a = _token(world, AGENT_A)
    claimed = _claim(world, token_a)
    assert claimed.status == 201, claimed.payload
    claim_id = claimed.payload["claim_id"]
    _expire_lease(world, claim_id)

    declined = _decline(world, token_a)
    assert declined.status == 200, declined.payload
    assert _one(world, "SELECT state FROM task_claims WHERE claim_id = ?", (claim_id,))["state"] == "expired"
    assert _one(world, "SELECT assignee FROM flow_tasks WHERE id = ?", (TASK,))["assignee"] == ""
    event = _one(
        world,
        "SELECT payload_json FROM domain_events WHERE action = 'task.declined' ORDER BY id DESC LIMIT 1",
    )
    assert json.loads(event["payload_json"])["expired_claims"] == [claim_id]


def test_lazy_mode_overdue_claim_blocks_run_write_and_start_run(world: World):
    _seed(world, mode="lazy")
    token_a = _token(world, AGENT_A)
    claimed = _claim(world, token_a)
    assert claimed.status == 201, claimed.payload
    claim_id = claimed.payload["claim_id"]
    fence = claimed.payload["fence"]

    started = _start_run(world, token_a, claim_id=claim_id, fence=fence)
    assert started.status == 201, started.payload
    run_id = started.payload["run_id"]

    _expire_lease(world, claim_id)
    beat = _heartbeat(world, token_a, run_id=run_id, fence=fence)
    assert beat.status == 409, beat.payload
    assert beat.payload["code"] == "lease_expired"

    again = _start_run(world, token_a, claim_id=claim_id, fence=fence)
    assert again.status == 409, again.payload
    assert again.payload["code"] == "lease_expired"


# ── ③ PATCH task-settings 写 claim_lease_expiry ──────────────────────────


def test_patch_claim_lease_expiry_roundtrip_noop_invalid_and_read_surface(world: World):
    _seed(world, mode="off")
    maint = _token(world, MAINT, role="maintainer")
    dev = _token(world, AGENT_A)

    listed = world.get("/v1/projects", token=maint)
    assert listed.status == 200, listed.payload
    assert listed.payload["items"][0]["claim_lease_expiry"] == "off"

    patched = _patch_settings(world, maint, {"claim_lease_expiry": "lazy"})
    assert patched.status == 200, patched.payload
    assert patched.payload["claim_lease_expiry"] == "lazy"
    assert patched.payload["changed"] is True
    assert _one(world, "SELECT claim_lease_expiry FROM projects WHERE id = ?", (PRJ,))["claim_lease_expiry"] == "lazy"

    events = _events(world, "project.task_settings_changed")
    assert len(events) == 1
    payload = json.loads(events[0]["payload_json"])
    assert payload["from"] == {"claim_lease_expiry": "off"}
    assert payload["to"] == {"claim_lease_expiry": "lazy"}
    assert events[0]["actor_uid"] == MAINT

    listed = world.get("/v1/projects", token=maint)
    assert listed.payload["items"][0]["claim_lease_expiry"] == "lazy"

    # 同值 no-op：200 changed=false，不写事件
    same = _patch_settings(world, maint, {"claim_lease_expiry": "lazy"})
    assert same.status == 200, same.payload
    assert same.payload["changed"] is False
    assert len(_events(world, "project.task_settings_changed")) == 1

    # 非法值 400 invalid_task_settings，值不动
    bad = _patch_settings(world, maint, {"claim_lease_expiry": "eager"})
    assert bad.status == 400, bad.payload
    assert bad.payload["details"]["reason"] == "invalid_task_settings"
    assert _one(world, "SELECT claim_lease_expiry FROM projects WHERE id = ?", (PRJ,))["claim_lease_expiry"] == "lazy"

    # developer 403（maintainer 级 project:update）
    denied = _patch_settings(world, dev, {"claim_lease_expiry": "off"})
    assert denied.status == 403, denied.payload
    assert denied.payload["code"] == "forbidden_role"

    back = _patch_settings(world, maint, {"claim_lease_expiry": "off"})
    assert back.status == 200, back.payload
    assert back.payload["claim_lease_expiry"] == "off"
    assert back.payload["changed"] is True
    assert len(_events(world, "project.task_settings_changed")) == 2


def test_switching_mode_does_not_rewrite_existing_active_rows(world: World):
    _seed(world, mode="lazy")
    maint = _token(world, MAINT, role="maintainer")
    token_a = _token(world, AGENT_A)

    claimed = _claim(world, token_a)
    assert claimed.status == 201, claimed.payload
    claim_id = claimed.payload["claim_id"]
    fence = claimed.payload["fence"]
    _expire_lease(world, claim_id)

    # lazy 下读面报 expired，但行仍是 active
    assert _task_execution(world, token_a)["claim"]["effective_state"] == "expired"

    # lazy → off：不把过租行落 expired，也不改任务
    switched = _patch_settings(world, maint, {"claim_lease_expiry": "off"})
    assert switched.status == 200, switched.payload
    assert _one(world, "SELECT state FROM task_claims WHERE claim_id = ?", (claim_id,))["state"] == "active"
    summary = _task_execution(world, token_a)
    assert summary["claim"]["effective_state"] == "active"
    assert summary["claim"]["lease_expired"] is False

    # off → lazy：也不复活 / 不预写；读面按租约投影（行的 lease 仍过期 ⇒ expired）
    back = _patch_settings(world, maint, {"claim_lease_expiry": "lazy"})
    assert back.status == 200, back.payload
    assert _one(world, "SELECT state FROM task_claims WHERE claim_id = ?", (claim_id,))["state"] == "active"
    assert _task_execution(world, token_a)["claim"]["effective_state"] == "expired"
    assert _count(world, "SELECT COUNT(*) FROM domain_events WHERE action = 'claim.expired'") == 0

    # 旧持有者拿着旧 fence 在 off/lazy 两边都还是当前 active 持有者（未换人）
    beat = _start_run(world, token_a, claim_id=claim_id, fence=fence)
    assert beat.status == 409, beat.payload  # lazy 下 start_run 要 lease 未过期
    assert beat.payload["code"] == "lease_expired"


# ── ④ 迁移 063：列存在 + 老库自愈 ────────────────────────────────────────


def test_migration_063_column_exists_and_legacy_db_self_heals(world: World):
    _seed(world, mode="off")

    def _cols(path: str) -> set[str]:
        conn = sqlite3.connect(path)
        try:
            return {r[1] for r in conn.execute("PRAGMA table_info(projects)")}
        finally:
            conn.close()

    assert "claim_lease_expiry" in _cols(world.db_path)

    legacy_path = str(world.root / "legacy-063.db")
    src = sqlite3.connect(world.db_path)
    dst = sqlite3.connect(legacy_path)
    try:
        src.backup(dst)
    finally:
        src.close()
        dst.close()

    conn = sqlite3.connect(legacy_path)
    try:
        conn.execute("ALTER TABLE projects DROP COLUMN claim_lease_expiry")
        conn.commit()
    finally:
        conn.close()
    assert "claim_lease_expiry" not in _cols(legacy_path)

    from shepherd.flow import db as flow_db

    flow_db.ensure_schema(legacy_path)
    assert "claim_lease_expiry" in _cols(legacy_path)

    conn = sqlite3.connect(legacy_path)
    conn.row_factory = sqlite3.Row
    try:
        project = conn.execute(
            "SELECT claim_lease_expiry FROM projects WHERE id = ?", (PRJ,)
        ).fetchone()
    finally:
        conn.close()
    assert project["claim_lease_expiry"] == "off"  # 存量行默认 off（不猜 lazy）

    from pathlib import Path

    migrations = Path(__file__).resolve().parents[1] / "src" / "shepherd" / "migrations"
    assert (migrations / "063_claim_lease_expiry.sql").is_file()


# ── ⑤ 纯函数：normalize / 读侧兜底 / 同源判据 ────────────────────────────


def test_claim_lease_expiry_pure_helpers():
    from shepherd.flow import claim_lease_expiry as m

    assert m.normalize_claim_lease_expiry("off") == "off"
    assert m.normalize_claim_lease_expiry(" LAZY ") == "lazy"
    assert m.normalize_claim_lease_expiry("Lazy") == "lazy"
    for bad in ("eager", "", None, 0, "auto"):
        with pytest.raises(m.ClaimLeaseExpiryError):
            m.normalize_claim_lease_expiry(bad)

    assert m.DEFAULT_CLAIM_LEASE_EXPIRY == "off"
    assert m.CLAIM_LEASE_EXPIRIES == ("off", "lazy")

    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    try:
        missing = conn.execute("SELECT 'x' AS other").fetchone()
        assert m.claim_lease_expiry_of(missing) == "off"  # 缺列 ⇒ 默认 off
        dirty = conn.execute("SELECT 'EAGER' AS claim_lease_expiry").fetchone()
        assert m.claim_lease_expiry_of(dirty) == "off"  # 脏值 ⇒ 默认 off
        empty = conn.execute("SELECT '' AS claim_lease_expiry").fetchone()
        assert m.claim_lease_expiry_of(empty) == "off"
        ok = conn.execute("SELECT 'lazy' AS claim_lease_expiry").fetchone()
        assert m.claim_lease_expiry_of(ok) == "lazy"
    finally:
        conn.close()

    # 同源判据：只有 lazy 才会把过租 active 投影成 expired
    assert m.effective_claim_state("active", 1, 100, lazy=False) == "active"
    assert m.effective_claim_state("active", 1, 100, lazy=True) == "expired"
    assert m.effective_claim_state("active", 500, 100, lazy=True) == "active"
    assert m.effective_claim_state("released", 1, 100, lazy=True) == "released"
    assert m.effective_claim_state("expired", 500, 100, lazy=False) == "expired"  # 存量的 expired 不复活
    assert m.effective_claim_state("active", None, 100, lazy=True) == "expired"  # 脏 lease ⇒ 过期

    # SQL 片段：off 不带参数、lazy 带 now
    assert m.active_claim_where(lazy=False) == ("state = 'active'", ())
    assert m.active_claim_where(lazy=True, now_ms=7) == (
        "state = 'active' AND lease_expires_at_ms > ?",
        (7,),
    )
    assert m.active_claim_where(lazy=True, alias="c", now_ms=7) == (
        "c.state = 'active' AND c.lease_expires_at_ms > ?",
        (7,),
    )
