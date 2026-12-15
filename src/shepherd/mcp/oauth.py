"""MCP HTTP OAuth（SDK ``OAuthClientProvider`` 路径）· OAuth for HTTP transports.

设计见：``docs/design/mcp-client.md``（§ 配置 · § HTTP 认证 / OAuth · § 安全边界）。

对齐 Hermes 的 HTTP OAuth 路径：

- 认证由 SDK 的 ``OAuthClientProvider`` 完成（受保护资源元数据发现 → 授权服务器元数据
  发现 → 动态客户端注册 / 预注册 client_id → PKCE 授权码流程 → 令牌交换 → 刷新）；
- 令牌与客户端注册信息落盘在 ``$SHEPHERD_HOME/mcp-oauth/<profile>/<server>.json``
  （目录 0700 / 文件 0600，原子写），进程重启后仍可刷新；
- **不打印令牌 / 请求头值**：本模块的任何日志与错误文案都只报 profile / server / 路径；
- 非交互环境且没有已缓存令牌 ⇒ **显式报错**（``MCPOAuthError``），不挂起、不假装已认证。

测试注入点：``handlers`` 工厂 ``(spec, redirect_uri) -> (redirect_handler,
callback_handler)`` —— 测试用本地 mock 授权服务器驱动完整流程，不依赖外网。
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import socket
import sys
import time
import webbrowser
from collections.abc import Awaitable, Callable, Mapping
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from shepherd.paths import get_shepherd_home

from .config import TRANSPORT_STDIO, MCPServerSpec
from .errors import MCPOAuthError

logger = logging.getLogger(__name__)

#: 令牌文件所在子目录（相对 ``SHEPHERD_HOME``）· Token store dir under SHEPHERD_HOME.
OAUTH_DIR_NAME = "mcp-oauth"
#: 本地回调路径 · Local redirect path.
CALLBACK_PATH = "/callback"
#: 交互式授权等待回调的默认超时（秒）· Default callback timeout (seconds).
DEFAULT_OAUTH_TIMEOUT_SECONDS = 300.0

_UNSAFE_FILENAME = re.compile(r"[^A-Za-z0-9_.-]+")


def _safe_component(value: str) -> str:
    """把 profile / server 名收敛成安全文件名分量（不含路径分隔符）."""
    text = _UNSAFE_FILENAME.sub("_", str(value or "").strip())
    return text or "_"


class MCPOAuthStorage:
    """把 OAuth 令牌与客户端注册信息持久化到磁盘 · Persist OAuth state.

    文件格式：``{"tokens": {...}, "client_info": {...}}``；令牌里额外记录绝对过期时间
    ``expires_at``（读取时折算回相对 ``expires_in``，避免进程重启后把过期令牌当有效）。

    目录 0700 / 文件 0600；值**只**用于 SDK 的请求头，不写日志。
    """

    def __init__(self, profile: str, server: str, *, home: str | None = None) -> None:
        base = os.path.expanduser(home) if home else get_shepherd_home()
        self._dir = Path(base) / OAUTH_DIR_NAME / _safe_component(profile)
        self._path = self._dir / f"{_safe_component(server)}.json"

    @property
    def path(self) -> Path:
        """令牌文件路径（可安全打印：不含令牌值）."""
        return self._path

    def _read(self) -> dict[str, Any]:
        try:
            raw = self._path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return {}
        except OSError as exc:
            logger.warning("MCP OAuth 状态文件不可读（已忽略）: %s (%s)", self._path, type(exc).__name__)
            return {}
        try:
            data = json.loads(raw)
        except ValueError:
            logger.warning("MCP OAuth 状态文件损坏（已忽略）: %s", self._path)
            return {}
        return data if isinstance(data, dict) else {}

    def _write(self, data: Mapping[str, Any]) -> None:
        self._dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            os.chmod(self._dir, 0o700)
        except OSError:  # pragma: no cover - 非 POSIX / 权限受限
            pass
        tmp = self._path.with_name(self._path.name + ".tmp")
        tmp.write_text(json.dumps(dict(data), sort_keys=True), encoding="utf-8")
        try:
            os.chmod(tmp, 0o600)
        except OSError:  # pragma: no cover
            pass
        os.replace(tmp, self._path)

    def has_tokens(self) -> bool:
        """磁盘上是否有已缓存令牌（同步；不读入内存值）."""
        data = self._read()
        tokens = data.get("tokens")
        return isinstance(tokens, dict) and bool(tokens.get("access_token") or tokens.get("refresh_token"))

    # ── SDK TokenStorage 协议（async）· SDK TokenStorage protocol ──

    async def get_tokens(self) -> Any:
        """读取令牌；过期时间按 ``expires_at`` 折算 · Load tokens (rebasing expiry)."""
        try:
            from mcp.shared.auth import OAuthToken
        except Exception:  # pragma: no cover - SDK 缺失由 require_sdk 显式报
            return None
        data = self._read()
        raw = data.get("tokens")
        if not isinstance(raw, dict):
            return None
        payload = dict(raw)
        expires_at = payload.pop("expires_at", None)
        if expires_at is not None:
            try:
                payload["expires_in"] = int(max(float(expires_at) - time.time(), 0))
            except (TypeError, ValueError):
                payload.pop("expires_in", None)
        try:
            return OAuthToken.model_validate(payload)
        except Exception as exc:  # noqa: BLE001 - 损坏令牌按未登录处理，不泄值
            logger.warning("MCP OAuth 令牌文件校验失败（已忽略）: %s (%s)", self._path, type(exc).__name__)
            return None

    async def set_tokens(self, tokens: Any) -> None:
        """持久化令牌（附绝对 ``expires_at``）."""
        payload = dict(tokens.model_dump(mode="json", exclude_none=True))
        expires_in = getattr(tokens, "expires_in", None)
        if expires_in is not None:
            try:
                payload["expires_at"] = time.time() + int(expires_in)
            except (TypeError, ValueError):
                pass
        data = self._read()
        data["tokens"] = payload
        self._write(data)

    async def get_client_info(self) -> Any:
        """读取动态注册得到的客户端信息 · Load registered client info."""
        try:
            from mcp.shared.auth import OAuthClientInformationFull
        except Exception:  # pragma: no cover
            return None
        raw = self._read().get("client_info")
        if not isinstance(raw, dict):
            return None
        try:
            return OAuthClientInformationFull.model_validate(raw)
        except Exception as exc:  # noqa: BLE001
            logger.warning("MCP OAuth 客户端信息校验失败（已忽略）: %s (%s)", self._path, type(exc).__name__)
            return None

    async def set_client_info(self, client_info: Any) -> None:
        """持久化客户端信息 · Persist client info."""
        data = self._read()
        data["client_info"] = dict(client_info.model_dump(mode="json", exclude_none=True))
        self._write(data)

    def clear(self) -> None:
        """删除本地令牌文件（显式注销 / 测试清理用）."""
        try:
            self._path.unlink()
        except FileNotFoundError:
            pass


# ── 回调处理 · Redirect / callback handlers ───────────────────────


def _free_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def resolve_redirect_uri(spec: MCPServerSpec) -> str:
    """计算 OAuth 回调 URI（配置优先；否则 ``http://127.0.0.1:<free port>/callback``）."""
    oauth = spec.oauth if isinstance(spec.oauth, Mapping) else {}
    configured = str(oauth.get("redirect_uri") or "").strip()
    if configured:
        return configured
    host = str(oauth.get("redirect_host") or "127.0.0.1").strip() or "127.0.0.1"
    raw_port = oauth.get("redirect_port")
    port = int(raw_port) if isinstance(raw_port, int) and raw_port > 0 else _free_loopback_port()
    return f"http://{host}:{port}{CALLBACK_PATH}"


