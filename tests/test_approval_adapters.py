"""审批适配器单测 · Unit tests for FeishuApprovalAdapter (approval/adapters.py).

覆盖 · Coverage:
- build_card：P0 header red / P1 orange；按钮 value 含 shepherd_action + approval_id
- parse_callback：dict value / str value（JSON 字符串）双形态兼容
- parse_callback 无效输入（非 approve/reject / 坏 JSON / 非 dict）
- send_approval_request / send_approval_resolved 调用 send_message_fn
"""

import json

import pytest

from src.shepherd.approval.engine import ApprovalRequest
from src.shepherd.approval.adapters import (
    ApprovalCallback,
    FeishuApprovalAdapter,
)


def make_req(risk_level="P1", action="config.modify", target="config.yaml",
             requester="agent:muyangren", chat_id="oc_1", context=None):
    return ApprovalRequest(
        id="apv-test-1",
        action=action,
        target=target,
        risk_level=risk_level,
        requester=requester,
        chat_id=chat_id,
        context=json.dumps(context) if context else "",
        created_at="2026-08-22 10:00:00",
    )


# ── 卡片构建 · Card building ──

class TestBuildCard:
    def test_p0_card_uses_red_header(self):
        card = FeishuApprovalAdapter.build_card(make_req(risk_level="P0"))
        assert card["header"]["template"] == "red"
        # P0 风险标签在 markdown 正文中
        assert "P0" in card["elements"][0]["content"]

    def test_p1_card_uses_orange_header(self):
        card = FeishuApprovalAdapter.build_card(make_req(risk_level="P1"))
        assert card["header"]["template"] == "orange"

    def test_p2_card_uses_orange_header(self):
        card = FeishuApprovalAdapter.build_card(make_req(risk_level="P2"))
        assert card["header"]["template"] == "orange"

    def test_button_values_contain_shepherd_action(self):
        card = FeishuApprovalAdapter.build_card(make_req())
        actions = card["elements"][1]["actions"]
        assert len(actions) == 2
        value0 = json.loads(actions[0]["value"])
        value1 = json.loads(actions[1]["value"])
        assert value0 == {"shepherd_action": "approve", "approval_id": "apv-test-1"}
        assert value1 == {"shepherd_action": "reject", "approval_id": "apv-test-1"}

    def test_card_contains_action_target_requester(self):
        card = FeishuApprovalAdapter.build_card(
            make_req(context={"story_id": "s1", "reason": "cleanup"})
        )
        content = card["elements"][0]["content"]
        assert "config.modify" in content
        assert "config.yaml" in content
        assert "agent:muyangren" in content
        assert "story_id" in content  # context 摘要注入

    def test_card_wide_screen_mode(self):
        card = FeishuApprovalAdapter.build_card(make_req())
        assert card["config"]["wide_screen_mode"] is True


# ── 回调翻译 · Callback parsing ──

