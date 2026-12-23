"""``flow/subjects.py`` · 归属级（#28 P1b）+ 授权级（#51 P5a）运行时 gate

真源：``docs/design/agent-ownership.md`` §6.2（核验链从四级变五级）

本文件只验**第三级 · ownership**，不重复既有的四级（那在 ``test_flow_subjects.py``）：

1. ``kind=agent`` 才进这一级；人类 / app 原样通过（零回归）；
2. 没有绑定：``authz_revision == 0`` 且凭据 ``owner_uid`` 非空 ⇒ **legacy 放行**
   （``legacy_unbound=True`` + 限流 warning）；否则 ``agent_not_bound``；
3. 绑定不是 active ⇒ ``binding_revoked``；
4. 凭据版本 ≠ 绑定版本 ⇒ ``authz_stale``（存量 0 版本同样如此）；
5. 绑定 owner ≠ 凭据 owner ⇒ ``owner_mismatch``（**不**静默改成绑定的 owner）；
6. owner 不在账上 / 已停用 ⇒ ``owner_inactive``。

外加三条结构性断言：级别顺序（归属在 account_active 之后、项目之前）、
放行后上下文带出 ``owner_uid`` / ``authz_revision`` / ``legacy_unbound``、
以及「码只有一份字面量」（``subjects`` ↔ ``api/errors`` ↔ ``identity_ownership``）。

纪律：flow 库落 ``tmp_path``，身份账本走 ``SHEPHERD_IDENTITY_DB`` 指向的临时库 ——
绝不碰 ``$SHEPHERD_HOME`` 里的生产库；uid 全是假值。
"""

from __future__ import annotations

import logging

import _flow_foundation_db as fx
import pytest

from shepherd import identity_ownership as ownership
from shepherd.api import errors as api_errors
from shepherd.flow import subjects

PRJ = "prj-1"
AGENT = "agent-gated"
OWNER = "human-owner"
OTHER_OWNER = "human-other"


@pytest.fixture()
def env(tmp_path, monkeypatch):
    """临时 flow 库 + **独立**身份账本（每个用例一份，互不污染）。

    ``SHEPHERD_IDENTITY_DB`` 必须先指向 ``tmp_path`` 下的真路径再建绑定：
    :func:`fx.bind_agent` 走 ``OwnershipStore()``（读的是调用期的环境变量）。
    """
    identity = tmp_path / "identity" / "identity.db"
    identity.parent.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(identity))
    # legacy warning 的限流表是模块级状态：每个用例从零开始，才验得了「限流」本身
    monkeypatch.setattr(subjects, "_legacy_warned_at", {})
    # 账本**存在但没有绑定**才是「未绑定」；账本本身不存在是另一档（503，见下面的用例）
    with ownership.OwnershipStore():
        pass
    conn = fx.make_db(tmp_path / "flow-gate.db")
    fx.add_project(conn, PRJ)
    fx.add_account(conn, AGENT, owner_uid=OWNER)
    fx.add_account(conn, OWNER, kind="human")
    fx.add_member(conn, AGENT, "developer", project_id=PRJ)
    fx.add_member(conn, OWNER, "owner", project_id=PRJ)
    yield conn
    conn.close()


def _cred(
    uid: str = AGENT,
    *,
    owner: str = OWNER,
    revision: int = 1,
    acting_as: str = "self",
) -> subjects.Credential:
    return subjects.Credential(
        uid,
        key_label="k",
        owner_uid=owner,
        authz_revision=revision,
        acting_as=acting_as,
    )


def _check(cred, conn, **kwargs) -> subjects.Subject:
    return subjects.verified_subject(cred, conn=conn, **kwargs)


def _drop_identity(uid: str) -> None:
    """抹掉身份账本里的某个主体（造「owner 根本不在账上」的脏数据负例）。"""
    import sqlite3

    from shepherd.identity_store import get_identity_db_path

    conn = sqlite3.connect(get_identity_db_path())
    try:
        conn.execute("DELETE FROM identities WHERE uid = ?", (uid,))
        conn.commit()
    finally:
        conn.close()


