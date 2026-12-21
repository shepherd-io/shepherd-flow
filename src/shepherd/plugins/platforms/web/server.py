"""网页通道 · HTTP 服务（aiohttp）。

路由：
- ``GET  /``                  平台壳
- ``GET  /ui/*``              静态资源（壳的 CSS/JS）
- ``GET  /panel/default.html`` 默认右栏（Story 面板）
- ``GET  /events?session=``   SSE 下行
- ``POST /say``               上行（立即 202，后台跑一轮）
- ``GET  /api/tabs``          左栏页签
- ``GET  /healthz``           健康检查
"""

from __future__ import annotations

import asyncio
import copy
import json
import os
import secrets
import sqlite3
import time
from pathlib import Path
from typing import Any

from aiohttp import ClientSession, ClientTimeout, web

from shepherd import identity as _identity

from . import im
from .adapter import WebAdapter, WebBus
from .auth import (
    COOKIE_CSRF,
    COOKIE_SESSION,
    FAIL_LIMIT,
    COOKIE_MAX_AGE,
    SESSION_TTL,
    AuthStore,
    User,
    load_flute_credential,
    load_flute_token,
)
from .identity_link import ensure_uid

STATIC_DIR = Path(__file__).parent / "static"

# 壳契约版本：内核与「脸」之间唯一的硬约定。
# 壳仓（shepherd-web）在 shell.json 里声明这个号；对不上就回落包内自带的壳。
SHELL_API_VERSION = 1


def _load_shell(ui_dir: "str | None") -> tuple[Path, dict]:
    """决定这次用哪份「脸」。

    优先级：create_app(ui_dir=) > 环境变量 WEB_UI_DIR > 包内 static/。
    外部壳必须带 shell.json 且 api_version 匹配，否则回落并记下原因 ——
    宁可退回自带的脸，也不要在半坏状态下白屏。
    """
    meta: dict = {
        "source": "bundled",
        "api_version": SHELL_API_VERSION,
        "path": str(STATIC_DIR),
    }
    raw = (ui_dir or os.environ.get("WEB_UI_DIR") or "").strip()
    if not raw:
        return STATIC_DIR, meta

    path = Path(raw).expanduser()
    if not path.is_dir():
        meta["reason"] = f"WEB_UI_DIR 不是目录：{raw}"
        return STATIC_DIR, meta

    contract_file = path / "shell.json"
    if not contract_file.is_file():
        meta["reason"] = f"缺少 shell.json：{contract_file}"
        return STATIC_DIR, meta
    try:
        contract = json.loads(contract_file.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        meta["reason"] = f"shell.json 读不了：{exc}"
        return STATIC_DIR, meta

    version = contract.get("api_version")
    if version != SHELL_API_VERSION:
        meta["reason"] = f"api_version 不匹配：壳 {version} / 内核 {SHELL_API_VERSION}"
        return STATIC_DIR, meta

    # 只有 ui 子目录对外暴露：仓库根可以放 README / LICENSE / 脚本，不会被当成静态资源发出去
    sub = str(contract.get("ui") or "ui").strip("/")
    ui_path = (path / sub).resolve()
    try:
        ui_path.relative_to(path.resolve())
    except ValueError:
        meta["reason"] = f"shell.json 的 ui 指到了目录外：{sub}"
        return STATIC_DIR, meta
    if not (ui_path / "index.html").is_file():
        meta["reason"] = f"壳目录里没有 index.html：{ui_path}"
        return STATIC_DIR, meta

    meta.update(
        source="external",
        path=str(ui_path),
        root=str(path),
        name=contract.get("name", ""),
        version=contract.get("version", ""),
    )
    return ui_path, meta

#: 认证模式：
#:   ``auto``（默认）—— 声明了公网 origin 就强制登录，否则免登录（内网/本机）
#:   ``password``    —— 永远要登录
#:   ``none``        —— 永远免登录（只允许内网；公网别用）
WEB_AUTH = os.environ.get("WEB_AUTH", "auto").strip().lower()
#: 站点对外 origin（如 ``https://example.com``）：CSRF 校验的唯一真源。
#: 一个实例可能被多个域名访问（``…/app/`` 挂在两个域名下），因此这里接受
#: **逗号分隔的一组**；哪个域名来的请求都行，但必须逐个精确匹配。
WEB_PUBLIC_ORIGIN = os.environ.get("WEB_PUBLIC_ORIGIN", "").rstrip("/")
WEB_PUBLIC_ORIGINS = tuple(
    o.strip().rstrip("/") for o in WEB_PUBLIC_ORIGIN.split(",") if o.strip()
)
#: 账户库与令牌目录（与 SHEPHERD_HOME 同根，删目录即卸载）。
WEB_DB = os.environ.get("WEB_DB", "")
WEB_SECRETS_DIR = os.environ.get("WEB_SECRETS_DIR", "")
#: 反代把应用挂在子路径时填写（如 ``/app``）；前端全部相对路径，只影响跳转前缀。
WEB_BASE_PATH = os.environ.get("WEB_BASE_PATH", "").rstrip("/")

#: 不需要登录的路径（登录页自己的静态资源也在内）。
PUBLIC_PATHS = {
    "/login",
    "/api/login",
    "/api/setup",
    "/healthz",
    "/favicon.ico",
    "/ui/login.css",
    "/ui/login.js",
}

#: 牧笛地址不再有模块级常量 —— 出站一律在调用时经
#: ``identity.flute_api_base()`` / ``identity.flute_api_url()`` 解析（见 #85）。
#: ⚠️ 历史遗留：进程级「人类令牌」。B2 起**不再使用** —— 网页消息必须以
#: **登录者自己的** device_key 署名（``web-secrets/<username>.json``），
#: 用全局令牌等于把所有人的消息都署成管理员。这里只读出来做「是否仍配置」
#: 的可见性，任何发送路径都不许回落到它。
FLUTE_TOKEN_LEGACY_CONFIGURED = bool(os.environ.get("FLUTE_TOKEN", "").strip())
#: 免登录形态（``WEB_AUTH=none``）下没有登录者 ⇒ 只读调用只能带空凭据（等价回环访问）。
#: 牧笛对非回环请求回 401 时给出这句明确说明，而不是伪装成 502。
FLUTE_NO_CREDENTIAL_ERROR = "无登录凭据，仅回环可用"
#: 牧笛通道页签最多几个（其余留待「更多」）。
FLUTE_TAB_LIMIT = int(os.environ.get("FLUTE_TAB_LIMIT", "5"))
#: 置顶的私聊通道（逗号分隔）。默认空 —— 内核不认识任何具体部署的通道 id，
#: 由使用方通过环境变量指定，例如 ``dm:hermes:a:shepherd:b``。
FLUTE_PINNED = os.environ.get("FLUTE_PINNED_CHANNELS", "").strip()

#: 默认页签：一个直连智能体。
#: 真实环境可由 ``SHEPHERD_WEB_TABS``（JSON）覆盖，便于以后从注册表动态生成。
DEFAULT_TABS = [
    {"id": "shepherd", "kind": "agent", "title": "牧羊人", "panel": "panel/default.html"},
]

_TABS_OVERRIDE = os.environ.get("SHEPHERD_WEB_TABS", "").strip()


def _env_tabs() -> list[dict] | None:
    if not _TABS_OVERRIDE:
        return None
    try:
        data = json.loads(_TABS_OVERRIDE)
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, list) else None


