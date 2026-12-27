"""0.7.0 · #432 M3 · 事件自动化六个动作（M2 三动作 + M3 的 append_task / notify / archive）。

真源：`docs/design/event-automation.md` §7（动作闭集 / 执行顺序 / §7.3 失败语义）。

判据：

1. 六个 v1 动作都在 ``ACTION_HANDLERS`` 里，且各自至少一条**真实命令层**成功路径。
2. 参数非法 / 目标不在项目 / 权限不足 / 动作失败 **整笔回滚** 都有独立断言。
3. ``notify`` 只写一条 ``automation.notify_requested`` 内核事件：**不发网络**、不碰业务表、
   接收人运行时再核一次「仍是本项目有效成员」。
4. ``archive`` 受归档守卫：自动化（非人类）只能自动归档 ``done``；其它状态 ⇒
   ``human_authorization_required``。
5. ``transition`` effect 白名单：``review_pass`` / ``qa_pass`` / ``confirm`` / ``reopen``
   一律 ``automation_effect_forbidden``（403）。
6. run log / action result 可审计（``actions_json`` 每条带 type / status / result / error）。
"""

from __future__ import annotations

import json
import socket
import sqlite3
import uuid
from dataclasses import dataclass

import pytest
import _flow_foundation_db as fx

from shepherd.flow import automation_actions as action_model
from shepherd.flow import automation_events as event_model
from shepherd.flow import automation_exec as exec_mod
from shepherd.flow import automation_principal as principal_mod
from shepherd.flow import automation_runner as runner_mod
from shepherd.flow import automation_rules as rule_model
from shepherd.flow import commands, subjects

PRJ = "prj-auto"
OWNER = "human-owner"
DEV = "dev-1"
DEV2 = "dev-2"
GHOST = "ghost-user"


@dataclass
class World:
    conn: sqlite3.Connection
    path: str


@pytest.fixture()
def world(tmp_path, monkeypatch):
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(tmp_path / "absent-identity.db"))
    path = tmp_path / "flow.db"
    conn = fx.make_db(path)
    fx.add_project(conn, PRJ)
    fx.add_account(conn, OWNER, kind="human")
    for uid in (DEV, DEV2):
        fx.add_account(conn, uid, owner_uid=OWNER)
        fx.bind_agent(uid, OWNER)
    fx.add_member(conn, OWNER, "owner", project_id=PRJ)
    fx.add_member(conn, DEV, "developer", project_id=PRJ)
    fx.add_member(conn, DEV2, "developer", project_id=PRJ)
    try:
        yield World(conn=conn, path=str(path))
    finally:
        conn.close()


def _owner() -> subjects.Credential:
    return subjects.Credential(uid=OWNER, key_label="k", verified=True)


def _dev() -> subjects.Credential:
    return subjects.Credential(
        uid=DEV, key_label="k2", verified=True, owner_uid=OWNER, authz_revision=1
    )


def _issue(world: World, title: str = "需求") -> str:
    res = commands.create_issue(_dev(), project_id=PRJ, title=title, content="c")
    assert res.ok, res.data
    return res.data["story_id"]


def _rule(
    world: World,
    *,
    actions: list[dict],
    trigger: list[str] | None = None,
    condition: dict | None = None,
    name: str = "规则",
    start_after: int = 0,
) -> str:
    res = commands.create_automation_rule(
        _owner(),
        project_id=PRJ,
        payload={
            "name": name,
            "description": "",
            "enabled": True,
            "trigger": {"events": list(trigger or ["story.created"])},
            "condition": condition or {},
            "actions": actions,
        },
        expected_revision=0,
        idempotency_key=f"k-{uuid.uuid4().hex}",
    )
    assert res.ok, res.data
    rule_id = res.data["rule"]["id"]
    world.conn.execute(
        "UPDATE automation_rules SET start_after_event_id = ? WHERE id = ?",
        (int(start_after), rule_id),
    )
    world.conn.commit()
    return rule_id


def _runs(world: World) -> list[sqlite3.Row]:
    return world.conn.execute(
        "SELECT * FROM automation_runs ORDER BY started_at_ms ASC"
    ).fetchall()


def _runner(world: World, **kwargs) -> runner_mod.AutomationRunner:
    return runner_mod.AutomationRunner(db_path=world.path, **kwargs)


def _set_status(world: World, issue_id: str, status: str) -> None:
    world.conn.execute("UPDATE issues SET status = ? WHERE id = ?", (status, issue_id))
    world.conn.commit()


def _issue_row(world: World, issue_id: str) -> sqlite3.Row:
    return world.conn.execute("SELECT * FROM issues WHERE id = ?", (issue_id,)).fetchone()


def _event(world: World, action: str, **where: str) -> sqlite3.Row | None:
    sql = "SELECT * FROM domain_events WHERE action = ?"
    params: list[str] = [action]
    for key, value in where.items():
        sql += f" AND {key} = ?"
        params.append(value)
    sql += " ORDER BY id DESC LIMIT 1"
    return world.conn.execute(sql, params).fetchone()


def _ctx(
    world: World,
    rule_id: str,
    *,
    action_type: str,
    issue_id: str = "",
    action_index: int = 0,
    event: dict | None = None,
) -> exec_mod.ActionContext:
    return exec_mod.ActionContext(
        conn=world.conn,
        project_id=PRJ,
        rule_id=rule_id,
        rule_revision=1,
        run_id="run-unit",
        event=event or {"event_type": "story.created", "resource_type": "issue", "resource_id": issue_id},
        issue_id=issue_id,
        task_id="",
        now_ms=1_700_000_000_000,
        action_index=action_index,
    )


