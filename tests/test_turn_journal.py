"""SIGTERM 中断回合持久化（GitHub #172）· Interrupted-turn journal regression tests.

设计：``docs/design/message-reliability.md`` §十三。

验收点：
  A. 台账语义：回合开始落 in_flight；工具轨迹 / 模型轮次 / 部分输出 / steer
     增量落库；关闭 flush 标 interrupted（幂等）；正常完成标 completed；
     启动对账把残留 in_flight 标 interrupted（硬杀路径）；已完成行不受影响。
  B. 网关集成：turn 进行中（真实 loop + 桩 LLM，挂起在第二轮）注入 shutdown
     flush ⇒ runtime.db 能看到 interrupted 行的 user message / 工具轨迹 /
     部分输出；正常 turn 行为不变（messages 照旧收尾落库 + completed 行）。
  C. 重启识别：中断行在下一回合作为 system prompt 提示注入（含用户消息 /
     工具摘要 / 副作用核对提醒），只注入一次。
  D. 关停接线：``run_feishu._shutdown_handler`` 在强制退出计时器之前调用
     ``_flush_inflight_turns_on_stop``（静态守卫）。
  E. DDL 双写一致：运行时自愈 DDL 与 ``migrations-runtime/034_turn_journal.sql``
     逐句一致，迁移声明 carrier-db: runtime。
"""

from __future__ import annotations

import ast
import asyncio
import copy
import json
import sqlite3
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import shepherd.core.loop as loop_mod
from shepherd.context.builder import AgentContext
from shepherd.core.loop import set_locale
from shepherd.gateway.adapter_base import (
    InboundMessage,
    PlatformAdapter,
    PlatformUser,
    SendResult,
)
from shepherd.gateway.core import GatewayCore, SessionManager, create_gateway
from shepherd.gateway.delivery import DeliveryEngine
from shepherd.gateway.router import AgentRouter
from shepherd.gateway.turn_journal import (
    RECONCILE_STALE_WINDOW_S,
    TURN_JOURNAL_DDL,
    TurnJournal,
    format_interrupted_notice,
)
from shepherd.migration_runner import Migration, MigrationRunner
from shepherd.tools.registry import ToolRegistry
from tool_fixtures import probe_tool

SRC = Path(__file__).resolve().parents[1] / "src" / "shepherd"
RUN_FEISHU = SRC / "gateway" / "run_feishu.py"
MIGRATION_034 = SRC / "migrations-runtime" / "034_turn_journal.sql"


# ══════════════════════════════════════════════════════════════════════
# helpers
# ══════════════════════════════════════════════════════════════════════

def _rows(db: Path) -> list[dict]:
    conn = sqlite3.connect(str(db))
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute("SELECT * FROM turn_journal ORDER BY rowid")]
    finally:
        conn.close()


def _messages(db: Path) -> list[dict]:
    conn = sqlite3.connect(str(db))
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute("SELECT * FROM messages ORDER BY id")]
    finally:
        conn.close()


def _backdate(db: Path, turn_id: str, *, minutes: int) -> None:
    """把 ``updated_at`` 回拨（模拟长时间无进度的残留行 / 已完成的陈旧行）。"""
    conn = sqlite3.connect(str(db))
    try:
        conn.execute(
            "UPDATE turn_journal SET updated_at = datetime('now','localtime', ?) "
            "WHERE turn_id = ?",
            (f"-{minutes} minutes", turn_id),
        )
        conn.commit()
    finally:
        conn.close()


class _RecordingAdapter(PlatformAdapter):
    def __init__(self, content: str = "hello") -> None:
        self.content = content
        self.sent: list[str] = []

    async def verify_request(self, raw):  # noqa: ANN001
        return True

    async def extract_message(self, raw):  # noqa: ANN001
        return InboundMessage(
            platform="probe",
            message_id="msg_001",
            user_id="uid_1",
            chat_id="chat_1",
            chat_type="dm",
            content=self.content,
        )

    async def extract_user(self, raw):  # noqa: ANN001
        return PlatformUser(user_id="uid_1", platform="probe", display_name="Tester")

    async def send_message(self, target, content, msg_type="text"):  # noqa: ANN001
        self.sent.append(content)
        return SendResult(success=True, message_id="msg_out")

    async def send_reaction(self, message_id, emoji):  # noqa: ANN001
        return SendResult(success=False, error="no reactions")

    def platform_name(self) -> str:
        return "probe"


