#!/usr/bin/env python3
"""真链路探针 · 跨平台回落 home channel（docs/design/gateway.md §8.2）· Real-chain probe.

**做什么**：拿**真的**配置加载器（``~/.shepherd/profiles/<profile>/profile.yaml`` 的
``deployment.home_channel.feishu_chat_id`` —— 单一真源）+ 真 ``FeishuAdapter``，把一条
**真桥接形状**的牧笛入站帧（``chat_id = "flute:dm:…"`` + 顶层 ``_flute_original``，
``platform`` 自报 ``"feishu"``）喂进 ``_process_for_profile()``，看：

1. 判据仍判「不归本层」（牧笛通道）—— 拿它当 ``receive_id`` 必 400；
2. 去向**不再是丢弃**，而是回落到该 profile 的飞书 home channel；
3. 飞书请求体里 ``receive_id`` = 真配置值，正文 = 身份前缀 + 来源标记 + 原文。

**为什么用真配置 + 真适配器**：替身证明不了「回落到**哪儿**」——只有真配置文件回答
「这个 profile 的 home channel 是什么」，真适配器回答「飞书请求会长什么样」。

用法::

    # 默认 dry：真配置 + 真适配器 + 桩 HTTP ⇒ 证据是**飞书请求体**，不发任何消息
    SHEPHERD_PROFILE=agent-b python3 tests/tools/probe_foreign_home_fallback.py
    # 真发一条到 home channel（人类会在飞书里看到；确认链路用）
    SHEPHERD_PROFILE=agent-b python3 tests/tools/probe_foreign_home_fallback.py --live

⚠️ 不重启服务、不写生产库（audit / system-message 库重定向到临时目录）。
⚠️ ``--live`` 会真的在 home channel 里留一条消息 —— 只在需要人类肉眼确认时用。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import pathlib
import sys
import tempfile
from types import SimpleNamespace
from unittest.mock import MagicMock

REPO = pathlib.Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(REPO / "src"))

# ── 生产库隔离：审计 / 系统消息登记落临时目录（绝不碰 ~/.shepherd/data）──
_TMP = tempfile.mkdtemp(prefix="home-fallback-probe-")
os.environ.setdefault("SHEPHERD_AUDIT_DB_PATH", os.path.join(_TMP, "audit.db"))
os.environ.setdefault("SHEPHERD_SYSTEM_MESSAGE_DB_PATH", os.path.join(_TMP, "runtime.db"))

PROFILE = os.environ.get("SHEPHERD_PROFILE", "agent-b")
#: 探针要用的飞书应用凭据属于哪个 profile（默认同 ``SHEPHERD_PROFILE``）——
#: 演示「未配 home_channel ⇒ 告警」时会喂一个没配 home_channel、也没有自己
#: 凭据文件的 profile（如 ``default``），此时用本变量借一份凭据。
CREDS_PROFILE = os.environ.get("PROBE_CREDS_PROFILE", PROFILE)
CREDS = pathlib.Path.home() / ".shepherd" / f"feishu-creds-{CREDS_PROFILE}.json"

FLUTE_CHAT = os.environ.get("PROBE_FLUTE_CHAT", "dm:shepherd:muyangren:shepherd:agent-b")
BRIDGED_CHAT = f"flute:{FLUTE_CHAT}"
PEER = os.environ.get("PROBE_FLUTE_PEER", "shepherd:muyangren")
HUMAN_CHAT = os.environ.get("PROBE_HUMAN_CHAT", "oc_placeholder_human_chat")
CONV = "conv-c45e72d64142414d"
PROBE_TYPE = os.environ.get("PROBE_FLUTE_TYPE", "query")
#: 现场真实回复原文开头（flute_messages 4430 / 用户 08:22 那次）
ANSWER = (
    "✅ 收到，第三次答复如下：数据与上次略有出入，以本次实测为准。\n\n"
    "**1）迁移接管**：我供料 + 你验收。"
)


def bridged_payload() -> dict:
    """``run_feishu._on_flute_message`` 组装的那份 raw 载荷（逐字段同形）。"""
    return {
        "event": {
            "type": "flute_message",
            "sender": {
                "sender_id": {"open_id": PEER},
                "sender_type": "user",
            },
            "message": {
                "message_id": "flute-probe-1",
                "chat_id": BRIDGED_CHAT,
                "content": json.dumps({"text": "【重发】请重新答复一次"}),
                "create_time": "1789861025000",
            },
        },
        "_flute_original": {
            "type": PROBE_TYPE,
            "msg_type": PROBE_TYPE,
            "sender": PEER,
            "channel_id": FLUTE_CHAT,
            "conversation_id": CONV,
            "origin": f"feishu:{HUMAN_CHAT}",
        },
    }


def _fake_async_client(captured: list[dict]):
    """假的 ``httpx.AsyncClient``：把**真适配器**组好的请求原样截下来（dry 模式）。"""

    class _Resp:
        status_code = 200
        text = ""

        def json(self):
            return {"code": 0, "data": {"message_id": f"om_probe_{len(captured)}"}}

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


def make_core(live: bool, captured: list[dict]):
    """真 ``GatewayCore`` + **真配置加载器**（不桩 ``_load_config`` ⇒ home channel 读真文件）。"""
    from shepherd.gateway import feishu_adapter as fa
    from shepherd.gateway.core import GatewayCore
    from shepherd.gateway.delivery import DeliveryEngine
    from shepherd.gateway.markdown_compat import MarkdownCompat

    creds = json.loads(CREDS.read_text())
    adapter = fa.FeishuAdapter(app_id=creds["app_id"], app_secret=creds["app_secret"])
    print(f"[probe] 真 FeishuAdapter profile={PROFILE} app_id={creds['app_id']}")

    if not live:
        async def _stub_token(app_id: str, app_secret: str) -> str:
            return "t-probe"

        fa._fetch_tenant_token = _stub_token
        fa.httpx.AsyncClient = _fake_async_client(captured)
        print("[probe] dry：HTTP 出口已桩掉（证据 = 飞书请求体，不发真消息）")
    else:
        print("[probe] LIVE：会真的往 home channel 发一条消息")

    router = MagicMock()

    async def _route(_msg):
        return [PROFILE]

    router.route = _route
    sm = MagicMock()
    sm.load_messages.return_value = []
    core = GatewayCore(
        adapter=adapter,
        router=router,
        delivery=DeliveryEngine(),
        session_manager=sm,
        context_assembler=MagicMock(),
        markdown_compat=MarkdownCompat(),
        status_reporter=MagicMock(),
    )

    async def _assemble(*a, **kw):
        return SimpleNamespace()

    core.context_assembler.assemble = _assemble

    async def _agent(*a, **kw):
        return ANSWER

    core._run_agent = _agent
    core._wake_avatar_incarnation = lambda *a, **kw: None
    core._deliver_avatar_incarnation = lambda *a, **kw: None
    return core


def _visible_text(payload: dict) -> str:
    body = json.loads(payload["content"])
    if payload["msg_type"] == "post":
        return body["zh_cn"]["content"][0][0]["text"]
    return body["text"]


async def main(live: bool) -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    captured: list[dict] = []
    core = make_core(live, captured)

    from shepherd.gateway import outbound_identity as OI
    from shepherd.gateway.adapter_base import PlatformUser

    # ① 真配置：home channel 读的是 profile.yaml（单一真源），不是探针里的常量
    home = await core._home_channel_id(PROFILE)
    print(f"[probe] profile={PROFILE!r} ⇒ deployment.home_channel.feishu_chat_id={home!r}")
    if not home:
        print("[probe] 该 profile **没配** home_channel ⇒ 期望：skip + 告警（不得静默）")

    # ② 真桥接形状入站（经真适配器解析）
    print(f"[probe] 喂入真桥接牧笛帧 chat_id={BRIDGED_CHAT!r} type={PROBE_TYPE} from={PEER}")
    msg = await core.adapter.extract_message(bridged_payload())
    print(
        f"[probe] 解析结果：platform={msg.platform!r} chat_id={msg.chat_id!r} "
        f"_flute_original.sender={msg.raw_payload['_flute_original']['sender']!r}"
    )
    print(f"[probe] _adapter_owns_channel ⇒ {core._adapter_owns_channel(msg)}（期望 False）")

    user = PlatformUser(user_id=PEER, display_name=PEER, platform="flute")
    OI.set_avatar(PROFILE, 3)  # 系统通道具现：演示「身份 + 来源」两者都有
    print("[probe] ---- 步骤⑥ 现场输出 ----")
    try:
        result = await core._process_for_profile(msg, user, "sess-probe", PROFILE)
    finally:
        OI.clear()
    print(f"[probe] 步骤⑥ warnings={result['warnings']!r}")

    if not home:
        if captured:
            print(f"[probe] ❌ 没配 home channel 却投出去了：{captured}")
            return 2
        print("[probe] ✅ 未配 ⇒ 零请求 + 上面那行 ⚠️ 告警（可定位到哪条消息没送到人眼前）")
        return 0

    if not live:
        if not captured:
            print("[probe] ❌ 飞书零请求：跨平台入站又被丢掉了")
            return 2
        for call in captured:
            payload = call["json"]
            print("[probe] ---- 飞书请求体（人类真正收到的那一份）----")
            print(f"  url        = {call['url']}")
            print(f"  params     = {call.get('params')}")
            print(f"  receive_id = {payload['receive_id']}")
            print(f"  msg_type   = {payload['msg_type']}")
            print("  ---- 可见正文 ----")
            print("  " + _visible_text(payload).replace("\n", "\n  "))
            print(
                f"  ⇒ 原牧笛通道 id 是否混进了请求体？{FLUTE_CHAT in json.dumps(payload)}"
                "（期望 False = 不会 400）"
            )
    print("[probe] OK：跨平台入站 ⇒ 回落到 home channel（原通道不再被当飞书 receive_id）")
    return 0


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument(
        "--live", action="store_true", help="真发一条到 home channel（人类可见）"
    )
    args = ap.parse_args()
    sys.exit(asyncio.run(main(args.live)))
