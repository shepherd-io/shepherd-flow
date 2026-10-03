"""适配器生命周期契约（I3）· run/stop 归插件，网关零私有访问

**背景（牧笛插件化 · 生命周期契约）**：接线前，网关**直接驱动适配器私有成员** ——

    flute_adapter._running = True / False       ← 直写运行状态
    await flute_adapter._ws_loop()              ← 直跑适配器内部循环
    from shepherd.gateway.flute_adapter import _ws_lib as _flute_ws_lib
                                                ← 为挑传输伸手进适配器内部
                                                （该模块现为 `plugins/platforms/flute/adapter.py`）

连接循环怎么连、怎么重连、什么时候停，宿主一清二楚 ⇒ 「插件化」只停在纸面。
**修法**：契约层（`src/shepherd/gateway/adapter_base.py`）加 `run()/stop()/stats()`，
适配器自带循环，宿主只 `run_adapter_in_thread(adapter)`。

本文件守三门（删任一条即报红）：

1. **契约是「可选能力」不是「必备方法」** —— `run()/stop()/stats()` 一律**默认实现**
   （`docs/contracts/adapter-contract.md` §十三：往必备集合里加方法是破坏性变更）。
   未迁移的适配器（飞书 / CLI：连接归各自宿主）零改动可用。
2. **FluteAdapter 自带循环**：`run()` 逐字保留旧网关编排的**顺序与判据**
   （`_running=True` → 凭据 → 无凭据则降级返回 → WS / SSE 兜底），可被取消并干净退出。
3. **网关零私有访问**：`run_feishu.py` 里不出现 `adapter._` 与 `_ws_lib`，
   生命周期只经契约驱动；`_on_flute_message` 的 `_run_async` 墙钟语义（D4）不变。

D4 · I3 逐字保留清单（四条，每条一个可指认的锚点）：

1. **重连退避曲线** —— 锚点 `plugins/platforms/flute/adapter.py` 的 `delay = 3.0 + random.uniform(0, 2.0)`
   （上一行带 D4 标记）；守门 `test_reconnect_backoff_curve_is_unchanged`（本文件）。
2. **WS 静默告警去重**（`_ws_stale_warned` + 收帧复位，判据来自牧羊人侧 commit
   `d92231d`）—— 锚点 `plugins/platforms/flute/adapter.py::FluteAdapter._note_inbound_frame` 文档串；
   守门 `tests/test_flute_ws_health_watchdog.py` 的三条去重用例。
3. **pong 超时仍 ERROR 记录 + 断开 `code=1011`** —— 锚点
   `plugins/platforms/flute/adapter.py::FluteAdapter._ws_health_watchdog`（超时分支）与
   `FluteAdapter._ws_force_close`；守门
   `tests/test_flute_ws_health_watchdog.py::test_no_pong_is_judged_offline_and_connection_closed`。
4. **`_run_async` 墙钟超时语义**（起算点 / 超时时长 / 超时后处置）—— 锚点
   `run_feishu.py::_on_flute_message` 调用点注释；守门
   `test_flute_inbound_keeps_wall_clock_timeout_semantics`（本文件）。
"""

from __future__ import annotations

import ast
import asyncio
import json
import os
import sys
import threading
from pathlib import Path

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

import shepherd.plugins.platforms.flute.adapter as flute_adapter
from shepherd.gateway.adapter_base import (
    InboundMessage,
    PlatformAdapter,
    PlatformUser,
    SendResult,
    run_adapter_in_thread,
)
from shepherd.plugins.platforms.flute.adapter import ADAPTER_VERSION, FluteAdapter

AGENT = "shepherd:muyangren"
REPO = Path(__file__).resolve().parents[1]
RUN_FEISHU = REPO / "src/shepherd/gateway/run_feishu.py"


# ── 桩：最小适配器 / 自带循环的假适配器 ─────────────────────────────────


class _MinimalAdapter(PlatformAdapter):
    """只实现**必备**方法的适配器：连接不由自己驱动（飞书 / CLI 那一档）。"""

    async def verify_request(self, raw: dict) -> bool:
        return True

    async def extract_message(self, raw: dict) -> InboundMessage:
        return InboundMessage(platform="minimal", message_id="1", user_id="u", chat_id="c", chat_type="dm", content="")

    async def extract_user(self, raw: dict) -> PlatformUser:
        return PlatformUser(user_id="u", platform="minimal")

    async def send_message(self, target: str, content: str, msg_type: str = "text") -> SendResult:
        return SendResult(success=True)

    async def send_reaction(self, message_id: str, emoji: str) -> SendResult:
        return SendResult(success=False, error="not supported")

    def platform_name(self) -> str:
        return "minimal"


