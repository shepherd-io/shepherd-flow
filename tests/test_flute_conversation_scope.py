"""F7 · A2A **会话归属**：同一对端多路会话不得互相覆盖（卡片 t_xxxxxxxx）。

照 **Hermes v4.7 已修形态**搬（三条腿，逐条对应）：

  ① **会话键带 conversation_id** —— 本仓的「会话键」= 一个**回合**：网关在
     ``flute_closure.begin_round(peer=…, conversation_id=…)`` 置位本轮入站的
     会话，出站由此**知道**自己在答哪一路（``tools.send_message.active_conversation``）。
  ② **按会话建索引** —— 状态表键改成 ``(规范对端键, 会话号)``（
     ``flute_target.state_key``）；旧的按对端表**降为兜底**（会话未知时才用）。
  ③ **回投 / 收尾校验归属** —— 「只发交付」闸与「欠答案」判定改按**本会话**读
     （``inbound_type_for`` / ``query_awaiting_answer``），不再读「最后一条入站」。

验收三条（卡片原文）：① 同一对端两路并发会话互不覆盖；② 收尾 / 回投落到**正确的
那个**会话（不是最后写入者）；③ 键规范化仍只有一处实现。

本文件用**真模块**（真适配器入站腿 + 真收尾模块 + 真工具腿），不另造替身。
"""

from __future__ import annotations

import importlib
import json
import os
import pathlib
import re
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

import shepherd.flute_target as ft  # noqa: E402
from shepherd import flute_closure as fc  # noqa: E402
from shepherd.plugins.platforms.flute import adapter as fa  # noqa: E402

sm = importlib.import_module("shepherd.tools.send_message")

AGENT = "shepherd:agent-self"
PEER = "shepherd:peer-z"
CONV_A = "conv-aaaaaaaaaaaaaaaa"
CONV_B = "conv-bbbbbbbbbbbbbbbb"


# ── 装置 · Fixtures ───────────────────────────────────────────────────


@pytest.fixture(autouse=True)
def _clean_state():
    """进程级状态逐条用例清干净（两个维度一起清 · 不串味）。"""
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


def _frame(msg_id: int, msg_type: str, *, conv: str, story: str = "", sender: str = PEER) -> str:
    """入站帧（与 ``run_feishu._on_flute_message`` 交给适配器的形态同形）。"""
    payload = {
        "id": msg_id,
        "sender": sender,
        "channel_id": f"dm:{AGENT}:{sender}",
        "content": f"{msg_type} 正文",
        "type": msg_type,
        "conversation_id": conv,
        "dm": True,
    }
    if story:
        payload["story_id"] = story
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


async def _feed(monkeypatch, frames: list[str], *, adapter=None):
    """把若干帧喂给**真** ``_connect_ws``（入站腿逐字走真代码）。"""
    adapter = adapter or fa.FluteAdapter(endpoint="http://flute.test", agent_id=AGENT)
    adapter._running = True
    monkeypatch.setattr(
        fa, "bridge_to_feishu", lambda *a, **kw: None  # 绝不真发飞书（worker 环境会刷屏）
    )
    monkeypatch.setattr(
        fa, "_ws_lib", type("L", (), {"connect": _FakeConnect(_FakeWS(frames))})
    )

    async def _collect(_m):  # pragma: no cover - 入站分发不是本文件的判据
        return None

    adapter.on_message(_collect)
    await adapter._connect_ws()
    return adapter


class _Capture:
    """出站替身：什么也不发，只把信封记下来（工具腿判据看的是信封）。"""

    def __init__(self):
        self.captured: list[dict] = []

    def install(self, monkeypatch):
        captured = self.captured

        class _Resp:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def read(self):
                return b'{"message_id": "m-1"}'

        def _open(req, *a, **kw):
            try:
                body = json.loads((getattr(req, "data", b"") or b"").decode("utf-8"))
            except Exception:  # noqa: BLE001 - 桩不挑食
                body = {}
            captured.append({"url": getattr(req, "full_url", ""), "body": body})
            return _Resp()

        monkeypatch.setattr(sm.urllib.request, "urlopen", _open)
        monkeypatch.setattr(sm, "bridge_to_feishu", lambda *a, **kw: None)
        monkeypatch.setattr(sm, "get_origin", lambda: f"flute:{PEER}")
        monkeypatch.setattr(sm, "_authority_refusal", lambda *a, **kw: "")
        return self


# ══════════════════════════════════════════════════════════════════════
# ① 同一对端两路会话互不覆盖
# ══════════════════════════════════════════════════════════════════════


