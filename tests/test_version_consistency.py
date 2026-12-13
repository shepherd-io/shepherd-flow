"""Release version consistency.

The product version is declared in four places today: package metadata,
the HTTP service, the MCP server and the OpenAPI contract. A release bump
must update all of them; this test fails early when one is missed.
"""

from __future__ import annotations

import tomllib
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]


def test_release_version_is_consistent() -> None:
    with (ROOT / "pyproject.toml").open("rb") as fh:
        expected = tomllib.load(fh)["project"]["version"]

    from shepherd.api.app import SERVICE_VERSION
    from shepherd.mcp.server import SERVER_VERSION

    contract = yaml.safe_load((ROOT / "docs/contracts/api-v1.yaml").read_text(encoding="utf-8"))

    assert SERVICE_VERSION == expected
    assert SERVER_VERSION == expected
    assert contract["info"]["version"] == expected