class _SelfDrivenAdapter(_MinimalAdapter):
    """自带连接循环的假适配器：`run()` 跑到 `stop()` 为止（契约的最小可用形态）。"""

    def __init__(self) -> None:
        self.entered = threading.Event()
        self.exited = threading.Event()
        self.stop_calls = 0
        self._stopped = False

    def platform_name(self) -> str:
        return "fakeloop"

    async def run(self) -> None:
        self.entered.set()
        while not self._stopped:
            await asyncio.sleep(0.01)
        self.exited.set()

    async def stop(self) -> None:
        self.stop_calls += 1
        self._stopped = True


class _StubWS:
    """桩连接：可当 `async for` 的帧源，并记录「连接是否被拆掉」。

    `hold=True` 时帧投完后**不结束**帧流（挂在永不 Set 的 Event 上）—— 用来模拟
    「连接建立后一直开着」，取消才有落点（默认 False 时帧尽即断，用于重连场景）。
    """

    def __init__(self, frames=(), *, hold: bool = False):
        self._frames = list(frames)
        self._hold = hold
        self.exit_called = False
        self.closed: tuple | None = None

    def __aiter__(self):
        return self

    async def __anext__(self):
        if not self._frames:
            if self._hold:
                await asyncio.Event().wait()   # 连接保持打开：等取消（或等对端断开）
            raise StopAsyncIteration
        return self._frames.pop(0)

    async def send(self, payload):
        return None

    async def ping(self):
        fut = asyncio.get_running_loop().create_future()
        fut.set_result(None)
        return fut

    async def close(self, code: int = 1000, reason: str = ""):
        self.closed = (code, reason)


class _StubConnect:
    """替身 ``websockets.connect`` —— async context manager。

    `__aexit__` 被调用即视为「连接已关闭」（真实实现里 websockets 在那里拆链路）
    —— 这是取消路径必须收掉连接的可观测判据。
    """

    def __init__(self, ws):
        self._ws = ws

    def __call__(self, *a, **kw):
        return self

    async def __aenter__(self):
        return self._ws

    async def __aexit__(self, *exc):
        self._ws.exit_called = True
        return False


# ── 门 1：契约是「可选能力」，默认实现不接管 ───────────────────────────


def test_lifecycle_hooks_are_optional_with_default_implementations():
    """`run()/stop()/stats()` 必须有默认实现 —— 否则既有的适配器无法实例化。"""
    assert not _MinimalAdapter.__abstractmethods__, "不得把生命周期加进必备集合"
    assert PlatformAdapter.run is not None and PlatformAdapter.stop is not None
    # 覆写着存在 ⇒ 能力探测（「方法存在即启用」）照样成立
    assert _SelfDrivenAdapter.run is not PlatformAdapter.run


async def test_base_run_is_a_noop_that_returns_immediately():
    """没有长连接的适配器：`run()` 立即返回（不阻塞宿主线程）。"""
    adapter = _MinimalAdapter()
    assert await asyncio.wait_for(adapter.run(), timeout=1) is None
    assert await asyncio.wait_for(adapter.stop(), timeout=1) is None


def test_base_stats_reports_platform_and_not_running():
    stats = _MinimalAdapter().stats()
    assert stats == {"platform": "minimal", "running": False, "connected": False}
    json.dumps(stats)  # 契约：JSON 可序列化


# ── 门 1b：宿主侧驱动 = run_adapter_in_thread（唯一的「接线」） ──────────


def test_run_adapter_in_thread_drives_run_and_stop():
    """用**假适配器**驱动接缝：run() 真被跑起来，stop() 真能让它退出。"""
    adapter = _SelfDrivenAdapter()

    thread = run_adapter_in_thread(adapter)

    assert isinstance(thread, threading.Thread)
    assert thread.daemon, "宿主线程必须是 daemon（进程退出即回收）——与接线前逐字一致"
    assert thread.name == "fakeloop-poll", "缺省线程名 = <platform>-poll"
    assert adapter.entered.wait(3), "接缝必须真的把 run() 跑起来"

    asyncio.run(adapter.stop())
    assert adapter.exited.wait(3), "stop() 必须能让自带循环退出"
    thread.join(3)
    assert not thread.is_alive()


