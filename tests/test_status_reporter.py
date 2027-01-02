"""Unit tests for StatusReporter — multi-platform output with i18n.

Coverage targets:
- LocaleManager: zh/en loading, fallback, interpolation, env vars
- StatusReporter.create() factory: all 4 platforms
- CLIStatusReporter: enabled/disabled, color codes, emoji, stderr output
- FeishuStatusReporter: throttling, only error/response sent
- JournaldStatusReporter: JSON structure, priority mapping
- NullStatusReporter: all silence
- Backward-compatible aliases: .route(), .done(), .error()
- Legacy get_reporter()
"""

from __future__ import annotations

import ast
import inspect
import io
import json
import os
import re
import sys
import time
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from shepherd.gateway import status as status_module
from shepherd.gateway.adapter_base import (
    PlatformAdapter,
    SendResult,
    edit_limit_per_message,
    has_edit_capability,
)
from shepherd.gateway.feishu_adapter import FEISHU_EDIT_MAX_PER_MESSAGE, FeishuAdapter
from shepherd.gateway.delivery import (
    KIND_FRAMEWORK_EVENT,
    KIND_RESPONSE,
    KIND_TOOL_PROGRESS,
)
from shepherd.gateway.status import (
    StatusReporter,
    CLIStatusReporter,
    FeishuStatusReporter,
    JournaldStatusReporter,
    NullStatusReporter,
    LocaleManager,
    get_reporter,
    get_framework_event_sink,
    get_tool_group_break_sink,
    notify_tool_group_break,
    set_framework_event_sink,
    set_tool_group_break_sink,
    APPROVAL_TOOLS,
    TOOL_ICONS,
    TOOL_ACTION_ICONS,
)


# ═══════════════════════════════════════════════════════
# LocaleManager
# ═══════════════════════════════════════════════════════

class TestLocaleManager:

    def test_en_lookup(self):
        lm = LocaleManager("en")
        assert "Gateway" in lm.t("gateway.start", profile="test")

    def test_zh_lookup(self):
        lm = LocaleManager("zh")
        assert "网关" in lm.t("gateway.start", profile="test")

    def test_format_interpolation(self):
        lm = LocaleManager("en")
        result = lm.t("gateway.start", profile="myprofile")
        assert "myprofile" in result

    def test_fallback_to_key(self):
        lm = LocaleManager("en")
        assert lm.t("nonexistent.key.path") == "nonexistent.key.path"

    def test_partial_path_fallback(self):
        lm = LocaleManager("en")
        # gateway.start exists, but gateway.start.extra does not
        result = lm.t("gateway.start.extra")
        assert result == "gateway.start.extra"

    def test_env_var_language(self):
        with patch.dict(os.environ, {"SHEPHERD_LANGUAGE": "zh"}, clear=False):
            lm = LocaleManager()
            assert "网关" in lm.t("gateway.start", profile="test")

    def test_default_en_when_no_env(self):
        with patch.dict(os.environ, {}, clear=True):
            # Ensure env has no SHEPHERD_LANGUAGE
            if "SHEPHERD_LANGUAGE" in os.environ:
                del os.environ["SHEPHERD_LANGUAGE"]
            lm = LocaleManager()
            assert "Gateway" in lm.t("gateway.start", profile="test")

    def test_memory_keys(self):
        lm_zh = LocaleManager("zh")
        msg = lm_zh.t("memory.injected", user_count=3, agent_count=5)
        assert "3" in msg and "5" in msg
        assert "记忆" in msg

    def test_tool_keys(self):
        lm_en = LocaleManager("en")
        msg = lm_en.t("tool.called", label="web", arg="python")
        assert "web" in msg and "python" in msg

    def test_error_key(self):
        lm_en = LocaleManager("en")
        msg = lm_en.t("error.occurred", error="timeout")
        assert "timeout" in msg

    def test_response_key(self):
        lm_zh = LocaleManager("zh")
        msg = lm_zh.t("response.ready", chars=847)
        assert "847" in msg
        assert "字符" in msg


# ═══════════════════════════════════════════════════════
# Factory
# ═══════════════════════════════════════════════════════

class TestFactory:

    def test_create_cli(self):
        r = StatusReporter.create(platform="cli", locale="zh", enabled=False)
        assert isinstance(r, CLIStatusReporter)

    def test_create_feishu(self):
        mock_adapter = MagicMock()
        r = StatusReporter.create(platform="feishu", locale="en",
                                   adapter=mock_adapter, chat_id="oc_test")
        assert isinstance(r, FeishuStatusReporter)
        assert r.chat_id == "oc_test"

    def test_create_journald(self):
        r = StatusReporter.create(platform="journald", locale="en", enabled=False)
        assert isinstance(r, JournaldStatusReporter)

    def test_create_null(self):
        r = StatusReporter.create(platform="null", locale="zh")
        assert isinstance(r, NullStatusReporter)

    def test_create_unknown_raises(self):
        with pytest.raises(ValueError, match="Unknown platform"):
            StatusReporter.create(platform="slack")


# ═══════════════════════════════════════════════════════
# CLIStatusReporter
# ═══════════════════════════════════════════════════════

class TestCLIStatusReporter:

    @pytest.fixture
    def stream(self):
        return io.StringIO()

    @pytest.fixture
    def reporter(self, stream):
        return CLIStatusReporter("en", enabled=True, stream=stream)

    def test_enabled_output(self, reporter, stream):
        reporter.gateway_start("sheep")
        output = stream.getvalue()
        assert "Gateway" in output
        assert "sheep" in output

    def test_disabled_silent(self, stream):
        r = CLIStatusReporter("en", enabled=False, stream=stream)
        r.gateway_start("sheep")
        assert stream.getvalue() == ""

    def test_emoji_present(self, reporter, stream):
        reporter.gateway_start("sheep")
        assert "🔄" in stream.getvalue()

    def test_message_received(self, reporter, stream):
        reporter.message_received("Hello, how are you doing today?")
        output = stream.getvalue()
        assert "🔵" in output
        assert "Message received" in output

    def test_routing_to(self, reporter, stream):
        reporter.routing_to("profile-a, profile-b")
        output = stream.getvalue()
        assert "🔄" in output

    def test_error_occurred(self, reporter, stream):
        reporter.error_occurred("connection refused")
        output = stream.getvalue()
        assert "❌" in output
        assert "connection refused" in output

    def test_tool_called(self, reporter, stream):
        reporter.tool_called("web_search", {"query": "python"})
        output = stream.getvalue()
        assert "🔧" in output
        assert "web_search" in output  # en label = emoji + original tool name
        assert "python" in output  # arg preview

    def test_response_ready(self, reporter, stream):
        reporter.response_ready(chars=1024)
        output = stream.getvalue()
        assert "✅" in output

    def test_zh_output(self, stream):
        r = CLIStatusReporter("zh", enabled=True, stream=stream)
        r.gateway_start("test")
        assert "网关" in stream.getvalue()

    def test_backward_compat_route(self, reporter, stream):
        reporter.route("test-profile")
        assert "Routing to" in stream.getvalue()

    def test_backward_compat_done(self, reporter, stream):
        reporter.done(chars=500)
        assert "✅" in stream.getvalue()

    def test_backward_compat_error(self, reporter, stream):
        reporter.error("oops")
        assert "❌" in stream.getvalue()


# ═══════════════════════════════════════════════════════
# FeishuStatusReporter
# ═══════════════════════════════════════════════════════

class TestFeishuStatusReporter:

    @pytest.fixture
    def mock_adapter(self):
        adapter = MagicMock()
        adapter.send_text_sync = MagicMock()
        return adapter

    def test_sends_error(self, mock_adapter):
        r = FeishuStatusReporter("en", adapter=mock_adapter, chat_id="oc_test",
                                  throttle_sec=0)
        r.error_occurred("something broke")
        mock_adapter.send_text_sync.assert_called_once()

    def test_response_not_sent_by_default(self, mock_adapter):
        r = FeishuStatusReporter("en", adapter=mock_adapter, chat_id="oc_test",
                                  throttle_sec=0)
        r.response_ready(chars=100)
        # show_response_stats 硬编码为 False（飞书对话场景不显示字符数统计）
        mock_adapter.send_text_sync.assert_not_called()

    def test_does_not_send_info(self, mock_adapter):
        r = FeishuStatusReporter("en", adapter=mock_adapter, chat_id="oc_test",
                                  throttle_sec=0)
        r.message_received("hello")
        r.memory_injected(3, 5)
        r.context_ready(100, 128000)
        mock_adapter.send_text_sync.assert_not_called()

    def test_throttle(self, mock_adapter):
        r = FeishuStatusReporter("en", adapter=mock_adapter, chat_id="oc_test",
                                  throttle_sec=5.0)
        r.error_occurred("first error")
        r.error_occurred("second error")
        # Should only send once (within throttle window)
        assert mock_adapter.send_text_sync.call_count == 1

    def test_no_adapter_no_crash(self):
        r = FeishuStatusReporter("en", adapter=None, chat_id="oc_test")
        r.error_occurred("test")  # should not raise

    def test_no_chat_id_no_crash(self):
        mock = MagicMock()
        r = FeishuStatusReporter("en", adapter=mock, chat_id=None)
        r.error_occurred("test")  # should not raise

    def test_adapter_exception_silent(self, mock_adapter):
        mock_adapter.send_text_sync.side_effect = RuntimeError("network down")
        r = FeishuStatusReporter("en", adapter=mock_adapter, chat_id="oc_test",
                                  throttle_sec=0)
        r.error_occurred("test")  # should not raise


# ═══════════════════════════════════════════════════════
# JournaldStatusReporter
# ═══════════════════════════════════════════════════════

class TestJournaldStatusReporter:

    @pytest.fixture
    def stream(self):
        return io.StringIO()

    @pytest.fixture
    def reporter(self, stream):
        return JournaldStatusReporter("en", enabled=True, stream=stream)

    def test_json_output(self, reporter, stream):
        reporter.emit("info", "test message")
        output = stream.getvalue().strip()
        entry = json.loads(output)
        assert entry["MESSAGE"] == "test message"
        assert entry["LEVEL"] == "info"

    def test_priority_mapping(self, reporter, stream):
        reporter.emit("error", "critical issue")
        entry = json.loads(stream.getvalue().strip())
        assert entry["PRIORITY"] == "3"  # error = 3

    def test_warning_priority(self, reporter, stream):
        reporter.emit("warn", "heads up")
        entry = json.loads(stream.getvalue().strip())
        assert entry["PRIORITY"] == "4"  # warn = 4

    def test_module_field(self, reporter, stream):
        reporter.emit("info", "test", module="gateway.core")
        entry = json.loads(stream.getvalue().strip())
        assert entry["SHEPHERD_MODULE"] == "gateway.core"

    def test_disabled_silent(self, stream):
        r = JournaldStatusReporter("en", enabled=False, stream=stream)
        r.emit("info", "should not appear")
        assert stream.getvalue() == ""

    def test_convenience_methods_produce_json(self, reporter, stream):
        reporter.gateway_start("test")
        entry = json.loads(stream.getvalue().strip())
        assert "Gateway" in entry["MESSAGE"] or "test" in entry["MESSAGE"]


# ═══════════════════════════════════════════════════════
# NullStatusReporter
# ═══════════════════════════════════════════════════════

class TestNullStatusReporter:

    def test_all_silent(self):
        r = NullStatusReporter()
        # All convenience methods should be no-ops
        r.gateway_start("test")
        r.message_received("hello")
        r.routing_to("x")
        r.context_ready(100, 128000)
        r.memory_injected(3, 5)
        r.memory_extract(candidates=5, stored=3)
        r.memory_retrieval(10)
        r.tool_called("read_file")
        r.tool_done("read_file", elapsed_ms=42)
        r.response_ready(500)
        r.gate_extracted(3)
        r.error_occurred("boom")
        r.warning_issue("hmm")
        # No assertions needed — these must not raise

    def test_backward_compat_aliases_silent(self):
        r = NullStatusReporter()
        r.route("x")
        r.done(chars=100)
        r.error("oops")
        # must not raise


# ═══════════════════════════════════════════════════════
# Legacy get_reporter()
# ═══════════════════════════════════════════════════════

class TestLegacyGetReporter:

    def test_returns_cli_reporter(self):
        r = get_reporter(enabled=False)
        assert isinstance(r, CLIStatusReporter)

    def test_singleton_like(self):
        r1 = get_reporter(enabled=False)
        r2 = get_reporter(enabled=False)
        # Not truly a singleton (no instance tracking in new code)
        # but both should be CLIStatusReporter instances
        assert isinstance(r1, CLIStatusReporter)
        assert isinstance(r2, CLIStatusReporter)


# ═══════════════════════════════════════════════════════
# 状态输出优化（设计: docs/design/ack-and-status.md）
# force 绕节流 / action 模板 / story 中文化 / label 回退
# ═══════════════════════════════════════════════════════

class TestApprovalToolsConstant:

    def test_story_delete_in_approval_tools(self):
        assert "story_delete" in APPROVAL_TOOLS

    def test_approval_tools_are_frozenset(self):
        assert isinstance(APPROVAL_TOOLS, frozenset)


