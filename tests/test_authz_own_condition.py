"""own / assignee 条件层（#265）—— ``flow.authz`` 条件函数 + 命令接线。

范围（卡片 #265）：

1. ``authz`` 在角色门槛之上加一层很薄的 ``own`` 条件检查：动作是「角色门槛 +
   条件」双判，不破坏 ``ROLE_ORDER`` 比较模型；
2. 新增 ``issue:start_own`` / ``issue:resolve_own`` / ``issue:assign_own``；
3. 条件口径：start_own / resolve_own = 当前 Assignee 或持有该 Issue 下任一活跃
   Task claim；assign_own = 当前 Assignee（转交）；
4. maintainer 及以上原有权限不变；无关 developer 403 ``forbidden_role``；
   成功事件 payload 带 ``authz_action`` 供审计；
5. 不绕过生命周期守卫 / 主 Flow 守卫。

定向测试（不跑全量、不起网关）。
"""

from __future__ import annotations

import sqlite3

import _flow_foundation_db as fx
import pytest

from shepherd.flow import authz, commands, events, grant_policy, subjects

PRJ = "prj-own"
OWNER = "human-h1"
DEV = "agent-a"    # developer（经办人候选）
DEV2 = "agent-b"   # developer（转交目标 / 另一个 claim 持有者）
DEV3 = "agent-g"   # developer（无关的第三人）
MAINT = "agent-m"  # maintainer
REPORTER = "agent-r"  # reporter


@pytest.fixture()
def world(tmp_path, monkeypatch):
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(tmp_path / "absent-identity.db"))
    path = tmp_path / "own-condition.db"
    conn = fx.make_db(path)
    fx.add_project(conn, PRJ)
    # 0.6.0 · #408：本文件既有用例断言「过租 claim 不再满足 authorize」的旧语义 —— 现为
    # 显式 opt-in 的 claim_lease_expiry='lazy'；默认 off 见 tests/test_claim_lease_expiry.py
    conn.execute("UPDATE projects SET claim_lease_expiry = 'lazy' WHERE id = ?", (PRJ,))
    conn.commit()
    fx.add_account(conn, DEV, owner_uid=OWNER)
    fx.add_account(conn, DEV2, owner_uid=OWNER)
    fx.add_account(conn, DEV3, owner_uid=OWNER)
    fx.add_account(conn, MAINT, owner_uid=OWNER)
    fx.add_account(conn, REPORTER, owner_uid=OWNER)
    fx.add_account(conn, OWNER, kind="human")
    fx.bind_agent(DEV, OWNER)
    fx.bind_agent(DEV2, OWNER)
    fx.bind_agent(DEV3, OWNER)
    fx.bind_agent(MAINT, OWNER)
    fx.bind_agent(REPORTER, OWNER)
    # add_member 必须在 bind_agent 之后（夹具在已绑定时补 self 授权）
    fx.add_member(conn, DEV, "developer", project_id=PRJ)
    fx.add_member(conn, DEV2, "developer", project_id=PRJ)
    fx.add_member(conn, DEV3, "developer", project_id=PRJ)
    fx.add_member(conn, MAINT, "maintainer", project_id=PRJ)
    fx.add_member(conn, REPORTER, "reporter", project_id=PRJ)
    fx.add_member(conn, OWNER, "owner", project_id=PRJ)
    yield World(conn, str(path))
    conn.close()


