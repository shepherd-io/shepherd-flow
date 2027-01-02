"""0.10.0 · #123 —— 调度器层策略行为：误点 / 重叠 / 命名资源锁 / 抖动 / 受控并发。

覆盖 docs/design/scheduling.md「误点策略、重叠、命名资源锁与调度抖动」§八 验收标准：

- 连续错过 3 个槽位的三场景（catch-up 只跑 1 次 + skipped 2；窗口外 0 次 + skipped 3；
  ``skip`` 0 次 + skipped 3）；
- 重叠 ``queue``（默认，推进/日志行为不变）与 ``skip``（记 ``overlap_skip`` 并推进）；
- 锁互斥（定时轮 ``lock_conflict``）、无关任务照常、崩溃过期恢复、``run_once`` 撞锁抛
  :class:`CronResourceLockedError` 且不建 run；
- 抖动确定性（``next_run_at`` = 基准槽 + 偏移，可复算）；
- 受控并发 n=1（串行回归）/ n=2（重叠执行 + 单任务异常隔离 + 租约门禁）；
- 可见性：``list_run_history`` 透出槽位账，skipped 行不伪装成执行成功 / legacy。

不依赖真实网络 / LLM。
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from pathlib import Path

import pytest
import yaml

import shepherd.flow.db as flow_db
from shepherd.cron import policy as P
from shepherd.cron import read_view as RV
from shepherd.cron import resource_locks as RL
from shepherd.cron import scheduler as S
from shepherd.cron import storage as ST

OWNER = "test-owner"
EVERY_5MIN = "*/5 * * * *"
# 年间隔表达式：把 next_run_at 设在 now - 1s 时，下一个槽位远在未来
# ⇒ missed_slots() 恒只看到 1 个到期槽位，不受 tick 跨 5 分钟边界抖动影响。
YEARLY = "0 0 1 1 *"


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


def _make_profile(home, profile_id: str, extra: dict | None = None) -> None:
    pdir = Path(home) / "profiles" / profile_id
    (pdir / "skills").mkdir(parents=True, exist_ok=True)
    cfg: dict = {"model": {"default": f"{profile_id}-model"}}
    if extra:
        cfg.update(extra)
    (pdir / "profile.yaml").write_text(yaml.safe_dump(cfg), encoding="utf-8")
    (pdir / "profile.env").write_text(
        f"{profile_id.upper().replace('-', '_')}_API_KEY=key-for-{profile_id}\n",
        encoding="utf-8",
    )


def _job(job_id: str, command: str = "echo hi", **kw) -> dict:
    params = dict(
        name=f"测试 {job_id}",
        schedule=EVERY_5MIN,
        job_type="script",
        command=command,
        owner=OWNER,
        created_by="cli:tester",
    )
    params.update(kw)
    return S.create_job(job_id=job_id, **params)


def _three_slots_ago() -> str:
    """上一个 5 分钟桶的起点再往回两个槽位 ⇒ 到 now 恰好错过 3 个槽位。"""
    now = datetime.now()
    floor = now.replace(minute=(now.minute // 5) * 5, second=0, microsecond=0)
    due = floor - timedelta(minutes=10)
    return ST._fmt(due)


def _set_next_run(job_id: str, when: str) -> None:
    with S._tx() as conn:
        conn.execute("UPDATE cron_jobs SET next_run_at = ? WHERE id = ?", (when, job_id))


def _set_running(job_id: str, when: str | None = None) -> None:
    """占位成「正在执行」（fresh running_since ⇒ 不会被僵尸清理回收）。"""
    stamp = when or ST._fmt(datetime.now())
    with S._tx() as conn:
        conn.execute("UPDATE cron_jobs SET running_since = ? WHERE id = ?", (stamp, job_id))


def _runtime(query: str, params: tuple = ()) -> list[dict]:
    with S._tx() as conn:
        return [dict(r) for r in conn.execute(query, params).fetchall()]


def _run_log(job_id: str) -> list[dict]:
    return _runtime("SELECT * FROM cron_run_log WHERE job_id = ? ORDER BY id", (job_id,))


def _job_row(job_id: str) -> dict:
    rows = _runtime("SELECT * FROM cron_jobs WHERE id = ?", (job_id,))
    assert rows, f"job vanished: {job_id}"
    return rows[0]


def _is_future(stamp: str) -> bool:
    return datetime.strptime(stamp[:19], "%Y-%m-%d %H:%M:%S") > datetime.now()


# ── 1. 误点三场景 ─────────────────────────────────────────────


class TestMisfireScenarios:

    async def test_catch_up_once_runs_once_and_records_skipped_slots(self):
        _job("misfire-catchup")
        due = _three_slots_ago()
        _set_next_run("misfire-catchup", due)

        result = await S.CronScheduler(owner="host:1").tick()
        assert result["executed"] == 1

        row = _job_row("misfire-catchup")
        assert row["run_count"] == 1
        assert _is_future(row["next_run_at"])

        logs = _run_log("misfire-catchup")
        assert len(logs) == 1
        log = logs[0]
        assert log["status"] == "ok"
        assert log["missed_count"] == 3
        assert log["skipped_count"] == 2
        assert log["skip_reason"] == "misfire_catch_up"
        assert log["scheduled_for"] == due
        assert log["trigger_kind"] == "scheduled"

    async def test_window_exceeded_skips_all_slots(self):
        _job("misfire-window", max_lateness_seconds=60)
        due = _three_slots_ago()
        _set_next_run("misfire-window", due)

        result = await S.CronScheduler(owner="host:1").tick()
        assert result["executed"] == 0

        row = _job_row("misfire-window")
        assert row["run_count"] == 0
        assert row["fail_count"] == 0
        assert _is_future(row["next_run_at"])

        logs = _run_log("misfire-window")
        assert len(logs) == 1
        log = logs[0]
        assert log["status"] == "skipped"
        assert log["missed_count"] == 3
        assert log["skipped_count"] == 3
        assert log["skip_reason"] == "misfire_window_exceeded"
        assert log["scheduled_for"] == due
        assert log["run_id"] is None
        assert log["outcome_version"] == 1
        assert log["artifact_status"] == "not_applicable"
        assert log["delivery_status"] == "not_applicable"
        assert log["error"] == "misfire_window_exceeded"
        # 不建 agent run
        flow_runs = _flow_runs("misfire-window")
        assert flow_runs == []

    async def test_skip_policy_skips_all_slots(self):
        _job("misfire-skip", misfire_policy="skip")
        due = _three_slots_ago()
        _set_next_run("misfire-skip", due)

        result = await S.CronScheduler(owner="host:1").tick()
        assert result["executed"] == 0

        row = _job_row("misfire-skip")
        assert row["run_count"] == 0
        assert _is_future(row["next_run_at"])

        logs = _run_log("misfire-skip")
        assert len(logs) == 1
        assert logs[0]["status"] == "skipped"
        assert logs[0]["missed_count"] == 3
        assert logs[0]["skipped_count"] == 3
        assert logs[0]["skip_reason"] == "misfire_skip"
        assert logs[0]["run_id"] is None

    async def test_in_window_catch_up_runs_once(self):
        _job("misfire-inwindow", max_lateness_seconds=7200)
        due = _three_slots_ago()
        _set_next_run("misfire-inwindow", due)

        result = await S.CronScheduler(owner="host:1").tick()
        assert result["executed"] == 1
        log = _run_log("misfire-inwindow")[0]
        assert log["status"] == "ok"
        assert log["missed_count"] == 3 and log["skipped_count"] == 2
        assert log["skip_reason"] == "misfire_catch_up"

    async def test_skip_policy_runs_on_normal_due_tick(self):
        """`misfire_policy=skip` 的任务在**正常到期** tick 照常执行一次（修复前恒被跳过）。"""
        _job("misfire-skip-ontime", misfire_policy="skip")
        now = datetime.now()
        floor = now.replace(minute=(now.minute // 5) * 5, second=0, microsecond=0)
        due = ST._fmt(floor)  # 当前 5 分钟桶起点 ⇒ 只有一个到期槽位（missed_count=1）
        _set_next_run("misfire-skip-ontime", due)

        result = await S.CronScheduler(owner="host:1").tick()
        assert result["executed"] == 1

        row = _job_row("misfire-skip-ontime")
        assert row["run_count"] == 1
        assert _is_future(row["next_run_at"])

        logs = _run_log("misfire-skip-ontime")
        assert len(logs) == 1
        log = logs[0]
        assert log["status"] == "ok"
        assert log["missed_count"] == 1
        assert log["skipped_count"] == 0
        assert log["skip_reason"] is None
        assert log["scheduled_for"] == due
        assert log["run_id"] is not None

    async def test_skipped_tick_does_not_repeat_next_tick(self):
        """跳过必须推进下一槽 —— 否则每个 tick 都重复跳过刷屏。"""
        _job("misfire-noloop", misfire_policy="skip")
        _set_next_run("misfire-noloop", _three_slots_ago())

        sched = S.CronScheduler(owner="host:1")
        await sched.tick()
        assert len(_run_log("misfire-noloop")) == 1
        await sched.tick()
        assert len(_run_log("misfire-noloop")) == 1

    async def test_normal_tick_records_single_slot_accounting(self):
        """默认（未配置任何策略字段）的普通轮：1 / 0 / None / 原槽位。"""
        _job("normal", schedule=YEARLY)
        due = ST._fmt(datetime.now() - timedelta(seconds=1))
        _set_next_run("normal", due)

        assert (await S.CronScheduler(owner="host:1").tick())["executed"] == 1
        log = _run_log("normal")[0]
        assert log["status"] == "ok"
        assert log["missed_count"] == 1
        assert log["skipped_count"] == 0
        assert log["skip_reason"] is None
        assert log["scheduled_for"] == due


# ── 2. 重叠策略 ───────────────────────────────────────────────


class TestOverlapPolicy:

    async def test_queue_is_default_and_keeps_next_run_due(self):
        _job("overlap-queue")
        due = ST._fmt(datetime.now() - timedelta(seconds=1))
        _set_next_run("overlap-queue", due)
        _set_running("overlap-queue")

        result = await S.CronScheduler(owner="host:1").tick()
        assert result["executed"] == 0
        row = _job_row("overlap-queue")
        assert row["next_run_at"] == due, "queue = 下个 tick 再试（不推进）"
        assert row["run_count"] == 0
        assert _run_log("overlap-queue") == []

    async def test_skip_advances_and_records_overlap_skip(self):
        _job("overlap-skip", overlap_policy="skip", schedule=YEARLY)
        due = ST._fmt(datetime.now() - timedelta(seconds=1))
        _set_next_run("overlap-skip", due)
        _set_running("overlap-skip")

        result = await S.CronScheduler(owner="host:1").tick()
        assert result["executed"] == 0
        row = _job_row("overlap-skip")
        assert row["next_run_at"] != due and _is_future(row["next_run_at"])
        assert row["run_count"] == 0 and row["fail_count"] == 0
        assert row["running_since"] is not None  # 别人的占位不动

        logs = _run_log("overlap-skip")
        assert len(logs) == 1
        log = logs[0]
        assert log["status"] == "skipped"
        assert log["skip_reason"] == "overlap_skip"
        assert log["missed_count"] == 1
        assert log["skipped_count"] == 1
        assert log["scheduled_for"] == due
        assert log["run_id"] is None

    async def test_overlap_skip_does_not_touch_quota(self):
        _job("overlap-quota", overlap_policy="skip", max_runs=3)
        _set_next_run("overlap-quota", ST._fmt(datetime.now() - timedelta(seconds=1)))
        _set_running("overlap-quota")
        before = _job_row("overlap-quota")

        await S.CronScheduler(owner="host:1").tick()
        after = _job_row("overlap-quota")
        assert after["run_count"] == before["run_count"]
        assert after["fail_count"] == before["fail_count"]
        assert after["status"] == "active"


# ── 3. 命名资源锁 ─────────────────────────────────────────────


class TestResourceLocksInScheduler:

    async def test_lock_conflict_skips_and_advances(self):
        _job("lock-a", resource_locks="gpu", schedule=YEARLY)
        due = ST._fmt(datetime.now() - timedelta(seconds=1))
        _set_next_run("lock-a", due)
        RL.acquire("other-job", ["gpu"], "lock:other:1", 300)

        result = await S.CronScheduler(owner="host:1").tick()
        assert result["executed"] == 0

        row = _job_row("lock-a")
        assert row["running_since"] is None, "撞锁必须释放本次占位"
        assert row["run_count"] == 0
        assert _is_future(row["next_run_at"])

        logs = _run_log("lock-a")
        assert len(logs) == 1
        log = logs[0]
        assert log["status"] == "skipped"
        assert log["skip_reason"] == "lock_conflict"
        assert log["skipped_count"] == 1
        assert log["missed_count"] == 1
        assert log["scheduled_for"] == due
        assert log["run_id"] is None
        assert _flow_runs("lock-a") == []

    async def test_lock_conflict_in_catch_up_records_all_missed_slots(self):
        """catch-up（已错过 3 槽）撞锁 ⇒ 槽位账 ``missed_count=3 / skipped_count=3``。

        本轮被拒绝的是整轮到期，``skipped_count`` 必须等于 ``missed_count``（不是固定 1）；
        普通轮 ``missed_count=1`` 仍记 ``1 / 1``。
        """
        _job("lock-catchup", resource_locks="gpu")
        due = _three_slots_ago()
        _set_next_run("lock-catchup", due)
        RL.acquire("other-job", ["gpu"], "lock:other:1", 300)

        result = await S.CronScheduler(owner="host:1").tick()
        assert result["executed"] == 0

        row = _job_row("lock-catchup")
        assert row["running_since"] is None
        assert row["run_count"] == 0
        assert _is_future(row["next_run_at"])

        logs = _run_log("lock-catchup")
        assert len(logs) == 1
        log = logs[0]
        assert log["status"] == "skipped"
        assert log["skip_reason"] == "lock_conflict"
        assert log["missed_count"] == 3
        assert log["skipped_count"] == 3
        assert log["scheduled_for"] == due
        assert log["run_id"] is None
        assert _flow_runs("lock-catchup") == []

    async def test_unrelated_job_still_runs_while_lock_held(self):
        _job("lock-held", resource_locks="gpu")
        _job("lock-free")
        _set_next_run("lock-held", ST._fmt(datetime.now() - timedelta(seconds=1)))
        _set_next_run("lock-free", ST._fmt(datetime.now() - timedelta(seconds=1)))
        RL.acquire("other-job", ["gpu"], "lock:other:1", 300)

        result = await S.CronScheduler(owner="host:1").tick()
        assert result["due"] == 2
        assert result["executed"] == 1
        assert _job_row("lock-free")["run_count"] == 1
        assert _job_row("lock-held")["run_count"] == 0

    async def test_lock_acquired_and_released_around_execution(self):
        """正常执行后锁不残留（finally 释放）；run 绑定在锁行上可查。"""
        _job("lock-ok", resource_locks=["gpu", "db"])
        _set_next_run("lock-ok", ST._fmt(datetime.now() - timedelta(seconds=1)))

        result = await S.CronScheduler(owner="host:1").tick()
        assert result["executed"] == 1
        assert RL.active_for_job("lock-ok") == []
        assert RL.active_for(now=1.0e9, names=["gpu"]) == []

    async def test_expired_lock_of_crashed_holder_is_recoverable(self):
        """持有者崩溃（expires_at 过去）⇒ 另一任务可正常获取并执行。"""
        _job("lock-recover", resource_locks="gpu")
        _set_next_run("lock-recover", ST._fmt(datetime.now() - timedelta(seconds=1)))
        RL.acquire("crashed-job", ["gpu"], "lock:crashed:1", 1, now=1_000_000.0)

        result = await S.CronScheduler(owner="host:1").tick()
        assert result["executed"] == 1
        assert _job_row("lock-recover")["run_count"] == 1
        assert _run_log("lock-recover")[0]["status"] == "ok"

    async def test_tick_cleans_up_expired_locks(self):
        RL.acquire("crashed-job", ["gpu"], "lock:crashed:1", 1, now=1_000_000.0)
        await S.CronScheduler(owner="host:1").tick()
        assert _runtime("SELECT * FROM cron_resource_locks") == []

    async def test_run_once_on_locked_job_raises_and_leaves_no_run(self):
        _job("manual-locked", resource_locks="gpu")
        RL.acquire("other-job", ["gpu"], "lock:other:1", 300)

        with pytest.raises(S.CronResourceLockedError) as exc:
            await S.CronScheduler(owner="host:1").run_job_once("manual-locked")
        assert [c["name"] for c in exc.value.conflicts] == ["gpu"]

        row = _job_row("manual-locked")
        assert row["running_since"] is None
        assert row["run_count"] == 0
        assert _run_log("manual-locked") == []
        assert _flow_runs("manual-locked") == []

    async def test_run_once_on_free_job_takes_and_releases_lock(self):
        _job("manual-free", resource_locks="gpu")
        result = await S.CronScheduler(owner="host:1").run_job_once("manual-free")
        assert result["status"] == "ok"
        assert RL.active_for_job("manual-free") == []
        log = _run_log("manual-free")[0]
        assert log["trigger_kind"] == "manual"
        assert log["missed_count"] == 0 and log["skipped_count"] == 0


# ── 4. 抖动确定性 ─────────────────────────────────────────────


class TestJitterDeterminism:

    async def test_zero_jitter_matches_legacy_next_run(self):
        job = _job("jit-zero")
        assert job["max_jitter_seconds"] == 0
        assert job["next_run_jitter_seconds"] == 0

        # next_run_at 必须落在 5 分钟桶的整数刻上（compute_next_run 的严格形态）
        nxt = datetime.strptime(job["next_run_at"], "%Y-%m-%d %H:%M:%S")
        assert nxt.minute % 5 == 0 and nxt.second == 0

    async def test_jitter_is_applied_and_recorded(self):
        job = _job("jit-on", max_jitter_seconds=45)
        jitter = job["next_run_jitter_seconds"]
        assert 0 <= jitter <= 45
        nxt = datetime.strptime(job["next_run_at"], "%Y-%m-%d %H:%M:%S")
        baseline = nxt - timedelta(seconds=jitter)
        # 基准槽仍是表达式算出来的整数刻（偏移只加在基准之后）
        assert baseline.minute % 5 == 0 and baseline.second == 0
        # 可复算：同一 job / 同基准槽 → 同一个偏移
        assert P.jitter_offset("jit-on", ST._fmt(baseline), 45) == jitter

    async def test_jitter_recomputed_on_reschedule(self):
        _job("jit-run", max_jitter_seconds=30)
        _set_next_run("jit-run", ST._fmt(datetime.now() - timedelta(seconds=1)))

        assert (await S.CronScheduler(owner="host:1").tick())["executed"] == 1
        row = _job_row("jit-run")
        assert 0 <= row["next_run_jitter_seconds"] <= 30
        nxt = datetime.strptime(row["next_run_at"], "%Y-%m-%d %H:%M:%S")
        assert (nxt - timedelta(seconds=row["next_run_jitter_seconds"])).minute % 5 == 0

    async def test_skip_advance_also_lands_in_future_with_jitter(self):
        _job("jit-skip", misfire_policy="skip", max_jitter_seconds=30)
        _set_next_run("jit-skip", _three_slots_ago())

        await S.CronScheduler(owner="host:1").tick()
        row = _job_row("jit-skip")
        assert _is_future(row["next_run_at"])
        assert 0 <= row["next_run_jitter_seconds"] <= 30


# ── 5. 受控并发 ───────────────────────────────────────────────


class TestControlledConcurrency:

    @pytest.fixture
    def two_due_jobs(self):
        _job("conc-a", command="echo a")
        _job("conc-b", command="echo b")
        for jid in ("conc-a", "conc-b"):
            _set_next_run(jid, ST._fmt(datetime.now() - timedelta(seconds=1)))
        return ["conc-a", "conc-b"]

    async def test_default_serial_order_and_no_overlap(self, two_due_jobs, monkeypatch):
        events: list[tuple[str, str]] = []

        async def fake(job, now):
            events.append((job["id"], "start"))
            await asyncio.sleep(0.02)
            events.append((job["id"], "end"))
            return "ok"

        sched = S.CronScheduler(owner="host:1")
        monkeypatch.setattr(sched, "_execute_due_job", fake)
        executed, due = await sched._execute_due_jobs()
        assert (executed, due) == (2, 2)
        assert events == [
            ("conc-a", "start"), ("conc-a", "end"),
            ("conc-b", "start"), ("conc-b", "end"),
        ], "默认 1 = 串行循环（顺序与历史一致）"

    async def test_concurrent_limit_two_overlaps_jobs(self, two_due_jobs, monkeypatch):
        events: list[tuple[str, str]] = []
        active = {"now": 0, "max": 0}

        async def fake(job, now):
            events.append((job["id"], "start"))
            active["now"] += 1
            active["max"] = max(active["max"], active["now"])
            await asyncio.sleep(0.05)
            active["now"] -= 1
            events.append((job["id"], "end"))
            return "ok"

        sched = S.CronScheduler(owner="host:1")
        monkeypatch.setattr(sched, "_max_concurrent_runs", lambda: 2)
        monkeypatch.setattr(sched, "_execute_due_job", fake)
        executed, due = await sched._execute_due_jobs()
        assert (executed, due) == (2, 2)
        assert active["max"] == 2, "两个无锁任务确实重叠执行"
        starts = [e for e in events if e[1] == "start"]
        ends = [e for e in events if e[1] == "end"]
        assert len(starts) == 2 and len(ends) == 2
        assert events.index(starts[1]) < events.index(ends[0]), "第二个开始早于第一个结束"

    async def test_concurrent_error_isolation(self, two_due_jobs, monkeypatch):
        calls: list[str] = []

        async def fake(job, now):
            calls.append(job["id"])
            if job["id"] == "conc-a":
                raise RuntimeError("boom")
            return "ok"

        sched = S.CronScheduler(owner="host:1")
        monkeypatch.setattr(sched, "_max_concurrent_runs", lambda: 2)
        monkeypatch.setattr(sched, "_execute_due_job", fake)
        executed, due = await sched._execute_due_jobs()
        assert due == 2
        assert executed == 1, "失败的任务计 skipped，不拖垮同批其余任务"
        assert set(calls) == {"conc-a", "conc-b"}

    async def test_concurrent_lease_gate_skips_when_lease_lost(self, two_due_jobs, monkeypatch):
        calls: list[str] = []

        async def fake(job, now):
            calls.append(job["id"])
            return "ok"

        sched = S.CronScheduler(owner="host:1")
        monkeypatch.setattr(sched, "_max_concurrent_runs", lambda: 2)
        monkeypatch.setattr(sched, "_execute_due_job", fake)
        monkeypatch.setattr(sched.lease, "acquire", lambda: False)

        executed, due = await sched._execute_due_jobs()
        assert (executed, due) == (0, 2)
        assert calls == [], "失去租约 ⇒ 不占位、不执行"

    async def test_keepalive_interval_matches_lease_ttl(self):
        sched = S.CronScheduler(owner="host:1")
        assert sched._lease_keepalive_interval() == max(30.0, float(sched.lease.ttl_seconds) / 3.0)

    def test_config_key_reads_profile_value_and_clamps(self, tmp_path, monkeypatch):
        """``tools.cron.max_concurrent_runs``：默认 1；1..16；越界 / 非法回退 1。"""
        # 夹具的 profile.yaml 没有该键 ⇒ 默认 1
        assert S.CronScheduler(owner="host:1", profile=OWNER)._max_concurrent_runs() == 1

        monkeypatch.setenv("SHEPHERD_HOME", str(tmp_path / "cfg-home"))
        _make_profile(
            tmp_path / "cfg-home",
            OWNER,
            extra={"tools": {"cron": {"max_concurrent_runs": 4}}},
        )
        assert S.CronScheduler(owner="host:1", profile=OWNER)._max_concurrent_runs() == 4

        _make_profile(
            tmp_path / "cfg-home",
            OWNER,
            extra={"tools": {"cron": {"max_concurrent_runs": 99}}},
        )
        assert S.CronScheduler(owner="host:1", profile=OWNER)._max_concurrent_runs() == 1

        _make_profile(
            tmp_path / "cfg-home",
            OWNER,
            extra={"tools": {"cron": {"max_concurrent_runs": "lots"}}},
        )
        assert S.CronScheduler(owner="host:1")._max_concurrent_runs() == 1


# ── 6. 可见性：list_run_history ───────────────────────────────


class TestRunHistoryVisibility:

    async def test_skipped_row_is_not_legacy_and_exposes_slot_accounting(self):
        _job("hist-skip", misfire_policy="skip")
        due = _three_slots_ago()
        _set_next_run("hist-skip", due)
        await S.CronScheduler(owner="host:1").tick()

        out = RV.list_run_history(OWNER, job_id="hist-skip")
        assert out["items"], "跳过必须出现在运行历史里"
        item = out["items"][0]
        assert item["effective_status"] == "skipped"
        assert item["status_source"] == "log"
        assert item["missed_count"] == 3
        assert item["skipped_count"] == 3
        assert item["skip_reason"] == "misfire_skip"
        assert item["scheduled_for"] == due
        assert item["legacy"] is False
        assert item["run_state"] == "none"
        assert item["artifact_status"] == "not_applicable"
        assert item["delivery_status"] == "not_applicable"
        assert item["run_id"] is None

    async def test_catch_up_row_exposes_slot_accounting(self):
        _job("hist-catchup")
        due = _three_slots_ago()
        _set_next_run("hist-catchup", due)
        await S.CronScheduler(owner="host:1").tick()

        item = RV.list_run_history(OWNER, job_id="hist-catchup")["items"][0]
        assert item["effective_status"] == "succeeded"  # run 状态为权威
        assert item["run_state"] == "linked"
        assert item["missed_count"] == 3
        assert item["skipped_count"] == 2
        assert item["skip_reason"] == "misfire_catch_up"
        assert item["scheduled_for"] == due
        assert item["legacy"] is False

    async def test_normal_row_exposes_single_slot(self):
        _job("hist-normal", schedule=YEARLY)
        _set_next_run("hist-normal", ST._fmt(datetime.now() - timedelta(seconds=1)))
        await S.CronScheduler(owner="host:1").tick()

        item = RV.list_run_history(OWNER, job_id="hist-normal")["items"][0]
        assert item["missed_count"] == 1
        assert item["skipped_count"] == 0
        assert item["skip_reason"] is None


# ── helpers ───────────────────────────────────────────────────


def _flow_runs(job_id: str) -> list[dict]:
    import os
    import sqlite3

    conn = sqlite3.connect(os.environ["SHEPHERD_FLOW_DB_PATH"])
    conn.row_factory = sqlite3.Row
    try:
        return [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM agent_runs WHERE source_job_id = ? ORDER BY created_at_ms",
                (job_id,),
            ).fetchall()
        ]
    finally:
        conn.close()
