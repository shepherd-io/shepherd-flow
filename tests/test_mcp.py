"""MCP 接入层的测试：工具面 / 身份解析 / 错误映射。

这里**不打真网络**：内核用假 client，边界用本地 HTTP 桩。
真正的端到端（真令牌 + 真库）在 ``scripts/smoke_mcp.py`` 里。
"""

from __future__ import annotations

import json
import sqlite3
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from shepherd.mcp import identity, kernel, server, tools


class FakeClient:
    """记录调用、按脚本返回结果。"""

    def __init__(self, responses=None):
        self.calls = []
        self.responses = responses or {}
        self.session = type("S", (), {"uid": "U-1", "handle": "h", "flute_uid": "F-1",
                                      "api_url": "http://x"})()

    def get(self, path):
        self.calls.append(("GET", path, None))
        return self.responses.get(path, {"items": []})

    def post(self, path, body=None, **kw):
        self.calls.append(("POST", path, body, kw))
        return self.responses.get(path, {"ok": True})

    def delete(self, path, body=None, **kw):
        self.calls.append(("DELETE", path, body, kw))
        return self.responses.get(path, {"ok": True})


def test_tool_specs_cover_reads_and_writes():
    names = {t["name"] for t in tools.tool_specs()}
    assert {"whoami", "list_projects", "get_task_context", "get_story"} <= names
    assert {"claim_task", "release_claim", "submit_delivery", "record_verdict",
            "reassign_task", "decline_task"} <= names
    assert len(names) == len(tools.TOOLS)  # 无重名


def test_claim_carries_if_match_and_idempotency():
    client = FakeClient()
    tools.call_tool(client, "claim_task", {"task_id": "T-1", "expected_revision": "3",
                                           "idempotency_key": "k-1", "lease_seconds": 60})
    method, path, body, kw = client.calls[0]
    assert (method, path) == ("POST", "/v1/tasks/T-1/claims")
    assert body == {"lease_seconds": 60}
    assert kw["if_match"] == "3" and kw["idempotency_key"] == "k-1"


def test_release_uses_contract_reason():
    client = FakeClient()
    tools.call_tool(client, "release_claim", {"claim_id": "C-1", "reason": "reassigned"})
    assert client.calls[0][2] == {"reason": "reassigned"}


def test_get_task_context_finds_nested_task():
    story = {"id": "S-1", "story": {"tasks": [{"id": "other"}, {"id": "T-9", "title": "x"}]}}
    client = FakeClient({"/v1/stories/S-1": story})
    out = tools.call_tool(client, "get_task_context", {"story_id": "S-1", "task_id": "T-9"})
    assert out["task"]["title"] == "x"


def test_get_task_context_missing_task_is_not_found():
    client = FakeClient({"/v1/stories/S-1": {"tasks": []}})
    with pytest.raises(kernel.ToolError) as exc:
        tools.call_tool(client, "get_task_context", {"story_id": "S-1", "task_id": "nope"})
    assert exc.value.kind == "not_found"


def test_unknown_tool_is_rejected():
    with pytest.raises(kernel.ToolError) as exc:
        tools.call_tool(FakeClient(), "drop_database", {})
    assert exc.value.kind == "invalid"


def test_server_initialize_and_tools_list():
    init = server.handle({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                          "params": {"protocolVersion": "2025-06-18"}}, None)
    assert init["result"]["protocolVersion"] == "2025-06-18"
    listed = server.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, None)
    assert listed["result"]["tools"][0]["name"]


def test_server_tool_error_is_reported_not_raised():
    client = FakeClient({"/v1/stories/S-1": {"tasks": []}})
    reply = server.handle({"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                           "params": {"name": "get_task_context",
                                      "arguments": {"story_id": "S-1", "task_id": "x"}}}, client)
    assert reply["result"]["isError"] is True
    assert "not_found" in reply["result"]["content"][0]["text"]


