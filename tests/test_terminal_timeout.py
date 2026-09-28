"""terminal 工具的**时间预算** · Time budget for the ``terminal`` tool.

用户诉求原文：「我比较在意的是关于工具边界 30 秒的这件事情，因为不是牧羊人去尝试了，
我也不知道有这个东西」。

**看不见的边界**比"边界太短"更糟：既没法按它规划动作，也没法在它不够时做决策；
而超时那一刻**副作用已经发生**（改过的文件 / 发过的请求 / 重启过的服务都不回滚）。
实测代价：一条 46s 的重启脚本被写死的 30s 上限腰斩 ⇒ 调用方看不到跑到哪 ⇒ 只能重跑
⇒ 生产服务被重启了 6 次。

判据（与下面 6 条一一对应）：
1. 默认 180s / 上限 600s，且**模型可见**（工具描述 + schema 都写着）
2. 与环境解耦：``SHEPHERD_TERMINAL_TIMEOUT`` / ``SHEPHERD_TERMINAL_MAX_TIMEOUT`` 可调
3. 超上限 ⇒ **明确拒绝**（本条不执行），**不默默截断**
4. 超时 ⇒ **不丢已产生的输出**，并明说「超时 ≠ 没执行、副作用可能已发生」
5. 超时 ⇒ 杀**整个进程组**（孙进程不得残留 ⇒ 不留半执行）
6. 未知参数 ⇒ **执行前**说清楚（不再裸 ``TypeError``）
"""

from __future__ import annotations

import asyncio
import importlib
import os
import time

import pytest

from shepherd.tools import tool_limits
from shepherd.tools.registry import ToolRegistry

# 🔴 必须走 importlib：`from shepherd.tools import terminal` 拿到的是**注册表里的
#    工具项**（dict），不是模块 —— `tools/__init__.py` 把同名工具绑到了包属性上。
terminal = importlib.import_module("shepherd.tools.terminal")


# ── ① 边界必须可见 ──────────────────────────────────────────────────────────


def test_budget_is_visible_to_the_model() -> None:
    """默认值与上限必须出现在**模型看得见的地方**（描述 + schema）。"""
    desc = terminal.terminal["description"]
    assert "时间预算" in desc, "工具描述里没写时间预算 ⇒ 模型无法规划"
    assert tool_limits.TERMINAL_TIMEOUT_ENV in desc
    assert tool_limits.TERMINAL_MAX_TIMEOUT_ENV in desc
    assert "超时 ≠ 没执行" in desc, "必须点明『超时不代表没执行』（否则会盲重跑）"

    props = terminal.terminal["input_schema"]["properties"]
    assert "timeout" in props, "schema 里没有 timeout ⇒ 模型只能猜参数名"
    timeout_desc = props["timeout"]["description"]
    assert str(tool_limits.terminal_timeout_default()) in timeout_desc
    assert str(tool_limits.terminal_timeout_max()) in timeout_desc


# ── ② 可配 ─────────────────────────────────────────────────────────────────


def test_budget_is_configurable_by_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SHEPHERD_TERMINAL_TIMEOUT", "2")
    monkeypatch.setenv("SHEPHERD_TERMINAL_MAX_TIMEOUT", "7")
    assert tool_limits.terminal_timeout_default() == 2
    assert tool_limits.terminal_timeout_max() == 7


def test_env_garbage_falls_back_to_default(monkeypatch: pytest.MonkeyPatch) -> None:
    """非法 / 非正 ⇒ 退回默认值（不抛异常，也不静默变 0）。"""
    for bad in ("abc", "0", "-5", ""):
        monkeypatch.setenv("SHEPHERD_TERMINAL_TIMEOUT", bad)
        assert tool_limits.terminal_timeout_default() == tool_limits.TERMINAL_TIMEOUT_DEFAULT, bad


def test_ceiling_never_below_default(monkeypatch: pytest.MonkeyPatch) -> None:
    """上限小于默认值时按下限兜住 —— 否则"默认值自己就越界"。"""
    monkeypatch.setenv("SHEPHERD_TERMINAL_TIMEOUT", "60")
    monkeypatch.setenv("SHEPHERD_TERMINAL_MAX_TIMEOUT", "10")
    assert tool_limits.terminal_timeout_max() == 60


# ── ③ 超上限：拒绝，不截断 ──────────────────────────────────────────────────


