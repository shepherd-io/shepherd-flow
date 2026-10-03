"""牧笛客户端「自知失联」看门狗（v4.6 F4 · 设计依据 docs/design/message-reliability.md 附录）

**事故**：某 agent 的入站通道静默失效约 1.5 小时，**双方都不知情** —— 对端静默消失
（keepalive 判死 / 链路半开 / 服务端重启但客户端未重连）时，`async for raw in ws`
会一直挂着：客户端既不知道自己已失联，也不会触发重连（= 根因 4）。

**修法**：`_ws_health_watchdog` —— 连上后拉起的看门狗，每 `FLUTE_WS_HEALTH_INTERVAL`
秒发一次 WS 级 ping，在 `FLUTE_WS_HEALTH_TIMEOUT` 内等 pong：

* 等不到 ⇒ **判定失联**（ERROR 日志，带已静默时长）⇒ 主动断开 ⇒ `_ws_loop` 重连；
* 收帧静默超过 `FLUTE_WS_HEALTH_STALE` ⇒ WARN（只提示，不断开）。

删除看门狗 / 把「等不到 pong」当没事 ⇒ 本文件必须报红。
"""

from __future__ import annotations

import asyncio
import os
import sys
import time

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

import shepherd.plugins.platforms.flute.adapter as flute_adapter
from shepherd.plugins.platforms.flute.adapter import FluteAdapter

AGENT = "shepherd:muyangren"


class _StubWS:
    """桩连接：可当 `async for` 的源，也可当看门狗的体检对象。"""

    def __init__(self, frames=(), *, mode: str = "pong", ping_never_returns: bool = False):
        self._frames = list(frames)
        self.mode = mode
        self.ping_never_returns = ping_never_returns
        self.ping_count = 0
        self.closed: tuple | None = None
        self.sent: list = []

    # ── 帧源（`_connect_ws` 的 async for）──
    def __aiter__(self):
        return self

    async def __anext__(self):
        if not self._frames:
            raise StopAsyncIteration
        return self._frames.pop(0)

    async def send(self, payload):
        self.sent.append(payload)

    # ── 看门狗用到的两样 ──
    async def ping(self):
        self.ping_count += 1
        if self.mode == "error":
            raise RuntimeError("transport is gone")
        fut = asyncio.get_running_loop().create_future()
        if not self.ping_never_returns:
            fut.set_result(None)
        return fut

    async def close(self, code: int = 1000, reason: str = ""):
        self.closed = (code, reason)


class _StubConnect:
    """替身 ``websockets.connect`` —— async context manager。"""

    def __init__(self, ws):
        self._ws = ws

    def __call__(self, *a, **kw):
        return self

    async def __aenter__(self):
        return self._ws

    async def __aexit__(self, *exc):
        return False


class _LatchProbeWS(_StubWS):
    """帧源：**每投一帧之前**先把去重闩置位。

    这样「闩最终是 False」只可能来自**帧循环体**里那次复位 —— 连接建立时的复位
    发生在更早，会被本桩重新盖掉 ⇒ 断言不会被 connect 路径侥幸满足。
    """

    def __init__(self, owner, frames=()):
        super().__init__(frames)
        self._owner = owner

    async def __anext__(self):
        if not self._frames:
            raise StopAsyncIteration
        self._owner._ws_stale_warned = True
        return self._frames.pop(0)


def _adapter():
    a = FluteAdapter(endpoint="http://127.0.0.1:8999", agent_id=AGENT, flute_token="t")
    a._running = True
    return a


@pytest.fixture
def adapter():
    return _adapter()


def _fast(monkeypatch, *, interval=0.05, timeout=0.15, stale=90, enabled=True):
    monkeypatch.setattr(flute_adapter, "_WS_HEALTH_INTERVAL", interval)
    monkeypatch.setattr(flute_adapter, "_WS_HEALTH_TIMEOUT", timeout)
    monkeypatch.setattr(flute_adapter, "_WS_HEALTH_STALE", stale)
    monkeypatch.setattr(flute_adapter, "_WS_HEALTH_CHECK", enabled)


# ── 正题：等不到 pong ⇒ 判失联 ⇒ 主动断开（= 会触发重连）────────────────


async def test_no_pong_is_judged_offline_and_connection_closed(adapter, monkeypatch, capsys):
    _fast(monkeypatch)
    ws = _StubWS(ping_never_returns=True)
    adapter._ws_conn = ws
    adapter._ws_last_rx = time.time() - 300  # 5 分钟没收到任何帧

    await asyncio.wait_for(asyncio.create_task(adapter._ws_health_watchdog(ws)), 5)

    out = capsys.readouterr().out
    assert "WS health check FAILED: no pong within" in out, out
    assert "判定失联，主动断开重连" in out, out
    assert ws.closed is not None, "判失联后必须主动断开（否则永远不会重连）"
    assert ws.closed[0] == 1011, ws.closed
    assert "inbound silent 300s" in out, "日志必须带上「已静默多久」——这是排查凭据"


