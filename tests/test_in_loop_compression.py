"""回合内压缩 · In-loop compression（GitHub #333 · 0.4.1 P0）。

钉住：

1. 长工具回合的 run 越过 ``threshold_tokens`` ⇒ **循环内**压缩触发：messages 缩短、
   system 提示尾段出现单一「历史摘要」区、run 正常完成（不再以
   ``EXIT_CONTEXT_OVERFLOW`` 硬退出丢答案）。
2. 策略关（``compression.enabled=false``）/ ``preserve_reasoning_history`` opt-in
   （``disabled_reason == reasoning_replay``）⇒ 压缩器**一次都不被调用**，行为与
   改动前逐字一致（同一条长 run 仍按 overflow 出口 fail closed）。
3. ``tool_call`` / ``tool_result`` 配对不破坏（``check_turn_step_pairing``），
   头 head 轮 + 尾 ``protect_last_n`` 轮整轮保留；日志保护区（checker 规则 C 的
   最近 5 轮日志消息）绝不被裁。
4. 多次压缩**合并保留**旧摘要（单一「历史摘要」区，不冲掉前一次）。
5. 压缩失败 / 无收益 ⇒ 封口不重试、不绕开溢出出口（仍 ``EXIT_CONTEXT_OVERFLOW``）。
6. ``context_overflow`` 的 ``turn_journal`` 行是 ``interrupted`` +
   ``interrupt_reason=context_overflow``（不再记 ``completed``）；投递文案说清
   「本轮被上下文预算截断，问题未回答」；正常 completed 回归。
"""

from __future__ import annotations

import copy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

