"""``flow/idempotency.py`` 单测（批 0）。

覆盖验收要求：幂等重放只产生一次副作用、同 key 换 body 即冲突（
``idempotency_mismatch``）、TTL 过期可重新占用、表缺失/参数缺失降级不抛。
"""

from __future__ import annotations

import sqlite3

import _flow_foundation_db as fx
import pytest

from shepherd.flow import idempotency as idem

KEY = "idem-key-0001"
BODY = idem.hash_body({"task_id": "task-1"})


@pytest.fixture()
def db(tmp_path):
    conn = fx.make_db(tmp_path / "flow-idem.db")
    yield conn
    conn.close()


def test_first_begin_starts(db):
    outcome = idem.begin(KEY, "uid-a", "POST", "/v1/tasks/task-1/claims", BODY, conn=db)
    assert outcome.state == idem.STATE_STARTED
    assert outcome.proceed() is True


def test_finish_then_replay_returns_stored_response(db):
    idem.begin(KEY, "uid-a", "POST", "/v1/tasks/task-1/claims", BODY, conn=db)
    assert idem.finish(KEY, 201, {"claim_id": "c-1"}, subject_uid="uid-a", conn=db) is True

    replay = idem.begin(KEY, "uid-a", "POST", "/v1/tasks/task-1/claims", BODY, conn=db)
    assert replay.state == idem.STATE_REPLAY
    assert replay.replayable() is True
    assert replay.status_code == 201
    assert replay.response == {"claim_id": "c-1"}


def test_replay_five_times_has_single_side_effect(db):
    """设计 §14 验收项 2：同一幂等键重放 5 次，只产生一次副作用。"""
    side_effects = 0
    for _ in range(5):
        outcome = idem.begin(KEY, "uid-a", "POST", "/v1/tasks/task-1/claims", BODY, conn=db)
        if outcome.proceed():
            side_effects += 1
            idem.finish(KEY, 201, {"claim_id": "c-1"}, subject_uid="uid-a", conn=db)
    assert side_effects == 1
    count = db.execute(
        "SELECT COUNT(*) FROM idempotency_keys WHERE key = ?", (KEY,)
    ).fetchone()[0]
    assert count == 1


def test_second_begin_while_in_flight(db):
    idem.begin(KEY, "uid-a", "POST", "/v1/tasks/task-1/claims", BODY, conn=db)
    second = idem.begin(KEY, "uid-a", "POST", "/v1/tasks/task-1/claims", BODY, conn=db)
    assert second.state == idem.STATE_IN_PROGRESS
    assert second.proceed() is False
    assert second.http_status == 409


def test_body_hash_mismatch_is_conflict(db):
    idem.begin(KEY, "uid-a", "POST", "/v1/tasks/task-1/claims", BODY, conn=db)
    other = idem.hash_body({"task_id": "task-2"})
    outcome = idem.begin(KEY, "uid-a", "POST", "/v1/tasks/task-1/claims", other, conn=db)
    assert outcome.state == idem.STATE_MISMATCH
    assert outcome.code == "idempotency_mismatch"
    assert outcome.http_status == 409


def test_method_or_path_mismatch_is_conflict(db):
    idem.begin(KEY, "uid-a", "POST", "/v1/tasks/task-1/claims", BODY, conn=db)
    by_path = idem.begin(KEY, "uid-a", "POST", "/v1/tasks/task-2/claims", BODY, conn=db)
    assert by_path.state == idem.STATE_MISMATCH
    by_method = idem.begin(KEY, "uid-a", "PUT", "/v1/tasks/task-1/claims", BODY, conn=db)
    assert by_method.state == idem.STATE_MISMATCH


def test_scope_is_per_subject(db):
    idem.begin(KEY, "uid-a", "POST", "/v1/tasks/task-1/claims", BODY, conn=db)
    other_subject = idem.begin(KEY, "uid-b", "POST", "/v1/tasks/task-1/claims", BODY, conn=db)
    assert other_subject.state == idem.STATE_STARTED


