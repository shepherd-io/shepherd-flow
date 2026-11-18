"""牧笛**投递归属**（本仓框架侧）· Flute delivery ownership — framework side.

设计：``docs/design/flute-adapter.md``（§3.1 收尾单一写者 / §3.2 声明制 /
§3.3 禁直发闭合型 / §3.4 幂等键 / §3.5 提问-作答 · **异步待答形态**）。
协议真源：牧笛仓库 ``docs/protocol.md`` §七·六「投递归属」+ ``docs/delivery-reliability.md`` F8。

本文件钉五件事（逐条对应卡片验收）：

  ① **单一写者** —— 同回合每会话**恰好一条**出站（声明）；再调一次不产生第二条
  ② **声明制** —— 有 / 无 / 多次三种情形；无声明 ⇒ **不出站** 且留在未闭合可见面
  ③ **禁直发闭合型** —— `deliver`/`done`/`answer` 经工具直发 ⇒ 本地拒绝（有码有理由有姿势）
  ④ **幂等键** —— 同 `msg_id` 重投：键**跨重试稳定**（不是每次新生成）
  ⑤ **待答可见** —— `feedback` 发出 ⇒ 标「待答」；对端 `reply` 到达 ⇒ 解除
  （⑥ 可见面注入见本文件末；⑦ 见文件末「声明的有效范围」）

出站 HTTP / 飞书桥接**全部桩掉**（worker 环境里真桥接会去调飞书 —— 刷屏）。
"""

from __future__ import annotations

import contextvars
import importlib
import json
import sys
import threading
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import shepherd.plugins.platforms.flute.adapter as fa  # noqa: E402
from shepherd import flute_closure as fc  # noqa: E402
from shepherd.gateway.delivery import DeliveryEngine  # noqa: E402
from shepherd.gateway.adapter_base import SendResult  # noqa: E402
from shepherd.plugins.platforms.flute.adapter import FluteAdapter  # noqa: E402

# ⚠️ 必须走 importlib：``shepherd.tools.__init__`` 把 ``send_message`` 这个名字
# 绑定到了**工具注册项**，属性不是模块。
sm = importlib.import_module("shepherd.tools.send_message")
dc = importlib.import_module("shepherd.tools.declare_closure")

AGENT = "shepherd:muyangren"
PEER = "shepherd:peer-a"
PEER_B = "shepherd:peer-b"


# ══════════════════════════════════════════════════════════════════════
# 桩 · Stubs（出站 HTTP 与桥接都不许碰真的）
# ══════════════════════════════════════════════════════════════════════


class _FakeResp:
    def __init__(self, payload: dict | None = None):
        self.status = 200
        self._payload = payload if payload is not None else {"id": "m-stub"}

    async def json(self):
        return self._payload

    async def text(self):
        return json.dumps(self._payload, ensure_ascii=False)


class _FakeCtx:
    def __init__(self, resp: _FakeResp):
        self._resp = resp

    async def __aenter__(self):
        return self._resp

    async def __aexit__(self, *exc):
        return False


class _FakeSession:
    """出站桩：截下**真信封**（只观察 body，不发真消息）。"""

    def __init__(self, captured: list[dict], resp: _FakeResp):
        self._captured = captured
        self._resp = resp

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def post(self, url, json=None, timeout=None, headers=None):  # noqa: ANN001
        self._captured.append({"url": url, "body": json, "headers": headers})
        return _FakeCtx(self._resp)


@pytest.fixture(autouse=True)
def _clean_state():
    """本模块的状态是**进程级**的 ⇒ 逐条用例清干净（不串味）。"""
    fc.reset_state()
    yield
    fc.reset_state()


@pytest.fixture
def adapter(monkeypatch):
    captured: list[dict] = []
    monkeypatch.setattr(
        fa.aiohttp, "ClientSession", lambda *a, **kw: _FakeSession(captured, _FakeResp())
    )
    monkeypatch.setattr(fa, "bridge_to_feishu", lambda *a, **kw: None)  # 绝不刷屏
    inst = FluteAdapter(endpoint="http://flute.test", agent_id=AGENT)
    inst.captured = captured  # type: ignore[attr-defined]
    return inst


# ══════════════════════════════════════════════════════════════════════
# ① 声明制 · Declarations（有 / 无 / 多次）
# ══════════════════════════════════════════════════════════════════════


