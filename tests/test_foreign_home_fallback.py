"""跨平台回落 home channel 测试（docs/design/gateway.md §8.2）· Cross-platform fallback.

**现状（本卡要修的东西）**：400 已修（``630f1da``），判据也对了 —— 但跨平台入站
（牧笛 → 飞书网关）的答话变成了「**只跳过、不回落**」（某智能体 B 网关 2026-09-20 08:22
实测原文）::

    [gateway] skip agent response delivery: channel 'flute:dm:shepherd:muyangren:shepherd:agent-b'
              belongs to platform 'flute', not 'feishu' — caller owns delivery
    [gateway] skip memory-gate feedback delivery: … belongs to platform 'flute' … — caller owns delivery

⇒ 400 没了，**人类却仍然看不见**。用户裁定：「**将牧笛的消息同步到飞书这边来**」。

**本卡**：把「判据」（这条通道归谁）与「去向」（人怎么看到）**拆开** ——

* ``own=True``  ⇒ 照旧投原通道（真人飞书 / CLI，**逐字不变**）；
* ``own=False`` ⇒ **不投原通道**（牧笛 id 当飞书 ``receive_id`` 必 400），改投
  该 profile 的 ``deployment.home_channel.feishu_chat_id``（某智能体 B =
  ``oc_TEST_PEER_HOME``），正文带**来源标记**，并**留痕**；
* home_channel 也没配（或本层适配器不是飞书）⇒ 才允许 skip，且**必须告警**。

**来源标记 ≠ 出站身份前缀**（前者=从哪儿来，后者=哪一号在说）—— 两者都要有，
顺序：身份前缀自成一行在最上、来源标记紧随其后、正文逐字不变。

**真件口径**：本文件跑**真** ``GatewayCore._process_for_profile`` /
``_run_processing_pipeline`` ＋ **真** ``DeliveryEngine`` ＋ **真** ``FeishuAdapter``
（只桩掉 HTTP 出口与 token）—— 证据落在 **飞书请求体**（``receive_id`` +
人类真正看到的那段字）上，不是模块内部变量。判据本体（``_adapter_owns_channel``）
的完整矩阵仍在 ``tests/test_channel_scoped_delivery.py``。

**🔴 A2A 闸门（issue #107）**：回落只对**真正的跨平台入站**（微信等非牧笛、非本层
适配器的平台）成立。牧笛总线来的消息是 **A2A 回合**（对端是另一个智能体）—— A2A
的产出只以显式协议 closure 返回给对端，**绝不改道 human home channel**（含
agent 正文 / CoT / memory-gate feedback / review 回执，所有 kind 一律不投）。
验收 ③：即使帧里的 ``origin`` 不以 ``flute:`` 开头，也不得改道 —— 角度取
轴于入站平台/对端（``_inbound_is_a2a`` 复用 ``status.origin_is_agent``）。
本文件同时钉住：A2A 闸门（零飞书请求 + 留痕）与真实跨平台回落（逐字不变）。
"""

from __future__ import annotations

import json
import os
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from shepherd.gateway import outbound_identity as OI  # noqa: E402
from shepherd.gateway.adapter_base import (  # noqa: E402
    InboundMessage,
    PlatformAdapter,
    PlatformUser,
    SendResult,
)
from shepherd.gateway.core import (  # noqa: E402
    GatewayCore,
    SessionManager,
    _fallback_source_mark,
    _flute_peer,
    _inbound_is_a2a,
)
from shepherd.gateway.delivery import (  # noqa: E402
    KIND_FRAMEWORK_EVENT,
    KIND_RESPONSE,
    DeliveryEngine,
)
from shepherd.gateway.markdown_compat import MarkdownCompat  # noqa: E402

# ── 现场常量（形状与 run_feishu._on_flute_message 组装的一致）───────────────
FLUTE_CHAT = "dm:shepherd:muyangren:shepherd:agent-b"
BRIDGED_FLUTE_CHAT = f"flute:{FLUTE_CHAT}"
PEER = "shepherd:muyangren"
#: 某智能体 B ``~/.shepherd/profiles/agent-b/profile.yaml`` 的
#: ``deployment.home_channel.feishu_chat_id``（单一真源）
PEER_HOME = "oc_TEST_PEER_HOME"
#: 另一个 profile（牧羊人）的 home channel —— 用来证明「回落的是**本** profile 的」
MUYANGREN_HOME = "oc_TEST_HUMAN_CHAT"
FEISHU_HUMAN_CHAT = "oc_human_9f1c2e"
BODY = "第三次答复如下：数据已复核，以本次实测为准。"
MESSAGE_ID = "flute-4429"
PROFILE = "agent-b"
AVATAR = (PROFILE, 3)