async def test_two_conversations_from_one_peer_do_not_overwrite_each_other(monkeypatch):
    """入站腿：同一对端两路会话（各自的类型 / 脉络）**并存**，不是「最后一条通吃」。"""
    await _feed(monkeypatch, [
        _frame(1, "task", conv=CONV_A, story="story-A"),
        _frame(2, "feedback", conv=CONV_B, story="story-B"),
    ])

    assert sm._inbound_type_by_conv[(PEER, CONV_A)] == "task"
    assert sm._inbound_type_by_conv[(PEER, CONV_B)] == "feedback", (
        "第二路会话把第一路覆盖了（或压根没按会话记）"
    )
    assert sm._pending_story_id_by_conv[(PEER, CONV_A)] == "story-A"
    assert sm._pending_story_id_by_conv[(PEER, CONV_B)] == "story-B"
    # 按会话读 ⇒ 各拿各的脉络（旧读口只能拿到「最后写入」的那一个）
    assert sm.story_anchor(PEER, conversation_id=CONV_A) == "story-A"
    assert sm.story_anchor(PEER, conversation_id=CONV_B) == "story-B"
    # 兜底表（会话未知时的旧行为）仍在：拿最后写入的那一条
    assert sm.story_anchor(PEER) == "story-B"


def test_two_awaiting_sessions_from_one_peer_survive_independently():
    """收尾模块：同一对端两路 `feedback` 各欠各的回话，解除一路不动另一路。"""
    fc.note_awaiting(PEER, conversation_id=CONV_A)
    fc.note_awaiting(PEER, conversation_id=CONV_B)

    assert sorted(r["conversation_id"] for r in fc.awaiting_sessions()) == [CONV_A, CONV_B]
    assert fc.clear_awaiting(PEER, conversation_id=CONV_A) is True
    assert [r["conversation_id"] for r in fc.awaiting_sessions()] == [CONV_B], (
        "解除一路的待答把另一路也撤下了（两路会话互相覆盖）"
    )
    assert fc.clear_awaiting(PEER, conversation_id=CONV_A) is False, "重复解除不该报错"
    # 可见面必须看得出是**两路**（同名的两条会让模型无从下手）
    notice = fc.surface_notice()
    assert f"{PEER}@{CONV_B}" in notice


def test_one_peer_two_queries_owe_two_answers():
    """工具腿：「欠答案」按会话记 —— 写出 A 的答案不撤 B 的欠账。"""
    sm._pending_query_reply_by_conv.add((PEER, CONV_A))
    sm._pending_query_reply_by_conv.add((PEER, CONV_B))
    sm._pending_query_reply.add(PEER)

    assert sm.clear_pending_query(PEER, conversation_id=CONV_A) is True
    assert sm.query_awaiting_answer(PEER) is True, "兜底槽被提前撤下（B 的欠账丢了）"
    assert sm.clear_pending_query(PEER, conversation_id=CONV_B) is True
    assert sm.query_awaiting_answer(PEER) is False, "两路都答完了，兜底槽还挂着欠账"


# ══════════════════════════════════════════════════════════════════════
# ② 收尾 / 回投落到**正确的那个**会话（不是最后写入者）
# ══════════════════════════════════════════════════════════════════════


def test_the_closure_lands_on_the_rounds_conversation_not_the_last_writer():
    """⭐ 验收核心：第二路入站覆盖了兜底表，本回合的收尾仍落在**本回合**那一路。"""
    sm._conversation_by_target[PEER] = CONV_A          # A 的入站（旧表记 A）
    sm._conversation_by_target[PEER] = CONV_B          # B 的入站随后覆盖（旧表的病）

    fc.begin_round(peer=PEER, conversation_id=CONV_A)  # 本回合在答 A
    record = fc.declare_closure(target=PEER, closure_type="deliver", body="A 的交付")

    assert record["conversation_id"] == CONV_A, (
        "收尾落到了「最后写入」的会话（B）—— 这正是本卡要修的错配"
    )
    # 幂等键由会话派生 ⇒ 落到哪一路说得清、重投也稳定
    assert record["msg_id"] == fc.stable_msg_id(CONV_A, "deliver", "A 的交付")


async def test_the_egress_of_a_round_reuses_the_rounds_conversation(monkeypatch):
    """工具腿：本回合出站（reply/feedback）复用**本回合**的会话，不看兜底表。"""
    cap = _Capture().install(monkeypatch)
    sm._conversation_by_target[PEER] = CONV_B          # 兜底表里是「最后写入」的 B

    fc.begin_round(peer=PEER, conversation_id=CONV_A)  # 本回合在答 A
    out = await sm._send_flute(PEER, "回复 A", "reply", "story-A")

    assert not out.startswith("❌"), out
    assert cap.captured, "出站没有落到桩上"
    assert cap.captured[-1]["body"]["conversation_id"] == CONV_A, (
        "回投落到了最后写入者（B）⇒ 对端收到一条属于别的会话的回复"
    )


async def test_the_round_binding_is_cleared_at_the_round_boundary(monkeypatch):
    """回合边界清归属：下一回合（人类回合 / 别的对端）不得继承上一回合的会话。"""
    sm._conversation_by_target[PEER] = CONV_B
    fc.begin_round(peer=PEER, conversation_id=CONV_A)
    fc.finalize_round()
    assert sm.active_conversation(PEER) == CONV_B, (
        "回合结束后仍认上一回合的会话 ⇒ 跨回合串路"
    )