class World:
    def __init__(self, conn: sqlite3.Connection, path: str) -> None:
        self.conn = conn
        self.path = path
        self.cred = {
            uid: subjects.Credential(uid, key_label=f"k-{uid}", authz_revision=1, owner_uid=OWNER)
            for uid in (DEV, DEV2, DEV3, MAINT, REPORTER)
        }

    # ── 造数据 ────────────────────────────────────────────────
    def issue(self) -> str:
        """建一条带一个 Task 的 Issue（open，未开始）。"""
        result = commands.create_issue(
            self.cred[DEV],
            project_id=PRJ,
            title="own 条件",
            content="c",
            flow="coding-flow",
            phases=[{"key": "build", "title": "build", "tasks": [{"title": "t1"}]}],
        )
        assert result.ok, result.to_dict()
        return str(result.data["issue_id"])

    def task_of(self, issue_id: str) -> str:
        row = self.conn.execute(
            "SELECT id FROM flow_tasks WHERE issue_id = ? ORDER BY sequence LIMIT 1",
            (issue_id,),
        ).fetchone()
        assert row is not None, issue_id
        return str(row[0])

    def claim(self, uid: str, task_id: str) -> str:
        result = commands.claim(self.cred[uid], task_id=task_id, lease_seconds=120)
        assert result.ok and result.http_status == 201, result.to_dict()
        return str(result.data["claim_id"])

    def reopen(self, issue_id: str) -> None:
        """把 Issue 置为 ``reopen``。

        0.8.2 · #540 的 Issue 状态投影只写 ``open`` / ``assigned`` / ``in_progress``；
        ``reopen`` 不在受管态里，claim 后仍是 ``reopen`` ⇒ 显式 ``start`` 还是真实迁移，
        可以测「活跃 claim 经 ``issue:start_own`` 通道」这条路径。
        """
        self.conn.execute("UPDATE issues SET status = 'reopen' WHERE id = ?", (issue_id,))
        self.conn.commit()

    def expire(self, task_id: str) -> None:
        self.conn.execute(
            "UPDATE task_claims SET lease_expires_at_ms = 1 "
            "WHERE task_id = ? AND state = 'active'",
            (task_id,),
        )
        self.conn.commit()

    def start(self, uid: str, issue_id: str, **kwargs):
        return commands.start(self.cred[uid], story_id=issue_id, **kwargs)

    def complete(self, uid: str, issue_id: str, **kwargs):
        return commands.complete(self.cred[uid], story_id=issue_id, **kwargs)

    def assign(self, uid: str, issue_id: str, target, **kwargs):
        return commands.assign_issue(
            self.cred[uid], issue_id=issue_id, assignee_uid=target, **kwargs
        )

    # ── 查数据 ────────────────────────────────────────────────
    def row(self, issue_id: str) -> sqlite3.Row:
        row = self.conn.execute("SELECT * FROM issues WHERE id = ?", (issue_id,)).fetchone()
        assert row is not None, issue_id
        return row

    def events(self, issue_id: str, action: str | None = None) -> list:
        rows = [
            e
            for e in events.list_after(0, conn=self.conn)
            if e.resource_id == issue_id and (action is None or e.action == action)
        ]
        return rows

    def resolve_task(self, task_id: str) -> None:
        self.conn.execute("UPDATE flow_tasks SET status = 'resolved' WHERE id = ?", (task_id,))
        self.conn.commit()


# ══════════════════════════════════════════════════════════════════════════
# A. authz 条件层（纯函数）
# ══════════════════════════════════════════════════════════════════════════

def test_condition_actions_are_developer_tier_and_role_order_is_untouched():
    """新增动作只进 ACTION_MIN_ROLE，不新增角色、不改 ROLE_ORDER 比较模型。"""
    assert authz.ROLE_ORDER == {
        "reporter": 1,
        "developer": 2,
        "maintainer": 3,
        "owner": 4,
    }
    for action in ("issue:start_own", "issue:resolve_own", "issue:assign_own",
                   "issue:append_task_own", "task:cancel_own", "task:refuse_own",
                   # ⚠️ 契约变更（0.5.3 · #401）：Task 标题编辑的 own 条件动作
                   "task:update_own"):
        assert authz.ACTION_MIN_ROLE[action] == "developer"
        assert action in authz.OWN_CONDITION_ACTIONS
    assert set(authz.CLAIM_GRANTED_ACTIONS) == {
        "issue:start_own",
        "issue:resolve_own",
        # 0.4.0 · #284：Task 生命周期三动作的条件口径同 issue:resolve_own
        "issue:append_task_own",
        "task:cancel_own",
        "task:refuse_own",
        # 0.5.3 · #401：Task 标题编辑（Issue 经办人 / 活跃 claim holder 也算资格）
        "task:update_own",
    }
    # 0.5.3 · #401：`task:update_own` 额外接受**该 Task 自己的 assignee**
    # （per-task 身份，不是 Issue 级身份）⇒ 单独一个集合，不混进上面那张。
    assert set(authz.TASK_ASSIGNEE_GRANTED_ACTIONS) == {"task:update_own"}
    # 授权映射与角色门槛同源：干活动作 → task:work（self / owner 变体）
    for action in ("issue:start_own", "issue:resolve_own", "issue:assign_own",
                   "issue:append_task_own", "task:cancel_own", "task:refuse_own",
                   "task:update_own"):
        assert grant_policy.scope_for_action(action) == "task:work"
        assert grant_policy.scope_for_action(action, "owner") == "task:work:owner"