class _Handler(BaseHTTPRequestHandler):
    status = 409
    payload = {"error": {"code": "version_conflict", "message": "revision mismatch"}}

    def do_GET(self):  # noqa: N802
        body = json.dumps(self.payload).encode()
        self.send_response(self.status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):  # 静音
        return


def test_http_conflict_maps_to_conflict_kind():
    httpd = HTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        session = type("S", (), {
            "api_url": f"http://127.0.0.1:{httpd.server_port}",
            "uid": "U-1", "handle": "h", "flute_uid": "", "token": "t",
            "expires_at": 9e18,
            "fresh_token": lambda self: "t",
        })()
        client = kernel.KernelClient(session)
        with pytest.raises(kernel.ToolError) as exc:
            client.get("/v1/stories/S-1")
        assert exc.value.kind == "conflict" and exc.value.status == 409
    finally:
        httpd.shutdown()


def _identity_db(path, uid="U-9", external="F-9", status="active"):
    conn = sqlite3.connect(str(path))
    conn.execute("""CREATE TABLE identities (uid TEXT PRIMARY KEY, kind TEXT, handle TEXT,
        display_name TEXT, status TEXT, framework TEXT, created_at TEXT, updated_at TEXT)""")
    conn.execute("""CREATE TABLE account_bindings (uid TEXT, channel TEXT, claim TEXT,
        external_id TEXT, scope TEXT, label TEXT, created_at TEXT, created_by TEXT,
        revoked_at TEXT, revoked_by TEXT)""")
    conn.execute("INSERT INTO identities VALUES (?,?,?,?,?,?,?,?)",
                 (uid, "agent", "h", "d", status, "flute", "now", "now"))
    conn.execute("INSERT INTO account_bindings (uid, channel, claim, external_id)"
                 " VALUES (?, 'flute', 'default', ?)", (uid, external))
    conn.commit()
    conn.close()
    return str(path)


class _FluteMe(BaseHTTPRequestHandler):
    """牧笛 /api/v1/me 的最小替身：token 对 ⇒ 200，否则 401。"""

    token = "ftok"
    uid = "F-9"
    handle_name = "agent-handle"

    def do_GET(self):  # noqa: N802
        if self.path != "/api/v1/me":
            self.send_response(404)
            self.end_headers()
            return
        auth = self.headers.get("Authorization", "")
        if auth != f"Bearer {_FluteMe.token}":
            self.send_response(401)
            self.end_headers()
            return
        payload = json.dumps({"uid": _FluteMe.uid, "handle": _FluteMe.handle_name,
                              "kind": "agent", "status": "active"}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *args):
        return


@pytest.fixture()
def flute_me(monkeypatch):
    httpd = HTTPServer(("127.0.0.1", 0), _FluteMe)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    monkeypatch.setenv("SHEPHERD_FLUTE_ENDPOINT", f"http://127.0.0.1:{httpd.server_port}")
    monkeypatch.setenv("SHEPHERD_MCP_FLUTE_DB", "present")
    yield f"http://127.0.0.1:{httpd.server_port}"
    httpd.shutdown()


def test_session_resolves_flute_uid_through_binding(tmp_path, monkeypatch, flute_me):
    db = _identity_db(tmp_path / "identity.db")
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", db)
    session = identity.resolve_session("F-9", flute_token="ftok", token_ttl=60)
    assert session.uid == "U-9" and session.flute_uid == "F-9"


def test_session_rejects_flute_uid_without_token(tmp_path, monkeypatch, flute_me):
    db = _identity_db(tmp_path / "identity.db")
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", db)
    with pytest.raises(identity.IdentityError) as exc:
        identity.resolve_session("F-9")
    assert "令牌" in str(exc.value)


def test_session_rejects_kernel_uid_with_wrong_token(tmp_path, monkeypatch, flute_me):
    """内核 uid 也不能裸奔：有牧笛映射就必须验。"""
    db = _identity_db(tmp_path / "identity.db")
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", db)
    with pytest.raises(identity.IdentityError):
        identity.resolve_session("U-9", flute_token="wrong")
    assert identity.resolve_session("U-9", flute_token="ftok").uid == "U-9"


