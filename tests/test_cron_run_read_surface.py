"""0.3.1 · S3-d —— cron run 读取面、端到端链路与回归。

Design: docs/design/scheduling.md（「读取面与只读投影」）

覆盖判据：

- ``cron_run_log`` 读取结果稳定包含 ``run_id``（旧行 ``NULL`` 原样保留，不报错、
  不伪造）；新轮次 ``run_id`` 可回链 flow.db ``agent_runs`` / ``agent_attempts``；
- 人类可读输出（run trace / ``cron runs`` / ``cron show`` / ``cron list`` /
  ``cron run-once``）补上 ``run_id``，旧字段保留；
- 只读投影 ``cron/read_view.py``：job → log → run_id → run → attempt 端到端还原；
  run 状态是权威（日志不一致时 ``effective_status`` 取 run）；flow.db 不可用 /
  断链 / 旧行都降级为日志事实而不报错；flow.db 以只读打开、不做 DDL；
- 崩溃/超时对账后读面带出 interrupted / stale；flow 故障保留占位、下个 tick 恢复；
- 不放宽 ``GET /v1/agent-runs`` 的 owner 隔离（人类 owner 看不到 cron run，
  自己的无分支 manual run 照旧可见）。

不依赖真实网络 / LLM。
"""

from __future__ import annotations

import json
import os
import sqlite3
import time
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

import shepherd.flow.db as flow_db
from shepherd import cli
from shepherd.cron import agent_run_link as LINK
from shepherd.cron import read_view as RV
from shepherd.cron import scheduler as S
from shepherd.cron import storage as ST
from shepherd.flow import agent_run_lifecycle as lifecycle

OWNER = "test-owner"
FAR_FUTURE = "2099-01-01 00:00:00"

LEGACY_RUN_LOG_DDL = """
CREATE TABLE cron_run_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id TEXT NOT NULL REFERENCES cron_jobs(id),
    status TEXT NOT NULL,
    started_at TEXT DEFAULT (datetime('now', 'localtime')),
    completed_at TEXT,
    duration_ms INTEGER,
    error TEXT,
    output TEXT,
    trigger_kind TEXT NOT NULL DEFAULT 'scheduled'
)
"""


# ── fixtures / helpers ────────────────────────────────────────

@pytest.fixture(autouse=True)
def _isolated_dbs(monkeypatch, tmp_path):
    runtime = tmp_path / "runtime.db"
    memory = tmp_path / "memory.db"
    flow = tmp_path / "flow.db"
    monkeypatch.setenv("SHEPHERD_HOME", str(tmp_path))
    monkeypatch.setenv("SHEPHERD_RUNTIME_DB_PATH", str(runtime))
    monkeypatch.setenv("SHEPHERD_DB_PATH", str(memory))
    monkeypatch.setenv("SHEPHERD_FLOW_DB_PATH", str(flow))
    monkeypatch.setenv("SHEPHERD_PROFILE", OWNER)
    _make_profile(tmp_path, OWNER)
    S.ensure_schema()
    flow_db.ensure_schema(str(flow))
    return {"runtime": runtime, "memory": memory, "flow": flow, "home": tmp_path}


def _make_profile(home, profile_id: str) -> None:
    import yaml

    pdir = Path(home) / "profiles" / profile_id
    (pdir / "skills").mkdir(parents=True, exist_ok=True)
    (pdir / "profile.yaml").write_text(
        yaml.safe_dump({"model": {"default": f"{profile_id}-model"}}), encoding="utf-8"
    )
    (pdir / "profile.env").write_text(
        f"{profile_id.upper().replace('-', '_')}_API_KEY=key-for-{profile_id}\n",
        encoding="utf-8",
    )


def _script_job(job_id: str, command: str = "echo hi", **kw) -> dict:
    params = dict(
        name=f"测试 {job_id}",
        schedule="* * * * *",
        job_type="script",
        command=command,
        owner=OWNER,
        created_by="cli:tester",
    )
    params.update(kw)
    return S.create_job(job_id=job_id, **params)


def _set_due(job_id: str, when: str = "2020-01-01 00:00:00") -> None:
    with S._tx() as conn:
        conn.execute("UPDATE cron_jobs SET next_run_at = ? WHERE id = ?", (when, job_id))