# ── 1. 注册表：动作闭集全覆盖 ─────────────────────────────────────────────


def test_all_six_actions_are_registered() -> None:
    assert set(exec_mod.registered_actions()) == {
        "set_target_version",
        "assign",
        "transition",
        "append_task",
        "notify",
        "archive",
        "set_custom_field",
    }
    for action_type in action_model.ACTION_TYPES:
        assert exec_mod.handler_for(action_type) is not None, action_type
    # 动作可执行性单一来源：授权窄表 === 注册表（不多不少）
    assert set(principal_mod.ALLOWED_COMMAND_ACTIONS) == set(exec_mod.registered_actions())


# ── 2. append_task：走命令层（任务 + metadata.description + 审计事件）───────────


def test_append_task_success_writes_task_and_description_metadata(world: World) -> None:
    _runner(world).run_once()  # 游标基线
    issue_id = _issue(world)
    rule_id = _rule(
        world,
        actions=[
            {
                "type": "append_task",
                "title": "复核",
                "description": "自动化追加的复核任务",
                "role_key": "handler",
                "assignee_uid": DEV,
            }
        ],
    )
    stats = _runner(world).run_once()
    assert stats["runs_succeeded"] == 1, _runs(world)

    row = world.conn.execute(
        "SELECT * FROM flow_tasks WHERE issue_id = ?", (issue_id,)
    ).fetchone()
    assert row is not None
    assert row["title"] == "复核"
    assert row["role_key"] == "handler"
    assert row["assignee"] == DEV
    assert row["status"] == "assigned"
    assert json.loads(row["metadata"])["description"] == "自动化追加的复核任务"

    # 审计事件主体是自动化主体（不是任何人类），actor_agent=automation
    ev = _event(
        world, "task.appended", resource_type="task", resource_id=str(row["id"])
    )
    assert ev is not None
    assert ev["actor_uid"] == f"automation:{rule_id}"
    assert ev["actor_agent"] == "automation"

    # run log 可审计：动作结果带 task_id / description
    run = _runs(world)[-1]
    assert run["status"] == "succeeded"
    actions = json.loads(run["actions_json"])
    assert len(actions) == 1
    assert actions[0]["type"] == "append_task"
    assert actions[0]["status"] == "succeeded"
    assert actions[0]["result"]["task_id"] == row["id"]
    assert actions[0]["result"]["description"] == "自动化追加的复核任务"


def test_append_task_without_description_leaves_metadata_empty(world: World) -> None:
    _runner(world).run_once()
    issue_id = _issue(world)
    _rule(world, actions=[{"type": "append_task", "title": "只有标题", "role_key": "handler"}])
    assert _runner(world).run_once()["runs_succeeded"] == 1
    row = world.conn.execute(
        "SELECT * FROM flow_tasks WHERE issue_id = ?", (issue_id,)
    ).fetchone()
    assert row is not None
    assert json.loads(row["metadata"]) == {}


def test_append_task_on_terminal_issue_fails_and_rolls_back_whole_run(world: World) -> None:
    _runner(world).run_once()
    issue_id = _issue(world)
    _set_status(world, issue_id, "done")
    _rule(
        world,
        actions=[
            {"type": "assign", "assignee_uid": DEV},
            {"type": "append_task", "title": "终态追加", "role_key": "handler"},
        ],
    )
    stats = _runner(world).run_once()
    assert stats["runs_failed"] == 1, _runs(world)
    # 前一步 assign 的效果被整笔回滚
    assert str(_issue_row(world, issue_id)["assignee"] or "") == ""
    assert (
        world.conn.execute(
            "SELECT COUNT(*) AS n FROM flow_tasks WHERE issue_id = ?", (issue_id,)
        ).fetchone()["n"]
        == 0
    )
    failed = [r for r in _runs(world) if r["status"] == "failed"][-1]
    assert failed["error_code"] == "issue_terminal"
    actions = json.loads(failed["actions_json"])
    assert [a["status"] for a in actions] == ["succeeded", "failed"]
    assert actions[1]["error"]["code"] == "issue_terminal"


def test_append_task_unknown_role_is_rejected_at_runtime(world: World) -> None:
    """配置校验之外的运行期兜底：角色不存在 ⇒ 命令层拒（不写任务）。"""
    issue_id = _issue(world)
    rule_id = _rule(world, actions=[{"type": "append_task", "title": "x", "role_key": "handler"}])
    ctx = _ctx(world, rule_id, action_type="append_task", issue_id=issue_id)
    with pytest.raises(exec_mod.ActionError) as caught:
        exec_mod.execute_action(
            ctx, {"type": "append_task", "title": "x", "role_key": "no_such_role"}
        )
    assert caught.value.code == "invalid_workflow_config"
    assert (
        world.conn.execute(
            "SELECT COUNT(*) AS n FROM flow_tasks WHERE issue_id = ?", (issue_id,)
        ).fetchone()["n"]
        == 0
    )


def test_append_task_title_too_long_is_rejected(world: World) -> None:
    issue_id = _issue(world)
    rule_id = _rule(world, actions=[{"type": "append_task", "title": "x", "role_key": "handler"}])
    ctx = _ctx(world, rule_id, action_type="append_task", issue_id=issue_id)
    with pytest.raises(exec_mod.ActionError) as caught:
        exec_mod.execute_action(ctx, {"type": "append_task", "title": "t" * 201})
    assert caught.value.code == "invalid_argument"


