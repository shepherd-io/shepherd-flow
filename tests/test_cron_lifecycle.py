"""Cron 生命周期行为测试 — 租约排他 / 控制态与运行态分离 / 崩溃恢复 / 执行体 / CLI。

覆盖 docs/design/scheduling.md：
- §六 调度器（进程内、多实例数据库租约排他）
- §七 任务生命周期（控制态与运行态分离、僵尸占位清理、连续失败自动暂停）
- §九 任务的定义与操作（命令行 create/list/enable/disable/remove/run-once、表达式校验）
- §二 2.1（一）纯脚本执行体

与 test_kanban.py 中 CronScheduler 的「存在性」测试互补：本文件测**行为**。

Design: docs/design/scheduling.md
"""

from __future__ import annotations

import asyncio
import os
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from shepherd.cron import scheduler as S
from shepherd.migration_runner import MigrationRunner

TS = "%Y-%m-%d %H:%M:%S"
FRAMEWORK_ROOT = Path(S.__file__).resolve().parents[3]

# 默认归属智能体（§三：所有任务含纯脚本都必须绑定归属）
TEST_OWNER = "test-owner"


# ── fixtures ──────────────────────────────────────────────────

@pytest.fixture(autouse=True)
def _isolated_dbs(monkeypatch, tmp_path):
    """每例一个独立的 runtime.db / memory.db —— 绝不碰生产数据。

    同时造一个归属智能体 profile（§三 3.1：所有任务含纯脚本都必须绑定归属）：
    LLM/凭据/技能都从该 profile 目录解析，脚本执行环境也按它重建。
    """
    runtime = tmp_path / "runtime.db"
    memory = tmp_path / "memory.db"
    monkeypatch.setenv("SHEPHERD_HOME", str(tmp_path))
    monkeypatch.setenv("SHEPHERD_RUNTIME_DB_PATH", str(runtime))
    monkeypatch.setenv("SHEPHERD_DB_PATH", str(memory))
    monkeypatch.setenv("SHEPHERD_PROFILE", TEST_OWNER)
    _make_profile(tmp_path, TEST_OWNER)
    # memory.db 走版本化迁移（生产 memory.db 同构，backup / curator 才有意义）
    MigrationRunner(
        db_path=str(memory),
        migrations_dir=str(FRAMEWORK_ROOT / "src" / "shepherd" / "migrations"),
    ).run_all()
    # runtime.db：网关启动时自建的表（生产同构）—— cleanup 依赖 sessions
    conn = sqlite3.connect(str(runtime))
    conn.execute(
        """CREATE TABLE IF NOT EXISTS sessions (
               id TEXT PRIMARY KEY,
               profile_id TEXT NOT NULL,
               user_id TEXT,
               platform TEXT DEFAULT 'feishu',
               mode TEXT DEFAULT 'daily',
               title TEXT,
               message_count INTEGER DEFAULT 0,
               token_count INTEGER DEFAULT 0,
               compression_count INTEGER DEFAULT 0,
               created_at TEXT DEFAULT (datetime('now', 'localtime')),
               updated_at TEXT DEFAULT (datetime('now', 'localtime')),
               ended_at TEXT
           )"""
    )
    conn.commit()
    conn.close()
    S.ensure_schema()
    return {"runtime": runtime, "memory": memory}


def _make_profile(home, profile_id: str, *, chat_id: str = "", model: str = "") -> None:
    """在 ``<home>/profiles/<id>/`` 造一个可被归属解析加载的 profile。"""
    import yaml

    pdir = Path(home) / "profiles" / profile_id
    (pdir / "skills").mkdir(parents=True, exist_ok=True)
    cfg = {"deployment": {}, "model": {"default": model or f"{profile_id}-model"}}
    if chat_id:
        cfg["deployment"]["home_channel"] = {"feishu_chat_id": chat_id}
    (pdir / "profile.yaml").write_text(yaml.safe_dump(cfg), encoding="utf-8")
    (pdir / "profile.env").write_text(
        f"{profile_id.upper().replace('-', '_')}_API_KEY=key-for-{profile_id}\n",
        encoding="utf-8",
    )


