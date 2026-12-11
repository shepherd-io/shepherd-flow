"""036 · 阶段 4：联调验收 Gate + ``resolved`` 守卫 + Task 四态。

覆盖卡片验收项：

1. **只追加** —— ``flow_gate_results`` 一行一个结论；UPDATE / DELETE 被库层拒绝；
   同一 ``(binding_id, gate_key)`` 读**最新一行**。
2. **权限** —— 非 Integrator（developer）⇒ ``not_integrator``；maintainer 可判。
3. **返工目标** —— ``rework`` 缺目标 ⇒ ``rework_target_required``；目标不存在 ⇒ 400。
4. **返工只动执行层** —— 目标 Task ``reopen``、下游重新阻塞，Issue 仍 ``in_progress``。
5. **进 ``resolved`` 守卫** —— Task 未完成 / Gate 缺结论 / Gate 未通过 三种拒绝码；
   全部 ``pass`` 才放行；**没有 Gate 的 Flow 空真放行**且读模型标 ``gate_mode='none'``。
6. **Task 四态** —— ``done`` 不再写；``legacy_done`` 保留历史完成；``assigned`` 有主未开工。

机器约束：本文件是**定向**测试 —— 不跑全量、不起 gateway。
"""

from __future__ import annotations

import sqlite3

import _flow_foundation_db as fx
import pytest
from _api_world import World

from shepherd.flow import commands, gate_results, phase_graph, subjects, templates
from shepherd.flow import db as flow_db

PRJ = "prj-1"
OWNER = "human-h1"
DEV = "agent-a"
INTEGRATOR = "agent-m"
GATE = "integration-acceptance"

_GATED_SKILL = """---
name: gated-flow
description: 声明一个联调 Gate 的测试 Flow
process_contract:
  generates_flow:
    version: "1.0"
  gates:
    - integration-acceptance
---
<!-- PROCESS_STEPS_BEGIN -->
### Step 1: Phase 1 — build
- **动作**：build
<!-- PROCESS_STEPS_END -->
"""


@pytest.fixture()
def engine(tmp_path, monkeypatch):
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(tmp_path / "absent-identity.db"))
    # Flow 模板目录：让绑定能取到声明了 Gate 的模板（不碰生产技能目录）
    skills = tmp_path / "skills"
    (skills / "gated-flow").mkdir(parents=True)
    (skills / "gated-flow" / "SKILL.md").write_text(_GATED_SKILL, encoding="utf-8")
    monkeypatch.setattr(templates, "FLOW_SKILL_DIRS", [str(skills), *templates.FLOW_SKILL_DIRS])
    path = tmp_path / "flow-gate.db"
    conn = fx.make_db(path)
    fx.add_project(conn, PRJ)
    fx.add_account(conn, DEV, owner_uid=OWNER)
    fx.add_account(conn, INTEGRATOR, owner_uid=OWNER)
    fx.bind_agent(DEV, OWNER)  # #28 P1 · 归属绑定（版本 1）
    fx.bind_agent(INTEGRATOR, OWNER)
    fx.add_account(conn, OWNER, kind="human")
    fx.add_member(conn, DEV, "developer")
    fx.add_member(conn, INTEGRATOR, "maintainer")
    fx.add_member(conn, OWNER, "owner")
    yield Engine(conn, str(path))
    conn.close()


