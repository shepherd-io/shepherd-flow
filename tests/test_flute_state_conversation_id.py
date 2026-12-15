"""#106 · Flute 统一 WS 帧：状态机 / 协议 closure 必须用 ``legacy_conversation_id``。

Flute 9cdb747 起，入站 WS 帧的 ``conversation_id`` 是**统一会话号**（``cv_…``），
状态机会话号（``conv-…``）只在 ``legacy_conversation_id``。状态机 / 协议 closure
路径（适配器会话表、回合归属、收尾声明、核心 Story 绑定 / 熔断 / 唤醒锚点）必须读
:func:`shepherd.flute_target.state_conversation_id`（legacy 优先，旧帧原样退回）：

  · 双字段帧（``conversation_id=cv_X`` + ``legacy_conversation_id=conv-Y``）⇒
    出站 closure ``answer`` / ``deliver`` 带 ``conv-Y``；进度 / 已读仍用 ``cv_X``。
  · 旧帧（只有 ``conversation_id=conv-Z``）⇒ 行为不变。
"""

from __future__ import annotations

import ast
import asyncio
import json
import os
import sys
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

import shepherd.flute_target as ft  # noqa: E402
from shepherd import flute_closure as fc  # noqa: E402
from shepherd.gateway import core as gw_core  # noqa: E402
from shepherd.gateway.adapter_base import PlatformUser  # noqa: E402
from shepherd.gateway.status import (  # noqa: E402
    clear_turn_origin,
    note_turn_origin,
    origin_is_agent,
)
from shepherd.plugins.platforms.flute import adapter as fa  # noqa: E402

RUN_FEISHU = (
    os.path.join(os.path.dirname(__file__), "..", "src", "shepherd", "gateway", "run_feishu.py")
)

AGENT = "shepherd:agent-self"
PEER = "shepherd:peer-z"
CV_X = "cv_01M83DYT7WMS7SG8VAF2QW49BG"
CONV_Y = "conv-01bbbbbbbbbbbbbb"
CONV_Z = "conv-01cccccccccccccc"


@pytest.fixture(autouse=True)
def _clean_state():
    """进程级状态逐条用例清干净（不串味）。"""
    import importlib

    sm = importlib.import_module("shepherd.tools.send_message")

    def _clear() -> None:
        fc.reset_state()
        sm.end_round()
        sm._conversation_by_target.clear()
        sm._pending_query_reply.clear()
        sm._inbound_type_by_sender.clear()
        sm._inbound_type_by_conv.clear()
        sm._pending_query_reply_by_conv.clear()
        sm._pending_story_id.clear()
        sm._pending_story_id_at.clear()
        sm._pending_story_id_by_conv.clear()
        sm._pending_story_id_by_conv_at.clear()
        sm.reset_refusal_streaks()

    _clear()
    yield
    _clear()


# ── ① helper 本身 ──────────────────────────────────────────────────────


def test_state_conversation_id_prefers_legacy_and_falls_back():
    dual = {"conversation_id": CV_X, "legacy_conversation_id": CONV_Y}
    assert ft.state_conversation_id(dual) == CONV_Y, "legacy 字段必须优先（状态机号）"

    legacy_only = {"conversation_id": CONV_Z}
    assert ft.state_conversation_id(legacy_only) == CONV_Z, "旧帧（无 legacy 字段）原样退回"

    assert ft.state_conversation_id({"conversation_id": CV_X, "legacy_conversation_id": ""}) == CV_X
    assert ft.state_conversation_id({}) == ""
    assert ft.state_conversation_id(None) == ""
    assert ft.state_conversation_id("not-a-dict") == ""


# ── ② 适配器入站腿 + 出站 closure ───────────────────────────────────────


def _frame(
    msg_id: int,
    msg_type: str,
    *,
    conv: str,
    legacy: str = "",
    unified: str = "",
    story: str = "",
    origin: str = "",
) -> str:
    payload = {
        "id": msg_id,
        "sender": PEER,
        "channel_id": f"dm:{AGENT}:{PEER}",
        "content": f"{msg_type} 正文",
        "type": msg_type,
        "conversation_id": conv,
        "seq": 0,
        "dm": True,
    }
    if legacy or unified:
        payload["unified_conv_id"] = unified or conv
    if legacy:
        payload["legacy_conversation_id"] = legacy
    if story:
        payload["story_id"] = story
    if origin:
        payload["origin"] = origin
    return json.dumps(payload)


class _FakeWS:
    def __init__(self, frames):
        self._frames = list(frames)

    def __aiter__(self):
        return self

    async def __anext__(self):
        if not self._frames:
            raise StopAsyncIteration
        return self._frames.pop(0)


class _FakeConnect:
    def __init__(self, ws):
        self._ws = ws

    def __call__(self, *a, **kw):
        return self

    async def __aenter__(self):
        return self._ws

    async def __aexit__(self, *exc):
        return False


