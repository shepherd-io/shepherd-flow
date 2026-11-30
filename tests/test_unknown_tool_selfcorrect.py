"""未知工具名不得让框架失败 —— 调用点断言 · unknown tool name must not fail the framework.

🎯 依据（事故）：2026-09-13 用户与牧羊人对话时收到 ``(Agent error: 'sandbox')``。

**契约变更（行为变更，卡 D8）**：

    旧：``ToolRegistry.execute("sandbox", …)`` → 抛 ``KeyError``
        → 冒到 ``gateway/core.py`` 的 ``except`` → 用户看到 ``(Agent error: 'sandbox')``
    新：``ToolRegistry.execute("sandbox", …)`` → **返回**错误串
        （名字 + 可用工具清单 + 行为指引）→ 模型在同一轮自我纠正

**判据（与既有判据一致）**：「能报错的降级续跑；不能报错的硬失败。」
未知工具**能报错** ⇒ 降级续跑。

## 为什么断言写在**调用点**而不是函数上

被测的不是「``execute`` 有个新行为」（那是单元级），而是
**3 处模型入口是否真的走通了这条路径**：

- ``core/loop.py`` × 2（空 input 分支 / 常规分支）—— 由调用行号断言区分
- ``gateway/review_agent.py`` × 1

调用行号**从源码现场解析**（不硬编码 477/484/336），所以重构移动行号时
断言不会变成假阳性/假阴性 —— 只有「那条路径不再经过 ``registry.execute``」
才会红。
"""

from __future__ import annotations

import copy
import inspect
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

import shepherd.core.loop as loop_mod
from shepherd.core.loop import agent_loop
from shepherd.tools.registry import ToolRegistry

_LOOP_PY = Path(loop_mod.__file__)
_REVIEW_PY = Path(__file__).resolve().parents[1] / "src" / "shepherd" / "gateway" / "review_agent.py"

NOT_A_TOOL = "sandbox"        # 事故里的名字 —— 模型幻觉出的工具名
AVAILABLE_TOOL = "echo"


# ── helpers ────────────────────────────────────────────────────────────


def _registry_with_echo() -> ToolRegistry:
    registry = ToolRegistry()

    async def _echo(text: str = "") -> str:
        return f"echo: {text}"

    registry.register({
        "name": AVAILABLE_TOOL,
        "description": "Echo back the input",
        "input_schema": {
            "type": "object",
            "properties": {"text": {"type": "string"}},
            "required": ["text"],
        },
        "handler": _echo,
    })
    return registry


def _registry_execute_lines(path: Path) -> set[int]:
    """源码里所有 ``registry.execute(`` 所在行号 —— 从现场解析，不硬编码。"""
    return {
        lineno
        for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
        if "registry.execute(" in line
    }


def _hook_entry_lines(path: Path) -> set[int]:
    """源码里所有 ``await _execute_tool_with_hooks(`` 调用行 —— 两个输入分支各一条。"""
    return {
        lineno
        for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
        if "await _execute_tool_with_hooks(" in line
    }


class _CallSiteRecorder:
    """包住 ``registry.execute``，记录**是哪一行**在调用它。

    这是「调用点断言」的关键：行为对了但绕开了被测入口（例如在 loop.py 里
    提前 ``return``）时，行号集合会变空/变少 → 测试红。
    """

    def __init__(self, registry: ToolRegistry) -> None:
        self._real = registry.execute
        self.sites: list[tuple[str, int]] = []
        registry.execute = self  # 实例属性：调用时不传 self

    async def __call__(self, name: str, params: dict) -> str:
        frame = inspect.currentframe()
        assert frame is not None and frame.f_back is not None
        caller = frame.f_back
        self.sites.append((caller.f_code.co_filename, caller.f_lineno))
        return await self._real(name, params)

    def files(self) -> set[str]:
        return {name for name, _ in self.sites}


def _tool_call(name: str, params: dict, call_id: str = "t1") -> dict:
    return {
        "content": "",
        "tool_calls": [{"id": call_id, "name": name, "input": params}],
        "usage": {"input_tokens": 10, "output_tokens": 3},
    }


def _tool_calls(calls: list[tuple[str, dict]]) -> dict:
    """一次响应里带**多个**工具调用（同一轮内逐个执行）。"""
    return {
        "content": "",
        "tool_calls": [
            {"id": f"t{i}", "name": name, "input": params}
            for i, (name, params) in enumerate(calls)
        ],
        "usage": {"input_tokens": 10, "output_tokens": 3},
    }


def _text_response(text: str) -> dict:
    return {
        "content": text,
        "tool_calls": [],
        "usage": {"input_tokens": 10, "output_tokens": 3},
    }


class _CapturingLLM:
    """Fake LLM：逐次返回预设响应，并留存每次调用时看到的 messages。

    必须 **deepcopy**：loop 在原列表上 append，浅引用会让所有快照指向同一份
    最终状态，断言就退化成「只看最后一次」。
    """

    def __init__(self, responses: list[dict]) -> None:
        self._responses = responses
        self.snapshots: list[list[dict]] = []
        self.mock = AsyncMock()
        self.mock.chat.side_effect = self._chat

    async def _chat(self, messages, **kwargs):
        self.snapshots.append(copy.deepcopy(messages))
        return self._responses[len(self.snapshots) - 1]


