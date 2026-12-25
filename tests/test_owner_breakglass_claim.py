"""#130 break-glass 项目 owner 任命（无活跃人类 owner 时）的验收测试。

覆盖（卡片验收清单逐条对应）：

- 有活跃人类 owner ⇒ 拒绝（``active_human_owner_exists``，409），不写成员、不写事件；
- 只有 agent owner ⇒ 允许 break-glass，目标成为 owner，现有 agent owner 不被撤销；
- target agent / 停用 human / 未知账号 ⇒ 拒绝（``target_not_active_human``）；
- agent 管理员自设 ⇒ 拒绝（``self_claim_forbidden``）；
- human 管理员自设（按身份映射）⇒ 允许；
- 非 admin / 匿名 ⇒ 拒绝（``platform_admin_required``）；
- 操作者身份映射不确定（无 agent.json / 别名歧义）⇒ fail closed；
- 缺 reason ⇒ 拒绝（``reason_required``）；
- 专用审计事件 ``owner.breakglass_claimed`` 字段齐全（operator/profile、unit 证明、
  target、reason、无活跃人类 owner 证据、时间），不是只写 ``member.granted``；
- 审计事件写不进去 ⇒ 整笔回滚（不留无痕任命）；
- 任命后该入口立即拒绝（存在活跃人类 owner 了），不产生常设旁路；
- 普通 owner 授予仍走 propose + human approve（回归不变）；``platform-admin`` 不进
  ``ROLE_ORDER``；
- CLI：``shepherd project owner claim <project> --to <uid> --reason <text>`` 真实
  parser + handler，``--by`` 不存在（伪造身份无效）。
"""

from __future__ import annotations

import json
import sqlite3
import sys
from types import SimpleNamespace

import _flow_foundation_db as fx
import pytest

import shepherd.cli as cli
from shepherd.flow import authz
from shepherd.flow import db as flow_db
from shepherd.flow import events as flow_events
from shepherd.flow import owner_claim
from shepherd.flow import projects as P
from shepherd.profile_cli import operator as operator_mod

ADMIN_PROFILE = "admin"
AGENT_ADMIN_UID = "AGENT00000000001"
OTHER_AGENT = "AGENT00000000002"
H_SELF = "0000000000000001"
H_TARGET = "0000000000000002"
H_OTHER = "0000000000000003"
H_INACTIVE = "0000000000000004"
PRJ = "prj-1"
NOW_MS = 1_800_000_000_000
UNIT = "shepherd-listener.service"
CGROUP = f"0::/user.slice/user-1000.slice/app.slice/{UNIT}\n"


# ══════════════════════════════════════════════════════════════════════════
# 夹具
# ══════════════════════════════════════════════════════════════════════════


def _write_profile(root, profile: str, *, agent_uid: str | None = None) -> None:
    """在 ``root/profiles/<profile>/`` 写 profile.yaml（platform-admin）+ 可选 agent.json。"""
    folder = root / "profiles" / profile
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "profile.yaml").write_text(
        f"profile:\n  name: {profile}\nrole: platform-admin\n", encoding="utf-8"
    )
    agent_json = folder / "agent.json"
    if agent_uid is None:
        if agent_json.exists():
            agent_json.unlink()
        return
    agent_json.write_text(json.dumps({"uid": agent_uid}), encoding="utf-8")


class World:
    def __init__(self, conn: sqlite3.Connection, tmp_path) -> None:
        self.conn = conn
        self.tmp_path = tmp_path

    def set_operator_identity(self, profile: str, uid: str | None) -> None:
        _write_profile(self.tmp_path, profile, agent_uid=uid)

    def events(self, action: str | None = None) -> list:
        items = flow_events.list_after(
            0, resource_type="project", resource_id=PRJ, conn=self.conn
        )
        return [e for e in items if action is None or e.action == action]

    def breakglass_events(self) -> list:
        return self.events(owner_claim.EVENT_OWNER_BREAKGLASS_CLAIMED)


