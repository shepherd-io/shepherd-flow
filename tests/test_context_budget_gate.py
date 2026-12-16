"""LLM 调用前的上下文预算闸（GitHub #148b · overflow 结构化拒绝）。

钉住：
1. 统一 helper ``check_context_budget``：覆盖 system + 整份 messages（含
   tool_result / tool_calls 嵌套 block）+ tool schemas；边界
   ``estimated + max_tokens == window`` 不误报，``+1`` 即拒绝。
2. loop 里 ``llm.chat()`` 前检查（含 closeout turn）：超限 ⇒ provider 的 chat
   从未被 await，exit_reason == ``context_overflow``，说明含估算值/窗口值/来源，
   审计与日志有记录；正常大小照旧调用。
3. 窗口来源优先 ``model.context_length``（显式），解析失败 fail closed。
4. 旧签名 ``agent_loop`` 仍返回拒绝说明（非空）、模块级 exit reason 同步。
"""

from __future__ import annotations

import copy
from unittest.mock import AsyncMock, patch

import pytest

from shepherd.core.loop import (
    EXIT_COMPLETED,
    EXIT_CONTEXT_OVERFLOW,
    RunOutcome,
    abnormal_exit_envelope,
    agent_loop,
    agent_loop_outcome,
    check_context_budget,
    context_overflow_text,
    last_exit_reason,
    resolve_run_context_budget,
    set_locale,
)
from shepherd.tools.registry import ToolRegistry
from tool_fixtures import probe_tool


# ══════════════════════════════════════════════════════════════════════
# 夹具
# ══════════════════════════════════════════════════════════════════════

def _text_response(text: str) -> dict:
    return {
        "content": text,
        "tool_calls": [],
        "usage": {"input_tokens": 1, "output_tokens": 1},
        "finish_reason": "end_turn",
    }


