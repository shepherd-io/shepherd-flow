"""中断（interrupt C 档）：检查点生效 → 部分结果返回 · Explicit interrupt in the loop.

设计文档：docs/design/message-reliability.md §十二（中断：显式触发）
docs/design/message-reliability.md §十二（C 档：Interrupt 硬打断 —— 仅显式 /stop 触发 / loop 加检查点 /
部分结果返回 / freshness 窗口）

覆盖验收标准（行为用例）：
1. **检查点生效** —— 每轮 LLM 前、每个工具执行前各一例
2. **部分结果返回** —— 返回模型最后留下的文本；为空时回退到最近一段非空输出
3. **不浪费** —— LLM 检查点命中后不再调用 LLM；工具检查点命中后剩余工具不执行
4. **粘住** —— 检查点一旦命中，同一 run 的后续检查点全部退出（不会「停一下又继续」）
5. **可审计** —— 中断落 ``decision_type="interrupt"``（含原因与已完成工具数）
6. **不崩** —— provider 抛异常绝不影响 run
7. **零回归** —— 不传 provider / provider 恒返回 None 时，模型看到的上下文与
   「没有中断能力」时**逐字一致**（检查点不改写任何消息）
8. **上层信号** —— ``last_interrupt_reason()`` 供 PostLoopGuard 分支识别「合法提前退出」
9. **退出原因打标** —— ``last_exit_reason()`` 区分「正常收尾」与「预算耗尽 / 中断」：
   后两者交回的是**中间态 / 部分结果**，上层产出守卫据此跳过或**降级**校验
   （复盘 P0-C：``max_turns`` 用尽出口原本没被排除，中间态文字会被当成最终回复）。

不变量：
- 中断不改变**已完成**工具的结果（tool_result 原文保留、不重放、不补写）
- 中断不编造内容：返回的是模型自己的文本，不拼接工具输出（与 max_turns 出口同纪律）
"""

from __future__ import annotations

import copy

import pytest
from unittest.mock import AsyncMock, patch

from shepherd.core.loop import (
    EXIT_COMPLETED,
    EXIT_INTERRUPTED,
    EXIT_MAX_TURNS_EXHAUSTED,
    INTERRUPT_FRESHNESS_SECONDS,
    agent_loop,
    agent_loop_with_audit,
    last_exit_reason,
    last_interrupt_reason,
)
from shepherd.tools.registry import ToolRegistry
from tool_fixtures import probe_tool


# ── helpers ────────────────────────────────────────────────────────────

def _tool_call_response(turn: int, content: str = "", tools: list[str] | None = None) -> dict:
    names = tools if tools is not None else ["echo"]
    return {
        "content": content,
        "tool_calls": [
            {"id": f"t{turn}_{i}", "name": name, "input": {"text": f"{turn}-{i}"}}
            for i, name in enumerate(names)
        ],
        "usage": {"input_tokens": 10, "output_tokens": 3},
    }


def _text_response(text: str) -> dict:
    return {"content": text, "tool_calls": [], "usage": {"input_tokens": 1, "output_tokens": 1}}


class _CapturingLLM:
    """Fake LLM：记录每次调用收到的 messages（深拷贝）。"""

    def __init__(self, responses: list[dict]):
        self._responses = responses
        self.snapshots: list[list[dict]] = []
        self.mock = AsyncMock()
        self.mock.chat.side_effect = self._chat

    async def _chat(self, messages, **kwargs):
        self.snapshots.append(copy.deepcopy(messages))
        return self._responses[len(self.snapshots) - 1]


class _InterruptProvider:
    """可控中断供给：按调用序号依次返回（用完返回 None），记录被调用次数。"""

    def __init__(self, returns: list):
        self._returns = list(returns)
        self.calls = 0

    def __call__(self):
        self.calls += 1
        if not self._returns:
            return None
        return self._returns.pop(0)


class _RaisingProvider:
    def __init__(self):
        self.calls = 0

    def __call__(self):
        self.calls += 1
        raise RuntimeError("provider boom")


class _FakeAudit:
    def __init__(self):
        self.decisions: list[dict] = []

    def log_decision(self, **kwargs):
        self.decisions.append(kwargs)

    def log_tool_call(self, **kwargs):
        pass

    def log_metrics(self, **kwargs):
        pass


def _registry_with_echo(audit=None, executed: list | None = None) -> ToolRegistry:
    registry = ToolRegistry()

    async def _echo(text: str = "") -> str:
        if executed is not None:
            executed.append(text)
        return f"echo: {text}"

    registry.register(probe_tool("echo", _echo))
    if audit is not None:
        registry._audit_logger = audit
    return registry


