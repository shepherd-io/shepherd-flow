"""异常出口投递 —— 不再给中途残句盖 ✅（GitHub #17）。

设计：``docs/design/core-loop.md`` §十一「轮次预算与异常出口」。

判据全部落在**投递层**（:meth:`shepherd.gateway.core.GatewayCore.process` 的
⑥ Deliver 之前）：loop 交回的 ``RunOutcome.exit_reason`` 决定

  · ``completed``            ⇒ 逐字加 ✅（**零回归**，正向对照）；
  · ``max_turns_exhausted``  ⇒ ⏸ 信封（无 ✅）+ 已完成工具摘要 + 继续提示；
  · ``interrupted``          ⇒ ⏹ 信封（无 ✅）+ 明确「已停止」；
  · 零文字的预算耗尽          ⇒ 文案说的是「轮次耗尽」，不是「模型返回空内容」。

另有一条并发回归：网页通道用 ``create_task`` + ``run_in_executor`` 跑轮次
（``plugins/platforms/web/server.py``），两个 run 的 ``exit_reason`` 绝不能串台 ——
这也是本次把判据从模块级 ``last_exit_reason()`` 换到返回值的**原因**。
"""

from __future__ import annotations

import asyncio
import os

import pytest

import shepherd.core.loop as loop_mod
from shepherd.core.loop import (
    EXIT_COMPLETED,
    EXIT_INTERRUPTED,
    EXIT_MAX_TURNS_EXHAUSTED,
    RunOutcome,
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

PROFILE = "agent-a"


# ══════════════════════════════════════════════════════════════════════
# 夹具：最小适配器（入站即返回，出站只记录）+ 可注入结局的网关
# ══════════════════════════════════════════════════════════════════════

class _ProbeAdapter(PlatformAdapter):
    """入站回放固定消息，出站记录到 ``sent``（不碰任何真实平台）。"""

    def __init__(self) -> None:
        self.sent: list[str] = []

    async def verify_request(self, raw):  # noqa: ANN001 - 协议签名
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


def _make_core() -> tuple[GatewayCore, _ProbeAdapter]:
    """组装一个**无 manifest**的网关（走标准执行路径）。"""
    adapter = _ProbeAdapter()
    router = AgentRouter(
        mode="shared",
        db_path=os.path.join(os.environ["SHEPHERD_TEST_TMP"], "router.db"),
        profile_names=[PROFILE],
        default_profile=PROFILE,
    )
    core = GatewayCore(
        adapter=adapter,
        router=router,
        delivery=DeliveryEngine(),
        session_manager=SessionManager(),          # 内存态：不落任何生产库
        context_assembler=ContextAssembler(),
        agent_fn=None,                             # 默认装配路径 ⇒ 读 RunOutcome
        profile_config_loader=lambda pid: {"model": {"default": "test"}},
    )
    return core, adapter


@pytest.fixture(autouse=True)
def _zh_locale():
    """投递文案按中文校验（运行时单语言；断言用中文才能证明「说的是什么」）。"""
    set_locale("zh")
    yield
    set_locale("en")


@pytest.fixture(autouse=True)
def _tmp_router_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("SHEPHERD_TEST_TMP", str(tmp_path))
    yield


@pytest.fixture
def recorded():
    """替换投递引擎：记录**最终投递文本**（✅ / 信封都在此之前定稿）。"""
    box: dict[str, list[str]] = {"delivered": []}
    return box


def _install_delivery(core: GatewayCore, box: dict) -> None:
    async def _record(adapter, target, content, **kwargs):  # noqa: ANN001
        box["delivered"].append(content)
        return [SendResult(success=True, message_id="out_1")]

    core.delivery.deliver = _record  # type: ignore[assignment]


def _install_outcome(monkeypatch, factory) -> None:
    """把默认装配路径的 loop 换成产出预置结局的替身。"""

    async def _fake(user_message, config, **kwargs):  # noqa: ANN001
        return factory(user_message)

    monkeypatch.setattr(loop_mod, "agent_loop_outcome", _fake)


# ══════════════════════════════════════════════════════════════════════
# 1. 预算耗尽：无 ✅ + ⏸ 信封 + 工具摘要 + 继续提示
# ══════════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_max_turns_exhausted_gets_pause_envelope_without_checkmark(
    monkeypatch, recorded,
):
    def _factory(_msg):
        return RunOutcome(
            text="已完成 A，正在做 B，还没收尾。",
            exit_reason=EXIT_MAX_TURNS_EXHAUSTED,
            tool_counts={"read_file": 3, "terminal": 1},
            remaining=0,
            max_turns=60,
        )

    _install_outcome(monkeypatch, _factory)
    core, _ = _make_core()
    _install_delivery(core, recorded)

    results = await core.process({"text": "go"})
    resp = results[0]["response"]

    assert "✅" not in resp, "预算耗尽不是完成 —— 绝不能盖完成标识"
    assert resp.startswith("⏸"), resp
    assert "轮次预算耗尽" in resp
    assert "60" in resp, "信封必须说清用满了多少轮"
    assert "read_file×3" in resp and "terminal×1" in resp, "必须附已完成工具摘要"
    assert "继续" in resp, "必须给出可执行的下一步（续跑）"
    assert "已完成 A，正在做 B，还没收尾。" in resp, "中间态正文原样附后，不得改写"

    # 结构化字段随结果返回（外部调用方不必再读模块级全局量）
    assert results[0]["exit_reason"] == EXIT_MAX_TURNS_EXHAUSTED
    assert results[0]["tool_counts"] == {"read_file": 3, "terminal": 1}
    assert recorded["delivered"] == [resp], "投递文本与返回文本必须是同一份"


