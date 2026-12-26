"""0.7.0 · #432 M2 · 事件自动化 runner（lease / 游标 / 事务 / 幂等 / 限流 / 停用 / dry-run）。

真源：`docs/design/event-automation.md` §3（运行模型）/ §9（run log）/ §10（限流与停用）。

判据：

1. **单活 lease** —— 同一租约名（``automation``）：第二个持有者拿不到；过期可接管；
   ``run_once`` 拿不到租约时返回 ``acquired=False`` 且不处理事件。
2. **游标** —— 首次启动从当前 ``max(domain_events.id)`` 起步（不重放历史）；
   每处理完一个事件游标单调前进；重启（新进程）从游标续跑，不重不漏。
3. **幂等** —— 唯一 ``(rule_id, event_id)``：同一事件重放不会再执行第二次。
4. **单规则单事务** —— 任一动失败 ⇒ 整笔回滚（前面动作的效果也不留），另写 ``failed``
   run；失败不拖垮同事件的其他规则。
5. **防循环** —— ``actor_uid`` 以 ``automation:`` 开头的事件跳过。
6. **限流** —— 单规则 60/min / 项目 300/min 命中 ⇒ 写 ``failed`` run
   （``error_code=automation_rate_limited``），不执行动作。
7. **自动停用** —— 连续失败 5 次 ⇒ ``enabled=0`` / ``disabled_reason=too_many_failures``
   + 写 ``automation.rule_disabled`` 审计事件；成功清零计数。
8. **dry-run** —— 只读：不写 run、不动游标、不改 Issue。
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from dataclasses import dataclass

import pytest
import _flow_foundation_db as fx

from shepherd.flow import automation_exec as exec_mod
from shepherd.flow import automation_principal as principal_mod
from shepherd.flow import automation_runner as runner_mod
from shepherd.flow import commands, status_policy, subjects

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


def _assignee(world: World, issue_id: str) -> str:
    row = world.conn.execute(
        "SELECT assignee FROM issues WHERE id = ?", (issue_id,)
    ).fetchone()
    return str(row["assignee"] or "")


def _status(world: World, issue_id: str) -> str:
    row = world.conn.execute(
        "SELECT status FROM issues WHERE id = ?", (issue_id,)
    ).fetchone()
    return str(row["status"] or "")


def _revoke_member(world: World, uid: str) -> None:
    """吊销项目成员资格（**配置校验之后**才失败 —— 用来造运行期动作失败）。"""
    world.conn.execute(
        "UPDATE project_members SET revoked_at_ms = 1, revoked_by = 'tester'"
        " WHERE uid = ? AND project_id = ?",
        (uid, PRJ),
    )
    world.conn.commit()


# ── 1. 单活 lease ────────────────────────────────────────────────────────────


def test_lease_is_single_holder_and_expires(world: World) -> None:
    conn = world.conn
    now = 1_000_000
    assert runner_mod.acquire_lease(conn, "owner-a", now_ms=now, ttl_ms=1_000) is True
    # 第二个持有者在租约有效期内拿不到
    assert runner_mod.acquire_lease(conn, "owner-b", now_ms=now + 10, ttl_ms=1_000) is False
    assert runner_mod.lease_holder(conn, now_ms=now + 10) == "owner-a"
    # 同一持有者可续约
    assert runner_mod.acquire_lease(conn, "owner-a", now_ms=now + 20, ttl_ms=1_000) is True
    # 过期后别人可以接管
    assert runner_mod.acquire_lease(conn, "owner-b", now_ms=now + 1_100, ttl_ms=1_000) is True
    assert runner_mod.lease_holder(conn, now_ms=now + 1_100) == "owner-b"
    # 主动释放后空闲
    runner_mod.release_lease(conn, "owner-b")
    assert runner_mod.lease_holder(conn, now_ms=now + 1_100) == ""


def test_run_once_skips_when_lease_held_by_other(world: World) -> None:
    _issue(world)
    _rule(world, actions=[{"type": "assign", "assignee_uid": DEV}])
    holder = _runner(world, owner="other")
    assert runner_mod.acquire_lease(
        world.conn, "other", now_ms=runner_mod.guard.now_ms() + 60_000, ttl_ms=600_000
    )
    stats = _runner(world, owner="me").run_once()
    assert stats["acquired"] is False
    assert stats["processed_events"] == 0
    assert _runs(world) == []
    assert holder is not None


# ── 2. 游标 ──────────────────────────────────────────────────────────────────


def test_first_tick_starts_from_current_max_event_id(world: World) -> None:
    issue_id = _issue(world)
    _rule(world, actions=[{"type": "assign", "assignee_uid": DEV}])
    stats = _runner(world).run_once()
    assert stats["processed_events"] == 0
    assert _runs(world) == []
    assert _assignee(world, issue_id) == ""


def test_cursor_advances_and_restart_resumes(world: World) -> None:
    _runner(world).run_once()  # 落基线
    issue_id = _issue(world)
    _rule(world, actions=[{"type": "assign", "assignee_uid": DEV}])
    stats = _runner(world).run_once()
    assert stats["runs_succeeded"] == 1
    assert _assignee(world, issue_id) == DEV
    cursor = runner_mod.read_cursor(world.conn)
    assert cursor == int(stats["cursor_after"]) > 0
    # 重启（新实例、新 owner）从游标续跑：不重不漏
    again = _runner(world, owner="restarted").run_once()
    assert again["runs_succeeded"] == 0
    assert again["cursor_after"] >= cursor
    assert runner_mod.read_cursor(world.conn) == int(again["cursor_after"])


# ── 3. 幂等 ──────────────────────────────────────────────────────────────────


def test_same_rule_event_never_runs_twice(world: World) -> None:
    _runner(world).run_once()
    issue_id = _issue(world)
    rule_id = _rule(world, actions=[{"type": "assign", "assignee_uid": DEV}])
    _runner(world).run_once()
    assert len(_runs(world)) == 1
    # 把游标拨回去重放同一事件 ⇒ (rule_id, event_id) 已有终态 run ⇒ 不再执行
    event_id = int(world.conn.execute("SELECT MAX(id) FROM domain_events").fetchone()[0])
    world.conn.execute(
        "UPDATE automation_runner_state SET last_event_id = ? WHERE runner_name = ?",
        (event_id - 1, runner_mod.rule_model.RUNNER_NAME),
    )
    world.conn.commit()
    stats = _runner(world).run_once()
    assert stats["runs_succeeded"] == 0
    assert len(_runs(world)) == 1
    assert _assignee(world, issue_id) == DEV
    assert rule_id  # 规则存在


# ── 4. 单规则单事务 / 回滚 / failed run ──────────────────────────────────────


def test_action_failure_rolls_back_whole_run(world: World) -> None:
    _runner(world).run_once()
    issue_id = _issue(world)
    _rule(
        world,
        actions=[
            {"type": "assign", "assignee_uid": DEV},
            {"type": "assign", "assignee_uid": DEV2},
        ],
    )
    # 配置校验时 DEV2 是有效成员；之后吊销资格 ⇒ 第二个动作在**运行期**失败
    _revoke_member(world, DEV2)
    stats = _runner(world).run_once()
    assert stats["runs_failed"] == 1
    # 第一个动作的写入也回滚了
    assert _assignee(world, issue_id) == ""
    rows = _runs(world)
    assert len(rows) == 1
    assert rows[0]["status"] == "failed"
    assert rows[0]["error_code"]
    actions = json.loads(rows[0]["actions_json"])
    assert [a["status"] for a in actions] == ["succeeded", "failed"]
    assert "code" in actions[1]["error"]


def test_failed_run_does_not_block_other_rules(world: World) -> None:
    _runner(world).run_once()
    issue_id = _issue(world)
    _rule(world, name="坏规则", actions=[{"type": "assign", "assignee_uid": DEV2}])
    _rule(world, name="好规则", actions=[{"type": "assign", "assignee_uid": DEV}])
    _revoke_member(world, DEV2)
    stats = _runner(world).run_once()
    assert stats["runs_succeeded"] == 1
    assert stats["runs_failed"] == 1
    assert _assignee(world, issue_id) == DEV


# ── 5. 防循环 ────────────────────────────────────────────────────────────────


def test_events_from_automation_actor_are_skipped(world: World) -> None:
    _runner(world).run_once()
    issue_id = _issue(world)
    _rule(world, actions=[{"type": "assign", "assignee_uid": DEV}], trigger=["issue.assigned"])
    world.conn.execute(
        "INSERT INTO domain_events (occurred_at_ms, actor_uid, action, resource_type,"
        " resource_id, project_id, payload_json) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            1_700_000_000_000,
            "automation:rule_0123456789abcdef",
            "issue.assigned",
            "issue",
            issue_id,
            PRJ,
            "{}",
        ),
    )
    world.conn.commit()
    stats = _runner(world).run_once()
    assert stats["runs_succeeded"] == 0
    assert _runs(world) == []


# ── 6. 限流 ──────────────────────────────────────────────────────────────────


def test_rate_limit_writes_failed_run_without_actions(world: World) -> None:
    _runner(world).run_once()
    issue_id = _issue(world)
    rule_id = _rule(world, actions=[{"type": "assign", "assignee_uid": DEV}])
    now = runner_mod.guard.now_ms()
    # 制造 60 条窗口内已存在的成功 run（占满单规则 60/min 的额度）
    for i in range(60):
        world.conn.execute(
            "INSERT INTO automation_runs (id, project_id, rule_id, rule_revision, rule_name,"
            " event_id, event_action, trigger_actor_uid, resource_type, resource_id, issue_id,"
            " status, actions_json, error_code, error_message, started_at_ms,"
            " finished_at_ms, duration_ms) VALUES (?, ?, ?, 1, 'r', ?, 'story.created', '',"
            " 'issue', ?, ?, 'succeeded', '[]', '', '', ?, ?, 1)",
            (
                runner_mod.rule_model.new_run_id(),
                PRJ,
                rule_id,
                900_000 + i,
                issue_id,
                issue_id,
                now - 1_000,
                now - 1_000,
            ),
        )
    world.conn.commit()
    stats = _runner(world).run_once()
    assert stats["runs_failed"] == 1
    assert _assignee(world, issue_id) == ""
    row = world.conn.execute(
        "SELECT status, error_code, actions_json FROM automation_runs"
        " WHERE status = 'failed'"
    ).fetchone()
    assert row["status"] == "failed"
    assert row["error_code"] == runner_mod.CODE_RATE_LIMITED
    assert json.loads(row["actions_json"]) == []


# ── 7. 自动停用 ──────────────────────────────────────────────────────────────


def test_five_consecutive_failures_disable_rule(world: World) -> None:
    _runner(world).run_once()
    rule_id = _rule(
        world,
        actions=[{"type": "assign", "assignee_uid": DEV2}],
        trigger=["story.created"],
    )
    _revoke_member(world, DEV2)
    for i in range(runner_mod.FAILURE_LIMIT):
        _issue(world, title=f"t{i}")
        _runner(world).run_once()
    row = world.conn.execute(
        "SELECT enabled, consecutive_failures, disabled_reason FROM automation_rules"
        " WHERE id = ?",
        (rule_id,),
    ).fetchone()
    assert int(row["enabled"]) == 0
    assert int(row["consecutive_failures"]) == runner_mod.FAILURE_LIMIT
    assert row["disabled_reason"] == "too_many_failures"
    events = world.conn.execute(
        "SELECT action, payload_json FROM domain_events WHERE action ="
        " 'automation.rule_disabled'"
    ).fetchall()
    assert len(events) == 1
    payload = json.loads(events[0]["payload_json"])
    assert payload["reason"] == "too_many_failures"
    assert payload["consecutive_failures"] == runner_mod.FAILURE_LIMIT
    # 停用后不再产生新 run
    before = len(_runs(world))
    _issue(world, title="after-disable")
    _runner(world).run_once()
    assert len(_runs(world)) == before


def test_success_resets_consecutive_failures(world: World) -> None:
    _runner(world).run_once()
    rule_id = _rule(world, actions=[{"type": "assign", "assignee_uid": DEV2}])
    _revoke_member(world, DEV2)
    _issue(world)
    _runner(world).run_once()
    assert int(
        world.conn.execute(
            "SELECT consecutive_failures FROM automation_rules WHERE id = ?", (rule_id,)
        ).fetchone()[0]
    ) == 1
    # 把动作换成合法值（模拟人改了规则后重新跑）
    world.conn.execute(
        "UPDATE automation_rules SET actions_json = ?, consecutive_failures = 1"
        " WHERE id = ?",
        (json.dumps([{"type": "assign", "assignee_uid": DEV}]), rule_id),
    )
    world.conn.commit()
    _issue(world, title="second")
    _runner(world).run_once()
    assert int(
        world.conn.execute(
            "SELECT consecutive_failures FROM automation_rules WHERE id = ?", (rule_id,)
        ).fetchone()[0]
    ) == 0


# ── 8. 条件 / 投影 ───────────────────────────────────────────────────────────


def test_condition_false_means_no_run(world: World) -> None:
    _runner(world).run_once()
    issue_id = _issue(world)
    _rule(
        world,
        actions=[{"type": "assign", "assignee_uid": DEV}],
        condition={"path": "issue.status", "op": "eq", "value": "resolved"},
    )
    stats = _runner(world).run_once()
    assert stats["runs_succeeded"] == 0
    assert _runs(world) == []
    assert _assignee(world, issue_id) == ""


def test_condition_true_on_real_projection(world: World) -> None:
    _runner(world).run_once()
    issue_id = _issue(world)
    _rule(
        world,
        actions=[{"type": "assign", "assignee_uid": DEV}],
        condition={"path": "issue.status", "op": "eq", "value": "open"},
    )
    stats = _runner(world).run_once()
    assert stats["runs_succeeded"] == 1
    assert _assignee(world, issue_id) == DEV


# ── 9. dry-run 只读 ──────────────────────────────────────────────────────────


def test_dry_run_is_read_only(world: World) -> None:
    _runner(world).run_once()
    issue_id = _issue(world)
    rule_id = _rule(world, actions=[{"type": "assign", "assignee_uid": DEV}])
    cursor_before = runner_mod.read_cursor(world.conn)
    result = runner_mod.dry_run_rule(world.conn, project_id=PRJ, rule_id=rule_id)
    assert result["dry_run"] is True
    hit = [m for m in result["matched"] if m["would_run"]]
    assert len(hit) == 1
    assert hit[0]["actions"][0]["executable"] is True
    assert hit[0]["actions"][0]["type"] == "assign"
    # 无副作用
    assert _runs(world) == []
    assert _assignee(world, issue_id) == ""
    assert runner_mod.read_cursor(world.conn) == cursor_before


def test_dry_run_reports_forbidden_effect(world: World) -> None:
    _runner(world).run_once()
    issue_id = _issue(world)
    # 把 Issue 推到 resolved（resolved→reviewed 的 effect 是 review_pass，门禁类）
    res = commands.transition_issue(
        _owner(), action="resolve", issue_id=issue_id, reason="t", idempotency_key="t1"
    )
    assert res.ok, res.data
    rule_id = _rule(
        world,
        actions=[{"type": "transition", "to_status": "reviewed", "reason": "auto"}],
        trigger=["issue.resolved"],
    )
    result = runner_mod.dry_run_rule(world.conn, project_id=PRJ, rule_id=rule_id)
    plans = [p for m in result["matched"] for p in m["actions"]]
    assert plans and plans[0]["executable"] is False
    assert plans[0]["reason"] == "automation_effect_forbidden"


# ── 10. transition / set_target_version 动作 ─────────────────────────────────


def test_transition_action_runs_through_command_layer(world: World) -> None:
    _runner(world).run_once()
    issue_id = _issue(world)
    _rule(world, actions=[{"type": "transition", "to_status": "in_progress", "reason": "auto"}])
    stats = _runner(world).run_once()
    assert stats["runs_succeeded"] == 1, _runs(world)
    row = world.conn.execute(
        "SELECT status FROM issues WHERE id = ?", (issue_id,)
    ).fetchone()
    assert row["status"] == "in_progress"


def test_transition_forbidden_effect_rolls_back(world: World) -> None:
    _runner(world).run_once()
    issue_id = _issue(world)
    assert commands.transition_issue(
        _owner(), action="resolve", issue_id=issue_id, reason="t", idempotency_key="r1"
    ).ok
    _rule(
        world,
        actions=[{"type": "transition", "to_status": "reviewed", "reason": "auto"}],
        trigger=["issue.resolved"],
    )
    stats = _runner(world).run_once()
    assert stats["runs_failed"] == 1
    row = world.conn.execute(
        "SELECT status FROM issues WHERE id = ?", (issue_id,)
    ).fetchone()
    assert row["status"] == "resolved"
    failed = [r for r in _runs(world) if r["status"] == "failed"]
    assert failed and failed[-1]["error_code"] == "automation_effect_forbidden"


def test_set_target_version_action(world: World) -> None:
    _runner(world).run_once()
    res = commands.create_version(_owner(), project_id=PRJ, name="v1")
    assert res.ok, res.data
    version_id = res.data["version"]["version_id"]
    issue_id = _issue(world)
    _rule(world, actions=[{"type": "set_target_version", "version_id": version_id}])
    stats = _runner(world).run_once()
    assert stats["runs_succeeded"] == 1, _runs(world)
    row = world.conn.execute(
        "SELECT version_id FROM issue_versions WHERE issue_id = ?"
        " AND relation = 'target' AND removed_at_ms IS NULL",
        (issue_id,),
    ).fetchone()
    assert row is not None
    assert row["version_id"] == version_id


# ── 11. embedded / standalone 配置解析 ────────────────────────────────────────


def test_runner_settings_from_config() -> None:
    assert runner_mod.runner_settings_from_config(None) is None
    assert runner_mod.runner_settings_from_config({}) is None
    disabled = {"deployment": {"automation": {"enabled": False}}}
    assert runner_mod.runner_settings_from_config(disabled) is None
    standalone = {"deployment": {"automation": {"enabled": True, "mode": "standalone"}}}
    assert runner_mod.runner_settings_from_config(standalone) is None
    embedded = {
        "deployment": {
            "automation": {"enabled": True, "mode": "embedded", "poll_interval": 0.5,
                           "batch_size": 7}
        }
    }
    settings = runner_mod.runner_settings_from_config(embedded)
    assert settings is not None
    assert settings.poll_interval == 0.5
    assert settings.batch_size == 7
    bad = {"deployment": {"automation": {"enabled": True, "poll_interval": 0}}}
    assert runner_mod.runner_settings_from_config(bad) is None


# ── 12. 自动化主体 ``automation:<rule_id>`` 命令层授权 ───────────────────────


def test_forged_automation_principal_without_grant_is_denied(world: World) -> None:
    """没有 grant 的 ``automation:`` 凭据（例如有人把 uid 起成这个前缀）一律拒。"""
    issue_id = _issue(world)
    rule_id = _rule(world, actions=[{"type": "assign", "assignee_uid": DEV}])
    forged = subjects.Credential(
        uid=f"automation:{rule_id}", key_label="k", verified=True
    )
    res = commands.assign_issue(
        forged,
        issue_id=issue_id,
        assignee_uid=DEV,
        reason="forged",
        idempotency_key="forge-01",
    )
    assert not res.ok
    assert res.code == principal_mod.CODE_AUTOMATION_PRINCIPAL_DENIED
    assert res.data["reason"] == principal_mod.REASON_GRANT_MISSING
    assert _assignee(world, issue_id) == ""


def test_automation_principal_is_not_a_project_role(world: World) -> None:
    """通过校验的自动化主体：独立 principal（不是项目成员、不继承任何角色）。"""
    rule_id = _rule(world, actions=[{"type": "assign", "assignee_uid": DEV}])
    credential = principal_mod.credential_for(
        rule_id, rule_revision=1, action_type="assign"
    )
    subject = principal_mod.verify(
        credential,
        world.conn,
        now_ms=1_000,
        project_id=PRJ,
        action="issue:assign",
    )
    assert subject.verified, subject.checks
    assert subject.kind == "automation"
    assert subject.project_role == ""
    assert subject.owner_uid == ""
    assert subject.actor_uid == ""
    assert subject.acting_as == "self"
    # 不进项目成员表，也不写任何角色绑定
    assert (
        world.conn.execute(
            "SELECT COUNT(*) FROM project_members WHERE uid LIKE 'automation:%'"
        ).fetchone()[0]
        == 0
    )
    assert (
        world.conn.execute(
            "SELECT COUNT(*) FROM issue_roles WHERE assignee_uid LIKE 'automation:%'"
        ).fetchone()[0]
        == 0
    )


def test_automation_principal_revision_mismatch_is_denied(world: World) -> None:
    rule_id = _rule(world, actions=[{"type": "assign", "assignee_uid": DEV}])
    world.conn.execute(
        "UPDATE automation_rules SET rule_revision = 2 WHERE id = ?", (rule_id,)
    )
    world.conn.commit()
    credential = principal_mod.credential_for(
        rule_id, rule_revision=1, action_type="assign"
    )
    subject = principal_mod.verify(
        credential, world.conn, now_ms=1_000, project_id=PRJ, action="issue:assign"
    )
    assert not subject.verified
    assert subject.failed.details["reason"] == principal_mod.REASON_RULE_REVISION_MISMATCH


def test_automation_principal_undeclared_action_is_denied(world: World) -> None:
    rule_id = _rule(world, actions=[{"type": "assign", "assignee_uid": DEV}])
    credential = principal_mod.credential_for(
        rule_id, rule_revision=1, action_type="assign", action_index=3
    )
    subject = principal_mod.verify(
        credential, world.conn, now_ms=1_000, project_id=PRJ, action="issue:assign"
    )
    assert not subject.verified
    assert subject.failed.details["reason"] == principal_mod.REASON_ACTION_NOT_DECLARED


def test_automation_principal_project_mismatch_is_denied(world: World) -> None:
    rule_id = _rule(world, actions=[{"type": "assign", "assignee_uid": DEV}])
    credential = principal_mod.credential_for(
        rule_id, rule_revision=1, action_type="assign"
    )
    subject = principal_mod.verify(
        credential, world.conn, now_ms=1_000, project_id="prj-other", action="issue:assign"
    )
    assert not subject.verified
    assert subject.failed.details["reason"] == principal_mod.REASON_PROJECT_MISMATCH


def test_automation_principal_cannot_call_gate_command_action(world: World) -> None:
    """自动化主体拿不到门禁类命令动作（窄表）—— 第二道门。"""
    rule_id = _rule(
        world,
        actions=[{"type": "transition", "to_status": "reviewed", "reason": "auto"}],
        trigger=["issue.resolved"],
    )
    credential = principal_mod.credential_for(
        rule_id, rule_revision=1, action_type="transition"
    )
    subject = principal_mod.verify(
        credential,
        world.conn,
        now_ms=1_000,
        project_id=PRJ,
        action="issue:gate_decide",
    )
    assert not subject.verified
    assert subject.failed.details["reason"] == principal_mod.REASON_ACTION_NOT_ALLOWED
    # 命令层入口同样拒绝：review（effect=review_pass ⇒ issue:gate_decide）
    issue_id = _issue(world)
    commands.transition_issue(
        _owner(), action="resolve", issue_id=issue_id, reason="t", idempotency_key="res-1"
    )
    denied = commands.transition_issue(
        credential,
        action="review",
        issue_id=issue_id,
        reason="auto",
        idempotency_key="auto-review-1",
    )
    assert not denied.ok
    assert denied.code == principal_mod.CODE_AUTOMATION_PRINCIPAL_DENIED
    row = world.conn.execute(
        "SELECT status FROM issues WHERE id = ?", (issue_id,)
    ).fetchone()
    assert row["status"] == "resolved"


def test_automation_principal_rule_disabled_is_denied(world: World) -> None:
    rule_id = _rule(world, actions=[{"type": "assign", "assignee_uid": DEV}])
    world.conn.execute("UPDATE automation_rules SET enabled = 0 WHERE id = ?", (rule_id,))
    world.conn.commit()
    credential = principal_mod.credential_for(
        rule_id, rule_revision=1, action_type="assign"
    )
    subject = principal_mod.verify(
        credential, world.conn, now_ms=1_000, project_id=PRJ, action="issue:assign"
    )
    assert not subject.verified
    assert subject.failed.details["reason"] == principal_mod.REASON_RULE_DISABLED


# ── 13. 策略快照解析（目标 Issue 的 workflow_policy_key 说了算）─────────────


def _install_alt_policy(
    world: World, *, policy_key: str = "policy_alt", drop: tuple[str, ...] = ("start_open",)
) -> None:
    """装一条自定义策略（复制 default 的边，去掉 ``drop`` 里的 transition_key），并把
    项目**当前 binding** 指向它。"""
    conn = world.conn
    conn.execute(
        "INSERT INTO workflow_policies (policy_key, name, initial_status, builtin, revision)"
        " VALUES (?, ?, 'open', 0, 1)",
        (policy_key, "Alt policy"),
    )
    rows = conn.execute(
        "SELECT transition_key, from_status, to_status, effect, allow_any_developer,"
        " require_reason FROM workflow_transitions WHERE policy_key = 'default'"
    ).fetchall()
    for row in rows:
        if row["transition_key"] in drop:
            continue
        conn.execute(
            "INSERT INTO workflow_transitions (policy_key, transition_key, from_status,"
            " to_status, effect, allow_any_developer, require_reason)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                policy_key,
                row["transition_key"],
                row["from_status"],
                row["to_status"],
                row["effect"],
                row["allow_any_developer"],
                row["require_reason"],
            ),
        )
        roles = conn.execute(
            "SELECT role_key FROM workflow_transition_roles"
            " WHERE policy_key = 'default' AND transition_key = ?",
            (row["transition_key"],),
        ).fetchall()
        for role_row in roles:
            conn.execute(
                "INSERT INTO workflow_transition_roles (policy_key, transition_key, role_key)"
                " VALUES (?, ?, ?)",
                (policy_key, row["transition_key"], role_row["role_key"]),
            )
    conn.execute(
        "INSERT INTO project_workflow_bindings (project_id, issue_type, business_line_key,"
        " policy_key, bound_by, bound_at_ms, revision) VALUES (?, '*', '*', ?, 'tester', 1, 1)",
        (PRJ, policy_key),
    )
    conn.commit()


def test_old_issue_policy_snapshot_ignores_project_rebinding(world: World) -> None:
    """项目当前 binding 改成 policy_alt（没有 open→in_progress）后，老 Issue 的快照
    仍是 default（创建时解析）⇒ 仍按 default 解析到 start_open。"""
    issue_id = _issue(world)
    _install_alt_policy(world)
    edge = exec_mod.resolve_transition_edge(world.conn, issue_id, "in_progress")
    assert edge.policy_key == "default"
    assert edge.transition_key == "start_open"
    assert edge.effect == "start"


def test_issue_policy_snapshot_key_is_authoritative(world: World) -> None:
    """Issue 快照是 policy_alt（缺 open→in_progress）⇒ 边不存在，不回落项目 binding。"""
    _install_alt_policy(world)
    issue_id = _issue(world)
    world.conn.execute(
        "UPDATE issues SET workflow_policy_key = 'policy_alt' WHERE id = ?", (issue_id,)
    )
    world.conn.commit()
    with pytest.raises(exec_mod.ActionError) as caught:
        exec_mod.resolve_transition_edge(world.conn, issue_id, "in_progress")
    assert caught.value.code == exec_mod.CODE_AUTOMATION_TRANSITION_UNAVAILABLE
    assert caught.value.details["policy_key"] == "policy_alt"


def test_unknown_policy_snapshot_fails_closed(world: World) -> None:
    issue_id = _issue(world)
    world.conn.execute(
        "UPDATE issues SET workflow_policy_key = 'policy_ghost' WHERE id = ?", (issue_id,)
    )
    world.conn.commit()
    with pytest.raises(exec_mod.ActionError) as caught:
        exec_mod.resolve_transition_edge(world.conn, issue_id, "in_progress")
    assert caught.value.code == status_policy.CODE_WORKFLOW_CONFIG_INVALID


# ── 14. run_id ↔ automation_runs.id ↔ 动作幂等键前缀（同一把 run_id）──────────


def _idem_keys(world: World) -> list[str]:
    """命令层幂等记录里的**动作键**（``automation:<run_id>:<index>``；排除规则配置自身的键）。"""
    return [
        str(r["key"])
        for r in world.conn.execute(
            "SELECT key FROM idempotency_keys WHERE key LIKE 'automation:%' ORDER BY key ASC"
        ).fetchall()
    ]


def test_succeeded_run_id_matches_db_row_and_action_idempotency_prefix(world: World) -> None:
    """成功 run：返回 run_id == automation_runs.id == 每个动作幂等键的 run_id 前缀。"""
    _runner(world).run_once()  # 落游标基线
    issue_id = _issue(world)
    res = commands.create_version(_owner(), project_id=PRJ, name="v1")
    assert res.ok, res.data
    version_id = res.data["version"]["version_id"]
    rule_id = _rule(
        world,
        actions=[
            {"type": "assign", "assignee_uid": DEV},
            {"type": "set_target_version", "version_id": version_id},
        ],
    )
    stats = _runner(world).run_once()
    assert stats["runs_succeeded"] == 1, stats
    returned = stats["runs"][0]["run_id"]
    rows = _runs(world)
    assert len(rows) == 1
    assert rows[0]["id"] == returned
    assert rows[0]["rule_id"] == rule_id
    keys = _idem_keys(world)
    assert keys, "动作应留下命令层幂等记录"
    expected = [f"automation:{returned}:0", f"automation:{returned}:1"]
    assert sorted(keys) == sorted(expected)
    assert all(k.split(":")[1] == returned for k in keys)
    assert _assignee(world, issue_id) == DEV


def test_failed_run_id_matches_db_row_and_attempted_action_prefix(
    world: World, monkeypatch
) -> None:
    """失败 run：返回 run_id == automation_runs.id == 已尝试动作的幂等键前缀（动作已回滚）。"""
    from shepherd.flow import idempotency as idem_mod

    _runner(world).run_once()
    issue_id = _issue(world)
    _rule(
        world,
        actions=[
            {"type": "assign", "assignee_uid": DEV},
            {"type": "assign", "assignee_uid": DEV2},
        ],
    )
    _revoke_member(world, DEV2)  # 第二个动作在运行期失败

    attempted: list[str] = []
    original_begin = idem_mod.begin

    def _spy(key, *args, **kwargs):
        attempted.append(str(key))
        return original_begin(key, *args, **kwargs)

    monkeypatch.setattr(idem_mod, "begin", _spy)
    stats = _runner(world).run_once()
    assert stats["runs_failed"] == 1
    returned = stats["runs"][0]["run_id"]
    rows = _runs(world)
    assert len(rows) == 1
    assert rows[0]["id"] == returned
    assert rows[0]["status"] == "failed"
    assert attempted == [f"automation:{returned}:0"]
    # 整笔回滚：第一动作的赋值与幂等记录都不留
    assert _assignee(world, issue_id) == ""
    assert _idem_keys(world) == []


# ── 15. 异常隔离（坏规则不阻塞其他规则 / 游标 / 线程）────────────────────────


def test_unexpected_rule_exception_is_isolated_and_cursor_advances(
    world: World, monkeypatch
) -> None:
    """一条规则抛 RuntimeError：同事件的另一条规则照跑、游标前进、下一轮继续消费。"""
    _runner(world).run_once()
    issue_id = _issue(world)
    bad_rule = _rule(world, name="坏规则", actions=[{"type": "assign", "assignee_uid": DEV}])
    good_rule = _rule(world, name="好规则", actions=[{"type": "assign", "assignee_uid": DEV2}])
    world.conn.execute(
        "UPDATE automation_rules SET created_at_ms = 1 WHERE id = ?", (bad_rule,)
    )
    world.conn.execute(
        "UPDATE automation_rules SET created_at_ms = 2 WHERE id = ?", (good_rule,)
    )
    world.conn.commit()

    original = exec_mod.ACTION_HANDLERS["assign"]

    def _exploding_handler(ctx, action):
        if ctx.rule_id == bad_rule:
            raise RuntimeError("boom")
        return original(ctx, action)

    monkeypatch.setitem(exec_mod.ACTION_HANDLERS, "assign", _exploding_handler)

    stats = _runner(world).run_once()
    assert stats["runs_succeeded"] == 1
    assert stats["runs_failed"] == 0
    assert any("boom" in err for err in stats["errors"]), stats["errors"]
    # 好规则照常生效，游标推到被处理的那个事件（动作自身写的事件排在它后面）
    assert _assignee(world, issue_id) == DEV2
    processed_event = int(stats["runs"][0]["event_id"])
    assert stats["cursor_after"] >= processed_event
    assert runner_mod.read_cursor(world.conn) == stats["cursor_after"]

    # 下一轮能继续处理新事件（游标没卡住）
    next_issue = _issue(world, title="next")
    stats2 = _runner(world).run_once()
    assert stats2["processed_events"] >= 1
    assert stats2["runs_succeeded"] == 1
    assert _assignee(world, next_issue) == DEV2
    cursor_after_next = runner_mod.read_cursor(world.conn)
    assert cursor_after_next is not None and cursor_after_next > processed_event


def test_run_forever_survives_tick_exception(world: World, monkeypatch) -> None:
    """run_forever 单轮抛非 SQL 异常：记日志后继续下一轮，不退出循环。"""
    _runner(world).run_once()
    runner = _runner(
        world,
        owner="loop-owner",
        settings=runner_mod.RunnerSettings(poll_interval=0.01),
    )
    calls: list[int] = []
    real_tick = runner._run_once_on

    def _flaky_tick(conn, *, max_events, acquire=True):
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("tick boom")
        return real_tick(conn, max_events=max_events, acquire=acquire)

    monkeypatch.setattr(runner, "_run_once_on", _flaky_tick)

    class _Stop:
        def __init__(self, after: int) -> None:
            self.after = after
            self.waits = 0
            self.done = False

        def is_set(self) -> bool:
            return self.done

        def wait(self, timeout: float) -> bool:
            self.waits += 1
            if self.waits >= self.after:
                self.done = True
            return self.done

    stop = _Stop(after=2)
    runner.run_forever(stop_event=stop)
    assert len(calls) >= 2
    assert stop.done


# ── 16. transition 覆盖：normal / resolve + 审计主体 ─────────────────────────


def _install_triage_policy(world: World, key: str = "policy_triage") -> str:
    """自定义策略 = default 全部边 + 自定义 ``normal`` 边 open→triaged（只给 reviewer 角色）。"""
    conn = world.conn
    conn.execute(
        "INSERT INTO workflow_policies (policy_key, name, initial_status, builtin, revision)"
        " VALUES (?, 'Triage policy', 'open', 0, 1)",
        (key,),
    )
    conn.execute(
        "INSERT INTO workflow_statuses (key, label, category, semantic, builtin, revision)"
        " VALUES ('triaged', 'Triaged', 'todo', '', 0, 1)"
    )
    rows = conn.execute(
        "SELECT transition_key, from_status, to_status, effect, allow_any_developer,"
        " require_reason FROM workflow_transitions WHERE policy_key = 'default'"
    ).fetchall()
    for row in rows:
        conn.execute(
            "INSERT INTO workflow_transitions (policy_key, transition_key, from_status,"
            " to_status, effect, allow_any_developer, require_reason)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                key,
                row["transition_key"],
                row["from_status"],
                row["to_status"],
                row["effect"],
                row["allow_any_developer"],
                row["require_reason"],
            ),
        )
        for role_row in conn.execute(
            "SELECT role_key FROM workflow_transition_roles"
            " WHERE policy_key = 'default' AND transition_key = ?",
            (row["transition_key"],),
        ).fetchall():
            conn.execute(
                "INSERT INTO workflow_transition_roles (policy_key, transition_key, role_key)"
                " VALUES (?, ?, ?)",
                (key, row["transition_key"], role_row["role_key"]),
            )
    # 自定义 normal 边（open → triaged），allowed_roles 只给 reviewer（Issue 上没有 reviewer）
    conn.execute(
        "INSERT INTO workflow_transitions (policy_key, transition_key, from_status,"
        " to_status, effect, allow_any_developer, require_reason)"
        " VALUES (?, 'triage_normal', 'open', 'triaged', 'normal', 0, 0)",
        (key,),
    )
    conn.execute(
        "INSERT INTO workflow_transition_roles (policy_key, transition_key, role_key)"
        " VALUES (?, 'triage_normal', 'reviewer')",
        (key,),
    )
    conn.commit()
    return key


def test_transition_normal_effect_runs_through_normal_transition(world: World) -> None:
    """自定义 ``normal`` 边：规则启用即授权（不查 allowed_roles），走 normal_transition。"""
    _runner(world).run_once()
    issue_id = _issue(world)
    policy_key = _install_triage_policy(world)
    world.conn.execute(
        "UPDATE issues SET workflow_policy_key = ? WHERE id = ?", (policy_key, issue_id)
    )
    world.conn.commit()
    # 先证明确实「不靠角色」：developer 走同一条 normal 边被角色矩阵拒
    dev_denied = commands.normal_transition(
        _dev(),
        issue_id=issue_id,
        transition_key="triage_normal",
        reason="dev try",
        idempotency_key="dev-triage-1",
    )
    assert not dev_denied.ok
    assert _status(world, issue_id) == "open"

    rule_id = _rule(
        world,
        actions=[{"type": "transition", "to_status": "triaged", "reason": "auto triage"}],
    )
    stats = _runner(world).run_once()
    assert stats["runs_succeeded"] == 1, (stats, [dict(r) for r in _runs(world)])
    assert _status(world, issue_id) == "triaged"
    events = world.conn.execute(
        "SELECT actor_uid, actor_agent, payload_json FROM domain_events"
        " WHERE action = 'issue.transitioned' AND resource_id = ?",
        (issue_id,),
    ).fetchall()
    assert len(events) == 1
    assert events[0]["actor_uid"] == f"automation:{rule_id}"
    assert events[0]["actor_agent"] == "automation"
    payload = json.loads(events[0]["payload_json"])
    assert payload["effect"] == "normal"
    assert payload["transition_key"] == "triage_normal"


def test_transition_resolve_effect_audits_automation_principal_and_gate_still_refused(
    world: World,
) -> None:
    """``resolve`` 边走命令层（complete）并以 automation:<rule_id> 记审计；门禁 effect 仍被拒。"""
    _runner(world).run_once()
    issue_id = _issue(world)
    resolve_rule = _rule(
        world,
        name="自动 resolve",
        actions=[{"type": "transition", "to_status": "resolved", "reason": "auto resolve"}],
    )
    gated_rule = _rule(
        world,
        name="门禁尝试",
        actions=[{"type": "transition", "to_status": "reviewed", "reason": "auto review"}],
    )
    world.conn.execute(
        "UPDATE automation_rules SET created_at_ms = 1 WHERE id = ?", (resolve_rule,)
    )
    world.conn.execute(
        "UPDATE automation_rules SET created_at_ms = 2 WHERE id = ?", (gated_rule,)
    )
    world.conn.commit()

    stats = _runner(world).run_once()
    assert stats["runs_succeeded"] == 1
    assert stats["runs_failed"] == 1
    assert _status(world, issue_id) == "resolved"
    rows = {str(r["rule_id"]): r for r in _runs(world)}
    assert rows[resolve_rule]["status"] == "succeeded"
    assert rows[gated_rule]["status"] == "failed"
    assert rows[gated_rule]["error_code"] == "automation_effect_forbidden"

    event = world.conn.execute(
        "SELECT actor_uid, actor_agent FROM domain_events"
        " WHERE action = 'issue.resolved' AND resource_id = ?",
        (issue_id,),
    ).fetchone()
    assert event is not None
    assert event["actor_uid"] == f"automation:{resolve_rule}"
    assert event["actor_agent"] == "automation"
