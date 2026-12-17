"""0.3.0 · S1a —— agent run 生命周期 HTTP 契约测试。

真源：``docs/contracts/api-v1.yaml``（``/v1/agent-runs*``）+ 设计
``docs/design/agent-branches.md``（状态机 / 租约 / 事件）。

覆盖的生命周期判据：

1. **create**：``kind=manual`` / 初始 ``queued``；同 owner 同 ``request_id`` 幂等
   （重复返回同一 run，200）；provider 只允许 ``native``（其余 400
   ``provider_unsupported``）；子 run 继承 ``root_run_id`` / ``depth``。
2. **claim**：CAS + 唯一 active attempt；第二个 worker 409 ``already_claimed``。
3. **heartbeat**：续租到 now + 90s；旧 / 陌生 attempt ⇒ 409 ``stale_attempt``。
4. **租约过期（惰性）**：过期 attempt 落 ``stale``、run 转 ``interrupted``（写随事务
   提交）；随后 claim 以 ``reclaim`` 建 ``attempt_no`` +1 的新 attempt。
5. **finish**：终态（``succeeded`` / ``failed``）后旧 attempt 写一律 409
   ``stale_attempt``；``waiting`` 必须带 ``waiting_reason``。
6. **cancel**：默认级联 ``parent_run_id`` 子树；终态 run 只追加
   ``run.cancel_ignored`` 事件（状态 / version 不动）。
7. **读侧**：owner 隔离（不可见 ≡ 404 ``agent_run_not_found``）；过滤 + 游标；
   详情 = run + attempts + events。
8. **老库**：缺 ``agent_runs`` 表 ⇒ 列表 200 空、详情 404（不 500）。

真 schema + 真凭据 + 真 app（``World``），不手抄 DDL。
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from _api_world import World

from shepherd.flow import agent_run_lifecycle as lifecycle


@pytest.fixture()
def world(tmp_path, monkeypatch):
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(tmp_path / "absent-identity.db"))
    w = World(tmp_path)
    try:
        yield w
    finally:
        w.close()


def _human(world: World, uid: str) -> str:
    """人类主体凭据（owner 隔离按 uid）。"""
    return world.mint(uid, kind="human", label=f"key-{uid}")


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
    merged.setdefault("Content-Type", "application/json")
    raw = b"" if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
    return world.app.handle(method, target, merged, raw)


def _create(world: World, token: str, **body: Any):
    return _call(world, "POST", "/v1/agent-runs", token=token, body=body or {"request_id": "r1"})


def _claim(world: World, token: str, run_id: str, worker_id: str = "worker-1", **extra: Any):
    return _call(
        world,
        "POST",
        f"/v1/agent-runs/{run_id}/claim",
        token=token,
        body={"worker_id": worker_id, **extra},
    )


def _heartbeat(world: World, token: str, run_id: str, attempt_id: str):
    return _call(
        world,
        "POST",
        f"/v1/agent-runs/{run_id}/heartbeat",
        token=token,
        body={"attempt_id": attempt_id},
    )


def _finish(
    world: World, token: str, run_id: str, attempt_id: str, status: str, **extra: Any
):
    return _call(
        world,
        "POST",
        f"/v1/agent-runs/{run_id}/attempts/{attempt_id}/finish",
        token=token,
        body={"status": status, **extra},
    )


def _cancel(world: World, token: str, run_id: str, **body: Any):
    return _call(
        world, "POST", f"/v1/agent-runs/{run_id}/cancel", token=token, body=body or None
    )


def _detail(world: World, token: str, run_id: str):
    return world.get(f"/v1/agent-runs/{run_id}", token=token)


def _expire_lease(world: World, attempt_id: str) -> None:
    """把 attempt 的租约改成「早已过期」（app 用真实时钟，now >= 1 恒成立）。"""
    conn = world.writer()
    try:
        conn.execute(
            "UPDATE agent_attempts SET lease_expires_at_ms = 1 WHERE attempt_id = ?",
            (attempt_id,),
        )
        conn.commit()
    finally:
        conn.close()


# ── 1. create ────────────────────────────────────────────────────────────


def test_create_manual_run_is_queued_and_owned(world: World) -> None:
    token = _human(world, "u1")
    response = _create(world, token, request_id="req-1", owner_profile="executor-a")
    assert response.status == 201, response.payload
    run = response.payload
    assert run["kind"] == "manual"
    assert run["trigger_kind"] == "manual"
    assert run["status"] == "queued"
    assert run["owner_uid"] == "u1"
    assert run["created_by_uid"] == "u1"
    assert run["request_id"] == "req-1"
    assert run["version"] == 1
    assert run["active_attempt_id"] is None
    assert run["depth"] == 0
    assert run["root_run_id"] == run["run_id"]


def test_create_is_idempotent_on_request_id(world: World) -> None:
    token = _human(world, "u1")
    first = _create(world, token, request_id="same-req")
    second = _create(world, token, request_id="same-req")
    assert first.status == 201, first.payload
    assert second.status == 200, second.payload
    assert second.payload["run_id"] == first.payload["run_id"]

    # 不同 owner 用同一 request_id ⇒ 各自的 run（幂等键作用域是 owner）
    other = _human(world, "u2")
    theirs = _create(world, other, request_id="same-req")
    assert theirs.status == 201, theirs.payload
    assert theirs.payload["run_id"] != first.payload["run_id"]

    # 幂等命中不重复写事件
    listed = _detail(world, token, first.payload["run_id"])
    assert listed.status == 200, listed.payload
    types = [ev["event_type"] for ev in listed.payload["events"]]
    assert types.count("run.created") == 1


def test_create_rejects_unsupported_provider(world: World) -> None:
    token = _human(world, "u1")
    response = _create(world, token, request_id="req-x", provider="docker")
    assert response.status == 400, response.payload
    assert response.payload["code"] == "provider_unsupported"


def test_create_child_run_inherits_root_and_depth(world: World) -> None:
    token = _human(world, "u1")
    parent = _create(world, token, request_id="parent").payload
    child = _create(world, token, request_id="child", parent_run_id=parent["run_id"])
    assert child.status == 201, child.payload
    assert child.payload["parent_run_id"] == parent["run_id"]
    assert child.payload["root_run_id"] == parent["run_id"]
    assert child.payload["depth"] == parent["depth"] + 1

    missing = _create(world, token, request_id="orphan", parent_run_id="ar_missing")
    assert missing.status == 404, missing.payload
    assert missing.payload["code"] == "agent_run_not_found"


# ── 2 + 3. claim / heartbeat ───────────────────────────────────────────────


def test_claim_runs_cas_and_only_one_worker_wins(world: World) -> None:
    token = _human(world, "u1")
    run = _create(world, token, request_id="req-claim").payload

    first = _claim(world, token, run["run_id"], worker_id="w-1")
    assert first.status == 200, first.payload
    claimed_run = first.payload["run"]
    attempt = first.payload["attempt"]
    assert claimed_run["status"] == "running"
    assert claimed_run["active_attempt_id"] == attempt["attempt_id"]
    assert attempt["status"] == "active"
    assert attempt["attempt_no"] == 1
    assert attempt["trigger_kind"] == "start"
    assert attempt["worker_id"] == "w-1"
    assert attempt["lease_expires_at_ms"] == attempt["heartbeat_at_ms"] + lifecycle.LEASE_MS

    second = _claim(world, token, run["run_id"], worker_id="w-2")
    assert second.status == 409, second.payload
    assert second.payload["code"] == "already_claimed"

    detail = _detail(world, token, run["run_id"])
    assert detail.status == 200, detail.payload
    assert len(detail.payload["attempts"]) == 1
    types = [ev["event_type"] for ev in detail.payload["events"]]
    assert "run.claimed" in types


def test_heartbeat_renews_lease(world: World) -> None:
    token = _human(world, "u1")
    run = _create(world, token, request_id="req-hb").payload
    attempt = _claim(world, token, run["run_id"]).payload["attempt"]

    response = _heartbeat(world, token, run["run_id"], attempt["attempt_id"])
    assert response.status == 200, response.payload
    said = response.payload
    assert said["run_id"] == run["run_id"]
    assert said["attempt_id"] == attempt["attempt_id"]
    assert said["server_time_ms"] + lifecycle.LEASE_MS == said["lease_expires_at_ms"]
    assert said["status"] == "running"


def test_heartbeat_with_unknown_attempt_is_stale(world: World) -> None:
    token = _human(world, "u1")
    run = _create(world, token, request_id="req-hb2").payload
    _claim(world, token, run["run_id"])

    response = _heartbeat(world, token, run["run_id"], "ara_does_not_exist")
    assert response.status == 409, response.payload
    assert response.payload["code"] == "stale_attempt"


# ── 4. 惰性过期 + reclaim ────────────────────────────────────────────────


def test_expired_lease_is_lazily_closed_and_reclaim_bumps_attempt_no(world: World) -> None:
    token = _human(world, "u1")
    run = _create(world, token, request_id="req-exp").payload
    first = _claim(world, token, run["run_id"], worker_id="w-1").payload["attempt"]
    _expire_lease(world, first["attempt_id"])

    # 旧 worker 的写被拒，且顺手把过期事实落库（不随异常回滚）
    stale = _heartbeat(world, token, run["run_id"], first["attempt_id"])
    assert stale.status == 409, stale.payload
    assert stale.payload["code"] == "stale_attempt"

    detail = _detail(world, token, run["run_id"])
    assert detail.status == 200, detail.payload
    assert detail.payload["run"]["status"] == "interrupted"
    assert detail.payload["attempts"][0]["status"] == "stale"
    types = [ev["event_type"] for ev in detail.payload["events"]]
    assert "attempt.stale" in types
    assert "run.interrupted" in types

    # 新 worker 可 reclaim：新 attempt_no、trigger_kind=reclaim
    again = _claim(world, token, run["run_id"], worker_id="w-2")
    assert again.status == 200, again.payload
    second = again.payload["attempt"]
    assert second["attempt_no"] == 2
    assert second["trigger_kind"] == "reclaim"
    assert second["worker_id"] == "w-2"
    assert again.payload["run"]["status"] == "running"
    assert again.payload["run"]["active_attempt_id"] == second["attempt_id"]


# ── 5. finish ────────────────────────────────────────────────────────────


def test_finish_succeeded_blocks_old_worker_writes(world: World) -> None:
    token = _human(world, "u1")
    run = _create(world, token, request_id="req-fin").payload
    attempt = _claim(world, token, run["run_id"]).payload["attempt"]

    done = _finish(world, token, run["run_id"], attempt["attempt_id"], "succeeded")
    assert done.status == 200, done.payload
    assert done.payload["run"]["status"] == "succeeded"
    assert done.payload["run"]["active_attempt_id"] is None
    assert done.payload["run"]["ended_at_ms"] is not None
    assert done.payload["attempt"]["status"] == "succeeded"
    assert done.payload["attempt"]["ended_at_ms"] is not None

    late = _heartbeat(world, token, run["run_id"], attempt["attempt_id"])
    assert late.status == 409, late.payload
    assert late.payload["code"] == "stale_attempt"

    late_finish = _finish(world, token, run["run_id"], attempt["attempt_id"], "failed")
    assert late_finish.status == 409, late_finish.payload
    assert late_finish.payload["code"] == "stale_attempt"

    # 终态不可再 claim
    reclaim = _claim(world, token, run["run_id"])
    assert reclaim.status == 409, reclaim.payload
    assert reclaim.payload["code"] == "already_terminal"


def test_finish_failed_records_error_fields(world: World) -> None:
    token = _human(world, "u1")
    run = _create(world, token, request_id="req-fail").payload
    attempt = _claim(world, token, run["run_id"]).payload["attempt"]

    failed = _finish(
        world,
        token,
        run["run_id"],
        attempt["attempt_id"],
        "failed",
        error_code="tool_crashed",
        error_summary="boom",
    )
    assert failed.status == 200, failed.payload
    assert failed.payload["run"]["status"] == "failed"
    assert failed.payload["run"]["error_code"] == "tool_crashed"
    assert failed.payload["run"]["error_summary"] == "boom"
    assert failed.payload["attempt"]["status"] == "failed"


def test_finish_waiting_requires_reason_and_keeps_run_resumable_shape(world: World) -> None:
    token = _human(world, "u1")
    run = _create(world, token, request_id="req-wait").payload
    attempt = _claim(world, token, run["run_id"]).payload["attempt"]

    missing = _finish(world, token, run["run_id"], attempt["attempt_id"], "waiting")
    assert missing.status == 400, missing.payload
    assert missing.payload["code"] == "invalid_argument"
    assert missing.payload["details"]["field"] == "waiting_reason"
    assert set(missing.payload["details"]["allowed"]) == set(
        lifecycle.WAITING_REASONS_REQUIRED
    )

    waiting = _finish(
        world,
        token,
        run["run_id"],
        attempt["attempt_id"],
        "waiting",
        waiting_reason="needs_input",
    )
    assert waiting.status == 200, waiting.payload
    assert waiting.payload["run"]["status"] == "waiting"
    assert waiting.payload["run"]["waiting_reason"] == "needs_input"
    assert waiting.payload["run"]["active_attempt_id"] is None
    assert waiting.payload["attempt"]["status"] == "interrupted"


def test_finish_rejects_unknown_status(world: World) -> None:
    token = _human(world, "u1")
    run = _create(world, token, request_id="req-bad").payload
    attempt = _claim(world, token, run["run_id"]).payload["attempt"]

    bad = _finish(world, token, run["run_id"], attempt["attempt_id"], "cancelled")
    assert bad.status == 400, bad.payload
    assert bad.payload["code"] == "invalid_argument"


# ── 6. cancel ────────────────────────────────────────────────────────────


def test_cancel_cascades_to_subtree_and_closes_active_attempt(world: World) -> None:
    token = _human(world, "u1")
    parent = _create(world, token, request_id="p").payload
    child = _create(world, token, request_id="c", parent_run_id=parent["run_id"]).payload
    grandchild = _create(
        world, token, request_id="gc", parent_run_id=child["run_id"]
    ).payload
    attempt = _claim(world, token, child["run_id"]).payload["attempt"]

    response = _cancel(world, token, parent["run_id"], reason="stop-everything")
    assert response.status == 200, response.payload
    assert response.payload["status"] == "cancelled"
    assert set(response.payload["cancelled_run_ids"]) == {
        parent["run_id"],
        child["run_id"],
        grandchild["run_id"],
    }
    assert response.payload["unchanged_run_ids"] == []

    detail = _detail(world, token, child["run_id"])
    assert detail.status == 200, detail.payload
    assert detail.payload["run"]["status"] == "cancelled"
    assert detail.payload["run"]["active_attempt_id"] is None
    assert detail.payload["run"]["cancel_requested_at_ms"] is not None
    assert detail.payload["attempts"][0]["status"] == "cancelled"
    assert detail.payload["attempts"][0]["attempt_id"] == attempt["attempt_id"]

    # 取消后旧 worker 写被拒
    late = _heartbeat(world, token, child["run_id"], attempt["attempt_id"])
    assert late.status == 409, late.payload
    assert late.payload["code"] == "stale_attempt"


def test_cancel_with_cascade_false_leaves_children_alone(world: World) -> None:
    token = _human(world, "u1")
    parent = _create(world, token, request_id="p2").payload
    child = _create(world, token, request_id="c2", parent_run_id=parent["run_id"]).payload

    response = _cancel(world, token, parent["run_id"], cascade=False, reason="root-only")
    assert response.status == 200, response.payload
    assert response.payload["cancelled_run_ids"] == [parent["run_id"]]

    child_detail = _detail(world, token, child["run_id"])
    assert child_detail.status == 200, child_detail.payload
    assert child_detail.payload["run"]["status"] == "queued"


def test_cancel_terminal_run_appends_audit_event_and_does_not_change_status(
    world: World,
) -> None:
    token = _human(world, "u1")
    run = _create(world, token, request_id="done").payload
    attempt = _claim(world, token, run["run_id"]).payload["attempt"]
    _finish(world, token, run["run_id"], attempt["attempt_id"], "succeeded")

    before = _detail(world, token, run["run_id"]).payload["run"]
    response = _cancel(world, token, run["run_id"], reason="too-late")
    assert response.status == 200, response.payload
    assert response.payload["status"] == "succeeded"
    assert response.payload["cancelled_run_ids"] == []
    assert response.payload["unchanged_run_ids"] == [run["run_id"]]

    after_detail = _detail(world, token, run["run_id"]).payload
    assert after_detail["run"]["status"] == "succeeded"
    assert after_detail["run"]["version"] == before["version"]
    types = [ev["event_type"] for ev in after_detail["events"]]
    assert "run.cancel_ignored" in types


# ── 7. 读侧：owner 隔离 / 过滤 / 分页 ─────────────────────────────────────


def test_reads_are_owner_isolated_and_invisible_equals_missing(world: World) -> None:
    owner = _human(world, "u1")
    bystander = _human(world, "u2")
    run = _create(world, owner, request_id="secret").payload

    missing = world.get("/v1/agent-runs/ar_missing", token=bystander)
    hidden = _detail(world, bystander, run["run_id"])
    assert hidden.status == 404, hidden.payload
    assert missing.status == 404, missing.payload
    assert hidden.payload["code"] == "agent_run_not_found"
    assert missing.payload["code"] == "agent_run_not_found"
    hidden_body = {k: v for k, v in hidden.payload.items() if k != "request_id"}
    missing_body = {k: v for k, v in missing.payload.items() if k != "request_id"}
    assert hidden_body == missing_body

    listed = world.get("/v1/agent-runs", token=bystander)
    assert listed.status == 200, listed.payload
    assert listed.payload == {"items": [], "next_cursor": None}

    assert _detail(world, owner, run["run_id"]).status == 200


def test_reads_require_authentication(world: World) -> None:
    for target in ("/v1/agent-runs", "/v1/agent-runs/ar_x"):
        response = world.get(target)
        assert response.status == 401, response.payload


def test_detail_includes_attempts_and_events_in_order(world: World) -> None:
    token = _human(world, "u1")
    run = _create(world, token, request_id="detail").payload
    attempt = _claim(world, token, run["run_id"]).payload["attempt"]
    _finish(world, token, run["run_id"], attempt["attempt_id"], "succeeded")

    detail = _detail(world, token, run["run_id"])
    assert detail.status == 200, detail.payload
    body = detail.payload
    assert body["run"]["run_id"] == run["run_id"]
    assert [a["attempt_no"] for a in body["attempts"]] == [1]
    seqs = [ev["seq"] for ev in body["events"]]
    assert seqs == sorted(seqs)
    assert seqs == list(range(1, len(seqs) + 1))
    types = [ev["event_type"] for ev in body["events"]]
    assert types == ["run.created", "context.manifest_created", "run.claimed", "run.succeeded"]


def test_list_filters_by_status_and_project_and_paginates(world: World) -> None:
    token = _human(world, "u1")
    created: list[str] = []
    for idx in range(5):
        run = _create(world, token, request_id=f"bulk-{idx}", project_id="prj-1").payload
        created.append(run["run_id"])
    other = _create(world, token, request_id="bulk-other", project_id="prj-2").payload

    # 新 → 旧
    listing = world.get("/v1/agent-runs?project_id=prj-1&limit=2", token=token)
    assert listing.status == 200, listing.payload
    first_page = [item["run_id"] for item in listing.payload["items"]]
    assert len(first_page) == 2
    assert listing.payload["next_cursor"]


    # 翻页无重复、无遗漏
    collected: list[str] = []
    cursor: str | None = None
    for _ in range(10):
        url = "/v1/agent-runs?project_id=prj-1&limit=2"
        if cursor:
            url += f"&cursor={cursor}"
        page = world.get(url, token=token)
        assert page.status == 200, page.payload
        collected.extend(item["run_id"] for item in page.payload["items"])
        cursor = page.payload["next_cursor"]
        if not cursor:
            break
    assert sorted(collected) == sorted(created)
    assert len(collected) == len(set(collected))
    assert other["run_id"] not in collected
    assert set(collected) == {run for run in created}

    # status 过滤
    claimed = created[0]
    _claim(world, token, claimed)
    running = world.get("/v1/agent-runs?status=running", token=token)
    assert running.status == 200, running.payload
    assert [item["run_id"] for item in running.payload["items"]] == [claimed]

    # 未知参数 / 非法 state / 游标篡改
    unknown = world.get("/v1/agent-runs?bogus=1", token=token)
    assert unknown.status == 400, unknown.payload
    bad_state = world.get("/v1/agent-runs?status=bogus", token=token)
    assert bad_state.status == 400, bad_state.payload
    assert bad_state.payload["code"] == "invalid_argument"
    tampered = world.get("/v1/agent-runs?cursor=not-a-cursor", token=token)
    assert tampered.status == 400, tampered.payload
    assert tampered.payload["code"] == "invalid_cursor"


# ── 8. 老库降级 ────────────────────────────────────────────────────────────


def test_pre_044_db_lists_empty_and_detail_404_without_500(world: World) -> None:
    token = _human(world, "u1")
    _create(world, token, request_id="before-drop")
    conn = world.writer()
    try:
        for table in (
            "agent_events",
            "agent_effects",
            "agent_checkpoints",
            "agent_attempts",
            "agent_branch_merges",
            "agent_runs",
            "agent_branches",
        ):
            conn.execute(f"DROP TABLE IF EXISTS {table}")
        conn.commit()
    finally:
        conn.close()

    listing = world.get("/v1/agent-runs", token=token)
    assert listing.status == 200, listing.payload
    assert listing.payload == {"items": [], "next_cursor": None}

    detail = world.get("/v1/agent-runs/ar_anything", token=token)
    assert detail.status == 404, detail.payload
    assert detail.payload["code"] == "agent_run_not_found"


# ── 9. 幂等键重放 ──────────────────────────────────────────────────────────


def test_claim_idempotency_key_replays_same_attempt(world: World) -> None:
    token = _human(world, "u1")
    run = _create(world, token, request_id="req-idem").payload
    headers = {"Idempotency-Key": "idem-claim-0001"}

    first = _call(
        world,
        "POST",
        f"/v1/agent-runs/{run['run_id']}/claim",
        token=token,
        body={"worker_id": "w-1"},
        headers=headers,
    )
    assert first.status == 200, first.payload
    replay = _call(
        world,
        "POST",
        f"/v1/agent-runs/{run['run_id']}/claim",
        token=token,
        body={"worker_id": "w-1"},
        headers=headers,
    )
    assert replay.status == 200, replay.payload
    assert replay.payload["attempt"]["attempt_id"] == first.payload["attempt"]["attempt_id"]

    detail = _detail(world, token, run["run_id"]).payload
    assert len(detail["attempts"]) == 1
