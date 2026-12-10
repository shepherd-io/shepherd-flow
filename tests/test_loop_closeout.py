"""预留收尾轮（gate 2）—— 最后 N 轮不给工具，强制产出文本。

设计：``docs/design/core-loop.md`` §十一「轮次预算与异常出口」。

要修的病（GitHub #17）：轮次预算耗尽时，模型常常**最后一轮还在调工具**，于是
交回来的是空串或中途叙述，投递层只能拿中间态当最终回复，还盖上一个 ✅。

机制：``runtime.closeout_turns``（默认 1）。预算是 ``max_turns`` 时，前
``max_turns - reserve`` 轮照常给工具，最后 ``reserve`` 轮**省略 ``tools`` 字段**
（不是传 ``tools=[]`` —— 部分 OpenAI 兼容层对空数组直接 400）。
若收尾轮模型仍然不说话，loop 用 ``tool_counts`` + 病因文案补齐，**空串绝不进投递层**。

provider 矩阵（验收要求）：OpenAI 兼容方言与 Anthropic 方言（DeepSeek 走这条）
都必须「不带 tools 字段」而不是「带一个空数组」。
"""

from __future__ import annotations

import copy

import pytest
from unittest.mock import AsyncMock, patch

import shepherd.core.loop as loop_mod
from shepherd.core.llm import LLM
from shepherd.core.loop import (
    EXIT_COMPLETED,
    EXIT_MAX_TURNS_EXHAUSTED,
    agent_loop_outcome,
    resolve_closeout_turns,
    set_locale,
)
from shepherd.locales import LocaleManager
from shepherd.tools.registry import ToolRegistry
from tool_fixtures import probe_tool


# ══════════════════════════════════════════════════════════════════════
# 夹具
# ══════════════════════════════════════════════════════════════════════

def _tool_call_response(turn: int, content: str = "") -> dict:
    return {
        "content": content,
        "tool_calls": [
            {"id": f"t{turn}", "name": "echo", "input": {"text": f"{turn}"}},
        ],
        "usage": {"input_tokens": 10, "output_tokens": 3},
        "finish_reason": "tool_calls",
    }


def _text_response(text: str) -> dict:
    return {
        "content": text,
        "tool_calls": [],
        "usage": {"input_tokens": 1, "output_tokens": 1},
        "finish_reason": "end_turn",
    }


def _empty_response() -> dict:
    return {
        "content": "",
        "tool_calls": [],
        "usage": {"input_tokens": 1, "output_tokens": 0},
        "finish_reason": "",
    }


class _CapturingLLM:
    """假 LLM：逐次记录**入参关键词**（``tools`` 是本次的判据）与 messages。"""

    def __init__(self, responses: list[dict]) -> None:
        self._responses = responses
        self.calls: list[dict] = []
        self.mock = AsyncMock()
        self.mock.chat.side_effect = self._chat

    async def _chat(self, messages, tools=None, system=None):
        self.calls.append(
            {"messages": copy.deepcopy(messages), "tools": tools, "system": system}
        )
        return self._responses[len(self.calls) - 1]


def _registry(executed: list | None = None) -> ToolRegistry:
    registry = ToolRegistry()

    async def _echo(text: str = "") -> str:
        if executed is not None:
            executed.append(text)
        return f"echo: {text}"

    registry.register(probe_tool("echo", _echo))
    return registry


async def _run(
    config: dict, responses: list[dict], executed: list | None = None,
):
    llm = _CapturingLLM(responses)
    with patch("shepherd.core.loop.LLM") as llm_cls:
        llm_cls.from_merged_config.return_value = llm.mock
        outcome = await agent_loop_outcome(
            "go", config, registry=_registry(executed),
        )
    return outcome, llm


_CFG = {"model": "test-model", "base_url": "http://localhost"}


@pytest.fixture(autouse=True)
def _zh_locale():
    set_locale("zh")
    yield
    set_locale("en")


# ══════════════════════════════════════════════════════════════════════
# 1. 配置解析
# ══════════════════════════════════════════════════════════════════════

def test_resolve_closeout_turns_precedence():
    """三层取值：``runtime`` > 顶层 > 内置默认（1）；非法 / ≤0 收敛为 0。"""
    assert resolve_closeout_turns({}) == 1, "默认预留 1 轮（gate 2 默认开启）"
    assert resolve_closeout_turns({"closeout_turns": 2}) == 2
    assert resolve_closeout_turns(
        {"runtime": {"closeout_turns": 3}, "closeout_turns": 9}
    ) == 3
    assert resolve_closeout_turns({"runtime": {"closeout_turns": 0}}) == 0
    assert resolve_closeout_turns({"runtime": {"closeout_turns": -2}}) == 0
    assert resolve_closeout_turns({"runtime": {"closeout_turns": "abc"}}) == 1