import shepherd.core.loop as loop_mod
from shepherd.context.compressor import (
    ACTION_LEDGER_HEADER,
    ACTION_LEDGER_INTRO,
    COMPRESSION_SYSTEM_PROMPT,
    ActionLedgerError,
    CompressionResult,
    build_action_ledger_entry,
    build_in_turn_action_ledger,
    render_action_ledger,
    split_message_turns,
)
from shepherd.context.comparator import check_turn_step_pairing
from shepherd.core.loop import (
    EXIT_COMPLETED,
    EXIT_CONTEXT_OVERFLOW,
    ContextBudgetCheck,
    RunContextBudget,
    RunOutcome,
    _InLoopCompressor,
    _compose_history_summary,
    _protected_log_tail_start,
    agent_loop_outcome,
    resolve_run_context_budget,
    set_locale,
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
from shepherd.gateway.turn_journal import TurnJournal
from shepherd.tools.registry import ToolRegistry
from tool_fixtures import probe_tool

PROFILE = "agent-a"

#: 20 轮工具回合里每个 tool_result 的正文（要被结果上限放行才够触发阈值）。
_BIG_CHARS = 69000


# ══════════════════════════════════════════════════════════════════════
# 夹具
# ══════════════════════════════════════════════════════════════════════

def _tool_call_response(call_id: str, text: str = "x") -> dict:
    return {
        "content": "",
        "tool_calls": [{"id": call_id, "name": "echo", "input": {"text": text}}],
        "usage": {"input_tokens": 10, "output_tokens": 3},
        "finish_reason": "tool_calls",
    }


def _text_response(text: str) -> dict:
    return {
        "content": text,
        "tool_calls": [],
        "usage": {"input_tokens": 10, "output_tokens": 3},
        "finish_reason": "end_turn",
    }


class _InlineLLM:
    """主循环与摘要调用共用的桩 LLM（按 system 文案分流）。

    - 摘要调用（``COMPRESSION_SYSTEM_PROMPT``）⇒ 返回 ``SUMMARY-<n> ...``
      （n 递增：便于断言「多次压缩合并保留旧摘要」）；
    - 关联度调用（system 含「关联度」）⇒ 固定 0.1（低关联 ⇒ 走压缩分支）；
    - 其余 = 主循环调用：前 ``n_tool_turns`` 次发工具调用，之后给最终答复。
    """

    def __init__(
        self,
        n_tool_turns: int,
        *,
        final_text: str = "DONE-ALL",
        fail_summary: bool = False,
    ) -> None:
        self._n_tool_turns = n_tool_turns
        self._final_text = final_text
        self.fail_summary = fail_summary
        self.main_calls: list[dict] = []
        self.summary_calls: int = 0
        self.relevance_calls: int = 0
        self.mock = AsyncMock()
        self.mock.chat.side_effect = self._chat

    async def _chat(self, messages, tools=None, system=None):
        sys_text = str(system or "")
        if sys_text.startswith("你是对话关联度分析师"):
            self.relevance_calls += 1
            return {"content": "0.1", "tool_calls": [], "finish_reason": "stop"}
        if sys_text.startswith(COMPRESSION_SYSTEM_PROMPT[:12]):
            self.summary_calls += 1
            if self.fail_summary:
                raise RuntimeError("summary backend down")
            return {
                "content": f"SUMMARY-{self.summary_calls} " + "s" * 200,
                "tool_calls": [],
                "finish_reason": "stop",
            }
        self.main_calls.append(
            {"messages": copy.deepcopy(messages), "tools": tools, "system": system}
        )
        n = len(self.main_calls)
        if n <= self._n_tool_turns:
            return _tool_call_response(f"call_{n}", text=f"arg-{n}")
        return _text_response(self._final_text)


def _registry(big_chars: int = _BIG_CHARS) -> ToolRegistry:
    registry = ToolRegistry()

    async def _echo(text: str = "") -> str:
        return "x" * big_chars

    registry.register(probe_tool("echo", _echo))
    return registry


def _cfg(
    *,
    window: int = 600000,
    max_tokens: int = 4096,
    max_turns: int = 20,
    model: str = "test-model",
    compression: dict | None = None,
) -> dict:
    return {
        "model": {"default": model, "context_length": window, "max_tokens": max_tokens},
        "base_url": "http://localhost",
        "max_turns": max_turns,
        "runtime": {"tool_result_max_chars": 70000, "length_continuation_max": 0},
        "context": {
            "compression": compression
            if compression is not None
            else {"threshold": 0.05, "protect_last_n": 3}
        },
    }


async def _run(
    config: dict,
    llm: _InlineLLM,
    *,
    registry: ToolRegistry | None = None,
    **kwargs,
):
    registry = registry or _registry()
    with patch("shepherd.core.loop.LLM") as llm_cls:
        llm_cls.from_merged_config.return_value = llm.mock
        outcome = await agent_loop_outcome("go", config, registry=registry, **kwargs)
    return outcome


@pytest.fixture(autouse=True)
def _en_locale():
    set_locale("en")
    yield
    set_locale("en")


# ══════════════════════════════════════════════════════════════════════
# 0. 回合切分：工具回合也算一轮（#333 的根本前提）
# ══════════════════════════════════════════════════════════════════════

def test_split_message_turns_counts_tool_rounds_and_keeps_pairs():
    messages = [{"role": "user", "content": "go"}]
    for i in range(4):
        messages.append({
            "role": "assistant",
            "content": [{"type": "tool_use", "id": f"c{i}", "name": "echo", "input": {}}],
        })
        messages.append({
            "role": "user",
            "content": [{"type": "tool_result", "tool_use_id": f"c{i}", "content": "ok"}],
        })

    turns = split_message_turns(messages)
    # round0 = [user, assistant0, tool_result0]；之后每个工具回合独立一轮（共 4 轮）
    assert len(turns) == 4, f"工具回合必须算轮：{len(turns)}"
    assert [m["role"] for m in turns[0]] == ["user", "assistant", "user"]
    for turn in turns[1:]:
        # 每轮 = assistant(tool_use) + user(tool_result) 成对
        assert [m["role"] for m in turn] == ["assistant", "user"]
        assert turn[0]["content"][0]["type"] == "tool_use"
        assert turn[1]["content"][0]["type"] == "tool_result"


def test_split_message_turns_unchanged_for_plain_history():
    """无工具链的 history：切分与旧实现（每条 user 开始一轮）逐轮一致。"""
    messages = []
    for i in range(6):
        messages.append({"role": "user", "content": f"u{i}"})
        messages.append({"role": "assistant", "content": f"a{i}"})
    turns = split_message_turns(messages)
    assert len(turns) == 6
    assert all([m["role"] for m in t] == ["user", "assistant"] for t in turns)


def test_protected_log_tail_start_marks_last_five_history_turns():
    messages = []
    for i in range(8):
        messages.append({"role": "user", "content": f"u{i}"})
        messages.append({"role": "assistant", "content": f"a{i}"})
    messages.append({"role": "user", "content": "current"})  # 当前用户消息（未落库）

    start = _protected_log_tail_start(messages)
    # 保护 = 当前消息之前的最近 5 个日志 user 轮 ⇒ 从 u3 起
    assert messages[start] == {"role": "user", "content": "u3"}
    assert start == 6


# ══════════════════════════════════════════════════════════════════════
# 1. 长工具 run：in-loop 压缩触发 ⇒ messages 缩短、system 含摘要、正常完成
# ══════════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_long_tool_run_compresses_in_loop_and_completes(capsys):
    """单个用户回合的长工具 run：压得下去、近端配对完整、账本进 system 尾段。

    ⚠️ 契约变更（0.9.2 · #582）：只有**回合内**候选（没有历史轮次）时**不再**
    调用摘要 LLM —— 当前回合被裁的工具轮次走确定性动作账本（``llm.summary_calls
    == 0``），system 尾段是「本轮已执行动作」区块而不是「历史摘要」。0.9.1 的
    旧断言（``summary_calls >= 1`` + ``SUMMARY-1`` in system）正是 #582 的病因：
    当前回合被当「早期对话」压成近空的文本摘要。
    """
    llm = _InlineLLM(n_tool_turns=12)
    outcome = await _run(_cfg(max_turns=16), llm)

    out = capsys.readouterr().out
    assert outcome.exit_reason == EXIT_COMPLETED, outcome.text[:300]
    assert "DONE-ALL" in outcome.text
    assert llm.summary_calls == 0, "纯回合内候选 ⇒ 不得调用摘要 LLM"
    assert "[loop] 🗜️ in-loop compression #1" in out, out[-2000:]
    assert "before=" in out and "threshold=" in out

    # system 提示尾段是「本轮已执行动作」独立区块（不是历史摘要）
    ledger_systems = [
        c["system"] for c in llm.main_calls
        if c["system"] and ACTION_LEDGER_HEADER.strip() in c["system"]
    ]
    assert ledger_systems, f"动作账本必须进 system 提示: {[c['system'] for c in llm.main_calls][-1:]}"
    assert "## 历史摘要 · History summary" not in ledger_systems[-1]
    assert ACTION_LEDGER_INTRO.strip() in ledger_systems[-1]
    # 动作内容可核对（工具名 + 关键参数 + 状态 + 短结果）
    assert 'echo · args={"text":"arg-' in ledger_systems[-1]
    assert "· ok ·" in ledger_systems[-1]
    # 账本不是「早期对话」
    assert "[早期对话]" not in ledger_systems[-1]

    # 无压缩时 messages 条数 = 1 + 2*13 = 27；压缩后必须明显更短
    max_msgs = max(len(c["messages"]) for c in llm.main_calls)
    assert max_msgs <= 20, f"messages 没有被裁短：max={max_msgs}"

    # 每次主调用的工具配对都完好（裁剪整轮，不拆 tool_use/tool_result）
    for call in llm.main_calls:
        res = check_turn_step_pairing(call["messages"])
        assert res.is_ok, f"配对被破坏: {res.detail}"

    # head 轮（首条用户消息）一直在
    for call in llm.main_calls:
        assert call["messages"][0]["role"] == "user"
        assert call["messages"][0]["content"][0]["text"] == "go"


@pytest.mark.asyncio
async def test_multiple_compressions_accumulate_ledger_without_duplicates(capsys):
    """多次压缩：账本按 tool_use_id 去重、保持首次出现顺序、序号连续不重复。

    ⚠️ 契约变更（0.9.2 · #582）：无历史的单用户回合里多次压缩不再产生多份
    「历史摘要」（SUMMARY-1/2）—— 每次压缩追加的只是**新**被裁掉的动作账本
    条目；旧的条目原样保留、不重复记。单一「历史摘要」区的断言改由
    ``test_history_summary_block_stays_single`` 覆盖（带历史的纯历史压缩）。
    """
    llm = _InlineLLM(n_tool_turns=16)
    outcome = await _run(_cfg(max_turns=20), llm)

    out = capsys.readouterr().out
    assert outcome.exit_reason == EXIT_COMPLETED
    compressions = out.count("[loop] 🗜️ in-loop compression #")
    assert compressions >= 2, f"需要至少两次压缩才能验去重：\n{out[-3000:]}"
    assert llm.summary_calls == 0, "回合内候选不得走文本摘要"

    last_system = llm.main_calls[-1]["system"]
    assert last_system.count(ACTION_LEDGER_HEADER.strip()) == 1, "只能有一个动作账本区"
    lines = [ln for ln in last_system.splitlines() if ln.startswith("- #")]
    assert lines, "账本必须有条目"
    # 序号连续（1..N）且参数不重复 ⇒ 旧条目没被重复记
    seqs = [int(ln.split()[1].lstrip("#")) for ln in lines]
    assert seqs == list(range(1, len(lines) + 1)), f"序号不连续: {seqs[:10]}"
    args = [ln.split("args=", 1)[1].split(" · ", 1)[0] for ln in lines]
    assert len(args) == len(set(args)), f"账本出现重复条目: {args}"
    # 账本区在 system 尾段（基础提示原样在前）
    assert last_system.rstrip().endswith(lines[-1])


@pytest.mark.asyncio
async def test_history_summary_block_stays_single_and_precedes_ledger(capsys):
    """带历史的长工具 run：历史走文本摘要（单一区），回合内走账本，二者分列."""
    history: list[dict[str, str]] = []
    for i in range(12):
        history.append({"role": "user", "content": f"hist-u{i}"})
        history.append({"role": "assistant", "content": f"hist-a{i}"})

    llm = _InlineLLM(n_tool_turns=10)
    with patch("shepherd.core.loop.LLM") as llm_cls:
        llm_cls.from_merged_config.return_value = llm.mock
        outcome = await agent_loop_outcome(
            "go", _cfg(max_turns=14), registry=_registry(), session_history=history
        )

    assert outcome.exit_reason == EXIT_COMPLETED
    assert llm.summary_calls >= 1, "历史候选必须真的走过文本摘要"
    last_system = llm.main_calls[-1]["system"]
    assert last_system.count("## 历史摘要 · History summary") == 1
    assert "SUMMARY-1" in last_system
    assert last_system.count(ACTION_LEDGER_HEADER.strip()) == 1, "回合内账本必须单独成段"
    # 顺序：历史摘要 → 本轮动作账本
    assert last_system.index("## 历史摘要 · History summary") < last_system.index(
        ACTION_LEDGER_HEADER.strip()
    )


# ══════════════════════════════════════════════════════════════════════
# 2. 策略关 / reasoning_replay：压缩器一次都不被调用，行为不变
# ══════════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_disabled_policy_never_calls_compressor_and_still_overflows():
    llm = _InlineLLM(n_tool_turns=30)
    cfg = _cfg(
        window=150000, max_turns=30,
        compression={"enabled": False},
    )
    outcome = await _run(cfg, llm)

    assert outcome.exit_reason == EXIT_CONTEXT_OVERFLOW
    assert llm.summary_calls == 0, "策略关 ⇒ 压缩器一次都不能被调用"
    assert llm.relevance_calls == 0
    assert all(
        "历史摘要" not in (c["system"] or "") for c in llm.main_calls
    )
    assert "Context budget gate" in outcome.text and "request not sent" in outcome.text


@pytest.mark.asyncio
async def test_reasoning_replay_opt_in_never_compresses():
    llm = _InlineLLM(n_tool_turns=30)
    cfg = _cfg(
        window=150000, max_turns=30, model="deepseek-flash",
        compression={"preserve_reasoning_history": True},
    )
    outcome = await _run(cfg, llm)

    assert outcome.exit_reason == EXIT_CONTEXT_OVERFLOW
    assert llm.summary_calls == 0, "reasoning_replay ⇒ 绝不改写历史"
    assert llm.relevance_calls == 0


@pytest.mark.asyncio
async def test_disabled_and_reasoning_replay_are_byte_identical():
    """两条「不压缩」路径的结局正文逐字一致（保持原行为）。"""
    llm_a = _InlineLLM(n_tool_turns=30)
    out_a = await _run(
        _cfg(window=150000, max_turns=30, compression={"enabled": False}), llm_a
    )
    llm_b = _InlineLLM(n_tool_turns=30)
    out_b = await _run(
        _cfg(window=150000, max_turns=30, model="deepseek-flash",
             compression={"preserve_reasoning_history": True}),
        llm_b,
    )
    assert out_a.exit_reason == out_b.exit_reason == EXIT_CONTEXT_OVERFLOW
    assert out_a.text == out_b.text
    assert len(llm_a.main_calls) == len(llm_b.main_calls)


# ══════════════════════════════════════════════════════════════════════
# 3. 保护区：日志最近 5 轮 + 当前用户消息绝不裁（checker 规则 C）
# ══════════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_compression_preserves_protected_log_history(capsys):
    """带 history 的长工具 run：压缩裁掉工具回合，但最近 5 轮日志原样保留。

    ⚠️ 契约变更（0.9.2 · #582）：这里的可裁区全在「当前回合」里（历史都落在
    日志保护区内）⇒ 走动作账本、不调摘要 LLM。断言从 ``summary_calls >= 1``
    改成「真的发生过压缩」（日志行 + system 出现动作账本）。
    """
    history: list[dict[str, str]] = []
    for i in range(8):
        history.append({"role": "user", "content": f"hist-u{i}"})
        history.append({"role": "assistant", "content": f"hist-a{i}"})

    llm = _InlineLLM(n_tool_turns=10)
    cfg = _cfg(max_turns=14)
    with patch("shepherd.core.loop.LLM") as llm_cls:
        llm_cls.from_merged_config.return_value = llm.mock
        outcome = await agent_loop_outcome(
            "go", cfg, registry=_registry(), session_history=history
        )

    out = capsys.readouterr().out
    assert outcome.exit_reason == EXIT_COMPLETED
    assert "[loop] 🗜️ in-loop compression #1" in out, "必须真的压过（否则这条用例没验到东西）"
    assert ACTION_LEDGER_HEADER.strip() in llm.main_calls[-1]["system"], "回合内动作必须进账本"

    last_messages = llm.main_calls[-1]["messages"]
    texts = {
        (m.get("role"), (m.get("content")[0].get("text") if isinstance(m.get("content"), list)
                         else m.get("content")))
        for m in last_messages
    }
    # 最近 5 轮日志（u3..u7 及其答复）必须仍在请求里
    for i in range(3, 8):
        assert ("user", f"hist-u{i}") in texts, f"保护区日志 u{i} 被裁掉了"
        assert ("assistant", f"hist-a{i}") in texts, f"保护区日志 a{i} 被裁掉了"
    # 当前用户消息也在
    assert ("user", "go") in texts


# ══════════════════════════════════════════════════════════════════════
# 4. 压缩失败 / 无收益：封口不重试、不绕开溢出出口
# ══════════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_compression_failure_blocks_retries_and_still_overflows(capsys):
    """历史候选的摘要调用失败 ⇒ 封口不重试、不绕开溢出出口。

    ⚠️ 契约变更（0.9.2 · #582）：摘要在 0.9.2 只服务**历史候选** ⇒ 要触发
    摘要失败必须有历史轮次（无历史的纯回合内压缩不再调摘要 LLM）。这里给
    12 轮历史（保护区吃掉后 5 轮，剩下 4 轮是历史候选）。
    """
    history: list[dict[str, str]] = []
    for i in range(12):
        history.append({"role": "user", "content": f"hist-u{i}"})
        history.append({"role": "assistant", "content": f"hist-a{i}"})

    llm = _InlineLLM(n_tool_turns=30, fail_summary=True)
    with patch("shepherd.core.loop.LLM") as llm_cls:
        llm_cls.from_merged_config.return_value = llm.mock
        outcome = await agent_loop_outcome(
            "go", _cfg(window=150000, max_turns=30), registry=_registry(),
            session_history=history,
        )

    out = capsys.readouterr().out
    assert outcome.exit_reason == EXIT_CONTEXT_OVERFLOW, "溢出出口必须保持 fail closed"
    assert "Context budget gate" in outcome.text and "request not sent" in outcome.text
    # 第一次尝试失败 ⇒ 封口：整条 run 只尝试一次（不无限重试）
    assert out.count("in-loop compression failed") == 1, out[-2000:]
    assert llm.relevance_calls <= 3  # 只有第一次尝试里的关联度调用
    # 失败 ⇒ 不裁剪、不提交账本（system 提示里没有任何「本轮已执行动作」区块）
    assert all(
        ACTION_LEDGER_HEADER.strip() not in (c["system"] or "")
        for c in llm.main_calls
    )


def _check(estimated: int, *, overflow: bool = False) -> ContextBudgetCheck:
    return ContextBudgetCheck(
        estimated_tokens=estimated,
        max_tokens=4096,
        context_length=600000,
        overflow=overflow,
        window_source="explicit",
        system_tokens=0,
        messages_tokens=estimated,
        tool_schemas_tokens=0,
    )


class _StubCompressor:
    """返回一个「比原文还大」的摘要 ⇒ 无收益."""

    def __init__(self, summary: str) -> None:
        self._summary = summary
        self.calls = 0

    async def compress_turns(self, turns, latest_message, **kwargs):
        self.calls += 1
        return CompressionResult(
            compression_id="cmp_stub",
            turn_range="1-1",
            original_tokens=1,
            compressed_tokens=1,
            compression_ratio=1.0,
            summary=self._summary,
        )


@pytest.mark.asyncio
async def test_no_gain_blocks_and_does_not_retry(capsys):
    budget = RunContextBudget(
        ok=True,
        context_length=600000,
        max_tokens=4096,
        window_source="explicit",
        threshold_tokens=64000,
        compression_enabled=True,
        protect_last_n=3,
        target_ratio=0.2,
    )
    messages = [{"role": "user", "content": [{"type": "text", "text": "go"}]}]
    for i in range(8):
        messages.append({
            "role": "assistant",
            "content": [{"type": "tool_use", "id": f"c{i}", "name": "echo", "input": {}}],
        })
        messages.append({
            "role": "user",
            "content": [{"type": "tool_result", "tool_use_id": f"c{i}", "content": "x" * 100}],
        })

    comp = _InLoopCompressor(
        llm=None, budget=budget, ctx=None, protected_ids=set(),
    )
    stub = _StubCompressor(summary="S" * 600000)  # 摘要（≈150k tokens）比 before 还大
    comp._compressor = stub

    check = _check(120000)
    out_messages, summary, post = await comp.maybe_compress(
        turn=1, messages=messages, system_base="sys", turn_tools=None, check=check,
    )
    assert out_messages is messages, "无收益不得应用（messages 原样）"
    assert summary == ""
    assert post is None
    assert comp.blocked is True
    assert comp.count == 0
    out = capsys.readouterr().out
    assert "yielded no gain" in out

    # 再调用（估算更高）⇒ 已封口，不再调压缩器
    before = stub.calls
    _again, _s, post2 = await comp.maybe_compress(
        turn=2, messages=messages, system_base="sys", turn_tools=None,
        check=_check(200000),
    )
    assert post2 is None
    assert stub.calls == before, "封口后不得重试"


# ══════════════════════════════════════════════════════════════════════
# 4b. ContextChecker 看到压缩后的最终上下文：规则 B / C 不假告警
# ══════════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_checker_sees_compressed_context_without_false_alarm(tmp_path, monkeypatch):
    import sqlite3

    from shepherd.security.audit import AuditLogger

    history: list[dict[str, str]] = []
    for i in range(12):
        history.append({"role": "user", "content": f"hist-u{i}"})
        history.append({"role": "assistant", "content": f"hist-a{i}"})

    runtime = tmp_path / "runtime.db"
    conn = sqlite3.connect(runtime)
    conn.executescript(
        """
        CREATE TABLE messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id TEXT NOT NULL,
            role TEXT NOT NULL,
            content TEXT NOT NULL,
            is_compressed INTEGER DEFAULT 0,
            compression_id TEXT
        );
        """
    )
    for i, m in enumerate(history):
        conn.execute(
            "INSERT INTO messages (session_id, role, content) VALUES (?, ?, ?)",
            ("s-333", m["role"], m["content"]),
        )
    conn.commit()
    conn.close()

    audit = AuditLogger(str(tmp_path / "audit.db"))
    registry = _registry()
    registry.set_audit_logger(audit)
    registry.set_session_id("s-333")

    llm = _InlineLLM(n_tool_turns=10)
    monkeypatch.setenv("SHEPHERD_RUNTIME_DB_PATH", str(runtime))
    with patch("shepherd.core.loop.LLM") as llm_cls:
        llm_cls.from_merged_config.return_value = llm.mock
        outcome = await agent_loop_outcome(
            "go", _cfg(max_turns=14), registry=registry, session_history=history
        )

    assert outcome.exit_reason == EXIT_COMPLETED
    assert llm.summary_calls >= 1, "必须真的压过（否则这条用例没验到东西）"

    rows = audit.get_context_checks("s-333")
    captures = [r for r in rows if r["check_type"] == "capture"]
    assert captures, "checker 必须跑过"
    mismatches = [r for r in captures if r["status"] == "mismatch"]
    assert not mismatches, f"压缩后 checker 假告警: {mismatches[0]['detail']}"

    # 压缩批次台账落账（规则 B 的合法裁剪证据）
    batches = audit.get_compression_batches("s-333")
    assert len(batches) >= 1
    # 0.9.2 · #582：两个守恒计数与批次同一次落账（checker 有记录就一定有计数）
    assert "dropped_tool_calls" in batches[0]
    assert "accounted_tool_calls" in batches[0]
    accounting_rows = [
        r for r in rows if r["check_type"] == "in_turn_tool_accounting"
    ]
    assert accounting_rows, "每请求都落 in_turn_tool_accounting 行"
    assert all(r["status"] == "ok" for r in accounting_rows)


# ══════════════════════════════════════════════════════════════════════
# 5. 溢出结局如实记录：turn_journal=interrupted + 投递文案说清「问题未回答」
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


def _rows(db: Path) -> list[dict]:
    import sqlite3

    conn = sqlite3.connect(str(db))
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute("SELECT * FROM turn_journal ORDER BY rowid")]
    finally:
        conn.close()


