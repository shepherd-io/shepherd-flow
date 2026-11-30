"""ReviewAgent 的工具调用必须与主 loop 共用 Hook 入口。"""

from __future__ import annotations

from pathlib import Path

import pytest

from shepherd.core.hooks import HookDecision
from shepherd.gateway.review_agent import ReviewAgent
from shepherd.tools.registry import ToolRegistry


class _BlockingHookRunner:
    """只实现 ReviewAgent 需要的两个事件的 fake runner。"""

    def __init__(self) -> None:
        self.pre_calls: list[tuple[str, dict]] = []
        self.post_calls: list[str] = []

    async def pre_tool_call(self, *, tool_name, tool_input, turn=0, call_id=""):
        self.pre_calls.append((tool_name, dict(tool_input or {})))
        return HookDecision(
            action="block",
            message="review-hook blocked",
            hook_id="review-test",
        )

    async def post_tool_call(self, **kwargs):
        self.post_calls.append(kwargs.get("tool_name", ""))


def _registry(calls: list[str]) -> ToolRegistry:
    registry = ToolRegistry()

    async def _probe(text: str = "") -> str:
        calls.append(text)
        return "executed"

    registry.register(
        {
            "name": "probe",
            "description": "test probe",
            "input_schema": {
                "type": "object",
                "properties": {"text": {"type": "string"}},
            },
            "handler": _probe,
        }
    )
    return registry


@pytest.mark.asyncio
async def test_review_agent_pre_hook_blocks_tool_execution(tmp_path: Path) -> None:
    """ReviewAgent 的 tool_call 被 Hook block ⇒ handler 不执行，模型收到阻断文本。"""
    responses = [
        {
            "content": "",
            "tool_calls": [
                {"id": "call-1", "name": "probe", "input": {"text": "danger"}}
            ],
        },
        {"content": "REVIEW_DONE: 0 memories, 0 skills", "tool_calls": []},
    ]
    seen: list[list[dict]] = []

    async def fake_llm(messages, system=None, tools=None):
        seen.append([dict(m) for m in messages])
        return responses[len(seen) - 1]

    agent = ReviewAgent(
        llm_callable=fake_llm,
        backend_getter=lambda: None,
        skills_dir_getter=lambda: str(tmp_path),
        db_path=str(tmp_path / "runtime.db"),
        fallback_llm=fake_llm,
    )
    runner = _BlockingHookRunner()
    executed: list[str] = []

    result = await agent._agent_loop(
        "review", _registry(executed), max_turns=2, hook_runner=runner
    )

    assert result == "REVIEW_DONE: 0 memories, 0 skills"
    assert executed == [], "pre_tool_call block 后工具不得执行"
    assert runner.pre_calls == [("probe", {"text": "danger"})]
    assert runner.post_calls == [], "被 block 的工具不应产生 post_tool_call"


@pytest.mark.asyncio
async def test_review_agent_hook_factory_failure_skips_review(tmp_path: Path) -> None:
    """工厂构造失败（配置损坏）⇒ 不绕过 Hook，直接 skip review。"""
    async def fake_llm(messages, system=None, tools=None):
        raise AssertionError("hook 配置损坏时不应调用模型")

    def failing_factory(profile_id: str, session_id: str):
        raise RuntimeError("bad hook registry")

    agent = ReviewAgent(
        llm_callable=fake_llm,
        backend_getter=lambda: None,
        skills_dir_getter=lambda: str(tmp_path),
        db_path=str(tmp_path / "runtime.db"),
        fallback_llm=fake_llm,
        hook_runner_factory=failing_factory,
    )

    result = await agent.review(
        messages=[{"role": "user", "content": "hi"}],
        session_id="s1",
        profile_id="p1",
        user_id="u1",
    )

    assert result.has_changes is False
    assert "hooks unavailable" in result.raw_response