# ══════════════════════════════════════════════════════════════════════
# 2. 收尾轮真的「不给工具」
# ══════════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_last_turn_omits_tools_and_forces_text():
    """预算 3 轮 ⇒ 前 2 轮给工具，第 3 轮 ``tools=None``（省略字段）。"""
    config = {**_CFG, "max_turns": 3}
    responses = [
        _tool_call_response(1, "先看看"),
        _tool_call_response(2, "再看一眼"),
        _text_response("结论：改完了。"),
    ]
    outcome, llm = await _run(config, responses)

    assert len(llm.calls) == 3
    assert llm.calls[0]["tools"], "主循环前几轮必须给工具"
    assert llm.calls[1]["tools"], "主循环前几轮必须给工具"
    assert llm.calls[2]["tools"] is None, "收尾轮必须省略 tools（不是空数组）"

    assert outcome.exit_reason == EXIT_COMPLETED, "收尾轮逼出了文本 ⇒ 算正常收尾"
    assert outcome.text == "结论：改完了。"
    assert outcome.tool_counts == {"echo": 2}
    assert outcome.remaining == 0

    # 收尾轮的框架消息：来源标注 + 明确的「只输出结论」
    closeout_note = llm.calls[2]["messages"][-1]
    text = closeout_note["content"][0]["text"]
    assert text == LocaleManager("zh").t("loop.closeout_nudge")
    assert text.startswith(loop_mod.FRAMEWORK_INJECTION_PREFIX)


@pytest.mark.asyncio
async def test_closeout_turn_ignores_tool_calls_returned_anyway(capsys):
    """个别兼容层仍可能吐工具块 ⇒ 收尾轮**忽略**它，不让它变回工具循环。"""
    config = {**_CFG, "max_turns": 2}
    executed: list = []
    responses = [
        _tool_call_response(1, ""),
        {**_tool_call_response(2, "收尾文字"), "finish_reason": "tool_calls"},
    ]
    outcome, llm = await _run(config, responses, executed=executed)

    out = capsys.readouterr().out
    assert len(llm.calls) == 2
    assert "close-out turn returned 1 tool_call(s)" in out
    assert executed == ["1"], "收尾轮的伪工具块不得执行"
    assert outcome.exit_reason == EXIT_COMPLETED
    assert outcome.text == "收尾文字"
    assert outcome.tool_counts == {"echo": 1}, "只统计真正执行过的那一次"


# ══════════════════════════════════════════════════════════════════════
# 3. 收尾轮仍然不说话 ⇒ 机器摘要补齐（不交空串给投递层）
# ══════════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_zero_text_run_returns_cause_text_not_empty_string():
    """零文字预算耗尽 ⇒ 交回「轮次耗尽」文案（非空串），出口打 max_turns。"""
    config = {**_CFG, "max_turns": 2}
    responses = [_tool_call_response(1, ""), _empty_response()]
    outcome, llm = await _run(config, responses)

    assert len(llm.calls) == 2
    assert outcome.exit_reason == EXIT_MAX_TURNS_EXHAUSTED
    assert outcome.text, "空串绝不进投递层"
    assert "轮次预算耗尽" in outcome.text
    assert "轮次" in outcome.text
    assert outcome.tool_counts == {"echo": 1}


# ══════════════════════════════════════════════════════════════════════
# 4. 关闭预留 ⇒ 旧行为（零回归）
# ══════════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_closeout_zero_keeps_legacy_budget_behaviour():
    """``closeout_turns: 0`` ⇒ 每一轮都给工具，预算耗尽出口与改动前一致。"""
    config = {**_CFG, "max_turns": 2, "runtime": {"closeout_turns": 0}}
    responses = [_tool_call_response(1, "一"), _tool_call_response(2, "二")]
    outcome, llm = await _run(config, responses)

    assert len(llm.calls) == 2
    assert all(call["tools"] for call in llm.calls), "关闭预留后每轮都有工具"
    assert outcome.exit_reason == EXIT_MAX_TURNS_EXHAUSTED
    assert outcome.text == "二", "旧兜底：最后一段非空输出"


# ══════════════════════════════════════════════════════════════════════
# 5. provider 矩阵：省略字段 vs 空数组
# ══════════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("api_style", "base_url", "label"),
    [
        ("openai_chat", "https://api.example.com/v1", "OpenAI 兼容"),
        ("anthropic", "https://api.deepseek.com/anthropic", "Anthropic 方言 / DeepSeek"),
    ],
)
async def test_payload_has_no_tools_field_when_tools_none(api_style, base_url, label):
    """无工具调用时，请求体里**没有** ``tools`` 键（比 ``tools: []`` 兼容面宽）。"""
    llm = LLM("m", base_url, "k", api_style, 1024)
    seen: dict = {}

    async def _fake_post(url, payload):  # noqa: ANN001
        seen.update(payload)
        if api_style == "openai_chat":
            return {
                "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1},
            }
        return {
            "content": [{"type": "text", "text": "ok"}],
            "stop_reason": "end_turn",
            "usage": {"input_tokens": 1, "output_tokens": 1},
        }

    llm._post = _fake_post  # type: ignore[assignment]
    await llm.chat([{"role": "user", "content": "hi"}], tools=None, system="sys")

    assert seen, label
    assert "tools" not in seen, f"{label}: 不得出现 tools 键（空数组会被部分兼容层 400）"
    assert "tool_choice" not in seen, f"{label}: 未声明工具就不该带 tool_choice"
