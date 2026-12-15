"""牧笛**插件目录**的守门测试 · Plugin-directory boundary guards（S4 · D5）。

为什么要有本文件
----------------
S4 把牧笛的**组装与投递**搬进插件目录（``src/shepherd/plugins/platforms/flute/``）：
适配器（``adapter.py``）、出站通道（``transport.py``）、清单与登记
（``plugin.yaml`` / ``__init__.py``）。搬完之后「接入进程内禁止直调发送」这条
守门**必须跟着覆盖到插件目录** —— 否则插件目录成了无人看管的旁路：谁在里面
直接发一条，就绕过了投递层（署名 / ``system_message_log`` 登记 / ``card_trace``
卡片留痕 / 被拒即失败，全部落空）。

守四件事（每条都能失败 —— 变异实证见完成报告 / D7 落纸）
--------------------------------------------------------
1. **唯一出口** —— 出站只能经 ``DeliveryEngine``：插件**拿不到**直发句柄
   （登记面不授予 ``send_handler``；注册表交给插件工厂的只有身份与配置，
   没有 transport / 没有 delivery / 没有 HTTP client）。
2. **注册的通道就是被用的通道** —— 运行时把登记的通道工厂换成哨兵 ⇒
   ``ChannelDelivery.deliver`` 必须打到哨兵。硬编码一条旁路 ⇒ 本用例必红。
3. **搬迁完整性** —— 不留两套并存：老落点消失、核心不再定义 ``FluteTransport``、
   网关零字面量 ``FluteAdapter(`` / 零 ``from shepherd.gateway.flute_adapter``
   （= 卡面验收 1/2）。
4. **回话日志是运行时事实**（设计侧追加要求 ②）—— ``[flute] Response sent … ✅``
   与 ``⛔ Response REFUSED … NOT delivered`` 不再只被**源码文本**守着：把
   ``run_feishu.py`` 里的真函数体取出来跑一遍，断言真实产出。
"""

from __future__ import annotations

import ast
import asyncio
import importlib
import inspect
import json
import time
from dataclasses import fields
from pathlib import Path

import pytest

from shepherd.gateway.adapter_base import InboundMessage, PlatformUser
from shepherd.plugins import registry
from shepherd.plugins.registry import PlatformSpec

ROOT = Path(__file__).resolve().parents[1]
PLUGIN_DIR = ROOT / "src/shepherd/plugins/platforms/flute"
DELIVERY_CHANNELS = ROOT / "src/shepherd/gateway/delivery_channels.py"
RUN_FEISHU = ROOT / "src/shepherd/gateway/run_feishu.py"


@pytest.fixture(autouse=True)
def _clean_registry():
    registry.reset_for_tests()
    yield
    registry.reset_for_tests()


# ══════════════════════════════════════════════════════════════════════
# ① 唯一出口：插件拿不到直发句柄
# ══════════════════════════════════════════════════════════════════════


def test_plugin_registration_grants_no_direct_send_handle():
    """登记面**不授予**直发句柄（``send_handler is None``）—— 工具面转发属后续阶段。"""
    entry = registry.get_platform("flute")
    assert entry.send_handler is None, "插件拿到了直发句柄 ⇒ 出站不再唯一经投递层"
    assert callable(entry.factory) and callable(entry.transport_factory)


def test_plugin_factory_receives_only_identity_and_config():
    """注册表交给插件工厂的**只有** ``name / profile / config``。

    没有 transport、没有 delivery、没有 HTTP client ⇒ 插件**构造不出**直发腿。
    变异检查：给 ``PlatformSpec`` 加任何一个「句柄」字段 ⇒ 本用例必红。
    """
    assert [f.name for f in fields(PlatformSpec)] == ["name", "profile", "config"]


