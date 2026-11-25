"""牧笛 v4.4 协议协商（握手 / 分级 / 告警）· Flute protocol negotiation.

**缺口（基线结论：协商面零测试）**：`grep -rln "hello_ack|_handle_protocol_status|
negotiation" tests/` ⇒ **零命中** —— 红线「I3 必须逐字保留协议协商行为」当时**没有
任何东西能证明保留**。

本文件把协商路径**真跑起来**：沿用 `test_flute_inbound_receipt.py` 的桩 WS 手法，
但这次喂的是 `connected(hello)` 与 `protocol_status` 帧（不只业务帧），断言
握手应答的实际内容、定级、差集注入与告警去重逐条不变。

覆盖（行号见 S1 取证）：
`_handle_connected_frame(:848)` / `_send_hello_ack(:897)` / `_handle_protocol_status(:935)`
/ `_state_from_report(:963)` / `_diff_signature(:974)` / `_local_injection_line(:993)`
/ `_alert_negotiation(:1003)` / `negotiation_notice(:1053)`。

真源：shepherd-flute 的 `spec/protocol.yaml`；本仓库只讲客户端视角。
删握手 / 把差集告警改成每次刷屏 / 把正常态也注入会话 ⇒ 本文件必须报红。
"""

from __future__ import annotations

import asyncio
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

import shepherd._feishu_bridge as feishu_bridge
import shepherd.plugins.platforms.flute.adapter as flute_adapter
from shepherd.plugins.platforms.flute.adapter import (
    ADAPTER_NAME,
    ADAPTER_VERSION,
    FluteAdapter,
    NEGOTIATED_BROKEN,
    NEGOTIATED_DEGRADED,
    NEGOTIATED_MISMATCH,
    NEGOTIATED_OK,
    NEGOTIATED_UNKNOWN,
)

AGENT = "shepherd:muyangren"
PEER = "shepherd:agent-b"
SERVER_VERSION = "flute-server 4.4.0"
FINGERPRINT = "fp-4.4-abc"


# ── 桩 WebSocket（与 inbound receipt 同款：只吐预置帧 + 记下发出去了什么）──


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
    def __init__(self, ws: _FakeWS):
        self._ws = ws

    def __call__(self, *args, **kwargs):
        return self

    async def __aenter__(self):
        return self._ws

    async def __aexit__(self, *exc):
        return False


def _hello(types=None, *, aliases=None, fingerprint=FINGERPRINT, version="4.4") -> dict:
    return {
        "protocol_version": version,
        "contract_fingerprint": fingerprint,
        "message_types": [
            {"name": t, "summary": f"{t} 的说明"} for t in (types or flute_adapter._INBOUND_TYPES)
        ],
        "deprecated_aliases": aliases or [],
    }


def _connected_frame(hello: dict | None) -> str:
    data: dict = {"agent_id": AGENT, "display_name": "牧羊人"}
    if hello is not None:
        data["hello"] = hello
    return json.dumps({"event": "connected", "data": data})


def _status_frame(report: dict) -> str:
    return json.dumps({"event": "protocol_status", "data": report})


def _business_frame(msg_id=1, msg_type="task") -> str:
    return json.dumps({
        "id": msg_id,
        "sender": PEER,
        "channel_id": f"dm:{AGENT}:{PEER}",
        "content": "body",
        "type": msg_type,
        "conversation_id": "conv-x",
        "dm": True,
    })


def _adapter(*, token="tok") -> FluteAdapter:
    a = FluteAdapter(endpoint="http://127.0.0.1:8999", agent_id=AGENT, flute_token=token)
    a._running = True
    return a