def test_last_declaration_wins():
    """多次声明 ⇒ **最后一次为准**（同一目标在声明表里只留一条）。"""
    fc.declare_closure(target=PEER, closure_type="deliver", body="一稿", conversation_id="c1")
    later = fc.declare_closure(
        target=PEER, closure_type="deliver", body="终稿", conversation_id="c1"
    )
    pending = fc.pending_declarations()
    assert len(pending) == 1, "同一目标出现了多条声明 ⇒ 回合末可能写出第二条"
    assert pending[0]["body"] == "终稿"
    assert later["declarations"] == 2, "覆盖次数没有被记下来（模型看不到「以最后一次为准」）"


def test_done_is_an_alias_of_deliver():
    """`done` 是 `deliver` 的 deprecated 别名 ⇒ 声明按 `deliver` 归一。"""
    rec = fc.declare_closure(target=PEER, closure_type="done", body="交付")
    assert rec["closure_type"] == "deliver"


@pytest.mark.parametrize("closure_type", ["chat", "task", "request", "query", "feedback", "reply"])
def test_action_types_are_not_declarable(closure_type):
    """**动作**类型不是收尾 ⇒ 声明被拒（不许猜、不许灰成某个收尾）。"""
    with pytest.raises(ValueError):
        fc.declare_closure(target=PEER, closure_type=closure_type, body="x")


@pytest.mark.parametrize("bad", [{"target": "", "body": "x"}, {"target": PEER, "body": "  "}])
def test_declaration_needs_a_target_and_a_body(bad):
    """目标 / 正文缺一不可（缺 ⇒ 报错，不静默忽略）。"""
    with pytest.raises(ValueError):
        fc.declare_closure(closure_type="deliver", **bad)


async def test_the_tool_records_the_declaration_and_tells_the_model_the_posture():
    """工具层：声明 ⇒ 记录 + 把「回合边界写一次 / 不声明就不写」还给模型。"""
    out = await dc._handler(target="flute:" + PEER, closure_type="deliver", body="交付正文")
    assert out.startswith("✅")
    assert "回合边界写出一次" in out
    assert "msg_id=" in out, "回话里必须点名幂等键（可对账）"
    pending = fc.pending_declarations()
    assert [r["target"] for r in pending] == [PEER], "`flute:` 前缀没有被剥掉"


async def test_the_tool_refuses_an_action_type_with_the_correct_posture():
    """工具层：动作类型（task 等）**不是**收尾 ⇒ 拒绝，并指出它们该走 send_message。"""
    out = await dc._handler(target=PEER, closure_type="task", body="干个活")
    assert out.startswith("❌")
    assert "send_message" in out
    assert fc.pending_declarations() == []


# ══════════════════════════════════════════════════════════════════════
# ② 收尾单一写者 · The single writer
# ══════════════════════════════════════════════════════════════════════


async def test_single_writer_emits_exactly_one_per_target():
    """同回合每目标**恰好一条**出站；再写一次不产生第二条（同回合不双写）。"""
    sent: list[dict] = []

    async def deliver(record):
        sent.append(record)
        return SendResult(success=True, message_id="m-1")

    fc.begin_round()
    fc.declare_closure(target=PEER, closure_type="deliver", body="一稿", conversation_id="c1")
    fc.declare_closure(target=PEER, closure_type="deliver", body="终稿", conversation_id="c1")
    fc.declare_closure(target=PEER_B, closure_type="answer", body="答复", conversation_id="c2")

    outcomes = await fc.write_declared_closures(deliver)
    assert [o["target"] for o in outcomes] == [PEER, PEER_B], "每目标一条（顺序按登记）"
    assert [r["body"] for r in sent] == ["终稿", "答复"], "写的不是最后一次声明"
    assert await fc.write_declared_closures(deliver) == [], "声明被写了两次（双写）"


async def test_no_declaration_writes_nothing_and_stays_visible():
    """无声明 ⇒ **不出站**，且该会话留在**未闭合可见面**（可查 ＋ 注入下一轮）。"""
    sent: list[dict] = []

    async def deliver(record):  # pragma: no cover - 不该被调用
        sent.append(record)
        return SendResult(success=True)

    fc.begin_round()
    fc.note_open(PEER, conversation_id="c1")  # 对端 task 进来 = 本轮欠一条收尾
    outcomes = await fc.write_declared_closures(deliver)
    report = fc.finalize_round()

    assert outcomes == [] and sent == [], "没有声明却出站了（不许推断、不许兜底）"
    assert report["unclosed"] == [PEER]
    assert [r["target"] for r in fc.unclosed_sessions()] == [PEER]
    assert PEER in fc.surface_notice(), "未闭合会话没有出现在注入行里（不可见 = 静默丢失）"


