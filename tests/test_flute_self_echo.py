"""#62 · 牧笛适配器的「自己发的回声」判据 · Flute self-echo filter.

**缺陷**：WS 接收循环里写的是 ``data["sender"] == self.agent_id`` —— 两侧取自
**不同的身份空间**（``sender`` 是消息行的历史文本列 ``shepherd:<handle>``，
``agent_id`` 在已注册 profile 上是 16 位 uid），比较恒为假。于是重连后自己发的
消息被当成新入站派发 ⇒ 自唤醒 + token 燃烧（实测 90 分钟 5 条，issue #62）。

**本文件**守卫的是「判据唯一 + 两种身份形态都认」：

1. ``sender_uid == 本机 uid`` ⇒ 丢弃 + 一行 ``[flute] dropped self-echo id=<id>``；
   其它 uid ⇒ 派发；
2. 无 ``sender_uid`` 的 legacy 帧（``sender: shepherd:<handle>``）⇒ 归一化后与本机
   handle **精确相等**才丢弃；**只差一个字符不许误判**；
3. 接收循环**必须**调用 :meth:`FluteAdapter.is_self_sender`（spy 断言，防止将来
   新增路径绕过判据）；
4. 重连补发场景（桩 WS 驱动**真实** ``_connect_ws``）：自己发的消息产生 **0** 个
   inbound turn。第 4 条是 issue 验收第 4 条在本仓的替代验证 —— 服务端的
   replay 过滤在牧笛仓（companion repo）侧，本仓只能验证「收到自己的帧也不派发」。

删除 ``is_self_sender`` 调用 / 改回 ``sender == agent_id`` / 把比较放宽成前缀匹配
⇒ 本文件必须报红。
"""

from __future__ import annotations

import json
import os
import sqlite3
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from shepherd import identity
import shepherd.plugins.platforms.flute.adapter as flute_adapter
from shepherd.plugins.platforms.flute.adapter import FluteAdapter

#: 本机 uid（Crockford Base32：0-9 + A-Z 去掉 I L O U）
UID = "AB12CD34EF56GH78"
#: 对端 uid
PEER_UID = "ZY98XW76VT54SR32"
#: 本机 handle（注册形态）
HANDLE = "agent-a"
PEER = "shepherd:agent-b"
PEER_UID2 = "K7PMQ2RS4TVW6XYZ"  # 另一台对端


# ── 桩 WebSocket（与 test_flute_inbound_receipt.py 同形，独立一份以便单跑）───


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


def _frame(msg_id, msg_type="task", *, sender=PEER, content="body", **extra):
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
    """三件事：不碰真实实例目录、审计落临时库、身份读文件退化成显式桩。"""
    monkeypatch.setattr(flute_adapter, "get_profiles_dir", lambda: str(tmp_path))
    monkeypatch.setattr(flute_adapter, "_INBOUND_AUDIT", None)
    # 默认「没有身份文件」（未注册）：需要 uid/handle 的用例各自改。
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


async def _drive(monkeypatch, frames: list[str], received: list, *, agent_id=UID):
    ws = _FakeWS(frames)
    monkeypatch.setattr(
        flute_adapter, "_ws_lib", type("L", (), {"connect": _FakeConnect(ws)})
    )
    adapter = FluteAdapter(endpoint="http://127.0.0.1:8999", agent_id=agent_id, flute_token="t")
    adapter._running = True

    async def _collect(message):
        received.append(message)

    adapter.on_message(_collect)
    await adapter._connect_ws()
    return adapter


# ── ① sender_uid 形态 ─────────────────────────────────────────────────────


async def test_sender_uid_equal_to_local_uid_is_dropped_with_log(monkeypatch, capsys):
    """``sender_uid == 本机 uid`` ⇒ 丢弃，且**留痕**（不静默 continue）。"""
    received: list = []
    await _drive(
        monkeypatch,
        [_frame(501, sender=f"shepherd:{HANDLE}", sender_uid=UID)],
        received,
    )
    out = capsys.readouterr().out
    assert received == []
    assert f"[flute] dropped self-echo id=501 (sender_uid={UID})" in out
    assert _audit_rows() == [], "回声不得留入站收据（收据只对『对端到达的帧』负责）"


async def test_other_sender_uid_is_dispatched(monkeypatch):
    """其它 uid ⇒ 派发（哪怕 legacy ``sender`` 缺字段/是别的东西）。"""
    received: list = []
    await _drive(
        monkeypatch,
        [_frame(502, sender="shepherd:agent-b", sender_uid=PEER_UID)],
        received,
    )
    assert len(received) == 1
    assert received[0].message_id == "502"


async def test_uid_verdict_is_decisive_over_legacy_text(monkeypatch):
    """``sender_uid`` 明确指向对端时，legacy ``sender`` 文本不参与判定。"""
    received: list = []
    await _drive(
        monkeypatch,
        # legacy 文本「看起来像自己」，但 uid 说是对端 ⇒ 必须派发（uid 是决定性判据）
        [_frame(503, sender=f"shepherd:{HANDLE}", sender_uid=PEER_UID)],
        received,
    )
    assert len(received) == 1


# ── ② legacy sender 形态（老服务端 / 老部署）─────────────────────────────


