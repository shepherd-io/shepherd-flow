"""同回合 ``send_message(origin)`` ＋ final 文本重复投递修复（GitHub #358）.

**问题**：人类飞书回合里，模型既调 ``send_message(target='origin', …)`` 成功发到
当前 chat，又产出 final assistant text ⇒ **同一 chat 连发两条近似回复**
（两条是两次生成，不是重试；用户看到「说了两遍」）。

**修法**：

  ① **回合级出站记录**（``tools/send_message``）：human 回合内 ``send_message`` 发送
     成功后，把**真实出站 chat** 记进本回合的记录（contextvar 里的可变 set）；
     回合边界建新对象 / 清空（``begin_human_round`` / ``note_round_inbound`` /
     ``end_round``），异常与取消路径同样到达。
  ② **final 文本投递前查记录**（``gateway/core.py::_process_for_profile`` ⑥ Deliver）：
     本回合该 chat 已发过 ⇒ **抑制 final 文本投递**（正文仍留在 ``result['response']``
     供落库 / 台账，结果里标 ``final_text_suppressed``）；没发 / 不同 chat /
     工具发送失败 ⇒ 照旧投递。
  ③ **不改牧笛语义**：牧笛回合不记录、不查这份记录，``suppress_reply`` /
     ``declare_closure`` 的收尾抑制原样不动。

**真件口径**（判据不落在「模块内部变量」上，而落在**适配器实际收到的消息列表**上）：
真 ``GatewayCore.process``（含回合边界）＋ 真 ``tools/send_message._handler`` ＋
真 ``DeliveryEngine`` ＋ 记下每次出站的假适配器。
"""

from __future__ import annotations

import importlib
import os
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from shepherd import flute_closure  # noqa: E402
from shepherd.core import kernel  # noqa: E402
from shepherd.gateway import outbound_identity as OI  # noqa: E402
from shepherd.gateway.adapter_base import (  # noqa: E402
    InboundMessage,
    PlatformAdapter,
    PlatformUser,
    SendResult,
)
from shepherd.gateway.core import GatewayCore  # noqa: E402
from shepherd.gateway.delivery import KIND_RESPONSE, DeliveryEngine  # noqa: E402
from shepherd.gateway.markdown_compat import MarkdownCompat  # noqa: E402

CHAT = "chat-placeholder-main"
OTHER_CHAT = "chat-placeholder-other"
PROFILE = "agent-a"
FINAL = "模型最终回复正文：三行结论在这里。"
TOOL_TEXT = "工具主动发出的那条答复。"


def _sm():
    """真工具模块（``tools/__init__`` 里同名导出是**工具 dict**，别直接 import）。"""
    return importlib.import_module("shepherd.tools.send_message")


class _SpyFeishuAdapter(PlatformAdapter):
    """最小适配器：真被投递时记下每次出站；可指定「第几次发送失败」。"""

    def __init__(self, *, fail_first: bool = False):
        self.sends: list[tuple[str, str, str]] = []
        self._fail_first = fail_first

    async def verify_request(self, raw: dict) -> bool:
        return True

    async def extract_message(self, raw: dict) -> InboundMessage:
        return _inbound()

    async def extract_user(self, raw: dict) -> PlatformUser:
        return PlatformUser(user_id="ou_human", display_name="human", platform="feishu", raw={})

    async def send_message(self, target: str, content: str, msg_type: str = "text") -> SendResult:
        self.sends.append((target, content, msg_type))
        if self._fail_first and len(self.sends) == 1:
            return SendResult(success=False, error="stub send failure")
        return SendResult(success=True, message_id=f"om_{len(self.sends)}")

    async def send_reaction(self, message_id: str, emoji: str) -> SendResult:
        return SendResult(success=True)

    def platform_name(self) -> str:
        return "feishu"


def _inbound(chat_id: str = CHAT, content: str = "帮我看看") -> InboundMessage:
    """飞书真人入站（``platform='feishu'`` + 真 chat id 形状）。"""
    return InboundMessage(
        platform="feishu",
        message_id="m-1",
        user_id="ou_human",
        chat_id=chat_id,
        chat_type="p2p",
        content=content,
        raw_payload={"event": {"type": "message"}},
    )


def _core(adapter: _SpyFeishuAdapter) -> GatewayCore:
    router = MagicMock()

    async def _route(_msg):
        return [PROFILE]

    router.route = _route
    sm = MagicMock()
    sm.get_or_create.return_value = "sess-round"
    sm.load_messages.return_value = []
    sm.maybe_end.return_value = False
    sm.get_session_profile_id.return_value = PROFILE
    sm.resolve_project.return_value = ""
    core = GatewayCore(
        adapter=adapter,
        router=router,
        delivery=DeliveryEngine(),
        session_manager=sm,
        context_assembler=MagicMock(),
        markdown_compat=MarkdownCompat(),
        status_reporter=MagicMock(),
    )

    async def _load_config(profile_id):
        return {"runtime": {}, "deployment": {}}

    core._load_config = _load_config

    async def _assemble(*a, **kw):
        return SimpleNamespace()

    core.context_assembler.assemble = _assemble
    # 工具出站走**同一条**投递层（与 ``run_feishu`` 的 ``_tool_feishu_delivery`` 同形）
    _sm().set_delivery_sink(
        lambda chat_id, text: core.delivery.deliver(
            adapter, chat_id, text, kind=KIND_RESPONSE
        )
    )
    return core