async def _flute_json(path: str, token: str, timeout: float = 3.0) -> tuple[int, Any]:
    """读牧笛（只读），返回 ``(status, payload)``。

    走 ``im.flute_call``：带**登录用户自己的** device_key（``token`` 空串＝无登录者，
    仅本机回环场景），绝不回落到进程级 ``FLUTE_TOKEN``。状态与 error 文本由调用方
    统一映射；凭据不进日志、不进错误文本。
    """
    return await im.flute_call("GET", path, token=token, timeout=timeout)


def _flute_failure_text(status: int, payload: Any, token: str) -> str:
    """上游失败的一句话说明：401 无凭据 ⇒ 仅回环；有凭据 ⇒ 未绑定；其余用上游原文。"""
    if status in (401, 403):
        return FLUTE_NO_CREDENTIAL_ERROR if not token else im.UNBOUND_ERROR
    detail = ""
    if isinstance(payload, dict):
        detail = str(payload.get("error") or payload.get("message") or "").strip()
    elif payload:
        detail = str(payload).strip()
    return detail or f"牧笛返回 {status}"


def _flute_read_error(status: int, payload: Any, token: str) -> web.Response:
    """读路径失败 ⇒ 可判读响应（不把未绑定/仅回环伪装成 502）。"""
    if status in (401, 403) and not token:
        return web.json_response(
            {
                "ok": False,
                "error": FLUTE_NO_CREDENTIAL_ERROR,
                "upstream_status": status,
                "loopback_only": True,
            },
            status=401,
        )
    return im._upstream_error(status, payload)


_NAMES: dict[str, str] = {}
_NAMES_AT = 0.0


async def _display_map(token: str) -> dict[str, str]:
    """agent_id → 显示名；缓存 5 分钟（页签与消息都要用）。"""
    global _NAMES_AT
    now = time.time()
    if _NAMES and now - _NAMES_AT < 300:
        return _NAMES
    status, agents = await _flute_json("/api/v1/agents", token)
    if status != 200 or not isinstance(agents, list):
        return _NAMES
    for a in agents:
        aid = str(a.get("agent_id") or "")
        if aid:
            _NAMES[aid] = str(a.get("display_name") or aid)
    _NAMES_AT = now
    return _NAMES


def _dm_agents(cid: str) -> list[str]:
    """``dm:hermes:a:shepherd:b`` → ``["hermes:a", "shepherd:b"]``。

    v5.0 身份换成 16 位 uid（**不含** ``:``）后，同一形态写成 ``dm:<uid>:<uid>``
    ⇒ 三段。两种形状都认（段数不同即形状不同，不是猜结构）。
    """
    if not cid.startswith("dm:"):
        return []
    toks = cid[3:].split(":")
    if len(toks) == 2:
        return [t for t in toks if t]
    return [f"{toks[i]}:{toks[i + 1]}" for i in range(0, len(toks) - 1, 2)]


def _channel_title(ch: dict, names: dict[str, str]) -> str:
    name = str(ch.get("name") or "").strip()
    if name and not name.startswith("dm:"):
        return name
    cid = str(ch.get("id") or "")
    agents = _dm_agents(cid)
    if agents:
        labels = [names.get(a) or a.split(":", 1)[-1] for a in agents[:2]]
        return " ↔ ".join(labels)
    return cid or "牧笛通道"


async def _flute_tabs(token: str) -> list[dict]:
    """从牧笛真实通道生成页签；不可达时给一条明确的「未连接」。"""
    status, channels = await _flute_json("/api/v1/channels", token)
    if status != 200:
        return [
            {
                "id": "flute:offline",
                "kind": "flute",
                "title": "牧笛未连接",
                "channel": None,
                "error": _flute_failure_text(status, channels, token),
                "panel": "panel/default.html",
            }
        ]

    names = await _display_map(token)
    if not isinstance(channels, list):
        channels = []

    # 置顶私聊（默认就是人类通道）优先，其后是牧笛登记的公共频道
    pinned: list[dict] = []
    seen: set[str] = set()
    for cid in [c.strip() for c in FLUTE_PINNED.split(",") if c.strip()]:
        pinned.append({"id": cid, "name": ""})
        seen.add(cid)
    for ch in channels:
        cid = str(ch.get("id") or "")
        if cid and cid not in seen:
            pinned.append(ch)
            seen.add(cid)

    tabs = []
    used_titles: set[str] = set()
    for ch in pinned[:FLUTE_TAB_LIMIT]:
        cid = str(ch.get("id") or "")
        if not cid:
            continue
        title = _channel_title(ch, names)
        if title in used_titles:   # 同一对话的旧别名通道不再重复出页签
            continue
        used_titles.add(title)
        tabs.append(
            {
                "id": f"flute:{cid}",
                "kind": "flute",
                "title": title,
                "channel": cid,
                "panel": "panel/default.html",
            }
        )
    return tabs


