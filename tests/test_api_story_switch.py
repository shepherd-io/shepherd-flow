"""0.3.0 · S2f —— Story 解绑 / 归档切换守卫（API 层）。"""

from __future__ import annotations

import json
from typing import Any

import pytest
from _api_world import World

from shepherd.flow import story_switch

PRJ = "prj-switch"
SOLO = "uid-switch-solo"
HUMAN = "uid-switch-human"


def _call(world: World, method: str, target: str, *, token: str, body: Any = None,
          headers: dict[str, str] | None = None):
    merged = dict(headers or {})
    merged["Authorization"] = f"Bearer {token}"
    payload = b"" if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
    if payload:
        merged["Content-Type"] = "application/json"
    return world.app.handle(method, target, merged, payload)


@pytest.fixture()
def world(tmp_path, monkeypatch):
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(tmp_path / "absent-identity.db"))
    monkeypatch.setenv("SHEPHERD_WORKSPACE", str(tmp_path / "workspace"))
    monkeypatch.setenv("SHEPHERD_ENV_RECIPES_PATH", str(tmp_path / "env-recipes.json"))
    # 强制走 flow.db 里的 story_session_bindings 回退路径
    monkeypatch.setenv("SHEPHERD_RUNTIME_DB_PATH", str(tmp_path / "absent-runtime.db"))
    w = World(tmp_path)
    try:
        yield w
    finally:
        w.close()


def _seed(world: World, *, mode: str = "solo", status: str = "in_progress",
          story_id: str = "story-sw-1", session: str = "sess-1") -> tuple[str, str]:
    world.add_project(PRJ)
    world.add_member(SOLO, "developer", project_id=PRJ)
    world.add_member(HUMAN, "owner", project_id=PRJ)
    world.add_story(story_id, PRJ, status=status)
    solo_token = world.mint(SOLO)
    human_token = world.mint(HUMAN, kind="human")
    conn = world.writer()
    try:
        conn.execute("UPDATE projects SET operating_mode = ? WHERE id = ?", (mode, PRJ))
        conn.execute(
            "INSERT INTO story_session_bindings (story_id, session_id) VALUES (?, ?)",
            (story_id, session),
        )
        conn.execute(
            "INSERT INTO flow_progress_log (issue_id, task_id, status, blockers, summary)"
            " VALUES (?, ?, ?, ?, ?)",
            (story_id, "task-sw-1", "blocked", "waiting", "blocked"),
        )
        conn.commit()
    finally:
        conn.close()
    return solo_token, human_token


def _events(world: World, action: str) -> list[dict[str, Any]]:
    rows = world._conn.execute(
        "SELECT * FROM domain_events WHERE action = ? ORDER BY id ASC", (action,)
    ).fetchall()
    return [dict(r) for r in rows]


def _binding_unbound_at(world: World, story_id: str, session: str) -> str:
    row = world._conn.execute(
        "SELECT unbound_at FROM story_session_bindings WHERE story_id = ? AND session_id = ?",
        (story_id, session),
    ).fetchone()
    return str(row["unbound_at"] or "")


def test_solo_unresolved_request_returns_options_without_writes(world):
    token, _ = _seed(world)
    resp = _call(world, "POST", "/v1/stories/story-sw-1/switch-request",
                 token=token, body={"session_id": "sess-1", "reason": "switch"})
    assert resp.status == 200, resp.payload
    data = resp.payload
    assert data["coordination_mode"] == "solo"
    assert data["resolved"] is False
    assert data["blockers"]
    assert data["options"] == ["continue", "unbind_only"]
    assert data["changed"] is False
    assert data["unbound"] is False
    assert data["binding_active"] is True
    assert _binding_unbound_at(world, "story-sw-1", "sess-1") == ""
    assert _events(world, "story.unbound") == []