def _journal_core(tmp_path: Path):
    db = tmp_path / "runtime.db"
    sm = SessionManager(db_path=str(db))
    sm.ensure_schema()
    journal = TurnJournal(str(db), reconcile=True, reconcile_profiles=(PROFILE,))
    adapter = _ProbeAdapter()
    router = AgentRouter(
        mode="shared",
        db_path=str(tmp_path / "router.db"),
        profile_names=[PROFILE],
        default_profile=PROFILE,
    )
    core = GatewayCore(
        adapter=adapter,
        router=router,
        delivery=DeliveryEngine(),
        session_manager=sm,
        context_assembler=ContextAssembler(),
        agent_fn=None,
        profile_config_loader=lambda pid: {
            "model": {"default": "test-model"},
            "runtime": {"length_continuation_max": 0, "ack": {"done_prefix": True}},
            "max_turns": 6,
        },
        turn_journal=journal,
    )
    return core, adapter, db, journal


def _install_outcome(monkeypatch, factory) -> None:
    async def _fake(user_message, config, **kwargs):  # noqa: ANN001
        return factory(user_message)

    monkeypatch.setattr(loop_mod, "agent_loop_outcome", _fake)


@pytest.mark.asyncio
async def test_context_overflow_turn_journal_is_interrupted_not_completed(
    tmp_path, monkeypatch,
):
    def _factory(_msg):
        return RunOutcome(
            text="⛔ diagnostic prose",
            exit_reason=EXIT_CONTEXT_OVERFLOW,
            tool_counts={"echo": 9},
            remaining=3,
            max_turns=12,
        )

    _install_outcome(monkeypatch, _factory)
    core, adapter, db, _journal = _journal_core(tmp_path)

    set_locale("zh")
    try:
        results = await core.process({"text": "go"})
    finally:
        set_locale("en")

    resp = results[0]["response"]
    # 投递文案说清「被上下文预算截断，问题未回答」+ 不是最终结论
    assert "本轮被上下文预算截断，问题未回答" in resp, resp
    assert "不是最终结论" in resp
    assert adapter.sent == [resp]

    rows = _rows(db)
    assert len(rows) == 1
    assert rows[0]["status"] == "interrupted", rows[0]
    assert rows[0]["interrupt_reason"] == "context_overflow"
    assert rows[0]["assistant_content"] == resp
    assert rows[0]["ended_at"], "interrupted 行必须有 ended_at"