class TestParseCallback:
    def _raw(self, value):
        return {
            "event": {
                "type": "card.action.trigger",
                "action": {"value": value, "tag": "button"},
                "operator": {"open_id": "ou_user1"},
            }
        }

    def test_parse_dict_value(self):
        cb = FeishuApprovalAdapter().parse_callback(
            self._raw({"shepherd_action": "approve", "approval_id": "apv-1"})
        )
        assert cb == ApprovalCallback(approval_id="apv-1", action="approve", decided_by="ou_user1")

    def test_parse_str_value_json(self):
        """旧版卡片 JSON 字符串 value 兼容."""
        cb = FeishuApprovalAdapter().parse_callback(
            self._raw(json.dumps({"shepherd_action": "reject", "approval_id": "apv-2"}))
        )
        assert cb is not None
        assert cb.approval_id == "apv-2"
        assert cb.action == "reject"
        assert cb.decided_by == "ou_user1"

    def test_parse_str_value_json_double_encoded(self):
        """飞书双重编码 value（str 内容还是被转义的 JSON）→ 循环剥层解析成功."""
        cb = FeishuApprovalAdapter().parse_callback(
            self._raw(json.dumps(json.dumps(
                {"shepherd_action": "approve", "approval_id": "apv-2b"}
            )))
        )
        assert cb is not None
        assert cb.approval_id == "apv-2b"
        assert cb.action == "approve"
        assert cb.decided_by == "ou_user1"

    def test_parse_str_value_json_triple_encoded(self):
        """三重编码 value（极端兜底）→ 仍能剥到 dict."""
        cb = FeishuApprovalAdapter().parse_callback(
            self._raw(json.dumps(json.dumps(json.dumps(
                {"shepherd_action": "reject", "approval_id": "apv-2c"}
            ))))
        )
        assert cb is not None
        assert cb.approval_id == "apv-2c"
        assert cb.action == "reject"

    def test_parse_unknown_action_returns_none(self):
        """闭集外的动作（approve_session 已是 0.8.0 合法动作）仍返回 None."""
        cb = FeishuApprovalAdapter().parse_callback(
            self._raw({"shepherd_action": "approve_everything", "approval_id": "apv-3"})
        )
        assert cb is None

    def test_parse_no_shepherd_action_returns_none(self):
        """非审批卡片（如旧 story delete 的 button）返回 None → 走旧逻辑."""
        cb = FeishuApprovalAdapter().parse_callback(
            self._raw({"button": "approve", "approval_id": "apv-4"})
        )
        assert cb is None

    def test_parse_missing_approval_id_returns_none(self):
        cb = FeishuApprovalAdapter().parse_callback(
            self._raw({"shepherd_action": "approve"})
        )
        assert cb is None

    def test_parse_bad_json_string_returns_none(self):
        cb = FeishuApprovalAdapter().parse_callback(self._raw("not-json{{{"))
        assert cb is None

    def test_parse_non_dict_value_returns_none(self):
        cb = FeishuApprovalAdapter().parse_callback(self._raw(["a", "b"]))
        assert cb is None

    def test_parse_operator_fallback_user_id(self):
        raw = {
            "event": {
                "action": {"value": {"shepherd_action": "approve", "approval_id": "apv-5"}},
                "operator": {"user_id": "ou_uid_fallback"},
            }
        }
        cb = FeishuApprovalAdapter().parse_callback(raw)
        assert cb is not None
        assert cb.decided_by == "ou_uid_fallback"

    def test_parse_operator_missing_decided_by_empty(self):
        raw = {
            "event": {
                "action": {"value": {"shepherd_action": "approve", "approval_id": "apv-6"}},
                "operator": {},
            }
        }
        cb = FeishuApprovalAdapter().parse_callback(raw)
        assert cb is not None
        assert cb.decided_by == ""


# ── 归一化 · _normalize_value ──

class TestNormalizeValue:
    def test_dict_passthrough(self):
        d = {"shepherd_action": "approve", "approval_id": "x"}
        assert FeishuApprovalAdapter._normalize_value(d) == d

    def test_single_encoded_json_str(self):
        """单层 JSON 字符串 → dict."""
        assert FeishuApprovalAdapter._normalize_value(
            json.dumps({"shepherd_action": "approve", "approval_id": "x"})
        ) == {"shepherd_action": "approve", "approval_id": "x"}

    def test_double_encoded_json_str(self):
        """双重编码（str 内容还是被转义的 JSON）→ 循环剥层到 dict."""
        assert FeishuApprovalAdapter._normalize_value(
            json.dumps(json.dumps({"shepherd_action": "approve", "approval_id": "x"}))
        ) == {"shepherd_action": "approve", "approval_id": "x"}

    def test_triple_encoded_json_str(self):
        """三重编码 → 3 层循环仍能剥到 dict."""
        assert FeishuApprovalAdapter._normalize_value(
            json.dumps(json.dumps(json.dumps(
                {"shepherd_action": "approve", "approval_id": "x"}
            )))
        ) == {"shepherd_action": "approve", "approval_id": "x"}

    def test_non_json_str_returns_str(self):
        """非 JSON 字符串 → 返回原串（调用方 isinstance dict 兜底丢弃，不抛异常）."""
        assert FeishuApprovalAdapter._normalize_value("not-json{{{") == "not-json{{{"

    def test_plain_string_inside_json_returns_str(self):
        """JSON 编码的普通字符串（如 '"hello"'）→ 剥一层后是 str → 返回 str."""
        assert FeishuApprovalAdapter._normalize_value(json.dumps("hello")) == "hello"

    def test_none_returns_empty_dict(self):
        assert FeishuApprovalAdapter._normalize_value(None) == {}

    def test_list_passthrough(self):
        assert FeishuApprovalAdapter._normalize_value(["a", "b"]) == ["a", "b"]

    def test_int_passthrough(self):
        assert FeishuApprovalAdapter._normalize_value(12345) == 12345


