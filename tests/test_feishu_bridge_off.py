"""飞书桥接默认关闭 —— 牧笛自己已是 IM，对话不该再镜像进宿主飞书。

背景：`bridge_to_feishu` 会把牧笛消息抄一份到宿主的飞书 home channel。
人 ↔ 智能体的对话现在都在牧笛客户端里看得到，这份镜像只是噪音；
给第三方工作台嵌对话窗时更是**把别人的对话抄进宿主飞书**。

口径：
- 默认 ``FLUTE_BRIDGE_MODE=off`` ⇒ 对话类型（task/request/chat/answer…）一律不镜像；
- ``neg_alert``（协议告警）不是对话内容 ⇒ ``off`` 下仍要送达，别把运维告警一起静音；
- 想恢复旧行为：显式 ``FLUTE_BRIDGE_MODE=verbose|compact|result-only``。

代码保留不删：先关，确认长期无需再彻底删除（用户口径）。
"""

import pytest

from shepherd import _feishu_bridge as bridge


@pytest.fixture
def sent(monkeypatch):
    """拦掉 lark-cli：记录调用次数，不让测试真的发飞书。"""
    calls = []
    monkeypatch.setattr(bridge, "_get_bridge_config", lambda: (True, "oc_demo_chat", "/tmp/hermes"))
    monkeypatch.setattr(bridge, "subprocess", type("S", (), {
        "Popen": staticmethod(lambda *a, **kw: calls.append(a)),
        "DEVNULL": -3,
    }))
    return calls


def test_conversation_messages_are_not_mirrored_by_default(sent, monkeypatch):
    monkeypatch.delenv("FLUTE_BRIDGE_MODE", raising=False)
    for msg_type in ("chat", "task", "request", "answer", "deliver"):
        bridge.bridge_to_feishu({"content": "hi"}, "peer", msg_type, direction="outbound")
    assert sent == []


def test_neg_alert_still_delivered_when_off(sent, monkeypatch):
    monkeypatch.delenv("FLUTE_BRIDGE_MODE", raising=False)
    bridge.bridge_to_feishu({"content": "协议不兼容"}, "peer", "neg_alert", direction="inbound")
    assert len(sent) == 1


def test_explicit_mode_still_mirrors(sent, monkeypatch):
    monkeypatch.setenv("FLUTE_BRIDGE_MODE", "compact")
    bridge.bridge_to_feishu({"content": "hi"}, "peer", "chat", direction="outbound")
    assert len(sent) == 1


def test_unknown_mode_falls_back_to_off(sent, monkeypatch):
    """写错值不许悄悄变回「全量镜像」——朝安静的一侧回落。"""
    monkeypatch.setenv("FLUTE_BRIDGE_MODE", "verbos")
    bridge.bridge_to_feishu({"content": "hi"}, "peer", "chat", direction="outbound")
    assert sent == []