@pytest.mark.asyncio
async def test_normal_completed_turn_journal_unchanged(tmp_path, monkeypatch):
    def _factory(_msg):
        return RunOutcome(
            text="all done",
            exit_reason=EXIT_COMPLETED,
            tool_counts={"echo": 2},
            remaining=4,
            max_turns=12,
        )

    _install_outcome(monkeypatch, _factory)
    core, adapter, db, _journal = _journal_core(tmp_path)

    results = await core.process({"text": "go"})
    assert results[0]["exit_reason"] == EXIT_COMPLETED
    assert "✅" in results[0]["response"]

    rows = _rows(db)
    assert rows[0]["status"] == "completed"
    assert not rows[0]["interrupt_reason"]
    assert adapter.sent == [results[0]["response"]]


def test_turn_journal_interrupt_turn_is_idempotent(tmp_path):
    db = tmp_path / "runtime.db"
    journal = TurnJournal(str(db), reconcile=True, reconcile_profiles=(PROFILE,))
    turn_id = journal.begin_turn(session_id="s1", profile_id=PROFILE, user_content="q")
    journal.note_tool(turn_id, "echo")

    assert journal.interrupt_turn(
        turn_id, reason="context_overflow", assistant_content="notice"
    ) is True
    # 幂等：已不在 in_flight ⇒ 再次调用返回 False，不覆盖已有行
    assert journal.interrupt_turn(
        turn_id, reason="sigterm", assistant_content="other"
    ) is False
    assert journal.interrupt_turn("no-such-turn", reason="context_overflow") is False

    rows = _rows(db)
    assert rows[0]["status"] == "interrupted"
    assert rows[0]["interrupt_reason"] == "context_overflow"
    assert rows[0]["assistant_content"] == "notice"