@pytest.fixture(autouse=True)
def _isolated_shepherd_home(tmp_path, monkeypatch):
    """把 `SHEPHERD_HOME` 指到临时目录 —— **本模块不得读真实数据目录**。

    根因：`FluteAdapter.__init__` 由 `agent_id`（`shepherd:muyangren`）推出
    `profile_id=muyangren`，随后 `read_sync_cursors()` 读
    `$SHEPHERD_HOME/profiles/muyangren/flute-sync.json`。真跑过网关的机器上该文件
    有游标 ⇒ 适配器在握手后补发一帧 `{"type":"sync","cursors":{...}}`，把「只断言
    hello_ack / 老服务端零发送」的用例打成假红（与本次改动无关，属环境依赖红）。

    与 `test_flute_device_sync.py` 的 `_isolated_profiles` 同源手法：路径是**调用期**
    解析（`paths.get_profiles_dir()`），所以 monkeypatch 环境变量即生效。这里隔离
    整个模块（autouse），不只两条用例 —— 免得以后新加用例再踩同一个坑。
    """
    monkeypatch.setenv("SHEPHERD_HOME", str(tmp_path))
    yield tmp_path


async def _drive(monkeypatch, frames: list[str], *, received: list | None = None):
    ws = _FakeWS(frames)
    monkeypatch.setattr(
        flute_adapter, "_ws_lib", type("L", (), {"connect": _FakeConnect(ws)})
    )
    a = _adapter()
    if received is not None:
        async def _collect(m):
            received.append(m)

        a.on_message(_collect)
    await a._connect_ws()
    return a, ws


async def _close(a: FluteAdapter) -> None:
    """收尾：把 `_connect_ws` 拉起的看门狗取消掉，别留悬挂任务。"""
    if a._ws_health_task is not None:
        a._ws_health_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await a._ws_health_task


# ── _state_from_report：证据优先于标签 ─────────────────────────────────


@pytest.mark.parametrize(
    "report,expected",
    [
        ({"status": "ok"}, NEGOTIATED_OK),
        ({"status": "adapter_stale"}, NEGOTIATED_DEGRADED),
        ({"status": "server_stale"}, NEGOTIATED_DEGRADED),
        ({"status": "breaking"}, NEGOTIATED_MISMATCH),
        ({"status": "unnegotiated"}, NEGOTIATED_UNKNOWN),
        ({"status": "BREAKING", "change_class": "l3"}, NEGOTIATED_BROKEN),  # 大小写不敏感
        ({"status": "breaking", "change_class": "L3"}, NEGOTIATED_BROKEN),  # 结构变更 ⇒ 强制兜底
        ({"change_class": "L0"}, NEGOTIATED_OK),      # status 缺失 ⇒ 退到定级
        ({"change_class": "L2"}, NEGOTIATED_MISMATCH),
        ({"change_class": "L3"}, NEGOTIATED_BROKEN),
        ({}, NEGOTIATED_UNKNOWN),                     # 什么都没有 ⇒ 未定级
        ({"status": "something-new", "change_class": "L9"}, NEGOTIATED_UNKNOWN),
    ],
)
def test_state_from_report_table(report, expected):
    assert FluteAdapter._state_from_report(report) == expected


def test_diff_signature_is_order_insensitive_and_status_sensitive():
    a = {"status": "adapter_stale", "change_class": "L1", "missing_types": ["b", "a"]}
    b = {"status": "adapter_stale", "change_class": "L1", "missing_types": ["a", "b"]}
    c = {"status": "breaking", "change_class": "L2", "missing_types": ["a", "b"]}
    assert FluteAdapter._diff_signature(a) == FluteAdapter._diff_signature(b)
    assert FluteAdapter._diff_signature(a) != FluteAdapter._diff_signature(c)
    assert FluteAdapter._diff_signature({}) == "|||"


def test_local_injection_line_is_machine_readable():
    line = FluteAdapter._local_injection_line(
        {
            "status": "adapter_stale",
            "server_version": SERVER_VERSION,
            "missing_types": ["deliver"],
            "extra_types": [],
        },
        NEGOTIATED_DEGRADED,
    )
    assert line.startswith("[flute-adapter] status=adapter_stale")
    assert f"server={SERVER_VERSION}" in line
    assert f"adapter={ADAPTER_VERSION}" in line
    assert 'missing=["deliver"]' in line
    assert "extra=[]" in line


# ── _handle_connected_frame / _send_hello_ack：握手 ─────────────────────


