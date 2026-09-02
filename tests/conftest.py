"""Shared test fixtures for Shepherd."""

from __future__ import annotations

import pytest

from shepherd.tools.registry import ToolRegistry


@pytest.fixture(autouse=True)
def _isolate_audit_db(tmp_path, monkeypatch):
    """Point the audit logger at a temp file so tests never touch production
    ~/.shepherd/data/audit.db (mirrors SHEPHERD_RUNTIME_DB_PATH isolation)."""
    monkeypatch.setenv(
        "SHEPHERD_AUDIT_DB_PATH",
        str(tmp_path / "audit-test" / "audit.db"),
    )
    yield


@pytest.fixture
def registry():
    """Return an empty ToolRegistry."""
    return ToolRegistry()


@pytest.fixture
def echo_tool():
    """A minimal tool that echoes its input."""
    async def _echo(text: str = "hello") -> str:
        return f"echo: {text}"

    return {
        "name": "echo",
        "description": "Echo back the input",
        "input_schema": {
            "type": "object",
            "properties": {
                "text": {"type": "string", "description": "Text to echo"},
            },
            "required": [],
        },
        "handler": _echo,
    }


@pytest.fixture
def failing_tool():
    """A tool that always raises an exception."""
    async def _fail(**kwargs) -> str:
        raise RuntimeError("simulated tool failure")

    return {
        "name": "failer",
        "description": "Always fails",
        "input_schema": {"type": "object", "properties": {}},
        "handler": _fail,
    }


@pytest.fixture
def base_config():
    """Minimal config dict used by agent_loop."""
    return {
        "model": "test-model",
        "base_url": "http://localhost",
        "max_turns": 5,
    }
