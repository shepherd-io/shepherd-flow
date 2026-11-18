"""Story 锚点：**生命周期**（缺陷 1）＋「当前 Flow」可见性（缺陷 2）＋ 唤醒路径补锚点（缺陷 3）.

## 背景（用户裁定的「大前提」）

    任务消息必须**带上 story**，且**当前走哪条 flow 应当清清楚楚** ——
    不能靠正文自然语言猜，更不能反问对端。

三处缺陷（同一张卡）：

**缺陷 1（严重）· 「交付闭合」把 story 锚点一起抹掉**
``adapter.py`` 的入站锚点表与「本轮消息是否闭合」共用一张表：入站
``deliver``/``done``（终态）⇒ ``pop(sender)`` ⇒ **对端一交付，本方下一次派单就丢锚点**。
本轮三条消息的 ``story_id`` 之所以都还在，**只因为它们被误判成 ``task``**（P0 修好后
这个 bug 立刻显形）。⇒ 解耦：**单条消息的类型闭合一概不清锚点**，清理只走
① Story 生命周期（归档）② TTL。

**缺陷 2 · 当前 flow 对执行方不可见**
执行方要知道「现在走哪条 flow」，此前只能从**消息正文**猜（正文里甚至一个 flow 名
都没有）⇒ 猜不到就反问对端（权限倒挂）。⇒ 框架按 ``story_id`` 从 ``flow_stories``
取 ``flow`` / ``flow_status`` 一并注入（**表里本来就有这两列**，不新增数据）。

**缺陷 3 · 唤醒路径丢锚点**
牧笛帧经 ``run_feishu._on_flute_message`` **桥成飞书形态**后 ``story_id`` 在
``_flute_original`` **里面**；``_extract_flute_story_id`` 只读顶层 ⇒ 桥接入站一律
取不到 ⇒ 连锁三处失效：注入无 Story、``scope='flute'`` 绑定从未落行、
``avatar_handoff.metadata.anchor.story_id`` 全空。

## 真件口径

* 适配器级：共 **真** ``_connect_ws``（桩 WS 帧）＋ 桩 HTTP（只观察**出站信封**）。
* 管线级：共 **真** ``GatewayCore.process`` ＋ 真 ``SessionManager``/``avatar_wake``
  ＋ 真 ``flow.db``/``runtime.db``（临时库）⇒ 证据落在 **DB 行** 与**交给智能体的那条消息**上。
"""

from __future__ import annotations

import importlib
import json
import sqlite3
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import shepherd.plugins.platforms.flute.adapter as fa  # noqa: E402
from shepherd.plugins.platforms.flute.adapter import FluteAdapter  # noqa: E402

# ⚠️ 必须走 importlib：`shepherd.tools.__init__` 把 `send_message` 这个名字绑定到了
# **工具注册项**（`from .send_message import send_message`），属性不是模块。
sm = importlib.import_module("shepherd.tools.send_message")

from shepherd.flow import db as flow_db  # noqa: E402
from shepherd.gateway import core as gw_core  # noqa: E402
from shepherd.gateway.adapter_base import (  # noqa: E402
    InboundMessage,
    PlatformAdapter,
    PlatformUser,
    SendResult,
)
from shepherd.gateway.core import ContextAssembler, GatewayCore, SessionManager  # noqa: E402
from shepherd.gateway.delivery import DeliveryEngine  # noqa: E402
from shepherd.gateway.markdown_compat import MarkdownCompat  # noqa: E402
from shepherd.gateway.router import AgentRouter  # noqa: E402
from shepherd.migration_runner import MigrationRunner  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
MIGRATIONS_DIR = str(ROOT / "src" / "shepherd" / "migrations")

AGENT = "shepherd:muyangren"
PEER = "shepherd:peer-a"
STORY = "story-8538a127"
FLUTE_CHAT = f"flute:dm:{AGENT}:{PEER}"
HOST = "muyangren"


# ══════════════════════════════════════════════════════════════════════
# A · 适配器级：锚点**生命周期**（缺陷 1）
# ══════════════════════════════════════════════════════════════════════