@pytest.fixture()
def world(tmp_path, monkeypatch):
    monkeypatch.setenv("SHEPHERD_HOME", str(tmp_path))
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(tmp_path / "absent-identity.db"))
    monkeypatch.delenv("SHEPHERD_PROFILE", raising=False)
    monkeypatch.delenv("SHEPHERD_AGENT_UID", raising=False)
    path = tmp_path / "flow.db"
    conn = fx.make_db(path)
    fx.add_project(conn, PRJ)
    fx.add_account(conn, AGENT_ADMIN_UID, kind="agent")
    fx.add_account(conn, OTHER_AGENT, kind="agent")
    fx.add_account(conn, H_SELF, kind="human")
    fx.add_account(conn, H_TARGET, kind="human")
    fx.add_account(conn, H_OTHER, kind="human")
    fx.add_account(conn, H_INACTIVE, kind="human")
    conn.execute("UPDATE accounts SET status='disabled' WHERE uid = ?", (H_INACTIVE,))
    conn.commit()
    _write_profile(tmp_path, ADMIN_PROFILE, agent_uid=AGENT_ADMIN_UID)
    w = World(conn, tmp_path)
    yield w
    conn.close()


def _operator(
    *,
    profile: str = ADMIN_PROFILE,
    kind: str = "admin",
    role: str = "platform-admin",
    unit: str = UNIT,
    proven: bool = True,
    detail: str = "身份已证明：单元 shepherd-listener.service",
):
    return SimpleNamespace(
        kind=kind, profile=profile, role=role, unit=unit, proven=proven, detail=detail
    )


def _claim(
    world: World,
    *,
    target: str = H_TARGET,
    reason: str = "项目没有任何活跃人类 owner，需要 break-glass 恢复管理",
    operator=None,
    now_ms: int = NOW_MS,
):
    return owner_claim.claim_owner_breakglass(
        world.conn,
        project_id=PRJ,
        target_uid=target,
        reason=reason,
        operator=operator or _operator(),
        now_ms=now_ms,
    )


def _roles(world: World, project_id: str = PRJ) -> dict[str, str]:
    rows = world.conn.execute(
        "SELECT uid, role FROM project_members WHERE project_id = ? AND revoked_at_ms IS NULL",
        (project_id,),
    ).fetchall()
    return {str(r[0]): str(r[1]) for r in rows}


# ══════════════════════════════════════════════════════════════════════════
# A. 前置条件
# ══════════════════════════════════════════════════════════════════════════


def test_active_human_owner_blocks_breakglass(world):
    fx.add_member(world.conn, H_SELF, "owner", project_id=PRJ)
    with pytest.raises(owner_claim.OwnerClaimError) as ei:
        _claim(world)
    assert ei.value.code == owner_claim.CODE_ACTIVE_HUMAN_OWNER_EXISTS
    assert ei.value.http_status == 409
    assert _roles(world) == {H_SELF: "owner"}
    assert world.breakglass_events() == []
    assert authz.role_of(H_TARGET, PRJ, conn=world.conn) is None


def test_only_agent_owner_allows_breakglass(world):
    fx.add_member(world.conn, OTHER_AGENT, "owner", project_id=PRJ)
    result = _claim(world)

    assert result.project_id == PRJ
    assert result.target_uid == H_TARGET
    assert result.previous_role == ""
    assert result.operator_uid == AGENT_ADMIN_UID
    assert result.event_id > 0
    roles = _roles(world)
    assert roles[H_TARGET] == "owner"
    assert roles[OTHER_AGENT] == "owner"  # 不撤销现有 agent owner