async def test_a_failed_delivery_is_not_a_written_closure():
    """失败即失败：投递没成功 ⇒ 不算写出（会话仍未闭合），重投同键仍然安全。"""
    keys: list[str] = []

    async def deliver(record):
        keys.append(record["msg_id"])
        return SendResult(success=False, error="HTTP 503: downstream busy")

    fc.begin_round()
    fc.note_open(PEER, conversation_id="c1")
    record = fc.declare_closure(
        target=PEER, closure_type="deliver", body="交付", conversation_id="c1"
    )
    outcomes = await fc.write_declared_closures(deliver)
    fc.finalize_round()

    assert outcomes[0]["ok"] is False and outcomes[0]["error"].startswith("HTTP 503")
    assert [r["target"] for r in fc.unclosed_sessions()] == [PEER], "失败被当成了已闭合"

    # 重投：**重新声明**同一份交付 ⇒ 同一把键（跨重试稳定），服务端据此只处理一次
    fc.begin_round()
    fc.note_open(PEER, conversation_id="c1")
    again = fc.declare_closure(
        target=PEER, closure_type="deliver", body="交付", conversation_id="c1"
    )
    assert again["msg_id"] == record["msg_id"], "重投生成了新键 ⇒ 服务端会造出第二条"
    assert keys == [record["msg_id"]]


async def test_a_delivery_exception_is_contained_per_target():
    """单条投递炸了不拖累其余目标（收尾是逐条独立的事实）。"""
    async def deliver(record):
        if record["target"] == PEER:
            raise RuntimeError("boom")
        return SendResult(success=True, message_id="m-2")

    fc.begin_round()
    fc.declare_closure(target=PEER, closure_type="deliver", body="甲")
    fc.declare_closure(target=PEER_B, closure_type="deliver", body="乙")
    outcomes = await fc.write_declared_closures(deliver)

    assert [(o["target"], o["ok"]) for o in outcomes] == [(PEER, False), (PEER_B, True)]
    assert "boom" in outcomes[0]["error"]


def test_begin_round_drops_the_previous_rounds_declarations():
    """回合开始清掉**回合级**状态：上一轮崩在半路留下的声明不得被本轮当成自己的。"""
    fc.declare_closure(target=PEER, closure_type="deliver", body="上一轮的")
    fc.begin_round()
    assert fc.pending_declarations() == []


# ══════════════════════════════════════════════════════════════════════
# ③ 幂等键 · Idempotency key（跨重试稳定）
# ══════════════════════════════════════════════════════════════════════


def test_stable_msg_id_is_content_addressed():
    """键由 `会话 ＋ 类型 ＋ 正文` 派生：同事实 ⇒ 同键；任一不同 ⇒ 不同键。"""
    base = fc.stable_msg_id("c1", "deliver", "交付")
    assert base == fc.stable_msg_id("c1", "deliver", "交付"), "同一份交付两次算出了不同的键"
    assert base != fc.stable_msg_id("c2", "deliver", "交付")
    assert base != fc.stable_msg_id("c1", "answer", "交付")
    assert base != fc.stable_msg_id("c1", "deliver", "交付（改）")


def test_declaration_carries_the_stable_key_and_the_active_conversation():
    """声明里带活跃会话（真源 = 工具侧会话表）与派生键 —— 框架只需照抄。"""
    sm._conversation_by_target[PEER] = "conv-inbound-1"
    try:
        rec = fc.declare_closure(target=PEER, closure_type="deliver", body="交付")
    finally:
        sm._conversation_by_target.pop(PEER, None)
    assert rec["conversation_id"] == "conv-inbound-1"
    assert rec["msg_id"] == fc.stable_msg_id("conv-inbound-1", "deliver", "交付")


# ══════════════════════════════════════════════════════════════════════
# ③′ 禁直发闭合型 · Closure types cannot be direct-sent (tool layer)
# ══════════════════════════════════════════════════════════════════════


