#!/usr/bin/env python3
"""真链路探针 · 牧笛通道的隐式投递（docs/design/flute-adapter.md · 问题 2）· Real-chain probe.

**做什么**：拿**真的** ``FeishuAdapter``（本机某 profile 的 app 凭据）+ 真
``GatewayCore``，把一条真实形态的牧笛入站帧（**真桥接形状**：
``chat_id = "flute:dm:…"`` + 顶层 ``_flute_original``，``platform`` 自报 ``"feishu"``）
喂进 ``_process_for_profile()``，看步骤⑥ 会不会拿牧笛通道 id 当飞书 ``receive_id``。

**为什么用真适配器**：替身适配器只能证明「没调 send_message」，真适配器才能把
飞书返回的 ``code=230001 invalid receive_id` 原文打出来 —— 那就是事故日志里那一行。

用法::

    # 真飞书 API（凭据取 ~/.shepherd/feishu-creds-<profile>.json）
    SHEPHERD_PROFILE=<profile> python3 tests/tools/probe_flute_channel_delivery.py
    # 只判通道归属、不发任何请求（CI 友好）
    SHEPHERD_PROFILE=<profile> python3 tests/tools/probe_flute_channel_delivery.py --dry-run

⚠️ 只做**一次**失败的发送尝试（receive_id 非法 ⇒ 飞书必然拒绝 ⇒ 不会真的发出消息），
不重启服务、不写生产库（audit / system-message 库重定向到临时目录）。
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
_TMP = tempfile.mkdtemp(prefix="flute-probe-")
os.environ.setdefault("SHEPHERD_AUDIT_DB_PATH", os.path.join(_TMP, "audit.db"))
os.environ.setdefault("SHEPHERD_SYSTEM_MESSAGE_DB_PATH", os.path.join(_TMP, "runtime.db"))

PROFILE = os.environ.get("SHEPHERD_PROFILE", "default")
CREDS = pathlib.Path.home() / ".shepherd" / f"feishu-creds-{PROFILE}.json"

FLUTE_CHAT = os.environ.get("PROBE_FLUTE_CHAT", "dm:shepherd:peer-a:shepherd:peer-b")
BRIDGED_CHAT = f"flute:{FLUTE_CHAT}"
HUMAN_CHAT = os.environ.get("PROBE_HUMAN_CHAT", "oc_placeholder_human_chat")
CONV = "conv-c45e72d64142414d"
#: 现场真实回复原文开头（flute_messages 4430）
ANSWER = (
    "✅ 已复核一遍数据（数字与上次略有出入，以本次实测为准）。\n\n"
    "**1）授权你（牧羊人）接管迁移，我供料 + 验收**"
)
#: 复现用入站类型 / 正文（默认 = 事故现场那两帧；`query` 走步骤⑥，回复类走 2163 行反查）
PROBE_TYPE = os.environ.get("PROBE_FLUTE_TYPE", "query")
PROBE_CONTENT = os.environ.get("PROBE_FLUTE_CONTENT", "【重发 · 上次回复在链路上被过滤，请重新答复一次】")


def bridged_payload() -> dict:
    """``run_feishu._on_flute_message`` 组装的那份 raw 载荷（逐字段同形）。"""
    return {
        "event": {
            "type": "flute_message",
            "sender": {
                "sender_id": {"open_id": "shepherd:peer-a"},
                "sender_type": "user",
            },
            "message": {
                "message_id": "flute-4429",
                "chat_id": BRIDGED_CHAT,
                "content": json.dumps({"text": PROBE_CONTENT}),
                "create_time": "1789861025000",
            },
        },
        "_flute_original": {
            "type": PROBE_TYPE,
            "msg_type": PROBE_TYPE,
            "sender": "shepherd:peer-a",
            "channel_id": FLUTE_CHAT,
            "conversation_id": CONV,
            "origin": f"feishu:{HUMAN_CHAT}",
        },
    }


def make_core(dry_run: bool):
    from shepherd.gateway.core import GatewayCore
    from shepherd.gateway.delivery import DeliveryEngine
    from shepherd.gateway.feishu_adapter import FeishuAdapter
    from shepherd.gateway.markdown_compat import MarkdownCompat

    if dry_run:
        class _NoHttp(FeishuAdapter):
            async def send_message(self, target, content, msg_type="text", card_template=None):
                raise AssertionError(
                    f"dry-run：本层不该调飞书发送 —— target={target!r}"
                )

        adapter = _NoHttp(app_id="dry", app_secret="dry")
    else:
        creds = json.loads(CREDS.read_text())
        adapter = FeishuAdapter(app_id=creds["app_id"], app_secret=creds["app_secret"])
        print(f"[probe] 真 FeishuAdapter profile={PROFILE} app_id={creds['app_id']}")

    router = MagicMock()

    async def _route(_msg):
        return ["agent-b"]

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

    async def _load_config(profile_id):
        return {}

    core._load_config = _load_config

    async def _assemble(*a, **kw):
        return SimpleNamespace()

    core.context_assembler.assemble = _assemble

    async def _agent(*a, **kw):
        return ANSWER

    core._run_agent = _agent
    core._wake_avatar_incarnation = lambda *a, **kw: None
    core._deliver_avatar_incarnation = lambda *a, **kw: None
    return core


async def main(dry_run: bool) -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    core = make_core(dry_run)

    print(f"[probe] 喂入真桥接牧笛帧 chat_id={BRIDGED_CHAT!r} type={PROBE_TYPE}")
    msg = await core.adapter.extract_message(bridged_payload())
    print(
        f"[probe] 解析结果：platform={msg.platform!r} chat_id={msg.chat_id!r} "
        f"_flute_original.type={msg.raw_payload['_flute_original']['type']!r}"
    )
    print(f"[probe] _adapter_owns_channel ⇒ {core._adapter_owns_channel(msg)}")
    print("[probe] ---- 步骤⑥ / 记忆闸门回执 现场输出 ----")

    from shepherd.gateway.adapter_base import PlatformUser

    user = PlatformUser(user_id="shepherd:peer-a", display_name="peer-a", platform="flute")
    try:
        result = await core._process_for_profile(msg, user, "sess-probe", "agent-b")
    except AssertionError as exc:  # dry-run 里「真发了」= 判据失效
        print(f"[probe] ❌ 判据失效：{exc}")
        return 2
    print(f"[probe] 步骤⑥ 出站结果: {result['warnings']!r}")
    return 0


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="不发真请求，只判通道归属")
    args = ap.parse_args()
    sys.exit(asyncio.run(main(args.dry_run)))
