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


# ── #90：MCP 工具层 ↔ 内核契约（名称 / payload / header 规则）──────────

CANONICAL_TOOL_NAMES = frozenset(
    {
        "whoami",
        "list_projects",
        "list_issues",
        "get_issue",
        "get_story_flow",
        "get_story_events",
        "get_task_context",
        "get_operation",
        "status_semantics",
        "claim_task",
        "release_claim",
        "start_run",
        "heartbeat_run",
        "block_run",
        "stop_request_run",
        "stop_confirm_run",
        "submit_delivery",
        "create_acceptance",
        "record_verdict",
        "reassign_task",
        "decline_task",
        # 053（0.4.0 · #284）：Task 生命周期 —— 追加 / 取消 / 拒绝
        "append_task",
        "cancel_task",
        "refuse_task",
        # 0.4.5 · #362：Task 自完成（assignee 自测完成）
        "complete_task",
    }
)
DEPRECATED_ALIASES = {"get_story": "get_issue", "list_stories": "list_issues"}

#: 每个写工具的最小合法参数（用于统一校验幂等键与缺省 If-Match 规则）。
WRITE_TOOL_ARGS = {
    "claim_task": {"task_id": "T-1"},
    "release_claim": {"claim_id": "C-1"},
    "start_run": {"claim_id": "C-1"},
    "heartbeat_run": {"run_id": "R-1"},
    "block_run": {"run_id": "R-1"},
    "stop_request_run": {"run_id": "R-1"},
    "stop_confirm_run": {"run_id": "R-1"},
    "submit_delivery": {"task_id": "T-1"},
    "create_acceptance": {"delivery_id": "D-1"},
    "record_verdict": {"acceptance_id": "A-1", "verdict": "pass"},
    "reassign_task": {"task_id": "T-1", "to_uid": "U-2", "reason": "handoff"},
    "decline_task": {"task_id": "T-1"},
    # 053（0.4.0 · #284）：Task 生命周期三工具
    "append_task": {"issue_id": "S-1", "title": "补一条任务"},
    "cancel_task": {"task_id": "T-1", "reason": "需求取消"},
    "refuse_task": {"task_id": "T-1", "reason": "与架构冲突"},
    # 0.4.5 · #362：Task 自完成
    "complete_task": {"task_id": "T-1"},
}


def test_tool_specs_cover_reads_and_writes():
    names = {t["name"] for t in tools.tool_specs()}
    assert {"whoami", "list_projects", "get_task_context", "get_story"} <= names
    assert {"claim_task", "release_claim", "submit_delivery", "record_verdict",
            "reassign_task", "decline_task"} <= names
    assert len(names) == len(tools.TOOLS)  # 无重名


def test_tool_name_contract_locks_canonical_and_aliases():
    specs = tools.tool_specs()
    names = [t["name"] for t in specs]
    assert len(names) == len(set(names))
    assert len(CANONICAL_TOOL_NAMES) == 25
    assert set(DEPRECATED_ALIASES) == {"get_story", "list_stories"}
    assert set(names) == set(CANONICAL_TOOL_NAMES) | set(DEPRECATED_ALIASES)
    assert len(names) == 27

    by_name = {t["name"]: t for t in specs}
    for alias, canonical in DEPRECATED_ALIASES.items():
        assert by_name[alias]["inputSchema"] == by_name[canonical]["inputSchema"]
        assert "已废弃" in by_name[alias]["description"]
    # 写工具 schema 都声明 idempotency_key
    for name in WRITE_TOOL_ARGS:
        assert "idempotency_key" in by_name[name]["inputSchema"]["properties"]


@pytest.mark.parametrize(
    "alias,canonical,args,path",
    [
        ("get_story", "get_issue", {"story_id": "S-1"}, "/v1/stories/S-1"),
        ("list_stories", "list_issues", {"project_id": "P-1"}, "/v1/projects/P-1/stories"),
    ],
)
def test_deprecated_aliases_hit_the_same_kernel_path(alias, canonical, args, path):
    alias_client, canonical_client = FakeClient(), FakeClient()
    tools.call_tool(alias_client, alias, args)
    tools.call_tool(canonical_client, canonical, args)
    assert alias_client.calls == canonical_client.calls
    assert alias_client.calls[0][:2] == ("GET", path)