def test_over_ceiling_is_refused() -> None:
    budget, refusal = terminal._resolve_timeout(tool_limits.terminal_timeout_max() + 1)
    assert budget == 0
    assert "上限" in refusal and "未执行" in refusal
    assert "后台" in refusal, "拒绝时要指路（后台跑 / 拆步），否则调用方下一步还是猜"


def test_over_ceiling_does_not_execute(tmp_path) -> None:
    """拒绝必须是**执行前**的 —— 不能先跑一半再说超预算。"""
    marker = tmp_path / "should_not_exist"
    result = asyncio.run(
        terminal._handler(
            f"touch {marker}", workdir=str(tmp_path), timeout=10**6
        )
    )
    assert "未执行" in result
    assert not marker.exists(), "超预算的命令仍然被执行了"


def test_bad_timeout_type_is_reported() -> None:
    budget, refusal = terminal._resolve_timeout("soon")  # type: ignore[arg-type]
    assert budget == 0
    assert "整数" in refusal


# ── ④ / ⑤ 超时：留输出、杀整组 ──────────────────────────────────────────────


def test_partial_output_survives_timeout(tmp_path) -> None:
    stdout, _stderr, _rc, timed_out = terminal._run_bounded(
        "echo before; sleep 5; echo after", str(tmp_path), 1
    )
    assert timed_out is True
    assert "before" in stdout, "超时前的输出被丢了 ⇒ 调用方看不到跑到哪，只能重跑"
    assert "after" not in stdout


def test_whole_process_group_is_killed(tmp_path) -> None:
    """`shell=True` 下脚本自己起的进程是**孙进程** —— 只杀 shell 会留下半执行残留。"""
    pidfile = tmp_path / "child.pid"
    _stdout, _stderr, _rc, timed_out = terminal._run_bounded(
        f"sleep 30 & echo $! > {pidfile}; sleep 30", str(tmp_path), 1
    )
    assert timed_out is True

    for _ in range(60):                       # 最多等 3s 让内核回收
        pid = int(pidfile.read_text().strip())
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        time.sleep(0.05)
    pytest.fail(f"孙进程 {pid} 在超时后仍然存活 —— 进程组没被杀干净")


def test_handler_marks_timeout_as_possible_side_effects(tmp_path) -> None:
    """工具输出必须自己说清：超时 ≠ 没执行，先看输出再决定要不要重来。"""
    result = asyncio.run(
        terminal._handler("echo 甲; sleep 5; echo 乙", workdir=str(tmp_path), timeout=1)
    )
    assert "⏱️" in result
    assert "副作用可能已经发生" in result
    assert "超时前已产生的输出" in result
    assert "甲" in result
    assert "乙" not in result


# ── ⑥ 未知参数：说清楚，别裸 TypeError ──────────────────────────────────────


def test_registry_rejects_unknown_param_with_guidance() -> None:
    registry = ToolRegistry()
    registry.register(terminal.terminal)

    result = asyncio.run(
        registry.execute("terminal", {"command": "echo hi", "timeoutt": 5})
    )

    assert "不支持这些参数" in result
    assert "timeoutt" in result
    assert "可用参数" in result and "timeout" in result, "要顺带告诉它正确的参数名"
    assert "未执行" in result
    assert "unexpected keyword argument" not in result, "不该再把裸 TypeError 丢给模型"


# ── 登记表是唯一真相 ────────────────────────────────────────────────────────


def test_search_caps_come_from_the_registry() -> None:
    """`search_tool` 的上限必须**引用**登记表，不能在本地再写一份字面量。"""
    from shepherd.tools import search_tool

    assert search_tool.MAX_OUTPUT_BYTES == tool_limits.SEARCH_MAX_OUTPUT_BYTES
    assert search_tool.MAX_LINE_LENGTH == tool_limits.SEARCH_MAX_LINE_LENGTH
    assert search_tool.DEFAULT_LIMIT == tool_limits.SEARCH_DEFAULT_LIMIT
    assert search_tool.MAX_RESULTS_TO_FETCH == tool_limits.SEARCH_MAX_RESULTS_TO_FETCH
    assert search_tool.DEFAULT_TIMEOUT_SECONDS == tool_limits.SEARCH_TIMEOUT_DEFAULT
    assert search_tool.MAX_TIMEOUT_SECONDS == tool_limits.SEARCH_TIMEOUT_MAX
