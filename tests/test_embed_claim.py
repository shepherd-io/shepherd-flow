"""嵌入令牌的邮箱 claim 与首次登录认领 · 单测（#18 MVP）。

覆盖设计 ``docs/design/email-invitations.md`` 的 D4 / §七（登录认领流程）：

1. 老令牌没有 ``email`` / ``email_verified`` ⇒ 行为**逐字不变**（按 ``sub`` 铸号）
2. ``email_verified`` 只接受布尔 ``true``（字符串 ``"true"`` 一律当未验证）
3. 有 pending 邀请 + 可信邮箱 ⇒ 认领导入时铸的 uid 并激活成员（不另铸号）
4. 未验证邮箱 ⇒ ``email_verification_required``，不铸号 / 不绑 / 不激活
5. ``sub`` 冲突 ⇒ ``identity_conflict``，不改绑（账号合并只能人工做）
6. 有邀请但令牌没带邮箱 ⇒ 老流程铸号，邀请保持 pending（可接受的降级）
7. 两种失败在 HTTP 层分别是 403 / 409，并把错误码交回门户
"""

from __future__ import annotations

import json
import os
import time

import _flow_foundation_db as fx
import pytest

from shepherd import identity_invitations as inv
from shepherd.identity_store import IdentityStore
from shepherd.plugins.platforms.web import embed

TENANT = "acme"
SECRET = "test-secret-acme"
AGENT_HANDLE = "agent-a"
ORIGIN = "https://workbench.acme.test"
EMAIL = "new.person@example.com"
INVITER = "MAINTAINER000001"
PROJECT = "prj-1"
PROJECT2 = "prj-2"


# ── 夹具 ────────────────────────────────────────────────────────────


@pytest.fixture(autouse=True)
def embed_env(tmp_path, monkeypatch):
    """租户配置 + 身份库 + 凭据目录全部落到临时目录（不碰生产库）。"""
    monkeypatch.setenv("EMBED_TENANT_KEYS", json.dumps({TENANT: SECRET}))
    monkeypatch.setenv("EMBED_TENANT_AGENTS", json.dumps({TENANT: [AGENT_HANDLE]}))
    monkeypatch.setenv("EMBED_TENANT_ORIGINS", json.dumps({TENANT: [ORIGIN]}))
    monkeypatch.setenv("WEB_SECRETS_DIR", str(tmp_path / "secrets"))
    db = str(tmp_path / "identity.db")
    monkeypatch.setenv("EMBED_IDENTITY_DB", db)
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", db)
    monkeypatch.delenv("EMBED_FLUTE_ADMIN_TOKEN", raising=False)
    monkeypatch.delenv("EMBED_FLUTE_ADMIN_TOKEN_FILE", raising=False)
    return tmp_path


@pytest.fixture()
def flow():
    """临时 flow.db：项目 + 一个 maintainer 邀请人。"""
    conn = fx.make_db(os.environ["SHEPHERD_FLOW_DB_PATH"])
    fx.add_project(conn, PROJECT)
    fx.add_project(conn, PROJECT2)
    fx.add_member(conn, INVITER, "maintainer", project_id=PROJECT)
    fx.add_member(conn, INVITER, "maintainer", project_id=PROJECT2)
    yield conn
    conn.close()


def _claims(**over):
    claims = {
        "aud": "embed",
        "tenant": TENANT,
        "sub": "u_10293",
        "name": "张三",
        "agent": AGENT_HANDLE,
        "exp": int(time.time()) + 300,
    }
    claims.update(over)
    return claims


def _principal(**over):
    return embed.verify_token(embed.sign_token(_claims(**over), SECRET))


def _invite(project: str = PROJECT, email: str = EMAIL, role: str = "developer"):
    with IdentityStore(embed.identity_db_path()) as store:
        report = inv.import_invitations(
            store,
            tenant=TENANT,
            invited_by=INVITER,
            project_id=project,
            role=role,
            rows=[{"email": email}],
        )
        [record] = inv.list_invitations(store, tenant=TENANT, project_id=project)
    assert len(report["created"]) == 1, report
    return record


def _store() -> IdentityStore:
    return IdentityStore(embed.identity_db_path())


def _members(conn) -> list[tuple[str, str]]:
    return [
        (str(row[0]), str(row[1]))
        for row in conn.execute(
            "SELECT uid, role FROM project_members WHERE revoked_at_ms IS NULL ORDER BY uid"
        )
    ]


# ── 1. 老令牌逐字不变 ───────────────────────────────────────────────


def test_old_token_carries_no_email_claims(flow):
    principal = _principal()
    assert principal.email == ""
    assert principal.email_verified is False

    uid = embed.resolve_uid(principal)
    assert embed.resolve_uid(principal) == uid  # 幂等：同一个 sub 同一个号
    with _store() as store:
        [binding] = store.list_bindings(uid)
    assert (binding.channel, binding.claim, binding.scope) == (
        "workbench:acme",
        "user_id",
        "tenant",
    )


def test_old_token_does_not_touch_invitations(flow):
    record = _invite()
    principal = _principal()          # 没有 email claim
    uid = embed.resolve_uid(principal)
    assert uid != record.uid          # 老流程照旧铸号
    with _store() as store:
        assert inv.list_invitations(store, tenant=TENANT)[0].state == "pending"
    assert [row for row in _members(flow) if row[0] == record.uid] == []


# ── 2. email_verified 只认布尔 true ────────────────────────────────