class _FakeAssembler:
    """返回最小 AgentContext（带 system_parts / messages），供网关管线使用。"""

    async def assemble(self, msg, session_id, profile_id, **kwargs):  # noqa: ANN001
        return AgentContext(
            system_parts=["SYS"],
            messages=list(kwargs.get("session_history") or []),
        )


def _router(tmp_path: Path) -> AgentRouter:
    return AgentRouter(
        mode="shared",
        db_path=str(tmp_path / "router.db"),
        profile_names=["probe"],
        default_profile="probe",
    )


def _registry() -> ToolRegistry:
    registry = ToolRegistry()

    async def _noop(text: str = "") -> str:
        return f"ok: {text}"

    for name in ("echo", "terminal", "read_file"):
        registry.register(probe_tool(name, _noop))
    return registry


def _text_response(text: str) -> dict:
    return {
        "content": text,
        "tool_calls": [],
        "usage": {"input_tokens": 1, "output_tokens": 1},
        "finish_reason": "end_turn",
    }


def _tool_call_response(turn: int, content: str = "") -> dict:
    return {
        "content": content,
        "tool_calls": [
            {"id": f"t{turn}", "name": "echo", "input": {"text": f"{turn}"}},
        ],
        "usage": {"input_tokens": 10, "output_tokens": 3},
        "finish_reason": "tool_calls",
    }


class _ScriptedLLM:
    """假 LLM：按脚本返回；脚本元素为 ``None`` ⇒ 挂起（模拟进行中的回合）。"""

    def __init__(self, responses: list[dict | None]) -> None:
        self._responses = responses
        self.calls: list[dict] = []
        self.mock = AsyncMock()
        self.mock.chat.side_effect = self._chat

    async def _chat(self, messages, tools=None, system=None):  # noqa: ANN001
        self.calls.append(
            {"messages": copy.deepcopy(messages), "tools": tools, "system": system}
        )
        response = self._responses[min(len(self.calls) - 1, len(self._responses) - 1)]
        if response is None:
            await asyncio.Event().wait()  # hang until cancelled
        return response


@pytest.fixture(autouse=True)
def _zh_locale():
    set_locale("zh")
    yield
    set_locale("en")


# ══════════════════════════════════════════════════════════════════════
# A. TurnJournal 单元语义
# ══════════════════════════════════════════════════════════════════════

