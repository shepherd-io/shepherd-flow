"""写侧批次 D · 交付 / 两步验收 / 落结论 的 HTTP 契约测试。

真源：``docs/contracts/api-v1.yaml`` 的三小节（deliveries / acceptances / verdict）
+ 设计 §8（不可变交付、独立验收、结论不可覆盖）+ 2026-11-25 拆分裁定。

四条硬判据（本批验收要求，逐条落地）：

1. **两步闭环** —— 建验收（``verdict`` 为空）→ 落 ``pass`` → 任务推进；
   中间态**查得到**且 ``verdict IS NULL``（这一步是拆分后新长出来的能力）；
2. **取代语义** —— 同一交付建第二次验收 ⇒ 旧行 ``superseded``、新行 ``open``，
   **不报 409 卡死**；``idx_at_open`` 仍在（同一交付仍至多一条 open）；
3. **一次成型不变** —— ``commands.accept()`` 的旧用例（``tests/test_flow_commands.py``）
   全绿；这里再断言「两步走完与一次成型落库结果一致」；
4. **不可变** —— 同一验收第二次 verdict ⇒ 409，且库里 ``verdict`` 未变；
   库层 ``trg_verdict_immutable`` 也真的挡住直接 UPDATE（不假设应用层一定先查过）。

机器约束（卡片评论）：定向测试，不起 gateway、不跑全量。
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any

import pytest
from _api_world import World

PRJ = "prj-1"
STORY = "story-1"
PHASE = "phase-1"
TASK = "task-1"

#: 归属：a 与 a2 同属 h1（自验反例），b 属 h2（独立验收人），c 属 h3（非接单人）。
OWNER_A, OWNER_B, OWNER_C = "human-h1", "human-h2", "human-h3"
UID_A, UID_A2, UID_B, UID_C = "uid-a", "uid-a2", "uid-b", "uid-c"

ARTIFACT = {"kind": "git_commit", "uri": "repo@deadbeef", "sha256": "a" * 64}


@pytest.fixture()
def world(tmp_path, monkeypatch):
    """真 schema + 真凭据 + 真 app（``World`` 自带，不手抄 DDL）。"""
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(tmp_path / "absent-identity.db"))
    w = World(tmp_path)
    try:
        yield w
    finally:
        w.close()


# ── 造数 ──────────────────────────────────────────────────────────────────

def _project(world: World) -> None:
    world.add_project(PRJ)
    world.add_story(STORY, PRJ)
    world.add_phase(PHASE, STORY)
    world.add_task(TASK, phase_id=PHASE, story_id=STORY)


def _token(world: World, uid: str, *, role: str, owner: str) -> str:
    """铸凭据 + 登记归属 + 项目成员。

    #28 P1 起智能体凭据的 ``owner_uid`` 由**归属绑定**派生（不再由铸凭据时传入），
    所以绑定必须**先**建：``bind_agent`` → ``mint``。``add_account(owner_uid=...)``
    仍然要写 —— 老路径的账号归属是另一条证据链（验收独立性读不到凭据时用它兜底）。
    """
    world.bind_agent(uid, owner)
    token = world.mint(uid, label=uid)
    world.add_account(uid, owner_uid=owner)
    world.add_member(uid, role, project_id=PRJ)
    return token


# ── 请求 / 读库（都走公开入口，不碰 app 内部）────────────────────────────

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


def _count(world: World, sql: str, params: tuple[Any, ...] = ()) -> int:
    return int(_query(world, sql, params)[0][0])


def _claim(world: World, token: str):
    return _call(world, "POST", f"/v1/tasks/{TASK}/claims", token=token, body={"lease_seconds": 120})


def _deliver(world: World, token: str, fence: int, body: dict[str, Any] | None = None):
    return _call(
        world,
        "POST",
        f"/v1/tasks/{TASK}/deliveries",
        token=token,
        body=body if body is not None else {"fence": fence, "artifacts": [dict(ARTIFACT)]},
    )


def _live_delivery(world: World, token: str) -> dict[str, Any]:
    """领取 + 交付：返回交付回执（后面两步验收都拿它当靶子）。"""
    claim = _claim(world, token)
    assert claim.status == 201, claim.payload
    delivered = _deliver(world, token, claim.payload["fence"])
    assert delivered.status == 201, delivered.payload
    return delivered.payload


def _acceptance(world: World, token: str, delivery_id: str, *, assignee: str, criteria: str = "v1"):
    return _call(
        world,
        "POST",
        f"/v1/deliveries/{delivery_id}/acceptances",
        token=token,
        body={"assignee_uid": assignee, "criteria_version": criteria},
    )


def _verdict(world: World, token: str, acceptance_id: str, verdict: str = "pass"):
    return _call(
        world,
        "POST",
        f"/v1/acceptances/{acceptance_id}/verdict",
        token=token,
        body={"verdict": verdict},
    )


# ── ① 交付本身：201 / 契约形状 / 同内容同 delivery_id / 409 两类 ─────────

def test_delivery_returns_contract_shape(world: World):
    _project(world)
    token = _token(world, UID_A, role="developer", owner=OWNER_A)
    claim = _claim(world, token)
    assert claim.status == 201, claim.payload

    response = _deliver(world, token, claim.payload["fence"])

    assert response.status == 201, response.payload
    body = response.payload
    # 契约 Delivery schema 的子集：投影只留契约字段（fence/evidence_level/revision 不外泄）
    assert set(body) == {"delivery_id", "task_id", "manifest_digest", "state"}
    assert body["task_id"] == TASK
    assert body["state"] == "submitted"
    assert len(body["manifest_digest"]) == 64

    row = _one(world, "SELECT * FROM delivery_manifests WHERE delivery_id = ?", (body["delivery_id"],))
    assert row["task_id"] == TASK
    assert row["fence"] == claim.payload["fence"]
    assert row["submitted_by_uid"] == UID_A
    assert row["state"] == "submitted"


def test_same_manifest_returns_the_same_delivery_id(world: World):
    """同内容重复提交 ⇒ 同一个 ``delivery_id``（契约 201 的描述），不刷新行。"""
    _project(world)
    token = _token(world, UID_A, role="developer", owner=OWNER_A)
    first = _live_delivery(world, token)

    again = _deliver(world, token, first["fence"] if "fence" in first else 1)
    if again.status == 400:  # 回执里没有 fence（投影掉了）⇒ 用库里的真值重放
        fence = int(_one(world, "SELECT fence FROM delivery_manifests WHERE delivery_id = ?", (first["delivery_id"],))["fence"])
        again = _deliver(world, token, fence)
    assert again.status == 201, again.payload
    assert again.payload["delivery_id"] == first["delivery_id"]
    assert _count(world, "SELECT COUNT(*) FROM delivery_manifests WHERE task_id = ?", (TASK,)) == 1


def test_stale_fence_and_missing_claim_are_409(world: World):
    _project(world)
    token = _token(world, UID_A, role="developer", owner=OWNER_A)

    # 没有领取 ⇒ no_active_claim（不是 400/403）
    no_claim = _deliver(world, token, 1)
    assert no_claim.status == 409, no_claim.payload
    assert no_claim.payload["code"] == "no_active_claim"

    claim = _claim(world, token)
    stale = _deliver(world, token, int(claim.payload["fence"]) + 1)
    assert stale.status == 409, stale.payload
    assert stale.payload["code"] == "stale_fence"
    assert _count(world, "SELECT COUNT(*) FROM delivery_manifests WHERE task_id = ?", (TASK,)) == 0


def test_unknown_task_is_404(world: World):
    _project(world)
    token = _token(world, UID_A, role="developer", owner=OWNER_A)
    response = _call(
        world,
        "POST",
        "/v1/tasks/task-ghost/deliveries",
        token=token,
        body={"fence": 1, "artifacts": [dict(ARTIFACT)]},
    )
    assert response.status == 404, response.payload
    assert response.payload["code"] == "task_not_found"


# ── ② 两步闭环：建验收（无结论）→ 落结论 → 任务推进 ─────────────────────

def test_two_step_acceptance_closes_the_loop(world: World):
    _project(world)
    developer = _token(world, UID_A, role="developer", owner=OWNER_A)
    reviewer = _token(world, UID_B, role="maintainer", owner=OWNER_B)
    delivery = _live_delivery(world, developer)

    created = _acceptance(world, reviewer, delivery["delivery_id"], assignee=UID_B)

    assert created.status == 201, created.payload
    acceptance = created.payload
    assert set(acceptance) == {
        "acceptance_id",
        "delivery_id",
        "criteria_version",
        "assignee_uid",
        "state",
        "verdict",
        "self_review",
    }
    assert acceptance["state"] == "open"
    assert acceptance["verdict"] is None  # 中间态：还没有结论
    assert acceptance["assignee_uid"] == UID_B
    assert acceptance["criteria_version"] == "v1"
    assert acceptance["self_review"] is False

    # 中间态**查得到**，且库里 verdict 真的是 NULL（不是拿默认值假装）
    row = _one(
        world, "SELECT state, verdict, decided_at_ms FROM acceptance_tasks WHERE acceptance_id = ?",
        (acceptance["acceptance_id"],),
    )
    assert row["state"] == "open"
    assert row["verdict"] is None
    assert row["decided_at_ms"] is None
    # 建验收不动任务状态（只有落结论才推进）
    assert _one(world, "SELECT status FROM flow_tasks WHERE id = ?", (TASK,))["status"] == "in_progress"

    decided = _verdict(world, reviewer, acceptance["acceptance_id"], "pass")

    assert decided.status == 200, decided.payload
    body = decided.payload
    assert body["verdict"] == "pass"
    assert body["state"] == "done"
    assert body["task_status"] == "resolved"  # 036 阶段 4：执行完成写 resolved，不写 done
    assert body["verified_delivery_id"] == delivery["delivery_id"]

    task_row = _one(world, "SELECT status, verified_delivery_id FROM flow_tasks WHERE id = ?", (TASK,))
    assert task_row["status"] == "resolved"
    assert task_row["verified_delivery_id"] == delivery["delivery_id"]
    assert _one(
        world, "SELECT state FROM delivery_manifests WHERE delivery_id = ?", (delivery["delivery_id"],)
    )["state"] == "accepted"
    final = _one(
        world, "SELECT state, verdict, decided_at_ms FROM acceptance_tasks WHERE acceptance_id = ?",
        (acceptance["acceptance_id"],),
    )
    assert (final["state"], final["verdict"]) == ("done", "pass")
    assert final["decided_at_ms"] is not None

    actions = [r["action"] for r in _query(world, "SELECT action FROM domain_events ORDER BY id")]
    assert actions[-2:] == ["acceptance.created", "acceptance.decided"]


def test_reject_verdict_keeps_the_task_and_clears_verified_delivery(world: World):
    _project(world)
    developer = _token(world, UID_A, role="developer", owner=OWNER_A)
    reviewer = _token(world, UID_B, role="maintainer", owner=OWNER_B)
    delivery = _live_delivery(world, developer)
    acceptance = _acceptance(world, reviewer, delivery["delivery_id"], assignee=UID_B).payload

    rejected = _verdict(world, reviewer, acceptance["acceptance_id"], "reject")

    assert rejected.status == 200, rejected.payload
    assert rejected.payload["task_status"] != "resolved"
    assert rejected.payload["verified_delivery_id"] == ""
    assert _one(
        world, "SELECT state FROM delivery_manifests WHERE delivery_id = ?", (delivery["delivery_id"],)
    )["state"] == "rejected"
    assert _one(world, "SELECT status FROM flow_tasks WHERE id = ?", (TASK,))["status"] != "done"


def test_create_acceptance_requires_contract_fields(world: World):
    _project(world)
    developer = _token(world, UID_A, role="developer", owner=OWNER_A)
    reviewer = _token(world, UID_B, role="maintainer", owner=OWNER_B)
    delivery = _live_delivery(world, developer)

    missing_assignee = _call(
        world,
        "POST",
        f"/v1/deliveries/{delivery['delivery_id']}/acceptances",
        token=reviewer,
        body={"criteria_version": "v1"},
    )
    assert missing_assignee.status == 400, missing_assignee.payload
    assert missing_assignee.payload["details"]["reason"] == "assignee_uid_required"

    missing_criteria = _call(
        world,
        "POST",
        f"/v1/deliveries/{delivery['delivery_id']}/acceptances",
        token=reviewer,
        body={"assignee_uid": UID_B},
    )
    assert missing_criteria.status == 400, missing_criteria.payload
    assert missing_criteria.payload["details"]["reason"] == "criteria_version_required"
    assert _count(world, "SELECT COUNT(*) FROM acceptance_tasks") == 0


def test_unknown_delivery_and_unknown_acceptance_are_404(world: World):
    _project(world)
    reviewer = _token(world, UID_B, role="maintainer", owner=OWNER_B)

    ghost_delivery = _acceptance(world, reviewer, "dlv-ghost", assignee=UID_B)
    assert ghost_delivery.status == 404, ghost_delivery.payload
    assert ghost_delivery.payload["code"] == "delivery_not_found"

    ghost_acceptance = _verdict(world, reviewer, "acc-ghost", "pass")
    assert ghost_acceptance.status == 404, ghost_acceptance.payload
    assert ghost_acceptance.payload["code"] == "acceptance_not_found"


# ── ③ 独立性：自验（含同 owner 分身）⇒ 403 self_acceptance_denied ────────

def test_self_acceptance_is_denied_at_creation(world: World):
    """交付人自己 / 同 owner 的分身都不许当接单人（设计 §8.2，owner 级）。"""
    _project(world)
    developer = _token(world, UID_A, role="developer", owner=OWNER_A)
    twin = _token(world, UID_A2, role="maintainer", owner=OWNER_A)  # 同 owner 的另一个分身
    delivery = _live_delivery(world, developer)

    for assignee, token in ((UID_A, twin), (UID_A2, twin)):
        denied = _acceptance(world, token, delivery["delivery_id"], assignee=assignee)
        assert denied.status == 403, denied.payload
        assert denied.payload["code"] == "self_acceptance_denied"
    assert _count(world, "SELECT COUNT(*) FROM acceptance_tasks") == 0


def test_verdict_by_non_assignee_is_403(world: World):
    _project(world)
    developer = _token(world, UID_A, role="developer", owner=OWNER_A)
    reviewer = _token(world, UID_B, role="maintainer", owner=OWNER_B)
    other = _token(world, UID_C, role="maintainer", owner=OWNER_C)
    delivery = _live_delivery(world, developer)
    acceptance = _acceptance(world, reviewer, delivery["delivery_id"], assignee=UID_B).payload

    intruder = _verdict(world, other, acceptance["acceptance_id"], "pass")

    assert intruder.status == 403, intruder.payload
    assert intruder.payload["code"] == "not_task_responsible"
    assert intruder.payload["details"]["reason"] == "not_acceptance_assignee"
    row = _one(
        world, "SELECT state, verdict FROM acceptance_tasks WHERE acceptance_id = ?",
        (acceptance["acceptance_id"],),
    )
    assert (row["state"], row["verdict"]) == ("open", None)
    assert _one(world, "SELECT status FROM flow_tasks WHERE id = ?", (TASK,))["status"] == "in_progress"


# ── ④ 取代语义：同一交付再建验收 ⇒ 旧行 superseded、新行 open ────────────

def test_second_acceptance_supersedes_the_old_open_row(world: World):
    _project(world)
    developer = _token(world, UID_A, role="developer", owner=OWNER_A)
    reviewer = _token(world, UID_B, role="maintainer", owner=OWNER_B)
    delivery = _live_delivery(world, developer)

    first = _acceptance(world, reviewer, delivery["delivery_id"], assignee=UID_B, criteria="v1")
    second = _acceptance(world, reviewer, delivery["delivery_id"], assignee=UID_B, criteria="v2")

    assert first.status == 201, first.payload
    assert second.status == 201, second.payload
    assert second.payload["acceptance_id"] != first.payload["acceptance_id"]

    old = _one(
        world, "SELECT state, verdict FROM acceptance_tasks WHERE acceptance_id = ?",
        (first.payload["acceptance_id"],),
    )
    assert old["state"] == "superseded"  # 旧行让位，不是 409 卡死
    assert old["verdict"] is None
    new = _one(
        world, "SELECT state, criteria_version FROM acceptance_tasks WHERE acceptance_id = ?",
        (second.payload["acceptance_id"],),
    )
    assert (new["state"], new["criteria_version"]) == ("open", "v2")

    # 「同一交付至多一条 open」仍由索引兜住（索引没被删）
    assert _count(
        world,
        "SELECT COUNT(*) FROM acceptance_tasks WHERE delivery_id = ? AND state IN ('open','in_review')",
        (delivery["delivery_id"],),
    ) == 1
    indexes = {r["name"] for r in _query(world, "SELECT name FROM sqlite_master WHERE type = 'index'")}
    assert "idx_at_open" in indexes
    actions = [r["action"] for r in _query(world, "SELECT action FROM domain_events ORDER BY id")]
    assert "acceptance.superseded" in actions

    # 新的那条照样能落结论（取代不是死路）
    decided = _verdict(world, reviewer, second.payload["acceptance_id"], "pass")
    assert decided.status == 200, decided.payload
    assert _one(world, "SELECT status FROM flow_tasks WHERE id = ?", (TASK,))["status"] == "resolved"


# ── ⑤ 结论不可变：409 + 库层触发器真的挡住 ───────────────────────────────

def test_verdict_is_immutable_at_the_service_and_in_the_db(world: World):
    _project(world)
    developer = _token(world, UID_A, role="developer", owner=OWNER_A)
    reviewer = _token(world, UID_B, role="maintainer", owner=OWNER_B)
    delivery = _live_delivery(world, developer)
    acceptance = _acceptance(world, reviewer, delivery["delivery_id"], assignee=UID_B).payload
    assert _verdict(world, reviewer, acceptance["acceptance_id"], "pass").status == 200

    again = _verdict(world, reviewer, acceptance["acceptance_id"], "reject")

    assert again.status == 409, again.payload
    assert again.payload["code"] == "acceptance_closed"
    row = _one(
        world, "SELECT verdict FROM acceptance_tasks WHERE acceptance_id = ?",
        (acceptance["acceptance_id"],),
    )
    assert row["verdict"] == "pass"  # 库里的结论一个字没变

    # 🔴 库层兜底：不假设应用层一定先查过 —— 直接 UPDATE 必须被触发器拒绝
    conn = sqlite3.connect(world.db_path)
    try:
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "UPDATE acceptance_tasks SET verdict = 'reject' WHERE acceptance_id = ?",
                (acceptance["acceptance_id"],),
            )
    finally:
        conn.close()


# ── ⑥ 一次成型不变：accept() 与两步走完落库结果一致 ─────────────────────

def test_one_shot_accept_writes_the_same_rows_as_the_two_step_flow(world: World):
    """``commands.accept()`` 仍是「建 + 落」的组合：终态与两步完全一致，事件只有 decided。"""
    from shepherd.flow import commands, subjects

    _project(world)
    developer = _token(world, UID_A, role="developer", owner=OWNER_A)
    reviewer = _token(world, UID_B, role="maintainer", owner=OWNER_B)
    delivery = _live_delivery(world, developer)

    result = commands.accept(
        subjects.Credential(
            UID_B, key_label="k-b", verified=True, authz_revision=1, owner_uid=OWNER_B
        ),
        delivery_id=delivery["delivery_id"],
        path=world.db_path,
    )

    assert result.ok, result.to_dict()
    assert result.data["task_status"] == "resolved"
    rows = _query(world, "SELECT * FROM acceptance_tasks WHERE delivery_id = ?", (delivery["delivery_id"],))
    assert len(rows) == 1
    assert (rows[0]["state"], rows[0]["verdict"]) == ("done", "pass")
    assert rows[0]["decided_at_ms"] is not None
    actions = [r["action"] for r in _query(world, "SELECT action FROM domain_events ORDER BY id")]
    assert actions.count("acceptance.created") == 0  # 一次成型没有对外可见的中间态
    assert actions[-1] == "acceptance.decided"
