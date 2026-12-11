"""#28 P1 · 归属运行时 gate / 签发 gate / 凭据授权版本（``authz_revision``）。

三组独立事实在这个文件里被钉住：

1. **签发时**（``credentials.mint_key`` / ``rotate_key``）：智能体的 ``owner_uid``
   只能从 ``agent_ownership`` 的 active 绑定派生，凭据记住**签发那一刻**的
   ``agent_ownership.revision``；没有绑定 ⇒ 拒签（``agent_not_bound``）。
2. **运行时**（``subjects.verified_subject``）：第 3 级 ``ownership`` 只对
   ``kind=agent`` 生效，依次判 绑定存在 → 绑定 active → owner 是人类且活着 →
   凭据版本 == 绑定版本 → 有对应作用域授权，每一档都是独立错误码。
3. **零回归**：人类 / app 主体不参与归属判定（凭据里没有这条事实也能通过）。

为什么用 revision 而不是批量吊销：撤销 / 换绑 / 改授权只让
``agent_ownership.revision += 1``；旧凭据下一次请求自然失效（``authz_stale``），
不必去删每一把 key，也就不会「撤销一次连带毁掉正在轮换的其他机器」。
"""

from __future__ import annotations

import argparse
import json
import sqlite3
from pathlib import Path

import _flow_foundation_db as fx
import pytest
from _api_world import World, envelope_of

import shepherd
from shepherd import cli, identity_ownership as ownership
from shepherd.flow import credentials, db as flow_db, subjects
from shepherd.identity_store import IdentityStore

PRJ = "prj-1"
AGENT = "agent-self"
HUMAN = "human-h1"

#: 合法 uid 形状（16 位 Crockford）—— CLI / 真实 store 的入口会校验这个，
#: 而夹具里的 ``agent-self`` 这类可读短名只走直写表（见 ``fx.bind_agent``）。
AGENT_UID = "AGENT00000000001"
AGENT_UID2 = "AGENT00000000002"
OWNER_UID = "PERSN00000000001"
OWNER_UID2 = "PERSN00000000002"


# ══════════════════════════════════════════════════════════════════════════
# 夹具
# ══════════════════════════════════════════════════════════════════════════


@pytest.fixture()
def env(tmp_path, monkeypatch):
    """flow.db + 隔离身份账本 + 一条 active 绑定（版本 1）。"""
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(tmp_path / "identity.db"))
    conn = fx.make_db(tmp_path / "flow-ownership.db")
    fx.add_project(conn, PRJ)
    fx.add_account(conn, AGENT, owner_uid=HUMAN)
    fx.add_account(conn, HUMAN, kind="human")
    fx.add_member(conn, AGENT, "developer")
    fx.add_member(conn, HUMAN, "owner")
    fx.bind_agent(AGENT, HUMAN)
    yield conn
    conn.close()


def _cred(uid: str = AGENT, *, revision: int = 1, **kwargs) -> subjects.Credential:
    return subjects.Credential(uid, key_label="k-1", authz_revision=revision, **kwargs)


def _key_row(conn: sqlite3.Connection, uid: str) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM agent_keys WHERE uid = ? ORDER BY created_at_ms DESC LIMIT 1", (uid,)
    ).fetchone()
    assert row is not None, f"没有为 {uid} 铸出凭据行"
    return row


def _cli(**kwargs) -> int:
    """直接调 ownership 子命令的 handler（不经过 shell）。"""
    base = {"db": None, "json": False}
    base.update(kwargs)
    return cli._handle_ownership(argparse.Namespace(**base))


# ══════════════════════════════════════════════════════════════════════════
# ① 签发 gate —— mint_key / rotate_key
# ══════════════════════════════════════════════════════════════════════════


def test_mint_refuses_an_agent_without_a_binding(env):
    fx.add_account(env, "agent-free")  # 有账号，没归属
    with pytest.raises(ownership.OwnershipRequired) as exc:
        credentials.mint_key(env, "agent-free", aud="t")
    assert exc.value.code == ownership.CODE_AGENT_NOT_BOUND
    assert exc.value.agent_uid == "agent-free"
    # 拒签就是拒签：一行都没留下（不留半成品凭据）
    assert env.execute("SELECT count(*) FROM agent_keys").fetchone()[0] == 0


