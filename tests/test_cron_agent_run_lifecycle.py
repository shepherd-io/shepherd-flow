"""0.3.1 · S3-b —— cron 执行接入 ``agent_runs`` 生命周期与心跳。

覆盖 docs/design/scheduling.md「cron 执行 ↔ agent_runs 运行身份」：

- scheduled / manual（run-once）各建 1 个 ``kind=cron`` run + 1 个 attempt，日志
  ``run_id`` 可回链；manual 不改 ``next_run_at``；
- 重复 tick 被 ``running_since`` 挡下时没有新 run、没有新日志；
- 失败路径 fail closed：建 run 失败 / claim 失败 / owner 缺失都不执行任务；
  claim 失败取消刚建的 queued run；run 终态写入失败保留占位与 ``running_since``；
- 心跳 ``stale_attempt``：取消本地执行（含子进程清理）并记 ``cron_lease_lost``，
  不写伪造成功；
- 状态映射：ok→succeeded、error→failed、超时→``cron_timeout``、意外异常→
  ``cron_execution_failed``、waiting→``cron_waiting_unsupported``、未知→failed。

不依赖真实网络 / LLM。
"""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import time
from pathlib import Path

import pytest

import shepherd.flow.db as flow_db
from shepherd.cron import agent_run_link as LINK
from shepherd.cron import scheduler as S

OWNER = "test-owner"


# ── fixtures ──────────────────────────────────────────────────

@pytest.fixture(autouse=True)
def _isolated_dbs(monkeypatch, tmp_path):
    """每例一份独立的 runtime.db / flow.db + 归属 profile。"""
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


def _run_log(job_id: str) -> list[dict]:
    return _runtime("SELECT * FROM cron_run_log WHERE job_id = ? ORDER BY id", (job_id,))


def _runs(job_id: str) -> list[dict]:
    return _flow(
        "SELECT * FROM agent_runs WHERE source_job_id = ? ORDER BY created_at_ms, run_id",
        (job_id,),
    )


def _attempts(run_id: str) -> list[dict]:
    return _flow("SELECT * FROM agent_attempts WHERE run_id = ? ORDER BY attempt_no", (run_id,))


def _events(run_id: str) -> list[str]:
    return [
        r["event_type"]
        for r in _flow(
            "SELECT event_type FROM agent_events WHERE run_id = ? ORDER BY seq", (run_id,)
        )
    ]


def _boom(**kwargs):
    raise RuntimeError("flow.db unavailable")


def _pid_alive(pid: int) -> bool:
    """进程是否仍在执行（僵尸 / 已退出都算不在执行）。"""
    try:
        with open(f"/proc/{pid}/stat", encoding="utf-8") as fh:
            stat = fh.read()
    except FileNotFoundError:
        return False
    state = stat.rsplit(")", 1)[1].split()[0]
    return state not in ("Z", "X")


# ── 身份与字段映射 ────────────────────────────────────────────

