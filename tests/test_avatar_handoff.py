"""分身 ↔ 本体 · 归属/署名分离 + 强制回注 + 按锚点接续（``docs/design/story-authority.md §八``）.

## 用户裁定（卡上原文要点）

    孙悟空的分身散了就散了、与本体再无关联；
    **我们的分身结束要把结论总结回本体**，而本体要**清楚知道这条来自分身**。
    ⇒ 分身消失后回的消息 = 本体收到分身的结论 ⇒ 可触发（归档 / 落卡 / 汇报 / 续推）。

## 要做的三件事（本文件逐条验收）

① **对外登记归本体**：``owner = 本体``（路由用）＋ ``by = 本体名·N号``（署名，给人看）
   —— 两者**分列**：署名拿不到回复（``牧羊人·6号`` 不是任何 agent_id / chat_id），
   归属才拿得到 ⇒ 回复**永不悬空**（2026-09-20 事故根因）。
② **分身结束强制回注**：结论四要素 ＋ **话题锚点** 落 ``avatar_handoff`` 持久收件箱；
   正常 / 挂起 / 失败**三条结束路径**都经 ``avatar_wake.deliver``（唯一调用点）。
③ **本体按锚点接续（可触发）**：认领 → 注入 → 回到原话题；无锚点 ⇒ 回落人类
   ``home_channel``（定时任务默认汇报 —— 人类本来看不到触发器）。

## 真件口径（不是「函数存在」）

* 管线级：**真** ``GatewayCore.process`` ＋ 真 ``SessionManager``/``ContextAssembler``
  ＋ 真 ``avatar_wake.wake``（**真号数**）＋ 真 ``DeliveryEngine`` ＋ 真
  ``FeishuAdapter``（只桩 HTTP 出口与鉴权）⇒ 证据落在 **DB 行** 与 **飞书请求体**。
* 消费级：``run_feishu._synthetic_handoff_event`` 用 **AST 提取真函数**跑（不抄一份
  形状 —— 抄的那份会漂移，正是本卡要防的「两处实现」）。
"""

from __future__ import annotations

import ast
import asyncio
import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
import yaml

from shepherd.flow import avatar_handoff as H
from shepherd.flow import db as flow_db
from shepherd.flow.avatar_wake import WakeResult, deliver
from shepherd.gateway import outbound_identity as OI
from shepherd.gateway import system_message_log as SML
from shepherd.gateway.adapter_base import (
    InboundMessage,
    PlatformAdapter,
    PlatformUser,
    SendResult,
)
from shepherd.gateway.core import ContextAssembler, GatewayCore, SessionManager
from shepherd.gateway.delivery import DeliveryEngine, KIND_RESPONSE
from shepherd.gateway.markdown_compat import MarkdownCompat
from shepherd.gateway.router import AgentRouter
from shepherd.migration_runner import MigrationRunner

ROOT = Path(__file__).resolve().parents[1]
GATEWAY = ROOT / "src/shepherd/gateway"
RUN_FEISHU_PY = GATEWAY / "run_feishu.py"
HANDOFF_PY = ROOT / "src/shepherd/flow/avatar_handoff.py"
WAKER_PY = ROOT / "src/shepherd/flow/avatar_wake.py"
LIFECYCLE_PY = ROOT / "src/shepherd/flow/avatar_lifecycle.py"
MIGRATIONS_DIR = str(ROOT / "src" / "shepherd" / "migrations")

HOST = "muyangren"          # 本体 agent（profile id）
HOST_NAME = "牧羊人"         # 本体显示名（来自既有 profile_registry.name）
BYLINE = "牧羊人·1号"        # 第一次唤醒的署名（号数由真唤醒分配）
HOME = "oc_home_9f1c2e"      # 本 profile 的人类 home channel
FLUTE_CHAT = "flute:dm:shepherd:muyangren:shepherd:peer-a"
PEER = "shepherd:peer-a"
BODY = "数据已复核，以本次实测为准。"
HUMAN = "ou_human1"


# ══════════════════════════════════════════════════════════════════════
# 环境夹具（照搬 ``tests/test_outbound_identity.py``：真 profile_registry 名字）
# ══════════════════════════════════════════════════════════════════════


def _rows(db_path: str, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute(sql, params).fetchall()
    finally:
        conn.close()


@pytest.fixture(autouse=True)
def _reset_identity_register():
    """寄存器是**进程级全局** ⇒ 用例之间必须复位（否则污染下一个用例）。"""
    OI.clear()
    yield
    OI.clear()


@pytest.fixture
def env(tmp_path, monkeypatch):
    """临时 flow.db ＋ 临时 memory.db（含 ``profile_registry``）＋ 临时 SHEPHERD_HOME。"""
    flow_path = str(tmp_path / "flow.db")
    monkeypatch.setattr(flow_db, "DB_PATH", flow_path)
    monkeypatch.setattr(flow_db, "FLOW_DB_PATH", flow_path)

    memory_path = str(tmp_path / "memory.db")
    monkeypatch.setenv("SHEPHERD_DB_PATH", memory_path)
    MigrationRunner(db_path=memory_path, migrations_dir=MIGRATIONS_DIR).run_all()
    conn = sqlite3.connect(memory_path)
    try:
        conn.execute(
            "INSERT INTO profile_registry (id, name, model, status) "
            "VALUES (?, ?, 'stub-model', 'active')",
            (HOST, HOST_NAME),
        )
        conn.commit()
    finally:
        conn.close()

    home = tmp_path / "home"
    (home / "profiles").mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("SHEPHERD_HOME", str(home))

    flow_db.ensure_schema()
    return SimpleNamespace(flow=flow_path, memory=memory_path, home=home, tmp=tmp_path)


def _fake_async_client(captured: list[dict]):
    """假 ``httpx.AsyncClient``：只把**真适配器**组好的请求原样截下来。"""

    class _Resp:
        status_code = 200
        text = ""

        def json(self):
            return {"code": 0, "data": {"message_id": f"om_{len(captured)}"}}

    class _Client:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, **kwargs):
            captured.append({"url": url, **kwargs})
            return _Resp()

    return _Client


@pytest.fixture
def real_feishu_egress(monkeypatch):
    """真 ``FeishuAdapter`` ＋ 桩 HTTP（token 也桩掉）—— 证据在 **HTTP 请求体**上。"""
    from shepherd.gateway import feishu_adapter as fa

    captured: list[dict] = []

    async def _stub_token(app_id: str, app_secret: str) -> str:
        return "t-stub"

    monkeypatch.setattr(fa, "_fetch_tenant_token", _stub_token)
    monkeypatch.setattr(fa.httpx, "AsyncClient", _fake_async_client(captured))
    return fa.FeishuAdapter("cli_stub", "secret_stub"), captured


def _visible_text(payload: dict) -> str:
    """从**飞书请求体**里取出「人类真正看到的那段字」（post+md / text 两种形态）。"""
    body = json.loads(payload["content"])
    if payload["msg_type"] == "post":
        return body["zh_cn"]["content"][0][0]["text"]
    return body["text"]