# ── 1. 只对 kind=agent 生效（人类 / app 零回归）──────────────────────────


@pytest.mark.parametrize("kind", ["human", "app"])
def test_non_agent_subjects_skip_the_ownership_level(env, kind):
    """人类 / app 没有归属这回事：即使账本里一条绑定都没有，也必须照原样通过。"""
    uid = f"{kind}-subject"
    fx.add_account(env, uid, kind=kind)

    subject = _check(subjects.Credential(uid, key_label="k"), env)

    assert subject.verified is True
    assert subject.failed_level == ""
    assert subject.evaluated_levels == (
        subjects.LEVEL_AUTHENTICATED,
        subjects.LEVEL_ACCOUNT_ACTIVE,
        subjects.LEVEL_OWNERSHIP,
    )
    ownership_check = subject.checks[-1]
    assert ownership_check.ok is True
    assert "非智能体" in ownership_check.detail
    assert subject.legacy_unbound is False


# ── 2. 没有绑定：legacy 放行 / agent_not_bound ───────────────────────────


def test_agent_without_binding_is_stopped_at_ownership(env):
    subject = _check(_cred(), env, project_id=PRJ, action="task:claim")

    assert subject.verified is False
    assert subject.failed_level == subjects.LEVEL_OWNERSHIP
    assert subject.code == subjects.CODE_AGENT_NOT_BOUND
    # 失败即停：项目级不该被评估（否则等于先告诉它「你在项目里够格」）
    assert subjects.LEVEL_PROJECT_AUTHORIZED not in subject.evaluated_levels


def test_legacy_key_without_binding_is_allowed_and_marked(env, caplog):
    """存量凭据（040 之前签发：``authz_revision=0``）且登记过 owner ⇒ 放行 + 标记。"""
    caplog.set_level(logging.WARNING, logger="shepherd.flow.subjects")

    subject = _check(_cred(revision=0), env)

    assert subject.verified is True
    assert subject.legacy_unbound is True
    assert subject.authz_revision == 0
    assert subject.owner_uid == OWNER
    assert any("legacy" in rec.message or "legacy" in rec.getMessage() for rec in caplog.records)


def test_legacy_warning_is_rate_limited_per_uid(env, caplog):
    """warning 每个 uid 限流：一批请求不该刷出一屏同样的日志。"""
    caplog.set_level(logging.WARNING, logger="shepherd.flow.subjects")

    for _ in range(5):
        assert _check(_cred(revision=0), env).legacy_unbound is True

    warnings = [rec for rec in caplog.records if rec.levelno >= logging.WARNING]
    assert len(warnings) == 1, [rec.getMessage() for rec in warnings]


def test_revision_zero_without_registered_owner_is_not_legacy(env):
    """``authz_revision=0`` 但凭据没登记 owner（030 之前的更老形态）⇒ 不放行。"""
    subject = _check(_cred(owner="", revision=0), env)

    assert subject.verified is False
    assert subject.code == subjects.CODE_AGENT_NOT_BOUND


def test_missing_ledger_counts_as_no_binding(env, tmp_path, monkeypatch):
    """身份账本根本不存在（``SHEPHERD_IDENTITY_DB`` 指向空路径）⇒ 按「没有可用的归属事实」处理。

    为什么**不**另开一个「账本读不到 = 503」的口径：领域层
    :func:`shepherd.identity_ownership.binding_of` 的契约已经写死 —— 账本不存在 /
    读不到 ⇒ ``None``，调用方一律按 ``agent_not_bound`` fail closed，不得当成放行。
    归属级因此只有一档拒绝语义（403），不发明第二个码；同时「没有归属概念」的
    部署（从未建过 identity.db）里，**存量凭据照样不被这次升级打掉**：

    * ``authz_revision=0`` + 登记过 owner ⇒ legacy 放行（与账本在、但没绑定同一条路径）；
    * 非 legacy ⇒ ``agent_not_bound``。
    """
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(tmp_path / "nowhere" / "identity.db"))

    unbound = _check(_cred(revision=2), env)

    assert unbound.verified is False
    assert unbound.code == subjects.CODE_AGENT_NOT_BOUND

    legacy = _check(_cred(revision=0), env)

    assert legacy.verified is True
    assert legacy.legacy_unbound is True