# ══════════════════════════════════════════════════════════════════════
# 真件夹具：真 FeishuAdapter ＋ 桩 HTTP（token 也桩掉）
# ══════════════════════════════════════════════════════════════════════


def _fake_async_client(captured: list[dict]):
    """假的 ``httpx.AsyncClient``：只把**真适配器**组好的请求原样截下来。"""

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
def feishu_egress(monkeypatch):
    """真 ``FeishuAdapter`` ＋ 桩 HTTP ⇒ 证据在飞书请求体上。"""
    from shepherd.gateway import feishu_adapter as fa

    captured: list[dict] = []

    async def _stub_token(app_id: str, app_secret: str) -> str:
        return "t-stub"

    monkeypatch.setattr(fa, "_fetch_tenant_token", _stub_token)
    monkeypatch.setattr(fa.httpx, "AsyncClient", _fake_async_client(captured))
    return fa.FeishuAdapter("cli_stub", "secret_stub"), captured


def _visible_text(payload: dict) -> str:
    """从飞书请求体里取出「人类真正看到的那段字」（post+md / text 两种形态）。"""
    body = json.loads(payload["content"])
    if payload["msg_type"] == "post":
        return body["zh_cn"]["content"][0][0]["text"]
    return body["text"]


class _SpyFluteAdapter(PlatformAdapter):
    """适配器本身就是牧笛（``platform_name() == 'flute'``）—— 回落没有飞书出口。"""

    def __init__(self):
        self.sends: list[tuple] = []

    async def verify_request(self, raw: dict) -> bool:
        return True

    async def extract_message(self, raw: dict):  # pragma: no cover
        raise NotImplementedError

    async def extract_user(self, raw: dict):  # pragma: no cover
        raise NotImplementedError

    async def send_message(self, target, content, msg_type="text") -> SendResult:
        self.sends.append((target, content, msg_type))
        return SendResult(success=True, message_id="om_flute")

    async def send_reaction(self, message_id, emoji) -> SendResult:
        return SendResult(success=True)

    def platform_name(self) -> str:
        return "flute"


# ══════════════════════════════════════════════════════════════════════
# 形状构造
# ══════════════════════════════════════════════════════════════════════


def _bridged_flute_payload(msg_type: str = "query", origin: str | None = None) -> dict:
    """牧笛帧桥成**飞书形态**后的 ``raw_payload``（与 run_feishu 组装同形）。"""
    return {
        "event": {
            "type": "flute_message",
            "sender": {
                "sender_id": {"open_id": PEER},
                "sender_type": "user",
            },
            "message": {
                "message_id": MESSAGE_ID,
                "chat_id": BRIDGED_FLUTE_CHAT,
                "content": json.dumps({"text": BODY}),
                "create_time": "1789861025000",
            },
        },
        "_flute_original": {
            "type": msg_type,
            "msg_type": msg_type,
            "sender": PEER,
            "channel_id": FLUTE_CHAT,
            "conversation_id": "conv-c45e72d64142414d",
            "origin": (
                f"feishu:{FEISHU_HUMAN_CHAT}" if origin is None else origin
            ),
        },
    }


def _bridged_flute_msg(msg_type: str = "query", origin: str | None = None) -> InboundMessage:
    return InboundMessage(
        platform="feishu",  # ← 解析它的适配器自报（真源在载荷里）
        message_id=MESSAGE_ID,
        user_id=PEER,
        chat_id=BRIDGED_FLUTE_CHAT,
        chat_type="dm",
        content=BODY,
        raw_payload=_bridged_flute_payload(msg_type, origin),
    )


#: 真正的跨平台入站（非牧笛 A2A、非本层飞书适配器）—— 回落机制的验收对象
FOREIGN_CHAT = "wechat:wx_human_1"
FOREIGN_PEER = "wx_peer_1"
FOREIGN_MESSAGE_ID = "wx-1"


def _foreign_msg() -> InboundMessage:
    """跨平台入站（微信）⇒ 仍走 home-channel 回落（docs/design/gateway.md §8.2）。"""
    return InboundMessage(
        platform="wechat",
        message_id=FOREIGN_MESSAGE_ID,
        user_id=FOREIGN_PEER,
        chat_id=FOREIGN_CHAT,
        chat_type="dm",
        content=BODY,
        raw_payload={"type": "chat"},
    )


def _foreign_user() -> PlatformUser:
    return PlatformUser(
        user_id=FOREIGN_PEER, display_name=FOREIGN_PEER, platform="wechat", raw={}
    )


def _feishu_msg() -> InboundMessage:
    return InboundMessage(
        platform="feishu",
        message_id="om_human_1",
        user_id="ou_human",
        chat_id=FEISHU_HUMAN_CHAT,
        chat_type="p2p",
        content="在吗？",
        raw_payload={"type": "chat"},
    )


def _user() -> PlatformUser:
    return PlatformUser(user_id=PEER, display_name=PEER, platform="flute", raw={})