def test_may_own_assignee_is_allowed_and_role_gate_still_applies(world):
    issue_id = world.issue()
    world.conn.execute("UPDATE issues SET assignee = ? WHERE id = ?", (DEV, issue_id))
    world.conn.commit()

    allowed = authz.may_own(DEV, PRJ, "issue:start_own", issue_id=issue_id, conn=world.conn)
    assert allowed.allowed and allowed.role == "developer"

    # 无关 developer：角色够、条件不够 ⇒ forbidden_role（403）
    denied = authz.may_own(DEV3, PRJ, "issue:start_own", issue_id=issue_id, conn=world.conn)
    assert not denied.allowed and denied.code == authz.CODE_FORBIDDEN_ROLE

    # assignee 是 reporter：条件满足也要先过角色门槛
    world.conn.execute("UPDATE issues SET assignee = ? WHERE id = ?", (REPORTER, issue_id))
    world.conn.commit()
    role_denied = authz.may_own(
        REPORTER, PRJ, "issue:start_own", issue_id=issue_id, conn=world.conn
    )
    assert not role_denied.allowed and role_denied.code == authz.CODE_FORBIDDEN_ROLE


def test_may_own_start_own_accepts_active_claim_holder(world):
    """活跃 claim 满足 own 条件（口径 3）：经办人是别人时，claim 持有者仍可 start。

    注：0.4.0 First Owner 之后，首个 claim 会顺带把 assignee 设为领取者 ⇒ 要单测
    「active_claim」这条口径，必须先让 Issue 有别人的 assignee（claim 才不会改它）。
    """
    issue_id = world.issue()
    world.conn.execute("UPDATE issues SET assignee = ? WHERE id = ?", (DEV2, issue_id))
    world.conn.commit()
    task_id = world.task_of(issue_id)
    world.claim(DEV, task_id)
    assert world.row(issue_id)["assignee"] == DEV2

    decision = authz.may_own(
        DEV, PRJ, "issue:start_own", issue_id=issue_id, conn=world.conn
    )
    assert decision.allowed, decision
    assert "active_claim" in decision.detail


def test_assign_own_rejects_claim_holder_when_not_assignee(world):
    """assign_own 的条件只看当前 Assignee —— 持 claim 的人不能转交别人的单。"""
    issue_id = world.issue()
    world.conn.execute("UPDATE issues SET assignee = ? WHERE id = ?", (DEV2, issue_id))
    world.conn.commit()
    task_id = world.task_of(issue_id)
    world.claim(DEV, task_id)
    assert world.row(issue_id)["assignee"] == DEV2

    decision = authz.may_own(
        DEV, PRJ, "issue:assign_own", issue_id=issue_id, conn=world.conn
    )
    assert not decision.allowed and decision.code == authz.CODE_FORBIDDEN_ROLE