# ── 3. 绑定被撤销 ────────────────────────────────────────────────────────


@pytest.mark.parametrize("status", ["revoked", "pending", "rejected"])
def test_non_active_binding_is_binding_revoked(env, status):
    fx.bind_agent(AGENT, OWNER, status=status)

    subject = _check(_cred(), env)

    assert subject.failed_level == subjects.LEVEL_OWNERSHIP
    assert subject.code == subjects.CODE_BINDING_REVOKED
    assert status in (subject.failed.detail if subject.failed else "")


# ── 4. 凭据版本过期 ──────────────────────────────────────────────────────


def test_credential_older_than_binding_is_authz_stale(env):
    fx.bind_agent(AGENT, OWNER, revision=3)

    subject = _check(_cred(revision=1), env)

    assert subject.code == subjects.CODE_AUTHZ_STALE
    assert subject.failed_level == subjects.LEVEL_OWNERSHIP


def test_legacy_key_turns_stale_once_the_agent_is_bound(env):
    """存量 0 版本凭据 + 新的 active 绑定 ⇒ ``authz_stale``（reconcile = 重铸）。"""
    fx.bind_agent(AGENT, OWNER, revision=1)

    subject = _check(_cred(revision=0), env)

    assert subject.verified is False
    assert subject.code == subjects.CODE_AUTHZ_STALE
    assert subject.legacy_unbound is False


# ── 5. owner 不一致 ──────────────────────────────────────────────────────


def test_owner_mismatch_is_not_silently_rebound(env):
    """绑定的 owner 与凭据登记的 owner 不一致 ⇒ 拒，**不**把主体改成绑定的 owner。"""
    fx.bind_agent(AGENT, OTHER_OWNER)
    fx.add_account(env, OTHER_OWNER, kind="human")

    subject = _check(_cred(owner=OWNER), env)

    assert subject.verified is False
    assert subject.code == subjects.CODE_OWNER_MISMATCH
    # 关键：上下文里的 owner 仍是凭据登记的那个（不静默改写）
    assert subject.owner_uid == OWNER


# ── 6. owner 不在账上 / 已停用 ───────────────────────────────────────────


def test_missing_owner_is_owner_inactive(env):
    """绑定指向一个账上根本不存在的 owner（脏数据）⇒ 归属链断了。"""
    fx.bind_agent(AGENT, "human-ghost")
    _drop_identity("human-ghost")  # 夹具默认会给 owner 补一行「人还在」，这里抹掉

    subject = _check(_cred(owner="human-ghost"), env)

    assert subject.verified is False
    assert subject.code == subjects.CODE_OWNER_INACTIVE


def test_disabled_owner_is_owner_inactive(env):
    env.execute("UPDATE accounts SET status = 'disabled' WHERE uid = ?", (OWNER,))
    env.commit()
    fx.bind_agent(AGENT, OWNER)

    subject = _check(_cred(), env)

    assert subject.verified is False
    assert subject.code == subjects.CODE_OWNER_INACTIVE
    assert "disabled" in (subject.failed.detail if subject.failed else "")


# ── 放行：上下文带出归属事实 ─────────────────────────────────────────────


def test_active_binding_passes_and_exports_the_ownership_context(env):
    fx.bind_agent(AGENT, OWNER, revision=2)

    subject = _check(_cred(revision=2), env, project_id=PRJ, action="task:claim")

    assert subject.verified is True
    assert subject.evaluated_levels == (
        subjects.LEVEL_AUTHENTICATED,
        subjects.LEVEL_ACCOUNT_ACTIVE,
        subjects.LEVEL_OWNERSHIP,
        subjects.LEVEL_GRANT,
        subjects.LEVEL_PROJECT_AUTHORIZED,
    )
    assert (subject.owner_uid, subject.authz_revision, subject.legacy_unbound) == (
        OWNER,
        2,
        False,
    )
    payload = subject.to_dict()
    assert payload["authz_revision"] == 2
    assert payload["legacy_unbound"] is False


