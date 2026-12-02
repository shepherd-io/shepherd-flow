"""需求生命周期卡片 · Story lifecycle cards —— 意图 / 落点 / 回落 / 去重。

依据：生命周期通知改卡片（内部已归档；用户已确认样式与边界）

覆盖：

1. **意图**（``gateway/story_card.py``）：创建 ⇒ ``info``；归档 ⇒ ``ok``；恢复 ⇒
   ``warning``。正文只有「名称 + 编号」，字段只有约定那几个，底部 note =
   ``操作人：X · 操作时间：YYYY-MM-DD HH:MM``。**不放按钮**、正文无「来源 /
   会话焦点」。
2. **渲染**（``feishu_card.render_rich``）：卡片 **1.0** 结构（``config`` +
   ``header`` + ``elements``，无 ``schema``），底部是 ``note``。
3. **操作人**：自动创建 ⇒ 「自动创建」；智能体调用 ⇒ ``profile.name``
   （当前「牧羊人」）；取不到 ⇒ 「智能体」（**不得**空白）。
4. **落点**：有话题锚点 ⇒ ``send_rich(reply_to=anchor, reply_in_thread=True)``；
   无锚点 ⇒ 普通发送。
5. **回落**：``send_rich`` 失败 / 没有富形态入口 ⇒ 返回 False + 日志原因
   （调用方据此走既有文本事件，消息不丢）。
6. **去重**：同一 ``chat + story + event`` 5 分钟内只发一次。
7. **状态层接线**：``framework_tool_event`` 命中 ``story`` / ``story_archive``
   ⇒ 走卡片；卡片发不出去 ⇒ 回落文本事件；``story_delete`` 仍走文本。

⚠️ ``run_feishu.py`` 有重依赖（LLM / WS Client），**不 import** ——
``_deliver_story_card`` / ``_story_card_anchor`` 用 AST 抽函数体执行
（与 ``tests/test_run_feishu_card_action.py`` 同一手法）。
"""

from __future__ import annotations

import ast
import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

import shepherd.flow.db as flow_db
from shepherd.gateway import card_topic, feishu_card, group_topic, issue_display, story_card
from shepherd.gateway.adapter_base import SendResult
from shepherd.gateway.delivery import (
    KIND_FRAMEWORK_EVENT,
    KIND_RESPONSE,
    KIND_TOOL_PROGRESS,
    DeliveryEngine,
)
from shepherd.gateway.status import (
    FeishuStatusReporter,
    get_framework_event_sink,
    get_story_card_sink,
    set_framework_event_sink,
    set_story_card_sink,
)
from shepherd.locales import LocaleManager
from shepherd.message_form import RichForm

ROOT = Path(__file__).resolve().parents[1]
RUN_FEISHU = ROOT / "src/shepherd/gateway/run_feishu.py"
SOURCE = RUN_FEISHU.read_text(encoding="utf-8")
TREE = ast.parse(SOURCE)

STORY_ID = "story-467931e7"
CHAT = "oc_demo_chat"
#: 正文里**不许**出现的两个字段（用户裁定：只留事实）
FORBIDDEN_BODY_WORDS = ("来源", "会话焦点", "焦点已", "Source", "session focus")
#: 平台形态 / 卡片结构字面量（意图层不许出现）
PLATFORM_TOKENS = ('"interactive"', "wide_screen_mode", '"elements"', "lark_md", "plain_text")


# ══════════════════════════════════════════════════════════════════════
# 0 · 测试隔离（全局态：去重表 / 话题锚点 / 注入的 sink）
# ══════════════════════════════════════════════════════════════════════


@pytest.fixture(autouse=True)
def _clean_state():
    prev_card_sink = get_story_card_sink()
    prev_event_sink = get_framework_event_sink()
    story_card.reset_dedup()
    card_topic.clear()
    group_topic.clear()
    try:
        yield
    finally:
        set_story_card_sink(prev_card_sink)
        set_framework_event_sink(prev_event_sink)
        story_card.reset_dedup()
        card_topic.clear()
        group_topic.clear()


def _form_of(card: dict) -> dict[str, str]:
    """卡片字段区 ⇒ ``{字段名: 值}``（去掉 Markdown 加粗标记）。"""
    for element in card["elements"]:
        if "fields" in element:
            out: dict[str, str] = {}
            for item in element["fields"]:
                label, _, value = item["text"]["content"].partition("\n")
                out[label.strip("*")] = value
            return out
    return {}


def _note_of(card: dict) -> str:
    note = card["elements"][-1]
    assert note["tag"] == "note", f"底部应为 note，实际 {note['tag']}"
    return note["elements"][0]["content"]


def _card_title(card: dict) -> str:
    return card["header"]["title"]["content"]


# ══════════════════════════════════════════════════════════════════════
# 1 · 意图：创建 / 归档 / 恢复
# ══════════════════════════════════════════════════════════════════════