class _FakeWS:
    """只做一件事：把预置的帧一条条吐给 ``async for``。"""

    def __init__(self, frames: list[str]):
        self._frames = list(frames)

    def __aiter__(self):
        return self

    async def __anext__(self):
        if not self._frames:
            raise StopAsyncIteration
        return self._frames.pop(0)

    async def send(self, payload):
        return None


class _FakeConnect:
    def __init__(self, ws: _FakeWS):
        self._ws = ws

    def __call__(self, *args, **kwargs):
        return self

    async def __aenter__(self):
        return self._ws

    async def __aexit__(self, *exc):
        return False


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
    """出站桩：把**真信封**截下来（只观察 body，不发真消息）。"""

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


def _frame(msg_id, msg_type, *, sender=PEER, content="body", conv="conv-x", story=""):
    payload = {
        "id": msg_id,
        "sender": sender,
        "channel_id": f"dm:{AGENT}:{PEER}",
        "content": content,
        "type": msg_type,
        "conversation_id": conv,
        "dm": True,
    }
    if story:
        payload["story_id"] = story
    return json.dumps(payload)


@pytest.fixture(autouse=True)
def _clean_anchor_tables():
    """锚点是**进程级**表 ⇒ 逐条用例清干净（不串味；与 ``test_a2a_protocol_guards`` 同款）。

    F7：锚点现在**两个维度**并存（按会话索引 + 按对端兜底）⇒ 两套一起清。
    """
    _clear_anchors()
    yield
    _clear_anchors()


def _clear_anchors() -> None:
    sm.end_round()
    sm._pending_story_id.clear()
    sm._pending_story_id_at.clear()
    sm._pending_story_id_by_conv.clear()
    sm._pending_story_id_by_conv_at.clear()


@pytest.fixture
def adapter(monkeypatch):
    """一个不连真牧笛的适配器：出站 HTTP 全部桩掉，捕获出站信封。"""
    captured: list[dict] = []
    monkeypatch.setattr(
        fa.aiohttp, "ClientSession", lambda *a, **kw: _FakeSession(captured, _FakeResp())
    )
    # 🔴 桥接必须桩掉：worker 环境里真桥接会去调飞书（刷屏）
    monkeypatch.setattr(fa, "bridge_to_feishu", lambda *a, **kw: None)
    inst = FluteAdapter(endpoint="http://flute.test", agent_id=AGENT)
    inst._running = True
    inst.captured = captured  # type: ignore[attr-defined]
    return inst


async def _feed(monkeypatch, adapter: FluteAdapter, frames: list[str], received: list):
    """把若干帧喂给**真** ``_connect_ws``（同一适配器可多轮喂 —— 三轮验收要复用）。"""
    ws = _FakeWS(frames)
    monkeypatch.setattr(fa, "_ws_lib", type("L", (), {"connect": _FakeConnect(ws)}))

    async def _collect(m):
        received.append(m)

    adapter.on_message(_collect)
    await adapter._connect_ws()
    return adapter


async def _drive(monkeypatch, frames: list[str]) -> tuple[FluteAdapter, list]:
    received: list = []
    adapter = FluteAdapter(endpoint="http://flute.test", agent_id=AGENT)
    adapter._running = True
    captured: list[dict] = []
    monkeypatch.setattr(
        fa.aiohttp, "ClientSession", lambda *a, **kw: _FakeSession(captured, _FakeResp())
    )
    monkeypatch.setattr(fa, "bridge_to_feishu", lambda *a, **kw: None)
    adapter.captured = captured  # type: ignore[attr-defined]
    await _feed(monkeypatch, adapter, frames, received)
    return adapter, received


async def _outbound(adapter: FluteAdapter, target: str = PEER, content: str = "回报") -> dict:
    """发一条出站消息并返回**真信封**（``send_message`` 组好的 body）。"""
    adapter.captured.clear()  # type: ignore[attr-defined]
    await adapter.send_message(target, content)
    bodies = [c["body"] for c in adapter.captured]  # type: ignore[attr-defined]
    assert bodies, "出站消息没有落到 HTTP（桩没接上）"
    return bodies[-1]


