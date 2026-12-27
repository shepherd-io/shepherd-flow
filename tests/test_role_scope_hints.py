"""#147 · 角色提升时提示所需 grant scopes + ``grant_missing`` 诊断。

覆盖：

1. ``flow/grant_policy.py`` 的角色 → required self scopes 推导（唯一推导源；
   maintainer 额外 5 项 opt-in、developer 恰为默认 7 项、owner 不产出建议、
   永不混入 ``:owner`` 组）；
2. ``role_scope_hint`` 的适用性 / fail-closed 口径（human 不误报、读取失败不声称
   ``all held``）；
3. CLI ``project member add`` 输出与 HTTP ``PUT .../members/{uid}`` 200/201 body
   的新字段（含 no-op 与 human 目标）；
4. ``flow/subjects.py::_check_grant`` 的 role_satisfied 诊断（角色满足才给
   ``next_action``；不满足不误报；永不授予分支保持原语义、不改 level/code）；
5. ``DEFAULT_SELF_GRANTS`` 未变、提示不产生任何授权写入。
"""

from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path
from typing import Any

import _flow_foundation_db as fx  # noqa: F401  (与其它 API 测试同一引导)
import pytest
import yaml
from _api_world import World

import shepherd.cli as cli
from shepherd import identity_ownership as ownership
from shepherd.flow import authz, grant_policy, subjects
from shepherd.flow import db as flow_db
from shepherd.flow import projects as P
from shepherd.identity_store import IdentityStore

REPO_ROOT = Path(__file__).resolve().parents[1]
CONTRACT = REPO_ROOT / "docs" / "contracts" / "api-v1.yaml"

PRJ = "prj-1"
OWNER = "human-owner"
AGENT = "agent-1"
H_DEV = "human-dev"
H_MAINT = "human-maint"

OPT_IN_5 = (
    "issue:archive",
    "project:write",
    "task:manage",
    "version:manage",
    "sprint:manage",
)


def _call(
    world: World,
    method: str,
    path: str,
    *,
    token: str,
    body: dict[str, Any] | None = None,
    idem: str | None = None,
):
    headers: dict[str, str] = {"Authorization": f"Bearer {token}"}
    payload = b""
    if body is not None:
        headers["Content-Type"] = "application/json"
        payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
    if idem is not None:
        headers["Idempotency-Key"] = idem
    return world.app.handle(method, path, headers, payload)


def _grant_scopes(uid: str) -> list[str]:
    return sorted(str(g.scope) for g in ownership.grant_rows_of(uid))


# ── 1. 角色 → required scopes 推导（纯函数）────────────────────────────────


def test_required_scopes_derivation_and_opt_in_five():
    maint = grant_policy.required_scopes_for_role("maintainer")
    assert set(maint) == set(ownership.SELF_SCOPES)
    assert len(maint) == 12
    assert set(OPT_IN_5) <= set(maint)

    dev = grant_policy.required_scopes_for_role("developer")
    assert set(dev) == set(ownership.DEFAULT_SELF_GRANTS)
    assert len(dev) == 7

    reporter = grant_policy.required_scopes_for_role("reporter")
    assert set(reporter) < set(ownership.DEFAULT_SELF_GRANTS)
    assert {"issue:read", "issue:write", "project:read"} <= set(reporter)


def test_owner_and_unknown_roles_produce_no_self_suggestions():
    assert grant_policy.required_scopes_for_role("owner") == ()
    assert grant_policy.required_scopes_for_role("") == ()
    assert grant_policy.required_scopes_for_role("bogus") == ()
    for role in ("reporter", "developer", "maintainer", "owner"):
        scopes = grant_policy.required_scopes_for_role(role)
        assert not any(scope.endswith(":owner") for scope in scopes)


def test_derivation_covers_every_mapped_action_scope():
    """从 ACTION_GRANT_SCOPE 反向校验：每个动作的作用域都在其角色档的 required 里。"""
    for action, role in authz.ACTION_MIN_ROLE.items():
        scope = grant_policy.scope_for_action(action)
        if scope is None:
            continue
        if role not in grant_policy.ROLE_SCOPE_HINT_TIERS:
            continue
        assert scope in grant_policy.required_scopes_for_role(role), (action, role, scope)


