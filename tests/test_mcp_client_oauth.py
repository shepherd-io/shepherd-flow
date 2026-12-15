"""OAuth 端到端测试：本地 mock OAuth + Streamable HTTP server（无外网、无真凭据）."""

from __future__ import annotations

import asyncio
import subprocess
import sys
import time
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import pytest

from shepherd.mcp.client import MCPManager
from shepherd.mcp.config import parse_mcp_config
from shepherd.mcp.oauth import MCPOAuthStorage, build_oauth_provider
from shepherd.mcp.errors import MCPOAuthError

pytestmark = pytest.mark.skipif(
    not __import__("importlib").util.find_spec("mcp"),
    reason="需要 MCP SDK",
)


MOCK_SERVER = r'''
import asyncio
import base64
import hashlib
import json
import sys
from urllib.parse import parse_qs, urlparse

import uvicorn
from starlette.applications import Starlette
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import JSONResponse, RedirectResponse, Response
from starlette.routing import Route

from mcp.server.mcpserver import MCPServer
from mcp_types import ToolAnnotations

PORT = int(sys.argv[1])
BASE = f"http://127.0.0.1:{PORT}"
TOKEN_LOG = sys.argv[2]
VALID_TOKEN = "tok-access-1"
REFRESH_TOKEN = "tok-refresh-1"
REFRESHED_TOKEN = "tok-access-refreshed"
CLIENT_ID = "mock-client"
CODES = {}
TOKENS = {VALID_TOKEN}
REFRESH_TOKENS = {REFRESH_TOKEN}

mcp_server = MCPServer("oauth-stub")


@mcp_server.tool(annotations=ToolAnnotations(read_only_hint=True))
def echo(text: str) -> str:
    """Echo text."""
    return "oauth:" + text


def log_event(event, **extra):
    with open(TOKEN_LOG, "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"event": event, **extra}) + "\n")


def prm(request):
    return JSONResponse(
        {
            "resource": f"{BASE}/mcp",
            "authorization_servers": [BASE],
            "scopes_supported": ["mcp"],
            "bearer_methods_supported": ["header"],
        }
    )


def asm(request):
    return JSONResponse(
        {
            "issuer": BASE,
            "authorization_endpoint": f"{BASE}/authorize",
            "token_endpoint": f"{BASE}/token",
            "registration_endpoint": f"{BASE}/register",
            "response_types_supported": ["code"],
            "grant_types_supported": ["authorization_code", "refresh_token"],
            "token_endpoint_auth_methods_supported": ["none", "client_secret_post"],
            "code_challenge_methods_supported": ["S256"],
            "scopes_supported": ["mcp"],
        }
    )


async def register(request):
    body = await request.json()
    log_event("register", body=body)
    redirect_uris = body.get("redirect_uris") or [f"{BASE}/callback"]
    payload = {
        "client_id": CLIENT_ID,
        "redirect_uris": redirect_uris,
        "grant_types": body.get("grant_types") or ["authorization_code", "refresh_token"],
        "response_types": body.get("response_types") or ["code"],
        "token_endpoint_auth_method": body.get("token_endpoint_auth_method") or "none",
        "client_name": body.get("client_name") or "test",
    }
    if body.get("scope"):
        payload["scope"] = body.get("scope")
    return JSONResponse(payload, status_code=201)


async def authorize(request):
    q = request.query_params
    code = "code-123"
    CODES[code] = {
        "challenge": q.get("code_challenge", ""),
        "method": q.get("code_challenge_method", "S256"),
        "redirect_uri": q.get("redirect_uri", ""),
        "client_id": q.get("client_id", ""),
    }
    log_event("authorize", client_id=q.get("client_id"), challenge=q.get("code_challenge"))
    loc = f"{q.get('redirect_uri')}?code={code}&state={q.get('state', '')}"
    return RedirectResponse(loc, status_code=302)


async def token(request):
    form = await request.form()
    grant = form.get("grant_type")
    log_event("token", grant=grant)
    if grant == "authorization_code":
        code = form.get("code")
        entry = CODES.get(code)
        if not entry:
            return JSONResponse({"error": "invalid_grant"}, status_code=400)
        verifier = form.get("code_verifier", "")
        digest = base64.urlsafe_b64encode(
            hashlib.sha256(verifier.encode()).digest()
        ).decode().rstrip("=")
        if entry["method"] == "S256" and digest != entry["challenge"]:
            return JSONResponse({"error": "invalid_grant"}, status_code=400)
        return JSONResponse(
            {
                "access_token": VALID_TOKEN,
                "token_type": "Bearer",
                "expires_in": 3600,
                "refresh_token": REFRESH_TOKEN,
                "scope": "mcp",
            }
        )
    if grant == "refresh_token":
        if form.get("refresh_token") not in REFRESH_TOKENS:
            return JSONResponse({"error": "invalid_grant"}, status_code=400)
        return JSONResponse(
            {
                "access_token": REFRESHED_TOKEN,
                "token_type": "Bearer",
                "expires_in": 3600,
                "refresh_token": "tok-refresh-2",
                "scope": "mcp",
            }
        )
    return JSONResponse({"error": "unsupported_grant_type"}, status_code=400)


class RequireAuthMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request, call_next):
        path = request.url.path
        if path == "/mcp" or path.startswith("/mcp/"):
            auth = request.headers.get("authorization", "")
            token_value = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
            if token_value not in TOKENS and token_value != REFRESHED_TOKEN:
                return JSONResponse(
                    {"error": "unauthorized"},
                    status_code=401,
                    headers={
                        "WWW-Authenticate": (
                            f'Bearer resource_metadata="{BASE}/.well-known/oauth-protected-resource/mcp"'
                        )
                    },
                )
        return await call_next(request)


app = mcp_server.streamable_http_app(json_response=True)
for route in [
    Route("/.well-known/oauth-protected-resource", prm),
    Route("/.well-known/oauth-protected-resource/mcp", prm),
    Route("/.well-known/oauth-authorization-server", asm),
    Route("/.well-known/openid-configuration", asm),
    Route("/register", register, methods=["POST"]),
    Route("/authorize", authorize, methods=["GET"]),
    Route("/token", token, methods=["POST"]),
]:
    app.router.routes.append(route)
app.add_middleware(RequireAuthMiddleware)

uvicorn.run(app, host="127.0.0.1", port=PORT, log_level="warning")
'''