# ══════════════════════════════════════════════════════════════════════
# 2. /stop 的部分结果：无 ✅ + ⏹ 信封
# ══════════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_interrupted_run_gets_stop_envelope_without_checkmark(
    monkeypatch, recorded,
):
    def _factory(_msg):
        return RunOutcome(
            text="改到第三个文件时被叫停。",
            exit_reason=EXIT_INTERRUPTED,
            tool_counts={"patch": 3},
            remaining=41,
            max_turns=60,
            interrupted_reason="stop_command",
        )

    _install_outcome(monkeypatch, _factory)
    core, _ = _make_core()
    _install_delivery(core, recorded)

    results = await core.process({"text": "/stop"})
    resp = results[0]["response"]

    assert "✅" not in resp, "用户叫停不是完成 —— 盖 ✅ 是假回执"
    assert resp.startswith("⏹"), resp
    assert "已停止" in resp
    assert "patch×3" in resp
    assert "改到第三个文件时被叫停。" in resp
    assert "继续" not in resp, "中断是用户主动叫停，不该催他继续"
    assert results[0]["exit_reason"] == EXIT_INTERRUPTED


# ══════════════════════════════════════════════════════════════════════
# 3. 正向对照：正常收尾的投递**逐字不变**
# ══════════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_completed_reply_is_byte_identical_with_checkmark(
    monkeypatch, recorded,
):
    def _factory(_msg):
        return RunOutcome(
            text="已完成全部改动并提交。",
            exit_reason=EXIT_COMPLETED,
            tool_counts={"write_file": 2},
            remaining=17,
            max_turns=60,
        )

    _install_outcome(monkeypatch, _factory)
    core, _ = _make_core()
    _install_delivery(core, recorded)

    results = await core.process({"text": "go"})
    resp = results[0]["response"]

    assert resp == "✅ 已完成全部改动并提交。", "正常收尾必须逐字不变（零回归）"
    assert "⏸" not in resp and "⏹" not in resp
    assert recorded["delivered"] == [resp]
    assert results[0]["exit_reason"] == EXIT_COMPLETED