# ── 结构：级别顺序 / 码的单真源 ─────────────────────────────────────────


def test_ownership_level_sits_between_account_and_project():
    """顺序写死：先「你是谁、还活着」，再「你归谁」，再「授没授权」，最后才谈项目与任务。"""
    assert subjects.LEVELS == (
        "authenticated",
        "account_active",
        "ownership",
        "grant",
        "project_authorized",
        "task_responsible",
    )
    assert subjects.LEVELS.index(subjects.LEVEL_OWNERSHIP) == 2
    # #51 P5a：授权级夹在归属与项目之间（先证明归属，再谈这项动作被授过权吗）
    assert subjects.LEVELS.index(subjects.LEVEL_GRANT) == 3


def test_ownership_codes_have_a_single_source_of_truth():
    """``subjects`` / ``api.errors`` / ``identity_ownership`` 三处字面量必须一致。"""
    assert subjects.OWNERSHIP_CODES == api_errors.OWNERSHIP_CODES
    assert subjects.OWNERSHIP_CODES == frozenset(
        {
            ownership.CODE_AGENT_NOT_BOUND,
            ownership.CODE_BINDING_REVOKED,
            ownership.CODE_AUTHZ_STALE,
            ownership.CODE_OWNER_MISMATCH,
            ownership.CODE_OWNER_INACTIVE,
        }
    )
    assert frozenset(
        {
            api_errors.CODE_AGENT_NOT_BOUND,
            api_errors.CODE_BINDING_REVOKED,
            api_errors.CODE_AUTHZ_STALE,
            api_errors.CODE_OWNER_MISMATCH,
            api_errors.CODE_OWNER_INACTIVE,
        }
    ) == subjects.OWNERSHIP_CODES


@pytest.mark.parametrize("code", sorted(subjects.OWNERSHIP_CODES))
def test_every_ownership_code_maps_to_403(code):
    """接口层的映射函数：归属码一律 403，且信封里带同一个稳定 code。"""
    error = api_errors.from_subject_code(code, level=subjects.LEVEL_OWNERSHIP)

    assert error.http_status == 403
    assert error.code == code
    assert error.details["failed_level"] == subjects.LEVEL_OWNERSHIP


def test_ownership_level_has_exactly_five_codes():
    """本级只有五个码，且全在契约枚举里（不额外发明 503 之类的第二档）。"""
    assert subjects.OWNERSHIP_CODES == frozenset(
        {
            subjects.CODE_AGENT_NOT_BOUND,
            subjects.CODE_BINDING_REVOKED,
            subjects.CODE_AUTHZ_STALE,
            subjects.CODE_OWNER_MISMATCH,
            subjects.CODE_OWNER_INACTIVE,
        }
    )
    assert subjects.OWNERSHIP_CODES <= api_errors.ENVELOPE_CODES


# ══════════════════════════════════════════════════════════════════════
#  #51 P5a · 第四级 · 授权（grant）+ 身份维度（acting_as）+ owner 天花板
# ══════════════════════════════════════════════════════════════════════
#
# 夹具现状：``AGENT`` 是 ``PRJ`` 的 developer，``OWNER`` 是 ``PRJ`` 的 owner，
# 绑定 revision=1 且带默认 self 七项（``fx.bind_agent`` 照 ``confirm`` 的语义写）。


def test_missing_grant_is_stopped_at_the_grant_level(env):
    """有绑定、**零授权** ⇒ 卡在授权级，且项目级不被评估（失败即停）。"""
    fx.bind_agent(AGENT, OWNER, grants=())

    subject = _check(_cred(), env, project_id=PRJ, action="task:claim")

    assert subject.verified is False
    assert subject.failed_level == subjects.LEVEL_GRANT
    assert subject.code == subjects.CODE_GRANT_MISSING
    assert subjects.LEVEL_PROJECT_AUTHORIZED not in subject.evaluated_levels