class TestCronRunIdentity:

    async def test_scheduled_tick_creates_cron_run_attempt_and_log_link(self):
        _script_job("sched-run", "echo hello")
        _set_due("sched-run")

        result = await S.CronScheduler(owner="host:1").tick()
        assert result["executed"] == 1

        logs = _run_log("sched-run")
        assert len(logs) == 1
        log = logs[0]
        assert log["status"] == "ok" and log["run_id"]

        runs = _runs("sched-run")
        assert len(runs) == 1
        run = runs[0]
        assert log["run_id"] == run["run_id"]

        assert run["kind"] == "cron"
        assert run["trigger_kind"] == "scheduled"
        assert run["owner_profile"] == OWNER
        assert run["owner_uid"] == "cron:sched-run"
        assert run["created_by_uid"] == "cron:sched-run"
        assert run["role"] == "executor"
        assert run["branch_id"] is None
        assert run["acceptance_state"] == "not_required"
        assert run["project_id"] is None
        assert run["mode"] == "live"
        assert run["request_id"].startswith("cron:sched-run:")
        assert run["status"] == "succeeded"
        assert run["ended_at_ms"] is not None

        attempts = _attempts(run["run_id"])
        assert len(attempts) == 1
        assert attempts[0]["status"] == "succeeded"
        assert attempts[0]["attempt_no"] == 1

        events = _events(run["run_id"])
        assert events[0] == "run.created"
        assert "run.claimed" in events
        assert "run.succeeded" in events

    async def test_manual_run_once_creates_manual_cron_run_without_rescheduling(self):
        _script_job("manual-run", "echo hi")
        before = S.get_job("manual-run")["next_run_at"]

        result = await S.CronScheduler(owner="host:1").run_job_once("manual-run")
        assert result["status"] == "ok"

        logs = _run_log("manual-run")
        assert len(logs) == 1
        assert logs[0]["trigger_kind"] == "manual" and logs[0]["run_id"]

        runs = _runs("manual-run")
        assert len(runs) == 1
        assert runs[0]["kind"] == "cron"
        assert runs[0]["trigger_kind"] == "manual"
        assert runs[0]["status"] == "succeeded"
        assert logs[0]["run_id"] == runs[0]["run_id"]
        assert len(_attempts(runs[0]["run_id"])) == 1

        # 人工触发不改变任务节律
        assert S.get_job("manual-run")["next_run_at"] == before

    def test_create_run_is_idempotent_by_request_id(self):
        first = LINK.create_run(
            job_id="idem", owner_profile=OWNER, trigger_kind="scheduled",
            run_marker="m1", now_ms=1000,
        )
        second = LINK.create_run(
            job_id="idem", owner_profile=OWNER, trigger_kind="scheduled",
            run_marker="m1", now_ms=2000,
        )
        assert first["run_id"] == second["run_id"]
        runs = _runs("idem")
        assert len(runs) == 1
        assert runs[0]["request_id"] == "cron:idem:m1"
        assert _events(first["run_id"]).count("run.created") == 1

    def test_create_run_requires_owner_profile(self):
        with pytest.raises(LINK.LifecycleError) as info:
            LINK.create_run(
                job_id="no-owner", owner_profile="  ", trigger_kind="scheduled",
                run_marker="m1", now_ms=1000,
            )
        assert info.value.code == "invalid_argument"
        assert _runs("no-owner") == []


# ── 重复 tick / 占位挡下 ──────────────────────────────────────

class TestDuplicateTick:

    async def test_running_since_blocks_second_tick_without_new_run_or_log(self):
        _script_job("dup", "echo x")
        _set_due("dup")
        with S._tx() as conn:
            conn.execute(
                "UPDATE cron_jobs SET running_since = ? WHERE id = 'dup'",
                (S._fmt(S._now()),),
            )

        result = await S.CronScheduler(owner="host:1").tick()
        assert result["executed"] == 0
        assert _run_log("dup") == []
        assert _runs("dup") == []


# ── 失败语义（fail closed）───────────────────────────────────

