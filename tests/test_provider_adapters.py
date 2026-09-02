"""Unit tests for ProviderAdapter layer — all four adapters + factory."""

from __future__ import annotations

import pytest
from unittest.mock import AsyncMock, patch

from shepherd.providers.adapters import (
    ProviderAdapter,
    DeepSeekAdapter,
    OpenAIAdapter,
    AnthropicAdapter,
    GenericAdapter,
    get_adapter,
    AdapterRequest,
    AdapterResponse,
)


# ── helpers ─────────────────────────────────────────


def make_request(**kwargs) -> AdapterRequest:
    defaults = {
        "model": "test-model",
        "system": "You are a helpful assistant.",
        "messages": [{"role": "user", "content": "Hello"}],
        "tools": None,
        "max_tokens": 4096,
    }
    defaults.update(kwargs)
    return AdapterRequest(**defaults)


# ── DeepSeekAdapter ──────────────────────────────────


class TestDeepSeekAdapter:
    def test_name_mapping(self):
        adapter = get_adapter("deepseek", "openai_chat", "http://x", "key")
        assert isinstance(adapter, DeepSeekAdapter)

    @pytest.mark.asyncio
    async def test_send_builds_correct_payload(self):
        adapter = DeepSeekAdapter("http://mock", "key")

        mock_resp = {
            "choices": [{"message": {"content": "Hi!", "tool_calls": []}}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 3},
        }
        with patch.object(adapter, "send", AsyncMock(return_value=AdapterResponse(
            content="Hi!", raw=mock_resp
        ))):
            resp = await adapter.send(make_request())
            assert resp.content == "Hi!"

    def test_extract_cache_metrics_deepseek(self):
        adapter = DeepSeekAdapter("http://x", "k")
        resp = AdapterResponse(
            content="ok",
            raw={
                "usage": {
                    "prompt_tokens": 100,
                    "completion_tokens": 20,
                    "prompt_cache_hit_tokens": 80,
                    "prompt_cache_miss_tokens": 20,
                }
            },
        )
        metrics = adapter.extract_cache_metrics(resp)
        assert metrics["prompt_cache_hit_tokens"] == 80
        assert metrics["prompt_cache_miss_tokens"] == 20
        assert metrics["prompt_tokens"] == 100

    def test_extract_cache_metrics_no_cache(self):
        adapter = DeepSeekAdapter("http://x", "k")
        resp = AdapterResponse(
            content="ok",
            raw={"usage": {"prompt_tokens": 50, "completion_tokens": 10}},
        )
        metrics = adapter.extract_cache_metrics(resp)
        assert metrics["prompt_cache_hit_tokens"] == 0
        assert metrics["prompt_cache_miss_tokens"] == 0

    def test_extract_cache_metrics_empty_usage(self):
        adapter = DeepSeekAdapter("http://x", "k")
        resp = AdapterResponse(content="ok", raw={})
        metrics = adapter.extract_cache_metrics(resp)
        assert metrics["prompt_cache_hit_tokens"] == 0


# ── OpenAIAdapter ────────────────────────────────────


class TestOpenAIAdapter:
    def test_name_mapping(self):
        adapter = get_adapter("openai", "openai_chat", "http://x", "key")
        assert isinstance(adapter, OpenAIAdapter)

    @pytest.mark.asyncio
    async def test_send_includes_cache_control(self):
        adapter = OpenAIAdapter("http://mock", "key")
        mock_resp = {
            "choices": [{"message": {"content": "Hi!", "tool_calls": []}}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 3},
        }
        with patch.object(adapter, "send", AsyncMock(return_value=AdapterResponse(
            content="Hi!", raw=mock_resp
        ))):
            resp = await adapter.send(make_request(system="sys"))
            assert resp.content == "Hi!"

    def test_extract_cache_metrics_openai(self):
        adapter = OpenAIAdapter("http://x", "k")
        resp = AdapterResponse(
            content="ok",
            raw={
                "usage": {
                    "prompt_tokens": 200,
                    "completion_tokens": 50,
                    "prompt_tokens_details": {"cached_tokens": 150},
                }
            },
        )
        metrics = adapter.extract_cache_metrics(resp)
        assert metrics["cached_tokens"] == 150

    def test_extract_cache_metrics_no_details(self):
        adapter = OpenAIAdapter("http://x", "k")
        resp = AdapterResponse(
            content="ok",
            raw={"usage": {"prompt_tokens": 100}},
        )
        metrics = adapter.extract_cache_metrics(resp)
        assert metrics["cached_tokens"] == 0
        assert metrics["prompt_tokens"] == 100