# ── 3. notify：只写内核事件（无网络、无业务表写入）────────────────────────────


def test_notify_writes_ledger_event_only_and_never_touches_network(
    world: World, monkeypatch
) -> None:
    def _boom(*_args, **_kwargs):
        raise AssertionError("notify 不允许发起任何网络连接")

    monkeypatch.setattr(socket.socket, "connect", _boom)
    monkeypatch.setattr(socket, "create_connection", _boom)

    _runner(world).run_once()
    issue_id = _issue(world)
    rules_before = world.conn.execute("SELECT COUNT(*) AS n FROM automation_rules").fetchone()["n"]
    tasks_before = world.conn.execute("SELECT COUNT(*) AS n FROM flow_tasks").fetchone()["n"]
    rev_before = int(_issue_row(world, issue_id)["revision"] or 0)
    rule_id = _rule(
        world,
        actions=[
            {
                "type": "notify",
                "recipient_uids": [OWNER, DEV],
                "title": "有新需求",
                "message": "请看一眼",
            }
        ],
    )
    stats = _runner(world).run_once()
    assert stats["runs_succeeded"] == 1, _runs(world)

    ev = _event(world, rule_model.ACTION_NOTIFY_REQUESTED)
    assert ev is not None
    assert ev["actor_uid"] == f"automation:{rule_id}"
    assert ev["actor_agent"] == "automation"
    assert ev["resource_type"] == "issue"
    assert ev["resource_id"] == issue_id
    assert ev["project_id"] == PRJ
    payload = json.loads(ev["payload_json"])
    assert payload["recipient_uids"] == [OWNER, DEV]
    assert payload["title"] == "有新需求"
    assert payload["message"] == "请看一眼"
    assert payload["rule_id"] == rule_id
    assert payload["run_id"] == _runs(world)[-1]["id"]
    assert payload["delivery"] == "ledger_only"
    assert payload["action_index"] == 0
    assert payload["source_event_action"] == "story.created"
    run_id = _runs(world)[-1]["id"]
    assert ev["idempotency_key"] == f"automation:{run_id}:0"

    # 只写账本：业务表一行没动
    assert (
        world.conn.execute("SELECT COUNT(*) AS n FROM flow_tasks").fetchone()["n"]
        == tasks_before
    )
    assert int(_issue_row(world, issue_id)["revision"] or 0) == rev_before
    assert (
        world.conn.execute("SELECT COUNT(*) AS n FROM automation_rules").fetchone()["n"]
        == rules_before + 1
    )
    # 这条事件本身不会成为任何规则的触发源（automation: 主体 + 非触发目录）
    assert event_model.is_registered(rule_model.ACTION_NOTIFY_REQUESTED) is False

    run = _runs(world)[-1]
    actions = json.loads(run["actions_json"])
    assert actions[0]["status"] == "succeeded"
    assert actions[0]["result"]["event_id"] == ev["id"]
    assert actions[0]["result"]["delivery"] == "ledger_only"


def test_notify_event_cannot_be_used_as_rule_trigger(world: World) -> None:
    """通知事件不登记在 v1 事件目录 ⇒ 建不出以它为触发源的规则（无级联触发面）。"""
    res = commands.create_automation_rule(
        _owner(),
        project_id=PRJ,
        payload={
            "name": "级联",
            "description": "",
            "enabled": True,
            "trigger": {"events": [rule_model.ACTION_NOTIFY_REQUESTED]},
            "condition": {},
            "actions": [{"type": "assign", "assignee_uid": DEV}],
        },
        expected_revision=0,
        idempotency_key=f"k-{uuid.uuid4().hex}",
    )
    assert not res.ok
    assert res.code == "automation_rule_invalid"
    assert res.data["reason"] == "trigger_event_unknown"

    # 就算手工把 notify 规则和别的规则放在一起跑，通知事件本身也不会再触发任何 run
    _runner(world).run_once()
    _issue(world)
    _rule(
        world,
        name="通知",
        actions=[
            {"type": "notify", "recipient_uids": [OWNER], "title": "t", "message": "m"}
        ],
    )
    _rule(world, name="派活", actions=[{"type": "assign", "assignee_uid": DEV2}])
    stats = _runner(world).run_once()
    assert stats["runs_succeeded"] == 2, _runs(world)
    assert len(_runs(world)) == 2
    assert _event(world, rule_model.ACTION_NOTIFY_REQUESTED) is not None


def test_notify_recipient_revoked_member_fails_and_rolls_back(world: World) -> None:
    _runner(world).run_once()
    issue_id = _issue(world)
    _rule(
        world,
        actions=[
            {"type": "append_task", "title": "先执行", "role_key": "handler"},
            {"type": "notify", "recipient_uids": [DEV], "title": "t", "message": "m"},
        ],
    )
    # 规则建好之后吊销 DEV 的成员资格：接收人不再是本项目有效成员
    world.conn.execute(
        "UPDATE project_members SET revoked_at_ms = 1 WHERE project_id = ? AND uid = ?",
        (PRJ, DEV),
    )
    world.conn.commit()
    stats = _runner(world).run_once()
    assert stats["runs_failed"] == 1, _runs(world)
    assert (
        world.conn.execute(
            "SELECT COUNT(*) AS n FROM flow_tasks WHERE issue_id = ?", (issue_id,)
        ).fetchone()["n"]
        == 0
    )
    assert _event(world, rule_model.ACTION_NOTIFY_REQUESTED) is None
    failed = [r for r in _runs(world) if r["status"] == "failed"][-1]
    assert failed["error_code"] == exec_mod.CODE_AUTOMATION_NOTIFY_INVALID
    actions = json.loads(failed["actions_json"])
    assert actions[1]["error"]["details"]["reason"] == "recipient_not_member"


