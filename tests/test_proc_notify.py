"""后台任务的**完成通知**与**事件限速**（设计 §5.2 纪律 2 与纪律 5）。

两张卡的分工：句柄层（``tests/test_process_tool.py``）管「起后台 / 有界读 /
真等 / 杀进程组 / 失效报错」；本卡管「**完成 / 失败看得见**」与「**通知不刷屏**」。

判据（与下面各节一一对应）：

  1. 任务结束 ⇒ **主动推一条**：成功 / 失败 + **退出码** + 尾部 —— 只推**一条**
     （``refresh`` 在 ``wait`` 里每 50ms 调一次，不挡就是通知洪水）
  2. 失败（rc≠0）/ 失联（``lost``）⇒ **必达**（critical）—— 失败不许静默
  3. 进程提前消失 ⇒ 同样通知（不是「悄悄从表里消失」）
  4. 句柄失效（读旧化身的句柄）⇒ 明确报错 **＋** 留一条痕迹
  5. 关键字命中通知**限速**：同一条 15s 内只报一次；累计到阈值 ⇒ 降级为
     「仅在结束时通知」。**高频命中场景下断言条数受控**（贴实际条数）
  6. ``sweep`` 主动推（不等下一次工具交互）；重复 sweep 不重复报
  7. 边界一处登记 + env 可配 + 非法退默认；未接线（无 sink）⇒ 回落 stderr 留痕
"""

from __future__ import annotations

import asyncio
import importlib
import os
import re
import signal
import time
from types import SimpleNamespace

import pytest

from shepherd.tools import proc_notify, proc_registry, tool_limits

# 🔴 必须走 importlib：包属性上绑的是**工具项**（dict），不是模块（与 terminal 同一坑）。
terminal = importlib.import_module("shepherd.tools.terminal")
process_tool = importlib.import_module("shepherd.tools.process_tool")

_HANDLE_RE = re.compile(r"proc_[0-9a-f]{8}")


# ── 隔离装置 · Test rig ─────────────────────────────────────────────────────