class TestCreatedCard:
    def test_manual_creation_card(self):
        card = feishu_card.render_rich(
            story_card.created_form(
                title="牧羊人检查一下",
                story_id=STORY_ID,
                flow="需求评审",
                phases=4,
                first_phase="需求评审",
                operator=story_card.OPERATOR_AUTO,
                now="2026-12-01 20:20",
                locale="zh",
            )
        )
        assert _card_title(card) == "📋 需求已创建"
        assert card["header"]["template"] == "blue"
        assert card["elements"][0]["text"]["content"] == f"`{STORY_ID}` 牧羊人检查一下"
        assert _form_of(card) == {
            "执行流程": "需求评审（4 个阶段）",
            "下一步": "需求评审",
        }
        # 中间字段区竖向排列（一字段一行）
        field_block = next(e for e in card["elements"] if "fields" in e)
        assert all(item["is_short"] is False for item in field_block["fields"])
        assert _note_of(card) == "操作人：自动创建 · 操作时间：2026-12-01 20:20"

    def test_bare_container_says_custom(self):
        """低置信路径只建裸容器 ⇒ 执行流程「自定义」，下一步「沟通推进」。"""
        form = story_card.created_form(title="裸需求", story_id=STORY_ID, locale="zh")
        fields = _form_of(feishu_card.render_rich(form))
        assert fields["执行流程"] == "自定义"
        assert fields["下一步"] == "沟通推进"
        assert "归档" not in fields["下一步"]

    def test_body_is_key_then_name_horizontal(self):
        form = story_card.created_form(title="牧羊人检查一下", story_id=STORY_ID, locale="zh")
        assert form.body == f"`{STORY_ID}` 牧羊人检查一下"
        assert "\n" not in form.body

    def test_body_key_links_when_url_template_configured(self, monkeypatch):
        monkeypatch.setattr(
            issue_display, "_configured_template",
            lambda agent: "https://workbench.example/issues/{id}",
        )
        form = story_card.created_form(
            title="牧羊人检查一下", story_id=STORY_ID, locale="zh", agent="muyangren"
        )
        assert form.body == (
            f"[`{STORY_ID}`](https://workbench.example/issues/{STORY_ID}) 牧羊人检查一下"
        )

    def test_operator_is_profile_name(self):
        form = story_card.created_form(
            title="t", story_id=STORY_ID, operator="牧羊人", now="2026-12-01 20:20", locale="zh"
        )
        assert "操作人：牧羊人" in form.footer

    def test_empty_operator_never_blank(self):
        """操作人取不到 ⇒ 回退「智能体」（不得显示空白）。"""
        for operator in ("", None, "   "):
            form = story_card.created_form(title="t", story_id=STORY_ID, operator=operator, locale="zh")
            assert "操作人：智能体" in form.footer
            assert "操作人： " not in form.footer

    def test_no_buttons_and_no_forbidden_lines(self):
        form = story_card.created_form(
            title="t", story_id=STORY_ID, flow="f", phases=1, locale="zh"
        )
        assert form.actions == ()  # 不放按钮
        card = feishu_card.render_rich(form)
        assert "action" not in [e.get("tag") for e in card["elements"]]
        body = json.dumps(card, ensure_ascii=False)
        for word in FORBIDDEN_BODY_WORDS:
            assert word not in body, f"卡片正文出现「{word}」"

    def test_intent_is_platform_neutral(self):
        form = story_card.created_form(title="t", story_id=STORY_ID, locale="zh")
        blob = json.dumps(
            {"title": form.title, "body": form.body, "fields": form.fields,
             "status": form.status, "footer": form.footer},
            ensure_ascii=False,
        )
        for token in PLATFORM_TOKENS:
            assert token not in blob

    def test_now_defaults_to_send_time(self):
        form = story_card.created_form(title="t", story_id=STORY_ID, locale="zh")
        assert "操作时间：" in form.footer and form.footer.count("·") == 1


class TestArchivedCard:
    def test_archive_card(self):
        card = feishu_card.render_rich(
            story_card.archived_form(
                title="牧羊人检查一下",
                story_id=STORY_ID,
                status_before="done",
                operator="牧羊人",
                now="2026-12-01 20:20",
                locale="zh",
            )
        )
        assert _card_title(card) == "🗂️ 需求已归档"
        assert card["header"]["template"] == "green"
        assert _form_of(card) == {
            "归档前状态": "已完成（done）",
            "撤销方式": f"/continue {STORY_ID}",
        }
        assert _note_of(card) == "操作人：牧羊人 · 操作时间：2026-12-01 20:20"

    @pytest.mark.parametrize(
        "status,expected",
        [
            ("done", "已完成（done）"),
            ("resolved", "待确认（resolved）"),
            ("in_progress", "进行中"),
            ("assigned", "进行中"),
            ("open", "待办"),
            ("", "已归档"),
            ("weird", "已归档"),
        ],
    )
    def test_status_before_labels(self, status, expected):
        assert story_card.archived_status_label(status, "zh") == expected

    def test_archive_reason_not_in_body(self):
        """归档原因（auto:done 之类）不进正文 —— 留在日志与审计里。"""
        card = feishu_card.render_rich(
            story_card.archived_form(
                title="t", story_id=STORY_ID, status_before="done", locale="zh"
            )
        )
        assert "auto:done" not in json.dumps(card, ensure_ascii=False)

    def test_no_focus_sentence(self):
        card = feishu_card.render_rich(
            story_card.archived_form(title="t", story_id=STORY_ID, locale="zh")
        )
        body = json.dumps(card, ensure_ascii=False)
        for word in FORBIDDEN_BODY_WORDS:
            assert word not in body


