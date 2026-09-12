"""末段提醒与收尾兜底测试 · end-of-budget reminders + exit-B fallback.

设计文档：预算末段提醒与收尾兜底（阈值 8/4/2 · 方案 C 文案 · 出口 B 兜底）

覆盖验收标准（1/2/3/4/5 项 —— 行为验证写成用例，改阈值时不会回归失败）：

功能：
1. **触发正确性** —— 超过 8 轮的任务，提醒在剩余 8 / 4 / 2 时各出现一次
2. **不触发** —— 短任务零提醒（不干扰短任务）
3. **内容正确** —— 注入文本里不出现总步数
4. **来源标注** —— 每条提醒都以 ``[framework-reminder]`` 开头
5. **兜底生效** —— 「最后一轮在调工具」时出口 B 返回非空

不变量：
- 提醒是**额外追加**的一条消息 —— 不替换 tool_result、不改写工具调用
- 每档只触发一次、一轮最多注一条（``==`` 精确相等，不是 ``<=``）
"""

from __future__ import annotations

import copy

import pytest
from unittest.mock import AsyncMock, patch

from shepherd.context.comparator import (
    FRAMEWORK_INJECTION_PREFIX,
    is_framework_injection,
)
from shepherd.core.loop import (
    REMINDER_TEXTS,
    REMINDER_THRESHOLDS,
    agent_loop,
    reminder_text,
)
from shepherd.tools.registry import ToolRegistry


# ── helpers ────────────────────────────────────────────────────────────

def _tool_call_response(turn: int, content: str = "") -> dict:
    """A response that keeps calling a tool (loop won't converge)."""
    return {
        "content": content,
        "tool_calls": [
            {"id": f"t{turn}", "name": "echo", "input": {"text": str(turn)}}
        ],
        "usage": {"input_tokens": 10, "output_tokens": 3},
    }


def _text_response(text: str) -> dict:
    return {
        "content": text,
        "tool_calls": [],
        "usage": {"input_tokens": 10, "output_tokens": 3},
    }


def _reminder_texts_in(snapshot: list[dict]) -> list[str]:
    """Extract framework-reminder texts from one captured messages snapshot."""
    found: list[str] = []
    for msg in snapshot:
        content = msg.get("content")
        if not isinstance(content, list):
            continue
        for block in content:
            if not isinstance(block, dict) or block.get("type") != "text":
                continue
            text = str(block.get("text", ""))
            if text.startswith(FRAMEWORK_INJECTION_PREFIX):
                found.append(text)
    return found


class _CapturingLLM:
    """Fake LLM that records the messages it was called with, per call."""

    def __init__(self, responses: list[dict]):
        self._responses = responses
        self.snapshots: list[list[dict]] = []
        self.mock = AsyncMock()
        self.mock.chat.side_effect = self._chat

    async def _chat(self, messages, **kwargs):
        self.snapshots.append(copy.deepcopy(messages))
        return self._responses[len(self.snapshots) - 1]


def _registry_with_echo() -> ToolRegistry:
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


async def _run(config: dict, responses: list[dict]) -> tuple[str, _CapturingLLM]:
    llm = _CapturingLLM(responses)
    with patch("shepherd.core.loop.LLM") as llm_cls:
        llm_cls.from_merged_config.return_value = llm.mock
        result = await agent_loop("go", config, registry=_registry_with_echo())
    return result, llm


# ── 1. 触发正确性 ───────────────────────────────────────