async def test_ping_exception_is_also_judged_offline(adapter, monkeypatch, capsys):
    """发 ping 本身就报错（传输层已坏）⇒ 同样判失联并断开。"""
    _fast(monkeypatch)
    ws = _StubWS(mode="error")
    adapter._ws_conn = ws
    adapter._ws_last_rx = 0.0

    await asyncio.wait_for(asyncio.create_task(adapter._ws_health_watchdog(ws)), 5)

    out = capsys.readouterr().out
    assert "WS health check ERROR: RuntimeError" in out, out
    assert ws.closed is not None and ws.closed[0] == 1011


# ── 反向：健康的连接不得被看门狗误杀 ─────────────────────────────────


async def test_healthy_connection_is_not_killed(adapter, monkeypatch, capsys):
    """pong 正常 ⇒ 不发 ERROR、不关连接（看门狗只做体检，不做手术）。"""
    _fast(monkeypatch)
    ws = _StubWS()
    adapter._ws_conn = ws
    adapter._ws_last_rx = time.time() - 300  # 5 分钟没收到帧 → 触发 stale WARN

    task = asyncio.create_task(adapter._ws_health_watchdog(ws))
    await asyncio.sleep(0.25)  # 让它跑几轮
    assert not task.done()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    out = capsys.readouterr().out
    assert ws.ping_count >= 1, "看门狗必须真的发心跳"
    assert ws.closed is None, "健康的连接不该被看门狗关掉"
    assert "FAILED" not in out, out
    # 收帧静默只告警：既不关连接，也要留下「可疑」的凭据
    assert "pong ok" in out and "no inbound frame for" in out, out


async def test_watchdog_exits_when_connection_replaced(adapter, monkeypatch):
    """连接换代（重连）后，旧看门狗必须自行退场 —— 否则会去关**新**连接。"""
    _fast(monkeypatch)
    old, new = _StubWS(), _StubWS()
    adapter._ws_conn = new  # 已经换成新连接
    await asyncio.wait_for(asyncio.create_task(adapter._ws_health_watchdog(old)), 5)
    assert old.ping_count == 0 and old.closed is None


# ── v4.7 F4b：同一段静默只报一次（噪声治理，不停体检）────────────────
#
# 事故：看门狗按「轮次」判据告警 ⇒ 每 `FLUTE_WS_HEALTH_INTERVAL`(20s) 一条，
# 实测 4 小时窗口里三个实例各刷 658 / 715 / 719 条（全队系统性、与重启无关）。
# 判据改成「状态」：一段静默只报一次，收到入站帧后复位。
# 反证：把 `_ws_stale_warned` 的判据去掉（回到每轮必打）⇒ 第一条用例必须报红。


async def test_stale_warn_is_emitted_once_per_silence_window(adapter, monkeypatch, capsys):
    """同一段静默里 WARN 只允许出现**一次**（≈15 轮检查 ⇒ 1 条，接线前 = 15 条）。"""
    _fast(monkeypatch, interval=0.02, timeout=0.5, stale=1)
    ws = _StubWS()
    adapter._ws_conn = ws
    adapter._ws_last_rx = time.time() - 300  # 一直没人给它发消息

    task = asyncio.create_task(adapter._ws_health_watchdog(ws))
    await asyncio.sleep(0.3)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    out = capsys.readouterr().out
    assert ws.ping_count >= 5, f"去重只该省掉日志，不该省掉体检：ping={ws.ping_count}"
    assert out.count("no inbound frame for") == 1, out
    assert ws.closed is None, "静默只告警 —— 不得升级成断连"


async def test_stale_warn_returns_after_the_next_silence_window(adapter, monkeypatch, capsys):
    """复位后，下一段静默要**再报一次** —— 「每段一次」，不是「一辈子一次」。"""
    _fast(monkeypatch, interval=0.02, timeout=0.5, stale=1)
    ws = _StubWS()
    adapter._ws_conn = ws

    for label in ("第一段静默", "入站帧复位后的第二段静默"):
        adapter._ws_last_rx = time.time() - 300  # 静默
        capsys.readouterr()                      # 本段只数本段
        task = asyncio.create_task(adapter._ws_health_watchdog(ws))
        await asyncio.sleep(0.15)                # ≈7 轮检查
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        out = capsys.readouterr().out
        assert out.count("no inbound frame for") == 1, f"{label}: {out}"
        adapter._note_inbound_frame()            # 入站帧 ⇒ 复位（生产同一支方法）