class TestRestoredCard:
    def test_reopened_to_open_is_todo(self):
        card = feishu_card.render_rich(
            story_card.restored_form(
                title="t", story_id=STORY_ID, new_status="open", operator="牧羊人", locale="zh"
            )
        )
        assert _card_title(card) == "🔓 需求已恢复"
        assert card["header"]["template"] == "orange"
        assert _form_of(card)["恢复后状态"] == "待办"
        assert _form_of(card)["下一步"] == "绑定主 Flow 后开始推进"

    def test_reopened_to_in_progress(self):
        for status in ("in_progress", "assigned", ""):
            form = story_card.restored_form(
                title="t", story_id=STORY_ID, new_status=status, locale="zh"
            )
            assert _form_of(feishu_card.render_rich(form))["恢复后状态"] == "进行中"


class TestPhaseCards:
    def test_phase_advanced_vertical_and_horizontal_body(self):
        card = feishu_card.render_rich(
            story_card.phase_advanced_form(
                title="牧羊人检查一下",
                story_id=STORY_ID,
                flow="coding-flow",
                phase_num=2,
                phase_title="开发",
                next_phase="联调验收",
                operator="牧羊人",
                now="2026-12-02 09:00",
                locale="zh",
            )
        )
        assert _card_title(card) == "🚦 阶段已推进"
        assert card["elements"][0]["text"]["content"] == f"`{STORY_ID}` 牧羊人检查一下"
        assert _form_of(card) == {
            "执行流程": "coding-flow",
            "当前阶段": "Phase 2 · 开发",
            "下一步": "联调验收",
        }
        fields = next(e for e in card["elements"] if "fields" in e)["fields"]
        assert all(f["is_short"] is False for f in fields)

    def test_phase_all_done_card(self):
        card = feishu_card.render_rich(
            story_card.phase_advanced_form(
                title="牧羊人检查一下",
                story_id=STORY_ID,
                flow="coding-flow",
                all_done=True,
                operator="牧羊人",
                locale="zh",
            )
        )
        assert _card_title(card) == "✅ 阶段全部完成"
        assert card["header"]["template"] == "green"
        assert _form_of(card)["当前阶段"] == "所有阶段已完成"
        assert _form_of(card)["下一步"] == "完成需求"

    def test_phase_rejected_card(self):
        card = feishu_card.render_rich(
            story_card.phase_rejected_form(
                title="牧羊人检查一下",
                story_id=STORY_ID,
                flow="coding-flow",
                reason="还有 2 个任务未完成",
                operator="牧羊人",
                locale="zh",
            )
        )
        assert _card_title(card) == "⚠️ 阶段推进被拒"
        assert card["header"]["template"] == "orange"
        assert _form_of(card)["原因"] == "还有 2 个任务未完成"


class TestTerminalCards:
    """resolved → 等待人类确认；done → 已完成（两张卡语义不同）。"""

    def test_resolved_card_points_to_human_confirmation(self):
        card = feishu_card.render_rich(
            story_card.resolved_form(
                title="牧羊人检查一下",
                story_id=STORY_ID,
                flow="coding-flow",
                operator="牧羊人",
                now="2026-12-02 10:00",
                locale="zh",
            )
        )
        assert _card_title(card) == "✅ 执行完成 · 等待验收"
        assert card["header"]["template"] == "blue"
        assert card["elements"][0]["text"]["content"] == f"`{STORY_ID}` 牧羊人检查一下"
        assert _form_of(card) == {
            "执行流程": "coding-flow",
            "结果": "执行完成（等待验收）",
            "下一步": "点击授权卡或回复 /验收",
        }
        fields = next(e for e in card["elements"] if "fields" in e)["fields"]
        assert all(f["is_short"] is False for f in fields)
        assert _note_of(card) == "操作人：牧羊人 · 操作时间：2026-12-02 10:00"

    def test_done_card_is_green_and_mentions_archive(self):
        card = feishu_card.render_rich(
            story_card.completed_form(
                title="牧羊人检查一下",
                story_id=STORY_ID,
                flow="",
                operator="张三",
                locale="zh",
            )
        )
        assert _card_title(card) == "✅ 验收通过"
        assert card["header"]["template"] == "green"
        assert _form_of(card)["执行流程"] == "自定义"
        assert _form_of(card)["结果"] == "验收通过（done）"
        assert _form_of(card)["下一步"] == "归档以结束话题"


