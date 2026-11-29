"""Cron 轮次触发方式（scheduled / manual）行为测试 —— 轮次模型 v1.7 §二。

依据「具现与脉络关系模型 v1.7」§二（**轮次模型**）：

- **轮次不由时间定义** —— 时间只是一种「触发方式」
- 一轮 = 一次唤醒 = 一次执行（**无论成功与失败**都是一轮）
- 记录触发方式的价值：排查时能分辨「**这次是定时的，还是我手动跑的**」

同一轮的三个面都带触发方式，处处对得上：

1. 执行记录任务标题前缀（Story 侧轮次记录，`story_carrier.write_back`）
2. 写回进度日志抬头（这一轮的结论）
3. 运行日志 `cron_run_log.trigger_kind`（轮的起止与结果）

Design: docs/design/scheduling.md
"""

from __future__ import annotations

import sqlite3
from datetime import timedelta
from pathlib import Path

import pytest

import shepherd.flow.db as flow_db
from shepherd.cron import scheduler as S
from shepherd.cron import storage as ST
from shepherd.cron import story_carrier as C
from shepherd.migration_runner import MigrationRunner

FRAMEWORK_ROOT = Path(S.__file__).resolve().parents[3]

FLOW = "coding-flow"
OWNER = "agent-a"
SCHEDULER_PROFILE = "scheduler-host"


# ── fixtures ──────────────────────────────────────────────────

@pytest.fixture(autouse=True)
def _isolated_dbs(monkeypatch, tmp_path):
    """每例独立 runtime.db / memory.db / flow.db —— 绝不碰生产数据。"""
    runtime = tmp_path / "runtime.db"
    memory = tmp_path / "memory.db"
    flow = tmp_path / "flow.db"
    monkeypatch.setenv("SHEPHERD_HOME", str(tmp_path))
    monkeypatch.setenv("SHEPHERD_RUNTIME_DB_PATH", str(runtime))
    monkeypatch.setenv("SHEPHERD_DB_PATH", str(memory))
    monkeypatch.setenv("SHEPHERD_PROFILE", SCHEDULER_PROFILE)
    monkeypatch.setattr(flow_db, "DB_PATH", str(flow))
    monkeypatch.setattr(flow_db, "FLOW_DB_PATH", str(flow))
    _make_profile(tmp_path, OWNER)
    MigrationRunner(
        db_path=str(memory),
        migrations_dir=str(FRAMEWORK_ROOT / "src" / "shepherd" / "migrations"),
    ).run_all()
    ST.ensure_schema()
    flow_db.ensure_schema()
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


def _mk_job(job_id: str, **kw) -> dict:
    """登记一条智能体任务（Flow 引用 + 单例 Story 绑定）。"""
    params = dict(
        name=f"测试 {job_id}",
        schedule="* * * * *",
        job_type="agent",
        owner=OWNER,
        created_by="cli:tester",
        participation="agent",
        agent_segment="整理并输出结论",
        prompt="把上游产物整理成一句话结论",
    )
    params.update(kw)
    return S.create_job(job_id=job_id, **params)


def _set_due(job_id: str, when: str = "2020-01-01 00:00:00") -> None:
    """把任务的 next_run_at 拨到过去（制造「定时到期」）。"""
    with S._tx() as conn:
        conn.execute("UPDATE cron_jobs SET next_run_at = ? WHERE id = ?", (when, job_id))


def _run_log_columns() -> set[str]:
    with ST._tx() as conn:
        return {r["name"] for r in conn.execute("PRAGMA table_info(cron_run_log)")}


def _rounds_of_story(story_id: str) -> list[dict]:
    """Story 下的轮次记录（智能体自己的任务不算轮次）。"""
    return C.round_records(story_id)


def _story_of_job(job_id: str) -> str:
    rows = ST.list_story_bindings(job_id)
    assert rows, f"任务 {job_id} 没有 Story 绑定"
    return str(rows[0]["issue_id"])


def _runner(reply: str = "已按阶段执行完毕"):
    """假智能体 + 它看到的 job dict。"""
    seen: dict = {}

    async def _run(job_dict, handoff=None):
        seen["job"] = dict(job_dict)
        return reply

    return _run, seen


def _sched(agent_runner) -> S.CronScheduler:
    return S.CronScheduler(agent_runner=agent_runner, delivery=_NoDelivery(), owner="host:1")


