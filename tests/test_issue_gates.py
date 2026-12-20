"""054（0.4.0）· Issue 级 Review / QA 顺序门禁。

真源：``docs/design/work-item-status-and-roles.md`` §2.2 / §3.2.1 / §3.5 / §8.7。

覆盖口径（每条都是真实调用，不是文档）：

1. **默认关（两道门禁都不生效）** ⇒ 既有 ``resolved -> confirm -> done`` 一字不变。
2. **顺序不可跳过**：Review 生效时在 ``resolved`` 直接判 QA ⇒ ``review_not_passed``；
   两道都生效时 ``reviewed`` 上不能完成确认（``invalid_transition``）。
3. **判定人槽位**：缺槽位 ⇒ ``reviewer_uid_required`` / ``qa_uid_required``；
   越权 ⇒ ``not_reviewer`` / ``not_qa``；自评 ⇒ ``self_review`` / ``self_qa``。
4. **rework 打回**：落点 ``in_progress`` + ``reopen_count + 1`` ⇒ 交付快照前进 ⇒
   旧快照上的 ``pass`` 不再参与判定（行还在，只不再算）。
5. **结论只追加**：库层触发器拒 UPDATE / DELETE。
6. **追加 Task 自动重开**：``reviewed`` / ``accepted`` 上 ``append_task`` 同样回
   ``in_progress`` 且快照前进。

全部用临时库，不碰生产 ``flow.db``。
"""

from __future__ import annotations

import sqlite3
import uuid

import _flow_foundation_db as fx
import pytest

from shepherd.flow import commands, completion
from shepherd.flow import issue_gates as ig
from shepherd.flow import lifecycle_actions as la
from shepherd.flow import subjects

PRJ = "prj-gate"
HUMAN = "human-owner"
HUMAN2 = "human-other"
DEV = "agent-dev"
DEV_SIBLING = "agent-dev-sibling"
REVIEWER = "agent-reviewer"
QA = "agent-qa"

_OWNER_OF = {DEV: HUMAN, DEV_SIBLING: HUMAN, REVIEWER: HUMAN2, QA: HUMAN2}


class Env:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn

    def issue(
        self,
        *,
        status: str = "resolved",
        assignee: str = DEV,
        reviewer: str = "",
        qa: str = "",
        review_policy: str = "inherit",
        qa_policy: str = "inherit",
    ) -> str:
        iid = f"issue-{uuid.uuid4().hex[:8]}"
        self.conn.execute(
            "INSERT INTO issues (id, title, status, assignee, owner, project_id,"
            " completion_policy, verifier_uid, review_policy, qa_policy,"
            " reviewer_uid, qa_uid, revision)"
            " VALUES (?, 'g', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0)",
            (
                iid,
                status,
                assignee,
                HUMAN,
                PRJ,
                la.lifecycle_policy.COMPLETION_POLICY_INDEPENDENT,
                QA,
                review_policy,
                qa_policy,
                reviewer,
                qa,
            ),
        )
        self.conn.commit()
        return iid

    def row(self, issue_id: str) -> sqlite3.Row:
        row = self.conn.execute("SELECT * FROM issues WHERE id = ?", (issue_id,)).fetchone()
        assert row is not None, issue_id
        return row

    def status(self, issue_id: str) -> str:
        return str(self.row(issue_id)["status"])

    def reopen_count(self, issue_id: str) -> int:
        return int(self.row(issue_id)["reopen_count"] or 0)


def _cred(uid: str) -> subjects.Credential:
    return subjects.Credential(uid, key_label=f"k-{uid}", authz_revision=1, owner_uid=_OWNER_OF.get(uid, ""))


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(tmp_path / "absent-identity.db"))
    path = tmp_path / "flow-gates.db"
    conn = fx.make_db(path)
    fx.add_project(conn, PRJ)
    fx.add_account(conn, DEV, owner_uid=HUMAN)
    fx.add_account(conn, DEV_SIBLING, owner_uid=HUMAN)
    fx.add_account(conn, REVIEWER, owner_uid=HUMAN2)
    fx.add_account(conn, QA, owner_uid=HUMAN2)
    fx.add_account(conn, HUMAN, kind="human")
    fx.add_account(conn, HUMAN2, kind="human")
    fx.bind_agent(DEV, HUMAN)
    fx.bind_agent(DEV_SIBLING, HUMAN)
    fx.bind_agent(REVIEWER, HUMAN2)
    fx.bind_agent(QA, HUMAN2)
    for uid, role in (
        (DEV, "developer"),
        (DEV_SIBLING, "developer"),
        (REVIEWER, "maintainer"),
        (QA, "maintainer"),
        (HUMAN, "owner"),
        (HUMAN2, "owner"),
    ):
        fx.add_member(conn, uid, role, project_id=PRJ)
    yield Env(conn)
    conn.close()