def test_breakglass_event_fields_and_member_event(world):
    fx.add_member(world.conn, OTHER_AGENT, "owner", project_id=PRJ)
    _claim(world, reason="恢复管理权")

    dedicated = world.breakglass_events()
    assert len(dedicated) == 1
    ev = dedicated[0]
    assert ev.resource_type == "project"
    assert ev.resource_id == PRJ
    assert ev.project_id == PRJ
    assert ev.actor_uid == AGENT_ADMIN_UID
    assert ev.actor_agent == ADMIN_PROFILE
    assert ev.occurred_at_ms == NOW_MS

    payload = ev.payload
    assert payload["project_id"] == PRJ
    assert payload["target_uid"] == H_TARGET
    assert payload["target_role"] == "owner"
    assert payload["operator_profile"] == ADMIN_PROFILE
    assert payload["operator_uid"] == AGENT_ADMIN_UID
    assert payload["operator_role"] == "platform-admin"
    assert payload["operator_account_kind"] == "agent"
    assert payload["operator_unit"] == UNIT
    assert payload["operator_proven"] is True
    assert payload["reason"] == "恢复管理权"
    assert payload["active_human_owner_uids"] == []  # 无活跃人类 owner 的证据快照
    assert payload["claimed_at_ms"] == NOW_MS
    assert payload["self_claim"] is False

    # 成员变更事件也在，但专用审计事件不是它（两者同时在）
    granted = world.events(authz.EVENT_MEMBER_GRANTED)
    assert len(granted) == 1
    assert granted[0].payload["uid"] == H_TARGET
    assert granted[0].payload["role"] == "owner"
    assert granted[0].payload["source"] == owner_claim.SOURCE_BREAKGLASS_CLAIM
    assert granted[0].payload["reason"] == "恢复管理权"


def test_claim_closes_entry_once_active_human_owner_exists(world):
    fx.add_member(world.conn, OTHER_AGENT, "owner", project_id=PRJ)
    _claim(world, target=H_TARGET)
    with pytest.raises(owner_claim.OwnerClaimError) as ei:
        _claim(world, target=H_OTHER)
    assert ei.value.code == owner_claim.CODE_ACTIVE_HUMAN_OWNER_EXISTS
    assert authz.role_of(H_OTHER, PRJ, conn=world.conn) is None
    assert len(world.breakglass_events()) == 1


def test_upgrades_existing_member_via_role_changed(world):
    fx.add_member(world.conn, H_TARGET, "developer", project_id=PRJ)
    fx.add_member(world.conn, OTHER_AGENT, "owner", project_id=PRJ)
    result = _claim(world)
    assert result.previous_role == "developer"
    assert _roles(world)[H_TARGET] == "owner"
    changed = world.events(authz.EVENT_MEMBER_ROLE_CHANGED)
    assert len(changed) == 1
    assert changed[0].payload["from_role"] == "developer"
    assert changed[0].payload["to_role"] == "owner"
    assert changed[0].payload["source"] == owner_claim.SOURCE_BREAKGLASS_CLAIM
    rows = world.conn.execute(
        "SELECT COUNT(*) FROM project_members"
        " WHERE project_id = ? AND uid = ? AND revoked_at_ms IS NULL",
        (PRJ, H_TARGET),
    ).fetchone()[0]
    assert rows == 1
    assert len(world.breakglass_events()) == 1


# ══════════════════════════════════════════════════════════════════════════
# B. 目标限制
# ══════════════════════════════════════════════════════════════════════════


def test_target_agent_rejected(world):
    with pytest.raises(owner_claim.OwnerClaimError) as ei:
        _claim(world, target=OTHER_AGENT)
    assert ei.value.code == owner_claim.CODE_TARGET_NOT_ACTIVE_HUMAN
    assert _roles(world) == {}
    assert world.breakglass_events() == []


def test_target_inactive_human_rejected(world):
    with pytest.raises(owner_claim.OwnerClaimError) as ei:
        _claim(world, target=H_INACTIVE)
    assert ei.value.code == owner_claim.CODE_TARGET_NOT_ACTIVE_HUMAN
    assert _roles(world) == {}
    assert world.breakglass_events() == []


def test_target_unknown_account_rejected(world):
    with pytest.raises(owner_claim.OwnerClaimError) as ei:
        _claim(world, target="0000000000000009")
    assert ei.value.code == owner_claim.CODE_TARGET_NOT_ACTIVE_HUMAN
    assert _roles(world) == {}
    assert world.breakglass_events() == []


def test_agent_admin_cannot_claim_itself(world):
    with pytest.raises(owner_claim.OwnerClaimError) as ei:
        _claim(world, target=AGENT_ADMIN_UID)
    assert ei.value.code == owner_claim.CODE_SELF_CLAIM_FORBIDDEN
    assert _roles(world) == {}
    assert world.breakglass_events() == []


