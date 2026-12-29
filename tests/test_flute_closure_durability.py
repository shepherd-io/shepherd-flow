"""牧笛收尾声明持久化与中断重放（GitHub #306）· Durable closure declarations.

设计：``docs/design/flute-adapter.md`` §3.10。

验收点:
  A. 声明落库：回合上下文绑定了 ``(turn_id, profile_id, runtime.db)`` 时，
     ``declare_closure`` 把最后一次声明 upsert 进 ``flute_closure_outbox``；
     没有绑定 ⇒ 纯内存行为逐字不变。
  B. 边界回写：``write_declared_closures`` 成功 ⇒ ``delivered``；失败 ⇒
     ``attempts+1`` + ``last_error``，行留 ``pending``。
  C. 中断重放：回合被 SIGTERM ``interrupted`` 后重启，``replay_pending_closures``
     用**同一把** ``msg_id``（``stable_msg_id``）幂等补投；成功即 ``delivered``，
     再跑不重复发。
  D. 重试有界：补投失败累加 attempts；达到上限 ⇒ ``abandoned`` 且会话进未闭合
     可见面；``completed`` / ``in_flight`` 的回合不重放；profile 之间隔离。
  E. 旧数据兼容：老 runtime.db（只有 turn_journal）补建 outbox 表不影响既有行；
     outbox 行不存在的中断回合不被重放。
  F. 网关调用点：真实 ``GatewayCore`` 回合里 ``declare_closure`` 落库（绑定生效）；
     中断后重启补投成功。
  G. DDL 双写一致 + 迁移 037 的 ``carrier-db: runtime`` 声明。
"""

from __future__ import annotations

import ast
import asyncio
import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from shepherd import flute_closure as fc
from shepherd.context.builder import AgentContext
from shepherd.core.loop import set_locale
from shepherd.gateway.adapter_base import (
    InboundMessage,
    PlatformAdapter,
    PlatformUser,
    SendResult,
)
from shepherd.gateway.core import GatewayCore, SessionManager
from shepherd.gateway.delivery import DeliveryEngine
from shepherd.gateway.router import AgentRouter
from shepherd.gateway.turn_journal import TurnJournal
from shepherd.migration_runner import Migration, MigrationRunner

SRC = Path(__file__).resolve().parents[1] / "src" / "shepherd"
RUN_FEISHU = SRC / "gateway" / "run_feishu.py"
MIGRATION_037 = SRC / "migrations-runtime" / "037_flute_closure_outbox.sql"

PEER = "shepherd:peer-a"
PEER_B = "shepherd:peer-b"
CONV = "conv-abc123"
CONV_B = "conv-def456"


# ══════════════════════════════════════════════════════════════════════
# helpers
# ══════════════════════════════════════════════════════════════════════

@pytest.fixture(autouse=True)
def _clean_closure_state():
    fc.reset_state()
    yield
    fc.reset_state()


def _table_exists(db: Path, table: str) -> bool:
    conn = sqlite3.connect(str(db))
    try:
        return (
            conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
            ).fetchone()
            is not None
        )
    finally:
        conn.close()


def _outbox_rows(db: Path) -> list[dict]:
    conn = sqlite3.connect(str(db))
    conn.row_factory = sqlite3.Row
    try:
        return [
            dict(r)
            for r in conn.execute("SELECT * FROM flute_closure_outbox ORDER BY rowid")
        ]
    finally:
        conn.close()


def _turn_rows(db: Path) -> list[dict]:
    conn = sqlite3.connect(str(db))
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute("SELECT * FROM turn_journal ORDER BY rowid")]
    finally:
        conn.close()


