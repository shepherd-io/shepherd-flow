"""牧笛多设备 · 适配器侧（device_id / sync 游标 / 回执）· Flute P2 client side.

服务端 P2 把投递队列与已读游标按 `(uid, device_id)` 分桶。适配器这一侧要做的
只有三件事，本文件逐一钉住：

1. **设备标识**：每个 profile 生成一次、长期复用（0600），重连不变；
2. **握手后上报游标**：`{"type":"sync","cursors":{conv: seq}}`，服务端据此补发；
3. **入站回执**：`delivered`（设备级）+ `read`（账号级），并落盘进度。

防退化：把 `&device_id=` 从 URL 去掉 ⇒ 用例 2 红；把 sync 帧去掉 ⇒ 用例 3 红；
把回执去掉 ⇒ 用例 4 红。
"""

from __future__ import annotations

import json
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

import shepherd.plugins.platforms.flute.adapter as flute_adapter
from shepherd.plugins.platforms.flute.adapter import FluteAdapter

AGENT = "shepherd:agent-a"
PEER = "shepherd:agent-b"
CONV = "cv_01M7SV8SJHNHHJYXTF4MVGAKDH"


class _FakeWS:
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
    def __init__(self, ws: _FakeWS, captured: dict):
        self._ws = ws
        self._captured = captured

    def __call__(self, url, **kwargs):
        self._captured["url"] = url
        return self

    async def __aenter__(self):
        return self._ws

    async def __aexit__(self, *exc):
        return False


@pytest.fixture(autouse=True)
def _isolated_profiles(tmp_path, monkeypatch):
    """把 profile 目录指到临时目录 —— 设备标识与游标都落在里面。"""
    monkeypatch.setenv("SHEPHERD_PROFILES_DIR", str(tmp_path / "profiles"))
    yield tmp_path / "profiles"


def _frame(msg_id=1, *, conv=CONV, seq=7, msg_type="chat"):
    return json.dumps({
        "id": msg_id, "sender": PEER, "type": msg_type, "content": "hi",
        "conversation_id": "conv-legacy", "unified_conv_id": conv, "seq": seq,
        "dm": True,
    })


async def _drive(monkeypatch, frames, sent_box, captured):
    ws = _FakeWS(frames)
    monkeypatch.setattr(
        flute_adapter, "_ws_lib",
        type("L", (), {"connect": _FakeConnect(ws, captured)}),
    )
    adapter = FluteAdapter(endpoint="http://127.0.0.1:8999", agent_id=AGENT,
                           flute_token="tok")
    adapter._running = True

    async def _collect(m):
        sent_box.append(m)

    adapter.on_message(_collect)
    await adapter._connect_ws()
    return adapter


def test_device_id_is_stable_and_private(_isolated_profiles):
    first = flute_adapter.ensure_device_id("agent-a")
    second = flute_adapter.ensure_device_id("agent-a")
    assert first == second
    assert first.startswith("shepherd-")
    path = flute_adapter.device_id_path("agent-a")
    assert oct(os.stat(path).st_mode & 0o777) == "0o600"


def test_copied_profile_on_another_machine_gets_a_new_device_id(
    monkeypatch, _isolated_profiles,
):
    """同一账号在两台机器上 = 两个设备：共用一个 id 会互相顶连接。"""
    first = flute_adapter.ensure_device_id("agent-a")
    monkeypatch.setattr(flute_adapter.socket, "gethostname", lambda: "another-host")
    second = flute_adapter.ensure_device_id("agent-a")
    assert second != first
    # 账号身份不在这里 —— 换设备不影响 uid/历史，只是另开一个投递桶
    assert second.startswith("shepherd-")


@pytest.mark.asyncio
async def test_ws_url_carries_device_id(monkeypatch, _isolated_profiles):
    captured: dict = {}
    await _drive(monkeypatch, [], [], captured)
    device_id = flute_adapter.ensure_device_id("agent-a")
    assert f"device_id={device_id}" in captured["url"]
    assert captured["url"].endswith("/ws?token=tok&device_id=" + device_id)


@pytest.mark.asyncio
async def test_sync_frame_reports_persisted_cursors(monkeypatch, _isolated_profiles):
    flute_adapter.write_sync_cursors("agent-a", {CONV: 41})
    captured: dict = {}
    frames = [json.dumps({"event": "connected", "data": {"agent_id": AGENT}})]
    adapter = await _drive(monkeypatch, frames, [], captured)
    sent = [json.loads(p) for p in adapter._ws_conn.sent]
    sync = [f for f in sent if f.get("type") == "sync"]
    assert sync and sync[0]["cursors"] == {CONV: 41}


@pytest.mark.asyncio
async def test_inbound_sends_delivered_and_read_and_persists_cursor(
    monkeypatch, _isolated_profiles,
):
    captured: dict = {}
    received: list = []
    adapter = await _drive(monkeypatch, [_frame(seq=12)], received, captured)

    sent = [json.loads(p) for p in adapter._ws_conn.sent]
    receipts = [f for f in sent if f.get("type") == "receipt"]
    assert [r["state"] for r in receipts] == ["delivered", "read"]
    assert all(r["seq"] == 12 and r["conversation_id"] == CONV for r in receipts)

    assert flute_adapter.read_sync_cursors("agent-a") == {CONV: 12}
    assert adapter.device_id


@pytest.mark.asyncio
async def test_legacy_frames_without_unified_fields_send_no_receipt(
    monkeypatch, _isolated_profiles,
):
    captured: dict = {}
    legacy = json.dumps({
        "id": 9, "sender": PEER, "type": "chat", "content": "old",
        "conversation_id": "conv-legacy", "dm": True,
    })
    adapter = await _drive(monkeypatch, [legacy], [], captured)
    sent = [json.loads(p) for p in adapter._ws_conn.sent]
    assert not [f for f in sent if f.get("type") in ("receipt", "sync")]
