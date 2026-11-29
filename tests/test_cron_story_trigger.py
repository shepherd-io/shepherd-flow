"""Cron 第三批行为测试（一）— Story 触发（§2.3）。

覆盖 ``docs/design/scheduling.md``：

- §2.3 Story 是智能体参与模式的控制面 —— 定位/复用 Story 实例（不是每次新建）、
  加载当前阶段、结论与进展写回 Story、失败可分析
- §五 5.2 编排声明 —— 任务定义引用 Flow 模板（阶段模板）+ 技能集

手工路径对应 §十四 的「多智能体接力 / 隔离验证」中与 Story 相关的部分。

Design: docs/design/scheduling.md
"""

from __future__ import annotations

import json
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

import pytest

import shepherd.flow.db as flow_db
from shepherd.cron import executor as E
from shepherd.cron import orchestration as O
from shepherd.cron import scheduler as S
from shepherd.cron import issue_carrier as C
from shepherd.migration_runner import MigrationRunner

FRAMEWORK_ROOT = Path(S.__file__).resolve().parents[3]

OWNER_A = "agent-a"
OWNER_B = "agent-b"
SCHEDULER_PROFILE = "scheduler-host"

FLOW = "coding-flow"


# ── fixtures ──────────────────────────────────────────────────

@pytest.fixture(autouse=True)
def _isolated_dbs(monkeypatch, tmp_path):
    """每例独立 runtime.db / memory.db / flow.db，并造好归属智能体 A / B 的 profile。"""
    runtime = tmp_path / "runtime.db"
    memory = tmp_path / "memory.db"
    flow = tmp_path / "flow.db"
    monkeypatch.setenv("SHEPHERD_HOME", str(tmp_path))
    monkeypatch.setenv("SHEPHERD_RUNTIME_DB_PATH", str(runtime))
    monkeypatch.setenv("SHEPHERD_DB_PATH", str(memory))
    # 调度器自身身份 ≠ 任务归属（验证执行用的是归属环境）
    monkeypatch.setenv("SHEPHERD_PROFILE", SCHEDULER_PROFILE)
    # flow.db 路径在模块导入期解析 → 本批测试直接改模块属性
    monkeypatch.setattr(flow_db, "DB_PATH", str(flow))
    monkeypatch.setattr(flow_db, "FLOW_DB_PATH", str(flow))
    _make_profile(tmp_path, OWNER_A)
    _make_profile(tmp_path, OWNER_B)
    MigrationRunner(
        db_path=str(memory),
        migrations_dir=str(FRAMEWORK_ROOT / "src" / "shepherd" / "migrations"),
    ).run_all()
    S.ensure_schema()
    flow_db.ensure_schema()
    return {"runtime": runtime, "memory": memory, "flow": flow, "home": tmp_path}


def _make_profile(home, profile_id: str) -> Path:
    import yaml

    pdir = Path(home) / "profiles" / profile_id
    (pdir / "skills").mkdir(parents=True, exist_ok=True)
    (pdir / "profile.yaml").write_text(
        yaml.safe_dump({"model": {"default": f"{profile_id}-model"}}), encoding="utf-8"
    )
    (pdir / "profile.env").write_text(
        f"{profile_id.upper().replace('-', '_')}_API_KEY=key-for-{profile_id}\n", encoding="utf-8"
    )
    return pdir


def _mk_job(job_id: str, **kw) -> dict:
    """登记一条任务（默认 agent 参与 + Flow 引用 + 单例 Story 绑定）。"""
    params = dict(
        name=f"测试 {job_id}",
        schedule="* * * * *",
        job_type="agent",
        owner=OWNER_A,
        created_by="cli:tester",
        participation="agent",
        agent_segment="整理并输出结论",
        prompt="把上游产物整理成一句话结论",
    )
    params.update(kw)
    return S.create_job(job_id=job_id, **params)


def _binding_rows(job_id: str) -> list[dict]:
    conn = sqlite3.connect(str(S._get_db_path()))
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "SELECT * FROM cron_story_bindings WHERE job_id = ? ORDER BY created_at, binding_key",
        (job_id,),
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


# ── 绑定模式（§2.3 三选一，由任务声明）────────────────────────

