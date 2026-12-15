"""MCP 客户端连接管理器 · In-process MCP client manager with on-demand lifecycle.

设计见：docs/design/mcp-client.md（§ 生命周期 / § 缓存 / § 安全边界）。

为什么是「独立后台事件循环线程 + 同步化 API」：

- 工具执行层（``tools/registry.py``）与审计/审批是**同步**调用面；让它自己
  ``asyncio.run()`` 跑一次 MCP 往返，既贵（连接上下文随 run 结束被拆掉，丢
  stdio 子进程 / HTTP 会话）又和核心 loop 的事件循环打架。
- 所以客户端连接**归一个进程内的后台事件循环线程所有**；调用方用
  ``await manager.discover(...)`` / ``await manager.call_tool(...)`` 跨线程投递，
  连接跨 run 复用、按需建立、空闲关闭。
- **按需**：进程启动不建线程、不连任何 server；没有 ``mcp.servers`` 配置时，
  本层不产生任何副作用（与接线前逐字一致）。

状态机（按 ``(profile, server)`` 隔离）::

    disconnected ──首次 discovery / 首次实际调用──▶ connecting ──▶ ready
                                                                   │
                                          release_run（租约归零）    ▼
                                                                 idle ──idle TTL 到期──▶ closed
                                                                                              │
                                                         （下次需要时按需重连）└──▶ connecting

- **租约**：``acquire_run`` / ``release_run`` 是引用计数；租约 > 0 时连接不进入 idle。
- **缓存**：tools / resources / prompts 元数据按 ``(profile, server)`` 缓存，指纹
  含整份 server 配置（含插值后的凭据）—— 换令牌 / 换命令即指纹变，连接重建、缓存失效。
- **故障隔离**：单个 server 的连接 / 发现失败只落成该 server 的结果错误，永不抛到
  agent turn；只有 ``call_tool`` 会抛本层异常（``MCPError`` 子类）。
- **超时 / 错误翻译**：唯一翻译点在 ``mcp/errors.py::translate_error``。

环境变量: 子进程的环境只含 SDK 的白名单继承变量 + ``spec.env``（``${VAR}`` 已插值），
**不**把智能体的整个 ``os.environ`` 透传给外部 MCP server（凭据最小可见面）。
"""

from __future__ import annotations

import asyncio
import logging
import threading
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any, Self

from .config import (
    DEFAULT_CALL_TIMEOUT_SECONDS,
    TRANSPORT_SSE,
    TRANSPORT_STDIO,
    TRANSPORT_STREAMABLE_HTTP,
    MCPServerSpec,
    MCPSettings,
    parse_mcp_config,
    resolve_env,
)
from .errors import (
    MCPConfigError,
    MCPConnectionError,
    MCPError,
    MCPOAuthError,
    MCPTimeoutError,
    MCPToolError,
    MCPUnavailableError,
    translate_error,
)

logger = logging.getLogger(__name__)

#: 钉死的 SDK 版本（``pyproject.toml`` 同一版；大线 = ``2``）· Pinned SDK line.
MCP_SDK_PIN = "2.0.0"
MCP_SDK_MAJOR = "2"

# ── 状态常量 · Lifecycle states ───────────────────────────────────

STATE_DISCONNECTED = "disconnected"
STATE_CONNECTING = "connecting"
STATE_READY = "ready"
STATE_IDLE = "idle"
STATE_CLOSED = "closed"

#: 对外的状态取值 · Public state names.
STATES: tuple[str, ...] = (
    STATE_DISCONNECTED,
    STATE_CONNECTING,
    STATE_READY,
    STATE_IDLE,
    STATE_CLOSED,
)

#: 关闭连接时等 owner 任务收尾的上限（秒）；超时则 cancel。
_CLOSE_TIMEOUT_SECONDS = 10.0

#: discovery 翻页上限（防御性：cursor 原地打转 / 恶意 server 无限翻页）。
_DISCOVERY_PAGE_LIMIT = 20

#: SSE 事件间隔读超时（秒）—— SSE server 可能静默数分钟；Hermes 同值。
_SSE_READ_TIMEOUT_SECONDS = 300.0
#: keepalive 探活 RPC 的超时（秒）· Timeout for the keepalive probe RPC.
_KEEPALIVE_RPC_TIMEOUT_SECONDS = 30.0
#: keepalive 默认间隔（秒；仅 HTTP 家族默认开启）· Default keepalive interval.
DEFAULT_KEEPALIVE_INTERVAL_SECONDS = 180.0
#: 断线重连的指数退避参数 · Reconnect exponential backoff defaults.
DEFAULT_RECONNECT_INITIAL_BACKOFF_SECONDS = 0.5
DEFAULT_RECONNECT_MAX_BACKOFF_SECONDS = 30.0
DEFAULT_RECONNECT_MAX_ATTEMPTS = 5

#: 列表变化通知的方法名 · list_changed notification methods.
_LIST_CHANGED_METHODS = frozenset(
    {
        "notifications/tools/list_changed",
        "notifications/prompts/list_changed",
        "notifications/resources/list_changed",
    }
)


# ── SDK 可用性与传输构造 · SDK availability & transport builders ──


def _sdk_version() -> str | None:
    """已安装的 ``mcp`` 发行版版本（拿不到返回 ``None``）· Installed SDK version."""
    from importlib.metadata import PackageNotFoundError, version

    try:
        return version("mcp")
    except PackageNotFoundError:
        return None


def require_sdk() -> str:
    """确保 MCP SDK 可导入且版本大线正确；否则抛 :class:`MCPUnavailableError`.

    **显式可见，不静默降级**：SDK 缺失或版本线不对时，配了 ``mcp.servers`` 的
    Profile 必须看到一条明确错误，而不是「悄悄没有 MCP 工具」。

    Returns:
        SDK 版本字符串（如 ``"2.0.0"``）。

    Raises:
        MCPUnavailableError: 未安装 / 导入期异常 / 大版本不符。
    """
    try:
        import mcp as _mcp  # noqa: F401 - 只验证可导入，实际用法在各延迟导入处
    except Exception as exc:  # 缺失 / 导入期异常都按「不可用」报
        raise MCPUnavailableError(
            f"MCP SDK 不可用（需要 mcp=={MCP_SDK_PIN}）：{type(exc).__name__}: {exc}"
        ) from exc

    installed = _sdk_version()
    if not installed or not installed.startswith(f"{MCP_SDK_MAJOR}."):
        raise MCPUnavailableError(
            f"MCP SDK 版本不符：需要 {MCP_SDK_MAJOR}.x（钉 {MCP_SDK_PIN}），"
            f"实际 {installed or '未知'}"
        )
    return installed


def build_stdio_params(spec: MCPServerSpec) -> Any:
    """stdio 子进程参数 · stdio server parameters (no env passthrough).

    ``env`` 只带 ``spec.env``（``${VAR}`` 已插值）；SDK 的 stdio 客户端自身只继承
    它的白名单继承变量（``DEFAULT_INHERITED_ENV_VARS``）—— 本层**不**把智能体的
    整个 ``os.environ`` 塞进去。
    """
    from mcp.client.stdio import StdioServerParameters

    return StdioServerParameters(
        command=spec.command,
        args=list(spec.args),
        env=dict(spec.env) or None,
        cwd=spec.cwd or None,
    )


def build_http_client(spec: MCPServerSpec, *, auth: Any = None) -> Any:
    """HTTP 家族的 ``httpx2`` 客户端（带超时）· HTTP client for the transport.

    超时分配：``connect`` = 连接超时；``read`` / ``write`` = 单次调用超时；``pool``
    = 连接超时。headers 只来自 ``spec.headers``（``${VAR}`` 已插值）；``auth`` 是
    OAuth provider（``auth: oauth`` 时由 :mod:`shepherd.mcp.oauth` 构造）。
    """
    import httpx2

    return httpx2.AsyncClient(
        headers=dict(spec.headers),
        auth=auth,
        follow_redirects=True,
        timeout=httpx2.Timeout(
            connect=spec.connect_timeout,
            read=spec.timeout,
            write=spec.timeout,
            pool=spec.connect_timeout,
        ),
    )


@asynccontextmanager
async def _open_transport(spec: MCPServerSpec, *, oauth_auth: Any = None) -> AsyncIterator[Any]:
    """按 spec 打开传输并 yield ``TransportStreams`` · Transport context manager."""
    require_sdk()
    if spec.transport == TRANSPORT_STDIO:
        from mcp.client.stdio import stdio_client

        async with stdio_client(build_stdio_params(spec)) as streams:
            yield streams
        return

    if spec.transport == TRANSPORT_STREAMABLE_HTTP:
        from mcp.client.streamable_http import streamable_http_client

        http_client = build_http_client(spec, auth=oauth_auth)
        async with (
            http_client,
            streamable_http_client(spec.url, http_client=http_client) as streams,
        ):
            yield streams
        return

    if spec.transport == TRANSPORT_SSE:
        from mcp.client.sse import sse_client

        async with sse_client(
            spec.url,
            headers=dict(spec.headers) or None,
            timeout=spec.connect_timeout,
            sse_read_timeout=_SSE_READ_TIMEOUT_SECONDS,
            auth=oauth_auth,
        ) as streams:
            yield streams
        return

    raise MCPConfigError(
        [f"mcp.servers.{spec.name}.transport: 不支持的传输 {spec.transport!r}"],
    )