def _free_port() -> int:
    import socket

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _wait_port(port: int, timeout: float = 20.0) -> bool:
    import socket

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.settimeout(0.5)
            if sock.connect_ex(("127.0.0.1", port)) == 0:
                return True
        time.sleep(0.05)
    return False


def _read_log(path: Path) -> list[dict[str, Any]]:
    import json

    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line]


@pytest.fixture
def mock_oauth_server(tmp_path: Path):
    stub = tmp_path / "mock_oauth_server.py"
    stub.write_text(MOCK_SERVER, encoding="utf-8")
    log = tmp_path / "oauth_events.jsonl"
    port = _free_port()
    proc = subprocess.Popen([sys.executable, str(stub), str(port), str(log)])
    try:
        assert _wait_port(port), "mock OAuth/MCP server 没起来"
        yield port, log
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)


def _config(port: int, **server_overrides: Any) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "transport": "streamable-http",
        "url": f"http://127.0.0.1:{port}/mcp",
        "timeout": 5,
        "auth": "oauth",
        "oauth": {"scopes": ["mcp"], "redirect_uri": "http://127.0.0.1:65500/callback"},
    }
    entry.update(server_overrides)
    return {
        "mcp": {
            "idle_timeout_seconds": 300,
            "connect_timeout_seconds": 10,
            "servers": {"remote": entry},
        }
    }


