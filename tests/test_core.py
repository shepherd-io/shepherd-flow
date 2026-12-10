"""Tests for the agent core loop.

These tests mock the LLM to avoid real API calls, focusing on:
- Text-only response (no tool calls)
- Tool call → execution → continue loop
- max_turns exhaustion
- Tool failure handling
- Session history prepending
"""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

from shepherd.core.loop import agent_loop, resolve_max_turns
from shepherd.tools.registry import ToolRegistry


# ── helpers ────────────────────────────────────────────────────────────

def _mock_llm_text(text: str = "hello world"):
    """Return an AsyncMock that behaves like LLM.chat with a text response."""
    mock = AsyncMock()
    mock.chat.return_value = {
        "content": text,
        "tool_calls": [],
        "usage": {"input_tokens": 10, "output_tokens": 3},
    }
    return mock


def _mock_llm_tool_calls(tool_calls: list[dict], content: str = ""):
    """Return an AsyncMock that returns tool calls."""
    mock = AsyncMock()
    mock.chat.return_value = {
        "content": content,
        "tool_calls": tool_calls,
        "usage": {"input_tokens": 20, "output_tokens": 5},
    }
    return mock


def _mock_llm_sequence(responses: list[dict]):
    """Return an AsyncMock whose chat() yields a sequence of responses."""
    mock = AsyncMock()
    mock.chat.side_effect = responses
    return mock


# ── tests ──────────────────────────────────────────────────────────────

class TestAgentLoopBasic:
    """Text-only responses and basic loop behaviour."""

    @pytest.mark.asyncio
    async def test_text_response_no_tools(self, base_config):
        """When LLM returns text without tool calls, loop stops and returns text."""
        mock_llm = _mock_llm_text("Hello, user!")
        with patch("shepherd.core.loop.LLM") as llm_cls:
            llm_cls.from_merged_config.return_value = mock_llm
            result = await agent_loop("hi", base_config)
        assert result == "Hello, user!"

    @pytest.mark.asyncio
    async def test_empty_registry_does_not_break(self, base_config):
        """An empty tool registry still works for text-only interactions."""
        mock_llm = _mock_llm_text("ok")
        registry = ToolRegistry()  # no tools registered
        with patch("shepherd.core.loop.LLM") as llm_cls:
            llm_cls.from_merged_config.return_value = mock_llm
            result = await agent_loop("test", base_config, registry=registry)
        assert result == "ok"


class TestAgentLoopToolCalling:
    """Multi-turn interactions with tool calls."""

    @pytest.mark.asyncio
    async def test_single_tool_call_then_text(self, base_config, echo_tool):
        """LLM calls a tool on turn 1, then emits text on turn 2."""
        registry = ToolRegistry()
        registry.register(echo_tool)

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
        mock_llm = _mock_llm_sequence(responses)

        with patch("shepherd.core.loop.LLM") as llm_cls:
            llm_cls.from_merged_config.return_value = mock_llm
            result = await agent_loop("ping", base_config, registry=registry)
        assert result == "echo completed"
        assert mock_llm.chat.call_count == 2

    @pytest.mark.asyncio
    async def test_multi_tool_calls_in_one_turn(self, base_config, echo_tool):
        """LLM returns multiple tool calls in a single response."""
        registry = ToolRegistry()
        registry.register(echo_tool)

        responses = [
            {
                "content": "",
                "tool_calls": [
                    {"id": "t1", "name": "echo", "input": {"text": "a"}},
                    {"id": "t2", "name": "echo", "input": {"text": "b"}},
                ],
                "usage": {"input_tokens": 20, "output_tokens": 5},
            },
            {
                "content": "both done",
                "tool_calls": [],
                "usage": {"input_tokens": 10, "output_tokens": 2},
            },
        ]
        mock_llm = _mock_llm_sequence(responses)

        with patch("shepherd.core.loop.LLM") as llm_cls:
            llm_cls.from_merged_config.return_value = mock_llm
            result = await agent_loop("test", base_config, registry=registry)
        assert result == "both done"