class TestTurnJournalLifecycle:
    def test_flush_interrupted_persists_user_tools_partial_and_status(self, tmp_path):
        db = tmp_path / "runtime.db"
        SessionManager(db_path=str(db)).ensure_schema()
        journal = TurnJournal(str(db), reconcile=True, reconcile_profiles=("probe",))

        turn_id = journal.begin_turn(
            session_id="sess-1",
            profile_id="probe",
            user_content="please deploy",
            origin="feishu",
            sender_id="ou_1",
            sender_name="Alice",
            sender_type="user",
            sender_uid="uid_1",
        )
        journal.note_tool(turn_id, "terminal", ok=True, elapsed_ms=120)
        journal.note_tool(turn_id, "write_file", ok=False, elapsed_ms=5)
        journal.note_model_turn(turn_id, turn=1, partial_text="先检查配置…")
        journal.note_steer(turn_id, "补充：用 dev 环境")

        assert journal.flush_interrupted("sigterm") == 1
        assert journal.flush_interrupted("sigterm") == 0, "重复 flush 必须幂等"

        rows = _rows(db)
        assert len(rows) == 1
        row = rows[0]
        assert row["turn_id"] == turn_id
        assert row["status"] == "interrupted"
        assert row["interrupt_reason"] == "sigterm"
        assert row["user_content"] == "please deploy"
        assert row["steer_text"] == "补充：用 dev 环境"
        assert row["partial_content"] == "先检查配置…"
        assert row["tool_count"] == 2
        assert row["model_turns"] == 1
        assert row["ended_at"]
        trace = json.loads(row["tool_trace"])
        assert trace == [
            {"tool": "terminal", "ok": True, "ms": 120},
            {"tool": "write_file", "ok": False, "ms": 5},
        ]

    def test_complete_turn_marks_completed_and_keeps_final_reply(self, tmp_path):
        db = tmp_path / "runtime.db"
        SessionManager(db_path=str(db)).ensure_schema()
        journal = TurnJournal(str(db))

        turn_id = journal.begin_turn(
            session_id="sess-1", profile_id="probe", user_content="hi"
        )
        journal.note_tool(turn_id, "echo", ok=True, elapsed_ms=1)
        journal.note_model_turn(turn_id, turn=1, partial_text="hi back")
        journal.complete_turn(turn_id, assistant_content="✅ hi back")

        row = _rows(db)[0]
        assert row["status"] == "completed"
        assert row["interrupt_reason"] == ""
        assert row["assistant_content"] == "✅ hi back"
        assert row["tool_count"] == 1
        assert row["ended_at"]

        # 已完成行不再被 flush 覆盖
        assert journal.flush_interrupted("sigterm") == 0
        assert _rows(db)[0]["status"] == "completed"

    def test_reconcile_marks_leftover_inflight_rows_interrupted(self, tmp_path):
        db = tmp_path / "runtime.db"
        SessionManager(db_path=str(db)).ensure_schema()
        first = TurnJournal(str(db))
        crashed_id = first.begin_turn(
            session_id="sess-1", profile_id="probe", user_content="crashed turn"
        )
        done_id = first.begin_turn(
            session_id="sess-1", profile_id="probe", user_content="done turn"
        )
        first.complete_turn(done_id, assistant_content="ok")
        # 模拟进程被硬杀：crashed_id 残留 in_flight（updated_at 停在保守窗口之前），
        # 新进程启动对账（单 profile 口径）。
        _backdate(db, crashed_id, minutes=30)
        second = TurnJournal(str(db), reconcile=True, reconcile_profiles=("probe",))
        rows = {r["turn_id"]: r for r in _rows(db)}
        assert rows[crashed_id]["status"] == "interrupted"
        assert rows[crashed_id]["interrupt_reason"] == "process_restart"
        assert rows[crashed_id]["ended_at"]
        assert rows[done_id]["status"] == "completed"
        assert second.reconcile_interrupted() == 0, "无残留 in_flight 时不动行"

    def test_reconcile_only_touches_rows_of_scoped_profile(self, tmp_path):
        """两个 profile 同库 ⇒ 只对账本进程负责的 profile（GitHub #301）。"""
        db = tmp_path / "runtime.db"
        SessionManager(db_path=str(db)).ensure_schema()
        writer = TurnJournal(str(db))
        mine = writer.begin_turn(
            session_id="sess-alpha", profile_id="alpha", user_content="alpha turn"
        )
        other = writer.begin_turn(
            session_id="sess-beta", profile_id="beta", user_content="beta turn"
        )
        _backdate(db, mine, minutes=30)
        _backdate(db, other, minutes=30)

        restarted = TurnJournal(str(db), reconcile=True, reconcile_profiles=("alpha",))
        rows = {r["turn_id"]: r for r in _rows(db)}
        assert rows[mine]["status"] == "interrupted"
        assert rows[mine]["interrupt_reason"] == "process_restart"
        assert rows[other]["status"] == "in_flight", "其他 profile 的在途行不得被对账"
        assert rows[other]["interrupt_reason"] == ""
        assert rows[other]["ended_at"] is None
        assert restarted.reconcile_interrupted() == 0

    def test_reconcile_skips_rows_updated_within_stale_window(self, tmp_path):
        """活跃更新的行（窗口内）不得被误标；只有陈旧行才当残留。"""
        db = tmp_path / "runtime.db"
        SessionManager(db_path=str(db)).ensure_schema()
        writer = TurnJournal(str(db))
        live = writer.begin_turn(
            session_id="sess-live", profile_id="probe", user_content="long tool running"
        )
        stale = writer.begin_turn(
            session_id="sess-stale", profile_id="probe", user_content="crashed"
        )
        _backdate(db, stale, minutes=30)

        restarted = TurnJournal(str(db), reconcile=True, reconcile_profiles=("probe",))
        rows = {r["turn_id"]: r for r in _rows(db)}
        assert rows[live]["status"] == "in_flight", "窗口内更新过的行可能仍在跑"
        assert rows[live]["interrupt_reason"] == ""
        assert rows[stale]["status"] == "interrupted"
        assert rows[stale]["interrupt_reason"] == "process_restart"
        assert restarted.reconcile_interrupted() == 0
        assert RECONCILE_STALE_WINDOW_S >= 600, "陈旧窗口取保守值（≥10 分钟）"

    def test_reconcile_without_scope_is_noop(self, tmp_path):
        """没有 profile 作用域 ⇒ fail-closed：不做进程全局扫描。"""
        db = tmp_path / "runtime.db"
        SessionManager(db_path=str(db)).ensure_schema()
        writer = TurnJournal(str(db))
        leftover = writer.begin_turn(
            session_id="sess-1", profile_id="alpha", user_content="leftover"
        )
        _backdate(db, leftover, minutes=30)

        TurnJournal(str(db), reconcile=True)
        assert _rows(db)[0]["status"] == "in_flight", "无 scope 时不得扫全局表"
        assert TurnJournal(str(db)).reconcile_interrupted() == 0
        assert _rows(db)[0]["status"] == "in_flight"

    def test_interrupted_lookup_surfaces_once(self, tmp_path):
        db = tmp_path / "runtime.db"
        SessionManager(db_path=str(db)).ensure_schema()
        journal = TurnJournal(str(db))
        turn_id = journal.begin_turn(
            session_id="sess-1", profile_id="probe", user_content="task x"
        )
        journal.note_tool(turn_id, "terminal", ok=True, elapsed_ms=10)
        journal.note_model_turn(turn_id, turn=2, partial_text="partial answer")
        journal.flush_interrupted("sigterm")

        row = journal.latest_unsurfaced_interrupted("sess-1")
        assert row is not None and row["turn_id"] == turn_id
        assert journal.latest_unsurfaced_interrupted("other-sess") is None

        journal.mark_surfaced(turn_id)
        assert journal.latest_unsurfaced_interrupted("sess-1") is None

    def test_interrupt_session_only_targets_given_session(self, tmp_path):
        db = tmp_path / "runtime.db"
        SessionManager(db_path=str(db)).ensure_schema()
        journal = TurnJournal(str(db))
        keep = journal.begin_turn(session_id="sess-2", user_content="other")
        target = journal.begin_turn(session_id="sess-1", user_content="this one")
        journal.note_tool(target, "echo", ok=True, elapsed_ms=2)

        assert journal.interrupt_session("sess-1", reason="error") == 1
        rows = {r["turn_id"]: r for r in _rows(db)}
        assert rows[target]["status"] == "interrupted"
        assert rows[target]["interrupt_reason"] == "error"
        assert rows[target]["tool_count"] == 1
        assert rows[keep]["status"] == "in_flight"
        assert journal.complete_turn(keep, assistant_content="done") is None
        assert {r["turn_id"]: r["status"] for r in _rows(db)}[keep] == "completed"

    def test_disabled_journal_is_noop(self):
        journal = TurnJournal(None)
        turn_id = journal.begin_turn(session_id="s", user_content="hi")
        assert turn_id
        journal.note_tool(turn_id, "echo")
        journal.note_model_turn(turn_id, turn=1, partial_text="x")
        journal.note_steer(turn_id, "y")
        assert journal.flush_interrupted() == 0
        journal.complete_turn(turn_id, assistant_content="z")
        assert journal.latest_unsurfaced_interrupted("s") is None
        journal.mark_surfaced(turn_id)
        assert journal.reconcile_interrupted() == 0


