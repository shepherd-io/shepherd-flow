"""repository 层 · ``shepherd.flow.agent_branch_store``（044 · 0.3.0 S0）。

不测 HTTP、不测业务状态机（那是 S1）—— 只钉住 S0 承诺的持久化契约：

- 分支 / run 的 CAS 写（``version`` 每次 +1，旧版本号写 ⇒ :class:`VersionConflict`）；
- attempt 历史 append-only、每个 run 同时至多一个 ``active``（唯一索引）；
- checkpoint 只有 ``verified`` 可 resume 的判定依据（``status`` 列）；
- effect：``intent`` 按 ``(run_id, effect_key)`` 幂等，``unknown`` 可被 ``has_unknown_effect`` 看见；
- events：``seq`` 按 run 递增，append-only 触发器挡住 UPDATE / DELETE；
- handoff：写进泛化的 ``delivery_manifests``（``source_kind='agent_run'``），
  按 ``agent_run_id + manifest_digest`` 幂等，与旧 task 交付互不干扰；
- 旧库（缺表）读函数返回空、写函数显式失败（不静默丢数据）。
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from shepherd.flow import agent_branch_store as store
from shepherd.flow import db as flow_db
from shepherd.flow._sqlite_guard import now_ms


def _fresh_db(tmp_path: Path) -> sqlite3.Connection:
    path = tmp_path / "flow.db"
    flow_db.ensure_schema(str(path))
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    return conn


def _empty_db(tmp_path: Path) -> sqlite3.Connection:
    """044 之前的旧库：库里只有一张无关表（没有任何 agent_* / 泛化表）。"""
    conn = sqlite3.connect(str(tmp_path / "legacy.db"))
    conn.row_factory = sqlite3.Row
    conn.execute("CREATE TABLE unrelated (id INTEGER PRIMARY KEY)")
    conn.commit()
    return conn


# ── ID ────────────────────────────────────────────────────────────────────


def test_ids_are_prefixed_ulids_and_time_ordered():
    early = store.new_branch_id(now_ms=1_700_000_000_000)
    late = store.new_branch_id(now_ms=1_700_000_001_000)
    assert early.startswith("ab_") and late.startswith("ab_")
    assert len(early) == len("ab_") + 26
    assert early < late  # 字典序 = 时间序
    assert store.new_run_id().startswith("ar_")
    assert store.new_attempt_id().startswith("ara_")
    assert store.new_checkpoint_id().startswith("acp_")
    assert store.new_effect_id().startswith("aef_")
    assert store.new_event_id().startswith("aev_")
    assert store.new_merge_id().startswith("abm_")


# ── 分支 ──────────────────────────────────────────────────────────────────


def test_branch_roundtrip_and_cas_update(tmp_path):
    conn = _fresh_db(tmp_path)
    branch = store.create_branch(
        conn,
        name="try-1",
        project_id="p1",
        base_commit="c0",
        base_snapshot_commit="snap0",
        base_checkpoint_id="acp_x",
        base_context_digest="dig-ctx",
        base_preset_id="preset-a",
        preset_generation=3,
        profile_id="profile-alpha",
        file_scope=["src/a.py", "tests/a.py"],
        workspace_ref="wt:try-1",
        coordination_mode="team",
        issue_id="iss_1",
        task_id="tsk_1",
        env_recipe_ref="recipe@v2",
        created_by_uid="u1",
        created_by_run_id="ar_parent",
        now_ms=1_700_000_000_000,
    )
    assert branch["state"] == "open"
    assert branch["acceptance_state"] == "not_required"
    assert branch["version"] == 1
    assert branch["coordination_mode"] == "team"
    assert branch["file_scope"] == ["src/a.py", "tests/a.py"]
    assert branch["created_at_ms"] == 1_700_000_000_000

    updated = store.update_branch(
        conn,
        branch["branch_id"],
        expected_version=1,
        state="submitted",
        head_commit="c1",
        current_run_id="ar_1",
        now_ms=1_700_000_000_100,
    )
    assert updated["state"] == "submitted"
    assert updated["version"] == 2
    assert updated["head_commit"] == "c1"
    assert updated["updated_at_ms"] == 1_700_000_000_100

    # CAS：拿旧版本号写 ⇒ 冲突（不静默覆盖）
    with pytest.raises(store.VersionConflict):
        store.update_branch(
            conn, branch["branch_id"], expected_version=1, name="stale"
        )
    assert store.get_branch(conn, branch["branch_id"])["name"] == "try-1"

    # 白名单：未知列拒绝；非法枚举拒绝
    with pytest.raises(store.StoreError):
        store.update_branch(conn, branch["branch_id"], head_commit="x", nope=1)
    with pytest.raises(store.StoreError):
        store.update_branch(conn, branch["branch_id"], state="not-a-state")
    with pytest.raises(store.NotFound):
        store.update_branch(conn, "ab_missing", name="x")


def test_mode_default_and_choices(tmp_path):
    conn = _fresh_db(tmp_path)
    branch = store.create_branch(conn, created_by_uid="u1")
    assert branch["coordination_mode"] == "solo"
    with pytest.raises(store.StoreError):
        store.create_branch(conn, coordination_mode="swarm")


# ── run ───────────────────────────────────────────────────────────────────


def test_run_tree_root_depth_and_spawn_key_idempotency(tmp_path):
    conn = _fresh_db(tmp_path)
    parent = store.create_run(
        conn,
        kind="manual",
        trigger_kind="manual",
        owner_uid="u1",
        owner_profile="profile-alpha",
        now_ms=1_700_000_000_000,
    )
    assert parent["root_run_id"] == parent["run_id"]
    assert parent["depth"] == 0
    assert parent["status"] == "queued"

    child = store.create_run(
        conn,
        kind="subagent",
        trigger_kind="subagent",
        parent_run_id=parent["run_id"],
        spawn_key="delegate:1",
        owner_uid="u1",
        now_ms=1_700_000_000_001,
    )
    assert child["root_run_id"] == parent["run_id"]
    assert child["depth"] == 1
    assert child["spawn_key"] == "delegate:1"

    # 同父同 spawn_key 再来一条 ⇒ 唯一索引挡住（幂等由调用方读回，不静默插入第二行）
    with pytest.raises(sqlite3.IntegrityError):
        store.create_run(
            conn,
            kind="subagent",
            trigger_kind="subagent",
            parent_run_id=parent["run_id"],
            spawn_key="delegate:1",
            owner_uid="u1",
            now_ms=1_700_000_000_002,
        )
    # 不同父可以复用同一个 spawn_key；同父不同 key 可以
    other_parent = store.create_run(
        conn, kind="manual", trigger_kind="manual", owner_uid="u2",
        now_ms=1_700_000_000_003,
    )
    store.create_run(
        conn, kind="subagent", trigger_kind="subagent",
        parent_run_id=other_parent["run_id"], spawn_key="delegate:1",
        owner_uid="u2", now_ms=1_700_000_000_004,
    )
    assert len(store.list_runs(conn, parent_run_id=parent["run_id"])) == 1
    assert len(store.list_runs(conn, owner_uid="u1")) == 2


def test_run_extended_fields_and_cas(tmp_path):
    conn = _fresh_db(tmp_path)
    run = store.create_run(
        conn,
        kind="subagent",
        trigger_kind="subagent",
        branch_id=None,
        role="reviewer",
        review_of_branch_id="ab_reviewed",
        route_id="route/preset-default",
        route_kind="profile",
        route_snapshot={"preset": "p", "generation": 4},
        overrides={"model": "deepseek-v4-pro"},
        llm_provider="deepseek",
        llm_model="deepseek-v4-pro",
        context_mode="fork",
        context_manifest={"digest": "d", "cut_index": 12, "included_refs": []},
        budget={"tokens": 1000},
        owner_uid="u1",
        now_ms=1_700_000_000_000,
    )
    assert run["role"] == "reviewer"
    assert run["review_of_branch_id"] == "ab_reviewed"
    assert run["route_kind"] == "profile"
    assert run["route_snapshot"] == {"preset": "p", "generation": 4}
    assert run["overrides"] == {"model": "deepseek-v4-pro"}
    assert run["context_mode"] == "fork"
    assert run["context_manifest"]["cut_index"] == 12
    assert run["budget"] == {"tokens": 1000}

    running = store.update_run(
        conn, run["run_id"], expected_version=1, status="running",
        started_at_ms=1_700_000_000_010,
    )
    assert running["status"] == "running" and running["version"] == 2
    with pytest.raises(store.VersionConflict):
        store.update_run(conn, run["run_id"], expected_version=1, status="failed")
    with pytest.raises(store.StoreError):
        store.update_run(conn, run["run_id"], status="teleported")
    with pytest.raises(store.StoreError):
        store.update_run(conn, run["run_id"], kind="cron")  # kind 不是可改列
    # waiting 必须带合法 waiting_reason
    waiting = store.update_run(
        conn, run["run_id"], status="waiting", waiting_reason="budget_exhausted"
    )
    assert waiting["waiting_reason"] == "budget_exhausted"
    with pytest.raises(store.StoreError):
        store.update_run(conn, run["run_id"], waiting_reason="bored")


# ── attempt ───────────────────────────────────────────────────────────────


def test_attempt_history_is_append_only_and_single_active(tmp_path):
    conn = _fresh_db(tmp_path)
    run = store.create_run(
        conn, kind="manual", trigger_kind="manual", owner_uid="u1",
        now_ms=1_700_000_000_000,
    )
    first = store.create_attempt(
        conn, run["run_id"], worker_id="w1", lease_expires_at_ms=1_700_000_090_000,
        started_at_ms=1_700_000_000_001,
    )
    assert first["attempt_no"] == 1
    assert first["status"] == "active"

    # 同 run 第二个 active ⇒ 唯一索引拒绝
    with pytest.raises(sqlite3.IntegrityError):
        store.create_attempt(
            conn, run["run_id"], status="active", started_at_ms=1_700_000_000_002
        )

    ended = store.update_attempt(
        conn, first["attempt_id"], expected_status="active", status="failed",
        ended_at_ms=1_700_000_000_050, error_code="boom", error_summary="failed",
    )
    assert ended["status"] == "failed"
    assert ended["error_code"] == "boom"
    # CAS 失败：同态写两遍第二次对不上
    with pytest.raises(store.VersionConflict):
        store.update_attempt(
            conn, first["attempt_id"], expected_status="active", status="cancelled"
        )

    second = store.create_attempt(
        conn, run["run_id"], trigger_kind="resume",
        resume_from_checkpoint_id="acp_1", resume_request_id="req-1",
        started_at_ms=1_700_000_000_100,
    )
    assert second["attempt_no"] == 2
    assert second["status"] == "active"
    assert second["resume_from_checkpoint_id"] == "acp_1"
    history = store.list_attempts(conn, run["run_id"])
    assert [item["attempt_no"] for item in history] == [1, 2]
    assert [item["status"] for item in history] == ["failed", "active"]
    assert store.get_active_attempt(conn, run["run_id"])["attempt_id"] == second["attempt_id"]


# ── checkpoint / effect ───────────────────────────────────────────────────


def test_checkpoint_starts_prepared_then_verified(tmp_path):
    conn = _fresh_db(tmp_path)
    run = store.create_run(
        conn, kind="manual", trigger_kind="manual", owner_uid="u1",
        now_ms=1_700_000_000_000,
    )
    cp = store.create_checkpoint(
        conn, run["run_id"], kind="step", step_key="step-1",
        state={"cursor": 4}, state_digest="sha256:aa", idempotency_key="k1",
        now_ms=1_700_000_000_001,
    )
    assert cp["seq"] == 1 and cp["status"] == "prepared"
    assert cp["state"] == {"cursor": 4}
    assert cp["verified_at_ms"] is None

    verified = store.mark_checkpoint_verified(
        conn, cp["checkpoint_id"], verified_by_uid="u1", now_ms=1_700_000_000_002
    )
    assert verified["status"] == "verified"
    assert verified["verified_at_ms"] == 1_700_000_000_002
    # 幂等
    again = store.mark_checkpoint_verified(conn, cp["checkpoint_id"])
    assert again["verified_at_ms"] == verified["verified_at_ms"]

    second = store.create_checkpoint(conn, run["run_id"], kind="effect", step_key="e")
    assert second["seq"] == 2
    # (run_id, idempotency_key) 唯一（空串不参与）
    with pytest.raises(sqlite3.IntegrityError):
        store.create_checkpoint(conn, run["run_id"], idempotency_key="k1")
    store.create_checkpoint(conn, run["run_id"])  # 空 idempotency_key 可重复
    with pytest.raises(store.NotFound):
        store.mark_checkpoint_verified(conn, "acp_missing")


def test_effect_intent_dedup_resolve_and_unknown_visibility(tmp_path):
    conn = _fresh_db(tmp_path)
    run = store.create_run(
        conn, kind="manual", trigger_kind="manual", owner_uid="u1",
        now_ms=1_700_000_000_000,
    )
    intent, created = store.record_effect_intent(
        conn, run["run_id"], "effect-1", kind="http", target_ref="https://x",
        idempotency_key="ik-1", now_ms=1_700_000_000_001,
    )
    assert created is True and intent["status"] == "intent"
    again, created2 = store.record_effect_intent(
        conn, run["run_id"], "effect-1", kind="http", now_ms=1_700_000_000_002
    )
    assert created2 is False and again["effect_id"] == intent["effect_id"]
    assert len(store.list_effects(conn, run["run_id"])) == 1

    confirmed = store.resolve_effect(
        conn, run["run_id"], "effect-1", status="confirmed",
        evidence_ref="ev-1", reconciled_by_uid="u1", now_ms=1_700_000_000_003,
    )
    assert confirmed["status"] == "confirmed"
    assert confirmed["evidence_ref"] == "ev-1"
    assert confirmed["reconciled_at_ms"] == 1_700_000_000_003
    assert store.has_unknown_effect(conn, run["run_id"]) is False

    store.record_effect_intent(conn, run["run_id"], "effect-2", now_ms=1_700_000_000_004)
    store.resolve_effect(
        conn, run["run_id"], "effect-2", status="unknown", now_ms=1_700_000_000_005
    )
    assert store.has_unknown_effect(conn, run["run_id"]) is True

    with pytest.raises(store.StoreError):
        store.resolve_effect(conn, run["run_id"], "effect-2", status="intent")
    with pytest.raises(store.NotFound):
        store.resolve_effect(conn, run["run_id"], "nope", status="confirmed")
    with pytest.raises(store.StoreError):
        store.record_effect_intent(conn, run["run_id"], "  ")


# ── events ────────────────────────────────────────────────────────────────


def test_events_seq_increments_and_table_is_append_only(tmp_path):
    conn = _fresh_db(tmp_path)
    run = store.create_run(
        conn, kind="manual", trigger_kind="manual", owner_uid="u1",
        now_ms=1_700_000_000_000,
    )
    one = store.append_event(
        conn, run["run_id"], "run.state_changed", actor_uid="u1",
        payload={"from": "queued", "to": "running"}, now_ms=1_700_000_000_001,
    )
    two = store.append_event(
        conn, run["run_id"], "run.heartbeat", payload={"pct": 10},
        now_ms=1_700_000_000_002,
    )
    assert (one["seq"], two["seq"]) == (1, 2)
    events = store.list_events(conn, run["run_id"])
    assert [item["event_type"] for item in events] == [
        "run.state_changed",
        "run.heartbeat",
    ]
    assert events[0]["payload"] == {"from": "queued", "to": "running"}
    with pytest.raises(store.StoreError):
        store.append_event(conn, run["run_id"], "  ")
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "UPDATE agent_events SET event_type = 'tampered' WHERE event_id = ?",
            (one["event_id"],),
        )
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("DELETE FROM agent_events WHERE event_id = ?", (one["event_id"],))
    conn.rollback()


# ── handoff（泛化的 delivery_manifests） ──────────────────────────────────


def test_handoff_goes_to_generalized_manifests_and_dedups(tmp_path):
    conn = _fresh_db(tmp_path)
    branch = store.create_branch(conn, name="hb", created_by_uid="u1")
    run = store.create_run(
        conn, kind="subagent", trigger_kind="subagent", branch_id=branch["branch_id"],
        owner_uid="u1", now_ms=1_700_000_000_000,
    )
    # 旧 task 交付行（task_id 非空） coexists，且不会被 list_handoffs 读出来
    conn.execute(
        "INSERT INTO delivery_manifests (delivery_id, task_id, artifacts_json,"
        " manifest_digest, submitted_by_uid, submitted_at_ms)"
        " VALUES ('dlv_task', 't1', '[]', 'md-task', 'u1', 1)"
    )
    conn.commit()

    # 第二个返回值 = 是否命中去重（True 表示返回已存在的行，未新写）
    handoff, dedup = store.submit_handoff(
        conn,
        agent_run_id=run["run_id"],
        submitted_by_uid="u1",
        manifest_digest="md-agent-1",
        artifacts=[{"kind": "report", "ref": "art_1"}],
        branch_id=branch["branch_id"],
        base_commit="c0",
        snapshot_commit="snap0",
        head_commit="c1",
        patch_digest="sha256:patch",
        env_fingerprint={"python": "3.14", "recipe": "r@1"},
        context_delta_ref="ctx-delta-1",
        now_ms=1_700_000_000_010,
    )
    assert dedup is False
    assert handoff["source_kind"] == "agent_run"
    assert handoff["task_id"] is None
    assert handoff["agent_run_id"] == run["run_id"]
    assert handoff["branch_id"] == branch["branch_id"]
    assert handoff["artifacts"] == [{"kind": "report", "ref": "art_1"}]
    assert handoff["head_commit"] == "c1"
    assert handoff["env_fingerprint"]["recipe"] == "r@1"
    assert handoff["state"] == "submitted"
    assert handoff["evidence_level"] == "verified"

    # 同一 manifest 再提交 ⇒ 幂等返回原行
    dup, dedup2 = store.submit_handoff(
        conn, agent_run_id=run["run_id"], submitted_by_uid="u1",
        manifest_digest="md-agent-1", now_ms=1_700_000_000_011,
    )
    assert dedup2 is True and dup["delivery_id"] == handoff["delivery_id"]

    # 同 run 不同 digest ⇒ 新行；同 digest 不同 run ⇒ 也允许（按来源隔离）
    other, dedup3 = store.submit_handoff(
        conn, agent_run_id=run["run_id"], submitted_by_uid="u1",
        manifest_digest="md-agent-2", branch_id=branch["branch_id"],
        now_ms=1_700_000_000_012,
    )
    assert dedup3 is False and other["delivery_id"] != handoff["delivery_id"]
    run2 = store.create_run(
        conn, kind="subagent", trigger_kind="subagent", owner_uid="u1",
        now_ms=1_700_000_000_013,
    )
    same_digest_other_run, dedup4 = store.submit_handoff(
        conn, agent_run_id=run2["run_id"], submitted_by_uid="u1",
        manifest_digest="md-agent-1", now_ms=1_700_000_000_014,
    )
    assert dedup4 is False and same_digest_other_run["delivery_id"] != handoff["delivery_id"]

    assert len(store.list_handoffs(conn, agent_run_id=run["run_id"])) == 2
    assert len(store.list_handoffs(conn, branch_id=branch["branch_id"])) == 2
    # 旧 task 交付不在 handoff 列表里；get_handoff 也读不到它
    assert all(item["delivery_id"] != "dlv_task" for item in store.list_handoffs(conn))
    assert store.get_handoff(conn, "dlv_task") is None

    with pytest.raises(store.StoreError):
        store.submit_handoff(conn, agent_run_id="", submitted_by_uid="u1", manifest_digest="x")
    with pytest.raises(store.StoreError):
        store.submit_handoff(conn, agent_run_id="ar_1", submitted_by_uid="u1", manifest_digest="")


def test_acceptances_read_extended_fields_and_skip_legacy_rows(tmp_path):
    conn = _fresh_db(tmp_path)
    branch = store.create_branch(conn, name="acc", created_by_uid="u1")
    run = store.create_run(
        conn, kind="subagent", trigger_kind="subagent", branch_id=branch["branch_id"],
        owner_uid="u1", now_ms=1_700_000_000_000,
    )
    handoff, _ = store.submit_handoff(
        conn, agent_run_id=run["run_id"], submitted_by_uid="u1",
        manifest_digest="md-1", branch_id=branch["branch_id"], now_ms=1_700_000_000_001,
    )
    conn.execute(
        "INSERT INTO acceptance_tasks (acceptance_id, delivery_id, criteria_version,"
        " assignee_uid, assignee_kind, assignee_ref, grant_json, state, self_review,"
        " created_at_ms) VALUES ('acc_1', ?, 'v1', '', 'agent', 'reviewer-agent',"
        " '{\"scope\": [\"report\"]}', 'open', 0, 100)",
        (handoff["delivery_id"],),
    )
    conn.commit()
    items = store.list_acceptances(conn, branch_id=branch["branch_id"])
    assert len(items) == 1
    item = items[0]
    assert item["assignee_kind"] == "agent"
    assert item["assignee_ref"] == "reviewer-agent"
    assert item["assignee_uid"] == ""
    assert item["grant"] == {"scope": ["report"]}
    assert item["verdict"] is None
    assert item["self_review"] is False


# ── merge ─────────────────────────────────────────────────────────────────


def test_merge_record_uses_rebase_only(tmp_path):
    conn = _fresh_db(tmp_path)
    branch = store.create_branch(conn, name="mg", created_by_uid="u1")
    merge = store.record_merge(
        conn,
        branch_id=branch["branch_id"],
        status="applied",
        target_ref="main",
        target_old_commit="m0",
        target_new_commit="m1",
        base_commit="c0",
        pre_rebase_head="c1",
        rebased_head="c1'",
        acceptance_id="acc_1",
        actor_uid="u1",
        request_id="req-1",
        now_ms=1_700_000_000_000,
    )
    assert merge["strategy"] == "rebase"
    assert merge["status"] == "applied"
    assert merge["target_old_commit"] == "m0"
    assert merge["target_new_commit"] == "m1"
    assert merge["acceptance_id"] == "acc_1"
    assert merge["conflict_files"] == []

    conflict = store.record_merge(
        conn, branch_id=branch["branch_id"], status="conflict",
        conflict_files=["src/a.py"], now_ms=1_700_000_000_001,
    )
    assert conflict["status"] == "conflict"
    assert conflict["conflict_files"] == ["src/a.py"]
    assert len(store.list_merges(conn, branch["branch_id"])) == 2
    with pytest.raises(store.StoreError):
        store.record_merge(conn, branch_id=branch["branch_id"], status="merged")


# ── owner 隔离 + 旧库兼容 ─────────────────────────────────────────────────


def test_list_branches_owner_isolation(tmp_path):
    conn = _fresh_db(tmp_path)
    mine = store.create_branch(conn, name="mine", created_by_uid="u1")
    # 分支不是 u2 建的，但挂了一条 u2 的 run ⇒ u2 也能看到
    shared = store.create_branch(conn, name="shared", created_by_uid="u1")
    store.create_run(
        conn, kind="subagent", trigger_kind="subagent", branch_id=shared["branch_id"],
        owner_uid="u2", now_ms=now_ms(),
    )
    theirs = store.create_branch(conn, name="theirs", created_by_uid="u3")

    assert {item["branch_id"] for item in store.list_branches(conn, owner_uid="u1")} == {
        mine["branch_id"],
        shared["branch_id"],
    }
    assert {item["branch_id"] for item in store.list_branches(conn, owner_uid="u2")} == {
        shared["branch_id"]
    }
    assert {item["branch_id"] for item in store.list_branches(conn, owner_uid="u3")} == {
        theirs["branch_id"]
    }
    assert store.list_branches(conn, owner_uid="nobody") == []
    assert len(store.list_branches(conn)) == 3  # owner_uid=None 不平铺（仅内部用）


def test_reads_on_pre_044_db_return_empty_and_writes_fail_loudly(tmp_path):
    conn = _empty_db(tmp_path)
    assert store.get_branch(conn, "ab_x") is None
    assert store.list_branches(conn, owner_uid="u1") == []
    assert store.get_run(conn, "ar_x") is None
    assert store.list_runs(conn, owner_uid="u1") == []
    assert store.list_attempts(conn, "ar_x") == []
    assert store.get_active_attempt(conn, "ar_x") is None
    assert store.list_checkpoints(conn, "ar_x") == []
    assert store.list_effects(conn, "ar_x") == []
    assert store.has_unknown_effect(conn, "ar_x") is False
    assert store.list_events(conn, "ar_x") == []
    assert store.list_handoffs(conn) == []
    assert store.get_handoff(conn, "dlv_x") is None
    assert store.list_acceptances(conn, branch_id="ab_x") == []
    assert store.list_merges(conn, "ab_x") == []

    with pytest.raises(store.StoreError):
        store.create_branch(conn, created_by_uid="u1")
    with pytest.raises(store.StoreError):
        store.create_run(conn, kind="manual", trigger_kind="manual")
