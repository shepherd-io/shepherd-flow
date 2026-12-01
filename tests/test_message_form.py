"""出站意图的**底部备注** · RichForm footer — 平台无关的底线。

用户原则（2026-09-25）：「上层只说**意图**，形态由适配器决定」。生命周期卡片底部
那行「操作人：X · 操作时间：…」属于**意图**（一段文本事实），不是飞书结构
—— 所以它住在 ``RichForm.footer``，落在哪里（飞书 = 卡片 ``note``）由适配器决定。

覆盖：

1. ``footer`` 默认空串 ⇒ 既有构造 / 既有调用**零回归**（位置参数也不变）。
2. ``as_rich_form`` 从 dict 解析 ``footer``（历史写法 / 外部集成）。
3. footer 只是文本：不含任何平台形态名（卡片键在飞书侧，见
   ``tests/test_outbound_form_ownership.py``）。
"""

from __future__ import annotations

import json

from shepherd.message_form import (
    KIND_APPROVAL,
    KIND_NOTICE,
    Action,
    RichForm,
    as_rich_form,
)

#: 平台特有的形态 / 结构字面量 —— 意图层**不许**出现
PLATFORM_TOKENS = ('"interactive"', "wide_screen_mode", '"elements"', "lark_md", "plain_text")


class TestFooterDefault:
    def test_default_is_empty(self):
        """默认空串 ⇒ 现有调用（不传 footer）行为逐字不变。"""
        assert RichForm().footer == ""
        assert RichForm(title="t", body="b").footer == ""

    def test_positional_construction_unchanged(self):
        """位置参数顺序不变（kind/title/body/fields/status/actions）—— footer 追加在末尾。"""
        action = Action("approve", "确认", "primary", {"approval_id": "apv-1"})
        form = RichForm(KIND_APPROVAL, "标题", "正文", {"k": "v"}, "P0", (action,))
        assert (form.kind, form.title, form.body, form.fields, form.status) == (
            KIND_APPROVAL, "标题", "正文", {"k": "v"}, "P0",
        )
        assert form.actions == (action,)
        assert form.footer == ""

    def test_footer_is_plain_fact(self):
        """footer 是一段文本事实 —— 不含平台形态 / 卡片结构字面量。"""
        form = RichForm(
            kind=KIND_NOTICE,
            title="📋 需求已创建",
            body="**标题**",
            fields={"流程": "需求评审（4 个阶段）"},
            footer="操作人：牧羊人 · 操作时间：2026-12-01 20:20",
            status="info",
        )
        blob = json.dumps(form.__dict__, ensure_ascii=False)
        for token in PLATFORM_TOKENS:
            assert token not in blob, f"意图层出现平台字面量 {token}"


class TestAsRichFormFooter:
    def test_rich_form_passthrough_keeps_footer(self):
        form = RichForm(title="t", footer="操作人：自动创建")
        assert as_rich_form(form) is form
        assert as_rich_form(form).footer == "操作人：自动创建"

    def test_dict_footer_parsed(self):
        """宽松兼容：调用方用 dict 表达意图时，footer 也要落到意图上。"""
        form = as_rich_form({"title": "t", "body": "b", "footer": "操作人：牧羊人"})
        assert isinstance(form, RichForm)
        assert form.footer == "操作人：牧羊人"

    def test_dict_without_footer_defaults_empty(self):
        form = as_rich_form({"title": "t"})
        assert form is not None and form.footer == ""

    def test_dict_none_footer_defaults_empty(self):
        """``footer=None``（外部集成常见）⇒ 空串，而不是字符串 "None"。"""
        form = as_rich_form({"title": "t", "footer": None})
        assert form is not None and form.footer == ""

    def test_existing_dict_fields_unchanged(self):
        """既有字段（kind/fields/status/actions）解析行为不变 —— footer 只是加法。"""
        form = as_rich_form({
            "kind": "approval",
            "title": "t",
            "body": "b",
            "fields": {"k": "v"},
            "status": "P1",
            "actions": [{"action": "approve", "label": "确认", "payload": {"approval_id": "a"}}],
        })
        assert form is not None
        assert form.kind == "approval" and form.status == "P1"
        assert form.fields == {"k": "v"}
        assert form.actions[0].action == "approve"
        assert form.actions[0].payload == {"approval_id": "a"}
        assert form.footer == ""

    def test_non_form_is_none(self):
        """已渲染好的平台 payload（历史调用方）⇒ ``None``（原样透传，不碰一个字节）。"""
        assert as_rich_form({"config": {}, "header": {}}) is None
        assert as_rich_form("plain text") is None
