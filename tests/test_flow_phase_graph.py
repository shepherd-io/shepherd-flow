"""036 · 阶段 3：阶段图 / 任务依赖 / 阶段状态推导。

覆盖卡片验收项：

1. **并行** —— 两个并行阶段在同一前置完成后可同时开始
2. **汇合** —— 汇合阶段等齐所有入边才解锁
3. **环** —— ``depends_on`` 成环被拒；``rework`` 边允许有环，且不参与初始解锁
4. **返工** —— 只让目标任务 ``reopen``、下游重新阻塞，**不改 Issue 状态**
5. **任务依赖** —— 未满足时 ``blocked`` 为真 / ``claim`` 被拒；满足后自动可执行
6. **旧库兼容** —— 没有边表的 Issue 仍按 ``sequence`` 顺序推导

机器约束：本文件是**定向**测试 —— 不跑全量、不起 gateway。
"""

from __future__ import annotations

import json
import sqlite3

import _flow_foundation_db as fx
import pytest
from _api_world import World

from shepherd.flow import commands, phase_graph, subjects
from shepherd.flow import db as flow_db

PRJ = "prj-1"
OWNER = "human-h1"


# ══════════════════════════════════════════════════════════════════════
# 一、引擎层：边 / 推导 / 返工（真 schema + 真命令服务）
# ══════════════════════════════════════════════════════════════════════


@pytest.fixture()
def engine(tmp_path, monkeypatch):
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(tmp_path / "absent-identity.db"))
    path = tmp_path / "flow-graph.db"
    conn = fx.make_db(path)
    fx.add_project(conn, PRJ)
    fx.add_account(conn, "agent-a", owner_uid=OWNER)
    fx.bind_agent("agent-a", OWNER)  # #28 P1 · 归属绑定（版本 1）
    fx.add_account(conn, OWNER, kind="human")
    fx.add_member(conn, "agent-a", "developer")
    fx.add_member(conn, OWNER, "owner")
    yield Engine(conn, str(path))
    conn.close()


class Engine:
    def __init__(self, conn: sqlite3.Connection, path: str) -> None:
        self.conn = conn
        self.path = path
        self.cred = subjects.Credential(
            "agent-a", key_label="k-a", authz_revision=1, owner_uid=OWNER
        )

    # ── 造数据 ──────────────────────────────────────────
    def create(self, phases: list[dict] | None = None, *, flow: str = "") -> dict:
        result = commands.create_issue(
            self.cred,
            project_id=PRJ,
            title="阶段图",
            content="c",
            flow=flow,
            phases=phases,
        )
        assert result.ok, result.to_dict()
        return result.data

    def create_rejected(self, phases: list[dict], *, flow: str = "") -> commands.CommandResult:
        return commands.create_issue(
            self.cred,
            project_id=PRJ,
            title="坏图",
            content="c",
            flow=flow,
            phases=phases,
        )

    def statuses(self, issue_id: str) -> dict[str, str]:
        return {
            str(row["title"]): str(row["status"])
            for row in self.conn.execute(
                "SELECT title, status FROM flow_phases WHERE issue_id = ? ORDER BY sequence",
                (issue_id,),
            ).fetchall()
        }

    def finish_task(self, task_id: str) -> None:
        self.conn.execute(
            "UPDATE flow_tasks SET status = 'done' WHERE id = ?", (task_id,)
        )
        self.conn.commit()

    def phase_id(self, issue_id: str, title: str) -> str:
        row = self.conn.execute(
            "SELECT id FROM flow_phases WHERE issue_id = ? AND title = ?",
            (issue_id, title),
        ).fetchone()
        assert row is not None
        return str(row["id"])

    def task_id(self, issue_id: str, title: str) -> str:
        row = self.conn.execute(
            "SELECT id FROM flow_tasks WHERE issue_id = ? AND title = ?",
            (issue_id, title),
        ).fetchone()
        assert row is not None
        return str(row["id"])