class Engine:
    def __init__(self, conn: sqlite3.Connection, path: str) -> None:
        self.conn = conn
        self.path = path
        self.dev = subjects.Credential(
            DEV, key_label="k-dev", authz_revision=1, owner_uid=OWNER
        )
        self.integrator = subjects.Credential(
            INTEGRATOR, key_label="k-int", authz_revision=1, owner_uid=OWNER
        )

    # ── 造数据 ──────────────────────────────────────────
    def create(self, *, flow: str = "", phases: list[dict] | None = None) -> dict:
        result = commands.create_issue(
            self.dev,
            project_id=PRJ,
            title="gate",
            content="c",
            flow=flow,
            phases=phases or [{"key": "build", "title": "build", "tasks": [{"title": "t1"}]}],
        )
        assert result.ok, result.to_dict()
        return result.data

    def binding_id(self, issue_id: str) -> int:
        row = self.conn.execute(
            "SELECT id FROM issue_flow_bindings WHERE issue_id = ? ORDER BY id DESC LIMIT 1",
            (issue_id,),
        ).fetchone()
        assert row is not None, "绑定没写出来"
        return int(row["id"])

    def phase_id(self, issue_id: str, title: str) -> str:
        row = self.conn.execute(
            "SELECT id FROM flow_phases WHERE issue_id = ? AND title = ?", (issue_id, title)
        ).fetchone()
        assert row is not None
        return str(row["id"])

    def task_id(self, issue_id: str, title: str) -> str:
        row = self.conn.execute(
            "SELECT id FROM flow_tasks WHERE issue_id = ? AND title = ?", (issue_id, title)
        ).fetchone()
        assert row is not None
        return str(row["id"])

    def set_task(self, task_id: str, status: str) -> None:
        self.conn.execute("UPDATE flow_tasks SET status = ? WHERE id = ?", (status, task_id))
        self.conn.commit()

    def gate_rows(self, issue_id: str) -> list[sqlite3.Row]:
        return list(
            self.conn.execute(
                "SELECT * FROM flow_gate_results WHERE issue_id = ? ORDER BY rowid",
                (issue_id,),
            ).fetchall()
        )

    def decide(self, issue: dict, *, decision: str, targets: list[str] | None = None, credential=None, phase_id: str = ""):
        return commands.record_gate_decision(
            credential or self.integrator,
            issue_id=issue["issue_id"],
            binding_id=self.binding_id(issue["issue_id"]),
            gate_key=GATE,
            decision=decision,
            phase_id=phase_id,
            reason="联调",
            rework_targets=targets or [],
        )


# ══════════════════════════════════════════════════════════════════════
# 一、只追加账本
# ══════════════════════════════════════════════════════════════════════


def test_gate_results_are_append_only_and_latest_wins(engine: Engine):
    issue = engine.create(flow="gated-flow")
    issue_id = issue["issue_id"]
    first = engine.decide(issue, decision="pass")
    assert first.ok, first.to_dict()
    assert first.http_status == 201

    second = engine.decide(issue, decision="rework", targets=[engine.task_id(issue_id, "t1")])
    assert second.ok, second.to_dict()

    rows = engine.gate_rows(issue_id)
    assert len(rows) == 2, "历史必须保留（一行一个结论）"
    assert [row["decision"] for row in rows] == ["pass", "rework"]
    latest = gate_results.latest_decision(
        engine.conn, issue_id, engine.binding_id(issue_id), GATE
    )
    assert latest is not None and latest["decision"] == "rework"

    # 库层兜底：UPDATE / DELETE 一律拒绝（应用层不假设触发器在，触发器也不假设应用层）
    with pytest.raises(sqlite3.DatabaseError):
        engine.conn.execute("UPDATE flow_gate_results SET decision = 'pass'")
    with pytest.raises(sqlite3.DatabaseError):
        engine.conn.execute("DELETE FROM flow_gate_results")
    engine.conn.rollback()


def test_non_integrator_is_rejected_with_its_own_code(engine: Engine):
    issue = engine.create(flow="gated-flow")
    denied = engine.decide(issue, decision="pass", credential=engine.dev)
    assert not denied.ok
    assert denied.code == commands.CODE_NOT_INTEGRATOR
    assert denied.http_status == 403
    assert engine.gate_rows(issue["issue_id"]) == []

    allowed = engine.decide(issue, decision="pass")
    assert allowed.ok, allowed.to_dict()


def test_rework_requires_targets_and_unknown_target_is_invalid(engine: Engine):
    issue = engine.create(flow="gated-flow")
    missing = engine.decide(issue, decision="rework")
    assert not missing.ok
    assert missing.code == commands.CODE_REWORK_TARGET_REQUIRED
    assert engine.gate_rows(issue["issue_id"]) == []

    unknown = engine.decide(issue, decision="rework", targets=["task-nope"])
    assert not unknown.ok
    assert unknown.code == commands.CODE_FLOW_GATE_INVALID, "目标不存在 = 参数问题，不是 404"
    assert engine.gate_rows(issue["issue_id"]) == []


# ══════════════════════════════════════════════════════════════════════
# 二、返工：只动执行层，Issue 仍 in_progress
# ══════════════════════════════════════════════════════════════════════


