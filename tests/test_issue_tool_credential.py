"""#74 · ``issue`` 工具写操作（assign / update）的 Credential 构造 —— 定向测试。

背景：``tools/issue.py`` 过去把运行 profile 名（``_create_caller()``）直接塞进
``Credential(uid=caller)``，而归属级只认 ledger uid 且要 ``owner_uid`` /
``authz_revision`` ⇒ 同一 agent HTTP 成功、tool 失败（``agent_not_bound``）。

本文件钉住四件事（全用 ``tmp_path`` 的临时 flow 库 + 临时身份账本）：

1. 单一构造入口：``profile_binding_facts`` / ``credential_for_profile`` 走
   ``identity.agent_id`` 解析 uid，从 ``ownership.binding_of(uid)`` 取归属字段；
2. active 绑定下 tool ``assign`` / ``update`` 成功（真落库，不打桩命令层）；
3. HTTP（``resolve_credential`` 读 ``agent_keys`` 行）与 tool 构造出等价的
   ``Credential``（同一 uid / owner_uid / authz_revision）；
4. legacy（无绑定 + 有 owner_uid + revision=0）仍放行；无绑定且无 owner_uid
   仍 fail closed ``agent_not_bound``。

定向测试：不跑全量 pytest。
"""

from __future__ import annotations

import json

import _flow_foundation_db as fx
import pytest

import shepherd.tools.issue as issue_mod
from shepherd import identity_ownership as ownership
from shepherd.api import auth as api_auth
from shepherd.flow import commands
from shepherd.flow import credentials as credential_store
from shepherd.flow import subjects

#: 16 位 Crockford Base32 uid（``identity.normalize_uid`` 的形状要求）。
UID = "AGENTA0000000001"
TARGET = "AGENTB0000000001"
UNBOUND = "AGENTC0000000001"
PROFILE = "storyprobe"
UNBOUND_PROFILE = "storyunbound"
OWNER = "human-owner"
PRJ = "prj-74"
LEGACY_OWNER = "human-legacy"


def _write_agent_json(root, profile_id: str, uid: str) -> None:
    path = root / profile_id / "agent.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"uid": uid, "handle": profile_id, "agent_key": "shepk_test"}),
        encoding="utf-8",
    )


@pytest.fixture()
def world(tmp_path, monkeypatch):
    """临时 flow 库 + 临时身份账本 + 两个临时 profile（有绑定 / 无绑定）。"""
    profiles = tmp_path / "profiles"
    monkeypatch.setenv("SHEPHERD_PROFILES_DIR", str(profiles))
    _write_agent_json(profiles, PROFILE, UID)
    _write_agent_json(profiles, UNBOUND_PROFILE, UNBOUND)

    identity_db = tmp_path / "identity" / "identity.db"
    identity_db.parent.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(identity_db))
    with ownership.OwnershipStore():
        pass

    conn = fx.make_db(tmp_path / "flow-74.db")
    fx.add_project(conn, PRJ)
    fx.add_account(conn, UID, owner_uid=OWNER)
    fx.add_account(conn, TARGET, owner_uid=OWNER)
    fx.add_account(conn, OWNER, kind="human")
    # 先绑定再入项目：add_member 会按绑定补齐 self 授权（含 task:manage）。
    fx.bind_agent(UID, OWNER)
    fx.bind_agent(TARGET, OWNER)
    fx.add_member(conn, UID, "maintainer", project_id=PRJ)
    fx.add_member(conn, TARGET, "developer", project_id=PRJ)
    fx.add_member(conn, OWNER, "owner", project_id=PRJ)

    issue = commands.create_issue(
        subjects.build_credential(uid=UID, owner_uid=OWNER, authz_revision=1),
        project_id=PRJ,
        title="#74 测试需求",
        content="正文",
    )
    assert issue.ok, issue.to_dict()
    yield {"conn": conn, "issue_id": issue.data["story_id"]}
    conn.close()


def _use_profile(monkeypatch, profile_id: str) -> None:
    monkeypatch.setattr(issue_mod, "_create_caller", lambda: profile_id)


# ══════════════════════════════════════════════════════════════════════
# 1 · 单一 helper：profile → (uid, owner_uid, authz_revision) → Credential
# ══════════════════════════════════════════════════════════════════════


def test_profile_helper_resolves_uid_and_binding(world):
    facts = subjects.profile_binding_facts(PROFILE)
    assert facts == (UID, OWNER, 1)

    cred = subjects.credential_for_profile(PROFILE)
    assert cred.uid == UID, "uid 必须来自 identity.agent_id，而不是 profile 名"
    assert cred.owner_uid == OWNER
    assert cred.authz_revision == 1
    assert cred.verified is True


def test_profile_helper_without_binding_reports_empty_facts(world):
    assert subjects.profile_binding_facts(UNBOUND_PROFILE) == (UNBOUND, "", 0)


def test_build_credential_is_the_shared_constructor(world):
    cred = subjects.build_credential(
        uid="  ab-c  ",
        owner_uid="  owner-x ",
        authz_revision=2,
        authz_epoch=3,
    )
    assert (cred.uid, cred.owner_uid, cred.authz_revision, cred.authz_epoch) == (
        "ab-c",
        "owner-x",
        2,
        3,
    )


