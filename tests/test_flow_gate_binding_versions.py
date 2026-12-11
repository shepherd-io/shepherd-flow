"""Gate 判定依据必须固定在绑定时刻的版本上（定向测试）。

覆盖：版本固定、模板缺失 / 解析失败 / 摘要漂移 ⇒ fail closed、已停用绑定不参与、
无版本老行标 unversioned 且不拿今天的模板回填、同一 Gate 取最新有效结论。
"""

from __future__ import annotations

import sqlite3

import _flow_foundation_db as fx
import pytest

from shepherd.flow import commands, gate_results, subjects, templates
from shepherd.flow import db as flow_db

PRJ = "prj-1"
OWNER = "human-h1"
DEV = "agent-a"
INTEGRATOR = "agent-m"
GATE = "integration-acceptance"
OTHER_GATE = "qa-regression"

GATED_SKILL = """---
name: gated-flow
description: 声明一个联调 Gate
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

#: 同一 Flow 的下一版：Gate 集合被换掉（模板演化的最坏形态）。
GATED_SKILL_V2 = GATED_SKILL.replace(
    "    - integration-acceptance\n", "    - qa-regression\n"
).replace('version: "1.0"', 'version: "2.0"')

PLAIN_SKILL = """---
name: plain-flow
description: 没有声明联调 Gate 的 Flow
process_contract:
  generates_flow:
    version: "1.0"