class TestAgentLoopMaxTurns:
    """Graceful behaviour when max_turns is reached."""

    @pytest.mark.asyncio
    async def test_max_turns_exhausted_returns_last_content(
        self, base_config, echo_tool
    ):
        """When max_turns is reached, loop returns the last text content."""
        registry = ToolRegistry()
        registry.register(echo_tool)

        # Make LLM always return a tool call — loop will exhaust turns.
        responses = [
            {
                "content": f"turn {i}",
                "tool_calls": [
                    {"id": f"t{i}", "name": "echo", "input": {"text": str(i)}}
                ],
                "usage": {"input_tokens": 15, "output_tokens": 3},
            }
            for i in range(1, 6)  # max_turns=5 in base_config
        ]
        mock_llm = _mock_llm_sequence(responses)

        with patch("shepherd.core.loop.LLM") as llm_cls:
            llm_cls.from_merged_config.return_value = mock_llm
            result = await agent_loop("loop", base_config, registry=registry)
        # Should have made exactly max_turns calls
        assert mock_llm.chat.call_count == 5
        # Returns the content of the last response
        assert result == "turn 5"


class TestResolveMaxTurns:
    """生效轮次的解析优先级：runtime.max_turns > 顶层 max_turns > 内置默认。"""

    def test_fallback_is_builtin_default(self):
        """完全没有轮次配置时兜底 = 内置默认（120）—— 旧实现硬编码 10，比默认更小。"""
        from shepherd.config_loader import DEFAULT_MAX_TURNS

        assert DEFAULT_MAX_TURNS == 120
        assert resolve_max_turns({}) == DEFAULT_MAX_TURNS

    def test_runtime_wins_over_top_level(self):
        """runtime.max_turns 是三层合并的正式位置，优先于历史顶层字段。"""
        assert resolve_max_turns(
            {"runtime": {"max_turns": 30}, "max_turns": 5}
        ) == 30

    def test_top_level_still_supported(self):
        """纯顶层写法（手工构造的 config / cron 任务级覆盖）仍然生效。"""
        assert resolve_max_turns({"max_turns": 30}) == 30

    def test_none_falls_through(self):
        """None 不参与解析（旧实现会直接返回 None → range(None) 抛错）。"""
        from shepherd.config_loader import DEFAULT_MAX_TURNS

        assert resolve_max_turns({"runtime": {"max_turns": None}}) == DEFAULT_MAX_TURNS
        assert resolve_max_turns({"runtime": None, "max_turns": 7}) == 7

    @pytest.mark.asyncio
    async def test_loop_budget_defaults_to_builtin(self, echo_tool):
        """端到端实测：config 未提供轮次配置时，循环实际按内置默认（120）收敛。

        ⚠️ 每轮换一个参数：空转守卫（``core/tool_loop_guard.py``）会把「同工具
        同参数」连续 12 次判为空转并提前收手 —— 那是**另一个机制**。本用例量的是
        轮次预算，参数必须逐轮不同，否则测到的是守卫阈值而不是 max_turns。
        """
        from shepherd.config_loader import DEFAULT_MAX_TURNS

        registry = ToolRegistry()
        registry.register(echo_tool)
        mock_llm = AsyncMock()
        turn = {"n": 0}

        def _next_turn(*_args, **_kwargs):
            turn["n"] += 1
            n = turn["n"]
            return {
                "content": f"again {n}",
                "tool_calls": [
                    {"id": f"t{n}", "name": "echo", "input": {"text": f"x{n}"}}
                ],
                "usage": {"input_tokens": 1, "output_tokens": 1},
            }

        mock_llm.chat.side_effect = _next_turn

        with patch("shepherd.core.loop.LLM") as llm_cls:
            llm_cls.from_merged_config.return_value = mock_llm
            result = await agent_loop(
                "go",
                {"model": "test-model", "base_url": "http://localhost"},
                registry=registry,
            )

        assert mock_llm.chat.call_count == DEFAULT_MAX_TURNS == 120
        assert result == "again 120"


class TestAgentLoopToolFailure:
    """Tool failures should not crash the loop."""

    @pytest.mark.asyncio
    async def test_tool_failure_returns_error_and_continues(
        self, base_config, failing_tool
    ):
        """When a tool fails, the error string is returned to the LLM,
        and the loop continues."""
        registry = ToolRegistry()
        registry.register(failing_tool)

        responses = [
            {
                "content": "",
                "tool_calls": [
                    {"id": "f1", "name": "failer", "input": {}}
                ],
                "usage": {"input_tokens": 20, "output_tokens": 5},
            },
            {
                "content": "handled failure gracefully",
                "tool_calls": [],
                "usage": {"input_tokens": 15, "output_tokens": 4},
            },
        ]
        mock_llm = _mock_llm_sequence(responses)

        with patch("shepherd.core.loop.LLM") as llm_cls:
            llm_cls.from_merged_config.return_value = mock_llm
            result = await agent_loop("test", base_config, registry=registry)
        assert result == "handled failure gracefully"


