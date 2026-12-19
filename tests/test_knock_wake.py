"""knock 信号统一存储 + 空闲 host 唤醒（#243）.

覆盖这张卡的四条验收（design owner 裁定的三种语义）:

* **统一 store**：``write_signal(signal_type='knock')`` 与框架三个 producer
  （``issue_flow`` · ``phase_approval`` · ``avatar_queue``）落**同一处**
  （``shared_memories`` · predicate='knock'），payload 是同一信封形状；
  旧形态（纯 JSON 无 ``summary`` / ``"<summary> | <json>"``）读侧仍能解析；
* **A**（目标正在跑）⇒ **不唤醒**；下一轮共享记忆注入交付；游标越过之后消费者只清理；
* **B**（目标空闲 · 定向）⇒ **唤醒 host（本体）**：合成飞书形态入站 → 串行队列；
  不打汇总模式标记、不带系统调度载荷 ⇒ ``_system_waker`` 返回空串 ⇒ 本体（无号 /
  不占额度 / 不入分身队列）；``avatar_wake.VALID_WAKERS`` 不变（没有 knock 唤醒源）；
* **C**（``target_agent`` 为空 = 广播）⇒ **不唤醒**；各自下一轮游标读到（一次）；
* **不重复消费**：B 的唤醒先认领（``knock_claimed``，不进注入）再删行 ⇒ 同一 knock
  不会被再写成一条共享记忆行；认领 = CAS 唯一赢家；失败放回；租约过期回收。
"""

from __future__ import annotations

import ast
import asyncio
import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest

import shepherd.flow.db as flow_db
from shepherd.context.builder import ContextBuilder
from shepherd.gateway.knock_poller import KnockPoller, run_knock_poller
from shepherd.memory.cursor import UnreadCursor
from shepherd.memory.knock import (
    EVENT_APPROVAL_DECIDED,
    EVENT_AVATAR_PROMOTED,
    EVENT_PHASE_READY,
    KNOCK_PREDICATE,
    KNOCK_PREDICATE_CLAIMED,
    build_envelope,
    claim_knock,
    consume_knock,
    list_knocks,
    normalize_envelope,
    reclaim_stale_claims,
    release_knock,
    render_knock_message,
    write_knock,
)
from shepherd.memory.shared import SharedMemoryManager
from shepherd.memory_backend import ImprintBackend
from shepherd.migration_runner import MigrationRunner
from shepherd.tools.write_signal import _handler as ws_handler
from shepherd.tools.write_signal import set_backend as ws_set_backend

FRAMEWORK_ROOT = Path(__file__).resolve().parents[1]
MIGRATIONS_DIR = str(FRAMEWORK_ROOT / "src" / "shepherd" / "migrations")
RUN_FEISHU_PY = FRAMEWORK_ROOT / "src" / "shepherd" / "gateway" / "run_feishu.py"

HOST = "agent-b"      # 目标（被敲门的一方）
PEER = "agent-a"      # 敲门的一方
HUMAN = "ou_human_probe"
HOME = "chat-home-probe"


def _run(coro):
    return asyncio.run(coro)


def _rows(db_path: str, sql: str, args: tuple = ()) -> list[sqlite3.Row]:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute(sql, args).fetchall()
    finally:
        conn.close()


@pytest.fixture
def memory_db(tmp_path, monkeypatch):
    """临时 memory.db（跑全量迁移 ⇒ 同时有 memories 与 shared_memories 表）."""
    path = str(tmp_path / "memory.db")
    monkeypatch.setenv("SHEPHERD_DB_PATH", path)
    MigrationRunner(db_path=path, migrations_dir=MIGRATIONS_DIR).run_all()
    return path


@pytest.fixture
def backend(memory_db):
    b = ImprintBackend(db_path=memory_db)
    ws_set_backend(b, PEER)
    yield b
    ws_set_backend(None, "")


@pytest.fixture
def flow_env(tmp_path, monkeypatch):
    path = str(tmp_path / "flow.db")
    monkeypatch.setattr(flow_db, "DB_PATH", path)
    monkeypatch.setattr(flow_db, "FLOW_DB_PATH", path)
    flow_db.ensure_schema()
    return path


def _builder(memory_db: str) -> ContextBuilder:
    return ContextBuilder(
        backend=ImprintBackend(db_path=memory_db), db_path=memory_db
    )


