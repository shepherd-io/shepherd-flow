"""0.5.0 · #314 / #315A —— ``runs`` 终态字段（迁移 058）与 ``stop-confirm`` 扩展。

真源：0.5.0 长任务执行设计 §4.1 / §4.2 + ``docs/contracts/api-v1.yaml``
（Run schema / ``POST /v1/runs/{runId}/stop-confirm``）+ ``docs/design/api-and-state-integrity.md`` §7.5。

本文件覆盖（定向，不跑全量）：

1. **迁移 058**：三列 + 默认值（``outcome='unknown'`` / 空串）+ 不带 CHECK；
   重复 apply 幂等；与 ``flow/db.py::_RUNTIME_COLUMN_DDL`` **逐列一致**；
2. **旧库升级**：049 快照（无这三列）→ ``ensure_schema()`` 补列，存量 run 不回填
   （读出来 ``outcome='unknown'``）；第二次 ``ensure_schema()`` 零改动；
3. **老库缺列的读侧**：``_run_payload`` 对缺列行按默认值处理（不 KeyError、不编造结果）；
4. **stop-confirm 扩展**：旧客户端只传 ``fence`` ⇒ 默认 ``unknown``；三种合法
   ``outcome`` 落库 + 回执 + 事件；非法 outcome / 超长 / 类型错 / 密钥模式 summary 一律 400；
   fence 校验照旧；幂等重放同一结果、不同 body 同 key 冲突；终态后非重放写被拒（不提供终态修订）；
   事件 payload 带 ``outcome`` / ``error_code`` 但**不带 summary**；``task_claims`` /
   ``flow_tasks`` 一行不动。
"""

from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path
from typing import Any

import pytest
from _api_world import World

from shepherd.flow import commands as flow_commands
from shepherd.flow import db as flow_db
from shepherd.migration_runner import MigrationRunner

PRJ = "prj-1"
STORY = "story-1"
PHASE = "phase-1"
TASK = "task-1"
BRANCH = "task/task-1a2b3c4d/r-run-9f8e7d6c"

REPO = Path(__file__).resolve().parent.parent
MIGRATIONS = REPO / "src" / "shepherd" / "migrations"
MIGRATION_058 = MIGRATIONS / "058_run_terminal_fields.sql"
SNAPSHOT_049 = REPO / "tests" / "fixtures" / "flow_schema" / "v0.3.0_049.sql"

#: 058 之前（023 + 032）的 ``runs`` 形态：只为「旧库升级」测试造一个**真实老形状**。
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

#: 明显凭据形态（复用 ``agent_run_context.detect_secret_pattern`` 的词表形态）。
_SECRET_SUMMARY = "回滚前把 github token 交给了工具: ghp_" + "A" * 30


@pytest.fixture()
def world(tmp_path, monkeypatch):
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(tmp_path / "absent-identity.db"))
    w = World(tmp_path)
    try:
        yield w
    finally:
        w.close()


# ── 通用 helper（都走公开入口或读库，不手抄 DDL）────────────────────────────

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
    payload = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else b""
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


def _run_row(world: World, run_id: str) -> dict[str, Any]:
    return dict(_one(world, "SELECT * FROM runs WHERE run_id = ?", (run_id,)))


def _project(world: World) -> None:
    world.add_project(PRJ)
    world.add_story(STORY, PRJ)
    world.add_phase(PHASE, STORY)
    world.add_task(TASK, phase_id=PHASE, story_id=STORY)


def _token(world: World, uid: str = "uid-a", *, role: str = "developer", label: str = "box-a") -> str:
    token = world.mint(uid, label=label)
    world.add_member(uid, role, project_id=PRJ)
    return token


def _live_run(world: World, token: str, *, lease: int = 120) -> dict[str, Any]:
    claim = _call(world, "POST", f"/v1/tasks/{TASK}/claims", token=token, body={"lease_seconds": lease})
    assert claim.status == 201, claim.payload
    started = _call(
        world,
        "POST",
        f"/v1/claims/{claim.payload['claim_id']}/runs",
        token=token,
        body={"fence": claim.payload["fence"], "branch": BRANCH},
    )
    assert started.status == 201, started.payload
    return started.payload


def _confirm(world: World, token: str, run: dict[str, Any], **extra: Any):
    body: dict[str, Any] = {"fence": run["fence"], **extra}
    return _call(world, "POST", f"/v1/runs/{run['run_id']}/stop-confirm", token=token, body=body)