class TestReconcileScopeWiring:
    """create_gateway 把本进程负责的 profile 集合交给 TurnJournal（GitHub #301）。"""

    def test_standalone_gateway_reconciles_only_bound_profile(self, tmp_path):
        db = tmp_path / "runtime.db"
        SessionManager(db_path=str(db)).ensure_schema()
        writer = TurnJournal(str(db))
        own = writer.begin_turn(
            session_id="sess-alpha", profile_id="alpha", user_content="alpha turn"
        )
        other = writer.begin_turn(
            session_id="sess-beta", profile_id="beta", user_content="beta turn"
        )
        _backdate(db, own, minutes=30)
        _backdate(db, other, minutes=30)

        gw = create_gateway(
            MagicMock(spec=PlatformAdapter),
            mode="standalone",
            bound_profile="alpha",
            db_path=str(tmp_path / "memory.db"),
            runtime_db_path=str(db),
        )

        journal = gw.turn_journal
        assert journal is not None
        assert journal.reconcile_profiles == frozenset({"alpha"})
        rows = {r["turn_id"]: r for r in _rows(db)}
        assert rows[own]["status"] == "interrupted"
        assert rows[other]["status"] == "in_flight", "别的 gateway 的在途回合不得被误标"

    def test_shared_gateway_reconciles_only_managed_profiles(self, tmp_path):
        db = tmp_path / "runtime.db"
        SessionManager(db_path=str(db)).ensure_schema()
        writer = TurnJournal(str(db))
        rows_in = {
            name: writer.begin_turn(
                session_id=f"sess-{name}", profile_id=name, user_content=f"{name} turn"
            )
            for name in ("alpha", "beta", "gamma")
        }
        for turn_id in rows_in.values():
            _backdate(db, turn_id, minutes=30)

        gw = create_gateway(
            MagicMock(spec=PlatformAdapter),
            mode="shared",
            db_path=str(tmp_path / "memory.db"),
            runtime_db_path=str(db),
            profile_names=["alpha", "beta"],
            default_profile="alpha",
        )

        journal = gw.turn_journal
        assert journal is not None
        assert journal.reconcile_profiles == frozenset({"alpha", "beta"})
        rows = {r["turn_id"]: r for r in _rows(db)}
        assert rows[rows_in["alpha"]]["status"] == "interrupted"
        assert rows[rows_in["beta"]]["status"] == "interrupted"
        assert rows[rows_in["gamma"]]["status"] == "in_flight", "未托管的 profile 不得被扫"

    def test_gateway_without_any_profile_scope_does_not_sweep(self, tmp_path):
        db = tmp_path / "runtime.db"
        SessionManager(db_path=str(db)).ensure_schema()
        writer = TurnJournal(str(db))
        leftover = writer.begin_turn(
            session_id="sess-1", profile_id="alpha", user_content="leftover"
        )
        _backdate(db, leftover, minutes=30)

        gw = create_gateway(
            MagicMock(spec=PlatformAdapter),
            mode="shared",
            db_path=str(tmp_path / "memory.db"),
            runtime_db_path=str(db),
        )

        journal = gw.turn_journal
        assert journal is not None
        assert journal.reconcile_profiles == frozenset()
        assert _rows(db)[0]["status"] == "in_flight", "无托管 profile ⇒ fail-closed"


