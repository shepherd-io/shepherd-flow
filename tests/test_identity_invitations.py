"""邮箱预置与首次登录认领 · 邀请表 / CLI 单测（#18 MVP）。

真源：``docs/design/email-invitations.md``（D1–D8）+ 设计文档 §九 验收 1–10。

分两组：
  ① 数据与规则 —— 导入铸号、租户级绑定、幂等、过期/撤销、角色天花板、跨库 saga
  ② CLI —— ``project invite import / list / revoke / reconcile`` 的报告与退出码

纪律：所有库都在 ``tmp_path``（身份库自建、flow.db 走 conftest 的临时路径），
绝不碰 ``$SHEPHERD_HOME`` 里的生产库。
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import threading
from datetime import datetime

import _flow_foundation_db as fx
import pytest

from shepherd import identity_invitations as inv
from shepherd.identity_store import IdentityStore

TENANT = "acme"
OTHER_TENANT = "globex"
INVITER = "MAINTAINER000001"
OWNER = "OWNER00000000001"
PROJECT = "prj-1"
PROJECT2 = "prj-2"
EMAIL = "New.Person@example.com"
EMAIL_NORM = "new.person@example.com"


# ── 夹具 ────────────────────────────────────────────────────────────


@pytest.fixture()
def flow():
    """临时 flow.db：两个项目 + 一个 maintainer 邀请人 + 一个 owner。"""
    conn = fx.make_db(os.environ["SHEPHERD_FLOW_DB_PATH"])
    fx.add_project(conn, PROJECT)
    fx.add_project(conn, PROJECT2)
    fx.add_member(conn, INVITER, "maintainer", project_id=PROJECT)
    fx.add_member(conn, INVITER, "maintainer", project_id=PROJECT2)
    fx.add_member(conn, OWNER, "owner", project_id=PROJECT)
    fx.add_member(conn, OWNER, "owner", project_id=PROJECT2)
    yield conn
    conn.close()


@pytest.fixture()
def store(tmp_path, monkeypatch):
    path = str(tmp_path / "identity.db")
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", path)
    handle = IdentityStore(path)
    yield handle
    handle.close()


def _import(handle: IdentityStore, rows=None, **over):
    kwargs = {
        "tenant": TENANT,
        "invited_by": INVITER,
        "project_id": PROJECT,
        "role": "developer",
        "rows": rows if rows is not None else [{"email": EMAIL}],
    }
    kwargs.update(over)
    return inv.import_invitations(handle, **kwargs)


def _claim(handle: IdentityStore, **over):
    kwargs = {
        "tenant": TENANT,
        "sub": "u_1001",
        "email": EMAIL_NORM,
        "email_verified": True,
        "claim_issuer": "embed:acme",
    }
    kwargs.update(over)
    return inv.claim_invitations(handle, **kwargs)


def _members(conn: sqlite3.Connection) -> list[tuple[str, str]]:
    return [
        (str(row[0]), str(row[1]))
        for row in conn.execute(
            "SELECT uid, role FROM project_members WHERE revoked_at_ms IS NULL"
            " ORDER BY uid"
        )
    ]


def _revoke_member(conn: sqlite3.Connection, uid: str) -> None:
    conn.execute(
        "UPDATE project_members SET revoked_at_ms = 1, revoked_by = 'tester'"
        " WHERE uid = ? AND revoked_at_ms IS NULL",
        (uid,),
    )
    conn.commit()


def _restore_member(conn: sqlite3.Connection, uid: str) -> None:
    conn.execute(
        "UPDATE project_members SET revoked_at_ms = NULL, revoked_by = ''"
        " WHERE uid = ? AND revoked_at_ms IS NOT NULL",
        (uid,),
    )
    conn.commit()


# ── ① 数据与规则 ────────────────────────────────────────────────────


def test_import_mints_uid_and_binds_email_tenant_scoped(flow, store):
    """D1/D2：导入即铸号；邮箱是 claim（租户级绑定），不是 ``identities`` 的列。"""
    report = _import(store)
    assert report["rows"] == 1 and len(report["created"]) == 1
    assert report["created"][0]["email"] == "n***@example.com"

    [invitation] = inv.list_invitations(store, tenant=TENANT)
    assert invitation.state == "pending"
    assert invitation.membership_state == "pending"
    assert invitation.role == "developer"
    assert invitation.project_id == PROJECT
    assert invitation.email_norm == EMAIL_NORM
    assert invitation.email_raw == EMAIL  # 原文保留（展示 / 审计），但不参与匹配

    identity = store.get_identity(invitation.uid)
    assert identity is not None and identity.kind == "human"

    binding = store.lookup_binding("workbench:acme", "email", EMAIL_NORM)
    assert binding is not None
    assert binding.uid == invitation.uid
    assert binding.scope == "tenant"  # 绝不能是 global（跨租户会串人）

    # 未登录的人**没有**成员行 —— 预置不等于授予
    assert [row for row in _members(flow) if row[0] == invitation.uid] == []
    # 邮箱没有、也不该出现在 identities 表里
    columns = {row[1] for row in store.connection.execute("PRAGMA table_info(identities)")}
    assert "email" not in columns


def test_claim_first_login_activates_membership_once(flow, store):
    """验收 1：新邮箱 → 导入 → 首次可信登录 ⇒ 恰好一个人、一条成员、角色正确。"""
    _import(store)
    [invitation] = inv.list_invitations(store, tenant=TENANT)

    result = _claim(store)
    assert result is not None
    assert result.uid == invitation.uid  # 认领的是导入时铸的那个号
    assert result.applied == (PROJECT,)
    assert result.needs_approval == () and result.failed == ()

    identity_uids = [item.uid for item in store.list_identities(kind="human")]
    assert identity_uids == [invitation.uid]
    [member] = [row for row in _members(flow) if row[0] == invitation.uid]
    assert member == (invitation.uid, "developer")

    refreshed = inv.list_invitations(store, tenant=TENANT)[0]
    assert refreshed.state == "claimed"
    assert refreshed.membership_state == "applied"
    assert refreshed.claimed_sub == "u_1001"
    assert refreshed.claimed_at

    events = [row["event"] for row in inv.events_for(store, invitation.id)]
    assert events == ["imported", "claimed", "grant_applied"]


def test_repeated_import_updates_instead_of_new_row(flow, store):
    """D6：重复导入是更新角色/有效期，不长新行；完全同参 ⇒ skipped_duplicate。"""
    # 相对未来有效期 + 注入时钟：两次解析出同一个 expires_at，
    # 既不依赖墙钟（跨秒），也不写死绝对日期（过期后变成时间炸弹）。
    now = datetime(2026, 12, 25, 12, 0, 0)
    _import(store, expires_at="7d", now=now)
    first = inv.list_invitations(store, tenant=TENANT)[0]
    assert first.expires_at == "2027-01-01 12:00:00"

    again = _import(store, expires_at="7d", now=now)
    assert len(again["skipped_duplicate"]) == 1
    assert again["created"] == []
    assert len(inv.list_invitations(store, tenant=TENANT)) == 1

    changed = _import(store, expires_at="7d", role="maintainer", now=now)
    assert len(changed["updated"]) == 1
    rows = inv.list_invitations(store, tenant=TENANT)
    assert len(rows) == 1
    assert rows[0].id == first.id
    assert rows[0].role == "maintainer"
    assert rows[0].uid == first.uid  # uid 稳定（D2）


def test_reimport_after_expiry_creates_new_pending_and_keeps_expired_history(flow, store):
    """过期后重新导入：旧 pending 先惰性置 expired（终态不复活），新邀请不撞唯一索引。"""
    now = datetime(2026, 12, 25, 12, 0, 0)
    # 一条已过期、但尚未被惰性判定的 pending（state 仍是 pending，仍占着部分唯一索引）
    _import(store, expires_at="2000-01-01")
    [stale] = inv.list_invitations(store, tenant=TENANT)
    assert stale.state == "pending"

    report = _import(store, expires_at="7d", now=now)
    assert len(report["created"]) == 1
    assert report["created"][0]["invitation_id"] != stale.id

    rows = inv.list_invitations(store, tenant=TENANT)
    assert sorted(item.state for item in rows) == ["expired", "pending"]
    old = next(item for item in rows if item.id == stale.id)
    new = next(item for item in rows if item.id != stale.id)
    assert old.state == "expired"
    assert old.expires_at == "2000-01-01 23:59:59"
    assert new.state == "pending"
    assert new.expires_at == "2027-01-01 12:00:00"
    assert new.uid == stale.uid  # 同一邮箱同一个 uid（D2）
    assert [row["event"] for row in inv.events_for(store, stale.id)] == ["imported", "expired"]

    # 同参再导一次：命中新的 pending ⇒ skipped_duplicate，不再长行
    again = _import(store, expires_at="7d", now=now)
    assert len(again["skipped_duplicate"]) == 1
    assert len(inv.list_invitations(store, tenant=TENANT)) == 2


def test_dry_run_reimport_of_expired_invitation_writes_nothing(flow, store):
    """dry-run 下的惰性过期走 SAVEPOINT 回滚：旧行状态与事件都不动。"""
    now = datetime(2026, 12, 25, 12, 0, 0)
    _import(store, expires_at="2000-01-01")
    [stale] = inv.list_invitations(store, tenant=TENANT)

    report = _import(store, expires_at="7d", now=now, dry_run=True)
    assert report["dry_run"] is True and len(report["created"]) == 1

    [after] = inv.list_invitations(store, tenant=TENANT)
    assert after.id == stale.id and after.state == "pending"
    assert [row["event"] for row in inv.events_for(store, stale.id)] == ["imported"]


def test_repeated_claim_is_idempotent(flow, store):
    """验收 2：重复回调 ⇒ 同一个 uid、一条成员行、一条绑定。"""
    _import(store)
    first = _claim(store)
    second = _claim(store)
    assert first is not None and second is not None
    assert first.uid == second.uid
    assert len([row for row in _members(flow) if row[0] == first.uid]) == 1
    sub_bindings = [
        item
        for item in store.list_bindings(first.uid)
        if item.claim == "user_id"
    ]
    assert len(sub_bindings) == 1


def test_concurrent_first_callbacks_do_not_duplicate(flow, store):
    """验收 2：两个**并发**首次回调 ⇒ 一个身份、一条绑定、一条成员。"""
    _import(store)
    [invitation] = inv.list_invitations(store, tenant=TENANT)

    barrier = threading.Barrier(2)
    results: list[inv.ClaimResult | None] = []
    errors: list[BaseException] = []

    def _worker() -> None:
        handle = IdentityStore(store.path)
        try:
            barrier.wait(timeout=5)
            results.append(_claim(handle, sub="u_race"))
        except BaseException as exc:  # noqa: BLE001 - 线程里的异常要带回主线程
            errors.append(exc)
        finally:
            handle.close()

    threads = [threading.Thread(target=_worker) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    assert not errors
    assert len(results) == 2
    assert {item.uid for item in results if item is not None} == {invitation.uid}
    assert [item.uid for item in store.list_identities(kind="human")] == [invitation.uid]
    assert len([item for item in store.list_bindings(invitation.uid) if item.claim == "user_id"]) == 1
    assert len([row for row in _members(flow) if row[0] == invitation.uid]) == 1
    assert inv.list_invitations(store, tenant=TENANT)[0].membership_state == "applied"


def test_unverified_email_is_rejected_without_side_effects(flow, store):
    """D4 / 验收 3：未验证邮箱 ⇒ ``email_verification_required``，**不铸号不绑不激活**。"""
    _import(store)
    [invitation] = inv.list_invitations(store, tenant=TENANT)

    with pytest.raises(inv.EmailVerificationRequired) as excinfo:
        _claim(store, email_verified=False)
    assert excinfo.value.code == "email_verification_required"
    assert excinfo.value.invitations == (invitation.id,)

    assert store.lookup_binding("workbench:acme", "user_id", "u_1001") is None
    assert [item.uid for item in store.list_identities(kind="human")] == [invitation.uid]
    assert inv.list_invitations(store, tenant=TENANT)[0].state == "pending"
    assert [row for row in _members(flow) if row[0] == invitation.uid] == []
    assert "claim_rejected" in [row["event"] for row in inv.events_for(store, invitation.id)]


def test_wrong_tenant_does_not_activate(flow, store):
    """验收 3：错误租户 ⇒ 看不到邀请，只能按老流程铸新号，邀请保持 pending。"""
    _import(store)
    [invitation] = inv.list_invitations(store, tenant=TENANT)

    assert _claim(store, tenant=OTHER_TENANT) is None

    assert inv.list_invitations(store, tenant=TENANT)[0].state == "pending"
    assert [row for row in _members(flow) if row[0] == invitation.uid] == []
    assert store.lookup_binding("workbench:globex", "user_id", "u_1001") is None


def test_conflicting_sub_is_not_rebound(flow, store):
    """D6 / 验收 3：同一邮箱已被一个 sub 认领，换一个 sub 来 ⇒ 冲突，不改绑。"""
    _import(store)
    first = _claim(store, sub="u_1001")
    assert first is not None

    # 同一邮箱再邀请第二个项目（新的 pending），随后换个 sub 来登录
    _import(store, project_id=PROJECT2)
    with pytest.raises(inv.IdentityClaimConflict):
        _claim(store, sub="u_9999")

    assert store.lookup_binding("workbench:acme", "user_id", "u_9999") is None
    assert store.lookup_binding("workbench:acme", "user_id", "u_1001").uid == first.uid
    # 第二条邀请仍是 pending（冲突不消耗邀请）
    states = sorted(item.state for item in inv.list_invitations(store, tenant=TENANT))
    assert states == ["claimed", "pending"]


def test_expired_invitation_does_not_activate(flow, store):
    """D8 / 验收 3：过期邀请惰性判过期，不激活成员。"""
    _import(store, expires_at="2000-01-01")
    [invitation] = inv.list_invitations(store, tenant=TENANT)
    assert invitation.expired() is True

    assert _claim(store) is None
    refreshed = inv.list_invitations(store, tenant=TENANT)[0]
    assert refreshed.state == "expired"
    assert [row for row in _members(flow) if row[0] == invitation.uid] == []
    assert "expired" in [row["event"] for row in inv.events_for(store, invitation.id)]


def test_revoked_invitation_does_not_activate(flow, store):
    """验收 3 / 设计 §九.8：撤销后不激活；旧邀请不复活。"""
    _import(store)
    [invitation] = inv.list_invitations(store, tenant=TENANT)

    revoked = inv.revoke(store, invitation.id, by=OWNER, reason="离职")
    assert revoked.state == "revoked"
    assert revoked.revoked_by == OWNER and revoked.revoke_reason == "离职"

    assert _claim(store) is None
    assert [row for row in _members(flow) if row[0] == invitation.uid] == []

    # 地址被回收给新人：重新导入必须长出**新的** pending 行（旧行不复活）
    report = _import(store)
    assert len(report["created"]) == 1
    states = sorted(item.state for item in inv.list_invitations(store, tenant=TENANT))
    assert states == ["pending", "revoked"]


def test_owner_invitation_is_rejected(flow, store):
    """D5：owner 邀请一律拒绝，提示走 propose_grant + 人类批准。"""
    report = _import(store, role="owner")
    assert report["created"] == []
    [conflict] = report["conflict"]
    assert "pending_human_approval" in conflict["reason"]
    assert "propose_grant" in conflict["reason"]
    assert inv.list_invitations(store, tenant=TENANT) == []


def test_low_privilege_cannot_invite_higher_role(flow, store):
    """D5 / 验收 4：低权限管理员不能导入高于自己角色的邀请。"""
    report = _import(store, invited_by=INVITER, role="maintainer")
    assert len(report["created"]) == 1  # maintainer 邀请 maintainer 合法

    # 邀请人降为 developer 后，再邀请 maintainer ⇒ forbidden_role
    _revoke_member(flow, INVITER)
    fx.add_member(flow, INVITER, "developer", project_id=PROJECT)
    lower = _import(store, rows=[{"email": "second@example.com"}], role="maintainer")
    assert lower["created"] == []
    assert "forbidden_role" in lower["conflict"][0]["reason"]


def test_non_member_cannot_invite(flow, store):
    """D5：邀请人必须是项目有效成员（撤权即失效）。"""
    report = _import(store, invited_by="NOTAMEMBER000001")
    assert report["created"] == []
    assert "forbidden_project" in report["conflict"][0]["reason"]
    assert inv.list_invitations(store, tenant=TENANT) == []


def test_grant_failure_needs_approval_then_reconcile_retries(flow, store):
    """验收 8：认领后 grant 失败（邀请人失权）⇒ 成员不出现、needs_approval、reconcile 可补。"""
    _import(store, role="maintainer")
    [invitation] = inv.list_invitations(store, tenant=TENANT)

    _revoke_member(flow, INVITER)  # 邀请人在认领前失权

    result = _claim(store)
    assert result is not None
    assert result.uid == invitation.uid
    assert result.applied == ()
    assert result.needs_approval == (PROJECT,)

    refreshed = inv.list_invitations(store, tenant=TENANT)[0]
    assert refreshed.state == "claimed"          # 身份已认领
    assert refreshed.membership_state == "needs_approval"  # 成员待人工
    assert [row for row in _members(flow) if row[0] == invitation.uid] == []

    # 邀请人恢复权限 ⇒ reconcile 补齐（授予是幂等 upsert）
    fx.add_member(flow, INVITER, "maintainer", project_id=PROJECT)
    report = inv.reconcile(store)
    assert report["retried"] == 1 and report["applied"] == 1
    assert (invitation.uid, "maintainer") in _members(flow)
    assert inv.list_invitations(store, tenant=TENANT)[0].membership_state == "applied"


def test_same_email_two_projects_one_uid_two_members(flow, store):
    """验收 6：同一邮箱邀请两个项目 ⇒ 一个 uid、两条成员。"""
    _import(store)
    _import(store, project_id=PROJECT2)
    invitations = inv.list_invitations(store, tenant=TENANT)
    assert len({item.uid for item in invitations}) == 1

    result = _claim(store)
    assert result is not None
    assert sorted(result.applied) == sorted([PROJECT, PROJECT2])
    uid = result.uid
    roles = [row for row in _members(flow) if row[0] == uid]
    assert len(roles) == 2
    assert len([item.uid for item in store.list_identities(kind="human")]) == 1


def test_same_email_two_tenants_two_uids(flow, store):
    """验收 7：同一邮箱在两个租户 ⇒ 两个 uid，互不可见。"""
    _import(store)
    _import(store, tenant=OTHER_TENANT)
    acme, globex = (
        inv.list_invitations(store, tenant=TENANT)[0],
        inv.list_invitations(store, tenant=OTHER_TENANT)[0],
    )
    assert acme.uid != globex.uid

    assert _claim(store, tenant=OTHER_TENANT) is not None
    assert inv.list_invitations(store, tenant=TENANT)[0].state == "pending"
    assert inv.list_invitations(store, tenant=OTHER_TENANT)[0].state == "claimed"
    # 两个租户各自一套绑定，绝不互相命中
    assert store.lookup_binding("workbench:acme", "email", EMAIL_NORM).uid == acme.uid
    assert store.lookup_binding("workbench:globex", "email", EMAIL_NORM).uid == globex.uid


def test_dry_run_writes_nothing(flow, store):
    """CLI ``--dry-run``：校验照做、一行不写（连号都不铸）。"""
    report = _import(store, dry_run=True)
    assert len(report["created"]) == 1 and report["dry_run"] is True
    assert inv.list_invitations(store, tenant=TENANT) == []
    assert store.list_identities() == []
    assert store.lookup_binding("workbench:acme", "email", EMAIL_NORM) is None

    # 回滚之后同一个库还能正常写（savepoint 已释放、没有残留写锁）
    real = _import(store)
    assert len(real["created"]) == 1
    assert len(inv.list_invitations(store, tenant=TENANT)) == 1


def test_bulk_import_does_not_leak_ceiling_verdict(flow, store):
    """批量导入：同 (项目, 角色) 复用天花板结论，但换个角色/项目必须重新判定。"""
    rows = [{"email": f"person{i:03d}@example.com"} for i in range(30)]
    rows += [{"email": "boss@example.com", "role": "maintainer"}]
    rows += [{"email": "owner@example.com", "role": "owner"}]
    report = _import(store, rows=rows)

    assert report["rows"] == 32
    assert len(report["created"]) == 31          # 30 个 developer + 1 个 maintainer
    [conflict] = report["conflict"]              # owner 仍被拒（没被缓存吞掉）
    assert "pending_human_approval" in conflict["reason"]
    assert len({item["invitation_id"] for item in report["created"]}) == 31


def test_csv_row_overrides_and_unknown_columns(flow, store, tmp_path):
    """CSV：``role`` / ``project`` / ``expires_at`` 按行覆盖；未知列只报告不报错。"""
    path = tmp_path / "people.csv"
    path.write_text(
        "email,role,project,expires_at,note\n"
        f"{EMAIL},maintainer,prj-2,2030-01-01,朋友介绍\n"
        "broken-address,developer,,,无 @\n",
        encoding="utf-8",
    )
    rows, unknown = inv.read_people_csv(str(path))
    assert unknown == ["note"]
    assert len(rows) == 2

    report = _import(
        store,
        rows=rows,
        unknown_columns=unknown,
        resolve_project=lambda ref: ref if ref in (PROJECT, PROJECT2) else None,
    )
    assert report["unknown_columns"] == ["note"]
    assert len(report["created"]) == 1
    [created] = inv.list_invitations(store, tenant=TENANT)
    assert (created.role, created.project_id) == ("maintainer", PROJECT2)
    assert created.expires_at == "2030-01-01 23:59:59"

    assert len(report["invalid"]) == 1
    assert "n***" not in report["invalid"][0]["email"]        # 无 @ ⇒ 无法掩码，只留 ***
    assert report["invalid"][0]["email"] == "***"
    assert "broken-address" not in json.dumps(report, ensure_ascii=False)


def test_report_and_logs_never_expose_full_email(flow, store, caplog):
    """验收 10：日志与报告里不出现完整邮箱。"""
    caplog.set_level(logging.DEBUG)
    report = _import(store)
    _claim(store)
    inv.reconcile(store)
    for invitation in inv.list_invitations(store, tenant=TENANT):
        assert invitation.email_masked == "n***@example.com"

    blob = json.dumps(report, ensure_ascii=False)
    assert EMAIL_NORM not in blob
    assert EMAIL not in blob
    assert EMAIL_NORM not in caplog.text
    assert EMAIL not in caplog.text


def test_list_filters_by_project_and_state(flow, store):
    _import(store)
    _import(store, project_id=PROJECT2)
    _claim(store)

    assert len(inv.list_invitations(store, tenant=TENANT)) == 2
    assert len(inv.list_invitations(store, tenant=TENANT, state="claimed")) == 2
    assert len(inv.list_invitations(store, tenant=TENANT, state="pending")) == 0
    assert len(inv.list_invitations(store, tenant=TENANT, project_id=PROJECT)) == 1
    assert inv.list_invitations(store, tenant=TENANT, state="bogus") == []


# ── ② CLI ───────────────────────────────────────────────────────────


def _cli(**kwargs):
    import argparse

    from shepherd import cli

    base = {
        "command": "project",
        "project_action": "invite",
        "invite_action": "import",
        "tenant": TENANT,
        "project": PROJECT,
        "role": "developer",
        "by": INVITER,
        "expires": "",
        "file": "",
        "dry_run": False,
        "json": False,
        "invitation_id": "",
        "reason": "",
        "limit": 100,
        "state": "",
    }
    base.update(kwargs)
    return cli._handle_project(argparse.Namespace(**base))


def test_cli_import_list_revoke_roundtrip(flow, store, tmp_path, capsys):
    csv_path = tmp_path / "people.csv"
    csv_path.write_text(f"email,role\n{EMAIL},developer\n", encoding="utf-8")

    assert _cli(file=str(csv_path)) == 0
    out = capsys.readouterr().out
    assert "invite import" in out and "n***@example.com" in out
    assert EMAIL_NORM not in out

    assert _cli(invite_action="list") == 0
    listed = capsys.readouterr().out
    assert "n***@example.com" in listed and "pending" in listed

    [invitation] = inv.list_invitations(store, tenant=TENANT)
    assert _cli(invite_action="revoke", invitation_id=invitation.id, reason="换人") == 0
    assert "revoked" in capsys.readouterr().out
    assert inv.list_invitations(store, tenant=TENANT)[0].state == "revoked"

    assert _cli(invite_action="reconcile") == 0
    assert "reconcile" in capsys.readouterr().out


def test_cli_import_exit_code_nonzero_on_invalid_row(flow, store, tmp_path, capsys):
    csv_path = tmp_path / "bad.csv"
    csv_path.write_text("email\nnot-an-email\n", encoding="utf-8")
    assert _cli(file=str(csv_path)) == 1
    assert "Error" in capsys.readouterr().err


def test_cli_import_json_report(flow, store, tmp_path, capsys):
    csv_path = tmp_path / "people.csv"
    csv_path.write_text(f"email\n{EMAIL}\n", encoding="utf-8")
    assert _cli(file=str(csv_path), json=True) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["rows"] == 1
    assert payload["created"][0]["email"] == "n***@example.com"


def test_cli_import_requires_inviter(flow, store, tmp_path, capsys):
    csv_path = tmp_path / "people.csv"
    csv_path.write_text(f"email\n{EMAIL}\n", encoding="utf-8")
    assert _cli(file=str(csv_path), by="", project="") == 2
    assert "--by" in capsys.readouterr().err
    assert inv.list_invitations(store, tenant=TENANT) == []