def _declare_in_turn(
    db: Path,
    *,
    profile_id: str = "probe",
    peer: str = PEER,
    conv: str = CONV,
    body: str = "交付正文",
    closure_type: str = "deliver",
    story_id: str = "story-1",
):
    """起一个回合 + 绑定台账 + 登记一条声明（返回 ``(journal, turn_id, record, token)``）."""
    journal = TurnJournal(str(db))
    turn_id = journal.begin_turn(
        session_id="session-1", profile_id=profile_id, user_content="in", origin="flute"
    )
    token = fc.bind_turn(turn_id, db_path=str(db), profile_id=profile_id)
    fc.begin_round(peer=peer, conversation_id=conv)
    record = fc.declare_closure(
        target=peer,
        closure_type=closure_type,
        body=body,
        conversation_id=conv,
        story_id=story_id,
    )
    return journal, turn_id, record, token


# ══════════════════════════════════════════════════════════════════════
# A. 声明落库 · Declaration is persisted
# ══════════════════════════════════════════════════════════════════════

def test_declaration_is_persisted_when_a_turn_is_bound(tmp_path):
    db = tmp_path / "runtime.db"
    _journal, turn_id, record, token = _declare_in_turn(db)
    try:
        rows = _outbox_rows(db)
    finally:
        fc.reset_turn(token)
    assert len(rows) == 1
    row = rows[0]
    assert row["profile_id"] == "probe"
    assert row["peer_key"] == PEER
    assert row["conversation_id"] == CONV
    assert row["target"] == PEER
    assert row["closure_type"] == "deliver"
    assert row["body"] == "交付正文"
    assert row["story_id"] == "story-1"
    assert row["turn_id"] == turn_id
    assert row["msg_id"] == record["msg_id"] == fc.stable_msg_id(CONV, "deliver", "交付正文")
    assert row["status"] == "pending"
    assert row["attempts"] == 0
    assert row["delivered_at"] is None


def test_without_a_turn_binding_the_memory_path_is_unchanged(tmp_path):
    """无回合绑定（单测 / 非网关调用）⇒ 不落库，纯内存行为逐字不变。"""
    db = tmp_path / "runtime.db"
    fc.begin_round(peer=PEER, conversation_id=CONV)
    rec = fc.declare_closure(
        target=PEER, closure_type="deliver", body="只走内存", conversation_id=CONV
    )
    assert [r["body"] for r in fc.pending_declarations()] == ["只走内存"]
    assert "_persist" not in rec
    assert not _table_exists(db, "flute_closure_outbox")


def test_last_declaration_wins_in_outbox_too(tmp_path):
    db = tmp_path / "runtime.db"
    journal = TurnJournal(str(db))
    turn_id = journal.begin_turn(session_id="s", profile_id="probe", user_content="in")
    token = fc.bind_turn(turn_id, db_path=str(db), profile_id="probe")
    try:
        fc.begin_round(peer=PEER, conversation_id=CONV)
        fc.declare_closure(
            target=PEER, closure_type="deliver", body="一稿", conversation_id=CONV
        )
        later = fc.declare_closure(
            target=PEER, closure_type="deliver", body="终稿", conversation_id=CONV
        )
    finally:
        fc.reset_turn(token)
    rows = _outbox_rows(db)
    assert len(rows) == 1, "同键声明在 outbox 里变成多行（会重复补投）"
    assert rows[0]["body"] == "终稿"
    assert rows[0]["msg_id"] == later["msg_id"]
    assert rows[0]["attempts"] == 0


def test_a_new_declaration_after_delivery_resets_the_outbox_row(tmp_path):
    db = tmp_path / "runtime.db"
    journal = TurnJournal(str(db))
    turn_id = journal.begin_turn(session_id="s", profile_id="probe", user_content="in")
    token = fc.bind_turn(turn_id, db_path=str(db), profile_id="probe")
    try:
        fc.begin_round(peer=PEER, conversation_id=CONV)
        fc.declare_closure(
            target=PEER, closure_type="deliver", body="第一轮", conversation_id=CONV
        )

        async def deliver(record):
            return SendResult(success=True, message_id="m-1")

        asyncio.run(fc.write_declared_closures(deliver))
        assert _outbox_rows(db)[0]["status"] == "delivered"

        # 下一回合同会话再次声明（比如被中断后重新交付/换正文）⇒ 回到 pending
        fc.begin_round(peer=PEER, conversation_id=CONV)
        fc.declare_closure(
            target=PEER, closure_type="deliver", body="第二轮", conversation_id=CONV
        )
    finally:
        fc.reset_turn(token)
    row = _outbox_rows(db)[0]
    assert row["status"] == "pending"
    assert row["body"] == "第二轮"
    assert row["attempts"] == 0
    assert row["delivered_at"] is None