# ══════════════════════════════════════════════════════════════════════
# 6. 预算解析：RunContextBudget 带上压缩策略字段（同一份解析）
# ══════════════════════════════════════════════════════════════════════

def test_run_context_budget_carries_compression_policy():
    budget = resolve_run_context_budget(_cfg(compression={
        "threshold": 0.05, "protect_last_n": 7, "target_ratio": 0.3,
    }))
    assert budget.ok is True
    assert budget.threshold_tokens > 0
    assert budget.compression_enabled is True
    assert budget.protect_last_n == 7
    assert budget.target_ratio == pytest.approx(0.3)
    assert not budget.disabled_reason

    disabled = resolve_run_context_budget(_cfg(compression={"enabled": False}))
    assert disabled.compression_enabled is False


def test_tail_turn_count_counts_dialogue_not_tool_rows_and_caps_tokens():
    """protect_last_n 只数人类消息/AI 文本结论，工具消息不占名额；另受 token 封顶."""
    from shepherd.context.compressor import split_message_turns, tail_turn_count

    # 10 轮对话 = 20 条人类/AI 消息；下限 6 条 ⇒ 尾部保留 3 轮
    dialogue = []
    for i in range(10):
        dialogue.append({"role": "user", "content": f"u{i}"})
        dialogue.append({"role": "assistant", "content": f"a{i}"})
    assert tail_turn_count(dialogue, min_messages=6, max_tail_tokens=1_000_000) == 3

    # 纯工具回合（tool_use/tool_result）不计入 protect_last_n 条数
    tool_only = [{"role": "user", "content": [{"type": "text", "text": "go"}]}]
    for i in range(30):
        tool_only.append({
            "role": "assistant",
            "content": [{"type": "tool_use", "id": f"c{i}", "name": "echo", "input": {}}],
        })
        tool_only.append({
            "role": "user",
            "content": [{"type": "tool_result", "tool_use_id": f"c{i}", "content": "x" * 200}],
        })
    # 没有足够 AI 文本结论时退化为按轮兜底：仍只保护最近 20 轮，不会因工具消息不计数而整段不压
    assert tail_turn_count(tool_only, min_messages=20, max_tail_tokens=1_000_000) == 20
    assert len(split_message_turns(tool_only)) > 20

    # 巨型工具输出：token 预算先封顶（最后一条所在轮次保留）
    huge = [{"role": "user", "content": [{"type": "text", "text": "go"}]}]
    for i in range(10):
        huge.append({"role": "assistant", "content": [{"type": "tool_use", "id": f"h{i}", "name": "echo", "input": {}}]})
        huge.append({"role": "user", "content": [{"type": "tool_result", "tool_use_id": f"h{i}", "content": "x" * 40000}]})
    assert tail_turn_count(huge, min_messages=20, max_tail_tokens=10_000) == 1


# ══════════════════════════════════════════════════════════════════════
# 7. 0.9.2 · #582 回合内动作账本（确定性，不过 LLM 文本摘要）
# ══════════════════════════════════════════════════════════════════════
#
# 钉住：
#   · 单用户回合 80+ 次工具调用触发压缩后：近期配对完整，其余每个 in-turn 调用
#     在账本中有且仅有一行、顺序正确、工具名/关键参数/状态/短结果可核对；
#   · 账本注入 system 尾段的**独立区块**，不是「历史摘要」正文、不带
#     ``[早期对话]`` 前缀；没有账本时 system 提示与 0.9.1 逐字一致；
#   · 纯历史压缩仍走 LLM 文本摘要；只有回合内候选时跳过摘要 LLM 调用；
#   · 并行工具调用 / 结果缺失 / 错误结果 / 重复压缩去重 / no-gain 不提交账本 /
#     构造异常不丢消息 / 敏感信息脱敏；
#   · 压缩结果暴露 ``dropped_tool_calls`` / ``accounted_tool_calls``（供 M2）。

_LEDGER_REDACTED = "<redacted>"


