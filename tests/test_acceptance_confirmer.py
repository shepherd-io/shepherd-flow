"""验收人解析 · Acceptance confirmer precedence.

显式 verifier 必须优先于「提出者 user_id」：验收独立性是设计约束，
不能让提出者覆盖独立验收人。
"""

from __future__ import annotations

from types import SimpleNamespace

from src.shepherd.flow import subjects
from src.shepherd.tools import issue_flow


def test_explicit_verifier_wins_over_requester(monkeypatch):
    calls = []

    def fake_resolve(uid):
        calls.append(uid)
        return SimpleNamespace(kind="human")

    monkeypatch.setattr(subjects, "resolve_account", fake_resolve)
    story = SimpleNamespace(
        verifier_uid="verifier-1",
        user_id="requester-1",
        owner="agent-alpha",
    )
    assert issue_flow._human_confirmer(story) == "verifier-1"
    assert calls == ["verifier-1"]


def test_requester_is_used_when_verifier_is_agent(monkeypatch):
    kinds = {"agent-verifier": "agent", "requester-1": "human"}

    def fake_resolve(uid):
        return SimpleNamespace(kind=kinds[uid])

    monkeypatch.setattr(subjects, "resolve_account", fake_resolve)
    story = SimpleNamespace(
        verifier_uid="agent-verifier",
        user_id="requester-1",
        owner="agent-alpha",
    )
    assert issue_flow._human_confirmer(story) == "requester-1"


def test_human_owner_is_last_resort(monkeypatch):
    kinds = {"agent-verifier": "agent", "owner-human": "human"}

    def fake_resolve(uid):
        return SimpleNamespace(kind=kinds[uid])

    monkeypatch.setattr(subjects, "resolve_account", fake_resolve)
    story = SimpleNamespace(
        verifier_uid="agent-verifier",
        user_id="",
        owner="owner-human",
    )
    assert issue_flow._human_confirmer(story) == "owner-human"
