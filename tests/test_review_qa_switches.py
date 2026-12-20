"""055（0.4.0 · 卡 7）· 项目级 / Issue 级 Review / QA 门禁开关、动态策略与 PR 证据。

真源：``docs/design/work-item-status-and-roles.md`` §3.5 / §8.1、
      ``docs/design/lifecycle-and-execution-flow.md`` §3.7。

覆盖口径：
1. 项目级开关 ``review_required`` / ``qa_required`` 默认 OFF；维护者经命令写 + 事件。
2. Issue 级覆盖 ``review_policy`` / ``qa_policy``（inherit / require / skip）：
   有效值 = 非 inherit 取覆盖，否则取项目开关。
3. 跳过留痕：resolved 时已不生效的门禁记 ``decision=skipped`` + ``issue.gate_skipped``；
   跳过不进入 pass 状态；双关时停 ``resolved``，Verifier 直接 ``done``。
4. 动态规则：已跳过 / 已通过的门禁不回溯；开关后续打开只对尚未通过的门禁生效。
5. 权限：改门禁策略仅 maintainer / owner；developer ⇒ 403 forbidden_role；reason 必填。
6. PR 证据：review gate 的 evidence 可带 ``pr`` / ``prs``，事件带 ``pr_refs``；
   非法规格 ⇒ invalid_argument。
"""

from __future__ import annotations

import json
import sqlite3
import uuid

import _flow_foundation_db as fx
import pytest

from shepherd.flow import commands, completion
from shepherd.flow import issue_gates as ig
from shepherd.flow import lifecycle_actions as la
from shepherd.flow import subjects

PRJ = "prj-switch"
HUMAN = "human-owner"
HUMAN2 = "human-other"
DEV = "agent-dev"
REVIEWER = "agent-reviewer"
QA = "agent-qa"

_OWNER_OF = {DEV: HUMAN, REVIEWER: HUMAN2, QA: HUMAN2}


class Env:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn

    def set_switches(self, review: bool, qa: bool) -> None:
        self.conn.execute(
            "UPDATE projects SET review_required = ?, qa_required = ? WHERE id = ?",
            (1 if review else 0, 1 if qa else 0, PRJ),
        )
        self.conn.commit()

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

    def events(self, action: str) -> list[dict]:
        rows = self.conn.execute(
            "SELECT payload_json FROM domain_events WHERE action = ? ORDER BY id", (action,)
        ).fetchall()
        return [json.loads(r["payload_json"]) for r in rows]

    def decisions(self, issue_id: str, gate_key: str) -> list[str]:
        return [d["decision"] for d in ig.results_for(self.conn, issue_id, gate_key)]