# ══════════════════════════════════════════════════════════════════════
# B. 回合边界回写 · Boundary writes back the outcome
# ══════════════════════════════════════════════════════════════════════

async def test_round_boundary_success_marks_delivered_and_replay_is_a_noop(tmp_path):
    db = tmp_path / "runtime.db"
    journal, _turn_id, _record, token = _declare_in_turn(db)
    fc.reset_turn(token)
    sent: list[dict] = []

    async def deliver(rec):
        sent.append(rec)
        return SendResult(success=True, message_id="m-1")

    outcomes = await fc.write_declared_closures(deliver)
    assert outcomes[0]["ok"] is True
    row = _outbox_rows(db)[0]
    assert row["status"] == "delivered"
    assert row["delivered_at"]
    assert row["last_error"] == ""

    # 进程在交付后、别处被 SIGTERM：回合记为 interrupted，但声明已写出 ⇒ 不重放
    journal.flush_interrupted("sigterm")
    fc.reset_state()
    replayed: list[dict] = []

    async def replay_deliver(rec):
        replayed.append(rec)
        return SendResult(success=True, message_id="m-1")

    out = await fc.replay_pending_closures(
        replay_deliver, db_path=str(db), profile_id="probe"
    )
    assert out == [] and replayed == []


async def test_round_boundary_failure_increments_attempts_and_keeps_pending(tmp_path):
    db = tmp_path / "runtime.db"
    _journal, _turn_id, record, token = _declare_in_turn(db)
    fc.reset_turn(token)

    async def deliver(rec):
        return SendResult(success=False, error="HTTP 503: downstream busy")

    outcomes = await fc.write_declared_closures(deliver)
    assert outcomes[0]["ok"] is False
    row = _outbox_rows(db)[0]
    assert row["status"] == "pending"
    assert row["attempts"] == 1
    assert "HTTP 503" in row["last_error"]
    assert row["delivered_at"] is None
    assert row["msg_id"] == record["msg_id"]


# ══════════════════════════════════════════════════════════════════════
# C. 中断重放 · Interrupted turn replay (the GitHub #306 bug)
# ══════════════════════════════════════════════════════════════════════

async def test_sigterm_interrupted_turn_replays_the_declared_closure(tmp_path):
    """SIGTERM 打断的牧笛回合：声明不丢，重启后用同一把 msg_id 幂等补投。"""
    db = tmp_path / "runtime.db"
    journal, _turn_id, record, token = _declare_in_turn(db)
    fc.reset_turn(token)

    # SIGTERM：回合标 interrupted，回合边界从未跑过（声明还没写出）
    assert journal.flush_interrupted("sigterm") == 1
    assert _turn_rows(db)[0]["status"] == "interrupted"
    assert _outbox_rows(db)[0]["status"] == "pending"

    # 模拟新进程：内存状态全丢（声明表 / 可见面）
    fc.reset_state()
    assert fc.pending_declarations() == [] and fc.unclosed_sessions() == []

    calls: list[dict] = []

    async def deliver(rec):
        calls.append(rec)
        return SendResult(success=True, message_id="m-1")

    outcomes = await fc.replay_pending_closures(
        deliver, db_path=str(db), profile_id="probe"
    )
    assert len(outcomes) == 1 and outcomes[0]["ok"] is True
    assert len(calls) == 1
    replayed = calls[0]
    assert replayed["msg_id"] == record["msg_id"], "补投没有沿用原来的幂等键"
    assert replayed["msg_id"] == fc.stable_msg_id(CONV, "deliver", "交付正文")
    assert replayed["target"] == PEER
    assert replayed["closure_type"] == "deliver"
    assert replayed["body"] == "交付正文"
    assert replayed["conversation_id"] == CONV
    assert replayed["story_id"] == "story-1"
    assert replayed["replayed"] is True
    assert _outbox_rows(db)[0]["status"] == "delivered"

    # 幂等：再跑一次（比如下次重启）不会重复发
    again = await fc.replay_pending_closures(
        deliver, db_path=str(db), profile_id="probe"
    )
    assert again == [] and len(calls) == 1


