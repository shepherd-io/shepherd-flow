"""牧笛入站收据 + 判据拆开（docs/contracts/a2a-contract.md §四之二 收据 · 判据）· Flute inbound.

**事故 1（docs/contracts/a2a-contract.md §四之二）**：某智能体 B 的 ``answer``（msg_id 4428）在牧笛侧 ``pump_messages: sent #1``、
某智能体 B 侧 ``[flute] Response sent``，但收件方（牧羊人）日志与审计**双双为零** ——
「sent」到底落地了还是被丢了，无从对账。

**事故 2（docs/contracts/a2a-contract.md §四之二）**：查清「零痕迹」的真因 —— ``_connect_ws`` 的路由闸门把
「是否要求回话」当成了「是否进上下文」：

    if msg_type not in _AGENT_TYPES:   # ← answer/chat 既不走路由、也**不进上下文**
        continue

⇒ 提问方**永远不知道自己问的问题被答了**。修法 = **判据拆开**：

* 判据 A「进上下文」``_CONTEXT_TYPES`` —— 已知入站类型**一律**派发给智能体（含 answer/chat）
* 判据 B「要求回话」``_AGENT_TYPES`` —— answer/chat 不要求回话，随消息带 ``suppress_reply``

**本文件**：驱动**真实** ``_connect_ws``（桩 WS 帧），断言

1. 任何到达适配器的帧都留一条日志 + 一条审计（收据不可回退）；
2. ``answer`` / ``chat`` **照旧派发**（判据 A）且带 ``suppress_reply=True``（判据 B）；
3. 其余 7 类派发/回话行为**逐字不变**（``suppress_reply=False``）。

删除收据调用 / 把 answer 重新踢出派发 ⇒ 本文件必须报红。
"""

from __future__ import annotations

import json
import os
import sqlite3
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

import shepherd.plugins.platforms.flute.adapter as flute_adapter
from shepherd.plugins.platforms.flute.adapter import FluteAdapter

AGENT = "shepherd:muyangren"
PEER = "shepherd:agent-b"

# 判据 B：进上下文但不回话
SILENT = ("answer", "chat")
# 判据 B 的另一侧：进上下文且要求回话（顺序 = 真源入站表顺序）
REPLY_EXPECTED = ("task", "request", "feedback", "reply", "deliver", "done", "query")


# ── 桩 WebSocket ────────────────────────────────────────────────────────


class _FakeWS:
    """只做一件事：把预置的帧一条条吐给 ``async for``。"""

    def __init__(self, frames: list[str]):
        self._frames = list(frames)
        self.sent: list[str] = []

    def __aiter__(self):
        return self

    async def __anext__(self):
        if not self._frames:
            raise StopAsyncIteration
        return self._frames.pop(0)

    async def send(self, payload):
        self.sent.append(payload)


class _FakeConnect:
    """替身 ``websockets.connect`` —— async context manager。"""

    def __init__(self, ws: _FakeWS):
        self._ws = ws

    def __call__(self, *args, **kwargs):
        return self

    async def __aenter__(self):
        return self._ws

    async def __aexit__(self, *exc):
        return False


def _frame(msg_id, msg_type, *, sender=PEER, content="body", conv="conv-x", **extra):
    payload = {
        "id": msg_id,
        "sender": sender,
        "channel_id": f"dm:{AGENT}:{PEER}",
        "content": content,
        "type": msg_type,
        "conversation_id": conv,
        "dm": True,
    }
    payload.update(extra)
    return json.dumps(payload)


@pytest.fixture(autouse=True)
def _reset_inbound_audit(monkeypatch):
    """模块级审计句柄是懒建单例 —— 每个用例前清空，才能真正写到本用例的临时库。"""
    monkeypatch.setattr(flute_adapter, "_INBOUND_AUDIT", None)
    yield


def _audit_rows() -> list[sqlite3.Row]:
    path = os.environ["SHEPHERD_AUDIT_DB_PATH"]
    if not os.path.exists(path):
        return []
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    try:
        return list(
            conn.execute(
                "SELECT * FROM decision_audit WHERE decision_type='flute_inbound' "
                "ORDER BY id"
            )
        )
    finally:
        conn.close()


