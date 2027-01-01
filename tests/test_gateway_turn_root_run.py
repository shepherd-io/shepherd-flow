"""#610 · 网关聊天回合的根 run（定向测试）。

钉住六组不变量（全部走**真入口**：``turn_root_run.turn_scope`` / ``subagent.handler``
/ ``GatewayCore.process``）：

1. 身份：owner 只取适配器已校验的发送者身份（``msg.user_id`` / ``user.user_id``）；
   空 / 占位值（``unknown``）⇒ 不建根 run（fail closed），绝不伪造 owner。
2. 生命周期：一个真实回合一条 ``kind=manual`` / ``trigger_kind=manual`` / ``depth=0``
   根 run —— ``create_run`` → ``claim_run`` → ``finish_attempt``；正常结局
   ``succeeded``，异常 / 非 ``completed`` 结局 / ``mark_failed`` 走 ``failed``。
3. 上下文：作用域内 ``subagent`` 拿到本回合根 run 作为父 run（不再
   ``subagent_run_context_missing``）；离开作用域 contextvar 精确复位（外层上下文
   照旧），子 run 的 ``parent_run_id`` 指向根 run。
4. 可重放：同一 ``request_id`` 的重复投递命中已终态根 run ⇒ 只 warning + 降级为
   「无 run context」，**不再** claim 已终态 run。
5. 降级：ledger 不可用（create / claim / finish 失败）只记 warning，聊天照常继续；
   此时没有上下文，``subagent`` 仍 fail closed。
6. 生产路径：不手工 ``set_run_context``，从 ``GatewayCore.process``（聊天回合真实
   入口）里调用 ``subagent(spawn/list)`` 成功；归属隔离不变。
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from shepherd.flow import agent_run_lifecycle as lifecycle
from shepherd.flow import db as flow_db
from shepherd.gateway import turn_root_run as trr
from shepherd.tools import subagent

# ── 夹具与小工具 ──────────────────────────────────────────────────────────


@pytest.fixture()
def flow(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    """独立 flow.db（真实 ensure_schema，不手抄 DDL），并把模块与 env 两条出口都钉住。"""
    path = tmp_path / "flow.db"
    flow_db.ensure_schema(str(path))
    monkeypatch.setattr(flow_db, "DB_PATH", str(path), raising=False)
    monkeypatch.setattr(flow_db, "FLOW_DB_PATH", str(path), raising=False)
    monkeypatch.setenv("SHEPHERD_FLOW_DB_PATH", str(path))
    subagent.reset_run_context()
    try:
        yield str(path)
    finally:
        subagent.reset_run_context()


def _rows(path: str, sql: str, params: tuple[Any, ...] = ()) -> list[sqlite3.Row]:
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    try:
        return list(conn.execute(sql, params).fetchall())
    finally:
        conn.close()


def _run(path: str, run_id: str) -> sqlite3.Row:
    rows = _rows(path, "SELECT * FROM agent_runs WHERE run_id = ?", (run_id,))
    assert rows, f"run {run_id} 不在 agent_runs"
    return rows[0]


def _attempts(path: str, run_id: str) -> list[sqlite3.Row]:
    return _rows(
        path, "SELECT * FROM agent_attempts WHERE run_id = ? ORDER BY attempt_no", (run_id,)
    )


class _Sender:
    """只有 ``user_id`` 一个属性的最小发送者替身（msg / user 都可用）。"""

    def __init__(self, user_id: str) -> None:
        self.user_id = user_id


# ── 1. 常量与身份 ─────────────────────────────────────────────────────────


def test_exit_reason_completed_matches_core_loop() -> None:
    """``EXIT_REASON_COMPLETED`` 与 ``core/loop.py::EXIT_COMPLETED`` 同一字面量。

    本模块**不** import ``core.loop``（避免把 LLM 依赖链拖进网关）；这条测试是把两份
    字面量钉在一起的那颗钉。
    """
    from shepherd.core import loop as core_loop

    assert trr.EXIT_REASON_COMPLETED == core_loop.EXIT_COMPLETED
    assert trr.HEARTBEAT_INTERVAL_SECONDS == lifecycle.HEARTBEAT_INTERVAL_MS / 1000.0


def test_turn_owner_uid_takes_only_verified_sender() -> None:
    assert trr.turn_owner_uid(_Sender("ou_sender")) == "ou_sender"
    # msg 上没有身份 ⇒ 退到 user（同样是适配器校验出来的）
    assert trr.turn_owner_uid(_Sender(""), _Sender("ou_user")) == "ou_user"
    # 占位值不算身份（fail closed：不拿 profile / 默认 uid 伪造 owner）
    for placeholder in ("", "   ", "unknown", "UNKNOWN", "anonymous", "none", "null"):
        assert trr.turn_owner_uid(_Sender(placeholder)) == "", placeholder
    assert trr.turn_owner_uid(None, None) == ""


def test_turn_request_id_prefers_journal_turn_id() -> None:
    assert trr.turn_request_id(turn_id="t_1") == "chat-turn:t_1"
    assert (
        trr.turn_request_id(turn_id="", session_id="s_1", message_id="msg_1")
        == "chat-turn:s_1:msg_1"
    )
    assert trr.turn_request_id(turn_id="", session_id="", message_id="msg_1") == ""
    assert trr.turn_request_id() == ""


# ── 2. 生命周期 ───────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_turn_scope_creates_claims_and_succeeds(flow: str) -> None:
    async with trr.turn_scope(
        owner_uid="u1",
        owner_profile="agent-a",
        project_id="prj-1",
        request_id="chat-turn:t_1",
        worker_id="gateway:agent-a:99",
    ) as turn:
        assert turn.handle is not None
        run_id = turn.handle.run_id
        row = _run(flow, run_id)
        assert row["kind"] == "manual"
        assert row["trigger_kind"] == "manual"
        assert int(row["depth"]) == 0
        assert row["owner_uid"] == "u1"
        assert row["owner_profile"] == "agent-a"
        assert row["project_id"] == "prj-1"
        assert row["request_id"] == "chat-turn:t_1"
        assert row["status"] == "running"
        assert row["root_run_id"] == run_id
        # 作用域内：subagent 看到的父 run 就是本回合根 run
        ctx = subagent.get_run_context()
        assert ctx is not None
        assert ctx["run_id"] == run_id
        assert ctx["owner_uid"] == "u1"
        assert ctx["owner_profile"] == "agent-a"
        assert ctx["project_id"] == "prj-1"
        assert [a["status"] for a in _attempts(flow, run_id)] == ["active"]

    row = _run(flow, run_id)
    assert row["status"] == "succeeded"
    assert [a["status"] for a in _attempts(flow, run_id)] == ["succeeded"]
    # 离开作用域 ⇒ contextvar 复位（没有泄漏给下一回合）
    assert subagent.get_run_context() is None


@pytest.mark.asyncio
async def test_turn_scope_marks_failed_on_exception(flow: str) -> None:
    run_id = ""
    with pytest.raises(RuntimeError, match="boom"):
        async with trr.turn_scope(owner_uid="u1", owner_profile="agent-a") as turn:
            run_id = turn.handle.run_id
            raise RuntimeError("boom")

    row = _run(flow, run_id)
    assert row["status"] == "failed"
    assert row["error_code"] == trr.CODE_TURN_AGENT_ERROR
    assert "RuntimeError" in (row["error_summary"] or "")
    assert subagent.get_run_context() is None


@pytest.mark.asyncio
async def test_turn_scope_fails_on_non_completed_exit_reason(flow: str) -> None:
    async with trr.turn_scope(owner_uid="u1", owner_profile="agent-a") as turn:
        run_id = turn.handle.run_id
        turn.note_outcome("max_turns_exhausted")

    row = _run(flow, run_id)
    assert row["status"] == "failed"
    assert row["error_code"] == trr.CODE_TURN_ABNORMAL_EXIT
    assert "max_turns_exhausted" in (row["error_summary"] or "")


@pytest.mark.asyncio
async def test_turn_scope_completed_outcome_succeeds_and_clear_failed_wins(flow: str) -> None:
    async with trr.turn_scope(owner_uid="u1", owner_profile="agent-a") as turn:
        run_id = turn.handle.run_id
        turn.mark_failed(trr.CODE_TURN_AGENT_ERROR, "agent loop raised RuntimeError")
        # guard 重试成功 ⇒ 清除失败标注，按正常结局收尾
        turn.clear_failed()
        turn.note_outcome("completed")

    row = _run(flow, run_id)
    assert row["status"] == "succeeded"
    assert (row["error_code"] or "") == ""


# ── 3. 没有身份 ⇒ fail closed ─────────────────────────────────────────────


@pytest.mark.asyncio
async def test_turn_scope_without_verified_identity_creates_no_run(
    flow: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level("WARNING"):
        async with trr.turn_scope(owner_uid="", owner_profile="agent-a") as turn:
            assert turn.handle is None
            assert subagent.get_run_context() is None
            out = json.loads(await subagent.handler(action="list"))
            assert out["error"] == subagent.CODE_RUN_CONTEXT_MISSING

    assert _rows(flow, "SELECT * FROM agent_runs") == []
    assert any("no verified sender identity" in r.message for r in caplog.records)


# ── 4. 降级：ledger 失败不挡聊天 ──────────────────────────────────────────


@pytest.mark.asyncio
async def test_turn_scope_degrades_when_create_fails(
    flow: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    def _boom(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("flow.db locked")

    monkeypatch.setattr(lifecycle, "create_run", _boom)
    ran = False
    with caplog.at_level("WARNING"):
        async with trr.turn_scope(owner_uid="u1", owner_profile="agent-a") as turn:
            ran = True
            assert turn.handle is None
            assert subagent.get_run_context() is None
    assert ran, "台账坏了也必须照常跑完回合"
    assert any("root run create failed" in r.message for r in caplog.records)


@pytest.mark.asyncio
async def test_turn_scope_degrades_when_claim_fails(
    flow: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    def _boom(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("lease conflict")

    monkeypatch.setattr(lifecycle, "claim_run", _boom)
    with caplog.at_level("WARNING"):
        async with trr.turn_scope(owner_uid="u1", owner_profile="agent-a") as turn:
            assert turn.handle is None
            assert subagent.get_run_context() is None
    assert any("root run claim failed" in r.message for r in caplog.records)


@pytest.mark.asyncio
async def test_turn_scope_finish_failure_does_not_mask_turn(
    flow: str,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    def _boom(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("disk gone")

    monkeypatch.setattr(lifecycle, "finish_attempt", _boom)
    with caplog.at_level("WARNING"):
        async with trr.turn_scope(owner_uid="u1", owner_profile="agent-a"):
            pass
    assert any("root run finish failed" in r.message for r in caplog.records)
    assert subagent.get_run_context() is None


# ── 5. 重放：已终态根 run 不再 claim ──────────────────────────────────────


@pytest.mark.asyncio
async def test_replay_onto_terminal_root_run_degrades(
    flow: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    kwargs = {"owner_uid": "u1", "owner_profile": "agent-a", "request_id": "chat-turn:t_1"}
    async with trr.turn_scope(**kwargs) as first:
        first_id = first.handle.run_id
    assert _run(flow, first_id)["status"] == "succeeded"

    with caplog.at_level("WARNING"):
        async with trr.turn_scope(**kwargs) as second:
            assert second.handle is None, "已终态 run 不能再被 claim"
            assert subagent.get_run_context() is None

    assert len(_rows(flow, "SELECT * FROM agent_runs")) == 1
    assert [a["status"] for a in _attempts(flow, first_id)] == ["succeeded"]
    assert any("replay onto terminal root run" in r.message for r in caplog.records)
    assert _run(flow, first_id)["status"] == "succeeded", "终态不得被改写"


# ── 6. 上下文作用域：token-safe ───────────────────────────────────────────


@pytest.mark.asyncio
async def test_turn_scope_restores_enclosing_context(flow: str) -> None:
    """离开作用域恢复**外层**上下文（而不是抹成 ``None``）。"""
    outer_id = "ar_outer"
    with subagent.run_context_scope(run_id=outer_id, owner_uid="u_outer", owner_profile="p"):
        async with trr.turn_scope(owner_uid="u1", owner_profile="agent-a") as turn:
            inner = subagent.get_run_context()
            assert inner is not None and inner["run_id"] == turn.handle.run_id
            assert inner["run_id"] != outer_id
        after = subagent.get_run_context()
        assert after is not None and after["run_id"] == outer_id
    assert subagent.get_run_context() is None


def test_run_context_scope_rejects_empty_identity() -> None:
    with pytest.raises(ValueError), subagent.run_context_scope(run_id="", owner_uid="u1"):
        pass
    with pytest.raises(ValueError), subagent.run_context_scope(run_id="ar_1", owner_uid=""):
        pass
    assert subagent.get_run_context() is None


# ── 7. subagent 工具面：作用域内真能 spawn / list（无手工 set_run_context）──


@pytest.mark.asyncio
async def test_subagent_spawn_and_list_inside_turn_scope(flow: str) -> None:
    async with trr.turn_scope(owner_uid="u1", owner_profile="agent-a") as turn:
        root_id = turn.handle.run_id
        spawned = json.loads(
            await subagent.handler(action="spawn", route="reviewer", prompt="review this diff")
        )
        assert spawned.get("error") != subagent.CODE_RUN_CONTEXT_MISSING, spawned
        child_id = spawned["run_id"]
        assert spawned["status"] == "queued"
        child = _run(flow, child_id)
        assert child["kind"] == "subagent"
        assert child["parent_run_id"] == root_id
        assert child["root_run_id"] == root_id
        assert int(child["depth"]) == 1
        assert child["owner_uid"] == "u1"
        assert child["owner_profile"] == "agent-a"

        listed = json.loads(await subagent.handler(action="list"))
        assert [r["run_id"] for r in listed["runs"]] == [child_id]

        other = json.loads(await subagent.handler(action="result", run_id="ar_not_mine"))
        assert other["error"] == "agent_run_not_found"

    # 回合结束：根 run succeeded；未 wait 的子 run 仍在队列（不被取消 / 删除）
    assert _run(flow, root_id)["status"] == "succeeded"
    assert _run(flow, child_id)["status"] == "queued"


@pytest.mark.asyncio
async def test_subagent_list_is_isolated_per_turn_and_owner(flow: str) -> None:
    async with trr.turn_scope(owner_uid="u1", owner_profile="agent-a") as turn1:
        root1 = turn1.handle.run_id
        spawned = json.loads(
            await subagent.handler(action="spawn", route="reviewer", prompt="t1 task")
        )
        child1 = spawned["run_id"]

    # 另一个发送者（同一 profile）：看不到上一回合的子 run
    async with trr.turn_scope(owner_uid="u2", owner_profile="agent-a") as turn2:
        assert turn2.handle.run_id != root1
        assert json.loads(await subagent.handler(action="list"))["runs"] == []
        # 跨 owner 的 run_id 一律查不到
        peek = json.loads(await subagent.handler(action="result", run_id=child1))
        assert peek["error"] == "agent_run_not_found"


# ── 8. 生产路径：GatewayCore.process → subagent（不手工 set_run_context）──


def _chat_adapter(user_id: str = "ou_user1"):
    """最小聊天适配器：一条入站消息 + 已校验的发送者身份（``msg.user_id``）。"""
    from shepherd.gateway.adapter_base import (
        InboundMessage,
        PlatformAdapter,
        PlatformUser,
        SendResult,
    )

    class _ChatAdapter(PlatformAdapter):
        def __init__(self) -> None:
            self.sent: list[tuple[str, str]] = []

        async def verify_request(self, raw: Any) -> bool:
            return True

        async def extract_message(self, raw: Any) -> Any:
            return InboundMessage(
                platform="feishu",
                message_id="msg_610",
                user_id=user_id,
                chat_id="oc_610",
                chat_type="dm",
                content="帮我看下这个 diff",
            )

        async def extract_user(self, raw: Any) -> Any:
            return PlatformUser(user_id=user_id, platform="feishu")

        async def send_message(self, target: Any, content: Any, msg_type: str = "text") -> Any:
            self.sent.append((str(target), str(content)))
            return SendResult(success=True, message_id="msg_out")

        async def send_reaction(self, message_id: str, emoji: str) -> Any:
            return SendResult(success=False, error="no reactions")

        def platform_name(self) -> str:
            return "feishu"

    return _ChatAdapter()


@pytest.mark.asyncio
async def test_gateway_chat_turn_creates_root_run_and_subagent_can_spawn(
    flow: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """生产路径回归（#610 的核心验收）：**不**手工 ``set_run_context``。

    从 ``GatewayCore.process`` 驱动一个真实聊天回合，回合里调用 ``subagent``
    （spawn / list）—— 必须成功，且子 run 挂在回合根 run 下。
    """
    from shepherd.core.loop import RunOutcome
    from shepherd.gateway.core import ContextAssembler, GatewayCore, SessionManager
    from shepherd.gateway.delivery import DeliveryEngine
    from shepherd.gateway.router import AgentRouter

    seen: dict[str, Any] = {}

    async def _fake_loop(user_message: str, config: Any, **kw: Any) -> Any:
        out = json.loads(
            await subagent.handler(action="spawn", route="reviewer", prompt="review this diff")
        )
        seen["spawn"] = out
        listed = json.loads(await subagent.handler(action="list"))
        seen["listed"] = [r["run_id"] for r in listed.get("runs", [])]
        return RunOutcome(text="已安排子智能体复核这个 diff。", tool_call_records=[])

    monkeypatch.setattr("shepherd.core.loop.agent_loop_outcome", _fake_loop)
    router = AgentRouter(
        mode="shared",
        db_path=str(tmp_path / "router.db"),
        profile_names=["agent-a"],
        default_profile="agent-a",
    )
    core = GatewayCore(
        adapter=_chat_adapter(),
        router=router,
        delivery=DeliveryEngine(),
        session_manager=SessionManager(),
        context_assembler=ContextAssembler(),
        agent_fn=None,
        profile_config_loader=lambda pid: {"model": {"default": "test"}},
    )

    results = await core.process({})

    assert results[0]["profile"] == "agent-a"
    assert seen["spawn"].get("error") != subagent.CODE_RUN_CONTEXT_MISSING, seen["spawn"]
    child_id = seen["spawn"]["run_id"]
    assert seen["spawn"]["status"] == "queued"
    assert seen["listed"] == [child_id]

    roots = _rows(flow, "SELECT * FROM agent_runs WHERE kind = 'manual'")
    assert len(roots) == 1, "一个真实聊天回合恰好一条 manual 根 run"
    root = roots[0]
    assert root["owner_uid"] == "ou_user1", "owner 只取适配器已校验的发送者身份"
    assert root["owner_profile"] == "agent-a"
    assert root["trigger_kind"] == "manual"
    assert int(root["depth"]) == 0
    assert root["status"] == "succeeded", "回合结束根 run 不得停在 running"
    assert root["request_id"].startswith("chat-turn:") and root["request_id"].endswith(":msg_610")

    child = _run(flow, child_id)
    assert child["parent_run_id"] == root["run_id"]
    assert child["root_run_id"] == root["run_id"]
    assert int(child["depth"]) == 1

    # 回合结束后上下文已复位（没有把根 run 泄漏进下一回合）
    assert subagent.get_run_context() is None


# ── 9. subagent worker 的默认 runner：把自己 claim 到的 run 绑成父上下文 ──


@pytest.mark.asyncio
async def test_fresh_turn_list_returns_empty_not_context_missing(flow: str) -> None:
    """没 spawn 过的同一回合：``subagent(list)`` 返回空列表（不是 context missing）。"""
    async with trr.turn_scope(owner_uid="u1", owner_profile="agent-a"):
        listed = json.loads(await subagent.handler(action="list"))
        assert "error" not in listed, listed
        assert listed["runs"] == [] and listed["count"] == 0


@pytest.mark.asyncio
async def test_spawn_then_worker_claim_wait_succeeds_and_result_snapshot(flow: str) -> None:
    """回合内 spawn → worker claim 跑完 → 同回合 ``wait`` succeeded + summary、``result`` 快照。"""
    from shepherd.gateway.subagent_worker import RunnerResult, SubagentWorker

    async def _runner(job: Any, hooks: Any) -> Any:
        hooks.progress("started", "reviewing")
        return RunnerResult(text="LGTM，无阻塞问题", exit_reason="completed")

    async with trr.turn_scope(owner_uid="u1", owner_profile="agent-a") as turn:
        root_id = turn.handle.run_id
        spawned = json.loads(
            await subagent.handler(action="spawn", route="reviewer", prompt="review this diff")
        )
        child_id = spawned["run_id"]
        assert spawned["status"] == "queued"

        worker = SubagentWorker("agent-a", worker_id="w-test", runner=_runner)
        results = await worker.run_once()
        assert results == [{"run_id": child_id, "outcome": "succeeded"}]

        waited = json.loads(await subagent.handler(action="wait", run_id=child_id, wait_s=1))
        assert waited["status"] == "succeeded"
        assert waited["summary"] == "LGTM，无阻塞问题"

        snapshot = json.loads(await subagent.handler(action="result", run_id=child_id))
        assert snapshot["status"] == "succeeded"
        assert snapshot["summary"] == "LGTM，无阻塞问题"

    assert _run(flow, root_id)["status"] == "succeeded"
    assert _run(flow, child_id)["parent_run_id"] == root_id


@pytest.mark.asyncio
async def test_subagent_default_runner_binds_claimed_run_context(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """worker 默认 runner（真正驱动 agent loop 的那个）绑本 run 的上下文。

    身份来自已 claim 的 run（``SubagentJob``），不取模型入参；当前 depth 规则禁止
    子 run 再派子 run ⇒ 这里是 future-proof，不放开 depth。
    """
    from shepherd.gateway import subagent_worker as sw

    job = sw.SubagentJob(
        run_id="ar_child",
        attempt_id="ara_1",
        owner_uid="u1",
        owner_profile="agent-a",
        route="reviewer",
        route_description="",
        prompt="review this diff",
        permissions=(),
        llm_model="",
        project_id="prj-1",
    )
    seen: dict[str, Any] = {}

    class _Outcome:
        text = "ok"
        exit_reason = "completed"

    async def _fake_loop(prompt: str, config: Any, **kw: Any) -> Any:
        seen["ctx"] = subagent.get_run_context()
        return _Outcome()

    monkeypatch.setattr(sw, "build_run_config", lambda *a, **k: {"model": {"default": "t"}})
    monkeypatch.setattr(sw, "build_route_registry", lambda *a, **k: None)
    monkeypatch.setattr(sw, "build_fresh_context", lambda *a, **k: None)
    monkeypatch.setattr("shepherd.core.loop.agent_loop_outcome", _fake_loop)

    runner = sw._default_runner_factory()

    class _NoopWorker:
        def write_progress(self, *a: Any, **k: Any) -> None:
            return None

        def read_run(self, run_id: str) -> Any:
            return None

    hooks = sw.RunHooks(worker=_NoopWorker(), job=job)
    result = await runner(job, hooks)

    assert result.text == "ok"
    ctx = seen["ctx"]
    assert ctx is not None and ctx["run_id"] == "ar_child"
    assert ctx["owner_uid"] == "u1"
    assert ctx["owner_profile"] == "agent-a"
    assert ctx["project_id"] == "prj-1"
    # 离开 runner ⇒ 上下文复位
    assert subagent.get_run_context() is None
