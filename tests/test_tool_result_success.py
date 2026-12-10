"""工具失败识别回归 · #15 (ToolCallRecord.success must not lie).

病根（#15 评审 §2.3）：``ToolCallRecord.success`` 原本只看 handler 有没有**抛异常**，
而工具契约是「返回字符串」——判不了就记成功。后果：审计与「本轮工具摘要」分不清
失败与成功，``PostLoopGuard`` 的调用轨迹被污染，``tool_call_records`` 里
``success=True`` 不再等于「做成了」。

本文件的三种失败形态都是**真的跑一遍工具**（不是喂假字符串）：

1. ``read_file`` — 文件不存在；
2. ``terminal`` — 命令非零退出（它**不**返回 ``Error:`` 串，只把退出码追加成最后一行）；
3. ``write_signal`` — 后端未初始化。

外加两条防误报的正面用例：成功调用仍记成功；正文里出现 ``Error:`` 的合法输出
（日志、grep 结果）**不**算失败。
"""

from __future__ import annotations

import pytest

from shepherd.tools import read_file, terminal, write_signal as write_signal_tool
from shepherd.tools.registry import ToolRegistry, detect_failure_text
from shepherd.tools.write_signal import set_backend


@pytest.fixture
def registry(tmp_path, monkeypatch):
    """真工具、真注册表、工作区钉在临时目录（不碰仓库、不碰生产库）。"""
    monkeypatch.setenv("SHEPHERD_WORKSPACE", str(tmp_path))
    reg = ToolRegistry()
    reg.register(read_file)
    reg.register(terminal)
    reg.register(write_signal_tool)
    yield reg
    set_backend(None, "")


def _last(reg: ToolRegistry):
    return reg.get_tool_call_records()[-1]


# ══════════════════════════════════════════════════════════════════════
# 一、三种失败形态：工具没抛异常，但结果必须记成失败
# ══════════════════════════════════════════════════════════════════════


async def test_read_file_missing_file_is_recorded_as_failure(registry):
    """``read_file`` 的「文件不存在」⇒ ``success=False`` + error 摘要。"""
    out = await registry.execute("read_file", {"path": "/definitely/not/here.txt"})

    assert out.startswith("Error:"), out
    record = _last(registry)
    assert record.success is False, "文件不存在被记成了成功（#15 §2.3）"
    assert "file not found" in record.error
    assert record.result == out


async def test_terminal_nonzero_exit_is_recorded_as_failure(registry):
    """``terminal`` 命令非零退出 ⇒ ``success=False``。

    这个工具**不**返回 ``Error:`` 前缀，只把 ``[exit code: N]`` 追加到最后一行 ——
    所以只认 ``Error`` 前缀的修法会漏掉它。
    """
    out = await registry.execute("terminal", {"command": "exit 3"})

    assert "[exit code: 3]" in out
    record = _last(registry)
    assert record.success is False, "命令失败被记成了成功"
    assert "3" in record.error


async def test_terminal_success_stays_success(registry):
    """成功命令照旧记成功（不是「一律记失败」的反向骗人）。"""
    out = await registry.execute("terminal", {"command": "echo ok"})
    record = _last(registry)

    assert "ok" in out
    assert record.success is True
    assert record.error == ""


async def test_write_signal_without_backend_is_recorded_as_failure(registry):
    """``write_signal`` 后端未初始化 ⇒ ``success=False``（本卡的核心病灶）。"""
    set_backend(None, "")
    out = await registry.execute(
        "write_signal", {"signal_type": "knock", "summary": "未绑定"}
    )

    assert out.startswith("Error:")
    record = _last(registry)
    assert record.success is False
    assert "backend not initialized" in record.error


# ══════════════════════════════════════════════════════════════════════
# 二、防误报：失败签名只在首/末行算数
# ══════════════════════════════════════════════════════════════════════


def test_error_word_inside_output_body_is_not_a_failure():
    """正文里出现 ``Error:``（日志 / grep 结果）不算失败 —— 只认首行。"""
    assert detect_failure_text("line1\nError: just log text\nline3") == ""


def test_zero_exit_code_marker_is_not_a_failure():
    """``[exit code: 0]`` 不是失败签名。"""
    assert detect_failure_text("done\n[exit code: 0]") == ""


def test_non_string_result_is_not_judged_by_text():
    """结构化返回值不参与字符串嗅探（留给后续 ToolResult 契约）。"""
    assert detect_failure_text({"ok": False}) == ""
    assert detect_failure_text(None) == ""


def test_empty_output_is_not_a_failure():
    assert detect_failure_text("") == ""
    assert detect_failure_text("   \n\n") == ""


async def test_successful_tool_with_error_text_in_body_stays_success(registry, tmp_path):
    """真实工具链上的防误报：命令把 ``Error:`` 打在**正文**里，仍记成功。"""
    out = await registry.execute(
        "terminal", {"command": "printf 'line1\\nError: this is just log text\\n'; true"}
    )
    record = _last(registry)

    assert "Error: this is just log text" in out
    assert record.success is True, f"正文里的 Error 被误判成失败：{record.error!r}"


async def test_command_output_starting_with_error_word_is_conservatively_failed(registry):
    """**已知取舍**：命令输出**首行**就是 ``Error: ...`` 时，会被记成失败。

    字符串嗅探无法区分「工具自述失败」与「命令恰好打印了以 Error: 开头的一行」。
    这里选择**保守方向**：宁可把一次成功标成失败（审计里看得见、不会产生假 ✅），
    也不能把失败标成成功（那正是 #15 要修的病）。
    结构性解法是把 handler 返回值换成 ``ToolResult(ok, content, error)`` ——
    那时这条用例应当改成「成功 + 正文以 Error: 开头」。
    """
    out = await registry.execute(
        "terminal", {"command": "printf 'Error: this is just log text\\n'; true"}
    )
    record = _last(registry)

    assert out.startswith("Error: this is just log text")
    assert record.success is False, "过渡期取保守方向；结构化 ToolResult 落地后改掉"