async def _im_tabs(user: Any) -> list[dict]:
    """左栏 = 活着的智能体（企业 IM 的联系人语义，设计 §3）。

    - 有凭据 + 牧笛可达 ⇒ 每个活 agent 一条页签，带 ``online`` 与最后一条消息
    - 没有凭据 ⇒ 一条明确的「未绑定牧笛身份」（不许假成功、不许空列表装死）
    - 牧笛不可达 ⇒ 一条「牧笛未连接」
    """
    token = im.credential_for(user) if user is not None else ""
    if not token:
        return [
            {
                "id": "im:unbound",
                "kind": "im",
                "title": "未绑定牧笛身份",
                "uid": "",
                "online": False,
                "error": im.UNBOUND_ERROR,
                "panel": "panel/default.html",
            }
        ]

    status, contacts, _by_peer = await im.fetch_contacts(token)
    if contacts is None:
        return [
            {
                "id": "im:offline",
                "kind": "im",
                "title": "牧笛未连接",
                "uid": "",
                "online": False,
                "error": f"牧笛返回 {status}",
                "panel": "panel/default.html",
            }
        ]

    return [
        {
            "id": f"im:{c['uid']}",
            "kind": "im",
            "title": c["display_name"],
            "uid": c["uid"],
            "handle": c["handle"],
            "online": bool(c.get("online")),
            "conversation_id": c.get("conversation_id", ""),
            "last_seq": c.get("last_seq", 0),
            "last": c.get("last_text", ""),
            "last_at": c.get("last_at", ""),
            "panel": "panel/default.html",
        }
        for c in contacts
    ]


def create_app(
    adapter: WebAdapter,
    gateway: Any = None,
    *,
    tabs: list[dict] | None = None,
    store: AuthStore | None = None,
    auth: bool | None = None,
    vertical: Any = None,
    ui_dir: str | None = None,
) -> web.Application:
    """组装 aiohttp 应用。

    ``gateway`` 为 ``None`` 时只提供静态页与 SSE（用于前端联调）。
    ``WEB_AUTH=none`` 时不建账户库（仅供本机开发；公网必须用 password）。
    """
    app = web.Application(middlewares=[_headers_mw, _auth_mw])
    app["adapter"] = adapter
    app["gateway"] = gateway
    app["tabs_override"] = tabs if tabs is not None else _env_tabs()
    app["auth_enabled"] = _auth_mode() if auth is None else auth
    app["store"] = store
    app["vertical"] = vertical
    # 「脸」可以是包内自带，也可以是外部仓（shepherd-web）
    _ui_path, _ui_meta = _load_shell(ui_dir)
    app["ui_dir"] = _ui_path
    app["ui_meta"] = _ui_meta
    if app["auth_enabled"] and app["store"] is None:
        from shepherd.paths import get_data_dir

        db_path = WEB_DB or os.path.join(get_data_dir(), "web.db")
        app["store"] = AuthStore(db_path)

    app.router.add_get("/", _index)
    app.router.add_get("/login", _login_page)
    app.router.add_post("/api/login", _login_post)
    app.router.add_post("/api/setup", _setup_post)
    app.router.add_post("/api/logout", _logout)
    app.router.add_get("/api/me", _me)
    app.router.add_get("/healthz", _healthz)
    app.router.add_get("/api/tabs", _api_tabs)
    app.router.add_get("/api/history", _history)

    from .convapi import register as register_convapi

    register_convapi(app)

    # 可嵌入对话窗（设计 docs/design/embed-chat.md）：租户令牌鉴权，与 cookie 会话互不相干
    from . import embed as embed_module

    embed_module.register(app)

    # B2：网页 = 牧笛的人类客户端（联系人 / 1:1 会话 / 按用户凭据收发）
    from . import im as im_module

    im_module.register(app)
    app.router.add_get("/api/flute/channels", _flute_channels)
    app.router.add_get("/api/flute/messages", _flute_messages)
    app.router.add_post("/api/flute/send", _flute_send)
    app.router.add_get("/events", _events)
    app.router.add_post("/say", _say)
    app.router.add_get("/panel/default.html", _panel_default)
    app.router.add_get("/api/vertical", _api_vertical)
    app.router.add_get("/api/ui", _api_ui)
    app.router.add_get("/vertical/{name}/{path:.*}", _vertical_file)
    app.router.add_static("/ui", app["ui_dir"], show_index=False)
    return app


async def _index(request: web.Request) -> web.StreamResponse:
    """壳页面。垂类声明了主题 ⇒ 在 </head> 前插一行 <link>。

    只做这一处注入：换脸仍然只换一个 CSS 文件，壳本身不动。
    """
    vert = request.app.get("vertical")
    html = (request.app["ui_dir"] / "index.html").read_text(encoding="utf-8")
    theme = getattr(vert, "theme", "") if vert else ""
    if theme:
        href = f"vertical/{vert.name}/{theme}"
        html = html.replace(
            "</head>", f'  <link rel="stylesheet" href="{href}">\n</head>', 1
        )
    return web.Response(text=html, content_type="text/html")


# ── 认证 ────────────────────────────────────────────────


def _auth_mode() -> bool:
    """auto：有公网 origin 就要登录；没声明 origin 视为内网，免登录。"""
    if WEB_AUTH == "none":
        return False
    if WEB_AUTH == "password":
        return True
    return bool(WEB_PUBLIC_ORIGIN)