def test_expired_or_released_claim_does_not_satisfy_condition(world):
    issue_id = world.issue()
    world.conn.execute("UPDATE issues SET assignee = ? WHERE id = ?", (DEV2, issue_id))
    world.conn.commit()
    task_id = world.task_of(issue_id)
    world.claim(DEV, task_id)
    world.expire(task_id)
    expired = authz.own_condition(
        DEV, PRJ, "issue:resolve_own", issue_id=issue_id, conn=world.conn
    )
    assert not expired.allowed

    # 另一条：领取后释放 ⇒ 不再是活跃 claim
    issue2 = world.issue()
    world.conn.execute("UPDATE issues SET assignee = ? WHERE id = ?", (DEV2, issue2))
    world.conn.commit()
    task2 = world.task_of(issue2)
    claim_id = world.claim(DEV, task2)
    released = commands.release_claim(world.cred[DEV], claim_id=claim_id, reason="released")
    assert released.ok, released.to_dict()
    after = authz.own_condition(
        DEV, PRJ, "issue:resolve_own", issue_id=issue2, conn=world.conn
    )
    assert not after.allowed


def test_claim_on_another_issue_does_not_satisfy_condition(world):
    issue_ids = world.issue()
    other = world.issue()
    world.claim(DEV, world.task_of(other))

    decision = authz.own_condition(
        DEV, PRJ, "issue:start_own", issue_id=issue_ids, conn=world.conn
    )
    assert not decision.allowed


def test_own_condition_fails_closed_on_unknown_action_missing_issue_and_wrong_project(world):
    issue_id = world.issue()
    unknown = authz.own_condition(
        DEV, PRJ, "issue:start", issue_id=issue_id, conn=world.conn
    )
    assert not unknown.allowed and unknown.code == authz.CODE_UNKNOWN_ACTION

    missing = authz.own_condition(
        DEV, PRJ, "issue:start_own", issue_id="no-such-issue", conn=world.conn
    )
    assert not missing.allowed and missing.code == authz.CODE_FORBIDDEN_ROLE

    wrong_project = authz.own_condition(
        DEV, "prj-other", "issue:start_own", issue_id=issue_id, conn=world.conn
    )
    assert not wrong_project.allowed

    empty = authz.own_condition("", PRJ, "issue:start_own", issue_id=issue_id, conn=world.conn)
    assert not empty.allowed and empty.code == authz.CODE_INVALID_ARGUMENT


# ══════════════════════════════════════════════════════════════════════════
# B. 命令接线 · start / resolve
# ══════════════════════════════════════════════════════════════════════════

def test_developer_with_active_claim_can_start_own_issue(world):
    """活跃 claim 持有者经 ``issue:start_own`` 通道 start 自己的 Issue。

    ⚠️ 契约变更（0.8.2 · #540）：``claim`` 同事务的 Issue 状态投影已把受管态
    （``open`` / ``assigned``）的 Issue 推到 ``in_progress`` ⇒ 受管态上再 start 只是幂等
    no-op（``changed=false``、不写 ``issue.started``）。claim-own 通道的 ``start`` 在
    ``reopen`` 上仍是真实迁移（投影不碰 ``reopen``）——本用例从那里验证该通道。
    """
    issue_id = world.issue()
    world.reopen(issue_id)
    world.claim(DEV, world.task_of(issue_id))
    assert world.row(issue_id)["status"] == "reopen", "投影不碰 reopen"

    result = world.start(DEV, issue_id)
    assert result.ok, result.to_dict()
    assert result.data["status"] == "in_progress"
    assert result.data["changed"] is True
    assert world.row(issue_id)["status"] == "in_progress"

    started = world.events(issue_id, "issue.started")
    assert len(started) == 1
    assert started[0].payload["authz_action"] == "issue:start_own"
    assert started[0].actor_uid == DEV


