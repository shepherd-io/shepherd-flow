"""项目级 claim 身份策略（0.5.1 · #378 · 设计 D3）测试。

真源：``docs/design/api-and-state-integrity.md`` §6.4、``docs/design/agent-ownership.md`` §十二、``docs/contracts/api-v1.yaml``。

覆盖判据（逐条）：

1. 默认 ``agent`` 模式行为逐字不变（claim.uid / assignee / first_owner 都是智能体 uid，
   ``on_behalf_uid`` 为空串）；
2. ``owner`` 模式：智能体代领 owner-assigned 任务成功 —— ``claim.uid`` 仍是智能体凭据 uid、
   ``on_behalf_uid`` = owner、``flow_tasks.assignee`` 与 ``issues.first_owner_uid`` 写 owner、
   事件 ``task.claimed.on_behalf`` 已有 owner；``start_run`` gate 3 仍只认 ``claim.uid``；
3. 同 owner 任意 active 绑定智能体都可代领 / 代完成（D3）：sibling 可 claim 另一个
   owner-assigned 任务，也可直接 complete 同 owner 的 in_progress 任务；
4. fail closed：legacy / 未绑定 / owner 不一致在 owner 模式被拒（``owner_unknown`` /
   ``agent_not_bound`` / ``not_task_responsible``）；legacy 也不能代完成；
5. ``agent`` 模式不能按 owner 代领 / 代完成（同 owner 也不行）;
6. PATCH task-settings：maintainer 写 ``claim_identity``、非法值 400、事件复用
   ``project.task_settings_changed``、同值 no-op、developer 403、项目读面暴露；
   切换不改写存量 Task 的 assignee，``owner -> agent`` 后 owner-assigned 任务在 agent
   模式下需改派或切回 owner；
7. 读面：``GET /v1/tasks/{taskId}/execution`` 的 claim 投影带 ``on_behalf_uid``；
8. 迁移 060：列存在 + 老库 ``ensure_schema`` 自愈同构（DROP COLUMN 后补回、默认 agent / 空串）。

定向测试：只跑本文件。
"""

from __future__ import annotations

import itertools
import json
import sqlite3
import time
from typing import Any

import pytest
from _api_world import World

PRJ = "prj-1"
STORY = "story-1"
PHASE = "phase-1"
TASK = "task-1"
TASK2 = "task-2"
TASK3 = "task-3"

OWNER = "human-owner"
OTHER_OWNER = "human-other"
AGENT_A = "uid-agent-a"
AGENT_B = "uid-agent-b"
AGENT_C = "uid-agent-c"  # 另一个 owner 下的智能体
LEGACY = "uid-legacy"
UNBOUND = "uid-unbound"

_KEYS = itertools.count(1)


@pytest.fixture()
def world(tmp_path, monkeypatch):
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(tmp_path / "absent-identity.db"))
    w = World(tmp_path)
    try:
        yield w
    finally:
        w.close()


# ── 造数 / 请求 / 读库 ────────────────────────────────────────────────────


def _seed(world: World, *, claim_identity: str = "agent") -> None:
    world.add_project(PRJ)
    world._conn.execute(
        "UPDATE projects SET claim_identity = ?, auto_resolve_on_last_task = 0 WHERE id = ?",
        (claim_identity, PRJ),
    )
    world._conn.commit()
    world.add_story(STORY, PRJ, status="in_progress")
    world.add_phase(PHASE, STORY)


def _agent_token(
    world: World,
    uid: str,
    *,
    owner: str = OWNER,
    role: str = "developer",
) -> str:
    world.bind_agent(uid, owner)
    token = world.mint(uid, label=uid)
    world.add_account(uid, owner_uid=owner)
    world.add_member(uid, role, project_id=PRJ)
    return token


