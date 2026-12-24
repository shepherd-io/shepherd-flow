"""0.5.0 · #315B —— ``GET /v1/tasks/{taskId}/execution`` 执行读面。

真源：0.5.0 长任务执行设计 §5.1–§5.3 + ``docs/contracts/api-v1.yaml``（TaskExecution）
+ ``docs/design/api-and-state-integrity.md`` §7.6。

本文件覆盖（定向，不跑全量）：

1. 权限：不可见与不存在同 404；项目成员按 ``issue:read`` 可见；task_key 同口径解析；
2. 只读：不调用 ``_expire_claims``、不写任何表、不产生 ``domain_events``；
   过期只是投影（DB 里 state 仍是 active）；
3. 0 / 1 / 多次 claim、claim 过期投影、attempt_count、attempt_no 绝对序号；
4. current_run（非终态、倒序一条、heartbeat_age_ms）；
5. attempts 分页 / limit 1–100 非法值 400 / before_fence / next_before_fence；
6. last_failure 三类候选、取最新、固定 tie-break、agent_run 失败不误挂到 attempt；
7. agent_runs 只按 source_task_id 关联且脱敏（不含 result/context/owner/error_summary）；
8. 老库缺列 / 缺表降级不 500；
9. 契约一致性（yaml 路径 + schema + served_operations）。
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any

import pytest
import yaml
from _api_world import World

from shepherd.api import app as app_module

PRJ = "prj-1"
STORY = "story-1"
PHASE = "phase-1"
TASK = "task-1"
NOW = 10_000

_OLD_RUNS_DDL = """
CREATE TABLE runs (
  run_id               TEXT PRIMARY KEY,
  task_id              TEXT NOT NULL,
  claim_id             TEXT NOT NULL,
  fence                INTEGER NOT NULL,
  uid                  TEXT NOT NULL,
  agent_id             TEXT NOT NULL DEFAULT '',
  device_label         TEXT NOT NULL DEFAULT '',
  branch               TEXT NOT NULL DEFAULT '',
  workspace_id         TEXT NOT NULL DEFAULT '',
  state                TEXT NOT NULL
                       CHECK (state IN ('running','blocked','cancel_requested','stopped','orphaned','expired')),
  started_at_ms        INTEGER NOT NULL,
  heartbeat_at_ms      INTEGER NOT NULL,
  stop_requested_at_ms INTEGER,
  stop_confirmed_at_ms INTEGER,
  ended_at_ms          INTEGER,
  note                 TEXT NOT NULL DEFAULT ''
);
"""


@pytest.fixture()
def world(tmp_path, monkeypatch):
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(tmp_path / "absent-identity.db"))
    w = World(tmp_path)
    w.app._now = lambda: NOW
    try:
        yield w
    finally:
        w.close()


# ── 造数 / 请求 helper ────────────────────────────────────────────────────

def _seed(world: World, *, assignee: str = "") -> None:
    world.add_project(PRJ)
    # 0.6.0 · #408：本文件既有用例断言的是「租约到期即投影 expired」的旧语义 —— 现在是
    # 显式 opt-in 的 claim_lease_expiry='lazy'；默认 off 的读面见 tests/test_claim_lease_expiry.py
    world._conn.execute("UPDATE projects SET claim_lease_expiry = 'lazy' WHERE id = ?", (PRJ,))
    world._conn.commit()
    world.add_story(STORY, PRJ)
    world.add_phase(PHASE, STORY)
    world.add_task(TASK, phase_id=PHASE, story_id=STORY, assignee=assignee)


def _token(world: World, uid: str = "uid-a", *, role: str = "developer") -> str:
    token = world.mint(uid, label="box-a")
    world.add_member(uid, role, project_id=PRJ)
    return token


def _get(world: World, token: str, target: str = f"/v1/tasks/{TASK}/execution"):
    return world.get(target, token=token)


def _write(world: World, sql: str, params: tuple[Any, ...] = ()) -> None:
    conn = world.writer()
    try:
        conn.execute(sql, params)
        conn.commit()
    finally:
        conn.close()


def _insert_claim(
    world: World,
    claim_id: str,
    *,
    fence: int,
    state: str = "active",
    lease_expires_at_ms: int = 9_000,
    created_at_ms: int = 1_000,
    released_at_ms: int | None = None,
    release_reason: str = "",
    uid: str = "uid-a",
    agent_id: str = "agent-a",
    task_id: str = TASK,
) -> None:
    _write(
        world,
        "INSERT INTO task_claims (claim_id, task_id, uid, agent_id, fence, state,"
        " lease_expires_at_ms, created_at_ms, released_at_ms, release_reason)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            claim_id, task_id, uid, agent_id, fence, state, lease_expires_at_ms,
            created_at_ms, released_at_ms, release_reason,
        ),
    )


def _insert_run(
    world: World,
    run_id: str,
    claim_id: str,
    *,
    fence: int = 1,
    state: str = "running",
    started_at_ms: int = 2_000,
    heartbeat_at_ms: int = 2_500,
    ended_at_ms: int | None = None,
    stop_confirmed_at_ms: int | None = None,
    outcome: str = "unknown",
    result_summary: str = "",
    error_code: str = "",
    branch: str = "",
    workspace_id: str = "",
    task_id: str = TASK,
) -> None:
    _write(
        world,
        "INSERT INTO runs (run_id, task_id, claim_id, fence, uid, agent_id, branch,"
        " workspace_id, state, started_at_ms, heartbeat_at_ms, stop_confirmed_at_ms,"
        " ended_at_ms, outcome, result_summary, error_code)"
        " VALUES (?, ?, ?, ?, 'uid-a', 'agent-a', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            run_id, task_id, claim_id, fence, branch, workspace_id, state,
            started_at_ms, heartbeat_at_ms, stop_confirmed_at_ms, ended_at_ms,
            outcome, result_summary, error_code,
        ),
    )


def _insert_agent_run(
    world: World,
    run_id: str,
    *,
    status: str = "succeeded",
    source_task_id: str | None = TASK,
    source_run_id: str | None = None,
    role: str = "executor",
    branch_id: str | None = "ab_1",
    error_code: str = "",
    error_summary: str = "",
    owner_profile: str = "",
    context_manifest_json: str = "{}",
    started_at_ms: int = 1_000,
    ended_at_ms: int | None = None,
) -> None:
    _write(
        world,
        "INSERT INTO agent_runs (run_id, kind, trigger_kind, root_run_id, created_at_ms,"
        " status, source_task_id, source_run_id, role, branch_id, error_code,"
        " error_summary, owner_profile, context_manifest_json, started_at_ms, ended_at_ms)"
        " VALUES (?, 'subagent', 'subagent', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            run_id, run_id, started_at_ms, status, source_task_id, source_run_id,
            role, branch_id, error_code, error_summary, owner_profile,
            context_manifest_json, started_at_ms, ended_at_ms,
        ),
    )


def _attempt_by_no(payload: dict[str, Any], attempt_no: int) -> dict[str, Any]:
    for item in payload["attempts"]:
        if item["attempt_no"] == attempt_no:
            return item
    raise AssertionError(f"没有 attempt_no={attempt_no}: {payload['attempts']}")


# ══════════════════════════════════════════════════════════════════════════
# ① 权限：不可见与不存在同 404
# ══════════════════════════════════════════════════════════════════════════

def test_invisible_and_missing_are_the_same_404(world: World):
    _seed(world)
    member = _token(world, "uid-a")
    outsider = world.mint("uid-outsider", label="box-b")  # 不是项目成员

    hidden = _get(world, outsider)
    missing = _get(world, member, "/v1/tasks/task-missing/execution")

    assert hidden.status == 404
    assert missing.status == 404
    assert hidden.payload["code"] == "task_not_found"
    assert missing.payload["code"] == "task_not_found"
    assert hidden.payload["code"] == missing.payload["code"]
    assert hidden.payload.get("details") == missing.payload.get("details")

    ok = _get(world, member)
    assert ok.status == 200, ok.payload
    # 拒绝只落审计，不改业务库
    assert _get(world, member).status == 200


def test_reporter_can_read_and_task_key_resolves_like_id(world: World):
    _seed(world)
    _write(world, "UPDATE flow_tasks SET task_key = 'T-00-001' WHERE id = ?", (TASK,))
    reporter = _token(world, "uid-reporter", role="reporter")

    by_id = _get(world, reporter)
    by_key = _get(world, reporter, "/v1/tasks/T-00-001/execution")

    assert by_id.status == 200, by_id.payload
    assert by_key.status == 200, by_key.payload
    assert by_key.payload["task_id"] == TASK
    assert by_key.payload["task_key"] == "T-00-001"
    assert by_id.payload["task_key"] == "T-00-001"


def test_unknown_query_parameter_is_rejected(world: World):
    _seed(world)
    token = _token(world)
    response = _get(world, token, f"/v1/tasks/{TASK}/execution?bogus=1")
    assert response.status == 400
    assert response.payload["code"] == "invalid_argument"
    assert response.payload["details"]["reason"] == "unknown_parameter"
    offset = _get(world, token, f"/v1/tasks/{TASK}/execution?offset=2")
    assert offset.status == 400
    assert offset.payload["code"] == "offset_not_supported"


# ══════════════════════════════════════════════════════════════════════════
# ② 只读：不调用 _expire_claims、不写表、不产生事件；过期只是投影
# ══════════════════════════════════════════════════════════════════════════

def _table_counts(world: World) -> dict[str, int]:
    conn = sqlite3.connect(world.db_path)
    try:
        tables = [
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            ).fetchall()
        ]
        return {
            name: int(conn.execute(f"SELECT COUNT(*) FROM {name}").fetchone()[0])
            for name in tables
        }
    finally:
        conn.close()


def test_read_is_pure_projection_and_never_writes(world: World, monkeypatch):
    _seed(world)
    token = _token(world)
    # active 而租约已过期（lease <= NOW）
    _insert_claim(world, "claim-1", fence=1, state="active", lease_expires_at_ms=NOW)

    import shepherd.flow.commands as flow_commands

    def _boom(*args: Any, **kwargs: Any):  # 读路径调它 = 失败
        raise AssertionError("read path must not call _expire_claims")

    monkeypatch.setattr(flow_commands, "_expire_claims", _boom)

    before_counts = _table_counts(world)
    response = _get(world, token)
    after_counts = _table_counts(world)

    assert response.status == 200, response.payload
    claim = response.payload["claim"]
    assert claim["state"] == "active"  # DB 原值不改
    assert claim["effective_state"] == "expired"
    assert claim["lease_expired"] is True
    assert claim["lease_expires_at_ms"] == NOW
    assert before_counts == after_counts

    # 库里也仍然是 active（投影不落库）
    conn = sqlite3.connect(world.db_path)
    try:
        state = conn.execute(
            "SELECT state FROM task_claims WHERE claim_id = 'claim-1'"
        ).fetchone()[0]
        assert state == "active"
    finally:
        conn.close()


def test_active_claim_not_expired_projection(world: World):
    _seed(world)
    token = _token(world)
    _insert_claim(world, "claim-1", fence=1, state="active", lease_expires_at_ms=NOW + 1)
    payload = _get(world, token).payload
    assert payload["claim"]["state"] == "active"
    assert payload["claim"]["effective_state"] == "active"
    assert payload["claim"]["lease_expired"] is False


def test_released_claim_is_returned_and_not_expired(world: World):
    _seed(world)
    token = _token(world)
    _insert_claim(
        world,
        "claim-1",
        fence=1,
        state="released",
        lease_expires_at_ms=NOW - 1,
        released_at_ms=5_000,
        release_reason="released",
    )
    payload = _get(world, token).payload
    assert payload["claim"]["state"] == "released"
    assert payload["claim"]["effective_state"] == "released"
    assert payload["claim"]["lease_expired"] is False
    assert payload["claim"]["released_at_ms"] == 5_000
    assert payload["claim"]["release_reason"] == "released"


# ══════════════════════════════════════════════════════════════════════════
# ③ 0 / 1 / 多次 claim；attempt_count / attempt_no / 分页
# ══════════════════════════════════════════════════════════════════════════

def test_zero_claims_payload_shape(world: World):
    _seed(world, assignee="uid-a")
    token = _token(world)
    response = _get(world, token)

    assert response.status == 200
    payload = response.payload
    assert set(payload) == {
        "task_id", "issue_id", "task_key", "status", "assignee", "role_key", "now_ms",
        "attempt_count", "claim", "current_run", "last_failure", "attempts",
        "next_before_fence", "agent_runs",
    }
    assert payload["task_id"] == TASK
    assert payload["issue_id"] == STORY
    assert payload["status"] == "open"
    assert payload["assignee"] == "uid-a"
    assert payload["now_ms"] == NOW
    assert payload["attempt_count"] == 0
    assert payload["claim"] is None
    assert payload["current_run"] is None
    assert payload["last_failure"] is None
    assert payload["attempts"] == []
    assert payload["next_before_fence"] is None
    assert payload["agent_runs"] == []


def test_claims_attempt_count_and_absolute_attempt_no_pagination(world: World):
    _seed(world)
    token = _token(world)
    for fence in (1, 2, 3):
        _insert_claim(
            world,
            f"claim-{fence}",
            fence=fence,
            state="released",
            lease_expires_at_ms=8_000 + fence,
            created_at_ms=1_000 + fence,
            released_at_ms=1_500 + fence,
            release_reason="released",
        )

    full = _get(world, token).payload
    assert full["attempt_count"] == 3
    assert [item["attempt_no"] for item in full["attempts"]] == [3, 2, 1]
    assert [item["claim"]["claim_id"] for item in full["attempts"]] == [
        "claim-3", "claim-2", "claim-1",
    ]
    assert full["next_before_fence"] is None

    # 第一页（limit=2）：最新两条，next_before_fence = 本页最旧一条的 fence
    page1 = _get(world, token, f"/v1/tasks/{TASK}/execution?limit=2").payload
    assert page1["attempt_count"] == 3  # 全量行数，不是页内数量
    assert [item["attempt_no"] for item in page1["attempts"]] == [3, 2]
    assert page1["next_before_fence"] == 2

    # 第二页：fence < 2 ⇒ 只剩 fence=1，attempt_no 仍是绝对 1（不按页内重算）
    page2 = _get(
        world, token, f"/v1/tasks/{TASK}/execution?limit=2&before_fence=2"
    ).payload
    assert [item["attempt_no"] for item in page2["attempts"]] == [1]
    assert page2["attempts"][0]["claim"]["claim_id"] == "claim-1"
    assert page2["next_before_fence"] is None
    assert page2["attempt_count"] == 3


def test_before_fence_takes_strictly_older_rows(world: World):
    _seed(world)
    token = _token(world)
    for fence in (1, 2, 3):
        _insert_claim(world, f"claim-{fence}", fence=fence, state="released")
    payload = _get(
        world, token, f"/v1/tasks/{TASK}/execution?before_fence=3"
    ).payload
    assert [item["claim"]["fence"] for item in payload["attempts"]] == [2, 1]
    assert payload["next_before_fence"] is None


@pytest.mark.parametrize("raw", ["0", "101", "-1", "abc", "1.5"])
def test_invalid_limit_is_400(world: World, raw: str):
    _seed(world)
    token = _token(world)
    response = _get(world, token, f"/v1/tasks/{TASK}/execution?limit={raw}")
    assert response.status == 400, response.payload
    assert response.payload["code"] == "invalid_argument"
    assert response.payload["details"]["reason"] == "invalid_limit"


@pytest.mark.parametrize("raw", ["-1", "abc"])
def test_invalid_before_fence_is_400(world: World, raw: str):
    _seed(world)
    token = _token(world)
    response = _get(world, token, f"/v1/tasks/{TASK}/execution?before_fence={raw}")
    assert response.status == 400
    assert response.payload["code"] == "invalid_argument"
    assert response.payload["details"]["reason"] == "invalid_before_fence"


def test_limit_accepts_boundaries(world: World):
    _seed(world)
    token = _token(world)
    for fence in (1, 2):
        _insert_claim(world, f"claim-{fence}", fence=fence, state="released")
    for limit in (1, 100):
        response = _get(world, token, f"/v1/tasks/{TASK}/execution?limit={limit}")
        assert response.status == 200, response.payload


# ══════════════════════════════════════════════════════════════════════════
# ④ current_run / attempts.runs / failure
# ══════════════════════════════════════════════════════════════════════════

def test_current_run_and_attempt_runs_order(world: World):
    _seed(world)
    token = _token(world)
    _insert_claim(world, "claim-1", fence=1, state="active", lease_expires_at_ms=NOW + 5_000)
    _insert_run(
        world, "run-1", "claim-1", fence=1, state="stopped", started_at_ms=2_000,
        heartbeat_at_ms=2_500, ended_at_ms=4_000, outcome="failed",
        result_summary="测试未通过", error_code="tests_failed",
        branch="task/b1", workspace_id="/w/old",
    )
    _insert_run(
        world, "run-2", "claim-1", fence=1, state="running", started_at_ms=6_000,
        heartbeat_at_ms=6_500, outcome="unknown", branch="task/b2", workspace_id="/w/new",
    )

    payload = _get(world, token).payload
    current = payload["current_run"]
    assert current == {
        "run_id": "run-2",
        "claim_id": "claim-1",
        "branch": "task/b2",
        "workspace_id": "/w/new",
        "state": "running",
        "outcome": "unknown",
        "heartbeat_at_ms": 6_500,
        "heartbeat_age_ms": 3_500,
    }

    attempt = _attempt_by_no(payload, 1)
    assert [run["run_id"] for run in attempt["runs"]] == ["run-2", "run-1"]
    first, second = attempt["runs"]
    assert first["summary"] == ""
    assert first["ended_at_ms"] is None
    assert second["summary"] == "测试未通过"
    assert second["outcome"] == "failed"
    assert second["error_code"] == "tests_failed"
    assert second["branch"] == "task/b1"
    assert second["workspace_id"] == "/w/old"
    assert second["started_at_ms"] == 2_000
    assert second["heartbeat_at_ms"] == 2_500
    assert second["ended_at_ms"] == 4_000
    # attempt failure 来自该 claim 的 run failure
    assert attempt["failure"] == {
        "source": "run",
        "attempt_no": 1,
        "claim_id": "claim-1",
        "run_id": "run-1",
        "error_code": "tests_failed",
        "occurred_at_ms": 4_000,
    }
    assert payload["last_failure"] == attempt["failure"]


def test_current_run_none_when_all_runs_terminal(world: World):
    _seed(world)
    token = _token(world)
    _insert_claim(world, "claim-1", fence=1, state="released")
    _insert_run(
        world, "run-1", "claim-1", fence=1, state="stopped", started_at_ms=2_000,
        heartbeat_at_ms=2_500, ended_at_ms=3_000, outcome="succeeded",
    )
    payload = _get(world, token).payload
    assert payload["current_run"] is None
    assert payload["last_failure"] is None


@pytest.mark.parametrize("state", ["running", "blocked", "cancel_requested"])
def test_current_run_accepts_nonterminal_states(world: World, state: str):
    _seed(world)
    token = _token(world)
    _insert_claim(world, "claim-1", fence=1, state="active", lease_expires_at_ms=NOW + 5_000)
    _insert_run(
        world, "run-1", "claim-1", fence=1, state=state, started_at_ms=2_000,
        heartbeat_at_ms=8_000,
    )
    payload = _get(world, token).payload
    assert payload["current_run"]["run_id"] == "run-1"
    assert payload["current_run"]["state"] == state
    assert payload["current_run"]["heartbeat_age_ms"] == 2_000


def test_heartbeat_age_never_negative(world: World):
    _seed(world)
    token = _token(world)
    _insert_claim(world, "claim-1", fence=1, state="active", lease_expires_at_ms=NOW + 5_000)
    _insert_run(
        world, "run-1", "claim-1", fence=1, state="running", started_at_ms=2_000,
        heartbeat_at_ms=NOW + 3_000,
    )
    payload = _get(world, token).payload
    assert payload["current_run"]["heartbeat_age_ms"] == 0


def test_run_without_ended_at_falls_back_to_stop_confirmed_then_heartbeat(world: World):
    _seed(world)
    token = _token(world)
    _insert_claim(world, "claim-1", fence=1, state="released")
    _insert_run(
        world, "run-1", "claim-1", fence=1, state="stopped", started_at_ms=2_000,
        heartbeat_at_ms=2_500, ended_at_ms=None, stop_confirmed_at_ms=3_300,
        outcome="failed", error_code="",
    )
    _insert_run(
        world, "run-2", "claim-1", fence=1, state="stopped", started_at_ms=1_000,
        heartbeat_at_ms=1_200, ended_at_ms=None, stop_confirmed_at_ms=None,
        outcome="failed", error_code="",
    )
    payload = _get(world, token).payload
    attempt = _attempt_by_no(payload, 1)
    runs = {run["run_id"]: run for run in attempt["runs"]}
    assert runs["run-1"]["ended_at_ms"] is None
    # run-1 用 stop_confirmed 3_300；run-2 用 heartbeat 1_200；最新 = run-1
    assert payload["last_failure"] == {
        "source": "run",
        "attempt_no": 1,
        "claim_id": "claim-1",
        "run_id": "run-1",
        "error_code": "run_failed",
        "occurred_at_ms": 3_300,
    }


# ══════════════════════════════════════════════════════════════════════════
# ⑤ last_failure 候选、取最新、tie-break；agent_run 不误挂 attempt
# ══════════════════════════════════════════════════════════════════════════

def test_cancelled_and_unknown_are_not_failures(world: World):
    _seed(world)
    token = _token(world)
    _insert_claim(world, "claim-1", fence=1, state="active", lease_expires_at_ms=NOW + 5_000)
    _insert_run(
        world, "run-cancelled", "claim-1", fence=1, state="stopped",
        started_at_ms=1_000, heartbeat_at_ms=1_000, ended_at_ms=2_000, outcome="cancelled",
    )
    _insert_run(
        world, "run-unknown", "claim-1", fence=1, state="stopped",
        started_at_ms=3_000, heartbeat_at_ms=3_000, ended_at_ms=4_000, outcome="unknown",
    )
    payload = _get(world, token).payload
    assert payload["last_failure"] is None
    assert _attempt_by_no(payload, 1)["failure"] is None


def test_agent_run_failure_is_top_level_only_not_attached_to_attempt(world: World):
    _seed(world)
    token = _token(world)
    _insert_claim(world, "claim-1", fence=1, state="active", lease_expires_at_ms=NOW + 5_000)
    _insert_run(
        world, "run-ok", "claim-1", fence=1, state="stopped", started_at_ms=1_000,
        heartbeat_at_ms=1_000, ended_at_ms=2_000, outcome="succeeded",
    )
    _insert_agent_run(
        world, "ar-failed", status="failed", error_code="",
        started_at_ms=2_000, ended_at_ms=5_000, source_run_id="run-ok",
    )

    payload = _get(world, token).payload
    assert payload["last_failure"] == {
        "source": "agent_run",
        "attempt_no": None,
        "claim_id": None,
        "run_id": "ar-failed",
        "error_code": "agent_run_failed",
        "occurred_at_ms": 5_000,
    }
    # agent_runs 的失败不归属到某个 attempt
    assert _attempt_by_no(payload, 1)["failure"] is None


def test_lease_expired_candidate_and_latest_wins(world: World):
    _seed(world)
    token = _token(world)
    _insert_claim(world, "claim-1", fence=1, state="released", created_at_ms=1_000)
    _insert_run(
        world, "run-1", "claim-1", fence=1, state="stopped", started_at_ms=2_000,
        heartbeat_at_ms=2_000, ended_at_ms=4_000, outcome="failed",
        error_code="tests_failed",
    )
    # 最新 claim（fence=2）active 且租约过期 ⇒ lease_expired 6_000 更新
    _insert_claim(
        world, "claim-2", fence=2, state="active", lease_expires_at_ms=6_000,
        created_at_ms=5_000,
    )

    payload = _get(world, token).payload
    assert payload["claim"]["claim_id"] == "claim-2"
    assert payload["claim"]["effective_state"] == "expired"
    assert payload["claim"]["lease_expired"] is True
    assert payload["last_failure"] == {
        "source": "lease_expired",
        "attempt_no": 2,
        "claim_id": "claim-2",
        "run_id": None,
        "error_code": "lease_expired",
        "occurred_at_ms": 6_000,
    }
    # attempt 2 的 failure 也是 lease_expired；attempt 1 保留 run failure
    attempt2 = _attempt_by_no(payload, 2)
    assert attempt2["claim"]["effective_state"] == "expired"
    assert attempt2["failure"]["source"] == "lease_expired"
    attempt1 = _attempt_by_no(payload, 1)
    assert attempt1["failure"]["source"] == "run"
    assert attempt1["failure"]["error_code"] == "tests_failed"


def test_last_failure_tie_break_run_then_agent_run_then_lease_expired(world: World):
    # tie 1: run vs agent_run vs lease_expired 同一时刻 ⇒ run 胜
    _seed(world)
    token = _token(world)
    _insert_claim(
        world, "claim-1", fence=1, state="active", lease_expires_at_ms=8_000,
        created_at_ms=1_000,
    )
    _insert_run(
        world, "run-1", "claim-1", fence=1, state="stopped", started_at_ms=2_000,
        heartbeat_at_ms=2_000, ended_at_ms=8_000, outcome="failed", error_code="run_code",
    )
    _insert_agent_run(
        world, "ar-1", status="failed", error_code="ar_code",
        started_at_ms=2_000, ended_at_ms=8_000,
    )
    payload = _get(world, token).payload
    assert payload["last_failure"]["source"] == "run"
    assert payload["last_failure"]["run_id"] == "run-1"
    assert payload["last_failure"]["occurred_at_ms"] == 8_000


def test_last_failure_tie_break_agent_run_over_lease_expired(world: World):
    _seed(world)
    token = _token(world)
    _insert_claim(
        world, "claim-1", fence=1, state="active", lease_expires_at_ms=8_000,
        created_at_ms=1_000,
    )
    _insert_agent_run(
        world, "ar-1", status="failed", error_code="ar_code",
        started_at_ms=2_000, ended_at_ms=8_000,
    )
    payload = _get(world, token).payload
    assert payload["last_failure"]["source"] == "agent_run"
    assert payload["last_failure"]["run_id"] == "ar-1"
    assert payload["last_failure"]["error_code"] == "ar_code"


def test_older_claim_expired_does_not_become_last_failure(world: World):
    """§5.3 只取最新 claim 的 expired；旧 claim 过期不算最近失败（除非它自己的 attempt failure）。"""
    _seed(world)
    token = _token(world)
    _insert_claim(
        world, "claim-1", fence=1, state="expired", lease_expires_at_ms=9_000,
        released_at_ms=9_500, release_reason="expired",
    )
    _insert_claim(
        world, "claim-2", fence=2, state="active", lease_expires_at_ms=NOW + 5_000,
        created_at_ms=9_600,
    )
    payload = _get(world, token).payload
    assert payload["last_failure"] is None
    assert _attempt_by_no(payload, 1)["failure"]["source"] == "lease_expired"
    assert _attempt_by_no(payload, 2)["failure"] is None


# ══════════════════════════════════════════════════════════════════════════
# ⑥ agent_runs 关联与脱敏
# ══════════════════════════════════════════════════════════════════════════

def test_agent_runs_only_by_source_task_id_and_redacted(world: World):
    _seed(world)
    token = _token(world)
    _insert_claim(world, "claim-1", fence=1, state="active", lease_expires_at_ms=NOW + 5_000)
    _insert_run(
        world, "run-1", "claim-1", fence=1, state="running", started_at_ms=1_000,
        heartbeat_at_ms=1_000,
    )
    # 属于本 Task
    _insert_agent_run(
        world, "ar-old", status="succeeded", started_at_ms=1_000, ended_at_ms=2_000,
        role="executor", branch_id="ab-old", error_code="",
    )
    _insert_agent_run(
        world, "ar-new", status="failed", started_at_ms=3_000, ended_at_ms=4_000,
        role="reviewer", branch_id=None, error_code="tests_failed",
        owner_profile="secret-owner-profile", error_summary="secret-error-summary",
        context_manifest_json='{"secret": "context-manifest"}',
    )
    # 不属于本 Task（source_task_id 不同）但 source_run_id 撞了本 Task 的 run_id ⇒ 不得关联
    _insert_agent_run(
        world, "ar-other", status="failed", source_task_id="task-other",
        source_run_id="run-1", started_at_ms=5_000, ended_at_ms=6_000,
    )

    response = _get(world, token)
    assert response.status == 200, response.payload
    items = response.payload["agent_runs"]
    assert [item["run_id"] for item in items] == ["ar-new", "ar-old"]
    assert set(items[0]) == {
        "run_id", "status", "role", "branch_id", "error_code",
        "started_at_ms", "ended_at_ms",
    }
    assert items[0]["branch_id"] is None
    assert items[0]["role"] == "reviewer"
    assert items[0]["error_code"] == "tests_failed"
    assert items[1]["branch_id"] == "ab-old"
    raw = json.dumps(response.payload, ensure_ascii=False)
    assert "secret-owner-profile" not in raw
    assert "secret-error-summary" not in raw
    assert "context-manifest" not in raw
    assert "ar-other" not in raw


# ══════════════════════════════════════════════════════════════════════════
# ⑦ 老库缺列 / 缺表降级
# ══════════════════════════════════════════════════════════════════════════

def test_old_runs_table_without_terminal_columns(world: World):
    _seed(world)
    token = _token(world)
    _insert_claim(world, "claim-1", fence=1, state="released")
    conn = world.writer()
    try:
        conn.execute("DROP TABLE runs")
        conn.executescript(_OLD_RUNS_DDL)
        conn.execute(
            "INSERT INTO runs (run_id, task_id, claim_id, fence, uid, state,"
            " started_at_ms, heartbeat_at_ms, ended_at_ms)"
            " VALUES ('run-old', ?, 'claim-1', 1, 'uid-a', 'stopped', 2000, 2500, 3000)",
            (TASK,),
        )
        conn.commit()
    finally:
        conn.close()

    response = _get(world, token)
    assert response.status == 200, response.payload
    attempt = _attempt_by_no(response.payload, 1)
    run = attempt["runs"][0]
    assert run["run_id"] == "run-old"
    assert run["outcome"] == "unknown"
    assert run["summary"] == ""
    assert run["error_code"] == ""
    assert attempt["failure"] is None
    assert response.payload["last_failure"] is None


def test_missing_tables_degrade_to_empty_arrays(world: World):
    _seed(world)
    token = _token(world)
    conn = world.writer()
    try:
        conn.execute("DROP TABLE task_claims")
        conn.execute("DROP TABLE runs")
        conn.execute("DROP TABLE agent_runs")
        conn.commit()
    finally:
        conn.close()

    response = _get(world, token)
    assert response.status == 200, response.payload
    payload = response.payload
    assert payload["attempt_count"] == 0
    assert payload["claim"] is None
    assert payload["current_run"] is None
    assert payload["last_failure"] is None
    assert payload["attempts"] == []
    assert payload["agent_runs"] == []


# ══════════════════════════════════════════════════════════════════════════
# ⑧ 契约一致性
# ══════════════════════════════════════════════════════════════════════════

def test_contract_declares_execution_read_operation_and_schema():
    op = "GET /v1/tasks/{taskId}/execution"
    assert op in app_module.contract_operations()
    assert op in app_module.served_operations()
    assert op in app_module.routed_operations()

    document = yaml.safe_load(app_module.contract_path().read_text(encoding="utf-8"))
    operation = document["paths"]["/v1/tasks/{taskId}/execution"]["get"]
    assert operation["responses"]["200"]["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/TaskExecution"
    }
    schema = document["components"]["schemas"]["TaskExecution"]
    for field in (
        "task_id", "issue_id", "task_key", "status", "assignee", "role_key", "now_ms",
        "attempt_count", "claim", "current_run", "last_failure", "attempts",
        "agent_runs",
    ):
        assert field in schema["properties"]


def test_openapi_publishes_the_new_path(world: World):
    token = _token(world)
    response = _get(world, token, "/openapi.json")
    assert response.status == 200
    assert "/v1/tasks/{taskId}/execution" in response.payload["paths"]
    assert "TaskExecution" in response.payload["components"]["schemas"]