async def _unsupported_sampling_callback(context: Any, params: Any) -> Any:
    """无 sampling 回调时的明确错误（不挂起 agent）· Explicit sampling refusal."""
    from mcp_types import ErrorData, INVALID_REQUEST

    return ErrorData(
        code=INVALID_REQUEST,
        message=(
            "Sampling is not available in this Shepherd runtime: no sampling callback "
            "is configured for this MCP connection"
        ),
    )


async def _unsupported_elicitation_callback(context: Any, params: Any) -> Any:
    """无 UI / 无 elicitation 回调时的明确错误（不挂起 agent）· Explicit refusal."""
    from mcp_types import ErrorData, INVALID_REQUEST

    return ErrorData(
        code=INVALID_REQUEST,
        message=(
            "Elicitation is not available in this Shepherd runtime: no UI or "
            "elicitation callback is configured for this MCP connection"
        ),
    )


def client_callbacks(
    *,
    sampling_handler: Callable[..., Awaitable[Any]] | None = None,
    elicitation_handler: Callable[..., Awaitable[Any]] | None = None,
) -> tuple[Callable[..., Awaitable[Any]], Callable[..., Awaitable[Any]]]:
    """采样 / 征询回调：沿用 SDK 回调机制；缺省返回明确错误（不挂起）.

    Hermes 用 ``SamplingHandler`` / ``ElicitationHandler`` 把这两个 SDK 回调接到自己的
    LLM 与审批 UI；Shepherd 这层**不造第二套协议实现**，只暴露同一对 SDK 回调注入点：
    调用方给了 handler 就原样传给 SDK，没给则返回 ``ErrorData``（模型可见的明确错误）。
    """
    return (
        sampling_handler or _unsupported_sampling_callback,
        elicitation_handler or _unsupported_elicitation_callback,
    )


def create_client(
    spec: MCPServerSpec,
    *,
    profile: str = "",
    home: str | None = None,
    oauth_handlers: Callable[..., Any] | None = None,
    sampling_handler: Callable[..., Awaitable[Any]] | None = None,
    elicitation_handler: Callable[..., Awaitable[Any]] | None = None,
    message_handler: Callable[[Any], Awaitable[None]] | None = None,
) -> Any:
    """造 SDK ``Client``（**延迟导入**：只有真建连才 import mcp）· Build the client.

    返回 async context manager：``async with client:`` 建连 + 握手 + 后台接收循环，
    退出时关连接（stdio 子进程随之收掉）。

    ``auth: oauth`` 的 HTTP server 连接时构造 SDK ``OAuthClientProvider`` 并作为
    ``auth`` 传给传输层（令牌缺失 / 非交互且无缓存 ⇒ 显式 ``MCPOAuthError``）。
    """
    require_sdk()
    from mcp.client import Client

    oauth_auth: Any = None
    if spec.auth == "oauth":
        from .oauth import build_oauth_provider

        oauth_auth = build_oauth_provider(
            spec, profile=profile, home=home, handlers=oauth_handlers
        )

    # 只有提供了 handler 才挂 SDK 回调（否则 SDK 用默认回调明确拒绝，且不会在
    # initialize 握手时向 server 宣称支持 sampling/elicitation 能力）。
    sampling_callback = sampling_handler if sampling_handler is not None else None
    elicitation_callback = elicitation_handler if elicitation_handler is not None else None
    return Client(
        _open_transport(spec, oauth_auth=oauth_auth),
        sampling_callback=sampling_callback,
        elicitation_callback=elicitation_callback,
        message_handler=message_handler,
    )


# ── 结果数据结构 · Result dataclasses ─────────────────────────────


@dataclass(frozen=True)
class MCPToolResult:
    """工具调用结果（已归一）· Normalized tool call result.

    ``is_error`` 为真表示 server 以「错误结果」返回（``isError``）：这**不是**异常，
    它是模型可见的工具结果文本；传输/超时/协议层的失败才是抛出的 ``MCPError``。
    """

    is_error: bool
    text: str
    content_types: tuple[str, ...] = ()

    def to_payload(self) -> dict[str, Any]:
        """JSON 友好形态 · JSON-friendly dict."""
        return {
            "is_error": self.is_error,
            "text": self.text,
            "content_types": list(self.content_types),
        }


@dataclass(frozen=True)
class MCPServerMetadata:
    """一个 server 的 discovery 元数据（缓存对象）· Cached discovery metadata.

    ``resources_supported`` / ``prompts_supported`` 来自 initialize 握手的
    ``server_capabilities``：只有 server 声明了该家族才生成对应 utility tools
    （工具型 server 不该拿到四个只会 -32601 的桩 —— 对齐 Hermes 的能力门控）。
    """

    tools: tuple[dict[str, Any], ...] = ()
    resources: tuple[dict[str, Any], ...] = ()
    prompts: tuple[dict[str, Any], ...] = ()
    resources_supported: bool = False
    prompts_supported: bool = False

    def tool_names(self) -> tuple[str, ...]:
        """按发现顺序的工具名 · Tool names in discovery order."""
        return tuple(str(tool.get("name", "")) for tool in self.tools)

    def to_payload(self) -> dict[str, Any]:
        """JSON 友好形态 · JSON-friendly dict."""
        return {
            "tools": [dict(tool) for tool in self.tools],
            "resources": [dict(item) for item in self.resources],
            "prompts": [dict(item) for item in self.prompts],
            "resources_supported": self.resources_supported,
            "prompts_supported": self.prompts_supported,
        }


@dataclass(frozen=True)
class MCPServerDiscovery:
    """单个 server 的 discovery 结果 · Discovery outcome for one server."""

    profile: str
    server: str
    state: str = STATE_DISCONNECTED
    metadata: MCPServerMetadata | None = None
    error: str | None = None

    @property
    def ok(self) -> bool:
        """这个 server 是否拿到元数据（无错误）· Whether metadata is available."""
        return self.error is None and self.metadata is not None

    def to_payload(self) -> dict[str, Any]:
        """JSON 友好形态 · JSON-friendly dict."""
        payload: dict[str, Any] = {
            "profile": self.profile,
            "server": self.server,
            "state": self.state,
            "ok": self.ok,
        }
        if self.metadata is not None:
            payload["metadata"] = self.metadata.to_payload()
            payload["tool_names"] = list(self.metadata.tool_names())
        if self.error is not None:
            payload["error"] = self.error
        return payload


@dataclass(frozen=True)
class MCPDiscoveryResult:
    """一次 discovery 的全部结果（按 server 隔离）· Whole-profile discovery result."""

    profile: str
    servers: tuple[MCPServerDiscovery, ...] = ()
    error: str | None = None

    @property
    def ok(self) -> bool:
        """整份配置是否解析成功（不含单 server 失败）· Config-level success."""
        return self.error is None

    def server(self, name: str) -> MCPServerDiscovery | None:
        """取某个 server 的结果 · Look up one server's discovery."""
        for item in self.servers:
            if item.server == name:
                return item
        return None

    def to_payload(self) -> dict[str, Any]:
        """JSON 友好形态 · JSON-friendly dict."""
        payload: dict[str, Any] = {
            "profile": self.profile,
            "ok": self.ok,
            "servers": [item.to_payload() for item in self.servers],
        }
        if self.error is not None:
            payload["error"] = self.error
        return payload

    def summary(self) -> dict[str, Any]:
        """可安全打印的摘要（不含任何凭据 / 内容）· Log-safe summary."""
        return {
            "profile": self.profile,
            "ok": self.ok,
            "servers": {
                item.server: {
                    "state": item.state,
                    "ok": item.ok,
                    "tools": len(item.metadata.tools) if item.metadata else 0,
                    "error": item.error,
                }
                for item in self.servers
            },
            "error": self.error,
        }


@dataclass(frozen=True)
class MCPServerStatus:
    """一个 ``(profile, server)`` 的当前状态快照 · Live status snapshot."""

    profile: str
    server: str
    state: str
    transport: str
    fingerprint: str = ""
    last_error: str | None = None
    metadata_cached: bool = False

    def to_payload(self) -> dict[str, Any]:
        """JSON 友好形态 · JSON-friendly dict."""
        return {
            "profile": self.profile,
            "server": self.server,
            "state": self.state,
            "transport": self.transport,
            "fingerprint": self.fingerprint,
            "last_error": self.last_error,
            "metadata_cached": self.metadata_cached,
        }


# ── 内部结构 · Internal structures ────────────────────────────────


@dataclass
class _CacheEntry:
    """discovery 缓存条目 · Discovery cache entry."""

    fingerprint: str
    metadata: MCPServerMetadata


@dataclass
class _Connection:
    """一条活连接（SDK client + 任务队列）· One live connection."""

    client: Any
    queue: asyncio.Queue
    spec: MCPServerSpec
    fingerprint: str
    closed: bool = False


@dataclass
class _Job:
    """投递给连接任务的调用请求 · One job handed to the connection task."""

    func: Callable[[Any], Awaitable[Any]]
    future: asyncio.Future
    profile: str
    server: str
    tool: str = ""