async def test_replay_retries_then_succeeds_and_clears_the_visible_surface(tmp_path):
    db = tmp_path / "runtime.db"
    journal, _turn_id, record, token = _declare_in_turn(db)
    fc.reset_turn(token)
    journal.flush_interrupted("sigterm")
    fc.reset_state()

    async def failing(rec):
        return SendResult(success=False, error="HTTP 503: busy")

    first = await fc.replay_pending_closures(
        failing, db_path=str(db), profile_id="probe"
    )
    assert first[0]["ok"] is False and first[0]["attempts"] == 1
    assert first[0]["status"] == "pending"
    row = _outbox_rows(db)[0]
    assert row["attempts"] == 1 and "HTTP 503" in row["last_error"]
    unclosed = fc.unclosed_sessions()
    assert [(u["target"], u["conversation_id"], u["reason"]) for u in unclosed] == [
        (PEER, CONV, "replay-failed")
    ]

    second = await fc.replay_pending_closures(
        failing, db_path=str(db), profile_id="probe"
    )
    assert second[0]["attempts"] == 2 and second[0]["status"] == "pending"

    seen: list[str] = []

    async def ok(rec):
        seen.append(rec["msg_id"])
        return SendResult(success=True, message_id="m-2")

    third = await fc.replay_pending_closures(ok, db_path=str(db), profile_id="probe")
    assert third[0]["ok"] is True and seen == [record["msg_id"]]
    assert _outbox_rows(db)[0]["status"] == "delivered"
    assert fc.unclosed_sessions() == []


async def test_replay_abandons_after_max_attempts_and_leaves_it_visible(tmp_path):
    db = tmp_path / "runtime.db"
    journal, _turn_id, _record, token = _declare_in_turn(db)
    fc.reset_turn(token)
    journal.flush_interrupted("sigterm")
    fc.reset_state()
    calls: list[dict] = []

    async def failing(rec):
        calls.append(rec)
        return SendResult(success=False, error="HTTP 503: busy")

    first = await fc.replay_pending_closures(
        failing, db_path=str(db), profile_id="probe", max_attempts=2
    )
    assert first[0]["status"] == "pending" and first[0]["attempts"] == 1
    second = await fc.replay_pending_closures(
        failing, db_path=str(db), profile_id="probe", max_attempts=2
    )
    assert second[0]["attempts"] == 2 and second[0]["status"] == "abandoned"
    assert _outbox_rows(db)[0]["status"] == "abandoned"
    unclosed = fc.unclosed_sessions()
    assert any(u["conversation_id"] == CONV for u in unclosed)
    assert PEER in fc.surface_notice()

    # 已放弃 ⇒ 后续启动不再重试
    third = await fc.replay_pending_closures(
        failing, db_path=str(db), profile_id="probe", max_attempts=2
    )
    assert third == [] and len(calls) == 2


# ══════════════════════════════════════════════════════════════════════
# D. 重放范围 · Which turns are eligible
# ══════════════════════════════════════════════════════════════════════

async def test_completed_or_in_flight_turns_are_not_replayed(tmp_path):
    db = tmp_path / "runtime.db"
    journal = TurnJournal(str(db))

    def declare_for(turn_id: str, profile: str, peer: str, conv: str) -> None:
        token = fc.bind_turn(turn_id, db_path=str(db), profile_id=profile)
        try:
            fc.begin_round(peer=peer, conversation_id=conv)
            fc.declare_closure(
                target=peer, closure_type="deliver", body=f"{peer}-body", conversation_id=conv
            )
        finally:
            fc.reset_turn(token)

    done_turn = journal.begin_turn(session_id="s1", profile_id="probe", user_content="a")
    declare_for(done_turn, "probe", PEER, CONV)
    journal.complete_turn(done_turn, assistant_content="done")

    live_turn = journal.begin_turn(session_id="s2", profile_id="probe", user_content="b")
    declare_for(live_turn, "probe", PEER_B, CONV_B)

    fc.reset_state()
    calls: list[dict] = []

    async def deliver(rec):
        calls.append(rec)
        return SendResult(success=True)

    out = await fc.replay_pending_closures(deliver, db_path=str(db), profile_id="probe")
    assert out == [] and calls == [], "completed / in_flight 回合不该被启动补投"
    # 两行都还在 pending（等各自边界 / 对账）
    assert {r["status"] for r in _outbox_rows(db)} == {"pending"}