class TestBindingModes:

    def test_singleton_reuses_one_story_across_runs(self):
        """单例：长期运营复用同一条 Story —— 两次执行不新建。"""
        job = _mk_job("daily-ops", flow=FLOW)
        assert job["story_binding"] == "singleton"
        assert job["flow"] == FLOW

        first = C.resolve_story(job, run_marker="run-1")
        second = C.resolve_story(job, run_marker="run-2")

        assert first.story_id == second.story_id
        assert first.created is True and second.created is False
        assert C.story_exists(first.story_id)
        rows = _binding_rows("daily-ops")
        assert len(rows) == 1 and rows[0]["binding_key"] == ""

    def test_per_run_creates_a_new_story_each_run(self):
        """每次新建：每次执行产生一条新 Story。"""
        job = _mk_job("one-shot", flow=FLOW, story_binding="per_run")

        first = C.resolve_story(job, run_marker="run-1")
        second = C.resolve_story(job, run_marker="run-2")

        assert first.story_id != second.story_id
        assert both_created(first, second)
        assert len(_binding_rows("one-shot")) == 2

    def test_window_binding_reuses_within_the_same_window(self):
        """窗口期：同一窗口内复用，跨窗口新建（按周期滚动）。"""
        job = _mk_job("weekly-report", flow=FLOW, story_binding="window", story_window="week")
        monday = datetime(2026, 9, 7, 9, 0, 0)
        friday = datetime(2026, 9, 11, 18, 0, 0)
        next_monday = datetime(2026, 9, 14, 9, 0, 0)

        a = C.resolve_story(job, run_marker="r1", now=monday)
        b = C.resolve_story(job, run_marker="r2", now=friday)
        c = C.resolve_story(job, run_marker="r3", now=next_monday)

        assert a.story_id == b.story_id, "同一 ISO 周内必须复用"
        assert c.story_id != a.story_id, "跨周必须新建（窗口滚动）"
        assert a.window_key == "week:2026-W37"
        assert c.window_key == "week:2026-W38"

    def test_window_key_grains(self):
        """窗口键粒度：day / week / month。"""
        ts = datetime(2026, 9, 12, 10, 30, 0)
        assert C.window_key("day", ts) == "day:2026-09-12"
        assert C.window_key("week", ts) == "week:2026-W37"
        assert C.window_key("month", ts) == "month:2026-09"

    def test_no_story_carrier_when_binding_is_none(self):
        """未声明绑定 → 不启用 Story 载体（既有任务行为不变）。"""
        job = _mk_job("plain", participation="agent", agent_segment="x", prompt="y")
        assert job["story_binding"] == "none"
        assert C.resolve_story(job, run_marker="r1") is None
        assert _binding_rows("plain") == []

    def test_story_title_carries_job_identity(self):
        """承载 Story 的标题带任务标识（人工可辨「这条 Story 由谁承载」）。"""
        job = _mk_job("titled", flow=FLOW)
        binding = C.resolve_story(job, run_marker="r1")
        story = flow_db.get_story(binding.story_id)
        assert story.title.startswith("[cron:titled]")
        assert job["name"] in story.title
        assert job["id"] in story.content

    def test_missing_story_is_recreated_and_rebound(self):
        """原 Story 消失（被删除）→ 同名键重新创建并重绑，不让任务因历史缺失停摆。"""
        job = _mk_job("resilient", flow=FLOW)
        first = C.resolve_story(job, run_marker="r1")
        assert flow_db.delete_story(first.story_id) is True

        second = C.resolve_story(job, run_marker="r2")
        assert second.story_id != first.story_id
        assert C.story_exists(second.story_id)
        assert _binding_rows("resilient")[0]["issue_id"] == second.story_id


def both_created(*bindings) -> bool:
    return all(b.created for b in bindings)


# ── 阶段感知 / 既往结论 / 失败依据（§2.3 三件事）──────────────