async def _run(config, responses, registry, **kwargs):
    llm = _CapturingLLM(responses)
    with patch("shepherd.core.loop.LLM") as llm_cls:
        llm_cls.from_merged_config.return_value = llm.mock
        result = await agent_loop("go", config, registry=registry, **kwargs)
    return result, llm


_CFG = {"model": "test-model", "base_url": "http://localhost", "max_turns": 6}


# ── 1. 检查点：每轮 LLM 前 ─────────────────────────────────────────────

class TestLlmCheckpoint:
    @pytest.mark.asyncio
    async def test_interrupt_before_llm_exits_with_partial_result(self):
        """第 2 轮 LLM 前命中 → 不再调用 LLM，返回第 1 轮留下的部分结果。"""
        executed: list = []
        # 调用序：1=turn1 LLM 前，2=tool1 执行前，3=turn2 LLM 前 ← 命中
        provider = _InterruptProvider([None, None, "stop_command"])
        responses = [
            _tool_call_response(1, "先扫一遍，再改描述。"),
            _text_response("这一轮不该被调用"),
        ]
        result, llm = await _run(
            _CFG, responses, _registry_with_echo(executed=executed),
            interrupt_provider=provider,
        )

        assert len(llm.snapshots) == 1, "LLM 检查点命中后不得再调用 LLM"
        assert result == "先扫一遍，再改描述。", "必须返回部分结果（模型最后留下的文本）"
        assert executed == ["1-0"], "命中前已完成的工具结果保留，不重放"
        assert last_interrupt_reason() == "stop_command"

    @pytest.mark.asyncio
    async def test_partial_falls_back_to_last_non_empty_text(self):
        """中断轮 content 为空 → 回退到最近一段非空输出（不返回空字符串）。"""
        executed: list = []
        provider = _InterruptProvider([None, None, None, None, "stop_command"])
        responses = [
            _tool_call_response(1, "中间结论：已改完 3 处。"),
            _tool_call_response(2, ""),          # 本轮只调工具，没留下文本
            _text_response("不该被调用"),
        ]
        result, llm = await _run(
            _CFG, responses, _registry_with_echo(executed=executed),
            interrupt_provider=provider,
        )

        assert len(llm.snapshots) == 2
        assert result == "中间结论：已改完 3 处。"
        assert executed == ["1-0", "2-0"], "两个工具都已执行完（检查点在其后）"

    @pytest.mark.asyncio
    async def test_interrupt_is_sticky_across_turns(self):
        """粘住：命中后同一 run 不再有任何 LLM 调用 / 工具执行。"""
        executed: list = []
        provider = _InterruptProvider([None, None, "stop_command", None, None])
        responses = [
            _tool_call_response(1, "第一轮"),
            _tool_call_response(2, "第二轮不该跑"),
            _text_response("第三轮不该跑"),
        ]
        result, llm = await _run(
            _CFG, responses, _registry_with_echo(executed=executed),
            interrupt_provider=provider,
        )

        assert len(llm.snapshots) == 1
        assert executed == ["1-0"]
        assert result == "第一轮"


# ── 2. 检查点：每个工具执行前 ──────────────────────────────────────────

class TestToolCheckpoint:
    @pytest.mark.asyncio
    async def test_interrupt_before_tool_skips_the_rest(self):
        """工具批次半途命中 → 剩余工具**不执行**（不产生新的副作用）。"""
        executed: list = []
        # 调用序：1=turn1 LLM 前，2=tool#1 前，3=tool#2 前 ← 命中
        provider = _InterruptProvider([None, None, "stop_command"])
        responses = [_tool_call_response(1, "准备执行三个工具。", tools=["echo", "echo", "echo"])]
        result, llm = await _run(
            _CFG, responses, _registry_with_echo(executed=executed),
            interrupt_provider=provider,
        )

        assert len(llm.snapshots) == 1
        assert executed == ["1-0"], "只执行了第 1 个工具，其余两个不得启动"
        assert result == "准备执行三个工具。"
        assert last_interrupt_reason() == "stop_command"

    @pytest.mark.asyncio
    async def test_tool_checkpoint_audit_records_completed_count(self):
        """审计记录「已完成几个工具 + 原因」——事后能解释「停在哪」。"""
        audit = _FakeAudit()
        provider = _InterruptProvider([None, None, "stop_command"])
        responses = [_tool_call_response(1, "开始。", tools=["echo", "echo"])]
        await _run(
            _CFG, responses, _registry_with_echo(audit=audit),
            interrupt_provider=provider,
        )

        interrupts = [d for d in audit.decisions if d.get("decision_type") == "interrupt"]
        assert len(interrupts) == 1
        entry = interrupts[0]
        assert "stop_command" in entry["context_snapshot"]
        assert "1 tool call(s) completed" in entry["summary"]
        assert entry["turn_number"] == 1


