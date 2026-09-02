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
    async def test_execute_unknown_tool_raises_keyerror(self, registry):
        with pytest.raises(KeyError):
            await registry.execute("nonexistent", {})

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
