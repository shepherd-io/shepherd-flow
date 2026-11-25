"""``flow/events.py`` 单测（批 0）。

覆盖：追加写、``after`` 增量读回、只增语义（UPDATE/DELETE 被触发器拒），
以及「表不存在时降级不抛、不创建库」。
"""

from __future__ import annotations

import sqlite3

import _flow_foundation_db as fx
import pytest

from shepherd.flow import events


@pytest.fixture()
def db(tmp_path):
    conn = fx.make_db(tmp_path / "flow-events.db")
    yield conn
    conn.close()


def _ev(action="story.claim", rid="story-1", rtype="story", **kwargs):
    return events.DomainEvent(
        action=action, resource_type=rtype, resource_id=rid, **kwargs
    )


def test_append_returns_increasing_id(db):
    first = events.append(_ev(), conn=db)
    second = events.append(_ev(action="story.complete"), conn=db)
    assert isinstance(first, int) and first > 0
    assert second > first


def test_roundtrip_fields_and_payload(db):
    events.append(
        events.DomainEvent(
            action="task.claim",
            resource_type="task",
            resource_id="task-1",
            actor_uid="uid-a",
            actor_agent="agent-a",
            on_behalf="human-1",
            project_id="prj-1",
            before_rev=3,
            after_rev=4,
            fence=7,
            request_id="req-1",
            idempotency_key="idem-1",
            payload={"branch": "task/task-1/r-run-1", "n": 2},
            occurred_at_ms=1_700_000_000_123,
        ),
        conn=db,
    )
    (event,) = events.list_after(0, conn=db)
    assert event.action == "task.claim"
    assert event.actor_uid == "uid-a"
    assert event.on_behalf == "human-1"
    assert event.before_rev == 3 and event.after_rev == 4
    assert event.fence == 7
    assert event.idempotency_key == "idem-1"
    assert event.payload == {"branch": "task/task-1/r-run-1", "n": 2}
    assert event.occurred_at_ms == 1_700_000_000_123


def test_occurred_at_defaults_to_now(db):
    assert events.append(_ev(), conn=db)
    (event,) = events.list_after(0, conn=db)
    assert event.occurred_at_ms > 1_600_000_000_000


def test_incremental_read_after_cursor(db):
    ids = [events.append(_ev(rid=f"story-{i}"), conn=db) for i in range(3)]
    rest = events.list_after(ids[0], conn=db)
    assert [e.id for e in rest] == ids[1:]
    assert events.list_after(ids[-1], conn=db) == []


def test_filter_by_resource(db):
    events.append(_ev(rid="story-1"), conn=db)
    events.append(_ev(action="task.deliver", rid="task-1", rtype="task"), conn=db)
    only_story = events.list_after(0, resource_type="story", conn=db)
    assert [e.resource_id for e in only_story] == ["story-1"]
    only_task = events.list_after(0, resource_type="task", resource_id="task-1", conn=db)
    assert [e.action for e in only_task] == ["task.deliver"]


def test_limit_clamped_and_applied(db):
    for i in range(5):
        events.append(_ev(rid=f"story-{i}"), conn=db)
    assert len(events.list_after(0, limit=2, conn=db)) == 2
    assert len(events.list_after(0, limit=10_000, conn=db)) == 5
    assert len(events.list_after(0, limit="bad", conn=db)) == 5


def test_latest_id_watermark(db):
    assert events.latest_id(conn=db) == 0
    last = events.append(_ev(), conn=db)
    assert events.latest_id(conn=db) == last


def test_append_only_update_and_delete_are_rejected(db):
    assert events.append(_ev(), conn=db)
    db.commit()  # 调用方持有事务边界（模块不替外部连接 commit）
    with pytest.raises(sqlite3.IntegrityError):
        db.execute("UPDATE domain_events SET action = 'tampered'")
    db.rollback()
    with pytest.raises(sqlite3.IntegrityError):
        db.execute("DELETE FROM domain_events")
    db.rollback()
    assert len(events.list_after(0, conn=db)) == 1


def test_missing_required_fields_returns_none(db):
    assert events.append({}, conn=db) is None
    assert events.append({"action": "x", "resource_type": "story"}, conn=db) is None
    assert events.append({"action": "x", "resource_type": "story", "resource_id": ""}, conn=db) is None
    assert events.append("not-an-event", conn=db) is None  # type: ignore[arg-type]
    assert events.list_after(0, conn=db) == []


def test_missing_table_degrades_without_raising(tmp_path):
    conn = sqlite3.connect(str(tmp_path / "no-events.db"))
    conn.row_factory = sqlite3.Row
    try:
        assert events.append(_ev(), conn=conn) is None
        assert events.list_after(0, conn=conn) == []
        assert events.latest_id(conn=conn) == 0
    finally:
        conn.close()


def test_default_connection_never_creates_database(tmp_path, monkeypatch):
    """默认连接必须只打开**已存在**的库 —— 不存在就降级，不能凭空建库。"""
    missing = tmp_path / "absent" / "flow.db"
    monkeypatch.setenv("SHEPHERD_FLOW_DB_PATH", str(missing))
    assert events.append(_ev()) is None
    assert events.list_after(0) == []
    assert not missing.exists(), "批 0 不得创建数据库文件"


def test_event_to_dict_is_json_friendly(db):
    events.append(_ev(payload={"k": "值"}), conn=db)
    (event,) = events.list_after(0, conn=db)
    data = event.to_dict()
    assert data["action"] == "story.claim"
    assert data["payload"] == {"k": "值"}
