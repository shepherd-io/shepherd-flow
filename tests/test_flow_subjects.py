"""``flow/subjects.py`` 单测（批 2）。

覆盖交付要求：四级判定**分离**、逐级返回的错误码可区分、跨级不得混用，
以及三条容易回归的口径：

- 账号停用 / 纪元过期 / 查不到账号 ⇒ 一律 fail closed（不假定 active）
- 任务职责只看「派发对象 或 未过期租约」，**连接状态不参与任何一级**
- ``owner_uid`` 参与验收独立性判定，取不到就是空串（不给默认值）
"""

from __future__ import annotations

import inspect
import sqlite3

import _flow_foundation_db as fx
import pytest

from shepherd.flow import authz, subjects

PRJ = "prj-1"

#: 测试里各 agent 的绑定 owner（与 ``env`` 夹具里的 ``fx.bind_agent`` 一一对应）。
_OWNERS = {
    "agent-a": "human-h1",
    "agent-same-owner": "human-h1",
    "agent-b": "human-h2",
    "agent-reporter": "human-h3",
}


@pytest.fixture()
def env(tmp_path, monkeypatch):
    """临时库 + 隔离身份账本（不读生产 ``identity.db``）。

    #28 P1 起 ``kind=agent`` 的核验多一级「归属」（绑定 + owner 活着 + 凭据版本 +
    授权），所以夹具必须把这套事实造出来 —— 否则本文件所有 agent 用例都会在
    ``ownership`` 级 fail closed。绑定写在 ``SHEPHERD_IDENTITY_DB`` 指的那个
    临时账本里（每个用例一个）。
    """
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(tmp_path / "absent-identity.db"))
    conn = fx.make_db(tmp_path / "flow-subjects.db")
    fx.add_project(conn, PRJ)
    # 0.6.0 · #408：本文件「过租 active claim 不再是 responsible」的用例断言旧语义 ——
    # 现为显式 opt-in 的 claim_lease_expiry='lazy'；默认 off 见 tests/test_claim_lease_expiry.py
    conn.execute("UPDATE projects SET claim_lease_expiry = 'lazy' WHERE id = ?", (PRJ,))
    conn.commit()
    fx.add_account(conn, "agent-a", owner_uid="human-h1")
    fx.add_account(conn, "agent-same-owner", owner_uid="human-h1")
    fx.add_account(conn, "agent-b", owner_uid="human-h2")
    fx.add_account(conn, "human-h1", kind="human")
    fx.add_member(conn, "agent-a", "developer")
    fx.add_member(conn, "agent-same-owner", "maintainer")
    fx.add_member(conn, "agent-b", "maintainer")
    fx.add_member(conn, "human-h1", "owner")
    # 归属绑定：owner 与 accounts.owner_uid 一致，凭据版本与绑定版本一致（=1）
    fx.bind_agent("agent-a", "human-h1")
    fx.bind_agent("agent-same-owner", "human-h1")
    fx.bind_agent("agent-b", "human-h2")
    yield conn
    conn.close()


def _cred(uid: str, *, authz_revision: int = 1, **kwargs) -> subjects.Credential:
    """造一把已验签凭据：**owner 与绑定版本都填上**（P1b 归属级的两条判据）。

    绑定版本必须与 ``fx.bind_agent`` 的 ``revision`` 对齐；``owner_uid`` 必须与
    绑定行的 owner 一致（否则归属级会判 ``owner_mismatch`` —— 那正是它要做的事）。
    """
    kwargs.setdefault("owner_uid", _OWNERS.get(uid, ""))
    return subjects.Credential(uid, key_label="k", authz_revision=authz_revision, **kwargs)


