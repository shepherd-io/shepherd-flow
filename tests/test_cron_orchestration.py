"""Cron 第三批行为测试（二）— 多智能体协作 / 静态编排（§五）。

覆盖 ``docs/design/scheduling.md`` §五（多智能体协作）+ §五 5.2（产物传递规范）：

- 步骤与承接者在任务定义时确定（静态编排），依赖由**看板父任务关系**表达
- 步骤间产物传递：上一步的结论 + 结构化产物进下一步任务的正文
- 任一步失败/阻塞/超时 → 结果能定位到「哪一步 / 谁 / 为什么 / 上游是什么」+ Story 背景
- 复用现有机制：看板 + 父子委派 + Story（不新建机制）

手工路径对应 §十四 的「多智能体接力：登记一条『分析 → 写作 → 分发』三步任务 →
三个智能体按依赖顺序执行，产物正确传递」。

模拟承接者说明：真实部署里看板的调度器会把 `ready` 任务派给对应智能体；测试环境
没有 LLM，本文件用 ``_SimulatedDispatcher`` 扮演调度器 + 智能体（把 ready 任务按
依赖顺序做完并写回 summary/metadata），从而验证**编排链路**本身。

Design: docs/design/scheduling.md
"""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path

import pytest

import shepherd.flow.db as flow_db
from shepherd.kanban import data as kanban
from shepherd.cron import orchestration as O
from shepherd.cron import scheduler as S
from shepherd.cron import story_carrier as C
from shepherd.migration_runner import MigrationRunner

FRAMEWORK_ROOT = Path(S.__file__).resolve().parents[3]

OWNER_A = "agent-a"
OWNER_B = "agent-b"
OWNER_C = "agent-c"
SCHEDULER_PROFILE = "scheduler-host"
FLOW = "coding-flow"


# ── fixtures ──────────────────────────────────────────────────

@pytest.fixture(autouse=True)
def _isolated_dbs(monkeypatch, tmp_path):
    runtime = tmp_path / "runtime.db"
    memory = tmp_path / "memory.db"
    flow = tmp_path / "flow.db"
    monkeypatch.setenv("SHEPHERD_HOME", str(tmp_path))
    monkeypatch.setenv("SHEPHERD_RUNTIME_DB_PATH", str(runtime))
    monkeypatch.setenv("SHEPHERD_DB_PATH", str(memory))
    monkeypatch.setenv("SHEPHERD_PROFILE", SCHEDULER_PROFILE)
    monkeypatch.setattr(flow_db, "DB_PATH", str(flow))
    monkeypatch.setattr(flow_db, "FLOW_DB_PATH", str(flow))
    for pid in (OWNER_A, OWNER_B, OWNER_C):
        _make_profile(tmp_path, pid)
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
    (pdir / "profile.env").write_text("", encoding="utf-8")
    return pdir


THREE_STEPS = [
    {"title": "分析", "assignee": OWNER_A, "body": "分析信息，输出要点"},
    {"title": "写作", "assignee": OWNER_B, "body": "把要点写成文档"},
    {"title": "分发", "assignee": OWNER_C, "body": "把文档分发出去"},
]


def _mk_relay_job(job_id: str = "relay-1", **kw) -> dict:
    params = dict(
        name=f"接力 {job_id}",
        schedule="* * * * *",
        job_type="agent",
        owner=OWNER_A,
        created_by="cli:tester",
        participation="agent",
        agent_segment="多智能体接力：分析 → 写作 → 分发",
        prompt="按步骤接力完成",
        flow=FLOW,
        steps=json.dumps(THREE_STEPS, ensure_ascii=False),
    )
    params.update(kw)
    return S.create_job(job_id=job_id, **params)


def run(coro):
    import asyncio

    return asyncio.run(coro)


# ── 模拟调度器 + 智能体 ────────────────────────────────────────

class _SimulatedDispatcher:
    """扮演看板调度器 + 承接智能体：把 ready 任务按顺序做完。

    - 只处理 ``ready`` 且在 ``expect_assignees`` 名单里的任务（依赖顺序由看板父任务
      关系体现：本类按 poll 顺序处理，但编排层是**串行等待**的，所以顺序天然正确）
    - 完成后写 summary / metadata（结构化产物含 artifacts 路径）
    - ``fail_on`` 命中的步骤 → 标记 blocked 并留下 comment（模拟需要人介入）
    """

    def __init__(self, *, fail_on: int | None = None, artifacts: bool = True):
        self.fail_on = fail_on
        self.artifacts = artifacts
        self.seen: list[dict] = []
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def __enter__(self):
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *exc):
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=5)

    def _loop(self):
        processed: set[str] = set()
        while not self._stop.is_set():
            tasks = kanban.list_tasks(status="ready") + kanban.list_tasks(status="todo")
            for task in sorted(tasks, key=lambda t: t.created_at or ""):
                if task.id in processed:
                    continue
                processed.add(task.id)
                self.seen.append({"id": task.id, "title": task.title,
                                  "assignee": task.assignee, "body": task.body or ""})
                index = len(processed)
                if self.fail_on == index:
                    kanban.add_comment(task.id, task.assignee, "外部依赖不可用，需要人处理")
                    kanban.update_task_status(task.id, "blocked")
                    continue
                metadata = {}
                if self.artifacts:
                    metadata = {"artifacts": [f"/tmp/{task.id}.md"],
                                "changed_files": [f"/tmp/{task.id}.md"]}
                kanban.update_task_status(
                    task.id, "done",
                    summary=f"第 {index} 步「{task.title}」完成",
                    metadata=json.dumps(metadata, ensure_ascii=False),
                    completed_at="2026-09-12 10:00:00",
                )
            time.sleep(0.05)