def _fmt(dt: datetime) -> str:
    return dt.strftime(TS)


def _set_due(job_id: str, when: str = "2020-01-01 00:00:00") -> None:
    """把任务的 next_run_at 拨到过去（制造「已到期」）。"""
    with S._tx() as conn:
        conn.execute("UPDATE cron_jobs SET next_run_at = ? WHERE id = ?", (when, job_id))


def _script_job(job_id: str = "t-script", command: str = "echo hi", **kw) -> dict:
    return S.create_job(
        job_id=job_id, name=f"测试 {job_id}", schedule="* * * * *",
        job_type="script", command=command, **kw,
    )


def _run_log(job_id: str) -> list[dict]:
    with S._tx() as conn:
        rows = conn.execute(
            "SELECT * FROM cron_run_log WHERE job_id = ? ORDER BY id", (job_id,)
        ).fetchall()
    return [dict(r) for r in rows]


def _cli(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-m", "shepherd.cli", "cron", *args],
        capture_output=True, text=True, cwd=str(FRAMEWORK_ROOT),
    )


# ── §六 租约排他 ──────────────────────────────────────────────

class TestLeaseExclusion:

    async def test_two_instances_only_one_executes_due_job(self):
        """两个实例同时跑 → 同一 job 只执行一次（未持租约者不查询不执行）。"""
        _script_job("excl")
        _set_due("excl")

        s1 = S.CronScheduler(check_interval=1, owner="host:1")
        s2 = S.CronScheduler(check_interval=1, owner="host:2")

        r1 = await s1.tick()
        r2 = await s2.tick()

        assert r1["lease"] is True and r1["executed"] == 1
        assert r2["lease"] is False and r2["executed"] == 0 and r2["due"] == 0

        with S._tx() as conn:
            owner = conn.execute("SELECT owner FROM cron_lease").fetchone()["owner"]
        assert owner == "host:1"
        assert len(_run_log("excl")) == 1

    async def test_lease_takeover_after_expiry(self):
        """持有者崩溃（租约过期）→ 其他实例接管并继续调度。"""
        _script_job("takeover")
        _set_due("takeover")

        s1 = S.CronScheduler(check_interval=1, owner="host:1")
        s2 = S.CronScheduler(check_interval=1, owner="host:2")
        assert (await s1.tick())["lease"] is True

        # 模拟持有者进程消失：租约到期 + 又有一个任务到期
        with S._tx() as conn:
            conn.execute("UPDATE cron_lease SET expires_at = ?", (time.time() - 10,))
        _set_due("takeover")

        r2 = await s2.tick()
        assert r2["lease"] is True and r2["executed"] == 1
        with S._tx() as conn:
            owner = conn.execute("SELECT owner FROM cron_lease").fetchone()["owner"]
        assert owner == "host:2"

    async def test_job_claim_is_atomic(self):
        """同一 job 同时被派发两次 → 原子占位只放行一次（未完成前不重复执行）。"""
        _script_job("claim")
        _set_due("claim")
        ts = _fmt(datetime.now())
        sched = S.CronScheduler(check_interval=1, owner="host:1")

        assert sched._claim_job("claim", ts) is True
        assert sched._claim_job("claim", ts) is False      # 占位已被拿住
        # 释放占位（模拟另一实例执行结束）
        with S._tx() as conn:
            conn.execute("UPDATE cron_jobs SET running_since = NULL WHERE id = 'claim'")

        job = S.get_job("claim")
        first, second = await asyncio.gather(
            sched._execute_job(job, datetime.now()),
            sched._execute_job(job, datetime.now()),
        )
        assert sorted([first, second]) == ["ok", "skipped"]
        assert len(_run_log("claim")) == 1

    async def test_run_once_rejects_while_running(self):
        """执行中（运行态占位存在）→ run-once 明确拒绝，不并发执行。"""
        _script_job("once")
        now = _fmt(datetime.now())
        with S._tx() as conn:
            conn.execute("UPDATE cron_jobs SET running_since = ? WHERE id = 'once'", (now,))

        with pytest.raises(S.CronError):
            await S.CronScheduler().run_job_once("once")

    async def test_run_once_works_for_disabled_job(self):
        """手动 run-once 不受控制态限制（disabled 也能看一次结果）。"""
        _script_job("disabled-once", command="echo manual")
        S.set_job_status("disabled-once", "disabled")

        result = await S.CronScheduler().run_job_once("disabled-once")
        assert result["status"] == "ok"
        assert S.get_job("disabled-once")["status"] == "disabled"

    async def test_run_once_unknown_job_raises(self):
        with pytest.raises(S.CronError):
            await S.CronScheduler().run_job_once("no-such-job")