def _runtime(query: str, params: tuple = ()) -> list[dict]:
    with S._tx() as conn:
        return [dict(r) for r in conn.execute(query, params).fetchall()]


def _flow(query: str, params: tuple = ()) -> list[dict]:
    conn = sqlite3.connect(os.environ["SHEPHERD_FLOW_DB_PATH"])
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute(query, params).fetchall()]
    finally:
        conn.close()


def _flow_exec(sql: str, params: tuple = ()) -> None:
    conn = sqlite3.connect(os.environ["SHEPHERD_FLOW_DB_PATH"])
    try:
        conn.execute(sql, params)
        conn.commit()
    finally:
        conn.close()


def _runs(job_id: str) -> list[dict]:
    return _flow(
        "SELECT * FROM agent_runs WHERE source_job_id = ? ORDER BY created_at_ms, run_id",
        (job_id,),
    )


def _attempts(run_id: str) -> list[dict]:
    return _flow("SELECT * FROM agent_attempts WHERE run_id = ? ORDER BY attempt_no", (run_id,))


def _trace_lines(out: str) -> list[str]:
    return [ln for ln in out.splitlines() if "执行留痕" in ln]


def _sched() -> S.CronScheduler:
    return S.CronScheduler(owner="host:1", stale_running_timeout=60)


# ── 1. cron_run_log 读取面：run_id 稳定 · 旧行兼容 ───────────────

class TestLogRecordReadSurface:

    async def test_new_round_record_stably_contains_run_id(self):
        _script_job("read-new")
        _set_due("read-new")

        await _sched().tick()

        rows = ST.list_run_records("read-new")
        assert len(rows) == 1
        row = rows[0]
        assert "run_id" in row
        run = _runs("read-new")[0]
        assert row["run_id"] == run["run_id"]

    def test_legacy_runtime_db_rows_readable_without_fabricating_run_id(
        self, tmp_path, monkeypatch
    ):
        db = tmp_path / "legacy-runtime.db"
        monkeypatch.setenv("SHEPHERD_RUNTIME_DB_PATH", str(db))
        ST.ensure_schema()
        conn = sqlite3.connect(str(db))
        try:
            conn.execute("DROP TABLE cron_run_log")
            conn.execute(LEGACY_RUN_LOG_DDL)
            conn.execute(
                "INSERT INTO cron_jobs (id, name, schedule, job_type, owner) "
                "VALUES ('legacy-job', 'legacy', '*/5 * * * *', 'script', 'agent-a')"
            )
            conn.executemany(
                "INSERT INTO cron_run_log (job_id, status, started_at, completed_at, output) "
                "VALUES (?, ?, ?, ?, ?)",
                [
                    ("legacy-job", "ok", "2026-12-01 10:00:00", "2026-12-01 10:00:05", "old-1"),
                    ("legacy-job", "error", "2026-12-02 10:00:00", "2026-12-02 10:00:01", "old-2"),
                ],
            )
            conn.commit()
        finally:
            conn.close()

        rows = ST.list_run_records("legacy-job")
        assert [r["output"] for r in rows] == ["old-2", "old-1"]
        assert all("run_id" in r and r["run_id"] is None for r in rows)

        view = RV.list_run_view("legacy-job", flow_db_path=str(tmp_path / "absent.db"))
        assert len(view) == 2
        assert all(r["run_id"] is None for r in view)
        assert all(r["run_state"] == RV.RUN_STATE_NONE for r in view)
        assert all(r["status_source"] == RV.STATUS_SOURCE_LOG for r in view)
        assert [r["effective_status"] for r in view] == ["error", "ok"]

    def test_latest_run_records_empty_list_is_empty(self):
        assert ST.latest_run_records([]) == []

    async def test_latest_run_records_returns_per_job_latest(self):
        _script_job("latest-a")
        _script_job("latest-b")
        _set_due("latest-a")
        await _sched().tick()
        _set_due("latest-a")
        await _sched().tick()

        latest = {r["job_id"]: r for r in ST.latest_run_records(["latest-a", "latest-b"])}
        assert set(latest) == {"latest-a"}
        all_logs = ST.list_run_records("latest-a")
        assert len(all_logs) == 2
        assert latest["latest-a"]["id"] == all_logs[0]["id"]
        assert latest["latest-a"]["run_id"] == all_logs[0]["run_id"]