class TestStoryContext:

    def test_phases_come_from_the_flow_template(self):
        """编排声明：引用 Flow 模板 → Story 的阶段来自模板（智能体无需重新推断）。"""
        job = _mk_job("phased", flow=FLOW)
        binding = C.resolve_story(job, run_marker="r1")
        phases = flow_db.get_story_phases(binding.story_id)

        assert len(phases) == 5, "coding-flow 模板 5 个阶段"
        assert phases[0].sequence == 1
        ctx = C.build_story_context(job, binding)
        assert "当前阶段" in ctx
        assert phases[0].title in ctx
        assert "← 当前阶段" in ctx

    def test_context_carries_prior_conclusions(self):
        """第二次执行能读到第一次写回的进展（§2.3 第 2 条 / 验收 2）。"""
        job = _mk_job("continuing", flow=FLOW)
        binding = C.resolve_story(job, run_marker="r1")
        C.write_back(job, binding, status="ok",
                     summary="第一轮：已定位到 3 个待办", run_marker="r1")

        ctx = C.build_story_context(job, binding, )
        assert "第一轮：已定位到 3 个待办" in ctx
        assert "前因与既往结论" in ctx

    def test_context_carries_failure_basis(self):
        """失败可分析：结果里能定位到阶段 + 既往结论 + 失败历史（验收 4）。"""
        job = _mk_job("flaky", flow=FLOW)
        binding = C.resolve_story(job, run_marker="r1")
        C.write_back(job, binding, status="ok", summary="第一轮成功", run_marker="r1")
        C.write_back(job, binding, status="error", summary="第二轮失败",
                     blockers=["上游接口 500"], run_marker="r2")

        # 失败运行日志（框架层记录）
        with S._tx() as conn:
            conn.execute(
                """INSERT INTO cron_run_log (job_id, status, started_at, completed_at, error)
                   VALUES (?, 'error', ?, ?, ?)""",
                (job["id"], "2026-09-12 10:00:00", "2026-09-12 10:00:05", "exit_code=1"),
            )
        fresh = dict(S.get_job(job["id"]))
        fresh["fail_count"] = 2
        fresh["last_error"] = "exit_code=1: 接口不可用"

        ctx = C.build_story_context(fresh, binding)
        assert "失败依据" in ctx
        assert "fail_count: 2" in ctx
        assert "接口不可用" in ctx
        assert "exit_code=1" in ctx
        assert "第一轮成功" in ctx, "既往结论与失败依据同时在场（失败才可分析）"

    def test_context_shows_all_done_when_phases_finished(self):
        """所有阶段完成 → 明确标注，不诱导智能体重开阶段。"""
        job = _mk_job("finished", flow=FLOW)
        binding = C.resolve_story(job, run_marker="r1")
        with flow_db._connect() as conn:
            conn.execute("UPDATE flow_phases SET status = 'done' WHERE issue_id = ?",
                         (binding.story_id,))
            conn.commit()
        ctx = C.build_story_context(job, binding)
        assert "所有阶段均已完成" in ctx


# ── 写回（§2.3 结论与进展写回 Story）──────────────────────────

class TestWriteBack:

    def test_success_writes_done_progress_and_task(self):
        job = _mk_job("writer", flow=FLOW)
        binding = C.resolve_story(job, run_marker="r1")

        info = C.write_back(job, binding, status="ok", summary="本轮结论 A",
                            artifacts=["/tmp/a.json"], run_marker="r1")

        assert info["channel"] == "progress_log"
        assert info["status"] == "done"
        task = flow_db.get_task(info["task_id"])
        assert task.story_id == binding.story_id
        assert task.phase_id == info["phase_id"]
        assert task.status == "resolved"  # 写回即执行完成（036 阶段 4）
        logs = flow_db.recent_progress_logs(binding.story_id)
        assert logs and "本轮结论 A" in logs[-1]["summary"]

    def test_failure_records_blockers_as_failure_basis(self):
        job = _mk_job("failing", flow=FLOW)
        binding = C.resolve_story(job, run_marker="r1")

        info = C.write_back(job, binding, status="error", summary="失败",
                            blockers=["第三步超时"], run_marker="r1")

        assert info["status"] == "in_progress"
        logs = flow_db.recent_progress_logs(binding.story_id)
        assert "第三步超时" in C._blockers_text(logs[-1]["blockers"])
        # 注入上下文时阻塞项是人类可读的（失败依据能被分析，不是一串转义 JSON）
        ctx = C.build_story_context(job, binding)
        assert "第三步超时" in ctx

    def test_write_back_lands_in_current_phase(self):
        """写回落在当前阶段（阶段语义 —— 结论与阶段对得上，才可被分析）。"""
        job = _mk_job("phase-target", flow=FLOW)
        binding = C.resolve_story(job, run_marker="r1")
        phases = flow_db.get_story_phases(binding.story_id)

        first = C.write_back(job, binding, status="ok", summary="阶段一的工作", run_marker="r1")
        assert first["phase_id"] == phases[0].id

        # 阶段一完成（模拟智能体推进）→ 下一次写回落在阶段二
        with flow_db._connect() as conn:
            conn.execute("UPDATE flow_phases SET status = 'done' WHERE id = ?", (phases[0].id,))
            conn.commit()
        second = C.write_back(job, binding, status="ok", summary="阶段二的工作", run_marker="r2")
        assert second["phase_id"] == phases[1].id