# ══════════════════════════════════════════════════════════════════════
# 4. 零文字预算耗尽：归因是「轮次耗尽」，不是「模型返回空内容」
# ══════════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_zero_text_budget_exhaustion_blames_turns_not_the_model(
    monkeypatch, recorded,
):
    def _factory(_msg):
        return RunOutcome(
            text="",
            exit_reason=EXIT_MAX_TURNS_EXHAUSTED,
            tool_counts={"read_file": 7},
            remaining=0,
            max_turns=60,
        )

    _install_outcome(monkeypatch, _factory)
    core, _ = _make_core()
    _install_delivery(core, recorded)

    results = await core.process({"text": "go"})
    resp = results[0]["response"]

    assert resp.strip(), "空串绝不进投递层"
    assert "✅" not in resp
    assert resp.startswith("⏸")
    assert "轮次预算耗尽" in resp, "病因必须说「轮次耗尽」"
    assert "模型返回空内容" not in resp, "旧归因（模型空手）不得再出现"
    assert "read_file×7" in resp, "零文字时工具摘要是唯一的进度事实来源"


# ══════════════════════════════════════════════════════════════════════
# 5. 中断且零文字：仍要如实说「已停止」
# ══════════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_interrupted_with_no_text_still_reports_stopped(
    monkeypatch, recorded,
):
    def _factory(_msg):
        return RunOutcome(
            text="",
            exit_reason=EXIT_INTERRUPTED,
            tool_counts={},
            remaining=55,
            max_turns=60,
            interrupted_reason="stop_command",
        )

    _install_outcome(monkeypatch, _factory)
    core, _ = _make_core()
    _install_delivery(core, recorded)

    results = await core.process({"text": "/stop"})
    resp = results[0]["response"]

    assert resp.strip()
    assert resp.startswith("⏹")
    assert "✅" not in resp


# ══════════════════════════════════════════════════════════════════════
# 6. 并发回归：两个 run 的 exit_reason 不串台（网页通道形态）
# ══════════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_concurrent_runs_do_not_cross_exit_reason(monkeypatch, recorded):
    """两个线程各跑一个事件循环（与 ``web/server.py`` 同形）。

    判据：慢任务的 ⏸ 信封不得出现在快任务上，反之亦然。旧实现读模块级
    ``last_exit_reason()``，两个 run 交错时后完成的那次会覆盖前者 —— 这条用例
    就是那个错投的护栏。
    """
    import threading

    started = threading.Barrier(2, timeout=10)

    async def _fake(user_message, config, **kwargs):  # noqa: ANN001
        # 把两次 run 真正重叠起来：先同步到屏障，再各自等一小会儿
        try:
            started.wait(timeout=5)
        except Exception:  # noqa: BLE001 - 屏障超时不应让用例假绿
            pass
        await asyncio.sleep(0.05)
        if "慢" in user_message:
            return RunOutcome(
                text="慢任务做到一半",
                exit_reason=EXIT_MAX_TURNS_EXHAUSTED,
                tool_counts={"read_file": 5},
                remaining=0,
                max_turns=60,
            )
        return RunOutcome(
            text="快任务已完成",
            exit_reason=EXIT_COMPLETED,
            tool_counts={"write_file": 1},
            remaining=40,
            max_turns=60,
        )

    monkeypatch.setattr(loop_mod, "agent_loop_outcome", _fake)

    core, _ = _make_core()
    delivered: dict[str, str] = {}

    async def _record(adapter, target, content, **kwargs):  # noqa: ANN001
        delivered[target] = content
        return [SendResult(success=True, message_id="out_1")]

    core.delivery.deliver = _record  # type: ignore[assignment]

    raws = [
        {"text": "慢任务", "mid": "m_slow", "chat": "chat_slow"},
        {"text": "快任务", "mid": "m_fast", "chat": "chat_fast"},
    ]
    loop = asyncio.get_running_loop()

    def _run_in_thread(raw: dict):
        return asyncio.run(core.process(raw))

    results = await asyncio.gather(
        *[loop.run_in_executor(None, _run_in_thread, raw) for raw in raws]
    )
    slow, fast = results[0][0], results[1][0]

    assert slow["exit_reason"] == EXIT_MAX_TURNS_EXHAUSTED
    assert "⏸" in slow["response"] and "✅" not in slow["response"]
    assert "慢任务做到一半" in slow["response"]

    assert fast["exit_reason"] == EXIT_COMPLETED
    assert fast["response"] == "✅ 快任务已完成"
    assert "⏸" not in fast["response"], "快任务不得沾上慢任务的预算耗尽信封"

    assert delivered["chat_slow"] == slow["response"]
    assert delivered["chat_fast"] == fast["response"]