def test_rework_reopens_target_and_downstream_reblocks_without_moving_issue(engine: Engine):
    issue = engine.create(
        flow="gated-flow",
        phases=[
            {"key": "root", "title": "root", "tasks": [{"title": "root-t"}]},
            {"key": "next", "title": "next", "depends_on": ["root"], "tasks": [{"title": "next-t"}]},
        ],
    )
    issue_id = issue["issue_id"]
    flow_db.update_story_status(issue_id, "in_progress")
    root_task = engine.task_id(issue_id, "root-t")
    root_phase = engine.phase_id(issue_id, "root")
    next_phase = engine.phase_id(issue_id, "next")
    engine.set_task(root_task, "resolved")
    flow_db.refresh_phase_statuses(issue_id)
    statuses = phase_graph.derived_statuses(engine.conn, issue_id)
    assert statuses[root_phase] == "done"
    assert statuses[next_phase] == "in_progress"

    decided = engine.decide(
        issue, decision="rework", targets=[root_task], phase_id=next_phase
    )
    assert decided.ok, decided.to_dict()
    assert decided.data["reopened_tasks"] == [root_task]
    assert decided.data["issue_status"] == "in_progress"

    row = engine.conn.execute(
        "SELECT status FROM flow_tasks WHERE id = ?", (root_task,)
    ).fetchone()
    assert row["status"] == "open", "目标任务必须 reopen"

    flow_db.refresh_phase_statuses(issue_id)
    statuses = phase_graph.derived_statuses(engine.conn, issue_id)
    deps = phase_graph.dependency_map(engine.conn, issue_id)
    blocked = phase_graph.phase_blockers(statuses, deps)
    assert blocked.get(next_phase) == [root_phase], "下游必须重新阻塞"

    issue_row = engine.conn.execute(
        "SELECT status FROM issues WHERE id = ?", (issue_id,)
    ).fetchone()
    assert issue_row["status"] == "in_progress", "返工不改 Issue 生命周期"


# ══════════════════════════════════════════════════════════════════════
# 三、in_progress -> resolved 守卫
# ══════════════════════════════════════════════════════════════════════


def _resolve(engine: Engine, issue_id: str):
    flow_db.update_story_status(issue_id, "resolved")


def test_resolved_guard_requires_tasks_gates_and_reports_each_reason(engine: Engine):
    issue = engine.create(flow="gated-flow")
    issue_id = issue["issue_id"]
    flow_db.update_story_status(issue_id, "in_progress")
    task = engine.task_id(issue_id, "t1")

    # ① Task 没完成
    with pytest.raises(flow_db.ResolutionBlocked) as not_ready:
        _resolve(engine, issue_id)
    assert not_ready.value.code == "tasks_not_resolved"

    # ② Task 完成、但声明了 Gate 却没结论
    engine.set_task(task, "resolved")
    with pytest.raises(flow_db.ResolutionBlocked) as missing:
        _resolve(engine, issue_id)
    assert missing.value.code == gate_results.CODE_INTEGRATION_GATE_REQUIRED
    assert missing.value.detail["gates"] == [GATE]

    # ③ 最新结论是 rework ⇒ 未通过
    engine.decide(issue, decision="rework", targets=[task])
    engine.set_task(task, "resolved")
    with pytest.raises(flow_db.ResolutionBlocked) as failed:
        _resolve(engine, issue_id)
    assert failed.value.code == gate_results.CODE_INTEGRATION_GATE_FAILED

    # ④ 追加一条 pass（只追加，不改历史）⇒ 放行
    engine.decide(issue, decision="pass")
    _resolve(engine, issue_id)
    row = engine.conn.execute("SELECT status FROM issues WHERE id = ?", (issue_id,)).fetchone()
    assert row["status"] == "resolved"
    assert len(engine.gate_rows(issue_id)) == 2, "历史结论不被覆盖"


def test_flow_without_gates_resolves_vacuously_and_read_model_says_so(engine: Engine):
    issue = engine.create(flow="coding-flow")  # 模板没声明 gates
    issue_id = issue["issue_id"]
    flow_db.update_story_status(issue_id, "in_progress")
    engine.set_task(engine.task_id(issue_id, "t1"), "resolved")

    summary = flow_db.get_gate_summary(issue_id)
    assert summary["gate_mode"] == "none"
    assert summary["gates"] == [], "不伪造 pass"
    assert summary["passed"] == []

    _resolve(engine, issue_id)
    row = engine.conn.execute("SELECT status FROM issues WHERE id = ?", (issue_id,)).fetchone()
    assert row["status"] == "resolved"


def test_legacy_issue_without_gate_table_is_treated_as_no_gates(engine: Engine, monkeypatch):
    issue = engine.create(flow="coding-flow")
    issue_id = issue["issue_id"]
    engine.set_task(engine.task_id(issue_id, "t1"), "resolved")
    monkeypatch.setattr(gate_results, "has_gate_table", lambda conn: False)
    summary = gate_results.required_gates(engine.conn, issue_id)
    assert summary["gate_mode"] == "none"
    assert summary["gates"] == []


# ══════════════════════════════════════════════════════════════════════
# 四、Task 四态
# ══════════════════════════════════════════════════════════════════════