def _client_ip(request: web.Request) -> str:
    """只信任反代给的 X-Forwarded-For 第一段（应用只绑 127.0.0.1）。"""
    fwd = request.headers.get("X-Forwarded-For", "")
    if fwd:
        return fwd.split(",")[0].strip()
    return request.remote or ""


def _is_secure(request: web.Request) -> bool:
    proto = request.headers.get("X-Forwarded-Proto", "").strip().lower()
    return proto == "https" or request.scheme == "https"


def _wants_json(request: web.Request) -> bool:
    path = request.path
    return path.startswith("/api/") or path in ("/say", "/events")


def _set_session_cookies(resp: web.StreamResponse, token: str, csrf: str, secure: bool) -> None:
    resp.set_cookie(
        COOKIE_SESSION, token,
        max_age=COOKIE_MAX_AGE, httponly=True, secure=secure, samesite="Lax", path="/",
    )
    # CSRF 令牌必须能被 JS 读到（双提交），所以不是 HttpOnly
    resp.set_cookie(
        COOKIE_CSRF, csrf,
        max_age=COOKIE_MAX_AGE, httponly=False, secure=secure, samesite="Lax", path="/",
    )


def _refresh_cookies(request: web.Request, resp: web.StreamResponse) -> None:
    """打开页面时把两份 cookie 的寿命往后推 —— 人在用，浏览器里就不会过期。

    服务端另有一道 12 小时**空闲**闸门（``SESSION_TTL``，每次请求滑动）：
    cookie 活 30 天只是「别让浏览器先扔掉」，真正判过期的是会话表。
    """
    token = request.cookies.get(COOKIE_SESSION, "")
    if not token:
        return
    csrf = request.cookies.get(COOKIE_CSRF, "") or secrets.token_urlsafe(16)
    _set_session_cookies(resp, token, csrf, _is_secure(request))


def _clear_cookies(resp: web.StreamResponse) -> None:
    for name in (COOKIE_SESSION, COOKIE_CSRF):
        resp.del_cookie(name, path="/")


def _csrf_ok(request: web.Request) -> bool:
    """Origin 精确匹配 + 双提交令牌。"""
    origin = request.headers.get("Origin", "").rstrip("/")
    if WEB_PUBLIC_ORIGINS and origin not in WEB_PUBLIC_ORIGINS:
        return False
    cookie = request.cookies.get(COOKIE_CSRF, "")
    header = request.headers.get("X-CSRF-Token", "")
    if not cookie or not header:
        return False
    import secrets as _secrets

    return _secrets.compare_digest(cookie, header)


@web.middleware
async def _headers_mw(request: web.Request, handler):
    """安全响应头：CSP 兜住 XSS，frame-ancestors 挡住被嵌套。"""
    try:
        resp = await handler(request)
    except web.HTTPException as exc:   # 重定向/错误也带上头
        resp = exc
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("Referrer-Policy", "no-referrer")
    if request.path == "/embed" or request.path.startswith("/embed/"):
        # 嵌入窗的 frame-ancestors 由 embed 模块**按租户**决定（CSP）；这里既不能盖
        # 成 'none'，也不能补一条 X-Frame-Options: DENY —— 否则「白名单配好了还是被
        # 浏览器挡掉」会被误读成代码没生效。其余头（nosniff / referrer）照旧。
        return resp
    if request.path.startswith("/panel/") or request.path.startswith("/vertical/"):
        # 面板要被壳的 iframe 装载 —— 只允许同源嵌套
        resp.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
        resp.headers.setdefault(
            "Content-Security-Policy",
            # 面板/垂类页面允许内联样式：它们是一等一的同源文件，
            # canvas 游戏的布局几乎都写在 <style> 里。脚本仍只放行 'self'，
            # 所以垂类要把逻辑放进 .js 文件，不能写内联 <script>。
            "default-src 'self'; img-src 'self' data:; "
            "style-src 'self' 'unsafe-inline'; script-src 'self'; "
            "connect-src 'self'; frame-ancestors 'self'; "
            "base-uri 'none'; form-action 'self'",
        )
        return resp
    resp.headers.setdefault("X-Frame-Options", "DENY")
    resp.headers.setdefault(
        "Content-Security-Policy",
        "default-src 'self'; img-src 'self' data:; style-src 'self'; "
        "script-src 'self'; connect-src 'self'; frame-src 'self'; "
        "frame-ancestors 'none'; base-uri 'none'; form-action 'self'",
    )
    return resp


@web.middleware
async def _auth_mw(request: web.Request, handler):
    if not request.app.get("auth_enabled"):
        return await handler(request)
    if request.path in PUBLIC_PATHS:
        return await handler(request)
    # /embed 自带租户令牌鉴权（Authorization: Bearer <JWT>，不读 cookie 会话）——
    # 两套边界（设计 §4「别混」）：嵌入不许借用网页登录态，也不许反过来。
    if request.path == "/embed" or request.path.startswith("/embed/"):
        return await handler(request)
    # /api/v1/* 自带 Bearer 鉴权（给牧笛等客户端），不走 cookie 会话
    if request.path.startswith("/api/v1/"):
        return await handler(request)

    store: AuthStore | None = request.app.get("store")
    user = store.get_session(request.cookies.get(COOKIE_SESSION, "")) if store else None

    if user is None:
        if _wants_json(request):
            return web.json_response({"ok": False, "error": "未登录"}, status=401)
        raise web.HTTPFound(
            f"{WEB_BASE_PATH}/login?next={WEB_BASE_PATH}{request.path_qs}"
        )

    request["user"] = user

    if request.method in ("POST", "PUT", "PATCH", "DELETE") and not _csrf_ok(request):
        return web.json_response({"ok": False, "error": "CSRF 校验失败"}, status=403)

    resp = await handler(request)
    # 只推页面（HTML），静态资源不带 Set-Cookie —— 否则每个 js 都刷一次头
    if request.method == "GET" and not request.path.startswith(("/api/", "/ui/")):
        _refresh_cookies(request, resp)
    return resp