def test_developer_without_claim_is_denied_and_nothing_changes(world):
    issue_id = world.issue()
    before_rev = int(world.row(issue_id)["revision"])

    result = world.start(DEV, issue_id)
    assert not result.ok
    assert result.http_status == 403
    assert result.code == "forbidden_role"
    assert world.row(issue_id)["status"] == "open"
    assert int(world.row(issue_id)["revision"]) == before_rev
    assert world.events(issue_id, "issue.started") == []
    # 审计：拒绝理由落在 own/assignee 条件层（failed_level + checks 可定位）
    assert result.data["failed_level"] == subjects.LEVEL_PROJECT_AUTHORIZED
    assert result.data["project_id"] == PRJ
    denied_checks = [
        c for c in result.data["checks"]
        if not c["ok"] and c["details"].get("condition") == "own_or_assignee"
    ]
    assert len(denied_checks) == 1
    assert denied_checks[0]["code"] == "forbidden_role"


def test_other_developers_claim_does_not_authorize_start(world):
    issue_id = world.issue()
    world.claim(DEV2, world.task_of(issue_id))
    # 0.8.2 · #540：别人 claim 的同一事务把 Issue 投影到 in_progress（无 issue.started 事件）
    assert world.row(issue_id)["status"] == "in_progress"

    result = world.start(DEV, issue_id)
    assert not result.ok and result.http_status == 403
    assert world.row(issue_id)["status"] == "in_progress"
    assert world.events(issue_id, "issue.started") == []


def test_expired_claim_does_not_authorize_start(world):
    issue_id = world.issue()
    world.conn.execute("UPDATE issues SET assignee = ? WHERE id = ?", (DEV2, issue_id))
    world.conn.commit()
    task_id = world.task_of(issue_id)
    world.claim(DEV, task_id)
    # 0.8.2 · #540：claim 已把 Issue 投影到 in_progress；租约过期是惰性判定（只在下一个
    # 投影触发点才回落），所以此刻状态仍是 in_progress，与「无权 start」不矛盾。
    world.expire(task_id)

    result = world.start(DEV, issue_id)
    assert not result.ok and result.http_status == 403
    assert world.row(issue_id)["status"] == "in_progress"
    assert world.events(issue_id, "issue.started") == []


def test_claim_on_other_issue_does_not_authorize_start(world):
    issue_id = world.issue()
    other = world.issue()
    world.claim(DEV, world.task_of(other))

    result = world.start(DEV, issue_id)
    assert not result.ok and result.http_status == 403


def test_reporter_cannot_start_even_when_assignee(world):
    issue_id = world.issue()
    world.conn.execute("UPDATE issues SET assignee = ? WHERE id = ?", (REPORTER, issue_id))
    world.conn.commit()

    result = world.start(REPORTER, issue_id)
    assert not result.ok and result.http_status == 403
    assert result.code == "forbidden_role"
    assert world.row(issue_id)["status"] == "open"


def test_developer_with_active_claim_can_resolve_own_issue(world):
    issue_id = world.issue()
    task_id = world.task_of(issue_id)
    world.claim(DEV, task_id)
    started = world.start(DEV, issue_id)
    assert started.ok, started.to_dict()
    world.resolve_task(task_id)

    result = world.complete(DEV, issue_id)
    assert result.ok, result.to_dict()
    assert result.data["status"] == "resolved"
    assert world.row(issue_id)["status"] == "resolved"

    resolved = world.events(issue_id, "issue.resolved")
    assert len(resolved) == 1
    assert resolved[0].payload["authz_action"] == "issue:resolve_own"
    alias = world.events(issue_id, "story.completed")
    assert len(alias) == 1 and alias[0].payload["authz_action"] == "issue:resolve_own"


def test_developer_without_claim_cannot_resolve(world):
    issue_id = world.issue()
    world.conn.execute("UPDATE issues SET assignee = ? WHERE id = ?", (DEV2, issue_id))
    world.conn.commit()
    task_id = world.task_of(issue_id)
    world.claim(DEV, task_id)
    assert world.start(DEV, issue_id).ok
    world.resolve_task(task_id)
    # 释放 claim：不再有活跃 claim ⇒ 无权 resolve
    claim = world.conn.execute(
        "SELECT claim_id FROM task_claims WHERE task_id = ? AND state = 'active'",
        (task_id,),
    ).fetchone()
    released = commands.release_claim(
        world.cred[DEV], claim_id=str(claim["claim_id"]), reason="released"
    )
    assert released.ok, released.to_dict()

    result = world.complete(DEV, issue_id)
    assert not result.ok and result.http_status == 403
    # 0.8.2 · #540：release_claim 是「放回待领」类触发（allow_downgrade）⇒ 唯一 claim
    # 释放后没有 in_progress / assigned 任务，Issue 按聚合降回 open。
    assert world.row(issue_id)["status"] == "open"