class TestForceBypassThrottle:

    @pytest.fixture(autouse=True)
    def _pin_txt_tool_display(self, monkeypatch):
        """本类断言 force 绕过节流后**直接发文本**；默认已改为 cot，显式钉住 txt。"""
        import shepherd.gateway.feishu_cot as fc

        monkeypatch.setattr(fc, "mode", lambda *a, **k: "txt")

    @pytest.fixture
    def mock_adapter(self):
        adapter = MagicMock()
        adapter.send_text_sync = MagicMock()
        return adapter

    def test_force_bypasses_throttle_window(self, mock_adapter):
        r = FeishuStatusReporter("en", adapter=mock_adapter, chat_id="oc_test",
                                  throttle_sec=60.0)
        # 首次发送刷新 _last_sent（窗口节流时间戳——仅「无编辑能力」形态用它）；
        # 窗口内的第二次会被丢弃；force=True 绕过节流
        r.emit("tool", "first")
        assert mock_adapter.send_text_sync.call_count == 1
        # force=True 绕过 60s 节流窗口直接发送
        r.emit("tool", "second", force=True)
        assert mock_adapter.send_text_sync.call_count == 2

    def test_within_window_dropped_without_force(self, mock_adapter):
        r = FeishuStatusReporter("en", adapter=mock_adapter, chat_id="oc_test",
                                  throttle_sec=60.0)
        r.emit("tool", "first")
        r.emit("tool", "second")
        assert mock_adapter.send_text_sync.call_count == 1

    def test_tool_called_force_propagates(self, mock_adapter):
        r = FeishuStatusReporter("zh", adapter=mock_adapter, chat_id="oc_test",
                                  throttle_sec=60.0)
        r.tool_called("terminal", {"command": "ls"})
        assert mock_adapter.send_text_sync.call_count == 1
        # 第二个普通工具在窗口内 → 被节流吞
        r.tool_called("terminal", {"command": "pwd"})
        assert mock_adapter.send_text_sync.call_count == 1
        # story_delete 命中 APPROVAL_TOOLS → force=True → 绕过节流
        r.tool_called("story_delete", {"story_id": "story-xxx"}, force=True)
        assert mock_adapter.send_text_sync.call_count == 2

    def test_tool_done_force_propagates(self, mock_adapter):
        # 审批工具 called+done 连续快速场景：done 也必须 force 绕过节流
        r = FeishuStatusReporter("zh", adapter=mock_adapter, chat_id="oc_test",
                                  throttle_sec=60.0)
        r.tool_called("story_delete", {"story_id": "story-xxx"}, force=True)
        assert mock_adapter.send_text_sync.call_count == 1
        # <5s 内 done 到达（窗口未过）→ 无 force 会被吞，有 force 必须可见
        r.tool_done("story_delete", {"story_id": "story-xxx"}, elapsed_ms=876, force=True)
        assert mock_adapter.send_text_sync.call_count == 2

    def test_tool_done_without_force_still_throttled(self, mock_adapter):
        # 对照组：普通工具 done 在窗口内仍被节流吞
        r = FeishuStatusReporter("zh", adapter=mock_adapter, chat_id="oc_test",
                                  throttle_sec=60.0)
        r.tool_called("terminal", {"command": "ls"})
        assert mock_adapter.send_text_sync.call_count == 1
        r.tool_done("terminal", {"command": "ls"}, elapsed_ms=100)  # 无 force
        assert mock_adapter.send_text_sync.call_count == 1

    def test_error_still_throttled_unless_force(self, mock_adapter):
        r = FeishuStatusReporter("en", adapter=mock_adapter, chat_id="oc_test",
                                  throttle_sec=60.0)
        r.error_occurred("first error")
        r.error_occurred("second error")
        assert mock_adapter.send_text_sync.call_count == 1
        r.error_occurred("forced error")  # via emit force
        r.emit("error", "forced", force=True)
        assert mock_adapter.send_text_sync.call_count == 2


class TestActionTemplate:

    @pytest.fixture
    def stream(self):
        return io.StringIO()

    def test_story_delete_zh_action_template(self, stream):
        r = CLIStatusReporter("zh", enabled=True, stream=stream)
        r.tool_called("story_delete", {"story_id": "story-xxx"}, force=True)
        out = stream.getvalue()
        assert "⏳ 需求" in out        # 审批工具：⏳ 前缀 + 无图标 label_plain
        assert "🗑️" not in out        # ⏳ 替代工具图标，符号一个就够
        assert "删除 story-xxx" in out  # action 模板用 args 格式化

    def test_story_delete_zh_done_shows_target(self, stream):
        r = CLIStatusReporter("zh", enabled=True, stream=stream)
        r.tool_done("story_delete", {"story_id": "story-xxx"}, elapsed_ms=8766, force=True)
        out = stream.getvalue()
        assert "✅ 需求" in out
        assert "🗑️" not in out        # done 也无工具图标，简洁一致
        assert "删除 story-xxx" in out
        assert "8766ms" not in out  # 耗时已移除

    def test_story_create_action_zh(self, stream):
        r = CLIStatusReporter("zh", enabled=True, stream=stream)
        r.tool_called("story", {"action": "create", "entity": "story", "title": "我的需求", "flow": "coding-flow"})
        out = stream.getvalue()
        assert "📋 需求" in out
        # story(action="create") 模板要 story_id，但创建场景没有 → 回退通用字段扫描显示 title
        assert "我的需求" in out

    def test_story_list_action_zh_shows_the_query_it_runs(self, stream):
        r = CLIStatusReporter("zh", enabled=True, stream=stream)
        r.tool_called("story", {"action": "list", "status": "open"})
        out = stream.getvalue()
        assert "📋 需求" in out
        # 动作模板带默认值占位符 ⇒ 渲染出**这次查询的对象**（不再是零信息的「查看列表」）
        assert "查看列表（open）" in out

    def test_story_flow_complete_en_action_template(self, stream):
        r = CLIStatusReporter("en", enabled=True, stream=stream)
        r.tool_called("story_flow", {"action": "complete", "story_id": "story-abc"})
        out = stream.getvalue()
        assert "complete" in out
        assert "complete story-abc" in out

    def test_action_template_missing_key_falls_back(self, stream):
        # story(action="view") 需要 story_id，args 缺 story_id → 回退通用逻辑不崩溃
        r = CLIStatusReporter("zh", enabled=True, stream=stream)
        r.tool_called("story", {"action": "view"})
        out = stream.getvalue()
        assert "👀 需求" in out

    def test_action_template_missing_key_with_generic_field(self, stream):
        # 模板需要 story_id 但 args 有 query → 回退显示 query
        r = CLIStatusReporter("zh", enabled=True, stream=stream)
        r.tool_called("story", {"action": "view", "query": "needle"})
        out = stream.getvalue()
        assert "needle" in out

    def test_story_action_zh_locale_keys_exist(self):
        lm = LocaleManager("zh")
        assert lm.t("tool.action.story_delete") == "删除 {story_id}"
        # 契约变更（设计 §2.8.3）：story(action="list") 模板由静态「查看列表」改为
        # 「带默认值占位符 + 相邻占位符片段组」，参数进入呈现。
        assert lm.t("tool.action.story.list") == "查看列表（{status:所有}{verbose:}）"
        assert lm.t("tool.action.story_flow.progress") == "进度 {story_id}: {summary}"
        assert lm.t("tool.action.story.create") == "创建 {title}"

    def test_story_action_en_locale_keys_exist(self):
        lm = LocaleManager("en")
        assert lm.t("tool.action.story_delete") == "delete {story_id}"
        assert lm.t("tool.action.story.list") == "list stories ({status:all}{verbose:})"
        assert lm.t("tool.action.story_flow.progress") == "progress {story_id}: {summary}"
        assert lm.t("tool.action.story.create") == "create {title}"

    def test_story_flow_progress_zh_action_template_with_summary(self, stream):
        # 进度摘要：LLM 写的一句话进度，信息量最大
        r = CLIStatusReporter("zh", enabled=True, stream=stream)
        r.tool_called(
            "story_flow",
            {"action": "progress", "story_id": "story-abc", "task_id": "task-1", "status": "in_progress",
             "summary": "正在处理接口联调"},
        )
        out = stream.getvalue()
        assert "🚦 需求流程" in out       # story_flow 是独立工具（自带 label 与图标）
        assert "进度 story-abc: 正在处理接口联调" in out

    def test_story_flow_progress_zh_empty_summary_no_crash(self, stream):
        # summary 默认 ""（可选参数）→ 显示「进度 story-xxx: 」不报错
        r = CLIStatusReporter("zh", enabled=True, stream=stream)
        r.tool_called(
            "story_flow",
            {"action": "progress", "story_id": "story-abc", "task_id": "task-1", "status": "in_progress", "summary": ""},
        )
        out = stream.getvalue()
        assert "进度 story-abc: " in out

    def test_story_flow_progress_zh_missing_summary_falls_back(self, stream):
        # LLM 没传 summary → 模板 KeyError → 回退通用字段扫描不崩溃
        r = CLIStatusReporter("zh", enabled=True, stream=stream)
        r.tool_called("story_flow", {"action": "progress", "story_id": "story-abc", "task_id": "task-1", "status": "done"})
        out = stream.getvalue()
        assert "🚦 需求流程" in out       # 缺参回落不崩溃（渲染出可判别的 task-1）

    def test_story_flow_progress_en_action_template_with_summary(self, stream):
        r = CLIStatusReporter("en", enabled=True, stream=stream)
        r.tool_called(
            "story_flow",
            {"action": "progress", "story_id": "story-abc", "task_id": "task-1", "status": "in_progress",
             "summary": "integrating APIs"},
        )
        out = stream.getvalue()
        assert "progress story-abc: integrating APIs" in out

    def test_story_create_action_zh_uses_title_template(self, stream):
        # story(action="create") 模板改为 title：创建 Story/Phase/Task 时都显示实体标题
        r = CLIStatusReporter("zh", enabled=True, stream=stream)
        r.tool_called("story", {"action": "create", "entity": "phase", "story_id": "story-abc", "title": "接口开发"})
        out = stream.getvalue()
        assert "创建 接口开发" in out


