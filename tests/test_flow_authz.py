"""``flow/authz.py`` 单测（批 0）。

覆盖验收要求：四角色越权、授权力超限、子 agent 授予、owner 级自验独立性，
以及「表不存在时安全降级、不抛未捕获异常」。
"""

from __future__ import annotations

import inspect
import sqlite3

import _flow_foundation_db as fx
import pytest

from shepherd.flow import authz


@pytest.fixture()
def db(tmp_path):
    conn = fx.make_db(tmp_path / "flow-authz.db")
    fx.add_project(conn)
    yield conn
    conn.close()


def _mk(conn, uid_role: dict[str, str]) -> None:
    for uid, role in uid_role.items():
        fx.add_member(conn, uid, role)
        # #149：成员写路径走 canonical 解析 ⇒ 测试成员 id 需在账号表里可解析
        fx.add_account(conn, uid, kind="human")


# ── 四角色 × action 矩阵（越权即拒）──

@pytest.mark.parametrize(
    "role, allowed_action, denied_action",
    [
        ("reporter", "story:create", "task:claim"),
        ("developer", "task:claim", "task:dispatch"),
        ("maintainer", "task:dispatch", "issue:delete"),
        ("owner", "story:archive", "project:archive_forever"),
    ],
)
def test_four_role_boundaries(db, role, allowed_action, denied_action):
    _mk(db, {f"{role}-u": role})
    ok = authz.may(f"{role}-u", "prj-1", allowed_action, conn=db)
    if denied_action in authz.ACTION_MIN_ROLE:
        denied = authz.may(f"{role}-u", "prj-1", denied_action, conn=db)
        assert denied.allowed is False
        assert denied.code == authz.CODE_FORBIDDEN_ROLE
    assert ok.allowed is True, (role, allowed_action, ok)
    assert ok.role == role


@pytest.mark.parametrize(
    "action",
    [
        "project:update",
        "issue:archive",
        "issue:override_gate",
        "story:archive",
        "story:override_gate",
    ],
)
def test_maintainer_tier_actions_after_110a(db, action):
    """#110：归档 / 越闸 / 项目设置降到 maintainer 档（含 deprecated 别名）。"""
    _mk(
        db,
        {
            "rep-u": "reporter",
            "dev-u": "developer",
            "maint-u": "maintainer",
            "owner-u": "owner",
        },
    )
    for uid in ("rep-u", "dev-u"):
        denied = authz.may(uid, "prj-1", action, conn=db)
        assert denied.allowed is False, (uid, action, denied)
        assert denied.code == authz.CODE_FORBIDDEN_ROLE
    for uid in ("maint-u", "owner-u"):
        allowed = authz.may(uid, "prj-1", action, conn=db)
        assert allowed.allowed is True, (uid, action, allowed)
        assert allowed.code == ""


@pytest.mark.parametrize(
    "action", ["issue:delete", "project:delete", "project:member_manage"]
)
def test_owner_only_actions_still_reject_maintainer(db, action):
    """#110：破坏性 / 授权性动作仍锁在 owner 档。"""
    _mk(db, {"maint-u": "maintainer", "owner-u": "owner"})
    denied = authz.may("maint-u", "prj-1", action, conn=db)
    assert denied.allowed is False
    assert denied.code == authz.CODE_FORBIDDEN_ROLE
    assert authz.may("owner-u", "prj-1", action, conn=db).allowed is True


def test_reporter_cannot_write_at_all(db):
    _mk(db, {"reporter-u": "reporter"})
    for action in ("task:claim", "delivery:submit", "acceptance:verdict", "story:archive"):
        decision = authz.may("reporter-u", "prj-1", action, conn=db)
        assert decision.allowed is False
        assert decision.code == authz.CODE_FORBIDDEN_ROLE


def test_owner_can_do_everything_in_the_table(db):
    _mk(db, {"owner-u": "owner"})
    for action in authz.ACTION_MIN_ROLE:
        assert authz.may("owner-u", "prj-1", action, conn=db).allowed is True