def _core(adapter, *, home: str = PEER_HOME, profile_id: str = PROFILE) -> GatewayCore:
    """真 ``GatewayCore``：只桩掉「配置来源」（home channel 由此注入）+ 会话/上下文。"""
    router = MagicMock()

    async def _route(_msg):
        return [profile_id]

    router.route = _route
    core = GatewayCore(
        adapter=adapter,
        router=router,
        delivery=DeliveryEngine(),
        session_manager=MagicMock(),
        context_assembler=MagicMock(),
        markdown_compat=MarkdownCompat(),
        status_reporter=MagicMock(),
    )

    async def _load_config(profile_id):
        return {
            "deployment": {"home_channel": {"feishu_chat_id": home}},
            "model": {"default": "deepseek-flash"},
            "runtime": {},
        }

    core._load_config = _load_config
    return core


async def _run_step6(core, msg, *, identity=AVATAR, user=None) -> dict:
    """真跑步骤⑥（``_process_for_profile``）：只桩掉 Agent 推理与 DB。"""
    sm = MagicMock()
    sm.load_messages.return_value = []
    core.session_manager = sm

    async def _assemble(*a, **kw):
        return SimpleNamespace()

    core.context_assembler.assemble = _assemble

    async def _agent(*a, **kw):
        return BODY

    core._run_agent = _agent
    if identity:
        OI.set_avatar(*identity)
    else:
        OI.clear()
    try:
        return await core._process_for_profile(msg, user or _user(), "sess-1", PROFILE)
    finally:
        OI.clear()


# ══════════════════════════════════════════════════════════════════════
# 验收①：牧笛 → 某智能体 B ⇒ 答话出现在某智能体 B 的飞书 home channel
# ══════════════════════════════════════════════════════════════════════


async def test_acceptance1_flute_reply_lands_on_feishu_home_channel(
    feishu_egress, capsys
):
    """⭐ 验收①（真件版）：牧笛回话 ⇒ **飞书请求体的 receive_id = 某智能体 B home channel**。

    证据三层，缺一不可：
    ① 去向 —— ``receive_id == oc_TEST_PEER_HOME``（人类看得见的地方）；
    ② 可辨识 —— 正文 = 身份前缀（自成一行）＋ 来源标记＋原文（逐字不变）；
    ③ 不再是 400 —— 牧笛通道 id **一次都没**进过飞书请求体。
    """
    adapter, captured = feishu_egress
    core = _core(adapter)

    result = await _run_step6(core, _foreign_msg(), user=_foreign_user())
    out = capsys.readouterr().out

    assert result["response"] == f"✅ {BODY}"
    assert len(captured) == 1, f"应恰好回落一条：{captured}"

    call = captured[0]
    payload = call["json"]
    assert call.get("params", {}).get("receive_id_type") == "chat_id"
    assert call["url"].startswith("https://open.feishu.cn/open-apis/im/v1/messages")
    assert payload["receive_id"] == PEER_HOME, "没落到某智能体 B 的 home channel"
    assert payload["receive_id"] != MUYANGREN_HOME, "落到了别人的 home channel"
    assert FOREIGN_CHAT not in json.dumps(payload), "跨平台通道 id 进了飞书 API（=400）"

    text = _visible_text(payload)
    lines = text.splitlines()
    print("\n[实测] 真 FeishuAdapter → 飞书请求体（跨平台（微信）→ 某智能体 B home channel）：")
    print(f"  receive_id = {payload['receive_id']}   msg_type = {payload['msg_type']}")
    print("  " + text.replace("\n", "\n  "))
    # ② 两者都要有：身份前缀（哪一号在说）+ 来源标记（这条从哪儿来）
    assert lines[0] == "agent-b·3号", f"缺出站身份前缀：{lines[0]!r}"
    assert lines[1] == f"📨 来自微信（来自 {FOREIGN_PEER}）", f"缺来源标记：{lines[1]!r}"
    # 正文逐字不变（与人类通道发出去的是同一份：✅ 完成前缀 + 原文）
    assert text.split("\n", 2)[2] == f"✅ {BODY}"

    # ③ 留痕：哪条消息 / 原目标是什么 / 回落到哪
    assert "fallback agent response delivery" in out
    assert FOREIGN_MESSAGE_ID in out
    assert FOREIGN_CHAT in out
    assert PEER_HOME in out
    assert "skip agent response delivery" not in out


async def test_acceptance1_was_a_skip_before_now_delivers(feishu_egress, capsys):
    """对偶：修复前的行为是「只留一行 skip、飞书零请求」——如今必须有请求。"""
    adapter, captured = feishu_egress
    core = _core(adapter)
    await _run_step6(core, _foreign_msg(), user=_foreign_user())
    capsys.readouterr()
    assert captured, "跨平台入站又被静默丢弃了（本卡回归）"