def test_default_grants_pass_the_grant_level(env):
    fx.bind_agent(AGENT, OWNER)
    """默认 self 七项覆盖日常动作（领活 / 提交交付 / 读项目 / 读写 Issue）。"""
    for action in ("task:claim", "delivery:submit", "project:read", "issue:read", "issue:create"):
        subject = _check(_cred(), env, project_id=PRJ, action=action)
        assert subject.verified is True, (action, subject.code, subject.failed_level)
        assert subjects.LEVEL_GRANT in subject.evaluated_levels


def test_grant_that_is_not_in_the_default_set_is_required(env):
    fx.bind_agent(AGENT, OWNER)
    """``task:dispatch``（task:manage）不在默认七项里 ⇒ 没显式授权就是 ``grant_missing``。"""
    subject = _check(_cred(), env, project_id=PRJ, action="task:dispatch")

    assert subject.failed_level == subjects.LEVEL_GRANT
    assert subject.code == subjects.CODE_GRANT_MISSING


def test_never_grantable_action_is_grant_missing(env):
    """人类裁定类动作**永不授予**智能体：即使给了一堆授权也照拒（detail 写明永不授予）。"""
    env.execute(
        "UPDATE project_members SET role = 'owner' WHERE project_id = ? AND uid = ?",
        (PRJ, AGENT),
    )
    env.commit()
    fx.bind_agent(
        AGENT,
        OWNER,
        grants=tuple(ownership.SELF_SCOPES) + ("task:manage", "version:manage"),
    )

    subject = _check(_cred(), env, project_id=PRJ, action="issue:delete")

    assert subject.failed_level == subjects.LEVEL_GRANT
    assert subject.code == subjects.CODE_GRANT_MISSING
    assert "永不授予" in (subject.failed.detail if subject.failed else "")


def test_unknown_action_fails_closed_at_the_grant_level(env):
    fx.bind_agent(AGENT, OWNER)
    """不认识的 action ⇒ ``unknown_action``（不是「查不到映射 ⇒ 不需要授权」）。"""
    subject = _check(_cred(), env, project_id=PRJ, action="issue:brand_new")

    assert subject.failed_level == subjects.LEVEL_GRANT
    assert subject.code == subjects.CODE_UNKNOWN_ACTION


def test_owner_mode_needs_the_owner_scope(env):
    fx.bind_agent(AGENT, OWNER)
    """``acting_as=owner`` 查的是 ``:owner`` 列：只有 self 授权 ⇒ ``grant_missing``。"""
    subject = _check(
        _cred(acting_as="owner"), env, project_id=PRJ, action="issue:read"
    )
    assert subject.failed_level == subjects.LEVEL_GRANT
    assert subject.code == subjects.CODE_GRANT_MISSING

    fx.bind_agent(AGENT, OWNER, grants=("issue:read:owner",))
    subject = _check(
        _cred(acting_as="owner"), env, project_id=PRJ, action="issue:read"
    )
    assert subject.verified is True
    assert subject.acting_as == "owner"


def test_owner_mode_resolves_the_project_role_against_the_owner(env):
    """``owner`` 模式：项目角色按 **owner** 算（智能体自己的角色不参与）。

    ``task:dispatch`` 要 maintainer：智能体只是 developer，但它代表 owner 行动 ——
    owner 在项目里是 owner 档 ⇒ 放行；同一个动作在 ``self`` 模式下仍会被项目级拒。
    """
    fx.bind_agent(AGENT, OWNER, grants=("task:manage",))

    as_self = _check(_cred(), env, project_id=PRJ, action="task:dispatch")
    assert as_self.failed_level == subjects.LEVEL_PROJECT_AUTHORIZED
    assert as_self.code == subjects.CODE_FORBIDDEN_ROLE

    as_owner = _check(_cred(acting_as="owner"), env, project_id=PRJ, action="task:dispatch")
    assert as_owner.verified is True
    assert as_owner.project_role == "owner"


