"""方案 B 验收：非 force 的 ``tool_done`` 不发 ⇒ 同一次工具调用恒 1 条。

设计真源（本仓）：``docs/design/ack-and-status.md`` §2.8.2 ①「完成行不发」。
本文件是本卡（方案 B 单独先行）的独立验收矩阵：验收标准 1-8 逐条钉死。

🔴 为什么单独一个文件：``tests/test_status_reporter.py`` 正在被并行改写
（编辑累积 ＋ 分组），把新用例塞进那个文件会与并发编辑互相覆盖。

🔴 为什么只覆写飞书报告器：本规则只适用于「**每条 emit = 一条消息**」的适配器；
逐行输出型（CLI／journald）保留完成行与结果预览（验收 6）。
"""

from __future__ import annotations

import io
import json
from unittest.mock import MagicMock

import pytest

from shepherd.gateway.status import (
    APPROVAL_TOOLS,
    CLIStatusReporter,
    FeishuStatusReporter,
    JournaldStatusReporter,
    get_framework_event_sink,
    set_framework_event_sink,
)



# ═══════════════════════════════════════════════════════
# 方案 B：非 force 的完成行不发 ⇒ 同一次工具调用恒 1 条
# 设计真源：docs/design/ack-and-status.md §2.8.2 ①（完成行不发）／§2.8.2 ⑦（已知代价）
# ═══════════════════════════════════════════════════════

#: 工具真实返回形状（只留判据／文案用到的字段）
_PLAN_B_CREATED = json.dumps({
    "created": "story", "id": "story-cafe0001", "title": "搭建验收流水线",
    "status": "open", "flow": "create-agent-flow", "phases_created": 6,
}, ensure_ascii=False)
_PLAN_B_CREATED_PHASE = json.dumps({
    "created": "phase", "id": "phase-1", "story_id": "story-cafe0001", "title": "需求分析",
}, ensure_ascii=False)
_PLAN_B_ARCHIVED = json.dumps({
    "status": "archived", "story_id": "story-cafe0001", "story_title": "搭建验收流水线",
    "focus_unbound": True,
}, ensure_ascii=False)


@pytest.fixture(autouse=True)
def _pin_txt_tool_display(monkeypatch):
    """这些用例断言的是 **txt 路径**（每条 emit = 一条消息）。

    2026-12 起 `gateway.feishu.tool_display.mode` 的默认值是 `cot`，工具过程改走
    思考卡片。不显式钉住，这里测的就是另一条路径（表现为 `send_text_sync.call_count == 0`）。
    cot 路径本身由 `tests/test_feishu_cot.py` 覆盖。
    """
    import shepherd.gateway.feishu_cot as fc

    monkeypatch.setattr(fc, "mode", lambda *a, **k: "txt")