def test_human_admin_can_claim_itself_via_identity_mapping(world):
    world.set_operator_identity(ADMIN_PROFILE, H_SELF)
    result = _claim(world, target=H_SELF)
    assert result.target_uid == H_SELF
    assert _roles(world)[H_SELF] == "owner"
    ev = world.breakglass_events()[0]
    assert ev.payload["self_claim"] is True
    assert ev.payload["operator_account_kind"] == "human"
    assert ev.payload["operator_uid"] == H_SELF


def test_human_admin_can_claim_another_active_human(world):
    world.set_operator_identity(ADMIN_PROFILE, H_SELF)
    result = _claim(world, target=H_TARGET)
    assert result.target_uid == H_TARGET
    ev = world.breakglass_events()[0]
    assert ev.payload["self_claim"] is False
    assert ev.payload["operator_uid"] == H_SELF


# ══════════════════════════════════════════════════════════════════════════
# C. 操作者限制（证明）
# ══════════════════════════════════════════════════════════════════════════


@pytest.mark.parametrize(
    "who",
    [
        _operator(kind="anonymous", profile="", role="", unit="", proven=False),
        _operator(kind="human", profile="", role="", unit="", proven=False),
        _operator(kind="agent", role="platform-admin", proven=False),
        _operator(kind="agent", role="standard", proven=True),
    ],
    ids=["anonymous", "human-without-profile", "unproven-admin", "agent"],
)
def test_non_admin_operator_rejected(world, who):
    with pytest.raises(owner_claim.OwnerClaimError) as ei:
        _claim(world, operator=who)
    assert ei.value.code == owner_claim.CODE_PLATFORM_ADMIN_REQUIRED
    assert _roles(world) == {}
    assert world.breakglass_events() == []


def test_unresolved_operator_identity_fails_closed(world):
    world.set_operator_identity(ADMIN_PROFILE, None)  # 没有 agent.json ⇒ 无权威映射
    with pytest.raises(owner_claim.OwnerClaimError) as ei:
        _claim(world)
    assert ei.value.code == owner_claim.CODE_OPERATOR_IDENTITY_UNRESOLVED
    assert ei.value.exit_code == owner_claim.EXIT_IDENTITY_UNKNOWN
    assert _roles(world) == {}
    assert world.breakglass_events() == []


def test_ambiguous_operator_identity_fails_closed(tmp_path, monkeypatch):
    from shepherd.identity_store import IdentityStore

    monkeypatch.setenv("SHEPHERD_HOME", str(tmp_path))
    identity_db = tmp_path / "identity.db"
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(identity_db))
    monkeypatch.delenv("SHEPHERD_PROFILE", raising=False)
    monkeypatch.delenv("SHEPHERD_AGENT_UID", raising=False)
    path = tmp_path / "flow.db"
    conn = fx.make_db(path)
    fx.add_project(conn, PRJ)
    fx.add_account(conn, AGENT_ADMIN_UID, kind="agent")
    fx.add_account(conn, OTHER_AGENT, kind="agent")
    fx.add_account(conn, H_TARGET, kind="human")
    conn.commit()
    with IdentityStore(str(identity_db)) as store:
        store.create_identity("agent", uid=OTHER_AGENT, handle="other-agent")
        store.set_legacy_alias("shepherd", ADMIN_PROFILE, OTHER_AGENT)
    _write_profile(tmp_path, ADMIN_PROFILE, agent_uid=AGENT_ADMIN_UID)  # 两个来源指向不同 uid
    try:
        with pytest.raises(owner_claim.OwnerClaimError) as ei:
            owner_claim.claim_owner_breakglass(
                conn,
                project_id=PRJ,
                target_uid=H_TARGET,
                reason="歧义映射",
                operator=_operator(),
                now_ms=NOW_MS,
            )
        assert ei.value.code == owner_claim.CODE_OPERATOR_IDENTITY_UNRESOLVED
        assert ei.value.details.get("resolution_status") == "ambiguous"
        assert _roles_conn(conn, PRJ) == {}
    finally:
        conn.close()