class TestEnglishCopy:
    def test_en_labels(self):
        card = feishu_card.render_rich(
            story_card.created_form(
                title="t", story_id=STORY_ID, flow="review", phases=2,
                first_phase="Review",
                operator="auto", now="2026-12-01 20:20", locale="en",
            )
        )
        assert _card_title(card) == "📋 Requirement created"
        assert _form_of(card) == {
            "Execution flow": "review (2 phases)",
            "Next step": "Review",
        }
        assert _note_of(card) == "Operator: auto-created · At: 2026-12-01 20:20"


# ══════════════════════════════════════════════════════════════════════
# 2 · 去重闸（进程内 LRU，键 chat + story + event）
# ══════════════════════════════════════════════════════════════════════


class TestDedupGate:
    def test_same_event_within_window_sent_once(self):
        assert story_card.claim(CHAT, STORY_ID, "created", now=1000.0) is True
        assert story_card.claim(CHAT, STORY_ID, "created", now=1000.1) is False
        assert story_card.claim(CHAT, STORY_ID, "created", now=1200.0) is False

    def test_window_expiry_allows_resend(self):
        assert story_card.claim(CHAT, STORY_ID, "created", now=1000.0) is True
        assert story_card.claim(CHAT, STORY_ID, "created", now=1000.0 + 301) is True

    def test_different_event_or_chat_or_story(self):
        assert story_card.claim(CHAT, STORY_ID, "created", now=1000.0) is True
        assert story_card.claim(CHAT, STORY_ID, "archived", now=1000.1) is True
        assert story_card.claim("oc_other", STORY_ID, "created", now=1000.2) is True
        assert story_card.claim(CHAT, "story-other", "created", now=1000.3) is True

    def test_reset_clears(self):
        story_card.claim(CHAT, STORY_ID, "created", now=1000.0)
        assert story_card.dedup_size() == 1
        story_card.reset_dedup()
        assert story_card.dedup_size() == 0
        assert story_card.claim(CHAT, STORY_ID, "created", now=1000.1) is True

    def test_release_allows_retry(self):
        assert story_card.claim(CHAT, STORY_ID, "created", now=1000.0) is True
        story_card.release(CHAT, STORY_ID, "created")
        assert story_card.claim(CHAT, STORY_ID, "created", now=1000.1) is True

    def test_expired_entries_are_pruned(self):
        story_card.claim(CHAT, STORY_ID, "created", now=1000.0)
        story_card.claim(CHAT, "story-2", "created", now=1000.0 + 400)
        assert story_card.dedup_size() == 1


# ══════════════════════════════════════════════════════════════════════
# 3 · 出口（run_feishu._deliver_story_card）· AST 抽函数体，不 import 网关
# ══════════════════════════════════════════════════════════════════════


class _RichAdapter:
    """假适配器：只观测富形态入口（target / intent / 话题参数）。"""

    def __init__(self, *, ok: bool = True, raises: Exception | None = None):
        self.ok = ok
        self.raises = raises
        self.calls: list[dict] = []

    async def send_rich(self, target, form, *, reply_to="", reply_in_thread=True):
        self.calls.append(
            {"target": target, "form": form, "reply_to": reply_to,
             "reply_in_thread": reply_in_thread}
        )
        if self.raises is not None:
            raise self.raises
        return SendResult(success=self.ok, message_id="om_card" if self.ok else "")


def _sync_run_async(coro, *args, **kwargs):
    if asyncio.iscoroutine(coro):
        return asyncio.run(coro)
    return None


def _export_ns(adapter, *, breaks: list | None = None) -> dict:
    """把 ``_story_card_anchor`` + ``_deliver_story_card`` 抽出来执行。"""
    break_log = breaks if breaks is not None else []

    def _break_tool_group(kind: str = "", target: str = "") -> None:
        break_log.append((kind, target))

    ns: dict = {
        "print": print,
        "Any": object,
        "story_card": story_card,
        "adapter": adapter,
        "card_topic": card_topic,
        "group_topic": group_topic,
        "_run_async": _sync_run_async,
        "reporter": SimpleNamespace(break_tool_group=_break_tool_group),
    }
    for name in ("_story_card_anchor", "_deliver_story_card"):
        node = next(
            n for n in TREE.body if isinstance(n, ast.FunctionDef) and n.name == name
        )
        exec(compile(ast.Module(body=[node], type_ignores=[]), f"<rf:{name}>", "exec"), ns)
    return ns


def _created_form(locale: str = "zh") -> RichForm:
    return story_card.created_form(
        title="牧羊人检查一下", story_id=STORY_ID, flow="需求评审", phases=4,
        operator=story_card.OPERATOR_AUTO, now="2026-12-01 20:20", locale=locale,
    )


