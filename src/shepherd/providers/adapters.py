"""Provider Adapter layer — per-model cache optimisation strategies.

Each adapter knows how to:
  - build_request()   — shape the HTTP request for its provider's API
  - send()            — execute the request and return the raw response dict
  - extract_cache_metrics() — pull cache-hit data from the response

Factory: ``get_adapter(provider_name, api_style)`` picks the right adapter.

Design: docs/design/llm-output-budget.md —— ``AdapterRequest.max_tokens`` 的默认值
单一真源 = ``config_loader.DEFAULT_CONFIG``（不在此处再硬编码一个数字）。
"""

from __future__ import annotations

import hashlib
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

import httpx

# 输出预算兜底 = config_loader 的内置默认（单一真源）· Output-budget fallback,
# single-sourced from config_loader. 生产路径上这个值由调用方按配置传入
# （``model.max_tokens``）；这里的默认值只服务「调用方没给」的兜底。
from ..config_loader import DEFAULT_MAX_TOKENS

# ── adapter request / response shapes ──────────────────


@dataclass
class AdapterRequest:
    """Canonical request shape passed to every adapter."""

    model: str
    system: str  # full system prompt text
    messages: list[dict[str, Any]]
    tools: Optional[list[dict[str, Any]]] = None
    max_tokens: int = DEFAULT_MAX_TOKENS


@dataclass
class AdapterResponse:
    """Canonical response shape returned by every adapter."""

    content: str
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    raw: dict[str, Any] = field(default_factory=dict)


# ── base adapter ──────────────────────────────────────


class ProviderAdapter(ABC):
    """Abstract adapter that maps canonical requests to a provider's native API."""

    def __init__(self, base_url: str, api_key: str):
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key

    @abstractmethod
    async def send(self, request: AdapterRequest) -> AdapterResponse:
        """Send the request and return a canonical response."""

    def extract_cache_metrics(self, response: AdapterResponse) -> dict[str, Any]:
        """Return a dict of cache-related metrics from the raw response.

        Keys vary by provider.  Default: empty dict (no cache data).
        """
        return {}


# ── OpenAI-compatible base — shared Chat Completions protocol ──


class OpenAICompatibleAdapter(ProviderAdapter):
    """Shared implementation for OpenAI Chat Completions–compatible providers.

    DeepSeek / OpenAI speak the same protocol: normalize messages → build the
    payload → POST ``/chat/completions`` → parse the OpenAI-shaped response.
    Only the system block attachment and cache-metric extraction differ, so the
    common send() lives here once instead of being copy-pasted per provider
    (历史重复清理 · dedup refactor).
    """

    #: Path appended to ``base_url`` for chat completions.
    chat_url_path = "/chat/completions"

    def build_system_messages(self, system: str) -> list[dict[str, Any]]:
        """System messages for this provider (override to add cache markers)."""
        return [{"role": "system", "content": system}]

    async def send(self, request: AdapterRequest) -> AdapterResponse:
        url = f"{self.base_url}{self.chat_url_path}"
        msgs: list[dict[str, Any]] = []

        if request.system:
            msgs.extend(self.build_system_messages(request.system))
        msgs.extend(_plain_messages(request.messages))

        payload: dict[str, Any] = {
            "model": request.model,
            "messages": msgs,
            "max_tokens": request.max_tokens,
        }

        if request.tools:
            payload["tools"] = _function_tools(request.tools)

        data = await _post_json(url, self.api_key, payload)
        return _parse_openai_chat_response(data)


# ── DeepSeek Adapter — byte-stable prefix cache ───────