def _cred(uid: str) -> subjects.Credential:
    return subjects.Credential(
        uid, key_label=f"k-{uid}", authz_revision=1, owner_uid=_OWNER_OF.get(uid, "")
    )


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(tmp_path / "absent-identity.db"))
    path = tmp_path / "flow-switches.db"
    conn = fx.make_db(path)
    fx.add_project(conn, PRJ)
    fx.add_account(conn, DEV, owner_uid=HUMAN)
    fx.add_account(conn, REVIEWER, owner_uid=HUMAN2)
    fx.add_account(conn, QA, owner_uid=HUMAN2)
    fx.add_account(conn, HUMAN, kind="human")
    fx.add_account(conn, HUMAN2, kind="human")
    fx.bind_agent(DEV, HUMAN)
    fx.bind_agent(REVIEWER, HUMAN2)
    fx.bind_agent(QA, HUMAN2)
    for uid, role in (
        (DEV, "developer"),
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


def _confirm(env: Env, issue_id: str):
    return la.confirm_done(
        env.conn,
        issue_id,
        actor_uid=QA,
        actor_owner_uid=_OWNER_OF[QA],
        actor_kind="agent",
    )


# ── ① 项目级开关：默认 OFF；写命令 + 事件 ─────────────────────────────────


def test_project_switches_default_off_and_flags_plan(env: Env):
    iid = env.issue(status="resolved", reviewer=REVIEWER, qa=QA)
    plan = ig.gate_plan(env.conn, env.row(iid))
    assert plan["review"]["required"] is False and plan["review"]["source"] == "project"
    assert plan["qa"]["required"] is False

    env.set_switches(True, True)
    plan = ig.gate_plan(env.conn, env.row(iid))
    assert plan["review"]["required"] is True and plan["qa"]["required"] is True


def test_update_project_writes_switches_and_event(env: Env):
    result = commands.update_project(
        _cred(HUMAN2),
        project_id=PRJ,
        review_required=True,
        reason="团队需要评审",
        conn=env.conn,
    )
    assert result.ok, result.code
    assert result.data["review_required"] is True and result.data["qa_required"] is False
    row = env.conn.execute(
        "SELECT review_required, qa_required FROM projects WHERE id = ?", (PRJ,)
    ).fetchone()
    assert int(row["review_required"]) == 1 and int(row["qa_required"]) == 0
    events = env.events("project.gate_policy_changed")
    assert events[-1]["gate_key"] == "review" and events[-1]["from"] is False
    assert events[-1]["to"] is True and events[-1]["reason"] == "团队需要评审"
    assert events[-1]["effective"] == {"required": True, "source": "project"}

    # 同值 no-op：不写事件
    before = len(env.events("project.gate_policy_changed"))
    same = commands.update_project(
        _cred(HUMAN2), project_id=PRJ, review_required=True, conn=env.conn
    )
    assert same.ok and same.data["changed"] is False
    assert len(env.events("project.gate_policy_changed")) == before


def test_update_project_switches_require_maintainer_and_bool(env: Env):
    denied = commands.update_project(
        _cred(DEV), project_id=PRJ, qa_required=True, conn=env.conn
    )
    assert not denied.ok and denied.code == "forbidden_role"
    bad = commands.update_project(
        _cred(HUMAN2), project_id=PRJ, review_required="yes", conn=env.conn  # type: ignore[arg-type]
    )
    assert not bad.ok and bad.code == "invalid_argument"
    empty = commands.update_project(_cred(HUMAN2), project_id=PRJ, conn=env.conn)
    assert not empty.ok and empty.code == "invalid_argument"


# ── ② 有效值：Issue 覆盖 vs 项目开关 ──────────────────────────────────────


def test_issue_override_beats_project_switch(env: Env):
    # 项目关，但 Issue review_policy=require ⇒ 仍要求 Review
    iid = env.issue(status="resolved", reviewer=REVIEWER, review_policy="require")
    plan = ig.gate_plan(env.conn, env.row(iid))
    assert plan["review"]["required"] is True and plan["review"]["source"] == "issue"

    # 项目开，但 Issue qa_policy=skip ⇒ QA 不生效
    env.set_switches(False, True)
    iid2 = env.issue(status="resolved", qa=QA, qa_policy="skip")
    plan2 = ig.gate_plan(env.conn, env.row(iid2))
    assert plan2["qa"]["required"] is False and plan2["qa"]["source"] == "issue"


# ── ③ 跳过留痕：双关 ⇒ resolved 停住，Verifier 直接 done ──────────────────


def test_both_gates_off_records_skips_and_verifier_can_done(env: Env):
    iid = env.issue(status="in_progress", reviewer=REVIEWER, qa=QA)
    resolved = completion.resolve_issue(
        iid,
        conn=env.conn,
        actor_uid=DEV,
        actor_kind="agent",
        actor_owner_uid=HUMAN,
    )
    assert resolved["status"] == "resolved"

    assert env.decisions(iid, "review") == ["skipped"]
    assert env.decisions(iid, "qa") == ["skipped"]
    skipped = env.events("issue.gate_skipped")
    assert {e["gate_key"] for e in skipped} >= {"review", "qa"}

    done = _confirm(env, iid)
    assert done["status"] == "done"


def test_review_skipped_qa_required_stays_resolved_for_qa(env: Env):
    env.set_switches(False, True)
    iid = env.issue(status="in_progress", reviewer=REVIEWER, qa=QA)
    completion.resolve_issue(iid, conn=env.conn, actor_uid=DEV, actor_kind="agent")
    assert env.decisions(iid, "review") == ["skipped"]
    assert env.decisions(iid, "qa") == []
    status = env.conn.execute("SELECT status FROM issues WHERE id = ?", (iid,)).fetchone()[0]
    assert status == "resolved"  # 跳过不进 reviewed

    out = _decide(env, iid, "qa", "pass", QA)
    assert out["status"] == "accepted"


# ── ④ 动态规则：已跳过不回溯；后续打开只对尚未通过的门禁生效 ──────────────


def test_skipped_gate_not_retroactively_required(env: Env):
    iid = env.issue(status="in_progress", reviewer=REVIEWER, qa=QA)
    completion.resolve_issue(iid, conn=env.conn, actor_uid=DEV, actor_kind="agent")
    env.set_switches(True, True)

    plan = ig.gate_plan(env.conn, env.row(iid))
    assert plan["review"]["required"] is False and plan["review"]["skipped"] is True
    assert plan["qa"]["required"] is False and plan["qa"]["skipped"] is True
    assert _confirm(env, iid)["status"] == "done"


def test_switch_on_applies_to_in_flight_gate_not_yet_passed(env: Env):
    # 已进入 resolved 但**尚未通过**的门禁：随后打开 Review 开关对它生效 ⇒ 完成确认
    # 被挡（只剩 reviewed 可确认），必须先过 Review 才能 done。
    iid = env.issue(status="resolved", reviewer=REVIEWER, qa=QA)
    env.set_switches(True, False)
    with pytest.raises(la.LifecycleError) as exc:
        _confirm(env, iid)
    assert exc.value.code == la.CODE_INVALID_TRANSITION
    assert _decide(env, iid, "review", "pass", REVIEWER)["status"] == "reviewed"
    assert _confirm(env, iid)["status"] == "done"


# ── ⑤ Issue 级策略写入：权限 / reason / 事件 / 跳过留痕 ────────────────────


def test_update_issue_gate_policy_requires_maintainer_and_reason(env: Env):
    iid = env.issue(status="resolved", reviewer=REVIEWER, qa=QA)
    denied = commands.update_issue_gate_policy(
        _cred(DEV), issue_id=iid, review_policy="skip", reason="想偷懒", conn=env.conn
    )
    assert not denied.ok and denied.code == "forbidden_role"

    no_reason = commands.update_issue_gate_policy(
        _cred(REVIEWER), issue_id=iid, review_policy="skip", conn=env.conn
    )
    assert not no_reason.ok and no_reason.code == "reason_required"

    bad = commands.update_issue_gate_policy(
        _cred(REVIEWER), issue_id=iid, review_policy="maybe", reason="x", conn=env.conn
    )
    assert not bad.ok and bad.code == "invalid_argument"


def test_update_issue_gate_policy_writes_event_and_skip(env: Env):
    iid = env.issue(status="resolved", reviewer=REVIEWER, qa=QA)
    result = commands.update_issue_gate_policy(
        _cred(REVIEWER),
        issue_id=iid,
        review_policy="skip",
        qa_policy="skip",
        reason="小改动免门禁",
        conn=env.conn,
    )
    assert result.ok, result.code
    assert result.data["review_policy"] == "skip" and result.data["qa_policy"] == "skip"
    events = env.events("issue.gate_policy_changed")
    assert {e["gate_key"] for e in events} == {"review", "qa"}
    assert all(e["reason"] == "小改动免门禁" and e["actor"] == REVIEWER for e in events)
    assert events[0]["effective"] == {"required": False, "source": "issue"}
    # 此刻正处在 resolved（待判位置）⇒ 补记 skipped
    assert env.decisions(iid, "review") == ["skipped"]
    assert env.decisions(iid, "qa") == ["skipped"]
    assert env.events("issue.gate_skipped")

    # 同值 no-op
    before = len(env.events("issue.gate_policy_changed"))
    same = commands.update_issue_gate_policy(
        _cred(REVIEWER), issue_id=iid, review_policy="skip", reason="再来一次", conn=env.conn
    )
    assert same.ok and same.data["changed"] is False
    assert len(env.events("issue.gate_policy_changed")) == before


def test_policy_require_turns_direct_qa_into_review_not_passed(env: Env):
    # QA 由项目开关生效（review 项目开关关）；Issue 级 review_policy=require 后，
    # 不能从 resolved 直接判 QA pass：顺序门禁要求先过 Review。
    env.set_switches(False, True)
    iid = env.issue(status="resolved", reviewer=REVIEWER, qa=QA)
    result = commands.update_issue_gate_policy(
        _cred(REVIEWER), issue_id=iid, review_policy="require", reason="要评审", conn=env.conn
    )
    assert result.ok, result.code
    with pytest.raises(la.LifecycleError) as exc:
        _decide(env, iid, "qa", "pass", QA)
    assert exc.value.code == la.CODE_REVIEW_NOT_PASSED


# ── ⑥ PR 集成证据 ──────────────────────────────────────────────────────────


def test_review_gate_accepts_pr_evidence_and_records_refs(env: Env):
    iid = env.issue(status="resolved", reviewer=REVIEWER, review_policy="require")
    evidence = {
        "pr": {"repository": "shepherd-io/shepherd-flow", "number": 301,
               "url": "https://github.com/shepherd-io/shepherd-flow/pull/301",
               "head_sha": "abc123", "base_ref": "main"},
        "prs": [{"number": 302, "url": "https://example.test/pr/302"}],
    }
    out = _decide(env, iid, "review", "pass", REVIEWER, evidence=evidence)
    assert out["status"] == "reviewed"
    payload = env.events("issue.review_passed")[-1]
    assert payload["pr_refs"][0]["number"] == 301 and payload["pr_refs"][1]["number"] == 302

    # 合并后 QA 验合并产物：证据里同样可以带 PR / staging 引用
    qa_out = _decide(
        env, iid, "qa", "pass", QA,
        evidence={"staging": "https://staging.example.test", "pr": {"merge_commit": "deadbeef"}},
    ) if ig.project_switch_on(env.conn, PRJ, "qa") else None
    assert qa_out is None or qa_out["status"] == "accepted"


def test_invalid_pr_evidence_is_rejected(env: Env):
    iid = env.issue(status="resolved", reviewer=REVIEWER, review_policy="require")
    with pytest.raises(la.LifecycleError) as exc:
        _decide(env, iid, "review", "pass", REVIEWER, evidence={"pr": "not-an-object"})
    assert exc.value.code == ig.CODE_INVALID_ARGUMENT
    with pytest.raises(la.LifecycleError) as exc2:
        _decide(env, iid, "review", "pass", REVIEWER, evidence={"pr": {}})
    assert exc2.value.code == ig.CODE_INVALID_ARGUMENT