class TestPlanBToolDoneRouting:
    """飞书适配器上「同一次工具调用恒 1 条」。

    根因：``tool_called`` 与 ``tool_done`` 各发一条新消息，靠全局 5 秒节流窗口压制
    ⇒ 执行 <5s 时 done 被吞（1 条）、>5s 时两条都出（2 条）。
    方案 B：**非 force 的完成行不发** —— 语义对齐 Hermes（``gateway/run.py``
    直接丢弃 ``tool.completed``）。
    """

    @pytest.fixture
    def adapter(self):
        return MagicMock()

    @pytest.fixture
    def framework_sink(self):
        """框架事件投递点捕获器（模块级全局 ⇒ 用完还原，防测试串味）。"""
        captured: list[tuple[str, str]] = []
        prev = get_framework_event_sink()
        set_framework_event_sink(lambda chat, text: captured.append((chat, text)))
        try:
            yield captured
        finally:
            set_framework_event_sink(prev)

    @staticmethod
    def _reporter(adapter, *, throttle_sec: float = 5.0, show_tools: bool = True):
        return FeishuStatusReporter(
            "zh", adapter=adapter, chat_id="oc_test",
            throttle_sec=throttle_sec, show_tools=show_tools,
        )

    # ── 验收 1／2：同一次调用恒 1 条 ────────────────────────

    def test_fast_tool_sends_one_message(self, adapter):
        """验收 1：快工具（<5s，done 落在节流窗口内）⇒ 1 条。"""
        r = self._reporter(adapter)
        r.tool_called("terminal", {"command": "ls"})
        r.tool_done("terminal", {"command": "ls"}, elapsed_ms=120, result="ok")
        assert adapter.send_text_sync.call_count == 1

    def test_slow_tool_sends_one_message(self, adapter):
        """验收 2（主问题）：慢工具（>5s ⇒ 节流窗口已过）⇒ 1 条（今天 2 条）。

        ``throttle_sec=0`` 令窗口恒已过（等价「执行 >5s」）—— 仍只有 1 条
        ⇒ 证明压制来自方案 B 的「不发」，**不是**靠节流吞掉。
        """
        r = self._reporter(adapter, throttle_sec=0.0)
        r.tool_called("terminal", {"command": "sleep 30"})
        r.tool_done("terminal", {"command": "sleep 30"}, elapsed_ms=30100, result="ok")
        assert adapter.send_text_sync.call_count == 1

    def test_same_call_count_is_invariant_to_elapsed(self, adapter):
        """同一次调用的条数与耗时**无关**（<5s 与 >5s 都是 1 条）。"""
        counts = []
        for throttle in (5.0, 0.0):
            a = MagicMock()
            r = self._reporter(a, throttle_sec=throttle)
            r.tool_called("terminal", {"command": "ls"})
            r.tool_done("terminal", {"command": "ls"}, elapsed_ms=1, result="ok")
            counts.append(a.send_text_sync.call_count)
        assert counts == [1, 1]

    # ── 验收 3／4：force 通道守卫 ───────────────────────────

    def test_approval_tool_keeps_called_and_done(self, adapter):
        """验收 3：审批工具 ⇒ ⏳ called ＋ ✅ done 两条都在（60s 窗口内也都在）。

        顺序：⏳（called 阶段提前可见）先于授权卡，✅ 在卡之后到达。
        """
        r = self._reporter(adapter, throttle_sec=60.0)
        r.tool_called("story_delete", {"story_id": "story-cafe0001"}, force=True)
        r.tool_done("story_delete", {"story_id": "story-cafe0001"}, elapsed_ms=900,
                    result=json.dumps({"status": "deleted"}), force=True)
        assert adapter.send_text_sync.call_count == 2
        first, second = (c[0][1] for c in adapter.send_text_sync.call_args_list)
        assert first.startswith("⏳")
        assert second.startswith("✅")

    def test_all_approval_tools_keep_done(self, adapter):
        """验收 3：``APPROVAL_TOOLS`` 全量 —— 完成行一条都不能少。"""
        cases = {
            "story_delete": {"story_id": "story-cafe0001"},
            "project_create": {"name": "demo"},
        }
        for tool, args in cases.items():
            assert tool in APPROVAL_TOOLS, f"{tool} 不在 APPROVAL_TOOLS"
            a = MagicMock()
            r = self._reporter(a, throttle_sec=60.0)
            r.tool_called(tool, args, force=True)
            r.tool_done(tool, args, result="ok", force=True)
            assert a.send_text_sync.call_count == 2, f"{tool} 的完成行被误杀"

    def test_cron_not_approval_class_so_done_is_suppressed(self, adapter):
        """2026-09-27：cron 移出 ``APPROVAL_TOOLS`` ⇒ 普通工具 ⇒ 非 force 完成行不发。

        移出原因：cron 只有 ``remove`` 一个 action 需审批，整类按审批渲染会让只读的
        ``list`` / ``show`` 也自成一条消息 + 多一条完成行。``throttle_sec=0.0``
        ⇒ 窗口恒已过，仍只有 1 条 ⇒ 压制来自方案 B 的「不发」，不是节流吞掉的。
        """
        assert "cron" not in APPROVAL_TOOLS
        r = self._reporter(adapter, throttle_sec=0.0)
        r.tool_called("cron", {"action": "list"})
        r.tool_done("cron", {"action": "list"}, elapsed_ms=50, result="ok")
        assert adapter.send_text_sync.call_count == 1

    def test_story_archive_double_identity_keeps_done(self, adapter, framework_sink):
        """验收 4：``story_archive``（双身份交叉点）未成事件 ⇒ force 的 done 保留。"""
        assert "story_archive" in APPROVAL_TOOLS
        r = self._reporter(adapter, throttle_sec=60.0)
        r.tool_called("story_archive", {"story_id": "story-cafe0001"}, force=True)
        r.tool_done("story_archive", {"story_id": "story-cafe0001"},
                    result="failed archive (not a persistent change)", force=True)
        assert framework_sink == []
        assert adapter.send_text_sync.call_count == 2
        assert adapter.send_text_sync.call_args_list[-1][0][1].startswith("✅")

    # ── 验收 5：框架事件通道不受本改动影响 ──────────────────

    def test_framework_event_still_fires_without_force(self, adapter, framework_sink):
        """验收 5：非 force 的框架事件照发（走投递点）—— 「事件优先」不被方案 B 吃掉。"""
        r = self._reporter(adapter, throttle_sec=60.0)
        r.tool_done("story", {"action": "create", "entity": "story", "title": "搭建验收流水线"},
                    result=_PLAN_B_CREATED)
        assert len(framework_sink) == 1
        assert "已创建需求" in framework_sink[0][1]
        assert adapter.send_text_sync.call_count == 0, "事件不得降级为灰字"

    def test_non_event_framework_tool_without_force_is_silent(self, adapter, framework_sink):
        """未成事件（建 phase）＋ 非 force ⇒ 零输出（方案 B 的无条件减法）。"""
        r = self._reporter(adapter, throttle_sec=60.0)
        r.tool_done("story", {"action": "create", "entity": "phase", "title": "需求分析"},
                    result=_PLAN_B_CREATED_PHASE)
        assert framework_sink == []
        assert adapter.send_text_sync.call_count == 0

    def test_source_order_framework_event_precedes_force_gate(self):
        """🔴 代码顺序不可换：① 框架事件 → ② 非 force 不发 → ③ force 保留。"""
        import inspect

        src = inspect.getsource(FeishuStatusReporter.tool_done)
        # 用**代码行**（含缩进）定位，避免命中文档字符串里的同名提及
        i_event = src.index("if tool_name in FRAMEWORK_EVENT_TOOLS")
        i_gate = src.index("if not force:")
        i_force = src.index("\n        super().tool_done(")
        assert i_event < i_gate < i_force, "顺序被打乱 ⇒ 会误杀框架工具或审批可见性"

    # ── 验收 6：逐行输出型不受影响 ──────────────────────────

    def test_cli_reporter_keeps_completion_line(self):
        """验收 6：CLI（逐行输出）⇒ 完成行与结果预览仍打印。"""
        stream = io.StringIO()
        r = CLIStatusReporter("zh", enabled=True, stream=stream)
        r.tool_called("terminal", {"command": "ls"})
        r.tool_done("terminal", {"command": "ls"}, elapsed_ms=42, result="ok")
        out = stream.getvalue()
        assert "💻 终端: ls" in out
        assert "✅" in out and "ok" in out

    def test_journald_reporter_keeps_completion_line(self):
        """验收 6：journald（逐行输出）⇒ 完成行仍打印。"""
        stream = io.StringIO()
        r = JournaldStatusReporter("zh", enabled=True, stream=stream)
        r.tool_done("terminal", {"command": "ls"}, elapsed_ms=42, result="ok")
        entry = json.loads(stream.getvalue().strip())
        assert "✅" in entry["MESSAGE"]

    # ── 验收 7／8：开关与形态不退化 ─────────────────────────

    def test_tools_off_zero_tool_output(self, adapter):
        """验收 7：``/tools off`` ⇒ 工具进度零输出（called 与 done 都不发）。"""
        r = self._reporter(adapter, show_tools=False)
        r.tool_called("terminal", {"command": "ls"})
        r.tool_done("terminal", {"command": "ls"}, elapsed_ms=100, result="ok")
        assert adapter.send_text_sync.call_count == 0

    def test_framework_event_survives_tools_off(self, adapter, framework_sink):
        """``/tools off`` 关的是「工具调用进度」，不是系统事件（事件仍必达）。"""
        r = self._reporter(adapter, show_tools=False)
        r.tool_done("story_archive", {"story_id": "story-cafe0001"},
                    result=_PLAN_B_ARCHIVED)
        assert len(framework_sink) == 1
        assert adapter.send_text_sync.call_count == 0

    def test_tool_progress_still_plain_text(self, adapter):
        """验收 8：``tool_progress`` 仍是 text 灰字（不升级 post／md）。"""
        r = self._reporter(adapter)
        r.tool_called("terminal", {"command": "ls"})
        assert adapter.send_text_sync.call_count == 1
        assert "form" not in adapter.send_text_sync.call_args.kwargs