def test_owner_ceiling_blocks_the_agent_when_the_owner_is_too_low(env):
    fx.bind_agent(AGENT, OWNER)
    """``self`` 模式：智能体自己的角色够了，但 **owner 的角色不够** ⇒ ``owner_forbidden_role``。"""
    env.execute(
        "UPDATE project_members SET role = 'reporter' WHERE uid = ? AND project_id = ?",
        (OWNER, PRJ),
    )
    env.commit()

    subject = _check(_cred(), env, project_id=PRJ, action="task:claim")

    assert subject.verified is False
    assert subject.failed_level == subjects.LEVEL_PROJECT_AUTHORIZED
    assert subject.code == subjects.CODE_OWNER_FORBIDDEN_ROLE


def test_owner_ceiling_needs_an_owner_row_to_apply(env):
    """owner **不是**该项目成员 ⇒ 没有天花板可施加（智能体的成员身份本身就是授权）。

    这是刻意的边界（不是遗漏）：天花板的前提是 owner 在该项目里表达过一个上限。owner
    不在项目里，智能体仍可能被项目管理员拉进来 —— 那时把它 403 掉，会把责任指向一个
    可能根本无权加自己进项目的人，且会让所有既有「只加智能体、不加 owner」的部署在
    升级当天全挂。
    """
    fx.bind_agent(AGENT, OWNER)
    fx.add_project(env, "prj-2")
    fx.add_member(env, AGENT, "developer", project_id="prj-2")

    subject = _check(_cred(), env, project_id="prj-2", action="task:claim")

    assert subject.verified is True
    assert subject.project_role == "developer"


def test_owner_ceiling_still_applies_when_the_agent_role_is_higher(env):
    """天花板是**上界**：owner 只是 reporter ⇒ 智能体的 developer 也被压到线下。"""
    fx.bind_agent(AGENT, OWNER)
    env.execute(
        "UPDATE project_members SET role = 'reporter' WHERE uid = ? AND project_id = ?",
        (OWNER, PRJ),
    )
    env.commit()

    subject = _check(_cred(), env, project_id=PRJ, action="task:claim")

    assert subject.failed_level == subjects.LEVEL_PROJECT_AUTHORIZED
    assert subject.code == subjects.CODE_OWNER_FORBIDDEN_ROLE


def test_legacy_unbound_key_skips_the_grant_level(env):
    """存量凭据（revision=0、账本里没有绑定）照旧放行：授权级**不评估**（不为它回填）。"""
    subject = _check(_cred(revision=0), env, project_id=PRJ, action="task:claim")

    assert subject.verified is True
    assert subject.legacy_unbound is True
    assert subjects.LEVEL_GRANT not in subject.evaluated_levels


def test_bootstrap_endpoint_skips_the_grant_level(env):
    """``check_ownership=False``（申请归属）也跳过授权级：还没绑定，谈不上授权。"""
    subject = _check(_cred(), env, check_ownership=False, project_id=PRJ, action="task:claim")

    assert subjects.LEVEL_OWNERSHIP not in subject.evaluated_levels
    assert subjects.LEVEL_GRANT not in subject.evaluated_levels
    assert subject.code != subjects.CODE_GRANT_MISSING


def test_call_without_action_skips_the_grant_level(env):
    fx.bind_agent(AGENT, OWNER)
    """没有 ``action`` 的调用（读自己的绑定等）不评估授权级 —— 没有「要授权的那件事」。"""
    subject = _check(_cred(), env)

    assert subject.verified is True
    assert subject.evaluated_levels == (
        subjects.LEVEL_AUTHENTICATED,
        subjects.LEVEL_ACCOUNT_ACTIVE,
        subjects.LEVEL_OWNERSHIP,
    )


@pytest.mark.parametrize("kind", ["human", "app"])
def test_non_agent_subjects_never_evaluate_the_grant_level(env, kind):
    """人类 / app 没有授权表：带 action 也**不评估**授权级（零回归）。"""
    uid = f"{kind}-grant-skip"
    fx.add_account(env, uid, kind=kind)
    fx.add_member(env, uid, "owner", project_id=PRJ)

    subject = _check(subjects.Credential(uid, key_label="k"), env, project_id=PRJ, action="task:dispatch")

    assert subject.verified is True
    assert subjects.LEVEL_GRANT not in subject.evaluated_levels