def test_run_adapter_in_thread_keeps_the_caller_supplied_name():
    """线程名由调用方给（网关沿用既有的 `flute-poll`）——排查口径不变。"""
    adapter = _SelfDrivenAdapter()
    thread = run_adapter_in_thread(adapter, name="flute-poll")
    try:
        assert thread.name == "flute-poll"
    finally:
        asyncio.run(adapter.stop())
        thread.join(3)


# ── 门 2：FluteAdapter.run() —— 顺序与判据逐字保留 ─────────────────────


def test_run_sets_running_before_entering_the_loop(monkeypatch):
    """顺序：置运行态 → 拿凭据 → 进循环（循环里看到的 `_running` 必须是 True）。"""
    a = FluteAdapter(endpoint="http://127.0.0.1:8999", agent_id=AGENT, flute_token="")
    seen: dict = {}

    async def _token() -> str:
        seen["running_at_token"] = a._running
        return "tok"

    async def _loop() -> None:
        seen["running_in_loop"] = a._running
        a._running = False  # 让 run() 收口

    monkeypatch.setattr(flute_adapter, "_ws_lib", object())
    monkeypatch.setattr(a, "ensure_token", _token)
    monkeypatch.setattr(a, "_ws_loop", _loop)

    asyncio.run(a.run())

    assert seen == {"running_at_token": True, "running_in_loop": True}
    assert a.flute_token == ""


def test_run_degrades_when_no_credentials(monkeypatch, capsys):
    """取不到凭据 ⇒ 配置类错误：**不进循环、不重连**，留一行明确日志后返回。"""
    a = FluteAdapter(endpoint="http://127.0.0.1:8999", agent_id=AGENT)
    called = {"loop": 0}

    async def _no_token() -> str:
        return ""

    async def _loop() -> None:
        called["loop"] += 1

    monkeypatch.setattr(a, "ensure_token", _no_token)
    monkeypatch.setattr(a, "_ws_loop", _loop)

    asyncio.run(a.run())

    assert called["loop"] == 0, "没有凭据就不能进长连接（否则 4xxx 会淹没根因）"
    assert a._running is False
    out = capsys.readouterr().out
    assert "[flute] 未取得凭据 ⇒ 本次跳过 flute 通道（飞书主通道不受影响）" in out


def test_run_falls_back_to_sse_branch_when_ws_library_is_absent(monkeypatch):
    """`_ws_lib is None` ⇒ 走兜底分支（判据从宿主搬进适配器，行为不变）。"""
    a = FluteAdapter(endpoint="http://127.0.0.1:8999", agent_id=AGENT, flute_token="tok")
    calls = {"ws": 0, "sse": 0}

    async def _ws() -> None:
        calls["ws"] += 1

    async def _sse() -> None:
        calls["sse"] += 1

    monkeypatch.setattr(flute_adapter, "_ws_lib", None)
    monkeypatch.setattr(a, "_ws_loop", _ws)
    monkeypatch.setattr(a, "_sse_loop", _sse, raising=False)

    asyncio.run(a.run())

    assert calls == {"ws": 0, "sse": 1}


async def test_run_is_cancellable_and_cleans_up(monkeypatch):
    """被取消 ⇒ 干净退出：连接收掉、看门狗取消、不悬挂、不再重连。"""
    a = FluteAdapter(endpoint="http://127.0.0.1:8999", agent_id=AGENT, flute_token="tok")
    entered = asyncio.Event()

    async def _blocked_connect() -> None:
        a._ws_conn = object()                              # 模拟「已连上」
        a._ws_health_task = asyncio.create_task(asyncio.Event().wait())  # 看门狗在跑
        entered.set()
        await asyncio.Event().wait()                       # 永不返回，等取消

    monkeypatch.setattr(a, "_connect_ws", _blocked_connect)

    task = asyncio.create_task(a.run())
    await asyncio.wait_for(entered.wait(), 2)
    watchdog = a._ws_health_task
    assert watchdog is not None

    task.cancel()
    assert await asyncio.wait_for(task, 2) is None, "取消后 run() 必须收口（_ws_loop 吞取消后返回）"
    assert watchdog.cancelling() > 0 or watchdog.done(), "看门狗必须被一并收掉（finally）"
    assert a._ws_conn is None, "断连时必须释放连接引用"
    assert a._negotiation_state == flute_adapter.NEGOTIATED_UNKNOWN