def test_notify_rejects_ghost_recipient_on_direct_execute(world: World) -> None:
    issue_id = _issue(world)
    rule_id = _rule(
        world,
        actions=[
            {"type": "notify", "recipient_uids": [OWNER], "title": "t", "message": "m"}
        ],
    )
    ctx = _ctx(world, rule_id, action_type="notify", issue_id=issue_id)
    with pytest.raises(exec_mod.ActionError) as caught:
        exec_mod.execute_action(
            ctx,
            {"type": "notify", "recipient_uids": [GHOST], "title": "t", "message": "m"},
        )
    assert caught.value.code == exec_mod.CODE_AUTOMATION_NOTIFY_INVALID
    assert caught.value.details["reason"] == "recipient_not_member"


@pytest.mark.parametrize(
    ("action", "reason"),
    [
        ({"type": "notify", "recipient_uids": [], "title": "t", "message": "m"},
         "recipient_uids_too_few"),
        ({"type": "notify", "recipient_uids": "dev-1", "title": "t", "message": "m"},
         "recipient_uids_not_array"),
        ({"type": "notify", "recipient_uids": [OWNER], "title": "", "message": "m"},
         "title_required"),
        ({"type": "notify", "recipient_uids": [OWNER], "title": "t" * 201, "message": "m"},
         "title_too_long"),
        ({"type": "notify", "recipient_uids": [OWNER], "title": "t", "message": ""},
         "message_required"),
        ({"type": "notify", "recipient_uids": [OWNER], "title": "t", "message": "m" * 2001},
         "message_too_long"),
        ({"type": "notify", "recipient_uids": [f"u{i}" for i in range(21)],
          "title": "t", "message": "m"},
         "recipient_uids_too_many"),
    ],
)
def test_notify_invalid_params_are_rejected(world: World, action: dict, reason: str) -> None:
    issue_id = _issue(world)
    rule_id = _rule(
        world,
        actions=[
            {"type": "notify", "recipient_uids": [OWNER], "title": "t", "message": "m"}
        ],
    )
    ctx = _ctx(world, rule_id, action_type="notify", issue_id=issue_id)
    with pytest.raises(exec_mod.ActionError) as caught:
        exec_mod.execute_action(ctx, action)
    assert caught.value.code == exec_mod.CODE_AUTOMATION_NOTIFY_INVALID
    assert caught.value.details["reason"] == reason


def test_notify_unavailable_ledger_is_fail_closed(world: World) -> None:
    """账本写不出（domain_events 被拿掉）⇒ 报错，不静默成功。"""
    issue_id = _issue(world)
    rule_id = _rule(
        world,
        actions=[
            {"type": "notify", "recipient_uids": [OWNER], "title": "t", "message": "m"}
        ],
    )
    world.conn.execute("DROP TABLE domain_events")
    world.conn.commit()
    ctx = _ctx(world, rule_id, action_type="notify", issue_id=issue_id)
    with pytest.raises(exec_mod.ActionError) as caught:
        exec_mod.execute_action(
            ctx,
            {"type": "notify", "recipient_uids": [OWNER], "title": "t", "message": "m"},
        )
    assert caught.value.code == exec_mod.CODE_AUTOMATION_NOTIFY_INVALID
    assert caught.value.details["reason"] == "notify_event_unavailable"


# ── 4. archive：归档守卫（自动化不是人类 ⇒ 只能自动归档 done）──────────────────


def test_archive_done_issue_succeeds(world: World) -> None:
    _runner(world).run_once()
    issue_id = _issue(world)
    _set_status(world, issue_id, "done")
    rule_id = _rule(world, actions=[{"type": "archive", "reason": "自动归档"}])
    stats = _runner(world).run_once()
    assert stats["runs_succeeded"] == 1, _runs(world)
    row = _issue_row(world, issue_id)
    assert row["status"] == "archived"
    assert row["archived_by"] == f"automation:{rule_id}"
    assert row["archive_reason"] == "自动归档"
    assert row["archived_from_status"] == "done"

    ev = _event(world, "story.archived", resource_id=issue_id)
    assert ev is not None
    assert ev["actor_uid"] == f"automation:{rule_id}"
    assert ev["actor_agent"] == "automation"

    run = _runs(world)[-1]
    actions = json.loads(run["actions_json"])
    assert actions[0]["type"] == "archive"
    assert actions[0]["status"] == "succeeded"
    assert actions[0]["result"]["status"] == "archived"
    assert actions[0]["result"]["archive_reason"] == "自动归档"


@pytest.mark.parametrize("status", ["open", "in_progress", "resolved", "reviewed"])
def test_archive_non_done_issue_is_refused_by_guard(world: World, status: str) -> None:
    """提前归档要人类授权：自动化（非人类）无权收口 ⇒ 拒绝 + 整笔回滚。"""
    _runner(world).run_once()
    issue_id = _issue(world)
    _set_status(world, issue_id, status)
    _rule(
        world,
        actions=[
            {"type": "assign", "assignee_uid": DEV},
            {"type": "archive", "reason": "想提前归档"},
        ],
    )
    stats = _runner(world).run_once()
    assert stats["runs_failed"] == 1, _runs(world)
    row = _issue_row(world, issue_id)
    assert row["status"] == status
    assert str(row["assignee"] or "") == ""
    failed = [r for r in _runs(world) if r["status"] == "failed"][-1]
    assert failed["error_code"] == "human_authorization_required"
    assert _event(world, "story.archived", resource_id=issue_id) is None