def test_default_self_grants_unchanged():
    assert ownership.DEFAULT_SELF_GRANTS == (
        "issue:read",
        "issue:write",
        "task:read_own",
        "task:work",
        "project:read",
        "file:read",
        "file:write",
    )


# ── 2. role_scope_hint（hermetic 身份账本）────────────────────────────────


@pytest.fixture()
def hint_env(tmp_path, monkeypatch):
    identity = tmp_path / "identity" / "identity.db"
    identity.parent.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(identity))
    flow_path = tmp_path / "flow-hint.db"
    conn = fx.make_db(flow_path)
    fx.add_project(conn, PRJ)
    fx.add_account(conn, "agent-hint", kind="agent", owner_uid="human-hint")
    fx.add_account(conn, "human-hint", kind="human")
    fx.bind_agent("agent-hint", "human-hint")
    yield conn
    conn.close()


def test_hint_points_at_opt_in_four_and_command_with_full_set(hint_env):
    before = _grant_scopes("agent-hint")
    hint = grant_policy.role_scope_hint("agent-hint", "maintainer", conn=hint_env)

    assert hint.applicable is True
    assert hint.grants_status == grant_policy.GRANTS_STATUS_OK
    assert set(hint.missing_scopes or ()) == set(OPT_IN_5)
    assert hint.all_held is False
    cmd = hint.next_step
    assert cmd.startswith("shepherd ownership grants set --agent agent-hint --actor human-hint")
    # grants set 是完整替换：命令里必须带上现有全部授权 + 缺失项
    for scope in before:
        assert f"--grant {scope}" in cmd
    for scope in OPT_IN_5:
        assert f"--grant {scope}" in cmd
    # 只读提示，绝不写授权行
    assert _grant_scopes("agent-hint") == before


def test_hint_developer_defaults_are_all_held_and_reporter_quiet(hint_env):
    dev = grant_policy.role_scope_hint("agent-hint", "developer", conn=hint_env)
    assert dev.applicable and dev.all_held and dev.missing_scopes == ()
    assert dev.next_step == ""

    rep = grant_policy.role_scope_hint("agent-hint", "reporter", conn=hint_env)
    assert rep.applicable and rep.all_held and rep.next_step == ""

    assert grant_policy.missing_scopes_for_role("agent-hint", "developer", conn=hint_env) == ()
    assert set(
        grant_policy.missing_scopes_for_role("agent-hint", "maintainer", conn=hint_env)
    ) == set(OPT_IN_5)


def test_hint_owner_and_human_are_not_applicable(hint_env):
    owner_hint = grant_policy.role_scope_hint("human-hint", "owner", conn=hint_env)
    assert owner_hint.applicable is False
    assert owner_hint.required_scopes == () and owner_hint.missing_scopes == ()
    assert owner_hint.next_step == ""
    fields = owner_hint.to_projection()
    assert fields["required_scopes"] == [] and fields["missing_scopes"] == []

    human_hint = grant_policy.role_scope_hint("human-hint", "maintainer", conn=hint_env)
    assert human_hint.applicable is False
    assert human_hint.required_scopes == () and human_hint.missing_scopes == ()
    assert human_hint.next_step == ""
    assert human_hint.to_projection()["permission_hint"]["grants_status"] == "not_applicable"


def test_hint_read_failure_is_fail_closed_not_all_held(hint_env, monkeypatch):
    monkeypatch.setattr(
        grant_policy,
        "_grants_available_rows",
        lambda uid: (None, grant_policy.GRANTS_STATUS_UNAVAILABLE),
    )
    hint = grant_policy.role_scope_hint("agent-hint", "maintainer", conn=hint_env)
    assert hint.applicable is True
    assert hint.grants_status == grant_policy.GRANTS_STATUS_UNAVAILABLE
    assert hint.missing_scopes is None
    assert hint.all_held is False
    fields = hint.to_projection()
    assert fields["missing_scopes"] is None
    assert fields["permission_hint"]["all_held"] is False


