"""LLM adapter — Anthropic Messages + OpenAI Chat Completions."""

from __future__ import annotations
import json
import os
from pathlib import Path
from typing import Any
import httpx, yaml

from ..profiles import load_profile, list_profiles as _list_profile_names
from ..providers import ProviderRegistry


def _load_config() -> dict[str, Any]:
    config_path = Path("config.yaml")
    if not config_path.exists():
        return {}
    with open(config_path) as f:
        return yaml.safe_load(f)


class LLMError(Exception):
    """Raised when an LLM API call fails."""


class LLM:
    """Thin client for both Anthropic Messages and OpenAI Chat Completions.

    Construct via :meth:`LLM.from_config` (the preferred factory) or directly.
    """

    def __init__(
        self,
        model: str,
        base_url: str,
        api_key: str,
        api_style: str = "anthropic",
    ):
        self.model = model
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.api_style = api_style

    @classmethod
    def from_config(cls, profile=None):
        """Create an LLM client from ``config.yaml`` and environment.

        When *profile* is given the matching profile section is loaded,
        provider configuration is resolved from the ``providers`` registry
        (if present), and API keys are read from the environment variable
        specified by the provider (``api_key_env``).

        Without *profile*, the top-level ``model`` / ``base_url`` keys are
        used and the key comes from ``SHEPHERD_API_KEY`` (legacy mode).
        """
        config = _load_config()
        registry = ProviderRegistry(config)
        api_key = os.environ.get("SHEPHERD_API_KEY", "")

        if profile is not None:
            p = load_profile(profile, config)

            # Try provider registry first for API key env var
            api_key_env = registry.resolve_api_key_env(
                p.provider, fallback=f"{p.provider.upper()}_API_KEY"
            )
            pk = os.environ.get(api_key_env, "")
            if pk:
                api_key = pk

            return cls(p.model, p.base_url, api_key, p.api_style)

        if not api_key:
            raise LLMError("SHEPHERD_API_KEY not set")
        return cls(config["model"], config["base_url"], api_key)

    @classmethod
    def from_merged_config(cls, config: dict, profile_id: str | None = None):
        """Create an LLM client from a merged profile config dict.

        Uses the config produced by ``config_loader.load_profile_config()``,
        which merges ``defaults.yaml`` + ``~/.shepherd/profiles/<id>/profile.yaml``
        according to the override rules (profile overrides same-name keys).

        Resolution order for ``base_url``:
        1. Profile override (``config.model.base_url`` — takes precedence)
        2. Provider registry (``config.providers.<provider>.base_url``)
        3. Defaults fallback (inherited from defaults.yaml if profile omits it)
        """
        model_section: dict = config.get("model", {})
        model = model_section.get("default", "")
        api_key_env = model_section.get("api_key_env", "SHEPHERD_API_KEY")
        api_key = os.environ.get(api_key_env, "")

        # Resolve base_url: profile override → provider registry → defaults
        provider_name = model_section.get("provider", "")
        registry = ProviderRegistry(config)
        provider_base = registry.resolve_base_url(provider_name)
        profile_base = model_section.get("base_url", "")
        # Provider takes precedence over defaults (which is the profile_base
        # when the profile doesn't explicitly override it), but profile
        # override wins over both.
        base_url = profile_base or provider_base

        if not model:
            raise LLMError(
                f"No model.default in merged config"
                + (f" for profile '{profile_id}'" if profile_id else "")
            )
        if not base_url:
            raise LLMError(
                f"No model.base_url in merged config"
                + (f" for profile '{profile_id}'" if profile_id else "")
            )
        if not api_key:
            raise LLMError(
                f"API key not found: env var {api_key_env} is not set"
            )

        api_style = registry.resolve_api_style(provider_name, fallback="anthropic")
        return cls(model, base_url, api_key, api_style)

    @classmethod
    def list_profiles(cls):
        return _list_profile_names(_load_config())

    async def chat(self, messages, tools=None, system=None, model=None):
        """Send a chat turn.

        ``model`` 为**可选覆盖**（缺省 ``None`` ⇒ 用本实例的 ``self.model``，
        行为逐字不变）。用途：结构化抽取类调用（记忆闸门 / 复盘）可指向更便宜的
        模型，而不影响主流程——
        见 ``gateway/imprint_async.py::imprint_config``。
        """
        if self.api_style == "openai_chat":
            return await self._chat_openai(messages, tools, system, model)
        return await self._chat_anthropic(messages, tools, system, model)

    async def _chat_anthropic(self, messages, tools, system, model=None):
        url = f"{self.base_url}/v1/messages"
        payload = {"model": model or self.model, "messages": messages, "max_tokens": 4096}
        if system:
            payload["system"] = system
        if tools:
            payload["tools"] = tools
        data = await self._post(url, payload)
        text_parts, tool_calls = [], []
        for block in data.get("content", []):
            if block.get("type") == "text":
                text_parts.append(block.get("text", ""))
            elif block.get("type") == "tool_use":
                tool_calls.append(
                    {"id": block["id"], "name": block["name"], "input": block["input"]}
                )
        usage = data.get("usage", {})
        return {
            "content": "\n".join(text_parts),
            "tool_calls": tool_calls,
            "usage": {
                "input_tokens": usage.get("input_tokens", 0),
                "output_tokens": usage.get("output_tokens", 0),
            },
        }

    async def _chat_openai(self, messages, tools, system, model=None):
        url = f"{self.base_url}/chat/completions"
        msgs = []
        if system:
            msgs.append({"role": "system", "content": system})
        for m in messages:
            role = m.get("role", "user")
            content = m.get("content", "")
            if isinstance(content, list):
                text = " ".join(
                    b.get("text", "") for b in content if b.get("type") == "text"
                )
            else:
                text = str(content)
            msgs.append({"role": role, "content": text})
        payload = {"model": model or self.model, "messages": msgs, "max_tokens": 4096}
        if tools:
            payload["tools"] = [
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
        data = await self._post(url, payload)
        choice = data["choices"][0]
        msg = choice.get("message", {})
        content = msg.get("content", "") or ""
        tool_calls = []
        for tc in msg.get("tool_calls", []):
            f = tc.get("function", {})
            try:
                args = json.loads(f.get("arguments", "{}"))
            except Exception:
                args = {}
            tool_calls.append(
                {"id": tc.get("id", ""), "name": f.get("name", ""), "input": args}
            )
        usage = data.get("usage", {})
        return {
            "content": content,
            "tool_calls": tool_calls,
            "usage": {
                "input_tokens": usage.get("prompt_tokens", 0),
                "output_tokens": usage.get("completion_tokens", 0),
            },
        }

    async def _post(self, url, payload):
        h = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }
        async with httpx.AsyncClient(timeout=httpx.Timeout(60.0)) as c:
            try:
                r = await c.post(url, json=payload, headers=h)
                r.raise_for_status()
                return r.json()
            except httpx.TimeoutException:
                raise LLMError(f"Timeout: {url}")
            except httpx.HTTPStatusError as e:
                raise LLMError(f"API {e.response.status_code}: {e.response.text[:200]}")
            except httpx.RequestError as e:
                raise LLMError(f"Network: {e}")
