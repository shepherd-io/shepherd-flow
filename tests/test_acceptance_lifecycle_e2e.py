"""验收链路 · **一条链路串到底**：v1 退回 → v2 重验（E2E）。

此前「退回后重验」只有两段单测（``test_api_delivery_write.py`` 里 reject 一段、
两步闭环一段），没有一条把 A 的两次交付与 B 的两次验收**串起来**的链路 ——
两次交付之间隔着「释放 / 重新领取（fence 递增）」，两次验收之间隔着一条
``reject`` 结论。分开测时各自都对，合起来才暴露「旧结论被新交付顺手复用」
这一类问题，所以要一条链跑完。

真源：``docs/contracts/api-v1.yaml``（deliveries / acceptances / verdict 三小节）
+ 设计 ``docs/design/api-and-state-integrity.md`` §8（不可变交付、独立验收、
结论不可覆盖、退回后要再验须新建交付 + 新建验收）。

链路（每一步都是 HTTP 面，不直接调命令层）：

1. A 领取（fence 1）→ 开跑 → 交付 v1（``submitted``）
2. B 建验收（``open``，``verdict IS NULL``）→ B 判 ``reject``
   ⇒ 任务 ``verified_delivery_id`` 清空、v1 交付落 ``rejected``
3. A 释放领取 → 重新领取（fence 2）→ 开跑 → 交付 v2
   ⇒ 旧验收**逐字未变**、v1 交付记录仍在、任务此刻仍未完成
4. B 建第二次验收（挂 v2、criteria=v2）→ 判 ``pass``
   ⇒ 任务 ``done`` + ``verified_delivery_id = v2``，两版并存

机器约束（卡片评论）：定向测试 —— 不起 gateway、不跑全量、不碰 ``$SHEPHERD_HOME``。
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

#: 归属：A 与 B 必须不同 owner（验收独立性判据在 owner 级，见设计 §8.2）。
OWNER_A, OWNER_B = "human-h1", "human-h2"
UID_A, UID_B = "uid-a", "uid-b"

#: 两版产物内容不同（manifest_digest 不同 ⇒ 是两次真交付，不是重复提交被去重）。
ARTIFACT_V1 = {"kind": "git_commit", "uri": "repo@deadbeef", "sha256": "a" * 64}
ARTIFACT_V2 = {"kind": "git_commit", "uri": "repo@feedface", "sha256": "b" * 64}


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
    """铸凭据 → 登记归属 → 项目成员。

    #28 P1 起智能体凭据的 ``owner_uid`` 由归属绑定派生，所以先 ``bind_agent``
    再 ``mint``（``mint`` 看到已有绑定就不再覆盖）。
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


# ── 链路里的五个动作（全部走 HTTP）──────────────────────────────────────

def _claim(world: World, token: str):
    return _call(
        world, "POST", f"/v1/tasks/{TASK}/claims", token=token, body={"lease_seconds": 120}
    )


def _release(world: World, token: str, claim_id: str):
    return _call(
        world,
        "DELETE",
        f"/v1/claims/{claim_id}",
        token=token,
        body={"reason": "released", "note": "验收退回后重做（E2E）"},
    )


def _start_run(world: World, token: str, claim: dict[str, Any], branch: str):
    return _call(
        world,
        "POST",
        f"/v1/claims/{claim['claim_id']}/runs",
        token=token,
        body={"fence": claim["fence"], "branch": branch, "device_label": "e2e-box"},
    )


def _deliver(world: World, token: str, fence: int, artifact: dict[str, Any]):
    return _call(
        world,
        "POST",
        f"/v1/tasks/{TASK}/deliveries",
        token=token,
        body={"fence": fence, "artifacts": [dict(artifact)]},
    )


def _acceptance(world: World, token: str, delivery_id: str, *, assignee: str, criteria: str):
    return _call(
        world,
        "POST",
        f"/v1/deliveries/{delivery_id}/acceptances",
        token=token,
        body={"assignee_uid": assignee, "criteria_version": criteria},
    )