# ── 3. HTTP PUT 200 body 新字段 + contract ────────────────────────────────


@pytest.fixture()
def world(tmp_path):
    w = World(tmp_path)
    try:
        w.add_project(PRJ, name="role-hint", project_key="RHNT")
        for uid in (OWNER, H_DEV, H_MAINT):
            w.add_account(uid, kind="human", status="active")
        w.add_member(OWNER, "owner", project_id=PRJ, granted_at_ms=1_700_000_000_000)
        w.add_member(H_DEV, "developer", project_id=PRJ, granted_at_ms=1_700_000_000_001)
        w.mint(AGENT, kind="agent", label=AGENT, binding_owner="agent-1-owner")
        # 把 agent 的授权重置为默认 7 项（World.mint 默认会把全部 self scope 铺满）
        w.bind_agent(AGENT, "agent-1-owner", grants=tuple(ownership.DEFAULT_SELF_GRANTS))
        yield w
    finally:
        w.close()


def test_api_put_member_carries_scope_hints_and_never_grants(world):
    owner_tok = world.mint(OWNER, kind="human", label=OWNER)
    before = _grant_scopes(AGENT)

    created = _call(
        world,
        "PUT",
        f"/v1/projects/{PRJ}/members/{AGENT}",
        token=owner_tok,
        idem="hint-add-maint",
        body={"role": "maintainer", "expected_revision": 0},
    )
    assert created.status == 201, created.payload
    assert created.payload["uid"] == AGENT and created.payload["role"] == "maintainer"
    assert "permitted_actions" in created.payload
    assert set(created.payload["required_scopes"]) == set(ownership.SELF_SCOPES)
    assert set(created.payload["missing_scopes"]) == set(OPT_IN_5)
    hint = created.payload["permission_hint"]
    assert hint["applicable"] is True and hint["all_held"] is False
    assert hint["grants_status"] == "ok"
    assert "shepherd ownership grants set --agent " + AGENT in hint["next_step"]
    assert "--actor agent-1-owner" in hint["next_step"]
    assert "--grant task:manage" in hint["next_step"]
    # 绝不自动授予：授权行一字不变
    assert _grant_scopes(AGENT) == before

    # readback 与 PUT 同形
    detail = world.get(f"/v1/projects/{PRJ}/members/{AGENT}", token=owner_tok)
    assert detail.status == 200
    assert detail.payload == created.payload

    # 幂等 no-op 也携带一致字段
    rev = created.payload["revision"]
    noop = _call(
        world,
        "PUT",
        f"/v1/projects/{PRJ}/members/{AGENT}",
        token=owner_tok,
        idem="hint-noop-maint",
        body={"role": "maintainer", "expected_revision": rev},
    )
    assert noop.status == 200, noop.payload
    assert set(noop.payload["missing_scopes"]) == set(OPT_IN_5)
    assert noop.payload["permission_hint"]["applicable"] is True
    assert _grant_scopes(AGENT) == before


def test_api_human_target_gets_no_grant_suggestions(world):
    owner_tok = world.mint(OWNER, kind="human", label=OWNER)
    created = _call(
        world,
        "PUT",
        f"/v1/projects/{PRJ}/members/{H_DEV}",
        token=owner_tok,
        idem="hint-human-maint",
        body={"role": "maintainer", "expected_revision": 1_700_000_000_001},
    )
    assert created.status == 200, created.payload
    assert created.payload["required_scopes"] == []
    assert created.payload["missing_scopes"] == []
    hint = created.payload["permission_hint"]
    assert hint["applicable"] is False
    assert hint["all_held"] is False
    assert hint["grants_status"] == "not_applicable"
    assert hint["next_step"] == ""


def test_contract_declares_new_member_fields():
    spec = yaml.safe_load(CONTRACT.read_text(encoding="utf-8"))
    schemas = spec["components"]["schemas"]
    member = schemas["ProjectMember"]
    for field in ("required_scopes", "missing_scopes", "permission_hint"):
        assert field in member["properties"]
    assert set(member["required"]) >= {"permitted_actions", "required_scopes", "permission_hint"}
    hint = schemas["ProjectMemberPermissionHint"]
    assert {"applicable", "all_held", "grants_status", "next_step"} <= set(hint["properties"])