# ══════════════════════════════════════════════════════════════════════
# 2 · tool assign / update：active 绑定下真落库成功
# ══════════════════════════════════════════════════════════════════════


@pytest.mark.asyncio
async def test_tool_assign_succeeds_with_active_binding(world, monkeypatch):
    _use_profile(monkeypatch, PROFILE)
    out = json.loads(
        await issue_mod.handler(
            action="assign",
            story_id=world["issue_id"],
            assignee=TARGET,
            reason="定向测试",
        )
    )
    assert out.get("ok") is True, out
    assert out["assignee"] == TARGET
    row = world["conn"].execute(
        "SELECT assignee, assigner_uid FROM issues WHERE id = ?",
        (world["issue_id"],),
    ).fetchone()
    assert row["assignee"] == TARGET
    assert row["assigner_uid"] == UID, "留痕的是解析后的 ledger uid，不是 profile 名"


@pytest.mark.asyncio
async def test_tool_update_succeeds_with_active_binding(world, monkeypatch):
    _use_profile(monkeypatch, PROFILE)
    out = json.loads(
        await issue_mod.handler(
            action="update",
            story_id=world["issue_id"],
            title="改后的标题",
            reason="定向测试",
        )
    )
    assert out.get("ok") is True, out
    row = world["conn"].execute(
        "SELECT title FROM issues WHERE id = ?", (world["issue_id"],)
    ).fetchone()
    assert row["title"] == "改后的标题"


# ══════════════════════════════════════════════════════════════════════
# 3 · HTTP 与 tool 等价（同一套归属字段构造，不漂移）
# ══════════════════════════════════════════════════════════════════════


def test_http_and_tool_credentials_are_equivalent(world):
    conn = world["conn"]
    token = credential_store.mint_key(
        conn, UID, label="api-test", aud=credential_store.AUDIENCE_KERNEL_API
    )
    conn.commit()

    http_cred = api_auth.resolve_credential(conn, token)
    tool_cred = subjects.credential_for_profile(PROFILE)

    for field in (
        "uid",
        "owner_uid",
        "authz_revision",
        "verified",
        "acting_as",
    ):
        assert getattr(http_cred, field) == getattr(tool_cred, field), field

    # 两条路径进同一个归属级判定，结论也一致（都通过）。
    acct = subjects.Account(uid=UID, kind="agent", status="active", source="test")
    http_subject = subjects.verified_subject(http_cred, conn=conn, account=acct)
    tool_subject = subjects.verified_subject(tool_cred, conn=conn, account=acct)
    assert http_subject.verified and tool_subject.verified


# ══════════════════════════════════════════════════════════════════════
# 4 · legacy 放行 / fail closed 不回归
# ══════════════════════════════════════════════════════════════════════


def test_legacy_unbound_key_with_owner_still_passes(world, monkeypatch):
    """无绑定 + 有 owner_uid + revision=0 的旧凭据仍按 legacy 语义放行。"""
    conn = world["conn"]
    monkeypatch.setattr(subjects, "_legacy_warned_at", {})
    token = "shepk_legacy_74"
    conn.execute(
        "INSERT INTO agent_keys"
        " (key_hash, uid, label, owner_uid, aud, status, authz_epoch,"
        "  created_at_ms, expires_at_ms, revoked_at_ms, authz_revision)"
        " VALUES (?, ?, 'legacy', ?, ?, 'active', 0, 0, NULL, NULL, 0)",
        (
            credential_store.hash_api_key(token),
            UNBOUND,
            LEGACY_OWNER,
            credential_store.AUDIENCE_KERNEL_API,
        ),
    )
    conn.commit()

    cred = api_auth.resolve_credential(conn, token)
    assert cred.owner_uid == LEGACY_OWNER and cred.authz_revision == 0

    acct = subjects.Account(uid=UNBOUND, kind="agent", status="active", source="test")
    subject = subjects.verified_subject(cred, conn=conn, account=acct)
    assert subject.verified, subject.to_dict()
    assert subject.legacy_unbound is True


@pytest.mark.asyncio
async def test_tool_without_binding_fails_closed_agent_not_bound(world, monkeypatch):
    """无绑定且无 owner_uid ⇒ 仍 ``agent_not_bound``（不因 #74 放松）。"""
    _use_profile(monkeypatch, UNBOUND_PROFILE)
    out = json.loads(
        await issue_mod.handler(
            action="assign",
            story_id=world["issue_id"],
            assignee=TARGET,
        )
    )
    assert out.get("ok") is not True
    assert out["error"] == "agent_not_bound", out


def test_unbound_credential_is_agent_not_bound(world):
    cred = subjects.credential_for_profile(UNBOUND_PROFILE)
    assert cred.owner_uid == "" and cred.authz_revision == 0
    acct = subjects.Account(uid=UNBOUND, kind="agent", status="active", source="test")
    subject = subjects.verified_subject(cred, conn=world["conn"], account=acct)
    assert not subject.verified
    assert subject.code == "agent_not_bound"