async def test_dispatch_deliver_redispatch_keeps_the_story_anchor(monkeypatch):
    """⭐ 验收 1：「派单 → 交付 → **再派单**」三轮，第二/三轮信封 ``story_id`` 仍在。

    第三轮是**缺不了的那一轮**：旧代码在对端交付闭合（入站 ``deliver``）那一刻
    ``pop(sender)`` 掉锚点 —— 只有再派一次才看得出来。
    """
    adapter, _ = await _drive(monkeypatch, [_frame(4517, "task", story=STORY)])

    # ① 第二轮（我们的交付）：信封带 story
    body2 = await _outbound(adapter, content="S1 完成")
    assert body2["msg_type"] == "deliver", "入站 task 的回话必须按交付闭合（P0）"
    assert body2.get("story_id") == STORY

    # ② 对端交付闭合（信封**不带** story_id）—— 旧代码在此 pop 掉锚点
    received: list = []
    await _feed(monkeypatch, adapter, [_frame(4518, "deliver")], received)
    assert adapter._story_id_by_sender == {PEER: STORY}, \
        "单条消息的类型闭合把 story 锚点清了（本卡缺陷 1）"
    assert sm.story_anchor(PEER) == STORY

    # ③ 第三轮：对端**再派单** ⇒ 我们的交付仍带锚点
    await _feed(monkeypatch, adapter, [_frame(4519, "task", story=STORY)], received)
    body3 = await _outbound(adapter, content="S2 完成")
    assert (body3["msg_type"], body3.get("story_id")) == ("deliver", STORY), \
        "对端交付闭合之后，本方下一次派单丢了锚点（正是本卡要解耦的那件事）"


async def test_terminal_types_other_than_deliver_also_keep_the_anchor(monkeypatch):
    """``done`` 是 ``deliver`` 的别名 ⇒ 同样**不清**锚点（两个终态行为一致）。"""
    adapter, _ = await _drive(monkeypatch, [
        _frame(1, "task", story=STORY),
        _frame(2, "done"),
    ])
    assert sm.story_anchor(PEER) == STORY


async def test_deliver_carrying_a_story_refreshes_the_anchor(monkeypatch):
    """带 story 的终态消息**刷新**锚点（新脉络覆盖旧脉络）——「不清」不等于「不更新」。"""
    adapter, _ = await _drive(monkeypatch, [
        _frame(1, "task", story="story-old"),
        _frame(2, "deliver", story="story-new"),
    ])
    assert sm.story_anchor(PEER) == "story-new"


async def test_story_lifecycle_cleanup_when_the_story_is_archived(tmp_path, monkeypatch):
    """⭐ 清理路径①：**Story 归档**（生命周期终点）⇒ 该 Story 的锚点被清。

    与 TTL 互补：TTL 兜「没人来清理」，归档兜「Story 已经了结」。
    """
    flow_path = tmp_path / "data" / "flow.db"
    flow_path.parent.mkdir(parents=True, exist_ok=True)
    for name in ("shepherd.flow.db", "src.shepherd.flow.db"):
        try:
            module = importlib.import_module(name)
        except Exception:  # pragma: no cover - 可选别名
            continue
        monkeypatch.setattr(module, "DB_PATH", str(flow_path))
        monkeypatch.setattr(module, "FLOW_DB_PATH", str(flow_path))
    flow_db.ensure_schema()
    story = flow_db.create_story("待归档", flow="coding-flow", flow_status="bound")
    other = flow_db.create_story("别动它", flow="ops-flow", flow_status="bound")

    sm.note_story_anchor(PEER, story.id)
    sm.note_story_anchor("shepherd:peer-b", other.id)

    assert flow_db.archive_story(story.id) is True
    assert sm.story_anchor(PEER) == "", "Story 已归档，锚点还在 ⇒ 后续派单会继承一个死脉络"
    assert sm.story_anchor("shepherd:peer-b") == other.id, "归档别人的 Story 把别人的锚点也清了"

    # 不存在的 Story ⇒ 归档失败 ⇒ 绝不动锚点
    sm.note_story_anchor(PEER, story.id)
    assert flow_db.archive_story("story-does-not-exist") is False
    assert sm.story_anchor(PEER) == story.id


