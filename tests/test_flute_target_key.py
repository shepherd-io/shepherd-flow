"""牧笛**目标规范键** · Canonical target key — 工具腿 ⇄ 解铃腿（投递归属 · 本卡）。

同一根因的另一半：宿主侧的状态表**全部按 agent_id 记**（适配器入站置位），
工具腿此前却把**原始 target** 当键 ⇒ 两种写法（``display_name`` / ``dm:<频道号>``）
下「登记键 ≠ 解铃键」：

  · `feedback` 留下的「待答」**永不清除**（解铃腿按入站 `sender` 解，那是 agent_id）
  · 会话复用失准（出站按写法建会话，入站按 agent_id 读 ⇒ 读不到）

本文件钉四条（卡片验收）：

  ① ``note_awaiting(display_name)`` ⇒ 被 ``clear_awaiting(agent_id)`` 解除
  ② ``note_awaiting(dm:<频道号>)`` ⇒ 被 ``clear_awaiting(agent_id)`` 解除
  ③ 认不出的形状**原样**返回 / 原样进表（不发明归属；折叠幂等）
  ④ 同对端的两种写法落**同一把键**（不各留一条，也不误伤别的对端）

外加一条**单一出处**判据：适配器腿与工具腿同调 ``shepherd.flute_target``，
不各写一份（两份必然发散 —— 一份折叠、一份不折叠，故障只在一条路上显形）。

⚠️ 注册库用**临时** sqlite（不碰真库），出站 HTTP / 飞书桥接全部桩掉。
"""

from __future__ import annotations

import asyncio
import importlib
import json
import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import shepherd.plugins.platforms.flute.adapter as fa  # noqa: E402
from shepherd import flute_closure as fc  # noqa: E402
from shepherd import flute_target as ft  # noqa: E402
from shepherd.plugins.platforms.flute.adapter import FluteAdapter  # noqa: E402

# ⚠️ 必须走 importlib：``shepherd.tools.__init__`` 把 ``send_message`` 这个名字
# 绑定到了**工具注册项**，属性不是模块。
sm = importlib.import_module("shepherd.tools.send_message")

AGENT = "shepherd:agent-self"
PEER = "shepherd:peer-a"
PEER_DISPLAY = "对端甲"
PEER_B = "shepherd:peer-b"
PEER_B_DISPLAY = "对端乙"
# 私聊频道号形态：dm:<A>:<B>（A / B 各是自己那侧的 agent_id）
DM = f"dm:{AGENT}:{PEER}"
UNKNOWN = "查无此人"

STORY = "story-1"


# ══════════════════════════════════════════════════════════════════════
# 装置 · Fixtures（临时注册库 + 出站桩）
# ══════════════════════════════════════════════════════════════════════


def _write_registry(path: Path, pairs: dict[str, str]) -> None:
    conn = sqlite3.connect(str(path))
    try:
        conn.execute("CREATE TABLE flute_agents (agent_id TEXT PRIMARY KEY, display_name TEXT)")
        conn.executemany(
            "INSERT INTO flute_agents (agent_id, display_name) VALUES (?, ?)",
            [(agent_id, name) for name, agent_id in pairs.items()],
        )
        conn.commit()
    finally:
        conn.close()


@pytest.fixture
def registry(tmp_path, monkeypatch):
    """一份**临时**牧笛注册库（display_name → agent_id）；真库一行都不碰。"""
    path = tmp_path / "flute.db"
    _write_registry(path, {PEER_DISPLAY: PEER, PEER_B_DISPLAY: PEER_B})
    monkeypatch.setattr(ft, "get_flute_db_path", lambda: str(path))
    return path


@pytest.fixture(autouse=True)
def _clean_state(monkeypatch):
    """状态表都是**进程级**的 ⇒ 逐条用例清干净（不串味），并钉住本方身份。"""
    monkeypatch.setenv("SHEPHERD_PROFILE", AGENT.split(":", 1)[1])
    fc.reset_state()
    sm._pending_story_id.clear()
    sm._conversation_by_target.clear()
    sm._inbound_type_by_sender.clear()
    sm._pending_query_reply.clear()
    yield
    fc.reset_state()
    sm._pending_story_id.clear()
    sm._conversation_by_target.clear()
    sm._inbound_type_by_sender.clear()
    sm._pending_query_reply.clear()