class _NoDelivery:
    """投递替身：本批测试不关心结果投递。"""

    async def deliver(self, *a, **kw):  # pragma: no cover - 不应被调用
        raise AssertionError("delivery should not be used")


# ── 词汇表与 schema（storage 侧）────────────────────────────

class TestTriggerKindVocabulary:

    def test_default_is_scheduled(self):
        """缺省 = 定时（「默认 scheduled」）。"""
        assert ST.TRIGGER_SCHEDULED == "scheduled"
        assert ST.normalize_trigger_kind(None) == "scheduled"
        assert ST.normalize_trigger_kind("") == "scheduled"
        assert ST.normalize_trigger_kind("   ") == "scheduled"

    def test_manual_is_accepted_in_any_case(self):
        assert ST.TRIGGER_MANUAL == "manual"
        assert ST.normalize_trigger_kind(" Manual ") == "manual"
        assert ST.normalize_trigger_kind("MANUAL") == "manual"

    def test_extension_slot_is_a_tuple_not_a_hardcoded_pair(self):
        """扩展位：取值集合是元组，新增触发方式不必改读取侧的分支。"""
        assert isinstance(ST.TRIGGER_KINDS, tuple)
        assert set(ST.TRIGGER_KINDS) == {"scheduled", "manual"}

    def test_unknown_kind_is_rejected_not_defaulted(self):
        """未知取值 → 明确失败（记错触发方式比不记录更坏）。"""
        with pytest.raises(ST.CronError) as exc:
            ST.normalize_trigger_kind("flute")
        assert "未知轮次触发方式" in str(exc.value)
        assert "scheduled" in str(exc.value) and "manual" in str(exc.value)

    def test_fresh_install_schema_has_the_column(self, tmp_path):
        """新鲜安装的权威 schema（迁移）里就有 trigger_kind —— 两条路径同构。"""
        fresh = tmp_path / "fresh-runtime.db"
        MigrationRunner(
            db_path=str(fresh),
            migrations_dir=str(FRAMEWORK_ROOT / "src" / "shepherd" / "migrations"),
        ).run_all()
        conn = sqlite3.connect(str(fresh))
        cols = {r[1] for r in conn.execute("PRAGMA table_info(cron_run_log)")}
        conn.close()
        assert "trigger_kind" in cols

    def test_live_schema_has_the_column(self):
        assert "trigger_kind" in _run_log_columns()

    def test_legacy_db_self_heals_and_backfills_scheduled(self, tmp_path, monkeypatch):
        """老库没有这一列 → ensure_schema 幂等补列；历史轮次回填 scheduled。"""
        legacy = tmp_path / "legacy-runtime.db"
        conn = sqlite3.connect(str(legacy))
        conn.execute(
            """CREATE TABLE cron_run_log (
                   id INTEGER PRIMARY KEY AUTOINCREMENT,
                   job_id TEXT NOT NULL,
                   status TEXT NOT NULL,
                   started_at TEXT,
                   completed_at TEXT,
                   duration_ms INTEGER,
                   error TEXT,
                   output TEXT)"""
        )
        conn.execute(
            "INSERT INTO cron_run_log (job_id, status, started_at, completed_at) "
            "VALUES ('old-job', 'ok', '2026-01-01 00:00:00', '2026-01-01 00:00:05')"
        )
        conn.commit()
        conn.close()

        monkeypatch.setenv("SHEPHERD_RUNTIME_DB_PATH", str(legacy))
        ST.ensure_schema()  # 自愈
        rows = ST.list_run_records("old-job")
        assert rows and rows[0]["trigger_kind"] == "scheduled"

    def test_self_heal_is_idempotent(self):
        ST.ensure_schema()
        ST.ensure_schema()
        assert "trigger_kind" in _run_log_columns()


# ── 轮次记录读取（storage 侧）────────────────────────────────