def test_plugin_package_does_not_construct_the_delivery_layer():
    """插件包的**登记面**不得自己造投递层 / 自己发 HTTP（``transport.py`` 除外）。

    用 AST 判据（不匹配注释与文档串）：``__init__.py`` 里不得 import
    ``httpx`` / ``requests``，也不得调用投递层构造器。
    """
    tree = ast.parse((PLUGIN_DIR / "__init__.py").read_text(encoding="utf-8"))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(a.name.split(".")[0] for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.split(".")[0])
    assert not (imported & {"httpx", "requests", "aiohttp"}), f"插件登记面拿到了 HTTP 本领：{imported}"

    banned = {"ChannelDelivery", "DeliveryEngine", "default_transport_factory"}
    called = {
        call.func.id
        for call in ast.walk(tree)
        if isinstance(call, ast.Call) and isinstance(call.func, ast.Name)
    }
    assert not (called & banned), f"插件登记面自己造投递层：{called & banned}"


def test_egress_goes_through_the_registered_transport():
    """⭐ 运行时：登记的通道工厂**就是**被用的那条腿（``DeliveryEngine`` 是唯一出口）。

    把 ``flute`` 的通道换成一个**哨兵** ⇒ ``ChannelDelivery.deliver`` 必须打到
    哨兵。若选道绕过注册表（硬编码 ``FluteTransport()``），哨兵收不到 ⇒ 必红。
    """
    from shepherd.gateway.delivery_channels import ChannelDelivery

    seen: list[tuple[str, str]] = []

    class _Sentinel:
        platform = "flute"
        supports_rich = False

        async def send_rich(self, ident, form=None):  # pragma: no cover - 哨兵不会走到
            raise NotImplementedError

        async def send_text(self, ident, text):
            seen.append((ident, text))
            return {"ok": True}

    entry = registry.get_platform("flute")
    registry.register_platform(
        "flute",
        entry.factory,
        label=entry.label,
        capabilities=entry.capabilities,
        transport_factory=lambda: _Sentinel(),
    )

    result = asyncio.run(ChannelDelivery().deliver("flute:peer-1", title="t", markdown="m"))
    assert seen == [("peer-1", "t\n\nm")], (
        f"出站没经**注册的**通道（选道绕过了注册表 = 直调发送）：{seen}"
    )
    assert result.ok and result.form == "markdown"


# ══════════════════════════════════════════════════════════════════════
# ② 搬迁完整性：不留两套并存（卡面验收 1/2 的机器判据）
# ══════════════════════════════════════════════════════════════════════


def test_adapter_moved_into_the_plugin_directory():
    """适配器本体在插件目录里，老落点**不存在**（搬迁 ≠ 别名并存）。"""
    assert (PLUGIN_DIR / "adapter.py").is_file()
    assert not (ROOT / "src/shepherd/gateway/flute_adapter.py").exists(), "老落点还在 ⇒ 两套并存"
    with pytest.raises(ImportError):
        importlib.import_module("shepherd.gateway.flute_adapter")

    module = importlib.import_module("shepherd.plugins.platforms.flute.adapter")
    for name in ("FluteAdapter", "create_flute_adapter", "ADAPTER_VERSION"):
        assert hasattr(module, name), f"对外符号缺失：{name}"


def test_core_no_longer_owns_the_flute_transport():
    """``delivery_channels`` 不再定义牧笛通道；插件目录里那份**接口签名不变**（D2）。"""
    core = DELIVERY_CHANNELS.read_text(encoding="utf-8")
    assert "class FluteTransport" not in core, "核心还留着一份牧笛通道 ⇒ 两套并存"

    from shepherd.plugins.platforms.flute.transport import FluteTransport

    assert FluteTransport.platform == "flute"
    assert FluteTransport.supports_rich is False
    # 对外接口**签名**不变（搬迁 = 换位置）：形参名 / 顺序 / 缺省值逐项对齐。
    text_params = inspect.signature(FluteTransport.send_text).parameters
    assert list(text_params) == ["self", "ident", "text"]
    rich_params = inspect.signature(FluteTransport.send_rich).parameters
    assert list(rich_params) == ["self", "ident", "form"]
    assert rich_params["form"].default is None
    assert inspect.iscoroutinefunction(FluteTransport.send_text)
    assert inspect.iscoroutinefunction(FluteTransport.send_rich)