class TestToolMultiActionPreview:
    """db_query / skill 多语言补全：label + action 二级分支模板预览.

    - db_query: zh label「🗄️ 数据库」+ code 分支预览 "{db}.db · {查询对象}"
      → "🗄️ 数据库: audit.db · tool_audit"（sqlite_master 结构查询显示目标表名）
    - skill: 单工具五 action（view/list/create/patch/archive）按 args[action] 分支；
      **非查看类动作回落工具图标** 📚（动作图标是例外 —— 见 §5.2 口径）
    - 缺 name / 未知 action → 回退通用扫描不崩溃；story_* 一级模板行为不变
    """

    @pytest.fixture
    def stream(self):
        return io.StringIO()

    # ── db_query ──────────────────────────────────────────────

    def test_db_query_zh_label_and_table_preview(self, stream):
        r = CLIStatusReporter("zh", enabled=True, stream=stream)
        r.tool_called("db_query", {"db": "audit", "sql": "SELECT count(*) FROM tool_audit"})
        out = stream.getvalue()
        assert "🗄️ 数据库: audit.db · tool_audit" in out
        assert "db_query:" not in out   # 不再回退原始工具名
        assert "SELECT" not in out      # 预览只显示库名 + 查询对象，不贴 SQL

    def test_db_query_en_label_and_table_preview(self, stream):
        r = CLIStatusReporter("en", enabled=True, stream=stream)
        r.tool_called("db_query", {"db": "flow", "sql": "SELECT 1"})
        out = stream.getvalue()
        # SELECT 1 无 FROM → 回退：折叠 SQL 前 40 字符
        assert "🗄️ db_query: flow.db · SELECT 1" in out

    def test_db_query_zh_done_shows_db_and_target(self, stream):
        r = CLIStatusReporter("zh", enabled=True, stream=stream)
        r.tool_done("db_query", {"db": "memory", "sql": "SELECT * FROM process_executions"},
                    result="1 row")
        out = stream.getvalue()
        assert "🗄️ 数据库: memory.db · process_executions" in out
        assert "1 row" in out

    def test_db_query_zh_schema_query_shows_target_table(self, stream):
        # sqlite_master 结构查询 → 显示目标表名（schema 查询意图），而非 sqlite_master
        r = CLIStatusReporter("zh", enabled=True, stream=stream)
        r.tool_called(
            "db_query",
            {"db": "flow",
             "sql": "SELECT sql FROM sqlite_master WHERE type='table' AND name='process_executions'"},
        )
        out = stream.getvalue()
        assert "🗄️ 数据库: flow.db · process_executions" in out
        assert "sqlite_master" not in out

    def test_db_query_multitable_preview_takes_first_from(self, stream):
        # 多表 JOIN → 取第一个 FROM 主表
        r = CLIStatusReporter("zh", enabled=True, stream=stream)
        r.tool_called(
            "db_query",
            {"db": "audit",
             "sql": "SELECT * FROM tool_audit JOIN runtime_logs ON tool_audit.id = runtime_logs.id"},
        )
        out = stream.getvalue()
        assert "🗄️ 数据库: audit.db · tool_audit" in out
        assert "runtime_logs" not in out

    def test_db_query_long_sql_preview_truncated_to_60(self, stream):
        # 超长 SQL（无 FROM 时折叠 40 字符 + 前缀）总预览仍受 60 截断
        import re as _re

        long_sql = "SELECT id, name, status, created_at, updated_at, extra_column FROM table_with_a_really_long_name_abcdefghijklmnopqrstuvwxyz0123456789 WHERE id > 0"
        r = CLIStatusReporter("zh", enabled=True, stream=stream)
        r.tool_called("db_query", {"db": "audit", "sql": long_sql})
        line = stream.getvalue()
        line = _re.sub(r"\x1b\[[0-9;]*m", "", line)  # strip ANSI colors
        assert ".db · " in line
        preview = line.split(": ", 1)[1].strip()
        assert len(preview) <= 60
        assert preview.endswith("...")

    def test_db_query_without_sql_skips_sql_branch(self, stream):
        # 无 sql 参数 → 不触发 db_query 代码分支（走通用回退，不崩溃）
        r = CLIStatusReporter("zh", enabled=True, stream=stream)
        r.tool_called("db_query", {"db": "audit"})
        out = stream.getvalue()
        assert "🗄️ 数据库" in out
        assert ".db · " not in out

    # ── skill 五动作（查看类带动作图标 / 其余回落工具图标）─────

    def test_skill_zh_view(self, stream):
        r = CLIStatusReporter("zh", enabled=True, stream=stream)
        r.tool_called("skill", {"action": "view", "name": "my-skill"})
        assert "👀 技能: 查看 my-skill" in stream.getvalue()

    def test_skill_zh_list(self, stream):
        r = CLIStatusReporter("zh", enabled=True, stream=stream)
        r.tool_called("skill", {"action": "list"})
        assert "📋 技能: 查看列表" in stream.getvalue()

    def test_skill_zh_create(self, stream):
        r = CLIStatusReporter("zh", enabled=True, stream=stream)
        r.tool_called("skill", {"action": "create", "name": "my-skill",
                                "content": "很长的技能正文"})
        out = stream.getvalue()
        assert "📚 技能: 新建 my-skill" in out    # 非查看类 ⇒ 回落工具图标 📚
        assert "技能正文" not in out              # content 不贴进预览

    def test_skill_zh_patch(self, stream):
        r = CLIStatusReporter("zh", enabled=True, stream=stream)
        r.tool_called("skill", {"action": "patch", "name": "my-skill", "content": "x"})
        assert "📚 技能: 更新 my-skill" in stream.getvalue()

    def test_skill_zh_archive(self, stream):
        r = CLIStatusReporter("zh", enabled=True, stream=stream)
        r.tool_called("skill", {"action": "archive", "name": "old-skill", "content": "x"})
        assert "📚 技能: 归档 old-skill" in stream.getvalue()

    def test_skill_en_five_actions(self, stream):
        r = CLIStatusReporter("en", enabled=True, stream=stream)
        r.tool_called("skill", {"action": "view", "name": "my-skill"})
        r.tool_called("skill", {"action": "list"})
        r.tool_called("skill", {"action": "create", "name": "my-skill", "content": "x"})
        r.tool_called("skill", {"action": "patch", "name": "my-skill", "content": "x"})
        r.tool_called("skill", {"action": "archive", "name": "old-skill", "content": "x"})
        out = stream.getvalue()
        assert "👀 skill: view my-skill" in out
        assert "📋 skill: list skills" in out
        assert "📚 skill: create my-skill" in out
        assert "📚 skill: update my-skill" in out
        assert "📚 skill: archive old-skill" in out

    # ── 边界回退 ──────────────────────────────────────────────

    def test_skill_missing_name_no_crash(self, stream):
        # 分支模板缺 name（KeyError）→ 回退通用扫描不崩溃；图标回落工具图标
        r = CLIStatusReporter("zh", enabled=True, stream=stream)
        r.tool_called("skill", {"action": "create"})
        assert "📚 技能" in stream.getvalue()

    def test_skill_unknown_action_no_crash(self, stream):
        # 未知 action 无二级模板 → 回退通用扫描不崩溃（图标同样回落工具图标）
        r = CLIStatusReporter("zh", enabled=True, stream=stream)
        r.tool_called("skill", {"action": "demote", "name": "my-skill"})
        assert "📚 技能" in stream.getvalue()

    def test_no_action_arg_skips_branch_lookup(self, stream):
        # 无 action 参数 → 不查二级模板，走原逻辑（terminal 通用扫描）
        r = CLIStatusReporter("zh", enabled=True, stream=stream)
        r.tool_called("terminal", {"command": "ls -la"})
        out = stream.getvalue()
        assert "💻 终端: ls -la" in out

    def test_story_approval_unchanged_regression(self, stream):
        # 回归：story_* 一级模板 + 审批 force 行为不变
        r = CLIStatusReporter("zh", enabled=True, stream=stream)
        r.tool_called("story_delete", {"story_id": "story-xxx"}, force=True)
        out = stream.getvalue()
        assert "⏳ 需求: 删除 story-xxx" in out

    # ── locale keys ───────────────────────────────────────────

    def test_new_tool_label_keys_exist(self):
        lm_zh = LocaleManager("zh")
        lm_en = LocaleManager("en")
        assert lm_zh.t("tool.label.db_query") == "数据库"  # db
        assert lm_en.t("tool.label.db_query") == "db_query"
        assert lm_zh.t("tool.label.skill") == "技能"  # skill（单工具五动作）
        assert lm_en.t("tool.label.skill") == "skill"

    def test_icons_code_owned_language_independent(self):
        lm_zh = LocaleManager("zh")
        lm_en = LocaleManager("en")
        # Icons live in code (language-independent); locale labels are pure words.
        assert TOOL_ICONS["skill"] == "📚"                  # tool icon (books)
        assert TOOL_ICONS["db_query"] == "🗄️"        # tool icon (card index)
        assert TOOL_ICONS["read_file"] == "📖"              # tool icon (book)
        # 动作图标只登记「查看类」（view / list）—— 写类回落工具图标 📚
        assert TOOL_ACTION_ICONS["skill"] == {
            "view": "👀",       # action icon (eyes)
            "list": "📋",       # action icon (clipboard)
        }
        assert lm_zh.t("tool.label.skill") == "技能"
        assert lm_en.t("tool.label.skill") == "skill"
        assert lm_zh.t("tool.label.db_query") == "数据库"
        assert lm_en.t("tool.label.db_query") == "db_query"

    def test_multi_action_keys_exist(self):
        lm_zh = LocaleManager("zh")
        lm_en = LocaleManager("en")
        # db_query 的 arg 预览已由 status.py 代码分支生成（{db}.db · {查询对象}），
        # 不再使用 tool.action.db_query 模板 → locales 无该 key（code branch wins）
        # skill 动作模板自身不带图标（图标归 TOOL_ACTION_ICONS 所有）
        assert lm_zh.t("tool.action.skill.view") == "查看 {name}"
        assert lm_zh.t("tool.action.skill.list") == "查看列表"
        assert lm_zh.t("tool.action.skill.create") == "新建 {name}"
        assert lm_zh.t("tool.action.skill.patch") == "更新 {name}"
        assert lm_zh.t("tool.action.skill.archive") == "归档 {name}"
        assert lm_en.t("tool.action.skill.view") == "view {name}"
        assert lm_en.t("tool.action.skill.list") == "list skills"
        assert lm_en.t("tool.action.skill.create") == "create {name}"
        assert lm_en.t("tool.action.skill.patch") == "update {name}"
        assert lm_en.t("tool.action.skill.archive") == "archive {name}"


class TestToolDoneResultPreview:
    """tool_done result 预览：JSON 提取关键字段 + 普通文本截断."""

    @pytest.fixture
    def stream(self):
        return io.StringIO()

    def test_story_advance_done_advanced_shows_dest(self, stream):
        # advanced=True → 显示推进到的下一阶段标题
        r = CLIStatusReporter("zh", enabled=True, stream=stream)
        r.tool_done(
            "story_flow",
            {"action": "advance", "story_id": "story-abc"},
            elapsed_ms=123,
            result=json.dumps({
                "advanced": True,
                "from_phase": {"id": "ph-1", "title": "需求分析", "new_status": "done"},
                "to_phase": {"id": "ph-2", "title": "开发", "new_status": "in_progress"},
                "remaining_phases": 1,
            }, ensure_ascii=False),
        )
        out = stream.getvalue()
        assert "推进 story-abc" in out
        assert "→ 开发" in out

    def test_story_advance_done_rejected_shows_reason(self, stream):
        # rejected=True → 显示拒绝原因（门禁未过）
        r = CLIStatusReporter("zh", enabled=True, stream=stream)
        r.tool_done(
            "story_flow",
            {"action": "advance", "story_id": "story-abc"},
            elapsed_ms=123,
            result=json.dumps({
                "rejected": True,
                "reason": "Phase '开发' (ph-2) has incomplete tasks",
                "missing_tasks": ["task-1"],
            }, ensure_ascii=False),
        )
        out = stream.getvalue()
        assert "❌" in out
        assert "Phase '开发'" in out

    def test_story_advance_done_all_phases_done(self, stream):
        # advanced=False（所有阶段已完成）→ 显示 not advanced
        r = CLIStatusReporter("zh", enabled=True, stream=stream)
        r.tool_done(
            "story_flow",
            {"action": "advance", "story_id": "story-abc"},
            result=json.dumps({"advanced": False, "reason": "All phases are already done"}),
        )
        out = stream.getvalue()
        assert "❌ not advanced" in out

    def test_story_complete_done_completed_shows_title(self, stream):
        r = CLIStatusReporter("zh", enabled=True, stream=stream)
        r.tool_done(
            "story_flow",
            {"action": "complete", "story_id": "story-abc"},
            result=json.dumps({
                "completed": True, "story_id": "story-abc", "story_title": "牧笛升级",
                "status": "done",
            }, ensure_ascii=False),
        )
        out = stream.getvalue()
        assert "✓ 牧笛升级" in out

    def test_story_complete_done_rejected(self, stream):
        r = CLIStatusReporter("zh", enabled=True, stream=stream)
        r.tool_done(
            "story_flow",
            {"action": "complete", "story_id": "story-abc"},
            result=json.dumps({
                "rejected": True, "hard_reject": True,
                "reason": "Tasks without progress logs", "missing_items": ["task-9"],
            }, ensure_ascii=False),
        )
        out = stream.getvalue()
        assert "❌" in out
        assert "Tasks without progress logs" in out

    def test_story_flow_progress_done_checkpoint(self, stream):
        r = CLIStatusReporter("zh", enabled=True, stream=stream)
        r.tool_done(
            "story_flow",
            {"action": "progress", "story_id": "story-abc", "task_id": "task-1", "status": "in_progress", "summary": "正在联调"},
            result=json.dumps({"report_id": "r-1", "task_id": "task-1", "status": "in_progress",
                               "checkpoint_status": "passed", "task_current_status": "in_progress"}),
        )
        out = stream.getvalue()
        assert "✓ passed" in out

    def test_tool_done_json_error_preview(self, stream):
        # 任意工具返回 error → ⚠️ 前缀显示错误，不显示原始 JSON
        r = CLIStatusReporter("zh", enabled=True, stream=stream)
        r.tool_done(
            "story_flow",
            {"action": "progress", "story_id": "story-abc", "task_id": "task-1", "status": "done"},
            result=json.dumps({"error": "Task not found: task-1", "hint": "Use story(action='create') first"}),
        )
        out = stream.getvalue()
        assert "⚠️ Task not found: task-1" in out

    def test_tool_done_json_generic_status_field(self, stream):
        # 通用 JSON：无 story 专有字段 → 提取 status 字段
        r = CLIStatusReporter("zh", enabled=True, stream=stream)
        r.tool_done("story_delete", {"story_id": "story-abc"}, force=True,
                    result=json.dumps({"status": "deleted", "story_id": "story-abc"}, ensure_ascii=False))
        out = stream.getvalue()
        assert "deleted" in out

    def test_tool_done_json_compact_fallback(self, stream):
        # 无 status/success 等常见字段 → 截断 JSON
        r = CLIStatusReporter("zh", enabled=True, stream=stream)
        long_json = json.dumps({"some_odd_field": "x" * 60})
        r.tool_done("custom_tool", {"path": "/tmp/x"}, result=long_json)
        out = stream.getvalue()
        assert "{" in out
        assert "..." in out

    def test_tool_done_plain_text_truncated_30(self, stream):
        # 普通文本 >30 字符 → 截断 + …
        r = CLIStatusReporter("zh", enabled=True, stream=stream)
        long_text = "abcdefghijklmnopqrstuvwxyz0123456789"
        r.tool_done("terminal", {"command": "ls"}, result=long_text)
        out = stream.getvalue()
        assert long_text[:30] in out
        assert "…" in out
        assert long_text not in out  # 未截断的全文不应出现

    def test_tool_done_plain_text_short_no_ellipsis(self, stream):
        r = CLIStatusReporter("zh", enabled=True, stream=stream)
        r.tool_done("terminal", {"command": "ls"}, result="ok")
        out = stream.getvalue()
        assert "ok" in out
        assert "…" not in out

    def test_tool_done_empty_result_no_preview(self, stream):
        # 无 result → 与旧行为一致：不追加内容（消息以 action 模板结尾，无空格+预览）
        r = CLIStatusReporter("zh", enabled=True, stream=stream)
        r.tool_done("story_flow", {"action": "advance", "story_id": "story-abc"})
        out = stream.getvalue()
        assert "推进 story-abc" in out
        assert "推进 story-abc " not in out  # 无 result 时不追加 " 预览"

    def test_tool_done_unparseable_json_falls_back_to_truncation(self, stream):
        # 开头是 { 但不是合法 JSON → 按普通文本截断，不崩溃
        r = CLIStatusReporter("zh", enabled=True, stream=stream)
        r.tool_done("terminal", {"command": "cat x"}, result="{not really json")
        out = stream.getvalue()
        assert "{not really json" in out


class TestLabelFallback:

    @pytest.fixture
    def stream(self):
        return io.StringIO()

    def test_unknown_tool_falls_back_to_raw_name(self, stream):
        r = CLIStatusReporter("zh", enabled=True, stream=stream)
        r.tool_called("some_custom_tool", {"path": "/tmp/x"})
        out = stream.getvalue()
        assert "some_custom_tool" in out  # 无 label → 原始名
        assert "/tmp/x" in out            # 通用字段扫描仍工作

    def test_terminal_still_uses_existing_label(self, stream):
        r = CLIStatusReporter("zh", enabled=True, stream=stream)
        r.tool_called("terminal", {"command": "ls -la"})
        out = stream.getvalue()
        assert "💻 终端" in out
        assert "ls -la" in out

    def test_unknown_tool_done_no_crash(self, stream):
        r = CLIStatusReporter("zh", enabled=True, stream=stream)
        r.tool_done("some_custom_tool", {"path": "/tmp/x"}, elapsed_ms=100, result="ok")
        out = stream.getvalue()
        assert "some_custom_tool" in out
        assert "/tmp/x" in out
        assert "100ms" not in out  # 耗时已从模板移除

    def test_zh_called_template_no_hourglass_for_normal_tool(self, stream):
        r = CLIStatusReporter("zh", enabled=True, stream=stream)
        r.tool_called("terminal", {"command": "ls"})
        out = stream.getvalue()
        assert "⏳" not in out  # 普通工具不再带 ⏳（只有审批工具带）
        assert "💻 终端" in out  # 原 label 保留

    def test_zh_done_template_has_checkmark(self, stream):
        r = CLIStatusReporter("zh", enabled=True, stream=stream)
        r.tool_done("terminal", {"command": "ls"})
        out = stream.getvalue()
        assert "✅" in out  # done 模板 ✅ 前缀


