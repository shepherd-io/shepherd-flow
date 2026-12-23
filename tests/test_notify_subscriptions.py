"""通知桥消费显式事件订阅（0.5.0 · #317 4C）+ #313 字段映射（定向测试）。

覆盖：显式订阅匹配投递、event_types glob、filters、无 Flute 绑定永久跳过、
paused 不投递且恢复追平、epoch reset 不重放、新订阅不从 0 重放、多订阅独立游标与
失败隔离、msg_id 幂等、wake 被忽略、无 event_subscriptions 表旧库兼容、
三条映射修复、``notify status`` 的 subscriptions 字段。
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from shepherd.notify.bridge import BridgeConfig, _recipient, run_once, subscription_msg_id


class _Flute(BaseHTTPRequestHandler):
    received: list[dict] = []
    codes: list[int] = []  # 逐条指定状态码（用完后回落到成功）

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(length) or b"{}")
        _Flute.received.append({"path": self.path, "body": body,
                                "auth": self.headers.get("Authorization", "")})
        code = _Flute.codes.pop(0) if _Flute.codes else 0
        if code:
            payload = json.dumps({"code": "invalid", "message": "测试"}).encode()
            self.send_response(code)
        else:
            payload = json.dumps({"id": "m-1", "status": "pending"}).encode()
            self.send_response(201)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *args):
        return


@pytest.fixture()
def flute():
    _Flute.received = []
    _Flute.codes = []
    httpd = HTTPServer(("127.0.0.1", 0), _Flute)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{httpd.server_port}"
    httpd.shutdown()


# ── 装置 ────────────────────────────────────────────────────────────────────


def _ev(eid, action, payload=None, *, actor="HUMAN-1", project="P-1",
        resource_type="task", resource_id="T-1", occurred_at_ms=None):
    return {"id": eid, "action": action, "payload": payload or {}, "actor": actor,
            "project": project, "resource_type": resource_type, "resource_id": resource_id,
            "occurred_at_ms": occurred_at_ms if occurred_at_ms is not None else 1_700_000_000_000 + eid}


def _created_event(eid, sub_id, *, mode="notify", epoch=1, project="P-1"):
    return _ev(eid, "subscription.created",
               {"subscriber_uid": "AGENT-1", "mode": mode, "state": "active", "epoch": epoch,
                "event_types": ["task.dispatched"], "filters": {}},
               resource_type="subscription", resource_id=sub_id, project=project)


def _sub(sid="sub-1", *, project="P-1", subscriber="AGENT-1", event_types=("task.dispatched",),
         filters=None, mode="notify", state="active", epoch=1, created_at_ms=1000):
    return {"id": sid, "project_id": project, "subscriber_uid": subscriber,
            "event_types": json.dumps(list(event_types)),
            "filters_json": json.dumps(filters or {}, ensure_ascii=False),
            "mode": mode, "state": state, "epoch": epoch,
            "created_by": "HUMAN-1", "created_at_ms": created_at_ms,
            "updated_at_ms": created_at_ms}


_SUB_SCHEMA = """
CREATE TABLE event_subscriptions (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL,
    subscriber_uid TEXT NOT NULL,
    event_types TEXT NOT NULL,
    filters_json TEXT NOT NULL DEFAULT '{}',
    mode TEXT NOT NULL DEFAULT 'notify',
    state TEXT NOT NULL DEFAULT 'active',
    epoch INTEGER NOT NULL DEFAULT 1,
    created_by TEXT NOT NULL,
    created_at_ms INTEGER NOT NULL,
    updated_at_ms INTEGER NOT NULL
);
"""


def _add_event(conn, ev):
    conn.execute(
        "INSERT INTO domain_events(id, occurred_at_ms, actor_uid, action, resource_type,"
        " resource_id, project_id, payload_json) VALUES (?,?,?,?,?,?,?,?)",
        (ev["id"], ev["occurred_at_ms"], ev["actor"], ev["action"], ev["resource_type"],
         ev["resource_id"], ev["project"],
         json.dumps(ev["payload"], ensure_ascii=False)),
    )


def _add_sub(conn, sub):
    conn.execute(
        "INSERT INTO event_subscriptions (id, project_id, subscriber_uid, event_types,"
        " filters_json, mode, state, epoch, created_by, created_at_ms, updated_at_ms)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (sub["id"], sub["project_id"], sub["subscriber_uid"], sub["event_types"],
         sub["filters_json"], sub["mode"], sub["state"], sub["epoch"], sub["created_by"],
         sub["created_at_ms"], sub["updated_at_ms"]),
    )


def _flow_db(path, *, events=(), subscriptions=(), with_subscription_table=True):
    conn = sqlite3.connect(str(path))
    conn.executescript(
        """
        CREATE TABLE domain_events (
            id INTEGER PRIMARY KEY, occurred_at_ms INTEGER, actor_uid TEXT, actor_agent TEXT,
            on_behalf TEXT, action TEXT, resource_type TEXT, resource_id TEXT, project_id TEXT,
            before_rev INTEGER, after_rev INTEGER, fence INTEGER, request_id TEXT,
            idempotency_key TEXT, payload_json TEXT);
        CREATE TABLE flow_tasks (id TEXT PRIMARY KEY, assignee TEXT, issue_id TEXT);
        CREATE TABLE issues (id TEXT PRIMARY KEY, owner TEXT);
        """
    )
    if with_subscription_table:
        conn.executescript(_SUB_SCHEMA)
    conn.execute("INSERT INTO issues VALUES ('S-1','OWNER-1')")
    conn.execute("INSERT INTO flow_tasks VALUES ('T-1','AGENT-1','S-1')")
    for ev in events:
        _add_event(conn, ev)
    for sub in subscriptions:
        _add_sub(conn, sub)
    conn.commit()
    conn.close()
    return str(path)


def _identity_db(path, rows):
    conn = sqlite3.connect(str(path))
    conn.executescript(
        """
        CREATE TABLE identities (uid TEXT PRIMARY KEY, kind TEXT, handle TEXT, display_name TEXT,
            status TEXT, framework TEXT, created_at TEXT, updated_at TEXT);
        CREATE TABLE account_bindings (uid TEXT, channel TEXT, claim TEXT, external_id TEXT,
            scope TEXT, label TEXT, created_at TEXT, created_by TEXT, revoked_at TEXT,
            revoked_by TEXT);
        """
    )
    for uid, external in rows:
        conn.execute("INSERT INTO identities VALUES (?,?,?,?,?,?,?,?)",
                     (uid, "agent", "h", "d", "active", "flute", "now", "now"))
        conn.execute("INSERT INTO account_bindings (uid, channel, claim, external_id, created_at)"
                     " VALUES (?, 'flute', 'default', ?, 'now')", (uid, external))
    conn.commit()
    conn.close()
    return str(path)


def _cfg(tmp_path, flute, *, flow, identities=(("AGENT-1", "FLUTE-1"),), dry_run=False):
    ident = _identity_db(tmp_path / "identity.db", identities)
    return BridgeConfig(flow_db=flow, identity_db=ident, flute_url=flute, flute_token="tok",
                        state_db=str(tmp_path / "notify.db"), dry_run=dry_run)


def _cursor_row(cfg, sid):
    conn = sqlite3.connect(cfg.state_db)
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute(
            "SELECT * FROM subscription_cursors WHERE subscription_id=?", (sid,)).fetchone()
    finally:
        conn.close()


def _count(cfg, sql, params=()):
    conn = sqlite3.connect(cfg.state_db)
    try:
        return conn.execute(sql, params).fetchone()[0]
    finally:
        conn.close()


def _exec(cfg, sql, params=()):
    conn = sqlite3.connect(cfg.state_db)
    try:
        conn.execute(sql, params)
        conn.commit()
    finally:
        conn.close()


def _exec_flow(cfg, sql, params=()):
    conn = sqlite3.connect(cfg.flow_db)
    try:
        conn.execute(sql, params)
        conn.commit()
    finally:
        conn.close()


# ── 显式订阅匹配 / glob / filters ────────────────────────────────────────────


def test_explicit_subscription_matches_and_delivers(tmp_path, flute):
    """显式订阅模式：只投匹配的订阅，内置 5 条规则不再跑（同项目）。"""
    flow = _flow_db(tmp_path / "flow.db", events=[
        _created_event(1, "sub-1"),
        _ev(2, "task.dispatched", {"to_uid": "AGENT-9", "from_uid": "HUMAN-1"}),
        _ev(3, "story.advanced", {"story_id": "S-1"}, resource_type="story", resource_id="S-1"),
        _ev(4, "task.reassigned", {"to_uid": "AGENT-9", "from_uid": "HUMAN-1"}),
    ], subscriptions=[_sub("sub-1", event_types=["task.dispatched"])])
    cfg = _cfg(tmp_path, flute, flow=flow)
    report = run_once(cfg)
    assert report.sent == 1 and report.failed == 0 and report.permanent == 0
    assert len(_Flute.received) == 1
    msg = _Flute.received[0]
    assert msg["body"]["to"] == "FLUTE-1"  # 订户自己的牧笛身份，不是内置规则的 assignee
    assert len(msg["body"]["msg_id"]) == 26
    payload = json.loads(msg["body"]["content"])
    assert payload["event"] == "task.dispatched" and payload["event_id"] == 2
    row = _cursor_row(cfg, "sub-1")
    assert (row["project_id"], int(row["epoch"]), int(row["cursor_event_id"])) == ("P-1", 1, 4)
    assert _count(cfg, "SELECT COUNT(*) FROM subscription_sent WHERE subscription_id='sub-1'") == 1
    # 内置模式没有替这个项目发任何事（否则会发给 AGENT-9）
    assert _count(cfg, "SELECT COUNT(*) FROM sent_events") == 0


def test_event_types_glob_matches_actions(tmp_path, flute):
    flow = _flow_db(tmp_path / "flow.db", events=[
        _created_event(1, "sub-1"),
        _ev(2, "task.dispatched", {"to_uid": "AGENT-1"}),
        _ev(3, "task.reassigned", {"to_uid": "AGENT-1"}),
        _ev(4, "story.advanced", {}, resource_type="story", resource_id="S-1"),
    ], subscriptions=[_sub("sub-1", event_types=["task.*"])])
    cfg = _cfg(tmp_path, flute, flow=flow)
    report = run_once(cfg)
    assert report.sent == 2
    sent_events = [json.loads(m["body"]["content"])["event_id"] for m in _Flute.received]
    assert sent_events == [2, 3]
    assert int(_cursor_row(cfg, "sub-1")["cursor_event_id"]) == 4


def test_filters_match_resource_types_and_payload(tmp_path, flute):
    flow = _flow_db(tmp_path / "flow.db", events=[
        _created_event(1, "sub-1"),
        _ev(2, "task.dispatched", {"severity": "urgent"}),
        _ev(3, "task.dispatched", {"severity": "normal"}),
        _ev(4, "story.advanced", {"severity": "urgent"}, resource_type="story", resource_id="S-1"),
        _ev(5, "task.reassigned", {"severity": "urgent"}),
    ], subscriptions=[_sub(
        "sub-1", event_types=["task.*", "story.*"],
        filters={"resource_types": ["task"], "payload": {"severity": "urgent"}},
    )])
    cfg = _cfg(tmp_path, flute, flow=flow)
    report = run_once(cfg)
    assert report.sent == 2
    assert [json.loads(m["body"]["content"])["event_id"] for m in _Flute.received] == [2, 5]


# ── 无 Flute 绑定：永久跳过，不堵后续 ────────────────────────────────────────


def test_missing_flute_binding_is_permanent_skip_and_advances(tmp_path, flute):
    flow = _flow_db(tmp_path / "flow.db", events=[
        _created_event(1, "sub-1"),
        _ev(2, "task.dispatched", {"to_uid": "GHOST-1"}),
        _ev(3, "task.dispatched", {"to_uid": "GHOST-1"}),
    ], subscriptions=[_sub("sub-1", subscriber="GHOST-1")])
    cfg = _cfg(tmp_path, flute, flow=flow)  # identity db 里没有 GHOST-1
    report = run_once(cfg)
    assert report.sent == 0 and report.permanent == 2 and report.failed == 0
    assert _Flute.received == []
    assert int(_cursor_row(cfg, "sub-1")["cursor_event_id"]) == 3
    assert _count(cfg, "SELECT COUNT(*) FROM subscription_skipped"
                       " WHERE subscription_id='sub-1' AND reason='no_flute_binding'") == 2

    again = run_once(cfg)
    assert again.permanent == 0 and again.sent == 0  # 游标已推进，不再回头重试


# ── paused：不投递、游标不动；恢复后追平 ────────────────────────────────────


def test_paused_does_not_deliver_and_resume_catches_up(tmp_path, flute):
    flow = _flow_db(tmp_path / "flow.db", events=[
        _created_event(1, "sub-1"),
        _ev(2, "task.dispatched", {"to_uid": "AGENT-1"}),
    ], subscriptions=[_sub("sub-1", state="paused")])
    cfg = _cfg(tmp_path, flute, flow=flow)

    paused = run_once(cfg)
    assert paused.sent == 0 and _Flute.received == []
    row = _cursor_row(cfg, "sub-1")
    assert row["epoch"] == 1 and int(row["cursor_event_id"]) == 1  # 游标初始化后不动

    _exec_flow(cfg, "INSERT INTO domain_events(id, occurred_at_ms, actor_uid, action,"
                    " resource_type, resource_id, project_id, payload_json) VALUES (?,?,?,?,?,?,?,?)",
               (3, 1_700_000_000_003, "HUMAN-1", "task.dispatched", "task", "T-1", "P-1",
                json.dumps({"to_uid": "AGENT-1"})))
    assert run_once(cfg).sent == 0
    assert int(_cursor_row(cfg, "sub-1")["cursor_event_id"]) == 1

    _exec_flow(cfg, "UPDATE event_subscriptions SET state='active' WHERE id='sub-1'")
    _exec_flow(cfg, "INSERT INTO domain_events(id, occurred_at_ms, actor_uid, action,"
                    " resource_type, resource_id, project_id, payload_json) VALUES (?,?,?,?,?,?,?,?)",
               (4, 1_700_000_000_004, "HUMAN-1", "task.dispatched", "task", "T-1", "P-1",
                json.dumps({"to_uid": "AGENT-1"})))
    resumed = run_once(cfg)
    assert resumed.sent == 3
    assert [json.loads(m["body"]["content"])["event_id"] for m in _Flute.received] == [2, 3, 4]
    assert int(_cursor_row(cfg, "sub-1")["cursor_event_id"]) == 4


# ── epoch 变化：从 after_event_id 重置，不重放 reset 前事件 ──────────────────


def test_epoch_reset_does_not_replay_events_before_reset(tmp_path, flute):
    flow = _flow_db(tmp_path / "flow.db", events=[
        _created_event(1, "sub-1", epoch=1),
    ], subscriptions=[_sub("sub-1", epoch=1)])
    cfg = _cfg(tmp_path, flute, flow=flow)
    assert run_once(cfg).sent == 0
    assert (int(_cursor_row(cfg, "sub-1")["epoch"]),
            int(_cursor_row(cfg, "sub-1")["cursor_event_id"])) == (1, 1)

    # 桥离线期间来了两条匹配事件，随后订阅被 reset（epoch 1 → 2）
    for eid in (2, 3):
        _exec_flow(cfg, "INSERT INTO domain_events(id, occurred_at_ms, actor_uid, action,"
                        " resource_type, resource_id, project_id, payload_json)"
                        " VALUES (?,?,?,?,?,?,?,?)",
                   (eid, 1_700_000_000_000 + eid, "HUMAN-1", "task.dispatched", "task", "T-1",
                    "P-1", json.dumps({"to_uid": "AGENT-1"})))
    _exec_flow(cfg, "UPDATE event_subscriptions SET epoch=2 WHERE id='sub-1'")
    _add_reset = ("INSERT INTO domain_events(id, occurred_at_ms, actor_uid, action, resource_type,"
                  " resource_id, project_id, payload_json) VALUES (?,?,?,?,?,?,?,?)")
    _exec_flow(cfg, _add_reset,
               (4, 1_700_000_000_004, "HUMAN-1", "subscription.cursor_reset", "subscription",
                "sub-1", "P-1", json.dumps({"epoch": 2, "after_event_id": 3})))
    _exec_flow(cfg, _add_reset,
               (5, 1_700_000_000_005, "HUMAN-1", "task.dispatched", "task", "T-1", "P-1",
                json.dumps({"to_uid": "AGENT-1"})))

    report = run_once(cfg)
    assert report.sent == 1
    assert [json.loads(m["body"]["content"])["event_id"] for m in _Flute.received] == [5]
    row = _cursor_row(cfg, "sub-1")
    assert int(row["epoch"]) == 2 and int(row["cursor_event_id"]) == 5


# ── 新订阅首次看到：不从 0 重放历史 ──────────────────────────────────────────


def test_new_subscription_does_not_replay_history(tmp_path, flute):
    flow = _flow_db(tmp_path / "flow.db", events=[
        _ev(1, "task.dispatched", {"to_uid": "AGENT-1"}),
        _ev(2, "task.dispatched", {"to_uid": "AGENT-1"}),
        _ev(3, "task.dispatched", {"to_uid": "AGENT-1"}),
        _created_event(4, "sub-1"),
        _ev(5, "task.dispatched", {"to_uid": "AGENT-1"}),
    ], subscriptions=[_sub("sub-1")])
    cfg = _cfg(tmp_path, flute, flow=flow)
    report = run_once(cfg)
    assert report.sent == 1
    assert [json.loads(m["body"]["content"])["event_id"] for m in _Flute.received] == [5]
    assert int(_cursor_row(cfg, "sub-1")["cursor_event_id"]) == 5


def test_cursor_falls_back_to_project_head_at_created_at(tmp_path, flute):
    """找不到 subscription.created 事件时用 created_at_ms 时刻的项目水位，不从 0 重放。"""
    flow = _flow_db(tmp_path / "flow.db", events=[
        _ev(1, "task.dispatched", {"to_uid": "AGENT-1"}, occurred_at_ms=100),
        _ev(2, "task.dispatched", {"to_uid": "AGENT-1"}, occurred_at_ms=200),
        _ev(3, "task.dispatched", {"to_uid": "AGENT-1"}, occurred_at_ms=300),
    ], subscriptions=[_sub("sub-1", created_at_ms=250)])
    cfg = _cfg(tmp_path, flute, flow=flow)
    report = run_once(cfg)
    assert report.sent == 1
    assert [json.loads(m["body"]["content"])["event_id"] for m in _Flute.received] == [3]
    assert int(_cursor_row(cfg, "sub-1")["cursor_event_id"]) == 3


# ── 多订阅独立游标 + 失败隔离 ────────────────────────────────────────────────


def test_subscriptions_are_independent_on_cursor_and_failure(tmp_path, flute):
    flow = _flow_db(tmp_path / "flow.db", events=[
        _created_event(1, "sub-a"),
        _created_event(2, "sub-b"),
        _ev(3, "task.dispatched", {"to_uid": "AGENT-1"}),
    ], subscriptions=[_sub("sub-a"), _sub("sub-b", subscriber="AGENT-2")])
    cfg = _cfg(tmp_path, flute, flow=flow,
               identities=(("AGENT-1", "FLUTE-1"), ("AGENT-2", "FLUTE-2")))

    _Flute.codes = [503]  # sub-a 的第一条瞬时失败；sub-b 照常投递
    first = run_once(cfg)
    assert first.failed == 1 and first.sent == 1
    assert int(_cursor_row(cfg, "sub-a")["cursor_event_id"]) == 2  # 未推进
    assert int(_cursor_row(cfg, "sub-b")["cursor_event_id"]) == 3  # 已投递推进
    assert [m["body"]["to"] for m in _Flute.received] == ["FLUTE-1", "FLUTE-2"]

    second = run_once(cfg)
    assert second.sent == 1 and second.failed == 0
    assert int(_cursor_row(cfg, "sub-a")["cursor_event_id"]) == 3
    assert len(_Flute.received) == 3
    assert _Flute.received[-1]["body"]["to"] == "FLUTE-1"


# ── msg_id 幂等 ───────────────────────────────────────────────────────────────


def test_msg_id_is_deterministic_across_retries(tmp_path, flute):
    flow = _flow_db(tmp_path / "flow.db", events=[
        _created_event(1, "sub-1"),
        _ev(2, "task.dispatched", {"to_uid": "AGENT-1"}, occurred_at_ms=1_700_000_000_002),
    ], subscriptions=[_sub("sub-1")])
    cfg = _cfg(tmp_path, flute, flow=flow)
    _Flute.codes = [503]
    assert run_once(cfg).failed == 1
    assert run_once(cfg).sent == 1

    ids = [m["body"]["msg_id"] for m in _Flute.received]
    assert len(ids) == 2 and ids[0] == ids[1]
    assert ids[0] == subscription_msg_id("sub-1", 2, 1_700_000_000_002)
    assert len(ids[0]) == 26


def test_sent_record_prevents_duplicate_post_after_cursor_rewind(tmp_path, flute):
    flow = _flow_db(tmp_path / "flow.db", events=[
        _created_event(1, "sub-1"),
        _ev(2, "task.dispatched", {"to_uid": "AGENT-1"}),
    ], subscriptions=[_sub("sub-1")])
    cfg = _cfg(tmp_path, flute, flow=flow)
    assert run_once(cfg).sent == 1
    row = _cursor_row(cfg, "sub-1")
    assert _count(cfg, "SELECT COUNT(*) FROM subscription_sent"
                       " WHERE subscription_id='sub-1' AND event_id=2"
                       " AND msg_id=?",
                  (subscription_msg_id("sub-1", 2, 1_700_000_000_002),)) == 1
    assert row["cursor_event_id"] == 2

    _exec(cfg, "UPDATE subscription_cursors SET cursor_event_id=1 WHERE subscription_id='sub-1'")
    again = run_once(cfg)
    assert again.sent == 0
    assert len(_Flute.received) == 1
    assert int(_cursor_row(cfg, "sub-1")["cursor_event_id"]) == 2


# ── 项目级模式隔离：显式项目 / 内置项目互不影响 ───────────────────────────────


def test_explicit_project_isolated_from_builtin_project(tmp_path, flute):
    flow = _flow_db(tmp_path / "flow.db", events=[
        _created_event(1, "sub-1", project="P-1"),
        _ev(2, "task.dispatched", {"to_uid": "AGENT-1", "from_uid": "HUMAN-1"}, project="P-1"),
        _ev(3, "task.dispatched", {"to_uid": "AGENT-2", "from_uid": "HUMAN-1"}, project="P-2"),
    ], subscriptions=[_sub("sub-1", project="P-1")])
    cfg = _cfg(tmp_path, flute, flow=flow,
               identities=(("AGENT-1", "FLUTE-1"), ("AGENT-2", "FLUTE-2")))
    report = run_once(cfg)
    assert report.sent == 2
    assert sorted(m["body"]["to"] for m in _Flute.received) == ["FLUTE-1", "FLUTE-2"]
    assert int(_cursor_row(cfg, "sub-1")["cursor_event_id"]) == 2  # 只看 P-1 的事件
    assert _count(cfg, "SELECT COUNT(*) FROM sent_events") == 1  # 内置只发了 P-2 那条


def test_deleted_subscription_stops_delivery_but_keeps_history(tmp_path, flute):
    flow = _flow_db(tmp_path / "flow.db", events=[
        _created_event(1, "sub-1"),
        _created_event(2, "sub-2"),
        _ev(3, "task.dispatched", {"to_uid": "AGENT-1"}),
    ], subscriptions=[_sub("sub-1"), _sub("sub-2", subscriber="AGENT-2")])
    cfg = _cfg(tmp_path, flute, flow=flow,
               identities=(("AGENT-1", "FLUTE-1"), ("AGENT-2", "FLUTE-2")))
    assert run_once(cfg).sent == 2
    assert len(_Flute.received) == 2

    _exec_flow(cfg, "DELETE FROM event_subscriptions WHERE id='sub-1'")
    _exec_flow(cfg, "INSERT INTO domain_events(id, occurred_at_ms, actor_uid, action,"
                    " resource_type, resource_id, project_id, payload_json)"
                    " VALUES (?,?,?,?,?,?,?,?)",
               (4, 1_700_000_000_004, "HUMAN-1", "task.dispatched", "task", "T-1", "P-1",
                json.dumps({"to_uid": "AGENT-1"})))

    report = run_once(cfg)
    assert report.sent == 1
    assert [m["body"]["to"] for m in _Flute.received] == ["FLUTE-1", "FLUTE-2", "FLUTE-2"]
    # 已删订阅的游标行与历史 sent 记录保留（不再投递而已）
    assert _cursor_row(cfg, "sub-1") is not None
    assert _count(cfg, "SELECT COUNT(*) FROM subscription_sent"
                       " WHERE subscription_id='sub-1'") == 1


# ── wake 被忽略 ───────────────────────────────────────────────────────────────


def test_wake_subscription_is_ignored_by_notify_bridge(tmp_path, flute):
    """wake 订阅让项目进入显式模式，但通知桥完全不碰它：不投递、不建游标。"""
    flow = _flow_db(tmp_path / "flow.db", events=[
        _created_event(1, "sub-wake", mode="wake"),
        _ev(2, "task.dispatched", {"to_uid": "AGENT-1"}),
    ], subscriptions=[_sub("sub-wake", mode="wake")])
    cfg = _cfg(tmp_path, flute, flow=flow)
    report = run_once(cfg)
    assert report.sent == 0 and _Flute.received == []
    assert _count(cfg, "SELECT COUNT(*) FROM subscription_cursors") == 0
    assert _count(cfg, "SELECT COUNT(*) FROM sent_events") == 0  # 内置规则也没跑


# ── 旧库兼容：没有 event_subscriptions 表 ────────────────────────────────────


def test_legacy_flow_db_without_event_subscriptions_table(tmp_path, flute):
    flow = _flow_db(tmp_path / "flow.db", events=[
        _ev(1, "task.dispatched", {"to_uid": "AGENT-1", "from_uid": "HUMAN-1"}),
    ], with_subscription_table=False)
    cfg = _cfg(tmp_path, flute, flow=flow)
    report = run_once(cfg)
    assert report.sent == 1  # 内置模式照旧
    assert _Flute.received[0]["body"]["to"] == "FLUTE-1"
    assert _count(cfg, "SELECT COUNT(*) FROM subscription_cursors") == 0


def test_legacy_domain_events_without_project_column(tmp_path, flute):
    """最老的测试库形状（无 project_id 列）：内置模式照旧，不报错。"""
    conn = sqlite3.connect(str(tmp_path / "flow.db"))
    conn.executescript(
        """
        CREATE TABLE domain_events (
            id INTEGER PRIMARY KEY, occurred_at_ms INTEGER, actor_uid TEXT, action TEXT,
            resource_type TEXT, resource_id TEXT, payload_json TEXT);
        CREATE TABLE flow_tasks (id TEXT PRIMARY KEY, assignee TEXT, issue_id TEXT);
        CREATE TABLE issues (id TEXT PRIMARY KEY, owner TEXT);
        """
    )
    conn.execute("INSERT INTO issues VALUES ('S-1','OWNER-1')")
    conn.execute("INSERT INTO flow_tasks VALUES ('T-1','AGENT-1','S-1')")
    conn.execute(
        "INSERT INTO domain_events(id, occurred_at_ms, actor_uid, action, resource_type,"
        " resource_id, payload_json) VALUES (1, 1000, 'HUMAN-1', 'task.dispatched', 'task',"
        " 'T-1', ?)",
        (json.dumps({"to_uid": "AGENT-1"}),),
    )
    conn.commit()
    conn.close()
    cfg = _cfg(tmp_path, flute, flow=str(tmp_path / "flow.db"))
    report = run_once(cfg)
    assert report.sent == 1 and _Flute.received[0]["body"]["to"] == "FLUTE-1"


# ── #313 三条映射修复（真实 payload 键形状）──────────────────────────────────


def test_recipient_mapping_fixes_resolve_real_payload_keys(tmp_path):
    flow = _flow_db(tmp_path / "flow.db", events=[
        _ev(1, "claim.expired", {"claim_id": "c-1", "expired_uid": "AGENT-1"}),
        _ev(2, "delivery.submitted", {"task_id": "T-1"},
            resource_type="delivery", resource_id="dlv-1"),
        _ev(3, "acceptance.decided", {"task_id": "T-1", "verdict": "accepted"},
            resource_type="delivery", resource_id="dlv-1"),
        _ev(4, "delivery.submitted", {}, resource_type="delivery", resource_id="dlv-1"),
    ])
    conn = sqlite3.connect(flow)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute("SELECT * FROM domain_events ORDER BY id").fetchall()
        # claim.expired 读 expired_uid（不是 holder_uid）；旧键仍兼容
        assert _recipient(rows[0], {"claim_id": "c-1", "expired_uid": "AGENT-1"}, conn) == "AGENT-1"
        assert _recipient(rows[0], {"claim_id": "c-1", "holder_uid": "AGENT-1"}, conn) == "AGENT-1"
        # delivery.submitted 用 payload task_id 找任务（不是拿 delivery id 当 task id）
        assert _recipient(rows[1], {"task_id": "T-1"}, conn) == "OWNER-1"
        assert _recipient(rows[3], {}, conn) == ""
        # acceptance.decided 用 payload task_id 找任务再取 assignee
        assert _recipient(rows[2], {"task_id": "T-1"}, conn) == "AGENT-1"
    finally:
        conn.close()


# ── status 追加 subscriptions ────────────────────────────────────────────────


def test_status_json_appends_subscription_cursors(tmp_path, flute, monkeypatch, capsys):
    from shepherd.notify.__main__ import main as notify_main

    flow = _flow_db(tmp_path / "flow.db", events=[
        _created_event(1, "sub-1"),
        _ev(2, "task.dispatched", {"to_uid": "AGENT-1"}),
    ], subscriptions=[_sub("sub-1")])
    ident = _identity_db(tmp_path / "identity.db", [("AGENT-1", "FLUTE-1")])
    cfg_path = tmp_path / "notify.json"
    cfg_path.write_text(json.dumps({
        "flute_url": flute, "flute_token": "tok",
        "state_db": str(tmp_path / "notify.db"),
    }), encoding="utf-8")
    monkeypatch.setenv("SHEPHERD_FLOW_DB_PATH", flow)
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", ident)
    monkeypatch.setenv("SHEPHERD_NOTIFY_CONFIG", str(cfg_path))

    assert notify_main(["once"]) == 0
    capsys.readouterr()
    assert notify_main(["status"]) == 0
    status = json.loads(capsys.readouterr().out)
    assert status["subscriptions"] == [
        {"subscription_id": "sub-1", "project_id": "P-1", "epoch": 1, "cursor": 2}
    ]
    # 旧字段保留
    for key in ("state_db", "cursor", "sent", "failed", "permanent", "oldest_failure_ms"):
        assert key in status
    assert os.path.isfile(cfg_path)