def test_old_server_without_hello_does_not_handshake(capsys):
    """老服务端没有 `hello` ⇒ 不握手、不告警、不报错（零成本），按旧行为。"""
    a = _adapter()
    a._ws_conn = _FakeWS([])

    asyncio.run(a._handle_connected_frame({"agent_id": AGENT}))

    out = capsys.readouterr().out
    assert flute_adapter._lm().t("flute.negotiation.log_no_hello") in out
    assert a._server_declared_types is None, "没有能力声明 ⇒ 保持「未握手」"
    assert a._negotiation_state == NEGOTIATED_UNKNOWN
    assert a._ws_conn.sent == [], "老服务端不得收到握手应答"


def test_hello_ack_reports_identity_versions_and_claimed_types():
    """握手应答只说一句话：我是谁 / 版本 / 声称支持哪些类型（协议知识归服务端）。"""
    a = _adapter()
    ws = _FakeWS([])
    a._ws_conn = ws

    asyncio.run(a._handle_connected_frame({"agent_id": AGENT, "hello": _hello()}))

    assert len(ws.sent) == 1, "覆盖完整时必须回一句话"
    ack = json.loads(ws.sent[0])
    assert ack["event"] == "hello_ack"
    data = ack["data"]
    assert data["adapter_name"] == ADAPTER_NAME
    assert data["adapter_version"] == ADAPTER_VERSION
    assert data["protocol_version"] == "4.4", "协议版本一律照抄服务端（不靠版本号吓自己）"
    assert data["contract_fingerprint"] == FINGERPRINT, "类型被完全覆盖 ⇒ 照抄指纹（诚实声明）"
    assert data["claimed_types"] == sorted(flute_adapter._INBOUND_TYPES)
    # 服务端首帧能力声明已登记（供差集告警取真源说明）
    assert a._server_declared_types == frozenset(flute_adapter._INBOUND_TYPES)
    assert a._server_type_info["task"]["summary"] == "task 的说明"
    assert a._server_fingerprint == FINGERPRINT


def test_hello_ack_does_not_claim_a_fingerprint_when_types_are_missing(capsys):
    """类型维度已有缺口 ⇒ 不冒充一致（留空），把缺口交给 claimed_types 暴露。"""
    a = _adapter()
    ws = _FakeWS([])
    a._ws_conn = ws

    asyncio.run(a._handle_connected_frame(
        {"agent_id": AGENT, "hello": _hello(types=["task", "future-type"])}
    ))

    ack = json.loads(ws.sent[0])
    assert ack["data"]["contract_fingerprint"] == ""
    assert ack["data"]["claimed_types"] == sorted(flute_adapter._INBOUND_TYPES)
    assert a._server_declared_types == frozenset({"task", "future-type"})
    out = capsys.readouterr().out
    assert "covered=False" in out


def test_hello_ack_registers_deprecated_aliases():
    a = _adapter()
    a._ws_conn = _FakeWS([])
    asyncio.run(a._handle_connected_frame(
        {"hello": _hello(aliases=[{"alias": "done", "canonical": "deliver"}])}
    ))
    assert a._server_alias_map == {"done": "deliver"}


def test_send_ws_frame_without_connection_is_silent():
    """没有连接时可发不出去 ⇒ 只返回 False，绝不抛（握手失败不能弄死连接）。"""
    a = _adapter()
    a._ws_conn = None
    assert asyncio.run(a._send_ws_frame({"event": "hello_ack"}, what="hello_ack")) is False


# ── _handle_protocol_status：定级 / 注入 / 告警去重 ─────────────────────


def test_ok_status_is_zero_cost(capsys):
    """L0 ⇒ 不注入会话、不告警（正常态零 token 成本）。"""
    a = _adapter()
    a._server_protocol_version = "4.4"
    a._ws_conn = _FakeWS([])

    a._handle_protocol_status({
        "status": "ok", "change_class": "L0", "session_injection": "正常态也不该注入",
    })

    assert a._negotiation_state == NEGOTIATED_OK
    assert a._negotiation_injection == ""
    assert a.negotiation_notice() == ""
    out = capsys.readouterr().out
    assert flute_adapter._lm().t(
        "flute.negotiation.log_status", state=NEGOTIATED_OK, change_class="L0",
        missing="[]", extra="[]", responsibility="?",
    ) in out