async def test_pending_row_without_a_turn_row_is_replayed(tmp_path):
    """回合行缺失（被清理 / 早于台账迁移的老数据）⇒ 视为可补（持久意图不丢）。"""
    db = tmp_path / "runtime.db"
    TurnJournal(str(db))  # 只建表
    outbox = fc.ClosureOutbox(str(db))
    outbox.record_pending(
        profile_id="probe", peer_key=PEER, target=PEER, conversation_id=CONV,
        closure_type="deliver", body="孤儿声明", story_id="",
        msg_id=fc.stable_msg_id(CONV, "deliver", "孤儿声明"), turn_id="ghost-turn",
    )
    calls: list[dict] = []

    async def deliver(rec):
        calls.append(rec)
        return SendResult(success=True)

    out = await fc.replay_pending_closures(deliver, db_path=str(db), profile_id="probe")
    assert len(out) == 1 and out[0]["ok"] is True and len(calls) == 1
    assert calls[0]["body"] == "孤儿声明"


async def test_replay_is_scoped_to_the_profile(tmp_path):
    db = tmp_path / "runtime.db"
    journal, _turn_id, _record, token = _declare_in_turn(db, profile_id="probe-a")
    fc.reset_turn(token)
    journal.flush_interrupted("sigterm")
    fc.reset_state()
    calls: list[dict] = []

    async def deliver(rec):
        calls.append(rec)
        return SendResult(success=True)

    other = await fc.replay_pending_closures(
        deliver, db_path=str(db), profile_id="probe-b"
    )
    assert other == [] and calls == [], "别的 profile 的 outbox 行被本进程补投了"
    assert _outbox_rows(db)[0]["status"] == "pending"

    mine = await fc.replay_pending_closures(
        deliver, db_path=str(db), profile_id="probe-a"
    )
    assert len(mine) == 1 and mine[0]["ok"] is True and len(calls) == 1


# ══════════════════════════════════════════════════════════════════════
# E. 旧数据兼容 · Legacy runtime.db
# ══════════════════════════════════════════════════════════════════════

async def test_legacy_runtime_db_without_outbox_table_is_compatible(tmp_path):
    """老 runtime.db：只有 turn_journal，没有 outbox 表，也有老的 interrupted 回合。"""
    db = tmp_path / "runtime.db"
    journal = TurnJournal(str(db))
    old_turn = journal.begin_turn(session_id="s-old", profile_id="probe", user_content="老回合")
    journal.flush_interrupted("sigterm")
    assert not _table_exists(db, "flute_closure_outbox")

    calls: list[dict] = []

    async def deliver(rec):
        calls.append(rec)
        return SendResult(success=True)

    out = await fc.replay_pending_closures(deliver, db_path=str(db), profile_id="probe")
    assert out == [] and calls == [], "没有 outbox 行的旧中断回合被凭空补投了"
    assert _table_exists(db, "flute_closure_outbox")
    # 旧回合行原样还在（没被这次补建表动过）
    rows = _turn_rows(db)
    assert [r["turn_id"] for r in rows] == [old_turn]
    assert rows[0]["status"] == "interrupted"