@dataclass
class _ServerRuntime:
    """一个 ``(profile, server)`` 的运行时状态 · Per-server runtime state."""

    profile: str
    server: str
    state: str = STATE_DISCONNECTED
    transport: str = ""
    fingerprint: str = ""
    connection: _Connection | None = None
    owner_task: asyncio.Task | None = None
    ready_future: asyncio.Future | None = None
    idle_timeout: float = 0.0
    idle_timer: asyncio.TimerHandle | None = None
    last_error: str | None = None
    # #92c：断线重连 / 保活 / 列表变化 / 配置快照
    spec: MCPServerSpec | None = None
    closing: bool = False
    reconnect_attempts: int = 0
    reconnect_task: asyncio.Task | None = None
    keepalive_task: asyncio.Task | None = None
    refresh_task: asyncio.Task | None = None


def _consume_future(future: asyncio.Future) -> None:
    """读掉 future 的异常，避免 "exception was never retrieved" 噪声."""
    if future.cancelled():
        return
    try:
        future.exception()
    except Exception:  # 只是消费，不再抛：记一条 debug 了事
        logger.debug("MCP future 的异常已被消费", exc_info=True)


def _normalize_tool(tool: Any) -> dict[str, Any]:
    """SDK ``Tool`` → 纯 dict · Normalize a discovered tool."""
    annotations = getattr(tool, "annotations", None)
    read_only = bool(getattr(annotations, "read_only_hint", False)) if annotations else False
    schema = getattr(tool, "input_schema", None)
    return {
        "name": str(getattr(tool, "name", "") or ""),
        "title": getattr(tool, "title", None),
        "description": str(getattr(tool, "description", "") or ""),
        "input_schema": (
            dict(schema) if isinstance(schema, Mapping) else {"type": "object", "properties": {}}
        ),
        "read_only_hint": read_only,
    }


def _normalize_resource(resource: Any) -> dict[str, Any]:
    """SDK ``Resource`` → 纯 dict · Normalize a discovered resource."""
    return {
        "uri": str(getattr(resource, "uri", "") or ""),
        "name": str(getattr(resource, "name", "") or ""),
        "description": str(getattr(resource, "description", "") or ""),
        "mime_type": getattr(resource, "mime_type", None),
    }


def _normalize_prompt(prompt: Any) -> dict[str, Any]:
    """SDK ``Prompt`` → 纯 dict · Normalize a discovered prompt."""
    arguments: list[dict[str, Any]] = []
    for argument in getattr(prompt, "arguments", None) or []:
        arguments.append(
            {
                "name": str(getattr(argument, "name", "") or ""),
                "description": str(getattr(argument, "description", "") or ""),
                "required": bool(getattr(argument, "required", False)),
            }
        )
    return {
        "name": str(getattr(prompt, "name", "") or ""),
        "description": str(getattr(prompt, "description", "") or ""),
        "arguments": arguments,
    }


def _normalize_call_result(result: Any) -> MCPToolResult:
    """SDK ``CallToolResult`` → :class:`MCPToolResult`.

    块类型（``content``）按序记在 ``content_types``；只有 ``text`` 块拼进 ``text``
    （图片 / 音频 / 嵌入资源留给上层 #92c 处理，本层只保留类型标记）。
    """
    texts: list[str] = []
    content_types: list[str] = []
    for block in getattr(result, "content", None) or []:
        block_type = str(getattr(block, "type", "") or "")
        content_types.append(block_type)
        if block_type == "text":
            texts.append(str(getattr(block, "text", "") or ""))
    return MCPToolResult(
        is_error=bool(getattr(result, "is_error", False)),
        text="\n".join(texts),
        content_types=tuple(content_types),
    )


def _render_resource_list(resources: Any) -> dict[str, Any]:
    """``resources/list`` 结果 → 工具可见 JSON 形状（对齐 Hermes）."""
    out: list[dict[str, Any]] = []
    for resource in resources or []:
        entry: dict[str, Any] = {
            "uri": str(getattr(resource, "uri", "") or ""),
            "name": str(getattr(resource, "name", "") or ""),
        }
        description = getattr(resource, "description", None)
        if description:
            entry["description"] = str(description)
        mime = getattr(resource, "mime_type", None) or getattr(resource, "mimeType", None)
        if mime:
            entry["mimeType"] = str(mime)
        out.append(entry)
    return {"resources": out}


def _render_read_resource(result: Any) -> dict[str, Any]:
    """``resources/read`` 结果 → ``{"result": 文本}``（二进制给明确占位）."""
    parts: list[str] = []
    for block in getattr(result, "contents", None) or []:
        text = getattr(block, "text", None)
        if text is not None:
            parts.append(str(text))
            continue
        blob = getattr(block, "blob", None)
        if blob is not None:
            mime = str(getattr(block, "mime_type", None) or getattr(block, "mimeType", None) or "unknown")
            size = len(blob) if isinstance(blob, (bytes, bytearray)) else len(str(blob))
            parts.append(f"[binary resource omitted: {mime}, {size} bytes]")
    return {"result": "\n".join(parts)}


def _render_prompt_list(prompts: Any) -> dict[str, Any]:
    """``prompts/list`` 结果 → 工具可见 JSON 形状（对齐 Hermes）."""
    out: list[dict[str, Any]] = []
    for prompt in prompts or []:
        entry: dict[str, Any] = {"name": str(getattr(prompt, "name", "") or "")}
        description = getattr(prompt, "description", None)
        if description:
            entry["description"] = str(description)
        arguments = getattr(prompt, "arguments", None)
        if arguments:
            entry["arguments"] = [
                {
                    "name": str(getattr(argument, "name", "") or ""),
                    **(
                        {"description": str(getattr(argument, "description", ""))}
                        if getattr(argument, "description", None)
                        else {}
                    ),
                    "required": bool(getattr(argument, "required", False)),
                }
                for argument in arguments
            ]
        out.append(entry)
    return {"prompts": out}


def _render_get_prompt(result: Any) -> dict[str, Any]:
    """``prompts/get`` 结果 → ``{"messages": [...], "description"?: ...}``."""
    messages: list[dict[str, Any]] = []
    for message in getattr(result, "messages", None) or []:
        content = getattr(message, "content", None)
        if hasattr(content, "text"):
            text = str(getattr(content, "text", "") or "")
        else:
            text = str(content) if content is not None else ""
        messages.append(
            {
                "role": str(getattr(message, "role", "") or ""),
                "content": text,
            }
        )
    payload: dict[str, Any] = {"messages": messages}
    description = getattr(result, "description", None)
    if description:
        payload["description"] = str(description)
    return payload


# ── 管理器 · The manager ──────────────────────────────────────────