def _event_payload(world: World) -> dict[str, Any]:
    events = _query(
        world, "SELECT payload_json FROM domain_events WHERE action = 'run.stop_confirmed' ORDER BY id"
    )
    assert events, "没有 run.stop_confirmed 事件"
    return json.loads(events[-1]["payload_json"])


# ══════════════════════════════════════════════════════════════════════════
# ① 迁移 058 + ensure_schema 等价
# ══════════════════════════════════════════════════════════════════════════

def _migration_058_add_columns() -> list[tuple[str, str, str]]:
    """从 058 文件里解析 ``ALTER TABLE <t> ADD COLUMN <c> <ddl>;`` 三元组。"""
    line_re = re.compile(
        r"^ALTER\s+TABLE\s+(\w+)\s+ADD\s+COLUMN\s+(\w+)\s+(.+?)\s*;\s*$", re.IGNORECASE
    )
    out = []
    for line in MIGRATION_058.read_text(encoding="utf-8").splitlines():
        m = line_re.match(line.strip())
        if m:
            out.append((m.group(1), m.group(2), m.group(3)))
    return out


def test_migration_058_file_declares_the_three_columns():
    assert _migration_058_add_columns() == [
        ("runs", "outcome", "TEXT NOT NULL DEFAULT 'unknown'"),
        ("runs", "result_summary", "TEXT NOT NULL DEFAULT ''"),
        ("runs", "error_code", "TEXT NOT NULL DEFAULT ''"),
    ]
    # 不带表级 CHECK（与 052/056/057 同纪律：ALTER 只补列）
    text = MIGRATION_058.read_text(encoding="utf-8")
    assert "CHECK" not in "\n".join(
        line for line in text.splitlines() if not line.lstrip().startswith("--")
    )


def test_migration_058_matches_runtime_column_ddl():
    """**改一处要改两处**：迁移文件与 ``_RUNTIME_COLUMN_DDL`` 逐列一致（DDL 逐字符）。"""
    migrated = _migration_058_add_columns()
    runtime = {(t, c): d for t, c, d in flow_db._RUNTIME_COLUMN_DDL if t == "runs"}
    for table, column, ddl in migrated:
        assert runtime.get((table, column)) == ddl
        assert (table, column) in flow_db.RUNTIME_REQUIRED_COLUMNS


def test_migration_058_applies_to_an_old_runs_table_and_is_idempotent(tmp_path):
    """旧形状 ``runs`` 表 + 存量行 → 058 补三列，存量行取默认值；重复 apply 幂等。"""
    db = str(tmp_path / "flow.db")
    conn = sqlite3.connect(db)
    conn.executescript(_OLD_RUNS_DDL)
    conn.execute(
        "INSERT INTO runs (run_id, task_id, claim_id, fence, uid, state, started_at_ms,"
        " heartbeat_at_ms) VALUES ('run-old', 'task-1', 'claim-old', 1, 'uid-a', 'stopped',"
        " 1000, 1000)"
    )
    conn.commit()
    conn.close()

    runner = MigrationRunner(db_path=db, migrations_dir=str(MIGRATIONS))
    runner.ensure_schema_version_table()
    pending = {m.version: m for m in runner.get_pending_migrations()}
    assert 58 in pending, f"迁移 058 未被发现：{sorted(pending)}"
    runner.apply(pending[58])

    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    try:
        cols = {row[1] for row in conn.execute("PRAGMA table_info(runs)")}
        assert {"outcome", "result_summary", "error_code"} <= cols
        row = conn.execute("SELECT * FROM runs WHERE run_id = 'run-old'").fetchone()
        # 旧行不回填、不猜成功/失败
        assert row["outcome"] == "unknown"
        assert row["result_summary"] == ""
        assert row["error_code"] == ""
        assert row["state"] == "stopped"
    finally:
        conn.close()

    # 幂等：第二次 apply 不抛（存在性预检跳过 ADD COLUMN），行不变
    runner.apply(pending[58])
    conn = sqlite3.connect(db)
    try:
        assert conn.execute(
            "SELECT outcome, result_summary, error_code FROM runs WHERE run_id = 'run-old'"
        ).fetchone() == ("unknown", "", "")
    finally:
        conn.close()


