"""脱敏与截断 —— 错误摘要 / 历史读面的唯一出口（0.10.0 · #122）。

为什么需要：交付失败信息与执行错误会原样带出凭据片段（``Bearer …`` / ``token=…``）
与宿主绝对路径（``/home/<user>/…``）。这些字段会进入运行历史读面（CLI 打印）与
看板/日志，**读面必须过一遍脱敏**；数据库里的 ``delivery_error_summary`` 写侧也走
同一函数（≤300 字符）。

口径：

- **凭据形态** → ``[redacted]``（``Bearer <x>`` / ``Authorization: <x>`` /
  ``<*token|*secret|*password|*key|authorization> = <x>``）
- **绝对 home 路径归一** → ``~``（``/home/<user>`` / ``/Users/<user>`` / ``C:\\Users\\<user>``）
- **截断** → 最多 ``limit`` 字符（默认 300）

纯函数、无 I/O，谁都可以依赖它（``cron/delivery.py`` / ``cron/history.py`` 共用）。

Design: docs/design/scheduling.md（「三阶段状态模型 · 脱敏」）
"""

from __future__ import annotations

import re
from typing import Any

#: 脱敏占位符
REDACTED = "[redacted]"
#: 默认截断上限（字符）
DEFAULT_LIMIT = 300

# ``Bearer <credential>``（Authorization 头最常见的形态）
_BEARER_RE = re.compile(r"(?i)\b(bearer)\s+[A-Za-z0-9._~+/=\-]{3,}")
# ``Authorization: <anything>`` / ``authorization=<anything>``
_AUTH_RE = re.compile(r"(?i)\b(authorization)\b(\s*[:=]\s*)(\"?)([^\s,;\"']+)\3")
# ``<*token|*secret|*key|password|passwd|pwd> <sep> <value>``（键名里可带前缀）
_SECRET_KV_RE = re.compile(
    r"(?i)\b([A-Za-z0-9_\-]*(?:token|secret|password|passwd|pwd|apikey|key)"
    r"|app[_-]?id|app[_-]?secret)\b(\s*[:=]\s*)(\"?)([^\s,;\"']+)\3"
)
# 宿主绝对 home 路径（POSIX / macOS / Windows）→ 归一成 ``~``
_HOME_PATH_RE = re.compile(
    r"(?:/home/[^/\s:;\"'`,)]+|/Users/[^/\s:;\"'`,)]+"
    r"|[A-Za-z]:\\+Users\\+[^\\/\s:;\"'`,)+]+)"
)


def _mask_value(match: re.Match[str]) -> str:
    """``<name><sep><value>`` → ``<name><sep>[redacted]``（保留键名，便于排障）。"""
    value = match.group(4) or ""
    if value == REDACTED or REDACTED in value:
        return match.group(0)
    # 形如 ``Authorization: Bearer <cred>`` —— 方案词本身不是凭据（``Bearer`` 后才是）
    if value.lower() in ("bearer", "token", "basic"):
        return match.group(0)
    quote = match.group(3) or ""
    return f"{match.group(1)}{match.group(2)}{quote}{REDACTED}{quote}"


def redact_secrets(text: Any, limit: int = DEFAULT_LIMIT) -> str:
    """脱敏 + 归一 + 截断 → 可直接展示的错误/历史摘要（≤ ``limit`` 字符）。

    Args:
        text: 任意值（``None`` ⇒ 空串；非字符串按 ``str`` 处理）。
        limit: 最大字符数（``<= 0`` ⇒ 不截断）。

    Returns:
        脱敏后的字符串；长度严格 ≤ ``limit``（``limit > 0`` 时）。
    """
    raw = "" if text is None else str(text)
    # 先处理 ``Bearer <cred>``：``Authorization: Bearer x`` 若先走 auth 分支会把 x 漏出来
    out = _BEARER_RE.sub(lambda m: f"{m.group(1)} {REDACTED}", raw)
    out = _AUTH_RE.sub(_mask_value, out)
    out = _SECRET_KV_RE.sub(_mask_value, out)
    out = _HOME_PATH_RE.sub("~", out)
    if limit and len(out) > limit:
        out = out[: max(1, int(limit) - 1)] + "…"
    return out


def has_secret(text: Any) -> bool:
    """文本是否命中凭据**形态**（``redact_secrets`` 的判定式，不含路径归一与截断）。

    模板敏感扫描（``cron/templates.py::scan_sensitive``）用它判「是否含疑似凭据」——
    与展示面脱敏共用同一组正则，不另立一套密钥模式。
    """
    raw = "" if text is None else str(text)
    out = _BEARER_RE.sub(lambda m: f"{m.group(1)} {REDACTED}", raw)
    out = _AUTH_RE.sub(_mask_value, out)
    out = _SECRET_KV_RE.sub(_mask_value, out)
    return out != raw


def has_home_path(text: Any) -> bool:
    """文本是否含宿主绝对 home 路径（``redact_secrets`` 会归一成 ``~`` 的那一类）。"""
    raw = "" if text is None else str(text)
    return bool(_HOME_PATH_RE.search(raw))


__all__ = ["DEFAULT_LIMIT", "REDACTED", "has_home_path", "has_secret", "redact_secrets"]