class TestReminderTriggering:
    @pytest.mark.asyncio
    async def test_three_thresholds_fire_exactly_once_each(self):
        """长任务（12 轮，全部工具调用）→ 8 / 4 / 2 各注入一次，共 3 条。

        提醒一旦注入就留在 messages 里（有意为之：模型必须能从历史读回它），
        所以「只发一次」的判定 = **首次出现位置唯一** + **任一快照内不重复**。
        """
        max_turns = 12
        config = {
            "model": "test-model",
            "base_url": "http://localhost",
            "max_turns": max_turns,
        }
        responses = [_tool_call_response(i) for i in range(1, max_turns + 1)]
        _, llm = await _run(config, responses)

        assert len(llm.snapshots) == max_turns

        first_seen: dict[str, int] = {}
        for idx, snapshot in enumerate(llm.snapshots):
            texts = _reminder_texts_in(snapshot)
            # 同一快照内不得重复注入（一轮最多注一条 + 每档一次）
            assert len(texts) == len(set(texts)), f"duplicate injection at call {idx}"
            for text in texts:
                first_seen.setdefault(text, idx)

        # 三条提醒都在，且首次出现位置各不相同（每档只触发一次）
        assert len(first_seen) == 3, f"expected 3 distinct reminders, got {first_seen}"
        # 触发位置：turn 4 → 剩余 8（下一次调用看到，idx=4）
        #           turn 8 → 剩余 4（idx=8）
        #           turn 10 → 剩余 2（idx=10）
        assert first_seen[reminder_text(8)] == 4
        assert first_seen[reminder_text(4)] == 8
        assert first_seen[reminder_text(2)] == 10

        # 跑完后历史里正好 3 条提醒（不是 0 条、不是每轮一条）
        final_texts = _reminder_texts_in(llm.snapshots[-1])
        assert len(final_texts) == 3

    @pytest.mark.asyncio
    async def test_reminder_carries_remaining_turns_value(self):
        """每档文案描述的是**剩余**轮次，与触发时的剩余量一致。"""
        max_turns = 12
        config = {
            "model": "test-model",
            "base_url": "http://localhost",
            "max_turns": max_turns,
        }
        responses = [_tool_call_response(i) for i in range(1, max_turns + 1)]
        _, llm = await _run(config, responses)

        threshold_of = {text: t for t, text in REMINDER_TEXTS.items()}
        first_seen: dict[str, int] = {}
        for idx, snapshot in enumerate(llm.snapshots):
            for text in _reminder_texts_in(snapshot):
                first_seen.setdefault(text, idx)

        assert len(first_seen) == 3
        for text, idx in first_seen.items():
            threshold = threshold_of[text]
            assert threshold in REMINDER_THRESHOLDS
            # 剩余量 = 预算 - 已用完的轮次；提醒在该轮工具结果之后注入
            assert max_turns - idx == threshold


# ── 2. 不触发（短任务零干扰）────────────────────────────

class TestNoReminderForShortRuns:
    @pytest.mark.asyncio
    async def test_task_finishing_in_three_turns_gets_no_reminder(self):
        """默认预算（60）下 3 轮完成的任务 → 零提醒。"""
        config = {"model": "test-model", "base_url": "http://localhost"}
        responses = [
            _tool_call_response(1),
            _tool_call_response(2),
            _text_response("done early"),
        ]
        result, llm = await _run(config, responses)

        assert result == "done early"
        assert len(llm.snapshots) == 3
        for snapshot in llm.snapshots:
            assert _reminder_texts_in(snapshot) == []

    @pytest.mark.asyncio
    async def test_no_reminder_when_budget_never_reaches_threshold(self):
        """预算耗尽但剩余量从未等于 8/4/2（如 max_turns=6 的收敛任务）。"""
        config = {
            "model": "test-model",
            "base_url": "http://localhost",
            "max_turns": 6,
        }
        responses = [_tool_call_response(i) for i in range(1, 7)]
        _, llm = await _run(config, responses)

        # 剩余量依次为 5/4/3/2/1/0 —— 4 和 2 命中阈值
        texts = [t for s in llm.snapshots for t in _reminder_texts_in(s)]
        assert reminder_text(4) in texts
        assert reminder_text(8) not in texts


# ── 3. 内容正确（不出现总步数）──────────────────────────

class TestReminderContent:
    def test_thresholds_match_text_table(self):
        """阈值表与文案表必须同源（防止改了一处忘了另一处）。"""
        assert REMINDER_THRESHOLDS == [8, 4, 2]
        assert set(REMINDER_TEXTS) == set(REMINDER_THRESHOLDS)
        assert REMINDER_THRESHOLDS == sorted(REMINDER_THRESHOLDS, reverse=True)

    def test_unknown_threshold_has_no_text(self):
        """未知档位返回空字符串（调用方据此不注入，绝不追加空消息）。"""
        assert reminder_text(7) == ""
        assert reminder_text(0) == ""

    @pytest.mark.asyncio
    async def test_no_total_budget_in_injected_text(self, capsys):
        """注入文本里不出现总步数（配额效应）；只出现剩余轮次。"""
        max_turns = 12
        config = {
            "model": "test-model",
            "base_url": "http://localhost",
            "max_turns": max_turns,
        }
        responses = [_tool_call_response(i) for i in range(1, max_turns + 1)]
        _, llm = await _run(config, responses)
        capsys.readouterr()

        injected = _reminder_texts_in(llm.snapshots[-1])
        assert len(injected) == 3
        for text in injected:
            assert str(max_turns) not in text, f"total budget leaked: {text!r}"
            assert f"/{max_turns}" not in text
            assert "total" not in text.lower()

    def test_texts_are_short_enough(self):
        """提醒本身占 context —— 单条 < 400 字符（约 50 词的设计上限）。"""
        for threshold, text in REMINDER_TEXTS.items():
            assert len(text) < 400, f"threshold {threshold} text too long"


