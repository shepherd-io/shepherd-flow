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

    顺序不能反：``World.mint()`` 用空 ``owner_uid`` 写一行账号，
    所以归属必须在 ``mint`` **之后**覆盖（与 ``test_api_delivery_write.py`` 同口径）。
    """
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
    assert passed.payload["task_status"] == "done"
    assert passed.payload["verified_delivery_id"] == delivery_v2

    # ── ⑤ 收口：两版并存 + 新交付没有复用任何旧结论 ──────────────────────
    final_task = _task_row(world)
    assert final_task["status"] == "done"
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


# ── 另一条分支：新交付先落地（旧交付从未判定）⇒ 旧交付 superseded 可见 ────

def test_unverified_v1_is_superseded_when_v2_lands(world: World):
    """v1 还是 ``submitted`` 时 v2 就到了：v1 落 ``superseded``（记录仍在），

    且旧交付**不能再拿去建验收**（否则旧版可以被重新扶正）。
    """
    _project(world)
    developer = _token(world, UID_A, role="developer", owner=OWNER_A)
    reviewer = _token(world, UID_B, role="maintainer", owner=OWNER_B)

    claim = _claim(world, developer)
    assert claim.status == 201, claim.payload

    delivered_v1 = _deliver(world, developer, claim.payload["fence"], ARTIFACT_V1)
    assert delivered_v1.status == 201, delivered_v1.payload
    delivery_v1 = delivered_v1.payload["delivery_id"]

    delivered_v2 = _deliver(world, developer, claim.payload["fence"], ARTIFACT_V2)
    assert delivered_v2.status == 201, delivered_v2.payload
    delivery_v2 = delivered_v2.payload["delivery_id"]
    assert delivery_v2 != delivery_v1

    assert _delivery_row(world, delivery_v1)["state"] == "superseded"
    assert _delivery_row(world, delivery_v2)["state"] == "submitted"
    assert _count(
        world, "SELECT COUNT(*) FROM delivery_manifests WHERE task_id = ?", (TASK,)
    ) == 2

    # 旧交付不能建验收：被顶替的版本不许重新扶正（409 supply 语义）
    stale = _acceptance(world, reviewer, delivery_v1, assignee=UID_B, criteria="v1")
    assert stale.status == 409, stale.payload
    assert stale.payload["code"] == "acceptance_closed"

    created = _acceptance(world, reviewer, delivery_v2, assignee=UID_B, criteria="v2")
    assert created.status == 201, created.payload
    passed = _verdict(world, reviewer, created.payload["acceptance_id"], "pass")
    assert passed.status == 200, passed.payload

    final_task = _task_row(world)
    assert final_task["status"] == "done"
    assert final_task["verified_delivery_id"] == delivery_v2
    # 历史仍在：被顶替的 v1 行留着，且不参与「已验证交付」的指向
    assert _delivery_row(world, delivery_v1)["state"] == "superseded"


# ══════════════════════════════════════════════════════════════════════════
# P0 状态机缺口：被顶替交付上的 open 验收仍可判 pass（把旧交付扶正）
# ══════════════════════════════════════════════════════════════════════════
#
# 缺口（修复前，已独立复现）：
#
#     v2 落地后：v1=superseded, v2=submitted, task=in_progress
#     对 v1 那条**早先建好**的 open 验收判 pass ⇒ 200
#     判完：     v1=accepted,    v2=superseded, task=done, verified_delivery_id=v1
#
# 两条根因（都已补闸）：
#   ① ``record_verdict`` 落结论前不读 ``delivery_manifests.state``；
#   ② 顶替交付时没把该交付上 open/in_review 的验收一起标 ``superseded``（悬空 open 行）。
#
# 这两条恰好互相掩盖：闸门在「建验收」一侧（superseded 交付 ⇒ 409），但更早建好的
# open 行是绕过它的后门。


def _db_snapshot(world: World) -> dict[str, Any]:
    """可观测状态的整体快照 —— 「一行都不许写」不能只断言某一列。

    交付态、任务态（含 ``revision`` / ``completed_at``）、验收行、事件条数、领取态
    全在快照里：任何一处被写都算破功。
    """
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
            tuple(row) for row in _query(world, "SELECT claim_id, state FROM task_claims ORDER BY claim_id")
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


def test_open_acceptance_on_superseded_delivery_cannot_be_decided(world: World):
    """完整缺口链路：对**被顶替**交付上的 open 验收判 pass ⇒ 409 ``delivery_superseded``。

    断言三件事，缺一不可：
    1. 拒绝码是 ``delivery_superseded``（不是 ``acceptance_closed``：验收没有结论，
       作废的是它底下的交付；客户端的补救动作是「换最新交付」而不是「别再判」）；
    2. 事后 v1 仍 ``superseded``、v2 仍 ``submitted``、任务**不是** ``done``、
       ``verified_delivery_id`` 仍是空 —— 且整库快照**逐字不变**（交付态 / 任务态 /
       验收行 / 事件全不写）；
    3. 对最新交付新建验收 → ``pass`` ⇒ 正常收口（闸门不是死路）。
    """
    _project(world)
    developer = _token(world, UID_A, role="developer", owner=OWNER_A)
    reviewer = _token(world, UID_B, role="maintainer", owner=OWNER_B)

    # ── ① v1 落地 + 在 v1 上建一条 open 验收 ──────────────────────────────
    claim = _claim(world, developer)
    assert claim.status == 201, claim.payload
    fence = claim.payload["fence"]
    assert _start_run(world, developer, claim.payload, "task/task-1/p0-v1").status == 201

    delivered_v1 = _deliver(world, developer, fence, ARTIFACT_V1)
    assert delivered_v1.status == 201, delivered_v1.payload
    delivery_v1 = delivered_v1.payload["delivery_id"]

    created = _acceptance(world, reviewer, delivery_v1, assignee=UID_B, criteria="v1")
    assert created.status == 201, created.payload
    assert created.payload["state"] == "open"
    acceptance_v1 = created.payload["acceptance_id"]

    # ── ② v2 落地：v1 被顶替，那条 open 验收必须随之作废（不留悬空 open）──
    delivered_v2 = _deliver(world, developer, fence, ARTIFACT_V2)
    assert delivered_v2.status == 201, delivered_v2.payload
    delivery_v2 = delivered_v2.payload["delivery_id"]
    assert delivery_v2 != delivery_v1

    assert _delivery_row(world, delivery_v1)["state"] == "superseded"
    assert _delivery_row(world, delivery_v2)["state"] == "submitted"
    row = _one(
        world,
        "SELECT state, verdict FROM acceptance_tasks WHERE acceptance_id = ?",
        (acceptance_v1,),
    )
    assert (row["state"], row["verdict"]) == ("superseded", None)
    assert _count(
        world,
        "SELECT COUNT(*) FROM acceptance_tasks WHERE delivery_id = ? AND state IN ('open','in_review')",
        (delivery_v1,),
    ) == 0

    # ── ③ 对旧交付的验收判 pass ⇒ 必须 409，且一行都不写 ─────────────────
    before = _db_snapshot(world)
    refused = _verdict(world, reviewer, acceptance_v1, "pass", note="对旧版判通过")
    after = _db_snapshot(world)

    assert refused.status == 409, refused.payload
    assert refused.payload["code"] == "delivery_superseded"
    details = refused.payload.get("details") or {}
    assert details["acceptance_id"] == acceptance_v1
    assert details["delivery_id"] == delivery_v1
    assert details["delivery_state"] == "superseded"
    assert details["hint"]  # 说得出「接下来该做什么」

    assert after == before, "被拒的落结论不得写任何一行（交付态 / 任务态 / 验收 / 事件）"
    assert _task_row(world)["status"] != "done"
    assert _task_row(world)["verified_delivery_id"] == ""
    assert _delivery_row(world, delivery_v1)["state"] == "superseded"
    assert _delivery_row(world, delivery_v2)["state"] == "submitted"

    # ── ④ 对**最新**交付新建验收 → pass ⇒ 正常收口 ───────────────────────
    fresh = _acceptance(world, reviewer, delivery_v2, assignee=UID_B, criteria="v2")
    assert fresh.status == 201, fresh.payload
    passed = _verdict(world, reviewer, fresh.payload["acceptance_id"], "pass")
    assert passed.status == 200, passed.payload
    assert passed.payload["task_status"] == "done"
    assert passed.payload["verified_delivery_id"] == delivery_v2

    final_task = _task_row(world)
    assert final_task["status"] == "done"
    assert final_task["verified_delivery_id"] == delivery_v2
    assert _delivery_row(world, delivery_v1)["state"] == "superseded"
    assert _delivery_row(world, delivery_v2)["state"] == "accepted"
    # 旧验收仍是那条 superseded 行（既没被删，也没被改成结论）
    old = _one(
        world,
        "SELECT state, verdict FROM acceptance_tasks WHERE acceptance_id = ?",
        (acceptance_v1,),
    )
    assert (old["state"], old["verdict"]) == ("superseded", None)


def test_pending_acceptance_is_superseded_when_new_delivery_lands(world: World):
    """顶替时刻的账：``acceptance_tasks.state`` 变 ``superseded``，事件写清原因。

    取代语义是**两半**：交付标 ``superseded`` 的同时，它上面 ``open`` / ``in_review``
    的验收一起作废。只做前半，就留下一条挂在死交付上的 open 行 —— 那正是 ③ 里那张
    验收能在新交付落地后被判 pass 的入口。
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

    delivery_v2 = _deliver(world, developer, fence, ARTIFACT_V2).payload["delivery_id"]

    row = _one(
        world,
        "SELECT state, verdict, decided_at_ms FROM acceptance_tasks WHERE acceptance_id = ?",
        (acceptance_v1,),
    )
    # 作废 ≠ 判定：状态让位，但绝不伪造结论（verdict 仍是 NULL、没有判定时间）
    assert (row["state"], row["verdict"], row["decided_at_ms"]) == ("superseded", None, None)

    events = _query(
        world,
        "SELECT resource_id, payload_json FROM domain_events"
        " WHERE action = 'acceptance.superseded' ORDER BY id",
    )
    assert [row["resource_id"] for row in events] == [delivery_v1]  # resource = 交付行
    payload = json.loads(events[0]["payload_json"])
    assert payload["acceptance_id"] == acceptance_v1
    assert payload["reason"] == "delivery_superseded"
    assert payload["previous_state"] == "open"

    # 新交付上照常建验收（idx_at_open 没被占死，闸门也不是死路）
    fresh = _acceptance(world, reviewer, delivery_v2, assignee=UID_B, criteria="v2")
    assert fresh.status == 201, fresh.payload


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