def test_the_protocol_gate_judges_by_this_session_not_the_last_inbound(monkeypatch):
    """③ 回投校验：闸按**本会话**的入站类型判 —— 别路会话在等什么与本条无关。"""
    monkeypatch.setattr(sm, "get_origin", lambda: f"flute:{PEER}")
    sm._inbound_type_by_conv[(PEER, CONV_A)] = "task"   # A 在等交付
    sm._inbound_type_by_conv[(PEER, CONV_B)] = "chat"   # B 只是 FYI
    sm._inbound_type_by_sender[PEER] = "chat"           # 兜底表 = 最后一条入站（B）

    fc.begin_round(peer=PEER, conversation_id=CONV_A)
    assert sm._a2a_intermediate_refusal(PEER, "chat") != "", (
        "A 正在等协议回复，中间消息却被放行（读的是别路会话的类型）"
    )

    fc.begin_round(peer=PEER, conversation_id=CONV_B)
    assert sm._a2a_intermediate_refusal(PEER, "chat") == "", (
        "B 只是 FYI（不欠回话），中间消息被误拦"
    )


def test_the_pending_answer_is_read_from_this_session():
    """「欠答案」按本会话读：A 问过（欠答案）≠ B 问过（不欠）。"""
    sm._pending_query_reply_by_conv.add((PEER, CONV_A))
    sm._pending_query_reply.add(PEER)                   # 兜底槽（最后一路）

    fc.begin_round(peer=PEER, conversation_id=CONV_A)
    assert sm.query_awaiting_answer(PEER) is True
    fc.begin_round(peer=PEER, conversation_id=CONV_B)
    assert sm.query_awaiting_answer(PEER) is False, (
        "拿别路会话的欠账把这一路的 query 强行改成 answer（没人问过的答复）"
    )
    sm.end_round()
    assert sm.query_awaiting_answer(PEER) is True, "会话未知时兜底表被丢了（旧行为回归）"


async def test_the_adapter_auto_return_inherits_this_session_type(monkeypatch):
    """自动回投的类型继承也按会话读（别路会话的入站类型不得决定本路的协议类型）。

    适配器 ``send_message`` 的取类型腿 = :func:`shepherd.tools.send_message.inbound_type_for`
    （``Or self._last_inbound_type`` 兜底）—— 这里直接钉住那把读口的三档行为。
    """
    sm._inbound_type_by_conv[(PEER, CONV_A)] = "request"
    sm._inbound_type_by_sender[PEER] = "chat"           # 兜底表 = 最后一条入站（B）

    fc.begin_round(peer=PEER, conversation_id=CONV_A)
    assert sm.inbound_type_for(PEER) == "request", (
        "本回合在答 A，却读到别路会话的类型（B 的 chat）⇒ 回包用错协议类型"
    )

    fc.begin_round(peer=PEER, conversation_id=CONV_B)
    assert sm.inbound_type_for(PEER) == "", "B 没有记录，却从兜底表拿了别路的类型"

    sm.end_round()
    assert sm.inbound_type_for(PEER) == "chat", "会话未知时兜底表被丢了（旧行为回归）"


# ══════════════════════════════════════════════════════════════════════
# ③ 键规范化 / 会话号形状 —— 只有一处实现
# ══════════════════════════════════════════════════════════════════════


def test_the_state_key_space_has_one_implementation():
    """收尾模块与工具腿用**同一把**状态键（不许各折一份）。"""
    key = fc._state_key(PEER, CONV_A)
    assert key == ft.state_key(PEER, CONV_A)
    assert key == (PEER, CONV_A)
    # 会话号形状不认识 ⇒ 第二维退化成空串（兜底槽），不发明会话
    assert ft.state_key(PEER, "c1") == (PEER, "")
    assert ft.conversation_key(PEER, "c1") is None
    assert ft.state_key(PEER, CONV_A) == (PEER, CONV_A)
    # 形状判据只有一处（`conv-` 前缀）
    assert ft.looks_like_conversation_id(CONV_A) is True
    assert ft.looks_like_conversation_id("2:thread") is False
    assert ft.looks_like_conversation_id(None) is False


def test_the_conversation_id_shape_literal_exists_nowhere_but_the_key_module():
    """静默失效防线：``conv-`` 字面量只许出现在键模块里。

    别处再写一遍 ``f"conv-…"`` ⇒ 第二套形状：``looks_like_conversation_id`` 对它
    失效，而且失效是**静默**的（那一路永远退回兜底槽 ⇒ 又会互相覆盖）。
    """
    src = pathlib.Path(__file__).resolve().parent.parent / "src" / "shepherd"
    literal = re.compile(r"""["']conv-""")
    offenders: list[str] = []
    for path in sorted(src.rglob("*.py")):
        if path.name == "flute_target.py":
            continue
        if literal.search(path.read_text(encoding="utf-8")):
            offenders.append(str(path.relative_to(src.parent.parent)))
    assert offenders == [], (
        "会话号形状被写到了第二处（键空间只有一处实现）:\n  " + "\n  ".join(offenders)
    )
