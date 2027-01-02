"""配置事实表是构建产物 · ``scripts/gen-config-table.py`` ↔ ``configuration-facts.md``.

三条纪律（``docs/design/configuration.md`` §2.1）：

1. **重新生成必须零 diff** —— 表与代码不同步就是红的（这里用「渲染结果 == 磁盘文件」等价）。
2. **schema 全量在表内** —— 一个键都不能漏（漏掉 = 事实模型有了盲区）。
3. **死键段真实** —— 本版本确实没人读的键必须在死键段（``capabilities.toolsets`` /
   ``runtime.streaming``），已接线的压缩四键必须**不在**其中。
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

from shepherd.config_schema import CONFIG_SCHEMA

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "scripts" / "gen-config-table.py"
FACTS = REPO / "docs" / "design" / "configuration-facts.md"


@pytest.fixture(scope="module")
def generator():
    spec = importlib.util.spec_from_file_location("gen_config_table", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_generated_file_matches_code(generator):
    """等价于 CI 的「重新生成后 ``git diff --exit-code`` 为空」。"""
    assert FACTS.is_file(), "事实表不存在：跑 python3 scripts/gen-config-table.py"
    assert FACTS.read_text(encoding="utf-8") == generator.render()


def test_check_mode_passes(generator):
    assert generator.main(["--check"]) == 0


def test_every_schema_key_has_a_row(generator):
    text = generator.render()
    missing = [key for key in CONFIG_SCHEMA if f"| `{key}` |" not in text]
    assert not missing, f"事实表漏了这些键: {missing}"


def test_dead_section_lists_known_dead_keys(generator):
    text = generator.render()
    assert "## 死键（无消费者，改了不生效）" in text
    dead_section = text.split("## 死键（无消费者，改了不生效）", 1)[1].split("## 进程矩阵", 1)[0]
    for key in (
        "capabilities.toolsets",
        "runtime.streaming",
        "security.tool_safety_level",
    ):
        assert f"`{key}`" in dead_section, key


def test_tool_visibility_keys_left_the_dead_section(generator):
    """可见性三键已接线（`_apply_tool_visibility`）⇒ 必须离开死键段。"""
    text = generator.render()
    dead_section = text.split("## 死键（无消费者，改了不生效）", 1)[1].split("## 进程矩阵", 1)[0]
    for key in (
        "capabilities.disabled_tools",
        "capabilities.enabled_tools",
        "capabilities.allowed_tools",
    ):
        assert f"`{key}`" not in dead_section, key


def test_compression_keys_left_the_dead_section(generator):
    """已接线的压缩键必须**离开**死键段（事实表不能说谎）."""
    text = generator.render()
    dead_section = text.split("## 死键（无消费者，改了不生效）", 1)[1].split("## 进程矩阵", 1)[0]
    for key in (
        "context.compression.enabled",
        "context.compression.preserve_reasoning_history",
        "context.compression.threshold",
        "context.compression.protect_last_n",
    ):
        assert f"`{key}`" not in dead_section, key


def test_retired_target_ratio_is_listed_in_dead_section(generator):
    """``target_ratio`` 已退役（#616）：无消费者 ⇒ 必须**留在**死键段且注明已退役."""
    text = generator.render()
    dead_section = text.split("## 死键（无消费者，改了不生效）", 1)[1].split("## 进程矩阵", 1)[0]
    assert "`context.compression.target_ratio`" in dead_section
    assert "已退役" in dead_section


def test_consumers_are_files_with_lines(generator):
    """消费者列必须是 ``文件:行``（扫描得出），不是模块名或手写描述。"""
    text = generator.render()
    assert "src/shepherd/gateway/run_feishu.py:" in text
    assert "动态读取" in text  # 块级变量键的诚实标注
