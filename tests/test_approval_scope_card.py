"""审批作用域 · 飞书卡片 4 按钮 / 回调透传 / i18n（0.8.0 · #213 · M3）.

设计文档 · Design: docs/design/approval-scope.md §8 / §10.1.

覆盖 · Coverage:
  - §8.1 可记忆卡 4 按钮（顺序 / 主按钮 / 动作 id / 文案）；无 session id ⇒ 3 按钮；
    不可记忆 / 无 scope 上下文 ⇒ 2 按钮一字不改
  - §8.2 「将记住」行（在脚注上方 · pattern_label 不含命令正文 · ≤120）+ 脚注
    ``scope: eligible=true pattern: <key>``（不泄漏 session_id）
  - §8.3 ``parse_callback`` 闭集：approve ≡ approve_once；session/always 映射；
    reject ⇒ once；闭集外 ⇒ None
  - §8.4 决策后状态句按作用域换（once / session / always；reject 不变）
  - §10.1 伪造 scope 的**只读预算**（``effective_scope_for`` 与 resolve 同一套判据）

断言用 locals key + 不变式，不冻结整张卡的字面布局（卡片布局由既有卡测试守）。
"""

from __future__ import annotations

import json

import pytest

from shepherd.approval.adapters import (
    ApprovalCallback,
    FeishuApprovalAdapter,
    clear_body_main_cache,
)
from shepherd.approval.engine import ApprovalRequest, effective_scope_for
from shepherd.locales import LocaleManager

PATTERN_KEY = "self_modify|python3|c|~/.shepherd/data|select"
COMMAND_BODY = "import sqlite3; sqlite3.connect('file:/tmp/db?mode=ro')"
TARGET = f"terminal: python3 -c \"{COMMAND_BODY}\""
SESSION_ID = "ses-scope-card-1"


@pytest.fixture(autouse=True)
def _clean_cache():
    clear_body_main_cache()
    yield
    clear_body_main_cache()


def _scope_ctx(*, eligible=True, session_id=SESSION_ID, profile="muyangren", **over):
    if not eligible:
        return {"eligible": False}
    ctx = {
        "eligible": True,
        "pattern_key": PATTERN_KEY,
        "pattern_label": "python3 c · ~/.shepherd/data · 只读查询",
        "category": "self_modify",
        "verb": "python3",
        "form": "c",
        "target": "~/.shepherd/data",
        "evidence": "select",
        "session_id": session_id,
        "profile": profile,
    }
    ctx.update(over)
    return ctx


def _context(scope=None, **extra):
    ctx = {
        "tool": "terminal",
        "category": "self_modify",
        "target_class": "other",
        "reason": "修改代码",
    }
    if scope is not None:
        ctx["scope"] = scope
    ctx.update(extra)
    return ctx


def _req(context=None, *, action="code.modify", target=TARGET, rid="apv-scope-card-1"):
    return ApprovalRequest(
        id=rid,
        action=action,
        target=target,
        risk_level="P0",
        requester="agent:muyangren",
        chat_id="oc_1",
        context=json.dumps(context, ensure_ascii=False) if context is not None else "",
        created_at="2026-12-28 10:00:00",
    )


def _card(req, locale="zh"):
    return FeishuApprovalAdapter.build_card(req, locale=locale)


def _body(card):
    return card["elements"][0]["content"]


def _actions(card):
    elements = card["elements"]
    for el in elements:
        if el.get("tag") == "action":
            return el["actions"]
    return []


def _action_ids(card):
    return [json.loads(a["value"])["shepherd_action"] for a in _actions(card)]


def _remember_prefix(locale):
    """「将记住」行的前缀（模板里 pattern 之前的字面量）."""
    tpl = LocaleManager(locale).t("approval.scope_remember_label", pattern="\x00")
    return tpl.split("\x00", 1)[0]


def _remember_lines(body, locale="zh"):
    """正文里「将记住」那一行（按行切）."""
    prefix = _remember_prefix(locale)
    return [line for line in body.splitlines() if line.startswith(prefix)]


# ── §8.1 按钮 ──────────────────────────────────────────────────────────────


