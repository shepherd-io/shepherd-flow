"""对外 API · 传输层（标准库 ``ThreadingHTTPServer``，**零 web 依赖**）。

为什么不用 FastAPI/Flask：本卡唯一要证明的是「HTTP 能进来、请求能读库出去」。
框架会带来启动期的配置注入、中间件顺序、错误处理接管等一整套隐式行为，
而这层最需要的是**没有隐式行为** —— 状态码、头、响应体全部由
:class:`shepherd.api.app.ApiApp` 决定，这里只做三件事：

1. 把 socket 上的字节翻译成 ``(method, target, headers, body)``；
2. 把 ``Response`` 原样写回（**不加工、不改码、不兜住异常语义**）；
3. 每请求一个线程、一条连接（连接由 app 层按请求开启并关闭）。

边界：请求体**不参与任何判定**（只读接口没有 body 语义），因此读取上限
:data:`MAX_BODY_BYTES` 并只用于把连接读干净（keep-alive 需要）；超出上限直接
关连接，不落任何状态。
"""

from __future__ import annotations

import socketserver
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from shepherd.api.app import ApiApp, Config, Response

#: 默认只听回环 —— 对外由 nginx 终结并把 API 放在内网。
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8767

#: 请求体上限（本服务没有 body 语义，这只防「拿 body 当传输通道」）。
MAX_BODY_BYTES = 64 * 1024

#: 单连接读写超时（秒）：慢客户端不得占住线程。
REQUEST_TIMEOUT_SECONDS = 15.0


class ApiServer(ThreadingHTTPServer):
    """带 ``app`` 的 HTTP 服务器。

    ``daemon_threads`` + ``request_queue_size``：请求线程不进 join，队列给足，
    避免并发读把 accept 队列打满（读接口都是毫秒级，排队无意义）。
    """

    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 64

    def __init__(
        self,
        address: tuple[str, int],
        app: ApiApp,
        *,
        handler_class: type[BaseHTTPRequestHandler] | None = None,
        log_sink: Callable[[str], None] | None = None,
    ) -> None:
        self.app = app
        self.log_sink = log_sink
        super().__init__(address, handler_class or ApiRequestHandler)

    def server_bind(self) -> None:  # pragma: no cover - 平台相关
        """跳过 ``HTTPServer.server_bind`` 的 ``socket.getfqdn`` 反查。

        ``getfqdn`` 在没有 DNS 的容器里会阻塞数秒；``server_name`` 只用于日志，
        直接用绑定地址即可。
        """
        socketserver.TCPServer.server_bind(self)
        host, port = self.server_address[:2]
        self.server_name = str(host)
        self.server_port = int(port)


class ApiRequestHandler(BaseHTTPRequestHandler):
    """把每个方法都交给 app 判定（非 GET 的 405 也必须是错误信封）。"""

    protocol_version = "HTTP/1.1"
    server_version = "shepherd-api"
    sys_version = ""
    timeout = REQUEST_TIMEOUT_SECONDS

    # ── 方法入口：全部走同一条路径 ──────────────────────────────────────

    def do_GET(self) -> None:
        self._respond()

    def do_HEAD(self) -> None:
        self._respond()

    def do_POST(self) -> None:
        self._respond()

    def do_PUT(self) -> None:
        self._respond()

    def do_PATCH(self) -> None:
        self._respond()

    def do_DELETE(self) -> None:
        self._respond()

    def do_OPTIONS(self) -> None:
        self._respond()

    # ── 核心 ────────────────────────────────────────────────────────────

    def _respond(self) -> None:
        body = self._read_body()
        try:
            response = self._app().handle(
                self.command or "GET",
                self.path,
                dict(self.headers.items()),
                body,
                client=self.client_address[0] if self.client_address else "",
            )
        except Exception:  # noqa: BLE001 - app.handle 声称永不抛；真抛出也只给 500
            response = Response(
                status=500,
                payload={
                    "error": {
                        "code": "internal_error",
                        "message": "internal error",
                        "details": {"reason": "transport_failure"},
                    }
                },
                headers={
                    "Content-Type": "application/json; charset=utf-8",
                    "Cache-Control": "no-store",
                },
            )
        self._write(response)

    def _write(self, response: Response) -> None:
        body = response.body_bytes()
        head_only = (self.command or "").upper() == "HEAD"
        self.send_response(response.status)
        for name, value in response.headers.items():
            if name.lower() in {"content-length", "connection", "transfer-encoding"}:
                continue
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(body)))
        if self.close_connection:
            self.send_header("Connection", "close")
        self.end_headers()
        if body and not head_only:
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):  # 客户端先走了
                self.close_connection = True

    def _read_body(self) -> bytes:
        raw_length = self.headers.get("Content-Length")
        if not raw_length:
            return b""
        try:
            length = int(str(raw_length).strip())
        except (TypeError, ValueError):
            self.close_connection = True
            return b""
        if length <= 0:
            return b""
        if length > MAX_BODY_BYTES:
            # 不读、不缓存：关连接，让内核丢弃剩余字节。
            self.close_connection = True
            return b""
        try:
            return self.rfile.read(length)
        except (TimeoutError, ConnectionResetError):
            self.close_connection = True
            return b""

    def _app(self) -> ApiApp:
        return self.server.app  # type: ignore[attr-defined]

    # ── 日志 ────────────────────────────────────────────────────────────

    def log_message(self, format: str, *args: Any) -> None:
        """默认静默；``ApiServer(log_sink=...)`` 给了才写。

        访问日志里出现 ``Authorization`` 之外的任何东西都不该由这一层决定，
        因此这里连 remote address 也不主动拼接 —— 需要时由 ``log_sink`` 自己取。
        """
        sink = getattr(self.server, "log_sink", None)
        if sink is None:
            return
        try:
            sink(f"{self.command} {self.path} {args[1] if len(args) > 1 else ''}".strip())
        except Exception:  # noqa: BLE001 - 日志失败不影响响应
            return


def serve(
    app: ApiApp | None = None,
    *,
    host: str = DEFAULT_HOST,
    port: int = DEFAULT_PORT,
    log_sink: Callable[[str], None] | None = None,
) -> ApiServer:
    """建好服务器但**不**开始循环（调用方负责 ``serve_forever`` / ``shutdown``）。"""
    application = app if app is not None else ApiApp(Config.from_env())
    return ApiServer((host, int(port)), application, log_sink=log_sink)


__all__ = [
    "DEFAULT_HOST",
    "DEFAULT_PORT",
    "MAX_BODY_BYTES",
    "REQUEST_TIMEOUT_SECONDS",
    "ApiRequestHandler",
    "ApiServer",
    "serve",
]