def _diamond() -> list[dict]:
    """root → (A ∥ B) → join 的经典菱形。"""
    return [
        {"key": "root", "title": "root", "tasks": [{"title": "root-t"}]},
        {
            "key": "a",
            "title": "A",
            "parallel_group": "g1",
            "depends_on": ["root"],
            "tasks": [{"title": "a-t"}],
        },
        {
            "key": "b",
            "title": "B",
            "parallel_group": "g1",
            "depends_on": "root",  # 单值也接受
            "tasks": [{"title": "b-t"}],
        },
        {
            "key": "join",
            "title": "J",
            "depends_on": ["a", "b"],
            "join_policy": "all",
            "tasks": [{"title": "join-t"}],
        },
    ]


def test_create_issue_persists_phase_edges_and_metadata(engine: Engine):
    data = engine.create(_diamond())
    issue_id = data["issue_id"]

    edges = flow_db.get_phase_edges(issue_id)
    kinds = {edge["edge_kind"] for edge in edges}
    assert kinds == {"depends_on"}
    pairs = {(edge["from_phase_id"], edge["to_phase_id"]) for edge in edges}
    root = engine.phase_id(issue_id, "root")
    a = engine.phase_id(issue_id, "A")
    b = engine.phase_id(issue_id, "B")
    j = engine.phase_id(issue_id, "J")
    assert pairs == {(root, a), (root, b), (a, j), (b, j)}

    # 返回体如实给出依赖与并行批次（调用方不必再查一遍边表）
    phases = {phase["title"]: phase for phase in data["phases"]}
    assert phases["A"]["depends_on"] == [root]
    assert phases["A"]["parallel_group"] == "g1"
    assert phases["J"]["join_policy"] == "all"
    assert sorted(phases["J"]["depends_on"]) == sorted([a, b])
    # 阶段 1 的 metadata 也落库了（不是只在返回体里）
    row = engine.conn.execute(
        "SELECT parallel_group, join_policy FROM flow_phases WHERE id = ?", (a,)
    ).fetchone()
    assert (row["parallel_group"], row["join_policy"]) == ("g1", "all")


def test_parallel_phases_unlock_together_then_join_waits(engine: Engine):
    data = engine.create(_diamond())
    issue_id = data["issue_id"]
    root_t = engine.task_id(issue_id, "root-t")

    engine.finish_task(root_t)
    flow_db.refresh_phase_statuses(issue_id)
    # root 完成 ⇒ A / B **同时**解锁（并行），汇合阶段仍锁着
    assert engine.statuses(issue_id) == {
        "root": "done",
        "A": "in_progress",
        "B": "in_progress",
        "J": "open",
    }

    engine.finish_task(engine.task_id(issue_id, "a-t"))
    flow_db.refresh_phase_statuses(issue_id)
    assert engine.statuses(issue_id)["J"] == "open", "只有一个入边完成，汇合不该解锁"

    engine.finish_task(engine.task_id(issue_id, "b-t"))
    flow_db.refresh_phase_statuses(issue_id)
    assert engine.statuses(issue_id) == {
        "root": "done",
        "A": "done",
        "B": "done",
        "J": "in_progress",
    }


def test_depends_on_cycle_rejected_and_rework_cycle_allowed(engine: Engine):
    data = engine.create(_diamond())
    issue_id = data["issue_id"]
    root = engine.phase_id(issue_id, "root")
    a = engine.phase_id(issue_id, "A")
    j = engine.phase_id(issue_id, "J")

    with pytest.raises(flow_db.FlowPhaseGraphError) as excinfo:
        flow_db.record_phase_edge(issue_id, j, root)  # J → root 与既有序成环
    assert excinfo.value.code == phase_graph.CODE_EDGE_CYCLE

    with pytest.raises(flow_db.FlowPhaseGraphError) as excinfo:
        flow_db.record_phase_edge(issue_id, a, a)  # 自环同样不是偏序
    assert excinfo.value.code == phase_graph.CODE_EDGE_CYCLE

    # rework 允许成环（A 已经是 J 的前置，J → A 的返工边照样能写）
    edge = flow_db.record_phase_edge(issue_id, j, a, edge_kind="rework")
    assert edge["edge_kind"] == "rework"

    # 且 rework 边**不参与初始解锁**：root 完成后 A 依然按 depends_on 解锁，
    # 而 A 的入边里只有 root 被算作前置。
    deps = flow_db.phase_graph.dependency_map(engine.conn, issue_id)
    assert deps[a] == [root]
    engine.finish_task(engine.task_id(issue_id, "root-t"))
    flow_db.refresh_phase_statuses(issue_id)
    assert engine.statuses(issue_id)["A"] == "in_progress"


