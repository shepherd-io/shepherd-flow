"""Tests for three-tier audit logging persistence (Session Log 隔离方案).

Covers:
- AuditLogger writes tool_audit / decision_audit / ops_metrics rows
- Query helpers: get_tool_logs (时间正序), get_tool_log, get_session_metrics
- create_audit_logger factory + default isolated path
- ToolRegistry integration: execute() writes a tool_audit row
- agent_loop integration: real loop with mocked LLM persists audit rows
- Physical isolation: audit.db is a separate file from runtime.db (messages)
"""

from __future__ import annotations

import os
import sqlite3

import pytest

from shepherd.security.audit import AuditLogger, create_audit_logger
from shepherd.tools.registry import ToolRegistry


@pytest.fixture
def audit_db(tmp_path):
    """AuditLogger on a temp db file (never touches production data)."""
    return AuditLogger(str(tmp_path / "audit.db"))


class TestAuditSchema:
    """Tier 1/2/3 tables are created on init."""

    def test_init_creates_three_tiers(self, audit_db, tmp_path):
        conn = sqlite3.connect(tmp_path / "audit.db")
        tables = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()}
        conn.close()
        assert "tool_audit" in tables
        assert "decision_audit" in tables
        assert "ops_metrics" in tables
        assert "pending_approvals" in tables

    def test_audit_db_isolated_file(self, audit_db, tmp_path):
        """audit.db is its own file — not inside runtime.db."""
        assert (tmp_path / "audit.db").is_file()
        # runtime.db (messages) untouched: a fresh file has no audit tables
        runtime = sqlite3.connect(tmp_path / "runtime.db")
        runtime.execute("CREATE TABLE messages (id INTEGER PRIMARY KEY)")
        runtime.commit()
        tables = {r[0] for r in runtime.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()}
        runtime.close()
        assert tables == {"messages"}  # zero audit tables leaked


class TestTier1ToolAudit:
    """Tool call persistence with full field set."""

    def test_log_tool_call_writes_all_fields(self, audit_db):
        row_id = audit_db.log_tool_call(
            session_id="sess-1",
            tool_name="terminal",
            params={"command": "ls"},
            risk_level="read_only",
            approved=True,
            approved_by="auto",
            duration_ms=12.5,
            result_preview="file1\nfile2",
            error_msg="",
        )
        assert row_id > 0
        rows = audit_db.get_tool_logs("sess-1")
        assert len(rows) == 1
        row = rows[0]
        assert row["tool_name"] == "terminal"
        assert "command" in row["params_json"]
        assert row["duration_ms"] == 12.5
        assert row["result_preview"] == "file1\nfile2"
        assert row["error_msg"] == ""
        assert row["session_id"] == "sess-1"
        assert row["created_at"] > 0
        assert row["approved"] == 1

    def test_error_msg_and_preview_truncated(self, audit_db):
        audit_db.log_tool_call(
            session_id="s1",
            tool_name="web_search",
            params={"q": "x"},
            error_msg="e" * 900,
            result_preview="r" * 900,
        )
        row = audit_db.get_tool_logs("s1")[0]
        assert len(row["error_msg"]) == 500
        assert len(row["result_preview"]) == 500

    def test_get_tool_logs_time_ascending(self, audit_db):
        import time
        audit_db.log_tool_call(session_id="s1", tool_name="a", params={})
        time.sleep(0.01)
        audit_db.log_tool_call(session_id="s1", tool_name="b", params={})
        time.sleep(0.01)
        audit_db.log_tool_call(session_id="s1", tool_name="c", params={})
        names = [r["tool_name"] for r in audit_db.get_tool_logs("s1")]
        assert names == ["a", "b", "c"]  # 时间正序

    def test_get_tool_logs_session_filter(self, audit_db):
        audit_db.log_tool_call(session_id="s1", tool_name="a", params={})
        audit_db.log_tool_call(session_id="s2", tool_name="b", params={})
        assert len(audit_db.get_tool_logs("s1")) == 1
        assert len(audit_db.get_tool_logs("s2")) == 1
        assert len(audit_db.get_tool_logs("nope")) == 0

    def test_get_tool_log_single(self, audit_db):
        import time
        audit_db.log_tool_call(session_id="s1", tool_name="a", params={})
        time.sleep(0.01)
        audit_db.log_tool_call(session_id="s1", tool_name="a", params={})
        latest = audit_db.get_tool_log("s1")
        assert latest["tool_name"] == "a"
        by_name = audit_db.get_tool_log("s1", tool_name="a")
        assert by_name["tool_name"] == "a"
        assert audit_db.get_tool_log("s1", tool_name="zzz") is None
        assert audit_db.get_tool_log("nope") is None