@pytest.mark.parametrize("closure_type", ["deliver", "done", "answer"])
async def test_direct_sending_a_closure_type_is_refused_locally(monkeypatch, closure_type):
    """对**任何**会话直发闭合型 ⇒ 本地拒绝（有码、有理由、有正确姿势），一个字都不发。"""
    sent: list = []
    monkeypatch.setattr(sm.urllib.request, "urlopen", lambda *a, **kw: sent.append(1))
    sm._conversation_by_target[PEER] = "conv-1"

    out = await sm._send_flute(PEER, "交付正文", closure_type, "")
    assert out.startswith("❌"), f"{closure_type} 直发没有被拒绝：{out}"
    assert "declare_closure" in out, "拒绝必须给出正确姿势（改用声明）"
    assert sent == [], "拒绝路径发出去了东西"


async def test_a_query_reply_is_also_routed_to_the_declaration(monkeypatch):
    """旧路 `query → answer`（对端提问、本方作答）同样被拒 ⇒ 收尾一律走声明。

    判据取真源 ``flute_closure.DIRECT_SEND_TYPES``：这条旧路产出的正是**收尾**，
    它不该因为「是框架自己改的道」而绕过闸。
    """
    sent: list = []
    monkeypatch.setattr(sm.urllib.request, "urlopen", lambda *a, **kw: sent.append(1))
    sm._pending_query_reply.add(PEER)
    try:
        out = await sm._send_flute(PEER, "答复", "query", "story-x")
        marked_after_refusal = PEER in sm._pending_query_reply
    finally:
        sm._pending_query_reply.discard(PEER)
    assert out.startswith("❌") and 'closure_type="answer"' in out
    assert sent == []
    assert marked_after_refusal, "拒绝时把「欠答案」标记清掉了（F5）"


async def test_the_query_mark_is_cleared_only_when_the_closure_is_really_written():
    """F5（卡片 t_xxxxxxxx）：标记由「**真的写出**」清除 —— 与声明制挂钩。

    ``query → answer`` 被拒 ⇒ 标记仍在（上一条用例）；收尾声明经框架写出**成功**
    ⇒ 标记随之消失。改前是「转换即清」，与「真写出」无关。
    """
    sm._pending_query_reply.add(PEER)
    try:
        fc.begin_round()
        fc.declare_closure(
            target=PEER, closure_type="answer", body="答复正文", conversation_id="conv-1"
        )
        assert PEER in sm._pending_query_reply, "声明（未写出）时就把标记清了"

        async def deliver(record):  # noqa: ANN001 - 受控出口，只报成功
            return SendResult(success=True, message_id=record["msg_id"])

        outcomes = await fc.write_declared_closures(deliver)
        assert outcomes and outcomes[0]["ok"], outcomes
        assert PEER not in sm._pending_query_reply, "收尾写出成功却仍挂着「欠答案」"
    finally:
        sm._pending_query_reply.discard(PEER)
        fc.reset_state()


async def test_a_failed_closure_write_keeps_the_query_mark():
    """F5 对偶：写出**失败** ⇒ 标记**不**清除（没写出去就还是欠着）。"""
    sm._pending_query_reply.add(PEER)
    try:
        fc.begin_round()
        fc.declare_closure(
            target=PEER, closure_type="answer", body="答复正文", conversation_id="conv-1"
        )

        async def deliver(record):  # noqa: ANN001
            return SendResult(success=False, error="boom")

        outcomes = await fc.write_declared_closures(deliver)
        assert outcomes and not outcomes[0]["ok"]
        assert PEER in sm._pending_query_reply, "写出失败却把标记清了"
    finally:
        sm._pending_query_reply.discard(PEER)
        fc.reset_state()


@pytest.mark.parametrize("action_type", ["chat", "task", "request", "query", "feedback", "reply"])
async def test_action_types_are_still_direct_sendable(monkeypatch, action_type):
    """动作类型（开新会话 / 提问 / 通知）仍可直发 —— 闸只拦收尾，不是「一律禁发」。"""
    sent: list[dict] = []

    class _Resp:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self):
            return b'{"message_id": "m-1"}'

    def _urlopen(req, timeout=None):  # noqa: ANN001
        sent.append(json.loads(req.data.decode("utf-8")))
        return _Resp()

    monkeypatch.setattr(sm.urllib.request, "urlopen", _urlopen)
    monkeypatch.setattr(sm, "bridge_to_feishu", lambda *a, **kw: None)
    monkeypatch.setattr(sm, "_authority_refusal", lambda *a, **kw: "")
    monkeypatch.setattr(sm, "_a2a_intermediate_refusal", lambda *a, **kw: "")
    sm._conversation_by_target[PEER] = "conv-1"

    out = await sm._send_flute(PEER, "正文", action_type, "story-1")
    assert "牧笛消息已发送" in out, f"{action_type} 被误拦：{out}"
    assert sent and sent[-1]["msg_id"], "出站没有带幂等键（协议侧要求必带）"


