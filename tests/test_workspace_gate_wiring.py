"""完成闸门接入点 · Completion-gate wiring.

钉三件事（设计 ``docs/design/workspace-scratch-lifecycle.md`` §3）：

  1. ``story_flow(action='complete')`` 在临时区还有未处置文件时**拒绝**，
     而且**不调完成服务**（拒绝在写库之前）；
  2. 三种处置走完后照常完成（调用完成服务）；
  3. 看板完成（``kanban_complete`` / worker）同样被拦；worker 直接 ``blocked``，
     不重试（重试只会烧预算再撞同一面墙）。

命令层 ``flow.commands.complete`` / HTTP 完成**不接闸门**，这是**有意**的边界：
接口调用方没有工作区（不是在自己的 scratch 里干活的智能体）。它仍受
Task 全完成 + 发布门禁约束；工作区文件用 ``shepherd workspace scratch check`` 看。
"""

from __future__ import annotations

import argparse
import asyncio
import json
from types import SimpleNamespace

import pytest

import shepherd.cli as cli
from shepherd.kanban import data as kanban_data
from shepherd.kanban import tools as kanban_tools
from shepherd.tools import issue_flow
from shepherd.workspace import layout, lifecycle

STORY = "issue-demo-1"


@pytest.fixture
def ws(monkeypatch, tmp_path):
    """干净工作区根 + 不带 profile 的调用者（除非用例自己设置）."""
    root = tmp_path / "workspaces" / "team"
    monkeypatch.setenv("SHEPHERD_HOME", str(tmp_path))
    monkeypatch.setenv("SHEPHERD_WORKSPACE", str(root))
    monkeypatch.delenv("SHEPHERD_PROFILE", raising=False)
    monkeypatch.setattr(issue_flow, "_PROFILE", "", raising=False)
    return root


def _stub_completion(monkeypatch) -> dict:
    """把「完成前的业务前置」全打成通过，只剩工作区闸门这一道真实逻辑."""
    calls: dict = {}

    monkeypatch.setattr(issue_flow, "ensure_schema", lambda: None, raising=False)
    monkeypatch.setattr(
        issue_flow, "get_issue", lambda sid: SimpleNamespace(title="demo"), raising=False
    )
    monkeypatch.setattr(issue_flow, "_owner_gate", lambda sid: None, raising=False)
    monkeypatch.setattr(issue_flow, "refresh_phase_statuses", lambda sid: None, raising=False)
    monkeypatch.setattr(
        issue_flow, "check_story_complete", lambda sid: (True, "all done", []), raising=False
    )

    def fake_resolve(story_id, *, surface="", conn=None, expected_revision=None):
        calls["resolved"] = story_id
        return {
            "story_id": story_id,
            "status": "resolved",
            "revision": 1,
            "changed": True,
            "gate_mode": "",
            "gates": [],
            "note": "",
        }

    monkeypatch.setattr(issue_flow._completion, "resolve_issue", fake_resolve, raising=False)

    async def fake_card(story_id):
        return {"outcome": ""}

    monkeypatch.setattr(issue_flow, "request_acceptance_card", fake_card, raising=False)
    return calls


# ── story_flow(complete) ─────────────────────────────────────────

def test_story_completion_refused_while_scratch_is_unsettled(ws, monkeypatch):
    calls = _stub_completion(monkeypatch)
    lifecycle.write(layout.KIND_SCRATCH, "leftover.md", "# draft\n", story_id=STORY)

    raw = asyncio.run(issue_flow.complete_handler(STORY))
    payload = json.loads(raw)

    assert payload["completed"] is False and payload["blocked"] is True
    assert payload["error"] == "scratch_not_settled"
    assert [row["path"] for row in payload["unhandled"]] == [
        f"scratch/story-{STORY}/leftover.md"
    ]
    assert payload["hint"], "拒绝必须可行动（给出三种处置方式）"
    assert "resolved" not in calls, "被拒的完成不能调完成服务（写库之前就拦）"


def test_story_completion_also_checks_the_calling_agent_scratch(ws, monkeypatch):
    calls = _stub_completion(monkeypatch)
    monkeypatch.setattr(issue_flow, "_PROFILE", "tester", raising=False)
    lifecycle.write(layout.KIND_SCRATCH, "draft.md", "# d\n", agent="tester")

    payload = json.loads(asyncio.run(issue_flow.complete_handler(STORY)))

    assert payload["error"] == "scratch_not_settled"
    assert payload["unhandled"][0]["path"] == "scratch/agent-tester/draft.md"
    assert "resolved" not in calls


