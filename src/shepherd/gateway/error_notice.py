"""失败回合的用户可见提示（GitHub #555）· Friendly failed-turn notice.

一个失败的回合**只发一条**用户可见消息，而且这条消息要让人类读得懂：

- **分类**：上游暂时不可用（HTTP 5xx / 超时 / 网络）、认证失败、上下文超长、其它；
- **说明**：本轮已中止、已自动重试几次、还能不能重发；
- **技术详情**：原始异常（provider 的 JSON）放进**围栏代码块** —— 不再把一长串
  JSON 横在句子里（飞书里那会变成一坨折行文本）；
- **本地化**：zh / en 各一份（``locales/`` 的 ``error.turn_failed.*``）。

本模块**只负责「异常 → 文本」**（纯函数，无 IO）：谁来发、发到哪、是否抑制
``(Agent error: …)`` 响应回落，由 status 层（:meth:`StatusReporter.turn_failed`）
与网关核心（``gateway/core.py``）决定。

Design: docs/design/ack-and-status.md
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

#: 分类（``RunError.category``）—— 同时是 ``error.turn_failed.hint.<category>`` 的键。
UPSTREAM = "upstream"
AUTH = "auth"
CONTEXT_LENGTH = "context_length"
GENERIC = "generic"

#: 技术详情最多保留多少字符（给用户看的技术详情；完整异常在日志里）
_DETAIL_MAX_CHARS = 1200

#: 上下文超长（provider 400 的典型措辞 —— 各家措辞不同，按子串判）
_CONTEXT_LENGTH_MARKERS = (
    "context_length_exceeded",
    "context_length",
    "context length",
    "maximum context",
    "context window",
    "too many tokens",
    "prompt is too long",
)

#: 认证失败（结构化 status 401/403 之外的文本判据 —— 含缺凭据的配置错误）
_AUTH_MARKERS = (
    "invalid_api_key",
    "incorrect api key",
    "unauthorized",
    "authentication",
    "api_key",
    "api key",
    "permission denied",
    "access denied",
)

#: 没有 ``retryable`` 标记时的上游状态码兜底（与 llm._classify_status 同口径）
_UPSTREAM_STATUS = frozenset({408, 425, 429})


@dataclass(frozen=True)
class RunError:
    """失败回合的分类结果 · Classification of a failed agent run."""

    category: str = GENERIC
    #: ``error.turn_failed.cause.<cause_key>`` 的键（upstream 分 http/timeout/network）
    cause_key: str = "generic"
    status_code: int | None = None
    #: 抛出前已用掉的重试次数（``LLMError.retries``；未知 = 0）
    retries: int = 0


def classify_run_error(exc: BaseException) -> RunError:
    """把异常归类成面向用户的四类 · Classify an agent-run exception.

    判据先看**结构化字段**（``LLMError`` 的 ``status_code`` / ``kind`` /
    ``retryable`` / ``retries`` —— GitHub #80/#83 已经分好类），再看消息文本
    （非 ``LLMError`` / 旧式异常）。**不改动**任何既有错误族的分派行为 ——
    本函数只读字段、不抛异常。
    """
    status = getattr(exc, "status_code", None)
    try:
        status_int = int(status) if status is not None else None
    except (TypeError, ValueError):
        status_int = None
    kind = str(getattr(exc, "kind", "") or "")
    try:
        retries = max(0, int(getattr(exc, "retries", 0) or 0))
    except (TypeError, ValueError):
        retries = 0
    low = (str(exc) or "").lower()

    if status_int in (401, 403) or any(m in low for m in _AUTH_MARKERS):
        return RunError(
            category=AUTH, cause_key="auth", status_code=status_int, retries=retries,
        )
    if any(m in low for m in _CONTEXT_LENGTH_MARKERS):
        return RunError(
            category=CONTEXT_LENGTH, cause_key="context_length",
            status_code=status_int, retries=retries,
        )
    if kind == "timeout":
        return RunError(
            category=UPSTREAM, cause_key="upstream_timeout",
            status_code=status_int, retries=retries,
        )
    if kind == "network":
        return RunError(
            category=UPSTREAM, cause_key="upstream_network", retries=retries,
        )
    if (
        bool(getattr(exc, "retryable", False))
        or status_int in _UPSTREAM_STATUS
        or (status_int is not None and 500 <= status_int < 600)
    ):
        return RunError(
            category=UPSTREAM, cause_key="upstream_http",
            status_code=status_int, retries=retries,
        )
    return RunError(
        category=GENERIC, cause_key="generic", status_code=status_int, retries=retries,
    )


def _detail_text(exc: BaseException) -> str:
    """技术详情正文 · Raw exception text made fence-safe.

    - 空异常文本 ⇒ 用异常类名（不让代码块空着）；
    - 过长 ⇒ 截断（完整文本在网关日志里）；
    - 文本里自带三个反引号（罕见）⇒ 用零宽空格拆开：否则围栏会被提前闭合。
    """
    detail = (str(exc) or "").strip() or type(exc).__name__
    if len(detail) > _DETAIL_MAX_CHARS:
        detail = detail[:_DETAIL_MAX_CHARS] + "…"
    return detail.replace("```", "``\u200b`")


def format_run_error_notice(exc: BaseException, locales: Any) -> str:
    """异常 → 给用户看的系统提示文本（⚠️ 样式 ＋ 围栏代码块）.

    Args:
        exc: 导致本回合失败的异常。
        locales: ``LocaleManager``（有 ``t(key, **kwargs)``）。

    Returns:
        多行文本：标题行（分类 + 状态码 + 重试次数 + 本轮已中止）＋ 一行处置建议
        ＋ 一行「技术详情：」＋ 围栏代码块（原始异常）。
    """
    info = classify_run_error(exc)
    cause = locales.t(f"error.turn_failed.cause.{info.cause_key}")
    suffix = ""
    if info.status_code is not None:
        suffix = locales.t("error.turn_failed.http_status", status=info.status_code)
    fill: dict[str, Any] = {"cause": cause, "status_suffix": suffix}
    if info.retries > 0:
        fill["retries"] = info.retries
        headline = locales.t("error.turn_failed.headline_retried", **fill)
    else:
        headline = locales.t("error.turn_failed.headline", **fill)
    hint = locales.t(f"error.turn_failed.hint.{info.category}")
    detail_header = locales.t("error.turn_failed.detail_header")
    return "\n".join([
        headline,
        f"- {hint}",
        f"- {detail_header}",
        "```",
        _detail_text(exc),
        "```",
    ])