def test_session_kernel_only_account_needs_explicit_trust(tmp_path, monkeypatch):
    db = _identity_db(tmp_path / "identity.db")
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", db)
    monkeypatch.setenv("SHEPHERD_MCP_FLUTE_DB", str(tmp_path / "absent.db"))
    solo = sqlite3.connect(db)
    solo.execute("DELETE FROM account_bindings")  # 纯内核账号：从没接过牧笛
    solo.commit()
    solo.close()
    assert identity.resolve_session("U-9").uid == "U-9"  # 没有牧笛账本：本机部署默认可信
    present = tmp_path / "flute.db"
    present.write_text("")
    monkeypatch.setenv("SHEPHERD_MCP_FLUTE_DB", str(present))
    with pytest.raises(identity.IdentityError) as exc:
        identity.resolve_session("U-9")
    assert "TRUST_LOCAL" in str(exc.value)


def test_session_unknown_agent_explains_how_to_fix(tmp_path, monkeypatch):
    db = _identity_db(tmp_path / "identity.db")
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", db)
    monkeypatch.setenv("SHEPHERD_MCP_FLUTE_DB", str(tmp_path / "none.db"))
    with pytest.raises(identity.IdentityError) as exc:
        identity.resolve_session("who-is-this")
    assert "注册" in str(exc.value)


# ── 身份边界：非 active（含 disabled）提前拒绝 ────────────────────────


def test_disabled_kernel_uid_is_rejected_before_session(tmp_path, monkeypatch):
    db = _identity_db(tmp_path / "identity.db", status="disabled")
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", db)
    monkeypatch.setenv("SHEPHERD_MCP_FLUTE_DB", str(tmp_path / "none.db"))
    with pytest.raises(identity.IdentityError) as exc:
        identity.resolve_session("U-9")
    assert "已停用" in str(exc.value)


def test_self_check_exits_2_for_disabled_kernel_uid(tmp_path, monkeypatch, capsys):
    db = _identity_db(tmp_path / "identity.db", status="disabled")
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", db)
    monkeypatch.setenv("SHEPHERD_MCP_FLUTE_DB", str(tmp_path / "none.db"))
    monkeypatch.setenv("SHEPHERD_MCP_AGENT", "U-9")
    assert server.main(["--self-check"]) == 2
    captured = capsys.readouterr()
    assert "已停用" in captured.err
    assert captured.out == ""


def test_flute_uid_mapping_to_disabled_kernel_identity_is_rejected(
    tmp_path, monkeypatch, flute_me
):
    db = _identity_db(tmp_path / "identity.db", status="disabled")
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", db)
    with pytest.raises(identity.IdentityError) as exc:
        identity.resolve_session("F-9", flute_token="ftok")
    assert "已停用" in str(exc.value)


def test_flute_handle_mapping_to_disabled_kernel_identity_is_rejected(
    tmp_path, monkeypatch, flute_me
):
    db = _identity_db(tmp_path / "identity.db", status="disabled")
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", db)
    ledger = tmp_path / "flute.db"
    ledger.write_text("")
    monkeypatch.setenv("SHEPHERD_MCP_FLUTE_DB", str(ledger))
    with pytest.raises(identity.IdentityError) as exc:
        identity.resolve_session("agent-handle", flute_token="ftok")
    assert "已停用" in str(exc.value)


def test_flute_mapping_to_missing_kernel_identity_is_rejected(
    tmp_path, monkeypatch, flute_me
):
    """映射指向内核账本里不存在的 uid（悬挂绑定）⇒ 拒绝，不是建 session。"""
    db = _identity_db(tmp_path / "identity.db")
    conn = sqlite3.connect(db)
    conn.execute("UPDATE account_bindings SET uid='U-GONE' WHERE external_id='F-9'")
    conn.commit()
    conn.close()
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", db)
    with pytest.raises(identity.IdentityError) as exc:
        identity.resolve_session("F-9", flute_token="ftok")
    assert "不存在" in str(exc.value)