def test_story_completion_goes_through_once_everything_is_settled(ws, monkeypatch):
    calls = _stub_completion(monkeypatch)
    lifecycle.write(layout.KIND_SCRATCH, "keep.md", "# k\n", story_id=STORY)
    lifecycle.promote(f"scratch/story-{STORY}/keep.md")

    payload = json.loads(asyncio.run(issue_flow.complete_handler(STORY)))

    assert payload["completed"] is True
    assert calls["resolved"] == STORY
    assert (ws / "knowledge" / "inbox" / "keep.md").is_file()


# ── 看板完成 · Kanban completion ─────────────────────────────────

def _fake_task(task_id: str = "t-1", assignee: str = "") -> SimpleNamespace:
    return SimpleNamespace(
        id=task_id,
        title="demo task",
        body="",
        assignee=assignee,
        status="running",
        priority=0,
        workspace_kind="dir",
        workspace_path="",
        created_by="",
        created_at="",
        started_at="",
        completed_at="",
        run_count=1,
        max_attempts=3,
        last_heartbeat="",
        parents=[],
        children=[],
        comments=[],
        summary="",
        metadata={},
    )


def test_kanban_complete_refused_while_scratch_is_unsettled(ws, monkeypatch):
    task = _fake_task()
    monkeypatch.setattr(kanban_data, "get_task", lambda tid: task, raising=False)
    written: dict = {}
    monkeypatch.setattr(
        kanban_data, "update_task_status",
        lambda tid, status, **kw: written.update({"status": status}), raising=False,
    )
    monkeypatch.setattr(
        kanban_data, "check_and_promote_children", lambda tid: [], raising=False
    )
    lifecycle.write(layout.KIND_SCRATCH, "tmp.log", "x", task_id=task.id)

    payload = json.loads(asyncio.run(kanban_tools.kanban_complete(task.id)))

    assert payload["completed"] is False
    assert payload["error"] == "scratch_not_settled"
    assert payload["unhandled"][0]["path"] == "scratch/task-t-1/tmp.log"
    assert "status" not in written, "被拦的完成不能把任务标成 done"


def test_kanban_complete_passes_when_scratch_is_clean(ws, monkeypatch):
    task = _fake_task(assignee="tester")
    monkeypatch.setattr(kanban_data, "get_task", lambda tid: task, raising=False)
    written: dict = {}
    monkeypatch.setattr(
        kanban_data, "update_task_status",
        lambda tid, status, **kw: written.update({"status": status}), raising=False,
    )
    monkeypatch.setattr(
        kanban_data, "check_and_promote_children", lambda tid: [], raising=False
    )

    async def fake_deliver(*args, **kwargs):
        return {}

    monkeypatch.setattr(kanban_tools, "_deliver_task_terminal", fake_deliver, raising=False)

    payload = json.loads(asyncio.run(kanban_tools.kanban_complete(task.id, summary="done")))

    assert payload["completed"] == task.id
    assert written["status"] == "done"


def test_worker_blocks_instead_of_completing_on_unsettled_scratch(ws, monkeypatch):
    """worker 走的是 ``data.update_task_status`` 直写路径 —— 同样要拦，且**不重试**."""
    from shepherd.kanban import worker as kanban_worker

    task = _fake_task(task_id="t-w1", assignee="tester")
    task.status = "running"
    monkeypatch.setattr(kanban_data, "get_task", lambda tid: task, raising=False)
    statuses: list[str] = []
    monkeypatch.setattr(
        kanban_data, "update_task_status",
        lambda tid, status, **kw: statuses.append(status), raising=False,
    )
    comments: list[str] = []
    monkeypatch.setattr(
        kanban_data, "add_comment",
        lambda tid, author, body: comments.append(body), raising=False,
    )
    lifecycle.write(layout.KIND_SCRATCH, "left.log", "x", task_id=task.id)

    async def fake_loop(prompt: str, profile: str) -> str:
        return "done the work"

    result = asyncio.run(kanban_worker.Worker(task.id).run(fake_loop))

    assert "SCRATCH_NOT_SETTLED" in result
    assert "blocked" in statuses
    assert "done" not in statuses, "有未处置文件时不能标 done"
    assert comments and "scratch/task-t-w1/left.log" in comments[-1]


# ── CLI 入口 · CLI ───────────────────────────────────────────────