def test_archive_already_archived_is_idempotent(world: World) -> None:
    _runner(world).run_once()
    issue_id = _issue(world)
    _set_status(world, issue_id, "done")
    _rule(world, actions=[{"type": "archive", "reason": "第一次"}])
    assert _runner(world).run_once()["runs_succeeded"] == 1
    archived_count = world.conn.execute(
        "SELECT COUNT(*) AS n FROM domain_events WHERE action = 'story.archived'"
        " AND resource_id = ?",
        (issue_id,),
    ).fetchone()["n"]
    assert archived_count == 1

    # 同一 Issue 再触发一次（新事件）：已经归档 ⇒ 幂等成功、不重复记事件
    res = commands.update_issue(_dev(), issue_id=issue_id, title="再改一下")
    assert res.ok, res.data
    _rule(world, actions=[{"type": "archive", "reason": "第二次"}], trigger=["issue.updated"])
    stats = _runner(world).run_once()
    assert stats["runs_succeeded"] >= 1, _runs(world)
    assert (
        world.conn.execute(
            "SELECT COUNT(*) AS n FROM domain_events WHERE action = 'story.archived'"
            " AND resource_id = ?",
            (issue_id,),
        ).fetchone()["n"]
        == 1
    )


def test_archive_unknown_issue_is_rejected(world: World) -> None:
    _issue(world)
    rule_id = _rule(world, actions=[{"type": "archive", "reason": "x"}])
    ctx = _ctx(world, rule_id, action_type="archive", issue_id="issue-ghost")
    with pytest.raises(exec_mod.ActionError) as caught:
        exec_mod.execute_action(ctx, {"type": "archive", "reason": "x"})
    assert caught.value.code == "story_not_found"


# ── 5. transition：effect 白名单（门禁类 effect 一律 403）──────────────────────


@pytest.mark.parametrize(
    ("to_status", "effect"),
    [
        ("reviewed", "review_pass"),
        ("accepted", "qa_pass"),
        ("done", "confirm"),
        ("reopen", "reopen"),
    ],
)
def test_transition_gate_effects_are_forbidden(
    world: World, to_status: str, effect: str
) -> None:
    issue_id = _issue(world)
    _set_status(world, issue_id, "resolved")
    with pytest.raises(exec_mod.ActionError) as caught:
        exec_mod.resolve_transition_edge(world.conn, issue_id, to_status)
    assert caught.value.code == "automation_effect_forbidden"
    assert caught.value.details["effect"] == effect
    assert caught.value.details["http_status"] == 403
    assert exec_mod.ALLOWED_TRANSITION_EFFECTS == {"start", "normal", "resolve"}


# ── 6. runner + 六个动作端到端（真实命令层 + 临时 flow.db）─────────────────────


def test_runner_end_to_end_all_six_actions_across_two_runs(world: World) -> None:
    _runner(world).run_once()
    res = commands.create_version(_owner(), project_id=PRJ, name="v1")
    assert res.ok, res.data
    version_id = res.data["version"]["version_id"]
    # 0.7.1 · #260 M4b：set_custom_field 也要在端到端里真跑一次 ⇒ 先建字段 + 选中
    field_res = commands.create_custom_field(
        _owner(),
        key="auto_note",
        label="auto_note",
        value_type="string",
        applies_to="issue",
        visibility="project",
        reason="端到端字段",
        expected_revision=0,
        idempotency_key=f"k-{uuid.uuid4().hex}",
    )
    assert field_res.ok, field_res.data
    sel_res = commands.set_project_field_selection(
        _owner(),
        project_id=PRJ,
        mode="selected",
        field_keys=["auto_note"],
        reason="端到端选择",
        expected_revision=0,
        idempotency_key=f"k-{uuid.uuid4().hex}",
    )
    assert sel_res.ok, sel_res.data
    issue_id = _issue(world)

    _rule(
        world,
        name="六连",
        actions=[
            {"type": "set_target_version", "version_id": version_id},
            {"type": "assign", "assignee_uid": DEV},
            {"type": "append_task", "title": "跟进", "description": "端到端", "role_key": "handler"},
            {"type": "notify", "recipient_uids": [OWNER], "title": "已受理", "message": "ok"},
            {"type": "set_custom_field", "field_key": "auto_note", "value": "自动写入"},
            {"type": "transition", "to_status": "in_progress", "reason": "自动开始"},
        ],
    )
    stats = _runner(world).run_once()
    assert stats["runs_succeeded"] == 1, _runs(world)
    first = _runs(world)[-1]
    first_actions = json.loads(first["actions_json"])
    assert [a["type"] for a in first_actions] == [
        "set_target_version",
        "assign",
        "append_task",
        "notify",
        "set_custom_field",
        "transition",
    ]
    assert all(a["status"] == "succeeded" for a in first_actions)
    row = _issue_row(world, issue_id)
    assert row["status"] == "in_progress"
    assert row["assignee"] == DEV
    assert (
        world.conn.execute(
            "SELECT COUNT(*) AS n FROM flow_tasks WHERE issue_id = ?", (issue_id,)
        ).fetchone()["n"]
        == 1
    )
    assert _event(world, rule_model.ACTION_NOTIFY_REQUESTED) is not None

    # 第二个 run：done 后归档（第 6 个动作）
    _set_status(world, issue_id, "done")
    _rule(world, name="归档", actions=[{"type": "archive", "reason": "auto"}],
          trigger=["issue.updated"])
    res = commands.update_issue(_dev(), issue_id=issue_id, title="收尾")
    assert res.ok, res.data
    stats = _runner(world).run_once()
    assert stats["runs_succeeded"] >= 1, _runs(world)
    assert _issue_row(world, issue_id)["status"] == "archived"
    last = _runs(world)[-1]
    last_actions = json.loads(last["actions_json"])
    assert last_actions[0]["type"] == "archive"
    assert last_actions[0]["status"] == "succeeded"

    seen = set()
    for run in _runs(world):
        for action in json.loads(run["actions_json"]):
            seen.add(action["type"])
    assert seen == set(action_model.ACTION_TYPES)