class TestRunRecordReading:

    def _insert(self, job_id: str, kind: str, status: str = "ok") -> None:
        with ST._tx() as conn:
            conn.execute(
                """INSERT INTO cron_run_log
                   (job_id, status, started_at, completed_at, duration_ms, error, output,
                    trigger_kind)
                   VALUES (?, ?, '2026-09-14 09:00:00', '2026-09-14 09:00:07', 7000, NULL,
                           'out', ?)""",
                (job_id, status, kind),
            )

    def test_round_record_carries_all_four_dimensions(self):
        """轮次记录含：轮次标识 / 触发方式 / 起止 / 结果。"""
        self._insert("job-x", ST.TRIGGER_MANUAL, status="error")
        row = ST.list_run_records("job-x")[0]
        assert row["id"] and row["job_id"] == "job-x"          # 轮次标识
        assert row["trigger_kind"] == "manual"                  # 触发方式
        assert row["started_at"] and row["completed_at"]        # 起止
        assert row["status"] == "error"                         # 结果
        assert row["duration_ms"] == 7000

    def test_filter_by_kind_returns_only_that_kind(self):
        self._insert("job-y", ST.TRIGGER_SCHEDULED)
        self._insert("job-y", ST.TRIGGER_SCHEDULED)
        self._insert("job-y", ST.TRIGGER_MANUAL)

        manual = ST.list_run_records("job-y", trigger_kind="manual")
        assert len(manual) == 1 and manual[0]["trigger_kind"] == "manual"
        scheduled = ST.list_run_records("job-y", trigger_kind="scheduled")
        assert len(scheduled) == 2
        assert {r["trigger_kind"] for r in scheduled} == {"scheduled"}
        assert len(ST.list_run_records("job-y")) == 3

    def test_filter_by_unknown_kind_is_explicit_failure(self):
        with pytest.raises(ST.CronError):
            ST.list_run_records(trigger_kind="hourly")


# ── 写回点（story_carrier 侧）────────────────────────────────

class TestWriteBackTriggerKind:

    def test_default_write_back_records_scheduled(self):
        job = _mk_job("wb-default", flow=FLOW)
        binding = C.resolve_story(job, run_marker="r1")

        info = C.write_back(job, binding, status="ok", summary="本轮结论", run_marker="r1")

        assert info["trigger_kind"] == "scheduled"
        task = flow_db.get_task(info["task_id"])
        assert task.title.startswith(C.RUN_TASK_PREFIX)
        assert C.trigger_kind_of_title(task.title) == "scheduled"
        logs = flow_db.recent_progress_logs(binding.story_id)
        assert "scheduled" in logs[-1]["summary"]

    def test_manual_write_back_is_marked_manual(self):
        job = _mk_job("wb-manual", flow=FLOW)
        binding = C.resolve_story(job, run_marker="r1")

        info = C.write_back(
            job, binding, status="ok", summary="手动重跑的结论",
            run_marker="r1", trigger_kind=ST.TRIGGER_MANUAL,
        )

        assert info["trigger_kind"] == "manual"
        task = flow_db.get_task(info["task_id"])
        assert task.title.startswith(C.RUN_TASK_PREFIX_MANUAL)
        # 反空转：人工那一轮**不能**沿用「定时执行」的字面量
        assert not task.title.startswith(C.RUN_TASK_PREFIX)
        assert C.trigger_kind_of_title(task.title) == "manual"
        logs = flow_db.recent_progress_logs(binding.story_id)
        assert "manual" in logs[-1]["summary"]

    def test_both_kinds_land_in_one_story_and_are_queryable(self):
        """循环 Story：一条 Story 挂多条轮次记录，逐轮分辨触发方式。"""
        job = _mk_job("wb-both", flow=FLOW)
        binding = C.resolve_story(job, run_marker="r1")

        C.write_back(job, binding, status="ok", summary="定时那次",
                     run_marker="tag-scheduled")
        C.write_back(job, binding, status="error", summary="失败后手动重跑",
                     blockers=["第三步超时"], run_marker="tag-manual",
                     trigger_kind=ST.TRIGGER_MANUAL)

        rounds = _rounds_of_story(binding.story_id)
        assert len(rounds) == 2
        by_round = {r["round"]: r for r in rounds}
        assert set(by_round) == {"tag-scheduled", "tag-manual"}          # 轮次标识
        assert by_round["tag-scheduled"]["trigger_kind"] == "scheduled"  # 触发方式
        assert by_round["tag-manual"]["trigger_kind"] == "manual"
        assert by_round["tag-scheduled"]["status"] == "resolved"         # 结果（执行完成）
        assert by_round["tag-manual"]["status"] == "in_progress"         # 失败也算一轮
        assert "第三步超时" in by_round["tag-manual"]["blockers"]
        assert by_round["tag-manual"]["recorded_at"]                     # 落库时刻

    def test_unknown_kind_rejects_before_writing_anything(self):
        """未知触发方式 → 写任何东西之前就失败（不留半截轮次记录）。"""
        job = _mk_job("wb-reject", flow=FLOW)
        binding = C.resolve_story(job, run_marker="r1")

        def _tasks() -> list[str]:
            return [
                t.id
                for p in flow_db.get_story_phases(binding.story_id)
                for t in flow_db.get_phase_tasks(p.id)
            ]

        before = _tasks()
        with pytest.raises(ST.CronError):
            C.write_back(job, binding, status="ok", summary="x",
                         run_marker="r1", trigger_kind="hourly")
        assert _tasks() == before
        assert flow_db.recent_progress_logs(binding.story_id) == []

    def test_round_records_ignores_non_round_tasks(self):
        """智能体自己的任务不是轮次记录，不冒充轮次记录。"""
        job = _mk_job("wb-mixed", flow=FLOW)
        binding = C.resolve_story(job, run_marker="r1")
        phase = flow_db.current_phase(binding.story_id)
        flow_db.create_task(
            phase_id=phase.id, story_id=binding.story_id,
            title="智能体自己的任务", assignee=OWNER,
        )
        C.write_back(job, binding, status="ok", summary="一轮", run_marker="r1")

        rounds = _rounds_of_story(binding.story_id)
        assert len(rounds) == 1
        assert rounds[0]["trigger_kind"] == "scheduled"
        assert rounds[0]["round"] == "r1"

    def test_title_prefix_helper_rejects_unknown_kind(self):
        with pytest.raises(ST.CronError):
            C.run_task_prefix("hourly")
        assert C.trigger_kind_of_title("智能体自己的任务") is None
        assert C.trigger_kind_of_title("") is None