def _legacy_token(world: World, uid: str, *, owner: str = OWNER) -> str:
    """存量凭据：有 owner 自述 + revision=0、账本里没有 active 绑定。"""
    world.bind_agent(uid, owner)
    token = world.mint(uid, label=uid, legacy_revision_zero=True)
    world.add_account(uid, owner_uid=owner)
    world.add_member(uid, "developer", project_id=PRJ)
    world.drop_binding(uid)
    return token


def _unbound_token(world: World, uid: str, *, owner: str = OWNER) -> str:
    """曾经绑定（revision=1）但绑定被删 ⇒ 无绑定且非 legacy。"""
    token = _agent_token(world, uid, owner=owner)
    world.drop_binding(uid)
    return token


def _call(
    world: World,
    method: str,
    target: str,
    *,
    token: str | None = None,
    body: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    content_type: str = "application/json",
):
    merged = dict(headers or {})
    if token is not None:
        merged["Authorization"] = f"Bearer {token}"
    payload = b"" if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
    if payload and content_type:
        merged["Content-Type"] = content_type
    return world.app.handle(method, target, merged, payload)


def _claim(world: World, token: str, *, task_id: str = TASK, lease: int = 120):
    return _call(
        world,
        "POST",
        f"/v1/tasks/{task_id}/claims",
        token=token,
        body={"lease_seconds": lease},
        headers={"Idempotency-Key": f"idem-claim-{next(_KEYS)}"},
    )


def _complete(world: World, token: str, *, task_id: str = TASK, summary: str = "完成"):
    return _call(
        world,
        "POST",
        f"/v1/tasks/{task_id}/complete",
        token=token,
        body={"summary": summary},
        headers={"Idempotency-Key": f"idem-complete-{next(_KEYS)}"},
    )


def _start_run(world: World, token: str, *, claim_id: str, fence: int):
    return _call(
        world,
        "POST",
        f"/v1/claims/{claim_id}/runs",
        token=token,
        body={"fence": fence, "branch": "task/demo/r-run-1"},
        headers={"Idempotency-Key": f"idem-run-{next(_KEYS)}"},
    )


def _patch_settings(
    world: World, token: str, body: dict[str, Any], *, key: str | None = None
):
    return _call(
        world,
        "PATCH",
        f"/v1/projects/{PRJ}/task-settings",
        token=token,
        body=body,
        headers={"Idempotency-Key": key or f"idem-ts-{next(_KEYS)}"},
    )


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


def _count(world: World, sql: str, params: tuple[Any, ...] = ()) -> int:
    return int(_query(world, sql, params)[0][0])


def _events(world: World, action: str) -> list[sqlite3.Row]:
    return _query(
        world,
        "SELECT actor_uid, on_behalf, resource_type, resource_id, payload_json"
        " FROM domain_events WHERE action = ? ORDER BY id",
        (action,),
    )


# ── ① agent 默认模式：旧行为逐字不变 ─────────────────────────────────────


def test_agent_mode_default_claim_is_unchanged(world: World):
    _seed(world, claim_identity="agent")
    world.add_task(TASK, phase_id=PHASE, story_id=STORY)
    token = _agent_token(world, AGENT_A)

    response = _claim(world, token)
    assert response.status == 201, response.payload
    body = response.payload
    assert body["on_behalf_uid"] == ""

    claim = _one(world, "SELECT uid, on_behalf_uid, state FROM task_claims")
    assert claim["uid"] == AGENT_A
    assert claim["on_behalf_uid"] == ""

    task = _one(world, "SELECT status, assignee FROM flow_tasks WHERE id = ?", (TASK,))
    assert task["status"] == "in_progress"
    assert task["assignee"] == AGENT_A

    issue = _one(world, "SELECT first_owner_uid, assignee, assigner_uid FROM issues WHERE id = ?", (STORY,))
    assert issue["first_owner_uid"] == AGENT_A
    # 无经办人时首次 claim 自动补 assignee（与既有 First Owner 投影同口径）
    assert issue["assignee"] == AGENT_A
    assert issue["assigner_uid"] == AGENT_A

    # 读面：Task execution claim 投影带 on_behalf_uid（空串）
    detail = world.get(f"/v1/tasks/{TASK}/execution", token=token)
    assert detail.status == 200, detail.payload
    assert detail.payload["claim"]["holder_uid"] == AGENT_A
    assert detail.payload["claim"]["on_behalf_uid"] == ""