def test_migration_037_applies_to_legacy_db_and_is_idempotent(tmp_path):
    db = tmp_path / "runtime.db"
    TurnJournal(str(db))  # 旧库形态（无 outbox 表）
    runner = MigrationRunner(str(db), migrations_dir=str(MIGRATION_037.parent))
    runner.ensure_schema_version_table()
    migration = Migration(
        version=37,
        name=MIGRATION_037.stem,
        path=str(MIGRATION_037),
        description="037_flute_closure_outbox",
    )
    assert MigrationRunner._declared_carrier(migration) == "runtime"
    runner.apply(migration)
    assert _table_exists(db, "flute_closure_outbox")
    conn = sqlite3.connect(str(db))
    try:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(flute_closure_outbox)")}
    finally:
        conn.close()
    assert {
        "profile_id", "peer_key", "conversation_id", "target", "closure_type",
        "body", "story_id", "msg_id", "turn_id", "status", "attempts",
        "last_error", "created_at", "updated_at", "delivered_at",
    } <= cols
    # 重放同一迁移不报错、账本不重复
    runner.apply(migration)
    assert runner.get_applied_versions() == {37}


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


def test_runtime_ddl_matches_migration_037():
    file_statements = _normalized_statements(MIGRATION_037.read_text(encoding="utf-8"))
    runtime_statements = [
        " ".join(statement.split()).casefold().rstrip(";").strip()
        for statement in fc.CLOSURE_OUTBOX_DDL
    ]
    assert runtime_statements == file_statements, (
        "037_flute_closure_outbox.sql 与 flute_closure.py::CLOSURE_OUTBOX_DDL 已漂移；"
        "改 DDL 时两边同时改"
    )
    assert any(s.startswith("create table") for s in file_statements)
    assert any(s.startswith("create index") for s in file_statements)


# ══════════════════════════════════════════════════════════════════════
# F. 网关调用点 · Real GatewayCore turn binds the journal context
# ══════════════════════════════════════════════════════════════════════

class _RecordingAdapter(PlatformAdapter):
    def __init__(self) -> None:
        self.sent: list[str] = []

    async def verify_request(self, raw):
        return True

    async def extract_message(self, raw):
        return InboundMessage(
            platform="probe", message_id="msg_001", user_id="uid_1",
            chat_id="chat_1", chat_type="dm", content="hello",
        )

    async def extract_user(self, raw):
        return PlatformUser(user_id="uid_1", platform="probe", display_name="Tester")

    async def send_message(self, target, content, msg_type="text"):
        self.sent.append(content)
        return SendResult(success=True, message_id="msg_out")

    async def send_reaction(self, message_id, emoji):
        return SendResult(success=False, error="no reactions")

    def platform_name(self) -> str:
        return "probe"


class _FakeAssembler:
    async def assemble(self, msg, session_id, profile_id, **kwargs):
        return AgentContext(
            system_parts=["SYS"], messages=list(kwargs.get("session_history") or [])
        )


@pytest.fixture(autouse=True)
def _zh_locale():
    set_locale("zh")
    yield
    set_locale("en")