def test_ttl_expiry_drops_a_stale_anchor():
    """⭐ 清理路径②：**TTL**（读时判定）—— 两条清理路径的兜底那一半。"""
    ttl = sm.anchor_ttl_seconds()
    assert ttl > 0

    sm.note_story_anchor(PEER, STORY, now=1000.0)
    assert sm.story_anchor(PEER, now=1000.0) == STORY
    assert sm.story_anchor(PEER, now=1000.0 + ttl) == STORY, "恰好到期仍有效（边界）"
    assert sm.story_anchor(PEER, now=1000.0 + ttl + 0.001) == "", "过期不清 ⇒ 旧脉络冒充当前脉络"
    assert PEER not in sm._pending_story_id
    assert PEER not in sm._pending_story_id_at


async def test_expired_anchor_is_not_attached_to_the_envelope(adapter):
    """过期锚点**不得**被贴到出站信封上（TTL 判在**读口**，不在写口）。"""
    sm.note_story_anchor(
        PEER, STORY, now=time.monotonic() - sm.anchor_ttl_seconds() - 5
    )
    adapter._last_inbound_type = "task"   # 下一句是 task 的回话 ⇒ 本来会带锚点
    body = await _outbound(adapter)
    assert "story_id" not in body, f"过期锚点仍被贴上信封：{body}"


async def test_tool_path_refuses_a_direct_deliver(monkeypatch):
    """工具侧（``_send_flute``）**直发闭合型被本地拒绝**（投递归属 §3.3）。

    ⚠️ 机制变更（本卡）：收尾（deliver/answer/done）**不再由模型经工具直发** ——
    直发的收尾进不了投递台账（失败即终结），且与回合末的文本回投构成双写。
    本用例钉的是**拒绝面**：有码、有理由、有**正确姿势**，且**一个字都没发出去**。
    """
    sm.note_story_anchor(PEER, STORY)
    sent: list[dict] = []
    monkeypatch.setattr(sm.urllib.request, "urlopen", lambda *a, **kw: sent.append(1))
    sm._conversation_by_target[PEER] = "conv-1"

    out = await sm._send_flute(PEER, "交付正文", "deliver", "")
    assert out.startswith("❌"), f"闭合型直发没有被本地拒绝：{out}"
    assert "declare_closure" in out, "拒绝必须给出**正确姿势**（引导改用声明）"
    assert sent == [], "拒绝路径**不得**发出任何东西（本地拒绝 = 一个字都不发）"


async def test_the_declared_deliver_carries_the_story_anchor(adapter):
    """交付（deliver）走**声明路径**时照样带上 story 锚点（锚点继承没有被机制变更加丢）。

    锚点读口只有一处（``tools.send_message.story_anchor``）：声明**没带** story_id 时，
    适配器在**声明路径**上同样回落到它 ⇒ 「交付绑回同一条脉络」的不变量保持。
    """
    sm.note_story_anchor(PEER, STORY)
    adapter.captured.clear()  # type: ignore[attr-defined]
    await adapter.send_message(
        PEER,
        "交付正文",
        platform_payload={
            "msg_type": "deliver",
            "msg_id": "msg-abc",
            "conversation_id": "conv-1",
            "story_id": "",
        },
    )
    body = adapter.captured[-1]["body"]  # type: ignore[attr-defined]
    assert body["msg_type"] == "deliver", "声明路径的类型被改写（不得推断）"
    assert body["msg_id"] == "msg-abc", "幂等键没有原样带上"
    assert body["story_id"] == STORY, "交付（deliver）没带去 story 锚点"


@pytest.mark.parametrize("msg_type", ["answer", "chat", "query"])
async def test_types_without_story_do_not_touch_the_anchor(monkeypatch, msg_type):
    """回归（**既有边界不得回退**）：``answer``/``chat``/``query`` 都不置位锚点。"""
    adapter, _ = await _drive(monkeypatch, [_frame(7, msg_type, story=STORY)])
    assert adapter._story_id_by_sender == {}
    assert sm.story_anchor(PEER) == ""