def test_rework_reopens_target_and_relocks_downstream_only(engine: Engine):
    data = engine.create(_diamond())
    issue_id = data["issue_id"]
    for title in ("root-t", "a-t", "b-t"):
        engine.finish_task(engine.task_id(issue_id, title))
    flow_db.refresh_phase_statuses(issue_id)
    assert engine.statuses(issue_id)["J"] == "in_progress"

    issue_before = engine.conn.execute(
        "SELECT status FROM issues WHERE id = ?", (issue_id,)
    ).fetchone()["status"]
    joined = engine.phase_id(issue_id, "J")
    a_task = engine.task_id(issue_id, "a-t")

    result = flow_db.apply_phase_rework(issue_id, [a_task], source_phase_id=joined)

    # 只重开目标任务；下游（汇合阶段）重新阻塞；Issue 状态**没动**
    assert result["reopened_tasks"] == [a_task]
    assert engine.statuses(issue_id) == {
        "root": "done",
        "A": "in_progress",
        "B": "done",
        "J": "open",
    }
    task_row = engine.conn.execute(
        "SELECT status FROM flow_tasks WHERE id = ?", (a_task,)
    ).fetchone()
    assert task_row["status"] == "open"
    assert engine.conn.execute(
        "SELECT status FROM issues WHERE id = ?", (issue_id,)
    ).fetchone()["status"] == issue_before
    # 返工边落库（历史事实），方向 from=返工目标 → to=发起处
    rework = [edge for edge in flow_db.get_phase_edges(issue_id) if edge["edge_kind"] == "rework"]
    assert [(edge["from_phase_id"], edge["to_phase_id"]) for edge in rework] == [
        (engine.phase_id(issue_id, "A"), joined)
    ]


def test_legacy_issues_without_edges_still_follow_sequence(engine: Engine):
    """没有边表的 Issue（老库形态）继续按 sequence 顺序解锁。"""
    data = engine.create(
        [
            {"title": "第一步", "tasks": [{"title": "p1-t"}]},
            {"title": "第二步", "tasks": [{"title": "p2-t"}]},
            {"title": "第三步", "tasks": [{"title": "p3-t"}]},
        ]
    )
    issue_id = data["issue_id"]
    assert flow_db.get_phase_edges(issue_id) == []
    assert flow_db.phase_graph.dependency_map(engine.conn, issue_id) == {}

    engine.finish_task(engine.task_id(issue_id, "p1-t"))
    flow_db.refresh_phase_statuses(issue_id)
    assert engine.statuses(issue_id) == {
        "第一步": "done",
        "第二步": "in_progress",
        "第三步": "open",
    }


def test_awaiting_approval_phase_is_never_derived(engine: Engine):
    """审批态原样保留，且不解锁下游（B 类审批的持久态）。"""
    data = engine.create(_diamond())
    issue_id = data["issue_id"]
    a = engine.phase_id(issue_id, "A")
    engine.finish_task(engine.task_id(issue_id, "root-t"))
    engine.conn.execute("UPDATE flow_phases SET status = 'awaiting_approval' WHERE id = ?", (a,))
    engine.conn.commit()
    flow_db.refresh_phase_statuses(issue_id)
    assert engine.statuses(issue_id)["A"] == "awaiting_approval"


