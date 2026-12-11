"""六条验收要求 · **一跑就全绿**的清单（matrix）。

设计真源：``docs/design/api-and-state-integrity.md`` §十四「验收标准（关键项）」。
此前这六条散落在 ``test_api_claims_write.py``（并发 / fence）、``test_api_auth.py``
（探测）、``test_api_delivery_write.py``（独立性 / 退回重验）、``test_release_gate``
（门禁）里 —— 各自都测到了，但没有一份「按条目号逐条打勾」的清单：某一条被
误删或被顺手改松，没有地方会立刻红。本文件就是那份清单，六条各一条用例：

① 并发领取仅一方成功
② 未注册 / 伪造 / 无项目授权 / 撤权后操作全部拒绝
③ 旧 fence 的写不覆盖新执行者
④ A 交付、B 验收通过；A 换同 owner 的分身验收仍被拒
⑤ v1 退回 → v2 重验：两版并存，旧结论不被改写
⑥ 运行成功 / 送达 / 阶段完成都不能绕过验收

⑤ 只是**紧凑版**：完整链路（含释放、重新领取、fence 递增、事件账本逐条比对）在
``tests/test_acceptance_lifecycle_e2e.py``；这里保留一条最小可跑版本，让清单自成一体
（少一个文件跑不到就漏一条）。

机器约束（卡片评论）：定向测试 —— 不起 gateway、不跑全量、不碰 ``$SHEPHERD_HOME``。
"""

from __future__ import annotations

import json
import sqlite3
import threading
from typing import Any

import pytest
from _api_world import World

PRJ = "prj-1"
STORY = "story-1"
PHASE = "phase-1"
TASK = "task-1"

OWNER_A, OWNER_B = "human-h1", "human-h2"
UID_A, UID_A2, UID_B = "uid-a", "uid-a2", "uid-b"

ARTIFACT_V1 = {"kind": "git_commit", "uri": "repo@deadbeef", "sha256": "a" * 64}
ARTIFACT_V2 = {"kind": "git_commit", "uri": "repo@feedface", "sha256": "b" * 64}


@pytest.fixture()
def world(tmp_path, monkeypatch):
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(tmp_path / "absent-identity.db"))
    # ``flow.db`` 的模块级路径也要指到临时库：⑥ 要调 refresh_phase_statuses（它自己开连接）。
    from shepherd.flow import db as flow_db

    w = World(tmp_path)
    monkeypatch.setattr(flow_db, "DB_PATH", w.db_path, raising=False)
    try:
        yield w
    finally:
        w.close()


# ── 造数 / 请求 / 读库 ───────────────────────────────────────────────────

def _project(world: World) -> None:
    world.add_project(PRJ)
    world.add_story(STORY, PRJ)
    world.add_phase(PHASE, STORY)
    world.add_task(TASK, phase_id=PHASE, story_id=STORY)


def _token(world: World, uid: str, *, role: str = "developer", owner: str = OWNER_A) -> str:
    token = world.mint(uid, label=uid)
    world.add_account(uid, owner_uid=owner)
    world.add_member(uid, role, project_id=PRJ)
    return token


def _call(
    world: World,
    method: str,
    target: str,
    *,
    token: str | None = None,
    body: dict[str, Any] | None = None,
):
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    payload = b"" if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
    if payload:
        headers["Content-Type"] = "application/json"
    return world.app.handle(method, target, headers, payload)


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


def _claim(world: World, token: str, *, task_id: str = TASK):
    return _call(
        world, "POST", f"/v1/tasks/{task_id}/claims", token=token, body={"lease_seconds": 120}
    )


def _release(world: World, token: str, claim_id: str):
    return _call(
        world, "DELETE", f"/v1/claims/{claim_id}", token=token, body={"reason": "released"}
    )


def _start_run(world: World, token: str, claim: dict[str, Any], branch: str):
    return _call(
        world,
        "POST",
        f"/v1/claims/{claim['claim_id']}/runs",
        token=token,
        body={"fence": claim["fence"], "branch": branch},
    )