def test_ensure_schema_upgrades_an_old_db_and_keeps_old_runs_unknown(tmp_path):
    """049 快照（无 058 三列）→ ``ensure_schema()`` 自愈补列，存量 run 读作不猜的 unknown。"""
    db = str(tmp_path / "flow-upgrade.db")
    conn = sqlite3.connect(db)
    conn.executescript(SNAPSHOT_049.read_text(encoding="utf-8"))
    conn.execute(
        "INSERT INTO runs (run_id, task_id, claim_id, fence, uid, branch, workspace_id, state,"
        " started_at_ms, heartbeat_at_ms) VALUES ('run-legacy', 'task-1', 'claim-legacy', 1,"
        " 'uid-a', 'b', '', 'stopped', 1000, 1000)"
    )
    conn.commit()
    conn.close()

    flow_db.ensure_schema(db)

    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    try:
        cols = {row[1] for row in conn.execute("PRAGMA table_info(runs)")}
        assert {"outcome", "result_summary", "error_code"} <= cols
        row = conn.execute("SELECT * FROM runs WHERE run_id = 'run-legacy'").fetchone()
        assert row["outcome"] == "unknown"
        assert row["result_summary"] == ""
        assert row["error_code"] == ""
    finally:
        conn.close()

    # 幂等：第二次 ensure_schema 不动 DDL、不动行
    before = sqlite3.connect(db).execute("SELECT sql FROM sqlite_master WHERE name='runs'").fetchone()
    flow_db.ensure_schema(db)
    conn = sqlite3.connect(db)
    try:
        after = conn.execute("SELECT sql FROM sqlite_master WHERE name='runs'").fetchone()
        assert after == before
        assert conn.execute(
            "SELECT outcome FROM runs WHERE run_id = 'run-legacy'"
        ).fetchone() == ("unknown",)
    finally:
        conn.close()


def test_run_payload_tolerates_an_old_row_without_the_new_columns(tmp_path):
    """读侧对老库降级：``SELECT *`` 不带 058 三列 ⇒ ``_run_payload`` 给默认值，不炸。"""
    db = str(tmp_path / "old-shape.db")
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    conn.executescript(_OLD_RUNS_DDL)
    conn.execute(
        "INSERT INTO runs (run_id, task_id, claim_id, fence, uid, state, started_at_ms,"
        " heartbeat_at_ms) VALUES ('run-old', 'task-1', 'claim-old', 1, 'uid-a', 'stopped',"
        " 1000, 1000)"
    )
    conn.commit()
    row = conn.execute("SELECT * FROM runs WHERE run_id = 'run-old'").fetchone()
    assert "outcome" not in row.keys()  # 确认真的是老形状

    payload = flow_commands._run_payload(row, state="stopped")
    assert payload["outcome"] == "unknown"
    assert payload["result_summary"] == ""
    assert payload["error_code"] == ""
    assert payload["run_id"] == "run-old"
    conn.close()


# ══════════════════════════════════════════════════════════════════════════
# ② stop-confirm 扩展：默认 unknown + 三种合法 outcome
# ══════════════════════════════════════════════════════════════════════════

def test_old_client_body_with_only_fence_still_works_and_defaults_to_unknown(world: World):
    """旧客户端 ``{"fence": n}`` 照旧工作：outcome=unknown、摘要与错误码为空。"""
    _project(world)
    token = _token(world)
    run = _live_run(world, token)

    response = _confirm(world, token, run)

    assert response.status == 200, response.payload
    body = response.payload
    assert body["state"] == "stopped"
    assert body["outcome"] == "unknown"
    assert body["result_summary"] == ""
    assert body["error_code"] == ""
    row = _run_row(world, run["run_id"])
    assert row["state"] == "stopped"
    assert row["outcome"] == "unknown"
    assert row["result_summary"] == ""
    assert row["error_code"] == ""
    assert row["stop_confirmed_at_ms"] == body["stop_confirmed_at_ms"]
    assert row["ended_at_ms"] is not None
    assert row["ended_at_ms"] <= row["stop_confirmed_at_ms"]


@pytest.mark.parametrize("outcome", ["succeeded", "failed", "cancelled"])
def test_three_legal_outcomes_are_stored_returned_and_evented(world: World, outcome: str):
    _project(world)
    token = _token(world)
    run = _live_run(world, token)

    response = _confirm(world, token, run, outcome=outcome, error_code="tests_failed")

    assert response.status == 200, response.payload
    assert response.payload["outcome"] == outcome
    assert response.payload["error_code"] == "tests_failed"
    row = _run_row(world, run["run_id"])
    assert row["outcome"] == outcome
    assert row["error_code"] == "tests_failed"
    payload = _event_payload(world)
    assert payload["outcome"] == outcome
    assert payload["error_code"] == "tests_failed"