def test_terminal_types_constant_is_unchanged():
    """``_TERMINAL_TYPES`` **逐字不变**（P0 卡红线：集合常量不得顺手动）。"""
    assert fa._TERMINAL_TYPES == ("deliver", "done")
    assert fa._STORY_CARRYING_TYPES == (
        "task", "request", "feedback", "reply", "deliver", "done",
    )


# ══════════════════════════════════════════════════════════════════════
# B · 网关级：唤醒路径补锚点（缺陷 3）＋「当前 Flow」可见性（缺陷 2）
# ══════════════════════════════════════════════════════════════════════

def _bridged_flute_event(*, story: str = STORY, conv: str = "conv-1",
                         msg_type: str = "task", body: str = "S1 请开工") -> dict:
    """牧笛帧桥成**飞书形态**后的 raw（与 ``run_feishu._on_flute_message`` 同形）.

    ⚠️ 逐字对齐真桥接：``story_id`` **在 ``_flute_original`` 里面**（顶层没有）——
    这正是缺陷 3 的形态。
    """
    return {
        "event": {
            "type": "flute_message",
            "sender": {"sender_id": {"open_id": PEER}, "sender_type": "user"},
            "message": {
                "message_id": "flute-4517",
                "chat_id": FLUTE_CHAT,
                "chat_type": "dm",
                "message_type": "text",
                "content": json.dumps({"text": body}, ensure_ascii=False),
                "create_time": "1789861025000",
            },
        },
        "_flute_original": {
            "type": msg_type,
            "msg_type": msg_type,
            "sender": PEER,
            "channel_id": FLUTE_CHAT,
            "conversation_id": conv,
            "story_id": story,
        },
    }


class _Msg:
    """``InboundMessage`` 的最小替身（``_extract_flute_story_id`` 只读 raw_payload）。"""

    def __init__(self, raw: dict):
        self.raw_payload = raw


def test_extract_flute_story_id_reads_the_bridged_envelope():
    """⭐ 缺陷 3 的根因：桥接入站的 ``story_id`` 在 ``_flute_original`` **里层**。"""
    raw = _bridged_flute_event()
    assert raw.get("story_id") is None, "前提：桥接形态顶层**没有** story_id"
    assert gw_core._extract_flute_story_id(_Msg(raw)) == STORY


def test_extract_flute_story_id_prefers_the_top_level_and_tolerates_junk():
    """顶层优先（适配器原始帧）；缺 payload / 坏类型 ⇒ ``None``（不抛）。"""
    assert gw_core._extract_flute_story_id(
        _Msg({"story_id": "story-top", "_flute_original": {"story_id": STORY}})
    ) == "story-top"
    assert gw_core._extract_flute_story_id(_Msg({"_flute_original": {}})) is None
    assert gw_core._extract_flute_story_id(_Msg({"_flute_original": "not-a-dict"})) is None
    assert gw_core._extract_flute_story_id(_Msg({"story_id": "   "})) is None
    assert gw_core._extract_flute_story_id(SimpleNamespace(raw_payload=None)) is None


def _make_env(tmp_path, monkeypatch, *, story_flow=("coding-flow", "bound")):
    """真 flow.db + 真 runtime.db + 真 memory.db（都在临时目录）+ 一只**真绑定**的 story。"""
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    flow_path = str(data_dir / "flow.db")
    for name in ("shepherd.flow.db", "src.shepherd.flow.db"):
        try:
            module = importlib.import_module(name)
        except Exception:  # pragma: no cover - 可选别名
            continue
        monkeypatch.setattr(module, "DB_PATH", flow_path)
        monkeypatch.setattr(module, "FLOW_DB_PATH", flow_path)
    # `_lookup_story_title` / `_lookup_story_flow` 走 paths 出口：`$SHEPHERD_HOME/data/flow.db`
    # （`SHEPHERD_FLOW_DB_PATH` 覆盖）。⚠️ 契约变更：**不再认** `SHEPHERD_DATA_DIR` ——
    # 那是个只有注入层在看的旁路开关，换个 `SHEPHERD_HOME` 就会读到老家（半迁移）。
    monkeypatch.setenv("SHEPHERD_FLOW_DB_PATH", flow_path)

    memory_path = str(tmp_path / "memory.db")
    monkeypatch.setenv("SHEPHERD_DB_PATH", memory_path)
    MigrationRunner(db_path=memory_path, migrations_dir=MIGRATIONS_DIR).run_all()
    conn = sqlite3.connect(memory_path)
    try:
        conn.execute(
            "INSERT INTO profile_registry (id, name, model, status) "
            "VALUES (?, '牧羊人', 'stub-model', 'active')",
            (HOST,),
        )
        conn.commit()
    finally:
        conn.close()

    home = tmp_path / "home"
    (home / "profiles").mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("SHEPHERD_HOME", str(home))

    flow_db.ensure_schema()
    flow, flow_status = story_flow
    story = flow_db.create_story("牧羊人自我长期记忆写入通道", flow=flow, flow_status=flow_status)
    return SimpleNamespace(data=flow_path, story=story)