def _deliver(world: World, token: str, fence: int, artifact: dict[str, Any], *, task_id: str = TASK):
    return _call(
        world,
        "POST",
        f"/v1/tasks/{task_id}/deliveries",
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


def _verdict(world: World, token: str, acceptance_id: str, verdict: str):
    return _call(
        world,
        "POST",
        f"/v1/acceptances/{acceptance_id}/verdict",
        token=token,
        body={"verdict": verdict},
    )


def _task_row(world: World, task_id: str = TASK) -> sqlite3.Row:
    return _one(
        world, "SELECT status, verified_delivery_id FROM flow_tasks WHERE id = ?", (task_id,)
    )


# ── ① 并发领取仅一方成功 ─────────────────────────────────────────────────

def test_matrix_01_concurrent_claims_only_one_wins(world: World):
    """① 两个合格智能体并发领取同一任务，仅一方成功（多轮恒为 1）。

    一轮成功可能是巧合（先到的线程总是赢），所以跑多轮：每轮一条新任务，
    两路用 barrier 同时起跑，判据是「每轮都恰好一条 active 领取」。
    """
    _project(world)
    tokens = (_token(world, UID_A), _token(world, UID_B, owner=OWNER_B))

    for round_no in range(5):
        task_id = f"task-conc-{round_no}"
        world.add_task(task_id, phase_id=PHASE, story_id=STORY, sequence=round_no + 2)

        barrier = threading.Barrier(len(tokens))
        results: list[Any] = []
        lock = threading.Lock()

        def worker(token: str) -> None:
            try:
                barrier.wait(timeout=30)
                response = _claim(world, token, task_id=task_id)
            except BaseException as exc:  # noqa: BLE001 - 线程异常要让主线程看见
                response = exc
            with lock:
                results.append(response)

        threads = [threading.Thread(target=worker, args=(token,)) for token in tokens]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=60)

        assert all(not isinstance(item, BaseException) for item in results), results
        statuses = sorted(response.status for response in results)
        assert statuses == [201, 409], [response.payload for response in results]
        loser = next(response for response in results if response.status == 409)
        assert loser.payload["code"] == "already_claimed"
        assert (
            _count(
                world,
                "SELECT COUNT(*) FROM task_claims WHERE task_id = ? AND state = 'active'",
                (task_id,),
            )
            == 1
        ), f"第 {round_no} 轮出现多条 active 领取"
        assert _count(world, "SELECT COUNT(*) FROM task_claims WHERE task_id = ?", (task_id,)) == 1


# ── ② 未注册 / 伪造 / 无项目授权 / 撤权后全部拒绝 ─────────────────────────

def test_matrix_02_unregistered_forged_ungranted_revoked_are_refused(world: World):
    """② 四种「不是合法执行者」的写法全部拒绝，且 code 能区分「身份不对」与「项目不可见」。

    三类码各自对应客户端不同的下一步：

    - ``unauthorized``（401）：凭据不对（未注册 / 签名伪造）⇒ 重新铸令牌；
    - ``account_disabled``（401）：账号停用 ⇒ 找管理员启用，重试无意义；
    - ``project_not_found``（404）：项目不可见 ⇒ 申请授权（**不是** 403）。

    撤权与「从未授权」在响应上**刻意同形**（设计 §4.3/§4.4：撤权即失效，且不构成
    存在性 oracle）—— 这里断言的是「同形」，不是「可区分」。真实原因在命令层是
    ``forbidden_project``，但对外的信封统一是 ``project_not_found`` /
    ``details.reason=not_visible``（本文件只断言响应面）。
    """
    _project(world)
    granted = _token(world, UID_A)

    # ②.1 未注册：签名合法的令牌，但账号账本里没有这个主体
    ghost = world.mint("uid-ghost", label="ghost")
    conn = world.writer()
    try:
        conn.execute("DELETE FROM accounts WHERE uid = ?", ("uid-ghost",))
        conn.commit()
    finally:
        conn.close()
    # mint 会顺带补归属绑定（= 身份账本里多一行），所以「未注册」要把账本那行也抹掉
    world.drop_identity("uid-ghost")
    unregistered = _claim(world, ghost)
    assert unregistered.status == 401, unregistered.payload
    assert unregistered.payload["code"] == "unauthorized"

    # ②.2 伪造：改掉签名末尾一个字符（形似真令牌，验签必败）
    forged = granted[:-1] + ("A" if granted[-1] != "A" else "B")
    tampered = _claim(world, forged)
    assert tampered.status == 401, tampered.payload
    assert tampered.payload["code"] == "unauthorized"

    # ②.3 停用账号：身份能验，但主体不可用（与「未注册」不同码）
    disabled = _token(world, "uid-disabled")
    conn = world.writer()
    try:
        conn.execute("UPDATE accounts SET status = 'disabled' WHERE uid = ?", ("uid-disabled",))
        conn.commit()
    finally:
        conn.close()
    disabled_response = _claim(world, disabled)
    assert disabled_response.status == 401, disabled_response.payload
    assert disabled_response.payload["code"] == "account_disabled"

    # ②.4 无项目授权：账号正常、凭据正常，只是不是这个项目的成员
    ungranted = world.mint(UID_B, label=UID_B)
    world.add_account(UID_B, owner_uid=OWNER_B)
    no_grant = _claim(world, ungranted)
    assert no_grant.status == 404, no_grant.payload
    assert no_grant.payload["code"] == "project_not_found"
    assert no_grant.payload["details"] == {"reason": "not_visible"}

    # ②.5 撤权后：曾是成员（且已经拿到租约），撤权那一刻起写全拒
    revoked_uid = "uid-revoked"
    revoked_token = _token(world, revoked_uid)
    held = _claim(world, revoked_token)
    assert held.status == 201, held.payload

    conn = world.writer()
    try:
        conn.execute(
            "UPDATE project_members SET revoked_at_ms = granted_at_ms + 1,"
            " revoked_by = 'test' WHERE project_id = ? AND uid = ?",
            (PRJ, revoked_uid),
        )
        conn.commit()
    finally:
        conn.close()

    revoked_write = _deliver(world, revoked_token, held.payload["fence"], ARTIFACT_V1)
    assert revoked_write.status == no_grant.status == 404
    assert revoked_write.payload["code"] == no_grant.payload["code"] == "project_not_found"
    assert revoked_write.payload["details"] == no_grant.payload["details"]
    # 撤权后「租约仍在」也补不进交付：写路径每次重新判授权，不吃缓存
    assert _count(world, "SELECT COUNT(*) FROM delivery_manifests") == 0


