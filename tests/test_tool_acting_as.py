"""#398 · 内建 ``story`` / ``story_flow`` 工具的 ``acting_as`` 身份维度 —— 定向测试。

HTTP 的 ``X-Shepherd-Acting-As: self|owner`` 过去只对 API 客户端可用：内建工具
恒以 ``acting_as=self`` 构造凭据 ⇒ 被授予 ``:owner`` 作用域的智能体在对话里用不上。
本文件钉住四件事：

1. 两个工具的 schema 都暴露 ``acting_as``（enum ``self``/``owner``，default ``self``），
   handler 也收这个参数；
2. 非法取值 ⇒ 结构化错误 ``invalid_acting_as``，**不回落 self**、不执行任何写入；
3. 没有凭据 / 命令层可判的动作传 ``owner`` ⇒ ``acting_as_not_supported``（带可用清单）；
4. ``self``（默认）路径逐字不变：``_resolve_caller(verb)`` 的单参形状保持原样；
5. ``owner`` 走真命令层：``story(action='update', acting_as='owner')`` 真落库，
   审计 ``actor_uid`` 仍是智能体、``on_behalf`` 是责任主体（owner）。

定向测试：不跑全量 pytest。
"""

from __future__ import annotations

import asyncio
import json

import _flow_foundation_db as fx
import pytest

import shepherd.tools.issue as issue_mod
import shepherd.tools.issue_flow as flow_mod
from shepherd import identity_ownership as ownership
from shepherd.flow import commands, subjects

UID = "AGENTA0000000001"
OWNER = "human-owner"
PROFILE = "storyprobe"
PRJ = "prj-398"


def _write_agent_json(root, profile_id: str, uid: str) -> None:
    path = root / profile_id / "agent.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"uid": uid, "handle": profile_id, "agent_key": "shepk_test"}),
        encoding="utf-8",
    )


@pytest.fixture()
def world(tmp_path, monkeypatch):
    profiles = tmp_path / "profiles"
    monkeypatch.setenv("SHEPHERD_PROFILES_DIR", str(profiles))
    _write_agent_json(profiles, PROFILE, UID)

    identity_db = tmp_path / "identity" / "identity.db"
    identity_db.parent.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(identity_db))
    with ownership.OwnershipStore():
        pass

    conn = fx.make_db(tmp_path / "flow-398.db")
    fx.add_project(conn, PRJ)
    fx.add_account(conn, UID, owner_uid=OWNER)
    fx.add_account(conn, OWNER, kind="human")
    fx.bind_agent(UID, OWNER)
    fx.add_member(conn, UID, "maintainer", project_id=PRJ)
    fx.add_member(conn, OWNER, "owner", project_id=PRJ)

    # owner 维度需要 ``:owner`` 作用域（#51 P5a）—— 夹具默认只铺 self 授权。
    with ownership.OwnershipStore() as store:
        for scope in ("issue:write:owner", "issue:read:owner", "task:work:owner"):
            store.store.connection.execute(
                "INSERT OR IGNORE INTO agent_permission_grants"
                " (agent_uid, scope, acting_as, granted_by, granted_at)"
                " VALUES (?, ?, 'owner', 'test-fixture', '2026-01-01 00:00:00')",
                (UID, scope),
            )
        store.store.connection.commit()

    issue = commands.create_issue(
        subjects.build_credential(uid=UID, owner_uid=OWNER, authz_revision=1),
        project_id=PRJ,
        title="#398 测试需求",
        content="正文",
    )
    assert issue.ok, issue.to_dict()
    monkeypatch.setattr(issue_mod, "_create_caller", lambda: PROFILE)
    monkeypatch.setattr(flow_mod, "_PROFILE", PROFILE)
    yield {"conn": conn, "issue_id": issue.data["story_id"]}
    conn.close()


def _run(coro):
    return asyncio.run(coro)


def _payload(raw: str) -> dict:
    return json.loads(raw)


# ══════════════════════════════════════════════════════════════════════
# 1 · schema / handler 都暴露 acting_as
# ══════════════════════════════════════════════════════════════════════


def test_both_tool_schemas_expose_acting_as():
    for tool_def in (issue_mod.STORY_TOOL_DEF, flow_mod.STORY_FLOW_TOOL_DEF):
        prop = tool_def["input_schema"]["properties"]["acting_as"]
        assert prop["type"] == "string"
        assert prop["enum"] == ["self", "owner"]
        assert prop["default"] == "self"