# ── 发送 · Send ──

class TestSend:
    @pytest.mark.asyncio
    async def test_send_approval_request_carries_intent(self):
        """⭐ 出口收的是**意图**（形态由平台决定）—— 审批层不再自建卡片 JSON.

        改造前：审批层拼卡片 JSON 并自己传 ``msg_type='interactive'``；
        改造后（Flute-7）：只交「标题 / 正文 / 语义状态 / 动作」给通道入口。
        """
        sent = []

        async def fake_send_rich(chat_id, form):
            sent.append((chat_id, form))

        adapter = FeishuApprovalAdapter(fake_send_rich)
        ok = await adapter.send_approval_request("oc_1", make_req())
        assert ok is True
        assert len(sent) == 1
        chat_id, form = sent[0]
        assert chat_id == "oc_1"

        from src.shepherd.message_form import RichForm

        assert isinstance(form, RichForm)
        assert form.kind == "approval"
        assert [a.action for a in form.actions] == ["approve", "reject"]
        assert [a.payload["approval_id"] for a in form.actions] == ["apv-test-1"] * 2
        assert "config.modify" in form.body and "config.yaml" in form.body
        # 平台形态名 / 卡片结构**不在本层**（渲染在飞书侧）
        assert "interactive" not in repr(form)
        assert "wide_screen_mode" not in repr(form)

    @pytest.mark.asyncio
    async def test_send_approval_request_follows_topic(self):
        """有话题锚点 ⇒ 审批卡的富形态出口收到 ``reply_to``（挂进本轮话题）."""
        calls = []

        async def fake_send_rich(chat_id, form, *, reply_to=""):
            calls.append((chat_id, reply_to))

        adapter = FeishuApprovalAdapter(
            fake_send_rich, reply_to_fn=lambda: "om_topic_root"
        )
        ok = await adapter.send_approval_request("oc_1", make_req())
        assert ok is True
        assert calls == [("oc_1", "om_topic_root")]

    @pytest.mark.asyncio
    async def test_send_approval_request_without_topic_keeps_two_arg_call(self):
        """无话题 + 旧两参出口 ⇒ 不传 ``reply_to``（兼容历史出口）."""
        calls = []

        async def fake_send_rich(chat_id, form):
            calls.append((chat_id, form))

        adapter = FeishuApprovalAdapter(fake_send_rich, reply_to_fn=lambda: "")
        ok = await adapter.send_approval_request("oc_1", make_req())
        assert ok is True
        assert len(calls) == 1

    @pytest.mark.asyncio
    async def test_send_request_no_chat_id_and_no_home_returns_false(self):
        """无会话目标 **且** 没配 home channel ⇒ False（fail-closed 不变）。

        回落行为（无会话 ⇒ 回落到 home channel / 告警 / 留痕）见
        ``tests/test_approval_no_session_fallback.py``；这里显式注入「未配
        home channel」，免得断言依赖跑测试那台机器的 profile.yaml。
        """
        adapter = FeishuApprovalAdapter(lambda *a, **k: None, home_channel_fn=lambda: "")
        assert await adapter.send_approval_request("", make_req()) is False

    @pytest.mark.asyncio
    async def test_send_request_no_sender_returns_false(self):
        adapter = FeishuApprovalAdapter(None)
        assert await adapter.send_approval_request("oc_1", make_req()) is False

    @pytest.mark.asyncio
    async def test_send_resolved_approved(self):
        """v2: approved 复述消息已废弃 — 卡片更新即最终展示，不发额外消息."""
        sent = []

        async def fake_send(chat_id, content, msg_type="text"):
            sent.append((chat_id, content, msg_type))

        adapter = FeishuApprovalAdapter(fake_send)
        req = make_req()
        req.status = "approved"
        await adapter.send_approval_resolved("oc_1", req)
        assert sent == [], "approved 后不得再发复述消息（resolved card 已展示决策）"

    @pytest.mark.asyncio
    async def test_send_resolved_rejected(self):
        """v2: rejected 复述消息已废弃 — 不发额外消息."""
        sent = []

        async def fake_send(chat_id, content, msg_type="text"):
            sent.append((chat_id, content, msg_type))

        adapter = FeishuApprovalAdapter(fake_send)
        req = make_req()
        req.status = "rejected"
        await adapter.send_approval_resolved("oc_1", req)
        assert sent == [], "rejected 后不得再发复述消息（resolved card 已展示决策）"

    @pytest.mark.asyncio
    async def test_send_resolved_timeout(self):
        """v2: timeout 复述消息已废弃 — 不发额外消息."""
        sent = []

        async def fake_send(chat_id, content, msg_type="text"):
            sent.append((chat_id, content, msg_type))

        adapter = FeishuApprovalAdapter(fake_send)
        req = make_req()
        req.status = "timeout"
        await adapter.send_approval_resolved("oc_1", req)
        assert sent == [], "timeout 后不得再发复述消息"

    @pytest.mark.asyncio
    async def test_send_resolved_pending_noop(self):
        sent = []

        async def fake_send(chat_id, content, msg_type="text"):
            sent.append((chat_id, content, msg_type))

        adapter = FeishuApprovalAdapter(fake_send)
        await adapter.send_approval_resolved("oc_1", make_req())  # pending → 不发
        assert sent == []


