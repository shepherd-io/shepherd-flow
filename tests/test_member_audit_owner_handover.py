"""#72 成员变更审计 + owner 交接 / repair 的验收测试。

覆盖：

- 成员写路径在同事务写 ``domain_events``（granted / role_changed / revoked /
  proposed / approved），事件带实际 actor 与 ``from_role`` / ``to_role``；
- ``grant`` 改已有成员角色保留单行模型（不加列、不建表）；
- ``bootstrap_members`` / ``bootstrap_owner`` 的初始成员也写 ``member.granted``；
- maintainer 可以 propose ``owner``，但 ``owner`` 仍必须由 active human 批准且不得自批；
- ``repair_owner``：只修复当前 active owner 中不可认证（``cli:`` / 非 active）的账号，
  拒绝正常 owner 与非 human 操作人，同一事务撤销旧 owner 并授予新 owner；
- CLI 的 ``member propose`` / ``member approve`` / ``owner repair`` 路径；
- CLI 的 ``--by`` 默认逻辑不会把 ``cli:`` owner 当人类审批人。
"""

from __future__ import annotations

import sqlite3
import sys

import _flow_foundation_db as fx
import pytest

import shepherd.cli as cli
from shepherd.flow import authz
from shepherd.flow import db as flow_db
from shepherd.flow import events as flow_events
from shepherd.flow import projects as P

H_ADMIN = "0000000000000001"
H_NEW = "0000000000000002"
H_TARGET = "0000000000000003"
A_MAINT = "AGENT00000000001"
A_AGENT = "AGENT00000000002"


@pytest.fixture()
def db(tmp_path):
    conn = fx.make_db(tmp_path / "flow-audit.db")
    fx.add_project(conn)
    # #149：成员写路径走 canonical 解析 ⇒ 测试里的短 uid 需在账号表可解析
    for uid in (
        "owner-u",
        "new-u",
        "dev-u",
        "maint-u",
        "new-owner",
        "approver-u",
        "human-admin",
        "agent-x",
        "human-approver",
        "ai-approver",
    ):
        fx.add_account(conn, uid, kind="human")
    yield conn
    conn.close()


def _project_events(conn, project_id: str = "prj-1"):
    return flow_events.list_after(
        0, resource_type="project", resource_id=project_id, conn=conn
    )


def _find(conn, action: str, project_id: str = "prj-1"):
    return [e for e in _project_events(conn, project_id) if e.action == action]


# ── A. 成员变更审计 ──────────────────────────────────────────────────


def test_grant_new_member_writes_member_granted(db):
    fx.add_member(db, "owner-u", "owner")
    authz.grant("prj-1", "new-u", "developer", granted_by="owner-u", conn=db)

    granted = _find(db, authz.EVENT_MEMBER_GRANTED)
    assert len(granted) == 1
    event = granted[0]
    assert event.resource_type == "project"
    assert event.resource_id == "prj-1"
    assert event.actor_uid == "owner-u"
    assert event.payload["subject_uid"] == "new-u"
    assert event.payload["uid"] == "new-u"
    assert event.payload["role"] == "developer"


def test_grant_role_change_writes_from_and_to_role(db):
    fx.add_member(db, "owner-u", "owner")
    authz.grant("prj-1", "new-u", "reporter", granted_by="owner-u", conn=db)
    authz.grant("prj-1", "new-u", "developer", granted_by="owner-u", conn=db)

    changed = _find(db, authz.EVENT_MEMBER_ROLE_CHANGED)
    assert len(changed) == 1
    assert changed[0].payload["subject_uid"] == "new-u"
    assert changed[0].payload["from_role"] == "reporter"
    assert changed[0].payload["to_role"] == "developer"
    assert changed[0].actor_uid == "owner-u"

    # 单行模型：仍是同一条有效成员记录（没有 superseded_at_ms 列、不建新表）
    rows = db.execute(
        "SELECT COUNT(*) FROM project_members WHERE uid='new-u' AND revoked_at_ms IS NULL"
    ).fetchone()[0]
    assert rows == 1
    cols = {r[1] for r in db.execute("PRAGMA table_info(project_members)")}
    assert "superseded_at_ms" not in cols


