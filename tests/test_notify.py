"""通知桥测试：事件 → 牧笛（假 HTTP）、映射缺失跳过、失败不推进游标。"""

from __future__ import annotations

import json
import sqlite3
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from shepherd.notify.bridge import BridgeConfig, run_once


class _Flute(BaseHTTPRequestHandler):
    received: list[dict] = []
    fail = False
    codes: list[int] = []  # 逐条指定状态码（用完后回落到成功）

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(length) or b"{}")
        _Flute.received.append({"path": self.path, "body": body,
                                "auth": self.headers.get("Authorization", "")})
        code = _Flute.codes.pop(0) if _Flute.codes else 0
        if _Flute.fail or code:
            self.send_response(code or 503)
            payload = json.dumps({"code": "invalid", "message": "测试"}).encode()
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            return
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
    _Flute.fail = False
    _Flute.codes = []
    httpd = HTTPServer(("127.0.0.1", 0), _Flute)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{httpd.server_port}"
    httpd.shutdown()


def _flow_db(path, events):
    conn = sqlite3.connect(str(path))
    conn.executescript(
        """
        CREATE TABLE domain_events (
            id INTEGER PRIMARY KEY, occurred_at_ms INTEGER, actor_uid TEXT, actor_agent TEXT,
            on_behalf TEXT, action TEXT, resource_type TEXT, resource_id TEXT, project_id TEXT,
            before_rev INTEGER, after_rev INTEGER, fence INTEGER, request_id TEXT,
            idempotency_key TEXT, payload_json TEXT);
        CREATE TABLE flow_tasks (id TEXT PRIMARY KEY, assignee TEXT, story_id TEXT);
        CREATE TABLE flow_stories (id TEXT PRIMARY KEY, owner TEXT);
        """
    )
    conn.execute("INSERT INTO flow_stories VALUES ('S-1','OWNER-1')")
    conn.execute("INSERT INTO flow_tasks VALUES ('T-1','AGENT-1','S-1')")
    for eid, action, payload, actor in events:
        conn.execute(
            "INSERT INTO domain_events(id, action, resource_type, resource_id, actor_uid,"
            " payload_json) VALUES (?,?,?,?,?,?)",
            (eid, action, "task", "T-1", actor, json.dumps(payload)),
        )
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


def _cfg(tmp_path, flute_url, dry_run=False):
    flow = _flow_db(tmp_path / "flow.db", [
        (1, "task.dispatched", {"assignee_uid": "AGENT-1"}, "HUMAN-1"),
        (2, "task.claimed", {}, "AGENT-1"),          # 不在白名单
        (3, "task.reassigned", {"assignee_uid": "AGENT-2"}, "HUMAN-1"),  # 无映射
    ])
    ident = _identity_db(tmp_path / "identity.db", [("AGENT-1", "FLUTE-1")])
    return BridgeConfig(flow_db=flow, identity_db=ident, flute_url=flute_url,
                        flute_token="tok", state_db=str(tmp_path / "notify.db"),
                        dry_run=dry_run)


def test_dispatch_is_delivered_to_assignee(tmp_path, flute):
    cfg = _cfg(tmp_path, flute)
    report = run_once(cfg)
    assert report.sent == 1 and report.skipped == 2
    msg = _Flute.received[0]
    assert msg["path"] == "/api/v1/messages"
    assert msg["body"]["to"] == "FLUTE-1"
    assert msg["body"]["type"] == "chat"
    assert len(msg["body"]["msg_id"]) == 26
    assert "T-1" in msg["body"]["content"]
    assert msg["auth"] == "Bearer tok"


def test_no_mapping_means_no_push(tmp_path, flute):
    cfg = _cfg(tmp_path, flute)
    run_once(cfg)
    assert all(m["body"]["to"] != "FLUTE-2" for m in _Flute.received)


def test_second_run_does_not_resend(tmp_path, flute):
    cfg = _cfg(tmp_path, flute)
    run_once(cfg)
    run_once(cfg)
    assert len(_Flute.received) == 1


def test_failure_keeps_cursor_and_retries(tmp_path, flute):
    cfg = _cfg(tmp_path, flute)
    _Flute.fail = True
    first = run_once(cfg)
    assert first.failed == 1 and first.sent == 0
    _Flute.fail = False
    second = run_once(cfg)
    assert second.sent == 1
    assert len(_Flute.received) == 2  # 第一次失败的那条被重试，而不是被跳过


def test_permanent_error_is_skipped_not_retried_forever(tmp_path, flute):
    """收件人不存在是永久错误：跳过并留痕，不能堵住后面的通知。"""
    cfg = _cfg(tmp_path, flute)
    _Flute.codes = [404]
    first = run_once(cfg)
    assert first.permanent == 1 and first.failed == 0 and first.sent == 0
    second = run_once(cfg)
    assert second.permanent == 0 and len(_Flute.received) == 1
    conn = sqlite3.connect(cfg.state_db)
    assert conn.execute("SELECT COUNT(*) FROM skipped_permanent").fetchone()[0] == 1
    conn.close()


def test_dry_run_sends_nothing(tmp_path, flute):
    cfg = _cfg(tmp_path, flute, dry_run=True)
    report = run_once(cfg)
    assert report.sent == 1 and _Flute.received == []
    assert report.details[0]["to"] == "FLUTE-1"


class _Register(_Flute):
    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(length) or b"{}")
        _Flute.received.append({"path": self.path, "body": body,
                                "auth": self.headers.get("Authorization", "")})
        payload = json.dumps({"uid": "AP00000000000001", "handle": "shepherd-notify",
                              "agent_key": "secret-once"}).encode()
        self.send_response(201)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


def test_provision_registers_app_and_writes_0600_config(tmp_path, monkeypatch):
    import os
    import stat

    from shepherd.notify.__main__ import main

    httpd = HTTPServer(("127.0.0.1", 0), _Register)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    ident = _identity_db(tmp_path / "identity.db", [])
    cfg_path = tmp_path / "notify.json"
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", ident)
    monkeypatch.setenv("SHEPHERD_NOTIFY_CONFIG", str(cfg_path))
    try:
        rc = main(["provision", "--flute-url", f"http://127.0.0.1:{httpd.server_port}",
                   "--admin-token", "admin", "--owner", "HUMAN-1"])
    finally:
        httpd.shutdown()
    assert rc == 0
    saved = json.loads(cfg_path.read_text())
    assert saved["flute_token"] == "secret-once"
    assert stat.S_IMODE(os.stat(cfg_path).st_mode) == 0o600
    conn = sqlite3.connect(ident)
    assert conn.execute("SELECT kind FROM identities WHERE uid='AP00000000000001'").fetchone()[0] == "app"
    assert conn.execute("SELECT owner_uid, scopes FROM app_profiles").fetchone() == (
        "HUMAN-1", "events:subscribe,notify:send")
    conn.close()


def test_display_name_is_configurable(tmp_path, flute):
    """第三方可改名：Partner工作台 ⇒「Partner通知」。"""
    cfg = _cfg(tmp_path, flute)
    cfg.sender_label = "Partner通知"
    run_once(cfg)
    payload = json.loads(_Flute.received[0]["body"]["content"])
    assert payload["title"] == "Partner通知"