# ── 2. 人类可读输出补上 run_id（旧字段保留）───────────────────

class TestHumanReadableRunId:

    async def test_run_trace_line_includes_run_id_and_keeps_old_fields(self, capsys):
        job = _script_job("trace-read")
        _set_due("trace-read", S._fmt(S._now()))

        await _sched().tick()

        lines = _trace_lines(capsys.readouterr().out)
        assert len(lines) == 1
        line = lines[0]
        run = _runs("trace-read")[0]
        assert f"job={job['id']}" in line
        assert f"name={job['name']}" in line
        assert "trigger=scheduled" in line
        assert "status=ok" in line
        assert "elapsed=" in line and "ms" in line
        assert f"run_id={run['run_id']}" in line
        assert "output=" in line

    async def test_skip_trace_uses_dash_without_fabricating_run_id(self, capsys):
        job = _script_job("trace-skip-read")
        _set_due("trace-skip-read")
        with S._tx() as conn:
            conn.execute(
                "UPDATE cron_jobs SET running_since = ? WHERE id = ?",
                (S._fmt(S._now()), job["id"]),
            )

        result = await _sched().tick()
        assert result["executed"] == 0

        line = _trace_lines(capsys.readouterr().out)[0]
        assert "status=skipped" in line
        assert "run_id=-" in line
        assert ST.list_run_records(job["id"]) == []
        assert _runs(job["id"]) == []

    async def test_manual_run_once_result_carries_run_id(self):
        job = _script_job("once-read")
        before = S.get_job(job["id"])["next_run_at"]

        result = await _sched().run_job_once(job["id"])

        assert result["status"] == "ok"
        run = _runs(job["id"])[0]
        log = ST.list_run_records(job["id"])[0]
        assert result["run_id"] == run["run_id"] == log["run_id"]
        assert S.get_job(job["id"])["next_run_at"] == before

    async def test_cli_show_list_runs_expose_run_id(self, capsys):
        _script_job("cli-read")
        _set_due("cli-read")
        await _sched().tick()
        run = _runs("cli-read")[0]

        rc = cli._handle_cron(SimpleNamespace(cron_action="runs", job_id="cli-read",
                                              trigger_kind=None, limit=20))
        assert rc == 0
        out = capsys.readouterr().out
        assert f"run_id={run['run_id']}" in out
        assert "run_state=linked" in out and "run_status=succeeded" in out

        rc = cli._handle_cron(SimpleNamespace(cron_action="show", job_id="cli-read"))
        assert rc == 0
        out = capsys.readouterr().out
        assert "last_run_id" in out and run["run_id"] in out
        assert "last_run_status" in out and "succeeded" in out
        assert "last_run_attempt" in out and "succeeded" in out

        rc = cli._handle_cron(SimpleNamespace(cron_action="list"))
        assert rc == 0
        out = capsys.readouterr().out
        assert f"run_id={run['run_id']}" in out
        assert "runs=1" in out and "fails=0" in out  # 旧字段保留

    async def test_cli_runs_legacy_row_prints_dash_without_error(self, capsys):
        with S._tx() as conn:
            conn.execute(
                "INSERT INTO cron_jobs (id, name, schedule, job_type, owner) "
                "VALUES ('cli-legacy', 'legacy', '*/5 * * * *', 'script', 'agent-a')"
            )
            conn.execute(
                "INSERT INTO cron_run_log (job_id, status, started_at, completed_at, "
                "output, trigger_kind, run_id) VALUES (?, 'ok', '2026-12-01 10:00:00', "
                "'2026-12-01 10:00:05', 'old', 'scheduled', NULL)",
                ("cli-legacy",),
            )
        rc = cli._handle_cron(SimpleNamespace(cron_action="runs", job_id="cli-legacy",
                                              trigger_kind=None, limit=20))
        assert rc == 0
        out = capsys.readouterr().out
        assert "run_id=-" in out and "run_state=none" in out

        rc = cli._handle_cron(SimpleNamespace(cron_action="show", job_id="cli-legacy"))
        assert rc == 0
        out = capsys.readouterr().out
        assert "last_run_id" in out

    def test_cli_runs_rejects_unknown_trigger_kind(self, capsys):
        rc = cli._handle_cron(SimpleNamespace(cron_action="runs", job_id=None,
                                              trigger_kind="hourly", limit=20))
        assert rc == 2
        assert "Error:" in capsys.readouterr().err

    async def test_agent_cron_tool_list_and_show_expose_run_id(self):
        import json as _json

        from shepherd.tools import cron_tool

        _script_job("tool-read")
        _set_due("tool-read")
        await _sched().tick()
        run = _runs("tool-read")[0]

        out = _json.loads(await cron_tool.handler(action="list"))
        assert out["status"] == "ok"
        item = next(j for j in out["jobs"] if j["job_id"] == "tool-read")
        assert item["latest_run_id"] == run["run_id"]
        assert "run_count" in item  # 旧字段保留

        out = _json.loads(await cron_tool.handler(action="show", job_id="tool-read"))
        assert out["status"] == "ok"
        latest = out["job"]["latest_run"]
        assert latest["run_id"] == run["run_id"]
        assert latest["run_state"] == RV.RUN_STATE_LINKED
        assert latest["run_status"] == "succeeded"
        assert latest["attempt_status"] == "succeeded"
        assert latest["trigger_kind"] == "scheduled"
        assert out["job"]["name"] == "测试 tool-read"


