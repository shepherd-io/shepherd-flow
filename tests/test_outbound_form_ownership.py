"""出站形态归属 · Outbound form ownership — 卡片知识只在**飞书侧**。

用户原则（2026-09-25）:

    「我们所有的往飞书发的途径，**必须是统一的**……**卡片形式也是飞书适配器这边
     处理的**，所以**卡片本身应该由飞书适配器这边来处理**。如果是**其他平台**的话，
     那它的**形式就不一样**，**不一定是卡片**。」
    ⇒ 上层只说「要**富形态**」，由**适配器**决定「是不是卡片」。

本文件把这条原则**机检**化（Flute-7 验收①③）：

① 源码级 —— 平台形态名（``interactive``）与卡片结构键（``wide_screen_mode`` /
   ``"elements"`` / ``lark_md`` / ``plain_text``）**只**许出现在飞书侧三处：
   ``feishu.py``（调 API）· ``gateway/feishu_card.py``（渲染）·
   ``gateway/feishu_adapter.py``（翻译）。
② 源码级 —— 上层（审批层 / 网关核心 / 状态层 / knock 轮询）出站只走**通道协议**
   入口（``send_rich`` / ``send_text`` / ``send_text_sync``），
   **不**直调适配器原语（``adapter.send_message`` / ``…send_message_sync``）。
③ 行为级 —— 通道协议 ``send_rich`` 收的是**意图**（RichForm），
   通道协议层**不**拼卡片 JSON。
④ 行为级 —— 审批卡经 ``adapter.send_rich`` 出站：HTTP payload 是卡片，
   按钮 value 能被 ``parse_callback`` 解析回来（**可操作**，行为不变）。
⑤ 行为级 —— 其他平台（没有富形态）⇒ 富形态**回落文本**，消息绝不丢。
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from shepherd.approval.adapters import (
    ApprovalCallback,
    FeishuApprovalAdapter,
    build_approval_intent,
)
from shepherd.approval.engine import ApprovalRequest
from shepherd.gateway import feishu_card
from shepherd.gateway.adapter_base import PlatformAdapter, SendResult
from shepherd.gateway.delivery_channels import ChannelDelivery
from shepherd.gateway.feishu_adapter import FeishuAdapter
from shepherd.message_form import KIND_APPROVAL, Action, RichForm

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src" / "shepherd"

#: 飞书侧 —— 卡片/形态知识的**唯一**合法落脚点
FEISHU_SIDE = {
    "feishu.py",                       # 调飞书 IM API（形态名在这里落地）
    "gateway/feishu_card.py",          # 渲染卡片 JSON
    "gateway/feishu_adapter.py",       # msg_type ⇒ 飞书 API payload 的唯一翻译点
}

#: 平台特有的形态名 / 卡片结构键 —— 不许出现在飞书侧以外
FORBIDDEN_PLATFORM_TOKENS = (
    '"interactive"',
    "wide_screen_mode",
    '"elements"',
    "lark_md",
    "plain_text",
)

#: 上层（非飞书侧）出站不得直调的适配器原语
FORBIDDEN_PRIMITIVE_CALLS = ("adapter.send_message", "adapter.send_message_sync")


def _py_files() -> list[Path]:
    return sorted(p for p in SRC.rglob("*.py") if "__pycache__" not in p.parts)


def _rel(path: Path) -> str:
    return path.relative_to(SRC).as_posix()


# ══════════════════════════════════════════════════════════════════════
# ① 平台特有的东西只在飞书侧
# ══════════════════════════════════════════════════════════════════════


class TestPlatformKnowledgeIsFeishuOnly:
    def test_no_platform_form_tokens_outside_feishu(self):
        """⭐ ``"interactive"`` / 卡片结构键 ⇒ **仅**命中飞书侧（可机检的判据）。"""
        offenders: list[str] = []
        for path in _py_files():
            rel = _rel(path)
            if rel in FEISHU_SIDE:
                continue
            text = path.read_text(encoding="utf-8")
            for token in FORBIDDEN_PLATFORM_TOKENS:
                if token in text:
                    offenders.append(f"{rel}: {token}")
        print("\n[结构级] 飞书侧以外的形态/卡片字面量（应为空）:", offenders or "无")
        assert offenders == [], (
            "卡片/平台形态知识只许存在于飞书侧 "
            f"{sorted(FEISHU_SIDE)}；越界：{offenders}"
        )

    def test_feishu_side_still_owns_the_tokens(self):
        """反向断言：飞书侧**确实**留着这些字面量（否则本判据会退化成空判）。"""
        joined = "\n".join((SRC / rel).read_text(encoding="utf-8") for rel in FEISHU_SIDE)
        for token in ('"interactive"', "wide_screen_mode"):
            assert token in joined, f"飞书侧应保留 {token}"


# ══════════════════════════════════════════════════════════════════════
# ② 上层出站只走通道协议入口
# ══════════════════════════════════════════════════════════════════════

#: 曾经直调适配器原语的三处旁路（用户裁定要**逐一收敛**）+ 审批层
UPSTREAM_MODULES = (
    "approval/adapters.py",
    "gateway/core.py",
    "gateway/status.py",
    "gateway/knock_poller.py",
)


class TestUpstreamUsesChannelProtocol:
    def test_no_direct_adapter_primitive_calls(self):
        """⭐ 审批层 / 核心 / 状态层 / knock 消费**不**直调 ``adapter.send_message*``。"""
        offenders: list[str] = []
        for rel in UPSTREAM_MODULES:
            text = (SRC / rel).read_text(encoding="utf-8")
            for token in FORBIDDEN_PRIMITIVE_CALLS:
                if token in text:
                    offenders.append(f"{rel}: {token}")
        print("\n[结构级] 上层直调适配器原语的残留点（应为空）:", offenders or "无")
        assert offenders == [], f"出站必须走通道协议：{offenders}"

    def test_upstream_uses_channel_entries(self):
        """上层确实改走通道协议的两个入口（``send_rich`` / ``send_text*``）。

        ⚠️ 契约变更（#243）：``gateway/knock_poller.py`` **不再**是出站入口 ——
        旧实现 ``adapter.send_text(chat_id, knock_msg)`` 只是往人类会话发一条出站消息
        （不产生 turn、不唤醒任何人，还把 knock 当作已处理删掉）。现在 knock 消费者
        通过「合成入站 + 网关管线」唤醒本体，本层**一条出站消息也不发**。
        这里反向钉住它：不得再出现出站调用（否则退回「假已处理」）。
        """
        expectations = {
            "approval/adapters.py": "send_rich_fn",
            "gateway/core.py": "self.adapter.send_text(",
            "gateway/status.py": "self.adapter.send_text_sync(",
        }
        for rel, needle in expectations.items():
            assert needle in (SRC / rel).read_text(encoding="utf-8"), f"{rel} 缺 {needle}"

        knock_text = (SRC / "gateway/knock_poller.py").read_text(encoding="utf-8")
        assert "send_text" not in knock_text and "send_message" not in knock_text, (
            "knock 消费者不得出站发消息（#243：唤醒 = 合成入站进本体管线，不是发一条消息）"
        )

    def test_approval_layer_does_not_name_the_primitive(self):
        """审批层连原语的名字都不该出现（只依赖**意图**与注入的富形态出口）。"""
        text = (SRC / "approval" / "adapters.py").read_text(encoding="utf-8")
        assert "send_message" not in text
        assert "msg_type" not in text


# ══════════════════════════════════════════════════════════════════════
# ③ 通道协议收的是**意图**（不拼卡片 JSON）
# ══════════════════════════════════════════════════════════════════════


class _RecorderTransport:
    platform = "feishu"
    supports_rich = True

    def __init__(self, *, rich_ok: bool = True):
        self.rich_ok = rich_ok
        self.rich: list = []
        self.text: list = []

    async def send_rich(self, ident, form):
        if not self.rich_ok:
            raise RuntimeError("card api denied")
        self.rich.append(form)
        return {"code": 0, "data": {"message_id": "om_1"}}

    async def send_text(self, ident, text):
        self.text.append((ident, text))
        return {"code": 0, "data": {"message_id": "om_2"}}


class TestChannelProtocolCarriesIntent:
    def test_deliver_passes_rich_intent_not_card_json(self):
        """⭐ 通道交付给通道的是**意图**（RichForm），不是渲染好的卡片 JSON。"""
        transport = _RecorderTransport()
        hub = ChannelDelivery(transport_factory=lambda _t: transport)
        result = asyncio.run(hub.deliver(
            "feishu:oc_X", title="任务完成", markdown="正文", fields={"耗时": "3s"}, status="ok",
        ))
        assert result.ok and result.form == "card"
        assert len(transport.rich) == 1
        form = transport.rich[0]
        assert isinstance(form, RichForm), f"应为意图，收到 {type(form)}"
        assert (form.title, form.body, form.fields, form.status) == (
            "任务完成", "正文", {"耗时": "3s"}, "ok",
        )
        # 通道协议层不带任何平台结构
        assert "wide_screen_mode" not in json.dumps(form.__dict__, ensure_ascii=False)

    def test_feishu_renderer_is_the_single_render_point(self):
        """飞书侧渲染器把意图变成卡片（结构只在飞书侧）。"""
        card = feishu_card.render_rich(RichForm(title="任务完成", body="正文", fields={"k": "v"}))
        assert card["header"]["title"]["content"] == "任务完成"
        assert any(e.get("tag") == "div" for e in card["elements"])


# ══════════════════════════════════════════════════════════════════════
# ④ 审批卡：出站可操作（按钮 / 回调 / 决策全通）
# ══════════════════════════════════════════════════════════════════════


def _req(**kw) -> ApprovalRequest:
    base = dict(
        id="apv-flute7", action="config.modify", target="config.yaml", risk_level="P1",
        requester="agent:a", chat_id="oc_1", context="", created_at="2026-09-25 10:00:00",
    )
    base.update(kw)
    return ApprovalRequest(**base)


class TestApprovalCardGoesThroughChannel:
    @pytest.fixture(autouse=True)
    def _clear_token_cache(self):
        from shepherd.gateway import feishu_adapter as mod

        mod._token_cache["token"] = ""
        mod._token_cache["expires_at"] = 0.0

    @patch("shepherd.gateway.feishu_adapter.httpx.AsyncClient.post")
    def test_intent_to_card_to_callback(self, mock_post):
        """⭐ 审批**意图** ⇒ ``adapter.send_rich`` ⇒ 飞书卡片 ⇒ 回调可解析回同一审批单。"""
        auth = MagicMock()
        auth.json.return_value = {"code": 0, "tenant_access_token": "tok", "expire": 7200}
        auth.raise_for_status.return_value = None
        sent = MagicMock()
        sent.json.return_value = {"code": 0, "data": {"message_id": "om_approval"}}
        sent.raise_for_status.return_value = None
        mock_post.side_effect = [auth, sent]

        adapter = FeishuAdapter(app_id="cli_x", app_secret="s")
        approval = FeishuApprovalAdapter(adapter.send_rich, locale="zh")
        req = _req()
        assert asyncio.run(approval.send_approval_request("oc_chat", req)) is True

        # 出站 payload：飞书 API 的富形态（卡片），内容 = 渲染后的卡片 JSON
        payload = mock_post.call_args.kwargs["json"]
        assert payload["msg_type"] == "interactive"
        assert payload["receive_id"] == "oc_chat"
        card = json.loads(payload["content"])
        assert card["header"]["template"] == "orange"  # P1 ⇒ 橙（视觉分级不变）
        buttons = card["elements"][1]["actions"]
        assert [b["text"]["content"] for b in buttons]  # 两个按钮有文案

        # 回调：按钮 value（飞书侧编码）⇒ 标准事件（审批层翻译）
        raw = {
            "event": {
                "action": {"value": buttons[0]["value"], "tag": "button"},
                "operator": {"open_id": "ou_human"},
            }
        }
        cb = FeishuApprovalAdapter().parse_callback(raw)
        assert cb == ApprovalCallback(
            approval_id=req.id, action="approve", decided_by="ou_human"
        )

    @patch("shepherd.gateway.feishu_adapter.httpx.AsyncClient.post")
    def test_story_delete_card_copy_unchanged(self, mock_post):
        """story.delete 卡片文案/按钮与改造前一致（用户已习惯的形态）。"""
        auth = MagicMock()
        auth.json.return_value = {"code": 0, "tenant_access_token": "tok", "expire": 7200}
        auth.raise_for_status.return_value = None
        sent = MagicMock()
        sent.json.return_value = {"code": 0, "data": {"message_id": "om_1"}}
        sent.raise_for_status.return_value = None
        mock_post.side_effect = [auth, sent]

        adapter = FeishuAdapter(app_id="cli_x", app_secret="s")
        approval = FeishuApprovalAdapter(adapter.send_rich, locale="zh")
        req = _req(action="story.delete", target="story-x", context=json.dumps(
            {"story_id": "s1", "story_title": "我的需求", "reason": "清理"}
        ))
        assert asyncio.run(approval.send_approval_request("oc_chat", req)) is True
        card = json.loads(mock_post.call_args.kwargs["json"]["content"])
        assert card["header"]["template"] == "red"  # 高危
        assert "我的需求" in card["elements"][0]["content"]
        assert json.loads(card["elements"][1]["actions"][0]["value"]) == {
            "shepherd_action": "approve", "approval_id": req.id
        }

    def test_intent_is_platform_neutral(self):
        """审批**意图**里没有平台形态名 / 卡片键（只有文案 + 事实）。"""
        form = build_approval_intent(_req(), "zh")
        assert form.kind == KIND_APPROVAL
        assert [a.action for a in form.actions] == ["approve", "reject"]
        blob = json.dumps({
            "kind": form.kind, "title": form.title, "body": form.body,
            "status": form.status, "actions": [a.__dict__ for a in form.actions],
        }, ensure_ascii=False)
        for token in FORBIDDEN_PLATFORM_TOKENS:
            assert token not in blob
        assert "msg_type" not in blob

    def test_renderer_encodes_button_callback(self):
        """按钮 value 的**回调编码**在飞书侧（含 shepherd_action + approval_id）。"""
        card = feishu_card.render_rich(RichForm(
            kind=KIND_APPROVAL, title="t", body="b", status="P0",
            actions=(Action("approve", "确认", "primary", {"approval_id": "apv-9"}),),
        ))
        assert card["header"]["template"] == "red"
        assert json.loads(card["elements"][1]["actions"][0]["value"]) == {
            "shepherd_action": "approve", "approval_id": "apv-9"
        }


# ══════════════════════════════════════════════════════════════════════
# ⑤ 其他平台不受影响：没有富形态 ⇒ 回落文本（消息不丢）
# ══════════════════════════════════════════════════════════════════════


class _TextOnlyAdapter(PlatformAdapter):
    """最小平台适配器：只有文本（无富形态）—— 模拟「其他平台」。"""

    def __init__(self):
        self.sent: list[dict] = []

    async def verify_request(self, raw):  # pragma: no cover - 不入站
        return True

    async def extract_message(self, raw):  # pragma: no cover
        raise NotImplementedError

    async def extract_user(self, raw):  # pragma: no cover
        raise NotImplementedError

    async def send_message(self, target, content, msg_type="text"):
        self.sent.append({"target": target, "content": content, "msg_type": msg_type})
        return SendResult(success=True, message_id="om_t")

    async def send_reaction(self, message_id, emoji):  # pragma: no cover
        return SendResult(success=False)

    def platform_name(self) -> str:
        return "textonly"


class TestOtherPlatformsUnaffected:
    def test_platform_without_rich_form_degrades_to_text(self):
        """⭐ 无富形态的平台 ⇒ 富形态**降级为文本**（正文照发，绝不丢消息）。"""
        adapter = _TextOnlyAdapter()
        result = asyncio.run(adapter.send_rich("user-1", RichForm(title="标题", body="正文")))
        assert result.success
        assert adapter.sent[-1]["msg_type"] == "text"
        assert "标题" in adapter.sent[-1]["content"]

    def test_channel_protocol_flute_still_text_only(self):
        """牧笛通道：``supports_rich=False`` ⇒ 富形态降级文本 + 原因记录（不变）。"""
        from shepherd.plugins.platforms.flute.transport import FluteTransport

        assert FluteTransport().supports_rich is False
        transport = _RecorderTransport(rich_ok=False)
        hub = ChannelDelivery(transport_factory=lambda _t: transport)
        result = asyncio.run(hub.deliver("feishu:oc_X", title="t", markdown="m"))
        assert result.ok and result.form == "markdown"  # 降级仍送达
        assert transport.text

    def test_legacy_rich_payload_passthrough(self):
        """历史调用方传**已渲染好**的卡片 dict ⇒ 原样透传（兼容，不改一个字节）。"""
        legacy = {"config": {"wide_screen_mode": True}, "header": {"template": "blue"},
                  "elements": []}
        assert feishu_card.render_rich(legacy) is legacy
