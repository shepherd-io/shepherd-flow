"""牧笛入站收据测试（卡片 TASK-0003 · 问题 1）· Flute inbound receipt.

**事故**：某智能体 B 的 ``answer``（msg_id 4428）在牧笛侧 ``pump_messages: sent #1``、
某智能体 B 侧 ``[flute] Response sent``，但收件方（牧羊人）日志与审计**双双为零** ——
「sent」到底落地了还是被丢了，无从对账。

**根因**：``FluteAdapter._connect_ws`` 的路由闸门

    if msg_type not in _AGENT_TYPES:
        continue          # chat / answer —— 已知终态，既不派发也**不留痕**

**本文件**：驱动**真实** ``_connect_ws``（桩 WS 帧），断言
「任何到达适配器的帧都留一条日志 + 一条审计」，且**路由行为逐字不变**
（chat/answer 仍不触发智能体）。删除收据调用 ⇒ 本文件必须报红。
"""

from __future__ import annotations

import json
import os
import sqlite3
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

import shepherd.gateway.flute_adapter as flute_adapter
from shepherd.gateway.flute_adapter import FluteAdapter

AGENT = "shepherd:muyangren"
PEER = "shepherd:agent-b"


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


# ── 用例 ────────────────────────────────────────────────────────────────


async def test_silent_types_leave_log_and_audit(monkeypatch, capsys):
    """``answer`` / ``chat``：不派发，但**必须**留日志 + 审计（本次事故的正题）。"""
    received: list = []
    await _drive(
        monkeypatch,
        [_frame(4428, "answer", content="chain is fine"), _frame(4429, "chat")],
        received,
    )
    out = capsys.readouterr().out

    # ① 日志：一行一条，带 id / type / 来源 / 去向
    assert f"[flute] inbound id=4428 type=answer from={PEER}" in out
    assert "-> silent" in out
    assert "[flute] inbound id=4429 type=chat" in out

    # ② 审计：两条记录，routing=none（不派发），正文进 context_snapshot
    rows = _audit_rows()
    summaries = [r["summary"] for r in rows]
    assert any("id=4428 type=answer" in s and "routing=none" in s for s in summaries)
    assert any("id=4429 type=chat" in s and "routing=none" in s for s in summaries)
    assert any(r["context_snapshot"] == "chain is fine" for r in rows)
    assert all(r["session_id"] == f"flute:{AGENT}" for r in rows)

    # ③ 路由行为不变：chat/answer 不触发智能体
    assert received == []


async def test_routed_type_dispatches_and_records(monkeypatch, capsys):
    """``query``：照旧派发；收据标 routing=agent（对账的两侧都看得到）。"""
    received: list = []
    await _drive(monkeypatch, [_frame(4427, "query")], received)
    out = capsys.readouterr().out

    assert "-> dispatch" in out
    assert len(received) == 1
    assert received[0].chat_id == f"dm:{AGENT}:{PEER}"
    rows = _audit_rows()
    assert any("id=4427 type=query" in r["summary"] and "routing=agent" in r["summary"] for r in rows)


async def test_unknown_type_also_gets_receipt(monkeypatch, capsys):
    """未知类型：原有的 loud 日志保留，且同样进收据（不留任何黑洞）。"""
    received: list = []
    await _drive(monkeypatch, [_frame(99, "no-such-type")], received)
    out = capsys.readouterr().out

    assert "[flute] unknown msg_type ignored: 'no-such-type'" in out
    assert "[flute] inbound id=99 type=no-such-type" in out
    assert received == []
    assert any("id=99 type=no-such-type" in r["summary"] for r in _audit_rows())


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
    routed = [kw["routing"] for _a, kw in calls]
    assert routed == [False, False, True, False]
    assert [a[3] for a, _kw in calls] == ["answer", "chat", "query", "bogus"]