class TestApprovalPlainLabel:

    """label_plain 简洁化：⏳ 仅审批工具 + 审批工具去图标。"""

    @pytest.fixture
    def stream(self):
        return io.StringIO()

    def test_normal_tool_called_no_hourglass(self, stream):
        # read_file → "📖 读取: xxx"，无 ⏳
        r = CLIStatusReporter("zh", enabled=True, stream=stream)
        r.tool_called("read_file", {"path": "foo.py"})
        out = stream.getvalue()
        assert "⏳" not in out
        assert "📖 读取" in out
        assert "foo.py" in out

    def test_approval_called_hourglass_plain_label(self, stream):
        # 审批工具 called → "⏳ 需求: 删除 story-xxx"，⏳ 替代图标
        r = CLIStatusReporter("zh", enabled=True, stream=stream)
        r.tool_called("story_delete", {"story_id": "story-xxx"}, force=True)
        out = stream.getvalue()
        assert "⏳ 需求: 删除 story-xxx" in out
        assert "🗑️" not in out
        assert "📋" not in out

    def test_approval_done_plain_label(self, stream):
        # 审批工具 done → "✅ 需求: 删除 story-xxx"，无图标
        r = CLIStatusReporter("zh", enabled=True, stream=stream)
        r.tool_done("story_delete", {"story_id": "story-xxx"}, elapsed_ms=500, force=True)
        out = stream.getvalue()
        assert "✅ 需求: 删除 story-xxx" in out
        assert "🗑️" not in out

    def test_approval_en_plain_label(self, stream):
        # en 审批工具 called → "⏳ delete: delete story-xxx"（en label 本身无图标）
        r = CLIStatusReporter("en", enabled=True, stream=stream)
        r.tool_called("story_delete", {"story_id": "story-xxx"}, force=True)
        out = stream.getvalue()
        assert "⏳ delete: delete story-xxx" in out

    def test_normal_tool_called_still_uses_icon_label(self, stream):
        # 普通工具（story 不在 APPROVAL_TOOLS）仍用带图标 label
        r = CLIStatusReporter("zh", enabled=True, stream=stream)
        r.tool_called("story", {"action": "create", "title": "我的需求"})
        out = stream.getvalue()
        assert "📋 需求" in out  # 原图标 label 保留
        assert "⏳" not in out

    def test_label_plain_unknown_tool_falls_back_to_raw_name(self, stream):
        # plain=True 但无 label_plain 也无 label → 原始名
        r = CLIStatusReporter("zh", enabled=True, stream=stream)
        r.tool_called("some_custom_tool", {"path": "/tmp/x"}, force=True)
        out = stream.getvalue()
        assert "⏳ some_custom_tool" in out
        assert "/tmp/x" in out

    def test_label_plain_missing_falls_back_to_word_no_icon(self, stream):
        # plain=True without a label_plain entry falls back to the pure word:
        # plain mode never adds an icon (approval template already has one).
        r = CLIStatusReporter("zh", enabled=True, stream=stream)
        r.tool_called("terminal", {"command": "ls"}, force=True)
        out = stream.getvalue()
        assert "⏳ 终端" in out
        assert "💻" not in out

    def test_zh_label_plain_keys_exist(self):
        lm = LocaleManager("zh")
        assert lm.t("tool.label_plain.story_delete") == "需求"
        assert lm.t("tool.label_plain.story_archive") == "归档需求"

    def test_en_label_plain_keys_exist(self):
        lm = LocaleManager("en")
        assert lm.t("tool.label_plain.story_delete") == "delete"
        assert lm.t("tool.label_plain.story_archive") == "archive"

    def test_called_approval_locale_keys_exist(self):
        lm_zh = LocaleManager("zh")
        lm_en = LocaleManager("en")
        assert "⏳" in lm_zh.t("tool.called_approval", label="需求", arg="删除 story-xxx")
        assert "⏳" in lm_en.t("tool.called_approval", label="delete", arg="delete story-xxx")
        assert "⏳" not in lm_zh.t("tool.called", label="读取", arg="foo")


class TestArgPreviewFriendlyList:
    """_arg_preview list/dict 参数友好化：不贴 Python repr。

    - list → N 项（tool.arg_list_count locale）
    - dict → 前 2 个 key=value
    - 标量 → 截断行为不变
    """

    @pytest.fixture
    def stream(self):
        return io.StringIO()

    def test_todo_zh_shows_count_not_repr(self, stream):
        r = CLIStatusReporter("zh", enabled=True, stream=stream)
        todos = [{"id": "test-range", "content": "编写测试"}, {"id": "t2", "content": "重构"}]
        r.tool_called("todo", {"todos": todos})
        out = stream.getvalue()
        assert "📋 待办: 2 项" in out
        assert "[{'id'" not in out   # 无 Python repr
        assert "test-range" not in out  # 不贴原始内容

    def test_todo_en_shows_count(self, stream):
        r = CLIStatusReporter("en", enabled=True, stream=stream)
        r.tool_called("todo", {"todos": [{"id": "a"}, {"id": "b"}, {"id": "c"}]})
        out = stream.getvalue()
        assert "todo: 3 items" in out

    def test_todo_empty_list(self, stream):
        r = CLIStatusReporter("zh", enabled=True, stream=stream)
        r.tool_called("todo", {"todos": []})
        out = stream.getvalue()
        assert "📋 待办: 0 项" in out

    def test_dict_preview_key_values(self, stream):
        r = CLIStatusReporter("zh", enabled=True, stream=stream)
        r.tool_called("some_tool", {"items": {"id": "abc", "content": "x"}})
        out = stream.getvalue()
        assert "some_tool: id=abc, content=x" in out

    def test_dict_nested_shows_ellipsis(self, stream):
        r = CLIStatusReporter("zh", enabled=True, stream=stream)
        r.tool_called("some_tool", {"items": {"todos": [1, 2], "id": "abc"}})
        out = stream.getvalue()
        assert "todos=..., id=abc" in out

    def test_dict_long_value_truncated(self, stream):
        r = CLIStatusReporter("zh", enabled=True, stream=stream)
        long_val = "x" * 50
        r.tool_called("some_tool", {"items": {"id": long_val}})
        out = stream.getvalue()
        assert long_val not in out
        assert "..." in out

    def test_string_preview_truncation_unchanged(self, stream):
        # 字符串参数截断行为保持不变（>60 字符才截断）
        r = CLIStatusReporter("zh", enabled=True, stream=stream)
        r.tool_called("read_file", {"path": "/x" * 31})  # 62 chars > 60
        out = stream.getvalue()
        assert "..." in out
        assert ("/x" * 31) not in out

    def test_arg_list_count_locale_keys_exist(self):
        lm_zh = LocaleManager("zh")
        lm_en = LocaleManager("en")
        assert lm_zh.t("tool.arg_list_count", n=3) == "3 项"
        assert lm_en.t("tool.arg_list_count", n=3) == "3 items"

    def test_todo_label_locale_keys_exist(self):
        lm_zh = LocaleManager("zh")
        lm_en = LocaleManager("en")
        assert lm_zh.t("tool.label.todo") == "待办"  # todo
        assert lm_en.t("tool.label.todo") == "todo"


# ═══════════════════════════════════════════════════════
# 后加工具的图标 / 标签补齐（PRD: tool-label-icons）
# Icons + labels for tools registered after the icon table was written
# ═══════════════════════════════════════════════════════

class TestNewToolIcons:
    """切片1：3 个后加工具的图标（真源 = 代码侧 ``TOOL_ICONS``）。"""

    NEW_ICONS = {
        "list_flute_agents": "🎵",
        "cron": "⏰",
        "write_signal": "📡",
    }

    def test_icons_registered(self):
        for tool, icon in self.NEW_ICONS.items():
            assert TOOL_ICONS.get(tool) == icon, f"{tool} 图标缺失或错误"

    def test_new_icons_are_not_shared_with_other_tools(self):
        # 图标重复 ⇒ 两行播报分不清是哪个工具（新图标应为首次使用）
        for tool, icon in self.NEW_ICONS.items():
            sharers = sorted(t for t, i in TOOL_ICONS.items() if i == icon and t != tool)
            assert sharers == [], f"{tool} 的图标 {icon} 与 {sharers} 重复"


class TestNewToolLabelsZhEn:
    """切片2：后加工具的中英词 + 动作模板 + 真实渲染行。"""

    @pytest.fixture
    def stream(self):
        return io.StringIO()

    def test_zh_label_and_action_keys(self):
        lm = LocaleManager("zh")
        assert lm.t("tool.label.list_flute_agents") == "牧笛"
        assert lm.t("tool.label.cron") == "定时"
        assert lm.t("tool.label.story") == "需求"
        assert lm.t("tool.label.write_signal") == "共享信号"
        assert lm.t("tool.action.list_flute_agents") == "查看智能体通讯录"
        assert lm.t("tool.action.write_signal") == "写入 {signal_type}"
        # 单工具多动作：二级模板按 args["action"] 分支
        # story 单工具六动作：owner 的查看 / 转让共用一行（转让目标作相邻片段追加）
        assert lm.t("tool.action.story.owner") == "查看归属 {story_id}{new_owner:}"
        cron_zh = {
            "list": "查看列表", "show": "查看 {job_id}", "create": "新建 {name}",
            "update": "更新 {job_id}", "enable": "启用 {job_id}",
            "disable": "停用 {job_id}", "remove": "移除 {job_id}",
        }
        for action, text in cron_zh.items():
            assert lm.t(f"tool.action.cron.{action}") == text

    def test_en_label_and_action_keys(self):
        lm = LocaleManager("en")
        # en 侧 label 沿用既有惯例：值 = 工具名字面量（便于对齐日志与工具名）
        assert lm.t("tool.label.list_flute_agents") == "list_flute_agents"
        assert lm.t("tool.label.cron") == "cron"
        assert lm.t("tool.label.story") == "story"
        assert lm.t("tool.label.write_signal") == "write_signal"
        assert lm.t("tool.action.list_flute_agents") == "list agents"
        assert lm.t("tool.action.write_signal") == "write {signal_type}"
        assert lm.t("tool.action.story.owner") == "view owner {story_id}{new_owner:}"
        assert lm.t("tool.action.cron.list") == "list jobs"
        assert lm.t("tool.action.cron.remove") == "remove {job_id}"

    def test_zh_line_list_flute_agents(self, stream):
        r = CLIStatusReporter("zh", enabled=True, stream=stream)
        r.tool_called("list_flute_agents", {"name": ""})
        assert "🎵 牧笛: 查看智能体通讯录" in stream.getvalue()

    def test_zh_line_write_signal(self, stream):
        r = CLIStatusReporter("zh", enabled=True, stream=stream)
        r.tool_called("write_signal", {"signal_type": "shared_memory", "summary": "s"})
        assert "📡 共享信号: 写入 shared_memory" in stream.getvalue()

    def test_zh_line_story_owner_both_actions(self, stream):
        """owner 的查看 / 转让共用一条动作模板（转让目标为相邻片段）。"""
        r = CLIStatusReporter("zh", enabled=True, stream=stream)
        r.tool_called("story", {"action": "owner", "owner_action": "view", "story_id": "story-abc"})
        r.tool_called("story", {"action": "owner", "owner_action": "transfer",
                                "story_id": "story-abc", "new_owner": "agent-x"})
        out = stream.getvalue()
        # 非查看类动作回落**工具图标** 📋（👑 随 story_owner 工具一并撤销）
        assert "📋 需求: 查看归属 story-abc" in out
        assert "📋 需求: 查看归属 story-abc · agent-x" in out

    def test_zh_cron_line_is_plain_tool_with_icon(self, stream):
        # 2026-09-27：cron 移出 APPROVAL_TOOLS ⇒ 走**普通工具**路径 ——
        # 带图标 label（⏰ 定时）、并入工具消息组、不发非 force 完成行。
        # 旧行为（⏳ + 无图标 label_plain + 自成一条消息 + ✅ 完成行）已废止。
        r = CLIStatusReporter("zh", enabled=True, stream=stream)
        r.tool_called("cron", {"action": "create", "name": "daily"})
        out = stream.getvalue()
        assert "⏰ 定时: 新建 daily" in out
        assert "⏳" not in out

    def test_zh_cron_not_approval_class(self):
        assert "cron" not in APPROVAL_TOOLS

    def test_zh_cron_digest_line_keeps_icon(self):
        r = CLIStatusReporter("zh", enabled=True, stream=io.StringIO())
        assert r.tool_digest_line("cron", {"action": "list"}) == "⏰ 定时: 查看列表"

    def test_en_line_list_flute_agents(self, stream):
        r = CLIStatusReporter("en", enabled=True, stream=stream)
        r.tool_called("list_flute_agents", {"name": ""})
        assert "🎵 list_flute_agents: list agents" in stream.getvalue()

    def test_en_line_write_signal(self, stream):
        r = CLIStatusReporter("en", enabled=True, stream=stream)
        r.tool_called("write_signal", {"signal_type": "deliverable", "summary": "s"})
        assert "📡 write_signal: write deliverable" in stream.getvalue()

    def test_static_action_template_renders_without_args(self, stream):
        """无参调用也要渲染静态动作模板（否则线上留悬空冒号「技能: 」）。

        静态模板 = 不含插值占位符的模板（「查看列表」一族）。无参调用在
        真实运行里很常见（模型不带任何参数调列表类工具）。
        """
        r = CLIStatusReporter("zh", enabled=True, stream=stream)
        r.tool_called("list_flute_agents", {})
        r.tool_called("skill", {"action": "list"})
        r.tool_called("project_list", {})
        out = stream.getvalue()
        assert "🎵 牧笛: 查看智能体通讯录" in out
        assert "📋 技能: 查看列表" in out
        assert "📁 项目: 查看列表" in out

    def test_locales_check_green(self):
        from shepherd.locales import check_locales_sync, check_no_mixed_language
        ok, report = check_locales_sync()
        assert ok, report
        ok2, report2 = check_no_mixed_language()
        assert ok2, report2