def test_mint_derives_owner_and_revision_from_the_binding(env):
    token = credentials.mint_key(env, AGENT, aud="t")
    assert token
    row = _key_row(env, AGENT)
    assert row["owner_uid"] == HUMAN
    assert int(row["authz_revision"]) == 1


def test_mint_ignores_the_self_reported_owner_of_an_agent(env):
    """显式传一个**不同**的 owner ⇒ ValueError（不静默采纳，也不静默改写）。"""
    with pytest.raises(ValueError):
        credentials.mint_key(env, AGENT, aud="t", owner_uid="human-somebody-else")
    assert env.execute("SELECT count(*) FROM agent_keys").fetchone()[0] == 0


def test_mint_accepts_an_explicit_owner_that_matches_the_binding(env):
    credentials.mint_key(env, AGENT, aud="t", owner_uid=HUMAN)
    assert _key_row(env, AGENT)["owner_uid"] == HUMAN


def test_mint_keeps_the_self_reported_owner_for_humans(env):
    """人类没有归属关系：登记值照旧，版本位固定 0（不参与新鲜度判定）。"""
    credentials.mint_key(env, HUMAN, aud="t", owner_uid="human-somebody-else")
    row = _key_row(env, HUMAN)
    assert row["owner_uid"] == "human-somebody-else"
    assert int(row["authz_revision"]) == 0


def test_rotate_rederives_owner_and_refreshes_the_revision(env):
    """换绑（revision 1 → 2）之后轮换：新凭据直接拿到新版本，不必手改库。"""
    old = credentials.mint_key(env, AGENT, aud="t")
    fx.bind_agent(AGENT, HUMAN, revision=2)  # 换绑/改授权 ⇒ 版本抬高
    credentials.rotate_key(env, old, now_ms=1_800_000_000_000)

    rows = env.execute(
        "SELECT owner_uid, authz_revision, status FROM agent_keys ORDER BY created_at_ms DESC"
    ).fetchall()
    fresh = [r for r in rows if r["status"] == credentials.STATUS_ACTIVE]
    assert len(fresh) == 1
    assert fresh[0]["owner_uid"] == HUMAN
    assert int(fresh[0]["authz_revision"]) == 2


def test_rotate_refuses_when_the_binding_was_revoked(env):
    token = credentials.mint_key(env, AGENT, aud="t")
    fx.bind_agent(AGENT, HUMAN, status="revoked")
    with pytest.raises(ownership.OwnershipRequired):
        credentials.rotate_key(env, token)


# ══════════════════════════════════════════════════════════════════════════
# ② 运行时 gate —— subjects.verified_subject 第 3 级
# ══════════════════════════════════════════════════════════════════════════


def test_agent_with_an_active_binding_passes_the_ownership_level(env):
    subject = subjects.verified_subject(_cred(), conn=env)
    assert subject.verified is True, subject.to_dict()
    assert subjects.LEVEL_OWNERSHIP in subject.evaluated_levels
    assert subject.owner_uid == HUMAN


def test_agent_without_a_binding_is_stopped_at_the_ownership_level(env):
    fx.add_account(env, "agent-free")
    subject = subjects.verified_subject(_cred("agent-free"), conn=env)
    assert subject.verified is False
    assert subject.code == ownership.CODE_AGENT_NOT_BOUND
    assert subject.failed_level == subjects.LEVEL_OWNERSHIP


def test_revoked_binding_is_binding_revoked_not_agent_not_bound(env):
    fx.bind_agent(AGENT, HUMAN, status="revoked")
    subject = subjects.verified_subject(_cred(), conn=env)
    assert subject.code == ownership.CODE_BINDING_REVOKED
    assert subject.failed_level == subjects.LEVEL_OWNERSHIP


def test_owner_missing_from_both_ledgers_is_owner_inactive(env):
    # owner 只存在身份账本里 —— 但状态不是 active
    fx.bind_agent(AGENT, "human-gone", owner_status="disabled")
    subject = subjects.verified_subject(_cred(), conn=env)
    assert subject.code == ownership.CODE_OWNER_INACTIVE