def _mk_story_with_downstream_phase(flow_path: str, story_id: str, assignee: str):
    conn = sqlite3.connect(flow_path)
    conn.execute(
        "INSERT INTO issues (id, title, status) VALUES (?, ?, ?)",
        (story_id, "Knock Story", "open"),
    )
    conn.commit()
    conn.close()
    phase = flow_db.create_phase(story_id, "Phase Next", 2)
    flow_db.create_task(phase.id, story_id, "Downstream task", 1, assignee=assignee)
    return phase


# ══════════════════════════════════════════════════════════════════════
# ① 统一 knock store · 工具 / 框架 producer 落同一处、同一形状
# ══════════════════════════════════════════════════════════════════════


class TestUnifiedKnockStore:
    def test_tool_knock_lands_in_shared_memories_only(self, backend, memory_db):
        """工具 knock ⇒ shared_memories（predicate='knock'）+ 规范信封；不再写 memories 层."""
        out = _run(
            ws_handler(
                signal_type="knock",
                summary="请接手 story-1 的联调",
                target_agent=HOST,
                payload={"story_id": "story-1", "priority": 2},
            )
        )

        rows = _rows(
            memory_db,
            "SELECT scope, predicate, object, source_agent FROM shared_memories "
            "WHERE predicate = 'knock'",
        )
        assert len(rows) == 1, f"工具 knock 未落统一 store：{out!r}"
        assert rows[0]["scope"] == f"agent:{HOST}"
        assert rows[0]["source_agent"] == PEER

        envelope = json.loads(rows[0]["object"])
        assert envelope["type"] == "knock"
        assert envelope["event"] == "knock"                    # 缺省事件名
        assert envelope["summary"] == "请接手 story-1 的联调"    # 内容
        assert envelope["target_agent"] == HOST               # 目标
        assert envelope["from_agent"] == PEER                 # 来源
        assert envelope["story_id"] == "story-1"              # producer 字段不丢
        assert envelope["priority"] == 2
        assert out.startswith("✅"), out

        # 单一 store：memories(layer='shared') 不得有第二条 knock
        legacy = _rows(
            memory_db,
            "SELECT id FROM memories WHERE layer = 'shared' AND signal_type = 'knock'",
        )
        assert legacy == [], "同一 knock 两个读源各投一次 = 重复投递"

    def test_tool_knock_payload_event_overrides_default(self, backend, memory_db):
        _run(
            ws_handler(
                signal_type="knock",
                summary="自定义事件",
                target_agent=HOST,
                payload={"event": "custom_ping", "ref": "r-9"},
            )
        )
        envelope = json.loads(
            _rows(memory_db, "SELECT object FROM shared_memories WHERE predicate='knock'")[0][
                "object"
            ]
        )
        assert envelope["event"] == "custom_ping"
        assert envelope["ref"] == "r-9"

    def test_tool_knock_duplicate_is_idempotent(self, backend, memory_db):
        first = _run(ws_handler(signal_type="knock", summary="重复", target_agent=HOST))
        again = _run(ws_handler(signal_type="knock", summary="重复", target_agent=HOST))
        assert first.startswith("✅") and again.startswith("✅")
        rows = _rows(
            memory_db, "SELECT id FROM shared_memories WHERE predicate = 'knock'"
        )
        assert len(rows) == 1, "幂等重复不该新增行"

    def test_framework_phase_ready_knock_envelope(self, backend, memory_db, flow_env):
        """框架 producer（issue_flow._send_knocks）⇒ 同一信封形状的 phase_ready."""
        from shepherd.tools import issue_flow as issue_flow_mod

        phase = _mk_story_with_downstream_phase(flow_env, "story-knock-1", HOST)
        knocked = issue_flow_mod._send_knocks("story-knock-1", phase, PEER)
        assert knocked == [HOST]

        rows = _rows(
            memory_db,
            "SELECT scope, predicate, object, source_agent FROM shared_memories "
            "WHERE predicate = 'knock'",
        )
        assert len(rows) == 1
        assert rows[0]["scope"] == f"agent:{HOST}"
        envelope = json.loads(rows[0]["object"])
        assert envelope["type"] == "knock"
        assert envelope["event"] == EVENT_PHASE_READY
        assert envelope["from_agent"] == PEER
        assert envelope["target_agent"] == HOST
        assert envelope["story_id"] == "story-knock-1"
        assert envelope["phase_id"] == phase.id
        assert envelope["phase_title"] == "Phase Next"
        assert "上游阶段已完成" in envelope["summary"]

    def test_avatar_promoted_knock_object_is_pure_json(self, backend, memory_db):
        """avatar_queue 旧写法 ``"<summary> | <json>"`` 已统一为**纯 JSON 信封**（不丢字段）."""
        entry = SimpleNamespace(
            id="q-1", agent=HOST, kind="task", number=2, incarnation_number=2,
            story_id="story-9", session_id="sess-9", scope="team",
            flute_conv_id="cv-1", deferred_reason="no-slot", attempts=3,
        )
        from shepherd.flow.avatar_queue import _emit_knock

        assert _emit_knock(entry) is True

        row = _rows(
            memory_db, "SELECT object FROM shared_memories WHERE predicate = 'knock'"
        )[0]
        envelope = json.loads(row["object"])  # 纯 JSON ⇔ 直接 loads 不炸
        assert envelope["event"] == EVENT_AVATAR_PROMOTED
        assert envelope["queue_id"] == "q-1"
        assert envelope["number"] == 2
        assert envelope["from_agent"]
        assert isinstance(envelope["summary"], str) and envelope["summary"]

    def test_legacy_payload_shapes_normalize_without_data_loss(self, memory_db):
        """读侧兼容三种旧形状：纯 JSON 无 summary / ``"summary | json"`` / 纯文本."""
        mgr = SharedMemoryManager(memory_db)
        mgr.write(
            scope=f"agent:{HOST}", predicate=KNOCK_PREDICATE, source_agent=PEER,
            object=json.dumps({
                "type": "knock", "from_agent": PEER, "event": "approval_decided",
                "approval_id": "ap-7", "story_id": "story-7", "reason": "审批已决策",
            }, ensure_ascii=False),
        )
        mgr.write(
            scope=f"agent:{HOST}", predicate=KNOCK_PREDICATE, source_agent="framework",
            object='人形已拉起 | {"type": "knock", "event": "avatar_promoted", "number": 3}',
        )
        mgr.write(
            scope=f"agent:{HOST}", predicate=KNOCK_PREDICATE, source_agent=PEER,
            object="纯文本敲门",
        )

        knocks = list_knocks(memory_db, HOST)
        assert len(knocks) == 3
        by_event = {k["event"]: k for k in knocks}

        approval = by_event["approval_decided"]
        assert approval["summary"] == "审批已决策"     # 无 summary ⇒ 回落 reason
        assert approval["approval_id"] == "ap-7"       # 不丢字段
        assert approval["from_agent"] == PEER
        assert approval["target_agent"] == HOST        # 从 scope 反推

        promoted = by_event["avatar_promoted"]
        assert promoted["summary"] == "人形已拉起"
        assert promoted["number"] == 3
        assert promoted["from_agent"] == "framework"

        plain = by_event["knock"]
        assert plain["summary"] == "纯文本敲门"
        assert plain["target_agent"] == HOST

    def test_build_envelope_canonical_keys_win_over_extra(self):
        envelope = build_envelope(
            event="", summary="s", target_agent="t", from_agent="f",
            extra={"event": "hijack", "summary": "hijack", "k": 1},
        )
        assert envelope["event"] == "knock"
        assert envelope["summary"] == "s"
        assert envelope["target_agent"] == "t"
        assert envelope["from_agent"] == "f"
        assert envelope["k"] == 1

    def test_normalize_empty_and_garbage(self):
        assert normalize_envelope("", scope=f"agent:{HOST}")["summary"] == ""
        out = normalize_envelope("{not json", scope=f"agent:{HOST}", source_agent=PEER)
        assert out["summary"] == "{not json"
        assert out["from_agent"] == PEER
        assert out["target_agent"] == HOST
        assert out["event"] == "knock"


