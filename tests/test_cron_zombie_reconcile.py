"""0.3.1 · S3-c —— cron 僵尸占位与跨库 run 对账。

覆盖 ``docs/design/scheduling.md`` §6.1 / §6.2「僵尸占位对账」：

- flow 侧 ``reconcile_cron_run``：活跃租约不回收；租约过期 ⇒ attempt stale +
  run interrupted（``cron_zombie_reclaimed``）；run 已终态原样返回（不重复写事件）；
  queued/running 无 active attempt ⇒ 保守 interrupted；断链 ⇒ 不可判定；
- scheduler 侧 ``_cleanup_zombies``：旧占位（run_id=NULL / 无占位）只清
  ``running_since``；有 run_id 走对账；flow 不可用 / 不可判定时保留占位重试；
  修复占位日志并在同一 runtime 事务条件清 ``running_since``；不改控制态；
- 幂等与竞争：重复对账不写第二条日志、不改已终态 run、不重复写事件；占位更新带
  ``status='running'`` 守卫、``running_since`` 清理带观测值守卫；
- 不自动重放：不新建 run / attempt / 第二条日志。

不依赖真实网络 / LLM。
"""

from __future__ import annotations

import os
import sqlite3
import time
from datetime import timedelta
from pathlib import Path

import pytest

import shepherd.flow.db as flow_db
from shepherd.cron import agent_run_link as LINK
from shepherd.cron import scheduler as S

OWNER = "test-owner"
FAR_FUTURE = "2099-01-01 00:00:00"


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


def _runtime(query: str, params: tuple = ()) -> list[dict]:
    with S._tx() as conn:
        return [dict(r) for r in conn.execute(query, params).fetchall()]


def _flow(query: str, params: tuple = (), *, path: str | None = None) -> list[dict]:
    conn = sqlite3.connect(path or os.environ["SHEPHERD_FLOW_DB_PATH"])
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


def _run_log(job_id: str) -> list[dict]:
    return _runtime("SELECT * FROM cron_run_log WHERE job_id = ? ORDER BY id", (job_id,))


def _runs(job_id: str) -> list[dict]:
    return _flow(
        "SELECT * FROM agent_runs WHERE source_job_id = ? ORDER BY created_at_ms, run_id",
        (job_id,),
    )


def _attempts(run_id: str) -> list[dict]:
    return _flow(
        "SELECT * FROM agent_attempts WHERE run_id = ? ORDER BY attempt_no", (run_id,)
    )


def _events(run_id: str) -> list[str]:
    return [
        r["event_type"]
        for r in _flow(
            "SELECT event_type FROM agent_events WHERE run_id = ? ORDER BY seq", (run_id,)
        )
    ]


def _now_ms() -> int:
    return int(time.time() * 1000)


def _stale_ts() -> str:
    return S._fmt(S._now() - timedelta(hours=2))


def _sched() -> S.CronScheduler:
    return S.CronScheduler(check_interval=1, owner="host:1", stale_running_timeout=60)


def _zombify(job_id: str, *, running_since: str | None = None) -> None:
    """把任务置为超时僵尸占位（next_run_at 推到未来，避免 tick 触发执行）。"""
    ts = running_since or _stale_ts()
    with S._tx() as conn:
        conn.execute(
            "UPDATE cron_jobs SET running_since = ?, last_run_at = ?, next_run_at = ? "
            "WHERE id = ?",
            (ts, ts, FAR_FUTURE, job_id),
        )