# ── 调度器接线（隔离实例 + Story 上下文注入）──────────────────

class TestSchedulerIntegration:

    def test_agent_segment_receives_story_context_and_writes_back(self):
        """智能体介入时能读到「当前处于哪个阶段」；执行后写回 Story（验收 3）。"""
        job = _mk_job("wired", flow=FLOW)
        seen: dict = {}

        async def _fake_agent(job_dict, handoff=None):
            seen["job"] = dict(job_dict)
            seen["prompt"] = E.build_agent_prompt(job_dict, handoff)
            return "已按阶段执行完毕"

        sched = S.CronScheduler(agent_runner=_fake_agent, delivery=_NoDelivery())
        result = run(sched._run_declared(job))

        assert result["status"] == "ok"
        binding = C.resolve_story(job, run_marker="probe")
        assert result["story"] == binding.story_id
        assert result["story_writeback"] == "progress_log"

        # 注入的上下文：当前阶段 + 既往结论区 + 失败依据区
        assert "当前阶段" in seen["prompt"]
        assert "失败依据" in seen["prompt"]
        assert FLOW in seen["prompt"]
        # 结论写回 Story
        logs = flow_db.recent_progress_logs(binding.story_id)
        assert logs and "已按阶段执行完毕" in logs[-1]["summary"]

    def test_carrier_failure_is_explicit_not_silent(self, monkeypatch):
        """Story 载体不可用 → 明确失败（不用错误的上下文执行）。"""
        job = _mk_job("broken-carrier", flow=FLOW)

        def _boom(*a, **kw):
            raise C.StoryUnavailable("flow db 挂了")

        monkeypatch.setattr(C, "resolve_story", _boom)
        sched = S.CronScheduler(agent_runner=_never_called, delivery=_NoDelivery())
        result = run(sched._run_declared(job))

        assert result["status"] == "error"
        assert "Story 载体不可用" in result["reason"]

    def test_write_back_failure_does_not_mask_the_result(self, monkeypatch):
        """写回失败不改执行结论（结果里带 story_writeback_error）。"""
        job = _mk_job("writeback-broken", flow=FLOW)

        async def _ok(job_dict, handoff=None):
            return "干完了"

        def _boom(*a, **kw):
            raise C.StoryUnavailable("写不进去")

        monkeypatch.setattr(C, "write_back", _boom)
        sched = S.CronScheduler(agent_runner=_ok, delivery=_NoDelivery())
        result = run(sched._run_declared(job))

        assert result["status"] == "ok"
        assert result["story_writeback_error"] == "写不进去"

    def test_per_run_marker_is_unique_within_the_same_second(self):
        """``per_run`` 绑定的契约：**每次执行**一条新 Story —— 同一秒内两次执行也不例外。

        回归用例：运行标记若只精确到秒，``* * * * *``（或定时触发与手动 run-once 撞车）
        的两次执行会派生同一个 binding_key → 复用同一条 Story，契约静默失效。
        """
        job = _mk_job("per-run-same-second", flow=FLOW, story_binding="per_run")
        markers: list[str] = []

        async def _capture(job_dict, handoff=None):
            markers.append(str(job_dict.get("run_marker")))
            return "ok"

        # 走执行生命周期（占位 → 执行 → 写运行日志），run_count 因而逐次递增；
        # 同一秒内连续两次执行也必须派生不同的绑定键。
        sched = S.CronScheduler(agent_runner=_capture, delivery=_NoDelivery())
        for _ in range(2):
            result = run(sched.run_job_once(job["id"]))
            assert result["status"] == "ok"

        assert len(markers) == 2 and markers[0] != markers[1], markers
        rows = _binding_rows(job["id"])
        assert len(rows) == 2, rows
        assert rows[0]["issue_id"] != rows[1]["issue_id"], rows


class _NoDelivery:
    """投递替身：本批测试不关心结果投递（第三批其余测试覆盖）。"""

    async def deliver(self, *a, **kw):  # pragma: no cover - 不应被调用
        raise AssertionError("delivery should not be used")