async def test_inbound_frame_resets_the_stale_warn_latch(monkeypatch):
    """帧循环体必须复位去重闩 —— 否则「只报一次」会退化成「永不报」。"""
    _fast(monkeypatch, interval=30)
    a = _adapter()
    ws = _LatchProbeWS(a, ['{"event": "connected", "data": {"agent_id": "%s"}}' % AGENT])
    monkeypatch.setattr(flute_adapter, "_ws_lib", type("L", (), {"connect": _StubConnect(ws)}))

    await a._connect_ws()

    assert a._ws_stale_warned is False, "收到入站帧必须复位静默告警去重闩"
    if a._ws_health_task is not None:  # 干净收尾，别留悬挂任务
        a._ws_health_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await a._ws_health_task


# ── D5：连接**被断开** ⇒ 退避后重连（重连判据覆盖「断连」，不只「连不上」）──


async def test_dropped_connection_is_reconnected_after_backoff(monkeypatch, capsys):
    """已建立的连接帧流结束（= 对端断开）⇒ 走完 断开 → 退避 → 重连 序列。

    与 `test_reconnect_backoff_curve_is_unchanged` 的区别：那条走 `_connect_ws`
    抛异常（**连不上**）的分支；本条用桩 WS 让**已建立**的连接断开，证明
    `_ws_loop` 的重连判据同样覆盖「断连」。

    D4 锚点关系：重连经由 `_connect_ws` ⇒ `_note_inbound_frame()`（复位静默去重闩、
    刷新收帧新鲜度）与协商态归位照旧；pong 超时 `code=1011` 由本文件
    `test_no_pong_is_judged_offline_and_connection_closed` 守门。
    """
    _fast(monkeypatch, enabled=False)          # 看门狗不参与，专测重连
    a = _adapter()
    opens = {"n": 0}
    delays: list[float] = []

    class _Lib:
        @staticmethod
        def connect(*args, **kwargs):
            opens["n"] += 1
            ws = _StubWS(['{"event": "connected", "data": {"agent_id": "%s"}}' % AGENT])

            class _Ctx:
                async def __aenter__(self_inner):
                    return ws

                async def __aexit__(self_inner, *exc):
                    if opens["n"] >= 2:            # 第 2 条连接断开后收口，别真等第 3 次退避
                        a._running = False
                    else:
                        # 断连后置位：重连（新连接）必须复位它 —— 断言才咬得住重连路径
                        a._ws_stale_warned = True
                    return False

            return _Ctx()

    async def _record_sleep(seconds):
        delays.append(seconds)
        return None

    monkeypatch.setattr(flute_adapter, "_ws_lib", _Lib)
    monkeypatch.setattr(flute_adapter.asyncio, "sleep", _record_sleep)

    await asyncio.wait_for(a._ws_loop(), 5)

    assert opens["n"] == 2, "连接被断开后必须重连（第二条连接）"
    assert len(delays) == 1, delays
    assert 3.0 <= delays[0] < 5.0, f"重连退避必须落在 [3.0, 5.0)：{delays}"
    out = capsys.readouterr().out
    assert out.count("WS stream established") == 2, out
    assert "WS reconnecting in" in out, out
    assert a._ws_stale_warned is False, "重连（新连接）必须复位静默告警去重闩"
    assert a._negotiation_state == flute_adapter.NEGOTIATED_UNKNOWN


# ── 接线：连上即起、开关可摘 ────────────────────────────────────────


async def test_connect_ws_starts_watchdog(monkeypatch):
    _fast(monkeypatch, interval=30)
    a = _adapter()
    ws = _StubWS(['{"event": "connected", "data": {"agent_id": "%s"}}' % AGENT])
    monkeypatch.setattr(flute_adapter, "_ws_lib", type("L", (), {"connect": _StubConnect(ws)}))

    await a._connect_ws()

    assert a._ws_health_task is not None, "连上后必须拉起看门狗"
    a._ws_health_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await a._ws_health_task


async def test_connect_ws_switch_off_does_not_start_watchdog(monkeypatch):
    """摘除开关：`FLUTE_WS_HEALTH_CHECK=0` ⇒ 回到接线前行为（不拉起看门狗）。"""
    _fast(monkeypatch, enabled=False)
    a = _adapter()
    ws = _StubWS(['{"event": "connected", "data": {"agent_id": "%s"}}' % AGENT])
    monkeypatch.setattr(flute_adapter, "_ws_lib", type("L", (), {"connect": _StubConnect(ws)}))

    await a._connect_ws()

    assert a._ws_health_task is None
    assert ws.ping_count == 0


async def test_health_knobs_are_configurable():
    """F3：心跳参数可配（默认值必须是「不得无故判死」的那一档）。"""
    assert flute_adapter._WS_PING_INTERVAL > 0
    assert flute_adapter._WS_PING_TIMEOUT >= 30, (
        f"客户端超时不得回到 20s（实测误判来源）：{flute_adapter._WS_PING_TIMEOUT}"
    )