async def _login_page(request: web.Request) -> web.StreamResponse:
    return web.FileResponse(request.app["ui_dir"] / "login.html")


async def _link_identity(store: AuthStore, user: Any) -> str:
    """登录时补齐内核 uid（幂等）· Attach the account to its kernel uid.

    用户名只做登录路由；身份由内核铸币（``docs/design/unified-uid.md`` §六）。
    **任何失败都不挡登录**：:func:`ensure_uid` 内部已吞掉异常并返回空串，
    这里再包一层是防止「写 uid」以外的意外（例如账户行读失败）。
    """
    if user is None:
        return ""
    try:
        uid = await ensure_uid(store, getattr(user, "username", "") or "")
    except Exception:  # noqa: BLE001 - 身份解析失败不许把登录挡在门外
        return ""
    if uid:
        user.uid = uid
    return uid


async def _login_post(request: web.Request) -> web.Response:
    store: AuthStore = request.app["store"]
    ip = _client_ip(request)

    if store.recent_fails(ip) >= FAIL_LIMIT:
        return web.json_response(
            {"ok": False, "error": "尝试次数过多，请 15 分钟后再试"},
            status=429,
        )

    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        return web.json_response({"ok": False, "error": "请求格式错误"}, status=400)

    username = str(body.get("username", "")).strip()
    password = str(body.get("password", ""))
    if not username or not password:
        return web.json_response({"ok": False, "error": "用户名和口令都要填"}, status=400)

    user = store.verify(username, password)
    if user is None:
        store.record_fail(ip, username)
        return web.json_response({"ok": False, "error": "用户名或口令不对"}, status=401)

    store.clear_fails(ip)
    # 身份：把网页账号接到内核 uid（失败不挡登录；uid 随 user.as_dict() 回给壳）
    await _link_identity(store, user)
    token = store.new_session(
        user.id, ip, request.headers.get("User-Agent", "")
    )
    import secrets as _secrets

    csrf = _secrets.token_urlsafe(24)
    resp = web.json_response({"ok": True, "user": user.as_dict()})
    _set_session_cookies(resp, token, csrf, _is_secure(request))
    resp.headers["Cache-Control"] = "no-store"
    return resp


async def _setup_post(request: web.Request) -> web.Response:
    """首次设置口令：用户名 + 一次性初始口令 + 新口令。"""
    import secrets as _secrets

    store: AuthStore = request.app["store"]
    ip = _client_ip(request)

    if store.recent_fails(ip) >= FAIL_LIMIT:
        return web.json_response(
            {"ok": False, "error": "尝试次数过多，请 15 分钟后再试"}, status=429
        )

    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        return web.json_response({"ok": False, "error": "请求格式错误"}, status=400)

    username = str(body.get("username", "")).strip()
    code = str(body.get("setup_code", "")).strip()
    new_password = str(body.get("new_password", ""))

    if not username or not code or len(new_password) < 8:
        return web.json_response(
            {"ok": False, "error": "用户名、初始口令必填，新口令至少 8 位"}, status=400
        )

    if not store.complete_setup(username, code, new_password):
        store.record_fail(ip, username)
        return web.json_response(
            {"ok": False, "error": "初始口令不对，或这个账户已经设置过了"}, status=401
        )

    store.clear_fails(ip)
    row = store.get_user(username)
    if row is None:
        return web.json_response({"ok": False, "error": "账户不可用"}, status=403)

    user = User(
        id=int(row["id"]),
        username=username,
        flute_agent=row["flute_agent"] or "",
        identity_id=row["identity_id"] or "",
        uid=row["uid"] or "",
    )
    # 首次使用就是「第一次拿到账户」的时刻：补齐内核 uid（失败不挡登录）
    await _link_identity(store, user)

    token = store.new_session(int(row["id"]), ip, request.headers.get("User-Agent", ""))
    csrf = _secrets.token_urlsafe(24)
    resp = web.json_response(
        {"ok": True, "user": user.as_dict()},
        dumps=lambda o: json.dumps(o, ensure_ascii=False),
    )
    _set_session_cookies(resp, token, csrf, _is_secure(request))
    resp.headers["Cache-Control"] = "no-store"
    return resp


async def _logout(request: web.Request) -> web.Response:
    store: AuthStore | None = request.app.get("store")
    token = request.cookies.get(COOKIE_SESSION, "")
    if store and token:
        store.delete_session(token)
    resp = web.json_response({"ok": True})
    _clear_cookies(resp)
    return resp


async def _me(request: web.Request) -> web.Response:
    from shepherd.paths import get_data_dir

    user = request.get("user")
    data = user.as_dict() if user is not None else None
    if user is not None and data is not None:
        secrets_dir = WEB_SECRETS_DIR or os.path.join(get_data_dir(), "web-secrets")
        # 「绑定」= 有 uid + 有一枚只属于这个账号的牧笛凭据（device_key）。
        data["flute_bound"] = bool(user.uid) and bool(
            load_flute_credential(secrets_dir, user.username)
        )
    return web.json_response(
        {"ok": True, "auth": bool(request.app.get("auth_enabled")), "user": data},
        dumps=lambda o: json.dumps(o, ensure_ascii=False),
    )


async def _api_vertical(request: web.Request) -> web.Response:
    """垂类元信息：壳据此决定要不要显示右栏、要不要换主题。"""
    vert = request.app.get("vertical")
    if vert is None:
        return web.json_response({"ok": True, "vertical": None})
    return web.json_response({"ok": True, "vertical": vert.public()})


_ALLOWED_SUFFIX = {".html", ".css", ".js", ".svg", ".png", ".jpg", ".jpeg", ".webp", ".woff2", ".json"}
_MAX_FILE = 2 * 1024 * 1024