# ── ③ 旧 fence 的写不覆盖新执行者 ────────────────────────────────────────

def test_matrix_03_old_fence_writes_never_land(world: World):
    """③ 交接后旧执行者的写全部 409 ``stale_fence``，新执行者现场一字不变。"""
    _project(world)
    old = _token(world, UID_A)
    new = _token(world, UID_B, owner=OWNER_B)

    claim_old = _claim(world, old)
    assert claim_old.status == 201, claim_old.payload
    old_fence = claim_old.payload["fence"]
    old_claim_id = claim_old.payload["claim_id"]
    run_old = _start_run(world, old, claim_old.payload, "task/task-1/old")
    assert run_old.status == 201, run_old.payload

    released = _release(world, old, old_claim_id)
    assert released.status == 200, released.payload
    claim_new = _claim(world, new)
    assert claim_new.status == 201, claim_new.payload
    assert claim_new.payload["fence"] == old_fence + 1

    before_runs = _count(world, "SELECT COUNT(*) FROM runs")
    before_deliveries = _count(world, "SELECT COUNT(*) FROM delivery_manifests")

    # 旧 fence 的三类写：交付 / 开跑（拿新 claim 的 id + 旧 fence）/ 心跳旧 run
    stale_delivery = _deliver(world, old, old_fence, ARTIFACT_V1)
    assert stale_delivery.status == 409, stale_delivery.payload
    assert stale_delivery.payload["code"] == "stale_fence"
    assert stale_delivery.payload["details"]["current_fence"] == claim_new.payload["fence"]

    stale_run = _call(
        world,
        "POST",
        f"/v1/claims/{claim_new.payload['claim_id']}/runs",
        token=old,
        body={"fence": old_fence, "branch": "task/task-1/stale"},
    )
    assert stale_run.status == 409, stale_run.payload
    assert stale_run.payload["code"] in {"stale_fence", "not_task_responsible"}

    stale_heartbeat = _call(
        world,
        "POST",
        f"/v1/runs/{run_old.payload['run_id']}/heartbeat",
        token=old,
        body={"fence": old_fence},
    )
    assert stale_heartbeat.status == 409, stale_heartbeat.payload
    assert stale_heartbeat.payload["code"] == "stale_fence"

    # 新执行者现场未变：租约仍是他的、旧 fence 没造出任何行
    holder = _one(
        world,
        "SELECT uid, fence FROM task_claims WHERE task_id = ? AND state = 'active'",
        (TASK,),
    )
    assert (holder["uid"], holder["fence"]) == (UID_B, claim_new.payload["fence"])
    assert _count(world, "SELECT COUNT(*) FROM runs") == before_runs
    assert _count(world, "SELECT COUNT(*) FROM delivery_manifests") == before_deliveries


# ── ④ A 交付、B 验收；A 换同 owner 的分身也不行 ──────────────────────────