def _decide(env: Env, issue_id: str, gate: str, decision: str, actor: str, **kw):
    return la.gate_decision(
        env.conn,
        issue_id,
        gate_key=gate,
        decision=decision,
        actor_uid=actor,
        actor_owner_uid=_OWNER_OF.get(actor, ""),
        actor_kind="agent",
        **kw,
    )


# ── ① 默认关：既有行为一字不变 ────────────────────────────────────────────


def test_default_gates_off_keeps_resolved_to_done(env: Env):
    iid = env.issue(status="resolved")
    plan = ig.gate_plan(env.conn, env.row(iid))
    assert plan["review"]["required"] is False and plan["qa"]["required"] is False

    data = la.confirm_done(
        env.conn,
        iid,
        actor_uid=QA,
        actor_owner_uid=_OWNER_OF[QA],
        actor_kind="agent",
        evidence={"cmd": "pytest"},
    )
    assert data["status"] == "done"
    assert env.status(iid) == "done"


# ── ② 顺序门禁：resolved → reviewed → accepted → done ─────────────────────


def test_full_chain_review_then_qa_then_confirm(env: Env):
    iid = env.issue(
        status="resolved",
        reviewer=REVIEWER,
        qa=QA,
        review_policy="require",
        qa_policy="require",
    )

    reviewed = _decide(env, iid, "review", "pass", REVIEWER, evidence={"diff": "abc"})
    assert reviewed["status"] == "reviewed" and env.status(iid) == "reviewed"

    accepted = _decide(env, iid, "qa", "pass", QA)
    assert accepted["status"] == "accepted" and env.status(iid) == "accepted"

    done = la.confirm_done(
        env.conn,
        iid,
        actor_uid=QA,
        actor_owner_uid=_OWNER_OF[QA],
        actor_kind="agent",
        evidence={"ok": True},
    )
    assert done["status"] == "done"
    # 两道门禁的结论都在库里，且都绑在当前快照上
    results = ig.results_for(env.conn, iid)
    assert {r["gate_key"] for r in results} == {"review", "qa"}
    assert {r["snapshot_ref"] for r in results} == {"cycle:0"}


def test_review_required_blocks_confirm_until_qa_passes(env: Env):
    iid = env.issue(status="reviewed", reviewer=REVIEWER, qa=QA, review_policy="require", qa_policy="require")
    with pytest.raises(la.LifecycleError) as exc:
        la.confirm_done(
            env.conn,
            iid,
            actor_uid=QA,
            actor_owner_uid=_OWNER_OF[QA],
            actor_kind="agent",
        )
    assert exc.value.code == la.CODE_INVALID_TRANSITION
    assert env.status(iid) == "reviewed"


def test_qa_cannot_skip_pending_review(env: Env):
    iid = env.issue(status="resolved", reviewer=REVIEWER, qa=QA, review_policy="require", qa_policy="require")
    with pytest.raises(la.LifecycleError) as exc:
        _decide(env, iid, "qa", "pass", QA)
    assert exc.value.code == ig.CODE_REVIEW_NOT_PASSED
    assert env.status(iid) == "resolved"


# ── ③ 判定人槽位 / 越权 / 自评 ────────────────────────────────────────────


def test_missing_decider_slots_block_resolved(env: Env):
    iid = env.issue(status="in_progress", review_policy="require", qa_policy="require")
    with pytest.raises(ig.IssueGateError) as exc:
        ig.require_deciders(env.conn, env.row(iid))
    assert exc.value.code == ig.CODE_REVIEWER_UID_REQUIRED

    iid2 = env.issue(status="in_progress", reviewer=REVIEWER, review_policy="require", qa_policy="require")
    with pytest.raises(ig.IssueGateError) as exc2:
        ig.require_deciders(env.conn, env.row(iid2))
    assert exc2.value.code == ig.CODE_QA_UID_REQUIRED


def test_only_current_reviewer_can_decide(env: Env):
    iid = env.issue(status="resolved", reviewer=REVIEWER, review_policy="require")
    with pytest.raises(la.LifecycleError) as exc:
        _decide(env, iid, "review", "pass", QA)
    assert exc.value.code == la.CODE_NOT_REVIEWER
    assert env.status(iid) == "resolved"


