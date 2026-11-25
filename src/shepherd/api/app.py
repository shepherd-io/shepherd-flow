"""对外 API · 应用层（传输无关：``(method, target, headers) → Response``）。

契约：``docs/contracts/api-v1.yaml``。本层只做三件事（设计 §3.2）：

1. **认证** —— 只读 ``Authorization``，其余一切（query / body / 普通 Header）不参与。
2. **参数校验** —— 只认白名单参数；``offset`` / 客户端自带 ``project_ids`` / ``uid`` 一律拒。
3. **调用读模型** —— SQL 全在 :mod:`shepherd.api.reads`；本层没有一条 SQL。

刻意不依赖任何 web 框架：传输层（``server.py``）用标准库，``import shepherd.cli``
不会连带引入 web 依赖。响应对象是纯数据（``Response``），因此契约测试可以绕开
socket 直接断言状态码/头/体。
"""

from __future__ import annotations

import json
import re
import sqlite3
import uuid
from dataclasses import dataclass, field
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

_STORY_ROUTES: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"^/v1/stories/([^/]+)/events$"), "story_events"),
    (re.compile(r"^/v1/stories/([^/]+)/flow$"), "story_flow"),
    (re.compile(r"^/v1/stories/([^/]+)$"), "story_detail"),
    (re.compile(r"^/v1/projects/([^/]+)/stories$"), "project_stories"),
)

_PUBLIC_PATHS = frozenset({"/health", "/ready"})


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
        del body, client  # 只读接口：请求体与来源地址都不参与任何判定
        try:
            return self._dispatch(method.upper(), target, headers, request_id)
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
        request_id: str,
    ) -> Response:
        split = urlsplit(target)
        path = _normalize_path(split.path)
        query = parse_qs(split.query, keep_blank_values=True)

        if path in _PUBLIC_PATHS:
            if method != "GET":
                raise errors.method_not_allowed(method)
            return self._ops(path, request_id)

        route = self._match(path)
        if route is None:
            # 未知路由：404 + invalid_argument/reason，不泄露任何存在性。
            raise errors.ApiError(
                code=errors.CODE_INVALID_ARGUMENT,
                http_status=404,
                details={"reason": "unknown_route"},
            )
        if method != "GET":
            raise errors.method_not_allowed(method)

        conn, _readonly = db_access.connect_readonly(self.config.resolved_db_path())
        if conn is None:
            raise errors.internal_error("flow_db_unavailable")
        try:
            if route == "projects":
                who = self._authenticate(conn, headers)
                return self._list_projects(conn, who, query, request_id)
            if route == "story_events":
                who = self._authenticate(conn, headers)
                return self._events(conn, who, query, path, request_id)
            if route == "status_semantics":
                self._authenticate(conn, headers)
                return _json(200, status_semantics.payload())
            return self._story_route(conn, who_headers=headers, route=route, query=query,
                                     path=path, request_id=request_id)
        finally:
            db_access.close_quietly(conn)

    def _match(self, path: str) -> str | None:
        if path == "/v1/projects":
            return "projects"
        if path == "/v1/meta/status-semantics":
            return "status_semantics"
        for pattern, name in _STORY_ROUTES:
            if pattern.match(path):
                return name
        return None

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
        query: dict[str, list[str]],
        path: str,
        request_id: str,
    ) -> Response:
        match = next(pattern.match(path) for pattern, name in _STORY_ROUTES if name == route)
        assert match is not None
        ident = match.group(1)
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
        path: str,
        request_id: str,
    ) -> Response:
        ident = next(
            pattern.match(path).group(1)
            for pattern, name in _STORY_ROUTES
            if name == "story_events" and pattern.match(path) is not None
        )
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
    raw = ""
    for key, value in (headers or {}).items():
        if str(key).lower() == "x-request-id":
            raw = str(value or "").strip()
            break
    if raw and len(raw) <= 128 and re.fullmatch(r"[A-Za-z0-9_.:\-]+", raw):
        return raw
    return uuid.uuid4().hex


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


__all__ = ["ApiApp", "Config", "FORBIDDEN_PARAMS", "Response", "SERVICE_NAME", "SERVICE_VERSION"]