# ══════════════════════════════════════════════════════════════════════
# ② 三种语义 · A（运行中不唤醒）/ B（空闲唤醒本体）/ C（广播不唤醒）
# ══════════════════════════════════════════════════════════════════════


class TestCaseA_RunningTargetIsNotWoken:
    def test_running_target_defers_then_next_turn_delivers_then_collected(
        self, memory_db
    ):
        """A：目标正在跑 ⇒ 不额外 wake；下一轮共享记忆注入交付；之后只清理."""
        write_knock(
            target=HOST, event=EVENT_PHASE_READY, summary="上游 Phase 完成，轮到你",
            source_agent=PEER, extra={"story_id": "story-a"},
        )
        wakes: list[dict] = []
        poller = KnockPoller(
            agent_profile=HOST, db_path=memory_db, wake=wakes.append,
            is_busy=lambda: True, cooldown=0,
        )

        assert _run(poller.poll_once()) == 0
        assert wakes == [], "目标正在跑：不得唤醒"
        assert poller.deferred == 1
        assert len(list_knocks(memory_db, HOST)) == 1, "行必须留着等下一轮注入"

        # 下一轮：共享记忆注入（真 ContextBuilder 注入路径）把 knock 交付给目标
        block = _builder(memory_db)._inject_shared_signals(HOST)
        assert "phase_ready" in block and "上游 Phase 完成" in block
        assert UnreadCursor(memory_db).get_state(HOST)[0] != "1970-01-01 00:00:00"

        # 目标空下来了：游标已越过本行 ⇒ 只做收尾清理，**不再**唤醒
        poller.is_busy = lambda: False
        assert _run(poller.poll_once()) == 0
        assert wakes == [], "已由下一轮注入交付过的 knock 不得再唤醒"
        assert poller.collected == 1
        assert list_knocks(memory_db, HOST) == []

    def test_busy_probe_failure_is_treated_as_busy(self, memory_db):
        """busy 判据抛异常 ⇒ 保守按「忙」处理（不唤醒）."""
        write_knock(target=HOST, event="knock", summary="x", source_agent=PEER)
        wakes: list[dict] = []

        def _boom() -> bool:
            raise RuntimeError("busy probe broken")

        poller = KnockPoller(
            agent_profile=HOST, db_path=memory_db, wake=wakes.append,
            is_busy=_boom, cooldown=0,
        )
        assert _run(poller.poll_once()) == 0
        assert wakes == [] and poller.errors == 1
        assert len(list_knocks(memory_db, HOST)) == 1