class TestFailureSemantics:

    async def test_create_run_failure_does_not_execute_task(self, monkeypatch, tmp_path):
        marker = tmp_path / "ran.marker"
        _script_job("cf-create", f"echo ran > {marker}")
        _set_due("cf-create")
        monkeypatch.setattr(LINK, "create_run", _boom)

        result = await S.CronScheduler(owner="host:1").tick()
        assert result["executed"] == 1

        assert not marker.exists()  # fail closed：任务没有执行
        logs = _run_log("cf-create")
        assert len(logs) == 1
        assert logs[0]["status"] == "error"
        assert logs[0]["run_id"] is None
        assert "cron_run_create_failed" in (logs[0]["error"] or "")

        job = S.get_job("cf-create")
        assert job["fail_count"] == 1
        assert job["running_since"] is None
        assert _runs("cf-create") == []

    async def test_claim_run_failure_cancels_queued_run_and_releases_placeholder(
        self, monkeypatch, tmp_path
    ):
        marker = tmp_path / "ran.marker"
        _script_job("cf-claim", f"echo ran > {marker}")
        _set_due("cf-claim")
        monkeypatch.setattr(LINK, "claim_run", _boom)

        await S.CronScheduler(owner="host:1").tick()

        assert not marker.exists()
        runs = _runs("cf-claim")
        assert len(runs) == 1
        assert runs[0]["status"] == "cancelled"  # 不留无人处理的 queued run

        logs = _run_log("cf-claim")
        assert len(logs) == 1
        assert logs[0]["status"] == "error"
        assert "cron_run_claim_failed" in (logs[0]["error"] or "")
        assert logs[0]["run_id"] == runs[0]["run_id"]

        job = S.get_job("cf-claim")
        assert job["fail_count"] == 1
        assert job["running_since"] is None

    async def test_missing_owner_does_not_create_anonymous_run(self, monkeypatch, tmp_path):
        marker = tmp_path / "ran.marker"
        _script_job("cf-owner", f"echo ran > {marker}")
        _set_due("cf-owner")
        with S._tx() as conn:
            conn.execute("UPDATE cron_jobs SET owner = NULL WHERE id = 'cf-owner'")

        await S.CronScheduler(owner="host:1").tick()

        assert not marker.exists()
        assert _runs("cf-owner") == []
        logs = _run_log("cf-owner")
        assert len(logs) == 1
        assert logs[0]["status"] == "error"
        assert logs[0]["run_id"] is None
        assert "cron_run_create_failed" in (logs[0]["error"] or "")
        job = S.get_job("cf-owner")
        assert job["fail_count"] == 1
        assert job["running_since"] is None

    async def test_run_terminal_write_failure_keeps_placeholder_and_running_since(
        self, monkeypatch, tmp_path
    ):
        marker = tmp_path / "ran.marker"
        _script_job("cf-finish", f"echo ran > {marker}")
        _set_due("cf-finish")
        monkeypatch.setattr(LINK, "finish_run", _boom)

        captured: dict = {}

        async def fake_deliver(job, result, **kwargs):
            captured["result"] = result
            return {"woken": False}

        monkeypatch.setattr(S._delivery, "deliver_result", fake_deliver)

        result = await S.CronScheduler(owner="host:1").tick()
        assert result["executed"] == 1

        # 任务确实执行过，但 run 终态没写进去 ⇒ 不更新日志 / 不清 running_since
        assert marker.exists()
        job = S.get_job("cf-finish")
        assert job["running_since"] is not None
        assert job["fail_count"] == 0 and job["run_count"] == 0

        logs = _run_log("cf-finish")
        assert len(logs) == 1
        assert logs[0]["status"] == "running"
        assert logs[0]["completed_at"] is None and logs[0]["duration_ms"] is None

        runs = _runs("cf-finish")
        assert len(runs) == 1
        assert runs[0]["status"] == "running"  # 未写终态
        assert logs[0]["run_id"] == runs[0]["run_id"]

        # 不触发成功交付
        assert captured["result"]["status"] != "ok"
        assert "cron_run_finish_failed" in captured["result"]["reason"]

        # 占位仍在 ⇒ 下一次 tick 被 running_since 挡下，不重复执行
        again = await S.CronScheduler(owner="host:1").tick()
        assert again["executed"] == 0
        assert len(_runs("cf-finish")) == 1
        assert len(_run_log("cf-finish")) == 1


# ── 心跳 / 租约丢失 ──────────────────────────────────────────