async def test_legacy_sender_matching_local_handle_is_dropped(monkeypatch, capsys):
    """无 ``sender_uid`` 时，legacy ``sender = shepherd:<本机 handle>`` ⇒ 丢弃 + 留痕。"""
    monkeypatch.setattr(identity, "handle", lambda *a, **k: HANDLE)
    received: list = []
    await _drive(monkeypatch, [_frame(504, sender=f"shepherd:{HANDLE}")], received)
    out = capsys.readouterr().out
    assert received == []
    assert "[flute] dropped self-echo id=504" in out


async def test_legacy_sender_off_by_one_char_is_not_dropped(monkeypatch, capsys):
    """只差一个字符**不是自己** —— 宁可放行对端，也不能把入站静音。"""
    monkeypatch.setattr(identity, "handle", lambda *a, **k: HANDLE)
    received: list = []
    await _drive(
        monkeypatch,
        [
            _frame(505, sender=f"shepherd:{HANDLE}x"),   # 多一个字符
            _frame(506, sender=f"shepherd:{HANDLE[:-1]}"),  # 少一个字符
        ],
        received,
    )
    out = capsys.readouterr().out
    assert [m.message_id for m in received] == ["505", "506"]
    assert "dropped self-echo" not in out


async def test_legacy_sender_matches_profile_derived_handle(monkeypatch, capsys):
    """部署以 ``<profile><handle_suffix>`` 注册 ⇒ default_handle 也必须认。"""
    monkeypatch.setattr(identity, "default_handle", lambda *a, **k: "agent-a-x")
    received: list = []
    await _drive(monkeypatch, [_frame(507, sender="shepherd:agent-a-x")], received)
    out = capsys.readouterr().out
    assert received == []
    assert "dropped self-echo id=507" in out


async def test_legacy_sender_matches_explicit_legacy_agent_id(monkeypatch, capsys):
    """未注册部署（``agent_id = shepherd:<profile>``，无身份文件）同样要认。"""
    received: list = []
    await _drive(
        monkeypatch,
        [_frame(508, sender="shepherd:demo")],
        received,
        agent_id="shepherd:demo",
    )
    out = capsys.readouterr().out
    assert received == []
    assert "dropped self-echo id=508" in out


# ── ③ 判据唯一：接收循环必须调用 helper ─────────────────────────────────


async def test_receive_loop_calls_the_single_helper(monkeypatch):
    """spy 断言：每一帧都过 ``is_self_sender``（未来新增路径不得绕过判据）。"""
    monkeypatch.setattr(identity, "handle", lambda *a, **k: HANDLE)
    calls: list[dict] = []

    original = FluteAdapter.is_self_sender

    def _spy(self, data):
        calls.append(data)
        return original(self, data)

    adapter = FluteAdapter(endpoint="http://127.0.0.1:8999", agent_id=UID, flute_token="t")
    adapter._running = True
    monkeypatch.setattr(adapter, "is_self_sender", _spy.__get__(adapter, FluteAdapter))

    received: list = []

    async def _collect(message):
        received.append(message)

    adapter.on_message(_collect)
    ws = _FakeWS(
        [
            _frame(601, sender=f"shepherd:{HANDLE}", sender_uid=UID),  # 自己
            _frame(602, sender=PEER),                                   # 对端
        ]
    )
    monkeypatch.setattr(
        flute_adapter, "_ws_lib", type("L", (), {"connect": _FakeConnect(ws)})
    )
    await adapter._connect_ws()

    assert [d.get("id") for d in calls] == [601, 602], "每一帧都必须过统一判据"
    assert [m.message_id for m in received] == ["602"]


# ── ④ 重连补发：自己的消息产生 0 个 inbound turn（验收第 4 条的替代验证）──


async def test_reconnect_replay_of_own_messages_yields_zero_turns(monkeypatch, capsys):
    """桩 WS 驱动**真实** ``_connect_ws``：重连补发的自己消息 0 turn，对端 1 turn。

    替代说明（issue 验收第 4 条）：服务端「replay 时按 sender_uid 排除自己」在
    牧笛仓（#11 / companion repo）已合，本仓拿不到那个服务端；这里验证的是
    客户端**下半条腿** —— 即使自己的帧被补发过来，也不产生任何入站回合。
    """
    monkeypatch.setattr(identity, "handle", lambda *a, **k: HANDLE)
    received: list = []
    await _drive(
        monkeypatch,
        [
            _frame(701, sender=f"shepherd:{HANDLE}", sender_uid=UID, content="mine-uid"),
            _frame(702, sender=f"shepherd:{HANDLE}", content="mine-legacy"),
            _frame(703, sender=PEER, sender_uid=PEER_UID2, content="peer"),
        ],
        received,
    )
    out = capsys.readouterr().out
    assert [m.content for m in received] == ["peer"], "自己的补发消息产生了入站回合"
    assert "dropped self-echo id=701" in out
    assert "dropped self-echo id=702" in out
    # 对端的帧照旧有收据
    assert any("id=703" in r["summary"] for r in _audit_rows())


# ── 辅助：身份只解析一次（每帧都读文件会把判据变成 IO 热点）────────────────


def test_local_identity_is_resolved_once(monkeypatch):
    calls: list[str] = []
    monkeypatch.setattr(identity, "handle", lambda *a, **k: calls.append("h") or HANDLE)
    adapter = FluteAdapter(endpoint="http://127.0.0.1:8999", agent_id=UID, flute_token="t")
    for _ in range(3):
        adapter.is_self_sender({"id": 1, "sender": PEER})
    assert calls == ["h"], "本机身份必须缓存（只解析一次）"