---
<!-- PROCESS_STEPS_BEGIN -->
### Step 1: Phase 1 — build
- **动作**：build
<!-- PROCESS_STEPS_END -->
"""

BROKEN_SKILL = """---
name: broken-flow
process_contract: [unclosed
---
### Step 1: 坏模板
"""


def _write_skill(root, name: str, text: str) -> None:
    target = root / name
    target.mkdir(parents=True, exist_ok=True)
    (target / "SKILL.md").write_text(text, encoding="utf-8")


@pytest.fixture()
def engine(tmp_path, monkeypatch):
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(tmp_path / "absent-identity.db"))
    skills = tmp_path / "skills"
    _write_skill(skills, "gated-flow", GATED_SKILL)
    _write_skill(skills, "plain-flow", PLAIN_SKILL)
    _write_skill(skills, "broken-flow", BROKEN_SKILL)
    monkeypatch.setattr(templates, "FLOW_SKILL_DIRS", [str(skills)])
    conn = fx.make_db(tmp_path / "flow-gate-version.db")
    fx.add_project(conn, PRJ)
    for uid in (DEV, INTEGRATOR):
        fx.add_account(conn, uid, owner_uid=OWNER)
        fx.bind_agent(uid, OWNER)  # #28 P1 · 归属绑定（版本 1）
    fx.add_account(conn, OWNER, kind="human")
    fx.add_member(conn, DEV, "developer")
    fx.add_member(conn, INTEGRATOR, "maintainer")
    yield Engine(conn, skills)
    conn.close()


class Engine:
    def __init__(self, conn: sqlite3.Connection, skills) -> None:
        self.conn = conn
        self.skills = skills
        self.dev = subjects.Credential(
            DEV, key_label="k-dev", authz_revision=1, owner_uid=OWNER
        )
        self.integrator = subjects.Credential(
            INTEGRATOR, key_label="k-int", authz_revision=1, owner_uid=OWNER
        )

    def create(self, flow: str) -> str:
        result = commands.create_issue(
            self.dev,
            project_id=PRJ,
            title="gate-version",
            content="c",
            flow=flow,
            phases=[{"key": "build", "title": "build", "tasks": [{"title": "t1"}]}],
        )
        assert result.ok, result.to_dict()
        return result.data["issue_id"]

    def binding_id(self, issue_id: str) -> int:
        row = self.conn.execute(
            "SELECT id FROM issue_flow_bindings WHERE issue_id = ? ORDER BY id DESC LIMIT 1",
            (issue_id,),
        ).fetchone()
        assert row is not None
        return int(row["id"])

    def task_id(self, issue_id: str) -> str:
        row = self.conn.execute(
            "SELECT id FROM flow_tasks WHERE issue_id = ? AND title = 't1'", (issue_id,)
        ).fetchone()
        assert row is not None
        return str(row["id"])

    def ready_to_resolve(self, issue_id: str) -> str:
        flow_db.update_story_status(issue_id, "in_progress")
        task = self.task_id(issue_id)
        self.conn.execute("UPDATE flow_tasks SET status = 'resolved' WHERE id = ?", (task,))
        self.conn.commit()
        return task

    def decide(self, issue_id: str, *, decision: str, targets: list[str] | None = None) -> None:
        result = commands.record_gate_decision(
            self.integrator,
            issue_id=issue_id,
            binding_id=self.binding_id(issue_id),
            gate_key=GATE,
            decision=decision,
            reason="联调",
            rework_targets=targets or [],
        )
        assert result.ok, result.to_dict()

    def resolve(self, issue_id: str) -> None:
        flow_db.update_story_status(issue_id, "resolved")

    def status(self, issue_id: str) -> str:
        return str(
            self.conn.execute("SELECT status FROM issues WHERE id = ?", (issue_id,)).fetchone()[
                "status"
            ]
        )


# ══════════════════════════════════════════════════════════════════════
# 一、版本固定：快照落库后，模板怎么改都不影响已绑定的 Issue
# ══════════════════════════════════════════════════════════════════════

def test_gate_declaration_frozen_at_binding_time(engine: Engine):
    issue_id = engine.create("gated-flow")
    summary = gate_results.required_gates(engine.conn, issue_id)
    assert [g["gate_key"] for g in summary["gates"]] == [GATE]
    assert summary["bindings"][0]["source"] == "snapshot"

    # 模板换版：Gate 集合被换掉
    _write_skill(engine.skills, "gated-flow", GATED_SKILL_V2)
    after_edit = gate_results.required_gates(engine.conn, issue_id)
    assert [g["gate_key"] for g in after_edit["gates"]] == [GATE]
    assert after_edit["missing"] == [GATE], "新版声明的 Gate 不该出现"

    # 模板干脆删掉：仍然按绑定时的声明判
    (engine.skills / "gated-flow" / "SKILL.md").unlink()
    after_delete = gate_results.required_gates(engine.conn, issue_id)
    assert [g["gate_key"] for g in after_delete["gates"]] == [GATE]
    assert after_delete["unresolved"] == []

    task = engine.ready_to_resolve(issue_id)
    with pytest.raises(flow_db.ResolutionBlocked) as missing:
        engine.resolve(issue_id)
    assert missing.value.code == gate_results.CODE_INTEGRATION_GATE_REQUIRED

    engine.decide(issue_id, decision="pass")
    engine.conn.execute("UPDATE flow_tasks SET status = 'resolved' WHERE id = ?", (task,))
    engine.conn.commit()
    engine.resolve(issue_id)
    assert engine.status(issue_id) == "resolved"


# ══════════════════════════════════════════════════════════════════════
# 二、判不出来 ⇒ 阻断（模板缺失 / 解析失败 / 版本不可反查）
# ══════════════════════════════════════════════════════════════════════

@pytest.mark.parametrize(
    ("flow", "reason"),
    [("ghost-flow", "missing"), ("broken-flow", "unparsable")],
)
def test_unresolvable_template_fails_closed(engine: Engine, flow: str, reason: str):
    issue_id = engine.create(flow)
    engine.ready_to_resolve(issue_id)

    summary = gate_results.required_gates(engine.conn, issue_id)
    assert summary["gate_mode"] == gate_results.GATE_MODE_NONE
    assert summary["gates"] == []
    assert [item["reason"] for item in summary["unresolved"]] == [reason]

    projection = gate_results.resolution_projection(engine.conn, issue_id)
    assert projection["ready"] is False

    with pytest.raises(flow_db.ResolutionBlocked) as blocked:
        engine.resolve(issue_id)
    assert blocked.value.code == gate_results.CODE_GATE_UNRESOLVED
    assert engine.status(issue_id) != "resolved"


def test_presnapshot_binding_resolves_by_digest_and_fails_on_drift(engine: Engine):
    issue_id = engine.create("gated-flow")
    # 模拟「写了版本摘要、但还没有声明快照列」的行
    engine.conn.execute("UPDATE issue_flow_bindings SET flow_gates_json = ''")
    engine.conn.commit()

    same = gate_results.required_gates(engine.conn, issue_id)
    assert same["bindings"][0]["source"] == "digest"
    assert [g["gate_key"] for g in same["gates"]] == [GATE]

    engine.ready_to_resolve(issue_id)
    # 模板改过 ⇒ 摘要对不上 ⇒ 那一版反查不到，阻断
    _write_skill(engine.skills, "gated-flow", GATED_SKILL_V2)
    drift = gate_results.required_gates(engine.conn, issue_id)
    assert [item["reason"] for item in drift["unresolved"]] == ["digest_mismatch"]

    with pytest.raises(flow_db.ResolutionBlocked) as blocked:
        engine.resolve(issue_id)
    assert blocked.value.code == gate_results.CODE_GATE_UNRESOLVED


# ══════════════════════════════════════════════════════════════════════
# 三、已停用绑定 / 无版本老行
# ══════════════════════════════════════════════════════════════════════

def test_superseded_binding_conclusions_do_not_affect_current_issue(engine: Engine):
    issue_id = engine.create("gated-flow")
    task = engine.ready_to_resolve(issue_id)
    engine.decide(issue_id, decision="rework", targets=[task])
    assert engine.status(issue_id) == "in_progress"

    # 换主 Flow：旧行停用，新行按新模板固定
    engine.conn.execute(
        "UPDATE issue_flow_bindings SET state = 'superseded', superseded_at_ms = 1"
        " WHERE issue_id = ?",
        (issue_id,),
    )
    engine.conn.commit()
    flow_db.record_flow_binding(
        issue_id, "plain-flow", bound_by="test", binding_role="primary"
    )

    summary = gate_results.required_gates(engine.conn, issue_id)
    assert summary["gate_mode"] == gate_results.GATE_MODE_NONE
    assert summary["gates"] == []
    assert summary["failed"] == [], "已停用绑定的 rework 结论不参与"

    engine.conn.execute("UPDATE flow_tasks SET status = 'resolved' WHERE id = ?", (task,))
    engine.conn.commit()
    engine.resolve(issue_id)
    assert engine.status(issue_id) == "resolved"


def test_unversioned_binding_is_marked_and_never_backfilled_from_disk(engine: Engine):
    issue_id = engine.create("plain-flow")
    engine.conn.execute(
        "UPDATE issue_flow_bindings SET flow_version = '', flow_digest = '',"
        " flow_gates_json = '', origin = 'legacy' WHERE issue_id = ?",
        (issue_id,),
    )
    engine.conn.commit()

    summary = gate_results.required_gates(engine.conn, issue_id)
    assert summary["gate_mode"] == gate_results.GATE_MODE_NONE
    assert summary["gates"] == [], "不拿今天的模板回填历史绑定"
    assert [item["binding_id"] for item in summary["unversioned"]] == [
        engine.binding_id(issue_id)
    ]

    engine.ready_to_resolve(issue_id)
    engine.resolve(issue_id)
    assert engine.status(issue_id) == "resolved"


def test_active_binding_decisions_still_count_without_declaration(engine: Engine):
    issue_id = engine.create("plain-flow")
    task = engine.ready_to_resolve(issue_id)
    # 无版本老行：有结论就算已知 Gate（结论是事实，不因声明缺失而被丢掉）
    engine.conn.execute(
        "UPDATE issue_flow_bindings SET flow_version = '', flow_digest = '',"
        " flow_gates_json = '', origin = 'legacy' WHERE issue_id = ?",
        (issue_id,),
    )
    engine.conn.commit()
    engine.decide(issue_id, decision="rework", targets=[task])

    summary = gate_results.required_gates(engine.conn, issue_id)
    assert summary["gate_mode"] == gate_results.GATE_MODE_REQUIRED
    assert summary["failed"] == [GATE]

    engine.conn.execute("UPDATE flow_tasks SET status = 'resolved' WHERE id = ?", (task,))
    engine.conn.commit()
    with pytest.raises(flow_db.ResolutionBlocked) as failed:
        engine.resolve(issue_id)
    assert failed.value.code == gate_results.CODE_INTEGRATION_GATE_FAILED


# ══════════════════════════════════════════════════════════════════════
# 四、同一 binding + gate_key 取最新有效结论（只追加）
# ══════════════════════════════════════════════════════════════════════

def test_latest_decision_per_binding_and_gate_wins(engine: Engine):
    issue_id = engine.create("gated-flow")
    task = engine.ready_to_resolve(issue_id)

    engine.decide(issue_id, decision="pass")
    engine.resolve(issue_id)
    assert engine.status(issue_id) == "resolved"
    flow_db.update_story_status(issue_id, "in_progress")

    engine.decide(issue_id, decision="rework", targets=[task])
    engine.conn.execute("UPDATE flow_tasks SET status = 'resolved' WHERE id = ?", (task,))
    engine.conn.commit()
    with pytest.raises(flow_db.ResolutionBlocked) as failed:
        engine.resolve(issue_id)
    assert failed.value.code == gate_results.CODE_INTEGRATION_GATE_FAILED

    engine.decide(issue_id, decision="pass")
    engine.resolve(issue_id)
    assert engine.status(issue_id) == "resolved"
    rows = engine.conn.execute(
        "SELECT decision FROM flow_gate_results WHERE issue_id = ? ORDER BY rowid",
        (issue_id,),
    ).fetchall()
    assert [row["decision"] for row in rows] == ["pass", "rework", "pass"], "历史不被覆盖"