def test_non_member_is_forbidden_project(db):
    _mk(db, {"dev-u": "developer"})
    assert authz.role_of("stranger", "prj-1", conn=db) is None
    decision = authz.may("stranger", "prj-1", "story:read", conn=db)
    assert decision.allowed is False
    assert decision.code == authz.CODE_FORBIDDEN_PROJECT


def test_revoked_membership_loses_role(db):
    _mk(db, {"dev-u": "developer"})
    fx.add_member(db, "dev-u", "developer", revoked=True)
    # 两条有效行不存在（撤权行不算）—— 但上面的有效行还在，先删掉它模拟真实撤权
    db.execute("UPDATE project_members SET revoked_at_ms = 1 WHERE uid = 'dev-u'")
    db.commit()
    assert authz.role_of("dev-u", "prj-1", conn=db) is None
    assert authz.may("dev-u", "prj-1", "task:claim", conn=db).code == (
        authz.CODE_FORBIDDEN_PROJECT
    )


def test_unknown_action_fails_closed(db):
    _mk(db, {"owner-u": "owner"})
    decision = authz.may("owner-u", "prj-1", "story:teleport", conn=db)
    assert decision.allowed is False
    assert decision.code == authz.CODE_UNKNOWN_ACTION


def test_missing_table_degrades_without_raising(tmp_path):
    """``project_members`` 不存在：读路径 fail closed，且**不抛**。"""
    conn = sqlite3.connect(str(tmp_path / "empty.db"))
    conn.row_factory = sqlite3.Row
    try:
        assert authz.role_of("anyone", "prj-1", conn=conn) is None
        decision = authz.may("anyone", "prj-1", "story:read", conn=conn)
        assert decision.allowed is False
        assert decision.code == authz.CODE_AUTHZ_UNAVAILABLE
        assert authz.has_role("anyone", "prj-1", "reporter", conn=conn) is False
        with pytest.raises(authz.AuthzError) as exc:
            authz.grant("prj-1", "someone", "reporter", granted_by="owner-u", conn=conn)
        assert exc.value.code == authz.CODE_AUTHZ_UNAVAILABLE
    finally:
        conn.close()


# ── 授予：不超过自己 / 不授自己 / 不授子 agent ──

def test_grant_cannot_exceed_own_role(db):
    _mk(db, {"dev-u": "developer"})
    fx.add_account(db, "other-u", kind="human")
    with pytest.raises(authz.AuthzError) as exc:
        authz.grant("prj-1", "other-u", "maintainer", granted_by="dev-u", conn=db)
    assert exc.value.code == authz.CODE_FORBIDDEN_ROLE


def test_grant_same_level_is_allowed_and_upserts(db):
    _mk(db, {"maint-u": "maintainer"})
    fx.add_account(db, "new-u", kind="human")
    authz.grant("prj-1", "new-u", "reporter", granted_by="maint-u", conn=db)
    assert authz.role_of("new-u", "prj-1", conn=db) == "reporter"

    authz.grant("prj-1", "new-u", "developer", granted_by="maint-u", conn=db)
    assert authz.role_of("new-u", "prj-1", conn=db) == "developer"
    rows = db.execute(
        "SELECT COUNT(*) FROM project_members WHERE uid='new-u' AND revoked_at_ms IS NULL"
    ).fetchone()[0]
    assert rows == 1, "改角色不能留下两条有效成员记录（唯一索引也不允许）"


def test_grant_to_self_is_rejected(db):
    _mk(db, {"owner-u": "owner"})
    with pytest.raises(authz.AuthzError) as exc:
        authz.grant("prj-1", "owner-u", "maintainer", granted_by="owner-u", conn=db)
    assert exc.value.code == authz.CODE_SELF_ESCALATION


def test_grant_to_direct_sub_agent_is_rejected(db):
    _mk(db, {"owner-u": "owner", "child-agent": "developer"})
    fx.add_relation(db, "owner-u", "child-agent")
    with pytest.raises(authz.AuthzError) as exc:
        authz.grant("prj-1", "child-agent", "maintainer", granted_by="owner-u", conn=db)
    assert exc.value.code == authz.CODE_GRANT_TO_SUB_AGENT