async def _drive(monkeypatch, frames: list[str], received: list):
    ws = _FakeWS(frames)
    monkeypatch.setattr(flute_adapter, "_ws_lib", type("L", (), {"connect": _FakeConnect(ws)}))
    adapter = FluteAdapter(endpoint="http://127.0.0.1:8999", agent_id=AGENT, flute_token="t")
    adapter._running = True

    async def _collect(m):
        received.append(m)

    adapter.on_message(_collect)
    await adapter._connect_ws()
    return adapter


# ── 判据拆开：本次修的正题 ───────────────────────────────────────────


@pytest.mark.parametrize("msg_type", SILENT)
async def test_context_only_types_are_dispatched_without_reply(monkeypatch, capsys, msg_type):
    """``answer`` / ``chat``：**进上下文**（派发）＋ **不要求回话**（suppress_reply）。

    这就是本次事故的正题 —— 修前这两条 ``continue`` 掉了，智能体永远看不到。
    """
    received: list = []
    await _drive(monkeypatch, [_frame(4428, msg_type, content="chain is fine")], received)
    out = capsys.readouterr().out

    # ① 日志：留痕 + 去向三值里的「进上下文但不回话」
    assert f"[flute] inbound id=4428 type={msg_type} from={PEER}" in out
    assert "-> dispatch-no-reply" in out

    # ② 判据 A：真的派发了（= 进上下文），且整条消息内容可供智能体阅读
    assert len(received) == 1, f"{msg_type} 必须进上下文（本次事故就是它没进）"
    assert received[0].content == "chain is fine"
    assert received[0].chat_id == f"dm:{AGENT}:{PEER}"

    # ③ 判据 B：明确告知投递侧「不要求回话」
    assert received[0].suppress_reply is True

    # ④ 审计：routing=agent（进了上下文）+ reply=no（不回话）—— 两个判据分开记账
    rows = _audit_rows()
    assert any(
        f"id=4428 type={msg_type}" in r["summary"]
        and "routing=agent" in r["summary"]
        and "reply=no" in r["summary"]
        for r in rows
    )
    assert any(r["context_snapshot"] == "chain is fine" for r in rows)
    assert all(r["session_id"] == f"flute:{AGENT}" for r in rows)


@pytest.mark.parametrize("msg_type", REPLY_EXPECTED)
async def test_reply_expected_types_unchanged(monkeypatch, capsys, msg_type):
    """其余 7 类：派发行为与回话要求**逐字不变**（``dispatch`` + ``suppress_reply=False``）。"""
    received: list = []
    await _drive(monkeypatch, [_frame(77, msg_type)], received)
    out = capsys.readouterr().out

    assert "-> dispatch" in out
    assert len(received) == 1
    assert received[0].suppress_reply is False
    rows = _audit_rows()
    assert any(
        "id=77" in r["summary"] and "routing=agent" in r["summary"] and "reply=yes" in r["summary"]
        for r in rows
    )


def test_type_tables_keep_their_boundaries():
    """表边界回归：判据 A = 入站白名单；判据 B 的两半互斥且有序；story/终态表不动。"""
    assert flute_adapter._CONTEXT_TYPES == flute_adapter._INBOUND_TYPES
    assert flute_adapter._SILENT_TYPES == SILENT
    # 判据 B 两半：互斥 + 并集 = 判据 A
    assert set(flute_adapter._AGENT_TYPES) & set(flute_adapter._SILENT_TYPES) == set()
    assert set(flute_adapter._AGENT_TYPES) | set(flute_adapter._SILENT_TYPES) == set(
        flute_adapter._CONTEXT_TYPES
    )
    assert flute_adapter._AGENT_TYPES == REPLY_EXPECTED  # 顺序也逐字不变
    # 不得回退的既有边界：answer/chat 不继承 Story、不是终态
    assert "answer" not in flute_adapter._STORY_CARRYING_TYPES
    assert "chat" not in flute_adapter._STORY_CARRYING_TYPES
    assert flute_adapter._TERMINAL_TYPES == ("deliver", "done")