# ── 触发点接线（调度器的两条路径）────────────────────────────

class TestSchedulerTriggerPaths:

    async def test_scheduled_tick_records_scheduled(self):
        """调度周期发现到期 → 这一轮记 scheduled。"""
        job = _mk_job("sched-path", flow=FLOW)
        _set_due(job["id"])
        runner, _ = _runner()

        result = await _sched(runner).tick()

        assert result["executed"] == 1
        rows = ST.list_run_records(job["id"])
        assert len(rows) == 1
        row = rows[0]
        assert row["trigger_kind"] == "scheduled"
        assert row["started_at"] and row["completed_at"]
        assert row["status"] == "ok"

    async def test_run_once_records_manual(self):
        """人工 run-once → 这一轮记 manual。"""
        job = _mk_job("manual-path", flow=FLOW)
        runner, _ = _runner()

        result = await _sched(runner).run_job_once(job["id"])

        assert result["status"] == "ok"
        rows = ST.list_run_records(job["id"])
        assert len(rows) == 1
        # 反空转：人工那轮绝不能落成 scheduled
        assert rows[0]["trigger_kind"] == "manual"
        assert rows[0]["trigger_kind"] != ST.TRIGGER_SCHEDULED

    async def test_story_round_follows_the_trigger_path(self):
        """写回点接线：同一任务，人工一轮 + 定时一轮，Story 上两轮可分辨。"""
        job = _mk_job("both-paths", flow=FLOW)
        runner, _ = _runner()
        sched = _sched(runner)

        await sched.run_job_once(job["id"])      # 人工触发
        _set_due(job["id"])
        await sched.tick()                       # 定时到达

        story_id = _story_of_job(job["id"])
        kinds = {r["trigger_kind"] for r in _rounds_of_story(story_id)}
        assert kinds == {"scheduled", "manual"}

        assert len(ST.list_run_records(job["id"], trigger_kind="manual")) == 1
        assert len(ST.list_run_records(job["id"], trigger_kind="scheduled")) == 1

    async def test_manual_run_does_not_change_the_rhythm(self):
        """触发方式只是这一轮的属性：人工触发不改变任务的节律（既有语义不变）。"""
        job = _mk_job("rhythm", flow=FLOW)
        runner, _ = _runner()
        before = S.get_job(job["id"])["next_run_at"]

        await _sched(runner).run_job_once(job["id"])

        assert S.get_job(job["id"])["next_run_at"] == before
        assert ST.list_run_records(job["id"])[0]["trigger_kind"] == "manual"

    async def test_failed_round_is_still_a_round(self):
        """失败也算一轮（v1.7 §二①）—— 且带触发方式。"""
        job = _mk_job("failing-round", flow=FLOW)

        async def _boom(job_dict, handoff=None):
            raise RuntimeError("执行体炸了")

        result = await _sched(_boom).run_job_once(job["id"])
        assert result["status"] == "error"

        rows = ST.list_run_records(job["id"])
        assert len(rows) == 1 and rows[0]["trigger_kind"] == "manual"
        rounds = _rounds_of_story(_story_of_job(job["id"]))
        assert len(rounds) == 1 and rounds[0]["status"] == "in_progress"
        assert rounds[0]["trigger_kind"] == "manual"