def test_create_issue_rejects_broken_graph(engine: Engine):
    bad_ref = engine.create_rejected(
        [{"title": "A", "depends_on": ["nope"], "tasks": [{"title": "x"}]}]
    )
    assert bad_ref.ok is False
    assert bad_ref.code == "invalid_argument"

    cycle = engine.create_rejected(
        [
            {"key": "a", "title": "A", "depends_on": ["b"], "tasks": [{"title": "x"}]},
            {"key": "b", "title": "B", "depends_on": ["a"], "tasks": [{"title": "y"}]},
        ]
    )
    assert cycle.ok is False and cycle.code == "invalid_argument"

    bad_join = engine.create_rejected(
        [{"title": "A", "join_policy": "any", "tasks": [{"title": "x"}]}]
    )
    assert bad_join.ok is False

    # 拒绝就一笔都不写：没有半个 Issue / 半个阶段树
    assert engine.conn.execute("SELECT COUNT(*) FROM issues").fetchone()[0] == 0
    assert engine.conn.execute("SELECT COUNT(*) FROM flow_phases").fetchone()[0] == 0


def test_task_dependency_blocks_claim_until_done(engine: Engine):
    data = engine.create(
        [
            {
                "title": "phase",
                "tasks": [
                    {"key": "first", "title": "first-t", "assignee": "agent-a"},
                    {
                        "key": "second",
                        "title": "second-t",
                        "assignee": "agent-a",
                        "depends_on": ["first"],
                    },
                ],
            }
        ]
    )
    issue_id = data["issue_id"]
    first = engine.task_id(issue_id, "first-t")
    second = engine.task_id(issue_id, "second-t")

    deps = engine.conn.execute(
        "SELECT task_id, depends_on FROM task_dependencies"
    ).fetchall()
    assert [(row["task_id"], row["depends_on"]) for row in deps] == [(second, first)]

    blocked = commands.claim(engine.cred, task_id=second, lease_seconds=60)
    assert blocked.ok is False
    assert blocked.code == "dependency_unmet"

    engine.finish_task(first)
    allowed = commands.claim(engine.cred, task_id=second, lease_seconds=60)
    assert allowed.ok, allowed.to_dict()


# ══════════════════════════════════════════════════════════════════════
# 二、读模型：phase_edges / depends_on / blocked（派生，不新增状态）
# ══════════════════════════════════════════════════════════════════════


@pytest.fixture()
def world(tmp_path, monkeypatch):
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(tmp_path / "absent-identity.db"))
    w = World(tmp_path)
    w.add_project(PRJ)
    w.add_member("uid-r", "developer", project_id=PRJ)
    try:
        yield w
    finally:
        w.close()


def _get(world: World, target: str) -> dict:
    token = world.mint("uid-r", label="reader")
    world.add_account("uid-r", owner_uid="owner-r")
    response = world.app.handle(
        "GET", target, {"Authorization": f"Bearer {token}"}, b""
    )
    assert response.status == 200, response.payload
    return response.payload


def test_read_model_exposes_graph_and_derived_blocked(world: World):
    issue_id = world.add_story("story-g", PRJ)
    world.add_flow_binding(issue_id, "coding-flow")
    for phase_id, sequence in (("ph-1", 1), ("ph-2", 2), ("ph-3", 3)):
        world.add_phase(phase_id, issue_id, title=phase_id, sequence=sequence)
    world.add_task("t-1", phase_id="ph-1", story_id=issue_id, status="done")
    world.add_task("t-2", phase_id="ph-2", story_id=issue_id)
    world.add_task("t-3", phase_id="ph-3", story_id=issue_id)
    with world.writer() as conn:
        conn.execute("UPDATE flow_phases SET status = 'done' WHERE id = 'ph-1'")
        conn.execute("UPDATE flow_phases SET status = 'in_progress' WHERE id = 'ph-2'")
        conn.execute(
            "INSERT INTO task_dependencies (task_id, depends_on, created_at_ms)"
            " VALUES ('t-3', 't-2', 1700000000000)"
        )
        conn.commit()
    flow_db.record_phase_edge(issue_id, "ph-1", "ph-2")
    flow_db.record_phase_edge(issue_id, "ph-2", "ph-3")
    flow_db.record_phase_edge(issue_id, "ph-3", "ph-2", edge_kind="rework")

    payload = _get(world, f"/v1/issues/{issue_id}")

    phases = {phase["id"]: phase for phase in payload["phases"]}
    assert phases["ph-2"]["depends_on"] == ["ph-1"]
    assert phases["ph-2"]["blocked"] is False  # 前置已完成
    assert phases["ph-3"]["blocked"] is True
    assert phases["ph-3"]["blocked_by"] == ["ph-2"]
    assert phases["ph-1"]["blocked"] is False

    tasks = {task["id"]: task for task in payload["tasks"]}
    assert tasks["t-3"]["blocked"] is True
    assert tasks["t-3"]["blocked_by"] == ["t-2"]
    assert tasks["t-2"]["blocked"] is False

    kinds = sorted(edge["edge_kind"] for edge in payload["phase_edges"])
    assert kinds == ["depends_on", "depends_on", "rework"]