# ── ② owner 模式：代领 / 读面 / start_run ─────────────────────────────────


def test_owner_mode_agent_claims_on_behalf_of_owner(world: World):
    _seed(world, claim_identity="owner")
    world.add_task(TASK, phase_id=PHASE, story_id=STORY, assignee=OWNER)
    # 让 Issue 无经办人，验证 first_owner 自动指派也写 owner
    world._conn.execute(
        "UPDATE issues SET assignee = '', first_owner_uid = '', first_owner_at_ms = 0"
        " WHERE id = ?",
        (STORY,),
    )
    world._conn.commit()
    token = _agent_token(world, AGENT_A)

    response = _claim(world, token)
    assert response.status == 201, response.payload
    body = response.payload
    assert body["on_behalf_uid"] == OWNER
    claim_id = body["claim_id"]
    fence = body["fence"]

    claim = _one(world, "SELECT uid, on_behalf_uid, fence FROM task_claims")
    assert claim["uid"] == AGENT_A  # 租约 / fence / 接管身份仍是智能体凭据 uid
    assert claim["on_behalf_uid"] == OWNER
    assert int(claim["fence"]) == fence

    task = _one(world, "SELECT status, assignee FROM flow_tasks WHERE id = ?", (TASK,))
    assert task["status"] == "in_progress"
    assert task["assignee"] == OWNER  # 看板显示人

    issue = _one(world, "SELECT first_owner_uid, assignee, assigner_uid FROM issues WHERE id = ?", (STORY,))
    assert issue["first_owner_uid"] == OWNER
    assert issue["assignee"] == OWNER
    assert issue["assigner_uid"] == OWNER

    claimed = _events(world, "task.claimed")
    assert len(claimed) == 1
    assert claimed[0]["actor_uid"] == AGENT_A
    assert claimed[0]["on_behalf"] == OWNER  # 事件 on_behalf 已有 owner，不新增字段

    first = _events(world, "issue.first_owner_set")
    assert len(first) == 1
    assert json.loads(first[0]["payload_json"])["first_owner_uid"] == OWNER
    assigned = _events(world, "issue.assigned")
    assert len(assigned) == 1
    assert json.loads(assigned[0]["payload_json"])["to_uid"] == OWNER

    # 读面：claim 投影 on_behalf_uid = owner，holder 仍是智能体
    detail = world.get(f"/v1/tasks/{TASK}/execution", token=token)
    assert detail.status == 200, detail.payload
    assert detail.payload["claim"]["holder_uid"] == AGENT_A
    assert detail.payload["claim"]["on_behalf_uid"] == OWNER

    # start_run gate 3：仍是 claim.uid（领取者本人）
    own_run = _start_run(world, token, claim_id=claim_id, fence=fence)
    assert own_run.status == 201, own_run.payload


def test_owner_mode_start_run_still_requires_claim_holder_uid(world: World):
    _seed(world, claim_identity="owner")
    world.add_task(TASK, phase_id=PHASE, story_id=STORY, assignee=OWNER)
    token_a = _agent_token(world, AGENT_A)
    token_b = _agent_token(world, AGENT_B)

    claimed = _claim(world, token_a)
    assert claimed.status == 201, claimed.payload

    # 同 owner 的 sibling 拿着别人的 claim_id/fence ⇒ gate 3 仍按 claim.uid 拒
    denied = _start_run(
        world, token_b, claim_id=claimed.payload["claim_id"], fence=claimed.payload["fence"]
    )
    assert denied.status == 403, denied.payload
    assert denied.payload["code"] == "not_task_responsible"
    assert _count(world, "SELECT COUNT(*) FROM runs") == 0