class TestDeliverStoryCard:
    def test_sends_rich_form_plain_when_no_anchor(self, capsys):
        adapter = _RichAdapter()
        ns = _export_ns(adapter)
        assert ns["_deliver_story_card"](CHAT, _created_form(), event="created", story_id=STORY_ID)
        call = adapter.calls[0]
        assert call["target"] == CHAT
        assert isinstance(call["form"], RichForm)
        assert call["reply_to"] == ""  # 私聊 / 群大厅 ⇒ 主线
        out = capsys.readouterr().out
        assert f"[story-card] ok story={STORY_ID} event=created topic=no" in out

    def test_replies_into_group_topic_when_anchor_present(self):
        adapter = _RichAdapter()
        ns = _export_ns(adapter)
        with group_topic.anchor("om_topic_root"):
            assert ns["_deliver_story_card"](CHAT, _created_form(), event="created", story_id=STORY_ID)
        call = adapter.calls[0]
        assert call["reply_to"] == "om_topic_root"
        assert call["reply_in_thread"] is True

    def test_card_topic_wins_over_group_topic(self):
        adapter = _RichAdapter()
        ns = _export_ns(adapter)
        card_topic.bind("om_card_root", CHAT)
        group_topic.bind("om_group_root")
        ns["_deliver_story_card"](CHAT, _created_form(), event="created", story_id=STORY_ID)
        assert adapter.calls[0]["reply_to"] == "om_card_root"

    def test_foreign_card_topic_is_ignored(self):
        """卡片锚点属于别的会话（并发 lane 串台）⇒ 丢弃，用群话题。"""
        adapter = _RichAdapter()
        ns = _export_ns(adapter)
        card_topic.bind("om_other_chat_card", "oc_other")
        group_topic.bind("om_group_root")
        ns["_deliver_story_card"](CHAT, _created_form(), event="created", story_id=STORY_ID)
        assert adapter.calls[0]["reply_to"] == "om_group_root"

    def test_explicit_anchor_wins(self):
        adapter = _RichAdapter()
        ns = _export_ns(adapter)
        group_topic.bind("om_group_root")
        ns["_deliver_story_card"](
            CHAT, _created_form(), event="created", story_id=STORY_ID, anchor="om_explicit"
        )
        assert adapter.calls[0]["reply_to"] == "om_explicit"

    def test_send_failure_returns_false_with_reason(self, capsys):
        adapter = _RichAdapter(ok=False)
        ns = _export_ns(adapter)
        assert ns["_deliver_story_card"](CHAT, _created_form(), event="created", story_id=STORY_ID) is False
        out = capsys.readouterr().out
        assert "[story-card] fallback reason=send failed" in out

    def test_failed_send_releases_claim_for_retry(self, capsys):
        """发送失败不能把事件占死：同一个事件重试必须还能发出去。"""
        adapter = _RichAdapter(ok=False)
        ns = _export_ns(adapter)
        assert ns["_deliver_story_card"](CHAT, _created_form(), event="created", story_id=STORY_ID) is False
        adapter.ok = True
        assert ns["_deliver_story_card"](CHAT, _created_form(), event="created", story_id=STORY_ID) is True
        assert len(adapter.calls) == 2

    def test_exception_returns_false_with_reason(self, capsys):
        adapter = _RichAdapter(raises=RuntimeError("card api denied"))
        ns = _export_ns(adapter)
        assert ns["_deliver_story_card"](CHAT, _created_form(), event="created", story_id=STORY_ID) is False
        out = capsys.readouterr().out
        assert "[story-card] fallback reason=RuntimeError: card api denied" in out

    def test_missing_rich_entry_returns_false(self, capsys):
        ns = _export_ns(SimpleNamespace())  # 适配器没有富形态入口
        assert ns["_deliver_story_card"](CHAT, _created_form(), event="created", story_id=STORY_ID) is False
        assert "[story-card] fallback reason=no rich entry" in capsys.readouterr().out

    def test_duplicate_event_sent_once(self, capsys):
        adapter = _RichAdapter()
        ns = _export_ns(adapter)
        assert ns["_deliver_story_card"](CHAT, _created_form(), event="created", story_id=STORY_ID)
        # 第二次同一事件：视为「已处理」（True），但**不再发**
        assert ns["_deliver_story_card"](CHAT, _created_form(), event="created", story_id=STORY_ID)
        assert len(adapter.calls) == 1
        assert "[story-card] dup skipped" in capsys.readouterr().out

    def test_tool_group_is_broken_after_success(self):
        adapter = _RichAdapter()
        breaks: list = []
        ns = _export_ns(adapter, breaks=breaks)
        ns["_deliver_story_card"](CHAT, _created_form(), event="created", story_id=STORY_ID)
        assert breaks == [("story_card", CHAT)]

    def test_failed_send_does_not_break_group(self):
        adapter = _RichAdapter(ok=False)
        breaks: list = []
        ns = _export_ns(adapter, breaks=breaks)
        ns["_deliver_story_card"](CHAT, _created_form(), event="created", story_id=STORY_ID)
        assert breaks == []

    def test_empty_chat_is_noop(self):
        adapter = _RichAdapter()
        ns = _export_ns(adapter)
        assert ns["_deliver_story_card"]("", _created_form(), event="created", story_id=STORY_ID) is False
        assert adapter.calls == []