@pytest.fixture
def outbound(monkeypatch):
    """出站桩：截下**真信封**（只观察，不发真消息），并把两道旁路闸放行。

    ``_authority_refusal`` 另有专卡（创建权 / 派发权），本文件不考它。
    """
    captured: list[dict] = []

    class _Resp:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self):
            return b'{"message_id": "m-1"}'

    def _open(req, *args, **kwargs):  # noqa: ANN001
        body = {}
        try:
            body = json.loads((getattr(req, "data", b"") or b"").decode("utf-8"))
        except Exception:  # noqa: BLE001 - 桩不挑食
            body = {}
        captured.append({"url": getattr(req, "full_url", ""), "body": body})
        return _Resp()

    monkeypatch.setattr(sm.urllib.request, "urlopen", _open)
    monkeypatch.setattr(sm, "bridge_to_feishu", lambda *a, **kw: None)
    monkeypatch.setattr(sm, "get_origin", lambda: "")
    monkeypatch.setattr(sm, "_authority_refusal", lambda *a, **kw: "")
    return captured


def _awaiting_keys() -> list[str]:
    return sorted(r["target"] for r in fc.awaiting_sessions())


# ══════════════════════════════════════════════════════════════════════
# ① display_name 登记 ⇒ agent_id 解铃（工具腿）
# ══════════════════════════════════════════════════════════════════════


async def test_a_feedback_to_a_display_name_is_keyed_by_agent_id(registry, outbound):
    """对端用**显示名**写 ⇒ 状态键仍须是 agent_id，解铃腿才解得掉。"""
    sm._conversation_by_target[PEER] = "conv-1"   # 入站侧按 agent_id 记的活跃会话

    out = await sm._send_flute(PEER_DISPLAY, "这个字段的语义是什么？", "feedback", STORY)

    assert not out.startswith("❌"), f"显示名写法被本地闸拦下（不是本卡的判据）: {out}"
    assert _awaiting_keys() == [PEER], (
        "「待答」没有按 agent_id 记（登记键 = 显示名）⇒ 解铃腿按 agent_id 永远解不掉"
    )
    assert fc.clear_awaiting(PEER) is True
    assert fc.awaiting_sessions() == []
    # 反证：状态表里**没有**显示名这一把键（直接看表）。
    # ⚠️ F7 起「按显示名清不掉」不再是可用反证 —— 解铃腿（`clear_awaiting`）与
    #    登记腿走**同一把折叠**（`flute_target.state_key`），按显示名也能清到。
    fc.note_awaiting(PEER_DISPLAY, conversation_id="conv-1")
    keys = sorted(k[0] for k in fc._awaiting)
    assert keys == [PEER], f"状态表登记键不是规范键（agent_id）: {keys}"


async def test_the_display_name_wire_addressing_is_not_rewritten(registry, outbound):
    """只换**状态键**：寻址仍是原始的显示名（信封 ``to`` / 端点不该被改写）。"""
    sm._conversation_by_target[PEER] = "conv-1"

    await sm._send_flute(PEER_DISPLAY, "这个字段的语义是什么？", "feedback", STORY)

    assert len(outbound) == 1, outbound
    assert outbound[0]["url"].endswith("/messages/to")
    assert outbound[0]["body"]["to"] == PEER_DISPLAY
    assert outbound[0]["body"]["conversation_id"] == "conv-1", (
        "会话键没有用规范键 ⇒ 读不到入站侧记下的活跃会话"
    )


# ══════════════════════════════════════════════════════════════════════
# ② dm:<频道号> 登记 ⇒ agent_id 解铃（工具腿）
# ══════════════════════════════════════════════════════════════════════


