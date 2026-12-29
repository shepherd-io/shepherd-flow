"""0.7.0 · #432 M4 · 事件自动化集成验收测试（设计 §14 十项 + 三条试点规则端到端）。

真源：`docs/design/event-automation.md` §14（验收标准）/ §6.3（试点场景）。

本文件是**收尾验收**：把设计 §14 的十项逐条在真实命令层 / 真实 flow.db 上跑通，
再加三条试点规则端到端（新 Issue 自动 target version；Task claimed 后 Issue start；
Issue resolved 后 notify + append_task）。更细的单点（条件 DSL 边界、校验 reason、
API 契约）仍由 M0–M3 的 test_automation_*.py 钉住。

对应关系：
  §14.1 触发      test_acceptance_01_trigger_and_config_rejections
  §14.2 条件      test_acceptance_02_condition_semantics_and_fail_closed
  §14.3 动作      test_acceptance_03_actions_and_guard_refusals
  §14.4 幂等      test_acceptance_04_idempotency_and_transaction
  §14.5 恢复      test_acceptance_04_idempotency_and_transaction
  §14.6 防循环    test_acceptance_06_loop_prevention
  §14.7 审计      test_acceptance_07_audit_and_runlog
  §14.8 权限      test_acceptance_08_permissions_and_principal
  §14.9 0.6 兼容  test_acceptance_09_workflow_config_unchanged_and_conflict
  §14.10 dry-run  test_acceptance_10_dry_run_read_only
  试点            test_pilot_*
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from dataclasses import dataclass

import pytest
import _flow_foundation_db as fx

from shepherd.flow import automation_principal as principal_mod
from shepherd.flow import automation_runner as runner_mod
from shepherd.flow import commands, subjects

PRJ = "prj-accept"
OWNER = "human-owner"
DEV = "dev-1"
DEV2 = "dev-2"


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


def _runner(world: World, **kwargs) -> runner_mod.AutomationRunner:
    return runner_mod.AutomationRunner(db_path=world.path, **kwargs)


def _create_issue(world: World, title: str = "需求") -> str:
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
    enabled: bool = True,
    start_after: int = 0,
):
    res = commands.create_automation_rule(
        _owner(),
        project_id=PRJ,
        payload={
            "name": name,
            "description": "",
            "enabled": enabled,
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


def _update_rule(world: World, rule_id: str, **fields) -> dict:
    res = commands.update_automation_rule(
        _owner(),
        project_id=PRJ,
        rule_id=rule_id,
        payload=fields,
        expected_revision=1,
        idempotency_key=f"u-{uuid.uuid4().hex}",
    )
    assert res.ok, res.data
    return res.data


def _runs(world: World) -> list[sqlite3.Row]:
    return world.conn.execute(
        "SELECT * FROM automation_runs ORDER BY started_at_ms ASC, id ASC"
    ).fetchall()


def _status(world: World, issue_id: str) -> str:
    row = world.conn.execute("SELECT status FROM issues WHERE id = ?", (issue_id,)).fetchone()
    return str(row["status"] or "")


def _assignee(world: World, issue_id: str) -> str:
    row = world.conn.execute("SELECT assignee FROM issues WHERE id = ?", (issue_id,)).fetchone()
    return str(row["assignee"] or "")


def _cursor(world: World) -> int:
    row = world.conn.execute(
        "SELECT last_event_id FROM automation_runner_state WHERE runner_name = 'automation'"
    ).fetchone()
    return int(row["last_event_id"] or 0) if row is not None else -1


def _events(world: World, action: str) -> list[sqlite3.Row]:
    return world.conn.execute(
        "SELECT * FROM domain_events WHERE action = ? ORDER BY id ASC", (action,)
    ).fetchall()


def _workflow_counts(world: World) -> dict[str, int]:
    out: dict[str, int] = {}
    for table in (
        "workflow_statuses",
        "workflow_roles",
        "workflow_role_presets",
        "workflow_policies",
        "workflow_transitions",
        "workflow_transition_roles",
        "project_workflow_bindings",
    ):
        out[table] = int(world.conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
    return out


# ══════════════════════════════════════════════════════════════════════════
# §14.1 触发 + §14.2 条件
# ══════════════════════════════════════════════════════════════════════════


def test_acceptance_01_trigger_and_config_rejections(world: World) -> None:
    """登记事件可触发；未登记事件 / 错配 glob / 表达式类操作符在配置时被拒。"""
    _runner(world).run_once()  # 游标基线
    # 未登记事件 ⇒ 400 automation_rule_invalid (trigger_event_unknown)
    bad_event = commands.create_automation_rule(
        _owner(),
        project_id=PRJ,
        payload={
            "name": "未知事件",
            "trigger": {"events": ["no.such.event"]},
            "actions": [{"type": "assign", "assignee_uid": DEV}],
        },
        expected_revision=0,
        idempotency_key="bad-1",
    )
    assert not bad_event.ok and bad_event.code == "automation_rule_invalid"
    assert bad_event.data["reason"] == "trigger_event_unknown"

    # glob 不命中任何目录事件 ⇒ 拒
    bad_glob = commands.create_automation_rule(
        _owner(),
        project_id=PRJ,
        payload={
            "name": "错配 glob",
            "trigger": {"events": ["issu.*"]},
            "actions": [{"type": "assign", "assignee_uid": DEV}],
        },
        expected_revision=0,
        idempotency_key="bad-2",
    )
    assert not bad_glob.ok and bad_glob.data["reason"] == "trigger_pattern_no_match"

    # 正则 / 脚本类操作符 ⇒ 拒
    bad_op = commands.create_automation_rule(
        _owner(),
        project_id=PRJ,
        payload={
            "name": "正则",
            "trigger": {"events": ["story.created"]},
            "condition": {"path": "issue.status", "op": "regex", "value": ".*"},
            "actions": [{"type": "assign", "assignee_uid": DEV}],
        },
        expected_revision=0,
        idempotency_key="bad-3",
    )
    assert not bad_op.ok and bad_op.code == "automation_rule_invalid"

    # 三条坏规则一条都没落库
    assert world.conn.execute("SELECT COUNT(*) FROM automation_rules").fetchone()[0] == 0

    # 登记事件 glob 可触发
    _rule(
        world,
        trigger=["story.*"],
        actions=[{"type": "assign", "assignee_uid": DEV}],
    )
    issue_id = _create_issue(world)
    stats = _runner(world).run_once()
    assert stats["runs_succeeded"] == 1, _runs(world)
    assert _assignee(world, issue_id) == DEV


def test_acceptance_02_condition_semantics_and_fail_closed(world: World) -> None:
    """all / any / not、eq / in / contains / exists 在真实投影上生效；缺失路径 fail-closed。"""
    _runner(world).run_once()
    condition = {
        "all": [
            {"path": "event.event_type", "op": "eq", "value": "story.created"},
            {"path": "issue.issue_type", "op": "eq", "value": "story"},
            {
                "any": [
                    {"path": "issue.status", "op": "eq", "value": "bogus"},
                    {"path": "issue.status", "op": "in", "value": ["open", "resolved"]},
                ]
            },
            {"path": "issue.issue_type", "op": "contains", "value": "stor"},
            {"path": "issue.roles.handler", "op": "exists", "value": False},
            {"not": {"path": "issue.assignee", "op": "eq", "value": DEV}},
        ]
    }
    _rule(world, condition=condition, actions=[{"type": "assign", "assignee_uid": DEV}])
    issue_id = _create_issue(world)
    stats = _runner(world).run_once()
    assert stats["runs_succeeded"] == 1, _runs(world)
    assert _assignee(world, issue_id) == DEV

    # 条件为 false ⇒ 不写 run（先把第一条规则停用，只观察新规则的行为）
    world.conn.execute("UPDATE automation_rules SET enabled = 0")
    world.conn.commit()
    _rule(
        world,
        name="缺路径恒假",
        condition={"path": "issue.target_version", "op": "eq", "value": "v-none"},
        actions=[{"type": "assign", "assignee_uid": DEV2}],
    )
    issue2 = _create_issue(world)
    before_runs = len(_runs(world))
    stats = _runner(world).run_once()
    assert stats["runs_succeeded"] == 0 and stats["runs_failed"] == 0
    assert len(_runs(world)) == before_runs  # 未匹配不写 run
    assert _assignee(world, issue2) == ""

    # 超过深度 / 长度上限的条件在配置时被拒（不落库、不执行）
    deep: dict = {"path": "issue.status", "op": "eq", "value": "open"}
    for _ in range(6):
        deep = {"all": [deep]}
    too_deep = commands.create_automation_rule(
        _owner(),
        project_id=PRJ,
        payload={
            "name": "过深",
            "trigger": {"events": ["story.created"]},
            "condition": deep,
            "actions": [{"type": "assign", "assignee_uid": DEV}],
        },
        expected_revision=0,
        idempotency_key="deep-1",
    )
    assert not too_deep.ok and too_deep.code == "automation_rule_invalid"


# ══════════════════════════════════════════════════════════════════════════
# §14.3 动作 + 门禁 effect / 缺边拒绝
# ══════════════════════════════════════════════════════════════════════════


def test_acceptance_03_actions_and_guard_refusals(world: World) -> None:
    """三核心动作走命令层；策略无对应迁移边 ⇒ 失败且不写状态；门禁 effect 被拒；done 禁配。"""
    _runner(world).run_once()

    # transition 到 done 配置期直接拒
    to_done = commands.create_automation_rule(
        _owner(),
        project_id=PRJ,
        payload={
            "name": "到 done",
            "trigger": {"events": ["story.created"]},
            "actions": [{"type": "transition", "to_status": "done", "reason": "x"}],
        },
        expected_revision=0,
        idempotency_key="done-1",
    )
    assert not to_done.ok and to_done.code == "automation_rule_invalid"

    # 策略里没有 open → accepted 这条边 ⇒ automation_transition_unavailable，状态不变
    issue_id = _create_issue(world)
    _rule(
        world,
        name="无迁移边",
        trigger=["story.created"],
        actions=[{"type": "transition", "to_status": "accepted", "reason": "auto"}],
    )
    stats = _runner(world).run_once()
    assert stats["runs_failed"] == 1, _runs(world)
    failed = [r for r in _runs(world) if r["status"] == "failed"]
    assert failed[-1]["error_code"] == "automation_transition_unavailable"
    assert _status(world, issue_id) == "open"

    # 门禁类 effect（resolved → reviewed 是 review_pass）⇒ automation_effect_forbidden
    world.conn.execute("DELETE FROM automation_rules")
    world.conn.commit()
    resolved = _create_issue(world, "待复核")
    res = commands.transition_issue(
        _owner(), action="resolve", issue_id=resolved, reason="done-work",
        idempotency_key="res-1",
    )
    assert res.ok, res.data
    assert _status(world, resolved) == "resolved"
    _rule(
        world,
        name="门禁 effect",
        trigger=["issue.resolved"],
        actions=[{"type": "transition", "to_status": "reviewed", "reason": "auto"}],
    )
    stats = _runner(world).run_once()
    assert stats["runs_failed"] == 1, _runs(world)
    failed = [r for r in _runs(world) if r["status"] == "failed"]
    assert failed[-1]["error_code"] == "automation_effect_forbidden"
    assert _status(world, resolved) == "resolved"


# ══════════════════════════════════════════════════════════════════════════
# §14.4 幂等 / 事务 / §14.5 恢复
# ══════════════════════════════════════════════════════════════════════════


def test_acceptance_04_idempotency_and_transaction(world: World) -> None:
    """同一 (rule,event) 重放不重复执行；动作失败整笔回滚；恢复续跑不漏不重。"""
    _runner(world).run_once()
    rule_id = _rule(world, actions=[{"type": "assign", "assignee_uid": DEV}])
    issue_id = _create_issue(world, "幂等")
    stats = _runner(world).run_once()
    assert stats["runs_succeeded"] == 1, _runs(world)
    assert _assignee(world, issue_id) == DEV
    event_id = stats["cursor_after"]
    assert len(_runs(world)) == 1

    def _max_event_id() -> int:
        return int(
            world.conn.execute(
                "SELECT COALESCE(MAX(id), 0) FROM domain_events"
            ).fetchone()[0]
        )

    # 模拟崩溃：游标回退到事件之前 + 新 runner 实例重跑 ⇒ 已成功的 (rule,event) 跳过
    world.conn.execute(
        "UPDATE automation_runner_state SET last_event_id = ? WHERE runner_name = 'automation'",
        (event_id - 1,),
    )
    world.conn.commit()
    second = _runner(world)
    stats2 = second.run_once()
    assert stats2["runs_succeeded"] == 0 and stats2["runs_failed"] == 0, stats2
    assert len(_runs(world)) == 1  # 不重复执行
    assert _cursor(world) == _max_event_id()  # 游标追平（含自动化自己产生的 issue.assigned），不漏

    # 恢复续跑：回退游标后新事件照常被消费
    world.conn.execute(
        "UPDATE automation_runner_state SET last_event_id = ? WHERE runner_name = 'automation'",
        (event_id - 1,),
    )
    world.conn.commit()
    issue2 = _create_issue(world, "恢复后续跑")
    stats3 = _runner(world).run_once()
    assert stats3["runs_succeeded"] == 1, _runs(world)
    assert _assignee(world, issue2) == DEV
    assert len(_runs(world)) == 2

    # 事务回滚：先 assign 后 transition（无迁移边）⇒ 整笔回滚，assign 不落，只有 failed run
    world.conn.execute("DELETE FROM automation_rules")
    world.conn.commit()
    _runner(world).run_once()  # 推游标到当前，避免重放
    issue3 = _create_issue(world, "回滚")
    _rule(
        world,
        name="回滚",
        trigger=["story.created"],
        condition={"path": "issue.status", "op": "eq", "value": "open"},
        actions=[
            {"type": "assign", "assignee_uid": DEV2},
            {"type": "transition", "to_status": "accepted", "reason": "auto"},
        ],
    )
    stats4 = _runner(world).run_once()
    assert stats4["runs_failed"] == 1, stats4
    assert _assignee(world, issue3) == ""  # 第一个动作的效果也回滚
    assert _status(world, issue3) == "open"
    last = _runs(world)[-1]
    assert last["status"] == "failed"
    assert json.loads(last["actions_json"])[0]["status"] == "succeeded"
    assert json.loads(last["actions_json"])[1]["status"] == "failed"


# ══════════════════════════════════════════════════════════════════════════
# §14.6 防循环
# ══════════════════════════════════════════════════════════════════════════


def test_acceptance_06_loop_prevention(world: World) -> None:
    """自动化动作产生的事件（actor=automation:…）不触发任何规则；同规则不自触发。"""
    _runner(world).run_once()
    assign_rule = _rule(
        world,
        name="指派",
        trigger=["story.created"],
        actions=[{"type": "assign", "assignee_uid": DEV}],
    )
    chained_rule = _rule(
        world,
        name="链式",
        trigger=["issue.assigned"],
        actions=[{"type": "assign", "assignee_uid": DEV2}],
    )
    issue_id = _create_issue(world, "防循环")
    stats = _runner(world).run_once()
    assert stats["runs_succeeded"] == 1, _runs(world)
    assert _assignee(world, issue_id) == DEV

    # 下轮：issue.assigned 事件来自 automation:assign_rule ⇒ chained_rule 不得触发
    stats2 = _runner(world).run_once()
    assert stats2["runs_succeeded"] == 0 and stats2["runs_failed"] == 0, stats2
    assert len(_runs(world)) == 1
    assert _assignee(world, issue_id) == DEV
    assigned = _events(world, "issue.assigned")
    assert any(ev["actor_uid"] == f"automation:{assign_rule}" for ev in assigned)
    assert not any(r["rule_id"] == chained_rule for r in _runs(world))


# ══════════════════════════════════════════════════════════════════════════
# §14.7 审计
# ══════════════════════════════════════════════════════════════════════════


def test_acceptance_07_audit_and_runlog(world: World) -> None:
    """规则变更写 automation.rule_*；run log 带原事件 actor / revision / 动作结果。"""
    _runner(world).run_once()
    rule_id = _rule(world, name="审计", actions=[{"type": "assign", "assignee_uid": DEV}])
    created = _events(world, "automation.rule_created")
    assert len(created) == 1
    assert created[0]["resource_type"] == "automation_rule"
    assert created[0]["resource_id"] == rule_id
    created_payload = json.loads(created[0]["payload_json"])
    assert created_payload["revision"] == 1
    assert created_payload["after"]["name"] == "审计"

    issue_id = _create_issue(world, "审计事件")
    stats = _runner(world).run_once()
    assert stats["runs_succeeded"] == 1
    run = _runs(world)[-1]
    assert run["rule_id"] == rule_id
    assert run["rule_revision"] == 1
    assert run["rule_name"] == "审计"
    assert run["trigger_actor_uid"] == DEV  # 原事件 actor（不是 automation）
    assert run["event_action"] == "story.created"
    assert run["resource_id"] == issue_id
    actions = json.loads(run["actions_json"])
    assert actions[0]["type"] == "assign" and actions[0]["status"] == "succeeded"
    assert actions[0]["result"]["assignee_uid"] == DEV
    # 业务事件主体是 automation:<rule_id>
    assigned = _events(world, "issue.assigned")
    assert assigned[-1]["actor_uid"] == f"automation:{rule_id}"
    assert assigned[-1]["actor_agent"] == "automation"

    updated = _update_rule(
        world, rule_id, actions=[{"type": "assign", "assignee_uid": DEV2}]
    )
    assert updated["revision"] == 2
    assert len(_events(world, "automation.rule_updated")) == 1
    disabled = commands.update_automation_rule(
        _owner(),
        project_id=PRJ,
        rule_id=rule_id,
        payload={"enabled": False},
        expected_revision=2,
        idempotency_key="dis-1",
    )
    assert disabled.ok, disabled.data
    assert len(_events(world, "automation.rule_disabled")) == 1


# ══════════════════════════════════════════════════════════════════════════
# §14.8 权限
# ══════════════════════════════════════════════════════════════════════════


def test_acceptance_08_permissions_and_principal(world: World) -> None:
    """maintainer / owner 可管理；developer 不可；自动化不能做门禁决定 / 不能跨项目。"""
    payload = {
        "name": "权限",
        "trigger": {"events": ["story.created"]},
        "actions": [{"type": "assign", "assignee_uid": DEV}],
    }
    denied = commands.create_automation_rule(
        _dev(),
        project_id=PRJ,
        payload=payload,
        expected_revision=0,
        idempotency_key="deny-1",
    )
    assert not denied.ok
    assert denied.code == "forbidden_role"
    assert world.conn.execute("SELECT COUNT(*) FROM automation_rules").fetchone()[0] == 0

    rule_id = _rule(world, actions=[{"type": "assign", "assignee_uid": DEV}])
    # 自动化主体不是项目成员 / 没有项目角色（不继承任何身份）
    credential = principal_mod.credential_for(rule_id, rule_revision=1, action_type="assign")
    subject = principal_mod.verify(
        credential,
        world.conn,
        now_ms=1_000,
        project_id=PRJ,
        action="issue:assign",
    )
    assert subject.verified and subject.project_role == "" and subject.kind == "automation"
    # 门禁类命令动作永远不在窄表内（第二道门）
    gate = principal_mod.verify(
        credential,
        world.conn,
        now_ms=1_000,
        project_id=PRJ,
        action="issue:gate_decide",
    )
    assert not gate.verified
    assert gate.failed.details["reason"] == principal_mod.REASON_ACTION_NOT_ALLOWED

    # 跨项目：规则属于 PRJ，事件属于别的项目（无规则可匹配）；伪造主体调到别的项目被拒
    other = "prj-other"
    fx.add_project(world.conn, other)
    fx.add_member(world.conn, OWNER, "owner", project_id=other)
    issued = commands.assign_issue(
        credential,
        issue_id=_create_issue(world),
        assignee_uid=DEV,
        reason="x-1",
        idempotency_key="x-1",
        conn=world.conn,
    )
    assert issued.ok, issued.data
    cross = principal_mod.verify(
        credential,
        world.conn,
        now_ms=1_000,
        project_id=other,
        action="issue:assign",
    )
    assert not cross.verified
    assert cross.failed.details["reason"] == principal_mod.REASON_PROJECT_MISMATCH


# ══════════════════════════════════════════════════════════════════════════
# §14.9 0.6 兼容
# ══════════════════════════════════════════════════════════════════════════


def test_acceptance_09_workflow_config_unchanged_and_conflict(world: World) -> None:
    """无规则零变化；不改 workflow_* 表；删被引用的自定义状态 ⇒ 409 冲突；策略快照不变。"""
    before = _workflow_counts(world)
    issue_id = _create_issue(world, "无规则")
    stats = _runner(world).run_once()
    assert stats["runs_succeeded"] == 0 and stats["runs_failed"] == 0
    assert _workflow_counts(world) == before

    # 自定义状态 + 引用它的规则
    res = commands.create_workflow_status(
        _owner(),
        key="triage",
        label="待分诊",
        category="in_progress",
        reason="试点",
        expected_revision=0,
        idempotency_key=f"cs-{uuid.uuid4().hex}",
    )
    assert res.ok, res.data
    _rule(
        world,
        name="引用 triage",
        trigger=["story.created"],
        actions=[{"type": "transition", "to_status": "triage", "reason": "auto"}],
    )
    blocked = commands.delete_workflow_status(
        _owner(),
        key="triage",
        migrate_to="open",
        reason="清理",
        idempotency_key=f"ds-{uuid.uuid4().hex}",
    )
    assert not blocked.ok
    assert blocked.code == "automation_reference_conflict"
    assert blocked.data["rule_ids"], blocked.data
    # 状态仍在（拒删）、规则未被改写
    assert world.conn.execute(
        "SELECT COUNT(*) FROM workflow_statuses WHERE key = 'triage' AND deleted_at_ms IS NULL"
    ).fetchone()[0] == 1
    row = world.conn.execute(
        "SELECT actions_json FROM automation_rules WHERE deleted_at_ms IS NULL"
    ).fetchone()
    assert json.loads(row["actions_json"])[0]["to_status"] == "triage"

    # 运行自动化不改变 Issue 的 workflow_policy_key 快照
    key_before = world.conn.execute(
        "SELECT workflow_policy_key FROM issues WHERE id = ?", (issue_id,)
    ).fetchone()[0]
    assert key_before == "default"
    assert _status(world, issue_id) == "open"


# ══════════════════════════════════════════════════════════════════════════
# §14.10 dry-run
# ══════════════════════════════════════════════════════════════════════════


def test_acceptance_10_dry_run_read_only(world: World) -> None:
    """dry-run 只评估：不写 run、不动游标、不改 Issue。"""
    _runner(world).run_once()
    rule_id = _rule(world, actions=[{"type": "assign", "assignee_uid": DEV}])
    issue_id = _create_issue(world, "dry-run")
    cursor = _cursor(world)
    runs_before = len(_runs(world))

    result = runner_mod.dry_run_rule(
        world.conn, project_id=PRJ, rule_id=rule_id, limit=20
    )
    assert result["dry_run"] is True
    hit = [m for m in result["matched"] if m["would_run"]]
    assert hit, result
    assert hit[-1]["actions"][0]["type"] == "assign"
    assert hit[-1]["actions"][0]["executable"] is True
    assert len(_runs(world)) == runs_before  # 不写 run
    assert _cursor(world) == cursor  # 不动游标
    assert _assignee(world, issue_id) == ""  # 不改 Issue


# ══════════════════════════════════════════════════════════════════════════
# 试点规则（设计 §6.3）：三条端到端
# ══════════════════════════════════════════════════════════════════════════


def test_pilot_a_new_issue_sets_target_version(world: World) -> None:
    """试点 A：新 Issue 自动设置 target version。"""
    _runner(world).run_once()
    ver = commands.create_version(_owner(), project_id=PRJ, name="v1.2")
    assert ver.ok, ver.data
    version_id = ver.data["version"]["version_id"]
    _rule(
        world,
        name="新 Issue 默认版本",
        trigger=["story.created"],
        condition={
            "all": [
                {"path": "event.event_type", "op": "eq", "value": "story.created"},
                {"path": "issue.issue_type", "op": "eq", "value": "story"},
                {"path": "issue.status", "op": "eq", "value": "open"},
            ]
        },
        actions=[{"type": "set_target_version", "version_id": version_id}],
    )
    issue_id = _create_issue(world, "试点 A")
    stats = _runner(world).run_once()
    assert stats["runs_succeeded"] == 1, _runs(world)
    row = world.conn.execute(
        "SELECT version_id FROM issue_versions WHERE issue_id = ?"
        " AND relation = 'target' AND removed_at_ms IS NULL",
        (issue_id,),
    ).fetchone()
    assert row is not None and row["version_id"] == version_id
    run = _runs(world)[-1]
    assert run["status"] == "succeeded"
    assert json.loads(run["actions_json"])[0]["result"]["version_id"] == version_id


def test_pilot_b_task_claimed_starts_issue(world: World) -> None:
    """试点 B：Task claimed 的 ``task.claimed`` 事件触发自动化把 Issue 推进 ``in_progress``。

    ⚠️ 契约变更（0.8.2 · #540）：claim 同一事务的 Issue 状态投影已把受管态
    （``open`` / ``assigned``）的 Issue 推到 ``in_progress`` ⇒ 「open 收到 task.claimed
    再 transition」的规则无事可做。投影对 ``reopen`` 刻意不动（保守口径，见
    docs/design/work-item-status-and-roles.md §8.16）——``reopen -> in_progress`` 仍由
    显式迁移（人工 start 或本自动化规则）推进，试点 B 用它验证。
    """
    _runner(world).run_once()
    issue_id = _create_issue(world, "试点 B")
    appended = commands.append_task(
        _owner(),
        issue_id=issue_id,
        title="实现",
        assignee=DEV,
        idempotency_key=f"ap-{uuid.uuid4().hex}",
    )
    assert appended.ok, appended.data
    task_id = appended.data["task_id"]
    assert _status(world, issue_id) == "assigned"  # 带 assignee 的任务 ⇒ Issue 生来 assigned
    world.conn.execute("UPDATE issues SET status = 'reopen' WHERE id = ?", (issue_id,))
    world.conn.commit()
    _rule(
        world,
        name="Task claimed 开工",
        trigger=["task.claimed"],
        condition={
            "all": [
                {"path": "event.event_type", "op": "eq", "value": "task.claimed"},
                {"path": "issue.status", "op": "eq", "value": "reopen"},
            ]
        },
        actions=[{"type": "transition", "to_status": "in_progress", "reason": "任务已认领"}],
    )
    claimed = commands.claim(_dev(), task_id=task_id, lease_seconds=120)
    assert claimed.ok, claimed.data
    assert _status(world, issue_id) == "reopen"  # claim 的投影不碰 reopen

    stats = _runner(world).run_once()
    assert stats["runs_succeeded"] == 1, _runs(world)
    assert _status(world, issue_id) == "in_progress"
    transitioned = _events(world, "issue.started")
    assert transitioned[-1]["actor_uid"].startswith("automation:rule_")


def test_pilot_c_issue_resolved_notifies_and_appends_task(world: World) -> None:
    """试点 C：Issue resolved 后追加后续任务 + 产生通知事件（只写账本）。"""
    _runner(world).run_once()
    ver = commands.create_version(_owner(), project_id=PRJ, name="v1.2")
    assert ver.ok, ver.data
    version_id = ver.data["version"]["version_id"]
    _rule(
        world,
        name="resolved 后续",
        trigger=["issue.resolved"],
        condition={
            "all": [
                {"path": "event.event_type", "op": "eq", "value": "issue.resolved"},
                {"path": "event.payload.status", "op": "eq", "value": "resolved"},
                {"path": "issue.target_version", "op": "eq", "value": version_id},
            ]
        },
        actions=[
            {"type": "append_task", "title": "回归验证", "role_key": "handler"},
            {
                "type": "notify",
                "recipient_uids": [OWNER],
                "title": "Issue 已 resolved",
                "message": "请安排回归验证",
            },
        ],
    )
    issue_id = _create_issue(world, "试点 C")
    # 把 Issue 设成 target version，使条件成立
    tv = commands.set_target_version(
        _owner(),
        issue_id=issue_id,
        version_id=version_id,
        idempotency_key=f"tv-{uuid.uuid4().hex}",
    )
    assert tv.ok, tv.data
    _runner(world).run_once()  # 推游标过 set_target_version 事件
    resolved = commands.transition_issue(
        _owner(),
        action="resolve",
        issue_id=issue_id,
        reason="工作完成",
        idempotency_key=f"rs-{uuid.uuid4().hex}",
    )
    assert resolved.ok, resolved.data
    assert _status(world, issue_id) == "resolved"

    stats = _runner(world).run_once()
    assert stats["runs_succeeded"] == 1, _runs(world)
    tasks = world.conn.execute(
        "SELECT title FROM flow_tasks WHERE issue_id = ?", (issue_id,)
    ).fetchall()
    assert [t["title"] for t in tasks] == ["回归验证"]
    notify_events = _events(world, "automation.notify_requested")
    assert len(notify_events) == 1
    payload = json.loads(notify_events[0]["payload_json"])
    assert payload["recipient_uids"] == [OWNER]
    assert payload["title"] == "Issue 已 resolved"
    run = _runs(world)[-1]
    actions = json.loads(run["actions_json"])
    assert [a["type"] for a in actions] == ["append_task", "notify"]
    assert all(a["status"] == "succeeded" for a in actions)