# ── 三步接力（验收 1：产物正确传递）──────────────────────────

class TestRelayPipeline:

    def test_three_step_relay_passes_artifacts_down_the_chain(self):
        """分析 → 写作 → 分发：按依赖顺序执行，步骤间产物正确传递。"""
        job = _mk_relay_job()
        binding = C.resolve_story(job, run_marker="r1")
        ctx = C.build_story_context(job, binding)

        with _SimulatedDispatcher() as dispatcher:
            summary = run(O.run_steps(
                job, O.parse_steps(job["steps"]),
                story_context=ctx, story_id=binding.story_id,
                run_marker="r1", timeout_seconds=20, poll_interval=0.05,
            ))

        seen = dispatcher.seen
        assert [s["assignee"] for s in seen] == [OWNER_A, OWNER_B, OWNER_C], "按声明顺序接力"
        assert "接力完成" in summary and "分发" in summary

        # 看板父任务关系 = 依赖顺序的载体（第 N 步的父 = 第 N-1 步）
        step1, step2, step3 = [kanban.get_task(s["id"]) for s in seen]
        assert step2.parents == [step1.id]
        assert step3.parents == [step2.id]

        # 产物传递（§五 5.2 主通道）：下一步的正文带上一步的结论与产物路径
        assert "上一步产物" in step2.body
        assert step1.summary in step2.body
        assert "/tmp/%s.md" % step1.id in step2.body
        assert "产出物路径" in step2.body
        assert step2.summary in step3.body
        # 第一步没有上游产物
        assert "本步是第一步" in step1.body

        # 每一步都带着 Story 背景与 story_id（跨智能体可追溯）
        for s in seen:
            assert "当前阶段" in s["body"]
            assert f"[story_id: {binding.story_id}]" in s["body"]

        # 看板任务的正文进的是 Story 的载体标识
        assert all(s["title"].startswith("[cron:relay-1] 第 ") for s in seen)

    def test_relay_result_is_written_back_to_the_story(self):
        """整轮接力结束后，结论与进展写回 Story（跨执行延续）。"""
        job = _mk_relay_job("relay-write")
        binding = C.resolve_story(job, run_marker="r1")

        with _SimulatedDispatcher():
            result = run(_sched(job)._run_declared(job))

        assert result["status"] == "ok"
        assert result["story"] == binding.story_id
        assert result["story_writeback"] == "progress_log"
        logs = flow_db.recent_progress_logs(binding.story_id)
        assert logs and "接力完成" in logs[-1]["summary"]
        # 分步结论**完整**写回（不是只留第一步）—— 接力结论是分步累积的，
        # 写回若只留头几步，Story 的「既往结论」就缺了后段，失败无法依据历史分析
        for index, step_title in enumerate(("分析", "写作", "分发"), start=1):
            assert f"第 {index} 步「{step_title}」" in logs[-1]["summary"]
        # Story 延续（§2.3 第 2 条）：第二次执行读得到第一次写回的进展
        assert binding is not None
        ctx = C.build_story_context(dict(S.get_job(job["id"]) or job), binding)
        assert "前因与既往结论" in ctx
        assert "接力完成" in ctx and "第 3 步「分发」" in ctx

    def test_single_agent_segment_ignores_orchestration_when_no_steps(self):
        """未声明 steps → 仍是单次隔离轮次（既有行为不变）。"""
        job = _mk_relay_job("solo", steps=None)
        assert O.parse_steps(job["steps"]) == []

        calls: list[str] = []

        async def _fake(job_dict, handoff=None):
            calls.append("single")
            return "单人完成"

        sched = S.CronScheduler(agent_runner=_fake, delivery=None)
        result = run(sched._run_agent_segment(job, None))
        assert calls == ["single"] and result == "单人完成"


def _sched(job: dict) -> S.CronScheduler:
    return S.CronScheduler(delegate_poll_interval=0.05)


# ── 失败可分析（§2.3 第 3 条：失败要能定位）────────────────────