# ── session 生命周期：并发 session 不互踢 ────────────────────────────


AGENT_UID = "AGENT00000000001"
OWNER_UID = "PERSN00000000001"


def _session_world(tmp_path, monkeypatch):
    """一张有 active 归属绑定的身份库 + 一张 flow 库（agent_keys 就绪）。"""
    from shepherd.flow import db as flow_db
    from shepherd.identity_ownership import OwnershipStore
    from shepherd.identity_store import IdentityStore

    db_path = tmp_path / "identity.db"
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(db_path))
    store = IdentityStore()
    store.create_identity("agent", uid=AGENT_UID, handle="h")
    store.create_identity("human", uid=OWNER_UID, handle="owner")
    with OwnershipStore(store) as own:
        rid, _token = own.request_binding(AGENT_UID, OWNER_UID, idempotency_key="k-1")
        own.confirm(rid, OWNER_UID)
    store.close()
    flow_path = str(tmp_path / "flow.db")
    monkeypatch.setenv("SHEPHERD_FLOW_DB_PATH", flow_path)
    flow_db.ensure_schema(flow_path)
    return flow_path


def _key_row(flow_path, token):
    from shepherd.flow.credentials import hash_api_key

    conn = sqlite3.connect(flow_path)
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute(
            "SELECT status, revoked_at_ms FROM agent_keys WHERE key_hash=?",
            (hash_api_key(token),),
        ).fetchone()
    finally:
        conn.close()


def _active_tokens(flow_path, uid=AGENT_UID):
    conn = sqlite3.connect(flow_path)
    try:
        rows = conn.execute(
            "SELECT key_hash FROM agent_keys WHERE uid=? AND label='mcp'"
            " AND status='active' AND revoked_at_ms IS NULL",
            (uid,),
        ).fetchall()
    finally:
        conn.close()
    return [r[0] for r in rows]


def _new_session():
    return identity.Session(uid=AGENT_UID, handle="h", api_url="http://x", token_ttl=600)


def test_concurrent_sessions_same_uid_do_not_evict_each_other(tmp_path, monkeypatch):
    flow_path = _session_world(tmp_path, monkeypatch)
    a, b = _new_session(), _new_session()

    a.refresh()
    b.refresh()
    # A 刷新不能踢掉 B（旧实现按 uid+label 全量吊销会把 B 的凭据也废掉）
    assert _key_row(flow_path, a.token)["status"] == "active"
    assert _key_row(flow_path, b.token)["status"] == "active"
    assert len(_active_tokens(flow_path)) == 2

    a_old = a.token
    a.refresh()
    assert _key_row(flow_path, a_old)["status"] == "revoked"
    assert _key_row(flow_path, a.token)["status"] == "active"
    assert _key_row(flow_path, b.token)["status"] == "active"
    assert len(_active_tokens(flow_path)) == 2

    b_old = b.token
    b.refresh()
    assert _key_row(flow_path, b_old)["status"] == "revoked"
    assert _key_row(flow_path, b.token)["status"] == "active"
    assert _key_row(flow_path, a.token)["status"] == "active"
    assert len(_active_tokens(flow_path)) == 2


def test_repeated_refresh_is_idempotent_and_first_refresh_mints_only(
    tmp_path, monkeypatch
):
    flow_path = _session_world(tmp_path, monkeypatch)
    s = _new_session()
    s.refresh()  # 首次刷新：无旧凭据行 ⇒ 只铸
    first = s.token
    assert len(_active_tokens(flow_path)) == 1
    assert _key_row(flow_path, first)["status"] == "active"

    s.refresh()
    s.refresh()
    assert _key_row(flow_path, first)["status"] == "revoked"
    assert _key_row(flow_path, s.token)["status"] == "active"
    assert len(_active_tokens(flow_path)) == 1  # 不堆行
