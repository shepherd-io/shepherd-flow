"""044 · 0.3.0 S0 —— ``GET /v1/agent-branches*`` 只读基础视图的 HTTP 契约测试。

真源：``docs/contracts/api-v1.yaml``（``/v1/agent-branches`` 三小节）+ 设计
``docs/design/agent-branches.md`` §6（owner 隔离 / 只读 / 老库降级）。

七条硬判据：

1. **owner 隔离**：可见 = 自己创建的分支 + 挂着自己 run 的分支；别人的读不到。
2. **不可见 ≡ 不存在**：同一条 404 信封（``agent_branch_not_found``），不泄露存在性。
3. **老库不 500**：缺 ``agent_*`` 表 ⇒ 列表 200 ``items: []`` + ``next_cursor: null``，
   详情 / 审计 404；其余读接口不受影响。
4. **列表过滤 + 游标**：``state`` / ``project_id`` 过滤；未知参数 400；
   篡改游标 400 ``invalid_cursor``；非法 state 400 ``invalid_state``。
5. **翻页新 → 旧**：keyset 按 ``(created_at_ms, branch_id)`` 降序，无重复、无遗漏。
6. **详情**：``branch`` + ``runs``（升序）+ ``current_run``（悬空 ⇒ null）。
7. **审计视图**：逐 run 带 attempts / checkpoints（**无 state 正文**）/ effects /
   events / handoffs，另有 merges、acceptances、budget_usage。

真 schema + 真凭据 + 真 app（``World``），不手抄 DDL。
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from _api_world import World

from shepherd.flow import agent_branch_store as store


@pytest.fixture()
def world(tmp_path, monkeypatch):
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(tmp_path / "absent-identity.db"))
    w = World(tmp_path)
    try:
        yield w
    finally:
        w.close()


def _human(world: World, uid: str) -> str:
    """人类主体凭据（不走归属级绑定；分支接口按 uid 做 owner 隔离）。"""
    return world.mint(uid, kind="human", label=f"key-{uid}")


def _seed_branch(
    world: World,
    *,
    name: str,
    created_by: str,
    now_ms: int,
    project_id: str | None = None,
    state: str = "open",
):
    conn = world.writer()
    try:
        branch = store.create_branch(
            conn,
            name=name,
            project_id=project_id,
            created_by_uid=created_by,
            now_ms=now_ms,
        )
        if state != "open":
            branch = store.update_branch(
                conn, branch["branch_id"], expected_version=branch["version"],
                state=state, now_ms=now_ms + 1,
            )
        return branch
    finally:
        conn.close()


# ── 1 + 2. owner 隔离 + 不可见面具 ───────────────────────────────────────


def test_list_is_owner_isolated(world: World) -> None:
    u1, u2, u3 = _human(world, "u1"), _human(world, "u2"), _human(world, "u3")
    mine = _seed_branch(world, name="mine", created_by="u1", now_ms=1_700_000_000_000)
    shared = _seed_branch(world, name="shared", created_by="u1", now_ms=1_700_000_000_100)
    theirs = _seed_branch(world, name="theirs", created_by="u3", now_ms=1_700_000_000_200)
    conn = world.writer()
    try:
        # u2 不是创建者，但 shared 分支上有一条 u2 的 run ⇒ 可见
        store.create_run(
            conn, kind="subagent", trigger_kind="subagent",
            branch_id=shared["branch_id"], owner_uid="u2", now_ms=1_700_000_000_150,
        )
    finally:
        conn.close()

    def ids(token: str) -> list[str]:
        response = world.get("/v1/agent-branches", token=token)
        assert response.status == 200, response.payload
        return [item["branch_id"] for item in response.payload["items"]]

    assert ids(u1) == [shared["branch_id"], mine["branch_id"]]  # 新 → 旧
    assert ids(u2) == [shared["branch_id"]]
    assert ids(u3) == [theirs["branch_id"]]


def test_invisible_branch_and_missing_branch_share_same_404_envelope(world: World) -> None:
    owner = _human(world, "u1")
    bystander = _human(world, "u2")
    branch = _seed_branch(world, name="secret", created_by="u1", now_ms=1_700_000_000_000)

    for path in (
        f"/v1/agent-branches/{branch['branch_id']}",
        f"/v1/agent-branches/{branch['branch_id']}/audit",
    ):
        hidden = world.get(path, token=bystander)
        missing = world.get(path.replace(branch["branch_id"], "ab_does_not_exist"), token=bystander)
        assert hidden.status == 404, hidden.payload
        assert missing.status == 404, missing.payload
        assert hidden.payload["code"] == "agent_branch_not_found"
        assert missing.payload["code"] == "agent_branch_not_found"
        hidden_body = {k: v for k, v in hidden.payload.items() if k != "request_id"}
        missing_body = {k: v for k, v in missing.payload.items() if k != "request_id"}
        assert hidden_body == missing_body  # 不泄露存在性

        # 创建者本人可读
        assert world.get(path, token=owner).status == 200


def test_requires_authentication(world: World) -> None:
    for path in ("/v1/agent-branches", "/v1/agent-branches/ab_x", "/v1/agent-branches/ab_x/audit"):
        response = world.get(path)
        assert response.status == 401, response.payload


# ── 3. 老库降级 ──────────────────────────────────────────────────────────


def test_pre_044_db_lists_empty_and_details_404_without_500(world: World) -> None:
    token = _human(world, "u1")
    _seed_branch(world, name="will-be-dropped", created_by="u1", now_ms=1_700_000_000_000)

    conn = world.writer()
    try:
        for table in (
            "agent_events",
            "agent_effects",
            "agent_checkpoints",
            "agent_attempts",
            "agent_branch_merges",
            "agent_runs",
            "agent_branches",
        ):
            conn.execute(f"DROP TABLE IF EXISTS {table}")
        conn.commit()
    finally:
        conn.close()

    listing = world.get("/v1/agent-branches", token=token)
    assert listing.status == 200, listing.payload
    assert listing.payload == {"items": [], "next_cursor": None}

    for path in ("/v1/agent-branches/ab_anything", "/v1/agent-branches/ab_anything/audit"):
        response = world.get(path, token=token)
        assert response.status == 404, response.payload
        assert response.payload["code"] == "agent_branch_not_found"


# ── 4. 过滤 / 参数校验 / 游标 ────────────────────────────────────────────


def test_filters_state_and_project_and_rejects_unknown_params(world: World) -> None:
    token = _human(world, "u1")
    a = _seed_branch(
        world, name="a", created_by="u1", now_ms=1_700_000_000_000, project_id="p1"
    )
    b = _seed_branch(
        world, name="b", created_by="u1", now_ms=1_700_000_000_100, project_id="p2"
    )
    _seed_branch(
        world, name="c", created_by="u1", now_ms=1_700_000_000_200, project_id="p1",
        state="submitted",
    )

    def list_ids(query: str) -> list[str]:
        response = world.get(f"/v1/agent-branches?{query}", token=token)
        assert response.status == 200, response.payload
        return [item["branch_id"] for item in response.payload["items"]]

    assert list_ids("project_id=p1") == list_ids("project_id=p1")
    p1 = list_ids("project_id=p1")
    assert b["branch_id"] not in p1 and a["branch_id"] in p1 and len(p1) == 2
    submitted = list_ids("state=submitted")
    assert len(submitted) == 1 and submitted[0] not in (a["branch_id"], b["branch_id"])
    assert list_ids("state=submitted&project_id=p2") == []
    assert list_ids("state=open&project_id=p1") == [a["branch_id"]]

    for bad in ("state=weird", "state=OPEN"):
        response = world.get(f"/v1/agent-branches?{bad}", token=token)
        assert response.status == 400, response.payload
        assert response.payload["code"] in ("invalid_argument", "invalid_state")
        assert response.payload["details"]["param"] == "state"

    unknown = world.get("/v1/agent-branches?offset=10", token=token)
    assert unknown.status == 400, unknown.payload

    tampered = world.get("/v1/agent-branches?cursor=not-a-real-cursor", token=token)
    assert tampered.status == 400, tampered.payload
    assert tampered.payload["code"] == "invalid_cursor"

    for path in (f"/v1/agent-branches/{a['branch_id']}?limit=1",
                 f"/v1/agent-branches/{a['branch_id']}/audit?state=open"):
        response = world.get(path, token=token)
        assert response.status == 400, response.payload


def test_keyset_pagination_is_new_to_old_without_gaps_or_dups(world: World) -> None:
    token = _human(world, "u1")
    made = [
        _seed_branch(
            world, name=f"b{index:02d}", created_by="u1",
            now_ms=1_700_000_000_000 + index * 1_000,
        )["branch_id"]
        for index in range(23)
    ]
    # 同一毫秒两条：靠 branch_id 二级键保持稳定
    tie = [
        _seed_branch(
            world, name=f"tie{index}", created_by="u1", now_ms=1_700_000_099_000
        )["branch_id"]
        for index in range(2)
    ]

    def collect(limit: int) -> list[str]:
        seen: list[str] = []
        cursor = None
        while True:
            url = f"/v1/agent-branches?limit={limit}"
            if cursor:
                url += f"&cursor={cursor}"
            response = world.get(url, token=token)
            assert response.status == 200, response.payload
            body = response.payload
            assert len(body["items"]) <= limit
            seen.extend(item["branch_id"] for item in body["items"])
            cursor = body.get("next_cursor")
            if not cursor:
                return seen

    whole = collect(7)
    assert len(whole) == 25
    assert len(set(whole)) == 25
    assert set(whole) == set(made) | set(tie)
    # 新 → 旧：同毫秒的 tie 最新，拍在最前；最旧的 made[0] 在最后
    assert set(whole[:2]) == set(tie)
    assert whole[-1] == made[0]
    # 同毫秒并列 ⇒ 二级键 branch_id 降序（与 SQL ORDER BY 一致）
    ms_of = {
        bid: 1_700_000_099_000 for bid in tie
    } | {
        bid: 1_700_000_000_000 + index * 1_000 for index, bid in enumerate(made)
    }
    assert whole == sorted(
        whole, key=lambda bid: (ms_of[bid], bid), reverse=True
    )
    # limit 不同 ⇒ 同一顺序
    assert collect(3) == whole
    assert collect(1) == whole


# ── 5/6/7. 详情 + 审计视图 ───────────────────────────────────────────────


def _seed_full_branch(world: World, branch_id: str) -> dict[str, Any]:
    """在分支上挂一条完整链路：run → attempt → checkpoint → effect → event → handoff → acceptance → merge。"""
    conn = world.writer()
    try:
        run = store.create_run(
            conn, kind="subagent", trigger_kind="subagent", branch_id=branch_id,
            owner_uid="u1", owner_profile="profile-alpha", role="executor",
            llm_provider="deepseek", llm_model="deepseek-v4-pro",
            budget={"tokens": 10_000}, used={"tokens": 1200},
            now_ms=1_700_000_001_000,
        )
        store.update_branch(
            conn, branch_id, current_run_id=run["run_id"],
            now_ms=1_700_000_001_050,
        )
        store.update_run(
            conn, run["run_id"], expected_version=run["version"], status="running",
            started_at_ms=1_700_000_001_100,
        )
        attempt = store.create_attempt(
            conn, run["run_id"], worker_id="w1",
            lease_expires_at_ms=1_700_000_100_000, started_at_ms=1_700_000_001_100,
        )
        checkpoint = store.create_checkpoint(
            conn, run["run_id"], kind="step", step_key="s1", state={"secret": "x"},
            state_digest="sha256:state", idempotency_key="cp-k1",
            now_ms=1_700_000_001_200,
        )
        store.mark_checkpoint_verified(conn, checkpoint["checkpoint_id"])
        store.record_effect_intent(
            conn, run["run_id"], "effect-1", kind="write", target_ref="repo:a",
            now_ms=1_700_000_001_250,
        )
        store.append_event(
            conn, run["run_id"], "run.state_changed", actor_uid="u1",
            payload={"from": "queued", "to": "running"}, now_ms=1_700_000_001_260,
        )
        handoff, _ = store.submit_handoff(
            conn, agent_run_id=run["run_id"], submitted_by_uid="u1",
            manifest_digest="md-full", branch_id=branch_id,
            artifacts=[{"kind": "report", "ref": "art-1"}],
            head_commit="c1", patch_digest="sha256:patch",
            now_ms=1_700_000_001_300,
        )
        conn.execute(
            "INSERT INTO acceptance_tasks (acceptance_id, delivery_id, criteria_version,"
            " assignee_uid, assignee_kind, assignee_ref, grant_json, state, self_review,"
            " created_at_ms) VALUES ('acc_full', ?, 'v1', '', 'agent', 'reviewer-agent',"
            " '{}', 'open', 0, 100)",
            (handoff["delivery_id"],),
        )
        conn.commit()
        merge = store.record_merge(
            conn, branch_id=branch_id, status="conflict", conflict_files=["src/x.py"],
            target_ref="main", now_ms=1_700_000_001_400,
        )
        return {
            "run_id": run["run_id"],
            "attempt_id": attempt["attempt_id"],
            "checkpoint_id": checkpoint["checkpoint_id"],
            "delivery_id": handoff["delivery_id"],
            "merge_id": merge["merge_id"],
        }
    finally:
        conn.close()


def test_detail_returns_branch_runs_and_current_run(world: World) -> None:
    token = _human(world, "u1")
    branch = _seed_branch(world, name="detail", created_by="u1", now_ms=1_700_000_000_000)
    seeded = _seed_full_branch(world, branch["branch_id"])

    response = world.get(f"/v1/agent-branches/{branch['branch_id']}", token=token)
    assert response.status == 200, response.payload
    body = response.payload
    assert body["branch"]["branch_id"] == branch["branch_id"]
    assert body["branch"]["name"] == "detail"
    assert body["branch"]["current_run_id"] == seeded["run_id"]
    assert [run["run_id"] for run in body["runs"]] == [seeded["run_id"]]
    assert body["current_run"]["run_id"] == seeded["run_id"]
    assert body["current_run"]["status"] == "running"
    assert body["current_run"]["budget"] == {"tokens": 10_000}
    assert body["current_run"]["used"] == {"tokens": 1200}

    # 悬空 current_run_id ⇒ current_run 为 null（不 500）
    conn = world.writer()
    try:
        store.update_branch(conn, branch["branch_id"], current_run_id="ar_ghost")
    finally:
        conn.close()
    again = world.get(f"/v1/agent-branches/{branch['branch_id']}", token=token)
    assert again.status == 200, again.payload
    assert again.payload["current_run"] is None


def test_audit_view_restores_full_history(world: World) -> None:
    token = _human(world, "u1")
    branch = _seed_branch(world, name="audit", created_by="u1", now_ms=1_700_000_000_000)
    seeded = _seed_full_branch(world, branch["branch_id"])

    response = world.get(f"/v1/agent-branches/{branch['branch_id']}/audit", token=token)
    assert response.status == 200, response.payload
    body = response.payload
    assert body["branch"]["branch_id"] == branch["branch_id"]
    assert len(body["runs"]) == 1
    run = body["runs"][0]
    assert run["run_id"] == seeded["run_id"]
    assert [a["attempt_id"] for a in run["attempts"]] == [seeded["attempt_id"]]
    assert len(run["checkpoints"]) == 1
    checkpoint = run["checkpoints"][0]
    assert checkpoint["checkpoint_id"] == seeded["checkpoint_id"]
    assert checkpoint["state_digest"] == "sha256:state"
    assert "state" not in checkpoint  # 审计不吐 checkpoint 正文
    assert [e["effect_key"] for e in run["effects"]] == ["effect-1"]
    assert [ev["event_type"] for ev in run["events"]] == ["run.state_changed"]
    assert run["events"][0]["payload"] == {"from": "queued", "to": "running"}
    assert [h["delivery_id"] for h in run["handoffs"]] == [seeded["delivery_id"]]
    assert run["handoffs"][0]["head_commit"] == "c1"
    assert [m["merge_id"] for m in body["merges"]] == [seeded["merge_id"]]
    assert body["merges"][0]["conflict_files"] == ["src/x.py"]
    assert len(body["acceptances"]) == 1
    assert body["acceptances"][0]["assignee_kind"] == "agent"
    assert body["acceptances"][0]["assignee_ref"] == "reviewer-agent"
    assert body["budget_usage"] == [
        {"run_id": seeded["run_id"], "budget": {"tokens": 10_000}, "used": {"tokens": 1200}}
    ]
    # JSON 可序列化（信封真能发得出去）
    assert json.loads(json.dumps(body)) == body
