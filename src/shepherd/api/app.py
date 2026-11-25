"""对外 API · 应用层（传输无关：``(method, target, headers) → Response``）。

契约：``docs/contracts/api-v1.yaml``。本层只做三件事（设计 §3.2）：

1. **认证** —— 只读 ``Authorization``，其余一切（query / body / 普通 Header）不参与。
2. **参数校验** —— 只认白名单参数；``offset`` / 客户端自带 ``project_ids`` / ``uid`` 一律拒。
3. **调用读模型** —— SQL 全在 :mod:`shepherd.api.reads`；本层没有一条 SQL。
4. **写侧传输骨架**（批次 A）—— 契约里的 12 个写操作
   **路由已在**、业务**还没写**：命中即「鉴权 → 解析传输（``Content-Type`` /
   JSON body / ``Idempotency-Key`` / ``If-Match``）→ 统一 501 ``not_implemented``」。
   用 501 而不是 404 是刻意的：404 说的是「这个路由不存在」，501 说的是「路由在、
   动作未落地」，客户端据此区分「升级服务端」与「URL 写错了」。本层**永不写库**，
   写侧批次把每个 handler 接到 :mod:`shepherd.flow.commands` 上。

刻意不依赖任何 web 框架：传输层（``server.py``）用标准库，``import shepherd.cli``
不会连带引入 web 依赖。响应对象是纯数据（``Response``），因此契约测试可以绕开
socket 直接断言状态码/头/体。
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping
from urllib.parse import parse_qs, urlsplit

from shepherd.api import audit as audit_sink
from shepherd.api import auth, db as db_access, errors, reads, status_semantics
from shepherd.flow import _sqlite_guard as guard
from shepherd.flow import pagination

SERVICE_NAME = "shepherd-api"
SERVICE_VERSION = "1.0.0"

#: 客户端**不得**用这些参数表达身份或范围（身份只来自凭据，范围只来自授权）。
FORBIDDEN_PARAMS: tuple[str, ...] = (
    "uid",
    "user",
    "user_id",
    "as",
    "on_behalf",
    "owner",
    "project_ids",
)

_TEMPLATE_PARAM = re.compile(r"\{([^/}]+)\}")

#: OpenAPI ``paths`` 下允许出现的方法键（用来从契约里枚举操作）。
_HTTP_METHODS = frozenset({"get", "put", "post", "delete", "options", "head", "patch", "trace"})


def _compile_template(template: str) -> re.Pattern[str]:
    """``/v1/tasks/{taskId}/claims`` ⇒ 锚定正则（占位符只吃一段，不吃 ``/``）。"""
    parts: list[str] = []
    for chunk in _TEMPLATE_PARAM.split(template):
        if not chunk:
            continue
        if _TEMPLATE_PARAM.fullmatch("{" + chunk + "}"):
            parts.append(r"([^/]+)")
        else:
            parts.append(re.escape(chunk))
    return re.compile("^" + "".join(parts) + "$")


@dataclass(frozen=True)
class RouteSpec:
    """一条路由：方法 + **契约形状**的路径模板 + 处理名。

    ``template`` 一律照 ``api-v1.yaml`` 写（``/v1/tasks/{taskId}/claims``）——
    这样路由表与契约可以直接做集合差，覆盖度 :func:`contract_coverage` 是算出来的，
    不是手抄出来的。
    """

    method: str
    template: str
    handler: str
    body_required: bool = False
    public: bool = False
    pattern: re.Pattern[str] = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "pattern", _compile_template(self.template))

    @property
    def key(self) -> str:
        """契约里的操作标识：``"POST /v1/tasks/{taskId}/claims"``。"""
        return f"{self.method} {self.template}"

    @property
    def param_names(self) -> tuple[str, ...]:
        return tuple(_TEMPLATE_PARAM.findall(self.template))


#: 读侧路由（**本批一字不改**：路径 / 状态码 / 信封仍由这些 handler 决定）。
_READ_ROUTES: tuple[RouteSpec, ...] = (
    RouteSpec("GET", "/health", "health", public=True),
    RouteSpec("GET", "/ready", "ready", public=True),
    RouteSpec("GET", "/v1/projects", "projects"),
    # 契约外（未进 api-v1.yaml）：状态语义自查表。刻意保留，并在一致性测试里
    # 显式登记为 UNCONTRACTED_SERVED ——「实现多出来的接口」也必须留痕。
    RouteSpec("GET", "/v1/meta/status-semantics", "status_semantics"),
    RouteSpec("GET", "/v1/projects/{projectId}/stories", "project_stories"),
    RouteSpec("GET", "/v1/stories/{storyId}", "story_detail"),
    RouteSpec("GET", "/v1/stories/{storyId}/flow", "story_flow"),
    RouteSpec("GET", "/v1/stories/{storyId}/events", "story_events"),
)

#: 写侧骨架（批次 A）：路由**在**、业务**不在**。
#: 命中后：鉴权 → 传输解析（Content-Type / JSON body / Idempotency-Key / If-Match）
#: → 统一 501 ``not_implemented``。下一批把 handler 逐个接到 ``flow/commands.py``。
_WRITE_ROUTES: tuple[RouteSpec, ...] = (
    RouteSpec("POST", "/v1/tasks/{taskId}/claims", "claim_task", body_required=True),
    RouteSpec("DELETE", "/v1/claims/{claimId}", "release_claim", body_required=True),
    RouteSpec("POST", "/v1/claims/{claimId}/runs", "start_run", body_required=True),
    RouteSpec("POST", "/v1/runs/{runId}/heartbeat", "run_heartbeat", body_required=True),
    RouteSpec("POST", "/v1/runs/{runId}/block", "run_block", body_required=True),
    RouteSpec("POST", "/v1/runs/{runId}/stop-request", "run_stop_request"),
    RouteSpec("POST", "/v1/runs/{runId}/stop-confirm", "run_stop_confirm", body_required=True),
    RouteSpec("POST", "/v1/tasks/{taskId}/deliveries", "submit_delivery", body_required=True),
    RouteSpec(
        "POST", "/v1/deliveries/{deliveryId}/acceptances", "create_acceptance", body_required=True
    ),
    RouteSpec(
        "POST", "/v1/acceptances/{acceptanceId}/verdict", "submit_verdict", body_required=True
    ),
    RouteSpec("POST", "/v1/tasks/{taskId}/reassign", "reassign_task", body_required=True),
)

#: 契约里有、实现里还没有的最后一个操作：幂等结果查询。
#: 它读的正是写侧落的那本幂等账（``Idempotency-Key`` 表），所以与写侧同批落地 ——
#: 计数上它是「12 个未实现操作」里的第 12 个（11 个写 + 这 1 个读）。
_PENDING_READ_ROUTES: tuple[RouteSpec, ...] = (
    RouteSpec("GET", "/v1/operations/{key}", "idempotency_result"),
)

#: 全部已进路由表的操作（读侧实现 + 写侧占位）。
_ROUTES: tuple[RouteSpec, ...] = _READ_ROUTES + _WRITE_ROUTES + _PENDING_READ_ROUTES


@dataclass(frozen=True)
class WriteRequest:
    """一次写请求的**传输层入参**（本批只解析、不消费）。

    下一批的 handler 从这里取 ``body`` / ``idempotency_key`` /
    ``expected_revision``；今天它们只是「备好的刹车」，没有任何副作用。
    """

    operation: str
    route: str
    method: str
    path: str
    path_params: dict[str, str]
    body: dict[str, Any] | None
    idempotency_key: str
    if_match: str
    expected_revision: int | None
    request_id: str


_IF_MATCH_REV = re.compile(r'^"?rev=(?P<rev>[0-9]+)"?$')


@dataclass(frozen=True)
class Response:
    """纯数据响应：状态码 / JSON 体 / 头。"""

    status: int
    payload: Any = None
    headers: dict[str, str] = field(default_factory=dict)

    def body_bytes(self) -> bytes:
        if self.payload is None:
            return b""
        return json.dumps(self.payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


@dataclass(frozen=True)
class Config:
    """运行配置（显式入参 > 环境变量 > 默认）。"""

    db_path: str | None = None
    audience: str | None = None
    cursor_secret: str | bytes | None = None
    audit_path: str | None = None
    service: str = SERVICE_NAME

    @classmethod
    def from_env(cls) -> "Config":
        return cls(
            db_path=guard.flow_db_path(),
            audience=auth.expected_audience(),
            cursor_secret=None,  # 由 pagination 自己读 SHEPHERD_CURSOR_HMAC_KEY
            audit_path=audit_sink.audit_db_path(),
        )

    def resolved_db_path(self) -> str | None:
        return self.db_path or guard.flow_db_path()

    def resolved_audience(self) -> str:
        return (self.audience or auth.expected_audience()).strip()

    def resolved_audit_path(self) -> str:
        return self.audit_path or audit_sink.audit_db_path()


class ApiApp:
    """只读 API 的应用对象。线程安全：不持有连接，每请求开一条只读连接。"""

    def __init__(self, config: Config | None = None, *, now_fn: Callable[[], int] | None = None):
        self.config = config or Config.from_env()
        self._now = now_fn or guard.now_ms

    # ── 入口 ────────────────────────────────────────────────────────────

    def handle(
        self,
        method: str,
        target: str,
        headers: Mapping[str, str] | None = None,
        body: bytes | None = None,
        *,
        client: str = "",
    ) -> Response:
        """处理一次请求。**永不抛**：任何异常都变成错误信封。"""
        request_id = _request_id(headers)
        del client  # 来源地址不参与任何判定
        try:
            return self._dispatch(method.upper(), target, headers, body, request_id)
        except errors.ApiError as exc:
            return _error_response(exc, request_id)
        except Exception as exc:  # noqa: BLE001 - 500 也要有信封与 request_id
            return _error_response(errors.internal_error(type(exc).__name__), request_id)

    # ── 路由 ────────────────────────────────────────────────────────────

    def _dispatch(
        self,
        method: str,
        target: str,
        headers: Mapping[str, str] | None,
        body: bytes | None,
        request_id: str,
    ) -> Response:
        split = urlsplit(target)
        path = _normalize_path(split.path)
        query = parse_qs(split.query, keep_blank_values=True)

        read = _match(_READ_ROUTES, method, path)
        if read is None:
            write = _match(_WRITE_ROUTES + _PENDING_READ_ROUTES, method, path)
            if write is None:
                # 路径在表里、方法不对 ⇒ 405；连路径都不认识 ⇒ 404（不泄露存在性）。
                raise _unrouted(method, path)
            return self._pending_operations(method, path, headers, body, request_id)

        spec, params = read
        if spec.public:
            return self._ops(path, request_id)

        conn, _readonly = db_access.connect_readonly(self.config.resolved_db_path())
        if conn is None:
            raise errors.internal_error("flow_db_unavailable")
        try:
            if spec.handler == "projects":
                who = self._authenticate(conn, headers)
                return self._list_projects(conn, who, query, request_id)
            if spec.handler == "story_events":
                who = self._authenticate(conn, headers)
                return self._events(
                    conn,
                    who,
                    query,
                    ident=params.get("storyId", ""),
                    path=path,
                    request_id=request_id,
                )
            if spec.handler == "status_semantics":
                self._authenticate(conn, headers)
                return _json(200, status_semantics.payload())
            return self._story_route(conn, who_headers=headers, route=spec.handler,
                                     ident=params.get("storyId") or params.get("projectId", ""),
                                     query=query, path=path, request_id=request_id)
        finally:
            db_access.close_quietly(conn)

    def _pending_operations(
        self,
        method: str,
        path: str,
        headers: Mapping[str, str] | None,
        body: bytes | None,
        request_id: str,
    ) -> Response:
        """已进路由表、尚未落地的操作：鉴权 → 传输解析 → **501**。

        🔴 顺序是判据：**鉴权先于一切**（没配 agent_keys 时 ``/v1/*`` 仍 401，
        写路由不得成为绕过口），传输校验（415/400）先于 501 —— 这样下一批接业务
        时「请求形状对不对」这一层已经被证明过了。

        🔴 本层**不写库**：连接只用于鉴权且以 ``mode=ro`` 打开。真正写库的批次
        从 ``flow/commands.py`` 拿可写连接，HTTP 层永远没有一条 SQL。
        """
        conn, _readonly = db_access.connect_readonly(self.config.resolved_db_path())
        if conn is None:
            raise errors.internal_error("flow_db_unavailable")
        try:
            self._authenticate(conn, headers)
            request = build_write_request(method, path, headers, body, request_id=request_id)
        finally:
            db_access.close_quietly(conn)
        raise errors.not_implemented(request.route, operation=request.operation)

    def _authenticate(
        self,
        conn: sqlite3.Connection | None,
        headers: Mapping[str, str] | None,
        *,
        project_id: str = "",
        action: str = "",
    ) -> auth.Authenticated:
        return auth.authenticate(
            conn,
            headers,
            audience=self.config.resolved_audience(),
            project_id=project_id,
            action=action,
            now_ms=self._now(),
        )

    def _authenticate_project(
        self,
        conn: sqlite3.Connection,
        headers: Mapping[str, str] | None,
        project_id: str,
        *,
        path: str,
        request_id: str,
    ) -> auth.Authenticated:
        """项目级认证 + **非成员探测的 403 审计**（响应仍是 404，不泄露存在性）。"""
        try:
            return self._authenticate(
                conn, headers, project_id=project_id, action=reads.ACTION_STORY_READ
            )
        except errors.ApiError as exc:
            if exc.http_status == 404:
                audit_sink.record_denial(
                    action="read.denied",
                    resource_type="project",
                    resource_id=project_id,
                    actor_uid="",
                    project_id=project_id,
                    request_id=request_id,
                    code=str(exc.audit_details.get("reason", "")),
                    endpoint=path,
                    http_status=404,
                    audit_status=403,
                    level=str(exc.audit_details.get("failed_level", "project_authorized")),
                    path=self.config.resolved_audit_path(),
                )
            raise

    # ── 端点实现 ────────────────────────────────────────────────────────

    def _ops(self, path: str, request_id: str) -> Response:
        if path == "/health":
            return _json(
                200,
                {"status": "ok", "service": self.config.service, "version": SERVICE_VERSION},
            )
        conn, readonly = db_access.connect_readonly(self.config.resolved_db_path())
        try:
            report = db_access.readiness(conn, strict_readonly=readonly)
        finally:
            db_access.close_quietly(conn)
        report.update({"service": self.config.service, "version": SERVICE_VERSION})
        return _json(200 if report.get("ready") else 503, report)

    def _list_projects(
        self,
        conn: sqlite3.Connection,
        who: auth.Authenticated,
        query: dict[str, list[str]],
        request_id: str,
    ) -> Response:
        del request_id
        limit, cursor = _paging_params(query)
        payload = reads.list_projects(
            conn, who.uid, cursor=cursor, limit=limit, secret=self.config.cursor_secret
        )
        return _json(200, payload)

    def _story_route(
        self,
        conn: sqlite3.Connection,
        *,
        who_headers: Mapping[str, str] | None,
        route: str,
        ident: str,
        query: dict[str, list[str]],
        path: str,
        request_id: str,
    ) -> Response:
        if route == "project_stories":
            who = self._authenticate_project(
                conn, who_headers, ident, path=path, request_id=request_id
            )
            limit, cursor = _paging_params(query)
            status = _single(query, "status")
            payload = reads.list_stories(
                conn,
                ident,
                who.uid,
                status=status,
                cursor=cursor,
                limit=limit,
                secret=self.config.cursor_secret,
            )
            return _json(200, payload)

        who = self._authenticate(conn, who_headers)
        if route == "story_detail":
            _reject_unknown(query, ())
            detail = reads.get_story(conn, ident, who.uid)
            if detail is None:
                self._deny_story(conn, ident, who, path, request_id)
            etag = f'"rev={detail["revision"]}"'
            return _json(200, detail, headers={"ETag": etag})
        if route == "story_flow":
            _reject_unknown(query, ())
            flow = reads.get_story_flow(conn, ident, who.uid)
            if flow is None:
                self._deny_story(conn, ident, who, path, request_id)
            return _json(200, flow)
        raise errors.internal_error(f"unhandled_route:{route}")

    def _events(
        self,
        conn: sqlite3.Connection,
        who: auth.Authenticated,
        query: dict[str, list[str]],
        *,
        ident: str,
        path: str,
        request_id: str,
    ) -> Response:
        _reject_unknown(query, ("after", "limit"))
        self._deny_if_story_hidden(conn, ident, who, path, request_id)
        limit = pagination.clamp_limit(_single(query, "limit") or pagination.LIMIT_DEFAULT)
        payload = reads.story_events(conn, ident, after=_single(query, "after") or 0, limit=limit)
        return _json(200, payload)

    # ── 拒绝与审计 ──────────────────────────────────────────────────────

    def _ensure_project_visible(
        self,
        conn: sqlite3.Connection,
        project_id: str,
        who: auth.Authenticated,
        path: str,
        request_id: str,
    ) -> None:
        """项目不可见 ⇒ 404（响应体与「不存在」逐字相同）+ 审计 403。"""
        role = reads.role_in_project(conn, who.uid, project_id)
        allowed = set(reads.roles_at_least(reads.ACTION_STORY_READ))
        if role and role in allowed:
            return
        exists = conn.execute("SELECT 1 FROM projects WHERE id = ?", (project_id,)).fetchone()
        reason = "forbidden_role" if role else ("forbidden_project" if exists else "project_not_found")
        if exists:
            audit_sink.record_denial(
                action="read.denied",
                resource_type="project",
                resource_id=project_id,
                actor_uid=who.uid,
                project_id=project_id,
                request_id=request_id,
                code=reason,
                endpoint=path,
                http_status=404,
                audit_status=403,
                level="project_authorized",
                path=self.config.resolved_audit_path(),
            )
        raise errors.project_hidden(reason)

    def _deny_if_story_hidden(
        self,
        conn: sqlite3.Connection,
        story_id: str,
        who: auth.Authenticated,
        path: str,
        request_id: str,
    ) -> None:
        if reads.get_story(conn, story_id, who.uid) is None:
            self._deny_story(conn, story_id, who, path, request_id)

    def _deny_story(
        self,
        conn: sqlite3.Connection,
        story_id: str,
        who: auth.Authenticated,
        path: str,
        request_id: str,
    ) -> None:
        """Story 不可见 ⇒ 404；真实原因（无权 / 无项目 / 不存在）只进审计。

        不存在 ⇒ **不写审计**（没有拒绝发生，只是没有东西）；其余三种都记一条 403。
        """
        project_id = reads.project_of_story(conn, story_id)
        if not reads.story_exists(conn, story_id):
            reason = "story_not_found"
        elif not project_id:
            reason = "story_unbound_to_project"
        else:
            role = reads.role_in_project(conn, who.uid, project_id)
            if role:
                reason = "forbidden_role"
            else:
                reason = "forbidden_project"
        if reason != "story_not_found":
            audit_sink.record_denial(
                action="read.denied",
                resource_type="story",
                resource_id=story_id,
                actor_uid=who.uid,
                project_id=project_id,
                request_id=request_id,
                code=reason,
                endpoint=path,
                http_status=404,
                audit_status=403,
                level="project_authorized",
                path=self.config.resolved_audit_path(),
            )
        raise errors.story_hidden(reason)


# ── 参数策略 ─────────────────────────────────────────────────────────────

def _normalize_path(path: str) -> str:
    cleaned = str(path or "/")
    if len(cleaned) > 1:
        cleaned = cleaned.rstrip("/")
    return cleaned or "/"


def _single(query: dict[str, list[str]], name: str) -> str:
    values = query.get(name) or []
    if not values:
        return ""
    if len(values) > 1:
        raise errors.invalid_argument("repeated_parameter", param=name)
    return str(values[0] or "")


def _reject_unknown(query: dict[str, list[str]], allowed: tuple[str, ...]) -> None:
    """白名单之外的参数一律 400（含 ``offset``）—— 静默忽略等于偷偷支持。"""
    try:
        pagination.reject_offset(query)
    except pagination.PageError as exc:
        raise errors.offset_not_supported() from exc
    for name in query:
        if name in allowed:
            continue
        if name in FORBIDDEN_PARAMS:
            raise errors.invalid_argument("client_supplied_identity", param=name)
        raise errors.invalid_argument("unknown_parameter", param=name)


def _paging_params(query: dict[str, list[str]]) -> tuple[str, str]:
    """列表接口的公共参数：``limit`` / ``cursor``（**没有** offset、没有身份参数）。"""
    _reject_unknown(query, ("limit", "cursor", "status"))
    limit = _single(query, "limit") or pagination.LIMIT_DEFAULT
    cursor = _single(query, "cursor")
    return limit, cursor


def _request_id(headers: Mapping[str, str] | None) -> str:
    """沿用客户端的 ``X-Request-Id``（可读、限制长度与字符集），否则生成一个。"""
    raw = _header(headers, "x-request-id")
    if raw and len(raw) <= 128 and re.fullmatch(r"[A-Za-z0-9_.:\-]+", raw):
        return raw
    return uuid.uuid4().hex


# ── 写侧骨架：路由匹配 / 传输解析 / 契约覆盖 ────────────────────────────

def _match(
    routes: tuple[RouteSpec, ...], method: str, path: str
) -> tuple[RouteSpec, dict[str, str]] | None:
    """按「方法 + 模板」找路由，返回 (spec, 路径参数)。"""
    for spec in routes:
        if spec.method != method:
            continue
        found = spec.pattern.match(path)
        if found is not None:
            names = spec.param_names
            return spec, {name: found.group(index) for index, name in enumerate(names, start=1)}
    return None


def _match_any_method(routes: tuple[RouteSpec, ...], path: str) -> RouteSpec | None:
    for spec in routes:
        if spec.pattern.match(path) is not None:
            return spec
    return None


def _unrouted(method: str, path: str) -> errors.ApiError:
    """路由不成立：路径在表里 ⇒ 405（方法不对），全不认识 ⇒ 404（不泄露存在性）。"""
    conflict = _match_any_method(_ROUTES, path)
    if conflict is not None:
        return errors.method_not_allowed(method, read_only=conflict in _READ_ROUTES)
    return errors.ApiError(
        code=errors.CODE_INVALID_ARGUMENT,
        http_status=404,
        details={"reason": "unknown_route"},
    )


def _header(headers: Mapping[str, str] | None, name: str) -> str:
    """大小写不敏感地取一个头（HTTP 头名不区分大小写，不能靠 dict 键）。"""
    target = name.lower()
    for key, value in (headers or {}).items():
        if str(key).lower() == target:
            return str(value or "").strip()
    return ""


def _is_json_content_type(value: str) -> bool:
    """``application/json`` 以及带参数的形态（``…; charset=utf-8``）都算。"""
    return value.split(";")[0].strip().lower() == "application/json"


def _require_json_object(body: bytes) -> dict[str, Any]:
    """请求体必须是**一个 JSON 对象**：语法坏 ⇒ 400，形状不对（数组/标量）⇒ 400。"""
    try:
        parsed = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise errors.invalid_argument("malformed_json_body") from exc
    if not isinstance(parsed, dict):
        raise errors.invalid_argument("json_body_not_object")
    return parsed


def _expected_revision(if_match: str) -> int | None:
    """``If-Match: "rev=7"`` ⇒ ``7``。解析不出就给 ``None``（本批**不消费**，不打回）。"""
    found = _IF_MATCH_REV.match((if_match or "").strip())
    return int(found.group("rev")) if found else None


def build_write_request(
    method: str,
    path: str,
    headers: Mapping[str, str] | None,
    body: bytes | None = None,
    *,
    request_id: str = "",
) -> WriteRequest:
    """把一次写请求的**传输层形状**解析成入参对象（本批只解析、不消费）。

    三条判据：

    - 请求体存在 ⇒ ``Content-Type: application/json``，否则 **415**；
    - 请求体必须是 JSON 对象，语法/形状不对 ⇒ **400**；
    - 契约声明 ``requestBody.required`` 而请求体为空 ⇒ **400** ``missing_body``。

    ``Idempotency-Key`` / ``If-Match`` 一律照收（后者转成 ``expected_revision``），
    **不在本批校验**：幂等与版本语义属于写侧业务批次，先让它们有个稳定的落点。
    """
    matched = _match(_WRITE_ROUTES + _PENDING_READ_ROUTES, method, path)
    if matched is None:
        raise _unrouted(method, path)
    spec, params = matched

    raw = body or b""
    payload: dict[str, Any] | None = None
    if raw:
        content_type = _header(headers, "content-type")
        if not _is_json_content_type(content_type):
            raise errors.unsupported_media_type("content_type")
        payload = _require_json_object(raw)
    elif spec.body_required:
        raise errors.invalid_argument("missing_body")

    if_match = _header(headers, "if-match")
    return WriteRequest(
        operation=spec.handler,
        route=spec.key,
        method=spec.method,
        path=path,
        path_params=params,
        body=payload,
        idempotency_key=_header(headers, "idempotency-key"),
        if_match=if_match,
        expected_revision=_expected_revision(if_match),
        request_id=request_id,
    )


#: 契约真源在仓储里的相对位置（安装后也可用 ``SHEPHERD_API_CONTRACT_PATH`` 覆盖）。
CONTRACT_RELPATH = Path("docs") / "contracts" / "api-v1.yaml"


def contract_path() -> Path:
    override = os.environ.get("SHEPHERD_API_CONTRACT_PATH", "").strip()
    if override:
        return Path(override)
    return Path(__file__).resolve().parents[3] / CONTRACT_RELPATH


def contract_operations(path: str | Path | None = None) -> frozenset[str]:
    """契约里的全部操作，形如 ``"POST /v1/tasks/{taskId}/claims"``。

    **从 yaml 读，不手抄**：契约加了操作而实现没跟上，差集立刻非空 ——
    这条是「契约 ↔ 实现」一致性的唯一真源。
    """
    import yaml  # 延迟导入：服务运行期不需要 yaml，自检与契约测试才需要

    target = Path(path) if path is not None else contract_path()
    document = yaml.safe_load(target.read_text(encoding="utf-8")) or {}
    return frozenset(
        f"{method.upper()} {template}"
        for template, item in (document.get("paths") or {}).items()
        if isinstance(item, dict)
        for method in item
        if str(method).lower() in _HTTP_METHODS
    )


def served_operations() -> frozenset[str]:
    """**真正实现**了的操作。写侧目前只有 501 占位，不算实现。"""
    return frozenset(spec.key for spec in _READ_ROUTES)


def routed_operations() -> frozenset[str]:
    """路由表里**有处理器**的全部操作（读侧实现 + 写侧 501 占位）。"""
    return frozenset(spec.key for spec in _ROUTES)


def pending_operations() -> frozenset[str]:
    """契约里已声明、实现里尚未落地的操作。"""
    return frozenset(spec.key for spec in _WRITE_ROUTES + _PENDING_READ_ROUTES)


def contract_coverage(path: str | Path | None = None) -> dict[str, Any]:
    """算一遍「契约 ↔ 实现」的覆盖度（``python -m shepherd.api --check`` 用它）。"""
    operations = contract_operations(path)
    served = served_operations()
    covered = operations & served
    return {
        "contract_covered": f"{len(covered)}/{len(operations)}",
        "covered": sorted(covered),
        "pending": sorted(operations - served),
        "uncontracted": sorted(served - operations),
    }


def _json(status: int, payload: Any, *, headers: Mapping[str, str] | None = None) -> Response:
    merged = {
        "Content-Type": "application/json; charset=utf-8",
        "Cache-Control": "no-store",
    }
    merged.update(dict(headers or {}))
    return Response(status=status, payload=payload, headers=merged)


def _error_response(exc: errors.ApiError, request_id: str) -> Response:
    response = _json(exc.http_status, exc.envelope(request_id))
    response.headers["X-Request-Id"] = request_id
    return response


__all__ = [
    "ApiApp",
    "CONTRACT_RELPATH",
    "Config",
    "FORBIDDEN_PARAMS",
    "Response",
    "RouteSpec",
    "SERVICE_NAME",
    "SERVICE_VERSION",
    "WriteRequest",
    "build_write_request",
    "contract_coverage",
    "contract_operations",
    "contract_path",
    "pending_operations",
    "routed_operations",
    "served_operations",
]