# ── ③ D3：同一 owner 任意 active 智能体可 claim / complete ────────────────


def test_owner_mode_same_owner_sibling_can_claim_another_task(world: World):
    _seed(world, claim_identity="owner")
    world.add_task(TASK, phase_id=PHASE, story_id=STORY, assignee=OWNER, sequence=1)
    world.add_task(TASK2, phase_id=PHASE, story_id=STORY, assignee=OWNER, sequence=2)
    token_a = _agent_token(world, AGENT_A)
    token_b = _agent_token(world, AGENT_B)

    assert _claim(world, token_a, task_id=TASK).status == 201
    second = _claim(world, token_b, task_id=TASK2)
    assert second.status == 201, second.payload
    assert second.payload["on_behalf_uid"] == OWNER

    row = _one(
        world, "SELECT uid, on_behalf_uid FROM task_claims WHERE task_id = ?", (TASK2,)
    )
    assert row["uid"] == AGENT_B
    assert row["on_behalf_uid"] == OWNER


def test_owner_mode_same_owner_sibling_can_complete(world: World):
    _seed(world, claim_identity="owner")
    world.add_task(TASK, phase_id=PHASE, story_id=STORY, assignee=OWNER)
    token_a = _agent_token(world, AGENT_A)
    token_b = _agent_token(world, AGENT_B)

    claimed = _claim(world, token_a)
    assert claimed.status == 201, claimed.payload

    # A 领取后 assignee = owner；同 owner 的 B 直接 complete 也通过（D3 不限制单智能体）
    done = _complete(world, token_b)
    assert done.status == 200, done.payload
    task = _one(world, "SELECT status FROM flow_tasks WHERE id = ?", (TASK,))
    assert task["status"] == "resolved"

    # 同时保留 assignee == own.uid 通道：另一任务 assignee=A，A 自己完成
    world.add_task(TASK2, phase_id=PHASE, story_id=STORY, assignee=AGENT_A, sequence=2)
    own = _complete(world, token_a, task_id=TASK2)
    assert own.status == 200, own.payload


# ── ④ fail closed：legacy / 未绑定 / owner 不一致 ─────────────────────────


def test_owner_mode_legacy_and_unbound_agents_fail_closed(world: World):
    _seed(world, claim_identity="owner")
    world.add_task(TASK, phase_id=PHASE, story_id=STORY, assignee=OWNER)
    legacy = _legacy_token(world, LEGACY)
    unbound = _unbound_token(world, UNBOUND)

    denied_legacy = _claim(world, legacy)
    assert denied_legacy.status == 403, denied_legacy.payload
    assert denied_legacy.payload["code"] == "owner_unknown"
    assert _count(world, "SELECT COUNT(*) FROM task_claims") == 0
    task = _one(world, "SELECT status, assignee, revision FROM flow_tasks WHERE id = ?", (TASK,))
    assert task["status"] == "open" and task["assignee"] == OWNER and int(task["revision"]) == 0

    denied_unbound = _claim(world, unbound)
    assert denied_unbound.status == 403, denied_unbound.payload
    assert denied_unbound.payload["code"] == "agent_not_bound"
    assert _count(world, "SELECT COUNT(*) FROM task_claims") == 0


def test_owner_mode_other_owner_agent_cannot_claim_or_complete_owner_task(world: World):
    _seed(world, claim_identity="owner")
    world.add_task(TASK, phase_id=PHASE, story_id=STORY, assignee=OWNER, status="in_progress")
    other = _agent_token(world, AGENT_C, owner=OTHER_OWNER)

    denied_claim = _claim(world, other)
    assert denied_claim.status == 403, denied_claim.payload
    assert denied_claim.payload["code"] == "not_task_responsible"
    assert _count(world, "SELECT COUNT(*) FROM task_claims") == 0

    denied_complete = _complete(world, other)
    assert denied_complete.status == 403, denied_complete.payload
    assert denied_complete.payload["code"] == "forbidden_role"


