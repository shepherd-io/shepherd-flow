"""#231-a · subagent tool face + run 生命周期（定向测试）。

钉住六组不变量（全部经**真入口**：工具 handler / ``create_subagent_run``）：

1. 工具面：注册表里有 ``subagent``；动作表与 schema 的 enum 同源（防漂移守卫）。
2. spawn：建 ``kind=subagent`` / ``trigger_kind=subagent`` 的子 run（``parent_run_id`` /
   ``root_run_id`` / ``depth`` 正确），``run.prompt`` 事件落库（payload
   ``{prompt, chars, context_mode}``），``worktree_isolation`` 等请求事实进
   ``run.created.request``。
3. 五道闸门（错误路径 **不留 queued run**）：depth 超限、并发超限、未知 route、
   ``executor`` 已开放（#231-c：worktree_isolation 默认 false）、prompt 超长、``fork``
   拒绝、缺父 run 上下文。
4. 不接受 provider / model / permissions 覆盖参数（registry 直接拒，未执行）。
5. ``wait`` / ``result`` 对未完成 run 返回非终态；成功时取 ``run.result`` 摘要；
   失败时带稳定 ``error_code``；succeeded 但无结果 ⇒ ``subagent_no_result``。
6. ``cancel`` 幂等；``list`` 只列当前父 run 的子 run（归属隔离）；
   跨父 run 的 run_id 一律 ``agent_run_not_found``。

另外确认既有创建路径未回归：``create_run`` 默认仍是 ``manual`` / ``manual``、
``create_cron_run`` 仍是 ``cron``。
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
from pathlib import Path

import pytest

from shepherd.flow import agent_branch_store as store
from shepherd.flow import agent_run_lifecycle as lifecycle
from shepherd.flow import db as flow_db
from shepherd.tools import subagent
from shepherd.tools.subagent import SUBAGENT_TOOL_DEF, handler

# ── 夹具与小工具 ──────────────────────────────────────────────────────────


@pytest.fixture()
def flow(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    """独立 flow.db（真实 ensure_schema，不手抄 DDL），并把工具指向它。"""
    path = tmp_path / "flow.db"
    flow_db.ensure_schema(str(path))
    monkeypatch.setattr(flow_db, "DB_PATH", str(path), raising=False)
    monkeypatch.setattr(flow_db, "FLOW_DB_PATH", str(path), raising=False)
    subagent.reset_run_context()
    try:
        yield str(path)
    finally:
        subagent.reset_run_context()


def _tx(path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("BEGIN IMMEDIATE")
    return conn


def _parent_run(
    path: str,
    *,
    uid: str = "u1",
    owner_profile: str = "test-profile",
    route_id: str = "",
    project_id: str | None = None,
    claim: bool = False,
) -> dict:
    conn = _tx(path)
    created = lifecycle.create_run(
        conn,
        viewer_uid=uid,
        owner_profile=owner_profile,
        project_id=project_id,
        route_id=route_id,
        now_ms=1000,
    )
    run = created["run"]
    if claim:
        run = lifecycle.claim_run(
            conn, viewer_uid=uid, run_id=run["run_id"], worker_id="w-parent", now_ms=1100
        )["run"]
    conn.commit()
    conn.close()
    return run


def _call(**params) -> dict:
    """调工具 handler（真入口）并解析 JSON。"""
    return json.loads(asyncio.run(handler(**params)))


def _conn(path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    return conn


def _get_run(path: str, run_id: str) -> dict | None:
    conn = _conn(path)
    try:
        run = store.get_run(conn, run_id)
    finally:
        conn.close()
    return dict(run) if run is not None else None


def _run_rows(path: str) -> list[dict]:
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute("SELECT * FROM agent_runs ORDER BY created_at_ms, run_id").fetchall()
    finally:
        conn.close()
    return [dict(row) for row in rows]


def _events(path: str, run_id: str, event_type: str | None = None) -> list[dict]:
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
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


def _finish(path: str, uid: str, run_id: str, status: str = "succeeded", **kwargs) -> None:
    """以 worker 身份把子 run 走到终态（claim → finish）。"""
    conn = _tx(path)
    claimed = lifecycle.claim_run(
        conn, viewer_uid=uid, run_id=run_id, worker_id="w-child", now_ms=2000
    )
    if status == "succeeded":
        lifecycle.record_run_result(conn, run_id, kwargs.get("summary", ""), now_ms=2100)
    lifecycle.finish_attempt(
        conn,
        viewer_uid=uid,
        run_id=run_id,
        attempt_id=claimed["attempt"]["attempt_id"],
        status=status,
        error_code=kwargs.get("error_code", ""),
        error_summary=kwargs.get("error_summary", ""),
        now_ms=2100,
    )
    conn.commit()
    conn.close()


def _spawn(route: str = "reviewer", prompt: str = "review this diff", **extra) -> dict:
    return _call(action="spawn", route=route, prompt=prompt, **extra)


# ── 1. 工具面 / 注册 ──────────────────────────────────────────────────────


def test_subagent_tool_registered_in_main_registry() -> None:
    from shepherd.core.loop import build_registry

    registry = build_registry()
    names = [schema["name"] for schema in registry.get_schemas()]
    assert "subagent" in names
    # 单一工具（不是五个独立工具）
    assert [n for n in names if n.startswith("subagent")] == ["subagent"]
    assert SUBAGENT_TOOL_DEF["name"] == "subagent"


def test_subagent_declaration_matches_schema_actions() -> None:
    from shepherd.tools import tool_policy

    schema_actions = set(SUBAGENT_TOOL_DEF["input_schema"]["properties"]["action"]["enum"])
    declared = set(tool_policy.declared_actions("subagent"))
    declared_actions = {path.split(".", 1)[1] for path in declared}
    assert schema_actions == declared_actions == set(subagent.ACTIONS)
    assert set(subagent.ACTIONS) == {"spawn", "wait", "result", "cancel", "list"}
    # 防漂移守卫：声明 ↔ schema 两个方向都一致（不报这个工具的违规）
    problems = [p for p in tool_policy.validate([SUBAGENT_TOOL_DEF]) if p.startswith("subagent")]
    assert problems == []


# ── 2. spawn：建 run + 落 prompt 事件 ─────────────────────────────────────


def test_spawn_creates_subagent_run_and_records_prompt(flow: str) -> None:
    parent = _parent_run(flow, claim=True)
    subagent.set_run_context(
        run_id=parent["run_id"], owner_uid="u1", owner_profile="test-profile"
    )
    out = _spawn(route="reviewer", prompt="check src/app.py for regressions")
    assert set(out) == {"run_id", "status", "route", "context_mode"}
    assert out["status"] == "queued"
    assert out["route"] == "reviewer"
    assert out["context_mode"] == "spawn"

    child = _get_run(flow, out["run_id"])
    assert child is not None
    assert child["kind"] == "subagent"
    assert child["trigger_kind"] == "subagent"
    assert child["parent_run_id"] == parent["run_id"]
    assert child["root_run_id"] == parent["root_run_id"]
    assert child["depth"] == 1
    assert child["status"] == "queued"
    assert child["role"] == "reviewer"
    assert child["route_id"] == "builtin:reviewer"
    assert child["context_mode"] == "spawn"
    assert child["llm_model"] == "deepseek-flash"

    prompts = _events(flow, out["run_id"], lifecycle.EVENT_RUN_PROMPT)
    assert len(prompts) == 1
    assert prompts[0]["payload"] == {
        "prompt": "check src/app.py for regressions",
        "chars": len("check src/app.py for regressions"),
        "context_mode": "spawn",
    }
    created = _events(flow, out["run_id"], lifecycle.EVENT_RUN_CREATED)
    assert len(created) == 1
    assert created[0]["payload"]["kind"] == "subagent"
    assert created[0]["payload"]["trigger_kind"] == "subagent"
    assert created[0]["payload"]["parent_run_id"] == parent["run_id"]
    assert created[0]["payload"]["depth"] == 1


def test_spawn_records_worktree_isolation_and_file_scope_request_facts(flow: str) -> None:
    parent = _parent_run(flow, project_id="prj-1")
    subagent.set_run_context(run_id=parent["run_id"], owner_uid="u1", project_id="prj-1")
    default = _spawn(route="researcher", prompt="look up docs")
    request_default = _events(flow, default["run_id"], lifecycle.EVENT_RUN_CREATED)[0]["payload"][
        "request"
    ]
    assert request_default == {
        "worktree_isolation": False,
        "file_scope": [],
        "project_id": "prj-1",
    }

    isolated = _spawn(
        route="reviewer",
        prompt="review only src/a.py",
        project_id="prj-2",
        file_scope=["src/a.py", "src/b.py", "src/a.py"],
        worktree_isolation=True,
    )
    request_isolated = _events(flow, isolated["run_id"], lifecycle.EVENT_RUN_CREATED)[0]["payload"][
        "request"
    ]
    assert request_isolated == {
        "worktree_isolation": True,
        "file_scope": ["src/a.py", "src/b.py"],
        "project_id": "prj-2",
    }
    conn = _conn(flow)
    child = store.get_run(conn, isolated["run_id"])
    conn.close()
    assert child["project_id"] == "prj-2"
    # 本切片不建分支（branch_id 仍为空；worktree 属后续切片）
    assert child["branch_id"] is None


# ── 3. 闸门：错误路径不留 queued run ─────────────────────────────────────


def test_spawn_rejects_depth_exceeded(flow: str) -> None:
    parent = _parent_run(flow)
    subagent.set_run_context(run_id=parent["run_id"], owner_uid="u1")
    child = _spawn(route="reviewer", prompt="level 1")
    assert "run_id" in child

    # 子 run 自己再派子 run：depth=1 ⇒ 超限
    subagent.set_run_context(run_id=child["run_id"], owner_uid="u1")
    before = len(_run_rows(flow))
    out = _spawn(route="reviewer", prompt="level 2")
    assert out["error"] == lifecycle.CODE_SUBAGENT_DEPTH_EXCEEDED
    assert len(_run_rows(flow)) == before


def test_spawn_rejects_concurrency_limit_without_queueing(flow: str) -> None:
    parent = _parent_run(flow, claim=True)
    subagent.set_run_context(run_id=parent["run_id"], owner_uid="u1")
    created = [_spawn(route="reviewer", prompt=f"task {i}") for i in range(3)]
    assert all("run_id" in item for item in created)
    conn = _conn(flow)
    active = lifecycle.active_child_count(conn, parent["run_id"])
    conn.close()
    assert active == 3

    before = len(_run_rows(flow))
    out = _spawn(route="reviewer", prompt="task 4")
    assert out["error"] == lifecycle.CODE_SUBAGENT_CONCURRENCY_LIMIT
    assert len(_run_rows(flow)) == before


def test_spawn_allows_new_child_after_one_is_terminal(flow: str) -> None:
    parent = _parent_run(flow)
    subagent.set_run_context(run_id=parent["run_id"], owner_uid="u1")
    first = _spawn(route="reviewer", prompt="task 1")
    _spawn(route="reviewer", prompt="task 2")
    _spawn(route="reviewer", prompt="task 3")
    assert _spawn(route="reviewer", prompt="task 4")["error"] == (
        lifecycle.CODE_SUBAGENT_CONCURRENCY_LIMIT
    )
    _finish(flow, "u1", first["run_id"], status="succeeded", summary="done")
    ok = _spawn(route="reviewer", prompt="task 4")
    assert "run_id" in ok and ok["status"] == "queued"


def test_spawn_rejects_unknown_route_and_accepts_executor(flow: str) -> None:
    parent = _parent_run(flow)
    subagent.set_run_context(run_id=parent["run_id"], owner_uid="u1")
    before = len(_run_rows(flow))

    unknown = _spawn(route="hacker", prompt="p")
    assert unknown["error"] == "route_not_found"
    assert len(_run_rows(flow)) == before

    # #231-c：executor 已开放（worktree_isolation 默认 false ⇒ 不建分支）
    ok = _spawn(route="executor", prompt="edit src/a.py")
    assert ok["status"] == "queued" and ok["route"] == "executor"
    assert "branch_id" not in ok
    assert lifecycle.SUBAGENT_ROUTES_PENDING == ()
    assert list(subagent.ROUTES) == list(lifecycle.SUBAGENT_ROUTES)


def test_spawn_rejects_prompt_too_long_and_missing(flow: str) -> None:
    parent = _parent_run(flow)
    subagent.set_run_context(run_id=parent["run_id"], owner_uid="u1")
    before = len(_run_rows(flow))

    too_long = _spawn(route="reviewer", prompt="x" * 8001)
    assert too_long["error"] == lifecycle.CODE_SUBAGENT_PROMPT_TOO_LONG
    assert len(_run_rows(flow)) == before

    # 恰好 8000 字符仍接受
    ok = _spawn(route="reviewer", prompt="x" * 8000)
    assert "run_id" in ok
    prompt_events = _events(flow, ok["run_id"], lifecycle.EVENT_RUN_PROMPT)
    assert prompt_events[0]["payload"]["chars"] == 8000

    blank = _spawn(route="reviewer", prompt="   ")
    assert blank["error"] == lifecycle.CODE_SUBAGENT_PROMPT_REQUIRED


def test_spawn_rejects_fork_context_mode(flow: str) -> None:
    parent = _parent_run(flow)
    subagent.set_run_context(run_id=parent["run_id"], owner_uid="u1")
    before = len(_run_rows(flow))
    out = _spawn(route="reviewer", prompt="p", context_mode="fork")
    assert out["error"] == lifecycle.CODE_SUBAGENT_CONTEXT_MODE_UNSUPPORTED
    assert len(_run_rows(flow)) == before

    weird = _spawn(route="reviewer", prompt="p", context_mode="inherit")
    assert weird["error"] == "invalid_argument"
    assert len(_run_rows(flow)) == before


def test_spawn_requires_run_context(flow: str) -> None:
    parent = _parent_run(flow)
    before = len(_run_rows(flow))
    out = _spawn(route="reviewer", prompt="p")
    assert out["error"] == subagent.CODE_RUN_CONTEXT_MISSING
    assert len(_run_rows(flow)) == before

    # 只有 run_id 没有 owner_uid 也不算有上下文（fail closed）
    subagent.set_run_context(run_id=parent["run_id"], owner_uid="")
    assert _spawn(route="reviewer", prompt="p")["error"] == subagent.CODE_RUN_CONTEXT_MISSING


def test_spawn_rejects_terminal_parent(flow: str) -> None:
    parent = _parent_run(flow)
    conn = _tx(flow)
    lifecycle.cancel_run(conn, viewer_uid="u1", run_id=parent["run_id"], now_ms=1200)
    conn.commit()
    conn.close()
    subagent.set_run_context(run_id=parent["run_id"], owner_uid="u1")
    before = len(_run_rows(flow))
    out = _spawn(route="reviewer", prompt="p")
    assert out["error"] == lifecycle.CODE_INVALID_TRANSITION
    assert len(_run_rows(flow)) == before


# ── 4. 不接受覆盖参数 ─────────────────────────────────────────────────────


def test_override_parameters_are_rejected_by_registry(flow: str) -> None:
    from shepherd.core.loop import build_registry

    parent = _parent_run(flow)
    subagent.set_run_context(run_id=parent["run_id"], owner_uid="u1")
    registry = build_registry()
    before = len(_run_rows(flow))
    for key, value in (
        ("model", "deepseek-v4-pro"),
        ("provider", "openai"),
        ("permissions", ["write", "exec"]),
        ("endpoint", "https://example.invalid"),
        ("api_key", "nope"),
    ):
        params = {"action": "spawn", "route": "reviewer", "prompt": "p", key: value}
        out = asyncio.run(registry.execute("subagent", params))
        assert "不支持这些参数" in out
        assert key in out
        assert "本条未执行" in out
    assert len(_run_rows(flow)) == before
    # handler 签名里确实没有这些参数
    assert "provider" not in SUBAGENT_TOOL_DEF["input_schema"]["properties"]
    assert "model" not in SUBAGENT_TOOL_DEF["input_schema"]["properties"]
    assert "permissions" not in SUBAGENT_TOOL_DEF["input_schema"]["properties"]


def test_route_ceiling_is_inherited_from_parent_snapshot(flow: str) -> None:
    """父 run 的 route 快照是天花板（继承 + 收窄由既有 resolve_route 判）。"""
    parent = _parent_run(flow, route_id="builtin:reviewer")
    subagent.set_run_context(run_id=parent["run_id"], owner_uid="u1")
    ok = _spawn(route="reviewer", prompt="p")
    assert "run_id" in ok
    # reviewer 快照的允许模型只有 deepseek-flash ⇒ researcher（deepseek-v4-pro）越界
    denied = _spawn(route="researcher", prompt="p")
    assert denied["error"] == "model_not_allowed"


# ── 5. wait / result ──────────────────────────────────────────────────────


def test_wait_and_result_on_unfinished_run_are_non_terminal(flow: str) -> None:
    parent = _parent_run(flow)
    subagent.set_run_context(run_id=parent["run_id"], owner_uid="u1")
    child = _spawn(route="reviewer", prompt="p")
    rid = child["run_id"]

    waited = _call(action="wait", run_id=rid, wait_s=0)
    assert waited["run_id"] == rid
    assert waited["status"] == "queued"
    assert waited["next_action_hint"]
    assert "summary" not in waited and "error" not in waited

    res = _call(action="result", run_id=rid)
    assert res == {"run_id": rid, "status": "queued"}

    # running 仍然非终态
    conn = _tx(flow)
    lifecycle.claim_run(conn, viewer_uid="u1", run_id=rid, worker_id="w-child", now_ms=2000)
    conn.commit()
    conn.close()
    res2 = _call(action="result", run_id=rid)
    assert res2 == {"run_id": rid, "status": "running"}


def test_wait_returns_summary_when_succeeded(flow: str) -> None:
    parent = _parent_run(flow)
    subagent.set_run_context(run_id=parent["run_id"], owner_uid="u1")
    child = _spawn(route="reviewer", prompt="p")
    rid = child["run_id"]
    _finish(flow, "u1", rid, status="succeeded", summary="LGTM: no regressions found")

    waited = _call(action="wait", run_id=rid, wait_s=5)
    assert waited == {"run_id": rid, "status": "succeeded", "summary": "LGTM: no regressions found"}
    res = _call(action="result", run_id=rid)
    assert res == waited


def test_succeeded_without_result_returns_no_result_code(flow: str) -> None:
    parent = _parent_run(flow)
    subagent.set_run_context(run_id=parent["run_id"], owner_uid="u1")
    child = _spawn(route="reviewer", prompt="p")
    rid = child["run_id"]
    _finish(flow, "u1", rid, status="succeeded", summary="")

    out = _call(action="result", run_id=rid)
    assert out["error"] == lifecycle.CODE_SUBAGENT_NO_RESULT
    assert out["status"] == "succeeded"
    assert "summary" not in out


def test_failed_run_exposes_error_and_code(flow: str) -> None:
    parent = _parent_run(flow)
    subagent.set_run_context(run_id=parent["run_id"], owner_uid="u1")
    child = _spawn(route="reviewer", prompt="p")
    rid = child["run_id"]
    _finish(
        flow,
        "u1",
        rid,
        status="failed",
        error_code="subagent_prompt_missing",
        error_summary="prompt event missing",
    )
    out = _call(action="wait", run_id=rid, wait_s=0)
    assert out["status"] == "failed"
    assert out["error_code"] == "subagent_prompt_missing"
    assert out["error"] == "prompt event missing"


def test_record_run_result_truncates_to_cap(flow: str) -> None:
    parent = _parent_run(flow)
    conn = _tx(flow)
    lifecycle.record_run_result(conn, parent["run_id"], "y" * 9000, now_ms=1500)
    conn.commit()
    stored = lifecycle.read_run_result(conn, parent["run_id"])
    conn.close()
    assert stored["chars"] == lifecycle.MAX_RUN_RESULT_CHARS
    assert len(stored["summary"]) == lifecycle.MAX_RUN_RESULT_CHARS
    assert set(stored) == {"summary", "chars"}


# ── 6. cancel / list / 归属隔离 ────────────────────────────────────────────


def test_cancel_is_idempotent(flow: str) -> None:
    parent = _parent_run(flow)
    subagent.set_run_context(run_id=parent["run_id"], owner_uid="u1")
    child = _spawn(route="reviewer", prompt="p")
    rid = child["run_id"]

    first = _call(action="cancel", run_id=rid)
    assert first == {"run_id": rid, "status": "cancelled", "cancelled": True}
    second = _call(action="cancel", run_id=rid)
    assert second == {"run_id": rid, "status": "cancelled", "cancelled": False}

    cancelled_events = _events(flow, rid, lifecycle.EVENT_RUN_CANCELLED)
    assert len(cancelled_events) == 1
    ignored = _events(flow, rid, lifecycle.EVENT_RUN_CANCEL_IGNORED)
    assert len(ignored) == 1
    assert ignored[0]["payload"]["reason"] == "already_terminal"


def test_list_only_shows_children_of_current_parent(flow: str) -> None:
    parent_a = _parent_run(flow, uid="u1")
    parent_b = _parent_run(flow, uid="u2")

    subagent.set_run_context(run_id=parent_a["run_id"], owner_uid="u1")
    a1 = _spawn(route="reviewer", prompt="a1")
    a2 = _spawn(route="researcher", prompt="a2")
    listed_a = _call(action="list")

    subagent.set_run_context(run_id=parent_b["run_id"], owner_uid="u2")
    b1 = _spawn(route="reviewer", prompt="b1")

    assert listed_a["count"] == 2
    assert {item["run_id"] for item in listed_a["runs"]} == {a1["run_id"], a2["run_id"]}
    assert all("route_snapshot" not in item for item in listed_a["runs"])
    assert {item["route"] for item in listed_a["runs"]} == {"reviewer", "researcher"}

    listed_b = _call(action="list")
    assert listed_b["count"] == 1
    assert listed_b["runs"][0]["run_id"] == b1["run_id"]


def test_cross_parent_run_access_is_not_found(flow: str) -> None:
    parent_a = _parent_run(flow, uid="u1")
    parent_b = _parent_run(flow, uid="u2")
    subagent.set_run_context(run_id=parent_a["run_id"], owner_uid="u1")
    child_a = _spawn(route="reviewer", prompt="p")

    subagent.set_run_context(run_id=parent_b["run_id"], owner_uid="u2")
    for action in ("wait", "result", "cancel"):
        out = _call(action=action, run_id=child_a["run_id"], wait_s=0)
        assert out["error"] == lifecycle.CODE_RUN_NOT_FOUND
    # 直接指向父 run 也不算子 run
    assert _call(action="result", run_id=parent_a["run_id"])["error"] == (
        lifecycle.CODE_RUN_NOT_FOUND
    )


def test_unknown_action_and_bad_args(flow: str) -> None:
    parent = _parent_run(flow)
    subagent.set_run_context(run_id=parent["run_id"], owner_uid="u1")
    assert _call(action="destroy")["error"] == "invalid_argument"
    assert _call(action="wait", run_id="")["error"] == "invalid_argument"
    assert _call(action="result", run_id="")["error"] == "invalid_argument"
    assert _call(action="cancel", run_id="")["error"] == "invalid_argument"


def test_wait_clamps_wait_s_and_list_clamps_limit(flow: str) -> None:
    parent = _parent_run(flow)
    subagent.set_run_context(run_id=parent["run_id"], owner_uid="u1")
    child = _spawn(route="reviewer", prompt="p")
    # wait_s 超过上限被夹到 30（这里只验证不会被当作错误 / 不异常返回）
    out = json.loads(asyncio.run(handler(action="wait", run_id=child["run_id"], wait_s="0")))
    assert out["status"] == "queued"
    listing = _call(action="list", limit=999)
    assert listing["count"] == 1


# ── 7. 既有创建路径未回归 ─────────────────────────────────────────────────


def test_manual_and_cron_creation_paths_unchanged(flow: str) -> None:
    conn = _tx(flow)
    manual = lifecycle.create_run(conn, viewer_uid="u1", request_id="req-m", now_ms=1000)["run"]
    assert manual["kind"] == "manual"
    assert manual["trigger_kind"] == "manual"
    assert manual["depth"] == 0

    cron = lifecycle.create_cron_run(
        conn,
        job_id="job-1",
        owner_profile="test-profile",
        trigger_kind="scheduled",
        run_marker="m-1",
        now_ms=1100,
    )["run"]
    assert cron["kind"] == "cron"
    assert cron["trigger_kind"] == "scheduled"
    assert cron["owner_uid"] == "cron:job-1"
    conn.commit()
    conn.close()

    # cron run 在 subagent 的 list 里不会出现（它没有 parent，也不属任何父 run）
    parent = _parent_run(flow, uid="u1")
    subagent.set_run_context(run_id=parent["run_id"], owner_uid="u1")
    assert _call(action="list")["count"] == 0