def _setup_round(
    job_id: str,
    monkeypatch,
    *,
    lease_expired: bool = True,
    run_marker: str = "m1",
) -> dict:
    """建好一轮：cron run + active attempt（可过期/有效）+ running 占位日志 + 僵尸占位。"""
    # create_job 里的 run 创建需要 profile 目录存在
    _script_job(job_id, "echo hi")
    now_ms = _now_ms()
    run = LINK.create_run(
        job_id=job_id,
        owner_profile=OWNER,
        trigger_kind="scheduled",
        run_marker=run_marker,
        now_ms=now_ms,
    )
    claim_ms = now_ms - 200_000 if lease_expired else now_ms
    claimed = LINK.claim_run(
        job_id=job_id,
        run_id=run["run_id"],
        worker_id="host:1",
        now_ms=claim_ms,
    )
    started = _stale_ts()
    placeholder_id = S.open_run_log(
        job_id=job_id,
        run_id=run["run_id"],
        trigger_kind="scheduled",
        started_at=started,
    )
    _zombify(job_id, running_since=started)
    return {
        "run_id": run["run_id"],
        "attempt_id": claimed["attempt"]["attempt_id"],
        "placeholder_id": placeholder_id,
        "started_at": started,
    }


# ── flow 侧：reconcile_cron_run / agent_run_link.reconcile_run ─