# ═══════════════════════════════════════════════════════
# 工具行的可判别性 · Tool-row discriminability（设计 §2.8.3）
# ═══════════════════════════════════════════════════════


class TestToolRowDiscriminability:
    """§2.8.3：同一工具的**不同调用必须渲染出不同文本**。

    起点样本 = 一次真实联调：同一会话连续 4 次 ``story(action="list")``（``status`` 分别
    ``open`` / ``in_progress``，后两次补 ``verbose=true``）。修前 4 次调用只产生
    **1 种**文本（``📋 需求 | 查看列表``）。完成行按 §2.8.2 ① 不发、结果预览按
    §2.8.2 ⑦ 已舍弃 ⇒ **调用行是人类唯一的判断依据**，「不显示参数」等于
    「不给判断依据」。
    """

    #: 真实参数组合（键序刻意打乱 —— 键序不参与呈现）
    SAMPLES = (
        ({"action": "list", "status": "open", "limit": 50}, "查看列表（open）"),
        ({"action": "list", "status": "in_progress", "limit": 50}, "查看列表（in_progress）"),
        ({"action": "list", "limit": 50, "status": "open", "verbose": True},
         "查看列表（open · 含完整标题）"),
        ({"action": "list", "limit": 50, "status": "in_progress", "verbose": True},
         "查看列表（in_progress · 含完整标题）"),
    )

    @staticmethod
    def _reporter(lang: str = "zh") -> CLIStatusReporter:
        return CLIStatusReporter(lang, enabled=False, stream=io.StringIO())

    @pytest.fixture
    def stream(self):
        return io.StringIO()

    def test_four_real_calls_produce_four_distinct_texts(self):
        """起点判据：4 组真实参数 ⇒ **4 种**文本（修前 1 种）。"""
        r = self._reporter()
        texts = [r._arg_preview("story", args) for args, _ in self.SAMPLES]
        assert len(set(texts)) == len(self.SAMPLES), texts

    @pytest.mark.parametrize("args,expected", SAMPLES)
    def test_each_sample_renders_its_own_text(self, args, expected):
        assert self._reporter()._arg_preview("story", args) == expected

    def test_tool_called_lines_are_distinguishable(self, stream):
        """端到端：人类真正看到的那 4 行调用行两两不同，且就是期望的 4 种。"""
        r = CLIStatusReporter("zh", enabled=True, stream=stream)
        for args, _ in self.SAMPLES:
            r.tool_called("story", args)
        rendered = re.findall(r"查看列表（[^）]*）", stream.getvalue())
        assert rendered == [expected for _, expected in self.SAMPLES]

    def test_digest_line_shares_the_same_discrimination(self):
        """摘要与进度行同一真源 ⇒ 判别力不能只在其中一处成立。"""
        r = self._reporter()
        digests = {r.tool_digest_line("story", args) for args, _ in self.SAMPLES}
        assert len(digests) == len(self.SAMPLES)

    def test_key_order_does_not_participate(self):
        """固定参数顺序：键序不参与呈现（含通用扫描的兜底分支）。"""
        r = self._reporter()
        assert (r._arg_preview("story", {"action": "list", "status": "open", "verbose": True})
                == r._arg_preview("story", {"action": "list", "verbose": True, "status": "open"}))
        assert (r._arg_preview("some_tool", {"bbb": "2", "aaa": "1"})
                == r._arg_preview("some_tool", {"aaa": "1", "bbb": "2"}))

    def test_value_equal_to_default_is_omitted(self):
        """默认值省略：``verbose=false`` 与不传同形，``true`` 才出现。"""
        r = self._reporter()
        absent = r._arg_preview("story", {"action": "list", "status": "open"})
        assert r._arg_preview("story", {"action": "list", "status": "open", "verbose": False}) == absent
        assert r._arg_preview("story", {"action": "list", "status": "open", "verbose": True}) != absent

    @pytest.mark.parametrize("args", [
        {"action": "list"},
        {"action": "list", "limit": 50},
        {"action": "list", "limit": 50, "order_dir": "asc"},
        {"action": "list", "status": ""},
    ])
    def test_missing_param_takes_template_default_never_zero_info(self, args):
        """``{status:所有}``：缺参/空值 ⇒ 默认值，**不得**回落成零信息文本。"""
        text = self._reporter()._arg_preview("story", args)
        assert text == "查看列表（所有）", (args, text)

    def test_en_template_discriminates_too(self):
        r = self._reporter("en")
        texts = {r._arg_preview("story", args) for args, _ in self.SAMPLES}
        assert len(texts) == len(self.SAMPLES), texts
        assert r._arg_preview("story", {"action": "list"}) == "list stories (all)"

    def test_rendered_text_stays_one_short_line(self):
        """反向约束：不铺原始 JSON、单行 ≤ 60 字（既有上限不变）。"""
        r = self._reporter()
        for args in [s[0] for s in self.SAMPLES] + [
            {"status": {"a": 1}},          # dict 取值 ⇒ 友好摘要，不是 Python repr
            {"status": "x" * 200},         # 超长 ⇒ 截断
        ]:
            text = r._arg_preview("story", args)
            assert len(text) <= 60, text
            for ch in ("{", "}", "[", "]", "'"):
                assert ch not in text, (args, text)

    def test_arg_label_probe_does_not_spam_missing_key_warnings(self, caplog):
        """语义标签是**可选**文案：未登记取值不得刷 missing key 告警。"""
        import logging

        with caplog.at_level(logging.WARNING):
            self._reporter()._arg_preview("story", {"action": "list", "status": "open"})
        assert not [r for r in caplog.records if "tool.arg_label" in str(r.message)]

    def test_arg_label_locale_keys_exist_zh_en(self):
        lm_zh, lm_en = LocaleManager("zh"), LocaleManager("en")
        assert lm_zh.t("tool.arg_label.story.verbose.true") == "含完整标题"
        assert lm_en.t("tool.arg_label.story.verbose.true") == "full titles"
        # 空标签 = 该取值即默认值 ⇒ 不显示（**登记为空**，不是缺键）
        for lm in (lm_zh, lm_en):
            assert lm.t_or_none("tool.arg_label.story.verbose.false") == ""
            assert lm.t_or_none("tool.arg_label.story.verbose.nope") is None

    def test_required_placeholder_still_falls_back(self):
        """不回归：``{key}``（必填）缺参仍回落通用字段扫描（story(action="view") 无 story_id）。"""
        r = self._reporter()
        assert r._arg_preview("story", {"action": "view"}) == ""
        assert r._arg_preview("story", {"action": "view", "query": "needle"}) == "needle"


# ═══════════════════════════════════════════════════════
# 进程工具的动作级文案与图标 · process action labels & icons
# 设计 docs/design/tool-system.md §5.2「文案与图标」
# ═══════════════════════════════════════════════════════


class TestProcessToolActionLabelsIcons:
    """§5.2：``process`` 五动作（list / poll / log / wait / kill）的中英文案 + 动作图标。

    起点（工具本体交付时）：只登记了**工具级**文案（``tool.label.process`` = 「进程」）
    与工具级图标 ⚙️ ⇒ 五个动作渲染成**同一行**（``⚙️ 进程``），人类分不出模型是在列
    进程、看日志还是杀进程。本类补齐动作级文案与图标，并把可判别性钉成判据。

    三条约定（§5.2）：
      1. list 类统一「查看列表」（既有裁定，**仅中文如此**；en 保留动词宾语风格）
      2. 动作词必须带对象 —— §2.8.3 硬规则：除静态 ``list`` 外都带 ``{proc_id}``
      3. 🔴 **动作图标是例外，默认显示工具图标**；只有「查看类」动作做特殊替换
         （查看 👀 / 列表 📋 —— 与既有工具**复用**，不按工具新造）。
         ``wait`` / ``kill`` **不登记** ⇒ 回落工具图标 ⚙️。
         （旧口径「意义不同就替换」太宽：图标无限膨胀 + 与文案符号撞车 ——
         ⏱️ 同时表示「等待」和「超时」；见 ``TOOL_ACTION_ICONS`` 上方注释。）
    """

    ACTIONS = ("list", "poll", "log", "wait", "kill")

    #: 动作级文案真源（zh）—— 带 ``{proc_id}`` 的动作必须真解析出句柄
    ZH = {
        "list": "查看列表",
        "poll": "查看状态 {proc_id}",
        "log": "查看日志 {proc_id}",
        "wait": "等待执行 {proc_id}",
        "kill": "强制关闭 {proc_id}",
    }
    #: 动作级文案真源（en）—— 与 ZH 同批登记，key 集合必须一致
    EN = {
        "list": "list processes",
        "poll": "check {proc_id}",
        "log": "log {proc_id}",
        "wait": "wait {proc_id}",
        "kill": "force-close {proc_id}",
    }
    #: 动作图标（代码侧真源 ``TOOL_ACTION_ICONS``；语言无关）
    #: **只登记查看类** —— ``wait`` / ``kill`` 不在表里，渲染回落工具图标 ⚙️
    ICONS = {"list": "📋", "poll": "👀", "log": "👀"}

    #: 未登记动作的回落图标 = 工具图标（§5.2：动作图标是例外）
    FALLBACK = "⚙️"

    @classmethod
    def _icon(cls, action: str) -> str:
        """「查看类登记的动作取动作图标，其余回落工具图标」—— 与 status.py 同口径。"""
        return cls.ICONS.get(action, cls.FALLBACK)

    @staticmethod
    def _args(action: str) -> dict:
        """真实参数形状：除静态 ``list`` 外都带 ``proc_id``（参数名就是 ``proc_id``）。"""
        if action == "list":
            return {"action": action}
        return {"action": action, "proc_id": "proc_ab12cd"}

    @pytest.fixture
    def stream(self):
        return io.StringIO()

    # ── 1. 文案键（中英同批 · key 集合一致）────────────────

    def test_zh_action_keys(self):
        lm = LocaleManager("zh")
        for action, text in self.ZH.items():
            assert lm.t(f"tool.action.process.{action}") == text

    def test_en_action_keys(self):
        lm = LocaleManager("en")
        for action, text in self.EN.items():
            assert lm.t(f"tool.action.process.{action}") == text

    def test_action_key_sets_identical_zh_en(self):
        """中英同批：key 集合必须完全一致（漏一边 ⇒ ``locales check`` 会红）。"""
        assert set(self.ZH) == set(self.EN) == set(self.ACTIONS)
        # 图标表**只登记查看类**：是 ACTIONS 的真子集，且恰好是 list / poll / log
        assert set(self.ICONS) == {"list", "poll", "log"} < set(self.ACTIONS)

    def test_tool_level_label_kept(self):
        """工具级文案与图标不动（动作级只是覆盖，不替换）。"""
        assert LocaleManager("zh").t("tool.label.process") == "进程"
        assert LocaleManager("en").t("tool.label.process") == "process"
        assert TOOL_ICONS["process"] == "⚙️"

    # ── 2. 动作图标 ───────────────────────────────────────

    def test_action_icons_registered(self):
        assert TOOL_ACTION_ICONS["process"] == self.ICONS

    def test_reused_icons_share_the_action_family(self):
        """查看类 👀 / 列表类 📋 与既有工具**复用**（既有裁定），不是按工具新造。

        合并 ``skill`` 之后 👀 的落脚点从 ``TOOL_ICONS["skill_view"]`` 变成
        ``TOOL_ACTION_ICONS["skill"]["view"]``（工具级图标让位给 📚）—— 同一族。
        """
        assert self.ICONS["poll"] == TOOL_ACTION_ICONS["skill"]["view"] == "👀"
        assert self.ICONS["log"] == TOOL_ACTION_ICONS["skill"]["view"] == "👀"
        assert self.ICONS["list"] == TOOL_ICONS["story"] == "📋"

    def test_non_view_actions_fall_back_to_tool_icon(self, stream):
        """🔴 「非查看类动作必须回落工具图标」判据（替换旧的 ``test_new_icons_are_free``）。

        旧判据（``log`` / ``wait`` / ``kill`` 各占一个**新造**空闲图标）正是
        「按动作新造图标」的口径，与新口径冲突 ⇒ 删。新判据双向钉：

        - 静态侧：``wait`` / ``kill`` **不在** ``TOOL_ACTION_ICONS["process"]`` 里
        - 渲染侧：两行都以**工具图标** ⚙️ 开头（不是各自的旧图标 📜/⏱️/🛑）
        """
        mapping = TOOL_ACTION_ICONS["process"]
        assert "wait" not in mapping and "kill" not in mapping
        assert set(mapping) == set(self.ICONS)

        r = CLIStatusReporter("zh", enabled=True, stream=stream)
        r.tool_called("process", {"action": "wait", "proc_id": "proc_ab12cd"})
        r.tool_called("process", {"action": "kill", "proc_id": "proc_ab12cd"})
        ansi = re.compile(r"\x1b\[[0-9;]*m")
        lines = [
            ansi.sub("", ln.split("🔧 ", 1)[1])
            for ln in stream.getvalue().splitlines()
        ]
        assert lines == [
            f"{self.FALLBACK} 进程: {self.ZH['wait'].replace(' {proc_id}', ' proc_ab12cd')}",
            f"{self.FALLBACK} 进程: {self.ZH['kill'].replace(' {proc_id}', ' proc_ab12cd')}",
        ], lines
        # 旧图标不得再出现（它们已从活动口径中移除）
        for stale in ("📜", "⏱️", "🛑"):
            assert stale not in stream.getvalue()

    # ── 3. 渲染行：五动作各渲染一行（zh / en 各一遍）──────

    def test_zh_five_actions_render_their_own_lines(self, stream):
        r = CLIStatusReporter("zh", enabled=True, stream=stream)
        for action in self.ACTIONS:
            r.tool_called("process", self._args(action))
        out = stream.getvalue()
        assert "📋 进程: 查看列表" in out
        assert "👀 进程: 查看状态 proc_ab12cd" in out
        assert "👀 进程: 查看日志 proc_ab12cd" in out
        # 非查看类 ⇒ 回落工具图标 ⚙️（不再是 ⏱️ / 🛑）
        assert "⚙️ 进程: 等待执行 proc_ab12cd" in out
        assert "⚙️ 进程: 强制关闭 proc_ab12cd" in out

    def test_en_five_actions_render_their_own_lines(self, stream):
        r = CLIStatusReporter("en", enabled=True, stream=stream)
        for action in self.ACTIONS:
            r.tool_called("process", self._args(action))
        out = stream.getvalue()
        assert "📋 process: list processes" in out
        assert "👀 process: check proc_ab12cd" in out
        assert "👀 process: log proc_ab12cd" in out
        assert "⚙️ process: wait proc_ab12cd" in out
        assert "⚙️ process: force-close proc_ab12cd" in out

    @pytest.mark.parametrize("lang", ["zh", "en"])
    def test_five_actions_are_pairwise_distinct(self, lang):
        """五个动作**两两不同**（修前：五动作同渲染成同一行「⚙️ 进程」）。"""
        r = CLIStatusReporter(lang, enabled=False, stream=io.StringIO())
        lines = [r.tool_digest_line("process", self._args(a)) for a in self.ACTIONS]
        assert len(set(lines)) == len(self.ACTIONS), lines

    def test_static_list_action_renders_without_extra_args(self, stream):
        """静态 ``list``：无额外参数也渲染出动作词（不留悬空冒号「进程: 」）。"""
        r = CLIStatusReporter("zh", enabled=True, stream=stream)
        r.tool_called("process", {"action": "list"})
        assert "⚙️ 进程:" not in stream.getvalue()
        assert "📋 进程: 查看列表" in stream.getvalue()

    # ── 4. 可判别性（§2.8.3 · 同一动作、不同 proc_id）──────

    def test_same_action_different_proc_id_renders_different_text(self, stream):
        """同一动作、不同 ``proc_id`` ⇒ **必须**渲染出不同文本（下面两条即真实渲染行）。

        否则两行播报分不清是哪个进程 —— 人类唯一判断依据就是调用行。
        """
        r = CLIStatusReporter("zh", enabled=True, stream=stream)
        r.tool_called("process", {"action": "poll", "proc_id": "proc_aaaaaa"})
        r.tool_called("process", {"action": "poll", "proc_id": "proc_bbbbbb"})
        ansi = re.compile(r"\x1b\[[0-9;]*m")
        lines = [ansi.sub("", ln.split("🔧 ", 1)[1]) for ln in stream.getvalue().splitlines()]
        assert len(lines) == 2, lines
        assert lines[0] != lines[1], lines
        assert lines[0] == "👀 进程: 查看状态 proc_aaaaaa", lines
        assert lines[1] == "👀 进程: 查看状态 proc_bbbbbb", lines

    @pytest.mark.parametrize("action", ["poll", "log", "wait", "kill"])
    def test_object_bearing_actions_carry_proc_id(self, action):
        """带对象的动作真解析出 ``{proc_id}``（占位符不能回落成零信息文本）。"""
        r = CLIStatusReporter("zh", enabled=False, stream=io.StringIO())
        text = r._arg_preview("process", {"action": action, "proc_id": "proc_deadbe"})
        assert "proc_deadbe" in text, (action, text)
        for ch in ("{", "}", "'", "[", "]"):
            assert ch not in text, (action, text)

    def test_digest_and_progress_share_one_source(self):
        """摘要行与进度行同一真源 ⇒ 判别力不能只在其中一处成立。"""
        r = CLIStatusReporter("zh", enabled=False, stream=io.StringIO())
        for action in self.ACTIONS:
            assert r.tool_digest_line("process", self._args(action)) == (
                f"{self._icon(action)} 进程: "
                + self.ZH[action].replace(" {proc_id}", " proc_ab12cd")
            )

    # ── 5. 门禁：locales check 绿（key 集合一致 + 禁止中英混排）──

    def test_locales_check_green(self):
        from shepherd.locales import check_locales_sync, check_no_mixed_language
        ok, report = check_locales_sync()
        assert ok, report
        ok2, report2 = check_no_mixed_language()
        assert ok2, report2


