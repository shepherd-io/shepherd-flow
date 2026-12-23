"""0.5.3 · #393 双向 ``acting_as``：人类所有者以自己 active 绑定的智能体身份行动。

契约见 ``docs/design/agent-ownership.md`` 与 ``docs/contracts/api-v1.yaml``
（共享 ``X-Shepherd-Acting-As`` header、错误码、只对人类凭据开放 ``agent:<uid>``）。

两层身份，永不变：

- **effective**（``uid``）= ``agent:<uid>`` 指名的智能体 —— 授权 / 角色 / 任务条件
  全按它判（六级 gate 照旧：归属 → 账号 → 授权 → 项目角色 → owner 天花板）；
- **actor**（真实操作者）= 人类凭据持有人 —— 审计账本 ``domain_events.actor_uid``
  只写它，payload 另带 ``effective_uid``。

本文件逐条对验收标准（不重复命令层已有用例，只验这一条新路径）：

1. human owner + ``agent:<自己 active agent>`` 能完成该 agent 名下 Task / 领取 Task；
   事件 ``actor_uid`` 是 human，payload 有 effective agent（``effective_uid``）。
2. 非 owner / 已撤销绑定 / 未知 target 一律 403 ``not_owner``；agent 用
   ``agent:<uid>``、human 用 ``owner`` 一律 400 ``acting_as_not_supported``。
3. effective agent 缺授权或项目角色不足时仍拒绝（owner 关系不绕过 ceiling）。
4. ``task_claims.uid`` 是 effective agent；``claim_identity=owner`` 下既有责任口径不变。
5. ``agent:<uid>`` 不做嵌套（effective 的 ``acting_as`` 恒 ``self``）。
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any

import pytest
from _api_world import World

from shepherd.api import errors
from shepherd.flow import grant_policy, subjects

PRJ = "prj-1"
STORY = "story-1"
PHASE = "phase-1"
TASK = "task-1"

#: 主体用真的 16 位 Crockford Base32（领域层 ``_uid()`` 校验形状）。
OWNER = "MASTER0000000001"
AGENT = "AGENTA0000000001"
OTHER_OWNER = "RANGER0000000001"
OTHER_AGENT = "AGENTB0000000001"
GHOST = "GHSTYA0000000001"

HEADER = "X-Shepherd-Acting-As"


# ── 夹具 ──────────────────────────────────────────────────────────────────


@pytest.fixture()
def world(tmp_path, monkeypatch):
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(tmp_path / "identity.db"))
    w = World(tmp_path)
    try:
        yield w
    finally:
        w.close()


def _seed(world: World, *, assignee: str = AGENT) -> None:
    """项目 + Issue(in_progress) + Phase + 一条 assignee=AGENT 的 Task。"""
    world.add_project(PRJ)
    world.add_story(STORY, PRJ, status="in_progress")
    world.add_phase(PHASE, STORY)
    world.add_task(TASK, phase_id=PHASE, story_id=STORY, status="in_progress", assignee=assignee)


def _owner_token(world: World, uid: str = OWNER) -> str:
    world.add_account(uid, kind="human")
    return world.mint(uid, kind="human", label=f"key-{uid}")


def _agent_token(world: World, uid: str = AGENT, *, owner: str = OWNER) -> str:
    """智能体自己的凭据（用于「agent 不能声明 agent:<uid>」的负例）。"""
    if world._conn.execute("SELECT 1 FROM accounts WHERE uid = ?", (uid,)).fetchone() is None:
        world.add_account(uid, kind="agent")
    if not _binding_row(uid):
        world.bind_agent(uid, owner)
    return world.mint(uid, kind="agent", label=f"key-{uid}")


def _call(
    world: World,
    method: str,
    target: str,
    *,
    token: str | None = None,
    body: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
):
    merged = dict(headers or {})
    if token is not None:
        merged["Authorization"] = f"Bearer {token}"
    payload = b"" if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
    if payload:
        merged["Content-Type"] = "application/json"
    return world.app.handle(method, target, merged, payload)


def _query(world: World, sql: str, params: tuple[Any, ...] = ()) -> list[sqlite3.Row]:
    conn = sqlite3.connect(world.db_path)
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute(sql, params).fetchall()
    finally:
        conn.close()


def _one(world: World, sql: str, params: tuple[Any, ...] = ()) -> sqlite3.Row:
    rows = _query(world, sql, params)
    assert rows, f"没有查到行：{sql} {params}"
    return rows[0]


def _binding_row(uid: str) -> tuple[Any, ...] | None:
    from shepherd.identity_store import get_identity_db_path

    conn = sqlite3.connect(get_identity_db_path())
    try:
        try:
            row = conn.execute(
                "SELECT * FROM agent_ownership WHERE agent_uid = ?", (uid,)
            ).fetchone()
        except sqlite3.OperationalError:
            return None
        return row
    finally:
        conn.close()


def _set_binding_status(uid: str, status: str) -> None:
    from shepherd.identity_store import get_identity_db_path

    conn = sqlite3.connect(get_identity_db_path())
    try:
        conn.execute(
            "UPDATE agent_ownership SET status = ? WHERE agent_uid = ?", (status, uid)
        )
        conn.commit()
    finally:
        conn.close()


def _acting(value: str) -> dict[str, str]:
    return {HEADER: value}


# ── 0. 解析器（``grant_policy.parse_acting_as`` 是全仓唯一解析点）──────────


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("", ("self", "")),
        ("   ", ("self", "")),
        ("self", ("self", "")),
        ("SELF", ("self", "")),
        ("owner", ("owner", "")),
        ("Owner", ("owner", "")),
        ("agent:UID-1", ("agent", "UID-1")),
        ("  AGENT:UID-1  ", ("agent", "UID-1")),
    ],
)
def test_parse_acting_as_shapes(raw: str, expected: tuple[str, str]) -> None:
    assert grant_policy.parse_acting_as(raw) == expected


@pytest.mark.parametrize(
    "raw",
    ["agent:", "agent:   ", "agent", "bogus", "agent:UID:owner", "agent:UID-1:owner", "owner:x"],
)
def test_parse_acting_as_rejects_malformed(raw: str) -> None:
    """形状错的取值一律 (\"\", \"\")（调用方按 `invalid_acting_as` 400）。"""
    assert grant_policy.parse_acting_as(raw) == ("", "")


def test_acting_as_values_does_not_gain_a_third_dimension() -> None:
    """``agent:<uid>`` 不是第三个授权维度：授权表仍只有 self / owner 两列。"""
    assert grant_policy.ACTING_AS_VALUES == ("self", "owner")
    assert grant_policy.ACTING_AS_AGENT_PREFIX == "agent:"
    assert "agent" not in grant_policy.ACTING_AS_VALUES


# ── 1. 正向：human owner 以 agent 身份完成 / 领取 ─────────────────────────


def test_owner_completes_agent_task_records_human_actor_and_effective_agent(world: World):
    """验收标准 1 + 4：Task 完成成功；审计 actor=human；payload 有 effective agent。"""
    _seed(world)
    token = _owner_token(world)
    world.bind_agent(AGENT, OWNER)
    world.add_member(AGENT, "developer", project_id=PRJ)

    response = _call(
        world,
        "POST",
        f"/v1/tasks/{TASK}/complete",
        token=token,
        body={"summary": "所有者以智能体身份完成"},
        headers={"Idempotency-Key": "idem-act-0001", **_acting(f"agent:{AGENT}")},
    )
    assert response.status == 200, response.payload
    assert response.payload["status"] == "resolved"

    task = _one(world, "SELECT * FROM flow_tasks WHERE id = ?", (TASK,))
    assert task["status"] == "resolved"

    event = _one(
        world,
        "SELECT * FROM domain_events WHERE action = 'task.resolved' AND resource_id = ?",
        (TASK,),
    )
    assert event["actor_uid"] == OWNER, "审计账本记真实操作者（human），不是 effective"
    payload = json.loads(event["payload_json"] or "{}")
    assert payload.get("effective_uid") == AGENT, payload


def test_owner_claims_agent_task_claim_uid_is_effective_agent(world: World):
    """验收标准 4：``task_claims.uid`` 写 effective agent；事件 actor 是 human。"""
    _seed(world, assignee="")
    token = _owner_token(world)
    world.bind_agent(AGENT, OWNER)
    world.add_member(AGENT, "developer", project_id=PRJ)

    response = _call(
        world,
        "POST",
        f"/v1/tasks/{TASK}/claims",
        token=token,
        body={"lease_seconds": 120},
        headers=_acting(f"agent:{AGENT}"),
    )
    assert response.status == 201, response.payload
    claim_id = response.payload["claim_id"]

    claim = _one(world, "SELECT * FROM task_claims WHERE claim_id = ?", (claim_id,))
    assert claim["uid"] == AGENT, "claim.uid 是 effective 身份（agent 之后自己的凭据仍可 start_run）"
    assert claim["on_behalf_uid"] == "", "agent 模式下 on_behalf 仍为空串（责任口径不变）"

    event = _one(
        world,
        "SELECT * FROM domain_events WHERE action = 'task.claimed' AND resource_id = ?",
        (TASK,),
    )
    assert event["actor_uid"] == OWNER, "领取事件 actor 记 human"
    payload = json.loads(event["payload_json"] or "{}")
    assert payload.get("claim_id") == claim_id
    assert payload.get("effective_uid") == AGENT, payload


def test_owner_can_start_issue_as_agent_and_event_records_human(world: World):
    """Issue 状态推进（lifecycle.start_issue）同样按 effective 判、按 actor 记。"""
    world.add_project(PRJ)
    world.add_story(STORY, PRJ, status="open")
    token = _owner_token(world)
    world.bind_agent(AGENT, OWNER)
    # start 走 ``issue:update_status``（maintainer 档）或经办人条件通道；
    # 本例把 agent 设为 maintainer，验的是「按 effective 判角色」这条线。
    world.add_member(AGENT, "maintainer", project_id=PRJ)

    response = _call(
        world,
        "POST",
        f"/v1/issues/{STORY}/transitions/start",
        token=token,
        body={},
        headers=_acting(f"agent:{AGENT}"),
    )
    assert response.status == 200, response.payload
    issue = _one(world, "SELECT * FROM issues WHERE id = ?", (STORY,))
    assert issue["status"] == "in_progress"

    events = _query(
        world,
        "SELECT * FROM domain_events WHERE action IN ('issue.started', 'issue_started')"
        " AND resource_id = ?",
        (STORY,),
    )
    assert events, "应当有 issue 开始执行的事件"
    event = events[-1]
    assert event["actor_uid"] == OWNER
    payload = json.loads(event["payload_json"] or "{}")
    assert payload.get("effective_uid") == AGENT, payload


def test_without_header_human_owner_is_still_judged_as_self(world: World):
    """不带 header ⇒ 照旧按人类本人判：既不是 assignee 也不行 ``task:update_status``
    ⇒ 403 ``forbidden_role``（这是「必须显式声明」的正面证据：代理不是默认行为）。"""
    _seed(world)
    token = _owner_token(world)
    world.bind_agent(AGENT, OWNER)
    world.add_member(AGENT, "developer", project_id=PRJ)
    # 人类本人以 reporter 身份进项目（有项目成员行 ⇒ 过了项目授权，但没有
    # task:update_status 的档位）⇒ 证「不带 header 不享有智能体的权限」。
    world.add_member(OWNER, "reporter", project_id=PRJ)

    response = _call(
        world,
        "POST",
        f"/v1/tasks/{TASK}/complete",
        token=token,
        body={"summary": "不带 header"},
        headers={"Idempotency-Key": "idem-act-0010"},
    )
    assert response.status == 403, response.payload
    assert response.payload["code"] == errors.CODE_FORBIDDEN_ROLE

    task = _one(world, "SELECT * FROM flow_tasks WHERE id = ?", (TASK,))
    assert task["status"] == "in_progress"


# ── 2. 负向：目标不可用一律 403 not_owner ─────────────────────────────────


def test_non_owner_target_is_403_not_owner(world: World):
    _seed(world)
    token = _owner_token(world, OTHER_OWNER)
    world.bind_agent(AGENT, OWNER)
    world.add_member(AGENT, "developer", project_id=PRJ)

    response = _call(
        world,
        "POST",
        f"/v1/tasks/{TASK}/complete",
        token=token,
        body={"summary": "越权"},
        headers={"Idempotency-Key": "idem-act-0002", **_acting(f"agent:{AGENT}")},
    )
    assert response.status == 403, response.payload
    assert response.payload["code"] == errors.CODE_NOT_OWNER
    assert response.payload["details"]["reason"] == errors.CODE_NOT_OWNER

    task = _one(world, "SELECT * FROM flow_tasks WHERE id = ?", (TASK,))
    assert task["status"] == "in_progress", "被拒的请求不得改库"


def test_revoked_binding_target_is_403_not_owner(world: World):
    _seed(world)
    token = _owner_token(world)
    world.bind_agent(AGENT, OWNER)
    world.add_member(AGENT, "developer", project_id=PRJ)
    _set_binding_status(AGENT, "revoked")

    response = _call(
        world,
        "POST",
        f"/v1/tasks/{TASK}/complete",
        token=token,
        body={"summary": "撤销后"},
        headers={"Idempotency-Key": "idem-act-0003", **_acting(f"agent:{AGENT}")},
    )
    assert response.status == 403, response.payload
    assert response.payload["code"] == errors.CODE_NOT_OWNER


def test_disabled_target_account_fails_closed_like_any_agent_credential(world: World):
    """目标账号停用 ⇒ 与所有智能体凭据同一个账号错误（不另造一套错误码）。"""
    _seed(world)
    token = _owner_token(world)
    world.bind_agent(AGENT, OWNER)
    world.add_member(AGENT, "developer", project_id=PRJ)
    world.add_account(AGENT, kind="agent", status="disabled")

    response = _call(
        world,
        "POST",
        f"/v1/tasks/{TASK}/complete",
        token=token,
        body={"summary": "账号停用"},
        headers={"Idempotency-Key": "idem-act-0011", **_acting(f"agent:{AGENT}")},
    )
    assert response.status == 401, response.payload
    assert response.payload["code"] == "account_disabled", response.payload
    task = _one(world, "SELECT * FROM flow_tasks WHERE id = ?", (TASK,))
    assert task["status"] == "in_progress", "被拒的请求不得改库"


@pytest.mark.parametrize("target", [GHOST, OTHER_AGENT, OWNER])
def test_unknown_or_non_agent_or_human_target_is_403_not_owner(world: World, target: str):
    """未知 uid / 别人的智能体 / 人类账号（含自己）都不行 —— 同一个码，不区分。"""
    _seed(world)
    token = _owner_token(world)
    world.bind_agent(AGENT, OWNER)
    world.bind_agent(OTHER_AGENT, OTHER_OWNER)
    world.add_member(AGENT, "developer", project_id=PRJ)

    response = _call(
        world,
        "POST",
        f"/v1/tasks/{TASK}/complete",
        token=token,
        body={"summary": "不行"},
        headers={"Idempotency-Key": "idem-act-0004", **_acting(f"agent:{target}")},
    )
    assert response.status == 403, response.payload
    assert response.payload["code"] == errors.CODE_NOT_OWNER
    assert target not in json.dumps(response.payload, ensure_ascii=False), (
        "不得回显目标 uid（不把「某个 uid 归不归你」变成可探测查询）"
    )


def test_agent_credential_cannot_declare_agent_acting_as(world: World):
    """验收标准 2：不做 agent → agent ⇒ 400 ``acting_as_not_supported``。"""
    _seed(world)
    world.bind_agent(OTHER_AGENT, OWNER)
    token = _agent_token(world, AGENT, owner=OWNER)
    world.add_member(AGENT, "developer", project_id=PRJ)

    response = _call(
        world,
        "POST",
        f"/v1/tasks/{TASK}/complete",
        token=token,
        body={"summary": "agent 声明 agent"},
        headers={"Idempotency-Key": "idem-act-0005", **_acting(f"agent:{OTHER_AGENT}")},
    )
    assert response.status == 400, response.payload
    assert response.payload["code"] == errors.CODE_ACTING_AS_NOT_SUPPORTED
    assert response.payload["details"]["kind"] == "agent"


def test_human_credential_with_owner_dimension_is_still_400(world: World):
    """既有行为零回归：人类带 ``owner`` 仍是 400 ``acting_as_not_supported``。"""
    _seed(world)
    token = _owner_token(world)
    world.bind_agent(AGENT, OWNER)
    world.add_member(AGENT, "developer", project_id=PRJ)

    response = _call(
        world,
        "POST",
        f"/v1/tasks/{TASK}/complete",
        token=token,
        body={"summary": "人类声明 owner"},
        headers={"Idempotency-Key": "idem-act-0006", **_acting("owner")},
    )
    assert response.status == 400, response.payload
    assert response.payload["code"] == errors.CODE_ACTING_AS_NOT_SUPPORTED
    assert response.payload["details"]["kind"] == "human"


@pytest.mark.parametrize("value", ["bogus", "agent:", "agent:UID:owner", "owner:x"])
def test_malformed_acting_as_value_is_400_invalid(world: World, value: str):
    _seed(world)
    token = _owner_token(world)
    response = _call(
        world,
        "GET",
        "/v1/projects",
        token=token,
        headers=_acting(value),
    )
    assert response.status == 400, response.payload
    assert response.payload["code"] == errors.CODE_INVALID_ACTING_AS


# ── 3. effective 仍是天花板：owner 关系不绕过 agent 的授权 / 角色 ──────────


def test_owner_does_not_bypass_agent_project_role(world: World):
    """验收标准 3：effective agent 不是项目成员 ⇒ 与它自己的凭据同一档拒绝。"""
    _seed(world)
    token = _owner_token(world)
    world.bind_agent(AGENT, OWNER)
    # 授权铺平（否则先撞 grant_missing，验不到项目角色这一层）；但**不给**项目成员行。
    world.grant_scopes_for_role = False
    world._top_up_grants(AGENT, "")
    world.add_member(OWNER, "owner", project_id=PRJ)  # 人类自己是 owner，但 agent 不是成员

    response = _call(
        world,
        "POST",
        f"/v1/tasks/{TASK}/complete",
        token=token,
        body={"summary": "团队外"},
        headers={"Idempotency-Key": "idem-act-0007", **_acting(f"agent:{AGENT}")},
    )
    assert response.status == 404, response.payload
    assert response.payload["code"] == errors.CODE_PROJECT_NOT_FOUND


def test_owner_does_not_bypass_agent_grant_ceiling(world: World):
    """effective agent 有项目角色但**零授权** ⇒ ``grant_missing``（不是放行）。"""
    _seed(world)
    token = _owner_token(world)
    world.bind_agent(AGENT, OWNER, grants=())
    world.grant_scopes_for_role = False
    world.add_member(AGENT, "developer", project_id=PRJ)

    response = _call(
        world,
        "POST",
        f"/v1/tasks/{TASK}/complete",
        token=token,
        body={"summary": "无授权"},
        headers={"Idempotency-Key": "idem-act-0008", **_acting(f"agent:{AGENT}")},
    )
    assert response.status == 403, response.payload
    assert response.payload["code"] == errors.CODE_GRANT_MISSING


def test_agent_never_granted_action_is_refused_when_acting_as(world: World):
    """以 effective agent 身份做「永不授予」的动作（管归属）仍被拒；切回 self 才行。"""
    _seed(world)
    token = _owner_token(world)
    world.bind_agent(AGENT, OWNER)
    world.add_member(AGENT, "owner", project_id=PRJ)
    target = f"/v1/agents/{AGENT}/ownership"

    as_agent = _call(world, "DELETE", target, token=token, body={}, headers=_acting(f"agent:{AGENT}"))
    assert as_agent.status == 403, as_agent.payload
    assert as_agent.payload["code"] == errors.CODE_FORBIDDEN
    assert as_agent.payload["details"]["reason"] == "kind_not_human", (
        "拒绝依据是 effective 身份是智能体（不是 human），与它自己的凭据同一道门"
    )

    as_self = _call(world, "DELETE", target, token=token, body={})
    assert as_self.status == 200, as_self.payload
    assert as_self.payload["status"] == "revoked"

    after_revoke = _call(world, "DELETE", target, token=token, body={}, headers=_acting(f"agent:{AGENT}"))
    assert after_revoke.status == 403, after_revoke.payload
    assert after_revoke.payload["code"] == errors.CODE_NOT_OWNER


def test_no_nesting_effective_acting_as_is_always_self(world: World):
    """``agent:<uid>`` 的 effective 身份固定 ``acting_as=self``（无 owner 叠加）。"""
    _seed(world)
    token = _owner_token(world)
    world.bind_agent(AGENT, OWNER)
    world.add_member(AGENT, "developer", project_id=PRJ)

    from shepherd.api import app as app_module

    captured: list[Any] = []
    real_credential_of = app_module._credential_of

    def _spy(who):
        credential = real_credential_of(who)
        captured.append(credential)
        return credential

    app_module._credential_of = _spy
    try:
        response = _call(
            world,
            "POST",
            f"/v1/tasks/{TASK}/complete",
            token=token,
            body={"summary": "查凭据形状"},
            headers={"Idempotency-Key": "idem-act-0009", **_acting(f"agent:{AGENT}")},
        )
    finally:
        app_module._credential_of = real_credential_of

    assert response.status == 200, response.payload
    assert captured, "命令层应当收到凭据"
    credential = captured[-1]
    assert credential.uid == AGENT, "effective uid 是目标智能体"
    assert credential.acting_as == grant_policy.ACTING_AS_SELF, "不做嵌套"
    assert credential.actor_uid == OWNER, "actor_uid 记真实操作者"
    assert credential.normalized_actor_uid == OWNER


def test_subject_audit_uid_and_delegated_flags() -> None:
    plain = subjects.Subject(uid=AGENT, kind="agent")
    assert plain.actor_uid == ""
    assert plain.audit_uid == AGENT
    assert plain.delegated is False

    delegated = subjects.Subject(uid=AGENT, kind="agent", actor_uid=OWNER)
    assert delegated.audit_uid == OWNER, "审计账本记真实操作者"
    assert delegated.delegated is True
    assert delegated.to_dict()["actor_uid"] == OWNER


def test_derive_agent_credential_is_fail_closed(world: World):
    """派生凭据的核验：未绑定 / 非 owner / 非 agent / 撤销 ⇒ 一律 None。"""
    world.add_account(OWNER, kind="human")
    world.bind_agent(AGENT, OWNER)

    derived = subjects.derive_agent_credential(None, actor_uid=OWNER, agent_uid=AGENT)
    assert derived is not None
    assert derived.uid == AGENT
    assert derived.owner_uid == OWNER
    assert derived.acting_as == grant_policy.ACTING_AS_SELF
    assert derived.actor_uid == OWNER
    assert derived.normalized_actor_uid == OWNER

    assert subjects.derive_agent_credential(None, actor_uid=OTHER_OWNER, agent_uid=AGENT) is None
    assert subjects.derive_agent_credential(None, actor_uid=OWNER, agent_uid=GHOST) is None
    assert subjects.derive_agent_credential(None, actor_uid=OWNER, agent_uid=OWNER) is None
    assert subjects.derive_agent_credential(None, actor_uid="", agent_uid=AGENT) is None