def test_grant_to_grandchild_is_rejected(db):
    """子 agent 判定要走到传递闭包，不能只看一层边。"""
    _mk(db, {"owner-u": "owner"})
    fx.add_account(db, "child", kind="agent")
    fx.add_account(db, "grandchild", kind="agent")
    fx.add_relation(db, "owner-u", "child")
    fx.add_relation(db, "child", "grandchild")
    with pytest.raises(authz.AuthzError) as exc:
        authz.grant("prj-1", "grandchild", "reporter", granted_by="owner-u", conn=db)
    assert exc.value.code == authz.CODE_GRANT_TO_SUB_AGENT


def test_grant_to_owned_subject_is_rejected_via_accounts(db):
    """``agent_relations`` 缺表时退用 ``accounts.owner_uid`` —— 不能因此放过子 agent。"""
    _mk(db, {"owner-u": "owner"})
    fx.add_account(db, "owned-agent", kind="agent", owner_uid="owner-u")
    with pytest.raises(authz.AuthzError) as exc:
        authz.grant("prj-1", "owned-agent", "reporter", granted_by="owner-u", conn=db)
    assert exc.value.code == authz.CODE_GRANT_TO_SUB_AGENT


def test_grant_not_from_member_is_rejected(db):
    _mk(db, {"owner-u": "owner"})
    fx.add_account(db, "x-u", kind="human")
    with pytest.raises(authz.AuthzError) as exc:
        authz.grant("prj-1", "x-u", "reporter", granted_by="outsider", conn=db)
    assert exc.value.code == authz.CODE_FORBIDDEN_PROJECT


# ── owner 授予：AI 只能提议，人类批准，提议者不得自批 ──

def test_owner_grant_needs_human_approval(db):
    _mk(db, {"owner-u": "owner"})
    fx.add_account(db, "owner-u", kind="agent", owner_uid="human-1")
    fx.add_account(db, "ai-reviewer", kind="agent", owner_uid="human-1")
    fx.add_account(db, "human-1", kind="human", owner_uid="")
    fx.add_account(db, "new-owner", kind="human", owner_uid="")

    with pytest.raises(authz.AuthzError) as exc:
        authz.grant("prj-1", "new-owner", "owner", granted_by="owner-u", conn=db)
    assert exc.value.code == authz.CODE_PENDING_HUMAN_APPROVAL

    grant_id = authz.propose_grant(
        "prj-1", "new-owner", "owner", proposed_by="owner-u", reason="接手项目", conn=db
    )
    assert grant_id
    assert authz.role_of("new-owner", "prj-1", conn=db) is None, "提议不等于生效"

    # AI 批准不算数（fail closed）
    with pytest.raises(authz.AuthzError) as exc:
        authz.approve_grant(grant_id, approved_by="ai-reviewer", conn=db)
    assert exc.value.code == authz.CODE_PENDING_HUMAN_APPROVAL
    assert authz.role_of("new-owner", "prj-1", conn=db) is None

    # 人类批准才生效
    authz.approve_grant(grant_id, approved_by="human-1", conn=db)
    assert authz.role_of("new-owner", "prj-1", conn=db) == "owner"

    # 已决的单不能再用
    with pytest.raises(authz.AuthzError) as exc:
        authz.approve_grant(grant_id, approved_by="human-1", conn=db)
    assert exc.value.code == authz.CODE_GRANT_CLOSED


def test_proposer_cannot_self_approve(db):
    _mk(db, {"owner-u": "owner"})
    fx.add_account(db, "owner-u", kind="human", owner_uid="")
    fx.add_account(db, "new-owner", kind="human", owner_uid="")
    grant_id = authz.propose_grant(
        "prj-1", "new-owner", "owner", proposed_by="owner-u", conn=db
    )
    with pytest.raises(authz.AuthzError) as exc:
        authz.approve_grant(grant_id, approved_by="owner-u", conn=db)
    assert exc.value.code == authz.CODE_SELF_APPROVAL