# ── §七 种子与 next_run_at ───────────────────────────────────

class TestSeedAndNextRun:

    def test_next_run_is_future_and_matches_expression(self):
        """3 条系统任务的 next_run_at 是未来时间且与表达式匹配。"""
        S.CronScheduler()._seed_system_jobs()
        now = datetime.now()
        jobs = [j for j in S.list_jobs() if j["id"].startswith("sys-")]
        assert len(jobs) == 3
        for job in jobs:
            assert S.compute_next_run(job["schedule"], now) == job["next_run_at"]
            assert datetime.strptime(job["next_run_at"], TS) > now

    def test_seed_is_idempotent(self):
        S.CronScheduler()._seed_system_jobs()
        S.CronScheduler()._seed_system_jobs()
        assert len([j for j in S.list_jobs() if j["id"].startswith("sys-")]) == 3

    def test_seed_repairs_null_next_run(self):
        """next_run_at 为 NULL（从未排期）→ 种子补齐未来时间。"""
        S.CronScheduler()._seed_system_jobs()
        with S._tx() as conn:
            conn.execute("UPDATE cron_jobs SET next_run_at = NULL WHERE id = 'sys-backup'")
        S.CronScheduler()._seed_system_jobs()
        assert S.get_job("sys-backup")["next_run_at"] > _fmt(datetime.now())

    async def test_overdue_job_catches_up_exactly_once(self):
        """长时间停机后逾期任务「只补跑一次」，随后 next_run_at 回到未来。"""
        _script_job("overdue")
        _set_due("overdue", "2026-08-17 02:00:00")
        sched = S.CronScheduler(check_interval=1, owner="host:1")

        r1 = await sched.tick()
        assert r1["executed"] == 1
        job = S.get_job("overdue")
        assert job["run_count"] == 1
        assert datetime.strptime(job["next_run_at"], TS) > datetime.now()

        r2 = await sched.tick()          # 下一个周期不应再补跑
        assert r2["executed"] == 0
        assert S.get_job("overdue")["run_count"] == 1

    def test_create_rejects_invalid_expression_without_insert(self):
        with pytest.raises(S.CronError):
            S.create_job(job_id="bad-expr", name="坏表达式", schedule="not a cron",
                         job_type="script", command="echo x")
        assert S.get_job("bad-expr") is None

    def test_create_requires_command_for_script(self):
        with pytest.raises(S.CronError):
            S.create_job(job_id="nocmd", name="缺命令", schedule="* * * * *", job_type="script")

    def test_create_rejects_unknown_type_and_duplicate_id(self):
        with pytest.raises(S.CronError):
            S.create_job(job_id="t", name="t", schedule="* * * * *", job_type="nonsense")
        _script_job("dup")
        with pytest.raises(S.CronError):
            _script_job("dup")


# ── §七 控制态与运行态分离 ───────────────────────────────────