class TestSessionHistory:
    """Session history prepending."""

    @pytest.mark.asyncio
    async def test_session_history_prepended(self, base_config):
        """Previous messages are prepended before the current user message."""
        mock_llm = _mock_llm_text("resumed")
        history = [{"role": "user", "content": "prev question"},
                   {"role": "assistant", "content": "prev answer"}]

        with patch("shepherd.core.loop.LLM") as llm_cls:
            llm_cls.from_merged_config.return_value = mock_llm
            result = await agent_loop(
                "new message", base_config, session_history=history
            )
        assert result == "resumed"


class TestRoleAlternation:
    """Verify strict role alternation: user→assistant→tool→assistant."""

    @pytest.mark.asyncio
    async def test_message_sequence_has_correct_roles(
        self, base_config, echo_tool
    ):
        """After a tool call + result, messages have correct role alternation."""
        registry = ToolRegistry()
        registry.register(echo_tool)

        responses = [
            {
                "content": "",
                "tool_calls": [
                    {"id": "x1", "name": "echo", "input": {"text": "test"}}
                ],
                "usage": {"input_tokens": 10, "output_tokens": 3},
            },
            {
                "content": "done",
                "tool_calls": [],
                "usage": {"input_tokens": 10, "output_tokens": 2},
            },
        ]
        mock_llm = _mock_llm_sequence(responses)

        # Capture the messages sent to LLM.chat on each call
        captured_messages = []

        async def _capture(messages, **kwargs):
            captured_messages.append([m.copy() for m in messages])
            return responses[len(captured_messages) - 1]

        mock_llm.chat.side_effect = _capture

        with patch("shepherd.core.loop.LLM") as llm_cls:
            llm_cls.from_merged_config.return_value = mock_llm
            await agent_loop("test", base_config, registry=registry)

        # Turn 1: user message only
        assert len(captured_messages) >= 1
        roles_1 = [m["role"] for m in captured_messages[0]]
        assert roles_1 == ["user"]

        # Turn 2: user + assistant(tool_use blocks) + user(tool_result blocks)
        assert len(captured_messages) >= 2
        # 框架注入（末段提醒，带 [framework-reminder] 来源前缀）是额外追加的
        # 一条消息，不属于「真实对话轮转」—— 按来源标注过滤后再断言轮转。
        from shepherd.context.comparator import is_framework_injection

        injected_2 = [m for m in captured_messages[1] if is_framework_injection(m)]
        roles_2 = [
            m["role"] for m in captured_messages[1]
            if not is_framework_injection(m)
        ]
        # Should be: user, assistant(tool_use), user(tool_result)
        assert roles_2 == ["user", "assistant", "user"]
        # base_config 的 max_turns=5 → 第 1 轮用完剩 4 轮，命中阈值 → 恰好 1 条
        assert len(injected_2) == 1
        assert injected_2[0]["role"] == "user"


class TestPromptCaching:
    """Prompt caching protection: tools and system prompt stay constant."""

    @pytest.mark.asyncio
    async def test_tools_and_system_do_not_change(self, base_config, echo_tool):
        """The tools list and system prompt remain identical across turns."""
        registry = ToolRegistry()
        registry.register(echo_tool)

        responses = [
            {
                "content": "",
                "tool_calls": [
                    {"id": "c1", "name": "echo", "input": {"text": "a"}}
                ],
                "usage": {"input_tokens": 10, "output_tokens": 3},
            },
            {
                "content": "final",
                "tool_calls": [],
                "usage": {"input_tokens": 10, "output_tokens": 2},
            },
        ]

        calls = []

        async def _capture(messages, tools=None, system=None):
            calls.append({"tools": tools, "system": system})
            return responses[len(calls) - 1]

        mock_llm = AsyncMock()
        mock_llm.chat.side_effect = _capture

        with patch("shepherd.core.loop.LLM") as llm_cls:
            llm_cls.from_merged_config.return_value = mock_llm
            await agent_loop("test", base_config, registry=registry)

        # Both calls should have the same tools and system
        assert len(calls) == 2
        assert calls[0]["tools"] == calls[1]["tools"]
        assert calls[0]["system"] == calls[1]["system"]
