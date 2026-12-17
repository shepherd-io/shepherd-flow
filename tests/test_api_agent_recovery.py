"""0.3.0 · S1b —— checkpoint / effect / reconcile / pause / resume HTTP 契约测试。

真源：``docs/contracts/api-v1.yaml``（``/v1/agent-runs/{runId}/...`` S1b 八条写路径）
+ 设计 ``docs/design/agent-branches.md``（§6 恢复语义）。

覆盖判据：

1. checkpoint：kind=step/effect/manual 边界创建；``(run_id, idempotency_key)`` 幂等；
   存 state / state_ref / state_digest / step_key（current_step）；不存 CoT；
   verify 后才可 resume，prepared / invalid 一律拒绝。
2. effect：intent → confirmed / not_applied / unknown；effect_key 幂等；
   confirmed 不重放；not_applied 可重试；unknown 阻塞 resume 与完成，必须显式
   reconcile 后放行。
3. pause：请求只记 paused_at_ms，在下一个 checkpoint 边界生效（run → interrupted、
   active attempt → interrupted）；旧 worker 写终态 stale_attempt。
4. resume：只能从 verified checkpoint 起新 attempt（trigger_kind=resume、
   attempt_no 递增、记录 resume_from_checkpoint_id / resume_request_id）；
   无 verified checkpoint / unknown effect / 终态一律拒绝；不级联子 run。
5. budget_exhausted：finish 转 waiting（不判 failed）；resume 需显式
   authorization_ref。
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from _api_world import World


@pytest.fixture()
def world(tmp_path, monkeypatch):
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(tmp_path / "absent-identity.db"))
    w = World(tmp_path)
    try:
        yield w
    finally:
        w.close()


def _human(world: World, uid: str = "u1") -> str:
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


def _post(world: World, token: str, target: str, body: dict[str, Any] | None = None, **kw):
    return _call(world, "POST", target, token=token, body=body, **kw)


def _create_run(world: World, token: str, request_id: str = "req-s1b") -> dict[str, Any]:
    response = _post(world, token, "/v1/agent-runs", {"request_id": request_id})
    assert response.status == 201, response.payload
    return response.payload


def _claim(world: World, token: str, run_id: str, worker_id: str = "worker-1") -> dict[str, Any]:
    response = _post(
        world, token, f"/v1/agent-runs/{run_id}/claim", {"worker_id": worker_id}
    )
    assert response.status == 200, response.payload
    return response.payload


def _setup_running(
    world: World, token: str, *, request_id: str = "req-s1b", worker: str = "worker-1"
) -> tuple[dict[str, Any], dict[str, Any]]:
    run = _create_run(world, token, request_id=request_id)
    claim = _claim(world, token, run["run_id"], worker)
    return claim["run"], claim["attempt"]


def _checkpoint(
    world: World,
    token: str,
    run_id: str,
    *,
    kind: str = "step",
    step_key: str = "s1",
    state: dict[str, Any] | None = None,
    idem: str = "",
    **extra: Any,
):
    body: dict[str, Any] = {"kind": kind, "step_key": step_key, "state": state or {}}
    if idem:
        body["idempotency_key"] = idem
    body.update(extra)
    return _post(world, token, f"/v1/agent-runs/{run_id}/checkpoints", body)


def _verify(world: World, token: str, run_id: str, checkpoint_id: str):
    return _post(
        world, token, f"/v1/agent-runs/{run_id}/checkpoints/{checkpoint_id}/verify"
    )


def _invalidate(world: World, token: str, run_id: str, checkpoint_id: str, reason: str = ""):
    return _post(
        world,
        token,
        f"/v1/agent-runs/{run_id}/checkpoints/{checkpoint_id}/invalidate",
        {"reason": reason},
    )


def _effect_intent(world: World, token: str, run_id: str, effect_key: str, **extra: Any):
    body = {"effect_key": effect_key, **extra}
    return _post(world, token, f"/v1/agent-runs/{run_id}/effects", body)


def _effect_resolve(
    world: World, token: str, run_id: str, effect_key: str, status: str, **extra: Any
):
    body = {"status": status, **extra}
    return _post(
        world, token, f"/v1/agent-runs/{run_id}/effects/{effect_key}/resolve", body
    )


def _effect_reconcile(
    world: World, token: str, run_id: str, effect_key: str, status: str, **extra: Any
):
    body = {"status": status, **extra}
    return _post(
        world, token, f"/v1/agent-runs/{run_id}/effects/{effect_key}/reconcile", body
    )


def _pause(world: World, token: str, run_id: str, **body: Any):
    return _post(world, token, f"/v1/agent-runs/{run_id}/pause", body or None)


def _resume(world: World, token: str, run_id: str, **body: Any):
    return _post(world, token, f"/v1/agent-runs/{run_id}/resume", body or None)


def _finish(world: World, token: str, run_id: str, attempt_id: str, status: str, **extra: Any):
    return _post(
        world,
        token,
        f"/v1/agent-runs/{run_id}/attempts/{attempt_id}/finish",
        {"status": status, **extra},
    )


def _detail(world: World, token: str, run_id: str) -> dict[str, Any]:
    response = world.get(f"/v1/agent-runs/{run_id}", token=token)
    assert response.status == 200, response.payload
    return response.payload


# ── 1. checkpoint ────────────────────────────────────────────────────────


def test_checkpoint_create_stores_state_and_is_idempotent(world: World) -> None:
    token = _human(world)
    run, attempt = _setup_running(world, token)
    rid = run["run_id"]

    first = _checkpoint(
        world,
        token,
        rid,
        kind="effect",
        step_key="step-1",
        state={"cursor": 3, "note": "explicit"},
        state_ref="artifact://state/1",
        idem="cp-idem-1",
    )
    assert first.status == 201, first.payload
    cp = first.payload["checkpoint"]
    assert cp["status"] == "prepared"
    assert cp["kind"] == "effect"
    assert cp["step_key"] == "step-1"
    assert cp["state"] == {"cursor": 3, "note": "explicit"}
    assert cp["state_ref"] == "artifact://state/1"
    assert cp["state_digest"]  # 未给 digest ⇒ 服务端按规范 JSON 计算 SHA-256
    assert cp["attempt_id"] == attempt["attempt_id"]
    assert first.payload["created"] is True
    assert first.payload["paused"] is False

    replay = _checkpoint(world, token, rid, step_key="ignored", idem="cp-idem-1")
    assert replay.status == 200, replay.payload
    assert replay.payload["checkpoint"]["checkpoint_id"] == cp["checkpoint_id"]
    assert replay.payload["created"] is False

    detail = _detail(world, token, rid)
    assert len(detail["checkpoints"]) == 1
    types = [ev["event_type"] for ev in detail["events"]]
    assert types.count("checkpoint.created") == 1


def test_checkpoint_current_step_alias_and_manual_kind(world: World) -> None:
    token = _human(world)
    run, _attempt = _setup_running(world, token)
    response = _post(
        world,
        token,
        f"/v1/agent-runs/{run['run_id']}/checkpoints",
        {"kind": "manual", "current_step": "manual-boundary"},
    )
    assert response.status == 201, response.payload
    cp = response.payload["checkpoint"]
    assert cp["step_key"] == "manual-boundary"
    assert cp["kind"] == "manual"


def test_checkpoint_create_rejects_terminal_run(world: World) -> None:
    token = _human(world)
    run, attempt = _setup_running(world, token)
    done = _finish(world, token, run["run_id"], attempt["attempt_id"], "succeeded")
    assert done.status == 200, done.payload
    response = _checkpoint(world, token, run["run_id"])
    assert response.status == 409, response.payload
    assert response.payload["code"] == "already_terminal"


# ── 2. resume from verified / prepared / invalid ─────────────────────────


def test_resume_rejects_prepared_and_invalid_checkpoints(world: World) -> None:
    token = _human(world)
    run, attempt = _setup_running(world, token)
    rid = run["run_id"]

    prepared = _checkpoint(world, token, rid, step_key="s1").payload["checkpoint"]
    invalidated = _checkpoint(world, token, rid, step_key="s2").payload["checkpoint"]
    inv = _invalidate(world, token, rid, invalidated["checkpoint_id"], reason="bad")
    assert inv.status == 200, inv.payload
    assert inv.payload["checkpoint"]["status"] == "invalid"
    # invalid checkpoint 不可 verify
    bad_verify = _verify(world, token, rid, invalidated["checkpoint_id"])
    assert bad_verify.status == 409, bad_verify.payload
    assert bad_verify.payload["code"] == "invalid_transition"

    # 用一次 checkpoint 边界使 pause 生效，得到可 resume 的 interrupted run
    assert _pause(world, token, rid).status == 200
    boundary = _checkpoint(world, token, rid, step_key="s3")
    assert boundary.status == 201, boundary.payload
    assert boundary.payload["paused"] is True
    assert boundary.payload["run"]["status"] == "interrupted"

    for cp_id in (prepared["checkpoint_id"], invalidated["checkpoint_id"]):
        denied = _resume(world, token, rid, checkpoint_id=cp_id)
        assert denied.status == 409, denied.payload
        assert denied.payload["code"] == "checkpoint_not_verified"

    # prepared 的 boundary checkpoint 也无法 resume
    denied_boundary = _resume(world, token, rid, checkpoint_id=boundary.payload["checkpoint"]["checkpoint_id"])
    assert denied_boundary.status == 409, denied_boundary.payload
    assert denied_boundary.payload["code"] == "checkpoint_not_verified"
    # 旧 attempt 已被暂停边界收尾为 interrupted
    detail = _detail(world, token, rid)
    assert detail["attempts"][0]["status"] == "interrupted"
    assert attempt["attempt_id"] == detail["attempts"][0]["attempt_id"]


def test_resume_creates_new_attempt_from_verified_checkpoint(world: World) -> None:
    token = _human(world)
    run, attempt1 = _setup_running(world, token)
    rid = run["run_id"]

    cp = _checkpoint(world, token, rid, step_key="s1", state={"cursor": 7}).payload[
        "checkpoint"
    ]
    verified = _verify(world, token, rid, cp["checkpoint_id"])
    assert verified.status == 200, verified.payload
    assert verified.payload["verified"] is True
    assert verified.payload["checkpoint"]["status"] == "verified"
    assert verified.payload["run"]["current_checkpoint_id"] == cp["checkpoint_id"]

    # 重复 verify 幂等
    again = _verify(world, token, rid, cp["checkpoint_id"])
    assert again.status == 200, again.payload
    assert again.payload["verified"] is False

    # pause 请求 + 下一个 checkpoint 边界生效
    paused = _pause(world, token, rid, reason="operator")
    assert paused.status == 200, paused.payload
    assert paused.payload["newly_paused"] is True
    assert paused.payload["run"]["paused_at_ms"]
    assert paused.payload["run"]["status"] == "running"  # 尚未生效

    boundary = _checkpoint(world, token, rid, step_key="s2")
    assert boundary.status == 201, boundary.payload
    assert boundary.payload["paused"] is True
    assert boundary.payload["run"]["status"] == "interrupted"

    # 旧 worker 写终态 ⇒ stale_attempt
    stale = _finish(world, token, rid, attempt1["attempt_id"], "succeeded")
    assert stale.status == 409, stale.payload
    assert stale.payload["code"] == "stale_attempt"

    resumed = _resume(
        world,
        token,
        rid,
        checkpoint_id=cp["checkpoint_id"],
        worker_id="worker-2",
        resume_request_id="resume-req-1",
    )
    assert resumed.status == 200, resumed.payload
    new_attempt = resumed.payload["attempt"]
    assert new_attempt["attempt_no"] == attempt1["attempt_no"] + 1
    assert new_attempt["trigger_kind"] == "resume"
    assert new_attempt["resume_from_checkpoint_id"] == cp["checkpoint_id"]
    assert new_attempt["resume_request_id"] == "resume-req-1"
    assert new_attempt["worker_id"] == "worker-2"
    assert new_attempt["status"] == "active"
    assert resumed.payload["run"]["status"] == "running"
    assert resumed.payload["run"]["paused_at_ms"] is None
    assert resumed.payload["checkpoint"]["checkpoint_id"] == cp["checkpoint_id"]

    detail = _detail(world, token, rid)
    assert [a["attempt_no"] for a in detail["attempts"]] == [1, 2]
    assert detail["attempts"][0]["status"] == "interrupted"
    assert detail["attempts"][1]["status"] == "active"
    assert [ev["event_type"] for ev in detail["events"]].count("run.resumed") == 1


def test_resume_rejects_no_verified_checkpoint_and_terminal_run(world: World) -> None:
    token = _human(world)
    run, attempt = _setup_running(world, token)
    rid = run["run_id"]

    # 租约过期 ⇒ attempt stale、run interrupted（无 checkpoint）
    conn = world.writer()
    try:
        conn.execute(
            "UPDATE agent_attempts SET lease_expires_at_ms = 1 WHERE attempt_id = ?",
            (attempt["attempt_id"],),
        )
        conn.commit()
    finally:
        conn.close()
    expired = _post(
        world, token, f"/v1/agent-runs/{rid}/heartbeat", {"attempt_id": attempt["attempt_id"]}
    )
    assert expired.status == 409, expired.payload
    assert expired.payload["code"] == "stale_attempt"

    no_cp = _resume(world, token, rid)
    assert no_cp.status == 409, no_cp.payload
    assert no_cp.payload["code"] == "no_verified_checkpoint"

    # 终态 run 一律拒绝
    run2, attempt2 = _setup_running(world, token, request_id="req-s1b-2")
    done = _finish(world, token, run2["run_id"], attempt2["attempt_id"], "succeeded")
    assert done.status == 200, done.payload
    terminal = _resume(world, token, run2["run_id"])
    assert terminal.status == 409, terminal.payload
    assert terminal.payload["code"] == "already_terminal"


def test_resume_does_not_cascade_to_child_runs(world: World) -> None:
    token = _human(world)
    run, _attempt = _setup_running(world, token)
    rid = run["run_id"]
    child = _post(
        world, token, "/v1/agent-runs", {"request_id": "child-req", "parent_run_id": rid}
    )
    assert child.status == 201, child.payload
    child_id = child.payload["run_id"]

    cp = _checkpoint(world, token, rid).payload["checkpoint"]
    assert _verify(world, token, rid, cp["checkpoint_id"]).status == 200
    assert _pause(world, token, rid).status == 200
    assert _checkpoint(world, token, rid).payload["paused"] is True

    resumed = _resume(world, token, rid, checkpoint_id=cp["checkpoint_id"])
    assert resumed.status == 200, resumed.payload
    child_detail = _detail(world, token, child_id)
    assert child_detail["run"]["status"] == "queued"  # 未级联


# ── 3. effect 三终态 / 幂等 / unknown 阻塞 ───────────────────────────────


def test_effect_confirmed_is_not_replayed(world: World) -> None:
    token = _human(world)
    run, _attempt = _setup_running(world, token)
    rid = run["run_id"]

    first = _effect_intent(world, token, rid, "email-1", kind="send", target_ref="mail")
    assert first.status == 201, first.payload
    assert first.payload["created"] is True
    assert first.payload["effect"]["status"] == "intent"

    resolved = _effect_resolve(world, token, rid, "email-1", "confirmed", evidence_ref="msg-1")
    assert resolved.status == 200, resolved.payload
    assert resolved.payload["effect"]["status"] == "confirmed"
    assert resolved.payload["effect"]["evidence_ref"] == "msg-1"

    # 重复 effect_key 幂等返回原行，confirmed 不重放
    replay = _effect_intent(world, token, rid, "email-1")
    assert replay.status == 200, replay.payload
    assert replay.payload["created"] is False
    assert replay.payload["effect"]["status"] == "confirmed"
    assert replay.payload["retryable"] is False
    assert replay.payload["requires_reconcile"] is False

    # confirmed 终态不可再改
    again = _effect_resolve(world, token, rid, "email-1", "not_applied")
    assert again.status == 409, again.payload
    assert again.payload["code"] == "effect_already_confirmed"

    detail = _detail(world, token, rid)
    assert len(detail["effects"]) == 1
    assert [ev["event_type"] for ev in detail["events"]].count("effect.intent") == 1


def test_effect_not_applied_allows_retry(world: World) -> None:
    token = _human(world)
    run, _attempt = _setup_running(world, token)
    rid = run["run_id"]

    assert _effect_intent(world, token, rid, "e-retry").status == 201
    not_applied = _effect_resolve(world, token, rid, "e-retry", "not_applied")
    assert not_applied.status == 200, not_applied.payload
    assert not_applied.payload["effect"]["status"] == "not_applied"

    replay = _effect_intent(world, token, rid, "e-retry")
    assert replay.status == 200, replay.payload
    assert replay.payload["created"] is False
    assert replay.payload["retryable"] is True

    # 重试后 resolve 为 confirmed
    retried = _effect_resolve(world, token, rid, "e-retry", "confirmed")
    assert retried.status == 200, retried.payload
    assert retried.payload["effect"]["status"] == "confirmed"
    assert retried.payload["previous_status"] == "not_applied"
    after = _effect_intent(world, token, rid, "e-retry")
    assert after.payload["retryable"] is False


def test_effect_unknown_blocks_resume_and_finish_until_reconcile(world: World) -> None:
    token = _human(world)
    run, attempt = _setup_running(world, token)
    rid = run["run_id"]

    cp = _checkpoint(world, token, rid).payload["checkpoint"]
    assert _verify(world, token, rid, cp["checkpoint_id"]).status == 200

    assert _effect_intent(world, token, rid, "charge-1").status == 201
    unknown = _effect_resolve(world, token, rid, "charge-1", "unknown")
    assert unknown.status == 200, unknown.payload
    assert unknown.payload["effect"]["status"] == "unknown"

    replay = _effect_intent(world, token, rid, "charge-1")
    assert replay.payload["requires_reconcile"] is True
    assert replay.payload["retryable"] is False

    # unknown 不可直接 resolve，必须显式 reconcile
    direct = _effect_resolve(world, token, rid, "charge-1", "confirmed")
    assert direct.status == 409, direct.payload
    assert direct.payload["code"] == "effect_unknown_requires_reconcile"

    # unknown 阻塞完成
    blocked_finish = _finish(world, token, rid, attempt["attempt_id"], "succeeded")
    assert blocked_finish.status == 409, blocked_finish.payload
    assert blocked_finish.payload["code"] == "unknown_effect"

    # pause 边界后 resume 也被 unknown 阻塞
    assert _pause(world, token, rid).status == 200
    boundary = _checkpoint(world, token, rid)
    assert boundary.payload["paused"] is True
    blocked_resume = _resume(world, token, rid, checkpoint_id=cp["checkpoint_id"])
    assert blocked_resume.status == 409, blocked_resume.payload
    assert blocked_resume.payload["code"] == "unknown_effect"

    # 显式 reconcile 后放行
    reconciled = _effect_reconcile(
        world, token, rid, "charge-1", "confirmed", evidence_ref="ledger-9"
    )
    assert reconciled.status == 200, reconciled.payload
    assert reconciled.payload["effect"]["status"] == "confirmed"
    assert reconciled.payload["effect"]["reconciled_by_uid"] == "u1"
    assert reconciled.payload["effect"]["reconciled_at_ms"]

    resumed = _resume(world, token, rid, checkpoint_id=cp["checkpoint_id"])
    assert resumed.status == 200, resumed.payload
    assert resumed.payload["attempt"]["attempt_no"] == 2

    # 新 attempt 正常完成（无 unknown effect）
    done = _finish(
        world, token, rid, resumed.payload["attempt"]["attempt_id"], "succeeded"
    )
    assert done.status == 200, done.payload
    assert done.payload["run"]["status"] == "succeeded"

    detail = _detail(world, token, rid)
    assert [ev["event_type"] for ev in detail["events"]].count("effect.reconciled") == 1


def test_reconcile_rejects_non_unknown_effect(world: World) -> None:
    token = _human(world)
    run, _attempt = _setup_running(world, token)
    rid = run["run_id"]
    assert _effect_intent(world, token, rid, "e-ok").status == 201
    assert _effect_resolve(world, token, rid, "e-ok", "confirmed").status == 200
    bad = _effect_reconcile(world, token, rid, "e-ok", "not_applied")
    assert bad.status == 409, bad.payload
    assert bad.payload["code"] == "invalid_transition"


# ── 4. pause / resume / budget_exhausted ─────────────────────────────────


def test_budget_exhausted_transitions_to_waiting_not_failed(world: World) -> None:
    token = _human(world)
    run, attempt = _setup_running(world, token)
    rid = run["run_id"]

    cp = _checkpoint(world, token, rid).payload["checkpoint"]
    assert _verify(world, token, rid, cp["checkpoint_id"]).status == 200

    exhausted = _finish(
        world,
        token,
        rid,
        attempt["attempt_id"],
        "waiting",
        waiting_reason="budget_exhausted",
    )
    assert exhausted.status == 200, exhausted.payload
    assert exhausted.payload["run"]["status"] == "waiting"
    assert exhausted.payload["run"]["waiting_reason"] == "budget_exhausted"
    assert exhausted.payload["run"]["error_code"] == ""
    assert exhausted.payload["run"]["ended_at_ms"] is None

    # 预算耗尽 resume 需显式授权
    denied = _resume(world, token, rid, checkpoint_id=cp["checkpoint_id"])
    assert denied.status == 400, denied.payload
    assert denied.payload["code"] == "invalid_argument"
    assert denied.payload["details"]["reason"] == "budget_exhausted_requires_authorization"

    resumed = _resume(
        world,
        token,
        rid,
        checkpoint_id=cp["checkpoint_id"],
        authorization_ref="grant://budget/42",
        worker_id="worker-2",
    )
    assert resumed.status == 200, resumed.payload
    assert resumed.payload["run"]["status"] == "running"
    assert resumed.payload["run"]["waiting_reason"] == ""
    assert resumed.payload["attempt"]["attempt_no"] == 2
    assert resumed.payload["attempt"]["trigger_kind"] == "resume"


def test_pause_is_idempotent_and_pause_on_terminal_rejected(world: World) -> None:
    token = _human(world)
    run, attempt = _setup_running(world, token)
    rid = run["run_id"]

    first = _pause(world, token, rid)
    assert first.status == 200 and first.payload["newly_paused"] is True
    second = _pause(world, token, rid)
    assert second.status == 200 and second.payload["newly_paused"] is False

    done = _finish(world, token, rid, attempt["attempt_id"], "failed")
    assert done.status == 200, done.payload
    terminal = _pause(world, token, rid)
    assert terminal.status == 409, terminal.payload
    assert terminal.payload["code"] == "already_terminal"


def test_claim_does_not_bypass_pause_boundary(world: World) -> None:
    """暂停边界后 claim 必须被拒（走 resume，不能绕过 checkpoint / effect 闸门）。"""
    token = _human(world)
    run, _attempt = _setup_running(world, token)
    rid = run["run_id"]
    assert _pause(world, token, rid).status == 200
    assert _checkpoint(world, token, rid).payload["paused"] is True
    bypass = _post(world, token, f"/v1/agent-runs/{rid}/claim", {"worker_id": "w-bypass"})
    assert bypass.status == 409, bypass.payload
    assert bypass.payload["code"] == "invalid_transition"
    assert bypass.payload["details"]["reason"] == "paused_use_resume"