# ── 3. 只读投影：job → log → run → attempt 端到端 ────────────────

class TestReadViewProjection:

    async def test_scheduled_chain_restorable_end_to_end(self):
        job = _script_job("chain-sched")
        _set_due("chain-sched")

        await _sched().tick()

        view = RV.list_run_view("chain-sched")
        assert len(view) == 1
        row = view[0]
        assert row["run_id"]
        run = _runs("chain-sched")[0]
        attempt = _attempts(run["run_id"])[0]

        # job → log → run_id → run → attempt 全部对齐
        assert S.get_job(job["id"])["id"] == job["id"]
        assert row["run_id"] == run["run_id"]
        assert row["run_state"] == RV.RUN_STATE_LINKED
        assert row["run_kind"] == "cron"
        assert row["run_trigger_kind"] == "scheduled"
        assert row["run_source_job_id"] == job["id"]
        assert row["run_owner_profile"] == OWNER
        assert row["run_status"] == run["status"] == "succeeded"
        assert row["attempt_id"] == attempt["attempt_id"]
        assert row["attempt_status"] == attempt["status"] == "succeeded"
        assert row["status"] == "ok"
        assert row["effective_status"] == "succeeded"
        assert row["status_source"] == RV.STATUS_SOURCE_RUN

    async def test_manual_chain_keeps_next_run_at(self):
        job = _script_job("chain-manual")
        before = S.get_job(job["id"])["next_run_at"]

        await _sched().run_job_once(job["id"])

        row = RV.list_run_view(job["id"])[0]
        assert row["run_state"] == RV.RUN_STATE_LINKED
        assert row["run_trigger_kind"] == "manual"
        assert row["run_status"] == "succeeded"
        assert row["attempt_status"] == "succeeded"
        assert row["status"] == "ok"
        assert S.get_job(job["id"])["next_run_at"] == before

    async def test_run_status_wins_when_log_and_run_disagree(self):
        _script_job("chain-mismatch")
        _set_due("chain-mismatch")
        await _sched().tick()
        run = _runs("chain-mismatch")[0]

        # 日志被误标 error，但 run 仍是 succeeded ⇒ 以 run 为准
        with S._tx() as conn:
            conn.execute(
                "UPDATE cron_run_log SET status = 'error' WHERE job_id = 'chain-mismatch'"
            )
        row = RV.list_run_view("chain-mismatch")[0]
        assert row["status"] == "error"  # 日志原值原样保留
        assert row["run_status"] == "succeeded"
        assert row["status_source"] == RV.STATUS_SOURCE_RUN
        assert row["effective_status"] == "succeeded"

        # 反向：run 被标 failed + cron_timeout，日志还停在 ok ⇒ 仍以 run 为准
        _flow_exec(
            "UPDATE agent_runs SET status = 'failed', error_code = 'cron_timeout' "
            "WHERE run_id = ?",
            (run["run_id"],),
        )
        row = RV.list_run_view("chain-mismatch")[0]
        assert row["status"] == "error"
        assert row["run_status"] == "failed"
        assert row["run_error_code"] == "cron_timeout"
        assert row["effective_status"] == "failed"
        assert row["status_source"] == RV.STATUS_SOURCE_RUN

    def test_broken_link_is_marked_missing_and_not_fabricated(self):
        with S._tx() as conn:
            conn.execute(
                "INSERT INTO cron_jobs (id, name, schedule, job_type, owner) "
                "VALUES ('broken', 'broken', '*/5 * * * *', 'script', 'agent-a')"
            )
        ST.open_run_log(
            job_id="broken", run_id="run-does-not-exist",
            trigger_kind="scheduled", started_at="2026-12-01 10:00:00",
        )
        with S._tx() as conn:
            conn.execute(
                "UPDATE cron_run_log SET status = 'ok' WHERE job_id = 'broken'"
            )

        row = RV.list_run_view("broken")[0]
        assert row["run_id"] == "run-does-not-exist"
        assert row["run_state"] == RV.RUN_STATE_MISSING
        assert row["run_status"] is None
        assert row["attempt_status"] is None
        assert row["status_source"] == RV.STATUS_SOURCE_LOG
        assert row["effective_status"] == "ok"
        assert _runs("broken") == []  # 不伪造 run

    async def test_flow_db_missing_degrades_to_log_facts(self, tmp_path, monkeypatch):
        _script_job("flow-missing")
        _set_due("flow-missing")
        await _sched().tick()
        log = ST.list_run_records("flow-missing")[0]

        monkeypatch.setenv("SHEPHERD_FLOW_DB_PATH", str(tmp_path / "absent.db"))
        row = RV.list_run_view("flow-missing")[0]
        assert row["run_id"] == log["run_id"]  # run_id 仍在
        assert row["run_state"] == RV.RUN_STATE_UNAVAILABLE
        assert row["run_status"] is None
        assert row["status_source"] == RV.STATUS_SOURCE_LOG
        assert row["effective_status"] == log["status"] == "ok"

        # flow.db 存在但没有 agent_runs 表 ⇒ 同样降级，不报错
        empty = tmp_path / "empty-flow.db"
        conn = sqlite3.connect(str(empty))
        try:
            conn.execute("CREATE TABLE unrelated (x INTEGER)")
            conn.commit()
        finally:
            conn.close()
        monkeypatch.setenv("SHEPHERD_FLOW_DB_PATH", str(empty))
        row = RV.list_run_view("flow-missing")[0]
        assert row["run_state"] == RV.RUN_STATE_UNAVAILABLE

    async def test_old_and_new_rows_side_by_side(self):
        _script_job("mixed")
        _set_due("mixed")
        await _sched().tick()
        with S._tx() as conn:
            conn.execute(
                "INSERT INTO cron_run_log (job_id, status, started_at, completed_at, "
                "output, trigger_kind, run_id) VALUES ('mixed', 'ok', "
                "'2026-11-01 00:00:00', '2026-11-01 00:00:01', 'legacy', 'scheduled', NULL)"
            )

        view = RV.list_run_view("mixed")
        assert len(view) == 2
        old_row, new_row = view  # 均按 id 倒序：后插入的旧行在前
        assert old_row["run_id"] is None
        assert old_row["run_state"] == RV.RUN_STATE_NONE
        assert old_row["effective_status"] == "ok"
        assert old_row["status_source"] == RV.STATUS_SOURCE_LOG
        assert new_row["run_state"] == RV.RUN_STATE_LINKED
        assert new_row["effective_status"] == "succeeded"


