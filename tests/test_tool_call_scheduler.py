"""工具调用并发调度 · Host-side tool-call scheduling (docs/design/tool-call-scheduling.md).

覆盖验收点：
  1. 切段：连续 safe 调用 = parallel 组；独占 = single 单例 + 屏障；组间串行
  2. 真实重叠：3 个 safe 调用全部 start 后才释放（A/B/C 重叠）
  3. 分段顺序：``[safe(A), safe(B), exclusive(W), safe(C)]`` 两段并行 → 屏障 → C
  4. 结果按模型顺序提交（即使完成顺序相反，``tool_call_id`` 配对）
  5. 缺省 / 无 classifier / classifier 抛错 / 参数无效 / 未知工具 ⇒ 独占屏障
  6. 池上限：cap=2 时第 3 个等前两个之一完成再 start；cap=1 全串行
  7. interrupt 中途：停止补新调用、已启动结果保留、未启动不伪造
  8. 审计落痕仍在模型顺序上串行（慢调用先落、快调用后落）
  9. 配置解析 / 校验（runtime.max_parallel_tool_calls 默认 4 · min 1 · max 32）
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import time
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from shepherd.config_loader import DEFAULT_MAX_PARALLEL_TOOL_CALLS
from shepherd.config_schema import CONFIG_SCHEMA
from shepherd.config_validator import validate_config
from shepherd.core.loop import agent_loop, resolve_max_parallel_tool_calls
from shepherd.core.tool_scheduler import (
    STAGE_PRE_EXEC,
    ToolCallSequencer,
    plan_tool_groups,
)
from shepherd.tools import (
    read_file as READ_FILE_TOOL,
    search_files_tool as SEARCH_FILES_TOOL,
    terminal as TERMINAL_TOOL,
    web_search as WEB_SEARCH_TOOL,
    write_file as WRITE_FILE_TOOL,
)
from shepherd.tools.registry import ToolRegistry
from shepherd.tools.session_search import create_session_search_tool
from tool_fixtures import probe_tool


# ── helpers ────────────────────────────────────────────────────────────


def _tc(call_id: str, name: str, args: dict[str, Any] | None = None) -> dict:
    return {"id": call_id, "name": name, "input": args if args is not None else {"text": name}}


def _tool_response(calls: list[dict], content: str = "") -> dict:
    return {
        "content": content,
        "tool_calls": calls,
        "usage": {"input_tokens": 10, "output_tokens": 3},
    }


def _text_response(text: str) -> dict:
    return {"content": text, "tool_calls": [], "usage": {"input_tokens": 1, "output_tokens": 1}}


class _RecordingLLM:
    """Fake LLM：记录每次调用收到的 messages（深拷贝）。"""

    def __init__(self, responses: list[dict]) -> None:
        self._responses = responses
        self.snapshots: list[list[dict]] = []
        self.mock = AsyncMock()
        self.mock.chat.side_effect = self._chat

    async def _chat(self, messages, **kwargs):
        self.snapshots.append(copy.deepcopy(messages))
        return self._responses[len(self.snapshots) - 1]


@contextlib.asynccontextmanager
async def _running(
    responses: list[dict],
    registry: ToolRegistry,
    *,
    max_parallel: int | None = None,
    **loop_kwargs: Any,
):
    """把 agent_loop 起成 task，交给测试体驱动门控事件。"""
    llm = _RecordingLLM(responses)
    runtime: dict[str, Any] = {}
    if max_parallel is not None:
        runtime["max_parallel_tool_calls"] = max_parallel
    config = {
        "model": "test-model",
        "base_url": "http://localhost",
        "max_turns": 4,
        "runtime": runtime,
    }
    with patch("shepherd.core.loop.LLM") as llm_cls:
        llm_cls.from_merged_config.return_value = llm.mock
        task = asyncio.create_task(
            agent_loop("go", config, registry=registry, profile="test", **loop_kwargs)
        )
        try:
            yield task, llm
        finally:
            if not task.done():
                task.cancel()
                with contextlib.suppress(BaseException):
                    await task


async def _wait_until(predicate, *, timeout: float = 3.0, what: str = "condition") -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            raise AssertionError(f"timeout waiting for {what}")
        await asyncio.sleep(0.01)


def _tool_result_blocks(snapshot: list[dict]) -> list[dict]:
    blocks: list[dict] = []
    for msg in snapshot:
        content = msg.get("content")
        if isinstance(content, list):
            for block in content:
                if isinstance(block, dict) and block.get("type") == "tool_result":
                    blocks.append(block)
    return blocks


class _GatedTools:
    """门控假工具工厂：handler 在 gate 释放前不返回（→ 可测重叠/顺序）。"""

    def __init__(self) -> None:
        self.started: list[str] = []
        self.finished: list[str] = []
        self.log: list[str] = []
        self._gates: dict[str, asyncio.Event] = {}

    def gate(self, label: str) -> asyncio.Event:
        return self._gates.setdefault(label, asyncio.Event())

    def release(self, label: str) -> None:
        self.gate(label).set()

    def release_all(self) -> None:
        for event in self._gates.values():
            event.set()

    def tool(self, label: str, *, safe: bool = True, hold: bool = True) -> dict:
        async def handler(text: str = "") -> str:
            self.started.append(label)
            self.log.append(f"start:{label}")
            if hold:
                await self.gate(label).wait()
            self.finished.append(label)
            self.log.append(f"end:{label}")
            return f"res:{label}"

        tool = probe_tool(label, handler, description=f"gated {label}", required=())
        if safe:
            tool["is_concurrency_safe"] = lambda _args: True
        return tool


class _RecordingAudit:
    def __init__(self) -> None:
        self.tools: list[str] = []
        self.decisions: list[dict] = []

    def log_tool_call(self, **kwargs: Any) -> int:
        self.tools.append(kwargs.get("tool_name", ""))
        return len(self.tools)

    def log_decision(self, **kwargs: Any) -> int:
        self.decisions.append(kwargs)
        return len(self.decisions)

    def log_metrics(self, **kwargs: Any) -> int:
        return 0


class _InterruptProvider:
    def __init__(self, returns: list) -> None:
        self._returns = list(returns)
        self.calls = 0

    def __call__(self):
        self.calls += 1
        if not self._returns:
            return None
        return self._returns.pop(0)


# ── 1. 切段（纯函数）──────────────────────────────────────────────────


class TestPlanToolGroups:
    def test_parallel_and_single_segmentation(self):
        calls = [{"name": "a"}, {"name": "b"}, {"name": "w"}, {"name": "c"}]
        groups = plan_tool_groups(calls, lambda tc: tc["name"] != "w")
        assert [(g.kind, g.indices) for g in groups] == [
            ("parallel", (0, 1)),
            ("single", (2,)),
            ("parallel", (3,)),
        ]

    def test_classifier_exception_is_exclusive_barrier(self):
        def _boom(_tc):
            raise RuntimeError("classifier exploded")

        groups = plan_tool_groups([{"name": "a"}], _boom)
        assert [(g.kind, g.indices) for g in groups] == [("single", (0,))]

    def test_all_safe_single_group_and_leading_exclusive(self):
        groups = plan_tool_groups(
            [{"name": "w"}, {"name": "a"}, {"name": "b"}],
            lambda tc: tc["name"] != "w",
        )
        assert [(g.kind, g.indices) for g in groups] == [
            ("single", (0,)),
            ("parallel", (1, 2)),
        ]

    def test_empty_and_all_exclusive(self):
        assert plan_tool_groups([], lambda _tc: True) == []
        groups = plan_tool_groups([{"name": "a"}, {"name": "b"}], lambda _tc: False)
        assert [(g.kind, g.indices) for g in groups] == [
            ("single", (0,)),
            ("single", (1,)),
        ]


# ── 2. 顺序围栏（单元）─────────────────────────────────────────────────


class TestSequencerUnit:
    @pytest.mark.asyncio
    async def test_wait_blocks_until_previous_call_done(self):
        seq = ToolCallSequencer(2)
        waiter = asyncio.create_task(seq.wait(STAGE_PRE_EXEC, 1))
        await asyncio.sleep(0.02)
        assert not waiter.done(), "第 2 个调用不得越过第 1 个调用"
        await seq.done(STAGE_PRE_EXEC, 0)
        await asyncio.wait_for(waiter, timeout=1)

    @pytest.mark.asyncio
    async def test_abort_unblocks_followers(self):
        seq = ToolCallSequencer(2)
        waiter = asyncio.create_task(seq.wait(STAGE_PRE_EXEC, 1))
        await asyncio.sleep(0.02)
        assert not waiter.done()
        await seq.abort(0)
        await asyncio.wait_for(waiter, timeout=1)

    @pytest.mark.asyncio
    async def test_out_of_order_done_still_advances_prefix(self):
        seq = ToolCallSequencer(3)
        await seq.done(STAGE_PRE_EXEC, 1)
        waiter = asyncio.create_task(seq.wait(STAGE_PRE_EXEC, 2))
        await asyncio.sleep(0.02)
        assert not waiter.done(), "0 还没完成，游标不能越过 0"
        await seq.done(STAGE_PRE_EXEC, 0)
        await asyncio.wait_for(waiter, timeout=1)


# ── 3. 分类器（fail-closed + opt-in 清单）───────────────────────────────


class TestClassifiers:
    @pytest.mark.asyncio
    async def test_default_no_classifier_and_unknown_are_exclusive(self):
        async def _echo(text: str = "") -> str:
            return f"echo:{text}"

        registry = ToolRegistry()
        registry.register(probe_tool("echo", _echo, required=()))
        assert registry.is_concurrency_safe("echo", {"text": "x"}) is False
        assert registry.is_concurrency_safe("not_registered", {}) is False
        assert registry.is_concurrency_safe("echo", None) is False

    def test_classifier_exception_and_non_true_are_exclusive(self):
        async def _echo(text: str = "") -> str:
            return f"echo:{text}"

        def _boom(_args):
            raise RuntimeError("boom")

        registry = ToolRegistry()
        boom = probe_tool("boom", _echo, required=())
        boom["is_concurrency_safe"] = _boom
        truthy = probe_tool("truthy", _echo, required=())
        truthy["is_concurrency_safe"] = lambda _args: 1
        registry.register(boom)
        registry.register(truthy)
        assert registry.is_concurrency_safe("boom", {}) is False
        assert registry.is_concurrency_safe("truthy", {}) is False

    def test_opt_in_and_exclusive_builtin_tools(self):
        assert callable(READ_FILE_TOOL.get("is_concurrency_safe"))
        assert callable(SEARCH_FILES_TOOL.get("is_concurrency_safe"))
        assert callable(WEB_SEARCH_TOOL.get("is_concurrency_safe"))
        session_tool = create_session_search_tool("tester", ())
        assert callable(session_tool.get("is_concurrency_safe"))
        # 写类 / 命令类 / 其余一律无 classifier ⇒ 独占
        assert "is_concurrency_safe" not in TERMINAL_TOOL
        assert "is_concurrency_safe" not in WRITE_FILE_TOOL

    @pytest.mark.parametrize(
        ("tool_name", "args"),
        [
            ("read_file", {"path": "a.txt"}),
            ("read_file", {}),
            ("read_file", {"path": "a.txt", "offset": 1, "limit": 5}),
            ("search_files", {"pattern": "foo"}),
            ("search_files", {"pattern": "foo", "target": "files", "output_mode": "files_only"}),
            ("web_search", {"url": "https://example.com"}),
            ("session_search", {}),
            ("session_search", {"query": "x", "role": "assistant", "limit": 5}),
        ],
    )
    def test_valid_args_are_concurrency_safe(self, tool_name, args):
        registry = _builtin_opt_in_registry()
        assert registry.is_concurrency_safe(tool_name, args) is True

    @pytest.mark.parametrize(
        ("tool_name", "args"),
        [
            ("read_file", {"path": 5}),
            ("read_file", {"bogus": 1}),
            ("read_file", {"offset": 0}),
            ("read_file", {"limit": True}),
            ("search_files", {"pattern": ""}),
            ("search_files", {"pattern": "x", "target": "bogus"}),
            ("search_files", {"pattern": "x", "output_mode": "bogus"}),
            ("search_files", {"pattern": "x", "limit": 0}),
            ("web_search", {"url": ""}),
            ("web_search", {"url": "https://example.com", "timeout": 0}),
            ("session_search", {"role": "bogus"}),
            ("session_search", {"limit": 0}),
            ("session_search", {"unknown_key": 1}),
        ],
    )
    def test_invalid_args_are_exclusive(self, tool_name, args):
        registry = _builtin_opt_in_registry()
        assert registry.is_concurrency_safe(tool_name, args) is False


def _builtin_opt_in_registry() -> ToolRegistry:
    registry = ToolRegistry()
    registry.register(dict(READ_FILE_TOOL))
    registry.register(dict(SEARCH_FILES_TOOL))
    registry.register(dict(WEB_SEARCH_TOOL))
    registry.register(dict(create_session_search_tool("tester", ())))
    return registry


# ── 4. loop 行为：重叠 / 屏障 / 顺序提交 / 池上限 / 中断 / 审计顺序 ──────


class TestLoopScheduling:
    @pytest.mark.asyncio
    async def test_three_safe_calls_all_overlap(self):
        g = _GatedTools()
        registry = ToolRegistry()
        for label in ("A", "B", "C"):
            registry.register(g.tool(label))
        responses = [
            _tool_response([_tc("t0", "A"), _tc("t1", "B"), _tc("t2", "C")]),
            _text_response("done"),
        ]
        async with _running(responses, registry, max_parallel=4) as (task, llm):
            await _wait_until(lambda: len(g.started) == 3, what="3 calls to start")
            assert set(g.started) == {"A", "B", "C"}
            assert g.finished == [], "门控未释放前不应有调用完成（真正重叠）"
            g.release_all()
            result = await asyncio.wait_for(task, timeout=5)
        assert result == "done"
        blocks = _tool_result_blocks(llm.snapshots[1])
        assert [(b["tool_use_id"], b["content"]) for b in blocks] == [
            ("t0", "res:A"),
            ("t1", "res:B"),
            ("t2", "res:C"),
        ]

    @pytest.mark.asyncio
    async def test_parallel_barrier_then_single_then_parallel(self):
        g = _GatedTools()
        registry = ToolRegistry()
        for label in ("A", "B", "W", "C"):
            registry.register(g.tool(label, safe=(label != "W"), hold=(label != "W")))
        responses = [
            _tool_response(
                [_tc("t0", "A"), _tc("t1", "B"), _tc("t2", "W"), _tc("t3", "C")]
            ),
            _text_response("done"),
        ]
        async with _running(responses, registry, max_parallel=4) as (task, llm):
            await _wait_until(lambda: {"A", "B"} <= set(g.started), what="A and B to start")
            await asyncio.sleep(0.05)
            assert "W" not in g.started, "独占屏障必须等并行组结束"
            assert "C" not in g.started
            g.release("A")
            g.release("B")
            await _wait_until(lambda: "C" in g.started, what="C to start after barrier")
            log = g.log
            assert log.index("start:W") > max(log.index("end:A"), log.index("end:B"))
            assert log.index("start:C") > log.index("end:W")
            g.release("C")
            await asyncio.wait_for(task, timeout=5)
        blocks = _tool_result_blocks(llm.snapshots[1])
        assert [(b["tool_use_id"], b["content"]) for b in blocks] == [
            ("t0", "res:A"),
            ("t1", "res:B"),
            ("t2", "res:W"),
            ("t3", "res:C"),
        ]

    @pytest.mark.asyncio
    async def test_results_in_model_order_even_when_completion_reversed(self):
        g = _GatedTools()
        registry = ToolRegistry()
        registry.register(g.tool("A", hold=True))    # 慢：等门控
        registry.register(g.tool("B", hold=False))   # 快：立即完成
        responses = [
            _tool_response([_tc("t0", "A"), _tc("t1", "B")]),
            _text_response("done"),
        ]
        async with _running(responses, registry, max_parallel=4) as (task, llm):
            await _wait_until(lambda: "B" in g.finished, what="B to finish first")
            assert "A" not in g.finished
            g.release("A")
            await asyncio.wait_for(task, timeout=5)
        assert g.started == ["A", "B"], "启动顺序按模型顺序"
        assert g.finished == ["B", "A"], "完成顺序与模型顺序相反"
        blocks = _tool_result_blocks(llm.snapshots[1])
        assert [(b["tool_use_id"], b["content"]) for b in blocks] == [
            ("t0", "res:A"),
            ("t1", "res:B"),
        ]

    @pytest.mark.asyncio
    async def test_pool_cap_two_starts_third_only_after_one_finishes(self):
        g = _GatedTools()
        registry = ToolRegistry()
        for label in ("A", "B", "C"):
            registry.register(g.tool(label))
        responses = [
            _tool_response([_tc("t0", "A"), _tc("t1", "B"), _tc("t2", "C")]),
            _text_response("done"),
        ]
        async with _running(responses, registry, max_parallel=2) as (task, llm):
            await _wait_until(lambda: len(g.started) == 2, what="two calls to start")
            await asyncio.sleep(0.05)
            assert g.started == ["A", "B"], "池满时第 3 个不得启动"
            g.release("A")
            await _wait_until(lambda: "C" in g.started, what="C to start after slot frees")
            assert g.started == ["A", "B", "C"]
            g.release("B")
            g.release("C")
            await asyncio.wait_for(task, timeout=5)
        blocks = _tool_result_blocks(llm.snapshots[1])
        assert [(b["tool_use_id"], b["content"]) for b in blocks] == [
            ("t0", "res:A"),
            ("t1", "res:B"),
            ("t2", "res:C"),
        ]

    @pytest.mark.asyncio
    async def test_cap_one_is_fully_serial(self):
        g = _GatedTools()
        registry = ToolRegistry()
        for label in ("A", "B", "C"):
            registry.register(g.tool(label))
        responses = [
            _tool_response([_tc("t0", "A"), _tc("t1", "B"), _tc("t2", "C")]),
            _text_response("done"),
        ]
        async with _running(responses, registry, max_parallel=1) as (task, llm):
            await _wait_until(lambda: g.started == ["A"], what="A to start")
            await asyncio.sleep(0.05)
            assert g.started == ["A"]
            g.release("A")
            await _wait_until(lambda: g.started == ["A", "B"], what="B to start")
            await asyncio.sleep(0.05)
            assert g.started == ["A", "B"]
            g.release("B")
            await _wait_until(lambda: g.started == ["A", "B", "C"], what="C to start")
            g.release("C")
            await asyncio.wait_for(task, timeout=5)
        assert g.log == [
            "start:A", "end:A",
            "start:B", "end:B",
            "start:C", "end:C",
        ]
        blocks = _tool_result_blocks(llm.snapshots[1])
        assert [b["tool_use_id"] for b in blocks] == ["t0", "t1", "t2"]

    @pytest.mark.asyncio
    async def test_interrupt_mid_group_stops_new_launches_and_keeps_started(self):
        g = _GatedTools()
        registry = ToolRegistry()
        for label in ("A", "B", "C"):
            registry.register(g.tool(label))
        responses = [
            _tool_response(
                [_tc("t0", "A"), _tc("t1", "B"), _tc("t2", "C")],
                content="partial",
            ),
            _text_response("must not be called"),
        ]
        # 调用序：1=turn1 LLM 前，2=A 启动前，3=B 启动前 ← 命中
        provider = _InterruptProvider([None, None, "stop_command"])
        async with _running(
            responses, registry, max_parallel=2, interrupt_provider=provider
        ) as (task, llm):
            await _wait_until(lambda: g.started == ["A"], what="A to start")
            await asyncio.sleep(0.05)
            assert g.started == ["A"], "命中中断后不得再启动新调用"
            g.release("A")
            result = await asyncio.wait_for(task, timeout=5)
        assert result == "partial"
        assert g.finished == ["A"]
        assert "B" not in g.started and "C" not in g.started
        assert "res:B" not in result and "res:C" not in result, "未启动调用不得伪造结果"
        assert len(llm.snapshots) == 1, "中断后不再调用 LLM"

    @pytest.mark.asyncio
    async def test_audit_trail_stays_in_model_order(self):
        g = _GatedTools()
        registry = ToolRegistry()
        registry.register(g.tool("A", hold=True))
        registry.register(g.tool("B", hold=False))
        audit = _RecordingAudit()
        registry.set_audit_logger(audit)
        responses = [
            _tool_response([_tc("t0", "A"), _tc("t1", "B")]),
            _text_response("done"),
        ]
        async with _running(responses, registry, max_parallel=4) as (task, llm):
            await _wait_until(lambda: "B" in g.finished, what="B to finish first")
            assert "A" not in g.finished
            g.release("A")
            await asyncio.wait_for(task, timeout=5)
        assert g.finished == ["B", "A"], "B 先完成"
        assert audit.tools == ["A", "B"], "审计落痕仍按模型顺序（围栏在 post 段）"


# ── 5. 配置 ────────────────────────────────────────────────────────────


class TestConfig:
    def test_default_and_bounds_constants(self):
        assert DEFAULT_MAX_PARALLEL_TOOL_CALLS == 4
        spec = CONFIG_SCHEMA["runtime.max_parallel_tool_calls"]
        assert spec.min == 1 and spec.max == 32
        assert spec.writable_by == "agent"

    def test_resolve_precedence_and_fallback(self):
        assert (
            resolve_max_parallel_tool_calls({})
            == DEFAULT_MAX_PARALLEL_TOOL_CALLS
            == 4
        )
        assert resolve_max_parallel_tool_calls({"runtime": {"max_parallel_tool_calls": 1}}) == 1
        assert resolve_max_parallel_tool_calls({"max_parallel_tool_calls": 2}) == 2
        # 非法 / 非正 / 非整数 ⇒ 回落默认
        for bad in ("x", 0, -3, True, None, 2.5):
            assert resolve_max_parallel_tool_calls(
                {"runtime": {"max_parallel_tool_calls": bad}}
            ) == DEFAULT_MAX_PARALLEL_TOOL_CALLS, bad
        assert resolve_max_parallel_tool_calls(
            {"runtime": {"max_parallel_tool_calls": 999}}
        ) == 32

    @staticmethod
    def _errors(value) -> list:
        cfg = {
            "profile": {"id": "tester", "name": "Tester"},
            "model": {"default": "m1", "api_key_env": "TEST_KEY"},
            "deployment": {"gateway_mode": "shared"},
            "security": {"approval_mode": "smart"},
            "runtime": {"max_parallel_tool_calls": value},
        }
        return [
            e for e in validate_config(cfg)
            if e.path == "runtime.max_parallel_tool_calls" and e.severity == "error"
        ]

    def test_validator_accepts_bounds_rejects_out_of_range(self):
        assert self._errors(1) == []
        assert self._errors(32) == []
        assert self._errors(0)
        assert self._errors(33)
        assert self._errors(True)
        assert self._errors("4")