# ══════════════════════════════════════════════════════════════════════
# 2 · 非法取值 ⇒ 结构化错误，不回落 self
# ══════════════════════════════════════════════════════════════════════


@pytest.mark.parametrize("bad", ["", "  ", "OWNERISH", "agent:abc"])
def test_invalid_acting_as_is_structured_error(world, bad):
    raw = _run(issue_mod.handler(
        action="update", story_id=world["issue_id"], title="x", acting_as=bad,
    ))
    payload = _payload(raw)
    assert payload["error"] == "invalid_acting_as"
    assert payload["allowed"] == ["self", "owner"]
    # 没执行：标题一字未改
    conn = world["conn"]
    row = conn.execute("SELECT title FROM issues WHERE id = ?", (world["issue_id"],)).fetchone()
    assert row["title"] == "#398 测试需求"

    flow_raw = _run(flow_mod.handler(
        action="complete", story_id=world["issue_id"], acting_as=bad,
    ))
    assert _payload(flow_raw)["error"] == "invalid_acting_as"


def test_acting_as_accepts_owner_case_insensitively():
    dimension, err = issue_mod.normalize_acting_as(" OWNER ", action="assign")
    assert (dimension, err) == ("owner", "")


# ══════════════════════════════════════════════════════════════════════
# 3 · 没有凭据层的动作传 owner ⇒ acting_as_not_supported
# ══════════════════════════════════════════════════════════════════════


def test_owner_not_supported_for_actions_without_command_path(world):
    raw = _run(issue_mod.handler(
        action="create", entity="story", title="不应落库", acting_as="owner",
    ))
    payload = _payload(raw)
    assert payload["error"] == "acting_as_not_supported"
    assert payload["supported_actions"] == ["assign", "update"]
    rows = world["conn"].execute("SELECT COUNT(*) AS n FROM issues WHERE title = ?", ("不应落库",)).fetchone()
    assert rows["n"] == 0


def test_story_flow_supports_owner_for_all_four_actions():
    for action in ("start", "progress", "advance", "complete"):
        dimension, err = issue_mod.normalize_acting_as(
            "owner", action=action, supported=flow_mod.STORY_FLOW_ACTIONS,
        )
        assert (dimension, err) == ("owner", "")


# ══════════════════════════════════════════════════════════════════════
# 4 · self（默认）路径逐字不变：单参 _resolve_caller 形状保持原样
# ══════════════════════════════════════════════════════════════════════


def test_default_self_path_calls_resolver_unchanged(world, monkeypatch):
    seen: list[str] = []

    def fake(verb: str):
        seen.append(verb)
        return None, json.dumps({"sentinel": verb})

    monkeypatch.setattr(issue_mod, "_resolve_caller", fake)
    raw = _run(issue_mod.handler(action="update", story_id=world["issue_id"], title="x"))
    assert _payload(raw) == {"sentinel": "修改"}
    assert seen == ["修改"]


# ══════════════════════════════════════════════════════════════════════
# 5 · owner 走真命令层：真落库 + 审计 actor_uid=agent / on_behalf=owner
# ══════════════════════════════════════════════════════════════════════


def test_update_as_owner_lands_and_records_on_behalf(world):
    raw = _run(issue_mod.handler(
        action="update", story_id=world["issue_id"], title="#398 owner 改的",
        reason="acting_as=owner", acting_as="owner",
    ))
    payload = _payload(raw)
    assert payload.get("ok", True) is True, payload
    assert "error" not in payload, payload

    conn = world["conn"]
    row = conn.execute("SELECT title, revision FROM issues WHERE id = ?", (world["issue_id"],)).fetchone()
    assert row["title"] == "#398 owner 改的"

    events = conn.execute(
        "SELECT actor_uid, on_behalf, action FROM domain_events "
        "WHERE resource_id = ? ORDER BY occurred_at_ms DESC",
        (world["issue_id"],),
    ).fetchall()
    latest = events[0]
    assert latest["actor_uid"] == UID, "审计 actor_uid 仍是智能体"
    assert latest["on_behalf"] == OWNER, "on_behalf 记责任主体（owner）"