def test_empty_outcome_falls_back_to_unknown(world: World):
    """空串 / 空白按 ``unknown``（不是非法值）。"""
    _project(world)
    token = _token(world)
    run = _live_run(world, token)

    response = _confirm(world, token, run, outcome="   ")

    assert response.status == 200, response.payload
    assert response.payload["outcome"] == "unknown"
    assert _run_row(world, run["run_id"])["outcome"] == "unknown"


def test_summary_and_error_code_round_trip_and_event_never_carries_summary(world: World):
    """summary 原文落在 ``runs.result_summary`` 与回执里；**不进**事件 payload。"""
    _project(world)
    token = _token(world)
    run = _live_run(world, token)
    summary = "测试未通过，等待下一次尝试（见构建 42）"

    response = _confirm(world, token, run, outcome="failed", summary=summary, error_code="tests_failed")

    assert response.status == 200, response.payload
    assert response.payload["result_summary"] == summary
    row = _run_row(world, run["run_id"])
    assert row["result_summary"] == summary
    assert row["outcome"] == "failed"

    payload = _event_payload(world)
    assert "summary" not in payload
    assert summary not in json.dumps(payload, ensure_ascii=False)
    event_row = _one(world, "SELECT payload_json FROM domain_events WHERE action = 'run.stop_confirmed'")
    assert summary not in event_row["payload_json"]


def test_claim_and_task_rows_are_untouched_by_stop_confirm(world: World):
    """只关 run：``task_claims`` / ``flow_tasks`` 一行不动（释放走 DELETE /v1/claims/{id}）。"""
    _project(world)
    token = _token(world)
    run = _live_run(world, token)
    claims_before = [dict(r) for r in _query(world, "SELECT * FROM task_claims ORDER BY claim_id")]
    tasks_before = [dict(r) for r in _query(world, "SELECT * FROM flow_tasks ORDER BY id")]

    response = _confirm(world, token, run, outcome="succeeded", summary="done", error_code="")
    assert response.status == 200, response.payload

    assert [dict(r) for r in _query(world, "SELECT * FROM task_claims ORDER BY claim_id")] == claims_before
    assert [dict(r) for r in _query(world, "SELECT * FROM flow_tasks ORDER BY id")] == tasks_before


# ══════════════════════════════════════════════════════════════════════════
# ③ 校验：非法 outcome / 超长 / 类型错 / 密钥模式 / fence
# ══════════════════════════════════════════════════════════════════════════

@pytest.mark.parametrize("bad", ["ok", "done", "running", "SUCCEEDED", "succeeded,failed", "cancelled!"])
def test_invalid_outcome_is_400_with_a_clear_reason(world: World, bad: str):
    """``outcome`` 只认四个合法值；其它值 400 invalid_argument（reason 清楚，且不改库）。"""
    _project(world)
    token = _token(world)
    run = _live_run(world, token)
    before = _run_row(world, run["run_id"])

    response = _confirm(world, token, run, outcome=bad)

    assert response.status == 400, (bad, response.payload)
    assert response.payload["code"] == "invalid_argument"
    details = response.payload["details"]
    assert details["reason"] == "outcome_invalid"
    assert details["field"] == "outcome"
    assert details["allowed"] == ["unknown", "succeeded", "failed", "cancelled"]
    assert bad.strip() not in json.dumps(details, ensure_ascii=False)
    assert _run_row(world, run["run_id"]) == before  # 被拒的写不改库
    assert _query(world, "SELECT id FROM domain_events WHERE action = 'run.stop_confirmed'") == []


@pytest.mark.parametrize("missing", [{}, {"outcome": ""}, {"outcome": "   "}])
def test_missing_or_blank_outcome_falls_back_to_unknown(world: World, missing: dict[str, Any]):
    """空 / 缺省 ⇒ ``unknown``（不是非法值）；旧客户端只传 fence 就是这条路径。"""
    _project(world)
    token = _token(world)
    run = _live_run(world, token)

    response = _confirm(world, token, run, **missing)

    assert response.status == 200, response.payload
    assert response.payload["outcome"] == "unknown"
    assert _run_row(world, run["run_id"])["outcome"] == "unknown"