# ══════════════════════════════════════════════════════════════════════
# 4 · 状态层接线：framework_tool_event ⇒ 卡片 / 回落文本
# ══════════════════════════════════════════════════════════════════════


RESULT_CREATED = json.dumps(
    {
        "created": "story",
        "id": STORY_ID,
        "title": "搭建验收流水线",
        "status": "open",
        "flow": "create-agent-flow",
        "phases_created": 6,
        "phases": [{"title": "需求分析", "sequence": 1}],
    },
    ensure_ascii=False,
)
RESULT_ARCHIVED = json.dumps(
    {"status": "archived", "story_id": STORY_ID, "story_title": "检查归档",
     "archived_from_status": "done", "focus_unbound": True},
    ensure_ascii=False,
)
RESULT_REOPENED = json.dumps(
    {"status": "reopened", "story_id": STORY_ID, "story_title": "检查归档",
     "new_status": "open", "focus_bound": True},
    ensure_ascii=False,
)
RESULT_DELETED = json.dumps(
    {"status": "deleted", "story_id": STORY_ID, "approval_id": "ap-1"},
    ensure_ascii=False,
)


class _CardSinkRecorder:
    """假出站口：记录 (chat, form, event, story_id)，按需成功 / 失败。"""

    def __init__(self, ok: bool = True):
        self.ok = ok
        self.calls: list[dict] = []

    def __call__(self, chat_id, form, *, event="", story_id=""):
        self.calls.append(
            {"chat_id": chat_id, "form": form, "event": event, "story_id": story_id}
        )
        return self.ok


@pytest.fixture
def reporter():
    return FeishuStatusReporter("zh", adapter=MagicMock(), chat_id=CHAT)


class TestReporterCardPath:
    def test_create_event_goes_to_card(self, reporter):
        sink = _CardSinkRecorder()
        set_story_card_sink(sink)
        assert reporter.framework_tool_event("story", {"action": "create"}, result=RESULT_CREATED) is True
        assert len(sink.calls) == 1
        call = sink.calls[0]
        assert (call["chat_id"], call["event"], call["story_id"]) == (CHAT, "created", STORY_ID)
        card = feishu_card.render_rich(call["form"])
        assert _card_title(card) == "📋 需求已创建"
        assert card["header"]["template"] == "blue"
        assert _form_of(card)["执行流程"] == "create-agent-flow（6 个阶段）"
        assert _form_of(card)["下一步"] == "需求分析"

    def test_operator_name_flows_into_note(self, reporter):
        reporter.operator_name = "牧羊人"
        sink = _CardSinkRecorder()
        set_story_card_sink(sink)
        reporter.framework_tool_event("story", {"action": "create"}, result=RESULT_CREATED)
        assert _note_of(feishu_card.render_rich(sink.calls[0]["form"])).startswith("操作人：牧羊人")

    def test_missing_operator_falls_back(self, reporter):
        reporter.operator_name = ""
        sink = _CardSinkRecorder()
        set_story_card_sink(sink)
        reporter.framework_tool_event("story", {"action": "create"}, result=RESULT_CREATED)
        assert _note_of(feishu_card.render_rich(sink.calls[0]["form"])).startswith("操作人：智能体")

    def test_archive_event_card(self, reporter):
        sink = _CardSinkRecorder()
        set_story_card_sink(sink)
        reporter.framework_tool_event("story_archive", {"story_id": STORY_ID}, result=RESULT_ARCHIVED)
        assert sink.calls[0]["event"] == "archived"
        card = feishu_card.render_rich(sink.calls[0]["form"])
        assert _card_title(card) == "🗂️ 需求已归档"
        assert card["header"]["template"] == "green"
        assert _form_of(card)["归档前状态"] == "已完成（done）"

    def test_reopen_event_card(self, reporter):
        sink = _CardSinkRecorder()
        set_story_card_sink(sink)
        reporter.framework_tool_event("story_archive", {"story_id": STORY_ID}, result=RESULT_REOPENED)
        assert sink.calls[0]["event"] == "restored"
        card = feishu_card.render_rich(sink.calls[0]["form"])
        assert _card_title(card) == "🔓 需求已恢复"
        assert card["header"]["template"] == "orange"
        assert _form_of(card)["恢复后状态"] == "待办"

    def test_no_card_for_delete(self, reporter):
        """``story_delete`` 不在本次范围 ⇒ 仍走文本事件（形态不变）。"""
        sent: list[tuple[str, str]] = []
        set_framework_event_sink(lambda chat, text: sent.append((chat, text)))
        sink = _CardSinkRecorder()
        set_story_card_sink(sink)
        assert reporter.framework_tool_event("story_delete", {"story_id": STORY_ID}, result=RESULT_DELETED) is True
        assert sink.calls == []
        assert sent and sent[0][0] == CHAT

    def test_card_failure_falls_back_to_text(self, reporter):
        """卡片发不出去 ⇒ 回落既有文本事件（消息绝不丢）。"""
        sent: list[tuple[str, str]] = []
        set_framework_event_sink(lambda chat, text: sent.append((chat, text)))
        set_story_card_sink(_CardSinkRecorder(ok=False))
        assert reporter.framework_tool_event("story", {"action": "create"}, result=RESULT_CREATED) is True
        assert len(sent) == 1 and sent[0][0] == CHAT
        assert "已创建需求" in sent[0][1]

    def test_no_sink_falls_back_to_text(self, reporter):
        sent: list[tuple[str, str]] = []
        set_framework_event_sink(lambda chat, text: sent.append((chat, text)))
        # 未注入卡片出口（非飞书网关 / 测试）⇒ 文本事件
        assert reporter.framework_tool_event("story_archive", {"story_id": STORY_ID}, result=RESULT_ARCHIVED) is True
        assert len(sent) == 1 and "已归档需求" in sent[0][1]

    def test_sink_exception_falls_back_to_text(self, reporter, capsys):
        sent: list[tuple[str, str]] = []
        set_framework_event_sink(lambda chat, text: sent.append((chat, text)))

        def _boom(*args, **kwargs):
            raise RuntimeError("boom")

        set_story_card_sink(_boom)
        assert reporter.framework_tool_event("story", {"action": "create"}, result=RESULT_CREATED) is True
        assert len(sent) == 1
        assert "[story-card] ⚠️ sink failed" in capsys.readouterr().out

    def test_non_persistent_results_keep_progress_line(self, reporter):
        """非持久变更（list 等）⇒ 不是事件，也不发卡片。"""
        sink = _CardSinkRecorder()
        set_story_card_sink(sink)
        listing = json.dumps({"stories": [], "count": 0}, ensure_ascii=False)
        assert reporter.framework_tool_event("story", {"action": "list"}, result=listing) is False
        assert sink.calls == []


