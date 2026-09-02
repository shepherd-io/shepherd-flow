"""Tests for ProviderRegistry and LLM adapter."""

from __future__ import annotations

import pytest

from shepherd.providers import Provider, ProviderRegistry


class TestProvider:
    def test_from_dict_minimal(self):
        p = Provider.from_dict("test", {"type": "openai_chat", "base_url": "http://x"})
        assert p.name == "test"
        assert p.type == "openai_chat"
        assert p.base_url == "http://x"
        assert p.api_key_env == ""  # default when missing


class TestProviderRegistry:
    def test_empty_registry(self):
        reg = ProviderRegistry({})
        assert len(reg) == 0
        assert reg.list_names() == []

    def test_single_provider(self):
        config = {"providers": {"deepseek": {"type": "anthropic", "base_url": "https://api.deepseek.com/anthropic"}}}
        reg = ProviderRegistry(config)
        assert len(reg) == 1
        assert "deepseek" in reg
        assert reg["deepseek"].type == "anthropic"

    def test_resolve_base_url(self):
        config = {"providers": {"ds": {"base_url": "https://x"}}}
        reg = ProviderRegistry(config)
        assert reg.resolve_base_url("ds") == "https://x"
        assert reg.resolve_base_url("missing", fallback="fb") == "fb"

    def test_resolve_api_style(self):
        config = {"providers": {"oai": {"type": "openai_chat"}}}
        reg = ProviderRegistry(config)
        assert reg.resolve_api_style("oai") == "openai_chat"
        assert reg.resolve_api_style("missing") == "anthropic"

    def test_resolve_api_key_env(self):
        config = {"providers": {"ds": {"api_key_env": "DS_KEY"}}}
        reg = ProviderRegistry(config)
        assert reg.resolve_api_key_env("ds") == "DS_KEY"

    def test_multiple_providers(self):
        config = {
            "providers": {
                "a": {"type": "anthropic", "base_url": "http://a"},
                "b": {"type": "openai_chat", "base_url": "http://b"},
            }
        }
        reg = ProviderRegistry(config)
        assert len(reg) == 2
        assert set(reg.list_names()) == {"a", "b"}

    def test_get_returns_none_for_missing(self):
        reg = ProviderRegistry({})
        assert reg.get("missing") is None
        assert reg.get("missing", "default") == "default"
