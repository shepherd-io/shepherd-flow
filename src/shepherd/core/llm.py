"""LLM adapter — Anthropic Messages + OpenAI Chat Completions.

Design: docs/design/llm-output-budget.md —— 输出预算（``max_tokens``）从配置取
（未配置 ⇒ 兜底 4096，默认行为逐字不变），并解析出 ``finish_reason`` 与思考长度
供上层「截断分流」使用。
"""

from __future__ import annotations
import json
import os
from pathlib import Path
from typing import Any
import httpx, yaml

from ..config_loader import DEFAULT_MAX_TOKENS
from ..profiles import load_profile, list_profiles as _list_profile_names
from ..providers import ProviderRegistry

# 输出预算兜底（配置未给 ``model.max_tokens`` 时用）· Fallback output budget.
# 从 :mod:`shepherd.config_loader` 取（唯一真源 = ``DEFAULT_CONFIG``）——正常路径
# 的值来自**合并后的配置**（``from_merged_config``），这里只是最后一道兜底。

#: 统一的「输出被上限截断」判据值 · Normalised finish reason for output-cap truncation.
#: 两家 API 词汇不同 —— Anthropic Messages 用 ``stop_reason="max_tokens"``，
#: OpenAI Chat Completions 用 ``finish_reason="length"``。解析层统一归一为
#: ``"length"``：调用方（``core/loop.py`` 的截断分流）只需认一个值，不必同时
#: 记住两套词汇（真实样本：DeepSeek 的 Anthropic 兼容端点实测返回
#: ``stop_reason="max_tokens"``，见 tests/test_llm_truncation.py）。
FINISH_LENGTH = "length"

#: ``stop_reason`` / ``finish_reason`` 归一表 · Normalisation table.
_FINISH_ALIASES = {"max_tokens": FINISH_LENGTH}

#: 思考块类型（Anthropic 协议）· Reasoning block types in the Messages API.
_REASONING_BLOCK_TYPES = ("thinking", "redacted_thinking")


def normalise_finish_reason(raw: Any) -> str:
    """归一化 finish / stop reason · Normalise a provider finish reason.

    只做**跨协议对齐**（``max_tokens`` → :data:`FINISH_LENGTH`），其余值原样返回
    —— 保留提供方原词（``end_turn`` / ``tool_calls`` …）比编造一个统一词更有
    诊断价值；调用方只依赖 ``"length"`` 这一个**约定值**。
    """
    value = str(raw or "").strip()
    if not value:
        return ""
    return _FINISH_ALIASES.get(value, value)


def _coerce_max_tokens(raw: Any, fallback: int = DEFAULT_MAX_TOKENS) -> int:
    """把配置里的 ``max_tokens`` 收敛成正整数 · Coerce the configured budget.

    非法值（缺省 / 非数字 / ≤ 0）一律回退 —— 输出预算绝不允许是 0 或负数
    （那会让每次调用都必然截断）。
    """
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return fallback
    return value if value > 0 else fallback


def _reasoning_len_anthropic(blocks: Any) -> int:
    """思考块合计长度（Anthropic 协议）· Total length of reasoning blocks."""
    total = 0
    for block in blocks or []:
        if not isinstance(block, dict):
            continue
        if block.get("type") not in _REASONING_BLOCK_TYPES:
            continue
        # ``thinking`` 是正文；``redacted_thinking`` 只有加密载荷 ``data``
        # （不可读，但**可计数** —— 至少要能看出「预算被思考吃了」）。
        body = block.get("thinking")
        if body is None:
            body = block.get("data")
        total += len(str(body or ""))
    return total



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
        max_tokens: int = DEFAULT_MAX_TOKENS,
    ):
        self.model = model
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.api_style = api_style
        #: 单次调用的输出预算 · Output budget per call.
        #: 默认值 = 历史硬编码值（4096）⇒ 未配置时行为逐字不变；
        #: profile 写 ``model.max_tokens`` 即生效（见 from_merged_config）。
        self.max_tokens = _coerce_max_tokens(max_tokens)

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
        # 输出预算：配置优先（``model.max_tokens``），未配置 ⇒ 兜底 4096
        # ⇒ 默认值与改动前**逐字相同**（向后兼容，见设计「默认值不动」）。
        max_tokens = _coerce_max_tokens(model_section.get("max_tokens"))
        return cls(model, base_url, api_key, api_style, max_tokens)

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
        payload = {
            "model": model or self.model,
            "messages": messages,
            "max_tokens": self.max_tokens,
        }
        if system:
            payload["system"] = system
        if tools:
            payload["tools"] = tools
        data = await self._post(url, payload)
        text_parts, tool_calls = [], []
        for block in data.get("content", []):
            # 思考块（type="thinking"）**不进 content** —— 那是模型的内部推理，
            # 不是给用户的答复；但它的长度必须被**计数**（见 reasoning_len），
            # 否则「预算被思考吃满 ⇒ 答案区为空」会被误读成「模型返回为空」。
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
            # 可观测性字段（缺省 "" / 0）· Observability fields.
            "finish_reason": normalise_finish_reason(data.get("stop_reason")),
            "reasoning_len": _reasoning_len_anthropic(data.get("content")),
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
        payload = {
            "model": model or self.model,
            "messages": msgs,
            "max_tokens": self.max_tokens,
        }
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
            # 可观测性字段（缺省 "" / 0）· Observability fields.
            "finish_reason": normalise_finish_reason(choice.get("finish_reason")),
            # DeepSeek 走 OpenAI 协议时思考在 ``reasoning_content``（有的网关
            # 叫 ``reasoning``）；取到哪个算哪个，取不到就是 0。
            "reasoning_len": len(
                str(msg.get("reasoning_content") or msg.get("reasoning") or "")
            ),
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