def test_revoke_writes_member_revoked_event(db):
    fx.add_member(db, "owner-u", "owner")
    fx.add_member(db, "dev-u", "developer")
    assert authz.revoke_member("prj-1", "dev-u", revoked_by="owner-u", conn=db) is True

    revoked = _find(db, authz.EVENT_MEMBER_REVOKED)
    assert len(revoked) == 1
    assert revoked[0].actor_uid == "owner-u"
    assert revoked[0].payload["subject_uid"] == "dev-u"
    assert revoked[0].payload["uid"] == "dev-u"
    assert revoked[0].payload["role"] == "developer"


def test_propose_and_approve_owner_events(db):
    fx.add_member(db, "maint-u", "maintainer")
    fx.add_member(db, "owner-u", "owner")
    fx.add_account(db, "maint-u", kind="agent")
    fx.add_account(db, "ai-approver", kind="agent")
    fx.add_account(db, "human-approver", kind="human")

    # grant(owner) 仍拒绝并指向 propose / approve
    with pytest.raises(authz.AuthzError) as exc:
        authz.grant("prj-1", "new-owner", "owner", granted_by="owner-u", conn=db)
    assert exc.value.code == authz.CODE_PENDING_HUMAN_APPROVAL

    # maintainer 可以提议 owner
    grant_id = authz.propose_grant(
        "prj-1", "new-owner", "owner", proposed_by="maint-u", reason="交接", conn=db
    )
    assert grant_id
    proposed = _find(db, authz.EVENT_MEMBER_PROPOSED)
    assert len(proposed) == 1
    assert proposed[0].actor_uid == "maint-u"
    assert proposed[0].payload["grant_id"] == grant_id
    assert proposed[0].payload["subject_uid"] == "new-owner"
    assert proposed[0].payload["uid"] == "new-owner"
    assert proposed[0].payload["role"] == "owner"

    # agent 批准 owner 失败（审批边界不得放松）
    with pytest.raises(authz.AuthzError) as exc:
        authz.approve_grant(grant_id, approved_by="ai-approver", conn=db)
    assert exc.value.code == authz.CODE_PENDING_HUMAN_APPROVAL
    assert authz.role_of("new-owner", "prj-1", conn=db) is None

    # 人类批准才生效
    authz.approve_grant(grant_id, approved_by="human-approver", conn=db)
    assert authz.role_of("new-owner", "prj-1", conn=db) == "owner"

    approved = _find(db, authz.EVENT_MEMBER_APPROVED)
    assert len(approved) == 1
    event = approved[0]
    assert event.actor_uid == "human-approver"
    assert event.payload["grant_id"] == grant_id
    assert event.payload["subject_uid"] == "new-owner"
    assert event.payload["uid"] == "new-owner"
    assert event.payload["from_role"] == ""
    assert event.payload["to_role"] == "owner"
    assert event.payload["proposed_by"] == "maint-u"
    assert event.payload["approved_by"] == "human-approver"

    # owner 批准同时发成员变更事件（带 grant_id），订阅 granted/role_changed 的不会漏
    granted = _find(db, authz.EVENT_MEMBER_GRANTED)
    assert len(granted) == 1
    assert granted[0].payload["subject_uid"] == "new-owner"
    assert granted[0].payload["role"] == "owner"
    assert granted[0].payload["grant_id"] == grant_id