def test_owner_that_is_not_human_is_owner_inactive(env):
    fx.add_account(env, "agent-owner-kind", owner_uid=HUMAN)
    fx.bind_agent(AGENT, "agent-owner-kind")  # 归属链指向另一个 agent
    subject = subjects.verified_subject(_cred(), conn=env)
    assert subject.code == ownership.CODE_OWNER_INACTIVE


def test_credential_older_than_the_binding_is_authz_stale(env):
    fx.bind_agent(AGENT, HUMAN, revision=3)  # 授权改过三次
    subject = subjects.verified_subject(_cred(revision=1), conn=env)
    assert subject.code == ownership.CODE_AUTHZ_STALE
    # 换成当前版本就通过 —— 证明判据只是「版本相等」
    assert subjects.verified_subject(_cred(revision=3), conn=env).verified is True


def test_action_without_the_scope_grant_is_permission_denied(env):
    fx.bind_agent(AGENT, HUMAN, grants=["task:work"])  # 没有 version:manage
    subject = subjects.verified_subject(_cred(), conn=env, action="version:manage")
    assert subject.code == ownership.CODE_PERMISSION_DENIED
    assert subject.failed_level == subjects.LEVEL_OWNERSHIP


def test_granting_the_scope_lets_the_same_action_through(env):
    fx.bind_agent(AGENT, HUMAN, grants=["version:manage"])
    subject = subjects.verified_subject(_cred(), conn=env, action="version:manage")
    assert subject.verified is True, subject.to_dict()


def test_unknown_action_is_left_to_the_project_level(env):
    """未知动作不在归属级判 —— 留给 ``project_authorized`` 报 ``unknown_action``。"""
    subject = subjects.verified_subject(_cred(), conn=env, action="zzz:whatever")
    assert subjects.LEVEL_OWNERSHIP in subject.evaluated_levels
    assert subject.code != ownership.CODE_PERMISSION_DENIED


def test_missing_ledger_fails_closed(env, tmp_path, monkeypatch):
    """账本读不到 ⇒ 当成「没有绑定」拒绝，绝不假定放行。"""
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(tmp_path / "nowhere" / "identity.db"))
    subject = subjects.verified_subject(_cred(), conn=env)
    assert subject.code == ownership.CODE_AGENT_NOT_BOUND


def test_human_subject_skips_the_ownership_level(env):
    subject = subjects.verified_subject(
        subjects.Credential(HUMAN, key_label="k-h", verified=True), conn=env
    )
    assert subject.verified is True
    assert subjects.LEVEL_OWNERSHIP in subject.evaluated_levels
    assert subject.checks[-1].detail.startswith("kind=human")


def test_app_subject_skips_the_ownership_level(env):
    fx.add_account(env, "app-1", kind="app")
    subject = subjects.verified_subject(
        subjects.Credential("app-1", key_label="k-app", verified=True), conn=env
    )
    assert subject.verified is True
    assert subjects.LEVEL_OWNERSHIP in subject.evaluated_levels
    assert subject.checks[-1].detail.startswith("kind=app")


# ══════════════════════════════════════════════════════════════════════════
# ③ 动作 → 作用域映射（漏一个键就等于给智能体偷偷开一扇门）
# ══════════════════════════════════════════════════════════════════════════


def test_every_known_action_has_an_ownership_scope():
    from shepherd.flow import authz

    assert sorted(ownership.ACTION_SCOPES) == sorted(authz.ACTION_MIN_ROLE)
    for action, scope in ownership.ACTION_SCOPES.items():
        assert scope, f"{action} 映射到了空作用域"
        assert ownership.scope_acting_as(scope) in {"self", "owner", ""}, scope


def test_every_mapped_scope_is_a_known_scope():
    """映射目标必须落在三类之一：self 可授予 / owner 代行 / 永不授予。"""
    known = (
        set(ownership.SELF_SCOPES)
        | set(ownership.OWNER_SCOPES)
        | set(ownership.NEVER_GRANTABLE_SCOPES)
    )
    for action, scope in ownership.ACTION_SCOPES.items():
        assert scope in known, f"{action} → {scope} 不是已知作用域"


def test_destructive_actions_map_to_never_grantable_scopes():
    """``project:delete`` 这类不可授予的作用域，智能体拿到也是 403 —— 设计即如此。"""
    assert ownership.ACTION_SCOPES["project:delete"] == "project:delete"
    assert ownership.scope_acting_as("project:delete") == ""