async def test_the_same_direct_send_reuses_the_same_key(monkeypatch):
    """同一份直发重发 ⇒ **同一把键**（重投幂等：服务端只处理一次）。"""
    sent: list[dict] = []

    class _Resp:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self):
            return b'{"message_id": "m-1"}'

    def _urlopen(req, timeout=None):  # noqa: ANN001
        sent.append(json.loads(req.data.decode("utf-8")))
        return _Resp()

    monkeypatch.setattr(sm.urllib.request, "urlopen", _urlopen)
    monkeypatch.setattr(sm, "bridge_to_feishu", lambda *a, **kw: None)
    monkeypatch.setattr(sm, "_authority_refusal", lambda *a, **kw: "")
    monkeypatch.setattr(sm, "_a2a_intermediate_refusal", lambda *a, **kw: "")
    sm._conversation_by_target[PEER] = "conv-1"

    await sm._send_flute(PEER, "同一句话", "chat", "")
    await sm._send_flute(PEER, "同一句话", "chat", "")
    assert [b["msg_id"] for b in sent] == [sent[0]["msg_id"]] * 2
    assert sent[0]["msg_id"].startswith("msg-")


# ══════════════════════════════════════════════════════════════════════
# ④ 端到端（真引擎 + 真适配器）：协议事实透传
# ══════════════════════════════════════════════════════════════════════


async def test_the_engine_delivers_the_declared_protocol_facts(adapter):
    """声明的**类型 / 幂等键 / 会话**经交付引擎原样落到出站信封（不被推断改写）。"""
    engine = DeliveryEngine()
    fc.begin_round()
    fc.note_open(PEER, conversation_id="conv-1")
    record = fc.declare_closure(
        target=PEER, closure_type="deliver", body="交付正文", conversation_id="conv-1"
    )

    async def deliver(rec):
        return await engine.deliver(
            adapter, rec["target"], rec["body"],
            platform_payload={
                "msg_type": rec["closure_type"],
                "msg_id": rec["msg_id"],
                "conversation_id": rec["conversation_id"],
                "story_id": rec["story_id"],
            },
        )

    outcomes = await fc.write_declared_closures(deliver)
    report = fc.finalize_round()

    assert outcomes[0]["ok"], outcomes[0]["error"]
    body = adapter.captured[-1]["body"]  # type: ignore[attr-defined]
    assert body["msg_type"] == "deliver", "声明路径的类型被推断改写"
    assert body["msg_id"] == record["msg_id"]
    assert body["conversation_id"] == "conv-1"
    assert body["to"] == PEER
    assert report["unclosed"] == [], "写出成功却仍留在未闭合面"
    assert fc.pending_declarations() == []


async def test_an_adapter_without_the_payload_capability_still_gets_the_message():
    """能力回落：适配器**不认识** ``platform_payload`` ⇒ 不传（消息照发，绝不因形态丢）。"""
    from shepherd.gateway.adapter_base import PlatformAdapter

    class _Plain(PlatformAdapter):
        def __init__(self):
            self.sent: list = []

        async def verify_request(self, raw):  # pragma: no cover - 未用
            return True

        async def extract_message(self, raw):  # pragma: no cover - 未用
            raise NotImplementedError

        async def extract_user(self, raw):  # pragma: no cover - 未用
            raise NotImplementedError

        async def send_message(self, target, content, msg_type=None):
            self.sent.append((target, content, msg_type))
            return SendResult(success=True, message_id="m-plain")

        async def send_reaction(self, message_id, emoji):  # pragma: no cover - 未用
            return SendResult(success=False)

        def platform_name(self) -> str:
            return "plain"

    plain = _Plain()
    results = await DeliveryEngine().deliver(
        plain, "peer-x", "正文", platform_payload={"msg_type": "deliver", "msg_id": "m-1"}
    )
    assert any(r.success for r in results)
    assert plain.sent == [("peer-x", "正文", "deliver")]


# ══════════════════════════════════════════════════════════════════════
# ⑤ 提问-作答（异步待答形态）· feedback ⇄ reply
# ══════════════════════════════════════════════════════════════════════


