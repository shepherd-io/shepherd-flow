"""审批卡三段式 · Three-section approval card.

为什么 · Why：审批卡决策后要变成「同一个主体 + 换了状态」，所以正文必须拆成
``body_main``（逐字留存）与末段状态句（可替换）。这组测试钉住三条不变量：

1. **主体逐字相等** —— 决策前后 ``body_main`` 用 ``==`` 比较，不是「看起来差不多」；
2. **缓存是主路径、重建是兜底** —— 发送成功才缓存；丢缓存（重启 / LRU 淘汰）时
   用请求事实重建，并**留日志**（不静默）；
3. **三段式结构** —— header（状态色 + 标题）→ markdown 主体 → note 底部
   （审批人 · 回调时刻）；待决策卡没有底部、没有按钮残留。

被测 · Under test:
- ``approval/adapters.py``: ``build_approval_body`` / ``cache_body_main`` /
  ``cached_body_main`` / ``FeishuApprovalAdapter.build_resolved_card``
- ``gateway/feishu_card.py``: ``build_approval_resolved_card``
"""

import asyncio
import json

import pytest

from src.shepherd.approval.adapters import (
    BODY_MAIN_CACHE_MAX,
    FeishuApprovalAdapter,
    build_approval_body,
    build_approval_intent,
    cache_body_main,
    cached_body_main,
    clear_body_main_cache,
)
from src.shepherd.approval.engine import ApprovalRequest
from src.shepherd.gateway import feishu_card
from src.shepherd.locales import LocaleManager


def _t(key, **kwargs):
    return LocaleManager("zh").t(key, **kwargs)


def _req(action="config.modify", *, rid="apv-3s", context=None, risk="P1",
         target="config.yaml"):
    return ApprovalRequest(
        id=rid,
        action=action,
        target=target,
        risk_level=risk,
        requester="agent:x",
        chat_id="oc_1",
        context=json.dumps(context) if context else "",
        created_at="2026-12-01 10:00:00",
    )


@pytest.fixture(autouse=True)
def _clean_cache():
    """每个用例都从空缓存开始（进程内 LRU 是模块级状态）."""
    clear_body_main_cache()
    yield
    clear_body_main_cache()


def _send(req, *, ok=True):
    """经 ``send_approval_request`` 发一次（假富形态出口），返回 (adapter, forms)."""
    sent = []

    async def fake_send_rich(chat_id, form):
        if not ok:
            raise RuntimeError("egress down")
        sent.append(form)
        return {"code": 0, "data": {"message_id": "om_1"}}

    adapter = FeishuApprovalAdapter(fake_send_rich, locale="zh")
    asyncio.run(adapter.send_approval_request("oc_1", req))
    return adapter, sent


# ── 正文拆分 · Body split ──────────────────────────────────────────────────

def test_generic_body_splits_main_and_status_sentence():
    """通用审批：主体 = 字段（+详情），状态句 = 「此操作需要您的授权。」"""
    req = _req(context={"story_id": "s1"})
    main, sentence = build_approval_body(req, "zh")
    form = build_approval_intent(req, "zh")

    assert sentence == _t("approval.requires_approval")
    assert form.body == f"{main}\n\n{sentence}", "待决策卡正文 = 主体 + 状态句"
    assert "story_id" in main, "上下文详情属于主体"
    assert _t("approval.requires_approval") not in main, "状态句不能出现在主体里"


def test_story_delete_body_puts_warning_in_status_sentence():
    """Story 删除：主体 = Story/ID/理由，状态句 = 永久删除警告。"""
    req = _req(
        "story.delete",
        context={"story_id": "s1", "story_title": "需求 A", "reason": "清理"},
    )
    main, sentence = build_approval_body(req, "zh")

    assert sentence == _t("approval.permanent_delete")
    assert "需求 A" in main
    assert _t("approval.permanent_delete") not in main


def test_pending_card_body_unchanged_by_split():
    """拆分**不改变**待决策卡的正文（零回归）。"""
    req = _req()
    main, sentence = build_approval_body(req, "zh")
    card = FeishuApprovalAdapter.build_card(req, locale="zh")
    assert card["elements"][0]["content"] == f"{main}\n\n{sentence}"
    assert card["elements"][1]["tag"] == "action", "待决策卡仍有按钮"
    assert all(e.get("tag") != "note" for e in card["elements"]), "待决策卡无底部"


