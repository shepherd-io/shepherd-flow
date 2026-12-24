"""写侧批次 C · run 生命周期四个操作的 HTTP 契约测试。

真源：``docs/contracts/api-v1.yaml`` 的四小节（heartbeat / block / stop-request /
stop-confirm）+ 设计 §7（时间以服务端为准 / 心跳丢失 ≠ 进程死亡 / 接管边界 / 过期不可补交）。

四条硬判据（本批验收要求，逐条落地）：

1. **过期即拒** —— 把租约改成 1 秒、等 2 秒，心跳 409 ``lease_expired``，
   且 ``lease_expires_at_ms`` **不被延长**（过期的心跳不许续租）；
2. **stop-request 不改状态** —— 调用前后 ``runs`` 整行只多 ``stop_requested_at_ms``，
   ``state`` 一字不变（契约明写「不改状态，只置位并通知」）；
3. **fence 闸门** —— 旧 fence 调 heartbeat / block / stop-confirm 全部 409，
   库里的 run 一行不动；
4. **时间以服务端为准** —— 客户端传 ``client_time_ms=1`` 不影响
   ``lease_expires_at_ms``（只落审计事件）。

机器约束（卡片评论）：定向测试，不起 gateway、不跑全量。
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
BRANCH = "task/task-1a2b3c4d/r-run-9f8e7d6c"

#: 命令层的心跳续租基线（``commands.RUN_LEASE_DEFAULT_MS``）：设计 §7.2「租约 90 秒」。
LEASE_MS = 90_000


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
    world.add_project(PRJ)
    # 0.6.0 · #408：本文件「过租即 409 lease_expired」的用例断言的是懒清理旧语义
    # （现已 opt-in）；默认 off 下租约不参与判定，见 tests/test_claim_lease_expiry.py
    world._conn.execute("UPDATE projects SET claim_lease_expiry = 'lazy' WHERE id = ?", (PRJ,))
    world._conn.commit()
    world.add_story(STORY, PRJ)
    world.add_phase(PHASE, STORY)
    world.add_task(TASK, phase_id=PHASE, story_id=STORY)


def _token(
    world: World, uid: str = "uid-a", *, role: str = "developer", label: str = "box-a"
) -> str:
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


def _run_row(world: World, run_id: str) -> dict[str, Any]:
    """``runs`` 整行（状态机事实的唯一真源）。"""
    return dict(_one(world, "SELECT * FROM runs WHERE run_id = ?", (run_id,)))


def _claim(world: World, token: str, *, lease: int = 120):
    return _call(
        world, "POST", f"/v1/tasks/{TASK}/claims", token=token, body={"lease_seconds": lease}
    )


def _start(world: World, token: str, claim_payload: dict[str, Any]):
    return _call(
        world,
        "POST",
        f"/v1/claims/{claim_payload['claim_id']}/runs",
        token=token,
        body={"fence": claim_payload["fence"], "branch": BRANCH},
    )


def _live_run(world: World, token: str, *, lease: int = 120) -> dict[str, Any]:
    """领取 + 开跑：返回 run 响应体（后面的四件操作都拿它当靶子）。"""
    claim = _claim(world, token, lease=lease)
    assert claim.status == 201, claim.payload
    started = _start(world, token, claim.payload)
    assert started.status == 201, started.payload
    return started.payload


def _set_lease(world: World, claim_id: str, lease_expires_at_ms: int) -> None:
    """直接改租约到期时刻（契约 ``minimum: 60`` 挡住了 ``lease_seconds=1``，
    所以「1 秒租约」只能在库里造；这不绕过被测逻辑，被测逻辑读的就是这一列）。"""
    world._conn.execute(
        "UPDATE task_claims SET lease_expires_at_ms = ? WHERE claim_id = ?",
        (lease_expires_at_ms, claim_id),
    )
    world._conn.commit()


# ── ① 心跳：200 + 契约形状 + 续租 + 只落审计的客户端时间 ────────────────

def test_heartbeat_returns_contract_shape_and_renews_the_lease(world: World):
    _project(world)
    token = _token(world)
    run = _live_run(world, token)
    claim_id = run["claim_id"]

    # 把租约压到 10 秒内，才能看出「续了」：90 秒基线必须覆盖它
    _set_lease(world, claim_id, int(time.time() * 1000) + 10_000)
    before = int(_one(world, "SELECT lease_expires_at_ms FROM task_claims WHERE claim_id = ?",
                      (claim_id,))["lease_expires_at_ms"])

    response = _call(
        world,
        "POST",
        f"/v1/runs/{run['run_id']}/heartbeat",
        token=token,
        body={"fence": run["fence"]},
    )

    assert response.status == 200, response.payload
    body = response.payload
    # 契约 heartbeat 小节自己写了 schema：只有这三个字段
    assert set(body) == {"server_time_ms", "lease_expires_at_ms", "state"}
    assert body["state"] == "running"
    assert abs(body["server_time_ms"] - int(time.time() * 1000)) < 5_000
    # 续租 = 服务端 now + 90 秒（两个数都来自服务端，可以逐毫秒相等）
    assert body["lease_expires_at_ms"] == body["server_time_ms"] + LEASE_MS
    assert body["lease_expires_at_ms"] > before

    # 库里：租约真被延长了，心跳时刻也落了
    claim_row = _one(
        world, "SELECT lease_expires_at_ms FROM task_claims WHERE claim_id = ?", (claim_id,)
    )
    assert claim_row["lease_expires_at_ms"] == body["lease_expires_at_ms"]
    row = _run_row(world, run["run_id"])
    assert row["heartbeat_at_ms"] == body["server_time_ms"]
    assert row["state"] == "running"  # 心跳不改状态

    event = _one(world, "SELECT * FROM domain_events WHERE action = 'run.heartbeat'")
    assert event["resource_type"] == "run"
    assert event["resource_id"] == run["run_id"]
    assert event["fence"] == run["fence"]
    assert json.loads(event["payload_json"])["lease_expires_at_ms"] == body["lease_expires_at_ms"]


def test_heartbeat_never_shortens_a_longer_lease(world: World):
    """300 秒的租约被一次心跳缩成 90 秒，比不续租更坏 —— ``max`` 兜住。"""
    _project(world)
    token = _token(world)
    run = _live_run(world, token, lease=300)
    far = int(time.time() * 1000) + 300_000
    _set_lease(world, run["claim_id"], far)

    response = _call(
        world, "POST", f"/v1/runs/{run['run_id']}/heartbeat", token=token,
        body={"fence": run["fence"]},
    )

    assert response.status == 200, response.payload
    assert response.payload["lease_expires_at_ms"] == far


def test_client_time_ms_is_audit_only_and_never_moves_the_lease(world: World):
    """客户端传 ``client_time_ms=1`` ⇒ 只进审计，租约仍按服务端时间算。"""
    _project(world)
    token = _token(world)
    run = _live_run(world, token)
    # 先把租约压到 10 秒内：否则 120 秒的原租约比 90 秒基线长，续租看不出变化
    _set_lease(world, run["claim_id"], int(time.time() * 1000) + 10_000)

    response = _call(
        world,
        "POST",
        f"/v1/runs/{run['run_id']}/heartbeat",
        token=token,
        body={"fence": run["fence"], "client_time_ms": 1},
    )

    assert response.status == 200, response.payload
    body = response.payload
    assert body["lease_expires_at_ms"] == body["server_time_ms"] + LEASE_MS
    assert body["lease_expires_at_ms"] > 1_000  # 没有被客户端那个 1 拖回过去

    event = _one(world, "SELECT payload_json FROM domain_events WHERE action = 'run.heartbeat'")
    payload = json.loads(event["payload_json"])
    assert payload["client_time_ms"] == 1
    assert payload["client_skew_ms"] == 1 - body["server_time_ms"]


def test_heartbeat_on_a_blocked_run_reports_blocked_and_keeps_it(world: World):
    """``blocked`` 的执行者照样能报活（它只是等人），状态保持不变。"""
    _project(world)
    token = _token(world)
    run = _live_run(world, token)
    blocked = _call(
        world, "POST", f"/v1/runs/{run['run_id']}/block", token=token,
        body={"fence": run["fence"], "reason": "等设计确认"},
    )
    assert blocked.status == 200, blocked.payload

    response = _call(
        world, "POST", f"/v1/runs/{run['run_id']}/heartbeat", token=token,
        body={"fence": run["fence"]},
    )

    assert response.status == 200, response.payload
    assert response.payload["state"] == "blocked"
    assert _run_row(world, run["run_id"])["state"] == "blocked"


def test_heartbeat_replay_with_the_same_idempotency_key_does_not_renew_twice(world: World):
    """同一 ``Idempotency-Key`` 重放 = 同一响应，不再产生副作用（不再多一条事件）。"""
    _project(world)
    token = _token(world)
    run = _live_run(world, token)
    headers = {"Idempotency-Key": "idem-heartbeat-0001"}

    first = _call(
        world, "POST", f"/v1/runs/{run['run_id']}/heartbeat", token=token,
        body={"fence": run["fence"]}, headers=headers,
    )
    assert first.status == 200, first.payload
    for _ in range(2):
        replay = _call(
            world, "POST", f"/v1/runs/{run['run_id']}/heartbeat", token=token,
            body={"fence": run["fence"]}, headers=headers,
        )
        assert replay.status == 200, replay.payload
        assert replay.payload == first.payload

    assert _count(world, "SELECT COUNT(*) FROM domain_events WHERE action = 'run.heartbeat'") == 1


# ── ② 过期即拒：1 秒租约 → 等 2 秒 → 409，且租约不被延长 ────────────────

def test_expired_lease_is_409_and_the_lease_is_not_extended(world: World):
    _project(world)
    token = _token(world)
    run = _live_run(world, token)
    run_before = _run_row(world, run["run_id"])

    short = int(time.time() * 1000) + 1_000
    _set_lease(world, run["claim_id"], short)
    time.sleep(2.0)  # 1 秒租约，等 2 秒 —— 让服务端时间真的走过租约

    response = _call(
        world, "POST", f"/v1/runs/{run['run_id']}/heartbeat", token=token,
        body={"fence": run["fence"]},
    )

    assert response.status == 409, response.payload
    assert response.payload["code"] == "lease_expired"
    assert response.payload["details"]["reason"] == "lease_expired"
    # 🔴 过期即拒 = 一个字都不写：租约没被延长，心跳时刻也没动
    lease_now = int(
        _one(world, "SELECT lease_expires_at_ms FROM task_claims WHERE claim_id = ?",
              (run["claim_id"],))["lease_expires_at_ms"]
    )
    assert lease_now == short
    assert _run_row(world, run["run_id"]) == run_before


def test_expired_lease_blocks_block_and_stop_confirm_too(world: World):
    """过期之后整条执行链都该断：不是只有心跳这一条路被堵。"""
    _project(world)
    token = _token(world)
    run = _live_run(world, token)
    _set_lease(world, run["claim_id"], int(time.time() * 1000) + 1_000)
    time.sleep(2.0)

    for suffix, body in (
        ("block", {"fence": run["fence"], "reason": "晚了"}),
        ("stop-confirm", {"fence": run["fence"]}),
    ):
        response = _call(
            world, "POST", f"/v1/runs/{run['run_id']}/{suffix}", token=token, body=body
        )
        assert response.status == 409, (suffix, response.payload)
        assert response.payload["code"] == "lease_expired", (suffix, response.payload)


# ── ③ 阻塞：state='blocked' + 事件 + 入参校验 ────────────────────────────

def test_block_sets_state_and_emits_an_event(world: World):
    _project(world)
    token = _token(world)
    run = _live_run(world, token)
    before = _run_row(world, run["run_id"])

    response = _call(
        world,
        "POST",
        f"/v1/runs/{run['run_id']}/block",
        token=token,
        body={"fence": run["fence"], "reason": "等外部接口配额"},
    )

    assert response.status == 200, response.payload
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
    assert body["outcome"] == "unknown"  # 还没到终态：如实给默认值
    assert body["result_summary"] == ""
    assert body["error_code"] == ""
    assert body["workspace_id"] == ""  # 没申报 ⇒ 空串（契约：可选字段，空 = 未申报）
    assert body["state"] == "blocked"
    assert body["run_id"] == run["run_id"]

    row = _run_row(world, run["run_id"])
    assert row["state"] == "blocked"
    assert row["note"] == "等外部接口配额"  # 人可读的那份
    assert row["heartbeat_at_ms"] > before["heartbeat_at_ms"] or row["heartbeat_at_ms"] == before[
        "heartbeat_at_ms"
    ]
    assert row["ended_at_ms"] is None
    assert row["stop_confirmed_at_ms"] is None

    event = _one(world, "SELECT * FROM domain_events WHERE action = 'run.blocked'")
    payload = json.loads(event["payload_json"])
    assert payload["reason"] == "等外部接口配额"
    assert payload["previous_state"] == "running"
    assert event["fence"] == run["fence"]


@pytest.mark.parametrize(
    ("body", "reason"),
    [
        ({"reason": "缺 fence"}, "fence_required"),
        ({"fence": "1", "reason": "x"}, "fence_not_integer"),
        ({"fence": True, "reason": "x"}, "fence_not_integer"),
        ({"fence": 1}, "reason_required"),
        ({"fence": 1, "reason": "   "}, "reason_required"),
        ({"fence": 1, "reason": 7}, "reason_not_string"),
    ],
)
def test_block_rejects_bad_body_without_touching_the_run(
    world: World, body: dict[str, Any], reason: str
):
    _project(world)
    token = _token(world)
    run = _live_run(world, token)
    before = _run_row(world, run["run_id"])

    response = _call(
        world, "POST", f"/v1/runs/{run['run_id']}/block", token=token, body=body
    )

    assert response.status == 400, response.payload
    assert response.payload["code"] == "invalid_argument"
    assert response.payload["details"]["reason"] == reason
    assert _run_row(world, run["run_id"]) == before


# ── ④ 停止请求：只置位，不改状态 ─────────────────────────────────────────

def test_stop_request_only_sets_the_flag_and_never_touches_state(world: World):
    _project(world)
    token = _token(world)
    run = _live_run(world, token)
    before = _run_row(world, run["run_id"])
    claim_before = dict(
        _one(world, "SELECT * FROM task_claims WHERE claim_id = ?", (run["claim_id"],))
    )
    task_before = dict(_one(world, "SELECT status, assignee, revision FROM flow_tasks WHERE id = ?",
                            (TASK,)))

    # 契约这一小节**没有 requestBody**：空 body 就是合法请求
    response = _call(world, "POST", f"/v1/runs/{run['run_id']}/stop-request", token=token)

    assert response.status == 200, response.payload
    body = response.payload
    assert body["run_id"] == run["run_id"]
    assert body["state"] == "running"
    assert body["stop_requested_at_ms"] is not None

    after = _run_row(world, run["run_id"])
    # 整行比较：只允许 stop_requested_at_ms 这一个格子变
    expected = dict(before)
    expected["stop_requested_at_ms"] = body["stop_requested_at_ms"]
    assert after == expected
    assert after["state"] == before["state"] == "running"
    assert after["stop_confirmed_at_ms"] is None
    assert after["ended_at_ms"] is None

    # 领取与任务也不许被顺手改（「谁停的」要留证据，不是把事实改掉）
    assert dict(_one(world, "SELECT * FROM task_claims WHERE claim_id = ?",
                     (run["claim_id"],))) == claim_before
    assert dict(_one(world, "SELECT status, assignee, revision FROM flow_tasks WHERE id = ?",
                     (TASK,))) == task_before

    event = _one(world, "SELECT * FROM domain_events WHERE action = 'run.stop_requested'")
    payload = json.loads(event["payload_json"])
    assert payload["state"] == "running"
    assert payload["repeat"] is False
    assert payload["stop_requested_at_ms"] == body["stop_requested_at_ms"]


def test_repeated_stop_request_keeps_the_first_timestamp(world: World):
    _project(world)
    token = _token(world)
    run = _live_run(world, token)
    first = _call(world, "POST", f"/v1/runs/{run['run_id']}/stop-request", token=token)
    assert first.status == 200, first.payload

    time.sleep(1.05)  # 让「第二次」的服务端时间必然更大
    second = _call(world, "POST", f"/v1/runs/{run['run_id']}/stop-request", token=token)

    assert second.status == 200, second.payload
    assert second.payload["stop_requested_at_ms"] == first.payload["stop_requested_at_ms"]
    row = _run_row(world, run["run_id"])
    assert row["stop_requested_at_ms"] == first.payload["stop_requested_at_ms"]
    events = _query(
        world, "SELECT payload_json FROM domain_events WHERE action = 'run.stop_requested'"
        " ORDER BY id"
    )
    assert [json.loads(item["payload_json"])["repeat"] for item in events] == [False, True]


def test_stop_request_allows_the_maintainer_but_not_a_peer_developer(world: World):
    """无 body ⇒ 没有 fence 可比；授权退一步：本人或维护者（改派同档）。"""
    _project(world)
    owner_token = _token(world, "uid-a")
    peer = _token(world, "uid-b")
    maintainer = _token(world, "uid-m", role="maintainer", label="box-m")
    run = _live_run(world, owner_token)

    denied = _call(world, "POST", f"/v1/runs/{run['run_id']}/stop-request", token=peer)
    assert denied.status == 403, denied.payload
    assert denied.payload["code"] == "not_task_responsible"
    assert _run_row(world, run["run_id"])["stop_requested_at_ms"] is None

    allowed = _call(world, "POST", f"/v1/runs/{run['run_id']}/stop-request", token=maintainer)
    assert allowed.status == 200, allowed.payload
    assert _run_row(world, run["run_id"])["stop_requested_at_ms"] is not None


# ── ⑤ 停止确认：stop_confirmed 的唯一来源 ────────────────────────────────

def test_stop_confirm_marks_the_run_stopped_and_confirmed(world: World):
    _project(world)
    token = _token(world)
    run = _live_run(world, token)
    requested = _call(world, "POST", f"/v1/runs/{run['run_id']}/stop-request", token=token)
    assert requested.status == 200, requested.payload

    response = _call(
        world, "POST", f"/v1/runs/{run['run_id']}/stop-confirm", token=token,
        body={"fence": run["fence"]},
    )

    assert response.status == 200, response.payload
    body = response.payload
    assert body["state"] == "stopped"
    assert body["stop_confirmed_at_ms"] is not None

    row = _run_row(world, run["run_id"])
    assert row["state"] == "stopped"
    assert row["stop_confirmed_at_ms"] == body["stop_confirmed_at_ms"]
    assert row["ended_at_ms"] is not None
    assert row["stop_requested_at_ms"] == requested.payload["stop_requested_at_ms"]

    event = _one(world, "SELECT * FROM domain_events WHERE action = 'run.stop_confirmed'")
    payload = json.loads(event["payload_json"])
    assert payload["stop_confirmed_at_ms"] == body["stop_confirmed_at_ms"]
    assert payload["previous_state"] == "running"

    # 停止确认只关 run：领取仍是 active（释放走 DELETE /v1/claims/{id}，一个事实一个入口）
    claim = _one(
        world, "SELECT state FROM task_claims WHERE claim_id = ?", (run["claim_id"],)
    )
    assert claim["state"] == "active"


def test_unconfirmed_run_leaves_stop_confirmed_false_for_the_takeover_report(world: World):
    """接管报告里的 ``stop_confirmed`` 只能来自这一列：没确认过就是 ``NULL`` ⇒ false。"""
    _project(world)
    token = _token(world)
    run = _live_run(world, token)
    _call(world, "POST", f"/v1/runs/{run['run_id']}/stop-request", token=token)

    row = _run_row(world, run["run_id"])
    assert row["stop_requested_at_ms"] is not None  # 有人叫停了
    assert row["stop_confirmed_at_ms"] is None  # 但执行者没回报
    # 接管报告的真值取法（下一批的读者按这一列投影）
    stop_confirmed = row["stop_confirmed_at_ms"] is not None
    assert stop_confirmed is False


# ── ⑥ 统一闸门：fence / 归属 / 终止态 / run 不存在 ──────────────────────

_RUN_WRITE_SAMPLES: dict[str, dict[str, Any]] = {
    "heartbeat": {"fence": None},
    "block": {"fence": None, "reason": "试图写旧 run"},
    "stop-confirm": {"fence": None},
}


def _op_body(op: str, fence: int) -> dict[str, Any]:
    body = dict(_RUN_WRITE_SAMPLES[op])
    body["fence"] = fence
    return body


@pytest.mark.parametrize("op", sorted(_RUN_WRITE_SAMPLES))
def test_old_fence_is_409_for_every_run_write(world: World, op: str):
    """释放 → 换人接（fence 2）→ 旧 fence 1 调三个写操作 ⇒ 全 409，run 一行不动。"""
    _project(world)
    token_a = _token(world, "uid-a")
    old_run = _live_run(world, token_a)
    before = _run_row(world, old_run["run_id"])

    released = _call(
        world, "DELETE", f"/v1/claims/{old_run['claim_id']}", token=token_a,
        body={"reason": "released"},
    )
    assert released.status == 200, released.payload
    other = _token(world, "uid-b")
    fresh = _claim(world, other)
    assert fresh.status == 201, fresh.payload
    assert fresh.payload["fence"] == 2

    response = _call(
        world,
        "POST",
        f"/v1/runs/{old_run['run_id']}/{op}",
        token=token_a,
        body=_op_body(op, old_run["fence"]),
    )

    assert response.status == 409, response.payload
    assert response.payload["code"] == "stale_fence"
    assert response.payload["details"]["current_fence"] == 2
    assert _run_row(world, old_run["run_id"]) == before


@pytest.mark.parametrize("op", sorted(_RUN_WRITE_SAMPLES))
def test_body_fence_must_match_the_run(world: World, op: str):
    _project(world)
    token = _token(world)
    run = _live_run(world, token)
    before = _run_row(world, run["run_id"])

    response = _call(
        world, "POST", f"/v1/runs/{run['run_id']}/{op}", token=token,
        body=_op_body(op, run["fence"] + 7),
    )

    assert response.status == 409, response.payload
    assert response.payload["code"] == "stale_fence"
    assert response.payload["details"]["reason"] == "fence_not_current"
    assert _run_row(world, run["run_id"]) == before


@pytest.mark.parametrize("op", sorted(_RUN_WRITE_SAMPLES))
def test_another_subject_is_403_without_touching_the_run(world: World, op: str):
    _project(world)
    token_a = _token(world, "uid-a")
    other = _token(world, "uid-b")
    run = _live_run(world, token_a)
    before = _run_row(world, run["run_id"])

    response = _call(
        world, "POST", f"/v1/runs/{run['run_id']}/{op}", token=other,
        body=_op_body(op, run["fence"]),
    )

    assert response.status == 403, response.payload
    assert response.payload["code"] == "not_task_responsible"
    assert _run_row(world, run["run_id"]) == before


def test_confirmed_stop_is_terminal_for_heartbeat(world: World):
    _project(world)
    token = _token(world)
    run = _live_run(world, token)
    confirmed = _call(
        world, "POST", f"/v1/runs/{run['run_id']}/stop-confirm", token=token,
        body={"fence": run["fence"]},
    )
    assert confirmed.status == 200, confirmed.payload
    before = _run_row(world, run["run_id"])

    response = _call(
        world, "POST", f"/v1/runs/{run['run_id']}/heartbeat", token=token,
        body={"fence": run["fence"]},
    )

    assert response.status == 409, response.payload
    assert response.payload["code"] == "no_active_claim"
    assert response.payload["details"]["reason"] == "run_terminated"
    assert response.payload["details"]["state"] == "stopped"
    assert _run_row(world, run["run_id"]) == before


@pytest.mark.parametrize("op", sorted(_RUN_WRITE_SAMPLES) + ["stop-request"])
def test_unknown_run_is_409_run_not_found(world: World, op: str):
    _project(world)
    token = _token(world)
    body = None if op == "stop-request" else _op_body(op, 1)

    response = _call(world, "POST", f"/v1/runs/run-ghost/{op}", token=token, body=body)

    assert response.status == 409, response.payload
    assert response.payload["code"] == "no_active_claim"
    assert response.payload["details"]["reason"] == "run_not_found"
    assert _count(world, "SELECT COUNT(*) FROM runs") == 0


# ── ⑦ 传输层：鉴权先于一切、415/400 不落库、无 body 的操作收空 body ──────

def test_run_writes_authenticate_before_body_validation(world: World):
    _project(world)
    run_writes = (
        ("heartbeat", {"fence": 1}),
        ("block", {"fence": 1, "reason": "x"}),
        ("stop-request", None),
        ("stop-confirm", {"fence": 1}),
    )
    for op, body in run_writes:
        anonymous = _call(world, "POST", f"/v1/runs/run-1/{op}", body=body)
        assert anonymous.status == 401, (op, anonymous.payload)
        assert anonymous.payload["code"] == "unauthorized"

        bad = _call(world, "POST", f"/v1/runs/run-1/{op}", token="not-a-key", body=body)
        assert bad.status == 401, (op, bad.payload)
    assert _count(world, "SELECT COUNT(*) FROM runs") == 0


def test_heartbeat_rejects_non_json_and_malformed_bodies(world: World):
    _project(world)
    token = _token(world)
    run = _live_run(world, token)
    before = _run_row(world, run["run_id"])

    wrong = _call(
        world, "POST", f"/v1/runs/{run['run_id']}/heartbeat", token=token,
        body={"fence": run["fence"]}, content_type="text/plain",
    )
    assert wrong.status == 415, wrong.payload
    assert wrong.payload["details"]["reason"] == "content_type"

    broken = _call(
        world, "POST", f"/v1/runs/{run['run_id']}/heartbeat", token=token,
        raw_body=b"{not-json",
    )
    assert broken.status == 400, broken.payload
    assert broken.payload["details"]["reason"] == "malformed_json_body"

    empty = _call(world, "POST", f"/v1/runs/{run['run_id']}/heartbeat", token=token, body=None)
    assert empty.status == 400, empty.payload
    assert empty.payload["details"]["reason"] == "missing_body"

    assert _run_row(world, run["run_id"]) == before


def test_stop_request_accepts_an_empty_body(world: World):
    """契约的 stop-request 没有 requestBody ⇒ 空 body 不能被 400 ``missing_body`` 打回。"""
    _project(world)
    token = _token(world)
    run = _live_run(world, token)

    response = _call(world, "POST", f"/v1/runs/{run['run_id']}/stop-request", token=token)

    assert response.status == 200, response.payload
    assert _run_row(world, run["run_id"])["stop_requested_at_ms"] is not None


def test_client_time_ms_must_be_an_integer(world: World):
    _project(world)
    token = _token(world)
    run = _live_run(world, token)
    before = _run_row(world, run["run_id"])

    for bad in ("1", 1.5, True):
        response = _call(
            world, "POST", f"/v1/runs/{run['run_id']}/heartbeat", token=token,
            body={"fence": run["fence"], "client_time_ms": bad},
        )
        assert response.status == 400, (bad, response.payload)
        assert response.payload["details"]["reason"] == "client_time_ms_not_integer"

    assert _run_row(world, run["run_id"]) == before
