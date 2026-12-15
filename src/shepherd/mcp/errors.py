"""MCP 客户端层的错误与翻译 · Error hierarchy for the MCP client layer.

设计见：docs/design/mcp-client.md（§ 错误与超时翻译）。

分层理由：调用方（工具注册层 / 审批层 / 审计）不该解析 SDK 的异常类型 ——
SDK 每升一个大版本，异常类与模块路径都会漂。本模块把「SDK 错误 / 超时 /
传输失败 / 配置非法 / SDK 缺失」收敛成 **一小组本层异常**，翻译只发生在一处
（:func:`translate_error`）。

🔴 红线：异常文案里绝不出现凭据**值**（只报 server 名 / 变量名 / 字段路径）。
"""

from __future__ import annotations

from collections.abc import Iterator, Sequence


class MCPError(Exception):
    """MCP 客户端层错误基类 · Base class for every error thrown by this layer."""

    def __init__(self, message: str, *, profile: str = "", server: str = "") -> None:
        super().__init__(message)
        self.message = message
        self.profile = profile
        self.server = server


class MCPConfigError(MCPError):
    """配置非法（结构错 / 缺环境变量 / 字面量凭据）· Invalid ``mcp`` config.

    ``issues`` 是**全部**问题（一次列完，不让人修一轮跑一轮）；每条都自带字段路径。
    """

    def __init__(self, issues: Sequence[str], *, profile: str = "") -> None:
        self.issues: tuple[str, ...] = tuple(str(issue) for issue in issues)
        lines = "\n".join(f"  - {issue}" for issue in self.issues)
        super().__init__(
            f"MCP 配置非法（profile={profile or '?'}）:\n{lines}",
            profile=profile,
        )


class MCPUnavailableError(MCPError):
    """SDK 缺失 / 版本不符 —— 显式可见，不静默降级成「没有 MCP 能力」。"""


class MCPConnectionError(MCPError):
    """连不上 / 连接中途断开 / 子进程起不来 · Connection-level failure."""


class MCPOAuthError(MCPError):
    """HTTP OAuth 认证失败（缺令牌 / 授权被拒 / 注册或刷新失败）· OAuth failure.

    文案里**不出现**令牌 / 请求头值；只报 server、阶段与异常类型。
    """


class MCPTimeoutError(MCPError):
    """连接或工具调用超时 · Connect / call timed out."""

    def __init__(
        self,
        message: str,
        *,
        timeout: float,
        profile: str = "",
        server: str = "",
        tool: str = "",
    ) -> None:
        super().__init__(message, profile=profile, server=server)
        self.timeout = timeout
        self.tool = tool


class MCPToolError(MCPError):
    """工具调用失败（server 返回错误 / 结果不合协议 / 本地执行失败）."""

    def __init__(
        self,
        message: str,
        *,
        code: int | None = None,
        profile: str = "",
        server: str = "",
        tool: str = "",
    ) -> None:
        super().__init__(message, profile=profile, server=server)
        self.code = code
        self.tool = tool


# ── 翻译 · Translation ────────────────────────────────────────────


def _leaves(exc: BaseException) -> Iterator[BaseException]:
    """把异常组（anyio / asyncio 任务组用组抛）摊成叶子异常 · Flatten groups."""
    if isinstance(exc, BaseExceptionGroup):
        for inner in exc.exceptions:
            yield from _leaves(inner)
        return
    yield exc


def _sdk_error_type() -> type[BaseException] | None:
    """SDK 的 JSON-RPC 错误类型（延迟取，SDK 缺席时返回 ``None``）."""
    try:
        from mcp.shared.exceptions import MCPError as SDKError
    except Exception:  # noqa: BLE001 - SDK 缺失由 require_sdk 显式报，这里只做翻译
        return None
    return SDKError


def _is_oauth_shaped(exc: BaseException) -> bool:
    """SDK OAuth 流程异常形态（授权 / 注册 / 令牌刷新失败）· OAuth flow exception?"""
    module = type(exc).__module__ or ""
    if module.startswith("mcp.client.auth"):
        return True
    return type(exc).__name__ in (
        "OAuthFlowError",
        "OAuthTokenError",
        "OAuthRegistrationError",
    )


def _is_connection_shaped(exc: BaseException) -> bool:
    """传输层 / 进程层的失败形态 · Does this exception read as a connection failure?"""
    if isinstance(exc, (ConnectionError, EOFError, OSError)):
        return True
    module = type(exc).__module__ or ""
    return module.startswith(("httpx2", "httpcore", "anyio", "mcp.client"))


def translate_error(
    exc: BaseException,
    *,
    profile: str = "",
    server: str = "",
    tool: str = "",
) -> MCPError:
    """把 SDK / 传输 / 超时异常翻译成本层统一错误类型（**唯一翻译点**）.

    判定顺序：

    1. 已经是本层错误 ⇒ 原样返回（幂等，嵌套翻译不打架）
    2. ``BaseExceptionGroup`` ⇒ 先摊成叶子，按下面的规则取第一个命中
    3. SDK 的 JSON-RPC 错误（``mcp.shared.exceptions.MCPError``）⇒
       有 ``tool`` 时 ``MCPToolError``（带 JSON-RPC 码），否则 ``MCPError``
    4. 超时（内置 ``TimeoutError``）⇒ ``MCPTimeoutError``
    5. 连接/进程形态（``OSError`` / ``EOFError`` / ``httpx2`` / ``anyio`` 传输异常）
       ⇒ ``MCPConnectionError``
    6. 其余：有 ``tool`` ⇒ ``MCPToolError``；否则 ``MCPConnectionError``
       （连接/发现路径上的未知异常按连接失败处理，调用方据此重连）
    """
    leaves = list(_leaves(exc))
    for leaf in leaves:
        if isinstance(leaf, MCPError):
            return leaf

    sdk_error = _sdk_error_type()
    for leaf in leaves:
        if sdk_error is not None and isinstance(leaf, sdk_error):
            code = getattr(leaf, "code", None)
            detail = str(getattr(leaf, "message", "") or leaf)
            message = f"MCP server {server!r} 返回错误：{detail}"
            if tool:
                return MCPToolError(
                    message, code=code, profile=profile, server=server, tool=tool
                )
            return MCPError(message, profile=profile, server=server)

    for leaf in leaves:
        if isinstance(leaf, TimeoutError):
            return MCPTimeoutError(
                f"MCP {('tool call ' + repr(tool)) if tool else 'operation'} "
                f"on server {server!r} timed out",
                timeout=0.0,
                profile=profile,
                server=server,
                tool=tool,
            )

    for leaf in leaves:
        if _is_oauth_shaped(leaf):
            return MCPOAuthError(
                f"MCP server {server!r} OAuth 认证失败：{type(leaf).__name__}: {leaf}",
                profile=profile,
                server=server,
            )

    for leaf in leaves:
        if _is_connection_shaped(leaf):
            return MCPConnectionError(
                f"MCP server {server!r} 连接失败：{type(leaf).__name__}: {leaf}",
                profile=profile,
                server=server,
            )

    head = leaves[0] if leaves else exc
    detail = f"{type(head).__name__}: {head}"
    if tool:
        return MCPToolError(
            f"MCP tool {tool!r} on server {server!r} 失败：{detail}",
            profile=profile,
            server=server,
            tool=tool,
        )
    return MCPConnectionError(
        f"MCP server {server!r} 失败：{detail}", profile=profile, server=server
    )