class TestHeartbeat:

    async def test_stale_attempt_cancels_execution_and_kills_child_processes(
        self, tmp_path
    ):
        pidfile = tmp_path / "pids.txt"
        _script_job("hb-lost", f"sleep 30 & echo $$ $! > {pidfile}; wait")
        _set_due("hb-lost")

        sched = S.CronScheduler(owner="host:1", heartbeat_interval=0.05)
        task = asyncio.create_task(sched.tick())

        # 等脚本真正跑起来 + run 处于 running
        deadline = time.time() + 5
        run = None
        while time.time() < deadline:
            rows = _runs("hb-lost")
            if rows and rows[0]["status"] == "running" and pidfile.exists():
                run = rows[0]
                break
            await asyncio.sleep(0.02)
        assert run is not None, "run 未在预期时间内进入 running"

        # 模拟租约被推进 / 另一 owner：把 attempt 租约置为已过期
        _flow_exec(
            "UPDATE agent_attempts SET lease_expires_at_ms = 1 WHERE run_id = ?",
            (run["run_id"],),
        )

        started = time.time()
        await asyncio.wait_for(task, timeout=10)
        assert time.time() - started < 8  # 有界：不等 sleep 30 结束

        logs = _run_log("hb-lost")
        assert len(logs) == 1
        assert logs[0]["status"] == "error"
        assert "cron_lease_lost" in (logs[0]["error"] or "")
        assert logs[0]["run_id"] == run["run_id"]

        # 不再写 run 终态：惰性过期把 attempt 标 stale、run 标 interrupted（不是 succeeded）
        assert _runs("hb-lost")[0]["status"] == "interrupted"
        attempts = _attempts(run["run_id"])
        assert attempts[0]["status"] == "stale"
        assert "run.succeeded" not in _events(run["run_id"])

        job = S.get_job("hb-lost")
        assert job["running_since"] is None
        assert job["fail_count"] == 1

        # 子进程（shell 与后台 sleep）被清理：不留孤儿
        pids = [int(x) for x in pidfile.read_text().split()]
        assert len(pids) == 2
        wait_deadline = time.time() + 3
        while time.time() < wait_deadline and any(_pid_alive(p) for p in pids):
            await asyncio.sleep(0.05)
        assert not any(_pid_alive(p) for p in pids)

    async def test_transient_heartbeat_error_is_retried_and_execution_succeeds(
        self, monkeypatch
    ):
        calls = {"n": 0}
        real = LINK.heartbeat

        def flaky(**kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("database is locked")
            return real(**kwargs)

        monkeypatch.setattr(LINK, "heartbeat", flaky)
        _script_job("hb-flaky", "sleep 0.3")
        _set_due("hb-flaky")

        await S.CronScheduler(owner="host:1", heartbeat_interval=0.05).tick()

        assert calls["n"] >= 2
        logs = _run_log("hb-flaky")
        assert logs[0]["status"] == "ok"
        assert _runs("hb-flaky")[0]["status"] == "succeeded"


# ── 状态映射 ──────────────────────────────────────────────────

class TestStateMapping:

    async def test_timeout_maps_to_failed_with_cron_timeout(self):
        _script_job("map-timeout", "sleep 5", timeout_seconds=1)
        _set_due("map-timeout")

        await S.CronScheduler(owner="host:1").tick()

        runs = _runs("map-timeout")
        assert len(runs) == 1
        assert runs[0]["status"] == "failed"
        assert runs[0]["error_code"] == "cron_timeout"
        logs = _run_log("map-timeout")
        assert logs[0]["status"] == "error"
        assert logs[0]["run_id"] == runs[0]["run_id"]

    async def test_error_status_maps_to_failed(self):
        _script_job("map-error", "echo boom >&2; exit 3")
        _set_due("map-error")

        await S.CronScheduler(owner="host:1").tick()

        runs = _runs("map-error")
        assert runs[0]["status"] == "failed"
        assert runs[0]["error_code"] == "cron_execution_failed"
        assert len(_attempts(runs[0]["run_id"])) == 1
        assert _attempts(runs[0]["run_id"])[0]["status"] == "failed"

    async def test_unexpected_exception_maps_to_cron_execution_failed(self, monkeypatch):
        _script_job("map-boom", "echo x")
        _set_due("map-boom")
        sched = S.CronScheduler(owner="host:1")

        async def _explode(job, **kwargs):
            raise RuntimeError("executor exploded")

        monkeypatch.setattr(sched, "_run_declared", _explode)
        await sched.tick()

        runs = _runs("map-boom")
        assert runs[0]["status"] == "failed"
        assert runs[0]["error_code"] == "cron_execution_failed"
        assert "executor exploded" in (runs[0]["error_summary"] or "")

    async def test_waiting_status_maps_to_failed_with_waiting_unsupported(self, monkeypatch):
        _script_job("map-wait", "echo x")
        _set_due("map-wait")
        sched = S.CronScheduler(owner="host:1")

        async def _waiting(job, **kwargs):
            return {"status": "waiting", "reason": "needs_input"}

        monkeypatch.setattr(sched, "_run_declared", _waiting)
        await sched.tick()

        runs = _runs("map-wait")
        assert runs[0]["status"] == "failed"
        assert runs[0]["error_code"] == "cron_waiting_unsupported"
        logs = _run_log("map-wait")
        assert logs[0]["status"] == "waiting"  # 日志保留原始状态语义

    async def test_unknown_status_maps_to_failed(self, monkeypatch):
        _script_job("map-weird", "echo x")
        _set_due("map-weird")
        sched = S.CronScheduler(owner="host:1")

        async def _weird(job, **kwargs):
            return {"status": "exploded"}

        monkeypatch.setattr(sched, "_run_declared", _weird)
        await sched.tick()

        runs = _runs("map-weird")
        assert runs[0]["status"] == "failed"
        logs = _run_log("map-weird")
        assert logs[0]["status"] == "exploded"  # 原始状态保留在日志
        assert "exploded" in (logs[0]["output"] or "")


# ── #610 · cron 执行把**已 claim 的 cron run** 绑成父 run 上下文 ────────


class TestCronRunContextBinding:
    """cron 入口的 ``subagent`` 可达性（GitHub #610 · 设计 §4.4）。

    cron 已建好并 claim 了 ``kind=cron`` 的 run ⇒ 驱动 agent loop 时把**同一条**
    run 绑进 ``run_context_scope``，**不**另造 manual 根 run；owner 是服务主体
    ``cron:<job_id>``（不是模型入参）。
    """

    async def test_run_declared_sees_cron_run_context(self, monkeypatch):
        from shepherd.tools import subagent

        _script_job("ctx-bind", "echo hi")
        _set_due("ctx-bind")
        sched = S.CronScheduler(owner="host:1")
        seen: dict = {}

        async def _probe(job, **kwargs):
            seen["ctx"] = subagent.get_run_context()
            seen["list"] = await subagent.handler(action="list")
            return {"status": "ok"}

        monkeypatch.setattr(sched, "_run_declared", _probe)
        await sched.tick()

        runs = _runs("ctx-bind")
        assert len(runs) == 1
        assert runs[0]["kind"] == "cron"  # 没有另造 manual 根 run
        ctx = seen["ctx"]
        assert ctx is not None, "cron 执行必须绑定 run context"
        assert ctx["run_id"] == runs[0]["run_id"]
        assert ctx["owner_uid"] == "cron:ctx-bind"
        assert ctx["owner_profile"] == OWNER
        # 工具面对账：不是 subagent_run_context_missing
        assert json.loads(seen["list"]).get("error") != subagent.CODE_RUN_CONTEXT_MISSING
        # 执行结束上下文复位（不泄漏给下一次 tick）
        assert subagent.get_run_context() is None

    async def test_run_declared_without_job_id_still_runs(self, monkeypatch):
        """拿不到服务主体身份（job 无 id）⇒ 只降级为无上下文，**不**挡执行。"""
        from shepherd.tools import subagent

        sched = S.CronScheduler(owner="host:1")
        seen: dict = {}

        async def _probe(job, **kwargs):
            seen["ctx"] = subagent.get_run_context()
            return {"status": "ok"}

        monkeypatch.setattr(sched, "_run_declared", _probe)
        out = await sched._run_declared_with_run_context(
            {"job_type": "agent", "owner": OWNER}, trigger_kind="scheduled",
            run_id="ar_x", job_id="",
        )
        assert out == {"status": "ok"}
        assert seen["ctx"] is None