# ── 4. _check_grant 诊断 ──────────────────────────────────────────────────


@pytest.fixture()
def gate_env(tmp_path, monkeypatch):
    identity = tmp_path / "identity" / "identity.db"
    identity.parent.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(identity))
    monkeypatch.setattr(subjects, "_legacy_warned_at", {})
    conn = fx.make_db(tmp_path / "flow-gate.db")
    fx.add_project(conn, PRJ)
    fx.add_account(conn, "agent-g", kind="agent", owner_uid="human-g")
    fx.add_account(conn, "human-g", kind="human")
    fx.add_member(conn, "agent-g", "developer", project_id=PRJ)
    fx.add_member(conn, "human-g", "owner", project_id=PRJ)
    fx.bind_agent("agent-g", "human-g")
    yield conn
    conn.close()


def _cred(uid: str = "agent-g", *, owner: str = "human-g", acting_as: str = "self"):
    return subjects.Credential(
        uid, key_label="k", owner_uid=owner, authz_revision=1, acting_as=acting_as
    )


def _grant_failure(conn, action: str, *, acting_as: str = "self"):
    subject = subjects.verified_subject(
        _cred(acting_as=acting_as), conn=conn, project_id=PRJ, action=action
    )
    assert subject.verified is False
    assert subject.failed_level == subjects.LEVEL_GRANT
    assert subject.code == subjects.CODE_GRANT_MISSING
    assert subject.failed is not None
    return subject


def test_check_grant_role_not_satisfied_does_not_suggest_grants(gate_env):
    subject = _grant_failure(gate_env, "task:dispatch")
    check = subject.failed
    assert check is not None
    assert check.details.get("role_satisfied") is False
    assert check.details.get("missing_scope") == "task:manage"
    assert "next_action" not in check.details
    assert "grants set" not in check.detail
    # 六级顺序不变：授权级失败即停，项目级未被评估
    assert subjects.LEVEL_PROJECT_AUTHORIZED not in subject.evaluated_levels


def test_check_grant_role_satisfied_diagnoses_missing_global_scope(gate_env):
    gate_env.execute(
        "UPDATE project_members SET role = 'maintainer' WHERE project_id = ? AND uid = ?",
        (PRJ, "agent-g"),
    )
    gate_env.commit()
    before = _grant_scopes("agent-g")

    subject = _grant_failure(gate_env, "task:dispatch")
    check = subject.failed
    assert check is not None
    assert check.details["role_satisfied"] is True
    assert check.details["missing_scope"] == "task:manage"
    assert check.details["project_role"] == "maintainer"
    next_action = str(check.details["next_action"])
    assert next_action.startswith(
        "shepherd ownership grants set --agent agent-g --actor human-g"
    )
    assert "--grant task:manage" in next_action
    # 完整替换：默认 7 项必须一并留在命令里，否则会被清掉
    for scope in before:
        assert f"--grant {scope}" in next_action
    assert "role_satisfied=true" in check.detail
    assert "缺的是全局 grant scope" in check.detail
    # 仍卡在授权级、不放行、code 不变
    assert subject.code == subjects.CODE_GRANT_MISSING
    assert not _grant_scopes("agent-g") == []

    payload = subject.to_dict()
    grant_check = [c for c in payload["checks"] if c["level"] == subjects.LEVEL_GRANT][-1]
    assert grant_check["details"]["role_satisfied"] is True


def test_check_grant_never_grantable_branch_unchanged(gate_env):
    gate_env.execute(
        "UPDATE project_members SET role = 'owner' WHERE project_id = ? AND uid = ?",
        (PRJ, "agent-g"),
    )
    gate_env.commit()
    subject = _grant_failure(gate_env, "issue:delete")
    check = subject.failed
    assert check is not None
    assert "永不授予" in check.detail
    assert "next_action" not in check.details
    assert "grants set" not in check.detail


# ── 5. CLI member add 输出 ────────────────────────────────────────────────