def _tool_turn(
    call_id: str,
    *,
    name: str = "echo",
    args: dict | None = None,
    result: str = "ok",
    is_error: bool = False,
) -> list[dict]:
    """一轮工具调用：assistant(tool_use) + user(tool_result) 成对消息."""
    assistant = {
        "role": "assistant",
        "content": [
            {
                "type": "tool_use",
                "id": call_id,
                "name": name,
                "input": {"text": call_id} if args is None else args,
            }
        ],
    }
    block: dict = {"type": "tool_result", "tool_use_id": call_id, "content": result}
    if is_error:
        block["is_error"] = True
    return [assistant, {"role": "user", "content": [block]}]


def _stream(
    call_ids: list[str],
    *,
    anchor: dict | None = None,
    result: str = "ok",
) -> list[dict]:
    """用户消息（锚点）+ 若干工具轮次的 messages 流."""
    messages: list[dict] = [
        anchor
        if anchor is not None
        else {"role": "user", "content": [{"type": "text", "text": "go"}]}
    ]
    for cid in call_ids:
        messages.extend(_tool_turn(cid, result=result))
    return messages


def _ledger_lines(system: str) -> list[str]:
    """从 system 提示里取动作账本的条目行."""
    return [ln for ln in (system or "").splitlines() if ln.startswith("- #")]


def _assert_ledger_line_shape(line: str) -> None:
    """一行账本必须含 序号 / 工具名 / args / 状态，且不超行宽上限."""
    assert len(line) <= 400, f"账本行超过 400 字符（{len(line)}）: {line[:80]}…"
    head, _, rest = line.partition(" · args=")
    assert head.startswith("- #") and head.split(" ", 2)[1].startswith("#")
    assert " · " in rest, f"缺少状态段: {line[:120]}"
    args_json, _, tail = rest.partition(" · ")
    # 关键参数是合法 JSON（紧凑、key 排序）
    import json as _json

    parsed = _json.loads(args_json)
    assert isinstance(parsed, dict)
    status, _, _result = tail.partition(" · ")
    assert status in ("ok", "error", "missing"), f"未知状态: {status!r}"


@pytest.mark.asyncio
async def test_in_turn_ledger_repro_86_tool_calls(capsys):
    """#582 复现：单用户回合 86 次工具调用 ⇒ 近端配对完整 + 其余每次调用各一行账本.

    压缩后：head 轮 + 近期整轮（token 封顶）留在 messages 且配对完整；**被裁掉的
    每一次工具调用各有且仅有一行**账本、顺序与调用顺序一致（不变量是「守恒」，
    具体条数由尾部保留轮数决定）；system 含账本标题与动作内容，且不含
    ``[早期对话]`` 前缀（不是「早期对话」）。
    """
    n_calls = 86
    llm = _InlineLLM(n_tool_turns=n_calls)
    outcome = await _run(
        _cfg(max_turns=n_calls + 9), llm, registry=_registry(big_chars=6000)
    )

    out = capsys.readouterr().out
    assert outcome.exit_reason == EXIT_COMPLETED, outcome.text[:300]
    assert "[loop] 🗜️ in-loop compression #1" in out, out[-2000:]
    assert "in_turn_calls=" in out
    assert llm.summary_calls == 0, "当前回合的工具轮次不得交给摘要 LLM"

    last = llm.main_calls[-1]
    system = last["system"]
    messages = last["messages"]

    # ── 1. 近端配对完整（整轮保留，tool_use/tool_result 成对不拆）──
    pairing = check_turn_step_pairing(messages)
    assert pairing.is_ok, f"配对被破坏: {pairing.detail}"
    kept_ids: set[str] = set()
    for msg in messages:
        if msg.get("role") != "assistant":
            continue
        for block in msg.get("content") or []:
            if isinstance(block, dict) and block.get("type") == "tool_use":
                kept_ids.add(str(block.get("id")))

    # ── 2. 账本条目：顺序正确、无重复、工具名/参数/状态/短结果可核对 ──
    assert ACTION_LEDGER_HEADER.strip() in system
    assert ACTION_LEDGER_INTRO.strip() in system
    assert "[早期对话]" not in system
    lines = _ledger_lines(system)
    assert lines, "账本必须有条目"

    ledger_nums: list[int] = []
    for line in lines:
        _assert_ledger_line_shape(line)
        assert "· ok ·" in line, f"状态应为 ok: {line[:120]}"
        assert 'echo · args={"text":"arg-' in line, f"工具名/参数不可核对: {line[:120]}"
        num = int(line.split('"arg-', 1)[1].split('"')[0])
        ledger_nums.append(num)
        # 短结果摘要 ≤ 160 字符
        short = line.rsplit(" · ", 1)[-1]
        assert len(short) <= 160, f"短结果摘要有 {len(short)} 字符（上限 160）"

    # 顺序 = 调用顺序；无重复；序号从 #1 连续
    assert ledger_nums == sorted(ledger_nums), f"账本顺序错乱: {ledger_nums[:10]}"
    assert len(ledger_nums) == len(set(ledger_nums)), "账本出现重复条目"
    seqs = [int(ln.split()[1].lstrip("#")) for ln in lines]
    assert seqs == list(range(1, len(lines) + 1))

    # ── 3. 覆盖守恒：86 次调用 = 保留在 messages 里的 + 账本里的，两两不交 ──
    all_calls = {f"call_{i}" for i in range(1, n_calls + 1)}
    ledger_ids = {f"call_{n}" for n in ledger_nums}
    assert kept_ids | ledger_ids == all_calls, (
        f"有调用没被交代：{sorted(all_calls - (kept_ids | ledger_ids))[:5]}"
    )
    assert kept_ids & ledger_ids == set(), "同一次调用既在 messages 又在账本"
    # 留在 messages 的是 head 轮 + 近期整轮（token 封顶），其余全部落账本 ⇒
    # 「被裁掉的每一次工具调用都有一行账本」才是 #582 的不变量，条数由保留轮数决定。
    assert "call_1" in kept_ids, "head 轮（首次调用）必须留在 messages"
    assert f"call_{n_calls}" in kept_ids, "最后一轮必须留在 messages"
    assert 3 < len(kept_ids) < 30, f"保留轮数应远小于 86（实得 {len(kept_ids)}）"
    assert len(ledger_ids) == n_calls - len(kept_ids), (
        f"账本条数 {len(ledger_ids)} != 被裁调用数 {n_calls - len(kept_ids)}"
    )
    assert len(ledger_ids) >= 60, f"绝大多数调用应进账本（实得 {len(ledger_ids)}）"

    # ── 4. head 轮（首条用户消息）一直在 ──
    assert messages[0]["role"] == "user"
    assert messages[0]["content"][0]["text"] == "go"


