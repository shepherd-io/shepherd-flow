"""0.3.0 · S1b —— 恢复语义单测（直接驱动 ``flow/agent_run_lifecycle.py``）。

不经过 HTTP / 凭据，钉住引擎层不变量：

- checkpoint：``(run_id, idempotency_key)`` 幂等、state_digest 规范摘要、
  ``prepared`` / ``invalid`` 不可 resume；
- effect：``intent → confirmed / not_applied / unknown`` 状态机，
  ``has_unknown_effect`` 阻塞恢复与完成，reconcile 放行；
- pause 在 checkpoint 边界生效；resume 起新 attempt（``attempt_no`` 递增、
  ``trigger_kind=resume``）；旧 attempt 写终态 ``stale_attempt``。
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path

import pytest

from shepherd.flow import agent_branch_store as store
from shepherd.flow import agent_run_lifecycle as lifecycle
from shepherd.flow import db as flow_db


def _fresh_db(tmp_path: Path) -> sqlite3.Connection:
    path = tmp_path / "flow.db"
    flow_db.ensure_schema(str(path))
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    conn.execute("BEGIN IMMEDIATE")
    return conn


def _commit(conn: sqlite3.Connection) -> None:
    conn.commit()
    conn.execute("BEGIN IMMEDIATE")


@pytest.fixture()
def ctx(tmp_path):
    conn = _fresh_db(tmp_path)
    try:
        yield conn
    finally:
        conn.rollback()
        conn.close()


def _running_run(conn: sqlite3.Connection, uid: str = "u1") -> tuple[dict, dict]:
    created = lifecycle.create_run(conn, viewer_uid=uid, request_id="req-1", now_ms=1000)
    run = created["run"]
    claimed = lifecycle.claim_run(
        conn, viewer_uid=uid, run_id=run["run_id"], worker_id="w1", now_ms=1100
    )
    return claimed["run"], claimed["attempt"]


def _error_code(fn, *args, **kwargs) -> str:
    with pytest.raises(lifecycle.LifecycleError) as info:
        fn(*args, **kwargs)
    return info.value.code


def test_checkpoint_state_digest_and_idempotency(ctx: sqlite3.Connection) -> None:
    run, attempt = _running_run(ctx)
    rid = run["run_id"]
    state = {"cursor": 2, "items": ["a", "b"]}
    first = lifecycle.create_checkpoint(
        ctx,
        viewer_uid="u1",
        run_id=rid,
        kind="step",
        step_key="s1",
        state=state,
        idempotency_key="idem-1",
        now_ms=1200,
    )
    cp = first["checkpoint"]
    assert first["created"] is True
    expected_digest = hashlib.sha256(
        json.dumps(state, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode(
            "utf-8"
        )
    ).hexdigest()
    assert cp["state_digest"] == expected_digest
    assert cp["status"] == "prepared"
    assert cp["attempt_id"] == attempt["attempt_id"]
    _commit(ctx)

    replay = lifecycle.create_checkpoint(
        ctx,
        viewer_uid="u1",
        run_id=rid,
        state={"ignored": True},
        idempotency_key="idem-1",
        now_ms=1300,
    )
    assert replay["created"] is False
    assert replay["checkpoint"]["checkpoint_id"] == cp["checkpoint_id"]
    assert replay["checkpoint"]["state"] == state


def test_resume_requires_verified_checkpoint_and_unknown_effect_gate(
    ctx: sqlite3.Connection,
) -> None:
    run, attempt1 = _running_run(ctx)
    rid = run["run_id"]
    cp = lifecycle.create_checkpoint(
        ctx, viewer_uid="u1", run_id=rid, step_key="s1", state={"n": 1}, now_ms=1200
    )["checkpoint"]
    _commit(ctx)

    # prepared 不可 resume；先把 run 置为 interrupted（pause 边界）
    lifecycle.pause_run(ctx, viewer_uid="u1", run_id=rid, now_ms=1300)
    boundary = lifecycle.create_checkpoint(
        ctx, viewer_uid="u1", run_id=rid, step_key="s2", now_ms=1400
    )
    assert boundary["paused"] is True
    assert boundary["run"]["status"] == "interrupted"
    _commit(ctx)

    assert (
        _error_code(
            lifecycle.resume_run,
            ctx,
            viewer_uid="u1",
            run_id=rid,
            checkpoint_id=cp["checkpoint_id"],
            now_ms=1500,
        )
        == lifecycle.CODE_CHECKPOINT_NOT_VERIFIED
    )
    lifecycle.verify_checkpoint(
        ctx, viewer_uid="u1", run_id=rid, checkpoint_id=cp["checkpoint_id"], now_ms=1500
    )
    _commit(ctx)

    # unknown effect 阻塞 resume 与完成
    lifecycle.record_effect_intent(
        ctx, viewer_uid="u1", run_id=rid, effect_key="e1", now_ms=1600
    )
    lifecycle.resolve_effect(
        ctx, viewer_uid="u1", run_id=rid, effect_key="e1", status="unknown", now_ms=1650
    )
    _commit(ctx)
    assert lifecycle.has_unknown_effect(ctx, rid) is True

    assert (
        _error_code(
            lifecycle.resume_run,
            ctx,
            viewer_uid="u1",
            run_id=rid,
            checkpoint_id=cp["checkpoint_id"],
            now_ms=1700,
        )
        == lifecycle.CODE_UNKNOWN_EFFECT
    )
    # 旧 attempt 已完成暂停收尾，旧 worker 写终态 stale_attempt
    assert (
        _error_code(
            lifecycle.finish_attempt,
            ctx,
            viewer_uid="u1",
            run_id=rid,
            attempt_id=attempt1["attempt_id"],
            status="succeeded",
            now_ms=1700,
        )
        == lifecycle.CODE_STALE_ATTEMPT
    )
    # 直接 resolve unknown 被拒
    assert (
        _error_code(
            lifecycle.resolve_effect,
            ctx,
            viewer_uid="u1",
            run_id=rid,
            effect_key="e1",
            status="confirmed",
            now_ms=1750,
        )
        == lifecycle.CODE_EFFECT_UNKNOWN_REQUIRES_RECONCILE
    )
    lifecycle.reconcile_effect(
        ctx,
        viewer_uid="u1",
        run_id=rid,
        effect_key="e1",
        status="confirmed",
        evidence_ref="ev-1",
        now_ms=1800,
    )
    _commit(ctx)
    assert lifecycle.has_unknown_effect(ctx, rid) is False

    resumed = lifecycle.resume_run(
        ctx,
        viewer_uid="u1",
        run_id=rid,
        checkpoint_id=cp["checkpoint_id"],
        worker_id="w2",
        resume_request_id="resume-1",
        now_ms=1900,
    )
    _commit(ctx)
    attempt2 = resumed["attempt"]
    assert attempt2["attempt_no"] == attempt1["attempt_no"] + 1
    assert attempt2["trigger_kind"] == "resume"
    assert attempt2["resume_from_checkpoint_id"] == cp["checkpoint_id"]
    assert attempt2["resume_request_id"] == "resume-1"
    assert resumed["run"]["status"] == "running"
    assert resumed["run"]["paused_at_ms"] is None


def test_effect_state_machine_and_idempotent_intent(ctx: sqlite3.Connection) -> None:
    run, _attempt = _running_run(ctx)
    rid = run["run_id"]
    first = lifecycle.record_effect_intent(
        ctx, viewer_uid="u1", run_id=rid, effect_key="ef", now_ms=1200
    )
    assert first["created"] is True and first["effect"]["status"] == "intent"
    _commit(ctx)
    replay = lifecycle.record_effect_intent(
        ctx, viewer_uid="u1", run_id=rid, effect_key="ef", now_ms=1250
    )
    assert replay["created"] is False
    assert replay["effect"]["effect_id"] == first["effect"]["effect_id"]

    lifecycle.resolve_effect(
        ctx, viewer_uid="u1", run_id=rid, effect_key="ef", status="not_applied", now_ms=1300
    )
    _commit(ctx)
    retry = lifecycle.record_effect_intent(
        ctx, viewer_uid="u1", run_id=rid, effect_key="ef", now_ms=1350
    )
    assert retry["retryable"] is True
    lifecycle.resolve_effect(
        ctx, viewer_uid="u1", run_id=rid, effect_key="ef", status="confirmed", now_ms=1400
    )
    _commit(ctx)
    confirmed = lifecycle.record_effect_intent(
        ctx, viewer_uid="u1", run_id=rid, effect_key="ef", now_ms=1450
    )
    assert confirmed["retryable"] is False
    assert (
        _error_code(
            lifecycle.resolve_effect,
            ctx,
            viewer_uid="u1",
            run_id=rid,
            effect_key="ef",
            status="not_applied",
            now_ms=1500,
        )
        == lifecycle.CODE_EFFECT_ALREADY_CONFIRMED
    )


def test_invalid_checkpoint_cannot_be_verified_or_resumed(ctx: sqlite3.Connection) -> None:
    run, _attempt = _running_run(ctx)
    rid = run["run_id"]
    cp = lifecycle.create_checkpoint(
        ctx, viewer_uid="u1", run_id=rid, now_ms=1200
    )["checkpoint"]
    lifecycle.invalidate_checkpoint(
        ctx, viewer_uid="u1", run_id=rid, checkpoint_id=cp["checkpoint_id"], now_ms=1300
    )
    _commit(ctx)
    assert (
        _error_code(
            lifecycle.verify_checkpoint,
            ctx,
            viewer_uid="u1",
            run_id=rid,
            checkpoint_id=cp["checkpoint_id"],
            now_ms=1400,
        )
        == lifecycle.CODE_INVALID_TRANSITION
    )
    lifecycle.pause_run(ctx, viewer_uid="u1", run_id=rid, now_ms=1500)
    lifecycle.create_checkpoint(ctx, viewer_uid="u1", run_id=rid, now_ms=1600)
    _commit(ctx)
    assert (
        _error_code(
            lifecycle.resume_run,
            ctx,
            viewer_uid="u1",
            run_id=rid,
            checkpoint_id=cp["checkpoint_id"],
            now_ms=1700,
        )
        == lifecycle.CODE_CHECKPOINT_NOT_VERIFIED
    )


def test_store_checkpoint_invalid_and_effect_lookup(ctx: sqlite3.Connection) -> None:
    run, _attempt = _running_run(ctx)
    rid = run["run_id"]
    cp = store.create_checkpoint(
        ctx, rid, status="prepared", step_key="s1", state={"k": 1}, commit=False
    )
    found = store.get_checkpoint_by_idempotency_key(ctx, rid, "")
    assert found is None
    after = store.mark_checkpoint_invalid(ctx, cp["checkpoint_id"], commit=False)
    assert after["status"] == "invalid"
    store.record_effect_intent(ctx, rid, "e1", commit=False)
    assert store.get_effect(ctx, rid, "e1")["status"] == "intent"