class TestInterruptedNotice:
    def test_notice_contains_user_tools_partial_and_side_effect_warning(self):
        notice = format_interrupted_notice({
            "turn_id": "t1",
            "interrupt_reason": "sigterm",
            "started_at": "2026-12-18 10:48:03",
            "user_content": "deploy the fix",
            "partial_content": "config updated, restarting…",
            "steer_text": "use dev env",
            "tool_trace": json.dumps([
                {"tool": "terminal", "ok": True, "ms": 10},
                {"tool": "terminal", "ok": True, "ms": 5},
                {"tool": "write_file", "ok": True, "ms": 1},
            ]),
            "tool_count": 3,
        })
        assert "被中断" in notice
        assert "sigterm" in notice
        assert "deploy the fix" in notice
        assert "terminal ×2" in notice and "write_file ×1" in notice
        assert "config updated, restarting…" in notice
        assert "use dev env" in notice
        # 必须提醒先核对副作用（避免重启后盲目重复不可幂等操作）
        assert "副作用" in notice or "side effects" in notice

    def test_empty_row_returns_empty_notice(self):
        assert format_interrupted_notice({}) == ""


# ══════════════════════════════════════════════════════════════════════
# B/C. 网关集成：进行中 flush / 正常 turn / 重启提示
# ══════════════════════════════════════════════════════════════════════

