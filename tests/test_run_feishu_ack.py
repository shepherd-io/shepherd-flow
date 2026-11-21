"""收到回执策略分发单测 · Unit tests for run_feishu processing-ack strategy.

背景 · Background:
  收到消息回执从「无条件文本 ⏳ 处理中...」
  升级为「reaction 探测 + 文本降级」：
    mode=reaction（默认）：先经 adapter.on_processing_start 探测加 Typing reaction，
      成功 → 不加文本；失败且 text_fallback=true → 降级发 commands.processing 文本
    mode=text：始终发文本（旧行为）；mode=none：静默

run_feishu.py 模块级有重依赖（LLM / MemoryGate / WS Client），import 会超时，
因此沿用 AST 提取函数本体的测试模式。
"""
import ast
import asyncio
from pathlib import Path
from typing import Any

import pytest

from shepherd import identity
from shepherd.gateway.adapter_base import InboundMessage, SendResult
from shepherd.gateway.delivery import (
    DeliveryEngine,
    KIND_FRAMEWORK_EVENT,
    KIND_RESPONSE,
    KIND_TOOL_PROGRESS,
)

RUN_FEISHU = Path(__file__).resolve().parents[1] / "src/shepherd/gateway/run_feishu.py"
SOURCE = RUN_FEISHU.read_text(encoding="utf-8")
TREE = ast.parse(SOURCE)


def _extract_function(name: str, extra_ns: dict | None = None):
    """从 run_feishu.py 源码提取指定函数定义，返回可调用的函数对象。"""
    fn = next(
        (n for n in TREE.body if isinstance(n, ast.FunctionDef) and n.name == name),
        None,
    )
    if fn is None:
        raise NameError(f"function {name} not found in {RUN_FEISHU}")
    mod = ast.Module(body=[fn], type_ignores=[])
    ns = {
        "print": print,
        "InboundMessage": InboundMessage,
        **(extra_ns or {}),
    }
    exec(compile(mod, f"<rf:{name}>", "exec"), ns)
    return ns[name]


def _fake_run_async(coro, *args, **kwargs):
    """同步执行协程 — 替身 _run_async（测试内不需要线程池）。"""
    return asyncio.run(coro)


def _delivery_ns(extra: dict | None = None) -> dict:
    """投递层统一入口命名空间（docs/design/ack-and-status.md §2.8）· namespace for ``_deliver_out``.

    出站收口后 ``_send_ack_text`` 不再直调 ``adapter.send_message``，而是经
    ``_deliver_out``（kind ⇒ 形态）。这里把**真实**的 ``_deliver_out`` exec 进
    命名空间 + 真 ``DeliveryEngine``，只在适配器边界用假适配器观测结果 ——
    所以断言仍然是「回执文本真的发出去了」。
    """
    ns: dict = {
        "print": print,
        "Any": Any,
        "_run_async": _fake_run_async,          # 同步执行（无线程池）
        "DeliveryEngine": DeliveryEngine,
        "_ADAPTER_UNSET": object(),
        "_DELIVERY_ENGINE": DeliveryEngine(),
        "KIND_FRAMEWORK_EVENT": KIND_FRAMEWORK_EVENT,
        "KIND_TOOL_PROGRESS": KIND_TOOL_PROGRESS,
        "KIND_RESPONSE": KIND_RESPONSE,
    }
    fn = next(
        n for n in TREE.body
        if isinstance(n, ast.FunctionDef) and n.name == "_deliver_out"
    )
    exec(compile(ast.Module(body=[fn], type_ignores=[]), "<rf:_deliver_out>", "exec"), ns)
    ns.update(extra or {})
    return ns


_DELIVERY_NS = _delivery_ns()

_send_ack_text = _extract_function("_send_ack_text", _DELIVERY_NS)
_ack_processing = _extract_function(
    "_ack_processing",
    {**_DELIVERY_NS, "_send_ack_text": _send_ack_text},
)
_ack_inbound_from_raw = _extract_function("_ack_inbound_from_raw")


def _t_fn(key):
    return f"[{key}]"


class _FakeAdapter:
    """探测用假适配器：记录 started / sent_texts，可模拟 reaction 成败。"""

    def __init__(self, reaction_ok: bool = True, raise_on_start: bool = False):
        self._pending_reactions = {}
        self.started: list[str] = []
        self.sent_texts: list[str] = []
        self._reaction_ok = reaction_ok
        self._raise_on_start = raise_on_start

    async def on_processing_start(self, inbound):
        self.started.append(inbound.message_id)
        if self._raise_on_start:
            raise RuntimeError("no permission")
        if self._reaction_ok and inbound.message_id:
            self._pending_reactions[inbound.message_id] = "rx_1"

    async def send_message(self, target, content, msg_type="text"):
        self.sent_texts.append(content)
        return SendResult(success=True, message_id="sent_1")