def test_owner_without_grant_is_refused_not_fallen_back(world):
    """owner 维度不跳过授权级：把授权全撤掉后，own 维度必须被拒（不回落 self）。"""
    with ownership.OwnershipStore() as store:
        store.store.connection.execute(
            "DELETE FROM agent_permission_grants WHERE agent_uid = ?", (UID,),
        )
        store.store.connection.commit()
    raw = _run(issue_mod.handler(
        action="assign", story_id=world["issue_id"], assignee="someone",
        acting_as="owner",
    ))
    payload = _payload(raw)
    assert payload.get("rejected") or payload.get("error") or not payload.get("ok", True), payload
    assert "error" in payload or "code" in payload, payload


# ══════════════════════════════════════════════════════════════════════
# 6 · story_flow · owner 维度进同一套 ownership / authorization gate
# ══════════════════════════════════════════════════════════════════════


def _mk_phase_task(story_id: str, title: str = "任务一"):
    from shepherd.flow import db as flow_db

    phase = flow_db.create_phase(story_id, "阶段一", 1)
    task = flow_db.create_task(phase.id, story_id, title, 1)
    return phase, task


def test_story_flow_progress_done_as_owner_records_on_behalf(world):
    """owner 维度：progress(done) 落库 + 事件 actor_uid=agent / on_behalf=owner。"""
    _phase, task = _mk_phase_task(world["issue_id"])
    raw = _run(flow_mod.handler(
        action="progress", story_id=world["issue_id"], task_id=task.id,
        status="done", summary="owner 代报完成", acting_as="owner",
    ))
    payload = _payload(raw)
    assert "error" not in payload, payload

    conn = world["conn"]
    events = conn.execute(
        "SELECT actor_uid, on_behalf, action FROM domain_events "
        "WHERE resource_id = ? AND action = 'task.resolved'",
        (task.id,),
    ).fetchall()
    assert events, "progress(done) 应当写 task.resolved 事件"
    assert events[-1]["actor_uid"] == PROFILE
    assert events[-1]["on_behalf"] == OWNER


def test_story_flow_owner_without_grant_is_refused_no_progress(world):
    """无授权 ⇒ owner 维度被拒（不回落 self：进度条一条都不写）。"""
    _phase, task = _mk_phase_task(world["issue_id"])
    with ownership.OwnershipStore() as store:
        store.store.connection.execute(
            "DELETE FROM agent_permission_grants WHERE agent_uid = ?", (UID,),
        )
        store.store.connection.commit()

    raw = _run(flow_mod.handler(
        action="progress", story_id=world["issue_id"], task_id=task.id,
        status="in_progress", summary="不应落库", acting_as="owner",
    ))
    payload = _payload(raw)
    assert payload.get("rejected") is True, payload
    assert payload.get("acting_as") == "owner", payload
    assert payload.get("error"), payload

    conn = world["conn"]
    rows = conn.execute(
        "SELECT COUNT(*) AS n FROM flow_progress_log WHERE task_id = ?", (task.id,)
    ).fetchone()
    assert rows["n"] == 0, "被拒时不得回落 self 偷偷写进度"


def test_story_flow_owner_credential_missing_is_refused(world, monkeypatch):
    """调用者 profile 不可得 ⇒ owner 维度 fail closed（既有 self 路径不受影响）。"""
    _phase, task = _mk_phase_task(world["issue_id"])
    monkeypatch.setattr(flow_mod, "_PROFILE", "")
    raw = _run(flow_mod.handler(
        action="progress", story_id=world["issue_id"], task_id=task.id,
        status="in_progress", summary="调用者未知", acting_as="owner",
    ))
    payload = _payload(raw)
    assert payload.get("rejected") is True, payload
    assert payload.get("reason") == "caller_profile_missing", payload


def test_story_flow_self_default_path_unchanged(world):
    """默认（self）仍走原路径：不碰 owner 凭据，进度照常写。"""
    _phase, task = _mk_phase_task(world["issue_id"])
    raw = _run(flow_mod.handler(
        action="progress", story_id=world["issue_id"], task_id=task.id,
        status="in_progress", summary="self 默认",
    ))
    payload = _payload(raw)
    assert "error" not in payload, payload
    assert payload.get("task_current_status") == "in_progress", payload

    conn = world["conn"]
    rows = conn.execute(
        "SELECT COUNT(*) AS n FROM flow_progress_log WHERE task_id = ?", (task.id,)
    ).fetchone()
    assert rows["n"] == 1
    # self 路径不登记 on_behalf（逐字不变）：事件侧无 owner 维度残留。
    events = conn.execute(
        "SELECT on_behalf FROM domain_events WHERE resource_id = ?", (task.id,)
    ).fetchall()
    assert all((row["on_behalf"] or "") == "" for row in events)