class TestReconcileFlow:
    """``agent_run_link.reconcile_run``（经 ``lifecycle.reconcile_cron_run``）判定。"""

    def test_active_lease_is_not_reclaimed(self, monkeypatch):
        info = _setup_round("rec-active", monkeypatch, lease_expired=False)

        out = LINK.reconcile_run(job_id="rec-active", run_id=info["run_id"], now_ms=_now_ms())

        assert out["outcome"] == LINK.RECONCILE_ACTIVE
        run = _runs("rec-active")[0]
        assert run["status"] == "running"
        assert _attempts(info["run_id"])[0]["status"] == "active"
        assert "attempt.stale" not in _events(info["run_id"])
        assert "run.interrupted" not in _events(info["run_id"])

    def test_expired_lease_marks_attempt_stale_and_run_interrupted(self, monkeypatch):
        info = _setup_round("rec-expired", monkeypatch, lease_expired=True)

        out = LINK.reconcile_run(job_id="rec-expired", run_id=info["run_id"], now_ms=_now_ms())

        assert out["outcome"] == LINK.RECONCILE_RECLAIMED
        assert out["run_status"] == "interrupted"
        run = _runs("rec-expired")[0]
        assert run["status"] == "interrupted"
        assert run["error_code"] == "cron_zombie_reclaimed"
        assert run["active_attempt_id"] is None
        assert run["ended_at_ms"] is not None

        attempts = _attempts(info["run_id"])
        assert len(attempts) == 1  # 不重建 attempt、不重放
        assert attempts[0]["status"] == "stale"
        assert attempts[0]["error_code"] == "cron_zombie_reclaimed"

        events = _events(info["run_id"])
        assert events.count("attempt.stale") == 1
        assert events.count("run.interrupted") == 1
        assert "run.succeeded" not in events

    def test_repeated_reconcile_is_idempotent_after_reclaim(self, monkeypatch):
        info = _setup_round("rec-idem", monkeypatch, lease_expired=True)
        LINK.reconcile_run(job_id="rec-idem", run_id=info["run_id"], now_ms=_now_ms())
        run_before = _runs("rec-idem")[0]
        events_before = _events(info["run_id"])

        again = LINK.reconcile_run(job_id="rec-idem", run_id=info["run_id"], now_ms=_now_ms())

        assert again["outcome"] == LINK.RECONCILE_TERMINAL
        assert again["reason"] == "already_terminal"
        run_after = _runs("rec-idem")[0]
        assert run_after["status"] == "interrupted"
        assert run_after["version"] == run_before["version"]  # 未再改 run
        assert _events(info["run_id"]) == events_before  # 未重复写事件
        assert len(_attempts(info["run_id"])) == 1

    @pytest.mark.parametrize("target", ["succeeded", "failed"])
    def test_terminal_run_returned_as_is(self, monkeypatch, target):
        _script_job(f"rec-term-{target}", "echo hi")
        run = LINK.create_run(
            job_id=f"rec-term-{target}",
            owner_profile=OWNER,
            trigger_kind="scheduled",
            run_marker="m1",
            now_ms=_now_ms(),
        )
        claimed = LINK.claim_run(
            job_id=f"rec-term-{target}", run_id=run["run_id"], worker_id="host:1",
            now_ms=_now_ms(),
        )
        LINK.finish_run(
            job_id=f"rec-term-{target}",
            run_id=run["run_id"],
            attempt_id=claimed["attempt"]["attempt_id"],
            status=target,
            error_code="cron_timeout" if target == "failed" else "",
            error_summary="timeout" if target == "failed" else "",
            now_ms=_now_ms(),
        )
        before = _runs(f"rec-term-{target}")[0]
        events_before = _events(run["run_id"])

        out = LINK.reconcile_run(
            job_id=f"rec-term-{target}", run_id=run["run_id"], now_ms=_now_ms()
        )

        assert out["outcome"] == LINK.RECONCILE_TERMINAL
        assert out["run_status"] == target
        after = _runs(f"rec-term-{target}")[0]
        assert after == before  # 行原样返回（含 version / ended_at_ms）
        assert _events(run["run_id"]) == events_before
        assert len(_attempts(run["run_id"])) == 1

    def test_cancelled_run_is_terminal(self, monkeypatch):
        _script_job("rec-cancel", "echo hi")
        run = LINK.create_run(
            job_id="rec-cancel", owner_profile=OWNER, trigger_kind="scheduled",
            run_marker="m1", now_ms=_now_ms(),
        )
        LINK.cancel_run(job_id="rec-cancel", run_id=run["run_id"], reason="test", now_ms=_now_ms())
        before = _runs("rec-cancel")[0]
        events_before = _events(run["run_id"])

        out = LINK.reconcile_run(job_id="rec-cancel", run_id=run["run_id"], now_ms=_now_ms())

        assert out["outcome"] == LINK.RECONCILE_TERMINAL
        assert out["run_status"] == "cancelled"
        assert _runs("rec-cancel")[0] == before
        assert _events(run["run_id"]) == events_before

    def test_queued_run_without_active_attempt_is_interrupted(self):
        _script_job("rec-queued", "echo hi")
        run = LINK.create_run(
            job_id="rec-queued", owner_profile=OWNER, trigger_kind="scheduled",
            run_marker="m1", now_ms=_now_ms(),
        )

        out = LINK.reconcile_run(job_id="rec-queued", run_id=run["run_id"], now_ms=_now_ms())

        assert out["outcome"] == LINK.RECONCILE_RECLAIMED
        assert out["reason"] == "no_active_attempt"
        row = _runs("rec-queued")[0]
        assert row["status"] == "interrupted"
        assert row["error_code"] == "cron_zombie_reclaimed"
        assert "run.interrupted" in _events(run["run_id"])
        assert _attempts(run["run_id"]) == []  # 不伪造 attempt

        again = LINK.reconcile_run(job_id="rec-queued", run_id=run["run_id"], now_ms=_now_ms())
        assert again["outcome"] == LINK.RECONCILE_TERMINAL
        assert _events(run["run_id"]).count("run.interrupted") == 1

    def test_running_run_without_active_attempt_is_interrupted(self, monkeypatch):
        info = _setup_round("rec-noactive", monkeypatch, lease_expired=True)
        # 模拟 attempt 已被别处收尾（非 active），run 仍 running
        _flow_exec(
            "UPDATE agent_attempts SET status = 'failed' WHERE attempt_id = ?",
            (info["attempt_id"],),
        )

        out = LINK.reconcile_run(job_id="rec-noactive", run_id=info["run_id"], now_ms=_now_ms())

        assert out["outcome"] == LINK.RECONCILE_RECLAIMED
        assert out["reason"] == "no_active_attempt"
        assert _runs("rec-noactive")[0]["status"] == "interrupted"
        assert len(_attempts(info["run_id"])) == 1

    def test_missing_run_is_undetermined_and_not_fabricated(self):
        out = LINK.reconcile_run(
            job_id="rec-missing", run_id="run_does_not_exist", now_ms=_now_ms()
        )

        assert out["outcome"] == LINK.RECONCILE_UNDETERMINED
        assert out["reason"] == "run_not_found"
        assert out["run"] is None
        assert _flow("SELECT * FROM agent_runs WHERE run_id = ?", ("run_does_not_exist",)) == []

    def test_run_of_other_job_is_undetermined(self, monkeypatch):
        info = _setup_round("rec-owner-a", monkeypatch, lease_expired=True)
        before = _runs("rec-owner-a")[0]
        events_before = _events(info["run_id"])

        out = LINK.reconcile_run(job_id="rec-owner-b", run_id=info["run_id"], now_ms=_now_ms())

        assert out["outcome"] == LINK.RECONCILE_UNDETERMINED
        assert out["reason"] == "run_job_mismatch"
        assert _runs("rec-owner-a")[0] == before
        assert _events(info["run_id"]) == events_before

    def test_missing_flow_db_raises_unavailable(self, monkeypatch, tmp_path):
        monkeypatch.setenv("SHEPHERD_FLOW_DB_PATH", str(tmp_path / "no-such-flow.db"))
        with pytest.raises(LINK.FlowUnavailableError):
            LINK.reconcile_run(job_id="ang", run_id="run_x", now_ms=_now_ms())
        assert not (tmp_path / "no-such-flow.db").exists()  # 对账绝不建库

    def test_locked_flow_db_raises_flow_locked(self, monkeypatch):
        def _locked(path):
            raise sqlite3.OperationalError("database is locked")

        monkeypatch.setattr(LINK, "_connect", _locked)
        with pytest.raises(LINK.FlowLockedError):
            LINK.reconcile_run(job_id="ang", run_id="run_x", now_ms=_now_ms())

    def test_schema_unsupported_flow_db_is_refused_readonly(self, monkeypatch, tmp_path):
        legacy = tmp_path / "legacy-flow.db"
        conn = sqlite3.connect(str(legacy))
        try:
            conn.executescript(
                """
                CREATE TABLE issues (id TEXT, title TEXT);
                CREATE TABLE flow_phases (id TEXT);
                CREATE TABLE flow_tasks (id TEXT);
                CREATE TABLE projects (id TEXT);
                CREATE TABLE approval_requests (id TEXT);
                """
            )
            conn.commit()
        finally:
            conn.close()
        before = legacy.read_bytes()
        monkeypatch.setenv("SHEPHERD_FLOW_DB_PATH", str(legacy))

        from shepherd.schema_baseline import SchemaUnsupportedError

        with pytest.raises(SchemaUnsupportedError) as info:
            LINK.reconcile_run(job_id="old", run_id="run_x", now_ms=_now_ms())
        assert info.value.code == "schema_unsupported"
        assert legacy.read_bytes() == before  # 零 DDL：库文件一个字节不变


