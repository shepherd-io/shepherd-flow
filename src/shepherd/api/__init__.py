"""对外 API · 只读接口包（设计：``docs/design/api-and-state-integrity.md``）。

分层（依赖单向，**传输层只向下**）：

- :mod:`shepherd.api.app` —— 应用层：认证 / 参数白名单 / 路由 → 纯数据 ``Response``
- :mod:`shepherd.api.reads` —— 读模型：全部 SQL（成员判定下推、keyset、零 DML）
- :mod:`shepherd.api.auth` —— 只认 ``Authorization`` 的凭据判定
- :mod:`shepherd.api.db` —— 只读连接 + ``/ready`` 判据
- :mod:`shepherd.api.audit` —— 拒绝审计（独立 ``api_audit.db``，flow.db 保持只读）
- :mod:`shepherd.api.server` —— 标准库 ``ThreadingHTTPServer`` 传输层

本包**不在 import 时做任何事**：``import shepherd`` / ``shepherd.cli`` 不会连带
拉起 web 依赖或打开数据库。``ApiApp`` / ``Config`` 走惰性属性，启动成本按需发生。
"""

from __future__ import annotations

from typing import Any

__all__ = ["SERVICE_NAME", "SERVICE_VERSION", "ApiApp", "Config", "Response", "serve"]


def __getattr__(name: str) -> Any:  # 惰性：避免 import 包就拉起整个应用层
    if name in {"ApiApp", "Config", "Response", "SERVICE_NAME", "SERVICE_VERSION"}:
        from shepherd.api import app as _app

        return getattr(_app, name)
    if name == "serve":
        from shepherd.api.server import serve as _serve

        return _serve
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    return sorted(__all__)
