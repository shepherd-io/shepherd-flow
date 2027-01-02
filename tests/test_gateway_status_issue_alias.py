"""框架事件层：``issue*`` 别名与 ``story*`` 原名**逐字等价** · issue* aliases ≡ story* originals.

判据（一句话）：``issue*`` 是 ``story*`` 的新名字（真源 ``tools/tool_policy.py::TOOL_ALIASES``），
别名描述宣称「参数与行为完全一致」⇒ 框架事件层的每一条门禁 / 分支都必须**先折算规范名**
再判断，模型调 ``issue`` 与调 ``story`` 得到的事件、卡片、静默、抑制**逐条相同**。

覆盖的等价面（每一类都成对比较：别名 vs 原名，不是「函数存在」）：

1. ``is_persistent_change``：``issue`` / ``issue_archive`` / ``issue_delete`` / ``issue_flow``
   与对应 ``story*`` 同真同假。
2. ``framework_tool_event``：``issue``(create) / ``issue_archive`` 产生与 ``story*`` 相同的
   框架事件文案与生命周期卡片意图；``issue_flow`` 走 callback 静默（不重复发、不误抑制）；
   ``issue_delete`` 等价。
3. ``tool_called``：``issue`` 不输出普通进度行（与 ``story`` 一致）；``issue_flow`` 回调分支
   不被错误抑制（硬拒绝仍回落到 ``force`` 完成行）。
4. 非持久动作（``issue(action="list")`` / 建 phase）仍不触发事件。
5. 事件面不扩张：``issue_approval`` 与 ``story_approval`` 同样不在事件面；
   ``FRAMEWORK_EVENT_TOOLS`` / 信号表**不新增** ``issue*`` 键（别名不抄第二套表）。

设计口径见 ``docs/design/ack-and-status.md``（框架事件 = 模型层持久化工具）。
"""

from __future__ import annotations

import json
from unittest.mock import MagicMock

import pytest

from shepherd.gateway import card_topic, group_topic, story_card
from shepherd.gateway.status import (
    FRAMEWORK_EVENT_CALLBACK_TOOLS,
    FRAMEWORK_EVENT_TOOLS,
    FeishuStatusReporter,
    _PERSISTENT_CHANGE_SIGNALS,
    callback_notified,
    get_framework_event_sink,
    get_story_card_sink,
    is_persistent_change,
    set_framework_event_sink,
    set_story_card_sink,
)
from shepherd.tools import tool_policy

CHAT = "oc_alias_chat"
STORY_ID = "story-b483744f"

#: 工具真实返回形状（与 ``tests/test_message_visual_tiers.py`` 同一批夹具载荷）
RESULT_CREATED = json.dumps({
    "created": "story", "id": STORY_ID, "title": "搭建验收流水线",
    "status": "open", "flow": "create-agent-flow", "phases_created": 6,
    "phases": [{"title": "需求分析", "sequence": 1}],
}, ensure_ascii=False)
RESULT_CREATED_PHASE = json.dumps({
    "created": "phase", "id": "phase-1", "story_id": STORY_ID, "title": "需求分析",
}, ensure_ascii=False)
RESULT_ARCHIVED = json.dumps({
    "status": "archived", "story_id": STORY_ID, "story_title": "检查归档",
    "archived_from_status": "done", "archived_at": "2026-09-19 07:00:00",
    "focus_unbound": True, "message": "✅ Story 已归档",
}, ensure_ascii=False)
RESULT_REOPENED = json.dumps({
    "status": "reopened", "story_id": STORY_ID, "story_title": "检查归档",
    "new_status": "in_progress", "focus_bound": True,
}, ensure_ascii=False)
RESULT_ARCHIVE_FAILED = json.dumps({
    "error": f"Story not found: {STORY_ID}", "story_id": STORY_ID,
}, ensure_ascii=False)
RESULT_DELETED = json.dumps({
    "status": "deleted", "story_id": STORY_ID, "approval_id": "ap-1",
}, ensure_ascii=False)
RESULT_LISTING = json.dumps({"stories": [], "count": 0}, ensure_ascii=False)
RESULT_ADVANCED = json.dumps({"advanced": True, "to_phase": {"title": "开发"}}, ensure_ascii=False)
RESULT_ADVANCE_REJECTED = json.dumps(
    {"rejected": True, "reason": "Phase has incomplete tasks"}, ensure_ascii=False)
RESULT_COMPLETED = json.dumps(
    {"completed": True, "story_id": STORY_ID, "status": "done"}, ensure_ascii=False)