# ── 3. 可审计 ─────────────────────────────────────────────────────────

class TestInterruptAudit:
    @pytest.mark.asyncio
    async def test_interrupt_logged_with_reason_and_turn(self):
        audit = _FakeAudit()
        provider = _InterruptProvider([None, None, "text_prefix:停下"])
        responses = [_tool_call_response(1, "第一轮"), _text_response("不该跑")]
        await _run(
            _CFG, responses, _registry_with_echo(audit=audit),
            interrupt_provider=provider,
        )

        interrupts = [d for d in audit.decisions if d.get("decision_type") == "interrupt"]
        assert len(interrupts) == 1
        assert interrupts[0]["context_snapshot"] == "text_prefix:停下"
        assert interrupts[0]["turn_number"] == 2
        assert "interrupted by explicit user request" in interrupts[0]["summary"]

    @pytest.mark.asyncio
    async def test_no_interrupt_entry_without_request(self):
        """没有中断请求 → 审计里没有任何 interrupt 记录（不产生噪声）。"""
        audit = _FakeAudit()
        responses = [_tool_call_response(1, "第一轮"), _text_response("完成")]
        result, _ = await _run(
            _CFG, responses, _registry_with_echo(audit=audit),
            interrupt_provider=_InterruptProvider([None, None, None]),
        )

        assert result == "完成"
        assert [d for d in audit.decisions if d.get("decision_type") == "interrupt"] == []
        assert last_interrupt_reason() is None

    @pytest.mark.asyncio
    async def test_non_string_truthy_reason_normalised(self):
        """provider 返回非字符串真值 → 归一到 ``user_request``（不写坏审计）。"""
        audit = _FakeAudit()
        provider = _InterruptProvider([True])
        responses = [_text_response("不该跑")]
        result, llm = await _run(
            _CFG, responses, _registry_with_echo(audit=audit), interrupt_provider=provider,
        )

        assert result == ""
        assert len(llm.snapshots) == 0, "第 1 轮 LLM 前就命中 → 一次 LLM 都不调"
        assert last_interrupt_reason() == "user_request"
        assert audit.decisions[-1]["context_snapshot"] == "user_request"


# ── 4. 零回归 / 健壮性 ────────────────────────────────────────────────

class TestNoInterruptPathUnchanged:
    @pytest.mark.asyncio
    async def test_none_provider_matches_absent_provider_verbatim(self):
        """provider 恒返回 None ⇒ 模型看到的上下文与「不传 provider」逐字一致。"""
        responses_base = [_tool_call_response(1, "一"), _text_response("完成")]
        base_result, base_llm = await _run(
            _CFG, responses_base, _registry_with_echo(),
        )

        responses_new = [_tool_call_response(1, "一"), _text_response("完成")]
        new_result, new_llm = await _run(
            _CFG, responses_new, _registry_with_echo(),
            interrupt_provider=_InterruptProvider([None, None, None, None]),
        )

        assert new_result == base_result == "完成"
        assert new_llm.snapshots == base_llm.snapshots, "检查点不得改写任何消息"

    @pytest.mark.asyncio
    async def test_provider_exception_never_breaks_run(self):
        responses = [_tool_call_response(1, "一"), _text_response("照常完成")]
        result, llm = await _run(
            _CFG, responses, _registry_with_echo(),
            interrupt_provider=_RaisingProvider(),
        )

        assert result == "照常完成"
        assert len(llm.snapshots) == 2
        assert last_interrupt_reason() is None

    @pytest.mark.asyncio
    async def test_max_turns_exit_still_works_when_not_interrupted(self):
        """max_turns 出口不受中断实现影响（没有命中就走老路径）。"""
        cfg = {"model": "test-model", "base_url": "http://localhost", "max_turns": 2}
        responses = [_tool_call_response(1, "一"), _tool_call_response(2, "二")]
        result, llm = await _run(
            cfg, responses, _registry_with_echo(),
            interrupt_provider=_InterruptProvider([None, None, None, None]),
        )

        assert len(llm.snapshots) == 2
        assert result == "二"          # 出口 B：回退到最后一段非空输出
        assert last_interrupt_reason() is None

    def test_freshness_window_matches_hermes(self):
        """freshness 窗口与 Hermes 对齐（1 小时）—— 网关侧按它丢弃过期请求。"""
        assert INTERRUPT_FRESHNESS_SECONDS == 3600