def _roles_conn(conn: sqlite3.Connection, project_id: str) -> dict[str, str]:
    rows = conn.execute(
        "SELECT uid, role FROM project_members WHERE project_id = ? AND revoked_at_ms IS NULL",
        (project_id,),
    ).fetchall()
    return {str(r[0]): str(r[1]) for r in rows}


# ══════════════════════════════════════════════════════════════════════════
# D. 参数 / 单事务 / 回归
# ══════════════════════════════════════════════════════════════════════════


@pytest.mark.parametrize("reason", ["", "   ", "\n\t"])
def test_missing_reason_rejected(world, reason):
    with pytest.raises(owner_claim.OwnerClaimError) as ei:
        _claim(world, reason=reason)
    assert ei.value.code == owner_claim.CODE_REASON_REQUIRED
    assert _roles(world) == {}
    assert world.breakglass_events() == []


def test_missing_target_or_project_rejected(world):
    with pytest.raises(owner_claim.OwnerClaimError) as ei:
        _claim(world, target="")
    assert ei.value.code == owner_claim.CODE_INVALID_ARGUMENT
    with pytest.raises(owner_claim.OwnerClaimError) as ei2:
        owner_claim.claim_owner_breakglass(
            world.conn,
            project_id="no-such-project",
            target_uid=H_TARGET,
            reason="r",
            operator=_operator(),
            now_ms=NOW_MS,
        )
    assert ei2.value.code == owner_claim.CODE_PROJECT_NOT_FOUND


def test_audit_event_failure_rolls_back_membership(world):
    world.conn.execute("DROP TABLE domain_events")
    world.conn.commit()
    with pytest.raises(owner_claim.OwnerClaimError) as ei:
        _claim(world)
    assert ei.value.code == owner_claim.CODE_AUDIT_EVENT_UNAVAILABLE
    # 整笔回滚：成员没有变成 owner，不留无痕任命
    assert _roles(world) == {}
    assert authz.role_of(H_TARGET, PRJ, conn=world.conn) is None


def test_normal_owner_grant_still_requires_human_approval(world):
    fx.add_member(world.conn, H_SELF, "owner", project_id=PRJ)
    fx.add_member(world.conn, H_TARGET, "maintainer", project_id=PRJ)
    with pytest.raises(authz.AuthzError) as ei:
        authz.grant(PRJ, H_OTHER, "owner", granted_by=H_TARGET, conn=world.conn)
    assert ei.value.code == authz.CODE_PENDING_HUMAN_APPROVAL
    assert authz.role_of(H_OTHER, PRJ, conn=world.conn) is None


def test_platform_admin_is_not_a_project_role():
    assert "platform-admin" not in authz.ROLE_ORDER
    assert "platform_admin" not in authz.ROLE_ORDER
    assert set(authz.ROLE_ORDER) == {"reporter", "developer", "maintainer", "owner"}


# ══════════════════════════════════════════════════════════════════════════
# E. CLI：shepherd project owner claim
# ══════════════════════════════════════════════════════════════════════════


@pytest.fixture()
def cli_env(tmp_path, monkeypatch):
    monkeypatch.setenv("SHEPHERD_HOME", str(tmp_path))
    data = tmp_path / "data"
    data.mkdir()
    identity = data / "identity.db"
    flow = data / "flow.db"
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(identity))
    monkeypatch.setenv("SHEPHERD_FLOW_DB_PATH", str(flow))
    monkeypatch.delenv("SHEPHERD_PROFILE", raising=False)
    monkeypatch.delenv("SHEPHERD_AGENT_UID", raising=False)
    monkeypatch.setattr(flow_db, "DB_PATH", str(flow))
    monkeypatch.setattr(flow_db, "FLOW_DB_PATH", str(flow))
    conn = fx.make_db(flow)
    conn.close()

    from shepherd.identity_store import IdentityStore

    with IdentityStore(str(identity)) as store:
        store.create_identity("human", uid=H_SELF, handle="self-h")
        store.create_identity("human", uid=H_TARGET, handle="target-h")
        store.create_identity("human", uid=H_OTHER, handle="other-h")
        store.create_identity("human", uid=H_INACTIVE, handle="inactive-h", status="disabled")
        store.create_identity("agent", uid=AGENT_ADMIN_UID, handle="admin-agent")
        store.create_identity("agent", uid=OTHER_AGENT, handle="owner-agent")
    yield tmp_path


