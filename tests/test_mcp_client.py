"""MCP 客户端层测试（config 解析 / 生命周期 / 缓存 / 租约 / 错误翻译）.

设计见：docs/design/mcp-client.md。

这里用**进程内 fake client**（``_FakeFactory`` / ``_FakeClient``）跑状态机与缓存/租约
语义 —— 不依赖 SDK、不建子进程、不打网络（真 stdio / 真 Streamable HTTP 的端到端在
``tests/test_mcp_client_transports.py``）。

钉死的契约：

1. **没配置 / 没启用 = 零副作用**：不建循环线程、不连接、不导入 SDK。
2. **按需连接 + 缓存命中不重连**：`discover` 第二次只回缓存；指纹变了才重建。
3. **租约保活**：`acquire_run` 期间不空闲关闭；租约归零后 idle TTL 到期才关。
4. **单 server 失败隔离**：一个 server 连不上不影响同 Profile 的其它 server。
5. **凭据不外泄**：错误文案 / 摘要 / 结果 payload 里都不出现 env/header 的**值**。
"""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import threading
import time
from types import SimpleNamespace
from typing import Any, Self

import pytest

from shepherd.config_schema import EXEMPT_PREFIXES, is_exempt
from shepherd.config_validator import (
    MCP_CONFIG_INVALID_CODE,
    UNKNOWN_KEY_CODE,
    validate_config,
)
from shepherd.mcp.client import (
    STATE_CLOSED,
    STATE_DISCONNECTED,
    STATE_IDLE,
    STATE_READY,
    MCPManager,
    require_sdk,
)
from shepherd.mcp.config import (
    MCPServerSpec,
    check_mcp_config,
    parse_mcp_config,
    redact_url,
)
from shepherd.mcp.errors import (
    MCPConfigError,
    MCPConnectionError,
    MCPError,
    MCPTimeoutError,
    MCPToolError,
    MCPUnavailableError,
    translate_error,
)

SECRET = "s3cr3t-token-value"


# ── fake client · 进程内假 MCP client ─────────────────────────────


class _FakeText:
    type = "text"

    def __init__(self, text: str) -> None:
        self.text = text


class _FakeResult:
    def __init__(self, content: list[Any], is_error: bool = False) -> None:
        self.content = content
        self.is_error = is_error


class _FakeTool:
    def __init__(
        self, name: str, description: str = "", read_only_hint: bool = False
    ) -> None:
        self.name = name
        self.title = None
        self.description = description
        self.input_schema = {"type": "object", "properties": {"text": {"type": "string"}}}
        self.annotations = (
            SimpleNamespace(read_only_hint=True) if read_only_hint else None
        )


class _FakeClient:
    """对外表面与 SDK ``Client`` 一致（async CM + list_*/call_tool + 能力声明）."""

    def __init__(self, spec: MCPServerSpec, factory: _FakeFactory) -> None:
        self.spec = spec
        self.factory = factory
        self.entered = False
        self.exited = False
        self.list_tools_calls = 0
        self.calls: list[tuple[str, dict[str, Any]]] = []

    # 懒lookup：测试可以在发现/调用之间改行为
    @property
    def behavior(self) -> dict[str, Any]:
        return self.factory.behaviors.get(self.spec.name, {})

    @property
    def server_capabilities(self) -> Any:
        caps = self.behavior.get("capabilities", {})
        return SimpleNamespace(
            tools=SimpleNamespace(),
            resources=SimpleNamespace() if "resources" in caps else None,
            prompts=SimpleNamespace() if "prompts" in caps else None,
        )

    @property
    def protocol_version(self) -> str:
        return "2025-06-18"

    async def __aenter__(self) -> Self:
        fail = self.behavior.get("fail_connect")
        if fail:
            self.factory.connect_failures += 1
            raise ConnectionError(str(fail))
        delay = float(self.behavior.get("connect_delay", 0.0))
        if delay:
            await asyncio.sleep(delay)
        self.entered = True
        self.factory.active += 1
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        self.exited = True
        if self.entered:
            self.factory.active -= 1

    # ── discovery 面 ──
    async def list_tools(self, *, cursor: str | None = None) -> Any:
        self.list_tools_calls += 1
        names = self.behavior.get("tools", ["echo", "slow"])
        tools = [
            _FakeTool(
                name, description=f"{name} tool", read_only_hint=(name == "echo")
            )
            for name in names
        ]
        return SimpleNamespace(tools=tools, next_cursor=None)

    async def list_resources(self, *, cursor: str | None = None) -> Any:
        items = [SimpleNamespace(uri="file:///a", name="a", description="", mime_type="text/plain")]
        return SimpleNamespace(resources=items, next_cursor=None)

    async def list_prompts(self, *, cursor: str | None = None) -> Any:
        arg = SimpleNamespace(name="topic", description="", required=True)
        items = [SimpleNamespace(name="greet", description="", arguments=[arg])]
        return SimpleNamespace(prompts=items, next_cursor=None)

    # ── 调用面 ──
    async def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> Any:
        arguments = dict(arguments or {})
        self.calls.append((name, arguments))
        handler = self.behavior.get("call_handler")
        if handler is not None:
            result = handler(name, arguments)
            if asyncio.iscoroutine(result):
                result = await result
            return result
        delay = float(self.behavior.get("call_delay", 0.0))
        if delay:
            await asyncio.sleep(delay)
        if name == "boom":
            raise RuntimeError("server exploded")
        return _FakeResult([_FakeText(f"ok:{name}")])