# ══════════════════════════════════════════════════════════════
# 执行留痕 · Run trace（docs/design/scheduling.md §1.3 第 2 条）
# ══════════════════════════════════════════════════════════════
# 判据：**每次执行都落一次可查的留痕（成功 / 失败 / 跳过 / 被取消都算），
# 且至少有一处人类可读**。在此之前每次 job 执行在日志里一个字都没有 ——
# 唯一痕迹是 cron_run_log 一行 DB 记录。
#
# 下面断言的是**那一行字**（不是「函数存在」）：id / 名称 / 触发来源 / 状态 /
# 耗时 / 产出摘要一样不能少，否则排障仍要回头查 DB。

def _trace_lines(out: str) -> list[str]:
    return [ln for ln in out.splitlines() if "执行留痕" in ln]


def _recent_slot(seconds_ago: float) -> str:
    """槽位就在刚才 ⇒ 定时任务**按时**被发现（不是补跑）。"""
    return (S._now() - timedelta(seconds=seconds_ago)).strftime("%Y-%m-%d %H:%M:%S")


class TestRunTrace:

    async def test_scheduled_tick_leaves_one_human_readable_line(self, capsys):
        """定时到达 ⇒ 一行留痕，六样信息齐全。"""
        job = _mk_job("trace-sched", flow=FLOW)
        _set_due(job["id"], _recent_slot(5))
        runner, _ = _runner("已经整理完毕：3 条结论")

        result = await _sched(runner).tick()
        assert result["executed"] == 1

        lines = _trace_lines(capsys.readouterr().out)
        assert len(lines) == 1, f"留痕不是一行：{lines}"
        line = lines[0]
        assert f"job={job['id']}" in line
        assert f"name={job['name']}" in line            # 名称
        assert "trigger=scheduled" in line              # 触发来源
        assert "status=ok" in line                      # 状态
        assert "elapsed=" in line and "ms" in line      # 耗时
        assert "已经整理完毕" in line                    # 产出摘要
        assert "\n" not in line

    async def test_overdue_slot_is_marked_catch_up(self, capsys):
        """🔴 到点时调度不在（槽位已过期）⇒ 留痕写 catch-up，不冒充按时到达。"""
        job = _mk_job("trace-catchup", flow=FLOW)
        _set_due(job["id"], _recent_slot(6 * 3600))     # 槽位在 6 小时前
        runner, _ = _runner()

        await _sched(runner).tick()

        line = _trace_lines(capsys.readouterr().out)[0]
        assert "trigger=catch-up" in line, line

    async def test_manual_run_once_is_marked_manual(self, capsys):
        """人工 run-once ⇒ trigger=manual（排查时能分辨「这次是我手动跑的」）。"""
        job = _mk_job("trace-manual", flow=FLOW)
        runner, _ = _runner()

        await _sched(runner).run_job_once(job["id"])

        line = _trace_lines(capsys.readouterr().out)[0]
        assert "trigger=manual" in line, line
        assert "status=ok" in line

    async def test_failed_round_trace_carries_the_reason(self, capsys):
        """失败也留一行，且**带上失败原因**（不是只写 status=error）。"""
        job = _mk_job("trace-failed", flow=FLOW)

        async def _boom(job_dict, handoff=None):
            raise RuntimeError("执行体炸了")

        await _sched(_boom).run_job_once(job["id"])

        line = _trace_lines(capsys.readouterr().out)[0]
        assert "status=error" in line
        assert "执行体炸了" in line, line

    async def test_failure_after_other_failure_is_never_silent(self, capsys):
        """连续失败仍每轮一行 —— 留痕不因「已经报过」而闭嘴。"""
        job = _mk_job("trace-repeat", flow=FLOW)

        async def _boom(job_dict, handoff=None):
            raise RuntimeError("又炸了")

        sched = _sched(_boom)
        await sched.run_job_once(job["id"])
        await sched.run_job_once(job["id"])

        lines = _trace_lines(capsys.readouterr().out)
        assert len(lines) == 2 and all("status=error" in ln for ln in lines), lines

    async def test_already_claimed_round_leaves_a_skip_trace(self, capsys):
        """跳过（占位被持有）也算一次执行留痕 —— 否则「本该跑却没跑」同样看不见。"""
        job = _mk_job("trace-skip", flow=FLOW)
        runner, _ = _runner()
        sched = _sched(runner)

        # 先占位：模拟「上一轮还在跑 / 别的实例拿着」（槽位同时拨到过去 ⇒ 到期）
        _set_due(job["id"], _recent_slot(5))
        with S._tx() as conn:
            conn.execute(
                "UPDATE cron_jobs SET running_since = ? WHERE id = ?",
                (_recent_slot(1), job["id"]),
            )

        result = await sched.tick()
        assert result["executed"] == 0

        line = _trace_lines(capsys.readouterr().out)[0]
        assert "status=skipped" in line
        assert "占位" in line, line

    def test_trigger_source_vocabulary(self):
        """三个来源取值互不相同；补跑口径只在「过期超过一个周期」时生效。"""
        assert S.TRIGGER_CATCH_UP == "catch-up"
        assert len({ST.TRIGGER_SCHEDULED, ST.TRIGGER_MANUAL, S.TRIGGER_CATCH_UP}) == 3

        now = S._now()
        on_time = S.run_trigger_source(
            ST.TRIGGER_SCHEDULED, slot=_recent_slot(5), check_interval=60, now=now)
        late = S.run_trigger_source(
            ST.TRIGGER_SCHEDULED, slot=_recent_slot(3600), check_interval=60, now=now)
        manual = S.run_trigger_source(
            ST.TRIGGER_MANUAL, slot=_recent_slot(3600), check_interval=60, now=now)
        assert (on_time, late, manual) == (
            ST.TRIGGER_SCHEDULED, S.TRIGGER_CATCH_UP, ST.TRIGGER_MANUAL
        )
        # 槽位不可解析 / 缺槽位 ⇒ 不硬套补跑口径
        assert S.run_trigger_source(
            ST.TRIGGER_SCHEDULED, slot=None, check_interval=60) == ST.TRIGGER_SCHEDULED
        assert S.run_trigger_source(
            ST.TRIGGER_SCHEDULED, slot="不是时间", check_interval=60) == ST.TRIGGER_SCHEDULED

    async def test_catch_up_is_a_display_guise_only(self, capsys):
        """🔴 展示口径不污染持久化口径：补跑那一轮 DB 里仍是 ``scheduled``。"""
        job = _mk_job("trace-guise", flow=FLOW)
        _set_due(job["id"], _recent_slot(6 * 3600))
        runner, _ = _runner()

        await _sched(runner).tick()

        assert "trigger=catch-up" in _trace_lines(capsys.readouterr().out)[0]
        rows = ST.list_run_records(job["id"])
        assert rows[0]["trigger_kind"] == ST.TRIGGER_SCHEDULED
        assert S.TRIGGER_CATCH_UP not in ST.TRIGGER_KINDS

    def test_result_preview_is_bounded_to_one_line(self):
        """产出摘要必须截断压平 —— 否则整份 stdout 会灌进 journal。"""
        long_stdout = "x" * 5000
        preview = S.result_preview({"status": "ok", "stdout": long_stdout})
        assert len(preview) <= S.RUN_TRACE_PREVIEW_CHARS + 1
        assert preview.endswith("…")

        multi = S.result_preview({"status": "ok", "stdout": "第一行\n第二行"})
        assert multi == "第一行 第二行"

        # 拿不到人话字段 ⇒ 退回整份结果（不交白卷）
        assert "status" in S.result_preview({"status": "error", "exit_code": 3})
        assert S.result_preview(None) == "None"