class TestToolLabelIconCoverage:
    """切片3：注册表全量覆盖守卫（防复发）+ 守卫自身必须「会咬人」。"""

    @staticmethod
    def _coverage_gaps(registry, icons, lm_zh, lm_en):
        """返回 (缺图标, 缺中文词, 缺英文词) 三个列表 · coverage gaps."""
        names = sorted(s["name"] for s in registry.get_schemas())
        missing_icon = [n for n in names if n not in icons]
        missing_zh = [n for n in names if lm_zh.t(f"tool.label.{n}") == f"tool.label.{n}"]
        missing_en = [n for n in names if lm_en.t(f"tool.label.{n}") == f"tool.label.{n}"]
        return missing_icon, missing_zh, missing_en

    def test_every_registered_tool_has_icon_and_label(self):
        from shepherd.core.loop import _build_registry
        registry = _build_registry()
        gaps = self._coverage_gaps(
            registry, TOOL_ICONS, LocaleManager("zh"), LocaleManager("en")
        )
        assert gaps == ([], [], []), (
            "工具注册表与图标/语言表脱节（新增工具必须同时补图标 + 中英词）："
            f"缺图标={gaps[0]} 缺中文={gaps[1]} 缺英文={gaps[2]}"
        )

    def test_guard_detects_missing_icon(self, monkeypatch):
        # 守卫必须「会咬人」：人为摘掉一个图标，必须能被检出
        from shepherd.core.loop import _build_registry
        monkeypatch.delitem(TOOL_ICONS, "cron")
        gaps = self._coverage_gaps(
            _build_registry(), TOOL_ICONS, LocaleManager("zh"), LocaleManager("en")
        )
        assert "cron" in gaps[0]

    def test_guard_detects_missing_label(self, monkeypatch):
        # 同上：人为让某个工具的中文词查不到（模拟「加了工具忘了加中文」）
        from shepherd.core.loop import _build_registry
        lm_zh = LocaleManager("zh")
        monkeypatch.setattr(
            lm_zh, "t", lambda key, **kw: key  # 所有 key 都查不到 → 全部回落 key 名
        )
        gaps = self._coverage_gaps(_build_registry(), TOOL_ICONS, lm_zh, LocaleManager("en"))
        assert "cron" in gaps[1] and "list_flute_agents" in gaps[1]


# ═══════════════════════════════════════════════════════
# 工具进度的消息形态：一条消息、内容演进 ＋ 分组 ＋ 降级
# 设计 docs/design/ack-and-status.md §2.8.2 ②③④⑤
# ═══════════════════════════════════════════════════════

class _EditableStub:
    """**有**编辑能力的适配器替身（类上覆写 ``edit_message`` ⇒ 能力探测为「有」）.

    两件事分开记，断言才不含糊：``sent`` = 逐条发出去的**新消息**；``edits`` =
    对既有消息的**就地编辑**。断言「条数」看 ``sent``，断言「内容演进」看 ``edits``。
    """

    def __init__(self, *, edit_ok: bool = True, reason: str = "", message_id: str = "om_stub"):
        self.sent: list[str] = []
        self.edits: list[tuple[str, str]] = []
        self.edit_msg_types: list[str] = []
        self.edit_ok = edit_ok
        self.last_edit_error = reason
        self.message_id = message_id
        self._seq = 0

    def send_text_sync(self, target: str, text: str, *, form: str = "text") -> SendResult:
        self._seq += 1
        self.sent.append(text)
        mid = f"{self.message_id}_{self._seq}" if self.message_id else ""
        return SendResult(success=True, message_id=mid)

    def edit_message(self, message_id: str, content: str, *, msg_type: str = "text") -> bool:
        self.edit_msg_types.append(msg_type)
        if not self.edit_ok:
            self.last_edit_error = self.last_edit_error or "edit rejected"
            return False
        self.edits.append((message_id, content))
        return True


class _PlainStub:
    """**无**编辑能力的适配器替身（不覆写 ``edit_message``）⇒ 逐条发形态."""

    def __init__(self):
        self.sent: list[str] = []

    def send_text_sync(self, target: str, text: str, *, form: str = "text") -> SendResult:
        self.sent.append(text)
        return SendResult(success=True, message_id=f"om_plain_{len(self.sent)}")


def _group_reporter(
    adapter, *, edit_interval_sec: float = 0.0, show_tools: bool = True,
    throttle_sec: float = 5.0,
) -> FeishuStatusReporter:
    """工具组报告器（``edit_interval_sec=0`` ⇒ 每次追加立即刷，断言可确定）."""
    return FeishuStatusReporter(
        "zh", adapter=adapter, chat_id="oc_demo",
        throttle_sec=throttle_sec, show_tools=show_tools,
        edit_interval_sec=edit_interval_sec,
    )


class TestToolGroupEvolution:
    """② 编辑累积：一条消息、内容演进."""

    def test_consecutive_tools_one_message_n_lines(self):
        """验收 3：连续 N 个工具 ⇒ **1 条消息、N 行**."""
        a = _EditableStub()
        r = _group_reporter(a)
        r.emit("tool", "line-1")
        r.emit("tool", "line-2")
        r.emit("tool", "line-3")
        assert a.sent == ["line-1"]
        assert len(a.edits) == 2
        assert a.edits[-1][1] == "line-1\nline-2\nline-3"

    def test_fast_tool_one_message(self):
        """验收 1：快工具（<5s）⇒ **1 条**（完成行不会另起一条消息）."""
        a = _EditableStub()
        r = _group_reporter(a)
        r.tool_called("terminal", {"command": "ls"})
        r.tool_done("terminal", {"command": "ls"}, elapsed_ms=120, result="ok")
        assert len(a.sent) == 1

    def test_slow_tool_one_message(self):
        """验收 2：慢工具（>5s ⇒ 节流窗口已过）⇒ 仍 **1 条**."""
        a = _EditableStub()
        r = _group_reporter(a, throttle_sec=0.0)
        r.tool_called("terminal", {"command": "sleep 30"})
        r.tool_done("terminal", {"command": "sleep 30"}, elapsed_ms=30100, result="ok")
        assert len(a.sent) == 1

    def test_group_message_handle_recorded(self):
        """组消息 id 是编辑的锚点 —— 后续编辑都打在**同一条**上."""
        a = _EditableStub()
        r = _group_reporter(a)
        r.emit("tool", "line-1")
        assert r._group_msg_id == "om_stub_1"
        r.emit("tool", "line-2")
        assert a.edits[0][0] == "om_stub_1"

    def test_no_handle_means_no_group(self):
        """拿不到消息句柄 ⇒ **不开组**（逐条发；绝不假装有东西可编辑）."""
        a = _EditableStub(message_id="")
        r = _group_reporter(a)
        r.emit("tool", "line-1")
        r.emit("tool", "line-2")
        assert a.sent == ["line-1", "line-2"]
        assert a.edits == []
        assert r._group_msg_id == ""

    def test_edit_throttle_keeps_content(self):
        """② 节流的是**编辑频率**、不是内容（窗口内只更新缓冲，一次接口都不打）."""
        a = _EditableStub()
        r = _group_reporter(a, edit_interval_sec=60.0)
        r.emit("tool", "line-1")
        r.emit("tool", "line-2")
        r.emit("tool", "line-3")
        assert a.edits == []
        assert r._group_lines == ["line-1", "line-2", "line-3"]
        assert r._edit_timer is not None, "窗口内应排一个尾边沿补刷"
        r._last_edit_ts = 0.0                       # 模拟窗口到期
        assert r.flush_tool_group() is True
        assert a.edits[-1][1] == "line-1\nline-2\nline-3"

    def test_trailing_flush_after_window(self):
        """尾边沿补刷：窗口到期后缓冲一并刷出（没有后续事件也不滞留）."""
        a = _EditableStub()
        r = _group_reporter(a, edit_interval_sec=0.05)
        r.emit("tool", "line-1")
        r.emit("tool", "line-2")
        assert a.edits == []                        # 窗口内：只更新缓冲
        time.sleep(0.4)
        assert a.edits and a.edits[-1][1] == "line-1\nline-2"