def test_in_turn_ledger_entry_shape_status_and_parallel_calls():
    """账本条目：并行调用/逆序结果/缺失结果/错误结果 全部按执行顺序成行."""
    turns = [
        [
            {
                "role": "assistant",
                "content": [
                    {"type": "tool_use", "id": "p1", "name": "terminal",
                     "input": {"command": "git status", "b": 1}},
                    {"type": "tool_use", "id": "p2", "name": "echo",
                     "input": {"text": "hi"}},
                ],
            },
            {
                "role": "user",
                # 结果块故意逆序给出 ⇒ 账本仍按 tool_use 出现顺序排列
                "content": [
                    {"type": "tool_result", "tool_use_id": "p2", "content": "line1\nline2\n"},
                    {"type": "tool_result", "tool_use_id": "p1",
                     "content": "Error executing tool 'terminal': boom"},
                ],
            },
        ],
        [  # 结果缺失（tool_result 没配对到）
            {"role": "assistant",
             "content": [{"type": "tool_use", "id": "p3", "name": "echo",
                          "input": {"text": "x" * 500}}]},
        ],
        [  # is_error 标记
            {"role": "assistant",
             "content": [{"type": "tool_use", "id": "p4", "name": "echo", "input": {}}]},
            {"role": "user",
             "content": [{"type": "tool_result", "tool_use_id": "p4",
                          "content": "bad", "is_error": True}]},
        ],
    ]

    entries, dropped = build_in_turn_action_ledger(turns)
    assert dropped == ["p1", "p2", "p3", "p4"]
    assert [e.tool for e in entries] == ["terminal", "echo", "echo", "echo"]
    assert [e.status for e in entries] == ["error", "ok", "missing", "error"]
    # 关键参数：紧凑 JSON + key 排序
    assert entries[0].args == '{"b":1,"command":"git status"}'
    # 短结果：去换行
    assert entries[1].result == "line1 line2"
    assert entries[2].result == "(no tool_result)"
    # 单字段截断到 ~200 字符
    import json as _json

    long_field = _json.loads(entries[2].args)["text"]
    assert len(long_field) <= 200, f"单字段未截断: {len(long_field)}"
    # 未分配序号（由提交账本时续编）
    assert [e.seq for e in entries] == [0, 0, 0, 0]

    for i, entry in enumerate(entries, 1):
        entry.seq = i
    block = render_action_ledger(entries)
    assert block.startswith(ACTION_LEDGER_HEADER)
    assert ACTION_LEDGER_INTRO.strip() in block
    lines = [ln for ln in block.splitlines() if ln.startswith("- #")]
    assert len(lines) == 4
    for line in lines:
        _assert_ledger_line_shape(line)


def test_in_turn_ledger_redacts_secrets():
    """参数 / 结果里的 token、Authorization、cookie、Bearer 凭据不得进账本."""
    entry = build_action_ledger_entry(
        tool_use_id="c1",
        tool="http",
        raw_input={
            "token": "abc123-secret-value",
            "api_key": "sk-live-1234567890",
            "Authorization": "Bearer eyJhbGciOiJIUzI1NiJ9.payload.sig",
            "nested": {"secret_value": "deep-secret-777", "keep": "fine"},
            "note": "call with Bearer eyJhbGciOiJIUzI1NiJ9.abcdef.ghijkl",
            "query": "ok",
        },
        result_block={
            "type": "tool_result",
            "tool_use_id": "c1",
            "content": (
                "HTTP 200\nAuthorization: Bearer eyJhbGciOiJIUzI1NiJ9.aaaa.bbbb\n"
                "set-cookie: session=abcdef123456\npassword=hunter2\nall good"
            ),
        },
    )
    entry.seq = 1
    rendered = render_action_ledger([entry])

    for secret in (
        "abc123-secret-value",
        "sk-live-1234567890",
        "eyJhbGciOiJIUzI1NiJ9",
        "deep-secret-777",
        "abcdef123456",
        "hunter2",
    ):
        assert secret not in rendered, f"凭据泄漏进账本: {secret}"
    assert rendered.count(_LEDGER_REDACTED) >= 4
    # 非敏感字段照常保留（不是把整条都抹掉）
    assert '"query":"ok"' in rendered
    assert '"keep":"fine"' in rendered
    assert "all good" in rendered


def test_compose_history_summary_byte_identical_without_ledger():
    """没有动作账本时 system 提示与 0.9.1 逐字一致；账本单独成段、排在摘要之后."""
    base = "SYS-BASE"
    # 0.9.1 逐字口径
    assert _compose_history_summary(base, "S1") == (
        f"{base}\n\n## 历史摘要 · History summary\nS1"
    )
    assert _compose_history_summary(base, "") == base
    assert _compose_history_summary("", "") is None
    assert _compose_history_summary(None, "") is None
    assert _compose_history_summary(None, "S1") == (
        "## 历史摘要 · History summary\nS1"
    )

    entry = build_action_ledger_entry(
        tool_use_id="c1",
        tool="echo",
        raw_input={"text": "hi"},
        result_block={"type": "tool_result", "tool_use_id": "c1", "content": "ok"},
    )
    entry.seq = 1
    ledger = render_action_ledger([entry])

    # 只有账本（无历史摘要）⇒ 只有账本区块，不产生「历史摘要」标题
    only_ledger = _compose_history_summary(base, "", ledger)
    assert only_ledger == f"{base}\n\n{ledger.rstrip()}"
    assert "## 历史摘要 · History summary" not in only_ledger

    # 两者都有 ⇒ 「历史摘要 → 本轮动作账本」顺序、分别成段
    both = _compose_history_summary(base, "S1", ledger)
    assert both.index("## 历史摘要 · History summary") < both.index(
        ACTION_LEDGER_HEADER.strip()
    )
    assert both.count(ACTION_LEDGER_HEADER.strip()) == 1


@pytest.mark.asyncio
async def test_no_gain_does_not_commit_ledger(capsys):
    """无收益 ⇒ 不应用压缩、不提交账本（不能「messages 没变但账本变了」）."""
    budget = RunContextBudget(
        ok=True, context_length=600000, max_tokens=4096, window_source="explicit",
        threshold_tokens=64000, compression_enabled=True, protect_last_n=3,
        target_ratio=0.2,
    )
    messages = _stream(["c1", "c2", "c3", "c4", "c5", "c6", "c7", "c8"])
    comp = _InLoopCompressor(
        llm=None, budget=budget, ctx=None, protected_ids=set(),
        current_turn_msg=messages[0],
    )

    # 巨型 system 基础提示 ⇒ 压缩后估算仍 >= before ⇒ no-gain
    out_messages, summary, post = await comp.maybe_compress(
        turn=1, messages=messages, system_base="S" * 600000, turn_tools=None,
        check=_check(64001),
    )
    assert out_messages is messages, "无收益不得应用（messages 原样）"
    assert summary == ""
    assert post is None
    assert comp.blocked is True
    assert comp.count == 0
    assert comp.ledger_entries == [] and comp.ledger_text == "", "账本不得被提交"
    out = capsys.readouterr().out
    assert "yielded no gain" in out