async def test_run_cancel_during_reconnect_delay_propagates(monkeypatch):
    """取消落在重连等待里 ⇒ CancelledError 照常向上传播（不留僵尸重连）。"""
    a = FluteAdapter(endpoint="http://127.0.0.1:8999", agent_id=AGENT, flute_token="tok")

    async def _boom() -> None:
        raise RuntimeError("connection reset")

    monkeypatch.setattr(a, "_connect_ws", _boom)

    task = asyncio.create_task(a.run())
    await asyncio.sleep(0.05)  # 3~5s 的真退避窗口里取消（不 patch 全局 sleep，免伤调用方）
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 2)


# ── 门 2b：取消 = 干净退出（连接关闭 + 零悬挂子 task + stop() 幂等）──────
#
# 上面两条用「整体替换 `_connect_ws`」来验取消；下面这条换成**真实**的
# `_connect_ws` / `async with` 拆卸路径 + 桩连接，覆盖「取消后连接真的被收掉」
# 与「不留 pending 子 task」这两点（卡面 D5 第 2 条）。


async def test_run_cancel_leaves_no_pending_tasks_and_closes_connection(monkeypatch):
    """取消落在已建立的连接上 ⇒ run() 结束、连接被 `async with` 收掉、零悬挂任务。

    判据（卡面 D5 第 2 条）：
      * `task` 已结束；
      * 桩连接的 `__aexit__` 被调用（= 连接已关闭，不是只把引用置 None）；
      * `_ws_conn` 引用释放、协商态回到未定级（等下次 connected 重握手）；
      * 取消传播收敛后 **没有** 任何由本次 run() 派生的 pending 子 task（含看门狗）。
    """
    a = FluteAdapter(endpoint="http://127.0.0.1:8999", agent_id=AGENT, flute_token="tok")
    ws = _StubWS(['{"event": "connected", "data": {"agent_id": "%s"}}' % AGENT], hold=True)
    monkeypatch.setattr(flute_adapter, "_ws_lib", type("L", (), {"connect": _StubConnect(ws)}))
    monkeypatch.setattr(flute_adapter, "_WS_HEALTH_CHECK", True)
    monkeypatch.setattr(flute_adapter, "_WS_HEALTH_INTERVAL", 0.02)
    monkeypatch.setattr(flute_adapter, "_WS_HEALTH_TIMEOUT", 0.5)

    before = set(asyncio.all_tasks())
    task = asyncio.create_task(a.run())
    for _ in range(200):                       # 等它真连上并挂住（hold 的连接不回结束）
        if a._ws_conn is ws and not task.done():
            break
        await asyncio.sleep(0.005)
    assert a._ws_conn is ws, "必须先真的建立连接，取消才有意义"
    assert a._ws_health_task is not None, "连接建立后看门狗应已拉起"

    task.cancel()
    assert await asyncio.wait_for(task, 2) is None

    leftover: set = set()
    for _ in range(200):                       # 让取消在事件循环里收敛
        leftover = {
            t for t in asyncio.all_tasks()
            if t is not asyncio.current_task() and t is not task
        } - before
        leftover = {t for t in leftover if not t.done()}
        if not leftover:
            break
        await asyncio.sleep(0.005)

    assert task.done(), "取消后 run() 必须结束"
    assert ws.exit_called, "取消后连接必须被 async with 收掉（= 连接已关闭）"
    assert a._ws_conn is None, "断连时必须释放连接引用"
    assert a._negotiation_state == flute_adapter.NEGOTIATED_UNKNOWN
    assert leftover == set(), f"取消后不得残留 pending 子 task：{leftover}"


async def test_stop_is_idempotent_and_safe_without_run():
    """`stop()` 幂等且可先于 run() 调用 —— 只置停止意图，不抛、不等待。"""
    a = FluteAdapter(endpoint="http://127.0.0.1:8999", agent_id=AGENT, flute_token="tok")

    await a.stop()                             # 从未 run() 过
    assert a._running is False
    await a.stop()                             # 再来一次也不抛
    assert a._running is False

    a._running = True
    await a.stop()
    await a.stop()
    assert a._running is False, "stop() 必须把运行态置为停止（可重复调用）"


# ── D4 · 重连退避曲线逐字保留（[3.0, 5.0) 抖动） ─────────────────────────