class TestRelayFailure:

    def test_blocked_step_reports_step_and_story_context(self):
        """某一步被阻塞 → 失败文本定位到步骤 + 上游产物 + Story 背景。"""
        job = _mk_relay_job("relay-blocked")
        binding = C.resolve_story(job, run_marker="r1")
        ctx = C.build_story_context(job, binding)

        with _SimulatedDispatcher(fail_on=2):
            with pytest.raises(O.StepFailed) as exc:
                run(O.run_steps(
                    job, O.parse_steps(job["steps"]),
                    story_context=ctx, story_id=binding.story_id,
                    run_marker="r1", timeout_seconds=20, poll_interval=0.05,
                ))

        text = str(exc.value)
        assert "接力第 2/3 步「写作」" in text
        assert "被阻塞" in text
        assert OWNER_B in text
        assert "上游产物" in text and "分析" in text
        assert "当前阶段" in text, "失败文本带 Story 背景（失败可分析）"

    def test_timeout_step_reports_step_and_budget(self):
        """某一步超时（无承接者）→ 失败定位到步骤，而不是只报「超时」。"""
        job = _mk_relay_job("relay-timeout")
        with pytest.raises(O.StepFailed) as exc:
            run(O.run_steps(
                job, O.parse_steps(job["steps"]),
                timeout_seconds=0.4, poll_interval=0.05,
            ))
        text = str(exc.value)
        assert "接力第 1/3 步「分析」" in text
        assert "超时" in text
        # 任务确实进了看板（超时不是「没派出去」）
        assert len(kanban.list_tasks(assignee=OWNER_A)) == 1

    def test_failed_relay_marks_the_job_failed_with_story_basis(self):
        """整轮失败 → 任务结果为 error，且写回 Story 的阻塞项就是失败依据。"""
        job = _mk_relay_job("relay-fail-job")
        binding = C.resolve_story(job, run_marker="r1")

        with _SimulatedDispatcher(fail_on=1):
            result = run(_sched(job)._run_declared(job))

        assert result["status"] == "error"
        assert "接力第 1/3 步" in result["reason"]
        logs = flow_db.recent_progress_logs(binding.story_id)
        assert logs and "接力第 1/3 步" in C._blockers_text(logs[-1]["blockers"])
        # 下一次执行的上下文里能读到这次失败
        ctx = C.build_story_context(dict(S.get_job(job["id"]) or job), binding)
        assert "前因与既往结论" in ctx and "接力第 1/3 步" in ctx


# ── 声明校验（静态编排的边界）────────────────────────────────

class TestStepsValidation:

    def test_unknown_field_is_rejected(self):
        with pytest.raises(S.CronError) as exc:
            S.create_job(
                job_id="bad-field", name="x", schedule="* * * * *", job_type="agent",
                owner=OWNER_A, created_by="cli:t", participation="agent",
                agent_segment="x", prompt="y",
                steps=json.dumps([{"title": "a", "assignee": OWNER_B, "when": "later"}]),
            )
        assert "未知字段" in str(exc.value)

    def test_step_requires_assignee(self):
        with pytest.raises(S.CronError) as exc:
            S.create_job(
                job_id="no-assignee", name="x", schedule="* * * * *", job_type="agent",
                owner=OWNER_A, created_by="cli:t", participation="agent",
                agent_segment="x", prompt="y",
                steps=json.dumps([{"title": "a"}]),
            )
        assert "缺少承接者" in str(exc.value)

    def test_empty_and_invalid_steps_rejected(self):
        with pytest.raises(S.CronError):
            S.create_job(job_id="empty-steps", name="x", schedule="* * * * *",
                         job_type="agent", owner=OWNER_A, created_by="cli:t",
                         participation="agent", agent_segment="x", prompt="y",
                         steps="[]")
        with pytest.raises(S.CronError) as exc:
            S.create_job(job_id="bad-json", name="x", schedule="* * * * *",
                         job_type="agent", owner=OWNER_A, created_by="cli:t",
                         participation="agent", agent_segment="x", prompt="y",
                         steps="{oops")
        assert "合法 JSON" in str(exc.value)

    def test_too_many_steps_rejected(self):
        steps = [{"title": f"s{i}", "assignee": OWNER_A} for i in range(O.MAX_STEPS + 1)]
        with pytest.raises(S.CronError) as exc:
            S.create_job(job_id="too-many", name="x", schedule="* * * * *",
                         job_type="agent", owner=OWNER_A, created_by="cli:t",
                         participation="agent", agent_segment="x", prompt="y",
                         steps=json.dumps(steps))
        assert "步骤过多" in str(exc.value)

    def test_step_body_flags_missing_upstream(self):
        """上游产物缺失时正文显式标注（不去猜上文）。"""
        body = O.build_step_body(
            {"id": "j", "name": "n", "owner": OWNER_A},
            {"title": "写作", "assignee": OWNER_B},
            index=2, total=3, upstream=None,
        )
        assert "上游产物缺失" in body
        assert "不要猜测上文" in body