def test_approve_owner_for_existing_member_records_from_role(db):
    fx.add_member(db, "owner-u", "owner")
    fx.add_member(db, "dev-u", "developer")
    fx.add_account(db, "human-approver", kind="human")

    grant_id = authz.propose_grant(
        "prj-1", "dev-u", "owner", proposed_by="owner-u", conn=db
    )
    authz.approve_grant(grant_id, approved_by="human-approver", conn=db)
    assert authz.role_of("dev-u", "prj-1", conn=db) == "owner"
    approved = _find(db, authz.EVENT_MEMBER_APPROVED)
    assert approved[-1].payload["from_role"] == "developer"
    assert approved[-1].payload["to_role"] == "owner"
    assert approved[-1].payload["subject_uid"] == "dev-u"

    changed = _find(db, authz.EVENT_MEMBER_ROLE_CHANGED)
    assert len(changed) == 1
    assert changed[0].payload["from_role"] == "developer"
    assert changed[0].payload["to_role"] == "owner"
    assert changed[0].payload["grant_id"] == grant_id


def test_approve_non_owner_grant_still_emits_approved_event(db):
    fx.add_member(db, "owner-u", "owner")
    fx.add_member(db, "approver-u", "owner")
    fx.add_account(db, "owner-u", kind="human")
    fx.add_account(db, "approver-u", kind="human")
    grant_id = authz.propose_grant(
        "prj-1", "dev-u", "developer", proposed_by="owner-u", conn=db
    )
    authz.approve_grant(grant_id, approved_by="approver-u", conn=db)
    assert authz.role_of("dev-u", "prj-1", conn=db) == "developer"
    approved = _find(db, authz.EVENT_MEMBER_APPROVED)
    assert approved[-1].payload["grant_id"] == grant_id
    assert approved[-1].payload["to_role"] == "developer"
    assert approved[-1].payload["subject_uid"] == "dev-u"

    # 非 owner 路径走 grant()：成员变更事件只有一条（不重复发）
    granted = _find(db, authz.EVENT_MEMBER_GRANTED)
    assert len(granted) == 1
    assert granted[0].payload["grant_id"] == grant_id
    assert _find(db, authz.EVENT_MEMBER_ROLE_CHANGED) == []


def test_bootstrap_writes_member_granted_events(db):
    fx.add_project(db, "prj-boot")
    authz.bootstrap_members(
        "prj-boot",
        [("human-admin", "owner"), ("agent-x", "maintainer")],
        granted_by="human-admin",
        conn=db,
    )
    granted = _find(db, authz.EVENT_MEMBER_GRANTED, "prj-boot")
    assert {(e.payload["uid"], e.payload["role"]) for e in granted} == {
        ("human-admin", "owner"),
        ("agent-x", "maintainer"),
    }
    assert all(e.actor_uid == "human-admin" for e in granted)


def test_bootstrap_owner_writes_member_granted_event(db):
    fx.add_project(db, "prj-boot2")
    authz.bootstrap_owner("prj-boot2", "human-admin", granted_by="cli:ubuntu", conn=db)
    granted = _find(db, authz.EVENT_MEMBER_GRANTED, "prj-boot2")
    assert len(granted) == 1
    assert granted[0].payload["uid"] == "human-admin"
    assert granted[0].payload["role"] == "owner"


def test_event_failure_does_not_break_member_write(tmp_path):
    """``domain_events`` 表不存在时成员写入照常成功（降级口径）。"""
    import sqlite3

    conn = sqlite3.connect(str(tmp_path / "no-events.db"))
    conn.row_factory = sqlite3.Row
    conn.executescript(
        """
        CREATE TABLE projects (id TEXT PRIMARY KEY, name TEXT NOT NULL,
            description TEXT DEFAULT '', created_by TEXT DEFAULT '',
            created_at TEXT DEFAULT '', updated_at TEXT DEFAULT '');
        CREATE TABLE accounts (uid TEXT PRIMARY KEY, kind TEXT NOT NULL DEFAULT 'agent',
            owner_uid TEXT NOT NULL DEFAULT '', status TEXT NOT NULL DEFAULT 'active');
        CREATE TABLE project_members (id INTEGER PRIMARY KEY AUTOINCREMENT,
            project_id TEXT NOT NULL, uid TEXT NOT NULL, role TEXT NOT NULL,
            granted_by TEXT NOT NULL, granted_at_ms INTEGER NOT NULL,
            revoked_at_ms INTEGER, revoked_by TEXT NOT NULL DEFAULT '');
        INSERT INTO projects (id, name) VALUES ('P-1', 'p1');
        INSERT INTO accounts (uid, kind) VALUES ('owner-u', 'human');
        INSERT INTO accounts (uid, kind) VALUES ('dev-u', 'human');
        """
    )
    try:
        authz.bootstrap_owner("P-1", "owner-u", granted_by="bootstrap", conn=conn)
        authz.grant("P-1", "dev-u", "developer", granted_by="owner-u", conn=conn)
        assert authz.role_of("dev-u", "P-1", conn=conn) == "developer"
    finally:
        conn.close()