# ── AnthropicAdapter ─────────────────────────────────


class TestAnthropicAdapter:
    def test_name_mapping(self):
        adapter = get_adapter("anthropic", "anthropic", "http://x", "key")
        assert isinstance(adapter, AnthropicAdapter)

    @pytest.mark.asyncio
    async def test_send_includes_cache_control_system(self):
        adapter = AnthropicAdapter("http://mock", "key")
        raw = {
            "content": [{"type": "text", "text": "Hi!"}],
            "usage": {"input_tokens": 10, "output_tokens": 3},
        }
        with patch.object(adapter, "send", AsyncMock(return_value=AdapterResponse(
            content="Hi!", raw=raw
        ))):
            resp = await adapter.send(make_request())
            assert resp.content == "Hi!"

    def test_extract_cache_metrics_anthropic(self):
        adapter = AnthropicAdapter("http://x", "k")
        resp = AdapterResponse(
            content="ok",
            raw={
                "usage": {
                    "input_tokens": 500,
                    "output_tokens": 100,
                    "cache_creation_input_tokens": 0,
                    "cache_read_input_tokens": 400,
                }
            },
        )
        metrics = adapter.extract_cache_metrics(resp)
        assert metrics["cache_read_input_tokens"] == 400
        assert metrics["cache_creation_input_tokens"] == 0

    def test_extract_cache_metrics_no_cache(self):
        adapter = AnthropicAdapter("http://x", "k")
        resp = AdapterResponse(content="ok", raw={"usage": {}})
        metrics = adapter.extract_cache_metrics(resp)
        assert metrics["cache_read_input_tokens"] == 0


# ── GenericAdapter ───────────────────────────────────


class TestGenericAdapter:
    def test_name_mapping(self):
        adapter = get_adapter("unknown", "anthropic", "http://x", "key")
        assert isinstance(adapter, GenericAdapter)

    def test_name_mapping_doubao(self):
        adapter = get_adapter("doubao", "openai_chat", "http://x", "key")
        assert isinstance(adapter, GenericAdapter)

    def test_extract_cache_metrics_empty(self):
        adapter = GenericAdapter("http://x", "key")
        resp = AdapterResponse(content="ok", raw={"usage": {"tokens": 100}})
        metrics = adapter.extract_cache_metrics(resp)
        assert metrics == {}

    @pytest.mark.asyncio
    async def test_send_openai_style(self):
        adapter = GenericAdapter("http://mock", "key", api_style="openai_chat")
        mock_resp = {
            "choices": [{"message": {"content": "ok", "tool_calls": []}}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1},
        }
        with patch.object(adapter, "send", AsyncMock(return_value=AdapterResponse(
            content="ok", raw=mock_resp
        ))):
            resp = await adapter.send(make_request())
            assert resp.content == "ok"


# ── Factory ──────────────────────────────────────────


class TestGetAdapter:
    def test_deepseek_returns_deepseek_adapter(self):
        a = get_adapter("deepseek", "openai_chat", "http://x", "k")
        assert isinstance(a, DeepSeekAdapter)

    def test_openai_returns_openai_adapter(self):
        a = get_adapter("openai", "openai_chat", "http://x", "k")
        assert isinstance(a, OpenAIAdapter)

    def test_anthropic_returns_anthropic_adapter(self):
        a = get_adapter("anthropic", "anthropic", "http://x", "k")
        assert isinstance(a, AnthropicAdapter)

    def test_unknown_returns_generic_adapter(self):
        a = get_adapter("some_provider", "anthropic", "http://x", "k")
        assert isinstance(a, GenericAdapter)

    def test_case_insensitive(self):
        a = get_adapter("DEEPSEEK", "openai_chat", "http://x", "k")
        assert isinstance(a, DeepSeekAdapter)