def test_matrix_04_self_and_twin_acceptance_are_denied(world: World):
    """④ A 交付、B 验收通过；A 自己或 A 同 owner 的分身当接单人 ⇒ 403。"""
    _project(world)
    developer = _token(world, UID_A, owner=OWNER_A)
    twin = _token(world, UID_A2, role="maintainer", owner=OWNER_A)  # 同一个人开的第二个智能体
    reviewer = _token(world, UID_B, role="maintainer", owner=OWNER_B)

    claim = _claim(world, developer)
    assert claim.status == 201, claim.payload
    delivered = _deliver(world, developer, claim.payload["fence"], ARTIFACT_V1)
    assert delivered.status == 201, delivered.payload
    delivery_id = delivered.payload["delivery_id"]

    # 自己 / 分身当接单人：两条路径都拒，且库里零验收行
    for assignee in (UID_A, UID_A2):
        denied = _acceptance(world, twin, delivery_id, assignee=assignee, criteria="v1")
        assert denied.status == 403, denied.payload
        assert denied.payload["code"] == "self_acceptance_denied"
    assert _count(world, "SELECT COUNT(*) FROM acceptance_tasks") == 0

    # 独立主体（不同 uid 且不同 owner）验收通过
    created = _acceptance(world, reviewer, delivery_id, assignee=UID_B, criteria="v1")
    assert created.status == 201, created.payload
    passed = _verdict(world, reviewer, created.payload["acceptance_id"], "pass")
    assert passed.status == 200, passed.payload
    assert _task_row(world)["status"] == "resolved"
    assert _count(world, "SELECT COUNT(*) FROM acceptance_tasks") == 1


# ── ⑤ v1 退回 → v2 重验：两版并存 ────────────────────────────────────────

def test_matrix_05_rejected_v1_and_passed_v2_coexist(world: World):
    """⑤ v1 退回、v2 通过：v1 的证据与结论仍可读且未被改写（完整链路见 E2E 文件）。"""
    _project(world)
    developer = _token(world, UID_A, owner=OWNER_A)
    reviewer = _token(world, UID_B, role="maintainer", owner=OWNER_B)

    # v1：交付 → 建验收 → 退回
    claim_v1 = _claim(world, developer)
    assert claim_v1.status == 201, claim_v1.payload
    delivery_v1 = _deliver(world, developer, claim_v1.payload["fence"], ARTIFACT_V1).payload
    acceptance_v1 = _acceptance(
        world, reviewer, delivery_v1["delivery_id"], assignee=UID_B, criteria="v1"
    ).payload
    rejected = _verdict(world, reviewer, acceptance_v1["acceptance_id"], "reject")
    assert rejected.status == 200, rejected.payload
    assert rejected.payload["verified_delivery_id"] == ""
    assert _task_row(world)["verified_delivery_id"] == ""

    # v2：释放 → 重新领取（fence 2）→ 交付
    _release(world, developer, claim_v1.payload["claim_id"])
    claim_v2 = _claim(world, developer)
    assert claim_v2.payload["fence"] == 2
    delivery_v2 = _deliver(world, developer, claim_v2.payload["fence"], ARTIFACT_V2).payload
    assert delivery_v2["delivery_id"] != delivery_v1["delivery_id"]

    # 旧结论与旧证据原样可读
    old_acceptance = _one(
        world,
        "SELECT state, verdict FROM acceptance_tasks WHERE acceptance_id = ?",
        (acceptance_v1["acceptance_id"],),
    )
    assert (old_acceptance["state"], old_acceptance["verdict"]) == ("done", "reject")
    assert _one(
        world, "SELECT state FROM delivery_manifests WHERE delivery_id = ?",
        (delivery_v1["delivery_id"],),
    )["state"] == "rejected"

    # v2 验收通过：任务只认 v2
    acceptance_v2 = _acceptance(
        world, reviewer, delivery_v2["delivery_id"], assignee=UID_B, criteria="v2"
    ).payload
    passed = _verdict(world, reviewer, acceptance_v2["acceptance_id"], "pass")
    assert passed.status == 200, passed.payload

    final = _task_row(world)
    assert final["status"] == "resolved"
    assert final["verified_delivery_id"] == delivery_v2["delivery_id"]

    # 两版并存：2 交付 + 2 验收，v1 的 verdict 一个字没变
    assert _count(world, "SELECT COUNT(*) FROM delivery_manifests WHERE task_id = ?", (TASK,)) == 2
    assert _count(world, "SELECT COUNT(*) FROM acceptance_tasks") == 2
    assert _one(
        world,
        "SELECT verdict FROM acceptance_tasks WHERE acceptance_id = ?",
        (acceptance_v1["acceptance_id"],),
    )["verdict"] == "reject"