def test_owner_mode_legacy_cannot_complete_owner_assigned_task(world: World):
    _seed(world, claim_identity="owner")
    world.add_task(TASK, phase_id=PHASE, story_id=STORY, assignee=OWNER, status="in_progress")
    legacy = _legacy_token(world, LEGACY)

    denied = _complete(world, legacy)
    assert denied.status == 403, denied.payload
    assert denied.payload["code"] == "forbidden_role"
    task = _one(world, "SELECT status FROM flow_tasks WHERE id = ?", (TASK,))
    assert task["status"] == "in_progress"


# ── ⑤ agent 模式不能按 owner 代领 / 代完成 ────────────────────────────────


def test_agent_mode_owner_assigned_task_cannot_be_claimed_or_completed_by_agent(world: World):
    _seed(world, claim_identity="agent")
    world.add_task(TASK, phase_id=PHASE, story_id=STORY, assignee=OWNER, status="in_progress")
    token_a = _agent_token(world, AGENT_A)
    token_b = _agent_token(world, AGENT_B)

    denied_claim = _claim(world, token_a)
    assert denied_claim.status == 403, denied_claim.payload
    assert denied_claim.payload["code"] == "not_task_responsible"

    for token in (token_a, token_b):
        denied_complete = _complete(world, token)
        assert denied_complete.status == 403, denied_complete.payload
        assert denied_complete.payload["code"] == "forbidden_role"


# ── ⑥ PATCH task-settings：写入口 / 事件 / 权限 / 校验 / 读面 / 切换 ──────


def test_patch_claim_identity_roundtrip_event_and_read_surface(world: World):
    _seed(world, claim_identity="agent")
    maint = _agent_token(world, "uid-maint", owner=OWNER, role="maintainer")
    dev = _agent_token(world, AGENT_A, owner=OWNER, role="developer")

    # 默认读面 agent
    listed = world.get("/v1/projects", token=maint)
    assert listed.status == 200, listed.payload
    assert listed.payload["items"][0]["claim_identity"] == "agent"

    patched = _patch_settings(world, maint, {"claim_identity": "owner"})
    assert patched.status == 200, patched.payload
    assert patched.payload["claim_identity"] == "owner"
    assert patched.payload["changed"] is True
    row = _one(world, "SELECT claim_identity FROM projects WHERE id = ?", (PRJ,))
    assert row["claim_identity"] == "owner"

    events = _events(world, "project.task_settings_changed")
    assert len(events) == 1
    payload = json.loads(events[0]["payload_json"])
    assert payload["from"] == {"claim_identity": "agent"}
    assert payload["to"] == {"claim_identity": "owner"}
    assert events[0]["actor_uid"] == "uid-maint"

    listed = world.get("/v1/projects", token=maint)
    assert listed.payload["items"][0]["claim_identity"] == "owner"

    # 同值 no-op：200 changed=false、不写事件
    same = _patch_settings(world, maint, {"claim_identity": "owner"})
    assert same.status == 200, same.payload
    assert same.payload["changed"] is False
    assert len(_events(world, "project.task_settings_changed")) == 1

    # 非法值 400
    bad = _patch_settings(world, maint, {"claim_identity": "robot"})
    assert bad.status == 400, bad.payload
    assert bad.payload["details"]["reason"] == "invalid_task_settings"
    assert _one(world, "SELECT claim_identity FROM projects WHERE id = ?", (PRJ,))["claim_identity"] == "owner"

    # developer 403（maintainer 级 project:update）
    denied = _patch_settings(world, dev, {"claim_identity": "agent"})
    assert denied.status == 403, denied.payload
    assert denied.payload["code"] == "forbidden_role"

    # 切回 agent；不改写存量 Task 的 assignee
    back = _patch_settings(world, maint, {"claim_identity": "agent"})
    assert back.status == 200, back.payload
    assert back.payload["claim_identity"] == "agent"
    assert back.payload["changed"] is True
    assert len(_events(world, "project.task_settings_changed")) == 2