# ══════════════════════════════════════════════════════════════════════
# 验收②：home_channel 未配 ⇒ skip + **告警**（不得静默）
# ══════════════════════════════════════════════════════════════════════


async def test_acceptance2_unconfigured_home_channel_warns(feishu_egress, capsys):
    """⭐ 验收②：没配 home_channel ⇒ 不投（没有合法收件人），但**告警**且可定位。"""
    adapter, captured = feishu_egress
    core = _core(adapter, home="")

    await _run_step6(core, _foreign_msg(), user=_foreign_user())
    out = capsys.readouterr().out

    assert captured == [], "没配 home channel 却投出去了一条（会 400 / 发错人）"
    assert "skip agent response delivery" in out
    assert "⚠️ no home_channel fallback for agent response" in out
    assert "deployment.home_channel.feishu_chat_id" in out
    # 告警必须能定位「哪条消息没送到人眼前」
    assert FOREIGN_MESSAGE_ID in out and FOREIGN_CHAT in out
    assert f"profile {PROFILE!r}" in out


async def test_acceptance2_probe_failure_is_swallowed(feishu_egress, capsys):
    """home channel 探针故障（profile.yaml 读不到 / 配置不是 dict）⇒ 一律按「未配」：
    ``_home_channel_id`` **绝不抛**（回落是兜底路径，兜底自己不能再炸主链路）。"""
    adapter, captured = feishu_egress
    core = _core(adapter)

    async def _boom(profile_id):
        raise FileNotFoundError("profile.yaml not found")

    core._load_config = _boom
    assert await core._home_channel_id(PROFILE) == ""

    # 非 dict / 缺键 / 空白值 ⇒ 同样按「未配」处理
    for bad in (
        None,
        [],
        {"deployment": None},
        {"deployment": {"home_channel": None}},
        {"deployment": {"home_channel": {"feishu_chat_id": "   "}}},
    ):

        async def _cfg(profile_id, _bad=bad):
            return _bad

        core._load_config = _cfg  # type: ignore[assignment] - 故意返回非法配置
        assert await core._home_channel_id(PROFILE) == ""
    assert await core._home_channel_id("") == ""

    # 「未配」⇒ 跳过分支：不投 + 告警（用空 home 的等价形态验证）
    core._load_config = _cfg_empty
    await _run_step6(core, _foreign_msg(), user=_foreign_user())
    out = capsys.readouterr().out
    assert captured == []
    assert "⚠️ no home_channel fallback for agent response" in out


async def _cfg_empty(profile_id):
    """等价形态：配置读得到但没有 home_channel（= 探针故障后的同一去向）。"""
    return {"deployment": {"home_channel": {"feishu_chat_id": ""}}}


def test_home_channel_reads_single_source_of_truth():
    """目标 chat_id 读的是 ``deployment.home_channel.feishu_chat_id``（单一真源）。"""
    import asyncio as _asyncio

    core = _core(MagicMock())
    seen: list[str] = []

    async def _cfg(profile_id):
        seen.append(profile_id)
        return {"deployment": {"home_channel": {"feishu_chat_id": f"  {PEER_HOME}  "}}}

    core._load_config = _cfg
    assert _asyncio.run(core._home_channel_id(PROFILE)) == PEER_HOME
    assert seen == [PROFILE]


async def test_non_feishu_adapter_cannot_reach_feishu_home_channel(capsys):
    """本层适配器不是飞书 ⇒ 没有能发飞书 chat id 的出口 ⇒ skip + 告警（说清原因）。

    场景：飞书入站落到一个**牧笛适配器**的网关（``own='flute'`` ⇒ 判据判「不归本层」）。
    home channel 是飞书 chat id，用牧笛适配器投 = 发错人 ⇒ 只能 skip，但**必须告警**。
    """
    adapter = _SpyFluteAdapter()
    core = _core(adapter, home=PEER_HOME)

    await _run_step6(core, _feishu_msg())
    out = capsys.readouterr().out

    assert adapter.sends == []
    assert "skip agent response delivery" in out
    assert "adapter platform is 'flute', not 'feishu'" in out


# ══════════════════════════════════════════════════════════════════════
# 验收③：人类直接找某智能体 B 的对话 ⇒ 投递**逐字不变**（无回归）
# ══════════════════════════════════════════════════════════════════════


async def test_acceptance3_human_feishu_chat_is_byte_identical(feishu_egress, capsys):
    """⭐ 验收③：真人飞书入站 ⇒ 原通道、无来源标记、无身份前缀（本体）、无回落痕。"""
    adapter, captured = feishu_egress
    core = _core(adapter)

    await _run_step6(core, _feishu_msg(), identity=None)
    out = capsys.readouterr().out

    assert len(captured) == 1
    payload = captured[0]["json"]
    assert payload["receive_id"] == FEISHU_HUMAN_CHAT
    text = _visible_text(payload)
    assert text == f"✅ {BODY}", "人类通道的投递被改动了（非逐字不变）"
    assert "📨 来自" not in text
    assert "fallback" not in out and "skip" not in out


