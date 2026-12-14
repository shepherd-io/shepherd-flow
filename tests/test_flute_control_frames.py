"""#63 · 控制帧 / ack 帧不得触发空 turn · Control & ack frames must not dispatch.

**缺陷**：WS 接收循环只有两条 event 白名单（``connected`` / ``protocol_status``），
其余事件帧（``pong`` / ``sync_complete`` / ``sync_error`` / ``receipt_ack`` /
``receipt``）与将来新增的未知 event **一律掉进消息分支**。事件帧没有 ``id`` /
``sender`` / ``type``，该分支于是每条都：留一张空收据 → 写一条入站审计 → 派一次
**空 turn**（prompt 组装 + 模型调用 + 空入站）。实测 90 分钟 14 次，全部集中在
重连窗口 —— 成本隐形、无报错、只烧 token（issue #63）。

本文件守卫 issue #63 的 5 条验收：

1. 5 个控制帧各自：0 次派发 / 0 条入站审计 / **恰好**一行日志（``sync_error``
   为 warning，其余为 debug）；
2. 未知 ``event``（如 ``heartbeat_v2``）⇒ 忽略，不派发；
3. 缺 ``id`` 或缺 ``sender`` 的消息帧 ⇒ 派发前拒掉，留一行 warning 且带 ``event``
   键（缺失写 ``event=<none>``）；
4. ``connected`` / ``protocol_status`` 行为不变（现有测试继续跑，本文件另做一次
   正例，确保新拦截没把协商帧吃掉）；
5. 混合帧序列 ⇒ 派发次数 == **消息帧**数。

桩 WS 驱动**真实** ``_connect_ws``（不联网）；``note_inbound_receipt`` 与派发
回调都用 spy 计数 —— 判据是「有没有走到那一步」，不是日志措辞。
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from shepherd import identity
import shepherd.plugins.platforms.flute.adapter as flute_adapter
from shepherd.plugins.platforms.flute.adapter import FluteAdapter

LOG = "shepherd.plugins.platforms.flute.adapter"

UID = "AB12CD34EF56GH78"
PEER = "shepherd:agent-b"
PEER_UID = "ZY98XW76VT54SR32"

#: issue #63 点名的控制帧（顺序即服务端实际出现频率的粗略排序）
CONTROL_EVENTS = ("pong", "sync_complete", "sync_error", "receipt_ack", "receipt")


# ── 桩 WebSocket（与 test_flute_self_echo.py 同形，独立一份以便单跑）─────────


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


def _event_frame(event, **data):
    """事件帧：只有 ``event``（可能带 ``data``），**没有** id / sender / type。"""
    payload = {"event": event}
    if data:
        payload["data"] = data
    return json.dumps(payload)


def _message_frame(msg_id, msg_type="task", *, sender=PEER, content="body", **extra):
    payload = {
        "id": msg_id,
        "sender": sender,
        "channel_id": f"dm:{UID}:{sender}",
        "content": content,
        "type": msg_type,
        "conversation_id": "conv-x",
        "dm": True,
    }
    payload.update(extra)
    return json.dumps(payload)


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch, tmp_path):
    """不碰真实实例目录、审计落临时库、身份退化成显式桩。"""
    monkeypatch.setattr(flute_adapter, "get_profiles_dir", lambda: str(tmp_path))
    monkeypatch.setattr(flute_adapter, "_INBOUND_AUDIT", None)
    monkeypatch.setattr(identity, "uid", lambda *a, **k: "")
    monkeypatch.setattr(identity, "handle", lambda *a, **k: "")
    monkeypatch.setattr(identity, "default_handle", lambda *a, **k: "")
    yield


def _audit_rows() -> list[sqlite3.Row]:
    path = os.environ["SHEPHERD_AUDIT_DB_PATH"]
    if not os.path.exists(path):
        return []
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    try:
        return list(conn.execute("SELECT * FROM decision_audit"))
    finally:
        conn.close()


class _Harness:
    """一次驱动：返回派发到的消息 + 收据调用记录。"""

    def __init__(self, adapter: FluteAdapter, dispatched: list, receipts: list):
        self.adapter = adapter
        self.dispatched = dispatched
        self.receipts = receipts


async def _drive(monkeypatch, frames: list[str], *, agent_id=UID) -> _Harness:
    """桩 WS + spy：真实 ``_connect_ws``，不建网络连接。"""
    dispatched: list = []

    async def _collect(message):
        dispatched.append(message)

    adapter = FluteAdapter(
        endpoint="http://127.0.0.1:8999", agent_id=agent_id, flute_token="t"
    )
    adapter._running = True
    adapter.on_message(_collect)

    receipts: list[tuple] = []
    original_receipt = flute_adapter.note_inbound_receipt

    def _spy(*args, **kwargs):
        receipts.append((args, kwargs))
        return original_receipt(*args, **kwargs)

    monkeypatch.setattr(flute_adapter, "note_inbound_receipt", _spy)

    ws = _FakeWS(frames)
    monkeypatch.setattr(
        flute_adapter, "_ws_lib", type("L", (), {"connect": _FakeConnect(ws)})
    )
    await adapter._connect_ws()
    return _Harness(adapter, dispatched, receipts)


def _debug_records(caplog) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.name == LOG and r.levelno == logging.DEBUG]


def _warning_records(caplog) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.name == LOG and r.levelno == logging.WARNING]


# ── ① 5 个控制帧：0 派发 / 0 入站审计 / 恰好一行日志 ───────────────────────


@pytest.mark.parametrize("event", CONTROL_EVENTS)
async def test_control_frame_produces_zero_turn(monkeypatch, caplog, capsys, event):
    """每个控制帧：不派发、不留收据、不写审计 —— 只留一行日志。"""
    with caplog.at_level(logging.DEBUG, logger=LOG):
        h = await _drive(
            monkeypatch,
            [_event_frame(event, conversation_id="cv_x", seq=7, state="read")],
        )
    out = capsys.readouterr().out

    assert h.dispatched == [], f"{event} 帧被派发成了入站消息（空 turn）"
    assert h.receipts == [], f"{event} 帧不得留下入站收据"
    assert _audit_rows() == [], f"{event} 帧不得写入站审计"

    if event == "sync_error":
        # replay 失败必须看得见：恰好一行 warning，且点名 event
        warns = [ln for ln in out.splitlines() if "control frame" in ln]
        assert len(warns) == 1, f"sync_error 应恰好一行 warning，实际 {warns}"
        assert "sync_error" in warns[0]
        assert _debug_records(caplog) == [], "sync_error 不应降级成 debug"
        assert _warning_records(caplog) == []
    else:
        debugs = _debug_records(caplog)
        assert len(debugs) == 1, f"{event} 应恰好一行 debug，实际 {len(debugs)}"
        assert event in debugs[0].getMessage()
        assert "control frame" not in out, f"{event} 不应打印可见日志"


@pytest.mark.parametrize("event", CONTROL_EVENTS)
async def test_control_frame_without_data_payload_is_also_ignored(monkeypatch, event):
    """裸 ``{"event": ...}``（无 data）同样忽略 —— 判据是 event 存在，不是形状齐。"""
    h = await _drive(monkeypatch, [json.dumps({"event": event})])
    assert h.dispatched == []
    assert h.receipts == []


# ── ② 未知 event：默认忽略（判据反转的核心）────────────────────────────────


async def test_unknown_event_is_ignored_by_default(monkeypatch, caplog, capsys):
    """``heartbeat_v2`` 这种没见过的 event ⇒ 忽略，**不得**落到消息分支。"""
    with caplog.at_level(logging.DEBUG, logger=LOG):
        h = await _drive(monkeypatch, [_event_frame("heartbeat_v2", seq=1)])
    out = capsys.readouterr().out

    assert h.dispatched == [], "未知 event 被当成消息派发（将来每加一个 event 就是一次事故）"
    assert h.receipts == []
    assert _audit_rows() == []
    debugs = _debug_records(caplog)
    assert len(debugs) == 1
    assert "heartbeat_v2" in debugs[0].getMessage()
    assert "unrecognised" in debugs[0].getMessage()
    # 只留 debug：stdout 里既不该出现事件名，也不该出现「入站」流水
    assert "heartbeat_v2" not in out
    assert "[flute] inbound" not in out


async def test_unknown_event_carrying_message_lookalike_fields_still_not_dispatched(
    monkeypatch,
):
    """带 event 的帧哪怕碰巧有 id/sender 也不是消息（消息由「无 event」定义）。"""
    h = await _drive(
        monkeypatch,
        [json.dumps({"event": "heartbeat_v2", "id": 900, "sender": PEER, "type": "task"})],
    )
    assert h.dispatched == []
    assert h.receipts == []


# ── ③ 消息帧形状：缺 id / 缺 sender ⇒ warning 后拒掉 ───────────────────────


@pytest.mark.parametrize(
    "payload, missing",
    [
        ({"sender": PEER, "type": "task", "content": "x"}, "id"),
        ({"id": 801, "type": "task", "content": "x"}, "sender"),
        ({"id": 802, "sender": "   ", "type": "task", "content": "x"}, "sender(blank)"),
        ({"id": None, "sender": PEER, "type": "task"}, "id(None)"),
    ],
)
async def test_malformed_message_frame_rejected_before_dispatch(
    monkeypatch, capsys, payload, missing
):
    """缺 id 或 sender ⇒ 0 派发 + 0 收据 + 0 审计 + 恰好一行 warning（带 event 键）。"""
    h = await _drive(monkeypatch, [json.dumps(payload)])
    out = capsys.readouterr().out
    warns = [ln for ln in out.splitlines() if "malformed message frame" in ln]

    assert h.dispatched == [], f"缺 {missing} 的帧被派发了"
    assert h.receipts == [], "畸形帧不得留收据"
    assert _audit_rows() == [], "畸形帧不得写入站审计"
    assert len(warns) == 1, f"应恰好一行 warning，实际 {out!r}"
    assert "event=<none>" in warns[0], "没有 event 键时要点名 `<none>`，不要留 `?`"


async def test_explicit_null_event_still_uses_none_placeholder(monkeypatch, capsys):
    """``"event": null`` 视同「没有 event」⇒ 走消息分支并按形状拒掉，文案写 `<none>`。"""
    h = await _drive(monkeypatch, [json.dumps({"event": None, "type": "task"})])
    out = capsys.readouterr().out
    assert h.dispatched == []
    assert "event=<none>" in out


# ── ④ 协商帧行为不变（拦截不得吃掉 connected / protocol_status）────────────


async def test_connected_and_protocol_status_still_handled(monkeypatch, caplog):
    """``connected`` 触发握手回调，``protocol_status`` 落协商状态 —— 都**不**派发。"""
    h = await _drive(
        monkeypatch,
        [
            json.dumps(
                {"event": "connected", "data": {"agent_id": PEER, "display_name": "peer"}}
            ),
            json.dumps(
                {
                    "event": "protocol_status",
                    "data": {"status": "ok", "change_class": "L0"},
                }
            ),
        ],
    )
    assert h.dispatched == [], "协商帧不得派发成入站消息"
    assert h.adapter._negotiation_state == "OK"
    assert h.adapter._negotiation.get("status") == "ok"


# ── ⑤ 混合序列：派发次数 == 消息帧数 ───────────────────────────────────────


async def test_mixed_frame_sequence_dispatches_only_message_frames(monkeypatch):
    """真实帧序（重连窗口）：控制帧夹着消息帧 ⇒ 派发次数恰等于消息帧数。"""
    frames = [
        json.dumps({"event": "connected", "data": {"agent_id": PEER}}),
        _event_frame("pong"),
        _event_frame("sync_complete", replayed=3),
        _message_frame(901, "task", content="one"),
        _event_frame("receipt_ack", conversation_id="cv_x", seq=1),
        _event_frame("receipt", conversation_id="cv_x", seq=2, state="read"),
        _message_frame(902, "chat", content="two"),
        _event_frame("heartbeat_v2"),
        json.dumps({"id": 903, "type": "task", "content": "no sender"}),  # 畸形
        _message_frame(904, "deliver", content="three"),
        _event_frame("sync_error", reason="cursor gone"),
    ]
    h = await _drive(monkeypatch, frames)

    assert [m.message_id for m in h.dispatched] == ["901", "902", "904"]
    assert len(h.dispatched) == 3, "派发次数必须等于消息帧数（控制帧不得夹带空 turn）"
    assert len(h.receipts) == 3
    assert len(_audit_rows()) == 3


# ── 辅助：控制帧不得改协议状态 / 复用判据不重复实现 ────────────────────────


def test_control_event_set_is_the_one_the_loop_uses():
    """常量本身也是契约：5 个控制帧都在，``sync_error`` 是唯一的 loud 档。"""
    assert set(CONTROL_EVENTS) <= set(flute_adapter._CONTROL_EVENTS)
    assert flute_adapter._LOUD_CONTROL_EVENTS == frozenset({"sync_error"})