# ── B. owner 交接 / repair ───────────────────────────────────────────


def test_repair_rejects_normal_owner(db):
    fx.add_member(db, "good-owner", "owner")
    fx.add_account(db, "good-owner", kind="human")
    fx.add_account(db, "human-admin", kind="human")
    fx.add_account(db, "new-target", kind="human")

    with pytest.raises(authz.AuthzError) as exc:
        authz.repair_owner(
            "prj-1", "good-owner", "new-target",
            repaired_by="human-admin", conn=db,
        )
    assert exc.value.code == authz.CODE_REPAIR_FORBIDDEN
    assert authz.role_of("good-owner", "prj-1", conn=db) == "owner"
    assert authz.role_of("new-target", "prj-1", conn=db) is None


def test_repair_rejects_non_human_approver(db):
    fx.add_member(db, "cli:ubuntu", "owner")
    fx.add_account(db, "human-admin", kind="human")
    fx.add_account(db, "agent-admin", kind="agent")
    fx.add_account(db, "new-target", kind="human")

    for approver in ("agent-admin", "cli:ubuntu", "unknown-person"):
        with pytest.raises(authz.AuthzError) as exc:
            authz.repair_owner(
                "prj-1", "cli:ubuntu", "new-target",
                repaired_by=approver, conn=db,
            )
        assert exc.value.code == authz.CODE_PENDING_HUMAN_APPROVAL
    assert authz.role_of("cli:ubuntu", "prj-1", conn=db) == "owner"


def test_repair_rejects_inactive_target_account(db):
    fx.add_member(db, "cli:ubuntu", "owner")
    fx.add_account(db, "human-admin", kind="human")
    fx.add_account(db, "disabled-target", kind="human")
    db.execute("UPDATE accounts SET status = 'disabled' WHERE uid = 'disabled-target'")
    db.commit()

    with pytest.raises(authz.AuthzError) as exc:
        authz.repair_owner(
            "prj-1", "cli:ubuntu", "disabled-target",
            repaired_by="human-admin", conn=db,
        )
    assert exc.value.code == authz.CODE_TARGET_NOT_ACTIVE


def test_repair_rejects_non_active_or_absent_stale_owner(db):
    fx.add_member(db, "dev-u", "developer")
    fx.add_account(db, "human-admin", kind="human")
    fx.add_account(db, "new-target", kind="human")

    with pytest.raises(authz.AuthzError) as exc:
        authz.repair_owner(
            "prj-1", "cli:ubuntu", "new-target",
            repaired_by="human-admin", conn=db,
        )
    assert exc.value.code == authz.CODE_REPAIR_FORBIDDEN


def test_repair_success_leaves_single_owner_and_writes_events(db):
    fx.add_member(db, "cli:ubuntu", "owner")
    fx.add_account(db, "human-admin", kind="human")
    fx.add_account(db, "new-target", kind="human")

    authz.repair_owner(
        "prj-1", "cli:ubuntu", "new-target",
        repaired_by="human-admin", conn=db,
    )

    owners = [
        m["uid"]
        for m in authz.list_members("prj-1", conn=db)
        if m["role"] == "owner"
    ]
    assert owners == ["new-target"]
    assert authz.role_of("cli:ubuntu", "prj-1", conn=db) is None

    revoked = _find(db, authz.EVENT_MEMBER_REVOKED)
    assert len(revoked) == 1
    assert revoked[0].payload["uid"] == "cli:ubuntu"
    assert revoked[0].payload["role"] == "owner"
    granted = _find(db, authz.EVENT_MEMBER_GRANTED)
    assert len(granted) == 1
    assert granted[0].payload["uid"] == "new-target"
    assert granted[0].payload["role"] == "owner"
    assert granted[0].actor_uid == "human-admin"