async def test_acceptance3_human_chat_with_identity_keeps_source_mark_absent(
    feishu_egress, capsys
):
    """人类通道即使带身份前缀，也**不**加来源标记（标记只属于跨平台回落）。"""
    adapter, captured = feishu_egress
    core = _core(adapter)

    await _run_step6(core, _feishu_msg(), identity=AVATAR)
    capsys.readouterr()

    text = _visible_text(captured[0]["json"])
    assert text.splitlines()[0] == "agent-b·3号"
    assert "📨 来自" not in text
    assert text.split("\n", 1)[1] == f"✅ {BODY}"


# ══════════════════════════════════════════════════════════════════════
# 同一根因的另两处：记忆闸门 / 审查回执（管线级）
# ══════════════════════════════════════════════════════════════════════


def _pipeline_stubs(core) -> None:
    sm = MagicMock()
    sm.get_or_create.return_value = "sess-1"
    sm.get_session_profile_id.return_value = PROFILE
    sm.load_messages.return_value = [{"role": "user"}, {"role": "assistant"}]
    sm.maybe_end.return_value = False
    core.session_manager = sm
    core._wake_avatar_incarnation = lambda *a, **kw: None
    core._deliver_avatar_incarnation = lambda *a, **kw: None

    async def _per_profile(*a, **kw):
        return {
            "profile": PROFILE,
            "session_id": "sess-1",
            "response": BODY,
            "warnings": [],
        }

    core._process_for_profile = _per_profile


def _gate_stub():
    gate = MagicMock()

    async def _extract(**kw):
        return SimpleNamespace(
            stored=2,
            duplicates=1,
            filtered=0,
            candidates=[SimpleNamespace(predicate="p", object="o")],
        )

    gate.extract = _extract
    return gate


def _review_stub():
    review = MagicMock()
    review.should_review.return_value = True
    review.get_turn_count.return_value = 3

    async def _review(**kw):
        return SimpleNamespace(
            has_changes=True, summary="reviewed", memories_added=1, skill_ops=0
        )

    review.review = _review
    return review


async def test_gate_and_review_receipts_fall_back_too(feishu_egress, capsys):
    """闸门 / 审查回执：同一根因、同一去向（都回落到 home channel，不再丢）。"""
    adapter, captured = feishu_egress
    core = _core(adapter)
    core._memory_gate = _gate_stub()
    core._review_agent = _review_stub()
    _pipeline_stubs(core)

    results = await core._run_processing_pipeline(_foreign_msg(), _foreign_user())
    out = capsys.readouterr().out

    assert len(results) == 1
    assert len(captured) == 2, f"回执没全回落：{captured}"
    for call in captured:
        assert call["json"]["receive_id"] == PEER_HOME
        text = _visible_text(call["json"])
        assert text.startswith(f"📨 来自微信（来自 {FOREIGN_PEER}）")
    texts = " ".join(_visible_text(c["json"]) for c in captured)
    assert "记住 2 条" in texts and "reviewed" in texts
    assert "skip memory-gate feedback delivery" not in out
    assert "skip review-agent feedback delivery" not in out
    assert out.count("fallback") == 2


async def test_gate_receipts_warn_when_home_channel_missing(feishu_egress, capsys):
    """未配 home channel ⇒ 两条回执都 skip + 各自告警（可数、可定位）。"""
    adapter, captured = feishu_egress
    core = _core(adapter, home="")
    core._memory_gate = _gate_stub()
    core._review_agent = _review_stub()
    _pipeline_stubs(core)

    await core._run_processing_pipeline(_foreign_msg(), _foreign_user())
    out = capsys.readouterr().out

    assert captured == []
    assert "skip memory-gate feedback delivery" in out
    assert "skip review-agent feedback delivery" in out
    assert "⚠️ no home_channel fallback for memory-gate feedback" in out
    assert "⚠️ no home_channel fallback for review-agent feedback" in out


async def test_feishu_human_pipeline_receipts_unchanged(feishu_egress, capsys):
    """真人飞书会话的两条回执：原通道投、无来源标记（无回归）。"""
    adapter, captured = feishu_egress
    core = _core(adapter)
    core._memory_gate = _gate_stub()
    core._review_agent = _review_stub()
    _pipeline_stubs(core)

    await core._run_processing_pipeline(_feishu_msg(), _user())
    out = capsys.readouterr().out

    assert len(captured) == 2
    for call in captured:
        assert call["json"]["receive_id"] == FEISHU_HUMAN_CHAT
        assert "📨 来自" not in _visible_text(call["json"])
    assert "fallback" not in out and "skip" not in out