RESULT_COMPLETE_REJECTED = json.dumps(
    {"rejected": True, "hard_reject": True, "reason": "Task not done"}, ensure_ascii=False)


# ══════════════════════════════════════════════════════════════════════
# 0 · 测试隔离（模块级全局：事件投递点 / 卡片出口 / 去重表 / 话题锚点）
# ══════════════════════════════════════════════════════════════════════


@pytest.fixture(autouse=True)
def _isolate_globals():
    prev_card = get_story_card_sink()
    prev_event = get_framework_event_sink()
    story_card.reset_dedup()
    card_topic.clear()
    group_topic.clear()
    try:
        yield
    finally:
        set_story_card_sink(prev_card)
        set_framework_event_sink(prev_event)
        story_card.reset_dedup()
        card_topic.clear()
        group_topic.clear()


@pytest.fixture
def framework_sink():
    """框架事件投递点捕获器（文本事件路径）· Captures ``(chat, text)`` tuples."""
    captured: list[tuple[str, str]] = []
    set_framework_event_sink(lambda chat, text: captured.append((chat, text)))
    return captured


class _CardSinkRecorder:
    """假卡片出口：记录 ``(chat, form, event, story_id)``."""

    def __init__(self) -> None:
        self.calls: list[dict] = []

    def __call__(self, chat_id, form, *, event="", story_id=""):
        self.calls.append({"chat_id": chat_id, "form": form, "event": event, "story_id": story_id})
        return True


def _reporter() -> tuple[FeishuStatusReporter, MagicMock]:
    adapter = MagicMock()
    return FeishuStatusReporter("zh", adapter=adapter, chat_id=CHAT), adapter


# ══════════════════════════════════════════════════════════════════════
# 1 · is_persistent_change：别名与原名同真同假
# ══════════════════════════════════════════════════════════════════════


class TestAliasIsPersistentChange:
    @pytest.mark.parametrize(
        "alias,canonical,payload,expected",
        [
            # 建 Story ⇒ 持久变更（建 phase / task 仍不是）
            ("issue", "story", {"created": "story", "id": STORY_ID}, True),
            ("issue", "story", {"action": "create", "created": "phase", "id": "p1"}, False),
            ("issue", "story", {"action": "create", "created": "task", "id": "t1"}, False),
            ("issue", "story", {"created": "story", "error": "Project not found: x"}, False),
            # 归档 / 恢复
            ("issue_archive", "story_archive", {"status": "archived", "story_id": STORY_ID}, True),
            ("issue_archive", "story_archive", {"status": "reopened", "story_id": STORY_ID}, True),
            ("issue_archive", "story_archive", {"status": "not_found", "story_id": STORY_ID}, False),
            # 删除（只有真删了才算变更）
            ("issue_delete", "story_delete", {"status": "deleted", "story_id": STORY_ID}, True),
            ("issue_delete", "story_delete", {"status": "rejected", "story_id": STORY_ID}, False),
            # 推进 / 完成
            ("issue_flow", "story_flow", {"action": "advance", "advanced": True}, True),
            ("issue_flow", "story_flow", {"action": "advance", "rejected": True}, False),
            ("issue_flow", "story_flow", {"action": "complete", "completed": True}, True),
            ("issue_flow", "story_flow",
             {"action": "complete", "rejected": True, "hard_reject": True}, False),
        ],
    )
    def test_alias_matches_canonical(self, alias, canonical, payload, expected):
        assert is_persistent_change(alias, payload) is expected, f"{alias} 判据与 {canonical} 不等价"
        assert is_persistent_change(alias, payload) is is_persistent_change(canonical, payload)

    def test_non_alias_tools_untouched(self):
        """折算对未登记工具是恒等变换（不影响其他工具）。"""
        assert tool_policy.canonical_tool("terminal") == "terminal"
        assert is_persistent_change("terminal", {"command": "ls"}) is False
        assert is_persistent_change("issue_board", {"created": "story"}) is False
        assert is_persistent_change("issue", None) is False
        assert is_persistent_change("issue", {"created": "story", "error": "boom"}) is False


# ══════════════════════════════════════════════════════════════════════
# 2 · callback_notified：issue_flow ≡ story_flow（静默语义逐条相同）
# ══════════════════════════════════════════════════════════════════════