def _tool_call_response(call_id: str = "c1", name: str = "echo") -> dict:
    return {
        "content": "",
        "tool_calls": [{"id": call_id, "name": name, "input": {"text": "x"}}],
        "usage": {"input_tokens": 10, "output_tokens": 3},
        "finish_reason": "tool_calls",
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


class _FakeAudit:
    def __init__(self) -> None:
        self.decisions: list[dict] = []
        self.metrics: list[dict] = []

    def log_decision(self, **kwargs) -> int:
        self.decisions.append(kwargs)
        return len(self.decisions)

    def log_metrics(self, **kwargs) -> int:
        self.metrics.append(kwargs)
        return len(self.metrics)


def _registry(*, audit=None, description: str = "Echo back the input",
              big_result: str | None = None) -> ToolRegistry:
    registry = ToolRegistry()

    async def _echo(text: str = "") -> str:
        return big_result if big_result is not None else f"echo: {text}"

    registry.register(probe_tool("echo", _echo, description=description))
    if audit is not None:
        registry._audit_logger = audit
    return registry


def _cfg(window: int = 4096, max_tokens: int = 512, **extra) -> dict:
    return {
        "model": {
            "default": "test-model",
            "context_length": window,
            "max_tokens": max_tokens,
        },
        "base_url": "http://localhost",
        **extra,
    }


async def _run(config: dict, responses: list[dict], *, user_message: str = "go",
               **registry_kwargs):
    llm = _CapturingLLM(responses)
    registry = registry_kwargs.pop("registry", None) or _registry(**registry_kwargs)
    with patch("shepherd.core.loop.LLM") as llm_cls:
        llm_cls.from_merged_config.return_value = llm.mock
        outcome = await agent_loop_outcome(user_message, config, registry=registry)
    return outcome, llm, registry


@pytest.fixture(autouse=True)
def _en_locale():
    set_locale("en")
    yield
    set_locale("en")


# ══════════════════════════════════════════════════════════════════════
# 1. helper：估算覆盖与边界
# ══════════════════════════════════════════════════════════════════════

def test_helper_counts_system_messages_blocks_and_tools():
    messages = [
        {"role": "user", "content": [{"type": "text", "text": "hi"}]},
        {
            "role": "user",
            "content": [
                {
                    "type": "tool_result",
                    "tool_use_id": "c1",
                    "content": "R" * 4000,
                }
            ],
        },
    ]
    schemas = [
        {"name": "t", "description": "D" * 400, "input_schema": {"type": "object"}}
    ]
    base = check_context_budget(messages, "sys", schemas,
                                context_length=1_000_000, max_tokens=0)
    assert base.system_tokens > 0
    assert base.messages_tokens > 1000, "嵌套 tool_result block 必须计入"
    assert base.tool_schemas_tokens > 0
    assert base.estimated_tokens == (
        base.system_tokens + base.messages_tokens + base.tool_schemas_tokens
    )
    assert not base.overflow

    # 每个分量都被单独看见：掏空 tool_result ⇒ messages 估算显著下降
    smaller = [
        {"role": "user", "content": [{"type": "text", "text": "hi"}]},
    ]
    no_blocks = check_context_budget(smaller, "sys", schemas,
                                     context_length=1_000_000, max_tokens=0)
    assert base.messages_tokens > no_blocks.messages_tokens + 500


def test_helper_boundary_exact_fit_is_not_overflow():
    messages = [{"role": "user", "content": [{"type": "text", "text": "hello"}]}]
    probe = check_context_budget(messages, "sys", None,
                                 context_length=1_000_000, max_tokens=100,
                                 window_source="explicit")
    est = probe.estimated_tokens
    max_tokens = 100

    exact = check_context_budget(
        messages, "sys", None,
        context_length=est + max_tokens, max_tokens=max_tokens,
        window_source="explicit",
    )
    assert exact.estimated_tokens == est
    assert not exact.overflow, "estimate + max_tokens 恰好等于窗口不得误报"

    below = check_context_budget(
        messages, "sys", None,
        context_length=est + max_tokens + 10, max_tokens=max_tokens,
    )
    assert not below.overflow

    above = check_context_budget(
        messages, "sys", None,
        context_length=est + max_tokens - 1, max_tokens=max_tokens,
        window_source="explicit",
    )
    assert above.overflow, "高 1 token 即拒绝"


# ══════════════════════════════════════════════════════════════════════
# 2. loop 闸门：超限不调用 provider
# ══════════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_loop_overflow_never_awaits_chat_and_reports_numbers(capsys):
    audit = _FakeAudit()
    big_user = "X" * 40_000
    big_cfg = _cfg(window=4096, max_tokens=512)
    llm2 = _CapturingLLM([_text_response("never")])
    with patch("shepherd.core.loop.LLM") as llm_cls:
        llm_cls.from_merged_config.return_value = llm2.mock
        outcome2 = await agent_loop_outcome(
            big_user, big_cfg, registry=_registry(audit=audit),
        )

    out = capsys.readouterr().out
    assert llm2.mock.chat.await_count == 0, "超限时 provider 的 chat 不得被 await"
    assert llm2.calls == []
    assert outcome2.exit_reason == EXIT_CONTEXT_OVERFLOW
    assert outcome2.exit_reason != EXIT_COMPLETED
    assert outcome2.is_abnormal is True

    assert outcome2.context_budget is not None
    meta = outcome2.context_budget
    assert meta["overflow"] is True
    assert meta["context_length"] == 4096
    assert meta["max_tokens"] == 512
    assert meta["window_source"] == "explicit"
    assert meta["estimated_tokens"] + meta["max_tokens"] > 4096

    # 说明文案：含估算值 / 窗口值 / 来源 / next step；不回 dump 整段消息
    text = outcome2.text
    assert str(meta["estimated_tokens"]) in text
    assert "4096" in text
    assert "explicit" in text
    assert "retry" in text.lower() or "history" in text.lower()
    assert big_user not in text

    # 日志：明确一行 context overflow
    assert "[loop]" in out and "context overflow" in out

    # 审计：decision type + 结构化数字（不是全量消息）
    overflow_records = [
        d for d in audit.decisions if d.get("decision_type") == "context_overflow"
    ]
    assert overflow_records, "审计必须记录 context_overflow"
    rec = overflow_records[-1]
    assert str(meta["estimated_tokens"]) in rec["summary"]
    assert "4096" in rec["summary"]
    assert "explicit" in rec["summary"]
    assert "context_length" in rec["context_snapshot"]
    assert big_user[:200] not in rec["context_snapshot"]


@pytest.mark.asyncio
async def test_loop_normal_size_still_calls_chat_and_completes():
    outcome, llm, _ = await _run(_cfg(), [_text_response("ok")])
    assert len(llm.calls) == 1
    assert outcome.exit_reason == EXIT_COMPLETED
    assert outcome.text == "ok"
    assert outcome.context_budget is None


@pytest.mark.asyncio
async def test_large_tool_schemas_count_toward_budget():
    config = _cfg(window=4096, max_tokens=512)
    outcome, llm, _ = await _run(
        config, [_text_response("never")],
        description="D" * 60_000,
    )
    assert llm.mock.chat.await_count == 0
    assert outcome.exit_reason == EXIT_CONTEXT_OVERFLOW
    assert outcome.context_budget["tool_schemas_tokens"] > 4096


@pytest.mark.asyncio
async def test_closeout_turn_is_also_gated(capsys):
    big_result = "R" * 60_000
    config = _cfg(
        window=8000, max_tokens=512,
        max_turns=2,
        runtime={"tool_result_max_chars": 70_000},
    )
    responses = [_tool_call_response(), _text_response("收尾")]
    outcome, llm, _ = await _run(
        config, responses, big_result=big_result,
    )
    out = capsys.readouterr().out
    assert len(llm.calls) == 1, "第 1 轮正常调用；收尾轮因超限不再调用"
    assert outcome.exit_reason == EXIT_CONTEXT_OVERFLOW
    assert "close-out turn" in out
    assert "context overflow at turn 2" in out
    # 收尾轮省略 tools ⇒ 该轮 tool_schemas_tokens 为 0
    assert outcome.context_budget["tool_schemas_tokens"] == 0


@pytest.mark.asyncio
async def test_explicit_model_context_length_wins_over_catalog():
    config = {
        "model": {
            "default": "claude-sonnet-4",  # 名单里约 200k
            "context_length": 4096,
            "max_tokens": 512,
        },
        "base_url": "http://localhost",
    }
    budget = resolve_run_context_budget(config)
    assert budget.ok
    assert budget.window_source == "explicit"
    assert budget.context_length == 4096

    big_user = "Z" * 25_000  # ~6k+ tokens：远超 4096，但远小于 catalog 200k
    outcome, llm, _ = await _run(
        config, [_text_response("never")], user_message=big_user,
    )
    assert llm.mock.chat.await_count == 0
    assert outcome.exit_reason == EXIT_CONTEXT_OVERFLOW

    # 同一模型不带显式声明 ⇒ 走 catalog，同一消息不超
    catalog_cfg = {
        "model": {"default": "claude-sonnet-4", "max_tokens": 512},
        "base_url": "http://localhost",
    }
    cbudget = resolve_run_context_budget(catalog_cfg)
    assert cbudget.window_source in ("catalog", "family")
    assert cbudget.context_length > 4096


@pytest.mark.asyncio
async def test_resolution_failure_fails_closed(monkeypatch):
    import shepherd.context.window as window_mod

    def _boom(*args, **kwargs):
        raise RuntimeError("catalog exploded")

    monkeypatch.setattr(window_mod, "compression_policy", _boom)
    budget = resolve_run_context_budget(_cfg())
    assert budget.ok is False
    assert budget.window_source == "unresolved"
    assert "catalog exploded" in budget.error

    outcome, llm, _ = await _run(
        _cfg(), [_text_response("never")], user_message="X" * 40_000,
    )
    assert llm.mock.chat.await_count == 0
    assert outcome.exit_reason == EXIT_CONTEXT_OVERFLOW
    assert "catalog exploded" in outcome.text
    assert outcome.context_budget["window_source"] == "unresolved"


@pytest.mark.asyncio
async def test_legacy_agent_loop_returns_rejection_and_sets_last_exit_reason():
    config = _cfg(window=4096, max_tokens=512)
    llm = _CapturingLLM([_text_response("never")])
    with patch("shepherd.core.loop.LLM") as llm_cls:
        llm_cls.from_merged_config.return_value = llm.mock
        text = await agent_loop("X" * 40_000, config, registry=_registry())

    assert llm.mock.chat.await_count == 0
    assert isinstance(text, str) and text
    assert "4096" in text
    assert last_exit_reason() == EXIT_CONTEXT_OVERFLOW


def test_abnormal_envelope_covers_context_overflow():
    check = check_context_budget(
        [{"role": "user", "content": [{"type": "text", "text": "x"}]}],
        None, None, context_length=1, max_tokens=0, window_source="explicit",
    )
    envelope = abnormal_exit_envelope(
        EXIT_CONTEXT_OVERFLOW, context_overflow_text(check), {}, max_turns=3,
    )
    assert envelope
    assert "✅" not in envelope
    assert "⛔" in envelope
    assert context_overflow_text(check) in envelope
    assert RunOutcome(text="x", exit_reason=EXIT_CONTEXT_OVERFLOW).is_abnormal