# ── 7. 参数闭集 / 目标限定事件对应 Issue / 审计主体不冒充项目角色 ─────────────


def test_action_params_are_closed_set_and_cannot_retarget_issue(world: World) -> None:
    """动作参数闭集：不能带 ``issue_id`` / ``task_id`` 之类的越权目标（目标恒为事件对应的 Issue）。"""
    for extra in ("issue_id", "task_id", "story_id", "target_issue_id"):
        res = commands.create_automation_rule(
            _owner(),
            project_id=PRJ,
            payload={
                "name": "越权目标",
                "description": "",
                "enabled": True,
                "trigger": {"events": ["story.created"]},
                "condition": {},
                "actions": [{"type": "assign", "assignee_uid": DEV, extra: "issue-other"}],
            },
            expected_revision=0,
            idempotency_key=f"k-{uuid.uuid4().hex}",
        )
        assert not res.ok
        assert res.code == "automation_rule_invalid"
        assert res.data["reason"] == "unknown_action_field"


def test_action_targets_the_event_issue_only(world: World) -> None:
    """两个 Issue 同一事件：规则各跑一次，只改各自的 Issue（目标 = 事件对应 Issue）。"""
    _runner(world).run_once()
    first = _issue(world, "A")
    second = _issue(world, "B")
    _rule(
        world,
        actions=[{"type": "append_task", "title": "跟进", "role_key": "handler"}],
        condition={"path": "issue.id", "op": "eq", "value": first},
    )
    stats = _runner(world).run_once()
    assert stats["runs_succeeded"] == 1, _runs(world)
    counts = {
        row["issue_id"]: row["n"]
        for row in world.conn.execute(
            "SELECT issue_id, COUNT(*) AS n FROM flow_tasks GROUP BY issue_id"
        ).fetchall()
    }
    assert counts == {first: 1}
    assert second not in counts


def test_automation_principal_never_becomes_project_role(world: World) -> None:
    """审计主体 ``automation:<rule_id>`` 不写入 ``issue_roles`` / ``workflow_roles``。"""
    _runner(world).run_once()
    issue_id = _issue(world)
    rule_id = _rule(
        world,
        actions=[
            {"type": "assign", "assignee_uid": DEV},
            {"type": "append_task", "title": "跟进", "role_key": "handler"},
            {"type": "notify", "recipient_uids": [OWNER], "title": "t", "message": "m"},
        ],
    )
    assert _runner(world).run_once()["runs_succeeded"] == 1
    assert (
        world.conn.execute(
            "SELECT COUNT(*) AS n FROM issue_roles WHERE assignee_uid LIKE 'automation:%'"
        ).fetchone()["n"]
        == 0
    )
    assert (
        world.conn.execute(
            "SELECT COUNT(*) AS n FROM workflow_roles WHERE key LIKE 'automation%'"
        ).fetchone()["n"]
        == 0
    )
    # 自动化主体也不是项目成员
    principal = principal_mod.principal_uid(rule_id)
    assert (
        world.conn.execute(
            "SELECT COUNT(*) AS n FROM project_members WHERE uid = ?", (principal,)
        ).fetchone()["n"]
        == 0
    )
    assert issue_id


# ── 8. 自定义状态删除后规则行为（fail-closed / 不受影响）──────────────────────


def test_rule_not_referencing_status_keeps_working_after_status_delete(world: World) -> None:
    _runner(world).run_once()
    res = commands.create_workflow_status(
        _owner(), key="triage", label="待分诊", category="in_progress", reason="新增",
        expected_revision=0, idempotency_key=f"cs-{uuid.uuid4().hex}",
    )
    assert res.ok, res.data
    deleted = commands.delete_workflow_status(
        _owner(), key="triage", migrate_to="open", reason="清理",
        idempotency_key=f"ds-{uuid.uuid4().hex}",
    )
    assert deleted.ok, deleted.data
    issue_id = _issue(world)
    _rule(world, actions=[{"type": "assign", "assignee_uid": DEV}])
    stats = _runner(world).run_once()
    assert stats["runs_succeeded"] == 1, _runs(world)
    assert str(_issue_row(world, issue_id)["assignee"] or "") == DEV