async def _feed(monkeypatch, frames):
    adapter = fa.FluteAdapter(endpoint="http://flute.test", agent_id=AGENT)
    adapter._running = True
    monkeypatch.setattr(fa, "bridge_to_feishu", lambda *a, **kw: None)
    monkeypatch.setattr(
        fa, "_ws_lib", type("L", (), {"connect": _FakeConnect(_FakeWS(frames))})
    )

    async def _collect(_m):
        return None

    adapter.on_message(_collect)
    await adapter._connect_ws()
    return adapter


class _FakeResp:
    def __init__(self, status: int = 200, payload: dict | None = None):
        self.status = status
        self._payload = payload if payload is not None else {"id": "m-stub"}

    async def json(self):
        return self._payload

    async def text(self) -> str:
        return json.dumps(self._payload, ensure_ascii=False)


class _FakeCtx:
    def __init__(self, resp):
        self._resp = resp

    async def __aenter__(self):
        return self._resp

    async def __aexit__(self, *exc):
        return False


class _FakeSession:
    def __init__(self, captured, resp):
        self._captured = captured
        self._resp = resp

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def post(self, url, json=None, timeout=None, headers=None):
        self._captured.append({"url": url, "body": json, "headers": headers})
        return _FakeCtx(self._resp)


async def test_unified_frame_state_tables_use_legacy_and_closure_carries_legacy(monkeypatch):
    """⭐ 双字段帧：状态表 / 出站 closure 用 conv-Y；进度仍用 cv_X。"""
    sm = __import__("shepherd.tools.send_message", fromlist=["x"])
    adapter = await _feed(
        monkeypatch,
        [
            _frame(
                1, "query", conv=CV_X, legacy=CONV_Y, unified=CV_X,
                origin=f"flute:{PEER}",
            )
        ],
    )

    # 状态机键：全部落在 legacy conv-Y 下
    assert adapter._conversation_by_target[PEER] == CONV_Y
    assert sm._conversation_by_target[PEER] == CONV_Y
    assert sm._inbound_type_by_conv[(PEER, CONV_Y)] == "query"
    assert (PEER, CONV_Y) in sm._pending_query_reply_by_conv
    assert adapter._origin_by_conv[(PEER, CONV_Y)] == f"flute:{PEER}"
    assert (PEER, CV_X) not in sm._inbound_type_by_conv, "统一号不得写进状态机索引"

    # 进度 / 已读：仍是统一会话号 cv_X
    assert adapter._unified_conv_by_target[PEER] == CV_X
    assert adapter._progress_conversation_id(PEER, "") == CV_X

    # 出站 closure（自动继承 query → answer）：conversation_id 必须是 conv-Y
    captured: list[dict] = []
    monkeypatch.setattr(
        fa.aiohttp,
        "ClientSession",
        lambda *a, **kw: _FakeSession(captured, _FakeResp()),
    )
    await adapter.send_message(PEER, "答复正文")

    body = captured[-1]["body"]
    assert body["msg_type"] == "answer", f"query 回包应继承为 answer：{body}"
    assert body["conversation_id"] == CONV_Y, (
        f"外发 closure 带了统一号 / 别的键：{body.get('conversation_id')!r}"
    )


async def test_legacy_frame_only_conversation_id_behaves_as_before(monkeypatch):
    """旧帧（只有 conversation_id）⇒ 状态表 / 出站行为逐字不变。"""
    sm = __import__("shepherd.tools.send_message", fromlist=["x"])
    adapter = await _feed(monkeypatch, [_frame(2, "query", conv=CONV_Z)])

    assert adapter._conversation_by_target[PEER] == CONV_Z
    assert sm._inbound_type_by_conv[(PEER, CONV_Z)] == "query"
    assert adapter._unified_conv_by_target == {}, "没有 unified_conv_id 就不该记进度表"
    # 旧帧只有状态机号：进度兜底到旧表（原行为）
    assert adapter._progress_conversation_id(PEER, "") == CONV_Z

    captured: list[dict] = []
    monkeypatch.setattr(
        fa.aiohttp,
        "ClientSession",
        lambda *a, **kw: _FakeSession(captured, _FakeResp()),
    )
    await adapter.send_message(PEER, "答复正文")

    body = captured[-1]["body"]
    assert body["msg_type"] == "answer"
    assert body["conversation_id"] == CONV_Z


# ── ③ run_feishu 回合归属 + 收尾写出 ────────────────────────────────────