def test_awaiting_is_visible_until_the_reply_arrives():
    """`feedback` 发出 ⇒ 标「待答」并可见；`reply` 到达 ⇒ 解除（下一回合继续）。"""
    fc.note_awaiting(PEER, conversation_id="conv-1")
    assert [r["target"] for r in fc.awaiting_sessions()] == [PEER]
    assert "待答=" + PEER in fc.surface_notice()

    assert fc.clear_awaiting(PEER) is True
    assert fc.awaiting_sessions() == []
    assert fc.clear_awaiting(PEER) is False, "重复解除不该报错（只留痕）"


async def test_a_direct_feedback_marks_the_session_as_awaiting(monkeypatch):
    """工具侧直发 `feedback`（提问原语发起）成功 ⇒ 会话进「待答」面。"""
    class _Resp:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self):
            return b'{"message_id": "m-1"}'

    monkeypatch.setattr(sm.urllib.request, "urlopen", lambda *a, **kw: _Resp())
    monkeypatch.setattr(sm, "bridge_to_feishu", lambda *a, **kw: None)
    monkeypatch.setattr(sm, "_authority_refusal", lambda *a, **kw: "")
    monkeypatch.setattr(sm, "_a2a_intermediate_refusal", lambda *a, **kw: "")
    sm._conversation_by_target[PEER] = "conv-1"

    await sm._send_flute(PEER, "这个字段的语义是什么？", "feedback", "story-1")
    assert [r["target"] for r in fc.awaiting_sessions()] == [PEER]
    assert PEER in fc.surface_notice()


async def test_an_inbound_reply_clears_the_awaiting_marker(monkeypatch):
    """入站 `reply` 到达（适配器真读帧路径）⇒ 待答被解除 —— 「下一回合继续」的一半。"""
    fc.note_awaiting(PEER, conversation_id="conv-1")

    frames = [json.dumps({
        "id": 9001,
        "sender": PEER,
        "channel_id": f"dm:{AGENT}:{PEER}",
        "content": "语义是 X",
        "type": "reply",
        "conversation_id": "conv-1",
        "dm": True,
    })]

    class _FakeWS:
        def __init__(self, items):
            self._items = list(items)

        def __aiter__(self):
            return self

        async def __anext__(self):
            if not self._items:
                raise StopAsyncIteration
            return self._items.pop(0)

        async def send(self, payload):  # pragma: no cover - 本用例不握手
            return None

    class _FakeConnect:
        def __init__(self, ws):
            self._ws = ws

        def __call__(self, *args, **kwargs):
            return self

        async def __aenter__(self):
            return self._ws

        async def __aexit__(self, *exc):
            return False

    inst = FluteAdapter(endpoint="http://flute.test", agent_id=AGENT)
    inst._running = True
    monkeypatch.setattr(fa, "bridge_to_feishu", lambda *a, **kw: None)
    monkeypatch.setattr(
        fa, "_ws_lib", type("L", (), {"connect": _FakeConnect(_FakeWS(frames))})
    )
    received: list = []

    async def _collect(m):
        received.append(m)

    inst.on_message(_collect)
    await inst._connect_ws()

    assert received, "reply 没有进上下文（进上下文与回话是两件事，reply 两者都要）"
    assert fc.awaiting_sessions() == [], "收到 reply 后仍挂在「待答」面"
    assert fc.surface_notice() == "", "可见面没有跟着事实回撤（会成为永久噪声）"


# ══════════════════════════════════════════════════════════════════════
# ⑥ 可见面注入（下一轮上下文）· Surface notice
# ══════════════════════════════════════════════════════════════════════


def test_the_surface_notice_is_empty_when_there_is_nothing_to_show():
    """无事 ⇒ **空串**（零 token 成本）—— 正常态不得每轮刷一行。"""
    assert fc.surface_notice() == ""


def test_the_notice_is_injected_once_per_change(adapter):
    """同一份可见面只注入一次；可见面一变 ⇒ 再注入一次（不刷屏，也不丢变化）。"""
    fc.note_awaiting(PEER, conversation_id="conv-1")
    first = adapter.closure_notice()
    assert PEER in first
    assert adapter.closure_notice() == "", "同一份可见面复读了"

    fc.note_awaiting(PEER_B, conversation_id="conv-2")
    second = adapter.closure_notice()
    assert PEER_B in second and PEER in second