def test_out_of_band_deleted_status_makes_rule_fail_closed(world: World) -> None:
    """绕过命令层强删状态（制造坏数据）⇒ 规则运行期 fail closed，不做任何写入。"""
    _runner(world).run_once()
    res = commands.create_workflow_status(
        _owner(), key="triage", label="待分诊", category="in_progress", reason="新增",
        expected_revision=0, idempotency_key=f"cs-{uuid.uuid4().hex}",
    )
    assert res.ok, res.data
    issue_id = _issue(world)
    _rule(
        world,
        actions=[
            {"type": "assign", "assignee_uid": DEV},
            {"type": "transition", "to_status": "triage", "reason": "自动"},
        ],
    )
    # 越权直改库：状态软删（命令层本会 409 挡住）
    world.conn.execute(
        "UPDATE workflow_statuses SET deleted_at_ms = 1 WHERE key = 'triage'"
    )
    world.conn.commit()
    stats = _runner(world).run_once()
    assert stats["runs_failed"] == 1, _runs(world)
    assert str(_issue_row(world, issue_id)["assignee"] or "") == ""
    failed = [r for r in _runs(world) if r["status"] == "failed"][-1]
    assert failed["error_code"] in ("automation_transition_unavailable", "workflow_config_invalid")


# ── 9. dry-run 预判（只读）─────────────────────────────────────────────────────


def test_dry_run_plans_new_actions_without_side_effects(world: World) -> None:
    _runner(world).run_once()
    issue_id = _issue(world)
    rule_id = _rule(
        world,
        actions=[
            {"type": "append_task", "title": "预判", "role_key": "handler"},
            {"type": "notify", "recipient_uids": [OWNER], "title": "t", "message": "m"},
            {"type": "archive", "reason": "x"},
        ],
    )
    before = _runs(world)
    cursor_before = runner_mod.read_cursor(world.conn)
    result = runner_mod.dry_run_rule(world.conn, project_id=PRJ, rule_id=rule_id)
    hit = [m for m in result["matched"] if m["trigger_matched"]]
    assert len(hit) == 1
    plans = hit[0]["actions"]
    assert [p["type"] for p in plans] == ["append_task", "notify", "archive"]
    assert plans[0]["executable"] is True
    assert plans[1]["executable"] is True
    assert plans[1]["delivery"] == "ledger_only"
    # open 状态归档：预判就说不可以（human_authorization_required）
    assert plans[2]["executable"] is False
    assert plans[2]["reason"] == "human_authorization_required"
    # 有一个动作不可执行 ⇒ 整条规则 would_run=False（dry-run 不改写预判，只报告）
    assert hit[0]["would_run"] is False
    assert hit[0]["skip_reason"] == "action_not_executable"
    # 只读：无 run、无任务、无事件、游标不动
    assert _runs(world) == before
    assert (
        world.conn.execute("SELECT COUNT(*) AS n FROM flow_tasks").fetchone()["n"] == 0
    )
    assert _event(world, rule_model.ACTION_NOTIFY_REQUESTED) is None
    assert runner_mod.read_cursor(world.conn) == cursor_before


def test_dry_run_plan_for_notify_ghost_recipient_not_executable(world: World) -> None:
    _runner(world).run_once()
    issue_id = _issue(world)
    rule_id = _rule(
        world,
        actions=[
            {"type": "notify", "recipient_uids": [OWNER], "title": "t", "message": "m"}
        ],
    )
    # 把规则里的接收人换成 ghost（模拟配置之后成员被删）
    world.conn.execute(
        "UPDATE automation_rules SET actions_json = ? WHERE id = ?",
        (
            json.dumps(
                [
                    {
                        "type": "notify",
                        "recipient_uids": [GHOST],
                        "title": "t",
                        "message": "m",
                    }
                ]
            ),
            rule_id,
        ),
    )
    world.conn.commit()
    result = runner_mod.dry_run_rule(world.conn, project_id=PRJ, rule_id=rule_id)
    plans = [p for m in result["matched"] for p in m["actions"]]
    assert plans and plans[0]["executable"] is False
    assert plans[0]["reason"] == exec_mod.CODE_AUTOMATION_NOTIFY_INVALID
    assert plans[0]["details"]["reason"] == "recipient_not_member"
    assert issue_id


# ── 10. 权限：M3 三动作与 M2 同一条自动化主体授权（被拒 ⇒ 零副作用）──────────────


@pytest.mark.parametrize(
    ("action_type", "action"),
    [
        ("append_task", {"type": "append_task", "title": "跟进", "role_key": "handler"}),
        (
            "notify",
            {"type": "notify", "recipient_uids": [OWNER], "title": "t", "message": "m"},
        ),
        ("archive", {"type": "archive", "reason": "自动归档"}),
    ],
)
def test_new_actions_are_denied_when_rule_is_disabled(
    world: World, action_type: str, action: dict
) -> None:
    """规则停用 ⇒ 自动化主体被拒（``automation_principal_denied`` / ``rule_disabled``）。

    六个动作共用同一条授权判定：M3 的三个新动作不因为「不查角色」而绕开它，被拒时
    **零副作用**（不建 Task、不改状态、不记通知事件）。
    """
    issue_id = _issue(world)
    _set_status(world, issue_id, "done")
    rule_id = _rule(world, actions=[action])
    world.conn.execute("UPDATE automation_rules SET enabled = 0 WHERE id = ?", (rule_id,))
    world.conn.commit()
    ctx = _ctx(world, rule_id, action_type=action_type, issue_id=issue_id)
    with pytest.raises(exec_mod.ActionError) as caught:
        exec_mod.execute_action(ctx, action)
    assert caught.value.code == principal_mod.CODE_AUTOMATION_PRINCIPAL_DENIED
    assert caught.value.details["reason"] == principal_mod.REASON_RULE_DISABLED
    assert (
        world.conn.execute(
            "SELECT COUNT(*) AS n FROM flow_tasks WHERE issue_id = ?", (issue_id,)
        ).fetchone()["n"]
        == 0
    )
    assert _issue_row(world, issue_id)["status"] == "done"
    assert _event(world, rule_model.ACTION_NOTIFY_REQUESTED) is None