def test_gateway_has_no_literal_flute_adapter_wiring():
    """卡面验收 1/2：网关里零 ``FluteAdapter(``、零 ``from shepherd.gateway.flute_adapter``。"""
    src = RUN_FEISHU.read_text(encoding="utf-8")
    assert "FluteAdapter(" not in src, "网关仍在字面量 new 适配器"
    assert "from shepherd.gateway.flute_adapter" not in src
    # 组装经文册（接口 I1）：网关只问注册表、只调工厂。
    assert 'get_platform("flute")' in src
    assert "_flute_entry.build(profile=PROFILE, config=_flute_config)" in src


def test_backward_compat_reexport_points_at_the_same_class():
    """``cron.delivery`` 的向后兼容再导出与插件目录是**同一个类对象**（不漂移）。"""
    from shepherd.cron import delivery as cron_delivery
    from shepherd.plugins.platforms.flute.transport import FluteTransport

    assert cron_delivery.FluteTransport is FluteTransport


# ══════════════════════════════════════════════════════════════════════
# ③ 回话日志的**运行时**断言（设计侧追加要求 ②）
# ══════════════════════════════════════════════════════════════════════
#
# 事故（2026-09-24）：投给对端的那一条被 409 拒的**同一刻**，下一行就是
# 「Response sent … ✅」—— 假成功：发送方据此以为送达，于是反复重试。
# 此前只有 ``tests/test_flute_reply_disposition.py`` 用**源码文本**守着这段，
# 本组用例把同一件事**跑起来**断言真实产出（删掉判据 / 把成功行写成无条件 ⇒ 必红）。


def _flute_handler_namespace(deliver_results, process_results):
    """把 ``run_feishu.py`` 里的**真函数体**取出来，配一个可控的命名空间跑。"""
    tree = ast.parse(RUN_FEISHU.read_text(encoding="utf-8"))
    # 收尾单一写者（投递归属 §3.1/§3.2）：`_on_flute_message` 在**回合开始**调
    # `flute_closure.begin_round()`、在**回合边界**调 `_finalize_flute_round(...)`。
    #    第三个函数是真函数体 —— 一并取出来跑（本组用例的靶子是回话日志，但它与
    #    回合边界在同一段处理里，取真身才能证明「日志是在真流程里产出的」）。
    #    第四个 `_flute_origin_is_agent` 同理：回合开始用它判「对端是不是智能体」
    #    （A2A 角度 ⇒ 过程面不上报），从回调里摘出来取真身，行为与线上逐字一致。
    wanted = {
        "_flute_reply_disposition",
        "_on_flute_message",
        "_finalize_flute_round",
        "_flute_origin_is_agent",
    }
    nodes = [
        n
        for n in ast.walk(tree)
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name in wanted
    ]
    assert len(nodes) == 4, "牧笛处理函数在 run_feishu.py 里不见了（删掉 ≠ 修好）"

    seen_raw: list[dict] = []
    seen_deliver: list[dict] = []
    run_async_calls: list[dict] = []

    # 投递归属：真模块（`begin_round` / 可见面是进程级状态）——回合边界写者本身
    # 也是真身（声明为空 ⇒ 它一条都不写，不会给本组用例多造投递调用）。
    from shepherd import flute_closure

    # 过程面归属（工具行分流）：`_on_flute_message` 在回合开始 `note_turn_origin(...)`、
    # 回合末 `clear_turn_origin(...)` —— 用**真函数**（只动 contextvars，无进程级副作用；
    # 替身反而会掩盖「置位/清理没成对」这类接线错误）。
    from shepherd.gateway.status import (
        clear_turn_origin,
        note_turn_origin,
        origin_is_agent,
    )

    ns: dict = {
        "time": time,
        "json": json,
        "PlatformUser": PlatformUser,
        "KIND_RESPONSE": "response",
        "_profile_config": {"runtime": {"gateway_timeout": 300}},
        "_last_activity": 0.0,
        "flute_closure": flute_closure,
        # 过程面归属：回合上下文（contextvars）置位 / 清理 —— 真函数，见上。
        "note_turn_origin": note_turn_origin,
        "clear_turn_origin": clear_turn_origin,
        "origin_is_agent": origin_is_agent,
    }

    class _Gateway:
        async def process(self, raw):  # pragma: no cover - 只登记调用
            seen_raw.append(raw)
            return list(process_results)

    def _run_async(coro, **kwargs):
        """真 ``_run_async`` 是**同步**的（内部自己起线程/事件循环）——替身照此形状。"""
        if inspect.iscoroutine(coro):
            coro.close()  # 不真驱动 gateway.process，也不留未 await 告警
        run_async_calls.append(kwargs)
        return list(process_results)

    async def _deliver_out_async(chat_id, text, **kwargs):
        seen_deliver.append({"chat_id": chat_id, "text": text, **kwargs})
        return list(deliver_results)

    ns.update(
        gateway=_Gateway(),
        _run_async=_run_async,
        _deliver_out_async=_deliver_out_async,
        flute_adapter=object(),
    )
    exec(compile(ast.Module(body=nodes, type_ignores=[]), "<rf:flute-handler>", "exec"), ns)
    ns["_seen_raw"], ns["_seen_deliver"] = seen_raw, seen_deliver
    ns["_run_async_calls"] = run_async_calls
    return ns