def _make_core(tmp_path: Path, *, agent_fn=None, content: str = "hello"):
    db = tmp_path / "runtime.db"
    sm = SessionManager(db_path=str(db))
    sm.ensure_schema()
    journal = TurnJournal(str(db), reconcile=True, reconcile_profiles=("probe",))
    adapter = _RecordingAdapter(content=content)
    core = GatewayCore(
        adapter=adapter,
        router=_router(tmp_path),
        delivery=DeliveryEngine(),
        session_manager=sm,
        context_assembler=_FakeAssembler(),
        agent_fn=agent_fn,
        profile_config_loader=lambda pid: {
            "model": {"default": "test-model"},
            "runtime": {"length_continuation_max": 0},
            "max_turns": 6,
        },
        turn_journal=journal,
    )
    return core, adapter, db, journal


@pytest.mark.asyncio
async def test_sigterm_mid_turn_persists_interrupted_turn(tmp_path):
    """真实 loop + 桩 LLM 挂起在第二轮 ⇒ 模拟 SIGTERM flush ⇒ 台账留档。"""

    async def loop_agent(user_message, cfg, **kwargs):  # noqa: ANN001
        return await loop_mod.agent_loop_outcome(
            user_message, cfg, registry=_registry(), **kwargs
        )

    core, adapter, db, _journal = _make_core(tmp_path, agent_fn=loop_agent)
    llm = _ScriptedLLM([
        _tool_call_response(1, content="先看看配置…"),
        None,  # 第二轮挂起 = turn 进行中
    ])

    with patch("shepherd.core.loop.LLM") as llm_cls:
        llm_cls.from_merged_config.return_value = llm.mock
        task = asyncio.create_task(core.process({"event": {"message": {}}}))
        # 等台账出现「已执行工具 + 部分输出」的在途行
        for _ in range(200):
            rows = _rows(db)
            if rows and rows[0]["tool_count"] >= 1 and rows[0]["partial_content"]:
                break
            await asyncio.sleep(0.02)
        else:  # pragma: no cover - 诊断信息
            pytest.fail(f"in-flight turn never recorded: {_rows(db)}")

        row = _rows(db)[0]
        assert row["status"] == "in_flight"
        assert row["user_content"] == "hello"
        assert row["partial_content"] == "先看看配置…"
        assert json.loads(row["tool_trace"])[0]["tool"] == "echo"

        # 等价于 SIGTERM 路径（run_feishu._shutdown_handler → core.flush_inflight_turns）
        flushed = core.flush_inflight_turns(reason="sigterm")
        assert flushed == 1
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    # 进程被杀（cancel）后：台账可读到中断回合的完整留档
    row = _rows(db)[0]
    assert row["status"] == "interrupted"
    assert row["interrupt_reason"] == "sigterm"
    assert row["user_content"] == "hello"
    assert row["partial_content"] == "先看看配置…"
    assert row["model_turns"] == 1
    trace = json.loads(row["tool_trace"])
    assert trace[0]["tool"] == "echo" and trace[0]["ok"] is True
    # 正常收尾落库未发生（没有任何伪装成「已完成」的 assistant 行）
    msgs = _messages(db)
    assert not any(m["role"] == "assistant" for m in msgs)
    assert adapter.sent == []


@pytest.mark.asyncio
async def test_pipeline_exception_marks_turn_interrupted(tmp_path):
    """管线异常（非 SIGTERM）⇒ 台账标 interrupted，不留 in_flight 僵尸行。"""
    class _ExplodingAssembler:
        async def assemble(self, msg, session_id, profile_id, **kwargs):  # noqa: ANN001
            raise RuntimeError("assembler blew up")

    db = tmp_path / "runtime.db"
    sm = SessionManager(db_path=str(db))
    sm.ensure_schema()
    journal = TurnJournal(str(db), reconcile=True, reconcile_profiles=("probe",))
    core = GatewayCore(
        adapter=_RecordingAdapter(),
        router=_router(tmp_path),
        delivery=DeliveryEngine(),
        session_manager=sm,
        context_assembler=_ExplodingAssembler(),
        profile_config_loader=lambda pid: {"model": {"default": "test-model"}},
        turn_journal=journal,
    )

    with pytest.raises(RuntimeError, match="assembler blew up"):
        await core.process({"event": {"message": {}}})

    rows = _rows(db)
    assert len(rows) == 1
    assert rows[0]["status"] == "interrupted"
    assert rows[0]["interrupt_reason"] == "error"
    assert rows[0]["user_content"] == "hello"
    # 崩溃兜底仍然生效：user 消息补存到 messages
    msgs = _messages(db)
    assert [m["role"] for m in msgs] == ["user"]