# ══════════════════════════════════════════════════════════════════════
# 来源标记单元（可辨识性的最小单元）
# ══════════════════════════════════════════════════════════════════════


@pytest.mark.parametrize(
    "chat_id,raw,expect",
    [
        (
            BRIDGED_FLUTE_CHAT,
            _bridged_flute_payload(),
            f"📨 来自牧笛（来自 {PEER}）",
        ),
        # 载荷认不出 sender ⇒ 退回 user_id
        (BRIDGED_FLUTE_CHAT, {"type": "chat"}, f"📨 来自牧笛（来自 {PEER}）"),
        # 非牧笛平台 ⇒ 平台名照译（未知平台照抄原名）
        ("oc_human_9f1c2e", {"type": "chat"}, "📨 来自飞书（来自 shepherd:muyangren）"),
    ],
)
def test_source_mark(chat_id, raw, expect):
    msg = InboundMessage(
        platform="feishu",
        message_id="m1",
        user_id=PEER,
        chat_id=chat_id,
        chat_type="dm",
        content="x",
        raw_payload=raw,
    )
    assert _fallback_source_mark(msg) == expect


def test_source_mark_survives_missing_peer():
    """对端判不出来 ⇒ 标记退化为「📨 来自牧笛」，**绝不消失**。"""
    msg = InboundMessage(
        platform="feishu",
        message_id="m1",
        user_id="",
        chat_id=BRIDGED_FLUTE_CHAT,
        chat_type="dm",
        content="x",
        raw_payload={"type": "chat"},
    )
    assert _fallback_source_mark(msg) == "📨 来自牧笛"
    assert _flute_peer(msg) == ""


def test_source_mark_for_unknown_platform():
    """未知平台 ⇒ 平台名原样带上（不假装认识）。"""
    msg = InboundMessage(
        platform="feishu",
        message_id="m1",
        user_id="u1",
        chat_id="weird:123",
        chat_type="dm",
        content="x",
        raw_payload={"type": "chat", "_flute_original": {"sender": "wechat:alice"}},
    )
    assert _fallback_source_mark(msg).startswith("📨 来自")


# ══════════════════════════════════════════════════════════════════════
# 验收③（Flute-4）：**被拒不得改道** —— 汇报回合内**不回落 home channel**
# ══════════════════════════════════════════════════════════════════════
#
# 设计依据：docs/design/story-authority.md §「对外发送的边界」/ §「被拒不得改道」。
#
# 实测（2026-09-24，本卡）：投给对端的那一条**被对端 409 拒**（对话已终态）的
# **同一刻**，本层回落把**同一条正文**投给了人类（home channel）—— 判据与去向
# 绑在一起太久，于是「对端没收到的消息」照样进了**人类视图**，发送方还以为送达。
#
# 本层只做**加法**：
#   · 汇报回合内 ＋ ``kind == KIND_RESPONSE``（Agent 的回复正文）⇒ **不改道**（留痕）；
#   · 框架回执（记忆闸门 / 审查 / 工具进度）⇒ 本来就是给人类的告知，**逐字不变**；
#   · 非汇报回合 ⇒ 接线前行为**逐字不变**（docs/design/gateway.md §8.2 的裁定不变）；
#   · 开关 ``flow.summary_mode.block_home_reroute`` 关掉 ⇒ 可**单独摘除**。

from shepherd.flow import summary_mode as SM  # noqa: E402 - 追加段落，与上文同类


def _open_summarise_turn(profile: str = PROFILE) -> bool:
    """给 ``profile`` 开一个**汇报回合**（真 ``summary_mode`` · 真进程内回合态）。"""
    return SM.enter_turn(
        agent=profile,
        wake={
            "source": SM.WAKE_SOURCE_HANDOFF,
            "id": 1,
            "by": "peer-a#2",
            "anchor_kind": "story_id",
            "anchor": "s-demo",
        },
    ) is not None


async def test_acceptance3_no_reroute_to_home_during_the_summarise_turn(
    feishu_egress, capsys
):
    """⭐ 验收③（真件版）：汇报回合内投不出去 ⇒ **不得改道给人类**，且**不静默**。

    证据两层：
    ① 去向 —— 飞书**零请求**（``captured == []``）：对端的消息没有变成给人类的消息；
    ② 留痕 —— 一行 ``⛔ refused home-channel reroute …``（静默的「没投出去」才是真事故）。
    """
    adapter, captured = feishu_egress
    core = _core(adapter)

    assert _open_summarise_turn(), "回合没开起来（后续断言就没有意义）"
    try:
        assert SM.reroute_blocked(PROFILE) is True, "回合内应判为「不许改道」"
        delivered = await core._deliver_foreign_channel_to_home(
            _foreign_msg(),
            PROFILE,
            BODY,
            what="agent response",
            kind=KIND_RESPONSE,
        )
    finally:
        SM.reset_turns()
    out = capsys.readouterr().out

    assert delivered is False, "改道被拦时不得报「已投递」"
    assert captured == [], "汇报回合内又把对端消息改道给人类了（污染人类视图）"
    assert "refused home-channel reroute" in out, "不改道必须留痕（不得静默）"
    assert FOREIGN_MESSAGE_ID in out or FOREIGN_CHAT in out, "留痕必须能定位是哪一条"
    assert "fallback agent response delivery" not in out, "拦住了却还打了回落成功行"


