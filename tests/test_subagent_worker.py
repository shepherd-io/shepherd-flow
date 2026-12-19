"""#231-b · gateway 内 subagent worker（定向测试）。

钉住的核心不变量：

1. **只碰自己的 subagent run**：claim 候选必须是 ``kind=subagent`` +
   ``owner_profile == 本 worker 的 profile``；``manual`` / ``cron`` / 别的 profile
   一律不动。
2. **``executor`` 已开放（#231-c）**：候选里出现、可 claim、可执行；默认
   ``worktree_isolation=false`` ⇒ 不建分支，在共享工作区执行（见
   ``tests/test_subagent_worktree.py``）。
3. **显式白名单 · 默认拒绝**：route+冻结权限交集之外的工具**根本不注册**
   （``get_schemas()`` 里没有）；``subagent`` 工具不在任何 route 白名单（depth 有
   服务端校验兜底）。
4. **成功收尾**：``run.result`` + ``finish_attempt(succeeded)`` 同事务；摘要截断到
   ``MAX_RUN_RESULT_CHARS``。
5. **失败不写结果**：异常 / 空结果 / 非 completed 退出 / 结果命中凭据模式 /
   缺 prompt / 非 spawn context_mode ⇒ ``failed`` + 稳定 ``error_code``，**没有**
   ``run.result`` 事件。
6. **取消 = 不写终态**：父 run cancel 后 worker 在步骤边界停手，run/attempt 的
   ``cancelled`` 已是 ``cancel_run`` 写成的事实；worker 不覆盖、不写结果。
7. **租约**：过期后被别的 worker reclaim 接管（新 attempt）；旧 attempt 的结果写
   入一律被拒（``stale_attempt``，不会双写）；心跳发现 ``stale_attempt`` 即标记
   ``lease_lost`` 并停下。
8. **默认 runner 走现有 agent loop**：fresh 空白上下文（无父对话）、按 route 收窄
   工具表（模型只看到白名单）且步骤边界落 ``run.progress``。
9. **配置与接线**：``deployment.subagent_worker.{enabled,max_concurrent}`` 默认
   ``true / 3``；``run_feishu.py`` 启动期调 ``start_subagent_worker``。
"""

from __future__ import annotations

import asyncio
import inspect
import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from shepherd.flow import agent_branch_store as store
from shepherd.flow import agent_run_lifecycle as lifecycle
from shepherd.flow import db as flow_db
from shepherd.gateway import subagent_worker as sw
from shepherd.gateway.subagent_worker import (
    CODE_EMPTY_RESULT,
    CODE_EXECUTION_FAILED,
    CODE_PROMPT_MISSING,
    CODE_RESULT_SECRET,
    SubagentJob,
    SubagentWorker,
    RunnerResult,
    RunHooks,
    allowed_tools,
    build_route_registry,
    start_subagent_worker,
    worker_settings,
)
from shepherd.tools import subagent
from shepherd.tools.subagent import handler as subagent_handler

PROFILE = "test-profile"


# ── 夹具与小工具 ──────────────────────────────────────────────────────────