def _verdict(world: World, token: str, acceptance_id: str, verdict: str, note: str = ""):
    return _call(
        world,
        "POST",
        f"/v1/acceptances/{acceptance_id}/verdict",
        token=token,
        body={"verdict": verdict, "note": note},
    )


def _task_row(world: World) -> sqlite3.Row:
    return _one(world, "SELECT status, verified_delivery_id FROM flow_tasks WHERE id = ?", (TASK,))


def _delivery_row(world: World, delivery_id: str) -> sqlite3.Row:
    return _one(world, "SELECT * FROM delivery_manifests WHERE delivery_id = ?", (delivery_id,))


def _acceptance_snapshot(world: World, acceptance_id: str) -> tuple[Any, ...]:
    """验收行的**全部**可观测列 —— 「历史保留」要逐字比对，不是只比 state。"""
    row = _one(
        world,
        "SELECT acceptance_id, delivery_id, criteria_version, assignee_uid, state,"
        " verdict, self_review, evidence_json, created_at_ms, decided_at_ms"
        " FROM acceptance_tasks WHERE acceptance_id = ?",
        (acceptance_id,),
    )
    return tuple(row)


# ── 主链路 ────────────────────────────────────────────────────────────────

def test_v1_reject_then_v2_pass_keeps_both_versions(world: World):
    """A 交付 v1 → B 退回 → A 交付 v2 → B 判过：两版并存，旧结论不得被复用。"""
    _project(world)
    developer = _token(world, UID_A, role="developer", owner=OWNER_A)
    reviewer = _token(world, UID_B, role="maintainer", owner=OWNER_B)

    # ── ① A 领取 → 开跑 → 交付 v1 ────────────────────────────────────────
    claim_v1 = _claim(world, developer)
    assert claim_v1.status == 201, claim_v1.payload
    assert claim_v1.payload["fence"] == 1

    run_v1 = _start_run(world, developer, claim_v1.payload, "task/task-1/e2e-v1")
    assert run_v1.status == 201, run_v1.payload
    assert run_v1.payload["state"] == "running"

    delivered_v1 = _deliver(world, developer, claim_v1.payload["fence"], ARTIFACT_V1)
    assert delivered_v1.status == 201, delivered_v1.payload
    delivery_v1 = delivered_v1.payload["delivery_id"]
    assert delivered_v1.payload["state"] == "submitted"

    # 送达本身不是结论：任务还在进行中，没有「已验证交付」
    assert _task_row(world)["status"] == "in_progress"
    assert _task_row(world)["verified_delivery_id"] == ""

    # ── ② B 建验收（中间态）→ B 判 reject ────────────────────────────────
    created_v1 = _acceptance(
        world, reviewer, delivery_v1, assignee=UID_B, criteria="v1"
    )
    assert created_v1.status == 201, created_v1.payload
    acceptance_v1 = created_v1.payload["acceptance_id"]
    assert created_v1.payload["state"] == "open"
    assert created_v1.payload["verdict"] is None

    rejected = _verdict(world, reviewer, acceptance_v1, "reject", note="证据不足，重做")
    assert rejected.status == 200, rejected.payload
    assert rejected.payload["task_status"] != "done"
    assert rejected.payload["verified_delivery_id"] == ""

    task = _task_row(world)
    assert task["status"] != "done"
    assert task["verified_delivery_id"] == ""  # 退回即清空「已验证交付」
    assert _delivery_row(world, delivery_v1)["state"] == "rejected"

    # 退回后的 v1 验收快照：后面每一步都拿它逐字比对
    snapshot_v1 = _acceptance_snapshot(world, acceptance_v1)
    assert snapshot_v1[4] == "done" and snapshot_v1[5] == "reject"

    # ── ③ A 释放 → 重新领取（fence 递增）→ 交付 v2 ───────────────────────
    released = _release(world, developer, claim_v1.payload["claim_id"])
    assert released.status == 200, released.payload

    claim_v2 = _claim(world, developer)
    assert claim_v2.status == 201, claim_v2.payload
    assert claim_v2.payload["fence"] == 2  # 同一执行者重做，fence 也必须递增

    run_v2 = _start_run(world, developer, claim_v2.payload, "task/task-1/e2e-v2")
    assert run_v2.status == 201, run_v2.payload

    delivered_v2 = _deliver(world, developer, claim_v2.payload["fence"], ARTIFACT_V2)
    assert delivered_v2.status == 201, delivered_v2.payload
    delivery_v2 = delivered_v2.payload["delivery_id"]

    # 新交付不是旧交付的重放：id 与摘要都不同，库里两行都在
    assert delivery_v2 != delivery_v1
    assert delivered_v2.payload["manifest_digest"] != delivered_v1.payload["manifest_digest"]
    assert _count(
        world, "SELECT COUNT(*) FROM delivery_manifests WHERE task_id = ?", (TASK,)
    ) == 2

    # 旧验收**逐字未变**（新交付不回头改写历史结论）
    assert _acceptance_snapshot(world, acceptance_v1) == snapshot_v1
    # v1 交付记录仍在；``rejected`` 是终态 —— 新交付的取代语义只覆盖
    # ``submitted`` / ``accepted``（见 ``flow/commands.py`` 的 supersede UPDATE），
    # 所以这里**不会**被翻成 ``superseded``（历史保留的另一种写法）
    assert _delivery_row(world, delivery_v1)["state"] == "rejected"
    # 新交付也还没被验证：任务此刻仍未完成
    assert _task_row(world)["status"] != "done"
    assert _task_row(world)["verified_delivery_id"] == ""

    # ── ④ B 建第二次验收（挂新交付）→ 判 pass ───────────────────────────
    created_v2 = _acceptance(
        world, reviewer, delivery_v2, assignee=UID_B, criteria="v2"
    )
    assert created_v2.status == 201, created_v2.payload
    acceptance_v2 = created_v2.payload["acceptance_id"]
    assert acceptance_v2 != acceptance_v1
    assert created_v2.payload["delivery_id"] == delivery_v2
    # 旧验收已判定（done），新验收挂在**新交付**上 ⇒ 不是「同一交付再建」的取代路径，
    # 因此旧行不该被标 superseded
    assert _acceptance_snapshot(world, acceptance_v1) == snapshot_v1

    passed = _verdict(world, reviewer, acceptance_v2, "pass")
    assert passed.status == 200, passed.payload
    assert passed.payload["task_status"] == "resolved"  # 036 阶段 4：验收通过 = 执行完成（resolved）
    assert passed.payload["verified_delivery_id"] == delivery_v2

    # ── ⑤ 收口：两版并存 + 新交付没有复用任何旧结论 ──────────────────────
    final_task = _task_row(world)
    assert final_task["status"] == "resolved"
    assert final_task["verified_delivery_id"] == delivery_v2
    assert final_task["verified_delivery_id"] != delivery_v1

    assert _delivery_row(world, delivery_v1)["state"] == "rejected"
    assert _delivery_row(world, delivery_v2)["state"] == "accepted"

    assert _acceptance_snapshot(world, acceptance_v1) == snapshot_v1  # verdict 仍是 reject
    final_v2 = _one(
        world,
        "SELECT state, verdict FROM acceptance_tasks WHERE acceptance_id = ?",
        (acceptance_v2,),
    )
    assert (final_v2["state"], final_v2["verdict"]) == ("done", "pass")

    # 每份交付各一条验收（没有「一份验收被两版共用」）
    assert _count(
        world, "SELECT COUNT(*) FROM acceptance_tasks WHERE delivery_id = ?", (delivery_v1,)
    ) == 1
    assert _count(
        world, "SELECT COUNT(*) FROM acceptance_tasks WHERE delivery_id = ?", (delivery_v2,)
    ) == 1

    # 事件账本：两次真的提交、两次真的判定（各自的 verdict 不混）
    events = _query(
        world,
        "SELECT action, resource_id, payload_json FROM domain_events"
        " WHERE action IN ('delivery.submitted', 'acceptance.decided') ORDER BY id",
    )
    submitted = [row["resource_id"] for row in events if row["action"] == "delivery.submitted"]
    assert submitted == [delivery_v1, delivery_v2]
    decided = [json.loads(row["payload_json"]) for row in events if row["action"] == "acceptance.decided"]
    assert [(item["acceptance_id"], item["verdict"]) for item in decided] == [
        (acceptance_v1, "reject"),
        (acceptance_v2, "pass"),
    ]