def _run_cli(monkeypatch, *argv: str) -> int:
    monkeypatch.setattr(sys, "argv", ["shepherd", *argv])
    args = cli._parse_args()
    rc = cli._handle_subcommand(args)
    assert rc is not None, f"子命令没接上 dispatch：{argv!r}"
    return rc


def _stub_admin_cgroup(monkeypatch) -> None:
    monkeypatch.setattr(operator_mod, "cgroup_text", lambda: CGROUP)


def _make_project(name: str, key: str, members: list[tuple[str, str]] | None = None) -> str:
    project = P.create_project(name, project_key=key, workspace_mode="none")
    conn = sqlite3.connect(flow_db.DB_PATH)
    conn.row_factory = sqlite3.Row
    try:
        for uid, role in members or []:
            fx.add_member(conn, uid, role, project_id=project.id)
    finally:
        conn.close()
    return project.id


def _cli_roles(project_id: str) -> dict[str, str]:
    conn = sqlite3.connect(flow_db.DB_PATH)
    conn.row_factory = sqlite3.Row
    try:
        return _roles_conn(conn, project_id)
    finally:
        conn.close()


def _cli_events(project_id: str, action: str) -> list:
    conn = sqlite3.connect(flow_db.DB_PATH)
    conn.row_factory = sqlite3.Row
    try:
        return [
            e
            for e in flow_events.list_after(0, conn=conn)
            if e.resource_id == project_id and e.action == action
        ]
    finally:
        conn.close()


def test_cli_claim_success(cli_env, monkeypatch, capsys):
    project_id = _make_project(
        "破玻璃项目", "BG01", members=[(OTHER_AGENT, "owner")]
    )
    _write_profile(cli_env, ADMIN_PROFILE, agent_uid=AGENT_ADMIN_UID)
    monkeypatch.setenv("SHEPHERD_PROFILE", ADMIN_PROFILE)
    _stub_admin_cgroup(monkeypatch)

    rc = _run_cli(
        monkeypatch,
        "project", "owner", "claim", "破玻璃项目",
        "--to", H_TARGET, "--reason", "只有 agent owner，需要人类接管",
    )
    out = capsys.readouterr().out
    assert rc == 0, out
    assert f"owner={H_TARGET}" in out
    assert "by_profile=admin" in out
    roles = _cli_roles(project_id)
    assert roles[H_TARGET] == "owner"
    assert roles[OTHER_AGENT] == "owner"
    events = _cli_events(project_id, owner_claim.EVENT_OWNER_BREAKGLASS_CLAIMED)
    assert len(events) == 1
    assert events[0].payload["reason"] == "只有 agent owner，需要人类接管"


def test_cli_claim_human_admin_self_claim(cli_env, monkeypatch, capsys):
    project_id = _make_project("自领项目", "BG02")
    _write_profile(cli_env, ADMIN_PROFILE, agent_uid=H_SELF)
    monkeypatch.setenv("SHEPHERD_PROFILE", ADMIN_PROFILE)
    _stub_admin_cgroup(monkeypatch)

    rc = _run_cli(
        monkeypatch,
        "project", "owner", "claim", "自领项目",
        "--to", H_SELF, "--reason", "人类管理员本人接管",
    )
    out = capsys.readouterr().out
    assert rc == 0, out
    assert _cli_roles(project_id)[H_SELF] == "owner"


def test_cli_claim_rejects_when_human_owner_exists(cli_env, monkeypatch, capsys):
    project_id = _make_project(
        "已有人类owner", "BG03", members=[(H_SELF, "owner"), (OTHER_AGENT, "maintainer")]
    )
    _write_profile(cli_env, ADMIN_PROFILE, agent_uid=AGENT_ADMIN_UID)
    monkeypatch.setenv("SHEPHERD_PROFILE", ADMIN_PROFILE)
    _stub_admin_cgroup(monkeypatch)

    rc = _run_cli(
        monkeypatch,
        "project", "owner", "claim", "已有人类owner",
        "--to", H_TARGET, "--reason", "尝试接管",
    )
    err = capsys.readouterr().err
    assert rc == 2
    assert owner_claim.CODE_ACTIVE_HUMAN_OWNER_EXISTS in err
    assert _cli_roles(project_id).get(H_TARGET) is None
    assert _cli_events(project_id, owner_claim.EVENT_OWNER_BREAKGLASS_CLAIMED) == []