class TestCaseB_IdleTargetWakesHost:
    def test_idle_target_wakes_once_with_payload_and_consumes(self, memory_db):
        """B：空闲 ⇒ 唤醒（payload 在唤醒信封里）→ 消费（不再当共享记忆行投一次）."""
        write_knock(
            target=HOST, event=EVENT_APPROVAL_DECIDED, summary="审批已决策：批准继续",
            source_agent=PEER,
            extra={"approval_id": "ap-1", "story_id": "story-b", "status": "approved"},
        )
        wakes: list[dict] = []
        poller = KnockPoller(
            agent_profile=HOST, db_path=memory_db, wake=wakes.append,
            is_busy=lambda: False, cooldown=0,
        )

        assert _run(poller.poll_once()) == 1
        assert len(wakes) == 1 and poller.woken == 1

        knock = wakes[0]
        assert knock["event"] == EVENT_APPROVAL_DECIDED
        assert knock["summary"] == "审批已决策：批准继续"
        assert knock["from_agent"] == PEER
        assert knock["target_agent"] == HOST
        assert knock["approval_id"] == "ap-1" and knock["story_id"] == "story-b"
        assert knock["_predicate"] == KNOCK_PREDICATE_CLAIMED   # 已认领（租约态）
        assert knock["_memory_id"]

        # 不重复消费：行已删、注入读不到、再 poll 不再唤醒
        assert list_knocks(memory_db, HOST) == []
        assert SharedMemoryManager(memory_db).get_unread(
            HOST, "1970-01-01 00:00:00", limit=50
        ) == []
        assert _builder(memory_db)._inject_shared_signals(HOST) == ""
        assert _run(poller.poll_once()) == 0
        assert len(wakes) == 1

    def test_missing_busy_probe_means_idle(self, memory_db):
        write_knock(target=HOST, event="knock", summary="s", source_agent=PEER)
        wakes: list[dict] = []
        poller = KnockPoller(agent_profile=HOST, db_path=memory_db, wake=wakes.append)
        assert _run(poller.poll_once()) == 1
        assert len(wakes) == 1

    def test_wake_failure_releases_claim_for_retry(self, memory_db):
        """唤醒失败 ⇒ 放回 pending（不丢），下一轮可重试成功."""
        write_knock(
            target=HOST, event=EVENT_PHASE_READY, summary="重试我", source_agent=PEER,
            extra={"story_id": "story-r"},
        )
        calls: list[dict] = []
        fail = {"on": True}

        def _wake(knock: dict):
            calls.append(knock)
            if fail["on"]:
                raise RuntimeError("wake path broken")

        poller = KnockPoller(
            agent_profile=HOST, db_path=memory_db, wake=_wake,
            is_busy=lambda: False, cooldown=0,
        )
        assert _run(poller.poll_once()) == 0
        assert poller.errors == 1 and len(calls) == 1
        pending = list_knocks(memory_db, HOST)
        assert len(pending) == 1 and pending[0]["event"] == EVENT_PHASE_READY
        assert pending[0]["_predicate"] == KNOCK_PREDICATE
        assert "_claimed_at" not in pending[0] and pending[0]["story_id"] == "story-r"

        fail["on"] = False
        assert _run(poller.poll_once()) == 1
        assert len(calls) == 2 and poller.woken == 1
        assert list_knocks(memory_db, HOST) == []

    def test_cooldown_blocks_second_wake_until_window_passes(self, memory_db):
        """cooldown：一次唤醒之后窗口内不再唤醒（第二条留到下轮）."""
        write_knock(target=HOST, event="knock", summary="第一条", source_agent=PEER)
        write_knock(target=HOST, event="knock", summary="第二条", source_agent=PEER)
        wakes: list[dict] = []
        poller = KnockPoller(
            agent_profile=HOST, db_path=memory_db, wake=wakes.append,
            is_busy=lambda: False, cooldown=120,
        )
        assert _run(poller.poll_once()) == 1
        assert _run(poller.poll_once()) == 0, "冷却窗口内不得再唤醒"
        assert len(wakes) == 1
        assert len(list_knocks(memory_db, HOST)) == 1, "第二条仍在（未丢）"

        poller._last_attempt_at = 0.0   # 窗口过去
        assert _run(poller.poll_once()) == 1
        assert [w["summary"] for w in wakes] == ["第一条", "第二条"]

    def test_framework_and_tool_knocks_are_both_consumable(
        self, backend, memory_db, flow_env
    ):
        """工具 knock 与框架 knock 都能被同一个消费者消费."""
        from shepherd.tools import issue_flow as issue_flow_mod

        # ① 框架 knock（phase_ready）
        phase = _mk_story_with_downstream_phase(flow_env, "story-knock-2", HOST)
        issue_flow_mod._send_knocks("story-knock-2", phase, PEER)
        # ② 工具 knock
        _run(ws_handler(signal_type="knock", summary="工具敲门", target_agent=HOST))

        wakes: list[dict] = []
        poller = KnockPoller(
            agent_profile=HOST, db_path=memory_db, wake=wakes.append,
            is_busy=lambda: False, cooldown=0,
        )
        assert _run(poller.poll_once()) == 1
        assert _run(poller.poll_once()) == 1
        events = [w["event"] for w in wakes]
        assert events == [EVENT_PHASE_READY, "knock"], events
        assert wakes[0]["story_id"] == "story-knock-2"
        assert wakes[1]["summary"] == "工具敲门"

    def test_kill_the_public_consumer_switches_to_management(
        self, memory_db, monkeypatch
    ):
        """历史兼容名 ``_has_knocks`` 仍可用（现委托统一 store）."""
        from shepherd.gateway.knock_poller import _has_knocks

        write_knock(target=HOST, event="knock", summary="兼容", source_agent=PEER)
        knocks = _run(_has_knocks(memory_db, HOST))
        assert [k["from_agent"] for k in knocks] == [PEER]