def _as_dispatch_host(monkeypatch, host: str) -> None:
    """把「当前本体」钉成本用例要的身份（所有权闸 ``may_dispatch`` 读它）。"""
    from shepherd.flow import issue_owner as owner_mod

    monkeypatch.setattr(
        owner_mod, "current_actor",
        lambda: owner_mod.Actor(host=host, channel="cli"),
    )


def test_story_flow_start_as_owner_lands_via_command_layer(world, monkeypatch):
    """owner 维度：start 转交命令层 → 真落库 + 事件 on_behalf=owner。"""
    _as_dispatch_host(monkeypatch, UID)
    raw = _run(flow_mod.handler(
        action="start", story_id=world["issue_id"], acting_as="owner",
    ))
    payload = _payload(raw)
    assert payload.get("started") is True, payload
    assert payload.get("acting_as") == "owner", payload
    assert payload.get("on_behalf") == OWNER, payload

    conn = world["conn"]
    row = conn.execute(
        "SELECT status FROM issues WHERE id = ?", (world["issue_id"],)
    ).fetchone()
    assert row["status"] == "in_progress"


def test_story_flow_start_as_owner_without_grant_refused(world, monkeypatch):
    """owner 维度下 start 仍需有效授权：撤掉授权 ⇒ 拒，且不回落 self 改状态。"""
    _as_dispatch_host(monkeypatch, UID)
    with ownership.OwnershipStore() as store:
        store.store.connection.execute(
            "DELETE FROM agent_permission_grants WHERE agent_uid = ?", (UID,),
        )
        store.store.connection.commit()
    raw = _run(flow_mod.handler(
        action="start", story_id=world["issue_id"], acting_as="owner",
    ))
    payload = _payload(raw)
    assert payload.get("rejected") is True, payload
    assert payload.get("acting_as") == "owner", payload

    conn = world["conn"]
    row = conn.execute(
        "SELECT status FROM issues WHERE id = ?", (world["issue_id"],)
    ).fetchone()
    assert row["status"] != "in_progress", "被拒时不得回落 self 开始执行"


def test_story_flow_start_as_owner_still_respects_ownership_gate(world, monkeypatch):
    """owner 维度**不**跳过所有权闸：非所有者本体传 acting_as=owner 仍被拒。"""
    _as_dispatch_host(monkeypatch, "some-other-host")
    raw = _run(flow_mod.handler(
        action="start", story_id=world["issue_id"], acting_as="owner",
    ))
    payload = _payload(raw)
    assert payload.get("error") == "Ownership refused · 所有权闸拒绝", payload

    conn = world["conn"]
    row = conn.execute(
        "SELECT status FROM issues WHERE id = ?", (world["issue_id"],)
    ).fetchone()
    assert row["status"] != "in_progress"


def test_story_flow_advance_as_owner_marks_on_behalf(world, monkeypatch):
    """owner 维度：advance 顺带开始执行时，事件 on_behalf=owner（责任主体留痕）。"""
    from shepherd.flow import db as flow_db
    from shepherd.flow.lifecycle_actions import ACTION_STARTED

    _as_dispatch_host(monkeypatch, UID)
    p1 = flow_db.create_phase(world["issue_id"], "阶段一", 1)
    flow_db.create_phase(world["issue_id"], "阶段二", 2)
    task = flow_db.create_task(p1.id, world["issue_id"], "任务一", 1)
    flow_db.write_progress_log(
        story_id=world["issue_id"], task_id=task.id, status="done",
        summary="done", actor_uid=PROFILE, actor_kind="agent",
    )

    raw = _run(flow_mod.handler(
        action="advance", story_id=world["issue_id"], acting_as="owner",
    ))
    payload = _payload(raw)
    assert payload.get("advanced") is True, payload

    conn = world["conn"]
    rows = conn.execute(
        "SELECT actor_uid, on_behalf FROM domain_events "
        "WHERE resource_id = ? AND action = ?",
        (world["issue_id"], ACTION_STARTED),
    ).fetchall()
    assert rows, "advance 顺带开始执行应写开始事件"
    assert rows[-1]["on_behalf"] == OWNER
    assert rows[-1]["actor_uid"] == PROFILE