async def test_gateway_turn_persists_declaration_and_restart_replays_it(tmp_path):
    """真实 GatewayCore 回合：bind_turn 生效 ⇒ 声明落 outbox；SIGTERM 后补投。"""
    db = tmp_path / "runtime.db"
    sm = SessionManager(db_path=str(db))
    sm.ensure_schema()
    journal = TurnJournal(str(db), reconcile=True, reconcile_profiles=("probe",))
    router = AgentRouter(
        mode="shared", db_path=str(tmp_path / "router.db"),
        profile_names=["probe"], default_profile="probe",
    )
    hang = asyncio.Event()

    async def agent_fn(user_message, cfg, **kwargs):
        fc.begin_round(peer=PEER, conversation_id=CONV)
        fc.declare_closure(
            target=PEER, closure_type="deliver", body="交付正文",
            conversation_id=CONV, story_id="story-1",
        )
        await hang.wait()
        return "never reached"

    core = GatewayCore(
        adapter=_RecordingAdapter(),
        router=router,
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

    task = asyncio.create_task(core.process({"event": {"message": {}}}))
    try:
        for _ in range(200):
            rows = _turn_rows(db)
            if rows and rows[0]["status"] == "in_flight":
                outbox = _outbox_rows(db) if _table_exists(db, "flute_closure_outbox") else []
                if outbox:
                    break
            await asyncio.sleep(0.02)
        else:  # pragma: no cover
            pytest.fail("gateway turn did not persist the declaration")

        turn_id = _turn_rows(db)[0]["turn_id"]
        row = _outbox_rows(db)[0]
        assert row["turn_id"] == turn_id
        assert row["profile_id"] == "probe"
        assert row["status"] == "pending"
        assert row["body"] == "交付正文"

        # 等价于 SIGTERM 关停路径
        assert core.flush_inflight_turns(reason="sigterm") == 1
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    assert _turn_rows(db)[0]["status"] == "interrupted"

    # 新进程：内存状态消失，只剩 runtime.db
    fc.reset_state()
    calls: list[dict] = []

    async def deliver(rec):
        calls.append(rec)
        return SendResult(success=True, message_id="m-1")

    outcomes = await fc.replay_pending_closures(deliver, db_path=str(db), profile_id="probe")
    assert len(outcomes) == 1 and outcomes[0]["ok"] is True
    assert calls[0]["msg_id"] == row["msg_id"]
    assert calls[0]["body"] == "交付正文"
    assert _outbox_rows(db)[0]["status"] == "delivered"


# ══════════════════════════════════════════════════════════════════════
# G. 网关启动接线 · run_feishu replay wiring
# ══════════════════════════════════════════════════════════════════════

def test_run_feishu_replay_delivers_the_protocol_facts():
    """AST 取真函数：补投走 ``_deliver_out_async`` 且带齐协议事实（类型/幂等键/会话/锚点）。"""
    tree = ast.parse(RUN_FEISHU.read_text(encoding="utf-8"))
    nodes = [
        n for n in ast.walk(tree)
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
        and n.name == "_replay_pending_closure_deliveries"
    ]
    assert len(nodes) == 1, "启动补投函数不见了（删掉 ≠ 修好）"

    captured: list[dict] = []
    deliver_records: list[dict] = []

    async def _deliver_out_async(chat_id, text, **kwargs):
        captured.append({"chat_id": chat_id, "text": text, **kwargs})
        return []

    class _ReplayStub:
        async def replay_pending_closures(self, deliver, **kwargs):
            deliver_records.append(dict(kwargs))
            return await deliver({
                "target": PEER,
                "closure_type": "deliver",
                "body": "交付正文",
                "msg_id": "msg-deadbeef",
                "conversation_id": CONV,
                "story_id": "story-7",
            })

    ns = {
        "KIND_RESPONSE": "response",
        "_deliver_out_async": _deliver_out_async,
        "flute_closure": _ReplayStub(),
        "RUNTIME_DB_PATH": "/tmp/runtime.db",
        "PROFILE": "probe",
    }
    exec(  # noqa: S102 - AST-extracted real function under test
        compile(ast.Module(body=nodes, type_ignores=[]), "<rf:replay>", "exec"), ns
    )
    asyncio.run(ns["_replay_pending_closure_deliveries"](object()))

    assert deliver_records[0] == {"db_path": "/tmp/runtime.db", "profile_id": "probe"}
    assert len(captured) == 1
    sent = captured[0]
    assert sent["chat_id"] == PEER
    assert sent["text"] == "交付正文"
    assert sent["kind"] == "response"
    assert sent["sender"] == ""
    assert sent["adapter"] is not None
    assert sent["platform_payload"] == {
        "msg_type": "deliver",
        "msg_id": "msg-deadbeef",
        "conversation_id": CONV,
        "story_id": "story-7",
    }


def test_run_feishu_starts_the_replay_after_the_adapter():
    src = RUN_FEISHU.read_text(encoding="utf-8")
    adapter_at = src.index("_flute_thread = run_adapter_in_thread(flute_adapter")
    replay_at = src.index("target=_replay_pending_closures_on_startup")
    assert replay_at > adapter_at, "启动补投必须挂在牧笛适配器启动之后"
    assert "name=\"flute-closure-replay\"" in src
