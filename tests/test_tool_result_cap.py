"""框架级 tool_result 字符上限与截断标记（GitHub #148 核心兜底）。

钉住四件事：

1. ``runtime.tool_result_max_chars`` 单源在 ``config_loader.DEFAULT_CONFIG``，
   默认 65536，schema 登记且 min=256，validate 对非法值报 VALUE_INVALID；
2. ``cap_tool_result_content``：≤ 上限逐字不变；超限保头 + 保尾，中间插入
   可机读标记（原始字符数、实际 head/tail 数），最终长度含标记 ≤ 上限；
3. 配置覆盖生效；非法 / 非正值在 resolver 里回落内置默认（不静默变 0）；
4. 轻量 loop 模拟：多个 tool_result 中只有超大的那个被截断，message 结构与
   call_id 不变，reporter 仍拿到完整工具结果；steer 拼接后最终字段仍受限。
"""

from __future__ import annotations

import copy
import re
from unittest.mock import AsyncMock, patch

import pytest

from shepherd.config_loader import (
    DEFAULT_CONFIG,
    DEFAULT_TOOL_RESULT_MAX_CHARS,
    TOOL_RESULT_MAX_CHARS_MIN,
)
from shepherd.config_schema import CONFIG_SCHEMA
from shepherd.config_validator import validate_config
from shepherd.core.loop import (
    STEER_MARKER_CLOSE,
    STEER_MARKER_OPEN,
    TOOL_RESULT_TRUNCATED_TAG,
    agent_loop_outcome,
    cap_tool_result_content,
    resolve_tool_result_max_chars,
    set_locale,
)
from shepherd.tools.registry import ToolRegistry
from tool_fixtures import probe_tool

_MARKER_RE = re.compile(
    r"\[TOOL_RESULT_TRUNCATED original_chars=(\d+) head_chars=(\d+) "
    r"tail_chars=(\d+) max_chars=(\d+)\]"
)


# ══════════════════════════════════════════════════════════════════════
# 1. 配置：单源 / schema / 校验 / resolver
# ══════════════════════════════════════════════════════════════════════

def test_default_is_single_sourced():
    assert DEFAULT_CONFIG["runtime"]["tool_result_max_chars"] == 65536
    assert DEFAULT_TOOL_RESULT_MAX_CHARS == 65536
    spec = CONFIG_SCHEMA["runtime.tool_result_max_chars"]
    assert spec.types == ("int",)
    assert spec.min == 256
    assert spec.min == TOOL_RESULT_MAX_CHARS_MIN
    assert spec.writable_by == "agent"


def test_resolver_precedence_and_override():
    assert resolve_tool_result_max_chars({}) == DEFAULT_TOOL_RESULT_MAX_CHARS
    assert resolve_tool_result_max_chars({"tool_result_max_chars": 1024}) == 1024
    assert (
        resolve_tool_result_max_chars(
            {"runtime": {"tool_result_max_chars": 512}, "tool_result_max_chars": 4096}
        )
        == 512
    )
    assert resolve_tool_result_max_chars({"runtime": {"tool_result_max_chars": 256}}) == 256


def test_resolver_invalid_values_fall_back_not_zero():
    for bad in (0, -1, 100, 255, "abc", 1.5, True, False, None):
        value = resolve_tool_result_max_chars({"runtime": {"tool_result_max_chars": bad}})
        assert value == DEFAULT_TOOL_RESULT_MAX_CHARS, bad
        assert value != 0


def _valid_cfg_with_cap(value):
    return {
        "profile": {"id": "tester", "name": "Tester"},
        "model": {"default": "m1", "api_key_env": "TEST_KEY"},
        "deployment": {"gateway_mode": "shared"},
        "security": {"approval_mode": "smart"},
        "runtime": {"tool_result_max_chars": value},
    }


def _cap_issues(cfg):
    return [e for e in validate_config(cfg) if e.path == "runtime.tool_result_max_chars"]


def test_validate_accepts_valid_and_min_boundary():
    assert _cap_issues(_valid_cfg_with_cap(256)) == []
    assert _cap_issues(_valid_cfg_with_cap(DEFAULT_TOOL_RESULT_MAX_CHARS)) == []


@pytest.mark.parametrize("bad", [0, -5, 255, "abc", 1.5, True])
def test_validate_rejects_invalid_values(bad):
    issues = _cap_issues(_valid_cfg_with_cap(bad))
    errors = [e for e in issues if e.severity == "error"]
    assert errors, bad
    assert errors[0].code == "VALUE_INVALID"


# ══════════════════════════════════════════════════════════════════════
# 2. 截断函数：小结果逐字不变，大结果有限且可解析
# ══════════════════════════════════════════════════════════════════════

def test_small_content_is_verbatim():
    small = "hello 世界\nsecond line"
    assert cap_tool_result_content(small, 65536) is small
    exactly = "x" * 500
    assert cap_tool_result_content(exactly, 500) == exactly


def test_over_limit_truncates_with_marker_and_keeps_head_tail():
    limit = 256
    content = "HEAD-" + "".join(str(i % 10) for i in range(2000)) + "-TAIL"
    out = cap_tool_result_content(content, limit)

    assert len(out) <= limit
    assert TOOL_RESULT_TRUNCATED_TAG in out
    assert "输出已截断，请缩小查询范围/分段读取" in out
    m = _MARKER_RE.search(out)
    assert m, out
    original, head, tail, marker_limit = (int(x) for x in m.groups())
    assert original == len(content)
    assert marker_limit == limit
    assert head > 0 and tail > 0
    assert out.startswith(content[:head])
    assert out.endswith(content[-tail:])
    assert out.startswith("HEAD-")
    assert out.endswith("-TAIL")
    assert len(out) == head + tail + len(out[head : len(out) - tail])