class MCPManager:
    """进程内 MCP 客户端管理器 · In-process MCP client manager.

    Args:
        config_provider: ``profile -> 合并配置 dict``；缺省 ``load_profile_config``。
        env_provider: ``profile -> ${VAR} 取值表``；缺省 :func:`mcp.config.resolve_env`
            （``shared.env`` → ``profile.env`` → 进程环境）。
        client_factory: ``spec -> SDK Client``（async context manager）；缺省
            :func:`create_client`。**测试注入点**（可塞 fake client）。
        home: ``SHEPHERD_HOME`` 覆盖（测试隔离）；缺省走 ``paths.get_shepherd_home()``。
    """

    def __init__(
        self,
        *,
        config_provider: Callable[[str], Mapping[str, Any]] | None = None,
        env_provider: Callable[[str], Mapping[str, str]] | None = None,
        client_factory: Callable[[MCPServerSpec], Any] | None = None,
        home: str | None = None,
        sampling_handler: Callable[..., Awaitable[Any]] | None = None,
        elicitation_handler: Callable[..., Awaitable[Any]] | None = None,
        oauth_handlers: Callable[..., Any] | None = None,
        keepalive_interval_seconds: float = DEFAULT_KEEPALIVE_INTERVAL_SECONDS,
        reconnect_initial_backoff: float = DEFAULT_RECONNECT_INITIAL_BACKOFF_SECONDS,
        reconnect_max_backoff: float = DEFAULT_RECONNECT_MAX_BACKOFF_SECONDS,
        reconnect_max_attempts: int = DEFAULT_RECONNECT_MAX_ATTEMPTS,
    ) -> None:
        self._config_provider = config_provider
        self._env_provider = env_provider
        self._client_factory = client_factory
        self._home = home
        self._sampling_handler = sampling_handler
        self._elicitation_handler = elicitation_handler
        self._oauth_handlers = oauth_handlers
        self._keepalive_interval_seconds = float(keepalive_interval_seconds)
        self._reconnect_initial_backoff = max(float(reconnect_initial_backoff), 0.0)
        self._reconnect_max_backoff = max(float(reconnect_max_backoff), 0.0)
        self._reconnect_max_attempts = max(int(reconnect_max_attempts), 0)
        self._lock = threading.RLock()
        self._leases: dict[str, int] = {}
        self._runtimes: dict[tuple[str, str], _ServerRuntime] = {}
        self._cache: dict[tuple[str, str], _CacheEntry] = {}
        self._profile_errors: dict[str, str] = {}
        self._change_listeners: dict[Any, Callable[[str, str, MCPServerMetadata], None]] = {}
        self._loop: asyncio.AbstractEventLoop | None = None
        self._loop_thread: threading.Thread | None = None
        self._closed = False

    # ── 生命周期 · Lifecycle ──────────────────────────────────

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        await self.shutdown()

    async def shutdown(self) -> None:
        """关掉所有连接与后台事件循环线程（可重复调用，幂等）· Graceful shutdown."""
        with self._lock:
            loop = self._loop
            thread = self._loop_thread
            self._closed = True
        if loop is not None and not loop.is_closed():
            try:
                await self._dispatch(self._close_all_on_loop)
            except Exception:  # 关闭尽力而为：记日志，不挡住后续清理
                logger.warning("MCP shutdown：关闭连接时出错", exc_info=True)
            try:
                loop.call_soon_threadsafe(loop.stop)
            except RuntimeError:
                pass
        if (
            thread is not None
            and thread.is_alive()
            and threading.current_thread() is not thread
        ):
            await asyncio.get_running_loop().run_in_executor(None, thread.join, 10.0)
        with self._lock:
            self._loop = None
            self._loop_thread = None
            self._runtimes.clear()
            self._cache.clear()

    def _ensure_loop(self) -> asyncio.AbstractEventLoop:
        """惰性创建后台事件循环线程（**只有真用 MCP 才会到这里**）."""
        with self._lock:
            if self._loop is not None and not self._loop.is_closed():
                return self._loop
            loop = asyncio.new_event_loop()
            started = threading.Event()

            def _run() -> None:
                asyncio.set_event_loop(loop)
                loop.call_soon(started.set)
                try:
                    loop.run_forever()
                finally:
                    self._drain_loop(loop)

            thread = threading.Thread(target=_run, name="mcp-manager-loop", daemon=True)
            thread.start()
            started.wait(timeout=5.0)
            self._loop = loop
            self._loop_thread = thread
            return loop

    @staticmethod
    def _drain_loop(loop: asyncio.AbstractEventLoop) -> None:
        """取消并收掉循环里残留的任务，然后关循环 · Cancel leftovers, close loop."""
        pending = [task for task in asyncio.all_tasks(loop) if not task.done()]
        for task in pending:
            task.cancel()
        if pending:
            loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
        loop.close()

    async def _dispatch(
        self, func: Callable[..., Coroutine[Any, Any, Any]], *args: Any
    ) -> Any:
        """把协程投递到后台循环线程并等结果 · Run a coroutine on the manager loop."""
        loop = self._ensure_loop()
        if threading.current_thread() is self._loop_thread:
            return await func(*args)
        future = asyncio.run_coroutine_threadsafe(func(*args), loop)
        return await asyncio.wrap_future(future)

    # ── 公共 API · Public API ─────────────────────────────────

    async def discover(self, profile: str, *, refresh: bool = False) -> MCPDiscoveryResult:
        """发现一个 Profile 的 MCP server 元数据 · Discover servers for a profile.

        首次调用时才建连（并按 ``(profile, server)`` 缓存）；缓存命中且指纹一致时
        **不重连**。单 server 失败隔离在 :class:`MCPServerDiscovery.error` 里。

        快速路径：配置里**没有启用的 server** ⇒ 连后台事件循环线程都不建
        （「没用 MCP = 零副作用」的最强形态）。
        """
        profile = str(profile or "").strip()
        if not profile:
            return MCPDiscoveryResult(profile="", servers=(), error="profile 不能为空")
        settings, error = self._load_settings_safe(profile)
        if error is not None:
            return MCPDiscoveryResult(profile=profile, servers=(), error=error)
        if settings is None or not settings.enabled_servers:
            return MCPDiscoveryResult(profile=profile, servers=())
        return await self._dispatch(self._discover_on_loop, profile, refresh)

    async def call_tool(
        self,
        profile: str,
        server: str,
        tool: str,
        arguments: Mapping[str, Any] | None = None,
        *,
        timeout: float | None = None,
    ) -> MCPToolResult:
        """调用一个 MCP 工具 · Call one MCP tool.

        Raises:
            MCPConfigError: 配置非法（含 ``${VAR}`` 缺失 / 字面量凭据）。
            MCPToolError: server 未配置 / 已禁用 / 工具不存在 / 本地执行失败。
            MCPTimeoutError: 连接或调用超时。
            MCPConnectionError: 连接失败 / 中途断开。
            MCPUnavailableError: SDK 缺失或版本线不符。
        """
        return await self._dispatch(
            self._call_tool_on_loop,
            str(profile or "").strip(),
            str(server or "").strip(),
            str(tool or "").strip(),
            dict(arguments or {}),
            timeout,
        )

    async def acquire_run(self, profile: str) -> int:
        """取得一次 run 的租约（引用计数 +1）· Acquire a run lease.

        租约 > 0 期间该 Profile 的连接不会被空闲关闭（长任务保活）。
        """
        profile = str(profile or "").strip()
        with self._lock:
            count = self._leases.get(profile, 0) + 1
            self._leases[profile] = count
            loop = self._loop
        if loop is not None and not loop.is_closed():
            try:
                loop.call_soon_threadsafe(self._resume_idle_for_profile, profile)
            except RuntimeError:
                pass
        return count

    async def release_run(self, profile: str) -> int:
        """归还一次 run 的租约（引用计数 -1，不为负）· Release a run lease.

        租约归零时给该 Profile 的活连接**开始**计空闲 TTL；到期关闭。
        """
        profile = str(profile or "").strip()
        with self._lock:
            count = max(self._leases.get(profile, 0) - 1, 0)
            self._leases[profile] = count
            loop = self._loop
        if count == 0 and loop is not None and not loop.is_closed():
            try:
                loop.call_soon_threadsafe(self._schedule_idle_for_profile, profile)
            except RuntimeError:
                pass
        return count

    def lease_count(self, profile: str) -> int:
        """当前租约计数 · Current lease count for a profile."""
        with self._lock:
            return self._leases.get(str(profile or "").strip(), 0)

    def status(self, profile: str | None = None) -> tuple[MCPServerStatus, ...]:
        """状态快照（可按 profile 过滤）· Status snapshot."""
        target = None if profile is None else str(profile).strip()
        with self._lock:
            runtimes = list(self._runtimes.values())
        snapshots: list[MCPServerStatus] = []
        for runtime in sorted(runtimes, key=lambda item: (item.profile, item.server)):
            if target is not None and runtime.profile != target:
                continue
            cached = self._cache.get((runtime.profile, runtime.server))
            snapshots.append(
                MCPServerStatus(
                    profile=runtime.profile,
                    server=runtime.server,
                    state=runtime.state,
                    transport=runtime.transport,
                    fingerprint=runtime.fingerprint,
                    last_error=runtime.last_error,
                    metadata_cached=cached is not None,
                )
            )
        return tuple(snapshots)

    def profile_error(self, profile: str) -> str | None:
        """最近一次配置解析失败的原因（成功解析后清空）· Last config error."""
        with self._lock:
            return self._profile_errors.get(str(profile or "").strip())

    # ── 列表变化监听 · Change listeners（动态注册更新）──────────

    def add_change_listener(
        self, key: Any, callback: Callable[[str, str, MCPServerMetadata], None]
    ) -> None:
        """注册一个元数据变化回调（同 key 覆盖）· Register a metadata change listener.

        回调在后台循环线程里被调用（列表刷新 / 重连重新发现之后）；注册层据此把新
        工具注册表刷新（增 / 改 / 删）。判错只记日志，不影响连接。
        """
        with self._lock:
            self._change_listeners[key] = callback

    def remove_change_listener(self, key: Any) -> None:
        """移除一个变化回调 · Remove a change listener."""
        with self._lock:
            self._change_listeners.pop(key, None)

    def _notify_change(self, profile: str, server: str, metadata: MCPServerMetadata) -> None:
        """通知所有变化回调（隔离异常）· Notify listeners (isolated)."""
        with self._lock:
            listeners = list(self._change_listeners.values())
        for callback in listeners:
            try:
                callback(profile, server, metadata)
            except Exception:  # noqa: BLE001 - 监听方异常不能影响连接
                logger.warning(
                    "MCP 变化回调失败 · profile=%s server=%s", profile, server, exc_info=True
                )

    # ── resources / prompts utility · 只读能力面 ──────────────────

    async def list_resources(self, profile: str, server: str) -> dict[str, Any]:
        """列出一个 server 的资源（``resources/list``）· List resources."""
        return await self._dispatch(
            self._utility_on_loop,
            str(profile or "").strip(),
            str(server or "").strip(),
            "list_resources",
            self._do_list_resources,
        )

    async def read_resource(self, profile: str, server: str, uri: str) -> dict[str, Any]:
        """读取一个资源（``resources/read``）· Read one resource."""
        if not str(uri or "").strip():
            raise MCPToolError(
                "read_resource 需要 uri", profile=profile, server=server, tool="read_resource"
            )
        return await self._dispatch(
            self._utility_on_loop,
            str(profile or "").strip(),
            str(server or "").strip(),
            "read_resource",
            lambda client, timeout: self._do_read_resource(client, timeout, str(uri)),
        )

    async def list_prompts(self, profile: str, server: str) -> dict[str, Any]:
        """列出一个 server 的提示词（``prompts/list``）· List prompts."""
        return await self._dispatch(
            self._utility_on_loop,
            str(profile or "").strip(),
            str(server or "").strip(),
            "list_prompts",
            self._do_list_prompts,
        )

    async def get_prompt(
        self,
        profile: str,
        server: str,
        name: str,
        arguments: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """取一个提示词（``prompts/get``）· Get one prompt."""
        if not str(name or "").strip():
            raise MCPToolError(
                "get_prompt 需要 name", profile=profile, server=server, tool="get_prompt"
            )
        args = {str(k): str(v) for k, v in dict(arguments or {}).items()}
        return await self._dispatch(
            self._utility_on_loop,
            str(profile or "").strip(),
            str(server or "").strip(),
            "get_prompt",
            lambda client, timeout: self._do_get_prompt(client, timeout, str(name), args),
        )

    async def _utility_on_loop(
        self,
        profile: str,
        server: str,
        op: str,
        func: Callable[[Any, float], Awaitable[dict[str, Any]]],
    ) -> dict[str, Any]:
        """utility 调用的循环线程路径（配置 / 建连 / 错误语义与 call_tool 一致）."""
        if not profile:
            raise MCPToolError(f"{op}: profile 不能为空", profile=profile, server=server, tool=op)
        try:
            settings = self._load_settings(profile)
        except MCPConfigError as exc:
            with self._lock:
                self._profile_errors[profile] = str(exc)
            raise
        spec = settings.servers.get(server)
        if spec is None or not spec.enabled:
            raise MCPToolError(
                f"MCP server {server!r} 未配置或已禁用（profile={profile!r}）",
                profile=profile,
                server=server,
                tool=op,
            )
        key = (profile, server)
        runtime = self._runtime_for(profile, spec)
        runtime.idle_timeout = settings.idle_timeout_seconds
        runtime.transport = spec.transport
        try:
            connection = await self._connect(profile, spec, settings)
        except MCPError as exc:
            self._record_failure(key, runtime, exc)
            raise
        try:
            payload = await self._submit(
                connection,
                lambda client: func(client, spec.timeout),
                timeout=spec.timeout,
                profile=profile,
                server=server,
                tool=op,
            )
        except MCPTimeoutError as exc:
            self._record_failure(key, runtime, exc)
            raise
        except MCPConnectionError as exc:
            self._record_failure(key, runtime, exc)
            await self._close_connection(key, reason="connection-error")
            raise
        except MCPError:
            raise
        self._maybe_idle(key)
        return payload

    async def _do_list_resources(self, client: Any, timeout: float) -> dict[str, Any]:
        resources: list[Any] = []
        cursor: str | None = None
        for _page in range(_DISCOVERY_PAGE_LIMIT):
            result = await asyncio.wait_for(client.list_resources(cursor=cursor), timeout)
            resources.extend(getattr(result, "resources", None) or [])
            cursor = getattr(result, "next_cursor", None)
            if not cursor:
                break
        return _render_resource_list(resources)

    async def _do_read_resource(self, client: Any, timeout: float, uri: str) -> dict[str, Any]:
        result = await asyncio.wait_for(client.read_resource(uri), timeout)
        return _render_read_resource(result)

    async def _do_list_prompts(self, client: Any, timeout: float) -> dict[str, Any]:
        prompts: list[Any] = []
        cursor: str | None = None
        for _page in range(_DISCOVERY_PAGE_LIMIT):
            result = await asyncio.wait_for(client.list_prompts(cursor=cursor), timeout)
            prompts.extend(getattr(result, "prompts", None) or [])
            cursor = getattr(result, "next_cursor", None)
            if not cursor:
                break
        return _render_prompt_list(prompts)

    async def _do_get_prompt(
        self, client: Any, timeout: float, name: str, arguments: dict[str, str]
    ) -> dict[str, Any]:
        result = await asyncio.wait_for(
            client.get_prompt(name, arguments=arguments or None), timeout
        )
        return _render_get_prompt(result)

    # ── discovery（循环线程内）· Discovery on the manager loop ──

    def _load_settings(self, profile: str) -> MCPSettings:
        """读配置 + env 并解析成 :class:`MCPSettings`（每次现读 ⇒ live 重载）."""
        if self._config_provider is not None:
            config = self._config_provider(profile)
        else:
            from shepherd.config_loader import load_profile_config

            config = load_profile_config(profile, self._home)
        if self._env_provider is not None:
            env = self._env_provider(profile)
        else:
            env = resolve_env(profile, home=self._home)
        return parse_mcp_config(config, profile=profile, env=env)

    def _load_settings_safe(self, profile: str) -> tuple[MCPSettings | None, str | None]:
        """读配置并解析；出错时记账（``profile_error``）并返回 ``(None, 文案)``.

        「不崩 agent turn」的落点：配置读不了 / 非法 ⇒ 返回错误结果，不抛。
        """
        try:
            settings = self._load_settings(profile)
        except MCPConfigError as exc:
            error = str(exc)
        except Exception as exc:  # noqa: BLE001 - 读配置失败不该崩 agent turn
            error = str(translate_error(exc, profile=profile))
        else:
            with self._lock:
                self._profile_errors.pop(profile, None)
            return settings, None
        with self._lock:
            self._profile_errors[profile] = error
        logger.error("MCP 配置不可用 · profile=%s: %s", profile, error)
        return None, error

    async def _discover_on_loop(self, profile: str, refresh: bool) -> MCPDiscoveryResult:
        """发现一个 Profile 的所有 enabled server（单 server 失败隔离）."""
        settings, error = self._load_settings_safe(profile)
        if error is not None:
            return MCPDiscoveryResult(profile=profile, servers=(), error=error)
        assert settings is not None

        discoveries: list[MCPServerDiscovery] = []
        for spec in settings.enabled_servers:
            discoveries.append(await self._discover_server(profile, spec, settings, refresh=refresh))
        return MCPDiscoveryResult(profile=profile, servers=tuple(discoveries))

    async def _discover_server(
        self,
        profile: str,
        spec: MCPServerSpec,
        settings: MCPSettings,
        *,
        refresh: bool,
    ) -> MCPServerDiscovery:
        """单个 server 的 discovery（缓存命中不建连）."""
        key = (profile, spec.name)
        runtime = self._runtime_for(profile, spec)
        runtime.idle_timeout = settings.idle_timeout_seconds
        runtime.transport = spec.transport
        fingerprint = spec.fingerprint()

        cached = None if refresh else self._cache.get(key)
        if cached is not None and cached.fingerprint == fingerprint:
            # 缓存命中：不连接（连接不在也照样把工具 schema 交出去）
            if runtime.connection is not None and runtime.fingerprint != fingerprint:
                await self._close_connection(key, reason="config-changed")
            else:
                self._maybe_idle(key)
            return MCPServerDiscovery(
                profile=profile,
                server=spec.name,
                state=runtime.state,
                metadata=cached.metadata,
            )
        if cached is not None:
            self._cache.pop(key, None)

        try:
            connection = await self._connect(profile, spec, settings)
            metadata = await self._fetch_metadata(connection, spec)
        except MCPError as exc:
            self._record_failure(key, runtime, exc)
            if runtime.connection is not None:
                await self._close_connection(key, reason="discovery-failed")
            return MCPServerDiscovery(
                profile=profile, server=spec.name, state=runtime.state, error=str(exc)
            )

        self._cache[key] = _CacheEntry(fingerprint=fingerprint, metadata=metadata)
        self._maybe_idle(key)
        return MCPServerDiscovery(
            profile=profile,
            server=spec.name,
            state=runtime.state,
            metadata=metadata,
        )

    async def _fetch_metadata(self, connection: _Connection, spec: MCPServerSpec) -> MCPServerMetadata:
        """拉取 tools / resources / prompts 元数据 · Fetch discovery metadata."""
        client = connection.client
        timeout = spec.timeout

        tools: list[dict[str, Any]] = []
        cursor: str | None = None
        for _page in range(_DISCOVERY_PAGE_LIMIT):
            result = await asyncio.wait_for(client.list_tools(cursor=cursor), timeout)
            tools.extend(_normalize_tool(tool) for tool in (getattr(result, "tools", None) or []))
            cursor = getattr(result, "next_cursor", None)
            if not cursor:
                break

        resources: list[dict[str, Any]] = []
        prompts: list[dict[str, Any]] = []
        capabilities = getattr(client, "server_capabilities", None)
        resources_supported = getattr(capabilities, "resources", None) is not None
        prompts_supported = getattr(capabilities, "prompts", None) is not None
        if resources_supported:
            resources = await self._listing(
                "resources", self._collect_resources(client, timeout, None), spec
            )
        if prompts_supported:
            prompts = await self._listing(
                "prompts", self._collect_prompts(client, timeout, None), spec
            )
        return MCPServerMetadata(
            tools=tuple(tools),
            resources=tuple(resources),
            prompts=tuple(prompts),
            resources_supported=resources_supported,
            prompts_supported=prompts_supported,
        )

    async def _listing(
        self, kind: str, fetcher: Awaitable[list[dict[str, Any]]], spec: MCPServerSpec
    ) -> list[dict[str, Any]]:
        """可选的 resources / prompts 列表（未声明或不支持 ⇒ 空表 + 告警，不失败）."""
        try:
            return await fetcher
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - 可选能力，失败不影响 tools
            logger.warning(
                "MCP %s 列表失败（忽略）· profile server=%s: %s",
                kind,
                spec.name,
                translate_error(exc, server=spec.name),
            )
            return []

    async def _collect_resources(
        self, client: Any, timeout: float, cursor: str | None
    ) -> list[dict[str, Any]]:
        """翻页拉 resources · Paginated resource list."""
        out: list[dict[str, Any]] = []
        for _page in range(_DISCOVERY_PAGE_LIMIT):
            result = await asyncio.wait_for(client.list_resources(cursor=cursor), timeout)
            out.extend(
                _normalize_resource(item) for item in (getattr(result, "resources", None) or [])
            )
            cursor = getattr(result, "next_cursor", None)
            if not cursor:
                break
        return out

    async def _collect_prompts(
        self, client: Any, timeout: float, cursor: str | None
    ) -> list[dict[str, Any]]:
        """翻页拉 prompts · Paginated prompt list."""
        out: list[dict[str, Any]] = []
        for _page in range(_DISCOVERY_PAGE_LIMIT):
            result = await asyncio.wait_for(client.list_prompts(cursor=cursor), timeout)
            out.extend(
                _normalize_prompt(item) for item in (getattr(result, "prompts", None) or [])
            )
            cursor = getattr(result, "next_cursor", None)
            if not cursor:
                break
        return out

    # ── 工具调用（循环线程内）· Tool calls on the manager loop ──

    async def _call_tool_on_loop(
        self,
        profile: str,
        server: str,
        tool: str,
        arguments: dict[str, Any],
        timeout: float | None,
    ) -> MCPToolResult:
        """一次工具调用的完整路径（建连 → 调用 → 归一 / 翻译）."""
        if not profile:
            raise MCPToolError("profile 不能为空", profile=profile, server=server, tool=tool)
        try:
            settings = self._load_settings(profile)
        except MCPConfigError as exc:
            with self._lock:
                self._profile_errors[profile] = str(exc)
            raise
        spec = settings.servers.get(server)
        if spec is None or not spec.enabled:
            raise MCPToolError(
                f"MCP server {server!r} 未配置或已禁用（profile={profile!r}）",
                profile=profile,
                server=server,
                tool=tool,
            )
        if not tool:
            raise MCPToolError("MCP tool 名不能为空", profile=profile, server=server, tool=tool)

        key = (profile, server)
        runtime = self._runtime_for(profile, spec)
        runtime.idle_timeout = settings.idle_timeout_seconds
        runtime.transport = spec.transport
        try:
            connection = await self._connect(profile, spec, settings)
        except MCPError as exc:
            self._record_failure(key, runtime, exc)
            raise

        call_timeout = float(timeout) if timeout is not None else spec.timeout
        try:
            raw = await self._submit(
                connection,
                lambda client: client.call_tool(tool, arguments),
                timeout=call_timeout,
                profile=profile,
                server=server,
                tool=tool,
            )
        except MCPTimeoutError as exc:
            self._record_failure(key, runtime, exc)
            raise
        except MCPConnectionError as exc:
            self._record_failure(key, runtime, exc)
            await self._close_connection(key, reason="connection-error")
            raise
        except MCPError as exc:
            # server 返回的 JSON-RPC 错误 / 结果校验失败：连接仍健康，保留连接
            raise translate_error(exc, profile=profile, server=server, tool=tool) from None

        self._maybe_idle(key)
        return _normalize_call_result(raw)

    async def _submit(
        self,
        connection: _Connection,
        func: Callable[[Any], Awaitable[Any]],
        *,
        timeout: float,
        profile: str,
        server: str,
        tool: str = "",
    ) -> Any:
        """把一个调用投进连接的任务队列并等结果（带超时）· Submit a job with timeout."""
        loop = self._loop
        if connection.closed or connection.queue is None or loop is None:
            raise MCPConnectionError(
                f"MCP server {server!r} 连接不可用", profile=profile, server=server
            )
        future: asyncio.Future = loop.create_future()
        connection.queue.put_nowait(
            _Job(func=func, future=future, profile=profile, server=server, tool=tool)
        )
        try:
            return await asyncio.wait_for(future, timeout)
        except TimeoutError:
            suffix = f"：tool {tool!r}" if tool else ""
            raise MCPTimeoutError(
                f"MCP server {server!r} 超时（{timeout:g}s）{suffix}",
                timeout=timeout,
                profile=profile,
                server=server,
                tool=tool,
            ) from None

    # ── 连接生命周期（循环线程内）· Connection lifecycle ────────

    def _runtime_for(self, profile: str, spec: MCPServerSpec) -> _ServerRuntime:
        """取或建 ``(profile, server)`` 的运行时状态 · Get-or-create runtime."""
        key = (profile, spec.name)
        with self._lock:
            runtime = self._runtimes.get(key)
            if runtime is None:
                runtime = _ServerRuntime(
                    profile=profile, server=spec.name, transport=spec.transport
                )
                self._runtimes[key] = runtime
            return runtime

    async def _connect(
        self, profile: str, spec: MCPServerSpec, settings: MCPSettings
    ) -> _Connection:
        """确保有一条可用连接（复用 / 单飞建连 / 指纹变了就重建）· Ensure connection."""
        key = (profile, spec.name)
        runtime = self._runtime_for(profile, spec)
        fingerprint = spec.fingerprint()
        runtime.idle_timeout = settings.idle_timeout_seconds
        runtime.transport = spec.transport
        runtime.spec = spec

        connection = runtime.connection
        if connection is not None and not connection.closed and runtime.fingerprint == fingerprint:
            self._cancel_idle_timer(key)
            if runtime.state == STATE_IDLE:
                with self._lock:
                    runtime.state = STATE_READY
            return connection

        ready_in_flight = runtime.ready_future
        if (
            runtime.state == STATE_CONNECTING
            and ready_in_flight is not None
            and not ready_in_flight.done()
        ):
            # 同指纹的建连正在进行：单飞（single-flight），等它
            return await asyncio.shield(ready_in_flight)

        # 按需调用会打断正在等待退避的重连循环，立即尝试连接（退避只约束后台重连）。
        pending_reconnect = runtime.reconnect_task
        if (
            pending_reconnect is not None
            and not pending_reconnect.done()
            and pending_reconnect is not asyncio.current_task()
        ):
            pending_reconnect.cancel()
            runtime.reconnect_task = None

        if runtime.connection is not None or runtime.owner_task is not None:
            await self._close_connection(
                key,
                reason="config-changed" if runtime.fingerprint != fingerprint else "reconnect",
            )

        loop = self._loop
        assert loop is not None  # 所有调用都在 _dispatch 之后（loop 已建）
        ready: asyncio.Future = loop.create_future()
        ready.add_done_callback(_consume_future)
        with self._lock:
            runtime.fingerprint = fingerprint
            runtime.last_error = None
            runtime.ready_future = ready
            runtime.closing = False
            runtime.state = STATE_CONNECTING
        owner = loop.create_task(self._serve(profile, spec, ready))
        runtime.owner_task = owner

        try:
            connection = await asyncio.wait_for(asyncio.shield(ready), spec.connect_timeout)
        except TimeoutError:
            error = MCPTimeoutError(
                f"MCP server {spec.name!r} 连接超时（{spec.connect_timeout:g}s）",
                timeout=spec.connect_timeout,
                profile=profile,
                server=spec.name,
            )
            with self._lock:
                runtime.last_error = str(error)
            runtime.closing = True
            owner.cancel()
            await asyncio.gather(owner, return_exceptions=True)
            with self._lock:
                runtime.state = STATE_CLOSED
                runtime.ready_future = None
            raise error from None
        except MCPError as exc:
            with self._lock:
                runtime.last_error = str(exc)
                runtime.state = STATE_CLOSED
                runtime.ready_future = None
            raise

        with self._lock:
            runtime.state = STATE_READY
        self._start_keepalive(key)
        return connection

    async def _serve(self, profile: str, spec: MCPServerSpec, ready: asyncio.Future) -> None:
        """连接任务：持有 ``async with client`` 并串行执行投递来的调用 · Connection task."""
        key = (profile, spec.name)
        loop = self._loop
        assert loop is not None
        runtime = self._runtimes[key]
        fingerprint = runtime.fingerprint
        queue: asyncio.Queue = asyncio.Queue()
        jobs: set[asyncio.Task] = set()
        connection: _Connection | None = None
        unexpected_drop = False
        try:
            client = self._build_client(profile, spec)
            async with client:
                connection = _Connection(
                    client=client, queue=queue, spec=spec, fingerprint=fingerprint
                )
                with self._lock:
                    runtime.connection = connection
                if not ready.done():
                    ready.set_result(connection)
                while True:
                    job = await queue.get()
                    if job is None:
                        break
                    task = loop.create_task(self._run_job(client, job))
                    jobs.add(task)
                    task.add_done_callback(jobs.discard)
        except asyncio.CancelledError:
            if not ready.done():
                ready.set_exception(
                    MCPConnectionError(
                        f"MCP server {spec.name!r} 连接被取消",
                        profile=profile,
                        server=spec.name,
                    )
                )
            raise
        except BaseException as exc:  # noqa: BLE001 - 建连 / 握手失败：落到状态里，不崩
            error = translate_error(exc, profile=profile, server=spec.name)
            with self._lock:
                runtime.last_error = str(error)
            logger.warning(
                "MCP 连接失败 · profile=%s server=%s: %s", profile, spec.name, error
            )
            if not ready.done():
                ready.set_exception(error)
        finally:
            unexpected_drop = bool(
                connection is not None
                and runtime.connection is connection
                and not runtime.closing
                and not self._closed
            )
            for task in list(jobs):
                task.cancel()
            if jobs:
                await asyncio.gather(*jobs, return_exceptions=True)
            self._fail_pending(queue, profile=profile, server=spec.name)
            if connection is not None:
                connection.closed = True
            self._cancel_keepalive(key)
            with self._lock:
                if runtime.connection is connection:
                    runtime.connection = None
                runtime.state = STATE_CLOSED
                runtime.owner_task = None
            if unexpected_drop:
                logger.warning(
                    "MCP 连接意外断开 · profile=%s server=%s（按租约决定是否重连）",
                    profile,
                    spec.name,
                )
                self._schedule_reconnect(key)

    def _build_client(self, profile: str, spec: MCPServerSpec) -> Any:
        """造这条连接用的 client（默认走 SDK，测试可注入 ``client_factory``）."""
        if self._client_factory is not None:
            return self._client_factory(spec)

        async def _message_handler(message: Any) -> None:
            await self._handle_message(profile, spec.name, message)

        return create_client(
            spec,
            profile=profile,
            home=self._home,
            oauth_handlers=self._oauth_handlers,
            sampling_handler=self._sampling_handler,
            elicitation_handler=self._elicitation_handler,
            message_handler=_message_handler,
        )

    async def _run_job(self, client: Any, job: _Job) -> None:
        """执行一个投递来的调用并回填 future（错误已翻译）· Execute one job."""
        try:
            result = await job.func(client)
        except asyncio.CancelledError:
            if not job.future.done():
                job.future.set_exception(
                    MCPConnectionError(
                        f"MCP server {job.server!r} 连接已关闭",
                        profile=job.profile,
                        server=job.server,
                    )
                )
            raise
        except BaseException as exc:  # noqa: BLE001 - 翻译后交给等待方
            error = translate_error(
                exc, profile=job.profile, server=job.server, tool=job.tool
            )
            if not job.future.done():
                job.future.set_exception(error)
        else:
            if not job.future.done():
                job.future.set_result(result)

    @staticmethod
    def _fail_pending(queue: asyncio.Queue, *, profile: str, server: str) -> None:
        """连接关闭时把队列里还没跑的调用全部失败掉 · Fail queued jobs."""
        while True:
            try:
                job = queue.get_nowait()
            except asyncio.QueueEmpty:
                return
            if job is None:
                continue
            if not job.future.done():
                job.future.set_exception(
                    MCPConnectionError(
                        f"MCP server {server!r} 连接已关闭", profile=profile, server=server
                    )
                )

    async def _close_connection(self, key: tuple[str, str], *, reason: str) -> None:
        """关闭一条连接（优雅停 receiver → 超时则 cancel）· Close one connection."""
        runtime = self._runtimes.get(key)
        if runtime is None:
            return
        self._cancel_idle_timer(key)
        self._cancel_keepalive(key)
        pending_reconnect = runtime.reconnect_task
        if (
            pending_reconnect is not None
            and not pending_reconnect.done()
            and pending_reconnect is not asyncio.current_task()
        ):
            pending_reconnect.cancel()
            runtime.reconnect_task = None
        runtime.closing = True
        connection = runtime.connection
        owner = runtime.owner_task
        if connection is not None and owner is not None and not owner.done():
            connection.queue.put_nowait(None)
            try:
                await asyncio.wait_for(asyncio.shield(owner), timeout=_CLOSE_TIMEOUT_SECONDS)
            except TimeoutError:
                owner.cancel()
                await asyncio.gather(owner, return_exceptions=True)
        elif owner is not None and not owner.done():
            owner.cancel()
            await asyncio.gather(owner, return_exceptions=True)
        with self._lock:
            runtime.connection = None
            runtime.owner_task = None
            runtime.state = STATE_CLOSED
        logger.info(
            "MCP 连接关闭 · profile=%s server=%s reason=%s", key[0], key[1], reason
        )

    async def _close_all_on_loop(self) -> None:
        """关闭全部连接（shutdown 用）· Close everything on the manager loop."""
        for key in list(self._runtimes):
            await self._close_connection(key, reason="shutdown")

    # ── 租约与空闲计时（循环线程内）· Leases & idle TTL ─────────

    def _record_failure(self, key: tuple[str, str], runtime: _ServerRuntime, error: MCPError) -> None:
        """记录一次 server 级失败（只到状态里，不抛）· Record server failure."""
        with self._lock:
            runtime.last_error = str(error)
        logger.warning(
            "MCP server 失败 · profile=%s server=%s: %s", key[0], key[1], error
        )

    def _cancel_idle_timer(self, key: tuple[str, str]) -> None:
        """取消空闲计时器 · Cancel the idle timer."""
        runtime = self._runtimes.get(key)
        if runtime is not None and runtime.idle_timer is not None:
            runtime.idle_timer.cancel()
            runtime.idle_timer = None

    def _maybe_idle(self, key: tuple[str, str]) -> None:
        """一次操作结束后决定连接该 ready 还是进入 idle（租约 > 0 ⇒ 不空闲）."""
        runtime = self._runtimes.get(key)
        if runtime is None or runtime.connection is None:
            return
        if self.lease_count(key[0]) > 0:
            self._cancel_idle_timer(key)
            if runtime.state == STATE_IDLE:
                with self._lock:
                    runtime.state = STATE_READY
            self._start_keepalive(key)
            return
        self._cancel_keepalive(key)
        if runtime.state != STATE_READY:
            return
        with self._lock:
            runtime.state = STATE_IDLE
        self._arm_idle_timer(key)

    def _arm_idle_timer(self, key: tuple[str, str]) -> None:
        """开始计空闲 TTL（租约必须为 0）· Arm the idle timer."""
        runtime = self._runtimes.get(key)
        loop = self._loop
        if runtime is None or runtime.connection is None:
            return
        if loop is None or loop.is_closed():
            return
        self._cancel_idle_timer(key)
        ttl = float(runtime.idle_timeout)
        if ttl <= 0:
            loop.create_task(self._close_connection(key, reason="idle"))
            return
        runtime.idle_timer = loop.call_later(ttl, self._on_idle_timeout, key)

    def _on_idle_timeout(self, key: tuple[str, str]) -> None:
        """空闲 TTL 到期：租约仍为 0 才关 · Idle TTL fired."""
        runtime = self._runtimes.get(key)
        if runtime is None:
            return
        runtime.idle_timer = None
        if runtime.state != STATE_IDLE or runtime.connection is None:
            return
        if self.lease_count(key[0]) > 0:
            return
        loop = self._loop
        if loop is not None and not loop.is_closed():
            loop.create_task(self._close_connection(key, reason="idle"))

    def _resume_idle_for_profile(self, profile: str) -> None:
        """租约被取走：该 Profile 的 idle 连接回到 ready、计时器取消 · Lease acquired."""
        for key, runtime in list(self._runtimes.items()):
            if key[0] != profile:
                continue
            self._cancel_idle_timer(key)
            if runtime.state == STATE_IDLE and runtime.connection is not None:
                with self._lock:
                    runtime.state = STATE_READY
            if runtime.connection is not None:
                self._start_keepalive(key)

    def _schedule_idle_for_profile(self, profile: str) -> None:
        """租约归零：该 Profile 的活连接开始计空闲 TTL · Lease released."""
        if self.lease_count(profile) > 0:
            return
        for key, runtime in list(self._runtimes.items()):
            if key[0] != profile:
                continue
            self._cancel_keepalive(key)
            if runtime.connection is None or runtime.state != STATE_READY:
                continue
            with self._lock:
                runtime.state = STATE_IDLE
            self._arm_idle_timer(key)

    # ── 断线重连 · Reconnect with exponential backoff (#92c) ─────

    def _schedule_reconnect(self, key: tuple[str, str]) -> None:
        """安排一次后台重连（只在有 run 租约时；错误只隔离该 server）."""
        runtime = self._runtimes.get(key)
        loop = self._loop
        if runtime is None or self._closed or loop is None or loop.is_closed():
            return
        if threading.current_thread() is not self._loop_thread:
            loop.call_soon_threadsafe(self._schedule_reconnect, key)
            return
        if self.lease_count(key[0]) <= 0:
            return  # 无租约：下次调用按需重连（不做后台轮询）
        if runtime.reconnect_task is not None and not runtime.reconnect_task.done():
            return
        runtime.reconnect_task = loop.create_task(self._reconnect_loop(key))

    async def _reconnect_loop(self, key: tuple[str, str]) -> None:
        """指数退避重连；成功后刷新缓存并通知注册层 · Backoff reconnect loop."""
        runtime = self._runtimes.get(key)
        if runtime is None:
            return
        profile, server = key
        try:
            while not self._closed and self.lease_count(profile) > 0:
                attempts = runtime.reconnect_attempts
                if attempts >= self._reconnect_max_attempts:
                    logger.warning(
                        "MCP 重连放弃（已达上限 %d）· profile=%s server=%s",
                        self._reconnect_max_attempts,
                        profile,
                        server,
                    )
                    return
                delay = min(
                    self._reconnect_initial_backoff * (2 ** attempts),
                    self._reconnect_max_backoff,
                )
                await asyncio.sleep(delay)
                if self._closed or self.lease_count(profile) <= 0:
                    return
                try:
                    settings, error = self._load_settings_safe(profile)
                    if error is not None or settings is None:
                        return
                    spec = settings.servers.get(server)
                    if spec is None or not spec.enabled:
                        return
                    connection = await self._connect(profile, spec, settings)
                    metadata = await self._fetch_metadata(connection, spec)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001 - 失败退避重试，不崩
                    runtime.reconnect_attempts = attempts + 1
                    translated = (
                        exc
                        if isinstance(exc, MCPError)
                        else translate_error(exc, profile=profile, server=server)
                    )
                    runtime.last_error = str(translated)
                    logger.warning(
                        "MCP 重连失败（第 %d 次，backoff=%.3fs）· profile=%s server=%s: %s",
                        attempts + 1,
                        delay,
                        profile,
                        server,
                        translated,
                    )
                    if runtime.connection is not None:
                        await self._close_connection(key, reason="reconnect-failed")
                    continue
                fingerprint = spec.fingerprint()
                self._cache[key] = _CacheEntry(fingerprint=fingerprint, metadata=metadata)
                runtime.reconnect_attempts = 0
                runtime.last_error = None
                logger.info(
                    "MCP 重连成功 · profile=%s server=%s", profile, server
                )
                self._notify_change(profile, server, metadata)
                return
        finally:
            if runtime.reconnect_task is asyncio.current_task():
                runtime.reconnect_task = None

    # ── 保活 · Keepalive（租约期间保持连接）──────────────────────

    def _keepalive_interval_for(self, spec: MCPServerSpec) -> float | None:
        """该 server 的保活间隔：显式配置优先；HTTP 家族默认开启，stdio 默认关闭."""
        if spec.keepalive_interval is not None:
            return float(spec.keepalive_interval)
        if spec.transport == TRANSPORT_STDIO:
            return None
        interval = float(self._keepalive_interval_seconds)
        return interval if interval > 0 else None

    def _start_keepalive(self, key: tuple[str, str]) -> None:
        """租约有余额且有活连接时启动保活循环 · Start keepalive loop."""
        runtime = self._runtimes.get(key)
        loop = self._loop
        if runtime is None or loop is None or loop.is_closed():
            return
        if runtime.connection is None or runtime.spec is None:
            return
        if self.lease_count(key[0]) <= 0:
            return
        interval = self._keepalive_interval_for(runtime.spec)
        if interval is None or interval <= 0:
            return
        if runtime.keepalive_task is not None and not runtime.keepalive_task.done():
            return
        runtime.keepalive_task = loop.create_task(self._keepalive_loop(key, interval))

    def _cancel_keepalive(self, key: tuple[str, str]) -> None:
        """停止保活循环 · Cancel keepalive loop."""
        runtime = self._runtimes.get(key)
        if runtime is None:
            return
        task = runtime.keepalive_task
        runtime.keepalive_task = None
        if task is not None and not task.done() and task is not asyncio.current_task():
            task.cancel()

    async def _keepalive_loop(self, key: tuple[str, str], interval: float) -> None:
        """周期 ping（不支持则退回 list_tools）；失败关闭连接并按租约重连."""
        profile, server = key
        runtime = self._runtimes.get(key)
        if runtime is None:
            return
        try:
            while not self._closed and self.lease_count(profile) > 0:
                await asyncio.sleep(interval)
                if self._closed or self.lease_count(profile) <= 0:
                    return
                connection = runtime.connection
                if connection is None or connection.closed:
                    return
                spec = runtime.spec
                if spec is None:
                    return
                probe_timeout = min(_KEEPALIVE_RPC_TIMEOUT_SECONDS, max(spec.timeout, 1.0))
                try:
                    await self._submit(
                        connection,
                        lambda client: self._keepalive_probe(client),
                        timeout=probe_timeout,
                        profile=profile,
                        server=server,
                    )
                except asyncio.CancelledError:
                    raise
                except MCPError as exc:
                    if self._closed:
                        return
                    runtime.last_error = str(exc)
                    logger.warning(
                        "MCP keepalive 失败，将关闭并按租约重连 · profile=%s server=%s: %s",
                        profile,
                        server,
                        exc,
                    )
                    await self._close_connection(key, reason="keepalive-failed")
                    self._schedule_reconnect(key)
                    return
        finally:
            if runtime.keepalive_task is asyncio.current_task():
                runtime.keepalive_task = None

    @staticmethod
    async def _keepalive_probe(client: Any) -> Any:
        """``ping`` 优先；server 不支持（-32601）时退回 ``list_tools``."""
        try:
            return await client.send_ping()
        except Exception as exc:  # noqa: BLE001 - 只对「方法不存在」退回
            detail = str(exc).casefold()
            code = getattr(exc, "code", None)
            if code == -32601 or "method not found" in detail or "-32601" in detail:
                return await client.list_tools()
            raise

    # ── 列表变化通知 · list_changed handling (#92c) ────────────────

    async def _handle_message(self, profile: str, server: str, message: Any) -> None:
        """SDK ``message_handler``：识别 list_changed 并安排元数据刷新."""
        if isinstance(message, Exception):
            return
        method = getattr(message, "method", None)
        if method is None:
            root = getattr(message, "root", None)
            method = getattr(root, "method", None)
        if method in _LIST_CHANGED_METHODS:
            logger.info(
                "MCP 列表变化通知 · profile=%s server=%s method=%s",
                profile,
                server,
                method,
            )
            self._schedule_metadata_refresh(profile, server)

    def _schedule_metadata_refresh(self, profile: str, server: str) -> None:
        """安排一次列表刷新（同一 server 单飞）· Schedule metadata refresh."""
        key = (profile, server)
        runtime = self._runtimes.get(key)
        loop = self._loop
        if runtime is None or loop is None or loop.is_closed() or self._closed:
            return
        if threading.current_thread() is not self._loop_thread:
            loop.call_soon_threadsafe(self._schedule_metadata_refresh, profile, server)
            return
        if runtime.refresh_task is not None and not runtime.refresh_task.done():
            return
        runtime.refresh_task = loop.create_task(self._refresh_metadata(key))

    async def _refresh_metadata(self, key: tuple[str, str]) -> None:
        """重拉元数据 → 更新缓存 → 通知注册层（失败保留旧缓存）."""
        profile, server = key
        runtime = self._runtimes.get(key)
        try:
            if runtime is None or runtime.connection is None or runtime.spec is None:
                return
            spec = runtime.spec
            try:
                metadata = await self._fetch_metadata(runtime.connection, spec)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - 列表刷新失败保留旧缓存
                logger.warning(
                    "MCP 列表刷新失败（保留旧缓存）· profile=%s server=%s: %s",
                    profile,
                    server,
                    translate_error(exc, profile=profile, server=server),
                )
                return
            if runtime.connection is None or runtime.spec is not spec:
                return
            self._cache[key] = _CacheEntry(fingerprint=spec.fingerprint(), metadata=metadata)
            self._notify_change(profile, server, metadata)
        finally:
            if runtime is not None and runtime.refresh_task is asyncio.current_task():
                runtime.refresh_task = None


# ── 进程内单例 · Process-wide default manager ─────────────────────

_DEFAULT_MANAGER: MCPManager | None = None
_DEFAULT_LOCK = threading.Lock()


def get_mcp_manager() -> MCPManager:
    """进程内默认 :class:`MCPManager`（单例；**不**建线程、**不**连 server）."""
    global _DEFAULT_MANAGER
    with _DEFAULT_LOCK:
        if _DEFAULT_MANAGER is None:
            _DEFAULT_MANAGER = MCPManager()
        return _DEFAULT_MANAGER


async def shutdown_mcp_manager() -> None:
    """关闭进程内默认 manager 并清掉单例（进程退出 / profile 卸载时调用）."""
    global _DEFAULT_MANAGER
    with _DEFAULT_LOCK:
        manager = _DEFAULT_MANAGER
        _DEFAULT_MANAGER = None
    if manager is not None:
        await manager.shutdown()


__all__ = [
    "DEFAULT_CALL_TIMEOUT_SECONDS",
    "MCP_SDK_PIN",
    "STATES",
    "STATE_CLOSED",
    "STATE_CONNECTING",
    "STATE_DISCONNECTED",
    "STATE_IDLE",
    "STATE_READY",
    "MCPDiscoveryResult",
    "MCPManager",
    "MCPServerDiscovery",
    "MCPServerMetadata",
    "MCPServerStatus",
    "MCPToolResult",
    "build_http_client",
    "build_stdio_params",
    "create_client",
    "get_mcp_manager",
    "require_sdk",
    "shutdown_mcp_manager",
]