def _story_task(conn, *, assignee: str = "", with_binding: bool = True) -> str:
    conn.execute(
        "INSERT INTO issues (id, title, status, assignee, user_id, source_type,"
        " source_ref, created_by_incarnation, owner, reply_channel, flow, flow_status,"
        " created_at, updated_at, revision, project_id) "
        "VALUES ('story-1', 't', 'open', '', 'agent-a', '', '', '', 'agent-a', 'none',"
        " '', '', datetime('now'), datetime('now'), 0, ?)",
        (PRJ if with_binding else "",),
    )
    conn.execute(
        "INSERT INTO flow_phases (id, issue_id, title, sequence, status) "
        "VALUES ('ph-1', 'story-1', 'P', 1, 'open')"
    )
    conn.execute(
        "INSERT INTO flow_tasks (id, phase_id, issue_id, title, sequence, status, assignee,"
        " revision) VALUES ('task-1', 'ph-1', 'story-1', 'T', 1, 'open', ?, 0)",
        (assignee,),
    )
    conn.commit()
    return "task-1"


def _claim(conn, *, uid: str, fence: int, lease_expires_at_ms: int, state: str = "active") -> str:
    claim_id = f"claim-{uid}-{fence}"
    conn.execute(
        "INSERT INTO task_claims (claim_id, task_id, uid, agent_id, fence, state,"
        " lease_expires_at_ms, created_at_ms, released_at_ms, release_reason, handoff_commit)"
        " VALUES (?, 'task-1', ?, '', ?, ?, ?, 1, NULL, '', '')",
        (claim_id, uid, fence, state, lease_expires_at_ms),
    )
    conn.commit()
    return claim_id


# ── 第一级 authenticated ────────────────────────────────────────────────


def test_no_credential_stops_at_authenticated(env):
    subject = subjects.verified_subject(None, conn=env, project_id=PRJ, action="story:create")
    assert subject.verified is False
    assert subject.failed_level == subjects.LEVEL_AUTHENTICATED
    assert subject.code == subjects.CODE_UNAUTHORIZED
    assert subject.evaluated_levels == (subjects.LEVEL_AUTHENTICATED,)


def test_unverified_credential_is_unauthorized(env):
    subject = subjects.verified_subject(
        _cred("agent-a", verified=False), conn=env, project_id=PRJ, action="story:create"
    )
    assert subject.code == subjects.CODE_UNAUTHORIZED
    assert "未验签" in (subject.failed.detail if subject.failed else "")


def test_stale_authz_epoch_is_token_expired(env):
    env.execute("UPDATE accounts SET authz_epoch = 7 WHERE uid = 'agent-a'")
    env.commit()
    subject = subjects.verified_subject(
        _cred("agent-a", authz_epoch=3), conn=env, project_id=PRJ, action="story:create"
    )
    assert subject.failed_level == subjects.LEVEL_AUTHENTICATED
    assert subject.code == subjects.CODE_TOKEN_EXPIRED
    # 纪元齐平 ⇒ 凭据仍有效
    ok = subjects.verified_subject(
        _cred("agent-a", authz_epoch=7), conn=env, project_id=PRJ, action="story:create"
    )
    assert ok.verified is True


# ── 第二级 account_active ───────────────────────────────────────────────


def test_unknown_account_fails_closed(env):
    subject = subjects.verified_subject(
        _cred("ghost"), conn=env, project_id=PRJ, action="story:create"
    )
    assert subject.failed_level == subjects.LEVEL_ACCOUNT_ACTIVE
    assert subject.code == subjects.CODE_UNAUTHORIZED
    assert "fail closed" in (subject.failed.detail if subject.failed else "")


def test_disabled_account_is_account_disabled(env):
    env.execute("UPDATE accounts SET status = 'disabled' WHERE uid = 'agent-b'")
    env.commit()
    subject = subjects.verified_subject(
        _cred("agent-b"), conn=env, project_id=PRJ, action="task:dispatch"
    )
    assert subject.failed_level == subjects.LEVEL_ACCOUNT_ACTIVE
    assert subject.code == subjects.CODE_ACCOUNT_DISABLED


# ── 第三级 project_authorized ───────────────────────────────────────────