def test_resolve_own_still_enforces_resolution_guard(world):
    """不绕过 tasks/gates：Task 未 resolved ⇒ 有 claim 也不能 resolve。"""
    issue_id = world.issue()
    task_id = world.task_of(issue_id)
    world.claim(DEV, task_id)
    assert world.start(DEV, issue_id).ok

    result = world.complete(DEV, issue_id)
    assert not result.ok
    assert result.code == "tasks_not_resolved"
    assert world.row(issue_id)["status"] == "in_progress"
    assert world.events(issue_id, "issue.resolved") == []


def test_assignee_developer_can_resolve_without_claim(world):
    """当前 Assignee 是条件的第一口径：没有 claim 也能 start / resolve。"""
    issue_id = world.issue()
    task_id = world.task_of(issue_id)
    world.conn.execute("UPDATE issues SET assignee = ? WHERE id = ?", (DEV, issue_id))
    world.conn.commit()

    started = world.start(DEV, issue_id)
    assert started.ok, started.to_dict()
    world.resolve_task(task_id)
    resolved = world.complete(DEV, issue_id)
    assert resolved.ok, resolved.to_dict()
    assert world.events(issue_id, "issue.resolved")[0].payload["authz_action"] == (
        "issue:resolve_own"
    )


# ══════════════════════════════════════════════════════════════════════════
# C. 命令接线 · assign（转交）
# ══════════════════════════════════════════════════════════════════════════

def test_assignee_developer_can_hand_over_assignee(world):
    issue_id = world.issue()
    first = world.assign(MAINT, issue_id, DEV, reason="指派")
    assert first.ok, first.to_dict()

    handover = world.assign(DEV, issue_id, DEV2, reason="转交")
    assert handover.ok, handover.to_dict()
    assert handover.data["assignee"] == DEV2
    assert handover.data["previous_assignee"] == DEV
    row = world.row(issue_id)
    assert row["assignee"] == DEV2
    assert row["assigner_uid"] == DEV

    assigned = world.events(issue_id, "issue.assigned")
    assert len(assigned) == 2
    assert assigned[0].payload["authz_action"] == "issue:assign"
    assert assigned[1].payload["authz_action"] == "issue:assign_own"
    assert assigned[1].payload["from_uid"] == DEV
    assert assigned[1].payload["to_uid"] == DEV2

    # 转交后不再是经办人 ⇒ 不能再次转交
    again = world.assign(DEV, issue_id, DEV3)
    assert not again.ok and again.http_status == 403
    assert world.row(issue_id)["assignee"] == DEV2


def test_claim_holder_who_is_not_assignee_cannot_assign(world):
    issue_id = world.issue()
    world.claim(DEV, world.task_of(issue_id))
    assert world.assign(MAINT, issue_id, DEV2).ok

    result = world.assign(DEV, issue_id, DEV3)
    assert not result.ok and result.http_status == 403
    assert result.code == "forbidden_role"
    assert world.row(issue_id)["assignee"] == DEV2


def test_assignee_developer_cannot_unassign(world):
    """撤销指派（空 assignee_uid）是调度动作，仍归 maintainer。"""
    issue_id = world.issue()
    assert world.assign(MAINT, issue_id, DEV).ok

    result = world.assign(DEV, issue_id, "")
    assert not result.ok and result.http_status == 403
    assert result.code == "forbidden_role"
    assert world.row(issue_id)["assignee"] == DEV