class _FakeFactory:
    """``client_factory`` 注入点：记建连次数 / 活跃连接数，按 server 配行为."""

    def __init__(self) -> None:
        self.clients: list[_FakeClient] = []
        self.behaviors: dict[str, dict[str, Any]] = {}
        self.attempts = 0
        self.active = 0
        self.connect_failures = 0

    def behavior(self, server: str, **kwargs: Any) -> None:
        self.behaviors[server] = kwargs

    def __call__(self, spec: MCPServerSpec) -> _FakeClient:
        self.attempts += 1
        client = _FakeClient(spec, self)
        self.clients.append(client)
        return client


# ── 配置夹具 · Config helpers ─────────────────────────────────────


def _stdio_entry(**overrides: Any) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "transport": "stdio",
        "command": "fake-mcp",
        "args": ["--stdio"],
        "timeout": 5,
    }
    entry.update(overrides)
    return entry


def _http_entry(**overrides: Any) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "transport": "streamable-http",
        "url": "https://mcp.example.test/mcp",
        "timeout": 5,
    }
    entry.update(overrides)
    return entry


def _config(servers: dict[str, Any] | None = None, **block: Any) -> dict[str, Any]:
    block.setdefault("idle_timeout_seconds", 300)
    block.setdefault("connect_timeout_seconds", 5)
    return {"mcp": {"servers": servers or {}, **block}}


def _manager(
    factory: _FakeFactory,
    config: dict[str, Any],
    env: dict[str, str] | None = None,
) -> MCPManager:
    return MCPManager(
        config_provider=lambda _profile: config,
        env_provider=lambda _profile: dict(env or {}),
        client_factory=factory,
    )