class TestCaseC_BroadcastNeverWakes:
    def test_broadcast_knock_no_wake_and_each_agent_sees_it_once(
        self, backend, memory_db
    ):
        """C：``target_agent`` 为空 ⇒ scope='team'、不唤醒；各自下一轮读到一次."""
        out = _run(ws_handler(signal_type="knock", summary="全体注意：全员同步"))
        assert out.startswith("✅")
        rows = _rows(
            memory_db, "SELECT scope FROM shared_memories WHERE predicate = 'knock'"
        )
        assert [r["scope"] for r in rows] == ["team"]

        for agent in ("agent-x", "agent-y"):
            wakes: list[dict] = []
            poller = KnockPoller(
                agent_profile=agent, db_path=memory_db, wake=wakes.append,
                is_busy=lambda: False, cooldown=0,
            )
            assert _run(poller.poll_once()) == 0
            assert wakes == [], "广播不是唤醒面（只投递）"

            block = _builder(memory_db)._inject_shared_signals(agent)
            assert "全体注意：全员同步" in block
            assert "全体注意：全员同步" not in _builder(memory_db)._inject_shared_signals(agent), (
                "同一广播对同一智能体只投一次（游标）"
            )


# ══════════════════════════════════════════════════════════════════════
# ③ 认领 / 租约 / 消费（单赢家 · 失败放回 · 过期回收）
# ══════════════════════════════════════════════════════════════════════


