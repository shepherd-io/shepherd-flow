"""0.5.0 · #315C —— Issue 详情里每个 Task 的 ``execution`` 摘要（批量读）。

真源：0.5.0 长任务执行设计 §5.4 + ``docs/contracts/api-v1.yaml``（Task.execution →
TaskExecutionSummary）+ ``docs/design/api-and-state-integrity.md`` §7.7。

本文件覆盖（定向，不跑全量）：

1. Issue 详情每个 Task 的 ``execution`` 与直接调 ``get_task_execution`` 同数据时逐字段一致；
2. 0 / 1 / 多 Task；多 claim / run；过期 claim；run failed；agent_run failed；无失败；
   attempt_count 正确；last_failure 取最新与 tie-break；
3. N+1 检查：1 个 Task 与 5 个 Task 时读取该 Issue 的 SQL 查询次数相同（同一批 IN 查询）；
4. 隐藏 Issue 仍然 404（不改权限）；只读不调用 ``_expire_claims``；
   老库缺表 / 缺列（runs 058 三列、agent_runs.source_task_id）不 500；
5. ``now_ms`` 一次请求取一次：整页 Task 的过期投影与 heartbeat_age_ms 用同一个 now；
6. 契约一致性（Task.execution + TaskExecutionSummary schema）。
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any

import pytest
import yaml
from _api_world import World

from shepherd.api import app as app_module
from shepherd.api import reads

PRJ = "prj-1"
STORY = "story-1"
PHASE = "phase-1"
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

_SUMMARY_KEYS = {"claim", "current_run", "attempt_count", "last_failure"}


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

def _seed(world: World, *, task_ids: tuple[str, ...] = ("task-1",)) -> None:
    world.add_project(PRJ)
    # 0.6.0 · #408：本文件既有用例断言的是「租约到期即投影 expired」的旧语义 —— 现在是
    # 显式 opt-in 的 claim_lease_expiry='lazy'；默认 off 的读面见 tests/test_claim_lease_expiry.py
    world._conn.execute("UPDATE projects SET claim_lease_expiry = 'lazy' WHERE id = ?", (PRJ,))
    world._conn.commit()
    world.add_story(STORY, PRJ)
    world.add_phase(PHASE, STORY)
    for index, task_id in enumerate(task_ids, start=1):
        world.add_task(task_id, phase_id=PHASE, story_id=STORY, sequence=index)


def _token(world: World, uid: str = "uid-a", *, role: str = "developer") -> str:
    token = world.mint(uid, label="box-a")
    world.add_member(uid, role, project_id=PRJ)
    return token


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
    task_id: str = "task-1",
    fence: int,
    state: str = "active",
    lease_expires_at_ms: int = 9_000,
    created_at_ms: int = 1_000,
    released_at_ms: int | None = None,
    release_reason: str = "",
    uid: str = "uid-a",
    agent_id: str = "agent-a",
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
    task_id: str = "task-1",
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
    source_task_id: str | None = "task-1",
    source_run_id: str | None = None,
    role: str = "executor",
    branch_id: str | None = "ab_1",
    error_code: str = "",
    error_summary: str = "",
    started_at_ms: int = 1_000,
    ended_at_ms: int | None = None,
) -> None:
    _write(
        world,
        "INSERT INTO agent_runs (run_id, kind, trigger_kind, root_run_id, created_at_ms,"
        " status, source_task_id, source_run_id, role, branch_id, error_code,"
        " error_summary, owner_profile, context_manifest_json, started_at_ms, ended_at_ms)"
        " VALUES (?, 'subagent', 'subagent', ?, ?, ?, ?, ?, ?, ?, ?, ?, '', '{}', ?, ?)",
        (
            run_id, run_id, started_at_ms, status, source_task_id, source_run_id,
            role, branch_id, error_code, error_summary, started_at_ms, ended_at_ms,
        ),
    )


def _detail(world: World, token: str, target: str = f"/v1/issues/{STORY}"):
    response = world.get(target, token=token)
    assert response.status == 200, response.payload
    return response.payload


def _execution_of(detail: dict[str, Any], task_id: str) -> dict[str, Any]:
    for task in detail["tasks"]:
        if task["id"] == task_id:
            return task["execution"]
    raise AssertionError(f"detail 里没有 task {task_id}: {detail['tasks']}")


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


# ══════════════════════════════════════════════════════════════════════════
# ① 与专用执行读面逐字段一致
# ══════════════════════════════════════════════════════════════════════════

def test_issue_task_execution_matches_dedicated_read_surface(world: World):
    _seed(world, task_ids=("task-1", "task-2", "task-3"))
    token = _token(world)

    # task-1：两次 claim；run failed + running；agent_run failed
    _insert_claim(world, "c1", task_id="task-1", fence=1, state="released",
                  lease_expires_at_ms=5_000, released_at_ms=5_100)
    _insert_claim(world, "c2", task_id="task-1", fence=2, state="active",
                  lease_expires_at_ms=NOW + 5_000, created_at_ms=6_000)
    _insert_run(world, "r1", "c1", task_id="task-1", fence=1, state="stopped",
                started_at_ms=2_000, heartbeat_at_ms=2_500, ended_at_ms=4_000,
                outcome="failed", error_code="tests_failed", result_summary="未通过")
    _insert_run(world, "r2", "c2", task_id="task-1", fence=2, state="running",
                started_at_ms=6_000, heartbeat_at_ms=6_500, branch="task/b2",
                workspace_id="/w/2")
    _insert_agent_run(world, "ar-1", source_task_id="task-1", status="failed",
                      error_code="boom", started_at_ms=2_000, ended_at_ms=7_000)
    # task-2：最新 claim 过期（active 但 lease <= NOW）
    _insert_claim(world, "c3", task_id="task-2", fence=1, state="active",
                  lease_expires_at_ms=NOW, created_at_ms=1_000)
    # task-3：没有任何记录

    detail = _detail(world, token)
    assert set(_execution_of(detail, "task-1")) == _SUMMARY_KEYS

    for task_id in ("task-1", "task-2", "task-3"):
        full = world.get(f"/v1/tasks/{task_id}/execution", token=token)
        assert full.status == 200, full.payload
        expected = {
            key: full.payload[key]
            for key in ("claim", "current_run", "attempt_count", "last_failure")
        }
        assert _execution_of(detail, task_id) == expected, task_id

    # 逐项关键事实（防「两边同错」）
    one = _execution_of(detail, "task-1")
    assert one["attempt_count"] == 2
    assert one["claim"]["claim_id"] == "c2"
    assert one["claim"]["effective_state"] == "active"
    assert one["current_run"]["run_id"] == "r2"
    assert one["current_run"]["heartbeat_age_ms"] == NOW - 6_500
    assert one["last_failure"]["source"] == "agent_run"
    assert one["last_failure"]["run_id"] == "ar-1"
    assert one["last_failure"]["attempt_no"] is None

    two = _execution_of(detail, "task-2")
    assert two["attempt_count"] == 1
    assert two["claim"]["state"] == "active"  # DB 原值不改
    assert two["claim"]["effective_state"] == "expired"
    assert two["claim"]["lease_expired"] is True
    assert two["current_run"] is None
    assert two["last_failure"] == {
        "source": "lease_expired",
        "attempt_no": 1,
        "claim_id": "c3",
        "run_id": None,
        "error_code": "lease_expired",
        "occurred_at_ms": NOW,
    }

    three = _execution_of(detail, "task-3")
    assert three == {"claim": None, "current_run": None, "attempt_count": 0, "last_failure": None}


def test_zero_task_issue_is_empty_and_does_not_fail(world: World):
    world.add_project(PRJ)
    world.add_story(STORY, PRJ)
    token = _token(world)
    detail = _detail(world, token)
    assert detail["tasks"] == []


# ══════════════════════════════════════════════════════════════════════════
# ② last_failure 取最新 / tie-break / 无失败
# ══════════════════════════════════════════════════════════════════════════

def test_last_failure_takes_newest_and_tie_break(world: World):
    _seed(world, task_ids=("task-1", "task-2", "task-3"))
    token = _token(world)

    # task-1：run failed 8_000 与 agent_run failed 8_000 同刻 ⇒ run 胜
    _insert_claim(world, "t1c1", task_id="task-1", fence=1, state="active",
                  lease_expires_at_ms=NOW + 5_000)
    _insert_run(world, "t1r1", "t1c1", task_id="task-1", fence=1, state="stopped",
                started_at_ms=2_000, heartbeat_at_ms=2_000, ended_at_ms=8_000,
                outcome="failed", error_code="")
    _insert_agent_run(world, "t1ar1", source_task_id="task-1", status="failed",
                      error_code="ar_code", started_at_ms=2_000, ended_at_ms=8_000)

    # task-2：agent_run failed 8_000 与 lease_expired 8_000 同刻 ⇒ agent_run 胜
    _insert_claim(world, "t2c1", task_id="task-2", fence=1, state="active",
                  lease_expires_at_ms=8_000)
    _insert_agent_run(world, "t2ar1", source_task_id="task-2", status="failed",
                      error_code="ar_code", started_at_ms=2_000, ended_at_ms=8_000)

    # task-3：只有 cancelled / unknown ⇒ 无失败
    _insert_claim(world, "t3c1", task_id="task-3", fence=1, state="active",
                  lease_expires_at_ms=NOW + 5_000)
    _insert_run(world, "t3r1", "t3c1", task_id="task-3", fence=1, state="stopped",
                started_at_ms=1_000, heartbeat_at_ms=1_000, ended_at_ms=2_000,
                outcome="cancelled")
    _insert_run(world, "t3r2", "t3c1", task_id="task-3", fence=1, state="stopped",
                started_at_ms=3_000, heartbeat_at_ms=3_000, ended_at_ms=4_000,
                outcome="unknown")

    detail = _detail(world, token)

    one = _execution_of(detail, "task-1")["last_failure"]
    assert one["source"] == "run"
    assert one["run_id"] == "t1r1"
    assert one["error_code"] == "run_failed"  # 空码 → run_failed
    assert one["attempt_no"] == 1
    assert one["occurred_at_ms"] == 8_000

    two = _execution_of(detail, "task-2")["last_failure"]
    assert two["source"] == "agent_run"
    assert two["run_id"] == "t2ar1"
    assert two["error_code"] == "ar_code"
    assert two["attempt_no"] is None

    three = _execution_of(detail, "task-3")
    assert three["last_failure"] is None
    assert three["current_run"] is None


def test_run_failed_newer_than_agent_run_wins(world: World):
    _seed(world)
    token = _token(world)
    _insert_claim(world, "c1", fence=1, state="released")
    _insert_run(world, "r1", "c1", fence=1, state="stopped", started_at_ms=1_000,
                heartbeat_at_ms=1_000, ended_at_ms=9_000, outcome="failed",
                error_code="tests_failed")
    _insert_agent_run(world, "ar1", status="failed", started_at_ms=1_000,
                      ended_at_ms=5_000, error_code="ar_code")
    detail = _detail(world, token)
    failure = _execution_of(detail, "task-1")["last_failure"]
    assert failure["source"] == "run"
    assert failure["run_id"] == "r1"
    assert failure["error_code"] == "tests_failed"
    assert failure["occurred_at_ms"] == 9_000


# ══════════════════════════════════════════════════════════════════════════
# ③ N+1 检查：查询次数不随 Task 数增加
# ══════════════════════════════════════════════════════════════════════════

def test_page_queries_do_not_grow_with_task_count(world: World, monkeypatch):
    one_task = "issue-one"
    five_tasks = "issue-five"
    world.add_project(PRJ)
    world.add_member("uid-a", "developer", project_id=PRJ)
    token = world.mint("uid-a", label="box-a")
    for issue_id, count in ((one_task, 1), (five_tasks, 5)):
        world.add_story(issue_id, PRJ)
        world.add_phase(f"ph-{issue_id}", issue_id)
        for index in range(1, count + 1):
            world.add_task(
                f"t-{issue_id}-{index}",
                phase_id=f"ph-{issue_id}",
                story_id=issue_id,
                sequence=index,
            )
    _insert_claim(world, "c-one", task_id="t-issue-one-1", fence=1, state="released")
    for index in range(1, 6):
        _insert_claim(
            world,
            f"c-five-{index}",
            task_id=f"t-issue-five-{index}",
            fence=1,
            state="released",
        )
        _insert_run(
            world,
            f"r-five-{index}",
            f"c-five-{index}",
            task_id=f"t-issue-five-{index}",
            fence=1,
            state="running",
            started_at_ms=1_000 + index,
            heartbeat_at_ms=1_500 + index,
        )

    calls: list[str] = []

    class _CountingConn:
        def __init__(self, real: sqlite3.Connection) -> None:
            self._real = real

        def execute(self, sql: str, *args: Any, **kwargs: Any):
            calls.append(str(sql))
            return self._real.execute(sql, *args, **kwargs)

        def __getattr__(self, name: str):
            return getattr(self._real, name)

    real_connect = app_module.db_access.connect_readonly

    def fake_connect(path: str | None):
        conn, readonly = real_connect(path)
        return (_CountingConn(conn) if conn is not None else None), readonly

    monkeypatch.setattr(app_module.db_access, "connect_readonly", fake_connect)

    # 预热 schema 内省缓存（静态事实，首个请求会把 PRAGMA 记进计数）
    assert world.get(f"/v1/issues/{one_task}", token=token).status == 200
    assert world.get(f"/v1/issues/{five_tasks}", token=token).status == 200

    calls.clear()
    one = world.get(f"/v1/issues/{one_task}", token=token)
    assert one.status == 200, one.payload
    one_calls = list(calls)

    calls.clear()
    five = world.get(f"/v1/issues/{five_tasks}", token=token)
    assert five.status == 200, five.payload
    five_calls = list(calls)

    assert len(one_calls) == len(five_calls), (one_calls, five_calls)
    for table in ("task_claims", "runs", "agent_runs"):
        assert sum(1 for sql in one_calls if f"FROM {table}" in sql) == 1
        assert sum(1 for sql in five_calls if f"FROM {table}" in sql) == 1

    claims_sql = [sql for sql in five_calls if "FROM task_claims" in sql]
    runs_sql = [sql for sql in five_calls if "FROM runs" in sql]
    agents_sql = [sql for sql in five_calls if "FROM agent_runs" in sql]
    assert "task_id IN (?,?,?,?,?)" in claims_sql[0]
    assert "task_id IN (?,?,?,?,?)" in runs_sql[0]
    assert "source_task_id IN (?,?,?,?,?)" in agents_sql[0]
    # 五个 Task 的摘要都在一页里，且每个都能看到自己的 claim
    assert [t["execution"]["attempt_count"] for t in five.payload["tasks"]] == [1] * 5


# ══════════════════════════════════════════════════════════════════════════
# ④ 权限不变 / 只读 / 老库降级
# ══════════════════════════════════════════════════════════════════════════

def test_hidden_issue_is_still_404(world: World):
    _seed(world)
    member = _token(world)
    outsider = world.mint("uid-outsider", label="box-b")  # 不是项目成员

    hidden = world.get(f"/v1/issues/{STORY}", token=outsider)
    missing = world.get("/v1/issues/story-missing", token=member)
    assert hidden.status == 404
    assert missing.status == 404
    assert hidden.payload["code"] == "story_not_found"
    assert missing.payload["code"] == "story_not_found"
    assert member and _detail(world, member)["tasks"][0]["id"] == "task-1"


def test_issue_detail_read_is_pure_and_never_expires_claims(world: World, monkeypatch):
    _seed(world)
    token = _token(world)
    _insert_claim(world, "c1", fence=1, state="active", lease_expires_at_ms=NOW)

    import shepherd.flow.commands as flow_commands

    def _boom(*args: Any, **kwargs: Any):
        raise AssertionError("read path must not call _expire_claims")

    monkeypatch.setattr(flow_commands, "_expire_claims", _boom)

    before = _table_counts(world)
    detail = _detail(world, token)
    after = _table_counts(world)

    task = _execution_of(detail, "task-1")
    assert task["claim"]["state"] == "active"
    assert task["claim"]["effective_state"] == "expired"
    assert task["claim"]["lease_expired"] is True
    assert before == after

    conn = sqlite3.connect(world.db_path)
    try:
        state = conn.execute("SELECT state FROM task_claims WHERE claim_id = 'c1'").fetchone()[0]
        assert state == "active"
    finally:
        conn.close()


def test_old_db_missing_tables_degrades_to_empty_summary(world: World):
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

    detail = _detail(world, token)
    assert _execution_of(detail, "task-1") == {
        "claim": None,
        "current_run": None,
        "attempt_count": 0,
        "last_failure": None,
    }


def test_old_runs_without_terminal_columns_degrades(world: World):
    _seed(world)
    token = _token(world)
    _insert_claim(world, "c1", fence=1, state="released")
    conn = world.writer()
    try:
        conn.execute("DROP TABLE runs")
        conn.executescript(_OLD_RUNS_DDL)
        conn.execute(
            "INSERT INTO runs (run_id, task_id, claim_id, fence, uid, state,"
            " started_at_ms, heartbeat_at_ms, ended_at_ms)"
            " VALUES ('run-old', 'task-1', 'c1', 1, 'uid-a', 'stopped', 2000, 2500, 3000)"
        )
        conn.commit()
    finally:
        conn.close()

    detail = _detail(world, token)
    execution = _execution_of(detail, "task-1")
    assert execution["last_failure"] is None
    assert execution["current_run"] is None
    assert execution["attempt_count"] == 1


def test_old_runs_without_terminal_columns_running_run_still_projects(world: World):
    _seed(world)
    token = _token(world)
    _insert_claim(world, "c1", fence=1, state="active", lease_expires_at_ms=NOW + 5_000)
    conn = world.writer()
    try:
        conn.execute("DROP TABLE runs")
        conn.executescript(_OLD_RUNS_DDL)
        conn.execute(
            "INSERT INTO runs (run_id, task_id, claim_id, fence, uid, state,"
            " started_at_ms, heartbeat_at_ms, ended_at_ms)"
            " VALUES ('run-old', 'task-1', 'c1', 1, 'uid-a', 'running', 2000, 2500, NULL)"
        )
        conn.commit()
    finally:
        conn.close()

    execution = _execution_of(_detail(world, token), "task-1")
    assert execution["current_run"]["run_id"] == "run-old"
    assert execution["current_run"]["outcome"] == "unknown"
    assert execution["current_run"]["heartbeat_age_ms"] == NOW - 2_500
    assert execution["last_failure"] is None


def test_old_agent_runs_without_source_task_id_column_degrades(world: World):
    _seed(world)
    token = _token(world)
    _insert_claim(world, "c1", fence=1, state="released")
    _insert_run(world, "r1", "c1", fence=1, state="stopped", started_at_ms=2_000,
                heartbeat_at_ms=2_500, ended_at_ms=4_000, outcome="succeeded")
    conn = world.writer()
    try:
        conn.execute("DROP TABLE agent_runs")
        conn.execute(
            "CREATE TABLE agent_runs (run_id TEXT PRIMARY KEY, status TEXT,"
            " started_at_ms INTEGER, ended_at_ms INTEGER, error_code TEXT)"
        )
        conn.execute(
            "INSERT INTO agent_runs (run_id, status, started_at_ms, ended_at_ms, error_code)"
            " VALUES ('ar-old', 'failed', 2000, 5000, 'boom')"
        )
        conn.commit()
    finally:
        conn.close()

    detail = _detail(world, token)
    execution = _execution_of(detail, "task-1")
    assert execution["attempt_count"] == 1
    assert execution["last_failure"] is None  # 缺列 ⇒ 不读、不猜、不 500


# ══════════════════════════════════════════════════════════════════════════
# ⑤ now_ms：整页同一个 now + 可选 now_ms
# ══════════════════════════════════════════════════════════════════════════

def test_whole_page_shares_one_now_for_projection_and_heartbeat_age(world: World):
    _seed(world, task_ids=("task-1", "task-2"))
    token = _token(world)
    _insert_claim(world, "c1", task_id="task-1", fence=1, state="active",
                  lease_expires_at_ms=NOW + 1)
    _insert_claim(world, "c2", task_id="task-2", fence=1, state="active",
                  lease_expires_at_ms=NOW)
    _insert_run(world, "r1", "c1", task_id="task-1", fence=1, state="running",
                started_at_ms=2_000, heartbeat_at_ms=6_000)

    detail = _detail(world, token)
    one = _execution_of(detail, "task-1")
    two = _execution_of(detail, "task-2")
    # 同一页、同一个 now=NOW：+1 未过期；NOW 已过期；heartbeat_age 用 NOW 算
    assert one["claim"]["effective_state"] == "active"
    assert one["claim"]["lease_expired"] is False
    assert one["current_run"]["heartbeat_age_ms"] == NOW - 6_000
    assert two["claim"]["effective_state"] == "expired"
    assert two["claim"]["lease_expired"] is True


def test_get_issue_accepts_explicit_now_ms():
    import tempfile

    from _flow_foundation_db import make_db

    tmp = tempfile.mkdtemp(prefix="issue-summary-now-")
    db_path = tmp + "/flow.db"
    try:
        conn = make_db(db_path)
        conn.execute("INSERT INTO projects (id, name, description, created_by, project_key)"
                     " VALUES ('prj-1', 'p', '', 'x', 'PRJ')")
        # 0.6.0 · #408：本用例断言的是「租约到期即投影 expired」的旧语义 = claim_lease_expiry='lazy'
        conn.execute("UPDATE projects SET claim_lease_expiry = 'lazy' WHERE id = 'prj-1'")
        conn.execute("INSERT INTO project_members (project_id, uid, role, granted_by,"
                     " granted_at_ms, revoked_at_ms, revoked_by)"
                     " VALUES ('prj-1', 'uid-a', 'developer', 'x', 1, NULL, '')")
        conn.execute("INSERT INTO issues (id, title, status, owner, assignee, flow,"
                     " project_id, created_at, updated_at, revision, type)"
                     " VALUES ('story-1', 't', 'open', 'x', '', '', 'prj-1', '2026-01-01',"
                     " '2026-01-01', 0, 'story')")
        conn.execute("INSERT INTO flow_phases (id, issue_id, title, sequence, status)"
                     " VALUES ('phase-1', 'story-1', 'p', 1, 'open')")
        conn.execute("INSERT INTO flow_tasks (id, phase_id, issue_id, title, sequence,"
                     " status, assignee) VALUES ('task-1', 'phase-1', 'story-1', 't', 1,"
                     " 'open', '')")
        conn.execute(
            "INSERT INTO task_claims (claim_id, task_id, uid, agent_id, fence, state,"
            " lease_expires_at_ms, created_at_ms) VALUES ('c1', 'task-1', 'uid-a',"
            " 'agent-a', 1, 'active', 5000, 1000)"
        )
        conn.commit()
    finally:
        conn.close()

    with sqlite3.connect(db_path) as read_conn:
        read_conn.row_factory = sqlite3.Row
        early = reads.get_issue(read_conn, "story-1", "uid-a", now_ms=4_999)
        boundary = reads.get_issue(read_conn, "story-1", "uid-a", now_ms=5_000)
    assert early is not None and boundary is not None
    early_claim = early["tasks"][0]["execution"]["claim"]
    boundary_claim = boundary["tasks"][0]["execution"]["claim"]
    assert early_claim["effective_state"] == "active"
    assert early_claim["lease_expired"] is False
    assert boundary_claim["effective_state"] == "expired"
    assert boundary_claim["lease_expired"] is True


def test_project_number_route_carries_execution_and_uses_app_now(world: World):
    world.add_project(PRJ, project_key="ABC")
    # 0.6.0 · #408：本用例断言「租约到期即投影 expired」的旧语义 = claim_lease_expiry='lazy'
    world._conn.execute("UPDATE projects SET claim_lease_expiry = 'lazy' WHERE id = ?", (PRJ,))
    world._conn.commit()
    world.add_story(STORY, PRJ)
    world.add_phase(PHASE, STORY)
    world.add_task("task-1", phase_id=PHASE, story_id=STORY)
    token = _token(world)
    _write(world, "UPDATE issues SET issue_key = 'ABC-1', issue_number = 1 WHERE id = ?", (STORY,))
    _write(
        world,
        "INSERT INTO task_claims (claim_id, task_id, uid, agent_id, fence, state,"
        " lease_expires_at_ms, created_at_ms) VALUES ('c1', 'task-1', 'uid-a',"
        " 'agent-a', 1, 'active', ?, 1000)",
        (NOW + 1,),
    )
    world.app._now = lambda: NOW + 1  # 接口层把 self._now() 传下去：boundary ⇒ 过期
    response = world.get(f"/v1/projects/{PRJ}/issues/1", token=token)
    assert response.status == 200, response.payload
    execution = response.payload["tasks"][0]["execution"]
    assert execution["claim"]["claim_id"] == "c1"
    assert execution["claim"]["effective_state"] == "expired"
    assert execution["claim"]["lease_expired"] is True
    assert execution["attempt_count"] == 1


# ══════════════════════════════════════════════════════════════════════════
# ⑥ 契约一致性
# ══════════════════════════════════════════════════════════════════════════

def test_contract_task_schema_declares_optional_execution_summary():
    document = yaml.safe_load(app_module.contract_path().read_text(encoding="utf-8"))
    schemas = document["components"]["schemas"]
    task_schema = schemas["Task"]
    execution = task_schema["properties"]["execution"]
    assert execution == {"$ref": "#/components/schemas/TaskExecutionSummary"}
    # 非 required：旧字段与旧响应不受影响
    assert "execution" not in (task_schema.get("required") or [])
    summary = schemas["TaskExecutionSummary"]
    assert set(summary["properties"]) == _SUMMARY_KEYS
    assert summary.get("required") is None
    serialized = json.dumps(summary, ensure_ascii=False)
    for ref in ("TaskExecutionClaim", "TaskExecutionCurrentRun", "TaskExecutionFailure"):
        assert ref in serialized
