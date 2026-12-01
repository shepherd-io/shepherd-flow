"""完成 = 人类验收授权卡（story.complete）· Acceptance approval tests.

验证：
- 执行完成不再直接 done，而是发「✅ 执行完成 · 等待验收」授权卡；
- 人在卡上点「确认验收」→ 以该人类身份执行 verify(pass) → done；
- 点「打回整改」→ verify(reopen) → in_progress。
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from src.shepherd.approval.adapters import build_approval_intent
from src.shepherd.approval.engine import ApprovalEngine
from src.shepherd.gateway import feishu_card
from src.shepherd.tools import issue_flow


class FakeAdapter:
    def __init__(self):
        self.sent = []
        self.resolved = []

    async def send_approval_request(self, chat_id, req):
        self.sent.append((chat_id, req))
        return True

    async def send_approval_resolved(self, chat_id, req):
        self.resolved.append((chat_id, req))


def _story(status: str = "resolved"):
    return SimpleNamespace(
        title="验收卡测试",
        flow="coding-flow",
        status=status,
        user_id="human-1",
        verifier_uid="",
        owner="agent-alpha",
    )


@pytest.fixture
def engine(tmp_path):
    return ApprovalEngine(db_path=str(tmp_path / "complete.db"))


@pytest.fixture(autouse=True)
def _stub_side_effects(monkeypatch):
    calls = []

    def fake_verify(story_id, confirmer, *, decision="pass", reason=""):
        calls.append((story_id, confirmer, decision, reason))
        return SimpleNamespace(ok=True, code="", data={})

    monkeypatch.setattr(issue_flow, "_verify_after_approval", fake_verify)
    monkeypatch.setattr(issue_flow, "_human_confirmer", lambda story: "human-1")
    yield calls


@pytest.fixture(autouse=True)
def _reset_globals():
    old = (issue_flow._approval_engine, issue_flow._approval_adapter, issue_flow._chat_id)
    yield
    (
        issue_flow._approval_engine,
        issue_flow._approval_adapter,
        issue_flow._chat_id,
    ) = old


@pytest.mark.asyncio
async def test_approve_accepts_and_runs_verify_as_human(engine, _stub_side_effects):
    adapter = FakeAdapter()
    issue_flow.set_approval_deps(engine, adapter)
    issue_flow.set_approval_context("oc_chat", "muyangren")

    result = await issue_flow.request_acceptance_card(
        "story-accept-1", story=_story()
    )
    assert result["outcome"] == "sent"
    assert adapter.sent, "验收授权卡应已发出"
    chat_id, req = adapter.sent[0]
    assert chat_id == "oc_chat"
    assert req.action == "story.complete"
    assert req.target == "Story story-accept-1"

    applied = issue_flow.apply_acceptance_decision(req, "approve")
    assert applied["ok"] is True
    assert applied["outcome"] == "approved"
    assert _stub_side_effects == [
        ("story-accept-1", "human-1", "pass", "")
    ]


@pytest.mark.asyncio
async def test_reject_sends_back_for_rework(engine, _stub_side_effects):
    adapter = FakeAdapter()
    issue_flow.set_approval_deps(engine, adapter)
    issue_flow.set_approval_context("oc_chat", "muyangren")

    result = await issue_flow.request_acceptance_card(
        "story-accept-2", story=_story()
    )
    assert result["outcome"] == "sent"
    _, req = adapter.sent[0]

    applied = issue_flow.apply_acceptance_decision(req, "reject")
    assert applied["ok"] is True
    assert applied["outcome"] == "reworked"
    assert _stub_side_effects[0][2] == "reopen"
    assert "退回整改" in _stub_side_effects[0][3]


@pytest.mark.asyncio
async def test_not_resolved_does_not_send_card(engine):
    adapter = FakeAdapter()
    issue_flow.set_approval_deps(engine, adapter)
    issue_flow.set_approval_context("oc_chat", "muyangren")

    result = await issue_flow.request_acceptance_card(
        "story-accept-3", story=_story(status="in_progress")
    )
    assert result["outcome"] == "not_resolved"
    assert adapter.sent == []


@pytest.mark.asyncio
async def test_no_channel_keeps_resolved_without_card(engine):
    issue_flow.set_approval_deps(None, None)
    result = await issue_flow.request_acceptance_card(
        "story-accept-4", story=_story()
    )
    assert result["outcome"] == "no_channel"


def _complete_req():
    from src.shepherd.approval.engine import ApprovalRequest

    return ApprovalRequest(
        id="apv-accept-1",
        action="story.complete",
        target="Story story-accept-1",
        risk_level="P1",
        requester="muyangren",
        chat_id="oc_chat",
        context=json.dumps(
            {
                "story_id": "story-accept-1",
                "story_title": "验收卡测试",
                "flow": "coding-flow",
                "confirmer": "human-1",
            },
            ensure_ascii=False,
        ),
        created_at="2026-12-02 10:00:00",
    )


def test_complete_approval_card_layout_and_buttons():
    card = feishu_card.render_rich(build_approval_intent(_complete_req(), locale="zh"))
    assert card["header"]["title"]["content"] == "✅ 执行完成 · 等待验收"
    assert card["header"]["template"] == "blue"
    body = card["elements"][0]["content"]
    assert "`story-accept-1` 验收卡测试" in body
    assert "coding-flow" in body
    assert "执行完成（等待验收）" in body
    assert "请确认验收结果" in body

    action_blocks = [
        e for e in card["elements"] if e.get("tag") == "action"
    ]
    assert action_blocks, "验收卡必须带按钮"
    buttons = action_blocks[0]["actions"]
    assert [b["text"]["content"] for b in buttons] == [
        "✅ 确认验收",
        "↩️ 打回整改",
    ]
    assert [b["type"] for b in buttons] == ["primary", "default"]


def test_resolved_complete_card_drops_awaiting_acceptance_wording():
    from src.shepherd.approval.adapters import FeishuApprovalAdapter

    card = FeishuApprovalAdapter.build_resolved_card(
        decision="approve",
        req=_complete_req(),
        action="story.complete",
        decided_by="张三",
        decided_at="2026-12-02 10:05",
        locale="zh",
    )
    assert card["header"]["title"]["content"] == "✅ 验收通过"
    assert card["header"]["template"] == "green"
    body = card["elements"][0]["content"]
    assert "验收通过，需求已完成" in body
    assert "等待验收" not in body
    assert "确认验收" not in body