@pytest.mark.parametrize("raw", ["true", 1, "yes", None])
def test_email_verified_accepts_only_boolean_true(flow, raw):
    record = _invite()
    principal = _principal(email=EMAIL, email_verified=raw)
    assert principal.email == EMAIL
    assert principal.email_verified is False

    with pytest.raises(embed.EmbedEmailVerificationRequired):
        embed.resolve_uid(principal)

    with _store() as store:
        assert inv.list_invitations(store, tenant=TENANT)[0].state == "pending"
        assert store.lookup_binding("workbench:acme", "user_id", "u_10293") is None
    assert [row for row in _members(flow) if row[0] == record.uid] == []


# ── 3. 首次可信登录 ⇒ 认领 ─────────────────────────────────────────


def test_first_verified_login_claims_invitation(flow):
    record = _invite()
    uid = embed.resolve_uid(_principal(email=EMAIL, email_verified=True))
    assert uid == record.uid          # 认领导入时铸的号，不另铸

    with _store() as store:
        [refreshed] = inv.list_invitations(store, tenant=TENANT)
        assert (refreshed.state, refreshed.membership_state) == ("claimed", "applied")
        assert refreshed.claimed_sub == "u_10293"
        assert refreshed.claim_issuer == "embed:acme"
        assert [item.uid for item in store.list_identities(kind="human")] == [record.uid]
        events = [row["event"] for row in inv.events_for(store, record.id)]
    assert events == ["imported", "claimed", "grant_applied"]
    assert (record.uid, "developer") in _members(flow)


def test_repeat_callback_returns_same_uid_and_member(flow):
    record = _invite()
    principal = _principal(email=EMAIL, email_verified=True)
    first = embed.resolve_uid(principal)
    second = embed.resolve_uid(principal)
    assert first == second == record.uid
    assert len([row for row in _members(flow) if row[0] == record.uid]) == 1


# ── 4. 未验证 / 冲突 / 无邮箱 ──────────────────────────────────────


def test_unverified_email_leaves_no_trace(flow):
    record = _invite()
    with pytest.raises(embed.EmbedEmailVerificationRequired) as excinfo:
        embed.resolve_uid(_principal(email=EMAIL, email_verified=False))
    assert excinfo.value.code == "email_verification_required"

    with _store() as store:
        assert [item.uid for item in store.list_identities(kind="human")] == [record.uid]
        assert store.lookup_binding("workbench:acme", "user_id", "u_10293") is None
        assert inv.list_invitations(store, tenant=TENANT)[0].state == "pending"
        rejected = [
            row["event"]
            for row in inv.events_for(store, record.id)
            if row["event"] == "claim_rejected"
        ]
    assert rejected == ["claim_rejected"]
    assert [row for row in _members(flow) if row[0] == record.uid] == []


def test_conflicting_sub_is_reported_as_conflict(flow):
    record = _invite()
    embed.resolve_uid(_principal(email=EMAIL, email_verified=True, sub="u_first"))

    _invite(project=PROJECT2)         # 同一邮箱的第二个项目邀请 ⇒ 又是 pending
    with pytest.raises(embed.EmbedIdentityConflict) as excinfo:
        embed.resolve_uid(_principal(email=EMAIL, email_verified=True, sub="u_second"))
    assert excinfo.value.code == "identity_conflict"

    with _store() as store:
        assert store.lookup_binding("workbench:acme", "user_id", "u_second") is None
        assert store.lookup_binding("workbench:acme", "user_id", "u_first").uid == record.uid
        states = sorted(item.state for item in inv.list_invitations(store, tenant=TENANT))
    assert states == ["claimed", "pending"]
    assert len([row for row in _members(flow) if row[0] == record.uid]) == 1


def test_same_email_in_other_tenant_is_another_person(flow, monkeypatch):
    """验收 7：同一邮箱在另一个租户 ⇒ 另一个 uid，acme 的邀请不受影响。"""
    monkeypatch.setenv(
        "EMBED_TENANT_KEYS", json.dumps({TENANT: SECRET, "globex": "globex-secret"})
    )
    monkeypatch.setenv(
        "EMBED_TENANT_AGENTS", json.dumps({TENANT: [AGENT_HANDLE], "globex": [AGENT_HANDLE]})
    )
    acme = _invite()  # 邀请只在 acme

    globex_token = embed.sign_token(
        _claims(tenant="globex", email=EMAIL, email_verified=True), "globex-secret"
    )
    globex_uid = embed.resolve_uid(embed.verify_token(globex_token))
    assert globex_uid != acme.uid

    with _store() as store:
        assert inv.list_invitations(store, tenant=TENANT)[0].state == "pending"
        assert store.lookup_binding("workbench:acme", "user_id", "u_10293") is None
        assert store.lookup_binding("workbench:globex", "user_id", "u_10293").uid == globex_uid
    assert [row for row in _members(flow) if row[0] == acme.uid] == []


# ── 7. HTTP 层的 403 / 409 ─────────────────────────────────────────


def test_http_403_for_unverified_email(flow):
    _invite()
    principal = _principal(email=EMAIL, email_verified=False)
    uid, response = embed._resolve_or_error(principal)
    assert uid == ""
    assert response.status == 403
    body = json.loads(response.body)
    assert body["ok"] is False
    assert body["error"] == "email_verification_required"
    assert EMAIL not in json.dumps(body, ensure_ascii=False)


def test_http_409_for_identity_conflict(flow):
    _invite()
    embed.resolve_uid(_principal(email=EMAIL, email_verified=True, sub="u_first"))
    _invite(project=PROJECT2)
    principal = _principal(email=EMAIL, email_verified=True, sub="u_second")
    uid, response = embed._resolve_or_error(principal)
    assert uid == ""
    assert response.status == 409
    body = json.loads(response.body)
    assert body["error"] == "identity_conflict"
    assert EMAIL not in json.dumps(body, ensure_ascii=False)