def test_memorizable_card_has_four_buttons_in_design_order():
    card = _card(_req(_context(_scope_ctx())))
    lm = LocaleManager("zh")

    assert _action_ids(card) == [
        "approve_once",
        "approve_session",
        "approve_always",
        "reject",
    ]
    actions = _actions(card)
    assert [a["type"] for a in actions] == ["primary", "default", "default", "default"], (
        "第一枚（once）必须是主按钮：肌肉记忆点下去仍是安全的一次性授权"
    )
    assert [a["text"]["content"] for a in actions] == [
        lm.t("approval.approve_once_btn"),
        lm.t("approval.approve_session_btn"),
        lm.t("approval.approve_always_btn"),
        lm.t("approval.reject_btn"),
    ]
    for a in actions:
        assert json.loads(a["value"])["approval_id"] == "apv-scope-card-1"


def test_memorizable_card_without_session_drops_session_button():
    card = _card(_req(_context(_scope_ctx(session_id=""))))
    assert _action_ids(card) == ["approve_once", "approve_always", "reject"]


def test_ineligible_card_keeps_two_buttons_unchanged():
    card = _card(_req(_context(_scope_ctx(eligible=False))))
    lm = LocaleManager("zh")

    assert _action_ids(card) == ["approve", "reject"]
    actions = _actions(card)
    assert [a["text"]["content"] for a in actions] == [
        lm.t("approval.approve_btn"),
        lm.t("approval.reject_btn"),
    ]
    assert json.loads(actions[0]["value"]) == {
        "shepherd_action": "approve",
        "approval_id": "apv-scope-card-1",
    }
    assert json.loads(actions[1]["value"]) == {
        "shepherd_action": "reject",
        "approval_id": "apv-scope-card-1",
    }


def test_legacy_card_without_scope_context_keeps_two_buttons():
    card = _card(_req(_context()))  # 今天写进库里的老卡：context 里没有 scope
    assert _action_ids(card) == ["approve", "reject"]


# ── §8.2 「将记住」行 ────────────────────────────────────────────────────


def test_memorizable_card_shows_remember_line_above_footnote():
    card = _card(_req(_context(_scope_ctx())))
    body = _body(card)
    lm = LocaleManager("zh")

    lines = _remember_lines(body)
    assert len(lines) == 1
    assert lm.t("approval.scope_remember_note") in lines[0]
    assert body.index(lines[0]) < body.index("<font color='grey'>"), (
        "「将记住」在正文第三段之后、灰色脚注之前（设计 §8.2）"
    )
    # pattern 由闭集字段重组（人话证据标签），绝不含命令正文（I7）
    assert "python3 c · ~/.shepherd/data · 只读查询" in lines[0]
    assert "import sqlite3" not in lines[0]


def test_memorizable_footnote_carries_scope_key_but_not_session_id():
    card = _card(_req(_context(_scope_ctx())))
    body = _body(card)
    assert f"scope: eligible=true pattern: {PATTERN_KEY}" in body
    assert SESSION_ID not in body, "session_id 是内部事实，不进卡片正文/脚注"


def test_ineligible_card_has_no_remember_line_or_scope_footnote():
    card = _card(_req(_context(_scope_ctx(eligible=False))))
    body = _body(card)
    assert _remember_lines(body) == []
    assert "scope:" not in body


def test_remember_line_uses_localized_evidence_in_english():
    card = _card(_req(_context(_scope_ctx())), locale="en")
    body = _body(card)
    lines = _remember_lines(body, locale="en")
    assert len(lines) == 1
    assert "python3 c · ~/.shepherd/data · read-only query (SELECT)" in lines[0]
    assert LocaleManager("en").t("approval.scope_remember_note") in lines[0]


def test_remember_pattern_falls_back_to_pattern_label_when_fields_missing():
    scope = _scope_ctx()
    for key in ("verb", "form", "target", "evidence"):
        scope.pop(key)
    card = _card(_req(_context(scope)))
    body = _body(card)
    assert "python3 c · ~/.shepherd/data · 只读查询" in body


def test_remember_pattern_is_bounded_to_120_chars():
    scope = _scope_ctx(target="~/.shepherd/data/" + "a" * 400)
    card = _card(_req(_context(scope)))
    line = _remember_lines(_body(card))[0]
    pattern = line.split("`", 2)[1]
    assert len(pattern) <= 120