async def test_a_feedback_to_a_dm_channel_is_keyed_by_agent_id(registry, outbound):
    """对端用**频道号**写 ⇒ 状态键折成对端 agent_id（不是频道号本身）。"""
    sm._conversation_by_target[PEER] = "conv-2"

    out = await sm._send_flute(DM, "这个字段的语义是什么？", "feedback", STORY)

    assert not out.startswith("❌"), out
    assert _awaiting_keys() == [PEER], (
        "「待答」按频道号记了 ⇒ 解铃腿（入站 sender = agent_id）永远解不掉"
    )
    assert fc.clear_awaiting(PEER) is True
    # 寻址仍是**频道**（信封走 channels 端点，且不塞 from/to）
    assert outbound[0]["url"].endswith(f"/channels/{DM}/messages")
    assert "to" not in outbound[0]["body"]


# ══════════════════════════════════════════════════════════════════════
# ③ 认不出的形状：原样返回 / 原样进表（不发明归属）
# ══════════════════════════════════════════════════════════════════════


def test_unknown_shapes_are_returned_as_is(registry):
    """三种形态各归各位；**认不出**的原样返回（宁可要原样键，也不猜对端）。"""
    assert ft.canonical_target(PEER_DISPLAY, self_agent_id=AGENT) == PEER
    assert ft.canonical_target(PEER, self_agent_id=AGENT) == PEER
    assert ft.canonical_target(DM, self_agent_id=AGENT) == PEER
    assert ft.canonical_target(UNKNOWN, self_agent_id=AGENT) == UNKNOWN
    assert ft.canonical_target("dm:坏形态", self_agent_id=AGENT) == "dm:坏形态"
    assert ft.canonical_target("", self_agent_id=AGENT) == ""
    # `dm:` 从**对端视角**折的是另一边（哪侧是自己由 self_agent_id 判）
    assert ft.canonical_target(DM, self_agent_id=PEER) == AGENT


def test_folding_is_idempotent(registry):
    """幂等：折叠结果再折叠一次不变（键空间只有一种形态）。"""
    for raw in (PEER_DISPLAY, PEER, DM, UNKNOWN, "dm:坏形态", ""):
        once = ft.canonical_target(raw, self_agent_id=AGENT)
        assert ft.canonical_target(once, self_agent_id=AGENT) == once, f"{raw!r} 折叠不幂等"


def test_a_missing_registry_never_invents_an_owner(monkeypatch, tmp_path):
    """注册库读不到（文件不存在 / 读失败）⇒ **原样返回**，不抛、不发明归属。"""
    monkeypatch.setattr(ft, "get_flute_db_path", lambda: str(tmp_path / "nope.db"))
    assert ft.canonical_target(PEER_DISPLAY, self_agent_id=AGENT) == PEER_DISPLAY


async def test_an_unknown_display_name_is_keyed_as_is(registry, outbound):
    """工具腿：认不出的写法**原样**进表 —— 「解铃」需要同一把原样键（可解，不悬空）。"""
    sm._conversation_by_target[UNKNOWN] = "conv-3"

    await sm._send_flute(UNKNOWN, "这个字段的语义是什么？", "feedback", STORY)

    assert _awaiting_keys() == [UNKNOWN]
    assert fc.clear_awaiting(UNKNOWN) is True
    assert fc.clear_awaiting(PEER) is False, "认不出的写法不得被归到某个已注册对端"


# ══════════════════════════════════════════════════════════════════════
# ④ 同对端两种写法 ⇒ 同一把键（不各留一条，也不误伤别的对端）
# ══════════════════════════════════════════════════════════════════════


async def test_two_spellings_of_one_peer_share_one_key(registry, outbound):
    """显示名与频道号指向**同一个**对端 ⇒ 落同一把键，且不碰别的对端。"""
    sm._conversation_by_target[PEER] = "conv-1"
    fc.note_awaiting(PEER_B, conversation_id="conv-b")

    await sm._send_flute(PEER_DISPLAY, "问一句", "feedback", STORY)
    await sm._send_flute(DM, "又问一句", "feedback", STORY)

    assert _awaiting_keys() == sorted([PEER, PEER_B]), (
        "两种写法各留了一条 ⇒ 同一个对端在「待答」面上出现两次"
    )
    record = next(r for r in fc.awaiting_sessions() if r["target"] == PEER)
    assert record["conversation_id"] == "conv-1", "两种写法没有复用同一条活跃会话（既有判据）"

    assert fc.clear_awaiting(PEER) is True
    assert _awaiting_keys() == [PEER_B], "解铃误伤了别的对端"