def test_team_request_unbinds_and_emits_event(world):
    token, _ = _seed(world, mode="team")
    resp = _call(world, "POST", "/v1/stories/story-sw-1/switch-request",
                 token=token, body={"session_id": "sess-1", "reason": "switch"})
    assert resp.status == 200, resp.payload
    data = resp.payload
    assert data["coordination_mode"] == "team"
    assert data["changed"] is True
    assert data["unbound"] is True
    assert data["binding_active"] is False
    assert data["unbound_at"]
    assert _binding_unbound_at(world, "story-sw-1", "sess-1") != ""
    events = _events(world, "story.unbound")
    assert len(events) == 1
    payload = json.loads(events[0]["payload_json"] or "{}")
    assert payload["session_id"] == "sess-1"
    assert payload["coordination_mode"] == "team"
    # 未自动归档
    row = world._conn.execute("SELECT status FROM issues WHERE id = 'story-sw-1'").fetchone()
    assert row["status"] == "in_progress"


def test_request_rejects_branch_context(world):
    token, _ = _seed(world, mode="team")
    resp = _call(world, "POST", "/v1/stories/story-sw-1/switch-request",
                 token=token,
                 body={"session_id": "sess-1", "branch_id": "ab-1"})
    assert resp.status == 403, resp.payload
    assert resp.payload["code"] == "story_binding_owned_by_session"


def test_decision_unbind_only(world):
    token, _ = _seed(world)
    resp = _call(world, "POST", "/v1/stories/story-sw-1/switch-decision",
                 token=token, body={"session_id": "sess-1", "choice": "unbind_only"})
    assert resp.status == 200, resp.payload
    data = resp.payload
    assert data["changed"] is True
    assert data["unbound"] is True
    assert data["archived"] is False
    assert data["story_status"] == "in_progress"
    assert _binding_unbound_at(world, "story-sw-1", "sess-1") != ""
    assert len(_events(world, "story.unbound")) == 1
    row = world._conn.execute("SELECT status FROM issues WHERE id = 'story-sw-1'").fetchone()
    assert row["status"] == "in_progress"


def test_decision_archive_requires_resolved(world, monkeypatch):
    token, human = _seed(world)
    resp = _call(world, "POST", "/v1/stories/story-sw-1/switch-decision",
                 token=human,
                 body={"session_id": "sess-1", "choice": "archive_and_unbind",
                       "reason": "done", "confirm_archive": True})
    assert resp.status == 409, resp.payload
    assert resp.payload["code"] == "story_not_resolved"
    assert resp.payload["details"]["blockers"]


def test_decision_archive_requires_confirmation_then_archives(world, monkeypatch):
    _, human = _seed(world)
    monkeypatch.setattr(story_switch, "evaluate_resolved", lambda *a, **k: (True, []))
    # 无 confirm_archive ⇒ 400
    resp = _call(world, "POST", "/v1/stories/story-sw-1/switch-decision",
                 token=human,
                 body={"session_id": "sess-1", "choice": "archive_and_unbind",
                       "reason": "cleanup"})
    assert resp.status == 400, resp.payload
    assert resp.payload["code"] == "confirm_archive_required"
    assert _binding_unbound_at(world, "story-sw-1", "sess-1") == ""
    # 带 confirm_archive ⇒ 归档 + 解绑
    resp = _call(world, "POST", "/v1/stories/story-sw-1/switch-decision",
                 token=human,
                 body={"session_id": "sess-1", "choice": "archive_and_unbind",
                       "reason": "cleanup", "confirm_archive": True})
    assert resp.status == 200, resp.payload
    data = resp.payload
    assert data["archived"] is True
    assert data["unbound"] is True
    assert data["story_status"] == "archived"
    assert data["archived_from_status"] == "in_progress"
    assert _binding_unbound_at(world, "story-sw-1", "sess-1") != ""
    row = world._conn.execute("SELECT status FROM issues WHERE id = 'story-sw-1'").fetchone()
    assert row["status"] == "archived"
    assert len(_events(world, "story.archived")) == 1
    assert len(_events(world, "story.unbound")) == 1


def test_decision_unknown_field_and_missing_binding(world):
    token, human = _seed(world)
    resp = _call(world, "POST", "/v1/stories/story-sw-1/switch-decision",
                 token=token, body={"session_id": "sess-1", "choice": "unbind_only", "bogus": 1})
    assert resp.status == 400, resp.payload
    assert resp.payload["code"] == "invalid_argument"
    resp = _call(world, "POST", "/v1/stories/story-sw-1/switch-request",
                 token=human, body={"session_id": "sess-none"})
    assert resp.status == 404, resp.payload
    assert resp.payload["code"] == "story_binding_not_found"