# ── 5. 审计路径（flow 场景）转发 ───────────────────────────────────────

class TestAuditedPath:
    @pytest.mark.asyncio
    async def test_agent_loop_with_audit_forwards_interrupt_provider(self):
        audit = _FakeAudit()
        provider = _InterruptProvider([None, None, "stop_command"])
        responses = [_tool_call_response(1, "部分结果"), _text_response("不该跑")]
        llm = _CapturingLLM(responses)
        with patch("shepherd.core.loop.LLM") as llm_cls:
            llm_cls.from_merged_config.return_value = llm.mock
            content, trail = await agent_loop_with_audit(
                "go", _CFG, registry=_registry_with_echo(audit=audit),
                interrupt_provider=provider,
            )

        assert content == "部分结果"
        assert isinstance(trail, list)
        assert len(llm.snapshots) == 1
        assert [d for d in audit.decisions if d["decision_type"] == "interrupt"]


# ── 6. 退出原因打标（复盘 P0-C）────────────────────────────────────────

class TestExitReason:
    """``last_exit_reason()`` —— 让上层分清「这一轮结束了」与「被掐断了」。

    复盘 docs/postmortem/2026-09-26-postloop-guard-false-positive.md §五 P0-C：
    预算耗尽出口交回的是**中间态**文字（模型还在调工具、只是没来得及收尾），
    产出守卫必须据此**跳过或降级**校验，不得当成「声称完成却没做」。
    """

    def test_tag_matches_the_printed_exit_marker(self):
        """打标值 = 日志里的出口标记 ``exit=max_turns_exhausted``（可 grep 对齐）。"""
        assert EXIT_MAX_TURNS_EXHAUSTED == "max_turns_exhausted"

    @pytest.mark.asyncio
    async def test_completed_run_is_tagged_completed(self):
        responses = [_tool_call_response(1, "一"), _text_response("完成")]
        result, _ = await _run(_CFG, responses, _registry_with_echo())

        assert result == "完成"
        assert last_exit_reason() == EXIT_COMPLETED
        assert last_interrupt_reason() is None

    @pytest.mark.asyncio
    async def test_max_turns_exhausted_is_tagged(self):
        """预算用尽 ⇒ 交回的是「最后一段非空输出」，必须打标。

        ⚠️ ``closeout_turns: 0`` 是**刻意关闭预留收尾轮**：默认值为 1 时最后一轮
        不给工具、强制产出文本（于是结果是 ``completed``，见
        ``tests/test_loop_closeout.py``）。本用例验证的是**没有收尾轮**时的旧出口 ——
        预算耗尽仍然必须打标，不能被当成正常收尾。
        """
        cfg = {
            "model": "test-model", "base_url": "http://localhost", "max_turns": 2,
            "runtime": {"closeout_turns": 0},
        }
        responses = [_tool_call_response(1, "一"), _tool_call_response(2, "二")]
        result, llm = await _run(cfg, responses, _registry_with_echo())

        assert len(llm.snapshots) == 2
        assert result == "二"
        assert last_exit_reason() == EXIT_MAX_TURNS_EXHAUSTED

    @pytest.mark.asyncio
    async def test_interrupt_is_tagged_interrupted(self):
        provider = _InterruptProvider([None, None, "stop_command"])
        responses = [_tool_call_response(1, "部分结果"), _text_response("不该跑")]
        await _run(_CFG, responses, _registry_with_echo(), interrupt_provider=provider)

        assert last_exit_reason() == EXIT_INTERRUPTED
        assert last_interrupt_reason() == "stop_command"

    @pytest.mark.asyncio
    async def test_exit_reason_resets_per_run(self):
        """run 起点重置：上一轮的「预算耗尽」绝不串到下一轮的正常收尾上。"""
        cfg_exhaust = {
            "model": "test-model", "base_url": "http://localhost", "max_turns": 1,
        }
        await _run(
            cfg_exhaust, [_tool_call_response(1, "中间态")], _registry_with_echo(),
        )
        assert last_exit_reason() == EXIT_MAX_TURNS_EXHAUSTED

        await _run(_CFG, [_text_response("完成")], _registry_with_echo())
        assert last_exit_reason() == EXIT_COMPLETED
