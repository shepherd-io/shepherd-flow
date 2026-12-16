"""工具失败只阻断依赖步骤 + 停止原因可区分（GitHub #135）。

覆盖验收点（Phase 1）：
  A. 提示词：ENFORCEMENT_BASE 的失败指引从「失败=全停」改为「失败=只停依赖步骤」，
     保留反捏造/反跳步、检查点保持关闭、权限/审批硬边界、写超时先对账、有界重试；
     旧的万能停止指引不再出现，且各模型族注入都带上新文案。
  B. 运行时：``RunOutcome`` 增加 ``stop_reason`` / ``tool_failures`` /
     ``last_tool_error``（**不改** ``exit_reason`` 语义）；模型遇错即停 ⇒
     ``model_stop_after_tool_error``；遇错后先调诊断工具再收尾 ⇒ ``model_stop``；
     预算耗尽仍 ``max_turns_exhausted``；并行组下错误统计正确、顺序不串轮；
     错误摘要一行截断、不泄露多行 stderr；网关 result dict 带上新字段。
"""

from __future__ import annotations

import copy
import os

import pytest
from unittest.mock import AsyncMock, patch

import shepherd.core.loop as loop_mod
from shepherd.core.loop import (
    EXIT_COMPLETED,
    EXIT_CONTEXT_OVERFLOW,
    EXIT_EMPTY_CONTENT,
    EXIT_INTERRUPTED,
    EXIT_MAX_TURNS_EXHAUSTED,
    EXIT_TOOL_LOOP_REPEATED,
    STOP_CONTEXT_BUDGET,
    STOP_INTERRUPTED,
    STOP_MAX_TURNS_EXHAUSTED,
    STOP_MODEL_STOP,
    STOP_MODEL_STOP_AFTER_TOOL_ERROR,
    STOP_OTHER,
    TOOL_ERROR_SUMMARY_MAX_CHARS,
    RunOutcome,
    agent_loop_outcome,
    stop_reason_for_exit_reason,
)
from shepherd.gateway.adapter_base import (
    InboundMessage,
    PlatformAdapter,
    PlatformUser,
    SendResult,
)
from shepherd.gateway.core import ContextAssembler, GatewayCore, SessionManager
from shepherd.gateway.delivery import DeliveryEngine
from shepherd.gateway.router import AgentRouter
from shepherd.gateway.tool_use_enforcer import (
    ENFORCEMENT_BASE,
    EnforcerConfig,
    ToolUseEnforcer,
)
from shepherd.tools.registry import ToolRegistry
from tool_fixtures import probe_tool


# ══════════════════════════════════════════════════════════════════════
# A. 提示词：失败只阻断依赖步骤 · Scoped failure guidance
# ══════════════════════════════════════════════════════════════════════

class TestScopedFailurePrompt:
    def test_base_has_scoped_failure_guidance(self):
        for phrase in (
            "如实报告原始错误",
            "只停依赖步骤",
            "允许安全诊断",
            "有界重试",
            "先对账",
            "权限拒绝与人工审批是硬边界",
            "未验证前检查点保持关闭",
        ):
            assert phrase in ENFORCEMENT_BASE, f"缺少 scoped 文案: {phrase!r}"

    def test_old_blanket_stop_guidance_is_gone(self):
        old_markers = (
            "如果工具调用失败：如实报告失败原因",
            "不要继续声称后续步骤已完成",
            "停止当前流程",
        )
        for marker in old_markers:
            assert marker not in ENFORCEMENT_BASE, f"旧万能指引仍在: {marker!r}"

    def test_no_stop_and_wait_wording_in_base(self):
        for phrase in ("停止并等待", "停下等", "等待用户", "stop and wait"):
            assert phrase.lower() not in ENFORCEMENT_BASE.lower(), phrase

    def test_bounded_retry_count_is_explicit(self):
        assert "2 次" in ENFORCEMENT_BASE
        assert "不重复原样调用" in ENFORCEMENT_BASE
        assert "不要无限重试" in ENFORCEMENT_BASE

    def test_permission_and_reconcile_boundaries(self):
        assert "不得绕过" in ENFORCEMENT_BASE
        assert "换一个等价工具或路径再试一次" in ENFORCEMENT_BASE
        assert "写操作超时或结果未知" in ENFORCEMENT_BASE
        assert "确认前不重试" in ENFORCEMENT_BASE
        assert "结果未知" in ENFORCEMENT_BASE

    def test_anti_fabrication_and_anti_skip_preserved(self):
        assert "不要降级" in ENFORCEMENT_BASE
        assert "不要跳过" in ENFORCEMENT_BASE
        assert "不得标记完成" in ENFORCEMENT_BASE

    @pytest.mark.parametrize(
        "model",
        ["gpt-6.3-astra", "deepseek-flash", "gpt-4o", "gemini-2.5-pro"],
    )
    def test_scoped_guidance_injected_for_all_families(self, model):
        text = ToolUseEnforcer(EnforcerConfig()).build_injection(model)
        assert "只停依赖步骤" in text
        assert "停止当前流程" not in text