async def _vertical_file(request: web.Request) -> web.StreamResponse:
    """垂类自己的静态文件：/vertical/<name>/<path>。

    只允许声明的那个垂类、只允许白名单后缀、只允许 root 内路径。
    """
    vert = request.app.get("vertical")
    if vert is None or request.match_info.get("name") != vert.name:
        raise web.HTTPNotFound()

    rel = request.match_info.get("path", "")
    target = vert.resolve(rel)
    if target is None or not target.is_file():
        raise web.HTTPNotFound()
    if target.suffix.lower() not in _ALLOWED_SUFFIX:
        raise web.HTTPNotFound()
    if target.stat().st_size > _MAX_FILE:
        raise web.HTTPForbidden()
    # 垂类页面要能嵌进壳：同源 iframe
    return web.FileResponse(
        target, headers={"X-Frame-Options": "SAMEORIGIN", "Cache-Control": "no-cache"}
    )


async def _panel_default(request: web.Request) -> web.StreamResponse:
    return web.FileResponse(request.app["ui_dir"] / "panel_default.html")


async def _api_ui(request: web.Request) -> web.Response:
    """这份「脸」从哪来：external 还是 bundled，为什么。"""
    return web.json_response({"ok": True, **request.app["ui_meta"]})


async def _healthz(request: web.Request) -> web.Response:
    adapter: WebAdapter = request.app["adapter"]
    return web.json_response(
        {
            "ok": True,
            "platform": adapter.platform_name(),
            "gateway": request.app["gateway"] is not None,
        }
    )


def _latest_web_session_id(user: str) -> str:
    """读内核 runtime.db，找这个用户最近的会话（只读，失败就返回空）。

    注意：sessions.platform 只记入站平台（历史行恒为 feishu），别拿它区分具体通道
    —— 这里按用户 + 更新时间取，真正的「哪次是网页」由 web_session_map 记录。
    """
    from shepherd.paths import get_runtime_db_path

    path = get_runtime_db_path()
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=2)
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT id FROM sessions WHERE user_id=? "
            "ORDER BY updated_at DESC LIMIT 1",
            (user,),
        ).fetchone()
        conn.close()
        return row["id"] if row else ""
    except sqlite3.Error:
        return ""


def _identity_keys(user: Any) -> list[str]:
    """这个人在内核里的身份键，强 → 弱：``uid`` → ``identity_id`` → ``username``。

    写路径只写第一个（uid）；后面的旧键**只用于读**历史会话（双读期）。用户名
    是 ``local`` 登录路由，不是身份 —— 排最后，仅作「还没解析出 uid 的老账户」
    的兜底（``docs/design/unified-uid.md`` §八）。
    """
    if user is None:
        return []
    keys: list[str] = []
    for field in ("uid", "identity_id", "username"):
        value = str(getattr(user, field, "") or "")
        if value and value not in keys:
            keys.append(value)
    return keys


def _canonical_user(user: Any) -> str:
    """这个人在内核里的身份：uid 优先，为空才回落旧键（双读）。"""
    keys = _identity_keys(user)
    return keys[0] if keys else ""


INJECTED_PREFIXES = ("【系统上下文", "【框架注入", "[框架注入", "[系统上下文")


def _is_injected(text: str) -> bool:
    """网关自己注入的上下文块不是「人说的话」，别在聊天记录里当气泡显示。"""
    return text.lstrip().startswith(INJECTED_PREFIXES)


async def _agent_history(
    gateway: Any,
    user: str,
    chat_id: str,
    limit: int = 80,
    store: Any = None,
    legacy_users: tuple[str, ...] = (),
) -> list[dict]:
    """取这个会话的历史消息（user/assistant，按时间正序）。

    双读期：``user`` 是内核 uid，历史会话却可能还挂在旧键（飞书 ``open_id`` /
    用户名）下 —— 按 uid 查不到时**逐级回落旧键**（读旧、写新，设计 §八）。
    """
    if gateway is None:
        return []
    tab = chat_id[4:] if chat_id.startswith("web:") else chat_id
    read_keys = [k for k in (user, *legacy_users) if k]
    # 绑定过的身份 → 会话由内核的 session_bindings 说了算（跨通道唯一真源）
    sid = ""
    try:
        for key in read_keys:
            sid = gateway.session_manager.bound_session(key) or ""
            if sid:
                break
    except Exception:  # noqa: BLE001
        sid = ""
    if not sid and store:
        for key in read_keys:
            sid = store.get_session_map(key, tab) or ""
            if sid:
                break
    if not sid:
        try:
            for key in read_keys:
                sid = gateway.session_manager.current_session_id(key, chat_id) or ""
                if sid:
                    break
        except Exception:  # noqa: BLE001 - 冷缓存/接口变化都不该让页面白屏
            sid = ""
    latest = ""
    for key in read_keys:
        latest = _latest_web_session_id(key)
        if latest:
            break
    candidates = [x for x in (sid, latest) if x]
    seen: list[str] = []
    for cand in candidates:
        if cand in seen:
            continue
        seen.append(cand)
        try:
            # 走 SessionManager：它的 db_path 才是 runtime.db（消息表在这里）
            msgs = gateway.session_manager.load_messages(cand, limit) or []
        except Exception:  # noqa: BLE001
            msgs = []
        if msgs:
            return [
                m for m in msgs
                if m.get("role") in ("user", "assistant")
                and not _is_injected(str(m.get("content") or ""))
            ]
    return []


async def _last_flute_message(channel: str, token: str) -> dict | None:
    status, rows = await _flute_json(f"/api/v1/channels/{channel}/messages?limit=1", token)
    if status != 200:
        return None
    if isinstance(rows, list) and rows:
        r = rows[-1]
        return {"text": str(r.get("content") or ""), "at": str(r.get("created_at") or "")}
    return None