@pytest.fixture()
def rig(tmp_path, monkeypatch):
    """句柄目录 / 会话目录 / 审计库指向 tmp ＋ **捕获**全部通知。"""
    ws = tmp_path / "ws"
    ws.mkdir()
    monkeypatch.setenv("SHEPHERD_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("SHEPHERD_WORKSPACE", str(ws))
    monkeypatch.setenv("SHEPHERD_AUDIT_DB_PATH", str(tmp_path / "audit.db"))
    registry = proc_registry.ProcRegistry(proc_dir=tmp_path / "proc")
    proc_registry.set_registry(registry)

    sent: list[tuple[str, str, bool]] = []
    prev_sink = proc_notify.get_sink()
    proc_notify.set_sink(lambda kind, text, critical: sent.append((kind, text, critical)))
    proc_notify.reset_notifier()
    try:
        yield SimpleNamespace(ws=ws, registry=registry, sent=sent, tmp=tmp_path)
    finally:
        for record in registry.list_records():
            try:
                registry.kill(record.proc_id)
            except proc_registry.ProcHandleError:
                pass
        proc_registry.reset_registry()
        proc_notify.set_sink(prev_sink)
        proc_notify.reset_notifier()


def _bg(rig, command: str, **kwargs) -> str:
    return asyncio.run(
        terminal._handler(command, workdir=str(rig.ws), background=True, **kwargs)
    )


def _fg(rig, command: str, **kwargs) -> str:
    return asyncio.run(terminal._handler(command, workdir=str(rig.ws), **kwargs))


def _handle(text: str) -> str:
    match = _HANDLE_RE.search(text)
    assert match, f"输出里没有句柄：{text[:300]}"
    return match.group(0)


def _proc(action: str, **kwargs) -> str:
    return asyncio.run(process_tool._handler(action, **kwargs))


def _notifications(sent, kind: str) -> list[tuple[str, bool]]:
    return [(text, critical) for k, text, critical in sent if k == kind]


# ── 1. 完成即通知（只一条 · 带退出码与尾部）───────────────────────────────


def test_completion_is_announced_exactly_once_with_exit_code_and_tail(rig):
    handle = _handle(_bg(rig, "echo hello-tail; exit 0"))
    _proc("wait", proc_id=handle, timeout=10)
    _proc("wait", proc_id=handle, timeout=10)     # 再等一次 ⇒ 不许出第二条
    _proc("poll", proc_id=handle)

    finished = _notifications(rig.sent, proc_notify.KIND_FINISH)
    assert len(finished) == 1, f"完成通知应当只有一条，实际 {len(finished)} 条"
    text, critical = finished[0]
    assert handle in text
    assert "rc=0" in text, "完成通知必须带退出码"
    assert "hello-tail" in text, "完成通知必须带尾部输出（不然等于只说了「结束了」）"
    assert "✅" in text
    assert critical is False, "成功 = 工具消息组即可，不必走必达通道"


def test_failure_is_announced_through_the_must_deliver_path(rig):
    """失败 **不许静默** —— rc≠0 ⇒ critical（必达通道）。"""
    handle = _handle(_bg(rig, "echo boom >&2; exit 7"))
    _proc("wait", proc_id=handle, timeout=10)

    finished = _notifications(rig.sent, proc_notify.KIND_FINISH)
    assert len(finished) == 1
    text, critical = finished[0]
    assert critical is True, "失败必须走必达通道"
    assert "rc=7" in text and "❌" in text and "boom" in text


def test_unobservable_process_is_announced_instead_of_silently_dropped(rig):
    """进程提前消失（拿不到退出码）⇒ 同样通知（禁止静默）。"""
    handle = _handle(_bg(rig, "sleep 30"))
    record = rig.registry.get(handle)

    # 观测链断掉：本句柄再也看不到它（与 test_process_tool 同一手法）
    rig.registry._procs.pop(handle)
    os.kill(record.pid, signal.SIGKILL)
    os.waitpid(record.pid, 0)

    texts = rig.registry.sweep()
    assert len(texts) == 1, "进程消失必须留痕（不许静默丢弃）"
    assert "失联" in texts[0] and "退出码" in texts[0]

    finished = _notifications(rig.sent, proc_notify.KIND_FINISH)
    assert len(finished) == 1
    assert finished[0][1] is True, "失联同样走必达通道"
    assert rig.registry.sweep() == [], "通知只发一次（重复 sweep 不许重复报）"


def test_expired_handle_read_errors_and_leaves_a_trace(rig):
    """读旧化身的句柄：**明确报错**（不许「看起来还在跑」）＋ 留一条痕迹。"""
    handle = _handle(_bg(rig, "sleep 30"))

    # 模拟进程重启：换一个新化身（旧句柄只在磁盘上留痕）
    proc_registry.set_registry(proc_registry.ProcRegistry(proc_dir=rig.tmp / "proc"))
    out = _proc("poll", proc_id=handle)
    assert "已失效" in out, f"旧句柄必须明确报错：{out[:200]}"

    traces = _notifications(rig.sent, proc_notify.KIND_TRACE)
    assert traces, "读失效句柄必须留痕（不许只在返回值里说一句就完了）"
    assert handle in traces[0][0]


# ── 2. 事件限速（同一条 15s 一次 · 连续命中降级）──────────────────────────


def test_same_key_is_reported_at_most_once_per_cooldown():
    """同一条命中：冷却窗口内只报一次；窗口外可以再报（**限速 ≠ 没发生**）。"""
    clock = [1_000.0]
    notifier = proc_notify.Notifier(
        cooldown=15, degrade_after=1_000, clock=lambda: clock[0]
    )
    first = notifier.note_hit("proc_aaaa0001", "READY", "READY · step 1")
    assert first and "READY" in first

    suppressed = [notifier.note_hit("proc_aaaa0001", "READY", "READY · step 2") for _ in range(30)]
    assert all(x is None for x in suppressed), "冷却窗口内必须只报一次"

    clock[0] += 15.0
    again = notifier.note_hit("proc_aaaa0001", "READY", "READY · step 33")
    assert again, "冷却窗口过了就该再报（不是永久静音）"

    state = notifier.state("proc_aaaa0001", "READY")
    assert state.total == 32, "被限速的命中也要计数（限速是「不逐条报」，不是「没发生」）"
    assert state.suppressed == 30
    assert "30 条被限速" in notifier.summary("proc_aaaa0001")


def test_repeated_hits_degrade_to_end_only_notification():
    """累计到阈值 ⇒ 降级为「仅在结束时通知」，且降级通告**只发一次**。"""
    notifier = proc_notify.Notifier(cooldown=15, degrade_after=3, clock=lambda: 1_000.0)
    first = notifier.note_hit("proc_bbbb0002", "boom", "boom 1")
    second = notifier.note_hit("proc_bbbb0002", "boom", "boom 2")
    third = notifier.note_hit("proc_bbbb0002", "boom", "boom 3")
    rest = [notifier.note_hit("proc_bbbb0002", "boom", f"boom {i}") for i in range(4, 24)]

    assert first is not None
    assert second is None, "冷却窗口内不报"
    assert third is not None and "降级" in third, "到达阈值要发一次降级通告"
    assert all(x is None for x in rest), "降级后不再逐条打扰"
    assert notifier.state("proc_bbbb0002", "boom").degraded is True
    assert notifier.suppressed_total("proc_bbbb0002") == 22
    assert "已降级" in notifier.summary("proc_bbbb0002")


def test_high_frequency_hits_are_bounded_end_to_end(rig):
    """端到端：50 次同样命中 ⇒ 输出条数**受控**（贴实际条数）。"""
    command = "python3 -c \"import sys; sys.stdout.write('READY\\n' * 50)\""
    handle = _handle(_bg(rig, command, watch_patterns=["READY"]))
    _proc("wait", proc_id=handle, timeout=20)

    hits = _notifications(rig.sent, proc_notify.KIND_HIT)
    finished = _notifications(rig.sent, proc_notify.KIND_FINISH)

    # **实际条数**：1 条命中通知 + 1 条降级通告（不降级的话是 50 条）
    assert len(hits) <= 2, f"命中通知没被限速：{len(hits)} 条（应当 ≤ 2）"
    assert len(finished) == 1

    state = proc_notify.get_notifier().state(handle, "READY")
    assert state.total == 50, f"命中 50 行都该记账，实际 {state.total}"
    assert state.degraded is True
    summary_text = finished[0][0]
    assert "50 次" in summary_text, "完成通知必须如实汇总命中次数"
    assert "被限速" in summary_text, "完成通知必须如实汇总被限速条数（不许假装没发生）"


def test_watch_is_a_literal_substring_not_a_regex(rig):
    """关键字是**字面子串**：``a+b`` 不该被当成正则去匹配 ``ab``。"""
    handle = _handle(_bg(rig, "echo ab; echo a+b", watch_patterns=["a+b"]))
    _proc("wait", proc_id=handle, timeout=10)
    state = proc_notify.get_notifier().state(handle, "a+b")
    assert state.total == 1, f"字面匹配应当只命中 1 行，实际 {state.total}"


# ── 3. 主动推（sweep）─────────────────────────────────────────────────────


def test_sweep_pushes_the_completion_without_any_process_call(rig):
    """不等下一次工具交互 —— ``sweep`` 就是「主动推」那一半。"""
    handle = _handle(_bg(rig, "echo done-in-bg"))
    deadline = time.monotonic() + 8
    texts: list[str] = []
    while time.monotonic() < deadline and not texts:
        texts = rig.registry.sweep()
        time.sleep(0.05)
    assert texts, "sweep 没有主动推完成通知"
    assert handle in texts[0] and "done-in-bg" in texts[0]
    assert rig.registry.sweep() == [], "同一个任务不许推第二遍"


def test_sweep_failure_never_breaks_the_agent_loop(rig, monkeypatch):
    """通知层绝不是主通路的前提：sweep 炸了也只该「晚一轮」。"""
    from shepherd.core import loop as core_loop

    def _boom():
        raise RuntimeError("registry exploded")

    monkeypatch.setattr(rig.registry, "sweep", _boom)
    assert core_loop.sweep_background_notifications() == ""


# ── 4. 边界一处登记 + env 可配 + 未接线不静默 ─────────────────────────────


def test_notification_boundaries_are_env_configurable(rig, monkeypatch):
    monkeypatch.setenv("SHEPHERD_PROC_HIT_COOLDOWN", "3")
    monkeypatch.setenv("SHEPHERD_PROC_HIT_DEGRADE_AFTER", "9")
    monkeypatch.setenv("SHEPHERD_PROC_WATCH_MAX", "2")
    assert tool_limits.proc_hit_cooldown() == 3
    assert tool_limits.proc_hit_degrade_after() == 9
    assert tool_limits.proc_watch_max() == 2


def test_invalid_notification_boundaries_fall_back_to_defaults(rig, monkeypatch):
    for bad in ("abc", "0", "-5", "", "  "):
        monkeypatch.setenv("SHEPHERD_PROC_HIT_COOLDOWN", bad)
        assert tool_limits.proc_hit_cooldown() == tool_limits.PROC_HIT_COOLDOWN_DEFAULT, bad
        monkeypatch.setenv("SHEPHERD_PROC_HIT_DEGRADE_AFTER", bad)
        assert tool_limits.proc_hit_degrade_after() == tool_limits.PROC_HIT_DEGRADE_AFTER_DEFAULT, bad
        monkeypatch.setenv("SHEPHERD_PROC_WATCH_MAX", bad)
        assert tool_limits.proc_watch_max() == tool_limits.PROC_WATCH_MAX_DEFAULT, bad


def test_notification_without_a_sink_still_leaves_a_stderr_trace(capsys):
    """未接线（CLI / 单实例）⇒ 回落 stderr 一行 —— 留痕不依赖接线。"""
    previous = proc_notify.get_sink()
    proc_notify.set_sink(None)
    try:
        proc_notify.emit(proc_notify.KIND_FINISH, "boom", critical=True)
    finally:
        proc_notify.set_sink(previous)
    err = capsys.readouterr().err
    assert "[proc-notify]" in err and "boom" in err


def test_a_broken_sink_never_raises_out_of_the_tool_layer(capsys):
    """投递炸了也只留痕 —— 通知层不该成为工具面上的新故障点。"""
    previous = proc_notify.get_sink()

    def _boom(kind, text, critical):
        raise RuntimeError("delivery exploded")

    proc_notify.set_sink(_boom)
    try:
        proc_notify.emit(proc_notify.KIND_FINISH, "重要通知", critical=True)
    finally:
        proc_notify.set_sink(previous)
    err = capsys.readouterr().err
    assert "投递失败" in err and "重要通知" in err


# ── 5. 关键字清单的参数纪律（前台忽略 / 非法拒绝 / 超上限拒绝）────────────


def test_foreground_watch_is_ignored_and_says_so(rig):
    out = _fg(rig, "echo hi", watch_patterns=["READY"])
    assert "本次已忽略" in out, "前台没法「边跑边观察」⇒ 必须明说忽略"
    assert "hi" in out


def test_invalid_watch_list_is_refused_before_acting(rig):
    for bad in (123, {"READY": 1}, ["READY", ""], ["READY", 5]):
        out = _bg(rig, "echo should-not-run", watch_patterns=bad)
        assert "条未执行" in out, f"{bad!r} 应当被拒绝：{out[:200]}"
        assert "should-not-run" not in out
    assert proc_registry.get_registry().list_records() == []


def test_watch_over_the_cap_is_refused_with_the_ceiling_visible(rig, monkeypatch):
    monkeypatch.setenv("SHEPHERD_PROC_WATCH_MAX", "2")
    out = _bg(rig, "echo x", watch_patterns=["a", "b", "c"])
    assert "条未执行" in out
    assert "最多 2 条" in out, "拒绝文案必须给出上限（不然只知道自己错，不知道错在哪）"


def test_watch_dedupes_and_accepts_a_single_string(rig):
    out = _bg(rig, "echo x", watch_patterns=["READY", "READY"])
    handle = _handle(out)
    assert proc_registry.get_registry().get(handle).watch == ("READY",)
    out2 = _bg(rig, "echo y", watch_patterns="READY")
    assert proc_registry.get_registry().get(_handle(out2)).watch == ("READY",)


# ── 6. 边界必须可见（模型侧）─────────────────────────────────────────────


def test_schemas_expose_the_notification_boundaries():
    props = terminal.terminal["input_schema"]["properties"]
    assert "watch_patterns" in props
    desc = props["watch_patterns"]["description"]
    assert str(tool_limits.proc_hit_cooldown()) in desc
    assert str(tool_limits.proc_hit_degrade_after()) in desc
    assert str(tool_limits.proc_watch_max()) in desc

    pdesc = process_tool.process["description"]
    assert "主动推一条" in pdesc, "完成通知必须对模型可见（不然它会去 sleep / 轮询）"
    assert str(tool_limits.proc_hit_degrade_after()) in pdesc


def test_terminal_background_output_promises_the_notification(rig):
    out = _bg(rig, "echo x", watch_patterns=["READY"])
    assert "主动推一条" in out
    assert "限速" in out