async def test_acceptance3_receipts_and_plain_runs_still_fall_back(feishu_egress, capsys):
    """对偶（**不回归**）：只拦「回复正文」；框架回执 / 非汇报回合 ⇒ 逐字不变。"""
    adapter, captured = feishu_egress
    core = _core(adapter)

    # ① 汇报回合内 ＋ 框架回执（记忆闸门等）⇒ 照旧回落给人类
    assert _open_summarise_turn()
    try:
        assert await core._deliver_foreign_channel_to_home(
            _foreign_msg(),
            PROFILE,
            BODY,
            what="memory-gate feedback",
            kind=KIND_FRAMEWORK_EVENT,
        ) is True, "框架回执本来就是给人类的告知，不该被本层拦"
    finally:
        SM.reset_turns()
    assert len(captured) == 1, f"框架回执应照旧回落：{captured}"
    capsys.readouterr()

    # ② 无回合（常规态）＋ 回复正文 ⇒ 照旧回落（接线前行为逐字不变）
    assert SM.active_turn(agent=PROFILE) is None
    assert await core._deliver_foreign_channel_to_home(
        _foreign_msg(), PROFILE, BODY, what="agent response", kind=KIND_RESPONSE,
    ) is True, "非汇报回合的回落被误拦了（回归）"
    assert len(captured) == 2


async def test_acceptance3_the_switch_can_be_removed(feishu_egress, capsys, monkeypatch):
    """⑦ 可开关 / 可摘除：关掉 ``block_home_reroute`` ⇒ 回合内也回到接线前。"""
    from shepherd import config_loader

    real = config_loader.load_feature_flag
    monkeypatch.setattr(
        config_loader,
        "load_feature_flag",
        lambda path, *, agent="", **kw: (
            False if path == SM.REROUTE_FLAG else real(path, agent=agent, **kw)
        ),
    )

    adapter, captured = feishu_egress
    core = _core(adapter)

    assert _open_summarise_turn()
    try:
        assert SM.reroute_blocked(PROFILE) is False, "开关关掉后不该再拦"
        assert await core._deliver_foreign_channel_to_home(
            _foreign_msg(), PROFILE, BODY, what="agent response", kind=KIND_RESPONSE,
        ) is True
    finally:
        SM.reset_turns()
    capsys.readouterr()
    assert len(captured) == 1, "开关关掉 ⇒ 回到接线前（照旧回落）"


def test_acceptance3_reroute_judgement_is_fail_closed(monkeypatch):
    """判据坏掉（回合态读不出来）⇒ **不改道**（fail-closed），且**有告警**。

    宁可少投一条给人类（并且告警），也不把「给对端的消息」变成「给人类的消息」——
    后者正是本卡要拦的方向。
    """

    def _boom(*a, **kw):
        raise RuntimeError("turn state unavailable")

    monkeypatch.setattr(SM, "active_turn", _boom)
    assert _open_summarise_turn() is True
    try:
        assert SM.reroute_blocked(PROFILE) is True
    finally:
        SM.reset_turns()


# ══════════════════════════════════════════════════════════════════════
# 🔴 A2A 闸门（issue #107）：牧笛/智能体回合 ⇒ 绝不改道 human home channel
# ══════════════════════════════════════════════════════════════════════
#
# 契约：A2A 的产出只以**显式协议 closure**（declare_closure → deliver/answer）返回
# 给对端；answer 正文 / CoT / memory-gate feedback / review 回执都不该落进人类
# home channel —— 这一轮没有人类在等。判据是**唯一**的 ``_inbound_is_a2a``
# （入站真实平台 = flute 或 origin 命中 A2A 角度 ``status.origin_is_agent``）。