async def _history(request: web.Request) -> web.Response:
    gateway = request.app["gateway"]
    user = request.get("user")
    tab = request.query.get("tab", "").strip() or "shepherd"
    limit = min(int(request.query.get("limit", "80")), 300)
    keys = _identity_keys(user)
    msgs = await _agent_history(
        gateway,
        keys[0] if keys else "",
        f"web:{tab}",
        limit,
        request.app.get("store"),
        legacy_users=tuple(keys[1:]),
    )
    return web.json_response(
        {"ok": True, "tab": tab, "messages": msgs},
        dumps=lambda o: json.dumps(o, ensure_ascii=False),
    )


async def _api_tabs(request: web.Request) -> web.Response:
    override = request.app["tabs_override"]
    user = request.get("user")
    if override is not None:
        tabs = copy.deepcopy(override)
    elif not request.app.get("auth_enabled"):
        # 免登录形态（本机开发 / echo 模式）保留旧的直连页签：没有登录者，
        # 就没有「以谁的身份上牧笛」可言 —— 只带空凭据（仅本机回环可用）。
        tabs = copy.deepcopy(DEFAULT_TABS) + await _flute_tabs("")
    else:
        # 登录态：网页是牧笛的人类客户端，左栏是联系人（活着的智能体）
        tabs = await _im_tabs(user)

    vert = request.app.get("vertical")
    if vert is not None and vert.panel:
        for t in tabs:
            if t.get("kind") == "agent":
                t["panel"] = f"vertical/{vert.name}/{vert.panel}"
                t["vertical"] = vert.display_name
    # 列表里显示「最后一条消息」——像飞书那样
    gateway = request.app["gateway"]
    user = request.get("user")
    keys = _identity_keys(user)
    flute_token = im.credential_for(user) if user is not None else ""
    for t in tabs:
        if t.get("kind") == "agent":
            msgs = await _agent_history(
                gateway,
                keys[0] if keys else "",
                f"web:{t['id']}",
                2,
                request.app.get("store"),
                legacy_users=tuple(keys[1:]),
            )
            if msgs:
                t["last"] = str(msgs[-1].get("content") or "")[:100]
                t["last_role"] = msgs[-1].get("role")
        elif t.get("kind") == "flute" and t.get("channel"):
            last = await _last_flute_message(str(t["channel"]), flute_token)
            if last:
                t["last"] = last["text"][:100]
                t["last_at"] = last["at"]

    return web.json_response(
        tabs, dumps=lambda o: json.dumps(o, ensure_ascii=False)
    )


def _flute_read_token(request: web.Request) -> tuple[str, web.Response | None]:
    """只读牧笛调用的凭据：登录态按登录用户取；免登录形态只给空凭据（仅回环）。

    未登录 ⇒ 401、未绑定 ⇒ 503（``im._need_user`` 的明确说明），不伪装成 502；
    任何情况下都不读进程级 ``FLUTE_TOKEN``（那会把读操作署成管理员）。
    """
    if request.app.get("auth_enabled"):
        _user, token, error = im._need_user(request)
        if error is not None:
            return "", error
        return token, None
    return "", None


async def _flute_channels(request: web.Request) -> web.Response:
    token, error = _flute_read_token(request)
    if error is not None:
        return error
    status, channels = await _flute_json("/api/v1/channels", token)
    if status != 200:
        return _flute_read_error(status, channels, token)
    return web.json_response(
        {"ok": True, "channels": channels}, dumps=lambda o: json.dumps(o, ensure_ascii=False)
    )


async def _flute_messages(request: web.Request) -> web.Response:
    token, error = _flute_read_token(request)
    if error is not None:
        return error
    channel = request.query.get("channel", "").strip()
    if not channel:
        return web.json_response({"ok": False, "error": "缺 channel"}, status=400)
    limit = request.query.get("limit", "50")
    since = request.query.get("since", "").strip()
    qs = f"?limit={limit}" + (f"&since={since}" if since else "")
    status, rows = await _flute_json(f"/api/v1/channels/{channel}/messages{qs}", token)
    if status != 200:
        return _flute_read_error(status, rows, token)
    names = await _display_map(token)
    messages = [
        {
            "id": r.get("id"),
            "sender": r.get("sender"),
            "sender_name": names.get(str(r.get("sender") or ""), str(r.get("sender") or "")),
            "to": r.get("to_name") or "",
            "text": r.get("content") or "",
            "msg_type": r.get("msg_type") or "text",
            "created_at": r.get("created_at") or "",
            "story_id": r.get("story_id") or "",
        }
        for r in (rows if isinstance(rows, list) else [])
    ]
    return web.json_response(
        {"ok": True, "channel": channel, "messages": messages},
        dumps=lambda o: json.dumps(o, ensure_ascii=False),
    )


async def _flute_send(request: web.Request) -> web.Response:
    """以登录用户的牧笛身份发一条（旧的频道语义）。

    B2 起凭据**只按用户取**：``web-secrets/<username>.json`` 里的 device_key。
    没有就是 503 —— 绝不回落到进程级 ``FLUTE_TOKEN``（那会把消息署成管理员）。
    """
    from shepherd.paths import get_data_dir

    user = request.get("user")
    secrets_dir = WEB_SECRETS_DIR or os.path.join(get_data_dir(), "web-secrets")
    token = load_flute_credential(secrets_dir, user.username) if user is not None else ""
    agent_id = getattr(user, "flute_agent", "") or ""
    if not token or not agent_id:
        return web.json_response(
            {
                "ok": False,
                "error": "该账号未绑定牧笛身份（缺 device_key / 牧笛 uid）",
            },
            status=503,
        )
    try:
        body = await request.json()
    except json.JSONDecodeError:
        return web.json_response({"ok": False, "error": "JSON 无效"}, status=400)

    channel = str(body.get("channel") or "").strip()
    text = str(body.get("text") or "").strip()
    if not channel or not text:
        return web.json_response({"ok": False, "error": "channel/text 均必填"}, status=400)
    if len(text) > 20000:
        return web.json_response({"ok": False, "error": "消息过长"}, status=413)

    payload = {"channel_id": channel, "content": text, "msg_type": "chat"}
    try:
        async with ClientSession(timeout=ClientTimeout(total=5)) as session:
            async with session.post(
                _identity.flute_api_url(f"/api/v1/channels/{channel}/messages"),
                json=payload,
                headers={"Authorization": f"Bearer {token}"},
            ) as resp:
                data = await resp.json()
                status = resp.status
    except Exception as exc:  # noqa: BLE001
        return web.json_response(
            {"ok": False, "error": f"牧笛不可达：{type(exc).__name__}: {exc}"}, status=502
        )
    return web.json_response({"ok": status < 400, "status": status, "result": data}, status=status)