def _agent_that_calls_tool(
    core: GatewayCore, *, target: str = "origin", message: str = TOOL_TEXT, then_raise: bool = False
) -> object:
    """替身 agent 一轮：**真**调 ``send_message`` 工具（真 handler），再交回 final 文本。"""

    async def _agent(*a, **kw):
        out = await _sm()._handler(target=target, message=message)
        assert "Error" not in out, f"工具调用失败（测试前提不成立）：{out}"
        if then_raise:
            raise RuntimeError("agent exploded")
        return FINAL

    return _agent


@pytest.fixture(autouse=True)
def _clean_round_state():
    """逐条清回合状态 + 摘掉出站接线（不串味、不真发飞书）。"""
    flute_closure.reset_state()
    _sm().end_round()
    _sm().set_delivery_sink(None)
    OI.clear()
    yield
    flute_closure.reset_state()
    _sm().end_round()
    _sm().set_delivery_sink(None)
    OI.clear()


def _final_sent(adapter: _SpyFeishuAdapter) -> bool:
    return any(FINAL in content for _t, content, _m in adapter.sends)


# ── ② final 文本抑制 ──────────────────────────────────────────────────


async def test_send_message_to_origin_suppresses_duplicate_final_text():
    """本回合 ``send_message(origin)`` 成功 ⇒ final 文本**不再投递**（只一条出站）。"""
    adapter = _SpyFeishuAdapter()
    core = _core(adapter)
    core._run_agent = _agent_that_calls_tool(core)

    results = await core.process({})

    assert len(results) == 1
    result = results[0]
    assert result["final_text_suppressed"] is True
    # ① 人真看到的只有工具那一条：同 chat 不再多一条 final 文本
    assert len(adapter.sends) == 1, f"同一 chat 投了不止一条：{adapter.sends}"
    assert adapter.sends[0][0] == CHAT
    assert TOOL_TEXT in adapter.sends[0][1]
    assert not _final_sent(adapter), f"final 文本仍被投递：{adapter.sends}"
    # ② 抑制的是**投递**，不是正文：result['response'] 仍带 final（落库 / 台账不丢）
    assert FINAL in result["response"]
    assert result["warnings"] == []


async def test_no_send_message_still_delivers_final_text():
    """对照：本轮没调 ``send_message`` ⇒ final 文本照常投递（零回归）。"""

    async def _agent(*a, **kw):
        return FINAL

    adapter = _SpyFeishuAdapter()
    core = _core(adapter)
    core._run_agent = _agent

    results = await core.process({})

    assert "final_text_suppressed" not in results[0]
    assert len(adapter.sends) == 1, f"应只投 final 一条：{adapter.sends}"
    assert adapter.sends[0][0] == CHAT
    assert _final_sent(adapter)


async def test_failed_send_message_does_not_suppress_final_text():
    """工具那次发送失败（success=False）⇒ **不记**出站 ⇒ final 照常投递（不吞答案）。"""
    adapter = _SpyFeishuAdapter(fail_first=True)
    core = _core(adapter)

    async def _agent(*a, **kw):
        out = await _sm()._handler(target="origin", message=TOOL_TEXT)
        assert "Error" in out or "失败" in out or "error" in out.lower(), out
        return FINAL

    core._run_agent = _agent
    results = await core.process({})

    assert "final_text_suppressed" not in results[0]
    assert _final_sent(adapter), f"发送失败的回合里 final 文本必须照常投：{adapter.sends}"
    assert len([s for s in adapter.sends if s[0] == CHAT]) >= 2  # 失败那条 + final


async def test_send_message_to_other_chat_does_not_suppress_final_text():
    """本回合发的是**另一个 chat** ⇒ 当前 chat 的 final 文本照常投递。"""
    adapter = _SpyFeishuAdapter()
    core = _core(adapter)
    core._run_agent = _agent_that_calls_tool(
        core, target=f"feishu:{OTHER_CHAT}", message=TOOL_TEXT
    )

    results = await core.process({})

    assert "final_text_suppressed" not in results[0]
    targets = [t for t, _c, _m in adapter.sends]
    assert OTHER_CHAT in targets and CHAT in targets, f"两条目标不对：{adapter.sends}"
    assert _final_sent(adapter)