class TestToolGroupBreak:
    """③ 分组：中断事件分隔工具组."""

    def test_force_tool_row_breaks_group(self):
        """验收 4：工具 → **审批行** → 工具 ⇒ 组1 → 审批行 → 组2（三条消息）."""
        a = _EditableStub()
        r = _group_reporter(a)
        r.emit("tool", "line-1")
        r.emit("tool", "⏳ 审批：删除 story", force=True)
        r.emit("tool", "line-2")
        assert a.sent == ["line-1", "⏳ 审批：删除 story", "line-2"]
        assert r._group_msg_id == "om_stub_3", "封组后下一条工具行必须开新组"

    def test_force_row_flushes_pending_lines_first(self):
        """封组前先把未刷出的行刷进组消息 —— 内容不丢."""
        a = _EditableStub()
        r = _group_reporter(a, edit_interval_sec=60.0)
        r.emit("tool", "line-1")
        r.emit("tool", "line-2")
        assert a.edits == []
        r.emit("tool", "⏳ 审批", force=True)
        assert a.edits[-1][1] == "line-1\nline-2"
        assert a.sent[-1] == "⏳ 审批"
        r._cancel_edit_timer()

    def test_delivery_callback_breaks_group(self):
        """验收 5／7：投递点回传（独立提示 / 回复正文 / 框架事件）⇒ 封组 + 开新组."""
        prev = get_tool_group_break_sink()
        try:
            for kind in (KIND_TOOL_PROGRESS, KIND_RESPONSE, KIND_FRAMEWORK_EVENT):
                a = _EditableStub()
                r = _group_reporter(a)
                set_tool_group_break_sink(r.break_tool_group)
                r.emit("tool", "line-1")
                notify_tool_group_break(kind, "oc_demo")
                r.emit("tool", "line-2")
                assert a.sent == ["line-1", "line-2"], f"{kind} 未封组"
                assert a.edits == [], f"{kind}: 封组前不需要补刷（行已刷出）"
        finally:
            set_tool_group_break_sink(prev)

    def test_other_chat_message_does_not_break(self):
        """别的会话的消息**不打断**本会话的组（同一条消息继续演进）."""
        prev = get_tool_group_break_sink()
        try:
            a = _EditableStub()
            r = _group_reporter(a)
            set_tool_group_break_sink(r.break_tool_group)
            r.emit("tool", "line-1")
            notify_tool_group_break(KIND_RESPONSE, "oc_other")
            r.emit("tool", "line-2")
        finally:
            set_tool_group_break_sink(prev)
        assert a.sent == ["line-1"]
        assert a.edits[-1][1] == "line-1\nline-2"

    def test_framework_event_breaks_group(self):
        """验收 6：工具 → **框架事件** → 工具 ⇒ 组1 → 事件 → 组2."""
        a = _EditableStub()
        r = _group_reporter(a)
        captured: list[tuple[str, str]] = []
        prev = get_framework_event_sink()
        set_framework_event_sink(lambda chat, text: captured.append((chat, text)))
        try:
            r.emit("tool", "line-1")
            r.emit("tool", "📦 持久对象已变更", framework_event=True)
            r.emit("tool", "line-2")
        finally:
            set_framework_event_sink(prev)
        assert captured == [("oc_demo", "📦 持久对象已变更")]
        assert a.sent == ["line-1", "line-2"], "事件走投递层，不占工具组的一条消息"
        assert r._group_msg_id == "om_stub_2"

    def test_error_level_breaks_group_and_is_never_throttled(self):
        """error / gateway 级 = 封组事件，且**必达**（§2.8.1 次生缺陷③：错误曾被吞）."""
        a = _EditableStub()
        r = _group_reporter(a, throttle_sec=60.0)
        r.emit("tool", "line-1")
        r.emit("error", "boom-1")
        r.emit("error", "boom-2")
        r.emit("tool", "line-2")
        assert a.sent == ["line-1", "boom-1", "boom-2", "line-2"]

    def test_overflow_starts_new_group(self, monkeypatch):
        """验收 8：累积**超长度上限** ⇒ 自动封组 + 开新组."""
        monkeypatch.setattr(status_module, "_TOOL_GROUP_MAX_LEN", 10)
        a = _EditableStub()
        r = _group_reporter(a)
        r.emit("tool", "12345")
        r.emit("tool", "67890")          # 5 + 换行 + 5 > 10 ⇒ 封组
        assert a.sent == ["12345", "67890"]

    def test_new_turn_breaks_group(self):
        """换会话上下文（新的一轮）⇒ 先刷完再封组（本轮不续写上一轮的消息）."""
        a = _EditableStub()
        r = _group_reporter(a, edit_interval_sec=60.0)
        r.emit("tool", "line-1")
        r.emit("tool", "line-2")
        r.set_chat_id("oc_demo")
        assert a.edits[-1][1] == "line-1\nline-2"
        r.emit("tool", "line-3")
        assert a.sent[-1] == "line-3"


class TestToolGroupDegrade:
    """④ 降级：编辑失败 ⇒ 逐条发（不丢内容）＋ 封组 ＋ 留痕."""

    def test_edit_failure_sends_buffered_lines_and_closes_group(self, capsys):
        """验收 9：缓冲行逐条发出（不丢）＋ 封组 ＋ 留痕一行."""
        a = _EditableStub(edit_ok=False)
        r = _group_reporter(a, edit_interval_sec=60.0)
        r.emit("tool", "line-1")
        r.emit("tool", "line-2")
        r.emit("tool", "line-3")
        assert a.sent == ["line-1"], "窗口内先不开新消息"
        assert r.flush_tool_group() is False
        out = capsys.readouterr().out
        assert a.sent == ["line-1", "line-2", "line-3"], "未刷出的行必须逐条发出"
        assert a.edits == []
        assert r._group_msg_id == "" and r._group_lines == []
        assert "[status]" in out and "降级逐条发" in out

    def test_after_degrade_next_line_opens_new_group(self):
        """降级后下一行开**新组**（不再往编辑不了的消息上写）."""
        a = _EditableStub(edit_ok=False)
        r = _group_reporter(a)
        r.emit("tool", "line-1")
        r.emit("tool", "line-2")
        r.emit("tool", "line-3")
        assert a.sent == ["line-1", "line-2", "line-3"]
        assert a.edits == []

    def test_degrade_records_adapter_reason(self, capsys):
        """留痕带上**适配器给出的**失败原因（上层不猜平台错误码）."""
        a = _EditableStub(edit_ok=False, reason="code=230075 msg=edit window expired")
        r = _group_reporter(a)
        r.emit("tool", "line-1")
        r.emit("tool", "line-2")
        assert "code=230075" in capsys.readouterr().out

    def test_edit_exception_does_not_propagate(self, capsys):
        """适配器抛异常也**不得**影响网关（降级照旧）."""

        class _Boom(_EditableStub):
            def edit_message(self, message_id, content, *, msg_type="text"):
                raise RuntimeError("boom")

        a = _Boom()
        r = _group_reporter(a)
        r.emit("tool", "line-1")
        r.emit("tool", "line-2")
        assert a.sent == ["line-1", "line-2"]
        assert "降级逐条发" in capsys.readouterr().out


class TestNoEditCapabilityPath:
    """⑤ 无编辑能力 ⇒ 逐条发（形态与改动前一致），沿用既有 5 秒节流（不改动）."""

    def test_plain_adapter_sends_per_line(self):
        """验收 10：逐条发，且**不调** ``edit_message``."""
        a = _PlainStub()
        r = _group_reporter(a, throttle_sec=0.0)
        r.emit("tool", "line-1")
        r.emit("tool", "line-2")
        assert a.sent == ["line-1", "line-2"]
        assert r._group_msg_id == ""

    def test_plain_adapter_keeps_window_throttle(self):
        """无编辑能力的平台**沿用既有窗口节流**（§三 用户裁定：不改动）."""
        a = _PlainStub()
        r = _group_reporter(a, throttle_sec=60.0)
        r.emit("tool", "line-1")
        r.emit("tool", "line-2")                 # 窗口内 ⇒ 被既有节流吞（与今天一致）
        assert a.sent == ["line-1"]
        r.emit("tool", "line-3", force=True)     # force 绕过节流
        assert a.sent == ["line-1", "line-3"]

    def test_magicmock_adapter_counts_as_no_edit(self):
        """测试替身（类上没有 ``edit_message``）⇒ 保守按「无编辑能力」⇒ 逐条发."""
        a = MagicMock()
        a.send_text_sync = MagicMock()
        assert has_edit_capability(a) is False
        r = _group_reporter(a, throttle_sec=0.0)
        r.emit("tool", "line-1")
        a.edit_message.assert_not_called()

    def test_edit_capability_probe_matrix(self):
        assert has_edit_capability(_EditableStub()) is True
        assert has_edit_capability(_PlainStub()) is False
        assert has_edit_capability(None) is False
        assert PlatformAdapter.edit_message(None, "om_x", "body") is False