class TestLifecycleStates:

    async def test_running_state_is_separate_from_control_state(self):
        """执行中的任务控制态仍是 active（运行态记在 running_since）。"""
        _script_job("sep")
        _set_due("sep")
        job = S.get_job("sep")
        sched = S.CronScheduler(check_interval=1, owner="host:1")

        assert sched._claim_job("sep", _fmt(datetime.now())) is True
        mid = S.get_job("sep")
        assert mid["status"] == "active"        # 控制态未变
        assert mid["running_since"] is not None  # 运行态占位
        assert (await sched._execute_job(job, datetime.now())) == "skipped"

    async def test_crash_recovery_reclaims_stale_running_marker(self):
        """执行中被 kill：重启后僵尸占位被清理，任务仍能被调度（不卡 running）。"""
        _script_job("crash")
        _set_due("crash")
        stale = _fmt(datetime.now() - timedelta(hours=2))
        with S._tx() as conn:
            conn.execute(
                "UPDATE cron_jobs SET running_since = ?, last_run_at = ? WHERE id = 'crash'",
                (stale, stale),
            )

        sched = S.CronScheduler(check_interval=1, owner="host:1", stale_running_timeout=60)
        r = await sched.tick()

        assert r["zombies"] == 1 and r["executed"] == 1
        job = S.get_job("crash")
        assert job["running_since"] is None
        assert job["status"] == "active"
        assert job["run_count"] == 1

    async def test_fresh_running_marker_is_not_reclaimed(self):
        """未超时的占位不清理（避免把正在跑的任务重复派发）。"""
        _script_job("fresh")
        _set_due("fresh")
        with S._tx() as conn:
            conn.execute(
                "UPDATE cron_jobs SET running_since = ? WHERE id = 'fresh'",
                (_fmt(datetime.now()),),
            )
        sched = S.CronScheduler(check_interval=1, owner="host:1")
        r = await sched.tick()
        assert r["zombies"] == 0 and r["executed"] == 0

    async def test_consecutive_failures_suspend_job(self):
        """连续失败达阈值 → 自动暂停，不再每周期重试（并升级给人，见 test_cron_delegation）。"""
        _script_job("failing", command="exit 1")
        sched = S.CronScheduler(check_interval=1, owner="host:1", max_consecutive_failures=3)

        for _ in range(3):
            _set_due("failing")
            await sched.tick()

        job = S.get_job("failing")
        assert job["status"] == "suspended"
        assert job["fail_count"] == 3
        assert job["last_error"]
        logs = _run_log("failing")
        assert len(logs) == 3 and all(r["status"] == "error" for r in logs)

        _set_due("failing")
        assert (await sched.tick())["executed"] == 0      # 暂停后不再自动执行
        assert len(_run_log("failing")) == 3

    async def test_success_resets_failure_count(self):
        """成功一次 → 失败计数清零（成功即恢复自主重试资格）。"""
        _script_job("flaky", command="echo ok")
        sched = S.CronScheduler(check_interval=1, owner="host:1")
        with S._tx() as conn:
            conn.execute("UPDATE cron_jobs SET fail_count = 2 WHERE id = 'flaky'")
        _set_due("flaky")
        await sched.tick()
        assert S.get_job("flaky")["fail_count"] == 0

    async def test_max_runs_disables_job(self):
        _script_job("capped", max_runs=1)
        _set_due("capped")
        sched = S.CronScheduler(check_interval=1, owner="host:1")
        await sched.tick()
        assert S.get_job("capped")["status"] == "disabled"

    def test_enable_recomputes_next_run_and_clears_failures(self):
        _script_job("ctl")
        with S._tx() as conn:
            conn.execute(
                "UPDATE cron_jobs SET next_run_at='2020-01-01 00:00:00', fail_count=2 WHERE id='ctl'"
            )
        S.set_job_status("ctl", "disabled")
        assert S.set_job_status("ctl", "active") is True
        job = S.get_job("ctl")
        assert job["fail_count"] == 0
        assert datetime.strptime(job["next_run_at"], TS) > datetime.now()

    def test_profile_lifecycle_hooks_use_suspended(self):
        """归属智能体停用 → 名下任务进入 suspended（不是历史写法 paused）。"""
        _script_job("owned", owner="agent-x", created_by="cli:tester")
        sched = S.CronScheduler()
        sched.on_profile_suspended("agent-x")
        assert S.get_job("owned")["status"] == "suspended"
        sched.on_profile_activated("agent-x")
        assert S.get_job("owned")["status"] == "active"
        sched.on_profile_archived("agent-x")
        assert S.get_job("owned")["status"] == "disabled"