def _is_interactive() -> bool:
    """当前会话是否可交互（有 TTY 或显式开关）· Interactive session available?"""
    if os.environ.get("SHEPHERD_MCP_OAUTH_INTERACTIVE") == "1":
        return True
    try:
        return bool(sys.stdin and sys.stdin.isatty())
    except Exception:  # pragma: no cover - 关闭的 stdin
        return False


async def _default_redirect_handler(authorization_url: str) -> None:
    """打开浏览器；非交互环境直接显式报错（不挂起）."""
    if not _is_interactive():
        raise MCPOAuthError(
            "MCP OAuth 需要一次交互式授权，但当前会话不可交互且没有已缓存令牌 —— "
            "请在有终端的环境完成授权（令牌落盘后可无交互刷新），"
            "或先在同机交互会话中登录一次"
        )
    try:
        opened = webbrowser.open(authorization_url)
    except Exception:  # pragma: no cover - 无浏览器环境
        opened = False
    if not opened:
        logger.info("MCP OAuth: 请在浏览器中打开授权链接完成登录（链接含 state / PKCE，不含令牌）: %s", authorization_url)


def _make_default_callback_handler(redirect_uri: str, *, timeout: float) -> Callable[[], Awaitable[Any]]:
    """造等待本地回调 HTTP 请求的 handler（返回 ``AuthorizationCodeResult``）."""
    parsed = urlparse(redirect_uri)
    host = parsed.hostname or "127.0.0.1"
    port = parsed.port or 80
    expected_path = parsed.path or CALLBACK_PATH

    async def _wait() -> Any:
        from mcp.shared.auth import AuthorizationCodeResult

        result_future: asyncio.Future[tuple[str, str]] = asyncio.get_running_loop().create_future()

        async def _handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            try:
                request_line = await reader.readline()
                while True:  # 丢弃请求头
                    line = await reader.readline()
                    if not line or line in (b"\r\n", b"\n"):
                        break
                target = request_line.decode("utf-8", "replace").split(" ")[1] if b" " in request_line else ""
                parsed_target = urlparse(target)
                if parsed_target.path != expected_path:
                    status = "404 Not Found"
                    body = b"Not found"
                else:
                    query = parse_qs(parsed_target.query)
                    code = (query.get("code") or [""])[0]
                    state = (query.get("state") or [""])[0]
                    error = (query.get("error") or [""])[0]
                    if error:
                        body = f"Authorization failed: {error}".encode()
                        status = "400 Bad Request"
                        if not result_future.done():
                            result_future.set_exception(
                                MCPOAuthError(f"MCP OAuth 授权被拒绝或失败（{error}）")
                            )
                    elif code:
                        body = b"Authorization complete. You can close this window."
                        status = "200 OK"
                        if not result_future.done():
                            result_future.set_result((code, state))
                    else:
                        body = b"Missing code"
                        status = "400 Bad Request"
                writer.write(
                    f"HTTP/1.1 {status}\r\nContent-Type: text/plain; charset=utf-8\r\n"
                    f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode()
                    + body
                )
                await writer.drain()
            finally:
                writer.close()
                try:
                    await writer.wait_closed()
                except Exception:  # pragma: no cover
                    pass

        try:
            server = await asyncio.start_server(_handle, host=host, port=port)
        except OSError as exc:
            raise MCPOAuthError(
                f"MCP OAuth 本地回调端口 {host}:{port} 无法监听：{type(exc).__name__}"
            ) from None
        try:
            async with server:
                try:
                    code, state = await asyncio.wait_for(result_future, timeout=timeout)
                except TimeoutError:
                    raise MCPOAuthError(
                        f"MCP OAuth 等待授权回调超时（{timeout:g}s）"
                    ) from None
            return AuthorizationCodeResult(code=code, state=state)
        finally:
            if not result_future.done():
                result_future.cancel()

    return _wait