async def test_oauth_full_authorization_flow_and_call(
    mock_oauth_server, tmp_path: Path
) -> None:
    import httpx2

    port, log = mock_oauth_server
    code_holder: dict[str, str] = {}

    def handlers_factory(spec, redirect_uri):
        async def redirect_handler(authorization_url: str) -> None:
            async with httpx2.AsyncClient(follow_redirects=False) as client:
                resp = await client.get(authorization_url)
            location = resp.headers.get("location", "")
            q = parse_qs(urlparse(location).query)
            code_holder["code"] = q.get("code", [""])[0]
            code_holder["state"] = q.get("state", [""])[0]

        async def callback_handler():
            from mcp.shared.auth import AuthorizationCodeResult

            return AuthorizationCodeResult(
                code=code_holder.get("code", ""),
                state=code_holder.get("state", ""),
            )

        return redirect_handler, callback_handler

    config = _config(port)
    mgr = MCPManager(
        config_provider=lambda _p: config,
        env_provider=lambda _p: {},
        home=str(tmp_path),
        oauth_handlers=handlers_factory,
        keepalive_interval_seconds=0,
    )
    try:
        result = await mgr.discover("p")
        server = result.server("remote")
        assert server is not None and server.ok, server
        assert server.metadata.tool_names() == ("echo",)
        res = await mgr.call_tool("p", "remote", "echo", {"text": "hi"})
        assert res.is_error is False
        assert res.text == "oauth:hi"
    finally:
        await mgr.shutdown()

    events = [e["event"] for e in _read_log(log)]
    assert "authorize" in events and "token" in events
    assert "register" in events
    storage_path = tmp_path / "mcp-oauth" / "p" / "remote.json"
    assert storage_path.exists()
    assert storage_path.stat().st_mode & 0o600 == 0o600
    import json

    data = json.loads(storage_path.read_text())
    assert data["tokens"]["access_token"] == "tok-access-1"
    assert data["client_info"]["client_id"] == "mock-client"


async def test_oauth_refresh_uses_cached_tokens_without_interaction(
    mock_oauth_server, tmp_path: Path
) -> None:
    from mcp.shared.auth import OAuthToken

    port, log = mock_oauth_server
    config = _config(port, oauth={"client_id": "mock-client", "scopes": ["mcp"]})
    spec = parse_mcp_config(config, env={}).servers["remote"]
    storage = MCPOAuthStorage("p", "remote", home=str(tmp_path))
    await storage.set_tokens(
        OAuthToken(
            access_token="expired-token",
            token_type="Bearer",
            expires_in=0,
            refresh_token="tok-refresh-1",
        )
    )

    def must_not_interact(spec, redirect_uri):
        async def redirect_handler(url: str) -> None:
            raise AssertionError("refresh 路径不应触发交互授权")

        async def callback_handler():
            raise AssertionError("refresh 路径不应触发交互授权")

        return redirect_handler, callback_handler

    mgr = MCPManager(
        config_provider=lambda _p: config,
        env_provider=lambda _p: {},
        home=str(tmp_path),
        oauth_handlers=must_not_interact,
        keepalive_interval_seconds=0,
    )
    try:
        result = await mgr.discover("p")
        server = result.server("remote")
        assert server is not None and server.ok, server
        res = await mgr.call_tool("p", "remote", "echo", {"text": "ok"})
        assert res.is_error is False
        assert res.text == "oauth:ok"
    finally:
        await mgr.shutdown()

    events = _read_log(log)
    assert any(e["event"] == "token" and e["grant"] == "refresh_token" for e in events)
    assert not any(e["event"] == "authorize" for e in events)


def test_oauth_noninteractive_without_tokens_fails_explicitly(tmp_path: Path) -> None:
    config = _config(12345)
    spec = parse_mcp_config(config, env={}).servers["remote"]
    with pytest.raises(MCPOAuthError) as exc_info:
        build_oauth_provider(spec, profile="p", home=str(tmp_path), handlers=None)
    assert "不可交互" in str(exc_info.value)
    assert "tok-" not in str(exc_info.value)