class TestClaimLeaseAndConsume:
    def test_claim_is_single_winner_and_hidden_from_injection(self, memory_db):
        memory_id = write_knock(
            target=HOST, event=EVENT_PHASE_READY, summary="只认领一次", source_agent=PEER,
            extra={"story_id": "story-c"},
        )
        won = claim_knock(memory_db, memory_id, claimer="p1", now=1000.0)
        assert won is not None and won["_claimed_by"] == "p1"
        assert claim_knock(memory_db, memory_id, claimer="p2", now=1001.0) is None

        # 认领态不进共享记忆注入（否则 wake 轮里又被当共享记忆行投一次）
        assert SharedMemoryManager(memory_db).get_unread(
            HOST, "1970-01-01 00:00:00", limit=50
        ) == []
        # 也不在待消费列表里
        assert list_knocks(memory_db, HOST) == []
        assert len(list_knocks(memory_db, HOST, include_claimed=True)) == 1

    def test_stale_claim_is_reclaimed_not_lost(self, memory_db):
        memory_id = claim_knock(
            memory_db,
            write_knock(
                target=HOST, event=EVENT_AVATAR_PROMOTED, summary="分身已拉起",
                source_agent="framework", extra={"number": 4},
            ),
            claimer="p1", now=1000.0,
        )["_memory_id"]

        # 租约未到期 ⇒ 不动
        assert reclaim_stale_claims(memory_db, HOST, ttl_seconds=300, now=1200.0) == 0
        assert list_knocks(memory_db, HOST) == []

        # 过期 ⇒ 放回 pending，producer 字段一个不少
        assert reclaim_stale_claims(memory_db, HOST, ttl_seconds=300, now=1400.0) == 1
        pending = list_knocks(memory_db, HOST)
        assert len(pending) == 1
        assert pending[0]["_memory_id"] == memory_id
        assert pending[0]["event"] == EVENT_AVATAR_PROMOTED
        assert pending[0]["number"] == 4
        assert "_claimed_at" not in pending[0] and "_claimed_by" not in pending[0]

    def test_release_returns_to_pending_and_consume_deletes(self, memory_db):
        memory_id = write_knock(
            target=HOST, event="knock", summary="放回", source_agent=PEER
        )
        assert claim_knock(memory_db, memory_id, claimer="p1") is not None
        assert release_knock(memory_db, memory_id) is True
        assert release_knock(memory_db, memory_id) is False   # 已不是认领态
        assert len(list_knocks(memory_db, HOST)) == 1

        assert claim_knock(memory_db, memory_id, claimer="p1") is not None
        assert consume_knock(memory_db, memory_id) is True
        assert consume_knock(memory_db, memory_id) is False
        assert list_knocks(memory_db, HOST, include_claimed=True) == []

    def test_poller_reclaims_stale_claim_then_wakes(self, memory_db):
        """poller 跑的一轮里会先回收过期认领（崩溃恢复）再唤醒."""
        memory_id = write_knock(
            target=HOST, event="knock", summary="崩溃后重投", source_agent=PEER
        )
        assert claim_knock(memory_db, memory_id, claimer="dead-poller", now=1000.0)
        wakes: list[dict] = []
        poller = KnockPoller(
            agent_profile=HOST, db_path=memory_db, wake=wakes.append,
            is_busy=lambda: False, cooldown=0, lease_seconds=300,
        )
        # 手工把 _claimed_at 推到很远以前（不依赖墙钟）
        poller._last_attempt_at = 0.0
        conn = sqlite3.connect(memory_db)
        claimed = json.loads(
            conn.execute(
                "SELECT object FROM shared_memories WHERE id = ?", (memory_id,)
            ).fetchone()[0]
        )
        claimed["_claimed_at"] = 1.0
        conn.execute(
            "UPDATE shared_memories SET object = ? WHERE id = ?",
            (json.dumps(claimed, ensure_ascii=False), memory_id),
        )
        conn.commit()
        conn.close()

        assert _run(poller.poll_once()) == 1
        assert len(wakes) == 1 and wakes[0]["summary"] == "崩溃后重投"
        assert list_knocks(memory_db, HOST, include_claimed=True) == []


# ══════════════════════════════════════════════════════════════════════
# ④ 网关接线：run_knock_poller 不再是死代码；唤醒的是**本体**
# ══════════════════════════════════════════════════════════════════════