class TestAliasCallbackNotified:
    @pytest.mark.parametrize(
        "payload,expected",
        [
            ({"action": "advance", "advanced": True}, True),
            ({"action": "advance", "rejected": True}, True),
            ({"action": "advance", "error": "boom"}, False),
            ({"action": "complete", "completed": True}, True),
            ({"action": "complete", "rejected": True, "hard_reject": True}, False),
            ({"action": "progress"}, False),
        ],
    )
    def test_issue_flow_matches_story_flow(self, payload, expected):
        assert callback_notified("issue_flow", payload) is expected
        assert callback_notified("issue_flow", payload) is callback_notified("story_flow", payload)

    def test_other_aliases_never_callback_notified(self):
        """只有 flow 家族有回调静默语义；其他别名与原名同样 False。"""
        for name in ("issue", "issue_archive", "issue_delete"):
            assert callback_notified(name, {"status": "archived"}) is False


# ══════════════════════════════════════════════════════════════════════
# 3 · framework_tool_event：别名产生与原名逐字相同的事件 / 卡片意图
# ══════════════════════════════════════════════════════════════════════


class TestAliasFrameworkEvent:
    @staticmethod
    def _card_call(tool: str, result: str):
        """跑一次 ``framework_tool_event`` ⇒ (handled, 卡片调用列表, 文本事件列表)."""
        story_card.reset_dedup()
        recorder = _CardSinkRecorder()
        set_story_card_sink(recorder)
        texts: list[tuple[str, str]] = []
        set_framework_event_sink(lambda chat, text: texts.append((chat, text)))
        reporter, adapter = _reporter()
        handled = reporter.framework_tool_event(tool, {"story_id": STORY_ID}, result=result)
        return handled, recorder.calls, texts, adapter

    @pytest.mark.parametrize(
        "alias,canonical,result,expected_event",
        [
            ("issue", "story", RESULT_CREATED, "created"),
            ("issue_archive", "story_archive", RESULT_ARCHIVED, "archived"),
            ("issue_archive", "story_archive", RESULT_REOPENED, "restored"),
        ],
    )
    def test_creation_and_archive_cards_identical(self, alias, canonical, result, expected_event):
        h_alias, cards_alias, _, _ = self._card_call(alias, result)
        h_canon, cards_canon, _, _ = self._card_call(canonical, result)
        assert h_alias is h_canon is True
        assert len(cards_alias) == len(cards_canon) == 1
        assert cards_alias[0]["event"] == cards_canon[0]["event"] == expected_event
        assert cards_alias[0]["story_id"] == cards_canon[0]["story_id"] == STORY_ID
        # 卡片意图逐字相同（同一 form 渲染结果）⇒ 别名不产生「第二种卡片」
        assert cards_alias[0]["form"] == cards_canon[0]["form"]

    def test_delete_event_text_identical(self, framework_sink):
        """``issue_delete`` 走文本事件（无卡片），文案与 ``story_delete`` 逐字相同。"""
        reporter, adapter = _reporter()
        assert reporter.framework_tool_event(
            "issue_delete", {"story_id": STORY_ID}, result=RESULT_DELETED) is True
        assert len(framework_sink) == 1
        alias_text = framework_sink[-1][1]
        assert adapter.send_text_sync.call_count == 0

        reporter2, _ = _reporter()
        assert reporter2.framework_tool_event(
            "story_delete", {"story_id": STORY_ID}, result=RESULT_DELETED) is True
        assert framework_sink[-1][1] == alias_text
        assert "已删除需求" in alias_text

    @pytest.mark.parametrize(
        "result,expected",
        [
            (RESULT_ADVANCED, True),
            (RESULT_ADVANCE_REJECTED, True),
            (RESULT_COMPLETED, True),
            (RESULT_COMPLETE_REJECTED, False),
        ],
    )
    def test_issue_flow_callback_path_is_silent_not_suppressed(
        self, framework_sink, result, expected
    ):
        """``issue_flow``：回调已发事件 ⇒ 状态层静默（返回 True 不补发）；
        回调**没**发（complete 硬拒绝）⇒ 返回 False（不被误判成「已发过」而吞掉拒绝）。"""
        reporter, _ = _reporter()
        assert reporter.framework_tool_event(
            "issue_flow", {"story_id": STORY_ID}, result=result) is expected
        assert framework_sink == [], "状态层不得补发（回调已发）"

    def test_non_persistent_actions_never_fire(self, framework_sink):
        """``issue(action="list")`` / 建 phase 仍不触发事件、不发卡片。"""
        reporter, _ = _reporter()
        recorder = _CardSinkRecorder()
        set_story_card_sink(recorder)
        for tool, result in (
            ("issue", RESULT_LISTING),
            ("issue", RESULT_CREATED_PHASE),
            ("issue_archive", RESULT_ARCHIVE_FAILED),
        ):
            assert reporter.framework_tool_event(tool, {}, result=result) is False
        assert framework_sink == []
        assert recorder.calls == []