def test_claim_carries_if_match_and_idempotency():
    client = FakeClient()
    tools.call_tool(client, "claim_task", {"task_id": "T-1", "expected_revision": "3",
                                           "idempotency_key": "k-1", "lease_seconds": 60})
    method, path, body, kw = client.calls[0]
    assert (method, path) == ("POST", "/v1/tasks/T-1/claims")
    assert body == {"lease_seconds": 60}
    assert kw["if_match"] == "rev=3" and kw["idempotency_key"] == "k-1"


def test_claim_without_expected_revision_sends_no_if_match():
    client = FakeClient()
    tools.call_tool(client, "claim_task", {"task_id": "T-1", "lease_seconds": 60})
    method, path, body, kw = client.calls[0]
    assert (method, path) == ("POST", "/v1/tasks/T-1/claims")
    assert body == {"lease_seconds": 60}
    assert kw.get("if_match") is None, "缺省 expected_revision 不能默认发 If-Match: 0"
    assert kw["idempotency_key"].startswith("mcp-")


def test_claim_body_has_no_assignee_uid():
    client = FakeClient()
    tools.call_tool(client, "claim_task", {"task_id": "T-1", "assignee_uid": "U-2"})
    body = client.calls[0][2]
    assert "assignee_uid" not in body
    props = {t["name"]: t for t in tools.tool_specs()}["claim_task"]["inputSchema"]["properties"]
    assert "assignee_uid" not in props


@pytest.mark.parametrize(
    "name,args,method",
    sorted((name, args, "DELETE" if name == "release_claim" else "POST")
           for name, args in WRITE_TOOL_ARGS.items()),
)
def test_write_tools_generate_and_forward_idempotency_without_default_if_match(name, args, method):
    generated = FakeClient()
    tools.call_tool(generated, name, dict(args))
    call = generated.calls[0]
    assert call[0] == method
    kw = call[3]
    assert kw.get("if_match") is None, f"{name} 不应发送默认 If-Match"
    assert kw["idempotency_key"].startswith("mcp-")

    forwarded = FakeClient()
    tools.call_tool(forwarded, name, {**args, "idempotency_key": "caller-key"})
    assert forwarded.calls[0][3]["idempotency_key"] == "caller-key"


def test_release_uses_contract_reason():
    client = FakeClient()
    tools.call_tool(client, "release_claim", {"claim_id": "C-1", "reason": "reassigned"})
    assert client.calls[0][2] == {"reason": "reassigned"}


def test_release_carries_fence_note_and_idempotency():
    client = FakeClient()
    tools.call_tool(client, "release_claim", {
        "claim_id": "C-1", "reason": "released", "note": "handoff",
        "fence": 7, "idempotency_key": "rk-1",
    })
    method, path, body, kw = client.calls[0]
    assert (method, path) == ("DELETE", "/v1/claims/C-1")
    assert body == {"reason": "released", "note": "handoff", "fence": 7}
    assert kw.get("if_match") is None and kw["idempotency_key"] == "rk-1"


def test_start_run_uses_body_fence_and_no_if_match():
    client = FakeClient()
    body = {"fence": 2, "branch": "task/t/r-1"}
    tools.call_tool(client, "start_run", {"claim_id": "C-1", "body": body,
                                          "idempotency_key": "sk-1"})
    method, path, sent, kw = client.calls[0]
    assert (method, path) == ("POST", "/v1/claims/C-1/runs")
    assert sent == body
    assert kw.get("if_match") is None and kw["idempotency_key"] == "sk-1"


def test_reassign_sends_canonical_to_uid_reason_and_idempotency():
    client = FakeClient()
    tools.call_tool(client, "reassign_task", {
        "task_id": "T-1", "to_uid": "U-2", "reason": "handoff", "idempotency_key": "rk-1",
    })
    method, path, body, kw = client.calls[0]
    assert (method, path) == ("POST", "/v1/tasks/T-1/reassign")
    assert body == {"to_uid": "U-2", "reason": "handoff"}
    assert "assignee_uid" not in body
    assert kw["idempotency_key"] == "rk-1"