def test_unknown_action_has_no_scope():
    assert ownership.action_scope("not:an:action") == ""
    assert ownership.action_scope("") == ""


# ══════════════════════════════════════════════════════════════════════════
# ④ 列存在性：迁移文件 / 建表 / 运行时自愈三者一致
# ══════════════════════════════════════════════════════════════════════════


def test_runtime_column_matches_the_migration(tmp_path):
    entry = ("agent_keys", credentials.REVISION_COLUMN, "INTEGER NOT NULL DEFAULT 0")
    assert entry in flow_db._RUNTIME_COLUMN_DDL
    migration = Path(shepherd.__file__).parent / "migrations" / "040_agent_key_authz_revision.sql"
    text = migration.read_text(encoding="utf-8")
    assert "ALTER TABLE agent_keys ADD COLUMN authz_revision INTEGER NOT NULL DEFAULT 0" in text

    conn = fx.make_db(tmp_path / "self-heal.db")
    try:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(agent_keys)")}
        assert credentials.REVISION_COLUMN in columns
    finally:
        conn.close()


def test_legacy_key_rows_default_to_revision_zero(env):
    """本列存在之前铸的凭据：版本 0 ⇒ 有绑定时必然 stale（reconcile = 重新铸）。"""
    env.execute("ALTER TABLE agent_keys DROP COLUMN authz_revision")
    env.execute(
        "INSERT INTO agent_keys (key_hash, uid, label, owner_uid, aud, status, authz_epoch,"
        " created_at_ms) VALUES ('h-legacy', ?, 'k-old', '', 't', 'active', 0, 1)",
        (AGENT,),
    )
    env.commit()

    assert credentials.ensure_schema(env) is True  # 补列
    env.commit()
    row = _key_row(env, AGENT)
    assert int(row["authz_revision"]) == 0

    subject = subjects.verified_subject(
        subjects.Credential(AGENT, key_label="k-old", authz_revision=0), conn=env
    )
    assert subject.code == ownership.CODE_AUTHZ_STALE


# ══════════════════════════════════════════════════════════════════════════
# ⑤ API 层：403 + 稳定码（不是 401，也不是 500）
# ══════════════════════════════════════════════════════════════════════════


@pytest.fixture()
def world(tmp_path):
    w = World(tmp_path)
    try:
        yield w
    finally:
        w.close()


def test_api_maps_a_revoked_binding_to_403_binding_revoked(world):
    uid = "uid-gate-a"
    token = world.mint(uid)
    assert world.get("/v1/projects", token=token).status == 200

    world.bind_agent(uid, "human-owner-a", status="revoked")
    response = world.get("/v1/projects", token=token)
    assert response.status == 403
    assert response.payload["code"] == ownership.CODE_BINDING_REVOKED
    assert response.payload["details"]["failed_level"] == subjects.LEVEL_OWNERSHIP
    assert response.payload["details"]["reason"] == ownership.CODE_BINDING_REVOKED
    assert envelope_of(response)["code"] == ownership.CODE_BINDING_REVOKED


def test_api_maps_stale_credential_to_403_authz_stale(world):
    uid = "uid-gate-b"
    token = world.mint(uid)
    world.bind_agent(uid, "human-owner-b", revision=2)  # 授权变了
    response = world.get("/v1/projects", token=token)
    assert response.status == 403
    assert response.payload["code"] == ownership.CODE_AUTHZ_STALE


# ══════════════════════════════════════════════════════════════════════════
# ⑥ CLI：申请 → 确认 → 铸 → 撤销（只用合法 uid，走真实 store）
# ══════════════════════════════════════════════════════════════════════════


@pytest.fixture()
def ledger(tmp_path, monkeypatch):
    """合法 uid 的身份账本（store 会校验 uid 形状）。"""
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(tmp_path / "identity.db"))
    store = IdentityStore()
    store.create_identity("agent", uid=AGENT_UID, handle="agent-one")
    store.create_identity("agent", uid=AGENT_UID2, handle="agent-two")
    store.create_identity("human", uid=OWNER_UID, handle="owner-one")
    store.create_identity("human", uid=OWNER_UID2, handle="owner-two")
    yield store
    store.close()