def _message_sends(captured: list[dict]) -> list[dict]:
    """只留「发消息」的请求（reaction 回执与本卡无关，滤掉）。"""
    return [
        c for c in captured
        if "/im/v1/messages" in c["url"] and "/reactions" not in c["url"]
    ]


# ══════════════════════════════════════════════════════════════════════
# 真管线夹具（真唤醒 = 真号数 · 真适配器 = 真请求体）
# ══════════════════════════════════════════════════════════════════════


def _bridged_flute_event(msg_type: str = "task", *, conv: str = "conv-1",
                         story: str = "story-x", message_id: str = "flute-4429") -> dict:
    """牧笛帧桥成**飞书形态**后的 ``raw_request``（与 run_feishu 组装同形）。

    ⚠️ 与真桥接逐字对齐：``story_id`` 由桥接层**拼进正文**（``[story_id: …]``），
    ``_flute_original`` 原样带上牧笛载荷（见 ``run_feishu._on_flute_message``）。
    """
    body = f"[story_id: {story}] {BODY}" if story else BODY
    return {
        "event": {
            "type": "flute_message",
            "sender": {"sender_id": {"open_id": PEER}, "sender_type": "user"},
            "message": {
                "message_id": message_id,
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


def _human_event(text: str = "在吗？", message_id: str = "om_human_1") -> dict:
    """真人飞书入站（**人类通道**：不唤醒、无号）。"""
    return {
        "event": {
            "type": "im.message.receive_v1",
            "sender": {"sender_id": {"open_id": HUMAN}, "sender_type": "user"},
            "message": {
                "message_id": message_id,
                "chat_id": HOME,
                "chat_type": "p2p",
                "message_type": "text",
                "content": json.dumps({"text": text}, ensure_ascii=False),
                "create_time": "1789861025000",
            },
        }
    }


@pytest.fixture
def feishu_harness(env, tmp_path, real_feishu_egress):
    """真 ``GatewayCore`` ＋ 真飞书适配器 ＋ 真唤醒（真号数）＋ 假 agent 推理。

    ``profile_config_loader`` 提供**本 profile 的 home channel**（跨平台回落 / 接续
    汇报的落点，取值路径与生产一致：``deployment.home_channel.feishu_chat_id``）。
    """
    adapter, captured = real_feishu_egress

    router = AgentRouter(
        mode="shared", db_path=str(tmp_path / "router.db"),
        profile_names=[HOST], default_profile=HOST,
    )

    async def fake_agent(user_message, config, **kwargs):
        return f"✅ {BODY}"

    def fake_config_loader(profile_id):
        return {
            "deployment": {"home_channel": {"feishu_chat_id": HOME}},
            "model": {"default": "test"},
            "base_url": "http://localhost",
            "max_turns": 1,
        }

    core = GatewayCore(
        adapter=adapter,
        router=router,
        delivery=DeliveryEngine(),
        # 真会话管理器（落库 ⇒ 记忆闸门才跑得起来：它要 ≥2 条消息）
        session_manager=_session_manager(tmp_path),
        context_assembler=ContextAssembler(),
        markdown_compat=MarkdownCompat(),
        agent_fn=fake_agent,
        profile_config_loader=fake_config_loader,
    )
    ns = SimpleNamespace(core=core, adapter=adapter, captured=captured, router=router)
    ns.session_manager = core.session_manager
    return ns


def _session_manager(tmp_path) -> SessionManager:
    """真 ``SessionManager`` 落**临时** runtime.db（绝不碰生产 runtime.db）。"""
    sm = SessionManager(db_path=str(tmp_path / "runtime.db"))
    sm.ensure_schema()
    return sm


# ══════════════════════════════════════════════════════════════════════
# ① 归属 ≠ 署名（卡片 ①）
# ══════════════════════════════════════════════════════════════════════


class TestOwnerIsNotByline:

    def test_two_registers_are_independent(self, env):
        """⭐ 署名给人类看、归属给路由用 —— 同一个分身，两个值。"""
        OI.bind_host(HOST)
        OI.set_avatar(HOST, 6)
        assert OI.by() == "牧羊人·6号", "署名丢了（人类看不出是几号）"
        assert OI.owner() == HOST, "归属被写成带号的署名 ⇒ 回复会投给一个不存在的地址"
        assert OI.identity() == {"owner": HOST, "by": "牧羊人·6号"}
        print(f"\n[实测] 分身出站：署名={OI.by()!r} 归属={OI.owner()!r}")

    def test_segment_end_clears_byline_only(self, env):
        """唤醒段结束 ⇒ 清**署名**，但**归属还在**（那条牧笛回包仍属于同一个本体）。"""
        OI.bind_host(HOST)
        OI.set_avatar(HOST, 6)
        OI.clear()
        assert OI.by() == "", "署名没清 ⇒ 号数会染到后面的消息"
        assert OI.owner() == HOST, "归属被一起清掉 ⇒ 段后的消息变成**无主**的（回复悬空）"

    def test_byline_failure_never_loses_the_owner(self, env, monkeypatch):
        """名字解析不出来 ⇒ ``by=""``（可发现的缺失），但归属**照样**是本体。"""
        from shepherd.flow import avatar as avatar_mod

        def _boom(*a, **kw):
            raise RuntimeError("registry down")

        monkeypatch.setattr(avatar_mod, "avatar_name", _boom)
        OI.bind_host(HOST)
        assert OI.set_avatar(HOST, 6) == ""
        assert OI.by() == ""
        assert OI.owner() == HOST, "「号数查不到」不该把消息变成**无主**的"

    def test_registry_rows_carry_both_and_route_by_owner(self, env):
        """⭐ 对外登记：``owner = 本体`` / ``by = 署名``；**路由取 owner**（不是署名）。"""
        OI.bind_host(HOST)
        OI.set_avatar(HOST, 6)

        class _Adapter:
            def platform_name(self):
                return "feishu"

        engine = DeliveryEngine()
        engine._note_system_message(
            _Adapter(), HOME, KIND_RESPONSE, BODY,
            [SendResult(success=True, message_id="om_out_1")],
        )

        row = SML.lookup("om_out_1")
        assert row is not None, "出站没登记 ⇒ 人类回复这条时无从知道归谁"
        assert row["owner"] == HOST, f"登记归了带号的署名：{row['owner']!r}"
        assert row["by"] == "牧羊人·6号", "登记缺署名 ⇒ 人类看不出几号发的"
        # 路由/审计按 owner 查 ⇒ 拿到的是**本体**（可寻址），不是 ``牧羊人·6号``
        assert SML.ownership_of("om_out_1")["owner"] == HOST
        print(f"\n[实测] 出站登记：owner={row['owner']!r} by={row['by']!r} "
              f"（路由用 owner ⇒ 不悬空）")


# ══════════════════════════════════════════════════════════════════════
# ② 分身结束 ⇒ 强制回注（卡片 ②）
# ══════════════════════════════════════════════════════════════════════


def _wake(agent: str = HOST, number: int = 6, scene: str = "flute:scene-1",
          waker: str = "flute", outcome: str = "applied") -> WakeResult:
    return WakeResult(
        session_id=scene, waker=waker, agent=agent, source=PEER,
        story_id="story-a7ebb644", scope="flute", flute_conv_id="conv-1",
        outcome=outcome, number=number,
        payload={
            "message_id": "flute-4429", "chat_id": FLUTE_CHAT,
            "conversation_id": "conv-1", "sender": PEER, "flute_type": "task",
        },
    )


@pytest.mark.parametrize(
    "failed,mode,note,expect",
    [
        (False, "release", "", "ok"),
        (True, "", "gateway processing failed", "failed"),
        (False, "suspend", "suspend: pending approval", "suspend"),
    ],
)
def test_deliver_records_handoff_on_every_end_path(env, failed, mode, note, expect):
    """⭐ 三条结束路径（正常 / 失败 / 挂起）都经 ``deliver`` ⇒ 一条都不能漏。

    「只在成功时回注」= 失败的活**静默消失**（猴毛散了、经验也跟着散）。
    """
    scene = f"flute:{expect}"
    deliver(_wake(scene=scene), failed=failed, mode=mode, note=note, summary=BODY)

    rec = H.lookup_by_scene(scene)
    assert rec is not None, f"结束路径 {expect} 没有回注 ⇒ 那条结论蒸发了"
    assert rec["outcome"] == expect
    assert rec["owner"] == HOST and rec["by"] == "牧羊人·6号"
    assert rec["failed"] == (1 if failed else 0)
    print(f"\n[实测] {expect} 路径回注：{rec['result']}")


def test_handoff_has_four_elements_and_topic_anchors(env):
    """⭐ 结论**四要素** ＋ **话题锚点**（本体据此回到原话题，不接错）。"""
    deliver(_wake(scene="flute:anchors"), summary=BODY)

    rec = H.lookup_by_scene("flute:anchors")
    assert rec["did"], "① 做了什么 缺失"
    assert rec["result"], "② 结果 缺失"
    assert rec["todo"], "③ 待办 缺失（有 Story 未了结 ⇒ 必须说）"
    # ④ 三态：交付那一刻**还判不出来**（记忆闸门没跑）⇒ 未判，**不许**拿 False 冒充
    assert rec["needs_archive"] is None, "拿 False 冒充「不用归档」⇒ 经验白丢"
    assert rec["bugs"] == [], "⑤ 是否发现 bug 缺失（无 bug 也要**明确**说无）"
    # 锚点三件套（最精确优先）
    assert rec["issue_id"] == "story-a7ebb644"
    assert rec["conversation_id"] == "conv-1"
    assert rec["message_id"] == "flute-4429"

    summary = rec["summary"]
    for marker in ("① 做了什么", "② 结果", "③ 待办", "④ 是否需经验归档", "⑤ 是否发现 bug",
                   "📌 话题锚点", "🧭 来源"):
        assert marker in summary, f"人类可读结论缺 {marker}"
    assert "牧羊人·6号" in summary and "未判" in summary
    print("\n[实测] 本体收到的回注结论：\n" + summary)


def test_handoff_carries_scene_id_and_runtime_session_id(env):
    """#461-A · 回注文本 / metadata 同时给出**两个指针**：现场 id 与 runtime 会话 id.

    宿主据此直接定位那次真实会话；旧行没有 runtime id 时保持现有文案（只给现场 id）。
    """
    awakening = _wake(scene="flute:gw-scene-1")
    awakening.gateway_session_id = "rt-session-77"
    deliver(awakening, summary=BODY)

    rec = H.lookup_by_scene("flute:gw-scene-1")
    assert rec is not None
    # metadata：机器可读指针
    assert rec["metadata"]["gateway_session_id"] == "rt-session-77"
    # summary（人类可读结论）：现场 id + runtime 会话 id 同在
    assert "现场 flute:gw-scene-1" in rec["summary"]
    assert "runtime 会话 rt-session-77" in rec["summary"]
    # 接续注入文案同样带两项指针
    text = H.build_continuation(rec, home_channel=HOME)
    assert "现场 flute:gw-scene-1" in text
    assert "runtime 会话 rt-session-77" in text

    # 按现场 id 的既有 lookup 保持兼容（幂等键没变）
    assert rec["scene_id"] == "flute:gw-scene-1"


def test_handoff_without_runtime_session_id_keeps_scene_pointer_only(env):
    """未提供 runtime 会话 id（旧数据 / cron / internal）⇒ 只给现场 id，不伪造."""
    deliver(_wake(scene="cron:no-runtime-id"), summary=BODY)
    rec = H.lookup_by_scene("cron:no-runtime-id")
    assert rec is not None
    assert "gateway_session_id" not in rec["metadata"]
    assert "现场 cron:no-runtime-id" in rec["summary"]
    assert "runtime 会话" not in rec["summary"]
    text = H.build_continuation(rec, home_channel=HOME)
    assert "现场 cron:no-runtime-id" in text and "runtime 会话" not in text


def test_late_verdict_backfills_the_same_record(env):
    """④「是否需经验归档」的判据（记忆闸门）在交付**之后**才到 ⇒ 补写同一条。"""
    hid = deliver(_wake(scene="flute:late"), summary=BODY)
    assert hid == []  # deliver 的返回值是 C3 结束结果（不夹带收件箱 id）
    rec = H.lookup_by_scene("flute:late")
    assert rec["needs_archive"] is None

    assert H.set_verdict(rec["id"], needs_archive=True,
                         archive_evidence="记忆闸门：沉淀 2 条 / 重复 0 条 / 过滤 0 条")
    after = H.lookup_by_scene("flute:late")
    assert after["needs_archive"] is True
    assert "沉淀 2 条" in after["metadata"]["archive_evidence"]
    assert "沉淀 2 条" in after["summary"], "补判没进人类可读结论"


def test_no_incarnation_is_still_a_conclusion(env):
    """**没有具现**（推迟 / 关闭 / 拒绝）也留一条 —— 「任务没丢」必须让本体知道。"""
    deliver(_wake(scene="flute:deferred", number=0, outcome="deferred"),
            failed=False, summary="")
    rec = H.lookup_by_scene("flute:deferred")
    assert rec is not None and rec["outcome"] == "empty"
    assert rec["by"] == "" and rec["owner"] == HOST, "无分身 ⇒ 无号，但归属仍是本体"
    assert "重新派活" in rec["todo"], "没说清「任务本身没丢」"


def test_handoff_is_idempotent_per_scene(env):
    """同一现场重复交付 ⇒ **只留一条**（否则本体被同一条结论反复注入 = 刷屏）。"""
    first = deliver(_wake(scene="flute:dup"), summary=BODY)
    second = deliver(_wake(scene="flute:dup"), summary="再交一次")
    assert first == second == []
    assert H.pending_count(HOST) == 1

    scene_id_col = _rows(env.flow, "SELECT COUNT(*) AS n FROM avatar_handoff WHERE scene_id='flute:dup'")
    assert scene_id_col[0]["n"] == 1


def test_handoff_without_owner_is_refused(env):
    """🅾 没有归属的记录**没人消费** = 又一条悬空的消息 ⇒ 一律拒收（但不抛）。"""
    aw = _wake(scene="flute:noowner")
    aw.agent = ""
    assert deliver(aw, failed=False, summary=BODY) == []
    assert H.lookup_by_scene("flute:noowner") is None


def test_handoff_failure_never_breaks_the_delivery(env, monkeypatch, caplog):
    """⭐ 回注是**旁路**：它坏了，交付该成功还是成功 —— 但**绝不静默**（ERROR）。"""

    def _boom(*a, **kw):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(H, "record_from_delivery", _boom)
    with caplog.at_level("ERROR", logger="shepherd.flow.avatar_wake"):
        assert deliver(_wake(scene="flute:boom"), failed=False, summary=BODY) == []
    assert any("回注本体收件箱失败" in str(r.msg) for r in caplog.records), \
        "回注坏了却一声不吭 ⇒ 结论丢了没人知道"


# ══════════════════════════════════════════════════════════════════════
# ②/③ 管线级：真唤醒（真号数）→ 回注 + 署名可见 + 归属可路由
# ══════════════════════════════════════════════════════════════════════


class TestScenarioAThroughRealPipeline:

    @pytest.mark.asyncio
    async def test_avatar_wake_records_handoff_for_the_host(self, feishu_harness, env, capsys):
        """⭐ 场景 A：牧笛入站 → 唤醒分身（真号数 1）→ 结束 ⇒ **本体收到结论**。

        **A2A 契约（issue #107）**：牧笛回包是 A2A 回合 ⇒ **不得**改道进本体飞书
        home channel（隐式回落对人不可见）—— 结论经回注收件箱交给本体，人类可见
        路径只走显式协议 closure。证据：飞书**零请求** + 回注 1 条。
        """
        # 脉络锚点：真绑一条 Story 到本会话（生产里由桥接层的 _ensure_story 绑定 ——
        # 唤醒时 ``session_story_id`` 就是这么拿到脉络的）
        sid = feishu_harness.session_manager.get_or_create(
            user_id=PEER, chat_id=FLUTE_CHAT, chat_type="dm", profile_id="",
        )
        assert feishu_harness.session_manager.bind_story(
            "story-x", sid, profile_id=HOST, scope="flute", flute_conv_id="conv-1",
        )

        results = await feishu_harness.core.process(_bridged_flute_event())
        capsys.readouterr()

        assert len(results) == 1
        assert results[0]["outbound_identity"] == BYLINE
        assert results[0]["outbound_owner"] == HOST, "归属没随成果交回调用方"

        # ── 回注落库（真唤醒的真号数）──
        recs = H.list_handoffs(owner=HOST)
        assert len(recs) == 1, f"唤醒结束没有回注：{recs}"
        rec = recs[0]
        assert rec["number"] == 1 and rec["by"] == BYLINE
        assert rec["owner"] == HOST
        # 锚点：脉络（session 提供）+ 跨体系会话 + 原始 msg（载荷提供）
        assert rec["issue_id"] == "story-x", f"锚点丢了：{dict(rec)}"
        assert rec["conversation_id"] == "conv-1" and rec["message_id"] == "flute-4429"
        assert rec["waker"] == "flute"
        # 记忆闸门没跑 ⇒ 未判（**不是**「不用归档」）
        assert rec["needs_archive"] is None

        # ── A2A 契约（issue #107）：牧笛回包**不得**改道进本体 home channel ──
        sends = _message_sends(feishu_harness.captured)
        assert sends == [], f"A2A 回包漏进了人类 home channel：{sends}"
        print(f"\n[实测] 分身（{BYLINE}）结束 ⇒ 本体收到的结论：\n{rec['summary']}")

        # ── 出站登记：署名给人看、归属给路由 ⇒ 回复回到本体，不悬空 ──
        from shepherd.gateway.adapter_base import SendResult as _SR

        OI.bind_host(HOST)
        OI.set_avatar(HOST, 1)
        feishu_harness.core.delivery._note_system_message(
            feishu_harness.adapter, HOME, KIND_RESPONSE, BODY,
            [_SR(success=True, message_id="om_route_1")],
        )
        routed = SML.ownership_of("om_route_1")
        assert routed == {"owner": HOST, "by": BYLINE}, f"登记错位：{routed}"
        print(f"\n[实测] 登记 → 路由归属 {routed['owner']!r}（署名 {routed['by']!r}）")

    @pytest.mark.asyncio
    async def test_archive_verdict_comes_from_the_memory_gate(self, feishu_harness, env):
        """⭐ 结论④的唯一判据 = 记忆闸门跑完后的沉淀条数（交付那一刻判不出来）。

        issue #108：A2A 回合默认不刻印 ⇒ 本用例验证「闸门跑完 ⇒ 按沉淀条数判归档」，
        需显式打开 ``memory.imprint.on_a2a`` 让闸门在牧笛回合照跑。
        """
        _write_yaml(env.home / "shared.yaml", {"memory": {"imprint": {"on_a2a": True}}})
        gate = MagicMock()

        async def _extract(**kw):
            return SimpleNamespace(
                stored=2, duplicates=0, filtered=0,
                candidates=[SimpleNamespace(predicate="p", object="o")],
            )

        gate.extract = _extract
        feishu_harness.core._memory_gate = gate

        await feishu_harness.core.process(_bridged_flute_event())
        rec = H.list_handoffs(owner=HOST)[0]
        assert rec["needs_archive"] is True, "闸门沉淀了 2 条却没判「需要归档」"
        assert "沉淀 2 条" in rec["metadata"]["archive_evidence"]
        print(f"\n[实测] 结论④补判：{rec['summary'].splitlines()[3]}")

    @pytest.mark.asyncio
    async def test_zero_stored_is_an_evidenced_negative(self, feishu_harness, env):
        """闸门跑过且 0 沉淀 ⇒ **有证据的否定**（False）；不是「没跑」的未判。

        issue #108：同上，A2A 回合默认跳过闸门 ⇒ 本用例显式打开 ``memory.imprint.on_a2a``。
        """
        _write_yaml(env.home / "shared.yaml", {"memory": {"imprint": {"on_a2a": True}}})
        gate = MagicMock()

        async def _extract(**kw):
            return SimpleNamespace(stored=0, duplicates=0, filtered=3, candidates=[])

        gate.extract = _extract
        feishu_harness.core._memory_gate = gate

        await feishu_harness.core.process(_bridged_flute_event())
        rec = H.list_handoffs(owner=HOST)[0]
        assert rec["needs_archive"] is False
        assert "不需要" in rec["summary"]


# ══════════════════════════════════════════════════════════════════════
# ③ 本体接续（可触发）：落点优先级 + 消费 + 回到人类会话
# ══════════════════════════════════════════════════════════════════════


@pytest.mark.parametrize(
    "story,conv,home,expect_kind,expect_target",
    [
        ("story-x", "conv-1", HOME, "story", "story-x"),
        ("", "conv-1", HOME, "conversation", "conv-1"),
        ("", "", HOME, "home", HOME),
        ("", "", "", "none", ""),
    ],
)
def test_continuation_target_prefers_the_most_precise_anchor(
    env, story, conv, home, expect_kind, expect_target
):
    """⭐ 按锚点精确度回落：Story → 会话 → 人类 home channel → 无处可投（**告警**）。"""
    target = H.continuation_target(
        {"story_id": story, "conversation_id": conv}, home_channel=home
    )
    assert target["kind"] == expect_kind, target
    assert target["target"] == expect_target
    assert target["reason"], "落点必须给出理由（可审计）"
    if expect_kind == "none":
        assert "告警" in target["reason"] or "无法投递" in target["reason"]


def test_continuation_briefing_tells_the_host_it_is_its_own_avatar(env):
    """注入文案必须说清：**归属是你、署名才是几号**（否则本体分不清来源）。"""
    hid = H.record_handoff(
        owner=HOST, by="牧羊人·3号", scene_id="cron:job-1", number=3,
        waker="cron", source="job-1", did="定时巡检", result="✅ 完成", todo="",
    )
    rec = H.lookup_by_scene("cron:job-1")
    text = H.build_continuation(rec, home_channel=HOME)
    assert hid and rec["id"] == hid
    assert "分身回注" in text
    assert f"归属仍是你**（{HOST}）" in text, "没说清归属是本体的"
    assert "牧羊人·3号" in text and "不是你之外的第二个人" in text
    assert "定时器" in text and "默认向人类汇报" in text, \
        "定时触发的活必须默认汇报（人类本来看不到触发器）"
    for i in ("1. **经验归档**", "2. **bug 处理**", "3. **向人类汇报**", "4. **接续事务**"):
        assert i in text, f"四类处置缺 {i}"
    print(f"\n[实测] 给本体的接续注入（定时触发）：\n{text}")


@pytest.mark.asyncio
async def test_consumer_claims_only_its_own_hosts_handoffs(env):
    """⭐ 消费 = **认领**（未读 → 已接续）：只拿本体的、只拿一次（不刷屏）。"""
    H.record_handoff(owner=HOST, by="牧羊人·1号", scene_id="flute:a", number=1,
                     waker="flute", conversation_id="conv-1", did="1", result="ok")
    H.record_handoff(owner="peer-b", by="另体·2号", scene_id="flute:b", number=2,
                     waker="flute", did="2", result="ok")

    seen: list[dict] = []
    poller = H.HandoffInboxPoller(HOST, seen.append, interval=1, claimer=f"gateway:{HOST}")

    assert await poller.poll_once() == 1
    assert len(seen) == 1 and seen[0]["owner"] == HOST
    assert await poller.poll_once() == 0, "同一条被反复注入（刷屏）"
    assert H.pending_count("peer-b") == 1, "消费了别人的结论（功劳归错本体）"
    assert H.lookup_by_scene("flute:a")["consumed"] is True


def _real_synthetic_handoff_event():
    """AST 提取 ``run_feishu._synthetic_handoff_event``（**真函数**，不抄形状）。"""
    tree = ast.parse(RUN_FEISHU_PY.read_text(encoding="utf-8"))
    picked = [
        n for n in tree.body
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
        and n.name == "_synthetic_handoff_event"
    ]
    assert picked, "run_feishu 里没有 _synthetic_handoff_event ⇒ 接续入口没了"
    module = ast.Module(body=picked, type_ignores=[])
    ast.fix_missing_locations(module)
    ns: dict = {"json": json}
    exec(compile(module, str(RUN_FEISHU_PY), "exec"), ns)
    return ns["_synthetic_handoff_event"], picked[0].lineno


@pytest.mark.asyncio
async def test_scenario_b_timer_handoff_reaches_the_human_home_channel(
    feishu_harness, env, capsys
):
    """⭐ 场景 B：**定时触发**的活干完 ⇒ 本体向人类 home channel 汇报。

    接续入口用 **真** ``run_feishu._synthetic_handoff_event`` 组装成飞书形态入站
    ⇒ 走**同一条管线**（不是另起一条注入通路）。证据 = 飞书请求体。
    """
    H.record_handoff(
        owner=HOST, by="牧羊人·4号", scene_id="cron:job-9", number=4, waker="cron",
        source="job-9", did="定时巡检 gateway", result="✅ 巡检完成：无异常",
        todo="",
    )
    rec = H.lookup_by_scene("cron:job-9")
    synth, lineno = _real_synthetic_handoff_event()
    text = H.build_continuation(rec, home_channel=HOME)
    event = synth(HUMAN, HOME, text, rec)
    print(f"\n[实测] 接续入口 = run_feishu.py:{lineno}（AST 取出真函数）")

    results = await feishu_harness.core.process(event)
    capsys.readouterr()

    assert len(results) == 1
    sends = _message_sends(feishu_harness.captured)
    assert len(sends) == 1, f"接续没有落回人类会话：{sends}"
    payload = sends[0]["json"]
    assert payload["receive_id"] == HOME, "汇报没落到人类 home channel"
    visible = _visible_text(payload)
    print("[实测] 人类 home channel 收到的汇报：\n" + visible)
    # 人类看到的这一段是本体在说 ⇒ **无号**（署名空 = 本体）
    assert not visible.startswith("牧羊人·"), "本体汇报被误加了分身署名"


@pytest.mark.asyncio
async def test_host_own_conversation_is_untouched(feishu_harness, env, capsys):
    """🅾 不回退：本体自己发起的对话 —— 无唤醒、无回注、无署名、正文逐字不变。"""
    results = await feishu_harness.core.process(_human_event())
    capsys.readouterr()

    assert len(results) == 1
    assert results[0]["outbound_identity"] == ""
    assert results[0]["outbound_owner"] == "" or results[0]["outbound_owner"] == HOST
    assert H.pending_count() == 0, "人类会话被回注了（本体自己跟自己说话）"
    assert _rows(env.flow, "SELECT COUNT(*) AS n FROM avatar_incarnations")[0]["n"] == 0

    sends = _message_sends(feishu_harness.captured)
    assert len(sends) == 1
    payload = sends[0]["json"]
    assert payload["receive_id"] == HOME
    text = _visible_text(payload)
    assert text.splitlines()[0] != "牧羊人·1号"
    assert "📨 来自" not in text, "本体自己的对话被加了来源标记（改动了原文）"
    assert BODY in text


# ══════════════════════════════════════════════════════════════════════
# 结构性证据：唯一回注调用点 / 归属绑定发生在进程启动
# ══════════════════════════════════════════════════════════════════════


def _funcs(path: Path):
    tree = ast.parse(path.read_text(encoding="utf-8"))
    return [n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]


def _calls(path: Path, func_name: str) -> set[str]:
    out: set[str] = set()
    for node in _funcs(path):
        if node.name != func_name:
            continue
        for inner in ast.walk(node):
            if isinstance(inner, ast.Call):
                f = inner.func
                out.add(f.attr if isinstance(f, ast.Attribute) else getattr(f, "id", ""))
    return out


def test_handoff_write_has_one_call_site_and_it_is_delivery():
    """⭐ 「强制」的结构性证据：回注只写在 ``deliver`` 里 ⇒ 没有调用方能漏掉。

    形态 = ``deliver`` → ``_record_handoff_best_effort``（旁路壳）→ 收件箱；
    **别的任何模块**都不许直接写收件箱（否则「只在成功时回注」会从第二处溜回来）。
    """
    writers: list[str] = []
    for path in sorted((ROOT / "src/shepherd").rglob("*.py")):
        if path == HANDOFF_PY:
            continue  # 模块自身的定义
        for node in _funcs(path):
            if "record_from_delivery" in ast.dump(node) or "record_handoff" in ast.dump(node):
                writers.append(f"{path.name}::{node.name}")
    assert sorted(writers) == [
        "avatar_wake.py::_record_handoff_best_effort", "avatar_wake.py::deliver",
    ], f"回注出现了模块外的第二个调用点 ⇒ 「强制」失效：{writers}"

    # 而那个旁路壳**只有** deliver 调它（没有第二个出口）
    callers = [
        f"{path.name}::{node.name}"
        for path in sorted((ROOT / "src/shepherd").rglob("*.py"))
        for node in _funcs(path)
        if "_record_handoff_best_effort" in _calls(path, node.name)
    ]
    assert callers == ["avatar_wake.py::deliver"], f"旁路壳被别处调用了：{callers}"
    assert "record_from_delivery" in _calls(WAKER_PY, "_record_handoff_best_effort")


def test_owner_is_bound_at_process_start():
    """归属在**进程一起来**就绑好（A1：一个网关进程 = 一个本体），永不带号。"""
    src = RUN_FEISHU_PY.read_text(encoding="utf-8")
    assert "_outbound_identity.bind_host(PROFILE)" in src, "进程启动没绑归属"
    # 每条入站再把归属绑一次（``profile_id`` 才是这条入站真正归属的本体）
    assert "bind_host" in _calls(ROOT / "src/shepherd/gateway/core.py",
                                "_wake_avatar_incarnation")


# ══════════════════════════════════════════════════════════════════════
# ⑤ 新增层「可开关 / 可摘除」（用户追加硬约束 · 上线保险）
# ══════════════════════════════════════════════════════════════════════
#
# 硬约束原文：「新增层必须能**单独关掉**（开关 或 可摘除）⇒ 出问题时关掉它即可
# 回到现状，不影响既有流程」。
#
# ⇒ 所以本节的验收口径**不是**「有没有一个布尔变量」，而是：
#   关掉之后 —— 收件箱 0 行、消费 0 条、出站登记回到接线前形态、
#   **人类看到的正文逐字不变**（既有流程没被这层改动过）。


def _write_yaml(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w") as f:
        yaml.safe_dump(data, f, allow_unicode=True)


def _set_instance_flag(home: Path, value) -> None:
    """实例层（全局默认）改开关 · Instance-level toggle."""
    _write_yaml(home / "shared.yaml", {"flow": {"avatar": {"handoff_enabled": value}}})


def _set_profile_flag(home: Path, agent: str, value) -> None:
    """Profile 层（按本体覆盖 → 灰度）· Per-agent override."""
    _write_yaml(
        home / "profiles" / agent / "profile.yaml",
        {"flow": {"avatar": {"handoff_enabled": value}}},
    )


class TestHandoffLayerIsToggleable:

    def test_default_is_on(self, env):
        """默认**开** —— 只有显式 ``false`` 才关闭（否则接完线行为就变了）。"""
        assert H.enabled() is True
        assert H.enabled(HOST) is True

    def test_off_writes_not_a_single_row(self, env):
        """⭐ 关掉 ⇒ 三条结束路径**一行都不写**（= 接线前）。"""
        _set_instance_flag(env.home, False)
        assert H.enabled(HOST) is False

        for i, (failed, mode, note) in enumerate([
            (False, "release", ""),
            (True, "", "gateway processing failed"),
            (False, "suspend", "suspend: pending approval"),
        ]):
            deliver(_wake(scene=f"flute:off{i}"), failed=failed, mode=mode,
                    note=note, summary=BODY)

        rows = _rows(env.flow, "SELECT COUNT(*) AS n FROM avatar_handoff")[0]["n"]
        assert rows == 0, f"关掉了还在写收件箱（{rows} 行）⇒ 关不干净，退回不了现状"
        assert H.pending_count(HOST) == 0
        assert H.lookup_by_scene("flute:off0") is None

    def test_off_returns_registry_to_pre_wiring_shape(self, env):
        """⭐ 出站登记**回到接线前**：登记本身照旧，只是归属/署名两列留空。"""
        _set_instance_flag(env.home, False)
        OI.bind_host(HOST)
        OI.set_avatar(HOST, 6)

        class _Adapter:
            def platform_name(self):
                return "feishu"

        DeliveryEngine()._note_system_message(
            _Adapter(), HOME, KIND_RESPONSE, BODY,
            [SendResult(success=True, message_id="om_off_1")],
        )

        row = SML.lookup("om_off_1")
        assert row is not None, "既有登记功能被开关连坐关掉了（那才是改动既有流程）"
        assert row["kind"] == KIND_RESPONSE and row["snippet"]
        assert row["owner"] == "" and row["by"] == "", \
            f"关掉后仍写了归属/署名：{dict(row)}"
        assert SML.ownership_of("om_off_1") == {"owner": "", "by": ""}

    def test_off_poller_does_not_consume(self, env):
        """⭐ 消费侧同样关得掉：线程若还在，也**绝不动**收件箱。"""
        deliver(_wake(scene="flute:parked"), summary=BODY)
        assert H.pending_count(HOST) == 1

        _set_instance_flag(env.home, False)

        def _handler(_row):
            pytest.fail("开关关掉了，消费线程还在处理结论")

        poller = H.HandoffInboxPoller(HOST, _handler, interval=0.01)
        assert asyncio.run(poller.poll_once()) == 0
        assert H.pending_count(HOST) == 1, "未读结论被关掉的那层吞了（应原样留着）"

    def test_profile_override_grays_one_host_only(self, env):
        """⭐ 可按本体灰度：全局关 × 某一只羊开 ⇒ 只有它这一只仍然回注。"""
        _set_instance_flag(env.home, False)
        _set_profile_flag(env.home, HOST, True)
        assert H.enabled(HOST) is True, "Profile 层覆盖没生效 ⇒ 灰度不可用"
        assert H.enabled("other-agent") is False

    @pytest.mark.asyncio
    async def test_off_leaves_human_visible_text_unchanged(self, feishu_harness, env):
        """⭐ 关掉后走**真管线**：既有流程（署名 / 正文 / 回落 home channel）逐字不变。

        证据落在**飞书请求体**（人类真正看到的那段字）＋ 收件箱 0 行。
        """
        _set_instance_flag(env.home, False)

        sid = feishu_harness.session_manager.get_or_create(
            user_id=PEER, chat_id=FLUTE_CHAT, chat_type="dm", profile_id="",
        )
        assert feishu_harness.session_manager.bind_story(
            "story-x", sid, profile_id=HOST, scope="flute", flute_conv_id="conv-1",
        )

        results = await feishu_harness.core.process(_bridged_flute_event())

        # ① 新增层：一行没有
        assert _rows(env.flow, "SELECT COUNT(*) AS n FROM avatar_handoff")[0]["n"] == 0

        # ② 既有流程：出站身份（docs/design/gateway.md §8.1）照旧 —— 与回注层**无关**
        assert results[0]["outbound_identity"] == BYLINE
        assert results[0]["outbound_owner"] == HOST, "归属绑定不该被开关影响（它是路由事实）"

        # ③ A2A 回包不改道人类 home channel（issue #107；开关只控回注层，不影响闸门）
        sends = _message_sends(feishu_harness.captured)
        assert sends == [], f"关掉后 A2A 回包仍漏进人类 home channel：{sends}"


# ══════════════════════════════════════════════════════════════════════
# ③ 宿主侧接续胶水 = **真函数**（不是抄一份形状的副本）
# ══════════════════════════════════════════════════════════════════════


#: 接续落点回落链用到的**模块级常量**（与函数一起提取 —— 只提函数会 ``NameError``）
WANTED_HANDOFF_CONSTS = ("_HANDOFF_FALLBACK_FLAG",)


def _real_consume_handoff():
    """AST 提取 ``run_feishu._consume_handoff`` ＋ 它的落点解析链（**真函数**）.

    四个函数一起取：接续的落点（人类 home channel / 人类门牌号 / **回落链**）
    由它们决定，只测 ``_consume_handoff`` 而把落点桩掉 = 桩掉了最该验的那一步。
    ＋ 一个模块级常量（``_HANDOFF_FALLBACK_FLAG``）—— 同一条调用链上的名字
    必须一起提（否则 ``NameError``，而这正是「只提入口」最容易漏的形态）。
    """
    wanted = ("_handoff_home_channel", "_handoff_human_user", "_handoff_landing",
              "_synthetic_handoff_event", "_consume_handoff")
    tree = ast.parse(RUN_FEISHU_PY.read_text(encoding="utf-8"))
    consts = [
        n for n in tree.body
        if isinstance(n, ast.Assign)
        and any(getattr(t, "id", "") in WANTED_HANDOFF_CONSTS for t in n.targets)
    ]
    got_consts = [getattr(t, "id", "") for n in consts for t in n.targets]
    assert got_consts == list(WANTED_HANDOFF_CONSTS), \
        f"run_feishu 里少了接续落点的开关常量：{got_consts}"
    picked = [
        n for n in tree.body
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name in wanted
    ]
    assert [n.name for n in picked] == list(wanted), \
        f"run_feishu 里少了接续入口：{[n.name for n in picked]}"
    module = ast.Module(body=consts + picked, type_ignores=[])
    ast.fix_missing_locations(module)
    ns: dict = {"json": json}
    exec(compile(module, str(RUN_FEISHU_PY), "exec"), ns)
    lineno = [n for n in picked if n.name == "_consume_handoff"][0].lineno
    return ns, ns["_consume_handoff"], lineno


def _landing_harness(ns, *, allowed, home=HOME):
    """把**真** ``_consume_handoff`` 接到桩网关上，返回 ``(processed, ns)``.

    桩只给「真函数取不到的东西」（PROFILE / profile 配置 / allowed_users /
    ``_run_async`` / ``gateway``）—— **不桩**落点解析链（那正是被测的那一步）。
    """
    processed: list[dict] = []

    class _GW:
        async def process(self, event):
            processed.append(event)
            return [{"response": "已接续"}]

    deployment: dict = {}
    if home:
        deployment = {"home_channel": {"feishu_chat_id": home}}
    ns.update({
        "PROFILE": HOST,
        "_profile_config": {"deployment": deployment},
        "_get_allowed_users": lambda: list(allowed),
        "_run_async": lambda coro, *a, **kw: asyncio.run(coro),
        "gateway": _GW(),
    })
    return processed, ns



def test_real_consume_glue_hands_the_conclusion_to_this_host_only(env):
    """⭐ 宿主胶水（真函数）：**只接自己本体的结论**、按锚点落回**人类那条会话**。

    这一段是「回复悬空」与「接错话题」最容易复发的地方 ⇒ 必须跑真函数，
    且证据落在**交回管线的那个入站事件**上（不是日志）。
    """
    ns, consume, lineno = _real_consume_handoff()

    processed: list[dict] = []

    class _GW:
        async def process(self, event):
            processed.append(event)
            return [{"response": "已接续"}]

    def _run_async(coro, *a, **kw):
        return asyncio.run(coro)

    ns.update({
        "PROFILE": HOST,
        "_profile_config": {
            "deployment": {"home_channel": {"feishu_chat_id": HOME}},
        },
        "_get_allowed_users": lambda: [HUMAN],
        "_run_async": _run_async,
        "gateway": _GW(),
    })

    H.record_handoff(
        owner=HOST, by="牧羊人·1号", scene_id="flute:consume", number=1,
        waker="flute", story_id="story-x", conversation_id="conv-1",
        message_id="flute-4429", did="发消息给对端", result="✅ 已回",
        note="分身结束",
    )
    mine = H.lookup_by_scene("flute:consume")
    consume(mine)

    assert len(processed) == 1, "本体的结论没被交回管线"
    event = processed[0]["event"]
    assert event["message"]["chat_id"] == HOME, "接续没落回人类那条会话（另起了会话 = 自说自话）"
    assert event["sender"]["sender_id"]["open_id"] == HUMAN, "会话键不对 ⇒ 接不回原话题"
    text = json.loads(event["message"]["content"])["text"]
    assert "📌 话题锚点" in text and "story-x" in text, "接续文案丢了话题锚点"
    assert "分身" in text, "本体不知道这条来自自己的分身"
    print(f"\n[实测] 接续胶水 = run_feishu.py:{lineno}（AST 取出真函数）"
          f"\n[实测] 交回管线的入站：chat={event['message']['chat_id']}")

    # 别人的结论不进本进程（各自本体各自消费）
    H.record_handoff(owner="peer-b", by="另体·2号", scene_id="flute:other", number=2,
                     waker="flute", did="别的事", result="ok")
    consume(H.lookup_by_scene("flute:other"))
    assert len(processed) == 1, "消费了别的本体的结论（功劳归错本体）"


# ══════════════════════════════════════════════════════════════════════
# ④ 接续落点的**回落链**（docs/design/gateway.md §8.2 ②）—— 「上线即失效」的修复
#
# 现状（实测原文 · 牧羊人两次核查 18:11:42）::
#
#     [handoff] consume id=2 owner=… by=…·8号
#     [handoff] 无法接续 id=2 human=未配 allowed_users target=conversation
#
# 根因：``run_feishu._handoff_human_user()`` 读 ``deployment.feishu.allowed_users``
# —— 现网默认 profile **没配**该字段 ⇒ 永远取不到人类门牌号 ⇒ 接续 **100% 失败**
# ⇒ 「分身结论自动回流本体」在新功能上线当天就是坏的（仍要人类手动引用）。
#
# 裁定（设计评审）：**加代码回退**（不是「让用户去配」）—— 未配 ⇒ 回落到
# ``deployment.home_channel.feishu_chat_id``（= 该智能体对人类说话的默认会话）；
# 回落也不可用 ⇒ **告警**（不静默）。可开关：``flow.avatar.handoff_channel_fallback``。
# ══════════════════════════════════════════════════════════════════════


def _set_landing_flag(home: Path, agent: str, value) -> None:
    """Profile 层改**回落链**开关（与 ``handoff_enabled`` 同文件不同键 ⇒ 合并写）."""
    path = home / "profiles" / agent / "profile.yaml"
    data: dict = {}
    if path.exists():
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    data.setdefault("flow", {}).setdefault("avatar", {})["handoff_channel_fallback"] = value
    _write_yaml(path, data)


def _record(env, scene: str, **kw) -> dict:
    """写一条**本 profile** 的回注结论（幂等键 = 现场 id）."""
    H.record_handoff(
        owner=HOST, by="牧羊人·8号", scene_id=scene, number=8, waker="flute",
        story_id="story-x", conversation_id="conv-1", message_id="flute-4432",
        did="复核数据", result="已回", note="分身结束", **kw,
    )
    return H.lookup_by_scene(scene)


class TestHandoffLandingFallback:

    def test_unset_allowed_users_falls_back_to_home_channel(self, env, capsys):
        """⭐ ``allowed_users`` 未配 ⇒ 接续**成功**（回落到 home_channel，贴日志）."""
        ns, consume, lineno = _real_consume_handoff()
        processed, ns = _landing_harness(ns, allowed=[])

        consume(_record(env, "flute:fallback"))

        out = capsys.readouterr().out
        assert len(processed) == 1, (
            "接续仍然失败（回落到 home_channel 没生效）—— 这正是「上线即失效」\n" + out
        )
        event = processed[0]["event"]
        assert event["message"]["chat_id"] == HOME, "没落到 home_channel"
        assert event["sender"]["sender_id"]["open_id"] == HOME, \
            "会话键必须是**会话自己**（不伪造一个不存在的 open_id）"
        text = json.loads(event["message"]["content"])["text"]
        assert "话题锚点" in text and "story-x" in text, "接续文案丢了话题锚点"
        assert "[handoff] landing id=" in out and "source=home_channel 回落" in out, \
            f"回落没有留痕（运维看不到这条走了哪条链）：\n{out}"
        assert "session_key=chat_scoped" in out
        print(f"\n[实测] 接续落点回落 = run_feishu.py:{lineno}（AST 取出真函数）")
        print(f"[实测] 日志原文:\n{out.strip()}")
        print(f"[实测] 交回管线的入站：chat={event['message']['chat_id']} "
              f"open_id={event['sender']['sender_id']['open_id']}")

    def test_configured_allowed_users_behaviour_is_unchanged(self, env, capsys):
        """``allowed_users`` **已配** ⇒ 行为逐字不变（落人类那条会话 ＋ 人类 open_id）."""
        ns, consume, _ = _real_consume_handoff()
        processed, ns = _landing_harness(ns, allowed=[HUMAN])

        consume(_record(env, "flute:configured"))

        out = capsys.readouterr().out
        assert len(processed) == 1
        event = processed[0]["event"]
        assert event["message"]["chat_id"] == HOME
        assert event["sender"]["sender_id"]["open_id"] == HUMAN
        assert "source=allowed_users" in out and "session_key=human_open_id" in out
        print(f"\n[实测] 已配 allowed_users（行为不变）:\n{out.strip()}")

    def test_nowhere_to_land_still_alerts(self, env, capsys):
        """两处都没有（未配 allowed_users ＋ 未配 home_channel）⇒ **告警，不静默**."""
        ns, consume, _ = _real_consume_handoff()
        processed, ns = _landing_harness(ns, allowed=[], home="")

        consume(_record(env, "flute:nowhere"))

        out = capsys.readouterr().out
        assert processed == [], "无处可投却仍交回了管线（投给了一个不存在的会话）"
        assert "[handoff] 无法接续" in out.replace("⚠️ ", ""), f"没告警：\n{out}"
        assert "home_channel=未配" in out
        print(f"\n[实测] 无处可投的告警原文:\n{out.strip()}")

    def test_fallback_is_toggleable_off(self, env, capsys):
        """关掉回落链 ⇒ **回到接线前**：未配即告警、不接续（可单独摘除）."""
        _set_landing_flag(env.home, HOST, False)
        ns, consume, _ = _real_consume_handoff()
        processed, ns = _landing_harness(ns, allowed=[])

        consume(_record(env, "flute:flagoff"))

        out = capsys.readouterr().out
        assert processed == [], "开关关掉了仍然走回落链"
        assert "无法接续" in out, f"关掉后没回到「未配即告警」的接线前形态：\n{out}"
        assert "source=home_channel 回落" in out or "chat=不可用" in out
        print(f"\n[实测] 回落链关闭（接线前形态）:\n{out.strip()}")

    def test_flag_defaults_to_on_in_default_config(self, env):
        """默认值**只写在** ``config_loader.DEFAULT_CONFIG``（单一真源），默认开."""
        config_loader = __import__("shepherd.config_loader", fromlist=["x"])

        flag = _real_consume_handoff()[0]["_HANDOFF_FALLBACK_FLAG"]
        assert flag == "flow.avatar.handoff_channel_fallback"
        assert config_loader.load_feature_flag(flag, agent=HOST) is True
        node = config_loader.DEFAULT_CONFIG
        for part in flag.split("."):
            node = node[part]
        assert node is True, "默认值没写进 DEFAULT_CONFIG（开关读取会 ValueError）"