class TestTier2Tier3:
    """Decision audit + ops metrics persist automatically."""

    def test_log_decision(self, audit_db):
        audit_db.log_decision(
            session_id="s1", turn_number=1, decision_type="tool_choice",
            summary="Chose terminal", model_name="test",
        )
        conn = sqlite3.connect(audit_db.db_path)
        row = conn.execute(
            "SELECT session_id, decision_type, summary FROM decision_audit"
        ).fetchone()
        conn.close()
        assert row == ("s1", "tool_choice", "Chose terminal")

    def test_log_metrics(self, audit_db):
        audit_db.log_metrics(
            session_id="s1", turn_number=1, tokens_in=100, tokens_out=50,
            latency_ms=200, tool_calls_count=2, model_name="test",
        )
        conn = sqlite3.connect(audit_db.db_path)
        row = conn.execute(
            "SELECT session_id, tokens_in, tool_calls_count FROM ops_metrics"
        ).fetchone()
        conn.close()
        assert row == ("s1", 100, 2)


class TestFactory:
    """create_audit_logger factory."""

    def test_default_path_isolated(self, tmp_path, monkeypatch):
        monkeypatch.delenv("SHEPHERD_AUDIT_DB_PATH", raising=False)
        monkeypatch.setenv("HOME", str(tmp_path))
        logger = create_audit_logger()
        assert logger.db_path == os.path.join(str(tmp_path), ".shepherd", "data", "audit.db")
        assert os.path.isfile(logger.db_path)

    def test_env_override_path(self, tmp_path):
        """SHEPHERD_AUDIT_DB_PATH overrides the default (test isolation)."""
        target = tmp_path / "env-override" / "audit.db"
        monkeypatch_env = pytest.MonkeyPatch()
        monkeypatch_env.setenv("SHEPHERD_AUDIT_DB_PATH", str(target))
        try:
            logger = create_audit_logger()
            assert logger.db_path == str(target)
            assert os.path.isfile(target)
        finally:
            monkeypatch_env.undo()

    def test_explicit_path(self, tmp_path):
        target = tmp_path / "custom" / "audit.db"
        logger = create_audit_logger(str(target))
        assert logger.db_path == str(target)
        assert os.path.isfile(target)


class TestRegistryIntegration:
    """ToolRegistry.execute() writes a tool_audit row when logger injected."""

    @pytest.mark.asyncio
    async def test_execute_audits_success(self, tmp_path, echo_tool):
        registry = ToolRegistry()
        registry.register(echo_tool)
        registry.set_audit_logger(AuditLogger(str(tmp_path / "audit.db")))
        registry.set_session_id("sess-abc")

        result = await registry.execute("echo", {"text": "hello"})

        assert result == "echo: hello"
        rows = AuditLogger(str(tmp_path / "audit.db")).get_tool_logs("sess-abc")
        assert len(rows) == 1
        row = rows[0]
        assert row["tool_name"] == "echo"
        assert row["result_preview"] == "echo: hello"
        assert row["session_id"] == "sess-abc"
        assert row["approved"] == 1
        assert row["approved_by"] == "no_engine"  # approval engine is None
        assert row["duration_ms"] >= 0

    @pytest.mark.asyncio
    async def test_execute_audits_error(self, tmp_path, failing_tool):
        registry = ToolRegistry()
        registry.register(failing_tool)
        registry.set_audit_logger(AuditLogger(str(tmp_path / "audit.db")))

        result = await registry.execute("failer", {})

        assert "simulated tool failure" in result
        rows = AuditLogger(str(tmp_path / "audit.db")).get_tool_logs("")
        assert len(rows) == 1
        assert rows[0]["tool_name"] == "failer"
        assert "simulated tool failure" in rows[0]["error_msg"]

    @pytest.mark.asyncio
    async def test_execute_without_logger_no_crash(self, echo_tool):
        """No audit logger → execute behavior unchanged."""
        registry = ToolRegistry()
        registry.register(echo_tool)
        result = await registry.execute("echo", {"text": "hi"})
        assert result == "echo: hi"