# ══════════════════════════════════════════════════════════════════════
# B. 运行时：stop_reason / tool_failures / last_tool_error
# ══════════════════════════════════════════════════════════════════════

class _CapturingLLM:
    def __init__(self, responses: list[dict]) -> None:
        self._responses = responses
        self.calls: list[dict] = []
        self.mock = AsyncMock()
        self.mock.chat.side_effect = self._chat

    async def _chat(self, messages, tools=None, system=None):
        self.calls.append({"messages": copy.deepcopy(messages), "tools": tools})
        return self._responses[len(self.calls) - 1]


def _tool_response(calls: list[dict], content: str = "") -> dict:
    return {
        "content": content,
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


def _tc(call_id: str, name: str, text: str = "x") -> dict:
    return {"id": call_id, "name": name, "input": {"text": text}}


def _registry(
    *,
    boom_message: str = "bad path /nope",
    executed: list | None = None,
) -> ToolRegistry:
    registry = ToolRegistry()

    async def _boom(text: str = "") -> str:
        if executed is not None:
            executed.append(("boom", text))
        raise RuntimeError(boom_message)

    async def _read(text: str = "") -> str:
        if executed is not None:
            executed.append(("read", text))
        return f"read: {text}"

    registry.register(probe_tool("boom", _boom))
    registry.register(probe_tool("read", _read))
    return registry


_CFG = {"model": "test-model", "base_url": "http://localhost"}


async def _run(config: dict, responses: list[dict], registry: ToolRegistry):
    llm = _CapturingLLM(responses)
    with patch("shepherd.core.loop.LLM") as llm_cls:
        llm_cls.from_merged_config.return_value = llm.mock
        outcome = await agent_loop_outcome("go", config, registry=registry)
    return outcome, llm


@pytest.mark.asyncio
async def test_error_then_diagnostic_tool_then_normal_stop():
    """遇错后先调诊断工具再收尾 ⇒ loop 允许，stop_reason 正常 model_stop。"""
    executed: list = []
    responses = [
        _tool_response([_tc("t1", "boom")]),
        _tool_response([_tc("t2", "read", "log")]),
        _text_response("已按诊断结果改动。"),
    ]
    outcome, llm = await _run({**_CFG, "max_turns": 6}, responses, _registry(executed=executed))

    assert len(llm.calls) == 3
    assert [name for name, _ in executed] == ["boom", "read"], "诊断工具必须被允许执行"
    assert outcome.exit_reason == EXIT_COMPLETED
    assert outcome.stop_reason == STOP_MODEL_STOP
    assert outcome.tool_failures == 1
    assert outcome.last_tool_error.startswith("boom: ")
    assert "bad path /nope" in outcome.last_tool_error
    assert outcome.tool_counts == {"boom": 1, "read": 1}


@pytest.mark.asyncio
async def test_error_then_immediate_model_stop_is_marked():
    """模型遇错就直接收尾（不再调工具）⇒ model_stop_after_tool_error。"""
    responses = [_tool_response([_tc("t1", "boom")]), _text_response("失败了。")]
    outcome, _ = await _run({**_CFG, "max_turns": 6}, responses, _registry())

    assert outcome.exit_reason == EXIT_COMPLETED, "exit_reason 语义不变"
    assert outcome.stop_reason == STOP_MODEL_STOP_AFTER_TOOL_ERROR
    assert outcome.tool_failures == 1
    assert outcome.last_tool_error.startswith("boom: ")


@pytest.mark.asyncio
async def test_normal_run_has_model_stop_and_zero_failures():
    responses = [_tool_response([_tc("t1", "read")]), _text_response("完成")]
    outcome, _ = await _run({**_CFG, "max_turns": 6}, responses, _registry())

    assert outcome.exit_reason == EXIT_COMPLETED
    assert outcome.stop_reason == STOP_MODEL_STOP
    assert outcome.tool_failures == 0
    assert outcome.last_tool_error == ""


@pytest.mark.asyncio
async def test_max_turns_branch_keeps_max_turns_stop_reason():
    config = {**_CFG, "max_turns": 2, "runtime": {"closeout_turns": 0}}
    responses = [
        _tool_response([_tc("t1", "boom")]),
        _tool_response([_tc("t2", "boom", "y")]),
    ]
    outcome, _ = await _run(config, responses, _registry())

    assert outcome.exit_reason == EXIT_MAX_TURNS_EXHAUSTED
    assert outcome.stop_reason == STOP_MAX_TURNS_EXHAUSTED
    assert outcome.tool_failures == 2


@pytest.mark.asyncio
async def test_last_tool_error_is_single_line_and_bounded():
    long_message = "x" * 600 + "\nSECRET_TOKEN=abc123"
    responses = [
        _tool_response([_tc("t1", "boom")]),
        _text_response("failed"),
    ]
    outcome, _ = await _run(
        {**_CFG, "max_turns": 6},
        responses,
        _registry(boom_message=long_message),
    )

    assert outcome.tool_failures == 1
    err = outcome.last_tool_error
    assert len(err) <= TOOL_ERROR_SUMMARY_MAX_CHARS
    assert "\n" not in err, "只留一行摘要"
    assert "SECRET_TOKEN" not in err, "不泄露后续行（可能含密钥）"
    assert err.startswith("boom: ")


@pytest.mark.asyncio
async def test_parallel_group_counts_all_failures_in_model_order():
    """并行安全组：两个调用都失败 ⇒ 计数 2；摘要取模型顺序的最后一个。"""
    registry = ToolRegistry()

    async def _slow_boom(text: str = "") -> str:
        import asyncio

        await asyncio.sleep(0.05)
        raise RuntimeError("err-first")

    async def _fast_boom(text: str = "") -> str:
        raise RuntimeError("err-second")

    for name, handler in (("slow_boom", _slow_boom), ("fast_boom", _fast_boom)):
        tool = probe_tool(name, handler)
        tool["is_concurrency_safe"] = lambda _params: True
        registry.register(tool)

    responses = [
        _tool_response([
            _tc("t1", "slow_boom", "a"),
            _tc("t2", "fast_boom", "b"),
        ]),
        _text_response("done"),
    ]
    outcome, llm = await _run({**_CFG, "max_turns": 6}, responses, registry)

    assert outcome.tool_failures == 2
    assert outcome.last_tool_error == "fast_boom: err-second", (
        "最后一个错误摘要按**模型顺序**提交取，不按完成先后"
    )
    assert outcome.tool_counts == {"slow_boom": 1, "fast_boom": 1}

    # 工具结果严格按模型顺序（tool_use_id 配对、无串轮）
    last_user = llm.calls[-1]["messages"][-1]
    blocks = [b for b in last_user["content"] if b.get("type") == "tool_result"]
    assert [b["tool_use_id"] for b in blocks] == ["t1", "t2"]
    assert "err-first" in blocks[0]["content"]
    assert "err-second" in blocks[1]["content"]


def test_stop_reason_mapping_for_each_exit():
    assert stop_reason_for_exit_reason(EXIT_COMPLETED) == STOP_MODEL_STOP
    assert stop_reason_for_exit_reason(EXIT_MAX_TURNS_EXHAUSTED) == STOP_MAX_TURNS_EXHAUSTED
    assert stop_reason_for_exit_reason(EXIT_CONTEXT_OVERFLOW) == STOP_CONTEXT_BUDGET
    assert stop_reason_for_exit_reason(EXIT_INTERRUPTED) == STOP_INTERRUPTED
    assert stop_reason_for_exit_reason(EXIT_EMPTY_CONTENT) == STOP_OTHER
    assert stop_reason_for_exit_reason(EXIT_TOOL_LOOP_REPEATED) == STOP_OTHER
    assert stop_reason_for_exit_reason("something-else") == STOP_OTHER


def test_run_outcome_defaults_are_backwards_compatible():
    outcome = RunOutcome(text="hi")
    assert outcome.exit_reason == EXIT_COMPLETED
    assert outcome.stop_reason == STOP_MODEL_STOP
    assert outcome.tool_failures == 0
    assert outcome.last_tool_error == ""


# ══════════════════════════════════════════════════════════════════════
# 网关 result dict 字段形状 · Gateway result shape
# ══════════════════════════════════════════════════════════════════════

class _ProbeAdapter(PlatformAdapter):
    def __init__(self) -> None:
        self.sent: list[str] = []

    async def verify_request(self, raw):  # noqa: ANN001
        return True

    async def extract_message(self, raw):  # noqa: ANN001
        raw = raw or {}
        return InboundMessage(
            platform="probe",
            message_id=str(raw.get("mid") or "msg_1"),
            user_id="uid_1",
            chat_id=str(raw.get("chat") or "chat_1"),
            chat_type="dm",
            content=str(raw.get("text") or "go"),
        )

    async def extract_user(self, raw):  # noqa: ANN001
        return PlatformUser(user_id="uid_1", platform="probe")

    async def send_message(self, target, content, msg_type="text"):  # noqa: ANN001
        self.sent.append(content)
        return SendResult(success=True, message_id="out_1")

    async def send_text(self, target, content, **kwargs):  # noqa: ANN001
        self.sent.append(content)
        return SendResult(success=True, message_id="out_1")

    async def send_reaction(self, message_id, emoji):  # noqa: ANN001
        return SendResult(success=False, error="no reactions")

    def platform_name(self) -> str:
        return "probe"


@pytest.mark.asyncio
async def test_gateway_publishes_stop_reason_fields(monkeypatch, tmp_path, caplog):
    adapter = _ProbeAdapter()
    router = AgentRouter(
        mode="shared",
        db_path=os.path.join(str(tmp_path), "router.db"),
        profile_names=["agent-a"],
        default_profile="agent-a",
    )
    core = GatewayCore(
        adapter=adapter,
        router=router,
        delivery=DeliveryEngine(),
        session_manager=SessionManager(),
        context_assembler=ContextAssembler(),
        agent_fn=None,
        profile_config_loader=lambda pid: {"model": {"default": "test"}},
    )

    async def _record(adapter, target, content, **kwargs):  # noqa: ANN001
        return [SendResult(success=True, message_id="out_1")]

    core.delivery.deliver = _record  # type: ignore[assignment]

    def _factory(_msg):
        return RunOutcome(
            text="工具失败后直接收尾。",
            exit_reason=EXIT_COMPLETED,
            tool_counts={"terminal": 1},
            remaining=4,
            max_turns=6,
            stop_reason=STOP_MODEL_STOP_AFTER_TOOL_ERROR,
            tool_failures=1,
            last_tool_error="terminal: command failed",
        )

    async def _fake(user_message, config, **kwargs):  # noqa: ANN001
        return _factory(user_message)

    monkeypatch.setattr(loop_mod, "agent_loop_outcome", _fake)

    results = await core.process({"text": "go"})
    res = results[0]

    assert res["stop_reason"] == STOP_MODEL_STOP_AFTER_TOOL_ERROR
    assert res["tool_failures"] == 1
    assert res["last_tool_error"] == "terminal: command failed"
    assert res["exit_reason"] == EXIT_COMPLETED, "exit_reason 语义不变"
    assert res["response"] == "✅ 工具失败后直接收尾。", "投递分流不受新字段影响"