def test_assign_own_target_must_be_project_member(world):
    issue_id = world.issue()
    assert world.assign(MAINT, issue_id, DEV).ok

    result = world.assign(DEV, issue_id, "ghost-not-member")
    assert not result.ok
    assert world.row(issue_id)["assignee"] == DEV


# ══════════════════════════════════════════════════════════════════════════
# D. maintainer 原权限不变（角色通道）
# ══════════════════════════════════════════════════════════════════════════

def test_maintainer_start_resolve_and_assign_keep_role_channel(world):
    issue_id = world.issue()
    task_id = world.task_of(issue_id)

    started = world.start(MAINT, issue_id)
    assert started.ok, started.to_dict()
    assert world.events(issue_id, "issue.started")[0].payload["authz_action"] == (
        "task:update_status"
    )

    world.resolve_task(task_id)
    resolved = world.complete(MAINT, issue_id)
    assert resolved.ok, resolved.to_dict()
    assert world.events(issue_id, "issue.resolved")[0].payload["authz_action"] == (
        "task:update_status"
    )

    assigned = world.assign(MAINT, issue_id, DEV)
    assert assigned.ok, assigned.to_dict()
    assert world.events(issue_id, "issue.assigned")[0].payload["authz_action"] == (
        "issue:assign"
    )

    # maintainer 仍可撤销指派
    unassigned = world.assign(MAINT, issue_id, "")
    assert unassigned.ok, unassigned.to_dict()
    assert world.row(issue_id)["assignee"] == ""
    assert world.events(issue_id, "issue.unassigned")[0].payload["authz_action"] == (
        "issue:assign"
    )


def test_developer_with_default_grants_only_can_start_via_own_condition(world):
    """默认 developer 授权（无 task:manage）—— 高档动作报 grant_missing 也回落到 own 层。"""
    # 先 add_member 再 bind_agent：夹具只在「绑定时补全 self 授权」，
    # 这个顺序留下的就是 DEFAULT_SELF_GRANTS（含 task:work、不含 task:manage）。
    fx.add_member(world.conn, "agent-d", "developer", project_id=PRJ)
    fx.add_account(world.conn, "agent-d", owner_uid=OWNER)
    fx.bind_agent("agent-d", OWNER)
    cred = subjects.Credential(
        "agent-d", key_label="k-d", authz_revision=1, owner_uid=OWNER
    )
    issue_id = world.issue()
    world.reopen(issue_id)  # 0.8.2 · #540：受管态上 claim 已直接投影 in_progress，start 无迁移可做
    task_id = world.task_of(issue_id)
    claimed = commands.claim(cred, task_id=task_id, lease_seconds=120)
    assert claimed.ok, claimed.to_dict()

    started = commands.start(cred, story_id=issue_id)
    assert started.ok, started.to_dict()
    assert started.data["status"] == "in_progress"
    assert started.data["changed"] is True
    assert world.events(issue_id, "issue.started")[0].payload["authz_action"] == (
        "issue:start_own"
    )


def test_maintainer_without_high_tier_grant_can_use_own_channel_with_claim(world):
    """#506：maintainer 缺 opt-in 高档授权时，回落 own 通道按 ROLE_ORDER 层级判。

    ⚠️ 契约变更（0.8.1）：原实现要求有效角色**恰好** developer
    （``ROLE_ORDER.get(role, 0) != ROLE_ORDER["developer"]``），maintainer / owner
    缺 ``task:manage`` 时 ``task:update_status`` 报 ``grant_missing`` 之后被原样打回 ——
    效果是「升角色反而丢权限」。现在改为层级比较 ``>= developer``：条件层照旧
    （当前经办人 / 活跃 claim），reporter 仍进不来。
    """
    fx.add_member(world.conn, "agent-m2", "maintainer", project_id=PRJ)
    fx.add_account(world.conn, "agent-m2", owner_uid=OWNER)
    fx.bind_agent("agent-m2", OWNER)  # DEFAULT_SELF_GRANTS：无 task:manage
    cred = subjects.Credential(
        "agent-m2", key_label="k-m2", authz_revision=1, owner_uid=OWNER
    )
    issue_id = world.issue()
    world.reopen(issue_id)  # 0.8.2 · #540：claim 后 Issue 留在 reopen ⇒ start 仍走 own 通道
    task_id = world.task_of(issue_id)
    claimed = commands.claim(cred, task_id=task_id, lease_seconds=120)
    assert claimed.ok, claimed.to_dict()

    started = commands.start(cred, story_id=issue_id)
    assert started.ok, started.to_dict()
    assert started.data["status"] == "in_progress"
    assert started.data["changed"] is True
    assert world.events(issue_id, "issue.started")[0].payload["authz_action"] == (
        "issue:start_own"
    )