def test_repair_upgrades_existing_member_via_role_changed(db):
    fx.add_member(db, "cli:ubuntu", "owner")
    fx.add_member(db, "new-target", "developer")
    fx.add_account(db, "human-admin", kind="human")
    fx.add_account(db, "new-target", kind="human")

    authz.repair_owner(
        "prj-1", "cli:ubuntu", "new-target",
        repaired_by="human-admin", conn=db,
    )
    assert authz.role_of("new-target", "prj-1", conn=db) == "owner"
    changed = _find(db, authz.EVENT_MEMBER_ROLE_CHANGED)
    assert changed[-1].payload["from_role"] == "developer"
    assert changed[-1].payload["to_role"] == "owner"


# ── CLI：propose / approve / owner repair ────────────────────────────


@pytest.fixture()
def cli_env(tmp_path, monkeypatch):
    """隔离的 flow.db + identity.db，返回 (flow_path, identity_path)。"""
    data = tmp_path / "data"
    data.mkdir()
    identity = data / "identity.db"
    flow = data / "flow.db"
    monkeypatch.setenv("SHEPHERD_HOME", str(tmp_path))
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(identity))
    monkeypatch.setenv("SHEPHERD_FLOW_DB_PATH", str(flow))
    monkeypatch.setattr(flow_db, "DB_PATH", str(flow))
    monkeypatch.setattr(flow_db, "FLOW_DB_PATH", str(flow))
    flow_db.ensure_schema()

    from shepherd.identity_store import IdentityStore

    with IdentityStore(str(identity)) as store:
        store.create_identity("human", uid=H_ADMIN, handle="admin-h")
        store.create_identity("human", uid=H_NEW, handle="new-h")
        store.create_identity("human", uid=H_TARGET, handle="target-h")
        store.create_identity("agent", uid=A_MAINT, handle="maint-a")
        store.create_identity("agent", uid=A_AGENT, handle="agent-a")
    return flow, identity


def _run_cli(monkeypatch, *argv: str) -> int:
    monkeypatch.setattr(sys, "argv", ["shepherd", *argv])
    args = cli._parse_args()
    rc = cli._handle_subcommand(args)
    assert rc is not None, f"子命令没接上 dispatch：{argv!r}"
    return rc


def _make_project(name: str, key: str, *, members: list[tuple[str, str]] | None = None):
    project = P.create_project(name, project_key=key, workspace_mode="none")
    resolvable = [m for m in (members or []) if not m[0].startswith("cli:")]
    if resolvable:
        authz.bootstrap_members(project.id, resolvable, granted_by="human-admin")
    # 历史的 cli:<osuser> 不可认证 owner 行（bootstrap 写路径已拒收该 subject）
    # —— 测试夹具直接落表来模拟存量脏数据。
    for uid, role in (members or []):
        if uid.startswith("cli:"):
            conn = sqlite3.connect(str(flow_db.DB_PATH))
            try:
                conn.execute(
                    "INSERT INTO project_members (project_id, uid, role, granted_by,"
                    " granted_at_ms, revoked_at_ms, revoked_by)"
                    " VALUES (?, ?, ?, 'legacy', 1, NULL, '')",
                    (project.id, uid, role),
                )
                conn.commit()
            finally:
                conn.close()
    return project


def _active_members(project_id: str) -> list[dict]:
    return authz.list_members(project_id)