@pytest.fixture()
def flow(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    """独立 flow.db（真实 ensure_schema），并把 worker / 工具指向它。"""
    path = tmp_path / "flow.db"
    flow_db.ensure_schema(str(path))
    monkeypatch.setattr(flow_db, "DB_PATH", str(path), raising=False)
    monkeypatch.setattr(flow_db, "FLOW_DB_PATH", str(path), raising=False)
    subagent.reset_run_context()
    try:
        yield str(path)
    finally:
        subagent.reset_run_context()


def _conn(path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    return conn


def _tx(path: str) -> sqlite3.Connection:
    conn = _conn(path)
    conn.execute("BEGIN IMMEDIATE")
    return conn


def _get_run(path: str, run_id: str) -> dict | None:
    conn = _conn(path)
    try:
        run = store.get_run(conn, run_id)
    finally:
        conn.close()
    return dict(run) if run is not None else None


def _events(path: str, run_id: str, event_type: str | None = None) -> list[dict]:
    conn = _conn(path)
    try:
        sql = "SELECT * FROM agent_events WHERE run_id = ?"
        args: tuple = (run_id,)
        if event_type is not None:
            sql += " AND event_type = ?"
            args = (run_id, event_type)
        rows = conn.execute(sql + " ORDER BY seq", args).fetchall()
    finally:
        conn.close()
    return [{**dict(row), "payload": json.loads(row["payload_json"] or "{}")} for row in rows]


def _parent_run(
    path: str,
    *,
    uid: str = "u1",
    owner_profile: str = PROFILE,
    claim: bool = True,
    now_ms: int = 1000,
) -> dict:
    conn = _tx(path)
    created = lifecycle.create_run(
        conn, viewer_uid=uid, owner_profile=owner_profile, now_ms=now_ms
    )
    run = created["run"]
    if claim:
        run = lifecycle.claim_run(
            conn, viewer_uid=uid, run_id=run["run_id"], worker_id="w-parent", now_ms=now_ms + 100
        )["run"]
    conn.commit()
    conn.close()
    return run


def _spawn_tool(
    path: str, parent: dict, *, route: str = "reviewer", prompt: str = "review this diff", uid: str = "u1"
) -> str:
    """经**真入口**（subagent 工具 handler）建一条子 run，返回 run_id。"""
    subagent.set_run_context(
        run_id=parent["run_id"], owner_uid=uid, owner_profile=parent.get("owner_profile") or ""
    )
    out = json.loads(
        asyncio.run(subagent_handler(action="spawn", route=route, prompt=prompt))
    )
    assert out.get("run_id"), out
    return str(out["run_id"])


def _call_tool(**params: Any) -> dict:
    return json.loads(asyncio.run(subagent_handler(**params)))


def _executor_run(path: str, parent: dict) -> str:
    """造一条 ``role=executor`` 的 subagent run（#231-a 的 executor 闸门拒走工具入口）。"""
    conn = _tx(path)
    run = store.create_run(
        conn,
        kind=lifecycle.SUBAGENT_KIND,
        trigger_kind=lifecycle.SUBAGENT_KIND,
        role="executor",
        owner_profile=PROFILE,
        owner_uid="u1",
        parent_run_id=parent["run_id"],
        route_id="builtin:executor",
        now_ms=1500,
    )
    conn.commit()
    conn.close()
    return str(run["run_id"])


def _cron_run(path: str, *, owner_profile: str = PROFILE) -> str:
    conn = _tx(path)
    created = lifecycle.create_cron_run(
        conn,
        job_id="cron-job-1",
        owner_profile=owner_profile,
        trigger_kind="scheduled",
        run_marker="marker-1",
        now_ms=1600,
    )
    conn.commit()
    conn.close()
    return str(created["run"]["run_id"])


def _fake_runner(text: str = "LGTM: looks good", exit_reason: str = "completed"):
    """可替换执行体：记录每个 job；按给定文本/退出原因返回。"""
    seen: list[SubagentJob] = []

    async def runner(job: SubagentJob, hooks: RunHooks) -> RunnerResult:
        seen.append(job)
        return RunnerResult(text=text, exit_reason=exit_reason)

    return runner, seen


class Clock:
    """可推进的时钟（毫秒）。"""

    def __init__(self, start: int = 5_000) -> None:
        self.value = int(start)

    def __call__(self) -> int:
        return self.value

    def advance(self, ms: int) -> None:
        self.value += int(ms)


def _run(coro):
    return asyncio.run(coro)


# ── 1. 候选隔离：只 claim 自己的 subagent run ─────────────────────────────


def test_claims_only_own_profile_subagent_runs(flow: str) -> None:
    parent = _parent_run(flow, owner_profile=PROFILE)
    child = _spawn_tool(flow, parent, route="reviewer", prompt="review the diff")

    # 别的 profile 的子 run（同名 route）
    other_parent = _parent_run(flow, owner_profile="other-profile")
    other_child = _spawn_tool(
        flow, other_parent, route="reviewer", prompt="other profile task"
    )

    # manual run（本 profile）与 cron run（本 profile）
    conn = _tx(flow)
    manual = lifecycle.create_run(
        conn, viewer_uid="u1", owner_profile=PROFILE, now_ms=1700
    )["run"]
    conn.commit()
    conn.close()
    cron_id = _cron_run(flow, owner_profile=PROFILE)

    runner, seen = _fake_runner("reviewed: no issues")
    worker = SubagentWorker(PROFILE, worker_id="w-test", runner=runner)
    results = _run(worker.run_once())

    assert [r["run_id"] for r in results] == [child]
    assert results[0]["outcome"] == "succeeded"
    assert [j.run_id for j in seen] == [child]

    assert _get_run(flow, child)["status"] == "succeeded"
    # 别人家的 / manual / cron 都原封不动
    assert _get_run(flow, other_child)["status"] == "queued"
    assert _get_run(flow, manual["run_id"])["status"] == "queued"
    assert _get_run(flow, cron_id)["status"] == "queued"
    assert worker.candidate_run_ids() == []


def test_claim_job_facts_come_from_run_and_route_snapshot(flow: str) -> None:
    parent = _parent_run(flow)
    prompt = "review src/shepherd/flow/agent_run_lifecycle.py for race conditions"
    child = _spawn_tool(flow, parent, route="reviewer", prompt=prompt)
    runner, seen = _fake_runner("ok")
    _run(SubagentWorker(PROFILE, worker_id="w-test", runner=runner).run_once())
    job = seen[0]
    assert job.run_id == child
    assert job.route == "reviewer"
    assert job.prompt == prompt
    assert job.context_mode == "spawn"
    assert job.owner_profile == PROFILE
    assert job.owner_uid == "u1"
    # 冻结权限来自 route 快照：reviewer = read-only
    assert job.permissions == ("read",)
    # 模型来自 route 快照（reviewer 的 llm_model），非空
    assert job.llm_model


# ── 2. executor 已开放：可 claim、可执行（#231-c）────────────────────────


def test_executor_route_is_claimable_and_executes(flow: str) -> None:
    parent = _parent_run(flow)
    exec_run = _spawn_tool(flow, parent, route="executor", prompt="edit src/a.py")
    runner, seen = _fake_runner("edited src/a.py")
    worker = SubagentWorker(PROFILE, worker_id="w-test", runner=runner)

    assert worker.candidate_run_ids() == [exec_run]
    job = worker.claim(exec_run)
    assert job is not None
    assert job.route == "executor"
    assert job.permissions == ("exec", "read", "write")
    # worktree_isolation 默认 false ⇒ 没绑 branch，在共享工作区执行
    assert job.branch_id == ""
    out = _run(worker.execute(job))
    assert out["outcome"] == "succeeded"
    assert "branch_id" not in out
    assert [j.run_id for j in seen] == [exec_run]
    assert _get_run(flow, exec_run)["status"] == "succeeded"


# ── 3. 显式白名单 · 默认拒绝 ──────────────────────────────────────────────


def test_route_registries_are_explicit_whitelists(flow: str) -> None:
    reviewer = [s["name"] for s in build_route_registry("reviewer", ("read",)).get_schemas()]
    researcher = [
        s["name"] for s in build_route_registry("researcher", ("read",)).get_schemas()
    ]
    assert reviewer == ["read_file", "search_files"]
    assert researcher == ["read_file", "search_files", "web_search"]
    # 写 / 执行 / 通信 / 嵌套子代理：全部不在只读 route 白名单里
    for banned in (
        "write_file",
        "patch_tool",
        "terminal",
        "process",
        "send_message",
        "db_query",
        "session_search",
        "subagent",
        "cron",
        "issue",
        "project",
    ):
        assert banned not in reviewer
        assert banned not in researcher


def test_registry_denies_by_default_without_permissions(flow: str) -> None:
    for route in ("reviewer", "researcher", "executor"):
        assert allowed_tools(route) == ()
        assert allowed_tools(route, ()) == ()
        assert build_route_registry(route, ()).get_schemas() == []
    # 未知 route：即使权限齐全也没有工具
    assert allowed_tools("", ("read",)) == ()
    assert allowed_tools("nope", ("read", "write", "exec")) == ()
    # executor 的权限是 read + write + exec：只有齐全才拿到全部白名单工具
    assert allowed_tools("executor", ("read",)) == (
        "read_file",
        "search_files",
        "web_search",
    )
    assert allowed_tools("executor", ("read", "write", "exec")) == (
        "read_file",
        "search_files",
        "web_search",
        "write_file",
        "patch_tool",
        "terminal",
        "process",
    )


def test_hard_call_to_unregistered_tool_fails_and_is_recorded(flow: str) -> None:
    registry = build_route_registry("reviewer", ("read",))
    out = _run(registry.execute("write_file", {"path": "x.txt", "content": "x"}))
    assert isinstance(out, str) and "not registered" in out.lower()
    records = registry.get_tool_call_records()
    assert records and records[-1].tool_name == "write_file"
    assert records[-1].success is False


def _raw_reviewer_run(
    path: str, parent: dict, *, prompt: str | None = "review this diff", context_mode: str = "spawn"
) -> str:
    """直接造一条 ``kind=subagent`` 的 reviewer run（绕开工具面闸门：用于「异常数据」用例）。

    ``prompt=None`` ⇒ **不写** ``run.prompt`` 事件（缺失输入）；
    ``context_mode`` 可写任意值（模拟 create 闸门被绕过的旧数据）。
    """
    conn = _tx(path)
    run = store.create_run(
        conn,
        kind=lifecycle.SUBAGENT_KIND,
        trigger_kind=lifecycle.SUBAGENT_KIND,
        role="reviewer",
        owner_profile=PROFILE,
        owner_uid="u1",
        parent_run_id=parent["run_id"],
        route_id="builtin:reviewer",
        route_snapshot={"permissions": ["read"], "description": "read-only review"},
        llm_model="deepseek-flash",
        now_ms=1800,
    )
    if prompt is not None:
        store.append_event(
            conn,
            str(run["run_id"]),
            lifecycle.EVENT_RUN_PROMPT,
            actor_uid="u1",
            payload={"prompt": prompt, "chars": len(prompt), "context_mode": context_mode},
            now_ms=1800,
            commit=False,
        )
    conn.commit()
    conn.close()
    return str(run["run_id"])


# ── 4. 成功收尾：结果 + 终态；失败收尾：不写结果 ─────────────────────────


def test_success_writes_result_and_terminal_state_with_progress(flow: str) -> None:
    parent = _parent_run(flow)
    child = _spawn_tool(flow, parent, route="reviewer", prompt="review this diff")
    answer = "LGTM — one nit: rename `_x` to `_w`."
    runner, _ = _fake_runner(answer)
    worker = SubagentWorker(PROFILE, worker_id="w-test", runner=runner)
    results = _run(worker.run_once())

    assert results == [{"run_id": child, "outcome": "succeeded"}]
    run = _get_run(flow, child)
    assert run["status"] == "succeeded"
    result_events = _events(flow, child, lifecycle.EVENT_RUN_RESULT)
    assert len(result_events) == 1
    assert result_events[0]["payload"]["summary"] == answer
    assert result_events[0]["payload"]["chars"] == len(answer)
    # 成功后有 run.succeeded 事件，没有 error 事件
    assert len(_events(flow, child, lifecycle.EVENT_RUN_SUCCEEDED)) == 1
    assert _events(flow, child, lifecycle.EVENT_RUN_FAILED) == []
    # 步骤边界：started 至少一条进度
    steps = [e["payload"]["step"] for e in _events(flow, child, lifecycle.EVENT_RUN_PROGRESS)]
    assert "started" in steps
    # 结果文本可经工具面 wait 取回（真入口闭环）
    subagent.set_run_context(run_id=parent["run_id"], owner_uid="u1", owner_profile=PROFILE)
    waited = _call_tool(action="wait", run_id=child, wait_s=0.2)
    assert waited["status"] == "succeeded"
    assert waited["summary"] == answer
    assert _call_tool(action="result", run_id=child)["summary"] == answer


def test_result_is_clipped_to_max_chars(flow: str) -> None:
    parent = _parent_run(flow)
    child = _spawn_tool(flow, parent, route="reviewer", prompt="review this diff")
    long_text = "a" * (lifecycle.MAX_RUN_RESULT_CHARS + 500)
    runner, _ = _fake_runner(long_text)
    _run(SubagentWorker(PROFILE, worker_id="w-test", runner=runner).run_once())
    result_events = _events(flow, child, lifecycle.EVENT_RUN_RESULT)
    assert len(result_events[0]["payload"]["summary"]) == lifecycle.MAX_RUN_RESULT_CHARS
    assert result_events[0]["payload"]["chars"] == lifecycle.MAX_RUN_RESULT_CHARS


def test_runner_exception_is_failure_without_result(flow: str) -> None:
    parent = _parent_run(flow)
    child = _spawn_tool(flow, parent, route="reviewer", prompt="review this diff")

    async def boom(job: SubagentJob, hooks: RunHooks) -> str:
        raise RuntimeError("model exploded")

    worker = SubagentWorker(PROFILE, worker_id="w-test", runner=boom)
    results = _run(worker.run_once())
    assert results[0]["outcome"] == "failed"
    assert results[0]["error_code"] == CODE_EXECUTION_FAILED
    run = _get_run(flow, child)
    assert run["status"] == "failed"
    assert run["error_code"] == CODE_EXECUTION_FAILED
    assert "model exploded" in (run["error_summary"] or "")
    assert _events(flow, child, lifecycle.EVENT_RUN_RESULT) == []


@pytest.mark.parametrize(
    ("raw", "code"),
    [
        (RunnerResult(text="", exit_reason="completed"), CODE_EMPTY_RESULT),
        (RunnerResult(text="   \n ", exit_reason="completed"), CODE_EMPTY_RESULT),
        (RunnerResult(text="", exit_reason="empty_content"), CODE_EMPTY_RESULT),
        (RunnerResult(text="partial", exit_reason="max_turns"), CODE_EXECUTION_FAILED),
        (RunnerResult(text="partial", exit_reason="interrupted"), CODE_EXECUTION_FAILED),
    ],
)
def test_abnormal_exit_or_empty_result_fails_without_result(
    flow: str, raw: RunnerResult, code: str
) -> None:
    parent = _parent_run(flow)
    child = _spawn_tool(flow, parent, route="reviewer", prompt="review this diff")

    async def runner(job: SubagentJob, hooks: RunHooks) -> RunnerResult:
        return raw

    results = _run(SubagentWorker(PROFILE, worker_id="w-test", runner=runner).run_once())
    assert results[0]["outcome"] == "failed"
    assert results[0]["error_code"] == code
    assert _get_run(flow, child)["status"] == "failed"
    assert _events(flow, child, lifecycle.EVENT_RUN_RESULT) == []


def test_result_matching_secret_pattern_is_rejected(flow: str) -> None:
    parent = _parent_run(flow)
    child = _spawn_tool(flow, parent, route="reviewer", prompt="review this diff")
    leaked = "token: abc123456"
    runner, _ = _fake_runner(leaked)
    results = _run(SubagentWorker(PROFILE, worker_id="w-test", runner=runner).run_once())
    assert results[0]["outcome"] == "failed"
    assert results[0]["error_code"] == CODE_RESULT_SECRET
    run = _get_run(flow, child)
    assert run["status"] == "failed"
    assert run["error_code"] == CODE_RESULT_SECRET
    # 凭据命中的结果文本绝不落库
    assert _events(flow, child, lifecycle.EVENT_RUN_RESULT) == []
    dumped = json.dumps(_events(flow, child))
    assert "abc123456" not in dumped


def test_missing_prompt_fails_without_running(flow: str) -> None:
    parent = _parent_run(flow)
    child = _raw_reviewer_run(flow, parent, prompt=None)
    runner, seen = _fake_runner()
    results = _run(SubagentWorker(PROFILE, worker_id="w-test", runner=runner).run_once())
    assert results[0]["outcome"] == "failed"
    assert results[0]["error_code"] == CODE_PROMPT_MISSING
    assert seen == []
    assert _get_run(flow, child)["status"] == "failed"
    assert _events(flow, child, lifecycle.EVENT_RUN_RESULT) == []


def test_non_spawn_context_mode_is_rejected(flow: str) -> None:
    parent = _parent_run(flow)
    child = _raw_reviewer_run(flow, parent, prompt="review this diff", context_mode="fork")
    runner, seen = _fake_runner()
    results = _run(SubagentWorker(PROFILE, worker_id="w-test", runner=runner).run_once())
    assert results[0]["outcome"] == "failed"
    assert results[0]["error_code"] == lifecycle.CODE_SUBAGENT_CONTEXT_MODE_UNSUPPORTED
    assert seen == []
    assert _events(flow, child, lifecycle.EVENT_RUN_RESULT) == []


# ── 5. 取消：step boundary 停手，不写终态 ────────────────────────────────


def test_cancel_mid_run_writes_no_terminal_state(flow: str) -> None:
    parent = _parent_run(flow)
    child = _spawn_tool(flow, parent, route="reviewer", prompt="review this diff")
    subagent.set_run_context(run_id=parent["run_id"], owner_uid="u1", owner_profile=PROFILE)
    observed: dict[str, Any] = {}

    async def runner(job: SubagentJob, hooks: RunHooks) -> RunnerResult:
        cancelled = json.loads(await subagent_handler(action="cancel", run_id=job.run_id))
        observed["cancel_tool"] = cancelled.get("status")
        observed["hooks_interrupt"] = hooks.interrupt_reason()
        hooks.progress("after-cancel", "step boundary check")
        return RunnerResult(text="partial answer after cancel", exit_reason="completed")

    worker = SubagentWorker(PROFILE, worker_id="w-test", runner=runner)
    results = _run(worker.run_once())
    assert results == [{"run_id": child, "outcome": "cancelled"}]
    assert observed["cancel_tool"] == "cancelled"
    assert observed["hooks_interrupt"] == "cancelled"
    run = _get_run(flow, child)
    assert run["status"] == "cancelled"
    # worker 不写结果 / 不写 failed 终态
    assert _events(flow, child, lifecycle.EVENT_RUN_RESULT) == []
    assert _events(flow, child, lifecycle.EVENT_RUN_FAILED) == []
    # 取消之后不再写进度（progress 需要 live attempt；已终态 ⇒ 被拒、静默跳过）
    steps = [e["payload"]["step"] for e in _events(flow, child, lifecycle.EVENT_RUN_PROGRESS)]
    assert "after-cancel" not in steps
    # attempt 保持 cancelled
    conn = _conn(flow)
    attempts = conn.execute(
        "SELECT status FROM agent_attempts WHERE run_id = ?", (child,)
    ).fetchall()
    conn.close()
    assert [a["status"] for a in attempts] == ["cancelled"]


# ── 6. 租约：过期接管 / 陈旧 attempt 不能双写 / 心跳发现丢租约 ────────────


def test_expired_lease_is_reclaimed_and_stale_attempt_cannot_overwrite(flow: str) -> None:
    clock = Clock(100_000)
    parent = _parent_run(flow, now_ms=1000)
    child = _spawn_tool(flow, parent, route="reviewer", prompt="review this diff")

    old_runner, old_seen = _fake_runner("from old attempt")
    worker_a = SubagentWorker(
        PROFILE, worker_id="w-a", runner=old_runner, clock=clock, heartbeat_interval=60.0
    )
    job_a = worker_a.claim(child)
    assert job_a is not None
    assert _get_run(flow, child)["status"] == "running"

    # 另一个 worker 在租约未过期时抢：claim 不到
    new_runner, new_seen = _fake_runner("from new attempt")
    worker_b = SubagentWorker(
        PROFILE, worker_id="w-b", runner=new_runner, clock=clock, heartbeat_interval=60.0
    )
    assert worker_b.claim(child) is None
    assert worker_b.candidate_run_ids() == []

    # 租约过期（90s + 1）⇒ B 的候选里出现该 run，reclaim 成功并接管执行
    clock.advance(lifecycle.LEASE_MS + 1000)
    assert worker_b.candidate_run_ids() == [child]
    results = _run(worker_b.run_once())
    assert results == [{"run_id": child, "outcome": "succeeded"}]
    assert [j.run_id for j in new_seen] == [child]
    assert new_seen[0].attempt_id != job_a.attempt_id
    assert _get_run(flow, child)["status"] == "succeeded"
    assert _events(flow, child, lifecycle.EVENT_RUN_RESULT)[0]["payload"]["summary"] == (
        "from new attempt"
    )

    # 旧 attempt 现在再收尾：stale_attempt ⇒ 不写结果、不覆盖终态
    outcome = _run(worker_a.execute(job_a))
    assert outcome["outcome"] == "stale_attempt"
    assert old_seen and old_seen[0].run_id == child
    assert _events(flow, child, lifecycle.EVENT_RUN_RESULT)[0]["payload"]["summary"] == (
        "from new attempt"
    )
    assert len(_events(flow, child, lifecycle.EVENT_RUN_RESULT)) == 1
    assert len(_events(flow, child, lifecycle.EVENT_RUN_SUCCEEDED)) == 1
    assert _get_run(flow, child)["status"] == "succeeded"


def test_heartbeat_marks_lease_lost_on_stale_attempt(flow: str) -> None:
    clock = Clock(100_000)
    parent = _parent_run(flow, now_ms=1000)
    child = _spawn_tool(flow, parent, route="reviewer", prompt="review this diff")

    worker_a = SubagentWorker(
        PROFILE, worker_id="w-a", runner=_fake_runner("x")[0], clock=clock,
        heartbeat_interval=0.01,
    )
    job_a = worker_a.claim(child)
    assert job_a is not None
    hooks = RunHooks(worker_a, job_a)

    async def scenario() -> None:
        clock.advance(lifecycle.LEASE_MS + 1000)
        # 心跳打得比 lease 晚 ⇒ stale_attempt ⇒ mark_lease_lost + 循环退出
        await asyncio.wait_for(worker_a._heartbeat_loop(job_a, hooks), timeout=2.0)

    _run(scenario())
    assert hooks.lease_lost is True
    assert hooks.interrupt_reason() == "lease_lost"


def test_two_workers_claiming_same_queued_run_only_one_wins(flow: str) -> None:
    clock = Clock(100_000)
    parent = _parent_run(flow, now_ms=1000)
    child = _spawn_tool(flow, parent, route="reviewer", prompt="review this diff")
    worker_a = SubagentWorker(PROFILE, worker_id="w-a", runner=_fake_runner("x")[0], clock=clock)
    worker_b = SubagentWorker(PROFILE, worker_id="w-b", runner=_fake_runner("x")[0], clock=clock)
    job_a = worker_a.claim(child)
    assert job_a is not None
    assert worker_b.claim(child) is None
    # 只有 A 的 attempt 是 active
    conn = _conn(flow)
    rows = conn.execute(
        "SELECT attempt_id, status FROM agent_attempts WHERE run_id = ?", (child,)
    ).fetchall()
    conn.close()
    assert [(r["attempt_id"], r["status"]) for r in rows] == [(job_a.attempt_id, "active")]


# ── 7. 默认 runner：现有 agent loop + fresh 上下文 + 收窄工具表 ───────────


class _ScriptedLLM:
    """替身 LLM：第一轮要求调 ``read_file``，第二轮给出最终文本。"""

    instances: list["_ScriptedLLM"] = []

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        self.calls: list[dict[str, Any]] = []
        self.tools_seen: list[list[str]] = []
        self.config: dict[str, Any] = {}
        _ScriptedLLM.instances.append(self)

    @classmethod
    def from_merged_config(cls, config: dict[str, Any], profile: Any = None) -> "_ScriptedLLM":
        inst = cls.__new__(cls)
        cls.__init__(inst)
        inst.config = dict(config or {})
        return inst

    def add_tool_result(self, *args: Any, **kwargs: Any) -> None:
        pass

    async def chat(self, messages: list[dict[str, Any]], tools: list[dict[str, Any]] | None = None, system: Any = None, **kwargs: Any):
        self.calls.append({"messages": [dict(m) for m in messages], "system": system})
        self.tools_seen.append(
            [(t.get("name") or (t.get("function") or {}).get("name")) for t in (tools or [])]
        )
        if len(self.calls) == 1:
            return {
                "content": "",
                "tool_calls": [
                    {
                        "id": "call-1",
                        "name": "read_file",
                        "input": {"path": str(Path(__file__).resolve())},
                    }
                ],
                "finish_reason": "tool_calls",
                "usage": {"input_tokens": 10, "output_tokens": 5},
            }
        return {
            "content": "FINAL: reviewed the file; one nit on naming.",
            "tool_calls": [],
            "finish_reason": "stop",
            "usage": {"input_tokens": 10, "output_tokens": 5},
        }


def _patch_default_runner(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> type:
    from shepherd.core import loop as core_loop
    from shepherd import config_loader

    _ScriptedLLM.instances = []
    monkeypatch.setattr(core_loop, "LLM", _ScriptedLLM)
    monkeypatch.setattr(
        config_loader,
        "load_profile_config",
        lambda profile, **kw: {
            "model": {"default": "not-the-route-model", "api_key": "k", "base_url": "http://x"},
            "max_turns": 6,
            "learning": {"enabled": False},
            "cron_enabled": False,
        },
        raising=False,
    )
    return _ScriptedLLM


def test_default_runner_runs_fresh_context_with_narrow_tools(
    flow: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _patch_default_runner(monkeypatch, tmp_path)
    parent = _parent_run(flow)
    prompt = "Review src/shepherd/flow/agent_run_lifecycle.py"
    child = _spawn_tool(flow, parent, route="reviewer", prompt=prompt)
    worker = SubagentWorker(PROFILE, worker_id="w-test")  # 默认 runner
    results = _run(worker.run_once())

    assert results == [{"run_id": child, "outcome": "succeeded"}], results
    assert _get_run(flow, child)["status"] == "succeeded"
    assert _events(flow, child, lifecycle.EVENT_RUN_RESULT)[0]["payload"]["summary"].startswith(
        "FINAL: reviewed the file"
    )

    llm = _ScriptedLLM.instances[0]
    # ① 收窄工具表：模型只看到白名单里的工具（没有 write_file / terminal / subagent）
    assert llm.tools_seen[0] == ["read_file", "search_files"]
    # ② fresh 空白上下文：system 只说子智能体规则，messages 里没有父对话/父任务
    first_messages = llm.calls[0]["messages"]
    system_value = llm.calls[0]["system"]
    system_text = (
        system_value
        if isinstance(system_value, str)
        else json.dumps(system_value, ensure_ascii=False)
    )
    assert "subagent" in system_text.lower()
    assert "reviewer" in system_text
    user_texts = [str(m.get("content") or "") for m in first_messages if m.get("role") == "user"]
    assert any(prompt in t for t in user_texts)
    assert not any("parent" in t.lower() and prompt not in t for t in user_texts)
    # ③ 模型用 route 冻结快照的 llm_model（不是 profile 的默认模型）
    expected_model = _get_run(flow, child)["llm_model"]
    assert expected_model and expected_model != "not-the-route-model"
    assert llm.config.get("model", {}).get("default") == expected_model
    # ④ 步骤边界落 run.progress（工具名步骤，无 CoT / 参数）
    progress = _events(flow, child, lifecycle.EVENT_RUN_PROGRESS)
    steps = [e["payload"]["step"] for e in progress]
    assert "tool:read_file" in steps
    assert "tool:read_file:done" in steps
    done_summary = next(
        e["payload"]["summary"] for e in progress if e["payload"]["step"] == "tool:read_file:done"
    )
    assert done_summary.startswith("read_file")


# ── 8. 配置 / 接线 / 生命周期 ────────────────────────────────────────────


def test_worker_settings_defaults_and_overrides() -> None:
    assert worker_settings(None) == (False, sw.DEFAULT_CONCURRENCY)
    assert worker_settings({}) == (False, sw.DEFAULT_CONCURRENCY)
    assert worker_settings({"deployment": {}}) == (True, sw.DEFAULT_CONCURRENCY)
    assert worker_settings({"deployment": {"subagent_worker": {}}}) == (
        True,
        sw.DEFAULT_CONCURRENCY,
    )
    assert worker_settings(
        {"deployment": {"subagent_worker": {"enabled": False, "max_concurrent": 5}}}
    ) == (False, 5)
    # 坏的 max_concurrent（bool / 0 / 负数 / 字符串）⇒ 回退默认值，不抛错
    for bad in (True, 0, -3, "5", None):
        assert worker_settings(
            {"deployment": {"subagent_worker": {"max_concurrent": bad}}}
        ) == (True, sw.DEFAULT_CONCURRENCY)


def test_default_config_declares_subagent_worker() -> None:
    from shepherd import config_loader

    defaults = getattr(config_loader, "DEFAULT_CONFIG", None)
    assert isinstance(defaults, dict)
    block = (defaults.get("deployment") or {}).get("subagent_worker") or {}
    assert block.get("enabled") is True
    assert block.get("max_concurrent") == sw.DEFAULT_CONCURRENCY == 3


def test_schema_declares_subagent_worker_keys() -> None:
    from shepherd import config_schema

    schema = config_schema.CONFIG_SCHEMA
    assert schema["deployment.subagent_worker.enabled"].type == "bool"
    max_key = schema["deployment.subagent_worker.max_concurrent"]
    assert max_key.type == "int"
    assert max_key.min == 1


def test_start_subagent_worker_disabled_returns_none() -> None:
    assert start_subagent_worker(PROFILE, None) is None
    assert (
        start_subagent_worker(
            PROFILE, {"deployment": {"subagent_worker": {"enabled": False}}}
        )
        is None
    )


def test_gateway_startup_wires_subagent_worker() -> None:
    gateway_dir = Path(inspect.getfile(sw)).parent
    text = (gateway_dir / "run_feishu.py").read_text(encoding="utf-8")
    assert "start_subagent_worker" in text
    assert "_start_subagent_worker(PROFILE, _profile_config)" in text


def test_background_loop_claims_executes_and_stops(flow: str) -> None:
    clock = Clock(100_000)
    parent = _parent_run(flow, now_ms=1000)
    child = _spawn_tool(flow, parent, route="reviewer", prompt="review this diff")
    runner, seen = _fake_runner("background done")
    worker = SubagentWorker(
        PROFILE, worker_id="w-bg", runner=runner, poll_interval=0.01, clock=clock
    )

    async def scenario() -> None:
        worker.start()
        try:
            for _ in range(200):
                if _get_run(flow, child)["status"] in ("succeeded", "failed", "cancelled"):
                    break
                await asyncio.sleep(0.01)
            assert _get_run(flow, child)["status"] == "succeeded"
            await worker.stop(timeout=2.0)
            # 停止后不再 claim 新 run
            later_parent = _parent_run(flow, now_ms=2000)
            subagent.set_run_context(
                run_id=later_parent["run_id"], owner_uid="u1", owner_profile=PROFILE
            )
            out = json.loads(
                await subagent_handler(action="spawn", route="reviewer", prompt="later task")
            )
            later = out["run_id"]
            await asyncio.sleep(0.1)
            assert _get_run(flow, later)["status"] == "queued"
        finally:
            await worker.stop(timeout=0.5)

    _run(scenario())
    assert _events(flow, child, lifecycle.EVENT_RUN_RESULT)[0]["payload"]["summary"] == (
        "background done"
    )
    assert [j.run_id for j in seen] == [child]