async def _run_loop(
    responses: list[dict], registry: ToolRegistry
) -> tuple[str, _CapturingLLM]:
    llm = _CapturingLLM(responses)
    config = {"model": "test-model", "base_url": "http://localhost", "max_turns": 4}
    with patch("shepherd.core.loop.LLM") as llm_cls:
        llm_cls.from_merged_config.return_value = llm.mock
        result = await agent_loop("go", config, registry=registry)
    return result, llm


def _tool_result_texts(snapshot: list[dict]) -> list[str]:
    """把一次 LLM 调用看到的 tool_result 内容抽出来（模型实际读到的东西）。"""
    out: list[str] = []
    for msg in snapshot:
        content = msg.get("content")
        if not isinstance(content, list):
            continue
        for block in content:
            if isinstance(block, dict) and block.get("type") == "tool_result":
                out.append(str(block.get("content", "")))
    return out


# ── 1. 调用点断言 · core/loop.py 两处 ──────────────────────────────────


class TestLoopCallSites:
    """``core/loop.py`` 两处模型入口都必须走通「返回而非抛异常」。"""

    @pytest.mark.asyncio
    async def test_unknown_tool_with_params_reaches_execute_and_selfcorrects(self):
        """常规分支（有参数）：模型收到「不存在 + 可用清单」，同轮继续。"""
        registry = _registry_with_echo()
        recorder = _CallSiteRecorder(registry)

        result, llm = await _run_loop(
            [
                _tool_call(NOT_A_TOOL, {"cmd": "ls"}),
                _text_response("好的，我换用 echo 完成。"),
            ],
            registry,
        )

        # ① 调用点：确实经过 core/loop.py 里的 registry.execute( 行
        loop_sites = {ln for name, ln in recorder.sites if name == str(_LOOP_PY)}
        assert loop_sites, f"loop.py 未调用 execute，实际站点: {recorder.sites}"
        assert loop_sites <= _registry_execute_lines(_LOOP_PY)

        # ② 模型拿到的东西：名字 + 可用清单 + 行为指引
        carried = _tool_result_texts(llm.snapshots[1])
        assert carried, "第二次 LLM 调用没看到 tool_result"
        joined = "\n".join(carried)
        assert NOT_A_TOOL in joined
        assert "not registered" in joined
        assert AVAILABLE_TOOL in joined            # 可用工具清单
        assert "Do not guess tool names" in joined  # 行为指引

        # ③ 同轮继续：拿到的是正常回复，不是异常
        assert result == "好的，我换用 echo 完成。"
        assert "(Agent error" not in result

    @pytest.mark.asyncio
    async def test_unknown_tool_with_empty_input_reaches_other_execute_site(self):
        """空 input 分支：全可选参数工具允许 ``{}``，未知工具同样不得炸。

        这条用例存在的意义：unknown tool + ``input={}`` 会走 loop.py 里
        **另一条** ``registry.execute`` 调用 —— 两处都必须覆盖。
        """
        registry = _registry_with_echo()
        recorder = _CallSiteRecorder(registry)

        result, llm = await _run_loop(
            [
                _tool_call(NOT_A_TOOL, {}),
                _text_response("改用 echo。"),
            ],
            registry,
        )

        loop_sites = {ln for name, ln in recorder.sites if name == str(_LOOP_PY)}
        assert loop_sites, f"loop.py 未调用 execute，实际站点: {recorder.sites}"
        assert loop_sites <= _registry_execute_lines(_LOOP_PY)

        joined = "\n".join(_tool_result_texts(llm.snapshots[1]))
        assert NOT_A_TOOL in joined
        assert "not registered" in joined
        assert AVAILABLE_TOOL in joined

        assert result == "改用 echo。"
        assert "(Agent error" not in result

    @pytest.mark.asyncio
    async def test_two_input_shapes_hit_two_distinct_hook_entries(self):
        """两个分支都经**同一个** hook-aware 入口 —— 且分支本身仍是两条不同调用行。

        接入之后的形状（docs/design/agent-hooks.md）：工具执行的**唯一汇合点**
        是 ``_execute_tool_with_hooks``（内部一处 ``registry.execute``）；两个输入
        形态在源码里各自一行调用它 —— 只接一条分支会漏掉另一条。

        只断言「经过 loop.py」看不出这种漏接，所以这里同时钉住源码形状与运行时站点。
        """
        hook_lines = _hook_entry_lines(_LOOP_PY)
        assert len(hook_lines) == 2, (
            f"loop.py 期望 2 条 _execute_tool_with_hooks 调用（两个输入分支），实际 {hook_lines}"
        )
        execute_lines = _registry_execute_lines(_LOOP_PY)
        assert len(execute_lines) == 1, (
            f"工具执行必须是单一汇合点（_execute_tool_with_hooks 内部），实际 {execute_lines}"
        )

        for params in ({"cmd": "ls"}, {}):
            registry = _registry_with_echo()
            recorder = _CallSiteRecorder(registry)
            await _run_loop(
                [_tool_call(NOT_A_TOOL, params), _text_response("done")], registry
            )
            sites = {ln for name, ln in recorder.sites if name == str(_LOOP_PY)}
            assert sites == execute_lines, (
                f"运行时应命中唯一汇合点 {execute_lines}，实际 {sites}"
            )