async def test_silent_types_do_not_carry_story(monkeypatch):
    """``answer`` / ``chat`` 不得继承 Story 焦点（保持既有边界：不污染会话）。"""
    received: list = []
    adapter = await _drive(
        monkeypatch,
        [_frame(4428, "answer", story_id="ST-1"), _frame(4429, "chat", story_id="ST-1")],
        received,
    )
    assert adapter._story_id_by_sender == {}
    assert [m.suppress_reply for m in received] == [True, True]


async def test_query_still_carries_story_for_reply(monkeypatch):
    """对照：``query`` 照旧（派发 + 要回话 + 不继承 story，因 story 表不含 query）。"""
    received: list = []
    adapter = await _drive(monkeypatch, [_frame(4427, "query", story_id="ST-9")], received)
    assert len(received) == 1
    assert received[0].suppress_reply is False
    assert adapter._story_id_by_sender == {}  # query 不在 _STORY_CARRYING_TYPES


# ── 收据（docs/contracts/a2a-contract.md §四之二 不回退）──────────────────────────────────────────


async def test_receipts_are_still_written_for_every_known_type(monkeypatch, capsys):
    """收据不可回退：已知类型（含不要求回话的）与未知类型都有日志 + 审计。"""
    received: list = []
    await _drive(
        monkeypatch,
        [
            _frame(1, "answer", content="a"),
            _frame(2, "chat", content="c"),
            _frame(3, "no-such-type", content="x"),
        ],
        received,
    )
    out = capsys.readouterr().out
    assert "[flute] unknown msg_type ignored: 'no-such-type'" in out
    rows = _audit_rows()
    for mid, mtype in ((1, "answer"), (2, "chat"), (3, "no-such-type")):
        assert f"[flute] inbound id={mid} type={mtype}" in out
        assert any(f"id={mid} type={mtype}" in r["summary"] for r in rows)
    # 未知类型仍不派发（只有已知类型才进上下文）
    assert len(received) == 2


async def test_unknown_type_disposition_is_silent(monkeypatch, capsys):
    """未知类型：去向 = ``silent``（不进上下文，仅 loud 日志 + 收据）。"""
    received: list = []
    await _drive(monkeypatch, [_frame(99, "no-such-type")], received)
    out = capsys.readouterr().out
    assert "-> silent" in out
    assert received == []
    assert any(
        "id=99 type=no-such-type" in r["summary"] and "routing=none" in r["summary"]
        for r in _audit_rows()
    )


async def test_own_message_still_skipped(monkeypatch, capsys):
    """自己发的回声：仍然跳过（收据只对『对端到达的帧』负责）。"""
    received: list = []
    await _drive(monkeypatch, [_frame(1, "task", sender=AGENT)], received)
    out = capsys.readouterr().out

    assert "[flute] inbound id=1" not in out
    assert received == []
    assert _audit_rows() == []


async def test_receipt_call_is_wired_for_every_inbound(monkeypatch):
    """守卫：收据调用被删/被绕开 ⇒ 本用例报红（防止「测试只是没盖到」）。"""
    calls: list[tuple] = []
    monkeypatch.setattr(
        flute_adapter,
        "note_inbound_receipt",
        lambda *a, **kw: calls.append((a, kw)),
    )
    received: list = []
    await _drive(
        monkeypatch,
        [_frame(1, "answer"), _frame(2, "chat"), _frame(3, "query"), _frame(4, "bogus")],
        received,
    )
    assert len(calls) == 4, "每一帧到达都必须留收据"
    # 判据 A：已知类型全进上下文（answer/chat/query）⇒ routing=True；未知类型 False
    assert [kw["routing"] for _a, kw in calls] == [True, True, True, False]
    # 判据 B：answer/chat/未知 都**不要求回话**，只有 query 要
    assert [kw["reply"] for _a, kw in calls] == [False, False, True, False]
    assert [a[3] for a, _kw in calls] == ["answer", "chat", "query", "bogus"]
