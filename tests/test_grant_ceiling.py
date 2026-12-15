"""owner 天花板 · 设置期「谁能授什么」（shepherd-flow#51 P5b）。

真源：``docs/design/agent-ownership.md`` §四（授权模型）/ §八（运行时判定）+
``src/shepherd/flow/grant_ceiling.py``。

本文件只测**纯判定**（造一个最小的 flow.db，直接给连接），不经过 HTTP：

1. **共享项目** = 双方都有**有效**成员行的项目（``revoked_at_ms IS NULL``）；
2. 每个作用域按 ``SCOPE_MIN_ROLE`` 取最低角色，owner 要在**至少一个**共享项目里够格；
3. 没有共享项目 ⇒ 只允许 ``DEFAULT_SELF_GRANTS`` 基线；
4. **一个项目的角色不授权另一个项目**（逐项目切片 ``owner_can_grant_in_project``）；
5. 未知作用域 fail closed（当越权处理），基线恒可；
6. 两张静态表的**一致性**：``SCOPE_MIN_ROLE`` 覆盖全部作用域，且设置期的粗筛
   不会比运行时的 ``ACTION_MIN_ROLE`` 更严 —— 否则「有项目角色却被设置期拦住」
   会让改造上线当天多出一批无解 403。
"""

from __future__ import annotations

import sqlite3

import pytest

from shepherd import identity_ownership as ownership
from shepherd.flow import authz, grant_ceiling, grant_policy

P1 = "prj-ceiling-01"
P2 = "prj-ceiling-02"
P3 = "prj-ceiling-03"
OWNER = "MASTER0000000001"
AGENT = "AGENTA0000000001"

_MEMBERS_SCHEMA = """
CREATE TABLE IF NOT EXISTS project_members (
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  project_id    TEXT NOT NULL,
  uid           TEXT NOT NULL,
  role          TEXT NOT NULL CHECK (role IN ('reporter','developer','maintainer','owner')),
  granted_by    TEXT NOT NULL,
  granted_at_ms INTEGER NOT NULL,
  revoked_at_ms INTEGER,
  revoked_by    TEXT NOT NULL DEFAULT ''
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_pm_active
  ON project_members(project_id, uid) WHERE revoked_at_ms IS NULL;
"""


@pytest.fixture()
def flow_db(tmp_path):
    """最小 flow.db：只有 ``project_members``（天花板唯一读的那张表）。"""
    path = tmp_path / "flow.db"
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.executescript(_MEMBERS_SCHEMA)
    conn.commit()
    try:
        yield conn, str(path)
    finally:
        conn.close()


def _member(conn, project_id: str, uid: str, role: str, *, revoked: bool = False) -> None:
    conn.execute(
        "INSERT INTO project_members (project_id, uid, role, granted_by, granted_at_ms,"
        " revoked_at_ms, revoked_by) VALUES (?, ?, ?, 'test', 1700000000000, ?, '')",
        (project_id, uid, role, 1700000000001 if revoked else None),
    )
    conn.commit()


def _shared(conn, *, owner_role: str, project_id: str = P1, agent_role: str = "reporter") -> None:
    _member(conn, project_id, OWNER, owner_role)
    _member(conn, project_id, AGENT, agent_role)


# ── 1. 共享项目 ────────────────────────────────────────────────────────────


def test_shared_projects_requires_both_sides_to_be_active_members(flow_db):
    conn, _path = flow_db
    _shared(conn, owner_role="maintainer")  # P1：双方都在
    _member(conn, P2, OWNER, "owner")  # P2：只有 owner
    _member(conn, P3, AGENT, "developer")  # P3：只有 agent

    assert grant_ceiling.shared_projects(OWNER, AGENT, conn=conn) == {P1: "maintainer"}


def test_shared_projects_ignores_revoked_memberships(flow_db):
    conn, _path = flow_db
    _member(conn, P1, OWNER, "owner", revoked=True)
    _member(conn, P1, AGENT, "reporter")

    assert grant_ceiling.shared_projects(OWNER, AGENT, conn=conn) == {}
    assert grant_ceiling.owner_role_rank(OWNER, AGENT, conn=conn) == 0