def test_decider_must_be_independent_from_assignee(env: Env):
    # 经办人 DEV 与判定人 DEV_SIBLING 同属 HUMAN ⇒ 自评
    iid = env.issue(status="resolved", reviewer=DEV_SIBLING, review_policy="require")
    with pytest.raises(la.LifecycleError) as exc:
        _decide(env, iid, "review", "pass", DEV_SIBLING)
    assert exc.value.code == la.CODE_SELF_REVIEW

    iid2 = env.issue(status="resolved", qa=DEV_SIBLING, qa_policy="require")
    with pytest.raises(la.LifecycleError) as exc2:
        _decide(env, iid2, "qa", "pass", DEV_SIBLING)
    assert exc2.value.code == la.CODE_SELF_QA


# ── ④ rework：打回 + 快照前进 + 旧 pass 失效 ──────────────────────────────


def test_rework_requires_reason_and_advances_snapshot(env: Env):
    iid = env.issue(status="resolved", reviewer=REVIEWER, qa=QA, review_policy="require", qa_policy="require")
    with pytest.raises(la.LifecycleError) as exc:
        _decide(env, iid, "review", "rework", REVIEWER)
    assert exc.value.code == la.CODE_REASON_REQUIRED

    out = _decide(env, iid, "review", "rework", REVIEWER, reason="缺集成测试")
    assert out["status"] == "in_progress"
    assert env.status(iid) == "in_progress"
    assert env.reopen_count(iid) == 1
    assert out["snapshot_ref"] == "cycle:0"

    # 修复后重走：快照已前进，旧快照上的 rework 不影响新判定
    env.conn.execute("UPDATE issues SET status = 'resolved' WHERE id = ?", (iid,))
    env.conn.commit()
    assert ig.current_decision(env.conn, iid, "review", "cycle:0")["decision"] == "rework"
    assert ig.current_decision(env.conn, iid, "review", "cycle:1") is None


def test_old_snapshot_pass_does_not_count_after_rework(env: Env):
    iid = env.issue(status="resolved", reviewer=REVIEWER, qa=QA, review_policy="require", qa_policy="require")
    _decide(env, iid, "review", "pass", REVIEWER)
    _decide(env, iid, "qa", "rework", QA, reason="回归失败")
    assert env.reopen_count(iid) == 1
    # 行还在（只追加），但新快照上 review 的 pass 不算 ⇒ 再进 resolved 也不能直接 QA
    assert len(ig.results_for(env.conn, iid, "review")) == 1
    assert ig.current_decision(env.conn, iid, "review", "cycle:1") is None


# ── ⑤ 只追加：库层触发器 ──────────────────────────────────────────────────


def test_gate_results_are_append_only(env: Env):
    iid = env.issue(status="resolved", reviewer=REVIEWER, review_policy="require")
    _decide(env, iid, "review", "pass", REVIEWER)
    env.conn.commit()  # 上面的 rollback() 会把未提交的 INSERT 一并回滚
    with pytest.raises(sqlite3.DatabaseError):
        env.conn.execute("UPDATE issue_gate_results SET decision = 'rework' WHERE issue_id = ?", (iid,))
    env.conn.rollback()
    with pytest.raises(sqlite3.DatabaseError):
        env.conn.execute("DELETE FROM issue_gate_results WHERE issue_id = ?", (iid,))
    env.conn.rollback()


# ── ⑥ 只开 QA（Review 未生效）───────────────────────────────────────────


def test_qa_only_gate_accepts_from_resolved(env: Env):
    iid = env.issue(status="resolved", qa=QA, qa_policy="require")
    out = _decide(env, iid, "qa", "pass", QA)
    assert out["status"] == "accepted"
    done = la.confirm_done(
        env.conn,
        iid,
        actor_uid=QA,
        actor_owner_uid=_OWNER_OF[QA],
        actor_kind="agent",
    )
    assert done["status"] == "done"


# ── ⑦ append_task：reviewed / accepted 同样自动重开 ──────────────────────


def test_append_task_reopens_reviewed_and_invalidates_snapshot(env: Env):
    iid = env.issue(status="reviewed", reviewer=REVIEWER, qa=QA, review_policy="require", qa_policy="require")
    result = commands.append_task(
        _cred(REVIEWER),
        issue_id=iid,
        title="补一个任务",
        conn=env.conn,
    )
    assert result.ok, result.code
    assert env.status(iid) == "in_progress"
    assert env.reopen_count(iid) == 1


