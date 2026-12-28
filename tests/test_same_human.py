"""同人比较（#405 · M2）：``flow.subjects.same_human`` 与三处自批判定接线.

被测的四层 · What is under test
-------------------------------
1. **同人比较**（``flow.subjects.same_human``）：两边经 ``canonical_human_uid``
   归一后比较（跟随 active 链接）；字面相同即真；无链接不变；**账本读不动按原字面
   比较（不放宽）**；链接断 / 成链 ⇒ 按字面（不放宽）。
2. **自批判定跟随链接**（防「聊天侧 A 提议、portal 侧 B 批准」绕过）：
   - ``flow.authz.approve_grant``（提议者 vs 批准者）；
   - ``approval.project_actions.decider_check``（HTTP 项目动作审批）；
   - ``api/app.py::_decide_project_action_approval``（同上，API 端到端）；
   无链接 ⇒ 行为与今天逐字一致；账本不可读 ⇒ 按字面（不放宽也不误判）。
3. **HTTP 决策写 ``decided_by_uid``**（同事务）：已认证 actor 经 ``canonical_human_uid``
   归一后落快照 + ``context.decided_identity``；``decided_by`` 仍是 actor 原值。
4. **链接不是授权**：``acting_as=owner`` 仍取归属绑定的 ``owner_uid`` 字面值，
   不跟随链接（链接不得扩大智能体的授权面）；``authz.role_of`` / ``authz.may``
   也按 uid 字面。

真源：``docs/design/approval-identity.md`` §6.4 / §6.2。

隔离 · Isolation
    身份账本用 ``tmp_path``；``SHEPHERD_IDENTITY_DB`` 显式指向 tmp。
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any

import _flow_foundation_db as fx
import pytest
from _api_world import World

from shepherd import identity_store
from shepherd.approval import project_actions
from shepherd.flow import authz, subjects

#: 主体用真的 16 位 Crockford Base32（排除 I / L / O / U）。
CANON = "2000000000000001"
ALIAS = "1000000000000001"
OTHER = "3000000000000001"
NEW_OWNER = "5000000000000001"
AGENT = "AGENTA0000000001"

OPEN_ID_ALIAS = "ou_TEST_SAME_HUMAN_ALIAS_0000"
OPEN_ID_CANON = "ou_TEST_SAME_HUMAN_CANON_0000"

PRJ = "prj-1"
HEADER = "X-Shepherd-Acting-As"


# ══════════════════════════════════════════════════════════════════
#  夹具：一个临时身份账本（canonical + alias + active 链接）
# ══════════════════════════════════════════════════════════════════


def _add_link(
    path: str, link_id: str, alias_uid: str, canonical_uid: str, *, status: str = "active"
) -> None:
    conn = sqlite3.connect(path)
    try:
        conn.execute(
            "INSERT INTO identity_links (link_id, alias_uid, canonical_uid, status,"
            " created_by, operator_profile, reason, created_at, updated_at)"
            " VALUES (?, ?, ?, ?, 'u-admin', 'p-admin', 'test', '2026-12-01', '2026-12-01')",
            (link_id, alias_uid, canonical_uid, status),
        )
        conn.commit()
    finally:
        conn.close()


def _make_ledger(path: str, *, link: bool = True, link_status: str = "active") -> None:
    """造账本：canonical（IdP 人类，有名字）+ alias（聊天侧，无名字）+ 链接."""
    store = identity_store.IdentityStore(path)
    try:
        store.create_identity(
            "human", uid=CANON, handle="canon-person", display_name="规范姓名"
        )
        store.create_identity("human", uid=ALIAS, handle="chat-person", display_name="")
        store.create_identity("human", uid=OTHER, handle="other-person", display_name="另一人")
        store.bind("feishu", "open_id", OPEN_ID_ALIAS, ALIAS)
        store.bind("feishu", "open_id", OPEN_ID_CANON, CANON)
    finally:
        store.close()
    if link:
        _add_link(path, "lnk-0001", ALIAS, CANON, status=link_status)


@pytest.fixture()
def ledger(tmp_path, monkeypatch):
    path = str(tmp_path / "identity.db")
    _make_ledger(path)
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", path)
    return path


# ══════════════════════════════════════════════════════════════════
#  1 · 同人比较本身
# ══════════════════════════════════════════════════════════════════


def test_same_human_follows_active_link_both_directions(ledger):
    assert subjects.same_human(ALIAS, CANON) is True
    assert subjects.same_human(CANON, ALIAS) is True
    # 自己是自己
    assert subjects.same_human(ALIAS, ALIAS) is True
    assert subjects.same_human(CANON, CANON) is True


def test_same_human_without_link_is_literal(ledger):
    assert subjects.same_human(CANON, OTHER) is False
    assert subjects.same_human(OTHER, CANON) is False
    assert subjects.same_human(OTHER, OTHER) is True


def test_same_human_empty_and_non_uid_arguments_compare_literally(tmp_path, monkeypatch):
    # 无账本也必须可用（字面比较）
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(tmp_path / "missing.db"))
    assert subjects.same_human("", "") is True
    assert subjects.same_human("x", "") is False
    assert subjects.same_human("", "x") is False
    # 非 uid 形态（open_id / 可读短名）只按字面
    assert subjects.same_human(OPEN_ID_ALIAS, OPEN_ID_CANON) is False
    assert subjects.same_human(OPEN_ID_ALIAS, OPEN_ID_ALIAS) is True
    assert subjects.same_human("uid-a", "uid-a") is True
    assert subjects.same_human("uid-a", "uid-b") is False


def test_same_human_revoked_link_is_not_followed(tmp_path, monkeypatch):
    path = str(tmp_path / "revoked.db")
    _make_ledger(path, link=True, link_status="revoked")
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", path)
    # 撤销后的链接不再归一 ⇒ 按字面（alias 仍是自己）
    assert subjects.same_human(ALIAS, CANON) is False


def test_same_human_invalid_link_target_is_not_followed(tmp_path, monkeypatch):
    """链接目标停用 ⇒ ``canonical_human_uid`` outcome=invalid ⇒ 按字面（不回退 alias 也不放宽）."""
    path = str(tmp_path / "invalid.db")
    _make_ledger(path)
    conn = sqlite3.connect(path)
    try:
        conn.execute("UPDATE identities SET status = 'disabled' WHERE uid = ?", (CANON,))
        conn.commit()
    finally:
        conn.close()
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", path)
    assert identity_store.canonical_human_uid(ALIAS).outcome == "invalid"
    assert subjects.same_human(ALIAS, CANON) is False


def test_same_human_ledger_unavailable_falls_back_to_literal_without_relaxing(
    tmp_path, monkeypatch
):
    """账本读不动 ⇒ 按原字面比较（不放宽）。"""
    missing = str(tmp_path / "nope.db")
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", missing)
    assert subjects.same_human(ALIAS, CANON) is False  # 不放宽成 True
    assert subjects.same_human(ALIAS, ALIAS) is True   # 字面相同照旧
    # 也没把账本建出来（只读）
    import os

    assert not os.path.exists(missing)


# ══════════════════════════════════════════════════════════════════
#  2a · flow.authz.approve_grant：提议者 ≠ 批准者
# ══════════════════════════════════════════════════════════════════


def _grant_db(tmp_path, members: dict[str, str]) -> sqlite3.Connection:
    conn = fx.make_db(tmp_path / "flow-authz.db")
    fx.add_project(conn)
    for uid, role in members.items():
        fx.add_member(conn, uid, role)
        fx.add_account(conn, uid, kind="human")
    fx.add_account(conn, CANON, kind="human")
    fx.add_account(conn, ALIAS, kind="human")
    fx.add_account(conn, NEW_OWNER, kind="human", owner_uid="")
    return conn


def test_approve_grant_alias_proposer_canonical_approver_is_self_approval(tmp_path, ledger):
    """聊天侧 A 提议、portal 侧 B 批准 ⇒ 同一人 ⇒ 自批（跟随 active 链接）."""
    conn = _grant_db(tmp_path, {ALIAS: "owner"})
    try:
        grant_id = authz.propose_grant(
            PRJ, NEW_OWNER, "owner", proposed_by=ALIAS, reason="接手项目", conn=conn
        )
        with pytest.raises(authz.AuthzError) as exc:
            authz.approve_grant(grant_id, approved_by=CANON, conn=conn)
        assert exc.value.code == authz.CODE_SELF_APPROVAL
        # 没生效
        assert authz.role_of(NEW_OWNER, PRJ, conn=conn) is None
    finally:
        conn.close()


def test_approve_grant_alias_approver_canonical_proposer_is_self_approval(tmp_path, ledger):
    conn = _grant_db(tmp_path, {CANON: "owner"})
    try:
        grant_id = authz.propose_grant(
            PRJ, NEW_OWNER, "owner", proposed_by=CANON, reason="接手项目", conn=conn
        )
        with pytest.raises(authz.AuthzError) as exc:
            authz.approve_grant(grant_id, approved_by=ALIAS, conn=conn)
        assert exc.value.code == authz.CODE_SELF_APPROVAL
        assert authz.role_of(NEW_OWNER, PRJ, conn=conn) is None
    finally:
        conn.close()


def test_approve_grant_without_link_still_allows_distinct_humans(tmp_path, monkeypatch):
    """无链接 ⇒ 与今天逐字一致：不同 uid 正常批准."""
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(tmp_path / "no-ledger.db"))
    conn = _grant_db(tmp_path, {ALIAS: "owner"})
    try:
        grant_id = authz.propose_grant(
            PRJ, NEW_OWNER, "owner", proposed_by=ALIAS, reason="接手项目", conn=conn
        )
        authz.approve_grant(grant_id, approved_by=CANON, conn=conn)
        assert authz.role_of(NEW_OWNER, PRJ, conn=conn) == "owner"
    finally:
        conn.close()


def test_approve_grant_literal_self_approval_survives_ledger_outage(tmp_path, monkeypatch):
    """账本读不动 ⇒ 按字面（不放宽）：字面同人仍拒、不同 uid 仍可批."""
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(tmp_path / "absent-ledger.db"))
    conn = _grant_db(tmp_path, {ALIAS: "owner"})
    try:
        grant_id = authz.propose_grant(
            PRJ, NEW_OWNER, "owner", proposed_by=ALIAS, reason="接手项目", conn=conn
        )
        with pytest.raises(authz.AuthzError) as exc:
            authz.approve_grant(grant_id, approved_by=ALIAS, conn=conn)
        assert exc.value.code == authz.CODE_SELF_APPROVAL
        authz.approve_grant(grant_id, approved_by=CANON, conn=conn)
        assert authz.role_of(NEW_OWNER, PRJ, conn=conn) == "owner"
    finally:
        conn.close()


# ══════════════════════════════════════════════════════════════════
#  2b · approval.project_actions.decider_check
# ══════════════════════════════════════════════════════════════════


def _owner_db(tmp_path) -> sqlite3.Connection:
    conn = fx.make_db(tmp_path / "flow-actions.db")
    fx.add_project(conn)
    fx.add_member(conn, CANON, "owner")
    fx.add_account(conn, CANON, kind="human")
    fx.add_account(conn, ALIAS, kind="human")
    return conn


def test_decider_check_self_approval_follows_active_link(tmp_path, ledger):
    conn = _owner_db(tmp_path)
    try:
        verdict = project_actions.decider_check(
            conn, project_id=PRJ, actor_uid=CANON, requester_uid=ALIAS
        )
        assert verdict["verdict"] == "self_approval"
    finally:
        conn.close()


def test_decider_check_without_link_keeps_distinct_humans_ok(tmp_path, ledger):
    conn = _owner_db(tmp_path)
    try:
        verdict = project_actions.decider_check(
            conn, project_id=PRJ, actor_uid=CANON, requester_uid=OTHER
        )
        assert verdict["verdict"] == "ok"
    finally:
        conn.close()


def test_decider_check_ledger_outage_falls_back_to_literal(tmp_path, monkeypatch):
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(tmp_path / "absent-ledger.db"))
    conn = _owner_db(tmp_path)
    try:
        # 不同 uid 不因账本故障被误判成自批
        verdict = project_actions.decider_check(
            conn, project_id=PRJ, actor_uid=CANON, requester_uid=ALIAS
        )
        assert verdict["verdict"] == "ok"
        # 字面同人仍拦
        literal = project_actions.decider_check(
            conn, project_id=PRJ, actor_uid=ALIAS, requester_uid=ALIAS
        )
        assert literal["verdict"] == "self_approval"
    finally:
        conn.close()


# ══════════════════════════════════════════════════════════════════
#  2c + 3 · API 端到端：self_approval 接线 + decided_by_uid 写入
# ══════════════════════════════════════════════════════════════════

PRJ_API = "prj-1"


def _api_world(tmp_path, monkeypatch) -> World:
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(tmp_path / "identity.db"))
    w = World(tmp_path)
    w.add_project(PRJ_API, name="same-human-test", project_key="SAMH")
    w.add_story("story-1", PRJ_API, title="one")
    w.add_story("story-2", PRJ_API, title="two")
    return w


def _api_call(
    world: World,
    method: str,
    path: str,
    *,
    token: str,
    body: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
):
    merged = dict(headers or {})
    merged["Authorization"] = f"Bearer {token}"
    payload = b""
    if body is not None:
        merged["Content-Type"] = "application/json"
        payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
    return world.app.handle(method, path, merged, payload)


def _approval_row(world: World, approval_id: str) -> sqlite3.Row:
    conn = sqlite3.connect(world.db_path)
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute(
            "SELECT * FROM approval_requests WHERE id = ?", (approval_id,)
        ).fetchone()
    finally:
        conn.close()


def test_api_project_action_decision_alias_requester_canonical_owner_is_self_approval(
    tmp_path, monkeypatch
):
    """聊天侧 A 发起（maintainer）、portal 侧 B（owner）批准 ⇒ 403 self_approval."""
    world = _api_world(tmp_path, monkeypatch)
    try:
        _make_ledger(str(tmp_path / "identity.db"))
        world.add_account(ALIAS, kind="human", status="active")
        world.add_account(CANON, kind="human", status="active")
        world.add_member(ALIAS, "maintainer", project_id=PRJ_API)
        world.add_member(CANON, "owner", project_id=PRJ_API)
        token_alias = world.mint(ALIAS, kind="human", label="alias")
        token_canon = world.mint(CANON, kind="human", label="canon")

        created = _api_call(
            world, "POST", f"/v1/projects/{PRJ_API}/issues/batch-delete",
            token=token_alias,
            body={"all": True, "expected_count": 2, "reason": "清理项目"},
        )
        assert created.status == 202, created.payload
        approval_id = created.payload["approval_id"]

        denied = _api_call(
            world, "POST",
            f"/v1/projects/{PRJ_API}/approval-requests/{approval_id}/decision",
            token=token_canon, body={"decision": "approve"},
        )
        assert denied.status == 403, denied.payload
        assert denied.payload["code"] == "self_approval"
        # 仍 pending：业务未执行
        row = _approval_row(world, approval_id)
        assert row["status"] == "pending"
    finally:
        world.close()


def test_api_project_action_decision_writes_canonical_decided_by_uid(tmp_path, monkeypatch):
    """已认证 actor 是 alias ⇒ ``decided_by`` 原样、``decided_by_uid`` 写 canonical（同事务）."""
    world = _api_world(tmp_path, monkeypatch)
    try:
        _make_ledger(str(tmp_path / "identity.db"))
        world.add_account(ALIAS, kind="human", status="active")
        world.add_account(CANON, kind="human", status="active")
        world.add_account(OTHER, kind="human", status="active")
        world.add_member(OTHER, "maintainer", project_id=PRJ_API)
        world.add_member(ALIAS, "owner", project_id=PRJ_API)
        token_other = world.mint(OTHER, kind="human", label="requester")
        token_alias = world.mint(ALIAS, kind="human", label="owner-alias")

        created = _api_call(
            world, "POST", f"/v1/projects/{PRJ_API}/issues/batch-delete",
            token=token_other,
            body={"all": True, "expected_count": 2, "reason": "清理项目"},
        )
        assert created.status == 202, created.payload
        approval_id = created.payload["approval_id"]

        decided = _api_call(
            world, "POST",
            f"/v1/projects/{PRJ_API}/approval-requests/{approval_id}/decision",
            token=token_alias, body={"decision": "approve"},
        )
        assert decided.status == 200, decided.payload
        row = _approval_row(world, approval_id)
        assert row["status"] == "approved"
        assert row["decided_by"] == ALIAS              # 原始 actor 原样
        assert row["decided_by_uid"] == CANON          # 规范 uid 快照（跟随链接）
        ctx = json.loads(row["context"] or "{}")
        evidence = ctx.get("decided_identity") or {}
        assert evidence.get("outcome") == "resolved"
        assert evidence.get("canonical_uid") == CANON
    finally:
        world.close()


def test_api_project_action_decision_without_link_keeps_raw_uid_snapshot(tmp_path, monkeypatch):
    """无链接 ⇒ decided_by_uid 写 actor 自己（= 今天的语义）."""
    world = _api_world(tmp_path, monkeypatch)
    try:
        _make_ledger(str(tmp_path / "identity.db"), link=False)
        world.add_account(OTHER, kind="human", status="active")
        world.add_account(CANON, kind="human", status="active")
        world.add_member(OTHER, "maintainer", project_id=PRJ_API)
        world.add_member(CANON, "owner", project_id=PRJ_API)
        token_other = world.mint(OTHER, kind="human", label="requester")
        token_canon = world.mint(CANON, kind="human", label="owner")

        created = _api_call(
            world, "POST", f"/v1/projects/{PRJ_API}/issues/batch-delete",
            token=token_other,
            body={"all": True, "expected_count": 2, "reason": "清理项目"},
        )
        assert created.status == 202, created.payload
        decided = _api_call(
            world, "POST",
            f"/v1/projects/{PRJ_API}/approval-requests/{created.payload['approval_id']}/decision",
            token=token_canon, body={"decision": "approve"},
        )
        assert decided.status == 200, decided.payload
        row = _approval_row(world, created.payload["approval_id"])
        assert row["decided_by"] == CANON
        assert row["decided_by_uid"] == CANON
    finally:
        world.close()


# ══════════════════════════════════════════════════════════════════
#  4 · 链接不是授权：acting_as=owner 与角色判定按 uid 字面
# ══════════════════════════════════════════════════════════════════


def test_acting_as_owner_uses_literal_owner_uid_and_does_not_follow_link(
    tmp_path, ledger
):
    """智能体的归属绑定 owner 是 alias ⇒ ``acting_as=owner`` 仍按 alias 字面判角色.

    链接把 alias 归一到 canonical，但 canonical 的项目 owner 角色**不会**被代理给
    这个智能体（链接不得扩大授权面）。
    """
    conn = fx.make_db(tmp_path / "flow-acting.db")
    try:
        fx.add_project(conn)
        fx.add_account(conn, CANON, kind="human")
        fx.add_member(conn, CANON, "owner")
        fx.add_account(conn, ALIAS, kind="human")
        fx.add_account(conn, AGENT, kind="agent", owner_uid=ALIAS)
        fx.bind_agent(AGENT, ALIAS, grants=("owner:delegate",))

        cred = subjects.Credential(
            AGENT, key_label="k", authz_revision=1, owner_uid=ALIAS, acting_as="owner"
        )
        denied = subjects.verified_subject(
            cred, conn=conn, project_id=PRJ, action="project:update"
        )
        assert denied.acting_as == "owner"
        assert denied.verified is False, denied.checks

        # 对照组：owner 角色直接落在 alias 自己身上 ⇒ 同一请求放行
        fx.add_member(conn, ALIAS, "owner")
        allowed = subjects.verified_subject(
            cred, conn=conn, project_id=PRJ, action="project:update"
        )
        assert allowed.verified is True, allowed.checks
    finally:
        conn.close()


def test_role_and_may_checks_stay_literal_across_an_active_link(tmp_path, ledger):
    """``role_of`` / ``may`` 按 uid 字面：canonical 的 owner 角色不自动给 alias."""
    conn = fx.make_db(tmp_path / "flow-role.db")
    try:
        fx.add_project(conn)
        fx.add_account(conn, CANON, kind="human")
        fx.add_member(conn, CANON, "owner")
        fx.add_account(conn, ALIAS, kind="human")

        assert authz.role_of(CANON, PRJ, conn=conn) == "owner"
        assert authz.role_of(ALIAS, PRJ, conn=conn) is None
        decision = authz.may(ALIAS, PRJ, "project:member_manage", conn=conn)
        assert decision.allowed is False
        # 同人比较确实为真（说明不是「链接没生效」而是「链接不是授权」）
        assert subjects.same_human(ALIAS, CANON) is True
    finally:
        conn.close()