# ── §二 2.1（一）执行体 ──────────────────────────────────────

class TestExecutors:

    async def test_script_job_success(self):
        _script_job("ok", command="echo hello")
        _set_due("ok")
        assert (await S.CronScheduler(owner="host:1").tick())["executed"] == 1
        log = _run_log("ok")[0]
        assert log["status"] == "ok"
        assert "hello" in log["output"]
        assert log["duration_ms"] is not None and log["completed_at"]

    async def test_script_failure_is_explicit(self):
        """脚本非 0 退出 → 明确失败，不记 success。"""
        _script_job("fail", command="echo boom >&2; exit 3")
        _set_due("fail")
        await S.CronScheduler(owner="host:1").tick()
        log = _run_log("fail")[0]
        assert log["status"] == "error"
        assert "exit_code=3" in (log["error"] or "")
        assert S.get_job("fail")["fail_count"] == 1

    async def test_script_timeout_is_explicit_error(self):
        _script_job("slow", command="sleep 5", timeout_seconds=1)
        _set_due("slow")
        await S.CronScheduler(owner="host:1").tick()
        assert _run_log("slow")[0]["status"] == "error"
        assert "timeout" in (_run_log("slow")[0]["error"] or "").lower()

    async def test_missing_command_is_error(self):
        _script_job("empty")
        with S._tx() as conn:
            conn.execute("UPDATE cron_jobs SET command = NULL WHERE id = 'empty'")
        result = await S.CronScheduler()._run_declared(S.get_job("empty"))
        assert result["status"] == "error"

    async def test_agent_participation_invokes_agent_segment(self):
        """agent 参与程度 → 交给智能体接管环节（归属环境，隔离实例）。

        真实 LLM 路径由 test_cron_delegation.py 覆盖（注入 runner 断言归属环境）；
        这里注入一个会失败的 runner，验证链路走到智能体段且失败明确记 error。
        """
        S.create_job(
            job_id="agent-job", name="智能体任务", schedule="* * * * *",
            job_type="agent", prompt="做点事", agent_segment="全流程",
            owner=TEST_OWNER,
        )
        seen: dict = {}

        async def _boom(job, handoff=None):
            seen["job"] = job["id"]
            raise RuntimeError("runner exploded")

        _set_due("agent-job")
        await S.CronScheduler(owner="host:1", agent_runner=_boom).tick()
        log = _run_log("agent-job")[0]
        assert seen["job"] == "agent-job"
        assert log["status"] == "error"
        assert "runner exploded" in (log["error"] or "")

    async def test_unknown_job_type_is_error(self):
        S.create_job(job_id="weird", name="怪类型", schedule="* * * * *", job_type="script",
                     command="echo x")
        with S._tx() as conn:
            conn.execute("UPDATE cron_jobs SET job_type = 'mystery' WHERE id = 'weird'")
        result = await S.CronScheduler()._run_declared(S.get_job("weird"))
        assert result["status"] == "error"
        assert "unknown" in result["reason"].lower()

    async def test_curator_executes_against_memory_db(self):
        sched = S.CronScheduler()
        result = await sched._run_curator({})
        assert result["status"] == "ok"
        assert result["action"] == "curator_cycle"

    async def test_curator_without_memory_db_is_error(self, monkeypatch, tmp_path):
        monkeypatch.setenv("SHEPHERD_DB_PATH", str(tmp_path / "missing" / "memory.db"))
        result = await S.CronScheduler()._run_curator({})
        assert result["status"] == "error"

    async def test_backup_backs_up_memory_db(self, _isolated_dbs):
        """备份内容必须是 **memory.db**（不是 runtime.db）。

        ⚠️ 契约变更（批次 4）：返回值改为 ``{"status", "dbs": {memory, flow}}``
        （一份备份现在覆盖两个库，flow.db 还逐表核对 14 张状态表）。
        """
        memory, runtime = _isolated_dbs["memory"], _isolated_dbs["runtime"]
        for db, marker in ((memory, "memory-marker"), (runtime, "runtime-marker")):
            conn = sqlite3.connect(str(db))
            conn.execute("CREATE TABLE IF NOT EXISTS marker (v TEXT)")
            conn.execute("INSERT INTO marker (v) VALUES (?)", (marker,))
            conn.commit()
            conn.close()

        result = await S.CronScheduler()._run_backup()
        assert result["status"] == "ok"
        entry = result["dbs"]["memory"]
        assert entry["status"] == "ok"
        assert str(memory) == entry["source"]

        conn = sqlite3.connect(entry["path"])
        values = [r[0] for r in conn.execute("SELECT v FROM marker").fetchall()]
        conn.close()
        assert "memory-marker" in values
        assert "runtime-marker" not in values

    async def test_backup_covers_flow_db_and_checks_new_tables(self, _isolated_dbs, tmp_path, monkeypatch):
        """flow.db 也要备份，并**逐表核对**备份清单（14 张状态表 + 068 的 5 张自定义字段表）。

        库要按生产形态造：先 ``ensure_schema()``（存量表），再跑版本化迁移 ——
        裸库上直接跑迁移会让带 ``requires-table`` 前置的文件整份跳过。
        """
        flow_db = tmp_path / "flow.db"
        monkeypatch.setenv("SHEPHERD_FLOW_DB_PATH", str(flow_db))
        import shepherd.flow.db as flow_mod

        monkeypatch.setattr(flow_mod, "DB_PATH", str(flow_db), raising=False)
        flow_mod.ensure_schema()
        MigrationRunner(
            db_path=str(flow_db),
            migrations_dir=str(FRAMEWORK_ROOT / "src" / "shepherd" / "migrations"),
        ).run_all()

        result = await S.CronScheduler()._run_backup()
        entry = result["dbs"]["flow"]
        assert entry["status"] == "ok", entry
        # ⚠️ 契约变更（0.7.1 · #260 M1）：068 的自定义字段五表（field_defs / field_values /
        # field_events / project_field_selections / project_field_selection_items）
        # 登记进 NEW_STATE_TABLES ⇒ 14 → 19。
        assert entry["tables_checked"] == len(S.NEW_STATE_TABLES) == 19
        assert entry["missing_tables"] == []
        # 副本本身真的带着这些表（不是只看文件名）
        conn = sqlite3.connect(entry["path"])
        present = {
            r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        conn.close()
        assert set(S.NEW_STATE_TABLES) <= present

    async def test_backup_flags_missing_state_tables(self, _isolated_dbs, tmp_path, monkeypatch):
        """迁移没跑完的 flow.db ⇒ 备份照样成，但**响亮**地标 incomplete + 缺表名。"""
        flow_db = tmp_path / "flow.db"
        monkeypatch.setenv("SHEPHERD_FLOW_DB_PATH", str(flow_db))
        sqlite3.connect(str(flow_db)).close()  # 空库：一张表都没有
        result = await S.CronScheduler()._run_backup()
        assert result["status"] == "incomplete"
        entry = result["dbs"]["flow"]
        assert entry["status"] == "incomplete"
        assert set(entry["missing_tables"]) == set(S.NEW_STATE_TABLES)

    async def test_backup_without_flow_db_is_skipped_not_error(self, _isolated_dbs, tmp_path, monkeypatch):
        """没有 flow.db 的纯 memory 实例：skip，不算备份失败。"""
        monkeypatch.setenv("SHEPHERD_FLOW_DB_PATH", str(tmp_path / "absent" / "flow.db"))
        result = await S.CronScheduler()._run_backup()
        assert result["status"] == "ok"
        assert result["dbs"]["flow"]["status"] == "skipped"

    async def test_backup_missing_memory_db_is_error(self, monkeypatch, tmp_path):
        monkeypatch.setenv("SHEPHERD_DB_PATH", str(tmp_path / "nope" / "memory.db"))
        assert (await S.CronScheduler()._run_backup())["status"] == "error"

    async def test_cleanup_removes_only_old_sessions(self, _isolated_dbs):
        conn = sqlite3.connect(str(_isolated_dbs["runtime"]))
        old = (datetime.now() - timedelta(days=40)).strftime(TS)
        new = (datetime.now() - timedelta(days=1)).strftime(TS)
        conn.execute("INSERT INTO sessions (id, profile_id, ended_at) VALUES ('s-old','p',?)", (old,))
        conn.execute("INSERT INTO sessions (id, profile_id, ended_at) VALUES ('s-new','p',?)", (new,))
        conn.commit()
        conn.close()

        result = await S.CronScheduler()._run_cleanup()
        assert result["status"] == "ok" and result["deleted_sessions"] == 1

        conn = sqlite3.connect(str(_isolated_dbs["runtime"]))
        ids = [r[0] for r in conn.execute("SELECT id FROM sessions").fetchall()]
        conn.close()
        assert ids == ["s-new"]


# ── §九 命令行 ───────────────────────────────────────────────

class TestCronCli:

    def test_full_chain_create_list_disable_enable_remove(self):
        r = _cli("create", "--id", "cli-job", "--name", "CLI 任务",
                 "--schedule", "*/5 * * * *", "--command", "echo cli")
        assert r.returncode == 0, r.stderr
        assert "cli-job" in r.stdout

        r = _cli("list")
        assert r.returncode == 0 and "cli-job" in r.stdout and "active" in r.stdout

        r = _cli("disable", "cli-job")
        assert r.returncode == 0
        assert S.get_job("cli-job")["status"] == "disabled"

        r = _cli("enable", "cli-job")
        assert r.returncode == 0
        assert S.get_job("cli-job")["status"] == "active"

        r = _cli("show", "cli-job")
        assert r.returncode == 0 and "*/5 * * * *" in r.stdout

        r = _cli("remove", "cli-job")
        assert r.returncode == 0
        assert S.get_job("cli-job") is None

    def test_cli_create_update_policy_flags(self):
        """#123：CLI 策略参数（--misfire-policy / --max-lateness-seconds / --overlap-policy /
        --max-jitter-seconds / --resource-locks）落到 cron_jobs 并在 show 可见。"""
        r = _cli(
            "create", "--id", "cli-policy", "--name", "策略任务",
            "--schedule", "*/5 * * * *", "--command", "echo cli",
            "--misfire-policy", "skip", "--max-lateness-seconds", "300",
            "--overlap-policy", "skip", "--max-jitter-seconds", "30",
            "--resource-locks", "gpu,db",
        )
        assert r.returncode == 0, r.stderr
        row = S.get_job("cli-policy")
        assert row["misfire_policy"] == "skip"
        assert row["max_lateness_seconds"] == 300
        assert row["overlap_policy"] == "skip"
        assert row["max_jitter_seconds"] == 30
        assert row["resource_locks"] == '["db", "gpu"]'
        assert 0 <= row["next_run_jitter_seconds"] <= 30

        shown = _cli("show", "cli-policy")
        assert shown.returncode == 0, shown.stderr
        assert "misfire=skip" in shown.stdout and "overlap=skip" in shown.stdout
        assert "db,gpu" in shown.stdout

        listed = _cli("list")
        assert "misfire=skip" in listed.stdout and "locks=db,gpu" in listed.stdout

        upd = _cli(
            "update", "cli-policy", "--max-jitter-seconds", "0",
            "--resource-locks", "", "--max-lateness-seconds", "0",
            "--reason", "clear policy",
        )
        assert upd.returncode == 0, upd.stderr
        row = S.get_job("cli-policy")
        assert row["max_jitter_seconds"] == 0
        assert row["resource_locks"] == "[]"
        assert row["max_lateness_seconds"] is None

        bad = _cli("create", "--id", "cli-bad-policy", "--name", "坏", "--schedule", "*/5 * * * *",
                   "--command", "echo x", "--max-jitter-seconds", "999")
        assert bad.returncode == 2
        assert S.get_job("cli-bad-policy") is None

    def test_invalid_expression_fails_and_does_not_insert(self):
        r = _cli("create", "--id", "bad-cli", "--name", "坏", "--schedule", "not a cron",
                 "--command", "echo x")
        assert r.returncode == 2
        assert "invalid cron expression" in r.stderr
        assert S.get_job("bad-cli") is None

    def test_run_once_executes_and_reports(self):
        _cli("create", "--id", "once-cli", "--name", "立即执行",
             "--schedule", "0 3 * * *", "--command", "echo ran-once")
        r = _cli("run-once", "once-cli")
        assert r.returncode == 0, r.stderr
        assert "'status': 'ok'" in r.stdout
        assert _run_log("once-cli")[0]["status"] == "ok"
        # 人工触发不改变任务节律（next_run_at 仍是 03:00 的排期）
        assert S.get_job("once-cli")["next_run_at"].endswith("03:00:00")

    def test_missing_job_exit_code_1(self):
        assert _cli("remove", "ghost").returncode == 1
        assert _cli("show", "ghost").returncode == 1
        assert _cli("run-once", "ghost").returncode == 1


# ── §六 网关接线 ─────────────────────────────────────────────

class TestGatewayWiring:

    def test_hook_disabled_by_config(self):
        assert S.start_cron_scheduler("p1", {"deployment": {"cron_enabled": False}}) is None
        assert S.start_cron_scheduler("p1", {}) is None

    def test_hook_enabled_by_default_when_not_configured(self, monkeypatch, tmp_path):
        """默认开启（端到端）：profile.yaml 不写 cron_enabled → 合并配置 true → 调度器启动。

        护栏的另一半：默认开启**不能**导致上一条「关得掉」失效（显式 false 仍返回 None）。
        """
        from shepherd.config_loader import load_profile_config

        _make_profile(tmp_path, "default-on")
        cfg = load_profile_config("default-on", str(tmp_path))
        assert cfg["deployment"]["cron_enabled"] is True   # 内置默认开启，profile 未显式配置

        seen: dict = {}

        class FakeScheduler:
            def __init__(self, check_interval=S.DEFAULT_CHECK_INTERVAL, *, profile=None, **kw):
                seen["interval"] = check_interval
                seen["profile"] = profile

            async def run(self, stop=None):
                seen["ran"] = True

        monkeypatch.setattr(S, "CronScheduler", FakeScheduler)
        thread = S.start_cron_scheduler("default-on", cfg, check_interval=1)
        assert thread is not None
        thread.join(timeout=5)
        assert seen == {"interval": 1, "profile": "default-on", "ran": True}

    def test_hook_starts_loop_thread_when_enabled(self, monkeypatch):
        seen: dict = {}

        class FakeScheduler:
            def __init__(self, check_interval=S.DEFAULT_CHECK_INTERVAL, *, profile=None, **kw):
                seen["interval"] = check_interval
                seen["profile"] = profile

            async def run(self, stop=None):
                seen["ran"] = True

        monkeypatch.setattr(S, "CronScheduler", FakeScheduler)
        thread = S.start_cron_scheduler("p1", {"deployment": {"cron_enabled": True}},
                                        check_interval=1)
        assert thread is not None
        thread.join(timeout=5)
        assert seen == {"interval": 1, "profile": "p1", "ran": True}

    def test_gateway_startup_invokes_hook(self):
        """run_feishu.py 启动路径必须调用调度器钩子（接线回归护栏）。"""
        src = (FRAMEWORK_ROOT / "src" / "shepherd" / "gateway" / "run_feishu.py").read_text(
            encoding="utf-8"
        )
        assert "_start_cron_scheduler(PROFILE, _profile_config)" in src
