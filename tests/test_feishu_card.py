"""飞书卡片渲染层（1.0）· Feishu card rendering — 底部 note / 语义配色 / 零回归。

本文件只钉**渲染结构**（卡片 JSON 是飞书侧的知识，见
``tests/test_outbound_form_ownership.py`` 的归属判据）：

1. ``build_card(..., note="")`` —— **结构逐字不变**（既有调用零回归）。
2. ``build_card(..., note="…")`` —— 末尾追加 ``note`` 元素（纯文本，截断 200）。
3. 语义状态配色：``info`` ⇒ 蓝、``warning`` ⇒ 橙、``ok`` ⇒ 绿（既有）。
4. ``render_rich`` 把意图的 ``footer`` 交给 ``build_card`` 的 ``note``。
5. 只做**卡片 1.0**：``config`` + ``header`` + ``elements``，**没有** ``schema``。
"""

from __future__ import annotations

import json

from shepherd.gateway import feishu_card
from shepherd.message_form import KIND_NOTICE, RichForm

NOTE = "操作人：牧羊人 · 操作时间：2026-12-01 20:20"


def _tags(card: dict) -> list[str]:
    return [e.get("tag") for e in card["elements"]]


class TestBuildCardWithoutNote:
    """``note`` 缺省 ⇒ 与改造前逐字一致（现有调用零回归）。"""

    def test_structure(self):
        card = feishu_card.build_card("标题", "正文", {}, "ok")
        assert set(card) == {"config", "header", "elements"}
        assert card["config"] == {"wide_screen_mode": True}
        assert card["header"]["template"] == "green"
        assert card["header"]["title"] == {"tag": "plain_text", "content": "标题"}
        assert _tags(card) == ["div"]
        assert card["elements"][0]["text"]["content"] == "正文"

    def test_fields_section_unchanged(self):
        card = feishu_card.build_card("t", "b", {"流程": "x", "下一步": "y"}, "info")
        assert _tags(card) == ["div", "hr", "div"]
        labels = [f["text"]["content"].split("\n")[0] for f in card["elements"][2]["fields"]]
        assert labels == ["**流程**", "**下一步**"]
        assert all(f["is_short"] is True for f in card["elements"][2]["fields"])

    def test_fields_vertical_stacks_one_per_row(self):
        card = feishu_card.build_card(
            "t", "b", {"执行流程": "自定义", "下一步": "沟通推进"}, "info",
            fields_vertical=True,
        )
        assert all(f["is_short"] is False for f in card["elements"][2]["fields"])

    def test_empty_card_falls_back_to_title_div(self):
        card = feishu_card.build_card("只有标题", "", {}, "warning")
        assert _tags(card) == ["div"]
        assert card["elements"][0]["text"]["content"] == "只有标题"

    def test_no_note_element(self):
        card = feishu_card.build_card("t", "b", {}, "ok")
        assert "note" not in _tags(card)
        assert "note" not in json.dumps(card, ensure_ascii=False)


class TestBuildCardWithNote:
    def test_note_is_last_element(self):
        card = feishu_card.build_card("t", "b", {"流程": "x"}, "ok", note=NOTE)
        assert _tags(card) == ["div", "hr", "div", "note"]
        note = card["elements"][-1]
        assert note["elements"] == [{"tag": "plain_text", "content": NOTE}]

    def test_note_only_card_keeps_title_then_note(self):
        card = feishu_card.build_card("只有标题", "", {}, "info", note=NOTE)
        assert _tags(card) == ["div", "note"]
        assert card["elements"][0]["text"]["content"] == "只有标题"

    def test_blank_note_is_ignored(self):
        """空白 note ⇒ 视为没有（不产出空 note 元素）。"""
        for blank in ("", "   ", "\n"):
            card = feishu_card.build_card("t", "b", {}, "ok", note=blank)
            assert "note" not in _tags(card)

    def test_note_truncated_to_200(self):
        card = feishu_card.build_card("t", "b", {}, "ok", note="长" * 500)
        assert len(card["elements"][-1]["elements"][0]["content"]) == 200


class TestStatusTemplates:
    """语义状态 ⇒ 头部配色（表只在本模块）。"""

    def test_semantic_colors(self):
        assert feishu_card._STATUS_TEMPLATES["info"] == "blue"
        assert feishu_card._STATUS_TEMPLATES["warning"] == "orange"
        assert feishu_card._STATUS_TEMPLATES["ok"] == "green"
        assert feishu_card._STATUS_TEMPLATES["error"] == "red"
        assert feishu_card._STATUS_TEMPLATES["blocked"] == "orange"

    def test_rendered_header_matches(self):
        for status, color in (
            ("info", "blue"),
            ("warning", "orange"),
            ("ok", "green"),
            ("error", "red"),
            ("unknown-status", "blue"),
        ):
            card = feishu_card.build_card("t", "b", {}, status)
            assert card["header"]["template"] == color, status


class TestRenderRich:
    def test_footer_becomes_note(self):
        card = feishu_card.render_rich(
            RichForm(
                kind=KIND_NOTICE,
                title="📋 需求已创建",
                body="**标题**\n`story-1`",
                fields={"流程": "需求评审（4 个阶段）"},
                status="info",
                footer=NOTE,
            )
        )
        assert card["header"]["template"] == "blue"
        assert _tags(card) == ["div", "hr", "div", "note"]
        assert card["elements"][-1]["elements"][0]["content"] == NOTE

    def test_without_footer_no_note(self):
        card = feishu_card.render_rich(RichForm(title="t", body="b", status="ok"))
        assert "note" not in _tags(card)

    def test_card_1_0_only_no_schema(self):
        """只做 1.0：``config`` + ``header`` + ``elements``，不引入 ``schema``。"""
        card = feishu_card.render_rich(RichForm(title="t", body="b", footer=NOTE))
        assert set(card) == {"config", "header", "elements"}
        assert "schema" not in json.dumps(card, ensure_ascii=False)

    def test_legacy_payload_passthrough(self):
        """历史调用方传**已渲染好**的卡片 dict ⇒ 原样透传（不改一个字节）。"""
        legacy = {"config": {"wide_screen_mode": True}, "header": {}, "elements": []}
        assert feishu_card.render_rich(legacy) is legacy