async def _never_called(*a, **kw):  # pragma: no cover - 断言不应被调用
    raise AssertionError("agent runner should not be called")


def run(coro):
    import asyncio

    return asyncio.run(coro)


# ── 声明校验（任务定义时拦下不自洽的声明）────────────────────

class TestDeclarationValidation:

    def test_flow_requires_story_carrier(self):
        """声明 Flow 却要 binding=none → 拒绝（阶段无处承载）。"""
        with pytest.raises(S.CronError) as exc:
            _mk_job("contradiction", flow=FLOW, story_binding="none")
        assert "Story 承载" in str(exc.value)
        assert S.get_job("contradiction") is None

    def test_binding_requires_flow(self):
        """声明 Story 绑定却不给 Flow → 拒绝（没有阶段模板就没有阶段）。"""
        with pytest.raises(S.CronError) as exc:
            _mk_job("no-flow", story_binding="singleton")
        assert "必须同时声明 Flow" in str(exc.value)

    def test_window_binding_requires_grain(self):
        with pytest.raises(S.CronError) as exc:
            _mk_job("no-grain", flow=FLOW, story_binding="window")
        assert "窗口期" in str(exc.value)

    def test_window_grain_only_for_window_binding(self):
        with pytest.raises(S.CronError) as exc:
            _mk_job("grain-mismatch", flow=FLOW, story_binding="singleton", story_window="week")
        assert "仅适用于绑定模式 window" in str(exc.value)

    def test_unknown_flow_rejected(self):
        with pytest.raises(S.CronError) as exc:
            _mk_job("bad-flow", flow="no-such-flow")
        assert "未知 Flow 模板" in str(exc.value)

    def test_unknown_binding_rejected(self):
        with pytest.raises(S.CronError) as exc:
            _mk_job("bad-binding", flow=FLOW, story_binding="hourly")
        assert "未知 Story 绑定模式" in str(exc.value)

    def test_script_job_cannot_declare_story(self):
        """纯脚本任务不建 Story（§十二）。"""
        with pytest.raises(S.CronError) as exc:
            S.create_job(job_id="script-story", name="x", schedule="* * * * *",
                         job_type="script", command="echo hi", owner=OWNER_A,
                         created_by="cli:t", participation="script", flow=FLOW)
        assert "纯脚本任务不建 Story" in str(exc.value)

    def test_update_revalidates_story_declaration(self):
        """修改任务定义同样要自洽（改 flow 即重新校验）。"""
        job = _mk_job("updatable", flow=FLOW)
        with pytest.raises(S.CronError):
            S.update_job(job["id"], {"story_binding": "window"}, changed_by="cli:t",
                         reason="测试：window 缺粒度")
        updated = S.update_job(job["id"], {"story_binding": "window", "story_window": "month"},
                               changed_by="cli:t", reason="测试：按月滚动")
        assert updated["story_binding"] == "window"
        assert updated["story_window"] == "month"

    def test_steps_only_for_agent_participation(self):
        with pytest.raises(S.CronError) as exc:
            S.create_job(job_id="script-steps", name="x", schedule="* * * * *",
                         job_type="script", command="echo hi", owner=OWNER_A,
                         created_by="cli:t", participation="script",
                         steps=json.dumps([{"title": "a", "assignee": OWNER_B}]))
        assert "智能体参与" in str(exc.value)

    def test_audit_records_story_declaration(self):
        """变更审计里能看到 Story 触发声明（谁改的/改了什么）。"""
        _mk_job("audited", flow=FLOW, story_binding="per_run")
        rows = S.audit_trail("audited")
        created = [r for r in rows if r["field"] == "(created)"]
        assert created and "flow=coding-flow/story=per_run" in created[0]["new_value"]

    def test_orchestration_steps_are_normalized_into_the_job(self):
        job = _mk_job("with-steps", flow=FLOW,
                      steps=json.dumps([
                          {"title": "分析", "assignee": OWNER_A, "body": "分析"},
                          {"title": "写作", "assignee": OWNER_B},
                      ]))
        parsed = O.parse_steps(job["steps"])
        assert [s["title"] for s in parsed] == ["分析", "写作"]
        assert [s["assignee"] for s in parsed] == [OWNER_A, OWNER_B]