def test_huge_content_respects_limit_for_default_and_small_caps():
    content = "A" * 500_000 + "Z"
    for limit in (256, 512, 4096, DEFAULT_TOOL_RESULT_MAX_CHARS):
        out = cap_tool_result_content(content, limit)
        assert len(out) <= limit
        m = _MARKER_RE.search(out)
        assert m
        assert int(m.group(1)) == len(content)
        assert int(m.group(2)) > 0 and int(m.group(3)) > 0
        assert out.startswith("A")
        assert out.endswith("Z")


# ══════════════════════════════════════════════════════════════════════
# 3. 轻量 loop 模拟：只有超大的 tool_result 被截断
# ══════════════════════════════════════════════════════════════════════

def _tool_call_response(calls: list[dict]) -> dict:
    return {
        "content": "",
        "tool_calls": calls,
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


class _CapturingLLM:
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


class _RecordingReporter:
    def __init__(self) -> None:
        self.done: list[tuple[str, str]] = []

    def tool_called(self, *args, **kwargs) -> None:
        return None

    def tool_done(self, name, args, elapsed_ms=0, result="", force=False, call_id=None) -> None:
        self.done.append((name, result))


def _registry(big_text: str) -> ToolRegistry:
    registry = ToolRegistry()

    async def _big(text: str = "") -> str:
        return big_text

    async def _small(text: str = "") -> str:
        return f"tiny:{text}"

    registry.register(probe_tool("big", _big))
    registry.register(probe_tool("small", _small))
    return registry


def _tool_result_blocks(messages: list[dict]) -> list[dict]:
    for msg in messages:
        if msg.get("role") != "user":
            continue
        content = msg.get("content")
        if isinstance(content, list) and any(
            isinstance(b, dict) and b.get("type") == "tool_result" for b in content
        ):
            return [b for b in content if isinstance(b, dict) and b.get("type") == "tool_result"]
    raise AssertionError("no tool_result message captured")


async def _run(
    config: dict,
    responses: list[dict],
    big_text: str,
    *,
    reporter=None,
    steer_text=None,
):
    llm = _CapturingLLM(responses)
    with patch("shepherd.core.loop.LLM") as llm_cls:
        llm_cls.from_merged_config.return_value = llm.mock
        outcome = await agent_loop_outcome(
            "go",
            config,
            registry=_registry(big_text),
            reporter=reporter,
            steer_text=steer_text,
        )
    return outcome, llm


@pytest.fixture(autouse=True)
def _en_locale():
    set_locale("en")
    yield
    set_locale("en")


@pytest.mark.asyncio
async def test_loop_caps_only_the_oversized_tool_result():
    limit = 512
    big_text = "BIG-HEAD-" + ("B" * 5000) + "-BIG-TAIL"
    config = {
        "model": "test-model",
        "base_url": "http://localhost",
        "runtime": {"tool_result_max_chars": limit},
    }
    responses = [
        _tool_call_response(
            [
                {"id": "call-big", "name": "big", "input": {"text": "x"}},
                {"id": "call-small", "name": "small", "input": {"text": "ok"}},
            ]
        ),
        _text_response("done"),
    ]
    reporter = _RecordingReporter()
    outcome, llm = await _run(
        config, responses, big_text, reporter=reporter
    )

    assert outcome.text == "done"
    blocks = _tool_result_blocks(llm.calls[1]["messages"])
    assert [b["tool_use_id"] for b in blocks] == ["call-big", "call-small"]

    big_content, small_content = blocks[0]["content"], blocks[1]["content"]
    assert small_content == "tiny:ok", "小结果逐字保持"
    assert len(big_content) <= limit
    m = _MARKER_RE.search(big_content)
    assert m and int(m.group(1)) == len(big_text)
    assert big_content.startswith("BIG-HEAD-")
    assert big_content.endswith("-BIG-TAIL")

    # reporter 仍拿到完整工具结果（截断只约束进入 messages 的那份 content）
    done = dict(reporter.done)
    assert done["big"] == big_text
    assert done["small"] == "tiny:ok"


@pytest.mark.asyncio
async def test_loop_respects_profile_config_override_and_steer():
    limit = 1024
    big_text = "BIG-" + ("X" * 4000) + "-END"
    config = {
        "model": "test-model",
        "base_url": "http://localhost",
        "runtime": {"tool_result_max_chars": limit, "max_turns": 6},
    }
    responses = [
        _tool_call_response(
            [{"id": "call-big", "name": "big", "input": {"text": "x"}}]
        ),
        _text_response("done"),
    ]
    outcome, llm = await _run(
        config, responses, big_text, steer_text="please adjust"
    )
    assert outcome.text == "done"
    blocks = _tool_result_blocks(llm.calls[1]["messages"])
    content = blocks[0]["content"]
    assert len(content) <= limit
    assert TOOL_RESULT_TRUNCATED_TAG in content
    assert STEER_MARKER_OPEN in content
    assert STEER_MARKER_CLOSE in content
    assert content.endswith(STEER_MARKER_CLOSE)