def test_reassign_maps_legacy_assignee_uid_to_to_uid():
    client = FakeClient()
    tools.call_tool(client, "reassign_task", {
        "task_id": "T-1", "assignee_uid": "U-2", "reason": "legacy client",
    })
    body = client.calls[0][2]
    assert body == {"to_uid": "U-2", "reason": "legacy client"}
    assert "assignee_uid" not in body


def test_reassign_empty_to_uid_is_withdrawal():
    client = FakeClient()
    tools.call_tool(client, "reassign_task", {"task_id": "T-1", "to_uid": "", "reason": "revoked"})
    assert client.calls[0][2] == {"to_uid": "", "reason": "revoked"}


def test_reassign_requires_target_and_reason():
    with pytest.raises(kernel.ToolError) as no_target:
        tools.call_tool(FakeClient(), "reassign_task", {"task_id": "T-1", "reason": "x"})
    assert no_target.value.kind == "invalid"
    with pytest.raises(kernel.ToolError) as no_reason:
        tools.call_tool(FakeClient(), "reassign_task", {"task_id": "T-1", "to_uid": "U-2"})
    assert no_reason.value.kind == "invalid"
    schema = {t["name"]: t for t in tools.tool_specs()}["reassign_task"]["inputSchema"]
    assert schema["required"] == ["task_id", "to_uid", "reason"]


def test_verdict_sends_contract_note_and_validates_enum():
    client = FakeClient()
    tools.call_tool(client, "record_verdict", {
        "acceptance_id": "A-1", "verdict": "reject", "reason": "missing tests",
        "expected_revision": "4",
    })
    body = client.calls[0][2]
    assert body == {"verdict": "reject", "note": "missing tests"}
    assert client.calls[0][3]["if_match"] == "rev=4"
    with pytest.raises(kernel.ToolError) as exc:
        tools.call_tool(FakeClient(), "record_verdict", {"acceptance_id": "A-1", "verdict": "fail"})
    assert exc.value.kind == "invalid"


def test_expected_revision_validation_rejects_non_integer():
    with pytest.raises(kernel.ToolError) as exc:
        tools.call_tool(FakeClient(), "claim_task", {"task_id": "T-1", "expected_revision": "abc"})
    assert exc.value.kind == "invalid"


def test_complete_task_posts_to_api_and_forwards_headers_and_summary():
    """0.4.5 · #362：MCP complete_task → POST /v1/tasks/{id}/complete，透传参数。"""
    client = FakeClient()
    tools.call_tool(client, "complete_task", {
        "task_id": "T-1", "summary": "自测通过",
        "expected_revision": "5", "idempotency_key": "ck-complete-1",
    })
    method, path, body, kw = client.calls[0]
    assert (method, path) == ("POST", "/v1/tasks/T-1/complete")
    assert body == {"summary": "自测通过"}
    assert kw["if_match"] == "rev=5" and kw["idempotency_key"] == "ck-complete-1"

    generated = FakeClient()
    tools.call_tool(generated, "complete_task", {"task_id": "T-1"})
    assert generated.calls[0][2] == {}
    assert generated.calls[0][3].get("if_match") is None
    assert generated.calls[0][3]["idempotency_key"].startswith("mcp-")
    # 工具描述里必须说清验收术语（0.4.5 复审）：Task 无独立验收层、complete 只表示
    # 执行完成、不替代 Issue 级 Review / QA 与 resolved -> done 完成确认、旧
    # delivery / acceptance 路径仅为可选证据链（不是 Task 验收层）。
    desc = {t["name"]: t for t in tools.tool_specs()}["complete_task"]["description"]
    assert "无独立验收层" in desc and "只表示执行完成" in desc
    assert "Review" in desc and "QA" in desc and "resolved -> done" in desc
    assert "可选证据链" in desc and "不是 Task 验收层" in desc
    # 旧框架措辞（把交付 / 验收说成 Task 的强制验收层）不得残留
    assert "不替代独立验收" not in desc
    assert "需要强制独立验收" not in desc


class _HeaderCapture(BaseHTTPRequestHandler):
    captured: dict = {}

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length).decode()
        type(self).captured = {
            "path": self.path,
            "headers": {k.lower(): v for k, v in self.headers.items()},
            "body": json.loads(raw) if raw else None,
        }
        payload = b"{}"
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *args):
        return