def test_expired_key_can_be_reused(db):
    now = 1_700_000_000_000
    idem.begin(KEY, "uid-a", "POST", "/p", BODY, ttl_seconds=60, now_ms=now, conn=db)
    idem.finish(KEY, 200, {"ok": True}, subject_uid="uid-a", conn=db)

    still_valid = idem.begin(KEY, "uid-a", "POST", "/p", BODY, now_ms=now + 59_000, conn=db)
    assert still_valid.state == idem.STATE_REPLAY

    expired = idem.begin(
        KEY, "uid-a", "POST", "/p", BODY, ttl_seconds=60, now_ms=now + 61_000, conn=db
    )
    assert expired.state == idem.STATE_STARTED
    assert expired.expires_at_ms == now + 61_000 + 60_000


def test_ttl_default_is_24h(db):
    now = 1_700_000_000_000
    outcome = idem.begin(KEY, "uid-a", "POST", "/p", BODY, now_ms=now, conn=db)
    assert outcome.expires_at_ms - now == idem.TTL_SECONDS * 1000
    assert idem.TTL_SECONDS == 86_400


def test_lookup_and_purge_expired(db):
    now = 1_700_000_000_000
    assert idem.lookup(KEY, subject_uid="uid-a", conn=db) is None
    idem.begin(KEY, "uid-a", "POST", "/p", BODY, ttl_seconds=60, now_ms=now, conn=db)
    idem.finish(KEY, 202, {"token": "t"}, subject_uid="uid-a", conn=db)
    found = idem.lookup(KEY, subject_uid="uid-a", conn=db)
    assert found is not None and found.status_code == 202
    assert found.response == {"token": "t"}

    assert idem.purge_expired(now_ms=now + 1, conn=db) == 0
    assert idem.purge_expired(now_ms=now + 120_000, conn=db) == 1
    assert idem.lookup(KEY, subject_uid="uid-a", conn=db) is None


def test_finish_without_begin_returns_false(db):
    assert idem.finish("never-seen", 200, {}, subject_uid="uid-a", conn=db) is False
    assert idem.finish("", 200, {}, conn=db) is False
    assert idem.finish("k", "not-a-code", {}, conn=db) is False


def test_missing_args_are_rejected_without_raising(db):
    assert idem.begin("", "uid-a", "POST", "/p", BODY, conn=db).state == idem.STATE_INVALID
    assert idem.begin(KEY, "", "POST", "/p", BODY, conn=db).state == idem.STATE_INVALID
    assert idem.begin(KEY, "uid-a", "", "/p", BODY, conn=db).state == idem.STATE_INVALID
    assert idem.begin(KEY, "uid-a", "POST", "", BODY, conn=db).state == idem.STATE_INVALID
    assert idem.begin(KEY, "uid-a", "POST", "/p", "", conn=db).state == idem.STATE_INVALID
    assert idem.lookup("", conn=db) is None
    assert idem.purge_expired(conn=db) == 0


def test_missing_table_degrades_without_raising(tmp_path):
    conn = sqlite3.connect(str(tmp_path / "no-idem.db"))
    conn.row_factory = sqlite3.Row
    try:
        outcome = idem.begin(KEY, "uid-a", "POST", "/p", BODY, conn=conn)
        assert outcome.state == idem.STATE_UNAVAILABLE
        assert outcome.degraded is True
        assert outcome.proceed() is False
        assert idem.finish(KEY, 200, {}, subject_uid="uid-a", conn=conn) is False
        assert idem.lookup(KEY, subject_uid="uid-a", conn=conn) is None
    finally:
        conn.close()


def test_default_connection_never_creates_database(tmp_path, monkeypatch):
    missing = tmp_path / "absent" / "flow.db"
    monkeypatch.setenv("SHEPHERD_FLOW_DB_PATH", str(missing))
    outcome = idem.begin(KEY, "uid-a", "POST", "/p", BODY)
    assert outcome.state == idem.STATE_UNAVAILABLE
    assert not missing.exists(), "批 0 不得创建数据库文件"


def test_hash_body_is_order_independent_and_stable():
    a = idem.hash_body({"b": 2, "a": 1})
    b = idem.hash_body({"a": 1, "b": 2})
    assert a == b
    assert a != idem.hash_body({"a": 1, "b": 3})
    assert len(a) == 64
    assert idem.hash_body("") == idem.hash_body(None)
    assert idem.hash_body(b"raw") == idem.hash_body("raw")