def test_switch_owner_to_agent_leaves_existing_assignee_and_blocks_agent_claim(world: World):
    _seed(world, claim_identity="owner")
    world.add_task(TASK, phase_id=PHASE, story_id=STORY, assignee=OWNER)
    maint = _agent_token(world, "uid-maint", owner=OWNER, role="maintainer")
    token_a = _agent_token(world, AGENT_A)

    # owner 模式领取：assignee 写成 owner
    hired = _claim(world, token_a)
    assert hired.status == 201, hired.payload
    assert _one(world, "SELECT assignee FROM flow_tasks WHERE id = ?", (TASK,))["assignee"] == OWNER

    # 释放任务（release 后仍保留 owner 责任语义；assignee 行不被改写为 agent）
    released = _call(
        world,
        "DELETE",
        f"/v1/claims/{hired.payload['claim_id']}",
        token=token_a,
        body={"reason": "released"},
        headers={"Idempotency-Key": f"idem-release-{next(_KEYS)}"},
    )
    assert released.status == 200, released.payload
    assert _one(world, "SELECT status FROM flow_tasks WHERE id = ?", (TASK,))["status"] == "open"

    # 切回 agent 模式：存量 Task 的 assignee 仍是 owner，智能体不能领取
    patched = _patch_settings(world, maint, {"claim_identity": "agent"})
    assert patched.status == 200, patched.payload
    assert _one(world, "SELECT assignee FROM flow_tasks WHERE id = ?", (TASK,))["assignee"] == OWNER

    denied = _claim(world, token_a)
    assert denied.status == 403, denied.payload
    assert denied.payload["code"] == "not_task_responsible"

    # 切回 owner 后可领取（或 maintainer 改派）—— 这里验切回 owner
    back = _patch_settings(world, maint, {"claim_identity": "owner"})
    assert back.status == 200, back.payload
    rehired = _claim(world, token_a)
    assert rehired.status == 201, rehired.payload


# ── ⑦ 迁移 060：列存在 + 老库 ensure_schema 自愈 ──────────────────────────