H_ADMIN = "0000000000000001"
H_NEW = "0000000000000002"
H_OTHER = "0000000000000003"
A_MAINT = "AGENT00000000001"
A_ALL = "AGENT00000000002"


@pytest.fixture()
def cli_env(tmp_path, monkeypatch):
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
    with IdentityStore(str(identity)) as store:
        store.create_identity("human", uid=H_ADMIN, handle="admin-h")
        store.create_identity("human", uid=H_NEW, handle="new-h")
        store.create_identity("human", uid=H_OTHER, handle="other-h")
        store.create_identity("agent", uid=A_MAINT, handle="maint-a")
        store.create_identity("agent", uid=A_ALL, handle="all-a")
    conn = sqlite3.connect(str(flow))
    try:
        conn.executescript(fx.IDENTITY_DDL)
        fx.add_account(conn, H_ADMIN, kind="human")
        fx.add_account(conn, H_NEW, kind="human")
        fx.add_account(conn, H_OTHER, kind="human")
        fx.add_account(conn, A_MAINT, kind="agent", owner_uid=H_OTHER)
        fx.add_account(conn, A_ALL, kind="agent", owner_uid=H_OTHER)
    finally:
        conn.close()
    fx.bind_agent(A_MAINT, H_OTHER, grants=tuple(ownership.DEFAULT_SELF_GRANTS))
    fx.bind_agent(A_ALL, H_OTHER, grants=tuple(ownership.SELF_SCOPES))
    yield flow, identity


def _run_cli(monkeypatch, *argv: str) -> int:
    monkeypatch.setattr(sys, "argv", ["shepherd", *argv])
    args = cli._parse_args()
    rc = cli._handle_subcommand(args)
    assert rc is not None, f"子命令没接上 dispatch：{argv!r}"
    return rc


def _make_project(name: str, key: str, owner: str = H_ADMIN):
    project = P.create_project(name, project_key=key, workspace_mode="none")
    authz.bootstrap_members(project.id, [(owner, "owner")], granted_by="human-admin")
    return project


def test_cli_member_add_prints_missing_scopes_and_next_step(cli_env, monkeypatch, capsys):
    project = _make_project("提示项目", "HINT")
    before = _grant_scopes(A_MAINT)

    rc = _run_cli(
        monkeypatch,
        "project",
        "member",
        "add",
        "提示项目",
        "--uid",
        A_MAINT,
        "--role",
        "maintainer",
        "--by",
        H_ADMIN,
    )
    captured = capsys.readouterr()
    out = captured.out
    assert rc == 0, (out, captured.err)
    assert f"ok {A_MAINT} role=maintainer project={project.id}" in out
    assert "required_scopes" in out
    assert "missing_scopes" in out
    for scope in OPT_IN_5:
        assert scope in out
    assert f"shepherd ownership grants set --agent {A_MAINT} --actor {H_OTHER}" in out
    assert "--grant task:manage" in out
    assert "全局" in out
    assert _grant_scopes(A_MAINT) == before
    assert authz.role_of(A_MAINT, project.id) == "maintainer"


def test_cli_member_add_reports_all_held(cli_env, monkeypatch, capsys):
    _make_project("全有项目", "ALLH")
    rc = _run_cli(
        monkeypatch,
        "project",
        "member",
        "add",
        "全有项目",
        "--uid",
        A_ALL,
        "--role",
        "maintainer",
        "--by",
        H_ADMIN,
    )
    captured = capsys.readouterr()
    out = captured.out
    assert rc == 0, (out, captured.err)
    assert "all held" in out
    assert "next_step" not in out


def test_cli_member_add_human_target_has_no_scope_hint(cli_env, monkeypatch, capsys):
    _make_project("人类项目", "HUMS")
    rc = _run_cli(
        monkeypatch,
        "project",
        "member",
        "add",
        "人类项目",
        "--uid",
        H_NEW,
        "--role",
        "maintainer",
        "--by",
        H_ADMIN,
    )
    out = capsys.readouterr().out
    assert rc == 0, out
    assert "required_scopes" not in out
    assert "missing_scopes" not in out
    assert "next_step" not in out