# ── 4. 来源标注 ─────────────────────────────────────────

class TestSourceLabelling:
    def test_every_text_is_prefixed(self):
        for text in REMINDER_TEXTS.values():
            assert text.startswith(FRAMEWORK_INJECTION_PREFIX)

    @pytest.mark.asyncio
    async def test_injected_messages_are_labelled(self):
        """注入到 messages 的每一条提醒都以前缀开头（标源，不当用户输入）。"""
        max_turns = 12
        config = {
            "model": "test-model",
            "base_url": "http://localhost",
            "max_turns": max_turns,
        }
        responses = [_tool_call_response(i) for i in range(1, max_turns + 1)]
        _, llm = await _run(config, responses)

        for snapshot in llm.snapshots:
            for text in _reminder_texts_in(snapshot):
                assert text.startswith(FRAMEWORK_INJECTION_PREFIX)

        # 识别侧（context checker 用）必须认得这个前缀
        assert is_framework_injection({
            "role": "user",
            "content": [{"type": "text", "text": reminder_text(8)}],
        })
        assert is_framework_injection({
            "role": "user", "content": reminder_text(4),
        })
        assert not is_framework_injection({"role": "user", "content": "real user input"})
        assert not is_framework_injection({
            "role": "user",
            "content": [{"type": "text", "text": "real user input"}],
        })


# ── 5. 出口 B 兜底 ──────────────────────────────────────

class TestExitBFallback:
    @pytest.mark.asyncio
    async def test_fallback_returns_last_non_empty_content(self):
        """最后一轮在调工具 → 出口 B 返回最后一段非空输出（不是空字符串）。"""
        config = {
            "model": "test-model",
            "base_url": "http://localhost",
            "max_turns": 3,
        }
        responses = [
            _tool_call_response(1, content="partial: found the root cause"),
            _tool_call_response(2, content=""),
            _tool_call_response(3, content=""),
        ]
        result, _ = await _run(config, responses)

        assert result == "partial: found the root cause"
        assert result != ""

    @pytest.mark.asyncio
    async def test_last_turn_content_still_wins(self):
        """最后一轮有内容 → 返回这一轮的内容（兜底不覆盖正常返回值）。"""
        config = {
            "model": "test-model",
            "base_url": "http://localhost",
            "max_turns": 2,
        }
        responses = [
            _tool_call_response(1, content="early"),
            _tool_call_response(2, content="final turn text"),
        ]
        result, _ = await _run(config, responses)

        assert result == "final turn text"

    @pytest.mark.asyncio
    async def test_no_fallback_available_returns_empty(self, capsys):
        """全程无任何非空输出 → 返回空字符串（不编造内容），日志如实区分。"""
        config = {
            "model": "test-model",
            "base_url": "http://localhost",
            "max_turns": 2,
        }
        responses = [
            _tool_call_response(1, content=""),
            _tool_call_response(2, content=""),
        ]
        result, _ = await _run(config, responses)
        out = capsys.readouterr().out

        assert result == ""
        assert "no fallback available" in out


# ── 不变量：不改写工具调用 / 不替换 tool_result ──────────

class TestAuditInvariants:
    @pytest.mark.asyncio
    async def test_tool_result_untouched_and_call_count_unchanged(self):
        """tool_result 内容不被改动；提醒不改变工具调用次数与顺序。"""
        max_turns = 12
        config = {
            "model": "test-model",
            "base_url": "http://localhost",
            "max_turns": max_turns,
        }
        responses = [_tool_call_response(i) for i in range(1, max_turns + 1)]
        _, llm = await _run(config, responses)

        # 每次调用都恰好多了「一条」工具结果（提醒是额外追加，不是替换）
        for idx, snapshot in enumerate(llm.snapshots):
            tool_results = [
                b
                for m in snapshot
                for b in (m.get("content") or [])
                if isinstance(b, dict) and b.get("type") == "tool_result"
            ]
            assert len(tool_results) == idx  # 第 idx 次调用前已执行 idx 个工具
            if idx == 0:
                continue
            assert tool_results[-1]["content"] == f"echo: {idx}"
            assert tool_results[-1]["tool_use_id"] == f"t{idx}"

        # 每轮都是 1 次 echo 调用 → 共 max_turns 次（提醒不增不减）
        assert len(llm.snapshots) == max_turns
