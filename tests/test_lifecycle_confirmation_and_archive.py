"""037 卡 2：``resolved -> done`` / ``resolved -> reopen`` + 归档只收纳。

真源：``docs/design/work-item-status-and-roles.md`` §3.1 / §3.2 / §7。

验收逐条对应：

1. **所有 ``resolved -> done`` 都经过确认入口** —— ``done`` 的唯一写入者是
   :func:`shepherd.flow.lifecycle_actions.confirm_done`；命令层 ``commands.verify``
   只是它的入口，源码里没有第二处直写 ``issues.status='done'``。
2. **打回有原因 + 审计** —— ``reason_required``；落点 ``in_progress``，
   ``reopen_count + 1``，``issue.reopened`` 事件带原因。
3. **归档不把未完成伪装成完成** —— 归档**不写** ``done``；非终态提前归档需要
   人类授权 + 原因；``archived_from_status`` / ``archive_reason`` / ``archived_by``
   留痕；历史归档行标 ``legacy_archived``，不静默算 ``done``。
4. **错误码 + 旧库兼容 + 幂等** —— 六个错误码逐条断言；老库（缺新列）读面给
   常量、写面跳过缺列；重复确认不重复写。

全部用临时库，不碰生产 ``flow.db``。
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from pathlib import Path

import _flow_foundation_db as fx
import pytest

from shepherd.api import reads
from shepherd.flow import commands, db as flow_db, events
from shepherd.flow import lifecycle_actions as la
from shepherd.flow import subjects

PRJ = "prj-lc2"
HUMAN = "human-owner"
HUMAN2 = "human-other"
DEV = "agent-dev"
DEV_SIBLING = "agent-dev-sibling"
VERIFIER = "agent-verifier"
AGENT_OWNER = "agent-owner-role"
DEV_OWNER = "agent-dev-owned-by-human"
OWNERLESS_AGENT = "agent-without-owner"

REPO_ROOT = Path(__file__).resolve().parents[1]


class Env:
    def __init__(self, conn: sqlite3.Connection, path: str) -> None:
        self.conn = conn
        self.path = path

    # ── 造数据 ───────────────────────────────────────────────────────────
    def issue(
        self,
        *,
        status: str = "resolved",
        policy: str = la.lifecycle_policy.COMPLETION_POLICY_INDEPENDENT,
        assignee: str = DEV,
        owner: str = HUMAN,
        verifier: str = VERIFIER,
        project_id: str = PRJ,
        revision: int = 0,
        title: str = "issue",
    ) -> str:
        iid = f"issue-{uuid.uuid4().hex[:8]}"
        self.conn.execute(
            "INSERT INTO issues (id, title, status, assignee, owner, project_id,"
            " completion_policy, verifier_uid, revision)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (iid, title, status, assignee, owner, project_id, policy, verifier, revision),
        )
        self.conn.commit()
        return iid

    def task(self, issue_id: str, *, status: str = "open") -> str:
        tid = f"task-{uuid.uuid4().hex[:8]}"
        pid = f"phase-{uuid.uuid4().hex[:8]}"
        self.conn.execute(
            "INSERT INTO flow_phases (id, issue_id, title, sequence, status)"
            " VALUES (?, ?, 'P', 1, 'open')",
            (pid, issue_id),
        )
        self.conn.execute(
            "INSERT INTO flow_tasks (id, phase_id, issue_id, title, sequence, status)"
            " VALUES (?, ?, ?, 'T', 1, ?)",
            (tid, pid, issue_id, status),
        )
        self.conn.commit()
        return tid

    # ── 读数据 ───────────────────────────────────────────────────────────
    def row(self, issue_id: str) -> sqlite3.Row:
        row = self.conn.execute("SELECT * FROM issues WHERE id = ?", (issue_id,)).fetchone()
        assert row is not None, issue_id
        return row

    def status(self, issue_id: str) -> str:
        return str(self.row(issue_id)["status"])

    def actions(self) -> list[str]:
        return [e.action for e in events.list_after(0, conn=self.conn)]

    def event_payloads(self, action: str) -> list[dict]:
        return [
            e.payload for e in events.list_after(0, conn=self.conn) if e.action == action
        ]


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(tmp_path / "absent-identity.db"))
    path = tmp_path / "flow-lc2.db"
    conn = fx.make_db(path)
    fx.add_project(conn, PRJ)
    # 归属图：DEV/DEV_SIBLING 同属 HUMAN；VERIFIER 属 HUMAN2（独立责任主体）
    fx.add_account(conn, DEV, owner_uid=HUMAN)
    fx.add_account(conn, DEV_SIBLING, owner_uid=HUMAN)
    fx.add_account(conn, DEV_OWNER, owner_uid=HUMAN)
    fx.add_account(conn, VERIFIER, owner_uid=HUMAN2)
    fx.add_account(conn, HUMAN, kind="human")
    fx.add_account(conn, HUMAN2, kind="human")
    fx.add_account(conn, AGENT_OWNER)          # 智能体持有 owner 角色
    fx.add_account(conn, OWNERLESS_AGENT)      # 没有归属的智能体
    # #28 P1 · 归属绑定（版本 1，与 _cred 里的 authz_revision 对齐）。
    # OWNERLESS_AGENT 故意不绑定：它是「业务层拿不到归属事实」的负例，
    # 走 la.* 直接传 actor facts，不经过运行时 gate。
    fx.bind_agent(DEV, HUMAN)
    fx.bind_agent(DEV_SIBLING, HUMAN)
    fx.bind_agent(DEV_OWNER, HUMAN)
    fx.bind_agent(VERIFIER, HUMAN2)
    fx.bind_agent(AGENT_OWNER, HUMAN)
    for uid, role in (
        (DEV, "developer"),
        (DEV_SIBLING, "developer"),
        (DEV_OWNER, "developer"),
        (VERIFIER, "maintainer"),
        (AGENT_OWNER, "owner"),
        (HUMAN, "owner"),
        (HUMAN2, "owner"),
    ):
        fx.add_member(conn, uid, role, project_id=PRJ)
    yield Env(conn, str(path))
    conn.close()


#: 各主体在归属绑定里的 owner（与 ``env`` 夹具的 ``fx.bind_agent`` 一一对应）。
_OWNER_OF = {
    DEV: HUMAN,
    DEV_SIBLING: HUMAN,
    DEV_OWNER: HUMAN,
    AGENT_OWNER: HUMAN,
    VERIFIER: HUMAN2,
}


def _cred(uid: str) -> subjects.Credential:
    """造一把已验签凭据：归属级的两个判据（owner + 版本）都按绑定的真实值填。

    人类主体（HUMAN / HUMAN2）不在 ``_OWNER_OF`` 里 —— 它们 ``kind=human``，
    归属级直接跳过，owner 空着是对的。
    """
    return subjects.Credential(
        uid,
        key_label=f"k-{uid}",
        authz_revision=1,
        owner_uid=_OWNER_OF.get(uid, ""),
    )


# ══════════════════════════════════════════════════════════════════════════
# ① 完成确认：协作模式（independent）
# ══════════════════════════════════════════════════════════════════════════


def test_team_confirm_writes_done_with_verifier_time_and_evidence(env):
    iid = env.issue()
    evidence = {"kind": "gate", "sha256": "a" * 64}
    result = la.confirm_done(
        env.conn,
        iid,
        actor_uid=VERIFIER,
        actor_owner_uid=HUMAN2,
        actor_kind="agent",
        evidence=evidence,
        now_ms=1_700_000_000_000,
    )
    assert result["status"] == "done"
    assert result["changed"] is True
    assert result["policy"] == "independent"

    row = env.row(iid)
    assert row["status"] == "done"
    assert row["verifier_uid"] == VERIFIER
    assert row["verified_at_ms"] == 1_700_000_000_000
    assert json.loads(row["verification_evidence"]) == evidence
    assert row["revision"] == 1

    payloads = env.event_payloads("issue.done")
    assert len(payloads) == 1
    assert payloads[0]["policy"] == "independent"
    assert payloads[0]["verifier_uid"] == VERIFIER


def test_team_confirm_requires_a_verifier(env):
    iid = env.issue(verifier="")
    with pytest.raises(la.LifecycleError) as caught:
        la.confirm_done(env.conn, iid, actor_uid=VERIFIER, actor_owner_uid=HUMAN2)
    assert caught.value.code == la.CODE_VERIFIER_REQUIRED
    assert env.status(iid) == "resolved"
    assert env.actions() == []


def test_team_confirm_rejects_non_verifier(env):
    iid = env.issue()
    with pytest.raises(la.LifecycleError) as caught:
        la.confirm_done(env.conn, iid, actor_uid=DEV_OWNER, actor_owner_uid=HUMAN)
    assert caught.value.code == la.CODE_NOT_VERIFIER
    assert env.status(iid) == "resolved"


def test_team_confirm_rejects_self_acceptance_same_owner(env):
    """同一责任主体的另一个分身也不行（owner 级，不是角色级）。"""
    iid = env.issue(verifier=DEV_SIBLING)
    with pytest.raises(la.LifecycleError) as caught:
        la.confirm_done(
            env.conn, iid, actor_uid=DEV_SIBLING, actor_owner_uid=HUMAN
        )
    assert caught.value.code == la.CODE_SELF_ACCEPTANCE
    assert env.status(iid) == "resolved"
    assert env.actions() == []


def test_team_confirm_rejects_verifier_equal_to_assignee(env):
    iid = env.issue(verifier=DEV)
    with pytest.raises(la.LifecycleError) as caught:
        la.confirm_done(env.conn, iid, actor_uid=DEV, actor_owner_uid=HUMAN)
    assert caught.value.code == la.CODE_SELF_ACCEPTANCE


def test_team_confirm_fails_closed_when_owner_unknown(env):
    """归属不可得 ⇒ 不能证明独立性 ⇒ 拒绝（不退化到 uid 级比较）。"""
    iid = env.issue(verifier=OWNERLESS_AGENT)
    with pytest.raises(la.LifecycleError) as caught:
        la.confirm_done(env.conn, iid, actor_uid=OWNERLESS_AGENT)
    assert caught.value.code == la.CODE_OWNER_UNKNOWN
    assert env.status(iid) == "resolved"


# ══════════════════════════════════════════════════════════════════════════
# ② 完成确认：个人模式（human_confirm）
# ══════════════════════════════════════════════════════════════════════════


def _solo(env, **kwargs) -> str:
    return env.issue(policy=la.lifecycle_policy.COMPLETION_POLICY_HUMAN_CONFIRM, **kwargs)


def test_solo_confirm_by_human_owner(env):
    iid = _solo(env)
    result = la.confirm_done(env.conn, iid, actor_uid=HUMAN, actor_kind="human")
    assert result["status"] == "done"
    assert result["policy"] == "human_confirm"
    row = env.row(iid)
    # 个人模式没有独立确认人：确认人就是人类 owner，写进 verifier_uid 留痕
    assert row["verifier_uid"] == HUMAN
    assert row["verified_at_ms"] > 0


def test_solo_rejects_agent_owner(env):
    iid = _solo(env, owner=AGENT_OWNER)
    with pytest.raises(la.LifecycleError) as caught:
        la.confirm_done(env.conn, iid, actor_uid=AGENT_OWNER, actor_kind="agent")
    assert caught.value.code == la.CODE_HUMAN_OWNER_REQUIRED
    assert env.status(iid) == "resolved"


def test_solo_agent_owner_human_requester_can_confirm(env):
    """owner 是执行 agent 不妨碍人类提出者确认 —— 确认人取 user_id。"""
    iid = _solo(env, owner=AGENT_OWNER)
    env.conn.execute("UPDATE issues SET user_id = ? WHERE id = ?", (HUMAN, iid))
    env.conn.commit()
    result = la.confirm_done(env.conn, iid, actor_uid=HUMAN, actor_kind="human")
    assert result["status"] == "done"
    assert result["verifier_uid"] == HUMAN
    assert env.status(iid) == "done"


def test_solo_agent_owner_agent_actor_still_rejected(env):
    iid = _solo(env, owner=AGENT_OWNER)
    env.conn.execute("UPDATE issues SET user_id = ? WHERE id = ?", (HUMAN, iid))
    env.conn.commit()
    with pytest.raises(la.LifecycleError) as caught:
        la.confirm_done(env.conn, iid, actor_uid=AGENT_OWNER, actor_kind="agent")
    assert caught.value.code == la.CODE_HUMAN_CONFIRMATION_REQUIRED
    assert env.status(iid) == "resolved"


def test_solo_without_owner_rejects(env):
    iid = _solo(env, owner="")
    with pytest.raises(la.LifecycleError) as caught:
        la.confirm_done(env.conn, iid, actor_uid=HUMAN, actor_kind="human")
    assert caught.value.code == la.CODE_HUMAN_OWNER_REQUIRED


def test_solo_rejects_agent_actor(env):
    """个人模式：智能体不能代替人类盖章，即使它是项目 owner 角色。"""
    iid = _solo(env)
    with pytest.raises(la.LifecycleError) as caught:
        la.confirm_done(env.conn, iid, actor_uid=AGENT_OWNER, actor_kind="agent")
    assert caught.value.code == la.CODE_HUMAN_CONFIRMATION_REQUIRED
    assert env.status(iid) == "resolved"


def test_solo_rejects_human_who_is_not_owner(env):
    iid = _solo(env)
    with pytest.raises(la.LifecycleError) as caught:
        la.confirm_done(env.conn, iid, actor_uid=HUMAN2, actor_kind="human")
    assert caught.value.code == la.CODE_NOT_VERIFIER
    assert env.status(iid) == "resolved"


def test_unsnapshotted_legacy_row_is_conservative(env):
    """历史行 completion_policy 空串 ⇒ 个人模式（保守），不让智能体盖章。"""
    iid = env.issue(policy="")
    with pytest.raises(la.LifecycleError) as caught:
        la.confirm_done(env.conn, iid, actor_uid=VERIFIER, actor_owner_uid=HUMAN2)
    assert caught.value.code == la.CODE_HUMAN_CONFIRMATION_REQUIRED


# ══════════════════════════════════════════════════════════════════════════
# ③ 状态机：跳过 resolved / 终态
# ══════════════════════════════════════════════════════════════════════════


def test_confirm_from_in_progress_is_invalid_transition(env):
    iid = env.issue(status="in_progress")
    with pytest.raises(la.LifecycleError) as caught:
        la.confirm_done(env.conn, iid, actor_uid=VERIFIER, actor_owner_uid=HUMAN2)
    assert caught.value.code == la.CODE_INVALID_TRANSITION
    assert env.status(iid) == "in_progress"


def test_confirm_again_with_other_actor_is_already_terminal(env):
    iid = env.issue()
    la.confirm_done(env.conn, iid, actor_uid=VERIFIER, actor_owner_uid=HUMAN2)
    with pytest.raises(la.LifecycleError) as caught:
        la.confirm_done(env.conn, iid, actor_uid=HUMAN2, actor_kind="human")
    assert caught.value.code == la.CODE_ALREADY_TERMINAL
    assert env.row(iid)["revision"] == 1


def test_confirm_is_idempotent_for_same_actor_and_evidence(env):
    iid = env.issue()
    first = la.confirm_done(
        env.conn, iid, actor_uid=VERIFIER, actor_owner_uid=HUMAN2, evidence={"ref": "x"}
    )
    second = la.confirm_done(
        env.conn, iid, actor_uid=VERIFIER, actor_owner_uid=HUMAN2, evidence={"ref": "x"}
    )
    assert first["changed"] is True
    assert second["changed"] is False
    assert second["revision"] == first["revision"]
    assert env.row(iid)["revision"] == 1
    # 幂等重放不产生第二条事件
    assert env.actions().count("issue.done") == 1


def test_confirm_expected_revision_conflict_writes_nothing(env):
    iid = env.issue()
    with pytest.raises(la.LifecycleError) as caught:
        la.confirm_done(
            env.conn,
            iid,
            actor_uid=VERIFIER,
            actor_owner_uid=HUMAN2,
            expected_revision=7,
        )
    assert caught.value.code == la.CODE_VERSION_CONFLICT
    assert env.status(iid) == "resolved"


# ══════════════════════════════════════════════════════════════════════════
# ④ 打回：resolved -> in_progress
# ══════════════════════════════════════════════════════════════════════════


def test_reopen_requires_reason(env):
    iid = env.issue()
    with pytest.raises(la.LifecycleError) as caught:
        la.reopen_resolved(env.conn, iid, actor_uid=VERIFIER, reason="  ")
    assert caught.value.code == la.CODE_REASON_REQUIRED
    assert env.status(iid) == "resolved"


def test_reopen_returns_to_in_progress_and_keeps_history(env):
    iid = env.issue(revision=3)
    env.conn.execute(
        "UPDATE issues SET resolved_at_ms = 1699999999000 WHERE id = ?", (iid,)
    )
    env.conn.commit()

    result = la.reopen_resolved(
        env.conn,
        iid,
        actor_uid=VERIFIER,
        actor_owner_uid=HUMAN2,
        reason="联调回归失败：接口返回 500",
        evidence={"log": "run-42"},
    )
    assert result["status"] == "in_progress"
    assert result["reopen_count"] == 1

    row = env.row(iid)
    assert row["status"] == "in_progress"
    assert row["reopen_count"] == 1
    # 历史结论保留：解决时间与既有事件一行不改
    assert row["resolved_at_ms"] == 1699999999000
    assert row["verified_at_ms"] == 0
    assert row["revision"] == 4

    payloads = env.event_payloads("issue.reopened")
    assert len(payloads) == 1
    assert payloads[0]["reason"] == "联调回归失败：接口返回 500"
    assert payloads[0]["previous_status"] == "resolved"


def test_reopen_then_confirm_again(env):
    iid = env.issue()
    la.reopen_resolved(env.conn, iid, actor_uid=VERIFIER, actor_owner_uid=HUMAN2, reason="返工")
    assert env.status(iid) == "in_progress"
    # 经办人重新做完 ⇒ 再次提交解决（执行侧收口，等价于 completion.resolve_issue 的落点）
    env.conn.execute("UPDATE issues SET status = 'resolved' WHERE id = ?", (iid,))
    env.conn.commit()
    done = la.confirm_done(env.conn, iid, actor_uid=VERIFIER, actor_owner_uid=HUMAN2)
    assert done["status"] == "done"
    assert env.row(iid)["reopen_count"] == 1
    assert env.actions() == [
        "issue.reopened",
        "issue.gate_skipped",
        "issue.gate_skipped",
        "issue.done",
    ]


def test_reopen_on_done_is_already_terminal(env):
    iid = env.issue(status="done")
    with pytest.raises(la.LifecycleError) as caught:
        la.reopen_resolved(env.conn, iid, actor_uid=VERIFIER, reason="x")
    assert caught.value.code == la.CODE_ALREADY_TERMINAL


def test_reopen_respects_confirmation_authority(env):
    iid = env.issue()
    with pytest.raises(la.LifecycleError) as caught:
        la.reopen_resolved(env.conn, iid, actor_uid=DEV_OWNER, reason="我说不行")
    assert caught.value.code == la.CODE_NOT_VERIFIER
    assert env.status(iid) == "resolved"


# ══════════════════════════════════════════════════════════════════════════
# ⑤ 归档：只收纳，不代表完成
# ══════════════════════════════════════════════════════════════════════════


def test_archive_done_is_auto_and_records_source(env):
    iid = env.issue(status="done")
    result = la.archive_issue(iid, conn=env.conn, actor_uid="agent-archiver", actor_kind="agent")
    assert result["changed"] is True
    assert result["auto"] is True
    assert result["archived_from_status"] == "done"

    row = env.row(iid)
    assert row["status"] == "archived"
    assert row["archived_from_status"] == "done"
    assert row["archive_reason"] == "auto:done"
    assert row["archived_by"] == "agent-archiver"
    assert row["archived_at"]
    # 归档不写 done：归档前的状态如实留痕，不做「完成」伪装
    assert row["verified_at_ms"] == 0


def test_archive_open_by_agent_requires_human_authorization(env):
    iid = env.issue(status="open")
    with pytest.raises(la.LifecycleError) as caught:
        la.archive_issue(iid, conn=env.conn, actor_uid=AGENT_OWNER, actor_kind="agent", reason="清理")
    assert caught.value.code == la.CODE_HUMAN_AUTHORIZATION_REQUIRED
    assert env.status(iid) == "open"
    assert env.actions() == []


def test_archive_open_by_human_with_reason(env):
    iid = env.issue(status="open")
    env.task(iid)  # 还有没做完的 Task
    result = la.archive_issue(
        iid,
        conn=env.conn,
        actor_uid=HUMAN,
        actor_kind="human",
        reason="需求取消",
        human_authorized=True,
    )
    assert result["changed"] is True
    assert result["completion_ready"] is False  # 如实回报没做完

    row = env.row(iid)
    assert row["status"] == "archived"
    assert row["archived_from_status"] == "open"
    assert row["archive_reason"] == "需求取消"
    assert row["archived_by"] == HUMAN
    # 归档不把未完成伪装成完成：Task 与 verified_at_ms 都没动
    assert row["verified_at_ms"] == 0
    task = env.conn.execute("SELECT status FROM flow_tasks WHERE issue_id = ?", (iid,)).fetchone()
    assert task["status"] == "open"

    payloads = env.event_payloads("story.archived")
    assert len(payloads) == 1
    assert payloads[0]["archived_from_status"] == "open"
    assert payloads[0]["completion_ready"] is False
    assert payloads[0]["human_authorized"] is True


def test_archive_open_by_human_without_reason_records_empty_reason(env):
    """原因不是硬门槛（设计 §7 只对关闭/拒绝/打回要求原因）；但必须有人类授权。"""
    iid = env.issue(status="open")
    result = la.archive_issue(iid, conn=env.conn, actor_uid=HUMAN, human_authorized=True)
    assert result["changed"] is True
    row = env.row(iid)
    assert row["status"] == "archived"
    assert row["archived_from_status"] == "open"
    assert row["archive_reason"] == ""      # 没给就不编一个
    assert row["archived_by"] == HUMAN


def test_archive_is_idempotent_and_reports_legacy_flag(env):
    iid = env.issue(status="done")
    la.archive_issue(iid, conn=env.conn, actor_uid="agent-x")
    again = la.archive_issue(iid, conn=env.conn, actor_uid="agent-x")
    assert again["changed"] is False
    assert again["archived_from_status"] == "done"
    assert again["legacy_archived"] is False
    assert env.actions().count("story.archived") == 1


def test_legacy_archived_row_is_not_silently_done(env):
    """历史 archived 行（无 archived_from_status）⇒ legacy_archived，状态原样保留。"""
    iid = env.issue(status="archived", policy="")
    env.conn.execute(
        "UPDATE issues SET archived_at = datetime('now', 'localtime'),"
        " archived_from_status = '' WHERE id = ?",
        (iid,),
    )
    env.conn.commit()

    result = la.archive_issue(iid, conn=env.conn)
    assert result["changed"] is False
    assert result["legacy_archived"] is True
    assert env.status(iid) == "archived"

    detail = reads.get_issue(env.conn, iid, HUMAN)
    assert detail is not None
    assert detail["status"] == "archived"
    assert detail["legacy_archived"] is True
    assert detail["archived_from_status"] == ""


# ══════════════════════════════════════════════════════════════════════════
# ⑥ 命令层：done 的唯一入口 / 归档的人类授权
# ══════════════════════════════════════════════════════════════════════════


def _team_issue(env) -> str:
    """走**真实命令层**建一条 team 模式的 Issue（完成策略快照 = independent）。"""
    updated = commands.update_project(
        _cred(HUMAN), project_id=PRJ, operating_mode="team", path=env.path
    )
    assert updated.ok, updated.to_dict()
    created = commands.create_issue(
        _cred(DEV), project_id=PRJ, title="团队工作项", content="c", path=env.path
    )
    assert created.ok, created.to_dict()
    iid = str(created.data["issue_id"])
    env.conn.execute(
        "UPDATE issues SET status = 'resolved', assignee = ?, verifier_uid = ?,"
        " resolved_at_ms = 1699999999000 WHERE id = ?",
        (DEV, VERIFIER, iid),
    )
    env.conn.commit()
    assert env.row(iid)["completion_policy"] == "independent"
    return iid


def test_command_verify_pass_is_the_only_done_entry(env):
    iid = _team_issue(env)
    result = commands.verify(
        _cred(VERIFIER),
        story_id=iid,
        decision="pass",
        evidence={"gate": "integration", "digest": "b" * 64},
        path=env.path,
    )
    assert result.ok, result.to_dict()
    assert result.data["status"] == "done"
    assert result.data["changed"] is True
    assert env.status(iid) == "done"
    assert env.row(iid)["verifier_uid"] == VERIFIER

    replay = commands.verify(
        _cred(VERIFIER),
        story_id=iid,
        decision="pass",
        evidence={"gate": "integration", "digest": "b" * 64},
        path=env.path,
    )
    assert replay.ok is True
    assert replay.data["changed"] is False
    assert env.row(iid)["revision"] == result.data["revision"]


def test_command_verify_rejects_trusting_a_claimed_verifier_uid(env):
    iid = _team_issue(env)
    result = commands.verify(
        _cred(DEV_OWNER),
        story_id=iid,
        decision="pass",
        verifier_uid=VERIFIER,
        path=env.path,
    )
    assert result.ok is False
    assert result.code == la.CODE_NOT_VERIFIER
    assert env.status(iid) == "resolved"


def test_command_verify_reopen_requires_reason_then_bounces(env):
    iid = _team_issue(env)
    missing = commands.verify(
        _cred(VERIFIER), story_id=iid, decision="reopen", path=env.path
    )
    assert missing.ok is False
    assert missing.code == la.CODE_REASON_REQUIRED
    assert env.status(iid) == "resolved"

    bounced = commands.verify(
        _cred(VERIFIER),
        story_id=iid,
        decision="reopen",
        reason="回归不过：积分接口超时",
        path=env.path,
    )
    assert bounced.ok, bounced.to_dict()
    assert bounced.data["status"] == "in_progress"
    assert env.status(iid) == "in_progress"


def test_command_archive_requires_human_authorization(env):
    iid = _team_issue(env)
    # 智能体（owner 角色）提前归档 ⇒ 拒绝（未完成目标仍需人类授权；#110 起 maintainer 亦可调用归档）
    by_agent = commands.archive(
        _cred(AGENT_OWNER), story_id=iid, reason="清理", path=env.path
    )
    assert by_agent.ok is False
    assert by_agent.code == la.CODE_HUMAN_AUTHORIZATION_REQUIRED
    assert env.status(iid) == "resolved"

    # 人类显式授权 + 原因 ⇒ 收纳，但不写 done
    by_human = commands.archive(
        _cred(HUMAN), story_id=iid, reason="提前收口（需求取消）", path=env.path
    )
    assert by_human.ok, by_human.to_dict()
    assert by_human.data["status"] == "archived"
    assert by_human.data["archived_from_status"] == "resolved"
    row = env.row(iid)
    assert row["status"] == "archived"
    assert row["verified_at_ms"] == 0, "归档不能把待确认的工作项伪装成完成"


def test_command_archive_done_is_allowed_without_reason(env):
    iid = env.issue(status="done", project_id="", owner=HUMAN)
    result = commands.archive(_cred(HUMAN), story_id=iid, path=env.path)
    assert result.ok, result.to_dict()
    assert result.data["auto"] is True
    assert env.status(iid) == "archived"
    assert env.row(iid)["archived_from_status"] == "done"


def test_command_archive_twice_does_not_bump_revision_or_duplicate_event(env):
    iid = env.issue(status="done", project_id=PRJ, owner=HUMAN)
    first = commands.archive(_cred(HUMAN), story_id=iid, path=env.path)
    assert first.ok, first.to_dict()
    assert first.data["changed"] is True
    rev = first.data["revision"]

    second = commands.archive(_cred(HUMAN), story_id=iid, path=env.path)
    assert second.ok, second.to_dict()
    assert second.data["changed"] is False
    assert second.data["revision"] == rev
    assert env.actions().count("story.archived") == 1


def test_update_story_status_done_still_lands_on_resolved(env):
    """老的 ``done`` 动作名不再直写 done：它只把工作项推到 resolved。"""
    iid = env.issue(status="in_progress", policy="", owner=HUMAN)
    env.task(iid, status="resolved")
    flow_db.update_story_status(iid, "done")
    assert env.status(iid) == "resolved"


def test_no_second_writer_of_issue_done_in_src():
    """源码级守卫：没有模块用 SQL 直写 ``issues.status='done'``。

    只看**真正的 SQL 调用**（``conn.execute("UPDATE issues ... status='done'")``），
    不把文档/注释/比较里的字面量当写入者 —— 那种扫法只会产生噪音。
    """
    import ast
    import re

    writer = re.compile(
        r"update\s+issues\s+set\b[^;]*status\s*=\s*['\"]done['\"]", re.IGNORECASE
    )
    offenders: list[str] = []
    for path in (REPO_ROOT / "src" / "shepherd").rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            name = getattr(func, "attr", getattr(func, "id", ""))
            if name not in ("execute", "executescript"):
                continue
            if not node.args:
                continue
            arg = node.args[0]
            if not isinstance(arg, ast.Constant) or not isinstance(arg.value, str):
                continue
            if writer.search(" ".join(arg.value.split())):
                offenders.append(f"{path.relative_to(REPO_ROOT)}: {arg.value[:60]}")
    assert offenders == []


# ══════════════════════════════════════════════════════════════════════════
# ⑦ 旧库兼容
# ══════════════════════════════════════════════════════════════════════════

_LEGACY_ISSUES_DDL = """
CREATE TABLE issues (
    id          TEXT PRIMARY KEY,
    title       TEXT NOT NULL,
    content     TEXT NOT NULL DEFAULT '',
    status      TEXT NOT NULL DEFAULT 'open',
    assignee    TEXT NOT NULL DEFAULT '',
    user_id     TEXT NOT NULL DEFAULT '',
    source_type TEXT NOT NULL DEFAULT '',
    source_ref  TEXT NOT NULL DEFAULT '',
    created_by_incarnation TEXT NOT NULL DEFAULT '',
    owner       TEXT NOT NULL DEFAULT '',
    reply_channel TEXT NOT NULL DEFAULT 'none',
    flow        TEXT NOT NULL DEFAULT '',
    flow_status TEXT NOT NULL DEFAULT '',
    type        TEXT NOT NULL DEFAULT 'story',
    issue_key   TEXT NOT NULL DEFAULT '',
    issue_number INTEGER NOT NULL DEFAULT 0,
    parent_issue_id TEXT NOT NULL DEFAULT '',
    project_id  TEXT NOT NULL DEFAULT '',
    created_at  TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
    updated_at  TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
    archived_at TEXT
);
INSERT INTO issues (id, title, status, archived_at)
VALUES ('story-legacy-arch', '历史归档', 'archived', '2026-01-01 00:00:00');
"""


def test_legacy_db_archive_still_works_without_new_columns(tmp_path):
    """补列之前：``_archive_unchecked`` 跳过缺列，不炸、不写不存在的东西。"""
    conn = sqlite3.connect(str(tmp_path / "legacy-raw.db"))
    conn.row_factory = sqlite3.Row
    conn.executescript(_LEGACY_ISSUES_DDL)
    conn.execute("INSERT INTO issues (id, title, status) VALUES ('story-legacy-open', 't', 'open')")
    conn.commit()
    try:
        assert flow_db._archive_unchecked(conn, "story-legacy-open") is True
        row = conn.execute(
            "SELECT status, archived_at FROM issues WHERE id = 'story-legacy-open'"
        ).fetchone()
        assert row["status"] == "archived"
        assert row["archived_at"]
    finally:
        conn.close()


def test_legacy_db_upgrade_keeps_archived_not_done(tmp_path, monkeypatch):
    path = str(tmp_path / "legacy-upgrade.db")
    raw = sqlite3.connect(path)
    raw.executescript(_LEGACY_ISSUES_DDL)
    raw.commit()
    raw.close()

    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(tmp_path / "absent-identity.db"))
    monkeypatch.setattr(flow_db, "DB_PATH", path)
    monkeypatch.setattr(flow_db, "FLOW_DB_PATH", path)
    flow_db.ensure_schema(check_baseline=False)

    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    try:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(issues)")}
        assert "archived_from_status" in columns
        assert "verification_evidence" in columns
        row = conn.execute(
            "SELECT status, archived_from_status, verification_evidence"
            " FROM issues WHERE id = 'story-legacy-arch'"
        ).fetchone()
        # 历史归档：状态原样，新列留空（不伪造原始状态，也不猜成 done）
        assert tuple(row) == ("archived", "", "")
        assert la.legacy_archived(row) is True
    finally:
        conn.close()