def test_unnegotiated_report_is_also_zero_cost():
    a = _adapter()
    a._handle_protocol_status({"status": "unnegotiated", "session_injection": "x"})
    assert a._negotiation_state == NEGOTIATED_UNKNOWN
    assert a._negotiation_injection == ""


def test_degraded_report_injects_session_line_and_alerts_once(monkeypatch):
    """降级 ⇒ 注入一行 + 告警一次；**同一条差异只推一次**（不刷屏）。"""
    a = _adapter()
    a._server_protocol_version = "4.4"
    alerts: list = []
    monkeypatch.setattr(a, "_alert_negotiation", lambda r, s: alerts.append(s))

    report = {
        "status": "adapter_stale",
        "change_class": "L1",
        "responsibility": "adapter",
        "server_version": SERVER_VERSION,
        "session_injection": "[flute-adapter] 服务端类型有缺口",
        "missing_types": ["deliver"],
    }
    a._handle_protocol_status(dict(report))
    a._handle_protocol_status(dict(report))          # 同一差异：不得再推
    assert alerts == [NEGOTIATED_DEGRADED], "同一条差异只告警一次"

    a._handle_protocol_status({**report, "missing_types": ["deliver", "request"]})
    assert len(alerts) == 2, "换了差异签名 ⇒ 允许再推一次"

    assert a._negotiation_injection == "[flute-adapter] 服务端类型有缺口"
    assert a.negotiation_notice() == "[flute-adapter] 服务端类型有缺口"
    assert a.negotiation_notice() == "", "同一条差异只注入一次会话"


def test_missing_session_injection_falls_back_to_local_line():
    a = _adapter()
    a._handle_protocol_status({
        "status": "adapter_stale",
        "change_class": "L1",
        "server_version": SERVER_VERSION,
        "missing_types": ["deliver"],
        "extra_types": ["legacy"],
    })
    assert a._negotiation_injection == a._local_injection_line(
        a._negotiation, NEGOTIATED_DEGRADED
    )
    assert "[flute-adapter] status=adapter_stale" in a._negotiation_injection
    assert '"legacy"' in a._negotiation_injection


def test_new_signature_re_arms_the_session_notice():
    """差异换了一条 ⇒ 允许再注入一行（「每条一次」，不是「一辈子一次」）。"""
    a = _adapter()
    a._handle_protocol_status({"status": "adapter_stale", "change_class": "L1",
                               "session_injection": "line-1"})
    assert a.negotiation_notice() == "line-1"
    assert a.negotiation_notice() == ""
    a._handle_protocol_status({"status": "server_stale", "change_class": "L1",
                               "session_injection": "line-2"})
    assert a.negotiation_notice() == "line-2"


def test_breaking_l3_is_broken_not_mismatch(monkeypatch):
    a = _adapter()
    alerts: list = []
    monkeypatch.setattr(a, "_alert_negotiation", lambda r, s: alerts.append(s))
    a._handle_protocol_status({"status": "breaking", "change_class": "L3"})
    assert a._negotiation_state == NEGOTIATED_BROKEN
    assert alerts == [NEGOTIATED_BROKEN]


# ── _alert_negotiation：告警必须带「下一步动作」 ────────────────────────


def test_alert_is_not_sent_when_bridge_is_down(monkeypatch, capsys):
    """桥接未配置 ⇒ 明确留痕、不假装发出（历史上这里静默跳过过一次）。"""
    calls: list = []
    monkeypatch.setattr(flute_adapter, "bridge_to_feishu", lambda *a, **kw: calls.append((a, kw)))
    monkeypatch.setattr(feishu_bridge, "_get_bridge_config", lambda: (False, "", "/tmp/x"))

    a = _adapter()
    a._alert_negotiation(
        {"status": "adapter_stale", "change_class": "L1", "server_version": SERVER_VERSION},
        NEGOTIATED_DEGRADED,
    )

    assert calls == []
    out = capsys.readouterr().out
    assert flute_adapter._lm().t("flute.negotiation.log_alert_channel_down") in out


