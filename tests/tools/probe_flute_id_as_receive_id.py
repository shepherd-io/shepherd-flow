#!/usr/bin/env python3
"""因果对照探针：**牧笛通道 id 当飞书 receive_id** ⇒ 飞书 400 / code=230001（原文复现）。

用途（docs/design/flute-adapter.md · 问题 2 的「根因复现」一栏）：
把 ``flute:dm:shepherd:muyangren:shepherd:agent-b``（**真牧笛通道 id**，与事故
日志 07:38:13 / 07:38:24 里那条一字不差）直接喂给**真** ``FeishuAdapter.send_message``，
把飞书返回的原文打出来 —— 这就是修复前 ``_adapter_owns_channel`` 判成「本层拥有」
之后会走到的那一步。

本脚本**不是**修复回归测试（那条在 tests/tools/probe_flute_channel_delivery.py：
修复后本层根本不投）；它只证明「不做通道归属判定 ⇒ 必然 400」这条因果链，
用来解释事故日志里那两行的来源。

用法::

    SHEPHERD_PROFILE=agent-b python3 tests/tools/probe_flute_id_as_receive_id.py

⚠️ ``receive_id`` 非法 ⇒ 飞书必然拒绝 ⇒ **不会有任何消息真的发出去**。
"""

from __future__ import annotations

import asyncio
import json
import os
import pathlib
import sys

REPO = pathlib.Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(REPO / "src"))

PROFILE = os.environ.get("SHEPHERD_PROFILE", "agent-b")
CREDS = pathlib.Path.home() / ".shepherd" / f"feishu-creds-{PROFILE}.json"
# 事故现场真实通道 id（07:38:13 / 07:38:24 日志 · flute channel）
FLUTE_CHAT = os.environ.get(
    "FLUTE_CHAT", "dm:shepherd:muyangren:shepherd:agent-b"
)
BRIDGED = f"flute:{FLUTE_CHAT}"


def main() -> int:
    from shepherd.gateway.delivery import DeliveryEngine
    from shepherd.gateway.feishu_adapter import FeishuAdapter

    creds = json.loads(CREDS.read_text())
    print(f"[causal] profile={PROFILE} app_id={creds['app_id']}")
    adapter = FeishuAdapter(app_id=creds["app_id"], app_secret=creds["app_secret"])
    engine = DeliveryEngine()

    print(f"[causal] 投递目标（牧笛通道 id，非飞书 chat_id）= {BRIDGED!r}")
    print("[causal] 期望：HTTP 400 / code=230001 ext=invalid receive_id")
    print("[causal] ---- 原文 ----")
    try:
        results = asyncio.run(
            engine.deliver(
                adapter,
                BRIDGED,
                "✅ 已复核一遍数据（数字与上次略有出入，以本次实测为准）。",
            )
        )
        for r in results:
            print(f"[causal] success={r.success} error={r.error!r}")
    except Exception as exc:  # noqa: BLE001 - 就是要打印抛出来的原文
        print(f"[causal] 抛错类型: {type(exc).__name__}")
        print(f"[causal] 抛错原文: {exc}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