@pytest.mark.asyncio
async def test_normal_turn_unchanged_and_records_completed(tmp_path):
    """正常 turn：messages 落库照旧（user+assistant），台账标 completed。"""

    async def loop_agent(user_message, cfg, **kwargs):  # noqa: ANN001
        return await loop_mod.agent_loop_outcome(
            user_message, cfg, registry=_registry(), **kwargs
        )

    core, adapter, db, _journal = _make_core(tmp_path, agent_fn=loop_agent)
    llm = _ScriptedLLM([
        _tool_call_response(1),
        _text_response("任务完成，配置已更新。"),
    ])

    with patch("shepherd.core.loop.LLM") as llm_cls:
        llm_cls.from_merged_config.return_value = llm.mock
        results = await core.process({"event": {"message": {}}})

    res = results[0]
    assert res["response"] and "任务完成，配置已更新。" in res["response"]
    assert adapter.sent and "任务完成，配置已更新。" in adapter.sent[-1]

    # 台账：completed + 最终回复 + 工具轨迹 + 模型轮次
    row = _rows(db)[0]
    assert row["status"] == "completed"
    assert row["assistant_content"] == res["response"]
    assert row["tool_count"] == 1
    assert row["model_turns"] == 2
    assert json.loads(row["tool_trace"]) == [
        {"tool": "echo", "ok": True, "ms": 0}
    ] or json.loads(row["tool_trace"])[0]["tool"] == "echo"

    # 正常收尾时序不变：messages 仍由 _finalize_profile_session 落 user + assistant
    msgs = _messages(db)
    assert [m["role"] for m in msgs] == ["user", "assistant"]
    assert msgs[0]["content"] == "hello"
    assert "任务完成，配置已更新。" in msgs[1]["content"]


@pytest.mark.asyncio
async def test_restarted_session_gets_interrupted_turn_notice_once(tmp_path):
    """重启后下一回合：system prompt 注入中断摘要，且只注入一次。"""
    captured: list[AgentContext] = []

    async def capturing_agent(user_message, cfg, **kwargs):  # noqa: ANN001
        captured.append(kwargs.get("ctx"))
        return "继续处理后的回复"

    core, _adapter, db, journal = _make_core(tmp_path, agent_fn=capturing_agent)
    # 预置一条中断记录（等价于上一进程 SIGTERM 后留档）
    old_id = journal.begin_turn(
        session_id="", profile_id="probe", user_content="上次的任务"
    )
    journal.note_tool(old_id, "terminal", ok=True, elapsed_ms=20)
    journal.note_model_turn(old_id, turn=3, partial_text="正在写文件…")
    journal.flush_interrupted("sigterm")

    # 让本回合落到同一会话：复用旧行对应的 session_id（begin 时未知，改为按会话查）
    # —— 这里直接改写旧行的 session_id 为新会话 id（模拟同会话重启）。
    conn = sqlite3.connect(str(db))
    first_session = core.session_manager.get_or_create(
        user_id="uid_1", chat_id="chat_1", chat_type="dm", profile_id="probe"
    )
    conn.execute(
        "UPDATE turn_journal SET session_id = ? WHERE turn_id = ?",
        (first_session, old_id),
    )
    conn.commit()
    conn.close()

    results = await core.process({"event": {"message": {}}})
    assert results[0]["response"]
    assert len(captured) == 1
    system_text = "\n".join(captured[0].system_parts)
    assert "被中断" in system_text
    assert "上次的任务" in system_text
    assert "terminal" in system_text
    assert "正在写文件…" in system_text
    assert "副作用" in system_text or "side effects" in system_text
    assert journal.latest_unsurfaced_interrupted(first_session) is None

    # 第二回合不再重复注入
    captured.clear()
    await core.process({"event": {"message": {}}})
    assert len(captured) == 1
    assert "被中断" not in "\n".join(captured[0].system_parts)


