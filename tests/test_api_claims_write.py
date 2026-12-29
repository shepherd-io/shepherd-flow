"""写侧批次 B · claims 三个操作的 HTTP 契约测试。

真源：``docs/contracts/api-v1.yaml`` 的三个小节（领取 / 释放 / 开跑）。
本文件只证明**契约面**（状态码、信封、响应形状、库里的落点），业务判定细节
（fence 单调、租约过期、并发 20 轮）在 ``tests/test_flow_commands.py`` 的命令层测。

四条硬判据（本批验收要求，逐条落地）：

1. **并发** —— 两路同时 claim 同一任务 ⇒ 一方 201、一方 409 ``already_claimed``，
   库里只有一条 active 领取；
2. **幂等** —— 同一 ``Idempotency-Key`` 重放 ⇒ 201 + 同一 ``claim_id``，
   ``task_claims`` 只多一行；
3. **stale fence** —— 旧 fence 开 run ⇒ 409 ``stale_fence``，``runs`` 零新增；
4. **写前写后行数** —— ``runs`` 之外（含那条必需的 ``run.started`` 事件）行数不变。

机器约束（卡片评论）：定向测试，不起 gateway、不跑全量。
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from typing import Any

import pytest
from _api_world import World

PRJ = "prj-1"
STORY = "story-1"
PHASE = "phase-1"
TASK = "task-1"


@pytest.fixture()
def world(tmp_path, monkeypatch):
    """真 schema + 真凭据 + 真 app（``World`` 自带，不手抄 DDL）。"""
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(tmp_path / "absent-identity.db"))
    w = World(tmp_path)
    try:
        yield w
    finally:
        w.close()


# ── 造数 ──────────────────────────────────────────────────────────────────


def _project(world: World) -> None:
    """一个项目 + 一个 Story + 一个 Phase + 一条任务（任务无人领取）。"""
    world.add_project(PRJ)
    world.add_story(STORY, PRJ)
    world.add_phase(PHASE, STORY)
    world.add_task(TASK, phase_id=PHASE, story_id=STORY)


def _token(world: World, uid: str = "uid-a", *, role: str = "developer", label: str = "box-a") -> str:
    token = world.mint(uid, label=label)
    world.add_member(uid, role, project_id=PRJ)
    return token


# ── 请求 / 读库（都走公开入口，不碰 app 内部）────────────────────────────


def _call(
    world: World,
    method: str,
    target: str,
    *,
    token: str | None = None,
    body: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    content_type: str | None = "application/json",
    raw_body: bytes | None = None,
):
    """绕开 socket 直接打 app（``World.request`` 不带 body）。"""
    merged = dict(headers or {})
    if token is not None:
        merged["Authorization"] = f"Bearer {token}"
    if raw_body is not None:
        payload = raw_body
    elif body is None:
        payload = b""
    else:
        payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
    if payload and content_type:
        merged["Content-Type"] = content_type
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


def _claim(world: World, token: str, *, lease: int = 120, **kwargs) -> Any:
    return _call(
        world,
        "POST",
        f"/v1/tasks/{TASK}/claims",
        token=token,
        body={"lease_seconds": lease},
        **kwargs,
    )


# ── ① 领取：201 + 契约形状 + 库里的落点 ───────────────────────────────────


def test_claim_returns_201_with_contract_shape(world: World):
    _project(world)
    token = _token(world)
    response = _call(
        world,
        "POST",
        f"/v1/tasks/{TASK}/claims",
        token=token,
        body={"lease_seconds": 120, "device_label": "laptop-1"},
    )

    assert response.status == 201, response.payload
    body = response.payload
    # 契约 Claim schema 的字段，多一个少一个都不行
    # 052 · 0.4.0（#246/#283）：claim 响应多一个 task_key（未发号 / 存量行为空串）
    assert set(body) == {
        "claim_id",
        "task_id",
        "task_key",
        "fence",
        "lease_expires_at_ms",
        "state",
        # 0.5.1 · #378：owner 代领时的责任 owner 快照（agent 模式为空串）
        "on_behalf_uid",
    }
    assert body["task_id"] == TASK
    assert body["state"] == "active"
    assert body["fence"] == 1
    assert response.headers["Content-Type"].startswith("application/json")

    claim = _one(world, "SELECT * FROM task_claims WHERE claim_id = ?", (body["claim_id"],))
    assert claim["task_id"] == TASK
    assert claim["uid"] == "uid-a"
    assert claim["agent_id"] == "laptop-1"  # device_label 记的是机器
    assert claim["fence"] == 1
    assert claim["state"] == "active"
    assert claim["lease_expires_at_ms"] == body["lease_expires_at_ms"]
    # 租约 = 服务端 now + 120s（容许 5s 抖动；客户端时间不参与）
    assert abs(body["lease_expires_at_ms"] - int(time.time() * 1000) - 120_000) < 5_000

    task = _one(world, "SELECT status, assignee, revision FROM flow_tasks WHERE id = ?", (TASK,))
    assert task["status"] == "in_progress"
    assert task["assignee"] == "uid-a"
    assert task["revision"] == 1  # 领取是任务 revision 的唯一推进入口

    event = _one(world, "SELECT * FROM domain_events WHERE action = 'task.claimed'")
    assert event["resource_id"] == TASK
    assert event["fence"] == 1
    assert len(event["request_id"]) == 32  # 客户端没给 X-Request-Id ⇒ 服务端生成


def test_claim_is_visible_through_the_read_api(world: World):
    """领完再读：读侧看到的一模一样（写侧不是另一套状态机）。"""
    _project(world)
    token = _token(world)
    assert _claim(world, token).status == 201

    detail = world.get(f"/v1/stories/{STORY}", token=token)
    assert detail.status == 200, detail.payload
    assert [t["status"] for t in detail.payload["tasks"]] == ["in_progress"]
    assert detail.payload["tasks"][0]["revision"] == 1


# ── ② 领取：入参校验（400）＋ If-Match（409）────────────────────────────


@pytest.mark.parametrize(
    ("body", "reason"),
    [
        ({}, "lease_seconds_required"),
        ({"lease_seconds": 59}, "lease_seconds_out_of_range"),
        ({"lease_seconds": 3601}, "lease_seconds_out_of_range"),
        ({"lease_seconds": 0}, "lease_seconds_out_of_range"),
        ({"lease_seconds": -1}, "lease_seconds_out_of_range"),
        ({"lease_seconds": "300"}, "lease_seconds_not_integer"),
        ({"lease_seconds": 300.5}, "lease_seconds_not_integer"),
        ({"lease_seconds": True}, "lease_seconds_not_integer"),
        ({"lease_seconds": 300, "device_label": 7}, "device_label_not_string"),
    ],
)
def test_claim_rejects_bad_body_without_touching_the_db(
    world: World, body: dict[str, Any], reason: str
):
    _project(world)
    token = _token(world)
    response = _call(world, "POST", f"/v1/tasks/{TASK}/claims", token=token, body=body)

    assert response.status == 400, response.payload
    assert response.payload["code"] == "invalid_argument"
    assert response.payload["details"]["reason"] == reason
    assert _count(world, "SELECT COUNT(*) FROM task_claims") == 0
    assert _one(world, "SELECT status FROM flow_tasks WHERE id = ?", (TASK,))["status"] == "open"


def test_claim_if_match_checks_revision(world: World):
    _project(world)
    token = _token(world)

    conflict = _claim(world, token, headers={"If-Match": '"rev=7"'})
    assert conflict.status == 409, conflict.payload
    assert conflict.payload["code"] == "version_conflict"
    assert _count(world, "SELECT COUNT(*) FROM task_claims") == 0

    ok = _claim(world, token, headers={"If-Match": '"rev=0"'})
    assert ok.status == 201, ok.payload


def test_absent_if_match_does_not_check_the_version(world: World):
    """不传 If-Match ⇒ 不校验版本（不能默认当 rev=0，否则老客户端全 409）。"""
    _project(world)
    token = _token(world)
    world._conn.execute("UPDATE flow_tasks SET revision = 41 WHERE id = ?", (TASK,))
    world._conn.commit()

    response = _claim(world, token)
    assert response.status == 201, response.payload


# ── ③ 领取：并发 + 幂等 ───────────────────────────────────────────────────


def test_second_claim_is_409_already_claimed(world: World):
    _project(world)
    token_a = _token(world, "uid-a")
    other = _token(world, "uid-b")

    first = _claim(world, token_a)
    assert first.status == 201, first.payload
    second = _claim(world, other)

    assert second.status == 409, second.payload
    assert second.payload["code"] == "already_claimed"
    assert second.payload["details"]["claim_id"] == first.payload["claim_id"]
    assert _count(world, "SELECT COUNT(*) FROM task_claims WHERE task_id = ?", (TASK,)) == 1
    assert (
        _count(
            world,
            "SELECT COUNT(*) FROM task_claims WHERE task_id = ? AND state = 'active'",
            (TASK,),
        )
        == 1
    )


def test_concurrent_claims_only_one_wins(world: World):
    """两路同时 claim ⇒ 恰好一方 201、另一方 409 already_claimed。"""
    _project(world)
    tokens = (_token(world, "uid-a"), _token(world, "uid-b"))
    barrier = threading.Barrier(len(tokens))
    results: list[Any] = []
    lock = threading.Lock()

    def worker(token: str) -> None:
        try:
            barrier.wait(timeout=30)
            response = _claim(world, token)
        except BaseException as exc:  # noqa: BLE001 - 线程里的异常要让主线程看见
            response = exc
        with lock:
            results.append(response)

    threads = [threading.Thread(target=worker, args=(token,)) for token in tokens]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)

    assert all(not isinstance(item, BaseException) for item in results), results
    statuses = sorted(response.status for response in results)
    assert statuses == [201, 409], [response.payload for response in results]
    loser = next(response for response in results if response.status == 409)
    assert loser.payload["code"] == "already_claimed"

    assert (
        _count(
            world,
            "SELECT COUNT(*) FROM task_claims WHERE task_id = ? AND state = 'active'",
            (TASK,),
        )
        == 1
    )
    assert _count(world, "SELECT COUNT(*) FROM task_claims WHERE task_id = ?", (TASK,)) == 1


def test_idempotent_claim_replay_returns_same_claim_id(world: World):
    """同一 Idempotency-Key 重放 ⇒ 201 + 同一 claim_id，只多一行。"""
    _project(world)
    token = _token(world)
    headers = {"Idempotency-Key": "idem-claim-0001"}

    first = _claim(world, token, headers=headers)
    assert first.status == 201, first.payload
    assert _count(world, "SELECT COUNT(*) FROM task_claims") == 1

    for _ in range(3):
        replay = _claim(world, token, headers=headers)
        assert replay.status == 201, replay.payload
        assert replay.payload["claim_id"] == first.payload["claim_id"]
        assert replay.payload["fence"] == first.payload["fence"]

    assert _count(world, "SELECT COUNT(*) FROM task_claims") == 1
    assert _count(world, "SELECT COUNT(*) FROM idempotency_keys") == 1
    assert _count(world, "SELECT COUNT(*) FROM domain_events WHERE action = 'task.claimed'") == 1


def test_idempotency_key_with_other_body_is_mismatch(world: World):
    _project(world)
    token = _token(world)
    headers = {"Idempotency-Key": "idem-claim-shared"}
    assert _claim(world, token, headers=headers).status == 201

    mismatch = _claim(world, token, lease=300, headers=headers)
    assert mismatch.status == 409, mismatch.payload
    assert mismatch.payload["code"] == "idempotency_mismatch"


# ── ④ 释放：200 / 400 / 403 / 409 ────────────────────────────────────────


def test_release_claim_returns_200_and_reopens_the_task(world: World):
    _project(world)
    token_a = _token(world, "uid-a")
    claim = _claim(world, token_a)
    assert claim.status == 201, claim.payload

    released = _call(
        world,
        "DELETE",
        f"/v1/claims/{claim.payload['claim_id']}",
        token=token_a,
        body={"reason": "released", "note": "换机器"},
    )

    assert released.status == 200, released.payload
    assert released.payload["state"] == "released"
    claim_row = _one(
        world,
        "SELECT state, release_reason, released_at_ms FROM task_claims WHERE claim_id = ?",
        (claim.payload["claim_id"],),
    )
    assert claim_row["state"] == "released"
    assert claim_row["release_reason"] == "换机器"
    assert claim_row["released_at_ms"] is not None
    task = _one(world, "SELECT status, assignee FROM flow_tasks WHERE id = ?", (TASK,))
    assert task["status"] == "open"
    assert task["assignee"] == ""
    assert _count(world, "SELECT COUNT(*) FROM domain_events WHERE action = 'claim.released'") == 1

    # 释放之后别人能接手，fence 继续单调（永不复用）
    other = _token(world, "uid-b")
    again = _claim(world, other)
    assert again.status == 201, again.payload
    assert again.payload["fence"] == 2


@pytest.mark.parametrize(
    ("reason", "stored_state"),
    [
        ("released", "released"),
        ("expired", "expired"),
        ("revoked", "revoked"),
        # 023 的 task_claims.state CHECK 没有 reassigned ⇒ 库里落 revoked，
        # 真实理由留在事件 payload 与响应体的 reason 上。
        ("reassigned", "revoked"),
    ],
)
def test_release_accepts_every_reason_in_the_enum(
    world: World, reason: str, stored_state: str
):
    """契约 ``Release.reason`` 的四个值都必须成功，且不撞 ``state`` 的 CHECK。"""
    _project(world)
    dev = _token(world, "uid-a")
    admin = world.mint("uid-owner", label="box-owner")
    world.add_member("uid-owner", "owner", project_id=PRJ)
    claim = _claim(world, dev)
    assert claim.status == 201, claim.payload

    response = _call(
        world,
        "DELETE",
        f"/v1/claims/{claim.payload['claim_id']}",
        token=dev if reason in ("released", "expired") else admin,
        body={"reason": reason, "note": f"probe-{reason}"},
    )
    assert response.status == 200, response.payload
    assert response.payload["reason"] == reason
    assert response.payload["state"] == stored_state
    row = _one(
        world,
        "SELECT state, release_reason, released_at_ms FROM task_claims WHERE claim_id = ?",
        (claim.payload["claim_id"],),
    )
    assert row["state"] == stored_state
    assert row["release_reason"] == f"probe-{reason}"
    assert row["released_at_ms"] is not None
    event = _one(world, "SELECT payload_json FROM domain_events WHERE action = 'claim.released'")
    assert f'"reason": "{reason}"' in event["payload_json"]


@pytest.mark.parametrize("reason", ["done", "RELEASED", "released "])
def test_release_rejects_reason_outside_the_enum(world: World, reason: str):
    _project(world)
    token = _token(world)
    claim = _claim(world, token)
    assert claim.status == 201, claim.payload

    response = _call(
        world,
        "DELETE",
        f"/v1/claims/{claim.payload['claim_id']}",
        token=token,
        body={"reason": reason},
    )
    assert response.status == 400, response.payload
    assert response.payload["code"] == "invalid_argument"
    assert (
        _one(
            world,
            "SELECT state FROM task_claims WHERE claim_id = ?",
            (claim.payload["claim_id"],),
        )["state"]
        == "active"
    )


def test_release_requires_a_reason(world: World):
    _project(world)
    token = _token(world)
    claim = _claim(world, token)
    response = _call(
        world, "DELETE", f"/v1/claims/{claim.payload['claim_id']}", token=token, body={}
    )
    assert response.status == 400, response.payload
    assert response.payload["details"]["reason"] == "reason_required"


def test_release_with_stale_fence_is_409(world: World):
    """不是本次领取的 fence ⇒ 409 stale_fence（契约认 fence，不认「谁想放」）。"""
    _project(world)
    token = _token(world)
    claim = _claim(world, token)
    response = _call(
        world,
        "DELETE",
        f"/v1/claims/{claim.payload['claim_id']}",
        token=token,
        body={"reason": "released", "fence": 9},
    )

    assert response.status == 409, response.payload
    assert response.payload["code"] == "stale_fence"
    assert (
        _one(
            world,
            "SELECT state FROM task_claims WHERE claim_id = ?",
            (claim.payload["claim_id"],),
        )["state"]
        == "active"
    )


def test_release_by_another_subject_is_denied(world: World):
    _project(world)
    token_a = _token(world, "uid-a")
    other = _token(world, "uid-b")
    claim = _claim(world, token_a)

    denied = _call(
        world,
        "DELETE",
        f"/v1/claims/{claim.payload['claim_id']}",
        token=other,
        body={"reason": "released"},
    )
    assert denied.status == 403, denied.payload
    assert denied.payload["code"] == "not_task_responsible"
    assert (
        _one(
            world,
            "SELECT state FROM task_claims WHERE claim_id = ?",
            (claim.payload["claim_id"],),
        )["state"]
        == "active"
    )


# ── ⑤ 开跑：201 + runs 行 + 事件 + 行数不变 ──────────────────────────────


def _table_counts(world: World) -> dict[str, int]:
    """除 ``runs`` 与 ``domain_events``（事件是契约要求的那一条）之外的行数快照。"""
    tables = [
        row[0]
        for row in _query(
            world,
            "SELECT name FROM sqlite_master WHERE type = 'table'"
            " AND name NOT LIKE 'sqlite_%' AND name NOT IN ('runs', 'domain_events')",
        )
    ]
    return {name: _count(world, f"SELECT COUNT(*) FROM {name}") for name in tables}


def test_start_run_creates_a_running_row(world: World):
    _project(world)
    token = _token(world)
    claim = _claim(world, token)
    assert claim.status == 201, claim.payload
    before = _table_counts(world)

    response = _call(
        world,
        "POST",
        f"/v1/claims/{claim.payload['claim_id']}/runs",
        token=token,
        body={
            "fence": claim.payload["fence"],
            "branch": "task/task-1a2b3c4d/r-run-9f8e7d6c",
            "device_label": "laptop-1",
        },
    )

    assert response.status == 201, response.payload
    body = response.payload
    assert set(body) == {
        "run_id",
        "task_id",
        "claim_id",
        "fence",
        "branch",
        "workspace_id",
        "state",
        "started_at_ms",
        "heartbeat_at_ms",
        "stop_confirmed_at_ms",
        # 0.5.0（迁移 058 / #314 / #315）：Run 追加可选终态结果字段（旧字段不变）
        "outcome",
        "result_summary",
        "error_code",
    }
    assert body["outcome"] == "unknown"  # 刚登记 ⇒ 还没到终态
    assert body["result_summary"] == ""
    assert body["error_code"] == ""
    assert body["workspace_id"] == ""  # 没申报 ⇒ 空串（可选字段，空 = 未申报）
    assert body["state"] == "running"
    assert body["task_id"] == TASK
    assert body["claim_id"] == claim.payload["claim_id"]
    assert body["fence"] == claim.payload["fence"]
    assert body["branch"] == "task/task-1a2b3c4d/r-run-9f8e7d6c"
    assert body["stop_confirmed_at_ms"] is None

    run = _one(world, "SELECT * FROM runs WHERE run_id = ?", (body["run_id"],))
    assert run["state"] == "running"
    assert run["uid"] == "uid-a"
    assert run["device_label"] == "laptop-1"
    assert run["started_at_ms"] == body["started_at_ms"]
    assert run["heartbeat_at_ms"] == body["heartbeat_at_ms"]  # 开跑即打一次心跳
    assert run["stop_requested_at_ms"] is None
    assert run["ended_at_ms"] is None
    assert abs(body["started_at_ms"] - int(time.time() * 1000)) < 5_000

    event = _one(world, "SELECT * FROM domain_events WHERE action = 'run.started'")
    assert event["resource_type"] == "run"
    assert event["resource_id"] == body["run_id"]
    assert event["fence"] == claim.payload["fence"]

    # runs 之外零变化（run.started 事件是契约要求的那一条，单独断言）
    assert _table_counts(world) == before
    # claimed + first_owner_set + assigned（首次 claim 自动指派）+ started
    # + issue.status_projected（0.8.2 · #540：同一 claim 事务把 Issue 投影到 in_progress）
    assert _count(world, "SELECT COUNT(*) FROM domain_events") == 5
    projected = _one(world, "SELECT payload_json FROM domain_events WHERE action = 'issue.status_projected'")
    projected_payload = json.loads(projected["payload_json"])
    assert projected_payload["trigger"] == "claim"
    assert projected_payload["to_status"] == "in_progress"


def test_start_run_with_old_fence_is_409_and_writes_no_run(world: World):
    """释放 → 换人接（fence 2）→ 拿旧 fence 1 开跑 ⇒ 409 stale_fence，runs 零新增。"""
    _project(world)
    token_a = _token(world, "uid-a")
    first = _claim(world, token_a)
    assert first.status == 201, first.payload
    released = _call(
        world,
        "DELETE",
        f"/v1/claims/{first.payload['claim_id']}",
        token=token_a,
        body={"reason": "released"},
    )
    assert released.status == 200, released.payload

    other = _token(world, "uid-b")
    second = _claim(world, other)
    assert second.status == 201, second.payload
    assert second.payload["fence"] == 2

    response = _call(
        world,
        "POST",
        f"/v1/claims/{second.payload['claim_id']}/runs",
        token=other,
        body={"fence": first.payload["fence"], "branch": "task/x/r-run-old"},
    )

    assert response.status == 409, response.payload
    assert response.payload["code"] == "stale_fence"
    assert response.payload["details"]["current_fence"] == 2
    assert _count(world, "SELECT COUNT(*) FROM runs") == 0


def test_start_run_after_release_is_no_active_claim(world: World):
    _project(world)
    token = _token(world)
    claim = _claim(world, token)
    _call(
        world,
        "DELETE",
        f"/v1/claims/{claim.payload['claim_id']}",
        token=token,
        body={"reason": "released"},
    )

    response = _call(
        world,
        "POST",
        f"/v1/claims/{claim.payload['claim_id']}/runs",
        token=token,
        body={"fence": claim.payload["fence"], "branch": "task/x/r-run-1"},
    )
    assert response.status == 409, response.payload
    assert response.payload["code"] == "no_active_claim"
    assert _count(world, "SELECT COUNT(*) FROM runs") == 0


@pytest.mark.parametrize(
    ("body", "reason"),
    [
        ({"branch": "task/x/r-run-1"}, "fence_required"),
        ({"fence": 1}, "branch_required"),
        ({"fence": "1", "branch": "task/x/r-run-1"}, "fence_not_integer"),
        ({"fence": 1, "branch": "   "}, "branch_required"),
    ],
)
def test_start_run_rejects_bad_body(world: World, body: dict[str, Any], reason: str):
    _project(world)
    token = _token(world)
    claim = _claim(world, token)
    assert claim.status == 201, claim.payload

    response = _call(
        world,
        "POST",
        f"/v1/claims/{claim.payload['claim_id']}/runs",
        token=token,
        body=body,
    )
    assert response.status == 400, response.payload
    assert response.payload["details"]["reason"] == reason
    assert _count(world, "SELECT COUNT(*) FROM runs") == 0


def test_start_run_by_another_subject_is_denied(world: World):
    _project(world)
    token_a = _token(world, "uid-a")
    other = _token(world, "uid-b")
    claim = _claim(world, token_a)

    denied = _call(
        world,
        "POST",
        f"/v1/claims/{claim.payload['claim_id']}/runs",
        token=other,
        body={"fence": claim.payload["fence"], "branch": "task/x/r-run-1"},
    )
    assert denied.status == 403, denied.payload
    assert denied.payload["code"] == "not_task_responsible"
    assert _count(world, "SELECT COUNT(*) FROM runs") == 0


# ── ⑥ 传输层：鉴权先于一切、415/400 不落库 ──────────────────────────────


def test_claim_authenticates_before_body_validation(world: World):
    """没有凭据就是 401 —— 不能被 415/400 抢先（写路由不是绕过口）。"""
    _project(world)
    response = _call(world, "POST", f"/v1/tasks/{TASK}/claims", token=None, body=None)
    assert response.status == 401, response.payload
    assert response.payload["code"] == "unauthorized"

    bad_token = _call(world, "POST", f"/v1/tasks/{TASK}/claims", token="not-a-key", body=None)
    assert bad_token.status == 401, bad_token.payload
    assert _count(world, "SELECT COUNT(*) FROM task_claims") == 0


def test_claim_rejects_non_json_and_malformed_bodies(world: World):
    _project(world)
    token = _token(world)

    wrong = _call(
        world,
        "POST",
        f"/v1/tasks/{TASK}/claims",
        token=token,
        body={"lease_seconds": 120},
        content_type="text/plain",
    )
    assert wrong.status == 415, wrong.payload
    assert wrong.payload["details"]["reason"] == "content_type"

    broken = _call(
        world,
        "POST",
        f"/v1/tasks/{TASK}/claims",
        token=token,
        raw_body=b"{not-json",
    )
    assert broken.status == 400, broken.payload
    assert broken.payload["details"]["reason"] == "malformed_json_body"

    empty = _call(world, "POST", f"/v1/tasks/{TASK}/claims", token=token, body=None)
    assert empty.status == 400, empty.payload
    assert empty.payload["details"]["reason"] == "missing_body"

    assert _count(world, "SELECT COUNT(*) FROM task_claims") == 0