def test_non_member_is_forbidden_project(env):
    subject = subjects.verified_subject(
        _cred("agent-same-owner"), conn=env, project_id="prj-other", action="story:read"
    )
    assert subject.failed_level == subjects.LEVEL_PROJECT_AUTHORIZED
    assert subject.code == subjects.CODE_FORBIDDEN_PROJECT


def test_role_too_low_is_forbidden_role(env):
    # reporter 不够领任务（developer 才够）
    fx.add_member(env, "agent-reporter", "reporter")
    fx.add_account(env, "agent-reporter", owner_uid="human-h3")
    fx.bind_agent("agent-reporter", "human-h3")
    subject = subjects.verified_subject(
        _cred("agent-reporter"), conn=env, project_id=PRJ, action="task:claim"
    )
    assert subject.failed_level == subjects.LEVEL_PROJECT_AUTHORIZED
    assert subject.code == subjects.CODE_FORBIDDEN_ROLE


def test_developer_passes_project_level_and_reports_role(env):
    subject = subjects.verified_subject(
        _cred("agent-a"), conn=env, project_id=PRJ, action="task:claim"
    )
    assert subject.verified is True
    assert subject.project_role == "developer"
    assert subject.owner_uid == "human-h1"


# ── 第四级 task_responsible ─────────────────────────────────────────────


def test_task_not_found_is_404_code(env):
    subject = subjects.verified_subject(
        _cred("agent-a"), conn=env, project_id=PRJ, action="task:claim", task_id="nope"
    )
    assert subject.failed_level == subjects.LEVEL_TASK_RESPONSIBLE
    assert subject.code == subjects.CODE_TASK_NOT_FOUND


def test_assignee_other_is_not_task_responsible(env):
    task_id = _story_task(env, assignee="agent-b")
    subject = subjects.verified_subject(
        _cred("agent-a"), conn=env, project_id=PRJ, action="task:claim", task_id=task_id
    )
    assert subject.failed_level == subjects.LEVEL_TASK_RESPONSIBLE
    assert subject.code == subjects.CODE_NOT_TASK_RESPONSIBLE


def test_unassigned_task_is_claimable(env):
    task_id = _story_task(env)
    subject = subjects.verified_subject(
        _cred("agent-a"), conn=env, project_id=PRJ, action="task:claim", task_id=task_id
    )
    assert subject.verified is True
    assert subject.evaluated_levels == subjects.LEVELS


def test_active_lease_makes_claimant_responsible(env):
    """不是派发对象，但持未过期租约 ⇒ 合法接管者。"""
    task_id = _story_task(env, assignee="agent-b")
    claim_id = _claim(env, uid="agent-a", fence=3, lease_expires_at_ms=10_000)
    subject = subjects.verified_subject(
        _cred("agent-a"),
        conn=env,
        project_id=PRJ,
        action="task:claim",
        task_id=task_id,
        now_ms=5_000,
    )
    assert subject.verified is True
    assert subject.claim_id == claim_id
    assert subject.claim_fence == 3


def test_expired_lease_is_not_responsible(env):
    """租约过期 ⇒ 不再算合法接管者（这正是「在线」不该参与的等价证明：只看时限）。"""
    task_id = _story_task(env, assignee="agent-b")
    _claim(env, uid="agent-a", fence=3, lease_expires_at_ms=4_000)
    subject = subjects.verified_subject(
        _cred("agent-a"),
        conn=env,
        project_id=PRJ,
        action="task:claim",
        task_id=task_id,
        now_ms=5_000,
    )
    assert subject.code == subjects.CODE_NOT_TASK_RESPONSIBLE