def test_new_actions_reject_target_issue_outside_rule_project(world: World) -> None:
    """目标 Issue 不在规则所属项目 ⇒ ``project_mismatch`` 拒（另一个项目的 Task / 归档都不动）。"""
    other = "prj-other"
    fx.add_project(world.conn, other)
    fx.add_member(world.conn, OWNER, "owner", project_id=other)
    fx.add_member(world.conn, DEV, "developer", project_id=other)
    created = commands.create_issue(
        _dev(), project_id=other, title="别的项目", content="c"
    )
    assert created.ok, created.data
    other_issue = created.data["story_id"]
    _set_status(world, other_issue, "done")
    rule_id = _rule(
        world,
        actions=[
            {"type": "append_task", "title": "跟进", "role_key": "handler"},
            {"type": "archive", "reason": "自动归档"},
        ],
    )
    pairs = [
        ("append_task", {"type": "append_task", "title": "跟进", "role_key": "handler"}),
        ("archive", {"type": "archive", "reason": "自动归档"}),
    ]
    for index, (action_type, action) in enumerate(pairs):
        ctx = _ctx(
            world,
            rule_id,
            action_type=action_type,
            issue_id=other_issue,
            action_index=index,
        )
        with pytest.raises(exec_mod.ActionError) as caught:
            exec_mod.execute_action(ctx, action)
        assert caught.value.code == principal_mod.CODE_AUTOMATION_PRINCIPAL_DENIED
        assert caught.value.details["reason"] == principal_mod.REASON_PROJECT_MISMATCH
    assert (
        world.conn.execute(
            "SELECT COUNT(*) AS n FROM flow_tasks WHERE issue_id = ?", (other_issue,)
        ).fetchone()["n"]
        == 0
    )
    assert _issue_row(world, other_issue)["status"] == "done"


# ── 11. principal fail-closed：空 action 只对 notify 合法 ──────────────────────


def _principal_subject(world: World, rule_id: str, action_type: str, action: str):
    credential = principal_mod.credential_for(
        rule_id, rule_revision=1, action_type=action_type
    )
    return principal_mod.verify(
        credential, world.conn, now_ms=1_000, project_id=PRJ, action=action
    )


def test_principal_empty_action_is_denied_for_command_actions(world: World) -> None:
    """``assign`` 凭据 + ``action=""`` ⇒ 拒（空 action 不能绕过窄表放行命令动作）。

    旧逻辑 ``if command_action and command_action not in allowed`` 对空 action fail-open：
    任意已登记动作的凭据都会被 verified，窄表形同虚设。
    """
    rule_id = _rule(world, actions=[{"type": "assign", "assignee_uid": DEV}])
    subject = _principal_subject(world, rule_id, "assign", "")
    assert not subject.verified
    assert subject.failed.code == principal_mod.CODE_AUTOMATION_PRINCIPAL_DENIED
    assert subject.failed.details["reason"] == principal_mod.REASON_ACTION_NOT_ALLOWED


def test_principal_notify_rejects_any_command_action(world: World) -> None:
    """``notify`` 凭据 + 非空命令动作 ⇒ 拒（空集合一个命令入口都不放行）。"""
    rule_id = _rule(
        world,
        actions=[{"type": "notify", "recipient_uids": [OWNER], "title": "t", "message": "m"}],
    )
    subject = _principal_subject(world, rule_id, "notify", "issue:assign")
    assert not subject.verified
    assert subject.failed.code == principal_mod.CODE_AUTOMATION_PRINCIPAL_DENIED
    assert subject.failed.details["reason"] == principal_mod.REASON_ACTION_NOT_ALLOWED


def test_principal_notify_with_empty_action_is_verified(world: World) -> None:
    """``notify`` 凭据 + ``action=""`` ⇒ 通过（``_run_notify`` 不调命令层，继续可用）。"""
    rule_id = _rule(
        world,
        actions=[{"type": "notify", "recipient_uids": [OWNER], "title": "t", "message": "m"}],
    )
    subject = _principal_subject(world, rule_id, "notify", "")
    assert subject.verified, subject.checks
    assert subject.kind == "automation"


@pytest.mark.parametrize(
    ("action_type", "action", "command_action"),
    [
        (
            "append_task",
            {"type": "append_task", "title": "跟进", "role_key": "handler"},
            "task:update_status",
        ),
        ("archive", {"type": "archive", "reason": "自动归档"}, "story:archive"),
    ],
    ids=["append_task", "archive"],
)
def test_principal_declared_actions_still_pass_with_their_command_action(
    world: World, action_type: str, action: dict, command_action: str
) -> None:
    """``append_task`` / ``archive`` 带各自的正常命令动作仍通过；带错动作被拒。"""
    rule_id = _rule(world, actions=[action])
    ok = _principal_subject(world, rule_id, action_type, command_action)
    assert ok.verified, ok.checks
    wrong = _principal_subject(world, rule_id, action_type, "issue:gate_decide")
    assert not wrong.verified
    assert wrong.failed.details["reason"] == principal_mod.REASON_ACTION_NOT_ALLOWED