async def _events(request: web.Request) -> web.StreamResponse:
    """SSE 下行：先补历史帧，再持续推。"""
    adapter: WebAdapter = request.app["adapter"]
    bus: WebBus = adapter.bus
    session = request.query.get("session") or "default"

    resp = web.StreamResponse(
        headers={
            "Content-Type": "text/event-stream",
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
            "Connection": "keep-alive",
        }
    )
    await resp.prepare(request)

    q, history = bus.subscribe(session, asyncio.get_running_loop())
    try:
        await resp.write(b": connected\n\n")
        for frame in history:
            await _write_frame(resp, frame)

        while True:
            try:
                frame = await asyncio.wait_for(q.get(), timeout=15)
            except asyncio.TimeoutError:
                await resp.write(b": ping\n\n")   # 心跳，防代理掐空闲连接
                continue
            await _write_frame(resp, frame)
    except (ConnectionResetError, asyncio.CancelledError):
        pass
    finally:
        bus.unsubscribe(session, q)
    return resp


async def _write_frame(resp: web.StreamResponse, frame: dict) -> None:
    payload = json.dumps(frame, ensure_ascii=False)
    await resp.write(f"data: {payload}\n\n".encode())


def _say_payload(user: Any, text: str, session: str, tab: str) -> dict:
    """上行入站的 raw（身份 = uid，旧键只作双读别名随行）。

    写路径**只写 uid**（``user_id``）：同一自然人不论从网页还是飞书进来，落在
    同一段会话、同一份记忆。旧键（飞书 ``open_id`` / 用户名）放进
    ``identity_aliases``，网关 ``SessionManager.get_or_create`` 只在**读**历史
    会话时用它们（设计 §八「双读期」）。
    """
    keys = _identity_keys(user)
    return {
        "content": text,
        "session": session,
        "tab": tab,
        "user_id": keys[0] if keys else "local",
        "identity_aliases": keys[1:],
    }


async def _say(request: web.Request) -> web.Response:
    """上行：立即回执，后台跑一轮。"""
    gateway = request.app["gateway"]
    if gateway is None:
        return web.json_response(
            {"ok": False, "error": "gateway 未接线（当前只提供静态页与 SSE）"},
            status=503,
        )

    try:
        body = await request.json()
    except json.JSONDecodeError:
        return web.json_response({"ok": False, "error": "JSON 无效"}, status=400)

    text = str(body.get("text", "")).strip()
    if not text:
        return web.json_response({"ok": False, "error": "text 不能为空"}, status=400)

    session = str(body.get("session") or body.get("tab") or "default")
    user = request.get("user")
    raw = _say_payload(
        user, text, session, str(body.get("tab") or session)
    )
    asyncio.create_task(
        _run_turn(request.app["adapter"], gateway, raw, session, request.app.get("store"))
    )
    return web.json_response({"ok": True, "session": session}, status=202)


def _run_turn_sync(gateway: Any, raw: dict) -> None:
    """在工作线程里跑一整轮（自带事件循环）。"""
    asyncio.run(gateway.process(raw))


async def _run_turn(
    adapter: WebAdapter, gateway: Any, raw: dict, session: str, store: Any = None
) -> None:
    """跑一轮，并把失败如实变成一帧（不静默）。

    🔴 必须放线程里：agent 的工具（terminal / 子进程）是**同步阻塞**的，
    直接在事件循环里跑会把 SSE、静态页、健康检查一起堵死 —— 连 agent 自己
    ``curl`` 本机都会卡住。

    ⚠️ **已知限制：本通道天然并发**（`create_task` + `run_in_executor`，同一进程里
    多个 run 交错）。因此投递/归因**只能读本次 run 自己的结局**（
    `RunOutcome` 返回值或 `core.loop.current_outcome()` 这个 ContextVar），绝不能回头
    读模块级 `last_exit_reason()` —— 那是「单 worker 串行」时代的通道，被后完成的那次
    run 覆盖后，慢任务的 ⏸ 信封会盖到快任务的回复上。护栏用例：
    ``tests/test_gateway_abnormal_exit.py::test_concurrent_runs_do_not_cross_exit_reason``。
    设计：docs/design/core-loop.md §十一 ⑤。
    """
    try:
        await asyncio.get_running_loop().run_in_executor(None, _run_turn_sync, gateway, raw)
    except Exception as exc:  # noqa: BLE001 - 任何失败都要让页面看得见
        adapter.bus.publish(
            session, {"type": "error", "text": f"{type(exc).__name__}: {exc}"}
        )
        # 记下「这个页签 ↔ 内核哪个会话」，历史才找得回来
        user = str(raw.get("user_id") or "")
        if store is not None and user:
            sid = _latest_web_session_id(user)
            store.save_session_map(user, str(raw.get("tab") or session), sid)
    finally:
        adapter.bus.publish(session, {"type": "done"})


def main() -> None:
    """直接 ``python -m shepherd.plugins.platforms.web.server`` 时的最小启动。"""
    from .runner import run

    run()
