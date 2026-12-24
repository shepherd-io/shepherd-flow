"""0.5.4 · #406：Issue 状态迁移按**责任身份**判定（全局规则，无项目开关）。

真源：issue #406 的决策注释 + 0.5.4 设计（Issue 状态迁移按责任身份判定，全局规则）。

口径（每条都是真实调用，不是文档）：

1. ``open -> resolved`` 直收口进词表（``available_actions`` 的 ``resolve``），
   但完成守卫一条不放宽（Task 未完成 / 联调 Gate 未过照样拒）。
2. developer 只在**责任身份**匹配时放行：assignee / 活跃 claim（start / resolve）、
   当前 ``reviewer_uid`` / ``qa_uid``（review / qa）、``issues.owner``（confirm）；
   不匹配 ⇒ 403 ``forbidden_role``。
3. maintainer / owner 项目角色**不受**责任身份限制，走各自原动作
   （``task:update_status`` / ``issue:gate_decide`` / confirm 原路径）。
4. confirm 先走原 Verifier / 人类 owner 路径（语义逐字不变），只有在「你不是这条
   确认链上的人」时才轮到责任身份分支兜底 —— 并记录 ``authz_action``。
5. ``open`` / ``in_progress`` 不能 confirm；``self_review`` / ``self_qa`` 不变。

定向测试（不跑全量、不起网关）。
"""

from __future__ import annotations

import json
import sqlite3
import uuid

import _flow_foundation_db as fx
import pytest

from shepherd.flow import commands, lifecycle_policy, lifecycle_vocabulary, subjects

PRJ = "prj-resp"
HUMAN = "human-1"
HUMAN2 = "human-2"
DEV = "agent-dev"        # developer；issues.owner / assignee
DEV_OTHER = "agent-dev2"  # developer；没有任何责任身份
REVIEWER = "agent-rev"    # developer；reviewer_uid
QA_DEV = "agent-qa"       # developer；qa_uid
MAINT = "agent-maint"     # maintainer（不受责任身份限制）
REPORTER = "agent-rep"

#: 每个 agent 的归属人：DEV 系归 HUMAN；REVIEWER / QA_DEV / MAINT 归 HUMAN2
#: —— 门禁独立性（self_review / self_qa）要求责任主体不同，夹具先把这条铺平。
_OWNER_OF = {
    DEV: HUMAN,
    DEV_OTHER: HUMAN,
    REPORTER: HUMAN,
    REVIEWER: HUMAN2,
    QA_DEV: HUMAN2,
    MAINT: HUMAN2,
}