def test_outcome_is_trimmed_before_the_enum_check(world: World):
    """尾随空格 strip 后合法 ⇒ 接受（规范化，不是把空白当另一个取值）。"""
    _project(world)
    token = _token(world)
    run = _live_run(world, token)

    response = _confirm(world, token, run, outcome=" succeeded ")

    assert response.status == 200, response.payload
    assert response.payload["outcome"] == "succeeded"
    assert _run_row(world, run["run_id"])["outcome"] == "succeeded"


def test_wrong_types_are_rejected_before_any_write(world: World):
    _project(world)
    token = _token(world)
    run = _live_run(world, token)
    before = _run_row(world, run["run_id"])

    for field, value in (
        ("outcome", 123),
        ("outcome", ["failed"]),
        ("summary", 42),
        ("summary", {"text": "x"}),
        ("error_code", 7),
        ("error_code", ["x"]),
    ):
        response = _confirm(world, token, run, **{field: value})
        assert response.status == 400, (field, value, response.payload)
        assert response.payload["code"] == "invalid_argument"
        assert response.payload["details"]["reason"] == f"{field}_not_string"
        assert _run_row(world, run["run_id"]) == before


def test_summary_length_boundary_is_2000_chars(world: World):
    _project(world)
    token = _token(world)
    run = _live_run(world, token)

    too_long = _confirm(world, token, run, summary="字" * 2001)
    assert too_long.status == 400, too_long.payload
    assert too_long.payload["details"]["reason"] == "summary_too_long"
    assert too_long.payload["details"]["max_summary_len"] == 2000
    assert _run_row(world, run["run_id"])["state"] == "running"

    ok = _confirm(world, token, run, outcome="failed", summary="字" * 2000)
    assert ok.status == 200, ok.payload
    assert len(_run_row(world, run["run_id"])["result_summary"]) == 2000


def test_error_code_length_boundary_is_64_chars(world: World):
    _project(world)
    token = _token(world)
    run = _live_run(world, token)

    too_long = _confirm(world, token, run, error_code="e" * 65)
    assert too_long.status == 400, too_long.payload
    assert too_long.payload["details"]["reason"] == "error_code_too_long"
    assert too_long.payload["details"]["max_error_code_len"] == 64
    assert _run_row(world, run["run_id"])["state"] == "running"

    ok = _confirm(world, token, run, outcome="failed", error_code="e" * 64)
    assert ok.status == 200, ok.payload
    assert len(_run_row(world, run["run_id"])["error_code"]) == 64


def test_secret_shaped_summary_is_rejected_and_never_echoed(world: World):
    """命中凭据模式 ⇒ 400 ``summary_secret_detected``；信封里不回显 summary 原文。"""
    _project(world)
    token = _token(world)
    run = _live_run(world, token)
    before = _run_row(world, run["run_id"])

    response = _confirm(world, token, run, outcome="failed", summary=_SECRET_SUMMARY)

    assert response.status == 400, response.payload
    assert response.payload["code"] == "invalid_argument"
    details = response.payload["details"]
    assert details["reason"] == "summary_secret_detected"
    assert details["field"] == "summary"
    assert details["pattern"]
    blob = json.dumps(response.payload, ensure_ascii=False)
    assert "ghp_" not in blob
    assert _SECRET_SUMMARY not in blob

    assert _run_row(world, run["run_id"]) == before
    assert _query(world, "SELECT id FROM domain_events WHERE action = 'run.stop_confirmed'") == []


def test_fence_is_still_the_only_required_field(world: World):
    """只有 ``fence`` 必填：缺 / 非整数 ⇒ 400；旧 fence ⇒ 409 stale_fence（run 不动）。"""
    _project(world)
    token = _token(world)
    run = _live_run(world, token)
    before = _run_row(world, run["run_id"])

    missing = _call(world, "POST", f"/v1/runs/{run['run_id']}/stop-confirm", token=token, body={})
    assert missing.status == 400, missing.payload
    assert missing.payload["details"]["reason"] == "fence_required"

    wrong_type = _call(
        world, "POST", f"/v1/runs/{run['run_id']}/stop-confirm", token=token,
        body={"fence": "1", "outcome": "succeeded"},
    )
    assert wrong_type.status == 400, wrong_type.payload
    assert wrong_type.payload["details"]["reason"] == "fence_not_integer"

    stale = _confirm(world, token, {**run, "fence": run["fence"] + 5}, outcome="succeeded")
    assert stale.status == 409, stale.payload
    assert stale.payload["code"] == "stale_fence"
    assert stale.payload["details"]["reason"] == "fence_not_current"
    assert _run_row(world, run["run_id"]) == before