def test_kernel_client_sends_contract_if_match_shape_only_when_given():
    httpd = HTTPServer(("127.0.0.1", 0), _HeaderCapture)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        session = type("S", (), {
            "api_url": f"http://127.0.0.1:{httpd.server_port}",
            "uid": "U-1", "handle": "h", "flute_uid": "", "token": "t",
            "expires_at": 9e18,
            "fresh_token": lambda self: "t",
        })()
        client = kernel.KernelClient(session)
        tools.call_tool(client, "claim_task", {"task_id": "T-1", "expected_revision": "3",
                                               "idempotency_key": "ck-1"})
        assert _HeaderCapture.captured["headers"]["if-match"] == '"rev=3"'
        assert _HeaderCapture.captured["headers"]["idempotency-key"] == "ck-1"
        assert _HeaderCapture.captured["body"] == {"lease_seconds": 3600}

        tools.call_tool(client, "claim_task", {"task_id": "T-1", "idempotency_key": "ck-2"})
        assert "if-match" not in _HeaderCapture.captured["headers"]
    finally:
        httpd.shutdown()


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


# ── #93c：MCP 侧新旧映射解析（兼容自助注册映射）────────────────────────

ENROLLED_CHANNEL = f"{identity.DEFAULT_FLUTE_ISSUER}:{identity.DEFAULT_FLUTE_TENANT}"


@pytest.fixture()
def mapping_env(monkeypatch):
    """按缺省 issuer=flute / tenant=default 解析（部署未配时）。"""
    monkeypatch.delenv(identity.FLUTE_ISSUER_ENV, raising=False)
    monkeypatch.delenv(identity.FLUTE_TENANT_ENV, raising=False)


def _mapping_db(path, bindings, *, uid="U-9", status="active", extra=()):
    conn = sqlite3.connect(str(path))
    conn.execute("""CREATE TABLE identities (uid TEXT PRIMARY KEY, kind TEXT, handle TEXT,
        display_name TEXT, status TEXT, framework TEXT, created_at TEXT, updated_at TEXT)""")
    conn.execute("""CREATE TABLE account_bindings (uid TEXT, channel TEXT, claim TEXT,
        external_id TEXT, scope TEXT, label TEXT, created_at TEXT, created_by TEXT,
        revoked_at TEXT, revoked_by TEXT)""")
    for row_uid, row_status in ((uid, status), *extra):
        conn.execute(
            "INSERT INTO identities VALUES (?,?,?,?,?,?,?,?)",
            (row_uid, "agent", f"h-{row_uid.lower()}", "d", row_status, "flute",
             "now", "now"),
        )
    for row_uid, channel, claim, external_id, *rest in bindings:
        conn.execute(
            "INSERT INTO account_bindings (uid, channel, claim, external_id, revoked_at)"
            " VALUES (?,?,?,?,?)",
            (row_uid, channel, claim, external_id, rest[0] if rest else None),
        )
    conn.commit()
    conn.close()
    return str(path)


def _flute_ledger(tmp_path, monkeypatch):
    ledger = tmp_path / "flute.db"
    ledger.write_text("")
    monkeypatch.setenv("SHEPHERD_MCP_FLUTE_DB", str(ledger))


def test_enrolled_mapping_resolves_via_flute_uid_and_kernel_uid(
    tmp_path, monkeypatch, flute_me, mapping_env
):
    db = _mapping_db(tmp_path / "identity.db",
                     [("U-9", ENROLLED_CHANNEL, "agent", "F-9")])
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", db)

    # 牧笛 uid（sub）→ 内核 uid
    by_flute = identity.resolve_session("F-9", flute_token="ftok")
    assert by_flute.uid == "U-9" and by_flute.flute_uid == "F-9"

    # 内核 uid → 牧笛 uid（反向解析同样认新映射）
    by_kernel = identity.resolve_session("U-9", flute_token="ftok")
    assert by_kernel.uid == "U-9" and by_kernel.flute_uid == "F-9"


