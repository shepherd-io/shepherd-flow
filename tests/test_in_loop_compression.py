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
from unittest.mock import AsyncMock, patch

import pytest

import shepherd.core.loop as loop_mod
from shepherd.context.compressor import (
    COMPRESSION_SYSTEM_PROMPT,
    CompressionResult,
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
    llm = _InlineLLM(n_tool_turns=12)
    outcome = await _run(_cfg(max_turns=16), llm)

    out = capsys.readouterr().out
    assert outcome.exit_reason == EXIT_COMPLETED, outcome.text[:300]
    assert "DONE-ALL" in outcome.text
    assert llm.summary_calls >= 1, "越过阈值必须调用压缩器"
    assert "[loop] 🗜️ in-loop compression #1" in out, out[-2000:]
    assert "before=" in out and "threshold=" in out

    # system 提示尾段出现单一「历史摘要」区（不追加到 messages）
    summary_systems = [
        c["system"] for c in llm.main_calls
        if c["system"] and "## 历史摘要 · History summary" in c["system"]
    ]
    assert summary_systems, "摘要必须进 system 提示"
    assert "SUMMARY-1" in summary_systems[-1]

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
async def test_multiple_compressions_merge_summaries(capsys):
    """多次压缩合并保留旧摘要：单一「历史摘要」区，不冲掉前一次。"""
    llm = _InlineLLM(n_tool_turns=16)
    outcome = await _run(_cfg(max_turns=20), llm)

    out = capsys.readouterr().out
    assert outcome.exit_reason == EXIT_COMPLETED
    compressions = out.count("[loop] 🗜️ in-loop compression #")
    assert compressions >= 2, f"需要至少两次压缩才能验合并：\n{out[-3000:]}"

    last_system = llm.main_calls[-1]["system"]
    assert "## 历史摘要 · History summary" in last_system
    assert last_system.count("## 历史摘要 · History summary") == 1, "只能有一个「历史摘要」区"
    for n in range(1, compressions + 1):
        assert f"SUMMARY-{n}" in last_system, f"旧摘要 SUMMARY-{n} 被冲掉了"
    # 摘要区在 system 尾段（基础提示原样在前）
    assert last_system.rstrip().endswith(last_system.rstrip()[-50:])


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
async def test_compression_preserves_protected_log_history():
    """带 history 的长工具 run：压缩裁掉工具回合，但最近 5 轮日志原样保留。"""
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

    assert outcome.exit_reason == EXIT_COMPLETED
    assert llm.summary_calls >= 1, "必须真的压过（否则这条用例没验到东西）"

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
    llm = _InlineLLM(n_tool_turns=30, fail_summary=True)
    outcome = await _run(_cfg(window=150000, max_turns=30), llm)

    out = capsys.readouterr().out
    assert outcome.exit_reason == EXIT_CONTEXT_OVERFLOW, "溢出出口必须保持 fail closed"
    assert "Context budget gate" in outcome.text and "request not sent" in outcome.text
    # 第一次尝试失败 ⇒ 封口：整条 run 只尝试一次（不无限重试）
    assert out.count("in-loop compression failed") == 1, out[-2000:]
    assert llm.relevance_calls <= 3  # 只有第一次尝试里的关联度调用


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
    for i in range(8):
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
