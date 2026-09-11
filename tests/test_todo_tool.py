"""todo_tool i18n 单测 · todo_tool i18n unit tests (docs/design/i18n.md).

覆盖 · Coverage:
- 用户可见输出走 locales（zh 纯中文 / en 纯英文，无双语混排）
- set_locale 切换语言后输出跟随变化
- 空列表 / 标题 / 汇总行全部走 locales
"""

from __future__ import annotations

import os
import re
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from src.shepherd.tools.todo_tool import (
    _handler as _todo_handler,
    set_locale as _todo_set_locale,
    todo_tool as _todo_tool,
)


# ── 语言切换辅助 · Locale-switch helper ──────────────────────

@pytest.fixture(autouse=True)
def _reset_locale():
    """每个测试前重置为 zh，结束后恢复默认（避免污染其他测试）· Reset locale per test."""
    _todo_set_locale("zh")
    yield
    _todo_set_locale("en")


@pytest.mark.asyncio
async def test_empty_list_zh_pure_chinese():
    """空列表：zh 纯中文，无英文混排."""
    _todo_set_locale("zh")
    out = await _todo_handler(todos=None)
    assert out == "📋 任务列表为空"
    assert not re.search(r"[A-Za-z]{2,}", out)


@pytest.mark.asyncio
async def test_empty_list_en_pure_english():
    """空列表：en 纯英文，无中文."""
    _todo_set_locale("en")
    out = await _todo_handler(todos=None)
    assert out == "📋 Task list is empty"
    assert not re.search(r"[\u4e00-\u9fff]", out)


@pytest.mark.asyncio
async def test_list_title_zh():
    """标题：zh 走 locales（todo.list_title）."""
    _todo_set_locale("zh")
    out = await _todo_handler(todos=[{"id": "1", "content": "写测试", "status": "pending"}])
    assert "📋 任务列表" in out
    assert "写测试" in out
    assert "📋 Task List" not in out


@pytest.mark.asyncio
async def test_list_title_en():
    """标题：en 走 locales（todo.list_title）."""
    _todo_set_locale("en")
    out = await _todo_handler(todos=[{"id": "1", "content": "write test", "status": "pending"}])
    assert "📋 Task List" in out
    assert "write test" in out
    assert "任务列表" not in out


@pytest.mark.asyncio
async def test_summary_zh_no_mixed_language():
    """汇总行：zh 纯中文计数，无中英混排（. 分隔）."""
    _todo_set_locale("zh")
    out = await _todo_handler(
        todos=[
            {"id": "1", "content": "a", "status": "pending"},
            {"id": "2", "content": "b", "status": "in_progress"},
            {"id": "3", "content": "c", "status": "completed"},
            {"id": "4", "content": "d", "status": "cancelled"},
        ]
    )
    assert "总计: 4" in out
    assert "待处理: 1" in out
    assert "进行中: 1" in out
    assert "已完成: 1" in out
    assert "已取消: 1" in out
    # 无 中文·英文 混排（· 分隔两边都是中文计数）
    assert " · " not in out


@pytest.mark.asyncio
async def test_summary_en_pure_english():
    """汇总行：en 纯英文计数."""
    _todo_set_locale("en")
    out = await _todo_handler(
        todos=[
            {"id": "1", "content": "a", "status": "pending"},
            {"id": "2", "content": "b", "status": "in_progress"},
            {"id": "3", "content": "c", "status": "completed"},
        ]
    )
    assert "Total: 3" in out
    assert "Pending: 1" in out
    assert "In Progress: 1" in out
    assert "Completed: 1" in out
    assert "Cancelled: 0" in out
    assert not re.search(r"[\u4e00-\u9fff]", out)


@pytest.mark.asyncio
async def test_set_locale_switches_language():
    """set_locale 切换语言：同一数据，zh → en 输出跟随."""
    todos = [{"id": "1", "content": "任务", "status": "completed"}]
    _todo_set_locale("zh")
    zh_out = await _todo_handler(todos=todos)
    _todo_set_locale("en")
    en_out = await _todo_handler(todos=todos)
    assert "任务列表" in zh_out
    assert "Task List" in en_out
    assert zh_out != en_out


def test_todo_tool_definition():
    """工具定义：name 为 todo，handler 可调用，description 保持双语（给 LLM 看）."""
    assert _todo_tool["name"] == "todo"
    assert callable(_todo_tool["handler"])
    desc = _todo_tool["description"]
    assert desc  # description 给 LLM 看，双语保留
