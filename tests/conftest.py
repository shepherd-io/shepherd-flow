"""Shared test fixtures for Shepherd."""

from __future__ import annotations

import importlib

import pytest

from shepherd.gateway import review_insight_inbox as ri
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


@pytest.fixture(autouse=True)
def _isolate_flow_db(tmp_path, monkeypatch):
    """Point flow.db at a temp file so tests never touch production
    ~/.shepherd/data/flow.db.

    Why this is autouse: the gateway wires avatar (incarnation) lifecycle into
    the session create/end paths, and that state lives in flow.db. Any test
    that drives ``GatewayCore``/``SessionManager`` would otherwise write
    incarnation rows into the real instance database.

    ⚠️ Two distinct module objects can exist for the same file
    (``shepherd.flow.db`` via src/ on sys.path, ``src.shepherd.flow.db`` via the
    repo root) — patch both, since ``avatar._connect`` reads ``DB_PATH`` at call
    time either way. Tests that want their own flow.db still win: they
    monkeypatch the same attributes afterwards.
    """
    flow_path = str(tmp_path / "flow-test.db")
    for name in ("shepherd.flow.db", "src.shepherd.flow.db"):
        try:
            module = importlib.import_module(name)
        except Exception:  # pragma: no cover - the src.* alias is optional
            continue
        monkeypatch.setattr(module, "DB_PATH", flow_path)
        monkeypatch.setattr(module, "FLOW_DB_PATH", flow_path)
    yield flow_path


@pytest.fixture(autouse=True)
def _isolate_system_message_db(tmp_path, monkeypatch):
    """Point the gateway **system-message registry** at a temp file so tests never
    tag rows in the production ``~/.shepherd/data/runtime.db``.

    Why this is autouse: the registry is written by the delivery layer
    (``DeliveryEngine.deliver`` ⇒ ``record_outbound``) whenever a Feishu-bound
    send succeeds, so any test that drives the delivery engine with a fake
    adapter would otherwise write into the live runtime DB.
    """
    monkeypatch.setenv(
        "SHEPHERD_SYSTEM_MESSAGE_DB_PATH",
        str(tmp_path / "system-messages-test" / "runtime.db"),
    )
    yield


@pytest.fixture(autouse=True)
def _isolate_review_insight_db(tmp_path, monkeypatch):
    """Point the gateway **review-insight inbox** at a temp file so tests never
    queue review conclusions into the production ``~/.shepherd/data/runtime.db``.

    Why this is autouse: the learning-review loop (``learning_task``) writes its
    conclusion items into that inbox whenever a review round runs, and the inbox
    falls back to the runtime DB when unset — a test that drives the loop would
    otherwise leave rows in the live instance database.
    """
    monkeypatch.setenv(
        ri.ENV_DB_PATH,
        str(tmp_path / "review-insight-test" / "runtime.db"),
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