class World:
    def __init__(self, conn: sqlite3.Connection, path: str) -> None:
        self.conn = conn
        self.path = path
        self.cred = {
            uid: subjects.Credential(uid, key_label=f"k-{uid}", authz_revision=1, owner_uid=owner)
            for uid, owner in _OWNER_OF.items()
        }

    # ── 造数据 ────────────────────────────────────────────────
    def issue(
        self,
        *,
        status: str = "open",
        assignee: str = DEV,
        owner: str = DEV,
        reviewer: str = "",
        qa: str = "",
        review_policy: str = "inherit",
        qa_policy: str = "inherit",
        completion_policy: str = lifecycle_policy.COMPLETION_POLICY_INDEPENDENT,
        verifier: str = "",
    ) -> str:
        iid = f"issue-{uuid.uuid4().hex[:8]}"
        self.conn.execute(
            "INSERT INTO issues (id, title, status, assignee, owner, project_id,"
            " completion_policy, verifier_uid, review_policy, qa_policy,"
            " reviewer_uid, qa_uid, revision)"
            " VALUES (?, 'resp', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0)",
            (
                iid,
                status,
                assignee,
                owner,
                PRJ,
                completion_policy,
                verifier,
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

    # ── 走命令层 ──────────────────────────────────────────────
    def start(self, uid: str, issue_id: str):
        return commands.start(self.cred[uid], story_id=issue_id)

    def resolve(self, uid: str, issue_id: str):
        return commands.complete(self.cred[uid], story_id=issue_id)

    def review(self, uid: str, issue_id: str, gate: str = "review", decision: str = "pass"):
        return commands.gate_decision(
            self.cred[uid], story_id=issue_id, gate_key=gate, decision=decision
        )

    def confirm(self, uid: str, issue_id: str, **kw):
        return commands.verify(
            self.cred[uid], story_id=issue_id, decision="pass", evidence={"cmd": "pytest"}, **kw
        )

    def reopen(self, uid: str, issue_id: str, **kw):
        kw.setdefault("reason", "返工")
        return commands.verify(self.cred[uid], story_id=issue_id, decision="reopen", **kw)


@pytest.fixture()
def world(tmp_path, monkeypatch):
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(tmp_path / "absent-identity.db"))
    path = tmp_path / "status-responsibility.db"
    conn = fx.make_db(path)
    fx.add_project(conn, PRJ)
    fx.add_account(conn, HUMAN, kind="human")
    fx.add_account(conn, HUMAN2, kind="human")
    for uid, owner in _OWNER_OF.items():
        fx.add_account(conn, uid, owner_uid=owner)
        fx.bind_agent(uid, owner)
    # add_member 必须在 bind_agent 之后（夹具在已绑定时补 self 授权）
    for uid, role in (
        (DEV, "developer"),
        (DEV_OTHER, "developer"),
        (REVIEWER, "developer"),
        (QA_DEV, "developer"),
        (MAINT, "maintainer"),
        (REPORTER, "reporter"),
        (HUMAN, "owner"),
    ):
        fx.add_member(conn, uid, role, project_id=PRJ)
    yield World(conn, str(path))
    conn.close()


# ── ① 词表：open 直接收口 ──────────────────────────────────────────────────


def test_open_vocabulary_now_offers_resolve():
    actions = [item["action"] for item in lifecycle_vocabulary.actions_for_status("open")]
    assert actions == ["start", "resolve"]
    assert lifecycle_vocabulary.is_known_action("resolve")


# ── ② start / resolve：developer 认责任身份，maintainer 不受限 ─────────────


def test_developer_assignee_resolves_open_issue_directly(world: World):
    iid = world.issue(status="open", assignee=DEV)

    result = world.resolve(DEV, iid)

    assert result.ok, result.to_dict()
    assert result.http_status == 200
    assert result.data["status"] == "resolved"
    assert world.status(iid) == "resolved"


def test_non_responsible_developer_cannot_resolve_open_issue(world: World):
    iid = world.issue(status="open", assignee=DEV)

    result = world.resolve(DEV_OTHER, iid)

    assert not result.ok
    assert result.http_status == 403
    assert result.code == "forbidden_role"
    assert world.status(iid) == "open"


def test_non_responsible_developer_cannot_start(world: World):
    iid = world.issue(status="open", assignee=DEV)

    result = world.start(DEV_OTHER, iid)

    assert result.http_status == 403
    assert result.code == "forbidden_role"
    assert world.status(iid) == "open"


def test_open_direct_resolve_still_enforces_completion_guard(world: World):
    """open → resolved 是「跳过 start」，不是「跳过守卫」：Task 没完成 ⇒ 409。"""
    created = commands.create_issue(
        world.cred[DEV],
        project_id=PRJ,
        title="带 Task 的 Issue",
        content="c",
        flow="coding-flow",
        phases=[{"key": "build", "title": "build", "tasks": [{"title": "t1"}]}],
    )
    assert created.ok, created.to_dict()
    iid = str(created.data["issue_id"])
    assert world.status(iid) == "open"

    # maintainer 走角色通道（不受责任身份限制），把「守卫」这一层单独照亮。
    result = world.resolve(MAINT, iid)

    assert not result.ok
    assert result.http_status == 409
    assert result.code == "tasks_not_resolved"
    assert world.status(iid) == "open"


def test_maintainer_start_and_resolve_ignore_responsibility_identity(world: World):
    iid = world.issue(status="open", assignee=DEV)

    started = world.start(MAINT, iid)
    assert started.ok, started.to_dict()
    assert world.status(iid) == "in_progress"

    resolved = world.resolve(MAINT, iid)
    assert resolved.ok, resolved.to_dict()
    assert world.status(iid) == "resolved"


# ── ③ review / qa：当前判定人（developer）放行，maintainer 不受限 ───────────


def test_developer_reviewer_uid_can_judge_review(world: World):
    iid = world.issue(
        status="resolved",
        assignee=DEV,
        reviewer=REVIEWER,
        qa=QA_DEV,
        review_policy="require",
        qa_policy="require",
    )

    result = world.review(REVIEWER, iid, "review", "pass")

    assert result.ok, result.to_dict()
    assert result.data["status"] == "reviewed"
    assert result.data["decided_by"] == REVIEWER
    assert result.data["authz_action"] == "issue:review_own"


def test_developer_qa_uid_can_judge_qa(world: World):
    iid = world.issue(
        status="resolved",
        assignee=DEV,
        reviewer=REVIEWER,
        qa=QA_DEV,
        review_policy="require",
        qa_policy="require",
    )
    assert world.review(REVIEWER, iid, "review", "pass").ok

    result = world.review(QA_DEV, iid, "qa", "pass")

    assert result.ok, result.to_dict()
    assert result.data["status"] == "accepted"
    assert result.data["decided_by"] == QA_DEV
    assert result.data["authz_action"] == "issue:qa_own"


def test_developer_without_the_slot_cannot_judge_review(world: World):
    iid = world.issue(
        status="resolved",
        assignee=DEV,
        reviewer=REVIEWER,
        qa=QA_DEV,
        review_policy="require",
        qa_policy="require",
    )

    result = world.review(DEV_OTHER, iid, "review", "pass")

    assert not result.ok
    assert result.http_status == 403
    assert result.code == "forbidden_role"
    assert world.status(iid) == "resolved"


def test_developer_without_qa_slot_cannot_judge_qa(world: World):
    iid = world.issue(
        status="resolved",
        assignee=DEV,
        reviewer=REVIEWER,
        qa=QA_DEV,
        review_policy="require",
        qa_policy="require",
    )
    assert world.review(REVIEWER, iid, "review", "pass").ok

    result = world.review(REVIEWER, iid, "qa", "pass")

    assert not result.ok
    assert result.http_status == 403
    assert result.code == "forbidden_role"
    assert world.status(iid) == "reviewed"


def test_maintainer_judges_gate_without_being_the_slot_holder(world: World):
    iid = world.issue(
        status="resolved",
        assignee=DEV,
        reviewer=REVIEWER,
        qa=QA_DEV,
        review_policy="require",
        qa_policy="require",
    )

    result = world.review(MAINT, iid, "review", "pass")

    assert result.ok, result.to_dict()
    assert result.data["status"] == "reviewed"
    # 不冒用槽位持有人：decided_by 记的是真正下判的人
    assert result.data["decided_by"] == MAINT
    assert result.data["authz_action"] == "issue:gate_decide"


def test_self_review_still_blocks_the_slot_holder(world: World):
    """self_review 不变：槽位持有人 == 经办人 ⇒ 仍拒。"""
    iid = world.issue(
        status="resolved",
        assignee=DEV,
        reviewer=DEV,
        qa=QA_DEV,
        review_policy="require",
        qa_policy="require",
    )

    result = world.review(DEV, iid, "review", "pass")

    assert not result.ok
    assert result.code == "self_review"
    assert world.status(iid) == "resolved"


def test_gate_slots_still_required_for_maintainer(world: World):
    """maintainer 不受责任身份限制，但槽位本身仍必须存在（*_uid_required 不变）。"""
    iid = world.issue(
        status="resolved",
        assignee=DEV,
        review_policy="require",
        qa_policy="require",
    )

    result = world.review(MAINT, iid, "review", "pass")

    assert not result.ok
    assert result.code == "reviewer_uid_required"


# ── ④ confirm：owner / maintainer 责任身份分支 + 原 Verifier 路径保留 ───────


@pytest.mark.parametrize("status", ["resolved", "reviewed", "accepted"])
def test_developer_owner_confirms_from_every_pre_terminal_status(world: World, status: str):
    """developer 且是 issues.owner：resolved / reviewed / accepted 都能确认（覆盖门禁顺序）。"""
    iid = world.issue(status=status, owner=DEV, assignee=DEV, reviewer=REVIEWER, qa=QA_DEV)

    result = world.confirm(DEV, iid)

    assert result.ok, result.to_dict()
    assert result.data["status"] == "done"
    assert result.data["authz_action"] == "issue:confirm_owner"
    assert world.status(iid) == "done"


def test_developer_owner_can_confirm_even_with_gates_enabled(world: World):
    iid = world.issue(
        status="resolved",
        owner=DEV,
        assignee=DEV,
        reviewer=REVIEWER,
        qa=QA_DEV,
        review_policy="require",
        qa_policy="require",
        verifier=REVIEWER,
    )

    result = world.confirm(DEV, iid)

    assert result.ok, result.to_dict()
    assert result.data["status"] == "done"
    assert result.data["authz_action"] == "issue:confirm_owner"
    # 不伪造 verifier：列上原值留着，真正下确认的人看事件 actor
    assert result.data["verifier_uid"] == REVIEWER


def test_developer_without_owner_identity_cannot_confirm(world: World):
    iid = world.issue(status="resolved", owner=DEV, assignee=DEV, verifier=MAINT)

    result = world.confirm(DEV_OTHER, iid)

    assert not result.ok
    assert result.http_status == 403
    assert result.code == "not_verifier"
    assert world.status(iid) == "resolved"


def test_maintainer_confirms_without_being_in_the_chain(world: World):
    iid = world.issue(status="resolved", owner=DEV, assignee=DEV)

    result = world.confirm(MAINT, iid)

    assert result.ok, result.to_dict()
    assert result.data["status"] == "done"
    assert result.data["authz_action"] == "issue:confirm_maintainer"
    # 槽位原本没人 ⇒ 不伪造 verifier_uid
    assert result.data["verifier_uid"] == ""
    assert world.status(iid) == "done"


def test_maintainer_confirms_from_reviewed_when_gates_require_accepted(world: World):
    """门禁生效时原路径只认 accepted；maintainer 分支仍可从 reviewed 进 done。"""
    iid = world.issue(
        status="reviewed",
        owner=DEV,
        assignee=DEV,
        reviewer=REVIEWER,
        qa=QA_DEV,
        review_policy="require",
        qa_policy="require",
        verifier=QA_DEV,
    )

    result = world.confirm(MAINT, iid)

    assert result.ok, result.to_dict()
    assert result.data["status"] == "done"
    assert result.data["authz_action"] == "issue:confirm_maintainer"
    assert world.status(iid) == "done"


def test_existing_verifier_path_is_untouched(world: World):
    """原 Verifier 路径先判、逐字不变：authz_action 仍是 issue:confirm_verifier。"""
    iid = world.issue(status="resolved", owner=DEV, assignee=DEV, verifier=MAINT)

    result = world.confirm(MAINT, iid)

    assert result.ok, result.to_dict()
    assert result.data["status"] == "done"
    assert result.data["authz_action"] == "issue:confirm_verifier"
    assert result.data["verifier_uid"] == MAINT


def test_human_owner_confirmation_path_is_untouched(world: World):
    """个人模式（human_confirm）：人类 Issue owner 确认照旧。"""
    iid = world.issue(
        status="resolved",
        owner=HUMAN,
        assignee=DEV,
        completion_policy=lifecycle_policy.COMPLETION_POLICY_HUMAN_CONFIRM,
    )
    human_cred = subjects.Credential(HUMAN, key_label="k-human", authz_revision=1)

    result = commands.verify(
        human_cred, story_id=iid, decision="pass", evidence={"ok": True}
    )

    assert result.ok, result.to_dict()
    assert result.data["status"] == "done"
    assert result.data["verifier_uid"] == HUMAN
    assert result.data["authz_action"] == "issue:confirm_verifier"


@pytest.mark.parametrize("status", ["open", "in_progress"])
def test_open_and_in_progress_cannot_confirm_even_for_owner(world: World, status: str):
    iid = world.issue(status=status, owner=DEV, assignee=DEV)

    result = world.confirm(DEV, iid)

    assert not result.ok
    assert result.http_status == 409
    assert result.code == "invalid_transition"
    assert world.status(iid) == status


# ── ⑤ 打回（reopen）：resolved 认 reviewer，reviewed 认 qa，maintainer 不受限 ────


def test_reviewer_uid_can_reopen_resolved_issue(world: World):
    iid = world.issue(status="resolved", assignee=DEV, reviewer=REVIEWER, qa=QA_DEV)

    result = world.reopen(REVIEWER, iid)

    assert result.ok, result.to_dict()
    assert result.data["status"] == "reopen"
    assert result.data["authz_action"] == "issue:reopen_reviewer"
    assert world.status(iid) == "reopen"


def test_non_reviewer_developer_cannot_reopen_resolved_issue(world: World):
    iid = world.issue(status="resolved", assignee=DEV, reviewer=REVIEWER, qa=QA_DEV)

    result = world.reopen(DEV_OTHER, iid)

    assert not result.ok
    assert result.http_status == 409
    assert result.code == "verifier_required"
    assert world.status(iid) == "resolved"


def test_qa_uid_can_reopen_reviewed_issue(world: World):
    iid = world.issue(
        status="reviewed",
        assignee=DEV,
        reviewer=REVIEWER,
        qa=QA_DEV,
        review_policy="require",
        qa_policy="require",
    )

    result = world.reopen(QA_DEV, iid)

    assert result.ok, result.to_dict()
    assert result.data["status"] == "reopen"
    assert result.data["authz_action"] == "issue:reopen_qa"


def test_reviewer_cannot_reopen_reviewed_issue_that_is_past_review(world: World):
    iid = world.issue(
        status="reviewed",
        assignee=DEV,
        reviewer=REVIEWER,
        qa=QA_DEV,
        review_policy="require",
        qa_policy="require",
    )

    result = world.reopen(REVIEWER, iid)

    assert not result.ok
    assert result.http_status == 409
    assert result.code == "verifier_required"
    assert world.status(iid) == "reviewed"


def test_accepted_reopen_keeps_the_original_verifier_path(world: World):
    """``accepted -> reopen`` 不开放责任身份分支：qa_uid 的 developer 仍被拒。"""
    iid = world.issue(status="accepted", assignee=DEV, reviewer=REVIEWER, qa=QA_DEV)

    denied = world.reopen(QA_DEV, iid)
    assert not denied.ok
    assert denied.http_status == 409
    assert denied.code == "verifier_required"
    assert world.status(iid) == "accepted"

    # 原 Verifier 路径逐字不变
    iid2 = world.issue(status="accepted", assignee=DEV, verifier=MAINT)
    allowed = world.reopen(MAINT, iid2)
    assert allowed.ok, allowed.to_dict()
    assert allowed.data["status"] == "reopen"
    assert allowed.data["authz_action"] == "issue:confirm_verifier"
    assert allowed.data["verifier_uid"] == MAINT


def test_maintainer_reopens_without_responsibility_identity(world: World):
    iid = world.issue(status="resolved", assignee=DEV, reviewer=REVIEWER)

    result = world.reopen(MAINT, iid)

    assert result.ok, result.to_dict()
    assert result.data["status"] == "reopen"
    assert result.data["authz_action"] == "issue:reopen_maintainer"


def test_reopen_still_requires_a_reason(world: World):
    iid = world.issue(status="resolved", assignee=DEV, reviewer=REVIEWER)

    result = world.reopen(REVIEWER, iid, reason="")

    assert not result.ok
    assert result.http_status == 400
    assert result.code == "reason_required"
    assert world.status(iid) == "resolved"


def test_reopen_state_can_be_resolved_by_assignee(world: World):
    """独立 ``reopen`` 状态按 in_progress 同语义：assignee 可收口到 resolved。"""
    iid = world.issue(status="reopen", assignee=DEV)

    result = world.resolve(DEV, iid)

    assert result.ok, result.to_dict()
    assert result.data["status"] == "resolved"


# ── ⑥ 独立 reopen 状态（0.5.4 · #406）────────────────────────────────────────


def test_vocabulary_has_independent_reopen_state():
    """``reopen`` 是独立状态：可 start / resolve，不能直接 confirm（不能直接 done）。"""
    reopen_actions = [item["action"] for item in lifecycle_vocabulary.actions_for_status("reopen")]
    assert reopen_actions == ["start", "resolve"]
    assert "confirm" not in reopen_actions
    for status in ("resolved", "reviewed", "accepted"):
        targets = {
            item["action"]: item["to_status"]
            for item in lifecycle_vocabulary.actions_for_status(status)
        }
        assert targets["reopen"] == "reopen", status


def test_reopen_state_can_be_started_by_assignee(world: World):
    iid = world.issue(status="reopen", assignee=DEV)

    result = world.start(DEV, iid)

    assert result.ok, result.to_dict()
    assert result.data["status"] == "in_progress"
    assert world.status(iid) == "in_progress"


def test_reopen_state_start_denies_non_responsible_developer(world: World):
    iid = world.issue(status="reopen", assignee=DEV)

    result = world.start(DEV_OTHER, iid)

    assert not result.ok
    assert result.http_status == 403
    assert result.code == "forbidden_role"
    assert world.status(iid) == "reopen"


def test_reopen_state_start_allows_maintainer(world: World):
    iid = world.issue(status="reopen", assignee=DEV)

    result = world.start(MAINT, iid)

    assert result.ok, result.to_dict()
    assert world.status(iid) == "in_progress"


def test_reopen_state_resolve_denies_non_responsible_developer(world: World):
    iid = world.issue(status="reopen", assignee=DEV)

    result = world.resolve(DEV_OTHER, iid)

    assert not result.ok
    assert result.http_status == 403
    assert result.code == "forbidden_role"
    assert world.status(iid) == "reopen"


def test_reopen_state_resolve_still_enforces_completion_guard(world: World):
    """reopen → resolved 仍走完成守卫：Task 没完成 ⇒ 409 ``tasks_not_resolved``。"""
    created = commands.create_issue(
        world.cred[DEV],
        project_id=PRJ,
        title="返工中的 Issue",
        content="c",
        flow="coding-flow",
        phases=[{"key": "build", "title": "build", "tasks": [{"title": "t1"}]}],
    )
    assert created.ok, created.to_dict()
    iid = str(created.data["issue_id"])
    world.conn.execute("UPDATE issues SET status = 'reopen' WHERE id = ?", (iid,))
    world.conn.commit()

    result = world.resolve(MAINT, iid)

    assert not result.ok
    assert result.http_status == 409
    assert result.code == "tasks_not_resolved"
    assert world.status(iid) == "reopen"


@pytest.mark.parametrize("uid", [DEV, MAINT])
def test_reopen_state_cannot_confirm_directly(world: World, uid: str):
    """``reopen`` 不能直接 done：owner developer / maintainer 都被 invalid_transition 挡住。"""
    iid = world.issue(status="reopen", owner=DEV, assignee=DEV)

    result = world.confirm(uid, iid)

    assert not result.ok
    assert result.http_status == 409
    assert result.code == "invalid_transition"
    assert world.status(iid) == "reopen"


# ── ⑦ 幂等重放 + 事件 actor 记实际执行人（0.5.4 · #406）──────────────────────


def _events(world: World, issue_id: str, action: str = "") -> list[dict]:
    """该 Issue 的 domain_events（按 id 升序）：action / actor_uid / payload。"""
    sql = "SELECT action, actor_uid, payload_json FROM domain_events WHERE resource_id = ?"
    params: list = [issue_id]
    if action:
        sql += " AND action = ?"
        params.append(action)
    rows = world.conn.execute(sql + " ORDER BY id ASC", tuple(params)).fetchall()
    return [
        {
            "action": row["action"],
            "actor_uid": row["actor_uid"],
            "payload": json.loads(row["payload_json"] or "{}"),
        }
        for row in rows
    ]


def test_owner_confirmation_replay_with_existing_verifier_is_idempotent(world: World):
    """``verifier_uid`` 非空（旧 Verifier 原样保留）+ owner 确认 ⇒ 同人同证据重放 changed=False。"""
    iid = world.issue(status="resolved", owner=DEV, assignee=DEV, verifier=REVIEWER)

    first = world.confirm(DEV, iid)
    assert first.ok, first.to_dict()
    assert first.data["status"] == "done"
    assert first.data["changed"] is True
    assert first.data["authz_action"] == "issue:confirm_owner"

    replay = world.confirm(DEV, iid)

    assert replay.ok, replay.to_dict()
    assert replay.data["status"] == "done"
    assert replay.data["changed"] is False
    assert replay.data["revision"] == first.data["revision"]
    assert replay.data["verifier_uid"] == REVIEWER
    assert world.row(iid)["verifier_uid"] == REVIEWER
    # 幂等重放不写第二条 done 事件
    assert len(_events(world, iid, "issue.done")) == 1


@pytest.mark.parametrize("verifier", ["", REVIEWER])
def test_maintainer_confirmation_replay_is_idempotent(world: World, verifier: str):
    """maintainer 责任身份分支确认 ⇒ 同一人同证据重放 changed=False（槽位原值不动）。"""
    iid = world.issue(status="resolved", owner=DEV, assignee=DEV, verifier=verifier)

    first = world.confirm(MAINT, iid)
    assert first.ok, first.to_dict()
    assert first.data["authz_action"] == "issue:confirm_maintainer"
    assert first.data["changed"] is True

    replay = world.confirm(MAINT, iid)

    assert replay.ok, replay.to_dict()
    assert replay.data["changed"] is False
    assert replay.data["verifier_uid"] == verifier
    assert world.row(iid)["verifier_uid"] == verifier
    assert world.status(iid) == "done"
    assert len(_events(world, iid, "issue.done")) == 1


def test_replay_by_another_confirmer_is_still_already_terminal(world: World):
    """同一证据但换了个人重放 ⇒ 不是「同一次确认」，仍 409 already_terminal。"""
    iid = world.issue(status="resolved", owner=DEV, assignee=DEV, verifier=REVIEWER)
    assert world.confirm(DEV, iid).ok

    other = world.confirm(MAINT, iid)

    assert not other.ok
    assert other.http_status == 409
    assert other.code == "already_terminal"
    assert world.status(iid) == "done"


def test_verifier_path_replay_still_succeeds_and_non_verifier_is_rejected(world: World):
    """原 Verifier 路径的严格比对不变：本人重放成功，非 verifier 仍被拒。"""
    iid = world.issue(status="resolved", owner=DEV, assignee=DEV, verifier=MAINT)

    first = world.confirm(MAINT, iid)
    assert first.ok, first.to_dict()
    assert first.data["authz_action"] == "issue:confirm_verifier"

    replay = world.confirm(MAINT, iid)
    assert replay.ok, replay.to_dict()
    assert replay.data["changed"] is False
    assert replay.data["verifier_uid"] == MAINT

    # REPORTER 既不是 verifier 也没有责任身份 ⇒ 严格比对判否
    denied = world.confirm(REPORTER, iid)
    assert not denied.ok
    assert denied.http_status == 409
    assert denied.code == "already_terminal"
    assert world.status(iid) == "done"


def test_human_owner_path_replay_still_succeeds(world: World):
    """个人模式（human_confirm）：人类 Issue owner 重放同证据仍 changed=False。"""
    iid = world.issue(
        status="resolved",
        owner=HUMAN,
        assignee=DEV,
        completion_policy=lifecycle_policy.COMPLETION_POLICY_HUMAN_CONFIRM,
    )
    human_cred = subjects.Credential(HUMAN, key_label="k-human", authz_revision=1)

    first = commands.verify(
        human_cred, story_id=iid, decision="pass", evidence={"ok": True}
    )
    assert first.ok, first.to_dict()
    assert first.data["authz_action"] == "issue:confirm_verifier"

    replay = commands.verify(
        human_cred, story_id=iid, decision="pass", evidence={"ok": True}
    )

    assert replay.ok, replay.to_dict()
    assert replay.data["changed"] is False
    assert replay.data["verifier_uid"] == HUMAN


def test_owner_confirmation_event_actor_is_the_actual_confirmer(world: World):
    """``verifier_uid=REVIEWER`` 但实际由 owner DEV 确认 ⇒ 事件 actor / 跳过留痕都是 DEV。"""
    iid = world.issue(
        status="resolved",
        owner=DEV,
        assignee=DEV,
        verifier=REVIEWER,
        review_policy="skip",
        qa_policy="skip",
    )

    result = world.confirm(DEV, iid)
    assert result.ok, result.to_dict()

    done = _events(world, iid, "issue.done")
    assert len(done) == 1
    assert done[0]["actor_uid"] == DEV
    assert done[0]["payload"]["confirmed_by"] == DEV
    assert done[0]["payload"]["authz_action"] == "issue:confirm_owner"
    assert done[0]["payload"]["verifier_uid"] == REVIEWER
    # 非代理调用不该凭空多出 ``effective_uid``（账本的「生效身份」不能是旧 verifier）
    assert "effective_uid" not in done[0]["payload"]
    # 槽位原值保留，不伪造
    assert world.row(iid)["verifier_uid"] == REVIEWER
    # 门禁跳过留痕也记实际执行人
    skipped = _events(world, iid, "issue.gate_skipped")
    assert skipped, "门禁未生效时应补记 skipped"
    assert {event["actor_uid"] for event in skipped} == {DEV}
    assert {event["payload"]["decided_by"] for event in skipped} == {DEV}


def test_maintainer_confirmation_event_actor_is_the_maintainer(world: World):
    """maintainer 责任身份分支确认 ⇒ 事件 actor / confirmed_by 是 maintainer，不是旧 verifier。"""
    iid = world.issue(
        status="resolved",
        owner=DEV,
        assignee=DEV,
        verifier=REVIEWER,
        review_policy="skip",
        qa_policy="skip",
    )

    result = world.confirm(MAINT, iid)
    assert result.ok, result.to_dict()

    done = _events(world, iid, "issue.done")
    assert len(done) == 1
    assert done[0]["actor_uid"] == MAINT
    assert done[0]["payload"]["confirmed_by"] == MAINT
    assert done[0]["payload"]["authz_action"] == "issue:confirm_maintainer"
    assert done[0]["payload"]["verifier_uid"] == REVIEWER
    assert "effective_uid" not in done[0]["payload"]
    assert world.row(iid)["verifier_uid"] == REVIEWER
    skipped = _events(world, iid, "issue.gate_skipped")
    assert skipped
    assert {event["actor_uid"] for event in skipped} == {MAINT}
    assert {event["payload"]["decided_by"] for event in skipped} == {MAINT}


def test_reopen_event_actor_is_the_actual_decider(world: World):
    """``verifier_uid=REVIEWER`` 但实际由 maintainer 打回 ⇒ 事件 actor / reopened_by 是 maintainer。"""
    iid = world.issue(
        status="resolved", owner=DEV, assignee=DEV, verifier=REVIEWER, reviewer=REVIEWER
    )

    result = world.reopen(MAINT, iid, reason="返工")

    assert result.ok, result.to_dict()
    assert result.data["authz_action"] == "issue:reopen_maintainer"
    reopened = _events(world, iid, "issue.reopened")
    assert len(reopened) == 1
    assert reopened[0]["actor_uid"] == MAINT
    assert reopened[0]["payload"]["reopened_by"] == MAINT
    assert reopened[0]["payload"]["authz_action"] == "issue:reopen_maintainer"
    assert "effective_uid" not in reopened[0]["payload"]
    assert world.row(iid)["verifier_uid"] == REVIEWER


def test_confirm_event_actor_without_audit_uid_is_the_actual_confirmer(world: World):
    """直接走生命周期服务（不给 ``audit_actor_uid``）：事件 actor 仍只能是实际确认人。"""
    from shepherd.flow import lifecycle_actions as la

    iid = world.issue(status="resolved", owner=DEV, assignee=DEV, verifier=REVIEWER)

    result = la.confirm_done(
        world.conn,
        iid,
        actor_uid=DEV,
        project_role="developer",
        effective_uid=DEV,
        evidence={"cmd": "pytest"},
    )

    assert result["authz_action"] == "issue:confirm_owner"
    assert result["verifier_uid"] == REVIEWER
    done = _events(world, iid, "issue.done")
    assert len(done) == 1
    assert done[0]["actor_uid"] == DEV
    assert done[0]["payload"]["confirmed_by"] == DEV
    assert "effective_uid" not in done[0]["payload"]


def test_reopen_event_actor_without_audit_uid_is_the_actual_decider(world: World):
    """直接走生命周期服务（不给 ``audit_actor_uid``）：打回事件 actor 是实际执行人，不是旧 verifier。"""
    from shepherd.flow import lifecycle_actions as la

    iid = world.issue(
        status="resolved", owner=DEV, assignee=DEV, verifier=REVIEWER, reviewer=REVIEWER
    )

    result = la.reopen_resolved(
        world.conn,
        iid,
        actor_uid=MAINT,
        project_role="maintainer",
        effective_uid=MAINT,
        reason="返工",
    )

    assert result["authz_action"] == "issue:reopen_maintainer"
    assert result["verifier_uid"] == REVIEWER
    reopened = _events(world, iid, "issue.reopened")
    assert len(reopened) == 1
    assert reopened[0]["actor_uid"] == MAINT
    assert reopened[0]["payload"]["reopened_by"] == MAINT
    assert "effective_uid" not in reopened[0]["payload"]