class _Outcome:
    """``_deliver_out_async`` 的返回项替身（只依赖 ``success`` / ``error`` 两个公开字段）。"""

    def __init__(self, success: bool, error: str = ""):
        self.success = success
        self.error = error


def _inbound(payload_extra: dict | None = None) -> InboundMessage:
    payload = {"type": "task", "origin": "", "story_id": ""}
    payload.update(payload_extra or {})
    return InboundMessage(
        platform="flute",
        message_id="m1",
        user_id="shepherd:peer",
        chat_id="peer-1",
        chat_type="dm",
        content="ping",
        raw_payload=payload,
        timestamp=1.0,
    )


def _run_handler(deliver_results, capsys) -> tuple[str, dict]:
    ns = _flute_handler_namespace(
        deliver_results, [{"response": "pong", "outbound_identity": "shepherd:probe"}]
    )
    asyncio.run(ns["_on_flute_message"](_inbound()))
    return capsys.readouterr().out, ns


def test_success_line_is_produced_at_runtime(capsys):
    """投递成功 ⇒ **运行时**真的产出「Response sent …」那一行。"""
    out, ns = _run_handler([_Outcome(True)], capsys)
    assert "Response sent to #peer-1" in out, out
    assert "REFUSED" not in out, out
    # 出站身份显式携带（署名纪律）：来自成果，不靠寄存器残留。
    assert ns["_seen_deliver"][0]["sender"] == "shepherd:probe"
    assert ns["_seen_deliver"][0]["kind"] == "response"


def test_refused_line_is_produced_at_runtime_and_never_a_fake_success(capsys):
    """被拒 ⇒ **运行时**产出「⛔ Response REFUSED … NOT delivered」，且**不得**出现「已发送」。"""
    out, _ = _run_handler([_Outcome(False, "HTTP 409: conversation closed")], capsys)
    assert "⛔ Response REFUSED by #peer-1" in out, out
    assert "NOT delivered" in out, out
    assert "Response sent to #" not in out, f"被拒时打印了「已发送」= 假成功（本用例的靶子）：{out}"


def test_suppressed_type_replies_to_nobody_at_runtime(capsys):
    """``answer``（``suppress_reply``）⇒ 进上下文但**不回话**：投递腿一次都不许被调。"""
    ns = _flute_handler_namespace(
        [_Outcome(True)], [{"response": "pong", "outbound_identity": "shepherd:probe"}]
    )
    inbound = _inbound({"type": "answer"})
    inbound.suppress_reply = True
    asyncio.run(ns["_on_flute_message"](inbound))
    out = capsys.readouterr().out
    assert ns["_seen_deliver"] == [], "answer 不得回传对端（会把一次答复变成又一轮对话）"
    assert ns["_run_async_calls"], "但必须**照样进上下文**（判据 A 与判据 B 是两件事）"
    assert "suppress reply-to-peer" in out, out