def _db_snapshot(world: World) -> dict[str, Any]:
    """可观测状态的整体快照 —— 「一行都不许写」不能只断言某一列。"""
    return {
        "deliveries": tuple(
            tuple(row)
            for row in _query(
                world,
                "SELECT delivery_id, state FROM delivery_manifests ORDER BY delivery_id",
            )
        ),
        "task": tuple(
            _one(
                world,
                "SELECT status, verified_delivery_id, revision, completed_at"
                " FROM flow_tasks WHERE id = ?",
                (TASK,),
            )
        ),
        "acceptances": tuple(
            tuple(row)
            for row in _query(
                world,
                "SELECT acceptance_id, state, verdict, decided_at_ms"
                " FROM acceptance_tasks ORDER BY acceptance_id",
            )
        ),
        "claims": tuple(
            tuple(row)
            for row in _query(world, "SELECT claim_id, state FROM task_claims ORDER BY claim_id")
        ),
        "events": _count(world, "SELECT COUNT(*) FROM domain_events"),
    }


def _event_payloads(world: World, action: str) -> list[dict[str, Any]]:
    return [
        json.loads(row["payload_json"])
        for row in _query(
            world,
            "SELECT payload_json FROM domain_events WHERE action = ? ORDER BY id",
            (action,),
        )
    ]