@pytest.mark.parametrize("kind", ["human", "app"])
def test_acting_as_on_a_non_agent_is_not_supported(env, kind):
    """``acting_as=owner`` 用在人类 / app 凭据上 ⇒ 400 一档的 ``acting_as_not_supported``。"""
    uid = f"{kind}-acting-as"
    fx.add_account(env, uid, kind=kind)

    subject = _check(subjects.Credential(uid, key_label="k", acting_as="owner"), env)

    assert subject.verified is False
    assert subject.code == subjects.CODE_ACTING_AS_NOT_SUPPORTED
    error = api_errors.from_subject_code(
        subject.code, level=subject.failed_level, project_id=subject.project_id
    )
    assert error.http_status == 400


def test_invalid_acting_as_value_falls_back_to_self_in_the_gate(env):
    fx.bind_agent(AGENT, OWNER)
    """非法取值**不进**判定链：``Credential`` 归一化成 ``self``（400 由接口层解析时抛）。"""
    subject = _check(
        subjects.Credential(AGENT, key_label="k", owner_uid=OWNER, authz_revision=1, acting_as="bogus"),
        env,
        project_id=PRJ,
        action="task:claim",
    )

    assert subject.verified is True
    assert subject.acting_as == "self"


def test_subject_exports_the_acting_dimension(env):
    """放行后的上下文带出 ``acting_as``（命令服务的审计与查询靠它）。"""
    fx.bind_agent(AGENT, OWNER, grants=("issue:read:owner",))
    subject = _check(_cred(acting_as="owner"), env, project_id=PRJ, action="issue:read")

    assert subject.to_dict()["acting_as"] == "owner"
    assert subject.evaluated_levels.index(subjects.LEVEL_GRANT) == 3


def test_grant_codes_have_a_single_source_of_truth():
    """``subjects`` / ``api.errors`` / ``grant_policy`` 三处一套码，状态码一处一张表。"""
    from shepherd.flow import commands as flow_commands
    from shepherd.flow import grant_policy

    assert subjects.GRANT_CODES == api_errors.GRANT_CODES == frozenset(
        {grant_policy.CODE_GRANT_MISSING, grant_policy.CODE_OWNER_FORBIDDEN_ROLE}
    )
    assert subjects.ACTING_AS_CODES == api_errors.ACTING_AS_CODES
    for code in sorted(subjects.GRANT_CODES):
        assert flow_commands.http_status_for(code) == 403
        assert api_errors.from_subject_code(code, level="grant").http_status == 403
    for code in sorted(subjects.ACTING_AS_CODES):
        assert flow_commands.http_status_for(code) == 400
        assert api_errors.from_subject_code(code, level="grant").http_status == 400
    assert (subjects.GRANT_CODES | subjects.ACTING_AS_CODES) <= api_errors.ENVELOPE_CODES


# ══════════════════════════════════════════════════════════════════════
#  #395 · 默认授权开关（``owner:delegate``）
# ══════════════════════════════════════════════════════════════════════
#
# 开关只回答「以 owner 身份行动时授权够不够」：身份声明 ``acting_as=owner`` 照样要带，
# 永不授予照样拒，项目角色 / owner 天花板照旧逐条判，``self`` 维度一个字节不变。

DELEGATE = ownership.OWNER_DELEGATE_SCOPE


def test_delegate_covers_every_owner_action_without_per_scope_grants(env):
    """开着开关 + 带 ``acting_as=owner`` ⇒ owner 可代做的动作逐条放行（无需 ``:owner`` 授权）。"""
    fx.bind_agent(AGENT, OWNER, grants=(DELEGATE,))
    for action in ("issue:read", "issue:comment", "task:claim", "delivery:submit", "task:dispatch"):
        subject = _check(_cred(acting_as="owner"), env, project_id=PRJ, action=action)
        assert subject.verified is True, (action, subject.code, subject.failed_level)
        assert subject.acting_as == "owner"
        assert subjects.LEVEL_GRANT in subject.evaluated_levels