class DeepSeekAdapter(OpenAICompatibleAdapter):
    """Adapter for DeepSeek's OpenAI-compatible Chat Completions API.

    DeepSeek uses **byte-stable prefix caching**: as long as the leading messages
    (system + early turns) are byte-for-byte identical to the previous request,
    those tokens are served from cache and billed at a discount.

    Strategy:
      - Keep ``system`` and ``tools`` frozen across a session.
      - Append conversation turns without modifying earlier messages.
      - Extract ``prompt_cache_hit_tokens`` / ``prompt_cache_miss_tokens``
        from the ``usage`` block.
    """

    def extract_cache_metrics(self, response: AdapterResponse) -> dict[str, Any]:
        usage = response.raw.get("usage", {})
        return {
            "prompt_cache_hit_tokens": usage.get("prompt_cache_hit_tokens", 0),
            "prompt_cache_miss_tokens": usage.get("prompt_cache_miss_tokens", 0),
            "prompt_tokens": usage.get("prompt_tokens", 0),
            "completion_tokens": usage.get("completion_tokens", 0),
        }


# ── OpenAI Adapter — Prompt Caching API ──────────────


class OpenAIAdapter(OpenAICompatibleAdapter):
    """Adapter for OpenAI's Chat Completions API with Prompt Caching.

    OpenAI supports explicit ``prompt caching`` by marking cache breakpoints.
    System messages and early turns can be frozen, and later turns appended.

    Strategy:
      - System message gets ``cache_control: {"type": "ephemeral"}``.
      - Static tool definitions are cached similarly.
      - Extract ``cached_tokens`` from ``usage.prompt_tokens_details``.
    """

    def build_system_messages(self, system: str) -> list[dict[str, Any]]:
        return [{
            "role": "system",
            "content": [{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}],
        }]

    def extract_cache_metrics(self, response: AdapterResponse) -> dict[str, Any]:
        usage = response.raw.get("usage", {})
        details = usage.get("prompt_tokens_details", {})
        return {
            "cached_tokens": details.get("cached_tokens", 0),
            "prompt_tokens": usage.get("prompt_tokens", 0),
            "completion_tokens": usage.get("completion_tokens", 0),
        }


# ── Anthropic Adapter — cache_control marker ─────────


class AnthropicAdapter(ProviderAdapter):
    """Adapter for Anthropic's Messages API with ``cache_control``.

    Anthropic supports ``cache_control: {\"type\": \"ephemeral\"}`` markers
    on content blocks within messages.

    Strategy:
      - System prompt gets a cache_control marker.
      - Extract ``cache_creation_input_tokens`` and ``cache_read_input_tokens``
        from the ``usage`` block.
    """

    async def send(self, request: AdapterRequest) -> AdapterResponse:
        url = f"{self.base_url}/v1/messages"

        # Build messages with cache_control on the last system text block
        payload: dict[str, Any] = {
            "model": request.model,
            "messages": request.messages,
            "max_tokens": request.max_tokens,
        }

        if request.system:
            payload["system"] = [
                {
                    "type": "text",
                    "text": request.system,
                    "cache_control": {"type": "ephemeral"},
                }
            ]

        if request.tools:
            payload["tools"] = request.tools

        data = await _post_json(url, self.api_key, payload)

        text_parts: list[str] = []
        tool_calls: list[dict[str, Any]] = []
        for block in data.get("content", []):
            if block.get("type") == "text":
                text_parts.append(block.get("text", ""))
            elif block.get("type") == "tool_use":
                tool_calls.append({
                    "id": block["id"],
                    "name": block["name"],
                    "input": block["input"],
                })

        return AdapterResponse(
            content="\n".join(text_parts),
            tool_calls=tool_calls,
            raw=data,
        )

    def extract_cache_metrics(self, response: AdapterResponse) -> dict[str, Any]:
        usage = response.raw.get("usage", {})
        return {
            "cache_creation_input_tokens": usage.get("cache_creation_input_tokens", 0),
            "cache_read_input_tokens": usage.get("cache_read_input_tokens", 0),
            "input_tokens": usage.get("input_tokens", 0),
            "output_tokens": usage.get("output_tokens", 0),
        }


# ── Generic Adapter — no cache, standard behaviour ───