async def test_reconnect_backoff_curve_is_unchanged(monkeypatch, capsys):
    """退避 = 3.0s + [0, 2.0) 抖动 ⇒ 每次落在 [3.0, 5.0)；瞬时故障继续重连。"""
    a = FluteAdapter(endpoint="http://127.0.0.1:8999", agent_id=AGENT, flute_token="tok")
    delays: list[float] = []
    attempts = {"n": 0}

    async def _flaky() -> None:
        attempts["n"] += 1
        if attempts["n"] >= 4:
            a._running = False  # 自然收口，避免测试等真退避
        raise RuntimeError("connection reset")

    async def _record_sleep(seconds) -> None:
        delays.append(seconds)
        return None

    monkeypatch.setattr(a, "_connect_ws", _flaky)
    monkeypatch.setattr(flute_adapter.asyncio, "sleep", _record_sleep)
    a._running = True

    await asyncio.wait_for(a._ws_loop(), 5)

    assert attempts["n"] == 4, "瞬时故障必须继续重连"
    assert len(delays) == 3, delays
    assert all(3.0 <= d < 5.0 for d in delays), f"退避曲线必须落在 [3.0, 5.0)：{delays}"
    out = capsys.readouterr().out
    assert out.count("WS reconnecting in") == 3


async def test_stats_exposes_lifecycle_facts_as_json():
    a = FluteAdapter(endpoint="http://127.0.0.1:8999", agent_id=AGENT, flute_token="tok")
    a._running = True
    a._ws_conn = object()
    a._ws_connect_count = 2
    a._server_declared_types = frozenset({"task", "deliver"})
    a._negotiation_state = flute_adapter.NEGOTIATED_DEGRADED

    stats = a.stats()
    json.dumps(stats)  # 契约：JSON 可序列化（不得塞 frozenset / 连接句柄）
    assert stats["platform"] == "flute"
    assert stats["running"] is True
    assert stats["connected"] is True
    assert stats["connect_count"] == 2
    assert stats["negotiation_state"] == flute_adapter.NEGOTIATED_DEGRADED
    assert stats["declared_types"] == ["deliver", "task"]
    assert stats["adapter_version"] == ADAPTER_VERSION


# ── 门 3：网关零私有访问（验收标准 1/2 的机器判据） ─────────────────────


def test_gateway_has_zero_private_adapter_access():
    """`grep -n "adapter\\._" run_feishu.py` ⇒ 与 flute 相关**零命中**。

    判据用**裸子串**（与卡面验收命令一致，不加 `\\b`）——`flute_adapter._running`
    这种「变量名本身就是 `xxx_adapter`」的写法同样要被抓住。
    """
    src = RUN_FEISHU.read_text(encoding="utf-8")
    hits = [
        f"line {i}: {line.strip()}"
        for i, line in enumerate(src.splitlines(), 1)
        if "adapter._" in line
    ]
    assert hits == [], f"网关不得访问适配器私有成员：{hits}"
    assert "_ws_lib" not in src, "网关不得伸手 import 适配器的 WS 库"


def test_gateway_drives_the_lifecycle_through_the_contract():
    """生命周期只经契约驱动：`run_adapter_in_thread` + 公开的 `on_message`。"""
    src = RUN_FEISHU.read_text(encoding="utf-8")
    assert "run_adapter_in_thread(flute_adapter" in src
    assert "flute_adapter.on_message(_on_flute_message)" in src, "回调注册是公开 API，保留"
    # 旧的私有编排必须消失（否则等于把硬编码挪了个位置）
    assert "_flute_main" not in src
    assert "_flute_poll_thread" not in src


def test_flute_inbound_keeps_wall_clock_timeout_semantics():
    """D4：`_on_flute_message` 的 `_run_async` 仍是**墙钟**语义（不得悄悄接进展时钟）。

    `progress_stamp=None` ⇒ timeout 是「墙钟总时长」；一旦有人只加参数而没给时钟，
    每个 tick 都会被判成「无进展」（见 `_run_async` 文档串）。
    """
    tree = ast.parse(RUN_FEISHU.read_text(encoding="utf-8"))
    fn = next(
        n for n in ast.walk(tree)
        if isinstance(n, ast.AsyncFunctionDef) and n.name == "_on_flute_message"
    )
    calls = [
        n for n in ast.walk(fn)
        if isinstance(n, ast.Call)
        and ((isinstance(n.func, ast.Name) and n.func.id == "_run_async")
             or (isinstance(n.func, ast.Attribute) and n.func.attr == "_run_async"))
    ]
    assert len(calls) == 1, f"_on_flute_message 应只调一次 _run_async：{len(calls)}"
    kwargs = {k.arg for k in calls[0].keywords}
    assert "progress_stamp" not in kwargs, "Flute 无进度上报回路 ⇒ 不得接进展时钟"
    assert {"timeout", "heartbeat_chat_id", "heartbeat_adapter"} <= kwargs