def test_shared_projects_degrades_when_the_table_is_missing(flow_db):
    conn, _path = flow_db
    conn.execute("DROP TABLE project_members")
    conn.commit()

    assert grant_ceiling.shared_projects(OWNER, AGENT, conn=conn) == {}


# ── 2. 作用域 → owner 角色（设置期粗筛）───────────────────────────────────


def test_reporter_owner_cannot_grant_a_maintainer_scope(flow_db):
    conn, _path = flow_db
    _shared(conn, owner_role="reporter")

    assert grant_ceiling.first_scope_above_owner(
        OWNER, AGENT, ["task:manage"], conn=conn
    ) == "task:manage"
    assert grant_ceiling.may_grant(OWNER, AGENT, "task:manage", conn=conn) is False


def test_maintainer_owner_can_grant_a_maintainer_scope(flow_db):
    conn, _path = flow_db
    _shared(conn, owner_role="maintainer")

    assert grant_ceiling.first_scope_above_owner(OWNER, AGENT, ["task:manage"], conn=conn) == ""
    assert grant_ceiling.may_grant(OWNER, AGENT, "task:manage", conn=conn) is True


def test_project_write_and_issue_archive_need_the_maintainer_role(flow_db):
    """#110：`project:write` / `issue:archive` 降到 maintainer 档（owner 天花板同步下调）。"""
    conn, _path = flow_db
    _shared(conn, owner_role="developer")
    assert grant_ceiling.may_grant(OWNER, AGENT, "project:write", conn=conn) is False
    assert grant_ceiling.may_grant(OWNER, AGENT, "issue:archive", conn=conn) is False

    _member(conn, P2, OWNER, "maintainer")
    _member(conn, P2, AGENT, "reporter")
    assert grant_ceiling.may_grant(OWNER, AGENT, "project:write", conn=conn) is True
    assert grant_ceiling.may_grant(OWNER, AGENT, "issue:archive", conn=conn) is True


def test_owner_group_scopes_use_the_same_minimum_role(flow_db):
    conn, _path = flow_db
    _shared(conn, owner_role="reporter")
    # ``file:write:owner`` 要 developer 档
    assert grant_ceiling.first_scope_above_owner(
        OWNER, AGENT, ["file:write:owner"], conn=conn
    ) == "file:write:owner"

    _member(conn, P2, OWNER, "developer")
    _member(conn, P2, AGENT, "reporter")
    assert grant_ceiling.first_scope_above_owner(
        OWNER, AGENT, ["file:write:owner"], conn=conn
    ) == ""


def test_the_default_baseline_is_always_grantable(flow_db):
    """默认七项是**无条件基线**：没有共享项目也照授（先确认、再进项目是正常顺序）。"""
    conn, _path = flow_db

    assert grant_ceiling.shared_projects(OWNER, AGENT, conn=conn) == {}
    assert grant_ceiling.first_scope_above_owner(
        OWNER, AGENT, list(ownership.DEFAULT_SELF_GRANTS), conn=conn
    ) == ""


def test_without_a_shared_project_everything_else_exceeds(flow_db):
    conn, _path = flow_db

    assert grant_ceiling.first_scope_above_owner(
        OWNER, AGENT, ["version:manage"], conn=conn
    ) == "version:manage"
    # 基线之外一项都不行，但基线本身不拦 —— 混着给时只有非基线那项被点名
    assert grant_ceiling.first_scope_above_owner(
        OWNER, AGENT, ["issue:read", "task:manage"], conn=conn
    ) == "task:manage"


def test_unknown_scopes_fail_closed(flow_db):
    conn, _path = flow_db
    _shared(conn, owner_role="owner")

    assert grant_ceiling.first_scope_above_owner(OWNER, AGENT, ["chat:read"], conn=conn) == "chat:read"