class TestAckProcessing:
    """mode=reaction 探测 → 文本降级链。"""

    def test_reaction_success_no_text(self):
        adapter = _FakeAdapter(reaction_ok=True)
        config = {"runtime": {"ack": {"mode": "reaction", "text_fallback": True}}}
        _ack_processing(adapter, "oc_chat", "om_1", _t_fn, config)
        assert adapter.started == ["om_1"]
        assert adapter._pending_reactions == {"om_1": "rx_1"}
        assert adapter.sent_texts == []  # reaction 成功 → 无文本

    def test_reaction_failure_falls_back_to_text(self):
        adapter = _FakeAdapter(reaction_ok=False)
        config = {"runtime": {"ack": {"mode": "reaction", "text_fallback": True}}}
        _ack_processing(adapter, "oc_chat", "om_1", _t_fn, config)
        assert adapter.started == ["om_1"]
        assert adapter.sent_texts == ["[commands.processing]"]

    def test_reaction_hook_raise_falls_back_to_text(self):
        adapter = _FakeAdapter(raise_on_start=True)
        config = {"runtime": {"ack": {"mode": "reaction", "text_fallback": True}}}
        _ack_processing(adapter, "oc_chat", "om_1", _t_fn, config)
        assert adapter.sent_texts == ["[commands.processing]"]

    def test_reaction_failure_no_fallback_silent(self):
        adapter = _FakeAdapter(reaction_ok=False)
        config = {"runtime": {"ack": {"mode": "reaction", "text_fallback": False}}}
        _ack_processing(adapter, "oc_chat", "om_1", _t_fn, config)
        assert adapter.sent_texts == []

    def test_mode_text_always_sends(self):
        adapter = _FakeAdapter(reaction_ok=True)
        config = {"runtime": {"ack": {"mode": "text", "text_fallback": True}}}
        _ack_processing(adapter, "oc_chat", "om_1", _t_fn, config)
        assert adapter.started == []          # text 模式不探测 reaction
        assert adapter.sent_texts == ["[commands.processing]"]

    def test_mode_none_silent(self):
        adapter = _FakeAdapter(reaction_ok=False)
        config = {"runtime": {"ack": {"mode": "none", "text_fallback": True}}}
        _ack_processing(adapter, "oc_chat", "om_1", _t_fn, config)
        assert adapter.started == []
        assert adapter.sent_texts == []

    def test_missing_message_id_falls_back(self):
        adapter = _FakeAdapter(reaction_ok=True)
        config = {"runtime": {"ack": {"mode": "reaction", "text_fallback": True}}}
        _ack_processing(adapter, "oc_chat", "", _t_fn, config)
        assert adapter.sent_texts == ["[commands.processing]"]

    def test_defaults_reaction_mode(self):
        """runtime.ack 缺失 → mode=reaction + text_fallback=true（DEFAULT_CONFIG 并轨）。"""
        adapter = _FakeAdapter(reaction_ok=False)
        _ack_processing(adapter, "oc_chat", "om_1", _t_fn, {})
        assert adapter.sent_texts == ["[commands.processing]"]


class TestAckInboundFromRaw:
    def test_minimal_inbound_constructed(self):
        inbound = _ack_inbound_from_raw("om_1", "oc_chat", {"sender_id": {"open_id": "ou_u"}})
        assert isinstance(inbound, InboundMessage)
        assert inbound.platform == "feishu"
        assert inbound.message_id == "om_1"
        assert inbound.chat_id == "oc_chat"
        # 统一身份（P2-B1）：回执 / 清理用的最小 InboundMessage 也走 uid
        # —— 否则 reaction 收尾会按旧键找个不回同一段会话（docs/design/unified-uid.md §六）
        assert identity.is_uid(inbound.user_id)

    def test_missing_sender_graceful(self):
        inbound = _ack_inbound_from_raw("om_1", "oc_chat", None)
        assert inbound.user_id == ""


class TestAckSourceWiring:
    """源码级断言：_process_message 的 ack 块 + 超时分支已接新策略。"""

    def test_ack_block_uses_strategy(self):
        src = next(
            n for n in TREE.body
            if isinstance(n, ast.FunctionDef) and n.name == "_process_message"
        )
        body = ast.get_source_segment(SOURCE, src) or ""
        assert "_ack_processing(" in body
        # 旧的「无条件发 processing 文本」直接调用已移除
        assert "locales.t(\"commands.processing\")" not in body.replace(
            "_send_ack_text", "SENTINEL_REPLACED"
        )

    def test_timeout_branch_has_guarded_complete_failure(self):
        src = next(
            n for n in TREE.body
            if isinstance(n, ast.FunctionDef) and n.name == "_process_message"
        )
        body = ast.get_source_segment(SOURCE, src) or ""
        assert "on_processing_complete(" in body
        assert "_pending_reactions" in body          # 双 complete 守卫
        assert "PROCESSING_FAILURE" in body
        assert "_ack_inbound_from_raw(" in body
