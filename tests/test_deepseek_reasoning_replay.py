"""DeepSeek V4.1 ``reasoning_content`` 回放（带 tools 的请求）· reasoning replay.

依据（官方 docs 2026-12-16）：DeepSeek V4.1（``deepseek-flash`` /
``deepseek-v4.1*``）在请求携带 ``tools`` 时，要求把上一轮 assistant 的
``reasoning_content`` 完整回传，否则 400 或推理链断裂。规则：

  - 响应解析：只有 DeepSeek V4.1 把 reasoning 保留成 thinking 块；
    其它模型仍丢弃（旧行为），``reasoning_len`` 仍为完整长度。
  - 请求转换：只有 DeepSeek V4.1 **且本次请求带 tools** 且 assistant
    含 thinking 块时，在 assistant 消息上加 ``reasoning_content``；
    多个 thinking 块按出现顺序用 ``"\\n"`` 拼接。
  - ``content`` 只放最终正文，reasoning 不混进用户可见文本。
  - 非目标模型（GPT-6.x / gpt-4o …）请求体不出现 ``reasoning_content``。

覆盖：
  D1 响应解析（V4.1 保留 thinking 块 / 非 V4.1 丢弃 / 无 reasoning 不产空字段）
  D2 请求回放（带 tools 回传 / tools 为空不回传 / 非 V4.1 不回传 / 多块 join）
  D3 loop 端到端（第一轮 reasoning + tool_calls → 第二轮 payload 带 reasoning_content）
"""

from __future__ import annotations

from unittest.mock import patch

import pytest

import shepherd.core.llm as llm_mod
from shepherd.core.llm import LLM
from shepherd.core.loop import agent_loop
from shepherd.tools.registry import ToolRegistry
from tool_fixtures import probe_tool


def _client(model: str, *, style: str = "openai_chat",
            base_url: str = "https://api.deepseek.com/v1") -> LLM:
    return LLM(
        model=model,
        base_url=base_url,
        api_key="k",
        api_style=style,
        max_tokens=1024,
    )


TOOLS = [{"name": "echo", "description": "d", "input_schema": {}}]


def _assistant_with_thinking(thinking: str | list[str], *, text: str = "") -> dict:
    blocks: list[dict] = []
    sources = [thinking] if isinstance(thinking, str) else thinking
    for body in sources:
        blocks.append({"type": "thinking", "thinking": body})
    if text:
        blocks.append({"type": "text", "text": text})
    blocks.append({
        "type": "tool_use", "id": "t1", "name": "echo", "input": {"text": "1"}
    })
    return {"role": "assistant", "content": blocks}


async def _capture(client: LLM, messages: list[dict], tools=None) -> dict:
    seen: dict = {}

    async def _fake_post(url, payload):
        seen.update(payload)
        return {
            "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1},
        }

    client._post = _fake_post  # type: ignore[assignment]
    await client.chat(messages, tools=tools)
    return seen


# ══════════════════════════════════════════════════════════════════════
# D1 · 响应解析
# ══════════════════════════════════════════════════════════════════════


