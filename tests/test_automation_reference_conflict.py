"""0.7.0 · #432 M3 · 删除路径的自动化引用完整性（设计 §5.3 / §12.2）。

判据：

1. 删一个仍被未软删自动化规则引用的自定义**状态** ⇒ 409 ``automation_reference_conflict``，
   ``details.rule_ids`` 列出命中的规则 id，**状态仍在**（拒删）。
2. 同理**角色**（条件里的 ``issue.roles.<key>`` / ``append_task.role_key``）。
3. **不自动改写规则**：规则的 ``actions_json`` / ``condition_json`` / revision 逐字不变。
4. 规则被软删后不再挡清理（软删规则不生效）。
5. 没有被引用的状态 / 角色照常可删（回归：既有行为不变）。
6. 缺 067 表（``automation_rules`` 不存在）⇒ 与 0.7.0 之前逐字一致（可删）。
7. 0.6 自己的检查仍然先跑：内置状态 / 角色不可删 = 400（不是 409）。
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from dataclasses import dataclass

import pytest
import _flow_foundation_db as fx

from shepherd.flow import automation_refs as refs_mod
from shepherd.flow import commands, subjects

PRJ = "prj-auto"
OWNER = "human-owner"
DEV = "dev-1"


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
    fx.add_account(conn, DEV, owner_uid=OWNER)
    fx.bind_agent(DEV, OWNER)
    fx.add_member(conn, OWNER, "owner", project_id=PRJ)
    fx.add_member(conn, DEV, "developer", project_id=PRJ)
    try:
        yield World(conn=conn, path=str(path))
    finally:
        conn.close()


def _owner() -> subjects.Credential:
    return subjects.Credential(uid=OWNER, key_label="k", verified=True)


def _status(world: World, key: str, label: str = "自定义状态") -> None:
    res = commands.create_workflow_status(
        _owner(), key=key, label=label, category="in_progress", reason="新增自定义状态",
        expected_revision=0, idempotency_key=f"cs-{uuid.uuid4().hex}",
    )
    assert res.ok, res.data


def _role(world: World, key: str) -> None:
    res = commands.create_workflow_role(
        _owner(), key=key, label="自定义角色", reason="新增自定义角色",
        expected_revision=0, idempotency_key=f"cr-{uuid.uuid4().hex}",
    )
    assert res.ok, res.data


def _rule(world: World, *, actions: list[dict], condition: dict | None = None) -> str:
    res = commands.create_automation_rule(
        _owner(),
        project_id=PRJ,
        payload={
            "name": "引用方",
            "description": "",
            "enabled": True,
            "trigger": {"events": ["story.created"]},
            "condition": condition or {},
            "actions": actions,
        },
        expected_revision=0,
        idempotency_key=f"k-{uuid.uuid4().hex}",
    )
    assert res.ok, res.data
    return res.data["rule"]["id"]


def _rule_row(world: World, rule_id: str) -> sqlite3.Row:
    return world.conn.execute(
        "SELECT * FROM automation_rules WHERE id = ?", (rule_id,)
    ).fetchone()


def _delete_status(world: World, key: str, migrate_to: str = "open") -> object:
    return commands.delete_workflow_status(
        _owner(), key=key, migrate_to=migrate_to, reason="清理自定义状态",
        idempotency_key=f"ds-{uuid.uuid4().hex}",
    )


def _delete_role(world: World, key: str) -> object:
    return commands.delete_workflow_role(
        _owner(), key=key, mode="unassign", reason="清理自定义角色",
        idempotency_key=f"dr-{uuid.uuid4().hex}",
    )


# ── 1. 删状态：被规则条件引用 ────────────────────────────────────────────────


def test_delete_status_referenced_by_condition_is_409(world: World) -> None:
    _status(world, "triage")
    rule_id = _rule(
        world,
        actions=[{"type": "assign", "assignee_uid": DEV}],
        condition={"path": "issue.status", "op": "eq", "value": "triage"},
    )
    res = _delete_status(world, "triage")
    assert not res.ok
    assert res.code == "automation_reference_conflict"
    assert res.http_status == 409
    assert res.data["rule_ids"] == [rule_id]
    assert res.data["status_key"] == "triage"
    assert res.data["reason"] == "automation_reference_conflict"
    # 状态仍在（拒删，不是先删后报）
    row = world.conn.execute(
        "SELECT * FROM workflow_statuses WHERE key = 'triage'"
    ).fetchone()
    assert row is not None and row["deleted_at_ms"] is None


def test_delete_status_referenced_by_transition_target_is_409(world: World) -> None:
    _status(world, "triage")
    rule_id = _rule(world, actions=[{"type": "transition", "to_status": "triage", "reason": "自动"}])
    res = _delete_status(world, "triage")
    assert not res.ok
    assert res.code == "automation_reference_conflict"
    assert res.data["rule_ids"] == [rule_id]


def test_delete_status_conflict_never_rewrites_rule(world: World) -> None:
    _status(world, "triage")
    rule_id = _rule(
        world,
        actions=[{"type": "transition", "to_status": "triage", "reason": "自动"}],
        condition={"path": "issue.status", "op": "eq", "value": "triage"},
    )
    before = _rule_row(world, rule_id)
    res = _delete_status(world, "triage")
    assert not res.ok
    after = _rule_row(world, rule_id)
    assert after["actions_json"] == before["actions_json"]
    assert after["condition_json"] == before["condition_json"]
    assert after["rule_revision"] == before["rule_revision"]
    assert after["enabled"] == before["enabled"]


def test_delete_status_migrate_mode_still_conflicts(world: World) -> None:
    """``migrate_to`` 只搬 Issue，不会去改规则的引用 ⇒ 同样 409。"""
    _status(world, "triage")
    rule_id = _rule(world, actions=[{"type": "transition", "to_status": "triage", "reason": "自动"}])
    res = _delete_status(world, "triage", migrate_to="in_progress")
    assert not res.ok
    assert res.code == "automation_reference_conflict"
    assert res.data["rule_ids"] == [rule_id]
    # 存量 Issue 没被迁走（整笔拒了，没有部分写入）
    assert (
        world.conn.execute("SELECT COUNT(*) AS n FROM issues WHERE status = 'triage'").fetchone()["n"]
        == 0
    )


def test_soft_deleted_rule_does_not_block_status_delete(world: World) -> None:
    _status(world, "triage")
    rule_id = _rule(world, actions=[{"type": "transition", "to_status": "triage", "reason": "自动"}])
    deleted = commands.delete_automation_rule(
        _owner(), project_id=PRJ, rule_id=rule_id, expected_revision=1,
        idempotency_key=f"k-{uuid.uuid4().hex}",
    )
    assert deleted.ok, deleted.data
    res = _delete_status(world, "triage")
    assert res.ok, res.data


def test_unreferenced_status_delete_still_works(world: World) -> None:
    _status(world, "triage")
    _rule(world, actions=[{"type": "assign", "assignee_uid": DEV}])
    res = _delete_status(world, "triage")
    assert res.ok, res.data


def test_delete_status_referenced_by_ne_condition_is_409(world: World) -> None:
    """只有 ``issue.status`` ``ne`` 引用时也挡删：``ne triage`` 引用着状态 ``triage``。"""
    _status(world, "triage")
    rule_id = _rule(
        world,
        actions=[{"type": "assign", "assignee_uid": DEV}],
        condition={"path": "issue.status", "op": "ne", "value": "triage"},
    )
    res = _delete_status(world, "triage")
    assert not res.ok
    assert res.code == "automation_reference_conflict"
    assert res.http_status == 409
    assert res.data["rule_ids"] == [rule_id]
    assert res.data["status_key"] == "triage"
    # 状态仍在（拒删）
    row = world.conn.execute(
        "SELECT * FROM workflow_statuses WHERE key = 'triage'"
    ).fetchone()
    assert row is not None and row["deleted_at_ms"] is None


# ── 2. 删角色：条件 / append_task.role_key 引用 ───────────────────────────────


def test_delete_role_referenced_by_append_task_is_409(world: World) -> None:
    _role(world, "checker")
    rule_id = _rule(
        world, actions=[{"type": "append_task", "title": "复核", "role_key": "checker"}]
    )
    res = _delete_role(world, "checker")
    assert not res.ok
    assert res.code == "automation_reference_conflict"
    assert res.http_status == 409
    assert res.data["rule_ids"] == [rule_id]
    assert res.data["role_key"] == "checker"
    assert (
        world.conn.execute(
            "SELECT * FROM workflow_roles WHERE key = 'checker'"
        ).fetchone()["deleted_at_ms"]
        is None
    )


def test_delete_role_referenced_by_condition_is_409(world: World) -> None:
    _role(world, "checker")
    rule_id = _rule(
        world,
        actions=[{"type": "assign", "assignee_uid": DEV}],
        condition={"path": "issue.roles.checker", "op": "exists", "value": True},
    )
    res = _delete_role(world, "checker")
    assert not res.ok
    assert res.code == "automation_reference_conflict"
    assert res.data["rule_ids"] == [rule_id]


def test_delete_role_migrate_mode_still_conflicts(world: World) -> None:
    """``migrate`` 改的是策略与 Issue 角色，不改规则 ⇒ 仍 409。"""
    _role(world, "checker")
    rule_id = _rule(
        world, actions=[{"type": "append_task", "title": "复核", "role_key": "checker"}]
    )
    before_actions = _rule_row(world, rule_id)["actions_json"]
    res = commands.delete_workflow_role(
        _owner(), key="checker", mode="migrate", migrate_to_role="reviewer",
        reason="迁移角色", idempotency_key=f"dr-{uuid.uuid4().hex}",
    )
    assert not res.ok
    assert res.code == "automation_reference_conflict"
    assert res.data["rule_ids"] == [rule_id]
    assert _rule_row(world, rule_id)["actions_json"] == before_actions


# ── 3. 0.6 自己的检查仍然先跑 / 缺表回归 ────────────────────────────────────


def test_builtin_status_immutable_still_400_not_409(world: World) -> None:
    res = _delete_status(world, "open", migrate_to="in_progress")
    assert not res.ok
    assert res.code == "invalid_workflow_config"
    assert res.data["reason"] == "builtin_status_immutable"
    assert res.http_status == 400


def test_builtin_role_immutable_still_400_not_409(world: World) -> None:
    res = _delete_role(world, "handler")
    assert not res.ok
    assert res.code == "invalid_workflow_config"
    assert res.data["reason"] == "builtin_role_immutable"
    assert res.http_status == 400


def test_missing_automation_table_keeps_pre_0_7_0_behaviour(world: World) -> None:
    """067 未装（没有 ``automation_rules`` 表）⇒ 扫描返回 ``[]`` ⇒ 照旧可删。"""
    _status(world, "triage")
    world.conn.execute("DROP TABLE automation_rules")
    world.conn.commit()
    assert refs_mod.find_rule_ids_referencing(world.conn, status_key="triage") == []
    res = _delete_status(world, "triage")
    assert res.ok, res.data


def test_reference_scan_is_read_only(world: World) -> None:
    _status(world, "triage")
    rule_id = _rule(world, actions=[{"type": "transition", "to_status": "triage", "reason": "自动"}])
    before_rules = [
        tuple(row)
        for row in world.conn.execute("SELECT * FROM automation_rules ORDER BY id").fetchall()
    ]
    before_status = tuple(
        world.conn.execute("SELECT * FROM workflow_statuses WHERE key = 'triage'").fetchone()
    )
    assert refs_mod.find_rule_ids_referencing(world.conn, status_key="triage") == [rule_id]
    _delete_status(world, "triage")
    assert [
        tuple(row)
        for row in world.conn.execute("SELECT * FROM automation_rules ORDER BY id").fetchall()
    ] == before_rules
    assert tuple(
        world.conn.execute("SELECT * FROM workflow_statuses WHERE key = 'triage'").fetchone()
    ) == before_status