# ── §8.3 回调闭集 ────────────────────────────────────────────────────────


def _raw(value):
    return {
        "event": {
            "type": "card.action.trigger",
            "action": {"value": value, "tag": "button"},
            "operator": {"open_id": "ou_user1"},
        }
    }


@pytest.mark.parametrize(
    ("shepherd_action", "decision", "scope"),
    [
        ("approve", "approve", "once"),
        ("approve_once", "approve", "once"),
        ("approve_session", "approve", "session"),
        ("approve_always", "approve", "always"),
        ("reject", "reject", "once"),
    ],
)
def test_parse_callback_maps_actions_to_decision_and_scope(
    shepherd_action, decision, scope
):
    cb = FeishuApprovalAdapter().parse_callback(
        _raw({"shepherd_action": shepherd_action, "approval_id": "apv-1"})
    )
    assert cb == ApprovalCallback(
        approval_id="apv-1",
        action=decision,
        decided_by="ou_user1",
        scope=scope,
    )


def test_parse_callback_rejects_out_of_closed_set_action():
    assert (
        FeishuApprovalAdapter().parse_callback(
            _raw({"shepherd_action": "approve_everything", "approval_id": "apv-1"})
        )
        is None
    )


# ── §8.4 决策后的状态句 ─────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("scope", "key"),
    [
        ("once", "approval.decision_sentence_approved"),
        ("session", "approval.decision_sentence_approved_session"),
        ("always", "approval.decision_sentence_approved_always"),
    ],
)
def test_resolved_card_approved_sentence_depends_on_scope(scope, key):
    for locale in ("zh", "en"):
        lm = LocaleManager(locale)
        card = FeishuApprovalAdapter.build_resolved_card(
            decision="approve",
            body_main="主体",
            decided_by="张三",
            locale=locale,
            scope=scope,
        )
        assert lm.t(key) in card["elements"][0]["content"]


def test_resolved_card_unknown_scope_falls_back_to_once_sentence():
    lm = LocaleManager("zh")
    card = FeishuApprovalAdapter.build_resolved_card(
        decision="approve", body_main="主体", decided_by="张三", locale="zh", scope="forever"
    )
    assert lm.t("approval.decision_sentence_approved") in card["elements"][0]["content"]


def test_resolved_card_reject_sentence_ignores_scope():
    lm = LocaleManager("zh")
    card = FeishuApprovalAdapter.build_resolved_card(
        decision="reject", body_main="主体", decided_by="张三", locale="zh", scope="always"
    )
    content = card["elements"][0]["content"]
    assert lm.t("approval.decision_sentence_rejected") in content
    assert lm.t("approval.decision_sentence_approved_always") not in content


# ── §10.1 伪造 scope 的只读预算（与 resolve 同一套判据）─────────────────


def _ctx_text(scope):
    return json.dumps(_context(scope), ensure_ascii=False)


def test_effective_scope_is_always_for_memorizable_request():
    text = _ctx_text(_scope_ctx())
    assert effective_scope_for("always", context_text=text, requester="agent:muyangren") == "always"
    assert effective_scope_for("session", context_text=text, requester="agent:muyangren") == "session"
    assert effective_scope_for("once", context_text=text, requester="agent:muyangren") == "once"


def test_effective_scope_downgrades_forged_requests():
    ineligible = _ctx_text(_scope_ctx(eligible=False))
    assert effective_scope_for("always", context_text=ineligible, requester="agent:muyangren") == "once"
    assert effective_scope_for("always", context_text="", requester="") == "once"

    no_session = _ctx_text(_scope_ctx(session_id=""))
    assert effective_scope_for("session", context_text=no_session, requester="agent:muyangren") == "once"
    assert effective_scope_for("always", context_text=no_session, requester="agent:muyangren") == "always"

    no_key = _ctx_text(_scope_ctx(pattern_key=""))
    assert effective_scope_for("always", context_text=no_key, requester="agent:muyangren") == "once"

    unknown_profile = _ctx_text(_scope_ctx(profile=""))
    assert effective_scope_for("always", context_text=unknown_profile, requester="") == "once"

    assert effective_scope_for("forever", context_text=_ctx_text(_scope_ctx()), requester="agent:muyangren") == "once"