def test_delegate_without_the_acting_as_header_does_not_help_self(env):
    """不带 ``X-Shepherd-Acting-As: owner`` ⇒ 开关不参与：``self`` 维度只看 self 授权。"""
    fx.bind_agent(AGENT, OWNER, grants=(DELEGATE,))

    subject = _check(_cred(), env, project_id=PRJ, action="task:claim")

    assert subject.verified is False
    assert subject.failed_level == subjects.LEVEL_GRANT
    assert subject.code == subjects.CODE_GRANT_MISSING
    assert subject.acting_as == "self"


def test_delegate_never_unlocks_the_never_grantable_actions(env):
    """永不授予（人类裁定类）动作：开关开得再大也照拒，且失败理由仍是「永不授予」。"""
    fx.bind_agent(AGENT, OWNER, grants=(DELEGATE,))

    subject = _check(_cred(acting_as="owner"), env, project_id=PRJ, action="issue:delete")

    assert subject.verified is False
    assert subject.failed_level == subjects.LEVEL_GRANT
    assert subject.code == subjects.CODE_GRANT_MISSING
    assert "永不授予" in (subject.failed.detail if subject.failed else "")


def test_delegate_does_not_bypass_the_owner_role_ceiling(env):
    """开关不越过项目档位：``acting_as=owner`` 时角色按 **owner** 算，owner 只是 reporter
    ⇒ ``task:dispatch``（要 maintainer）仍被项目级拒（``forbidden_role``，不是开关放行）。"""
    fx.bind_agent(AGENT, OWNER, grants=(DELEGATE,))
    env.execute(
        "UPDATE project_members SET role = 'reporter' WHERE uid = ? AND project_id = ?",
        (OWNER, PRJ),
    )
    env.commit()

    subject = _check(_cred(acting_as="owner"), env, project_id=PRJ, action="task:dispatch")

    assert subject.verified is False
    assert subject.failed_level == subjects.LEVEL_PROJECT_AUTHORIZED
    assert subject.code == subjects.CODE_FORBIDDEN_ROLE


def test_delegate_is_reported_in_the_grant_check_detail(env):
    """放行理由说得清是哪来的（诊断不撒谎：不是「有 :owner 授权」，而是默认覆盖）。"""
    fx.bind_agent(AGENT, OWNER, grants=(DELEGATE,))

    subject = _check(_cred(acting_as="owner"), env, project_id=PRJ, action="issue:read")

    grant_check = next(c for c in subject.checks if c.level == subjects.LEVEL_GRANT)
    assert grant_check.ok is True
    assert "owner:delegate" in grant_check.detail


def test_delegate_turned_off_returns_to_grant_missing(env):
    """关掉开关后立刻回到 ``grant_missing``（可撤销）：一关就失效，无需重启 / 清缓存。"""
    fx.bind_agent(AGENT, OWNER, grants=(DELEGATE,))
    assert _check(_cred(acting_as="owner"), env, project_id=PRJ, action="issue:read").verified

    fx.bind_agent(AGENT, OWNER, grants=())
    subject = _check(_cred(acting_as="owner"), env, project_id=PRJ, action="issue:read")

    assert subject.verified is False
    assert subject.failed_level == subjects.LEVEL_GRANT
    assert subject.code == subjects.CODE_GRANT_MISSING


def test_delegate_does_not_change_self_behaviour_at_all(env):
    """开着开关但用 ``self``：默认七项照旧、非默认照旧拒（``self`` 维度零变化）。"""
    fx.bind_agent(
        AGENT, OWNER, grants=tuple(ownership.DEFAULT_SELF_GRANTS) + (DELEGATE,)
    )

    ok = _check(_cred(), env, project_id=PRJ, action="issue:create")
    assert ok.verified is True
    assert ok.acting_as == "self"

    denied = _check(_cred(), env, project_id=PRJ, action="task:dispatch")
    assert denied.failed_level == subjects.LEVEL_GRANT
    assert denied.code == subjects.CODE_GRANT_MISSING
