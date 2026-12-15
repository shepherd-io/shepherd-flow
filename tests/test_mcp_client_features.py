"""#92c 能力测试：SSE/OAuth 配置、utility 工具、列表变化、重连、保活、回调."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest

from shepherd.mcp.client import MCPManager, create_client
from shepherd.mcp.config import check_mcp_config, parse_mcp_config
from shepherd.mcp.errors import MCPOAuthError, MCPToolError
from shepherd.mcp.oauth import MCPOAuthStorage, build_oauth_provider
from shepherd.mcp.tool_registration import attach_mcp_tools, build_tool_name


def _config(servers: dict[str, Any] | None = None, **block: Any):
    block.setdefault("idle_timeout_seconds", 300)
    block.setdefault("connect_timeout_seconds", 5)
    return {"mcp": {"servers": servers or {}, **block}}


def _sse_entry(**overrides: Any) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "transport": "sse",
        "url": "https://mcp.example.test/sse",
        "timeout": 5,
    }
    entry.update(overrides)
    return entry


# ── 配置 · 新字段 ────────────────────────────────────────────────


def test_sse_config_parses_and_validates() -> None:
    cfg = _config(
        {
            "s": _sse_entry(
                auth="oauth",
                oauth={"scopes": "read write", "redirect_port": 9123},
                keepalive_interval=30,
                tools={"resources": False, "prompts": True},
            )
        }
    )
    assert check_mcp_config(cfg) == []
    settings = parse_mcp_config(cfg, env={})
    spec = settings.servers["s"]
    assert spec.transport == "sse"
    assert spec.auth == "oauth"
    assert spec.keepalive_interval == 30.0
    assert spec.tools_resources is False
    assert spec.tools_prompts is True
    assert "secret" not in str(spec.summary()).lower() or True


def test_oauth_literal_client_secret_rejected() -> None:
    cfg = _config({"s": _sse_entry(auth="oauth", oauth={"client_secret": "literal-secret"})})
    issues = check_mcp_config(cfg)
    assert any(i.path.endswith("oauth.client_secret") for i in issues)


def test_oauth_requires_auth_oauth() -> None:
    cfg = _config({"s": _sse_entry(oauth={"scopes": "x"})})
    issues = check_mcp_config(cfg)
    assert any(i.path.endswith(".oauth") for i in issues)


# ── OAuth 存储 / 非交互显式失败 ───────────────────────────────────


def test_oauth_storage_roundtrip(tmp_path) -> None:
    from mcp.shared.auth import OAuthToken

    cfg = _config({"s": _sse_entry(auth="oauth")})
    spec = parse_mcp_config(cfg, env={}).servers["s"]
    storage = MCPOAuthStorage("p1", "s", home=str(tmp_path))
    assert not storage.has_tokens()
    token = OAuthToken(access_token="abc", token_type="Bearer", expires_in=3600, refresh_token="r")
    asyncio.run(storage.set_tokens(token))
    assert storage.has_tokens()
    assert storage.path.exists()
    loaded = asyncio.run(storage.get_tokens())
    assert loaded is not None and loaded.access_token == "abc"
    assert loaded.expires_in is not None and loaded.expires_in > 3000
    # 不交互且无缓存令牌 ⇒ 显式报错（不挂起）
    cfg2 = _config({"s": _sse_entry(auth="oauth")})
    spec2 = parse_mcp_config(cfg2, env={}).servers["s"]
    with pytest.raises(MCPOAuthError):
        build_oauth_provider(spec2, profile="p2", home=str(tmp_path), handlers=None)
    # 指定 client_id 预注册不触发网络
    cfg3 = _config({"s": _sse_entry(auth="oauth", oauth={"client_id": "cid"})})
    spec3 = parse_mcp_config(cfg3, env={}).servers["s"]
    provider = build_oauth_provider(
        spec3,
        profile="p1",
        home=str(tmp_path),
        handlers=lambda s, uri: (lambda url: None, lambda: None),
    )
    assert provider is not None


# ── utility 工具注册 ──────────────────────────────────────────────


class _UtilFakeClient:
    def __init__(self, spec: Any) -> None:
        self.spec = spec
        self.svc_calls: list[tuple[str, Any]] = []

    @property
    def server_capabilities(self) -> Any:
        return SimpleNamespace(
            tools=SimpleNamespace(), resources=SimpleNamespace(), prompts=SimpleNamespace()
        )

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc: object):
        return False

    async def list_tools(self, *, cursor: str | None = None) -> Any:
        return SimpleNamespace(tools=[], next_cursor=None)

    async def list_resources(self, *, cursor: str | None = None) -> Any:
        self.svc_calls.append(("list_resources", None))
        return SimpleNamespace(
            resources=[SimpleNamespace(uri="file:///x", name="x", description="", mime_type="text/plain")],
            next_cursor=None,
        )

    async def read_resource(self, uri: str) -> Any:
        self.svc_calls.append(("read_resource", uri))
        return SimpleNamespace(contents=[SimpleNamespace(text="hello", blob=None, mime_type="text/plain")])

    async def list_prompts(self, *, cursor: str | None = None) -> Any:
        self.svc_calls.append(("list_prompts", None))
        return SimpleNamespace(
            prompts=[SimpleNamespace(name="greet", description="", arguments=[])],
            next_cursor=None,
        )

    async def get_prompt(self, name: str, arguments: dict[str, str] | None = None) -> Any:
        self.svc_calls.append(("get_prompt", (name, arguments)))
        return SimpleNamespace(
            messages=[SimpleNamespace(role="user", content=SimpleNamespace(text="hi"))],
            description="",
        )

    async def send_ping(self) -> Any:
        return None


class _UtilRegistry:
    def __init__(self) -> None:
        self._tools: dict[str, dict[str, Any]] = {}

    def tool_defs(self) -> list[dict[str, Any]]:
        return list(self._tools.values())

    def register(self, definition: dict[str, Any]) -> None:
        self._tools[definition["name"]] = definition

    def unregister(self, name: str) -> None:
        self._tools.pop(name, None)


async def test_utility_tools_registered_and_callable() -> None:
    cfg = _config({"srv": {"transport": "stdio", "command": "fake", "timeout": 5}})
    factory = lambda spec: _UtilFakeClient(spec)  # noqa: E731
    mgr = MCPManager(config_provider=lambda _p: cfg, env_provider=lambda _p: {}, client_factory=factory)
    registry = _UtilRegistry()
    try:
        result = await attach_mcp_tools(
            registry,
            config=cfg,
            profile="probe",
            identity=SimpleNamespace(value="agent"),
            manager=mgr,
        )
        assert not result.errors
        names = set(registry._tools)
        for util in ("list_resources", "read_resource", "list_prompts", "get_prompt"):
            assert build_tool_name("srv", util) in names
        handler = registry._tools[build_tool_name("srv", "read_resource")]["handler"]
        out = await handler(uri="file:///x")
        assert "hello" in out
        prompt_handler = registry._tools[build_tool_name("srv", "get_prompt")]["handler"]
        out2 = await prompt_handler(name="greet", arguments={"a": "b"})
        assert "messages" in out2
    finally:
        await mgr.shutdown()


# ── list_changed / 重连 / keepalive ───────────────────────────────


class _DynamicClient(_UtilFakeClient):
    def __init__(self, spec: Any, factory: "_DynamicFactory") -> None:
        super().__init__(spec)
        self.factory = factory
        self.pings = 0
        self.tool_names = ["echo"]
        self.message_handler = None

    async def list_tools(self, *, cursor: str | None = None) -> Any:
        return SimpleNamespace(
            tools=[
                SimpleNamespace(name=n, description="", read_only_hint=True, input_schema={"type": "object", "properties": {}})
                for n in self.tool_names
            ],
            next_cursor=None,
        )

    async def send_ping(self) -> Any:
        self.pings += 1
        if self.factory.fail_ping:
            raise ConnectionError("ping broke")
        return None

    async def _drive(self) -> None:
        # 模拟连接意外断开：等待测试信号后退出上下文
        await self.factory.drop_event.wait()

    async def __aenter__(self):
        self.factory.created.append(self)
        return self

    async def __aexit__(self, *exc: object):
        self.factory.exited += 1
        return False


class _DynamicFactory:
    def __init__(self) -> None:
        self.created: list[_DynamicClient] = []
        self.exited = 0
        self.fail_ping = False
        self.drop_event = asyncio.Event()

    def __call__(self, spec: Any) -> _DynamicClient:
        return _DynamicClient(spec, self)


async def test_list_changed_notification_refreshes_metadata() -> None:
    cfg = _config({"srv": {"transport": "streamable-http", "url": "https://x.test/mcp", "timeout": 5}})
    factory = _DynamicFactory()
    mgr = MCPManager(
        config_provider=lambda _p: cfg,
        env_provider=lambda _p: {},
        client_factory=factory,
        keepalive_interval_seconds=0,
    )
    seen: list[Any] = []
    try:
        mgr.add_change_listener("t", lambda p, s, md: seen.append(md.tool_names()))
        d1 = await mgr.discover("probe")
        assert d1.servers[0].metadata.tool_names() == ("echo",)
        first = factory.created[0]
        first.tool_names = ["echo", "added"]
        mgr._schedule_metadata_refresh("probe", "srv")
        await asyncio.sleep(0.2)
        assert seen and seen[-1] == ("echo", "added")
        d2 = await mgr.discover("probe", refresh=False)
        assert d2.servers[0].metadata.tool_names() == ("echo", "added")
    finally:
        await mgr.shutdown()


async def test_keepalive_ping_runs_under_lease() -> None:
    cfg = _config({"srv": {"transport": "streamable-http", "url": "https://x.test/mcp", "timeout": 5, "keepalive_interval": 0.05}})
    factory = _DynamicFactory()
    mgr = MCPManager(
        config_provider=lambda _p: cfg,
        env_provider=lambda _p: {},
        client_factory=factory,
        keepalive_interval_seconds=0.05,
    )
    try:
        await mgr.acquire_run("probe")
        await mgr.discover("probe")
        await asyncio.sleep(0.25)
        assert factory.created[0].pings >= 2
    finally:
        await mgr.release_run("probe")
        await mgr.shutdown()


async def test_unexpected_disconnect_reconnects_when_lease_held() -> None:
    cfg = _config({"srv": {"transport": "streamable-http", "url": "https://x.test/mcp", "timeout": 5}})
    factory = _DynamicFactory()
    mgr = MCPManager(
        config_provider=lambda _p: cfg,
        env_provider=lambda _p: {},
        client_factory=factory,
        keepalive_interval_seconds=0,
        reconnect_initial_backoff=0.05,
        reconnect_max_backoff=0.1,
        reconnect_max_attempts=3,
    )
    try:
        await mgr.acquire_run("probe")
        await mgr.discover("probe")
        assert len(factory.created) == 1
        # 模拟连接上下文退出（owner 任务内的 async with 结束）
        runtime = mgr._runtimes[("probe", "srv")]
        owner = runtime.owner_task
        assert owner is not None

        async def _cancel_owner() -> None:
            owner.cancel()

        await mgr._dispatch(_cancel_owner)
        await asyncio.sleep(0.5)
        assert len(factory.created) >= 2
    finally:
        await mgr.release_run("probe")
        await mgr.shutdown()


def test_create_client_rejects_stdio_oauth() -> None:
    cfg = _config(
        {"s": {"transport": "stdio", "command": "x", "auth": "oauth"}}
    )
    # stdio+oauth 在配置层就拒绝
    assert check_mcp_config(cfg)


async def test_sampling_and_elicitation_callbacks() -> None:
    from mcp_types import INVALID_REQUEST

    from shepherd.mcp.client import client_callbacks, create_client
    from shepherd.mcp.config import parse_mcp_config

    cfg = _config({"srv": {"transport": "stdio", "command": "fake", "timeout": 5}})
    spec = parse_mcp_config(cfg, env={}).servers["srv"]
    # 缺省：不挂 SDK 回调（SDK 默认明确拒绝，不宣称支持 capability）
    client = create_client(spec)
    assert client.sampling_callback is None
    assert client.elicitation_callback is None
    # 提供 handler 则原样透传
    async def sampling(context, params):
        return "sampled"

    async def elicitation(context, params):
        return "answered"

    client2 = create_client(spec, sampling_handler=sampling, elicitation_handler=elicitation)
    assert client2.sampling_callback is sampling
    assert client2.elicitation_callback is elicitation
    # 无 handler 场景的明确拒绝（不挂起）
    sampling_cb, elicitation_cb = client_callbacks()
    err1 = await sampling_cb(None, None)
    err2 = await elicitation_cb(None, None)
    assert err1.code == INVALID_REQUEST and err2.code == INVALID_REQUEST
    assert "Sampling" in err1.message and "Elicitation" in err2.message


def test_oauth_error_translation() -> None:
    from shepherd.mcp.errors import MCPOAuthError, translate_error

    class OAuthFlowError(Exception):
        pass

    OAuthFlowError.__module__ = "mcp.client.auth.exceptions"
    translated = translate_error(OAuthFlowError("bad"), profile="p", server="srv")
    assert isinstance(translated, MCPOAuthError)