# ── 2. 调用点断言 · gateway/review_agent.py ─────────────────────────────


class TestReviewAgentCallSite:
    """Fork 审查 Agent 的模型入口（``review_agent.py``）同样受益。"""

    @pytest.mark.asyncio
    async def test_review_agent_unknown_tool_gets_available_list(self, tmp_path):
        from shepherd.gateway.review_agent import ReviewAgent

        registry = _registry_with_echo()
        recorder = _CallSiteRecorder(registry)

        responses: list[dict] = [
            _tool_call(NOT_A_TOOL, {"foo": "bar"}),
            _text_response("REVIEW_DONE: 0 memories, 0 skills"),
        ]
        seen_messages: list[list[dict]] = []

        async def fake_llm(messages, system=None, tools=None):
            seen_messages.append(copy.deepcopy(messages))
            return responses[len(seen_messages) - 1]

        agent = ReviewAgent(
            llm_callable=fake_llm,
            backend_getter=lambda: None,
            skills_dir_getter=lambda: str(tmp_path),
            db_path=str(tmp_path / "runtime.db"),
            fallback_llm=fake_llm,  # 保证 _system_prompt 一定被赋值
        )

        result = await agent._agent_loop("请审查这段对话", registry, max_turns=3)

        # ① 调用点：ReviewAgent 不再直调 registry.execute，必须走
        #    core.loop._execute_tool_with_hooks（唯一 Hook 入口）
        review_sites = {ln for name, ln in recorder.sites if name == str(_REVIEW_PY)}
        assert not review_sites, f"ReviewAgent 绕过了 Hook 入口: {recorder.sites}"
        assert any(
            name.endswith("core/loop.py") for name, _ln in recorder.sites
        ), f"ReviewAgent 未经过唯一 Hook 入口: {recorder.sites}"

        # ② 模型读到的是「名字 + 可用清单」（旧代码只有一句 "not registered"）
        tool_msgs = [
            m for m in seen_messages[1] if m.get("role") == "tool"
        ]
        assert tool_msgs, "第二次 LLM 调用没看到 tool 结果"
        carried = str(tool_msgs[0]["content"])
        assert NOT_A_TOOL in carried
        assert "not registered" in carried
        assert AVAILABLE_TOOL in carried
        assert "Do not guess tool names" in carried

        # ③ 审查循环继续跑完并正常返回
        assert result == "REVIEW_DONE: 0 memories, 0 skills"


# ── 3. 端到端：agent 能在同一轮继续，不再产生 (Agent error: …) ──────────


class TestEndToEndSelfCorrection:
    """事故复现：模型先幻觉一个工具名，然后正常回答。"""

    @pytest.mark.asyncio
    async def test_loop_survives_hallucinated_tool_name(self):
        registry = _registry_with_echo()
        recorder = _CallSiteRecorder(registry)

        result, llm = await _run_loop(
            [
                _tool_call(NOT_A_TOOL, {"cmd": "pwd"}),
                _text_response("我没有 sandbox 工具，已用现有工具完成。"),
            ],
            registry,
        )

        assert "(Agent error" not in result
        assert result == "我没有 sandbox 工具，已用现有工具完成。"
        # 循环确实又跑了第二轮（而不是异常退出）
        assert len(llm.snapshots) == 2
        assert recorder.sites, "没见过任何 execute 调用"

    def test_model_told_not_to_retry_the_invented_name(self):
        """行为指引必须含「不要重试这个名字」——否则模型会原地打转。"""
        result = _registry_with_echo().unknown_tool_message(NOT_A_TOOL)
        assert f"do not retry '{NOT_A_TOOL}'" in result
        assert "cannot complete" in result

    @pytest.mark.asyncio
    async def test_repeated_invented_name_in_one_turn_never_raises(self):
        """同一轮里连调两次幻觉名字也只会拿到提示串，不会把循环打挂。"""
        registry = _registry_with_echo()
        result, llm = await _run_loop(
            [
                _tool_calls([(NOT_A_TOOL, {}), (NOT_A_TOOL, {"x": 1})]),
                _text_response("放弃该工具，正常回答。"),
            ],
            registry,
        )
        assert result == "放弃该工具，正常回答。"
        assert len(llm.snapshots) == 2
        # 一次响应里的两个 tool_call 各有一条 tool_result（都带指引）
        carried = _tool_result_texts(llm.snapshots[1])
        assert len(carried) == 2
        assert all("not registered" in text for text in carried)
        assert "(Agent error" not in result