# ══════════════════════════════════════════════════════════════════════════
# ④ 幂等与终态
# ══════════════════════════════════════════════════════════════════════════

def test_idempotency_key_replay_returns_the_same_result_without_duplicate_events(world: World):
    _project(world)
    token = _token(world)
    run = _live_run(world, token)
    headers = {"Idempotency-Key": "idem-stop-confirm-0001"}
    body = {
        "fence": run["fence"],
        "outcome": "failed",
        "summary": "第一次失败",
        "error_code": "tests_failed",
    }

    first = _call(
        world, "POST", f"/v1/runs/{run['run_id']}/stop-confirm", token=token,
        body=body, headers=headers,
    )
    assert first.status == 200, first.payload
    for _ in range(2):
        replay = _call(
            world, "POST", f"/v1/runs/{run['run_id']}/stop-confirm", token=token,
            body=body, headers=headers,
        )
        assert replay.status == 200, replay.payload
        assert replay.payload == first.payload

    assert len(_query(world, "SELECT id FROM domain_events WHERE action = 'run.stop_confirmed'")) == 1
    assert _run_row(world, run["run_id"])["result_summary"] == "第一次失败"


def test_same_idempotency_key_with_different_body_conflicts(world: World):
    """同 key 不同 body（新字段也算 body）⇒ 既有语义冲突；库里与事件都不再多一条。"""
    _project(world)
    token = _token(world)
    run = _live_run(world, token)
    headers = {"Idempotency-Key": "idem-stop-confirm-0002"}

    first = _call(
        world, "POST", f"/v1/runs/{run['run_id']}/stop-confirm", token=token,
        body={"fence": run["fence"], "outcome": "succeeded"}, headers=headers,
    )
    assert first.status == 200, first.payload
    before = _run_row(world, run["run_id"])

    other = _call(
        world, "POST", f"/v1/runs/{run['run_id']}/stop-confirm", token=token,
        body={"fence": run["fence"], "outcome": "failed", "summary": "换个说法"}, headers=headers,
    )
    assert other.status == 409, other.payload
    assert other.payload["code"] == "idempotency_mismatch"
    assert _run_row(world, run["run_id"]) == before
    assert len(_query(world, "SELECT id FROM domain_events WHERE action = 'run.stop_confirmed'")) == 1


def test_terminated_run_rejects_a_fresh_write_without_mutating_the_outcome(world: World):
    """终态后不提供修订：新 key 的 stop-confirm（哪怕只改 outcome）一律 409。"""
    _project(world)
    token = _token(world)
    run = _live_run(world, token)
    first = _confirm(world, token, run, outcome="failed", summary="第一次失败", error_code="tests_failed")
    assert first.status == 200, first.payload
    before = _run_row(world, run["run_id"])

    second = _confirm(
        world, token, run, outcome="succeeded", summary="想改成成功", error_code=""
    )
    assert second.status == 409, second.payload
    assert second.payload["code"] == "no_active_claim"
    assert second.payload["details"]["reason"] == "run_terminated"
    assert _run_row(world, run["run_id"]) == before
    assert len(_query(world, "SELECT id FROM domain_events WHERE action = 'run.stop_confirmed'")) == 1


def test_legacy_client_body_and_explicit_defaults_share_the_same_idempotency_hash(world: World):
    """旧客户端 ``{"fence": n}`` 与显式写默认值的新客户端是**同一次**请求（规范化 body）。"""
    _project(world)
    token = _token(world)
    run = _live_run(world, token)
    headers = {"Idempotency-Key": "idem-stop-confirm-0003"}

    first = _call(
        world, "POST", f"/v1/runs/{run['run_id']}/stop-confirm", token=token,
        body={"fence": run["fence"]}, headers=headers,
    )
    assert first.status == 200, first.payload
    replay = _call(
        world, "POST", f"/v1/runs/{run['run_id']}/stop-confirm", token=token,
        body={"fence": run["fence"], "outcome": "unknown", "summary": "", "error_code": ""},
        headers=headers,
    )
    assert replay.status == 200, replay.payload
    assert replay.payload == first.payload