async def test_extract_message_prepends_the_surface_notice(adapter):
    """入站解析时把可见面注入**正文之前**（模型读得到「还欠哪条收尾」）。"""
    fc.note_awaiting(PEER, conversation_id="conv-1")
    msg = await adapter.extract_message({
        "id": 1, "sender": PEER_B, "channel_id": "dm", "content": "正文",
        "type": "chat", "conversation_id": "conv-2",
    })
    assert msg.content.startswith("[flute-closure]")
    assert "正文" in msg.content


# ══════════════════════════════════════════════════════════════════════
# ⑦ 声明的有效范围 = 声明者所在回合
# ══════════════════════════════════════════════════════════════════════
# 病：收尾只有一个写者（**牧笛回合**的回合边界 `write_declared_closures`）。旧形态里
# **人类回合**里调的 `declare_closure` 照样登记成功（模型收到「✅ 已声明成功」），
# 而那个回合根本没有写者 ⇒ 下一个回合边界 `begin_round` 整套 `clear()` ⇒
# **静默失效**（无写出、无告警、无痕）。
#
# 口径：判据 = **本回合有没有收尾写者**（= 本回合是哪一类回合，**不是**透传 `origin`）。
#   牧笛回合 ⇒ 成立；人类 / 定时 / 执行体回合 ⇒ **本地拒** ＋ 正确姿势；
#   判不出（不经回合边界的调用）⇒ 照合同族条款 ``CA`` 的「判不出时不挡、但必须留痕」。


def test_a_declaration_in_a_flute_round_is_accepted(capsys):
    """① 牧笛回合（有写者）⇒ 声明成立，且**没有**任何「判不出」留痕。"""
    fc.begin_round(peer=PEER, conversation_id="conv-1")
    rec = fc.declare_closure(
        target=PEER, closure_type="deliver", body="交付", conversation_id="conv-1"
    )
    assert rec["closure_type"] == "deliver"
    assert fc.round_origin() == fc.ROUND_FLUTE
    assert "判不出回合类型" not in capsys.readouterr().out


def test_a_declaration_in_a_human_round_is_refused_locally():
    """② 人类回合（**没有写者**）⇒ 本地拒，且**一条都没有登记**。"""
    fc.begin_human_round()
    assert fc.round_origin() == fc.ROUND_HUMAN
    with pytest.raises(fc.RoundRefusal):
        fc.declare_closure(
            target=PEER, closure_type="deliver", body="不该被接受", conversation_id="conv-1"
        )
    assert fc.pending_declarations() == [], (
        "人类回合的声明被登记下来了 ⇒ 下一个回合边界会把它静默清掉（本卡的病灶）"
    )


async def test_the_tool_gives_the_human_round_posture_and_never_lies():
    """②′ 工具层：人类回合 ⇒ ❌ ＋ 正确姿势（不是「无事发生」，更不是 ✅）。"""
    fc.begin_human_round()
    out = await dc._handler(target=PEER, closure_type="deliver", body="交付")
    assert out.startswith("❌"), f"人类回合的声明被回成「已声明」：{out}"
    assert "牧笛回合" in out and "回合末文本" in out, out
    assert fc.pending_declarations() == []


async def test_the_tool_receipt_states_the_precondition_in_a_flute_round():
    """②″ 回执不得无条件说「框架会写」：牧笛回合里如实写明**本回合有写者**。"""
    fc.begin_round(peer=PEER, conversation_id="conv-1")
    out = await dc._handler(
        target=PEER, closure_type="deliver", body="交付", conversation_id="conv-1"
    )
    assert out.startswith("✅")
    assert "本回合是**牧笛回合**" in out, out
    assert "回合边界写出一次" in out, out


def test_a_dropped_declaration_leaves_a_warning_trace(capsys):
    """③ 跨回合：没写出的声明**不得静默消失** —— 回合边界清掉它时留一条警告级痕。

    场景 = 牧笛回合里声明了、但这一轮的写者没跑到（崩在半路 / 边界没到）。
    也钉住另一半：它**不得**被下一个回合当成自己的写出去（清掉就是清掉）。
    """
    fc.begin_round(peer=PEER, conversation_id="conv-1")
    fc.declare_closure(
        target=PEER, closure_type="deliver", body="这一条没能写出去", conversation_id="conv-1"
    )
    capsys.readouterr()                 # 只关心回合边界那一行
    fc.begin_round(peer=PEER_B, conversation_id="conv-2")   # 下一个回合边界

    out = capsys.readouterr().out
    assert "⚠️" in out and PEER in out and "没写出的" in out, (
        f"清掉没写出的声明时没有留痕（静默消失）：{out!r}"
    )
    assert fc.pending_declarations() == [], "上一轮没写出的声明被新回合当成自己的了"