# ── 4. 崩溃/超时对账与 flow 故障（真实调度器路径）──────────────

class TestCrashAndFlowFaultE2E:

    def _setup_zombie_round(self, job_id: str, *, lease_expired: bool = True) -> dict:
        _script_job(job_id, "echo hi")
        now_ms = int(time.time() * 1000)
        run = LINK.create_run(
            job_id=job_id, owner_profile=OWNER, trigger_kind="scheduled",
            run_marker="m1", now_ms=now_ms,
        )
        claim_ms = now_ms - 200_000 if lease_expired else now_ms
        claimed = LINK.claim_run(
            job_id=job_id, run_id=run["run_id"], worker_id="host:1", now_ms=claim_ms,
        )
        started = S._fmt(S._now() - timedelta(hours=2))
        ST.open_run_log(
            job_id=job_id, run_id=run["run_id"], trigger_kind="scheduled",
            started_at=started,
        )
        with S._tx() as conn:
            conn.execute(
                "UPDATE cron_jobs SET running_since = ?, last_run_at = ?, next_run_at = ? "
                "WHERE id = ?",
                (started, started, FAR_FUTURE, job_id),
            )
        return {
            "run_id": run["run_id"],
            "attempt_id": claimed["attempt"]["attempt_id"],
            "started_at": started,
        }

    def test_expired_lease_reconcile_visible_in_read_view_and_not_replayed(self):
        info = self._setup_zombie_round("z-read")
        sched = _sched()

        assert sched._cleanup_zombies() == 1

        row = RV.list_run_view("z-read")[0]
        assert row["run_id"] == info["run_id"]
        assert row["run_state"] == RV.RUN_STATE_LINKED
        assert row["run_status"] == "interrupted"
        assert row["attempt_status"] == "stale"
        assert row["status"] == "interrupted"
        assert "cron_zombie_reclaimed" in (row["error"] or "")
        assert row["effective_status"] == "interrupted"
        assert row["status_source"] == RV.STATUS_SOURCE_RUN
        assert S.get_job("z-read")["running_since"] is None
        assert len(_attempts(info["run_id"])) == 1  # 不自动重放

        # 幂等：再次对账不产生第二条日志 / 新 attempt
        assert sched._cleanup_zombies() == 0
        assert len(ST.list_run_records("z-read")) == 1
        assert len(_attempts(info["run_id"])) == 1

    def test_flow_unavailable_keeps_placeholder_then_recovers_next_tick(
        self, tmp_path, monkeypatch
    ):
        info = self._setup_zombie_round("z-flow")
        sched = _sched()
        real_flow = os.environ["SHEPHERD_FLOW_DB_PATH"]

        monkeypatch.setenv("SHEPHERD_FLOW_DB_PATH", str(tmp_path / "absent.db"))
        assert sched._cleanup_zombies() == 0
        assert S.get_job("z-flow")["running_since"] is not None
        placeholder = ST.list_run_records("z-flow")[0]
        assert placeholder["status"] == "running" and placeholder["run_id"] == info["run_id"]

        # 读面同步降级但不报错
        degraded = RV.list_run_view("z-flow")[0]
        assert degraded["run_state"] == RV.RUN_STATE_UNAVAILABLE
        assert degraded["status_source"] == RV.STATUS_SOURCE_LOG

        # flow.db 恢复 ⇒ 下一 tick 对账成功并释放占位
        monkeypatch.setenv("SHEPHERD_FLOW_DB_PATH", real_flow)
        assert sched._cleanup_zombies() == 1
        assert S.get_job("z-flow")["running_since"] is None
        row = RV.list_run_view("z-flow")[0]
        assert row["run_status"] == "interrupted"
        assert row["attempt_status"] == "stale"
        assert row["status"] == "interrupted"