# ── 冻结（2026-11-27 口径）：待验收期间不许再交 ────────────────────────


def test_second_delivery_is_frozen_while_first_is_pending(world: World):
    """v1 待验收期间再交 v2 ⇒ 409 ``delivery_frozen``，且一行都不写。

    验收可能已经开始看某一版；此时被顶替，就不知道验的是哪一版。
    冻结到结论落定：pass 继续冻结（done），reject 才解锁。
    """
    _project(world)
    developer = _token(world, UID_A, role="developer", owner=OWNER_A)
    claim = _claim(world, developer)
    assert claim.status == 201, claim.payload
    fence = claim.payload["fence"]

    delivered_v1 = _deliver(world, developer, fence, ARTIFACT_V1)
    assert delivered_v1.status == 201, delivered_v1.payload
    delivery_v1 = delivered_v1.payload["delivery_id"]

    before = _db_snapshot(world)
    frozen = _deliver(world, developer, fence, ARTIFACT_V2)

    assert frozen.status == 409, frozen.payload
    assert frozen.payload["code"] == "delivery_frozen"
    details = frozen.payload.get("details") or {}
    assert details["status"] == "awaiting_acceptance"
    assert details["delivery_id"] == delivery_v1
    assert details["task_id"] == TASK
    assert _db_snapshot(world) == before, "被冻结的提交不得写任何一行"
    assert _delivery_row(world, delivery_v1)["state"] == "submitted"
    assert _count(
        world, "SELECT COUNT(*) FROM delivery_manifests WHERE task_id = ?", (TASK,)
    ) == 1
    assert _task_row(world)["status"] != "done"