# ══════════════════════════════════════════════════════════════════════
# 端到端：工具腿登记 ⇒ 适配器入站帧解铃（两腿真正对上）
# ══════════════════════════════════════════════════════════════════════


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


async def test_the_inbound_reply_clears_what_the_tool_leg_registered(
    registry, outbound, monkeypatch
):
    """显示名提问（工具腿）⇒ 对端 `reply` 帧（入站腿，sender = agent_id）⇒ 解除。

    这是两腿「同一把键」的**端到端**证据：任一条腿漏了折叠，这条就红。
    """
    sm._conversation_by_target[PEER] = "conv-1"
    await sm._send_flute(PEER_DISPLAY, "这个字段的语义是什么？", "feedback", STORY)
    assert _awaiting_keys() == [PEER]
    assert fc.surface_notice() != "", "「待答」没有进可见面"

    frames = [json.dumps({
        "id": 9101,
        "sender": PEER,
        "channel_id": DM,
        "content": "语义是 X",
        "type": "reply",
        "conversation_id": "conv-1",
        "dm": True,
        "story_id": STORY,
    })]
    inst = FluteAdapter(endpoint="http://flute.test", agent_id=AGENT)
    inst._running = True
    monkeypatch.setattr(fa, "bridge_to_feishu", lambda *a, **kw: None)
    monkeypatch.setattr(fa, "_ws_lib", type("L", (), {"connect": _FakeConnect(_FakeWS(frames))}))
    received: list = []

    async def _collect(m):
        received.append(m)

    inst.on_message(_collect)
    await inst._connect_ws()

    assert received, "reply 没有进上下文"
    assert fc.awaiting_sessions() == [], "收到 reply 后「待答」仍在 ⇒ 登记键与解铃键不同名"
    assert fc.surface_notice() == "", "可见面没有跟着事实回撤（会成为永久噪声）"


# ══════════════════════════════════════════════════════════════════════
# 单一出处：适配器腿 ⇄ 工具腿同调一份实现
# ══════════════════════════════════════════════════════════════════════


def test_the_adapter_delegates_to_the_shared_helper(registry, monkeypatch):
    """适配器腿**转发**给共享实现（不各写一份）：换掉实现 ⇒ 结果跟着换。"""
    seen: dict = {}

    def _spy(target, *, self_agent_id=""):
        seen["target"] = target
        seen["self_agent_id"] = self_agent_id
        return "SENTINEL"

    monkeypatch.setattr(ft, "canonical_target", _spy)
    inst = FluteAdapter(endpoint="http://flute.test", agent_id=AGENT)

    assert inst._canonical_target(PEER_DISPLAY) == "SENTINEL"
    assert seen == {"target": PEER_DISPLAY, "self_agent_id": AGENT}


def test_both_legs_resolve_to_the_same_key(registry):
    """同一份注册库下，两腿对三种写法给出**同一个**键。"""
    inst = FluteAdapter(endpoint="http://flute.test", agent_id=AGENT)
    for raw in (PEER_DISPLAY, PEER, DM, UNKNOWN):
        assert inst._canonical_target(raw) == ft.canonical_target(
            raw, self_agent_id=AGENT
        ), f"{raw!r} 两腿不同名"
    assert inst._canonical_target(PEER_DISPLAY) == PEER


def test_the_tool_leg_uses_the_shared_helper(registry, outbound, monkeypatch):
    """工具腿也走那一份：换掉实现 ⇒ 工具腿登记的键跟着换（不是第二份折叠逻辑）。"""
    sm._conversation_by_target[PEER] = "conv-1"
    monkeypatch.setattr(ft, "canonical_target", lambda target, *, self_agent_id="": PEER)

    asyncio.run(sm._send_flute(UNKNOWN, "问一句", "feedback", STORY))

    assert _awaiting_keys() == [PEER], "工具腿没有走共享实现（自己折了一份）"