def test_cli_propose_approve_owner_handover(cli_env, monkeypatch, capsys):
    project = _make_project(
        "交接项目", "HAND1",
        members=[(H_ADMIN, "owner"), (A_MAINT, "maintainer")],
    )

    rc = _run_cli(
        monkeypatch,
        "project", "member", "propose", "交接项目",
        "--uid", H_NEW, "--role", "owner", "--by", A_MAINT, "--reason", "交接",
    )
    out = capsys.readouterr().out
    assert rc == 0, out
    assert "grant_id=" in out
    grant_id = out.split("grant_id=")[1].split()[0].strip()

    # agent 批准 owner 失败
    rc = _run_cli(
        monkeypatch,
        "project", "member", "approve", grant_id, "--by", A_AGENT,
    )
    assert rc == 1
    assert authz.role_of(H_NEW, project.id) is None

    # active human 批准成功
    rc = _run_cli(
        monkeypatch,
        "project", "member", "approve", grant_id, "--by", H_ADMIN,
    )
    pasted = capsys.readouterr().out
    assert rc == 0, pasted
    assert grant_id in pasted
    assert authz.role_of(H_NEW, project.id) == "owner"


def test_cli_member_add_owner_rejected_via_real_parser(cli_env, monkeypatch):
    _make_project("直接加owner2", "ADD2", members=[(H_ADMIN, "owner")])
    monkeypatch.setattr(
        sys, "argv",
        ["shepherd", "project", "member", "add", "直接加owner2",
         "--uid", H_NEW, "--role", "owner"],
    )
    with pytest.raises(SystemExit):
        cli._parse_args()


def test_cli_owner_repair_success(cli_env, monkeypatch, capsys):
    project = _make_project(
        "修复项目", "FIX1", members=[("cli:ubuntu", "owner")]
    )

    rc = _run_cli(
        monkeypatch,
        "project", "owner", "repair", "修复项目",
        "--from", "cli:ubuntu", "--to", H_TARGET, "--by", H_ADMIN,
    )
    out = capsys.readouterr().out
    assert rc == 0, out
    owners = [
        m["uid"] for m in _active_members(project.id) if m["role"] == "owner"
    ]
    assert owners == [H_TARGET]
    assert authz.role_of("cli:ubuntu", project.id) is None


def test_cli_owner_repair_rejects_normal_owner(cli_env, monkeypatch):
    _make_project("正常owner项目", "FIX2", members=[(H_ADMIN, "owner")])
    rc = _run_cli(
        monkeypatch,
        "project", "owner", "repair", "正常owner项目",
        "--from", H_ADMIN, "--to", H_NEW, "--by", H_ADMIN,
    )
    assert rc == 1


def test_cli_owner_repair_rejects_non_human_approver(cli_env, monkeypatch):
    project = _make_project("非人审批", "FIX3", members=[("cli:ubuntu", "owner")])
    rc = _run_cli(
        monkeypatch,
        "project", "owner", "repair", "非人审批",
        "--from", "cli:ubuntu", "--to", H_TARGET, "--by", A_AGENT,
    )
    assert rc == 1
    assert authz.role_of("cli:ubuntu", project.id) == "owner"


def test_cli_owner_repair_requires_explicit_by(cli_env, monkeypatch):
    _make_project("缺by项目", "FIX4", members=[("cli:ubuntu", "owner")])
    monkeypatch.setattr(
        sys, "argv",
        ["shepherd", "project", "owner", "repair", "缺by项目",
         "--from", "cli:ubuntu", "--to", H_TARGET],
    )
    with pytest.raises(SystemExit):
        cli._parse_args()


def test_cli_by_default_never_uses_cli_owner(cli_env, monkeypatch, capsys):
    """``cli:`` owner 不是可认证主体：不给 ``--by`` 不能自动拿它当操作人。"""
    _make_project("cli默认", "DEF1", members=[("cli:ubuntu", "owner")])
    rc = _run_cli(
        monkeypatch,
        "project", "member", "add", "cli默认",
        "--uid", H_NEW, "--role", "developer",
    )
    assert rc == 2
    captured = capsys.readouterr()
    assert "--by" in captured.err
