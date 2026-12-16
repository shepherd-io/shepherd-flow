"""Fetch a web page and return its content as plain text."""

from __future__ import annotations

from .tool_policy import CLASS_READ, RISK_READ_ONLY, declare

from typing import Any

import httpx

from .concurrency import web_search_is_concurrency_safe


async def _handler(url: str, timeout: int = 15) -> str:
    """Fetch the content of *url* as plain text with a configurable timeout.

    Follows redirects and returns the response body (truncated to 50000
    characters).  Non-HTML content types are returned as-is.
    """
    try:
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(timeout),
            follow_redirects=True,
            headers={"User-Agent": "Shepherd/0.1"},
        ) as client:
            resp = await client.get(url)
            resp.raise_for_status()

        content_type = resp.headers.get("content-type", "")
        text = resp.text

        # Attempt to strip HTML tags for plain-text readability.
        if "text/html" in content_type or "<html" in text[:500].lower():
            import re as _re

            text = _re.sub(r"<style[^>]*>.*?</style>", "", text, flags=_re.DOTALL | _re.IGNORECASE)
            text = _re.sub(r"<script[^>]*>.*?</script>", "", text, flags=_re.DOTALL | _re.IGNORECASE)
            text = _re.sub(r"<[^>]+>", " ", text)
            text = _re.sub(r"\\s+", " ", text).strip()

        max_len = 50000
        if len(text) > max_len:
            text = text[:max_len] + f"\n\n[truncated from {len(text)} characters]"

        return text or "(empty response)"

    except httpx.TimeoutException:
        return f"Error: request timed out after {timeout}s for URL: {url}"
    except httpx.HTTPStatusError as exc:
        return f"Error: HTTP {exc.response.status_code} fetching {url}"
    except httpx.RequestError as exc:
        return f"Error: network request failed for {url}: {exc}"
    except Exception as exc:
        return f"Error fetching {url}: {exc}"


web_search: dict[str, Any] = {
    "name": "web_search",
    # ── 动作级策略（工具 × 动作 · docs/design/tool-system.md §5.2）───────
    # 单动作 · 联网读：只读、汇总回合可用。
    "policy": declare(
        tool="web_search",
        sole={"risk": RISK_READ_ONLY, "summary_turn": True, "class": CLASS_READ},
    ),
    "description": (
        "Fetch the content of a web page URL and return it as plain text. "
        "HTML pages are stripped of tags for readability. "
        "Results are truncated at 50000 characters. "
        "Use this to read documentation, API references, or any public web page."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "url": {
                "type": "string",
                "description": "The full URL to fetch (e.g. https://example.com/page).",
            },
            "timeout": {
                "type": "integer",
                "description": "Request timeout in seconds (default: 15).",
            },
        },
        "required": ["url"],
    },
    "handler": _handler,
    # 并发安全分类器（可选声明 · docs/design/tool-call-scheduling.md）
    "is_concurrency_safe": web_search_is_concurrency_safe,
}