def test_cli_claim_rejects_non_admin(cli_env, monkeypatch, capsys):
    project_id = _make_project("非管理员项目", "BG04")
    _write_profile(cli_env, ADMIN_PROFILE, agent_uid=AGENT_ADMIN_UID)
    _stub_admin_cgroup(monkeypatch)
    # 匿名（无 SHEPHERD_PROFILE、非 TTY）
    rc = _run_cli(
        monkeypatch,
        "project", "owner", "claim", "非管理员项目",
        "--to", H_TARGET, "--reason", "匿名尝试",
    )
    err = capsys.readouterr().err
    assert rc == 2
    assert owner_claim.CODE_PLATFORM_ADMIN_REQUIRED in err

    # 声明 role 但单元不符 ⇒ 只是 agent，不是 admin
    monkeypatch.setenv("SHEPHERD_PROFILE", ADMIN_PROFILE)
    monkeypatch.setattr(
        operator_mod, "cgroup_text", lambda: "0::/user.slice/app.slice/hermes-worker.scope\n"
    )
    rc = _run_cli(
        monkeypatch,
        "project", "owner", "claim", "非管理员项目",
        "--to", H_TARGET, "--reason", "单元不符尝试",
    )
    err = capsys.readouterr().err
    assert rc == 2
    assert owner_claim.CODE_PLATFORM_ADMIN_REQUIRED in err
    assert _cli_roles(project_id) == {}


def test_cli_claim_unresolved_identity_exit_3(cli_env, monkeypatch, capsys):
    project_id = _make_project("无映射项目", "BG05")
    _write_profile(cli_env, ADMIN_PROFILE, agent_uid=None)
    monkeypatch.setenv("SHEPHERD_PROFILE", ADMIN_PROFILE)
    _stub_admin_cgroup(monkeypatch)

    rc = _run_cli(
        monkeypatch,
        "project", "owner", "claim", "无映射项目",
        "--to", H_TARGET, "--reason", "无映射",
    )
    err = capsys.readouterr().err
    assert rc == 3
    assert owner_claim.CODE_OPERATOR_IDENTITY_UNRESOLVED in err
    assert _cli_roles(project_id) == {}


def test_cli_claim_empty_reason_rejected(cli_env, monkeypatch, capsys):
    project_id = _make_project("空理由项目", "BG06")
    _write_profile(cli_env, ADMIN_PROFILE, agent_uid=AGENT_ADMIN_UID)
    monkeypatch.setenv("SHEPHERD_PROFILE", ADMIN_PROFILE)
    _stub_admin_cgroup(monkeypatch)

    rc = _run_cli(
        monkeypatch,
        "project", "owner", "claim", "空理由项目",
        "--to", H_TARGET, "--reason", "   ",
    )
    err = capsys.readouterr().err
    assert rc == 2
    assert owner_claim.CODE_REASON_REQUIRED in err
    assert _cli_roles(project_id) == {}


def test_cli_claim_has_no_by_flag(cli_env, monkeypatch):
    """--by / 自述身份不存在：argparse 直接拒（伪造身份无效）。"""
    monkeypatch.setattr(
        sys, "argv",
        ["shepherd", "project", "owner", "claim", "某项目",
         "--to", H_TARGET, "--reason", "r", "--by", AGENT_ADMIN_UID],
    )
    with pytest.raises(SystemExit):
        cli._parse_args()


def test_cli_claim_requires_reason_flag(cli_env, monkeypatch):
    monkeypatch.setattr(
        sys, "argv",
        ["shepherd", "project", "owner", "claim", "某项目", "--to", H_TARGET],
    )
    with pytest.raises(SystemExit):
        cli._parse_args()
