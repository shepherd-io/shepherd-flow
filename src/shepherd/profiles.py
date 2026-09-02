"""Profile system — named presets for model, provider, and runtime settings.

Profiles can reference a provider by name (when a ``providers`` section is
present in config) or supply ``base_url`` / ``api_style`` directly for
backward compatibility.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .providers import ProviderRegistry


@dataclass
class Profile:
    """A named configuration preset that bundles model, provider, and
    optional runtime overrides such as max_turns, tools, or skills."""

    name: str
    model: str
    provider: str
    base_url: str
    api_style: str = "anthropic"
    max_turns: int | None = None
    tools: list[str] | None = None
    skills: list[str] | None = None


def load_profile(name: str, config: dict[str, Any]) -> Profile:
    """Load a named profile from *config*, falling back to top-level keys.

    Resolution order for ``base_url`` and ``api_style``:
    1. Explicit value in the profile block (backward compat).
    2. The ``providers`` section (when a matching provider name exists).
    3. Top-level ``base_url`` / ``api_style`` keys.
    """
    profiles_section: dict[str, Any] = config.get("profiles", {})
    if name not in profiles_section:
        raise KeyError(
            f"Profile '{name}' not found in config [profiles] section"
        )

    raw: dict[str, Any] = profiles_section[name]
    registry = ProviderRegistry(config)

    # Resolve provider name (profile key takes precedence over top-level)
    provider_name: str = raw.get("provider", config.get("provider", ""))

    # Resolve base_url: profile → provider → top-level
    base_url: str = (
        raw.get("base_url")
        or registry.resolve_base_url(provider_name)
        or config.get("base_url", "")
    )

    # Resolve api_style: profile → provider → top-level → default
    api_style: str = (
        raw.get("api_style")
        or registry.resolve_api_style(provider_name)
        or config.get("api_style", "anthropic")
    )

    return Profile(
        name=name,
        model=raw.get("model", config.get("model", "")),
        provider=provider_name,
        base_url=base_url,
        api_style=api_style,
        max_turns=raw.get("max_turns"),
        tools=raw.get("tools"),
        skills=raw.get("skills"),
    )


def list_profiles(config: dict[str, Any]) -> list[str]:
    """Return the names of all profiles declared in *config*."""
    profiles_section: dict[str, Any] = config.get("profiles", {})
    return list(profiles_section.keys())