def _load_run_feishu_flute_handlers():
    """AST 提取 run_feishu 的真函数体（模块顶层会真起 WS 连接，不能 import）。"""
    tree = ast.parse(open(RUN_FEISHU, encoding="utf-8").read())
    wanted = {
        "_finalize_flute_round",
        "_on_flute_message",
        "_flute_reply_disposition",
        "_flute_origin_is_agent",
    }
    nodes = [
        n
        for n in ast.walk(tree)
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name in wanted
    ]
    assert len(nodes) == 4, "run_feishu 里少了牧笛处理函数"

    declarations: list[dict] = []
    delivered: list[dict] = []

    ns: dict = {
        "time": __import__("time"),
        "json": json,
        "PlatformUser": PlatformUser,
        "KIND_RESPONSE": "response",
        "_profile_config": {"runtime": {"gateway_timeout": 300}},
        "_last_activity": 0.0,
        "flute_closure": fc,
        "note_turn_origin": note_turn_origin,
        "clear_turn_origin": clear_turn_origin,
        "origin_is_agent": origin_is_agent,
    }

    class _Gateway:
        async def process(self, raw):
            return []  # pragma: no cover - 由 _run_async 替身关掉

    def _run_async(coro, **kwargs):
        coro.close()
        # 模拟 agent 在回合内声明一条收尾（真工具腿调的是同一个 declare_closure）
        declarations.append(
            fc.declare_closure(target=PEER, closure_type="deliver", body="交付正文")
        )
        return []

    async def _deliver_out_async(target, body, **kwargs):
        delivered.append({"target": target, "body": body, **kwargs})
        return []

    ns.update(
        gateway=_Gateway(),
        _run_async=_run_async,
        _deliver_out_async=_deliver_out_async,
        flute_adapter=object(),
    )
    exec(compile(ast.Module(body=nodes, type_ignores=[]), "<rf:flute>", "exec"), ns)
    return ns, declarations, delivered


def test_run_feishu_round_and_finalize_use_legacy_conversation_id():
    """⭐ 双字段帧：begin_round / 收尾声明 / 外发 platform_payload 都是 conv-Y。"""
    ns, declarations, delivered = _load_run_feishu_flute_handlers()
    payload = {
        "id": 3,
        "sender": PEER,
        "channel_id": f"dm:{AGENT}:{PEER}",
        "content": "请求",
        "type": "request",
        "msg_type": "request",
        "conversation_id": CV_X,
        "unified_conv_id": CV_X,
        "legacy_conversation_id": CONV_Y,
        "origin": f"flute:{PEER}",
    }
    inbound = SimpleNamespace(
        user_id=PEER,
        chat_id=f"dm:{AGENT}:{PEER}",
        content="请求",
        message_id="flute-3",
        timestamp=1700000000.0,
        raw_payload=payload,
    )

    asyncio.run(ns["_on_flute_message"](inbound))

    assert declarations, "回合内没有登记声明（替身没跑到？）"
    assert declarations[0]["conversation_id"] == CONV_Y, (
        f"begin_round 用了统一号 / 丢掉了 legacy：{declarations[0]['conversation_id']!r}"
    )
    assert delivered, "收尾声明没有被写出"
    closure_payload = delivered[-1]["platform_payload"]
    assert closure_payload["conversation_id"] == CONV_Y, (
        f"外发 closure 带的是 {closure_payload['conversation_id']!r}，不是 legacy conv-Y"
    )
    assert closure_payload["msg_type"] == "deliver"


def test_run_feishu_legacy_frame_keeps_conversation_id():
    """旧帧（只有 conversation_id）⇒ 回合归属 / 收尾行为与改前一致。"""
    ns, declarations, delivered = _load_run_feishu_flute_handlers()
    payload = {
        "id": 4,
        "sender": PEER,
        "channel_id": f"dm:{AGENT}:{PEER}",
        "content": "请求",
        "type": "request",
        "msg_type": "request",
        "conversation_id": CONV_Z,
        "origin": f"flute:{PEER}",
    }
    inbound = SimpleNamespace(
        user_id=PEER,
        chat_id=f"dm:{AGENT}:{PEER}",
        content="请求",
        message_id="flute-4",
        timestamp=1700000000.0,
        raw_payload=payload,
    )

    asyncio.run(ns["_on_flute_message"](inbound))

    assert declarations[0]["conversation_id"] == CONV_Z
    assert delivered[-1]["platform_payload"]["conversation_id"] == CONV_Z


# ── ④ gateway/core 的 `_flute_conv_id`（Story 绑定 / 熔断 / 唤醒锚点）─────


def test_core_flute_conv_id_prefers_legacy():
    dual = {"conversation_id": CV_X, "legacy_conversation_id": CONV_Y}
    msg = SimpleNamespace(raw_payload={"_flute_original": dual})
    assert gw_core._flute_conv_id(msg) == CONV_Y

    legacy = {"conversation_id": CONV_Z}
    msg2 = SimpleNamespace(raw_payload={"_flute_original": legacy})
    assert gw_core._flute_conv_id(msg2) == CONV_Z

    # 载荷里直接带（无 `_flute_original` 包裹）也要认 legacy
    msg3 = SimpleNamespace(raw_payload=dict(dual))
    assert gw_core._flute_conv_id(msg3) == CONV_Y