async def test_suppression_is_per_round_not_sticky():
    """抑制只在本回合生效：下一回合（没调工具）final 文本照常投递。"""
    adapter = _SpyFeishuAdapter()
    core = _core(adapter)
    core._run_agent = _agent_that_calls_tool(core)

    first = await core.process({})
    assert first[0]["final_text_suppressed"] is True
    assert _sm().round_feishu_outbound_sent(CHAT) is False, "回合结束后记录必须清空"

    async def _agent2(*a, **kw):
        return FINAL

    core._run_agent = _agent2
    second = await core.process({})

    assert "final_text_suppressed" not in second[0]
    assert _final_sent(adapter), f"第二回合 final 文本没投出去：{adapter.sends}"


async def test_agent_exception_still_delivers_error_and_clears_round_state():
    """① 异常出口照常投递（不是「重复回答」，是诊断信息）② 回合记录照样清干净。"""
    adapter = _SpyFeishuAdapter()
    core = _core(adapter)
    core._run_agent = _agent_that_calls_tool(core, then_raise=True)

    results = await core.process({})

    result = results[0]
    assert "Agent error" in result["response"], f"异常没落进回复：{result['response']!r}"
    assert "final_text_suppressed" not in result
    assert _final_sent(adapter) or any("Agent error" in c for _t, c, _m in adapter.sends)
    # 回合结束后记录必须清空（不把脏状态带进下一回合）
    assert _sm().round_origin() == ""
    assert _sm().round_feishu_outbound_sent(CHAT) is False


# ── ①③ 记录判据本体：只在 human 回合记 / 牧笛回合不动 ────────────────


def test_record_only_in_human_round():
    """工具层记录判据：没有回合边界 / 牧笛回合 ⇒ 不记；human 回合 ⇒ 记。"""
    tool = _sm()
    tool.end_round()
    assert tool.note_round_feishu_outbound(CHAT) is False  # 无回合边界
    assert tool.round_feishu_outbound_sent(CHAT) is False

    flute_closure.begin_round()  # 牧笛回合（origin=flute）
    assert tool.note_round_feishu_outbound(CHAT) is False
    assert tool.round_feishu_outbound_sent(CHAT) is False
    flute_closure.finalize_round()
    flute_closure.reset_state()

    flute_closure.begin_human_round()
    assert tool.note_round_feishu_outbound(CHAT) is True
    assert tool.round_feishu_outbound_sent(CHAT) is True
    assert tool.round_feishu_outbound_sent(OTHER_CHAT) is False
    flute_closure.end_human_round()
    assert tool.round_feishu_outbound_sent(CHAT) is False


def test_begin_human_round_starts_a_fresh_record_object():
    """新回合一律换新对象：上一回合的记录绝不会被本轮当成自己的。"""
    tool = _sm()
    flute_closure.begin_human_round()
    tool.note_round_feishu_outbound(CHAT)
    flute_closure.begin_human_round()  # 下一回合（未走 end_round 也要干净）
    assert tool.round_feishu_outbound_sent(CHAT) is False
    flute_closure.end_human_round()


# ── ④ 执行内核的回合边界同样清理（异常 / 取消路径）────────────────────


def _kernel_spec() -> kernel.ExecutionSpec:
    return kernel.ExecutionSpec(
        prompt="跑一轮",
        trigger=kernel.TriggerKind.SLOT,
        identity=kernel.IdentityKind.AGENT,
        profile=PROFILE,
        session_id="sess-kernel",
        config={"model": "m-1"},
        label="unit:round-boundary",
    )


async def _assemble_stub(_spec):
    return SimpleNamespace()


@pytest.mark.parametrize("exc", [RuntimeError("boom"), __import__("asyncio").CancelledError()])
async def test_kernel_clears_round_state_on_failure_and_cancel(monkeypatch, exc):
    """内核回合边界：失败 / 取消后，本回合的入站归属与出站记录都清干净。"""
    monkeypatch.setattr(kernel, "assemble", _assemble_stub)
    tool = _sm()

    async def _runner(spec, assembled):
        assert tool.note_round_feishu_outbound(CHAT) is True
        raise exc

    with pytest.raises(type(exc)):
        await kernel.run_execution(_kernel_spec(), runner=_runner)

    assert tool.round_origin() == ""
    assert tool.round_feishu_outbound_sent(CHAT) is False


async def test_kernel_clears_round_state_after_success(monkeypatch):
    """内核正常结束同样清理（成对，状态不留在上下文里）。"""
    monkeypatch.setattr(kernel, "assemble", _assemble_stub)
    tool = _sm()

    async def _runner(spec, assembled):
        assert tool.note_round_feishu_outbound(CHAT) is True
        return "ok"

    result = await kernel.run_execution(_kernel_spec(), runner=_runner)

    assert result.text == "ok"
    assert tool.round_origin() == ""
    assert tool.round_feishu_outbound_sent(CHAT) is False