def test_task_four_states_and_legacy_done_migration(engine: Engine):
    issue = engine.create(flow="coding-flow")
    issue_id = issue["issue_id"]
    task = engine.task_id(issue_id, "t1")

    # 有负责人 ⇒ assigned（有主未开工）
    assigned = flow_db.create_task(
        engine.phase_id(issue_id, "build"), issue_id, "已派活", assignee="agent-a"
    )
    assert assigned.status == "assigned"
    assert "assigned" in flow_db.TASK_STATES

    # 旧调用方传 done ⇒ 写 resolved（不保留第二套 done 写入）
    flow_db.update_task_status(task, "done")
    assert flow_db.get_task(task).status == "resolved"

    # 历史 done ⇒ legacy_done（迁移只跑一次；这里直接驱动回填函数）
    engine.conn.execute("UPDATE flow_tasks SET status = 'done' WHERE id = ?", (task,))
    engine.conn.execute("DELETE FROM schema_flags WHERE name = 'task_four_state_v1'")
    engine.conn.commit()
    flow_db._migrate_task_four_state(engine.conn)
    engine.conn.commit()
    assert flow_db.get_task(task).status == "legacy_done"
    # 历史完成仍算完成（阶段推导 / 依赖判定 / 门禁同源）
    assert phase_graph.TASK_COMPLETE_STATES == flow_db.TASK_COMPLETE_STATUSES

    # 四态里没有 done：``TASK_STATES`` 是写侧白名单
    assert "done" not in flow_db.TASK_STATES


# ══════════════════════════════════════════════════════════════════════
# 五、HTTP：新命令真的接上了（不是 501），读模型带 gate 标记
# ══════════════════════════════════════════════════════════════════════


@pytest.fixture()
def world(tmp_path, monkeypatch):
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(tmp_path / "absent-identity.db"))
    skills = tmp_path / "skills"
    (skills / "gated-flow").mkdir(parents=True)
    (skills / "gated-flow" / "SKILL.md").write_text(_GATED_SKILL, encoding="utf-8")
    monkeypatch.setattr(templates, "FLOW_SKILL_DIRS", [str(skills), *templates.FLOW_SKILL_DIRS])
    w = World(tmp_path)
    w.add_project(PRJ)
    try:
        yield w
    finally:
        w.close()


def _seed_issue(world: World) -> tuple[str, int]:
    issue_id = world.add_story("story-gate", PRJ)
    world.add_flow_binding(
        issue_id, "gated-flow", origin="native", with_snapshot=True
    )
    world.add_phase("ph-g", issue_id, title="build", sequence=1)
    world.add_task("t-g", phase_id="ph-g", story_id=issue_id, status="resolved")
    row = world._conn.execute(
        "SELECT id FROM issue_flow_bindings WHERE issue_id = ? ORDER BY id DESC LIMIT 1",
        (issue_id,),
    ).fetchone()
    return issue_id, int(row["id"])


def _post(world: World, target: str, token: str, body: dict):
    return world.app.handle(
        "POST",
        target,
        {"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        __import__("json").dumps(body).encode("utf-8"),
    )


def test_http_gate_decision_permissions_and_read_model(world: World):
    issue_id, binding_id = _seed_issue(world)
    dev_token = world.mint("uid-dev")
    world.add_member("uid-dev", "developer", project_id=PRJ)
    maint_token = world.mint("uid-maint")
    world.add_member("uid-maint", "maintainer", project_id=PRJ)
    target = f"/v1/issues/{issue_id}/flow-bindings/{binding_id}/gates/{GATE}/decisions"

    denied = _post(world, target, dev_token, {"decision": "pass"})
    assert denied.status == 403, denied.payload
    assert denied.payload["code"] == "not_integrator"

    bad = _post(world, target, maint_token, {"decision": "rework"})
    assert bad.status == 400, bad.payload
    assert bad.payload["code"] == "rework_target_required"

    ok = _post(world, target, maint_token, {"decision": "pass"})
    assert ok.status == 201, ok.payload
    assert ok.payload["decision"] == "pass"

    detail_token = world.mint("uid-reader")
    world.add_member("uid-reader", "developer", project_id=PRJ)
    detail = world.app.handle(
        "GET", f"/v1/issues/{issue_id}", {"Authorization": f"Bearer {detail_token}"}, b""
    )
    assert detail.status == 200, detail.payload
    assert detail.payload["gates"]["gate_mode"] == "required"
    assert detail.payload["gates"]["passed"] == [GATE]
    assert detail.payload["resolution"]["ready"] is True