# ── ⑧ 完成确认前置态按有效门禁策略算 ────────────────────────────────────


def test_confirm_ready_statuses_follow_gate_plan(env: Env):
    off = env.issue(status="resolved")
    assert la._confirm_ready_statuses(env.conn, env.row(off)) == (la.STATUS_RESOLVED, la.STATUS_REVIEWED, la.STATUS_ACCEPTED)

    review_only = env.issue(status="resolved", reviewer=REVIEWER, review_policy="require")
    assert la._confirm_ready_statuses(env.conn, env.row(review_only)) == (la.STATUS_REVIEWED,)

    both = env.issue(status="resolved", reviewer=REVIEWER, qa=QA, review_policy="require", qa_policy="require")
    assert la._confirm_ready_statuses(env.conn, env.row(both)) == (la.STATUS_ACCEPTED,)


def test_completion_resolve_requires_deciders(env: Env):
    iid = env.issue(status="in_progress", review_policy="require")
    with pytest.raises(completion.CompletionError) as exc:
        completion.resolve_issue(iid, conn=env.conn)
    assert exc.value.code == ig.CODE_REVIEWER_UID_REQUIRED


# ── ⑨ #261 · Issue 级责任槽位写路径（创建 / PATCH）─────────────────────────


def test_create_issue_with_role_slots_by_maintainer(env: Env):
    result = commands.create_issue(
        _cred(REVIEWER),
        project_id=PRJ,
        title="带槽位建单",
        verifier_uid=QA,
        reviewer_uid=REVIEWER,
        qa_uid=QA,
        conn=env.conn,
    )
    assert result.ok, result.code
    iid = result.data["issue_id"]
    row = env.row(iid)
    assert row["verifier_uid"] == QA
    assert row["reviewer_uid"] == REVIEWER
    assert row["qa_uid"] == QA
    # 创建回执与落库一致
    assert result.data["verifier_uid"] == QA
    assert result.data["reviewer_uid"] == REVIEWER
    assert result.data["qa_uid"] == QA


def test_create_issue_role_slots_require_maintainer(env: Env):
    result = commands.create_issue(
        _cred(DEV),
        project_id=PRJ,
        title="developer 建单带槽位",
        verifier_uid=QA,
        conn=env.conn,
    )
    assert not result.ok
    assert result.code == subjects.CODE_FORBIDDEN_ROLE


def test_create_issue_role_slot_target_must_be_member(env: Env):
    fx.add_account(env.conn, "agent-outsider", owner_uid=HUMAN2)
    result = commands.create_issue(
        _cred(REVIEWER),
        project_id=PRJ,
        title="非成员目标",
        verifier_uid="agent-outsider",
        conn=env.conn,
    )
    assert not result.ok
    assert result.code == commands.CODE_INVALID_ARGUMENT


def test_update_issue_role_slots_set_and_clear(env: Env):
    iid = env.issue(status="in_progress")
    set_out = commands.update_issue(
        _cred(REVIEWER),
        issue_id=iid,
        verifier_uid=QA,
        reviewer_uid=REVIEWER,
        qa_uid=QA,
        conn=env.conn,
    )
    assert set_out.ok, set_out.code
    assert set_out.data["changed"] is True
    assert set_out.data["reviewer_uid"] == REVIEWER
    row = env.row(iid)
    assert row["verifier_uid"] == QA and row["reviewer_uid"] == REVIEWER and row["qa_uid"] == QA
    assert int(row["revision"]) == 1

    # 缺省 = 不改；空串 = 清空
    cleared = commands.update_issue(
        _cred(REVIEWER), issue_id=iid, qa_uid="", conn=env.conn
    )
    assert cleared.ok, cleared.code
    row = env.row(iid)
    assert row["qa_uid"] == ""
    assert row["reviewer_uid"] == REVIEWER and row["verifier_uid"] == QA
    assert int(row["revision"]) == 2


def test_update_issue_role_slots_require_maintainer(env: Env):
    iid = env.issue(status="in_progress", assignee=DEV)
    out = commands.update_issue(
        _cred(DEV), issue_id=iid, reviewer_uid=DEV, conn=env.conn
    )
    assert not out.ok
    assert out.code == subjects.CODE_FORBIDDEN_ROLE
    assert env.row(iid)["reviewer_uid"] == ""