def test_alert_carries_next_step_and_diagnose_url(monkeypatch, capsys):
    calls: list = []
    monkeypatch.setattr(flute_adapter, "bridge_to_feishu", lambda *a, **kw: calls.append((a, kw)))
    monkeypatch.setattr(feishu_bridge, "_get_bridge_config", lambda: (True, "oc_home", "/tmp/x"))

    a = _adapter()
    a._server_protocol_version = "4.4"
    lm = flute_adapter._lm()
    a._alert_negotiation(
        {
            "status": "adapter_stale",
            "change_class": "L1",
            "responsibility": "adapter",
            "server_version": SERVER_VERSION,
            "missing_types": ["deliver"],
            "extra_types": ["legacy"],
            "fix_hint": "升级适配器",
        },
        NEGOTIATED_DEGRADED,
    )

    assert len(calls) == 1, "桥接可用 ⇒ 告警必须真的发出去"
    args, kwargs = calls[0]
    assert args[1] == AGENT and args[2] == "neg_alert", args
    assert kwargs == {"direction": "inbound"}, kwargs
    payload = args[0]
    text = payload["content"]
    assert lm.t("flute.negotiation.alert_title", state=NEGOTIATED_DEGRADED) in text
    assert lm.t("flute.negotiation.server_line",
                server=SERVER_VERSION, adapter=f"{ADAPTER_NAME} {ADAPTER_VERSION}") in text
    assert lm.t("flute.negotiation.grading_line",
                change_class="L1", status="adapter_stale", responsibility="adapter") in text
    assert lm.t("flute.negotiation.missing_line", types='["deliver"]') in text
    assert lm.t("flute.negotiation.hint_line", hint="升级适配器") in text
    assert lm.t("flute.negotiation.diagnose_line",
                url=f"/api/v1/diagnose?adapter={ADAPTER_NAME}&version={ADAPTER_VERSION}") in text
    assert lm.t("flute.negotiation.behavior_line") in text
    assert lm.t("flute.negotiation.next_step_line") in text, "告警必须带下一步动作"
    assert "flute.negotiation" not in text
    out = capsys.readouterr().out
    assert "[flute] " in out, "告警同时要在日志留痕"


# ── 端到端：真 `_connect_ws` 跑协商帧（不只业务帧） ─────────────────────


async def test_negotiation_frames_are_handled_inside_the_real_read_loop(monkeypatch):
    """`connected(hello)` + `protocol_status` 在帧循环里被拦截并生效，业务帧照旧派发。"""
    received: list = []
    a, ws = await _drive(
        monkeypatch,
        [
            _connected_frame(_hello()),
            _status_frame({
                "status": "adapter_stale",
                "change_class": "L1",
                "server_version": SERVER_VERSION,
                "session_injection": "[flute-adapter] 服务端类型有缺口",
                "missing_types": ["deliver"],
            }),
            _business_frame(4242, "task"),
        ],
        received=received,
    )
    await _close(a)

    assert len(ws.sent) == 1 and json.loads(ws.sent[0])["event"] == "hello_ack"
    assert a._negotiation_state == NEGOTIATED_DEGRADED
    assert len(received) == 1, "协商帧不得吃掉业务帧，也不得被当成业务帧派发"
    assert received[0].platform == "flute"
    assert received[0].content.startswith("[flute-adapter] 服务端类型有缺口")
    assert received[0].content.endswith("body")


async def test_business_frame_is_untouched_when_negotiation_is_ok(monkeypatch):
    """协商正常（L0）⇒ 正文**零注入**（正常态零 token 成本）。"""
    received: list = []
    a, _ws = await _drive(
        monkeypatch,
        [_connected_frame(_hello()), _status_frame({"status": "ok", "change_class": "L0"}),
         _business_frame(1, "task")],
        received=received,
    )
    await _close(a)

    assert a._negotiation_state == NEGOTIATED_OK
    assert received[0].content == "body"


async def test_old_server_keeps_old_behaviour_end_to_end(monkeypatch):
    """老服务端（无 hello）⇒ 不握手、不注入、业务帧行为与接线前逐字一致。"""
    received: list = []
    a, ws = await _drive(
        monkeypatch,
        [_connected_frame(None), _business_frame(7, "query")],
        received=received,
    )
    await _close(a)

    assert ws.sent == []
    assert a._negotiation_state == NEGOTIATED_UNKNOWN
    assert received[0].content == "body"
    assert received[0].suppress_reply is False
