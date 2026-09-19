"""通道归属投递测试（卡片 TASK-0003 · 问题 2）· Channel-scoped delivery.

**事故**：牧笛会话（``chat_id = dm:shepherd:muyangren:shepherd:agent-b``）里
Agent 的回复被 ``GatewayCore`` 用**飞书适配器**投递 —— 飞书发送 API 拿这个
channel id 当 ``receive_id``：

    HTTP 400 / code=230001 "invalid receive_id"

（某智能体 B 网关 2026-09-20 01:06:50 / 01:06:57 实测；``DeliveryEngine`` 报成
"400 Bad Request" 且不带 code/msg，正是 ``raise_for_status()`` 吞掉了响应体。）

**根因**：``GatewayCore`` 只持有**一个**适配器（``create_gateway(adapter=…)``），
而管线里会流过多个平台的入站消息；步骤⑥（回复）、记忆闸门回执、审查回执
三处都**无条件**用 ``self.adapter`` 投 ``msg.chat_id``。

**本文件**：真跑 ``_run_processing_pipeline`` / ``_process_for_profile``（只桩掉
Agent 推理与 DB），断言：

* 牧笛通道 ⇒ 飞书适配器**一次都不被调用**（修复前会调用 ⇒ 报红）
* 飞书通道 ⇒ 照旧投递（无回归）
* 平台判不出来（空串 / None / 非字符串 / 探针抛错）⇒ **fail-open 照旧投**
* 两侧都判得出且确实不同 ⇒ 不投 + 留痕

⚠️ fail-open 的口径：**「判不出」不是「不同」**。空串 / None / 非字符串
（测试替身、异常响应对象）一律视作同平台照旧投 —— 不投的代价是可能丢正文，
比多投一次一次无效投递严重得多。所以本文件里 ``("", …)`` / ``(None, …)``
期望值是 ``True``（投），不是 ``False``。
"""

from __future__ import annotations

import os
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from shepherd.gateway.adapter_base import (  # noqa: E402
    InboundMessage,
    PlatformAdapter,
    PlatformUser,
    SendResult,
)
from shepherd.gateway.core import GatewayCore  # noqa: E402
from shepherd.gateway.delivery import DeliveryEngine  # noqa: E402
from shepherd.gateway.markdown_compat import MarkdownCompat  # noqa: E402

FLUTE_CHAT = "dm:shepherd:muyangren:shepherd:agent-b"
FEISHU_CHAT = "oc_TEST_HUMAN_CHAT"
RESPONSE = "STUB RESPONSE BODY"


class _SpyFeishuAdapter(PlatformAdapter):
    """最小适配器：platform_name=feishu，并把每次投递记下来。"""

    def __init__(self):
        self.sends: list[tuple[str, str, str]] = []

    async def verify_request(self, raw: dict) -> bool:
        return True

    async def extract_message(self, raw: dict) -> InboundMessage:  # pragma: no cover
        raise NotImplementedError

    async def extract_user(self, raw: dict) -> PlatformUser:  # pragma: no cover
        raise NotImplementedError

    async def send_message(self, target: str, content: str, msg_type: str = "text") -> SendResult:
        self.sends.append((target, content, msg_type))
        return SendResult(success=True, message_id="om_stub")

    async def send_reaction(self, message_id: str, emoji: str) -> SendResult:
        return SendResult(success=True)

    def platform_name(self) -> str:
        return "feishu"


def _msg(platform: str, chat_id: str, content: str = "hi") -> InboundMessage:
    return InboundMessage(
        platform=platform,
        message_id="m1",
        user_id="u1",
        chat_id=chat_id,
        chat_type="direct",
        content=content,
        raw_payload={"type": "chat"},
    )


def _user() -> PlatformUser:
    return PlatformUser(user_id="u1", display_name="u1", platform="flute", raw={})


def _core(adapter, session_manager=None, memory_gate=None, review_agent=None) -> GatewayCore:
    router = MagicMock()

    async def _route(_msg):
        return ["agent-a"]

    router.route = _route
    return GatewayCore(
        adapter=adapter,
        router=router,
        delivery=DeliveryEngine(),
        session_manager=session_manager or MagicMock(),
        context_assembler=MagicMock(),
        markdown_compat=MarkdownCompat(),
        status_reporter=MagicMock(),
        memory_gate=memory_gate,
        review_agent=review_agent,
    )