def test_propose_grant_is_also_bound_by_role_ceiling(db):
    _mk(db, {"dev-u": "developer"})
    fx.add_account(db, "x", kind="human")
    with pytest.raises(authz.AuthzError) as exc:
        authz.propose_grant("prj-1", "x", "owner", proposed_by="dev-u", conn=db)
    assert exc.value.code == authz.CODE_FORBIDDEN_ROLE


def test_approve_unknown_grant_id(db):
    _mk(db, {"owner-u": "owner"})
    with pytest.raises(authz.AuthzError) as exc:
        authz.approve_grant("nope", approved_by="human-1", conn=db)
    assert exc.value.code == authz.CODE_GRANT_NOT_FOUND


# ── 验收独立性（owner 级，单独函数）──
#
# 批 1 收口：owner_uid 不可得 ⇒ 拒（``owner_unknown``），不给默认值。
# 下面四条对应验收矩阵 1~4，逐条断言 code。

def test_str_submitter_is_rejected_with_owner_unknown(db):
    """验收矩阵 1：``str`` 交付人 / ``str`` 验收人 → 拒（``owner_unknown``）。

    ``accounts`` 表里有归属也**不**放行：严格路径不查库，``str`` 不携带归属。
    """
    fx.add_account(db, "agent-a", owner_uid="human-1")
    fx.add_account(db, "agent-b", owner_uid="human-2")

    both_str = authz.acceptance_independence("agent-a", "agent-b", conn=db)
    assert both_str.allowed is False
    assert both_str.code == authz.CODE_OWNER_UNKNOWN
    assert "submitter=agent-a" in both_str.detail
    assert "acceptor=agent-b" in both_str.detail

    # 只有一方是 str 也不放行（不给另一方兜底）
    half = authz.acceptance_independence(
        fx.Subject("agent-a", "human-1"), "agent-b", conn=db
    )
    assert half.allowed is False
    assert half.code == authz.CODE_OWNER_UNKNOWN
    assert "acceptor=agent-b" in half.detail


def test_subject_without_owner_uid_is_rejected(db):
    """验收矩阵 2：对象但无 ``owner_uid`` → 拒（不拿 accounts 兜底、不取自身）。"""
    fx.add_account(db, "agent-a", owner_uid="human-1")
    fx.add_account(db, "agent-b", owner_uid="human-2")

    decision = authz.acceptance_independence(
        fx.Subject("agent-a"), fx.Subject("agent-b"), conn=db
    )
    assert decision.allowed is False
    assert decision.code == authz.CODE_OWNER_UNKNOWN

    one_side = authz.acceptance_independence(
        fx.Subject("agent-a", "human-1"), fx.Subject("agent-b"), conn=db
    )
    assert one_side.allowed is False
    assert one_side.code == authz.CODE_OWNER_UNKNOWN


def test_acceptance_independence_same_owner_denied(db):
    """验收矩阵 3：uid 不同、owner_uid 相同 → 拒（``self_acceptance_denied``）。"""
    decision = authz.acceptance_independence(
        fx.Subject("agent-a", "human-1"), fx.Subject("agent-b", "human-1"), conn=db
    )
    assert decision.allowed is False
    assert decision.code == authz.CODE_SELF_ACCEPTANCE_DENIED
    assert "owner_uid=human-1" in decision.detail


def test_acceptance_independence_different_owner_allowed(db):
    """验收矩阵 4：uid 不同、owner_uid 不同 → 通过。"""
    fx.add_account(db, "agent-a", owner_uid="human-1")
    fx.add_account(db, "agent-b", owner_uid="human-2")
    decision = authz.acceptance_independence(
        fx.Subject("agent-a", "human-1"), fx.Subject("agent-b", "human-2"), conn=db
    )
    assert decision.allowed is True
    assert decision.code == ""
    assert decision.detail == "owner level ok"


def test_acceptance_independence_same_uid_denied(db):
    decision = authz.acceptance_independence("agent-a", "agent-a", conn=db)
    assert decision.allowed is False
    assert decision.code == authz.CODE_SELF_ACCEPTANCE_DENIED


