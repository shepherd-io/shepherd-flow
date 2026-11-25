"""分页 · keyset 游标（批 0 · 纯函数模块，不接线）。

依据：``docs/design/api-and-state-integrity.md`` §12、``docs/contracts/api-v1.yaml``
（``Cursor`` / ``Limit`` 参数：不透明 base64 + HMAC、``limit`` 1..200 默认 50、**禁止 offset**）。

为什么禁止 offset：offset 在大表上越翻越慢，且并发写入会让「第 2 页」重复或漏行。
keyset 用「上一页最后一行的排序键」继续，代价恒定且不会错位。

为什么游标要签名：游标是**客户端可改的字符串**。不签名就等于把 WHERE 条件交给
调用方，改一个数字就能翻别人的数据。这里用 HMAC-SHA256 把 payload 与签名绑在
一起，篡改即 400（``invalid_cursor``），绝不静默降级成「从头开始」。

边界（批 0 硬约束）：

- **不连库**：本模块不 import ``sqlite3``，不拼 SQL —— 只做编解码与页封装。
- **不新增第三方依赖**：只用标准库 ``hmac`` / ``hashlib`` / ``base64`` / ``json``。
- **密钥缺失不抛**：读不到 ``SHEPHERD_CURSOR_HMAC_KEY`` 时退化为进程内临时密钥
  （同一进程内可自洽；多进程部署必须配环境变量，否则游标不通用）。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
from collections.abc import Callable, Iterable, Sequence
from typing import Any

# ── 约定 ──

CURSOR_VERSION = "v1"
CURSOR_SECRET_ENV = "SHEPHERD_CURSOR_HMAC_KEY"
LIMIT_DEFAULT = 50
LIMIT_MAX = 200
MAX_CURSOR_BYTES = 4096

CODE_INVALID_CURSOR = "invalid_cursor"
CODE_OFFSET_NOT_SUPPORTED = "offset_not_supported"
CODE_INVALID_LIMIT = "invalid_limit"

_EPHEMERAL_SECRET = secrets.token_bytes(32)


class PageError(ValueError):
    """带 HTTP 语义的分页错误。接口层按 ``http_status`` / ``code`` 出错误信封。"""

    def __init__(self, code: str, message: str = "", http_status: int = 400) -> None:
        super().__init__(message or code)
        self.code = code
        self.message = message or code
        self.http_status = http_status


class CursorError(PageError):
    """游标非法 / 被篡改 ⇒ 400 ``invalid_cursor``。"""

    def __init__(self, message: str = "cursor is invalid or tampered") -> None:
        super().__init__(CODE_INVALID_CURSOR, message, 400)


# ── 密钥 ──

def _secret_bytes(secret: str | bytes | None = None) -> bytes:
    """显式入参 > 环境变量 > 进程内临时密钥。**任何情况下都不抛。**"""
    if isinstance(secret, bytes) and secret:
        return secret
    if isinstance(secret, str) and secret.strip():
        return secret.strip().encode("utf-8")
    env = os.environ.get(CURSOR_SECRET_ENV, "").strip()
    if env:
        return env.encode("utf-8")
    return _EPHEMERAL_SECRET


def secret_is_ephemeral(secret: str | bytes | None = None) -> bool:
    """是否退化到进程内临时密钥（多进程部署时这是**配置缺陷**，应告警）。"""
    if isinstance(secret, bytes) and secret:
        return False
    if isinstance(secret, str) and secret.strip():
        return False
    return not bool(os.environ.get(CURSOR_SECRET_ENV, "").strip())


# ── 编解码 ──

def _b64e(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _b64d(text: str) -> bytes:
    pad = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + pad)


def _sign(payload_b64: str, secret: str | bytes | None) -> str:
    msg = f"{CURSOR_VERSION}.{payload_b64}".encode("ascii")
    return _b64e(hmac.new(_secret_bytes(secret), msg, hashlib.sha256).digest())


def encode_cursor(payload: dict[str, Any] | Sequence[Any], *, secret: str | bytes | None = None) -> str:
    """把排序键编成不透明游标：``v1.<payload_b64>.<sig_b64>``。

    入参可以是完整 payload（``{"k": [...], "d": "asc"}``）或直接给排序键序列，
    后者会被包成 ``{"k": [...]}``。排序键必须非空 —— 空键会让下一页无法定位。
    """
    if isinstance(payload, dict):
        body: dict[str, Any] = dict(payload)
    else:
        body = {"k": list(payload)}
    keys = body.get("k")
    if not isinstance(keys, (list, tuple)) or not keys:
        raise CursorError("cursor payload requires a non-empty 'k' keyset")
    body["k"] = list(keys)

    try:
        raw = json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    except Exception as exc:  # 不可序列化的排序键是**调用方 bug**，不是降级场景
        raise CursorError(f"cursor payload not serializable: {exc}") from exc

    payload_b64 = _b64e(raw)
    return f"{CURSOR_VERSION}.{payload_b64}.{_sign(payload_b64, secret)}"


def decode_cursor(cursor: str, *, secret: str | bytes | None = None) -> dict[str, Any]:
    """验签并解出 payload。任何异常形态一律 :class:`CursorError`（HTTP 400）。

    不返回 ``None``、不给默认值 —— 篡改必须让调用方拿到 400，
    否则「配置写错」会被静默当成「从第一页开始」。
    """
    if not isinstance(cursor, str) or not cursor.strip():
        raise CursorError("cursor is empty")
    text = cursor.strip()
    if len(text) > MAX_CURSOR_BYTES:
        raise CursorError("cursor is too large")

    parts = text.split(".")
    if len(parts) != 3:
        raise CursorError("cursor must have 3 segments")
    version, payload_b64, sig_b64 = parts
    if version != CURSOR_VERSION:
        raise CursorError(f"unsupported cursor version: {version}")

    expected = _sign(payload_b64, secret)
    if not hmac.compare_digest(expected, sig_b64):
        raise CursorError("cursor signature mismatch")

    try:
        body = json.loads(_b64d(payload_b64).decode("utf-8"))
    except Exception as exc:
        raise CursorError("cursor payload is not valid json") from exc
    if not isinstance(body, dict):
        raise CursorError("cursor payload must be an object")
    keys = body.get("k")
    if not isinstance(keys, (list, tuple)) or not keys:
        raise CursorError("cursor payload lacks keyset")
    body["k"] = list(keys)
    return body


# ── 参数 ──

def clamp_limit(
    limit: Any,
    *,
    default: int = LIMIT_DEFAULT,
    maximum: int = LIMIT_MAX,
) -> int:
    """把 ``limit`` 收敛到 ``[1, maximum]``；非整数 / 缺失 ⇒ ``default``。

    契约上限是 200（``api-v1.yaml``）。超限**收敛不报错**：分页参数越界属于
    客户端省事写法，返回 200 条比 400 更友好；真正要拒的是 ``offset``。
    """
    try:
        value = int(limit)
    except (TypeError, ValueError):
        return max(1, min(int(default), int(maximum)))
    return max(1, min(value, int(maximum)))


def reject_offset(params: Any) -> None:
    """出现 ``offset`` / ``page`` 参数即 400（设计 §12：禁止 offset）。

    接受 dict / 带 ``get`` 的对象。缺参数不是错 —— 只有显式传了才拒。
    """
    if params is None:
        return
    try:
        has_offset = "offset" in params if hasattr(params, "__contains__") else False
    except Exception:
        has_offset = False
    if has_offset:
        raise PageError(
            CODE_OFFSET_NOT_SUPPORTED,
            "offset pagination is forbidden; use keyset cursor",
            400,
        )


def page(
    items: Iterable[Any],
    *,
    limit: Any = LIMIT_DEFAULT,
    key_fn: Callable[[Any], Any] | None = None,
    secret: str | bytes | None = None,
) -> dict[str, Any]:
    """封一页：``{"items": [...], "next_cursor": str|None}``。

    调用方负责「多取一条」（``limit + 1``）以便这里判断是否还有下一页；
    这里不连库、不发查询。``key_fn`` 从行取出排序键（如
    ``lambda r: (r["updated_at"], r["id"])``）。
    """
    lim = clamp_limit(limit)
    rows = list(items)
    has_more = len(rows) > lim
    rows = rows[:lim]

    next_cursor: str | None = None
    if has_more and rows:
        last = rows[-1]
        raw_key = key_fn(last) if key_fn is not None else last
        keys = list(raw_key) if isinstance(raw_key, (list, tuple)) else [raw_key]
        next_cursor = encode_cursor({"k": keys}, secret=secret)
    return {"items": rows, "next_cursor": next_cursor}


__all__ = [
    "CURSOR_SECRET_ENV",
    "CURSOR_VERSION",
    "LIMIT_DEFAULT",
    "LIMIT_MAX",
    "CursorError",
    "PageError",
    "clamp_limit",
    "decode_cursor",
    "encode_cursor",
    "page",
    "reject_offset",
    "secret_is_ephemeral",
]