# ══════════════════════════════════════════════════════════════════════
# 5 · 端到端：真建 Story ⇒ 真跑 _notify_story_auto_created ⇒ 卡片
# ══════════════════════════════════════════════════════════════════════


@pytest.fixture
def flow_env(tmp_path, monkeypatch):
    """临时 flow.db（不碰 $SHEPHERD_HOME）· Temp flow DB for the e2e case."""
    db_path = str(tmp_path / "flow.db")
    monkeypatch.setattr(flow_db, "DB_PATH", db_path)
    monkeypatch.setattr(flow_db, "FLOW_DB_PATH", db_path)
    flow_db.ensure_schema()
    return SimpleNamespace(db_path=db_path)


class _FeishuFakeAdapter:
    """飞书适配器假件（**平台边界**观测：富形态与文本两条腿都记下来）。"""

    def __init__(self, *, rich_ok: bool = True):
        self.rich_ok = rich_ok
        self.rich_calls: list[dict] = []
        self.text_calls: list[dict] = []

    async def send_rich(self, target, form, *, reply_to="", reply_in_thread=True):
        self.rich_calls.append(
            {"target": target, "form": form, "reply_to": reply_to,
             "reply_in_thread": reply_in_thread}
        )
        return SendResult(success=self.rich_ok, message_id="om_card" if self.rich_ok else "")

    async def send_message(self, target, content, msg_type="text", **kwargs):
        self.text_calls.append({"target": target, "content": content, "msg_type": msg_type})
        return SendResult(success=True, message_id=f"om_text_{len(self.text_calls)}")


class _TextOnlyFakeAdapter:
    """没有富形态入口的适配器（模拟「卡片这条路不存在」）。"""

    def __init__(self):
        self.text_calls: list[dict] = []

    async def send_message(self, target, content, msg_type="text", **kwargs):
        self.text_calls.append({"target": target, "content": content, "msg_type": msg_type})
        return SendResult(success=True, message_id=f"om_text_{len(self.text_calls)}")


def _auto_created_ns(adapter) -> dict:
    """真 ``_notify_story_auto_created`` + 真出口 + 假适配器。"""
    ns: dict = {
        "print": print,
        "Any": object,
        "flow_db": flow_db,
        "story_card": story_card,
        "reporter": SimpleNamespace(locales=LocaleManager("zh")),
        "adapter": adapter,
        "card_topic": card_topic,
        "group_topic": group_topic,
        "_run_async": _sync_run_async,
        # 文本回落走真投递层（形态 post+md，与改造前逐字一致）
        "DeliveryEngine": DeliveryEngine,
        "_DELIVERY_ENGINE": DeliveryEngine(),
        "_ADAPTER_UNSET": object(),
        "KIND_FRAMEWORK_EVENT": KIND_FRAMEWORK_EVENT,
        "KIND_TOOL_PROGRESS": KIND_TOOL_PROGRESS,
        "KIND_RESPONSE": KIND_RESPONSE,
    }
    nodes = {n.name: n for n in TREE.body if isinstance(n, ast.FunctionDef)}
    for name in (
        "_story_card_anchor",
        "_deliver_story_card",
        "_deliver_out",
        "_notify_story_auto_created",
    ):
        exec(compile(ast.Module(body=[nodes[name]], type_ignores=[]), f"<rf:{name}>", "exec"), ns)
    return ns