def test_reject_unlocks_next_delivery_and_unchanged_content_is_refused(world: World):
    """退回解锁；但原样再交没有意义 ⇒ 409 ``no_change_since_rejection``；改过才收。"""
    _project(world)
    developer = _token(world, UID_A, role="developer", owner=OWNER_A)
    reviewer = _token(world, UID_B, role="maintainer", owner=OWNER_B)
    claim = _claim(world, developer)
    assert claim.status == 201, claim.payload
    fence = claim.payload["fence"]

    delivery_v1 = _deliver(world, developer, fence, ARTIFACT_V1).payload["delivery_id"]
    acceptance_v1 = _acceptance(
        world, reviewer, delivery_v1, assignee=UID_B, criteria="v1"
    ).payload["acceptance_id"]
    rejected = _verdict(world, reviewer, acceptance_v1, "reject", note="证据不足")
    assert rejected.status == 200, rejected.payload
    assert rejected.payload["task_status"] == "in_progress"
    assert _delivery_row(world, delivery_v1)["state"] == "rejected"

    unchanged = _deliver(world, developer, fence, ARTIFACT_V1)
    assert unchanged.status == 409, unchanged.payload
    assert unchanged.payload["code"] == "no_change_since_rejection"
    assert unchanged.payload["details"]["delivery_id"] == delivery_v1

    delivered_v2 = _deliver(world, developer, fence, ARTIFACT_V2)
    assert delivered_v2.status == 201, delivered_v2.payload
    delivery_v2 = delivered_v2.payload["delivery_id"]
    assert delivery_v2 != delivery_v1
    assert _delivery_row(world, delivery_v1)["state"] == "rejected"  # 历史不移写
    assert _delivery_row(world, delivery_v2)["state"] == "submitted"

    created = _acceptance(world, reviewer, delivery_v2, assignee=UID_B, criteria="v2")
    assert created.status == 201, created.payload
    passed = _verdict(world, reviewer, created.payload["acceptance_id"], "pass")
    assert passed.status == 200, passed.payload
    final_task = _task_row(world)
    assert final_task["status"] == "resolved"
    assert final_task["verified_delivery_id"] == delivery_v2


# ══════════════════════════════════════════════════════════════════════════
# 存量兜底：升级前可能留下「交付已被顶替、验收还 open」的行
# ══════════════════════════════════════════════════════════════════════════
# 新口径下提交期已冻结，这条路径不会再由正常流程产生；但老库里可能有。
# 闸门保留：judging a superseded delivery ⇒ 409 ``delivery_superseded``，一行不写。


def test_legacy_superseded_delivery_acceptance_cannot_be_decided(world: World):
    _project(world)
    developer = _token(world, UID_A, role="developer", owner=OWNER_A)
    reviewer = _token(world, UID_B, role="maintainer", owner=OWNER_B)
    claim = _claim(world, developer)
    assert claim.status == 201, claim.payload

    delivery_v1 = _deliver(world, developer, claim.payload["fence"], ARTIFACT_V1).payload[
        "delivery_id"
    ]
    acceptance_v1 = _acceptance(
        world, reviewer, delivery_v1, assignee=UID_B, criteria="v1"
    ).payload["acceptance_id"]

    # 手工造出「存量形态」：交付已被顶替，验收仍 open
    with sqlite3.connect(world.db_path) as conn:
        conn.execute(
            "UPDATE delivery_manifests SET state = 'superseded' WHERE delivery_id = ?",
            (delivery_v1,),
        )
        conn.commit()

    before = _db_snapshot(world)
    refused = _verdict(world, reviewer, acceptance_v1, "pass", note="对旧版判通过")
    assert refused.status == 409, refused.payload
    assert refused.payload["code"] == "delivery_superseded"
    assert _db_snapshot(world) == before
    assert _task_row(world)["status"] != "done"


