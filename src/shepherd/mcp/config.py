"""MCP 客户端配置：解析、校验、``${VAR}`` 插值与配置指纹。

设计见：docs/design/mcp-client.md（§ 配置模型 / § 安全边界）。

配置面（per-profile，字段语义对齐 Hermes 的 ``mcp_servers``）::

    mcp:
      idle_timeout_seconds: 300        # 空闲多久后关闭连接（run 租约归零才计时）
      connect_timeout_seconds: 30      # 连接 + 握手超时
      servers:
        local-demo:
          transport: stdio             # 缺省按 command / url 推断；歧义显式报错
          command: uvx
          args: ["mcp-server-demo"]
          env: {DEMO_TOKEN: "${DEMO_TOKEN}"}
          cwd: ""
          timeout: 60                  # 单次工具调用超时（秒）
          tools:
            include: []                # 显式空表 = 一个都不注册（区别于「没写」）
            exclude: []
        remote-demo:
          transport: streamable-http
          url: "https://mcp.example.com/mcp"
          headers: {Authorization: "Bearer ${REMOTE_MCP_TOKEN}"}
          timeout: 60

三条纪律：

1. **凭据只写引用**：``env`` / ``headers`` 里凭据型键的值必须含 ``${VAR}``，值放
   ``profile.env`` / ``shared.env``；字面量凭据**校验拒绝**（不是告警）。
2. **日志 / 错误不打凭据值**：错误文案只报字段路径与变量名；可安全打印的摘要走
   :meth:`MCPServerSpec.summary`（只列 env **键名**与 header **名**，不含值）。
3. **配置非法显式失败**：:func:`parse_mcp_config` 一次列出**全部**问题并抛
   :class:`MCPConfigError`；``config_validator`` 用 :func:`check_mcp_config` 把同一份
   判据挂进 ``profile validate``。

环境变量读取复用 ``feishu_credentials.env_from_files``（systemd ``EnvironmentFile=``
同口径的唯一实现：``shared.env`` → ``profile.env`` → 进程环境，后者覆盖前者）。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

from shepherd.config_loader import DEFAULT_CONFIG, load_profile_config
from shepherd.feishu_credentials import env_from_files
from shepherd.paths import get_shepherd_home

from .errors import MCPConfigError

# ── 常量 · Constants ──────────────────────────────────────────────

TRANSPORT_STDIO = "stdio"
TRANSPORT_STREAMABLE_HTTP = "streamable-http"
TRANSPORT_SSE = "sse"
#: 本层支持的传输（#92a 的 stdio / streamable-http + #92c 的 SSE）。
TRANSPORTS: tuple[str, ...] = (
    TRANSPORT_STDIO,
    TRANSPORT_STREAMABLE_HTTP,
    TRANSPORT_SSE,
)

#: profile 级默认值的唯一真源是 ``DEFAULT_CONFIG["mcp"]``（本模块不另抄数字）。
DEFAULT_IDLE_TIMEOUT_SECONDS: float = float(
    DEFAULT_CONFIG["mcp"]["idle_timeout_seconds"]
)
DEFAULT_CONNECT_TIMEOUT_SECONDS: float = float(
    DEFAULT_CONFIG["mcp"]["connect_timeout_seconds"]
)

#: 单次工具调用超时的缺省（server 未写 ``timeout`` 时）· Per-server call timeout default.
#: 它不属配置文件的「已声明键」，所以放常量而不是 ``DEFAULT_CONFIG``。
DEFAULT_CALL_TIMEOUT_SECONDS: float = 60.0

#: server 名合法形态：字母/数字开头，仅含字母、数字、下划线、连字符；
#: 不含 ``__``（与 ``mcp__<server>__<tool>`` 的段分隔符冲突）。
SERVER_NAME_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*$")

_INTERPOLATION_PATTERN = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")

_ALLOWED_SERVER_KEYS = frozenset(
    {
        "transport",
        "command",
        "args",
        "env",
        "cwd",
        "url",
        "headers",
        "enabled",
        "timeout",
        "tools",
        "auth",
        "oauth",
        "keepalive_interval",
    }
)
_ALLOWED_TOOLS_KEYS = frozenset({"include", "exclude", "resources", "prompts"})
_ALLOWED_OAUTH_KEYS = frozenset(
    {
        "client_id",
        "client_secret",
        "scopes",
        "redirect_uri",
        "redirect_host",
        "redirect_port",
        "timeout",
    }
)
#: HTTP 传输的认证方式（缺省 / ``oauth``）· Supported HTTP auth modes.
_AUTH_MODES = ("", "oauth")
_ALLOWED_BLOCK_KEYS = frozenset({"servers", "idle_timeout_seconds", "connect_timeout_seconds"})

#: 凭据型名字的词表（env 键 / header 名）· Credential-name words.
#: 刻意比 ``config_schema.CREDENTIAL_KEY_WORDS`` 宽：HTTP header 的 ``Authorization`` /
#: ``Cookie`` / ``X-Api-Key`` 不在那份「配置键」词表里，但它们同样是凭据。
_CREDENTIAL_WORDS = (
    "token",
    "secret",
    "password",
    "passwd",
    "credential",
    "apikey",
    "authorization",
    "cookie",
)
_CREDENTIAL_SEGMENTS = frozenset({"key", "auth", "authn", "bearer", "signature", "session"})


# ── 数据结构 · Data model ─────────────────────────────────────────


@dataclass(frozen=True)
class ConfigIssue:
    """一分配置问题（字段路径 + 文案；**不含任何值**）· One config issue."""

    path: str
    message: str

    def render(self) -> str:
        """``路径: 文案`` 形态 · Human-readable single line."""
        return f"{self.path}: {self.message}"


@dataclass(frozen=True)
class MCPServerSpec:
    """一个已解析的 MCP server 配置（``${VAR}`` 已插值）· Resolved server spec."""

    name: str
    transport: str
    enabled: bool = True
    # stdio
    command: str = ""
    args: tuple[str, ...] = ()
    env: Mapping[str, str] = field(default_factory=dict)
    cwd: str = ""
    # streamable-http / sse
    url: str = ""
    headers: Mapping[str, str] = field(default_factory=dict)
    auth: str = ""
    oauth: Mapping[str, Any] = field(default_factory=dict)
    # 通用
    timeout: float = DEFAULT_CALL_TIMEOUT_SECONDS
    connect_timeout: float = DEFAULT_CONNECT_TIMEOUT_SECONDS
    keepalive_interval: float | None = None
    tools_include: tuple[str, ...] | None = None
    tools_exclude: tuple[str, ...] = ()
    tools_resources: bool = True
    tools_prompts: bool = True

    def fingerprint(self) -> str:
        """配置指纹（含已插值的凭据 —— 换令牌即换指纹 ⇒ 缓存失效、连接重建）.

        指纹是 sha256，**本身不是凭据**（可打印 / 可当缓存键）。
        """
        payload = {
            "name": self.name,
            "transport": self.transport,
            "enabled": self.enabled,
            "command": self.command,
            "args": list(self.args),
            "env": dict(self.env),
            "cwd": self.cwd,
            "url": self.url,
            "headers": dict(self.headers),
            "auth": self.auth,
            "oauth": dict(self.oauth),
            "timeout": self.timeout,
            "connect_timeout": self.connect_timeout,
            "keepalive_interval": self.keepalive_interval,
            "tools_include": None if self.tools_include is None else list(self.tools_include),
            "tools_exclude": list(self.tools_exclude),
            "tools_resources": self.tools_resources,
            "tools_prompts": self.tools_prompts,
        }
        blob = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        return hashlib.sha256(blob.encode("utf-8")).hexdigest()

    def summary(self) -> dict[str, Any]:
        """可安全打印的摘要（**不含任何 env / header / oauth 值**）· Log-safe summary."""
        if self.transport == TRANSPORT_STDIO:
            target: dict[str, Any] = {"command": self.command, "args": list(self.args)}
        else:
            target = {"endpoint": redact_url(self.url)}
        return {
            "name": self.name,
            "transport": self.transport,
            "enabled": self.enabled,
            "target": target,
            "env_keys": sorted(self.env),
            "header_names": sorted(self.headers),
            "auth": self.auth,
            "oauth_keys": sorted(self.oauth),
        }


@dataclass(frozen=True)
class MCPSettings:
    """一个 Profile 的完整 MCP 设置 · Parsed MCP settings for one profile."""

    profile: str
    servers: Mapping[str, MCPServerSpec]
    idle_timeout_seconds: float = DEFAULT_IDLE_TIMEOUT_SECONDS
    connect_timeout_seconds: float = DEFAULT_CONNECT_TIMEOUT_SECONDS

    @property
    def enabled_servers(self) -> tuple[MCPServerSpec, ...]:
        """只含 ``enabled: true`` 的 server（顺序 = 配置书写顺序）."""
        return tuple(spec for spec in self.servers.values() if spec.enabled)

    def server(self, name: str) -> MCPServerSpec | None:
        """按名字取 server（含已禁用）· Look up by server name."""
        return self.servers.get(name)


@dataclass
class _Analysis:
    """静态分析结果（原始值，未插值）· Static analysis of the ``mcp`` block."""

    servers: dict[str, dict[str, Any]] = field(default_factory=dict)
    idle_timeout_seconds: float = DEFAULT_IDLE_TIMEOUT_SECONDS
    connect_timeout_seconds: float = DEFAULT_CONNECT_TIMEOUT_SECONDS
    issues: list[ConfigIssue] = field(default_factory=list)


# ── 判据小工具 · Predicates ───────────────────────────────────────


def looks_like_credential(name: str) -> bool:
    """这个 env 键 / header 名看起来是不是凭据？· Credential-shaped name?

    两段判据（任一命中）：① 去分隔符后含凭据词（``api_key`` → ``apikey``）；
    ② 按 ``-`` / ``_`` / ``.`` / 空格切段后有一段是凭据段（``X-Key`` / ``X-Auth``）。
    """
    lowered = str(name or "").strip().lower()
    if not lowered:
        return False
    compact = re.sub(r"[^a-z0-9]", "", lowered)
    if any(word in compact for word in _CREDENTIAL_WORDS):
        return True
    segments = [seg for seg in re.split(r"[^a-z0-9]+", lowered) if seg]
    return any(seg in _CREDENTIAL_SEGMENTS for seg in segments)


def valid_server_name(name: str) -> bool:
    """server 名是否合法 · Is this a valid server name?"""
    text = str(name or "")
    return bool(SERVER_NAME_PATTERN.match(text)) and "__" not in text


def redact_url(url: str) -> str:
    """只留「协议 + 主机 + 路径」，去掉 userinfo / query / fragment（可能含凭据）."""
    try:
        parts = urlsplit(str(url))
    except ValueError:  # pragma: no cover - urlsplit 几乎不抛
        return "<invalid-url>"
    if not parts.scheme or not parts.hostname:
        return "<url>"
    port = f":{parts.port}" if parts.port else ""
    return f"{parts.scheme}://{parts.hostname}{port}{parts.path}"


def _is_number(value: Any) -> bool:
    """数字（排除 bool —— ``True`` 在 Python 里也是 ``int``）."""
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _check_seconds(
    value: Any, path: str, issues: list[ConfigIssue], *, minimum: float
) -> float:
    """校验秒数（可浮点）· Validate a seconds value."""
    if not _is_number(value) or float(value) < minimum:
        issues.append(
            ConfigIssue(path, f"必须是 ≥{minimum:g} 的数字（秒），当前值类型/取值不合法")
        )
        return minimum
    return float(value)


# ── 静态检查 · Static checks ─────────────────────────────────────


def _infer_transport(entry: Mapping[str, Any]) -> str:
    """按 ``transport`` / ``command`` / ``url`` 推出传输名；推不出返回空串."""
    transport = entry.get("transport")
    if isinstance(transport, str) and transport in TRANSPORTS:
        return transport
    has_command = bool(str(entry.get("command") or "").strip())
    has_url = bool(str(entry.get("url") or "").strip())
    if has_command and not has_url:
        return TRANSPORT_STDIO
    if has_url and not has_command:
        return TRANSPORT_STREAMABLE_HTTP
    return ""


def _check_str_mapping(
    raw: Any, path: str, issues: list[ConfigIssue], *, env_keys: bool
) -> None:
    """校验 ``env`` / ``headers``：字符串映射 + 凭据只许写 ``${VAR}`` 引用."""
    if not isinstance(raw, Mapping):
        issues.append(ConfigIssue(path, "必须是「名字 → 字符串」的映射"))
        return
    for raw_key, raw_value in raw.items():
        key = str(raw_key)
        item_path = f"{path}.{key}"
        if not isinstance(raw_value, str):
            issues.append(ConfigIssue(item_path, "值必须是字符串"))
            continue
        if looks_like_credential(key) and "${" not in raw_value:
            where = "env" if env_keys else "headers"
            issues.append(
                ConfigIssue(
                    item_path,
                    f"{where} 里的凭据只许写 ${{VAR}} 引用（值放 profile.env / shared.env），"
                    "拒绝字面量凭据",
                )
            )


def _check_str_list(raw: Any, path: str, issues: list[ConfigIssue]) -> None:
    """校验字符串列表（``args`` / ``tools.include`` / ``tools.exclude``）."""
    if not isinstance(raw, list) or any(
        not isinstance(item, str) or not item.strip() for item in raw
    ):
        issues.append(ConfigIssue(path, "必须是字符串列表（元素非空）"))


def _check_stdio_fields(path: str, entry: Mapping[str, Any], issues: list[ConfigIssue]) -> None:
    """stdio 专属字段 · stdio-only fields."""
    command = entry.get("command")
    if not isinstance(command, str) or not command.strip():
        issues.append(ConfigIssue(f"{path}.command", "stdio server 必须写 command（可执行文件）"))
    if "args" in entry:
        _check_str_list(entry.get("args"), f"{path}.args", issues)
    if "cwd" in entry and not isinstance(entry.get("cwd"), str):
        issues.append(ConfigIssue(f"{path}.cwd", "必须是字符串路径"))
    if "env" in entry:
        _check_str_mapping(entry.get("env"), f"{path}.env", issues, env_keys=True)
    for forbidden in ("url", "headers", "auth", "oauth"):
        if forbidden in entry:
            issues.append(ConfigIssue(f"{path}.{forbidden}", "stdio server 不使用该字段"))


def _check_http_fields(path: str, entry: Mapping[str, Any], issues: list[ConfigIssue]) -> None:
    """Streamable HTTP / SSE 专属字段 · HTTP-family-only fields."""
    transport_name = _infer_transport(entry) or "streamable-http"
    url = entry.get("url")
    if not isinstance(url, str) or not url.strip():
        issues.append(
            ConfigIssue(f"{path}.url", f"{transport_name} server 必须写 url（http(s) 端点）")
        )
    elif "$" not in url:
        # 含 ${VAR} 的 url 要等插值后才能判结构（在 _resolve_server 里再验一次）
        _check_resolved_url(url, f"{path}.url", issues)
    if "headers" in entry:
        _check_str_mapping(entry.get("headers"), f"{path}.headers", issues, env_keys=False)
    for forbidden in ("command", "args", "env", "cwd"):
        if forbidden in entry:
            issues.append(ConfigIssue(f"{path}.{forbidden}", f"{transport_name} server 不使用该字段"))
    _check_auth_fields(path, entry, issues)


def _check_auth_fields(path: str, entry: Mapping[str, Any], issues: list[ConfigIssue]) -> None:
    """HTTP 认证方式（缺省 / ``oauth``）与 ``oauth`` 块 · HTTP auth validation."""
    if "auth" in entry:
        auth = entry.get("auth")
        if not isinstance(auth, str) or auth.strip().lower() not in _AUTH_MODES:
            issues.append(
                ConfigIssue(
                    f"{path}.auth",
                    f"不支持的 auth {auth!r}（允许：{', '.join(repr(mode) for mode in _AUTH_MODES if mode)}）",
                )
            )
    if "oauth" not in entry:
        return
    oauth = entry.get("oauth")
    auth_mode = str(entry.get("auth") or "").strip().lower()
    if auth_mode != "oauth":
        issues.append(ConfigIssue(f"{path}.oauth", "oauth 配置需要同时写 auth: oauth"))
    if not isinstance(oauth, Mapping):
        issues.append(ConfigIssue(f"{path}.oauth", "必须是对象"))
        return
    for raw_key in oauth:
        key = str(raw_key)
        if key not in _ALLOWED_OAUTH_KEYS:
            issues.append(
                ConfigIssue(
                    f"{path}.oauth.{key}",
                    f"未知字段 {key!r}（允许：{', '.join(sorted(_ALLOWED_OAUTH_KEYS))}）",
                )
            )
    for key in ("client_id", "client_secret", "redirect_uri", "redirect_host"):
        if key in oauth and not isinstance(oauth.get(key), str):
            issues.append(ConfigIssue(f"{path}.oauth.{key}", "必须是字符串"))
    secret = oauth.get("client_secret")
    if isinstance(secret, str) and "client_secret" in oauth and "${" not in secret:
        issues.append(
            ConfigIssue(
                f"{path}.oauth.client_secret",
                "oauth 里的 client_secret 只许写 ${VAR} 引用（值放 profile.env / shared.env），拒绝字面量凭据",
            )
        )
    scopes = oauth.get("scopes")
    if "scopes" in oauth and not (
        isinstance(scopes, str)
        or (isinstance(scopes, list) and all(isinstance(item, str) and item.strip() for item in scopes))
    ):
        issues.append(ConfigIssue(f"{path}.oauth.scopes", "必须是字符串或非空字符串列表"))
    if "redirect_uri" in oauth and isinstance(oauth.get("redirect_uri"), str) and "$" not in oauth["redirect_uri"]:
        _check_resolved_url(oauth["redirect_uri"], f"{path}.oauth.redirect_uri", issues)
    port = oauth.get("redirect_port")
    if "redirect_port" in oauth and (
        not isinstance(port, int) or isinstance(port, bool) or not (1 <= port <= 65535)
    ):
        issues.append(ConfigIssue(f"{path}.oauth.redirect_port", "必须是 1..65535 的整数"))
    if "timeout" in oauth:
        _check_seconds(oauth.get("timeout"), f"{path}.oauth.timeout", issues, minimum=0.001)


def _check_resolved_url(url: str, path: str, issues: list[ConfigIssue]) -> None:
    """（插值后的）URL 结构校验：http(s)、有主机、不得内嵌凭据 · URL shape."""
    try:
        parts = urlsplit(url)
    except ValueError:
        issues.append(ConfigIssue(path, "URL 无法解析"))
        return
    if parts.scheme not in ("http", "https") or not parts.hostname:
        issues.append(ConfigIssue(path, "必须是 http(s) URL（含主机名）"))
        return
    if parts.username or parts.password:
        issues.append(ConfigIssue(path, "URL 不得内嵌凭据 —— 用 headers + ${VAR} 引用"))


def _check_tools_field(path: str, entry: Mapping[str, Any], issues: list[ConfigIssue]) -> None:
    """``tools.include`` / ``tools.exclude`` · Tool filters."""
    if "tools" not in entry:
        return
    tools = entry.get("tools")
    if not isinstance(tools, Mapping):
        issues.append(ConfigIssue(f"{path}.tools", "必须是对象（include / exclude）"))
        return
    for key in sorted(str(k) for k in tools):
        if key not in _ALLOWED_TOOLS_KEYS:
            issues.append(ConfigIssue(f"{path}.tools.{key}", "未知字段（只认 include / exclude）"))
    for key in ("include", "exclude"):
        if key in tools:
            _check_str_list(tools.get(key), f"{path}.tools.{key}", issues)
    for key in ("resources", "prompts"):
        if key in tools and not isinstance(tools.get(key), bool):
            issues.append(ConfigIssue(f"{path}.tools.{key}", "必须是布尔值（true / false）"))


def _check_server_entry(path: str, entry: Mapping[str, Any]) -> list[ConfigIssue]:
    """单个 server 条目的静态检查 · Static checks for one server entry."""
    issues: list[ConfigIssue] = []
    for raw_key in entry:
        key = str(raw_key)
        if key not in _ALLOWED_SERVER_KEYS:
            issues.append(
                ConfigIssue(
                    f"{path}.{key}",
                    f"未知字段 {key!r}（允许：{', '.join(sorted(_ALLOWED_SERVER_KEYS))}）",
                )
            )

    raw_transport = entry.get("transport")
    if raw_transport is not None and (
        not isinstance(raw_transport, str) or raw_transport not in TRANSPORTS
    ):
        issues.append(
            ConfigIssue(
                f"{path}.transport",
                f"不支持的 transport {raw_transport!r}（允许：{', '.join(TRANSPORTS)}）",
            )
        )
    transport = _infer_transport(entry)
    if not transport:
        if raw_transport is None:
            issues.append(
                ConfigIssue(
                    path,
                    "缺少 transport，且无法从 command / url 推断"
                    "（stdio 需要 command；streamable-http 需要 url；两者并存需显式写 transport）",
                )
            )
    elif transport == TRANSPORT_STDIO:
        _check_stdio_fields(path, entry, issues)
    else:
        _check_http_fields(path, entry, issues)

    if "enabled" in entry and not isinstance(entry.get("enabled"), bool):
        issues.append(ConfigIssue(f"{path}.enabled", "必须是布尔值"))
    if "timeout" in entry:
        _check_seconds(entry.get("timeout"), f"{path}.timeout", issues, minimum=0.001)
    if "keepalive_interval" in entry:
        _check_seconds(
            entry.get("keepalive_interval"),
            f"{path}.keepalive_interval",
            issues,
            minimum=0.001,
        )
    _check_tools_field(path, entry, issues)
    return issues


def _analyse(config: Mapping[str, Any] | None) -> _Analysis:
    """分析 ``mcp`` 配置块（结构 + 类型 + 字面量凭据；**不**插值）."""
    out = _Analysis()
    if config is None:
        config = {}
    if not isinstance(config, Mapping):
        out.issues.append(ConfigIssue("mcp", "配置必须是映射（对象）"))
        return out

    block = config.get("mcp")
    if block is None:
        block = {}
    if not isinstance(block, Mapping):
        out.issues.append(
            ConfigIssue(
                "mcp",
                "mcp 必须是对象（servers / idle_timeout_seconds / connect_timeout_seconds）",
            )
        )
        return out

    for raw_key in block:
        key = str(raw_key)
        if key not in _ALLOWED_BLOCK_KEYS:
            out.issues.append(
                ConfigIssue(
                    f"mcp.{key}",
                    f"未知字段 {key!r}（允许：{', '.join(sorted(_ALLOWED_BLOCK_KEYS))}）",
                )
            )

    out.idle_timeout_seconds = _check_seconds(
        block.get("idle_timeout_seconds", DEFAULT_IDLE_TIMEOUT_SECONDS),
        "mcp.idle_timeout_seconds",
        out.issues,
        minimum=0.0,
    )
    out.connect_timeout_seconds = _check_seconds(
        block.get("connect_timeout_seconds", DEFAULT_CONNECT_TIMEOUT_SECONDS),
        "mcp.connect_timeout_seconds",
        out.issues,
        minimum=0.001,
    )

    raw_servers = block.get("servers", {})
    if raw_servers is None:
        raw_servers = {}
    if not isinstance(raw_servers, Mapping):
        out.issues.append(ConfigIssue("mcp.servers", "必须是「server 名 → 配置」的映射"))
        return out

    for raw_name, raw_entry in raw_servers.items():
        name = str(raw_name)
        path = f"mcp.servers.{name}"
        if not valid_server_name(name):
            out.issues.append(
                ConfigIssue(
                    path,
                    "server 名不合法：以字母/数字开头，仅含字母、数字、下划线、连字符，"
                    "且不含 '__'",
                )
            )
            continue
        if not isinstance(raw_entry, Mapping):
            out.issues.append(ConfigIssue(path, "server 配置必须是对象"))
            continue
        out.issues.extend(_check_server_entry(path, raw_entry))
        out.servers[name] = dict(raw_entry)
    return out


def check_mcp_config(config: Mapping[str, Any] | None) -> list[ConfigIssue]:
    """静态检查（结构性；不解析 ``${VAR}``）· Static validation for ``validate_config``.

    ``config_validator`` 用它把 MCP 配置问题挂进 ``profile validate``（同号一次列完）。
    运行时解析走 :func:`parse_mcp_config` —— 两者共用 :func:`_analyse` 的同一份判据。
    """
    return _analyse(config).issues


# ── 插值与解析 · Interpolation & parse ─────────────────────────────


def _interpolate_text(
    value: str, *, path: str, env: Mapping[str, str], issues: list[ConfigIssue]
) -> str:
    """把 ``${VAR}`` 换成 ``env[VAR]``；缺失 / 非法占位符记一条 issue（只报变量名）."""

    def replace(match: re.Match[str]) -> str:
        var = match.group(1)
        if var not in env:
            issues.append(
                ConfigIssue(
                    path,
                    f"环境变量 {var} 未定义（${{VAR}} 从 profile.env / shared.env / 进程环境插值）",
                )
            )
            return ""
        return str(env[var])

    replaced = _INTERPOLATION_PATTERN.sub(replace, value)
    if "${" in replaced:
        issues.append(
            ConfigIssue(path, "非法的 ${VAR} 占位符（变量名须以字母/下划线开头，仅含字母数字下划线）")
        )
    return replaced


def _interpolate_mapping(
    raw: Any, *, path: str, env: Mapping[str, str], issues: list[ConfigIssue]
) -> dict[str, str]:
    """对 ``env`` / ``headers`` 的值逐个插值 · Interpolate a string mapping."""
    out: dict[str, str] = {}
    if not isinstance(raw, Mapping):
        return out
    for raw_key, raw_value in raw.items():
        key = str(raw_key)
        item_path = f"{path}.{key}"
        if not isinstance(raw_value, str):
            issues.append(ConfigIssue(item_path, "值必须是字符串"))
            continue
        out[key] = _interpolate_text(raw_value, path=item_path, env=env, issues=issues)
    return out


def _string_tuple(raw: Any) -> tuple[str, ...]:
    """把已校验的列表读成字符串元组（坏形态由静态检查报过了）."""
    if not isinstance(raw, list):
        return ()
    return tuple(str(item) for item in raw)


def _resolve_server(
    path: str,
    name: str,
    entry: Mapping[str, Any],
    *,
    env: Mapping[str, str],
    connect_timeout: float,
    issues: list[ConfigIssue],
) -> MCPServerSpec:
    """把一条（静态检查通过或仅剩插值问题的）server 配置解析成 spec.

    ``enabled: false`` 的 server **不做插值**（不连接、不为缺变量报错；值原样保留，
    等它被启用 / 配置重载时再解析）。
    """
    enabled = bool(entry.get("enabled", True))
    transport = _infer_transport(entry)
    timeout_raw = entry.get("timeout", DEFAULT_CALL_TIMEOUT_SECONDS)
    timeout = float(timeout_raw) if _is_number(timeout_raw) else DEFAULT_CALL_TIMEOUT_SECONDS

    tools_include: tuple[str, ...] | None = None
    tools_exclude: tuple[str, ...] = ()
    tools_resources = True
    tools_prompts = True
    tools = entry.get("tools")
    if isinstance(tools, Mapping):
        if "include" in tools:
            tools_include = _string_tuple(tools.get("include"))
        tools_exclude = _string_tuple(tools.get("exclude"))
        tools_resources = bool(tools.get("resources", True))
        tools_prompts = bool(tools.get("prompts", True))

    keepalive_raw = entry.get("keepalive_interval")
    keepalive_interval = (
        float(keepalive_raw)
        if isinstance(keepalive_raw, (int, float))
        and not isinstance(keepalive_raw, bool)
        and float(keepalive_raw) > 0
        else None
    )
    auth_mode = str(entry.get("auth") or "").strip().lower()

    def interp(text: str, sub_path: str) -> str:
        if not enabled:
            # 已禁用的 server 不连接、不注册 —— 不做插值（避免为一个不用的 server 报缺变量）
            return text
        return _interpolate_text(text, path=sub_path, env=env, issues=issues)

    oauth_map: dict[str, Any] = {}
    raw_oauth = entry.get("oauth")
    if isinstance(raw_oauth, Mapping) and enabled:
        for raw_key, raw_value in raw_oauth.items():
            key = str(raw_key)
            sub_path = f"{path}.oauth.{key}"
            if isinstance(raw_value, str):
                oauth_map[key] = interp(raw_value, sub_path)
            elif isinstance(raw_value, list):
                oauth_map[key] = [
                    interp(str(item), f"{sub_path}[{index}]")
                    for index, item in enumerate(raw_value)
                ]
            else:
                oauth_map[key] = raw_value
    elif isinstance(raw_oauth, Mapping):
        oauth_map = {str(k): v for k, v in raw_oauth.items()}

    if transport == TRANSPORT_STDIO:
        command = interp(str(entry.get("command") or ""), f"{path}.command")
        args = tuple(
            interp(item, f"{path}.args[{index}]")
            for index, item in enumerate(_string_tuple(entry.get("args")))
        )
        env_map = (
            _interpolate_mapping(entry.get("env"), path=f"{path}.env", env=env, issues=issues)
            if enabled
            else dict(entry.get("env") or {})
        )
        cwd = interp(str(entry.get("cwd") or ""), f"{path}.cwd")
        return MCPServerSpec(
            name=name,
            transport=transport,
            enabled=enabled,
            command=command,
            args=args,
            env=env_map,
            cwd=cwd,
            timeout=timeout,
            connect_timeout=connect_timeout,
            keepalive_interval=keepalive_interval,
            tools_include=tools_include,
            tools_exclude=tools_exclude,
            tools_resources=tools_resources,
            tools_prompts=tools_prompts,
        )

    if transport in (TRANSPORT_STREAMABLE_HTTP, TRANSPORT_SSE):
        url = interp(str(entry.get("url") or ""), f"{path}.url")
        if enabled and url:
            _check_resolved_url(url, f"{path}.url", issues)
        headers = (
            _interpolate_mapping(
                entry.get("headers"), path=f"{path}.headers", env=env, issues=issues
            )
            if enabled
            else dict(entry.get("headers") or {})
        )
        return MCPServerSpec(
            name=name,
            transport=transport,
            enabled=enabled,
            url=url,
            headers=headers,
            auth=auth_mode,
            oauth=oauth_map,
            timeout=timeout,
            connect_timeout=connect_timeout,
            keepalive_interval=keepalive_interval,
            tools_include=tools_include,
            tools_exclude=tools_exclude,
            tools_resources=tools_resources,
            tools_prompts=tools_prompts,
        )

    # 传输推断不出来（静态检查已报过 issue）：占位 spec，调用方会因 issues 抛错
    return MCPServerSpec(
        name=name,
        transport=TRANSPORT_STDIO,
        enabled=enabled,
        timeout=timeout,
        connect_timeout=connect_timeout,
        keepalive_interval=keepalive_interval,
        tools_include=tools_include,
        tools_exclude=tools_exclude,
        tools_resources=tools_resources,
        tools_prompts=tools_prompts,
    )


def parse_mcp_config(
    config: Mapping[str, Any] | None,
    *,
    profile: str = "",
    env: Mapping[str, str] | None = None,
) -> MCPSettings:
    """解析并校验 ``mcp`` 配置块 · Parse + validate the ``mcp`` block.

    Raises:
        MCPConfigError: 任意结构 / 类型 / 插值 / 凭据问题（**一次列完全部**）。
    """
    analysis = _analyse(config)
    issues: list[ConfigIssue] = list(analysis.issues)
    env_map: Mapping[str, str] = env or {}
    specs: dict[str, MCPServerSpec] = {}
    for name, entry in analysis.servers.items():
        specs[name] = _resolve_server(
            f"mcp.servers.{name}",
            name,
            entry,
            env=env_map,
            connect_timeout=analysis.connect_timeout_seconds,
            issues=issues,
        )
    if issues:
        raise MCPConfigError([issue.render() for issue in issues], profile=profile)
    return MCPSettings(
        profile=profile,
        servers=specs,
        idle_timeout_seconds=analysis.idle_timeout_seconds,
        connect_timeout_seconds=analysis.connect_timeout_seconds,
    )


def resolve_env(profile: str, *, home: str | None = None) -> dict[str, str]:
    """``${VAR}`` 的取值来源 · Where ``${VAR}`` resolves from.

    顺序（后者覆盖前者）：``shared.env`` → ``profiles/<id>/profile.env`` → 进程环境。
    与 systemd ``EnvironmentFile=`` 的加载顺序一致（网关/执行体就是这样拿值的）。
    """
    base = os.path.expanduser(home) if home else get_shepherd_home()
    paths = (
        os.path.join(base, "shared.env"),
        os.path.join(base, "profiles", profile, "profile.env"),
    )
    return env_from_files(paths)


def load_mcp_settings(
    profile: str,
    *,
    config: Mapping[str, Any] | None = None,
    env: Mapping[str, str] | None = None,
    home: str | None = None,
) -> MCPSettings:
    """按 Profile 加载并解析 MCP 配置 · Load merged config + resolve ``${VAR}``.

    ``config`` / ``env`` 可显式注入（测试用）；缺省时读合并配置 + env 文件。
    """
    merged = load_profile_config(profile, home) if config is None else config
    env_map = resolve_env(profile, home=home) if env is None else env
    return parse_mcp_config(merged, profile=profile, env=env_map)