# ── 已决策卡 · Resolved card (v2: 标题去重 + 三段式) ──

def _note_text(card) -> str:
    """已决策卡底部 note 文案（三段式的第三段）."""
    note = card["elements"][-1]
    assert note["tag"] == "note", f"底部必须是 note: {note}"
    return note["elements"][0]["content"]


class TestBuildResolvedCard:
    def test_approved_title_single_checkmark(self):
        """标题无重复符号：`✅ 已批准`（单 ✅，不出现 `✅ ✅`）."""
        from src.shepherd.locales import LocaleManager

        card = FeishuApprovalAdapter.build_resolved_card(
            decision="approve", decided_by="ou_x", locale="zh"
        )
        title = card["header"]["title"]["content"]
        assert title == LocaleManager("zh").t("approval.approved")
        assert title.count("✅") == 1, f"标题不得重复 ✅: {title!r}"
        assert "✅ ✅" not in title

    def test_rejected_title_single_cross(self):
        card = FeishuApprovalAdapter.build_resolved_card(decision="reject", decided_by="ou_x")
        title = card["header"]["title"]["content"]
        assert title.count("❌") == 1, f"标题不得重复 ❌: {title!r}"
        assert "❌ ❌" not in title

    def test_original_title_kept_after_decision_label(self):
        """原标题接在决策标签之后（同一会话里能认出是哪张卡），不是替换掉."""
        from src.shepherd.locales import LocaleManager

        card = FeishuApprovalAdapter.build_resolved_card(
            decision="approve", title="⚠️ 确认删除 Story？", locale="zh"
        )
        title = card["header"]["title"]["content"]
        assert title.startswith(LocaleManager("zh").t("approval.approved"))
        assert "确认删除 Story？" in title

    def test_approved_by_locale(self):
        """文案纯单语（docs/design/i18n.md）：zh「审批人」/ en「Approver」."""
        card = FeishuApprovalAdapter.build_resolved_card(
            decision="approve", decided_by="user", locale="zh"
        )
        content = _note_text(card)
        assert "审批人" in content
        assert "Approver:" not in content  # 运行时单语言：zh 不混排英文
        assert "user" in content

        card_en = FeishuApprovalAdapter.build_resolved_card(
            decision="approve", decided_by="Approver", locale="en"
        )
        content_en = _note_text(card_en)
        assert "Approver:" in content_en
        assert "审批人" not in content_en
        assert "Approver" in content_en

    def test_decided_by_fallback_dash(self):
        card = FeishuApprovalAdapter.build_resolved_card(decision="approve", locale="zh")
        assert "—" in _note_text(card)

    def test_note_carries_approver_and_callback_time(self):
        """底部 = 审批人 · 审批时间（YYYY-MM-DD HH:MM）—— 三段式的第三段."""
        card = FeishuApprovalAdapter.build_resolved_card(
            decision="approve", decided_by="张三", decided_at="2026-12-01 17:20", locale="zh"
        )
        note = _note_text(card)
        assert "审批人：张三" in note
        assert "审批时间：2026-12-01 17:20" in note
        assert " · " in note

    def test_note_accepts_datetime(self):
        from datetime import datetime

        card = FeishuApprovalAdapter.build_resolved_card(
            decision="reject", decided_by="x", decided_at=datetime(2026, 12, 1, 7, 5), locale="zh"
        )
        assert "审批时间：2026-12-01 07:05" in _note_text(card)

    def test_pending_card_has_no_note(self):
        """待决策卡没有底部（底部只在已决策卡出现）."""
        card = FeishuApprovalAdapter.build_card(make_req())
        assert all(e.get("tag") != "note" for e in card["elements"])

    def test_no_buttons_after_decision(self):
        card = FeishuApprovalAdapter.build_resolved_card(decision="approve", locale="zh")
        assert all(e.get("tag") != "action" for e in card["elements"])