# ── 缓存 · Cache ──────────────────────────────────────────────────────────

def test_successful_send_caches_body_main():
    req = _req()
    _send(req)
    main, _sentence = build_approval_body(req, "zh")
    assert cached_body_main(req.id) == main


def test_failed_send_does_not_cache():
    req = _req()
    with pytest.raises(RuntimeError):
        _send(req, ok=False)
    assert cached_body_main(req.id) == "", "发送失败 ⇒ 那张卡不存在，不该缓存"


def test_lru_evicts_oldest_and_stays_bounded():
    for i in range(BODY_MAIN_CACHE_MAX + 10):
        cache_body_main(f"apv-{i}", f"body-{i}")
    assert cached_body_main("apv-0") == "", "最久未用的应被淘汰"
    newest = f"apv-{BODY_MAIN_CACHE_MAX + 9}"
    assert cached_body_main(newest) == f"body-{BODY_MAIN_CACHE_MAX + 9}"

    from src.shepherd.approval import adapters as _adapters

    assert len(_adapters._body_main_cache) <= BODY_MAIN_CACHE_MAX


def test_cached_body_main_is_lru_touched():
    """命中会把条目移到队尾（不被当作最旧淘汰）."""
    from src.shepherd.approval import adapters as _adapters

    for i in range(BODY_MAIN_CACHE_MAX):
        cache_body_main(f"apv-{i}", f"body-{i}")
    assert cached_body_main("apv-0") == "body-0"  # 命中 → 移到队尾
    cache_body_main("apv-new", "body-new")        # 触发淘汰：应淘汰 apv-1
    # 先看顺序（取缓存也会移动条目，读之后顺序就变了）
    assert list(_adapters._body_main_cache)[-2:] == ["apv-0", "apv-new"]
    assert cached_body_main("apv-0") == "body-0"
    assert cached_body_main("apv-1") == ""


# ── 已决策卡 · Resolved card ──────────────────────────────────────────────

def test_body_main_identical_before_and_after_decision():
    """验收核心：决策前后 ``body_main`` **严格相等**（==）。"""
    req = _req()
    _, sent = _send(req)
    pending_body = sent[0].body
    pending_main = pending_body.rsplit("\n\n", 1)[0]

    card = FeishuApprovalAdapter.build_resolved_card(
        decision="approve", decided_by="张三", decided_at="2026-12-01 17:20",
        req=req, locale="zh",
    )
    resolved_body = card["elements"][0]["content"]
    resolved_main = resolved_body.rsplit("\n\n", 1)[0]

    assert resolved_main == pending_main, "主体必须逐字不变"
    assert resolved_body == f"{pending_main}\n\n{_t('approval.decision_sentence_approved')}"
    assert _t("approval.requires_approval") not in resolved_body, "原状态句被替换"


def test_rendered_pending_and_resolved_bodies_differ_only_in_last_paragraph():
    """渲染层验收：真实卡片 JSON 里，决策只换末段状态句，主体逐字相同。"""
    req = _req()
    _, sent = _send(req)  # 发送成功 ⇒ 缓存住 body_main
    pending = feishu_card.render_rich(sent[0])
    pending_body = pending["elements"][0]["content"]

    resolved = FeishuApprovalAdapter.build_resolved_card(
        decision="approve", decided_by="张三", decided_at="2026-12-01 17:20",
        req=req, locale="zh",
    )
    resolved_body = resolved["elements"][0]["content"]

    p_main, p_sentence = pending_body.rsplit("\n\n", 1)
    r_main, r_sentence = resolved_body.rsplit("\n\n", 1)
    assert r_main == p_main, "卡片主体必须逐字相同"
    assert p_sentence == _t("approval.requires_approval")
    assert r_sentence == _t("approval.decision_sentence_approved")

    # 头部颜色/按钮/底部三段各自变化，其余布局不动
    assert pending["header"]["template"] == "orange"
    assert resolved["header"]["template"] == "green"
    assert pending["elements"][-1]["tag"] == "action"
    assert resolved["elements"][-1]["tag"] == "note"


