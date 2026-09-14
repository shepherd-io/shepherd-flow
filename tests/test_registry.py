"""Tests for the tool registry."""

from __future__ import annotations

import pytest


class TestToolRegistry:
    """ToolRegistry: register, get_schemas, execute."""

    def test_register_adds_tool(self, registry, echo_tool):
        registry.register(echo_tool)
        assert "echo" in registry._tools
        assert registry._tools["echo"]["name"] == "echo"

    def test_get_schemas_format(self, registry, echo_tool):
        registry.register(echo_tool)
        schemas = registry.get_schemas()
        assert len(schemas) == 1
        s = schemas[0]
        assert s["name"] == "echo"
        assert "description" in s
        assert "input_schema" in s

    def test_get_schemas_empty(self, registry):
        assert registry.get_schemas() == []

    @pytest.mark.asyncio
    async def test_execute_returns_result(self, registry, echo_tool):
        registry.register(echo_tool)
        result = await registry.execute("echo", {"text": "world"})
        assert result == "echo: world"

    @pytest.mark.asyncio
    async def test_execute_default_param(self, registry, echo_tool):
        registry.register(echo_tool)
        result = await registry.execute("echo", {})
        assert result == "echo: hello"

    @pytest.mark.asyncio
    async def test_execute_unknown_tool_returns_message_not_raises(
        self, registry, echo_tool
    ):
        """未注册工具 → **返回**结构化错误串（名字 + 可用清单），不抛异常。

        契约变更：模型幻觉出的工具名不得让框架失败 —— 名字来自模型，不是代码。
        Contract change: a model-hallucinated tool name must not fail the
        framework; ``execute`` returns guidance instead of raising ``KeyError``.
        """
        registry.register(echo_tool)
        result = await registry.execute("sandbox", {"cmd": "ls"})
        assert isinstance(result, str)
        assert "sandbox" in result                      # 明确的名字
        assert "echo" in result                         # 可用工具清单
        assert "not registered" in result

    @pytest.mark.asyncio
    async def test_execute_unknown_tool_on_empty_registry(self, registry):
        """零工具时也要给出可读回复（不是空串、不是异常）。"""
        result = await registry.execute("sandbox", {})
        assert "sandbox" in result
        assert "No tools are registered" in result

    @pytest.mark.asyncio
    async def test_execute_unknown_tool_suggests_close_match(self, registry, echo_tool):
        """近似拼写 → 给出建议（模型常记错名字）。"""
        registry.register(echo_tool)
        result = await registry.execute("echoo", {})
        assert "Did you mean" in result
        assert "echo" in result

    @pytest.mark.asyncio
    async def test_execute_unknown_tool_carries_behaviour_guidance(self, registry, echo_tool):
        """结果里必须含行为指引：不要猜名字，做不到就说明无法完成。"""
        registry.register(echo_tool)
        result = await registry.execute("sandbox", {})
        assert "Do not guess tool names" in result
        assert "cannot complete" in result

    @pytest.mark.asyncio
    async def test_execute_unknown_tool_records_audit_trail(
        self, registry, echo_tool, tmp_path
    ):
        """留痕：未知工具调用进审计（risk_level="unknown"）+ 调用记录。"""
        from shepherd.security.audit import AuditLogger

        db_path = str(tmp_path / "audit-unknown.db")
        logger = AuditLogger(db_path)
        registry.register(echo_tool)
        registry.set_audit_logger(logger)
        registry.set_session_id("sess-unknown")

        await registry.execute("sandbox", {"cmd": "ls"})

        rows = AuditLogger(db_path).get_tool_logs("sess-unknown")
        assert len(rows) == 1
        assert rows[0]["tool_name"] == "sandbox"
        assert rows[0]["risk_level"] == "unknown"
        assert rows[0]["approved"] == 0
        assert rows[0]["error_msg"] == "tool 'sandbox' not registered"
        assert "not registered" in rows[0]["result_preview"]

        records = registry.get_tool_call_records()
        assert len(records) == 1
        assert records[0].tool_name == "sandbox"
        assert records[0].success is False
        assert "not registered" in records[0].error

    @pytest.mark.asyncio
    async def test_execute_failing_tool_returns_error_string(
        self, registry, failing_tool
    ):
        """Tool failures should NOT crash — they return an error string."""
        registry.register(failing_tool)
        result = await registry.execute("failer", {})
        assert result.startswith("Error executing tool")
        assert "simulated tool failure" in result

    def test_multiple_tools(self, registry, echo_tool, failing_tool):
        registry.register(echo_tool)
        registry.register(failing_tool)
        schemas = registry.get_schemas()
        assert len(schemas) == 2
        names = {s["name"] for s in schemas}
        assert names == {"echo", "failer"}