# ── 5. owner 隔离未放宽（HTTP GET /v1/agent-runs）────────────────

class TestApiOwnerIsolationUnchanged:

    def test_human_cannot_see_cron_run_but_sees_own_no_branch_run(self, tmp_path, monkeypatch):
        from _api_world import World

        monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(tmp_path / "absent-identity.db"))
        world = World(tmp_path / "api-world")
        try:
            token = world.mint("u1", kind="human", label="key-u1")

            # 1) 人类自己的无分支 manual run（既有 0.3.0 能力，应可见）
            headers = {"Authorization": f"Bearer {token}",
                       "Content-Type": "application/json"}
            manual = world.app.handle(
                "POST", "/v1/agent-runs", headers,
                json.dumps({"request_id": "manual-1"}).encode("utf-8"),
            )
            assert manual.status == 201, manual.payload
            manual_run_id = manual.payload["run_id"]

            # 2) 同库里落一条 cron run（服务主体 cron:job-1，无人类凭据）
            conn = world.writer()
            try:
                outcome = lifecycle.create_cron_run(
                    conn, job_id="job-1", owner_profile="owner-profile",
                    trigger_kind="scheduled", run_marker="m1",
                    now_ms=int(time.time() * 1000),
                )
                conn.commit()
            finally:
                conn.close()
            cron_run_id = outcome["run"]["run_id"]

            # 3) 人类列表只看得到自己的 run，看不到 cron run
            listed = world.get("/v1/agent-runs", token=token)
            assert listed.status == 200, listed.payload
            ids = [item["run_id"] for item in listed.payload["items"]]
            assert manual_run_id in ids
            assert cron_run_id not in ids

            # 4) 直接按 run_id 读 cron run ⇒ 与不存在完全一致的 404（不可见 ≡ 缺失）
            hidden = world.get(f"/v1/agent-runs/{cron_run_id}", token=token)
            missing = world.get("/v1/agent-runs/ar_missing", token=token)
            assert hidden.status == missing.status == 404
            assert hidden.payload["code"] == missing.payload["code"] == "agent_run_not_found"
            hidden_body = {k: v for k, v in hidden.payload.items() if k != "request_id"}
            missing_body = {k: v for k, v in missing.payload.items() if k != "request_id"}
            assert hidden_body == missing_body

            # 5) cron 侧只读投影仍能读到这条 run（本地读面，不扩权 HTTP）
            projected = RV.project_run_records(
                [{"id": 1, "job_id": "job-1", "status": "queued",
                  "trigger_kind": "scheduled", "run_id": cron_run_id}],
                flow_db_path=world.db_path,
            )[0]
            assert projected["run_state"] == RV.RUN_STATE_LINKED
            assert projected["run_status"] == "queued"
            assert projected["run_source_job_id"] == "job-1"
            assert projected["run_owner_profile"] == "owner-profile"
        finally:
            world.close()

    def test_mixed_scene_cron_subagent_and_no_branch_run(self, tmp_path, monkeypatch):
        """混合场景：同库共存 cron run + subagent(带分支) + 无分支 manual run。"""
        from _api_world import World
        from shepherd.flow import agent_branch_store as store

        monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(tmp_path / "absent-identity.db"))
        world = World(tmp_path / "mixed-world")
        try:
            token = world.mint("u1", kind="human", label="key-u1")
            headers = {"Authorization": f"Bearer {token}",
                       "Content-Type": "application/json"}
            manual = world.app.handle(
                "POST", "/v1/agent-runs", headers,
                json.dumps({"request_id": "manual-mixed"}).encode("utf-8"),
            )
            assert manual.status == 201, manual.payload
            manual_run = manual.payload

            conn = world.writer()
            try:
                branch = store.create_branch(
                    conn, name="mixed-branch", project_id=None,
                    created_by_uid="u1", now_ms=int(time.time() * 1000),
                )
                sub_run = store.create_run(
                    conn, kind="subagent", trigger_kind="subagent",
                    branch_id=branch["branch_id"], owner_uid="u1",
                    now_ms=int(time.time() * 1000) + 1,
                )
                cron_outcome = lifecycle.create_cron_run(
                    conn, job_id="job-mixed", owner_profile="owner-profile",
                    trigger_kind="scheduled", run_marker="m-mixed",
                    now_ms=int(time.time() * 1000) + 2,
                )
                conn.commit()
            finally:
                conn.close()
            cron_run = cron_outcome["run"]

            # 人类列表：自己的 manual + subagent 都在；cron 不可见
            listed = world.get("/v1/agent-runs", token=token)
            assert listed.status == 200, listed.payload
            listed_ids = {item["run_id"] for item in listed.payload["items"]}
            assert manual_run["run_id"] in listed_ids
            assert sub_run["run_id"] in listed_ids
            assert cron_run["run_id"] not in listed_ids

            # 三分支语义互不串台
            assert manual_run.get("branch_id") is None
            assert sub_run["branch_id"] == branch["branch_id"]
            assert cron_run["branch_id"] is None

            # cron 侧只读投影照旧能还原自己的 run
            view = RV.project_run_records(
                [{"id": 1, "job_id": "job-mixed", "status": "queued",
                  "trigger_kind": "scheduled", "run_id": cron_run["run_id"]}],
                flow_db_path=world.db_path,
            )[0]
            assert view["run_state"] == RV.RUN_STATE_LINKED
            assert view["run_kind"] == "cron"
            assert view["run_source_job_id"] == "job-mixed"
            assert view["effective_status"] == "queued"
        finally:
            world.close()
