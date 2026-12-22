"""通知桥测试：事件 → 牧笛（假 HTTP）、映射缺失跳过、失败不推进游标。"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from shepherd.notify.bridge import DEFAULT_EVENTS, BridgeConfig, _recipient, run_once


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
        CREATE TABLE flow_tasks (id TEXT PRIMARY KEY, assignee TEXT, issue_id TEXT);
        CREATE TABLE issues (id TEXT PRIMARY KEY, owner TEXT);
        """
    )
    conn.execute("INSERT INTO issues VALUES ('S-1','OWNER-1')")
    conn.execute("INSERT INTO flow_tasks VALUES ('T-1','AGENT-1','S-1')")
    for ev in events:
        eid, action, payload, actor = ev[:4]
        resource_type = ev[4] if len(ev) > 4 else "task"
        resource_id = ev[5] if len(ev) > 5 else "T-1"
        conn.execute(
            "INSERT INTO domain_events(id, action, resource_type, resource_id, actor_uid,"
            " payload_json) VALUES (?,?,?,?,?,?)",
            (eid, action, resource_type, resource_id, actor, json.dumps(payload)),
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
    """契约变更（#316）：dry-run 只预演 —— 不计 ``sent``、不推进游标。

    旧行为是 ``report.sent == 1`` 且 ``_set_cursor()`` ⇒ 预演把 backlog 吞掉。
    """
    cfg = _cfg(tmp_path, flute, dry_run=True)
    report = run_once(cfg)
    assert report.sent == 0 and _Flute.received == []
    assert report.details[0]["to"] == "FLUTE-1"
    assert report.details[0]["dry_run"] is True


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
    """第三方可改名：第三方工作台 ⇒「客户通知」。"""
    cfg = _cfg(tmp_path, flute)
    cfg.sender_label = "客户通知"
    run_once(cfg)
    payload = json.loads(_Flute.received[0]["body"]["content"])
    assert payload["title"] == "客户通知"


# ── #316 防回归：通知规则必须匹配 kernel 真实 _emit payload 形状 ─────────────
# payload 键取自 src/shepherd/flow/commands.py 的 _emit 调用点：
#   claim.expired      task     <task>   {"claim_id": …, "expired_uid": …}
#   task.dispatched    task     <task>   {"to_uid": …, "from_uid": …, "note": …}
#   task.reassigned    task     <task>   {"from_uid": …, "to_uid": …, "reason": …}
#   delivery.submitted delivery <dlv>    {"task_id": …, "manifest_digest": …}
#   acceptance.decided delivery <dlv>    {"acceptance_id": …, "task_id": …, "verdict": …}
_REAL_EVENTS = {
    "task.dispatched": (
        "task", "T-1",
        {"to_uid": "AGENT-1", "from_uid": "HUMAN-1", "note": ""},
        "AGENT-1",
    ),
    "task.reassigned": (
        "task", "T-1",
        {"from_uid": "AGENT-1", "to_uid": "AGENT-2", "reason": "takeover",
         "withdrawn": False, "inherited": False, "base_ref": "",
         "handoff_commit": "", "expired_claims": [], "previous_workspace_id": ""},
        "AGENT-2",
    ),
    "delivery.submitted": (
        "delivery", "dlv-abc123def456",
        {"task_id": "T-1", "manifest_digest": "d" * 64, "evidence_level": "declared",
         "artifacts": 1, "note": ""},
        "OWNER-1",
    ),
    "acceptance.decided": (
        "delivery", "dlv-abc123def456",
        {"acceptance_id": "acc-1", "task_id": "T-1", "verdict": "accepted",
         "criteria_version": 1, "note": "", "submitter_uid": "AGENT-1"},
        "AGENT-1",
    ),
    "claim.expired": (
        "task", "T-1",
        {"claim_id": "claim-1", "expired_uid": "AGENT-1"},
        "AGENT-1",
    ),
}


def test_default_event_recipient_rules_match_real_kernel_payloads(tmp_path):
    """DEFAULT_EVENTS 每条规则都要能匹配 kernel 真实 payload 形状（#316 的 3 条永不命中）。"""
    assert set(_REAL_EVENTS) == set(DEFAULT_EVENTS)
    events = [
        (i + 1, action, spec[2], "HUMAN-1", spec[0], spec[1])
        for i, (action, spec) in enumerate(_REAL_EVENTS.items())
    ]
    flow = _flow_db(tmp_path / "flow-real.db", events)
    conn = sqlite3.connect(flow)
    conn.row_factory = sqlite3.Row
    try:
        for action in DEFAULT_EVENTS:
            _, _, payload, expected = _REAL_EVENTS[action]
            row = conn.execute(
                "SELECT * FROM domain_events WHERE action=?", (action,)).fetchone()
            recipient = _recipient(row, payload, conn)
            assert recipient, f"{action} 在真实 payload 下解析不到收件人"
            assert recipient == expected, f"{action} 收件人不对：{recipient!r}"
    finally:
        conn.close()


def test_delivery_events_resolve_task_from_payload_not_delivery_id(tmp_path):
    """delivery / acceptance 的 resource_id 是交付单号，任务 id 只能来自 payload["task_id"]。"""
    flow = _flow_db(tmp_path / "flow-delivery.db", [
        (1, "delivery.submitted", {"task_id": "T-1", "manifest_digest": "d"}, "AGENT-1",
         "delivery", "dlv-abc123def456"),
        (2, "acceptance.decided", {"task_id": "T-1", "verdict": "accepted"}, "HUMAN-1",
         "delivery", "dlv-abc123def456"),
    ])
    conn = sqlite3.connect(flow)
    conn.row_factory = sqlite3.Row
    try:
        deliveries = conn.execute(
            "SELECT * FROM domain_events WHERE resource_type='delivery'").fetchall()
        assert [r["resource_id"] for r in deliveries] == ["dlv-abc123def456"] * 2
        assert _recipient(deliveries[0], {"task_id": "T-1"}, conn) == "OWNER-1"
        assert _recipient(deliveries[1], {"task_id": "T-1"}, conn) == "AGENT-1"
        # 没有 payload["task_id"] 时不拿交付单号去查任务表（宁可返回空，不要查错）
        assert _recipient(deliveries[0], {}, conn) == ""
    finally:
        conn.close()


def test_recipient_keeps_legacy_payload_keys(tmp_path):
    """旧形态 payload 键仍兼容：claim.expired 的 holder_uid、委派的 assignee_uid。"""
    flow = _flow_db(tmp_path / "flow-legacy.db", [
        (1, "claim.expired", {"claim_id": "c-1", "holder_uid": "AGENT-1"}, "HUMAN-1"),
        (2, "task.dispatched", {"assignee_uid": "AGENT-2"}, "HUMAN-1"),
        (3, "task.reassigned", {"assignee_uid": "AGENT-2"}, "HUMAN-1"),
    ])
    conn = sqlite3.connect(flow)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute("SELECT * FROM domain_events ORDER BY id").fetchall()
        assert _recipient(rows[0], {"holder_uid": "AGENT-1"}, conn) == "AGENT-1"
        assert _recipient(rows[1], {"assignee_uid": "AGENT-2"}, conn) == "AGENT-2"
        assert _recipient(rows[2], {"assignee_uid": "AGENT-2"}, conn) == "AGENT-2"
    finally:
        conn.close()


def test_dry_run_does_not_consume_backlog(tmp_path, flute):
    """预演不推进游标：dry-run 之后真实运行还能原样送达同一条事件。"""
    cfg = _cfg(tmp_path, flute, dry_run=True)
    preview = run_once(cfg)
    assert preview.sent == 0 and _Flute.received == []
    assert [d["event_id"] for d in preview.details] == [1]
    assert not os.path.exists(cfg.state_db)  # 预演连状态库都不建

    cfg.dry_run = False
    report = run_once(cfg)
    assert report.sent == 1 and len(_Flute.received) == 1
    assert _Flute.received[0]["body"]["to"] == "FLUTE-1"


def test_dry_run_leaves_existing_cursor_untouched(tmp_path, flute):
    """已有状态库时：dry-run 不推进游标，也不吞掉新事件。"""
    cfg = _cfg(tmp_path, flute)
    run_once(cfg)
    assert len(_Flute.received) == 1

    flow = sqlite3.connect(cfg.flow_db)
    flow.execute(
        "INSERT INTO domain_events(id, action, resource_type, resource_id, actor_uid,"
        " payload_json) VALUES (4,'task.dispatched','task','T-1','HUMAN-1',?)",
        (json.dumps({"to_uid": "AGENT-1", "from_uid": "HUMAN-1"}),),
    )
    flow.commit()
    flow.close()

    def cursor() -> str:
        conn = sqlite3.connect(cfg.state_db)
        try:
            return conn.execute(
                "SELECT value FROM bridge_state WHERE key='last_rowid'").fetchone()[0]
        finally:
            conn.close()

    before = cursor()
    cfg.dry_run = True
    preview = run_once(cfg)
    assert preview.sent == 0 and len(preview.details) == 1
    assert preview.details[0]["event_id"] == 4
    assert cursor() == before and len(_Flute.received) == 1

    cfg.dry_run = False
    report = run_once(cfg)
    assert report.sent == 1 and len(_Flute.received) == 2
    assert cursor() == "4"


def test_once_dry_run_cli_does_not_advance_cursor(tmp_path, monkeypatch, flute, capsys):
    """`once --dry-run` 走真 CLI：不推进游标，随后真实 `once` 仍能送达。"""
    from shepherd.notify.__main__ import main as notify_main

    flow = _flow_db(tmp_path / "flow.db", [
        (1, "task.dispatched", {"to_uid": "AGENT-1", "from_uid": "HUMAN-1"}, "HUMAN-1"),
    ])
    ident = _identity_db(tmp_path / "identity.db", [("AGENT-1", "FLUTE-1")])
    cfg_path = tmp_path / "notify.json"
    cfg_path.write_text(json.dumps({
        "flute_url": flute, "flute_token": "tok",
        "state_db": str(tmp_path / "notify.db"),
    }), encoding="utf-8")
    monkeypatch.setenv("SHEPHERD_FLOW_DB_PATH", flow)
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", ident)
    monkeypatch.setenv("SHEPHERD_NOTIFY_CONFIG", str(cfg_path))

    assert notify_main(["once", "--dry-run"]) == 0
    preview = json.loads(capsys.readouterr().out)
    assert preview["sent"] == 0 and len(preview["details"]) == 1
    assert _Flute.received == []

    assert notify_main(["status"]) == 0
    status = json.loads(capsys.readouterr().out)
    assert status["cursor"] == 0 and status["sent"] == 0

    assert notify_main(["once"]) == 0
    delivered = json.loads(capsys.readouterr().out)
    assert delivered["sent"] == 1 and len(_Flute.received) == 1