# ── scheduler 侧：_cleanup_zombies 对账 ──────────────────────

class TestCleanupZombiesReconcile:

    def test_active_lease_blocks_reclaim(self, monkeypatch):
        info = _setup_round("z-active", monkeypatch, lease_expired=False)
        sched = _sched()

        assert sched._cleanup_zombies() == 0

        assert S.get_job("z-active")["running_since"] is not None
        log = _run_log("z-active")[0]
        assert log["id"] == info["placeholder_id"]
        assert log["status"] == "running"
        assert log["completed_at"] is None
        assert _runs("z-active")[0]["status"] == "running"
        assert _attempts(info["run_id"])[0]["status"] == "active"

    def test_expired_lease_reclaims_run_and_repairs_log(self, monkeypatch):
        info = _setup_round("z-expired", monkeypatch, lease_expired=True)
        job_before = S.get_job("z-expired")
        sched = _sched()

        assert sched._cleanup_zombies() == 1

        # run / attempt 收敛
        run = _runs("z-expired")[0]
        assert run["status"] == "interrupted"
        assert run["error_code"] == "cron_zombie_reclaimed"
        attempts = _attempts(info["run_id"])
        assert len(attempts) == 1
        assert attempts[0]["status"] == "stale"
        events = _events(info["run_id"])
        assert events.count("attempt.stale") == 1
        assert events.count("run.interrupted") == 1

        # 日志占位修复为 interrupted（同一条日志，无第二条）
        logs = _run_log("z-expired")
        assert len(logs) == 1
        log = logs[0]
        assert log["status"] == "interrupted"
        assert "cron_zombie_reclaimed" in (log["error"] or "")
        assert log["completed_at"] is not None
        assert log["duration_ms"] is not None and log["duration_ms"] >= 0
        assert log["run_id"] == info["run_id"]

        # 只清 running_since，控制态不变（不因回收额外 suspend / 计失败）
        job_after = S.get_job("z-expired")
        assert job_after["running_since"] is None
        assert job_after["status"] == job_before["status"] == "active"
        assert job_after["fail_count"] == job_before["fail_count"] == 0
        assert job_after["next_run_at"] == job_before["next_run_at"]

        # 重复清理无副作用：不重复写事件 / 不改 run / 不产生第二条日志
        events_snapshot = _events(info["run_id"])
        run_snapshot = _runs("z-expired")[0]
        assert sched._cleanup_zombies() == 0
        assert _run_log("z-expired") == logs
        assert _runs("z-expired") == [run_snapshot]
        assert _events(info["run_id"]) == events_snapshot
        assert len(_attempts(info["run_id"])) == 1

    @pytest.mark.parametrize(
        "run_status,log_status,error_hint",
        [
            ("succeeded", "ok", None),
            ("failed", "error", "cron_timeout"),
            ("interrupted", "interrupted", "cron_zombie_reclaimed"),
        ],
    )
    def test_terminal_run_repairs_placeholder_log(
        self, monkeypatch, run_status, log_status, error_hint
    ):
        job_id = f"z-term-{run_status}"
        _script_job(job_id, "echo hi")
        run = LINK.create_run(
            job_id=job_id, owner_profile=OWNER, trigger_kind="scheduled",
            run_marker="m1", now_ms=_now_ms(),
        )
        claimed = LINK.claim_run(
            job_id=job_id, run_id=run["run_id"], worker_id="host:1",
            now_ms=_now_ms() - 200_000 if run_status == "interrupted" else _now_ms(),
        )
        if run_status == "succeeded":
            LINK.finish_run(
                job_id=job_id, run_id=run["run_id"],
                attempt_id=claimed["attempt"]["attempt_id"], status="succeeded",
                now_ms=_now_ms(),
            )
        elif run_status == "failed":
            LINK.finish_run(
                job_id=job_id, run_id=run["run_id"],
                attempt_id=claimed["attempt"]["attempt_id"], status="failed",
                error_code="cron_timeout", error_summary="timeout after 1s",
                now_ms=_now_ms(),
            )
        else:
            # 先由对账把 run 标成 interrupted，但占位日志还停在 running（模拟日志写失败）
            LINK.reconcile_run(job_id=job_id, run_id=run["run_id"], now_ms=_now_ms())

        started = _stale_ts()
        S.open_run_log(
            job_id=job_id, run_id=run["run_id"], trigger_kind="scheduled", started_at=started,
        )
        _zombify(job_id, running_since=started)
        run_before = _runs(job_id)[0]
        attempts_before = _attempts(run["run_id"])
        events_before = _events(run["run_id"])

        sched = _sched()
        assert sched._cleanup_zombies() == 1

        logs = _run_log(job_id)
        assert len(logs) == 1
        assert logs[0]["status"] == log_status
        assert logs[0]["completed_at"] is not None
        assert logs[0]["duration_ms"] is not None
        if error_hint is None:
            assert logs[0]["error"] is None
        else:
            assert error_hint in (logs[0]["error"] or "")
        assert S.get_job(job_id)["running_since"] is None

        # 已终态 run 原样不动 / 不重复写事件 / 不新建 attempt（不重跑）
        assert _runs(job_id)[0] == run_before
        assert _attempts(run["run_id"]) == attempts_before
        assert _events(run["run_id"]) == events_before

        # 幂等：重复清理不改日志、不产生第二条
        assert sched._cleanup_zombies() == 0
        assert _run_log(job_id) == logs
        assert _runs(job_id)[0] == run_before

    def test_flow_unavailable_keeps_placeholder_and_retries_later(self, monkeypatch):
        info = _setup_round("z-flowdown", monkeypatch, lease_expired=True)
        flow_path = os.environ["SHEPHERD_FLOW_DB_PATH"]
        monkeypatch.setenv("SHEPHERD_FLOW_DB_PATH", str(Path(flow_path).with_name("gone.db")))
        sched = _sched()

        assert sched._cleanup_zombies() == 0

        assert S.get_job("z-flowdown")["running_since"] is not None
        log = _run_log("z-flowdown")[0]
        assert log["status"] == "running"
        assert log["completed_at"] is None
        run_rows = _flow(
            "SELECT * FROM agent_runs WHERE run_id = ?", (info["run_id"],), path=flow_path
        )
        assert run_rows[0]["status"] == "running"

        # 恢复 flow.db 后下个 tick 成功对账
        monkeypatch.setenv("SHEPHERD_FLOW_DB_PATH", flow_path)
        assert sched._cleanup_zombies() == 1
        assert _run_log("z-flowdown")[0]["status"] == "interrupted"
        assert _runs("z-flowdown")[0]["status"] == "interrupted"
        assert S.get_job("z-flowdown")["running_since"] is None
        assert info["run_id"]

    def test_reconcile_exception_keeps_placeholder(self, monkeypatch):
        _setup_round("z-boom", monkeypatch, lease_expired=True)

        def _boom(**kwargs):
            raise LINK.FlowLockedError("database is locked")

        monkeypatch.setattr(LINK, "reconcile_run", _boom)
        sched = _sched()

        assert sched._cleanup_zombies() == 0
        assert S.get_job("z-boom")["running_since"] is not None
        assert _run_log("z-boom")[0]["status"] == "running"

    def test_broken_link_keeps_placeholder_without_fabricating_run(self):
        _script_job("z-broken", "echo hi")
        started = _stale_ts()
        S.open_run_log(
            job_id="z-broken", run_id="run_ghost", trigger_kind="scheduled", started_at=started,
        )
        _zombify("z-broken", running_since=started)
        sched = _sched()

        assert sched._cleanup_zombies() == 0

        assert S.get_job("z-broken")["running_since"] is not None
        log = _run_log("z-broken")[0]
        assert log["status"] == "running" and log["run_id"] == "run_ghost"
        assert _runs("z-broken") == []  # 不伪造 run
        # 下个 tick 仍会重试（仍不可判定），依旧不释放占位
        assert sched._cleanup_zombies() == 0
        assert S.get_job("z-broken")["running_since"] is not None

    def test_old_placeholder_without_run_id_only_clears_running_since(self):
        _script_job("z-legacy-log", "echo hi")
        started = _stale_ts()
        with S._tx() as conn:
            conn.execute(
                "INSERT INTO cron_run_log (job_id, status, started_at, trigger_kind, run_id) "
                "VALUES (?, 'running', ?, 'scheduled', NULL)",
                ("z-legacy-log", started),
            )
        _zombify("z-legacy-log", running_since=started)
        sched = _sched()

        assert sched._cleanup_zombies() == 1

        assert S.get_job("z-legacy-log")["running_since"] is None
        logs = _run_log("z-legacy-log")
        assert len(logs) == 1
        assert logs[0]["status"] == "running"  # 旧行不被改写
        assert logs[0]["run_id"] is None
        assert _runs("z-legacy-log") == []  # 不伪造 run
        assert S.get_job("z-legacy-log")["fail_count"] == 0

    def test_old_job_without_placeholder_keeps_legacy_behavior(self):
        _script_job("z-legacy-job", "echo hi")
        _zombify("z-legacy-job")
        sched = _sched()

        assert sched._cleanup_zombies() == 1

        assert S.get_job("z-legacy-job")["running_since"] is None
        assert _run_log("z-legacy-job") == []
        assert _runs("z-legacy-job") == []

    async def test_tick_reclaims_once_and_never_replays(self, monkeypatch):
        _setup_round("z-tick", monkeypatch, lease_expired=True)

        result = await _sched().tick()

        assert result["zombies"] == 1
        assert result["executed"] == 0  # next_run_at 在未来 ⇒ 不自动重放
        assert len(_runs("z-tick")) == 1
        assert len(_attempts(_runs("z-tick")[0]["run_id"])) == 1
        assert len(_run_log("z-tick")) == 1
        assert S.get_job("z-tick")["running_since"] is None
        assert S.get_job("z-tick")["run_count"] == 0

    def test_cleanup_does_not_override_finished_placeholder(self, monkeypatch):
        """竞争守卫：占位已被 _finish_job 写成终态时，对账不覆盖它（只清占位）。"""
        _script_job("z-race", "echo hi")
        run = LINK.create_run(
            job_id="z-race", owner_profile=OWNER, trigger_kind="scheduled",
            run_marker="m1", now_ms=_now_ms(),
        )
        claimed = LINK.claim_run(
            job_id="z-race", run_id=run["run_id"], worker_id="host:1", now_ms=_now_ms(),
        )
        started = _stale_ts()
        placeholder_id = S.open_run_log(
            job_id="z-race", run_id=run["run_id"], trigger_kind="scheduled", started_at=started,
        )
        LINK.finish_run(
            job_id="z-race", run_id=run["run_id"],
            attempt_id=claimed["attempt"]["attempt_id"], status="succeeded", now_ms=_now_ms(),
        )
        # 模拟 _finish_job 已把占位写成终态（但 running_since 仍停在旧值）
        with S._tx() as conn:
            conn.execute(
                "UPDATE cron_run_log SET status = 'ok', completed_at = ?, duration_ms = 5, "
                "output = 'finished' WHERE id = ?",
                ("2026-01-01 00:00:00", placeholder_id),
            )
        _zombify("z-race", running_since=started)

        assert _sched()._cleanup_zombies() == 1

        log = _run_log("z-race")[0]
        assert log["status"] == "ok"  # 未被覆盖成别的状态
        assert log["completed_at"] == "2026-01-01 00:00:00"
        assert log["duration_ms"] == 5
        assert log["output"] == "finished"
        assert S.get_job("z-race")["running_since"] is None
        assert len(_run_log("z-race")) == 1

    def test_release_guard_does_not_clear_newer_running_since(self):
        """竞争守卫：只清被观察到的 running_since，不误清新一轮占上的位。"""
        _script_job("z-newer", "echo hi")
        newer = S._fmt(S._now())
        with S._tx() as conn:
            conn.execute(
                "UPDATE cron_jobs SET running_since = ? WHERE id = 'z-newer'", (newer,)
            )

        released = S.CronScheduler._release_running_marker(
            "z-newer", _stale_ts(), S._now()
        )

        assert released is False
        assert S.get_job("z-newer")["running_since"] == newer

    def test_duplicate_running_placeholders_use_latest(self, monkeypatch):
        info = _setup_round("z-dup-log", monkeypatch, lease_expired=True)
        # 再插一条更新的 running 占位（指向同一个 run——唯一索引允许 NULL，阻止重复 run_id）
        with S._tx() as conn:
            conn.execute(
                "INSERT INTO cron_run_log (job_id, status, started_at, trigger_kind, run_id) "
                "VALUES (?, 'running', ?, 'scheduled', NULL)",
                ("z-dup-log", _stale_ts()),
            )

        assert _sched()._cleanup_zombies() == 1

        logs = _run_log("z-dup-log")
        # 带 run_id 的那条被修复；无 run_id 的旧行保持原样（不被改写）
        by_run = [r for r in logs if r["run_id"] == info["run_id"]]
        assert len(by_run) == 1 and by_run[0]["status"] == "interrupted"
        null_rows = [r for r in logs if r["run_id"] is None]
        assert len(null_rows) == 1 and null_rows[0]["status"] == "running"