def test_role_sufficiency_is_not_acceptance_independence(db):
    """角色够 ≠ 可验收：maintainer 与交付人同 owner 时必须仍被拒。"""
    _mk(db, {"maint-u": "maintainer", "dev-u": "developer"})
    fx.add_account(db, "maint-u", owner_uid="human-1")
    fx.add_account(db, "dev-u", owner_uid="human-1")

    assert authz.has_role("maint-u", "prj-1", "maintainer", conn=db) is True
    assert authz.may("maint-u", "prj-1", "acceptance:verdict", conn=db).allowed is True
    independent = authz.acceptance_independence(
        fx.Subject("dev-u", "human-1"), fx.Subject("maint-u", "human-1"), conn=db
    )
    assert independent.allowed is False
    assert independent.code == authz.CODE_SELF_ACCEPTANCE_DENIED


def test_acceptance_independence_default_is_fail_closed():
    """签名即契约：``allow_degraded`` 默认 False，生产路径不传 True。"""
    sig = inspect.signature(authz.acceptance_independence)
    assert sig.parameters["allow_degraded"].default is False
    assert sig.parameters["allow_degraded"].kind is inspect.Parameter.KEYWORD_ONLY


def test_degraded_mode_is_opt_in_only(db):
    """``allow_degraded=True`` 才允许查库补全；同一组输入在默认参数下必须拒。"""
    fx.add_account(db, "agent-a", owner_uid="human-1")
    fx.add_account(db, "agent-b", owner_uid="human-2")
    fx.add_account(db, "agent-c", owner_uid="human-1")

    strict = authz.acceptance_independence("agent-a", "agent-b", conn=db)
    assert strict.allowed is False
    assert strict.code == authz.CODE_OWNER_UNKNOWN

    degraded = authz.acceptance_independence(
        "agent-a", "agent-b", conn=db, allow_degraded=True
    )
    assert degraded.allowed is True
    assert "degraded" in degraded.detail

    # 查库补全后仍然同 owner ⇒ 拒
    same_owner = authz.acceptance_independence(
        "agent-a", "agent-c", conn=db, allow_degraded=True
    )
    assert same_owner.allowed is False
    assert same_owner.code == authz.CODE_SELF_ACCEPTANCE_DENIED


def test_degraded_mode_falls_back_to_uid_only_when_opted_in(tmp_path):
    """没有 ``accounts`` 表：默认拒；显式 ``allow_degraded=True`` 才退化为 uid 级。"""
    conn = sqlite3.connect(str(tmp_path / "no-accounts.db"))
    conn.row_factory = sqlite3.Row
    try:
        strict = authz.acceptance_independence("agent-a", "agent-b", conn=conn)
        assert strict.allowed is False
        assert strict.code == authz.CODE_OWNER_UNKNOWN

        decision = authz.acceptance_independence(
            "agent-a", "agent-b", conn=conn, allow_degraded=True
        )
        assert decision.allowed is True
        assert "退化" in decision.detail

        same_uid = authz.acceptance_independence(
            "agent-a", "agent-a", conn=conn, allow_degraded=True
        )
        assert same_uid.allowed is False
        assert same_uid.code == authz.CODE_SELF_ACCEPTANCE_DENIED
    finally:
        conn.close()


def test_owner_uid_of_does_not_substitute_self(db):
    """``owner_uid_of`` 查不到就是查不到（空串），不给「取自身」的默认值。"""
    fx.add_account(db, "agent-a", owner_uid="human-1")
    assert authz.owner_uid_of("agent-a", conn=db) == "human-1"
    assert authz.owner_uid_of("ghost", conn=db) == ""
    assert authz.owner_uid_of("") == ""


def test_missing_args_degrade_read_paths():
    assert authz.may("", "prj-1", "story:read").code == authz.CODE_INVALID_ARGUMENT
    assert authz.may("u", "", "story:read").code == authz.CODE_INVALID_ARGUMENT
    assert authz.acceptance_independence("", "b").code == authz.CODE_INVALID_ARGUMENT
    assert authz.owner_uid_of("") == ""