class TestResponseParsing:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("model", ["deepseek-flash", "deepseek-v4.1", "deepseek-v4.1-pro"])
    async def test_v41_keeps_reasoning_as_thinking_block(self, model):
        client = _client(model)

        async def _fake_post(url, payload):
            return {
                "choices": [{
                    "message": {
                        "content": "答案",
                        "reasoning_content": "R1",
                        "tool_calls": [{
                            "id": "t1",
                            "function": {"name": "echo", "arguments": "{\"text\": \"1\"}"},
                        }],
                    },
                    "finish_reason": "tool_calls",
                }],
                "usage": {"prompt_tokens": 1, "completion_tokens": 2},
            }

        client._post = _fake_post  # type: ignore[assignment]
        result = await client.chat([{"role": "user", "content": "hi"}], tools=TOOLS)
        assert result["thinking_blocks"] == [{"type": "thinking", "thinking": "R1"}]
        assert result["reasoning_len"] == 2
        # 用户可见正文只含最终答复，不含 reasoning
        assert result["content"] == "答案"
        assert "R1" not in result["content"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("model, base_url", [
        ("gpt-4o", "https://api.openai.com/v1"),
        ("gpt-6.3-astra", "https://api.openai.com/v1"),
        ("deepseek-chat", "https://api.deepseek.com/v1"),
        ("deepseek-v4.10", "https://api.deepseek.com/v1"),
    ])
    async def test_non_v41_discards_reasoning(self, model, base_url):
        client = _client(model, base_url=base_url)

        async def _fake_post(url, payload):
            return {
                "choices": [{
                    "message": {"content": "ok", "reasoning_content": "R1"},
                    "finish_reason": "stop",
                }],
                "usage": {},
            }

        client._post = _fake_post  # type: ignore[assignment]
        result = await client.chat([{"role": "user", "content": "hi"}])
        assert result.get("thinking_blocks") == []
        # reasoning_len 仍是完整长度（可观测性不变）
        assert result["reasoning_len"] == 2

    @pytest.mark.asyncio
    async def test_missing_reasoning_produces_no_thinking_block(self):
        client = _client("deepseek-flash")

        async def _fake_post(url, payload):
            return {
                "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
                "usage": {},
            }

        client._post = _fake_post  # type: ignore[assignment]
        result = await client.chat([{"role": "user", "content": "hi"}])
        assert result.get("thinking_blocks") == []
        assert result["reasoning_len"] == 0

    @pytest.mark.asyncio
    async def test_reasoning_alias_field_is_accepted(self):
        client = _client("deepseek-flash")

        async def _fake_post(url, payload):
            return {
                "choices": [{
                    "message": {"content": "ok", "reasoning": "R-alias"},
                    "finish_reason": "stop",
                }],
                "usage": {},
            }

        client._post = _fake_post  # type: ignore[assignment]
        result = await client.chat([{"role": "user", "content": "hi"}])
        assert result["thinking_blocks"] == [
            {"type": "thinking", "thinking": "R-alias"}
        ]


# ══════════════════════════════════════════════════════════════════════
# D2 · 请求转换（assistant 消息回放）
# ══════════════════════════════════════════════════════════════════════


class TestRequestReplay:
    @pytest.mark.asyncio
    async def test_v41_with_tools_replays_reasoning_content(self):
        client = _client("deepseek-flash")
        payload = await _capture(
            client,
            [
                {"role": "user", "content": "hi"},
                _assistant_with_thinking("R1", text="我先查一下"),
            ],
            tools=TOOLS,
        )
        assistant = next(m for m in payload["messages"] if m["role"] == "assistant")
        assert assistant["reasoning_content"] == "R1"
        # 用户可见 content 无 R1；工具调用结构不变
        assert assistant["content"] == "我先查一下"
        assert "R1" not in assistant["content"]
        assert assistant["tool_calls"][0]["id"] == "t1"

    @pytest.mark.asyncio
    async def test_v41_without_tools_omits_reasoning_content(self):
        client = _client("deepseek-flash")
        payload = await _capture(
            client,
            [{"role": "user", "content": "hi"}, _assistant_with_thinking("R1")],
            tools=None,
        )
        assistant = next(m for m in payload["messages"] if m["role"] == "assistant")
        assert "reasoning_content" not in assistant

    @pytest.mark.asyncio
    async def test_v41_empty_tools_list_omits_reasoning_content(self):
        client = _client("deepseek-flash")
        payload = await _capture(
            client,
            [{"role": "user", "content": "hi"}, _assistant_with_thinking("R1")],
            tools=[],
        )
        assistant = next(m for m in payload["messages"] if m["role"] == "assistant")
        assert "reasoning_content" not in assistant

    @pytest.mark.asyncio
    @pytest.mark.parametrize("model, base_url", [
        ("gpt-4o", "https://api.openai.com/v1"),
        ("gpt-6.3-astra", "https://api.openai.com/v1"),
        ("deepseek-chat", "https://api.deepseek.com/v1"),
    ])
    async def test_non_v41_never_sends_reasoning_content(self, model, base_url):
        client = _client(model, base_url=base_url)
        payload = await _capture(
            client,
            [{"role": "user", "content": "hi"}, _assistant_with_thinking("R1")],
            tools=TOOLS,
        )
        assistant = next(m for m in payload["messages"] if m["role"] == "assistant")
        assert "reasoning_content" not in assistant

    @pytest.mark.asyncio
    async def test_multiple_thinking_blocks_join_in_order(self):
        client = _client("deepseek-flash")
        payload = await _capture(
            client,
            [
                {"role": "user", "content": "hi"},
                _assistant_with_thinking(["第一段", "第二段"]),
            ],
            tools=TOOLS,
        )
        assistant = next(m for m in payload["messages"] if m["role"] == "assistant")
        assert assistant["reasoning_content"] == "第一段\n第二段"

    @pytest.mark.asyncio
    async def test_assistant_without_thinking_omits_field(self):
        client = _client("deepseek-flash")
        messages = [
            {"role": "user", "content": "hi"},
            {
                "role": "assistant",
                "content": [
                    {"type": "text", "text": "答"},
                    {"type": "tool_use", "id": "t1", "name": "echo", "input": {}},
                ],
            },
        ]
        payload = await _capture(client, messages, tools=TOOLS)
        assistant = next(m for m in payload["messages"] if m["role"] == "assistant")
        assert "reasoning_content" not in assistant

    @pytest.mark.asyncio
    async def test_plain_assistant_message_also_replays(self):
        """无 tool_use 的 assistant 消息（仅 thinking + text）同样回传。"""
        client = _client("deepseek-flash")
        messages = [
            {"role": "user", "content": "hi"},
            {
                "role": "assistant",
                "content": [
                    {"type": "thinking", "thinking": "R-plain"},
                    {"type": "text", "text": "正文"},
                ],
            },
        ]
        payload = await _capture(client, messages, tools=TOOLS)
        assistant = next(m for m in payload["messages"] if m["role"] == "assistant")
        assert assistant["reasoning_content"] == "R-plain"
        assert assistant["content"] == "正文"


# ══════════════════════════════════════════════════════════════════════
# D3 · loop 端到端
# ══════════════════════════════════════════════════════════════════════


def _registry() -> ToolRegistry:
    registry = ToolRegistry()

    async def _echo(text: str = "") -> str:
        return f"echo: {text}"

    registry.register(probe_tool("echo", _echo))
    return registry


@pytest.mark.asyncio
async def test_loop_replays_reasoning_on_second_turn():
    """第一轮 reasoning_content + tool_calls → 第二轮 payload 带 reasoning_content。"""
    client = _client("deepseek-flash")
    payloads: list[dict] = []

    async def _fake_post(url, payload):
        payloads.append(payload)
        if len(payloads) == 1:
            return {
                "choices": [{
                    "message": {
                        "content": "",
                        "reasoning_content": "R1",
                        "tool_calls": [{
                            "id": "t1",
                            "function": {
                                "name": "echo",
                                "arguments": "{\"text\": \"1\"}",
                            },
                        }],
                    },
                    "finish_reason": "tool_calls",
                }],
                "usage": {"prompt_tokens": 1, "completion_tokens": 2},
            }
        return {
            "choices": [{"message": {"content": "done"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1},
        }

    client._post = _fake_post  # type: ignore[assignment]
    config = {"model": "m", "base_url": "http://localhost", "max_turns": 4}
    with patch("shepherd.core.loop.LLM") as llm_cls:
        llm_cls.from_merged_config.return_value = client
        result = await agent_loop("go", config, registry=_registry())

    assert result == "done"
    assert len(payloads) == 2
    second = payloads[1]
    assistant = next(m for m in second["messages"] if m["role"] == "assistant")
    assert assistant["reasoning_content"] == "R1"
    # 用户可见正文与工具结果不含 reasoning
    assert not assistant.get("content") or "R1" not in str(assistant.get("content"))
    tool_msg = next(m for m in second["messages"] if m["role"] == "tool")
    assert tool_msg["content"] == "echo: 1"
    assert payloads[0]["messages"][-1]["role"] == "user"
