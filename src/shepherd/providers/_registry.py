"""Provider registry — centralized provider configuration.

Provides a :class:`Provider` dataclass and :class:`ProviderRegistry` so that
base URLs, auth, and API style can be configured in one place (the
``providers`` section of ``config.yaml``) and referenced by name from
profiles.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any


@dataclass
class Provider:
    """A model provider with base URL, API style, and authentication.

    Attributes:
        name: Provider identifier (e.g. ``"deepseek"``, ``"doubao"``).
        type: API style — ``"anthropic"`` or ``"openai_chat"``.
        base_url: Root URL for the provider's API.
        api_key_env: Environment variable that holds the API key.
        api_key: Resolved API key value (read from *api_key_env* at init).
    """

    name: str
    type: str  # anthropic | openai_chat
    base_url: str
    api_key_env: str
    api_key: str = ""

    @classmethod
    def from_dict(cls, name: str, data: dict[str, Any]) -> Provider:
        """Build a Provider from a config dictionary entry."""
        api_key_env = data.get("api_key_env", "")
        key = os.environ.get(api_key_env, "")
        return cls(
            name=name,
            type=data.get("type", "anthropic"),
            base_url=data.get("base_url", ""),
            api_key_env=api_key_env,
            api_key=key,
        )


class ProviderRegistry:
    """Registry of :class:`Provider` objects loaded from config.

    Usage::

        registry = ProviderRegistry(config)
        provider = registry["deepseek"]
        print(provider.base_url, provider.api_key)
    """

    def __init__(self, config: dict[str, Any]) -> None:
        providers_cfg: dict[str, Any] = config.get("providers", {})
        self._providers: dict[str, Provider] = {}
        for name, data in providers_cfg.items():
            self._providers[name] = Provider.from_dict(name, data)

    # ---- dict-like access -------------------------------------------------

    def __getitem__(self, name: str) -> Provider:
        return self._providers[name]

    def get(self, name: str, default: Any = None) -> Provider | None:
        """Return the :class:`Provider` for *name*, or *default*."""
        return self._providers.get(name, default)

    def __contains__(self, name: str) -> bool:
        return name in self._providers

    # ---- resolution helpers ----------------------------------------------

    def resolve_base_url(
        self, provider_name: str, fallback: str = ""
    ) -> str:
        """Resolve *provider_name* to a base URL, falling back to *fallback*."""
        p = self.get(provider_name)
        return p.base_url if p else fallback

    def resolve_api_style(
        self, provider_name: str, fallback: str = "anthropic"
    ) -> str:
        """Resolve *provider_name* to an API style."""
        p = self.get(provider_name)
        return p.type if p else fallback

    def resolve_api_key_env(
        self, provider_name: str, fallback: str = ""
    ) -> str:
        """Return the ``api_key_env`` for *provider_name*."""
        p = self.get(provider_name)
        return p.api_key_env if p else fallback

    def resolve_api_key(self, provider_name: str) -> str:
        """Return the resolved API key for *provider_name*."""
        p = self.get(provider_name)
        return p.api_key if p else ""

    def list_names(self) -> list[str]:
        """List all registered provider names."""
        return list(self._providers.keys())

    def __len__(self) -> int:
        return len(self._providers)

    def __repr__(self) -> str:
        return f"ProviderRegistry({list(self._providers.keys())})"