def _ns(**kwargs) -> argparse.Namespace:
    base = dict(
        command="workspace",
        workspace_base=None,
        workspace_action="scratch",
        scratch_action="check",
        task_id="",
        story_id="",
        agent="",
        json=False,
        apply=False,
    )
    base.update(kwargs)
    return argparse.Namespace(**base)


def test_cli_scratch_check_exit_codes(ws, capsys):
    assert cli._handle_workspace(_ns(task_id="t-cli")) == 0

    lifecycle.write(layout.KIND_SCRATCH, "x.log", "x", task_id="t-cli")
    assert cli._handle_workspace(_ns(task_id="t-cli")) == 1
    out = capsys.readouterr().out
    assert "scratch/task-t-cli/x.log" in out


def test_cli_promote_moves_the_file_and_check_then_passes(ws, capsys):
    lifecycle.write(layout.KIND_SCRATCH, "n.md", "# n\n", task_id="t-cli2")

    rc = cli._handle_workspace(
        _ns(
            workspace_action="knowledge",
            knowledge_action="promote",
            source="scratch/task-t-cli2/n.md",
            to="",
            project="",
            task_id="t-cli2",
        )
    )
    assert rc == 0
    assert not (ws / "scratch" / "task-t-cli2" / "n.md").exists()
    assert (ws / "knowledge" / "inbox" / "n.md").is_file()
    assert cli._handle_workspace(_ns(task_id="t-cli2")) == 0


def test_cli_rejects_missing_action(ws, capsys):
    assert cli._handle_workspace(_ns(workspace_action="")) == 2
    assert cli._handle_workspace(_ns(workspace_action="knowledge", knowledge_action="")) == 2
    assert cli._handle_workspace(_ns(scratch_action="")) == 2


# ── 有界拒绝载荷 · Bounded gate payloads (#148) ──────────────────

def _seed_unsettled(ws, owner: str, count: int) -> None:
    base = ws / "scratch" / owner
    base.mkdir(parents=True, exist_ok=True)
    for index in range(count):
        (base / f"f{index:03d}.log").write_text("x", encoding="utf-8")


def test_story_completion_blocked_payload_is_bounded(ws, monkeypatch):
    calls = _stub_completion(monkeypatch)
    _seed_unsettled(ws, f"story-{STORY}", 45)

    payload = json.loads(asyncio.run(issue_flow.complete_handler(STORY)))

    assert payload["error"] == "scratch_not_settled"
    assert len(payload["unhandled"]) == 20
    assert payload["unhandled_total"] == 45
    assert payload["truncated"] is True
    assert payload["max_listed"] == 20
    assert "resolved" not in calls


def test_kanban_complete_blocked_payload_is_bounded(ws, monkeypatch):
    task = _fake_task(task_id="t-9")
    monkeypatch.setattr(kanban_data, "get_task", lambda tid: task, raising=False)
    written: dict = {}
    monkeypatch.setattr(
        kanban_data, "update_task_status",
        lambda tid, status, **kw: written.update({"status": status}), raising=False,
    )
    monkeypatch.setattr(
        kanban_data, "check_and_promote_children", lambda tid: [], raising=False
    )
    _seed_unsettled(ws, "task-t-9", 45)

    payload = json.loads(asyncio.run(kanban_tools.kanban_complete(task.id)))

    assert payload["completed"] is False
    assert payload["error"] == "scratch_not_settled"
    assert len(payload["unhandled"]) == 20
    assert payload["unhandled_total"] == 45
    assert payload["truncated"] is True
    assert "status" not in written


def test_worker_comment_is_bounded_with_exact_total(ws, monkeypatch):
    from shepherd.kanban import worker as kanban_worker

    task = _fake_task(task_id="t-w2", assignee="tester")
    task.status = "running"
    monkeypatch.setattr(kanban_data, "get_task", lambda tid: task, raising=False)
    monkeypatch.setattr(kanban_data, "update_task_status", lambda *a, **kw: None, raising=False)
    comments: list[str] = []
    monkeypatch.setattr(
        kanban_data, "add_comment",
        lambda tid, author, body: comments.append(body), raising=False,
    )
    _seed_unsettled(ws, "task-t-w2", 45)

    async def fake_loop(prompt: str, profile: str) -> str:
        return "done"

    asyncio.run(kanban_worker.Worker(task.id).run(fake_loop))

    assert comments and "45 file(s)" in comments[-1]
    assert "…and 25 more." in comments[-1]
    assert comments[-1].count("scratch/task-t-w2/") == 20