def test_enrolled_mapping_resolves_via_flute_handle(
    tmp_path, monkeypatch, flute_me, mapping_env
):
    db = _mapping_db(tmp_path / "identity.db",
                     [("U-9", ENROLLED_CHANNEL, "agent", "F-9")])
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", db)
    _flute_ledger(tmp_path, monkeypatch)

    session = identity.resolve_session("agent-handle", flute_token="ftok")
    assert session.uid == "U-9" and session.handle == "agent-handle"
    assert session.flute_uid == "F-9"


def test_legacy_mapping_still_resolves_beside_enrolled_mapping_format(
    tmp_path, monkeypatch, flute_me, mapping_env
):
    """旧映射（channel='flute', claim='default'）不回归：即使库里还有新格式行也不受干扰。"""
    db = _mapping_db(
        tmp_path / "identity.db",
        [
            ("U-9", "flute", "default", "F-9"),
            ("U-8", ENROLLED_CHANNEL, "agent", "F-8"),
        ],
        extra=[("U-8", "active")],
    )
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", db)

    by_flute = identity.resolve_session("F-9", flute_token="ftok")
    assert by_flute.uid == "U-9" and by_flute.flute_uid == "F-9"
    by_kernel = identity.resolve_session("U-9", flute_token="ftok")
    assert by_kernel.uid == "U-9" and by_kernel.flute_uid == "F-9"


def test_dual_mappings_same_uid_are_usable(tmp_path, monkeypatch, flute_me, mapping_env):
    db = _mapping_db(
        tmp_path / "identity.db",
        [
            ("U-9", "flute", "default", "F-9"),
            ("U-9", ENROLLED_CHANNEL, "agent", "F-9"),
        ],
    )
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", db)

    session = identity.resolve_session("F-9", flute_token="ftok")
    assert session.uid == "U-9"
    reverse = identity.resolve_session("U-9", flute_token="ftok")
    assert reverse.uid == "U-9" and reverse.flute_uid == "F-9"


def test_dual_mappings_conflicting_uids_are_an_explicit_error(
    tmp_path, monkeypatch, flute_me, mapping_env
):
    """两条映射指向不同 uid ⇒ 显式错误，绝不选第一条。"""
    db = _mapping_db(
        tmp_path / "identity.db",
        [
            ("U-9", "flute", "default", "F-9"),
            ("U-8", ENROLLED_CHANNEL, "agent", "F-9"),
        ],
        extra=[("U-8", "active")],
    )
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", db)

    with pytest.raises(identity.IdentityError) as exc:
        identity.resolve_session("F-9", flute_token="ftok")
    message = str(exc.value)
    assert "不唯一" in message and "U-9" in message and "U-8" in message


def test_reverse_mapping_conflict_is_an_explicit_error(tmp_path, monkeypatch, mapping_env):
    """内核 uid 有两条不同外部 id 的映射 ⇒ 反向歧义，同样显式报错。"""
    db = _mapping_db(
        tmp_path / "identity.db",
        [
            ("U-9", ENROLLED_CHANNEL, "agent", "F-9"),
            ("U-9", ENROLLED_CHANNEL, "agent", "F-10"),
        ],
    )
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", db)
    monkeypatch.setenv("SHEPHERD_MCP_FLUTE_DB", str(tmp_path / "none.db"))

    with pytest.raises(identity.IdentityError) as exc:
        identity.resolve_session("U-9", flute_token="ftok")
    message = str(exc.value)
    assert "不唯一" in message and "F-9" in message and "F-10" in message


def test_enrolled_mapping_revoked_is_rejected(tmp_path, monkeypatch, flute_me, mapping_env):
    db = _mapping_db(
        tmp_path / "identity.db",
        [("U-9", ENROLLED_CHANNEL, "agent", "F-9", "2026-01-01T00:00:00Z")],
    )
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", db)
    _flute_ledger(tmp_path, monkeypatch)

    # 牧笛身份路径：撤销后等同未映射 ⇒ 拒绝
    with pytest.raises(identity.IdentityError) as exc:
        identity.resolve_session("F-9", flute_token="ftok")
    assert "没有映射到任何内核 uid" in str(exc.value)

    # 内核 uid 路径：没有活映射且不接受未验证的本机身份 ⇒ 拒绝
    with pytest.raises(identity.IdentityError):
        identity.resolve_session("U-9", flute_token="ftok")