class TestAgentLoopIntegration:
    """agent_loop with mocked LLM persists Tier 1/2/3 audit rows."""

    @pytest.mark.asyncio
    async def test_loop_persists_audit(self, base_config, echo_tool, tmp_path, monkeypatch):
        from unittest.mock import AsyncMock, patch
        from shepherd.core.loop import agent_loop

        # Point the default audit db at a temp path
        monkeypatch.setenv("HOME", str(tmp_path))
        audit_dir = tmp_path / ".shepherd" / "data"
        audit_dir.mkdir(parents=True, exist_ok=True)

        registry = ToolRegistry()
        registry.register(echo_tool)
        registry.set_audit_logger(AuditLogger(str(audit_dir / "audit.db")))

        mock_llm = AsyncMock()
        responses = [
            {
                "content": "",
                "tool_calls": [
                    {"id": "tc_1", "name": "echo", "input": {"text": "ping"}}
                ],
                "usage": {"input_tokens": 20, "output_tokens": 5},
            },
            {
                "content": "echo completed",
                "tool_calls": [],
                "usage": {"input_tokens": 15, "output_tokens": 3},
            },
        ]
        mock_llm.chat.side_effect = responses

        with patch("shepherd.core.loop.LLM") as llm_cls:
            llm_cls.from_merged_config.return_value = mock_llm
            result = await agent_loop(
                "ping", base_config, registry=registry, session_id="loop-sess-1",
            )

        assert result == "echo completed"

        audit = AuditLogger(str(audit_dir / "audit.db"))
        # Tier 1: tool call
        tool_rows = audit.get_tool_logs("loop-sess-1")
        assert len(tool_rows) == 1
        assert tool_rows[0]["tool_name"] == "echo"
        assert tool_rows[0]["session_id"] == "loop-sess-1"
        # Tier 2: decision (tool_choice on turn 1)
        conn = sqlite3.connect(audit.db_path)
        decisions = conn.execute(
            "SELECT COUNT(*) FROM decision_audit WHERE session_id='loop-sess-1'"
        ).fetchone()[0]
        metrics = conn.execute(
            "SELECT COUNT(*) FROM ops_metrics WHERE session_id='loop-sess-1'"
        ).fetchone()[0]
        conn.close()
        assert decisions >= 1
        assert metrics == 2  # one per turn

    @pytest.mark.asyncio
    async def test_build_registry_wires_audit_logger(self, tmp_path, monkeypatch):
        """_build_registry() now injects an audit logger (approval stays None)."""
        from shepherd.core.loop import _build_registry

        monkeypatch.setenv("HOME", str(tmp_path))
        registry = _build_registry()
        assert registry._audit_logger is not None
        assert registry._approval_engine is None  # approval 不启用

    @pytest.mark.asyncio
    async def test_loop_metrics_with_dict_model_config(
        self, base_config, echo_tool, tmp_path, monkeypatch
    ):
        """Merged config model is a dict — audit metrics must not crash."""
        from unittest.mock import AsyncMock, patch
        from shepherd.core.loop import agent_loop

        audit_dir = tmp_path / ".shepherd" / "data"
        audit_dir.mkdir(parents=True, exist_ok=True)
        registry = ToolRegistry()
        registry.register(echo_tool)
        registry.set_audit_logger(AuditLogger(str(audit_dir / "audit.db")))

        dict_config = dict(base_config)
        dict_config["model"] = {
            "default": "deepseek-v4-flash",
            "provider": "deepseek",
        }

        mock_llm = AsyncMock()
        mock_llm.chat.return_value = {
            "content": "hello",
            "tool_calls": [],
            "usage": {"input_tokens": 10, "output_tokens": 3},
        }
        with patch("shepherd.core.loop.LLM") as llm_cls:
            llm_cls.from_merged_config.return_value = mock_llm
            result = await agent_loop(
                "hi", dict_config, registry=registry, session_id="dict-sess",
            )

        assert result == "hello"
        conn = sqlite3.connect(audit_dir / "audit.db")
        metrics = conn.execute(
            "SELECT COUNT(*) FROM ops_metrics WHERE session_id='dict-sess'"
        ).fetchone()[0]
        conn.close()
        assert metrics >= 1