def test_owner_role_without_high_tier_grant_can_use_own_channel_with_claim(world):
    """#506：owner 角色同样按层级（>= developer）进 own 通道（缺 task:manage）。"""
    fx.add_member(world.conn, "agent-o2", "owner", project_id=PRJ)
    fx.add_account(world.conn, "agent-o2", owner_uid=OWNER)
    fx.bind_agent("agent-o2", OWNER)  # DEFAULT_SELF_GRANTS：无 task:manage
    cred = subjects.Credential(
        "agent-o2", key_label="k-o2", authz_revision=1, owner_uid=OWNER
    )
    issue_id = world.issue()
    world.reopen(issue_id)  # 0.8.2 · #540：claim 后 Issue 留在 reopen ⇒ start 仍走 own 通道
    task_id = world.task_of(issue_id)
    claimed = commands.claim(cred, task_id=task_id, lease_seconds=120)
    assert claimed.ok, claimed.to_dict()

    started = commands.start(cred, story_id=issue_id)
    assert started.ok, started.to_dict()
    assert started.data["status"] == "in_progress"
    assert started.data["changed"] is True
    assert world.events(issue_id, "issue.started")[0].payload["authz_action"] == (
        "issue:start_own"
    )

def test_maintainer_without_grant_and_without_claim_is_still_denied(world):
    """层级放宽只放宽「角色够不够格进 own 通道」—— 条件层照旧把关。

    untrained 的 maintainer（无 task:manage、既不是经办人也没 claim）仍被拒：403
    ``forbidden_role``，且拒绝落在 own/assignee 条件层。
    """
    fx.add_member(world.conn, "agent-m3", "maintainer", project_id=PRJ)
    fx.add_account(world.conn, "agent-m3", owner_uid=OWNER)
    fx.bind_agent("agent-m3", OWNER)  # DEFAULT_SELF_GRANTS：无 task:manage
    cred = subjects.Credential(
        "agent-m3", key_label="k-m3", authz_revision=1, owner_uid=OWNER
    )
    issue_id = world.issue()

    result = commands.start(cred, story_id=issue_id)
    assert not result.ok
    assert result.http_status == 403
    assert result.code == "forbidden_role"
    assert world.row(issue_id)["status"] == "open"
    assert world.events(issue_id, "issue.started") == []
    denied_checks = [
        c for c in result.data["checks"]
        if not c["ok"] and c["details"].get("condition") == "own_or_assignee"
    ]
    assert len(denied_checks) == 1


def test_non_member_gets_project_level_denial_not_role(world):
    """非成员仍是 forbidden_project（对外 404 口径），own 回落不会把它洗成 403。"""
    from shepherd import identity_ownership as ownership

    issue_id = world.issue()
    fx.add_account(world.conn, "agent-outsider", owner_uid=OWNER)
    fx.bind_agent("agent-outsider", OWNER, grants=tuple(ownership.SELF_SCOPES))
    outsider = subjects.Credential(
        "agent-outsider", key_label="k-out", authz_revision=1, owner_uid=OWNER
    )
    result = commands.start(outsider, story_id=issue_id)
    assert not result.ok
    assert result.code == "forbidden_project"
    assert result.http_status in (403, 404)
    assert world.row(issue_id)["status"] == "open"