# ── ⑥ 运行成功 / 送达 / 阶段完成都不能绕过验收 ───────────────────────────

def test_matrix_06_run_delivery_and_phase_completion_do_not_bypass_acceptance(
    world: World, monkeypatch
):
    """⑥ 三种「看起来已经完成」的现场，门禁都仍然要求一条**通过的验收**。

    判据不是「任务状态恰好没变」，而是**门禁真的拦人**：把三种完成态都摆出来
    （run 已确认停止、交付已送达、阶段/任务被标成 done），在已开闸的项目上问
    ``release_gate`` —— 仍有 ``unverified_delivery`` 拦着；只有验收 ``pass``
    之后同一问才放行。这样即使以后有人从别的入口把 tasks 标成 done，
    也拿不到「可完成」的结论。
    """
    from shepherd.flow import db as flow_db
    from shepherd.flow import gate

    _project(world)
    developer = _token(world, UID_A, owner=OWNER_A)
    reviewer = _token(world, UID_B, role="maintainer", owner=OWNER_B)

    # 这一步之前：门禁关闭态 —— 证明「放行」不是靠门禁没开
    conn = world.writer()
    try:
        conn.execute(
            "INSERT INTO gate_policy (project_id, enforce, updated_at_ms, updated_by)"
            " VALUES (?, 1, 0, 'test')",
            (PRJ,),
        )
        conn.commit()
        # ⑥.0 反证：开闸后、什么都没做时就已经是「不放行」（否则后面的断言无意义）
        cold = gate.release_gate(STORY, gate.ACTION_COMPLETE, conn=conn)
        assert cold.ok is False
        assert "unfinished_task" in cold.codes
    finally:
        conn.close()

    # ⑥.1 运行成功：claim → run → stop-request → stop-confirm（执行端已确认停止）
    claim = _claim(world, developer)
    assert claim.status == 201, claim.payload
    run = _start_run(world, developer, claim.payload, "task/task-1/matrix-06")
    assert run.status == 201, run.payload
    assert _call(
        world, "POST", f"/v1/runs/{run.payload['run_id']}/stop-request", token=developer
    ).status == 200
    stopped = _call(
        world,
        "POST",
        f"/v1/runs/{run.payload['run_id']}/stop-confirm",
        token=developer,
        body={"fence": run.payload["fence"]},
    )
    assert stopped.status == 200, stopped.payload
    assert stopped.payload["state"] == "stopped"
    assert _task_row(world)["status"] == "in_progress"
    assert _task_row(world)["verified_delivery_id"] == ""

    # ⑥.2 送达：交付入库，但「送达 ≠ 验收」
    delivered = _deliver(world, developer, claim.payload["fence"], ARTIFACT_V1)
    assert delivered.status == 201, delivered.payload
    assert _task_row(world)["status"] == "in_progress"

    # ⑥.3 阶段完成：把任务/阶段都推到 done（模拟别的入口宣称完成），
    #      门禁仍然要一条通过的验收
    conn = world.writer()
    try:
        conn.execute(
            "UPDATE flow_tasks SET status = 'done', completed_at = datetime('now', 'localtime')"
            " WHERE id = ?",
            (TASK,),
        )
        conn.commit()
    finally:
        conn.close()
    flow_db.refresh_phase_statuses(STORY)
    assert _one(world, "SELECT status FROM flow_phases WHERE id = ?", (PHASE,))["status"] == "done"

    conn = world.writer()
    try:
        after_done = gate.release_gate(STORY, gate.ACTION_COMPLETE, conn=conn)
    finally:
        conn.close()
    assert after_done.ok is False, after_done.to_dict()
    assert "unfinished_task" not in after_done.codes  # 阶段/任务都已完成
    assert "unfinished_phase" not in after_done.codes
    assert "unverified_delivery" in after_done.codes  # 唯一还缺的就是验收

    # ⑥.4 验收通过后同一问才放行（证明拦住它的确实只是「没有通过的验收」）
    created = _acceptance(
        world, reviewer, delivered.payload["delivery_id"], assignee=UID_B, criteria="v1"
    )
    assert created.status == 201, created.payload
    passed = _verdict(world, reviewer, created.payload["acceptance_id"], "pass")
    assert passed.status == 200, passed.payload

    conn = world.writer()
    try:
        released = gate.release_gate(STORY, gate.ACTION_COMPLETE, conn=conn)
    finally:
        conn.close()
    assert released.ok is True, released.to_dict()
    assert released.blockers == ()
    assert _task_row(world)["status"] == "resolved"