def test_task_without_project_binding_skips_only_the_project_level(env):
    """老数据没有项目绑定 ⇒ 跳过项目级，**归属级与授权级仍然要过**（#51 P5a）。

    授权是「这件事你被授过权吗」，与「在哪个项目做」无关 —— 所以即使这次调用没有
    ``project_id``，只要带了 ``action`` 就要判授权。
    """
    task_id = _story_task(env, assignee="agent-a", with_binding=False)
    subject = subjects.verified_subject(
        _cred("agent-a"), conn=env, action="task:claim", task_id=task_id
    )
    assert subject.verified is True
    assert subject.evaluated_levels == (
        subjects.LEVEL_AUTHENTICATED,
        subjects.LEVEL_ACCOUNT_ACTIVE,
        subjects.LEVEL_OWNERSHIP,
        subjects.LEVEL_GRANT,
        subjects.LEVEL_TASK_RESPONSIBLE,
    )
    assert subject.project_id == ""


# ── 「在线」不入判定（写死）────────────────────────────────────────────


def test_online_is_not_a_level_and_source_never_reads_liveness():
    assert subjects.ONLINE_IS_NOT_A_LEVEL is True
    source = inspect.getsource(subjects)
    for forbidden in ("heartbeat_at_ms", "presence", "last_seen", "is_online", "runs "):
        assert forbidden not in source, f"subjects.py 不该读存活数据：{forbidden}"
    assert subjects.LEVELS == (
        "authenticated",
        "account_active",
        "ownership",
        "grant",
        "project_authorized",
        "task_responsible",
    )


# ── 与 authz 的衔接（owner 级验收独立性）───────────────────────────────


def test_owner_uid_resolution_feeds_acceptance_independence(env):
    owner_a = subjects.resolve_owner("agent-a", conn=env)
    owner_b = subjects.resolve_owner("agent-b", conn=env)
    assert (owner_a, owner_b) == ("human-h1", "human-h2")

    same = authz.acceptance_independence(
        subjects.AuthzSubject("agent-a", owner_a),
        subjects.AuthzSubject("agent-same-owner", subjects.resolve_owner("agent-same-owner", conn=env)),
    )
    assert same.allowed is False
    assert same.code == authz.CODE_SELF_ACCEPTANCE_DENIED

    cross = authz.acceptance_independence(
        subjects.AuthzSubject("agent-a", owner_a), subjects.AuthzSubject("agent-b", owner_b)
    )
    assert cross.allowed is True


def test_owner_unknown_stays_empty_string(env):
    """查不到归属 ⇒ 空串（不取自身、不猜），调用方必须 fail closed。"""
    assert subjects.resolve_owner("ghost", conn=env) == ""
    decision = authz.acceptance_independence(
        subjects.AuthzSubject("ghost", ""), subjects.AuthzSubject("agent-b", "human-h2")
    )
    assert decision.allowed is False
    assert decision.code == authz.CODE_OWNER_UNKNOWN


def test_credential_to_dict_has_no_secret_material():
    payload = _cred("agent-a", device_label="box-1").to_dict()
    # 030 起多一个 identity 事实 owner_uid（责任主体）；040 起多签发版本；
    # #51 P5a 起多一个本次身份维度 acting_as；0.5.3 · #393 起多一个真实操作者
    # actor_uid（人类所有者以自己 active 绑定的智能体身份行动时，它记凭据持有人，
    # uid 仍是 effective 智能体）；仍然不许出现凭据材料。
    assert set(payload) == {
        "uid",
        "owner_uid",
        "key_label",
        "device_label",
        "authz_epoch",
        "authz_revision",
        "acting_as",
        "actor_uid",
    }
    assert "key" not in payload and "hash" not in payload


def test_no_connection_never_creates_database(tmp_path, monkeypatch):
    """没有外部连接时自己开**只读**连接：库不存在 ⇒ 降级，绝不在磁盘上造库。"""
    missing = tmp_path / "absent" / "flow.db"
    from shepherd.flow import db as flow_db

    monkeypatch.setattr(flow_db, "DB_PATH", str(missing), raising=False)
    monkeypatch.setattr(flow_db, "FLOW_DB_PATH", str(missing), raising=False)
    subject = subjects.verified_subject(
        _cred("agent-a"), project_id=PRJ, action="story:create"
    )
    assert subject.verified is False  # 账号读不到 ⇒ fail closed
    assert missing.exists() is False