class TestAutoCreatedEndToEnd:
    def test_auto_created_sends_card(self, flow_env):
        """⭐ 自动创建 ⇒ 蓝色卡片（字段「流程 / 下一步」，note「操作人：自动创建」）。"""
        adapter = _FeishuFakeAdapter()
        ns = _auto_created_ns(adapter)

        story = flow_db.create_story(
            title="验收：生命周期卡片", flow="create-agent-flow", user_id="human-1"
        )
        flow_db.create_phase(story.id, "需求分析", 1)
        flow_db.create_phase(story.id, "开发", 2)

        ns["_notify_story_auto_created"](CHAT, story.id)

        assert adapter.text_calls == [], "卡片成功时不得再发文本（同一条事件只发一次）"
        assert len(adapter.rich_calls) == 1
        call = adapter.rich_calls[0]
        assert call["target"] == CHAT
        assert call["reply_to"] == ""  # 私聊 / 群大厅 ⇒ 主线
        assert call["reply_in_thread"] is True
        card = feishu_card.render_rich(call["form"])
        assert _card_title(card) == "📋 需求已创建"
        assert card["header"]["template"] == "blue"
        assert _form_of(card) == {
            "执行流程": "create-agent-flow（2 个阶段）",
            "下一步": "需求分析",
        }
        assert _note_of(card).startswith("操作人：自动创建 · 操作时间：")
        assert story.id in card["elements"][0]["text"]["content"]
        # 只做 1.0：没有 schema，底部是 note（主体里不再有第二个 note）
        assert "schema" not in json.dumps(card, ensure_ascii=False)
        assert "note" not in [e.get("tag") for e in card["elements"][:-1]]

    def test_auto_created_card_in_topic(self, flow_env):
        """群话题里触发 ⇒ 卡片落回**同一话题**（reply + reply_in_thread）。"""
        adapter = _FeishuFakeAdapter()
        ns = _auto_created_ns(adapter)
        story = flow_db.create_story(title="话题内创建", user_id="human-1")
        with group_topic.anchor("om_topic_root"):
            ns["_notify_story_auto_created"](CHAT, story.id)
        assert adapter.rich_calls[0]["reply_to"] == "om_topic_root"

    def test_bare_container_card_says_custom(self, flow_env):
        adapter = _FeishuFakeAdapter()
        ns = _auto_created_ns(adapter)
        story = flow_db.create_story(title="裸需求", user_id="human-1")
        ns["_notify_story_auto_created"](CHAT, story.id)
        card = feishu_card.render_rich(adapter.rich_calls[0]["form"])
        fields = _form_of(card)
        assert fields["执行流程"] == "自定义"
        assert fields["下一步"] == "沟通推进"

    def test_card_unavailable_falls_back_to_text(self, flow_env, capsys):
        """适配器没有富形态入口 ⇒ 回落文本框架事件（post+md），消息不丢。"""
        adapter = _TextOnlyFakeAdapter()
        ns = _auto_created_ns(adapter)
        story = flow_db.create_story(
            title="回落验收", flow="create-agent-flow", user_id="human-1"
        )
        ns["_notify_story_auto_created"](CHAT, story.id)
        assert len(adapter.text_calls) == 1
        assert adapter.text_calls[0]["msg_type"] == "markdown"  # framework_event ⇒ post+md
        assert "已自动创建需求" in adapter.text_calls[0]["content"]
        assert "[story-card] fallback reason=no rich entry" in capsys.readouterr().out

    def test_card_send_failure_falls_back_to_text(self, flow_env, capsys):
        adapter = _FeishuFakeAdapter(rich_ok=False)
        ns = _auto_created_ns(adapter)
        story = flow_db.create_story(title="失败回落", user_id="human-1")
        ns["_notify_story_auto_created"](CHAT, story.id)
        assert len(adapter.text_calls) == 1
        assert adapter.text_calls[0]["msg_type"] == "markdown"
        assert "[story-card] fallback reason=send failed" in capsys.readouterr().out

    def test_duplicate_auto_create_notified_once(self, flow_env):
        """自动创建与工具创建同时触发 ⇒ 同一事件只发一次（去重闸）。"""
        adapter = _FeishuFakeAdapter()
        ns = _auto_created_ns(adapter)
        story = flow_db.create_story(title="去重验收", user_id="human-1")
        ns["_notify_story_auto_created"](CHAT, story.id)
        ns["_notify_story_auto_created"](CHAT, story.id)
        assert len(adapter.rich_calls) == 1
        assert adapter.text_calls == []