# ── 判据本体 ────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "platform,chat_id,owns",
    [
        ("feishu", FEISHU_CHAT, True),
        ("flute", FLUTE_CHAT, False),
        # 牧笛消息哪怕 chat_id 长得像飞书的，也不由飞书层投（判据是平台，不是 id 形状）
        ("flute", FEISHU_CHAT, False),
        ("wechat", FLUTE_CHAT, False),     # 两侧都可判且不同 ⇒ 不投
        ("", FLUTE_CHAT, True),            # 判不出 ⇒ fail-open（投）
        (None, FLUTE_CHAT, True),          # 判不出 ⇒ fail-open（投）
        ("", FEISHU_CHAT, True),           # 判不出 ⇒ 飞书腿照旧投（这条是事故场景的对偶）
    ],
)
def test_adapter_owns_channel_matrix(platform, chat_id, owns):
    core = _core(_SpyFeishuAdapter())
    msg = _msg(platform, chat_id)
    if platform is None:
        msg.platform = None  # type: ignore[assignment]
    assert core._adapter_owns_channel(msg) is owns


def test_adapter_owns_channel_fails_open_when_probe_raises():
    """探针异常 ⇒ fail-open（按旧行为投递，绝不因判据故障丢正文）。"""

    class _Broken(_SpyFeishuAdapter):
        def platform_name(self) -> str:
            raise RuntimeError("boom")

    core = _core(_Broken())
    assert core._adapter_owns_channel(_msg("feishu", FEISHU_CHAT)) is True


# ── 步骤⑥：Agent 回复 ───────────────────────────────────────────────────


async def _run_step6(platform: str, chat_id: str, capsys):
    adapter = _SpyFeishuAdapter()
    sm = MagicMock()
    sm.load_messages.return_value = []
    core = _core(adapter, session_manager=sm)

    async def _load_config(profile_id):
        return {}

    core._load_config = _load_config

    async def _assemble(*a, **kw):
        return SimpleNamespace()

    core.context_assembler.assemble = _assemble

    async def _fake_agent(*a, **kw):
        return RESPONSE

    core._run_agent = _fake_agent

    result = await core._process_for_profile(_msg(platform, chat_id), _user(), "sess-1", "agent-a")
    return adapter, result, capsys.readouterr().out


async def test_flute_response_is_not_sent_through_feishu(capsys):
    """牧笛会话的回复 ⇒ 飞书适配器零调用（修复前：一次调用 + 400）。"""
    adapter, result, out = await _run_step6("flute", FLUTE_CHAT, capsys)
    assert RESPONSE in result["response"] and result["warnings"] == []
    assert adapter.sends == [], f"牧笛通道 id 被送进了飞书适配器：{adapter.sends}"
    assert "skip agent response delivery" in out
    assert FLUTE_CHAT in out


async def test_feishu_response_still_delivered(capsys):
    """飞书会话照旧投递（无回归）。"""
    adapter, result, out = await _run_step6("feishu", FEISHU_CHAT, capsys)
    assert adapter.sends and adapter.sends[0][0] == FEISHU_CHAT
    assert RESPONSE in adapter.sends[0][1]
    assert "skip agent response delivery" not in out


# ── 管线：记忆闸门 / 审查回执（同一根因的另两处）────────────────────────


def _pipeline_stubs(core, chat_id):
    sm = MagicMock()
    sm.get_or_create.return_value = "sess-1"
    sm.get_session_profile_id.return_value = "agent-a"
    sm.load_messages.return_value = [{"role": "user"}, {"role": "assistant"}]
    sm.maybe_end.return_value = False
    core.session_manager = sm
    core._wake_avatar_incarnation = lambda *a, **kw: None
    core._deliver_avatar_incarnation = lambda *a, **kw: None

    async def _per_profile(*a, **kw):
        return {"profile": "agent-a", "session_id": "sess-1", "response": RESPONSE, "warnings": []}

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
        return SimpleNamespace(has_changes=True, summary="reviewed", memories_added=1, skill_ops=0)

    review.review = _review
    return review


@pytest.mark.parametrize(
    "platform,chat_id,expect_send",
    [("flute", FLUTE_CHAT, False), ("feishu", FEISHU_CHAT, True)],
)
async def test_gate_and_review_feedback_respect_channel_ownership(
    platform, chat_id, expect_send, capsys
):
    """记忆闸门回执 + 审查回执：同样只投自己平台的通道。"""
    adapter = _SpyFeishuAdapter()
    core = _core(
        adapter,
        session_manager=MagicMock(),
        memory_gate=_gate_stub(),
        review_agent=_review_stub(),
    )
    _pipeline_stubs(core, chat_id)

    results = await core._run_processing_pipeline(_msg(platform, chat_id), _user())
    out = capsys.readouterr().out

    assert len(results) == 1
    if expect_send:
        # 闸门 + 审查两条回执都投出去（可能合并为多条 send）
        assert any("记住 2 条" in c for _t, c, _m in adapter.sends)
        assert any("reviewed" in c for _t, c, _m in adapter.sends)
        assert "skip memory-gate feedback delivery" not in out
    else:
        assert adapter.sends == [], f"牧笛通道 id 被送进了飞书适配器：{adapter.sends}"
        assert "skip memory-gate feedback delivery" in out
        assert "skip review-agent feedback delivery" in out