async def _eventually(predicate: Any, timeout: float = 3.0, interval: float = 0.02) -> bool:
    """轮询到 predicate 为真或超时（async 状态变化的等待助手）."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        await asyncio.sleep(interval)
    return bool(predicate())


def _mcp_threads() -> list[threading.Thread]:
    return [t for t in threading.enumerate() if t.name == "mcp-manager-loop"]


# ══════════════════════════════════════════════════════════════════
#  一、配置解析 · Config parsing
# ══════════════════════════════════════════════════════════════════


class TestConfigParse:
    """``parse_mcp_config`` / ``check_mcp_config`` 的判据."""

    def test_empty_config_gives_empty_settings(self) -> None:
        settings = parse_mcp_config({}, profile="p")
        assert settings.servers == {}
        assert settings.enabled_servers == ()
        assert settings.idle_timeout_seconds == 300
        assert settings.connect_timeout_seconds == 30

    def test_stdio_and_http_entries_parse(self) -> None:
        config = _config(
            {
                "local": _stdio_entry(env={"DEMO_TOKEN": "${DEMO_TOKEN}"}),
                "remote": _http_entry(
                    headers={"Authorization": "Bearer ${REMOTE_TOKEN}"},
                    enabled=False,
                ),
            }
        )
        settings = parse_mcp_config(
            config,
            profile="p",
            env={"DEMO_TOKEN": "tok-1", "REMOTE_TOKEN": "tok-2"},
        )
        local = settings.server("local")
        assert local is not None and local.transport == "stdio"
        assert local.env == {"DEMO_TOKEN": "tok-1"}
        assert local.summary()["target"]["command"] == "fake-mcp"
        assert local.tools_include is None and local.tools_exclude == ()

        remote = settings.server("remote")
        assert remote is not None and remote.transport == "streamable-http"
        assert remote.url == "https://mcp.example.test/mcp"
        # 已禁用的 server 不做插值（不连接、不以缺变量报错）：值原样保留
        assert remote.headers == {"Authorization": "Bearer ${REMOTE_TOKEN}"}
        assert remote.enabled is False
        # 禁用的 server 不进 enabled_servers
        assert [spec.name for spec in settings.enabled_servers] == ["local"]

    def test_transport_inferred_from_command_or_url(self) -> None:
        config = _config(
            {
                "a": {"command": "x", "timeout": 1},
                "b": {"url": "https://h.test/mcp", "timeout": 1},
            }
        )
        settings = parse_mcp_config(config, profile="p")
        assert settings.server("a").transport == "stdio"
        assert settings.server("b").transport == "streamable-http"

    def test_ambiguous_transport_is_explicit_error(self) -> None:
        config = _config({"both": {"command": "x", "url": "https://h.test/mcp"}})
        issues = check_mcp_config(config)
        assert any(i.path == "mcp.servers.both" and "transport" in i.message for i in issues)
        with pytest.raises(MCPConfigError) as exc_info:
            parse_mcp_config(config, profile="p")
        assert len(exc_info.value.issues) >= 1

    def test_unsupported_transport_reported(self) -> None:
        config = _config({"bad-srv": {"transport": "grpc", "url": "https://h.test/sse"}})
        issues = check_mcp_config(config)
        assert any(i.path.endswith(".transport") and "grpc" in i.message for i in issues)

    def test_sse_transport_accepted(self) -> None:
        config = _config({"sse-srv": {"transport": "sse", "url": "https://h.test/sse"}})
        issues = check_mcp_config(config)
        assert not issues

    def test_server_name_validation(self) -> None:
        bad = _config({"bad__name": _stdio_entry(), "has space": _stdio_entry()})
        issues = check_mcp_config(bad)
        paths = {i.path for i in issues}
        assert "mcp.servers.bad__name" in paths
        assert "mcp.servers.has space" in paths

    def test_unknown_fields_reported(self) -> None:
        config = _config(
            {"s": _stdio_entry(typo_field=True, tools={"include": [], "nope": []})},
            unknown_block_key=1,
        )
        issues = check_mcp_config(config)
        paths = {i.path for i in issues}
        assert "mcp.servers.s.typo_field" in paths
        assert "mcp.servers.s.tools.nope" in paths
        assert "mcp.unknown_block_key" in paths

    def test_stdio_rejects_http_fields_and_vice_versa(self) -> None:
        config = _config(
            {
                "l": _stdio_entry(url="https://h.test/mcp"),
                "r": _http_entry(command="x"),
            }
        )
        paths = {i.path for i in check_mcp_config(config)}
        assert "mcp.servers.l.url" in paths
        assert "mcp.servers.r.command" in paths

    def test_literal_credential_in_env_and_headers_rejected(self) -> None:
        config = _config(
            {
                "l": _stdio_entry(env={"DEMO_TOKEN": SECRET}),
                "r": _http_entry(headers={"Authorization": f"Bearer {SECRET}"}),
            }
        )
        issues = check_mcp_config(config)
        by_path = {i.path: i.message for i in issues}
        assert "mcp.servers.l.env.DEMO_TOKEN" in by_path
        assert "mcp.servers.r.headers.Authorization" in by_path
        assert all(SECRET not in i.message for i in issues)  # 报错文案不带值

    def test_credential_reference_allowed(self) -> None:
        config = _config(
            {
                "l": _stdio_entry(env={"DEMO_TOKEN": "${DEMO_TOKEN}", "PLAIN": "hello"}),
                "r": _http_entry(headers={"X-Api-Key": "${KEY}", "X-Trace": "1"}),
            }
        )
        assert check_mcp_config(config) == []

    def test_missing_env_var_is_explicit_error(self) -> None:
        config = _config({"l": _stdio_entry(env={"DEMO_TOKEN": "${DEMO_TOKEN}"})})
        with pytest.raises(MCPConfigError) as exc_info:
            parse_mcp_config(config, profile="p", env={})
        joined = "\n".join(exc_info.value.issues)
        assert "DEMO_TOKEN" in joined
        assert "mcp.servers.l.env.DEMO_TOKEN" in joined

    def test_malformed_placeholder_is_error(self) -> None:
        config = _config({"l": _stdio_entry(env={"DEMO_TOKEN": "${1BAD}"})})
        with pytest.raises(MCPConfigError):
            parse_mcp_config(config, profile="p", env={})

    def test_disabled_server_skips_interpolation(self) -> None:
        config = _config(
            {"l": _stdio_entry(enabled=False, env={"DEMO_TOKEN": "${NOT_SET_ANYWHERE}"})}
        )
        settings = parse_mcp_config(config, profile="p", env={})
        assert settings.server("l").enabled is False
        assert settings.enabled_servers == ()

    def test_url_with_placeholder_validated_after_interpolation(self) -> None:
        ok = _config({"r": _http_entry(url="https://${MCP_HOST}/mcp")})
        settings = parse_mcp_config(ok, profile="p", env={"MCP_HOST": "mcp.example.test"})
        assert settings.server("r").url == "https://mcp.example.test/mcp"

        bad = _config({"r": _http_entry(url="https://${MCP_HOST}/mcp")})
        with pytest.raises(MCPConfigError) as exc_info:
            parse_mcp_config(bad, profile="p", env={"MCP_HOST": "user:pw@h.test"})
        assert "内嵌凭据" in "\n".join(exc_info.value.issues)

    def test_url_with_embedded_credentials_rejected(self) -> None:
        config = _config({"r": _http_entry(url="https://user:pw@mcp.example.test/mcp")})
        assert any("内嵌凭据" in i.message for i in check_mcp_config(config))

    def test_tools_include_exclude_parsed(self) -> None:
        explicit_empty = parse_mcp_config(
            _config({"s": _stdio_entry(tools={"include": [], "exclude": ["danger"]})}),
            profile="p",
        ).server("s")
        assert explicit_empty.tools_include == ()  # 显式空表 ≠ 没写
        assert explicit_empty.tools_exclude == ("danger",)

        omitted = parse_mcp_config(_config({"s": _stdio_entry()}), profile="p").server("s")
        assert omitted.tools_include is None

    def test_timeout_and_seconds_validation(self) -> None:
        bad = _config(
            {
                "s": _stdio_entry(timeout=0),
                "t": _stdio_entry(timeout=True),
            },
            idle_timeout_seconds=-1,
            connect_timeout_seconds="30",
        )
        paths = {i.path for i in check_mcp_config(bad)}
        assert "mcp.servers.s.timeout" in paths
        assert "mcp.servers.t.timeout" in paths
        assert "mcp.idle_timeout_seconds" in paths
        assert "mcp.connect_timeout_seconds" in paths

    def test_summary_never_contains_secret_values(self) -> None:
        settings = parse_mcp_config(
            _config(
                {
                    "l": _stdio_entry(env={"DEMO_TOKEN": "${T}"}),
                    "r": _http_entry(headers={"Authorization": "Bearer ${T}"}),
                }
            ),
            profile="p",
            env={"T": SECRET},
        )
        blob = json.dumps([s.summary() for s in settings.servers.values()])
        assert SECRET not in blob
        assert "DEMO_TOKEN" in blob and "Authorization" in blob

    def test_fingerprint_tracks_interpolated_values(self) -> None:
        config = _config({"l": _stdio_entry(env={"DEMO_TOKEN": "${T}"})})
        a = parse_mcp_config(config, profile="p", env={"T": "one"}).server("l")
        b = parse_mcp_config(config, profile="p", env={"T": "one"}).server("l")
        c = parse_mcp_config(config, profile="p", env={"T": "two"}).server("l")
        assert a.fingerprint() == b.fingerprint()
        assert a.fingerprint() != c.fingerprint()

    def test_redact_url_strips_credentials_and_query(self) -> None:
        assert redact_url("https://u:p@h.test:8443/mcp?token=x#f") == "https://h.test:8443/mcp"


# ══════════════════════════════════════════════════════════════════
#  二、配置 schema / validator 接线 · Schema wiring
# ══════════════════════════════════════════════════════════════════

_BASE_CONFIG: dict[str, Any] = {
    "profile": {"id": "tester", "name": "Tester"},
    "model": {"default": "m1", "api_key_env": "TEST_KEY", "context_length": 128_000},
    "deployment": {"gateway_mode": "shared"},
    "security": {"approval_mode": "smart"},
}


class TestSchemaWiring:
    """``CONFIG_SCHEMA`` / ``EXEMPT_PREFIXES`` / ``validate_config`` 的三处接线."""

    def test_defaults_present(self) -> None:
        from shepherd.config_loader import DEFAULT_CONFIG

        assert DEFAULT_CONFIG["mcp"]["servers"] == {}
        assert DEFAULT_CONFIG["mcp"]["idle_timeout_seconds"] == 300
        assert DEFAULT_CONFIG["mcp"]["connect_timeout_seconds"] == 30

    def test_mcp_keys_registered_in_schema(self) -> None:
        from shepherd.config_schema import CONFIG_SCHEMA

        for key in ("mcp.servers", "mcp.idle_timeout_seconds", "mcp.connect_timeout_seconds"):
            assert key in CONFIG_SCHEMA

    def test_servers_namespace_exempt_but_block_keys_are_not(self) -> None:
        assert "mcp.servers." in EXEMPT_PREFIXES
        assert is_exempt("mcp.servers.local.env.DEMO_TOKEN") is True
        assert is_exempt("mcp.idle_timeout_seconds") is False

    def test_validate_reports_mcp_config_invalid(self) -> None:
        config = dict(_BASE_CONFIG)
        config["mcp"] = {"servers": {"bad": {"transport": "stdio", "command": ""}}}
        issues = validate_config(config)
        mcp_issues = [i for i in issues if i.code == MCP_CONFIG_INVALID_CODE]
        assert len(mcp_issues) == 1
        assert mcp_issues[0].severity == "error"
        assert mcp_issues[0].path == "mcp.servers.bad.command"

    def test_valid_mcp_config_has_no_mcp_issue_and_no_unknown_key(self) -> None:
        config = dict(_BASE_CONFIG)
        config["mcp"] = _config({"local": _stdio_entry(env={"DEMO_TOKEN": "${T}"})})["mcp"]
        issues = validate_config(config)
        assert [i for i in issues if i.code in (MCP_CONFIG_INVALID_CODE, UNKNOWN_KEY_CODE)] == []


# ══════════════════════════════════════════════════════════════════
#  三、错误翻译 · Error translation
# ══════════════════════════════════════════════════════════════════


class TestTranslateError:
    """``translate_error`` 是唯一翻译点：幂等 / 异常组 / 分类."""

    def test_own_errors_pass_through(self) -> None:
        original = MCPToolError("x", code=7, server="s", tool="t")
        assert translate_error(original) is original

    def test_timeout_error(self) -> None:
        err = translate_error(TimeoutError("late"), profile="p", server="s", tool="t")
        assert isinstance(err, MCPTimeoutError)
        assert err.tool == "t" and err.server == "s" and err.profile == "p"

    def test_connection_shaped(self) -> None:
        for exc in (ConnectionError("refused"), OSError("no such file"), EOFError("eof")):
            assert isinstance(translate_error(exc, server="s"), MCPConnectionError)

    def test_exception_group_flattened(self) -> None:
        group = ExceptionGroup("anyio", [ValueError("v"), TimeoutError("t")])
        assert isinstance(translate_error(group, server="s"), MCPTimeoutError)
        nested = ExceptionGroup("outer", [ExceptionGroup("inner", [ConnectionError("c")])])
        assert isinstance(translate_error(nested, server="s"), MCPConnectionError)

    def test_unknown_error_with_tool_is_tool_error(self) -> None:
        err = translate_error(RuntimeError("boom"), profile="p", server="s", tool="t")
        assert isinstance(err, MCPToolError) and err.tool == "t"
        assert "boom" in str(err)

    def test_unknown_error_without_tool_is_connection_error(self) -> None:
        assert isinstance(
            translate_error(RuntimeError("boom"), server="s"), MCPConnectionError
        )

    def test_sdk_jsonrpc_error_becomes_tool_error(self) -> None:
        pytest.importorskip("mcp")
        from mcp.shared.exceptions import MCPError as SdkMCPError

        sdk_error = SdkMCPError(code=-32602, message="invalid params")
        err = translate_error(sdk_error, profile="p", server="s", tool="t")
        assert isinstance(err, MCPToolError)
        assert err.code == -32602
        assert "invalid params" in str(err)
        # 无 tool（discovery / 连接路径）⇒ 落到基类 MCPError，不冒充工具错误
        plain = translate_error(sdk_error, profile="p", server="s")
        assert type(plain) is MCPError
        assert "invalid params" in str(plain)

    def test_require_sdk_reports_unavailable(self, monkeypatch: pytest.MonkeyPatch) -> None:
        import shepherd.mcp.client as client_module

        monkeypatch.setattr(client_module, "_sdk_version", lambda: "1.9.0")
        with pytest.raises(MCPUnavailableError) as exc_info:
            require_sdk()
        assert "版本不符" in str(exc_info.value)

    def test_require_sdk_ok_with_pinned_version(self) -> None:
        pytest.importorskip("mcp")
        assert require_sdk() == "2.0.0"


# ══════════════════════════════════════════════════════════════════
#  四、零副作用 · Zero side effects without MCP
# ══════════════════════════════════════════════════════════════════


class TestNoSideEffects:
    """没配置 MCP 时不建线程 / 不连接 · Nothing happens unless asked."""

    async def test_no_servers_creates_no_loop_thread(self) -> None:
        factory = _FakeFactory()
        manager = _manager(factory, _config({}))
        result = await manager.discover("p")
        assert result.ok and result.servers == ()
        assert factory.attempts == 0
        assert manager._loop is None
        assert _mcp_threads() == []
        await manager.shutdown()

    async def test_only_disabled_servers_creates_no_loop_thread(self) -> None:
        factory = _FakeFactory()
        manager = _manager(factory, _config({"off": _stdio_entry(enabled=False)}))
        result = await manager.discover("p")
        assert result.ok and result.servers == ()
        assert factory.attempts == 0
        assert manager._loop is None
        await manager.shutdown()

    def test_sdk_not_imported_by_importing_client_layer(self) -> None:
        """新进程里 import 客户端层不得把 ``mcp`` SDK 拉进来（延迟导入铁律）."""
        code = (
            "import sys, shepherd, shepherd.mcp.client, shepherd.mcp.config, "
            "shepherd.mcp.errors; print('mcp' in sys.modules)"
        )
        proc = subprocess.run(
            [sys.executable, "-c", code], capture_output=True, text=True, timeout=120, check=False
        )
        assert proc.returncode == 0, proc.stderr
        assert proc.stdout.strip() == "False", proc.stdout


# ══════════════════════════════════════════════════════════════════
#  五、生命周期 · On-demand lifecycle
# ══════════════════════════════════════════════════════════════════


class TestLifecycle:
    """懒连接 → 缓存命中 → 指纹失效重建 → 空闲关闭 → 重连."""

    async def test_discover_connects_once_and_caches(self) -> None:
        factory = _FakeFactory()
        manager = _manager(factory, _config({"local": _stdio_entry()}))
        try:
            first = await manager.discover("p")
            assert factory.attempts == 1
            local = first.server("local")
            assert local is not None and local.ok and local.metadata is not None
            assert local.metadata.tool_names() == ("echo", "slow")
            assert local.metadata.tools[0]["read_only_hint"] is True
            assert local.metadata.tools[1]["read_only_hint"] is False
            assert local.state == STATE_IDLE

            # 第二次 discover：缓存命中 ⇒ 不再建连、不再 list_tools
            second = await manager.discover("p")
            assert factory.attempts == 1
            assert factory.clients[0].list_tools_calls == 1
            assert second.server("local").metadata.tool_names() == ("echo", "slow")

            # call_tool 复用同一条连接（idle → ready → idle）
            result = await manager.call_tool("p", "local", "echo", {"text": "hi"})
            assert result.is_error is False and result.text == "ok:echo"
            assert factory.attempts == 1
            assert manager.status("p")[0].state == STATE_IDLE
        finally:
            await manager.shutdown()

    async def test_discover_refresh_bypasses_cache_not_connection(self) -> None:
        """``refresh=True`` 只绕缓存重拉元数据；连接仍复用（建连贵、元数据便宜）."""
        factory = _FakeFactory()
        manager = _manager(factory, _config({"local": _stdio_entry()}))
        try:
            await manager.discover("p")
            await manager.discover("p", refresh=True)
            assert factory.clients[0].list_tools_calls == 2
            assert factory.attempts == 1
            assert factory.active == 1
        finally:
            await manager.shutdown()

    async def test_fingerprint_change_reconnects(self) -> None:
        factory = _FakeFactory()
        config = _config({"local": _stdio_entry(env={"DEMO_TOKEN": "${T}"})})
        env = {"T": "one"}
        manager = MCPManager(
            config_provider=lambda _p: config,
            env_provider=lambda _p: dict(env),
            client_factory=factory,
        )
        try:
            first = await manager.discover("p")
            fp_one = manager.status("p")[0].fingerprint
            assert first.server("local").ok

            env["T"] = "two"
            second = await manager.discover("p")
            assert second.server("local").ok
            assert factory.attempts == 2
            assert factory.clients[0].exited is True
            assert factory.clients[1].spec.env["DEMO_TOKEN"] == "two"
            fp_two = manager.status("p")[0].fingerprint
            assert fp_two != fp_one
        finally:
            await manager.shutdown()

    async def test_tool_call_triggers_connection_without_prior_discover(self) -> None:
        factory = _FakeFactory()
        manager = _manager(factory, _config({"local": _stdio_entry()}))
        try:
            assert factory.attempts == 0
            result = await manager.call_tool("p", "local", "echo", {"text": "x"})
            assert result.text == "ok:echo"
            assert factory.attempts == 1
        finally:
            await manager.shutdown()

    async def test_disabled_server_call_is_tool_error(self) -> None:
        factory = _FakeFactory()
        manager = _manager(factory, _config({"off": _stdio_entry(enabled=False)}))
        try:
            with pytest.raises(MCPToolError):
                await manager.call_tool("p", "off", "echo")
            with pytest.raises(MCPToolError):
                await manager.call_tool("p", "missing", "echo")
            assert factory.attempts == 0
        finally:
            await manager.shutdown()

    async def test_call_timeout_translated_and_connection_kept(self) -> None:
        factory = _FakeFactory()
        factory.behavior("local", call_delay=1.0)
        manager = _manager(factory, _config({"local": _stdio_entry(timeout=0.1)}))
        try:
            with pytest.raises(MCPTimeoutError) as exc_info:
                await manager.call_tool("p", "local", "echo", {"text": "slow"})
            assert exc_info.value.timeout == pytest.approx(0.1)
            assert exc_info.value.tool == "echo"
            assert factory.attempts == 1
            # 连接保留：下次调用不重建
            factory.behavior("local")
            result = await manager.call_tool("p", "local", "echo", {"text": "fast"})
            assert result.text == "ok:echo"
            assert factory.attempts == 1
        finally:
            await manager.shutdown()

    async def test_tool_exception_translated_to_tool_error(self) -> None:
        factory = _FakeFactory()
        manager = _manager(factory, _config({"local": _stdio_entry()}))
        try:
            with pytest.raises(MCPToolError) as exc_info:
                await manager.call_tool("p", "local", "boom", {})
            assert exc_info.value.tool == "boom"
            assert "exploded" in str(exc_info.value)
        finally:
            await manager.shutdown()

    async def test_is_error_result_is_returned_not_raised(self) -> None:
        factory = _FakeFactory()
        factory.behavior(
            "local",
            call_handler=lambda name, args: _FakeResult(
                [_FakeText("tool failed: bad input")], is_error=True
            ),
        )
        manager = _manager(factory, _config({"local": _stdio_entry()}))
        try:
            result = await manager.call_tool("p", "local", "echo", {"text": ""})
            assert result.is_error is True
            assert result.text == "tool failed: bad input"
            assert result.to_payload()["is_error"] is True
        finally:
            await manager.shutdown()

    async def test_capabilities_resources_and_prompts_normalized(self) -> None:
        factory = _FakeFactory()
        factory.behavior("local", capabilities={"resources", "prompts"})
        manager = _manager(factory, _config({"local": _stdio_entry()}))
        try:
            result = await manager.discover("p")
            metadata = result.server("local").metadata
            assert metadata.resources[0]["uri"] == "file:///a"
            assert metadata.prompts[0]["arguments"][0]["required"] is True
        finally:
            await manager.shutdown()

    async def test_failure_isolated_per_server(self) -> None:
        factory = _FakeFactory()
        factory.behavior("broken", fail_connect="connection refused")
        manager = _manager(
            factory,
            _config({"broken": _stdio_entry(), "healthy": _stdio_entry()}),
        )
        try:
            result = await manager.discover("p")
            assert result.ok is True
            broken = result.server("broken")
            healthy = result.server("healthy")
            assert broken.ok is False and "connection refused" in broken.error
            assert broken.state == STATE_CLOSED
            assert healthy.ok is True and healthy.metadata.tool_names() == ("echo", "slow")

            # 健康 server 照常可用；失败 server 抛翻译后的连接错误
            assert (await manager.call_tool("p", "healthy", "echo")).text == "ok:echo"
            with pytest.raises(MCPConnectionError):
                await manager.call_tool("p", "broken", "echo")
            statuses = {s.server: s for s in manager.status("p")}
            assert statuses["broken"].last_error
            assert statuses["healthy"].state == STATE_IDLE
        finally:
            await manager.shutdown()

    async def test_config_error_does_not_raise_from_discover(self) -> None:
        factory = _FakeFactory()
        manager = _manager(factory, _config({"local": _stdio_entry(env={"API_TOKEN": SECRET})}))
        try:
            result = await manager.discover("p")
            assert result.ok is False and "API_TOKEN" in result.error
            assert SECRET not in result.error
            assert factory.attempts == 0
            assert manager._loop is None
            assert manager.profile_error("p")
            with pytest.raises(MCPConfigError):
                await manager.call_tool("p", "local", "echo")
        finally:
            await manager.shutdown()

    async def test_error_texts_never_leak_secret_values(self) -> None:
        factory = _FakeFactory()
        factory.behavior("local", fail_connect="boom")
        manager = _manager(
            factory,
            _config(
                {
                    "local": _stdio_entry(
                        env={"DEMO_TOKEN": "${T}"},
                        args=["--token", "${T}"],
                    )
                }
            ),
            env={"T": SECRET},
        )
        try:
            result = await manager.discover("p")
            assert SECRET not in json.dumps(result.to_payload())
            assert SECRET not in json.dumps([s.to_payload() for s in manager.status("p")])
            with pytest.raises(MCPConnectionError) as exc_info:
                await manager.call_tool("p", "local", "echo")
            assert SECRET not in str(exc_info.value)
        finally:
            await manager.shutdown()


# ══════════════════════════════════════════════════════════════════
#  六、租约与空闲关闭 · Leases & idle TTL
# ══════════════════════════════════════════════════════════════════


class TestLeasesAndIdle:
    """租约保活 / 归零后才计 idle TTL / 到期关闭 / 按需重连."""

    async def test_lease_prevents_idle_close(self) -> None:
        factory = _FakeFactory()
        manager = _manager(factory, _config({"local": _stdio_entry()}, idle_timeout_seconds=0.15))
        try:
            assert await manager.acquire_run("p") == 1
            await manager.discover("p")
            assert manager.status("p")[0].state == STATE_READY

            await asyncio.sleep(0.4)  # 远超 idle TTL
            assert factory.active == 1
            assert manager.status("p")[0].state == STATE_READY
            assert (await manager.call_tool("p", "local", "echo")).text == "ok:echo"
            assert factory.attempts == 1

            # 租约归零 ⇒ 进入 idle ⇒ TTL 到期关闭
            assert await manager.release_run("p") == 0
            assert await _eventually(
                lambda: manager.status("p")[0].state == STATE_CLOSED, timeout=3.0
            )
            assert factory.clients[0].exited is True
            assert factory.active == 0

            # 之后按需重连
            result = await manager.call_tool("p", "local", "echo")
            assert result.text == "ok:echo"
            assert factory.attempts == 2
        finally:
            await manager.shutdown()

    async def test_idle_timer_only_starts_when_lease_released(self) -> None:
        factory = _FakeFactory()
        manager = _manager(factory, _config({"local": _stdio_entry()}, idle_timeout_seconds=0.15))
        try:
            await manager.acquire_run("p")
            await manager.discover("p")
            await asyncio.sleep(0.3)
            assert factory.active == 1  # 租约在 ⇒ 不计时
            await manager.release_run("p")
            assert await _eventually(lambda: factory.active == 0, timeout=3.0)
        finally:
            await manager.shutdown()

    async def test_multiple_leases_must_all_be_released(self) -> None:
        factory = _FakeFactory()
        manager = _manager(factory, _config({"local": _stdio_entry()}, idle_timeout_seconds=0.1))
        try:
            assert await manager.acquire_run("p") == 1
            assert await manager.acquire_run("p") == 2
            await manager.discover("p")
            assert manager.lease_count("p") == 2

            assert await manager.release_run("p") == 1
            await asyncio.sleep(0.3)
            assert factory.active == 1  # 还有一份租约 ⇒ 不关闭

            assert await manager.release_run("p") == 0
            assert await _eventually(lambda: factory.active == 0, timeout=3.0)

            # 多余的 release 不为负
            assert await manager.release_run("p") == 0
            assert manager.lease_count("p") == 0
        finally:
            await manager.shutdown()

    async def test_acquire_run_resumes_idle_connection(self) -> None:
        factory = _FakeFactory()
        manager = _manager(factory, _config({"local": _stdio_entry()}, idle_timeout_seconds=0.4))
        try:
            await manager.discover("p")
            assert manager.status("p")[0].state == STATE_IDLE
            await manager.acquire_run("p")
            assert await _eventually(
                lambda: manager.status("p")[0].state == STATE_READY, timeout=2.0
            )
            await asyncio.sleep(0.6)  # 已 ready，不应再被 TTL 关闭
            assert factory.active == 1
            await manager.release_run("p")
        finally:
            await manager.shutdown()

    async def test_concurrent_calls_share_one_connection(self) -> None:
        factory = _FakeFactory()
        manager = _manager(factory, _config({"local": _stdio_entry()}))
        try:
            results = await asyncio.gather(
                *(
                    manager.call_tool("p", "local", "echo", {"text": str(i)})
                    for i in range(5)
                )
            )
            assert [r.text for r in results] == ["ok:echo"] * 5
            assert factory.attempts == 1  # 单飞 + 复用
        finally:
            await manager.shutdown()

    async def test_concurrent_discover_single_flight(self) -> None:
        factory = _FakeFactory()
        factory.behavior("local", connect_delay=0.15)
        manager = _manager(factory, _config({"local": _stdio_entry()}))
        try:
            results = await asyncio.gather(*(manager.discover("p") for _ in range(3)))
            assert all(r.server("local").ok for r in results)
            assert factory.attempts == 1
        finally:
            await manager.shutdown()

    async def test_shutdown_closes_connections_and_stops_thread(self) -> None:
        factory = _FakeFactory()
        manager = _manager(factory, _config({"local": _stdio_entry()}))
        await manager.discover("p")
        assert factory.active == 1
        assert manager.status("p")[0].state == STATE_IDLE

        await manager.shutdown()
        assert factory.clients[0].exited is True
        assert factory.active == 0
        assert manager._loop is None
        assert _mcp_threads() == []
        await manager.shutdown()  # 幂等

    async def test_failed_connect_isolated_and_state_closed(self) -> None:
        factory = _FakeFactory()
        factory.behavior("local", fail_connect="nope")
        manager = _manager(factory, _config({"local": _stdio_entry()}))
        try:
            result = await manager.discover("p")
            assert result.server("local").ok is False
            assert factory.active == 0
            status = manager.status("p")[0]
            assert status.state in (STATE_CLOSED, STATE_DISCONNECTED)
            assert status.last_error
        finally:
            await manager.shutdown()