def _request(capsys) -> dict:
    assert _cli(ownership_action="request", agent=AGENT_UID, owner=OWNER_UID,
                idempotency_key="cli-test-1", ttl_seconds=600) == 0
    return json.loads(capsys.readouterr().out.strip().splitlines()[-1])


def test_cli_request_then_confirm_then_mint(env, ledger, capsys):
    payload = _request(capsys)
    # claim token 是**一次性凭证**（不是 API key）：只在这一行输出里出现
    assert len(payload["claim_token"]) >= 32
    assert payload["replay"] is False

    assert _cli(ownership_action="confirm", request_id=payload["request_id"],
                owner=OWNER_UID, grant=["task:manage"]) == 0
    binding = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert binding["status"] == "active"
    assert binding["owner_uid"] == OWNER_UID

    credentials.mint_key(env, AGENT_UID, aud="t")
    row = _key_row(env, AGENT_UID)
    assert row["owner_uid"] == OWNER_UID
    assert int(row["authz_revision"]) == int(binding["revision"])


def test_cli_request_is_idempotent(env, ledger, capsys):
    first = _request(capsys)
    second = _request(capsys)
    assert second["request_id"] == first["request_id"]
    assert second["replay"] is True
    assert second["claim_token"] == ""  # 明文 token 只出现一次


def test_cli_confirm_by_the_wrong_owner_is_refused(env, ledger, capsys):
    payload = _request(capsys)
    capsys.readouterr()
    assert _cli(ownership_action="confirm", request_id=payload["request_id"],
                owner=OWNER_UID2, grant=[]) == 1
    assert ownership.CODE_NOT_TARGET_OWNER in capsys.readouterr().err


def test_cli_revoke_makes_the_minted_key_unusable(env, ledger, capsys):
    payload = _request(capsys)
    assert _cli(ownership_action="confirm", request_id=payload["request_id"],
                owner=OWNER_UID, grant=[]) == 0
    capsys.readouterr()

    credentials.mint_key(env, AGENT_UID, aud="t")
    assert _cli(ownership_action="revoke", agent=AGENT_UID, by=OWNER_UID,
                reason="换人", admin=False) == 0
    capsys.readouterr()

    with pytest.raises(ownership.OwnershipRequired):
        credentials.mint_key(env, AGENT_UID, aud="t")


def test_cli_grants_set_bumps_the_revision(env, ledger, capsys):
    payload = _request(capsys)
    assert _cli(ownership_action="confirm", request_id=payload["request_id"],
                owner=OWNER_UID, grant=[]) == 0
    capsys.readouterr()

    credentials.mint_key(env, AGENT_UID, aud="t")
    before = int(_key_row(env, AGENT_UID)["authz_revision"])

    assert _cli(ownership_action="grants", agent=AGENT_UID,
                set="task:manage,version:manage", by=OWNER_UID, admin=False) == 0
    after = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert int(after["revision"]) == before + 1
    assert after["grants"] == ["task:manage", "version:manage"]

    # 旧凭据（旧 revision）下一跳就 stale ⇒ 重新铸造即可
    subject = subjects.verified_subject(
        subjects.Credential(AGENT_UID, key_label="k-1", authz_revision=before), conn=env
    )
    assert subject.code == ownership.CODE_AUTHZ_STALE


def test_cli_list_unbound_reports_legacy_keys(env, ledger, capsys):
    """存量凭据（本列之前铸的，没有绑定）必须被列出来 —— 这是 reconcile 的入口。"""
    env.execute(
        "INSERT INTO agent_keys (key_hash, uid, label, owner_uid, aud, status, authz_epoch,"
        " created_at_ms) VALUES ('h-legacy', ?, 'k-old', '', 't', 'active', 0, 1)",
        (AGENT_UID2,),
    )
    env.commit()
    db_path = env.execute("PRAGMA database_list").fetchone()[2]
    assert _cli(ownership_action="list-unbound", json=True, db=db_path) == 0
    rows = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert [row["uid"] for row in rows] == [AGENT_UID2]
    assert rows[0]["binding"] == "none"


def test_cli_grants_set_requires_an_actor(env, ledger, capsys):
    assert _cli(ownership_action="grants", agent=AGENT_UID, set="task:work", by=None) == 2
    assert "--by" in capsys.readouterr().err