def test_the_human_round_boundary_also_warns_before_dropping(capsys):
    """③′ 判不出上下文里登记的声明，被**人类回合边界**清掉时同样留痕（不静默）。"""
    fc.declare_closure(target=PEER, closure_type="deliver", body="判不出上下文里的")
    capsys.readouterr()
    fc.begin_human_round()

    out = capsys.readouterr().out
    assert "⚠️" in out and PEER in out, f"人类回合边界静默清掉了声明：{out!r}"
    assert fc.pending_declarations() == []


def test_the_round_kind_is_read_from_this_context_not_the_last_writer():
    """④ 归属校验：判据读**本上下文**，不是「最后一次写入的值」。

    真实形态：人类回合跑在 ``msg-worker`` 线程、牧笛回合跑在 ``flute-poll`` 线程
    ⇒ 同一进程内两条通道**可以并发**（各自 ``_run_async`` 起执行线程，互不等待）。
    回合类型若记在进程级全局，另一条通道会把它覆盖掉（张冠李戴）。
    """
    seen: dict = {}

    def _human_round_worker() -> None:
        fc.begin_human_round()
        seen["origin"] = fc.round_origin()
        try:
            fc.declare_closure(
                target=PEER, closure_type="deliver", body="人类回合的", conversation_id="c-h"
            )
            seen["refused"] = False
        except fc.RoundRefusal:
            seen["refused"] = True

    fc.begin_round(peer=PEER, conversation_id="c-f")     # 主线程 = 牧笛回合
    t = threading.Thread(target=_human_round_worker)
    t.start()
    t.join()

    assert seen == {"origin": fc.ROUND_HUMAN, "refused": True}, seen
    # 另一条通道**没有**翻掉主线程这一轮的类型 ⇒ 本轮的声明仍然成立
    assert fc.round_origin() == fc.ROUND_FLUTE
    assert fc.declare_closure(
        target=PEER, closure_type="deliver", body="牧笛的", conversation_id="c-f"
    )["closure_type"] == "deliver"


def test_begin_human_round_never_downgrades_a_flute_round():
    """④″ 回合边界只认一个信号源：牧笛回合里调「非牧笛回合开始」= 空操作。

    网关管线与执行内核都**无条件**调它（判据只有一份，调用方不各自判一遍）——
    这条性质是那两个调用点安全的前提：牧笛入站进管线时不能被降级成「人类回合」
    （否则本轮的声明被误拒、未闭合面也跟着错）。
    """
    fc.begin_round(peer=PEER, conversation_id="conv-1")
    fc.declare_closure(
        target=PEER, closure_type="deliver", body="交付", conversation_id="conv-1"
    )
    fc.begin_human_round()
    assert fc.round_origin() == fc.ROUND_FLUTE, "牧笛回合被降级成人类回合了"
    assert len(fc.pending_declarations()) == 1, "牧笛回合的声明状态被清掉了"


def test_the_round_kind_survives_the_cross_thread_handoff():
    """④′ 归属随上下文交接（``_run_async`` 的 ``copy_context()``）。

    执行线程读到的是**本回合**的值：牧笛回合的上下文交到执行线程仍判「有写者」，
    人类回合的上下文交过去仍判「没有写者」—— 两条都不串号。
    """
    def _worker(ctx: contextvars.Context) -> dict:
        out: dict = {}
        out["origin"] = ctx.run(fc.round_origin)
        try:
            ctx.run(lambda: fc.declare_closure(
                target=PEER, closure_type="deliver", body="交付", conversation_id="conv-1"
            ))
            out["refused"] = False
        except fc.RoundRefusal:
            out["refused"] = True
        return out

    def _run_in_thread(ctx: contextvars.Context) -> dict:
        box: dict = {}

        def _target() -> None:
            box.update(_worker(ctx))

        t = threading.Thread(target=_target)
        t.start()
        t.join()
        return box

    fc.begin_round(peer=PEER, conversation_id="conv-1")
    flute_ctx = contextvars.copy_context()
    fc.reset_state()
    fc.begin_human_round()
    human_ctx = contextvars.copy_context()

    assert _run_in_thread(flute_ctx) == {"origin": fc.ROUND_FLUTE, "refused": False}
    assert _run_in_thread(human_ctx) == {"origin": fc.ROUND_HUMAN, "refused": True}