def test_rejected_history_is_not_rewritten_when_new_delivery_lands(world: World):
    """**历史结论一字不动**：v1 已被 reject ⇒ 新交付落地后仍是 reject，verdict 不变。

    取代语义只碰 ``submitted`` / ``accepted`` 交付与 ``open`` / ``in_review`` 验收；
    ``done`` + ``verdict`` 是历史，不参与任何改写（设计 §8「结论不可覆盖」）。
    """
    _project(world)
    developer = _token(world, UID_A, role="developer", owner=OWNER_A)
    reviewer = _token(world, UID_B, role="maintainer", owner=OWNER_B)

    claim = _claim(world, developer)
    assert claim.status == 201, claim.payload
    fence = claim.payload["fence"]

    delivery_v1 = _deliver(world, developer, fence, ARTIFACT_V1).payload["delivery_id"]
    acceptance_v1 = _acceptance(
        world, reviewer, delivery_v1, assignee=UID_B, criteria="v1"
    ).payload["acceptance_id"]
    rejected = _verdict(world, reviewer, acceptance_v1, "reject", note="证据不足")
    assert rejected.status == 200, rejected.payload

    snapshot = _acceptance_snapshot(world, acceptance_v1)
    assert (snapshot[4], snapshot[5]) == ("done", "reject")
    were_superseded_events = _event_payloads(world, "acceptance.superseded")

    delivery_v2 = _deliver(world, developer, fence, ARTIFACT_V2).payload["delivery_id"]
    assert delivery_v2 != delivery_v1

    # 交付侧：``rejected`` 是终态，不被翻成 ``superseded``（历史保留）
    assert _delivery_row(world, delivery_v1)["state"] == "rejected"
    assert _delivery_row(world, delivery_v2)["state"] == "submitted"
    # 验收侧：整行逐字不变，也没有多出「被取代」事件
    assert _acceptance_snapshot(world, acceptance_v1) == snapshot
    assert _event_payloads(world, "acceptance.superseded") == were_superseded_events

    # 再判一次仍是 409（结论不可覆盖），且走的是 acceptance_closed
    again = _verdict(world, reviewer, acceptance_v1, "pass")
    assert again.status == 409, again.payload
    assert again.payload["code"] == "acceptance_closed"
    assert _acceptance_snapshot(world, acceptance_v1) == snapshot


# ── Bug = Story 的一种 kind：同一套 claim / delivery / acceptance ──────────

def test_bug_runs_the_same_flow_with_kind_only(world: World):
    """bug 不是另一套流程：只是 story.kind='bug'，交付与验收一字不改。

    断言三件事：
    1. Story 读面把 kind 透出（客户端据此分类，不需要第二张表）；
    2. 领取 → 交付 → 验收 pass 全链路可用，任务照样 ``done``；
    3. 交付记录里没有任何「bug 专用」字段 —— 差异只在分类。
    """
    world.add_project(PRJ)
    world.add_story(STORY, PRJ, type="bug")
    world.add_phase(PHASE, STORY)
    world.add_task(TASK, phase_id=PHASE, story_id=STORY)

    developer = _token(world, UID_A, role="developer", owner=OWNER_A)
    reviewer = _token(world, UID_B, role="maintainer", owner=OWNER_B)

    detail = _call(world, "GET", f"/v1/stories/{STORY}", token=developer)
    assert detail.status == 200, detail.payload
    assert detail.payload["type"] == "bug"

    claim = _claim(world, developer)
    assert claim.status == 201, claim.payload
    delivered = _deliver(world, developer, claim.payload["fence"], ARTIFACT_V1)
    assert delivered.status == 201, delivered.payload

    created = _acceptance(
        world, reviewer, delivered.payload["delivery_id"], assignee=UID_B, criteria="bugfix"
    )
    assert created.status == 201, created.payload
    passed = _verdict(world, reviewer, created.payload["acceptance_id"], "pass")
    assert passed.status == 200, passed.payload
    assert _task_row(world)["status"] == "resolved"