# ══════════════════════════════════════════════════════════════════════
# D. 关停接线静态守卫
# ══════════════════════════════════════════════════════════════════════

def _call_names(node: ast.AST) -> list[str]:
    """按源码出现顺序返回一个函数体内的调用名（含属性链 / 链式调用）。"""
    names: list[str] = []

    def _dotted(expr: ast.AST) -> str:
        if isinstance(expr, ast.Name):
            return expr.id
        if isinstance(expr, ast.Attribute):
            base = _dotted(expr.value)
            return f"{base}.{expr.attr}" if base else expr.attr
        if isinstance(expr, ast.Call):
            return _dotted(expr.func)
        return ""

    class _Visitor(ast.NodeVisitor):
        def visit_Call(self, node: ast.Call) -> None:  # noqa: N802
            names.append(_dotted(node.func))
            self.generic_visit(node)

    _Visitor().visit(node)
    return names


def _func_def(tree: ast.Module, name: str) -> ast.FunctionDef:
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name == name:
            return node
    raise AssertionError(f"function {name} not found")


def test_shutdown_handler_flushes_turns_before_forced_exit():
    tree = ast.parse(RUN_FEISHU.read_text(encoding="utf-8"))

    handler_calls = _call_names(_func_def(tree, "_shutdown_handler"))
    assert "_flush_inflight_turns_on_stop" in handler_calls
    flush_idx = handler_calls.index("_flush_inflight_turns_on_stop")
    assert flush_idx < handler_calls.index("_drain_imprint_on_stop"), (
        "flush 必须在慢收尾（刻印 drain）之前 ⇒ 不被挤出 3 秒窗口"
    )
    timer_idx = next(
        (i for i, n in enumerate(handler_calls) if n.startswith("threading.Timer")),
        None,
    )
    assert timer_idx is not None and flush_idx < timer_idx, (
        "flush 必须在 os._exit 计时器启动之前完成"
    )

    flush_calls = _call_names(_func_def(tree, "_flush_inflight_turns_on_stop"))
    assert "gateway.flush_inflight_turns" in flush_calls


# ══════════════════════════════════════════════════════════════════════
# E. DDL 双写一致 + 载体声明
# ══════════════════════════════════════════════════════════════════════

def _normalized_statements(sql: str) -> list[str]:
    statements: list[str] = []
    buf: list[str] = []
    for line in sql.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("--"):
            continue
        buf.append(line)
        joined = "\n".join(buf)
        if sqlite3.complete_statement(joined):
            statements.append(" ".join(joined.split()).casefold().rstrip(";").strip())
            buf = []
    return statements


def test_runtime_ddl_matches_migration_034():
    file_statements = _normalized_statements(MIGRATION_034.read_text(encoding="utf-8"))
    runtime_statements = [
        " ".join(statement.split()).casefold().rstrip(";").strip()
        for statement in TURN_JOURNAL_DDL
    ]
    assert runtime_statements == file_statements, (
        "034_turn_journal.sql 与 gateway/turn_journal.py::TURN_JOURNAL_DDL 已漂移；"
        "改 DDL 时两边同时改"
    )
    assert any(s.startswith("create table") for s in file_statements)
    assert any(s.startswith("create index") for s in file_statements)


def test_migration_034_declares_runtime_carrier():
    migration = Migration(
        version=34,
        name=MIGRATION_034.stem,
        path=str(MIGRATION_034),
        description=MIGRATION_034.stem,
    )
    assert MigrationRunner._declared_carrier(migration) == "runtime"


def test_ensure_schema_creates_turn_journal_table(tmp_path):
    db = tmp_path / "runtime.db"
    SessionManager(db_path=str(db)).ensure_schema()
    conn = sqlite3.connect(str(db))
    try:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(turn_journal)")}
    finally:
        conn.close()
    assert {"turn_id", "session_id", "status", "user_content", "partial_content",
            "assistant_content", "tool_trace", "surfaced_at"} <= cols