def _top_level_call_names(tree: ast.Module) -> list[str]:
    out: list[str] = []
    for node in tree.body:
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Call):
            func = node.value.func
            if isinstance(func, ast.Name):
                out.append(func.id)
    return out


def _wired_knock_glue():
    """AST 提取 run_feishu 的 knock 宿主胶水（**真函数**）.

    与 ``_real_consume_handoff`` 同法：落点解析链（home channel / 人类门牌号 /
    回落链）一起提 —— 只提 ``_consume_knock`` 而把落点桩掉 = 桩掉了最该验的那一步。
    """
    wanted = (
        "_handoff_home_channel",
        "_handoff_human_user",
        "_handoff_landing",
        "_synthetic_knock_event",
        "_consume_knock",
    )
    tree = ast.parse(RUN_FEISHU_PY.read_text(encoding="utf-8"))
    picked = [
        n for n in tree.body
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name in wanted
    ]
    assert [n.name for n in picked] == list(wanted), (
        f"run_feishu 里少了 knock 胶水：{[n.name for n in picked]}"
    )
    module = ast.Module(body=picked, type_ignores=[])
    ast.fix_missing_locations(module)
    ns: dict = {"json": json, "_render_knock_message": render_knock_message}
    exec(compile(module, str(RUN_FEISHU_PY), "exec"), ns)  # noqa: S102 - 只执行本仓源码
    return ns