# ── #354 · 项目角色：归属判定与天花板 ───────────────────────────────────


def test_owns_agent_reads_ownership_not_sub_agent_edges(db):
    _mk(db, {"human-1": "owner", "human-2": "owner"})
    fx.add_account(db, "agent-owned", kind="agent", owner_uid="human-1")
    fx.add_account(db, "human-plain", kind="human", owner_uid="")
    assert authz.owns_agent("human-1", "agent-owned", conn=db) is True
    assert authz.owns_agent("human-2", "agent-owned", conn=db) is False
    # 人类主体 / 查不到归属 ⇒ 不是「被拥有的智能体」
    assert authz.owns_agent("human-1", "human-plain", conn=db) is False
    assert authz.owns_agent("human-1", "ghost", conn=db) is False
    # 只有 agent_relations 父子边（无归属）不算「拥有」—— 那是 is_sub_agent 的口径
    fx.add_account(db, "rel-child", kind="agent")
    fx.add_relation(db, "human-1", "rel-child")
    assert authz.owns_agent("human-1", "rel-child", conn=db) is False
    assert authz.is_sub_agent("human-1", "rel-child", conn=db) is True


def test_role_exceeds_owner_matrix(db):
    _mk(db, {"owner-u": "owner", "dev-u": "developer", "rep-u": "reporter"})
    fx.add_account(db, "agent-of-dev", kind="agent", owner_uid="dev-u")
    fx.add_account(db, "agent-of-rep", kind="agent", owner_uid="rep-u")
    fx.add_account(db, "agent-orphan", kind="agent", owner_uid="outsider")

    violation = authz.role_exceeds_owner("prj-1", "agent-of-dev", "maintainer", conn=db)
    assert violation == {
        "owner_uid": "dev-u",
        "owner_role": "developer",
        "requested_role": "maintainer",
        "project_id": "prj-1",
    }
    assert authz.role_exceeds_owner("prj-1", "agent-of-dev", "developer", conn=db) is None
    assert authz.role_exceeds_owner("prj-1", "agent-of-dev", "reporter", conn=db) is None
    assert authz.role_exceeds_owner("prj-1", "agent-of-rep", "developer", conn=db) is not None
    # 人类 owner 在本项目没有成员行 ⇒ 不设上限（与既有 owner ceiling 同边界）
    assert authz.role_exceeds_owner("prj-1", "agent-orphan", "owner", conn=db) is None
    # 人类主体（无归属）⇒ 不适用
    assert authz.role_exceeds_owner("prj-1", "dev-u", "maintainer", conn=db) is None
    # 未知角色 ⇒ 不适用（参数校验在命令层）
    assert authz.role_exceeds_owner("prj-1", "agent-of-dev", "bogus", conn=db) is None


def test_grant_own_agent_flag_is_opt_in(db):
    """``allow_own_agent=True`` 是显式开关；默认 ``grant_to_sub_agent`` 逐字不变。"""
    _mk(db, {"owner-u": "owner"})
    fx.add_account(db, "sub", kind="agent", owner_uid="owner-u")
    with pytest.raises(authz.AuthzError) as exc:
        authz.grant("prj-1", "sub", "reporter", granted_by="owner-u", conn=db)
    assert exc.value.code == authz.CODE_GRANT_TO_SUB_AGENT
    with pytest.raises(authz.AuthzError) as exc2:
        authz.propose_grant("prj-1", "sub", "owner", proposed_by="owner-u", conn=db)
    assert exc2.value.code == authz.CODE_GRANT_TO_SUB_AGENT

    authz.grant("prj-1", "sub", "reporter", granted_by="owner-u", conn=db, allow_own_agent=True)
    assert authz.role_of("sub", "prj-1", conn=db) == "reporter"
    grant_id = authz.propose_grant(
        "prj-1", "sub", "owner", proposed_by="owner-u", conn=db, allow_own_agent=True
    )
    assert grant_id