class GenericAdapter(ProviderAdapter):
    """Fallback adapter that makes no cache-specific optimisations.

    Delegates to the Anthropic-style endpoint by default (works for most
    OpenAI-compatible providers that expose both styles).
    """

    def __init__(self, base_url: str, api_key: str, api_style: str = "anthropic"):
        super().__init__(base_url, api_key)
        self.api_style = api_style

    async def send(self, request: AdapterRequest) -> AdapterResponse:
        if self.api_style == "openai_chat":
            # reuse OpenAI adapter's send logic
            oai = OpenAIAdapter(self.base_url, self.api_key)
            return await oai.send(request)

        # Default: Anthropic-style
        ant = AnthropicAdapter(self.base_url, self.api_key)
        return await ant.send(request)

    def extract_cache_metrics(self, response: AdapterResponse) -> dict[str, Any]:
        return {}


# ── adapter factory ──────────────────────────────────


def get_adapter(
    provider_name: str, api_style: str, base_url: str, api_key: str
) -> ProviderAdapter:
    """Return the best adapter for *provider_name*.

    Mapping:
      - deepseek  → DeepSeekAdapter (byte-stable prefix cache)
      - openai    → OpenAIAdapter   (prompt caching API)
      - anthropic → AnthropicAdapter (cache_control markers)
      - <other>   → GenericAdapter   (no cache)

    Args:
        provider_name: Lowercase provider identifier (e.g. ``"deepseek"``).
        api_style: ``"anthropic"`` or ``"openai_chat"``.
        base_url: Provider's root URL.
        api_key: Resolved API key.
    """
    name = provider_name.lower()
    if name == "deepseek":
        return DeepSeekAdapter(base_url, api_key)
    if name == "openai":
        return OpenAIAdapter(base_url, api_key)
    if name == "anthropic":
        return AnthropicAdapter(base_url, api_key)
    return GenericAdapter(base_url, api_key, api_style)


# ── internal helpers ─────────────────────────────────


def _plain_messages(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Flatten OpenAI-style multi-part content into plain-string messages.

    OpenAI-compatible adapters (DeepSeek / OpenAI) differ only in how the
    system block is attached; user/assistant turn normalization is identical.
    Single implementation (历史重复清理 · dedup refactor).
    """
    out: list[dict[str, Any]] = []
    for m in messages:
        role = m.get("role", "user")
        content = m.get("content", "")
        if isinstance(content, list):
            text = " ".join(
                b.get("text", "")
                for b in content
                if isinstance(b, dict) and b.get("type") == "text"
            )
        else:
            text = str(content)
        out.append({"role": role, "content": text})
    return out


def _function_tools(tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Map canonical tool descriptors to OpenAI function-calling schema.

    Shared by OpenAI-compatible adapters (历史重复清理 · dedup refactor).
    """
    return [
        {
            "type": "function",
            "function": {
                "name": t["name"],
                "description": t.get("description", ""),
                "parameters": t.get("input_schema", {}),
            },
        }
        for t in tools
    ]


async def _post_json(url: str, api_key: str, payload: dict[str, Any]) -> dict[str, Any]:
    """POST JSON to *url* with Bearer auth, return parsed response."""
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    async with httpx.AsyncClient(timeout=httpx.Timeout(60.0)) as client:
        resp = await client.post(url, json=payload, headers=headers)
        resp.raise_for_status()
        return resp.json()


def _parse_openai_chat_response(data: dict[str, Any]) -> AdapterResponse:
    """Parse an OpenAI Chat Completions response into a canonical AdapterResponse."""
    choice = data["choices"][0]
    msg = choice.get("message", {})
    content = msg.get("content") or ""

    tool_calls: list[dict[str, Any]] = []
    for tc in msg.get("tool_calls", []):
        fn = tc.get("function", {})
        try:
            import json
            args = json.loads(fn.get("arguments", "{}"))
        except Exception:
            args = {}
        tool_calls.append({
            "id": tc.get("id", ""),
            "name": fn.get("name", ""),
            "input": args,
        })

    return AdapterResponse(content=content, tool_calls=tool_calls, raw=data)