def test_empty_request_is_never_a_violation(flow_db):
    conn, _path = flow_db

    assert grant_ceiling.first_scope_above_owner(OWNER, AGENT, [], conn=conn) == ""
    assert grant_ceiling.first_scope_above_owner(OWNER, AGENT, [""], conn=conn) == ""


def test_enforce_raises_with_the_offending_scope(flow_db):
    conn, _path = flow_db
    _shared(conn, owner_role="reporter")

    with pytest.raises(grant_ceiling.GrantExceedsOwner) as excinfo:
        grant_ceiling.enforce_owner_ceiling(
            OWNER, AGENT, ["issue:read", "task:manage"], conn=conn
        )

    assert excinfo.value.scope == "task:manage"
    assert excinfo.value.code == grant_ceiling.CODE_GRANT_EXCEEDS_OWNER
    assert isinstance(excinfo.value, ownership.OwnershipError)


# ── 3. 逐项目切片：一个项目的角色不授权另一个项目 ─────────────────────────


def test_owner_role_in_one_project_does_not_authorize_another(flow_db):
    """owner 在 P1 是 owner、在 P2 只是 reporter ⇒ 逐项目口径里 P2 授不出 maintainer 级作用域。

    设置期用「任一共享项目够格」放行（授权是全局的），运行时再按**目标项目**折算 ——
    这条边界在这里给出可断言的形状。
    """
    conn, _path = flow_db
    _shared(conn, owner_role="owner", project_id=P1)
    _shared(conn, owner_role="reporter", project_id=P2)

    assert grant_ceiling.owner_can_grant_in_project(OWNER, P1, "project:write", conn=conn) is True
    assert grant_ceiling.owner_can_grant_in_project(OWNER, P2, "project:write", conn=conn) is False
    # 逐项目口径仍认基线
    assert grant_ceiling.owner_can_grant_in_project(OWNER, P2, "issue:read", conn=conn) is True
    # 非成员 / 不存在的项目 / 未知作用域一律 False（fail closed）
    assert grant_ceiling.owner_can_grant_in_project(OWNER, "prj-missing", "issue:read", conn=conn) is True
    assert grant_ceiling.owner_can_grant_in_project(OWNER, "prj-missing", "task:manage", conn=conn) is False
    assert grant_ceiling.owner_can_grant_in_project(OWNER, P1, "chat:read", conn=conn) is False


# ── 4. 三张静态表的自洽（表本身错比函数错更贵）────────────────────────────


def test_scope_min_role_covers_the_whole_catalog():
    """``SCOPE_MIN_ROLE`` 必须覆盖 ``SELF_SCOPES`` ∪ ``OWNER_SCOPES``（漏一项就是静默 fail closed）。"""
    catalog = set(ownership.SELF_SCOPES) | set(ownership.OWNER_SCOPES)

    assert set(grant_policy.SCOPE_MIN_ROLE) == catalog
    for scope, role in grant_policy.SCOPE_MIN_ROLE.items():
        assert role in authz.ROLE_ORDER, f"{scope} 的最低角色不认识：{role}"


def test_set_time_ceiling_is_never_stricter_than_the_runtime_gate():
    """设置期粗筛不许比运行时更严：``SCOPE_MIN_ROLE[action 的授权] <= ACTION_MIN_ROLE[action]``。

    反例会是什么样：``task:read`` 运行时只要 maintainer，但它的授权 ``task:manage`` 在
    设置期要求 owner —— 那样「maintainer 的 owner」就授不出「智能体能读整张板」，
    而这个能力上线前是能用的。粗筛只能「大概对」，严的那一刀留给运行时。
    """
    for action, min_role in authz.ACTION_MIN_ROLE.items():
        scope = grant_policy.ACTION_GRANT_SCOPE.get(action)
        if scope is None:
            continue  # 永不授予：设置期压根写不进去
        need = grant_policy.SCOPE_MIN_ROLE[scope]
        assert authz.ROLE_ORDER[need] <= authz.ROLE_ORDER[min_role], (
            f"{action}: 设置期要求 {need}，运行时只要 {min_role}（粗筛比硬边界更严）"
        )