def test_migration_060_columns_exist_and_legacy_db_self_heals(world: World):
    _seed(world, claim_identity="agent")
    world.add_task(TASK, phase_id=PHASE, story_id=STORY)
    token = _agent_token(world, AGENT_A)
    assert _claim(world, token).status == 201

    def _cols(path: str) -> dict[str, set[str]]:
        conn = sqlite3.connect(path)
        try:
            return {
                "projects": {r[1] for r in conn.execute("PRAGMA table_info(projects)")},
                "task_claims": {r[1] for r in conn.execute("PRAGMA table_info(task_claims)")},
            }
        finally:
            conn.close()

    fresh = _cols(world.db_path)
    assert "claim_identity" in fresh["projects"]
    assert "on_behalf_uid" in fresh["task_claims"]

    # 造「老库」：同一份数据里把两列 DROP 掉，再跑 ensure_schema 自愈
    legacy_path = str(world.root / "legacy-060.db")
    src = sqlite3.connect(world.db_path)
    dst = sqlite3.connect(legacy_path)
    try:
        src.backup(dst)
    finally:
        src.close()
        dst.close()
    conn = sqlite3.connect(legacy_path)
    try:
        conn.execute("ALTER TABLE projects DROP COLUMN claim_identity")
        conn.execute("ALTER TABLE task_claims DROP COLUMN on_behalf_uid")
        conn.commit()
    finally:
        conn.close()
    assert "claim_identity" not in _cols(legacy_path)["projects"]
    assert "on_behalf_uid" not in _cols(legacy_path)["task_claims"]

    from shepherd.flow import db as flow_db

    flow_db.ensure_schema(legacy_path)
    healed = _cols(legacy_path)
    assert "claim_identity" in healed["projects"]
    assert "on_behalf_uid" in healed["task_claims"]

    conn = sqlite3.connect(legacy_path)
    conn.row_factory = sqlite3.Row
    try:
        project = conn.execute(
            "SELECT claim_identity FROM projects WHERE id = ?", (PRJ,)
        ).fetchone()
        claim = conn.execute("SELECT on_behalf_uid FROM task_claims").fetchone()
    finally:
        conn.close()
    assert project["claim_identity"] == "agent"  # 存量行默认 agent
    assert claim["on_behalf_uid"] == ""

    # 迁移文件与最新版本号
    from pathlib import Path

    migrations = Path(__file__).resolve().parents[1] / "src" / "shepherd" / "migrations"
    assert (migrations / "060_claim_identity.sql").is_file()
    # 0.5.3 · #401：061_phase_revision.sql 为 flow_phases 加 revision ⇒ latest 从 60 前进到 61
    assert (migrations / "061_phase_revision.sql").is_file()
    # 0.6.0 · #407 M1a：062_workflow_foundation.sql 新增 workflow 数据模型 ⇒ latest 到 62
    assert (migrations / "062_workflow_foundation.sql").is_file()
    # 0.6.0 · #408：063_claim_lease_expiry.sql 新增项目级 claim 租约过期开关 ⇒ latest 到 63
    assert (migrations / "063_claim_lease_expiry.sql").is_file()
    # 0.6.0 · #269：064_version_release_guard.sql 新增版本发布留痕列 ⇒ latest 到 64
    assert (migrations / "064_version_release_guard.sql").is_file()
    # 0.6.0 · #326：065_task_key_rekey.sql 新增守卫表并重建 trg_task_key_immutable ⇒ latest 到 65
    assert (migrations / "065_task_key_rekey.sql").is_file()
    # 0.6.0 · #419：066_project_role_selection.sql 新增项目角色启用选择两表 ⇒ latest 到 66
    assert (migrations / "066_project_role_selection.sql").is_file()
    # 0.7.0 · #432 M0：067_automation_foundation.sql 新增事件自动化基础层四表 ⇒ latest 到 67
    assert (migrations / "067_automation_foundation.sql").is_file()
    # 0.7.1 · #260 M1：068_custom_fields.sql 新增自定义字段 v3 五表 ⇒ latest 到 68
    assert (migrations / "068_custom_fields.sql").is_file()
    from shepherd import schema_baseline as sb

    # 后续合法迁移（如 069）可继续推进 latest —— 只守「序号不倒退」。
    assert sb.latest_schema_version(migrations) >= 68


# ── ⑧ 纯函数：normalize / 读侧兜底 ────────────────────────────────────────


def test_claim_identity_normalize_and_row_fallback():
    from shepherd.flow import claim_identity as ci

    assert ci.normalize_claim_identity(" AGENT ") == "agent"
    assert ci.normalize_claim_identity("owner") == "owner"
    for bad in ("", "robot", None, True, 1):
        with pytest.raises(ci.ClaimIdentityError):
            ci.normalize_claim_identity(bad)

    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("CREATE TABLE t (id TEXT)")
        conn.execute("INSERT INTO t (id) VALUES ('x')")
        row = conn.execute("SELECT * FROM t").fetchone()
        assert ci.claim_identity_of(row) == "agent"  # 缺列 ⇒ 默认
        conn.execute("CREATE TABLE t2 (claim_identity TEXT)")
        for value, expect in (("owner", "owner"), ("agent", "agent"), ("bad", "agent"), ("", "agent"), (None, "agent")):
            conn.execute("INSERT INTO t2 VALUES (?)", (value,))
            r = conn.execute("SELECT * FROM t2").fetchone()
            assert ci.claim_identity_of(r) == expect
            conn.execute("DELETE FROM t2")
        # project_claim_identity：未知项目 / 缺表 / 缺列 ⇒ agent
        assert ci.project_claim_identity(conn, "no-such") == "agent"
        assert ci.project_claim_identity(conn, "") == "agent"
    finally:
        conn.close()