@pytest.mark.asyncio
async def test_ledger_build_failure_keeps_messages_and_ledger(capsys):
    """账本构造异常（消息形状异常）⇒ 不裁剪 in-turn 候选、保持原 messages 与原账本."""
    audit = _FakeAudit()
    ctx = SimpleNamespace()
    budget = RunContextBudget(
        ok=True, context_length=600000, max_tokens=4096, window_source="explicit",
        threshold_tokens=64000, compression_enabled=True, protect_last_n=3,
        target_ratio=0.2,
    )
    messages = _stream(["c1", "c2", "c3", "c4", "c5", "c6", "c7", "c8"])
    # 把候选区里的一次 tool_use 打成畸形（缺 name）⇒ 账本构造必须抛错
    messages[7]["content"][0]["name"] = ""
    comp = _InLoopCompressor(
        llm=None, budget=budget, audit=audit, ctx=ctx, session_id="s-582",
        protected_ids=set(), current_turn_msg=messages[0],
    )

    out_messages, summary, post = await comp.maybe_compress(
        turn=1, messages=messages, system_base="sys", turn_tools=None,
        check=_check(120000),
    )
    assert out_messages is messages, "构造异常 ⇒ 不得裁剪任何候选"
    assert post is None and summary == "" and comp.count == 0
    assert comp.ledger_entries == [] and comp.ledger_text == ""
    assert audit.batches == [], "构造异常 ⇒ 不得落压缩批次台账"
    assert audit.decisions, "必须记录决策"
    assert "ledger build failed" in audit.decisions[-1]["summary"]
    assert "ledger build failed" in capsys.readouterr().out
    assert not hasattr(ctx, "compression")


def test_build_in_turn_action_ledger_rejects_malformed_shapes():
    """畸形消息形状 ⇒ 抛 ActionLedgerError（调用方据此不裁剪，不静默丢条目）."""
    with pytest.raises(ActionLedgerError):
        build_in_turn_action_ledger(
            [[{"role": "assistant",
               "content": [{"type": "tool_use", "name": "echo", "input": {}}]}]]
        )
    with pytest.raises(ActionLedgerError):
        build_in_turn_action_ledger(
            [[{"role": "assistant",
               "content": [{"type": "tool_use", "id": "c1", "name": "", "input": {}}]}]]
        )
    with pytest.raises(ActionLedgerError):
        build_in_turn_action_ledger(
            [[{"role": "user",
               "content": [{"type": "tool_result", "content": "x"}]}]]
        )
    with pytest.raises(ActionLedgerError):
        build_in_turn_action_ledger([["not-a-dict"]])
    with pytest.raises(ActionLedgerError):
        build_in_turn_action_ledger([[{"role": "assistant", "content": 42}]])


@pytest.mark.asyncio
async def test_repeated_compression_dedupes_ledger_by_tool_use_id():
    """多次压缩：按 tool_use_id 去重、保持首次出现顺序、序号连续；计数守恒."""
    audit = _FakeAudit()
    ctx = SimpleNamespace()
    budget = RunContextBudget(
        ok=True, context_length=600000, max_tokens=4096, window_source="explicit",
        threshold_tokens=64000, compression_enabled=True, protect_last_n=3,
        target_ratio=0.2,
    )
    anchor = {"role": "user", "content": [{"type": "text", "text": "go"}]}
    messages = _stream(["c1", "c2", "c3", "c4", "c5", "c6", "c7", "c8"], anchor=anchor)
    comp = _InLoopCompressor(
        llm=None, budget=budget, audit=audit, ctx=ctx, session_id="s-582",
        protected_ids=set(), current_turn_msg=anchor,
    )

    _out1, _s1, post1 = await comp.maybe_compress(
        turn=1, messages=messages, system_base="sys", turn_tools=None,
        check=_check(120000),
    )
    assert post1 is not None, "第一次压缩必须生效"
    assert [e.tool_use_id for e in comp.ledger_entries] == ["c4", "c5"]
    assert [e.seq for e in comp.ledger_entries] == [1, 2]

    batch1 = ctx.compression
    assert batch1.dropped_tool_calls == 2
    assert batch1.accounted_tool_calls == 2
    assert audit.batches and audit.batches[-1]["compression_id"] == batch1.compression_id

    # 第二轮：同一批 tool_use_id 里 c4 又出现（重复）+ 新调用 c9
    messages2 = _stream(["c1", "c2", "c3", "c4", "c9", "c10", "c11", "c12"], anchor=anchor)
    _out2, _s2, post2 = await comp.maybe_compress(
        turn=2, messages=messages2, system_base="sys", turn_tools=None,
        check=_check(500000),
    )
    assert post2 is not None, "第二次压缩必须生效"
    # 去重：c4 不重复记，新条目续编 #3；顺序 = 首次出现顺序
    assert [e.tool_use_id for e in comp.ledger_entries] == ["c4", "c5", "c9"]
    assert [e.seq for e in comp.ledger_entries] == [1, 2, 3]
    assert comp.ledger_text.count("- #") == 3
    batch2 = ctx.compression
    assert batch2.dropped_tool_calls == 2, "本轮裁掉 c4 + c9 两次调用"
    assert batch2.accounted_tool_calls == 2, "c4 已在账本里（去重但仍算交代过）"


class _FakeAudit:
    """最小审计替身：只记压缩批次 + 决策."""

    def __init__(self) -> None:
        self.batches: list[dict] = []
        self.decisions: list[dict] = []

    def log_compression_batch(self, **kwargs) -> None:
        self.batches.append(dict(kwargs))

    def log_decision(self, **kwargs) -> None:
        self.decisions.append(dict(kwargs))


@pytest.mark.asyncio
async def test_ledger_only_batch_skips_summary_llm_and_exposes_counts():
    """只有回合内候选 ⇒ 跳过摘要 LLM 调用，并暴露 dropped/accounted 计数（M2 用）."""
    audit = _FakeAudit()
    ctx = SimpleNamespace()
    budget = RunContextBudget(
        ok=True, context_length=600000, max_tokens=4096, window_source="explicit",
        threshold_tokens=64000, compression_enabled=True, protect_last_n=3,
        target_ratio=0.2,
    )
    messages = _stream(["c1", "c2", "c3", "c4", "c5", "c6", "c7", "c8"])
    comp = _InLoopCompressor(
        llm=None, budget=budget, audit=audit, ctx=ctx, session_id="s-582",
        protected_ids=set(), current_turn_msg=messages[0],
    )

    out_messages, summary, post = await comp.maybe_compress(
        turn=1, messages=messages, system_base="sys", turn_tools=None,
        check=_check(120000),
    )
    assert post is not None
    assert summary == "", "回合内候选不产生文本摘要"
    assert comp._compressor is None, "只有回合内候选时不得构造/调用摘要压缩器"
    assert len(out_messages) < len(messages)
    assert comp.ledger_text.startswith(ACTION_LEDGER_HEADER)

    batch = ctx.compression
    assert batch.dropped_tool_calls == 2 and batch.accounted_tool_calls == 2
    assert batch.summary == "", "账本批次的 summary 如实为空（无文本摘要）"
    assert audit.batches and audit.decisions
    # 0.9.2 · #582：批次的守恒计数随落账一起写入（checker 据此判等）
    assert audit.batches[-1]["dropped_tool_calls"] == 2
    assert audit.batches[-1]["accounted_tool_calls"] == 2
    assert audit.decisions[-1]["summary"].startswith("Turn 1: in-loop compression #1")