def test_enrolled_mapping_to_disabled_identity_is_rejected(
    tmp_path, monkeypatch, flute_me, mapping_env
):
    db = _mapping_db(
        tmp_path / "identity.db",
        [("U-9", ENROLLED_CHANNEL, "agent", "F-9")],
        status="disabled",
    )
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", db)

    with pytest.raises(identity.IdentityError) as exc:
        identity.resolve_session("F-9", flute_token="ftok")
    assert "已停用" in str(exc.value)

    with pytest.raises(identity.IdentityError) as rev:
        identity.resolve_session("U-9", flute_token="ftok")
    assert "已停用" in str(rev.value)


def test_unmapped_agent_error_points_to_self_service_enrollment(
    tmp_path, monkeypatch, flute_me, mapping_env
):
    db = _mapping_db(tmp_path / "identity.db", [])
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", db)
    _flute_ledger(tmp_path, monkeypatch)

    with pytest.raises(identity.IdentityError) as exc:
        identity.resolve_session("agent-handle", flute_token="ftok")
    message = str(exc.value)
    assert "没有映射到任何内核 uid" in message
    assert "agent-enrollments" in message  # 新路径：自助注册
    assert "bind-flute" in message  # legacy 兜底仍在
    assert ENROLLED_CHANNEL in message  # 告诉运维按哪个渠道查


def test_enrolled_channel_follows_deployment_config(tmp_path, monkeypatch, flute_me):
    monkeypatch.delenv(identity.FLUTE_ISSUER_ENV, raising=False)
    monkeypatch.delenv(identity.FLUTE_TENANT_ENV, raising=False)
    db = _mapping_db(
        tmp_path / "identity.db",
        [("U-9", "workbench:acme", "agent", "F-9")],
    )
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", db)
    _flute_ledger(tmp_path, monkeypatch)

    # 缺省配置（flute:default）找不到 workbench:acme 的映射 ⇒ 拒绝
    with pytest.raises(identity.IdentityError) as exc:
        identity.resolve_session("F-9", flute_token="ftok")
    assert "没有映射到任何内核 uid" in str(exc.value)

    # 部署配置指向该渠道 ⇒ 解析成功
    monkeypatch.setenv(identity.FLUTE_ISSUER_ENV, "workbench")
    monkeypatch.setenv(identity.FLUTE_TENANT_ENV, "acme")
    session = identity.resolve_session("F-9", flute_token="ftok")
    assert session.uid == "U-9"


def test_enrolled_channel_rejects_malformed_config(tmp_path, monkeypatch, mapping_env):
    db = _mapping_db(tmp_path / "identity.db", [("U-9", ENROLLED_CHANNEL, "agent", "F-9")])
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", db)
    monkeypatch.setenv(identity.FLUTE_TENANT_ENV, "bad:tenant")

    with pytest.raises(identity.IdentityError) as exc:
        identity.resolve_session("F-9", flute_token="ftok")
    assert identity.FLUTE_TENANT_ENV in str(exc.value)


def test_enrolled_mapping_resolution_adds_no_tables_or_columns(
    tmp_path, monkeypatch, flute_me, mapping_env
):
    db = _mapping_db(tmp_path / "identity.db",
                     [("U-9", ENROLLED_CHANNEL, "agent", "F-9")])
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", db)

    def schema():
        conn = sqlite3.connect(db)
        try:
            tables = [r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
            )]
            cols = [tuple(r) for r in conn.execute("PRAGMA table_info(account_bindings)")]
            return tables, cols
        finally:
            conn.close()

    before = schema()
    assert identity.resolve_session("F-9", flute_token="ftok").uid == "U-9"
    assert schema() == before  # 解析只读：不建表、不加列


def test_flute_url_delegates_to_unified_resolver(monkeypatch):
    from shepherd import identity as kernel_identity

    monkeypatch.setattr(kernel_identity, "flute_api_base", lambda: "http://resolver/x")
    monkeypatch.setenv("SHEPHERD_FLUTE_URL", "http://legacy-unused")
    assert identity._flute_url() == "http://resolver/x"
