"""工具进度 = **过程面**：走事件账本，不当消息发（照 Hermes 侧同一套做法）。

设计真源：`Obsidian/🎨 设计部/笛对齐飞书-换行与工具过程可见-设计方案.md` §3.2 / §3.3；
服务端已上线 `agent_progress` + `POST /api/v1/conversations/{id}/progress`（只写
`events.db`，除上报方外没有真人 ⇒ 204）。

本文件钉四件事（逐条对应卡片验收）：

  ① **投递层路由** —— `kind=tool_progress` + 适配器声明了 `report_tool_progress`
     ⇒ 交出去，`send_message` **一次都不调**（不产生消息 / 不推 seq / 不封工具组）；
     适配器没声明 ⇒ 旧行为逐字不变（别的平台不受影响）
  ② **适配器上报** —— 归一化成 `{tool,state,summary,turn_id}` 后 POST；未知会话
     ⇒ `False` 且**不发请求**；`204`（A2A 门禁）⇒ 当成功、不重试；空行 ⇒ `False`
  ③ **失败静默** —— reporter 抛异常 ⇒ 不阻塞、不外抛、不回落成消息
  ④ **会话号形状** —— `cv_`（服务端统一模型）与 `conv-`（历史）都认

出站 HTTP 全部桩掉（不碰真服务端）。
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import shepherd.flute_target as ft  # noqa: E402
import shepherd.plugins.platforms.flute.adapter as fa  # noqa: E402
from shepherd.gateway.adapter_base import SendResult  # noqa: E402
from shepherd.gateway.delivery import (  # noqa: E402
    KIND_FRAMEWORK_EVENT,
    KIND_RESPONSE,
    KIND_TOOL_PROGRESS,
    DeliveryEngine,
)
from shepherd.plugins.platforms.flute.adapter import FluteAdapter  # noqa: E402

AGENT = "6E8JKKJNKTR8EC3N"     # v5.0 身份：agent 也是 uid（无冒号）
HUMAN = "K8PMERMPYZXYYW9S"
CHAT = f"dm:{AGENT}:{HUMAN}"
CV = "cv_01M7Y8FMDN5T07MHGBV398WCGT"


# ══════════════════════════════════════════════════════════════════════
# ① 投递层路由（DeliveryEngine）
# ══════════════════════════════════════════════════════════════════════


class _Recorder:
    """出站替身：只记「有没有被调用」，不发任何东西。"""

    def __init__(self, *, reporter=None):
        self.sent: list[tuple] = []
        self.reported: list[tuple] = []
        self._reporter = reporter

    async def send_message(self, target, content, msg_type=None, **kw):  # noqa: ANN001
        self.sent.append((target, content, msg_type))
        return SendResult(success=True, message_id="m-stub")

    # 只有显式给了 reporter 才**声明**这个过程通道（否则就是「没有该方法的适配器」）
    async def report_tool_progress(self, line, **kw):  # noqa: ANN001
        self.reported.append((line, kw))
        if self._reporter is not None:
            return await self._reporter(line, **kw)
        return True


class _Boom:
    async def send_message(self, *a, **kw):  # pragma: no cover - 不该被调到
        raise AssertionError("过程通道已声明，绝不能再走消息面")

    async def report_tool_progress(self, line, **kw):  # noqa: ANN001
        raise RuntimeError("reporter boom")


def test_tool_progress_goes_to_the_reporter_and_never_to_send_message():
    """⭐ 验收核心：有 reporter ⇒ `send_message` 未被调用、reporter 恰好一次。"""
    adapter = _Recorder()
    seen: list[tuple[str, str]] = []
    engine = DeliveryEngine(on_delivered=lambda k, t: seen.append((k, t)))

    results = asyncio.run(
        engine.deliver(adapter, CHAT, "🔧 terminal: ls -la", kind=KIND_TOOL_PROGRESS)
    )

    assert adapter.sent == [], "进度被当消息发了（会写 flute_messages / 推 seq）"
    assert len(adapter.reported) == 1, f"reporter 调用次数不对：{adapter.reported}"
    line, kw = adapter.reported[0]
    assert line == "🔧 terminal: ls -la"
    assert kw.get("chat_id") == CHAT, "收件目标没交给适配器（它没法解析会话号）"
    assert results == [], "过程面不该返回 SendResult（没发消息）"
    assert seen == [], "进度不该触发 on_delivered（那是「封工具组」的信号）"


class _PlainAdapter:
    """**没有** `report_tool_progress` 的适配器（别的平台 / 存量形态）。"""

    def __init__(self):
        self.sent: list[tuple] = []

    async def send_message(self, target, content, msg_type=None, **kw):  # noqa: ANN001
        self.sent.append((target, content, msg_type))
        return SendResult(success=True, message_id="m-stub")


def test_adapter_without_reporter_keeps_the_old_behaviour():
    """回归：没有 `report_tool_progress` 的适配器 ⇒ 旧行为（逐条发消息）不变。"""
    adapter = _PlainAdapter()
    assert not hasattr(adapter, "report_tool_progress")   # 前提：真的没声明

    results = asyncio.run(
        DeliveryEngine().deliver(adapter, CHAT, "⏳ 处理中…", kind=KIND_TOOL_PROGRESS)
    )

    assert len(adapter.sent) == 1, "没声明过程通道的适配器应当照旧走 send_message"
    assert results and results[0].success is True


def test_reporter_that_reports_failure_still_owns_the_lane():
    """上报返回 False（服务端没写）⇒ 静默跳过，**不回落到消息面**。"""

    async def _refuse(line, **kw):  # noqa: ANN001
        return False

    adapter = _Recorder(reporter=_refuse)
    results = asyncio.run(
        DeliveryEngine().deliver(adapter, CHAT, "🔧 terminal", kind=KIND_TOOL_PROGRESS)
    )

    assert results == []
    assert adapter.sent == [], "上报失败后回落成消息 ⇒ 过程漏进对话"


def test_other_kinds_are_untouched():
    """响应 / 框架事件：一个字节都不许变（reporter 不参与）。"""
    adapter = _Recorder()
    engine = DeliveryEngine()

    asyncio.run(engine.deliver(adapter, CHAT, "正文", kind=KIND_RESPONSE))
    asyncio.run(engine.deliver(adapter, CHAT, "# 标题", kind=KIND_FRAMEWORK_EVENT))

    assert [c[1] for c in adapter.sent] == ["正文", "# 标题"]
    assert adapter.reported == [], "非过程类消息误入过程通道"


def test_reporter_exception_never_blocks_and_never_leaks_into_the_message_lane():
    """reporter 抛异常 ⇒ 不外抛、不回落成消息（过程不得漏进对话）。"""
    results = asyncio.run(
        DeliveryEngine().deliver(_Boom(), CHAT, "🔧 terminal", kind=KIND_TOOL_PROGRESS)
    )
    assert results == []


def test_sync_reporter_is_supported():
    """适配器写成同步方法也能用（`inspect.isawaitable` 判定，不强制 async）。"""

    class _Sync:
        def __init__(self):
            self.seen: list[str] = []

        def report_tool_progress(self, line, **kw):  # noqa: ANN001
            self.seen.append(line)
            return True

        async def send_message(self, *a, **kw):  # pragma: no cover
            raise AssertionError("不该走消息面")

    adapter = _Sync()
    asyncio.run(
        DeliveryEngine().deliver(adapter, CHAT, "🔧 x: y", kind=KIND_TOOL_PROGRESS)
    )
    assert adapter.seen == ["🔧 x: y"]


# ══════════════════════════════════════════════════════════════════════
# ② 适配器上报（真 FluteAdapter，只桩 HTTP）
# ══════════════════════════════════════════════════════════════════════


class _Resp:
    def __init__(self, status: int):
        self.status = status

    async def json(self):
        return {"ok": True}

    async def text(self):
        return "{}"


class _Ctx:
    def __init__(self, resp: _Resp):
        self._resp = resp

    async def __aenter__(self):
        return self._resp

    async def __aexit__(self, *exc):
        return False


class _Session:
    """截下真请求（只看 URL / body / headers，不发出去）。"""

    def __init__(self, captured: list[dict], resp: _Resp):
        self._captured = captured
        self._resp = resp

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def post(self, url, json=None, headers=None, timeout=None):  # noqa: ANN001
        self._captured.append({"url": url, "body": json, "headers": headers})
        return _Ctx(self._resp)


@pytest.fixture
def make_adapter(monkeypatch):
    """造一个 FluteAdapter；HTTP 响应状态可指定（默认 200）。"""

    def _make(status: int = 200, *, conv: str = "", chat: str = "") -> tuple:
        captured: list[dict] = []
        monkeypatch.setattr(
            fa.aiohttp, "ClientSession",
            lambda *a, **kw: _Session(captured, _Resp(status)),
        )
        monkeypatch.setattr(fa, "bridge_to_feishu", lambda *a, **kw: None)
        inst = FluteAdapter(endpoint="http://flute.test", agent_id=AGENT)
        if conv:
            inst._unified_conv_by_target[chat or HUMAN] = conv
        return inst, captured

    return _make


def test_blank_line_is_skipped_without_a_request(make_adapter):
    adapter, captured = make_adapter(conv=CV)
    assert asyncio.run(adapter.report_tool_progress("   ")) is False
    assert captured == [], "空行不该发请求"


def test_unknown_conversation_returns_false_and_never_posts(make_adapter):
    """会话未知 ⇒ False 且**不发请求**（宁可没进度，也不猜一个会话）。"""
    adapter, captured = make_adapter()
    ok = asyncio.run(
        adapter.report_tool_progress("🔧 terminal: ls", chat_id="dm:nowhere:x")
    )
    assert ok is False
    assert captured == [], "会话未知却发了 POST"


def test_200_posts_a_normalized_progress_event(make_adapter):
    adapter, captured = make_adapter(conv=CV, chat=CHAT)
    ok = asyncio.run(
        adapter.report_tool_progress(
            '🔧 terminal: "ls -la"（×2）', chat_id=CHAT, turn_id="t-1"
        )
    )

    assert ok is True
    assert len(captured) == 1
    req = captured[0]
    assert req["url"] == (
        f"http://flute.test/api/v1/conversations/{CV}/progress"
    ), f"URL 不对（会话号没解析对）：{req['url']}"
    assert req["body"] == {
        "tool": "terminal",
        "state": "running",
        "summary": '"ls -la"',
        "turn_id": "t-1",
    }, f"上报体不是 {tool,state,summary,turn_id}：{req['body']}"


def test_204_is_success_and_is_not_retried(make_adapter):
    """A2A 门禁：204 = 会话里没有真人 ⇒ 当成功处理，不重试、不告警。"""
    adapter, captured = make_adapter(status=204, conv=CV, chat=CHAT)
    ok = asyncio.run(
        adapter.report_tool_progress("🔧 terminal", chat_id=CHAT)
    )
    assert ok is True
    assert len(captured) == 1, f"204 被重试了：{len(captured)} 次请求"


def test_non_2xx_returns_false(make_adapter):
    adapter, captured = make_adapter(status=403, conv=CV, chat=CHAT)
    assert asyncio.run(adapter.report_tool_progress("🔧 terminal", chat_id=CHAT)) is False
    assert len(captured) == 1


def test_explicit_tool_name_wins_over_the_parsed_one(make_adapter):
    adapter, captured = make_adapter(conv=CV, chat=CHAT)
    asyncio.run(
        adapter.report_tool_progress(
            "🔧 terminal: ls -la", chat_id=CHAT, tool="execute_code", state="ok"
        )
    )
    body = captured[0]["body"]
    assert body["tool"] == "execute_code"
    assert body["state"] == "ok"
    assert body["summary"] == 'terminal: ls -la' or body["summary"] == "ls -la"


def test_illegal_state_is_not_forwarded(make_adapter):
    """服务端只认 running/ok/error —— 别的词会被 400 掉，别灌进去。"""
    adapter, captured = make_adapter(conv=CV, chat=CHAT)
    asyncio.run(
        adapter.report_tool_progress("🔧 x", chat_id=CHAT, state="completed")
    )
    assert captured[0]["body"]["state"] == "running"


def test_thread_id_that_looks_like_a_conversation_wins():
    """网关带来的会话号（形状认得出）最准 —— 不必查表。"""
    captured: list[dict] = []

    class _A(FluteAdapter):
        def __init__(self):
            super().__init__(endpoint="http://flute.test", agent_id=AGENT)

    adapter = _A()
    assert adapter._progress_conversation_id("dm:a:b", CV) == CV
    assert adapter._progress_conversation_id("dm:a:b", "not-a-conv") == ""
    assert captured == []


# ══════════════════════════════════════════════════════════════════════
# ③ 会话号形状：`cv_` 与 `conv-` 都认（只认一种 ⇒ 会话维度静默失效）
# ══════════════════════════════════════════════════════════════════════


def test_both_conversation_id_shapes_are_recognized():
    assert ft.looks_like_conversation_id(CV) is True, "服务端统一会话号（cv_ + ULID）不认"
    assert ft.looks_like_conversation_id("conv-deadbeef00000000") is True
    assert ft.looks_like_conversation_id("2:thread") is False
    assert ft.looks_like_conversation_id(None) is False


# ══════════════════════════════════════════════════════════════════════
# ④ 入站腿：统一会话号被记下来（进度才有归属）
# ══════════════════════════════════════════════════════════════════════


class _FakeWS:
    def __init__(self, frames):
        self._frames = list(frames)
        self.sent: list[str] = []

    def __aiter__(self):
        return self

    async def __anext__(self):
        if not self._frames:
            raise StopAsyncIteration
        return self._frames.pop(0)

    async def send(self, raw):  # 回执（receipt）会走这里 —— 收下即可
        self.sent.append(raw)


class _FakeConnect:
    def __init__(self, ws):
        self._ws = ws

    def __call__(self, *a, **kw):
        return self

    async def __aenter__(self):
        return self._ws

    async def __aexit__(self, *exc):
        return False


def _human_frame(*, conv: str = CV, sender: str = HUMAN, seq: int = 1) -> str:
    """人 → 智能体的入站帧（与真服务端下发的形状同形：两套会话号并列）。"""
    return json.dumps({
        "id": 1,
        "sender": sender,
        "channel_id": f"dm:{AGENT}:{sender}",
        "content": "帮我看看这个",
        "type": "chat",
        "msg_type": "chat",
        "conversation_id": "",              # 人发的 chat 没有状态机会话号
        "unified_conv_id": conv,            # 只有统一会话号
        "seq": seq,
        "dm": True,
    })


def test_inbound_records_the_unified_conversation_and_progress_uses_it(monkeypatch):
    captured: list[dict] = []
    monkeypatch.setattr(
        fa.aiohttp, "ClientSession",
        lambda *a, **kw: _Session(captured, _Resp(200)),
    )
    monkeypatch.setattr(fa, "bridge_to_feishu", lambda *a, **kw: None)
    ws = _FakeWS([_human_frame()])
    monkeypatch.setattr(fa, "_ws_lib", type("L", (), {"connect": _FakeConnect(ws)}))

    adapter = FluteAdapter(endpoint="http://flute.test", agent_id=AGENT)
    adapter._running = True

    async def _collect(_m):
        return None

    adapter.on_message(_collect)
    asyncio.run(adapter._connect_ws())

    assert adapter._unified_conv_by_target.get(HUMAN) == CV, (
        "入站没把统一会话号记下来（进度会永远报不出去）"
    )
    ok = asyncio.run(adapter.report_tool_progress("🔧 terminal: ls", chat_id=CHAT))
    assert ok is True
    assert captured and captured[0]["url"].endswith(f"/{CV}/progress")