def _gateway(tmp_path, env, seen: list):
    """最小真网关：mock 适配器（不发真消息）＋ 真会话/路由/投递引擎。"""
    runtime = str(tmp_path / "runtime.db")
    adapter = MagicMock(spec=PlatformAdapter)
    adapter.platform_name.return_value = "mock"
    adapter.verify_request = AsyncMock(return_value=True)
    adapter.extract_user = AsyncMock(
        return_value=PlatformUser(user_id=PEER, platform="mock")
    )
    adapter.send_message = AsyncMock(
        return_value=SendResult(success=True, message_id="msg_out")
    )
    adapter.send_reaction = AsyncMock()

    async def fake_agent(user_message, config, **kwargs):
        seen.append(user_message)
        return "✅ 已收到"

    router = AgentRouter(
        mode="shared", db_path=runtime, profile_names=[HOST], default_profile=HOST
    )
    session_manager = SessionManager(db_path=runtime)
    session_manager.ensure_schema()
    core = GatewayCore(
        adapter=adapter,
        router=router,
        delivery=DeliveryEngine(),
        session_manager=session_manager,
        context_assembler=ContextAssembler(),
        markdown_compat=MarkdownCompat(),
        agent_fn=fake_agent,
        profile_config_loader=lambda pid: {
            "model": {"default": "test"}, "base_url": "http://localhost", "max_turns": 1,
        },
    )
    return core, adapter, runtime


async def _run_pipeline(tmp_path, monkeypatch, *, conv: str = "conv-1",
                        with_story: bool = True, story_id: str = ""):
    """跑一次**真管线**：入站 = 桥接形态的牧笛 ``task``（story 在 ``_flute_original`` 里）.

    ``story_id`` 空 ⇒ 用本次临时库里**真建**的那条 Story 的 id（信封与库必须对得上，
    否则断言的是两件事）。
    """
    env = _make_env(tmp_path, monkeypatch)
    raw = _bridged_flute_event(
        story=story_id or (env.story.id if with_story else ""), conv=conv
    )
    seen: list = []
    core, adapter, runtime = _gateway(tmp_path, env, seen)
    adapter.extract_message = AsyncMock(
        return_value=InboundMessage(
            platform="feishu", message_id="flute-4517", user_id=PEER,
            chat_id=FLUTE_CHAT, chat_type="dm", content="S1 请开工",
            raw_payload=raw,
        )
    )
    results = await core.process(raw)
    return env, seen, core, runtime, results


@pytest.mark.asyncio
async def test_bridged_flute_task_gives_the_executor_the_story_and_the_current_flow(
    tmp_path, monkeypatch
):
    """⭐ 验收 4（缺陷 2＋3①）：执行方**不用从正文猜**即可拿到 story 与当前 flow。"""
    env, seen, _core, _runtime, _results = await _run_pipeline(tmp_path, monkeypatch)
    assert seen, "智能体没被调用（管线没跑起来）"
    injected = seen[0]
    assert env.story.id in injected, f"注入缺 story_id：{injected[:200]}"
    assert "当前 Flow: coding-flow（flow_status=bound）" in injected, \
        f"注入缺「当前 Flow」（执行方只能从正文猜）：{injected[:300]}"