def test_http_create_issue_with_parallel_and_join_graph(world: World):
    """HTTP 入口：一次建出菱形图，返回体与读面都带依赖 / blocked。"""
    token = world.mint("uid-r", label="reporter")
    world.add_account("uid-r", owner_uid="owner-r")
    body = {
        "title": "并行阶段",
        "phases": [
            {"key": "root", "title": "root", "tasks": [{"title": "root-t"}]},
            {"key": "a", "title": "A", "depends_on": ["root"], "tasks": [{"title": "a-t"}]},
            {"key": "b", "title": "B", "depends_on": ["root"], "tasks": [{"title": "b-t"}]},
            {
                "key": "join",
                "title": "J",
                "depends_on": ["a", "b"],
                "join_policy": "all",
                "tasks": [{"title": "join-t"}],
            },
        ],
    }
    created = world.app.handle(
        "POST",
        f"/v1/projects/{PRJ}/issues",
        {"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        json.dumps(body, ensure_ascii=False).encode(),
    )
    assert created.status == 201, created.payload
    phases = {phase["title"]: phase for phase in created.payload["phases"]}
    assert set(phases["A"]["depends_on"]) == {phases["root"]["id"]}
    assert sorted(phases["J"]["depends_on"]) == sorted([phases["A"]["id"], phases["B"]["id"]])

    detail = _get(world, f"/v1/issues/{created.payload['issue_id']}")
    blocked = {phase["title"]: phase["blocked"] for phase in detail["phases"]}
    assert blocked["A"] is True and blocked["J"] is True
    assert len(detail["phase_edges"]) == 4

    bad = world.app.handle(
        "POST",
        f"/v1/projects/{PRJ}/issues",
        {"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        json.dumps(
            {
                "title": "成环",
                "phases": [
                    {"key": "x", "title": "X", "depends_on": ["y"], "tasks": [{"title": "x-t"}]},
                    {"key": "y", "title": "Y", "depends_on": ["x"], "tasks": [{"title": "y-t"}]},
                ],
            },
            ensure_ascii=False,
        ).encode(),
    )
    assert bad.status == 400, bad.payload
    assert bad.payload["code"] == "invalid_argument"


def test_read_model_legacy_without_edge_table_has_empty_graph(world: World, monkeypatch):
    """没有边表的老库：读面照旧，不伪造边、不把阶段判成 blocked。"""
    issue_id = world.add_story("story-legacy", PRJ)
    world.add_phase("ph-1", issue_id, title="P1", sequence=1, status="done")
    world.add_phase("ph-2", issue_id, title="P2", sequence=2, status="in_progress")
    world.add_task("t-1", phase_id="ph-1", story_id=issue_id, status="done")

    # 只摘「阶段图这张表」的存在性（不要动 guard.has_table：鉴权也走它）
    monkeypatch.setattr(phase_graph, "has_edge_table", lambda conn: False)
    payload = _get(world, f"/v1/issues/{issue_id}")
    assert payload["phases"][1]["depends_on"] == []
    assert payload["phases"][1]["blocked"] is False
    assert payload["phase_edges"] == []
    json.dumps(payload)  # 读模型必须可序列化（接口层直接回 JSON）