class TestToolGroupBoundaries:
    """⑥ 边界不退化：开关 / 形态 / 出站路径."""

    def test_tools_off_zero_output(self):
        """验收 13：``/tools off`` ⇒ 工具组**零输出**."""
        a = _EditableStub()
        r = _group_reporter(a, show_tools=False)
        r.emit("tool", "line-1")
        r.emit("tool", "line-2")
        assert a.sent == [] and a.edits == []

    def test_group_content_is_plain_text(self):
        """验收 14：工具组仍是 **text 灰字**（编辑显式 ``msg_type=text``）."""
        a = _EditableStub()
        r = _group_reporter(a)
        r.emit("tool", "line-1")
        r.emit("tool", "line-2")
        assert a.edit_msg_types == ["text"]

    def test_outbound_only_through_channel_protocol(self):
        """验收 15：出站路径统一 —— 状态层只经**通道协议**（``send_text_sync`` /
        ``edit_message``），不出现平台原语直调（AST 级：注释里提到不算）."""
        tree = ast.parse(inspect.getsource(FeishuStatusReporter))
        attrs = {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
        assert not (attrs & {"send_message", "send_message_sync"}), (
            "状态层不得直调适配器原语；只许经通道协议（send_text_sync）与编辑（edit_message）"
        )
        assert {"send_text_sync", "edit_message"} <= attrs, "工具组必须经通道协议 + 适配器编辑"

    def test_cli_and_journald_unaffected(self, capsys):
        """验收 16：逐行输出型（CLI／journald）按原样打印完成行与结果预览."""
        cli = CLIStatusReporter("zh", enabled=True, stream=sys.stderr)
        cli.tool_called("terminal", {"command": "ls"})
        cli.tool_done("terminal", {"command": "ls"}, elapsed_ms=12, result="ok")
        err = capsys.readouterr().err
        assert "终端" in err


# ═══════════════════════════════════════════════════════
# ① 完成行不发 ＋ ③ 第 7 类封组事件（编辑次数上限）
# 设计 docs/design/ack-and-status.md §2.8.1 ① / §2.8.2 ①③
# ═══════════════════════════════════════════════════════


class TestCompletionLineSuppressed:
    """① 非 ``force`` 的完成行**零输出**（消息型平台）；CLI 保留完成行。"""

    def test_non_force_tool_done_appends_nothing(self):
        """``tool_called`` 一行，``tool_done`` **不追加**任何行（组内也不多一行）."""
        a = _EditableStub()
        r = _group_reporter(a)
        r.tool_called("terminal", {"command": "ls"})
        called_only = list(a.sent)
        r.tool_done("terminal", {"command": "ls"}, elapsed_ms=120, result="ok")
        assert a.sent == called_only, "完成行不得另起一条消息"
        assert a.edits == [], "完成行不得追加进工具组"

    def test_slow_tool_also_one_message(self):
        """慢工具（节流窗口已过）同样**只有一条**（条数不依赖耗时 —— §2.8.1 主问题）."""
        a = _EditableStub()
        r = _group_reporter(a, throttle_sec=0.0)
        r.tool_called("terminal", {"command": "sleep 30"})
        r.tool_done("terminal", {"command": "sleep 30"}, elapsed_ms=30100, result="ok")
        assert len(a.sent) == 1

    def test_no_edit_capability_also_suppresses_done_line(self):
        """无编辑能力的平台：完成行同样不发（§2.8.2 ⑤ 能力矩阵）."""
        a = _PlainStub()
        r = _group_reporter(a, throttle_sec=0.0)
        r.tool_called("terminal", {"command": "ls"})
        r.tool_done("terminal", {"command": "ls"}, elapsed_ms=100, result="ok")
        assert len(a.sent) == 1

    def test_n_tool_calls_one_message_n_lines(self):
        """验收 1／2／3：N 次工具调用 ⇒ **1 条消息、N 行**（完成行不占行）."""
        a = _EditableStub()
        r = _group_reporter(a)
        for i in (1, 2, 3):
            r.tool_called("terminal", {"command": f"cmd-{i}"})
            r.tool_done("terminal", {"command": f"cmd-{i}"}, elapsed_ms=10, result="ok")
        assert len(a.sent) == 1, "N 个工具只开一条消息"
        assert len(a.edits) == 2, "组内演进：每多一行一次编辑"
        assert len(a.edits[-1][1].split("\n")) == 3, "组内应有 N 行"

    def test_force_tool_done_still_visible(self):
        """③ force（审批类）完成行**逐字保留**，且仍是封组事件（卡在组之后）."""
        a = _EditableStub()
        r = _group_reporter(a)
        r.emit("tool", "line-1")
        r.tool_called("story_delete", {"story_id": "story-1"}, force=True)
        r.tool_done("story_delete", {"story_id": "story-1"}, elapsed_ms=800, force=True)
        assert len(a.sent) == 3, "组 → ⏳ 审批 → ✅ 完成（三条独立消息）"
        assert "⏳" in a.sent[1] and "✅" in a.sent[2]

    def test_framework_event_takes_priority(self, monkeypatch):
        """顺序不可交换：框架事件**优先于**「完成行不发」（非 force 也发）."""
        a = _EditableStub()
        r = _group_reporter(a)
        seen: list[str] = []
        monkeypatch.setattr(
            FeishuStatusReporter,
            "framework_tool_event",
            lambda self, name, args=None, **kw: bool(seen.append(name)) or True,
        )
        r.tool_done("story", {"action": "create", "entity": "story"}, result="created")
        assert seen == ["story"], "框架事件必须先于「完成行不发」判定"
        assert a.sent == [] and a.edits == [], "事件走投递层，不产出进度行"

    def test_cli_reporter_keeps_completion_line(self, capsys):
        """逐行输出型（CLI）**保留**完成行 —— 该形态无「消息」概念，预览是排障可观测性."""
        cli = CLIStatusReporter("zh", enabled=True, stream=sys.stderr)
        cli.tool_done("terminal", {"command": "ls"}, elapsed_ms=12, result="ok")
        assert "✅" in capsys.readouterr().err


class _CappedStub(_EditableStub):
    """带**编辑次数上限**的适配器替身；越界即抛（模拟平台对该消息的永久拒绝）."""

    edit_max_per_message = 3

    def edit_message(self, message_id, content, *, msg_type="text"):
        if len(self.edits) >= self.edit_max_per_message:
            raise AssertionError("越界编辑 —— 平台已永久拒绝这条消息")
        return super().edit_message(message_id, content, msg_type=msg_type)


class TestEditCountCapBreaksGroup:
    """③ 第 7 类封组事件：达到「单条消息编辑次数上限」⇒ **主动**开新组."""

    def test_cap_breaks_before_the_forbidden_edit(self):
        """达上限即换组 —— 第 ``limit + 1`` 次编辑**从未被尝试**（不等失败才处理）."""
        a = _CappedStub()
        r = _group_reporter(a)
        for i in range(1, 6):
            r.emit("tool", f"line-{i}")
        assert len(a.edits) == 3, "只允许 3 次编辑，第 4 次不得发起"
        assert a.sent == ["line-1", "line-5"], "达到上限 ⇒ 主动换组（新消息）"
        assert r._group_edits == 0, "新组的编辑计数已清零"
        assert r._group_msg_id == "om_stub_2", "工具行续写在新消息上"

    def test_pending_lines_sent_when_cap_reached(self, capsys):
        """达上限时未刷出的行按新消息**逐条发出**（不丢内容）＋ 留痕."""
        a = _CappedStub()
        r = _group_reporter(a, edit_interval_sec=60.0)
        r.emit("tool", "line-1")
        r.emit("tool", "line-2")      # 窗口内：只进缓冲
        r._group_edits = 3            # 模拟已达上限
        r.emit("tool", "line-3")
        assert a.sent == ["line-1", "line-2", "line-3"], "未刷出的行必须逐条发出"
        assert a.edits == []
        out = capsys.readouterr().out
        assert "降级逐条发" in out and "编辑次数" in out

    def test_unknown_limit_does_not_break(self):
        """适配器未报上限（0 = 未知）⇒ 不做上限封组（照旧靠编辑失败降级）."""
        a = _EditableStub()
        r = _group_reporter(a)
        for i in range(1, 6):
            r.emit("tool", f"line-{i}")
        assert len(a.sent) == 1 and len(a.edits) == 4


class TestEditLimitProbe:
    """上限是**平台事实**，由适配器给出（上层不猜数字）."""

    def test_feishu_reports_platform_cap(self):
        assert FEISHU_EDIT_MAX_PER_MESSAGE == 20
        assert edit_limit_per_message(FeishuAdapter("app", "secret")) == 20

    def test_others_report_unknown(self):
        assert edit_limit_per_message(PlatformAdapter) == 0
        assert edit_limit_per_message(_EditableStub()) == 0
        assert edit_limit_per_message(_PlainStub()) == 0
        assert edit_limit_per_message(MagicMock()) == 0
        assert edit_limit_per_message(None) == 0


class TestGatewayToolGroupWiring:
    """网关注线（**源码级**）：投递点 ⇒ 封组信号 ⇒ 报告器（摘掉立刻红）.

    ⚠️ ``run_feishu`` 顶层会真起 WS 连接 ⇒ 不能 import，只能读源码断言
    （与既有「投递引擎接线」源码级断言同一做法）。
    """

    @staticmethod
    def _rf_src() -> str:
        path = os.path.join(
            os.path.dirname(__file__), "..", "src", "shepherd", "gateway", "run_feishu.py"
        )
        with open(path, encoding="utf-8") as fh:
            return fh.read()

    def test_break_sink_wired_to_reporter(self):
        """封组信号接收器 = 报告器的封组方法（未接线 ⇒ 投递点回传无处可去）."""
        src = self._rf_src()
        assert "set_tool_group_break_sink(reporter.break_tool_group)" in src
        assert (
            "from shepherd.gateway.status import notify_tool_group_break, "
            "set_tool_group_break_sink" in src
        ), "导入缺失 ⇒ 接线无从成立"

    def test_both_delivery_engines_report_delivery(self):
        """两个投递引擎（网关出口 / 工具出口）**都**要接上「已投出」回传.

        接线形状（2026-12-01 起）：两个引擎接的是**同一个观察者** ``_on_delivered``
        —— 它先封组（原行为逐字保留），再按 ``kind`` 收尾思考过程（``cot`` 模式）。
        断言的是契约两半：①两个引擎都接上；②回传**仍然**封组 —— 不钉字面量
        （钉字面量的老写法会逼着「加一个接收者」变成一次红灯）。
        """
        src = self._rf_src()
        assert src.count("on_delivered=_on_delivered") >= 2
        assert "notify_tool_group_break(kind, target)" in src


class TestToolGroupFlushPolicy:
    """节流策略：**间隔 3s ＋ 攒够 5 行立刻刷**（对齐 Hermes 的 interval ＋ buffer_threshold）.

    用户口径：「Hermes 有编辑节流吗？改 3 秒如何？」—— 结论是 3s，但**必须同时有阈值**，
    否则快节奏时只能空等窗口。两个条件**谁先到谁刷**。
    """

    def test_defaults_are_interval_3s_and_threshold_5_lines(self):
        """默认值可见（常量）＋ 生效（构造出来的报告器就是这两个数）."""
        assert status_module.DEFAULT_TOOL_GROUP_EDIT_INTERVAL_SEC == 3.0
        assert status_module.DEFAULT_TOOL_GROUP_FLUSH_LINES == 5
        r = _group_reporter(_EditableStub(), edit_interval_sec=None)
        assert r.edit_interval_sec == 3.0
        assert r.flush_lines == 5

    def test_env_overrides_both_knobs(self, monkeypatch):
        """边界可配：两个数都能用环境变量调（不必改代码）."""
        monkeypatch.setenv("SHEPHERD_TOOL_GROUP_EDIT_INTERVAL", "7.5")
        monkeypatch.setenv("SHEPHERD_TOOL_GROUP_FLUSH_LINES", "2")
        r = _group_reporter(_EditableStub(), edit_interval_sec=None)
        assert r.edit_interval_sec == 7.5
        assert r.flush_lines == 2

    @pytest.mark.parametrize("bad", ["abc", "0", "-3", ""])
    def test_env_garbage_falls_back_to_default(self, monkeypatch, bad):
        """非法 / 非正 ⇒ 退回默认（不抛、也不静默变成 0 —— 0 会让每次都刷）."""
        monkeypatch.setenv("SHEPHERD_TOOL_GROUP_EDIT_INTERVAL", bad)
        monkeypatch.setenv("SHEPHERD_TOOL_GROUP_FLUSH_LINES", bad)
        assert status_module.tool_group_edit_interval() == 3.0
        assert status_module.tool_group_flush_lines() == 5

    def test_threshold_flushes_without_waiting_for_the_window(self):
        """攒够阈值 ⇒ **立刻**刷（间隔设成 999s 也卡不住内容）."""
        a = _EditableStub()
        r = _group_reporter(a, edit_interval_sec=999.0)
        r.flush_lines = 3
        for i in range(1, 4):
            r.emit("tool", f"line-{i}")
        assert a.edits == [], "没攒够阈值 ⇒ 不刷"

        r.emit("tool", "line-4")
        assert len(a.edits) == 1, "攒够阈值 ⇒ 立刻刷，不等 999s 窗口"
        assert a.edits[0][1] == "line-1\nline-2\nline-3\nline-4", "刷的是组内全文"

    def test_interval_still_flushes_below_the_threshold(self):
        """阈值没到 ⇒ 仍按**间隔**刷（阈值是追加条件，不是替代）."""
        a = _EditableStub()
        r = _group_reporter(a, edit_interval_sec=0.0)
        r.flush_lines = 100
        for i in range(1, 4):
            r.emit("tool", f"line-{i}")
        assert len(a.edits) == 2, "间隔到了就该刷，与阈值无关"
        assert a.edits[-1][1].endswith("line-3")

    def test_break_group_traces_the_reason(self, capsys):
        """封组留痕：原因 ＋ 组内行数 ＋ 已编辑次数（改参数前后可直接对量）."""
        a = _EditableStub()
        r = _group_reporter(a)
        r.emit("tool", "line-1")
        r.emit("tool", "line-2")
        capsys.readouterr()

        r.break_tool_group("overflow")
        out = capsys.readouterr().out
        assert "[status] 工具组封组" in out
        assert "原因=overflow" in out
        assert "组内 2 行" in out

    def test_break_group_without_group_stays_silent(self, capsys):
        """空组 ⇒ 纯 no-op（可在任何事件上无条件调用，不留噪音）."""
        r = _group_reporter(_EditableStub())
        r.break_tool_group("chat_context")
        assert "工具组封组" not in capsys.readouterr().out


class TestSubagentToolLabels:
    """``subagent``（智能体工具）的图标 / 中英词 / 五动作渲染行（#632）.

    缺 ``tool.action.subagent.*`` 时这一族的播报行回落成裸参数
    （``🤝 子智能体: reviewer``）⇒ 看不出在做什么、也分不清哪个动作。
    判据与 ``TestMemoryChannelToolLabels`` 同源：图标存在且不与人撞车、
    中英词齐、**真实渲染行**逐字可判别。
    """

    ICON = "🤖"
    ZH = {
        "spawn": "派发 reviewer",
        "wait": "等待 run_ab12cd34",
        "result": "查看结果 run_ab12cd34",
        "cancel": "取消 run_ab12cd34",
        "list": "查看列表",
    }
    EN = {
        "spawn": "spawn reviewer",
        "wait": "wait for run_ab12cd34",
        "result": "view result run_ab12cd34",
        "cancel": "cancel run_ab12cd34",
        "list": "list agents",
    }

    @staticmethod
    def _args(action: str) -> dict:
        if action == "spawn":
            return {"action": "spawn", "route": "reviewer"}
        if action == "list":
            return {"action": "list"}
        return {"action": action, "run_id": "run_ab12cd34"}

    def test_icon_registered_and_not_shared(self):
        # 旧图标 🤝 与 delegate_task 共用 ⇒ 两行播报分不清是哪个工具
        assert TOOL_ICONS.get("subagent") == self.ICON
        sharers = sorted(t for t, i in TOOL_ICONS.items() if i == self.ICON and t != "subagent")
        assert sharers == [], f"subagent 的 {self.ICON} 与 {sharers} 撞车"

    def test_no_action_level_icons(self):
        # 图标口径：动作级只登记查看类例外 —— subagent 不登记 ⇒ 五动作回落 🤖
        assert "subagent" not in TOOL_ACTION_ICONS

    def test_rendered_lines_zh_and_en(self):
        for lang, expected, label in (
            ("zh", self.ZH, "智能体"),
            ("en", self.EN, "subagent"),
        ):
            stream = io.StringIO()
            r = CLIStatusReporter(lang, enabled=True, stream=stream)
            for action, text in expected.items():
                r.tool_called("subagent", self._args(action))
                assert r.tool_digest_line("subagent", self._args(action)) == (
                    f"{self.ICON} {label}: {text}"
                ), (lang, action)
            out = stream.getvalue()
            for action, text in expected.items():
                assert f"{self.ICON} {label}: {text}" in out, (lang, action)
            if lang == "zh":
                assert "子" not in out, out

    def test_zh_wording_drops_legacy_zi(self):
        zh = LocaleManager("zh")
        assert zh.t("tool.label.subagent") == "智能体"
        for action in ("spawn", "wait", "result", "cancel", "list"):
            assert "子" not in zh.t(f"tool.action.subagent.{action}"), action

    def test_missing_route_falls_back_without_dangling_colon(self):
        # spawn 缺 route ⇒ 模板缺必填占位符 ⇒ 回落通用扫描，只剩 label（不留悬空冒号）
        r = CLIStatusReporter("zh", enabled=True, stream=io.StringIO())
        assert r.tool_digest_line("subagent", {"action": "spawn"}) == f"{self.ICON} 智能体"


# ═══════════════════════════════════════════════════════
# 记忆通道两个工具的展示层补齐（remember / session_search）
# ═══════════════════════════════════════════════════════

class TestMemoryChannelToolLabels:
    """``remember`` 与 ``session_search`` 的图标 / 中英词 / 渲染行。

    这两个工具是「先落地、后补展示」的一对：缺图标时播报行退化成裸工具名
    （``remember: add``），用户看到的就是一个没有名字的英文动作。判据与
    ``TestNewToolIcons`` 同源 —— 图标存在、不与他人撞车、中英词齐、真实渲染行。
    """

    CASES = {
        "remember": ("💡", "记住", "remember"),
        "session_search": ("🔎", "查会话", "session search"),
    }

    def test_icons_registered_and_not_shared(self):
        for tool, (icon, _, _) in self.CASES.items():
            assert TOOL_ICONS.get(tool) == icon, f"{tool}"
            sharers = sorted(t for t, i in TOOL_ICONS.items() if i == icon and t != tool)
            assert sharers == [], f"{tool} 的 {icon} 与 {sharers} 撞车"

    def test_labels_zh_and_en(self):
        zh, en = LocaleManager("zh"), LocaleManager("en")
        for tool, (_, zh_word, en_word) in self.CASES.items():
            assert zh.t(f"tool.label.{tool}") == zh_word
            assert en.t(f"tool.label.{tool}") == en_word

    def test_rendered_lines(self):
        stream = io.StringIO()
        r = CLIStatusReporter("zh", enabled=True, stream=stream)
        r.tool_called("remember", {"action": "add", "predicate": "deploy_target"})
        r.tool_called("session_search", {"query": "迁移"})
        out = stream.getvalue()
        assert "💡 记住: deploy_target" in out
        assert "🔎 查会话: 迁移" in out