# ── Story 删除专用卡 · Story delete card ──

class TestStoryDeleteCard:
    def _story_req(self):
        return ApprovalRequest(
            id="apv-story-1",
            action="story.delete",
            target="Story s1",
            risk_level="P0",
            requester="agent:muyangren",
            chat_id="oc_1",
            context=json.dumps({
                "story_id": "s1",
                "story_title": "My Story",
                "reason": "cleanup",
            }),
            created_at="2026-08-22 10:00:00",
        )

    def test_story_delete_card_copy(self):
        """卡片文案走 locales 单语（docs/design/i18n.md）：默认 en 全英文."""
        card = FeishuApprovalAdapter.build_card(self._story_req())
        assert card["header"]["template"] == "red"
        assert card["header"]["title"]["content"] == "⚠️ Confirm Delete?"
        content = card["elements"][0]["content"]
        assert "My Story" in content
        assert "`s1`" in content
        assert "cleanup" in content
        assert "permanently delete" in content

    def test_story_delete_card_buttons_match_legacy(self):
        card = FeishuApprovalAdapter.build_card(self._story_req())
        actions = card["elements"][1]["actions"]
        assert len(actions) == 2
        assert actions[0]["text"]["content"] == "✅ Confirm"
        assert actions[1]["text"]["content"] == "❌ Cancel"
        # value 走新引擎回调路径（shepherd_action + approval_id）
        v0 = json.loads(actions[0]["value"])
        v1 = json.loads(actions[1]["value"])
        assert v0 == {"shepherd_action": "approve", "approval_id": "apv-story-1"}
        assert v1 == {"shepherd_action": "reject", "approval_id": "apv-story-1"}

    def test_story_delete_card_no_reason(self):
        req = self._story_req()
        req.context = json.dumps({"story_id": "s1", "story_title": "My Story"})
        card = FeishuApprovalAdapter.build_card(req)
        assert "No reason given" in card["elements"][0]["content"]

    def test_story_delete_card_title_fallback_to_target(self):
        req = self._story_req()
        req.context = json.dumps({"story_id": "s1", "reason": "x"})
        card = FeishuApprovalAdapter.build_card(req)
        assert "Story s1" in card["elements"][0]["content"]

    def test_build_card_locale_param_honored(self):
        """迁移回归：卡片文案来自 locales 目录（locale 参数生效）."""
        from src.shepherd.locales import LocaleManager
        card = FeishuApprovalAdapter.build_card(self._story_req(), locale="zh")
        assert card["header"]["title"]["content"] == LocaleManager("zh").t(
            "approval.confirm_delete_title"
        )
        assert card["elements"][1]["actions"][0]["text"]["content"] == LocaleManager("zh").t(
            "approval.confirm_delete_btn"
        )

    def test_adapter_locale_propagates_to_intent(self):
        """实例 locale 传给**意图**：locale='zh' 的 adapter 表达中文意图.

        渲染（含标题进卡片头部）在飞书侧，见下方兼容转发断言。
        """
        sent = []

        async def fake_send_rich(chat_id, form):
            sent.append((chat_id, form))

        adapter = FeishuApprovalAdapter(fake_send_rich, locale="zh")
        import asyncio
        asyncio.run(adapter.send_approval_request("oc_1", self._story_req()))
        form = sent[0][1]
        assert "确认删除" in form.title
        card = FeishuApprovalAdapter.build_card(self._story_req(), locale="zh")
        assert "确认删除" in card["header"]["title"]["content"]