class TestGatewayWiring:
    def test_run_knock_poller_has_a_real_call_site_in_run_feishu(self):
        """``run_knock_poller`` 不再是死代码：run_feishu 顶层起线程调它."""
        src = RUN_FEISHU_PY.read_text(encoding="utf-8")
        tree = ast.parse(src)
        assert "_start_knock_consumer" in _top_level_call_names(tree), (
            "run_feishu 顶层必须调用 _start_knock_consumer()（否则又成死代码）"
        )
        start = next(
            n for n in tree.body
            if isinstance(n, ast.FunctionDef) and n.name == "_start_knock_consumer"
        )
        names = {n.id for n in ast.walk(start) if isinstance(n, ast.Name)}
        assert "_run_knock_poller" in names, "必须调真的消费循环 run_knock_poller"
        assert "_consume_knock" in names and "_human_turn_pending" in names
        assert "threading" in names and "Thread" in {n.attr for n in ast.walk(start) if isinstance(n, ast.Attribute)}
        assert "from shepherd.gateway.knock_poller import" in src
        assert "run_knock_poller" in src

    def test_run_knock_poller_entry_is_callable_and_stoppable(self, memory_db):
        """run_knock_poller 真的跑得起来、可停（守护线程里 asyncio.run 的入口）."""
        wake = []
        stop = asyncio.Event()

        async def _main():
            task = asyncio.create_task(
                run_knock_poller(
                    db_path=memory_db, agent_profile=HOST, wake=wake.append,
                    is_busy=lambda: False, interval=0.01, cooldown=0, stop=stop,
                )
            )
            await asyncio.sleep(0.05)
            write_knock(target=HOST, event="knock", summary="跑起来了", source_agent=PEER)
            # 循环的 sleep 下限是 1s（与 HandoffInboxPoller 同一口径）⇒ 等它醒一次再停
            await asyncio.sleep(1.3)
            stop.set()
            await asyncio.wait_for(task, timeout=5)

        _run(_main())
        assert [k["summary"] for k in wake] == ["跑起来了"]
        assert list_knocks(memory_db, HOST) == []

    def test_consume_knock_enqueues_synthetic_feishu_inbound_for_host(self):
        """宿主胶水（真函数）：合成入站进**串行队列**；打的是人类通道（本体）."""
        from shepherd.flow import summary_mode

        ns = _wired_knock_glue()
        sent: list = []
        started = []
        ns.update({
            "PROFILE": HOST,
            "_profile_config": {"deployment": {"home_channel": {"feishu_chat_id": HOME}}},
            "_get_allowed_users": lambda: [HUMAN],
            "_start_msg_worker": lambda: started.append(True),
            "_MSG_QUEUE": SimpleNamespace(put=lambda item: sent.append(item)),
        })
        knock = {
            "_memory_id": "abc123",
            "event": EVENT_PHASE_READY,
            "summary": "上游 Phase 完成",
            "from_agent": PEER,
            "target_agent": HOST,
            "story_id": "story-w",
            "phase_id": "ph-1",
            "phase_title": "Phase Next",
        }
        assert ns["_consume_knock"](knock) is True

        assert started == [True], "必须先确保串行 worker 起着"
        assert len(sent) == 1
        raw, message_id, chat_id, sender = sent[0]
        assert chat_id == HOME               # 落人类那条会话（与接续同一去向）
        assert message_id == "knock-abc123"
        assert sender == {"sender_id": {"open_id": HUMAN}}

        msg = raw["event"]["message"]
        assert msg["message_id"] == "knock-abc123"
        assert msg["chat_type"] == "p2p"
        text = json.loads(msg["content"])["text"]
        assert "phase_ready" in text and "上游 Phase 完成" in text and PEER in text
        assert "story-w" in text             # producer 字段进唤醒文本（不丢）

        # 唤醒的是本体：不打汇总模式标记（那一轮要干活，不是收敛汇报）
        assert summary_mode.WAKE_KEY not in raw
        # 不带系统调度载荷（牧笛）⇒ 判成人类通道
        assert "_flute_original" not in raw

    def test_synthetic_knock_event_is_human_channel_no_incarnation(self):
        """唤醒通道 = 人类通道 ⇒ ``_system_waker`` 空串 ⇒ 本体（无号/不占额度/不入队）."""
        from shepherd.flow import avatar_lifecycle, avatar_wake
        from shepherd.gateway.core import _inbound_channel, _system_waker

        ns = _wired_knock_glue()
        raw = ns["_synthetic_knock_event"](HUMAN, HOME, "text", {"_memory_id": "m1"})
        msg = raw["event"]["message"]

        stub = SimpleNamespace(
            raw_payload=raw, chat_id=msg["chat_id"], platform="feishu",
        )
        assert _inbound_channel(stub) == avatar_lifecycle.CHANNEL_HUMAN
        assert _system_waker(stub) == "", "唤醒目标必须是本体，不得走分身（唤醒源）通道"
        assert avatar_lifecycle.is_managed_channel(avatar_lifecycle.CHANNEL_HUMAN) is False

        # 唤醒源白名单不变：没有 knock 唤醒源（不得借 knock 造分身）
        assert "knock" not in avatar_wake.VALID_WAKERS
        assert set(avatar_wake.VALID_WAKERS) == {
            avatar_wake.WAKER_THREAD, avatar_wake.WAKER_CRON,
            avatar_wake.WAKER_DELEGATION, avatar_wake.WAKER_FLUTE,
        }

    def test_consume_knock_without_landing_raises_so_knock_is_released(self):
        """没有落点 ⇒ 告警并抛出（consumer 据此放回 pending；绝不静默吞掉）."""
        ns = _wired_knock_glue()
        ns.update({
            "PROFILE": HOST,
            "_profile_config": {"deployment": {}},
            "_get_allowed_users": list,
            "_start_msg_worker": lambda: None,
            "_MSG_QUEUE": SimpleNamespace(put=lambda item: None),
        })
        with pytest.raises(RuntimeError):
            ns["_consume_knock"]({"_memory_id": "m-nolanding", "event": "knock"})

    def test_knock_wake_does_not_mark_summary_mode_while_handoff_does(self):
        """对偶断言：回注接续会打汇总模式标记，knock 唤醒不打（同一份源码里两套语义）."""
        tree = ast.parse(RUN_FEISHU_PY.read_text(encoding="utf-8"))
        handoff = next(
            n for n in tree.body
            if isinstance(n, ast.FunctionDef) and n.name == "_synthetic_handoff_event"
        )
        knock = next(
            n for n in tree.body
            if isinstance(n, ast.FunctionDef) and n.name == "_synthetic_knock_event"
        )
        handoff_attrs = {n.attr for n in ast.walk(handoff) if isinstance(n, ast.Attribute)}
        knock_attrs = {n.attr for n in ast.walk(knock) if isinstance(n, ast.Attribute)}
        assert "mark_wake" in handoff_attrs
        assert "mark_wake" not in knock_attrs


def test_render_knock_message_is_bilingual_and_carries_details():
    text = render_knock_message(
        {
            "event": EVENT_APPROVAL_DECIDED,
            "summary": "审批已决策",
            "from_agent": PEER,
            "_memory_id": "m-1",
            "_claimed_at": 1.0,
            "approval_id": "ap-3",
        }
    )
    assert "敲门信号" in text and "Knock signal" in text
    assert EVENT_APPROVAL_DECIDED in text and PEER in text and "审批已决策" in text
    assert "ap-3" in text                  # producer 字段进唤醒文本
    assert "_memory_id" not in text       # 运行时元信息不进文本