def default_oauth_handlers(
    spec: MCPServerSpec, redirect_uri: str
) -> tuple[Callable[[str], Awaitable[None]], Callable[[], Awaitable[Any]]]:
    """默认交互式回调处理器（浏览器 + 本地回调 HTTP 服务）."""
    oauth = spec.oauth if isinstance(spec.oauth, Mapping) else {}
    raw_timeout = oauth.get("timeout")
    timeout = float(raw_timeout) if isinstance(raw_timeout, (int, float)) and not isinstance(raw_timeout, bool) else DEFAULT_OAUTH_TIMEOUT_SECONDS
    return _default_redirect_handler, _make_default_callback_handler(redirect_uri, timeout=timeout)


# ── SDK provider 构造 · Build the SDK OAuth provider ──────────────


def _provider_class() -> Any:
    """SDK ``OAuthClientProvider`` 的薄子类：初始化时补上过期时间 / 元数据预取.

    SDK 的 ``_initialize`` 只加载令牌与客户端信息，不设置 ``token_expiry_time`` ——
    进程重启后过期令牌会被当成有效令牌直接发出，直到 401 才走完整重新授权（而不是
    刷新）。这里按绝对过期时间补齐（与 Hermes 的 provider 行为一致），并在有令牌
    时预取受保护资源 / 授权服务器元数据，让刷新请求打到正确的 token endpoint。
    """
    from mcp.client.auth.oauth2 import OAuthClientProvider as _SDKProvider

    class ShepherdOAuthClientProvider(_SDKProvider):
        async def _initialize(self) -> None:
            await super()._initialize()
            ctx = self.context
            tokens = ctx.current_tokens
            if tokens is not None and tokens.expires_in is not None:
                if tokens.expires_in <= 0:
                    ctx.token_expiry_time = time.time() - 1
                else:
                    ctx.update_token_expiry(tokens)
            if tokens is not None and ctx.oauth_metadata is None:
                try:
                    await self._prefetch_metadata()
                except Exception as exc:  # noqa: BLE001 - 预取失败由 SDK 的 401 分支再发现
                    logger.debug(
                        "MCP OAuth 元数据预取失败（非致命）· %s: %s",
                        type(exc).__name__,
                        exc,
                    )

        async def _prefetch_metadata(self) -> None:
            """有缓存令牌时预取 PRM / ASM（只用于刷新时找对 token endpoint）."""
            import httpx2
            from mcp.client.auth.utils import (
                build_oauth_authorization_server_metadata_discovery_urls,
                build_protected_resource_metadata_discovery_urls,
                create_oauth_metadata_request,
                handle_auth_metadata_response,
                handle_protected_resource_response,
                validate_metadata_issuer,
            )

            ctx = self.context
            server_url = ctx.server_url
            async with httpx2.AsyncClient(timeout=10.0) as client:
                for url in build_protected_resource_metadata_discovery_urls(None, server_url):
                    try:
                        response = await client.send(create_oauth_metadata_request(url))
                    except Exception:  # noqa: BLE001
                        continue
                    prm = await handle_protected_resource_response(response)
                    if prm:
                        try:
                            await self._validate_resource_match(prm)
                        except Exception:  # noqa: BLE001 - 不匹配的元数据不采信
                            continue
                        ctx.protected_resource_metadata = prm
                        if prm.authorization_servers:
                            ctx.auth_server_url = str(prm.authorization_servers[0])
                        break
                for url in build_oauth_authorization_server_metadata_discovery_urls(
                    ctx.auth_server_url, server_url
                ):
                    try:
                        response = await client.send(create_oauth_metadata_request(url))
                    except Exception:  # noqa: BLE001
                        continue
                    ok, asm = await handle_auth_metadata_response(response)
                    if not ok:
                        break
                    if asm:
                        if ctx.auth_server_url is not None:
                            validate_metadata_issuer(asm, ctx.auth_server_url)
                        ctx.oauth_metadata = asm
                        break

    return ShepherdOAuthClientProvider


