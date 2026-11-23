"""工具调用回传与空转熔断 · tool round-trip + loop breaker.

三件事，三组用例：

1. **OpenAI 协议侧必须回传工具调用与结果** —— 这是 60 轮空转的真凶：
   旧实现把 ``content`` 里的块拍平成文本，``tool_use`` / ``tool_result`` 直接
   丢掉，模型下一轮只看到「空 assistant + 空 user」，于是同样参数再调一次。
2. **Anthropic 侧 thinking 块必须原样回传**（含 signature），否则带思考的
   tool_use 回合下一轮会被拒。
3. **同一工具 + 同一参数连续 3 次 ⇒ 熔断**，不再执行、直接收尾并说明理由；
   参数一变就重新计数（分页 / 轮询不误伤）。
"""

from __future__ import annotations

import json
from unittest.mock import patch

import pytest

from shepherd.core.llm import LLM
from shepherd.core.loop import (
    EXIT_TOOL_LOOP_REPEATED,
    agent_loop,
    last_exit_reason,
)
from shepherd.tools.registry import ToolRegistry


# ── 1. OpenAI 协议：工具消息必须原样回传 ──────────────────────────────

class _Captured(Exception):
    pass


@pytest.mark.asyncio
async def test_openai_payload_keeps_tool_calls_and_results():
    llm = LLM("m", "http://localhost/v1", "k", "openai_chat", 1024)
    seen: dict = {}

    async def _fake_post(url, payload):
        seen.update(payload)
        return {
            "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1},
        }

    llm._post = _fake_post  # type: ignore[assignment]

    messages = [
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": [
            {"type": "tool_use", "id": "t1", "name": "echo", "input": {"text": "1"}},
        ]},
        {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "t1", "content": "echo: 1"},
        ]},
    ]
    await llm.chat(messages)

    msgs = seen["messages"]
    assistant = next(m for m in msgs if m["role"] == "assistant")
    assert assistant["tool_calls"][0]["id"] == "t1"
    assert assistant["tool_calls"][0]["function"]["name"] == "echo"
    assert json.loads(assistant["tool_calls"][0]["function"]["arguments"]) == {"text": "1"}

    tool_msg = next(m for m in msgs if m["role"] == "tool")
    assert tool_msg["tool_call_id"] == "t1"
    assert tool_msg["content"] == "echo: 1"


@pytest.mark.asyncio
async def test_openai_payload_keeps_text_alongside_tool_calls():
    """assistant 同时有文字和 tool_use 时：文字进 content，不许被吞、也不许重复。"""
    llm = LLM("m", "http://localhost/v1", "k", "openai_chat", 1024)
    seen: dict = {}

    async def _fake_post(url, payload):
        seen.update(payload)
        return {"choices": [{"message": {"content": "ok"}}], "usage": {}}

    llm._post = _fake_post  # type: ignore[assignment]
    await llm.chat([{"role": "assistant", "content": [
        {"type": "text", "text": "我先查一下"},
        {"type": "tool_use", "id": "t1", "name": "echo", "input": {}},
    ]}])

    msgs = seen["messages"]
    assert len(msgs) == 1
    assert msgs[0]["content"] == "我先查一下"
    assert msgs[0]["tool_calls"][0]["id"] == "t1"


# ── 2 + 3. loop 层：thinking 回传 与 熔断 ─────────────────────────────

class _FakeLLM:
    def __init__(self, responses: list[dict]):
        self._responses = responses
        self.snapshots: list[list[dict]] = []

    async def chat(self, messages, **kwargs):
        import copy

        self.snapshots.append(copy.deepcopy(messages))
        return self._responses[min(len(self.snapshots) - 1, len(self._responses) - 1)]


def _registry() -> ToolRegistry:
    registry = ToolRegistry()

    async def _echo(text: str = "") -> str:
        return f"echo: {text}"

    registry.register({
        "name": "echo",
        "description": "Echo back the input",
        "input_schema": {
            "type": "object",
            "properties": {"text": {"type": "string"}},
            "required": ["text"],
        },
        "handler": _echo,
    })
    return registry


def _tool_call(call_id: str, text: str = "same") -> dict:
    return {
        "content": "",
        "tool_calls": [{"id": call_id, "name": "echo", "input": {"text": text}}],
        "usage": {"input_tokens": 1, "output_tokens": 1},
    }


async def _drive(responses: list[dict], max_turns: int) -> tuple[str, _FakeLLM]:
    llm = _FakeLLM(responses)
    config = {"model": "m", "base_url": "http://localhost", "max_turns": max_turns}
    with patch("shepherd.core.loop.LLM") as llm_cls:
        llm_cls.from_merged_config.return_value = llm
        result = await agent_loop("go", config, registry=_registry())
    return result, llm


@pytest.mark.asyncio
async def test_identical_tool_calls_escalate_then_halt():
    """同参重复：3/5 次提醒 → 8 次不执行 → 12 次收手（不是一上来就杀）。"""
    result, llm = await _drive([_tool_call(f"t{i}") for i in range(30)], max_turns=30)

    from shepherd.core.tool_loop_guard import HALT_AFTER_CONSECUTIVE

    assert len(llm.snapshots) == HALT_AFTER_CONSECUTIVE, "收手后不该再调模型"
    assert "已自动停止" in result
    assert "echo" in result
    assert last_exit_reason() == EXIT_TOOL_LOOP_REPEATED

    # 第 3 次的结果末尾带提醒（追加，不替换真实结果）
    third = llm.snapshots[3]  # 第 4 次调用时看到的上下文
    results = [
        b for m in third if isinstance(m.get("content"), list)
        for b in m["content"] if b.get("type") == "tool_result"
    ]
    assert any("[framework-note]" in str(b.get("content")) for b in results)
    # 真实工具输出仍在（提醒是追加，不是替换）
    assert any("echo: same" in str(b.get("content")) for b in results)
    # 第 8 次起不执行，回的是 BLOCKED 合成结果
    assert any("BLOCKED" in str(b.get("content")) for b in results) is False  # 还不到 8
    later = llm.snapshots[8]
    later_results = [
        b for m in later if isinstance(m.get("content"), list)
        for b in m["content"] if b.get("type") == "tool_result"
    ]
    assert any("BLOCKED" in str(b.get("content")) for b in later_results)


@pytest.mark.asyncio
async def test_changed_arguments_reset_the_streak():
    """参数一变就重新计数：交替参数跑满预算也不会被误杀。"""
    responses = [_tool_call(f"t{i}", text=("a" if i % 2 else "b")) for i in range(6)]
    result, llm = await _drive(responses, max_turns=6)

    assert len(llm.snapshots) == 6
    assert "已自动停止" not in (result or "")


@pytest.mark.asyncio
async def test_thinking_blocks_are_echoed_back():
    """Anthropic 带思考：thinking 块（含 signature）必须原样拼回 assistant 消息。"""
    thinking = {"type": "thinking", "thinking": "先看看", "signature": "sig-abc"}
    responses = [
        {
            "content": "",
            "tool_calls": [{"id": "t1", "name": "echo", "input": {"text": "1"}}],
            "thinking_blocks": [thinking],
            "usage": {"input_tokens": 1, "output_tokens": 1},
        },
        {"content": "done", "tool_calls": [], "usage": {"input_tokens": 1, "output_tokens": 1}},
    ]
    result, llm = await _drive(responses, max_turns=4)

    assert result == "done"
    second_call = llm.snapshots[1]
    assistant = next(m for m in second_call if m["role"] == "assistant")
    assert assistant["content"][0] == thinking
    assert assistant["content"][0]["signature"] == "sig-abc"