# ══════════════════════════════════════════════════════════════════════
# 4 · tool_called / tool_done 门禁：别名与原名走同一条路
# ══════════════════════════════════════════════════════════════════════


class TestAliasProgressAndDoneRouting:
    @pytest.mark.parametrize("tool", ["issue", "story", "issue_flow", "story_flow"])
    def test_non_approval_framework_tools_emit_no_progress_line(self, tool):
        """``tool_called``：框架事件类工具**不发**普通进度灰字（别名同款）。"""
        reporter, adapter = _reporter()
        reporter.tool_called(tool, {"action": "create"})
        assert adapter.send_text_sync.call_count == 0, f"{tool} 不应输出普通进度行"

    @pytest.mark.parametrize("tool", ["issue_archive", "story_archive", "issue_delete", "story_delete"])
    def test_approval_framework_tools_keep_progress_line(self, tool):
        """审批类持久化工具保留 ⏳ 进度行（「状态先于授权卡可见」）—— 别名同款。"""
        reporter, adapter = _reporter()
        reporter.tool_called(tool, {"story_id": STORY_ID}, force=True)
        assert adapter.send_text_sync.call_count == 1, f"{tool} 必须保留审批进度行"
        assert adapter.send_text_sync.call_args[0][1].startswith("⏳")

    def test_issue_create_done_emits_same_event_as_story(self, framework_sink):
        reporter, adapter = _reporter()
        reporter.tool_done(
            "issue", {"action": "create", "entity": "story", "title": "搭建验收流水线"},
            result=RESULT_CREATED,
        )
        assert adapter.send_text_sync.call_count == 0, "框架事件不得落在进度灰字通道"
        assert len(framework_sink) == 1
        alias_text = framework_sink[-1][1]
        assert "已创建需求" in alias_text

        reporter2, _ = _reporter()
        reporter2.tool_done(
            "story", {"action": "create", "entity": "story", "title": "搭建验收流水线"},
            result=RESULT_CREATED,
        )
        assert framework_sink[-1][1] == alias_text

    def test_issue_flow_hard_reject_not_suppressed_on_force(self, framework_sink):
        """回调没发事件的拒绝分支 ⇒ **不静默**（``force`` 完成行照发，拒绝要看得见）。"""
        reporter, adapter = _reporter()
        reporter.tool_done(
            "issue_flow", {"story_id": STORY_ID}, result=RESULT_COMPLETE_REJECTED, force=True,
        )
        assert framework_sink == []
        assert adapter.send_text_sync.call_count == 1
        line = adapter.send_text_sync.call_args[0][1]
        assert "工作项流程" in line and "rejected" in line, f"拒绝完成行被误抑制：{line!r}"

    def test_issue_flow_callback_silent_on_done(self, framework_sink):
        reporter, adapter = _reporter()
        reporter.tool_done("issue_flow", {"story_id": STORY_ID}, result=RESULT_ADVANCED)
        assert framework_sink == []
        assert adapter.send_text_sync.call_count == 0

    def test_issue_list_done_is_silent(self, framework_sink):
        reporter, adapter = _reporter()
        reporter.tool_done("issue", {"action": "list"}, result=RESULT_LISTING)
        assert framework_sink == []
        assert adapter.send_text_sync.call_count == 0


# ══════════════════════════════════════════════════════════════════════
# 5 · 事件面不扩张：不新增 issue* 键、issue_approval 不扩面
# ══════════════════════════════════════════════════════════════════════


class TestEventSurfaceNotExpanded:
    def test_event_tables_keep_only_canonical_keys(self):
        """别名不抄第二套键表（入口折算，不是新增 issue* 条目）。"""
        assert all(not t.startswith("issue") for t in FRAMEWORK_EVENT_TOOLS)
        assert all(not t.startswith("issue") for t in FRAMEWORK_EVENT_CALLBACK_TOOLS)
        assert all(not t.startswith("issue") for t in _PERSISTENT_CHANGE_SIGNALS)

    def test_issue_approval_matches_story_approval(self, framework_sink):
        """``issue_approval`` 与 ``story_approval`` 一样**不在**事件面（本次不扩面）。"""
        assert "story_approval" not in FRAMEWORK_EVENT_TOOLS
        assert "issue_approval" not in FRAMEWORK_EVENT_TOOLS
        reporter, _ = _reporter()
        payload = {"approval_id": "ap-1", "approved": True}
        assert reporter.framework_tool_event(
            "story_approval", payload, result=json.dumps({"status": "approved"})) is False
        assert reporter.framework_tool_event(
            "issue_approval", payload, result=json.dumps({"status": "approved"})) is False
        assert framework_sink == []