def test_inbound_is_a2a_matrix():
    """唯一闸门判据矩阵：牧笛平台或 A2A origin ⇒ True；人类飞书/微信 ⇒ False。"""
    assert _inbound_is_a2a(_bridged_flute_msg()) is True
    # 验收③：即使 origin 不以 flute: 开头（飞书人类会话 / 空 / cron），仍判 A2A
    assert _inbound_is_a2a(_bridged_flute_msg(origin="")) is True
    assert _inbound_is_a2a(_bridged_flute_msg(origin="cron")) is True
    assert _inbound_is_a2a(
        _bridged_flute_msg(origin=f"feishu:{FEISHU_HUMAN_CHAT}")
    ) is True
    # 其它平台 + origin 指向智能体 ⇒ A2A（同一个轴 origin_is_agent）
    foreign_agent_origin = InboundMessage(
        platform="wechat",
        message_id="wx-2",
        user_id="u",
        chat_id=FOREIGN_CHAT,
        chat_type="dm",
        content=BODY,
        raw_payload={"origin": "flute:shepherd:peer"},
    )
    assert _inbound_is_a2a(foreign_agent_origin) is True
    # 真正的跨平台入站 / 人类飞书 ⇒ 不是 A2A（回落仍成立）
    assert _inbound_is_a2a(_foreign_msg()) is False
    assert _inbound_is_a2a(_feishu_msg()) is False


@pytest.mark.parametrize("kind", [KIND_RESPONSE, KIND_FRAMEWORK_EVENT])
@pytest.mark.parametrize(
    "origin", [f"feishu:{FEISHU_HUMAN_CHAT}", "flute:shepherd:peer-a", "", "cron"]
)
async def test_a2a_turn_never_reroutes_to_home(
    feishu_egress, capsys, kind, origin
):
    """⭐ A2A 回合：所有 kind、所有 origin ⇒ 飞书零请求 + 一行留痕 + 不报已回落。"""
    adapter, captured = feishu_egress
    core = _core(adapter)

    delivered = await core._deliver_foreign_channel_to_home(
        _bridged_flute_msg(origin=origin),
        PROFILE,
        BODY,
        what="agent response",
        kind=kind,
    )
    out = capsys.readouterr().out

    assert delivered is False
    assert captured == [], f"A2A 回合改道进了人类 home channel：{captured}"
    assert "A2A turn — no home-channel reroute" in out
    assert MESSAGE_ID in out and BRIDGED_FLUTE_CHAT in out
    assert "fallback" not in out, "拦住了却还打了回落成功行"


async def test_a2a_pipeline_feedback_never_reaches_home(feishu_egress, capsys):
    """A2A 回合：刻印默认跳过（issue #108），审查回执零投递；会话行 platform 记 flute（④）。"""
    adapter, captured = feishu_egress
    core = _core(adapter)
    extracted: list = []

    gate = MagicMock()

    async def _extract(**kw):
        extracted.append(kw)
        return SimpleNamespace(
            stored=2,
            duplicates=1,
            filtered=0,
            candidates=[SimpleNamespace(predicate="p", object="o")],
        )

    gate.extract = _extract
    core._memory_gate = gate
    core._review_agent = _review_stub()
    _pipeline_stubs(core)

    results = await core._run_processing_pipeline(_bridged_flute_msg(), _user())
    out = capsys.readouterr().out

    assert len(results) == 1
    assert captured == [], f"A2A 回执漏进人类 home channel：{captured}"
    # issue #108：A2A 回合的刻印（出口 A）被闸门直接跳过 —— 根本没跑，不是跑了再拦回执
    assert extracted == [], "A2A 回合不得跑记忆闸门"
    assert "[imprint] skipped — A2A angle" in out
    # 仍跑了的那一条（审查回执）走 A2A 闸门拦截 + 留痕
    assert out.count("A2A turn — no home-channel reroute") == 1
    assert "fallback" not in out and "belongs to platform" not in out
    # 会话行的 platform = 入站真实平台（flute），不是写死的 feishu
    assert core.session_manager.get_or_create.call_args.kwargs["platform"] == "flute"


async def test_feishu_pipeline_records_feishu_platform(feishu_egress):
    """回归：人类飞书入站 ⇒ 会话行 platform 仍是 feishu。"""
    adapter, _ = feishu_egress
    core = _core(adapter)
    _pipeline_stubs(core)

    await core._run_processing_pipeline(_feishu_msg(), _user())
    assert core.session_manager.get_or_create.call_args.kwargs["platform"] == "feishu"


def test_session_row_persists_inbound_platform(tmp_path):
    """真 SessionManager：platform 参数写进 sessions.platform（缺省仍是 feishu）。"""
    import sqlite3

    db = str(tmp_path / "runtime.db")
    sm = SessionManager(db_path=db, ttl=3600)
    sm.ensure_schema()
    sid_flute = sm.get_or_create("u1", "dm:x:y", "dm", "agent-b", platform="flute")
    sid_feishu = sm.get_or_create("u2", "oc_host", "dm", "agent-b")
    with sqlite3.connect(db) as conn:
        rows = dict(conn.execute("SELECT id, platform FROM sessions").fetchall())
    assert rows[sid_flute] == "flute"
    assert rows[sid_feishu] == "feishu"