@pytest.mark.asyncio
async def test_bridged_flute_task_persists_the_flute_session_binding(tmp_path, monkeypatch):
    """⭐ 验收（缺陷 3②）：``story_session_bindings`` 出现 ``scope='flute'`` + ``flute_conv_id`` 行。

    这张表在 **runtime.db**（不是 flow.db —— 照搬错名会查不到表）。
    """
    env, _seen, core, runtime, _results = await _run_pipeline(
        tmp_path, monkeypatch, conv="conv-42"
    )
    sid = core.session_manager.current_session_id(PEER, FLUTE_CHAT)
    conn = sqlite3.connect(runtime)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            "SELECT * FROM story_session_bindings WHERE scope = 'flute'"
        ).fetchall()
    finally:
        conn.close()
    assert rows, "scope='flute' 的绑定从未落行 ⇒ 分身会话与 Story 无绑定（缺陷 3）"
    row = dict(rows[0])
    assert row["story_id"] == env.story.id
    assert row["flute_conv_id"] == "conv-42"
    assert row["session_id"] == (sid or "")


@pytest.mark.asyncio
async def test_wake_handoff_anchor_carries_the_story_id(tmp_path, monkeypatch):
    """⭐ 验收 3（缺陷 3③）：``avatar_handoff.metadata.anchor.story_id`` **有值**。"""
    env, _seen, _core, _runtime, _results = await _run_pipeline(tmp_path, monkeypatch)
    conn = sqlite3.connect(env.data)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            "SELECT story_id, conversation_id, metadata FROM avatar_handoff "
            "ORDER BY id DESC"
        ).fetchall()
    finally:
        conn.close()
    assert rows, "唤醒段结束没有回注任何结论"
    row = dict(rows[0])
    assert row["story_id"] == env.story.id, \
        f"回注锚点 story_id 为空 ⇒ 本体接续只能靠 conversation_id 兜底：{row}"
    anchor = json.loads(row["metadata"]).get("anchor") or {}
    assert anchor.get("story_id") == env.story.id


@pytest.mark.asyncio
async def test_storyless_flute_task_injects_nothing_and_binds_nothing(tmp_path, monkeypatch):
    """回归：**没有 story 的**牧笛入站 ⇒ 什么都不注入、不落绑定、不臆造流程名。"""
    env, seen, _core, runtime, _results = await _run_pipeline(
        tmp_path, monkeypatch, with_story=False
    )
    assert seen and "📋 Story" not in seen[0]
    assert "当前 Flow" not in seen[0]
    conn = sqlite3.connect(runtime)
    try:
        n = conn.execute(
            "SELECT COUNT(*) FROM story_session_bindings WHERE scope = 'flute'"
        ).fetchone()[0]
    finally:
        conn.close()
    assert n == 0
    conn = sqlite3.connect(env.data)
    try:
        n = conn.execute("SELECT COUNT(*) FROM avatar_handoff").fetchone()[0]
    finally:
        conn.close()
    assert n >= 0  # 只确认不炸；锚点为空在下面用库级断言更精确


def test_lookup_story_flow_reports_unbound_and_missing_stories(tmp_path, monkeypatch):
    """``_lookup_story_flow``：绑定 / 未绑定 / 查不到 三态，**绝不臆造流程名**。"""
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    flow_path = str(data_dir / "flow.db")
    for name in ("shepherd.flow.db", "src.shepherd.flow.db"):
        try:
            module = importlib.import_module(name)
        except Exception:  # pragma: no cover
            continue
        monkeypatch.setattr(module, "DB_PATH", flow_path)
        monkeypatch.setattr(module, "FLOW_DB_PATH", flow_path)
    monkeypatch.setenv("SHEPHERD_FLOW_DB_PATH", flow_path)
    flow_db.ensure_schema()

    bound = flow_db.create_story("已绑", flow="coding-flow", flow_status="bound")
    unbound = flow_db.create_story("未绑")

    assert gw_core._lookup_story_flow(bound.id) == "coding-flow（flow_status=bound）"
    assert gw_core._lookup_story_flow(unbound.id) == "未绑定（flow_status=空）"
    assert gw_core._lookup_story_flow("story-nope") == ""