def test_reject_uses_reject_sentence():
    req = _req()
    cache_body_main(req.id, "主体")
    card = FeishuApprovalAdapter.build_resolved_card(decision="reject", req=req, locale="zh")
    assert card["elements"][0]["content"] == f"主体\n\n{_t('approval.decision_sentence_rejected')}"
    assert card["header"]["template"] == "red"


def test_cache_miss_rebuilds_from_request_and_logs(capsys):
    """重启 / LRU 淘汰丢缓存 ⇒ 用 req 重建，**并留日志**（不静默）。"""
    req = _req()
    main, _sentence = build_approval_body(req, "zh")

    card = FeishuApprovalAdapter.build_resolved_card(decision="approve", req=req, locale="zh")

    assert card["elements"][0]["content"].startswith(main)
    out = capsys.readouterr().out
    assert "body_main cache miss" in out
    assert req.id in out


def test_no_cache_no_req_renders_note_only():
    """既无缓存也无 req（老调用方）⇒ 只渲染底部，不编造正文。"""
    card = FeishuApprovalAdapter.build_resolved_card(
        decision="approve", decided_by="x", locale="zh"
    )
    assert [e["tag"] for e in card["elements"]] == ["note"]


def test_explicit_body_main_wins_over_cache():
    req = _req()
    cache_body_main(req.id, "CACHED")
    card = FeishuApprovalAdapter.build_resolved_card(
        decision="approve", req=req, body_main="EXPLICIT", locale="zh"
    )
    assert card["elements"][0]["content"].startswith("EXPLICIT")


def test_section_order_and_footer():
    """三段式渲染顺序：header → markdown 主体 → note 底部（审批人 · 回调时刻）."""
    req = _req()
    cache_body_main(req.id, "主体正文")
    card = FeishuApprovalAdapter.build_resolved_card(
        decision="approve", decided_by="张三", decided_at="2026-12-01 17:20",
        req=req, locale="zh",
    )

    assert card["header"]["template"] == "green"
    assert "已批准" in card["header"]["title"]["content"]
    assert [e["tag"] for e in card["elements"]] == ["markdown", "note"]
    assert card["elements"][0]["content"].startswith("主体正文")
    expected_note = (
        f"{_t('approval.decided_by', decided_by='张三')} · "
        f"{_t('approval.decided_at', decided_at='2026-12-01 17:20')}"
    )
    assert card["elements"][1]["elements"][0]["content"] == expected_note


def test_resolved_card_keeps_original_title_and_drops_buttons():
    req = _req("story.delete", context={"story_id": "s1", "story_title": "需求 A"})
    card = FeishuApprovalAdapter.build_resolved_card(decision="approve", req=req, locale="zh")
    head = card["header"]["title"]["content"]
    assert "已批准" in head
    assert _t("approval.confirm_delete_title") in head, "原标题接在决策标签之后，便于辨识"
    assert all(e.get("tag") != "action" for e in card["elements"]), "决策后按钮消失"


# ── 卡片渲染层 · Renderer ─────────────────────────────────────────────────

def test_renderer_three_sections_directly():
    card = feishu_card.build_approval_resolved_card(
        decision="reject",
        body_main="**操作**: `config.modify`",
        title="🔐 审批请求 — config.modify",
        decided_by="李四",
        decided_at="2026-12-01 08:05",
        locale="zh",
    )
    assert card["config"]["wide_screen_mode"] is True
    assert card["header"]["template"] == "red"
    assert card["header"]["title"]["tag"] == "plain_text"
    assert [e["tag"] for e in card["elements"]] == ["markdown", "note"]
    assert card["elements"][1]["elements"][0]["tag"] == "plain_text"


def test_renderer_note_without_time_shows_approver_only():
    card = feishu_card.build_approval_resolved_card(
        decision="approve", body_main="B", decided_by="王五", locale="zh"
    )
    assert _t("approval.decided_by", decided_by="王五") == (
        card["elements"][-1]["elements"][0]["content"]
    )