def build_oauth_provider(
    spec: MCPServerSpec,
    *,
    profile: str,
    home: str | None = None,
    handlers: Callable[[MCPServerSpec, str], tuple[Callable[[str], Awaitable[None]], Callable[[], Awaitable[Any]]]] | None = None,
) -> Any:
    """按 server 配置造 SDK ``OAuthClientProvider`` · Build the OAuth client provider.

    Raises:
        MCPOAuthError: 配置不合法 / 非交互环境无缓存令牌 / 无法注册回调端口。
    """
    if spec.transport == TRANSPORT_STDIO:
        raise MCPOAuthError(
            f"MCP server {spec.name!r} 使用 stdio 传输，不支持 auth: oauth",
            profile=profile,
            server=spec.name,
        )
    try:
        from mcp.shared.auth import OAuthClientInformationFull, OAuthClientMetadata
    except Exception as exc:  # pragma: no cover - SDK 缺失由 require_sdk 显式报
        raise MCPOAuthError(
            f"MCP SDK OAuth 模块不可用：{type(exc).__name__}",
            profile=profile,
            server=spec.name,
        ) from exc

    oauth_cfg: Mapping[str, Any] = spec.oauth if isinstance(spec.oauth, Mapping) else {}
    storage = MCPOAuthStorage(profile, spec.name, home=home)
    redirect_uri = resolve_redirect_uri(spec)

    handler_source = handlers
    if handler_source is None:
        if not _is_interactive() and not storage.has_tokens():
            raise MCPOAuthError(
                f"MCP server {spec.name!r} 需要 OAuth 授权，但当前会话不可交互且没有已缓存令牌 —— "
                "请在有终端的环境完成一次授权（令牌会落盘供后台刷新）",
                profile=profile,
                server=spec.name,
            )
        handler_source = default_oauth_handlers
    redirect_handler, callback_handler = handler_source(spec, redirect_uri)

    client_id = str(oauth_cfg.get("client_id") or "").strip()
    client_secret = str(oauth_cfg.get("client_secret") or "").strip() or None
    token_auth_method = "client_secret_post" if client_secret else "none"
    scope_raw = oauth_cfg.get("scopes")
    if isinstance(scope_raw, str):
        scope = scope_raw.strip() or None
    elif isinstance(scope_raw, (list, tuple)):
        scope = " ".join(str(item).strip() for item in scope_raw if str(item).strip()) or None
    else:
        scope = None

    client_metadata = OAuthClientMetadata(
        client_name="shepherd",
        redirect_uris=[redirect_uri],
        grant_types=["authorization_code", "refresh_token"],
        response_types=["code"],
        token_endpoint_auth_method=token_auth_method,
        scope=scope,
    )

    provider_cls = _provider_class()
    provider = provider_cls(
        server_url=spec.url,
        client_metadata=client_metadata,
        storage=storage,
        redirect_handler=redirect_handler,
        callback_handler=callback_handler,
    )
    if client_id:
        # 预注册 client_id：写入 SDK 读取的 client_info 槽位，跳过动态注册。
        client_info = OAuthClientInformationFull(
            client_id=client_id,
            client_secret=client_secret,
            redirect_uris=[redirect_uri],
            grant_types=["authorization_code", "refresh_token"],
            response_types=["code"],
            token_endpoint_auth_method=token_auth_method,
            scope=scope,
        )
        data = storage._read()  # noqa: SLF001 - 同模块存储内部槽位
        data["client_info"] = dict(client_info.model_dump(mode="json", exclude_none=True))
        storage._write(data)  # noqa: SLF001
    return provider


def oauth_storage_path(profile: str, server: str, *, home: str | None = None) -> Path:
    """令牌文件路径（诊断用；不含令牌值）."""
    return MCPOAuthStorage(profile, server, home=home).path


__all__ = [
    "CALLBACK_PATH",
    "DEFAULT_OAUTH_TIMEOUT_SECONDS",
    "OAUTH_DIR_NAME",
    "build_oauth_provider",
    "default_oauth_handlers",
    "oauth_storage_path",
    "resolve_redirect_uri",
]
