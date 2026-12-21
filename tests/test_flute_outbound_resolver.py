"""#85：所有出站 Flute 调用统一收口到 ``identity.flute_api_base()``。

覆盖：

  ① web 通道（``im.flute_call`` / ``flute_upload`` / ``server._flute_json``）
     只设 ``SHEPHERD_FLUTE_ENDPOINT`` 时就打到远端
  ② MCP ``_flute_me`` 的 ``/api/v1/me`` 校验跟随同一 resolver
  ③ notify 桥默认走 resolver；显式 ``--flute-url`` 覆盖仍然优先
  ④ legacy 环境变量（``SHEPHERD_FLUTE_URL`` / ``FLUTE_URL``）只在 resolver
     内部兼容，带一次性 deprecation warning
  ⑤ resolver 在**调用时**读取，不在 import 期冻结（同一进程改 env 立即生效）

⚠️ 本文件只用本地 HTTP 桩，不联网。
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sqlite3
import threading
from argparse import Namespace
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from shepherd import identity
from shepherd.mcp import identity as mcp_identity
from shepherd.notify.__main__ import _bridge_config, main as notify_main
from shepherd.plugins.platforms.web import im, server

HOST = "127.0.0.1"


class _FakeFlute(BaseHTTPRequestHandler):
    """记录所有请求的假牧笛：按路径返回最小 JSON。"""

    seen: list[dict] = []
    me_token = "tok"
    me_uid = "U-9"

    def _record(self, method: str):
        length = int(self.headers.get("Content-Length", "0") or 0)
        raw = self.rfile.read(length) if length else b""
        self.seen.append(
            {
                "method": method,
                "path": self.path,
                "auth": self.headers.get("Authorization", ""),
                "body": raw,
            }
        )

    def _reply(self, code: int, payload):
        data = json.dumps(payload, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):  # noqa: N802
        self._record("GET")
        if self.path == "/api/v1/agents":
            self._reply(200, [{"agent_id": "a1", "display_name": "A1"}])
        elif self.path == "/api/v1/me":
            if self.headers.get("Authorization", "") == f"Bearer {self.me_token}":
                self._reply(200, {"uid": self.me_uid, "handle": "h",
                                  "kind": "agent", "status": "active"})
            else:
                self._reply(401, {"error": "bad token"})
        else:
            self._reply(404, {"error": "not found"})

    def do_POST(self):  # noqa: N802
        self._record("POST")
        if self.path == "/api/v1/messages":
            self._reply(201, {"id": "m-1", "status": "pending"})
        elif self.path == "/api/v1/files":
            self._reply(201, {"file_id": "f1", "name": "a.bin", "size": 1})
        else:
            self._reply(404, {"error": "not found"})

    def log_message(self, *args):
        return


@pytest.fixture()
def flute():
    _FakeFlute.seen = []
    httpd = HTTPServer((HOST, 0), _FakeFlute)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    origin = f"http://{HOST}:{httpd.server_port}"
    try:
        yield origin
    finally:
        httpd.shutdown()
        httpd.server_close()


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    """跑测机器上的真实环境不得影响这些断言。"""
    monkeypatch.delenv("SHEPHERD_FLUTE_ENDPOINT", raising=False)
    monkeypatch.delenv("SHEPHERD_FLUTE_URL", raising=False)
    monkeypatch.delenv("FLUTE_URL", raising=False)
    monkeypatch.setattr(identity, "_legacy_flute_env_warned", False)
    monkeypatch.setattr(
        "shepherd.config_loader.load_profile_config", lambda *a, **kw: {}
    )


def _run(coro):
    return asyncio.run(coro)


# ══════════════════════════════════════════════════════════════════════
# ① web 通道
# ══════════════════════════════════════════════════════════════════════


def test_web_im_flute_call_hits_remote_endpoint(monkeypatch, flute):
    monkeypatch.setenv("SHEPHERD_FLUTE_ENDPOINT", flute)

    status, payload = _run(im.flute_call("GET", "/api/v1/agents", token="tok"))

    assert status == 200 and payload[0]["agent_id"] == "a1"
    assert _FakeFlute.seen[-1]["path"] == "/api/v1/agents"


def test_web_server_flute_json_hits_remote_endpoint(monkeypatch, flute):
    monkeypatch.setenv("SHEPHERD_FLUTE_ENDPOINT", flute)

    status, rows = _run(server._flute_json("/api/v1/agents", "tok"))

    assert status == 200 and rows == [{"agent_id": "a1", "display_name": "A1"}]
    assert _FakeFlute.seen[-1]["path"] == "/api/v1/agents"
    assert _FakeFlute.seen[-1]["auth"] == "Bearer tok"


def test_web_im_file_upload_hits_remote_endpoint(monkeypatch, flute):
    monkeypatch.setenv("SHEPHERD_FLUTE_ENDPOINT", flute)

    status, payload = _run(
        im.flute_upload("tok", "multipart/form-data; boundary=x", b"--x--", 5)
    )

    assert status == 201 and payload["file_id"] == "f1"
    assert _FakeFlute.seen[-1]["path"] == "/api/v1/files"


def test_web_modules_have_no_module_level_flute_url():
    assert not hasattr(im, "FLUTE_URL")
    assert not hasattr(server, "FLUTE_URL")
    for mod in (im, server):
        source = inspect_source(mod)
        assert "127.0.0.1:8765" not in source
        assert "localhost:8765" not in source


def inspect_source(mod) -> str:
    import inspect

    return inspect.getsource(mod)


# ══════════════════════════════════════════════════════════════════════
# ② MCP
# ══════════════════════════════════════════════════════════════════════


def test_mcp_flute_me_uses_the_shared_resolver(monkeypatch, flute):
    monkeypatch.setenv("SHEPHERD_FLUTE_ENDPOINT", flute)

    assert mcp_identity._flute_url() == flute + "/api/v1"
    me = mcp_identity._flute_me("tok")

    assert me["uid"] == _FakeFlute.me_uid
    assert _FakeFlute.seen[-1]["path"] == "/api/v1/me"


def test_mcp_does_not_read_legacy_env_directly():
    import inspect
    import re

    source = inspect.getsource(mcp_identity)
    assert not re.search(
        r"environ(?:\.get)?\(?\[?[\"'](?:SHEPHERD_FLUTE_URL|FLUTE_URL)[\"']", source
    )
    assert "127.0.0.1:8765" not in source


# ══════════════════════════════════════════════════════════════════════
# ③ notify 桥
# ══════════════════════════════════════════════════════════════════════


def _flow_db(path) -> str:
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
    conn.execute(
        "INSERT INTO domain_events(id, action, resource_type, resource_id, actor_uid,"
        " payload_json) VALUES (1,'task.dispatched','task','T-1','HUMAN-1',?)",
        (json.dumps({"assignee_uid": "AGENT-1"}),),
    )
    conn.commit()
    conn.close()
    return str(path)


def _identity_db(path) -> str:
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
    conn.execute(
        "INSERT INTO identities VALUES ('AGENT-1','agent','h','d','active','flute','now','now')"
    )
    conn.execute(
        "INSERT INTO account_bindings (uid, channel, claim, external_id, created_at)"
        " VALUES ('AGENT-1','flute','default','FLUTE-1','now')"
    )
    conn.commit()
    conn.close()
    return str(path)


def _notify_env(tmp_path, monkeypatch, *, file_url: str = ""):
    flow = _flow_db(tmp_path / "flow.db")
    ident = _identity_db(tmp_path / "identity.db")
    cfg = tmp_path / "notify.json"
    payload = {
        "flute_token": "tok",
        "state_db": str(tmp_path / "notify.db"),
        "events": ["task.dispatched"],
    }
    if file_url:
        payload["flute_url"] = file_url
    cfg.write_text(json.dumps(payload), encoding="utf-8")
    monkeypatch.setenv("SHEPHERD_FLOW_DB_PATH", flow)
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", ident)
    monkeypatch.setenv("SHEPHERD_NOTIFY_CONFIG", str(cfg))
    return cfg


def test_notify_bridge_defaults_to_resolver(tmp_path, monkeypatch, flute):
    _notify_env(tmp_path, monkeypatch)
    monkeypatch.setenv("SHEPHERD_FLUTE_ENDPOINT", flute)

    rc = notify_main(["once"])

    assert rc == 0
    posts = [r for r in _FakeFlute.seen if r["method"] == "POST"]
    assert posts and posts[-1]["path"] == "/api/v1/messages"
    assert posts[-1]["auth"] == "Bearer tok"


def test_notify_explicit_cli_override_wins(tmp_path, monkeypatch, flute):
    _notify_env(tmp_path, monkeypatch)
    # resolver 指向一个不可达端口；显式 --flute-url 必须优先
    monkeypatch.setenv("SHEPHERD_FLUTE_ENDPOINT", "http://127.0.0.1:1")

    rc = notify_main(["once", "--flute-url", flute])

    assert rc == 0
    posts = [r for r in _FakeFlute.seen if r["method"] == "POST"]
    assert posts and posts[-1]["path"] == "/api/v1/messages"


def test_notify_bridge_config_reads_resolver_at_call_time(monkeypatch):
    args = Namespace(flute_url="", flute_token="tok", interval=0.0, dry_run=False)
    monkeypatch.setenv("SHEPHERD_FLUTE_ENDPOINT", "http://flute-a.example:9000")
    assert _bridge_config(args, {}).flute_url == "http://flute-a.example:9000/api/v1"

    monkeypatch.setenv("SHEPHERD_FLUTE_ENDPOINT", "http://flute-b.example:9000")
    assert _bridge_config(args, {}).flute_url == "http://flute-b.example:9000/api/v1"

    # 显式参数仍然优先于 resolver
    assert (
        _bridge_config(Namespace(flute_url="http://explicit.example:1",
                                 flute_token="tok", interval=0.0, dry_run=False), {})
        .flute_url
        == "http://explicit.example:1"
    )


def test_notify_modules_do_not_read_legacy_env():
    import inspect
    import re

    from shepherd.notify import __main__ as notify_main_mod
    from shepherd.notify import bridge

    for mod in (notify_main_mod, bridge):
        source = inspect.getsource(mod)
        assert not re.search(
            r"environ(?:\.get)?\(?\[?[\"'](?:SHEPHERD_FLUTE_URL|FLUTE_URL)[\"']", source
        )
        assert "127.0.0.1:8765" not in source


# ══════════════════════════════════════════════════════════════════════
# ④ legacy 环境变量（只在 resolver 内部兼容 + 一次性警告）
# ══════════════════════════════════════════════════════════════════════


def test_legacy_env_is_honoured_with_one_time_deprecation_warning(monkeypatch, caplog):
    monkeypatch.setenv("SHEPHERD_FLUTE_URL", "http://legacy.example:8765")

    with caplog.at_level(logging.WARNING, logger=identity.logger.name):
        assert identity.flute_api_base() == "http://legacy.example:8765/api/v1"
        assert identity.flute_api_base() == "http://legacy.example:8765/api/v1"

    warnings = [r for r in caplog.records if "SHEPHERD_FLUTE_ENDPOINT" in r.getMessage()]
    assert len(warnings) == 1, "deprecation warning 只应打一次"
    assert "SHEPHERD_FLUTE_URL" in warnings[0].getMessage()


def test_legacy_flute_url_alias_is_honoured(monkeypatch):
    monkeypatch.setenv("FLUTE_URL", "http://legacy-web.example:8765")
    assert identity.flute_api_base() == "http://legacy-web.example:8765/api/v1"


def test_canonical_env_beats_legacy(monkeypatch):
    monkeypatch.setenv("SHEPHERD_FLUTE_URL", "http://legacy.example:8765")
    monkeypatch.setenv("FLUTE_URL", "http://legacy-web.example:8765")
    monkeypatch.setenv("SHEPHERD_FLUTE_ENDPOINT", "https://canonical.example")
    assert identity.flute_api_base() == "https://canonical.example/api/v1"


# ══════════════════════════════════════════════════════════════════════
# ⑤ 调用时读取，不在 import 期冻结
# ══════════════════════════════════════════════════════════════════════


def test_resolver_is_read_at_call_time_not_frozen(monkeypatch, flute):
    # 模块早已 import；这里第一次设 env
    monkeypatch.setenv("SHEPHERD_FLUTE_ENDPOINT", flute)
    assert _run(im.flute_call("GET", "/api/v1/agents", token="tok"))[0] == 200
    assert server._flute_json  # imported before env was set

    monkeypatch.delenv("SHEPHERD_FLUTE_ENDPOINT", raising=False)
    assert identity.flute_api_base() == "http://127.0.0.1:8765/api/v1"


def test_flute_api_url_does_not_double_the_version_suffix(monkeypatch):
    monkeypatch.setenv("SHEPHERD_FLUTE_ENDPOINT", "https://flute.example.com")
    assert identity.flute_api_url("/api/v1/agents") == "https://flute.example.com/api/v1/agents"
    assert identity.flute_api_url("/agents") == "https://flute.example.com/api/v1/agents"
    assert (
        identity.flute_api_url("/api/v1/conversations/c1/stream?after_id=1")
        == "https://flute.example.com/api/v1/conversations/c1/stream?after_id=1"
    )
